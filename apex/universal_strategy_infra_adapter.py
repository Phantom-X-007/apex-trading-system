"""Wave 33-B: Universal Strategy Infrastructure Adapter & Organized Strategy Upgrade Registry.

Pure Lane A, offline / paper-shadow only. Two jobs:

1. **Registry** (``build_universal_strategy_registry(repo_root)``). Reads every Python module
   under the twelve strategy folders (``apex/strategies``, ``alpha``, ``micro``, ``options``,
   ``gold_sar``, ``throne``, ``rates``, ``sessions``, ``liq_desk``, ``meme_desk``,
   ``ground_truth``, ``carry_exec``, plus one level of sub-packages such as
   ``strategies/hl_mm`` and ``throne/strategies``). Files are parsed with :func:`ast.parse`
   only. Nothing is imported or executed, symlinks and oversized files are skipped, and no
   path outside the repo is followed. Each module gets a plain-English row: what it trades,
   who the counterparty is, its desk (one of the 10 Master Strategy desks), its venues (from
   the Wave 32-B 15-venue matrix, Drift hard-blocked), asset class, lifecycle status, pod
   modes, and the 9-flag infrastructure upgrade map.

2. **Universal runtime wrapper** (``UpgradedStrategyPodWrapper`` /
   ``apply_universal_infra_to_signal``). Takes any legacy or modern strategy's raw target
   ``(symbol, raw_weight, expected_edge_bps, price, atr_pct, venue)`` and applies the nine
   Wave 26-32 upgrades in exact ``Decimal``:

   1. ``atr4x_stop``: adaptive 4x ATR(20) stop distance, clamped to ``[5%, 60%]``
      (``apex/stop_throttle_study.py`` pre-registered winner).
   2. ``regime_throttle_ma200_r2``: BTC below MA200 or R2 box stress ``>= 100 bp`` gives
      0.50x; both, or box stress ``>= 130 bp``, gives 0.25x.
   3. ``bocpd_conformal_sizing``: BOCPD changepoint attenuation times conformal
      uncertainty sizing, clamped to ``[0.15, 1.00]``.
   4. ``hl_cancel_priority_alo_gate``: maker (ALO) cost only when HL cancel-priority RTT is
      ``<= 40 ms`` and VPIN is not toxic; HIP-3 Growth Mode 90% fee cut; any opening whose
      expected edge does not beat the round-trip cost is refused.
   5. ``safety_veto_o4_drift_kamino``: O4 manipulation self-defence, Drift hard-block,
      Kamino / unverified ``0 bp`` flash-fee refusal, MT5 live hard-block, Hard Line 1
      tactic refusal and the closed-failed family block.
   6. ``center_book_crossing_ready``: internal crossing tag in ``STACKED_FEDERATED`` mode,
      isolated ticket in ``STANDALONE`` mode.
   7. ``multi_venue_15_router``: the venue must be one of the 15 matrix venues.
   8. ``rust_hot_path_linked``: ticket carries the Wave 32-C kernel ids for its venue, or
      the explicit exact-Decimal Python reference path when no Rust kernel covers the
      venue (counted separately, never claimed as Rust).
   9. ``causal_prefix_sha256_ready``: every ticket is a pure function of inputs at or
      before ``now_ms``; ``prove_universal_adapter_causality`` proves it with a
      lookahead-shuffle prefix test and a leaky negative control.

   Risk reductions are **never** blocked or attenuated: ``FLATTEN`` goes to zero,
   ``HALT`` / ``REDUCE_ONLY`` / ``reduce_only=True`` clamp the target to a pure
   reduction, and a purely risk-reducing target passes untouched under any telemetry.
   Only risk-adding increments are scaled or refused; fail-closed rejections keep the
   reducing part of the request.

Honesty rules in this module
----------------------------
- Lifecycle status comes from the repo's own recorded verdicts (``docs/HL_EDGE.md``
  142-151, ``docs/research/{stopgrid,gold_sar,mm}/REPORT.md``, ``docs/THRONE_AUDIT.md``).
  A failed study is ``CLOSED_FAILED_ARCHIVED`` and is never re-scored here.
- ``LIVE_CAPABLE_CORE`` modules (live-reachable alpha sleeves, the Lane B carry executor)
  are only *catalogued*. The wrapper covers them as a shadow twin; their live path is
  untouched and owned by Lane B.
- A native hook is reported only where the module's own source carries the marker.
  Everything else is covered by the wrapper and says so (``infra_upgrade_sources``).

Invariants: ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``, zero
``apex.live`` imports, zero network I/O, zero wall-clock reads (explicit ``now_ms``),
zero order submission, zero key handling. ``float``, ``bool``-as-number, ``None``,
``NaN``, ``Inf``, stale and future telemetry fail closed. The snapshot
(``schema = "apex.universal_strategy_registry.v1"``) is viewer-safe (no floats,
secrets, URLs, host paths or raw wallets) and sealed with ``snapshot_sha256``.

CLI:
  python -m apex.universal_strategy_infra_adapter --json
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import hmac
import json
import random
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import (
    ROUND_DOWN,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from pathlib import Path
from types import MappingProxyType
from typing import Any

from apex.cross_exchange_edge_loophole_matrix import (
    EXCHANGE_REFERENCE_MATRIX,
    HL_HIP3_GROWTH_MAKER_BP,
    HL_HIP3_GROWTH_TAKER_BP,
    HL_HIP3_STANDARD_MAKER_BP,
    HL_HIP3_STANDARD_TAKER_BP,
    VENUE_IDS,
    is_hard_blocked_venue,
)

# ---------------------------------------------------------------------------
# Constitutional constants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
# Wave 53 Owner Directive (2026-12-02): strictly 2 modes — PAPER ($0) + LIVE MAINNET ($15-$50/order micro-canary -> full);
# zero testnet detours; IC Markets MT5 authorized for real live money (all 7 rails ship disarmed by default).
EXECUTION_MODES: tuple[str, ...] = ("PAPER", "LIVE_MAINNET")
TESTNET_RETIRED: bool = True
MT5_LIVE_AUTHORIZED: bool = True
MICRO_CANARY_DEFAULT_USD: str = "25.00"
MICRO_CANARY_MAX_USD: str = "50.00"
SCHEMA: str = "apex.universal_strategy_registry.v1"
CONTROL_CENTER_TARGET_VERSION: str = "21.14.0"
WAVE: str = "33-B"
SAMPLE_NOW_MS: int = 1_796_000_000_000  # 2026-11-30T00:53:20Z

_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)
_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_HUNDRED = _D("100")
_Q2 = _D("0.01")
_Q4 = _D("0.0001")
_Q8 = _D("0.00000001")
_MAX_ABS = _D("1e18")
_MAX_EPOCH_MS: int = 253_402_300_799_999

# ---------------------------------------------------------------------------
# Desks, venues, asset classes, statuses
# ---------------------------------------------------------------------------

DESK_TREND = "TREND"
DESK_CARRY = "CARRY"
DESK_FADE_SHOCKS = "FADE_SHOCKS"
DESK_MEME = "MEME"
DESK_LIQ_ORACLE = "LIQUIDATION_ORACLE"
DESK_RATE = "RATE"
DESK_GROUND_TRUTH = "GROUND_TRUTH"
DESK_SESSION = "SESSION"
DESK_PREDICTION = "PREDICTION_MARKETS"
DESK_FLOW = "FLOW_DISTRESS"

MASTER_DESKS: Mapping[str, str] = MappingProxyType({
    DESK_TREND: "Trend",
    DESK_CARRY: "Carry",
    DESK_FADE_SHOCKS: "Fade and Shocks",
    DESK_MEME: "Meme",
    DESK_LIQ_ORACLE: "Liquidation and Oracle",
    DESK_RATE: "Rate",
    DESK_GROUND_TRUTH: "Ground-Truth",
    DESK_SESSION: "Session",
    DESK_PREDICTION: "Prediction Markets",
    DESK_FLOW: "Flow and Distress",
})
DESK_IDS: tuple[str, ...] = tuple(MASTER_DESKS)

# The 15 venues of the Wave 32-B global matrix (imported, never re-declared).
GLOBAL_VENUE_IDS: tuple[str, ...] = tuple(VENUE_IDS)
HARD_BLOCKED_VENUE_LABEL: str = "drift"

AC_CRYPTO_PERP = "CRYPTO_PERPS"
AC_CRYPTO_SPOT = "CRYPTO_SPOT"
AC_BASIS = "CRYPTO_SPOT_PERP_BASIS"
AC_FUTURES_TERM = "CRYPTO_DATED_FUTURES"
AC_OPTIONS = "CRYPTO_OPTIONS"
AC_HIP3 = "HIP3_TRADFI_PERPS"
AC_DEFI = "DEFI_ONCHAIN"
AC_MEME = "MEME_TOKENS"
AC_PRED = "PREDICTION_CONTRACTS"
AC_FX_CFD = "FX_METALS_INDEX_CFD"
AC_RATES = "USD_RATES_BOX_FINANCING"
AC_STABLE = "STABLECOINS_LST"
AC_MULTI = "MULTI_ASSET"
VALID_ASSET_CLASSES: frozenset[str] = frozenset({
    AC_CRYPTO_PERP, AC_CRYPTO_SPOT, AC_BASIS, AC_FUTURES_TERM, AC_OPTIONS, AC_HIP3,
    AC_DEFI, AC_MEME, AC_PRED, AC_FX_CFD, AC_RATES, AC_STABLE, AC_MULTI,
})

STATUS_LIVE_CORE = "LIVE_CAPABLE_CORE"
STATUS_PAPER_SLEEVE = "ACTIVE_PAPER_SLEEVE"
STATUS_NATIVE = "UPGRADED_NATIVE_HOOK"
STATUS_WRAPPER = "UPGRADED_VIA_UNIVERSAL_WRAPPER"
STATUS_CLOSED = "CLOSED_FAILED_ARCHIVED"
STATUS_HELPER = "SUPPORT_HELPER"
LIFECYCLE_STATUSES: tuple[str, ...] = (
    STATUS_LIVE_CORE, STATUS_PAPER_SLEEVE, STATUS_NATIVE, STATUS_WRAPPER, STATUS_CLOSED, STATUS_HELPER,
)
ACTIVE_STATUSES: frozenset[str] = frozenset({STATUS_LIVE_CORE, STATUS_PAPER_SLEEVE, STATUS_NATIVE, STATUS_WRAPPER})
_AUTO = "AUTO_UPGRADE"  # catalog sentinel: resolved to NATIVE or WRAPPER from the module's own source

POD_STANDALONE = "STANDALONE"
POD_STACKED = "STACKED_FEDERATED"
POD_MODES: tuple[str, ...] = (POD_STANDALONE, POD_STACKED)

LANE_A = "LANE_A_OFFLINE"
LANE_B = "LANE_B_LIVE_PATH"
LANE_LIVE_REACHABLE = "LIVE_REACHABLE_ALLOWLIST"

# Scan scope
SCAN_DIRS: tuple[str, ...] = (
    "strategies", "alpha", "micro", "options", "gold_sar", "throne", "rates",
    "sessions", "liq_desk", "meme_desk", "ground_truth", "carry_exec",
)
_MAX_SOURCE_BYTES: int = 4 * 1024 * 1024
LANE_B_SCAN_PREFIXES: tuple[str, ...] = ("carry_exec/",)
# Reviewed live-reachable sleeves (tests/test_live_reachability.py OFFLINE_PREFIX_ALLOWLIST).
LIVE_REACHABLE_ALPHA: frozenset[str] = frozenset({
    "alpha/base", "alpha/asia_breakout", "alpha/trend_vt", "alpha/frama_regime", "alpha/fast_hull", "alpha/smc",
})

# ---------------------------------------------------------------------------
# Wave 51-4: Declarative 7-Rail Live Venue Catalog & 2-Part Readiness Binding
# (Pure Lane A metadata ONLY — zero `apex.live` imports; every rail ships DISARMED)
# ---------------------------------------------------------------------------

LIVE_RAIL_HL_UNIVERSAL = "HL_UNIVERSAL_PERP_HIP3"
LIVE_RAIL_MEV_FLASHLOAN = "ZERO_CAP_MEV_FLASHLOAN_11BOTS"
LIVE_RAIL_CEX_MULTI_VENUE = "CEX_MULTI_VENUE_PERP_SPOT"
LIVE_RAIL_MT5_GOLD_FX = "MT5_GOLD_FX_BRIDGE"
LIVE_RAIL_DERIBIT_OPTIONS = "DERIBIT_OPTIONS_VOL_SURFACE"
LIVE_RAIL_PREDICTION_WEATHER = "PREDICTION_MARKETS_WEATHER"
LIVE_RAIL_DEFI_CLMM_YIELD = "DEFI_YIELD_ACTIVE_CLMM_LP"

LIVE_RAIL_STATUS_BUILT_DISARMED = "LIVE_RAIL_BUILT_DISARMED"
LIVE_RAIL_STATUS_HELPER_ONLY = "HELPER_ONLY"
LIVE_RAIL_STATUS_RETIRED_PERMANENTLY = "RETIRED_PERMANENTLY"
VALID_LIVE_RAIL_STATUSES: tuple[str, ...] = (
    LIVE_RAIL_STATUS_BUILT_DISARMED,
    LIVE_RAIL_STATUS_HELPER_ONLY,
    LIVE_RAIL_STATUS_RETIRED_PERMANENTLY,
)

QUANT_PROOF_PROVEN_READY = "PROVEN_READY_FOR_OWNER_ARMING"
QUANT_PROOF_COLLECTING = "COLLECTING_FORWARD_PROOF"
QUANT_PROOF_RETIRED_FAILED = "RETIRED_FAILED_PROOF"
QUANT_PROOF_HELPER_NA = "NOT_APPLICABLE_HELPER"
VALID_QUANT_PROOF_GATES: tuple[str, ...] = (
    QUANT_PROOF_PROVEN_READY,
    QUANT_PROOF_COLLECTING,
    QUANT_PROOF_RETIRED_FAILED,
    QUANT_PROOF_HELPER_NA,
)

ARMING_STATE_DISARMED = "DISARMED_BY_DEFAULT"


def display_venue_tag(venue_id: str) -> str:
    """Display tag for venues (maps legacy matrix id ``icmarkets_mt5_demo`` to live ``icmarkets_mt5``)."""
    v = str(venue_id or "").strip()
    return "icmarkets_mt5" if v == "icmarkets_mt5_demo" else v


@dataclass(frozen=True)
class LiveExecutionRailSpec:
    """Declarative metadata for one Lane B live execution rail (never imported here)."""

    rail_index: int
    rail_id: str
    module_path: str
    arming_env: str
    default_arming_value: str
    arming_state: str
    venues: tuple[str, ...]
    description: str

    def to_dict(self) -> dict[str, Any]:
        disp_venues = [display_venue_tag(v) for v in self.venues]
        return {
            "rail_index": self.rail_index,
            "rail_id": self.rail_id,
            "target_live_rail_module": self.module_path,
            "target_arming_env": self.arming_env,
            "default_arming_value": self.default_arming_value,
            "default_arming_assignment": f"{self.arming_env}={self.default_arming_value}",
            "arming_state": self.arming_state,
            "live_rail_status": LIVE_RAIL_STATUS_BUILT_DISARMED,
            "lane": LANE_B,
            "venues": list(self.venues),
            "display_venues": disp_venues,
            "venue_display_label": (
                "IC Markets MT5 (Live Real · Disarmed)"
                if self.rail_id == LIVE_RAIL_MT5_GOLD_FX
                else ", ".join(disp_venues)
            ),
            "description": self.description,
        }


LIVE_EXECUTION_RAILS: tuple[LiveExecutionRailSpec, ...] = (
    LiveExecutionRailSpec(
        rail_index=1,
        rail_id=LIVE_RAIL_HL_UNIVERSAL,
        module_path="apex/live/hl_universal_router.py",
        arming_env="APEX_HL_UNIVERSAL_LIVE_ARMED",
        default_arming_value="0",
        arming_state=ARMING_STATE_DISARMED,
        venues=("hyperliquid",),
        description="Hyperliquid core perps, spot, HIP-3 TradFi perps, HLP/TWAP, cascade, session, and macro execution rail.",
    ),
    LiveExecutionRailSpec(
        rail_index=2,
        rail_id=LIVE_RAIL_MEV_FLASHLOAN,
        module_path="apex/live/flashloan_mev_coordinator.py",
        arming_env="APEX_FLASHLOAN_MEV_LIVE_ARMED",
        default_arming_value="0",
        arming_state=ARMING_STATE_DISARMED,
        venues=("hyperevm", "solana_defi_jito", "ethereum_l2_evm", "sui_defi"),
        description="Zero-capital 11-bot flashloan, HyperLend/DeFi liquidation keeper, Jito atomic arb, bridge arb, and meme Jito rail.",
    ),
    LiveExecutionRailSpec(
        rail_index=3,
        rail_id=LIVE_RAIL_CEX_MULTI_VENUE,
        module_path="apex/live/cex_multi_venue_exec.py",
        arming_env="APEX_CEX_MULTI_VENUE_LIVE_ARMED",
        default_arming_value="0",
        arming_state=ARMING_STATE_DISARMED,
        venues=("binance", "bybit", "okx", "coinbase", "upbit"),
        description="Synchronized multi-venue CEX perp/spot/basis/funding carry, lead-lag, and maker-rebate execution rail.",
    ),
    LiveExecutionRailSpec(
        rail_index=4,
        rail_id=LIVE_RAIL_MT5_GOLD_FX,
        module_path="apex/live/mt5_gold_fx_exec.py",
        arming_env="APEX_MT5_LIVE_ARMED",
        default_arming_value="0",
        arming_state=ARMING_STATE_DISARMED,
        venues=("icmarkets_mt5_demo",),
        description="IC Markets MT5 Gold, FX, commodities, and index CFD bridge (live real-money authorized under 2026-12-02 owner directive; disarmed by default; PAPER -> $15-$50 micro-canary -> LIVE MAINNET).",
    ),
    LiveExecutionRailSpec(
        rail_index=5,
        rail_id=LIVE_RAIL_DERIBIT_OPTIONS,
        module_path="apex/live/deribit_options_exec.py",
        arming_env="APEX_DERIBIT_LIVE_ARMED",
        default_arming_value="0",
        arming_state=ARMING_STATE_DISARMED,
        venues=("deribit", "ibkr"),
        description="Deribit options volatility surface, skew/VRP, parity/box spreads, gamma scalping, and funding-funded tail-hedge rail.",
    ),
    LiveExecutionRailSpec(
        rail_index=6,
        rail_id=LIVE_RAIL_PREDICTION_WEATHER,
        module_path="apex/live/prediction_markets_exec.py",
        arming_env="APEX_PREDICTION_LIVE_ARMED",
        default_arming_value="0",
        arming_state=ARMING_STATE_DISARMED,
        venues=("polymarket_kalshi",),
        description="Polymarket, Kalshi, and Hyperliquid outcome-contract Dutch-book parity and weather prediction rail.",
    ),
    LiveExecutionRailSpec(
        rail_index=7,
        rail_id=LIVE_RAIL_DEFI_CLMM_YIELD,
        module_path="apex/live/defi_yield_clmm_exec.py",
        arming_env="APEX_DEFI_CLMM_LIVE_ARMED",
        default_arming_value="0",
        arming_state=ARMING_STATE_DISARMED,
        venues=("collateral_yield_rails", "ethereum_l2_evm", "hyperevm", "solana_defi_jito"),
        description="Delta-hedged active CLMM/DLMM LP, LST/LRT and stablecoin peg-yield arbitrage, funding-swap yield, and RFQ intent solver rail.",
    ),
)

LIVE_RAIL_IDS: tuple[str, ...] = tuple(r.rail_id for r in LIVE_EXECUTION_RAILS)
LIVE_RAIL_BY_ID: Mapping[str, LiveExecutionRailSpec] = MappingProxyType({r.rail_id: r for r in LIVE_EXECUTION_RAILS})

# Explicit curated binding for every active strategy across all 10 desks (100% coverage of all 7 rails).
CURATED_STRATEGY_LIVE_RAIL_MAP: Mapping[str, str] = MappingProxyType({
    # Rail 1: HL_UNIVERSAL_PERP_HIP3 (Hyperliquid core perps, HIP-3 xyz: TradFi, HLP/TWAP, cascade, session, macro)
    "alpha.frama_regime": LIVE_RAIL_HL_UNIVERSAL,
    "alpha.intraday_breadth_engine": LIVE_RAIL_HL_UNIVERSAL,
    "alpha.liquidation_cascade_rebound": LIVE_RAIL_HL_UNIVERSAL,
    "alpha.smc": LIVE_RAIL_HL_UNIVERSAL,
    "alpha.trend_vt": LIVE_RAIL_HL_UNIVERSAL,
    "ground_truth.g1_g3_public_recorders": LIVE_RAIL_HL_UNIVERSAL,
    "ground_truth.thermal_and_onchain": LIVE_RAIL_HL_UNIVERSAL,
    "liq_desk.cascade_and_radar": LIVE_RAIL_HL_UNIVERSAL,
    "liq_desk.o2_o4_cascade_and_radar": LIVE_RAIL_HL_UNIVERSAL,
    "micro.hawkes_contagion_engine": LIVE_RAIL_HL_UNIVERSAL,
    "micro.mm": LIVE_RAIL_HL_UNIVERSAL,
    "micro.orderbook_microprice_alpha": LIVE_RAIL_HL_UNIVERSAL,
    "sessions.session_desk": LIVE_RAIL_HL_UNIVERSAL,
    "strategies.builder_markets_super_engine": LIVE_RAIL_HL_UNIVERSAL,
    "strategies.crypto_factor_model": LIVE_RAIL_HL_UNIVERSAL,
    "strategies.event_structural_alpha": LIVE_RAIL_HL_UNIVERSAL,
    "strategies.execution_revival_challenger": LIVE_RAIL_HL_UNIVERSAL,
    "strategies.hip3_weekend_gap_arb": LIVE_RAIL_HL_UNIVERSAL,
    "strategies.hlp_liquidation_oi_flow_alpha": LIVE_RAIL_HL_UNIVERSAL,
    "strategies.index_rebalance_xyz": LIVE_RAIL_HL_UNIVERSAL,
    "strategies.kalman_ecosystem_pairs_alpha": LIVE_RAIL_HL_UNIVERSAL,
    "strategies.l2_depth_maker_mm_super_engine": LIVE_RAIL_HL_UNIVERSAL,
    "strategies.liquidation_cascade": LIVE_RAIL_HL_UNIVERSAL,
    "strategies.macro_cross_asset_alpha": LIVE_RAIL_HL_UNIVERSAL,
    "strategies.microstructure_alpha": LIVE_RAIL_HL_UNIVERSAL,
    "strategies.oracle_index_mark_arb": LIVE_RAIL_HL_UNIVERSAL,
    "strategies.shock_seasonality_whale_twap_engine": LIVE_RAIL_HL_UNIVERSAL,
    "strategies.stat_arb_pca": LIVE_RAIL_HL_UNIVERSAL,
    "strategies.twap_metaorder": LIVE_RAIL_HL_UNIVERSAL,
    "strategies.w49_14c_closure_suite": LIVE_RAIL_HL_UNIVERSAL,
    "strategies.whale_vault_flow_alpha": LIVE_RAIL_HL_UNIVERSAL,
    # Rail 2: ZERO_CAP_MEV_FLASHLOAN_11BOTS (Zero-cap flashloan, HyperEVM/Solana/EVM/Sui arb, liquidators, meme Jito)
    "liq_desk.o1_liquidator_shadow": LIVE_RAIL_MEV_FLASHLOAN,
    "liq_desk.o3_oracle_lag_analyzer": LIVE_RAIL_MEV_FLASHLOAN,
    "meme_desk.copy_grad_rot": LIVE_RAIL_MEV_FLASHLOAN,
    "meme_desk.deployer_graph": LIVE_RAIL_MEV_FLASHLOAN,
    "meme_desk.m7_m10_expansion_engine": LIVE_RAIL_MEV_FLASHLOAN,
    "meme_desk.meme_desk_suite": LIVE_RAIL_MEV_FLASHLOAN,
    "meme_desk.sniper_engine": LIVE_RAIL_MEV_FLASHLOAN,
    "strategies.cross_chain_bridge_arb": LIVE_RAIL_MEV_FLASHLOAN,
    "strategies.defi_liquidation_keeper": LIVE_RAIL_MEV_FLASHLOAN,
    "strategies.flashloan_arb": LIVE_RAIL_MEV_FLASHLOAN,
    "strategies.flashloan_master_engine": LIVE_RAIL_MEV_FLASHLOAN,
    "strategies.hyperevm_arb": LIVE_RAIL_MEV_FLASHLOAN,
    "strategies.solana_atomic_arb": LIVE_RAIL_MEV_FLASHLOAN,
    # Rail 3: CEX_MULTI_VENUE_PERP_SPOT (Binance/Bybit/OKX multi-venue carry, basis, funding, lead-lag, maker rebates)
    "alpha.basis_term_structure_alpha": LIVE_RAIL_CEX_MULTI_VENUE,
    "carry_exec.engine": LIVE_RAIL_CEX_MULTI_VENUE,
    "micro.maker_rebate_queue_engine": LIVE_RAIL_CEX_MULTI_VENUE,
    "strategies.basis_term_structure": LIVE_RAIL_CEX_MULTI_VENUE,
    "strategies.cross_venue_arb": LIVE_RAIL_CEX_MULTI_VENUE,
    "strategies.funding_mechanics": LIVE_RAIL_CEX_MULTI_VENUE,
    "strategies.lead_lag_micro_alpha": LIVE_RAIL_CEX_MULTI_VENUE,
    "strategies.meme_listing_unlock_alpha": LIVE_RAIL_CEX_MULTI_VENUE,
    "strategies.spot_basis_notices_delist_alpha": LIVE_RAIL_CEX_MULTI_VENUE,
    # Rail 4: MT5_GOLD_FX_BRIDGE (IC Markets MT5 Gold / FX / Commodities CFD bridge)
    "alpha.asia_breakout": LIVE_RAIL_MT5_GOLD_FX,
    "alpha.fast_hull": LIVE_RAIL_MT5_GOLD_FX,
    "strategies.founder_chassis_gold_stable_arb_engine": LIVE_RAIL_MT5_GOLD_FX,
    "strategies.mt5_macro_fx_commodities_engine": LIVE_RAIL_MT5_GOLD_FX,
    # Rail 5: DERIBIT_OPTIONS_VOL_SURFACE (Deribit options vol surface, VRP, parity, box-spread rates, tail hedge)
    "options.vol_surface_tail_hedge": LIVE_RAIL_DERIBIT_OPTIONS,
    "rates.usd_rate_map": LIVE_RAIL_DERIBIT_OPTIONS,
    "strategies.gamma_scalp_funding_arb": LIVE_RAIL_DERIBIT_OPTIONS,
    "strategies.onchain_defi_vrp_events_engine": LIVE_RAIL_DERIBIT_OPTIONS,
    "strategies.options_vol_surface": LIVE_RAIL_DERIBIT_OPTIONS,
    "strategies.rough_vol_variance_arb": LIVE_RAIL_DERIBIT_OPTIONS,
    "strategies.synthetic_parity_arb": LIVE_RAIL_DERIBIT_OPTIONS,
    "strategies.vol_dispersion_rv": LIVE_RAIL_DERIBIT_OPTIONS,
    "strategies.vol_tail_overlay": LIVE_RAIL_DERIBIT_OPTIONS,
    # Rail 6: PREDICTION_MARKETS_WEATHER (Polymarket / Kalshi / HL outcome & weather markets)
    "strategies.prediction_market_arb": LIVE_RAIL_PREDICTION_WEATHER,
    "strategies.prediction_outcome_super_engine": LIVE_RAIL_PREDICTION_WEATHER,
    # Rail 7: DEFI_YIELD_ACTIVE_CLMM_LP (Active CLMM LP, LST/stablecoin peg-yield, implied funding swap, RFQ solver)
    "alpha.lst_peg_yield_arb": LIVE_RAIL_DEFI_CLMM_YIELD,
    "strategies.clmm_active_lp_engine": LIVE_RAIL_DEFI_CLMM_YIELD,
    "strategies.implied_funding_swap_arb": LIVE_RAIL_DEFI_CLMM_YIELD,
    "strategies.intent_rfq_solver": LIVE_RAIL_DEFI_CLMM_YIELD,
    "strategies.peg_and_yield_arb": LIVE_RAIL_DEFI_CLMM_YIELD,
})

# Strictly conservative, honest quant proof set (Wave 57 research-integrity-02):
# killed/unregistered/helper IDs (`alpha.frama_regime`, `alpha.asia_breakout`,
# `carry_exec.ws_book_cache`, `strategies.hip3_weekend_gap_arb`) are excluded;
# only verified live-core / sealed-kit / runbook-verified active sleeves report
# PROVEN_READY_FOR_OWNER_ARMING, while all other active sleeves report COLLECTING_FORWARD_PROOF.
PROVEN_READY_STRATEGY_IDS: frozenset[str] = frozenset({
    "alpha.fast_hull",
    "alpha.trend_vt",
    "carry_exec.engine",
    "strategies.cross_venue_arb",
    "strategies.defi_liquidation_keeper",
    "strategies.flashloan_arb",
    "strategies.hyperevm_arb",
})


def _infer_live_rail_id(
    *,
    strategy_id: str,
    desk: str,
    primary_venues: Sequence[str],
    asset_class: str,
) -> str:
    """Deterministically bind any active strategy (curated or AST-discovered) to one of the 7 Lane B live rails."""
    curated = CURATED_STRATEGY_LIVE_RAIL_MAP.get(strategy_id)
    if curated is not None:
        return curated
    venue_set = frozenset(primary_venues)
    first_venue = primary_venues[0] if primary_venues else ""
    if asset_class == AC_PRED or desk == DESK_PREDICTION or "polymarket_kalshi" in venue_set:
        return LIVE_RAIL_PREDICTION_WEATHER
    if asset_class in (AC_OPTIONS, AC_RATES) or desk == DESK_RATE or "deribit" in venue_set:
        return LIVE_RAIL_DERIBIT_OPTIONS
    if asset_class == AC_FX_CFD or first_venue == "icmarkets_mt5_demo":
        return LIVE_RAIL_MT5_GOLD_FX
    if asset_class == AC_STABLE or "collateral_yield_rails" in venue_set:
        return LIVE_RAIL_DEFI_CLMM_YIELD
    if (
        asset_class in (AC_DEFI, AC_MEME)
        or desk == DESK_MEME
        or first_venue in ("hyperevm", "solana_defi_jito", "ethereum_l2_evm", "sui_defi")
    ):
        return LIVE_RAIL_MEV_FLASHLOAN
    if (
        asset_class in (AC_BASIS, AC_FUTURES_TERM, AC_CRYPTO_SPOT)
        or first_venue in ("binance", "bybit", "okx", "coinbase", "upbit")
    ):
        return LIVE_RAIL_CEX_MULTI_VENUE
    return LIVE_RAIL_HL_UNIVERSAL


def resolve_strategy_live_rail_binding(
    *,
    strategy_id: str,
    lifecycle_status: str,
    desk: str,
    primary_venues: Sequence[str],
    asset_class: str,
) -> dict[str, Any]:
    """Return the honest 2-part live-rail readiness & quant-proof binding for one registry module."""
    if lifecycle_status == STATUS_CLOSED or strategy_id in CLOSED_STRATEGY_IDS:
        return {
            "target_live_rail_id": None,
            "target_live_rail_module": None,
            "target_arming_env": None,
            "live_rail_status": LIVE_RAIL_STATUS_RETIRED_PERMANENTLY,
            "quant_proof_gate": QUANT_PROOF_RETIRED_FAILED,
            "arming_state": ARMING_STATE_DISARMED,
        }
    if lifecycle_status == STATUS_HELPER or lifecycle_status not in ACTIVE_STATUSES:
        return {
            "target_live_rail_id": None,
            "target_live_rail_module": None,
            "target_arming_env": None,
            "live_rail_status": LIVE_RAIL_STATUS_HELPER_ONLY,
            "quant_proof_gate": QUANT_PROOF_HELPER_NA,
            "arming_state": ARMING_STATE_DISARMED,
        }
    rail_id = _infer_live_rail_id(
        strategy_id=strategy_id,
        desk=desk,
        primary_venues=primary_venues,
        asset_class=asset_class,
    )
    rail = LIVE_RAIL_BY_ID[rail_id]
    gate = QUANT_PROOF_PROVEN_READY if strategy_id in PROVEN_READY_STRATEGY_IDS else QUANT_PROOF_COLLECTING
    return {
        "target_live_rail_id": rail.rail_id,
        "target_live_rail_module": rail.module_path,
        "target_arming_env": rail.arming_env,
        "live_rail_status": LIVE_RAIL_STATUS_BUILT_DISARMED,
        "quant_proof_gate": gate,
        "arming_state": ARMING_STATE_DISARMED,
    }

# ---------------------------------------------------------------------------
# The nine Wave 26-32 infrastructure upgrades
# ---------------------------------------------------------------------------

UPG_ATR4X = "atr4x_stop"
UPG_REGIME = "regime_throttle_ma200_r2"
UPG_BOCPD = "bocpd_conformal_sizing"
UPG_ALO = "hl_cancel_priority_alo_gate"
UPG_VETO = "safety_veto_o4_drift_kamino"
UPG_CENTER = "center_book_crossing_ready"
UPG_ROUTER = "multi_venue_15_router"
UPG_RUST = "rust_hot_path_linked"
UPG_CAUSAL = "causal_prefix_sha256_ready"
UPGRADE_FLAGS: tuple[str, ...] = (
    UPG_ATR4X, UPG_REGIME, UPG_BOCPD, UPG_ALO, UPG_VETO, UPG_CENTER, UPG_ROUTER, UPG_RUST, UPG_CAUSAL,
)

SRC_NATIVE = "NATIVE_HOOK"
SRC_WRAPPER = "UNIVERSAL_WRAPPER"
SRC_NA = "NOT_APPLICABLE"
NATIVE_HOOK_MIN_FLAGS: int = 3

# Markers searched in a module's own identifiers and string constants. Markers shorter
# than five characters must match a whole word; longer ones may match inside a word.
NATIVE_HOOK_MARKERS: Mapping[str, tuple[str, ...]] = MappingProxyType({
    UPG_ATR4X: ("atr4x", "atr_4x", "atr_mult_4x", "4x atr", "4.0x atr", "atr_stop_mult"),
    UPG_REGIME: ("ma200", "box_stress", "box-stress", "regime_throttle"),
    UPG_BOCPD: ("bocpd", "conformal", "changepoint"),
    UPG_ALO: ("cancel_priority", "cancel-priority", "post_only", "post-only", "vpin", "growth_mode", "growth mode", "alo"),
    UPG_VETO: (
        "self_defence", "self_defense", "hard_blocked", "hard_block", "drift_program", "manipulation_radar",
        "kamino_zero", "zero_flash_fee", "o4",
    ),
    UPG_CENTER: ("center_book", "centre_book", "central_book", "center book", "central-book", "internal_netting", "internal_crossing"),
    UPG_ROUTER: ("smart_order_router", "multi_venue", "venue_router", "15-venue", "venue_ids"),
    UPG_RUST: ("rust", "apex_core", "pyo3", "core_bridge"),
    UPG_CAUSAL: ("prefix_sha256", "prove_causality", "lookahead_shuffle", "causality_proof", "prove_causal"),
})

# Strictly additive Wave 33 native overlay AST markers (module-level constants and functions).
WAVE33_OVERLAY_CONSTANTS: tuple[str, ...] = (
    "WAVE33_INFRA_UPGRADED",
    "WAVE33_DESK_FUSED",
    "WAVE33_FUND_UPGRADED",
)
WAVE33_OVERLAY_FUNCTIONS: tuple[str, ...] = (
    "apply_wave33_infra_overlay",
    "apply_wave33_desk_fusion",
    "apply_wave33_fund_overlay",
)

# Wave 32-C 13-kernel Rust hot-path registry (apex/app/data.py _FLEET_ALL_RUST_KERNELS).
RUST_KERNEL_IDS: tuple[str, ...] = (
    "meme_shield", "jito_ev", "hl_alo",
    "solana_clmm_quote", "solana_dlmm_quote", "solana_cpmm_quote", "solana_cycle_prescreen", "solana_cycle_borrow",
    "mc_evm_v3_v4", "mc_curve_stableswap", "mc_woofi_pmm", "mc_sui_deepbook_clob", "mc_cycle_borrow",
)
VENUE_RUST_KERNELS: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "hyperliquid": ("hl_alo",),
    "solana_defi_jito": (
        "jito_ev", "solana_clmm_quote", "solana_dlmm_quote", "solana_cpmm_quote",
        "solana_cycle_prescreen", "solana_cycle_borrow",
    ),
    "ethereum_l2_evm": ("mc_evm_v3_v4", "mc_curve_stableswap", "mc_woofi_pmm", "mc_cycle_borrow"),
    "hyperevm": ("mc_evm_v3_v4", "mc_cycle_borrow"),
    "sui_defi": ("mc_sui_deepbook_clob", "mc_cycle_borrow"),
})
# Wave 52-5: Additive module-level Rust-kernel bindings for strategies whose own AST
# declares compiled apex_core / apex.core_bridge fast-paths with startup parity verification
# and bit-exact Python fallbacks (every ID is strictly a member of RUST_KERNEL_IDS).
STRATEGY_RUST_KERNELS: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "strategies/mt5_macro_fx_commodities_engine": ("hl_alo", "jito_ev"),
    "strategies/options_vol_surface": ("hl_alo", "jito_ev"),
    "strategies/rough_vol_variance_arb": ("hl_alo", "jito_ev"),
    "strategies/synthetic_parity_arb": ("hl_alo", "jito_ev", "mc_sui_deepbook_clob"),
})
PYTHON_REFERENCE_PATH = "PYTHON_DECIMAL_REFERENCE"

# ---------------------------------------------------------------------------
# Wrapper policy constants (aligned with stop_throttle_study, composable runtime, W32-B matrix)
# ---------------------------------------------------------------------------

ATR_STOP_MULT: Decimal = _D("4.0")
MIN_ATR_STOP_PCT: Decimal = _D("0.05")
MAX_ATR_STOP_PCT: Decimal = _D("0.60")
REGIME_NORMAL_MULT: Decimal = _D("1.00")
REGIME_STRESS_MULT: Decimal = _D("0.50")
REGIME_CRISIS_MULT: Decimal = _D("0.25")
BOX_STRESS_CUT_BP: Decimal = _D("100")
BOX_STRESS_CRISIS_BP: Decimal = _D("130")
BOCPD_SHOCK_ATTENUATION: Decimal = _D("0.85")
SIZE_MULT_FLOOR: Decimal = _D("0.15")
SIZE_MULT_CAP: Decimal = _D("1.00")
MAX_CANCEL_PRIORITY_RTT_MS: Decimal = _D("40")
VPIN_TOXIC_THRESHOLD: Decimal = _D("0.80")
VPIN_ADVERSE_SELECTION_BP: Decimal = _D("4.0")
MAX_ABS_WEIGHT: Decimal = _D("10")
DEFAULT_MAX_TELEMETRY_AGE_MS: int = 300_000
DEFAULT_MAX_SIGNAL_AGE_MS: int = 300_000

EXEC_ALO_MAKER = "ALO_MAKER"
EXEC_TAKER = "TAKER"
VALID_EXECUTION_STYLES: frozenset[str] = frozenset({EXEC_ALO_MAKER, EXEC_TAKER})

ACTION_NORMAL = "NORMAL"
ACTION_REDUCE_ONLY = "REDUCE_ONLY"
ACTION_HALT = "HALT"
ACTION_FLATTEN = "FLATTEN"
VALID_ACTIONS: frozenset[str] = frozenset({ACTION_NORMAL, ACTION_REDUCE_ONLY, ACTION_HALT, ACTION_FLATTEN})

DECISION_APPROVED = "APPROVED_SCALED"
DECISION_IMMUNE = "RISK_REDUCTION_IMMUNE"
DECISION_HOLD = "HOLD_NO_CHANGE"
DECISION_FAIL_CLOSED = "REJECTED_FAIL_CLOSED"
DECISION_VETO = "REJECTED_SAFETY_VETO"
DECISION_BELOW_COST = "REJECTED_NEGATIVE_NET_OF_COST"

STAGE_APPLIED = "APPLIED"
STAGE_BYPASSED = "BYPASSED_RISK_REDUCTION_IMMUNE"
STAGE_FAILED = "FAILED_CLOSED"
STAGE_VETOED = "VETOED"
STAGE_NOT_REACHED = "NOT_REACHED"

# One-way half-spread + impact in bp: (large liquid symbol, other symbol). No mid fills.
VENUE_SLIPPAGE_BP: Mapping[str, tuple[Decimal, Decimal]] = MappingProxyType({
    "hyperliquid": (_D("2.0"), _D("6.0")),
    "binance": (_D("2.0"), _D("6.0")),
    "bybit": (_D("2.5"), _D("6.5")),
    "okx": (_D("2.5"), _D("6.5")),
    "coinbase": (_D("3.0"), _D("8.0")),
    "upbit": (_D("4.0"), _D("9.0")),
    "deribit": (_D("3.0"), _D("6.0")),
    "ibkr": (_D("1.0"), _D("3.0")),
    "icmarkets_mt5_demo": (_D("1.5"), _D("4.0")),
    "polymarket_kalshi": (_D("20.0"), _D("30.0")),
    "solana_defi_jito": (_D("5.0"), _D("12.0")),
    "ethereum_l2_evm": (_D("5.0"), _D("12.0")),
    "hyperevm": (_D("5.0"), _D("12.0")),
    "sui_defi": (_D("5.0"), _D("12.0")),
    "collateral_yield_rails": (_D("1.0"), _D("2.0")),
})
LARGE_LIQUID_SYMBOLS: frozenset[str] = frozenset({
    "BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "AVAX", "LINK", "ADA", "SUI", "HYPE",
})

KAMINO_IDENTIFIERS: frozenset[str] = frozenset({"kamino", "klend", "kamino_lend", "kamino_lending"})
VERIFIED_ZERO_BP_FLASH_LENDERS: frozenset[str] = frozenset({"marginfi_v2", "morpho", "morpho_blue"})

FORBIDDEN_TACTIC_TAGS: frozenset[str] = frozenset({
    "spoofing", "layering", "wash_trading", "wash_volume", "self_match", "oracle_manipulation",
    "price_pushing", "bundled_rug_launch", "coordinated_pump_dump", "sandwich_attack",
    "frontrun_sandwich", "insider_leak", "mnpi", "non_public_leak",
})

# Closed failed research families (apex/unified_opportunity_radar.py CLOSED_FAILED_FAMILIES).
RADAR_CLOSED_FAILED_FAMILIES: tuple[str, ...] = (
    "roc_reset", "buy_the_breakers", "lead_lag", "hour_season", "round_numbers", "xyz_mom", "stopgrid",
)

# ---------------------------------------------------------------------------
# Exceptions & strict parsing
# ---------------------------------------------------------------------------


class UniversalAdapterError(ValueError):
    """Fail-closed error with a machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


def _req_dec(
    value: Any,
    name: str,
    *,
    allow_negative: bool = False,
    min_val: Decimal | None = None,
    max_val: Decimal | None = None,
) -> Decimal:
    """Exact Decimal/int/str only; float, bool, None, NaN, sNaN and Inf fail closed."""
    if isinstance(value, bool):
        raise UniversalAdapterError("BOOL_NOT_NUMBER", f"{name} must not be bool")
    if isinstance(value, float):
        raise UniversalAdapterError("FLOAT_FORBIDDEN", f"{name} must be Decimal/int/str, not float")
    if value is None:
        raise UniversalAdapterError("MISSING_VALUE", f"{name} is required")
    if not isinstance(value, (Decimal, int, str)):
        raise UniversalAdapterError("INVALID_NUMBER_TYPE", f"{name} has unsupported type {type(value).__name__}")
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise UniversalAdapterError("EMPTY_NUMBER", f"{name} is empty")
        try:
            num = Decimal(raw)
        except (InvalidOperation, ValueError):
            raise UniversalAdapterError("INVALID_DECIMAL", f"{name} is not a decimal") from None
    elif isinstance(value, int):
        num = Decimal(value)
    else:
        num = value
    if not num.is_finite():
        raise UniversalAdapterError("NON_FINITE", f"{name} must be finite (NaN/Inf rejected)")
    if abs(num) > _MAX_ABS:
        raise UniversalAdapterError("MAGNITUDE_EXCEEDED", f"{name} exceeds the safety magnitude cap")
    if not allow_negative and num < _ZERO:
        raise UniversalAdapterError("NEGATIVE_VALUE", f"{name} must be non-negative")
    if min_val is not None and num < min_val:
        raise UniversalAdapterError("BELOW_MINIMUM", f"{name} must be >= {min_val}")
    if max_val is not None and num > max_val:
        raise UniversalAdapterError("ABOVE_MAXIMUM", f"{name} must be <= {max_val}")
    return _ZERO if num == _ZERO else num


def _req_int(value: Any, name: str, *, min_val: int = 0, max_val: int = _MAX_EPOCH_MS) -> int:
    if type(value) is not int:
        raise UniversalAdapterError("INVALID_INT", f"{name} must be an exact int")
    if value < min_val or value > max_val:
        raise UniversalAdapterError("INT_OUT_OF_RANGE", f"{name} outside [{min_val}, {max_val}]")
    return value


def _req_bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise UniversalAdapterError("INVALID_BOOL", f"{name} must be an exact bool")
    return value


_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def _req_str(value: Any, name: str, *, max_len: int = 96) -> str:
    if not isinstance(value, str) or not value.strip():
        raise UniversalAdapterError("INVALID_STRING", f"{name} must be a non-empty string")
    clean = value.strip()
    if len(clean) > max_len or _CONTROL_CHAR_RE.search(clean):
        raise UniversalAdapterError("UNSAFE_STRING", f"{name} has control characters or exceeds {max_len} chars")
    return clean


def _q(val: Decimal, quantum: Decimal = _Q8, rounding: str = ROUND_HALF_EVEN) -> Decimal:
    with localcontext(_CTX):
        res = val.quantize(quantum, rounding=rounding)
    return _ZERO if res == _ZERO else res


def _ds(val: Decimal | None, quantum: Decimal = _Q8) -> str | None:
    if val is None:
        return None
    return format(_q(val, quantum), "f")


def _clamp(val: Decimal, lo: Decimal, hi: Decimal) -> Decimal:
    return lo if val < lo else hi if val > hi else val


def _canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")


def _sha256(obj: Any) -> str:
    return hashlib.sha256(_canonical_bytes(obj)).hexdigest()


# ---------------------------------------------------------------------------
# Curated strategy catalog (plain English, one row per module)
# ---------------------------------------------------------------------------

_HL = "hyperliquid"
_BN = "binance"
_BY = "bybit"
_OKX = "okx"
_CB = "coinbase"
_UP = "upbit"
_DER = "deribit"
_IB = "ibkr"
_MT5 = "icmarkets_mt5_demo"
_PM = "polymarket_kalshi"
_SOL = "solana_defi_jito"
_EVM = "ethereum_l2_evm"
_HEVM = "hyperevm"
_SUI = "sui_defi"
_YLD = "collateral_yield_rails"


@dataclass(frozen=True)
class CatalogSpec:
    """Hand-written facts for one module. ``status`` may be ``AUTO_UPGRADE``."""

    key: str
    human_name: str
    desk: str
    venues: tuple[str, ...]
    asset_class: str
    status: str
    summary: str
    family: str = ""
    closed_reason: str = ""
    helper_role: str = ""


def _c(key: str, name: str, desk: str, venues: tuple[str, ...], asset: str, status: str, summary: str, **kw: str) -> CatalogSpec:
    return CatalogSpec(key, name, desk, venues, asset, status, summary, **kw)


_CLOSED_142_151 = "Failed its registered development bar on 2026-11-21 (docs/HL_EDGE.md {n}); holdout stays unopened."

_CATALOG_ROWS: tuple[CatalogSpec, ...] = (
    # ---------------- apex/strategies ----------------
    _c("strategies/basis_term_structure", "Basis Term-Structure Carry Optimizer", DESK_CARRY, (_BN, _OKX, _BY, _DER, _HL), AC_FUTURES_TERM, _AUTO,
       "Buys spot or the cheaper leg and sells dated futures or perps when the basis pays more than costs, earning the premium leveraged longs pay to hold futures exposure."),
    _c("strategies/builder_markets_super_engine", "HIP-3 Builder Markets Consolidator", DESK_FADE_SHOCKS, (_HL, _BN), AC_HIP3, _AUTO,
       "Trades Hyperliquid HIP-3 builder-market perps on stocks and commodities against their closed or lagging cash markets, taking the other side of retail flow that trades while the cash market is shut."),
    _c("strategies/carry_maker24", "24-Hour Maker Execution for Carry", DESK_CARRY, (_HL,), AC_CRYPTO_PERP, STATUS_CLOSED,
       "Tried to execute the weekly carry rebalance with 24-hour post-only maker orders to save taker fees, but on real Hyperliquid tape the mean saving was negative, so it is archived.",
       family="carry_maker24", closed_reason="Failed its registered real-tape bar on 2026-11-21 (docs/HL_EDGE.md 145): mean saving -0.189 bp."),
    _c("strategies/carry_maker_bounded", "Bounded Maker Execution for Carry", DESK_CARRY, (_HL,), AC_CRYPTO_PERP, STATUS_CLOSED,
       "A bounded post-only maker execution fix for carry_maker24 with a hard adverse-drift abort, archived after it failed its registered bar.",
       family="carry_maker_bounded", closed_reason=_CLOSED_142_151.format(n="149")),
    _c("strategies/cascade_study", "Liquidation Cascade Study Maths", DESK_LIQ_ORACLE, (_HL, _BN), AC_CRYPTO_PERP, STATUS_HELPER,
       "Pure study maths that measures whether forced liquidation flow overshoots, feeding the O2 cascade-follow desk; it trades nothing itself.",
       helper_role="STUDY_MATH"),
    _c("strategies/clmm_active_lp_engine", "Delta-Hedged Concentrated Liquidity LP", DESK_FLOW, (_EVM, _HEVM, _SOL, _HL), AC_DEFI, _AUTO,
       "Provides concentrated DEX liquidity and hedges the delta on perps, earning swap fees from traders while managing the loss paid to arbitrageurs."),
    _c("strategies/cross_chain_bridge_arb", "Cross-Chain Bridge Inventory Arbitrage", DESK_LIQ_ORACLE, (_EVM, _SOL, _HEVM, _SUI), AC_DEFI, _AUTO,
       "Holds inventory on several chains and buys where a token is cheap and sells where it is dear while bridges are congested, earning the gap impatient bridgers pay."),
    _c("strategies/cross_venue_arb", "Cross-Venue Funding Arbitrage", DESK_CARRY, (_HL, _BN, _BY, _OKX), AC_CRYPTO_PERP, _AUTO,
       "Goes long the perp where funding is cheap and short where it is rich across exchanges, collecting the funding gap paid by crowded leveraged traders on the expensive venue."),
    _c("strategies/crypto_factor_model", "Six-Factor Crypto Cross-Section", DESK_TREND, (_BN, _HL), AC_CRYPTO_PERP, _AUTO,
       "Ranks coins on six factors such as momentum, carry and volatility and holds the top against the bottom, earning premiums that slow or constrained crypto investors leave behind."),
    _c("strategies/defi_liquidation_keeper", "DeFi Liquidation Keeper", DESK_LIQ_ORACLE, (_EVM, _HEVM, _SOL), AC_DEFI, _AUTO,
       "Liquidates undercollateralised DeFi loans with flash-loaned capital and keeps the protocol liquidation bonus, which the over-levered borrower pays."),
    _c("strategies/event_structural_alpha", "Event and Structural Flow Alpha", DESK_FLOW, (_BN, _HL), AC_CRYPTO_PERP, _AUTO,
       "Trades recurring mechanical events such as listings, unlocks and scheduled resets, where forced or scheduled flow moves prices predictably."),
    _c("strategies/execution_revival_challenger", "Maker-Only Execution Revival", DESK_SESSION, (_HL, _BN), AC_CRYPTO_PERP, _AUTO,
       "Re-runs ideas that lost only to taker fees, such as the late-UTC hour drift and BTC leading alts, as maker-only orders so the edge paid by impatient takers is kept."),
    _c("strategies/flashloan_arb", "Flash-Loan Atomic DEX Arbitrage", DESK_LIQ_ORACLE, (_EVM, _HEVM, _SOL), AC_DEFI, _AUTO,
       "Borrows with a flash loan, buys on the cheaper DEX and sells on the dearer one in one atomic transaction, earning the gap left by slower traders with no principal at risk."),
    _c("strategies/flashloan_master_engine", "Flash-Loan Capital Efficiency Engine", DESK_LIQ_ORACLE, (_EVM, _HEVM, _SOL, _SUI), AC_DEFI, _AUTO,
       "Plans flash-loan arbitrage, liquidation and refinancing trades and ranks lenders by their real fee, profiting from slower arbitrageurs and distressed borrowers."),
    _c("strategies/flashloan_safety_verifier", "Flash-Loan Pre-Flight Verifier", DESK_LIQ_ORACLE, (_EVM, _HEVM, _SOL, _SUI), AC_DEFI, STATUS_HELPER,
       "Pre-flight checker that simulates every flash-loan route for reentrancy, oracle and fee traps before any shadow trade is allowed; it trades nothing itself.",
       helper_role="RISK_GUARD"),
    _c("strategies/founder_chassis_gold_stable_arb_engine", "Founder Chassis Gold and Stable Engine", DESK_TREND, (_MT5, _HL, _BN, _YLD), AC_MULTI, _AUTO,
       "Runs the founder trend chassis on gold and crypto plus stablecoin peg-yield and futures roll trades, following persistent trends that late-reacting traders feed."),
    _c("strategies/funding_dispersion_carry", "Regime-Scaled Lagged Carry", DESK_CARRY, (_HL, _BN), AC_CRYPTO_PERP, STATUS_CLOSED,
       "A regime-scaled lagged funding carry book that was archived after it failed its registered development bar.",
       family="funding_dispersion_carry", closed_reason=_CLOSED_142_151.format(n="150")),
    _c("strategies/funding_mechanics", "HL vs Binance Funding Settlement Timing", DESK_CARRY, (_HL, _BN), AC_CRYPTO_PERP, _AUTO,
       "Uses the mismatch between Hyperliquid hourly funding and Binance lump payments every few hours, holding the hedge only around settlements that pay."),
    _c("strategies/funding_persistence", "Funding Information Ratio Carry", DESK_CARRY, (_HL, _BN), AC_CRYPTO_PERP, STATUS_CLOSED,
       "A beta-neutral carry book ranked on funding persistence that was archived after it failed its registered development bar.",
       family="funding_persistence", closed_reason=_CLOSED_142_151.format(n="142")),
    _c("strategies/gamma_scalp_funding_arb", "Gamma Scalping and Funding Convexity", DESK_RATE, (_DER, _HL, _BN), AC_OPTIONS, _AUTO,
       "Buys options and delta-hedges them on perps while trading funding convexity, earning when realised moves beat the volatility option sellers charged."),
    _c("strategies/hip3_corporate_action_guard", "HIP-3 Corporate Action Guard", DESK_FADE_SHOCKS, (_HL,), AC_HIP3, STATUS_HELPER,
       "Guard that adjusts HIP-3 stock-perp data for splits, dividends and symbol changes so no strategy trades a fake gap; it trades nothing itself.",
       helper_role="RISK_GUARD"),
    _c("strategies/hip3_weekend_gap_arb", "HIP-3 Weekend Gap Fade", DESK_FADE_SHOCKS, (_HL, _IB), AC_HIP3, _AUTO,
       "Fades weekend moves in Hyperliquid 24/7 stock and commodity perps back toward where the cash market reopens, taking the other side of thin weekend retail flow."),
    _c("strategies/hlp_liquidation_oi_flow_alpha", "HLP Vault and Open-Interest Crowding", DESK_LIQ_ORACLE, (_HL,), AC_CRYPTO_PERP, _AUTO,
       "Reads the Hyperliquid HLP vault, open-interest crowding and liquidation exhaustion to trade against crowded leveraged traders once forced selling is spent."),
    _c("strategies/hyperevm_arb", "HyperEVM to HyperCore Arbitrage", DESK_LIQ_ORACLE, (_HEVM, _HL), AC_DEFI, _AUTO,
       "Arbitrages price gaps between HyperEVM DEX pools and the HyperCore order book, earning the spread that slow cross-domain flow leaves open."),
    _c("strategies/implied_funding_swap_arb", "Implied vs Realised Funding Swap", DESK_RATE, (_EVM, _HL, _BN), AC_DEFI, _AUTO,
       "Locks fixed funding through yield tokens or funding swaps when the implied rate differs from expected realised funding, earning from traders who overpay for fixed or floating exposure."),
    _c("strategies/index_rebalance_xyz", "Index Rebalance Flow on xyz Perps", DESK_FLOW, (_HL,), AC_HIP3, _AUTO,
       "Trades S&P 500 and Nasdaq-100 additions and deletions on HIP-3 stock perps ahead of the index funds that must buy or sell at the rebalance close."),
    _c("strategies/inefficiency_data", "Inefficiency Study Data Loader", DESK_CARRY, (_HL, _BN), AC_CRYPTO_PERP, STATUS_HELPER,
       "Fetches and caches the public funding and liquidation data the two inefficiency studies read; it trades nothing itself.",
       helper_role="DATA_IO"),
    _c("strategies/intent_rfq_solver", "Intent and RFQ Solver", DESK_FLOW, (_EVM, _SOL, _HL), AC_DEFI, _AUTO,
       "Fills user swap intents and Dutch-auction quotes as a solver and hedges on venues, earning the spread users willingly pay for a guaranteed fill."),
    _c("strategies/kalman_ecosystem_pairs_alpha", "Kalman Ecosystem Pairs", DESK_FADE_SHOCKS, (_HL, _BN), AC_CRYPTO_PERP, _AUTO,
       "Trades mean reversion between related coins using a Kalman-filtered hedge ratio, profiting from traders who push one leg too far."),
    _c("strategies/l1_qp_optimizer", "Cost-Aware L1 Portfolio Optimiser", DESK_CARRY, (_HL, _BN), AC_CRYPTO_PERP, STATUS_CLOSED,
       "A transaction-cost-aware penalised portfolio optimiser that was archived after it failed its registered development bar.",
       family="l1_qp_netted", closed_reason=_CLOSED_142_151.format(n="148")),
    _c("strategies/l2_depth_maker_mm_super_engine", "Depth-Imbalance Maker Market Maker", DESK_FLOW, (_HL, _BN), AC_CRYPTO_PERP, _AUTO,
       "Market-makes with post-only quotes skewed by order-book depth imbalance, earning spread and rebates from impatient takers while stepping away from toxic flow."),
    _c("strategies/lead_lag_micro_alpha", "Cross-Exchange Lead-Lag Micro Alpha", DESK_FLOW, (_BN, _HL, _BY, _OKX), AC_CRYPTO_PERP, _AUTO,
       "Follows the exchange that discovers price first on the slower venues within milliseconds, earning from stale quotes left by slower market makers."),
    _c("strategies/legacy_upgrade_synergies", "Legacy Upgrade A/B Attribution", DESK_CARRY, (_HL, _BN), AC_MULTI, STATUS_HELPER,
       "Runs honest baseline-versus-upgraded comparisons for the legacy core books and attributes each lever's uplift; it trades nothing itself.",
       helper_role="UPGRADE_ATTRIBUTION"),
    _c("strategies/liq_map", "Hyperliquid Liquidation Map", DESK_LIQ_ORACLE, (_HL,), AC_CRYPTO_PERP, STATUS_HELPER,
       "Pure functions that sum public Hyperliquid positions into a liquidation-price map for the cascade strategies; it trades nothing itself.",
       helper_role="SHARED_LIBRARY"),
    _c("strategies/liquidation_cascade", "Liquidation Cascade Reflexivity", DESK_LIQ_ORACLE, (_HL, _BN), AC_CRYPTO_PERP, _AUTO,
       "Trades with liquidation cascades and open-interest and funding reflexivity, riding forced sellers toward the next cluster of liquidations."),
    _c("strategies/low_turnover_blend", "Low-Turnover Carry and Trend Blend", DESK_CARRY, (_HL, _BN), AC_CRYPTO_PERP, STATUS_CLOSED,
       "A low-turnover lagged carry plus slow trend book that was archived after it failed its registered development bar.",
       family="low_turnover_xs_vol_carry_blend", closed_reason=_CLOSED_142_151.format(n="151")),
    _c("strategies/macro_cross_asset_alpha", "Macro Session Spillover", DESK_SESSION, (_HL, _BN, _MT5), AC_MULTI, _AUTO,
       "Trades crypto and HIP-3 perps on spillovers from traditional market sessions and macro moves, taking the other side of crypto traders who react late."),
    _c("strategies/meme_listing_unlock_alpha", "Meme Listing and Unlock Decay", DESK_MEME, (_BN, _HL, _SOL), AC_MEME, _AUTO,
       "Trades meme-coin velocity, new-listing decay and cliff token unlocks, mostly shorting tokens whose insiders must sell into late retail buyers."),
    _c("strategies/meta_labeling_filter", "Meta-Labeling Trade Filter", DESK_TREND, (_HL, _BN), AC_MULTI, STATUS_HELPER,
       "Machine-learning filter with triple-barrier labels that sizes or skips other strategies' signals; it trades nothing itself.",
       helper_role="SIGNAL_FILTER"),
    _c("strategies/microstructure_alpha", "Order-Flow Imbalance Maker Alpha", DESK_FLOW, (_HL, _BN), AC_CRYPTO_PERP, _AUTO,
       "Uses order-flow imbalance and VPIN toxicity to quote on the right side of short-term flow and step away from informed traders."),
    _c("strategies/mt5_macro_fx_commodities_engine", "IC Markets MT5 Macro FX and Commodities (Live Real · Disarmed)", DESK_TREND, (_MT5,), AC_FX_CFD, _AUTO,
       "Trades FX, metals, energy and index CFDs on IC Markets MT5 (real live money authorized under 2026-12-02 owner directive; disarmed by default; PAPER -> $15-$50 micro-canary -> LIVE MAINNET)."),
    _c("strategies/onchain_defi_vrp_events_engine", "Options VRP and On-Chain Event Engine", DESK_RATE, (_DER, _HL, _EVM), AC_OPTIONS, _AUTO,
       "Sells capped-wing option variance when implied volatility is rich and trades on-chain stablecoin flows and macro event days, collecting premium that hedgers overpay."),
    _c("strategies/options_vol_surface", "Options Volatility Surface Engine", DESK_RATE, (_DER,), AC_OPTIONS, _AUTO,
       "Fits an arbitrage-free volatility surface and trades mispriced options or buys tail hedges, earning from option traders who misprice the skew."),
    _c("strategies/oracle_index_mark_arb", "Mark vs Oracle Basis Harvester", DESK_LIQ_ORACLE, (_HL, _BN), AC_CRYPTO_PERP, _AUTO,
       "Trades the gap between a perp mark price and its oracle index price, profiting when lagging marks converge back."),
    _c("strategies/orthogonal_factors", "Orthogonal Residual Momentum", DESK_TREND, (_HL, _BN), AC_CRYPTO_PERP, STATUS_CLOSED,
       "A BTC- and ETH-orthogonal residual momentum and low-volatility book that was archived after it failed its registered development bar.",
       family="orthogonal_factors", closed_reason=_CLOSED_142_151.format(n="143")),
    _c("strategies/peg_and_yield_arb", "Stablecoin Peg and Yield Arbitrage", DESK_FLOW, (_EVM, _SOL, _YLD), AC_STABLE, _AUTO,
       "Buys stablecoins or staking tokens below their redemption value and redeems or waits for the peg, earning the discount impatient sellers accept."),
    _c("strategies/portfolio_blender", "Multi-Strategy Portfolio Blender", DESK_CARRY, (_HL, _BN), AC_MULTI, STATUS_HELPER,
       "Combines several strategy return streams into one book and runs statistical validation; it trades nothing itself.",
       helper_role="PORTFOLIO_COMBINER"),
    _c("strategies/prediction_market_arb", "Prediction Market Arbitrage", DESK_PREDICTION, (_PM, _HL), AC_PRED, _AUTO,
       "Buys the cheaper side of the same event across prediction markets, earning the gap left by fragmented retail bettors."),
    _c("strategies/prediction_outcome_super_engine", "Omni-Venue Outcome Markets Engine", DESK_PREDICTION, (_PM, _HL), AC_PRED, _AUTO,
       "Trades Hyperliquid outcome contracts, Polymarket and Kalshi against each other and against public data, taking the other side of bettors who price events late."),
    _c("strategies/regime_meta_allocator", "Regime-Switching Meta Allocator", DESK_TREND, (_HL, _BN), AC_MULTI, STATUS_HELPER,
       "Allocates capital between sleeves according to the detected market regime; it trades nothing itself.",
       helper_role="PORTFOLIO_COMBINER"),
    _c("strategies/regime_overlays", "Regime and Risk Overlays", DESK_TREND, (_HL, _BN), AC_MULTI, STATUS_HELPER,
       "Causal regime and risk overlays rescued from retired strategies that other books apply to their sizing; it trades nothing itself.",
       helper_role="RISK_OVERLAY"),
    _c("strategies/rough_vol_variance_arb", "Rough Volatility Variance Arbitrage", DESK_RATE, (_DER,), AC_OPTIONS, _AUTO,
       "Replicates variance swaps from options and trades skew and term-structure mispricings against option sellers who misprice how volatility clusters."),
    _c("strategies/run_alpha_wave2", "Alpha Wave 2 Study Runner", DESK_CARRY, (_HL, _BN), AC_MULTI, STATUS_HELPER,
       "Deterministic runner for the registered HL_EDGE 146-148 studies; it trades nothing itself.", helper_role="STUDY_RUNNER"),
    _c("strategies/run_alpha_wave3", "Alpha Wave 3 Study Runner", DESK_CARRY, (_HL, _BN), AC_MULTI, STATUS_HELPER,
       "Deterministic runner for the registered HL_EDGE 149-151 studies; it trades nothing itself.", helper_role="STUDY_RUNNER"),
    _c("strategies/run_studies", "HL_EDGE 142-145 Study Runner", DESK_CARRY, (_HL, _BN), AC_MULTI, STATUS_HELPER,
       "Deterministic runner for the registered HL_EDGE 142-145 studies; it trades nothing itself.", helper_role="STUDY_RUNNER"),
    _c("strategies/shock_seasonality_whale_twap_engine", "Shock, Seasonality and Whale TWAP Engine", DESK_FADE_SHOCKS, (_HL, _BN), AC_CRYPTO_PERP, _AUTO,
       "Trades post-shock cross-sections, calendar seasonality, declared TWAP orders and whale vault flows, positioning ahead of predictable large or forced flow."),
    _c("strategies/solana_atomic_arb", "Solana Jito Atomic Arbitrage", DESK_LIQ_ORACLE, (_SOL,), AC_DEFI, _AUTO,
       "Sends Jito bundles that buy and sell across Solana DEXs and perps in one atomic transaction, earning price gaps from slower swappers with no inventory risk."),
    _c("strategies/spot_basis_notices_delist_alpha", "Spot-Perp Basis and Delisting Notices", DESK_FLOW, (_BN, _HL, _OKX, _BY), AC_BASIS, _AUTO,
       "Runs spot-versus-perp cash-and-carry and trades exchange listing, delisting and leverage notices, taking the other side of holders forced to sell delisted spot."),
    _c("strategies/spot_perp_basis", "Perp-Spot Basis Residual", DESK_CARRY, (_BN, _HL), AC_BASIS, STATUS_CLOSED,
       "A cross-sectional perp-spot basis residual book that was archived after it failed its registered development bar.",
       family="spot_perp_basis_resid", closed_reason=_CLOSED_142_151.format(n="146")),
    _c("strategies/stat_arb_pca", "PCA Eigen-Portfolio Statistical Arbitrage", DESK_FADE_SHOCKS, (_BN, _HL), AC_CRYPTO_PERP, _AUTO,
       "Builds eigen-portfolios across coins and fades each coin's residual move, profiting from dislocations created by flow that ignores the common factor."),
    _c("strategies/stopgrid", "Momentum Stop-Grid Simulator", DESK_TREND, (_MT5, _BN, _HL), AC_FX_CFD, STATUS_CLOSED,
       "Reverse-engineered two-sided momentum stop grid from a vendor MT5 clip that loses once costs are paid, so it is archived.",
       family="stopgrid", closed_reason="No edge on any venue after costs (docs/research/stopgrid/REPORT.md); do not build a sleeve."),
    _c("strategies/stopgrid_data", "Stop-Grid Data Loaders", DESK_TREND, (_MT5, _BN, _HL), AC_FX_CFD, STATUS_HELPER,
       "Read-only public data loaders for the archived stop-grid study; it trades nothing itself.", family="stopgrid", helper_role="DATA_IO"),
    _c("strategies/stopgrid_report", "Stop-Grid Report Builder", DESK_TREND, (_MT5, _BN, _HL), AC_FX_CFD, STATUS_HELPER,
       "Builds the result tables of the archived stop-grid study; it trades nothing itself.", family="stopgrid", helper_role="REPORTING"),
    _c("strategies/stopgrid_study", "Stop-Grid Registered Study", DESK_TREND, (_MT5, _BN, _HL), AC_FX_CFD, STATUS_CLOSED,
       "The registered sweep and walk-forward study of the stop grid, archived because no variant survived.",
       family="stopgrid", closed_reason="No variant survives walk-forward selection (docs/research/stopgrid/REPORT.md)."),
    _c("strategies/synthetic_parity_arb", "Put-Call Parity and Box Arbitrage", DESK_RATE, (_DER, _BN, _OKX), AC_OPTIONS, _AUTO,
       "Trades put-call-forward parity breaks such as conversions, reversals and boxes, locking near-riskless gaps that fragmented option markets leave."),
    _c("strategies/twap_metaorder", "Declared TWAP Metaorder Flow", DESK_FLOW, (_HL,), AC_CRYPTO_PERP, _AUTO,
       "Trades alongside publicly declared Hyperliquid TWAP orders and fades the reversion after they finish, using a large predictable buyer or seller as the counterparty."),
    _c("strategies/vol_dispersion_rv", "Volatility Dispersion and Relative Value", DESK_RATE, (_DER, _HL, _BN), AC_OPTIONS, _AUTO,
       "Trades implied versus realised volatility and index versus component dispersion, selling variance hedgers overpay for and buying it where it is cheap."),
    _c("strategies/vol_tail_overlay", "Premium-Funded Carry Tail Hedge", DESK_CARRY, (_DER, _HL), AC_OPTIONS, _AUTO,
       "Uses option premium income to buy crash protection for the carry book, paying option sellers only from premium it first collects."),
    _c("strategies/whale_vault_flow_alpha", "Whale and Vault Flow Alpha", DESK_FLOW, (_HL,), AC_CRYPTO_PERP, _AUTO,
       "Follows public smart-money wallets and Hyperliquid vault flows and leans toward leveraged liquidation clusters before the crowd reacts."),
    _c("strategies/xyz_clientele_tug", "xyz Intraday vs Overnight Clientele", DESK_SESSION, (_HL,), AC_HIP3, STATUS_CLOSED,
       "An intraday-versus-overnight clientele spread on xyz stock perps that was archived after it failed its registered development bar.",
       family="xyz_clientele_tug", closed_reason=_CLOSED_142_151.format(n="147")),
    # ---------------- apex/strategies/hl_mm (registered market-making engine: FAIL) ----------------
    _c("strategies/hl_mm/data", "HL Market-Making Data Loaders", DESK_FLOW, (_HL, _BN), AC_CRYPTO_PERP, STATUS_HELPER,
       "Loads Hyperliquid quotes and tape and Binance trades for the archived market-making study; it trades nothing itself.",
       family="hl_mm", helper_role="DATA_IO"),
    _c("strategies/hl_mm/fees", "HL Market-Making Fee Tiers", DESK_FLOW, (_HL,), AC_CRYPTO_PERP, STATUS_HELPER,
       "Fee table per Hyperliquid market family and fee-tier path for the market-making study; it trades nothing itself.",
       family="hl_mm", helper_role="SHARED_LIBRARY"),
    _c("strategies/hl_mm/lead", "Binance Lead Measurement", DESK_FLOW, (_BN, _HL), AC_CRYPTO_PERP, STATUS_HELPER,
       "Measures how far Binance leads Hyperliquid for the market-making quoter; it trades nothing itself.",
       family="hl_mm", helper_role="SHARED_LIBRARY"),
    _c("strategies/hl_mm/paper", "HL Market-Making Paper Adapter", DESK_FLOW, (_HL,), AC_CRYPTO_PERP, STATUS_CLOSED,
       "Paper shadow of the Hyperliquid quoter on live public feeds, archived with the engine after the registered study failed on every family.",
       family="hl_mm", closed_reason="hl_mm_engine FAIL on all four families (docs/research/mm/REPORT.md 2026-11-26)."),
    _c("strategies/hl_mm/policy", "HL Market-Making Quoting Policy", DESK_FLOW, (_HL,), AC_CRYPTO_PERP, STATUS_CLOSED,
       "A Hyperliquid quoter that uses the Binance lead to dodge adverse selection, archived because the remaining adverse selection beat the half-spread on every market.",
       family="hl_mm", closed_reason="hl_mm_engine FAIL on all four families (docs/research/mm/REPORT.md 2026-11-26)."),
    _c("strategies/hl_mm/risk", "HL Market-Making Risk Limits", DESK_FLOW, (_HL,), AC_CRYPTO_PERP, STATUS_HELPER,
       "Inventory and loss limits with a kill switch as a pure state machine for the market maker; it trades nothing itself.",
       family="hl_mm", helper_role="RISK_GUARD"),
    _c("strategies/hl_mm/sim", "HL Queue-Aware Simulator", DESK_FLOW, (_HL,), AC_CRYPTO_PERP, STATUS_HELPER,
       "Queue-aware event simulator for resting Hyperliquid quotes; it trades nothing itself.",
       family="hl_mm", helper_role="SIMULATOR"),
    _c("strategies/hl_mm/study", "HL Market-Making Registered Study", DESK_FLOW, (_HL,), AC_CRYPTO_PERP, STATUS_CLOSED,
       "The registered grid, controls and bar for the Hyperliquid market maker, archived after it failed on all four families.",
       family="hl_mm", closed_reason="hl_mm_engine FAIL on all four families (docs/research/mm/REPORT.md 2026-11-26)."),
    # ---------------- apex/strategies/production_rescore ----------------
    _c("strategies/production_rescore/e_realign", "Track E Venue-Clock Re-Score", DESK_CARRY, (_HL, _BN), AC_CRYPTO_PERP, STATUS_HELPER,
       "Re-scores HL versus Binance dislocations on each venue's own clock so research matches what production can trade; it trades nothing itself.",
       helper_role="PRODUCTION_RESCORE"),
    _c("strategies/production_rescore/fill_model", "Production Re-Score Fill Model", DESK_CARRY, (_HL, _BN), AC_CRYPTO_PERP, STATUS_HELPER,
       "Strict shared fill model for the production re-score; it trades nothing itself.", helper_role="PRODUCTION_RESCORE"),
    _c("strategies/production_rescore/funding", "Track D Funding Re-Score", DESK_CARRY, (_HL, _BN), AC_CRYPTO_PERP, STATUS_HELPER,
       "Re-scores cross-venue funding and carry with only the legs production can reach; it trades nothing itself.", helper_role="PRODUCTION_RESCORE"),
    _c("strategies/production_rescore/rescore", "Production Re-Score Models", DESK_CARRY, (_HL, _BN), AC_CRYPTO_PERP, STATUS_HELPER,
       "Production models for tracks A, C and F/G built from PC-measured figures; it trades nothing itself.", helper_role="PRODUCTION_RESCORE"),
    _c("strategies/production_rescore/venue_tape", "Venue Tape Normaliser", DESK_CARRY, (_HL, _BN), AC_CRYPTO_PERP, STATUS_HELPER,
       "Normalises venue tape for the production collectors; it trades nothing itself.", helper_role="PRODUCTION_RESCORE"),
    # ---------------- apex/alpha ----------------
    _c("alpha/asia_breakout", "Asia Range Breakout", DESK_SESSION, (_HL, _MT5), AC_FX_CFD, STATUS_LIVE_CORE,
       "Trades the break of gold's quiet Asian-session range when European and US liquidity arrives, joining the new session's flow against range-bound Asian liquidity."),
    _c("alpha/base", "Alpha Sleeve Interface", DESK_TREND, (_HL, _BN), AC_MULTI, STATUS_HELPER,
       "Shared interface that turns price bars into a strategy event frame for every alpha sleeve; it trades nothing itself.",
       helper_role="SHARED_LIBRARY"),
    _c("alpha/basis_term_structure_alpha", "Dated-Futures Roll and Basis Slope", DESK_CARRY, (_BN, _OKX, _DER, _HL), AC_FUTURES_TERM, _AUTO,
       "Trades the slope of dated-futures term structures through roll yield and cash-and-carry, against leveraged longs who pay up for distant futures."),
    _c("alpha/fast_hull", "Fast Hull Gold Trend", DESK_TREND, (_MT5, _HL), AC_FX_CFD, STATUS_LIVE_CORE,
       "A five-minute Hull moving average trend follower on gold that joins short bursts of momentum created by late chasers."),
    _c("alpha/frama_regime", "FRAMA Regime Switcher", DESK_TREND, (_HL, _BN), AC_CRYPTO_PERP, STATUS_LIVE_CORE,
       "Follows the trend when ADX says the market is trending and fades price against its adaptive average otherwise, trading with momentum buyers or against overstretched moves."),
    _c("alpha/intraday_breadth_engine", "Intraday Breadth Engine", DESK_TREND, (_HL, _BN), AC_CRYPTO_PERP, _AUTO,
       "Trades crypto intraday when breadth across many coins agrees on several timeframes, riding broad moves that slower single-coin traders join late."),
    _c("alpha/liquidation_cascade_rebound", "Post-Cascade Liquidation Rebound", DESK_LIQ_ORACLE, (_HL, _BN), AC_CRYPTO_PERP, _AUTO,
       "Buys the mechanical rebound after a liquidation cascade exhausts itself, providing liquidity to forced sellers at panic prices."),
    _c("alpha/lst_peg_yield_arb", "LST and LRT Peg Arbitrage", DESK_FLOW, (_EVM, _SOL, _YLD), AC_STABLE, _AUTO,
       "Buys liquid staking and restaking tokens trading below redemption value and earns the discount plus yield as the peg recovers from impatient sellers."),
    _c("alpha/smc", "Smart Money Concepts Rules", DESK_TREND, (_HL, _MT5), AC_MULTI, STATUS_LIVE_CORE,
       "Codifies daily bias, liquidity sweeps and order blocks causally, trading reversals after stop runs on obvious levels."),
    _c("alpha/trend_vt", "Volatility-Targeted Trend", DESK_TREND, (_HL, _BN), AC_CRYPTO_PERP, STATUS_LIVE_CORE,
       "Holds assets in their prevailing hourly-to-daily trend at a fixed volatility target, earning the momentum premium paid by slow-adjusting investors."),
    # ---------------- apex/micro ----------------
    _c("micro/features", "Microstructure Feature Library", DESK_FLOW, (_BN, _HL), AC_CRYPTO_PERP, STATUS_HELPER,
       "Order-flow imbalance and related features computed on recorded books and trades; it trades nothing itself.", helper_role="SHARED_LIBRARY"),
    _c("micro/hawkes_contagion_engine", "Hawkes Flash-Crash Contagion", DESK_FADE_SHOCKS, (_BN, _HL), AC_CRYPTO_PERP, _AUTO,
       "Models self-exciting order flow to spot flash-crash contagion early, standing aside while it builds and fading once the excitement decays."),
    _c("micro/maker_rebate_queue_engine", "Maker Rebate Queue Harvester", DESK_FLOW, (_HL, _BN, _BY, _OKX), AC_CRYPTO_PERP, _AUTO,
       "Harvests spread and maker rebates with post-only quotes on several venues, managing queue priority so fills come from uninformed takers."),
    _c("micro/mm", "Avellaneda-Stoikov Market Maker Core", DESK_FLOW, (_BN, _HL), AC_CRYPTO_PERP, _AUTO,
       "Quotes both sides with inventory-aware Avellaneda-Stoikov spreads and kill switches, earning the spread paid by takers."),
    _c("micro/orderbook_microprice_alpha", "Microprice and Queue-Position Quoter", DESK_FLOW, (_HL, _BN), AC_CRYPTO_PERP, _AUTO,
       "Uses the microprice, price impact and queue position to rest quotes just ahead of short-term moves, earning from takers with stale views."),
    _c("micro/recorder", "Binance Order-Book Recorder", DESK_FLOW, (_BN,), AC_CRYPTO_PERP, STATUS_HELPER,
       "Records public Binance order books and trades to files with no keys; it trades nothing itself.", helper_role="DATA_RECORDER"),
    # ---------------- apex/options ----------------
    _c("options/vol_surface_tail_hedge", "SVI Skew and Tail Insurance", DESK_RATE, (_DER, _HL), AC_OPTIONS, _AUTO,
       "Builds a volatility surface to trade skew mispricing and buys funding-financed crash insurance from option sellers who underprice tails."),
    # ---------------- apex/gold_sar (registered gold stop-and-reverse study: FAIL) ----------------
    _c("gold_sar/controls", "Gold SAR Registered Controls", DESK_TREND, (_MT5,), AC_FX_CFD, STATUS_HELPER,
       "Random-entry and other controls the archived gold stop-and-reverse rule had to beat; it trades nothing itself.", family="gold_sar", helper_role="STUDY_MATH"),
    _c("gold_sar/costs", "Gold SAR Cost Models", DESK_TREND, (_MT5,), AC_FX_CFD, STATUS_HELPER,
       "Venue fee and carry models for the gold stop-and-reverse study; it trades nothing itself.", family="gold_sar", helper_role="SHARED_LIBRARY"),
    _c("gold_sar/engine", "Gold Stop-and-Reverse Engine", DESK_TREND, (_MT5,), AC_FX_CFD, STATUS_CLOSED,
       "A stop-and-reverse tick state machine for gold that no cell could make profitable after costs, so it is archived.",
       family="gold_sar", closed_reason="No cell passes on any venue or instrument (docs/research/gold_sar/REPORT.md)."),
    _c("gold_sar/fills", "Gold SAR Fill Model", DESK_TREND, (_MT5,), AC_FX_CFD, STATUS_HELPER,
       "Where a gold stop-and-reverse order fills, kept apart for parity tests; it trades nothing itself.", family="gold_sar", helper_role="SHARED_LIBRARY"),
    _c("gold_sar/mt5io", "Gold SAR MT5 Files", DESK_TREND, (_MT5,), AC_FX_CFD, STATUS_HELPER,
       "Writes MT5 tester settings and reads the tester logs, never talking to a terminal or account; it trades nothing itself.", family="gold_sar", helper_role="DATA_IO"),
    _c("gold_sar/params", "Gold SAR Parameters", DESK_TREND, (_MT5,), AC_FX_CFD, STATUS_HELPER,
       "Parameters and registered grid of the gold stop-and-reverse rule; it trades nothing itself.", family="gold_sar", helper_role="SHARED_LIBRARY"),
    _c("gold_sar/report", "Gold SAR Report Tables", DESK_TREND, (_MT5,), AC_FX_CFD, STATUS_HELPER,
       "Writes the gold stop-and-reverse result tables; it trades nothing itself.", family="gold_sar", helper_role="REPORTING"),
    _c("gold_sar/stats", "Gold SAR Statistics", DESK_TREND, (_MT5,), AC_FX_CFD, STATUS_HELPER,
       "Pure statistics for the gold stop-and-reverse study; it trades nothing itself.", family="gold_sar", helper_role="STUDY_MATH"),
    _c("gold_sar/study", "Gold SAR Registered Study", DESK_TREND, (_MT5,), AC_FX_CFD, STATUS_CLOSED,
       "The registered gold stop-and-reverse study, archived because every cell failed its development bar.",
       family="gold_sar", closed_reason="No cell passes; no holdout opened (docs/research/gold_sar/REPORT.md)."),
    _c("gold_sar/ticks", "Gold SAR Tick Loaders", DESK_TREND, (_MT5,), AC_FX_CFD, STATUS_HELPER,
       "Loads bid and ask ticks for the gold stop-and-reverse study; it trades nothing itself.", family="gold_sar", helper_role="DATA_IO"),
    # ---------------- apex/throne (vendored Throne OS) ----------------
    _c("throne/base_strategy", "Throne Strategy Interface", DESK_TREND, (_BN, _HL), AC_CRYPTO_PERP, STATUS_HELPER,
       "Universal strategy interface every vendored Throne strategy implements; it trades nothing itself.", family="throne", helper_role="SHARED_LIBRARY"),
    _c("throne/indicators", "Throne Indicator Library", DESK_TREND, (_BN, _HL), AC_CRYPTO_PERP, STATUS_HELPER,
       "Shared library of technical indicators for the Throne strategies; it trades nothing itself.", family="throne", helper_role="SHARED_LIBRARY"),
    _c("throne/lstm_model", "Throne LSTM Model", DESK_TREND, (_BN, _HL), AC_CRYPTO_PERP, STATUS_HELPER,
       "Vendored neural-network model used by the Throne feature pipeline; it trades nothing itself.", family="throne", helper_role="SHARED_LIBRARY"),
    _c("throne/pipeline_a", "Throne Feature Pipeline", DESK_TREND, (_BN, _HL), AC_CRYPTO_PERP, STATUS_HELPER,
       "Vendored feature builder for the Throne models, read-only; it trades nothing itself.", family="throne", helper_role="SHARED_LIBRARY"),
    _c("throne/regime_detector", "Throne Regime Detector", DESK_TREND, (_BN, _HL), AC_CRYPTO_PERP, STATUS_HELPER,
       "Shared market-regime detection service for the Throne strategies; it trades nothing itself.", family="throne", helper_role="SHARED_LIBRARY"),
    _c("throne/ti", "Throne Vendored Indicators", DESK_TREND, (_BN, _HL), AC_CRYPTO_PERP, STATUS_HELPER,
       "Vendored indicator code from the Throne crypto bot, read-only; it trades nothing itself.", family="throne", helper_role="SHARED_LIBRARY"),
    _c("throne/types", "Throne Type Definitions", DESK_TREND, (_BN, _HL), AC_CRYPTO_PERP, STATUS_HELPER,
       "Shared type definitions for the Throne strategy system; it trades nothing itself.", family="throne", helper_role="SHARED_LIBRARY"),
    _c("throne/strategies/breakout_strategy", "Throne Breakout", DESK_TREND, (_BN, _HL), AC_CRYPTO_PERP, STATUS_CLOSED,
       "A vendored price breakout rule that lost after costs in the Throne audit, so it is archived.",
       family="throne", closed_reason="Fails after costs (docs/THRONE_AUDIT.md)."),
    _c("throne/strategies/liquidity_sweep", "Throne Liquidity Sweep", DESK_TREND, (_BN, _HL), AC_CRYPTO_PERP, STATUS_CLOSED,
       "A vendored stop-run reversal rule that lost after costs in the Throne audit, so it is archived.",
       family="throne", closed_reason="Fails after costs (docs/THRONE_AUDIT.md)."),
    _c("throne/strategies/mean_reversion_strategy", "Throne Mean Reversion", DESK_TREND, (_BN, _HL), AC_CRYPTO_PERP, STATUS_CLOSED,
       "A vendored mean-reversion rule that lost after costs in the Throne audit, so it is archived.",
       family="throne", closed_reason="Fails after costs (docs/THRONE_AUDIT.md)."),
    _c("throne/strategies/momentum_strategy", "Throne Momentum", DESK_TREND, (_BN, _HL), AC_CRYPTO_PERP, STATUS_CLOSED,
       "A vendored momentum rule that came closest but still lost after costs in the Throne audit, so it is archived.",
       family="throne", closed_reason="Fails after costs, closest of seven (docs/THRONE_AUDIT.md)."),
    _c("throne/strategies/scalping_strategy", "Throne Scalper", DESK_TREND, (_BN, _HL), AC_CRYPTO_PERP, STATUS_CLOSED,
       "A vendored short-term scalping rule that lost after costs in the Throne audit, so it is archived.",
       family="throne", closed_reason="Fails after costs (docs/THRONE_AUDIT.md)."),
    _c("throne/strategies/sr_fibo_wrapper", "Throne Support-Resistance Fibonacci", DESK_TREND, (_BN, _HL), AC_CRYPTO_PERP, STATUS_CLOSED,
       "A vendored support, resistance and Fibonacci rule that lost after costs in the Throne audit, so it is archived.",
       family="throne", closed_reason="Fails after costs (docs/THRONE_AUDIT.md)."),
    _c("throne/strategies/trend_continuation", "Throne Trend Continuation", DESK_TREND, (_BN, _HL), AC_CRYPTO_PERP, STATUS_CLOSED,
       "A vendored trend-continuation rule that lost after costs in the Throne audit, so it is archived.",
       family="throne", closed_reason="Fails after costs (docs/THRONE_AUDIT.md)."),
    # ---------------- desk engines ----------------
    _c("rates/usd_rate_map", "Rate Desk USD Box-Spread Map (R1-R3)", DESK_RATE, (_IB, _DER, _YLD, _HL), AC_RATES, STATUS_PAPER_SLEEVE,
       "Maps the cheapest USD borrowing and lending rate from European box spreads and lending markets and finances sleeves at it, earning the spread between what borrowers pay and the box rate."),
    _c("sessions/session_desk", "Session Desk (S1-S3)", DESK_SESSION, (_HL, _MT5, _BN), AC_MULTI, _AUTO,
       "Splits returns into overnight and intraday sessions and trades the session where a clientele reliably pushes price, including the maker-only late-UTC hour drift."),
    _c("liq_desk/cascade_and_radar", "Liquidation Map and Manipulation Radar (O2/O4)", DESK_LIQ_ORACLE, (_HL, _BN), AC_CRYPTO_PERP, STATUS_PAPER_SLEEVE,
       "Follows liquidation cascades toward the next cluster on the public Hyperliquid map and flags thin-market manipulation so APEX never holds into it."),
    _c("ground_truth/thermal_and_onchain", "Ground-Truth Thermal and On-Chain Desk (G1-G3)", DESK_GROUND_TRUTH, (_HL, _MT5, _BN), AC_MULTI, STATUS_PAPER_SLEEVE,
       "Trades public physical and on-chain evidence such as data-centre heat, grid load and team-wallet moves before slower markets price them in."),
    # ---------------- apex/meme_desk ----------------
    _c("meme_desk/copy_grad_rot", "Meme Copy, Graduation and Rot Signals", DESK_MEME, (_SOL, _HL, _BN), AC_MEME, STATUS_PAPER_SLEEVE,
       "Causal wallet-copy, launchpad graduation, listing and supply-pressure signals that buy early momentum or short rotting tokens against late retail buyers."),
    _c("meme_desk/recorder", "Meme Launch Recorder", DESK_MEME, (_SOL,), AC_MEME, STATUS_HELPER,
       "Appends and replays normalised public launch and market observations; it trades nothing itself.", helper_role="DATA_RECORDER"),
    _c("meme_desk/shadow_runner", "Meme Shadow Replay Runner", DESK_MEME, (_SOL, _HL), AC_MEME, STATUS_HELPER,
       "Single-writer shadow replay of the meme desk books on point-in-time public quotes; it trades nothing itself.", helper_role="SHADOW_RUNNER"),
    _c("meme_desk/kill_rule", "Meme Module CUSUM Kill Rule", DESK_MEME, (_SOL,), AC_MEME, STATUS_HELPER,
       "One-sided CUSUM per meme module on net P&L per trade with a one-day cooldown, used by the shadow runner; it trades nothing itself.",
       helper_role="RISK_GUARD"),
    _c("meme_desk/sniper_engine", "Meme Sniper Entry and Exit Plans (M1/M2/M7)", DESK_MEME, (_SOL,), AC_MEME, STATUS_PAPER_SLEEVE,
       "Plans paper entries on fresh token launches and executable exits, buying from the launch curve before late retail buyers arrive."),
    # ---------------- desk modules that were classified by the AST heuristic until Wave 62 ----------------
    # These rows pin the class each module already had (desk, venues and asset class equal the heuristic's, so the
    # rail binding, Rust coverage and the apex/live/top_profit_live_dispatcher.py active mirror are unchanged). Their
    # explicit live-rail binding is in CURATED_STRATEGY_LIVE_RAIL_MAP.
    _c("ground_truth/g1_g3_public_recorders", "G1 Thermal STAC Catalog and G3 Grid Queue Recorder", DESK_GROUND_TRUTH, (_HL,), AC_MULTI, _AUTO,
       "Builds the G1 data-centre satellite-thermal site catalog and the G3 public grid interconnection-queue record with point-in-time causality for the Ground-Truth desk."),
    _c("liq_desk/o1_liquidator_shadow", "O1 Flash-Loan Liquidator Shadow Scorer", DESK_LIQ_ORACLE, (_HL, _EVM), AC_DEFI, _AUTO,
       "Scores underwater loans on Solana and EVM lending protocols for a flash-loan liquidation, earning the protocol's liquidation bonus from borrowers who let their health factor fall."),
    _c("liq_desk/o2_o4_cascade_and_radar", "O2 Registered Cascade Trials and O4 Self-Defence", DESK_LIQ_ORACLE, (_HL, _EVM), AC_DEFI, _AUTO,
       "Registers and evaluates the two O2 Hyperliquid liquidation-cascade continuation trials with matched random-level controls, behind the O4 manipulation-radar veto."),
    _c("liq_desk/o3_oracle_lag_analyzer", "O3 Oracle-Lag Net Fill Edge Analyzer", DESK_LIQ_ORACLE, (_HL, _EVM), AC_DEFI, _AUTO,
       "Measures Pyth and Chainlink oracle lag per feed and protocol and the no-mid-fill edge against an executable CEX quote, taking the other side of protocols that price off a stale oracle."),
    _c("meme_desk/deployer_graph", "Meme Deployer Funding-Graph Reputation", DESK_MEME, (_SOL, _HL), AC_MEME, _AUTO,
       "Clusters launch deployers by a cross-chain three-hop funding graph and scores factory-network reputation so the desk refuses tokens from known dump factories."),
    _c("meme_desk/m7_m10_expansion_engine", "Meme M7-M10 Expansion and H1/H2 Shield", DESK_MEME, (_SOL, _HL), AC_MEME, _AUTO,
       "Multi-launchpad block-0 sniping and the M8-M10 meme signals, gated by the H1 wash-volume and H2 bundler-overhang shield, buying ahead of late retail on launch curves."),
    _c("meme_desk/meme_desk_suite", "Unified Meme Desk Suite (M1-M10)", DESK_MEME, (_SOL, _HL), AC_MEME, _AUTO,
       "Runs every meme desk signal M1-M10 through one exact-Decimal cost model and causal proof, the desk's combined paper book."),
    _c("meme_desk/meme_recorder", "Multi-Launchpad Mint Tape Recorder", DESK_MEME, (_SOL, _HL), AC_MEME, STATUS_HELPER,
       "Append-only recorder of new mints and their first 120 seconds of tape across launchpads; it trades nothing itself.", helper_role="DATA_RECORDER"),
    _c("sessions/s3_selection", "S3 Session Selection Study (Walk-Forward, PBO)", DESK_SESSION, (_HL, _MT5, _BN), AC_MULTI, STATUS_HELPER,
       "Registered research study that picks the S3 session by purged walk-forward with a CSCV PBO and a random-pick control; the S3 strategy itself is the Session Desk row.", helper_role="STUDY_RUNNER"),
    _c("strategies/w49_14c_closure_suite", "Section 14C Top-10 Closure Suite", DESK_TREND, (_HL, _BN), AC_CRYPTO_PERP, _AUTO,
       "Implements the open Section 14C closure items, from buy-the-breakers and the absorption gate to stop throttles and stat-arb, each with its own holdout and causality proof."),
    # ---------------- Wave 61 recorders, shadow logs, alert writers, feed bridges and replay books (infrastructure) ----
    # None of these decides a trade: each records, converts, labels or replays evidence for a strategy that already has
    # its own row (O1-O4, M1-M10/H1-H2, R1-R3). Counting them as strategies double-counts the desk.
    _c("liq_desk/o1_liquidation_shadow_log", "O1 Realized-Liquidation Shadow Log", DESK_LIQ_ORACLE, (_EVM,), AC_DEFI, STATUS_HELPER,
       "Logs liquidations that really happened on chain and whether a transaction from APEX would have landed first, the outcome side of the O1 shadow scorer; it trades nothing itself.",
       helper_role="SHADOW_LOG"),
    _c("liq_desk/o2_liq_map_adapter", "O2 Liquidation-Map Snapshot Adapter", DESK_LIQ_ORACLE, (_HL,), AC_CRYPTO_PERP, STATUS_HELPER,
       "Converts recorded public Hyperliquid liquidation-map snapshots into the O2 engine's inputs and records what the engine would have said; it trades nothing itself.",
       helper_role="FEED_ADAPTER"),
    _c("liq_desk/o3_oracle_lag_recorder", "O3 Oracle-Lag Recorder", DESK_LIQ_ORACLE, (_EVM, _BN, _CB), AC_DEFI, STATUS_HELPER,
       "Records public oracle prices against an executable exchange bid and ask so the O3 analyzer runs on measured lag; it trades nothing itself.",
       helper_role="DATA_RECORDER"),
    _c("liq_desk/o4_alert_writer", "O4 Manipulation-Radar Alert Writer", DESK_LIQ_ORACLE, (_HL,), AC_CRYPTO_PERP, STATUS_HELPER,
       "Writes the O4 manipulation alert file the order gate reads to block opening orders in a market under attack (shadow path by default); it trades nothing itself.",
       helper_role="RISK_ALERT_WRITER"),
    _c("meme_desk/feed_frame_bridge", "Meme Relay Feed-Frame Bridge", DESK_MEME, (_SOL,), AC_MEME, STATUS_HELPER,
       "Read-only bridge from the Solana relay's feed frames to the Python meme shield and recorder rows; it trades nothing itself.",
       helper_role="FEED_BRIDGE"),
    _c("meme_desk/listing_recorder", "Exchange Listing Announcement Recorder", DESK_MEME, (_BN, _UP, _BY, _OKX, _CB), AC_CRYPTO_SPOT, STATUS_HELPER,
       "Records public exchange listing announcements with publication and receipt times so listing-latency claims can be measured; it trades nothing itself.",
       helper_role="DATA_RECORDER"),
    _c("meme_desk/shield_outcomes", "Meme Shield Dead-at-24h Labeller", DESK_MEME, (_SOL,), AC_MEME, STATUS_HELPER,
       "Labels recorded mints dead or alive at 24 hours and runs the meme shield calibration gate on them; it trades nothing itself.",
       helper_role="OUTCOME_LABELLER"),
    _c("meme_desk/wash_bundler_tape", "H1/H2 Raw-Tape Feature Extractor", DESK_MEME, (_SOL,), AC_MEME, STATUS_HELPER,
       "Computes the H1 wash-volume and H2 bundler-unload inputs from the raw trade tape for the existing shield scorers; it trades nothing itself.",
       helper_role="FEATURE_EXTRACTOR"),
    _c("rates/r1_supplement_feeds", "R1 OKX Funding Supplement Feed", DESK_RATE, (_OKX,), AC_RATES, STATUS_HELPER,
       "Adds OKX public perp funding quotes to the hourly R1 USD rate-map recorder; it trades nothing itself.",
       helper_role="DATA_RECORDER"),
    _c("rates/r2_paper_book", "R2 Rate-Arbitrage Replay Book", DESK_RATE, (_IB, _DER, _YLD, _HL), AC_RATES, STATUS_HELPER,
       "Replays the R2 decision of the Rate Desk row through the recorded R1 rate-map history with stresses and a random-entry control; it holds no strategy of its own.",
       helper_role="REPLAY_HARNESS"),
    # ---------------- apex/carry_exec (Lane B live-path carry executor: catalogued only) ----------------
    _c("carry_exec/binance_spot", "Pair Executor Binance Spot Client", DESK_CARRY, (_BN,), AC_CRYPTO_SPOT, STATUS_HELPER,
       "Binance spot client for the Lane B carry pair executor that never resends an order; catalogued only, never imported here.", helper_role="VENUE_CLIENT"),
    _c("carry_exec/engine", "Binance Spot / HL Perp Carry Pair Engine", DESK_CARRY, (_BN, _HL), AC_BASIS, STATUS_LIVE_CORE,
       "Pure core of the Lane B pair executor that holds Binance spot against a short Hyperliquid perp to collect funding from leveraged longs, behind the owner production gate."),
    _c("carry_exec/executor", "Pair Executor I/O Loop", DESK_CARRY, (_BN, _HL), AC_BASIS, STATUS_HELPER,
       "Journal, replay, reconcile and kill-switch loop around the pure pair engine; catalogued only, never imported here.", helper_role="EXECUTION_PLUMBING"),
    _c("carry_exec/live_runner", "Pair Executor Stage 2 Runner Daemon", DESK_CARRY, (_BN, _HL), AC_BASIS, STATUS_HELPER,
       "Disarmed-by-default daemon that wraps the pair executor and engine with run modes, boot reconciliation, the fleet kill switch and status telemetry; it adds no strategy of its own and is never imported here.", helper_role="EXECUTION_PLUMBING"),
    _c("carry_exec/gate", "Pair Executor Production Gate", DESK_CARRY, (_BN, _HL), AC_BASIS, STATUS_HELPER,
       "Declares where the pair executor may send orders and the owner's production gate; catalogued only, never imported here.", helper_role="EXECUTION_PLUMBING"),
    _c("carry_exec/hl_perp", "Pair Executor HL Perp Leg", DESK_CARRY, (_HL,), AC_CRYPTO_PERP, STATUS_HELPER,
       "The Hyperliquid perp leg of the pair on the existing desk order path; catalogued only, never imported here.", helper_role="VENUE_CLIENT"),
    _c("carry_exec/sim", "Pair Executor Venue Simulator", DESK_CARRY, (_BN, _HL), AC_BASIS, STATUS_HELPER,
       "Deterministic simulator of both venues for the pair executor's tests; it trades nothing itself.", helper_role="SIMULATOR"),
    _c("carry_exec/venue_adapters", "Pair Executor OKX and Bybit Venue Adapters", DESK_CARRY, (_OKX, _BY), AC_CRYPTO_PERP, STATUS_HELPER,
       "OKX and Bybit linear-perp leg parity adapters and read-only transfer advisory for the Lane B pair executor; catalogued only, never imported here.", helper_role="VENUE_CLIENT"),
    _c("carry_exec/ws_book_cache", "Pair Executor WebSocket Orderbook Cache", DESK_CARRY, (_BN, _HL), AC_BASIS, STATUS_HELPER,
       "Low-latency WebSocket L1/L2 orderbook snapshot cache helper for the Lane B carry pair executor; trades nothing itself and is never imported here.", helper_role="SUPPORT_HELPER"),
)

CURATED_CATALOG: Mapping[str, CatalogSpec] = MappingProxyType({row.key: row for row in _CATALOG_ROWS})
CURATED_CLOSED_FAMILIES: frozenset[str] = frozenset(
    row.family for row in _CATALOG_ROWS if row.status == STATUS_CLOSED and row.family
)
ALL_CLOSED_FAILED_FAMILIES: frozenset[str] = frozenset(RADAR_CLOSED_FAILED_FAMILIES) | CURATED_CLOSED_FAMILIES
# Full strategy ids of archived modules (module stems such as "engine" are too generic to match on).
CLOSED_STRATEGY_IDS: frozenset[str] = frozenset(
    row.key.replace("/", ".") for row in _CATALOG_ROWS if row.status == STATUS_CLOSED
)

# ---------------------------------------------------------------------------
# AST-only module scanning
# ---------------------------------------------------------------------------

_WORD_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_HELPER_STEM_RE = re.compile(
    r"^(?:run_.*|.*_data|data|io|.*_io|loader|loaders|recorder|.*_recorder|report|.*_report|types|base|"
    r"fees|fills|costs|params|stats|ticks|sim|utils?|helpers?|features|indicators|controls|config|schema|constants|"
    # Wave 62: infrastructure stems (recorders, shadow logs, alert writers, feed bridges, adapters, replay harnesses,
    # status feeds, readiness doctors, outcome labellers) are never strategies, even before a catalog row exists.
    r".*_recorders|.*_log|.*_writer|.*_bridge|.*_feeds?|.*_adapter|.*_replay|.*_doctor|.*_status|.*_outcomes)$"
)
_DESK_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("meme", DESK_MEME), ("pump", DESK_MEME), ("liquidat", DESK_LIQ_ORACLE), ("oracle", DESK_LIQ_ORACLE),
    ("flash", DESK_LIQ_ORACLE), ("mev", DESK_LIQ_ORACLE), ("box", DESK_RATE), ("rate", DESK_RATE),
    ("option", DESK_RATE), ("vol", DESK_RATE), ("thermal", DESK_GROUND_TRUTH), ("ground", DESK_GROUND_TRUTH),
    ("session", DESK_SESSION), ("overnight", DESK_SESSION), ("predict", DESK_PREDICTION), ("weather", DESK_PREDICTION),
    ("twap", DESK_FLOW), ("peg", DESK_FLOW), ("flow", DESK_FLOW), ("fade", DESK_FADE_SHOCKS),
    ("shock", DESK_FADE_SHOCKS), ("carry", DESK_CARRY), ("funding", DESK_CARRY), ("basis", DESK_CARRY),
)
_DESK_DEFAULT_VENUES: Mapping[str, tuple[str, ...]] = MappingProxyType({
    DESK_TREND: (_HL, _BN), DESK_CARRY: (_HL, _BN), DESK_FADE_SHOCKS: (_HL,), DESK_MEME: (_SOL, _HL),
    DESK_LIQ_ORACLE: (_HL, _EVM), DESK_RATE: (_IB, _DER), DESK_GROUND_TRUTH: (_HL,), DESK_SESSION: (_HL, _MT5),
    DESK_PREDICTION: (_PM,), DESK_FLOW: (_HL, _BN),
})
_DESK_DEFAULT_ASSET: Mapping[str, str] = MappingProxyType({
    DESK_TREND: AC_CRYPTO_PERP, DESK_CARRY: AC_CRYPTO_PERP, DESK_FADE_SHOCKS: AC_CRYPTO_PERP, DESK_MEME: AC_MEME,
    DESK_LIQ_ORACLE: AC_DEFI, DESK_RATE: AC_RATES, DESK_GROUND_TRUTH: AC_MULTI, DESK_SESSION: AC_MULTI,
    DESK_PREDICTION: AC_PRED, DESK_FLOW: AC_CRYPTO_PERP,
})


@dataclass(frozen=True)
class ModuleFacts:
    """What the AST says about one module. Never contains source text."""

    rel_key: str
    module_path: str
    parse_ok: bool
    line_count: int
    top_level_defs: int
    declares_paper_shadow_only: bool
    declares_live_order_capable_false: bool
    native_hooks: tuple[str, ...]
    source_fingerprint: str
    doc_first_sentence: str
    wave33_overlay_markers: tuple[str, ...] = ()
    declared_rust_kernels: tuple[str, ...] = ()


_FACTS_CACHE: dict[tuple[str, str], ModuleFacts] = {}


def _const_assign(tree: ast.Module, name: str) -> Any:
    for node in tree.body:
        target: ast.AST | None = None
        value: ast.AST | None = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign):
            target, value = node.target, node.value
        if isinstance(target, ast.Name) and target.id == name and isinstance(value, ast.Constant):
            return value.value
    return None


def _detect_native_hooks(tree: ast.Module) -> tuple[str, ...]:
    parts: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            parts.append(node.id)
        elif isinstance(node, ast.Attribute):
            parts.append(node.attr)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            parts.append(node.name)
        elif isinstance(node, ast.arg):
            parts.append(node.arg)
        elif isinstance(node, ast.keyword) and node.arg:
            parts.append(node.arg)
        elif isinstance(node, ast.alias):
            parts.append(node.name)
            if node.asname:
                parts.append(node.asname)
        elif isinstance(node, ast.ImportFrom) and node.module:
            parts.append(node.module)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            parts.append(node.value[:20_000])
    corpus = " ".join(parts).lower()
    words = frozenset(w for w in _WORD_SPLIT_RE.split(corpus) if w)
    found: list[str] = []
    for flag in UPGRADE_FLAGS:
        for marker in NATIVE_HOOK_MARKERS[flag]:
            hit = marker in corpus if len(marker) >= 5 else marker in words
            if hit:
                found.append(flag)
                break
    return tuple(found)


def _detect_wave33_overlay_markers(tree: ast.Module) -> tuple[str, ...]:
    """Detect module-level Wave 33 native overlay constants (= True) and functions via AST only."""
    found: list[str] = []
    for const_name in WAVE33_OVERLAY_CONSTANTS:
        if _const_assign(tree, const_name) is True:
            found.append(const_name)
    top_funcs = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    for fn_name in WAVE33_OVERLAY_FUNCTIONS:
        if fn_name in top_funcs:
            found.append(fn_name)
    return tuple(found)


def _detect_declared_rust_kernels(tree: ast.Module) -> tuple[str, ...]:
    """Detect module-level ``RUST_KERNELS = (...)`` string literals filtered strictly to ``RUST_KERNEL_IDS``."""
    valid = frozenset(RUST_KERNEL_IDS)
    found: set[str] = set()
    for node in tree.body:
        target: ast.AST | None = None
        value: ast.AST | None = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign):
            target, value = node.target, node.value
        if isinstance(target, ast.Name) and target.id == "RUST_KERNELS" and isinstance(value, (ast.Tuple, ast.List)):
            for elt in value.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str) and elt.value in valid:
                    found.add(elt.value)
    return tuple(k for k in RUST_KERNEL_IDS if k in found)


def _first_sentence(doc: str) -> str:
    text = " ".join(doc.split())
    if not text:
        return ""
    match = re.search(r"(.+?[.!?])(?:\s|$)", text)
    sentence = match.group(1) if match else text
    return sentence[:300]


def _scan_module(path: Path, rel_key: str, module_path: str) -> ModuleFacts | None:
    """AST-scan one file. Returns None for symlinks or files that are too large."""
    if path.is_symlink() or not path.is_file():
        return None
    raw = path.read_bytes()
    if len(raw) > _MAX_SOURCE_BYTES:
        return None
    digest = hashlib.sha256(raw).hexdigest()
    cached = _FACTS_CACHE.get((module_path, digest))
    if cached is not None:
        return cached
    text = raw.decode("utf-8", errors="replace")
    line_count = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
    try:
        tree = ast.parse(text, filename=module_path)
    except (SyntaxError, ValueError):
        facts = ModuleFacts(rel_key, module_path, False, line_count, 0, False, False, (), digest[:16], "", ())
        _FACTS_CACHE[(module_path, digest)] = facts
        return facts
    defs = sum(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) for n in tree.body)
    facts = ModuleFacts(
        rel_key=rel_key,
        module_path=module_path,
        parse_ok=True,
        line_count=line_count,
        top_level_defs=defs,
        declares_paper_shadow_only=_const_assign(tree, "PAPER_SHADOW_ONLY") is True,
        declares_live_order_capable_false=_const_assign(tree, "LIVE_ORDER_CAPABLE") is False,
        native_hooks=_detect_native_hooks(tree),
        source_fingerprint=digest[:16],
        doc_first_sentence=_first_sentence(ast.get_docstring(tree) or ""),
        wave33_overlay_markers=_detect_wave33_overlay_markers(tree),
        declared_rust_kernels=_detect_declared_rust_kernels(tree),
    )
    _FACTS_CACHE[(module_path, digest)] = facts
    return facts


def discover_strategy_modules(repo_root: Path | str, *, include_subpackages: bool = True) -> list[tuple[str, str, Path]]:
    """List ``(rel_key, module_path, file)`` for every scannable module, sorted, inside ``repo_root``."""
    root = Path(repo_root).resolve()
    apex_dir = root / "apex"
    out: list[tuple[str, str, Path]] = []
    for dname in SCAN_DIRS:
        base = apex_dir / dname
        if not base.is_dir() or base.is_symlink():
            continue
        candidates = sorted(base.glob("*.py"))
        if include_subpackages:
            for sub in sorted(base.iterdir()):
                if sub.is_dir() and not sub.is_symlink() and not sub.name.startswith((".", "_")):
                    candidates.extend(sorted(sub.glob("*.py")))
        for path in candidates:
            if path.name == "__init__.py" or path.is_symlink():
                continue
            resolved = path.resolve()
            try:
                rel = resolved.relative_to(apex_dir.resolve())
            except ValueError:
                continue  # never follow a path out of the repo
            rel_key = rel.with_suffix("").as_posix()
            out.append((rel_key, "apex/" + rel.as_posix(), resolved))
    out.sort(key=lambda item: item[0])
    return out


# ---------------------------------------------------------------------------
# Viewer-safe text helpers
# ---------------------------------------------------------------------------

_URL_RE = re.compile(r"(?:https?|wss?|ftp)://", re.IGNORECASE)
_EVM_ADDRESS_RE = re.compile(r"(?<![0-9A-Za-z])0[xX][0-9a-fA-F]{40}(?![0-9A-Za-z])")
_HEX64_RE = re.compile(r"(?<![0-9A-Za-z])(?:0[xX])?[0-9a-fA-F]{64}(?![0-9A-Za-z])")
_BASE58_LONG_RE = re.compile(r"(?<![0-9A-Za-z])[1-9A-HJ-NP-Za-km-z]{32,44}(?![0-9A-Za-z])")
_SECRET_VALUE_RE = re.compile(
    r"(?:sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|"
    r"AKIA[0-9A-Z]{16}|Bearer\s+[A-Za-z0-9._~+/=-]{12,}|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----)",
    re.IGNORECASE,
)
_HOST_PATH_RE = re.compile(r"(?:\b[A-Za-z]:[\\/]|\\\\|/(?:home|Users|root|tmp|var|etc|mnt)/|\\Users\\|AppData)")
_FORBIDDEN_KEY_NAMES: frozenset[str] = frozenset({
    "apikey", "apisecret", "secretkey", "privatekey", "privkey", "signingkey", "walletkey", "mevkey",
    "secret", "secrets", "password", "passphrase", "seed", "seedphrase", "mnemonic", "token",
    "credentials", "accesstoken", "refreshtoken", "bearertoken", "authorization", "sessiontoken",
    "customerfunds", "clientfunds", "customerorder", "clientorder", "mainnetarmed", "rawaddress", "walletaddress",
})
_SANITIZE_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:https?|wss?|ftp)://\S+", re.IGNORECASE), _EVM_ADDRESS_RE, _HEX64_RE, _SECRET_VALUE_RE,
    re.compile(r"(?:\b[A-Za-z]:[\\/]|/(?:home|Users|root)/)\S*"),
)


def _is_base58_address(token: str) -> bool:
    """A Solana-style address mixes upper case, lower case and digits; hex digests never do."""
    return (
        any(ch.isupper() for ch in token)
        and any(ch.islower() for ch in token)
        and any(ch.isdigit() for ch in token)
    )


def _has_base58_address(text: str) -> bool:
    return any(_is_base58_address(m.group(0)) for m in _BASE58_LONG_RE.finditer(text))


def _sanitize_text(text: str, max_len: int = 300) -> str:
    clean = text
    for pat in _SANITIZE_RES:
        clean = pat.sub("[redacted]", clean)
    clean = _BASE58_LONG_RE.sub(lambda m: "[redacted]" if _is_base58_address(m.group(0)) else m.group(0), clean)
    clean = _CONTROL_CHAR_RE.sub(" ", clean)
    return " ".join(clean.split())[:max_len]


def find_viewer_safety_violations(payload: Any, path: str = "$") -> list[str]:
    """Audit a payload for floats, secrets, URLs, host paths, raw wallets and unlabeled hashes."""
    out: list[str] = []
    if isinstance(payload, float):
        out.append(f"FLOAT_FORBIDDEN:{path}")
    elif isinstance(payload, str):
        if _URL_RE.search(payload):
            out.append(f"RAW_URL:{path}")
        if _EVM_ADDRESS_RE.search(payload):
            out.append(f"RAW_EVM_ADDRESS:{path}")
        if _SECRET_VALUE_RE.search(payload):
            out.append(f"SECRET_LITERAL:{path}")
        if _HOST_PATH_RE.search(payload):
            out.append(f"HOST_PATH:{path}")
        if _has_base58_address(payload):
            out.append(f"RAW_BASE58_ADDRESS:{path}")
        if not path.endswith("_sha256") and _HEX64_RE.search(payload):
            out.append(f"UNLABELED_HEX64:{path}")
    elif isinstance(payload, Mapping):
        for key, val in payload.items():
            key_s = str(key)
            norm = re.sub(r"[^a-z0-9]", "", key_s.lower())
            if not isinstance(key, str) or norm in _FORBIDDEN_KEY_NAMES or _EVM_ADDRESS_RE.search(key_s):
                out.append(f"FORBIDDEN_KEY:{path}.{key_s}")
            out.extend(find_viewer_safety_violations(val, f"{path}.{key_s}"))
    elif isinstance(payload, (list, tuple)):
        for idx, item in enumerate(payload):
            out.extend(find_viewer_safety_violations(item, f"{path}[{idx}]"))
    elif payload is not None and not isinstance(payload, (bool, int)):
        out.append(f"UNSUPPORTED_JSON_TYPE:{path}:{type(payload).__name__}")
    return out


# ---------------------------------------------------------------------------
# Registry construction
# ---------------------------------------------------------------------------


def _heuristic_spec(rel_key: str, facts: ModuleFacts) -> CatalogSpec:
    """Classify a module that has no curated row yet (new files). Conservative by design."""
    stem = rel_key.rsplit("/", 1)[-1]
    # Word-start matching on the module name and docstring only: the folder name
    # ("strategies") must not leak keywords such as "rate".
    corpus = f"{stem.replace('_', ' ')} {facts.doc_first_sentence}".lower()
    desk = DESK_TREND
    for kw, kw_desk in _DESK_KEYWORDS:
        if re.search(rf"\b{re.escape(kw)}", corpus):
            desk = kw_desk
            break
    if rel_key.startswith("meme_desk/"):
        desk = DESK_MEME
    elif rel_key.startswith("liq_desk/"):
        desk = DESK_LIQ_ORACLE
    elif rel_key.startswith("rates/"):
        desk = DESK_RATE
    elif rel_key.startswith("sessions/"):
        desk = DESK_SESSION
    elif rel_key.startswith("ground_truth/"):
        desk = DESK_GROUND_TRUTH
    elif rel_key.startswith("carry_exec/"):
        desk = DESK_CARRY
    helper = bool(_HELPER_STEM_RE.match(stem)) or not facts.parse_ok or facts.top_level_defs == 0
    if rel_key.startswith("carry_exec/") and not helper:
        status = STATUS_LIVE_CORE
    else:
        status = STATUS_HELPER if helper else _AUTO
    name = " ".join(part.capitalize() for part in stem.split("_") if part) or stem
    summary = _sanitize_text(facts.doc_first_sentence, 280)
    if not summary:
        summary = f"Uncatalogued module {stem} discovered by AST scan; awaiting a plain-English row."
    if not summary.endswith((".", "!", "?")):
        summary += "."
    return CatalogSpec(
        key=rel_key,
        human_name=name,
        desk=desk,
        venues=_DESK_DEFAULT_VENUES[desk],
        asset_class=_DESK_DEFAULT_ASSET[desk],
        status=status,
        summary=summary,
        helper_role="AST_HEURISTIC_HELPER" if status == STATUS_HELPER else "",
    )


def _lane_for(rel_key: str) -> str:
    if rel_key.startswith(LANE_B_SCAN_PREFIXES):
        return LANE_B
    if rel_key in LIVE_REACHABLE_ALPHA:
        return LANE_LIVE_REACHABLE
    return LANE_A


def _rust_kernels_for(
    venues: Iterable[str],
    desk: str,
    *,
    rel_key: str = "",
    declared_kernels: Iterable[str] = (),
) -> list[str]:
    kernels: set[str] = set()
    for venue in venues:
        kernels.update(VENUE_RUST_KERNELS.get(venue, ()))
    if desk == DESK_MEME:
        kernels.add("meme_shield")
    declared_valid = [k for k in declared_kernels if k in RUST_KERNEL_IDS]
    if declared_valid:
        kernels.update(declared_valid)
        kernels.update(STRATEGY_RUST_KERNELS.get(rel_key, ()))
    return [k for k in RUST_KERNEL_IDS if k in kernels]


def _build_entry(spec: CatalogSpec, facts: ModuleFacts, *, curated: bool) -> dict[str, Any]:
    for venue in spec.venues:
        if is_hard_blocked_venue(venue) or venue not in GLOBAL_VENUE_IDS:
            raise UniversalAdapterError("INVALID_CATALOG_VENUE", f"{spec.key} lists a venue outside the 15-venue matrix")
    if spec.desk not in MASTER_DESKS:
        raise UniversalAdapterError("INVALID_CATALOG_DESK", f"{spec.key} has an unknown desk")
    if spec.asset_class not in VALID_ASSET_CLASSES:
        raise UniversalAdapterError("INVALID_CATALOG_ASSET_CLASS", f"{spec.key} has an unknown asset class")
    native = set(facts.native_hooks)
    status = spec.status
    if status == _AUTO:
        status = STATUS_NATIVE if len(native) >= NATIVE_HOOK_MIN_FLAGS else STATUS_WRAPPER
    if status not in LIFECYCLE_STATUSES:
        raise UniversalAdapterError("INVALID_CATALOG_STATUS", f"{spec.key} has an unknown status")
    active = status in ACTIVE_STATUSES
    applied = {flag: active for flag in UPGRADE_FLAGS}
    if active:
        sources = {flag: (SRC_NATIVE if flag in native else SRC_WRAPPER) for flag in UPGRADE_FLAGS}
    else:
        sources = {flag: SRC_NA for flag in UPGRADE_FLAGS}
    kernels = _rust_kernels_for(
        spec.venues,
        spec.desk,
        rel_key=spec.key,
        declared_kernels=facts.declared_rust_kernels,
    )
    if status == STATUS_LIVE_CORE:
        wrapper_scope = "SHADOW_TWIN_ONLY"
    elif active:
        wrapper_scope = "FULL_SHADOW_POD"
    else:
        wrapper_scope = "NONE"
    strategy_id = spec.key.replace("/", ".")
    rail_binding = resolve_strategy_live_rail_binding(
        strategy_id=strategy_id,
        lifecycle_status=status,
        desk=spec.desk,
        primary_venues=spec.venues,
        asset_class=spec.asset_class,
    )
    return {
        "strategy_id": strategy_id,
        "module_path": facts.module_path,
        "human_name": spec.human_name,
        "plain_english_summary": spec.summary,
        "desk": spec.desk,
        "desk_name": MASTER_DESKS[spec.desk],
        "primary_venues": list(spec.venues),
        "display_venues": [display_venue_tag(v) for v in spec.venues],
        "asset_class": spec.asset_class,
        "lifecycle_status": status,
        "is_active_strategy": active,
        "pod_modes_supported": list(POD_MODES) if active else [],
        "infra_upgrades_applied": applied,
        "infra_upgrade_sources": sources,
        "native_hooks_detected": [flag for flag in UPGRADE_FLAGS if flag in native],
        "native_hook_count": len(native),
        "has_wave33_native_overlay": bool(facts.wave33_overlay_markers),
        "wave33_overlay_markers": list(facts.wave33_overlay_markers),
        "wrapper_scope": wrapper_scope,
        "rust_kernel_ids": kernels,
        "rust_path": "RUST_KERNEL" if kernels else PYTHON_REFERENCE_PATH,
        "lane": _lane_for(spec.key),
        "family": spec.family or spec.key.rsplit("/", 1)[-1],
        "closed_reason": spec.closed_reason,
        "helper_role": spec.helper_role,
        "catalog_source": "CURATED" if curated else "AST_HEURISTIC",
        "parse_ok": facts.parse_ok,
        "line_count": facts.line_count,
        "top_level_defs": facts.top_level_defs,
        "declares_paper_shadow_only": facts.declares_paper_shadow_only,
        "declares_live_order_capable_false": facts.declares_live_order_capable_false,
        "source_fingerprint": facts.source_fingerprint,
        "target_live_rail_id": rail_binding["target_live_rail_id"],
        "target_live_rail_module": rail_binding["target_live_rail_module"],
        "target_arming_env": rail_binding["target_arming_env"],
        "live_rail_status": rail_binding["live_rail_status"],
        "quant_proof_gate": rail_binding["quant_proof_gate"],
        "arming_state": rail_binding["arming_state"],
        "live_order_capable": False,
    }


def default_repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def build_universal_strategy_registry(
    repo_root: Path | str | None = None,
    *,
    include_subpackages: bool = True,
) -> list[dict[str, Any]]:
    """Catalogue every strategy-folder module under ``repo_root`` (AST only, nothing executed)."""
    root = default_repo_root() if repo_root is None else Path(repo_root)
    entries: list[dict[str, Any]] = []
    for rel_key, module_path, path in discover_strategy_modules(root, include_subpackages=include_subpackages):
        facts = _scan_module(path, rel_key, module_path)
        if facts is None:
            continue
        spec = CURATED_CATALOG.get(rel_key)
        curated = spec is not None
        if spec is None:
            spec = _heuristic_spec(rel_key, facts)
        entries.append(_build_entry(spec, facts, curated=curated))
    entries.sort(key=lambda e: e["strategy_id"])
    return entries


def _catalog_path_hint(rel_key: str) -> str:
    return f"apex/{rel_key}.py"


def uncatalogued_strategy_modules(repo_root: Path | str | None = None) -> tuple[str, ...]:
    """Scanned modules that have no curated catalog row (they fall back to the AST heuristic), sorted."""
    root = default_repo_root() if repo_root is None else Path(repo_root)
    return tuple(rel_key for rel_key, _mp, _p in discover_strategy_modules(root) if rel_key not in CURATED_CATALOG)


def orphan_catalog_rows(repo_root: Path | str | None = None) -> tuple[str, ...]:
    """Curated catalog rows whose module is no longer on disk, sorted."""
    root = default_repo_root() if repo_root is None else Path(repo_root)
    on_disk = {rel_key for rel_key, _mp, _p in discover_strategy_modules(root)}
    return tuple(sorted(key for key in CURATED_CATALOG if key not in on_disk))


def catalog_gap_message(missing: Sequence[str] = (), orphans: Sequence[str] = ()) -> str:
    """Plain instruction for a module the catalog does not classify (or a row whose module is gone)."""
    parts: list[str] = []
    for key in missing:
        parts.append(
            f"add a catalog row for {_catalog_path_hint(key)} in apex/universal_strategy_infra_adapter.py "
            f"_CATALOG_ROWS (strategy: _AUTO or a lifecycle status; recorder/log/bridge/adapter/replay/doctor: "
            f"STATUS_HELPER with a helper_role)"
        )
    for key in orphans:
        parts.append(f"remove the catalog row for {_catalog_path_hint(key)}: the module is no longer on disk")
    return "; ".join(parts)


def catalog_derived_counts(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Estate counts derived from the curated catalog alone (no AST scan), for modules on disk.

    This is the number tests pin against instead of a literal: it moves only when a catalog row is added or
    re-classed, never silently because a file appeared. Raises ``UNCATALOGUED_STRATEGY_MODULE`` when any
    scanned module has no row (or a row has no module), naming the exact row to add or remove.
    """
    root = default_repo_root() if repo_root is None else Path(repo_root)
    missing = uncatalogued_strategy_modules(root)
    orphans = orphan_catalog_rows(root)
    if missing or orphans:
        raise UniversalAdapterError("UNCATALOGUED_STRATEGY_MODULE", catalog_gap_message(missing, orphans))
    rows = [CURATED_CATALOG[rel_key] for rel_key, _mp, _p in discover_strategy_modules(root)]
    active = [r for r in rows if r.status == _AUTO or r.status in ACTIVE_STATUSES]
    helpers = [r for r in rows if r.status == STATUS_HELPER]
    retired = [r for r in rows if r.status == STATUS_CLOSED]
    return {
        "total_modules": len(rows),
        "active_strategy_count": len(active),
        "helper_only_count": len(helpers),
        "retired_permanently_count": len(retired),
        "active_strategy_ids": tuple(sorted(r.key.replace("/", ".") for r in active)),
    }


def summarize_registry(entries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Counts by desk, status, venue and asset class, and per-flag upgrade coverage."""
    by_status = {s: 0 for s in LIFECYCLE_STATUSES}
    by_desk = {d: 0 for d in DESK_IDS}
    active_by_desk = {d: 0 for d in DESK_IDS}
    by_venue = {v: 0 for v in GLOBAL_VENUE_IDS}
    by_asset: dict[str, int] = {}
    active = [e for e in entries if e["is_active_strategy"]]
    coverage: dict[str, dict[str, Any]] = {}
    for e in entries:
        by_status[e["lifecycle_status"]] += 1
        by_desk[e["desk"]] += 1
        if e["is_active_strategy"]:
            active_by_desk[e["desk"]] += 1
        for v in e["primary_venues"]:
            by_venue[v] += 1
        by_asset[e["asset_class"]] = by_asset.get(e["asset_class"], 0) + 1
    native_total = wrapper_total = 0
    for flag in UPGRADE_FLAGS:
        covered = sum(1 for e in active if e["infra_upgrades_applied"][flag])
        native = sum(1 for e in active if e["infra_upgrade_sources"][flag] == SRC_NATIVE)
        native_total += native
        wrapper_total += covered - native
        pct = _ZERO if not active else (_D(covered) * _HUNDRED / _D(len(active)))
        coverage[flag] = {
            "covered": covered,
            "active_total": len(active),
            "native_hook": native,
            "universal_wrapper": covered - native,
            "coverage_pct": _ds(pct, _Q2),
        }
    fully_covered = bool(active) and all(all(e["infra_upgrades_applied"][f] for f in UPGRADE_FLAGS) for e in active)
    by_live_rail = {rid: 0 for rid in LIVE_RAIL_IDS}
    by_live_rail_status = {st: 0 for st in VALID_LIVE_RAIL_STATUSES}
    by_quant_proof_gate = {g: 0 for g in VALID_QUANT_PROOF_GATES}
    active_with_live_rail = 0
    for e in entries:
        lrs = e.get("live_rail_status")
        if lrs in by_live_rail_status:
            by_live_rail_status[lrs] += 1
        qpg = e.get("quant_proof_gate")
        if qpg in by_quant_proof_gate:
            by_quant_proof_gate[qpg] += 1
        if e["is_active_strategy"]:
            rid = e.get("target_live_rail_id")
            if rid in by_live_rail and lrs == LIVE_RAIL_STATUS_BUILT_DISARMED:
                by_live_rail[rid] += 1
                active_with_live_rail += 1
    active_missing_live_rail = len(active) - active_with_live_rail
    live_rails_covered = sum(1 for c in by_live_rail.values() if c > 0)
    active_rail_pct = _ZERO if not active else (_D(active_with_live_rail) * _HUNDRED / _D(len(active)))
    rust_backed_active = sum(1 for e in active if e["rust_kernel_ids"])
    py_ref_active = sum(1 for e in active if not e["rust_kernel_ids"])
    rust_backed_pct = _ZERO if not active else (_D(rust_backed_active) * _HUNDRED / _D(len(active)))
    return {
        "total_modules": len(entries),
        "active_strategy_count": len(active),
        "by_status": by_status,
        "by_desk": by_desk,
        "active_by_desk": active_by_desk,
        "by_venue": by_venue,
        "by_asset_class": dict(sorted(by_asset.items())),
        "upgrade_coverage": coverage,
        "all_active_fully_covered": fully_covered,
        "native_flag_total": native_total,
        "wrapper_flag_total": wrapper_total,
        "rust_kernel_backed_active_count": rust_backed_active,
        "python_reference_active_count": py_ref_active,
        "rust_kernel_backed_active_pct": _ds(rust_backed_pct, _Q2),
        "all_active_rust_kernel_backed": bool(active) and py_ref_active == 0,
        "curated_count": sum(1 for e in entries if e["catalog_source"] == "CURATED"),
        "heuristic_count": sum(1 for e in entries if e["catalog_source"] == "AST_HEURISTIC"),
        "parse_error_count": sum(1 for e in entries if not e["parse_ok"]),
        "empty_summary_count": sum(1 for e in entries if not e["plain_english_summary"].strip()),
        "lane_b_catalogued_count": sum(1 for e in entries if e["lane"] == LANE_B),
        "wave33_native_overlay_count": sum(1 for e in entries if e.get("has_wave33_native_overlay") is True),
        "active_with_live_rail_count": active_with_live_rail,
        "active_missing_live_rail_count": active_missing_live_rail,
        "active_live_rail_coverage_pct": _ds(active_rail_pct, _Q2),
        "retired_permanently_count": by_live_rail_status[LIVE_RAIL_STATUS_RETIRED_PERMANENTLY],
        "helper_only_count": by_live_rail_status[LIVE_RAIL_STATUS_HELPER_ONLY],
        "live_rails_covered_count": live_rails_covered,
        "live_rails_total_count": len(LIVE_RAIL_IDS),
        "by_live_rail": by_live_rail,
        "by_live_rail_status": by_live_rail_status,
        "by_quant_proof_gate": by_quant_proof_gate,
        "all_rails_disarmed_by_default": all(
            e.get("arming_state", ARMING_STATE_DISARMED) == ARMING_STATE_DISARMED for e in entries
        ),
        "execution_modes": list(EXECUTION_MODES),
        "testnet_retired": TESTNET_RETIRED,
        "mt5_live_authorized": MT5_LIVE_AUTHORIZED,
        "micro_canary_default_usd": MICRO_CANARY_DEFAULT_USD,
        "micro_canary_max_usd": MICRO_CANARY_MAX_USD,
    }


# ---------------------------------------------------------------------------
# Universal runtime wrapper: inputs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UniversalSignal:
    """A raw strategy target. Numbers are validated later so bad input fails closed into a ticket."""

    symbol: Any
    raw_weight: Any
    expected_edge_bps: Any
    price: Any
    atr_pct: Any
    venue: Any
    strategy_id: Any = None
    signal_ts_ms: Any = None
    action: Any = ACTION_NORMAL
    reduce_only: Any = False
    current_weight: Any = None
    family: Any = None
    tactic_tags: tuple[Any, ...] = ()


@dataclass(frozen=True)
class InfraTelemetry:
    """Shared Wave 26-32 telemetry the nine upgrades read. ``now_ms`` is explicit UTC epoch ms."""

    now_ms: Any
    telemetry_ts_ms: Any
    btc_price: Any
    btc_ma200: Any
    r2_box_stress_bp: Any
    bocpd_changepoint_prob: Any
    conformal_halfwidth_bps: Any
    vpin: Any
    execution_style: Any = EXEC_ALO_MAKER
    hl_cancel_priority_rtt_ms: Any = None
    hip3_growth_mode: Any = False
    o4_manipulation_alert: Any = False
    flash_loan_provider: Any = None
    flash_fee_bp: Any = None
    mt5_account_mode: Any = None
    center_book_opposite_weights: Any = None
    max_telemetry_age_ms: Any = DEFAULT_MAX_TELEMETRY_AGE_MS
    max_signal_age_ms: Any = DEFAULT_MAX_SIGNAL_AGE_MS


_SIGNAL_FIELDS = ("symbol", "raw_weight", "expected_edge_bps", "price", "atr_pct", "venue")


def coerce_signal(raw: Any, *, strategy_id: str | None = None) -> UniversalSignal:
    """Accept a ``UniversalSignal``, a mapping, or a legacy 6-tuple
    ``(symbol, raw_weight, expected_edge_bps, price, atr_pct, venue)``."""
    if isinstance(raw, UniversalSignal):
        sig = raw
    elif isinstance(raw, Mapping):
        allowed = set(UniversalSignal.__dataclass_fields__)
        unknown = [k for k in raw if k not in allowed]
        if unknown:
            raise UniversalAdapterError("UNKNOWN_SIGNAL_FIELD", f"Unknown signal fields: {sorted(map(str, unknown))[:5]}")
        missing = [k for k in _SIGNAL_FIELDS if k not in raw]
        if missing:
            raise UniversalAdapterError("MISSING_SIGNAL_FIELD", f"Missing signal fields: {missing}")
        sig = UniversalSignal(**{k: raw[k] for k in raw})
    elif isinstance(raw, (tuple, list)) and len(raw) == len(_SIGNAL_FIELDS):
        sig = UniversalSignal(*raw)
    else:
        raise UniversalAdapterError("INVALID_SIGNAL", "Signal must be UniversalSignal, a mapping or a 6-tuple")
    if strategy_id is not None and sig.strategy_id is None:
        sig = replace(sig, strategy_id=strategy_id)
    return sig


def _coerce_telemetry(raw: Any) -> InfraTelemetry:
    if isinstance(raw, InfraTelemetry):
        return raw
    if isinstance(raw, Mapping):
        allowed = set(InfraTelemetry.__dataclass_fields__)
        unknown = [k for k in raw if k not in allowed]
        if unknown:
            raise UniversalAdapterError("UNKNOWN_TELEMETRY_FIELD", f"Unknown telemetry fields: {sorted(map(str, unknown))[:5]}")
        try:
            return InfraTelemetry(**dict(raw))
        except TypeError:
            raise UniversalAdapterError("MISSING_TELEMETRY_FIELD", "Telemetry is missing required fields") from None
    raise UniversalAdapterError("INVALID_TELEMETRY", "Telemetry must be InfraTelemetry or a mapping")


# ---------------------------------------------------------------------------
# The nine upgrades as pure functions
# ---------------------------------------------------------------------------


def compute_atr4x_stop(price: Any, atr_pct: Any, side: int) -> dict[str, Any]:
    """Upgrade 1: 4x ATR(20) stop distance, clamped to [5%, 60%], as a reference stop price."""
    px = _req_dec(price, "price")
    if px <= _ZERO:
        raise UniversalAdapterError("NON_POSITIVE_PRICE", "price must be > 0")
    atr = _req_dec(atr_pct, "atr_pct", max_val=_ONE)
    if side not in (-1, 0, 1):
        raise UniversalAdapterError("INVALID_SIDE", "side must be -1, 0 or 1")
    with localcontext(_CTX):
        dist = _clamp(atr * ATR_STOP_MULT, MIN_ATR_STOP_PCT, MAX_ATR_STOP_PCT)
        stop = None if side == 0 else px * (_ONE - dist) if side > 0 else px * (_ONE + dist)
    return {
        "atr_pct": _ds(atr),
        "atr_mult": _ds(ATR_STOP_MULT, _Q2),
        "stop_distance_pct": _ds(dist),
        "stop_price_reference": _ds(stop),
        "side": side,
        "note": "reference only; the venue router rounds to venue tick precision",
    }


def compute_regime_throttle(btc_price: Any, btc_ma200: Any, r2_box_stress_bp: Any) -> tuple[Decimal, str]:
    """Upgrade 2: BTC-MA200 + R2 box stress throttle. Multipliers only ever reduce risk."""
    btc = _req_dec(btc_price, "btc_price")
    ma = _req_dec(btc_ma200, "btc_ma200")
    if btc <= _ZERO or ma <= _ZERO:
        raise UniversalAdapterError("NON_POSITIVE_PRICE", "btc_price and btc_ma200 must be > 0")
    box = _req_dec(r2_box_stress_bp, "r2_box_stress_bp", allow_negative=True, min_val=_D("-500"), max_val=_D("10000"))
    below = btc < ma
    if box >= BOX_STRESS_CRISIS_BP:
        return REGIME_CRISIS_MULT, "REGIME_CRISIS_BOX_STRESS_130BP"
    if below and box >= BOX_STRESS_CUT_BP:
        return REGIME_CRISIS_MULT, "REGIME_CRISIS_BTC_BELOW_MA200_AND_BOX_100BP"
    if box >= BOX_STRESS_CUT_BP:
        return REGIME_STRESS_MULT, "REGIME_STRESS_BOX_STRESS_100BP"
    if below:
        return REGIME_STRESS_MULT, "REGIME_STRESS_BTC_BELOW_MA200"
    return REGIME_NORMAL_MULT, "REGIME_NORMAL"


def compute_bocpd_conformal_multiplier(
    changepoint_prob: Any, conformal_halfwidth_bps: Any, net_edge_bps: Any
) -> dict[str, str]:
    """Upgrade 3: BOCPD shock attenuation x conformal uncertainty sizing, clamped to [0.15, 1.00]."""
    p = _req_dec(changepoint_prob, "bocpd_changepoint_prob", max_val=_ONE)
    width = _req_dec(conformal_halfwidth_bps, "conformal_halfwidth_bps")
    net = _req_dec(net_edge_bps, "net_edge_bps", allow_negative=True)
    with localcontext(_CTX):
        bocpd = _ONE - BOCPD_SHOCK_ATTENUATION * p
        if net <= _ZERO:
            conformal = _ZERO
        elif width == _ZERO:
            conformal = _ONE
        else:
            conformal = net / (net + width)
        combined = _clamp(bocpd * conformal, SIZE_MULT_FLOOR, SIZE_MULT_CAP)
    return {
        "bocpd_multiplier": _ds(bocpd),
        "conformal_multiplier": _ds(conformal),
        "combined_multiplier": _ds(combined),
    }


def _is_large_liquid(symbol: str) -> bool:
    base = symbol.split(":")[-1].upper()
    for suffix in ("-PERP", "USDT", "USDC", "USD", "-USD"):
        if base.endswith(suffix) and len(base) > len(suffix):
            base = base[: -len(suffix)]
            break
    return base in LARGE_LIQUID_SYMBOLS


def compute_execution_cost_gate(
    *,
    venue: str,
    symbol: str,
    expected_edge_bps: Any,
    execution_style: Any,
    vpin: Any,
    hl_cancel_priority_rtt_ms: Any = None,
    hip3_growth_mode: Any = False,
    flash_fee_bp: Any = None,
) -> dict[str, Any]:
    """Upgrade 4: maker/taker cost viability. Openings that do not beat round-trip cost are refused."""
    if venue not in EXCHANGE_REFERENCE_MATRIX:
        raise UniversalAdapterError("UNKNOWN_VENUE", "venue is not in the 15-venue matrix")
    edge = _req_dec(expected_edge_bps, "expected_edge_bps", allow_negative=True)
    toxicity = _req_dec(vpin, "vpin", max_val=_ONE)
    style = _req_str(execution_style, "execution_style").upper()
    if style not in VALID_EXECUTION_STYLES:
        raise UniversalAdapterError("INVALID_EXECUTION_STYLE", "execution_style must be ALO_MAKER or TAKER")
    growth = _req_bool(hip3_growth_mode, "hip3_growth_mode")
    spec = EXCHANGE_REFERENCE_MATRIX[venue]
    maker, taker = spec.maker_fee_bps, spec.taker_fee_bps
    notes: list[str] = []
    if venue == "hyperliquid" and ":" in symbol:
        if growth:
            maker, taker = HL_HIP3_GROWTH_MAKER_BP, HL_HIP3_GROWTH_TAKER_BP
            notes.append("HIP3_GROWTH_MODE_90PCT_FEE_CUT")
        else:
            maker, taker = HL_HIP3_STANDARD_MAKER_BP, HL_HIP3_STANDARD_TAKER_BP
            notes.append("HIP3_STANDARD_BUILDER_FEES")
    large = _is_large_liquid(symbol)
    slip = VENUE_SLIPPAGE_BP[venue][0 if large else 1]
    maker_ok = style == EXEC_ALO_MAKER
    if maker_ok and venue == "hyperliquid":
        if hl_cancel_priority_rtt_ms is None:
            maker_ok = False
            notes.append("HL_CANCEL_PRIORITY_RTT_MISSING_TAKER_COST")
        else:
            rtt = _req_dec(hl_cancel_priority_rtt_ms, "hl_cancel_priority_rtt_ms")
            if rtt > MAX_CANCEL_PRIORITY_RTT_MS:
                maker_ok = False
                notes.append("HL_CANCEL_PRIORITY_RTT_ABOVE_40MS_TAKER_COST")
            else:
                notes.append("HL_CANCEL_PRIORITY_ALO_GATE_PASS")
    if maker_ok and toxicity >= VPIN_TOXIC_THRESHOLD:
        maker_ok = False
        notes.append("VPIN_TOXIC_MAKER_UNSAFE_TAKER_COST")
    flash = _ZERO if flash_fee_bp is None else _req_dec(flash_fee_bp, "flash_fee_bp")
    with localcontext(_CTX):
        if maker_ok:
            path = EXEC_ALO_MAKER
            one_way = maker + toxicity * VPIN_ADVERSE_SELECTION_BP
        else:
            path = EXEC_TAKER
            one_way = taker + slip
        round_trip = one_way * _TWO + flash
        net = _q(edge - round_trip, _Q4)
    return {
        "execution_path": path,
        "maker_fee_bps": _ds(maker, _Q4),
        "taker_fee_bps": _ds(taker, _Q4),
        "slippage_bps": _ds(slip if path == EXEC_TAKER else _ZERO, _Q4),
        "adverse_selection_bps": _ds(toxicity * VPIN_ADVERSE_SELECTION_BP if path == EXEC_ALO_MAKER else _ZERO, _Q4),
        "one_way_cost_bps": _ds(one_way, _Q4),
        "flash_fee_bps": _ds(flash, _Q4),
        "round_trip_cost_bps": _ds(round_trip, _Q4),
        "expected_edge_bps": _ds(edge, _Q4),
        "net_edge_bps": _ds(net, _Q4),
        "viable": net > _ZERO,
        "cost_notes": notes,
    }


def evaluate_safety_vetoes(
    *,
    venue_raw: Any,
    telemetry: InfraTelemetry,
    family: str,
    strategy_id: str,
    tactic_tags: Iterable[Any] = (),
    closed_families: Iterable[str] = (),
) -> list[str]:
    """Upgrade 5: hard safety vetoes. Returns veto codes (empty list means clear)."""
    vetoes: list[str] = []
    venue_s = venue_raw if isinstance(venue_raw, str) else ""
    low = venue_s.strip().lower()
    if is_hard_blocked_venue(venue_s):
        vetoes.append("DRIFT_HARD_BLOCKED")
    if "mt5" in low:
        mode = telemetry.mt5_account_mode
        if low != "icmarkets_mt5_demo" or not isinstance(mode, str) or mode.strip().upper() != "DEMO":
            vetoes.append("MT5_LIVE_HARD_BLOCKED")
    if telemetry.o4_manipulation_alert is not False:
        vetoes.append("O4_MANIPULATION_SELF_DEFENCE_NO_HOLD")
    provider = telemetry.flash_loan_provider
    if provider is not None:
        prov = provider.strip().lower() if isinstance(provider, str) else ""
        if not prov:
            vetoes.append("FLASH_PROVIDER_INVALID")
        elif is_hard_blocked_venue(prov):
            vetoes.append("DRIFT_HARD_BLOCKED")
        else:
            fee_zero = telemetry.flash_fee_bp is None
            if not fee_zero:
                try:
                    fee_zero = _req_dec(telemetry.flash_fee_bp, "flash_fee_bp") == _ZERO
                except UniversalAdapterError:
                    vetoes.append("FLASH_FEE_INVALID")
                    fee_zero = False
            if any(tok in prov for tok in KAMINO_IDENTIFIERS) and fee_zero:
                vetoes.append("KAMINO_ZERO_BP_FLASH_FEE_REFUSED")
            elif fee_zero and prov not in VERIFIED_ZERO_BP_FLASH_LENDERS:
                vetoes.append("UNVERIFIED_ZERO_BP_FLASH_FEE_REFUSED")
    for tag in tactic_tags:
        norm = tag.strip().lower().replace("-", "_").replace(" ", "_") if isinstance(tag, str) else "invalid"
        if norm == "invalid" or norm in FORBIDDEN_TACTIC_TAGS or any(
            bad in norm for bad in ("spoof", "wash", "oracle_manip", "sandwich", "insider", "mnpi")
        ):
            vetoes.append("HARD_LINE_1_FORBIDDEN_TACTIC")
            break
    closed = set(closed_families) | ALL_CLOSED_FAILED_FAMILIES
    if family in closed or strategy_id in CLOSED_STRATEGY_IDS:
        vetoes.append("CLOSED_FAILED_FAMILY_BLOCKED")
    out: list[str] = []
    for code in vetoes:
        if code not in out:
            out.append(code)
    return out


def _is_purely_risk_reducing(cur: Decimal, tgt: Decimal) -> bool:
    if cur == _ZERO:
        return False
    if tgt == _ZERO:
        return True
    return (cur > _ZERO and _ZERO < tgt < cur) or (cur < _ZERO and cur < tgt < _ZERO)


def _clamp_risk_reducing_only(cur: Decimal, des: Decimal) -> Decimal:
    """Keep only the risk-reducing part of a request: no additions, no zero crossings."""
    if cur > _ZERO:
        return cur if des >= cur else _ZERO if des <= _ZERO else des
    if cur < _ZERO:
        return cur if des <= cur else _ZERO if des >= _ZERO else des
    return _ZERO


def center_book_crossing(delta: Decimal, opposite_weight: Any, pod_mode: str) -> dict[str, Any]:
    """Upgrade 6: internal crossing against opposite peer flow (STACKED_FEDERATED only)."""
    if pod_mode != POD_STACKED or delta == _ZERO:
        tag = "STANDALONE_ISOLATED_TICKET" if pod_mode == POD_STANDALONE else "NO_DELTA"
        return {"crossing_tag": tag, "internal_crossed_weight": _ds(_ZERO), "external_residual_weight": _ds(delta)}
    opp = _ZERO
    if opposite_weight is not None:
        opp = _req_dec(opposite_weight, "center_book_opposite_weight", allow_negative=True, max_val=MAX_ABS_WEIGHT)
    crossed = _ZERO
    if opp != _ZERO and (opp > _ZERO) != (delta > _ZERO):
        size = min(abs(delta), abs(opp))
        crossed = size if delta > _ZERO else -size
    residual = delta - crossed
    tag = "CENTER_BOOK_CROSSED" if crossed != _ZERO else "CENTER_BOOK_NO_PEER_FLOW"
    if crossed != _ZERO and residual == _ZERO:
        tag = "CENTER_BOOK_FULLY_CROSSED"
    return {"crossing_tag": tag, "internal_crossed_weight": _ds(crossed), "external_residual_weight": _ds(residual)}


# ---------------------------------------------------------------------------
# Universal runtime wrapper: the full pipeline
# ---------------------------------------------------------------------------


def _ticket_id(parts: Mapping[str, Any]) -> str:
    digest = hashlib.sha256(_canonical_bytes({k: str(v) for k, v in parts.items()})).hexdigest()
    return "u33b-" + digest[:32]


def _validate_telemetry(t: InfraTelemetry) -> int:
    now = _req_int(t.now_ms, "now_ms", min_val=1)
    ts = _req_int(t.telemetry_ts_ms, "telemetry_ts_ms", min_val=1)
    max_age = _req_int(t.max_telemetry_age_ms, "max_telemetry_age_ms", min_val=1, max_val=86_400_000)
    if ts > now:
        raise UniversalAdapterError("FUTURE_TELEMETRY", "telemetry_ts_ms is ahead of now_ms")
    if now - ts > max_age:
        raise UniversalAdapterError("STALE_TELEMETRY", "telemetry is older than max_telemetry_age_ms")
    _req_bool(t.hip3_growth_mode, "hip3_growth_mode")
    _req_bool(t.o4_manipulation_alert, "o4_manipulation_alert")
    return now


def apply_universal_infra_to_signal(
    signal: Any,
    telemetry: Any,
    *,
    strategy_id: str | None = None,
    pod_mode: str = POD_STANDALONE,
    closed_families: Iterable[str] = (),
) -> dict[str, Any]:
    """Run one raw strategy target through all nine upgrades and return a shadow pod ticket.

    Bad market data never raises: malformed, stale or future inputs become a fail-closed
    ticket that keeps only the risk-reducing part of the request. Risk reductions skip
    every gate. Raises only for an unknown pod mode or a signal container it cannot read.
    """
    if pod_mode not in POD_MODES:
        raise UniversalAdapterError("INVALID_POD_MODE", "pod_mode must be STANDALONE or STACKED_FEDERATED")
    sig = coerce_signal(signal, strategy_id=strategy_id)
    tel: InfraTelemetry | None
    telemetry_error = ""
    try:
        tel = _coerce_telemetry(telemetry)
    except UniversalAdapterError as exc:
        tel, telemetry_error = None, exc.code
    sid = sig.strategy_id.strip() if isinstance(sig.strategy_id, str) and sig.strategy_id.strip() else "unregistered"
    family = sig.family.strip() if isinstance(sig.family, str) and sig.family.strip() else sid.rsplit(".", 1)[-1]
    symbol = sig.symbol.strip() if isinstance(sig.symbol, str) and sig.symbol.strip() else ""
    venue = sig.venue.strip().lower() if isinstance(sig.venue, str) and sig.venue.strip() else ""
    action = sig.action.strip().upper() if isinstance(sig.action, str) and sig.action.strip() else "INVALID_ACTION"
    reduce_flag = sig.reduce_only is True
    stages = {flag: STAGE_NOT_REACHED for flag in UPGRADE_FLAGS}
    reject_codes: list[str] = []
    ticket: dict[str, Any] = {
        "ticket_id": _ticket_id({
            "strategy_id": sid, "symbol": symbol, "venue": venue, "signal_ts_ms": sig.signal_ts_ms,
            "raw_weight": sig.raw_weight, "current_weight": sig.current_weight, "action": action,
            "reduce_only": reduce_flag, "pod_mode": pod_mode,
        }),
        "strategy_id": sid,
        "family": family,
        "symbol": symbol or "INVALID_SYMBOL",
        "venue": venue or "invalid_venue",
        "pod_mode": pod_mode,
        "action": action,
        "reduce_only": reduce_flag,
        "paper_shadow_only": True,
        "live_order_capable": False,
    }

    cur: Decimal | None = None
    des: Decimal | None = None
    try:
        cur = _ZERO if sig.current_weight is None else _req_dec(
            sig.current_weight, "current_weight", allow_negative=True, min_val=-MAX_ABS_WEIGHT, max_val=MAX_ABS_WEIGHT
        )
    except UniversalAdapterError as exc:
        reject_codes.append(f"FAIL_CLOSED_{exc.code}_CURRENT_WEIGHT")
    try:
        des = _req_dec(sig.raw_weight, "raw_weight", allow_negative=True, min_val=-MAX_ABS_WEIGHT, max_val=MAX_ABS_WEIGHT)
    except UniversalAdapterError as exc:
        reject_codes.append(f"FAIL_CLOSED_{exc.code}_RAW_WEIGHT")

    def _opposite_flow() -> Any:
        books = tel.center_book_opposite_weights if tel is not None else None
        return books.get(symbol) if isinstance(books, Mapping) else None

    def _finish(
        decision: str, target: Decimal | None, *, risk_adding: bool, extra: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        delta = None if target is None or cur is None else target - cur
        if delta is None:
            crossing: dict[str, Any] = {
                "crossing_tag": "NO_ACTION", "internal_crossed_weight": _ds(_ZERO), "external_residual_weight": None,
            }
        else:
            try:
                crossing = center_book_crossing(delta, _opposite_flow(), pod_mode)
            except UniversalAdapterError:
                crossing = center_book_crossing(delta, None, pod_mode)
                crossing["crossing_tag"] = "CENTER_BOOK_INPUT_INVALID_EXTERNAL_ONLY"
        stages[UPG_CENTER] = STAGE_APPLIED
        stages[UPG_CAUSAL] = STAGE_APPLIED
        kernels_set = set(VENUE_RUST_KERNELS.get(venue, ()))
        if sid:
            kernels_set.update(STRATEGY_RUST_KERNELS.get(sid.replace(".", "/"), ()))
        kernels = tuple(k for k in RUST_KERNEL_IDS if k in kernels_set)
        ticket.update({
            "decision": decision,
            "reject_codes": list(reject_codes),
            "risk_adding": risk_adding,
            "current_weight": _ds(cur),
            "raw_target_weight": _ds(des),
            "final_target_weight": _ds(target),
            "delta_weight": _ds(delta),
            "center_book": crossing,
            "rust_kernel_ids": list(kernels),
            "rust_path": "RUST_KERNEL" if kernels else PYTHON_REFERENCE_PATH,
            "upgrade_stages": dict(stages),
            "all_upgrades_applied": all(v == STAGE_APPLIED for v in stages.values()),
        })
        if extra:
            ticket.update(extra)
        return ticket

    # Upgrade 7 (immunity): FLATTEN / HALT / REDUCE_ONLY / reduce_only=True, or any target
    # that only reduces risk, skips every gate. No telemetry, price, ATR or edge is needed.
    is_reduction_request = reduce_flag or action in (ACTION_REDUCE_ONLY, ACTION_HALT, ACTION_FLATTEN)
    reducing_target = cur is not None and des is not None and (des == cur or _is_purely_risk_reducing(cur, des))
    if is_reduction_request or reducing_target:
        for flag in (UPG_ATR4X, UPG_REGIME, UPG_BOCPD, UPG_ALO, UPG_VETO):
            stages[flag] = STAGE_BYPASSED
        stages[UPG_ROUTER] = STAGE_APPLIED if venue in GLOBAL_VENUE_IDS else STAGE_BYPASSED
        stages[UPG_RUST] = STAGE_APPLIED
        if action == ACTION_FLATTEN:
            return _finish(DECISION_IMMUNE, _ZERO, risk_adding=False)
        if cur is None:
            if des is not None and des == _ZERO:
                return _finish(DECISION_IMMUNE, _ZERO, risk_adding=False)
            reject_codes.append("CURRENT_WEIGHT_UNKNOWN_NO_ACTION")
            return _finish(DECISION_HOLD, None, risk_adding=False)
        if des is None:
            reject_codes.append("REDUCTION_TARGET_INVALID_HOLD_NO_NEW_RISK")
            return _finish(DECISION_HOLD, cur, risk_adding=False)
        tgt = _clamp_risk_reducing_only(cur, des) if is_reduction_request else des
        return _finish(DECISION_HOLD if tgt == cur else DECISION_IMMUNE, tgt, risk_adding=False)

    def _reject(decision: str, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if cur is None:
            safe: Decimal | None = None  # position unknown: emit no action rather than guess
        elif des is None:
            safe = cur
        else:
            safe = _clamp_risk_reducing_only(cur, des)
        if decision == DECISION_FAIL_CLOSED:
            for flag, state in stages.items():
                if state == STAGE_NOT_REACHED and flag not in (UPG_CENTER, UPG_CAUSAL):
                    stages[flag] = STAGE_FAILED
        return _finish(decision, safe, risk_adding=True, extra=extra)

    # From here on the request adds risk: every gate must pass.
    if action not in VALID_ACTIONS:
        reject_codes.append("FAIL_CLOSED_INVALID_ACTION")
    if type(sig.reduce_only) is not bool:
        reject_codes.append("FAIL_CLOSED_INVALID_REDUCE_ONLY_FLAG")
    if tel is None:
        reject_codes.append(f"FAIL_CLOSED_{telemetry_error or 'INVALID_TELEMETRY'}")
    if reject_codes or cur is None or des is None or tel is None:
        return _reject(DECISION_FAIL_CLOSED)

    try:
        now = _validate_telemetry(tel)
        if sig.signal_ts_ms is None:
            sig_ts = now
        else:
            sig_ts = _req_int(sig.signal_ts_ms, "signal_ts_ms", min_val=1)
            max_sig_age = _req_int(tel.max_signal_age_ms, "max_signal_age_ms", min_val=1, max_val=86_400_000)
            if sig_ts > now:
                raise UniversalAdapterError("FUTURE_SIGNAL", "signal_ts_ms is ahead of now_ms")
            if now - sig_ts > max_sig_age:
                raise UniversalAdapterError("STALE_SIGNAL", "signal is older than max_signal_age_ms")
        if not symbol:
            raise UniversalAdapterError("INVALID_SYMBOL", "symbol must be a non-empty string")
        _req_str(symbol, "symbol")
    except UniversalAdapterError as exc:
        reject_codes.append(f"FAIL_CLOSED_{exc.code}")
        return _reject(DECISION_FAIL_CLOSED)
    ticket["signal_ts_ms"] = sig_ts

    # Upgrade 5: safety vetoes (before the router so Drift and MT5 are named explicitly).
    vetoes = evaluate_safety_vetoes(
        venue_raw=sig.venue, telemetry=tel, family=family, strategy_id=sid,
        tactic_tags=sig.tactic_tags, closed_families=closed_families,
    )
    stages[UPG_VETO] = STAGE_VETOED if vetoes else STAGE_APPLIED

    # Upgrade 7: the venue must be one of the 15 matrix venues.
    if venue not in GLOBAL_VENUE_IDS:
        stages[UPG_ROUTER] = STAGE_FAILED
        if not vetoes:
            reject_codes.append("FAIL_CLOSED_UNKNOWN_VENUE_NOT_IN_15_VENUE_MATRIX")
            return _reject(DECISION_FAIL_CLOSED)
    else:
        stages[UPG_ROUTER] = STAGE_APPLIED
        ticket["venue_status"] = EXCHANGE_REFERENCE_MATRIX[venue].status
    if vetoes:
        reject_codes.extend(vetoes)
        return _reject(DECISION_VETO)

    try:
        stop = compute_atr4x_stop(sig.price, sig.atr_pct, 1 if des > _ZERO else -1 if des < _ZERO else 0)
        stages[UPG_ATR4X] = STAGE_APPLIED
        regime_mult, regime_code = compute_regime_throttle(tel.btc_price, tel.btc_ma200, tel.r2_box_stress_bp)
        stages[UPG_REGIME] = STAGE_APPLIED
        cost = compute_execution_cost_gate(
            venue=venue, symbol=symbol, expected_edge_bps=sig.expected_edge_bps,
            execution_style=tel.execution_style, vpin=tel.vpin,
            hl_cancel_priority_rtt_ms=tel.hl_cancel_priority_rtt_ms,
            hip3_growth_mode=tel.hip3_growth_mode, flash_fee_bp=tel.flash_fee_bp,
        )
        stages[UPG_ALO] = STAGE_APPLIED
        net = _D(cost["net_edge_bps"])
        sizing = compute_bocpd_conformal_multiplier(tel.bocpd_changepoint_prob, tel.conformal_halfwidth_bps, net)
        stages[UPG_BOCPD] = STAGE_APPLIED
    except UniversalAdapterError as exc:
        reject_codes.append(f"FAIL_CLOSED_{exc.code}")
        return _reject(DECISION_FAIL_CLOSED)
    stages[UPG_RUST] = STAGE_APPLIED

    detail: dict[str, Any] = {
        "stop": stop,
        "regime": {"regime_code": regime_code, "regime_multiplier": _ds(regime_mult)},
        "sizing": sizing,
        "cost": cost,
        "direction": 1 if des > cur else -1,
    }
    if net <= _ZERO:
        reject_codes.append("NEGATIVE_NET_OF_COST")
        return _reject(DECISION_BELOW_COST, extra=detail)

    with localcontext(_CTX):
        mult = regime_mult * _D(sizing["combined_multiplier"])
        if cur != _ZERO and ((cur > _ZERO and des > cur) or (cur < _ZERO and des < cur)):
            tgt = cur + _q((des - cur) * mult, _Q8, ROUND_DOWN)  # scale only the added risk
        else:
            tgt = _q(des * mult, _Q8, ROUND_DOWN)  # opening or flip: the close to zero is kept in full
    detail["final_multiplier"] = _ds(mult)
    return _finish(DECISION_APPROVED, tgt, risk_adding=True, extra=detail)


class UpgradedStrategyPodWrapper:
    """Runs any strategy as a paper-shadow pod with all nine upgrades.

    Keeps its own paper book of approved targets so a legacy strategy that emits only
    desired weights gets a correct ``current_weight`` on every call.
    """

    def __init__(
        self,
        strategy_id: str,
        *,
        pod_mode: str = POD_STANDALONE,
        registry_entry: Mapping[str, Any] | None = None,
        family: str | None = None,
        live: bool = False,
    ) -> None:
        if live is not False:
            raise UniversalAdapterError("LIVE_FORBIDDEN", "UpgradedStrategyPodWrapper is paper-shadow only")
        if pod_mode not in POD_MODES:
            raise UniversalAdapterError("INVALID_POD_MODE", "pod_mode must be STANDALONE or STACKED_FEDERATED")
        self.strategy_id = _req_str(strategy_id, "strategy_id", max_len=160)
        self.pod_mode = pod_mode
        self.status = STATUS_WRAPPER
        self.family = family or self.strategy_id.rsplit(".", 1)[-1]
        if registry_entry is not None:
            if registry_entry.get("strategy_id") != self.strategy_id:
                raise UniversalAdapterError("REGISTRY_MISMATCH", "registry_entry belongs to a different strategy")
            self.status = str(registry_entry.get("lifecycle_status"))
            self.family = family or str(registry_entry.get("family") or self.family)
            if self.status == STATUS_HELPER:
                raise UniversalAdapterError("SUPPORT_HELPER_NOT_A_STRATEGY", "support helpers cannot run as pods")
        self._closed = {self.family} if self.status == STATUS_CLOSED else set()
        self._book: dict[str, Decimal] = {}

    @property
    def positions(self) -> dict[str, str]:
        return {sym: _ds(w) or "0" for sym, w in sorted(self._book.items())}

    def process_one(self, signal: Any, telemetry: Any) -> dict[str, Any]:
        sig = coerce_signal(signal, strategy_id=self.strategy_id)
        sig = replace(sig, strategy_id=self.strategy_id, family=sig.family or self.family)
        if sig.current_weight is None and isinstance(sig.symbol, str):
            sig = replace(sig, current_weight=self._book.get(sig.symbol.strip(), _ZERO))
        ticket = apply_universal_infra_to_signal(
            sig, telemetry, pod_mode=self.pod_mode, closed_families=self._closed
        )
        final = ticket.get("final_target_weight")
        if final is not None and ticket["symbol"] != "INVALID_SYMBOL":
            weight = _D(final)
            if weight == _ZERO:
                self._book.pop(ticket["symbol"], None)
            else:
                self._book[ticket["symbol"]] = weight
        return ticket

    def process(self, signals: Sequence[Any], telemetry: Any) -> dict[str, Any]:
        tickets = [self.process_one(s, telemetry) for s in signals]
        decisions: dict[str, int] = {}
        for t in tickets:
            decisions[t["decision"]] = decisions.get(t["decision"], 0) + 1
        crossed = sum((_D(t["center_book"]["internal_crossed_weight"]) for t in tickets), _ZERO)
        batch = {
            "pod_id": self.strategy_id,
            "pod_mode": self.pod_mode,
            "lifecycle_status": self.status,
            "ticket_count": len(tickets),
            "decision_counts": dict(sorted(decisions.items())),
            "internal_crossed_weight_total": _ds(crossed),
            "positions_after": self.positions,
            "tickets": tickets,
            "paper_shadow_only": True,
            "live_order_capable": False,
        }
        batch["batch_sha256"] = _sha256(batch)
        return batch


# ---------------------------------------------------------------------------
# Causality proof (lookahead-shuffle prefix test + leaky negative control)
# ---------------------------------------------------------------------------


def build_sample_causality_frames(
    count: int = 12, *, start_ms: int = SAMPLE_NOW_MS - 12 * 3_600_000
) -> list[tuple[UniversalSignal, InfraTelemetry]]:
    """Deterministic hourly frames for a legacy cross-venue carry signal on HL BTC."""
    frames: list[tuple[UniversalSignal, InfraTelemetry]] = []
    weights = ("0.40", "0.55", "0.30", "0.60", "-0.20", "0.10", "0.45", "0.80", "0.25", "-0.35", "0.50", "0.05")
    for i in range(count):
        ts = start_ms + i * 3_600_000
        sig = UniversalSignal(
            symbol="BTC",
            raw_weight=_D(weights[i % len(weights)]),
            expected_edge_bps=_D(30 + 3 * (i % 5)),
            price=_D(95_000 + 250 * i),
            atr_pct=_D("0.021") + _D(i % 4) / _D(1000),
            venue="hyperliquid",
            signal_ts_ms=ts,
        )
        tel = InfraTelemetry(
            now_ms=ts,
            telemetry_ts_ms=ts - 5_000,
            btc_price=_D(95_000 + 250 * i),
            btc_ma200=_D("93000") if i % 6 else _D("97000"),
            r2_box_stress_bp=_D(40 + 9 * i),
            bocpd_changepoint_prob=_D(i % 5) / _D(10),
            conformal_halfwidth_bps=_D(4 + i % 3),
            vpin=_D("0.30"),
            execution_style=EXEC_ALO_MAKER,
            hl_cancel_priority_rtt_ms=_D("18"),
        )
        frames.append((sig, tel))
    return frames


def _shuffle_future(
    frames: Sequence[tuple[UniversalSignal, InfraTelemetry]], cutoff: int, seed: int
) -> list[tuple[UniversalSignal, InfraTelemetry]]:
    """Shuffle and perturb every frame after ``cutoff`` while keeping timestamps monotonic."""
    head = list(frames[: cutoff + 1])
    tail = list(frames[cutoff + 1:])
    payloads = [(s, t) for s, t in tail]
    random.Random(seed).shuffle(payloads)
    out = head
    for (orig_sig, orig_tel), (sig, tel) in zip(tail, payloads):
        edge = _req_dec(sig.expected_edge_bps, "expected_edge_bps", allow_negative=True) + _D("17")
        new_sig = replace(sig, signal_ts_ms=orig_sig.signal_ts_ms, expected_edge_bps=edge,
                          raw_weight=_D(sig.raw_weight) * _D("-1"))
        new_tel = replace(tel, now_ms=orig_tel.now_ms, telemetry_ts_ms=orig_tel.telemetry_ts_ms,
                          r2_box_stress_bp=_D("135"))
        out.append((new_sig, new_tel))
    return out


def _causal_ticket_digests(frames: Sequence[tuple[Any, Any]], strategy_id: str, pod_mode: str) -> list[str]:
    pod = UpgradedStrategyPodWrapper(strategy_id, pod_mode=pod_mode)
    digests: list[str] = []
    prev = -1
    for sig, tel in frames:
        now = _req_int(_coerce_telemetry(tel).now_ms, "frame_now_ms", min_val=1)
        if now <= prev:
            raise UniversalAdapterError("NON_MONOTONIC_FRAMES", "frames must be strictly increasing in now_ms")
        prev = now
        digests.append(_sha256(pod.process_one(sig, tel)))
    return digests


def _leaky_lookahead_digests(frames: Sequence[tuple[UniversalSignal, InfraTelemetry]]) -> list[str]:
    """Negative control: sizes each frame by the series-wide max edge, i.e. it peeks at the future."""
    edges = [_req_dec(s.expected_edge_bps, "expected_edge_bps", allow_negative=True) for s, _ in frames]
    peak = max(edges) if edges else _ONE
    out: list[str] = []
    for (sig, _tel), edge in zip(frames, edges):
        with localcontext(_CTX):
            scale = edge / peak if peak != _ZERO else _ZERO
        out.append(_sha256({"ts": sig.signal_ts_ms, "weight": _ds(_D(sig.raw_weight) * scale)}))
    return out


def prove_universal_adapter_causality(
    frames: Sequence[tuple[UniversalSignal, InfraTelemetry]] | None = None,
    *,
    cutoff_index: int | None = None,
    strategy_id: str = "strategies.cross_venue_arb",
    pod_mode: str = POD_STACKED,
    seed: int = 33,
) -> dict[str, Any]:
    """Prove the wrapper is causal: shuffling and perturbing frames after ``cutoff_index``
    never changes the ticket hashes up to it, while the full-series hash does change, and a
    deliberately leaky evaluator is caught by the same test."""
    series = build_sample_causality_frames() if frames is None else list(frames)
    if len(series) < 3:
        raise UniversalAdapterError("TOO_FEW_FRAMES", "causality proof needs >= 3 frames")
    cut = len(series) // 2 if cutoff_index is None else _req_int(cutoff_index, "cutoff_index", max_val=len(series) - 2)
    mutated = _shuffle_future(series, cut, seed)
    base = _causal_ticket_digests(series, strategy_id, pod_mode)
    mut = _causal_ticket_digests(mutated, strategy_id, pod_mode)
    prefix_base, prefix_mut = _sha256(base[: cut + 1]), _sha256(mut[: cut + 1])
    full_base, full_mut = _sha256(base), _sha256(mut)
    leaky_base = _leaky_lookahead_digests(series)
    leaky_mut = _leaky_lookahead_digests(mutated)
    leaky_prefix_base, leaky_prefix_mut = _sha256(leaky_base[: cut + 1]), _sha256(leaky_mut[: cut + 1])
    prefix_identical = hmac.compare_digest(prefix_base, prefix_mut)
    full_changed = not hmac.compare_digest(full_base, full_mut)
    leak_detected = not hmac.compare_digest(leaky_prefix_base, leaky_prefix_mut)
    return {
        "causal_invariant_holds": prefix_identical and full_changed,
        "prefix_identical": prefix_identical,
        "full_changed": full_changed,
        "negative_control_detects_lookahead": leak_detected,
        "proof_has_power": prefix_identical and full_changed and leak_detected,
        "cutoff_index": cut,
        "frame_count": len(series),
        "prefix_sha256": prefix_base,
        "full_base_sha256": full_base,
        "full_mutated_sha256": full_mut,
        "leaky_prefix_base_sha256": leaky_prefix_base,
        "leaky_prefix_mutated_sha256": leaky_prefix_mut,
    }


# ---------------------------------------------------------------------------
# Viewer-safe sealed snapshot
# ---------------------------------------------------------------------------


def _demo_tickets() -> list[dict[str, Any]]:
    """Three wrapped legacy tickets for the Control Center panel: approved, below cost, immune."""
    frames = build_sample_causality_frames(1, start_ms=SAMPLE_NOW_MS)
    sig, tel = frames[0]
    approved = apply_universal_infra_to_signal(sig, tel, strategy_id="strategies.cross_venue_arb")
    thin = apply_universal_infra_to_signal(
        replace(sig, expected_edge_bps=_D("4")), tel, strategy_id="strategies.cross_venue_arb"
    )
    stale = replace(tel, telemetry_ts_ms=tel.now_ms - 10 * DEFAULT_MAX_TELEMETRY_AGE_MS)
    immune = apply_universal_infra_to_signal(
        replace(sig, raw_weight=_D("0.10"), current_weight=_D("0.40"), reduce_only=True),
        stale,
        strategy_id="strategies.cross_venue_arb",
    )
    return [approved, thin, immune]


def build_universal_strategy_registry_snapshot(
    repo_root: Path | str | None = None,
    *,
    as_of_ms: int = SAMPLE_NOW_MS,
    include_subpackages: bool = True,
    include_proof: bool = True,
) -> dict[str, Any]:
    """Viewer-safe, SHA-256-sealed registry snapshot for Control Center v21.14.0."""
    as_of = _req_int(as_of_ms, "as_of_ms", min_val=1)
    entries = build_universal_strategy_registry(repo_root, include_subpackages=include_subpackages)
    snapshot: dict[str, Any] = {
        "schema": SCHEMA,
        "wave": WAVE,
        "control_center_target_version": CONTROL_CENTER_TARGET_VERSION,
        "execution_mode": EXECUTION_MODE,
        "execution_modes": list(EXECUTION_MODES),
        "testnet_retired": TESTNET_RETIRED,
        "mt5_live_authorized": MT5_LIVE_AUTHORIZED,
        "micro_canary_default_usd": MICRO_CANARY_DEFAULT_USD,
        "micro_canary_max_usd": MICRO_CANARY_MAX_USD,
        "paper_shadow_only": True,
        "live_order_capable": False,
        "as_of_ms": as_of,
        "scan_scope": [f"apex/{d}" for d in SCAN_DIRS],
        "include_subpackages": include_subpackages,
        "upgrade_flags": list(UPGRADE_FLAGS),
        "lifecycle_statuses": list(LIFECYCLE_STATUSES),
        "desks": [{"desk_id": d, "desk_name": MASTER_DESKS[d]} for d in DESK_IDS],
        "venues": list(GLOBAL_VENUE_IDS),
        "hard_blocked_venues": [HARD_BLOCKED_VENUE_LABEL],
        "rust_kernel_registry": list(RUST_KERNEL_IDS),
        "live_execution_rails": [r.to_dict() for r in LIVE_EXECUTION_RAILS],
        "summary": summarize_registry(entries),
        "strategies": entries,
        "wrapper_demo_tickets": _demo_tickets(),
    }
    if include_proof:
        snapshot["causality_proof"] = prove_universal_adapter_causality()
    violations = find_viewer_safety_violations(snapshot)
    if violations:
        raise UniversalAdapterError("VIEWER_SAFETY_VIOLATION", ", ".join(violations[:10]))
    snapshot["snapshot_sha256"] = _sha256(snapshot)
    return snapshot


def verify_registry_snapshot(snapshot: Mapping[str, Any]) -> bool:
    """Constant-time seal check plus viewer-safety re-audit."""
    if not isinstance(snapshot, Mapping):
        return False
    digest = snapshot.get("snapshot_sha256")
    if not isinstance(digest, str) or len(digest) != 64:
        return False
    if snapshot.get("schema") != SCHEMA or find_viewer_safety_violations(snapshot):
        return False
    unsigned = {k: v for k, v in snapshot.items() if k != "snapshot_sha256"}
    try:
        expected = _sha256(unsigned)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(digest, expected)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.universal_strategy_infra_adapter",
        description="APEX Wave 33-B universal strategy registry and infrastructure adapter (paper-shadow only)",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="print the sealed viewer-safe snapshot")
    parser.add_argument("--as-of-ms", type=int, default=SAMPLE_NOW_MS, help="explicit UTC epoch ms")
    args = parser.parse_args(argv)
    snap = build_universal_strategy_registry_snapshot(as_of_ms=args.as_of_ms)
    if args.as_json:
        print(json.dumps(snap, indent=2, sort_keys=True, allow_nan=False))
        return 0
    s = snap["summary"]
    print(f"APEX universal strategy registry ({snap['schema']}) | CC v{snap['control_center_target_version']}")
    print(f"  modules: {s['total_modules']} | active strategies: {s['active_strategy_count']} | "
          f"fully covered: {s['all_active_fully_covered']}")
    print(f"  by status: {s['by_status']}")
    print(f"  native flags: {s['native_flag_total']} | wrapper flags: {s['wrapper_flag_total']} | "
          f"rust-kernel-backed active: {s['rust_kernel_backed_active_count']}")
    proof = snap.get("causality_proof", {})
    print(f"  causality: {proof.get('causal_invariant_holds')} | leak control detects: "
          f"{proof.get('negative_control_detects_lookahead')}")
    print(f"  snapshot_sha256: {snap['snapshot_sha256']}")
    return 0


__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "EXECUTION_MODES",
    "TESTNET_RETIRED",
    "MT5_LIVE_AUTHORIZED",
    "MICRO_CANARY_DEFAULT_USD",
    "MICRO_CANARY_MAX_USD",
    "SCHEMA",
    "UPGRADE_FLAGS",
    "WAVE33_OVERLAY_CONSTANTS",
    "WAVE33_OVERLAY_FUNCTIONS",
    "STRATEGY_RUST_KERNELS",
    "MASTER_DESKS",
    "GLOBAL_VENUE_IDS",
    "LIFECYCLE_STATUSES",
    "CURATED_CATALOG",
    "LIVE_RAIL_HL_UNIVERSAL",
    "LIVE_RAIL_MEV_FLASHLOAN",
    "LIVE_RAIL_CEX_MULTI_VENUE",
    "LIVE_RAIL_MT5_GOLD_FX",
    "LIVE_RAIL_DERIBIT_OPTIONS",
    "LIVE_RAIL_PREDICTION_WEATHER",
    "LIVE_RAIL_DEFI_CLMM_YIELD",
    "LIVE_RAIL_STATUS_BUILT_DISARMED",
    "LIVE_RAIL_STATUS_HELPER_ONLY",
    "LIVE_RAIL_STATUS_RETIRED_PERMANENTLY",
    "VALID_LIVE_RAIL_STATUSES",
    "QUANT_PROOF_PROVEN_READY",
    "QUANT_PROOF_COLLECTING",
    "QUANT_PROOF_RETIRED_FAILED",
    "QUANT_PROOF_HELPER_NA",
    "VALID_QUANT_PROOF_GATES",
    "ARMING_STATE_DISARMED",
    "LiveExecutionRailSpec",
    "LIVE_EXECUTION_RAILS",
    "LIVE_RAIL_IDS",
    "LIVE_RAIL_BY_ID",
    "CURATED_STRATEGY_LIVE_RAIL_MAP",
    "PROVEN_READY_STRATEGY_IDS",
    "resolve_strategy_live_rail_binding",
    "UniversalAdapterError",
    "UniversalSignal",
    "InfraTelemetry",
    "UpgradedStrategyPodWrapper",
    "apply_universal_infra_to_signal",
    "build_universal_strategy_registry",
    "build_universal_strategy_registry_snapshot",
    "compute_atr4x_stop",
    "compute_bocpd_conformal_multiplier",
    "compute_execution_cost_gate",
    "compute_regime_throttle",
    "center_book_crossing",
    "evaluate_safety_vetoes",
    "discover_strategy_modules",
    "find_viewer_safety_violations",
    "prove_universal_adapter_causality",
    "summarize_registry",
    "verify_registry_snapshot",
]


if __name__ == "__main__":
    raise SystemExit(main())
