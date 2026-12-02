"""Wave 51-4 (Pure Lane A): Unified Live-Rail Binding & 2-Part Readiness Matrix.

Maps 100% of APEX's active strategies across all 10 Master Desks, all 22 live-marked
families, and all 12 Master Stack Engines to the 7 Lane B Live Venue Execution Rails
(every rail shipped 100% DISARMED by default), while keeping every proven-loser retired
strategy permanently locked out of live arming (`RETIRED_PERMANENTLY`).

Honest 2-Part Readiness Separation
----------------------------------
1. ``live_rail_status`` (engineering / execution rail state):
   - ``LIVE_RAIL_BUILT_DISARMED``: one of the 7 Lane B venue rails covers the item,
     shipped 100% disarmed behind its explicit owner env flag (`*=0`). Zero active
     strategies, families, or Master Stack Engines remain ``NO_LIVE_RAIL``.
   - ``HELPER_ONLY``: shared library / data loader / study runner that never trades.
   - ``RETIRED_PERMANENTLY``: proven-loser archived strategy (all 23 closed registry
     modules and all 31 retired estate registry strategies) — NEVER resurrected into
     live execution and NEVER bound to a live arming rail.
2. ``quant_proof_gate`` (statistical & forward-proof state):
   - ``PROVEN_READY_FOR_OWNER_ARMING``: live-core / sealed-kit / runbook-verified sleeve.
   - ``COLLECTING_FORWARD_PROOF``: rail built & disarmed, collecting forward/holdout proof.
   - ``RETIRED_FAILED_PROOF``: failed pre-registered development/cost/bandit bar.
   - ``NOT_APPLICABLE_HELPER``: non-trading support helper.
3. ``arming_state``: ALWAYS ``DISARMED_BY_DEFAULT`` (``*=0``).

Constitutional & Lane A Invariants
----------------------------------
- ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``,
  ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``.
- ZERO ``apex.live`` imports anywhere in this module (Lane B rails are referenced strictly
  as declarative string metadata so ``tests/test_live_reachability.py`` stays 100% GREEN).
- ZERO raw floats anywhere in the sealed snapshot (exact ``Decimal`` strings for every
  ratio, percentage, and decimal count summary), ZERO network I/O, ZERO secrets, ZERO
  host paths, ZERO ``0x`` addresses, ZERO ``state/mainnet`` writes.
- Dual-sealed canonical SHA-256 (``snapshot_sha256 == content_sha256``) with fail-closed
  :func:`verify_live_rail_matrix_snapshot`.

CLI:
  python -m apex.fund.live_rail_promotion_matrix --json [--as-of-ms N]
  python -m apex.fund.live_rail_promotion_matrix --out state/live_rail_promotion_matrix.json
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from types import MappingProxyType
from typing import Any

from apex.fsutil import replace_retry
from apex.registry import REGISTRY as ESTATE_REGISTRY, RETIRED as ESTATE_STATUS_RETIRED
from apex.universal_strategy_infra_adapter import (
    ARMING_STATE_DISARMED,
    CLOSED_STRATEGY_IDS,
    DESK_IDS,
    EXECUTION_MODES,
    LIVE_EXECUTION_RAILS,
    LIVE_RAIL_BY_ID,
    LIVE_RAIL_CEX_MULTI_VENUE,
    LIVE_RAIL_DEFI_CLMM_YIELD,
    LIVE_RAIL_DERIBIT_OPTIONS,
    LIVE_RAIL_HL_UNIVERSAL,
    LIVE_RAIL_IDS,
    LIVE_RAIL_MEV_FLASHLOAN,
    LIVE_RAIL_MT5_GOLD_FX,
    LIVE_RAIL_PREDICTION_WEATHER,
    LIVE_RAIL_STATUS_BUILT_DISARMED,
    LIVE_RAIL_STATUS_HELPER_ONLY,
    LIVE_RAIL_STATUS_RETIRED_PERMANENTLY,
    MASTER_DESKS,
    MICRO_CANARY_DEFAULT_USD,
    MICRO_CANARY_MAX_USD,
    MT5_LIVE_AUTHORIZED,
    QUANT_PROOF_COLLECTING,
    QUANT_PROOF_HELPER_NA,
    QUANT_PROOF_PROVEN_READY,
    QUANT_PROOF_RETIRED_FAILED,
    RADAR_CLOSED_FAILED_FAMILIES,
    STATUS_CLOSED,
    STATUS_HELPER,
    TESTNET_RETIRED,
    VALID_LIVE_RAIL_STATUSES,
    VALID_QUANT_PROOF_GATES,
    LiveExecutionRailSpec,
    build_universal_strategy_registry,
    default_repo_root,
    find_viewer_safety_violations,
    summarize_registry,
)

# ---------------------------------------------------------------------------
# Constitutional & schema constants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.live_rail_promotion_matrix.v1"
WAVE: str = "51-4"
DEFAULT_OUTPUT_RELPATH: str = "state/live_rail_promotion_matrix.json"
SAMPLE_NOW_MS: int = 1_796_200_000_000  # 2026-12-02T08:26:40Z deterministic offline default

_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_D = Decimal
_ZERO = _D("0")
_HUNDRED = _D("100")
_Q2 = _D("0.01")
_Q4 = _D("0.0001")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_EPOCH_MS: int = 253_402_300_799_999

ESTATE_RETIRED_KINDS: frozenset[str] = frozenset({
    "strategy",
    "model",
    "llm_signal",
    "discretionary",
    "concept",
})

# Owner arming gates per rail (2026-12-02 Owner Policy: strictly PAPER ($0) -> LIVE MAINNET MICRO-CANARY
# ($15-$50/order hard cap) -> LIVE MAINNET FULL; zero testnet detours; IC Markets MT5 authorized for real live money;
# all 7 rails ship DISARMED_BY_DEFAULT; zero secrets / host paths).
RAIL_OWNER_ARMING_GATES: Mapping[str, str] = MappingProxyType({
    LIVE_RAIL_HL_UNIVERSAL: (
        "PAPER ($0 shadow dry-run) -> LIVE MAINNET MICRO-CANARY ($15-$50/order hard cap) -> LIVE MAINNET FULL: "
        "Owner sets APEX_HL_UNIVERSAL_LIVE_ARMED=1 + ARM MAINNET + exch_stops=true (zero testnet detours)."
    ),
    LIVE_RAIL_MEV_FLASHLOAN: (
        "PAPER ($0 shadow dry-run) -> LIVE MAINNET MICRO-CANARY ($15-$50/order gas/tip cap) -> LIVE MAINNET FULL: "
        "Owner sets APEX_FLASHLOAN_MEV_LIVE_ARMED=1 + private WS RPC + verified 18-file MEV lock + gas float."
    ),
    LIVE_RAIL_CEX_MULTI_VENUE: (
        "PAPER ($0 shadow dry-run) -> LIVE MAINNET MICRO-CANARY ($15-$50/order hard cap) -> LIVE MAINNET FULL: "
        "Owner sets APEX_CEX_MULTI_VENUE_LIVE_ARMED=1 + withdrawals-disabled CEX API key + independent margin cap."
    ),
    LIVE_RAIL_MT5_GOLD_FX: (
        "PAPER ($0 shadow dry-run) -> LIVE MAINNET MICRO-CANARY ($15-$50/order hard cap) -> LIVE MAINNET FULL: "
        "Owner sets APEX_MT5_LIVE_ARMED=1 for authorized real-money IC Markets MT5 live execution (disarmed by default; zero testnet detours)."
    ),
    LIVE_RAIL_DERIBIT_OPTIONS: (
        "PAPER ($0 shadow dry-run) -> LIVE MAINNET MICRO-CANARY ($15-$50/order hard cap) -> LIVE MAINNET FULL: "
        "Owner sets APEX_DERIBIT_LIVE_ARMED=1 + Deribit options margin approval + capped-wing tail limits."
    ),
    LIVE_RAIL_PREDICTION_WEATHER: (
        "PAPER ($0 shadow dry-run) -> LIVE MAINNET MICRO-CANARY ($15-$50/order hard cap) -> LIVE MAINNET FULL: "
        "Owner sets APEX_PREDICTION_LIVE_ARMED=1 + jurisdiction eligibility sign-off + Polygon USDC / Kalshi key."
    ),
    LIVE_RAIL_DEFI_CLMM_YIELD: (
        "PAPER ($0 shadow dry-run) -> LIVE MAINNET MICRO-CANARY ($15-$50/order hard cap) -> LIVE MAINNET FULL: "
        "Owner sets APEX_DEFI_CLMM_LIVE_ARMED=1 + audited pool whitelist + delta-hedge perp margin."
    ),
})


# ---------------------------------------------------------------------------
# All 22 Live-Marked Families (1:1 parity with apex.tomorrow_launch_orchestrator)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FamilyLiveRailSpec:
    family_id: str
    launch_tier: str
    collateral_model: str
    venue: str
    target_live_rail_id: str
    quant_proof_gate: str
    secondary_live_rail_ids: tuple[str, ...] = ()
    sticky_bleeder_blocked: bool = False
    honesty_note: str = ""


FAMILY_LIVE_RAIL_SPECS: tuple[FamilyLiveRailSpec, ...] = (
    FamilyLiveRailSpec(
        family_id="HYPEREVM_ATOMIC_FLASH_ARB",
        launch_tier="ZERO_COLLATERAL_ATOMIC",
        collateral_model="ZERO_COLLATERAL_FLASHLOAN",
        venue="hyperevm",
        target_live_rail_id=LIVE_RAIL_MEV_FLASHLOAN,
        quant_proof_gate=QUANT_PROOF_PROVEN_READY,
        honesty_note="Zero trading collateral; 18-file sealed MEV kit verified; reverts atomically on loss (gas risk only).",
    ),
    FamilyLiveRailSpec(
        family_id="SOLANA_DEX_ATOMIC_ARB",
        launch_tier="ZERO_COLLATERAL_ATOMIC",
        collateral_model="ZERO_COLLATERAL_FLASHLOAN",
        venue="solana_dex",
        target_live_rail_id=LIVE_RAIL_MEV_FLASHLOAN,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        honesty_note="Scanner quotes only; awaiting EU/US VPS live Jito bundle landing-rate forward proof.",
    ),
    FamilyLiveRailSpec(
        family_id="BUBBLEMAP_CLUSTER_ALPHA",
        launch_tier="ZERO_COLLATERAL_ATOMIC",
        collateral_model="MICRO_GAS_AND_CAP",
        venue="solana / hyperliquid",
        target_live_rail_id=LIVE_RAIL_MEV_FLASHLOAN,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        secondary_live_rail_ids=(LIVE_RAIL_HL_UNIVERSAL,),
        honesty_note="Directional micro-cap exposure (not atomic); awaiting closed positive realized forward evidence.",
    ),
    FamilyLiveRailSpec(
        family_id="CROSS_VENUE_FUNDING_ARB",
        launch_tier="CROSS_VENUE_DELTA_NEUTRAL",
        collateral_model="SPLIT_VENUE_MARGIN",
        venue="hyperliquid + binance/bybit",
        target_live_rail_id=LIVE_RAIL_CEX_MULTI_VENUE,
        quant_proof_gate=QUANT_PROOF_PROVEN_READY,
        secondary_live_rail_ids=(LIVE_RAIL_HL_UNIVERSAL,),
        honesty_note="Delta-neutral paired funding carry; requires independent <=80% venue margin caps and owner keys.",
    ),
    FamilyLiveRailSpec(
        family_id="HL_SPOT_PERP_BASIS",
        launch_tier="HL_NATIVE_ALPHA",
        collateral_model="HL_UNIFIED_MARGIN",
        venue="hyperliquid",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        honesty_note="Collecting forward proof on unified-mode spot/perp basis convergence.",
    ),
    FamilyLiveRailSpec(
        family_id="HL_ORACLE_MARK_MEANREV",
        launch_tier="HL_NATIVE_ALPHA",
        collateral_model="HL_UNIFIED_MARGIN",
        venue="hyperliquid",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        honesty_note="Fast mark-vs-oracle reversion; collecting live latency/queue forward proof.",
    ),
    FamilyLiveRailSpec(
        family_id="HL_EXTREME_FUNDING_CARRY",
        launch_tier="HL_NATIVE_ALPHA",
        collateral_model="HL_UNIFIED_MARGIN",
        venue="hyperliquid",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        honesty_note="Single-leg unhedged carry; throttled 0.40x in live paper book while collecting forward proof.",
    ),
    FamilyLiveRailSpec(
        family_id="MOMENTUM_BREAKOUT",
        launch_tier="HL_NATIVE_ALPHA",
        collateral_model="HL_UNIFIED_MARGIN",
        venue="hyperliquid",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_PROVEN_READY,
        honesty_note="Core HL directional momentum sleeve; disarmed pending owner ARM MAINNET sign-off.",
    ),
    FamilyLiveRailSpec(
        family_id="LIQUIDATION_REBOUND",
        launch_tier="HL_NATIVE_ALPHA",
        collateral_model="HL_UNIFIED_MARGIN",
        venue="hyperliquid",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_RETIRED_FAILED,
        sticky_bleeder_blocked=True,
        honesty_note="HL universal rail exists disarmed, but family is sticky-blocked at 0.00x after -222.78 USD live-paper bleed.",
    ),
    FamilyLiveRailSpec(
        family_id="FACTOR_RV_DISPERSION",
        launch_tier="HL_NATIVE_ALPHA",
        collateral_model="HL_UNIFIED_MARGIN",
        venue="hyperliquid",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        honesty_note="Dollar-neutral leader/laggard dispersion; collecting forward proof.",
    ),
    FamilyLiveRailSpec(
        family_id="OI_CROWDING_SQUEEZE",
        launch_tier="HL_NATIVE_ALPHA",
        collateral_model="HL_UNIFIED_MARGIN",
        venue="hyperliquid",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_PROVEN_READY,
        honesty_note="Positive live paper performance (1.4x bandit) on crowded OI funding skew; disarmed by default.",
    ),
    FamilyLiveRailSpec(
        family_id="MACRO_GOLD_TREND",
        launch_tier="HL_NATIVE_ALPHA",
        collateral_model="HL_UNIFIED_MARGIN",
        venue="hyperliquid (PAXG)",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        secondary_live_rail_ids=(LIVE_RAIL_MT5_GOLD_FX,),
        honesty_note="Tokenized gold PAXG perp trend on HL universal rail with MT5 gold bridge companion.",
    ),
    FamilyLiveRailSpec(
        family_id="VOL_TAIL_OVERLAY",
        launch_tier="HL_NATIVE_ALPHA",
        collateral_model="HL_UNIFIED_MARGIN",
        venue="deribit / hyperliquid",
        target_live_rail_id=LIVE_RAIL_DERIBIT_OPTIONS,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        secondary_live_rail_ids=(LIVE_RAIL_HL_UNIVERSAL,),
        honesty_note="Crash-hedge tail overlay funded from positive carry surplus; expected negative carry in rallies.",
    ),
    FamilyLiveRailSpec(
        family_id="KALMAN_ECOSYSTEM_PAIRS",
        launch_tier="HL_NATIVE_ALPHA",
        collateral_model="HL_UNIFIED_MARGIN",
        venue="hyperliquid",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        honesty_note="Kalman-filtered ecosystem spread mean reversion; collecting forward proof.",
    ),
    FamilyLiveRailSpec(
        family_id="LEAD_LAG_CATCHUP",
        launch_tier="HL_NATIVE_ALPHA",
        collateral_model="HL_UNIFIED_MARGIN",
        venue="hyperliquid",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        secondary_live_rail_ids=(LIVE_RAIL_CEX_MULTI_VENUE,),
        honesty_note="Cross-coin BTC/ETH catch-up sleeve; collecting forward proof.",
    ),
    FamilyLiveRailSpec(
        family_id="INTRADAY_BREADTH_THRUST",
        launch_tier="HL_NATIVE_ALPHA",
        collateral_model="HL_UNIFIED_MARGIN",
        venue="hyperliquid",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        honesty_note="Multi-coin intraday breadth thrust; collecting forward proof.",
    ),
    FamilyLiveRailSpec(
        family_id="SMC_LIQUIDITY_SWEEP",
        launch_tier="HL_NATIVE_ALPHA",
        collateral_model="HL_UNIFIED_MARGIN",
        venue="hyperliquid",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        honesty_note="Causal liquidity-sweep reversal sleeve; collecting forward proof pending owner review.",
    ),
    FamilyLiveRailSpec(
        family_id="FUNDING_PERSISTENCE_CARRY",
        launch_tier="HL_NATIVE_ALPHA",
        collateral_model="HL_UNIFIED_MARGIN",
        venue="hyperliquid",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        honesty_note="Single-leg carry sleeve; collecting forward funding accrual proof (separate from archived HL_EDGE 142 study).",
    ),
    FamilyLiveRailSpec(
        family_id="VOL_DISPERSION_RV",
        launch_tier="HL_NATIVE_ALPHA",
        collateral_model="HL_UNIFIED_MARGIN",
        venue="deribit / hyperliquid",
        target_live_rail_id=LIVE_RAIL_DERIBIT_OPTIONS,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        secondary_live_rail_ids=(LIVE_RAIL_HL_UNIVERSAL,),
        honesty_note="Volatility dispersion & relative value sleeve; collecting forward proof.",
    ),
    FamilyLiveRailSpec(
        family_id="SHIZU_D1_WICK_CONT",
        launch_tier="HL_NATIVE_ALPHA",
        collateral_model="HL_UNIFIED_MARGIN",
        venue="hyperliquid",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        honesty_note="Dev-window SR +0.69 only; sealed holdout stays unopened while collecting forward proof.",
    ),
    FamilyLiveRailSpec(
        family_id="SHIZU_D1_EFFICIENT_TREND_5D",
        launch_tier="HL_NATIVE_ALPHA",
        collateral_model="HL_UNIFIED_MARGIN",
        venue="hyperliquid",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        honesty_note="Dev-window SR +0.53 only; sealed holdout stays unopened while collecting forward proof.",
    ),
    FamilyLiveRailSpec(
        family_id="POLYMARKET_EVENT_ALPHA",
        launch_tier="PREDICTION_INCUBATING",
        collateral_model="SPLIT_VENUE_MARGIN",
        venue="polymarket",
        target_live_rail_id=LIVE_RAIL_PREDICTION_WEATHER,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        honesty_note="Prediction rail built & disarmed; pinned incubating pending owner jurisdiction decision and registered trial.",
    ),
)

FAMILY_LIVE_RAIL_IDS: tuple[str, ...] = tuple(f.family_id for f in FAMILY_LIVE_RAIL_SPECS)

# Router-only companion sleeve (not counted in the 22 live-marked book families).
ROUTER_ONLY_COMPANION_FAMILIES: tuple[dict[str, Any], ...] = (
    {
        "family_id": "MACRO_GOLD_SUPERATR",
        "venue": "icmarkets_mt5",
        "display_venue": "IC Markets MT5 (Live Real · Disarmed)",
        "target_live_rail_id": LIVE_RAIL_MT5_GOLD_FX,
        "target_live_rail_module": LIVE_RAIL_BY_ID[LIVE_RAIL_MT5_GOLD_FX].module_path,
        "target_arming_env": LIVE_RAIL_BY_ID[LIVE_RAIL_MT5_GOLD_FX].arming_env,
        "live_rail_status": LIVE_RAIL_STATUS_BUILT_DISARMED,
        "quant_proof_gate": QUANT_PROOF_COLLECTING,
        "arming_state": ARMING_STATE_DISARMED,
        "honesty_note": "Router-only XAUUSD IC Markets MT5 sleeve (live real-money authorized under 2026-12-02 owner directive; disarmed by default; PAPER -> $15-$50 micro-canary -> LIVE MAINNET).",
        "live_order_capable": False,
    },
)


# ---------------------------------------------------------------------------
# All 12 Master Stack Engines (1:1 parity with apex.fund.max_profit_live_blueprint)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MasterEngineLiveRailSpec:
    rank: int
    engine_id: str
    name: str
    tier_id: str
    vector: str
    source_module: str
    target_live_rail_id: str
    quant_proof_gate: str
    secondary_live_rail_ids: tuple[str, ...] = ()
    honesty_note: str = ""


MASTER_ENGINE_LIVE_RAIL_SPECS: tuple[MasterEngineLiveRailSpec, ...] = (
    MasterEngineLiveRailSpec(
        rank=1,
        engine_id="V2_HYPERLEND_LIQ_KEEPER",
        name="HyperLend / Morpho HyperEVM Flash-Liquidation & OEV Keeper",
        tier_id="TIER_1_ZERO_CAPITAL_FLASHLOAN_MEV",
        vector="V2_OEV_LIQUIDATION",
        source_module="apex/fund/hyperlend_liquidation_indexer.py",
        target_live_rail_id=LIVE_RAIL_MEV_FLASHLOAN,
        quant_proof_gate=QUANT_PROOF_PROVEN_READY,
        honesty_note="Zero-capital atomic Morpho flash-liquidation keeper; sealed kit verified, disarmed by default.",
    ),
    MasterEngineLiveRailSpec(
        rank=2,
        engine_id="V1_SOLANA_KAMINO_JITO_ARB",
        name="Solana Kamino 0-bp Flash-Borrow + Jito Atomic Multi-AMM Bundles",
        tier_id="TIER_1_ZERO_CAPITAL_FLASHLOAN_MEV",
        vector="V1_ATOMIC_DEX_ARB",
        source_module="apex/fund/solana_jito_bubloo_extractor.py",
        target_live_rail_id=LIVE_RAIL_MEV_FLASHLOAN,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        honesty_note="Rail built & disarmed; Kamino 0-bp flash-fee refusal enforced unless paid fee verified; awaiting EU/US VPS soak.",
    ),
    MasterEngineLiveRailSpec(
        rank=3,
        engine_id="V3_LST_PEG_FLASH_ARB",
        name="HyperEVM kHYPE / stHYPE & Stablecoin Peg Flash-Arb",
        tier_id="TIER_1_ZERO_CAPITAL_FLASHLOAN_MEV",
        vector="V3_PEG_MINT_REDEEM",
        source_module="apex/strategies/peg_and_yield_arb.py",
        target_live_rail_id=LIVE_RAIL_MEV_FLASHLOAN,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        secondary_live_rail_ids=(LIVE_RAIL_DEFI_CLMM_YIELD,),
        honesty_note="Zero-capital Morpho Blue flash-arb on HyperEVM LST/stablecoin depegs; collecting forward proof.",
    ),
    MasterEngineLiveRailSpec(
        rank=4,
        engine_id="V6_HYPEREVM_CORE_SOLVER",
        name="HyperEVM AMM <-> HyperCore Precompile Arb & Intent/Bridge Solver",
        tier_id="TIER_1_ZERO_CAPITAL_FLASHLOAN_MEV",
        vector="V6_CROSS_DOMAIN_SOLVER",
        source_module="apex/strategies/hyperevm_arb.py",
        target_live_rail_id=LIVE_RAIL_MEV_FLASHLOAN,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        secondary_live_rail_ids=(LIVE_RAIL_HL_UNIVERSAL,),
        honesty_note="Cross-domain HyperEVM-to-HyperCore solver; collecting live fill-rate forward proof.",
    ),
    MasterEngineLiveRailSpec(
        rank=5,
        engine_id="V4_V5_CLMM_JIT_REFI",
        name="Delta-Hedged Active CLMM LP, Single-Block JIT & One-Tx Debt Refi Loop",
        tier_id="TIER_1_ZERO_CAPITAL_FLASHLOAN_MEV",
        vector="V4_V5_CLMM_JIT_REFI",
        source_module="apex/strategies/clmm_active_lp_engine.py",
        target_live_rail_id=LIVE_RAIL_DEFI_CLMM_YIELD,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        secondary_live_rail_ids=(LIVE_RAIL_HL_UNIVERSAL,),
        honesty_note="Delta-hedged CLMM/DLMM LP rail built & disarmed; collecting forward LVR vs fee capture proof.",
    ),
    MasterEngineLiveRailSpec(
        rank=6,
        engine_id="XARB_DELTA_NEUTRAL",
        name="Synchronized Delta-Neutral Cross-Venue Funding Arb (HL <-> Bybit/Binance)",
        tier_id="TIER_2_MARKET_NEUTRAL_CASHFLOW",
        vector="CROSS_VENUE_FUNDING_ARB",
        source_module="apex/fund/cross_venue_funding_arb_engine.py",
        target_live_rail_id=LIVE_RAIL_CEX_MULTI_VENUE,
        quant_proof_gate=QUANT_PROOF_PROVEN_READY,
        secondary_live_rail_ids=(LIVE_RAIL_HL_UNIVERSAL,),
        honesty_note="Delta-neutral funding pair engine; disarmed pending owner CEX API keys and pair cap approval.",
    ),
    MasterEngineLiveRailSpec(
        rank=7,
        engine_id="NATIVE_CARRY_ALO_MAKER",
        name="Hyperliquid Native Carry + Persistence + Bounded 24h Post-Only ALO Maker",
        tier_id="TIER_2_MARKET_NEUTRAL_CASHFLOW",
        vector="CARRY_MAKER_BOUNDED",
        source_module="apex/fund/hl_shadow.py",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        honesty_note="Native HL carry runs PAPER ($0) -> LIVE MAINNET micro-canary ($15-$50/order) -> LIVE MAINNET FULL; archived carry_maker24/carry_maker_bounded remain RETIRED_PERMANENTLY.",
    ),
    MasterEngineLiveRailSpec(
        rank=8,
        engine_id="HLP_WHALE_TWAP_FLOW",
        name="Hyperliquid HLP Vault Counter-Position + Declared TWAP Metaorder Flow",
        tier_id="TIER_2_MARKET_NEUTRAL_CASHFLOW",
        vector="HLP_TWAP_FLOW_ALPHA",
        source_module="apex/strategies/hlp_liquidation_oi_flow_alpha.py",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        honesty_note="HLP vault counter-flow & public TWAP metaorder sleeve; collecting forward proof.",
    ),
    MasterEngineLiveRailSpec(
        rank=9,
        engine_id="POLYMARKET_DUTCH_BOOK",
        name="Polymarket Binary Dutch-Book Parity (sum < 1.0) & Event Catalyst Arb",
        tier_id="TIER_2_MARKET_NEUTRAL_CASHFLOW",
        vector="PREDICTION_MARKET_ARB",
        source_module="apex/strategies/prediction_market_arb.py",
        target_live_rail_id=LIVE_RAIL_PREDICTION_WEATHER,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        honesty_note="Prediction-market rail built & disarmed; awaiting owner jurisdiction sign-off and registered forward proof.",
    ),
    MasterEngineLiveRailSpec(
        rank=10,
        engine_id="STACK_OMNI_ALL_PILLARS",
        name="All-Pillars Combined stack_omni (13 Sleeves + 22-Family Bandit + Gold + HIP-3 xyz: Stocks)",
        tier_id="TIER_3_UNCHAINED_ALPHA_CONVEX_SHIELD",
        vector="OMNI_ALL_PILLARS",
        source_module="apex/live/stack_exec.py",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_PROVEN_READY,
        honesty_note="PAPER ($0) -> LIVE MAINNET micro-canary ($15-$50/order) -> LIVE MAINNET FULL with exchange stops; zero testnet detours; Mainnet strictly disarmed until owner arms.",
    ),
    MasterEngineLiveRailSpec(
        rank=11,
        engine_id="SHIZU_D1_SMART_EXTRACTOR",
        name="Shizu Dev-Proven Daily Gems (WICK_CONT + ET_5D) + 4-Stage Profit Extractor",
        tier_id="TIER_3_UNCHAINED_ALPHA_CONVEX_SHIELD",
        vector="SHIZU_D1_SMART_HARVEST",
        source_module="apex/fund/live_edge_paper_trader.py",
        target_live_rail_id=LIVE_RAIL_HL_UNIVERSAL,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        honesty_note="Dev-window evidence only; sealed holdout unopened while collecting forward paper proof.",
    ),
    MasterEngineLiveRailSpec(
        rank=12,
        engine_id="BUBLOO_CLUSTER_AND_TAIL_PUTS",
        name="Bubloo Bubblemap 3-Tranche Launch Extractor + Rug-Shield + Funding-Financed OTM Put Tail Hedge",
        tier_id="TIER_3_UNCHAINED_ALPHA_CONVEX_SHIELD",
        vector="BUBBLEMAP_AND_TAIL_HEDGE",
        source_module="apex/fund/bubblemap_cluster_alpha.py",
        target_live_rail_id=LIVE_RAIL_DERIBIT_OPTIONS,
        quant_proof_gate=QUANT_PROOF_COLLECTING,
        secondary_live_rail_ids=(LIVE_RAIL_MEV_FLASHLOAN, LIVE_RAIL_HL_UNIVERSAL),
        honesty_note="Funding-financed OTM crash puts on Deribit paired with Bubloo launch shield; collecting forward proof.",
    ),
)

MASTER_ENGINE_IDS: tuple[str, ...] = tuple(e.engine_id for e in MASTER_ENGINE_LIVE_RAIL_SPECS)


# ---------------------------------------------------------------------------
# Exact Decimal & Canonical Seal Helpers
# ---------------------------------------------------------------------------


class LiveRailMatrixError(ValueError):
    """Fail-closed validation error with a machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


def _req_int(value: Any, name: str, *, min_val: int = 0, max_val: int = _MAX_EPOCH_MS) -> int:
    if type(value) is not int:
        raise LiveRailMatrixError("INVALID_INT", f"{name} must be an exact int")
    if value < min_val or value > max_val:
        raise LiveRailMatrixError("INT_OUT_OF_RANGE", f"{name} outside [{min_val}, {max_val}]")
    return value


def _dec_str(val: Decimal, quantum: Decimal = _Q4) -> str:
    with localcontext(_CTX):
        res = val.quantize(quantum, rounding=ROUND_HALF_EVEN)
    if res == _ZERO:
        res = _ZERO.quantize(quantum)
    return format(res, "f")


def _ratio_and_pct(numerator: int, denominator: int) -> tuple[str, str]:
    if denominator <= 0:
        return _dec_str(_ZERO, _Q4), _dec_str(_ZERO, _Q2)
    with localcontext(_CTX):
        ratio = _D(numerator) / _D(denominator)
        pct = ratio * _HUNDRED
    return _dec_str(ratio, _Q4), _dec_str(pct, _Q2)


def _count_dec_str(count: int) -> str:
    return format(_D(count), "f")


def _sanitize_prose(text: str, max_len: int = 260) -> str:
    clean = _CONTROL_CHAR_RE.sub(" ", str(text or ""))
    return " ".join(clean.split())[:max_len]


def _has_raw_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_has_raw_float(k) or _has_raw_float(v) for k, v in obj.items())
    if isinstance(obj, (list, tuple)):
        return any(_has_raw_float(item) for item in obj)
    return False


def canonical_json(obj: Any) -> str:
    if _has_raw_float(obj):
        raise LiveRailMatrixError("FLOAT_FORBIDDEN", "raw float values are forbidden in live_rail_promotion_matrix")
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def _build_family_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for spec in FAMILY_LIVE_RAIL_SPECS:
        rail: LiveExecutionRailSpec = LIVE_RAIL_BY_ID[spec.target_live_rail_id]
        rows.append({
            "family_id": spec.family_id,
            "launch_tier": spec.launch_tier,
            "collateral_model": spec.collateral_model,
            "venue": spec.venue,
            "target_live_rail_id": rail.rail_id,
            "target_live_rail_module": rail.module_path,
            "target_arming_env": rail.arming_env,
            "secondary_live_rail_ids": list(spec.secondary_live_rail_ids),
            "live_rail_status": LIVE_RAIL_STATUS_BUILT_DISARMED,
            "quant_proof_gate": spec.quant_proof_gate,
            "arming_state": ARMING_STATE_DISARMED,
            "sticky_bleeder_blocked": spec.sticky_bleeder_blocked,
            "honesty_note": spec.honesty_note,
            "live_order_capable": False,
        })
    return rows


def _build_master_engine_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for spec in MASTER_ENGINE_LIVE_RAIL_SPECS:
        rail: LiveExecutionRailSpec = LIVE_RAIL_BY_ID[spec.target_live_rail_id]
        rows.append({
            "rank": spec.rank,
            "engine_id": spec.engine_id,
            "name": spec.name,
            "tier_id": spec.tier_id,
            "vector": spec.vector,
            "source_module": spec.source_module,
            "target_live_rail_id": rail.rail_id,
            "target_live_rail_module": rail.module_path,
            "target_arming_env": rail.arming_env,
            "secondary_live_rail_ids": list(spec.secondary_live_rail_ids),
            "live_rail_status": LIVE_RAIL_STATUS_BUILT_DISARMED,
            "quant_proof_gate": spec.quant_proof_gate,
            "arming_state": ARMING_STATE_DISARMED,
            "honesty_note": spec.honesty_note,
            "live_order_capable": False,
        })
    return rows


def _build_estate_retired_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for part in ESTATE_REGISTRY:
        if part.status != ESTATE_STATUS_RETIRED or part.kind not in ESTATE_RETIRED_KINDS:
            continue
        rows.append({
            "strategy_id": part.name,
            "kind": part.kind,
            "source": _sanitize_prose(part.source, 160),
            "evidence": _sanitize_prose(part.evidence, 240),
            "target_live_rail_id": None,
            "target_live_rail_module": None,
            "target_arming_env": None,
            "live_rail_status": LIVE_RAIL_STATUS_RETIRED_PERMANENTLY,
            "quant_proof_gate": QUANT_PROOF_RETIRED_FAILED,
            "arming_state": ARMING_STATE_DISARMED,
            "live_order_capable": False,
        })
    return rows


def _build_strategy_rows(registry_entries: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for entry in registry_entries:
        rows.append({
            "strategy_id": entry["strategy_id"],
            "module_path": entry["module_path"],
            "human_name": entry["human_name"],
            "desk": entry["desk"],
            "desk_name": entry["desk_name"],
            "primary_venues": list(entry["primary_venues"]),
            "display_venues": list(entry.get("display_venues") or ["icmarkets_mt5" if v == "icmarkets_mt5_demo" else v for v in entry["primary_venues"]]),
            "asset_class": entry["asset_class"],
            "lifecycle_status": entry["lifecycle_status"],
            "is_active_strategy": bool(entry["is_active_strategy"]),
            "family": entry["family"],
            "lane": entry["lane"],
            "target_live_rail_id": entry["target_live_rail_id"],
            "target_live_rail_module": entry["target_live_rail_module"],
            "target_arming_env": entry["target_arming_env"],
            "live_rail_status": entry["live_rail_status"],
            "quant_proof_gate": entry["quant_proof_gate"],
            "arming_state": entry["arming_state"],
            "closed_reason": entry.get("closed_reason", ""),
            "helper_role": entry.get("helper_role", ""),
            "live_order_capable": False,
        })
    return rows


def _build_desk_rows(strategy_rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for desk_id in DESK_IDS:
        desk_items = [r for r in strategy_rows if r["desk"] == desk_id]
        active = [r for r in desk_items if r["is_active_strategy"]]
        active_bound = [
            r for r in active
            if r["target_live_rail_id"] in LIVE_RAIL_BY_ID
            and r["live_rail_status"] == LIVE_RAIL_STATUS_BUILT_DISARMED
        ]
        missing = len(active) - len(active_bound)
        retired = sum(1 for r in desk_items if r["live_rail_status"] == LIVE_RAIL_STATUS_RETIRED_PERMANENTLY)
        helpers = sum(1 for r in desk_items if r["live_rail_status"] == LIVE_RAIL_STATUS_HELPER_ONLY)
        proven = sum(1 for r in active if r["quant_proof_gate"] == QUANT_PROOF_PROVEN_READY)
        collecting = sum(1 for r in active if r["quant_proof_gate"] == QUANT_PROOF_COLLECTING)
        rail_ids = [
            rid for rid in LIVE_RAIL_IDS
            if any(r["target_live_rail_id"] == rid for r in active_bound)
        ]
        ratio_s, pct_s = _ratio_and_pct(len(active_bound), len(active))
        rows.append({
            "desk_id": desk_id,
            "desk_name": MASTER_DESKS[desk_id],
            "total_modules": len(desk_items),
            "active_strategies": len(active),
            "active_with_live_rail": len(active_bound),
            "active_missing_live_rail": missing,
            "retired_permanently": retired,
            "helper_only": helpers,
            "proven_ready_count": proven,
            "collecting_proof_count": collecting,
            "active_live_rail_coverage_ratio": ratio_s,
            "active_live_rail_coverage_pct": pct_s,
            "target_live_rail_ids": rail_ids,
            "arming_state": ARMING_STATE_DISARMED,
        })
    return rows


def _build_rail_rows(
    strategy_rows: Sequence[Mapping[str, Any]],
    family_rows: Sequence[Mapping[str, Any]],
    engine_rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for rail in LIVE_EXECUTION_RAILS:
        bound_strats = [
            r for r in strategy_rows
            if r["is_active_strategy"] and r["target_live_rail_id"] == rail.rail_id
        ]
        bound_fams = [f for f in family_rows if f["target_live_rail_id"] == rail.rail_id]
        bound_engines = [e for e in engine_rows if e["target_live_rail_id"] == rail.rail_id]
        desks = [d for d in DESK_IDS if any(r["desk"] == d for r in bound_strats)]
        proven_strats = sum(1 for r in bound_strats if r["quant_proof_gate"] == QUANT_PROOF_PROVEN_READY)
        collecting_strats = sum(1 for r in bound_strats if r["quant_proof_gate"] == QUANT_PROOF_COLLECTING)
        rows.append({
            **rail.to_dict(),
            "owner_arming_gate": RAIL_OWNER_ARMING_GATES[rail.rail_id],
            "covered_desks": desks,
            "active_strategy_count": len(bound_strats),
            "active_strategy_count_decimal": _count_dec_str(len(bound_strats)),
            "proven_ready_strategy_count": proven_strats,
            "collecting_proof_strategy_count": collecting_strats,
            "family_count": len(bound_fams),
            "family_count_decimal": _count_dec_str(len(bound_fams)),
            "master_engine_count": len(bound_engines),
            "master_engine_count_decimal": _count_dec_str(len(bound_engines)),
            "active_strategy_ids": [r["strategy_id"] for r in bound_strats],
            "family_ids": [f["family_id"] for f in bound_fams],
            "master_engine_ids": [e["engine_id"] for e in bound_engines],
        })
    return rows


def build_live_rail_promotion_matrix_snapshot(
    repo_root: Path | str | None = None,
    *,
    as_of_ms: int = SAMPLE_NOW_MS,
    include_subpackages: bool = True,
) -> dict[str, Any]:
    """Build the viewer-safe, dual-sealed (`snapshot_sha256 == content_sha256`) live-rail matrix."""
    as_of = _req_int(as_of_ms, "as_of_ms", min_val=1)
    root = default_repo_root() if repo_root is None else Path(repo_root)

    registry_entries = build_universal_strategy_registry(root, include_subpackages=include_subpackages)
    reg_summary = summarize_registry(registry_entries)
    strategy_rows = _build_strategy_rows(registry_entries)
    desk_rows = _build_desk_rows(strategy_rows)
    family_rows = _build_family_rows()
    engine_rows = _build_master_engine_rows()
    rail_rows = _build_rail_rows(strategy_rows, family_rows, engine_rows)

    universal_retired_rows = [
        r for r in strategy_rows if r["live_rail_status"] == LIVE_RAIL_STATUS_RETIRED_PERMANENTLY
    ]
    estate_retired_rows = _build_estate_retired_rows()
    sticky_bleeders = [f["family_id"] for f in family_rows if f["sticky_bleeder_blocked"]]

    active_total = reg_summary["active_strategy_count"]
    active_bound = reg_summary["active_with_live_rail_count"]
    active_missing = reg_summary["active_missing_live_rail_count"]
    proven_active = sum(
        1 for r in strategy_rows
        if r["is_active_strategy"] and r["quant_proof_gate"] == QUANT_PROOF_PROVEN_READY
    )
    collecting_active = sum(
        1 for r in strategy_rows
        if r["is_active_strategy"] and r["quant_proof_gate"] == QUANT_PROOF_COLLECTING
    )

    fam_total = len(family_rows)
    fam_bound = sum(
        1 for f in family_rows
        if f["target_live_rail_id"] in LIVE_RAIL_BY_ID
        and f["live_rail_status"] == LIVE_RAIL_STATUS_BUILT_DISARMED
    )
    fam_missing = fam_total - fam_bound

    eng_total = len(engine_rows)
    eng_bound = sum(
        1 for e in engine_rows
        if e["target_live_rail_id"] in LIVE_RAIL_BY_ID
        and e["live_rail_status"] == LIVE_RAIL_STATUS_BUILT_DISARMED
    )
    eng_missing = eng_total - eng_bound

    desks_total = len(desk_rows)
    desks_fully_covered = sum(
        1 for d in desk_rows
        if d["active_strategies"] > 0 and d["active_missing_live_rail"] == 0
    )

    rails_total = len(rail_rows)
    rails_covered = reg_summary["live_rails_covered_count"]
    rails_disarmed = sum(
        1 for r in rail_rows
        if r["arming_state"] == ARMING_STATE_DISARMED and r["default_arming_value"] == "0"
    )

    retired_mapped = sum(
        1 for r in (*universal_retired_rows, *estate_retired_rows)
        if r["target_live_rail_id"] is not None
        or r["target_live_rail_module"] is not None
        or r["target_arming_env"] is not None
    )

    act_ratio, act_pct = _ratio_and_pct(active_bound, active_total)
    fam_ratio, fam_pct = _ratio_and_pct(fam_bound, fam_total)
    eng_ratio, eng_pct = _ratio_and_pct(eng_bound, eng_total)
    desk_ratio, desk_pct = _ratio_and_pct(desks_fully_covered, desks_total)
    rail_cov_ratio, rail_cov_pct = _ratio_and_pct(rails_covered, rails_total)
    rail_dis_ratio, rail_dis_pct = _ratio_and_pct(rails_disarmed, rails_total)
    proven_ratio, proven_pct = _ratio_and_pct(proven_active, active_total)
    collecting_ratio, collecting_pct = _ratio_and_pct(collecting_active, active_total)

    all_disarmed = (
        rails_disarmed == rails_total
        and all(r["arming_state"] == ARMING_STATE_DISARMED for r in strategy_rows)
        and all(f["arming_state"] == ARMING_STATE_DISARMED for f in family_rows)
        and all(e["arming_state"] == ARMING_STATE_DISARMED for e in engine_rows)
        and all(r["arming_state"] == ARMING_STATE_DISARMED for r in estate_retired_rows)
    )

    decimal_counts_and_ratios: dict[str, str] = {
        "total_modules_count": _count_dec_str(len(strategy_rows)),
        "active_strategies_count": _count_dec_str(active_total),
        "active_with_live_rail_count": _count_dec_str(active_bound),
        "active_missing_live_rail_count": _count_dec_str(active_missing),
        "active_live_rail_coverage_ratio": act_ratio,
        "active_live_rail_coverage_pct": act_pct,
        "proven_ready_active_count": _count_dec_str(proven_active),
        "proven_ready_active_ratio": proven_ratio,
        "proven_ready_active_pct": proven_pct,
        "collecting_proof_active_count": _count_dec_str(collecting_active),
        "collecting_proof_active_ratio": collecting_ratio,
        "collecting_proof_active_pct": collecting_pct,
        "desks_total_count": _count_dec_str(desks_total),
        "desks_fully_covered_count": _count_dec_str(desks_fully_covered),
        "desks_covered_ratio": desk_ratio,
        "desks_covered_pct": desk_pct,
        "families_total_count": _count_dec_str(fam_total),
        "families_with_live_rail_count": _count_dec_str(fam_bound),
        "families_missing_live_rail_count": _count_dec_str(fam_missing),
        "families_live_rail_coverage_ratio": fam_ratio,
        "families_live_rail_coverage_pct": fam_pct,
        "master_engines_total_count": _count_dec_str(eng_total),
        "master_engines_with_live_rail_count": _count_dec_str(eng_bound),
        "master_engines_missing_live_rail_count": _count_dec_str(eng_missing),
        "master_engines_live_rail_coverage_ratio": eng_ratio,
        "master_engines_live_rail_coverage_pct": eng_pct,
        "live_rails_total_count": _count_dec_str(rails_total),
        "live_rails_covered_count": _count_dec_str(rails_covered),
        "live_rails_covered_ratio": rail_cov_ratio,
        "live_rails_covered_pct": rail_cov_pct,
        "live_rails_disarmed_count": _count_dec_str(rails_disarmed),
        "live_rails_disarmed_ratio": rail_dis_ratio,
        "live_rails_disarmed_pct": rail_dis_pct,
        "retired_universal_modules_count": _count_dec_str(len(universal_retired_rows)),
        "retired_estate_registry_count": _count_dec_str(len(estate_retired_rows)),
        "retired_permanently_total_count": _count_dec_str(len(universal_retired_rows) + len(estate_retired_rows)),
        "retired_mapped_to_live_rail_count": _count_dec_str(retired_mapped),
        "helper_only_count": _count_dec_str(reg_summary["helper_only_count"]),
    }

    summary: dict[str, Any] = {
        "total_modules_count": len(strategy_rows),
        "active_strategies_count": active_total,
        "active_with_live_rail_count": active_bound,
        "active_missing_live_rail_count": active_missing,
        "active_live_rail_coverage_ratio": act_ratio,
        "active_live_rail_coverage_pct": act_pct,
        "proven_ready_active_count": proven_active,
        "proven_ready_active_share_pct": proven_pct,
        "collecting_proof_active_count": collecting_active,
        "collecting_proof_active_share_pct": collecting_pct,
        "desks_total_count": desks_total,
        "desks_fully_covered_count": desks_fully_covered,
        "desks_covered_pct": desk_pct,
        "families_total_count": fam_total,
        "families_with_live_rail_count": fam_bound,
        "families_missing_live_rail_count": fam_missing,
        "families_live_rail_coverage_ratio": fam_ratio,
        "families_live_rail_coverage_pct": fam_pct,
        "master_engines_total_count": eng_total,
        "master_engines_with_live_rail_count": eng_bound,
        "master_engines_missing_live_rail_count": eng_missing,
        "master_engines_live_rail_coverage_ratio": eng_ratio,
        "master_engines_live_rail_coverage_pct": eng_pct,
        "live_rails_total_count": rails_total,
        "live_rails_covered_count": rails_covered,
        "live_rails_covered_pct": rail_cov_pct,
        "live_rails_disarmed_count": rails_disarmed,
        "live_rails_disarmed_ratio": rail_dis_ratio,
        "live_rails_disarmed_pct": rail_dis_pct,
        "retired_universal_modules_count": len(universal_retired_rows),
        "retired_estate_registry_count": len(estate_retired_rows),
        "retired_permanently_total_count": len(universal_retired_rows) + len(estate_retired_rows),
        "retired_mapped_to_live_rail_count": retired_mapped,
        "helper_only_count": reg_summary["helper_only_count"],
        "by_live_rail": dict(reg_summary["by_live_rail"]),
        "by_live_rail_status": dict(reg_summary["by_live_rail_status"]),
        "by_quant_proof_gate": dict(reg_summary["by_quant_proof_gate"]),
        "all_rails_disarmed_by_default": all_disarmed,
        "zero_active_missing_live_rail": active_missing == 0 and fam_missing == 0 and eng_missing == 0,
        "retired_never_resurrected": retired_mapped == 0,
        "execution_modes": list(EXECUTION_MODES),
        "testnet_retired": TESTNET_RETIRED,
        "mt5_live_authorized": MT5_LIVE_AUTHORIZED,
        "micro_canary_default_usd": MICRO_CANARY_DEFAULT_USD,
        "micro_canary_max_usd": MICRO_CANARY_MAX_USD,
        "decimal_counts_and_ratios": decimal_counts_and_ratios,
    }

    body: dict[str, Any] = {
        "schema": SCHEMA,
        "wave": WAVE,
        "execution_mode": EXECUTION_MODE,
        "execution_modes": list(EXECUTION_MODES),
        "testnet_retired": TESTNET_RETIRED,
        "mt5_live_authorized": MT5_LIVE_AUTHORIZED,
        "micro_canary_default_usd": MICRO_CANARY_DEFAULT_USD,
        "micro_canary_max_usd": MICRO_CANARY_MAX_USD,
        "paper_shadow_only": True,
        "live_order_capable": False,
        "arming_state": ARMING_STATE_DISARMED,
        "default_output_relpath": DEFAULT_OUTPUT_RELPATH,
        "as_of_ms": as_of,
        "valid_live_rail_statuses": list(VALID_LIVE_RAIL_STATUSES),
        "valid_quant_proof_gates": list(VALID_QUANT_PROOF_GATES),
        "summary": summary,
        "live_rails": rail_rows,
        "desks": desk_rows,
        "families": family_rows,
        "router_only_companion_families": [dict(c) for c in ROUTER_ONLY_COMPANION_FAMILIES],
        "master_engines": engine_rows,
        "strategies": strategy_rows,
        "retired_permanently": {
            "resurrection_permitted": False,
            "mapped_to_live_rail_count": retired_mapped,
            "mapped_to_live_rail_count_decimal": _count_dec_str(retired_mapped),
            "universal_registry_retired_count": len(universal_retired_rows),
            "estate_registry_retired_count": len(estate_retired_rows),
            "universal_registry_retired": universal_retired_rows,
            "estate_registry_retired": estate_retired_rows,
            "radar_closed_failed_families": list(RADAR_CLOSED_FAILED_FAMILIES),
            "sticky_bleeder_families": sticky_bleeders,
        },
    }

    if _has_raw_float(body):
        raise LiveRailMatrixError("FLOAT_FORBIDDEN", "raw float detected in live-rail matrix body")
    violations = find_viewer_safety_violations(body)
    if violations:
        raise LiveRailMatrixError("VIEWER_SAFETY_VIOLATION", ", ".join(violations[:10]))

    digest = _sha256_canonical(body)
    snapshot: dict[str, Any] = {
        **body,
        "content_sha256": digest,
        "snapshot_sha256": digest,
    }
    return snapshot


# ---------------------------------------------------------------------------
# Fail-closed verifier & safe atomic writer
# ---------------------------------------------------------------------------


def verify_live_rail_matrix_snapshot(snapshot: Mapping[str, Any]) -> bool:
    """Fail-closed constant-time dual-seal (`snapshot_sha256 == content_sha256`) + invariant check."""
    if not isinstance(snapshot, Mapping):
        return False
    if snapshot.get("schema") != SCHEMA:
        return False
    if (
        snapshot.get("paper_shadow_only") is not True
        or snapshot.get("live_order_capable") is not False
        or snapshot.get("execution_mode") != EXECUTION_MODE
        or snapshot.get("arming_state") != ARMING_STATE_DISARMED
        or snapshot.get("execution_modes") != list(EXECUTION_MODES)
        or snapshot.get("testnet_retired") is not True
        or snapshot.get("mt5_live_authorized") is not True
        or snapshot.get("micro_canary_default_usd") != MICRO_CANARY_DEFAULT_USD
        or snapshot.get("micro_canary_max_usd") != MICRO_CANARY_MAX_USD
    ):
        return False
    if _has_raw_float(snapshot) or find_viewer_safety_violations(snapshot):
        return False

    snap_sha = snapshot.get("snapshot_sha256")
    cont_sha = snapshot.get("content_sha256")
    if (
        not isinstance(snap_sha, str)
        or not isinstance(cont_sha, str)
        or not _HEX64_RE.fullmatch(snap_sha)
        or not _HEX64_RE.fullmatch(cont_sha)
        or not hmac.compare_digest(snap_sha, cont_sha)
    ):
        return False

    unsigned = {k: v for k, v in snapshot.items() if k not in ("snapshot_sha256", "content_sha256")}
    try:
        expected = _sha256_canonical(unsigned)
    except (TypeError, ValueError, LiveRailMatrixError):
        return False
    if not hmac.compare_digest(expected, snap_sha):
        return False

    # Semantic fail-closed guards (even against a maliciously re-signed document).
    rails = snapshot.get("live_rails")
    desks = snapshot.get("desks")
    families = snapshot.get("families")
    engines = snapshot.get("master_engines")
    strategies = snapshot.get("strategies")
    retired_block = snapshot.get("retired_permanently")
    summary = snapshot.get("summary")
    if not (
        isinstance(rails, list)
        and isinstance(desks, list)
        and isinstance(families, list)
        and isinstance(engines, list)
        and isinstance(strategies, list)
        and isinstance(retired_block, Mapping)
        and isinstance(summary, Mapping)
    ):
        return False

    if len(rails) != len(LIVE_RAIL_IDS):
        return False
    if [r.get("rail_id") for r in rails if isinstance(r, Mapping)] != list(LIVE_RAIL_IDS):
        return False
    for r in rails:
        if not isinstance(r, Mapping):
            return False
        spec = LIVE_RAIL_BY_ID.get(str(r.get("rail_id") or ""))
        if spec is None:
            return False
        if (
            r.get("target_live_rail_module") != spec.module_path
            or r.get("target_arming_env") != spec.arming_env
            or r.get("default_arming_value") != "0"
            or r.get("arming_state") != ARMING_STATE_DISARMED
            or r.get("live_rail_status") != LIVE_RAIL_STATUS_BUILT_DISARMED
        ):
            return False

    if len(desks) != len(DESK_IDS):
        return False
    if [d.get("desk_id") for d in desks if isinstance(d, Mapping)] != list(DESK_IDS):
        return False
    for d in desks:
        if (
            not isinstance(d, Mapping)
            or d.get("active_missing_live_rail") != 0
            or d.get("arming_state") != ARMING_STATE_DISARMED
        ):
            return False

    companions = snapshot.get("router_only_companion_families")
    if not isinstance(companions, list):
        return False
    for comp in companions:
        if (
            not isinstance(comp, Mapping)
            or comp.get("target_live_rail_id") not in LIVE_RAIL_BY_ID
            or comp.get("arming_state") != ARMING_STATE_DISARMED
            or comp.get("live_order_capable") is not False
        ):
            return False

    if len(families) != len(FAMILY_LIVE_RAIL_IDS):
        return False
    for f in families:
        if not isinstance(f, Mapping):
            return False
        rid = f.get("target_live_rail_id")
        if (
            rid not in LIVE_RAIL_BY_ID
            or f.get("target_live_rail_module") != LIVE_RAIL_BY_ID[rid].module_path
            or f.get("target_arming_env") != LIVE_RAIL_BY_ID[rid].arming_env
            or f.get("live_rail_status") != LIVE_RAIL_STATUS_BUILT_DISARMED
            or f.get("quant_proof_gate") not in VALID_QUANT_PROOF_GATES
            or f.get("arming_state") != ARMING_STATE_DISARMED
            or f.get("live_order_capable") is not False
        ):
            return False

    if len(engines) != len(MASTER_ENGINE_IDS):
        return False
    for e in engines:
        if not isinstance(e, Mapping):
            return False
        rid = e.get("target_live_rail_id")
        if (
            rid not in LIVE_RAIL_BY_ID
            or e.get("target_live_rail_module") != LIVE_RAIL_BY_ID[rid].module_path
            or e.get("target_arming_env") != LIVE_RAIL_BY_ID[rid].arming_env
            or e.get("live_rail_status") != LIVE_RAIL_STATUS_BUILT_DISARMED
            or e.get("quant_proof_gate") not in VALID_QUANT_PROOF_GATES
            or e.get("arming_state") != ARMING_STATE_DISARMED
            or e.get("live_order_capable") is not False
        ):
            return False

    for s in strategies:
        if not isinstance(s, Mapping):
            return False
        if s.get("live_order_capable") is not False or s.get("arming_state") != ARMING_STATE_DISARMED:
            return False
        sid = str(s.get("strategy_id") or "")
        ls = s.get("lifecycle_status")
        lrs = s.get("live_rail_status")
        qpg = s.get("quant_proof_gate")
        if ls == STATUS_CLOSED or sid in CLOSED_STRATEGY_IDS:
            if (
                lrs != LIVE_RAIL_STATUS_RETIRED_PERMANENTLY
                or qpg != QUANT_PROOF_RETIRED_FAILED
                or s.get("target_live_rail_id") is not None
                or s.get("target_live_rail_module") is not None
                or s.get("target_arming_env") is not None
            ):
                return False
        elif ls == STATUS_HELPER:
            if (
                lrs != LIVE_RAIL_STATUS_HELPER_ONLY
                or qpg != QUANT_PROOF_HELPER_NA
                or s.get("target_live_rail_id") is not None
            ):
                return False
        elif s.get("is_active_strategy") is True:
            rid = s.get("target_live_rail_id")
            if (
                rid not in LIVE_RAIL_BY_ID
                or s.get("target_live_rail_module") != LIVE_RAIL_BY_ID[rid].module_path
                or s.get("target_arming_env") != LIVE_RAIL_BY_ID[rid].arming_env
                or lrs != LIVE_RAIL_STATUS_BUILT_DISARMED
                or qpg not in (QUANT_PROOF_PROVEN_READY, QUANT_PROOF_COLLECTING)
            ):
                return False
        else:
            return False

    if retired_block.get("resurrection_permitted") is not False or retired_block.get("mapped_to_live_rail_count") != 0:
        return False
    for bucket in ("universal_registry_retired", "estate_registry_retired"):
        items = retired_block.get(bucket)
        if not isinstance(items, list):
            return False
        for item in items:
            if not isinstance(item, Mapping):
                return False
            if (
                item.get("live_rail_status") != LIVE_RAIL_STATUS_RETIRED_PERMANENTLY
                or item.get("quant_proof_gate") != QUANT_PROOF_RETIRED_FAILED
                or item.get("target_live_rail_id") is not None
                or item.get("target_live_rail_module") is not None
                or item.get("target_arming_env") is not None
                or item.get("arming_state") != ARMING_STATE_DISARMED
                or item.get("live_order_capable") is not False
            ):
                return False

    actual_active = sum(1 for s in strategies if s.get("is_active_strategy") is True)
    actual_retired_u = len(retired_block["universal_registry_retired"])
    actual_retired_e = len(retired_block["estate_registry_retired"])
    if (
        summary.get("total_modules_count") != len(strategies)
        or summary.get("active_strategies_count") != actual_active
        or summary.get("active_with_live_rail_count") != actual_active
        or summary.get("active_missing_live_rail_count") != 0
        or summary.get("families_total_count") != len(families)
        or summary.get("families_with_live_rail_count") != len(families)
        or summary.get("families_missing_live_rail_count") != 0
        or summary.get("master_engines_total_count") != len(engines)
        or summary.get("master_engines_with_live_rail_count") != len(engines)
        or summary.get("master_engines_missing_live_rail_count") != 0
        or summary.get("live_rails_total_count") != len(rails)
        or summary.get("live_rails_disarmed_count") != len(rails)
        or summary.get("retired_universal_modules_count") != actual_retired_u
        or summary.get("retired_estate_registry_count") != actual_retired_e
        or summary.get("retired_mapped_to_live_rail_count") != 0
        or summary.get("all_rails_disarmed_by_default") is not True
        or summary.get("zero_active_missing_live_rail") is not True
        or summary.get("retired_never_resurrected") is not True
    ):
        return False

    return True


def _assert_safe_output_path(out_path: Path) -> None:
    norm = str(out_path).replace("\\", "/").lower()
    if "state/mainnet" in norm:
        raise LiveRailMatrixError("MAINNET_WRITE_FORBIDDEN", "refusing write under state/mainnet")
    if out_path.is_symlink():
        raise LiveRailMatrixError("SYMLINK_FORBIDDEN", "refusing write to symlink target")
    if out_path.parent.exists() and out_path.parent.is_symlink():
        raise LiveRailMatrixError("SYMLINK_FORBIDDEN", "refusing write into symlink parent directory")


def write_live_rail_promotion_matrix_snapshot(
    out_path: Path | str,
    *,
    repo_root: Path | str | None = None,
    as_of_ms: int = SAMPLE_NOW_MS,
) -> dict[str, Any]:
    """Build, verify, and atomically persist `state/live_rail_promotion_matrix.json`."""
    target = Path(out_path)
    _assert_safe_output_path(target)
    snapshot = build_live_rail_promotion_matrix_snapshot(repo_root=repo_root, as_of_ms=as_of_ms)
    if not verify_live_rail_matrix_snapshot(snapshot):
        raise LiveRailMatrixError("SELF_VERIFY_FAILED", "snapshot failed fail-closed verification before write")
    target.parent.mkdir(parents=True, exist_ok=True)
    _assert_safe_output_path(target)
    payload = json.dumps(snapshot, sort_keys=True, indent=2, ensure_ascii=True, allow_nan=False) + "\n"
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        replace_retry(tmp, target)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return snapshot


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.fund.live_rail_promotion_matrix",
        description="APEX Wave 51-4 unified live-rail binding & 2-part readiness matrix (paper-shadow only)",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="print the dual-sealed matrix JSON")
    parser.add_argument("--as-of-ms", type=int, default=SAMPLE_NOW_MS, help="explicit UTC epoch ms")
    parser.add_argument("--out", default=None, help="optional path to atomically save the dual-sealed JSON")
    args = parser.parse_args(argv)
    if args.out:
        snap = write_live_rail_promotion_matrix_snapshot(args.out, as_of_ms=args.as_of_ms)
    else:
        snap = build_live_rail_promotion_matrix_snapshot(as_of_ms=args.as_of_ms)
    if args.as_json:
        print(json.dumps(snap, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False))
        return 0
    s = snap["summary"]
    print(f"APEX Live-Rail Promotion Matrix ({snap['schema']}) | wave={snap['wave']}")
    print(
        f"  active strategies: {s['active_with_live_rail_count']}/{s['active_strategies_count']} "
        f"(missing={s['active_missing_live_rail_count']}, pct={s['active_live_rail_coverage_pct']}%)"
    )
    print(
        f"  desks: {s['desks_fully_covered_count']}/{s['desks_total_count']} | "
        f"families: {s['families_with_live_rail_count']}/{s['families_total_count']} | "
        f"master engines: {s['master_engines_with_live_rail_count']}/{s['master_engines_total_count']}"
    )
    print(
        f"  rails covered: {s['live_rails_covered_count']}/{s['live_rails_total_count']} | "
        f"disarmed: {s['live_rails_disarmed_count']}/{s['live_rails_total_count']} ({snap['arming_state']})"
    )
    print(
        f"  retired permanently: {s['retired_universal_modules_count']} registry + "
        f"{s['retired_estate_registry_count']} estate (mapped={s['retired_mapped_to_live_rail_count']})"
    )
    print(f"  snapshot_sha256 == content_sha256: {snap['snapshot_sha256']}")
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
    "WAVE",
    "DEFAULT_OUTPUT_RELPATH",
    "SAMPLE_NOW_MS",
    "ARMING_STATE_DISARMED",
    "LIVE_EXECUTION_RAILS",
    "LIVE_RAIL_IDS",
    "LIVE_RAIL_BY_ID",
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
    "RAIL_OWNER_ARMING_GATES",
    "FamilyLiveRailSpec",
    "FAMILY_LIVE_RAIL_SPECS",
    "FAMILY_LIVE_RAIL_IDS",
    "ROUTER_ONLY_COMPANION_FAMILIES",
    "MasterEngineLiveRailSpec",
    "MASTER_ENGINE_LIVE_RAIL_SPECS",
    "MASTER_ENGINE_IDS",
    "LiveRailMatrixError",
    "canonical_json",
    "build_live_rail_promotion_matrix_snapshot",
    "verify_live_rail_matrix_snapshot",
    "write_live_rail_promotion_matrix_snapshot",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
