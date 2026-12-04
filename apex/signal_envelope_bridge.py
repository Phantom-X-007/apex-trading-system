"""Stage 1-7 signal envelope bridge (Wave 60 PR-A4, Lane A, paper / shadow only): strategy outputs -> dispatcher-ready envelopes.

What it is. Seven pure translators turn the candidate summaries each stage's strategies already produce (Stage 1 zero-capital MEV
bots, Stage 2 Hyperliquid sleeves, Stage 3 cross-venue CEX books, Stage 4 IC Markets MT5 EAs, Stage 5 Deribit options, Stage 6
prediction markets, Stage 7 DeFi yield / CLMM) into one canonical dict, `apex.stage1_7_signal_envelope.v1`, whose keys are exactly
the signal keys apex.live.top_profit_live_dispatcher.TopProfitLiveDispatcher.build_executable_batch reads. A cross-stage allocator
(`assemble_stage1_7_batch`) then filters, orders and caps them into a SHA-256 sealed `apex.stage1_7_signal_batch.v1` payload whose
`signals` list can be handed to that dispatcher unchanged. `verify_signal_causality` is the GROUND_TRUTH section 0.2 / 6.5
lookahead proof for any bar-driven envelope emitter.

Why. Every stage used to speak its own dialect; the dispatcher refuses anything malformed, which is correct but late. This bridge
refuses the same things earlier, in research code, with the reason attached, and adds the gates only a whole-portfolio view can apply
(cross-stage notional caps, retired-loser and bleeder memory, the proof-certificate requirement, stale-quote and lookahead checks).

Boundaries. Nothing here signs, sends, reads a key, opens a socket or touches disk. It never imports apex.live (the live import graph,
tests/test_live_reachability.py, stays exactly as it is): every dispatcher constant it needs is MIRRORED below, and
tests/test_wave60_a4_signal_envelope_bridge.py pins each mirror to its live source and runs the assembled batch through the real
dispatcher. PAPER_SHADOW_ONLY is True and LIVE_ORDER_CAPABLE is False. The envelopes say MAINNET because the dispatcher is strictly
mainnet-only; saying so arms nothing (state/mainnet/ARMED and the launcher's own flags do that, and they are the owner's act).

MATH SPEC (units: USD, basis points (bp), epoch milliseconds UTC; all money is exact Decimal, never float)
  MEV net        net = gross - gas - flash_fee - builder_tip; must be > min_net. edge_bp = round_half_even(net / max_leg_usd * 1e4, 1e-4)
  Pair delta     BUY notional == SELL notional on one canonical base asset (delta $0)
  Stop side      BUY: stop < entry (and < limit); SELL: stop > entry (and > limit); |stop - entry| / entry <= 0.50 (STOP_MAX_DIST)
  MT5 SL/TP      BUY: sl < entry < tp; SELL: tp < entry < sl; both mandatory (server-side)
  Limit band     |limit - entry| / entry <= 0.01 (PRICE_BAND)
  Weekend fade   sum(leg_usd) <= 0.25 x book_capital_usd
  Options        every short leg names a long wing: same currency, expiry and type, strictly further OTM, wing contracts >= pledged
  Tail puts      BUY puts only, strike < underlying, notional == premium, sum(premium) <= 0.25 x realized_funding_usd; edge waived
  Prediction     n_i = limit_i x shares_i; cost = sum(n_i + fee_i). Dutch book (YES+NO, equal shares S): edge = (S - cost) / cost x 1e4
                 and yes + no < 1 - fee_buffer. Model edge: edge = min_i (p_i x shares_i - (n_i + fee_i)) / (n_i + fee_i) x 1e4,
                 0 < p_i < 1. Either way edge must be > max(0, min_edge_bps) (fee-adjusted).
  DeFi           opening: protocol on the dispatcher allowlist; debt_free or post HF >= 1.50; CLMM: hedge_verified and
                 |residual_delta| <= 0.05 and range_lower < price < range_upper. Reductions (repay / withdraw / deleverage / range exit)
                 carry is_reduction=True and pass no proof, edge, quote or cap gate.
  Proof gate     proof_gate_passed is True only when a benchmark certificate (apex.fund.benchmark_certifier CertificationReport
                 dict) verifies its own SHA-256 seal, names this strategy, is CERTIFIED_INSTITUTIONAL or CERTIFIED_PILOT, has no hard
                 fail, DSR > 0.90, PSR > 0.95, PBO <= 0.25, purged walk-forward CV verified, lookahead shuffle and future
                 perturbation passed, and was issued at or before the envelope's as_of_ms. A caller can never set it directly.
  Causality      prefix_sha256(t) = sha256(canonical JSON of every envelope emitted at bar index <= t). The emitter is causal when
                 prefix_sha256(t) is unchanged after (a) a seeded shuffle of the bar payloads after t, (b) an exact rescale of every
                 numeric field after t, and (c) deleting every bar after t; and no envelope at index i is stamped after bar i closes.

STATE TRANSITIONS (assemble_stage1_7_batch, one envelope)
  malformed / seal mismatch / not MAINNET / duplicate id          -> rejected (format; applies to reductions too, as in the dispatcher)
  REDUCE / FLATTEN (is_reduction)                                 -> admitted, never filtered, never capped, listed first
  OPEN -> stamped after as_of -> Drift -> retired loser -> bleeder -> lookahead proof -> proof certificate -> edge > 0 (unless waived
       hedge) -> quote fresh -> per-stage notional cap (in priority, then edge order)          -> admitted, or one rejection row

INVARIANTS
  E1 Money is Decimal end to end: float, bool, NaN, Infinity, exponents beyond 1e18 and more than 8 USD decimals are refused.
  E2 Same candidate + same as_of_ms -> byte-identical envelope (signal_id and envelope_sha256 are content hashes).
  E3 No envelope names Drift anywhere (Hard Line 5 venue block, as apex.cross_desk_alpha_bridge.HARD_BLOCKED_VENUES).
  E4 No Stage 3 envelope carries a customer / end-user / Intafaced order field (three-plane isolation).
  E5 proof_gate_passed True <=> a verified certificate hash is in the envelope.
  E6 Reductions are never removed by a filter or a cap; in the batch every reduction precedes every opening.
  E7 Every opening leg on HL, CEX or MT5 carries a protective stop on the losing side within STOP_MAX_DIST.

FAILURE MODES
  bad number / label / leg / missing field -> EnvelopeRefusal(code) from the builder; nothing partial is returned
  certificate missing, tampered, stale-dated, wrong strategy or below a bar -> proof_gate_passed False (the batch then refuses the
                                                   opening PROOF_GATE_UNCERTIFIED); a caller-supplied True without one is refused
  quote older than max_quote_age_ms or stamped in the future -> opening rejected (a reduction does not wait for a book)
  bleeder telemetry unreadable for a family -> that family is blocked (fail closed)
  crash mid-assembly -> nothing was written or sent; rebuild from the same envelopes
"""
from __future__ import annotations

import functools
import hashlib
import json
import re
from datetime import datetime, timezone
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    Inexact,
    InvalidOperation,
    Overflow,
    Rounded,
)
from types import MappingProxyType
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from apex.fund.benchmark_certifier import CERTIFICATION_SCHEMA_VERSION, verify_certificate_integrity

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
MODULE_ID = "apex.signal_envelope_bridge"
ENVELOPE_SCHEMA = "apex.stage1_7_signal_envelope.v1"
BATCH_SCHEMA = "apex.stage1_7_signal_batch.v1"
CAUSALITY_SCHEMA = "apex.stage1_7_causality_proof.v1"
DISPATCHER_SCHEMA = "apex.live.top_profit_live_dispatcher.v2"     # the dispatcher schema these envelopes are written for
NETWORK_MAINNET = "MAINNET"

STAGE_NAMES: Mapping[int, str] = MappingProxyType({
    1: "STAGE1_ZERO_CAP_MEV", 2: "STAGE2_HL_UNIVERSAL", 3: "STAGE3_CEX_CROSS_VENUE", 4: "STAGE4_MT5_GOLD_FX",
    5: "STAGE5_DERIBIT_OPTIONS", 6: "STAGE6_PREDICTION_MARKETS", 7: "STAGE7_DEFI_YIELD_CLMM"})

# ============================================================================================ dispatcher mirrors (pinned by tests)
RAIL_HL = "HL_UNIVERSAL_PERP_HIP3"
RAIL_MEV = "ZERO_CAP_MEV_FLASHLOAN_11BOTS"
RAIL_CEX = "CEX_MULTI_VENUE_PERP_SPOT"
RAIL_MT5 = "MT5_GOLD_FX_BRIDGE"
RAIL_DERIBIT = "DERIBIT_OPTIONS_VOL_SURFACE"
RAIL_PRED = "PREDICTION_MARKETS_WEATHER"
RAIL_DEFI = "DEFI_YIELD_ACTIVE_CLMM_LP"
STAGE_RAIL: Mapping[int, str] = MappingProxyType({
    1: RAIL_MEV, 2: RAIL_HL, 3: RAIL_CEX, 4: RAIL_MT5, 5: RAIL_DERIBIT, 6: RAIL_PRED, 7: RAIL_DEFI})

EVM_CHAINS: FrozenSet[str] = frozenset({"hyperevm", "ethereum", "arbitrum", "base", "optimism"})
ALL_CHAINS: FrozenSet[str] = EVM_CHAINS | {"solana", "sui"}
CHAIN_CHANNELS: Mapping[str, FrozenSet[str]] = MappingProxyType({
    **{c: frozenset({"private_relay", "oev_auction"}) for c in sorted(EVM_CHAINS)},
    "solana": frozenset({"jito_bundle"}),
    "sui": frozenset({"atomic_ptb"}),
})
CHANNEL_PUBLIC_MEMPOOL = "public_mempool"
REQUIRED_SAFETY_GATES = 8
FLASHLOAN_VECTORS: Tuple[str, ...] = (
    "V1_ATOMIC_DEX_ARB", "V2_OEV_LIQUIDATION", "V3_PEG_MINT_REDEEM", "V4_ATOMIC_REFI_LOOP", "V5_JIT_LIQUIDITY",
    "V6_CROSS_DOMAIN_SOLVER")
BOT_CHAINS: Mapping[str, FrozenSet[str]] = MappingProxyType({
    "mev_bot": frozenset({"hyperevm"}), "sui_mev_bot": frozenset({"sui"}), "keepers_evm": EVM_CHAINS,
    "evm_hidden_edges_bot": EVM_CHAINS, "univ4_fluid_bot": EVM_CHAINS, "oracle_rebase_bot": EVM_CHAINS,
    "pga_gas_optimizer": EVM_CHAINS, "sol_jito_bot": frozenset({"solana"}), "meme_jito_bot": frozenset({"solana"}),
    "stablecoin_depeg_bot": ALL_CHAINS, "hypercore_evm_arb": frozenset({"hyperevm"}),
})
RAIL_VENUES: Mapping[str, FrozenSet[str]] = MappingProxyType({
    RAIL_HL: frozenset({"hyperliquid"}), RAIL_MEV: ALL_CHAINS, RAIL_CEX: frozenset({"binance", "bybit", "okx"}),
    RAIL_MT5: frozenset({"icmarkets"}), RAIL_DERIBIT: frozenset({"deribit"}), RAIL_PRED: frozenset({"polymarket", "kalshi"}),
    RAIL_DEFI: ALL_CHAINS - {"sui"},
})
HIP3_DEXES: FrozenSet[str] = frozenset({"xyz"})
PRICE_BAND = Decimal("0.01")
STOP_MAX_DIST = Decimal("0.50")
MAX_QUOTE_AGE_MS = 5_000
MAX_CLOCK_SKEW_MS = 1_000
ALLOWED_PROTOCOLS: FrozenSet[str] = frozenset({
    "pendle", "aave_v3", "morpho_blue", "hyperlend", "hlp_vault", "meteora_dlmm", "hyperswap_v3"})
CLMM_PROTOCOLS: FrozenSet[str] = frozenset({"meteora_dlmm", "hyperswap_v3"})
MIN_POST_HF = Decimal("1.50")
MAX_RESIDUAL_DELTA_FRAC = Decimal("0.05")
WEEKEND_FADE_STEP1_CAP_FRAC = Decimal("0.25")
TAIL_HEDGE_MAX_FUNDING_FRAC = Decimal("0.25")
CARRY_MAX_HOLD_S = 86_400
PRED_MIN_PRICE = Decimal("0.01")
PRED_MAX_PRICE = Decimal("0.99")
PRED_PRICE_MAX_DP = 6
PRED_SHARES_MAX_DP = 2
MAX_LEGS = 8
MARKET_TYPES: Tuple[str, ...] = ("PERP", "SPOT", "OPTION", "OUTCOME", "POOL", "BUNDLE", "CFD")
MAX_EDGE_BPS = Decimal(100000)
MAX_LEG_NOTIONAL_USD = Decimal(10) ** 12
MAX_GROSS_PROFIT_USD = Decimal(10) ** 9
DEFAULT_MAX_SLIPPAGE_BPS = Decimal(50)
BLEEDER_BLOCK_USD = Decimal(-200)
STICKY_BLEEDER_SEED: Mapping[str, Decimal] = MappingProxyType({"LIQUIDATION_REBOUND": Decimal("-222.78")})
KAMINO_IDENTIFIERS: FrozenSet[str] = frozenset({"kamino", "klend", "kamino_lend", "kamino_lending"})
FORBIDDEN_TACTIC_TAGS: FrozenSet[str] = frozenset({
    "spoofing", "layering", "wash_trading", "wash_volume", "self_match", "oracle_manipulation",
    "price_pushing", "bundled_rug_launch", "coordinated_pump_dump", "sandwich_attack",
    "frontrun_sandwich", "insider_leak", "mnpi", "non_public_leak",
})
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

# The dispatcher catalog rows this bridge targets: strategy_id -> (priority, family, linked families, rails, kind).
K_MEV, K_DEFI, K_PAIR, K_CARRY_ALO, K_DIRECTIONAL = (
    "MEV_ATOMIC_BUNDLE", "DEFI_YIELD", "PAIRED_DELTA_NEUTRAL", "POST_ONLY_CARRY_MAKER", "DIRECTIONAL_STOPPED")
K_WEEKEND, K_OPTIONS, K_PRED, K_BUBLOO = ("WEEKEND_GAP_FADE", "OPTIONS_DEFINED_RISK", "PREDICTION_BUY_ONLY",
                                         "BUBLOO_LAUNCH_OR_TAIL")
TARGET_CATALOG: Mapping[str, Tuple[int, str, Tuple[str, ...], Tuple[str, ...], str]] = MappingProxyType({
    **{b: (0, b, (), (RAIL_MEV,), K_MEV) for b in BOT_CHAINS},
    "STACK_OMNI_ALL_PILLARS": (2, "STACK_OMNI_ALL_PILLARS", (), (RAIL_HL,), K_DIRECTIONAL),
    "NATIVE_CARRY_ALO_MAKER": (1, "NATIVE_CARRY_ALO_MAKER", (), (RAIL_HL,), K_CARRY_ALO),
    "XYZ_WEEKEND_GAP_FADE_FILTERED": (2, "XYZ_WEEKEND_GAP_FADE_FILTERED", (), (RAIL_HL,), K_WEEKEND),
    "XARB_DELTA_NEUTRAL": (1, "CROSS_VENUE_FUNDING_ARB", (), (RAIL_CEX, RAIL_HL), K_PAIR),
    "SPOT_PERP_BASIS_CARRY_DN": (1, "SPOT_PERP_BASIS_CARRY_DN", (), (RAIL_CEX, RAIL_HL), K_PAIR),
    "strategies.cross_venue_arb": (3, "CROSS_VENUE_FUNDING_ARB", (), (RAIL_CEX,), K_DIRECTIONAL),
    "GOLD_PAXG_TREND_CARRY": (2, "GOLD_PAXG_TREND_CARRY", ("MACRO_GOLD_TREND",), (RAIL_HL, RAIL_MT5), K_DIRECTIONAL),
    "strategies.mt5_macro_fx_commodities_engine": (3, "strategies.mt5_macro_fx_commodities_engine", (), (RAIL_MT5,),
                                                   K_DIRECTIONAL),
    "BVOL_VRP_SHORT_STRADDLE_HEDGED": (2, "BVOL_VRP_SHORT_STRADDLE_HEDGED", (), (RAIL_DERIBIT,), K_OPTIONS),
    "strategies.options_vol_surface": (3, "strategies.options_vol_surface", (), (RAIL_DERIBIT,), K_OPTIONS),
    "BUBLOO_CLUSTER_AND_TAIL_PUTS": (2, "BUBBLEMAP_CLUSTER_ALPHA", (), (RAIL_DERIBIT, RAIL_MEV, RAIL_HL), K_BUBLOO),
    "POLYMARKET_DUTCH_BOOK": (1, "POLYMARKET_DUTCH_BOOK", ("POLYMARKET_EVENT_ALPHA",), (RAIL_PRED,), K_PRED),
    "strategies.peg_and_yield_arb": (3, "strategies.peg_and_yield_arb", (), (RAIL_DEFI,), K_DEFI),
    "strategies.clmm_active_lp_engine": (3, "strategies.clmm_active_lp_engine", (), (RAIL_DEFI,), K_DEFI),
})

# ============================================================================================ bridge-own tables
# Stage 1: every Stage 1 fleet bot (apex.app.war_room_data.STAGE1_FLEET_CATALOG) -> its dispatcher standalone-bot row. The v3, Felix
# and Atom keepers are HyperEVM keepers with no row of their own, so they travel as the HyperEVM `mev_bot` row and keep their name in
# source_strategy. The PGA calibrator and the HyperCore radar are advisory / read-only and never open.
STAGE1_BOT_ROUTES: Mapping[str, str] = MappingProxyType({
    "mev_bot": "mev_bot", "mev_bot_v3": "mev_bot", "mev_bot_felix_v3": "mev_bot", "mev_bot_atom": "mev_bot",
    "sui_mev_bot": "sui_mev_bot", "keepers_evm": "keepers_evm", "evm_hidden_edges_bot": "evm_hidden_edges_bot",
    "univ4_fluid_bot": "univ4_fluid_bot", "oracle_rebase_bot": "oracle_rebase_bot", "stablecoin_depeg_bot": "stablecoin_depeg_bot",
    "sol_jito_bot": "sol_jito_bot", "meme_jito_bot": "meme_jito_bot", "pga_gas_optimizer": "pga_gas_optimizer",
    "hypercore_evm_arb": "hypercore_evm_arb",
})
STAGE1_ADVISORY_ONLY: FrozenSet[str] = frozenset({"pga_gas_optimizer", "hypercore_evm_arb"})
STAGE2_SLEEVES: Mapping[str, str] = MappingProxyType({
    "stack_core": "STACK_OMNI_ALL_PILLARS", "hip3_xyz": "STACK_OMNI_ALL_PILLARS", "carry_sameday": "NATIVE_CARRY_ALO_MAKER",
    "fade_forward": "XYZ_WEEKEND_GAP_FADE_FILTERED"})
STAGE3_BOOKS: Mapping[str, str] = MappingProxyType({
    "funding_dispersion": "XARB_DELTA_NEUTRAL", "basis_arb": "SPOT_PERP_BASIS_CARRY_DN", "sor_hedge": "strategies.cross_venue_arb"})
CEX_REFERENCE_ONLY_VENUES: FrozenSet[str] = frozenset({"coinbase", "coinbase_adv", "coinbase_advanced"})
STAGE4_EAS: FrozenSet[str] = frozenset({"GoldSAR", "SessionROC", "TripleSwap"})
MT5_GOLD_SYMBOL = "XAUUSD"
MT5_FX_MAJORS: FrozenSet[str] = frozenset({"EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "USDCAD", "NZDUSD"})
STAGE5_STRUCTURES: Mapping[str, str] = MappingProxyType({
    "VRP_STRADDLE": "BVOL_VRP_SHORT_STRADDLE_HEDGED", "SKEW": "strategies.options_vol_surface",
    "TAIL_HEDGE": "BUBLOO_CLUSTER_AND_TAIL_PUTS"})
STAGE6_STRUCTURES: FrozenSet[str] = frozenset({"DUTCH_BOOK", "WEATHER_EDGE", "MODEL_EDGE"})
STAGE7_STRATEGIES: Mapping[str, str] = MappingProxyType({
    "YIELD": "strategies.peg_and_yield_arb", "ERC4626": "strategies.peg_and_yield_arb",
    "CLMM_REBALANCE": "strategies.clmm_active_lp_engine", "HF_DELEVERAGE": "strategies.peg_and_yield_arb"})
STAGE7_REDUCTION_ONLY: FrozenSet[str] = frozenset({"HF_DELEVERAGE"})
DEFAULT_STAGE_NOTIONAL_CAPS_USD: Mapping[int, Decimal] = MappingProxyType({s: Decimal(500) for s in STAGE_NAMES})

CERT_PASS_VERDICTS: FrozenSet[str] = frozenset({"CERTIFIED_INSTITUTIONAL", "CERTIFIED_PILOT"})
CERT_MIN_DSR = Decimal("0.90")          # GROUND_TRUTH section 5 PORTFOLIO_GATES
CERT_MIN_PSR = Decimal("0.95")
CERT_MAX_PBO = Decimal("0.25")          # the certifier's own "unproven" line (benchmark_certifier pillar 7)

ACTIONS_OPEN, ACTIONS_REDUCE = ("OPEN",), ("REDUCE", "FLATTEN")

# ============================================================================================ numbers and labels
_EXACT = Context(prec=80, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, DivisionByZero, Overflow, Inexact, Rounded])
_RATIO = Context(prec=50, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, DivisionByZero, Overflow])
_BP = Decimal(10000)
_BP_Q = Decimal("0.0001")
_USD_MAX_DP = 8
_MAX_INT = 10 ** 18
_MAX_EPOCH_MS = 253_402_300_799_999
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_NUM_RE = re.compile(r" {0,8}[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})? {0,8}")
_SIG_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
_STRATEGY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}")
_TAG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}")
_VENUE_RE = re.compile(r"[a-z][a-z0-9_]{0,23}")
_SYMBOL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,35}")
_NATIVE_HL_RE = re.compile(r"k?[A-Z0-9]{1,24}")
_HIP3_RE = re.compile(r"([a-z][a-z0-9]{0,7}):([A-Za-z0-9]{1,24})")
_MARKET_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,30}")
_QUOTE_SUFFIX_RE = re.compile(r"(?:[-/_]?(?:USDT|USDC|USDE|FDUSD|USD))(?:[-_]?(?:SWAP|PERP))?$")
_TAG_NORM_RE = re.compile(r"[\s-]+")
_HEX64_RE = re.compile(r"[0-9a-f]{64}")
_TESTNET_RE = re.compile(r"(?i)testnet|demo|sandbox|paper|devnet|sepolia|goerli|holesky|fuji|mumbai|amoy")
_TESTNET_FLAG_KEYS: FrozenSet[str] = frozenset({
    "testnet", "is_testnet", "demo", "is_demo", "paper", "is_paper", "sandbox", "is_sandbox", "devnet", "is_devnet"})
_ENDPOINT_KEYS: FrozenSet[str] = frozenset({
    "env", "environment", "url", "endpoint", "base_url", "api_url", "rpc_url", "ws_url", "host", "relay_url"})
_DRIFT_RE = re.compile(r"(?i)drift")
# Three-plane isolation: APEX never reads or carries an individual customer's order (AGENTS.md, Intafaced boundary).
_CUSTOMER_KEY_RE = re.compile(r"(?i)customer|end_?user|intafaced|copy_?trader|referr|kyc|builder_fee_address")
_CUSTOMER_EXACT_KEYS: FrozenSet[str] = frozenset({
    "user_id", "user_order_id", "trader_id", "client_account", "client_account_id", "order_owner", "account_holder",
    "beneficiary", "sub_account_of", "on_behalf_of"})
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_DERIBIT_RE = re.compile(r"(BTC|ETH)-([1-9]|[12][0-9]|3[01])(" + "|".join(_MONTHS) + r")([0-9]{2})-([1-9][0-9]{0,6})-(C|P)")
_SCAN_MAX_DEPTH = 12
_TESTNET_SCAN_KEYS: FrozenSet[str] = _ENDPOINT_KEYS | {"venue", "symbol", "instrument", "chain", "market"}   # built once, not per key
_WALK_LEAF_TYPES: FrozenSet[type] = frozenset({str, int, bool, float, type(None), Decimal})   # never a Mapping, list or tuple
_WALK_SEQ_TYPES: FrozenSet[type] = frozenset({list, tuple})


class EnvelopeRefusal(ValueError):
    """A candidate refused fail closed, with a machine-readable code (the same spirit as the dispatcher's DispatchRefusal)."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def _clean(value: Any, limit: int = 120) -> str:
    txt = value if isinstance(value, str) else type(value).__name__
    return "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in txt)[:limit]


def _dec(value: Any, name: str, *, lo: Optional[Decimal] = None, hi: Optional[Decimal] = None, positive: bool = False,
         max_dp: Optional[int] = None) -> Decimal:
    """Exact Decimal from a Decimal, int or plain decimal string. float, bool, NaN, Infinity and out-of-range values are refused."""
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (int, str, Decimal)):
        raise EnvelopeRefusal("INVALID_NUMBER", f"{name}: {type(value).__name__} refused (Decimal, int or decimal string only)")
    if isinstance(value, str):
        if len(value) > 64 or not _NUM_RE.fullmatch(value):
            raise EnvelopeRefusal("INVALID_NUMBER", f"{name}: not a plain decimal string")
        d = Decimal(value.strip(" "))
    elif isinstance(value, int):
        if abs(value) > _MAX_INT:
            raise EnvelopeRefusal("INVALID_NUMBER", f"{name}: out of range")
        d = Decimal(value)
    else:
        d = value
    if not d.is_finite():
        raise EnvelopeRefusal("INVALID_NUMBER", f"{name}: NaN/Infinity refused")
    if d.is_zero():
        d = Decimal(0)
    elif d.adjusted() > 18 or int(d.as_tuple().exponent) < -18:
        raise EnvelopeRefusal("INVALID_NUMBER", f"{name}: out of range")
    if positive and d <= 0:
        raise EnvelopeRefusal("NON_POSITIVE_VALUE", f"{name} must be > 0")
    if lo is not None and d < lo:
        raise EnvelopeRefusal("VALUE_OUT_OF_RANGE", f"{name} below {lo}")
    if hi is not None and d > hi:
        raise EnvelopeRefusal("VALUE_OUT_OF_RANGE", f"{name} above {hi}")
    if max_dp is not None and _dp(d) > max_dp:
        raise EnvelopeRefusal("INVALID_NUMBER", f"{name}: more than {max_dp} decimal places")
    return d


def _dp(d: Decimal) -> int:
    return max(0, -int(d.as_tuple().exponent))


def _s(d: Decimal) -> str:
    return format(d, "f")


def _ms(value: Any, name: str) -> int:
    if type(value) is not int or value <= 0 or value > _MAX_EPOCH_MS:
        raise EnvelopeRefusal("INVALID_TIMESTAMP", f"{name} must be epoch milliseconds (int)")
    return value


def _label(value: Any, name: str, regex: "re.Pattern[str]") -> str:
    if not isinstance(value, str) or not regex.fullmatch(value):
        raise EnvelopeRefusal("MALFORMED_CANDIDATE", f"{name} invalid")
    return value


def _dsum(values: Iterable[Decimal]) -> Decimal:
    total = Decimal(0)
    for v in values:
        total = _EXACT.add(total, v)
    return total


def _ratio(num: Decimal, den: Decimal) -> Decimal:
    return _RATIO.divide(num, den)


def _bps(num: Decimal, den: Decimal) -> Decimal:
    edge = _RATIO.multiply(_ratio(num, den), _BP).quantize(_BP_Q, rounding=ROUND_HALF_EVEN, context=_RATIO)
    if abs(edge) > MAX_EDGE_BPS:
        raise EnvelopeRefusal("EDGE_OUT_OF_RANGE", f"{edge} bp is not a believable edge")
    return edge


def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def _sha_obj(obj: Any) -> str:
    return hashlib.sha256(_canon(obj)).hexdigest()


def base_asset(symbol: str) -> str:
    """Canonical base asset (mirror of the dispatcher's): HIP-3 dex and quote suffixes removed, kPEPE / 1000PEPE folded."""
    s = symbol.split(":", 1)[1] if ":" in symbol else symbol
    s = re.sub(r"^k(?=[A-Z])", "", s).upper()
    s = s.split("/", 1)[0] if "/" in s and not _QUOTE_SUFFIX_RE.search(s) else s
    s = _QUOTE_SUFFIX_RE.sub("", s)
    return re.sub(r"^(?:1000000|1000)(?=[A-Z])", "", s)


# ============================================================================================ recursive guards (pure)
def _walk(obj: Any, depth: int = 0) -> Iterable[Tuple[Optional[str], Any]]:
    """Every (key, value) pair in a nested mapping / list structure; list items come with key None."""
    if depth > _SCAN_MAX_DEPTH:
        raise EnvelopeRefusal("MALFORMED_CANDIDATE", "candidate nested too deeply")
    # Hot path (Wave 61 A4): exact builtin types are classified by type() before the typing.Mapping isinstance check, and a scalar
    # leaf is not descended into unless that descent would hit the depth bound (which must still raise). Same pairs, same order,
    # same refusals as the plain recursive walk (tests/test_wave61_a4_latency_bench.py holds the original as a reference).
    t = type(obj)
    if t is dict or (t not in _WALK_SEQ_TYPES and t not in _WALK_LEAF_TYPES and isinstance(obj, Mapping)):
        deeper = depth + 1
        bound = deeper > _SCAN_MAX_DEPTH
        for k, v in obj.items():
            yield (k if isinstance(k, str) else None), v
            if bound or type(v) not in _WALK_LEAF_TYPES:
                yield from _walk(v, deeper)
    elif t in _WALK_SEQ_TYPES or (t not in _WALK_LEAF_TYPES and isinstance(obj, (list, tuple))):
        deeper = depth + 1
        bound = deeper > _SCAN_MAX_DEPTH
        for v in obj:
            yield None, v
            if bound or type(v) not in _WALK_LEAF_TYPES:
                yield from _walk(v, deeper)


def _names_drift(obj: Any) -> bool:
    for k, v in _walk(obj):
        if (k is not None and _DRIFT_RE.search(k)) or (isinstance(v, str) and _DRIFT_RE.search(v)):
            return True
    return False


def refuse_drift(obj: Any) -> None:
    """Hard Line 5 venue block: any key or string naming Drift (route, venue, symbol, protocol, lender, tag) is refused."""
    if _names_drift(obj):
        raise EnvelopeRefusal("DRIFT_HARD_BLOCK", "Drift is permanently refused on every rail")


def refuse_customer_fields(obj: Any) -> None:
    """Three-plane isolation: no customer / end-user / Intafaced order field may ride into an APEX envelope."""
    for k, v in _walk(obj):
        if k is not None and (_CUSTOMER_KEY_RE.search(k) or k.lower() in _CUSTOMER_EXACT_KEYS):
            raise EnvelopeRefusal("CUSTOMER_ORDER_ISOLATION_BLOCK", f"field {_clean(k, 40)} belongs to a customer plane")
        if k in ("venue", "route", "source_venue") and isinstance(v, str) and "intafaced" in v.lower():
            raise EnvelopeRefusal("CUSTOMER_ORDER_ISOLATION_BLOCK", "Intafaced order flow never enters APEX")


def refuse_testnet_markers(obj: Any) -> None:
    """Mainnet-only (dispatcher mirror, applied at every depth): network / market_tier must say MAINNET, every testnet-style flag must
    be the bool False, and no venue, symbol or endpoint string may name a testnet, demo, paper, sandbox or devnet."""
    for k, v in _walk(obj):
        if k is None:
            continue
        kl = k.lower()
        if kl in ("network", "market_tier") and v != NETWORK_MAINNET:
            raise EnvelopeRefusal("TESTNET_TARGET_REFUSED", f"{_clean(k, 32)} must be {NETWORK_MAINNET}")
        if kl in _TESTNET_FLAG_KEYS and v is not False:
            raise EnvelopeRefusal("TESTNET_TARGET_REFUSED", f"{_clean(k, 32)} flag set")
        if kl in _TESTNET_SCAN_KEYS and isinstance(v, str) \
                and _TESTNET_RE.search(v):
            raise EnvelopeRefusal("TESTNET_TARGET_REFUSED", f"{_clean(k, 32)} names a test environment")


def _name_stems(name: str) -> Set[str]:
    start = name.strip().lower()
    seen = {start, start.replace("-", "_")}
    frontier = list(seen)
    while frontier:
        cur = frontier.pop()
        for prefix in ("apex.", "throne.strategies.", "strategies."):
            if cur.startswith(prefix) and len(cur) > len(prefix) and cur[len(prefix):] not in seen:
                seen.add(cur[len(prefix):])
                frontier.append(cur[len(prefix):])
    return seen


_RETIRED_SQUASHED: FrozenSet[str] = frozenset(re.sub(r"[^a-z0-9]", "", n) for n in PERMANENTLY_RETIRED_LOSERS)


def is_retired_loser(name: Any) -> bool:
    """The dispatcher's rule, plus a punctuation-blind match so an EA name such as 'GoldSAR' is caught as gold_sar."""
    if not isinstance(name, str) or not name.strip():
        return False
    for stem in _name_stems(name):
        if any(c in PERMANENTLY_RETIRED_LOSERS for c in (stem, "strategies." + stem, "throne.strategies." + stem)):
            return True
        if re.sub(r"[^a-z0-9]", "", stem) in _RETIRED_SQUASHED:
            return True
    return False


# ============================================================================================ proof certificate (pure)
def _stat(value: Any, name: str) -> Decimal:
    """A research statistic from a certificate (the certifier stores floats there) read as an exact Decimal of its repr."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise EnvelopeRefusal("CERT_FIELD_INVALID", name)
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        raise EnvelopeRefusal("CERT_FIELD_INVALID", name) from None
    if not d.is_finite():
        raise EnvelopeRefusal("CERT_FIELD_INVALID", f"{name} not finite")
    return d


def _utc_ms(ts: Any) -> int:
    if not isinstance(ts, str):
        raise EnvelopeRefusal("CERT_FIELD_INVALID", "certified_at_utc")
    if type(ts) is str:                           # a pure function of the text: parsed once (strptime is ~15 us), refusals not cached
        return _utc_ms_cached(ts)
    return _utc_ms_parse(ts)


def _utc_ms_parse(ts: str) -> int:
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ"):
        try:
            dt = datetime.strptime(ts, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        delta = dt - _EPOCH
        return delta.days * 86_400_000 + delta.seconds * 1000 + delta.microseconds // 1000
    raise EnvelopeRefusal("CERT_FIELD_INVALID", "certified_at_utc is not ISO-8601 UTC (Z)")


_utc_ms_cached = functools.lru_cache(maxsize=1024)(_utc_ms_parse)


def _pillar(cert: Mapping[str, Any], pillar_id: str) -> Mapping[str, Any]:
    pillars = cert.get("pillar_scores")
    if not isinstance(pillars, (list, tuple)):
        raise EnvelopeRefusal("CERT_FIELD_INVALID", "pillar_scores")
    hits = [p for p in pillars if isinstance(p, Mapping) and p.get("pillar_id") == pillar_id]
    if len(hits) != 1 or not isinstance(hits[0].get("metrics"), Mapping):
        raise EnvelopeRefusal("CERT_PILLAR_MISSING", pillar_id)
    if hits[0].get("hard_fail") is not False:
        raise EnvelopeRefusal("CERT_PILLAR_FAILED", pillar_id)
    return hits[0]


def verify_proof_certificate(cert: Any, *, strategy_ids: Sequence[str], as_of_ms: int) -> Dict[str, Any]:
    """The proof-gate receipt for a benchmark certificate, or EnvelopeRefusal naming the first bar it misses. Pure."""
    if not isinstance(cert, Mapping):
        raise EnvelopeRefusal("CERT_MISSING", "no certificate mapping")
    ok, why = verify_certificate_integrity(dict(cert))
    if not ok:
        raise EnvelopeRefusal("CERT_SEAL_INVALID", _clean(why))
    if cert.get("schema_version") != CERTIFICATION_SCHEMA_VERSION:
        raise EnvelopeRefusal("CERT_SCHEMA_MISMATCH", _clean(cert.get("schema_version")))
    if cert.get("strategy_id") not in set(strategy_ids):
        raise EnvelopeRefusal("CERT_STRATEGY_MISMATCH", f"{_clean(cert.get('strategy_id'))} certifies another strategy")
    if cert.get("verdict") not in CERT_PASS_VERDICTS:
        raise EnvelopeRefusal("CERT_VERDICT_NOT_CERTIFIED", _clean(cert.get("verdict")))
    if cert.get("hard_fail_reasons") not in ([], ()):
        raise EnvelopeRefusal("CERT_HARD_FAIL", "hard_fail_reasons not empty")
    issued = _utc_ms(cert.get("certified_at_utc"))
    if issued > as_of_ms:
        raise EnvelopeRefusal("CERT_FROM_THE_FUTURE", f"issued {issued} > as_of {as_of_ms}")
    dsr, psr = _stat(cert.get("dsr"), "dsr"), _stat(cert.get("psr"), "psr")
    if cert.get("pbo") is None:
        raise EnvelopeRefusal("CERT_PBO_MISSING", "PBO (CSCV) is required")
    pbo = _stat(cert.get("pbo"), "pbo")
    if not dsr > CERT_MIN_DSR:
        raise EnvelopeRefusal("CERT_DSR_BELOW_GATE", f"DSR {dsr} <= {CERT_MIN_DSR}")
    if not psr > CERT_MIN_PSR:
        raise EnvelopeRefusal("CERT_PSR_BELOW_GATE", f"PSR {psr} <= {CERT_MIN_PSR}")
    if not Decimal(0) <= pbo <= CERT_MAX_PBO:
        raise EnvelopeRefusal("CERT_PBO_ABOVE_GATE", f"PBO {pbo} > {CERT_MAX_PBO}")
    p7 = _pillar(cert, "dsr_pbo_discipline")["metrics"]
    if p7.get("purged_cv_embargo_verified") is not True:
        raise EnvelopeRefusal("CERT_WALK_FORWARD_UNVERIFIED", "purged walk-forward CV with embargo not verified")
    p1 = _pillar(cert, "causal_integrity")["metrics"]
    if p1.get("lookahead_shuffle_passed") is not True or p1.get("future_perturbation_passed") is not True:
        raise EnvelopeRefusal("CERT_CAUSALITY_UNVERIFIED", "lookahead shuffle / future perturbation not passed")
    return {"certificate_sha256": cert["certificate_sha256"], "strategy_id": cert["strategy_id"], "verdict": cert["verdict"],
            "dsr": _s(dsr), "psr": _s(psr), "pbo": _s(pbo), "walk_forward_verified": True, "certified_at_ms": issued}


# ============================================================================================ legs
def _slippage(raw: Mapping[str, Any], tag: str) -> Dict[str, str]:
    exp = _dec(raw.get("expected_slippage_bps", 0), f"{tag} expected_slippage_bps", lo=Decimal(0), hi=_BP)
    mx = _dec(raw.get("max_slippage_bps", DEFAULT_MAX_SLIPPAGE_BPS), f"{tag} max_slippage_bps", lo=Decimal(0), hi=_BP)
    if exp > mx:
        raise EnvelopeRefusal("SLIPPAGE_ABOVE_LIMIT", f"{tag}: expected {exp} bp > limit {mx} bp")
    return {"expected_slippage_bps": _s(exp), "max_slippage_bps": _s(mx)}


def _raw_legs(candidate: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    raw = candidate.get("legs")
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)) or not 1 <= len(raw) <= MAX_LEGS:
        raise EnvelopeRefusal("MALFORMED_CANDIDATE", f"legs must be a list of 1..{MAX_LEGS} mappings")
    if not all(isinstance(r, Mapping) for r in raw):
        raise EnvelopeRefusal("MALFORMED_CANDIDATE", "every leg must be a mapping")
    tags = [_label(r.get("leg", f"L{i}"), "leg", _TAG_RE) for i, r in enumerate(raw, start=1)]
    if len(set(tags)) != len(tags):
        raise EnvelopeRefusal("MALFORMED_CANDIDATE", "duplicate leg tag")
    return [dict(r, leg=t) for r, t in zip(raw, tags)]


def _base_leg(raw: Mapping[str, Any], rail: str, venue: str, symbol: str, market_type: str) -> Dict[str, Any]:
    tag = raw["leg"]
    if venue not in RAIL_VENUES[rail]:
        if rail == RAIL_CEX and venue in CEX_REFERENCE_ONLY_VENUES:
            raise EnvelopeRefusal("VENUE_NOT_DISPATCHABLE", f"{tag}: {venue} is a reference venue; the CEX rail routes binance, "
                                                            "bybit and okx")
        raise EnvelopeRefusal("VENUE_NOT_ON_RAIL", f"{tag}: {_clean(venue)} is not a {rail} venue")
    side = raw.get("side")
    if side not in ("BUY", "SELL"):
        raise EnvelopeRefusal("MALFORMED_CANDIDATE", f"{tag}: side must be BUY or SELL")
    if market_type not in MARKET_TYPES:
        raise EnvelopeRefusal("MALFORMED_CANDIDATE", f"{tag}: market_type {_clean(market_type)}")
    out: Dict[str, Any] = {"leg": tag, "rail_id": rail, "venue": venue, "symbol": _label(symbol, f"{tag} symbol", _SYMBOL_RE),
                           "side": side, "market_type": market_type}
    out.update(_slippage(raw, tag))
    return out


def _notional(raw: Mapping[str, Any], tag: str) -> Decimal:
    return _dec(raw.get("notional_usd"), f"{tag} notional_usd", positive=True, hi=MAX_LEG_NOTIONAL_USD, max_dp=_USD_MAX_DP)


def _protective_stop(leg: Dict[str, Any], raw: Mapping[str, Any], *, mt5: bool = False) -> None:
    """Stop on the losing side of the entry (and of the limit), within STOP_MAX_DIST; the limit inside PRICE_BAND of the entry."""
    tag, side = leg["leg"], leg["side"]
    entry = _dec(raw.get("entry_price"), f"{tag} entry_price", positive=True, hi=MAX_LEG_NOTIONAL_USD)
    stop_raw = raw.get("stop_loss" if mt5 else "stop_price")
    if stop_raw is None:
        raise EnvelopeRefusal("MT5_PROTECTIVE_SL_REQUIRED" if mt5 else "PROTECTIVE_STOP_REQUIRED", tag)
    stop = _dec(stop_raw, f"{tag} stop", positive=True, hi=MAX_LEG_NOTIONAL_USD)
    limit = None if raw.get("limit_price") is None else _dec(raw.get("limit_price"), f"{tag} limit_price", positive=True,
                                                             hi=MAX_LEG_NOTIONAL_USD)
    wrong = (side == "BUY" and not stop < entry) or (side == "SELL" and not stop > entry)
    if limit is not None:
        wrong = wrong or (side == "BUY" and not stop < limit) or (side == "SELL" and not stop > limit)
    if wrong:
        raise EnvelopeRefusal("MT5_SL_TP_INVERTED" if mt5 else "PROTECTIVE_STOP_WRONG_SIDE", f"{tag}: {side} stop {stop} vs "
                                                                                          f"entry {entry}")
    if _ratio(abs(_EXACT.subtract(stop, entry)), entry) > STOP_MAX_DIST:
        raise EnvelopeRefusal("PROTECTIVE_STOP_TOO_FAR", f"{tag}: stop more than {STOP_MAX_DIST} from entry")
    if limit is not None and _ratio(abs(_EXACT.subtract(limit, entry)), entry) > PRICE_BAND:
        raise EnvelopeRefusal("LIMIT_OUTSIDE_PRICE_BAND", f"{tag}: limit more than {PRICE_BAND} from entry")
    leg["stop_price"] = _s(stop)
    leg["entry_price"] = _s(entry)
    if limit is not None:
        leg["limit_price"] = _s(limit)


# ============================================================================================ envelope assembly
def _action(candidate: Mapping[str, Any]) -> str:
    action = candidate.get("action", "OPEN")
    if action not in ACTIONS_OPEN + ACTIONS_REDUCE:
        raise EnvelopeRefusal("MALFORMED_CANDIDATE", "action must be OPEN, REDUCE or FLATTEN (HALT goes straight to the dispatcher)")
    return action


def _preflight(candidate: Any, stage: int) -> Mapping[str, Any]:
    if not isinstance(candidate, Mapping):
        raise EnvelopeRefusal("MALFORMED_CANDIDATE", f"stage {stage} candidate must be a mapping")
    refuse_testnet_markers(candidate)
    refuse_drift(candidate)
    if "proof_gate_passed" in candidate and candidate.get("proof_gate_passed") is not False:
        raise EnvelopeRefusal("PROOF_GATE_UNCERTIFIED", "proof_gate_passed is derived from a verified certificate, never supplied")
    return candidate


def _tactic_tags(candidate: Mapping[str, Any]) -> List[str]:
    tags = candidate.get("tactic_tags", ())
    if isinstance(tags, (str, bytes)) or not isinstance(tags, (list, tuple)) or not all(isinstance(t, str) for t in tags):
        raise EnvelopeRefusal("MALFORMED_CANDIDATE", "tactic_tags must be a list of strings")
    norm = sorted({_TAG_NORM_RE.sub("_", t.strip().lower()) for t in tags})
    if any(not t for t in norm):
        raise EnvelopeRefusal("MALFORMED_CANDIDATE", "blank tactic tag")
    bad = sorted(set(norm) & FORBIDDEN_TACTIC_TAGS)
    if bad:
        raise EnvelopeRefusal("FORBIDDEN_TACTIC_REFUSED", ",".join(bad))
    return norm


def _finish(stage: int, strategy_id: str, source: str, candidate: Mapping[str, Any], action: str, legs: List[Dict[str, Any]],
            notionals: Sequence[Decimal], edge: Decimal, as_of_ms: int, certificate: Optional[Mapping[str, Any]],
            extra: Mapping[str, Any], *, edge_waived: bool = False) -> Dict[str, Any]:
    """Common tail of every builder: proof gate, caps, quote clock, deterministic id and SHA-256 seal."""
    as_of = _ms(as_of_ms, "as_of_ms")
    priority, family, linked, rails, kind = TARGET_CATALOG[strategy_id]
    reduction = action in ACTIONS_REDUCE
    for lg in legs:
        if lg["rail_id"] not in rails:
            raise EnvelopeRefusal("RAIL_NOT_ALLOWED_FOR_STRATEGY", f"{lg['leg']}: {lg['rail_id']} not in {rails}")
    receipt: Optional[Dict[str, Any]] = None
    proof_error: Optional[str] = None
    if certificate is not None:
        try:
            receipt = verify_proof_certificate(certificate, strategy_ids=(strategy_id, source), as_of_ms=as_of)
        except EnvelopeRefusal as exc:
            proof_error = exc.code
    else:
        proof_error = "CERT_MISSING"
    quote_ms: Optional[int] = None
    if candidate.get("quote_recv_ms") is not None:
        quote_ms = _ms(candidate.get("quote_recv_ms"), "quote_recv_ms")
    elif not reduction:
        raise EnvelopeRefusal("QUOTE_CLOCK_REQUIRED", "an opening names the receive time of the quotes it priced against")
    biggest = max(notionals)
    cap = biggest if candidate.get("max_notional_usd") is None else _dec(
        candidate.get("max_notional_usd"), "max_notional_usd", positive=True, hi=MAX_LEG_NOTIONAL_USD, max_dp=_USD_MAX_DP)
    env: Dict[str, Any] = {
        "schema": ENVELOPE_SCHEMA, "module": MODULE_ID, "dispatcher_schema": DISPATCHER_SCHEMA,
        "stage": stage, "stage_name": STAGE_NAMES[stage], "strategy_id": strategy_id, "source_strategy": source,
        "family_ref": family, "linked_families": list(linked), "kind": kind, "priority": priority,
        "action": action, "is_reduction": reduction, "cycle": as_of, "as_of_ms": as_of, "quote_recv_ms": quote_ms,
        "network": NETWORK_MAINNET, "market_tier": NETWORK_MAINNET, "testnet": False,
        "proof_gate_passed": receipt is not None, "proof_certificate_sha256": None if receipt is None else
        receipt["certificate_sha256"], "proof_receipt": receipt, "proof_gate_reason": "CERTIFIED" if receipt else proof_error,
        "expected_net_edge_bps": _s(Decimal(0) if reduction else edge), "edge_waived": bool(edge_waived and not reduction),
        "max_notional_usd": _s(cap), "gross_notional_usd": _s(_dsum(notionals)), "tactic_tags": _tactic_tags(candidate),
        "legs": legs, "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE,
    }
    env.update(extra)
    env["signal_id"] = f"s{stage}-" + _sha_obj({k: v for k, v in env.items() if k != "proof_receipt"})[:40]
    env["envelope_sha256"] = envelope_digest(env)
    return env


def envelope_digest(env: Mapping[str, Any]) -> str:
    """SHA-256 seal over every envelope key except the seal itself (canonical, sorted, NaN-free JSON)."""
    return _sha_obj({k: v for k, v in env.items() if k != "envelope_sha256"})


def _reduction_legs(raw_legs: List[Mapping[str, Any]], rail: str, default_venue: Optional[str], market_type: str,
                    *, symbol_of: Callable[[Mapping[str, Any]], Any]) -> Tuple[List[Dict[str, Any]], List[Decimal]]:
    legs: List[Dict[str, Any]] = []
    notionals: List[Decimal] = []
    for raw in raw_legs:
        venue = _label(raw.get("venue", default_venue), f"{raw['leg']} venue", _VENUE_RE)
        lg = _base_leg(raw, rail, venue, symbol_of(raw), raw.get("market_type", market_type))
        n = _notional(raw, raw["leg"])
        lg["notional_usd"] = _s(n)
        if raw.get("contracts") is not None:
            lg["contracts"] = _s(_dec(raw.get("contracts"), f"{raw['leg']} contracts", positive=True, hi=MAX_LEG_NOTIONAL_USD))
        legs.append(lg)
        notionals.append(n)
    return legs, notionals


# ============================================================================================ Stage 1: zero-capital MEV
def build_stage1_mev_envelope(candidate: Mapping[str, Any], *, as_of_ms: int,
                              certificate: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """A Stage 1 bot's bundle candidate -> MEV coordinator envelope (private channel, 8/8 gates, positive net after costs)."""
    c = _preflight(candidate, 1)
    action = _action(c)
    bot = _label(c.get("bot"), "bot", _VENUE_RE)
    if bot not in STAGE1_BOT_ROUTES:
        raise EnvelopeRefusal("UNKNOWN_STAGE1_BOT", bot)
    strategy_id = STAGE1_BOT_ROUTES[bot]
    chain = _label(c.get("chain"), "chain", _VENUE_RE)
    if chain not in BOT_CHAINS[strategy_id]:
        raise EnvelopeRefusal("CHAIN_NOT_ALLOWED", f"{bot} does not run on {chain}")
    raw_legs = _raw_legs(c)
    if action in ACTIONS_REDUCE:
        legs, notionals = _reduction_legs(raw_legs, RAIL_MEV, chain, "BUNDLE", symbol_of=lambda r: r.get("symbol"))
        return _finish(1, strategy_id, bot, c, action, legs, notionals, Decimal(0), as_of_ms, certificate,
                       {"chain": chain, "source_bot": bot})
    if bot in STAGE1_ADVISORY_ONLY:
        raise EnvelopeRefusal("ADVISORY_ONLY_BOT", f"{bot} is a read-only / advisory scanner and never opens")
    channel = c.get("channel")
    if channel == CHANNEL_PUBLIC_MEMPOOL:
        raise EnvelopeRefusal("PUBLIC_MEMPOOL_REFUSED", "public_mempool is never used")
    if channel not in CHAIN_CHANNELS[chain]:
        raise EnvelopeRefusal("PRIVATE_CHANNEL_REQUIRED", f"{_clean(channel)} is not a private channel for {chain}")
    gp, gb = c.get("safety_gates_passed"), c.get("safety_gates_blocked")
    if type(gp) is not int or type(gb) is not int or gp != REQUIRED_SAFETY_GATES or gb != 0:
        raise EnvelopeRefusal("SAFETY_GATES_INCOMPLETE", f"{REQUIRED_SAFETY_GATES}/{REQUIRED_SAFETY_GATES} passed, 0 blocked required")
    if c.get("onchain_atomic_revert_check") is not True:
        raise EnvelopeRefusal("ATOMIC_REVERT_CHECK_REQUIRED", "onchain_atomic_revert_check must be True")
    if c.get("frontruns_user_tx") is not False or c.get("pushes_oracle_source_price") is not False:
        raise EnvelopeRefusal("HARD_LINE_1_REFUSED", "frontruns_user_tx and pushes_oracle_source_price must be declared False")
    vector = c.get("vector")
    if vector is not None and vector not in FLASHLOAN_VECTORS:
        raise EnvelopeRefusal("VECTOR_MISMATCH", _clean(vector))
    gross = _dec(c.get("gross_profit_usd"), "gross_profit_usd", positive=True, hi=MAX_GROSS_PROFIT_USD)
    gas = _dec(c.get("gas_usd"), "gas_usd", lo=Decimal(0), hi=MAX_GROSS_PROFIT_USD)
    fee = _dec(c.get("flash_fee_usd"), "flash_fee_usd", lo=Decimal(0), hi=MAX_GROSS_PROFIT_USD)
    tip = _dec(c.get("builder_tip_usd"), "builder_tip_usd", lo=Decimal(0), hi=MAX_GROSS_PROFIT_USD)
    min_net = _dec(c.get("min_net_profit_usd", 0), "min_net_profit_usd", lo=Decimal(0), hi=MAX_GROSS_PROFIT_USD)
    lender = c.get("flash_lender")
    if lender is not None:
        lender = _label(lender, "flash_lender", _VENUE_RE)
        kamino = lender in KAMINO_IDENTIFIERS or "kamino" in lender or "klend" in lender
        if kamino and fee == 0 and c.get("flash_fee_verified") is not True:
            raise EnvelopeRefusal("KAMINO_ZERO_BP_UNVERIFIED", "a 0-fee Kamino flash borrow needs flash_fee_verified=True")
    net = _EXACT.subtract(_EXACT.subtract(_EXACT.subtract(gross, gas), fee), tip)
    if net <= min_net:
        raise EnvelopeRefusal("NON_POSITIVE_NET_PROFIT", f"net {net} USD <= {min_net}")
    legs: List[Dict[str, Any]] = []
    notionals: List[Decimal] = []
    for raw in raw_legs:
        venue = raw.get("venue", chain)
        if venue != chain:
            raise EnvelopeRefusal("CHAIN_LEG_MISMATCH", f"{raw['leg']}: {_clean(venue)} != {chain}")
        lg = _base_leg(raw, RAIL_MEV, chain, raw.get("symbol"), "BUNDLE")
        n = _notional(raw, raw["leg"])
        lg["notional_usd"] = _s(n)
        legs.append(lg)
        notionals.append(n)
    edge = _bps(net, max(notionals))
    extra: Dict[str, Any] = {
        "chain": chain, "channel": channel, "safety_gates_passed": gp, "safety_gates_blocked": gb,
        "onchain_atomic_revert_check": True, "frontruns_user_tx": False, "pushes_oracle_source_price": False,
        "gross_profit_usd": _s(gross), "gas_usd": _s(gas), "flash_fee_usd": _s(fee), "builder_tip_usd": _s(tip),
        "min_net_profit_usd": _s(min_net), "net_profit_usd": _s(net), "source_bot": bot}
    if vector is not None:
        extra["vector"] = vector
    if lender is not None:
        extra["flash_lender"] = lender
        extra["flash_fee_verified"] = c.get("flash_fee_verified") is True
    return _finish(1, strategy_id, bot, c, action, legs, notionals, edge, as_of_ms, certificate, extra)


# ============================================================================================ Stage 2: Hyperliquid universal
def build_stage2_hl_envelope(candidate: Mapping[str, Any], *, as_of_ms: int,
                             certificate: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """stack_core (native perps), HIP-3 xyz: perps, carry_sameday (ALO maker) and fade_forward (xyz weekend fade) -> HL envelopes."""
    c = _preflight(candidate, 2)
    action = _action(c)
    sleeve = c.get("sleeve")
    if sleeve not in STAGE2_SLEEVES:
        raise EnvelopeRefusal("UNKNOWN_STAGE2_SLEEVE", _clean(sleeve))
    strategy_id = STAGE2_SLEEVES[sleeve]
    raw_legs = _raw_legs(c)
    if action in ACTIONS_REDUCE:
        legs, notionals = _reduction_legs(raw_legs, RAIL_HL, "hyperliquid", "PERP", symbol_of=lambda r: r.get("symbol"))
        return _finish(2, strategy_id, sleeve, c, action, legs, notionals, Decimal(0), as_of_ms, certificate, {})
    legs = []
    notionals = []
    for raw in raw_legs:
        sym = _label(raw.get("symbol"), f"{raw['leg']} symbol", _SYMBOL_RE)
        hip3 = _HIP3_RE.fullmatch(sym)
        if sleeve == "stack_core" and not _NATIVE_HL_RE.fullmatch(sym):
            raise EnvelopeRefusal("NATIVE_PERP_REQUIRED", f"{raw['leg']}: stack_core trades native HL perps, not {sym}")
        if sleeve in ("hip3_xyz", "fade_forward") and (hip3 is None or hip3.group(1) != "xyz"):
            raise EnvelopeRefusal("HIP3_XYZ_REQUIRED", f"{raw['leg']}: {sleeve} trades xyz: markets only")
        if hip3 is not None and hip3.group(1) not in HIP3_DEXES:
            raise EnvelopeRefusal("HIP3_DEX_NOT_ALLOWED", f"{raw['leg']}: {sym}")
        lg = _base_leg(raw, RAIL_HL, "hyperliquid", sym, "PERP")
        n = _notional(raw, raw["leg"])
        lg["notional_usd"] = _s(n)
        _protective_stop(lg, raw)
        if sleeve == "carry_sameday":
            if raw.get("post_only") is not True or "limit_price" not in lg:
                raise EnvelopeRefusal("POST_ONLY_REQUIRED", f"{raw['leg']}: the same-day carry maker posts ALO with a limit_price")
            lg["post_only"] = True
        legs.append(lg)
        notionals.append(n)
    extra: Dict[str, Any] = {}
    if sleeve == "carry_sameday":
        hold = c.get("max_hold_s")
        if type(hold) is not int or not 0 < hold <= CARRY_MAX_HOLD_S:
            raise EnvelopeRefusal("CARRY_HOLD_UNBOUNDED", f"max_hold_s must be an int in (0, {CARRY_MAX_HOLD_S}]")
        extra["max_hold_s"] = hold
    if sleeve == "fade_forward":
        book = _dec(c.get("book_capital_usd"), "book_capital_usd", positive=True, hi=MAX_LEG_NOTIONAL_USD)
        limit = _EXACT.multiply(book, WEEKEND_FADE_STEP1_CAP_FRAC)
        if _dsum(notionals) > limit:
            raise EnvelopeRefusal("WEEKEND_FADE_STEP1_CAP_EXCEEDED", f"{_dsum(notionals)} USD > 25% of book {book}")
        extra["book_capital_usd"] = _s(book)
    edge = _dec(c.get("expected_net_edge_bps"), "expected_net_edge_bps", lo=-MAX_EDGE_BPS, hi=MAX_EDGE_BPS)
    return _finish(2, strategy_id, sleeve, c, action, legs, notionals, edge, as_of_ms, certificate, extra)


# ============================================================================================ Stage 3: cross-venue CEX
def build_stage3_cex_envelope(candidate: Mapping[str, Any], *, as_of_ms: int,
                              certificate: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Funding dispersion (HL perp vs CEX perp), basis arb (CEX spot long + HL perp short) and APEX's own SOR hedge intents."""
    c = _preflight(candidate, 3)
    refuse_customer_fields(c)
    action = _action(c)
    book = c.get("book")
    if book not in STAGE3_BOOKS:
        raise EnvelopeRefusal("UNKNOWN_STAGE3_BOOK", _clean(book))
    strategy_id = STAGE3_BOOKS[book]
    raw_legs = _raw_legs(c)
    legs = []
    notionals = []
    for raw in raw_legs:
        venue = _label(raw.get("venue"), f"{raw['leg']} venue", _VENUE_RE)
        rail = RAIL_HL if venue == "hyperliquid" else RAIL_CEX
        market_type = raw.get("market_type", "PERP")
        if market_type not in ("PERP", "SPOT"):
            raise EnvelopeRefusal("MALFORMED_CANDIDATE", f"{raw['leg']}: market_type must be PERP or SPOT")
        lg = _base_leg(raw, rail, venue, raw.get("symbol"), market_type)
        n = _notional(raw, raw["leg"])
        lg["notional_usd"] = _s(n)
        if action not in ACTIONS_REDUCE:
            _protective_stop(lg, raw)
        legs.append(lg)
        notionals.append(n)
    if action in ACTIONS_REDUCE:
        return _finish(3, strategy_id, book, c, action, legs, notionals, Decimal(0), as_of_ms, certificate,
                       {"intafaced_plane": "ISOLATED_NO_CUSTOMER_FIELDS"})
    if book in ("funding_dispersion", "basis_arb"):
        if len(legs) != 2:
            raise EnvelopeRefusal("PAIR_REQUIRES_TWO_LEGS", f"{len(legs)} legs")
        buys = [lg for lg in legs if lg["side"] == "BUY"]
        sells = [lg for lg in legs if lg["side"] == "SELL"]
        if len(buys) != 1 or len(sells) != 1:
            raise EnvelopeRefusal("PAIR_SIDES_MUST_OPPOSE", "one BUY leg and one SELL leg")
        buy, sell = buys[0], sells[0]
        if not base_asset(buy["symbol"]) or base_asset(buy["symbol"]) != base_asset(sell["symbol"]):
            raise EnvelopeRefusal("PAIR_BASE_MISMATCH", f"{buy['symbol']} vs {sell['symbol']}")
        if Decimal(buy["notional_usd"]) != Decimal(sell["notional_usd"]):
            raise EnvelopeRefusal("DELTA_NOT_BALANCED", "BUY and SELL notional must match (delta $0)")
        if book == "basis_arb":
            ok = (buy["rail_id"] == RAIL_CEX and buy["market_type"] == "SPOT" and sell["rail_id"] == RAIL_HL
                  and sell["market_type"] == "PERP")
        else:
            ok = {buy["rail_id"], sell["rail_id"]} == {RAIL_HL, RAIL_CEX} and buy["market_type"] == sell["market_type"] == "PERP"
        if not ok:
            raise EnvelopeRefusal("PAIR_SHAPE_INVALID", f"{book}: wrong rails / market types")
    elif any(lg["rail_id"] != RAIL_CEX for lg in legs):
        raise EnvelopeRefusal("RAIL_NOT_ALLOWED_FOR_STRATEGY", "SOR hedge intents route on the CEX rail only")
    edge = _dec(c.get("expected_net_edge_bps"), "expected_net_edge_bps", lo=-MAX_EDGE_BPS, hi=MAX_EDGE_BPS)
    return _finish(3, strategy_id, book, c, action, legs, notionals, edge, as_of_ms, certificate,
                   {"intafaced_plane": "ISOLATED_NO_CUSTOMER_FIELDS"})


# ============================================================================================ Stage 4: MT5 gold & FX
def build_stage4_mt5_envelope(candidate: Mapping[str, Any], *, as_of_ms: int,
                              certificate: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """IC Markets MT5 EA signal (GoldSAR / SessionROC / TripleSwap) on XAUUSD or an FX major, with server-side SL and TP."""
    c = _preflight(candidate, 4)
    action = _action(c)
    ea = c.get("ea")
    if ea not in STAGE4_EAS:
        raise EnvelopeRefusal("UNKNOWN_STAGE4_EA", _clean(ea))
    symbol = c.get("symbol")
    if symbol != MT5_GOLD_SYMBOL and symbol not in MT5_FX_MAJORS:
        raise EnvelopeRefusal("MT5_SYMBOL_NOT_ALLOWED", f"{_clean(symbol)}: XAUUSD or an FX major")
    if ea == "GoldSAR" and symbol != MT5_GOLD_SYMBOL:
        raise EnvelopeRefusal("MT5_SYMBOL_NOT_ALLOWED", "GoldSAR trades XAUUSD only")
    strategy_id = "GOLD_PAXG_TREND_CARRY" if symbol == MT5_GOLD_SYMBOL else "strategies.mt5_macro_fx_commodities_engine"
    raw = dict(c, leg=_label(c.get("leg", "mt5"), "leg", _TAG_RE))
    lg = _base_leg(raw, RAIL_MT5, "icmarkets", symbol, "CFD")
    n = _notional(raw, lg["leg"])
    lg["notional_usd"] = _s(n)
    if action in ACTIONS_REDUCE:
        return _finish(4, strategy_id, ea, c, action, [lg], [n], Decimal(0), as_of_ms, certificate, {"ea": ea})
    raw.setdefault("limit_price", c.get("entry_price"))
    _protective_stop(lg, raw, mt5=True)
    if c.get("take_profit") is None:
        raise EnvelopeRefusal("MT5_TAKE_PROFIT_REQUIRED", "a server-side take_profit is mandatory")
    entry, tp = Decimal(lg["entry_price"]), _dec(c.get("take_profit"), "take_profit", positive=True, hi=MAX_LEG_NOTIONAL_USD)
    if (lg["side"] == "BUY" and not entry < tp) or (lg["side"] == "SELL" and not tp < entry):
        raise EnvelopeRefusal("MT5_SL_TP_INVERTED", f"{lg['side']}: needs sl < entry < tp (BUY) or tp < entry < sl (SELL)")
    lg["take_profit"] = _s(tp)
    edge = _dec(c.get("expected_net_edge_bps"), "expected_net_edge_bps", lo=-MAX_EDGE_BPS, hi=MAX_EDGE_BPS)
    return _finish(4, strategy_id, ea, c, action, [lg], [n], edge, as_of_ms, certificate,
                   {"ea": ea, "server_side_sl_tp": True})


# ============================================================================================ Stage 5: Deribit options
def _option(symbol: str, tag: str, as_of_ms: int) -> Dict[str, Any]:
    m = _DERIBIT_RE.fullmatch(symbol)
    if m is None:
        raise EnvelopeRefusal("MALFORMED_CANDIDATE", f"{tag}: Deribit instrument must look like BTC-25DEC26-100000-P")
    try:
        expiry = datetime(2000 + int(m.group(4)), _MONTHS.index(m.group(3)) + 1, int(m.group(2)), 8, 0, tzinfo=timezone.utc)
    except ValueError:
        raise EnvelopeRefusal("MALFORMED_CANDIDATE", f"{tag}: expiry is not a calendar date") from None
    delta = expiry - _EPOCH
    expiry_ms = delta.days * 86_400_000 + delta.seconds * 1000
    if expiry_ms <= as_of_ms:
        raise EnvelopeRefusal("OPTION_EXPIRED", f"{tag}: expired at 08:00 UTC on its expiry date")
    return {"currency": m.group(1), "expiry": f"{m.group(2)}{m.group(3)}{m.group(4)}", "strike": Decimal(m.group(5)),
            "type": m.group(6)}


def build_stage5_deribit_envelope(candidate: Mapping[str, Any], *, as_of_ms: int,
                                  certificate: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """BTC/ETH VRP straddles (winged), skew structures and funding-financed OTM tail puts; naked shorts are refused outright."""
    c = _preflight(candidate, 5)
    action = _action(c)
    structure = c.get("structure")
    if structure not in STAGE5_STRUCTURES:
        raise EnvelopeRefusal("UNKNOWN_STAGE5_STRUCTURE", _clean(structure))
    strategy_id = STAGE5_STRUCTURES[structure]
    raw_legs = _raw_legs(c)
    legs: List[Dict[str, Any]] = []
    notionals: List[Decimal] = []
    opts: Dict[str, Dict[str, Any]] = {}
    contracts: Dict[str, Decimal] = {}
    for raw in raw_legs:
        tag = raw["leg"]
        lg = _base_leg(raw, RAIL_DERIBIT, "deribit", raw.get("instrument"), "OPTION")
        n = _notional(raw, tag)
        q = _dec(raw.get("contracts"), f"{tag} contracts", positive=True, hi=MAX_LEG_NOTIONAL_USD)
        lg.update(notional_usd=_s(n), contracts=_s(q))
        if action not in ACTIONS_REDUCE:
            opts[tag] = _option(lg["symbol"], tag, as_of_ms)
        contracts[tag] = q
        legs.append(lg)
        notionals.append(n)
    if action in ACTIONS_REDUCE:
        # buy back every short before any wing is sold (the dispatcher orders the same way)
        order = sorted(range(len(legs)), key=lambda i: 0 if legs[i]["side"] == "BUY" else 1)
        return _finish(5, strategy_id, structure, c, action, [legs[i] for i in order], [notionals[i] for i in order],
                       Decimal(0), as_of_ms, certificate, {"structure": structure})
    by_tag = {lg["leg"]: lg for lg in legs}
    extra: Dict[str, Any] = {"structure": structure, "naked_short_block": True, "defined_risk": True}
    if structure == "TAIL_HEDGE":
        funding = _dec(c.get("realized_funding_usd"), "realized_funding_usd", positive=True, hi=MAX_LEG_NOTIONAL_USD)
        budget = _EXACT.multiply(funding, TAIL_HEDGE_MAX_FUNDING_FRAC)
        for raw, lg in zip(raw_legs, legs):
            o = opts[lg["leg"]]
            if lg["side"] != "BUY" or o["type"] != "P":
                raise EnvelopeRefusal("TAIL_PUTS_BUY_ONLY", f"{lg['leg']}: tail hedges BUY puts only")
            under = _dec(raw.get("underlying_price_usd"), "underlying_price_usd", positive=True, hi=MAX_LEG_NOTIONAL_USD)
            if o["strike"] >= under:
                raise EnvelopeRefusal("TAIL_PUT_NOT_OTM", f"{lg['leg']}: strike {o['strike']} >= underlying {under}")
            premium = _dec(raw.get("premium_usd"), "premium_usd", positive=True, hi=MAX_LEG_NOTIONAL_USD)
            if Decimal(lg["notional_usd"]) != premium:
                raise EnvelopeRefusal("TAIL_PUT_NOTIONAL_MISMATCH", f"{lg['leg']}: notional_usd must equal premium_usd")
            lg.update(underlying_price_usd=_s(under), premium_usd=_s(premium))
        if _dsum(notionals) > budget:
            raise EnvelopeRefusal("TAIL_HEDGE_BUDGET_EXCEEDED", f"premium {_dsum(notionals)} > 25% of realized funding {funding}")
        extra.update(sub_mode="TAIL_PUTS", realized_funding_usd=_s(funding), premium_budget_usd=_s(budget))
        return _finish(5, strategy_id, structure, c, action, legs, notionals, Decimal(0), as_of_ms, certificate, extra,
                       edge_waived=True)
    pledged: Dict[str, Decimal] = {}
    for raw, lg in zip(raw_legs, legs):
        if lg["side"] != "SELL":
            continue
        o = opts[lg["leg"]]
        wing_tag = raw.get("wing_leg")
        wing = by_tag.get(wing_tag) if isinstance(wing_tag, str) else None
        if wing is None or wing["side"] != "BUY":
            raise EnvelopeRefusal("NAKED_SHORT_REFUSED", f"{lg['leg']}: no protective long wing in the group")
        w = opts[wing["leg"]]
        further = w["strike"] < o["strike"] if o["type"] == "P" else w["strike"] > o["strike"]
        if (w["currency"], w["expiry"], w["type"]) != (o["currency"], o["expiry"], o["type"]) or not further:
            raise EnvelopeRefusal("NAKED_SHORT_REFUSED", f"{lg['leg']}: wing {wing['leg']} must be same expiry/type, further OTM")
        pledged[wing["leg"]] = _EXACT.add(pledged.get(wing["leg"], Decimal(0)), contracts[lg["leg"]])
        if pledged[wing["leg"]] > contracts[wing["leg"]]:
            raise EnvelopeRefusal("NAKED_SHORT_REFUSED", f"{lg['leg']}: wing {wing['leg']} covers less than the short")
        lg["wing_leg"] = wing["leg"]
    if structure == "VRP_STRADDLE":
        shorts: Dict[Tuple[str, str, Decimal, str], Decimal] = {}
        for lg in legs:
            if lg["side"] == "SELL":
                o = opts[lg["leg"]]
                k = (o["currency"], o["expiry"], o["strike"], o["type"])
                shorts[k] = _EXACT.add(shorts.get(k, Decimal(0)), contracts[lg["leg"]])
        if not any(t == "C" and shorts.get((cur, e, k, "P")) == q for (cur, e, k, t), q in shorts.items()):
            raise EnvelopeRefusal("STRADDLE_STRUCTURE_REQUIRED", "a short call and a short put of one strike and expiry, equal size")
    wings = [lg for lg in legs if lg["side"] == "BUY"]
    shorts_out = [lg for lg in legs if lg["side"] == "SELL"]
    ordered = wings + shorts_out
    n_by_tag = {lg["leg"]: n for lg, n in zip(legs, notionals)}
    edge = _dec(c.get("expected_net_edge_bps"), "expected_net_edge_bps", lo=-MAX_EDGE_BPS, hi=MAX_EDGE_BPS)
    return _finish(5, strategy_id, structure, c, action, ordered, [n_by_tag[lg["leg"]] for lg in ordered], edge, as_of_ms,
                   certificate, extra)


# ============================================================================================ Stage 6: prediction markets
def prediction_edge_bps(legs: Sequence[Mapping[str, Any]], *, dutch: bool) -> Decimal:
    """Fee-adjusted edge on capital at risk, in bp (the dispatcher's formula). legs carry Decimal-string limit_price, shares, fee_usd
    and, for a model edge, model_prob."""
    rows = []
    for lg in legs:
        price, shares, fee = Decimal(lg["limit_price"]), Decimal(lg["shares"]), Decimal(lg["fee_usd"])
        rows.append((lg, _EXACT.multiply(price, shares), shares, fee))
    if dutch:
        cost = _dsum(_EXACT.add(n, f) for _, n, _, f in rows)
        return _bps(_EXACT.subtract(rows[0][2], cost), cost)
    return min(_bps(_EXACT.subtract(_EXACT.multiply(Decimal(lg["model_prob"]), q), _EXACT.add(n, f)), _EXACT.add(n, f))
               for lg, n, q, f in rows)


def build_stage6_prediction_envelope(candidate: Mapping[str, Any], *, as_of_ms: int,
                                     certificate: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Polymarket CLOB / Kalshi Dutch-book parity and weather / model-edge buys; fee-adjusted net edge must be > 0."""
    c = _preflight(candidate, 6)
    action = _action(c)
    structure = c.get("structure")
    if structure not in STAGE6_STRUCTURES:
        raise EnvelopeRefusal("UNKNOWN_STAGE6_STRUCTURE", _clean(structure))
    strategy_id = "POLYMARKET_DUTCH_BOOK"
    raw_legs = _raw_legs(c)
    legs: List[Dict[str, Any]] = []
    notionals: List[Decimal] = []
    for raw in raw_legs:
        tag = raw["leg"]
        venue = _label(raw.get("venue"), f"{tag} venue", _VENUE_RE)
        market = _label(raw.get("market"), f"{tag} market", _MARKET_RE)
        outcome = raw.get("outcome")
        if outcome not in ("YES", "NO"):
            raise EnvelopeRefusal("MALFORMED_CANDIDATE", f"{tag}: outcome must be YES or NO")
        lg = _base_leg(raw, RAIL_PRED, venue, f"{market}:{outcome}", "OUTCOME")
        price = _dec(raw.get("limit_price"), f"{tag} limit_price", positive=True, max_dp=PRED_PRICE_MAX_DP)
        if not PRED_MIN_PRICE <= price <= PRED_MAX_PRICE:
            raise EnvelopeRefusal("PRED_PRICE_OUT_OF_RANGE", f"{tag}: limit_price must be in [0.01, 0.99]")
        shares = _dec(raw.get("shares"), f"{tag} shares", positive=True, hi=MAX_LEG_NOTIONAL_USD, max_dp=PRED_SHARES_MAX_DP)
        n = _EXACT.multiply(price, shares)
        fee = _dec(raw.get("fee_usd", 0), f"{tag} fee_usd", lo=Decimal(0), hi=MAX_LEG_NOTIONAL_USD)
        lg.update(limit_price=_s(price), shares=_s(shares), notional_usd=_s(n), fee_usd=_s(fee))
        if action in ACTIONS_REDUCE:
            if lg["side"] != "SELL":
                raise EnvelopeRefusal("REDUCE_MUST_BE_SELL", f"{tag}: prediction openings are BUY-only, so reductions SELL")
        elif lg["side"] != "BUY":
            raise EnvelopeRefusal("OPENING_SELL_REFUSED", f"{tag}: openings are BUY-only (buy the other outcome)")
        legs.append(lg)
        notionals.append(n)
    if action in ACTIONS_REDUCE:
        return _finish(6, strategy_id, structure, c, action, legs, notionals, Decimal(0), as_of_ms, certificate,
                       {"structure": structure})
    if c.get("brier_ece_calibrated") is not True:
        raise EnvelopeRefusal("MODEL_NOT_CALIBRATED", "brier_ece_calibrated must be True")
    min_edge = _dec(c.get("min_edge_bps", 0), "min_edge_bps", lo=Decimal(0), hi=MAX_EDGE_BPS)
    extra: Dict[str, Any] = {"structure": structure, "brier_ece_calibrated": True, "min_edge_bps": _s(min_edge)}
    dutch = structure == "DUTCH_BOOK"
    markets = {(lg["venue"], lg["symbol"].rsplit(":", 1)[0]) for lg in legs}
    outcomes = sorted(lg["symbol"].rsplit(":", 1)[1] for lg in legs)
    dutch_shape = len(legs) == 2 and len(markets) == 1 and outcomes == ["NO", "YES"]
    if not dutch and dutch_shape:
        raise EnvelopeRefusal("DUTCH_BOOK_SHAPE_INVALID", "a YES + NO pair of one market is a DUTCH_BOOK, not a model edge")
    if dutch:
        if not dutch_shape:
            raise EnvelopeRefusal("DUTCH_BOOK_SHAPE_INVALID", "one YES and one NO leg of the same market")
        if legs[0]["shares"] != legs[1]["shares"]:
            raise EnvelopeRefusal("DUTCH_BOOK_SHARES_UNEQUAL", "YES and NO legs need equal shares")
        buffer = _dec(c.get("fee_buffer"), "fee_buffer", lo=Decimal(0), hi=Decimal("0.5"))
        price_sum = _EXACT.add(Decimal(legs[0]["limit_price"]), Decimal(legs[1]["limit_price"]))
        if price_sum >= _EXACT.subtract(Decimal(1), buffer):
            raise EnvelopeRefusal("PREDICTION_NO_EDGE", f"yes + no = {price_sum} >= 1 - {buffer}")
        extra["fee_buffer"] = _s(buffer)
    else:
        for raw, lg in zip(raw_legs, legs):
            p = _dec(raw.get("model_prob"), f"{lg['leg']} model_prob")
            if not Decimal(0) < p < Decimal(1):
                raise EnvelopeRefusal("PROBABILITY_OUT_OF_BOUNDS", f"{lg['leg']}: model_prob must satisfy 0 < p < 1")
            lg["model_prob"] = _s(p)
    edge = prediction_edge_bps(legs, dutch=dutch)
    if edge <= min_edge:
        raise EnvelopeRefusal("PREDICTION_NO_EDGE", f"fee-adjusted edge {edge} bp <= {min_edge}")
    return _finish(6, strategy_id, structure, c, action, legs, notionals, edge, as_of_ms, certificate, extra)


# ============================================================================================ Stage 7: DeFi yield / CLMM
def build_stage7_defi_envelope(candidate: Mapping[str, Any], *, as_of_ms: int,
                               certificate: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Yield / ERC-4626 supply, CLMM range rebalances and health-factor deleverage. Reductions are never gated by proof or edge."""
    c = _preflight(candidate, 7)
    strategy = c.get("strategy")
    if strategy not in STAGE7_STRATEGIES:
        raise EnvelopeRefusal("UNKNOWN_STAGE7_STRATEGY", _clean(strategy))
    action = "REDUCE" if strategy in STAGE7_REDUCTION_ONLY and "action" not in c else _action(c)
    if strategy in STAGE7_REDUCTION_ONLY and action not in ACTIONS_REDUCE:
        raise EnvelopeRefusal("MALFORMED_CANDIDATE", "HF_DELEVERAGE is a reduction (REDUCE or FLATTEN)")
    strategy_id = STAGE7_STRATEGIES[strategy]
    chain = _label(c.get("chain"), "chain", _VENUE_RE)
    protocol = _label(c.get("protocol"), "protocol", _VENUE_RE)
    raw_legs = _raw_legs(c)
    legs: List[Dict[str, Any]] = []
    notionals: List[Decimal] = []
    for raw in raw_legs:
        venue = raw.get("venue", chain)
        if venue != chain:
            raise EnvelopeRefusal("CHAIN_LEG_MISMATCH", f"{raw['leg']}: {_clean(venue)} != {chain}")
        lg = _base_leg(raw, RAIL_DEFI, chain, raw.get("symbol"), "POOL")
        n = _notional(raw, raw["leg"])
        lg["notional_usd"] = _s(n)
        legs.append(lg)
        notionals.append(n)
    extra: Dict[str, Any] = {"protocol": protocol, "defi_strategy": strategy}
    if c.get("vault_standard") is not None:
        if c.get("vault_standard") != "ERC4626":
            raise EnvelopeRefusal("MALFORMED_CANDIDATE", "vault_standard must be ERC4626")
        extra["vault_standard"] = "ERC4626"
    if action in ACTIONS_REDUCE:
        return _finish(7, strategy_id, strategy, c, action, legs, notionals, Decimal(0), as_of_ms, certificate, extra)
    if protocol not in ALLOWED_PROTOCOLS:
        raise EnvelopeRefusal("PROTOCOL_NOT_DISPATCHABLE", f"{protocol} is not on the dispatcher's DeFi allowlist (openings)")
    if strategy == "ERC4626" and extra.get("vault_standard") != "ERC4626":
        extra["vault_standard"] = "ERC4626"
    debt_free = c.get("debt_free")
    if debt_free is not None and type(debt_free) is not bool:
        raise EnvelopeRefusal("MALFORMED_CANDIDATE", "debt_free must be a bool")
    hf_raw = c.get("post_health_factor")
    if debt_free is True and hf_raw is not None:
        raise EnvelopeRefusal("CONTRADICTORY_DEBT_STATE", "debt_free=True with a post_health_factor")
    if debt_free is True:
        extra["debt_free"] = True
    else:
        hf = _dec(hf_raw, "post_health_factor", positive=True)
        if hf < MIN_POST_HF:
            raise EnvelopeRefusal("HEALTH_FACTOR_BELOW_FLOOR", f"post HF {hf} < {MIN_POST_HF}")
        extra["post_health_factor"] = _s(hf)
    if strategy == "CLMM_REBALANCE" or protocol in CLMM_PROTOCOLS:
        if protocol not in CLMM_PROTOCOLS:
            raise EnvelopeRefusal("PROTOCOL_NOT_DISPATCHABLE", f"{protocol} is not a dispatchable CLMM")
        if c.get("hedge_verified") is not True:
            raise EnvelopeRefusal("HEDGE_NOT_VERIFIED", "hedge_verified must be True")
        resid = _dec(c.get("residual_delta_frac"), "residual_delta_frac", lo=Decimal(-1), hi=Decimal(1))
        if abs(resid) > MAX_RESIDUAL_DELTA_FRAC:
            raise EnvelopeRefusal("RESIDUAL_DELTA_TOO_HIGH", f"|{resid}| > {MAX_RESIDUAL_DELTA_FRAC}")
        extra.update(hedge_verified=True, residual_delta_frac=_s(resid))
        if strategy == "CLMM_REBALANCE":
            lo = _dec(c.get("range_lower"), "range_lower", positive=True)
            hi = _dec(c.get("range_upper"), "range_upper", positive=True)
            px = _dec(c.get("pool_price"), "pool_price", positive=True)
            if not lo < px < hi:
                raise EnvelopeRefusal("CLMM_RANGE_INVALID", f"need range_lower {lo} < price {px} < range_upper {hi}")
            extra.update(range_lower=_s(lo), range_upper=_s(hi), pool_price=_s(px))
    edge = _dec(c.get("expected_net_edge_bps"), "expected_net_edge_bps", lo=-MAX_EDGE_BPS, hi=MAX_EDGE_BPS)
    return _finish(7, strategy_id, strategy, c, action, legs, notionals, edge, as_of_ms, certificate, extra)


STAGE_BUILDERS: Mapping[int, Callable[..., Dict[str, Any]]] = MappingProxyType({
    1: build_stage1_mev_envelope, 2: build_stage2_hl_envelope, 3: build_stage3_cex_envelope, 4: build_stage4_mt5_envelope,
    5: build_stage5_deribit_envelope, 6: build_stage6_prediction_envelope, 7: build_stage7_defi_envelope})


# ============================================================================================ causal lookahead proof
def _validate_bars(bars: Any) -> Tuple[Mapping[str, Any], ...]:
    if isinstance(bars, (str, bytes, Mapping)) or not isinstance(bars, (list, tuple)) or len(bars) < 2:
        raise EnvelopeRefusal("MALFORMED_BARS", "bars must be a list of at least two mappings")
    last = 0
    for i, b in enumerate(bars):
        if not isinstance(b, Mapping):
            raise EnvelopeRefusal("MALFORMED_BARS", f"bar {i} is not a mapping")
        close = _ms(b.get("close_ms"), f"bar {i} close_ms")
        if close <= last:
            raise EnvelopeRefusal("MALFORMED_BARS", "close_ms must strictly increase")
        last = close
        for k, v in b.items():
            if k != "close_ms" and not isinstance(v, str):
                raise EnvelopeRefusal("MALFORMED_BARS", f"bar {i} {_clean(k, 32)}: values are decimal strings")
            if k != "close_ms":
                _dec(v, f"bar {i} {k}")
    return tuple(MappingProxyType(dict(b)) for b in bars)


def _seeded_order(n: int, seed: str) -> List[int]:
    """A deterministic permutation of range(n) (sha256-ranked; never the identity for n >= 2)."""
    order = sorted(range(n), key=lambda i: hashlib.sha256(f"{seed}|{i}".encode("ascii")).hexdigest())
    if n >= 2 and order == list(range(n)):
        order = order[1:] + order[:1]
    return order


def _mutations(bars: Tuple[Mapping[str, Any], ...], t: int) -> List[Tuple[str, Tuple[Mapping[str, Any], ...]]]:
    head, tail = list(bars[: t + 1]), list(bars[t + 1:])
    payloads = [{k: v for k, v in b.items() if k != "close_ms"} for b in tail]
    order = _seeded_order(len(tail), f"{MODULE_ID}|{t}|{len(bars)}")
    shuffled = [dict(payloads[j], close_ms=b["close_ms"]) for b, j in zip(tail, order)]
    scaled = []
    for i, b in enumerate(tail, start=1):
        factor = _EXACT.add(Decimal("1.5"), Decimal(i))
        scaled.append({k: (v if k == "close_ms" else _s(_EXACT.multiply(Decimal(v), factor))) for k, v in b.items()})
    return [("SUFFIX_SHUFFLE", tuple(head + shuffled)), ("SUFFIX_RESCALE", tuple(head + scaled)),
            ("SUFFIX_DELETED", tuple(head))]


def _emissions(signal_fn: Callable[[Tuple[Mapping[str, Any], ...]], Sequence[Any]],
               bars: Tuple[Mapping[str, Any], ...]) -> List[List[Mapping[str, Any]]]:
    out = signal_fn(bars)
    if isinstance(out, (str, bytes, Mapping)) or not isinstance(out, (list, tuple)) or len(out) != len(bars):
        raise EnvelopeRefusal("MALFORMED_EMISSIONS", "signal_fn must return one list of envelopes per bar")
    rows: List[List[Mapping[str, Any]]] = []
    for i, cell in enumerate(out):
        cell = [] if cell is None else cell
        if isinstance(cell, Mapping):
            cell = [cell]
        if not isinstance(cell, (list, tuple)) or not all(isinstance(e, Mapping) for e in cell):
            raise EnvelopeRefusal("MALFORMED_EMISSIONS", f"bar {i}: envelopes must be mappings")
        rows.append(list(cell))
    return rows


def prefix_sha256(emissions: Sequence[Sequence[Mapping[str, Any]]], t: int) -> str:
    """sha256 over the canonical JSON of every envelope emitted at bar index <= t, in order."""
    return _sha_obj([[i, [dict(e) for e in emissions[i]]] for i in range(t + 1)])


def verify_signal_causality(bars: Sequence[Mapping[str, Any]],
                            signal_fn: Callable[[Tuple[Mapping[str, Any], ...]], Sequence[Any]], t: int) -> Dict[str, Any]:
    """GROUND_TRUTH 0.2 / 6.5 lookahead proof: mutating bars strictly after index t must leave prefix_sha256(t) unchanged.

    signal_fn receives the WHOLE bar tuple (so a leaky emitter can be caught) and returns, per bar index, the envelopes emitted at that
    bar's close. Three future mutations are tried (seeded payload shuffle, exact rescale, deletion); every envelope emitted at index i
    must also be stamped at or before bar i's close_ms."""
    clean = _validate_bars(bars)
    if type(t) is not int or not 0 <= t < len(clean) - 1:
        raise EnvelopeRefusal("MALFORMED_BARS", f"t must be an int in [0, {len(clean) - 2}] so a future exists to mutate")
    base = _emissions(signal_fn, clean)
    base_hash = prefix_sha256(base, t)
    stamp_violations: List[int] = []
    for i in range(len(clean)):
        for e in base[i]:
            ts = e.get("as_of_ms")
            if type(ts) is not int or ts > clean[i]["close_ms"]:
                stamp_violations.append(i)
                break
    trials = []
    for name, mutated in _mutations(clean, t):
        h = prefix_sha256(_emissions(signal_fn, mutated), t)
        trials.append({"mutation": name, "prefix_sha256": h, "identical": h == base_hash})
    causal = all(tr["identical"] for tr in trials) and not stamp_violations
    doc = {"schema": CAUSALITY_SCHEMA, "module": MODULE_ID, "t": t, "bars": len(clean), "t_close_ms": clean[t]["close_ms"],
           "prefix_sha256": base_hash, "trials": trials, "timestamp_violations": sorted(set(stamp_violations)),
           "envelopes_in_prefix": sum(len(base[i]) for i in range(t + 1)), "causal": causal,
           "verdict": "CAUSAL" if causal else "LOOKAHEAD_DETECTED"}
    doc["proof_sha256"] = _sha_obj(doc)
    return doc


def causal_emitter(step_fn: Callable[[Tuple[Mapping[str, Any], ...]], Any]
                   ) -> Callable[[Tuple[Mapping[str, Any], ...]], List[List[Mapping[str, Any]]]]:
    """Wrap a per-bar step function into a signal_fn that is causal by construction: bar i only ever sees bars[: i + 1]."""
    def signal_fn(bars: Tuple[Mapping[str, Any], ...]) -> List[List[Mapping[str, Any]]]:
        out: List[List[Mapping[str, Any]]] = []
        for i in range(len(bars)):
            cell = step_fn(tuple(bars[: i + 1]))
            out.append([] if cell is None else ([cell] if isinstance(cell, Mapping) else list(cell)))
        return out
    return signal_fn


# ============================================================================================ cross-stage allocator & bleeder guard
def _bleeders(telemetry: Any) -> Dict[str, str]:
    book = {k.lower(): _s(v) for k, v in STICKY_BLEEDER_SEED.items()}
    if telemetry is None:
        return book
    if not isinstance(telemetry, Mapping):
        raise EnvelopeRefusal("BLEEDER_TELEMETRY_INVALID", "family_net_pnl_usd must be a mapping")
    for fam, pnl in telemetry.items():
        if not isinstance(fam, str) or not _STRATEGY_RE.fullmatch(fam):
            raise EnvelopeRefusal("BLEEDER_TELEMETRY_INVALID", "a family key is invalid")
        try:
            value = _dec(pnl, f"family_net_pnl_usd[{fam}]")
        except EnvelopeRefusal:
            book[fam.lower()] = "TELEMETRY_INVALID"            # fail closed: unreadable PnL blocks the family
            continue
        if value <= BLEEDER_BLOCK_USD:
            book[fam.lower()] = _s(value)
    return book


def _check_envelope(env: Any) -> Mapping[str, Any]:
    if not isinstance(env, Mapping):
        raise EnvelopeRefusal("MALFORMED_ENVELOPE", "not a mapping")
    if env.get("schema") != ENVELOPE_SCHEMA:
        raise EnvelopeRefusal("MALFORMED_ENVELOPE", "schema")
    if not isinstance(env.get("envelope_sha256"), str) or env.get("envelope_sha256") != envelope_digest(env):
        raise EnvelopeRefusal("ENVELOPE_SEAL_MISMATCH", "envelope_sha256 does not match its content")
    _label(env.get("signal_id"), "signal_id", _SIG_ID_RE)
    if env.get("network") != NETWORK_MAINNET or env.get("market_tier") != NETWORK_MAINNET or env.get("testnet") is not False:
        raise EnvelopeRefusal("TESTNET_TARGET_REFUSED", "envelopes are MAINNET-tier only")
    if env.get("stage") not in STAGE_NAMES or env.get("strategy_id") not in TARGET_CATALOG:
        raise EnvelopeRefusal("MALFORMED_ENVELOPE", "stage / strategy_id")
    if env.get("action") not in ACTIONS_OPEN + ACTIONS_REDUCE or env.get("is_reduction") is not (env.get("action") in ACTIONS_REDUCE):
        raise EnvelopeRefusal("MALFORMED_ENVELOPE", "action / is_reduction disagree")
    if type(env.get("proof_gate_passed")) is not bool:
        raise EnvelopeRefusal("MALFORMED_ENVELOPE", "proof_gate_passed must be a bool")
    if env.get("proof_gate_passed") and not (isinstance(env.get("proof_certificate_sha256"), str)
                                             and _HEX64_RE.fullmatch(env["proof_certificate_sha256"])):
        raise EnvelopeRefusal("PROOF_GATE_UNCERTIFIED", "proof_gate_passed without a certificate hash")
    _ms(env.get("as_of_ms"), "as_of_ms")
    legs = env.get("legs")
    if not isinstance(legs, list) or not legs or not all(isinstance(lg, Mapping) for lg in legs):
        raise EnvelopeRefusal("MALFORMED_ENVELOPE", "legs")
    for lg in legs:
        _dec(lg.get("notional_usd"), "notional_usd", positive=True, hi=MAX_LEG_NOTIONAL_USD)
    return env


def assemble_stage1_7_batch(envelopes: Sequence[Any], *, as_of_ms: int,
                            stage_caps_usd: Optional[Mapping[int, Any]] = None,
                            family_net_pnl_usd: Optional[Mapping[str, Any]] = None,
                            max_quote_age_ms: int = MAX_QUOTE_AGE_MS,
                            causal_proofs: Optional[Sequence[Mapping[str, Any]]] = None) -> Dict[str, Any]:
    """Cross-stage allocator and bleeder guard -> a SHA-256 sealed apex.stage1_7_signal_batch.v1 payload.

    `signals` in the result is ready for TopProfitLiveDispatcher.build_executable_batch: reductions first (never filtered or capped),
    then openings by catalog priority, expected edge (high first) and signal id, each opening having passed the Drift, retired-loser,
    bleeder, lookahead-proof, proof-certificate, positive-edge, fresh-quote and per-stage notional-cap gates."""
    if isinstance(envelopes, (str, bytes, Mapping)) or not isinstance(envelopes, (list, tuple)):
        raise TypeError("envelopes must be a list of envelope mappings")
    now = _ms(as_of_ms, "as_of_ms")
    if type(max_quote_age_ms) is not int or not 0 < max_quote_age_ms <= 60_000:
        raise ValueError("max_quote_age_ms must be an int in (0, 60000]")
    caps: Dict[int, Decimal] = dict(DEFAULT_STAGE_NOTIONAL_CAPS_USD)
    for stage, cap in (stage_caps_usd or {}).items():
        if stage not in STAGE_NAMES:
            raise ValueError(f"unknown stage {stage!r}")
        caps[stage] = _dec(cap, f"stage {stage} cap", positive=True, hi=MAX_LEG_NOTIONAL_USD, max_dp=_USD_MAX_DP)
    open_block: Optional[EnvelopeRefusal] = None
    try:
        bleeders = _bleeders(family_net_pnl_usd)
    except EnvelopeRefusal as exc:
        bleeders, open_block = {k.lower(): _s(v) for k, v in STICKY_BLEEDER_SEED.items()}, exc
    proofs: List[Dict[str, Any]] = []
    for p in causal_proofs or ():
        ok = isinstance(p, Mapping) and p.get("schema") == CAUSALITY_SCHEMA and p.get("causal") is True \
            and p.get("proof_sha256") == _sha_obj({k: v for k, v in p.items() if k != "proof_sha256"})
        proofs.append({"proof_sha256": p.get("proof_sha256") if isinstance(p, Mapping) else None, "causal": bool(ok)})
        if not ok and open_block is None:
            open_block = EnvelopeRefusal("LOOKAHEAD_PROOF_FAILED", "a supplied causality proof is not CAUSAL or not sealed")

    rejections: List[Dict[str, Any]] = []
    reductions: List[Mapping[str, Any]] = []
    openings: List[Mapping[str, Any]] = []
    seen: Set[str] = set()
    for idx, raw in enumerate(envelopes):
        sid = raw.get("signal_id") if isinstance(raw, Mapping) else None
        sid_txt = sid if isinstance(sid, str) and _SIG_ID_RE.fullmatch(sid) else f"#{idx}"
        stage = raw.get("stage") if isinstance(raw, Mapping) else None
        try:
            env = _check_envelope(raw)
            if env["signal_id"] in seen:
                raise EnvelopeRefusal("DUPLICATE_SIGNAL_ID", env["signal_id"])
            seen.add(env["signal_id"])
            if env["as_of_ms"] > now:
                raise EnvelopeRefusal("ENVELOPE_FROM_THE_FUTURE", f"stamped {env['as_of_ms'] - now} ms after the batch")
            if env["is_reduction"]:
                reductions.append(env)
                continue
            if open_block is not None:
                raise open_block
            refuse_drift(env)
            names = {env["strategy_id"], env.get("family_ref") or "", env.get("source_strategy") or "",
                     *(env.get("linked_families") or ())} - {""}
            for n in sorted(names):
                if is_retired_loser(n):
                    raise EnvelopeRefusal("RETIRED_LOSER_BLOCKED", n)
            for n in sorted(names):
                if n.lower() in bleeders:
                    raise EnvelopeRefusal("BLEEDER_BLOCKED", f"{n} net PnL {bleeders[n.lower()]} USD <= {BLEEDER_BLOCK_USD}")
            if env["proof_gate_passed"] is not True:
                raise EnvelopeRefusal("PROOF_GATE_UNCERTIFIED", f"no verified DSR/PBO/walk-forward certificate "
                                                                f"({_clean(env.get('proof_gate_reason'))})")
            edge = _dec(env.get("expected_net_edge_bps"), "expected_net_edge_bps", lo=-MAX_EDGE_BPS, hi=MAX_EDGE_BPS)
            if edge <= 0 and env.get("edge_waived") is not True:
                raise EnvelopeRefusal("NEGATIVE_EV_BLOCKED", f"expected net edge {edge} bp")
            qms = env.get("quote_recv_ms")
            if type(qms) is not int:
                raise EnvelopeRefusal("STALE_QUOTE", "no quote clock on an opening")
            if qms > now + MAX_CLOCK_SKEW_MS:
                raise EnvelopeRefusal("FUTURE_QUOTE", f"quote stamped {qms - now} ms ahead")
            if now - qms > max_quote_age_ms:
                raise EnvelopeRefusal("STALE_QUOTE", f"quote {now - qms} ms old (max {max_quote_age_ms})")
            openings.append(env)
        except EnvelopeRefusal as exc:
            rejections.append({"signal_id": sid_txt, "stage": stage if stage in STAGE_NAMES else None, "code": exc.code,
                               "detail": _clean(exc.detail, 200)})

    def edge_of(e: Mapping[str, Any]) -> Decimal:
        return Decimal(e["expected_net_edge_bps"])

    openings.sort(key=lambda e: (e["priority"], -edge_of(e), e["signal_id"]))
    used: Dict[int, Decimal] = {s: Decimal(0) for s in STAGE_NAMES}
    admitted: List[Mapping[str, Any]] = []
    for env in openings:
        gross = _dsum(Decimal(lg["notional_usd"]) for lg in env["legs"])
        stage = env["stage"]
        if _EXACT.add(used[stage], gross) > caps[stage]:
            rejections.append({"signal_id": env["signal_id"], "stage": stage, "code": "STAGE_NOTIONAL_CAP_EXCEEDED",
                               "detail": f"{_s(used[stage])} + {_s(gross)} USD > stage cap {_s(caps[stage])}"})
            continue
        used[stage] = _EXACT.add(used[stage], gross)
        admitted.append(env)
    reductions.sort(key=lambda e: (e["priority"], e["signal_id"]))
    signals = [dict(e) for e in reductions + admitted]
    doc: Dict[str, Any] = {
        "schema": BATCH_SCHEMA, "module": MODULE_ID, "dispatcher_schema": DISPATCHER_SCHEMA, "as_of_ms": now,
        "network": NETWORK_MAINNET, "market_tier": NETWORK_MAINNET, "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE, "max_quote_age_ms": max_quote_age_ms,
        "stage_caps_usd": {str(s): _s(caps[s]) for s in sorted(caps)},
        "stage_opening_notional_usd": {str(s): _s(used[s]) for s in sorted(used)},
        "auto_blocked_bleeders": dict(sorted(bleeders.items())), "causal_proofs": proofs,
        "signals": signals, "rejections": rejections,
        "counts": {"signals": len(signals), "reductions": len(reductions), "openings": len(admitted),
                   "rejected": len(rejections),
                   "by_stage": {str(s): sum(1 for e in signals if e["stage"] == s) for s in sorted(STAGE_NAMES)}},
    }
    doc["batch_sha256"] = _sha_obj(doc)
    return doc


def verify_batch_seal(batch: Mapping[str, Any]) -> bool:
    """True when batch_sha256 matches the rest of the batch payload."""
    return isinstance(batch, Mapping) and batch.get("batch_sha256") == _sha_obj(
        {k: v for k, v in batch.items() if k != "batch_sha256"})


__all__ = [
    "PAPER_SHADOW_ONLY", "LIVE_ORDER_CAPABLE", "EXECUTION_MODE", "ENVELOPE_SCHEMA", "BATCH_SCHEMA", "EnvelopeRefusal",
    "build_stage1_mev_envelope", "build_stage2_hl_envelope", "build_stage3_cex_envelope", "build_stage4_mt5_envelope",
    "build_stage5_deribit_envelope", "build_stage6_prediction_envelope", "build_stage7_defi_envelope", "STAGE_BUILDERS",
    "verify_proof_certificate", "verify_signal_causality", "causal_emitter", "prefix_sha256", "assemble_stage1_7_batch",
    "verify_batch_seal", "envelope_digest", "is_retired_loser", "refuse_drift", "refuse_customer_fields", "prediction_edge_bps",
]
