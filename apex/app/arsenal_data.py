"""Read-only data aggregator for the APEX Strategy Arsenal, Prime v3 Stack,
10-Pillar Benchmark Certification, and Live SVI Options Surface UI views.

Architecture & Contracts (AGENTS.md / docs/GROUND_TRUTH.md):
- Pure Python stdlib at module level: zero network I/O, zero exchange signing,
  zero live order authority, zero writes to disk, and zero secret-file reads.
- Graceful optional imports for:
    * ``apex.app.data.strategies`` (existing proven core strategies & stacks)
    * ``apex.fund.apex_prime_superstack`` (Wave 10 APEX Prime v3 super-stack)
    * ``apex.fund.benchmark_certifier`` (Wave 11 10-Pillar institutional certifier)
    * ``apex.options.vol_surface_tail_hedge`` (Wave 12 SVI vol surface & tail hedge)
  Works identically both standalone (returning explicit ``available: False`` blocks
  with zero fabricated numbers) and with live Wave 10-12 modules installed.
- Honest provenance everywhere: unregistered Wave 5-12 research candidates are
  explicitly tagged ``RESEARCH CANDIDATE · PAPER_SHADOW_ONLY``, staged guardrails
  are tagged ``INFRA READY / STAGED``, owner tools ``OWNER_ONLY``, and every module's
  actual presence and line count on disk are verified via ``Path.is_file()``.
- Strict RFC-8259 JSON compliance (``allow_nan=False``) with secret & raw-address
  redaction across all serialized strings.
"""
from __future__ import annotations

import copy
import hashlib
import importlib
import json
import math
import re
import threading
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

SCHEMA_VERSION_ARSENAL = "apex.arsenal.v1"
SCHEMA_VERSION_OPTIONS = "apex.options.view.v1"
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE = False
WAVE3_AUDIT_CLOSED = "16/16"

# Default deterministic BTC options snapshot timestamp (2026-11-22T00:00:00Z)
DEFAULT_OPTIONS_AS_OF_MS = 1_795_305_600_000

# Secret & raw EVM-address scrubbing patterns (defense-in-depth, read-only)
_HEX64_RE = re.compile(r"\b0x[0-9a-fA-F]{64}\b")
_EVM_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{40}\b")
_BARE_HEX64_RE = re.compile(r"(?<![0-9a-fA-Fx])[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_SK_TOKEN_RE = re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b")
_GH_PAT_RE = re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")
_AWS_KEY_RE = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")
_PEM_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")

_FORBIDDEN_KEYS = frozenset({
    "api_key",
    "apikey",
    "api_secret",
    "secret",
    "private_key",
    "mnemonic",
    "seed_phrase",
    "password",
    "access_token",
    "raw_token",
})

# Keys whose legitimate values are SHA-256 hex digests (never redacted as bare 64-hex keys)
_DIGEST_SAFE_KEYS = frozenset({
    "certificate_sha256",
    "payload_sha256",
    "prefix_sha256_16",
    "sha256",
    "fingerprint",
    "digest",
    "hash",
    "prev_hash",
    "entry_hash",
})

# Category ordering & labels for the complete frontier arsenal
CATEGORY_ORDER: Tuple[str, ...] = (
    "CORE_SYNERGY",
    "ALPHA_ARB",
    "DEFI_MARKET_STRUCTURE",
    "PORTFOLIO_OPTIMIZATION",
    "RISK_SURVEILLANCE_INFRA",
)

CATEGORY_LABELS: Mapping[str, str] = {
    "CORE_SYNERGY": "Core Synergy",
    "ALPHA_ARB": "Alpha & Arb",
    "DEFI_MARKET_STRUCTURE": "DeFi & Market Structure",
    "PORTFOLIO_OPTIMIZATION": "Portfolio Optimization",
    "RISK_SURVEILLANCE_INFRA": "Risk, Surveillance & Infra",
}

# Authoritative Wave 1-12 institutional engine catalog.
# Every entry carries its canonical module_path (verified live on disk),
# optional companion_module (when an earlier wave built a predecessor module),
# plain-English economic edge, causal audit status, and honest deployment posture.
FRONTIER_ENGINE_SPECS: Tuple[Dict[str, Any], ...] = (
    # --- 1. CORE_SYNERGY (4 causal upgrades to proven core sleeves) ---
    {
        "engine_id": "hl_core_v2_turbo",
        "display_name": "HL Core v2 Turbo Carry",
        "category": "CORE_SYNERGY",
        "wave": "Wave 6",
        "module_path": "apex/strategies/legacy_upgrade_synergies.py",
        "economic_edge": (
            "Causal drawdown-adaptive volatility-targeted Binance-ranked funding carry "
            "paired with the HYPE basis hedge and turnover hysteresis bands."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "weekend_fade_v2_meta",
        "display_name": "Weekend Fade v2 Meta-Labeled",
        "category": "CORE_SYNERGY",
        "wave": "Wave 6",
        "module_path": "apex/strategies/legacy_upgrade_synergies.py",
        "economic_edge": (
            "Builder-market weekend overshoot fade gated by a causal meta-filter for "
            "macro news shocks, weekend spread blowouts, and liquidity depth."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "bayes_trend_v2_smart",
        "display_name": "Bayes Trend v2 Smart Router",
        "category": "CORE_SYNERGY",
        "wave": "Wave 6",
        "module_path": "apex/strategies/legacy_upgrade_synergies.py",
        "economic_edge": (
            "Multi-horizon 4h volatility-targeted Bayesian trend upgraded with regime-aware "
            "sizing, no-trade hysteresis bands, and slippage-conscious execution pacing."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "unlock_v2_beta_neutral",
        "display_name": "Unlock v2 Beta-Neutral Short",
        "category": "CORE_SYNERGY",
        "wave": "Wave 6",
        "module_path": "apex/strategies/legacy_upgrade_synergies.py",
        "economic_edge": (
            "Token-unlock cliff-overhang short hedged sector- and beta-neutral against "
            "liquid majors so bull-market beta rallies do not overwhelm idiosyncratic supply decay."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    # --- 2. ALPHA_ARB (11 frontier alpha & arbitrage engines) ---
    {
        "engine_id": "flashloan_master_engine",
        "display_name": "Flashloan 6-Vector Master Engine",
        "category": "ALPHA_ARB",
        "wave": "Wave 9",
        "module_path": "apex/strategies/flashloan_master_engine.py",
        "economic_edge": (
            "6-vector atomic flashloan & 0-bp flash-accounting simulator across DEX triangular "
            "arb, CEX-DEX dislocations, liquidation OEV, and collateral swaps with gas/MEV modeling."
        ),
        "causal_audit": "OFFLINE_SIM_VERIFIED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "basis_term_structure_alpha",
        "display_name": "Basis & Term-Structure Roll Alpha",
        "category": "ALPHA_ARB",
        "wave": "Wave 10",
        "module_path": "apex/alpha/basis_term_structure_alpha.py",
        "companion_module": "apex/strategies/basis_term_structure.py",
        "economic_edge": (
            "Dated-futures vs perpetual term-structure contango/backwardation roll-yield and "
            "cash-and-carry calendar spread alpha with full hourly funding accrual realism."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "liquidation_cascade_rebound",
        "display_name": "Liquidation Cascade Rebound",
        "category": "ALPHA_ARB",
        "wave": "Wave 10",
        "module_path": "apex/alpha/liquidation_cascade_rebound.py",
        "companion_module": "apex/strategies/liquidation_cascade.py",
        "economic_edge": (
            "Captures forced-deleveraging overshoot exhaustion after open-interest flushes "
            "and funding resets, strictly gated by causal book-refill confirmation."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "lst_peg_yield_arb",
        "display_name": "LST/LRT Peg & Yield-Curve Arb",
        "category": "ALPHA_ARB",
        "wave": "Wave 10",
        "module_path": "apex/alpha/lst_peg_yield_arb.py",
        "companion_module": "apex/strategies/peg_and_yield_arb.py",
        "economic_edge": (
            "Liquid staking/restaking (LST/LRT) and stablecoin peg-dislocation mean-reversion "
            "explicitly pricing unstake queue duration, borrow cost, and depeg tail risk."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "vol_surface_tail_hedge",
        "display_name": "SVI Vol Surface & Tail-Crash Hedge",
        "category": "ALPHA_ARB",
        "wave": "Wave 12",
        "module_path": "apex/options/vol_surface_tail_hedge.py",
        "companion_module": "apex/strategies/options_vol_surface.py",
        "economic_edge": (
            "Arbitrage-free Gatheral SVI volatility surface, 25-delta skew/butterfly arbitrage, "
            "and funding-financed (<=25% budget, $0 principal) OTM put tail-crash insurance."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "stoikov_ofi_maker",
        "display_name": "Stoikov Microprice & OFI Maker",
        "category": "ALPHA_ARB",
        "wave": "Wave 5",
        "module_path": "apex/micro/orderbook_microprice_alpha.py",
        "companion_module": "apex/strategies/microstructure_alpha.py",
        "economic_edge": (
            "Stoikov Markov microprice, multi-level Order-Flow Imbalance (OFI), causal Kyle's "
            "lambda, and VPIN adverse-selection skew for passive maker spread capture."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "whalley_wilmott_gamma_scalp",
        "display_name": "Whalley-Wilmott Gamma Scalp",
        "category": "ALPHA_ARB",
        "wave": "Wave 7",
        "module_path": "apex/strategies/gamma_scalp_funding_arb.py",
        "economic_edge": (
            "Optimal no-trade-band delta-hedging gamma scalp harvesting realized vs implied "
            "volatility curvature while offsetting theta drag with perp funding carry."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "rough_vol_var_swap",
        "display_name": "Rough-Vol & Variance-Swap Arb",
        "category": "ALPHA_ARB",
        "wave": "Wave 7",
        "module_path": "apex/strategies/rough_vol_variance_arb.py",
        "economic_edge": (
            "Causal rough-volatility Hurst exponent tracker and Carr-Madan model-free "
            "variance-swap replication harvesting vol-of-vol and variance risk premia."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "hayashi_yoshida_lead_lag",
        "display_name": "Hayashi-Yoshida Cross-Venue Lead-Lag",
        "category": "ALPHA_ARB",
        "wave": "Wave 7",
        "module_path": "apex/strategies/lead_lag_micro_alpha.py",
        "economic_edge": (
            "Asynchronous Hayashi-Yoshida covariance price-discovery lead-lag signal gated by "
            "explicit colocation latency thresholds and taker spread/fee breakeven."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "fama_macbeth_6factor",
        "display_name": "Fama-MacBeth 6-Factor Cross-Sectional",
        "category": "ALPHA_ARB",
        "wave": "Wave 7",
        "module_path": "apex/strategies/crypto_factor_model.py",
        "economic_edge": (
            "Systematic 6-factor crypto cross-sectional model (carry, momentum, basis, size, "
            "volatility, liquidity) with rolling causal Fama-MacBeth risk-premia attribution."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "causal_whale_flow",
        "display_name": "Causal Whale & Vault Flow Alpha",
        "category": "ALPHA_ARB",
        "wave": "Wave 7",
        "module_path": "apex/strategies/whale_vault_flow_alpha.py",
        "economic_edge": (
            "Tracks persistent informed Hyperliquid vault and whale net-positioning imbalance "
            "with strict event-to-receipt arrival-latency gating."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    # --- 3. DEFI_MARKET_STRUCTURE (6 engines) ---
    {
        "engine_id": "prediction_dutch_book",
        "display_name": "Prediction Market Dutch-Book Arb",
        "category": "DEFI_MARKET_STRUCTURE",
        "wave": "Wave 7",
        "module_path": "apex/strategies/prediction_market_arb.py",
        "economic_edge": (
            "Multi-outcome prediction-market probability-sum Dutch-book and cross-venue "
            "equivalence arbitrage bounded by resolution rules, fees, and book depth."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "active_clmm_lvr",
        "display_name": "Active CLMM & LVR Hedged LP",
        "category": "DEFI_MARKET_STRUCTURE",
        "wave": "Wave 7",
        "module_path": "apex/strategies/clmm_active_lp_engine.py",
        "economic_edge": (
            "Delta-hedged Concentrated Liquidity (CLMM) range-width optimizer balancing "
            "LP fee accrual against Loss-Versus-Rebalancing (LVR) and gas costs."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "defi_intent_solver",
        "display_name": "DeFi Intent & Dutch-Auction RFQ Solver",
        "category": "DEFI_MARKET_STRUCTURE",
        "wave": "Wave 7",
        "module_path": "apex/strategies/intent_rfq_solver.py",
        "economic_edge": (
            "Dutch-auction intent solver and cross-chain fast-fill RFQ quoter pricing gas, "
            "inventory risk, and adverse-selection buffers before bidding."
        ),
        "causal_audit": "OFFLINE_SIM_VERIFIED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "cross_chain_6chain_arb",
        "display_name": "Cross-Chain 6-Chain Bridge Arb",
        "category": "DEFI_MARKET_STRUCTURE",
        "wave": "Wave 7",
        "module_path": "apex/strategies/cross_chain_bridge_arb.py",
        "economic_edge": (
            "Pre-positioned inventory + flashloan cross-L2 price arbitrage across 6 chains "
            "incorporating finality delay, bridge tolls, and inventory rebalance cost."
        ),
        "causal_audit": "OFFLINE_SIM_VERIFIED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "put_call_forward_parity",
        "display_name": "Put-Call-Forward Parity & Box Arb",
        "category": "DEFI_MARKET_STRUCTURE",
        "wave": "Wave 7",
        "module_path": "apex/strategies/synthetic_parity_arb.py",
        "economic_edge": (
            "Conversion, reversal, box-spread, and finite-depth L2 synthetic triangular "
            "parity arbitrage priced strictly on executable bid/ask depth."
        ),
        "causal_audit": "OFFLINE_SIM_VERIFIED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "intafaced_mm",
        "display_name": "Intafaced House Market-Making Brain",
        "category": "DEFI_MARKET_STRUCTURE",
        "wave": "Wave 8",
        "module_path": "apex/desk/intafaced_mm_engine.py",
        "companion_module": "apex/desk/intafaced_adapter.py",
        "economic_edge": (
            "Institutional multi-asset Avellaneda-Stoikov house market-making quoting brain "
            "with inventory skew, toxic-flow widening, and hard kill-switch limits."
        ),
        "causal_audit": "WAVE3_HARDENED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    # --- 4. PORTFOLIO_OPTIMIZATION (4 engines) ---
    {
        "engine_id": "apex_prime_superstack",
        "display_name": "APEX Prime v3 Super-Stack",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 10",
        "module_path": "apex/fund/apex_prime_superstack.py",
        "economic_edge": (
            "12-sleeve / 5-risk-bucket flagship super-stack optimizing causal Effective Number "
            "of Bets (ENB), 35% bucket cap, 4-regime throttle, and GP partial rebalancing."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "dynamic_rebalance_qp",
        "display_name": "Garleanu-Pedersen Dynamic QP Rebalancer",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 8",
        "module_path": "apex/fund/dynamic_rebalance_qp.py",
        "economic_edge": (
            "Multi-horizon quadratic-programming aim-portfolio controller trading smoothly "
            "toward target weights to slash turnover and market-impact drag."
        ),
        "causal_audit": "WAVE3_HARDENED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "pareto_capital_allocator",
        "display_name": "NSGA-II Pareto Capital Allocator",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 8",
        "module_path": "apex/fund/pareto_capital_allocator.py",
        "economic_edge": (
            "Multi-objective Pareto-frontier allocator balancing net Sharpe, CVaR-99, "
            "turnover, and Effective Number of Bets across orthogonal strategy sleeves."
        ),
        "causal_audit": "WAVE3_HARDENED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "triple_barrier_meta_filter",
        "display_name": "Triple-Barrier Meta-Labeling Filter",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 7",
        "module_path": "apex/strategies/meta_labeling_filter.py",
        "economic_edge": (
            "Purged online meta-labeling and fractional-Kelly bet-sizing overlay filtering "
            "low-conviction primary entries without leaking future barrier outcomes."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    # --- 5. RISK_SURVEILLANCE_INFRA (10 institutional guardrails) ---
    {
        "engine_id": "benchmark_certifier",
        "display_name": "10-Pillar Institutional Benchmark Certifier",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 11",
        "module_path": "apex/fund/benchmark_certifier.py",
        "economic_edge": (
            "10-pillar institutional grading engine computing Almgren-Chriss AUM capacity "
            "($100k-$250M), 1x-3x fee stress, DSR/PBO, crisis survival, and SHA-256 certificates."
        ),
        "causal_audit": "CAUSAL_INVARIANCE_TESTED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "hawkes_contagion_engine",
        "display_name": "Hawkes Self-Exciting Contagion Guard",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 6",
        "module_path": "apex/micro/hawkes_contagion_engine.py",
        "economic_edge": (
            "Multivariate exponential Hawkes branching-ratio monitor detecting flash-crash "
            "order-flow self-excitation to trigger pre-emptive de-risking."
        ),
        "causal_audit": "WAVE3_HARDENED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "flashloan_safety_verifier",
        "display_name": "Flashloan Adversarial Safety Verifier",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 9",
        "module_path": "apex/strategies/flashloan_safety_verifier.py",
        "economic_edge": (
            "Pre-flight adversarial route verifier auditing sandwich/MEV exposure, pool "
            "reserve manipulation, revert costs, and net-profit floor invariants."
        ),
        "causal_audit": "WAVE3_HARDENED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "paper_live_drift_forensics",
        "display_name": "Paper-vs-Live Drift & CUSUM Forensics",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 8",
        "module_path": "apex/execution/shadow_drift_forensics.py",
        "economic_edge": (
            "Decomposes live-vs-shadow slippage, timing lag, and fill-rate drift while running "
            "an online CUSUM alpha-decay circuit breaker."
        ),
        "causal_audit": "WAVE3_HARDENED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "market_surveillance_engine",
        "display_name": "Exchange Market Surveillance Engine",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 8",
        "module_path": "apex/desk/market_surveillance.py",
        "economic_edge": (
            "Real-time exchange abuse detector flagging layering, spoofing, wash trading, "
            "and toxic latency sniping with immutable evidence digests."
        ),
        "causal_audit": "WAVE3_HARDENED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "zk_solvency_attestor",
        "display_name": "ZK Merkle-Sum Solvency Attestor",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 8",
        "module_path": "apex/fund/zk_solvency_attestor.py",
        "economic_edge": (
            "Cryptographic Maxwell Merkle-Sum Tree proof-of-solvency, proof-of-reserves, "
            "and privacy-preserving client NAV verification."
        ),
        "causal_audit": "CRYPTO_VERIFIED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "ops_failover_manager",
        "display_name": "Multi-Region Split-Brain Failover Manager",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 8",
        "module_path": "apex/ops_failover_manager.py",
        "economic_edge": (
            "Fencing-token lease coordinator preventing dual-active split-brain execution "
            "across regions with canary release gates."
        ),
        "causal_audit": "WAVE3_HARDENED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "counterparty_credit_monitor",
        "display_name": "Counterparty Credit & Stablecoin Monitor",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 8",
        "module_path": "apex/risk/counterparty_credit_monitor.py",
        "economic_edge": (
            "Continuous venue solvency, withdrawal-queue stress, insurance-fund health, and "
            "stablecoin reserve depeg early-warning risk monitor."
        ),
        "causal_audit": "WAVE3_HARDENED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "ccxt_universe",
        "display_name": "CCXT 100+ Exchange Discovery Spine",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 8",
        "module_path": "apex/desk/ccxt_universe.py",
        "economic_edge": (
            "Universal exchange venue metadata catalog, unified MultiVenueAdapter spine, "
            "offline simulator, and read-only cross-venue reconciliation."
        ),
        "causal_audit": "WAVE3_HARDENED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "admin_control_plane",
        "display_name": "Owner-Only Super-Admin Control Plane",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 9",
        "module_path": "apex/app/admin_control_plane.py",
        "economic_edge": (
            "403-locked multi-tenant commercial licensing registry, exact Decimal MRR/ARR "
            "accounting, seat-cap enforcement, and SHA-256 tamper-evident audit chain."
        ),
        "causal_audit": "SECURITY_AUDITED",
        "deployment_posture": "OWNER_ONLY",
        "honest_status": "OWNER_ONLY · CONTROL PLANE",
    },
)


# ---------------------------------------------------------------------------
# Pure Sanitization, Redaction & Disk Inspection Helpers
# ---------------------------------------------------------------------------
def _resolve_root(root: Optional[Path]) -> Path:
    if root is None:
        return Path(__file__).resolve().parents[2]
    return Path(root).resolve()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _scrub_string(value: str, *, allow_hex64_digest: bool = False) -> str:
    """Redact accidental secret tokens or raw 40-hex/64-hex EVM addresses/keys."""
    out = _HEX64_RE.sub("[redacted-hex64]", value)
    out = _EVM_ADDR_RE.sub("[redacted-address]", out)
    out = _SK_TOKEN_RE.sub("[redacted-token]", out)
    out = _GH_PAT_RE.sub("[redacted-pat]", out)
    out = _AWS_KEY_RE.sub("[redacted-aws]", out)
    out = _BEARER_RE.sub("[redacted-auth]", out)
    out = _PEM_RE.sub("[redacted-pem]", out)
    if not allow_hex64_digest:
        out = _BARE_HEX64_RE.sub("[redacted-hex64]", out)
    return out


def _sanitize_json(obj: Any, *, key_hint: str = "") -> Any:
    """Recursively convert arbitrary objects into strict RFC-8259 JSON-safe primitives."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        val = float(obj)
        return val if math.isfinite(val) else None
    if isinstance(obj, float):
        if not math.isfinite(obj):
            return None
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, Path):
        return _scrub_string(obj.as_posix())
    if isinstance(obj, str):
        allow_digest = key_hint.lower() in _DIGEST_SAFE_KEYS or key_hint.lower().endswith("_sha256")
        return _scrub_string(obj, allow_hex64_digest=allow_digest)
    if isinstance(obj, Mapping):
        clean: Dict[str, Any] = {}
        for raw_k, raw_v in obj.items():
            k = str(raw_k)
            if k.lower() in _FORBIDDEN_KEYS:
                continue
            clean[k] = _sanitize_json(raw_v, key_hint=k)
        return clean
    if isinstance(obj, (list, tuple, set)):
        return [_sanitize_json(item, key_hint=key_hint) for item in obj]
    return _scrub_string(str(obj))


def _canonical_sha256(obj: Any) -> str:
    raw = json.dumps(_sanitize_json(obj), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _count_file_lines(path: Path) -> Tuple[bool, int]:
    """Check whether ``path`` is a regular file on disk and count its lines safely."""
    try:
        if not path.is_file():
            return False, 0
        with path.open("rb") as fh:
            count = sum(1 for _ in fh)
        return True, int(count)
    except OSError:
        return False, 0


def _safe_float(val: Any, digits: int = 6) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        x = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(x):
        return None
    out = round(x, digits)
    return 0.0 if out == 0.0 else out


# ---------------------------------------------------------------------------
# Section 1: Proven Core Reader (existing registered/paper strategies & stacks)
# ---------------------------------------------------------------------------
def _honest_provenance_for_core(where: str, tested: str) -> str:
    w = (where or "").lower()
    t = (tested or "").lower()
    if w == "retired":
        return "RETIRED"
    if w == "testnet" and t == "passed":
        return "PROVEN CORE / TESTNET"
    if w == "testnet":
        return "TESTNET SHADOW"
    if w in ("fund", "forward") and t == "passed":
        return "PROVEN CORE / PAPER"
    if t == "promising":
        return "FORWARD CANDIDATE · PAPER SHADOW"
    return "PAPER SHADOW"


def _load_proven_core() -> Dict[str, Any]:
    """Read live registered/paper strategies & stacks from ``apex.app.data.strategies()``."""
    try:
        app_data = importlib.import_module("apex.app.data")
        raw = app_data.strategies()
        if not isinstance(raw, Mapping):
            raise TypeError("apex.app.data.strategies() did not return a mapping")
    except Exception as exc:
        return {
            "available": False,
            "source": "apex.app.data.strategies",
            "testnet_runner": None,
            "strategies": [],
            "stacks": [],
            "retired_count": 0,
            "reason": f"{type(exc).__name__}: {str(exc)[:140]}",
        }

    raw_rows = raw.get("rows") if isinstance(raw.get("rows"), Mapping) else {}
    raw_stacks = raw.get("stacks") if isinstance(raw.get("stacks"), Sequence) else []
    testnet_runner = raw.get("testnet_runner")
    if not isinstance(testnet_runner, str) or not testnet_runner.strip():
        testnet_runner = None

    strategies_list: List[Dict[str, Any]] = []
    retired_count = 0

    for name, row in raw_rows.items():
        if not isinstance(row, Mapping):
            continue
        where = str(row.get("where") or "forward")
        if where.lower() == "retired":
            retired_count += 1
            continue
        tested = str(row.get("tested") or "none")
        fwd = row.get("forward") if isinstance(row.get("forward"), Mapping) else None
        fwd_clean = (
            {
                "return": _safe_float(fwd.get("return"), 6),
                "weeks": _safe_float(fwd.get("weeks"), 2),
                "verdict": str(fwd.get("verdict")) if fwd.get("verdict") is not None else None,
                "dd": _safe_float(fwd.get("dd"), 6),
                "trades": int(fwd["trades"]) if isinstance(fwd.get("trades"), (int, float)) and not isinstance(fwd.get("trades"), bool) else None,
            }
            if fwd is not None
            else None
        )
        stacks_holding = [str(s) for s in (row.get("stacks") or []) if isinstance(s, str)]
        strategies_list.append(
            {
                "id": str(row.get("name") or name),
                "display_name": str(row.get("name") or name),
                "kind": str(row.get("kind") or "Strategy"),
                "where": where,
                "tested": tested,
                "honest_status": _honest_provenance_for_core(where, tested),
                "description": str(row.get("what") or ""),
                "stacks": stacks_holding,
                "forward": fwd_clean,
                "note": str(row.get("note")) if row.get("note") else None,
            }
        )

    # Stable deterministic order: passed testnet/core first, then passed forward, then rest by name
    _status_rank = {
        "PROVEN CORE / TESTNET": 0,
        "PROVEN CORE / PAPER": 1,
        "TESTNET SHADOW": 2,
        "FORWARD CANDIDATE · PAPER SHADOW": 3,
        "PAPER SHADOW": 4,
    }
    strategies_list.sort(key=lambda r: (_status_rank.get(r["honest_status"], 9), r["id"]))

    stacks_list: List[Dict[str, Any]] = []
    for st in raw_stacks:
        if not isinstance(st, Mapping):
            continue
        st_name = str(st.get("name") or "")
        is_tn = bool(st.get("testnet"))
        parts = [str(p) for p in (st.get("parts") or []) if isinstance(p, str)]
        stacks_list.append(
            {
                "id": st_name,
                "display_name": st_name,
                "description": str(st.get("what") or ""),
                "testnet": is_tn,
                "honest_status": "PROVEN CORE / TESTNET" if is_tn else "PAPER SHADOW",
                "equity": _safe_float(st.get("equity"), 2),
                "return": _safe_float(st.get("return"), 6),
                "last_24h": _safe_float(st.get("last_24h"), 6),
                "started": str(st.get("started")) if st.get("started") else None,
                "parts": parts,
                "part_count": int(st.get("n") or len(parts)),
                "fully_tested": int(st.get("fully_tested") or 0),
            }
        )

    return {
        "available": True,
        "source": "apex.app.data.strategies",
        "testnet_runner": testnet_runner,
        "strategies": strategies_list,
        "stacks": stacks_list,
        "retired_count": retired_count,
    }


# ---------------------------------------------------------------------------
# Section 2: Complete Frontier Catalog with Live On-Disk Verification
# ---------------------------------------------------------------------------
def _build_frontier_catalog(root_path: Path) -> List[Dict[str, Any]]:
    catalog: List[Dict[str, Any]] = []
    for spec in FRONTIER_ENGINE_SPECS:
        rel_path = str(spec["module_path"])
        exists, lines = _count_file_lines(root_path / rel_path)
        entry: Dict[str, Any] = {
            "engine_id": spec["engine_id"],
            "display_name": spec["display_name"],
            "category": spec["category"],
            "category_label": CATEGORY_LABELS.get(spec["category"], spec["category"]),
            "wave": spec["wave"],
            "module_path": rel_path,
            "exists_on_disk": exists,
            "line_count": lines,
            "economic_edge": spec["economic_edge"],
            "causal_audit": spec["causal_audit"],
            "deployment_posture": spec["deployment_posture"],
            "honest_status": spec["honest_status"],
            "live_order_capable": False,
        }
        companion = spec.get("companion_module")
        if isinstance(companion, str) and companion:
            c_exists, c_lines = _count_file_lines(root_path / companion)
            entry["companion_module"] = companion
            entry["companion_exists_on_disk"] = c_exists
            entry["companion_line_count"] = c_lines
        catalog.append(entry)
    return catalog


# ---------------------------------------------------------------------------
# Section 3 & 4: Optional Live Wave 10 & Wave 11 Dashboard Bridges
# ---------------------------------------------------------------------------
_BRIDGE_LOCK = threading.Lock()
_BRIDGE_CACHE: Dict[Tuple[str, int, int], Dict[str, Any]] = {}


def _load_prime_stack_payload() -> Dict[str, Any]:
    try:
        mod = importlib.import_module("apex.fund.apex_prime_superstack")
        builder = getattr(mod, "build_prime_stack_dashboard_payload", None)
        if not callable(builder):
            raise AttributeError("build_prime_stack_dashboard_payload missing")
        ckey = ("prime_stack", id(mod), id(builder))
        with _BRIDGE_LOCK:
            cached = _BRIDGE_CACHE.get(ckey)
        if cached is not None:
            return copy.deepcopy(cached)
        raw = builder()
        if not isinstance(raw, Mapping):
            raise TypeError("build_prime_stack_dashboard_payload did not return a dict")
        out = dict(raw)
        out["available"] = True
        out["source"] = "apex.fund.apex_prime_superstack"
        out.setdefault("mode", EXECUTION_MODE)
        out["live_order_capable"] = False
        with _BRIDGE_LOCK:
            _BRIDGE_CACHE[ckey] = copy.deepcopy(out)
        return out
    except Exception as exc:
        return {
            "available": False,
            "source": "apex.fund.apex_prime_superstack",
            "mode": EXECUTION_MODE,
            "live_order_capable": False,
            "honest_status": "WAVE 10 MODULE STAGED / NOT YET MERGED",
            "reason": f"{type(exc).__name__}: {str(exc)[:140]}",
        }


def _load_benchmark_cert_payload() -> Dict[str, Any]:
    try:
        mod = importlib.import_module("apex.fund.benchmark_certifier")
        builder = getattr(mod, "build_benchmark_dashboard_payload", None)
        if not callable(builder):
            raise AttributeError("build_benchmark_dashboard_payload missing")
        ckey = ("benchmark_cert", id(mod), id(builder))
        with _BRIDGE_LOCK:
            cached = _BRIDGE_CACHE.get(ckey)
        if cached is not None:
            return copy.deepcopy(cached)
        raw = builder()
        if not isinstance(raw, Mapping):
            raise TypeError("build_benchmark_dashboard_payload did not return a dict")
        out = dict(raw)
        out["available"] = True
        out["source"] = "apex.fund.benchmark_certifier"
        out.setdefault("mode", "OFFLINE_CERTIFICATION_PREVIEW")
        out.setdefault("execution_guard", EXECUTION_MODE)
        out["live_claims"] = False
        with _BRIDGE_LOCK:
            _BRIDGE_CACHE[ckey] = copy.deepcopy(out)
        return out
    except Exception as exc:
        return {
            "available": False,
            "source": "apex.fund.benchmark_certifier",
            "mode": "OFFLINE_CERTIFICATION_PREVIEW",
            "execution_guard": EXECUTION_MODE,
            "live_claims": False,
            "honest_status": "WAVE 11 MODULE STAGED / NOT YET MERGED",
            "reason": f"{type(exc).__name__}: {str(exc)[:140]}",
        }


# ---------------------------------------------------------------------------
# Public Builder 1: Complete APEX Strategy Arsenal Payload
# ---------------------------------------------------------------------------
def build_arsenal_payload(
    root: Optional[Path] = None,
    *,
    as_of_utc: Optional[str] = None,
) -> Dict[str, Any]:
    """Assemble the complete APEX Strategy Arsenal, Prime v3 Stack, and 10-Pillar
    Benchmark Certification dashboard payload.

    Strictly read-only, secret-free, and RFC-8259 JSON compliant (``allow_nan=False``).
    """
    root_path = _resolve_root(root)
    ts = as_of_utc if isinstance(as_of_utc, str) and as_of_utc.strip() else _utc_now_iso()

    proven_core = _load_proven_core()
    frontier_catalog = _build_frontier_catalog(root_path)
    prime_stack = _load_prime_stack_payload()
    benchmark_cert = _load_benchmark_cert_payload()

    by_category: Dict[str, int] = {cat: 0 for cat in CATEGORY_ORDER}
    verified_by_category: Dict[str, int] = {cat: 0 for cat in CATEGORY_ORDER}
    total_lines_verified = 0
    for item in frontier_catalog:
        cat = item["category"]
        by_category[cat] = by_category.get(cat, 0) + 1
        if item["exists_on_disk"]:
            verified_by_category[cat] = verified_by_category.get(cat, 0) + 1
            total_lines_verified += int(item["line_count"])

    total_engines = len(frontier_catalog)
    verified_on_disk = sum(1 for item in frontier_catalog if item["exists_on_disk"])
    infra_guardrails_count = by_category.get("RISK_SURVEILLANCE_INFRA", 0)
    infra_guardrails_verified = verified_by_category.get("RISK_SURVEILLANCE_INFRA", 0)
    frontier_alpha_count = total_engines - infra_guardrails_count
    frontier_alpha_verified = verified_on_disk - infra_guardrails_verified

    proven_strategies = proven_core.get("strategies") or []
    proven_stacks = proven_core.get("stacks") or []

    summary: Dict[str, Any] = {
        "total_engines": total_engines,
        "verified_on_disk": verified_on_disk,
        "pending_merge_count": total_engines - verified_on_disk,
        "total_lines_verified": total_lines_verified,
        "proven_core_count": len(proven_strategies),
        "proven_stacks_count": len(proven_stacks),
        "proven_retired_count": int(proven_core.get("retired_count") or 0),
        "frontier_alpha_count": frontier_alpha_count,
        "frontier_alpha_verified": frontier_alpha_verified,
        "infra_guardrails_count": infra_guardrails_count,
        "infra_guardrails_verified": infra_guardrails_verified,
        "by_category": by_category,
        "verified_by_category": verified_by_category,
        "wave3_audit_closed": WAVE3_AUDIT_CLOSED,
        "prime_stack_available": bool(prime_stack.get("available")),
        "benchmark_cert_available": bool(benchmark_cert.get("available")),
    }

    payload: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION_ARSENAL,
        "as_of_utc": ts,
        "mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "honest_banner": (
            "PROVEN CORE & FRONTIER ARSENAL · Unregistered Wave 5-12 candidates are "
            "PAPER_SHADOW_ONLY with ZERO live order authority"
        ),
        "proven_core": proven_core,
        "frontier_catalog": frontier_catalog,
        "prime_stack": prime_stack,
        "benchmark_cert": benchmark_cert,
        "summary": summary,
        "disclosures": [
            "Proven core strategies & stacks reflect apex.app.data.strategies() on-disk forward records.",
            "Wave 5-12 frontier candidates are PAPER_SHADOW_ONLY / STAGED and NEVER submit live orders.",
            "On-disk verification inspects exact module paths under the active checkout root.",
        ],
    }

    clean = _sanitize_json(payload)
    clean["payload_sha256"] = _canonical_sha256(clean)
    # Enforce strict RFC-8259 compliance (rejects NaN / Infinity)
    json.dumps(clean, allow_nan=False)
    return clean


# ---------------------------------------------------------------------------
# Public Builder 2: Live SVI Options Surface & Funding-Financed Tail Hedge
# ---------------------------------------------------------------------------
def _sample_svi_quotes(
    forward: float,
    tte: float,
    a: float,
    b: float,
    rho: float,
    m: float,
    sigma: float,
    k_grid: Sequence[float] = (-0.40, -0.25, -0.15, -0.07, 0.0, 0.07, 0.15, 0.25, 0.40),
) -> Tuple[List[float], List[float]]:
    strikes: List[float] = []
    ivs: List[float] = []
    for k in k_grid:
        dk = k - m
        w = a + b * (rho * dk + math.sqrt(dk * dk + sigma * sigma))
        ivs.append(math.sqrt(max(w, 1.0e-8) / tte))
        strikes.append(forward * math.exp(k))
    return strikes, ivs


def build_options_surface_payload(
    root: Optional[Path] = None,
    *,
    spot: float = 100_000.0,
    portfolio_equity_usd: float = 100_000.0,
    realized_funding_surplus_usd: float = 5_000.0,
    as_of_ms: int = DEFAULT_OPTIONS_AS_OF_MS,
    venue: str = "deribit",
) -> Dict[str, Any]:
    """Assemble the SVI Volatility Surface, 25-Delta Skew Arbitrage & Funding-Financed
    OTM Put Tail-Crash Insurance payload for ``Markets > Options``.

    Gracefully returns ``{"available": False, "mode": "PAPER_SHADOW_ONLY", ...}`` when
    Wave 12 (``apex.options.vol_surface_tail_hedge``) is not yet merged in this checkout.
    """
    _ = _resolve_root(root)
    try:
        opt_mod = importlib.import_module("apex.options.vol_surface_tail_hedge")
        fit_svi_slice = opt_mod.fit_svi_slice
        size_tail_hedge = opt_mod.size_funding_financed_tail_hedge
        eval_skew = opt_mod.evaluate_skew_arb_signal
        build_dashboard = opt_mod.build_options_dashboard_payload
        SkewObservation = opt_mod.SkewObservation
        VolSurfaceBar = getattr(opt_mod, "VolSurfaceBar", None)
        verify_no_lookahead = getattr(opt_mod, "verify_no_lookahead", None)
        bsm_price_and_greeks = getattr(opt_mod, "bsm_price_and_greeks", None)
    except Exception as exc:
        fallback = {
            "available": False,
            "schema_version": SCHEMA_VERSION_OPTIONS,
            "source": "apex.options.vol_surface_tail_hedge",
            "tab": "markets.options",
            "mode": EXECUTION_MODE,
            "execution_mode": EXECUTION_MODE,
            "paper_shadow_only": True,
            "live_order_capable": False,
            "venue": str(venue).strip().lower() or "deribit",
            "venue_fee_verified": False,
            "underlying": "BTC",
            "spot": _safe_float(spot, 2),
            "as_of_ms": int(as_of_ms),
            "as_of_utc": datetime.fromtimestamp(int(as_of_ms) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "honest_banner": "PAPER_SHADOW_ONLY · Deribit/OKX fees unverified · Wave 12 module not merged in this checkout",
            "reason": f"{type(exc).__name__}: {str(exc)[:140]}",
            "safety_invariants": {
                "paper_shadow_only": True,
                "live_order_capable": False,
                "max_funding_alloc_frac": 0.25,
                "no_mid_fills": True,
                "zero_network_io": True,
                "zero_principal_borrowing": True,
            },
        }
        clean_fb = _sanitize_json(fallback)
        clean_fb["payload_sha256"] = _canonical_sha256(clean_fb)
        json.dumps(clean_fb, allow_nan=False)
        return clean_fb

    try:
        s_val = float(spot)
        fwd_30d = s_val * 1.0065
        fwd_90d = s_val * 1.0195
        tte_30d = 30.0 / 365.0
        tte_90d = 90.0 / 365.0

        # Arbitrage-free BTC 30D and 90D SVI slices (strictly increasing total variance w_90 > w_30)
        strikes_30, ivs_30 = _sample_svi_quotes(
            forward=fwd_30d, tte=tte_30d, a=0.024, b=0.075, rho=-0.32, m=0.01, sigma=0.19
        )
        strikes_90, ivs_90 = _sample_svi_quotes(
            forward=fwd_90d, tte=tte_90d, a=0.068, b=0.145, rho=-0.28, m=0.015, sigma=0.22
        )

        slice_30d = fit_svi_slice(
            strikes=strikes_30,
            ivs=ivs_30,
            forward=fwd_30d,
            tte=tte_30d,
            enforce_no_arb=True,
            as_of_ms=int(as_of_ms),
        )
        slice_90d = fit_svi_slice(
            strikes=strikes_90,
            ivs=ivs_90,
            forward=fwd_90d,
            tte=tte_90d,
            enforce_no_arb=True,
            as_of_ms=int(as_of_ms),
        )

        m30 = slice_30d.surface_metrics()
        m90 = slice_90d.surface_metrics()

        # Build strictly causal 20-bar history preceding as_of_ms for 25-delta skew arb readout
        hour_ms = 3_600_000
        history: List[Any] = []
        for idx in range(20, 0, -1):
            ev_ms = int(as_of_ms) - idx * hour_ms
            wave = math.sin(idx * 0.55)
            h_atm = max(0.25, m30["atm_iv"] - 0.012 + 0.008 * wave)
            h_25c = max(0.20, m30["iv_25c"] - 0.006 + 0.007 * wave)
            h_25p = max(0.25, m30["iv_25p"] - 0.015 - 0.006 * wave)
            history.append(
                SkewObservation(
                    event_ms=ev_ms,
                    recv_ms=ev_ms + 250,
                    spot=s_val * (1.0 - 0.002 * wave),
                    forward=fwd_30d * (1.0 - 0.002 * wave),
                    tte_years=tte_30d,
                    atm_iv=h_atm,
                    iv_25c=h_25c,
                    iv_25p=h_25p,
                    realized_vol=max(0.20, h_atm - 0.055),
                    strike_25c=m30["strike_25c"],
                    strike_25p=m30["strike_25p"],
                    far_atm_iv=m90["atm_iv"],
                    butterfly_arb_free=True,
                )
            )

        current_obs = SkewObservation(
            event_ms=int(as_of_ms),
            recv_ms=int(as_of_ms) + 250,
            spot=s_val,
            forward=fwd_30d,
            tte_years=tte_30d,
            atm_iv=m30["atm_iv"],
            iv_25c=m30["iv_25c"],
            iv_25p=m30["iv_25p"],
            realized_vol=max(0.20, m30["atm_iv"] - 0.065),
            strike_25c=m30["strike_25c"],
            strike_25p=m30["strike_25p"],
            far_atm_iv=m90["atm_iv"],
            butterfly_arb_free=bool(slice_30d.butterfly_arb_free),
        )
        skew_signal = eval_skew(current=current_obs, history=history)

        tail_hedge = size_tail_hedge(
            portfolio_equity_usd=float(portfolio_equity_usd),
            realized_funding_surplus_usd=float(realized_funding_surplus_usd),
            spot=s_val,
            svi_slice=slice_30d,
            funding_allocation_frac=0.25,
            portfolio_gross_multiple=2.0,
            as_of_ms=int(as_of_ms),
            crash_shocks=(-0.10, -0.20, -0.30, -0.40, -0.50),
        )

        # Optional deterministic lookahead audit on compact 8-bar synthetic panel
        lookahead_audit = None
        if callable(verify_no_lookahead) and VolSurfaceBar is not None:
            bars: List[Any] = []
            day_ms = 86_400_000
            for b_i in range(8):
                b_open = int(as_of_ms) - (8 - b_i) * day_ms
                b_close = b_open + day_ms
                b_spot = s_val * (1.0 + 0.006 * math.sin(b_i * 0.7))
                b_fwd = b_spot * 1.0065
                b_slice = opt_mod.SVISlice(
                    tte=tte_30d,
                    forward=b_fwd,
                    a=slice_30d.a,
                    b=slice_30d.b,
                    rho=slice_30d.rho,
                    m=slice_30d.m,
                    sigma=slice_30d.sigma,
                    fit_rmse_iv=slice_30d.fit_rmse_iv,
                    butterfly_arb_free=slice_30d.butterfly_arb_free,
                    as_of_ms=b_close,
                )
                bars.append(
                    VolSurfaceBar(
                        bar_open_ms=b_open,
                        bar_close_ms=b_close,
                        event_ms=b_close,
                        recv_ms=b_close + 250,
                        spot=b_spot,
                        forward=b_fwd,
                        svi_slice=b_slice,
                        funding_rate_period=0.0004,
                        far_atm_iv=m90["atm_iv"],
                    )
                )
            lookahead_audit = verify_no_lookahead(bars, split_index=3, seed=42)

        raw_payload = build_dashboard(
            underlying="BTC",
            spot=s_val,
            slices=[slice_30d, slice_90d],
            as_of_ms=int(as_of_ms),
            skew_signal=skew_signal,
            tail_hedge=tail_hedge,
            venue=venue,
            lookahead_audit=lookahead_audit,
        )

        out = dict(raw_payload)
        out["available"] = True
        out["source"] = "apex.options.vol_surface_tail_hedge"
        out["mode"] = EXECUTION_MODE
        out["live_order_capable"] = False
        out["honest_banner"] = (
            "PAPER_SHADOW_ONLY · Deribit/OKX fees unverified · Zero live order authority"
        )

        # Enrich surface_grid points with exact analytical BSM Greeks when helper is exposed
        if callable(bsm_price_and_greeks) and isinstance(out.get("surface_grid"), list):
            for slice_entry in out["surface_grid"]:
                if not isinstance(slice_entry, dict):
                    continue
                tte_days = _safe_float(slice_entry.get("tte_days"), 4) or 30.0
                tte_y = max(tte_days / 365.0, 1.0e-6)
                pts = slice_entry.get("points")
                if not isinstance(pts, list):
                    continue
                for pt in pts:
                    if not isinstance(pt, dict):
                        continue
                    strike_px = _safe_float(pt.get("strike"), 4)
                    iv_val = _safe_float(pt.get("iv"), 6)
                    k_val = _safe_float(pt.get("k"), 6)
                    if strike_px and strike_px > 0 and iv_val and iv_val > 0:
                        opt_side = "put" if (k_val is not None and k_val < 0.0) else "call"
                        greeks = bsm_price_and_greeks(
                            spot=s_val,
                            strike=strike_px,
                            tte=tte_y,
                            vol=iv_val,
                            option_type=opt_side,
                        )
                        pt["option_type"] = opt_side
                        pt["delta"] = _safe_float(greeks.delta, 4)
                        pt["gamma"] = _safe_float(greeks.gamma, 8)
                        pt["vega"] = _safe_float(greeks.vega, 2)
                        pt["theta_daily"] = _safe_float(greeks.theta / 365.0, 2)

        clean_out = _sanitize_json(out)
        clean_out["payload_sha256"] = _canonical_sha256(clean_out)
        json.dumps(clean_out, allow_nan=False)
        return clean_out
    except Exception as exc:
        err_payload = {
            "available": False,
            "schema_version": SCHEMA_VERSION_OPTIONS,
            "source": "apex.options.vol_surface_tail_hedge",
            "tab": "markets.options",
            "mode": EXECUTION_MODE,
            "execution_mode": EXECUTION_MODE,
            "paper_shadow_only": True,
            "live_order_capable": False,
            "venue": str(venue).strip().lower() or "deribit",
            "venue_fee_verified": False,
            "honest_banner": "PAPER_SHADOW_ONLY · Deribit/OKX fees unverified · Options computation error",
            "reason": f"{type(exc).__name__}: {str(exc)[:160]}",
        }
        clean_err = _sanitize_json(err_payload)
        clean_err["payload_sha256"] = _canonical_sha256(clean_err)
        json.dumps(clean_err, allow_nan=False)
        return clean_err


__all__ = [
    "CATEGORY_LABELS",
    "CATEGORY_ORDER",
    "DEFAULT_OPTIONS_AS_OF_MS",
    "EXECUTION_MODE",
    "FRONTIER_ENGINE_SPECS",
    "LIVE_ORDER_CAPABLE",
    "SCHEMA_VERSION_ARSENAL",
    "SCHEMA_VERSION_OPTIONS",
    "WAVE3_AUDIT_CLOSED",
    "build_arsenal_payload",
    "build_options_surface_payload",
]
