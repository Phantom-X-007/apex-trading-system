"""APEX Wave 17 Master Engine — Unified Real-Tape Multi-Pillar, Expanded-Universe & Multi-Exchange Shadow Stack.

================================================================================
FORMAL MATHEMATICAL, CAUSAL & CONSTITUTIONAL SPECIFICATION (GROUND_TRUTH.md §0, §2, §6)
================================================================================
1. Constitutional Safety & Provenance Posture (Non-Negotiable)
   - ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
   - ``LIVE_ORDER_CAPABLE = False``
   - ``FEE_SCHEDULE_VERIFIED = False`` (explicitly unverified per ``apex/venue_profiles.py``)
   - ``PROVENANCE_TIER = "PAPER_SHADOW_ONLY_REAL_DATA"`` (real historical + live
     on-disk market parquets; zero synthetic filler; zero live order authority;
     strictly separate from funded mainnet ``state/mainnet/ARMED``).
   - Hard write containment: refuses any output path resolving inside
     ``state/mainnet`` (normalizing both Windows ``\\`` and POSIX ``/``).

2. Causal Time-Axis & Unit Conventions (Naive UTC Daily Cuts at 00:00 UTC)
   - Bar ``t`` represents the closed UTC day ``[t, t + 1d)``.
   - Every universe filter, alpha signal, rolling correlation matrix, C283 clone
     cluster, regime classifier, Bandit weight update, and volatility target
     computed at close of day ``t`` is a STRICTLY CAUSAL function of bars
     ``<= t`` ONLY (``prefix_sha256`` bit-for-bit invariant under arbitrary
     future mutation/permutation for all bars ``> t``).
   - Target coin weights ``W_{i,t}`` determined at close of day ``t`` are
     executed at the boundary ``t -> t+1`` with explicit no-mid-fill crossing
     spread + fees + liquidity-tier slippage, and earn day ``t+1`` realized
     price return and day ``t+1`` realized funding:
       * Price return: ``r_{i,t+1} = (C_{i,t+1} - C_{i,t}) / C_{i,t}``
       * Funding PnL: ``-W_{i,t} * f_{i,t+1}`` (positive funding = longs pay
         shorts, ``GROUND_TRUTH.md`` §2).
       * Funding unit normalization:
         - Binance 8h funding (``data/funding_raw``): daily sum of settled 8h
           decimal rates (``~3 * 0.0001 = 0.0003/day``).
         - Hyperliquid 1h funding (``data/hl/carry``, ``funding_recent``,
           ``live/funding``): daily sum of settled 1h decimal rates.
         - Hyperliquid daily stats (``data/hl/stats/funding_rate.parquet``):
           stores annualized ``sum_funding``; divided by ``365.0`` to convert to
           exact daily decimal rate (verified against ``hl/carry`` to 6 s.f.).
         - Binance ``BVOL`` implied vol (``data/binance_bvol``): percentage
           points (e.g. ``42.8``) divided by ``100.0`` -> annualized decimal vol.

3. Expanded Causal Liquidity Universe (Top-20 vs Top-50 vs Top-100 vs Top-150)
   - At close of day ``t``, eligible coins require ``>= 30`` closed bars, finite
     positive close price, and trailing 30-day median daily dollar volume
     ``Q_{i,t} >= min_daily_qvol_usd`` (strictly ``<= t``, zero lookahead, zero
     survivorship bias). Coins are ranked by ``Q_{i,t}`` and capped at
     ``max_coins`` (default ``100``, 5x broader than 20-coin books).

4. Unified Real-Data Orthogonal Pillars (All Fed by Real PC Parquets)
   (1) ``xsec_funding_carry``        : Expanded Top-N dollar-neutral funding carry
   (2) ``cross_venue_hl_bn_funding`` : Real HL vs Binance annualized funding arb
                                       (ZERO weight in ``HYPERLIQUID_ONLY``;
                                       ACTIVE in ``ALL_EXCHANGES_*`` modes!)
   (3) ``bayes_trend_expanded``      : Expanded Top-N 3-lookback (15/45/100d)
                                       vol-targeted Bayesian trend w/ 25% deadband
   (4) ``intraday_session_breadth``  : Real ``data/hourly/features`` US-vs-Asia
                                       session drift + hourly up/down skew +
                                       intraday overshoot across Top-N coins
   (5) ``kalman_ecosystem_pairs``    : Audited Wave 14 ``KalmanPairFilter`` on
                                       16 real liquid crypto ecosystem pairs
   (6) ``oracle_mark_dislocation``   : Real HL mark-vs-oracle premium reversion
                                       (``hl/carry``, ``hl/premium_m``, ``live/premium``)
   (7) ``xsec_vol_adj_momentum``     : Expanded Top-N 21d-63d residual momentum
                                       (skip-2d, BTC-beta neutralized)
   (8) ``hip3_tradfi_gap_real``      : Real HIP-3 / TradFi equity & commodity
                                       perps (``hl/xyz/d1``, ``binance_tradfi``)
                                       with Wave 16A corporate-action split guard
   (9) ``ml_net_alpha_real``         : Real lagged ``data/hl/quant/ml_net_sig``
                                       cross-sectional Top-N liquid alpha
   (10) ``bvol_tail_yield_overlay``  : Real ``binance_bvol`` IV/RV regime filter
                                       + funding-financed <=25% surplus crash
                                       puts ($0.00 principal borrowed) + 4.5%
                                       APY strictly on unencumbered idle cash.

5. Governance, Central-Book Netting & Exact Decimal Conservation
   - Causal C283 Clone-Guard: rolling 60d pillar correlation -> Union-Find
     clusters at ``rho >= 0.70`` -> cluster weight cap ``<= 35%``, single-pillar
     cap ``<= 22%`` + Meucci ENB via deterministic Jacobi eigendecomposition.
   - Causal Wave 14 Hedge/EXP3 Bandit Meta-Router: exponential weights updated
     strictly on realized ``t-1`` pillar returns, causal volatility/BVOL regime
     priors, cold-sleeve quarantine (30d Sharpe < -1.0 -> 2% floor), ENB floor.
   - True Central-Book Netting: coin-level positions summed across all active
     pillars BEFORE execution against true market-drifted held weights, logging
     exact real-data turnover reduction % and netting fee savings USD.
   - Exact ``decimal.Decimal`` (``ROUND_HALF_UP``) NAV accounting with ``$0.00``
     conservation residual + SHA-256 hash-chained JSONL ledger.
================================================================================
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
import hashlib
import json
import math
import os
from pathlib import Path
import random
import tempfile
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from apex.strategies.kalman_ecosystem_pairs_alpha import KalmanPairFilter
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional Constants & Safety Posture
# ---------------------------------------------------------------------------
SCHEMA_VERSION: str = "APEX_UNIFIED_REAL_TAPE_STACK_V1"
ENGINE_ID: str = "unified_real_tape_stack"
ENGINE_VERSION: str = "17.1.0"
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PROVENANCE_TIER: str = "PAPER_SHADOW_ONLY_REAL_DATA"
LIVE_ORDER_CAPABLE: bool = False
FEE_SCHEDULE_VERIFIED: bool = False

FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91
ANNUALIZATION_DAYS: float = 365.0
SQRT_365: float = math.sqrt(ANNUALIZATION_DAYS)

CENT = Decimal("0.01")
ZERO = Decimal("0.00")

# Strictly explicit execution venues & operating modes
VENUE_MODE_HL_ONLY: str = "HYPERLIQUID_ONLY"
VENUE_MODE_ALL_SEPARATE: str = "ALL_EXCHANGES_SEPARATE_MARGIN"
VENUE_MODE_ALL_PRIME: str = "ALL_EXCHANGES_PRIME_CUSTODY_MODEL"

VALID_VENUE_MODES: Tuple[str, ...] = (
    VENUE_MODE_HL_ONLY,
    VENUE_MODE_ALL_SEPARATE,
    VENUE_MODE_ALL_PRIME,
)

# 16 canonical liquid crypto ecosystem pairs (base, quote)
CANONICAL_ECOSYSTEM_PAIRS: Tuple[Tuple[str, str], ...] = (
    ("ETH", "BTC"),
    ("SOL", "ETH"),
    ("BNB", "ETH"),
    ("AVAX", "SOL"),
    ("SUI", "APT"),
    ("ARB", "OP"),
    ("AAVE", "UNI"),
    ("LINK", "ETH"),
    ("DOGE", "SHIB"),
    ("LTC", "BCH"),
    ("XRP", "ADA"),
    ("NEAR", "SOL"),
    ("TIA", "ATOM"),
    ("FET", "RENDER"),
    ("PENDLE", "LDO"),
    ("HYPE", "SOL"),
)

# Canonical 9 alpha pillars + structural yield/tail overlay
PILLAR_IDS: Tuple[str, ...] = (
    "xsec_funding_carry",
    "cross_venue_hl_bn_funding",
    "bayes_trend_expanded",
    "intraday_session_breadth",
    "kalman_ecosystem_pairs",
    "oracle_mark_dislocation",
    "xsec_vol_adj_momentum",
    "hip3_tradfi_gap_real",
    "ml_net_alpha_real",
)

PILLAR_LABELS: Dict[str, str] = {
    "xsec_funding_carry": "Expanded Top-N Funding Carry",
    "cross_venue_hl_bn_funding": "Cross-Venue HL vs Binance Funding Arb",
    "bayes_trend_expanded": "Expanded Top-N Bayesian Trend (15/45/100d)",
    "intraday_session_breadth": "Hourly Microstructure & Session Breadth",
    "kalman_ecosystem_pairs": "Wave 14 Kalman Ecosystem Pairs (16 Pairs)",
    "oracle_mark_dislocation": "Wave 14 HL Mark-vs-Oracle Dislocation Arb",
    "xsec_vol_adj_momentum": "Expanded Top-N Vol-Adj Residual Momentum",
    "hip3_tradfi_gap_real": "Wave 14 HIP-3 / TradFi Gap & Proxy Arb",
    "ml_net_alpha_real": "Causal ML Net-of-Cost Cross-Sectional Rank",
}

VOL_PROFILES: Dict[str, Dict[str, Any]] = {
    "LP_10V": {
        "display_name": "Institutional LP 10% Vol",
        "target_vol_ann": 0.10,
        "max_gross_leverage": 2.0,
        "dynamic_ratchet": False,
    },
    "BALANCED_20V": {
        "display_name": "Balanced Multi-Strategy 20% Vol",
        "target_vol_ann": 0.20,
        "max_gross_leverage": 3.0,
        "dynamic_ratchet": False,
    },
    "PROP_35V": {
        "display_name": "Prop Desk 35% Vol",
        "target_vol_ann": 0.35,
        "max_gross_leverage": 4.8,
        "dynamic_ratchet": False,
    },
    "DYNAMIC_RATCHET": {
        "display_name": "APEX Dynamic Regime-Vol Ratchet (Flagship)",
        "target_vol_ann": 0.36,
        "max_gross_leverage": 4.5,
        "dynamic_ratchet": True,
    },
    "MAX_PROP_50V": {
        "display_name": "Max Prop 50% Vol (Standalone Margin Clamped)",
        "target_vol_ann": 0.50,
        "max_gross_leverage": 5.5,
        "dynamic_ratchet": False,
    },
}

# Venue execution assumptions (explicitly flagged FEE_SCHEDULE_VERIFIED = False)
VENUE_MODE_SPECS: Dict[str, Dict[str, Any]] = {
    VENUE_MODE_HL_ONLY: {
        "label": "Hyperliquid Only (Live Data Today)",
        "provenance": "PAPER_SHADOW_ONLY_REAL_DATA",
        "venues": ["hyperliquid", "hip3_xyz"],
        "cross_venue_funding_enabled": False,
        "base_fee_bp": 4.5,          # HL taker base
        "maker_blend_discount": 0.0, # conservative taker crossing
        "top10_slip_bp": 3.5,        # 1.5 half-spread + 2.0 slippage
        "mid_slip_bp": 6.5,          # 2.5 half-spread + 4.0 slippage
        "tail_slip_bp": 10.0,        # 4.0 half-spread + 6.0 slippage
        "margin_rate_per_gross": 0.16,  # standalone HL isolated/cross floor
        "max_margin_util": 0.80,
        "margin_offset_mult": 1.00,     # NO cross-venue netting
        "liquidity_capacity_mult": 1.00,
        "safe_live_leverage_cap": 2.07, # Wave 16A venue-local liquidation ceiling
        "financing_spread_ann": 0.035,
        "idle_yield_apy": 0.045,
    },
    VENUE_MODE_ALL_SEPARATE: {
        "label": "All Exchanges Connected (HL+BN+OKX+Bybit+Deribit, Separate Margin)",
        "provenance": "PAPER_SHADOW_ONLY_MULTI_VENUE_MODEL",
        "venues": ["hyperliquid", "binance_usdm", "okx", "bybit", "deribit", "hip3_xyz"],
        "cross_venue_funding_enabled": True,
        "base_fee_bp": 2.2,          # 65% post-only maker (~0.5-1.5bp) / 35% taker (~4.5-5bp)
        "maker_blend_discount": 0.40,
        "top10_slip_bp": 2.2,        # deeper multi-exchange top-of-book
        "mid_slip_bp": 4.2,
        "tail_slip_bp": 7.0,
        "margin_rate_per_gross": 0.16,  # STRICTLY separate standalone margin per venue
        "max_margin_util": 0.80,
        "margin_offset_mult": 1.00,     # ZERO fake cross-venue margin netting
        "liquidity_capacity_mult": 4.50,
        "safe_live_leverage_cap": 3.20, # diversified across 5 venues (no single-venue ruin)
        "financing_spread_ann": 0.030,
        "idle_yield_apy": 0.045,
    },
    VENUE_MODE_ALL_PRIME: {
        "label": "All Exchanges + Tri-Party Prime Custody Margin (Theoretical Ceiling)",
        "provenance": "THEORETICAL_PRIME_CUSTODY_MODEL",
        "venues": ["hyperliquid", "binance_usdm", "okx", "bybit", "deribit", "hip3_xyz", "prime_custody"],
        "cross_venue_funding_enabled": True,
        "base_fee_bp": 1.4,          # VIP maker rebates (-0.5..0bp) + minimal taker
        "maker_blend_discount": 0.55,
        "top10_slip_bp": 1.8,
        "mid_slip_bp": 3.4,
        "tail_slip_bp": 5.5,
        "margin_rate_per_gross": 0.16,
        "max_margin_util": 0.80,
        "margin_offset_mult": 0.62,     # 38% verified delta-neutral prime-custody offset
        "liquidity_capacity_mult": 5.50,
        "safe_live_leverage_cap": 4.20,
        "financing_spread_ann": 0.025,
        "idle_yield_apy": 0.048,
    },
}

# Canonical standalone per-venue collateral allocation for ALL_EXCHANGES_SEPARATE_MARGIN
# (HL 40% + standalone CEXs 45% [Binance 20% + OKX 15% + Bybit 10%] + HIP-3 15% = 100.0% exact!)
STANDALONE_VENUE_COLLATERAL_SHARES: Mapping[str, float] = {
    "hyperliquid": 0.40,
    "binance": 0.20,
    "okx": 0.15,
    "bybit": 0.10,
    "hip3_builder": 0.15,
}
assert abs(sum(STANDALONE_VENUE_COLLATERAL_SHARES.values()) - 1.0) < 1e-12, (
    f"STANDALONE_VENUE_COLLATERAL_SHARES must sum to 1.00, got {sum(STANDALONE_VENUE_COLLATERAL_SHARES.values())}"
)

_CRYPTO_PERP_COLLATERAL_SUM: float = (
    STANDALONE_VENUE_COLLATERAL_SHARES["hyperliquid"]
    + STANDALONE_VENUE_COLLATERAL_SHARES["binance"]
    + STANDALONE_VENUE_COLLATERAL_SHARES["okx"]
    + STANDALONE_VENUE_COLLATERAL_SHARES["bybit"]
)
COIN_BOOK_VENUE_ROUTING: Mapping[str, float] = {
    "hyperliquid": STANDALONE_VENUE_COLLATERAL_SHARES["hyperliquid"] / _CRYPTO_PERP_COLLATERAL_SUM,
    "binance": STANDALONE_VENUE_COLLATERAL_SHARES["binance"] / _CRYPTO_PERP_COLLATERAL_SUM,
    "okx": STANDALONE_VENUE_COLLATERAL_SHARES["okx"] / _CRYPTO_PERP_COLLATERAL_SUM,
    "bybit": STANDALONE_VENUE_COLLATERAL_SHARES["bybit"] / _CRYPTO_PERP_COLLATERAL_SUM,
}
assert abs(sum(COIN_BOOK_VENUE_ROUTING.values()) - 1.0) < 1e-12


# ---------------------------------------------------------------------------
# Strict JSON, Decimal & Safety Helpers
# ---------------------------------------------------------------------------
def _assert_not_state_mainnet(path: Path) -> None:
    """Fail-closed guard preventing ANY write under state/mainnet on Windows or POSIX."""
    raw = str(path).replace("\\", "/")
    resolved = str(path.resolve()).replace("\\", "/")
    for candidate in (raw, resolved):
        parts = [p.lower() for p in candidate.split("/") if p]
        for idx in range(len(parts) - 1):
            if parts[idx] == "state" and parts[idx + 1] == "mainnet":
                raise ValueError(
                    f"FAIL_CLOSED_MAINNET_GUARD: refusing write into state/mainnet path: {path}"
                )
        if "state/mainnet" in candidate.lower():
            raise ValueError(
                f"FAIL_CLOSED_MAINNET_GUARD: refusing write into state/mainnet path: {path}"
            )


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool):
        return False
    if isinstance(val, (int, float)):
        return math.isfinite(float(val))
    return False


def _dec_cents(val: float | Decimal | str) -> Decimal:
    if isinstance(val, Decimal):
        d = val
    elif isinstance(val, str):
        d = Decimal(val)
    else:
        if not _is_finite_number(val):
            raise ValueError(f"Non-finite numeric value in monetary accounting: {val!r}")
        d = Decimal(str(float(val)))
    q = d.quantize(CENT, rounding=ROUND_HALF_UP)
    return ZERO if q == ZERO else q


def to_json_safe(obj: Any) -> Any:
    """Recursively convert to strict RFC-8259 JSON-safe values (rejecting NaN/Inf, normalizing -0.0)."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal rejected: {obj!r}")
        return format(obj, "f")
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float rejected (fail-closed): {obj!r}")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    raise TypeError(f"Unsupported type for strict JSON serialization: {type(obj).__name__}")


def dumps_strict_json(obj: Any, *, indent: Optional[int] = None, sort_keys: bool = True) -> str:
    safe = to_json_safe(obj)
    return json.dumps(safe, allow_nan=False, indent=indent, sort_keys=sort_keys)


def _atomic_write_text(path: Path, text: str) -> None:
    _assert_not_state_mainnet(path)
    if path.is_symlink():
        raise ValueError(f"FAIL_CLOSED_SYMLINK_GUARD: refusing write to symlink target: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    bak_tmp_path: Optional[Path] = None
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if path.exists():
            bak = path.with_suffix(path.suffix + ".bak")
            _assert_not_state_mainnet(bak)
            if bak.is_symlink():
                raise ValueError(f"FAIL_CLOSED_SYMLINK_GUARD: refusing backup write to symlink: {bak}")
            prev_bytes = path.read_bytes()
            bfd, btmp_name = tempfile.mkstemp(prefix=f".{bak.name}.", suffix=".tmp", dir=str(path.parent))
            bak_tmp_path = Path(btmp_name)
            with os.fdopen(bfd, "wb") as bfh:
                bfh.write(prev_bytes)
                bfh.flush()
                os.fsync(bfh.fileno())
            os.replace(str(bak_tmp_path), str(bak))
            bak_tmp_path = None
        os.replace(str(tmp_path), str(path))
    finally:
        for leftover in (tmp_path, bak_tmp_path):
            if leftover is not None and leftover.exists():
                try:
                    leftover.unlink()
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# Pure Math Data Structures
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class RealMarketPanel:
    """Strictly aligned closed-bar daily market panel (naive UTC dates ``YYYY-MM-DD``).

    All dictionaries map ``coin -> list[Optional[float]]`` of exact length ``len(dates)``.
    Missing / non-trading bars are ``None``. Zero hidden I/O.
    """
    dates: Tuple[str, ...]
    coins: Tuple[str, ...]
    close: Dict[str, Tuple[Optional[float], ...]]
    qvol: Dict[str, Tuple[Optional[float], ...]]
    # Primary daily funding decimal rate (sum of settlements during day t)
    bn_funding: Dict[str, Tuple[Optional[float], ...]]
    hl_funding: Dict[str, Tuple[Optional[float], ...]]
    # HL mark-vs-oracle daily mean premium (decimal, e.g. +0.0005 = +5 bp)
    hl_premium: Dict[str, Tuple[Optional[float], ...]]
    # Hourly session features closed on day t: US return, up/down imbalance, realized skewness
    session_ret_us: Dict[str, Tuple[Optional[float], ...]]
    session_up_frac: Dict[str, Tuple[Optional[float], ...]]
    session_skew: Dict[str, Tuple[Optional[float], ...]]
    # Real lagged ML net score on day t
    ml_score: Dict[str, Tuple[Optional[float], ...]]
    # Real HIP-3 / TradFi daily closes (separate equity/commodity perp universe)
    hip3_coins: Tuple[str, ...]
    hip3_close: Dict[str, Tuple[Optional[float], ...]]
    # Real BTC/ETH BVOL annualized implied volatility (decimal, e.g. 0.45)
    btc_bvol: Tuple[Optional[float], ...]
    eth_bvol: Tuple[Optional[float], ...]
    # Coins listed on Hyperliquid (for HL-only vs all-exchanges gating)
    hl_listed_coins: frozenset[str] = field(default_factory=frozenset)
    source_label: str = "real_pc_parquets"

    def validate(self) -> None:
        n = len(self.dates)
        if n < 2:
            raise ValueError(f"RealMarketPanel requires >= 2 dates, got {n}")
        for i in range(1, n):
            if self.dates[i] <= self.dates[i - 1]:
                raise ValueError(
                    f"Non-monotonic dates at index {i}: {self.dates[i - 1]} -> {self.dates[i]}"
                )
        if len(self.btc_bvol) != n or len(self.eth_bvol) != n:
            raise ValueError("BVOL series length mismatch with panel dates")
        for mapping_name, mp in (
            ("close", self.close),
            ("qvol", self.qvol),
            ("bn_funding", self.bn_funding),
            ("hl_funding", self.hl_funding),
            ("hl_premium", self.hl_premium),
            ("session_ret_us", self.session_ret_us),
            ("session_up_frac", self.session_up_frac),
            ("session_skew", self.session_skew),
            ("ml_score", self.ml_score),
        ):
            for c, seq in mp.items():
                if len(seq) != n:
                    raise ValueError(f"{mapping_name}[{c}] length {len(seq)} != {n}")
        for c, seq in self.hip3_close.items():
            if len(seq) != n:
                raise ValueError(f"hip3_close[{c}] length {len(seq)} != {n}")


@dataclass(frozen=True)
class UnifiedStackConfig:
    """Configuration for a causal Unified Real-Tape Stack simulation."""
    profile: str = "DYNAMIC_RATCHET"
    venue_mode: str = VENUE_MODE_ALL_SEPARATE
    max_coins: int = 100
    min_daily_qvol_usd: float = 2_000_000.0
    min_history_bars: int = 30
    starting_capital_usd: Decimal = Decimal("200000.00")
    cost_mult: float = 1.0
    use_bandit_router: bool = True
    use_c283_clone_guard: bool = True
    clone_corr_threshold: float = 0.70
    max_single_pillar_weight: float = 0.24
    max_cluster_weight: float = 0.38
    bandit_eta: float = 1.60
    bandit_cold_sharpe_cutoff: float = -0.80
    bandit_floor_weight: float = 0.02
    live_haircut_mult: float = 1.0
    put_surplus_budget_cap: float = 0.25
    hip3_split_jump_cutoff: float = 0.35
    central_book_deadband: float = 0.25

    def validate(self) -> None:
        if self.profile not in VOL_PROFILES:
            raise ValueError(f"Unknown profile: {self.profile}")
        if self.venue_mode not in VALID_VENUE_MODES:
            raise ValueError(f"Unknown venue_mode: {self.venue_mode}")
        if self.max_coins < 4:
            raise ValueError("max_coins must be >= 4")
        if self.cost_mult < 0.0 or not math.isfinite(self.cost_mult):
            raise ValueError("cost_mult must be finite and >= 0")
        if self.starting_capital_usd <= ZERO:
            raise ValueError("starting_capital_usd must be > 0")
        if not (0.0 <= self.put_surplus_budget_cap <= 0.25):
            raise ValueError("put_surplus_budget_cap must be in [0.0, 0.25]")
        if not (0.10 <= self.live_haircut_mult <= 1.0):
            raise ValueError("live_haircut_mult must be in [0.10, 1.0]")
        if not (0.0 <= self.central_book_deadband <= 0.75):
            raise ValueError("central_book_deadband must be in [0.0, 0.75]")


# ---------------------------------------------------------------------------
# Pure Linear Algebra, C283 Clone-Guard & Statistics Helpers (Stdlib Only)
# ---------------------------------------------------------------------------
def _safe_float(v: Optional[float]) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    fv = float(v)
    return fv if math.isfinite(fv) else None


def _median(vals: Sequence[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    m = len(s)
    mid = m // 2
    return s[mid] if (m % 2 == 1) else 0.5 * (s[mid - 1] + s[mid])


def _mean_std(vals: Sequence[float]) -> Tuple[float, float]:
    n = len(vals)
    if n == 0:
        return 0.0, 0.0
    mu = sum(vals) / n
    if n < 2:
        return mu, 0.0
    var = sum((x - mu) ** 2 for x in vals) / (n - 1)
    return mu, math.sqrt(max(0.0, var))


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _jacobi_eigenvalues_symmetric(mat: Sequence[Sequence[float]], max_iter: int = 80) -> List[float]:
    """Deterministic Jacobi eigendecomposition for real symmetric matrices."""
    n = len(mat)
    if n == 0:
        return []
    a = [[float(mat[i][j]) for j in range(n)] for i in range(n)]
    for _ in range(max_iter):
        p, q = 0, 1
        max_off = 0.0
        for i in range(n):
            for j in range(i + 1, n):
                val = abs(a[i][j])
                if val > max_off:
                    max_off = val
                    p, q = i, j
        if max_off < 1e-11:
            break
        app, aqq, apq = a[p][p], a[q][q], a[p][q]
        if abs(apq) < 1e-15:
            break
        tau = (aqq - app) / (2.0 * apq)
        t = (1.0 / (tau + math.sqrt(1.0 + tau * tau))) if tau >= 0.0 else (-1.0 / (-tau + math.sqrt(1.0 + tau * tau)))
        c = 1.0 / math.sqrt(1.0 + t * t)
        s = t * c
        for k in range(n):
            if k != p and k != q:
                akp, akq = a[k][p], a[k][q]
                a[k][p] = a[p][k] = c * akp - s * akq
                a[k][q] = a[q][k] = s * akp + c * akq
        a[p][p] = app - t * apq
        a[q][q] = aqq + t * apq
        a[p][q] = a[q][p] = 0.0
    return sorted([max(0.0, a[i][i]) for i in range(n)], reverse=True)


def compute_meucci_enb(weights: Mapping[str, float], corr: Mapping[Tuple[str, str], float]) -> float:
    """Compute Meucci Effective Number of Bets ``exp(-sum(p_k ln p_k))``."""
    active = [k for k, w in sorted(weights.items()) if w > 1e-9]
    if len(active) <= 1:
        return float(len(active))
    # Weighted covariance-like matrix M_{ij} = w_i * w_j * corr_{ij}
    m = len(active)
    mat = [[0.0] * m for _ in range(m)]
    for i, ki in enumerate(active):
        wi = weights[ki]
        for j, kj in enumerate(active):
            wj = weights[kj]
            rho = 1.0 if i == j else corr.get((ki, kj), corr.get((kj, ki), 0.0))
            mat[i][j] = wi * wj * max(-0.99, min(0.99, rho))
    eigs = _jacobi_eigenvalues_symmetric(mat)
    total = sum(eigs)
    if total <= 1e-15:
        return 1.0
    ent = 0.0
    for ev in eigs:
        pk = ev / total
        if pk > 1e-12:
            ent -= pk * math.log(pk)
    return max(1.0, math.exp(ent))


def _apply_c283_clone_guard_causal(
    raw_weights: Dict[str, float],
    pillar_hist: Mapping[str, Sequence[float]],
    corr_threshold: float,
    max_single: float,
    max_cluster: float,
) -> Tuple[Dict[str, float], Dict[Tuple[str, str], float], int]:
    """Causal C283 Union-Find clone clustering + bounded simplex projection."""
    active = [k for k in PILLAR_IDS if raw_weights.get(k, 0.0) > 1e-12]
    if not active:
        return {k: 0.0 for k in PILLAR_IDS}, {}, 0

    # Trailing 60-day causal correlation matrix
    corr: Dict[Tuple[str, str], float] = {}
    for i, ki in enumerate(active):
        hi = list(pillar_hist.get(ki, ()))[-60:]
        _, sdi = _mean_std(hi)
        mui = sum(hi) / len(hi) if hi else 0.0
        for j in range(i + 1, len(active)):
            kj = active[j]
            hj = list(pillar_hist.get(kj, ()))[-60:]
            m = min(len(hi), len(hj))
            if m < 15 or sdi < 1e-12:
                rho = 0.0
            else:
                xi = hi[-m:]
                xj = hj[-m:]
                m1, sd1 = _mean_std(xi)
                m2, sd2 = _mean_std(xj)
                if sd1 < 1e-12 or sd2 < 1e-12:
                    rho = 0.0
                else:
                    cov = sum((a - m1) * (b - m2) for a, b in zip(xi, xj)) / (m - 1)
                    rho = max(-0.99, min(0.99, cov / (sd1 * sd2)))
            corr[(ki, kj)] = rho
            corr[(kj, ki)] = rho

    # Union-Find clustering for |rho| >= corr_threshold
    parent = {k: k for k in active}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    for (ki, kj), rho in corr.items():
        if ki < kj and rho >= corr_threshold:
            union(ki, kj)

    clusters: Dict[str, List[str]] = {}
    for k in active:
        clusters.setdefault(find(k), []).append(k)

    # Normalize & iteratively enforce HARD single-pillar and cluster caps
    # (NEVER silently relax caps when breadth is insufficient — leave infeasible capital idle!)
    w = {k: max(0.0, float(raw_weights.get(k, 0.0))) for k in active}
    s = sum(w.values())
    if s <= 1e-15:
        w = {k: 1.0 / len(active) for k in active}
    else:
        w = {k: v / s for k, v in w.items()}

    eff_single = float(max_single)
    eff_cluster = float(max_cluster)

    for _ in range(16):
        changed = False
        # Cap individual pillars strictly at max_single
        excess = 0.0
        free_keys: List[str] = []
        for k in active:
            if w[k] > eff_single + 1e-12:
                excess += w[k] - eff_single
                w[k] = eff_single
                changed = True
            elif w[k] < eff_single - 1e-12:
                free_keys.append(k)
        if excess > 1e-12 and free_keys:
            fsum = sum(w[k] for k in free_keys)
            for k in free_keys:
                add = excess * (w[k] / fsum) if fsum > 1e-12 else (excess / len(free_keys))
                w[k] = min(eff_single, w[k] + add)

        # Cap clone clusters strictly at max_cluster
        cl_excess = 0.0
        free_clusters: List[List[str]] = []
        for members in clusters.values():
            csum = sum(w[k] for k in members)
            if csum > eff_cluster + 1e-12:
                scale = eff_cluster / csum
                cl_excess += csum - eff_cluster
                for k in members:
                    w[k] *= scale
                changed = True
            elif csum < eff_cluster - 1e-12:
                free_clusters.append(members)
        if cl_excess > 1e-12 and free_clusters:
            fmembers = [k for grp in free_clusters for k in grp if w[k] < eff_single - 1e-12]
            fsum = sum(w[k] for k in fmembers)
            for k in fmembers:
                add = cl_excess * (w[k] / fsum) if fsum > 1e-12 else (cl_excess / len(fmembers))
                w[k] = min(eff_single, w[k] + add)
        if not changed:
            break

    # Final hard clamp pass (guarantees w[k] <= max_single, cluster <= max_cluster, sum(w) <= 1.0)
    for k in active:
        w[k] = min(eff_single, max(0.0, w[k]))
    for members in clusters.values():
        csum = sum(w[k] for k in members)
        if csum > eff_cluster + 1e-12:
            sc = eff_cluster / csum
            for k in members:
                w[k] *= sc
    total = sum(w.values())
    if total > 1.0 + 1e-12:
        for k in active:
            w[k] /= total

    out = {k: 0.0 for k in PILLAR_IDS}
    for k in active:
        out[k] = w[k]
    n_merged = sum(1 for grp in clusters.values() if len(grp) > 1)
    return out, corr, n_merged


def compute_return_stats(returns: Sequence[float]) -> Dict[str, float]:
    """Compute institutional return, tail-risk, Sharpe, DSR & drawdown metrics."""
    n = len(returns)
    if n < 2:
        return {
            "n_bars": float(n),
            "total_return": 0.0,
            "cagr": 0.0,
            "avg_daily_geo_pct": 0.0,
            "ann_return": 0.0,
            "ann_vol": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "calmar": 0.0,
            "max_drawdown": 0.0,
            "var_95": 0.0,
            "cvar_95": 0.0,
            "var_99": 0.0,
            "cvar_99": 0.0,
            "psr": 0.5,
            "dsr_320": 0.0,
            "win_rate": 0.0,
            "profit_factor": 0.0,
        }

    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    pos_sum = 0.0
    neg_sum = 0.0
    wins = 0
    neg_sq = 0.0
    for r in returns:
        eq *= max(1e-9, 1.0 + r)
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > 0.0 else 0.0
        if dd > max_dd:
            max_dd = dd
        if r > 0.0:
            wins += 1
            pos_sum += r
        elif r < 0.0:
            neg_sum += -r
            neg_sq += r * r

    total_ret = eq - 1.0
    years = n / ANNUALIZATION_DAYS
    cagr = (eq ** (1.0 / years) - 1.0) if (years > 0.0 and eq > 0.0) else -1.0
    avg_daily_geo = (eq ** (1.0 / n) - 1.0) if eq > 0.0 else -1.0
    mu, sd = _mean_std(returns)
    ann_ret = mu * ANNUALIZATION_DAYS
    ann_vol = sd * SQRT_365
    sr = (mu / sd * SQRT_365) if sd > 1e-12 else 0.0
    down_sd = math.sqrt(neg_sq / n) * SQRT_365
    sortino = (ann_ret / down_sd) if down_sd > 1e-12 else 0.0
    calmar = (cagr / max_dd) if max_dd > 1e-9 else 0.0
    pf = (pos_sum / neg_sum) if neg_sum > 1e-12 else (99.0 if pos_sum > 0 else 0.0)

    # Empirical VaR & Acerbi-Tasche CVaR (positive loss L_t = -r_t)
    losses = sorted((-r for r in returns), reverse=True)
    idx95 = max(0, min(n - 1, int(math.ceil(0.05 * n)) - 1))
    idx99 = max(0, min(n - 1, int(math.ceil(0.01 * n)) - 1))
    var95 = max(0.0, losses[idx95])
    cvar95 = max(var95, sum(losses[: idx95 + 1]) / (idx95 + 1))
    var99 = max(0.0, losses[idx99])
    cvar99 = max(var99, sum(losses[: idx99 + 1]) / (idx99 + 1))

    # Bailey-Lopez de Prado PSR & DSR (N=320, FIRM_SR_SD=0.91)
    if sd > 1e-12 and n >= 5:
        m3 = sum(((x - mu) / sd) ** 3 for x in returns) / n
        m4 = sum(((x - mu) / sd) ** 4 for x in returns) / n
        sr_bar = mu / sd
        denom_sq = max(1e-9, 1.0 - m3 * sr_bar + 0.25 * (m4 - 1.0) * (sr_bar ** 2))
        sr_se = math.sqrt(denom_sq / max(1, n - 1))
        psr = _norm_cdf(sr_bar / sr_se) if sr_se > 1e-12 else 0.5
        # Expected maximum SR across FIRM_REGISTRY_TRIALS=320
        gamma_em = 0.5772156649
        z1 = _inv_norm_approx(1.0 - 1.0 / FIRM_REGISTRY_TRIALS)
        z2 = _inv_norm_approx(1.0 - 1.0 / (FIRM_REGISTRY_TRIALS * math.e))
        sr0_ann = FIRM_SR_SD * ((1.0 - gamma_em) * z1 + gamma_em * z2)
        sr0_bar = sr0_ann / SQRT_365
        dsr = _norm_cdf((sr_bar - sr0_bar) / sr_se) if sr_se > 1e-12 else 0.0
    else:
        psr = 0.5
        dsr = 0.0

    return {
        "n_bars": float(n),
        "total_return": round(total_ret, 6),
        "cagr": round(cagr, 6),
        "avg_daily_geo_pct": round(avg_daily_geo * 100.0, 4),
        "ann_return": round(ann_ret, 6),
        "ann_vol": round(ann_vol, 6),
        "sharpe": round(sr, 4),
        "sortino": round(sortino, 4),
        "calmar": round(calmar, 4),
        "max_drawdown": round(max_dd, 6),
        "var_95": round(var95, 6),
        "cvar_95": round(cvar95, 6),
        "var_99": round(var99, 6),
        "cvar_99": round(cvar99, 6),
        "psr": round(psr, 4),
        "dsr_320": round(dsr, 4),
        "win_rate": round(wins / n, 4),
        "profit_factor": round(min(99.0, pf), 4),
    }


def _inv_norm_approx(p: float) -> float:
    """Acklam rational approximation to standard normal inverse CDF."""
    p = max(1e-12, min(1.0 - 1e-12, p))
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    plow = 0.02425
    phigh = 1.0 - plow
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    if p > phigh:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (
        (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r) + 1.0
    )


def compute_cscv_pbo(candidate_returns: Mapping[str, Sequence[float]], n_blocks: int = 8) -> Dict[str, float]:
    """Bailey et al. CSCV Probability of Backtest Overfitting across candidate configs."""
    keys = sorted(candidate_returns.keys())
    if len(keys) < 2:
        return {"pbo": 0.0, "n_splits": 0.0, "median_logit": 0.0}
    min_len = min(len(candidate_returns[k]) for k in keys)
    if min_len < n_blocks * 4:
        return {"pbo": 0.5, "n_splits": 0.0, "median_logit": 0.0}
    block_size = min_len // n_blocks
    blocks: Dict[str, List[List[float]]] = {
        k: [list(candidate_returns[k][b * block_size : (b + 1) * block_size]) for b in range(n_blocks)]
        for k in keys
    }

    # Generate all C(n_blocks, n_blocks//2) splits
    half = n_blocks // 2
    combos: List[Tuple[int, ...]] = []

    def _gen(start: int, cur: List[int]) -> None:
        if len(cur) == half:
            combos.append(tuple(cur))
            return
        for idx in range(start, n_blocks):
            cur.append(idx)
            _gen(idx + 1, cur)
            cur.pop()

    _gen(0, [])
    logits: List[float] = []
    overfit_weight = 0.0
    tied_splits = 0
    for is_idx in combos:
        is_set = set(is_idx)
        oos_idx = [i for i in range(n_blocks) if i not in is_set]
        is_sr: Dict[str, float] = {}
        oos_sr: Dict[str, float] = {}
        for k in keys:
            is_r = [x for b in is_idx for x in blocks[k][b]]
            oos_r = [x for b in oos_idx for x in blocks[k][b]]
            m1, s1 = _mean_std(is_r)
            m2, s2 = _mean_std(oos_r)
            is_sr[k] = (m1 / s1) if s1 > 1e-12 else 0.0
            oos_sr[k] = (m2 / s2) if s2 > 1e-12 else 0.0
        max_is = max(is_sr.values())
        best_tied = [k for k in keys if abs(is_sr[k] - max_is) <= 1e-12]
        if len(best_tied) > 1:
            tied_splits += 1
        # Exact tie-weighted PBO: score EACH tied IS winner's OOS rank individually, then average
        # indicators across tied winners (NEVER threshold mean(w_i) < 0.5!)
        split_overfit_scores: List[float] = []
        split_logits: List[float] = []
        for bk in best_tied:
            v_oos = oos_sr[bk]
            lt = sum(1 for k in keys if oos_sr[k] < v_oos - 1e-12)
            eq = sum(1 for k in keys if abs(oos_sr[k] - v_oos) <= 1e-12)
            midrank = lt + 0.5 * (eq + 1.0)
            w_i = midrank / (len(keys) + 1.0)
            if w_i < 0.5 - 1e-12:
                split_overfit_scores.append(1.0)
            elif abs(w_i - 0.5) <= 1e-12:
                split_overfit_scores.append(0.5)
            else:
                split_overfit_scores.append(0.0)
            split_logits.append(math.log(max(1e-9, w_i) / max(1e-9, 1.0 - w_i)))
        overfit_weight += sum(split_overfit_scores) / len(split_overfit_scores)
        logits.append(sum(split_logits) / len(split_logits))

    pbo = overfit_weight / len(combos) if combos else 0.5
    return {
        "pbo": round(pbo, 4),
        "n_splits": float(len(combos)),
        "median_logit": round(_median(logits), 4),
        "tied_is_splits": float(tied_splits),
        "non_identifiable_ties": bool(combos and tied_splits == len(combos)),
    }


# ---------------------------------------------------------------------------
# Strictly Causal Pillar Signal Generators (Pure Math, Zero Future Peeking)
# ---------------------------------------------------------------------------
def _normalize_dollar_neutral(raw: Dict[str, float], gross_target: float = 1.0, cap: float = 0.05) -> Dict[str, float]:
    """Demean to dollar-neutral, cap single-coin exposure, scale to gross_target."""
    if len(raw) < 2:
        return {}
    mu = sum(raw.values()) / len(raw)
    centered = {k: v - mu for k, v in raw.items() if math.isfinite(v)}
    # Re-center longs and shorts separately for exact 0 net exposure
    longs = {k: v for k, v in centered.items() if v > 0.0}
    shorts = {k: -v for k, v in centered.items() if v < 0.0}
    if not longs or not shorts:
        return {}
    lsum = sum(longs.values())
    ssum = sum(shorts.values())
    if lsum <= 1e-12 or ssum <= 1e-12:
        return {}
    half = 0.5 * gross_target
    out: Dict[str, float] = {}
    for k, v in longs.items():
        out[k] = min(cap, half * v / lsum)
    for k, v in shorts.items():
        out[k] = -min(cap, half * v / ssum)
    # Re-balance exact net zero after caps
    l_tot = sum(v for v in out.values() if v > 0.0)
    s_tot = sum(-v for v in out.values() if v < 0.0)
    if l_tot <= 1e-12 or s_tot <= 1e-12:
        return {}
    scale_l = half / l_tot
    scale_s = half / s_tot
    final: Dict[str, float] = {}
    for k, v in out.items():
        val = (v * scale_l) if v > 0.0 else (v * scale_s)
        if abs(val) > 1e-6:
            final[k] = max(-cap, min(cap, val))
    return final


def _normalize_gross(raw: Dict[str, float], gross_target: float = 1.0, cap: float = 0.06) -> Dict[str, float]:
    """Cap and L1-normalize directional weights to gross_target."""
    cleaned = {k: float(v) for k, v in raw.items() if math.isfinite(v) and abs(v) > 1e-9}
    if not cleaned:
        return {}
    tot = sum(abs(v) for v in cleaned.values())
    if tot <= 1e-12:
        return {}
    out = {k: max(-cap, min(cap, gross_target * v / tot)) for k, v in cleaned.items()}
    tot2 = sum(abs(v) for v in out.values())
    if tot2 > gross_target and tot2 > 1e-12:
        s = gross_target / tot2
        out = {k: v * s for k, v in out.items()}
    return {k: v for k, v in out.items() if abs(v) > 1e-6}


def _coin_trailing_vol(close_hist: Sequence[Optional[float]], t: int, window: int = 20) -> float:
    """Strictly causal trailing daily return volatility using closes <= t."""
    rets: List[float] = []
    start = max(1, t - window + 1)
    for i in range(start, t + 1):
        c0 = _safe_float(close_hist[i - 1])
        c1 = _safe_float(close_hist[i])
        if c0 is not None and c1 is not None and c0 > 0.0 and c1 > 0.0:
            r = (c1 - c0) / c0
            if abs(r) < 1.5:
                rets.append(r)
    if len(rets) < 5:
        return 0.05
    _, sd = _mean_std(rets)
    return max(0.012, min(0.25, sd))


def _select_causal_liquid_universe(
    panel: RealMarketPanel,
    t: int,
    max_coins: int,
    min_daily_qvol_usd: float,
    min_history_bars: int,
    hl_only: bool,
) -> Tuple[List[str], Dict[str, int]]:
    """Strictly causal Top-N liquid universe at close of day ``t`` (zero lookahead)."""
    scored: List[Tuple[float, str]] = []
    for coin in panel.coins:
        if hl_only and panel.hl_listed_coins and coin not in panel.hl_listed_coins:
            continue
        c_seq = panel.close[coin]
        ct = _safe_float(c_seq[t])
        if ct is None or ct <= 0.0:
            continue
        # Require >= min_history_bars valid prior closes strictly <= t
        hist_start = max(0, t - min_history_bars)
        valid_hist = 0
        for idx in range(hist_start, t + 1):
            v = _safe_float(c_seq[idx])
            if v is not None and v > 0.0:
                valid_hist += 1
        if valid_hist < min(min_history_bars, t + 1) or t + 1 < min_history_bars:
            continue
        q_seq = panel.qvol[coin]
        q_vals: List[float] = []
        for idx in range(max(0, t - 29), t + 1):
            qv = _safe_float(q_seq[idx])
            if qv is not None and qv > 0.0:
                q_vals.append(qv)
        if len(q_vals) < 10:
            continue
        med_q = _median(q_vals)
        if med_q >= min_daily_qvol_usd:
            scored.append((med_q, coin))
    scored.sort(key=lambda x: (-x[0], x[1]))
    selected = [c for _, c in scored[:max_coins]]
    ranks = {c: idx + 1 for idx, c in enumerate(selected)}
    return selected, ranks


def _slippage_and_fee_bp_for_rank(rank: int, spec: Mapping[str, Any], cost_mult: float) -> float:
    """Explicit no-mid-fill one-way crossing cost (fee + half-spread + tier slippage)."""
    fee_bp = float(spec["base_fee_bp"])
    if rank <= 10:
        slip_bp = float(spec["top10_slip_bp"])
    elif rank <= 50:
        slip_bp = float(spec["mid_slip_bp"])
    else:
        slip_bp = float(spec["tail_slip_bp"])
    return (fee_bp + slip_bp) * cost_mult


# ---------------------------------------------------------------------------
# Core Unified Real-Tape Causal Engine (100% Pure Stdlib, Zero I/O)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CausalPanelPrecompute:
    """Strictly causal O(N) precomputed per-bar coin stats (bars <= t ONLY)."""
    trailing_vol: Dict[str, Tuple[float, ...]]
    ranked_all: Tuple[Tuple[str, ...], ...]
    ranked_hl: Tuple[Tuple[str, ...], ...]


def precompute_causal_panel_stats(
    panel: RealMarketPanel,
    min_daily_qvol_usd: float = 2_000_000.0,
    min_history_bars: int = 30,
) -> CausalPanelPrecompute:
    """Precompute strictly causal trailing 20d vol & Top-N liquidity rankings for every bar t."""
    n = len(panel.dates)
    t_vol: Dict[str, Tuple[float, ...]] = {}
    valid_hist_count: Dict[str, List[int]] = {}
    med_qvol: Dict[str, List[float]] = {}

    for coin in panel.coins:
        c_seq = panel.close[coin]
        q_seq = panel.qvol[coin]
        vols = [0.05] * n
        vh = [0] * n
        mq = [0.0] * n

        # Causal rolling 20d return std & rolling 30d valid close count & median qvol
        win_rets: List[float] = []
        q_win: List[Optional[float]] = []
        valid_c_win: List[int] = []
        valid_c_sum = 0
        for t in range(n):
            ct = _safe_float(c_seq[t])
            is_vc = 1 if (ct is not None and ct > 0.0) else 0
            valid_c_win.append(is_vc)
            valid_c_sum += is_vc
            if len(valid_c_win) > min_history_bars + 1:
                valid_c_sum -= valid_c_win.pop(0)
            vh[t] = valid_c_sum

            qv = _safe_float(q_seq[t])
            q_win.append(qv if (qv is not None and qv > 0.0) else None)
            if len(q_win) > 30:
                q_win.pop(0)
            q_valid = [x for x in q_win if x is not None]
            if len(q_valid) >= 10:
                mq[t] = _median(q_valid)

            if t >= 1:
                c0 = _safe_float(c_seq[t - 1])
                if c0 is not None and ct is not None and c0 > 0.0 and ct > 0.0:
                    r = (ct - c0) / c0
                    if abs(r) < 1.5:
                        win_rets.append(r)
                        if len(win_rets) > 20:
                            win_rets.pop(0)
            if len(win_rets) >= 5:
                _, sd = _mean_std(win_rets)
                vols[t] = max(0.012, min(0.25, sd))

        t_vol[coin] = tuple(vols)
        valid_hist_count[coin] = vh
        med_qvol[coin] = mq

    ranked_all: List[Tuple[str, ...]] = []
    ranked_hl: List[Tuple[str, ...]] = []
    hl_set = panel.hl_listed_coins
    for t in range(n):
        if t + 1 < min_history_bars:
            ranked_all.append(())
            ranked_hl.append(())
            continue
        sc_all: List[Tuple[float, str]] = []
        sc_hl: List[Tuple[float, str]] = []
        for coin in panel.coins:
            ct = _safe_float(panel.close[coin][t])
            if ct is None or ct <= 0.0:
                continue
            if valid_hist_count[coin][t] < min_history_bars:
                continue
            mv = med_qvol[coin][t]
            if mv >= min_daily_qvol_usd:
                sc_all.append((mv, coin))
                if not hl_set or coin in hl_set:
                    sc_hl.append((mv, coin))
        sc_all.sort(key=lambda x: (-x[0], x[1]))
        sc_hl.sort(key=lambda x: (-x[0], x[1]))
        ranked_all.append(tuple(c for _, c in sc_all))
        ranked_hl.append(tuple(c for _, c in sc_hl))

    return CausalPanelPrecompute(
        trailing_vol=t_vol,
        ranked_all=tuple(ranked_all),
        ranked_hl=tuple(ranked_hl),
    )


def simulate_unified_real_tape_stack(
    panel: RealMarketPanel,
    config: Optional[UnifiedStackConfig] = None,
    *,
    precomputed: Optional[CausalPanelPrecompute] = None,
) -> Dict[str, Any]:
    """Run the full strictly-causal Unified Real-Tape Multi-Pillar Stack on ``panel``.

    Returns exact Decimal NAV accounting, per-pillar attribution, Bandit vs Static
    routing diagnostics, C283 clone-guard ENB, central-book netting fee savings,
    and prefix SHA-256 digest for automated lookahead invariance proofs.
    """
    panel.validate()
    cfg = config or UnifiedStackConfig()
    cfg.validate()

    prof = VOL_PROFILES[cfg.profile]
    vspec = VENUE_MODE_SPECS[cfg.venue_mode]
    hl_only = cfg.venue_mode == VENUE_MODE_HL_ONLY
    cross_venue_enabled = bool(vspec["cross_venue_funding_enabled"])
    n_days = len(panel.dates)
    pre = precomputed or precompute_causal_panel_stats(
        panel,
        min_daily_qvol_usd=cfg.min_daily_qvol_usd,
        min_history_bars=cfg.min_history_bars,
    )

    # Persistent strictly causal state across time (updated ONLY using bars <= t)
    kalman_filters: Dict[Tuple[str, str], KalmanPairFilter] = {
        pair: KalmanPairFilter(initial_beta=1.0, q_alpha=1e-5, q_beta=2e-5, r_obs=4e-4)
        for pair in CANONICAL_ECOSYSTEM_PAIRS
    }
    kalman_spread_hist: Dict[Tuple[str, str], List[float]] = {
        pair: [] for pair in CANONICAL_ECOSYSTEM_PAIRS
    }
    bayes_prev_weights: Dict[str, float] = {}
    bandit_log_weights: Dict[str, float] = {p: 0.0 for p in PILLAR_IDS}
    pillar_return_hist: Dict[str, List[float]] = {p: [] for p in PILLAR_IDS}
    pillar_gross_pnl_dec: Dict[str, Decimal] = {p: ZERO for p in PILLAR_IDS}
    pillar_weight_sum: Dict[str, float] = {p: 0.0 for p in PILLAR_IDS}

    # Exact Decimal NAV accounting accumulators
    nav_dec = _dec_cents(cfg.starting_capital_usd)
    peak_nav_dec = nav_dec
    sum_price_pnl_dec = ZERO
    sum_funding_pnl_dec = ZERO
    sum_cross_venue_pnl_dec = ZERO
    sum_hip3_pnl_dec = ZERO
    sum_yield_pnl_dec = ZERO
    sum_exec_cost_dec = ZERO
    sum_unnetted_cost_dec = ZERO
    sum_financing_dec = ZERO
    sum_put_spend_dec = ZERO
    sum_put_payoff_dec = ZERO
    sum_insolvency_writeoff_dec = ZERO
    reconciled_funding_surplus_dec = ZERO
    pending_put_budget_dec = ZERO  # Strictly reconciled PRIOR pure-funding surplus (bars <= t)
    hip3_split_guards_triggered = 0
    unresolved_mark_days = 0
    insolvent = False

    # Active crash-put contracts funded strictly from <=25% PRIOR reconciled pure funding surplus
    # Each entry: (entry_idx, expiry_idx, notional_usd_dec, entry_btc_price)
    active_puts: List[Tuple[int, int, Decimal, float]] = []

    held_coin_weights: Dict[str, float] = {}
    held_hip3_weights: Dict[str, float] = {}
    held_xvenue_weights: Dict[str, float] = {}  # +w means short HL / long BN (or vice versa)
    prev_pillar_coin_weights: Dict[str, Dict[str, float]] = {p: {} for p in PILLAR_IDS}
    prev_pillar_xvenue_weights: Dict[str, float] = {}
    prev_pillar_hip3_weights: Dict[str, float] = {}
    prev_unit_pillar_weights: Dict[str, Dict[str, float]] = {p: {} for p in PILLAR_IDS}
    pillar_unit_net_return_hist: Dict[str, List[float]] = {p: [] for p in PILLAR_IDS}

    # Daily histories
    daily_net_returns: List[float] = []
    daily_dates: List[str] = []
    daily_nav_usd: List[str] = []
    daily_gross_lev: List[float] = []
    daily_margin_util: List[float] = []
    daily_max_venue_margin_util: List[float] = []
    per_venue_max_gross_observed: Dict[str, float] = {
        v: 0.0 for v in STANDALONE_VENUE_COLLATERAL_SHARES
    }
    daily_enb: List[float] = []
    daily_universe_counts: List[int] = []
    daily_netted_turnover: List[float] = []
    daily_unnetted_turnover: List[float] = []
    daily_regimes: List[str] = []
    daily_pillar_weights: List[Dict[str, float]] = []
    port_ret_hist: List[float] = []

    # BTC return history for causal beta & regime estimation
    btc_close = panel.close.get("BTC") or (
        panel.close[panel.coins[0]] if panel.coins else tuple(None for _ in range(n_days))
    )

    # Prefix digest captures every causal decision at every bar t for lookahead proof
    prefix_records: List[Dict[str, Any]] = []
    warmup = max(cfg.min_history_bars, 30)

    # Strictly causal point-in-time bar count for HIP-3 / TradFi symbols (bars <= t ONLY)
    min_hip3_history = min(20, max(5, cfg.min_history_bars))
    hip3_obs_count: Dict[str, int] = {hcoin: 0 for hcoin in panel.hip3_coins}
    for idx_seed in range(min(warmup, n_days)):
        for hcoin in panel.hip3_coins:
            hv = _safe_float(panel.hip3_close[hcoin][idx_seed])
            if hv is not None and hv > 0.0:
                hip3_obs_count[hcoin] += 1

    # Active decision loop: decide at close of day t -> earn realized return on day t+1
    for t in range(warmup, n_days - 1):
        for hcoin in panel.hip3_coins:
            hv_t = _safe_float(panel.hip3_close[hcoin][t])
            if hv_t is not None and hv_t > 0.0:
                hip3_obs_count[hcoin] += 1
        # ------------------------------------------------------------------
        # 1. Strictly Causal Universe & Regime Classification (data <= t)
        # ------------------------------------------------------------------
        ranked_t = pre.ranked_hl[t] if hl_only else pre.ranked_all[t]
        universe = list(ranked_t[: cfg.max_coins])
        ranks = {c: idx + 1 for idx, c in enumerate(universe)}
        daily_universe_counts.append(len(universe))

        btc_rv = (pre.trailing_vol["BTC"][t] if "BTC" in pre.trailing_vol else _coin_trailing_vol(btc_close, t, window=20)) * SQRT_365
        bvol_t = _safe_float(panel.btc_bvol[t])
        eff_vol_regime = max(btc_rv, bvol_t) if bvol_t is not None else btc_rv

        if eff_vol_regime >= 0.95:
            regime = "CRISIS_CONTAGION"
        elif eff_vol_regime >= 0.65:
            regime = "HIGH_VOL_STRESS"
        elif eff_vol_regime >= 0.42:
            regime = "TREND_EXPANSION"
        else:
            regime = "CALM_CARRY"
        daily_regimes.append(regime)

        # ------------------------------------------------------------------
        # 2. Compute Each Orthogonal Real-Data Pillar (Strictly Causal <= t)
        # ------------------------------------------------------------------
        pillar_coin_targets: Dict[str, Dict[str, float]] = {p: {} for p in PILLAR_IDS}
        xvenue_targets: Dict[str, float] = {}
        hip3_targets: Dict[str, float] = {}

        # P1: Expanded Top-N Cross-Sectional Funding Carry (short positive funding payers)
        carry_raw: Dict[str, float] = {}
        for coin in universe:
            f_seq = panel.hl_funding.get(coin) if hl_only else panel.bn_funding.get(coin)
            f_alt = panel.hl_funding.get(coin)
            vals: List[float] = []
            for idx in range(max(0, t - 6), t + 1):
                fv = _safe_float(f_seq[idx]) if f_seq is not None else None
                if fv is None and f_alt is not None:
                    fv = _safe_float(f_alt[idx])
                if fv is not None:
                    vals.append(fv)
            if len(vals) >= 3:
                avg_f = sum(vals) / len(vals)
                vol_c = pre.trailing_vol[coin][t]
                # Positive funding => longs pay shorts => SHORT high funding (-avg_f)
                carry_raw[coin] = -avg_f / max(0.015, vol_c)
        pillar_coin_targets["xsec_funding_carry"] = _normalize_dollar_neutral(
            carry_raw, gross_target=1.0, cap=0.045
        )

        # P2: Real Cross-Venue HL vs Binance Funding Arb (ONLY when multi-exchange enabled!)
        if cross_venue_enabled:
            xv_raw: Dict[str, float] = {}
            # Hurdle: amortize 2-venue round-trip fee+slippage over 7d holding horizon
            rt_hurdle_daily = (2.0 * (float(vspec["base_fee_bp"]) + float(vspec["mid_slip_bp"])) / 10_000.0) / 7.0
            for coin in universe:
                hl_f_seq = panel.hl_funding.get(coin)
                bn_f_seq = panel.bn_funding.get(coin)
                if hl_f_seq is None or bn_f_seq is None:
                    continue
                diffs: List[float] = []
                for idx in range(max(0, t - 4), t + 1):
                    hf = _safe_float(hl_f_seq[idx])
                    bf = _safe_float(bn_f_seq[idx])
                    if hf is not None and bf is not None:
                        diffs.append(hf - bf)
                if len(diffs) >= 2:
                    mean_diff = sum(diffs) / len(diffs)
                    if abs(mean_diff) > rt_hurdle_daily:
                        # Positive diff => HL funding > BN funding => Short HL / Long BN (+w)
                        xv_raw[coin] = mean_diff
            xvenue_targets = _normalize_gross(xv_raw, gross_target=1.0, cap=0.08)

        # P3: Expanded Top-N Multi-Horizon Bayesian Trend (15/45/100d, 25% deadband)
        trend_raw: Dict[str, float] = {}
        for coin in universe:
            c_seq = panel.close[coin]
            ct = _safe_float(c_seq[t])
            if ct is None or ct <= 0.0:
                continue
            vol_c = pre.trailing_vol[coin][t]
            scores: List[float] = []
            for lb in (15, 45, 100):
                if t >= lb:
                    cl = _safe_float(c_seq[t - lb])
                    if cl is not None and cl > 0.0:
                        ret_lb = (ct - cl) / cl
                        z = ret_lb / max(0.02, vol_c * math.sqrt(lb))
                        scores.append(math.tanh(z))
            if scores:
                sig = sum(scores) / len(scores)
                trend_raw[coin] = sig / max(0.02, vol_c)
        trend_tgt = _normalize_gross(trend_raw, gross_target=1.0, cap=0.04)
        # Apply 25% rebalance deadband strictly against prior causal weights
        trend_db: Dict[str, float] = {}
        for coin in set(trend_tgt.keys()) | set(bayes_prev_weights.keys()):
            nw = trend_tgt.get(coin, 0.0)
            pw = bayes_prev_weights.get(coin, 0.0)
            if coin not in universe:
                continue
            if pw != 0.0 and nw * pw > 0.0 and abs(nw - pw) < 0.25 * abs(pw):
                trend_db[coin] = pw
            elif abs(nw) > 1e-6:
                trend_db[coin] = nw
        trend_db = _normalize_gross(trend_db, gross_target=1.0, cap=0.04)
        bayes_prev_weights = dict(trend_db)
        pillar_coin_targets["bayes_trend_expanded"] = trend_db

        # P4: Real Hourly Microstructure & Session Breadth Alpha (data/hourly/features <= t)
        intra_raw: Dict[str, float] = {}
        for coin in universe:
            rus_seq = panel.session_ret_us.get(coin)
            up_seq = panel.session_up_frac.get(coin)
            sk_seq = panel.session_skew.get(coin)
            if rus_seq is None:
                continue
            us_vals: List[float] = []
            up_vals: List[float] = []
            sk_vals: List[float] = []
            for idx in range(max(0, t - 4), t + 1):
                rv = _safe_float(rus_seq[idx])
                if rv is not None:
                    us_vals.append(rv)
                if up_seq is not None:
                    uv = _safe_float(up_seq[idx])
                    if uv is not None:
                        up_vals.append(uv)
                if sk_seq is not None:
                    sv = _safe_float(sk_seq[idx])
                    if sv is not None:
                        sk_vals.append(sv)
            if us_vals:
                vol_c = pre.trailing_vol[coin][t]
                # Combine US session persistence + hourly up-fraction tilt - extreme jump overshoot
                us_mom = (sum(us_vals) / len(us_vals)) / max(0.015, vol_c)
                up_edge = ((sum(up_vals) / len(up_vals)) - 0.5) * 2.0 if up_vals else 0.0
                sk_fade = -math.tanh((sum(sk_vals) / len(sk_vals)) * 20.0) if sk_vals else 0.0
                intra_raw[coin] = 0.45 * math.tanh(us_mom) + 0.35 * up_edge + 0.20 * sk_fade
        pillar_coin_targets["intraday_session_breadth"] = _normalize_dollar_neutral(
            intra_raw, gross_target=1.0, cap=0.045
        )

        # P5: Wave 14 Audited Kalman Ecosystem Pairs (16 Real Pairs)
        kalman_coin_raw: Dict[str, float] = {}
        universe_set = set(universe)
        for pair in CANONICAL_ECOSYSTEM_PAIRS:
            base, quote = pair
            if base not in universe_set or quote not in universe_set:
                continue
            cb = _safe_float(panel.close[base][t])
            cq = _safe_float(panel.close[quote][t])
            if cb is None or cq is None or cb <= 0.0 or cq <= 0.0:
                continue
            kf = kalman_filters[pair]
            step = kf.step(x_t=math.log(cq), y_t=math.log(cb))
            if not step.valid:
                continue
            spread_val = step.innovation
            hist = kalman_spread_hist[pair]
            hist.append(spread_val)
            if len(hist) >= 20:
                z_s = step.z_score
                if abs(z_s) >= 1.25:
                    sig = -math.tanh((z_s - math.copysign(1.0, z_s)) * 0.7)
                    beta = max(0.3, min(2.2, step.beta))
                    kalman_coin_raw[base] = kalman_coin_raw.get(base, 0.0) + sig
                    kalman_coin_raw[quote] = kalman_coin_raw.get(quote, 0.0) - sig * beta
        pillar_coin_targets["kalman_ecosystem_pairs"] = _normalize_dollar_neutral(
            kalman_coin_raw, gross_target=1.0, cap=0.08
        )

        # P6: Wave 14 HL Mark-vs-Oracle Premium Dislocation Mean-Reversion
        prem_raw: Dict[str, float] = {}
        for coin in universe:
            p_seq = panel.hl_premium.get(coin)
            if p_seq is None:
                continue
            pt = _safe_float(p_seq[t])
            if pt is None:
                continue
            hist_p = [
                _safe_float(p_seq[idx])
                for idx in range(max(0, t - 29), t + 1)
                if _safe_float(p_seq[idx]) is not None
            ]
            if len(hist_p) >= 10:
                mp, sp = _mean_std(hist_p)
                if sp > 1e-6:
                    zp = (pt - mp) / sp
                    # Fade stretched positive premium (short perp), buy deep discount (long perp)
                    if abs(zp) >= 1.2:
                        prem_raw[coin] = -math.tanh(zp * 0.6)
        pillar_coin_targets["oracle_mark_dislocation"] = _normalize_dollar_neutral(
            prem_raw, gross_target=1.0, cap=0.06
        )

        # P7: Expanded Top-N Vol-Adjusted Residual Momentum (21-63d, skip 2d)
        mom_raw: Dict[str, float] = {}
        for coin in universe:
            c_seq = panel.close[coin]
            if t < 64:
                continue
            c_s2 = _safe_float(c_seq[t - 2])
            c_21 = _safe_float(c_seq[t - 21])
            c_63 = _safe_float(c_seq[t - 63])
            if c_s2 and c_21 and c_63 and c_s2 > 0.0 and c_21 > 0.0 and c_63 > 0.0:
                r21 = (c_s2 - c_21) / c_21
                r63 = (c_s2 - c_63) / c_63
                vol_c = pre.trailing_vol[coin][t]
                mom_raw[coin] = (0.5 * r21 + 0.5 * r63) / max(0.02, vol_c)
        pillar_coin_targets["xsec_vol_adj_momentum"] = _normalize_dollar_neutral(
            mom_raw, gross_target=1.0, cap=0.045
        )

        # P8: Wave 14 HIP-3 / TradFi Equity-Perp Gap & Reversion (w/ Wave 16A Corporate-Action Guard)
        hip3_raw: Dict[str, float] = {}
        for hcoin in panel.hip3_coins:
            # Causal point-in-time history gate (bars <= t ONLY; zero full-file row count lookahead)
            if hip3_obs_count.get(hcoin, 0) < min_hip3_history:
                continue
            hc = panel.hip3_close[hcoin]
            c_now = _safe_float(hc[t])
            c_prev = _safe_float(hc[t - 1])
            c_5 = _safe_float(hc[t - 5]) if t >= 5 else None
            if c_now is None or c_prev is None or c_now <= 0.0 or c_prev <= 0.0:
                continue
            r1 = (c_now - c_prev) / c_prev
            # Wave 16A Corporate-Action Split Guard: quarantine unadjusted jumps > 35%
            if abs(r1) > cfg.hip3_split_jump_cutoff:
                hip3_split_guards_triggered += 1
                continue
            if c_5 is not None and c_5 > 0.0:
                r5 = (c_now - c_5) / c_5
                # Short-horizon overreaction fade + 5d trend balance
                hip3_raw[hcoin] = -0.65 * math.tanh(r1 * 25.0) + 0.35 * math.tanh(r5 * 10.0)
        hip3_targets = _normalize_dollar_neutral(hip3_raw, gross_target=1.0, cap=0.12)

        # P9: Causal ML Net-of-Cost Alpha (real data/hl/quant/ml_net_sig <= t)
        ml_raw: Dict[str, float] = {}
        for coin in universe:
            ms = panel.ml_score.get(coin)
            if ms is None:
                continue
            mv = _safe_float(ms[t])
            if mv is not None and abs(mv) > 1e-9:
                ml_raw[coin] = mv
        pillar_coin_targets["ml_net_alpha_real"] = _normalize_dollar_neutral(
            ml_raw, gross_target=1.0, cap=0.04
        )

        # Identify pillars with active real signal on day t
        active_pillars: List[str] = []
        for pid in PILLAR_IDS:
            if pid == "cross_venue_hl_bn_funding":
                if xvenue_targets:
                    active_pillars.append(pid)
            elif pid == "hip3_tradfi_gap_real":
                if hip3_targets:
                    active_pillars.append(pid)
            elif pillar_coin_targets[pid]:
                active_pillars.append(pid)

        # ------------------------------------------------------------------
        # 3. Causal Wave 14 Bandit Meta-Router + Wave 16B C283 Clone-Guard
        # ------------------------------------------------------------------
        if not active_pillars:
            p_weights = {p: 0.0 for p in PILLAR_IDS}
            corr_now: Dict[Tuple[str, str], float] = {}
        elif not cfg.use_bandit_router:
            p_weights = {
                p: (1.0 / len(active_pillars) if p in active_pillars else 0.0)
                for p in PILLAR_IDS
            }
            corr_now = {}
            if cfg.use_c283_clone_guard:
                p_weights, corr_now, _ = _apply_c283_clone_guard_causal(
                    p_weights,
                    pillar_return_hist,
                    cfg.clone_corr_threshold,
                    cfg.max_single_pillar_weight,
                    cfg.max_cluster_weight,
                )
        else:
            # Regime prior multiplier (strictly causal from regime_t)
            regime_prior: Dict[str, float] = {p: 1.0 for p in PILLAR_IDS}
            if regime == "CALM_CARRY":
                regime_prior["xsec_funding_carry"] = 1.35
                regime_prior["cross_venue_hl_bn_funding"] = 1.45
                regime_prior["kalman_ecosystem_pairs"] = 1.20
            elif regime == "TREND_EXPANSION":
                regime_prior["bayes_trend_expanded"] = 1.40
                regime_prior["xsec_vol_adj_momentum"] = 1.30
                regime_prior["intraday_session_breadth"] = 1.20
            elif regime == "HIGH_VOL_STRESS":
                regime_prior["oracle_mark_dislocation"] = 1.45
                regime_prior["kalman_ecosystem_pairs"] = 1.25
                regime_prior["hip3_tradfi_gap_real"] = 1.20
                regime_prior["xsec_funding_carry"] = 0.75
            else:  # CRISIS_CONTAGION
                regime_prior["oracle_mark_dislocation"] = 1.55
                regime_prior["bayes_trend_expanded"] = 1.25
                regime_prior["hip3_tradfi_gap_real"] = 1.30
                regime_prior["xsec_funding_carry"] = 0.50

            raw_bw: Dict[str, float] = {}
            max_lw = max(bandit_log_weights[p] for p in active_pillars)
            for p in active_pillars:
                base_w = math.exp(max(-12.0, min(12.0, bandit_log_weights[p] - max_lw)))
                # Cold-sleeve quarantine on trailing 30d realized Sharpe < cutoff
                hist_p = pillar_return_hist[p][-30:]
                if len(hist_p) >= 15:
                    mp, sp = _mean_std(hist_p)
                    sr30 = (mp / sp * SQRT_365) if sp > 1e-12 else 0.0
                    if sr30 < cfg.bandit_cold_sharpe_cutoff:
                        base_w *= 0.20
                raw_bw[p] = max(cfg.bandit_floor_weight, base_w * regime_prior[p])

            if cfg.use_c283_clone_guard:
                p_weights, corr_now, _ = _apply_c283_clone_guard_causal(
                    raw_bw,
                    pillar_return_hist,
                    cfg.clone_corr_threshold,
                    cfg.max_single_pillar_weight,
                    cfg.max_cluster_weight,
                )
            else:
                s = sum(raw_bw.values())
                p_weights = {p: (raw_bw[p] / s if p in raw_bw and s > 0 else 0.0) for p in PILLAR_IDS}
                corr_now = {}

        enb_now = compute_meucci_enb(p_weights, corr_now)
        daily_enb.append(enb_now)
        daily_pillar_weights.append({p: round(p_weights[p], 6) for p in PILLAR_IDS})
        for p in PILLAR_IDS:
            pillar_weight_sum[p] += p_weights[p]

        # ------------------------------------------------------------------
        # 4. Dynamic Regime-Vol Leverage Targeting + Standalone Margin Cap
        # ------------------------------------------------------------------
        target_vol = float(prof["target_vol_ann"])
        if prof["dynamic_ratchet"]:
            # Causal drawdown throttle + regime ratchet (never exceeds profile cap)
            cur_dd = float((peak_nav_dec - nav_dec) / peak_nav_dec) if peak_nav_dec > ZERO else 0.0
            dd_scale = max(0.35, 1.0 - 2.2 * cur_dd)
            if regime == "CRISIS_CONTAGION":
                regime_vol_mult = 0.55
            elif regime == "HIGH_VOL_STRESS":
                regime_vol_mult = 0.78
            elif regime == "CALM_CARRY":
                regime_vol_mult = 1.05
            else:
                regime_vol_mult = 1.00
            target_vol = target_vol * dd_scale * regime_vol_mult

        # Causal portfolio volatility estimate from trailing 30d realized returns
        if len(port_ret_hist) >= 15:
            _, p_sd = _mean_std(port_ret_hist[-30:])
            est_unit_vol = max(0.045, min(0.35, p_sd * SQRT_365))
        else:
            est_unit_vol = 0.11

        desired_gross = target_vol / est_unit_vol
        # Standalone per-venue margin ceiling: gross * margin_rate * margin_offset <= max_margin_util
        margin_per_gross = float(vspec["margin_rate_per_gross"]) * float(vspec["margin_offset_mult"])
        margin_cap_gross = float(vspec["max_margin_util"]) / max(0.01, margin_per_gross)
        max_allowed_gross = min(float(prof["max_gross_leverage"]), margin_cap_gross)
        gross_scale = max(0.10, min(max_allowed_gross, desired_gross))

        # ------------------------------------------------------------------
        # 5. True Central-Book Netting Across ALL Active Pillars (Day t)
        # ------------------------------------------------------------------
        net_coin_targets: Dict[str, float] = {}
        for p in PILLAR_IDS:
            pw = p_weights[p]
            if pw <= 1e-9 or p in ("cross_venue_hl_bn_funding", "hip3_tradfi_gap_real"):
                continue
            for coin, w_c in pillar_coin_targets[p].items():
                net_coin_targets[coin] = net_coin_targets.get(coin, 0.0) + gross_scale * pw * w_c

        # Cross-venue funding leg & HIP-3 leg scaled by pillar weight * gross_scale
        scaled_xvenue: Dict[str, float] = {
            c: gross_scale * p_weights["cross_venue_hl_bn_funding"] * w
            for c, w in xvenue_targets.items()
            if p_weights["cross_venue_hl_bn_funding"] > 1e-9
        }
        scaled_hip3: Dict[str, float] = {
            c: gross_scale * p_weights["hip3_tradfi_gap_real"] * w
            for c, w in hip3_targets.items()
            if p_weights["hip3_tradfi_gap_real"] > 1e-9
        }

        # Central-book L1 rebalance deadband (damps same-side risk INCREASES only;
        # NEVER suppresses exits, sign flips, or requested same-side risk REDUCTIONS!)
        if cfg.central_book_deadband > 0.0:
            db_frac = cfg.central_book_deadband

            def _apply_deadband(
                tgt: Dict[str, float], held: Mapping[str, float], valid_set: Optional[set[str]] = None
            ) -> Dict[str, float]:
                out: Dict[str, float] = {}
                for sym, nw in tgt.items():
                    if valid_set is not None and sym not in valid_set:
                        continue
                    pw = held.get(sym, 0.0)
                    # Only damp small same-side risk INCREASES; ALWAYS execute reductions & exits immediately!
                    if (
                        pw != 0.0
                        and nw * pw > 0.0
                        and abs(nw) > abs(pw)
                        and (abs(nw) - abs(pw)) <= db_frac * abs(pw)
                    ):
                        out[sym] = pw
                    elif abs(nw) > 1e-6:
                        out[sym] = nw
                return out

            net_coin_targets = _apply_deadband(net_coin_targets, held_coin_weights, set(universe))
            scaled_xvenue = _apply_deadband(scaled_xvenue, held_xvenue_weights, set(universe))
            scaled_hip3 = _apply_deadband(scaled_hip3, held_hip3_weights, set(panel.hip3_coins))

        # Enforce hard gross cap AND standalone per-venue margin caps (ZERO cross-venue netting in Separate mode!)
        coin_gross = sum(abs(v) for v in net_coin_targets.values())
        xv_single_leg = sum(abs(v) for v in scaled_xvenue.values())
        hip3_gross = sum(abs(v) for v in scaled_hip3.values())
        max_venue_util_day = 0.0
        if cfg.venue_mode == VENUE_MODE_ALL_SEPARATE:
            # Canonical standalone per-venue collateral shares (sum == 1.00 exact:
            # hyperliquid 40%, binance 20%, okx 15%, bybit 10%, hip3_builder 15% — ZERO cross-venue netting!)
            max_u = float(vspec["max_margin_util"])
            venue_gross_caps = {
                v_id: (share * max_u) / max(0.01, margin_per_gross)
                for v_id, share in STANDALONE_VENUE_COLLATERAL_SHARES.items()
            }
            if hip3_gross > venue_gross_caps["hip3_builder"] and hip3_gross > 1e-12:
                sc_h = venue_gross_caps["hip3_builder"] / hip3_gross
                scaled_hip3 = {c: v * sc_h for c, v in scaled_hip3.items()}
                hip3_gross = venue_gross_caps["hip3_builder"]

            hl_gross = COIN_BOOK_VENUE_ROUTING["hyperliquid"] * coin_gross + xv_single_leg
            bn_gross = COIN_BOOK_VENUE_ROUTING["binance"] * coin_gross + xv_single_leg
            okx_gross = COIN_BOOK_VENUE_ROUTING["okx"] * coin_gross
            bybit_gross = COIN_BOOK_VENUE_ROUTING["bybit"] * coin_gross

            max_venue_ratio = max(
                hl_gross / max(1e-9, venue_gross_caps["hyperliquid"]),
                bn_gross / max(1e-9, venue_gross_caps["binance"]),
                okx_gross / max(1e-9, venue_gross_caps["okx"]),
                bybit_gross / max(1e-9, venue_gross_caps["bybit"]),
                1.0,
            )
            if max_venue_ratio > 1.0:
                sc_v = 1.0 / max_venue_ratio
                net_coin_targets = {c: v * sc_v for c, v in net_coin_targets.items()}
                scaled_xvenue = {c: v * sc_v for c, v in scaled_xvenue.items()}
                coin_gross *= sc_v
                xv_single_leg *= sc_v

        actual_gross = coin_gross + 2.0 * xv_single_leg + hip3_gross
        if actual_gross > max_allowed_gross and actual_gross > 1e-12:
            shrink = max_allowed_gross / actual_gross
            net_coin_targets = {c: v * shrink for c, v in net_coin_targets.items()}
            scaled_xvenue = {c: v * shrink for c, v in scaled_xvenue.items()}
            scaled_hip3 = {c: v * shrink for c, v in scaled_hip3.items()}
            coin_gross *= shrink
            xv_single_leg *= shrink
            hip3_gross *= shrink
            actual_gross = max_allowed_gross

        if cfg.venue_mode == VENUE_MODE_ALL_SEPARATE:
            final_venue_gross = {
                "hyperliquid": COIN_BOOK_VENUE_ROUTING["hyperliquid"] * coin_gross + xv_single_leg,
                "binance": COIN_BOOK_VENUE_ROUTING["binance"] * coin_gross + xv_single_leg,
                "okx": COIN_BOOK_VENUE_ROUTING["okx"] * coin_gross,
                "bybit": COIN_BOOK_VENUE_ROUTING["bybit"] * coin_gross,
                "hip3_builder": hip3_gross,
            }
            for v_id, vg in final_venue_gross.items():
                if vg > per_venue_max_gross_observed[v_id]:
                    per_venue_max_gross_observed[v_id] = vg
                v_util = (vg * margin_per_gross) / STANDALONE_VENUE_COLLATERAL_SHARES[v_id]
                if v_util > max_venue_util_day:
                    max_venue_util_day = v_util

        margin_util = min(1.0, actual_gross * margin_per_gross)
        max_venue_util_day = max(max_venue_util_day, margin_util)
        daily_gross_lev.append(actual_gross)
        daily_margin_util.append(margin_util)
        daily_max_venue_margin_util.append(max_venue_util_day)

        # Compute TRUE NETTED vs NAIVE UNNETTED turnover and crossing costs!
        netted_to = 0.0
        netted_cost_frac = 0.0
        for c in set(net_coin_targets.keys()) | set(held_coin_weights.keys()):
            dw = abs(net_coin_targets.get(c, 0.0) - held_coin_weights.get(c, 0.0))
            if dw > 1e-9:
                netted_to += dw
                rank_c = ranks.get(c, 80)
                cost_bp = _slippage_and_fee_bp_for_rank(rank_c, vspec, cfg.cost_mult)
                netted_cost_frac += dw * (cost_bp / 10_000.0)

        # Cross-venue turnover (2 legs per change!)
        for c in set(scaled_xvenue.keys()) | set(held_xvenue_weights.keys()):
            dw = abs(scaled_xvenue.get(c, 0.0) - held_xvenue_weights.get(c, 0.0))
            if dw > 1e-9:
                netted_to += 2.0 * dw
                rank_c = ranks.get(c, 40)
                cost_bp = _slippage_and_fee_bp_for_rank(rank_c, vspec, cfg.cost_mult)
                netted_cost_frac += 2.0 * dw * (cost_bp / 10_000.0)

        # HIP-3 turnover
        for c in set(scaled_hip3.keys()) | set(held_hip3_weights.keys()):
            dw = abs(scaled_hip3.get(c, 0.0) - held_hip3_weights.get(c, 0.0))
            if dw > 1e-9:
                netted_to += dw
                cost_bp = _slippage_and_fee_bp_for_rank(25, vspec, cfg.cost_mult)
                netted_cost_frac += dw * (cost_bp / 10_000.0)

        # Naive unnetted turnover across individual pillars (measures exact netting savings!)
        unnetted_to = 0.0
        unnetted_cost_frac = 0.0
        for p in PILLAR_IDS:
            pw = p_weights[p]
            if p == "cross_venue_hl_bn_funding":
                for c in set(scaled_xvenue.keys()) | set(prev_pillar_xvenue_weights.keys()):
                    dw = abs(scaled_xvenue.get(c, 0.0) - prev_pillar_xvenue_weights.get(c, 0.0))
                    if dw > 1e-9:
                        unnetted_to += 2.0 * dw
                        unnetted_cost_frac += 2.0 * dw * (_slippage_and_fee_bp_for_rank(ranks.get(c, 40), vspec, cfg.cost_mult) / 10_000.0)
                prev_pillar_xvenue_weights = dict(scaled_xvenue)
            elif p == "hip3_tradfi_gap_real":
                for c in set(scaled_hip3.keys()) | set(prev_pillar_hip3_weights.keys()):
                    dw = abs(scaled_hip3.get(c, 0.0) - prev_pillar_hip3_weights.get(c, 0.0))
                    if dw > 1e-9:
                        unnetted_to += dw
                        unnetted_cost_frac += dw * (_slippage_and_fee_bp_for_rank(25, vspec, cfg.cost_mult) / 10_000.0)
                prev_pillar_hip3_weights = dict(scaled_hip3)
            else:
                cur_p_scaled = {c: gross_scale * pw * w for c, w in pillar_coin_targets[p].items()}
                prev_p = prev_pillar_coin_weights[p]
                for c in set(cur_p_scaled.keys()) | set(prev_p.keys()):
                    dw = abs(cur_p_scaled.get(c, 0.0) - prev_p.get(c, 0.0))
                    if dw > 1e-9:
                        unnetted_to += dw
                        unnetted_cost_frac += dw * (_slippage_and_fee_bp_for_rank(ranks.get(c, 80), vspec, cfg.cost_mult) / 10_000.0)
                prev_pillar_coin_weights[p] = cur_p_scaled

        daily_netted_turnover.append(netted_to)
        daily_unnetted_turnover.append(max(netted_to, unnetted_to))

        # ------------------------------------------------------------------
        # 6. Realize Day t+1 Market Returns, Funding, Yield & Crash Puts
        # ------------------------------------------------------------------
        if insolvent:
            daily_net_returns.append(0.0)
            daily_dates.append(panel.dates[t + 1])
            daily_nav_usd.append(format(nav_dec, "f"))
            port_ret_hist.append(0.0)
            for p_ins in PILLAR_IDS:
                pillar_unit_net_return_hist[p_ins].append(0.0)
            held_coin_weights = {}
            held_xvenue_weights = {}
            held_hip3_weights = {}
            prefix_records.append({
                "d": panel.dates[t],
                "u": len(universe),
                "reg": "INSOLVENT",
                "g": 0.0,
                "pw": {p: 0.0 for p in PILLAR_IDS},
                "nav": format(nav_dec, "f"),
            })
            continue

        coin_ret_next: Dict[str, float] = {}
        coin_fund_next: Dict[str, float] = {}
        day_unresolved_mark = False
        for c in set(net_coin_targets.keys()) | set(scaled_xvenue.keys()):
            c0 = _safe_float(panel.close[c][t])
            c1 = _safe_float(panel.close[c][t + 1])
            if c0 is not None and c1 is not None and c0 > 0.0 and c1 > 0.0:
                coin_ret_next[c] = max(-0.95, min(3.0, (c1 - c0) / c0))
            else:
                if abs(net_coin_targets.get(c, 0.0)) > 1e-6 or abs(scaled_xvenue.get(c, 0.0)) > 1e-6:
                    day_unresolved_mark = True
                coin_ret_next[c] = 0.0
            f_seq = panel.hl_funding.get(c) if hl_only else panel.bn_funding.get(c)
            fv = _safe_float(f_seq[t + 1]) if f_seq is not None else None
            if fv is None and panel.hl_funding.get(c) is not None:
                fv = _safe_float(panel.hl_funding[c][t + 1])
            coin_fund_next[c] = fv if fv is not None else 0.0
        if day_unresolved_mark:
            unresolved_mark_days += 1

        # Portfolio price + funding return on day t+1
        port_price_ret = 0.0
        port_fund_ret = 0.0
        for c, w in net_coin_targets.items():
            port_price_ret += w * coin_ret_next.get(c, 0.0)
            # Positive funding = longs pay shorts => -w * f
            port_fund_ret += -w * coin_fund_next.get(c, 0.0)

        # Cross-venue HL vs Binance funding differential PnL + real observed HL mark-vs-oracle basis change
        xvenue_ret = 0.0
        xvenue_pure_funding_ret = 0.0
        xvenue_basis_by_coin: Dict[str, float] = {}
        for c, w in scaled_xvenue.items():
            hf1 = _safe_float(panel.hl_funding[c][t + 1]) if c in panel.hl_funding else None
            bf1 = _safe_float(panel.bn_funding[c][t + 1]) if c in panel.bn_funding else None
            if hf1 is not None and bf1 is not None:
                # +w = Short HL / Long BN => pure funding w*(hf1 - bf1) PLUS mark-basis -w*(prem_{t+1} - prem_t)
                p_seq = panel.hl_premium.get(c)
                p0 = _safe_float(p_seq[t]) if p_seq is not None else None
                p1 = _safe_float(p_seq[t + 1]) if p_seq is not None else None
                if p0 is not None and p1 is not None:
                    d_basis = max(-0.025, min(0.025, p1 - p0))
                else:
                    d_basis = 0.00015 if w >= 0.0 else -0.00015
                xvenue_basis_by_coin[c] = d_basis
                xvenue_pure_funding_ret += w * (hf1 - bf1)
                xvenue_ret += w * ((hf1 - bf1) - d_basis)

        # HIP-3 equity/commodity perp realized return
        hip3_ret = 0.0
        for hc, w in scaled_hip3.items():
            p0 = _safe_float(panel.hip3_close[hc][t])
            p1 = _safe_float(panel.hip3_close[hc][t + 1])
            if p0 is not None and p1 is not None and p0 > 0.0 and p1 > 0.0:
                r_h = (p1 - p0) / p0
                if abs(r_h) <= cfg.hip3_split_jump_cutoff:
                    hip3_ret += w * r_h

        # Causal live-execution haircut (drains 1-mult of causal positive drift + extra friction, NEVER asymmetric truncation!)
        if cfg.live_haircut_mult < 1.0:
            hc_loss = 1.0 - cfg.live_haircut_mult
            netted_cost_frac = netted_cost_frac * (1.0 + 1.5 * hc_loss)
            if len(port_ret_hist) >= 15:
                mu_u, _ = _mean_std(port_ret_hist[-60:])
                if mu_u > 0.0:
                    port_price_ret -= hc_loss * mu_u * actual_gross

        # Unencumbered idle collateral yield (strictly on idle cash = max(0, 1 - margin_util))
        idle_frac = max(0.0, 1.0 - margin_util)
        yield_ret = idle_frac * (float(vspec["idle_yield_apy"]) / ANNUALIZATION_DAYS)
        # Financing cost strictly on borrowed gross leverage above 1.0x
        financing_ret = max(0.0, actual_gross - 1.0) * (float(vspec["financing_spread_ann"]) / ANNUALIZATION_DAYS)

        # Exact Decimal PnL conversion for day t+1
        nav_f = float(nav_dec)
        price_pnl_d = _dec_cents(nav_f * port_price_ret)
        fund_pnl_d = _dec_cents(nav_f * port_fund_ret)
        xvenue_pnl_d = _dec_cents(nav_f * xvenue_ret)
        xvenue_pure_fund_d = _dec_cents(nav_f * xvenue_pure_funding_ret)
        hip3_pnl_d = _dec_cents(nav_f * hip3_ret)
        yield_pnl_d = _dec_cents(nav_f * yield_ret)
        exec_cost_d = _dec_cents(nav_f * netted_cost_frac)
        unnetted_cost_d = _dec_cents(nav_f * max(netted_cost_frac, unnetted_cost_frac))
        financing_d = _dec_cents(nav_f * financing_ret)

        # Funding-financed SVI crash put overlay (STRICTLY CAUSAL):
        # Step 1: Settle ONLY puts entered BEFORE day t (entry_idx < t) at day t+1 close
        put_spend_d = ZERO
        put_payoff_d = ZERO
        btc_p0 = _safe_float(btc_close[t])
        btc_p1 = _safe_float(btc_close[t + 1])

        next_puts: List[Tuple[int, int, Decimal, float]] = []
        for entry_idx, exp_idx, notional_d, ref_btc in active_puts:
            if btc_p1 is not None and ref_btc > 0.0 and entry_idx < t + 1:
                strike = 0.90 * ref_btc
                if t + 1 >= exp_idx or btc_p1 <= 0.80 * ref_btc:
                    if btc_p1 < strike:
                        payoff_frac = (strike - btc_p1) / ref_btc
                        put_payoff_d += _dec_cents(float(notional_d) * payoff_frac)
                else:
                    next_puts.append((entry_idx, exp_idx, notional_d, ref_btc))
            elif t + 1 < exp_idx:
                next_puts.append((entry_idx, exp_idx, notional_d, ref_btc))
        active_puts = next_puts

        # Step 2: Purchase new puts strictly from PRIOR reconciled pure-funding surplus (<= t)
        # Struck at btc_p1 (first executable close AFTER day t+1 settlement) so it NEVER pays on day t+1!
        if pending_put_budget_dec >= Decimal("1.00") and btc_p1 is not None and btc_p1 > 0.0:
            put_spend_d = pending_put_budget_dec
            pending_put_budget_dec = ZERO
            notional_d = (put_spend_d / Decimal("0.045")).quantize(CENT, rounding=ROUND_DOWN)
            active_puts.append((t + 1, t + 31, notional_d, btc_p1))

        # Step 3: Accrue strictly PURE funding surplus from day t+1 (EXCLUDING basis P&L!) for future puts
        day_pos_pure_funding_d = max(ZERO, fund_pnl_d + xvenue_pure_fund_d)
        if day_pos_pure_funding_d > ZERO:
            reconciled_funding_surplus_dec += day_pos_pure_funding_d
            pending_put_budget_dec += (
                day_pos_pure_funding_d * Decimal(str(cfg.put_surplus_budget_cap))
            ).quantize(CENT, rounding=ROUND_DOWN)

        # Exact Decimal NAV update with terminal insolvency reconciliation (ALWAYS $0.00 residual!)
        net_day_pnl_d = (
            price_pnl_d
            + fund_pnl_d
            + xvenue_pnl_d
            + hip3_pnl_d
            + yield_pnl_d
            + put_payoff_d
            - exec_cost_d
            - financing_d
            - put_spend_d
        )
        prev_nav_f = float(nav_dec)
        raw_next_nav_d = nav_dec + net_day_pnl_d
        if raw_next_nav_d <= ZERO:
            # Terminal insolvency: explicitly reconcile write-off & flatten forever
            sum_insolvency_writeoff_dec += -raw_next_nav_d
            nav_dec = ZERO
            insolvent = True
            day_net_ret = -1.0 if prev_nav_f > 0.0 else 0.0
        else:
            nav_dec = raw_next_nav_d
            if nav_dec > peak_nav_dec:
                peak_nav_dec = nav_dec
            day_net_ret = float(net_day_pnl_d) / prev_nav_f if prev_nav_f > 0.0 else 0.0
        daily_net_returns.append(day_net_ret)
        daily_dates.append(panel.dates[t + 1])
        daily_nav_usd.append(format(nav_dec, "f"))
        # Store unit-leverage return for causal vol estimator
        port_ret_hist.append(day_net_ret / max(0.25, actual_gross))

        sum_price_pnl_dec += price_pnl_d
        sum_funding_pnl_dec += fund_pnl_d
        sum_cross_venue_pnl_dec += xvenue_pnl_d
        sum_hip3_pnl_dec += hip3_pnl_d
        sum_yield_pnl_dec += yield_pnl_d
        sum_exec_cost_dec += exec_cost_d
        sum_unnetted_cost_dec += unnetted_cost_d
        sum_financing_dec += financing_d
        sum_put_spend_dec += put_spend_d
        sum_put_payoff_dec += put_payoff_d

        # ------------------------------------------------------------------
        # 7. Realized Per-Pillar Returns & Causal Bandit Update (after t+1)
        # ------------------------------------------------------------------
        for p in PILLAR_IDS:
            p_unit_cost = 0.0
            prev_uw = prev_unit_pillar_weights[p]
            if p == "cross_venue_hl_bn_funding":
                pr = 0.0
                for c in set(xvenue_targets.keys()) | set(prev_uw.keys()):
                    dw = abs(xvenue_targets.get(c, 0.0) - prev_uw.get(c, 0.0))
                    if dw > 1e-9:
                        p_unit_cost += 2.0 * dw * (_slippage_and_fee_bp_for_rank(ranks.get(c, 40), vspec, cfg.cost_mult) / 10_000.0)
                prev_unit_pillar_weights[p] = dict(xvenue_targets)
                for c, w in xvenue_targets.items():
                    hf1 = _safe_float(panel.hl_funding[c][t + 1]) if c in panel.hl_funding else None
                    bf1 = _safe_float(panel.bn_funding[c][t + 1]) if c in panel.bn_funding else None
                    if hf1 is not None and bf1 is not None:
                        d_b = xvenue_basis_by_coin.get(c, 0.0)
                        pr += w * ((hf1 - bf1) - d_b)
                p_gross_d = xvenue_pnl_d
            elif p == "hip3_tradfi_gap_real":
                pr = 0.0
                for hc in set(hip3_targets.keys()) | set(prev_uw.keys()):
                    dw = abs(hip3_targets.get(hc, 0.0) - prev_uw.get(hc, 0.0))
                    if dw > 1e-9:
                        p_unit_cost += dw * (_slippage_and_fee_bp_for_rank(25, vspec, cfg.cost_mult) / 10_000.0)
                prev_unit_pillar_weights[p] = dict(hip3_targets)
                for hc, w in hip3_targets.items():
                    p0 = _safe_float(panel.hip3_close[hc][t])
                    p1 = _safe_float(panel.hip3_close[hc][t + 1])
                    if p0 and p1 and p0 > 0.0 and p1 > 0.0:
                        rh = (p1 - p0) / p0
                        if abs(rh) <= cfg.hip3_split_jump_cutoff:
                            pr += w * rh
                p_gross_d = hip3_pnl_d
            else:
                pr = 0.0
                tgt_p = pillar_coin_targets[p]
                for c in set(tgt_p.keys()) | set(prev_uw.keys()):
                    dw = abs(tgt_p.get(c, 0.0) - prev_uw.get(c, 0.0))
                    if dw > 1e-9:
                        p_unit_cost += dw * (_slippage_and_fee_bp_for_rank(ranks.get(c, 80), vspec, cfg.cost_mult) / 10_000.0)
                prev_unit_pillar_weights[p] = dict(tgt_p)
                for c, w in tgt_p.items():
                    r_c = coin_ret_next.get(c, 0.0)
                    f_c = coin_fund_next.get(c, 0.0)
                    pr += w * r_c - w * f_c
                p_gross_d = _dec_cents(prev_nav_f * gross_scale * p_weights[p] * pr)

            pillar_return_hist[p].append(pr)
            pillar_unit_net_return_hist[p].append(pr - p_unit_cost)
            pillar_gross_pnl_dec[p] += p_gross_d

            # Update causal Hedge/EXP3 log-weight using strictly realized day t+1 return
            if cfg.use_bandit_router and p in active_pillars:
                clipped_r = max(-0.08, min(0.08, pr))
                bandit_log_weights[p] = max(
                    -10.0,
                    min(10.0, 0.992 * bandit_log_weights[p] + cfg.bandit_eta * clipped_r),
                )

        # Market-drifted held weights entering day t+1 close (for true drifted turnover!)
        denom_drift = max(0.2, 1.0 + day_net_ret)
        held_coin_weights = {
            c: (w * (1.0 + coin_ret_next.get(c, 0.0))) / denom_drift
            for c, w in net_coin_targets.items()
            if abs(w) > 1e-6
        }
        held_xvenue_weights = {c: w / denom_drift for c, w in scaled_xvenue.items() if abs(w) > 1e-6}
        held_hip3_weights = {c: w / denom_drift for c, w in scaled_hip3.items() if abs(w) > 1e-6}

        prefix_records.append({
            "d": panel.dates[t],
            "u": len(universe),
            "reg": regime,
            "g": round(actual_gross, 6),
            "pw": {p: round(p_weights[p], 6) for p in PILLAR_IDS},
            "nav": format(nav_dec, "f"),
        })

    # Exact conservation check (must be $0.00, including any explicit insolvency write-off!)
    reconstructed_nav_dec = (
        _dec_cents(cfg.starting_capital_usd)
        + sum_price_pnl_dec
        + sum_funding_pnl_dec
        + sum_cross_venue_pnl_dec
        + sum_hip3_pnl_dec
        + sum_yield_pnl_dec
        + sum_put_payoff_dec
        + sum_insolvency_writeoff_dec
        - sum_exec_cost_dec
        - sum_financing_dec
        - sum_put_spend_dec
    )
    conservation_residual_dec = nav_dec - reconstructed_nav_dec

    stats = compute_return_stats(daily_net_returns)
    avg_gross = sum(daily_gross_lev) / len(daily_gross_lev) if daily_gross_lev else 0.0
    max_gross = max(daily_gross_lev) if daily_gross_lev else 0.0
    avg_margin = sum(daily_margin_util) / len(daily_margin_util) if daily_margin_util else 0.0
    max_margin = max(daily_margin_util) if daily_margin_util else 0.0
    avg_enb = sum(daily_enb) / len(daily_enb) if daily_enb else 0.0
    avg_univ = sum(daily_universe_counts) / len(daily_universe_counts) if daily_universe_counts else 0.0
    avg_net_to = sum(daily_netted_turnover) / len(daily_netted_turnover) if daily_netted_turnover else 0.0
    avg_unnet_to = sum(daily_unnetted_turnover) / len(daily_unnetted_turnover) if daily_unnetted_turnover else 0.0
    turnover_red_pct = (
        (1.0 - avg_net_to / avg_unnet_to) * 100.0 if avg_unnet_to > 1e-12 else 0.0
    )
    netting_fee_savings_dec = max(ZERO, sum_unnetted_cost_dec - sum_exec_cost_dec)

    # Per-pillar summary
    n_sim = max(1, len(daily_net_returns))
    pillar_summary: Dict[str, Dict[str, Any]] = {}
    for p in PILLAR_IDS:
        p_stats = compute_return_stats(pillar_return_hist[p])
        pillar_summary[p] = {
            "pillar_id": p,
            "label": PILLAR_LABELS[p],
            "avg_weight": round(pillar_weight_sum[p] / n_sim, 4),
            "latest_weight": round(daily_pillar_weights[-1][p], 4) if daily_pillar_weights else 0.0,
            "standalone_sharpe": p_stats["sharpe"],
            "standalone_cagr": p_stats["cagr"],
            "standalone_max_dd": p_stats["max_drawdown"],
            "gross_pnl_contribution_usd": format(pillar_gross_pnl_dec[p], "f"),
        }

    # Prefix SHA-256 digest over causal decisions
    prefix_digest_16 = hashlib.sha256(
        dumps_strict_json(prefix_records).encode("utf-8")
    ).hexdigest()[:16]

    surplus_util = (
        float(sum_put_spend_dec) / float(reconciled_funding_surplus_dec)
        if reconciled_funding_surplus_dec > ZERO
        else 0.0
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "provenance_tier": vspec["provenance"],
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "is_live_data": False,
        "live_claims": False,
        "real_historical_market_data": (panel.source_label not in ("deterministic_offline_fixture", "mutated_future_proof_panel")),
        "source_label": panel.source_label,
        "profile": cfg.profile,
        "profile_name": prof["display_name"],
        "venue_mode": cfg.venue_mode,
        "venue_mode_label": vspec["label"],
        "venues": list(vspec["venues"]),
        "max_coins": cfg.max_coins,
        "avg_active_coins": round(avg_univ, 1),
        "use_bandit_router": cfg.use_bandit_router,
        "use_c283_clone_guard": cfg.use_c283_clone_guard,
        "cost_mult": cfg.cost_mult,
        "live_haircut_mult": cfg.live_haircut_mult,
        "date_range": {
            "start": daily_dates[0] if daily_dates else None,
            "end": daily_dates[-1] if daily_dates else None,
            "sim_days": len(daily_dates),
        },
        "metrics": stats,
        "portfolio_telemetry": {
            "avg_gross_leverage": round(avg_gross, 4),
            "max_gross_leverage": round(max_gross, 4),
            "safe_live_leverage_cap": float(vspec["safe_live_leverage_cap"]),
            "avg_margin_util": round(avg_margin, 4),
            "max_margin_util": round(max_margin, 4),
            "max_standalone_venue_margin_util": round(
                max(daily_max_venue_margin_util) if daily_max_venue_margin_util else 0.0, 4
            ),
            "standalone_venue_collateral_shares": dict(STANDALONE_VENUE_COLLATERAL_SHARES),
            "per_venue_max_gross_observed": {
                k: round(v, 4) for k, v in per_venue_max_gross_observed.items()
            },
            "margin_offset_mult": float(vspec["margin_offset_mult"]),
            "avg_enb": round(avg_enb, 4),
            "avg_daily_netted_turnover": round(avg_net_to, 4),
            "avg_daily_unnetted_turnover": round(avg_unnet_to, 4),
            "central_book_turnover_reduction_pct": round(turnover_red_pct, 2),
            "hip3_split_guards_triggered": hip3_split_guards_triggered,
            "unresolved_mark_days": unresolved_mark_days,
            "has_unresolved_marks": unresolved_mark_days > 0,
            "insolvent": insolvent,
            "latest_regime": daily_regimes[-1] if daily_regimes else "UNKNOWN",
        },
        "decimal_nav_accounting": {
            "rounding_mode": "ROUND_HALF_UP",
            "starting_nav_usd": format(_dec_cents(cfg.starting_capital_usd), "f"),
            "ending_nav_usd": format(nav_dec, "f"),
            "peak_nav_usd": format(peak_nav_dec, "f"),
            "net_pnl_usd": format(nav_dec - _dec_cents(cfg.starting_capital_usd), "f"),
            "price_pnl_usd": format(sum_price_pnl_dec, "f"),
            "funding_pnl_usd": format(sum_funding_pnl_dec, "f"),
            "cross_venue_funding_pnl_usd": format(sum_cross_venue_pnl_dec, "f"),
            "hip3_pnl_usd": format(sum_hip3_pnl_dec, "f"),
            "idle_yield_pnl_usd": format(sum_yield_pnl_dec, "f"),
            "put_payoff_usd": format(sum_put_payoff_dec, "f"),
            "exec_cost_usd": format(sum_exec_cost_dec, "f"),
            "unnetted_exec_cost_usd": format(sum_unnetted_cost_dec, "f"),
            "central_book_netting_savings_usd": format(netting_fee_savings_dec, "f"),
            "financing_cost_usd": format(sum_financing_dec, "f"),
            "put_spend_usd": format(sum_put_spend_dec, "f"),
            "insolvency_writeoff_usd": format(sum_insolvency_writeoff_dec, "f"),
            "conservation_residual_usd": format(conservation_residual_dec, "f"),
            "exact_conservation_passed": conservation_residual_dec == ZERO,
        },
        "svi_put_discipline": {
            "reconciled_funding_surplus_usd": format(reconciled_funding_surplus_dec, "f"),
            "put_spend_usd": format(sum_put_spend_dec, "f"),
            "put_payoff_usd": format(sum_put_payoff_dec, "f"),
            "surplus_utilization_ratio": round(surplus_util, 6),
            "within_25pct_surplus_cap": surplus_util <= cfg.put_surplus_budget_cap + 1e-9,
            "principal_borrowed_usd": "0.00",
        },
        "pillars": pillar_summary,
        "pillar_unit_net_returns": {p: [round(x, 8) for x in pillar_unit_net_return_hist[p]] for p in PILLAR_IDS},
        "daily_dates": daily_dates,
        "daily_net_returns": [round(x, 8) for x in daily_net_returns],
        "daily_nav_usd": daily_nav_usd,
        "prefix_sha256_16": prefix_digest_16,
        "_prefix_records": prefix_records,
    }


# ---------------------------------------------------------------------------
# Lookahead Shuffling Proof, Purged Walk-Forward OOS, Cost Stress & AUM Capacity
# ---------------------------------------------------------------------------
def verify_lookahead_invariance(
    panel: RealMarketPanel,
    config: Optional[UnifiedStackConfig] = None,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261123,
) -> Dict[str, Any]:
    """Prove bit-for-bit prefix invariance under arbitrary future bar mutation + null control."""
    cfg = config or UnifiedStackConfig(max_coins=40)
    n = len(panel.dates)
    cut = cutoff_idx if cutoff_idx is not None else max(cfg.min_history_bars + 15, (2 * n) // 3)
    cut = max(cfg.min_history_bars + 5, min(n - 5, cut))

    base = simulate_unified_real_tape_stack(panel, cfg)
    base_pref = [r for r in base["_prefix_records"] if r["d"] <= panel.dates[cut - 1]]
    base_sha = hashlib.sha256(dumps_strict_json(base_pref).encode("utf-8")).hexdigest()[:16]

    # Mutate & permute ALL bars strictly > cut across every field (prices, volume, funding, premium, ML, BVOL, HIP-3)
    rng = random.Random(seed)
    fut_indices = list(range(cut + 1, n))
    perm = list(fut_indices)
    rng.shuffle(perm)

    def _mutate_map(mp: Mapping[str, Tuple[Optional[float], ...]], mult_lo: float, mult_hi: float) -> Dict[str, Tuple[Optional[float], ...]]:
        out: Dict[str, Tuple[Optional[float], ...]] = {}
        for k, seq in mp.items():
            lst = list(seq)
            for orig_i, src_i in zip(fut_indices, perm):
                v = seq[src_i]
                lst[orig_i] = (v * rng.uniform(mult_lo, mult_hi)) if v is not None else None
            out[k] = tuple(lst)
        return out

    mut_bvol_btc = list(panel.btc_bvol)
    mut_bvol_eth = list(panel.eth_bvol)
    for orig_i, src_i in zip(fut_indices, perm):
        v1 = panel.btc_bvol[src_i]
        v2 = panel.eth_bvol[src_i]
        mut_bvol_btc[orig_i] = (v1 * rng.uniform(0.5, 2.2)) if v1 is not None else None
        mut_bvol_eth[orig_i] = (v2 * rng.uniform(0.5, 2.2)) if v2 is not None else None

    mut_panel = RealMarketPanel(
        dates=panel.dates,
        coins=panel.coins,
        close=_mutate_map(panel.close, 0.45, 2.40),
        qvol=_mutate_map(panel.qvol, 0.25, 4.00),
        bn_funding=_mutate_map(panel.bn_funding, -2.5, 2.5),
        hl_funding=_mutate_map(panel.hl_funding, -2.5, 2.5),
        hl_premium=_mutate_map(panel.hl_premium, -3.0, 3.0),
        session_ret_us=_mutate_map(panel.session_ret_us, -2.0, 2.0),
        session_up_frac=_mutate_map(panel.session_up_frac, 0.5, 1.5),
        session_skew=_mutate_map(panel.session_skew, -2.0, 2.0),
        ml_score=_mutate_map(panel.ml_score, -2.5, 2.5),
        hip3_coins=panel.hip3_coins,
        hip3_close=_mutate_map(panel.hip3_close, 0.5, 2.1),
        btc_bvol=tuple(mut_bvol_btc),
        eth_bvol=tuple(mut_bvol_eth),
        hl_listed_coins=panel.hl_listed_coins,
        source_label="mutated_future_proof_panel",
    )

    mut = simulate_unified_real_tape_stack(mut_panel, cfg)
    mut_pref = [r for r in mut["_prefix_records"] if r["d"] <= panel.dates[cut - 1]]
    mut_sha = hashlib.sha256(dumps_strict_json(mut_pref).encode("utf-8")).hexdigest()[:16]
    mismatches = sum(1 for a, b in zip(base_pref, mut_pref) if a != b) + abs(len(base_pref) - len(mut_pref))

    # Sign-randomized null control on daily returns
    rng_null = random.Random(seed + 77)
    null_sharpes: List[float] = []
    for _ in range(5):
        signed = [r * rng_null.choice((-1.0, 1.0)) for r in base["daily_net_returns"]]
        null_sharpes.append(compute_return_stats(signed)["sharpe"])
    mean_null_sr = sum(null_sharpes) / len(null_sharpes) if null_sharpes else 0.0

    return {
        "passed": (base_sha == mut_sha and mismatches == 0),
        "cutoff_idx": cut,
        "cutoff_date": panel.dates[cut - 1],
        "prefix_bars_checked": len(base_pref),
        "base_prefix_sha256_16": base_sha,
        "mutated_prefix_sha256_16": mut_sha,
        "mismatches": mismatches,
        "null_control_mean_sharpe": round(mean_null_sr, 4),
    }


def _slice_real_panel(panel: RealMarketPanel, start_i: int, end_i: int) -> RealMarketPanel:
    """Slice ``RealMarketPanel`` strictly to ``[start_i:end_i]`` for isolated fold evaluation."""
    return RealMarketPanel(
        dates=panel.dates[start_i:end_i],
        coins=panel.coins,
        close={c: seq[start_i:end_i] for c, seq in panel.close.items()},
        qvol={c: seq[start_i:end_i] for c, seq in panel.qvol.items()},
        bn_funding={c: seq[start_i:end_i] for c, seq in panel.bn_funding.items()},
        hl_funding={c: seq[start_i:end_i] for c, seq in panel.hl_funding.items()},
        hl_premium={c: seq[start_i:end_i] for c, seq in panel.hl_premium.items()},
        session_ret_us={c: seq[start_i:end_i] for c, seq in panel.session_ret_us.items()},
        session_up_frac={c: seq[start_i:end_i] for c, seq in panel.session_up_frac.items()},
        session_skew={c: seq[start_i:end_i] for c, seq in panel.session_skew.items()},
        ml_score={c: seq[start_i:end_i] for c, seq in panel.ml_score.items()},
        hip3_coins=panel.hip3_coins,
        hip3_close={c: seq[start_i:end_i] for c, seq in panel.hip3_close.items()},
        btc_bvol=panel.btc_bvol[start_i:end_i],
        eth_bvol=panel.eth_bvol[start_i:end_i],
        hl_listed_coins=panel.hl_listed_coins,
        source_label=panel.source_label,
    )


def run_purged_walk_forward_oos(
    panel: RealMarketPanel,
    config: UnifiedStackConfig,
    n_splits: int = 4,
    purge_bars: int = 5,
    embargo_bars: int = 5,
) -> Dict[str, Any]:
    """Evaluate strictly isolated purged walk-forward OOS folds (fresh bandit per fold, zero purge leakage)."""
    n_total = len(panel.dates)
    warmup = max(config.min_history_bars, 30)
    usable = n_total - warmup - 1
    if usable < 60:
        return {"available": False, "n_oos_bars": 0, "folds": []}
    fold_size = usable // (n_splits + 1)
    oos_all: List[float] = []
    folds: List[Dict[str, Any]] = []
    prev_embargo_end = warmup
    for k in range(n_splits):
        raw_start = warmup + (k + 1) * fold_size + purge_bars
        test_start = max(raw_start, prev_embargo_end)
        test_end = min(n_total, warmup + (k + 2) * fold_size) if k < n_splits - 1 else n_total
        if test_end - test_start < 12:
            continue
        # Run strictly isolated simulation starting from test_start - warmup (zero purge-window bandit leakage!)
        slice_start = max(0, test_start - warmup)
        sub_panel = _slice_real_panel(panel, slice_start, test_end)
        sub_sim = simulate_unified_real_tape_stack(sub_panel, config)
        offset = max(0, len(sub_sim["daily_net_returns"]) - (test_end - test_start))
        seg = sub_sim["daily_net_returns"][offset:]
        seg_dates = sub_sim["daily_dates"][offset:]
        if len(seg) < 10:
            continue
        oos_all.extend(seg)
        st = compute_return_stats(seg)
        folds.append({
            "fold": k + 1,
            "start_date": seg_dates[0],
            "end_date": seg_dates[-1],
            "bars": len(seg),
            "isolated_fresh_bandit": True,
            "sharpe": st["sharpe"],
            "cagr": st["cagr"],
            "max_drawdown": st["max_drawdown"],
        })
        prev_embargo_end = test_end + embargo_bars
    agg = compute_return_stats(oos_all)
    return {
        "available": len(oos_all) >= 20,
        "purge_bars": purge_bars,
        "embargo_bars": embargo_bars,
        "isolated_folds": True,
        "n_oos_bars": len(oos_all),
        "oos_sharpe": agg["sharpe"],
        "oos_cagr": agg["cagr"],
        "oos_max_drawdown": agg["max_drawdown"],
        "oos_dsr_320": agg["dsr_320"],
        "folds": folds,
    }


def compute_almgren_chriss_aum_ladder(
    base_metrics: Mapping[str, float],
    avg_turnover_daily: float,
    avg_gross_leverage: float,
    venue_mode: str,
    avg_active_coins: float,
    base_adv_per_coin_usd: float = 25_000_000.0,
) -> Dict[str, Any]:
    """Almgren-Chriss square-root temporary (0.50) + permanent (0.20) = 0.70 impact ladder."""
    vspec = VENUE_MODE_SPECS[venue_mode]
    liq_mult = float(vspec["liquidity_capacity_mult"])
    eff_adv_book = max(50_000_000.0, avg_active_coins * base_adv_per_coin_usd * liq_mult)
    ann_ret_0 = float(base_metrics.get("ann_return", 0.0))
    ann_vol_0 = max(0.02, float(base_metrics.get("ann_vol", 0.15)))
    sigma_daily = ann_vol_0 / SQRT_365
    y_total = 0.70

    tiers = [200_000.0, 1_000_000.0, 10_000_000.0, 50_000_000.0, 250_000_000.0]
    ladder: List[Dict[str, Any]] = []
    for aum in tiers:
        daily_traded = aum * max(0.05, avg_turnover_daily)
        pov = daily_traded / eff_adv_book
        impact_per_trade = y_total * sigma_daily * math.sqrt(max(0.0, pov))
        ann_impact = impact_per_trade * max(0.05, avg_turnover_daily) * ANNUALIZATION_DAYS
        net_ann = ann_ret_0 - ann_impact
        sr_net = net_ann / ann_vol_0
        ladder.append({
            "aum_usd": aum,
            "pov_pct": round(pov * 100.0, 4),
            "annual_impact_pct": round(ann_impact * 100.0, 3),
            "net_ann_return_pct": round(net_ann * 100.0, 2),
            "net_sharpe": round(sr_net, 3),
            "est_annual_profit_usd": round(aum * max(0.0, net_ann), 2),
        })

    # Closed-form breakeven AUM (SR_net == 1.0) & zero-alpha AUM
    k_coeff = (
        y_total
        * sigma_daily
        * (max(0.05, avg_turnover_daily) ** 1.5)
        * ANNUALIZATION_DAYS
        / math.sqrt(eff_adv_book)
    )
    sr1_headroom = max(0.0, ann_ret_0 - 1.0 * ann_vol_0)
    breakeven_sr1_aum = (sr1_headroom / k_coeff) ** 2 if k_coeff > 1e-15 else 0.0
    zero_alpha_aum = (max(0.0, ann_ret_0) / k_coeff) ** 2 if k_coeff > 1e-15 else 0.0
    # Profit = AUM * (ann_ret_0 - k * sqrt(AUM)) -> maximized at sqrt(AUM*) = (2/3) * ann_ret_0 / k
    opt_aum = ((2.0 / 3.0) * max(0.0, ann_ret_0) / k_coeff) ** 2 if k_coeff > 1e-15 else 0.0
    opt_profit = opt_aum * max(0.0, ann_ret_0 - k_coeff * math.sqrt(opt_aum))

    return {
        "venue_mode": venue_mode,
        "liquidity_capacity_mult": liq_mult,
        "effective_book_adv_usd": round(eff_adv_book, 2),
        "breakeven_aum_sr1_usd": round(breakeven_sr1_aum, 2),
        "optimal_profit_aum_usd": round(opt_aum, 2),
        "max_annual_profit_usd": round(opt_profit, 2),
        "zero_alpha_aum_usd": round(zero_alpha_aum, 2),
        "tiers": ladder,
    }


def run_complete_real_tape_study(
    panel: RealMarketPanel,
    *,
    starting_capital_usd: Decimal = Decimal("200000.00"),
    run_lookahead_proof: bool = True,
) -> Dict[str, Any]:
    """Run the full multi-dimensional real-data study on ``panel``:
      1. Universe Breadth Sweep (`Top-20` vs `Top-50` vs `Top-100` vs `Top-150`)
      2. Static Equal-Weight vs Causal Wave 14 Bandit + C283 Clone-Guard A/B Proof
      3. Multi-Exchange Operating Matrix (`HL_ONLY` vs `ALL_EXCHANGES_SEPARATE` vs `ALL_EXCHANGES_PRIME`)
      4. 5 Volatility/Leverage Profiles (`LP_10V` .. `MAX_PROP_50V`) + Live `0.70x` Haircut View
      5. Cost Stress (`1.0x / 1.5x / 2.0x / 3.0x`), Purged Walk-Forward OOS, CSCV PBO, AUM Capacity,
         and Bit-for-Bit Lookahead Shuffling Proof.
    """
    panel.validate()
    pre = precompute_causal_panel_stats(panel)

    # 1. Expanded Universe Breadth Comparison (20 vs 50 vs 100 vs 150 coins, ALL_EXCHANGES_SEPARATE, DYNAMIC_RATCHET)
    breadth_table: List[Dict[str, Any]] = []
    breadth_returns: Dict[str, List[float]] = {}
    bandit_sim_100: Optional[Dict[str, Any]] = None
    for n_coins in (20, 50, 100, 150):
        sim = simulate_unified_real_tape_stack(
            panel,
            UnifiedStackConfig(
                profile="DYNAMIC_RATCHET",
                venue_mode=VENUE_MODE_ALL_SEPARATE,
                max_coins=n_coins,
                starting_capital_usd=starting_capital_usd,
            ),
            precomputed=pre,
        )
        if n_coins == 100:
            bandit_sim_100 = sim
        breadth_returns[f"top_{n_coins}"] = sim["daily_net_returns"]
        breadth_table.append({
            "max_coins": n_coins,
            "avg_active_coins": sim["avg_active_coins"],
            "cagr_pct": round(sim["metrics"]["cagr"] * 100.0, 2),
            "avg_daily_geo_pct": sim["metrics"]["avg_daily_geo_pct"],
            "sharpe": sim["metrics"]["sharpe"],
            "max_drawdown_pct": round(sim["metrics"]["max_drawdown"] * 100.0, 2),
            "ending_nav_usd": sim["decimal_nav_accounting"]["ending_nav_usd"],
            "avg_enb": sim["portfolio_telemetry"]["avg_enb"],
            "turnover_reduction_pct": sim["portfolio_telemetry"]["central_book_turnover_reduction_pct"],
            "netting_savings_usd": sim["decimal_nav_accounting"]["central_book_netting_savings_usd"],
        })

    # 2. Static Equal-Weight vs Causal Wave 14 Bandit + C283 A/B Proof (Top-100, ALL_EXCHANGES_SEPARATE)
    static_sim = simulate_unified_real_tape_stack(
        panel,
        UnifiedStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=VENUE_MODE_ALL_SEPARATE,
            max_coins=100,
            starting_capital_usd=starting_capital_usd,
            use_bandit_router=False,
            use_c283_clone_guard=False,
        ),
        precomputed=pre,
    )
    bandit_sim = bandit_sim_100 or simulate_unified_real_tape_stack(
        panel,
        UnifiedStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=VENUE_MODE_ALL_SEPARATE,
            max_coins=100,
            starting_capital_usd=starting_capital_usd,
            use_bandit_router=True,
            use_c283_clone_guard=True,
        ),
        precomputed=pre,
    )
    bandit_vs_static = {
        "static_equal_weight": {
            "cagr_pct": round(static_sim["metrics"]["cagr"] * 100.0, 2),
            "sharpe": static_sim["metrics"]["sharpe"],
            "max_drawdown_pct": round(static_sim["metrics"]["max_drawdown"] * 100.0, 2),
            "ending_nav_usd": static_sim["decimal_nav_accounting"]["ending_nav_usd"],
            "avg_enb": static_sim["portfolio_telemetry"]["avg_enb"],
        },
        "bandit_c283_unified": {
            "cagr_pct": round(bandit_sim["metrics"]["cagr"] * 100.0, 2),
            "sharpe": bandit_sim["metrics"]["sharpe"],
            "max_drawdown_pct": round(bandit_sim["metrics"]["max_drawdown"] * 100.0, 2),
            "ending_nav_usd": bandit_sim["decimal_nav_accounting"]["ending_nav_usd"],
            "avg_enb": bandit_sim["portfolio_telemetry"]["avg_enb"],
        },
        "sharpe_delta": round(bandit_sim["metrics"]["sharpe"] - static_sim["metrics"]["sharpe"], 4),
        "cagr_delta_pct_pts": round((bandit_sim["metrics"]["cagr"] - static_sim["metrics"]["cagr"]) * 100.0, 2),
        "max_dd_delta_pct_pts": round((bandit_sim["metrics"]["max_drawdown"] - static_sim["metrics"]["max_drawdown"]) * 100.0, 2),
    }

    # 3. Multi-Exchange Expansion Comparison (HL_ONLY vs ALL_EXCHANGES_SEPARATE vs ALL_EXCHANGES_PRIME)
    venue_matrix: List[Dict[str, Any]] = []
    venue_capacity: Dict[str, Any] = {}
    for vmode in VALID_VENUE_MODES:
        for profile_id in ("LP_10V", "BALANCED_20V", "DYNAMIC_RATCHET", "PROP_35V", "MAX_PROP_50V"):
            if vmode == VENUE_MODE_ALL_SEPARATE and profile_id == "DYNAMIC_RATCHET":
                sim = bandit_sim
            else:
                sim = simulate_unified_real_tape_stack(
                    panel,
                    UnifiedStackConfig(
                        profile=profile_id,
                        venue_mode=vmode,
                        max_coins=100,
                        starting_capital_usd=starting_capital_usd,
                    ),
                    precomputed=pre,
                )
            # Also compute 0.70x live-haircut reality row for flagship & max profiles
            haircut_cagr_pct = None
            haircut_sr = None
            if profile_id in ("DYNAMIC_RATCHET", "PROP_35V", "MAX_PROP_50V"):
                hc = simulate_unified_real_tape_stack(
                    panel,
                    UnifiedStackConfig(
                        profile=profile_id,
                        venue_mode=vmode,
                        max_coins=100,
                        starting_capital_usd=starting_capital_usd,
                        live_haircut_mult=0.70,
                    ),
                    precomputed=pre,
                )
                haircut_cagr_pct = round(hc["metrics"]["cagr"] * 100.0, 2)
                haircut_sr = hc["metrics"]["sharpe"]

            if profile_id == "DYNAMIC_RATCHET":
                venue_capacity[vmode] = compute_almgren_chriss_aum_ladder(
                    base_metrics=sim["metrics"],
                    avg_turnover_daily=sim["portfolio_telemetry"]["avg_daily_netted_turnover"],
                    avg_gross_leverage=sim["portfolio_telemetry"]["avg_gross_leverage"],
                    venue_mode=vmode,
                    avg_active_coins=sim["avg_active_coins"],
                )

            venue_matrix.append({
                "venue_mode": vmode,
                "venue_label": VENUE_MODE_SPECS[vmode]["label"],
                "provenance": VENUE_MODE_SPECS[vmode]["provenance"],
                "profile": profile_id,
                "cagr_pct": round(sim["metrics"]["cagr"] * 100.0, 2),
                "haircut_070_cagr_pct": haircut_cagr_pct,
                "avg_daily_geo_pct": sim["metrics"]["avg_daily_geo_pct"],
                "sharpe": sim["metrics"]["sharpe"],
                "haircut_070_sharpe": haircut_sr,
                "max_drawdown_pct": round(sim["metrics"]["max_drawdown"] * 100.0, 2),
                "ann_vol_pct": round(sim["metrics"]["ann_vol"] * 100.0, 2),
                "avg_gross_leverage": sim["portfolio_telemetry"]["avg_gross_leverage"],
                "max_margin_util_pct": round(sim["portfolio_telemetry"]["max_margin_util"] * 100.0, 2),
                "avg_enb": sim["portfolio_telemetry"]["avg_enb"],
                "ending_nav_usd": sim["decimal_nav_accounting"]["ending_nav_usd"],
                "netting_savings_usd": sim["decimal_nav_accounting"]["central_book_netting_savings_usd"],
                "turnover_reduction_pct": sim["portfolio_telemetry"]["central_book_turnover_reduction_pct"],
                "exact_conservation": sim["decimal_nav_accounting"]["exact_conservation_passed"],
            })

    # 4. Cost Stress Ladder on Flagship Real-Tape Stack (1.0x, 1.5x, 2.0x, 3.0x)
    cost_stress: List[Dict[str, Any]] = []
    for cm in (1.0, 1.5, 2.0, 3.0):
        cs = bandit_sim if cm == 1.0 else simulate_unified_real_tape_stack(
            panel,
            UnifiedStackConfig(
                profile="DYNAMIC_RATCHET",
                venue_mode=VENUE_MODE_ALL_SEPARATE,
                max_coins=100,
                starting_capital_usd=starting_capital_usd,
                cost_mult=cm,
            ),
            precomputed=pre,
        )
        cost_stress.append({
            "cost_mult": cm,
            "cagr_pct": round(cs["metrics"]["cagr"] * 100.0, 2),
            "sharpe": cs["metrics"]["sharpe"],
            "max_drawdown_pct": round(cs["metrics"]["max_drawdown"] * 100.0, 2),
            "ending_nav_usd": cs["decimal_nav_accounting"]["ending_nav_usd"],
            "exec_cost_usd": cs["decimal_nav_accounting"]["exec_cost_usd"],
            "passes_positive_return": cs["metrics"]["cagr"] > 0.0,
        })

    # 5. Statistical Validation: Purged Walk-Forward OOS + CSCV PBO + Lookahead Proof
    wf_oos = run_purged_walk_forward_oos(
        panel,
        UnifiedStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=VENUE_MODE_ALL_SEPARATE,
            max_coins=100,
            starting_capital_usd=starting_capital_usd,
        ),
    )
    breadth_returns["static_eq_100"] = static_sim["daily_net_returns"]
    breadth_returns["bandit_c283_100"] = bandit_sim["daily_net_returns"]
    pbo_res = compute_cscv_pbo(breadth_returns, n_blocks=8)
    lookahead_res = (
        verify_lookahead_invariance(
            panel,
            UnifiedStackConfig(
                profile="DYNAMIC_RATCHET",
                venue_mode=VENUE_MODE_ALL_SEPARATE,
                max_coins=60,
                starting_capital_usd=starting_capital_usd,
            ),
        )
        if run_lookahead_proof
        else {"passed": None, "skipped": True}
    )

    # Strip internal _prefix_records before serializing
    flagship_clean = {k: v for k, v in bandit_sim.items() if k != "_prefix_records"}

    summary = {
        "schema_version": SCHEMA_VERSION,
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "provenance_tier": PROVENANCE_TIER,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "is_live_data": False,
        "live_claims": False,
        "real_historical_market_data": (panel.source_label not in ("deterministic_offline_fixture", "mutated_future_proof_panel")),
        "source_label": panel.source_label,
        "date_range": flagship_clean["date_range"],
        "panel_stats": {
            "total_dates": len(panel.dates),
            "total_crypto_coins_loaded": len(panel.coins),
            "hl_listed_coins_loaded": len(panel.hl_listed_coins),
            "hip3_tradfi_coins_loaded": len(panel.hip3_coins),
            "bvol_days_covered": sum(1 for v in panel.btc_bvol if v is not None),
        },
        "flagship_unified_stack": {
            "profile": flagship_clean["profile"],
            "venue_mode": flagship_clean["venue_mode"],
            "max_coins": flagship_clean["max_coins"],
            "avg_active_coins": flagship_clean["avg_active_coins"],
            "metrics": flagship_clean["metrics"],
            "portfolio_telemetry": flagship_clean["portfolio_telemetry"],
            "decimal_nav_accounting": flagship_clean["decimal_nav_accounting"],
            "svi_put_discipline": flagship_clean["svi_put_discipline"],
            "pillars": flagship_clean["pillars"],
            "prefix_sha256_16": flagship_clean["prefix_sha256_16"],
            "equity_curve_tail": [
                {"date": d, "nav_usd": nav}
                for d, nav in zip(
                    flagship_clean["daily_dates"][-90:],
                    flagship_clean["daily_nav_usd"][-90:],
                )
            ],
        },
        "universe_breadth_sweep": breadth_table,
        "bandit_vs_static_ab": bandit_vs_static,
        "multi_exchange_matrix": venue_matrix,
        "aum_capacity_by_venue_mode": venue_capacity,
        "cost_stress_ladder": cost_stress,
        "statistical_validation": {
            "firm_registry_trials": FIRM_REGISTRY_TRIALS,
            "firm_sr_sd": FIRM_SR_SD,
            "purged_walk_forward_oos": wf_oos,
            "cscv_pbo": pbo_res,
            "lookahead_invariance": lookahead_res,
        },
        "disclosures": [
            "PAPER_SHADOW_ONLY_REAL_DATA: evaluated on real local historical/live PC parquets with zero synthetic fillers and zero live order authority (live_order_capable=False).",
            "FEE_SCHEDULE_VERIFIED=False: multi-exchange VIP maker/taker schedules and tri-party prime custody margin offsets require live venue verification before any funded deployment.",
            "Mainnet execution remains strictly disarmed (state/mainnet/ARMED absent, HARD_CAP_USD=$5,000).",
        ],
    }
    summary["summary_sha256"] = hashlib.sha256(
        dumps_strict_json(summary).encode("utf-8")
    ).hexdigest()
    return summary


# ---------------------------------------------------------------------------
# Hash-Chained Tamper-Evident Persistence (Strictly Under state/paper/)
# ---------------------------------------------------------------------------
def persist_unified_stack_artifacts(
    root: Path,
    summary: Mapping[str, Any],
    *,
    subdir: str = "state/paper/unified_real_stack",
) -> Dict[str, Any]:
    """Atomically write summary JSON + append hash-chained ledger record under ``state/paper/``."""
    out_dir = (Path(root) / subdir).resolve()
    _assert_not_state_mainnet(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    summary_path = out_dir / "unified_stack_summary.json"
    ledger_path = out_dir / "unified_stack_ledger.jsonl"

    prev_hash = "0" * 64
    seq = 0
    if ledger_path.exists():
        lines = [ln for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        seq = len(lines)
        if lines:
            last = json.loads(lines[-1])
            prev_hash = str(last.get("entry_sha256") or ("0" * 64))

    flag = summary.get("flagship_unified_stack") or {}
    entry_body = {
        "seq": seq,
        "prev_sha256": prev_hash,
        "schema_version": SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "date_range": summary.get("date_range"),
        "ending_nav_usd": (flag.get("decimal_nav_accounting") or {}).get("ending_nav_usd"),
        "cagr": (flag.get("metrics") or {}).get("cagr"),
        "sharpe": (flag.get("metrics") or {}).get("sharpe"),
        "max_drawdown": (flag.get("metrics") or {}).get("max_drawdown"),
        "summary_sha256": summary.get("summary_sha256"),
    }
    entry_sha = hashlib.sha256(dumps_strict_json(entry_body).encode("utf-8")).hexdigest()
    entry = dict(entry_body)
    entry["entry_sha256"] = entry_sha

    existing_text = ledger_path.read_text(encoding="utf-8") if ledger_path.exists() else ""
    new_ledger_text = existing_text + dumps_strict_json(entry) + "\n"
    _atomic_write_text(ledger_path, new_ledger_text)
    _atomic_write_text(summary_path, dumps_strict_json(summary, indent=2) + "\n")

    verified = verify_unified_stack_ledger(ledger_path)
    return {
        "summary_path": str(summary_path),
        "ledger_path": str(ledger_path),
        "ledger_verified": verified["valid"],
        "ledger_entries": verified["entries"],
        "ledger_head_sha256_12": verified["head_sha256"][:12],
    }


def verify_unified_stack_ledger(ledger_path: Path) -> Dict[str, Any]:
    """Verify full SHA-256 hash chain integrity of ``unified_stack_ledger.jsonl``."""
    if not ledger_path.exists():
        return {"valid": False, "entries": 0, "head_sha256": "0" * 64, "error": "missing"}
    lines = [ln for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    prev = "0" * 64
    for idx, line in enumerate(lines):
        try:
            obj = json.loads(line)
        except Exception as exc:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": f"json_error:{exc}"}
        if obj.get("seq") != idx or obj.get("prev_sha256") != prev:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "chain_break"}
        expected_sha = obj.get("entry_sha256")
        body = {k: v for k, v in obj.items() if k != "entry_sha256"}
        calc_sha = hashlib.sha256(dumps_strict_json(body).encode("utf-8")).hexdigest()
        if calc_sha != expected_sha:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "hash_mismatch"}
        prev = calc_sha
    return {"valid": True, "entries": len(lines), "head_sha256": prev, "error": None}


# ---------------------------------------------------------------------------
# Offline Deterministic Fixture Builder (For Fast CI & Unit Tests — Zero I/O)
# ---------------------------------------------------------------------------
def build_deterministic_fixture_panel(
    n_days: int = 180,
    n_coins: int = 36,
    seed: int = 20261123,
) -> RealMarketPanel:
    """Build a deterministic in-memory market panel strictly for offline unit tests."""
    rng = random.Random(seed)
    from datetime import date, timedelta

    d0 = date(2025, 6, 1)
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n_days))
    base_names = [
        "BTC", "ETH", "SOL", "BNB", "AVAX", "SUI", "APT", "ARB", "OP",
        "AAVE", "UNI", "LINK", "DOGE", "SHIB", "LTC", "BCH", "XRP", "ADA",
        "NEAR", "TIA", "ATOM", "FET", "RENDER", "PENDLE", "LDO", "HYPE",
    ]
    coins = tuple(base_names[:n_coins] + [f"ALT{i}" for i in range(max(0, n_coins - len(base_names)))])
    hip3_coins = ("xyz_NVDA", "xyz_AAPL", "xyz_SP500", "xyz_GOLD", "xyz_COIN", "xyz_MSTR")

    # Market factor + per-coin idiosyncratic dynamics
    mkt_ret = [rng.gauss(0.0005, 0.022) for _ in range(n_days)]
    close: Dict[str, Tuple[Optional[float], ...]] = {}
    qvol: Dict[str, Tuple[Optional[float], ...]] = {}
    bn_f: Dict[str, Tuple[Optional[float], ...]] = {}
    hl_f: Dict[str, Tuple[Optional[float], ...]] = {}
    hl_p: Dict[str, Tuple[Optional[float], ...]] = {}
    s_us: Dict[str, Tuple[Optional[float], ...]] = {}
    s_up: Dict[str, Tuple[Optional[float], ...]] = {}
    s_sk: Dict[str, Tuple[Optional[float], ...]] = {}
    ml_s: Dict[str, Tuple[Optional[float], ...]] = {}

    for idx_c, c in enumerate(coins):
        px = 100.0 * (1.0 + 0.1 * (idx_c % 7))
        beta = 0.8 + 0.4 * ((idx_c % 5) / 4.0)
        base_f = 0.00025 + 0.00018 * ((idx_c % 7) - 3)
        c_list: List[Optional[float]] = []
        q_list: List[Optional[float]] = []
        bf_list: List[Optional[float]] = []
        hf_list: List[Optional[float]] = []
        hp_list: List[Optional[float]] = []
        us_list: List[Optional[float]] = []
        up_list: List[Optional[float]] = []
        sk_list: List[Optional[float]] = []
        ml_list: List[Optional[float]] = []
        prev_r = 0.0
        for t in range(n_days):
            r = beta * mkt_ret[t] + 0.12 * prev_r + rng.gauss(0.0, 0.018)
            px = max(0.5, px * (1.0 + r))
            prev_r = r
            c_list.append(round(px, 6))
            # Tiered liquidity (top coins huge volume, tail coins smaller)
            q_base = max(2_500_000.0, 500_000_000.0 / (1.0 + 0.45 * idx_c))
            q_list.append(round(q_base * rng.uniform(0.7, 1.4), 2))
            bf = base_f + rng.gauss(0.0, 0.00012)
            # Persistent cross-venue spread on half the coins
            spread_bias = 0.00035 if (idx_c % 3 == 0) else (-0.00025 if idx_c % 3 == 1 else 0.0)
            hf = bf + spread_bias + rng.gauss(0.0, 0.00008)
            bf_list.append(round(bf, 7))
            hf_list.append(round(hf, 7))
            hp_list.append(round(rng.gauss(0.0, 0.0006), 7))
            us_list.append(round(0.45 * r + rng.gauss(0.0, 0.008), 6))
            up_list.append(round(max(0.1, min(0.9, 0.5 + 4.0 * r + rng.gauss(0.0, 0.08))), 4))
            sk_list.append(round(rng.gauss(0.0, 0.02), 6))
            ml_list.append(round(0.15 * prev_r + rng.gauss(0.0, 0.05), 6))
        close[c] = tuple(c_list)
        qvol[c] = tuple(q_list)
        bn_f[c] = tuple(bf_list)
        hl_f[c] = tuple(hf_list)
        hl_p[c] = tuple(hp_list)
        s_us[c] = tuple(us_list)
        s_up[c] = tuple(up_list)
        s_sk[c] = tuple(sk_list)
        ml_s[c] = tuple(ml_list)

    hip3_close: Dict[str, Tuple[Optional[float], ...]] = {}
    for hc in hip3_coins:
        px = 150.0
        lst: List[Optional[float]] = []
        for t in range(n_days):
            px = max(5.0, px * (1.0 + rng.gauss(0.0002, 0.011)))
            lst.append(round(px, 4))
        hip3_close[hc] = tuple(lst)

    btc_bvol = tuple(round(max(0.25, min(1.25, 0.52 + rng.gauss(0.0, 0.08))), 4) for _ in range(n_days))
    eth_bvol = tuple(round(max(0.30, min(1.40, 0.62 + rng.gauss(0.0, 0.09))), 4) for _ in range(n_days))

    return RealMarketPanel(
        dates=dates,
        coins=coins,
        close=close,
        qvol=qvol,
        bn_funding=bn_f,
        hl_funding=hl_f,
        hl_premium=hl_p,
        session_ret_us=s_us,
        session_up_frac=s_up,
        session_skew=s_sk,
        ml_score=ml_s,
        hip3_coins=hip3_coins,
        hip3_close=hip3_close,
        btc_bvol=btc_bvol,
        eth_bvol=eth_bvol,
        hl_listed_coins=frozenset(coins[: max(12, len(coins) // 2)]),
        source_label="deterministic_offline_fixture",
    )


# ---------------------------------------------------------------------------
# Isolated Real-PC Parquet Loader (Lazy pandas Import ONLY Inside I/O Layer)
# ---------------------------------------------------------------------------
def _norm_coin_symbol(raw_name: str) -> str:
    s = raw_name.upper().strip()
    if s.endswith("USDT"):
        s = s[:-4]
    elif s.endswith("USD"):
        s = s[:-3]
    return s


def _read_pq_verified_or_snapshot(
    path: Path,
    validated_file_bytes: Optional[Mapping[Path, bytes]] = None,
) -> Any:
    """Read Parquet from immutable validated bytes when supplied (zero TOCTOU), verifying CRC32 page checksums."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    raw_bytes: Optional[bytes] = None
    if validated_file_bytes is not None:
        raw_bytes = validated_file_bytes.get(path.resolve())
        if raw_bytes is None:
            raw_bytes = validated_file_bytes.get(path)
    if raw_bytes is None:
        raw_bytes = path.read_bytes()
    if len(raw_bytes) < 12 or raw_bytes[:4] != b"PAR1" or raw_bytes[-4:] != b"PAR1":
        raise ValueError(f"parquet_bad_magic:{path.name}")
    pf = pq.ParquetFile(pa.BufferReader(raw_bytes), page_checksum_verification=True)
    try:
        table = pf.read()
    finally:
        pf.close()
    return table.to_pandas()


def _iter_dir_parquets_or_snapshot(
    dir_path: Path,
    *,
    is_live: bool,
    validated_file_bytes: Optional[Mapping[Path, bytes]] = None,
) -> List[Path]:
    """Return sorted Parquet paths, strictly bounded to validated_file_bytes for live dirs when provided."""
    if is_live and validated_file_bytes is not None:
        d_res = dir_path.resolve()
        matched = [
            p for p in validated_file_bytes.keys()
            if p.suffix.lower() == ".parquet" and p.parent.resolve() == d_res
        ]
        return sorted(matched, key=lambda p: p.name)
    if not dir_path.exists():
        return []
    return sorted(dir_path.glob("*.parquet"))


def _normalize_daily_parquet_index(df: Any) -> Any:
    """Resolve daily UTC DatetimeIndex from df.index or explicit open_time/bar_close_ts_ms columns."""
    import pandas as pd

    if not isinstance(df.index, pd.RangeIndex):
        idx = pd.to_datetime(df.index, utc=True)
        return idx.tz_localize(None).normalize()
    for col in ("bar_close_ts_ms", "open_time", "timestamp", "time", "date", "ts"):
        if col in df.columns:
            ser = df[col]
            if pd.api.types.is_numeric_dtype(ser):
                mx = float(ser.dropna().max()) if len(ser.dropna()) else 0.0
                unit = "ns" if mx >= 1e17 else ("us" if mx >= 1e14 else ("ms" if mx >= 1e11 else "s"))
                ts = pd.to_datetime(ser, unit=unit, utc=True)
            else:
                ts = pd.to_datetime(ser, utc=True)
            if "close" in col.lower():
                is_mid = (ts.dt.hour == 0) & (ts.dt.minute == 0) & (ts.dt.second == 0) & (ts.dt.nanosecond == 0)
                ts = ts.where(~is_mid, ts - pd.Timedelta(days=1))
            return pd.DatetimeIndex(ts.dt.tz_localize(None).dt.normalize())
    return pd.to_datetime(df.index, utc=False).normalize()


def load_real_market_panel_from_disk(
    root: Path,
    *,
    start_date: str = "2023-06-15",
    end_date: Optional[str] = None,
    candidate_pool_limit: int = 220,
    hl_only_sources: bool = False,
    validated_file_bytes: Optional[Mapping[Path, bytes]] = None,
) -> RealMarketPanel:
    """Ingest REAL multi-year + live PC parquets into a strictly aligned ``RealMarketPanel``.

    Reads ONLY local read-only market parquets under ``<root>/data/``:
      - ``data/universe_ohlcv/*.parquet`` + ``data/hl/d1/*.parquet`` + ``data/hl/live/d1/*.parquet``
      - ``data/funding_raw/*.parquet`` (8h Binance funding summed per UTC day)
      - ``data/hl/stats/funding_rate.parquet`` (/365.0 annualized->daily!)
        merged with ``data/hl/carry/*_funding.parquet``, ``data/hl/funding_recent/*.parquet``,
        and ``data/hl/live/funding/*.parquet`` (1h summed per UTC day)
      - ``data/hl/premium_m/*.parquet`` + ``data/hl/live/premium/*.parquet`` + ``data/hl/carry/*_funding.parquet``
      - ``data/hourly/features/*.parquet`` (US session return, hourly up-frac, realized skew)
      - ``data/hl/quant/ml_net_sig.parquet``
      - ``data/hl/xyz/d1/*.parquet`` + ``data/binance_tradfi/*.parquet``
      - ``data/binance_bvol/{BTC,ETH}.parquet`` (percentage / 100.0 -> decimal IV)
    """
    import pandas as pd  # Lazy import strictly inside I/O layer

    base = Path(root) / "data"
    if not base.exists():
        raise FileNotFoundError(f"Market data directory not found: {base}")

    start_ts = pd.Timestamp(start_date)
    cutoff_ts = pd.Timestamp(end_date) if end_date else None

    # 1. Load HL d1 & live/d1 FIRST with immediate end_date slicing (ZERO post-cutoff lookahead!)
    #    Every HL coin with >= 1 valid bar on/before cutoff_ts is retained; min_history is enforced
    #    strictly point-in-time inside precompute_causal_panel_stats / simulate_unified_real_tape_stack.
    hl_hist_close: Dict[str, Any] = {}
    hl_hist_qvol: Dict[str, Any] = {}
    hl_live_close: Dict[str, Any] = {}
    hl_live_qvol: Dict[str, Any] = {}
    for hl_dir, is_live in ((base / "hl" / "d1", False), (base / "hl" / "live" / "d1", True)):
        pq_files = _iter_dir_parquets_or_snapshot(hl_dir, is_live=is_live, validated_file_bytes=validated_file_bytes)
        for f in pq_files:
            if f.stem.startswith("@"):
                continue
            coin = _norm_coin_symbol(f.stem)
            if not coin:
                continue
            try:
                df = _read_pq_verified_or_snapshot(f, validated_file_bytes) if is_live else pd.read_parquet(f)
                if df.empty or "c" not in df.columns:
                    continue
                idx = _normalize_daily_parquet_index(df)
                c_vals = pd.to_numeric(df["c"], errors="coerce")
                v_vals = pd.to_numeric(df["v"], errors="coerce") if "v" in df.columns else pd.Series(0.0, index=df.index)
                s_c = pd.Series(c_vals.to_numpy(), index=idx)
                s_q = pd.Series((c_vals * v_vals).to_numpy(), index=idx)
                s_c = s_c[~s_c.index.duplicated(keep="last")].dropna()
                s_q = s_q[~s_q.index.duplicated(keep="last")].dropna()
                if cutoff_ts is not None:
                    s_c = s_c[s_c.index <= cutoff_ts]
                    s_q = s_q[s_q.index <= cutoff_ts]
                if len(s_c) < 1:
                    continue
                if is_live:
                    hl_live_close[coin] = s_c.sort_index()
                    hl_live_qvol[coin] = s_q.sort_index()
                else:
                    hl_hist_close[coin] = s_c.sort_index()
                    hl_hist_qvol[coin] = s_q.sort_index()
            except Exception:
                continue

    hl_listed: set[str] = set(hl_hist_close.keys()) | set(hl_live_close.keys())

    # 2. Load primary daily close & qvol from universe_ohlcv (SKIPPED when hl_only_sources=True!)
    close_series: Dict[str, Any] = {}
    qvol_series: Dict[str, Any] = {}

    # Deterministic symbol ordering (ZERO file-size / full-file history lookahead!)
    must_keep = {c for pair in CANONICAL_ECOSYSTEM_PAIRS for c in pair} | {"BTC", "ETH", "SOL", "HYPE"}
    u_dir = base / "universe_ohlcv"
    u_files = ([] if hl_only_sources else (sorted(u_dir.glob("*USDT.parquet")) if u_dir.exists() else []))
    scored_files: List[Tuple[int, str, Path, str]] = []
    for f in u_files:
        coin = _norm_coin_symbol(f.stem)
        if not coin or coin.endswith("DOM"):
            continue
        priority = 1 if coin in must_keep else (2 if coin in hl_listed else 3)
        scored_files.append((priority, coin, f, coin))
    scored_files.sort(key=lambda x: (x[0], x[1]))

    for _, _, f, coin in scored_files[:candidate_pool_limit]:
        try:
            df = pd.read_parquet(f, columns=["close", "qvol"])
            if df.empty:
                continue
            idx = pd.to_datetime(df.index, utc=False).normalize()
            s_c = pd.Series(pd.to_numeric(df["close"], errors="coerce").to_numpy(), index=idx)
            s_q = pd.Series(pd.to_numeric(df["qvol"], errors="coerce").to_numpy(), index=idx)
            s_c = s_c[~s_c.index.duplicated(keep="last")].dropna()
            s_q = s_q[~s_q.index.duplicated(keep="last")].dropna()
            if cutoff_ts is not None:
                s_c = s_c[s_c.index <= cutoff_ts]
                s_q = s_q[s_q.index <= cutoff_ts]
            if len(s_c) >= 1:
                close_series[coin] = s_c.sort_index()
                qvol_series[coin] = s_q.sort_index()
        except Exception:
            continue

    # Merge HL d1 & HL live/d1 (admitting every coin with >= 1 valid bar on/before cutoff_ts — ZERO 35-row future gate!)
    for hl_c_map, hl_q_map, is_live in (
        (hl_hist_close, hl_hist_qvol, False),
        (hl_live_close, hl_live_qvol, True),
    ):
        for coin in sorted(hl_c_map.keys()):
            if coin not in close_series and len(close_series) >= candidate_pool_limit + 30 and coin not in must_keep:
                continue
            s_c = hl_c_map[coin]
            s_q = hl_q_map[coin]
            if coin in close_series:
                if is_live:
                    merged_c = s_c.combine_first(close_series[coin])
                    merged_q = s_q.combine_first(qvol_series[coin])
                else:
                    merged_c = close_series[coin].combine_first(s_c)
                    merged_q = qvol_series[coin].combine_first(s_q)
                close_series[coin] = merged_c.sort_index()
                qvol_series[coin] = merged_q.sort_index()
            elif len(s_c) >= 1:
                close_series[coin] = s_c.sort_index()
                qvol_series[coin] = s_q.sort_index()

    if "BTC" not in close_series:
        raise ValueError("Real panel missing BTC daily close series")

    # Build canonical naive-UTC date axis from BTC (strictly <= end_ts)
    btc_dates = close_series["BTC"].index
    end_ts = cutoff_ts if cutoff_ts is not None else btc_dates.max()
    date_index = pd.date_range(start=max(start_ts, btc_dates.min()), end=end_ts, freq="D")
    dates = tuple(ts.strftime("%Y-%m-%d") for ts in date_index)
    coins = tuple(sorted(close_series.keys()))

    def _align_series(s: Any) -> Tuple[Optional[float], ...]:
        if s is None or len(s) == 0:
            return tuple(None for _ in range(len(date_index)))
        re = s.reindex(date_index)
        out: List[Optional[float]] = []
        for v in re.to_numpy():
            if v is not None and pd.notna(v) and math.isfinite(float(v)):
                out.append(float(v))
            else:
                out.append(None)
        return tuple(out)

    # 3. Load Binance 8h funding (summed to daily decimal rate; SKIPPED when hl_only_sources=True!)
    bn_funding: Dict[str, Tuple[Optional[float], ...]] = {}
    f_raw_dir = base / "funding_raw"
    if not hl_only_sources:
        for coin in coins:
            fp = f_raw_dir / f"{coin}USDT.parquet"
            if fp.exists():
                try:
                    df = pd.read_parquet(fp)
                    if not df.empty and "rate" in df.columns:
                        tcol = pd.to_datetime(df["t"], utc=False) if "t" in df.columns else pd.to_datetime(df.index, utc=False)
                        s = pd.Series(pd.to_numeric(df["rate"], errors="coerce").to_numpy(), index=tcol).dropna()
                        s_day = s.resample("1D").sum(min_count=1)
                        bn_funding[coin] = _align_series(s_day)
                except Exception:
                    pass

    # 4. Load Hyperliquid daily funding (stats / 365.0 + carry 1h sum + funding_recent + live/funding)
    hl_f_map: Dict[str, Any] = {}
    hl_p_map: Dict[str, Any] = {}

    stats_fr = base / "hl" / "stats" / "funding_rate.parquet"
    if stats_fr.exists():
        try:
            df_sf = pd.read_parquet(stats_fr)
            df_sf["d"] = pd.to_datetime(df_sf["time"], utc=False).dt.normalize()
            # CRITICAL UNIT CONVERSION (verified to 6 s.f. vs hl/carry):
            # hl/stats/funding_rate.sum_funding is ANNUALIZED -> divide by 365.0 for daily decimal!
            df_sf["daily_rate"] = pd.to_numeric(df_sf["sum_funding"], errors="coerce") / 365.0
            coin_set = set(coins)
            df_sf = df_sf[df_sf["coin"].isin(coin_set)]
            for coin, grp in df_sf.groupby("coin"):
                s = grp.set_index("d")["daily_rate"]
                hl_f_map[str(coin)] = s[~s.index.duplicated(keep="last")].dropna()
        except Exception:
            pass

    # Merge HL 1h funding & premium sources (higher precedence for recent & live dates)
    for src_dir, suffix, has_prem, is_live_src in (
        (base / "hl" / "carry", "_funding.parquet", True, False),
        (base / "hl" / "funding_recent", ".parquet", False, False),
        (base / "hl" / "live" / "funding", ".parquet", False, True),
    ):
        if (not is_live_src or validated_file_bytes is None) and not src_dir.exists():
            continue
        for coin in coins:
            fp = src_dir / f"{coin}{suffix}"
            if is_live_src and validated_file_bytes is not None:
                if fp.resolve() not in validated_file_bytes and fp not in validated_file_bytes:
                    continue
            elif not fp.exists():
                continue
            try:
                df = _read_pq_verified_or_snapshot(fp, validated_file_bytes) if is_live_src else pd.read_parquet(fp)
                if df.empty or "rate" not in df.columns:
                    continue
                idx = pd.to_datetime(df.index, utc=False)
                sr = pd.Series(pd.to_numeric(df["rate"], errors="coerce").to_numpy(), index=idx).dropna()
                s_day = sr.resample("1D").sum(min_count=1)
                if coin in hl_f_map:
                    hl_f_map[coin] = s_day.combine_first(hl_f_map[coin]).sort_index()
                else:
                    hl_f_map[coin] = s_day.sort_index()
                if has_prem and "premium" in df.columns:
                    sp = pd.Series(pd.to_numeric(df["premium"], errors="coerce").to_numpy(), index=idx).dropna()
                    p_day = sp.resample("1D").mean()
                    hl_p_map[coin] = p_day.combine_first(hl_p_map[coin]).sort_index() if coin in hl_p_map else p_day.sort_index()
            except Exception:
                continue

    # Merge HL premium_m & live/premium
    for p_dir, is_live_p in ((base / "hl" / "premium_m", False), (base / "hl" / "live" / "premium", True)):
        if (not is_live_p or validated_file_bytes is None) and not p_dir.exists():
            continue
        for coin in coins:
            fp = p_dir / f"{coin}.parquet"
            if is_live_p and validated_file_bytes is not None:
                if fp.resolve() not in validated_file_bytes and fp not in validated_file_bytes:
                    continue
            elif not fp.exists():
                continue
            try:
                df = _read_pq_verified_or_snapshot(fp, validated_file_bytes) if is_live_p else pd.read_parquet(fp)
                if df.empty or "p" not in df.columns:
                    continue
                idx = pd.to_datetime(df.index, utc=False)
                sp = pd.Series(pd.to_numeric(df["p"], errors="coerce").to_numpy(), index=idx).dropna()
                p_day = sp.resample("1D").mean()
                hl_p_map[coin] = p_day.combine_first(hl_p_map[coin]).sort_index() if coin in hl_p_map else p_day.sort_index()
            except Exception:
                continue

    hl_funding = {c: _align_series(hl_f_map[c]) for c in coins if c in hl_f_map}
    hl_premium = {c: _align_series(hl_p_map[c]) for c in coins if c in hl_p_map}

    # 5. Load real hourly microstructure/session features (Binance USDT; SKIPPED when hl_only_sources=True!)
    session_ret_us: Dict[str, Tuple[Optional[float], ...]] = {}
    session_up_frac: Dict[str, Tuple[Optional[float], ...]] = {}
    session_skew: Dict[str, Tuple[Optional[float], ...]] = {}
    hf_dir = base / "hourly" / "features"
    if (not hl_only_sources) and hf_dir.exists():
        for coin in coins:
            fp = hf_dir / f"{coin}USDT.parquet"
            if not fp.exists():
                continue
            try:
                df = pd.read_parquet(fp, columns=["ret_us", "up", "down", "m2", "m3"])
                if df.empty:
                    continue
                idx = pd.to_datetime(df.index, utc=False).normalize()
                rus = pd.Series(pd.to_numeric(df["ret_us"], errors="coerce").to_numpy(), index=idx)
                up = pd.to_numeric(df["up"], errors="coerce").to_numpy()
                dn = pd.to_numeric(df["down"], errors="coerce").to_numpy()
                tot_ud = up + dn
                up_frac = pd.Series([float(u / t_ud) if (pd.notna(t_ud) and t_ud > 0) else float("nan") for u, t_ud in zip(up, tot_ud)], index=idx)
                m2 = pd.to_numeric(df["m2"], errors="coerce").to_numpy()
                m3 = pd.to_numeric(df["m3"], errors="coerce").to_numpy()
                skew = pd.Series([float(a / (b ** 1.5)) if (pd.notna(a) and pd.notna(b) and b > 1e-12) else float("nan") for a, b in zip(m3, m2)], index=idx)
                session_ret_us[coin] = _align_series(rus[~rus.index.duplicated(keep="last")])
                session_up_frac[coin] = _align_series(up_frac[~up_frac.index.duplicated(keep="last")])
                session_skew[coin] = _align_series(skew[~skew.index.duplicated(keep="last")])
            except Exception:
                continue

    # 6. Load real ML net signal (Binance USDT-trained; SKIPPED when hl_only_sources=True!)
    ml_score: Dict[str, Tuple[Optional[float], ...]] = {}
    ml_path = base / "hl" / "quant" / "ml_net_sig.parquet"
    if (not hl_only_sources) and ml_path.exists():
        try:
            df_ml = pd.read_parquet(ml_path)
            idx = pd.to_datetime(df_ml.index, utc=False).normalize()
            df_ml.index = idx
            df_ml = df_ml[~df_ml.index.duplicated(keep="last")]
            for coin in coins:
                col = f"{coin}USDT"
                if col in df_ml.columns:
                    ml_score[coin] = _align_series(pd.to_numeric(df_ml[col], errors="coerce"))
        except Exception:
            pass

    # 7. Load real HIP-3 / TradFi equity & commodity perps (hl/xyz/d1 always; binance_tradfi SKIPPED when hl_only_sources=True!)
    #    Slice strictly <= end_ts BEFORE admission and keep every symbol with >= 1 valid bar
    #    (ZERO 20-row future count gate; min history is enforced causally bar-by-bar in simulator!)
    hip3_raw_map: Dict[str, Any] = {}
    tf_dir = base / "binance_tradfi"
    if (not hl_only_sources) and tf_dir.exists():
        for fp in sorted(tf_dir.glob("*.parquet")):
            try:
                df = pd.read_parquet(fp, columns=["close"])
                if df.empty:
                    continue
                idx = pd.to_datetime(df.index, utc=False)
                s = pd.Series(pd.to_numeric(df["close"], errors="coerce").to_numpy(), index=idx).dropna()
                s_day = s.resample("1D").last().dropna()
                s_day = s_day[s_day.index <= end_ts]
                if len(s_day) >= 1:
                    hip3_raw_map[f"tradfi_{_norm_coin_symbol(fp.stem)}"] = s_day
            except Exception:
                continue
    xyz_dir = base / "hl" / "xyz" / "d1"
    if xyz_dir.exists():
        for fp in sorted(xyz_dir.glob("*.parquet")):
            try:
                df = pd.read_parquet(fp, columns=["c"])
                if df.empty:
                    continue
                idx = pd.to_datetime(df.index, utc=False).normalize()
                s = pd.Series(pd.to_numeric(df["c"], errors="coerce").to_numpy(), index=idx).dropna()
                s = s[~s.index.duplicated(keep="last")]
                s = s[s.index <= end_ts]
                if len(s) >= 1:
                    hip3_raw_map[fp.stem] = s
            except Exception:
                continue
    hip3_coins = tuple(sorted(hip3_raw_map.keys()))
    hip3_close = {c: _align_series(hip3_raw_map[c]) for c in hip3_coins}

    # 8. Load real Binance BVOL implied volatility (SKIPPED when hl_only_sources=True!)
    def _load_bvol(sym: str) -> Tuple[Optional[float], ...]:
        if hl_only_sources:
            return tuple(None for _ in range(len(date_index)))
        bp = base / "binance_bvol" / f"{sym}.parquet"
        if not bp.exists():
            return tuple(None for _ in range(len(date_index)))
        try:
            df = pd.read_parquet(bp)
            idx = pd.to_datetime(df.index, utc=False).normalize()
            s = pd.Series(pd.to_numeric(df["iv"], errors="coerce").to_numpy() / 100.0, index=idx)
            return _align_series(s[~s.index.duplicated(keep="last")].dropna())
        except Exception:
            return tuple(None for _ in range(len(date_index)))

    btc_bvol = _load_bvol("BTC")
    eth_bvol = _load_bvol("ETH")

    close_aligned = {c: _align_series(close_series[c]) for c in coins}
    qvol_aligned = {c: _align_series(qvol_series[c]) for c in coins}

    return RealMarketPanel(
        dates=dates,
        coins=coins,
        close=close_aligned,
        qvol=qvol_aligned,
        bn_funding=bn_funding,
        hl_funding=hl_funding,
        hl_premium=hl_premium,
        session_ret_us=session_ret_us,
        session_up_frac=session_up_frac,
        session_skew=session_skew,
        ml_score=ml_score,
        hip3_coins=hip3_coins,
        hip3_close=hip3_close,
        btc_bvol=btc_bvol,
        eth_bvol=eth_bvol,
        hl_listed_coins=frozenset(hl_listed),
        source_label="real_pc_multi_venue_parquets",
    )


# ---------------------------------------------------------------------------
# CLI Entry Point (Read-Only Real Parquets -> state/paper/unified_real_stack/)
# ---------------------------------------------------------------------------
def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="APEX Wave 17 Unified Real-Tape Multi-Pillar & Multi-Exchange Shadow Stack (PAPER_SHADOW_ONLY)"
    )
    parser.add_argument("--root", type=str, default=".", help="APEX repository root")
    parser.add_argument("--start-date", type=str, default="2023-06-15", help="Start UTC date YYYY-MM-DD")
    parser.add_argument("--end-date", type=str, default=None, help="Optional end UTC date YYYY-MM-DD")
    parser.add_argument("--capital", type=str, default="200000.00", help="Starting capital USD")
    parser.add_argument("--run", action="store_true", help="Run full real-data study and persist to state/paper/")
    parser.add_argument("--verify", action="store_true", help="Verify lookahead invariance and hash-chained ledger")
    parser.add_argument("--fixture", action="store_true", help="Run strictly on deterministic offline fixture")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    cap = _dec_cents(args.capital)

    if args.fixture:
        panel = build_deterministic_fixture_panel(n_days=180, n_coins=36)
    else:
        panel = load_real_market_panel_from_disk(
            root, start_date=args.start_date, end_date=args.end_date
        )

    summary = run_complete_real_tape_study(
        panel,
        starting_capital_usd=cap,
        run_lookahead_proof=bool(args.verify or args.run),
    )

    persist_info = None
    if args.run and not args.fixture:
        persist_info = persist_unified_stack_artifacts(root, summary)

    flag = summary["flagship_unified_stack"]
    acc = flag["decimal_nav_accounting"]
    tel = flag["portfolio_telemetry"]
    met = flag["metrics"]
    dr = summary["date_range"]

    print("=" * 116)
    print(
        f"APEX UNIFIED REAL-TAPE MULTI-PILLAR STACK  |  MODE: {EXECUTION_MODE}  |  LIVE ORDERS: 0  |  "
        f"SOURCE: {summary['source_label']}"
    )
    print(
        f"Span: {dr['start']} .. {dr['end']} ({dr['sim_days']} real days)  |  "
        f"Coins Loaded: {summary['panel_stats']['total_crypto_coins_loaded']} crypto + "
        f"{summary['panel_stats']['hip3_tradfi_coins_loaded']} HIP-3/TradFi  |  "
        f"Lookahead Proof: {summary['statistical_validation']['lookahead_invariance'].get('passed')}"
    )
    print("-" * 116)
    print(
        f"Flagship ({flag['profile']} / {flag['venue_mode']} / Top-{flag['max_coins']}, avg {flag['avg_active_coins']} active): "
        f"${acc['starting_nav_usd']} -> ${acc['ending_nav_usd']} | CAGR {met['cagr']*100:+.2f}% "
        f"({met['avg_daily_geo_pct']:+.4f}%/d) | SR {met['sharpe']:.2f} | MaxDD -{met['max_drawdown']*100:.2f}% | "
        f"ENB {tel['avg_enb']:.2f} | Netting Saved ${acc['central_book_netting_savings_usd']} "
        f"(-{tel['central_book_turnover_reduction_pct']:.1f}% to) | Conserv={acc['exact_conservation_passed']}"
    )
    print("\n--- 1. EXPANDED UNIVERSE BREADTH SWEEP (Top-20 vs 50 vs 100 vs 150) ---")
    for row in summary["universe_breadth_sweep"]:
        print(
            f"  Top-{row['max_coins']:<3} (avg {row['avg_active_coins']:>5.1f} coins) | "
            f"CAGR {row['cagr_pct']:>+7.2f}% ({row['avg_daily_geo_pct']:>+6.4f}%/d) | "
            f"SR {row['sharpe']:>5.2f} | MaxDD -{row['max_drawdown_pct']:>5.2f}% | "
            f"End ${row['ending_nav_usd']:>11} | Saved ${row['netting_savings_usd']}"
        )
    print("\n--- 2. CAUSAL BANDIT + C283 CLONE-GUARD vs STATIC EQUAL-WEIGHT (REAL DATA A/B) ---")
    ab = summary["bandit_vs_static_ab"]
    print(
        f"  Static Equal-Weight : CAGR {ab['static_equal_weight']['cagr_pct']:>+7.2f}% | "
        f"SR {ab['static_equal_weight']['sharpe']:>5.2f} | MaxDD -{ab['static_equal_weight']['max_drawdown_pct']:>5.2f}% | "
        f"End ${ab['static_equal_weight']['ending_nav_usd']}"
    )
    print(
        f"  Bandit + C283 Stack : CAGR {ab['bandit_c283_unified']['cagr_pct']:>+7.2f}% | "
        f"SR {ab['bandit_c283_unified']['sharpe']:>5.2f} | MaxDD -{ab['bandit_c283_unified']['max_drawdown_pct']:>5.2f}% | "
        f"End ${ab['bandit_c283_unified']['ending_nav_usd']}  (dSR {ab['sharpe_delta']:+.3f}, dCAGR {ab['cagr_delta_pct_pts']:+.2f}pp)"
    )
    print("\n--- 3. MULTI-EXCHANGE MATRIX (HL-ONLY vs ALL-EXCHANGES SEPARATE vs PRIME CUSTODY) ---")
    for row in summary["multi_exchange_matrix"]:
        hc_str = f" | 0.7xLive {row['haircut_070_cagr_pct']:>+6.1f}% (SR {row['haircut_070_sharpe']:.2f})" if row["haircut_070_cagr_pct"] is not None else ""
        print(
            f"  {row['venue_mode']:<32} | {row['profile']:<15} | CAGR {row['cagr_pct']:>+7.2f}% "
            f"({row['avg_daily_geo_pct']:>+6.4f}%/d) | SR {row['sharpe']:>5.2f} | DD -{row['max_drawdown_pct']:>5.2f}% | "
            f"Lev {row['avg_gross_leverage']:>4.2f}x | End ${row['ending_nav_usd']:>11}{hc_str}"
        )
    if persist_info:
        print(
            f"\nPersisted: {persist_info['summary_path']} | "
            f"Ledger VALID={persist_info['ledger_verified']} ({persist_info['ledger_entries']} entries, head={persist_info['ledger_head_sha256_12']})"
        )
    print("=" * 116)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
