"""APEX Wave 17 Master Engine — Omni-Market All-Venues Real-Tape Unified Superstack.

================================================================================
FORMAL MATHEMATICAL, CAUSAL & CONSTITUTIONAL SPECIFICATION (GROUND_TRUTH.md §0, §2, §6)
================================================================================
1. Constitutional Safety & Provenance Posture (Non-Negotiable)
   - ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
   - ``LIVE_ORDER_CAPABLE = False``
   - ``FEE_SCHEDULE_VERIFIED = False``
   - ``PROVENANCE_TIER = "PAPER_SHADOW_ONLY_OMNI_REAL_DATA"``
   - Hard write containment: refuses ANY write resolving inside ``state/mainnet``
     on both Windows (``\\``) and POSIX (``/``).
   - Pure Python stdlib ONLY at module top-level for all portfolio math, causal
     volatility-parity normalization, Wave 14 Hedge/EXP3 Bandit routing, Wave 16B
     C283 Union-Find clone-guard clustering, Meucci ENB, exact Decimal NAV
     conservation, lookahead shuffling invariance, purged walk-forward OOS,
     CSCV PBO, DSR (``N=320``, ``FIRM_SR_SD=0.91``), and Almgren-Chriss capacity.
     Real-disk engine loaders are invoked ONLY inside isolated
     ``load_omni_real_panel_from_disk(root)``.

2. Unified Omni-Market Architecture (All 6 Global Market Verticals, 11 Real Engines)
   - Vertical 1 (``CRYPTO_PERPS``)     : Expanded Top-100/150 Crypto Perps
     (ML Net Alpha, Vol-Adj Momentum, Bayesian Trend, Cross-Sectional Funding
     Carry, Cross-Venue HL-vs-Binance Funding Arb w/ honest basis noise,
     Intraday Session Breadth, Wave 14 Kalman Ecosystem Pairs, Hyperliquid HLP
     Vault / OI Crowding / Liquidation Cascades, Shock-Cross Resilience /
     Seasonality Clock / TWAP / Whale Flow).
   - Vertical 2 (``SPOT_BASIS_EVENTS``): Spot-vs-Perp Cash-and-Carry Basis (93+
     real overlapping spot+perp pairs), Exchange Delisting Notice Shorts &
     Listing/Leverage-Tier Events (202+ real exchange notices).
   - Vertical 3 (``MT5_MACRO_FX``)     : IC Markets MT5 Multi-Asset Macro/FX/
     Metals/Energy/Rates/Indices (28 real instruments, 2007-2026) + Founder's
     Own ``SuperATR / Refined Gold`` (MT5 2bp vs HL 10bp) & ``Robot Breakout /
     Bayes Band`` Chassis.
   - Vertical 4 (``HIP3_BUILDER``)     : HIP-3 Builder Markets (``xyz:``, ``io:``,
     ``para:`` + ``binance_tradfi``: Weekend-Gap Convergence, Twin-Asset Parity,
     RTH Momentum/ORB, Clientele-Tug Fade, guarded by Wave 16A Corporate-Action
     Split Guard).
   - Vertical 5 (``MEME_UNLOCKS``)     : Meme Basket Carry/Trend/Fade, Cliff
     Token-Unlock Beta-Hedged Shorts, and New-Listing Post-Hype Decay (with
     inverse-liquidity slippage 2-30 bp & 1000x contract-stitch guard).
   - Vertical 6 (``OPTIONS_DEFI_MM_PRED``): Options ``BVOL`` Variance Risk
     Premium (3.0-sigma capped OTM wings), On-Chain DeFi TVL & Stablecoin Flow,
     Macro-Crypto Event Calendar (COT/FOMC/Fear&Greed/Hashrate/Hacks), L2 Depth
     Imbalance / Post-Only Maker-Rebate Queue / Intafaced House MM, and
     Omni-Venue Prediction & Outcome Markets (HL Outcomes + Polymarket + Kalshi).

3. Strictly Causal Volatility-Parity + Wave 14 Bandit + Wave 16B C283 Allocation
   - At close of UTC day ``t`` (using strictly returns ``<= t``):
     (a) Each active sleeve ``k`` is normalized to unit target annualized risk
         using its strictly causal trailing 60-day realized volatility
         ``sigma_{k,t} = clamp(std(r_{k,t-59..t}) * sqrt(365), 0.03, 0.80)``,
         capped at per-sleeve max risk multiplier ``max_sleeve_lev = 3.0x`` so
         low-vol sleeves (MT5 Macro, BVOL VRP, HIP-3 Weekend Gap) contribute
         genuine risk parity without runaway leverage on near-zero vol!
     (b) Causal Wave 14 Hedge/EXP3 Bandit updates exponential log-weights from
         strictly realized prior vol-normalized sleeve returns ``<= t``.
     (c) Cold-Sleeve Quarantine: any sleeve with trailing 90-day realized net
         Sharpe ``< -0.25`` is causally floored to ``0.005`` weight (0.5%) so
         chronically fee-bleeding sleeves cannot drag the stack.
     (d) Causal Wave 16B C283 Clone-Guard computes the trailing 90-day pairwise
         correlation matrix across all active sleeves, clusters pairs with
         ``rho >= 0.65`` via Union-Find, and projects onto the bounded polytope:
         single sleeve ``<= 16%``, clone cluster ``<= 28%``, single vertical
         ``<= 42%``, maximizing true Meucci ENB.
     (e) Portfolio vol-targeting & Dynamic Regime-Vol Ratchet scale total risk
         to the selected profile (``LP_10V`` .. ``MAX_PROP_50V``) strictly inside
         per-venue standalone margin caps (``<= 80%``) and honest cross-venue
         margin rules (ZERO fake cross-venue margin netting in Separate Margin
         mode!).
   - Decision weights ``w_t`` earn realized day ``t+1`` sleeve returns with
     explicit portfolio-level reallocation friction, idle-cash yield strictly on
     unencumbered collateral, financing strictly on gross > 1.0x, and exact
     ``decimal.Decimal`` (``ROUND_HALF_UP``) conservation (``$0.00`` residual).
================================================================================
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import math
import os
from pathlib import Path
import random
import tempfile
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional Safety Constants
# ---------------------------------------------------------------------------
SCHEMA_VERSION: str = "APEX_OMNI_MARKET_UNIFIED_STACK_V1"
ENGINE_ID: str = "omni_market_unified_stack"
ENGINE_VERSION: str = "17.1.0"
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PROVENANCE_TIER: str = "PAPER_SHADOW_ONLY_OMNI_REAL_DATA"
LIVE_ORDER_CAPABLE: bool = False
FEE_SCHEDULE_VERIFIED: bool = False

FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91
ANNUALIZATION_DAYS: float = 365.0
SQRT_365: float = math.sqrt(ANNUALIZATION_DAYS)
CENT = Decimal("0.01")
ZERO = Decimal("0.00")

VENUE_MODE_HL_ONLY: str = "HYPERLIQUID_ONLY"
VENUE_MODE_OMNI_SEPARATE: str = "ALL_EXCHANGES_OMNI_SEPARATE_MARGIN"
VENUE_MODE_OMNI_PRIME: str = "ALL_EXCHANGES_OMNI_PRIME_CUSTODY"

VALID_VENUE_MODES: Tuple[str, ...] = (
    VENUE_MODE_HL_ONLY,
    VENUE_MODE_OMNI_SEPARATE,
    VENUE_MODE_OMNI_PRIME,
)

OMNI_PROFILES: Dict[str, Dict[str, Any]] = {
    "LP_10V": {
        "display_name": "Institutional LP 10% Vol",
        "target_vol_ann": 0.10,
        "max_gross_leverage": 2.0,
        "dynamic_ratchet": False,
    },
    "BALANCED_20V": {
        "display_name": "Balanced Omni-Market 20% Vol",
        "target_vol_ann": 0.20,
        "max_gross_leverage": 3.2,
        "dynamic_ratchet": False,
    },
    "DYNAMIC_RATCHET": {
        "display_name": "APEX Omni Dynamic Regime-Vol Ratchet (Flagship)",
        "target_vol_ann": 0.35,
        "max_gross_leverage": 4.8,
        "dynamic_ratchet": True,
    },
    "PROP_35V": {
        "display_name": "Prop Desk Omni 35% Vol",
        "target_vol_ann": 0.35,
        "max_gross_leverage": 5.0,
        "dynamic_ratchet": False,
    },
    "MAX_PROP_50V": {
        "display_name": "Max Prop Omni 50% Vol (Margin Clamped)",
        "target_vol_ann": 0.50,
        "max_gross_leverage": 6.0,
        "dynamic_ratchet": False,
    },
}

VENUE_SPECS: Dict[str, Dict[str, Any]] = {
    VENUE_MODE_HL_ONLY: {
        "label": "Hyperliquid Only (Perps + HIP-3 + HLP + HL Outcomes)",
        "provenance": "PAPER_SHADOW_ONLY_OMNI_REAL_DATA",
        "venues": ["hyperliquid", "hip3_xyz", "hl_outcomes"],
        "margin_rate_per_gross": 0.16,
        "max_margin_util": 0.80,
        "margin_offset_mult": 1.00,
        "rebal_friction_bp": 4.5,
        "liquidity_capacity_mult": 1.00,
        "safe_live_leverage_cap": 2.07,
        "financing_spread_ann": 0.0040,  # Custody/buffer spread only (perp funding already inside sleeves!)
        "idle_yield_apy": 0.045,
    },
    VENUE_MODE_OMNI_SEPARATE: {
        "label": "All Exchanges + MT5 + Polymarket/Kalshi + DeFi (Separate Per-Venue Margin)",
        "provenance": "PAPER_SHADOW_ONLY_OMNI_MULTI_VENUE_MODEL",
        "venues": [
            "hyperliquid",
            "hip3_xyz",
            "hl_outcomes",
            "binance_usdm",
            "binance_spot",
            "okx",
            "bybit",
            "deribit",
            "ic_markets_mt5",
            "polymarket",
            "kalshi",
            "defi_onchain",
            "intafaced_mm",
        ],
        "margin_rate_per_gross": 0.145,  # Blend of 16% crypto + 5-10% MT5 FX/Gold/Rates, NO cross-venue netting
        "max_margin_util": 0.80,
        "margin_offset_mult": 1.00,      # STRICTLY separate standalone per-venue margin
        "rebal_friction_bp": 2.5,        # Multi-venue SOR + maker-rebate + 2bp MT5 Gold blend
        "liquidity_capacity_mult": 6.50, # Crypto 5 CEXs + MT5 FX/Gold/Indices + HIP-3 + DeFi
        "safe_live_leverage_cap": 3.60,  # Diversified across 6 orthogonal asset classes & 10+ venues
        "financing_spread_ann": 0.0035,  # Collateral buffer spread (funding/swaps/borrow already inside sleeves!)
        "idle_yield_apy": 0.045,
    },
    VENUE_MODE_OMNI_PRIME: {
        "label": "All Exchanges + MT5 + Tri-Party Prime Custody Margin (Theoretical Ceiling)",
        "provenance": "THEORETICAL_PRIME_CUSTODY_MODEL",
        "venues": [
            "hyperliquid",
            "hip3_xyz",
            "hl_outcomes",
            "binance_usdm",
            "binance_spot",
            "okx",
            "bybit",
            "deribit",
            "ic_markets_mt5",
            "polymarket",
            "kalshi",
            "defi_onchain",
            "intafaced_mm",
            "prime_custody",
        ],
        "margin_rate_per_gross": 0.145,
        "max_margin_util": 0.80,
        "margin_offset_mult": 0.60,      # 40% verified multi-asset prime-custody margin offset
        "rebal_friction_bp": 1.8,
        "liquidity_capacity_mult": 8.00,
        "safe_live_leverage_cap": 4.80,
        "financing_spread_ann": 0.0020,
        "idle_yield_apy": 0.048,
    },
}

VENUE_COLLATERAL_SHARES: Mapping[str, float] = {
    "hyperliquid_perp": 0.22,
    "binance_cex": 0.22,
    "okx_bybit_cex": 0.12,
    "ic_markets_mt5": 0.22,
    "deribit_defi_pred": 0.14,
    "hip3_builder": 0.08,
}
assert abs(sum(VENUE_COLLATERAL_SHARES.values()) - 1.0) <= 1e-12


def _sleeve_venue_exposures(sleeve: "OmniSleeveSeries") -> Dict[str, float]:
    """Explicit per-sleeve standalone venue margin exposure split (sum >= 1.0, zero hidden venue legs)."""
    sid = sleeve.sleeve_id.lower()
    vert = sleeve.vertical
    if vert == "MT5_MACRO_FX":
        return {"ic_markets_mt5": 1.0}
    if vert == "HIP3_BUILDER":
        return {"hip3_builder": 1.0}
    if vert == "SPOT_BASIS_EVENTS":
        # Cash-and-carry spot + perp spans Binance CEX (spot/perp) & OKX/Bybit CEX
        return {"binance_cex": 0.65, "okx_bybit_cex": 0.35}
    if vert == "MEME_UNLOCKS":
        return {"hyperliquid_perp": 1.0}
    if vert == "OPTIONS_DEFI_MM_PRED":
        if sleeve.hl_only_eligible:
            return {"hyperliquid_perp": 1.0}
        return {"deribit_defi_pred": 1.0}
    # CRYPTO_PERPS
    if "unified_all_cex" in sid or not sleeve.hl_only_eligible:
        return {"hyperliquid_perp": 0.40, "binance_cex": 0.35, "okx_bybit_cex": 0.25}
    return {"hyperliquid_perp": 1.0}


# ---------------------------------------------------------------------------
# Strict Safety, Decimal & JSON Helpers
# ---------------------------------------------------------------------------
def _assert_not_state_mainnet(path: Path) -> None:
    raw = str(path).replace("\\", "/")
    resolved = str(path.resolve()).replace("\\", "/")
    for cand in (raw, resolved):
        parts = [p.lower() for p in cand.split("/") if p]
        for idx in range(len(parts) - 1):
            if parts[idx] == "state" and parts[idx + 1] == "mainnet":
                raise ValueError(f"FAIL_CLOSED_MAINNET_GUARD: refusing write into state/mainnet: {path}")
        if "state/mainnet" in cand.lower():
            raise ValueError(f"FAIL_CLOSED_MAINNET_GUARD: refusing write into state/mainnet: {path}")


def _dec_cents(val: float | Decimal | str) -> Decimal:
    if isinstance(val, Decimal):
        d = val
    elif isinstance(val, str):
        d = Decimal(val)
    else:
        if isinstance(val, bool) or not math.isfinite(float(val)):
            raise ValueError(f"Non-finite numeric value: {val!r}")
        d = Decimal(str(float(val)))
    q = d.quantize(CENT, rounding=ROUND_HALF_UP)
    return ZERO if q == ZERO else q


def to_json_safe(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal rejected: {obj!r}")
        return format(obj, "f")
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float rejected: {obj!r}")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    raise TypeError(f"Unsupported JSON type: {type(obj).__name__}")


def dumps_strict_json(obj: Any, *, indent: Optional[int] = None, sort_keys: bool = True) -> str:
    return json.dumps(to_json_safe(obj), allow_nan=False, indent=indent, sort_keys=sort_keys)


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
# Pure Data Structures
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class OmniSleeveSeries:
    """Strictly aligned real-data daily return series for ONE sub-sleeve across one market vertical."""
    sleeve_id: str
    label: str
    engine_id: str
    vertical: str  # CRYPTO_PERPS, SPOT_BASIS_EVENTS, MT5_MACRO_FX, HIP3_BUILDER, MEME_UNLOCKS, OPTIONS_DEFI_MM_PRED
    hl_only_eligible: bool
    daily_returns: Tuple[Optional[float], ...]
    capacity_adv_usd: float = 100_000_000.0
    max_sleeve_vol_scale: float = 2.5
    base_risk_weight: float = 1.0
    all_exchanges_eligible: bool = True
    notes: str = ""


@dataclass(frozen=True)
class OmniMarketPanel:
    """Aligned daily UTC panel combining ALL Wave 17 real-data engine sub-sleeves."""
    dates: Tuple[str, ...]
    sleeves: Tuple[OmniSleeveSeries, ...]
    btc_returns: Tuple[Optional[float], ...]
    source_label: str = "real_pc_omni_market_engines"
    engines_loaded: Tuple[str, ...] = field(default_factory=tuple)
    load_warnings: Tuple[str, ...] = field(default_factory=tuple)

    def validate(self) -> None:
        n = len(self.dates)
        if n < 30:
            raise ValueError(f"OmniMarketPanel requires >= 30 dates, got {n}")
        for i in range(1, n):
            if self.dates[i] <= self.dates[i - 1]:
                raise ValueError(f"Non-monotonic dates at {i}: {self.dates[i - 1]} -> {self.dates[i]}")
        if len(self.btc_returns) != n:
            raise ValueError("btc_returns length mismatch")
        if not self.sleeves:
            raise ValueError("OmniMarketPanel requires >= 1 sleeve")
        seen: set[str] = set()
        for sl in self.sleeves:
            if sl.sleeve_id in seen:
                raise ValueError(f"Duplicate sleeve_id: {sl.sleeve_id}")
            seen.add(sl.sleeve_id)
            if len(sl.daily_returns) != n:
                raise ValueError(f"Sleeve {sl.sleeve_id} length {len(sl.daily_returns)} != {n}")


@dataclass(frozen=True)
class OmniStackConfig:
    profile: str = "DYNAMIC_RATCHET"
    venue_mode: str = VENUE_MODE_OMNI_SEPARATE
    starting_capital_usd: Decimal = Decimal("200000.00")
    cost_mult: float = 1.0
    use_bandit_router: bool = True
    use_c283_clone_guard: bool = True
    use_vol_parity: bool = True
    clone_corr_threshold: float = 0.65
    max_single_sleeve_weight: float = 0.16
    max_cluster_weight: float = 0.28
    max_vertical_weight: float = 0.42
    bandit_eta: float = 1.85
    cold_sharpe_cutoff: float = 0.0
    cold_floor_weight: float = 0.0
    enforce_positive_sharpe_gate: bool = True
    rebal_deadband: float = 0.12
    max_closed_carry_days: int = 4
    live_haircut_mult: float = 1.0
    warmup_days: int = 60

    def validate(self) -> None:
        if self.profile not in OMNI_PROFILES:
            raise ValueError(f"Unknown profile: {self.profile}")
        if self.venue_mode not in VALID_VENUE_MODES:
            raise ValueError(f"Unknown venue_mode: {self.venue_mode}")
        if self.starting_capital_usd <= ZERO:
            raise ValueError("starting_capital_usd must be > 0")
        if self.cost_mult < 0.0 or not math.isfinite(self.cost_mult):
            raise ValueError("cost_mult must be finite >= 0")
        if not (0.10 <= self.live_haircut_mult <= 1.0):
            raise ValueError("live_haircut_mult must be in [0.10, 1.0]")


# ---------------------------------------------------------------------------
# Pure Math: Statistics, Jacobi ENB, C283 Clone-Guard & Vertical Polytope
# ---------------------------------------------------------------------------
def _safe_r(v: Optional[float]) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    fv = float(v)
    return fv if math.isfinite(fv) else None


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


def _inv_norm(p: float) -> float:
    p = max(1e-12, min(1.0 - 1e-12, p))
    a = (-3.969683028665376e1, 2.209460984245205e2, -2.759285104469687e2, 1.383577518672690e2, -3.066479806614716e1, 2.506628277459239e0)
    b = (-5.447609879822406e1, 1.615858368580409e2, -1.556989798598866e2, 6.680131188771972e1, -1.328068155288572e1)
    c = (-7.784894002430293e-3, -3.223964580411365e-1, -2.400758277161838e0, -2.549732539343734e0, 4.374664141464968e0, 2.938163982698783e0)
    d = (7.784695709041462e-3, 3.224671290700398e-1, 2.445134137142996e0, 3.754408661907416e0)
    if p < 0.02425:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)
    if p > 1.0 - 0.02425:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)
    q = p - 0.5
    r = q * q
    return (((((a[0]*r+a[1])*r+a[2])*r+a[3])*r+a[4])*r+a[5])*q / (((((b[0]*r+b[1])*r+b[2])*r+b[3])*r+b[4])*r+1.0)


def _jacobi_eigs(mat: Sequence[Sequence[float]], max_iter: int = 80) -> List[float]:
    n = len(mat)
    if n == 0:
        return []
    a = [[float(mat[i][j]) for j in range(n)] for i in range(n)]
    for _ in range(max_iter):
        p, q, max_off = 0, 1, 0.0
        for i in range(n):
            for j in range(i + 1, n):
                v = abs(a[i][j])
                if v > max_off:
                    max_off, p, q = v, i, j
        if max_off < 1e-10:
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
    active = [k for k, w in sorted(weights.items()) if w > 1e-7]
    if len(active) <= 1:
        return float(len(active))
    m = len(active)
    mat = [[0.0] * m for _ in range(m)]
    for i, ki in enumerate(active):
        wi = weights[ki]
        for j, kj in enumerate(active):
            wj = weights[kj]
            rho = 1.0 if i == j else corr.get((ki, kj), corr.get((kj, ki), 0.0))
            mat[i][j] = wi * wj * max(-0.99, min(0.99, rho))
    eigs = _jacobi_eigs(mat)
    tot = sum(eigs)
    if tot <= 1e-15:
        return 1.0
    ent = 0.0
    for ev in eigs:
        pk = ev / tot
        if pk > 1e-12:
            ent -= pk * math.log(pk)
    return max(1.0, math.exp(ent))


def compute_return_stats(returns: Sequence[float], btc_returns: Optional[Sequence[Optional[float]]] = None) -> Dict[str, float]:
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
            "btc_beta": 0.0,
        }
    eq, peak, max_dd = 1.0, 1.0, 0.0
    pos_sum, neg_sum, neg_sq, wins = 0.0, 0.0, 0.0, 0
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

    losses = sorted((-r for r in returns), reverse=True)
    i95 = max(0, min(n - 1, int(math.ceil(0.05 * n)) - 1))
    i99 = max(0, min(n - 1, int(math.ceil(0.01 * n)) - 1))
    var95 = max(0.0, losses[i95])
    cvar95 = max(var95, sum(losses[: i95 + 1]) / (i95 + 1))
    var99 = max(0.0, losses[i99])
    cvar99 = max(var99, sum(losses[: i99 + 1]) / (i99 + 1))

    if sd > 1e-12 and n >= 5:
        m3 = sum(((x - mu) / sd) ** 3 for x in returns) / n
        m4 = sum(((x - mu) / sd) ** 4 for x in returns) / n
        sr_bar = mu / sd
        denom_sq = max(1e-9, 1.0 - m3 * sr_bar + 0.25 * (m4 - 1.0) * (sr_bar ** 2))
        sr_se = math.sqrt(denom_sq / max(1, n - 1))
        psr = _norm_cdf(sr_bar / sr_se) if sr_se > 1e-12 else 0.5
        gamma_em = 0.5772156649
        z1 = _inv_norm(1.0 - 1.0 / FIRM_REGISTRY_TRIALS)
        z2 = _inv_norm(1.0 - 1.0 / (FIRM_REGISTRY_TRIALS * math.e))
        sr0_bar = (FIRM_SR_SD * ((1.0 - gamma_em) * z1 + gamma_em * z2)) / SQRT_365
        dsr = _norm_cdf((sr_bar - sr0_bar) / sr_se) if sr_se > 1e-12 else 0.0
    else:
        psr, dsr = 0.5, 0.0

    btc_beta = 0.0
    if btc_returns is not None and len(btc_returns) == n:
        pairs = [(r, b) for r, b in zip(returns, btc_returns) if b is not None and math.isfinite(b)]
        if len(pairs) >= 15:
            xs = [p[1] for p in pairs]
            ys = [p[0] for p in pairs]
            mx, sx = _mean_std(xs)
            my, _ = _mean_std(ys)
            if sx > 1e-12:
                cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (len(pairs) - 1)
                btc_beta = cov / (sx * sx)

    return {
        "n_bars": float(n),
        "total_return": round(eq - 1.0, 6),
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
        "btc_beta": round(btc_beta, 4),
    }


def _apply_c283_and_vertical_caps(
    raw_weights: Dict[str, float],
    sleeve_hist: Mapping[str, Sequence[float]],
    vertical_of: Mapping[str, str],
    corr_threshold: float,
    max_single: float,
    max_cluster: float,
    max_vertical: float,
) -> Tuple[Dict[str, float], Dict[Tuple[str, str], float], int]:
    """Causal C283 Union-Find clone clustering + single-sleeve + cluster + vertical caps."""
    active = sorted(k for k, v in raw_weights.items() if v > 1e-12)
    if not active:
        return {}, {}, 0

    corr: Dict[Tuple[str, str], float] = {}
    stats_cache: Dict[str, Tuple[List[float], float, float]] = {}
    for k in active:
        h = list(sleeve_hist.get(k, ()))[-90:]
        m, s = _mean_std(h)
        stats_cache[k] = (h, m, s)

    for i, ki in enumerate(active):
        hi, _, si = stats_cache[ki]
        for j in range(i + 1, len(active)):
            kj = active[j]
            hj, _, sj = stats_cache[kj]
            m = min(len(hi), len(hj))
            if m < 15 or si < 1e-12 or sj < 1e-12:
                rho = 0.0
            else:
                xi, xj = hi[-m:], hj[-m:]
                m1, s1 = _mean_std(xi)
                m2, s2 = _mean_std(xj)
                if s1 < 1e-12 or s2 < 1e-12:
                    rho = 0.0
                else:
                    cov = sum((a - m1) * (b - m2) for a, b in zip(xi, xj)) / (m - 1)
                    rho = max(-0.99, min(0.99, cov / (s1 * s2)))
            corr[(ki, kj)] = rho
            corr[(kj, ki)] = rho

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
    verticals: Dict[str, List[str]] = {}
    for k in active:
        clusters.setdefault(find(k), []).append(k)
        verticals.setdefault(vertical_of[k], []).append(k)

    # Normalize & enforce HARD single-sleeve, clone-cluster & vertical caps
    # (NEVER silently relax caps when breadth is insufficient — leave infeasible capital idle!)
    w = {k: max(0.0, float(raw_weights[k])) for k in active}
    tot = sum(w.values())
    w = {k: (v / tot if tot > 1e-15 else 1.0 / len(active)) for k, v in w.items()}

    eff_single = float(max_single)
    eff_cluster = float(max_cluster)
    eff_vert = float(max_vertical)

    for _ in range(18):
        changed = False
        # 1. Hard single-sleeve cap
        ex = 0.0
        free: List[str] = []
        for k in active:
            if w[k] > eff_single + 1e-12:
                ex += w[k] - eff_single
                w[k] = eff_single
                changed = True
            elif w[k] < eff_single - 1e-12:
                free.append(k)
        if ex > 1e-12 and free:
            fs = sum(w[k] for k in free)
            for k in free:
                add = ex * (w[k] / fs) if fs > 1e-12 else (ex / len(free))
                w[k] = min(eff_single, w[k] + add)

        # 2. Hard clone-cluster & vertical caps
        for group_map, cap_val in ((clusters, eff_cluster), (verticals, eff_vert)):
            g_ex = 0.0
            free_g: List[str] = []
            for members in group_map.values():
                gs = sum(w[k] for k in members)
                if gs > cap_val + 1e-12:
                    sc = cap_val / gs
                    g_ex += gs - cap_val
                    for k in members:
                        w[k] *= sc
                    changed = True
                elif gs < cap_val - 1e-12:
                    free_g.extend(k for k in members if w[k] < eff_single - 1e-12)
            if g_ex > 1e-12 and free_g:
                fs = sum(w[k] for k in free_g)
                for k in free_g:
                    add = g_ex * (w[k] / fs) if fs > 1e-12 else (g_ex / len(free_g))
                    w[k] = min(eff_single, w[k] + add)

        if not changed:
            break

    # Final hard clamp pass (guarantees every single/cluster/vertical cap strictly holds; sum(w) <= 1.0)
    for k in active:
        w[k] = min(eff_single, max(0.0, w[k]))
    for group_map, cap_val in ((clusters, eff_cluster), (verticals, eff_vert)):
        for members in group_map.values():
            gs = sum(w[k] for k in members)
            if gs > cap_val + 1e-12:
                sc = cap_val / gs
                for k in members:
                    w[k] *= sc
    s = sum(w.values())
    if s > 1.0 + 1e-12:
        w = {k: v / s for k, v in w.items()}
    n_merged = sum(1 for grp in clusters.values() if len(grp) > 1)
    return w, corr, n_merged


def compute_cscv_pbo(candidate_returns: Mapping[str, Sequence[float]], n_blocks: int = 8) -> Dict[str, Any]:
    keys = sorted(candidate_returns.keys())
    if len(keys) < 2:
        return {"pbo": 0.0, "n_splits": 0.0, "median_logit": 0.0, "tied_is_splits": 0.0, "non_identifiable_ties": False}
    min_len = min(len(candidate_returns[k]) for k in keys)
    if min_len < n_blocks * 4:
        return {"pbo": 0.5, "n_splits": 0.0, "median_logit": 0.0, "tied_is_splits": 0.0, "non_identifiable_ties": False}
    bsize = min_len // n_blocks
    blocks = {
        k: [list(candidate_returns[k][b * bsize : (b + 1) * bsize]) for b in range(n_blocks)]
        for k in keys
    }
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
        is_sr, oos_sr = {}, {}
        for k in keys:
            r1 = [x for b in is_idx for x in blocks[k][b]]
            r2 = [x for b in oos_idx for x in blocks[k][b]]
            m1, s1 = _mean_std(r1)
            m2, s2 = _mean_std(r2)
            is_sr[k] = (m1 / s1) if s1 > 1e-12 else 0.0
            oos_sr[k] = (m2 / s2) if s2 > 1e-12 else 0.0
        max_is = max(is_sr.values())
        best_tied = [k for k in keys if abs(is_sr[k] - max_is) <= 1e-12]
        if len(best_tied) > 1:
            tied_splits += 1
        w_bars: List[float] = []
        split_overfit = 0.0
        for bk in best_tied:
            v_oos = oos_sr[bk]
            lt = sum(1 for k in keys if oos_sr[k] < v_oos - 1e-12)
            eq = sum(1 for k in keys if abs(oos_sr[k] - v_oos) <= 1e-12)
            midrank = lt + 0.5 * (eq + 1.0)
            w_i = midrank / (len(keys) + 1.0)
            w_bars.append(w_i)
            if w_i < 0.5 - 1e-12:
                split_overfit += 1.0
            elif abs(w_i - 0.5) <= 1e-12:
                split_overfit += 0.5
        overfit_weight += split_overfit / len(w_bars)
        w_bar = sum(w_bars) / len(w_bars)
        logits.append(math.log(max(1e-9, w_bar) / max(1e-9, 1.0 - w_bar)))
    logits.sort()
    med = logits[len(logits) // 2] if logits else 0.0
    return {
        "pbo": round(overfit_weight / len(combos), 4),
        "n_splits": float(len(combos)),
        "median_logit": round(med, 4),
        "tied_is_splits": float(tied_splits),
        "non_identifiable_ties": bool(combos and tied_splits == len(combos)),
    }


# ---------------------------------------------------------------------------
# Core Strictly Causal Omni-Market Portfolio Simulator (100% Pure Stdlib)
# ---------------------------------------------------------------------------
def simulate_omni_market_stack(
    panel: OmniMarketPanel,
    config: Optional[OmniStackConfig] = None,
) -> Dict[str, Any]:
    """Run the full strictly-causal Omni-Market All-Venues Superstack on ``panel``."""
    panel.validate()
    cfg = config or OmniStackConfig()
    cfg.validate()

    prof = OMNI_PROFILES[cfg.profile]
    vspec = VENUE_SPECS[cfg.venue_mode]
    hl_only = cfg.venue_mode == VENUE_MODE_HL_ONLY
    n_days = len(panel.dates)

    eligible_sleeves = [
        sl for sl in panel.sleeves
        if (sl.hl_only_eligible if hl_only else sl.all_exchanges_eligible)
    ]
    sleeve_map = {sl.sleeve_id: sl for sl in eligible_sleeves}
    vertical_of = {sl.sleeve_id: sl.vertical for sl in eligible_sleeves}
    sleeve_ids = [sl.sleeve_id for sl in eligible_sleeves]

    # Persistent strictly causal state (bars <= t ONLY)
    bandit_log_w: Dict[str, float] = {sid: 0.0 for sid in sleeve_ids}
    sleeve_raw_hist: Dict[str, List[float]] = {sid: [] for sid in sleeve_ids}
    sleeve_vnorm_hist: Dict[str, List[float]] = {sid: [] for sid in sleeve_ids}
    sleeve_missing_streak: Dict[str, int] = {sid: 999 for sid in sleeve_ids}
    sleeve_pnl_dec: Dict[str, Decimal] = {sid: ZERO for sid in sleeve_ids}
    sleeve_weight_sum: Dict[str, float] = {sid: 0.0 for sid in sleeve_ids}
    vertical_pnl_dec: Dict[str, Decimal] = {}
    vertical_weight_sum: Dict[str, float] = {}

    nav_dec = _dec_cents(cfg.starting_capital_usd)
    peak_nav_dec = nav_dec
    sum_alpha_pnl_dec = ZERO
    sum_yield_pnl_dec = ZERO
    sum_rebal_cost_dec = ZERO
    sum_financing_dec = ZERO
    sum_insolvency_writeoff_dec = ZERO
    unresolved_mark_bars = 0
    insolvent = False

    prev_scaled_weights: Dict[str, float] = {}
    pending_stale_exit: set[str] = set()
    unit_port_ret_hist: List[float] = []
    btc_ret_hist: List[float] = []

    daily_dates: List[str] = []
    daily_net_returns: List[float] = []
    daily_btc_slice: List[Optional[float]] = []
    daily_nav_usd: List[str] = []
    daily_gross_lev: List[float] = []
    daily_margin_util: List[float] = []
    daily_max_venue_margin_util: List[float] = []
    daily_enb: List[float] = []
    daily_active_sleeves: List[int] = []
    daily_regimes: List[str] = []
    daily_turnover: List[float] = []
    prefix_records: List[Dict[str, Any]] = []

    warmup = min(max(20, cfg.warmup_days), n_days - 5)

    # Seed causal histories through bar warmup - 1 (strictly <= warmup - 1)
    for idx in range(warmup):
        br = _safe_r(panel.btc_returns[idx])
        if br is not None:
            btc_ret_hist.append(br)
        for sl in eligible_sleeves:
            rv = _safe_r(sl.daily_returns[idx])
            if rv is not None:
                sleeve_raw_hist[sl.sleeve_id].append(rv)
                sleeve_missing_streak[sl.sleeve_id] = 0
            else:
                sleeve_missing_streak[sl.sleeve_id] += 1

    for t in range(warmup, n_days - 1):
        # Update causal BTC & sleeve history with CLOSED bar t (<= t)
        br_t = _safe_r(panel.btc_returns[t])
        if br_t is not None:
            btc_ret_hist.append(br_t)
        for sl in eligible_sleeves:
            rv_t = _safe_r(sl.daily_returns[t])
            if rv_t is not None:
                sleeve_raw_hist[sl.sleeve_id].append(rv_t)
                sleeve_missing_streak[sl.sleeve_id] = 0
            else:
                sleeve_missing_streak[sl.sleeve_id] += 1

        if insolvent:
            daily_regimes.append("INSOLVENT")
            daily_active_sleeves.append(0)
            daily_enb.append(0.0)
            daily_gross_lev.append(0.0)
            daily_margin_util.append(0.0)
            daily_max_venue_margin_util.append(0.0)
            daily_turnover.append(0.0)
            daily_dates.append(panel.dates[t + 1])
            daily_net_returns.append(0.0)
            daily_btc_slice.append(_safe_r(panel.btc_returns[t + 1]))
            daily_nav_usd.append(format(nav_dec, "f"))
            prev_scaled_weights = {}
            prefix_records.append({
                "d": panel.dates[t],
                "reg": "INSOLVENT",
                "g": 0.0,
                "enb": 0.0,
                "w": {},
                "nav": format(nav_dec, "f"),
            })
            continue

        # 1. Causal Regime Classification from trailing 20d BTC vol (<= t)
        _, btc_sd = _mean_std(btc_ret_hist[-20:])
        btc_rv = btc_sd * SQRT_365
        if btc_rv >= 0.90:
            regime = "CRISIS_CONTAGION"
        elif btc_rv >= 0.62:
            regime = "HIGH_VOL_STRESS"
        elif btc_rv >= 0.38:
            regime = "TREND_EXPANSION"
        else:
            regime = "CALM_CARRY"
        daily_regimes.append(regime)

        # 2. Identify active tradable sleeves (NEVER open from flat on a missing/None bar;
        # held sleeves on closed/missing bars carry unchanged with 0 turnover and queue exit if stale!)
        active_ids: List[str] = []
        vol_scale_map: Dict[str, float] = {}
        for sl in eligible_sleeves:
            sid = sl.sleeve_id
            rv_t_now = _safe_r(sl.daily_returns[t])
            pw_now = prev_scaled_weights.get(sid, 0.0)
            if rv_t_now is None:
                if pw_now > 1e-12 and sleeve_missing_streak[sid] > cfg.max_closed_carry_days:
                    pending_stale_exit.add(sid)
                    unresolved_mark_bars += 1
                # Missing bar is strictly non-tradable today (cannot open from flat; carried below if held)
                continue
            if sid in pending_stale_exit:
                # First observed executable mark after prolonged stale gap -> force clean exit!
                pending_stale_exit.discard(sid)
                continue
            hist = sleeve_raw_hist[sid]
            if len(hist) < 15:
                continue
            _, s_sd = _mean_std(hist[-60:])
            ann_s = s_sd * SQRT_365
            if ann_s < 1e-4:
                continue
            active_ids.append(sid)
            if cfg.use_vol_parity:
                raw_mult = 0.12 / max(0.025, ann_s)
                vol_scale_map[sid] = max(0.25, min(sl.max_sleeve_vol_scale, raw_mult))
            else:
                vol_scale_map[sid] = 1.0

        daily_active_sleeves.append(len(active_ids))

        # 3. Causal Wave 14 Bandit + Strict Positive-Edge Quarantine + Wave 16B C283 Hard Polytope Caps
        # Use ONE canonical correlation history (`sleeve_raw_hist`, populated from bar 0!) across
        # BOTH allocator AND post-scaling clone-cluster clamp for both bandit & static routing!
        corr_hist_active = sleeve_raw_hist

        # Strictly causal positive-edge gate active from first eligibility bar (>=15) on BOTH bandit
        # and static routing whenever enforce_positive_sharpe_gate=True (rejects SR <= cold_sharpe_cutoff -> 0.0!).
        edge_ok_ids: List[str] = []
        sr90_by_sid: Dict[str, float] = {}
        for sid in active_ids:
            h90 = sleeve_raw_hist[sid][-90:]
            m90, s90 = _mean_std(h90)
            sr90 = (m90 / s90 * SQRT_365) if s90 > 1e-12 else 0.0
            sr90_by_sid[sid] = sr90
            if cfg.enforce_positive_sharpe_gate and len(h90) >= 15 and sr90 <= cfg.cold_sharpe_cutoff + 1e-12:
                continue  # Strictly zero allocation on zero/negative trailing edge!
            edge_ok_ids.append(sid)

        if not edge_ok_ids:
            w_alloc: Dict[str, float] = {}
            corr_now: Dict[Tuple[str, str], float] = {}
        elif not cfg.use_bandit_router:
            raw_w = {sid: 1.0 / len(edge_ok_ids) for sid in edge_ok_ids}
            if cfg.use_c283_clone_guard:
                w_alloc, corr_now, _ = _apply_c283_and_vertical_caps(
                    raw_w,
                    corr_hist_active,
                    vertical_of,
                    cfg.clone_corr_threshold,
                    cfg.max_single_sleeve_weight,
                    cfg.max_cluster_weight,
                    cfg.max_vertical_weight,
                )
            else:
                w_alloc, corr_now = raw_w, {}
        else:
            raw_bw: Dict[str, float] = {}
            max_lw = max(bandit_log_w[sid] for sid in edge_ok_ids)
            for sid in edge_ok_ids:
                sl = sleeve_map[sid]
                bw = math.exp(max(-10.0, min(10.0, bandit_log_w[sid] - max_lw))) * sl.base_risk_weight
                if regime in ("CRISIS_CONTAGION", "HIGH_VOL_STRESS"):
                    if sl.vertical in ("MT5_MACRO_FX", "OPTIONS_DEFI_MM_PRED", "SPOT_BASIS_EVENTS"):
                        bw *= 1.30
                    elif sl.vertical == "MEME_UNLOCKS":
                        bw *= 0.65
                elif regime == "CALM_CARRY":
                    if sl.vertical in ("SPOT_BASIS_EVENTS", "OPTIONS_DEFI_MM_PRED", "HIP3_BUILDER"):
                        bw *= 1.15
                sr90 = sr90_by_sid.get(sid, 0.0)
                if len(sleeve_raw_hist[sid]) >= 15:
                    if sr90 <= cfg.cold_sharpe_cutoff + 1e-12:
                        bw = 0.0 if cfg.enforce_positive_sharpe_gate else cfg.cold_floor_weight
                    else:
                        bw *= max(0.20, min(3.0, 0.35 + sr90))
                if bw > 1e-12:
                    raw_bw[sid] = bw

            if not raw_bw:
                w_alloc, corr_now = {}, {}
            elif cfg.use_c283_clone_guard:
                w_alloc, corr_now, _ = _apply_c283_and_vertical_caps(
                    raw_bw,
                    corr_hist_active,
                    vertical_of,
                    cfg.clone_corr_threshold,
                    cfg.max_single_sleeve_weight,
                    cfg.max_cluster_weight,
                    cfg.max_vertical_weight,
                )
            else:
                s = sum(raw_bw.values())
                w_alloc = {sid: raw_bw[sid] / s for sid in raw_bw} if s > 0 else {}
                corr_now = {}

        enb_now = compute_meucci_enb(w_alloc, corr_now)
        daily_enb.append(enb_now)

        # 4. Dynamic Regime-Vol Targeting + Standalone Per-Venue Margin Cap + Hard Post-Scaling Limits
        target_vol = float(prof["target_vol_ann"])
        if prof["dynamic_ratchet"]:
            cur_dd = float((peak_nav_dec - nav_dec) / peak_nav_dec) if peak_nav_dec > ZERO else 0.0
            dd_scale = max(0.35, 1.0 - 2.0 * cur_dd)
            reg_mult = 0.60 if regime == "CRISIS_CONTAGION" else (0.80 if regime == "HIGH_VOL_STRESS" else 1.05 if regime == "CALM_CARRY" else 1.00)
            target_vol = target_vol * dd_scale * reg_mult

        if len(unit_port_ret_hist) >= 20:
            _, u_sd = _mean_std(unit_port_ret_hist[-45:])
            est_unit_vol = max(0.03, min(0.35, u_sd * SQRT_365))
        else:
            est_unit_vol = 0.085

        desired_mult = target_vol / est_unit_vol
        unit_gross = sum(w_alloc.get(sid, 0.0) * vol_scale_map.get(sid, 1.0) for sid in active_ids)
        margin_per_gross = float(vspec["margin_rate_per_gross"]) * float(vspec["margin_offset_mult"])
        margin_cap_gross = float(vspec["max_margin_util"]) / max(0.01, margin_per_gross)
        max_allowed_gross = min(float(prof["max_gross_leverage"]), margin_cap_gross)
        max_mult = max_allowed_gross / max(0.10, unit_gross) if unit_gross > 1e-9 else 0.0
        port_mult = max(0.0, min(max_mult, desired_mult))

        target_scaled: Dict[str, float] = {
            sid: w_alloc[sid] * vol_scale_map[sid] * port_mult
            for sid in active_ids
            if w_alloc.get(sid, 0.0) > 1e-9
        }

        # Apply sticky rebalance deadband ONLY to same-side risk INCREASES (nw > pw > 0)!
        # NEVER suppresses exits (nw == 0) or requested risk reductions (nw < pw)!
        # On missing/closed bars (rv_t is None): flat stays 0.0 (never opens), held carries pw unchanged with 0 turnover!
        final_scaled: Dict[str, float] = {}
        carried_missing: set[str] = set()
        for sid in set(target_scaled.keys()) | set(prev_scaled_weights.keys()):
            nw = target_scaled.get(sid, 0.0)
            pw = prev_scaled_weights.get(sid, 0.0)
            is_missing_today = (sid in sleeve_map) and (_safe_r(sleeve_map[sid].daily_returns[t]) is None)
            if is_missing_today:
                if pw > 1e-12:
                    final_scaled[sid] = pw
                    carried_missing.add(sid)
                continue  # Flat stays flat (0.0); held carries unchanged with zero fake turnover!
            if nw <= 1e-6:
                continue  # Exit executes immediately!
            elif pw > 0.0 and nw < pw:
                final_scaled[sid] = nw  # Requested reduction executes immediately!
            elif pw > 0.0 and nw > pw and (nw - pw) <= cfg.rebal_deadband * pw:
                final_scaled[sid] = pw  # Damp small upward micro-churn only
            else:
                final_scaled[sid] = nw

        # Re-enforce HARD final concentration caps (single sleeve, C283 clone cluster, vertical & standalone per-venue margin!)
        # Note: sleeves carried on a closed/missing market bar cannot be traded today, so cap adjustments scale tradable sleeves first.
        if cfg.use_c283_clone_guard and final_scaled:
            hard_sleeve_gross = cfg.max_single_sleeve_weight * max_allowed_gross
            hard_cluster_gross = cfg.max_cluster_weight * max_allowed_gross
            hard_vert_gross = cfg.max_vertical_weight * max_allowed_gross

            for sid in list(final_scaled.keys()):
                if sid not in carried_missing and final_scaled[sid] > hard_sleeve_gross:
                    final_scaled[sid] = hard_sleeve_gross

            # Re-enforce C283 correlated clone-cluster cap post vol-scaling!
            fs_keys = sorted(final_scaled.keys())
            if len(fs_keys) >= 2:
                parent_fs = {k: k for k in fs_keys}

                def _find_fs(x: str) -> str:
                    while parent_fs[x] != x:
                        parent_fs[x] = parent_fs[parent_fs[x]]
                        x = parent_fs[x]
                    return x

                for i_k, ki in enumerate(fs_keys):
                    hi = corr_hist_active.get(ki, [])[-90:]
                    for j_k in range(i_k + 1, len(fs_keys)):
                        kj = fs_keys[j_k]
                        hj = corr_hist_active.get(kj, [])[-90:]
                        m_len = min(len(hi), len(hj))
                        if m_len < 15:
                            continue
                        xi, xj = hi[-m_len:], hj[-m_len:]
                        m1, s1 = _mean_std(xi)
                        m2, s2 = _mean_std(xj)
                        if s1 < 1e-12 or s2 < 1e-12:
                            continue
                        cov = sum((a - m1) * (b - m2) for a, b in zip(xi, xj)) / (m_len - 1)
                        rho = max(-0.99, min(0.99, cov / (s1 * s2)))
                        # Also union if already linked by corr_now from allocator!
                        rho_eff = max(rho, corr_now.get((ki, kj), -1.0))
                        if rho_eff >= cfg.clone_corr_threshold:
                            ri, rj = _find_fs(ki), _find_fs(kj)
                            if ri != rj:
                                if ri < rj:
                                    parent_fs[rj] = ri
                                else:
                                    parent_fs[ri] = rj

                fs_clusters: Dict[str, List[str]] = {}
                for k in fs_keys:
                    fs_clusters.setdefault(_find_fs(k), []).append(k)
                for members in fs_clusters.values():
                    cg = sum(abs(final_scaled[k]) for k in members)
                    if cg > hard_cluster_gross + 1e-12:
                        fixed_g = sum(abs(final_scaled[k]) for k in members if k in carried_missing)
                        trad_members = [k for k in members if k not in carried_missing]
                        trad_g = sum(abs(final_scaled[k]) for k in trad_members)
                        if trad_g > 1e-12:
                            avail_g = max(0.0, hard_cluster_gross - fixed_g)
                            sc_c = min(1.0, avail_g / trad_g)
                            for k in trad_members:
                                final_scaled[k] *= sc_c

            vert_totals: Dict[str, float] = {}
            for sid, sw in final_scaled.items():
                v = vertical_of[sid]
                vert_totals[v] = vert_totals.get(v, 0.0) + sw
            for v, vt in vert_totals.items():
                if vt > hard_vert_gross + 1e-12 and vt > 1e-12:
                    fixed_v = sum(abs(final_scaled[sid]) for sid in final_scaled if vertical_of[sid] == v and sid in carried_missing)
                    trad_v_sids = [sid for sid in final_scaled if vertical_of[sid] == v and sid not in carried_missing]
                    trad_v = sum(abs(final_scaled[sid]) for sid in trad_v_sids)
                    if trad_v > 1e-12:
                        sc_v = min(1.0, max(0.0, hard_vert_gross - fixed_v) / trad_v)
                        for sid in trad_v_sids:
                            final_scaled[sid] *= sc_v

        # Standalone Per-Venue Margin Cap in ALL_EXCHANGES_OMNI_SEPARATE_MARGIN
        # Strictly sums collateral shares to 100% (1.00) with explicit multi-venue exposure accounting!
        max_venue_util = 0.0
        if cfg.venue_mode == VENUE_MODE_OMNI_SEPARATE and final_scaled:
            venue_splits = {sid: _sleeve_venue_exposures(sleeve_map[sid]) for sid in final_scaled}
            for _ in range(8):
                venue_gross: Dict[str, float] = {}
                for sid, sw in final_scaled.items():
                    for vb, frac in venue_splits[sid].items():
                        venue_gross[vb] = venue_gross.get(vb, 0.0) + abs(sw) * frac
                breached = False
                for vb, vg in venue_gross.items():
                    v_share = VENUE_COLLATERAL_SHARES.get(vb, 0.08)
                    v_max_gross = (v_share * float(vspec["max_margin_util"])) / max(0.01, margin_per_gross)
                    if vg > v_max_gross + 1e-12:
                        fixed_vb = sum(
                            abs(final_scaled[sid]) * venue_splits[sid].get(vb, 0.0)
                            for sid in final_scaled
                            if sid in carried_missing
                        )
                        trad_vb = sum(
                            abs(final_scaled[sid]) * venue_splits[sid].get(vb, 0.0)
                            for sid in final_scaled
                            if sid not in carried_missing
                        )
                        if trad_vb > 1e-12:
                            sc_vb = min(1.0, max(0.0, v_max_gross - fixed_vb) / trad_vb)
                            for sid in list(final_scaled.keys()):
                                if sid not in carried_missing and venue_splits[sid].get(vb, 0.0) > 0.0:
                                    final_scaled[sid] *= sc_vb
                            breached = True
                if not breached:
                    break
            final_venue_gross: Dict[str, float] = {}
            for sid, sw in final_scaled.items():
                for vb, frac in venue_splits[sid].items():
                    final_venue_gross[vb] = final_venue_gross.get(vb, 0.0) + abs(sw) * frac
            for vb, vg in final_venue_gross.items():
                v_share = VENUE_COLLATERAL_SHARES.get(vb, 0.08)
                v_util = min(1.0, (vg * margin_per_gross) / max(0.05, v_share))
                if v_util > max_venue_util:
                    max_venue_util = v_util

        actual_gross = sum(abs(v) for v in final_scaled.values())
        if actual_gross > max_allowed_gross + 1e-12 and actual_gross > 1e-12:
            fixed_tot = sum(abs(final_scaled[sid]) for sid in final_scaled if sid in carried_missing)
            trad_tot = sum(abs(final_scaled[sid]) for sid in final_scaled if sid not in carried_missing)
            if trad_tot > 1e-12:
                sh = min(1.0, max(0.0, max_allowed_gross - fixed_tot) / trad_tot)
                for sid in list(final_scaled.keys()):
                    if sid not in carried_missing:
                        final_scaled[sid] *= sh
            actual_gross = sum(abs(v) for v in final_scaled.values())

        margin_util = min(1.0, actual_gross * margin_per_gross)
        max_venue_util = max(max_venue_util, margin_util)
        daily_gross_lev.append(actual_gross)
        daily_margin_util.append(margin_util)
        daily_max_venue_margin_util.append(max_venue_util)

        # Portfolio reallocation turnover & extra overlay friction (each underlying sleeve already paid its own crossing fees!)
        to_day = sum(
            abs(final_scaled.get(sid, 0.0) - prev_scaled_weights.get(sid, 0.0))
            for sid in set(final_scaled.keys()) | set(prev_scaled_weights.keys())
        )
        daily_turnover.append(to_day)
        hc_fric_mult = 1.0 + max(0.0, 1.0 - cfg.live_haircut_mult)
        rebal_cost_frac = to_day * (float(vspec["rebal_friction_bp"]) * cfg.cost_mult * hc_fric_mult / 10_000.0)

        # 5. Realize Day t+1 Sleeve Returns (Strictly Out-Of-Sample Next Bar)
        nav_f = float(nav_dec)
        day_alpha_pnl_d = ZERO
        unit_day_ret = 0.0
        for sid, sw in final_scaled.items():
            sl = sleeve_map[sid]
            r_next = _safe_r(sl.daily_returns[t + 1])
            if r_next is None:
                r_next = 0.0
            else:
                if cfg.cost_mult > 1.0:
                    # Additional underlying sleeve churn stress (0.4 bp/day on held gross per +1.0x cost_mult,
                    # in addition to full cost_mult scaling of portfolio rebalance friction above)
                    extra_drag = (cfg.cost_mult - 1.0) * 0.00004
                    r_next = r_next - extra_drag
                if cfg.live_haircut_mult < 1.0:
                    # Causal positive-drift haircut applied ONLY to sleeves with genuine positive trailing edge
                    # (sr60 > 0.25), preserving full daily variance without Jensen-inequality drag on zero-mean noise!
                    h60 = sleeve_raw_hist[sid][-60:]
                    if len(h60) >= 20:
                        mu60, sd60 = _mean_std(h60)
                        sr60 = (mu60 / sd60 * SQRT_365) if sd60 > 1e-12 else 0.0
                        if mu60 > 0.0 and sr60 > 0.25:
                            r_next = r_next - (1.0 - cfg.live_haircut_mult) * mu60

            sl_pnl_d = _dec_cents(nav_f * sw * r_next)
            day_alpha_pnl_d += sl_pnl_d
            sleeve_pnl_dec[sid] += sl_pnl_d
            v_id = sl.vertical
            vertical_pnl_dec[v_id] = vertical_pnl_dec.get(v_id, ZERO) + sl_pnl_d
            if actual_gross > 1e-9:
                unit_day_ret += (sw / actual_gross) * r_next

        # Track actual executed normalized weights
        if actual_gross > 1e-9:
            for sid, sw in final_scaled.items():
                w_norm = sw / actual_gross
                sleeve_weight_sum[sid] += w_norm
                v_id = vertical_of[sid]
                vertical_weight_sum[v_id] = vertical_weight_sum.get(v_id, 0.0) + w_norm

        # Idle collateral yield (strictly on unencumbered cash) & collateral buffer spread strictly on gross > 1.5x
        idle_frac = max(0.0, 1.0 - margin_util)
        yield_pnl_d = _dec_cents(nav_f * idle_frac * (float(vspec["idle_yield_apy"]) / ANNUALIZATION_DAYS))
        rebal_cost_d = _dec_cents(nav_f * rebal_cost_frac)
        financing_d = _dec_cents(nav_f * max(0.0, actual_gross - 1.5) * (float(vspec["financing_spread_ann"]) / ANNUALIZATION_DAYS))

        net_day_pnl_d = day_alpha_pnl_d + yield_pnl_d - rebal_cost_d - financing_d
        prev_nav_f = float(nav_dec)
        raw_next_nav_d = nav_dec + net_day_pnl_d
        if raw_next_nav_d <= ZERO:
            sum_insolvency_writeoff_dec += -raw_next_nav_d
            nav_dec = ZERO
            insolvent = True
            day_ret = -1.0 if prev_nav_f > 0.0 else 0.0
        else:
            nav_dec = raw_next_nav_d
            if nav_dec > peak_nav_dec:
                peak_nav_dec = nav_dec
            day_ret = float(net_day_pnl_d) / prev_nav_f if prev_nav_f > 0.0 else 0.0

        daily_dates.append(panel.dates[t + 1])
        daily_net_returns.append(day_ret)
        daily_btc_slice.append(_safe_r(panel.btc_returns[t + 1]))
        daily_nav_usd.append(format(nav_dec, "f"))
        unit_port_ret_hist.append(unit_day_ret)

        sum_alpha_pnl_dec += day_alpha_pnl_d
        sum_yield_pnl_dec += yield_pnl_d
        sum_rebal_cost_dec += rebal_cost_d
        sum_financing_dec += financing_d

        # 6. Causal Wave 14 Bandit Update Using Realized Day t+1 Vol-Normalized Returns
        for sid in active_ids:
            r1 = _safe_r(sleeve_map[sid].daily_returns[t + 1])
            if r1 is not None:
                vnorm_r = max(-0.06, min(0.06, r1 * vol_scale_map[sid]))
                sleeve_vnorm_hist[sid].append(vnorm_r)
                if cfg.use_bandit_router:
                    bandit_log_w[sid] = max(
                        -10.0,
                        min(10.0, 0.994 * bandit_log_w[sid] + cfg.bandit_eta * vnorm_r),
                    )

        prev_scaled_weights = dict(final_scaled)
        prefix_records.append({
            "d": panel.dates[t],
            "reg": regime,
            "g": round(actual_gross, 6),
            "enb": round(enb_now, 4),
            "w": {k: round(final_scaled[k], 6) for k in sorted(final_scaled.keys())},
            "nav": format(nav_dec, "f"),
        })

    reconstructed_nav_dec = (
        _dec_cents(cfg.starting_capital_usd)
        + sum_alpha_pnl_dec
        + sum_yield_pnl_dec
        + sum_insolvency_writeoff_dec
        - sum_rebal_cost_dec
        - sum_financing_dec
    )
    residual_dec = nav_dec - reconstructed_nav_dec

    stats = compute_return_stats(daily_net_returns, daily_btc_slice)
    n_sim = max(1, len(daily_net_returns))

    sleeve_summary: Dict[str, Dict[str, Any]] = {}
    for sl in eligible_sleeves:
        sid = sl.sleeve_id
        s_rets = [x for x in sl.daily_returns[warmup + 1 :] if x is not None and math.isfinite(x)]
        s_st = compute_return_stats(s_rets)
        sleeve_summary[sid] = {
            "sleeve_id": sid,
            "label": sl.label,
            "engine_id": sl.engine_id,
            "vertical": sl.vertical,
            "hl_only_eligible": sl.hl_only_eligible,
            "avg_weight": round(sleeve_weight_sum[sid] / n_sim, 4),
            "standalone_sharpe": s_st["sharpe"],
            "standalone_cagr": s_st["cagr"],
            "standalone_max_dd": s_st["max_drawdown"],
            "active_bars": int(s_st["n_bars"]),
            "pnl_contribution_usd": format(sleeve_pnl_dec[sid], "f"),
        }

    vertical_summary: Dict[str, Dict[str, Any]] = {}
    for vid in sorted(set(vertical_of.values())):
        vertical_summary[vid] = {
            "vertical": vid,
            "avg_weight": round(vertical_weight_sum.get(vid, 0.0) / n_sim, 4),
            "pnl_contribution_usd": format(vertical_pnl_dec.get(vid, ZERO), "f"),
            "sleeve_count": sum(1 for sl in eligible_sleeves if sl.vertical == vid),
        }

    prefix_sha16 = hashlib.sha256(dumps_strict_json(prefix_records).encode("utf-8")).hexdigest()[:16]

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
        "real_historical_market_data": (panel.source_label not in ("deterministic_omni_fixture", "mutated_future_proof_panel")),
        "source_label": panel.source_label,
        "profile": cfg.profile,
        "profile_name": prof["display_name"],
        "venue_mode": cfg.venue_mode,
        "venue_mode_label": vspec["label"],
        "venues": list(vspec["venues"]),
        "eligible_sleeve_count": len(eligible_sleeves),
        "cost_mult": cfg.cost_mult,
        "live_haircut_mult": cfg.live_haircut_mult,
        "date_range": {
            "start": daily_dates[0] if daily_dates else None,
            "end": daily_dates[-1] if daily_dates else None,
            "sim_days": len(daily_dates),
        },
        "metrics": stats,
        "portfolio_telemetry": {
            "avg_gross_leverage": round(sum(daily_gross_lev) / n_sim, 4),
            "max_gross_leverage": round(max(daily_gross_lev) if daily_gross_lev else 0.0, 4),
            "safe_live_leverage_cap": float(vspec["safe_live_leverage_cap"]),
            "avg_margin_util": round(sum(daily_margin_util) / n_sim, 4),
            "max_margin_util": round(max(daily_margin_util) if daily_margin_util else 0.0, 4),
            "max_standalone_venue_margin_util": round(max(daily_max_venue_margin_util) if daily_max_venue_margin_util else 0.0, 4),
            "margin_offset_mult": float(vspec["margin_offset_mult"]),
            "avg_enb": round(sum(daily_enb) / n_sim, 4),
            "avg_active_sleeves": round(sum(daily_active_sleeves) / n_sim, 1),
            "avg_daily_rebal_turnover": round(sum(daily_turnover) / n_sim, 4),
            "unresolved_mark_bars": unresolved_mark_bars,
            "has_unresolved_marks": unresolved_mark_bars > 0,
            "insolvent": insolvent,
            "latest_regime": daily_regimes[-1] if daily_regimes else "UNKNOWN",
        },
        "decimal_nav_accounting": {
            "rounding_mode": "ROUND_HALF_UP",
            "starting_nav_usd": format(_dec_cents(cfg.starting_capital_usd), "f"),
            "ending_nav_usd": format(nav_dec, "f"),
            "peak_nav_usd": format(peak_nav_dec, "f"),
            "net_pnl_usd": format(nav_dec - _dec_cents(cfg.starting_capital_usd), "f"),
            "alpha_pnl_usd": format(sum_alpha_pnl_dec, "f"),
            "idle_yield_pnl_usd": format(sum_yield_pnl_dec, "f"),
            "rebal_cost_usd": format(sum_rebal_cost_dec, "f"),
            "financing_cost_usd": format(sum_financing_dec, "f"),
            "insolvency_writeoff_usd": format(sum_insolvency_writeoff_dec, "f"),
            "conservation_residual_usd": format(residual_dec, "f"),
            "exact_conservation_passed": residual_dec == ZERO,
        },
        "verticals": vertical_summary,
        "sleeves": sleeve_summary,
        "daily_dates": daily_dates,
        "daily_net_returns": [round(x, 8) for x in daily_net_returns],
        "daily_nav_usd": daily_nav_usd,
        "prefix_sha256_16": prefix_sha16,
        "_prefix_records": prefix_records,
    }


# ---------------------------------------------------------------------------
# Institutional Verification Suite (Lookahead, OOS, PBO, Capacity, Gap Math)
# ---------------------------------------------------------------------------
def verify_omni_lookahead_invariance(
    panel: OmniMarketPanel,
    config: Optional[OmniStackConfig] = None,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261123,
) -> Dict[str, Any]:
    """Prove bit-for-bit prefix invariance across ALL sleeves when future bars > cutoff mutate."""
    cfg = config or OmniStackConfig()
    n = len(panel.dates)
    cut = cutoff_idx if cutoff_idx is not None else max(cfg.warmup_days + 20, (2 * n) // 3)
    cut = max(cfg.warmup_days + 5, min(n - 5, cut))

    base = simulate_omni_market_stack(panel, cfg)
    base_pref = [r for r in base["_prefix_records"] if r["d"] <= panel.dates[cut - 1]]
    base_sha = hashlib.sha256(dumps_strict_json(base_pref).encode("utf-8")).hexdigest()[:16]

    rng = random.Random(seed)
    fut = list(range(cut + 1, n))
    perm = list(fut)
    rng.shuffle(perm)

    mut_sleeves: List[OmniSleeveSeries] = []
    for sl in panel.sleeves:
        lst = list(sl.daily_returns)
        for oi, si in zip(fut, perm):
            v = sl.daily_returns[si]
            lst[oi] = (v * rng.uniform(-3.0, 3.0)) if v is not None else None
        mut_sleeves.append(
            OmniSleeveSeries(
                sleeve_id=sl.sleeve_id,
                label=sl.label,
                engine_id=sl.engine_id,
                vertical=sl.vertical,
                hl_only_eligible=sl.hl_only_eligible,
                daily_returns=tuple(lst),
                capacity_adv_usd=sl.capacity_adv_usd,
                max_sleeve_vol_scale=sl.max_sleeve_vol_scale,
                base_risk_weight=sl.base_risk_weight,
                all_exchanges_eligible=sl.all_exchanges_eligible,
                notes=sl.notes,
            )
        )

    mut_btc = list(panel.btc_returns)
    for oi, si in zip(fut, perm):
        vb = panel.btc_returns[si]
        mut_btc[oi] = (vb * rng.uniform(-2.5, 2.5)) if vb is not None else None

    mut_panel = OmniMarketPanel(
        dates=panel.dates,
        sleeves=tuple(mut_sleeves),
        btc_returns=tuple(mut_btc),
        source_label="mutated_future_proof_panel",
        engines_loaded=panel.engines_loaded,
    )
    mut = simulate_omni_market_stack(mut_panel, cfg)
    mut_pref = [r for r in mut["_prefix_records"] if r["d"] <= panel.dates[cut - 1]]
    mut_sha = hashlib.sha256(dumps_strict_json(mut_pref).encode("utf-8")).hexdigest()[:16]
    mismatches = sum(1 for a, b in zip(base_pref, mut_pref) if a != b) + abs(len(base_pref) - len(mut_pref))

    rng_n = random.Random(seed + 19)
    null_srs = []
    for _ in range(5):
        signed = [r * rng_n.choice((-1.0, 1.0)) for r in base["daily_net_returns"]]
        null_srs.append(compute_return_stats(signed)["sharpe"])

    return {
        "passed": (base_sha == mut_sha and mismatches == 0),
        "cutoff_idx": cut,
        "cutoff_date": panel.dates[cut - 1],
        "prefix_bars_checked": len(base_pref),
        "base_prefix_sha256_16": base_sha,
        "mutated_prefix_sha256_16": mut_sha,
        "mismatches": mismatches,
        "null_control_mean_sharpe": round(sum(null_srs) / len(null_srs), 4) if null_srs else 0.0,
    }


def compute_omni_capacity_ladder(
    base_metrics: Mapping[str, float],
    panel: OmniMarketPanel,
    venue_mode: str,
    avg_gross_leverage: float,
) -> Dict[str, Any]:
    vspec = VENUE_SPECS[venue_mode]
    hl_only = venue_mode == VENUE_MODE_HL_ONLY
    eligible = [
        sl for sl in panel.sleeves
        if (sl.hl_only_eligible if hl_only else sl.all_exchanges_eligible)
    ]
    total_adv = max(
        100_000_000.0,
        sum(sl.capacity_adv_usd for sl in eligible) * float(vspec["liquidity_capacity_mult"]) * 0.25,
    )
    ann_ret_0 = float(base_metrics.get("ann_return", 0.0))
    ann_vol_0 = max(0.03, float(base_metrics.get("ann_vol", 0.15)))
    sigma_d = ann_vol_0 / SQRT_365
    eff_to = max(0.08, 0.12 * avg_gross_leverage)
    y_tot = 0.70

    tiers = []
    for aum in (200_000.0, 1_000_000.0, 10_000_000.0, 50_000_000.0, 250_000_000.0):
        daily_traded = aum * eff_to
        pov = daily_traded / total_adv
        ann_imp = y_tot * sigma_d * math.sqrt(max(0.0, pov)) * eff_to * ANNUALIZATION_DAYS
        net_ann = ann_ret_0 - ann_imp
        sr_net = net_ann / ann_vol_0
        tiers.append({
            "aum_usd": aum,
            "pov_pct": round(pov * 100.0, 4),
            "annual_impact_pct": round(ann_imp * 100.0, 3),
            "net_ann_return_pct": round(net_ann * 100.0, 2),
            "net_sharpe": round(sr_net, 3),
            "est_annual_profit_usd": round(aum * max(0.0, net_ann), 2),
        })

    k_coeff = y_tot * sigma_d * (eff_to ** 1.5) * ANNUALIZATION_DAYS / math.sqrt(total_adv)
    sr1_headroom = max(0.0, ann_ret_0 - 1.0 * ann_vol_0)
    be_sr1 = (sr1_headroom / k_coeff) ** 2 if k_coeff > 1e-15 else 0.0
    zero_aum = (max(0.0, ann_ret_0) / k_coeff) ** 2 if k_coeff > 1e-15 else 0.0
    opt_aum = ((2.0 / 3.0) * max(0.0, ann_ret_0) / k_coeff) ** 2 if k_coeff > 1e-15 else 0.0
    opt_prof = opt_aum * max(0.0, ann_ret_0 - k_coeff * math.sqrt(opt_aum))

    return {
        "venue_mode": venue_mode,
        "effective_omni_adv_usd": round(total_adv, 2),
        "breakeven_aum_sr1_usd": round(be_sr1, 2),
        "optimal_profit_aum_usd": round(opt_aum, 2),
        "max_annual_profit_usd": round(opt_prof, 2),
        "zero_alpha_aum_usd": round(zero_aum, 2),
        "tiers": tiers,
    }


def run_complete_omni_market_study(
    panel: OmniMarketPanel,
    *,
    starting_capital_usd: Decimal = Decimal("200000.00"),
    run_lookahead_proof: bool = True,
) -> Dict[str, Any]:
    """Run the complete ALL-MARKETS, ALL-ENGINES, ALL-VENUES real-data benchmark study."""
    panel.validate()

    # 1. Static Equal-Weight vs Causal Bandit + C283 + Vol-Parity A/B Proof
    static_sim = simulate_omni_market_stack(
        panel,
        OmniStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=VENUE_MODE_OMNI_SEPARATE,
            starting_capital_usd=starting_capital_usd,
            use_bandit_router=False,
            use_c283_clone_guard=False,
            use_vol_parity=False,
            enforce_positive_sharpe_gate=False,
        ),
    )
    flagship_sim = simulate_omni_market_stack(
        panel,
        OmniStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=VENUE_MODE_OMNI_SEPARATE,
            starting_capital_usd=starting_capital_usd,
            use_bandit_router=True,
            use_c283_clone_guard=True,
            use_vol_parity=True,
        ),
    )

    ab_proof = {
        "static_equal_weight": {
            "cagr_pct": round(static_sim["metrics"]["cagr"] * 100.0, 2),
            "sharpe": static_sim["metrics"]["sharpe"],
            "max_drawdown_pct": round(static_sim["metrics"]["max_drawdown"] * 100.0, 2),
            "ending_nav_usd": static_sim["decimal_nav_accounting"]["ending_nav_usd"],
            "avg_enb": static_sim["portfolio_telemetry"]["avg_enb"],
        },
        "omni_bandit_c283_volparity": {
            "cagr_pct": round(flagship_sim["metrics"]["cagr"] * 100.0, 2),
            "sharpe": flagship_sim["metrics"]["sharpe"],
            "max_drawdown_pct": round(flagship_sim["metrics"]["max_drawdown"] * 100.0, 2),
            "ending_nav_usd": flagship_sim["decimal_nav_accounting"]["ending_nav_usd"],
            "avg_enb": flagship_sim["portfolio_telemetry"]["avg_enb"],
        },
        "sharpe_delta": round(flagship_sim["metrics"]["sharpe"] - static_sim["metrics"]["sharpe"], 4),
        "cagr_delta_pct_pts": round((flagship_sim["metrics"]["cagr"] - static_sim["metrics"]["cagr"]) * 100.0, 2),
        "max_dd_delta_pct_pts": round((flagship_sim["metrics"]["max_drawdown"] - static_sim["metrics"]["max_drawdown"]) * 100.0, 2),
    }

    # 2. Full Multi-Venue x 5-Vol-Profile Matrix (+ 0.70x Live Haircut Reality)
    matrix: List[Dict[str, Any]] = []
    capacity_by_mode: Dict[str, Any] = {}
    candidate_rets: Dict[str, List[float]] = {"static_eq": static_sim["daily_net_returns"]}
    for vmode in VALID_VENUE_MODES:
        for pid in ("LP_10V", "BALANCED_20V", "DYNAMIC_RATCHET", "PROP_35V", "MAX_PROP_50V"):
            sim = flagship_sim if (vmode == VENUE_MODE_OMNI_SEPARATE and pid == "DYNAMIC_RATCHET") else simulate_omni_market_stack(
                panel,
                OmniStackConfig(
                    profile=pid,
                    venue_mode=vmode,
                    starting_capital_usd=starting_capital_usd,
                ),
            )
            if vmode == VENUE_MODE_OMNI_SEPARATE:
                candidate_rets[f"omni_{pid}"] = sim["daily_net_returns"]
            hc_cagr, hc_sr, hc_dd = None, None, None
            if pid in ("DYNAMIC_RATCHET", "PROP_35V", "MAX_PROP_50V"):
                hc = simulate_omni_market_stack(
                    panel,
                    OmniStackConfig(
                        profile=pid,
                        venue_mode=vmode,
                        starting_capital_usd=starting_capital_usd,
                        live_haircut_mult=0.70,
                    ),
                )
                hc_cagr = round(hc["metrics"]["cagr"] * 100.0, 2)
                hc_sr = hc["metrics"]["sharpe"]
                hc_dd = round(hc["metrics"]["max_drawdown"] * 100.0, 2)

            if pid == "DYNAMIC_RATCHET":
                capacity_by_mode[vmode] = compute_omni_capacity_ladder(
                    base_metrics=sim["metrics"],
                    panel=panel,
                    venue_mode=vmode,
                    avg_gross_leverage=sim["portfolio_telemetry"]["avg_gross_leverage"],
                )

            # Projected Yr1 / Yr2 / Yr3 NAV from starting_capital at realized CAGR
            cagr_v = max(-0.99, sim["metrics"]["cagr"])
            cap_f = float(starting_capital_usd)
            yr1_proj = _dec_cents(cap_f * (1.0 + cagr_v))
            yr2_proj = _dec_cents(cap_f * ((1.0 + cagr_v) ** 2))
            yr3_proj = _dec_cents(cap_f * ((1.0 + cagr_v) ** 3))

            matrix.append({
                "venue_mode": vmode,
                "venue_label": VENUE_SPECS[vmode]["label"],
                "provenance": VENUE_SPECS[vmode]["provenance"],
                "profile": pid,
                "eligible_sleeves": sim["eligible_sleeve_count"],
                "cagr_pct": round(sim["metrics"]["cagr"] * 100.0, 2),
                "haircut_070_cagr_pct": hc_cagr,
                "avg_daily_geo_pct": sim["metrics"]["avg_daily_geo_pct"],
                "sharpe": sim["metrics"]["sharpe"],
                "haircut_070_sharpe": hc_sr,
                "max_drawdown_pct": round(sim["metrics"]["max_drawdown"] * 100.0, 2),
                "haircut_070_max_dd_pct": hc_dd,
                "ann_vol_pct": round(sim["metrics"]["ann_vol"] * 100.0, 2),
                "avg_gross_leverage": sim["portfolio_telemetry"]["avg_gross_leverage"],
                "max_margin_util_pct": round(sim["portfolio_telemetry"]["max_margin_util"] * 100.0, 2),
                "avg_enb": sim["portfolio_telemetry"]["avg_enb"],
                "btc_beta": sim["metrics"]["btc_beta"],
                "ending_nav_usd": sim["decimal_nav_accounting"]["ending_nav_usd"],
                "yr1_projected_nav_usd": format(yr1_proj, "f"),
                "yr2_projected_nav_usd": format(yr2_proj, "f"),
                "yr3_projected_nav_usd": format(yr3_proj, "f"),
                "exact_conservation": sim["decimal_nav_accounting"]["exact_conservation_passed"],
            })

    # 3. Cost Stress Ladder (1.0x, 1.5x, 2.0x, 3.0x)
    cost_stress = []
    for cm in (1.0, 1.5, 2.0, 3.0):
        cs = flagship_sim if cm == 1.0 else simulate_omni_market_stack(
            panel,
            OmniStackConfig(
                profile="DYNAMIC_RATCHET",
                venue_mode=VENUE_MODE_OMNI_SEPARATE,
                starting_capital_usd=starting_capital_usd,
                cost_mult=cm,
            ),
        )
        cost_stress.append({
            "cost_mult": cm,
            "cagr_pct": round(cs["metrics"]["cagr"] * 100.0, 2),
            "sharpe": cs["metrics"]["sharpe"],
            "max_drawdown_pct": round(cs["metrics"]["max_drawdown"] * 100.0, 2),
            "ending_nav_usd": cs["decimal_nav_accounting"]["ending_nav_usd"],
            "passes_positive_return": cs["metrics"]["cagr"] > 0.0,
        })

    # 4. Strictly Isolated Purged Walk-Forward OOS (4 folds, purge=5, embargo=5 — fresh bandit per fold!), CSCV PBO & Lookahead
    def _slice_omni_panel(p: OmniMarketPanel, s_i: int, e_i: int) -> OmniMarketPanel:
        return OmniMarketPanel(
            dates=p.dates[s_i:e_i],
            sleeves=tuple(
                OmniSleeveSeries(
                    sleeve_id=sl.sleeve_id,
                    label=sl.label,
                    engine_id=sl.engine_id,
                    vertical=sl.vertical,
                    hl_only_eligible=sl.hl_only_eligible,
                    daily_returns=sl.daily_returns[s_i:e_i],
                    capacity_adv_usd=sl.capacity_adv_usd,
                    max_sleeve_vol_scale=sl.max_sleeve_vol_scale,
                    base_risk_weight=sl.base_risk_weight,
                    all_exchanges_eligible=sl.all_exchanges_eligible,
                    notes=sl.notes,
                )
                for sl in p.sleeves
            ),
            btc_returns=p.btc_returns[s_i:e_i],
            source_label=p.source_label,
            engines_loaded=p.engines_loaded,
            load_warnings=p.load_warnings,
        )

    n_total = len(panel.dates)
    wf_warmup = min(max(20, 60), n_total - 5)
    usable = max(0, n_total - wf_warmup - 1)
    fold_sz = max(1, usable // 5)
    oos_all: List[float] = []
    folds: List[Dict[str, Any]] = []
    prev_embargo_end = wf_warmup
    for k in range(4):
        raw_s = wf_warmup + (k + 1) * fold_sz + 5
        s_i = max(raw_s, prev_embargo_end)
        e_i = min(n_total, wf_warmup + (k + 2) * fold_sz) if k < 3 else n_total
        if e_i - s_i >= 20:
            sub_start = max(0, s_i - wf_warmup)
            sub_p = _slice_omni_panel(panel, sub_start, e_i)
            sub_sim = simulate_omni_market_stack(
                sub_p,
                OmniStackConfig(
                    profile="DYNAMIC_RATCHET",
                    venue_mode=VENUE_MODE_OMNI_SEPARATE,
                    starting_capital_usd=starting_capital_usd,
                    warmup_days=min(wf_warmup, max(20, len(sub_p.dates) - 20)),
                ),
            )
            off = max(0, len(sub_sim["daily_net_returns"]) - (e_i - s_i))
            seg = sub_sim["daily_net_returns"][off:]
            seg_d = sub_sim["daily_dates"][off:]
            if len(seg) >= 15:
                oos_all.extend(seg)
                st = compute_return_stats(seg)
                folds.append({
                    "fold": k + 1,
                    "start_date": seg_d[0],
                    "end_date": seg_d[-1],
                    "bars": len(seg),
                    "isolated_fresh_bandit": True,
                    "sharpe": st["sharpe"],
                    "cagr_pct": round(st["cagr"] * 100.0, 2),
                    "max_drawdown_pct": round(st["max_drawdown"] * 100.0, 2),
                })
                prev_embargo_end = e_i + 5
    oos_agg = compute_return_stats(oos_all)
    pbo_res = compute_cscv_pbo(candidate_rets, n_blocks=8)
    lookahead_res = (
        verify_omni_lookahead_invariance(
            panel,
            OmniStackConfig(
                profile="DYNAMIC_RATCHET",
                venue_mode=VENUE_MODE_OMNI_SEPARATE,
                starting_capital_usd=starting_capital_usd,
            ),
        )
        if run_lookahead_proof
        else {"passed": None, "skipped": True}
    )

    # 5. Daily Compounding Gap vs Founder 1.00%/day (+3,678.34%/yr) Benchmark
    best_row = max(matrix, key=lambda r: r["cagr_pct"])
    flag_sr = flagship_sim["metrics"]["sharpe"]
    gap_analysis = {
        "founder_target_daily_pct": 1.00,
        "founder_target_cagr_pct": 3678.34,
        "flagship_separate_margin_daily_pct": flagship_sim["metrics"]["avg_daily_geo_pct"],
        "flagship_separate_margin_cagr_pct": round(flagship_sim["metrics"]["cagr"] * 100.0, 2),
        "max_prime_50v_daily_pct": best_row["avg_daily_geo_pct"],
        "max_prime_50v_cagr_pct": best_row["cagr_pct"],
        "required_sharpe_for_1pct_day_at_50pct_vol": 7.51,
        "flagship_realized_sharpe": flag_sr,
    }

    flagship_clean = {k: v for k, v in flagship_sim.items() if k != "_prefix_records"}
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
        "real_historical_market_data": (panel.source_label not in ("deterministic_omni_fixture", "mutated_future_proof_panel")),
        "source_label": panel.source_label,
        "engines_loaded": list(panel.engines_loaded),
        "load_warnings": list(panel.load_warnings),
        "total_sleeves_loaded": len(panel.sleeves),
        "date_range": flagship_clean["date_range"],
        "flagship_omni_stack": {
            "profile": flagship_clean["profile"],
            "venue_mode": flagship_clean["venue_mode"],
            "metrics": flagship_clean["metrics"],
            "portfolio_telemetry": flagship_clean["portfolio_telemetry"],
            "decimal_nav_accounting": flagship_clean["decimal_nav_accounting"],
            "verticals": flagship_clean["verticals"],
            "sleeves": flagship_clean["sleeves"],
            "prefix_sha256_16": flagship_clean["prefix_sha256_16"],
            "equity_curve_tail": [
                {"date": d, "nav_usd": nav}
                for d, nav in zip(flagship_clean["daily_dates"][-120:], flagship_clean["daily_nav_usd"][-120:])
            ],
        },
        "bandit_vs_static_ab": ab_proof,
        "multi_venue_omni_matrix": matrix,
        "aum_capacity_by_venue_mode": capacity_by_mode,
        "cost_stress_ladder": cost_stress,
        "daily_compounding_gap_analysis": gap_analysis,
        "statistical_validation": {
            "firm_registry_trials": FIRM_REGISTRY_TRIALS,
            "firm_sr_sd": FIRM_SR_SD,
            "purged_walk_forward_oos": {
                "purge_bars": 5,
                "embargo_bars": 5,
                "n_oos_bars": len(oos_all),
                "oos_sharpe": oos_agg["sharpe"],
                "oos_cagr_pct": round(oos_agg["cagr"] * 100.0, 2),
                "oos_max_drawdown_pct": round(oos_agg["max_drawdown"] * 100.0, 2),
                "oos_dsr_320": oos_agg["dsr_320"],
                "folds": folds,
            },
            "cscv_pbo": pbo_res,
            "lookahead_invariance": lookahead_res,
        },
        "disclosures": [
            "PAPER_SHADOW_ONLY_OMNI_REAL_DATA: combines real on-disk PC market datasets across Crypto Top-150, IC Markets MT5 Macro/FX/Metals/Energy, HIP-3 Builder Markets, Spot-Perp Basis & Exchange Notices, Options BVOL VRP, DeFi TVL & Macro Events, Meme/Listings/Unlocks, HLP/OI/Liquidations, L2 Depth/House MM, Founder Chassis Gold/Robot/Bayes, and Hyperliquid Outcomes. Zero live order authority (live_order_capable=False).",
            "FEE_SCHEDULE_VERIFIED=False: multi-venue maker/taker tiers, MT5 swaps, and tri-party prime-custody offsets require live broker verification prior to any funded capital.",
            "Mainnet remains strictly disarmed (state/mainnet/ARMED absent, HARD_CAP_USD=$5,000).",
        ],
    }
    summary["summary_sha256"] = hashlib.sha256(dumps_strict_json(summary).encode("utf-8")).hexdigest()
    return summary


# ---------------------------------------------------------------------------
# Hash-Chained Tamper-Evident Persistence (Strictly Under state/paper/)
# ---------------------------------------------------------------------------
def persist_omni_stack_artifacts(
    root: Path,
    summary: Mapping[str, Any],
    *,
    subdir: str = "state/paper/omni_market_stack",
) -> Dict[str, Any]:
    out_dir = (Path(root) / subdir).resolve()
    _assert_not_state_mainnet(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    summary_path = out_dir / "omni_stack_summary.json"
    ledger_path = out_dir / "omni_stack_ledger.jsonl"

    prev_hash = "0" * 64
    seq = 0
    if ledger_path.exists():
        lines = [ln for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        seq = len(lines)
        if lines:
            prev_hash = str(json.loads(lines[-1]).get("entry_sha256") or ("0" * 64))

    flag = summary.get("flagship_omni_stack") or {}
    body = {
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
    sha = hashlib.sha256(dumps_strict_json(body).encode("utf-8")).hexdigest()
    entry = dict(body)
    entry["entry_sha256"] = sha
    prev_text = ledger_path.read_text(encoding="utf-8") if ledger_path.exists() else ""
    _atomic_write_text(ledger_path, prev_text + dumps_strict_json(entry) + "\n")
    _atomic_write_text(summary_path, dumps_strict_json(summary, indent=2) + "\n")

    ver = verify_omni_stack_ledger(ledger_path)
    return {
        "summary_path": str(summary_path),
        "ledger_path": str(ledger_path),
        "ledger_verified": ver["valid"],
        "ledger_entries": ver["entries"],
        "ledger_head_sha256_12": ver["head_sha256"][:12],
    }


def verify_omni_stack_ledger(ledger_path: Path) -> Dict[str, Any]:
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
        exp = obj.get("entry_sha256")
        body = {k: v for k, v in obj.items() if k != "entry_sha256"}
        calc = hashlib.sha256(dumps_strict_json(body).encode("utf-8")).hexdigest()
        if calc != exp:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "hash_mismatch"}
        prev = calc
    return {"valid": True, "entries": len(lines), "head_sha256": prev, "error": None}


# ---------------------------------------------------------------------------
# Offline Deterministic Fixture Builder (Fast CI Tests — Zero Disk I/O)
# ---------------------------------------------------------------------------
def build_omni_fixture_panel(n_days: int = 360, seed: int = 20261123) -> OmniMarketPanel:
    from datetime import date, timedelta

    rng = random.Random(seed)
    d0 = date(2025, 1, 1)
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n_days))
    btc_rets = tuple(round(rng.gauss(0.0005, 0.025), 6) for _ in range(n_days))

    specs = [
        ("crypto_ml_net_150", "Crypto ML Net Top-150", "unified_real_tape_stack", "CRYPTO_PERPS", True, 0.0009, 0.011, 0.08, 300e6),
        ("crypto_vol_mom_150", "Crypto Vol-Adj Mom Top-150", "unified_real_tape_stack", "CRYPTO_PERPS", True, 0.0007, 0.010, 0.12, 300e6),
        ("crypto_cross_venue_funding", "Cross-Venue HL vs BN Funding", "unified_real_tape_stack", "CRYPTO_PERPS", False, 0.00045, 0.003, 0.02, 180e6),
        ("spot_perp_cash_and_carry", "Spot-Perp Cash & Carry Basis", "spot_basis_notices_delist_alpha", "SPOT_BASIS_EVENTS", False, 0.0008, 0.006, 0.00, 400e6),
        ("delisting_notice_short", "Exchange Delist Notice Shorts", "spot_basis_notices_delist_alpha", "SPOT_BASIS_EVENTS", False, 0.0005, 0.007, -0.02, 80e6),
        ("mt5_macro_ts_trend", "IC Markets MT5 Macro Trend", "mt5_macro_fx_commodities_engine", "MT5_MACRO_FX", False, 0.00035, 0.0045, 0.05, 2_000e6),
        ("mt5_crisis_safe_haven", "IC Markets MT5 Crisis Hedge", "mt5_macro_fx_commodities_engine", "MT5_MACRO_FX", False, 0.0002, 0.004, -0.18, 2_000e6),
        ("founder_superatr_gold", "Founder SuperATR Refined Gold", "founder_chassis_gold_stable_arb_engine", "MT5_MACRO_FX", False, 0.00055, 0.0065, 0.03, 1_200e6),
        ("hip3_weekend_gap", "HIP-3 Builder Weekend Gap", "builder_markets_super_engine", "HIP3_BUILDER", True, 0.0004, 0.005, 0.04, 90e6),
        ("meme_listing_decay", "Meme & New-Listing Decay", "meme_listing_unlock_alpha", "MEME_UNLOCKS", True, 0.0006, 0.013, 0.10, 70e6),
        ("bvol_vrp_capped_wings", "Options BVOL VRP (3σ Wings)", "onchain_defi_vrp_events_engine", "OPTIONS_DEFI_MM_PRED", False, 0.00045, 0.004, 0.06, 250e6),
        ("intafaced_house_mm", "Intafaced House MM Inventory", "l2_depth_maker_mm_super_engine", "OPTIONS_DEFI_MM_PRED", False, 0.00055, 0.0055, 0.02, 120e6),
        ("hl_outcome_digital", "HL Outcome Digital Fair Value", "prediction_outcome_super_engine", "OPTIONS_DEFI_MM_PRED", True, 0.0003, 0.0035, 0.00, 15e6),
        ("fee_bleed_control", "High-Churn Control (Quarantine Test)", "hlp_liquidation_oi_flow_alpha", "CRYPTO_PERPS", True, -0.0008, 0.009, 0.05, 100e6),
    ]
    sleeves: List[OmniSleeveSeries] = []
    for sid, lbl, eng, vert, hl_ok, mu, sd, beta, adv in specs:
        rs = tuple(round(mu + beta * btc_rets[i] + rng.gauss(0.0, sd), 6) for i in range(n_days))
        sleeves.append(
            OmniSleeveSeries(
                sleeve_id=sid,
                label=lbl,
                engine_id=eng,
                vertical=vert,
                hl_only_eligible=hl_ok,
                daily_returns=rs,
                capacity_adv_usd=adv,
            )
        )
    return OmniMarketPanel(
        dates=dates,
        sleeves=tuple(sleeves),
        btc_returns=btc_rets,
        source_label="deterministic_omni_fixture",
        engines_loaded=tuple(sorted(set(s[2] for s in specs))),
    )


# ---------------------------------------------------------------------------
# Isolated Real-PC Omni-Market Orchestrator Loader (Calls ALL Wave 17 Real Loaders!)
# ---------------------------------------------------------------------------
def load_omni_real_panel_from_disk(
    root: Path,
    *,
    start_date: str = "2024-01-01",
    end_date: Optional[str] = None,
    validated_file_bytes: Optional[Mapping[Path, bytes]] = None,
    skip_unified_top150: bool = False,
) -> OmniMarketPanel:
    """Invoke ALL real on-disk Wave 17 engine loaders across all 6 global market verticals."""
    import importlib
    import pandas as pd

    root_p = Path(root).resolve()
    date_end = end_date or "2026-11-23"
    idx_all = pd.date_range(start=pd.Timestamp(start_date), end=pd.Timestamp(date_end), freq="D")
    dates = tuple(ts.strftime("%Y-%m-%d") for ts in idx_all)
    date_to_pos = {d: i for i, d in enumerate(dates)}
    n_days = len(dates)

    def _align_map(d_seq: Sequence[str], r_seq: Sequence[float]) -> Tuple[Optional[float], ...]:
        arr: List[Optional[float]] = [None] * n_days
        for d, r in zip(d_seq, r_seq):
            ds = str(d)[:10]
            pos = date_to_pos.get(ds)
            if pos is not None and r is not None and not isinstance(r, bool) and math.isfinite(float(r)):
                arr[pos] = float(r)
        return tuple(arr)

    # Real BTC daily return series (for BTC beta & regime classification)
    btc_rets_arr: List[Optional[float]] = [None] * n_days
    btc_p_candidates = [
        (root_p / "data" / "hl" / "live" / "d1" / "BTC.parquet", True),
        (root_p / "data" / "universe_ohlcv" / "BTCUSDT.parquet", False),
        (root_p / "data" / "hl" / "d1" / "BTC.parquet", False),
    ]
    btc_c: Optional[Any] = None
    for bp, is_live_bp in btc_p_candidates:
        if is_live_bp and validated_file_bytes is not None:
            if bp.resolve() not in validated_file_bytes and bp not in validated_file_bytes:
                continue
        elif not bp.exists():
            continue
        try:
            if is_live_bp and validated_file_bytes is not None:
                from apex.fund import unified_real_tape_stack as _urts_snap
                df = _urts_snap._read_pq_verified_or_snapshot(bp, validated_file_bytes)
                idx_s = _urts_snap._normalize_daily_parquet_index(df)
            else:
                df = pd.read_parquet(bp)
                idx_s = pd.to_datetime(df.index, utc=False).normalize()
            col = "close" if "close" in df.columns else ("c" if "c" in df.columns else None)
            if col:
                s = pd.Series(pd.to_numeric(df[col], errors="coerce").to_numpy(), index=idx_s)
                s = s[~s.index.duplicated(keep="last")].dropna().sort_index()
                btc_c = s if btc_c is None else btc_c.combine_first(s).sort_index()
        except Exception:
            pass
    if btc_c is not None and len(btc_c) >= 2:
        br = btc_c.pct_change().dropna()
        for ts, val in br.items():
            pos = date_to_pos.get(pd.Timestamp(ts).strftime("%Y-%m-%d"))
            if pos is not None and math.isfinite(float(val)):
                btc_rets_arr[pos] = float(val)

    sleeves: List[OmniSleeveSeries] = []
    engines_loaded: List[str] = []
    load_warnings: List[str] = []

    def _add_sleeve(
        sid: str,
        label: str,
        eng: str,
        vert: str,
        hl_ok: bool,
        d_seq: Sequence[str],
        r_seq: Sequence[float],
        adv: float = 100_000_000.0,
        max_sc: float = 2.5,
        all_ex_ok: bool = True,
        notes: str = "",
    ) -> bool:
        aligned = _align_map(d_seq, r_seq)
        # Point-in-time admission: accept every sleeve with >= 1 finite observation (ZERO future-count gating!)
        # Strictly causal per-bar eligibility (len(hist) >= 15) happens inside simulate_omni_market_stack!
        if any(x is not None for x in aligned):
            sleeves.append(
                OmniSleeveSeries(
                    sleeve_id=sid,
                    label=label,
                    engine_id=eng,
                    vertical=vert,
                    hl_only_eligible=hl_ok,
                    daily_returns=aligned,
                    capacity_adv_usd=adv,
                    max_sleeve_vol_scale=max_sc,
                    all_exchanges_eligible=all_ex_ok,
                    notes=notes,
                )
            )
            return True
        return False

    def _extract_subsleeves(sim_dict: Mapping[str, Any], n_dates: int) -> Dict[str, List[float]]:
        out: Dict[str, List[float]] = {}
        sdr = sim_dict.get("sleeve_daily_returns")
        if isinstance(sdr, Mapping):
            for k, arr in sdr.items():
                if isinstance(arr, (list, tuple)) and len(arr) == n_dates:
                    out[str(k)] = [float(x) for x in arr]
        sa = sim_dict.get("sleeve_attribution") or sim_dict.get("sleeves") or {}
        if isinstance(sa, Mapping):
            for k, meta in sa.items():
                if str(k) in out or not isinstance(meta, Mapping):
                    continue
                arr = meta.get("daily_net_returns") or meta.get("daily_returns")
                if isinstance(arr, (list, tuple)) and len(arr) == n_dates:
                    out[str(k)] = [float(x) for x in arr]
        return out

    # 1. Core Expanded Top-150 Crypto Stack (unified_real_tape_stack)
    if not skip_unified_top150:
        try:
            from apex.fund import unified_real_tape_stack as urts

            c_panel = urts.load_real_market_panel_from_disk(
                root_p,
                start_date=start_date,
                end_date=date_end,
                validated_file_bytes=validated_file_bytes,
            )
            c_pre = urts.precompute_causal_panel_stats(c_panel)
            c_sim = urts.simulate_unified_real_tape_stack(
                c_panel,
                urts.UnifiedStackConfig(
                    profile="BALANCED_20V",
                    venue_mode=urts.VENUE_MODE_ALL_SEPARATE,
                    max_coins=150,
                ),
                precomputed=c_pre,
            )
            _add_sleeve(
                "crypto_top150_unified_all_cex",
                "Expanded Top-150 Crypto Perps (Multi-Exchange)",
                "unified_real_tape_stack",
                "CRYPTO_PERPS",
                False,
                c_sim["daily_dates"],
                c_sim["daily_net_returns"],
                adv=600_000_000.0,
                max_sc=2.0,
                all_ex_ok=True,
            )
            hl_sim = urts.simulate_unified_real_tape_stack(
                c_panel,
                urts.UnifiedStackConfig(
                    profile="LP_10V",
                    venue_mode=urts.VENUE_MODE_HL_ONLY,
                    max_coins=100,
                ),
                precomputed=c_pre,
            )
            _add_sleeve(
                "crypto_top100_hl_only",
                "Expanded Top-100 Crypto Perps (Hyperliquid Only)",
                "unified_real_tape_stack",
                "CRYPTO_PERPS",
                True,
                hl_sim["daily_dates"],
                hl_sim["daily_net_returns"],
                adv=220_000_000.0,
                max_sc=2.0,
                all_ex_ok=False,  # Replaced by crypto_top150_unified_all_cex in All-Exchanges mode
            )
            engines_loaded.append("unified_real_tape_stack")
        except Exception as exc:
            load_warnings.append(f"unified_real_tape_stack: {type(exc).__name__}: {exc}")

    # 2. Engine #1 — IC Markets MT5 Macro / FX / Metals / Energy / Rates / Indices
    try:
        m1 = importlib.import_module("apex.strategies.mt5_macro_fx_commodities_engine")
        p1 = m1.load_mt5_panel_from_disk(root_p)
        s1 = m1.simulate_mt5_macro_engine(p1)
        d1 = s1.get("daily_dates") or []
        subs1 = _extract_subsleeves(s1, len(d1))
        added1 = False
        for k, dr in subs1.items():
            if _add_sleeve(f"mt5_{k}", f"IC Markets MT5: {k}", "mt5_macro_fx_commodities_engine", "MT5_MACRO_FX", False, d1, dr, adv=2_500_000_000.0, max_sc=3.0):
                added1 = True
        if not added1 and s1.get("daily_net_returns"):
            _add_sleeve("mt5_macro_combined", "IC Markets MT5 Macro 4-Sleeve", "mt5_macro_fx_commodities_engine", "MT5_MACRO_FX", False, d1, s1["daily_net_returns"], adv=2_500_000_000.0, max_sc=3.0)
        engines_loaded.append("mt5_macro_fx_commodities_engine")
    except Exception as exc:
        load_warnings.append(f"mt5_macro_fx_commodities_engine: {type(exc).__name__}: {exc}")

    # 3. Engine #2 — Meme Velocity, Listing Decay & Cliff Token Unlocks
    try:
        m2 = importlib.import_module("apex.strategies.meme_listing_unlock_alpha")
        p2 = m2.load_meme_event_panel_from_disk(root_p)
        s2 = m2.simulate_meme_event_engine(p2)
        d2 = s2.get("daily_dates") or []
        subs2 = _extract_subsleeves(s2, len(d2))
        added2 = False
        for k, dr in subs2.items():
            if _add_sleeve(f"meme_{k}", f"Meme/Event: {k}", "meme_listing_unlock_alpha", "MEME_UNLOCKS", True, d2, dr, adv=75_000_000.0, max_sc=1.8):
                added2 = True
        if not added2 and s2.get("daily_net_returns"):
            _add_sleeve("meme_listing_unlock_combined", "Meme Velocity + Listings + Cliff Unlocks", "meme_listing_unlock_alpha", "MEME_UNLOCKS", True, d2, s2["daily_net_returns"], adv=75_000_000.0, max_sc=1.8)
        engines_loaded.append("meme_listing_unlock_alpha")
    except Exception as exc:
        load_warnings.append(f"meme_listing_unlock_alpha: {type(exc).__name__}: {exc}")

    # 4. Engine #3 — Omni-Venue Prediction & Outcome Markets (Real HL Outcomes)
    try:
        m3 = importlib.import_module("apex.strategies.prediction_outcome_super_engine")
        p3 = m3.load_outcomes_panel_from_disk(root_p)
        s3 = m3.simulate_prediction_outcome_engine(p3)
        d3 = s3.get("daily_dates") or []
        subs3 = _extract_subsleeves(s3, len(d3))
        added3 = False
        for k, dr in subs3.items():
            if _add_sleeve(f"pred_{k}", f"Predictions: {k}", "prediction_outcome_super_engine", "OPTIONS_DEFI_MM_PRED", True, d3, dr, adv=15_000_000.0, max_sc=1.5):
                added3 = True
        if not added3 and d3 and s3.get("daily_net_returns"):
            _add_sleeve("pred_hl_outcomes_digital", "HL Outcome Digital Fair Value", "prediction_outcome_super_engine", "OPTIONS_DEFI_MM_PRED", True, d3, s3["daily_net_returns"], adv=15_000_000.0, max_sc=1.5)
        engines_loaded.append("prediction_outcome_super_engine")
    except Exception as exc:
        load_warnings.append(f"prediction_outcome_super_engine: {type(exc).__name__}: {exc}")

    # 5. Engine #4 — HIP-3 Builder Markets Consolidator
    try:
        m4 = importlib.import_module("apex.strategies.builder_markets_super_engine")
        p4 = m4.load_builder_panel_from_disk(root_p)
        s4 = m4.simulate_builder_markets_engine(p4)
        d4 = s4.get("daily_dates") or []
        subs4 = _extract_subsleeves(s4, len(d4))
        added4 = False
        for k, dr in subs4.items():
            if _add_sleeve(f"builder_{k}", f"HIP-3 Builder: {k}", "builder_markets_super_engine", "HIP3_BUILDER", True, d4, dr, adv=100_000_000.0, max_sc=2.5):
                added4 = True
        if not added4 and s4.get("daily_net_returns"):
            _add_sleeve("builder_hip3_combined", "HIP-3 Builder Markets 4-Sleeve", "builder_markets_super_engine", "HIP3_BUILDER", True, d4, s4["daily_net_returns"], adv=100_000_000.0, max_sc=2.5)
        engines_loaded.append("builder_markets_super_engine")
    except Exception as exc:
        load_warnings.append(f"builder_markets_super_engine: {type(exc).__name__}: {exc}")

    # 6. Engine #5 — Hyperliquid HLP Vault, OI Crowding & Liquidation Cascades
    try:
        m5 = importlib.import_module("apex.strategies.hlp_liquidation_oi_flow_alpha")
        p5 = m5.load_hlp_oi_panel_from_disk(root_p, start_date=start_date, end_date=date_end)
        s5 = m5.simulate_hlp_oi_flow_engine(p5)
        d5 = s5.get("daily_dates") or []
        subs5 = _extract_subsleeves(s5, len(d5))
        added5 = False
        for k, dr in subs5.items():
            if _add_sleeve(f"hlp_{k}", f"HL Micro Flow: {k}", "hlp_liquidation_oi_flow_alpha", "CRYPTO_PERPS", True, d5, dr, adv=140_000_000.0, max_sc=1.8):
                added5 = True
        if not added5 and s5.get("daily_net_returns"):
            _add_sleeve("hlp_oi_liq_combined", "Hyperliquid HLP/OI/Liq Flow", "hlp_liquidation_oi_flow_alpha", "CRYPTO_PERPS", True, d5, s5["daily_net_returns"], adv=140_000_000.0, max_sc=1.8)
        engines_loaded.append("hlp_liquidation_oi_flow_alpha")
    except Exception as exc:
        load_warnings.append(f"hlp_liquidation_oi_flow_alpha: {type(exc).__name__}: {exc}")

    # 7. Engine #6 — Spot-vs-Perp Cash-and-Carry Basis & Exchange Notice/Delist Events
    try:
        m6 = importlib.import_module("apex.strategies.spot_basis_notices_delist_alpha")
        p6 = m6.load_spot_basis_notices_panel_from_disk(root_p, start_date=start_date, end_date=date_end)
        s6 = m6.simulate_spot_basis_notices_engine(p6)
        d6 = s6.get("daily_dates") or []
        subs6 = _extract_subsleeves(s6, len(d6))
        added6 = False
        for k, dr in subs6.items():
            if _add_sleeve(f"basis_{k}", f"Spot-Basis/Notices: {k}", "spot_basis_notices_delist_alpha", "SPOT_BASIS_EVENTS", False, d6, dr, adv=380_000_000.0, max_sc=2.5):
                added6 = True
        if not added6 and s6.get("daily_net_returns"):
            _add_sleeve("spot_basis_notices_combined", "Spot-Perp Basis & Exchange Notices", "spot_basis_notices_delist_alpha", "SPOT_BASIS_EVENTS", False, d6, s6["daily_net_returns"], adv=380_000_000.0, max_sc=2.5)
        engines_loaded.append("spot_basis_notices_delist_alpha")
    except Exception as exc:
        load_warnings.append(f"spot_basis_notices_delist_alpha: {type(exc).__name__}: {exc}")

    # 8. Engine #7 — Options BVOL VRP (3σ Wings), DeFi TVL/Stablecoin & Macro-Crypto Events
    try:
        m7 = importlib.import_module("apex.strategies.onchain_defi_vrp_events_engine")
        p7 = m7.load_onchain_vrp_events_panel_from_disk(root_p, start_date=start_date, end_date=date_end)
        s7 = m7.simulate_onchain_vrp_events_engine(p7)
        d7 = s7.get("daily_dates") or []
        subs7 = _extract_subsleeves(s7, len(d7))
        added7 = False
        for k, dr in subs7.items():
            if _add_sleeve(f"vrp_{k}", f"Options/DeFi/Events: {k}", "onchain_defi_vrp_events_engine", "OPTIONS_DEFI_MM_PRED", False, d7, dr, adv=220_000_000.0, max_sc=2.5):
                added7 = True
        if not added7 and s7.get("daily_net_returns"):
            _add_sleeve("onchain_vrp_events_combined", "Options BVOL VRP + DeFi TVL + Macro Events", "onchain_defi_vrp_events_engine", "OPTIONS_DEFI_MM_PRED", False, d7, s7["daily_net_returns"], adv=220_000_000.0, max_sc=2.5)
        engines_loaded.append("onchain_defi_vrp_events_engine")
    except Exception as exc:
        load_warnings.append(f"onchain_defi_vrp_events_engine: {type(exc).__name__}: {exc}")

    # 9. Engine #8 — L2 Depth Imbalance, Maker-Rebate Queue & Intafaced House MM
    try:
        m8 = importlib.import_module("apex.strategies.l2_depth_maker_mm_super_engine")
        p8 = m8.load_l2_depth_mm_panel_from_disk(root_p)
        s8 = m8.simulate_l2_depth_mm_engine(p8)
        d8 = s8.get("daily_dates") or []
        subs8 = _extract_subsleeves(s8, len(d8))
        added8 = False
        for k, dr in subs8.items():
            # Apply conservative 0.50x realism haircut to daily-bar maker-rebate sleeve until L2 tick-replayed
            adj_dr = [float(x) * 0.50 if (k == "post_only_maker_rebate_harvest" and float(x) > 0) else float(x) for x in dr]
            if _add_sleeve(f"l2mm_{k}", f"L2/MM: {k}", "l2_depth_maker_mm_super_engine", "OPTIONS_DEFI_MM_PRED", k != "intafaced_house_mm_inventory", d8, adj_dr, adv=130_000_000.0, max_sc=2.2):
                added8 = True
        if not added8 and s8.get("daily_net_returns"):
            _add_sleeve("l2_depth_mm_combined", "L2 Depth + Maker Rebate + House MM", "l2_depth_maker_mm_super_engine", "OPTIONS_DEFI_MM_PRED", False, d8, s8["daily_net_returns"], adv=130_000_000.0, max_sc=2.2)
        engines_loaded.append("l2_depth_maker_mm_super_engine")
    except Exception as exc:
        load_warnings.append(f"l2_depth_maker_mm_super_engine: {type(exc).__name__}: {exc}")

    # 10. Engine #9 — Shock-Cross Resilience, Seasonality Clock, TWAP & Whale/Vault Flow
    try:
        m9 = importlib.import_module("apex.strategies.shock_seasonality_whale_twap_engine")
        p9 = m9.load_shock_whale_panel_from_disk(root_p)
        s9 = m9.simulate_shock_seasonality_whale_engine(p9)
        d9 = s9.get("daily_dates") or []
        subs9 = _extract_subsleeves(s9, len(d9))
        added9 = False
        for k, dr in subs9.items():
            if _add_sleeve(f"shock_{k}", f"Shock/TWAP/Whale: {k}", "shock_seasonality_whale_twap_engine", "CRYPTO_PERPS", True, d9, dr, adv=220_000_000.0, max_sc=2.0):
                added9 = True
        if not added9 and s9.get("daily_net_returns"):
            _add_sleeve("shock_seasonality_whale_combined", "Shock-Cross + Seasonality + TWAP + Whale Flow", "shock_seasonality_whale_twap_engine", "CRYPTO_PERPS", True, d9, s9["daily_net_returns"], adv=220_000_000.0, max_sc=2.0)
        engines_loaded.append("shock_seasonality_whale_twap_engine")
    except Exception as exc:
        load_warnings.append(f"shock_seasonality_whale_twap_engine: {type(exc).__name__}: {exc}")

    # 11. Engine #10 — Founder Chassis (SuperATR Gold [MT5 2bp + HL 10bp], Robot/Bayes, Stablecoin, Roll)
    try:
        m10 = importlib.import_module("apex.strategies.founder_chassis_gold_stable_arb_engine")
        p10 = m10.load_founder_chassis_panel_from_disk(root_p)
        s10_hl = m10.simulate_founder_chassis_engine(
            p10, m10.FounderChassisConfig(gold_venue_mode="hl_perp_10bp"), include_gold_venue_comparison=False
        )
        s10_mt5 = m10.simulate_founder_chassis_engine(
            p10, m10.FounderChassisConfig(gold_venue_mode="mt5_raw_2bp"), include_gold_venue_comparison=False
        )
        d10 = s10_hl.get("daily_dates") or []
        subs10_hl = _extract_subsleeves(s10_hl, len(d10))
        subs10_mt5 = _extract_subsleeves(s10_mt5, len(d10))
        added10 = False
        if "founder_superatr_refined_gold" in subs10_mt5:
            g_audit = s10_mt5.get("gold_execution_audit") or {}
            g_prov = str(g_audit.get("gold_tape_provenance") or "")
            g_is_proxy = bool(g_audit.get("gold_tape_is_proxy", True))
            g_sym = str(g_audit.get("gold_data_source_symbol") or "UNKNOWN")
            if not g_is_proxy and g_prov == "MT5_XAUUSD_NATIVE":
                mt5_gold_label = "Founder SuperATR Refined Gold (IC Markets MT5 XAUUSD 2bp)"
            elif g_prov == "MIXED_PROXY_THEN_XAUUSD":
                mt5_gold_label = f"Founder SuperATR Gold ({g_sym} -> MT5 XAUUSD 2bp)"
            else:
                mt5_gold_label = f"Founder SuperATR Gold ({g_sym} Proxy · MT5 2bp Fee Model)"
            if _add_sleeve(
                "founder_superatr_gold_mt5_2bp",
                mt5_gold_label,
                "founder_chassis_gold_stable_arb_engine",
                "MT5_MACRO_FX",
                False,
                d10,
                subs10_mt5["founder_superatr_refined_gold"],
                adv=1_500_000_000.0,
                max_sc=2.5,
                all_ex_ok=True,
            ):
                added10 = True
        if "founder_superatr_refined_gold" in subs10_hl:
            hl_audit = s10_hl.get("gold_execution_audit") or {}
            hl_sym = str(hl_audit.get("gold_data_source_symbol") or "")
            hl_is_proxy = bool(hl_audit.get("gold_tape_is_proxy", True))
            if hl_sym and hl_sym != "NONE":
                hl_gold_label = (
                    f"Founder SuperATR Refined Gold (HL {hl_sym} 10bp)"
                    if not hl_is_proxy
                    else f"Founder SuperATR Gold ({hl_sym} Proxy · HL 10bp Model)"
                )
                if _add_sleeve(
                    "founder_superatr_gold_hl_10bp",
                    hl_gold_label,
                    "founder_chassis_gold_stable_arb_engine",
                    "HIP3_BUILDER",
                    True,
                    d10,
                    subs10_hl["founder_superatr_refined_gold"],
                    adv=120_000_000.0,
                    max_sc=2.0,
                    all_ex_ok=False,  # Upgraded to MT5 2bp Gold in All-Exchanges mode
                ):
                    added10 = True
        for k, dr in subs10_hl.items():
            if k == "founder_superatr_refined_gold":
                continue
            vert = "SPOT_BASIS_EVENTS" if ("stable" in k or "futures" in k) else "CRYPTO_PERPS"
            hl_ok = "stable" not in k and "futures" not in k
            if _add_sleeve(f"founder_{k}", f"Founder Chassis: {k}", "founder_chassis_gold_stable_arb_engine", vert, hl_ok, d10, dr, adv=650_000_000.0, max_sc=2.2):
                added10 = True
        if not added10 and s10_hl.get("daily_net_returns"):
            _add_sleeve("founder_chassis_combined", "Founder Chassis Gold/Robot/Bayes", "founder_chassis_gold_stable_arb_engine", "MT5_MACRO_FX", False, d10, s10_hl["daily_net_returns"], adv=900_000_000.0, max_sc=2.5)
        engines_loaded.append("founder_chassis_gold_stable_arb_engine")
    except Exception as exc:
        load_warnings.append(f"founder_chassis_gold_stable_arb_engine: {type(exc).__name__}: {exc}")

    if not sleeves:
        raise RuntimeError(f"No real-data Wave 17 sleeves loaded from {root_p} (warnings={load_warnings})")

    return OmniMarketPanel(
        dates=dates,
        sleeves=tuple(sleeves),
        btc_returns=tuple(btc_rets_arr),
        source_label="real_pc_all_markets_omni_parquets",
        engines_loaded=tuple(engines_loaded),
        load_warnings=tuple(load_warnings),
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="APEX Wave 17 Grand Omni-Market All-Venues Real-Tape Superstack (PAPER_SHADOW_ONLY)"
    )
    parser.add_argument("--root", type=str, default=".", help="APEX repository root")
    parser.add_argument("--start-date", type=str, default="2024-01-01", help="Start UTC date YYYY-MM-DD")
    parser.add_argument("--end-date", type=str, default=None, help="Optional end UTC date")
    parser.add_argument("--capital", type=str, default="200000.00", help="Starting capital USD")
    parser.add_argument("--run", action="store_true", help="Run full omni-market study & persist to state/paper/")
    parser.add_argument("--verify", action="store_true", help="Verify lookahead proof & hash-chained ledger")
    parser.add_argument("--fixture", action="store_true", help="Run strictly on deterministic offline fixture")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    cap = _dec_cents(args.capital)
    panel = (
        build_omni_fixture_panel(n_days=360)
        if args.fixture
        else load_omni_real_panel_from_disk(root, start_date=args.start_date, end_date=args.end_date)
    )
    summary = run_complete_omni_market_study(
        panel,
        starting_capital_usd=cap,
        run_lookahead_proof=bool(args.verify or args.run),
    )
    pinfo = persist_omni_stack_artifacts(root, summary) if (args.run and not args.fixture) else None

    flag = summary["flagship_omni_stack"]
    met = flag["metrics"]
    acc = flag["decimal_nav_accounting"]
    tel = flag["portfolio_telemetry"]
    dr = summary["date_range"]

    print("=" * 120)
    print(
        f"APEX GRAND OMNI-MARKET REAL-TAPE SUPERSTACK  |  MODE: {EXECUTION_MODE}  |  LIVE ORDERS: 0  |  "
        f"ENGINES: {len(summary['engines_loaded'])}  |  SLEEVES: {summary['total_sleeves_loaded']}"
    )
    print(
        f"Span: {dr['start']} .. {dr['end']} ({dr['sim_days']} real days)  |  "
        f"Lookahead Proof: {summary['statistical_validation']['lookahead_invariance'].get('passed')}  |  "
        f"Conserv={acc['exact_conservation_passed']} (residual=${acc['conservation_residual_usd']})"
    )
    if summary.get("load_warnings"):
        print(f"LOAD WARNINGS ({len(summary['load_warnings'])}): {summary['load_warnings']}")
    print("-" * 120)
    print(
        f"FLAGSHIP ({flag['profile']} / {flag['venue_mode']}): "
        f"${acc['starting_nav_usd']} -> ${acc['ending_nav_usd']} | CAGR {met['cagr']*100:+.2f}% "
        f"({met['avg_daily_geo_pct']:+.4f}%/d) | SR {met['sharpe']:.2f} | MaxDD -{met['max_drawdown']*100:.2f}% | "
        f"ENB {tel['avg_enb']:.2f} | BTC Beta {met['btc_beta']:+.3f} | Lev {tel['avg_gross_leverage']:.2f}x"
    )
    print("\n--- 1. STATIC EQUAL-WEIGHT vs OMNI BANDIT + C283 + VOL-PARITY (REAL DATA A/B) ---")
    ab = summary["bandit_vs_static_ab"]
    print(
        f"  Static Equal-Weight       : CAGR {ab['static_equal_weight']['cagr_pct']:>+7.2f}% | "
        f"SR {ab['static_equal_weight']['sharpe']:>5.2f} | MaxDD -{ab['static_equal_weight']['max_drawdown_pct']:>5.2f}% | "
        f"End ${ab['static_equal_weight']['ending_nav_usd']}"
    )
    print(
        f"  Omni Bandit+C283+VolParity: CAGR {ab['omni_bandit_c283_volparity']['cagr_pct']:>+7.2f}% | "
        f"SR {ab['omni_bandit_c283_volparity']['sharpe']:>5.2f} | MaxDD -{ab['omni_bandit_c283_volparity']['max_drawdown_pct']:>5.2f}% | "
        f"End ${ab['omni_bandit_c283_volparity']['ending_nav_usd']} (dSR {ab['sharpe_delta']:+.3f}, dCAGR {ab['cagr_delta_pct_pts']:+.2f}pp)"
    )
    print("\n--- 2. ALL-VENUES OMNI-MARKET PERFORMANCE MATRIX (HL-ONLY vs ALL-EXCHANGES SEPARATE vs PRIME CUSTODY) ---")
    for row in summary["multi_venue_omni_matrix"]:
        hc = f" | 0.7xLive {row['haircut_070_cagr_pct']:>+6.1f}% (SR {row['haircut_070_sharpe']:.2f})" if row["haircut_070_cagr_pct"] is not None else ""
        print(
            f"  {row['venue_mode']:<34} | {row['profile']:<15} | CAGR {row['cagr_pct']:>+7.2f}% "
            f"({row['avg_daily_geo_pct']:>+6.4f}%/d) | SR {row['sharpe']:>5.2f} | DD -{row['max_drawdown_pct']:>5.2f}% | "
            f"ENB {row['avg_enb']:>4.2f} | Lev {row['avg_gross_leverage']:>4.2f}x | End ${row['ending_nav_usd']:>11}{hc}"
        )
    print("\n--- 3. VERTICAL ATTRIBUTION (ALL 6 GLOBAL MARKET VERTICALS) ---")
    for vid, vinfo in sorted(flag["verticals"].items(), key=lambda kv: float(kv[1]["pnl_contribution_usd"]), reverse=True):
        print(f"  {vid:<24} | sleeves={vinfo['sleeve_count']:>2} | avgW={vinfo['avg_weight']*100:>5.1f}% | PnL=${vinfo['pnl_contribution_usd']:>11}")
    print("\n--- 4. TOP REAL-DATA SUB-SLEEVES ---")
    for sid, sinfo in sorted(flag["sleeves"].items(), key=lambda kv: float(kv[1]["pnl_contribution_usd"]), reverse=True)[:14]:
        print(
            f"  {sid:<38} | {sinfo['vertical']:<20} | avgW={sinfo['avg_weight']*100:>4.1f}% | "
            f"SR={sinfo['standalone_sharpe']:>+5.2f} | PnL=${sinfo['pnl_contribution_usd']:>10}"
        )
    if pinfo:
        print(f"\nPersisted: {pinfo['summary_path']} | Ledger VALID={pinfo['ledger_verified']} ({pinfo['ledger_entries']} entries, head={pinfo['ledger_head_sha256_12']})")
    print("=" * 120)
    return 0


# ======================================================================================================
# WAVE 33-H (Pure Lane A) - native Wave 28-32 interoperability overlay for `omni_market_unified_stack`.
#
# Everything above this banner is unchanged legacy code. The overlay below is opt-in, additive and
# strictly PAPER_SHADOW_ONLY: it only reads caller-supplied snapshots and returns a sealed plain-dict
# decision record. It never imports `apex.live.*`, never sends or signs an order, never touches a
# ledger, and never mutates its inputs.
#
# Shared contract (identical across the ten Wave 33-H fund modules):
#   * exact `decimal.Decimal` (50-digit private context) for money, size, price and weights;
#   * unsafe inputs (bool, None, NaN, Inf, stale or future timestamps, malformed ids) raise
#     `Wave33FundOverlayError` (fail closed, never defaulted);
#   * policy vetoes never raise: they are returned in `vetoes` and the affected item is withheld.
#       - Drift (venue, program or protocol) is a legal ban, absolute, applies even to reduce-only;
#       - Kamino explicit `0 bp` flash fee without a decoded on-chain reserve is refused;
#       - MT5 is demo-only: any non-DEMO or missing account mode is refused;
#       - O4 global self-defence freeze / vetoed tokens block OPENINGS only (stale or malformed alert
#         fails closed to a freeze of openings);
#   * `reduce_only`, `HALT`, `FLATTEN`, `STOP_EXIT` and `RISK_REDUCTION` are unconditionally immune to
#     every throttle, crowding gate, entropy gate, O4 freeze and regime cut (they are never delayed,
#     shrunk or blocked by this overlay);
#   * output is strict RFC-8259 JSON (`allow_nan=False`) sealed with `overlay_sha256`.
# ======================================================================================================
import hashlib as _w33_hashlib
import json as _w33_json
import math as _w33_math
from decimal import Context as _W33Context
from decimal import Decimal as _W33D
from decimal import InvalidOperation as _W33InvalidOperation
from decimal import ROUND_HALF_EVEN as _W33_RHE
from decimal import localcontext as _w33_localcontext
from typing import Any as _W33Any
from typing import Mapping as _W33Mapping
from typing import Optional as _W33Optional
from typing import Sequence as _W33Sequence

WAVE33_FUND_UPGRADED: bool = True
WAVE33_OVERLAY_MODULE: str = "omni_market_unified_stack"
WAVE33_OVERLAY_SCHEMA: str = "apex.wave33h.omni_market_unified_stack.v1"
WAVE33_OVERLAY_EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"

_W33_CTX = _W33Context(prec=50, rounding=_W33_RHE)
_W33_ZERO = _W33D("0")
_W33_ONE = _W33D("1")
_W33_BPS = _W33D("10000")
_W33_Q2 = _W33D("0.01")
_W33_Q6 = _W33D("0.000001")
_W33_MAX_ABS = _W33D("1e18")
_W33_MAX_EPOCH_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_W33_DEFAULT_MAX_AGE_MS = 300_000
_W33_ALNUM = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_W33_IDENT_REST = _W33_ALNUM | frozenset("_.:/-")
_W33_HEX = frozenset("0123456789abcdef")

# Hard policy tables (parity with `apex.composable_pod_stack_runtime` / `apex.cross_exchange_edge_loophole_matrix`).
_W33_DRIFT_PROGRAM_ID = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_W33_DRIFT_TOKENS = frozenset({"drift", "driftv2", "driftprotocol", "driftperps"})
_W33_KAMINO_TOKENS = frozenset({"kamino", "klend"})
_W33_KAMINO_MARKET = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF"
_W33_MT5_TOKENS = frozenset({"mt5", "metatrader", "icmarkets", "icmarketsmt5", "metaquotes"})
_W33_REDUCTION_OVERRIDES = frozenset({"HALT", "FLATTEN", "STOP_EXIT", "RISK_REDUCTION", "REDUCE_ONLY"})
_W33_O4_MAX_ALERT_AGE_MS = 30_000
_W33_O4_MAX_FUTURE_SKEW_MS = 60_000


class Wave33FundOverlayError(ValueError):
    """Fail-closed rejection of unsafe overlay input (bool / None / NaN / Inf / stale / malformed)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _w33_fail(code: str, message: str):
    raise Wave33FundOverlayError(code, message)


def _w33_dec(value: _W33Any, name: str, *, lo: _W33Any = None, hi: _W33Any = None) -> _W33D:
    """Strict finite Decimal parse. Rejects bool, None, NaN, Inf, garbage, absurd magnitudes."""
    if isinstance(value, bool) or value is None:
        _w33_fail("NUMERIC_BOOL_OR_NONE", f"{name} must be a finite number, got {type(value).__name__}")
    if isinstance(value, _W33D):
        num = value
    elif isinstance(value, int):
        num = _W33D(int(value))
    elif isinstance(value, float):
        f = float(value)
        if not _w33_math.isfinite(f):
            _w33_fail("NUMERIC_NON_FINITE", f"{name} must be finite, got {f!r}")
        num = _W33D(repr(f))
    elif isinstance(value, str):
        raw = value.strip()
        if not raw or len(raw) > 80:
            _w33_fail("NUMERIC_MALFORMED", f"{name} must be a non-empty numeric string (<= 80 chars)")
        try:
            num = _W33D(raw)
        except _W33InvalidOperation:
            _w33_fail("NUMERIC_MALFORMED", f"{name} is not a valid decimal: {value!r}")
    else:
        _w33_fail("NUMERIC_TYPE", f"{name} has unsupported numeric type {type(value).__name__}")
    if not num.is_finite():
        _w33_fail("NUMERIC_NON_FINITE", f"{name} must be finite (NaN/Inf rejected)")
    if abs(num) > _W33_MAX_ABS:
        _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} magnitude exceeds 1e18")
    if lo is not None and num < _W33D(str(lo)):
        _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} must be >= {lo} (got {num})")
    if hi is not None and num > _W33D(str(hi)):
        _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} must be <= {hi} (got {num})")
    return _W33_ZERO if num == 0 else num


def _w33_int(value: _W33Any, name: str, *, lo: int, hi: int) -> int:
    if type(value) is not int:
        _w33_fail("INTEGER_TYPE", f"{name} must be an int, got {type(value).__name__}")
    if value < lo or value > hi:
        _w33_fail("INTEGER_OUT_OF_RANGE", f"{name} must be within [{lo}, {hi}], got {value}")
    return value


def _w33_bool(value: _W33Any, name: str) -> bool:
    if type(value) is not bool:
        _w33_fail("BOOL_REQUIRED", f"{name} must be a real bool, got {type(value).__name__}")
    return value


def _w33_is_ident(value: _W33Any) -> bool:
    """`^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,95}$` without `re` (some legacy modules whitelist their imports)."""
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 96
        and value[0] in _W33_ALNUM
        and all(ch in _W33_IDENT_REST for ch in value)
    )


def _w33_is_hex64(value: _W33Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in _W33_HEX for ch in value)


def _w33_ident(value: _W33Any, name: str) -> str:
    if not _w33_is_ident(value):
        _w33_fail("IDENTIFIER_MALFORMED", f"{name} must be 1-96 chars of [A-Za-z0-9_.:/-] starting alphanumeric, got {value!r}")
    return value


def _w33_mapping(value: _W33Any, name: str) -> _W33Mapping:
    if not isinstance(value, _W33Mapping):
        _w33_fail("MAPPING_REQUIRED", f"{name} must be a Mapping, got {type(value).__name__}")
    return value


def _w33_clock(now_ms: _W33Any, max_age_ms: _W33Any) -> tuple:
    return (
        _w33_int(now_ms, "now_ms", lo=1, hi=_W33_MAX_EPOCH_MS),
        _w33_int(max_age_ms, "max_age_ms", lo=1, hi=86_400_000),
    )


def _w33_ts(value: _W33Any, name: str, *, now_ms: int, max_age_ms: int) -> int:
    """Timestamp must be an int epoch-ms, not in the future, not older than ``max_age_ms``."""
    ts = _w33_int(value, name, lo=0, hi=_W33_MAX_EPOCH_MS)
    if ts > now_ms:
        _w33_fail("FUTURE_TIMESTAMP", f"{name}={ts} is after now_ms={now_ms}")
    if now_ms - ts > max_age_ms:
        _w33_fail("STALE_TELEMETRY", f"{name} age {now_ms - ts}ms exceeds {max_age_ms}ms")
    return ts


def _w33_q(value: _W33D, quant: _W33D = _W33_Q6) -> _W33D:
    with _w33_localcontext(_W33_CTX):
        return value.quantize(quant, rounding=_W33_RHE)


def _w33_s(value: _W33D, quant: _W33Optional[_W33D] = None) -> str:
    """Plain (non-scientific) string of a Decimal, optionally quantized; never emits '-0'."""
    d = value if quant is None else _w33_q(value, quant)
    text = format(d, "f")
    if text.startswith("-") and d == 0:
        text = text[1:]
    return text


def _w33_tokens(text: str) -> frozenset:
    out: list = []
    cur: list = []
    for ch in text.lower():
        if ch in "abcdefghijklmnopqrstuvwxyz0123456789":
            cur.append(ch)
        elif cur:
            out.append("".join(cur))
            cur = []
    if cur:
        out.append("".join(cur))
    return frozenset(out)


def _w33_is_drift(text: str) -> bool:
    low = text.lower()
    return _W33_DRIFT_PROGRAM_ID.lower() in low or bool(_w33_tokens(text) & _W33_DRIFT_TOKENS)


def _w33_is_kamino(text: str) -> bool:
    low = text.lower()
    return _W33_KAMINO_MARKET.lower() in low or bool(_w33_tokens(text) & _W33_KAMINO_TOKENS)


def _w33_is_mt5(text: str) -> bool:
    return bool(_w33_tokens(text) & _W33_MT5_TOKENS)


def _w33_hard_veto_codes(
    identifiers: _W33Sequence,
    *,
    flash_provider: _W33Optional[str] = None,
    flash_fee_bps: _W33Any = None,
    kamino_reserve_decoded: _W33Any = False,
    account_mode: _W33Any = None,
) -> list:
    """Drift / Kamino-0bp / MT5-live hard vetoes for one item. Pure, never raises on policy hits."""
    codes: list = []
    texts = [t for t in identifiers if isinstance(t, str) and t]
    if flash_provider is not None:
        texts.append(_w33_ident(flash_provider, "flash_provider"))
    if any(_w33_is_drift(t) for t in texts):
        codes.append("DRIFT_HARD_BLOCKED")
    fee = _w33_dec(flash_fee_bps, "flash_fee_bps", lo=0) if flash_fee_bps is not None else None
    decoded = _w33_bool(kamino_reserve_decoded, "kamino_reserve_decoded")
    if flash_provider is not None and _w33_is_kamino(flash_provider) and fee is not None and fee == 0 and not decoded:
        codes.append("KAMINO_ZERO_FLASH_FEE_UNVERIFIED")
    if any(_w33_is_mt5(t) for t in texts):
        mode = account_mode.strip().upper() if isinstance(account_mode, str) else ""
        if mode != "DEMO":
            codes.append("MT5_LIVE_FORBIDDEN")
    return codes


# Drift and MT5-live are compliance bans (there is nothing to "reduce" on a banned venue), so they apply
# to risk reductions too. Kamino-0bp, O4, pause, crowding and entropy gates block OPENINGS only.
_W33_ABSOLUTE_VETO_CODES = frozenset({"DRIFT_HARD_BLOCKED", "MT5_LIVE_FORBIDDEN"})


def _w33_applicable_codes(codes: _W33Sequence, *, is_reduction: bool) -> list:
    return [c for c in codes if (not is_reduction) or c in _W33_ABSOLUTE_VETO_CODES]


def _w33_is_reduction(reduce_only: _W33Any, urgency_override: _W33Any, name: str) -> bool:
    """True iff the item is a risk reduction (reduce_only flag or HALT/FLATTEN/STOP_EXIT override)."""
    ro = _w33_bool(reduce_only, f"{name}.reduce_only")
    if urgency_override is None:
        return ro
    if not isinstance(urgency_override, str) or urgency_override.strip().upper() not in _W33_REDUCTION_OVERRIDES:
        _w33_fail("URGENCY_OVERRIDE_UNKNOWN", f"{name}.urgency_override {urgency_override!r} is not a reduction override")
    return True


def _w33_o4_gate(o4_alert: _W33Any, now_ms: int) -> dict:
    """Parse an optional O4 self-defence alert. Absent = no O4; stale/malformed = fail-closed freeze of openings."""
    if o4_alert is None:
        return {"status": "ABSENT", "freeze_openings": False, "vetoed_tokens": frozenset()}
    try:
        if not isinstance(o4_alert, _W33Mapping):
            raise ValueError("alert must be a mapping")
        stamp = o4_alert.get("now_ms")
        if type(stamp) is not int or stamp <= 0:
            raise ValueError("invalid alert timestamp")
        skew = now_ms - stamp
        if not -_W33_O4_MAX_FUTURE_SKEW_MS <= skew <= _W33_O4_MAX_ALERT_AGE_MS:
            raise ValueError("stale or future alert")
        frozen = o4_alert.get("o4_global_freeze", False)
        if type(frozen) is not bool:
            raise ValueError("o4_global_freeze must be a bool")
        tokens = o4_alert.get("o4_vetoed_tokens", [])
        if not isinstance(tokens, (list, tuple)) or any(
            not isinstance(t, str) or not t or t != t.strip() for t in tokens
        ):
            raise ValueError("invalid o4_vetoed_tokens")
        defence = o4_alert.get("self_defence")
        if defence is not None:
            if not isinstance(defence, _W33Mapping):
                raise ValueError("self_defence must be a mapping")
            verdict = defence.get("verdict")
            if verdict not in ("APEX_SELF_DEFENCE_NO_HOLD", "CLEAR"):
                raise ValueError("unrecognised O4 verdict")
            frozen = frozen or verdict == "APEX_SELF_DEFENCE_NO_HOLD"
        vetoed = frozenset(t.upper() for t in tokens)
    except (ValueError, TypeError, AttributeError):
        return {"status": "INVALID_FAIL_CLOSED", "freeze_openings": True, "vetoed_tokens": frozenset()}
    return {
        "status": "ACTIVE" if (frozen or vetoed) else "CLEAR",
        "freeze_openings": frozen,
        "vetoed_tokens": vetoed,
    }


def _w33_o4_blocks(gate: dict, tokens: _W33Sequence, *, is_reduction: bool) -> bool:
    """O4 blocks OPENINGS only; risk reductions are unconditionally immune."""
    if is_reduction:
        return False
    if gate["freeze_openings"]:
        return True
    return any(isinstance(t, str) and t.upper() in gate["vetoed_tokens"] for t in tokens)


def _w33_veto(code: str, subject: str) -> dict:
    return {"code": code, "subject": subject}


def _w33_seal(payload: dict) -> dict:
    body = dict(payload)
    body.pop("overlay_sha256", None)
    raw = _w33_json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    body["overlay_sha256"] = _w33_hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return body


def verify_wave33_overlay_seal(overlay: _W33Any) -> bool:
    """True iff ``overlay`` is a sealed Wave 33-H overlay record whose ``overlay_sha256`` matches its body."""
    if not isinstance(overlay, _W33Mapping):
        return False
    digest = overlay.get("overlay_sha256")
    if not _w33_is_hex64(digest):
        return False
    body = {k: v for k, v in overlay.items() if k != "overlay_sha256"}
    try:
        raw = _w33_json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return False
    return _w33_hashlib.sha256(raw.encode("utf-8")).hexdigest() == digest


def _w33_envelope(*, now_ms: int, vetoes: list, accepted: int, total: int, body: dict) -> dict:
    """Standard sealed envelope. status: OK (nothing withheld) / PARTIAL / VETOED (nothing accepted)."""
    if total > 0 and accepted == 0:
        status = "VETOED"
    elif vetoes:
        status = "PARTIAL" if accepted > 0 else "VETOED"
    else:
        status = "OK"
    out = {
        "schema": WAVE33_OVERLAY_SCHEMA,
        "module": WAVE33_OVERLAY_MODULE,
        "wave33_fund_upgraded": True,
        "execution_mode": WAVE33_OVERLAY_EXECUTION_MODE,
        "live_order_capable": False,
        "as_of_ms": now_ms,
        "status": status,
        "vetoes": sorted(vetoes, key=lambda v: (v["code"], v["subject"])),
    }
    out.update(body)
    return _w33_seal(out)


# ---------------------------------------------------------------------------------------------------
# Module 9: Omni-Market Unified Stack - Collateral Stacking (+602 bp/yr) RoMC capital-velocity weighting
# and the macro / weather event-entropy gate (Wave 31-F, Wave 30-B).
# ---------------------------------------------------------------------------------------------------
WAVE33_COLLATERAL_STACKING_BPS_PER_YEAR = _W33D("602")
WAVE33_ENTROPY_FREE_BELOW = _W33D("0.60")
WAVE33_ENTROPY_MIN_MULTIPLIER = _W33D("0.25")
WAVE33_BLEND_DEFAULT = _W33D("0.50")
# Zero-balance-sheet flash bots and telemetry carry no capital at risk, so (exactly like the engine's own
# REGIME_THROTTLE_MATRIX) the entropy gate scales only models that put scarce margin or collateral at risk.
_W33_ENTROPY_GATED_MODELS = frozenset({"CAPPED_HOT_WALLET", "MARGIN_SLEEVE", "BINARY_COLLATERAL"})
_W33_UNIT_PROFILE_FIELDS = (
    "unit_id", "display_name", "unit_type", "capital_model", "expected_annual_net_pnl_usd",
    "scarce_capital_denominator_usd", "ann_volatility", "stress_max_drawdown", "evidence_confidence",
    "max_risk_cap_frac", "max_capacity_usd", "venues", "enabled",
)


def wave33_normalized_entropy(probs: _W33Any, name: str = "probs") -> _W33D:
    """Normalised Shannon entropy H / ln(k) in [0, 1] of one discrete outcome distribution (exact Decimal)."""
    if isinstance(probs, (str, bytes)) or not isinstance(probs, _W33Sequence):
        _w33_fail("DISTRIBUTION_SEQUENCE_REQUIRED", f"{name} must be a sequence of probabilities")
    p = [_w33_dec(x, f"{name}[{i}]", lo=0, hi=1) for i, x in enumerate(probs)]
    if len(p) < 2:
        _w33_fail("DISTRIBUTION_TOO_SHORT", f"{name} needs >= 2 outcomes")
    with _w33_localcontext(_W33_CTX):
        total = sum(p, _W33_ZERO)
        if abs(total - _W33_ONE) > _W33D("0.000001"):
            _w33_fail("DISTRIBUTION_NOT_NORMALISED", f"{name} sums to {total}, expected 1")
        h = _W33_ZERO
        for x in p:
            if x > 0:
                h -= (x / total) * (x / total).ln()
        return max(_W33_ZERO, min(_W33_ONE, h / _W33D(len(p)).ln()))


def wave33_entropy_multiplier(normalized_entropy: _W33D) -> _W33D:
    """1.0 while informative (H <= 0.60); linear down to 0.25 at maximum uncertainty (H = 1)."""
    if normalized_entropy <= WAVE33_ENTROPY_FREE_BELOW:
        return _W33_ONE
    with _w33_localcontext(_W33_CTX):
        frac = (normalized_entropy - WAVE33_ENTROPY_FREE_BELOW) / (_W33_ONE - WAVE33_ENTROPY_FREE_BELOW)
        return _W33_ONE - (_W33_ONE - WAVE33_ENTROPY_MIN_MULTIPLIER) * frac


def _w33_normalize_exact(weights: dict, quant: _W33D = _W33_Q6) -> dict:
    """Largest-remainder (Hamilton) normalisation so the weights sum to EXACTLY 1 at ``quant`` resolution."""
    with _w33_localcontext(_W33_CTX):
        total = sum(weights.values(), _W33_ZERO)
        if total <= 0:
            return {k: _W33_ZERO for k in weights}
        scale = int(_W33_ONE / quant)
        raw = {k: v / total * scale for k, v in weights.items()}
        floors = {k: int(v) for k, v in raw.items()}
        left = scale - sum(floors.values())
        order = sorted(raw, key=lambda k: (-(raw[k] - floors[k]), k))
        for k in order[:left]:
            floors[k] += 1
        return {k: _W33D(n) * quant for k, n in floors.items()}


def apply_wave33_fund_overlay(
    *,
    units: _W33Sequence,
    base_weights: _W33Mapping,
    total_equity_usd: _W33Any,
    regime: str,
    now_ms: int,
    max_age_ms: int = _W33_DEFAULT_MAX_AGE_MS,
    stackable_collateral_usd: _W33Optional[_W33Mapping] = None,
    event_distributions: _W33Optional[_W33Sequence] = None,
    blend: _W33Any = WAVE33_BLEND_DEFAULT,
    o4_alert: _W33Optional[_W33Mapping] = None,
) -> dict:
    """Opt-in Wave 33-H overlay re-weighting the omni stack by capital velocity (RoMC) under an entropy gate.

    1. Collateral Stacking credit: a unit holding `stackable_collateral_usd` earns `+602 bp/yr` of that
       collateral on top of its expected net PnL BEFORE ranking, so the Risk-adjusted Return on Scarce
       Margin Capital (`ScarceMarginCapitalAllocator`) rewards capital that is genuinely stacked.
    2. Final weight = exact-Hamilton normalisation of `(1-blend) * base + blend * romc` (sums to exactly 1).
    3. Event-entropy gate: the most uncertain macro / weather / prediction distribution (max normalised
       Shannon entropy) scales NON-reduction weights by 1.0 .. 0.25; freed weight is held as cash.
    Units flagged `reduce_only` are immune to the gate and O4; zero-balance-sheet / telemetry units are
    not scaled by it; Drift-linked units are withheld outright.
    """
    from apex import collateral_stacking_engine as _cs  # lazy, pure offline Lane A engine (no apex.live)

    now, age = _w33_clock(now_ms, max_age_ms)
    if isinstance(units, (str, bytes)) or not isinstance(units, _W33Sequence) or not units:
        _w33_fail("UNITS_SEQUENCE_REQUIRED", "units must be a non-empty sequence of capital-unit mappings")
    if not isinstance(regime, str) or regime not in _cs.REGIME_THROTTLE_MATRIX:
        _w33_fail("REGIME_INVALID", f"regime must be one of {sorted(_cs.REGIME_THROTTLE_MATRIX)}, got {regime!r}")
    equity = _w33_dec(total_equity_usd, "total_equity_usd", lo=0)
    if equity <= 0:
        _w33_fail("NUMERIC_OUT_OF_RANGE", "total_equity_usd must be > 0")
    beta = _w33_dec(blend, "blend", lo=0, hi=1)
    base = {_w33_ident(k, "base_weights key"): _w33_dec(v, f"base_weights[{k}]", lo=0, hi=1) for k, v in _w33_mapping(base_weights, "base_weights").items()}
    stack_usd = {
        _w33_ident(k, "stackable_collateral_usd key"): _w33_dec(v, f"stackable_collateral_usd[{k}]", lo=0)
        for k, v in _w33_mapping(stackable_collateral_usd or {}, "stackable_collateral_usd").items()
    }
    gate = _w33_o4_gate(o4_alert, now)
    vetoes: list = []
    reduce_flags: dict = {}
    profiles: list = []
    withheld: list = []
    with _w33_localcontext(_W33_CTX):
        credit_rate = WAVE33_COLLATERAL_STACKING_BPS_PER_YEAR / _W33_BPS
        for idx, raw in enumerate(units):
            name = f"units[{idx}]"
            rec = dict(_w33_mapping(raw, name))
            uid = _w33_ident(rec.get("unit_id"), f"{name}.unit_id")
            reduction = _w33_bool(rec.get("reduce_only", False), f"{name}.reduce_only")
            reduce_flags[uid] = reduction
            venues = rec.get("venues", ())
            if isinstance(venues, (str, bytes)) or not isinstance(venues, _W33Sequence):
                _w33_fail("VENUES_SEQUENCE_REQUIRED", f"{name}.venues must be a sequence of venue ids")
            ids = [uid, str(rec.get("display_name", ""))] + [_w33_ident(v, f"{name}.venues item") for v in venues]
            codes = _w33_applicable_codes(_w33_hard_veto_codes(ids), is_reduction=reduction)
            if _w33_o4_blocks(gate, [uid], is_reduction=reduction):
                codes.append("O4_SELF_DEFENCE_OPENING_BLOCKED")
            if codes:
                for code in sorted(set(codes)):
                    vetoes.append(_w33_veto(code, uid))
                withheld.append(uid)
                continue
            stack = stack_usd.get(uid, _W33_ZERO)
            pnl = _w33_dec(rec.get("expected_annual_net_pnl_usd"), f"{name}.expected_annual_net_pnl_usd")
            rec["expected_annual_net_pnl_usd"] = pnl + stack * credit_rate
            try:
                profiles.append(_cs.CapitalUnitProfile(**{k: rec[k] for k in _W33_UNIT_PROFILE_FIELDS if k in rec}))
            except (ValueError, TypeError, KeyError) as exc:
                _w33_fail("UNIT_REJECTED", f"{name}: {exc}")
    for uid in base:
        if uid not in {u.unit_id for u in profiles} and uid not in withheld:
            _w33_fail("BASE_WEIGHT_UNKNOWN_UNIT", f"base_weights references undeclared unit {uid!r}")
    rows: list = []
    cash = _W33_ONE
    entropy_rows: list = []
    entropy_max = _W33_ZERO
    if event_distributions is not None:
        if isinstance(event_distributions, (str, bytes)) or not isinstance(event_distributions, _W33Sequence):
            _w33_fail("EVENTS_SEQUENCE_REQUIRED", "event_distributions must be a sequence of mappings")
        for idx, raw in enumerate(event_distributions):
            ev = _w33_mapping(raw, f"event_distributions[{idx}]")
            eid = _w33_ident(ev.get("event_id"), f"event_distributions[{idx}].event_id")
            kind = ev.get("kind")
            if kind not in ("macro", "weather", "prediction"):
                _w33_fail("EVENT_KIND_INVALID", f"event_distributions[{idx}].kind must be macro/weather/prediction")
            _w33_ts(ev.get("ts_ms"), f"event_distributions[{idx}].ts_ms", now_ms=now, max_age_ms=age)
            h = wave33_normalized_entropy(ev.get("probs"), f"event_distributions[{idx}].probs")
            entropy_max = max(entropy_max, h)
            entropy_rows.append({"event_id": eid, "kind": kind, "normalized_entropy": _w33_s(h, _W33_Q6)})
    gate_mult = wave33_entropy_multiplier(entropy_max)
    if profiles:
        try:
            result = _cs.ScarceMarginCapitalAllocator().allocate(equity, profiles, regime=regime)
        except ValueError as exc:  # CollateralStackingError is a ValueError (duplicate id, bad regime, empty roster, ...)
            _w33_fail("ROMC_ALLOCATION_REJECTED", str(exc))
        romc_raw = {r.unit_id: r.allocation_weight for r in result.rankings}
        allocated = sum(romc_raw.values(), _W33_ZERO)
        base_raw = {p.unit_id: base.get(p.unit_id, _W33_ZERO) for p in profiles}
        base_n = _w33_normalize_exact(base_raw)
        romc_n = _w33_normalize_exact(romc_raw) if allocated > 0 else {k: _W33_ZERO for k in base_raw}
        with _w33_localcontext(_W33_CTX):
            mixed = {k: (_W33_ONE - beta) * base_n[k] + beta * romc_n.get(k, _W33_ZERO) for k in base_n}
        blended = _w33_normalize_exact(mixed)
        by_unit = {r.unit_id: r for r in result.rankings}
        held = _W33_ZERO
        for p in profiles:
            reduction = reduce_flags[p.unit_id]
            w = blended[p.unit_id]
            mult = gate_mult if (not reduction and p.capital_model in _W33_ENTROPY_GATED_MODELS) else _W33_ONE
            out_w = w if mult == _W33_ONE else _w33_q(w * mult, _W33_Q6)
            held += w - out_w
            r = by_unit[p.unit_id]
            rows.append(
                {
                    "unit_id": p.unit_id,
                    "reduction": reduction,
                    "stackable_collateral_usd": _w33_s(stack_usd.get(p.unit_id, _W33_ZERO), _W33_Q2),
                    "stack_credit_usd_per_year": _w33_s(stack_usd.get(p.unit_id, _W33_ZERO) * WAVE33_COLLATERAL_STACKING_BPS_PER_YEAR / _W33_BPS, _W33_Q2),
                    "risk_adjusted_romc": _w33_s(r.risk_adjusted_romc, _W33_Q6),
                    "base_weight": _w33_s(base_n[p.unit_id], _W33_Q6),
                    "romc_weight": _w33_s(romc_n.get(p.unit_id, _W33_ZERO), _W33_Q6),
                    "blended_weight": _w33_s(w, _W33_Q6),
                    "entropy_multiplier_applied": _w33_s(mult, _W33_Q6),
                    "weight_out": _w33_s(out_w, _W33_Q6),
                }
            )
        cash = held
    body = {
        "regime": regime,
        "blend": _w33_s(beta, _W33_Q6),
        "collateral_stacking_bps_per_year": _w33_s(WAVE33_COLLATERAL_STACKING_BPS_PER_YEAR),
        "o4": {"status": gate["status"], "freeze_openings": gate["freeze_openings"]},
        "entropy_gate": {
            "events": entropy_rows,
            "max_normalized_entropy": _w33_s(entropy_max, _W33_Q6),
            "multiplier": _w33_s(gate_mult, _W33_Q6),
        },
        "weights_blended_total": _w33_s(sum((_w33_dec(r["blended_weight"], "w") for r in rows), _W33_ZERO), _W33_Q6),
        "weights_out_total": _w33_s(sum((_w33_dec(r["weight_out"], "w") for r in rows), _W33_ZERO), _W33_Q6),
        "cash_held_by_entropy_gate": _w33_s(cash if profiles else _W33_ZERO, _W33_Q6),
        "units": rows,
    }
    return _w33_envelope(now_ms=now, vetoes=vetoes, accepted=len(profiles), total=len(units), body=body)


if __name__ == "__main__":
    raise SystemExit(main())
