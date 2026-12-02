"""Top-profit live intent dispatcher (Wave 53-4, Lane B, standalone): owner signals -> ranked, mainnet-only StrategyIntents.

What it is. The one place a signal from the owner's complete live list (the 7 Wave 35-C top-profit winners, the 12 master engines,
the 6 flashloan vectors, the 11 zero-cap bots, the 22 live-marked families and every active registry strategy) becomes
apex.live.universal_fleet_launcher.StrategyIntent rows for UniversalFleetLauncher.run_cycle(). It decides; it never sends. No live
entry point imports it (tests/test_live_reachability.py), so LIVE_ORDER_CAPABLE is False. The launcher keeps arming (master and
per-rail env flags), caps, the proof gate, Center Book netting, the write-ahead journal and the halt path, and every rail module keeps
its own venue gates. This module adds the gates that need the whole signal (paired legs, wings, ladders, budgets) before any leg
reaches a rail. MT5_GOLD_FX_BRIDGE intents are built (with their protective SL) but the launcher keeps that rail LIVE-LOCKED under
the owner's standing MT5 read-only rule; nothing here lifts it.

MAINNET ONLY. STRICT_MAINNET_ONLY is True and TESTNET_ALLOWED is False: a signal or market state not marked MAINNET, a leg or quote
marked anything else, a testnet / demo / paper flag that is not the bool False, or a venue named like a testnet / demo / sandbox /
paper venue is refused. Paper books never come through here.

PRIORITY (profit_priority). The batch lists intents in this order, and every intent id starts with it ("tp<p>o-" opening, "tp<p>r-"
reduction), so the launcher's own (rail, intent_id) admission order under a per-rail cap follows it as well.
  0  Tier I zero-capital flashloan & MEV: engines #1-#5, vectors V1-V6, the 11 standalone bots (private channels only, 8/8 gates)
  1  market-neutral & funding cash flow: Wave 35-C #1 and #7, engines #6-#9
  2  high-conviction directional, options VRP, gold / macro, convex tail: Wave 35-C #2-#6, engines #10-#12
  3  universal translation: every active registry strategy and every live-marked family, on its own rail
  Risk reductions are listed first; within a priority the highest expected net edge (bp) comes first.

STATE TRANSITIONS (one signal inside build_executable_batch)
  HALT            -> halt_requests (never gated, not even by format) -> dispatch_batch(): launcher.emergency_global_halt(...)
  REDUCE/FLATTEN  -> format and mainnet checks only -> reduce_only intents. Never filtered as a loser or bleeder, never clipped, no
                     quote / stop / edge / cap gate. A testnet target is not a mainnet position and is still refused.
  OPEN            -> mainnet -> retired-loser / bleeder block -> catalog entry and its rail allowlist -> fresh quotes -> HIP-3 dex
                     allowlist -> forbidden tactics -> structure gates of the entry's kind -> protective stops -> net edge > 0
                     -> notional cap (micro canary and/or the signal's own), applied to the whole leg group -> intent ids -> intents
  any refusal     -> one rejection row (code, detail) for the signal; none of its legs is emitted (all legs or none)

INVARIANTS
  D1 No opening leaves for a strategy or family in PERMANENTLY_RETIRED_LOSERS, or a family the bleeder book blocked (net PnL <= -200
     USD; sticky for the dispatcher's life; seeded with LIQUIDATION_REBOUND). Reductions of such positions always leave.
  D2 Money is Decimal end to end; float, bool, NaN, Infinity, and non-positive sizes and prices are refused. No float literal here.
  D3 A short option leaves only with its protective long wing (same currency, expiry and type, further out of the money, covering its
     contracts) in the same group, listed before it. A paired delta-neutral group nets to $0 notional before and after the cap. Every
     leg on HL, CEX or MT5, and every meme leg, carries a protective stop on the losing side of the book, within STOP_MAX_DIST.
  D4 MEV legs travel only a private channel valid for their chain (public_mempool never), with 8/8 safety gates, the on-chain atomic
     revert check, hard line 1 declared clean, and a positive net after gas, flash fee and builder tip.
  D5 The same signal (strategy, signal id, cycle, leg) always yields the same intent id whatever the cap, so a retry can never double
     an order: the launcher's journal refuses an id it has dispatched.
  D6 Every opening carries a notional cap; in LIVE_MAINNET_CANARY mode it is at most MAX_MICRO_CANARY_USD per leg.

FAILURE MODES
  stale / future / crossed / missing quote -> that signal is refused (openings only; reductions do not wait for a book)
  malformed number, label or leg           -> that signal is refused; the rest of the batch is unaffected
  bleeder telemetry unparseable            -> that family is blocked (fail closed); a malformed telemetry map blocks every opening
  market state not MAINNET                 -> every signal but HALT is refused
  crash mid-batch                          -> nothing was sent: building a batch has no side effects; rebuild from the same signals
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, Context, Decimal, DivisionByZero, InvalidOperation, Overflow
from types import MappingProxyType
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from .defi_yield_clmm_exec import ALLOWED_PROTOCOLS, CLMM_PROTOCOLS, MAX_RESIDUAL_DELTA_FRAC, MIN_POST_HF
from .flashloan_mev_coordinator import (
    BOT_CHAINS,
    CHAIN_CHANNELS,
    CHANNEL_PUBLIC_MEMPOOL,
    FLASHLOAN_VECTORS,
    REQUIRED_SAFETY_GATES,
    STANDALONE_BOTS,
)
from .hl_universal_router import HIP3_DEXES, MAX_CLOCK_SKEW_MS, MAX_QUOTE_AGE_MS, STOP_MAX_DIST
from .universal_fleet_launcher import LIVE_LOCKED_RAILS, VENUE_RAILS, StrategyIntent, UniversalFleetLauncher

LIVE_ORDER_CAPABLE = False            # no live entry point imports this module; it builds intents and sends nothing
EXECUTION_MODE = "INTENT_DISPATCH_ONLY"
STRICT_MAINNET_ONLY = True
TESTNET_ALLOWED = False
MODULE_ID = "apex.live.top_profit_live_dispatcher"
SCHEMA = "apex.live.top_profit_live_dispatcher.v1"

NETWORK_MAINNET = "MAINNET"
MODE_LIVE_MAINNET_CANARY = "LIVE_MAINNET_CANARY"
MODE_LIVE_MAINNET_SCALED = "LIVE_MAINNET_SCALED"
DISPATCH_MODES: Tuple[str, ...] = (MODE_LIVE_MAINNET_CANARY, MODE_LIVE_MAINNET_SCALED)
DEFAULT_MICRO_CANARY_USD = Decimal(25)
MAX_MICRO_CANARY_USD = Decimal(50)
MAX_LEG_NOTIONAL_USD = Decimal(10) ** 12
DEFAULT_MAX_SLIPPAGE_BPS = Decimal(50)
BLEEDER_BLOCK_USD = Decimal(-200)
STICKY_BLEEDER_SEED: Mapping[str, Decimal] = MappingProxyType({"LIQUIDATION_REBOUND": Decimal("-222.78")})
WEEKEND_FADE_STEP1_CAP_FRAC = Decimal("0.25")
TAIL_HEDGE_MAX_FUNDING_FRAC = Decimal("0.25")
LOCKED_PROFIT_SWEEP_FRAC = Decimal("0.30")
CARRY_MAX_HOLD_S = 86_400
BUBLOO_POOL_CAP_FRAC = Decimal("0.04")
BUBLOO_HARD_STOP_MULT = Decimal("0.88")
BUBLOO_RUNNER_TRAIL_FRAC = Decimal("-0.08")
BUBLOO_TRANCHES: Tuple[Tuple[str, Decimal, Optional[Decimal]], ...] = (
    ("TP1_QUICK_CASH", Decimal("0.40"), Decimal("1.15")),
    ("TP2_CORE_HARVEST", Decimal("0.35"), Decimal("1.35")),
    ("TP3_CHANDELIER_RUNNER", Decimal("0.25"), None),
)
PRED_MIN_PRICE = Decimal("0.01")
PRED_MAX_PRICE = Decimal("0.99")
MAX_LEGS = 8
MAX_EDGE_BPS = Decimal(100000)
_MAX_EPOCH_MS = 253_402_300_799_999
_MAX_INT = 10 ** 18
_USD_MAX_DP = 8

# ----------------------------------------------------------------------------------------------------------------------- rails
RAIL_HL = "HL_UNIVERSAL_PERP_HIP3"
RAIL_MEV = "ZERO_CAP_MEV_FLASHLOAN_11BOTS"
RAIL_CEX = "CEX_MULTI_VENUE_PERP_SPOT"
RAIL_MT5 = "MT5_GOLD_FX_BRIDGE"
RAIL_DERIBIT = "DERIBIT_OPTIONS_VOL_SURFACE"
RAIL_PRED = "PREDICTION_MARKETS_WEATHER"
RAIL_DEFI = "DEFI_YIELD_ACTIVE_CLMM_LP"
_RAILS: Tuple[str, ...] = (RAIL_HL, RAIL_MEV, RAIL_CEX, RAIL_MT5, RAIL_DERIBIT, RAIL_PRED, RAIL_DEFI)
if len(_RAILS) != 7 or set(_RAILS) != set(VENUE_RAILS):
    raise RuntimeError("rail ids drifted from apex.live.universal_fleet_launcher.VENUE_RAILS")
if len(FLASHLOAN_VECTORS) != 6 or len(STANDALONE_BOTS) != 11:
    raise RuntimeError("flashloan vectors / standalone bots drifted from apex.live.flashloan_mev_coordinator")

_CHAINS: FrozenSet[str] = frozenset(CHAIN_CHANNELS)
RAIL_VENUES: Mapping[str, FrozenSet[str]] = MappingProxyType({
    RAIL_HL: frozenset({"hyperliquid"}),
    RAIL_MEV: _CHAINS,
    RAIL_CEX: frozenset({"binance", "bybit", "okx"}),
    RAIL_MT5: frozenset({"icmarkets"}),
    RAIL_DERIBIT: frozenset({"deribit"}),
    RAIL_PRED: frozenset({"polymarket", "kalshi"}),
    RAIL_DEFI: _CHAINS - {"sui"},
})
STOP_REQUIRED_RAILS: FrozenSet[str] = frozenset({RAIL_HL, RAIL_CEX, RAIL_MT5})
MARKET_TYPES: Tuple[str, ...] = ("PERP", "SPOT", "OPTION", "OUTCOME", "POOL", "BUNDLE", "CFD")

# ----------------------------------------------------------------------------------------------------------------------- hard lists
# Mirrors of Lane A constants (apex/universal_strategy_infra_adapter.py, apex/fund/solana_jito_bubloo_extractor.py). This module may
# not import Lane A code; tests/test_wave53_top_profit_live_dispatcher.py pins each mirror to its source.
KAMINO_IDENTIFIERS: FrozenSet[str] = frozenset({"kamino", "klend", "kamino_lend", "kamino_lending"})
FORBIDDEN_TACTIC_TAGS: FrozenSet[str] = frozenset({
    "spoofing", "layering", "wash_trading", "wash_volume", "self_match", "oracle_manipulation",
    "price_pushing", "bundled_rug_launch", "coordinated_pump_dump", "sandwich_attack",
    "frontrun_sandwich", "insider_leak", "mnpi", "non_public_leak",
})
BUBLOO_HARD_RISK_FLAGS: FrozenSet[str] = frozenset({
    "AUTHORITIES_UNVERIFIED", "MINT_AUTH_ACTIVE", "FREEZE_AUTH_ACTIVE", "PARABOLIC_BLOWOFF", "CABAL_BUNDLE", "HONEYPOT",
    "RUG_SHIELD_VETO", "BUNDLED_LAUNCH",
})
_RUG_TRUE_FLAGS: Tuple[str, ...] = ("rug_shield_veto", "honeypot", "bundled", "exit_required")

# The 23 closed registry modules, the 31 retired estate strategies, the radar's closed families, and the short names the owner uses.
RETIRED_REGISTRY_MODULES: Tuple[str, ...] = (
    "gold_sar.engine", "gold_sar.study", "strategies.carry_maker24", "strategies.carry_maker_bounded",
    "strategies.funding_dispersion_carry", "strategies.funding_persistence", "strategies.hl_mm.paper", "strategies.hl_mm.policy",
    "strategies.hl_mm.study", "strategies.l1_qp_optimizer", "strategies.low_turnover_blend", "strategies.orthogonal_factors",
    "strategies.spot_perp_basis", "strategies.stopgrid", "strategies.stopgrid_study", "strategies.xyz_clientele_tug",
    "throne.strategies.breakout_strategy", "throne.strategies.liquidity_sweep", "throne.strategies.mean_reversion_strategy",
    "throne.strategies.momentum_strategy", "throne.strategies.scalping_strategy", "throne.strategies.sr_fibo_wrapper",
    "throne.strategies.trend_continuation",
)
RETIRED_ESTATE_STRATEGIES: Tuple[str, ...] = (
    "analyst.grok", "bot_rules", "carry_rotation", "cnn_1m_online", "combined_filters", "crypto_bot_lstm", "enigma_lstm",
    "flow_signals", "funding_carry_harvest", "gemini_bot", "hl_crowding_signals", "hl_native_book", "hlp_position_signal",
    "hype_flow", "ict_smc", "market_making", "miro_fish_swarm", "ml_1m_search", "new_listing_short", "polymarket_bot",
    "positioning_edges", "pyramiding", "scalp_1m_layering", "throne_lstms", "tv_gold_rules", "vault_selection", "venue_gap",
    "volume_breakout_layering", "wallet_skill", "weekly_reversal", "young_short",
)
RADAR_CLOSED_FAILED_FAMILIES: Tuple[str, ...] = (
    "roc_reset", "buy_the_breakers", "lead_lag", "hour_season", "round_numbers", "xyz_mom", "stopgrid",
)
RETIRED_SHORT_NAMES: Tuple[str, ...] = (
    "gold_sar", "gold_sar_engine", "hl_mm", "hl_mm_engine", "hl_mm.paper", "hl_mm.policy", "hl_mm.study", "carry_maker24",
    "carry_maker_bounded", "funding_dispersion_carry", "funding_persistence", "l1_qp_optimizer", "l1_qp_netted",
    "low_turnover_blend", "low_turnover_xs_vol_carry_blend", "orthogonal_factors", "spot_perp_basis", "spot_perp_basis_resid",
    "stopgrid_study", "xyz_clientele_tug", "throne",
)
PERMANENTLY_RETIRED_LOSERS: FrozenSet[str] = frozenset(
    n.lower() for n in RETIRED_REGISTRY_MODULES + RETIRED_ESTATE_STRATEGIES + RADAR_CLOSED_FAILED_FAMILIES + RETIRED_SHORT_NAMES)


def is_retired_loser(name: Any) -> bool:
    """True when name (any case, with or without an 'apex.' / 'strategies.' prefix) is a permanently retired loser."""
    if not isinstance(name, str) or not name:
        return False
    n = name.strip().lower()
    cands = {n}
    for prefix in ("apex.", "strategies."):
        if n.startswith(prefix):
            cands.add(n[len(prefix):])
    cands.update({"strategies." + c for c in list(cands)})
    return any(c in PERMANENTLY_RETIRED_LOSERS for c in cands)


# ----------------------------------------------------------------------------------------------------------------------- catalog
P0_ZERO_CAP_MEV, P1_MARKET_NEUTRAL, P2_HIGH_CONVICTION, P3_UNIVERSAL = 0, 1, 2, 3
PRIORITY_NAMES: Mapping[int, str] = MappingProxyType({
    0: "P0_ZERO_CAP_FLASHLOAN_MEV", 1: "P1_MARKET_NEUTRAL_FUNDING_CASHFLOW",
    2: "P2_HIGH_CONVICTION_DIRECTIONAL_VRP_MACRO_TAIL", 3: "P3_UNIVERSAL_ACTIVE_TRANSLATION",
})
G_TOP, G_ENGINE, G_VECTOR, G_BOT, G_FAMILY, G_ACTIVE = (
    "TOP_PROFIT_CHERRY_PICKED", "MASTER_ENGINE", "FLASHLOAN_VECTOR", "STANDALONE_BOT", "LIVE_FAMILY", "ACTIVE_STRATEGY")
K_MEV, K_CLMM, K_DEFI, K_PAIR, K_CARRY_ALO, K_DIRECTIONAL = (
    "MEV_ATOMIC_BUNDLE", "CLMM_DELTA_HEDGED_ENGINE", "DEFI_YIELD", "PAIRED_DELTA_NEUTRAL", "POST_ONLY_CARRY_MAKER", "DIRECTIONAL_STOPPED")
K_WEEKEND, K_OPTIONS, K_BETA_HEDGED, K_PRED, K_SHIZU, K_BUBLOO, K_MEME = (
    "WEEKEND_GAP_FADE", "OPTIONS_DEFINED_RISK", "BETA_HEDGED_SHORT", "PREDICTION_BUY_ONLY", "SHIZU_DAILY_EXTRACTOR",
    "BUBLOO_LAUNCH_OR_TAIL", "MEME_PRIVATE_STOPPED")
R_SPOT_CEX_LONG_HL_PERP_SHORT = "SPOT_CEX_LONG__HL_PERP_SHORT"
R_HL_VS_CEX_PERP = "HL_PERP_VS_CEX_PERP"
R_HL_SPOT_LONG_HL_PERP_SHORT = "HL_SPOT_LONG__HL_PERP_SHORT"
R_GOLD = "GOLD_PAXG_XYZ_GOLD_XAUUSD"
R_HIP3_TRADFI = "HIP3_XYZ_TRADFI"
R_STRADDLE = "SHORT_STRADDLE_WINGED"
SHIZU_GEMS: Mapping[str, str] = MappingProxyType({"WICK_CONT": "SHIZU_D1_WICK_CONT", "ET_5D": "SHIZU_D1_EFFICIENT_TREND_5D"})
CLMM_ENGINE_VECTORS: Tuple[str, ...] = ("V4_ATOMIC_REFI_LOOP", "V5_JIT_LIQUIDITY", "CLMM_ACTIVE_LP")


@dataclass(frozen=True)
class CatalogEntry:
    key: str
    name: str
    priority: int
    group: str
    rails: Tuple[str, ...]            # rails[0] is the target rail, the rest its declared companions
    kind: str
    family: str
    ref: str = ""
    desk: str = ""
    oos_sr: Optional[str] = None
    vectors: Tuple[str, ...] = ()
    rule: str = ""
    chains: FrozenSet[str] = frozenset()


def _e(key: str, name: str, priority: int, group: str, rails: Tuple[str, ...], kind: str, family: str = "", **kw: Any) -> CatalogEntry:
    return CatalogEntry(key=key, name=name, priority=priority, group=group, rails=rails, kind=kind, family=family or key, **kw)


W35C_TOP_PROFIT: Tuple[CatalogEntry, ...] = (
    _e("SPOT_PERP_BASIS_CARRY_DN", "Spot-perp basis carry, delta neutral (CEX spot long + HL perp short)", 1, G_TOP,
       (RAIL_CEX, RAIL_HL), K_PAIR, ref="W35C#1", oos_sr="9.88", rule=R_SPOT_CEX_LONG_HL_PERP_SHORT),
    _e("XYZ_WEEKEND_GAP_FADE_FILTERED", "HIP-3 xyz: weekend gap fade, filtered (Step-1 25% cap)", 2, G_TOP, (RAIL_HL,), K_WEEKEND,
       ref="W35C#2", oos_sr="2.61"),
    _e("BVOL_VRP_SHORT_STRADDLE_HEDGED", "BVOL VRP short straddle with protective wings", 2, G_TOP, (RAIL_DERIBIT,), K_OPTIONS,
       ref="W35C#3", oos_sr="1.91", rule=R_STRADDLE),
    _e("GOLD_PAXG_TREND_CARRY", "Gold PAXG / HIP-3 gold trend carry with IC Markets XAUUSD companion", 2, G_TOP, (RAIL_HL, RAIL_MT5),
       K_DIRECTIONAL, ref="W35C#4", oos_sr="1.58", rule=R_GOLD),
    _e("MACRO_ETF_RISK_PARITY_TREND", "Global macro 4-pillar trend-filtered risk parity", 2, G_TOP, (RAIL_HL, RAIL_MT5), K_DIRECTIONAL,
       ref="W35C#5", oos_sr="1.34", rule=R_HIP3_TRADFI),
    _e("TOKEN_UNLOCK_CLIFF_SHORT_HEDGED", "Token unlock cliff short with BTC/ETH beta hedge", 2, G_TOP, (RAIL_HL, RAIL_CEX),
       K_BETA_HEDGED, ref="W35C#6", oos_sr="0.81"),
    _e("FUNDING_CARRY_BINANCE_RANKED_FUSED", "Binance-ranked fused funding carry, post-only ALO on HL", 1, G_TOP, (RAIL_HL,),
       K_CARRY_ALO, ref="W35C#7"),
)

MASTER_ENGINES: Tuple[CatalogEntry, ...] = (
    _e("V2_HYPERLEND_LIQ_KEEPER", "HyperLend / Morpho HyperEVM flash-liquidation & OEV keeper", 0, G_ENGINE, (RAIL_MEV,), K_MEV,
       ref="ENGINE#1", vectors=("V2_OEV_LIQUIDATION",), chains=frozenset({"hyperevm"})),
    _e("V1_SOLANA_KAMINO_JITO_ARB", "Solana Kamino flash-borrow + Jito atomic multi-AMM bundles", 0, G_ENGINE, (RAIL_MEV,), K_MEV,
       family="SOLANA_DEX_ATOMIC_ARB", ref="ENGINE#2", vectors=("V1_ATOMIC_DEX_ARB",), chains=frozenset({"solana"})),
    _e("V3_LST_PEG_FLASH_ARB", "HyperEVM kHYPE / stHYPE & stablecoin peg flash-arb", 0, G_ENGINE, (RAIL_MEV, RAIL_DEFI), K_MEV,
       ref="ENGINE#3", vectors=("V3_PEG_MINT_REDEEM",), chains=frozenset({"hyperevm"})),
    _e("V6_HYPEREVM_CORE_SOLVER", "HyperEVM AMM <-> HyperCore precompile arb & intent/bridge solver", 0, G_ENGINE, (RAIL_MEV, RAIL_HL),
       K_MEV, ref="ENGINE#4", vectors=("V6_CROSS_DOMAIN_SOLVER",), chains=frozenset({"hyperevm"})),
    _e("V4_V5_CLMM_JIT_REFI", "Delta-hedged active CLMM LP, single-block JIT & one-tx debt refi loop", 0, G_ENGINE,
       (RAIL_DEFI, RAIL_HL), K_CLMM, ref="ENGINE#5", vectors=("V4_ATOMIC_REFI_LOOP", "V5_JIT_LIQUIDITY")),
    _e("XARB_DELTA_NEUTRAL", "Synchronized delta-neutral cross-venue funding arb (HL <-> Bybit/Binance)", 1, G_ENGINE,
       (RAIL_CEX, RAIL_HL), K_PAIR, family="CROSS_VENUE_FUNDING_ARB", ref="ENGINE#6", rule=R_HL_VS_CEX_PERP),
    _e("NATIVE_CARRY_ALO_MAKER", "Hyperliquid native carry + persistence + bounded 24h post-only ALO maker", 1, G_ENGINE, (RAIL_HL,),
       K_CARRY_ALO, ref="ENGINE#7"),
    _e("HLP_WHALE_TWAP_FLOW", "Hyperliquid HLP vault counter-position + declared TWAP metaorder flow", 1, G_ENGINE, (RAIL_HL,),
       K_DIRECTIONAL, ref="ENGINE#8"),
    _e("POLYMARKET_DUTCH_BOOK", "Polymarket binary Dutch-book parity & Kalshi event / weather arb", 1, G_ENGINE, (RAIL_PRED,), K_PRED,
       ref="ENGINE#9"),
    _e("STACK_OMNI_ALL_PILLARS", "stack_omni: 13 sleeves + 22-family bandit + gold + HIP-3 xyz:", 2, G_ENGINE, (RAIL_HL,),
       K_DIRECTIONAL, ref="ENGINE#10"),
    _e("SHIZU_D1_SMART_EXTRACTOR", "Shizu daily gems (WICK_CONT, ET_5D) + 30% locked-profit extraction", 2, G_ENGINE, (RAIL_HL,),
       K_SHIZU, ref="ENGINE#11"),
    _e("BUBLOO_CLUSTER_AND_TAIL_PUTS", "Bubloo 3-tranche launch extractor + funding-financed OTM crash puts", 2, G_ENGINE,
       (RAIL_DERIBIT, RAIL_MEV, RAIL_HL), K_BUBLOO, family="BUBBLEMAP_CLUSTER_ALPHA", ref="ENGINE#12"),
)

FLASHLOAN_VECTOR_ENTRIES: Tuple[CatalogEntry, ...] = tuple(
    _e(v, f"Zero-capital flashloan vector {v}", 0, G_VECTOR, (RAIL_MEV,), K_MEV, ref=v.split("_", 1)[0], vectors=(v,))
    for v in FLASHLOAN_VECTORS)

STANDALONE_BOT_ENTRIES: Tuple[CatalogEntry, ...] = tuple(
    _e(b, f"Zero-capital standalone bot {b}", 0, G_BOT, (RAIL_MEV,), K_MEV, ref="BOT", chains=BOT_CHAINS[b])
    for b in STANDALONE_BOTS)

_FAMILY_ROWS: Tuple[Tuple[str, Tuple[str, ...], str, str], ...] = (
    ("HYPEREVM_ATOMIC_FLASH_ARB", (RAIL_MEV,), K_MEV, ""),
    ("SOLANA_DEX_ATOMIC_ARB", (RAIL_MEV,), K_MEV, ""),
    ("BUBBLEMAP_CLUSTER_ALPHA", (RAIL_MEV, RAIL_HL), K_MEME, ""),
    ("CROSS_VENUE_FUNDING_ARB", (RAIL_CEX, RAIL_HL), K_PAIR, R_HL_VS_CEX_PERP),
    ("HL_SPOT_PERP_BASIS", (RAIL_HL,), K_PAIR, R_HL_SPOT_LONG_HL_PERP_SHORT),
    ("HL_ORACLE_MARK_MEANREV", (RAIL_HL,), K_DIRECTIONAL, ""),
    ("HL_EXTREME_FUNDING_CARRY", (RAIL_HL,), K_DIRECTIONAL, ""),
    ("MOMENTUM_BREAKOUT", (RAIL_HL,), K_DIRECTIONAL, ""),
    ("LIQUIDATION_REBOUND", (RAIL_HL,), K_DIRECTIONAL, ""),
    ("FACTOR_RV_DISPERSION", (RAIL_HL,), K_DIRECTIONAL, ""),
    ("OI_CROWDING_SQUEEZE", (RAIL_HL,), K_DIRECTIONAL, ""),
    ("MACRO_GOLD_TREND", (RAIL_HL, RAIL_MT5), K_DIRECTIONAL, ""),
    ("VOL_TAIL_OVERLAY", (RAIL_DERIBIT, RAIL_HL), K_OPTIONS, ""),
    ("KALMAN_ECOSYSTEM_PAIRS", (RAIL_HL,), K_DIRECTIONAL, ""),
    ("LEAD_LAG_CATCHUP", (RAIL_HL, RAIL_CEX), K_DIRECTIONAL, ""),
    ("INTRADAY_BREADTH_THRUST", (RAIL_HL,), K_DIRECTIONAL, ""),
    ("SMC_LIQUIDITY_SWEEP", (RAIL_HL,), K_DIRECTIONAL, ""),
    ("FUNDING_PERSISTENCE_CARRY", (RAIL_HL,), K_DIRECTIONAL, ""),
    ("VOL_DISPERSION_RV", (RAIL_DERIBIT, RAIL_HL), K_OPTIONS, ""),
    ("SHIZU_D1_WICK_CONT", (RAIL_HL,), K_DIRECTIONAL, ""),
    ("SHIZU_D1_EFFICIENT_TREND_5D", (RAIL_HL,), K_DIRECTIONAL, ""),
    ("POLYMARKET_EVENT_ALPHA", (RAIL_PRED,), K_PRED, ""),
)
LIVE_FAMILY_ENTRIES: Tuple[CatalogEntry, ...] = tuple(
    _e(f, f"Live-marked family {f}", 3, G_FAMILY, rails, kind, rule=rule) for f, rails, kind, rule in _FAMILY_ROWS)

# Every active (non-retired, non-helper) registry strategy as of this wave: strategy_id|desk|rail. Pinned to the Lane A registry
# (apex.universal_strategy_infra_adapter.build_universal_strategy_registry) by the tests.
_RAIL_SHORT: Mapping[str, str] = MappingProxyType({
    "HL": RAIL_HL, "MEV": RAIL_MEV, "CEX": RAIL_CEX, "MT5": RAIL_MT5, "DERIBIT": RAIL_DERIBIT, "PRED": RAIL_PRED, "DEFI": RAIL_DEFI})
_ACTIVE_ROWS: Tuple[str, ...] = (
    "alpha.asia_breakout|SESSION|MT5", "alpha.basis_term_structure_alpha|CARRY|CEX", "alpha.fast_hull|TREND|MT5",
    "alpha.frama_regime|TREND|HL", "alpha.intraday_breadth_engine|TREND|HL",
    "alpha.liquidation_cascade_rebound|LIQUIDATION_ORACLE|HL", "alpha.lst_peg_yield_arb|FLOW_DISTRESS|DEFI", "alpha.smc|TREND|HL",
    "alpha.trend_vt|TREND|HL", "carry_exec.engine|CARRY|CEX", "carry_exec.venue_adapters|CARRY|HL",
    "carry_exec.ws_book_cache|CARRY|CEX", "ground_truth.g1_g3_public_recorders|GROUND_TRUTH|HL",
    "ground_truth.thermal_and_onchain|GROUND_TRUTH|HL", "liq_desk.cascade_and_radar|LIQUIDATION_ORACLE|HL",
    "liq_desk.o1_liquidator_shadow|LIQUIDATION_ORACLE|MEV", "liq_desk.o2_o4_cascade_and_radar|LIQUIDATION_ORACLE|HL",
    "liq_desk.o3_oracle_lag_analyzer|LIQUIDATION_ORACLE|MEV", "meme_desk.copy_grad_rot|MEME|MEV", "meme_desk.deployer_graph|MEME|MEV",
    "meme_desk.m7_m10_expansion_engine|MEME|MEV", "meme_desk.meme_desk_suite|MEME|MEV", "meme_desk.sniper_engine|MEME|MEV",
    "micro.hawkes_contagion_engine|FADE_SHOCKS|HL", "micro.maker_rebate_queue_engine|FLOW_DISTRESS|CEX", "micro.mm|FLOW_DISTRESS|HL",
    "micro.orderbook_microprice_alpha|FLOW_DISTRESS|HL", "options.vol_surface_tail_hedge|RATE|DERIBIT",
    "rates.usd_rate_map|RATE|DERIBIT", "sessions.session_desk|SESSION|HL", "strategies.basis_term_structure|CARRY|CEX",
    "strategies.builder_markets_super_engine|FADE_SHOCKS|HL", "strategies.clmm_active_lp_engine|FLOW_DISTRESS|DEFI",
    "strategies.cross_chain_bridge_arb|LIQUIDATION_ORACLE|MEV", "strategies.cross_venue_arb|CARRY|CEX",
    "strategies.crypto_factor_model|TREND|HL", "strategies.defi_liquidation_keeper|LIQUIDATION_ORACLE|MEV",
    "strategies.event_structural_alpha|FLOW_DISTRESS|HL", "strategies.execution_revival_challenger|SESSION|HL",
    "strategies.flashloan_arb|LIQUIDATION_ORACLE|MEV", "strategies.flashloan_master_engine|LIQUIDATION_ORACLE|MEV",
    "strategies.founder_chassis_gold_stable_arb_engine|TREND|MT5", "strategies.funding_mechanics|CARRY|CEX",
    "strategies.gamma_scalp_funding_arb|RATE|DERIBIT", "strategies.hip3_weekend_gap_arb|FADE_SHOCKS|HL",
    "strategies.hlp_liquidation_oi_flow_alpha|LIQUIDATION_ORACLE|HL", "strategies.hyperevm_arb|LIQUIDATION_ORACLE|MEV",
    "strategies.implied_funding_swap_arb|RATE|DEFI", "strategies.index_rebalance_xyz|FLOW_DISTRESS|HL",
    "strategies.intent_rfq_solver|FLOW_DISTRESS|DEFI", "strategies.kalman_ecosystem_pairs_alpha|FADE_SHOCKS|HL",
    "strategies.l2_depth_maker_mm_super_engine|FLOW_DISTRESS|HL", "strategies.lead_lag_micro_alpha|FLOW_DISTRESS|CEX",
    "strategies.liquidation_cascade|LIQUIDATION_ORACLE|HL", "strategies.macro_cross_asset_alpha|SESSION|HL",
    "strategies.meme_listing_unlock_alpha|MEME|CEX", "strategies.microstructure_alpha|FLOW_DISTRESS|HL",
    "strategies.mt5_macro_fx_commodities_engine|TREND|MT5", "strategies.onchain_defi_vrp_events_engine|RATE|DERIBIT",
    "strategies.options_vol_surface|RATE|DERIBIT", "strategies.oracle_index_mark_arb|LIQUIDATION_ORACLE|HL",
    "strategies.peg_and_yield_arb|FLOW_DISTRESS|DEFI", "strategies.prediction_market_arb|PREDICTION_MARKETS|PRED",
    "strategies.prediction_outcome_super_engine|PREDICTION_MARKETS|PRED", "strategies.rough_vol_variance_arb|RATE|DERIBIT",
    "strategies.shock_seasonality_whale_twap_engine|FADE_SHOCKS|HL", "strategies.solana_atomic_arb|LIQUIDATION_ORACLE|MEV",
    "strategies.spot_basis_notices_delist_alpha|FLOW_DISTRESS|CEX", "strategies.stat_arb_pca|FADE_SHOCKS|HL",
    "strategies.synthetic_parity_arb|RATE|DERIBIT", "strategies.twap_metaorder|FLOW_DISTRESS|HL",
    "strategies.vol_dispersion_rv|RATE|DERIBIT", "strategies.vol_tail_overlay|CARRY|DERIBIT",
    "strategies.w49_14c_closure_suite|TREND|HL", "strategies.whale_vault_flow_alpha|FLOW_DISTRESS|HL",
)
# live-marked family a registry module's live tape is scored under (apex/strategy_performance_ledger.py LIVE_EDGE_FAMILY_TO_REGISTRY)
ACTIVE_STRATEGY_FAMILY: Mapping[str, str] = MappingProxyType({
    "alpha.liquidation_cascade_rebound": "LIQUIDATION_REBOUND",
    "strategies.oracle_index_mark_arb": "HL_ORACLE_MARK_MEANREV",
    "strategies.solana_atomic_arb": "SOLANA_DEX_ATOMIC_ARB",
    "strategies.flashloan_arb": "HYPEREVM_ATOMIC_FLASH_ARB",
    "strategies.kalman_ecosystem_pairs_alpha": "KALMAN_ECOSYSTEM_PAIRS",
    "alpha.intraday_breadth_engine": "INTRADAY_BREADTH_THRUST",
    "strategies.vol_tail_overlay": "VOL_TAIL_OVERLAY",
    "strategies.prediction_market_arb": "POLYMARKET_EVENT_ALPHA",
    "strategies.cross_venue_arb": "CROSS_VENUE_FUNDING_ARB",
    "strategies.hlp_liquidation_oi_flow_alpha": "OI_CROWDING_SQUEEZE",
    "strategies.vol_dispersion_rv": "VOL_DISPERSION_RV",
})
_KIND_BY_RAIL: Mapping[str, str] = MappingProxyType({
    RAIL_HL: K_DIRECTIONAL, RAIL_CEX: K_DIRECTIONAL, RAIL_MT5: K_DIRECTIONAL, RAIL_MEV: K_MEV, RAIL_DERIBIT: K_OPTIONS,
    RAIL_PRED: K_PRED, RAIL_DEFI: K_DEFI})


def _active_entry(row: str) -> CatalogEntry:
    sid, desk, rail = row.split("|")
    rail_id = _RAIL_SHORT[rail]
    kind = K_MEME if desk == "MEME" and rail_id == RAIL_MEV else _KIND_BY_RAIL[rail_id]
    return _e(sid, f"Active registry strategy {sid}", 3, G_ACTIVE, (rail_id,), kind,
              family=ACTIVE_STRATEGY_FAMILY.get(sid, sid), desk=desk)


ACTIVE_STRATEGY_ENTRIES: Tuple[CatalogEntry, ...] = tuple(_active_entry(r) for r in _ACTIVE_ROWS)

ALL_ENTRIES: Tuple[CatalogEntry, ...] = (W35C_TOP_PROFIT + MASTER_ENGINES + FLASHLOAN_VECTOR_ENTRIES + STANDALONE_BOT_ENTRIES
                                         + LIVE_FAMILY_ENTRIES + ACTIVE_STRATEGY_ENTRIES)
CATALOG: Mapping[str, CatalogEntry] = MappingProxyType({e.key: e for e in ALL_ENTRIES})
if len(CATALOG) != len(ALL_ENTRIES):
    raise RuntimeError("duplicate catalog key")
if any(is_retired_loser(e.key) or is_retired_loser(e.family) for e in ALL_ENTRIES):
    raise RuntimeError("a retired loser is in the live catalog")
EXPECTED_COVERAGE: Mapping[str, int] = MappingProxyType({
    "top_profit_cherry_picked": 7, "master_engines": 12, "flashloan_vectors": 6, "standalone_bots": 11, "venue_rails": 7,
    "live_families": 22, "desks": 10})

# ----------------------------------------------------------------------------------------------------------------------- numbers
_EXACT = Context(prec=80, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, DivisionByZero, Overflow])
_RATIO = Context(prec=50, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, DivisionByZero, Overflow])
CENT = Decimal("0.01")
_BP_Q = Decimal("0.0001")
_QTY_Q = Decimal("0.00000001")
_PX_Q = Decimal("0.0000000001")
_BP = Decimal(10000)
_SIG_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
_STRATEGY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}")
_TAG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}")
_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}")
_VENUE_RE = re.compile(r"[a-z][a-z0-9_]{0,23}")
_SYMBOL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,35}")
_PRED_SYMBOL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,30}:(YES|NO)")
_TESTNET_RE = re.compile(r"(?i)testnet|demo|sandbox|paper|devnet|sepolia|goerli|holesky|fuji|mumbai|amoy")
_TESTNET_FLAG_KEYS: Tuple[str, ...] = ("testnet", "is_testnet", "demo", "is_demo", "paper", "is_paper", "sandbox")
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_DERIBIT_RE = re.compile(r"(BTC|ETH)-([1-9]|[12][0-9]|3[01])(" + "|".join(_MONTHS) + r")([0-9]{2})-([1-9][0-9]{0,6})-(C|P)")
ACTIONS: Tuple[str, ...] = ("OPEN", "REDUCE", "FLATTEN", "HALT")


class DispatchRefusal(ValueError):
    """A signal (or argument) refused fail closed, with a machine-readable code."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def _clean(value: Any, limit: int = 120) -> str:
    txt = value if isinstance(value, str) else type(value).__name__
    return "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in txt)[:limit]


def _dec(value: Any, name: str, *, lo: Optional[Decimal] = None, hi: Optional[Decimal] = None, positive: bool = False) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (int, str, Decimal)):
        raise DispatchRefusal("INVALID_NUMBER", f"{name}: {type(value).__name__} refused (Decimal, int or decimal string only)")
    if isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 64:
            raise DispatchRefusal("INVALID_NUMBER", f"{name}: empty or too long")
        try:
            d = Decimal(text)
        except InvalidOperation:
            raise DispatchRefusal("INVALID_NUMBER", f"{name}: not a decimal") from None
    elif isinstance(value, int):
        if abs(value) > _MAX_INT:
            raise DispatchRefusal("INVALID_NUMBER", f"{name}: out of range")
        d = Decimal(value)
    else:
        d = value
    if not d.is_finite():
        raise DispatchRefusal("INVALID_NUMBER", f"{name}: NaN/Infinity refused")
    if d.is_zero():
        d = Decimal(0)
    elif d.adjusted() > 18 or int(d.as_tuple().exponent) < -18:
        raise DispatchRefusal("INVALID_NUMBER", f"{name}: out of range")
    if positive and d <= 0:
        raise DispatchRefusal("NON_POSITIVE_VALUE", f"{name} must be > 0")
    if lo is not None and d < lo:
        raise DispatchRefusal("VALUE_OUT_OF_RANGE", f"{name} below {lo}")
    if hi is not None and d > hi:
        raise DispatchRefusal("VALUE_OUT_OF_RANGE", f"{name} above {hi}")
    return d


def _ms(value: Any, name: str) -> int:
    if type(value) is not int or value <= 0 or value > _MAX_EPOCH_MS:
        raise DispatchRefusal("INVALID_TIMESTAMP", f"{name} must be epoch milliseconds (int)")
    return value


def _label(value: Any, name: str, regex: "re.Pattern[str]" = _LABEL_RE) -> str:
    if not isinstance(value, str) or not regex.fullmatch(value):
        raise DispatchRefusal("MALFORMED_SIGNAL", f"{name} invalid")
    return value


def _s(d: Decimal) -> str:
    return format(d, "f")


def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def _sha(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _mainnet_only(m: Mapping[str, Any], where: str, *, required: bool) -> None:
    if "network" in m or required:
        if m.get("network") != NETWORK_MAINNET:
            raise DispatchRefusal("TESTNET_TARGET_REFUSED", f"{where}: network must be {NETWORK_MAINNET} (testnet/demo never)")
    for key in _TESTNET_FLAG_KEYS:
        if key in m and m[key] is not False:
            raise DispatchRefusal("TESTNET_TARGET_REFUSED", f"{where}: {key} flag set")


def _dsum(values: Any) -> Decimal:
    total = Decimal(0)
    for v in values:
        total = _EXACT.add(total, v)
    return total


def _ratio(num: Decimal, den: Decimal) -> Decimal:
    return _RATIO.divide(num, den)


def _bps(num: Decimal, den: Decimal) -> Decimal:
    return _RATIO.multiply(_ratio(num, den), _BP).quantize(_BP_Q, rounding=ROUND_HALF_EVEN)


# ----------------------------------------------------------------------------------------------------------------------- legs
@dataclass(frozen=True)
class _Leg:
    tag: str
    rail_id: str
    venue: str
    symbol: str
    side: str
    notional: Decimal
    market_type: str
    stop_price: Optional[Decimal]
    limit_price: Optional[Decimal]
    post_only: bool
    exp_slip: Decimal
    max_slip: Decimal
    qty: Optional[Decimal]                 # shares (prediction) or contracts (options); scaled with the notional
    raw: Mapping[str, Any]

    @property
    def full_symbol(self) -> str:
        return f"{self.venue}:{self.symbol}"


def _opt_dec(raw: Mapping[str, Any], key: str, **kw: Any) -> Optional[Decimal]:
    v = raw.get(key)
    return None if v is None else _dec(v, key, **kw)


def _parse_leg(raw: Any, index: int, default_rail: Optional[str]) -> _Leg:
    if not isinstance(raw, Mapping):
        raise DispatchRefusal("MALFORMED_SIGNAL", f"leg {index} is not a mapping")
    _mainnet_only(raw, f"leg {index}", required=False)
    tag = _label(raw.get("leg", f"L{index}"), "leg", _TAG_RE)
    rail = raw.get("rail_id", default_rail)
    if rail not in VENUE_RAILS:
        raise DispatchRefusal("UNKNOWN_RAIL", f"leg {tag}: rail_id {_clean(rail)}")
    venue = raw.get("venue")
    if isinstance(venue, str) and _TESTNET_RE.search(venue):
        raise DispatchRefusal("TESTNET_TARGET_REFUSED", f"leg {tag}: venue {_clean(venue)}")
    venue = _label(venue, "venue", _VENUE_RE)
    if venue not in RAIL_VENUES[rail]:
        raise DispatchRefusal("VENUE_NOT_ON_RAIL", f"leg {tag}: {venue} is not a {rail} venue")
    symbol = _label(raw.get("symbol"), "symbol", _SYMBOL_RE)
    side = raw.get("side")
    if side not in ("BUY", "SELL"):
        raise DispatchRefusal("MALFORMED_SIGNAL", f"leg {tag}: side must be BUY or SELL")
    market_type = raw.get("market_type", "PERP")
    if market_type not in MARKET_TYPES:
        raise DispatchRefusal("MALFORMED_SIGNAL", f"leg {tag}: market_type {_clean(market_type)}")
    post_only = raw.get("post_only", False)
    if type(post_only) is not bool:
        raise DispatchRefusal("MALFORMED_SIGNAL", f"leg {tag}: post_only must be a bool")
    limit = _opt_dec(raw, "limit_price", positive=True)
    qty: Optional[Decimal] = None
    if rail == RAIL_PRED and raw.get("shares") is not None:
        if not _PRED_SYMBOL_RE.fullmatch(symbol):
            raise DispatchRefusal("MALFORMED_SIGNAL", f"leg {tag}: prediction symbol must be <market>:YES|NO")
        if limit is None or not PRED_MIN_PRICE <= limit <= PRED_MAX_PRICE:
            raise DispatchRefusal("PRED_PRICE_OUT_OF_RANGE", f"leg {tag}: limit_price must be in [0.01, 0.99]")
        qty = _dec(raw.get("shares"), "shares", positive=True)
        notional = _EXACT.multiply(limit, qty)
        if raw.get("notional_usd") is not None and _dec(raw.get("notional_usd"), "notional_usd") != notional:
            raise DispatchRefusal("PRED_NOTIONAL_MISMATCH", f"leg {tag}: notional_usd != limit_price x shares")
    else:
        notional = _dec(raw.get("notional_usd"), "notional_usd", positive=True, hi=MAX_LEG_NOTIONAL_USD)
        if raw.get("contracts") is not None:
            qty = _dec(raw.get("contracts"), "contracts", positive=True)
    if -int(notional.as_tuple().exponent) > _USD_MAX_DP:
        raise DispatchRefusal("INVALID_NUMBER", f"leg {tag}: notional_usd has more than {_USD_MAX_DP} decimal places")
    return _Leg(tag=tag, rail_id=rail, venue=venue, symbol=symbol, side=side, notional=notional, market_type=market_type,
                stop_price=_opt_dec(raw, "stop_price", positive=True), limit_price=limit, post_only=post_only,
                exp_slip=_dec(raw.get("expected_slippage_bps", 0), "expected_slippage_bps", lo=Decimal(0), hi=_BP),
                max_slip=_dec(raw.get("max_slippage_bps", DEFAULT_MAX_SLIPPAGE_BPS), "max_slippage_bps", lo=Decimal(0), hi=_BP),
                qty=qty, raw=raw)


def _parse_legs(sig: Mapping[str, Any], default_rail: Optional[str]) -> List[_Leg]:
    raw = sig.get("legs")
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)) or not 1 <= len(raw) <= MAX_LEGS:
        raise DispatchRefusal("MALFORMED_SIGNAL", f"legs must be a list of 1..{MAX_LEGS} mappings")
    legs = [_parse_leg(r, i + 1, default_rail) for i, r in enumerate(raw)]
    if len({lg.tag for lg in legs}) != len(legs):
        raise DispatchRefusal("MALFORMED_SIGNAL", "duplicate leg tag")
    return legs


def _option(leg: _Leg) -> Dict[str, Any]:
    m = _DERIBIT_RE.fullmatch(leg.symbol)
    if m is None:
        raise DispatchRefusal("MALFORMED_SIGNAL", f"leg {leg.tag}: Deribit instrument must look like BTC-25DEC26-100000-P")
    if leg.qty is None:
        raise DispatchRefusal("MALFORMED_SIGNAL", f"leg {leg.tag}: contracts required")
    return {"currency": m.group(1), "expiry": f"{m.group(2)}{m.group(3)}{m.group(4)}", "strike": Decimal(m.group(5)),
            "type": m.group(6)}


# ----------------------------------------------------------------------------------------------------------------------- outputs
@dataclass(frozen=True)
class ExecutableIntent:
    intent: StrategyIntent
    priority: int
    expected_net_edge_bps: Decimal
    signal_id: str
    group_id: str
    leg_index: int
    metadata: Mapping[str, Any]

    def to_json(self) -> Dict[str, Any]:
        it = self.intent
        return {"intent_id": it.intent_id, "client_id": it.client_id, "rail_id": it.rail_id, "strategy_id": it.strategy_id,
                "symbol": it.symbol, "side": it.side, "notional_usd": _s(it.notional_usd), "reduce_only": it.reduce_only,
                "proof_gate_passed": it.proof_gate_passed, "expected_slippage_bps": _s(it.expected_slippage_bps),
                "max_slippage_bps": _s(it.max_slippage_bps), "profit_priority": self.priority,
                "expected_net_edge_bps": _s(self.expected_net_edge_bps), "signal_id": self.signal_id, "group_id": self.group_id,
                "leg_index": self.leg_index, "metadata": dict(self.metadata)}


@dataclass(frozen=True)
class DispatchBatch:
    mode: str
    now_ms: int
    micro_canary_cap_usd: Optional[Decimal]
    executables: Tuple[ExecutableIntent, ...]
    rejections: Tuple[Mapping[str, str], ...]
    halt_requests: Tuple[Mapping[str, str], ...]

    @property
    def intents(self) -> List[StrategyIntent]:
        """The StrategyIntent rows, in priority order, for UniversalFleetLauncher.run_cycle()."""
        return [e.intent for e in self.executables]

    def to_json(self) -> Dict[str, Any]:
        by_p: Dict[str, int] = {PRIORITY_NAMES[p]: 0 for p in sorted(PRIORITY_NAMES)}
        for e in self.executables:
            by_p[PRIORITY_NAMES[e.priority]] += 1
        doc = {"schema": SCHEMA, "module": MODULE_ID, "mode": self.mode, "now_ms": self.now_ms,
               "micro_canary_cap_usd": None if self.micro_canary_cap_usd is None else _s(self.micro_canary_cap_usd),
               "live_order_capable": LIVE_ORDER_CAPABLE, "strict_mainnet_only": STRICT_MAINNET_ONLY,
               "testnet_allowed": TESTNET_ALLOWED, "intents": [e.to_json() for e in self.executables],
               "rejections": [dict(r) for r in self.rejections], "halt_requests": [dict(h) for h in self.halt_requests],
               "counts": {"intents": len(self.executables), "rejected_signals": len(self.rejections),
                          "halt_requests": len(self.halt_requests), "by_priority": by_p}}
        doc["batch_sha256"] = hashlib.sha256(_canon(doc)).hexdigest()
        return doc


# ----------------------------------------------------------------------------------------------------------------------- dispatcher
class TopProfitLiveDispatcher:
    """Turns owner signals into ranked, mainnet-only StrategyIntents. Pure apart from the sticky bleeder book."""

    def __init__(self, *, mode: str = MODE_LIVE_MAINNET_CANARY, max_quote_age_ms: int = MAX_QUOTE_AGE_MS,
                 network: str = NETWORK_MAINNET) -> None:
        if network != NETWORK_MAINNET:
            raise ValueError("TESTNET_NOT_ALLOWED: this dispatcher is strict mainnet only (paper books never come through it)")
        if mode not in DISPATCH_MODES:
            raise ValueError(f"mode must be one of {DISPATCH_MODES}")
        if type(max_quote_age_ms) is not int or not 0 < max_quote_age_ms <= 60_000:
            raise ValueError("max_quote_age_ms must be an int in (0, 60000]")
        self.mode = mode
        self.max_quote_age_ms = max_quote_age_ms
        self._bleeders: Dict[str, str] = {k.lower(): _s(v) for k, v in STICKY_BLEEDER_SEED.items()}

    # ---- bleeder book
    @property
    def auto_blocked_bleeders(self) -> Dict[str, str]:
        return dict(sorted(self._bleeders.items()))

    def _absorb_bleeders(self, telemetry: Any) -> None:
        if telemetry is None:
            return
        if not isinstance(telemetry, Mapping):
            raise DispatchRefusal("BLEEDER_TELEMETRY_INVALID", "family_net_pnl_usd must be a mapping")
        for fam, pnl in telemetry.items():
            if not isinstance(fam, str) or not _STRATEGY_RE.fullmatch(fam):
                raise DispatchRefusal("BLEEDER_TELEMETRY_INVALID", "family key invalid")
            try:
                value = _dec(pnl, f"family_net_pnl_usd[{fam}]")
            except DispatchRefusal:
                self._bleeders[fam.lower()] = "TELEMETRY_INVALID"        # fail closed: unreadable PnL blocks the family
                continue
            if value <= BLEEDER_BLOCK_USD:
                self._bleeders[fam.lower()] = _s(value)                    # sticky: a later recovery never unblocks in-process

    def _block_losers(self, names: Set[str]) -> None:
        for n in sorted(names):
            if is_retired_loser(n):
                raise DispatchRefusal("RETIRED_LOSER_PERMANENTLY_BLOCKED", n)
        for n in sorted(names):
            if n.lower() in self._bleeders:
                raise DispatchRefusal("BLEEDER_AUTO_BLOCKED", f"{n} net PnL {self._bleeders[n.lower()]} USD <= {BLEEDER_BLOCK_USD}")

    # ---- caps and clock
    def _canary_cap(self, cap: Any) -> Optional[Decimal]:
        if cap is None:
            return DEFAULT_MICRO_CANARY_USD if self.mode == MODE_LIVE_MAINNET_CANARY else None
        value = _dec(cap, "micro_canary_cap_usd", positive=True)
        if value > MAX_MICRO_CANARY_USD:
            raise DispatchRefusal("CANARY_CAP_TOO_HIGH", f"micro_canary_cap_usd must be <= {MAX_MICRO_CANARY_USD}")
        if -int(value.as_tuple().exponent) > 2:
            raise DispatchRefusal("INVALID_NUMBER", "micro_canary_cap_usd: whole cents only")
        return value

    # ---- main entry
    def build_executable_batch(self, signals: Sequence[Mapping[str, Any]], market_state: Mapping[str, Any], *,
                               micro_canary_cap_usd: Any = None, now_ms: Optional[int] = None) -> DispatchBatch:
        if isinstance(signals, (str, bytes)) or isinstance(signals, Mapping) or not isinstance(signals, (list, tuple)):
            raise TypeError("signals must be a list of signal mappings")
        now = time.time_ns() // 1_000_000 if now_ms is None else _ms(now_ms, "now_ms")
        cap = self._canary_cap(micro_canary_cap_usd)
        all_err: Optional[DispatchRefusal] = None
        open_err: Optional[DispatchRefusal] = None
        quotes: Mapping[str, Any] = {}
        if not isinstance(market_state, Mapping):
            all_err = DispatchRefusal("MALFORMED_MARKET_STATE", "market_state must be a mapping")
        else:
            try:
                _mainnet_only(market_state, "market_state", required=True)
            except DispatchRefusal as exc:
                all_err = exc
            q = market_state.get("quotes", {})
            if isinstance(q, Mapping):
                quotes = q
            else:
                open_err = DispatchRefusal("MALFORMED_MARKET_STATE", "quotes must be a mapping")
            if all_err is None:                                    # never learn bleeders from a non-mainnet state
                try:
                    self._absorb_bleeders(market_state.get("family_net_pnl_usd"))
                except DispatchRefusal as exc:
                    open_err = exc
        out: List[ExecutableIntent] = []
        rejections: List[Dict[str, str]] = []
        halts: List[Dict[str, str]] = []
        seen_signals: Set[str] = set()
        seen_intents: Set[str] = set()
        for idx, sig in enumerate(signals):
            sid = sig.get("signal_id") if isinstance(sig, Mapping) else None
            sid_txt = sid if isinstance(sid, str) and _SIG_ID_RE.fullmatch(sid) else f"#{idx}"
            strat = sig.get("strategy_id") if isinstance(sig, Mapping) else None
            strat_txt = _clean(strat, 96) if isinstance(strat, str) else ""
            if isinstance(sig, Mapping) and sig.get("action") == "HALT":           # never gated, not even by format
                halts.append({"signal_id": sid_txt, "strategy_id": strat_txt or "unspecified", "action": "HALT",
                              "reason": _clean(sig.get("reason", "owner HALT")) or "unspecified"})
                continue
            try:
                if all_err is not None:
                    raise all_err
                if not isinstance(sig, Mapping):
                    raise DispatchRefusal("MALFORMED_SIGNAL", "signal is not a mapping")
                signal_id = _label(sig.get("signal_id"), "signal_id", _SIG_ID_RE)
                if signal_id in seen_signals:
                    raise DispatchRefusal("DUPLICATE_SIGNAL_ID", signal_id)
                seen_signals.add(signal_id)
                rows = self._evaluate(sig, signal_id, quotes, now, cap, open_err)
                if any(r.intent.intent_id in seen_intents for r in rows):
                    raise DispatchRefusal("DUPLICATE_INTENT_ID", signal_id)
                seen_intents.update(r.intent.intent_id for r in rows)
                out.extend(rows)
            except DispatchRefusal as exc:
                rejections.append({"signal_id": sid_txt, "strategy_id": strat_txt, "code": exc.code, "detail": _clean(exc.detail, 200)})
            except Exception as exc:                                               # fail closed on anything unexpected
                rejections.append({"signal_id": sid_txt, "strategy_id": strat_txt, "code": "MALFORMED_SIGNAL",
                                   "detail": type(exc).__name__})
        out.sort(key=lambda e: (0 if e.intent.reduce_only else 1, e.priority, -e.expected_net_edge_bps, e.signal_id, e.leg_index))
        return DispatchBatch(mode=self.mode, now_ms=now, micro_canary_cap_usd=cap, executables=tuple(out),
                             rejections=tuple(MappingProxyType(r) for r in rejections),
                             halt_requests=tuple(MappingProxyType(h) for h in halts))

    def dispatch_batch(self, launcher: UniversalFleetLauncher, batch: DispatchBatch) -> Dict[str, Any]:
        """HALT requests first (launcher.emergency_global_halt, never gated), then one launcher cycle over the batch's intents. The
        launcher still applies every arming, cap, proof, netting, journal and halt gate of its own."""
        if not isinstance(launcher, UniversalFleetLauncher):
            raise TypeError("launcher must be a UniversalFleetLauncher")
        if not isinstance(batch, DispatchBatch):
            raise TypeError("batch must be a DispatchBatch")
        halt_reports = [launcher.emergency_global_halt(f"TOP_PROFIT_HALT:{h['strategy_id']}:{h['reason']}")
                        for h in batch.halt_requests]
        cycle = launcher.run_cycle(batch.intents) if batch.executables else None
        return {"halt_reports": halt_reports, "cycle": cycle}

    def coverage_inventory(self) -> Dict[str, Any]:
        return coverage_inventory(self.auto_blocked_bleeders)

    # ---- one signal
    def _evaluate(self, sig: Mapping[str, Any], signal_id: str, quotes: Mapping[str, Any], now: int, cap: Optional[Decimal],
                  open_err: Optional[DispatchRefusal]) -> List[ExecutableIntent]:
        action = sig.get("action")
        if action not in ACTIONS:
            raise DispatchRefusal("MALFORMED_SIGNAL", f"action must be one of {ACTIONS}")
        _mainnet_only(sig, "signal", required=True)
        strategy_id = _label(sig.get("strategy_id"), "strategy_id", _STRATEGY_RE)
        cycle_raw = sig.get("cycle")
        if type(cycle_raw) is int and cycle_raw >= 0:
            cycle = str(cycle_raw)
        else:
            cycle = _label(cycle_raw, "cycle", _SIG_ID_RE)
        entry = CATALOG.get(strategy_id)
        if action in ("REDUCE", "FLATTEN"):
            return self._reduction(sig, signal_id, strategy_id, cycle, entry, action)
        if open_err is not None:
            raise open_err
        names = {strategy_id}
        if entry is not None:
            names.add(entry.family)
        fam = sig.get("family")
        if fam is not None:
            names.add(_label(fam, "family", _STRATEGY_RE))
        gem = sig.get("gem")
        if isinstance(gem, str) and gem in SHIZU_GEMS:
            names.add(SHIZU_GEMS[gem])
        self._block_losers(names)
        if entry is None:
            raise DispatchRefusal("UNKNOWN_STRATEGY", f"{strategy_id} is not on the live catalog")
        proof = sig.get("proof_gate_passed")
        if type(proof) is not bool:
            raise DispatchRefusal("MALFORMED_SIGNAL", "proof_gate_passed must be the bool True or False")
        tags = sig.get("tactic_tags", ())
        if isinstance(tags, (str, bytes)) or not isinstance(tags, (list, tuple)) or not all(isinstance(t, str) for t in tags):
            raise DispatchRefusal("MALFORMED_SIGNAL", "tactic_tags must be a list of strings")
        bad = sorted({t.lower() for t in tags} & FORBIDDEN_TACTIC_TAGS)
        if bad:
            raise DispatchRefusal("FORBIDDEN_TACTIC_REFUSED", ",".join(bad))
        legs = _parse_legs(sig, entry.rails[0])
        for lg in legs:
            if lg.rail_id not in entry.rails:
                raise DispatchRefusal("RAIL_NOT_ALLOWED_FOR_STRATEGY", f"{lg.tag}: {lg.rail_id} not in {entry.rails}")
            if lg.rail_id == RAIL_HL and ":" in lg.symbol and lg.symbol.split(":", 1)[0] not in HIP3_DEXES:
                raise DispatchRefusal("HIP3_DEX_NOT_ALLOWED", f"{lg.tag}: {lg.symbol}")
        qmap = {lg.tag: self._quote(quotes, lg, now) for lg in legs}
        res = _KIND_CHECKS[entry.kind](self, sig, entry, legs, qmap)
        stops = res.get("stops", {})
        for lg in res["legs"]:
            stop = stops.get(lg.tag, lg.stop_price)
            if lg.rail_id in STOP_REQUIRED_RAILS or res.get("stop_all"):
                _check_stop(lg, stop, qmap[lg.tag])
        edge = res.get("edge")
        if edge is None:
            edge = _dec(sig.get("expected_net_edge_bps"), "expected_net_edge_bps", lo=-MAX_EDGE_BPS, hi=MAX_EDGE_BPS)
        if edge <= 0 and not res.get("edge_waived"):
            raise DispatchRefusal("NON_POSITIVE_EXPECTED_EDGE", f"expected net edge {edge} bp")
        caps = [c for c in (cap, _opt_dec(sig, "max_notional_usd", positive=True)) if c is not None]
        if not caps:
            raise DispatchRefusal("NOTIONAL_CAP_REQUIRED", "no micro canary cap and no max_notional_usd on the signal")
        sized = _apply_cap(res["legs"], min(caps))
        group_id = "tg-" + _sha(MODULE_ID, strategy_id, signal_id, cycle)[:24]
        rows: List[ExecutableIntent] = []
        for i, (lg, notional, qty) in enumerate(sized, start=1):
            q = qmap[lg.tag]
            meta: Dict[str, Any] = {
                "action": "OPEN", "kind": entry.kind, "catalog_group": entry.group, "ref": entry.ref, "family": entry.family,
                "priority_name": PRIORITY_NAMES[entry.priority], "cycle": cycle, "leg_tag": lg.tag, "legs_in_group": len(sized),
                "venue": lg.venue, "market_type": lg.market_type, "requested_notional_usd": _s(lg.notional),
                "notional_cap_usd": _s(min(caps)), "canary_clipped": notional != lg.notional,
                "qty": None if qty is None else _s(qty),
                "stop_price": None if stops.get(lg.tag, lg.stop_price) is None else _s(stops.get(lg.tag, lg.stop_price)),
                "limit_price": None if lg.limit_price is None else _s(lg.limit_price), "post_only": lg.post_only,
                "quote": {"key": q["key"], "bid": _s(q["bid"]), "ask": _s(q["ask"]), "mid": _s(q["mid"]), "recv_ms": q["recv_ms"],
                          "age_ms": q["age_ms"], "max_age_ms": self.max_quote_age_ms, "fresh": True},
                "rail_live_locked": LIVE_LOCKED_RAILS.get(lg.rail_id), "network": NETWORK_MAINNET,
                "group": res.get("group", {}), **res.get("leg_meta", {}).get(lg.tag, {}),
            }
            rows.append(self._row(entry.priority, False, strategy_id, signal_id, cycle, group_id, i, lg, notional, proof, edge, meta))
        return rows

    def _reduction(self, sig: Mapping[str, Any], signal_id: str, strategy_id: str, cycle: str, entry: Optional[CatalogEntry],
                   action: str) -> List[ExecutableIntent]:
        legs = _parse_legs(sig, entry.rails[0] if entry is not None else None)
        proof = sig.get("proof_gate_passed")
        proof = proof if type(proof) is bool else False
        priority = entry.priority if entry is not None else P3_UNIVERSAL
        group_id = "tg-" + _sha(MODULE_ID, strategy_id, signal_id, cycle)[:24]
        names = {strategy_id} | ({entry.family} if entry is not None else set())
        rows: List[ExecutableIntent] = []
        for i, lg in enumerate(legs, start=1):
            if lg.rail_id == RAIL_PRED and lg.side != "SELL":
                raise DispatchRefusal("REDUCE_MUST_BE_SELL", f"{lg.tag}: prediction openings are BUY-only, so reductions SELL")
            meta = {"action": action, "risk_reduction": True, "cycle": cycle, "leg_tag": lg.tag, "legs_in_group": len(legs),
                    "venue": lg.venue, "market_type": lg.market_type, "requested_notional_usd": _s(lg.notional),
                    "canary_clipped": False, "qty": None if lg.qty is None else _s(lg.qty),
                    "retired_loser_unwind": any(is_retired_loser(n) for n in names),
                    "bleeder_unwind": any(n.lower() in self._bleeders for n in names),
                    "rail_live_locked": LIVE_LOCKED_RAILS.get(lg.rail_id), "network": NETWORK_MAINNET}
            rows.append(self._row(priority, True, strategy_id, signal_id, cycle, group_id, i, lg, lg.notional, proof, Decimal(0), meta))
        return rows

    @staticmethod
    def _row(priority: int, reduce: bool, strategy_id: str, signal_id: str, cycle: str, group_id: str, index: int, lg: _Leg,
             notional: Decimal, proof: bool, edge: Decimal, meta: Dict[str, Any]) -> ExecutableIntent:
        ro = "r" if reduce else "o"
        iid = f"tp{priority}{ro}-" + _sha(MODULE_ID, strategy_id, signal_id, cycle, lg.tag, lg.rail_id, lg.full_symbol, lg.side, ro)[:40]
        try:
            intent = StrategyIntent(intent_id=iid, rail_id=lg.rail_id, strategy_id=strategy_id, symbol=lg.full_symbol, side=lg.side,
                                    notional_usd=notional, proof_gate_passed=proof, reduce_only=reduce,
                                    expected_slippage_bps=lg.exp_slip, max_slippage_bps=lg.max_slip)
        except ValueError as exc:
            raise DispatchRefusal("MALFORMED_SIGNAL", _clean(str(exc))) from None
        return ExecutableIntent(intent=intent, priority=priority, expected_net_edge_bps=edge, signal_id=signal_id, group_id=group_id,
                                leg_index=index, metadata=MappingProxyType({**meta, "group_id": group_id, "leg_index": index}))

    def _quote(self, quotes: Mapping[str, Any], lg: _Leg, now: int) -> Dict[str, Any]:
        key = lg.full_symbol
        q = quotes.get(key)
        if q is None:
            raise DispatchRefusal("MISSING_QUOTE", key)
        if not isinstance(q, Mapping):
            raise DispatchRefusal("MALFORMED_MARKET_STATE", f"quote {key}")
        _mainnet_only(q, f"quote {key}", required=False)
        bid = _dec(q.get("bid"), f"{key} bid", positive=True)
        ask = _dec(q.get("ask"), f"{key} ask", positive=True)
        recv = _ms(q.get("recv_ms"), f"{key} recv_ms")
        if bid >= ask:
            raise DispatchRefusal("CROSSED_OR_LOCKED_QUOTE", f"{key} bid {bid} >= ask {ask}")
        if recv > now + MAX_CLOCK_SKEW_MS:
            raise DispatchRefusal("FUTURE_QUOTE", f"{key} stamped {recv - now} ms ahead")
        age = now - recv
        if age > self.max_quote_age_ms:
            raise DispatchRefusal("STALE_QUOTE", f"{key} {age} ms old (max {self.max_quote_age_ms})")
        return {"key": key, "bid": bid, "ask": ask, "mid": _EXACT.divide(_EXACT.add(bid, ask), 2), "recv_ms": recv,
                "age_ms": max(age, 0)}

    # ---- kind gates: each returns {"legs": ordered legs, "edge"?, "edge_waived"?, "stops"?, "stop_all"?, "group"?, "leg_meta"?}
    def _k_mev(self, sig: Mapping[str, Any], entry: CatalogEntry, legs: List[_Leg], qmap: Mapping[str, Any]) -> Dict[str, Any]:
        chain = _label(sig.get("chain"), "chain", _VENUE_RE)
        if chain not in _CHAINS or (entry.chains and chain not in entry.chains):
            raise DispatchRefusal("CHAIN_NOT_ALLOWED", f"{entry.key} does not run on {chain}")
        channel = self._private_channel(sig, chain)
        gp, gb = sig.get("safety_gates_passed"), sig.get("safety_gates_blocked")
        if type(gp) is not int or type(gb) is not int or gp != REQUIRED_SAFETY_GATES or gb != 0:
            raise DispatchRefusal("SAFETY_GATES_INCOMPLETE", f"{REQUIRED_SAFETY_GATES}/{REQUIRED_SAFETY_GATES} passed, 0 blocked required")
        if sig.get("onchain_atomic_revert_check") is not True:
            raise DispatchRefusal("ATOMIC_REVERT_CHECK_REQUIRED", "onchain_atomic_revert_check must be True")
        if sig.get("frontruns_user_tx") is not False or sig.get("pushes_oracle_source_price") is not False:
            raise DispatchRefusal("HARD_LINE_1_REFUSED", "frontruns_user_tx and pushes_oracle_source_price must be declared False")
        vector = sig.get("vector", entry.vectors[0] if entry.vectors else None)
        if entry.vectors and vector not in entry.vectors:
            raise DispatchRefusal("VECTOR_MISMATCH", f"{entry.key} runs {entry.vectors}")
        if vector is not None and vector not in FLASHLOAN_VECTORS:
            raise DispatchRefusal("VECTOR_MISMATCH", _clean(vector))
        gross = _dec(sig.get("gross_profit_usd"), "gross_profit_usd", positive=True)
        gas = _dec(sig.get("gas_usd"), "gas_usd", lo=Decimal(0))
        fee = _dec(sig.get("flash_fee_usd"), "flash_fee_usd", lo=Decimal(0))
        tip = _dec(sig.get("builder_tip_usd"), "builder_tip_usd", lo=Decimal(0))
        min_net = _dec(sig.get("min_net_profit_usd", 0), "min_net_profit_usd", lo=Decimal(0))
        lender = sig.get("flash_lender")
        if lender is not None:
            lender = _label(lender, "flash_lender", _VENUE_RE)
            if lender in KAMINO_IDENTIFIERS and fee == 0 and sig.get("flash_fee_verified") is not True:
                raise DispatchRefusal("KAMINO_ZERO_BP_UNVERIFIED", "a Kamino flash borrow at 0 fee needs flash_fee_verified=True")
        net = _EXACT.subtract(_EXACT.subtract(_EXACT.subtract(gross, gas), fee), tip)
        if net <= min_net:
            raise DispatchRefusal("NON_POSITIVE_NET_PROFIT", f"net {net} USD <= {min_net}")
        for lg in legs:
            if lg.rail_id == RAIL_MEV and lg.venue != chain:
                raise DispatchRefusal("CHAIN_LEG_MISMATCH", f"{lg.tag}: {lg.venue} != {chain}")
        group = {"chain": chain, "channel": channel, "private_relay_only": True, "vector": vector,
                 "safety_gates": f"{REQUIRED_SAFETY_GATES}/{REQUIRED_SAFETY_GATES}", "gross_profit_usd": _s(gross),
                 "gas_usd": _s(gas), "flash_fee_usd": _s(fee), "builder_tip_usd": _s(tip), "net_profit_usd": _s(net),
                 "flash_lender": lender, "standalone_bot": entry.key if entry.group == G_BOT else None}
        return {"legs": legs, "edge": _bps(net, max(lg.notional for lg in legs)), "group": group}

    @staticmethod
    def _private_channel(sig: Mapping[str, Any], chain: str) -> str:
        channel = sig.get("channel")
        if channel == CHANNEL_PUBLIC_MEMPOOL:
            raise DispatchRefusal("PUBLIC_MEMPOOL_REFUSED", "public_mempool is never used")
        if chain not in CHAIN_CHANNELS or channel not in CHAIN_CHANNELS[chain]:
            raise DispatchRefusal("PRIVATE_CHANNEL_REQUIRED", f"{_clean(channel)} is not a private channel for {chain}")
        return channel

    def _k_defi(self, sig: Mapping[str, Any], entry: CatalogEntry, legs: List[_Leg], qmap: Mapping[str, Any]) -> Dict[str, Any]:
        engine = entry.kind == K_CLMM
        protocol = _label(sig.get("protocol"), "protocol", _VENUE_RE)
        if protocol not in ALLOWED_PROTOCOLS:
            raise DispatchRefusal("PROTOCOL_NOT_ALLOWED", protocol)
        group: Dict[str, Any] = {"protocol": protocol}
        vector = None
        if engine:
            vector = sig.get("vector")
            if vector not in CLMM_ENGINE_VECTORS:
                raise DispatchRefusal("VECTOR_MISMATCH", f"engine #5 runs {CLMM_ENGINE_VECTORS}")
            group["vector"] = vector
        clmm = protocol in CLMM_PROTOCOLS or vector in ("V5_JIT_LIQUIDITY", "CLMM_ACTIVE_LP")
        if engine or clmm:
            if sig.get("hedge_verified") is not True:
                raise DispatchRefusal("HEDGE_NOT_VERIFIED", "hedge_verified must be True")
            resid = _dec(sig.get("residual_delta_frac"), "residual_delta_frac", lo=Decimal(-1), hi=Decimal(1))
            if abs(resid) > MAX_RESIDUAL_DELTA_FRAC:
                raise DispatchRefusal("RESIDUAL_DELTA_TOO_HIGH", f"|{resid}| > {MAX_RESIDUAL_DELTA_FRAC}")
            group.update(hedge_verified=True, residual_delta_frac=_s(resid))
        if engine or sig.get("debt_free") is not True:
            hf = _dec(sig.get("post_health_factor"), "post_health_factor", positive=True)
            if hf < MIN_POST_HF:
                raise DispatchRefusal("HEALTH_FACTOR_BELOW_FLOOR", f"post HF {hf} < {MIN_POST_HF}")
            group["post_health_factor"] = _s(hf)
        else:
            group["post_health_factor"] = "NO_DEBT"
        if vector == "CLMM_ACTIVE_LP" and not any(lg.rail_id == RAIL_HL for lg in legs):
            raise DispatchRefusal("HEDGE_LEG_REQUIRED", "an active CLMM LP needs its HL hedge leg in the same group")
        if vector in ("V4_ATOMIC_REFI_LOOP", "V5_JIT_LIQUIDITY"):
            chains = {lg.venue for lg in legs if lg.rail_id == RAIL_DEFI}
            if len(chains) != 1:
                raise DispatchRefusal("MALFORMED_SIGNAL", "an atomic refi / JIT bundle runs on exactly one chain")
            group["channel"] = self._private_channel(sig, next(iter(chains)))
            group["private_relay_only"] = True
        return {"legs": legs, "group": group}

    def _k_pair(self, sig: Mapping[str, Any], entry: CatalogEntry, legs: List[_Leg], qmap: Mapping[str, Any]) -> Dict[str, Any]:
        if len(legs) != 2:
            raise DispatchRefusal("PAIR_REQUIRES_TWO_LEGS", f"{len(legs)} legs")
        buys = [lg for lg in legs if lg.side == "BUY"]
        sells = [lg for lg in legs if lg.side == "SELL"]
        if len(buys) != 1 or len(sells) != 1:
            raise DispatchRefusal("PAIR_SIDES_MUST_OPPOSE", "one BUY leg and one SELL leg")
        buy, sell = buys[0], sells[0]
        if buy.notional != sell.notional:
            raise DispatchRefusal("DELTA_NOT_BALANCED", f"net delta {_EXACT.subtract(buy.notional, sell.notional)} USD, must be 0")
        rule = entry.rule
        ok = True
        if rule == R_SPOT_CEX_LONG_HL_PERP_SHORT:
            ok = (buy.rail_id == RAIL_CEX and buy.market_type == "SPOT" and sell.rail_id == RAIL_HL and sell.market_type == "PERP")
        elif rule == R_HL_VS_CEX_PERP:
            ok = {buy.rail_id, sell.rail_id} == {RAIL_HL, RAIL_CEX} and buy.market_type == sell.market_type == "PERP"
        elif rule == R_HL_SPOT_LONG_HL_PERP_SHORT:
            ok = (buy.rail_id == sell.rail_id == RAIL_HL and buy.market_type == "SPOT" and sell.market_type == "PERP")
        if not ok:
            raise DispatchRefusal("PAIR_SHAPE_INVALID", f"{entry.key} needs {rule}")
        group = {"pair_rule": rule or "OPPOSITE_SIDES", "delta_usd": "0", "leg1": legs[0].tag, "leg2": legs[1].tag,
                 "atomic_compensation": "IF_LEG2_FAILS_OR_PARTIAL_UNWIND_LEG1_REDUCE_ONLY_TO_MATCH"}
        leg_meta = {legs[0].tag: {"pair_leg": 1}, legs[1].tag: {"pair_leg": 2, "compensates": legs[0].tag}}
        return {"legs": legs, "group": group, "leg_meta": leg_meta}

    def _k_carry(self, sig: Mapping[str, Any], entry: CatalogEntry, legs: List[_Leg], qmap: Mapping[str, Any]) -> Dict[str, Any]:
        hold = sig.get("max_hold_s")
        if type(hold) is not int or not 0 < hold <= CARRY_MAX_HOLD_S:
            raise DispatchRefusal("CARRY_HOLD_UNBOUNDED", f"max_hold_s must be an int in (0, {CARRY_MAX_HOLD_S}]")
        for lg in legs:
            if lg.post_only is not True:
                raise DispatchRefusal("POST_ONLY_REQUIRED", f"{lg.tag}: the carry maker posts ALO only")
            if lg.limit_price is None:
                raise DispatchRefusal("POST_ONLY_REQUIRED", f"{lg.tag}: limit_price required")
            q = qmap[lg.tag]
            if (lg.side == "BUY" and lg.limit_price >= q["ask"]) or (lg.side == "SELL" and lg.limit_price <= q["bid"]):
                raise DispatchRefusal("POST_ONLY_WOULD_CROSS", f"{lg.tag}: limit {lg.limit_price} crosses the book")
        return {"legs": legs, "group": {"time_in_force": "Alo", "post_only": True, "max_hold_s": hold}}

    def _k_directional(self, sig: Mapping[str, Any], entry: CatalogEntry, legs: List[_Leg],
                       qmap: Mapping[str, Any]) -> Dict[str, Any]:
        for lg in legs:
            if entry.rule == R_GOLD and ((lg.rail_id == RAIL_HL and lg.symbol not in ("PAXG", "xyz:GOLD"))
                                         or (lg.rail_id == RAIL_MT5 and lg.symbol != "XAUUSD")):
                raise DispatchRefusal("GOLD_SYMBOL_REQUIRED", f"{lg.tag}: PAXG / xyz:GOLD on HL, XAUUSD on MT5")
            if entry.rule == R_HIP3_TRADFI and lg.rail_id == RAIL_HL and not lg.symbol.startswith("xyz:"):
                raise DispatchRefusal("HIP3_TRADFI_REQUIRED", f"{lg.tag}: HL legs trade HIP-3 xyz: TradFi markets")
        return {"legs": legs}

    def _k_weekend(self, sig: Mapping[str, Any], entry: CatalogEntry, legs: List[_Leg], qmap: Mapping[str, Any]) -> Dict[str, Any]:
        for lg in legs:
            if not lg.symbol.startswith("xyz:"):
                raise DispatchRefusal("HIP3_XYZ_REQUIRED", f"{lg.tag}: the weekend fade trades xyz: markets only")
        book = _dec(sig.get("book_capital_usd"), "book_capital_usd", positive=True)
        limit = _EXACT.multiply(book, WEEKEND_FADE_STEP1_CAP_FRAC)
        total = _dsum(lg.notional for lg in legs)
        if total > limit:
            raise DispatchRefusal("WEEKEND_FADE_STEP1_CAP_EXCEEDED", f"{total} USD > 25% of book {book}")
        return {"legs": legs, "group": {"step1_cap_frac": _s(WEEKEND_FADE_STEP1_CAP_FRAC), "step1_cap_usd": _s(limit)}}

    def _k_options(self, sig: Mapping[str, Any], entry: CatalogEntry, legs: List[_Leg], qmap: Mapping[str, Any]) -> Dict[str, Any]:
        opts = {lg.tag: _option(lg) for lg in legs if lg.rail_id == RAIL_DERIBIT}
        by_tag = {lg.tag: lg for lg in legs}
        pledged: Dict[str, Decimal] = {}
        leg_meta: Dict[str, Dict[str, Any]] = {}
        for lg in legs:
            if lg.tag not in opts:
                continue
            o = opts[lg.tag]
            leg_meta.setdefault(lg.tag, {})["option"] = {"currency": o["currency"], "expiry": o["expiry"], "strike": _s(o["strike"]),
                                                         "type": o["type"]}
            if lg.side != "SELL":
                continue
            wing_tag = lg.raw.get("wing_leg")
            wing = by_tag.get(wing_tag) if isinstance(wing_tag, str) else None
            w = opts.get(wing.tag) if wing is not None else None
            if wing is None or w is None or wing.side != "BUY":
                raise DispatchRefusal("NAKED_SHORT_REFUSED", f"{lg.tag}: no protective long wing in the group")
            further_otm = w["strike"] < o["strike"] if o["type"] == "P" else w["strike"] > o["strike"]
            if (w["currency"], w["expiry"], w["type"]) != (o["currency"], o["expiry"], o["type"]) or not further_otm:
                raise DispatchRefusal("NAKED_SHORT_REFUSED", f"{lg.tag}: wing {wing.tag} must be same expiry/type, further OTM")
            pledged[wing.tag] = _EXACT.add(pledged.get(wing.tag, Decimal(0)), lg.qty)
            if pledged[wing.tag] > wing.qty:
                raise DispatchRefusal("NAKED_SHORT_REFUSED", f"{lg.tag}: wing {wing.tag} covers {wing.qty} < {pledged[wing.tag]}")
            leg_meta[lg.tag]["protective_wing"] = wing.tag
            wing_meta = leg_meta.setdefault(wing.tag, {})
            wing_meta["protects"] = sorted(wing_meta.get("protects", []) + [lg.tag])
        if entry.rule == R_STRADDLE:
            shorts = {(opts[lg.tag]["expiry"], opts[lg.tag]["strike"], opts[lg.tag]["type"]) for lg in legs
                      if lg.tag in opts and lg.side == "SELL"}
            if not any((e, k, "C") in shorts and (e, k, "P") in shorts for e, k, _ in shorts):
                raise DispatchRefusal("STRADDLE_STRUCTURE_REQUIRED", "a short call and a short put at one strike and expiry")
        wings = [lg for lg in legs if lg.tag in opts and lg.side == "BUY"]
        hedges = [lg for lg in legs if lg.tag not in opts]
        shorts_out = [lg for lg in legs if lg.tag in opts and lg.side == "SELL"]
        return {"legs": wings + hedges + shorts_out, "leg_meta": leg_meta,
                "group": {"naked_short_block": True, "wings_first": True, "defined_risk": True}}

    def _k_beta(self, sig: Mapping[str, Any], entry: CatalogEntry, legs: List[_Leg], qmap: Mapping[str, Any]) -> Dict[str, Any]:
        shorts = [lg for lg in legs if lg.side == "SELL"]
        hedges = [lg for lg in legs if lg.side == "BUY"]
        if len(shorts) != 1 or shorts[0].rail_id != RAIL_HL or not hedges:
            raise DispatchRefusal("BETA_HEDGE_SHAPE_INVALID", "one HL short leg plus BTC/ETH hedge legs")
        for lg in hedges:
            if lg.rail_id != RAIL_CEX or not lg.symbol.upper().startswith(("BTC", "ETH")):
                raise DispatchRefusal("BETA_HEDGE_SHAPE_INVALID", f"{lg.tag}: hedge legs are BTC/ETH on the CEX rail")
        beta = _dec(sig.get("beta"), "beta", positive=True, hi=Decimal(3))
        want = _EXACT.multiply(shorts[0].notional, beta)
        have = _dsum(lg.notional for lg in hedges)
        if abs(_EXACT.subtract(have, want)) > CENT:
            raise DispatchRefusal("BETA_HEDGE_UNBALANCED", f"hedge {have} USD != beta x short {want}")
        return {"legs": shorts + hedges, "group": {"beta": _s(beta), "hedge_usd": _s(have), "short_usd": _s(shorts[0].notional),
                                                   "atomic_compensation": "IF_HEDGE_FAILS_UNWIND_SHORT_REDUCE_ONLY"}}

    def _k_pred(self, sig: Mapping[str, Any], entry: CatalogEntry, legs: List[_Leg], qmap: Mapping[str, Any]) -> Dict[str, Any]:
        if sig.get("brier_ece_calibrated") is not True:
            raise DispatchRefusal("MODEL_NOT_CALIBRATED", "brier_ece_calibrated must be True")
        min_edge = _dec(sig.get("min_edge_bps", 0), "min_edge_bps", lo=Decimal(0), hi=MAX_EDGE_BPS)
        fees: Dict[str, Decimal] = {}
        for lg in legs:
            if lg.side != "BUY":
                raise DispatchRefusal("OPENING_SELL_REFUSED", f"{lg.tag}: openings are BUY-only (buy the other outcome)")
            if lg.qty is None or lg.limit_price is None:
                raise DispatchRefusal("MALFORMED_SIGNAL", f"{lg.tag}: shares and limit_price required")
            fees[lg.tag] = _dec(lg.raw.get("fee_usd"), "fee_usd", lo=Decimal(0))
        markets = {(lg.venue, lg.symbol.rsplit(":", 1)[0]) for lg in legs}
        outcomes = sorted(lg.symbol.rsplit(":", 1)[1] for lg in legs)
        group: Dict[str, Any] = {"brier_ece_calibrated": True, "buy_only": True}
        cost = _dsum(_EXACT.add(lg.notional, fees[lg.tag]) for lg in legs)
        if len(legs) == 2 and len(markets) == 1 and outcomes == ["NO", "YES"]:
            if legs[0].qty != legs[1].qty:
                raise DispatchRefusal("DUTCH_BOOK_SHARES_UNEQUAL", "YES and NO legs need equal shares")
            buffer = _dec(sig.get("fee_buffer"), "fee_buffer", lo=Decimal(0), hi=Decimal("0.5"))
            price_sum = _EXACT.add(legs[0].limit_price, legs[1].limit_price)
            if price_sum >= _EXACT.subtract(Decimal(1), buffer):
                raise DispatchRefusal("DUTCH_BOOK_NO_EDGE", f"yes + no = {price_sum} >= 1 - {buffer}")
            edge = _bps(_EXACT.subtract(legs[0].qty, cost), cost)
            group.update(structure="DUTCH_BOOK_PARITY", price_sum=_s(price_sum), fee_buffer=_s(buffer), payout_usd=_s(legs[0].qty))
        else:
            edges = []
            for lg in legs:
                prob = _dec(lg.raw.get("model_prob"), "model_prob", lo=Decimal(0), hi=Decimal(1))
                risk = _EXACT.add(lg.notional, fees[lg.tag])
                edges.append(_bps(_EXACT.subtract(_EXACT.multiply(prob, lg.qty), risk), risk))
            edge = min(edges)
            group["structure"] = "MODEL_EDGE"
        if edge <= min_edge:
            raise DispatchRefusal("PREDICTION_NO_EDGE", f"edge on capital at risk {edge} bp <= {min_edge}")
        group.update(capital_at_risk_usd=_s(cost), edge_on_capital_at_risk_bps=_s(edge))
        return {"legs": legs, "edge": edge, "group": group}

    def _k_shizu(self, sig: Mapping[str, Any], entry: CatalogEntry, legs: List[_Leg], qmap: Mapping[str, Any]) -> Dict[str, Any]:
        gem = sig.get("gem")
        if gem not in SHIZU_GEMS:
            raise DispatchRefusal("SHIZU_GEM_UNKNOWN", f"gem must be one of {tuple(SHIZU_GEMS)}")
        realized = _dec(sig.get("realized_profit_usd", 0), "realized_profit_usd", lo=Decimal(0))
        sweep = _EXACT.multiply(realized, LOCKED_PROFIT_SWEEP_FRAC)
        return {"legs": legs, "group": {"gem": gem, "gem_family": SHIZU_GEMS[gem], "locked_profit_extraction": {
            "advice_only": True, "sweep_frac": _s(LOCKED_PROFIT_SWEEP_FRAC), "realized_profit_usd": _s(realized),
            "sweep_to_locked_vault_usd": _s(sweep)}}}

    def _rug_shield(self, sig: Mapping[str, Any]) -> None:
        if sig.get("rug_shield_checked") is not True:
            raise DispatchRefusal("RUG_SHIELD_UNCHECKED", "rug_shield_checked must be True")
        for key in _RUG_TRUE_FLAGS:
            if sig.get(key) is not None and sig.get(key) is not False:
                raise DispatchRefusal("RUG_SHIELD_VETO", key)
        if "meme_shield_allowed" in sig and sig.get("meme_shield_allowed") is not True:
            raise DispatchRefusal("RUG_SHIELD_VETO", "meme_shield_allowed")
        flags = sig.get("risk_flags", ())
        if isinstance(flags, (str, bytes)) or not isinstance(flags, (list, tuple)) or not all(isinstance(f, str) for f in flags):
            raise DispatchRefusal("RUG_SHIELD_VETO", "risk_flags unreadable")
        hit = sorted({f.strip().upper() for f in flags} & BUBLOO_HARD_RISK_FLAGS)
        if hit:
            raise DispatchRefusal("RUG_SHIELD_VETO", ",".join(hit))

    def _k_meme(self, sig: Mapping[str, Any], entry: CatalogEntry, legs: List[_Leg], qmap: Mapping[str, Any]) -> Dict[str, Any]:
        self._rug_shield(sig)
        group: Dict[str, Any] = {"rug_shield": "PASS"}
        for lg in legs:
            if lg.rail_id == RAIL_MEV:
                group["channel"] = self._private_channel(sig, lg.venue)
                group["private_relay_only"] = True
        return {"legs": legs, "group": group, "stop_all": True}

    def _k_bubloo(self, sig: Mapping[str, Any], entry: CatalogEntry, legs: List[_Leg], qmap: Mapping[str, Any]) -> Dict[str, Any]:
        mode = sig.get("sub_mode")
        if mode == "TAIL_PUTS":
            return self._bubloo_tail(sig, legs)
        if mode != "LAUNCH_TRANCHES":
            raise DispatchRefusal("BUBLOO_SUB_MODE_REQUIRED", "sub_mode must be LAUNCH_TRANCHES or TAIL_PUTS")
        self._rug_shield(sig)
        if len(legs) != 1 or legs[0].side != "BUY" or legs[0].rail_id not in (RAIL_MEV, RAIL_HL):
            raise DispatchRefusal("BUBLOO_ENTRY_SHAPE_INVALID", "one BUY entry leg on the MEV (Jito) or HL rail")
        lg = legs[0]
        group: Dict[str, Any] = {"sub_mode": mode, "rug_shield": "PASS"}
        if lg.rail_id == RAIL_MEV:
            group["channel"] = self._private_channel(sig, lg.venue)
            group["private_relay_only"] = True
        pool = _dec(sig.get("pool_liquidity_usd"), "pool_liquidity_usd", positive=True)
        if lg.notional > _EXACT.multiply(pool, BUBLOO_POOL_CAP_FRAC):
            raise DispatchRefusal("BUBLOO_POOL_CAP_EXCEEDED", f"entry {lg.notional} USD > 4% of pool {pool}")
        entry_px = qmap[lg.tag]["ask"]
        stop = _EXACT.multiply(entry_px, BUBLOO_HARD_STOP_MULT).quantize(_PX_Q, rounding=ROUND_DOWN)
        ladder = [{"stage": stage, "sell_frac": _s(frac),
                   "target_px": None if mult is None else _s(_EXACT.multiply(entry_px, mult).quantize(_PX_Q, rounding=ROUND_HALF_EVEN)),
                   "trail_from_peak_frac": _s(BUBLOO_RUNNER_TRAIL_FRAC) if mult is None else None}
                  for stage, frac, mult in BUBLOO_TRANCHES]
        group.update(entry_px=_s(entry_px), hard_stop_px=_s(stop), hard_stop_frac="-0.12", pool_cap_frac=_s(BUBLOO_POOL_CAP_FRAC),
                     tranches=ladder)
        return {"legs": legs, "group": group, "stops": {lg.tag: stop}, "stop_all": True}

    def _bubloo_tail(self, sig: Mapping[str, Any], legs: List[_Leg]) -> Dict[str, Any]:
        funding = _dec(sig.get("realized_funding_usd"), "realized_funding_usd", positive=True)
        budget = _EXACT.multiply(funding, TAIL_HEDGE_MAX_FUNDING_FRAC)
        premium = Decimal(0)
        leg_meta: Dict[str, Dict[str, Any]] = {}
        for lg in legs:
            if lg.rail_id != RAIL_DERIBIT or lg.side != "BUY":
                raise DispatchRefusal("TAIL_PUTS_BUY_ONLY", f"{lg.tag}: crash puts are BUY-only on Deribit")
            o = _option(lg)
            if o["type"] != "P":
                raise DispatchRefusal("TAIL_PUTS_PUT_ONLY", f"{lg.tag}: puts only")
            under = _dec(lg.raw.get("underlying_price_usd"), "underlying_price_usd", positive=True)
            if o["strike"] >= under:
                raise DispatchRefusal("TAIL_PUT_NOT_OTM", f"{lg.tag}: strike {o['strike']} >= underlying {under}")
            p = _dec(lg.raw.get("premium_usd"), "premium_usd", positive=True)
            premium = _EXACT.add(premium, p)
            leg_meta[lg.tag] = {"option": {"currency": o["currency"], "expiry": o["expiry"], "strike": _s(o["strike"]), "type": "P"},
                                "premium_usd": _s(p)}
        if premium > budget:
            raise DispatchRefusal("TAIL_HEDGE_BUDGET_EXCEEDED", f"premium {premium} USD > 25% of realized funding {funding}")
        return {"legs": legs, "edge": Decimal(0), "edge_waived": True, "leg_meta": leg_meta,
                "group": {"sub_mode": "TAIL_PUTS", "realized_funding_usd": _s(funding), "premium_budget_usd": _s(budget),
                          "premium_usd": _s(premium), "carry_drag_usd": "0", "buy_only": True}}


_KIND_CHECKS = {
    K_MEV: TopProfitLiveDispatcher._k_mev, K_CLMM: TopProfitLiveDispatcher._k_defi, K_DEFI: TopProfitLiveDispatcher._k_defi,
    K_PAIR: TopProfitLiveDispatcher._k_pair, K_CARRY_ALO: TopProfitLiveDispatcher._k_carry,
    K_DIRECTIONAL: TopProfitLiveDispatcher._k_directional, K_WEEKEND: TopProfitLiveDispatcher._k_weekend,
    K_OPTIONS: TopProfitLiveDispatcher._k_options, K_BETA_HEDGED: TopProfitLiveDispatcher._k_beta,
    K_PRED: TopProfitLiveDispatcher._k_pred, K_SHIZU: TopProfitLiveDispatcher._k_shizu, K_BUBLOO: TopProfitLiveDispatcher._k_bubloo,
    K_MEME: TopProfitLiveDispatcher._k_meme,
}
if {e.kind for e in ALL_ENTRIES} - set(_KIND_CHECKS):
    raise RuntimeError("a catalog kind has no gate")


def _check_stop(lg: _Leg, stop: Optional[Decimal], q: Mapping[str, Any]) -> None:
    if stop is None:
        raise DispatchRefusal("MT5_PROTECTIVE_SL_REQUIRED" if lg.rail_id == RAIL_MT5 else "PROTECTIVE_STOP_REQUIRED", lg.tag)
    if (lg.side == "BUY" and not stop < q["bid"]) or (lg.side == "SELL" and not stop > q["ask"]):
        raise DispatchRefusal("PROTECTIVE_STOP_WRONG_SIDE", f"{lg.tag}: {lg.side} stop {stop} vs bid {q['bid']} / ask {q['ask']}")
    if _ratio(abs(_EXACT.subtract(stop, q["mid"])), q["mid"]) > STOP_MAX_DIST:
        raise DispatchRefusal("PROTECTIVE_STOP_TOO_FAR", f"{lg.tag}: stop more than {STOP_MAX_DIST} from mid")


def _apply_cap(legs: List[_Leg], cap: Decimal) -> List[Tuple[_Leg, Decimal, Optional[Decimal]]]:
    """Scales the whole group by one factor so its largest leg is at most cap: ratios (and a $0 pair delta) survive the clip."""
    biggest = max(lg.notional for lg in legs)
    if biggest <= cap:
        return [(lg, lg.notional, lg.qty) for lg in legs]
    out: List[Tuple[_Leg, Decimal, Optional[Decimal]]] = []
    for lg in legs:
        if lg.rail_id == RAIL_PRED and lg.qty is not None and lg.limit_price is not None:
            qty = _ratio(_RATIO.multiply(lg.qty, cap), biggest).quantize(CENT, rounding=ROUND_DOWN)
            notional = _EXACT.multiply(qty, lg.limit_price)
        else:
            notional = _ratio(_RATIO.multiply(lg.notional, cap), biggest).quantize(CENT, rounding=ROUND_DOWN)
            qty = None if lg.qty is None else _ratio(_RATIO.multiply(lg.qty, cap), biggest).quantize(_QTY_Q, rounding=ROUND_DOWN)
        if notional <= 0 or (qty is not None and qty <= 0):
            raise DispatchRefusal("CANARY_CLIP_TO_ZERO", f"{lg.tag}: the cap leaves nothing to send")
        out.append((lg, notional, qty))
    return out


# ----------------------------------------------------------------------------------------------------------------------- inventory
def coverage_inventory(auto_blocked_bleeders: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """Deterministic JSON proof of what the dispatcher covers (counts are computed from the catalog, not asserted)."""
    keys = {g: [e.key for e in ALL_ENTRIES if e.group == g] for g in (G_TOP, G_ENGINE, G_VECTOR, G_BOT, G_FAMILY, G_ACTIVE)}
    rails_hit = {r for e in ALL_ENTRIES for r in e.rails}
    desks = sorted({e.desk for e in ACTIVE_STRATEGY_ENTRIES})
    got = {"top_profit_cherry_picked": len(keys[G_TOP]), "master_engines": len(keys[G_ENGINE]),
           "flashloan_vectors": len(set(keys[G_VECTOR]) & set(FLASHLOAN_VECTORS)),
           "standalone_bots": len(set(keys[G_BOT]) & set(STANDALONE_BOTS)), "venue_rails": len(rails_hit & set(VENUE_RAILS)),
           "live_families": len(keys[G_FAMILY]), "desks": len(desks)}
    bleeders = dict(sorted((auto_blocked_bleeders if auto_blocked_bleeders is not None
                            else {k.lower(): _s(v) for k, v in STICKY_BLEEDER_SEED.items()}).items()))
    doc: Dict[str, Any] = {
        "schema": SCHEMA, "module": MODULE_ID, "live_order_capable": LIVE_ORDER_CAPABLE, "execution_mode": EXECUTION_MODE,
        "strict_mainnet_only": STRICT_MAINNET_ONLY, "testnet_allowed": TESTNET_ALLOWED,
        **{k: f"{got[k]}/{EXPECTED_COVERAGE[k]}" for k in EXPECTED_COVERAGE},
        "active_strategies": f"{len(keys[G_ACTIVE])}/{len(_ACTIVE_ROWS)}", "catalog_entries": len(ALL_ENTRIES),
        "retired_losers_blocked": True, "retired_loser_count": len(PERMANENTLY_RETIRED_LOSERS),
        "bleeder_block_threshold_usd": _s(BLEEDER_BLOCK_USD), "auto_blocked_bleeders": bleeders,
        "micro_canary_usd": {"default": _s(DEFAULT_MICRO_CANARY_USD), "max": _s(MAX_MICRO_CANARY_USD)},
        "live_locked_rails": dict(sorted(LIVE_LOCKED_RAILS.items())), "desks_covered": desks,
        "priorities": {PRIORITY_NAMES[p]: sorted(e.key for e in ALL_ENTRIES if e.priority == p) for p in sorted(PRIORITY_NAMES)},
        "rails": {r: sorted(e.key for e in ALL_ENTRIES if e.rails[0] == r) for r in VENUE_RAILS},
        "top_profit": [{"key": e.key, "ref": e.ref, "oos_sr": e.oos_sr, "priority": e.priority, "rails": list(e.rails)}
                       for e in W35C_TOP_PROFIT],
        "master_engines_detail": [{"key": e.key, "ref": e.ref, "priority": e.priority, "rails": list(e.rails),
                                   "vectors": list(e.vectors)} for e in MASTER_ENGINES],
    }
    doc["inventory_sha256"] = hashlib.sha256(_canon(doc)).hexdigest()
    return doc


__all__ = [
    "LIVE_ORDER_CAPABLE", "STRICT_MAINNET_ONLY", "TESTNET_ALLOWED", "MODE_LIVE_MAINNET_CANARY", "MODE_LIVE_MAINNET_SCALED",
    "PERMANENTLY_RETIRED_LOSERS", "CATALOG", "CatalogEntry", "DispatchRefusal", "ExecutableIntent", "DispatchBatch",
    "TopProfitLiveDispatcher", "coverage_inventory", "is_retired_loser",
]
