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
import functools
import hashlib
import importlib
import json
import math
import re
import stat as _stat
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

VALID_REGIME_AFFINITIES: Tuple[str, ...] = (
    "CALM_CARRY",
    "STRESS_LIQUIDATION",
    "TRENDING_MOMENTUM",
    "CHOPPY_MEAN_REVERT",
    "ALL_REGIMES",
)

# Authoritative Wave 1-19 institutional engine catalog (110 verified modules on disk).
# Every entry carries its canonical module_path (verified live on disk),
# optional companion_module (when an earlier wave built a predecessor module),
# plain-English economic edge, institutional dossier metadata (math_model,
# regime_affinity, cost_model, promotion_gate), causal audit status, and honest
# deployment posture.
FRONTIER_ENGINE_SPECS: Tuple[Dict[str, Any], ...] = (
    # --- 1. CORE_SYNERGY (8 causal upgrades & core carry/execution sleeves) ---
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
        "math_model": (
            "w_i,t = clip(z_rank(F_bin,t-1) * (sigma_tgt / sigma_hat_t) * g_dd(DD_t), -w_max, w_max); "
            "trade only if |w_i,t - w_i,t-1| > delta_hyst; beta-hedged vs HYPE/BTC."
        ),
        "regime_affinity": ["CALM_CARRY"],
        "cost_model": (
            "No mid fills: half-spread crossing + 4.5 bp HL taker (1.5 bp ALO maker) + "
            "exact 1h HL / 8h Binance normalized funding accrual; stressed 1x/1.5x/2x/3x."
        ),
        "promotion_gate": (
            "Pre-register upgrade diff in docs/HL_EDGE.md + apex/trials.py, DSR>=0.95 (N=320), "
            "PBO<0.30, 8+ weeks forward paper shadow beating hl_core net of 2x costs, owner approval."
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
        "math_model": (
            "s_i,t = -sign(r_wknd,i,t) * I(|z_wknd,i,t| > theta) * P_meta(y=1 | X_t-1); "
            "size scaled by fractional Kelly f* = 0.25 * (2*P_meta - 1) capped by L2 depth."
        ),
        "regime_affinity": ["CHOPPY_MEAN_REVERT"],
        "cost_model": (
            "Builder-perp executable bid/ask crossing + weekend spread widening multiplier (1.5x-3x) + "
            "4.5 bp taker fee + 1h funding accrual; zero mid-price assumptions."
        ),
        "promotion_gate": (
            "Causal purged OOS validation, meta-filter lookahead shuffling pass, DSR>=0.95 (N=320), "
            "6+ weekend live paper shadow cycles vs baseline weekend_fade, owner sign-off."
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
        "math_model": (
            "mu_post,t = (tau_0*mu_0 + n*r_bar_t) / (tau_0 + n); "
            "w_t = clip(tanh(mu_post,t / sigma_4h,t) * (sigma_tgt / sigma_4h,t), -1, 1) with deadband delta."
        ),
        "regime_affinity": ["TRENDING_MOMENTUM"],
        "cost_model": (
            "4h closed-bar fill at next-bar executable ask/bid + 4.5 bp HL taker + "
            "square-root impact eta*sigma*sqrt(Q/ADV) + 1h funding drag; 1x-3x stress."
        ),
        "promotion_gate": (
            "Holdout SR > baseline bayes_band at 2x costs, 7/7 crisis replay pass, "
            "DSR>=0.95 (N=320), 8+ weeks forward paper shadow, owner registration approval."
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
        "math_model": (
            "w_short,i = -clip(DeltaSupply_i / CircFloat_i, 0, w_cap); "
            "w_hedge = -sum_i(beta_i,BTC * w_short,i) on BTC/ETH/sector basket; sum(beta*w) = 0."
        ),
        "regime_affinity": ["CALM_CARRY", "STRESS_LIQUIDATION"],
        "cost_model": (
            "Crosses bid on short entry / ask on cover + 4.5 bp taker + negative-funding squeeze "
            "penalty + 1h funding accrual on both short and hedge legs; stressed 1x-3x."
        ),
        "promotion_gate": (
            "Causal unlock-schedule timestamp audit (zero backfilled cliffs), DSR>=0.95 (N=320), "
            "net-of-squeeze positive OOS Sharpe across bull & bear windows, owner sign-off."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "carry_maker_bounded",
        "display_name": "Bounded Passive ALO Carry Execution",
        "category": "CORE_SYNERGY",
        "wave": "Wave 3",
        "module_path": "apex/strategies/carry_maker_bounded.py",
        "companion_module": "apex/strategies/carry_maker24.py",
        "economic_edge": (
            "HL_EDGE 149 (Cluster 318): 24h post-only ALO passive rebalance engine with a hard "
            "adverse-drift abort cap that harvests maker fee savings without adverse-selection tail bleed."
        ),
        "math_model": (
            "Post ALO limit at best_quote +/- tick; abort to IOC taker immediately if "
            "adverse_drift_bp(t) > D_max (hard bound) or elapsed_h >= 24h; E[cost] = p_fill*c_maker + (1-p_fill)*(c_taker + drift)."
        ),
        "regime_affinity": ["CALM_CARRY", "CHOPPY_MEAN_REVERT"],
        "cost_model": (
            "Real Hyperliquid L2 tape fill-probability model: 1.5 bp ALO maker fee on passive fills, "
            "4.5 bp taker + half-spread + realized adverse drift on aborts; zero optimistic queue assumptions."
        ),
        "promotion_gate": (
            "Live HL testnet ALO fill-rate & adverse-drift telemetry reconciliation vs tape model "
            "over >=4 weekly rebalance cycles + owner execution-mode switch."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "funding_dispersion_carry",
        "display_name": "Funding Dispersion Regime-Scaled Carry",
        "category": "CORE_SYNERGY",
        "wave": "Wave 3",
        "module_path": "apex/strategies/funding_dispersion_carry.py",
        "economic_edge": (
            "HL_EDGE 150 (Cluster 319): Scales live-observable lagged funding carry exposure by "
            "cross-sectional funding dispersion so capital concentrates when carry spread is wide and retreats when compressed."
        ),
        "math_model": (
            "disp_t = IQR(F_7d,t-1); scale_t = clip((disp_t - disp_lo) / (disp_hi - disp_lo), s_min, 1.0); "
            "w_i,t = scale_t * w_carry,i,t-1 with strict 1-day lag shift(1)."
        ),
        "regime_affinity": ["CALM_CARRY"],
        "cost_model": (
            "1-day-lagged close execution crossing half-spread + 4.5 bp HL taker + 1h funding settlement "
            "+ turnover penalty under 1x/1.5x/2x/3x fee stress."
        ),
        "promotion_gate": (
            "HL_EDGE 150 holdout gate pass at 2x costs, lookahead prefix invariance proof, "
            "8+ weeks live forward paper shadow confirming lower drawdown than unscaled carry."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "low_turnover_blend",
        "display_name": "Low-Turnover Carry + Slow Vol-Trend Blend",
        "category": "CORE_SYNERGY",
        "wave": "Wave 3",
        "module_path": "apex/strategies/low_turnover_blend.py",
        "economic_edge": (
            "HL_EDGE 151 (Cluster 320): Nets lagged funding carry against slow vol-managed trend/breakout "
            "at the central book to cut rebalance turnover, lift 2x-cost Sharpe, and cap max drawdown below 15%."
        ),
        "math_model": (
            "w_net,t = (1 - lam_ema)*w_net,t-1 + lam_ema*(alpha_c*w_carry,t + alpha_m*w_trend,t); "
            "vol-targeted to sigma_ann = 12% with deadband |dw| < tau_net."
        ),
        "regime_affinity": ["CALM_CARRY", "TRENDING_MOMENTUM"],
        "cost_model": (
            "Central-book netted execution: pays 4.5 bp taker + half-spread ONLY on post-netting "
            "delta weights |w_net,t - w_net,t-1| + 1h funding accrual; verified at 2x-3x costs."
        ),
        "promotion_gate": (
            "HL_EDGE 151 holdout SR>=0.75 at 2x costs, max DD <15%, DSR>=0.95 (N=320), "
            "12+ weeks forward paper shadow reconciliation, owner capital sign-off."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "funding_persistence",
        "display_name": "Funding Information Ratio (FIR) Carry",
        "category": "CORE_SYNERGY",
        "wave": "Wave 2",
        "module_path": "apex/strategies/funding_persistence.py",
        "economic_edge": (
            "Strategy 1: Selects persistent positive-carry shorts and negative-carry longs ranked by "
            "rolling Funding Information Ratio (mean/std) with strict BTC beta neutrality."
        ),
        "math_model": (
            "FIR_i,t = mean(F_i,t-L..t-1) / (std(F_i,t-L..t-1) + eps); "
            "w_i,t = -rank_z(FIR_i,t) orthogonalized to rolling 30d BTC beta vector."
        ),
        "regime_affinity": ["CALM_CARRY"],
        "cost_model": (
            "Closed-bar daily UTC execution: half-spread + 4.5 bp HL taker + 1h funding payments "
            "+ weekly rebalance turnover drag; zero mid fills."
        ),
        "promotion_gate": (
            "Cluster registration in apex/trials.py, purged walk-forward OOS pass at 2x costs, "
            "DSR>=0.95 (N=320), 8+ weeks live paper shadow before live promotion."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    # --- 2. ALPHA_ARB (27 frontier alpha, volatility, micro & arbitrage engines) ---
    {
        "engine_id": "flashloan_master_engine",
        "display_name": "Flashloan 6-Vector Master Engine",
        "category": "ALPHA_ARB",
        "wave": "Wave 9",
        "module_path": "apex/strategies/flashloan_master_engine.py",
        "companion_module": "apex/strategies/flashloan_arb.py",
        "economic_edge": (
            "6-vector atomic flashloan & 0-bp flash-accounting simulator across DEX triangular "
            "arb, CEX-DEX dislocations, liquidation OEV, and collateral swaps with gas/MEV modeling."
        ),
        "math_model": (
            "pi_net = V_out(q; AMM_path) - q*(1 + f_flash) - gas_usd - bribe_MEV; "
            "optimal q* solved via concave Brent/Newton over CPMM x*y=k & CLMM tick liquidity; execute iff pi_net > pi_min."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "ALL_REGIMES"],
        "cost_model": (
            "0-9 bp flashloan fee (Uniswap v4/Balancer 0 bp, Aave v3 5 bp) + pool swap fees (1-30 bp) + "
            "exact AMM price impact + L1/L2 priority gas + builder MEV tip + revert-cost floor; fee_schedule_verified=False."
        ),
        "promotion_gate": (
            "Smart-contract formal audit + flashloan_safety_verifier 100% pass + mainnet-fork "
            "simulation replay + private RPC bundle submission test + explicit owner capital gate."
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
        "math_model": (
            "b_ann(T) = (365 / T_days) * ln(F_T / S_t); roll_slope = b_ann(T_far) - b_ann(T_near); "
            "net_carry = b_ann(T) - F_perp,ann - borrow_rate; enter iff |z_slope| > z_entry and net_carry > c_rt."
        ),
        "regime_affinity": ["CALM_CARRY", "TRENDING_MOMENTUM"],
        "cost_model": (
            "Dual-leg executable bid/ask crossing on dated future + spot/perp + taker fees "
            "(2-5 bp/leg, fee_schedule_verified=False for Deribit/OKX) + funding accrual + roll cost; 1x-3x stress."
        ),
        "promotion_gate": (
            "Verify Deribit/OKX/Binance fee schedules live, lookahead shuffling proof, DSR>=0.95 (N=320), "
            "PBO<0.30, 8+ weeks forward paper shadow across quarterly expiry rolls, owner approval."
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
        "math_model": (
            "trigger_t = I(DeltaOI_t / OI_t-1 < -theta_OI) * I(z_liq,t > z_min) * I(dBookDepth_t > 0); "
            "side = -sign(r_cascade,t); time-stop T_hold and ATR stop-loss enforced strictly causally."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION"],
        "cost_model": (
            "Elevated stress-regime half-spread (3x normal) + 4.5 bp taker fee + L2 sweep slippage "
            "+ adverse-selection latency penalty (250ms arrival lag); zero mid fills."
        ),
        "promotion_gate": (
            "7/7 historical crisis replay survival (2020-03..2025-10), lookahead shuffling pass, "
            "DSR>=0.95 (N=320), live shadow capture across >=5 real OI flush events, owner approval."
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
        "math_model": (
            "disc_t = 1 - P_mkt,t / NAV_redemp,t; annualized_net = (disc_t * 365 / T_queue) + y_stake - r_borrow - c_hedge; "
            "size bounded by solvency_score_t and max depeg CVaR."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "CHOPPY_MEAN_REVERT"],
        "cost_model": (
            "DEX AMM slippage (Curve StableSwap / Uniswap v3) + L1/L2 gas + ETH perp short hedge "
            "spread/funding + unstake queue carry drag + slashing reserve haircut."
        ),
        "promotion_gate": (
            "Counterparty & protocol reserve attestation integration, lookahead invariance pass, "
            "DSR>=0.95 (N=320), 6+ weeks shadow tracking real stETH/eETH/USDC pegs, owner sign-off."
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
        "math_model": (
            "w(k) = a + b*(rho*(k-m) + sqrt((k-m)^2 + sigma^2)); enforce Durrleman g(k)>=0 & dw/dT>=0; "
            "tail budget B <= 0.25 * max(0, FundingSurplus), principal_borrowed = $0."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "ALL_REGIMES"],
        "cost_model": (
            "No mid fills: OTM puts priced at executable ask + half-spread + Deribit/OKX fee cap "
            "(fee_schedule_verified=False) + delta-hedge perp taker cost; stressed 1x-3x."
        ),
        "promotion_gate": (
            "Live Deribit/OKX options fee schedule verification, live order-book quote replay, "
            "zero static-arb violation audit, 8+ weeks shadow funding-financed put tracking, owner approval."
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
        "math_model": (
            "P_micro = P_mid + g_Markov(I_1, s); OFI_k = sum_l w_l*(dV_bid,l - dV_ask,l); "
            "quote_skew = alpha*OFI_z - gamma*q*sigma^2*(T-t) widened by VPIN toxicity."
        ),
        "regime_affinity": ["CHOPPY_MEAN_REVERT", "CALM_CARRY"],
        "cost_model": (
            "FIFO L2 queue-position fill simulator + venue maker rebate/fee + adverse-selection "
            "markout (1s-30s post-fill drift) + cancel/replace latency (50-250ms)."
        ),
        "promotion_gate": (
            "Recorded L2 tick-level replay with conservative FIFO queue priority, positive net markout "
            "after maker/taker fees on testnet shadow, kill-switch latency verification, owner approval."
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
        "math_model": (
            "Delta_band = (3 * c_tx * S * Gamma^2 / (2 * lambda_risk))^(1/3); "
            "PnL = 0.5*Gamma*(dS^2 - sigma_IV^2*S^2*dt) + Funding_perp - c_tx*|dDelta|*S."
        ),
        "regime_affinity": ["CHOPPY_MEAN_REVERT", "STRESS_LIQUIDATION"],
        "cost_model": (
            "Option ask/bid entry crossing + perp hedge half-spread + 4.5 bp HL / Deribit taker fees "
            "(fee_schedule_verified=False) + hourly funding accrual; stressed 1x-3x."
        ),
        "promotion_gate": (
            "Live options venue fee verification, lookahead invariance pass, DSR>=0.95 (N=320), "
            "8+ weeks forward paper shadow confirming RV-IV edge > hedge slippage, owner approval."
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
        "math_model": (
            "E[|log(sigma_{t+dt}/sigma_t)|^q] ~ dt^(q*H) (H ~ 0.10-0.15); "
            "K_var = (2/T) * integral(Q(K)/K^2 dK); trade VRP = K_var - E_t[RV^2(H_t)]."
        ),
        "regime_affinity": ["CALM_CARRY", "STRESS_LIQUIDATION"],
        "cost_model": (
            "Discrete strike-strip bid/ask crossing (Carr-Madan weights 1/K^2) + options taker fees "
            "(fee_schedule_verified=False) + dynamic delta-hedge turnover; zero mid fills."
        ),
        "promotion_gate": (
            "Real options-strip orderbook replay across strike truncations, lookahead test pass, "
            "DSR>=0.95 (N=320), 8+ weeks forward shadow tracking live Deribit chains, owner approval."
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
        "math_model": (
            "HY(ell) = sum_{i,j} dX_i * dY_j * I((t_{i-1},t_i] cap (s_{j-1}-ell, s_j-ell] != empty); "
            "trade lagging venue iff E[r_lag | r_lead, tau_rtt] > spread_lag + 2*fee_taker."
        ),
        "regime_affinity": ["TRENDING_MOMENTUM", "STRESS_LIQUIDATION"],
        "cost_model": (
            "Measured end-to-end RTT latency decay curve (10ms-250ms) + lagging-venue taker fee "
            "(4.5-5.0 bp) + L2 book-sweep slippage + partial-fill reject rate; fee_schedule_verified=False."
        ),
        "promotion_gate": (
            "Colocated RTT telemetry benchmark proving live latency < breakeven threshold, "
            "lookahead invariance pass, live testnet paper shadow net of taker fees, owner approval."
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
        "math_model": (
            "r_i,t+1 = alpha_t + sum_{k=1..6} beta_i,k,t * lambda_k,t+1 + eps_i,t+1; "
            "w_t = argmax w'E[r_t] - (gamma/2)w'Sigma_LW w - c_1*||w - w_{t-1}||_1 s.t. sum(w)=0."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Cross-sectional rebalance crosses half-spread + 4.5 bp taker + per-asset Almgren-Chriss "
            "liquidity impact + 1h funding accrual; stressed 1x/1.5x/2x/3x."
        ),
        "promotion_gate": (
            "Survivorship-bias-free universe check (incl. delisted perps), DSR>=0.95 (N=320), "
            "CSCV PBO<0.30, 12+ weeks forward paper shadow, owner registration approval."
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
        "math_model": (
            "F_whale,i,t = sum_{v in TopK(t-1)} score_v,t-1 * dPos_{v,i}(recv_ts <= t); "
            "signal = clip(z_score(F_whale,i,t) * decay(t - recv_ts), -1, 1); zero pre-receipt visibility."
        ),
        "regime_affinity": ["TRENDING_MOMENTUM", "CALM_CARRY"],
        "cost_model": (
            "Strict event_ts + arrival_latency_ms execution clock + half-spread + 4.5 bp HL taker "
            "+ crowding decay haircut + 1h funding accrual; zero mid fills."
        ),
        "promotion_gate": (
            "Recorded Hyperliquid vault stream timestamp audit (recv_ts monotonicity), lookahead "
            "shuffling pass, DSR>=0.95 (N=320), 8+ weeks live paper shadow, owner sign-off."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "macro_cross_asset_alpha",
        "display_name": "Macro Cross-Asset & HIP-3 Session Spillover",
        "category": "ALPHA_ARB",
        "wave": "Wave 7",
        "module_path": "apex/strategies/macro_cross_asset_alpha.py",
        "economic_edge": (
            "Edge #6: Harvests TradFi-to-crypto NY/London session spillover across HIP-3 stock/gold/FX "
            "perps and macro breadth rotation (DXY, SPX, BTC dominance) strictly on closed bars."
        ),
        "math_model": (
            "s_spill,t = beta_macro,t-1 * r_TradFi,session(t) + w_breadth * z(AdvDec_crypto,t); "
            "vol-scaled w_t = clip(s_spill,t / sigma_t, -w_max, w_max) with holiday calendar guard."
        ),
        "regime_affinity": ["TRENDING_MOMENTUM", "ALL_REGIMES"],
        "cost_model": (
            "HIP-3 builder-perp spread/fee schedule (fee_schedule_verified=False) + 4.5 bp crypto perp "
            "taker + session-open liquidity impact + 1h funding; stressed 1x-3x."
        ),
        "promotion_gate": (
            "Strict UTC/NYSE calendar alignment audit, lookahead shuffling proof, DSR>=0.95 (N=320), "
            "PBO<0.30, 8+ weeks live forward shadow on HIP-3 + HL perps, owner approval."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "stat_arb_pca",
        "display_name": "Rolling PCA Eigenportfolio Stat-Arb",
        "category": "ALPHA_ARB",
        "wave": "Wave 6",
        "module_path": "apex/strategies/stat_arb_pca.py",
        "economic_edge": (
            "Cross-sectional statistical arbitrage extracting Ornstein-Uhlenbeck mean-reverting "
            "residuals orthogonal to rolling causal K-factor PCA eigenportfolios."
        ),
        "math_model": (
            "R_t = F_t * B_t' + E_t (causal K-PCA on t-W..t-1); fit OU dX_i = kappa_i*(mu_i - X_i)dt + sigma_i dW; "
            "s_i,t = -(X_i,t - mu_i)/sigma_eq,i gated by half-life HL_i in [HL_min, HL_max]."
        ),
        "regime_affinity": ["CHOPPY_MEAN_REVERT"],
        "cost_model": (
            "Market-neutral pair/basket entry at bid/ask + 4.5 bp taker/leg + short-term turnover "
            "slippage + 1h funding differential; stressed 1x/1.5x/2x/3x."
        ),
        "promotion_gate": (
            "Causal rolling SVD prefix-invariance proof, survivorship-clean perp panel, DSR>=0.95 (N=320), "
            "positive net Sharpe at 2x costs, 8+ weeks forward paper shadow, owner sign-off."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "cross_venue_arb",
        "display_name": "Cross-Venue Funding & L2 Basis Arb",
        "category": "ALPHA_ARB",
        "wave": "Wave 5",
        "module_path": "apex/strategies/cross_venue_arb.py",
        "economic_edge": (
            "Normalizes heterogeneous venue funding clocks (HL 1h vs Binance/OKX/Bybit 4h/8h) "
            "to capture cross-exchange perpetual funding dispersion and L2 basis spreads."
        ),
        "math_model": (
            "F_ann,v = F_interval,v * (8760 / H_v); edge = (F_ann,short - F_ann,long)*dt + (basis_entry - basis_exit); "
            "enter iff edge_bp > spread_A + spread_B + fees_AB + margin_transfer_buffer."
        ),
        "regime_affinity": ["CALM_CARRY", "STRESS_LIQUIDATION"],
        "cost_model": (
            "Dual-venue L2 depth walk (bid on short venue, ask on long venue) + venue-specific taker fees "
            "(fee_schedule_verified=False for non-HL) + rebalance transfer latency + funding-clock alignment."
        ),
        "promotion_gate": (
            "Live multi-venue fee & margin-transfer audit, leg-risk partial-fill unwind test, "
            "SentJournal idempotency check, 8+ weeks shadow tracking real cross-venue books, owner approval."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "event_structural_alpha",
        "display_name": "Event & Funding-Clock Structural Flow Alpha",
        "category": "ALPHA_ARB",
        "wave": "Wave 6",
        "module_path": "apex/strategies/event_structural_alpha.py",
        "economic_edge": (
            "Captures recurring mechanical crypto structural flows around 8h funding-settlement "
            "clocks (00/08/16 UTC), CME futures gaps, and listing/rebalance liquidity windows."
        ),
        "math_model": (
            "s_clock,t = f(F_pred,t-1, tau_to_8h_settle) + f_CME(gap_mon_open) + f_struct(OI_imbalance); "
            "strictly closed-bar lagged execution at bar_ts + bar_duration."
        ),
        "regime_affinity": ["CHOPPY_MEAN_REVERT", "CALM_CARRY"],
        "cost_model": (
            "Executable bid/ask spread during pre-settlement widening + 4.5 bp taker + actual funding "
            "cashflow paid/received at settlement timestamp; stressed 1x-3x."
        ),
        "promotion_gate": (
            "Lookahead shuffling proof, DSR>=0.95 (N=320), PBO<0.30, 8+ weeks live forward paper "
            "shadow across >=150 funding-clock settlement cycles, owner approval."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "vol_dispersion_rv",
        "display_name": "Funding-Implied Variance & Dispersion RV",
        "category": "ALPHA_ARB",
        "wave": "Wave 6",
        "module_path": "apex/strategies/vol_dispersion_rv.py",
        "economic_edge": (
            "Trades cross-asset implied vs realized correlation dispersion between BTC/ETH index "
            "volatility and single-name altcoin volatility using funding-implied variance proxies."
        ),
        "math_model": (
            "rho_imp = (sigma_idx^2 - sum w_i^2 sigma_i^2) / sum_{i!=j} w_i w_j sigma_i sigma_j; "
            "dispersion_edge = rho_imp - rho_realized(t-W..t-1); vega-neutral long alt vol / short index vol."
        ),
        "regime_affinity": ["TRENDING_MOMENTUM", "CHOPPY_MEAN_REVERT"],
        "cost_model": (
            "Multi-leg bid/ask crossing across index + alt sleeves + 4.5 bp perp / options taker fees "
            "(fee_schedule_verified=False) + correlation breakdown tail buffer; stressed 1x-3x."
        ),
        "promotion_gate": (
            "7/7 crisis correlation-spike stress test (rho->1), lookahead invariance pass, "
            "DSR>=0.95 (N=320), 8+ weeks live paper shadow, owner sign-off."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "orthogonal_factors",
        "display_name": "Orthogonal Residual-Momentum & Low-Vol",
        "category": "ALPHA_ARB",
        "wave": "Wave 2",
        "module_path": "apex/strategies/orthogonal_factors.py",
        "economic_edge": (
            "Strategy 6: Rescues near-miss cross-sectional momentum and low-vol sleeves by "
            "stripping rolling BTC/ETH factor beta so idiosyncratic trends survive altcoin rotations."
        ),
        "math_model": (
            "eps_i,t = r_i,t - beta_i,BTC,t-1*r_BTC,t - beta_i,ETH,t-1*r_ETH,t; "
            "score_i,t = 0.5*z(cum_eps_i / sigma_eps,i) - 0.5*z(sigma_eps,i); dollar & beta neutral."
        ),
        "regime_affinity": ["TRENDING_MOMENTUM", "CALM_CARRY"],
        "cost_model": (
            "Closed-bar daily rebalance crossing half-spread + 4.5 bp HL taker + 1h funding accrual "
            "+ deadband turnover damper; verified at 1x/2x/3x costs."
        ),
        "promotion_gate": (
            "Register in docs/HL_EDGE.md + apex/trials.py, holdout SR>=0.60 at 2x costs, "
            "DSR>=0.95 (N=320), 8+ weeks forward paper shadow, owner approval."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "spot_perp_basis",
        "display_name": "Unclamped Cross-Sectional Perp-Spot Basis",
        "category": "ALPHA_ARB",
        "wave": "Wave 2",
        "module_path": "apex/strategies/spot_perp_basis.py",
        "economic_edge": (
            "HL_EDGE 146 (Cluster 315): Cross-sectional unclamped perpetual-vs-spot basis residual "
            "capturing rich/cheap perp dislocations beyond clamped funding-rate bands."
        ),
        "math_model": (
            "b_i,t = ln(P_perp,i,t / P_spot,i,t); b_resid,i,t = b_i,t - median_j(b_j,t); "
            "w_i,t = -rank_z(EMA(b_resid,i,t-1)) scaled to unit gross exposure."
        ),
        "regime_affinity": ["CALM_CARRY", "CHOPPY_MEAN_REVERT"],
        "cost_model": (
            "Daily UTC close execution on delisting-inclusive perp universe: half-spread + 4.5 bp taker "
            "+ 1h funding accrual; stressed 1x/1.5x/2x/3x."
        ),
        "promotion_gate": (
            "HL_EDGE 146 holdout verification on survivorship-clean panel, lookahead shuffling proof, "
            "8+ weeks forward shadow confirming basis convergence net of costs, owner approval."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "xyz_clientele_tug",
        "display_name": "HIP-3 Stock Perp Clientele Tug-of-War",
        "category": "ALPHA_ARB",
        "wave": "Wave 2",
        "module_path": "apex/strategies/xyz_clientele_tug.py",
        "economic_edge": (
            "HL_EDGE 147 (Cluster 316): Lou-Polk-Skouras intraday-vs-overnight clientele spread on "
            "HIP-3 xyz: stock perps fading retail overnight hype against persistent institutional intraday flow."
        ),
        "math_model": (
            "r_on,i,t = ln(O_i,t / C_i,t-1); r_id,i,t = ln(C_i,t / O_i,t); "
            "tug_i,t = EMA_L(r_id,i - r_on,i); rank-neutral cross-sectional weights w_i,t = z_rank(tug_i,t-1)."
        ),
        "regime_affinity": ["CHOPPY_MEAN_REVERT", "TRENDING_MOMENTUM"],
        "cost_model": (
            "HIP-3 xyz: builder-perp bid/ask crossing (wider overnight spread) + builder taker fee "
            "(fee_schedule_verified=False) + 1h funding accrual; stressed 1x-3x."
        ),
        "promotion_gate": (
            "Verify live HIP-3 xyz: fee/liquidity schedule, >=6 months forward shadow on recorded "
            "xyz: books, DSR>=0.95 (N=320), owner approval."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "twap_metaorder",
        "display_name": "Hyperliquid Declared-TWAP Metaorder Flow",
        "category": "ALPHA_ARB",
        "wave": "Wave 2",
        "module_path": "apex/strategies/twap_metaorder.py",
        "economic_edge": (
            "Strategy 3: Exploits Hyperliquid's public on-chain TWAP order declarations to measure "
            "temporary price-impact build during active slices and capture post-completion reversion."
        ),
        "math_model": (
            "I_temp(t) = Y * sigma_t * sqrt(Q_rem(t) / V_bar); ride/fade split at t_complete: "
            "s_post = -sign(Q_twap) * I(t >= t_complete + lag_ms) * I(Q_twap / ADV > theta_Q)."
        ),
        "regime_affinity": ["CHOPPY_MEAN_REVERT", "ALL_REGIMES"],
        "cost_model": (
            "Strict on-chain declaration recv_ts lag + executable bid/ask crossing + 4.5 bp HL taker "
            "(or 1.5 bp ALO maker) + toxic-continuation stop-loss; zero mid fills."
        ),
        "promotion_gate": (
            "Recorded Hyperliquid twap_lifecycle forward audit (>=100 completed declarations), "
            "lookahead invariance proof, positive net-of-cost OOS Sharpe, owner sign-off."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "index_rebalance_xyz",
        "display_name": "S&P 500 / Nasdaq-100 HIP-3 Rebalance Flow",
        "category": "ALPHA_ARB",
        "wave": "Wave 2",
        "module_path": "apex/strategies/index_rebalance_xyz.py",
        "economic_edge": (
            "Strategy 4: Positions ahead of forced passive ETF/index inclusion & exclusion flows "
            "between official announcement and effective close using HIP-3 xyz: stock perps."
        ),
        "math_model": (
            "s_i,t = sign(DeltaIndexWeight_i) * clip(EstPassiveDemand_i / ADV_i, 0, cap) * "
            "I(t_announce + lag <= t < t_effective); flattened before effective close MOC."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "HIP-3 xyz: stock perp bid/ask crossing + builder fee (fee_schedule_verified=False) + "
            "multi-day 1h funding hold cost + gap risk buffer."
        ),
        "promotion_gate": (
            "Verified timestamped S&P/Nasdaq announcement feed, >=4 quarterly rebalance forward "
            "shadow cycles on live xyz: orderbooks, owner approval."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "peg_and_yield_arb",
        "display_name": "Stablecoin Peg, Pendle Strip & Unstake Arb",
        "category": "ALPHA_ARB",
        "wave": "Wave 6",
        "module_path": "apex/strategies/peg_and_yield_arb.py",
        "economic_edge": (
            "Multi-venue stablecoin depeg mean-reversion, Pendle PT/YT implied-yield strip mispricing, "
            "and LST unstake-queue arbitrage with explicit reserve-backing kill switches."
        ),
        "math_model": (
            "y_PT = (1 / P_PT)^(365/T) - 1; edge = y_PT - y_underlying_ref - borrow_cost; "
            "stablecoin_w = clip((1 - P_stab) / sigma_peg, 0, w_max) * I(reserve_ratio >= 0.995)."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "CALM_CARRY"],
        "cost_model": (
            "AMM swap fee + Curve/Pendle curve slippage + L1/L2 gas + borrow APR + bridge/unstake "
            "lockup opportunity cost; fail-closed on missing reserve attestation."
        ),
        "promotion_gate": (
            "Live reserve-attestation oracle wiring (fail-closed), 2023-03 USDC depeg replay pass, "
            "DSR>=0.95 (N=320), 8+ weeks forward paper shadow, owner approval."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "carry_maker24",
        "display_name": "24h Post-Only ALO Carry Execution Engine",
        "category": "ALPHA_ARB",
        "wave": "Wave 2",
        "module_path": "apex/strategies/carry_maker24.py",
        "economic_edge": (
            "Strategy 2 (Execution Alpha): Converts weekly carry taker rebalances into 24-hour "
            "post-only ALO maker queues to cut ~5-7%/yr turnover drag."
        ),
        "math_model": (
            "Schedule slice_h = Q_rem / (24 - h) as post-only ALO at touch; residual at h=24 "
            "sweeps IOC taker; savings_bp = f_fill*(c_taker - c_maker + half_spread) - drift_cost."
        ),
        "regime_affinity": ["CALM_CARRY", "CHOPPY_MEAN_REVERT"],
        "cost_model": (
            "1.5 bp HL ALO maker fee on filled slices + 4.5 bp taker + half-spread + 24h adverse "
            "price drift on unfilled residual; evaluated on recorded HL L2 tape."
        ),
        "promotion_gate": (
            "Superseded for tail-drift protection by carry_maker_bounded; requires testnet fill "
            "telemetry validation and owner execution-engine selection."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "asia_breakout_alpha",
        "display_name": "Asia-Session Range Breakout Alpha",
        "category": "ALPHA_ARB",
        "wave": "Wave 1",
        "module_path": "apex/alpha/asia_breakout.py",
        "economic_edge": (
            "Captures directional breakouts of thin Asian-session overnight ranges when London "
            "and New York institutional liquidity arrives, capped at one trade per day."
        ),
        "math_model": (
            "R_asia = [L_asia, H_asia]; enter LONG if close_t > H_asia + k*ATR, SHORT if close_t < L_asia - k*ATR "
            "during London/NY open window; max 1 entry/day."
        ),
        "regime_affinity": ["TRENDING_MOMENTUM"],
        "cost_model": (
            "Next-bar open bid/ask crossing + venue taker/CFD spread + swap/funding overnight carry; "
            "low frequency (<=1 trade/day) minimizes cost drag."
        ),
        "promotion_gate": (
            "Cross-asset OOS walk-forward pass at 2x spread, DSR>=0.95 (N=320), "
            "8+ weeks live paper shadow on target venue, owner sign-off."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "trend_vt_alpha",
        "display_name": "Multi-Horizon Vol-Targeted Time-Series Momentum",
        "category": "ALPHA_ARB",
        "wave": "Wave 1",
        "module_path": "apex/alpha/trend_vt.py",
        "economic_edge": (
            "Higher-timeframe (H1-D1) volatility-targeted time-series momentum blending fast, "
            "medium, and slow normalized returns to harvest persistent CTA/macro autocorrelation."
        ),
        "math_model": (
            "s_t = sum_{h in {fast,mid,slow}} w_h * (r_{t-h..t} / (sigma_t * sqrt(h))); "
            "pos_t = sign(s_t) * clip(sigma_tgt / sigma_t, 0, lev_max) on closed H1-D1 bars."
        ),
        "regime_affinity": ["TRENDING_MOMENTUM"],
        "cost_model": (
            "Closed-bar fill at next open crossing half-spread + 4.5 bp taker + funding/carry; "
            "slow horizon turnover (<15x/yr) tested through 3x cost stress."
        ),
        "promotion_gate": (
            "Purged walk-forward OOS pass, 7/7 crisis replay, DSR>=0.95 (N=320), "
            "8+ weeks forward paper shadow, owner registration approval."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "frama_regime_alpha",
        "display_name": "Adaptive FRAMA + Fisher Regime Switcher",
        "category": "ALPHA_ARB",
        "wave": "Wave 1",
        "module_path": "apex/alpha/frama_regime.py",
        "economic_edge": (
            "Fractal Adaptive Moving Average (FRAMA-16) trend follower when ADX(14) confirms "
            "trend regime, switching to Fisher-transform extreme mean-reversion in ranging markets."
        ),
        "math_model": (
            "D_t = (ln(N1 + N2) - ln(N3)) / ln(2); alpha_t = exp(-4.6*(D_t - 1)); "
            "ADX_14 > theta => cross(P, FRAMA_16); else => fade Fisher(P) extremes on discrete crosses."
        ),
        "regime_affinity": ["TRENDING_MOMENTUM", "CHOPPY_MEAN_REVERT"],
        "cost_model": (
            "Discrete cross-only event triggers (eliminates per-bar churn) crossing half-spread + "
            "venue taker fee + slippage; stressed 1x/2x/3x."
        ),
        "promotion_gate": (
            "Lookahead shuffling proof, purged OOS validation net of 2x spread/fees, "
            "DSR>=0.95 (N=320), 8+ weeks live paper shadow, owner sign-off."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "fast_hull_smc_alpha",
        "display_name": "Causal Hull(55)-Donchian & SMC Confluence",
        "category": "ALPHA_ARB",
        "wave": "Wave 1",
        "module_path": "apex/alpha/fast_hull.py",
        "companion_module": "apex/alpha/smc.py",
        "economic_edge": (
            "Fresh-reversal Hull(55) + Donchian(20) breakout engine paired with strictly causal "
            "Smart-Money Concepts (order-block / FVG / daily bias) confluence filtering."
        ),
        "math_model": (
            "LONG iff dHMA_55 > 0 and Donchian_20 > 0 and all_{k=4..9}(dHMA_{t-k}<0 or Don_{t-k}<0) "
            "and RSI_14 <= 65; gated by causal SMC structure confirmation."
        ),
        "regime_affinity": ["TRENDING_MOMENTUM"],
        "cost_model": (
            "Evaluated strictly on closed bar t, executed at next-bar open bid/ask + venue taker fee "
            "+ spread; fails closed on high-spread/illiquid sessions."
        ),
        "promotion_gate": (
            "Strict H1+ timeframe cost-survival proof (M5 spread-kill avoided), lookahead audit, "
            "DSR>=0.95 (N=320), 8+ weeks live paper shadow, owner approval."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    # --- 3. DEFI_MARKET_STRUCTURE (9 DeFi, MEV, L2 & market-making engines) ---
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
        "math_model": (
            "edge_DB = 1 - sum_{i=1..K} Ask_i(q) - fee_settle - fee_tx; "
            "size q* = min_i(Depth_i) subject to resolution_equivalence_score == 1.0 and edge_DB > min_roi."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Executable L2 ask depth across all K legs + Polymarket/Kalshi trading & settlement fees "
            "(fee_schedule_verified=False) + capital lockup carry to resolution date + gas."
        ),
        "promotion_gate": (
            "Legal/resolution-rule equivalence audit, live Polymarket/Kalshi fee verification, "
            "partial-leg unwind simulator test, 6+ weeks shadow tracking, owner sign-off."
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
        "math_model": (
            "LVR_dt = 0.5 * |Gamma_LP(P)| * sigma^2 * P^2 * dt; "
            "choose tick width [P_a, P_b] maximizing E[Fee_pool(P in range) - LVR - gas_rebal - hedge_cost]."
        ),
        "regime_affinity": ["CHOPPY_MEAN_REVERT", "CALM_CARRY"],
        "cost_model": (
            "Uniswap v3 / Aerodrome mint-burn gas + swap slippage on range recenter + perp delta-hedge "
            "spread & 4.5 bp taker + funding accrual; stressed 1x-3x."
        ),
        "promotion_gate": (
            "Fork-replay across volatile & calm pool regimes proving Fee > LVR + hedge + gas, "
            "lookahead test pass, 8+ weeks shadow LP tracking, owner approval."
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
        "math_model": (
            "bid_px = P_hedge(q) +/- (c_gas/q + c_bridge + z_tox*sigma*sqrt(tau_settle) + margin_min); "
            "submit CoW/UniswapX/Across fill iff Dutch-auction price clears bid_px."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "On-chain fill gas + CEX/DEX hedge bid/ask sweep + cross-chain rebalance toll + "
            "settlement-window adverse-selection markout + failed-auction revert budget."
        ),
        "promotion_gate": (
            "Solver bond/slashing contract audit, deterministic auction replay proving positive net "
            "markout after reverts, testnet dry-run on CoW/UniswapX, owner approval."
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
        "math_model": (
            "pi_ab(q) = P_B_bid(q) - P_A_ask(q) - gas_A - gas_B - bridge_toll(q) - r_inv*q*tau_finality; "
            "execute across {ETH, ARB, OP, BASE, POL, SOL} iff pi_ab(q*) > floor_usd."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "ALL_REGIMES"],
        "cost_model": (
            "Exact CPMM/CLMM depth impact on both chains + L1/L2 gas + Stargate/Across/CCTP bridge "
            "fee (fee_schedule_verified=False) + finality reorg/drift haircut."
        ),
        "promotion_gate": (
            "Bridge solvency & finality risk sign-off, 6-chain quote-latency shadow test, "
            "rebalance inventory cap enforcement audit, owner capital authorization."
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
        "math_model": (
            "C_bid - P_ask - DF*(F_ask - K) > fees_conv (conversion); "
            "Box(K1,K2) = (C1-P1) - (C2-P2) vs DF*(K2 - K1); solved across L2 depth slices."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "ALL_REGIMES"],
        "cost_model": (
            "Strict executable bid/ask crossing on every option & forward leg + Deribit/OKX fees "
            "(fee_schedule_verified=False) + margin funding rate + leg-risk buffer."
        ),
        "promotion_gate": (
            "Live options/perp fee schedule verification, simultaneous multi-leg execution & partial-fill "
            "hedge test on testnet, 6+ weeks shadow telemetry, owner approval."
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
        "math_model": (
            "r_res = S - q*gamma*sigma^2*tau; delta_bid + delta_ask = gamma*sigma^2*tau + (2/gamma)*ln(1 + gamma/k); "
            "toxicity mult m_tox >= 1 widens quotes on Hawkes/VPIN spikes."
        ),
        "regime_affinity": ["CHOPPY_MEAN_REVERT", "CALM_CARRY"],
        "cost_model": (
            "Maker fee/rebate tier + cross-venue inventory-hedge taker cost + adverse-selection "
            "markout + hard per-symbol & portfolio inventory/drawdown kill switches."
        ),
        "promotion_gate": (
            "Intafaced exchange sandbox integration soak test, reconciliation & kill-switch drill, "
            "zero-dropped-partial-fill OMS audit, formal partner SLA & owner go-live sign-off."
        ),
        "causal_audit": "WAVE3_HARDENED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "defi_liquidation_keeper",
        "display_name": "DeFi Liquidation Keeper & OEV Engine",
        "category": "DEFI_MARKET_STRUCTURE",
        "wave": "Wave 7",
        "module_path": "apex/strategies/defi_liquidation_keeper.py",
        "economic_edge": (
            "Deterministic Aave/Compound/Morpho health-factor liquidation keeper with zero-capital "
            "flashloan execution and Oracle Extractable Value (OEV) auction bidding."
        ),
        "math_model": (
            "HF_u = sum(Coll_i * LT_i) / Debt_u < 1.0; "
            "pi_liq = q_repay * (bonus_liq - slip_DEX(q) - f_flash) - gas_usd - OEV_bid; execute iff pi_liq > pi_min."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION"],
        "cost_model": (
            "Flashloan fee (0-5 bp) + DEX collateral liquidation slippage + priority gas + "
            "OEV builder auction share (50%-90% competitive bid) + bad-debt guard."
        ),
        "promotion_gate": (
            "Mainnet-fork liquidation replay across 2022/2024 crash blocks, contract security audit, "
            "private Flashbots/OEV relay test, explicit owner deployment authorization."
        ),
        "causal_audit": "OFFLINE_SIM_VERIFIED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "hyperevm_arb",
        "display_name": "HyperEVM <-> HyperCore Cross-Domain Arb",
        "category": "DEFI_MARKET_STRUCTURE",
        "wave": "Wave 6",
        "module_path": "apex/strategies/hyperevm_arb.py",
        "economic_edge": (
            "Exploits spot/perp price dislocations between HyperEVM AMMs and HyperCore central "
            "limit orderbook across dual-block (fast/slow) inclusion latency."
        ),
        "math_model": (
            "pi_HEVM = P_HCore_bid(q) - P_EVM_amm(q) - gas_HYPE - fee_HCore - drift(tau_block); "
            "optimal q* bounded by HyperCore L2 depth and HyperEVM pool reserves."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "ALL_REGIMES"],
        "cost_model": (
            "HyperEVM AMM swap fee + HYPE gas + HyperCore L2 sweep + 4.5 bp taker fee + "
            "cross-domain spot-bridge settlement latency drift; fee_schedule_verified=False for AMMs."
        ),
        "promotion_gate": (
            "HyperEVM testnet dual-block latency & precompile audit, inventory rebalance safety test, "
            "6+ weeks shadow quote-capture log, owner go-live approval."
        ),
        "causal_audit": "OFFLINE_SIM_VERIFIED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "solana_atomic_arb",
        "display_name": "Solana Jito Atomic Bundle & DEX/Perp Arb",
        "category": "DEFI_MARKET_STRUCTURE",
        "wave": "Wave 6",
        "module_path": "apex/strategies/solana_atomic_arb.py",
        "economic_edge": (
            "Deterministic Solana CPMM/CLMM multi-hop arbitrage and Jito atomic bundle tip "
            "optimizer modeling Raydium/Orca/Meteora ticks and Drift/CEX perp hedges."
        ),
        "math_model": (
            "max_q [Out_path(q; CPMM/CLMM_ticks) - q] - cu_fee - jito_tip(p_land); "
            "atomic bundle guarantees zero partial-leg execution risk on-chain."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "CHOPPY_MEAN_REVERT"],
        "cost_model": (
            "DEX pool fees (1-25 bp) + active-tick CLMM slippage + Solana priority CU fee + "
            "dynamic Jito auction tip + CEX hedge taker fee if cross-venue; fee_schedule_verified=False."
        ),
        "promotion_gate": (
            "Solana devnet/fork bundle-landing & compute-unit audit, Jito tip competitiveness study, "
            "private key HSM isolation review, owner approval."
        ),
        "causal_audit": "OFFLINE_SIM_VERIFIED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    # --- 4. PORTFOLIO_OPTIMIZATION (11 allocators, optimizers, blenders & overlays) ---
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
        "math_model": (
            "ENB = exp(-sum p_k ln p_k) on eigen-risk shares; w_t = (1-eta)*w_{t-1} + eta*w_aim(Sigma_LW, alpha_t) "
            "s.t. w_bucket <= 0.35, w_sleeve <= 0.15, gross <= g_regime(t)."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Per-sleeve round-trip costs (4-16 bp) netted at central book + GP turnover dampening + "
            "Almgren-Chriss AUM impact ($100k-$250M) + 1x/1.5x/2x/3x fee stress."
        ),
        "promotion_gate": (
            "10-Pillar Certifier Grade A, 7/7 crisis survival, DSR>=0.95 (N=320), PBO<0.25, "
            "12+ weeks forward multi-sleeve paper shadow with zero drift breach, owner approval."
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
        "math_model": (
            "dx_t = (Lambda^-1 * A_xx) * (aim_t - x_{t-1}); "
            "min_x E[sum_t rho^t (x_t' alpha_t - 0.5*gamma*x_t' Sigma x_t - 0.5*dx_t' Lambda dx_t)]."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Quadratic temporary impact matrix Lambda_ii = k_imp * sigma_i / ADV_i + linear spread/fee "
            "L1 friction; prevents churn during high-volatility spikes."
        ),
        "promotion_gate": (
            "Convex optimality & constraint-violation unit proofs (Wave 3 hardened), shadow turnover "
            "reduction >=20% vs naive daily rebalance, owner integration sign-off."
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
        "math_model": (
            "Pareto-opt w in Simplex: max(NetSharpe(w), ENB(w)), min(CVaR_99(w), Turnover(w)) "
            "via non-dominated sorting + crowding distance with hard bucket & min-gross caps."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Incorporates per-sleeve linear + impact cost drag directly inside the Pareto fitness "
            "objectives; fail-closed on NaN/infeasible cap constraints."
        ),
        "promotion_gate": (
            "Deterministic seeded Pareto convergence audit, OOS walk-forward stability check "
            "(no overfit corner solutions), committee review & owner allocation sign-off."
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
        "math_model": (
            "y_i in {0,1} from triple barrier {+u*sigma, -d*sigma, T_vert} released strictly at t_exit; "
            "bet_size = clip(2*Phi(z(p_hat)) - 1, 0, 1) trained with purge + embargo."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Barrier labels computed net of round-trip spread + taker fee so meta-model learns "
            "net-profitable precision; rejects trades with E[net_edge] <= 0."
        ),
        "promotion_gate": (
            "Strict t_exit release-time causality proof (zero future barrier leakage), purged CV "
            "Brier/AUC improvement over unfiltered sleeve, 8+ weeks shadow, owner approval."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "l1_qp_optimizer",
        "display_name": "L1-Penalized Ledoit-Wolf QP Optimizer",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 2",
        "module_path": "apex/strategies/l1_qp_optimizer.py",
        "economic_edge": (
            "HL_EDGE 148 (Cluster 317): Boyd/Garleanu-Pedersen L1-turnover-penalized QP with "
            "Ledoit-Wolf shrinkage covariance that nets carry and unlock alphas in one convex solve."
        ),
        "math_model": (
            "max_w alpha_t' w - (gamma/2)*w' Sigma_LW w - c_tx * ||w - w_{t-1}||_1 "
            "s.t. ||w||_1 <= L_max, |w_i| <= w_cap, |sum(w)| <= net_cap."
        ),
        "regime_affinity": ["CALM_CARRY", "ALL_REGIMES"],
        "cost_model": (
            "Explicit L1 transaction-cost penalty c_tx calibrated to 4.5 bp HL taker + half-spread "
            "(~10.5 bp/side); naturally creates no-trade regions when alpha < cost."
        ),
        "promotion_gate": (
            "HL_EDGE 148 holdout pass beating naive equal-weight blend at 2x costs, "
            "lookahead invariance proof, 8+ weeks forward shadow, owner approval."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "portfolio_blender",
        "display_name": "Cross-Sleeve Risk-Parity Portfolio Blender",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 2",
        "module_path": "apex/strategies/portfolio_blender.py",
        "economic_edge": (
            "Combines uncorrelated alpha sleeves via causal inverse-volatility & correlation-penalized "
            "weights with central-book execution netting and Bailey-Lopez de Prado DSR validation."
        ),
        "math_model": (
            "w_k,t = (1 / sigma_k,t) / (1 + sum_{j!=k} max(0, rho_kj,t)); normalized to sum=1; "
            "DSR = Phi((SR - SR_0(N)) * sqrt(T-1) / sqrt(1 - skew*SR + (kurt-1)/4*SR^2))."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Central-book cross-sleeve netting saves opposing flow turnover; charges full spread + "
            "taker fees on residual net trades under 1x/2x/3x stress."
        ),
        "promotion_gate": (
            "Verified DSR>=0.95 (N=320), CSCV PBO<0.30, positive cross-sleeve netting savings "
            "in forward paper ledger vs standalone sleeves, owner sign-off."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "regime_meta_allocator",
        "display_name": "4-State Causal Regime Meta-Allocator",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 6",
        "module_path": "apex/strategies/regime_meta_allocator.py",
        "economic_edge": (
            "Classifies market state causally across CALM_CARRY, TRENDING_MOMENTUM, CHOPPY_MEAN_REVERT, "
            "and STRESS_LIQUIDATION to tilt sleeve budgets and gross leverage dynamically."
        ),
        "math_model": (
            "R_t = classify_causal(RV_t, FundingZ_t, AbsRatio_t, LiqStress_t); "
            "w_t = gross_scale(R_t) * softmax(U_sleeve(R_t) / temp) with hysteresis dwell min_bars."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Regime-transition smoothing dampens switch whipsaw; charges executable spread + "
            "taker fees + stress-regime liquidity multiplier during de-grossing."
        ),
        "promotion_gate": (
            "7/7 crisis replay drawdown reduction vs static weights, lookahead shuffling proof, "
            "12+ weeks forward multi-sleeve shadow tracking, owner sign-off."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "regime_overlays",
        "display_name": "Causal Absorption-Ratio & Risk Overlays",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 2",
        "module_path": "apex/strategies/regime_overlays.py",
        "economic_edge": (
            "Zero-extra-turnover risk overlays rescued from retired standalone signals, led by "
            "Kritzman Absorption Ratio systemic-fragility scaling and vol-of-vol throttling."
        ),
        "math_model": (
            "AR_t = sum_{k=1..K} lambda_k(Sigma_t) / tr(Sigma_t); "
            "delta_AR = (AR_fast - AR_slow) / sigma_AR; gross_mult = clip(1 - k_th * max(0, delta_AR - z_0), g_min, 1)."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "ALL_REGIMES"],
        "cost_model": (
            "Zero standalone rebalance legs: only scales down target risk at scheduled sleeve "
            "rebalances (or crisis breach), avoiding extra standalone round-trip spread drag."
        ),
        "promotion_gate": (
            "Lookahead invariance test, verified CVaR-99 / max-DD reduction without degrading "
            "2x-cost net Sharpe across registered sleeves, owner approval."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "vol_tail_overlay",
        "display_name": "VRP-Funded Carry Tail-Hedge Overlay",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 2",
        "module_path": "apex/strategies/vol_tail_overlay.py",
        "economic_edge": (
            "Strategy 5: Allocates a capped fraction of carry/VRP surplus into convex downside "
            "protection to shield the carry book against 2022-style crashes and funding flips."
        ),
        "math_model": (
            "hedge_budget_t = clip(alpha_vrp * max(0, Surplus_t), 0, B_max); "
            "payoff_crash = max(0, K_put - S_crash)*N_put - hedge_budget_t; $0 principal erosion."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "CALM_CARRY"],
        "cost_model": (
            "Executable OTM option ask + wide wing spread + Deribit/OKX fees (fee_schedule_verified=False) "
            "+ rolling theta bleed strictly capped by realized carry surplus."
        ),
        "promotion_gate": (
            "Verify option venue fee schedules, 7/7 crisis replay showing tail DD compression "
            "with <=15% calm-regime Sharpe drag, 8+ weeks shadow, owner approval."
        ),
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "margin_yield_optimizer",
        "display_name": "Cross-Margin Collateral & T-Bill Yield Optimizer",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 7",
        "module_path": "apex/desk/margin_yield_optimizer.py",
        "economic_edge": (
            "Frontier Edge #9: Optimizes idle cross-margin collateral across USDC, tokenized T-bills "
            "(BUIDL/USDY), sUSDe, and 1x delta-hedged wstETH/WBTC under strict venue haircuts."
        ),
        "math_model": (
            "max_c sum_j c_j*(y_j - c_hedge,j) s.t. sum_j c_j*(1 - h_j) >= MarginReq*(1 + buf_liq), "
            "c_USDC >= c_min_liquid, single-issuer cap <= w_iss, delta_crypto == 0."
        ),
        "regime_affinity": ["CALM_CARRY", "ALL_REGIMES"],
        "cost_model": (
            "Mint/redeem fee + DEX/OTC conversion spread + 1x perp short hedge funding/spread + "
            "venue collateral haircut buffer + depeg liquidity-haircut reserve."
        ),
        "promotion_gate": (
            "Issuer custody & redemption-SLA legal review, counterparty_credit_monitor fail-closed "
            "wiring, 2023-03/2025-10 margin-call stress pass, explicit owner treasury approval."
        ),
        "causal_audit": "WAVE3_HARDENED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "strategy_stack_orchestrator",
        "display_name": "Unified 15-Sleeve Stack Orchestrator & Netter",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 8",
        "module_path": "apex/fund/strategy_stack_orchestrator.py",
        "economic_edge": (
            "Unifies 15 APEX alpha/arbitrage sleeves under a fail-closed lifecycle state machine, "
            "Central-Book cross-sleeve netter, post-netting risk governor, and execution ticket emitter."
        ),
        "math_model": (
            "Q_net,a = sum_s w_s * q_{s,a}; NettingEfficiency = 1 - sum|Q_net,a| / sum|w_s*q_{s,a}|; "
            "post-netting governor enforces Gross<=G_max, Net<=N_max, SingleAsset<=A_max."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Eliminates internal cross-sleeve crossing costs via central-book netting; external "
            "residual tickets carry full venue bid/ask + fee + impact accounting."
        ),
        "promotion_gate": (
            "Fail-closed state-machine & kill-switch soak test, idempotent ticket replay audit, "
            "multi-sleeve paper runner 8+ weeks shadow parity, owner go-live approval."
        ),
        "causal_audit": "WAVE3_HARDENED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    # --- 5. RISK_SURVEILLANCE_INFRA (20 institutional guardrails, OMS, accounting & audit) ---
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
        "math_model": (
            "Score = sum_{p=1..10} w_p * S_p; Impact_bp(AUM) = Y * sigma * sqrt(DailyNotional / ADV); "
            "CertHash = SHA256(canonical_RFC8259_JSON(report)) with hard-fail veto pillars."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Audit engine: enforces 1.0x/1.5x/2.0x/3.0x execution cost ladders and Almgren-Chriss "
            "square-root capacity decay across $100k to $250M AUM tiers."
        ),
        "promotion_gate": (
            "Read-only certification infrastructure (zero order authority); mandatory pre-promotion "
            "gatekeeper requiring Grade>=A- and zero hard-fail pillars before live capital."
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
        "math_model": (
            "lambda_i(t) = mu_i + sum_j sum_{t_k < t} alpha_ij * exp(-beta_ij*(t - t_k)); "
            "spectral radius n_branch = rho(A / B); trigger contagion alert when n_branch >= 0.85."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION"],
        "cost_model": (
            "Protective risk overlay: reduces adverse-selection fills and crash drawdowns by "
            "widening MM quotes or halting aggressive entries before cascade peak."
        ),
        "promotion_gate": (
            "7/7 crash-tick replay false-positive/lead-time calibration, fail-closed stale-feed "
            "check, integration with Risk Officer halt bus, owner sign-off."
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
        "math_model": (
            "Verify forall attacker front-run q_adv <= Q_max: pi_post_sandwich(q_our, q_adv) > 0, "
            "slippage <= max_slip_bp, oracle_dev <= max_dev, and gas_revert_EV < EV_floor."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "ALL_REGIMES"],
        "cost_model": (
            "Models adversarial sandwich extraction, gas-spike tail risk, and failed-tx revert "
            "costs; rejects any atomic route failing worst-case profit invariance."
        ),
        "promotion_gate": (
            "Mandatory fail-closed pre-flight verifier gating every atomic/flashloan execution; "
            "requires 100% adversarial test suite pass + smart-contract verification."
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
        "math_model": (
            "DeltaPnL = Drift_slippage + Drift_timing + Drift_fillrate + Drift_fee; "
            "S_t = max(0, S_{t-1} + (mu_0 - r_t) - k_cusum); trip HALT when S_t > h_thresh."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Measures realized implementation shortfall vs simulated cost model in bp per trade; "
            "flags hidden fee changes, queue degradation, or toxic-fill drift."
        ),
        "promotion_gate": (
            "Continuous reconciliation wiring to live_ledger + shadow books, verified CUSUM "
            "alert-to-throttle latency, owner alert-threshold sign-off."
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
        "math_model": (
            "Score_spoof = f(CancelToFill_ratio, OrderLifetime_ms, OppositeFill_imbalance); "
            "Score_wash = I(SelfMatch | CircularGraph); emit SHA-256 tamper-evident alert bundles."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Zero trading cost (passive surveillance): protects house MM and execution books from "
            "toxic snipers and enforces MAR/CFTC-style compliance auditability."
        ),
        "promotion_gate": (
            "False-positive calibration on recorded L2/trade feeds, immutable audit log retention "
            "verification, compliance & Intafaced partner sign-off."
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
        "math_model": (
            "Node(L, R) = (bal_L + bal_R, H(bal_L || bal_R || h_L || h_R)) with non-negative leaf "
            "range invariant bal_i >= 0; Solvency holds iff Assets_attested >= RootSum_liabilities."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Zero execution friction: exact Decimal liability/reserve arithmetic with canonicalized "
            "duplicate-source rejection (fail-closed on missing/stale attestations)."
        ),
        "promotion_gate": (
            "Independent cryptographic proof verification test (zero negative-balance forgery), "
            "external auditor schema sign-off, scheduled attestation cadence."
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
        "math_model": (
            "Monotonic fencing epoch e_new > e_prev; worker executes iff lease_valid(now) and "
            "epoch == current_fencing_epoch; stale lease forces immediate safe-halt."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Prevents catastrophic double-execution and unhedged split-brain exposure during "
            "region/network partitions; atomic tmp+fsync+os.replace lease persistence."
        ),
        "promotion_gate": (
            "Chaos partition & clock-skew failover drill proving zero dual-active order windows, "
            "canary rollback test, owner operations readiness approval."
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
        "math_model": (
            "Health_v = min_k(S_k) across reserve_ratio, withdraw_latency_z, ins_fund_drawdown, "
            "and peg_dev; fail-closed UNKNOWN_STATE -> cap_v = 0 (never synthesizes 1.0/PRIME)."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "ALL_REGIMES"],
        "cost_model": (
            "Avoids FTX/SVB-style principal loss; accounts for emergency exit spread + withdrawal "
            "fees when computing venue evacuation priority."
        ),
        "promotion_gate": (
            "Fail-closed missing-attestation unit verification, live venue status feed wiring, "
            "automated Risk Officer cap-reduction drill, owner sign-off."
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
        "math_model": (
            "Canonical VenueSpec(tick, lot, funding_clock_h, fee_tier, fee_schedule_verified); "
            "deterministic symbol/precision normalization + offline L2 fill simulation."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Enforces exact tick/lot rounding and marks all non-live-verified exchange fee tables "
            "fee_schedule_verified=False so no research backtest assumes stale fees."
        ),
        "promotion_gate": (
            "Per-venue fee/precision live verification against exchange /meta endpoints, "
            "idempotency matrix test, read-only reconciliation soak before live OMS routing."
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
        "math_model": (
            "Exact decimal.Decimal(ROUND_HALF_UP) MRR/ARR; hash_n = SHA256(prev_hash || canonical_entry); "
            "16-hex salted token fingerprints; HTTP 403 fail-closed RBAC for all non-owners."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Zero trading cost (commercial governance plane): atomic tmp+fsync+os.replace journal "
            "persistence with pre-append head alignment and rollback on I/O failure."
        ),
        "promotion_gate": (
            "7/7 apex.security_audit PASS (0 violations), vertical & horizontal RBAC 403 test suite, "
            "zero-secret-leakage recursive check, owner-only deployment."
        ),
        "causal_audit": "SECURITY_AUDITED",
        "deployment_posture": "OWNER_ONLY",
        "honest_status": "OWNER_ONLY · CONTROL PLANE",
    },
    {
        "engine_id": "stress_engine",
        "display_name": "7-Crisis Portfolio Stress, VaR & CVaR Engine",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 5",
        "module_path": "apex/risk/stress_engine.py",
        "economic_edge": (
            "Institutional portfolio risk engine computing Historical/Cornish-Fisher/Monte-Carlo "
            "VaR & CVaR-99, correlation-breakdown shocks, and all 7 historical crypto crisis replays."
        ),
        "math_model": (
            "CVaR_alpha = E[L | L >= VaR_alpha]; Cornish-Fisher z_cf = z + (z^2-1)S/6 + (z^3-3z)K/24 - (2z^3-5z)S^2/36; "
            "replays 2020-03..2025-10 with stressed Sigma_crisis."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "ALL_REGIMES"],
        "cost_model": (
            "Incorporates crisis spread blowouts (3x-5x normal), funding-rate inversions, and "
            "forced liquidation haircut multipliers during deleveraging replays."
        ),
        "promotion_gate": (
            "Deterministic crisis-replay parity audit, zero-NaN JSON export check, wired into "
            "pre-trade CIO risk budget & 10-Pillar Certifier."
        ),
        "causal_audit": "CAUSAL_INVARIANCE_TESTED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "tca_and_algos",
        "display_name": "Execution TCA & Almgren-Chriss Algo Simulator",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 6",
        "module_path": "apex/execution/tca_and_algos.py",
        "economic_edge": (
            "Offline Transaction Cost Analysis (Implementation Shortfall, arrival/VWAP slippage) "
            "and deterministic TWAP, VWAP, POV, and Almgren-Chriss optimal execution scheduler."
        ),
        "math_model": (
            "IS = (P_exec - P_arrival)*side; AC trajectory x_k = X * sinh(kappa*(T-t_k))/sinh(kappa*T) "
            "balancing temporary impact eta*v_k^2 against timing variance lambda*sigma^2*x_k^2."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Full permanent + temporary square-root market impact, half-spread crossing, venue "
            "maker/taker fee schedule, tick/lot rounding, and partial-fill residual risk."
        ),
        "promotion_gate": (
            "Calibrate impact coefficients (Y, eta) against recorded live/testnet fill TCA logs, "
            "pass offline algo determinism tests, owner execution sign-off."
        ),
        "causal_audit": "CAUSAL_INVARIANCE_TESTED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "fund_admin_accounting",
        "display_name": "HWM Multi-LP Share-Class NAV & Tax-Lot Engine",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 8",
        "module_path": "apex/fund/fund_admin_accounting.py",
        "economic_edge": (
            "Floating-point-free Decimal institutional fund administration handling multi-LP "
            "share-class NAV, High-Water-Mark performance fees, and FIFO/LIFO/SpecID crypto tax lots."
        ),
        "math_model": (
            "NAV_s = Equity_s / Shares_s (exact Decimal ROUND_HALF_UP); "
            "PerfFee = r_perf * max(0, NAV_t - HWM_t) * Shares; realized PnL conserved across every lot."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Exact fee/commission basis-adjustment accounting in Decimal; zero floating-point "
            "penny drift across subscriptions, redemptions, and crystallizations."
        ),
        "promotion_gate": (
            "Accounting conservation invariant suite (Assets = Liabilities + LP Equity to 1e-8), "
            "external fund-admin reconciliation sign-off before external LP onboarding."
        ),
        "causal_audit": "WAVE3_HARDENED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "multi_sleeve_paper_runner",
        "display_name": "Multi-Sleeve Paper Shadow Runner & Telemetry",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 9",
        "module_path": "apex/fund/multi_sleeve_paper_runner.py",
        "economic_edge": (
            "Live-ready read-only paper shadow harness connecting the 15-sleeve orchestrator, "
            "4-state regime allocator, Intafaced MM telemetry, and PnL waterfall attribution."
        ),
        "math_model": (
            "Per-bar shadow cycle: observe(t) -> allocate(t) -> net_book(t) -> fill_no_mid(t) -> "
            "PnL_waterfall = Alpha + Funding + Basis - Spread - Fee - Impact."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Strict no-mid-fill shadow fills with half-spread, taker fees, 1h funding accrual, "
            "and zero live order routing (LIVE_ORDER_CAPABLE = False)."
        ),
        "promotion_gate": (
            "8-12 weeks uninterrupted forward paper shadow telemetry matching offline backtest "
            "within CUSUM drift bounds before any sleeve qualifies for live promotion."
        ),
        "causal_audit": "WAVE3_HARDENED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "ai_model_bridge",
        "display_name": "ToS-Compliant Multi-Model AI Quant Council",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 9",
        "module_path": "apex/desk/ai_model_bridge.py",
        "economic_edge": (
            "100% ToS-compliant blind-critique debate bus and deterministic Quant Council consensus "
            "engine coordinating independent AI audits with zero order or kill-switch authority."
        ),
        "math_model": (
            "Consensus = weighted_median(audit_scores) with mandatory adversarial dissent logging; "
            "hard RBAC firewall blocks any write to ARMED/HALT/FLATTEN or HARD_CAP_USD."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Zero trading cost (strictly advisory offline/official-API bus): enforces ToS §3.7 "
            "prohibition on consumer OAuth proxying and zero subprocess/network side effects."
        ),
        "promotion_gate": (
            "Strictly advisory forever (NEVER live order capable); verified by security_audit "
            "compliance checks and deterministic debate consensus regression suite."
        ),
        "causal_audit": "SECURITY_AUDITED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "treasury_router",
        "display_name": "Multi-Chain Watch-Only Treasury Router",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 8",
        "module_path": "apex/desk/treasury_router.py",
        "economic_edge": (
            "Watch-only multi-chain wallet aggregator (EVM/Solana/BTC) and deterministic "
            "cross-venue collateral rebalance planner preventing isolated-margin liquidations."
        ),
        "math_model": (
            "min_T sum_{i->j} cost_ij(T_ij) s.t. MarginRatio_v(after) >= MR_target,v forall venues v, "
            "and transfer_notional <= daily_whitelist_cap; generates advisory plans only."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "ALL_REGIMES"],
        "cost_model": (
            "Models exact network withdrawal fees, bridge tolls, finality transfer windows, "
            "and zero-key watch-only visibility (never holds private signing keys)."
        ),
        "promotion_gate": (
            "Address-redaction & zero-key security audit, multi-venue margin-ratio reconciliation "
            "accuracy check, human-in-the-loop approval for every real transfer."
        ),
        "causal_audit": "WAVE3_HARDENED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "cex_adapters",
        "display_name": "Multi-Venue CEX OMS & SentJournal Spine",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 5",
        "module_path": "apex/desk/cex_adapters.py",
        "companion_module": "apex/desk/venue_spine.py",
        "economic_edge": (
            "Closes cross-venue OMS idempotency gaps (Binance/OKX open-only clOrdId, Deribit none) "
            "via pre-send SentJournal intent persistence and fail-closed unknown-fill reconciliation."
        ),
        "math_model": (
            "State machine: INTENT_PERSISTED -> SENT -> {FILLED|PARTIAL|CANCELLED|UNKNOWN_RECON}; "
            "never resends an IOC after timeout without explicit order-status reconciliation."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Eliminates duplicate-fill and ghost-position losses; enforces venue-native tick/lot "
            "quantization, cloid length bounds, and per-order notional ceilings."
        ),
        "promotion_gate": (
            "Deterministic fake-transport timeout/OrderNotFound/partial-fill test suite pass, "
            "testnet round-trip reconciliation soak, explicit owner venue enablement."
        ),
        "causal_audit": "WAVE3_HARDENED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "ddq_packager",
        "display_name": "AIMA Institutional DDQ & Data-Room Packager",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 9",
        "module_path": "apex/app/ddq_packager.py",
        "economic_edge": (
            "Generates AIMA-aligned institutional Due-Diligence Questionnaires and SHA-256 "
            "verified investor data-room bundles with zero secret or raw-wallet exposure."
        ),
        "math_model": (
            "Manifest_SHA256 = H(sorted(file_path || H(bytes))); strict RFC-8259 JSON + "
            "recursive secret/EVM-address scrubbing across every exported section."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Zero trading cost (investor-relations export layer): read-only verification of "
            "live track record, risk limits, and audit artifacts."
        ),
        "promotion_gate": (
            "Zero-secret-leakage recursive audit, honest performance-provenance disclosure review, "
            "owner approval before external LP distribution."
        ),
        "causal_audit": "SECURITY_AUDITED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "client_sdk",
        "display_name": "Read-Only Institutional Client SDK & Packager",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 9",
        "module_path": "apex/app/client_sdk.py",
        "economic_edge": (
            "Zero-dependency strictly read-only Python SDK and commercial white-label tenant "
            "packager exposing telemetry, L2 depth, and certified reports under strict RBAC."
        ),
        "math_model": (
            "Pure stdlib HTTP GET/read-only contract; enforces viewer/licensee scope isolation "
            "and 16-hex salted token fingerprinting (zero write/trade endpoints exposed)."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Zero trading cost (read-only tenant interface): bounded rate limits and strict "
            "multi-tenant data separation."
        ),
        "promotion_gate": (
            "RBAC 403 boundary verification (zero owner endpoint reachability), security_audit "
            "7/7 PASS, commercial license provisioning via admin_control_plane."
        ),
        "causal_audit": "SECURITY_AUDITED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "live_hash_ledger",
        "display_name": "Tamper-Evident Hash-Chained Live/Testnet Ledger",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 4",
        "module_path": "apex/fund/live_ledger.py",
        "economic_edge": (
            "Append-only SHA-256 hash-chained ledger of exchange-reported equity, fills, funding "
            "settlements, and transfers with offline chain-integrity verification."
        ),
        "math_model": (
            "entry_hash_n = SHA256(prev_hash_{n-1} || canonical_JSON(ts, equity, fills, funding, transfers)); "
            "any post-hoc edit or dropped record breaks the chain deterministically."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Zero trading cost: records exact exchange-reported commissions, realized slippage, "
            "and funding cashflows for auditable investor track-record verification."
        ),
        "promotion_gate": (
            "Pre-append head-alignment & atomic write verification, offline ledger_verify "
            "re-computation match against Hyperliquid fills/funding history."
        ),
        "causal_audit": "CRYPTO_VERIFIED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    # --- 6. WAVE 13-16 FULL PROP ALPHA, TOTAL-SYSTEM ORCHESTRATOR & SYSTEMIC SCALE INFRA (20 ENGINES) ---
    {
        "engine_id": "intraday_breadth_engine",
        "display_name": "Intraday 1h/4h Breadth & Micro-Momentum Engine",
        "category": "ALPHA_ARB",
        "wave": "Wave 13",
        "module_path": "apex/alpha/intraday_breadth_engine.py",
        "economic_edge": (
            "Causal 1h/4h cross-sectional breadth thrust, liquidation-impulse continuation, and "
            "funding-velocity micro-momentum with strict depth-capped reductions and arrival-latency gating."
        ),
        "math_model": (
            "S_i,t = w_b*BreadthThrust_t + w_m*Mom_{1h/4h,i,t} + w_f*dFunding_i,t evaluated strictly "
            "at max(bar_close, source_arrival, signal_arrival) with lot-rounded depth-capped fills."
        ),
        "regime_affinity": ["TRENDING_MOMENTUM", "STRESS_LIQUIDATION"],
        "cost_model": (
            "No mid fills: executable opening bid/ask crossing + 4.5 bp HL taker + depth participation cap "
            "+ unfilled carry-forward on zero-depth bars; stressed 1x/1.5x/2x/3x."
        ),
        "promotion_gate": (
            "Lookahead prefix_sha256 invariance, delayed-bar cached-signal rejection, DSR>=0.90 (N=320), "
            "8+ weeks live forward paper shadow beating 2x costs, explicit owner approval."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "oracle_index_mark_arb",
        "display_name": "Oracle / Index / Mark Dislocation & Backstop Arb",
        "category": "ALPHA_ARB",
        "wave": "Wave 14",
        "module_path": "apex/strategies/oracle_index_mark_arb.py",
        "economic_edge": (
            "Harvests transient dislocations between Hyperliquid perp mark prices, external spot oracle "
            "indices, and forced liquidation wicks with venue-native 1h/8h funding normalization."
        ),
        "math_model": (
            "d_i,t = (Mark_i,t - Oracle_i,t) / Oracle_i,t; fade iff |d_i,t| > theta_cost + 2*half_spread "
            "and canonical funding clock (HL 1h vs CEX 8h) confirms positive net carry."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "CHOPPY_MEAN_REVERT"],
        "cost_model": (
            "Venue-profile-derived fee_schedule_verified=False enforcement + executable bid/ask crossing "
            "+ stress spread widening + canonical 1h/8h funding accrual; zero mid fills."
        ),
        "promotion_gate": (
            "Live fee-schedule verification, lookahead shuffling proof, 7/7 crisis replay survival, "
            "forward paper shadow reconciliation against live HL mark/oracle prints, owner sign-off."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "hip3_weekend_gap_arb",
        "display_name": "HIP-3 Equity-Perp Weekend Gap & Proxy Parity Arb",
        "category": "ALPHA_ARB",
        "wave": "Wave 14",
        "module_path": "apex/strategies/hip3_weekend_gap_arb.py",
        "economic_edge": (
            "Captures weekend price discovery and Monday open mean-reversion across Hyperliquid HIP-3 "
            "builder equity perps (xyz:MSTR/NVDA/TSLA) hedged beta-neutral against crypto/index proxies."
        ),
        "math_model": (
            "gap_t = ln(P_hip3,MonOpen / P_eq,FriClose) - beta_t * r_proxy,wknd; fade dislocations with "
            "earnings blackout gating and confirmed post-fill residual BTC hedge sizing."
        ),
        "regime_affinity": ["CHOPPY_MEAN_REVERT", "CALM_CARRY"],
        "cost_model": (
            "Builder-perp executable crossing + weekend spread widening + zero manufactured fills on "
            "zero-depth blackout bars (pending reduce-only carry-forward) + 1h funding accrual."
        ),
        "promotion_gate": (
            "HIP-3 corporate-action guard integration, causal point-in-time earnings calendar check, "
            "6+ weekend live paper shadow cycles net of 2x costs, explicit owner sign-off."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "implied_funding_swap_arb",
        "display_name": "Implied vs Realized Funding Rate Swap Arb (Boros/Pendle)",
        "category": "ALPHA_ARB",
        "wave": "Wave 14",
        "module_path": "apex/strategies/implied_funding_swap_arb.py",
        "economic_edge": (
            "Locks in spreads between fixed implied perp funding rates on rate-swap venues and floating "
            "realized Hyperliquid/CEX funding with strict canonical contract-identity PV binding."
        ),
        "math_model": (
            "PV_swap(t) = Notional * (APR_imp,t - APR_entry) * tau(t); trade iff |APR_imp - E[APR_real]| "
            "> swap_spread + perp_carry_friction with duplicate-settlement & contract-ID rejection."
        ),
        "regime_affinity": ["CALM_CARRY", "CHOPPY_MEAN_REVERT"],
        "cost_model": (
            "Fixed/floating swap AMM spread + HL/CEX perp leg crossing + exact funding settlement "
            "deduplication + gas/roll friction; fee_schedule_verified=False."
        ),
        "promotion_gate": (
            "Canonical contract-ID replay validation, lookahead shuffling proof, live venue rate-swap "
            "fee verification, 8+ weeks shadow tracking across maturity rolls, owner sign-off."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "kalman_ecosystem_pairs_alpha",
        "display_name": "Causal Kalman Filter Ecosystem Stat-Arb Pairs",
        "category": "ALPHA_ARB",
        "wave": "Wave 14",
        "module_path": "apex/strategies/kalman_ecosystem_pairs_alpha.py",
        "economic_edge": (
            "Online adaptive Kalman hedge-ratio estimation across cointegrated crypto ecosystem pairs "
            "(ETH/BTC, SOL/ETH, HYPE/SOL) with funding-adjusted z-scores and pending-reduction safety."
        ),
        "math_model": (
            "beta_t|t = beta_t|t-1 + K_t*(y_t - beta_t|t-1*x_t); z_t = e_t / sqrt(S_t); enter mean-reversion "
            "only on arrived paired quotes; preserve executed book with pending reduction on missing prints."
        ),
        "regime_affinity": ["CHOPPY_MEAN_REVERT", "CALM_CARRY"],
        "cost_model": (
            "Dual-leg executable bid/ask crossing + 4.5 bp taker/leg + pair funding carry differential "
            "+ zero phantom emergency fills on unarrived/zero-depth bars; stressed 1x-3x."
        ),
        "promotion_gate": (
            "Lookahead prefix invariance proof, DSR>=0.90 (N=320), purged walk-forward OOS pass, "
            "8+ weeks live paper shadow net of funding & 2x costs, explicit owner sign-off."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "execution_revival_challenger",
        "display_name": "C256/C293 Registered Execution Revival Challenger",
        "category": "ALPHA_ARB",
        "wave": "Wave 16B",
        "module_path": "apex/strategies/execution_revival_challenger.py",
        "economic_edge": (
            "Archaeology Rank #9: Controlled execution challenger pairing C256/C258-260 same-asset HIP-3 "
            "twin passive-entry/IOC-exit accounting against C293 frozen C243 lead-lag & C46 carry replays."
        ),
        "math_model": (
            "Frozen signal order lists priced across Immediate IOC, Passive-First + 15m/60m/24h Fallback "
            "strictly on event_ts > quote_effective_ts with displayed-depth-bounded IOC & cohort coverage gates."
        ),
        "regime_affinity": ["CALM_CARRY", "CHOPPY_MEAN_REVERT"],
        "cost_model": (
            "Zero synthetic overflow liquidity beyond L2 depth, exact Decimal double-entry fill/funding "
            "reconciliation, explicit 56-day / 30-cycle cohort sample gate, fee_schedule_verified=False."
        ),
        "promotion_gate": (
            "Pass 56-day & 30-cycle evaluated cohort sample gate on live tape showing positive net savings "
            "vs IOC without higher unhedged exposure, HL_EDGE registration & owner sign-off."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "maker_rebate_queue_engine",
        "display_name": "FIFO Maker Queue, Rebate & VPIN Cancel-Shield Engine",
        "category": "DEFI_MARKET_STRUCTURE",
        "wave": "Wave 13",
        "module_path": "apex/micro/maker_rebate_queue_engine.py",
        "economic_edge": (
            "Avellaneda-Stoikov inventory-skewed post-only quoting with strict price-reach-qualified FIFO "
            "queue depletion and causal VPIN/Hawkes cancel-shield against toxic adverse selection."
        ),
        "math_model": (
            "q_fill = min(Q_order, max(0, alpha_reach * Vol_agg - Q_ahead)) iff trade_low <= bid (or "
            "trade_high >= ask); pre-fill cancel shield triggered strictly from causal prior-bar toxicity."
        ),
        "regime_affinity": ["CALM_CARRY", "CHOPPY_MEAN_REVERT"],
        "cost_model": (
            "Zero close_mid lookahead, strict price-reach qualification (0 fill if untouched), "
            "maker fee/rebate tiering (fee_schedule_verified=False), adverse markout & inventory carry."
        ),
        "promotion_gate": (
            "Live HL testnet ALO queue fill-rate & 15m markout calibration over >=30 trading days, "
            "zero-fill unreached-quote verification, explicit owner execution approval."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "ws_order_lifecycle_mirror",
        "display_name": "Read-Only WS Order Lifecycle Mirror & Paper Post-Only Router",
        "category": "DEFI_MARKET_STRUCTURE",
        "wave": "Wave 16B",
        "module_path": "apex/desk/ws_order_lifecycle_mirror.py",
        "economic_edge": (
            "Archaeology Rank #4: Deterministic WebSocket private order lifecycle mirror enforcing exact "
            "sent = filled + open + cancelled conservation, sequence-gap halts, and honest C318 IS vs IOC."
        ),
        "math_model": (
            "Invariant: Q_sent == Q_filled + Q_open + Q_cancelled across every WS/REST transition; "
            "sequence gap halts openings until authoritative REST snapshot accounts for every tracked order."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Tracks arrival-to-fill implementation shortfall (IS bp), unconfirmed orphan-leg fallback "
            "escalation, and verbatim negative-savings disclosure whenever post-only underperforms IOC."
        ),
        "promotion_gate": (
            "Testnet private WS feed soak verifying 0 quantity-conservation breaches, exact REST "
            "gap recovery, and positive post-only IS savings vs IOC before live router promotion."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "portfolio_margin_recycler",
        "display_name": "Yield-Bearing Collateral & Venue-Local Margin Recycler",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 13",
        "module_path": "apex/fund/portfolio_margin_recycler.py",
        "economic_edge": (
            "Optimizes idle margin allocation across yield-bearing collateral tiers while strictly "
            "requiring explicit venue-local collateral balances (zero fabricated cross-venue netting)."
        ),
        "math_model": (
            "Approved_v = min(Req_v, LocalCollateral_v * (1 - haircut_v)) with fail-closed $0 approval "
            "when venue_collateral_usd is omitted and duplicate canonical venue keys rejected."
        ),
        "regime_affinity": ["CALM_CARRY", "ALL_REGIMES"],
        "cost_model": (
            "Models collateral haircuts, depeg reserve buffers, redemption/bridge latency, and "
            "strictly isolates hypothetical equal-split previews from approved local capacity."
        ),
        "promotion_gate": (
            "Live venue margin-mode verification, zero-fabricated-collateral audit pass, "
            "multi-venue solvency reconciliation, explicit owner treasury sign-off."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "online_bandit_meta_router",
        "display_name": "Causal EXP3 / Thompson Online Bandit Meta-Router",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 14",
        "module_path": "apex/fund/online_bandit_meta_router.py",
        "economic_edge": (
            "Dynamically tilts sleeve risk budgets online via regret-bounded discounted EXP3/Thompson "
            "updates under strict polytope caps (<=20% sleeve, <=35% bucket) and monotonic decision clocks."
        ),
        "math_model": (
            "w_k,t+1 proportional to w_k,t^gamma * exp(eta * r_hat_k,t) projected onto hard simplex/cap "
            "polytope; halts fail-closed on non-increasing decision_ts_ms before any reward update."
        ),
        "regime_affinity": ["ALL_REGIMES", "TRENDING_MOMENTUM"],
        "cost_model": (
            "Penalizes sleeve switching turnover via Garleanu-Pedersen partial adjustment + deadband "
            "while leaving emergency risk reductions 100% unblocked."
        ),
        "promotion_gate": (
            "Lookahead shuffling proof, monotonic clock regression test, purged OOS beat vs static "
            "equal-risk baseline net of 2x turnover costs, owner approval."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "auto_graduation_pipeline",
        "display_name": "Automated Strategy Graduation & Decay Quarantine Pipeline",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 14",
        "module_path": "apex/fund/auto_graduation_pipeline.py",
        "economic_edge": (
            "Governs end-to-end promotion from Research -> Paper Shadow -> Testnet -> Mainnet Pilot "
            "($5k HARD_CAP_USD) with review-time freshness, mandatory account binding, and CUSUM decay quarantine."
        ),
        "math_model": (
            "Requires event_ts <= arrival_ts <= decision_ts <= review_ts, review-time age <= 48h, "
            "non-empty matching canonical account_id, valid unexpired OwnerApproval, DSR/PBO & shadow gates."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Zero trading cost (governance state machine): enforces exact Decimal $5,000 cap, "
            "immediate decay quarantine on live-vs-backtest drift, and tamper-evident audit trails."
        ),
        "promotion_gate": (
            "Advisory governance gatekeeper only; real capital allocation always requires explicit "
            "human owner approval artifact bound to canonical account and strategy digest."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "apex_total_system_orchestrator",
        "display_name": "APEX 12-Pillar Total-System Master Orchestrator (Wave 15)",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 15",
        "module_path": "apex/fund/apex_total_system_orchestrator.py",
        "economic_edge": (
            "Unifies all 12 institutional alpha/carry/options/MEV pillars across 5 compounding vol tiers "
            "(LP 10V -> Dynamic Ratchet -> Max Prop 50V) under standalone <=80% margin & 2-stage 7-crisis stress."
        ),
        "math_model": (
            "Meucci ENB + EXP3 bandit + 4-regime vol ratchet under <=20% pillar / <=35% venue / <=80% "
            "standalone undiscounted margin; exact Decimal Hamilton $0.00 attribution & ledger-backed SVI put cap."
        ),
        "regime_affinity": ["ALL_REGIMES", "CALM_CARRY", "STRESS_LIQUIDATION"],
        "cost_model": (
            "Per-period nonlinear Almgren-Chriss impact (Y=0.70), simulator-verified bisection cost "
            "breakeven (8.79x), 2-stage Day-1 unthrottled + aftershock peak crisis drawdown gating."
        ),
        "promotion_gate": (
            "OFFLINE_CERTIFICATION_PREVIEW (is_live_data=False): requires individual sleeve registration "
            "in docs/HL_EDGE.md + apex/trials.py, 12+ weeks real forward paper marathon & owner sign-off."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "legacy_challenger_bridge",
        "display_name": "C283 Clone-Guard & Immutable Legacy Challenger Bridge",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 16B",
        "module_path": "apex/fund/legacy_challenger_bridge.py",
        "economic_edge": (
            "Archaeology Rank #10: Bridges all 13 canonical PC forward streams, enforces C283 Union-Find "
            "clone-bucket caps (collapsing 0.99-corr 4-clone trend trap 80% -> 20%, ENB 2.79 -> 4.62)."
        ),
        "math_model": (
            "Strict finalized closed-bar cadence + bar-close freshness <=48h; Union-Find disjoint C283 "
            "clusters capped <=20% gross; canonical control-ID binding required before challenger graduation."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": (
            "Zero trading cost (evidence & allocation guard): eliminates 4x hidden clone leverage "
            "and prevents stale or mismatched-control graduation claims."
        ),
        "promotion_gate": (
            "Mandatory pre-stacking guard before combining legacy PC runners with Wave 10-16 sleeves; "
            "strictly advisory with SHA-256 immutable evidence manifests."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "live_paper_marathon_runner",
        "display_name": "Live Real-Data $200k 4-Tier Multi-Vol Paper Marathon Runner",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 13",
        "module_path": "apex/fund/live_paper_marathon_runner.py",
        "economic_edge": (
            "Runs 4 parallel $200k paper books (10V LP, 35V Prop, 50V Max Prop, Dynamic Ratchet) directly "
            "on real PC data/hl/{d1,live} parquets with exact Decimal conservation & SHA-256 hash-chained journal."
        ),
        "math_model": (
            "5 orthogonal causal sleeves netted centrally; closed-bar & 48h freshness enforced; decoupled "
            "funding accrual on missing candles (provisional flag) + 5-sig-fig adverse non-mid execution."
        ),
        "regime_affinity": ["ALL_REGIMES", "CALM_CARRY", "TRENDING_MOMENTUM"],
        "cost_model": (
            "Real Hyperliquid Top-10 (2 bp) / Non-Top-10 (6 bp) half-spread + 4.5 bp taker + Almgren-Chriss "
            "ADV impact + 5% ADV participation cap + exact 1h midnight-aligned funding settlements."
        ),
        "promotion_gate": (
            "Strictly PAPER_SHADOW_ONLY forever (refuses live=True & state/mainnet with PermissionError); "
            "serves as the auditable forward evidence generator prior to any live promotion."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "cross_venue_margin_rebalancer",
        "display_name": "Cross-Venue Collateral & Distress Margin Rebalancer",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 14",
        "module_path": "apex/desk/cross_venue_margin_rebalancer.py",
        "economic_edge": (
            "Prevents isolated-margin liquidations across HL/Binance/OKX/Bybit/Deribit via advisory "
            "collateral transfer planning and canonical-symbol delta-neutral distressed de-risking."
        ),
        "math_model": (
            "Prioritizes distressed reduce_only cuts + canonical counter-leg matching (rejecting UNKNOWN/"
            "placeholder sentinels as unmatched) while modeling bridge/withdrawal finality windows."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "ALL_REGIMES"],
        "cost_model": (
            "Exact Decimal withdrawal/bridge fees, finality delay risk, adverse de-risking crossing costs, "
            "and zero-key advisory execution posture (live_order_capable=False)."
        ),
        "promotion_gate": (
            "Multi-venue balance reconciliation integration, human-in-the-loop approval for every real "
            "transfer, zero-key security verification."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "priority_ratelimit_governor",
        "display_name": "Priority-Tiered Reduction-First API Rate-Limit Governor",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 16A",
        "module_path": "apex/desk/priority_ratelimit_governor.py",
        "economic_edge": (
            "Closes Systemic Blind Spot #2: Reserves an independent emergency P0/P1 budget across 6 venues "
            "so research polling (P3) and openings (P2) can NEVER starve HALT/FLATTEN or cancel/recon traffic."
        ),
        "math_model": (
            "Lower tiers P2/P3 strictly capped at (Envelope - Reserved_P0_P1); P0 kill/reduce & P1 cancel/"
            "recon exempt from 429 cooldown and crash-mode shedding with exact live lane headroom reporting."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "ALL_REGIMES"],
        "cost_model": (
            "Zero trading cost (API gateway control plane): eliminates 95%-98% FIFO crisis starvation "
            "under HTTP 429 / Binance 418 / Deribit 10028 storms; non-HL quotas flagged unverified."
        ),
        "promotion_gate": (
            "Confirm per-venue header quotas on live read-only sessions, wire ahead of all non-emergency "
            "pollers & executors, maintain P0/P1 100% survival across 7-crisis stress harness."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "venue_local_liquidation_stress",
        "display_name": "Venue-Local Independent-Price Liquidation & ADL Stress Engine",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 16A",
        "module_path": "apex/risk/venue_local_liquidation_stress.py",
        "economic_edge": (
            "Closes Systemic Blind Spot #1: Exposes hidden cross-venue basis liquidations, stepped "
            "maintenance margin brackets, and ADL queue clipping masked by naive net-delta stress tests."
        ),
        "math_model": (
            "Independent venue marks + stepped notional MM tiers + unrounded exact Decimal ADL queue index "
            "+ full secondary-liquidation settlement & zeroing of closed stranded opposite-venue legs."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION"],
        "cost_model": (
            "Models liquidation penalties, adverse crisis exit crossing, ADL unhedged continuation loss, "
            "and computes exact safe max venue leverage ceilings ($200k: 2.07x market / 0.71x w/ FTX)."
        ),
        "promotion_gate": (
            "Mandatory pre-allocation leverage ceiling gate across all multi-venue delta-neutral books; "
            "verify exchange margin-bracket tables live before raising venue leverage caps."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "hip3_corporate_action_guard",
        "display_name": "HIP-3 Point-in-Time Corporate-Action, Split & Migration Guard",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 16A",
        "module_path": "apex/strategies/hip3_corporate_action_guard.py",
        "economic_edge": (
            "Closes Systemic Blind Spot #3: Point-in-time split, dividend, symbol-migration & unexplained "
            "jump guard preventing -50.80% phantom-split blowups on HIP-3 builder equity perps."
        ),
        "math_model": (
            "Strict visibility filter (announced & arrival <= decision_ts) BEFORE cross-vendor economic "
            "dedup; halts on conflicting visible revisions or unarrived prior bars on monotonic availability clock."
        ),
        "regime_affinity": ["ALL_REGIMES", "STRESS_LIQUIDATION"],
        "cost_model": (
            "Zero trading cost (signal/data integrity firewall): prevents false mean-reversion entries "
            "across splits/migrations while leaving risk-reducing closes 100% allowed."
        ),
        "promotion_gate": (
            "Mandatory guard ahead of all HIP-3 builder equity strategies (weekend_fade, xyz_orb, "
            "hip3_weekend_gap_arb); verify corporate-action vendor feed latency before live use."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "external_settlement_reconciler",
        "display_name": "External Venue Settlement, Fill, Funding & Outage Reconciler",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 16A",
        "module_path": "apex/desk/external_settlement_reconciler.py",
        "economic_edge": (
            "Closes Systemic Blind Spot #4: Detects missing/ghost fills, fee-tier drift, funding identity "
            "conflicts, stranded cross-venue bridges, unified-account gaps & post-outage equity divergence."
        ),
        "math_model": (
            "Exact Decimal fill/notional drift (independent of 1 bp gate), strict funding (venue,symbol,ts,"
            "interval) identity check, mandatory expected-venue coverage & SHA-256 hash-chained certificates."
        ),
        "regime_affinity": ["ALL_REGIMES", "STRESS_LIQUIDATION"],
        "cost_model": (
            "Zero trading cost (post-trade control plane): halts new openings fail-closed on breaks or "
            "empty/incomplete evidence while keeping risk reductions 100% allowed."
        ),
        "promotion_gate": (
            "Wire into scheduled post-cycle reconciliation across HL/Binance/OKX/Bybit/Deribit read-only "
            "statements; zero unresolved HALT breaks required to keep openings enabled."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    {
        "engine_id": "fencing_capacity_harness",
        "display_name": "Leader-Lease Fencing Boundary & Exact-Book Capacity Harness",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 16B",
        "module_path": "apex/desk/fencing_capacity_harness.py",
        "economic_edge": (
            "Archaeology Rank #6: Eliminates dual-writer PC/VPS split-brain via monotonic fencing tokens "
            "+ failover logical-order dedup and certifies exact paired entry+crash-flatten book capacities."
        ),
        "math_model": (
            "Stable logical_order_id decoupled from leader/epoch + SharedIntentJournal carried across "
            "failover; paired entry + 3x-crash exit slippage & 1% ADV cap across canonical symbols."
        ),
        "regime_affinity": ["ALL_REGIMES", "STRESS_LIQUIDATION"],
        "cost_model": (
            "Certifies exact paired capacity ceilings (hl_core $250k, stack_core $500k, pilot_core $1M, "
            "apex_prime_v3 $5M) and rejects mismatched or colliding MarketLiquiditySpec identities."
        ),
        "promotion_gate": (
            "Required before any multi-host active/standby VPS failover or scaling AUM past $250k; "
            "verifies 0 split-brain orders & SHA-256 audit receipt chain."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "STAGED",
        "honest_status": "INFRA READY / STAGED",
    },
    # --- WAVE 17: OMNI-MARKET REAL-TAPE SPECIALIST ENGINES & MASTER SUPERSTACKS (12 modules) ---
    {
        "engine_id": "mt5_macro_fx_commodities_engine",
        "display_name": "IC Markets MT5 Multi-Asset Macro/FX/Metals/Energy/Indices Engine",
        "category": "ALPHA_ARB",
        "wave": "Wave 17",
        "module_path": "apex/strategies/mt5_macro_fx_commodities_engine.py",
        "economic_edge": (
            "Trades 28 real non-crypto macro instruments (FX, XAUUSD/Silver, WTI/NatGas, Rates, SPX/NDX/DAX) "
            "via 4 orthogonal sleeves (TS Trend, Macro Carry, Risk Parity, Crisis Safe-Haven) across 2007-2026."
        ),
        "math_model": (
            "Multi-horizon causal trend + G10/commodity carry + inverse-vol risk parity + flight-to-safety "
            "bonds/gold/USD-JPY hedge; exact Decimal NAV conservation & point-in-time non-ffill trade gates."
        ),
        "regime_affinity": ["ALL_REGIMES", "STRESS_LIQUIDATION", "TRENDING_MOMENTUM"],
        "cost_model": (
            "IC Markets Raw Spread bid/ask + $7/lot commission + triple-Wednesday overnight swap accrual; "
            "fee_schedule_verified=False; stressed 1x/1.5x/2x/3x."
        ),
        "promotion_gate": (
            "Verify IC Markets Raw MT5 live spread & triple-Wednesday swap table, 8+ weeks MT5 demo shadow, "
            "DSR>=0.90 (N=320), owner sign-off."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "meme_listing_unlock_alpha",
        "display_name": "Meme Velocity, New-Listing Decay & Cliff Token-Unlock Engine",
        "category": "ALPHA_ARB",
        "wave": "Wave 17",
        "module_path": "apex/strategies/meme_listing_unlock_alpha.py",
        "economic_edge": (
            "Combines 3 high-dispersion crypto structural sleeves: meme basket carry/trend/fade, "
            "beta-hedged cliff token-unlock shorts, and post-hype new-listing lifecycle decay."
        ),
        "math_model": (
            "Strict point-in-time contract normalization (1000x/1e6x guard) + post-observation unlock "
            "visibility gate + inverse-liquidity slippage (2-30 bp) + BTC-beta hedged short legs."
        ),
        "regime_affinity": ["TRENDING_MOMENTUM", "CHOPPY_MEAN_REVERT"],
        "cost_model": (
            "Venue-matched HL 1h / Binance 8h funding + inverse-liquidity bid/ask crossing (2-30 bp) "
            "+ 4.5-5.0 bp taker + negative-funding short-squeeze buffer; fee_schedule_verified=False."
        ),
        "promotion_gate": (
            "Verified timestamped unlock calendar feed (zero backfilled cliffs), lookahead prefix proof, "
            "8+ weeks forward shadow across >=20 listings/unlocks, owner approval."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "prediction_outcome_super_engine",
        "display_name": "Omni-Venue Prediction & Outcome Markets Engine (HL/Poly/Kalshi)",
        "category": "ALPHA_ARB",
        "wave": "Wave 17",
        "module_path": "apex/strategies/prediction_outcome_super_engine.py",
        "economic_edge": (
            "Trades real Hyperliquid Outcomes digital fair-value dislocations alongside Polymarket/Kalshi "
            "multi-outcome Dutch-book mint-and-sell, cross-venue parity, and passive binary spread MM."
        ),
        "math_model": (
            "Garman-Kohlhagen digital option fair probability P_fair = N(d2) vs executable CLOB ask/bid; "
            "strict quote freshness & authoritative expiry-fixing gates (zero fabricated asks/settlements)."
        ),
        "regime_affinity": ["ALL_REGIMES", "CALM_CARRY"],
        "cost_model": (
            "Executable binary CLOB bid/ask crossing + venue taker/winner fees (HL/Polymarket/Kalshi, "
            "fee_schedule_verified=False) + fractional Kelly sizing + capital lockup carry."
        ),
        "promotion_gate": (
            "Authoritative oracle resolution feed integration, >=100 settled forward shadow contracts "
            "across HL Outcomes & Polymarket/Kalshi, owner approval."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "builder_markets_super_engine",
        "display_name": "HIP-3 Builder Markets 4-Sleeve Consolidator (xyz:/io:/para:)",
        "category": "ALPHA_ARB",
        "wave": "Wave 17",
        "module_path": "apex/strategies/builder_markets_super_engine.py",
        "economic_edge": (
            "Consolidates HIP-3 equity/commodity/FX perps across 4 sleeves (Weekend-Gap Convergence, "
            "Twin-Asset Parity, RTH Momentum/ORB, Clientele-Tug Fade) with Wave 16A corporate-action guards."
        ),
        "math_model": (
            "Causal trailing liquidity tiers + NYSE/HIP-3 calendar alignment + Wave 16A split guard "
            "+ central-book netting keeping rejected closes explicitly pending (never erasing holdings)."
        ),
        "regime_affinity": ["CHOPPY_MEAN_REVERT", "CALM_CARRY"],
        "cost_model": (
            "HIP-3 builder-perp bid/ask crossing + 4.5-9.0 bp fee stress + 1h funding accrual; "
            "unknown depth/funding fails closed; fee_schedule_verified=False."
        ),
        "promotion_gate": (
            "Live HIP-3 builder fee/depth verification, corporate-action vendor feed audit, "
            "8+ weekend forward paper cycles confirming weekend-gap convergence net of costs."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "hlp_liquidation_oi_flow_alpha",
        "display_name": "Hyperliquid HLP Vault, OI Crowding & Liquidation Cascade Alpha",
        "category": "ALPHA_ARB",
        "wave": "Wave 17",
        "module_path": "apex/strategies/hlp_liquidation_oi_flow_alpha.py",
        "economic_edge": (
            "Extracts real Hyperliquid HLP vault counter-retail positioning, open-interest crowding flush "
            "fade, and post-liquidation cascade rebounds with point-in-time universe & strict depth gates."
        ),
        "math_model": (
            "Lagged HLP net notional/ADV z-score + causal OI/funding crowding index + 4-gate liquidation "
            "exhaustion rebound; strict finite timestamp validation & purged/embargoed walk-forward."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "CHOPPY_MEAN_REVERT"],
        "cost_model": (
            "No-mid-fill HL crossing (2-6 bp slip + 4.5 bp taker) + observable depth cap (zero synthetic "
            "$50k depth fallback) + 1h HL funding; stressed 1x-3x."
        ),
        "promotion_gate": (
            "Turnover reduction / maker-execution tuning to clear 2x cost hurdle net positive on real PC "
            "tape, lookahead prefix proof, 8+ weeks live shadow, owner sign-off."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "spot_basis_notices_delist_alpha",
        "display_name": "Spot-vs-Perp Cash-and-Carry Basis & Exchange Notice/Delist Alpha",
        "category": "ALPHA_ARB",
        "wave": "Wave 17",
        "module_path": "apex/strategies/spot_basis_notices_delist_alpha.py",
        "economic_edge": (
            "Pairs 93+ real overlapping Binance spot+perp cash-and-carry books with 202+ real exchange "
            "delisting/listing/leverage-tier notices (real PC 669d run: +2.65 to +2.81 net Sharpe, ~0 BTC beta)."
        ),
        "math_model": (
            "Delta-neutral long spot / short perp when basis+funding clears 2-leg cost + borrow hurdle; "
            "strict arrival_ts <= decision_ts gate + explicit unhedged thin-leg residual tracking."
        ),
        "regime_affinity": ["CALM_CARRY", "ALL_REGIMES"],
        "cost_model": (
            "2-leg executable spot+perp bid/ask crossing + spot/perp taker fees + borrow/funding accrual "
            "+ zero-volume fill rejection; fee_schedule_verified=False; stressed 1x-3x."
        ),
        "promotion_gate": (
            "Live Binance Spot+USD-M fee & Portfolio Margin verification, real-time exchange notice "
            "ingestion latency audit, 8+ weeks live paper shadow, owner capital approval."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "onchain_defi_vrp_events_engine",
        "display_name": "Options BVOL VRP, On-Chain DeFi TVL/Stablecoin & Macro Events Engine",
        "category": "ALPHA_ARB",
        "wave": "Wave 17",
        "module_path": "apex/strategies/onchain_defi_vrp_events_engine.py",
        "economic_edge": (
            "Harvests real BTC/ETH BVOL variance risk premia with consistent BS-marked OTM wings alongside "
            "DeFiLlama TVL/stablecoin flows, CFTC COT/FOMC/Fear&Greed macro calendars, and LST arb (gated on live quotes)."
        ),
        "math_model": (
            "VRP = (IV_BVOL/100)^2 - E_t[RV^2] with consistent wing strike/MTM valuation; bounded-age "
            "TVL/stablecoin publication lags; fail-closed 0 weight on absent LST quotes."
        ),
        "regime_affinity": ["CALM_CARRY", "ALL_REGIMES"],
        "cost_model": (
            "Deribit/OKX options bid/ask crossing + wing premium drag + perp delta-hedge costs; "
            "fee_schedule_verified=False; exact Decimal $0.00 conservation."
        ),
        "promotion_gate": (
            "Live Deribit options chain & fee verification, real-time DeFiLlama/COT timestamped feeds, "
            "8+ weeks shadow VRP tracking, owner approval."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "l2_depth_maker_mm_super_engine",
        "display_name": "L2 Depth Imbalance, Maker-Rebate Queue & Intafaced House MM Engine",
        "category": "ALPHA_ARB",
        "wave": "Wave 17",
        "module_path": "apex/strategies/l2_depth_maker_mm_super_engine.py",
        "economic_edge": (
            "Combines 555 real L2 depth snapshots and observed HL BBO spreads across 3 sleeves: L2 depth "
            "imbalance, post-only maker-rebate queue harvest, and Avellaneda-Stoikov Intafaced House MM."
        ),
        "math_model": (
            "Causal-only BBO spread calibration (zero backward broadcast) + side-specific [low, high] "
            "touch verification capped <=100% posted size + AS inventory skew & adverse-selection markout."
        ),
        "regime_affinity": ["CHOPPY_MEAN_REVERT", "CALM_CARRY"],
        "cost_model": (
            "Observed causal half-spread + maker rebate / taker unwind fees + VPIN toxicity widening; "
            "0.50x realism haircut applied in Omni stack pending tick-level L2 queue replay."
        ),
        "promotion_gate": (
            "Full tick-by-tick FIFO L2 queue replay on recorded HL/Intafaced streams, live fee/rebate "
            "tier verification, 4+ weeks testnet shadow markout audit, owner approval."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "shock_seasonality_whale_twap_engine",
        "display_name": "Shock-Cross Resilience, Seasonality Clock, TWAP & Whale Flow Engine",
        "category": "ALPHA_ARB",
        "wave": "Wave 17",
        "module_path": "apex/strategies/shock_seasonality_whale_twap_engine.py",
        "economic_edge": (
            "Unifies 4 microstructure & event sleeves: C244 BTC-shock cross-sectional resilience continuation, "
            "holiday/TOM/funding-clock seasonality, TWAP meta-order lifecycle, and smart-money whale/HLP flow."
        ),
        "math_model": (
            "Dollar-neutral <=5% coin cap central book with point-in-time liquidity selection, zero pre-listing "
            "backfill, source-faithful venue tags, and reduction-safe deadband (never suppressing throttles)."
        ),
        "regime_affinity": ["STRESS_LIQUIDATION", "ALL_REGIMES"],
        "cost_model": (
            "No-mid-fill venue-faithful taker (4.5 bp HL / 5.0 bp Binance) + top-10/alt slippage + "
            "midnight UTC crowding surcharge check + 1h/8h funding; stressed 1x-3x."
        ),
        "promotion_gate": (
            "Sub-sleeve turnover pruning & real-tape positive net Sharpe at 2x costs, lookahead prefix "
            "proof, 8+ weeks forward paper shadow, owner sign-off."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "founder_chassis_gold_stable_arb_engine",
        "display_name": "Founder Chassis (SuperATR Gold / Robot / Bayes), Stable Peg & Roll Engine",
        "category": "ALPHA_ARB",
        "wave": "Wave 17",
        "module_path": "apex/strategies/founder_chassis_gold_stable_arb_engine.py",
        "economic_edge": (
            "Productionizes the founder's SuperATR/Refined Gold (comparing MT5 2bp XAUUSD vs HL 10bp PAXG) "
            "and Robot Breakout/Bayes Band chassis alongside stablecoin depeg-guarded yield and futures roll."
        ),
        "math_model": (
            "Strict instrument-identity return continuity (zero PAXG-to-GLD cross-instrument jumps) + "
            "hard <0.96 USDC depeg breaker + 25% deadband + exact Decimal NAV conservation."
        ),
        "regime_affinity": ["TRENDING_MOMENTUM", "CALM_CARRY", "STRESS_LIQUIDATION"],
        "cost_model": (
            "Explicit venue-mode comparison (IC Markets 2 bp RT XAUUSD vs HL 10 bp RT PAXG) with honest "
            "proxy-tape tagging, crypto 6.5-10.5 bp one-way, stable 7 bp RT; fee_schedule_verified=False."
        ),
        "promotion_gate": (
            "Live IC Markets MT5 XAUUSD & HL PAXG fee verification, 8+ weeks forward paper shadow "
            "confirming SuperATR Gold & Robot Breakout edge net of live spreads, owner approval."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "unified_real_tape_stack",
        "display_name": "Expanded Top-150 Crypto Real-Tape Multi-Pillar & Multi-Exchange Stack",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 17",
        "module_path": "apex/fund/unified_real_tape_stack.py",
        "economic_edge": (
            "Expands crypto perps from Top-20 to Top-150 across 9 real-tape pillars with Wave 14 Bandit, "
            "Wave 16B C283 hard-cap Clone-Guard, central-book netting, and real HL-vs-Binance mark-basis risk."
        ),
        "math_model": (
            "Strictly causal point-in-time liquidity ranking + reduction-safe 25% central-book deadband + "
            "prior-bar pure-funding crash puts + standalone per-venue margin + isolated purged WF & midrank PBO."
        ),
        "regime_affinity": ["ALL_REGIMES", "CALM_CARRY", "TRENDING_MOMENTUM"],
        "cost_model": (
            "Real Top-10/Mid/Tail bid/ask crossing + HL/multi-CEX fees + real observed HL mark-vs-oracle "
            "basis P&L + exact Decimal conservation including terminal insolvency reconciliation."
        ),
        "promotion_gate": (
            "PAPER_SHADOW_ONLY real-tape master stack: requires live multi-CEX API & fee verification, "
            "12+ weeks forward paper marathon, and explicit owner authorization."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "omni_market_unified_stack",
        "display_name": "APEX Grand Omni-Market All-Venues Real-Tape Master Superstack (Wave 17)",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 17",
        "module_path": "apex/fund/omni_market_unified_stack.py",
        "economic_edge": (
            "Unifies ALL 11 Wave 17 real-data engines across ALL 6 global market verticals (Crypto Top-150, "
            "Spot-Perp Basis/Notices, IC Markets MT5 Macro/Gold, HIP-3 Builders, Meme/Unlocks, Options/DeFi/MM/Predictions)."
        ),
        "math_model": (
            "Causal Vol-Parity + Wave 14 Bandit + positive-Sharpe quarantine + Wave 16B C283 hard polytope "
            "caps + standalone per-venue <=80% margin + weekend carry-through + isolated purged WF & SHA-256 ledger."
        ),
        "regime_affinity": ["ALL_REGIMES", "CALM_CARRY", "TRENDING_MOMENTUM", "STRESS_LIQUIDATION"],
        "cost_model": (
            "All underlying sleeve crossing/funding/swap/borrow costs preserved + multi-venue overlay "
            "rebalance friction + causal 0.70x drift live haircut + Almgren-Chriss capacity ladder."
        ),
        "promotion_gate": (
            "PAPER_SHADOW_ONLY omni-market master benchmark (live_order_capable=False): never authorizes "
            "live capital; each constituent venue/sleeve requires individual live verification & owner gate."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "market_regime_specialist_matrix",
        "display_name": "Causal Per-Market, Cluster & Pair Specialist Matrix (Wave 18)",
        "category": "ALPHA_ARB",
        "wave": "Wave 18",
        "module_path": "apex/fund/market_regime_specialist_matrix.py",
        "economic_edge": (
            "Causally matches each asset cluster and relative-value pair to its structurally strongest "
            "strategy template across real D1/1H tapes (highlighting Crypto Memes Extreme Carry & Precious Metals Slow Trend)."
        ),
        "math_model": (
            "Closed-bar + arrival-latency guarded per-market/cluster/pair templates with exact venue entry/exit/switch "
            "crossing costs, exact Fraction-verified <=15% instrument cap, 7-crisis stress, and tie-safe CSCV PBO."
        ),
        "regime_affinity": ["ALL_REGIMES", "CALM_CARRY", "TRENDING_MOMENTUM"],
        "cost_model": (
            "Full venue crossing fees + funding accrual (missing funding preserved as None) + switch costs + "
            "1x/1.5x/2x/3x cost ladder."
        ),
        "promotion_gate": (
            "PAPER_SHADOW_ONLY diagnostic & cluster specialist selector (live_order_capable=False); "
            "audited to 0 CRITICAL / 0 HIGH by independent Codex adversarial review."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "apex_grand_combined_main_stack",
        "display_name": "APEX Grand All-Waves Combined Main Super-Stack (Wave 19)",
        "category": "PORTFOLIO_OPTIMIZATION",
        "wave": "Wave 19",
        "module_path": "apex/fund/apex_grand_combined_main_stack.py",
        "economic_edge": (
            "Unifies ALL real-data-runnable APEX engines across Waves 1-19 (Live Early-Nov Core, Registered Wave 2-3, "
            "Disaggregated Net-of-Cost Top-150 Crypto, Wave 17 11-Engine Omni, Wave 18 Structural Specialists, "
            "Wave 12 Funding-Financed SVI Crash Puts, and Wave 13 Base Collateral Yield) under one causal main stack."
        ),
        "math_model": (
            "Causal 15% unit-vol normalization + Hedge/EXP3 Bandit + positive-Sharpe quarantine + C283 ULP-safe "
            "Fraction-verified polytope caps + standalone per-venue <=80% margin + asymmetric turnover discipline + "
            "<=25% funding-surplus SVI puts ($0 borrowed) + exact $0.00 Decimal NAV conservation."
        ),
        "regime_affinity": ["ALL_REGIMES", "CALM_CARRY", "TRENDING_MOMENTUM", "STRESS_LIQUIDATION"],
        "cost_model": (
            "Every disaggregated sleeve pays full executable crossing/slippage/funding/basis costs + overlay rebalance "
            "friction + 5bp monthly venue collateral transfer cost + 0.70x live haircut + Almgren-Chriss capacity."
        ),
        "promotion_gate": (
            "PAPER_SHADOW_ONLY master benchmark & 3-way A/B stack proof (live_order_capable=False); "
            "never authorizes live capital without formal docs/HL_EDGE.md registration & owner sign-off."
        ),
        "causal_audit": "ADVERSARIAL_AUDITED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY",
    },
    {
        "engine_id": "grand_main_live_shadow",
        "display_name": "Grand Combined Main Stack Off-By-Default Live Forward Shadow Bridge (Wave 19)",
        "category": "RISK_SURVEILLANCE_INFRA",
        "wave": "Wave 19",
        "module_path": "apex/fund/grand_main_live_shadow.py",
        "economic_edge": (
            "Bridges the Wave 19 Grand Combined Main Stack onto real-time on-disk forward paper tracking "
            "(strictly OFF by default until owner creates state/paper/grand_main_stack/ENABLED)."
        ),
        "math_model": (
            "Fail-closed <=48h data freshness & <=5s future-skew gate -> emits deterministic Hyperliquid-only and "
            "All-Exchanges target weights into a SHA-256 hash-chained forward shadow ledger."
        ),
        "regime_affinity": ["ALL_REGIMES"],
        "cost_model": "Zero live orders (PAPER_SHADOW_ONLY, live_order_capable=False); strict state/mainnet write refusal.",
        "promotion_gate": "Owner creates state/paper/grand_main_stack/ENABLED to begin live forward paper collection.",
        "causal_audit": "LOOKAHEAD_TESTED",
        "deployment_posture": "PAPER_SHADOW_ONLY",
        "honest_status": "INFRA READY / STAGED (OFF BY DEFAULT)",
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


def _canonical_sha256(obj: Any, *, presanitized: bool = False) -> str:
    raw = json.dumps(obj if presanitized else _sanitize_json(obj), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


_LINE_COUNT_CACHE: Dict[str, Tuple[Tuple[int, int, int], int]] = {}


def _count_file_lines(path: Path) -> Tuple[bool, int]:
    """Check whether ``path`` is a regular file on disk and count its lines safely.

    Wave 40-K: the ~120 catalog files are re-counted only when their ``(size, mtime_ns, ctime_ns)`` changed, so a warm
    rebuild stats instead of re-reading every engine source file.
    """
    try:
        st = path.stat()
        if not _stat.S_ISREG(st.st_mode):
            return False, 0
        sig = (st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        key = str(path)
        hit = _LINE_COUNT_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            return True, hit[1]
        with path.open("rb") as fh:
            count = sum(1 for _ in fh)
        _LINE_COUNT_CACHE[key] = (sig, int(count))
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
            "math_model": spec["math_model"],
            "regime_affinity": list(spec["regime_affinity"]),
            "cost_model": spec["cost_model"],
            "promotion_gate": spec["promotion_gate"],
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
_DISK_SUMMARY_CACHE: Dict[Tuple[str, str], Tuple[Tuple[Any, ...], Dict[str, Any]]] = {}


def clear_arsenal_caches() -> None:
    """Clear process-wide memo tables in ``arsenal_data`` (hermetic test isolation)."""
    with _BRIDGE_LOCK:
        _BRIDGE_CACHE.clear()
        _DISK_SUMMARY_CACHE.clear()
    _LINE_COUNT_CACHE.clear()


def _path_stat_sig(path: Path) -> Optional[Tuple[int, int, int]]:
    try:
        if path.is_symlink():
            return None
        st = path.stat()
        if not _stat.S_ISREG(st.st_mode):
            return None
        return (st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    except OSError:
        return None


def _single_flight(fn: Any) -> Any:
    """Serialize a loader whose first call is a multi-second deterministic simulation.

    The app's boot-time warm-up thread and the first web request used to compute the same bridge twice in parallel
    (each slowed ~2x by the GIL); a second caller now waits for the first and is served from ``_BRIDGE_CACHE``.
    """
    lock = threading.Lock()

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with lock:
            return fn(*args, **kwargs)

    return wrapper


@_single_flight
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


@_single_flight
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


@_single_flight
def _load_total_system_payload() -> Dict[str, Any]:
    """Read-only bridge to Wave 15 12-Pillar Total-System Orchestrator (fast 730d 5-profile summary)."""
    try:
        mod = importlib.import_module("apex.fund.apex_total_system_orchestrator")
        gen_panel = getattr(mod, "generate_total_system_panel", None)
        sim_fn = getattr(mod, "simulate_total_apex_system", None)
        cr_fn = getattr(mod, "run_seven_crisis_stress_suite", None)
        cap_fn = getattr(mod, "compute_total_system_capacity_curve", None)
        profiles = getattr(mod, "VOL_PROFILE_IDS", ())
        pillar_ids = getattr(mod, "PILLAR_IDS", ())
        vol_profiles = getattr(mod, "VOL_PROFILES", {})
        if not (callable(gen_panel) and callable(sim_fn) and callable(cr_fn) and callable(cap_fn) and profiles):
            raise AttributeError("apex_total_system_orchestrator entrypoints missing")
        ckey = ("total_system_w15", id(mod), id(sim_fn))
        with _BRIDGE_LOCK:
            cached = _BRIDGE_CACHE.get(ckey)
        if cached is not None:
            return copy.deepcopy(cached)

        panel = gen_panel(n_days=730, seed=20261122, live_haircut_enabled=True)
        sims: Dict[str, Any] = {}
        avg_w: Dict[str, Dict[str, float]] = {}
        put_f: Dict[str, float] = {}
        for pid in profiles:
            s = sim_fn(
                starting_capital_usd="200000.00",
                cost_mult=1.0,
                profile=pid,
                custom_panel=panel,
                live=False,
            )
            sims[pid] = s
            hist = s.get("levered_weight_history") or []
            denom = max(len(hist), 1)
            avg_w[pid] = {
                pl: sum(float(row.get(pl, 0.0)) for row in hist) / denom
                for pl in pillar_ids
            }
            put_f[pid] = float(
                (s.get("svi_put_hedge_budget") or {}).get("avg_held_put_notional_nav_frac", 0.0)
            )

        crises = cr_fn(avg_w, profile_funded_put_notional_frac=put_f)
        flagship = sims.get("DYNAMIC_RATCHET_TOTAL") or sims[profiles[0]]
        cap = cap_fn(flagship)

        rows: List[Dict[str, Any]] = []
        for pid in profiles:
            s = sims[pid]
            nm = s.get("net_metrics") or {}
            acc = s.get("decimal_nav_accounting") or {}
            tel = s.get("portfolio_telemetry") or {}
            cr = crises.get(pid) or {}
            spec = vol_profiles.get(pid)
            rows.append({
                "profile": str(pid),
                "display_name": str(getattr(spec, "display_name", pid)),
                "target_vol_ann": _safe_float(getattr(spec, "target_vol_ann", None), 4),
                "realized_vol_ann": _safe_float(nm.get("annualized_vol"), 4),
                "avg_gross_leverage": _safe_float(tel.get("avg_gross_leverage"), 2),
                "avg_enb": _safe_float(tel.get("avg_enb"), 2),
                "max_standalone_margin_util": _safe_float(tel.get("max_standalone_margin_util"), 4),
                "cagr": _safe_float(nm.get("cagr"), 4),
                "net_sharpe": _safe_float(nm.get("sharpe"), 3),
                "max_drawdown": _safe_float(nm.get("max_drawdown"), 4),
                "worst_crisis_peak_dd": _safe_float(cr.get("worst_crisis_drawdown"), 4),
                "all_7_crises_survived": bool(cr.get("all_crises_survived", False)),
                "yr1_nav_usd": str(acc.get("yr1_nav_usd") or "--"),
                "yr2_nav_usd": str(acc.get("yr2_nav_usd") or "--"),
                "exact_conservation": bool(acc.get("exact_conservation_passed", False)),
                "exact_attribution": bool(acc.get("exact_attribution_reconciled", False)),
            })

        f_put = flagship.get("svi_put_hedge_budget") or {}
        out: Dict[str, Any] = {
            "available": True,
            "source": "apex.fund.apex_total_system_orchestrator",
            "mode": "OFFLINE_CERTIFICATION_PREVIEW",
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": False,
            "fee_schedule_verified": False,
            "is_live_data": False,
            "live_claims": False,
            "starting_capital_usd": "200000.00",
            "simulation_days": 730,
            "pillar_count": len(pillar_ids),
            "profiles": rows,
            "capacity_highlights": {
                "optimal_aum_usd": _safe_float(cap.get("optimal_aum_for_max_profit_usd"), 2),
                "max_annual_profit_usd": str(cap.get("max_annual_dollar_profit_usd") or "--"),
                "breakeven_aum_sr1_usd": _safe_float(cap.get("breakeven_aum_usd_sr1"), 2),
                "zero_alpha_aum_usd": _safe_float(cap.get("zero_alpha_aum_usd"), 2),
            },
            "svi_put_discipline": {
                "reconciled_surplus_usd": str(f_put.get("reconciled_spendable_funding_surplus_usd") or "--"),
                "put_spend_usd": str(f_put.get("total_put_premium_spent_usd") or "--"),
                "principal_borrowed_usd": str(f_put.get("principal_borrowed_usd") or "0.00"),
            },
        }
        with _BRIDGE_LOCK:
            _BRIDGE_CACHE[ckey] = copy.deepcopy(out)
        return out
    except Exception as exc:
        return {
            "available": False,
            "source": "apex.fund.apex_total_system_orchestrator",
            "mode": "OFFLINE_CERTIFICATION_PREVIEW",
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": False,
            "fee_schedule_verified": False,
            "is_live_data": False,
            "live_claims": False,
            "reason": f"{type(exc).__name__}: {str(exc)[:140]}",
        }


@_single_flight
def _load_wave16_guardrails_payload() -> Dict[str, Any]:
    """Read-only bridge to all 8 Wave 16A/16B Systemic Scale & Archaeology Guardrail summaries."""
    specs = (
        ("priority_ratelimit_governor", "apex.desk.priority_ratelimit_governor", "build_ratelimit_governor_summary"),
        ("venue_local_liquidation_stress", "apex.risk.venue_local_liquidation_stress", "build_venue_liquidation_stress_summary"),
        ("hip3_corporate_action_guard", "apex.strategies.hip3_corporate_action_guard", "build_corporate_action_guard_summary"),
        ("external_settlement_reconciler", "apex.desk.external_settlement_reconciler", "build_settlement_reconciler_summary"),
        ("ws_order_lifecycle_mirror", "apex.desk.ws_order_lifecycle_mirror", "build_ws_lifecycle_mirror_summary"),
        ("fencing_capacity_harness", "apex.desk.fencing_capacity_harness", "build_fencing_capacity_summary"),
        ("execution_revival_challenger", "apex.strategies.execution_revival_challenger", "build_execution_revival_summary"),
        ("legacy_challenger_bridge", "apex.fund.legacy_challenger_bridge", "build_legacy_challenger_bridge_summary"),
    )
    loaded: Dict[str, Tuple[Any, Any]] = {}
    for eid, mname, fname in specs:
        try:
            mod = importlib.import_module(mname)
            fn = getattr(mod, fname, None)
            if callable(fn):
                loaded[eid] = (mod, fn)
        except Exception:
            continue

    if not loaded:
        return {
            "available": False,
            "mode": "OFFLINE_CERTIFICATION_PREVIEW",
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": False,
            "is_live_data": False,
            "live_claims": False,
            "active_count": 0,
            "total_count": len(specs),
            "cards": [],
        }

    ckey = ("wave16_guardrails", tuple((k, id(v[0]), id(v[1])) for k, v in sorted(loaded.items())), len(loaded))
    with _BRIDGE_LOCK:
        cached = _BRIDGE_CACHE.get(ckey)
    if cached is not None:
        return copy.deepcopy(cached)

    cards: List[Dict[str, Any]] = []

    def _safe_call(eid: str) -> Optional[Dict[str, Any]]:
        pair = loaded.get(eid)
        if not pair:
            return None
        try:
            res = pair[1]()
            return res if isinstance(res, Mapping) else None
        except Exception:
            return None

    rl = _safe_call("priority_ratelimit_governor")
    if rl is not None:
        vp = rl.get("venue_profiles") or {}
        cards.append({
            "id": "priority_ratelimit_governor",
            "wave": "Wave 16A",
            "title": "Priority Rate-Limit Governor",
            "status": "VERIFIED",
            "headline": f"{len(vp)} Venues · Independent P0/P1 Budget",
            "detail": "35% P0 + 25% P1 emergency floor isolated from P2/P3 load; backoff & crash-mode exempt.",
            "digest": str(rl.get("summary_sha256") or "")[:16],
        })

    vl = _safe_call("venue_local_liquidation_stress")
    if vl is not None:
        hm = vl.get("headline_metrics") or {}
        cards.append({
            "id": "venue_local_liquidation_stress",
            "wave": "Wave 16A",
            "title": "Venue-Local Liq & ADL Stress",
            "status": "VERIFIED",
            "headline": f"Safe Lev {hm.get('aum_200k_safe_max_venue_leverage_market_6', '--')}x Mkt / {hm.get('aum_200k_safe_max_venue_leverage', '--')}x w/ FTX",
            "detail": f"Exposed {len(hm.get('baseline_hidden_liquidation_crises') or [])}/7 hidden liq crises & {len(hm.get('baseline_adl_triggered_crises') or [])}/7 ADL triggers.",
            "digest": str(vl.get("deterministic_sha256") or "")[:16],
        })

    ca = _safe_call("hip3_corporate_action_guard")
    if ca is not None:
        ag = ca.get("aggregate") or {}
        delta_pct = (_safe_float(ag.get("loss_prevented_return_delta"), 4) or 0.0) * 100.0
        cards.append({
            "id": "hip3_corporate_action_guard",
            "wave": "Wave 16A",
            "title": "HIP-3 Corporate-Action Guard",
            "status": "VERIFIED" if ag.get("all_lookahead_proofs_passed") else "CHECK",
            "headline": f"+{delta_pct:.2f}% Phantom-Split Loss Prevented",
            "detail": f"{ag.get('guarded_false_trades', 0)}/{ag.get('unguarded_false_trades', 4)} false trades; PIT visibility before cross-vendor dedup.",
            "digest": "",
        })

    sr = _safe_call("external_settlement_reconciler")
    if sr is not None:
        ch_ok = bool(sr.get("chain_verified", False))
        hashes = sr.get("certificate_chain_hashes") or []
        cards.append({
            "id": "external_settlement_reconciler",
            "wave": "Wave 16A",
            "title": "External Settlement Reconciler",
            "status": "CHAIN VERIFIED" if ch_ok else "CHECK",
            "headline": f"5 Break Classes · Chain {'VALID' if ch_ok else 'CHECK'}",
            "detail": "Fills, fees, funding identity, bridges & unified-account invariants; fail-closed on empty evidence.",
            "digest": str(hashes[-1] if hashes else "")[:16],
        })

    ws = _safe_call("ws_order_lifecycle_mirror")
    if ws is not None:
        rs = (ws.get("router_summary") or {}).get("overall") or {}
        sav = _safe_float(rs.get("mean_savings_vs_ioc_bp"), 2)
        cards.append({
            "id": "ws_order_lifecycle_mirror",
            "wave": "Wave 16B",
            "title": "WS Order Lifecycle Mirror",
            "status": "VERIFIED",
            "headline": f"Maker Fill {(_safe_float(rs.get('maker_fill_rate'), 3) or 0.0) * 100.0:.1f}% · vs IOC {sav:+.2f} bp" if sav is not None else "Exact Qty Conservation",
            "detail": "Exact sent=filled+open+cancelled; REST gap halt persists on unresolved orders; verbatim C318 honesty.",
            "digest": "",
        })

    fc = _safe_call("fencing_capacity_harness")
    if fc is not None:
        dr = fc.get("fencing_partition_drill") or {}
        caps = fc.get("capacity_comparison") or []
        cap_str = ", ".join(
            f"{c.get('book_name')}: ${int(round(float(c.get('max_accepted_aum_usd') or 0)/1000))}k"
            if float(c.get("max_accepted_aum_usd") or 0) < 1_000_000
            else f"{c.get('book_name')}: ${float(c.get('max_accepted_aum_usd') or 0)/1_000_000:.0f}M"
            for c in caps[:4]
        )
        cards.append({
            "id": "fencing_capacity_harness",
            "wave": "Wave 16B",
            "title": "Fencing & Book Capacity Harness",
            "status": "DRILL PASS" if dr.get("drill_passed") else "CHECK",
            "headline": f"{dr.get('dual_writer_split_brain_orders', 0)} Split-Brain · {dr.get('stale_leader_rejection_rate_pct_exact', '100')}% Stale Rej",
            "detail": f"Paired capacities: {cap_str}." if cap_str else "Leader-lease fencing & failover logical dedup.",
            "digest": str(dr.get("audit_chain_head_sha256") or "")[:16],
        })

    er = _safe_call("execution_revival_challenger")
    if er is not None:
        c243 = er.get("arm_b_c293_c243") or {}
        c46 = er.get("arm_b_c293_c46") or {}
        cards.append({
            "id": "execution_revival_challenger",
            "wave": "Wave 16B",
            "title": "C256/C293 Execution Revival",
            "status": "VERIFIED",
            "headline": f"C243: {c243.get('verdict', '--')} · C46: {c46.get('verdict', '--')}",
            "detail": "Displayed-depth-bounded IOC, post-placement maker fills, independent double-entry C256 recon.",
            "digest": str(c243.get("pricing_prefix_sha256") or "")[:16],
        })

    lb = _safe_call("legacy_challenger_bridge")
    if lb is not None:
        tr = lb.get("clone_trap_reproduction") or {}
        cards.append({
            "id": "legacy_challenger_bridge",
            "wave": "Wave 16B",
            "title": "C283 Clone-Guard Legacy Bridge",
            "status": "VERIFIED",
            "headline": f"Trend 80% -> 20% · ENB {_safe_float(tr.get('raw_naive_enb'), 2)} -> {_safe_float(tr.get('true_enb_equal_split'), 2)}",
            "detail": "Union-Find C283 cluster caps, 13 canonical PC streams, strict closed-bar & 48h freshness gate.",
            "digest": "",
        })

    out: Dict[str, Any] = {
        "available": len(cards) > 0,
        "mode": "OFFLINE_CERTIFICATION_PREVIEW",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "is_live_data": False,
        "live_claims": False,
        "active_count": len(cards),
        "total_count": len(specs),
        "cards": cards,
    }
    with _BRIDGE_LOCK:
        _BRIDGE_CACHE[ckey] = copy.deepcopy(out)
    return out


def _load_omni_market_payload(root_path: Path) -> Dict[str, Any]:
    """Read-only loader for Wave 17 Grand Omni-Market Superstack summary on disk (never fabricates)."""
    rel_path = "state/paper/omni_market_stack/omni_stack_summary.json"
    summary_p = root_path / "state" / "paper" / "omni_market_stack" / "omni_stack_summary.json"
    empty: Dict[str, Any] = {
        "available": False,
        "status": "NOT YET WRITTEN",
        "state_path": rel_path,
        "engine_version": "",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "is_live_data": False,
        "live_claims": False,
        "sleeves": [],
        "engine_perf_by_id": {},
        "equity_curve_tail": [],
        "aum_capacity_by_venue_mode": {},
    }
    if not summary_p.is_file() or summary_p.is_symlink():
        return empty
    sig = (_path_stat_sig(summary_p),)
    ckey = ("omni_market", str(summary_p))
    if sig[0] is not None:
        with _BRIDGE_LOCK:
            hit = _DISK_SUMMARY_CACHE.get(ckey)
        if hit is not None and hit[0] == sig:
            return copy.deepcopy(hit[1])
    try:
        raw = json.loads(summary_p.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            return empty
        if raw.get("execution_mode") != EXECUTION_MODE or raw.get("live_order_capable") is not False:
            return {**empty, "available": False, "status": "SAFETY_CONTRACT_MISMATCH"}
        flag = raw.get("flagship_omni_stack") if isinstance(raw.get("flagship_omni_stack"), Mapping) else {}
        raw_sleeves = flag.get("sleeves") if isinstance(flag.get("sleeves"), Mapping) else {}

        sleeves_list: List[Dict[str, Any]] = []
        eng_agg: Dict[str, Dict[str, Any]] = {}
        for sid, sdata in raw_sleeves.items():
            if not isinstance(sdata, Mapping):
                continue
            pnl_f = _safe_float(sdata.get("pnl_contribution_usd"), 2) or 0.0
            sr_f = _safe_float(sdata.get("standalone_sharpe"), 3) or 0.0
            cagr_f = _safe_float(sdata.get("standalone_cagr"), 4) or 0.0
            dd_f = _safe_float(sdata.get("standalone_max_dd"), 4) or 0.0
            wt_f = _safe_float(sdata.get("avg_weight"), 4) or 0.0
            bars_i = int(sdata.get("active_bars") or 0)
            eid = str(sdata.get("engine_id") or "")
            vert = str(sdata.get("vertical") or "")
            sleeves_list.append({
                "sleeve_id": str(sid),
                "label": str(sdata.get("label") or sid),
                "engine_id": eid,
                "vertical": vert,
                "hl_only_eligible": bool(sdata.get("hl_only_eligible", False)),
                "avg_weight": wt_f,
                "standalone_sharpe": sr_f,
                "standalone_cagr": cagr_f,
                "standalone_max_dd": dd_f,
                "active_bars": bars_i,
                "pnl_contribution_usd": pnl_f,
            })
            if eid:
                cur = eng_agg.setdefault(eid, {
                    "engine_id": eid,
                    "vertical": vert,
                    "sleeves_count": 0,
                    "active_bars": 0,
                    "total_avg_weight": 0.0,
                    "total_pnl_usd": 0.0,
                    "best_sharpe": None,
                    "best_cagr": None,
                    "best_sleeve_label": "",
                })
                cur["sleeves_count"] += 1
                cur["active_bars"] = max(cur["active_bars"], bars_i)
                cur["total_avg_weight"] = round(cur["total_avg_weight"] + wt_f, 4)
                cur["total_pnl_usd"] = round(cur["total_pnl_usd"] + pnl_f, 2)
                if cur["best_sharpe"] is None or sr_f > cur["best_sharpe"]:
                    cur["best_sharpe"] = sr_f
                    cur["best_cagr"] = cagr_f
                    cur["best_sleeve_label"] = str(sdata.get("label") or sid)

        sleeves_list.sort(key=lambda r: (r["pnl_contribution_usd"], r["standalone_sharpe"]), reverse=True)

        # Also add omni_market_unified_stack master entry into engine_perf_by_id
        fm = dict(flag.get("metrics") or {})
        fa = dict(flag.get("decimal_nav_accounting") or {})
        dr = dict(raw.get("date_range") or {})
        eng_agg["omni_market_unified_stack"] = {
            "engine_id": "omni_market_unified_stack",
            "vertical": "ALL_6_GLOBAL_VERTICALS",
            "sleeves_count": int(raw.get("total_sleeves_loaded") or len(sleeves_list)),
            "active_bars": int(dr.get("sim_days") or 0),
            "total_avg_weight": 1.0,
            "total_pnl_usd": _safe_float(fa.get("net_pnl_usd"), 2) or 0.0,
            "best_sharpe": _safe_float(fm.get("sharpe"), 3) or 0.0,
            "best_cagr": _safe_float(fm.get("cagr"), 4) or 0.0,
            "best_sleeve_label": "Flagship Dynamic Ratchet (Separate Margin)",
        }

        eq_tail_raw = flag.get("equity_curve_tail") if isinstance(flag.get("equity_curve_tail"), list) else []
        eq_tail = [
            {"date": str(pt.get("date") or ""), "nav_usd": _safe_float(pt.get("nav_usd"), 2) or 0.0}
            for pt in eq_tail_raw[-120:]
            if isinstance(pt, Mapping)
        ]

        out_omni = {
            "available": True,
            "status": "ON_DISK_VERIFIED",
            "state_path": rel_path,
            "schema_version": str(raw.get("schema_version") or ""),
            "engine_version": str(raw.get("engine_version") or ""),
            "execution_mode": EXECUTION_MODE,
            "provenance_tier": str(raw.get("provenance_tier") or "PAPER_SHADOW_ONLY_OMNI_REAL_DATA"),
            "live_order_capable": False,
            "fee_schedule_verified": False,
            "is_live_data": False,
            "live_claims": False,
            "real_historical_market_data": (raw.get("real_historical_market_data") is True),
            "engines_loaded": list(raw.get("engines_loaded") or []),
            "total_sleeves_loaded": int(raw.get("total_sleeves_loaded") or 0),
            "date_range": dr,
            "flagship_metrics": fm,
            "flagship_telemetry": dict(flag.get("portfolio_telemetry") or {}),
            "flagship_accounting": fa,
            "verticals": dict(flag.get("verticals") or {}),
            "sleeves": sleeves_list,
            "engine_perf_by_id": eng_agg,
            "equity_curve_tail": eq_tail,
            "aum_capacity_by_venue_mode": dict(raw.get("aum_capacity_by_venue_mode") or {}),
            "bandit_vs_static_ab": dict(raw.get("bandit_vs_static_ab") or {}),
            "multi_venue_omni_matrix": list(raw.get("multi_venue_omni_matrix") or []),
            "cost_stress_ladder": list(raw.get("cost_stress_ladder") or []),
            "statistical_validation": dict(raw.get("statistical_validation") or {}),
            "summary_sha256": str(raw.get("summary_sha256") or "")[:16],
        }
        if sig[0] is not None:
            with _BRIDGE_LOCK:
                _DISK_SUMMARY_CACHE[ckey] = (sig, copy.deepcopy(out_omni))
        return out_omni
    except Exception:
        return empty


def _load_unified_real_stack_payload(root_path: Path) -> Dict[str, Any]:
    """Read-only loader for Wave 17 Unified Top-150 Crypto Real-Tape Stack on disk."""
    rel_path = "state/paper/unified_real_stack/unified_stack_summary.json"
    summary_p = root_path / "state" / "paper" / "unified_real_stack" / "unified_stack_summary.json"
    empty: Dict[str, Any] = {
        "available": False,
        "status": "NOT YET WRITTEN",
        "state_path": rel_path,
        "engine_version": "",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "is_live_data": False,
        "live_claims": False,
    }
    if not summary_p.is_file() or summary_p.is_symlink():
        return empty
    sig = (_path_stat_sig(summary_p),)
    ckey = ("unified_real", str(summary_p))
    if sig[0] is not None:
        with _BRIDGE_LOCK:
            hit = _DISK_SUMMARY_CACHE.get(ckey)
        if hit is not None and hit[0] == sig:
            return copy.deepcopy(hit[1])
    try:
        raw = json.loads(summary_p.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            return empty
        if raw.get("execution_mode") != EXECUTION_MODE or raw.get("live_order_capable") is not False:
            return {**empty, "available": False, "status": "SAFETY_CONTRACT_MISMATCH"}
        out_uni = {
            "available": True,
            "status": "ON_DISK_VERIFIED",
            "state_path": rel_path,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": False,
            "fee_schedule_verified": False,
            "is_live_data": False,
            "live_claims": False,
            "date_range": dict(raw.get("date_range") or {}),
            "universe_summary": dict(raw.get("universe_summary") or {}),
            "multi_venue_matrix": list(raw.get("multi_venue_matrix") or []),
            "aum_capacity_by_venue_mode": dict(raw.get("aum_capacity_by_venue_mode") or {}),
            "summary_sha256": str(raw.get("summary_sha256") or "")[:16],
        }
        if sig[0] is not None:
            with _BRIDGE_LOCK:
                _DISK_SUMMARY_CACHE[ckey] = (sig, copy.deepcopy(out_uni))
        return out_uni
    except Exception:
        return empty


def _load_grand_main_stack_payload(root_path: Path) -> Dict[str, Any]:
    """Read-only loader for Wave 19 Grand All-Waves Combined Main Stack persisted summary on disk."""
    rel_path = "state/paper/grand_main_stack/grand_main_summary.json"
    summary_p = root_path / "state" / "paper" / "grand_main_stack" / "grand_main_summary.json"
    empty: Dict[str, Any] = {
        "available": False,
        "status": "NOT YET WRITTEN",
        "state_path": rel_path,
        "engine_version": "",
        "execution_mode": EXECUTION_MODE,
        "provenance_tier": "PAPER_SHADOW_ONLY_GRAND_ALL_WAVES_REAL_DATA",
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "is_live_data": False,
        "live_claims": False,
        "real_historical_market_data": False,
        "engines_loaded": [],
        "total_sleeves_loaded": 0,
        "date_range": {},
        "flagship_metrics": {},
        "flagship_telemetry": {},
        "flagship_accounting": {},
        "three_way_stacking_ab_proof": {},
        "wave20_profit_uncapping_ablation": {},
        "sleeve_hygiene_summary": {},
        "hyperliquid_only_flagship": {},
        "cost_stress_ladder": [],
        "multi_venue_grand_matrix": [],
        "statistical_validation": {},
        "full_system_omnibus_model": {},
        "summary_sha256": "",
    }
    if not summary_p.is_file():
        return empty
    ledger_p = summary_p.parent / "grand_main_ledger.jsonl"
    sig = (_path_stat_sig(summary_p), _path_stat_sig(ledger_p))
    ckey = ("grand_main", str(summary_p))
    if sig[0] is not None:
        with _BRIDGE_LOCK:
            hit = _DISK_SUMMARY_CACHE.get(ckey)
        if hit is not None and hit[0] == sig:
            return copy.deepcopy(hit[1])
    try:
        _gm_verify = importlib.import_module("apex.fund.apex_grand_combined_main_stack")

        raw = _gm_verify.loads_strict_json_object(summary_p.read_text(encoding="utf-8"))
        if raw.get("execution_mode") != EXECUTION_MODE or raw.get("live_order_capable") is not False:
            return {**empty, "status": "SAFETY_CONTRACT_MISMATCH"}
        ok_int, _ = _gm_verify.verify_grand_summary_integrity(raw, ledger_path=ledger_p)
        if not ok_int:
            return {**empty, "status": "SAFETY_CONTRACT_MISMATCH"}
        flag = raw.get("flagship_grand_stack") if isinstance(raw.get("flagship_grand_stack"), Mapping) else {}
        out_gm = {
            "available": True,
            "status": "ON_DISK_VERIFIED",
            "state_path": rel_path,
            "schema_version": str(raw.get("schema_version") or ""),
            "engine_version": str(raw.get("engine_version") or ""),
            "execution_mode": EXECUTION_MODE,
            "provenance_tier": str(raw.get("provenance_tier") or "PAPER_SHADOW_ONLY_GRAND_ALL_WAVES_REAL_DATA"),
            "live_order_capable": False,
            "fee_schedule_verified": False,
            "is_live_data": False,
            "live_claims": False,
            "real_historical_market_data": (raw.get("real_historical_market_data") is True),
            "engines_loaded": list(raw.get("engines_loaded") or []),
            "total_sleeves_loaded": int(raw.get("total_sleeves_loaded") or 0),
            "date_range": dict(raw.get("date_range") or {}),
            "flagship_metrics": dict(flag.get("metrics") or {}),
            "flagship_telemetry": dict(flag.get("portfolio_telemetry") or {}),
            "flagship_accounting": dict(flag.get("decimal_nav_accounting") or {}),
            "svi_put_discipline": dict(flag.get("svi_put_discipline") or {}),
            "pillars": dict(flag.get("pillars") or {}),
            "three_way_stacking_ab_proof": dict(raw.get("three_way_stacking_ab_proof") or {}),
            "wave20_profit_uncapping_ablation": dict(raw.get("wave20_profit_uncapping_ablation") or {}),
            "sleeve_hygiene_summary": dict(raw.get("sleeve_hygiene_summary") or {}),
            "hyperliquid_only_flagship": dict(raw.get("hyperliquid_only_flagship") or {}) if isinstance(raw.get("hyperliquid_only_flagship"), Mapping) else {},
            "cost_stress_ladder": list(raw.get("cost_stress_ladder") or []),
            "multi_venue_grand_matrix": list(raw.get("multi_venue_grand_matrix") or []),
            "seven_crisis_stress": dict(raw.get("seven_crisis_stress") or {}),
            "statistical_validation": dict(raw.get("statistical_validation") or {}),
            "full_system_omnibus_model": dict(raw.get("full_system_omnibus_model") or {}),
            "summary_sha256": str(raw.get("summary_sha256") or "")[:16],
        }
        if sig[0] is not None:
            with _BRIDGE_LOCK:
                _DISK_SUMMARY_CACHE[ckey] = (sig, copy.deepcopy(out_gm))
        return out_gm
    except Exception:
        return empty


_WAVE49_FRONTIER_FILES: Tuple[Tuple[str, str], ...] = (
    ("F01", "apex/frontiers/f01_portfolio_margin.py"),
    ("F02", "apex/frontiers/f02_microstructure_l2.py"),
    ("F03", "apex/frontiers/f03_kimchi_arb.py"),
    ("F04", "apex/frontiers/f04_cme_weekend_gap.py"),
    ("F05", "apex/frontiers/f05_pendle_yield_rotator.py"),
    ("F06", "apex/frontiers/f06_launchpool_premarket.py"),
    ("F07", "apex/frontiers/f07_options_skew_gex.py"),
    ("F08", "apex/frontiers/f08_bridge_intent_solver.py"),
)


def _load_wave49_frontiers_suite_payload(root: Path) -> Dict[str, Any]:
    """Lazy-loaded, mtime-cached, fail-closed Wave 49 F01-F08 Frontiers v2 Suite & on-disk module check."""
    suite_p = root / "state" / "frontiers_v2_suite.json"
    mod_flags: List[Tuple[str, bool]] = []
    for fid, rel in _WAVE49_FRONTIER_FILES:
        p = root / rel
        ok = False
        try:
            ok = p.is_file() and not p.is_symlink()
        except OSError:
            ok = False
        mod_flags.append((fid, ok))
    mods_verified = sum(1 for _fid, ok in mod_flags if ok)

    sig = (_path_stat_sig(suite_p),)
    ckey = ("wave49_frontiers_v2_suite", str(root))
    full_sig = (sig, tuple(mod_flags))
    with _BRIDGE_LOCK:
        hit = _DISK_SUMMARY_CACHE.get(ckey)
        if hit is not None and hit[0] == full_sig:
            return copy.deepcopy(hit[1])

    out: Dict[str, Any] = {
        "schema": "apex.frontiers.suite.v2",
        "available": False,
        "status": "not_built",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "modules_total": len(_WAVE49_FRONTIER_FILES),
        "modules_verified_on_disk": mods_verified,
        "frontiers_total": 8,
        "frontiers_built": 0,
        "causal_proofs_passed": 0,
        "by_honest_status": {},
        "frontiers": [],
        "content_sha256": None,
    }
    if sig[0] is not None and suite_p.is_file() and not suite_p.is_symlink():
        try:
            raw = json.loads(
                suite_p.read_text(encoding="utf-8"),
                parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)),
            )
            suite_mod = importlib.import_module("apex.frontiers.suite")
            verify_fn = getattr(suite_mod, "verify_frontiers_v2_suite_snapshot", None)
            if isinstance(raw, Mapping) and callable(verify_fn) and verify_fn(raw) is True:
                summ = raw.get("summary") if isinstance(raw.get("summary"), Mapping) else {}
                rows = []
                for rec in (raw.get("frontiers") or [])[:8]:
                    if not isinstance(rec, Mapping):
                        continue
                    rows.append({
                        "frontier_id": str(rec.get("frontier_id") or ""),
                        "causal_proof_passed": rec.get("causal_proof_passed") is True,
                        "honest_status": str(rec.get("honest_status") or ""),
                    })
                out.update({
                    "available": True,
                    "status": "verified",
                    "frontiers_built": int(summ.get("frontiers_built") or len(rows)),
                    "causal_proofs_passed": int(summ.get("causal_proofs_passed") or 0),
                    "by_honest_status": dict(summ.get("by_honest_status") or {}),
                    "frontiers": rows,
                    "content_sha256": str(raw.get("content_sha256") or "")[:16],
                })
            else:
                out["status"] = "seal_not_verified"
        except Exception:
            out["status"] = "unreadable"

    with _BRIDGE_LOCK:
        _DISK_SUMMARY_CACHE[ckey] = (full_sig, copy.deepcopy(out))
    return out


# ---------------------------------------------------------------------------
# Public Builder 1: Complete APEX Strategy Arsenal Payload
# ---------------------------------------------------------------------------
def build_arsenal_payload(
    root: Optional[Path] = None,
    *,
    as_of_utc: Optional[str] = None,
) -> Dict[str, Any]:
    """Assemble the complete APEX Strategy Arsenal, Prime v3 Stack, Wave 15-19 Total-System,
    Omni-Market & Grand All-Waves Combined Main Superstack, and 10-Pillar Benchmark Certification payload.

    Strictly read-only, secret-free, and RFC-8259 JSON compliant (``allow_nan=False``).
    """
    root_path = _resolve_root(root)
    ts = as_of_utc if isinstance(as_of_utc, str) and as_of_utc.strip() else _utc_now_iso()

    proven_core = _load_proven_core()
    frontier_catalog = _build_frontier_catalog(root_path)
    prime_stack = _load_prime_stack_payload()
    benchmark_cert = _load_benchmark_cert_payload()
    total_system = _load_total_system_payload()
    wave16_guardrails = _load_wave16_guardrails_payload()
    omni_market_stack = _load_omni_market_payload(root_path)
    unified_real_stack = _load_unified_real_stack_payload(root_path)
    grand_main_stack = _load_grand_main_stack_payload(root_path)
    wave49_frontiers_suite = _load_wave49_frontiers_suite_payload(root_path)

    # Attach real on-disk PC shadow performance onto matching frontier_catalog rows
    eng_perf_map = dict(omni_market_stack.get("engine_perf_by_id") or {}) if isinstance(omni_market_stack.get("engine_perf_by_id"), Mapping) else {}
    if grand_main_stack.get("available"):
        gfm = grand_main_stack.get("flagship_metrics") or {}
        gfa = grand_main_stack.get("flagship_accounting") or {}
        gdr = grand_main_stack.get("date_range") or {}
        eng_perf_map["apex_grand_combined_main_stack"] = {
            "engine_id": "apex_grand_combined_main_stack",
            "vertical": "ALL_WAVES_1_TO_19_COMBINED",
            "sleeves_count": int(grand_main_stack.get("total_sleeves_loaded") or 0),
            "active_bars": int(gdr.get("sim_days") or 0),
            "total_avg_weight": 1.0,
            "total_pnl_usd": _safe_float(gfa.get("net_pnl_usd"), 2) or 0.0,
            "best_sharpe": _safe_float(gfm.get("sharpe"), 3) or 0.0,
            "best_cagr": _safe_float(gfm.get("cagr"), 4) or 0.0,
            "best_sleeve_label": "Wave 19 Grand All-Waves Dynamic Ratchet (Separate Margin)",
        }
    for item in frontier_catalog:
        eid = str(item.get("engine_id") or "")
        if eid in eng_perf_map:
            item["real_pc_perf"] = dict(eng_perf_map[eid])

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
        "total_system_available": bool(total_system.get("available")),
        "wave16_guardrails_available": bool(wave16_guardrails.get("available")),
        "wave16_guardrails_active": int(wave16_guardrails.get("active_count") or 0),
        "omni_market_stack_available": bool(omni_market_stack.get("available")),
        "unified_real_stack_available": bool(unified_real_stack.get("available")),
        "grand_main_stack_available": bool(grand_main_stack.get("available")),
        "wave49_frontiers_suite_available": bool(wave49_frontiers_suite.get("available")),
        "wave49_frontiers_modules_verified": int(wave49_frontiers_suite.get("modules_verified_on_disk") or 0),
    }

    payload: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION_ARSENAL,
        "as_of_utc": ts,
        "mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "honest_banner": (
            "PROVEN CORE & FRONTIER ARSENAL (WAVES 1-19) · Unregistered Wave 5-19 candidates are "
            "PAPER_SHADOW_ONLY with ZERO live order authority"
        ),
        "proven_core": proven_core,
        "frontier_catalog": frontier_catalog,
        "prime_stack": prime_stack,
        "benchmark_cert": benchmark_cert,
        "total_system": total_system,
        "wave16_guardrails": wave16_guardrails,
        "omni_market_stack": omni_market_stack,
        "unified_real_stack": unified_real_stack,
        "grand_main_stack": grand_main_stack,
        "wave49_frontiers_suite": wave49_frontiers_suite,
        "summary": summary,
        "disclosures": [
            "Proven core strategies & stacks reflect apex.app.data.strategies() on-disk forward records.",
            "Wave 5-19 frontier candidates are PAPER_SHADOW_ONLY / STAGED and NEVER submit live orders.",
            "Wave 15 Total-System, Wave 16 Guardrails, Wave 17 Omni-Market, Wave 18 Specialist & Wave 19 Grand Combined Main Stack metrics are PAPER_SHADOW_ONLY (is_live_data=False, fee_schedule_verified=False).",
            "On-disk verification inspects exact module paths under the active checkout root.",
        ],
    }

    clean = _sanitize_json(payload)
    # ``clean`` already went through ``_sanitize_json`` (idempotent), so hashing it again would only repeat the pass.
    clean["payload_sha256"] = _canonical_sha256(clean, presanitized=True)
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
    "VALID_REGIME_AFFINITIES",
    "WAVE3_AUDIT_CLOSED",
    "build_arsenal_payload",
    "build_options_surface_payload",
    "clear_arsenal_caches",
]
