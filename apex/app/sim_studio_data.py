"""APEX Simulation & Strategy Studio — offline default configuration payload.

Why this module exists
----------------------
APEX Terminal's interactive Strategy Sandbox, What-If Capital & Stress Simulator,
and Multi-Venue Smart Order Router (SOR) Preview Studio need a clean, read-only,
JSON-safe, stdlib-only initial payload that works completely offline without
touching live exchanges, API keys, secrets, or execution runners.

Mathematical & Domain Specification (per docs/GROUND_TRUTH.md §1, §4, §6.6)
---------------------------------------------------------------------------
1. Pilot guardrails (verified mainnet pilot envelope, docs/GROUND_TRUTH.md §4):
   - ``hard_cap_usd = 5_000.0`` (``mainnet.HARD_CAP_USD``; raising requires code change)
   - ``carry_mult = 3.0`` (``mainnet.MAINNET_CORE_CARRY_MULT``)
   - ``gross_cap = 2.0`` (``mainnet.MAX_GROSS``)
   - ``coin_cap_pct = 5.0`` (``mainnet.MAX_COIN = 0.05``, updated 2026-11-20)
   - ``max_dd_pct = 10.0``, ``max_day_loss_pct = 3.0``, ``margin_max_pct = 80.0``
   - ``fee_tier_bp = 4.5`` (Hyperliquid base perp taker; maker 1.5 bp; HIP-3 std 9.0 bp)

2. Real-tape $250k crash-flatten calibration:
   Anchored to a $250,000 gross book flatten across recorded Hyperliquid books:
   - Normal depth (1x spread / 1x depth):  ``0.16%`` of gross notional (16.0 bp)
     decomposed at 4.5 bp taker fee as ``0.045% fee + 0.035% half-spread + 0.080% impact``
   - Crash liquidity (3x spread / 5x depth cut): ``0.71%`` of gross notional (71.0 bp)
     decomposed as ``0.045% fee + 0.105% half-spread + 0.560% impact``
   - Severe reopen (5x spread / 10x depth cut): ``1.24%`` of gross notional (124.0 bp)
     decomposed as ``0.045% fee + 0.175% half-spread + 1.020% impact``
   Square-root size & concentration scaling relative to ``$250,000`` notional and
   ``5%`` coin cap ensures realistic concave-liquidity impact growth at scale.

3. Historical crisis shock presets (7 events):
   Each preset encodes realistic market move (BTC & alt basket %), basis/squeeze
   dispersion %, funding-flip drain (bp/hour over shock duration), spread widening
   multiple, depth cut factor, single-coin catastrophic wipeout %, ADL unhedged
   leg fraction, and exchange/collateral custody haircut %.

4. Multi-venue sample L2 liquidity profiles (6 venues):
   Hyperliquid, Intafaced, Binance, Bybit, OKX, and Deribit around a common
   BTC-PERP benchmark mid ($90,000.00). Bids are strictly descending, asks are
   strictly ascending, books are uncrossed within each venue, and base-tier taker
   fees align with ``docs/GROUND_TRUTH.md`` §1 and ``apex/venue_profiles.py``.

5. Strategy Lab Catalog (12 APEX alpha & arb engines):
   Every engine carries an honest maturity tag strictly in
   ``{"FORWARD_LEDGER", "PAPER_TWIN", "SIMULATOR_READY", "RESEARCH_PENDING"}``,
   plain-English economic edge, causal test status, and round-trip fee-hurdle
   transparency. Nothing here places orders or authorizes live capital.
"""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCHEMA_VERSION = "1.0.0"

VALID_STRATEGY_STATUSES: Tuple[str, ...] = (
    "FORWARD_LEDGER",
    "PAPER_TWIN",
    "SIMULATOR_READY",
    "RESEARCH_PENDING",
)

PILOT_GUARDRAILS: Dict[str, Any] = {
    "hard_cap_usd": 5_000.0,
    "min_equity_usd": 100.0,
    "carry_mult": 3.0,
    "gross_cap": 2.0,
    "coin_cap_pct": 5.0,
    "fee_tier_bp": 4.5,
    "max_dd_pct": 10.0,
    "max_day_loss_pct": 3.0,
    "margin_max_pct": 80.0,
    "ioc_slippage_band_bp": 50.0,
    "price_band_bp": 100.0,
    "testnet_reference": {
        "carry_mult": 5.0,
        "gross_cap": 6.0,
        "coin_cap_pct": 125.0,
        "max_dd_pct": 25.0,
        "max_day_loss_pct": 8.0,
    },
}

CRASH_FLATTEN_CALIBRATION: Dict[str, Any] = {
    "reference_notional_usd": 250_000.0,
    "reference_fee_bp": 4.5,
    "reference_coin_cap_pct": 5.0,
    "impact_exponent": 0.5,
    "normal_1x_pct": 0.16,
    "crash_3x_pct": 0.71,
    "severe_reopen_5x_pct": 1.24,
    "regimes": {
        "normal": {
            "label": "Normal Depth (1x)",
            "spread_mult": 1.0,
            "depth_cut": 1.0,
            "ref_total_pct": 0.16,
            "half_spread_pct": 0.035,
            "ref_impact_pct": 0.080,
        },
        "crash": {
            "label": "Crash Liquidity (3x)",
            "spread_mult": 3.0,
            "depth_cut": 5.0,
            "ref_total_pct": 0.71,
            "half_spread_pct": 0.105,
            "ref_impact_pct": 0.560,
        },
        "severe_reopen": {
            "label": "Severe Reopen (5x)",
            "spread_mult": 5.0,
            "depth_cut": 10.0,
            "ref_total_pct": 1.24,
            "half_spread_pct": 0.175,
            "ref_impact_pct": 1.020,
        },
    },
}

CAPITAL_SLIDERS: Dict[str, Dict[str, Any]] = {
    "equity_usd": {
        "label": "Account Equity",
        "unit": "USD",
        "min": 5_000.0,
        "max": 5_000_000.0,
        "step": 5_000.0,
        "default": 5_000.0,
        "pilot_anchor": 5_000.0,
        "help": "Mainnet pilot HARD_CAP_USD is $5,000. Values above $5k simulate post-pilot scaling.",
    },
    "carry_mult": {
        "label": "Carry Multiplier",
        "unit": "x",
        "min": 1.0,
        "max": 5.0,
        "step": 0.25,
        "default": 3.0,
        "pilot_anchor": 3.0,
        "help": "Verified pilot runs carry at 3.0x; testnet rehearsal runs 5.0x under looser limits.",
    },
    "gross_cap": {
        "label": "Gross Leverage Cap",
        "unit": "x",
        "min": 0.5,
        "max": 3.0,
        "step": 0.1,
        "default": 2.0,
        "pilot_anchor": 2.0,
        "help": "Hard book gross notional ceiling (long + |short|) / equity. Verified pilot cap is 2.0x.",
    },
    "coin_cap_pct": {
        "label": "Single-Coin Cap",
        "unit": "%",
        "min": 2.0,
        "max": 15.0,
        "step": 0.5,
        "default": 5.0,
        "pilot_anchor": 5.0,
        "help": "Max single-asset notional as % of equity. Tightened to 5% on mainnet pilot to bound tail wipeouts.",
    },
    "fee_tier_bp": {
        "label": "Execution Fee Tier",
        "unit": "bp",
        "min": 1.5,
        "max": 9.0,
        "step": 0.5,
        "default": 4.5,
        "pilot_anchor": 4.5,
        "help": "Per-side fee in bps: HL perp maker 1.5 bp, HL perp base taker 4.5 bp, HIP-3 standard 9.0 bp.",
    },
}

CAPITAL_PRESETS: List[Dict[str, Any]] = [
    {
        "id": "pilot_5k",
        "label": "Verified Pilot ($5k)",
        "equity_usd": 5_000.0,
        "carry_mult": 3.0,
        "gross_cap": 2.0,
        "coin_cap_pct": 5.0,
        "fee_tier_bp": 4.5,
        "note": "Exact unarmed mainnet pilot envelope ($5k cap, 3x carry, 2x gross, 5% coin cap).",
    },
    {
        "id": "seed_50k",
        "label": "Stage-1 Scale ($50k)",
        "equity_usd": 50_000.0,
        "carry_mult": 2.5,
        "gross_cap": 1.8,
        "coin_cap_pct": 5.0,
        "fee_tier_bp": 4.5,
        "note": "Post-pilot scaling scenario after 12+ weeks of clean forward evidence.",
    },
    {
        "id": "tape_250k",
        "label": "Tape Benchmark ($250k)",
        "equity_usd": 125_000.0,
        "carry_mult": 3.0,
        "gross_cap": 2.0,
        "coin_cap_pct": 5.0,
        "fee_tier_bp": 4.5,
        "note": "Produces exactly $250k gross book notional matching APEX real-tape flatten calibration.",
    },
    {
        "id": "family_office_1m",
        "label": "Family Office ($1M)",
        "equity_usd": 1_000_000.0,
        "carry_mult": 2.5,
        "gross_cap": 2.0,
        "coin_cap_pct": 4.0,
        "fee_tier_bp": 3.0,
        "note": "Institutional fee tier simulation showing market-impact growth at $2M gross book.",
    },
    {
        "id": "fund_5m",
        "label": "Institutional ($5M)",
        "equity_usd": 5_000_000.0,
        "carry_mult": 2.0,
        "gross_cap": 1.6,
        "coin_cap_pct": 3.0,
        "fee_tier_bp": 2.0,
        "note": "High-capacity envelope demonstrating square-root depth impact and passive fee need.",
    },
    {
        "id": "stress_aggressive",
        "label": "High-Leverage Stress",
        "equity_usd": 250_000.0,
        "carry_mult": 5.0,
        "gross_cap": 3.0,
        "coin_cap_pct": 12.0,
        "fee_tier_bp": 4.5,
        "note": "Aggressive risk configuration breaching pilot caps to inspect tail fragility.",
    },
]

CARRY_MODEL_ASSUMPTIONS: Dict[str, float] = {
    "conservative_gross_apr_at_2x_pct": 8.0,
    "base_gross_apr_at_2x_pct": 16.0,
    "bull_gross_apr_at_2x_pct": 28.0,
    "annual_turnover_per_gross_x": 24.0,
    "maint_margin_rate_of_notional": 0.10,
}

CRISIS_PRESETS: List[Dict[str, Any]] = [
    {
        "id": "black_thursday_2020",
        "name": "Black Thursday (Mar 2020)",
        "date": "2020-03-12",
        "severity": "EXTREME",
        "btc_shock_pct": -50.0,
        "alt_shock_pct": -58.0,
        "basis_dispersion_pct": -6.5,
        "funding_flip_bp_per_h": -8.0,
        "shock_duration_h": 18.0,
        "spread_mult": 5.0,
        "depth_cut_factor": 0.15,
        "exit_slippage_mult": 4.5,
        "venue_haircut_pct": 0.0,
        "single_coin_wipeout_pct": 0.0,
        "adl_unhedged_frac": 0.18,
        "outage_hours": 2.0,
        "adl_risk": "HIGH",
        "summary": "Simultaneous global liquidity vacuum: BTC fell ~50% in 24h, orderbooks emptied 85%, and perp basis collapsed below spot.",
        "lesson": "IOC flatten bands at 50 bp can leave orders unfilled when market makers pull quotes; leverage above 2x faces rapid margin compression.",
    },
    {
        "id": "may_2021_crash",
        "name": "May 2021 Liquidation Cascade",
        "date": "2021-05-19",
        "severity": "SEVERE",
        "btc_shock_pct": -31.0,
        "alt_shock_pct": -46.0,
        "basis_dispersion_pct": -5.2,
        "funding_flip_bp_per_h": -6.0,
        "shock_duration_h": 24.0,
        "spread_mult": 3.8,
        "depth_cut_factor": 0.22,
        "exit_slippage_mult": 3.2,
        "venue_haircut_pct": 0.0,
        "single_coin_wipeout_pct": 0.0,
        "adl_unhedged_frac": 0.10,
        "outage_hours": 1.5,
        "adl_risk": "WATCH",
        "summary": "China mining ban headlines triggered $8B+ in forced perp liquidations, API congestion, and deep altcoin basis dislocations.",
        "lesson": "Alt-heavy carry books experience sharp wrong-way dispersion when majors hold up better than thin mid-cap longs.",
    },
    {
        "id": "luna_2022",
        "name": "LUNA / UST Collapse (May 2022)",
        "date": "2022-05-09",
        "severity": "EXTREME",
        "btc_shock_pct": -28.0,
        "alt_shock_pct": -52.0,
        "basis_dispersion_pct": -8.0,
        "funding_flip_bp_per_h": -9.0,
        "shock_duration_h": 48.0,
        "spread_mult": 4.2,
        "depth_cut_factor": 0.20,
        "exit_slippage_mult": 3.8,
        "venue_haircut_pct": 0.0,
        "single_coin_wipeout_pct": 99.5,
        "adl_unhedged_frac": 0.22,
        "outage_hours": 0.5,
        "adl_risk": "HIGH",
        "summary": "Death-spiral algorithmic stablecoin collapse drove LUNA -99.9% while funding flipped deeply negative across alt perpetuals.",
        "lesson": "APEX's 5% single-coin cap is the primary shield against idiosyncratic zero-outs; a 25% coin cap turns one death spiral into an account-level blowup.",
    },
    {
        "id": "ftx_2022",
        "name": "FTX Haircut & Contagion (Nov 2022)",
        "date": "2022-11-08",
        "severity": "CRITICAL",
        "btc_shock_pct": -25.0,
        "alt_shock_pct": -38.0,
        "basis_dispersion_pct": -5.5,
        "funding_flip_bp_per_h": -7.0,
        "shock_duration_h": 36.0,
        "spread_mult": 4.0,
        "depth_cut_factor": 0.25,
        "exit_slippage_mult": 3.5,
        "venue_haircut_pct": 35.0,
        "single_coin_wipeout_pct": 80.0,
        "adl_unhedged_frac": 0.12,
        "outage_hours": 24.0,
        "adl_risk": "WATCH",
        "summary": "Exchange insolvency froze customer balances (modeled 35% venue custody haircut) alongside FTT collapse and cross-exchange contagion.",
        "lesson": "Market-neutral sizing cannot hedge venue custody failure; keeping self-custodied non-withdrawable API wallets and strict per-venue capital caps is mandatory.",
    },
    {
        "id": "usdc_depeg_2023",
        "name": "USDC / SVB Weekend Depeg (Mar 2023)",
        "date": "2023-03-11",
        "severity": "SEVERE",
        "btc_shock_pct": -12.0,
        "alt_shock_pct": -19.0,
        "basis_dispersion_pct": -4.8,
        "funding_flip_bp_per_h": -5.0,
        "shock_duration_h": 36.0,
        "spread_mult": 3.2,
        "depth_cut_factor": 0.30,
        "exit_slippage_mult": 2.8,
        "venue_haircut_pct": 12.0,
        "single_coin_wipeout_pct": 0.0,
        "adl_unhedged_frac": 0.08,
        "outage_hours": 0.0,
        "adl_risk": "WATCH",
        "summary": "Silicon Valley Bank failure drove USDC to $0.88 over a weekend, impairing USDC-margined collateral while triggering a violent short squeeze on Monday reopen.",
        "lesson": "Collateral impairment reduces margin buffer simultaneously with spread widening; stablecoin-margined books need extra headroom below the 80% margin cap.",
    },
    {
        "id": "yen_carry_2024",
        "name": "Yen Carry Unwind (Aug 2024)",
        "date": "2024-08-05",
        "severity": "HIGH",
        "btc_shock_pct": -18.0,
        "alt_shock_pct": -32.0,
        "basis_dispersion_pct": -4.2,
        "funding_flip_bp_per_h": -4.5,
        "shock_duration_h": 16.0,
        "spread_mult": 3.5,
        "depth_cut_factor": 0.25,
        "exit_slippage_mult": 3.0,
        "venue_haircut_pct": 0.0,
        "single_coin_wipeout_pct": 0.0,
        "adl_unhedged_frac": 0.05,
        "outage_hours": 0.5,
        "adl_risk": "LOW",
        "summary": "BOJ rate hike sparked a synchronized Nikkei/ETH/altcoin deleveraging during thin Asian Sunday-night hours before rapid recovery.",
        "lesson": "Even well-diversified carry books can trip the 3% daily stop during cross-asset macro shocks; stepped re-entry prevents whipping back in at peak spreads.",
    },
    {
        "id": "hl_adl_2025",
        "name": "HL Oct 2025 Cascade & ADL Event",
        "date": "2025-10-10",
        "severity": "EXTREME",
        "btc_shock_pct": -16.0,
        "alt_shock_pct": -44.0,
        "basis_dispersion_pct": -9.5,
        "funding_flip_bp_per_h": -7.5,
        "shock_duration_h": 12.0,
        "spread_mult": 5.0,
        "depth_cut_factor": 0.10,
        "exit_slippage_mult": 5.0,
        "venue_haircut_pct": 0.0,
        "single_coin_wipeout_pct": 0.0,
        "adl_unhedged_frac": 0.45,
        "outage_hours": 0.25,
        "adl_risk": "HIGH",
        "summary": "Tariff-shock flash cascade caused severe altcoin wicks and auto-deleveraging (ADL) of profitable hedge legs just as depth thinned 10x.",
        "lesson": "ADL strips the winning leg of a hedged book at the worst instant; monitoring ADL priority rank and bounding gross leverage preserves survivability.",
    },
]


def _build_l2_ladder(
    mid: float,
    half_spread_bp: float,
    level_step_bp: float,
    tier_usd_sizes: List[float],
) -> Tuple[List[List[float]], List[List[float]]]:
    """Build deterministic uncrossed ascending asks and descending bids in [px, sz]."""
    bids: List[List[float]] = []
    asks: List[List[float]] = []
    for idx, notional_usd in enumerate(tier_usd_sizes):
        dist_bp = half_spread_bp + idx * level_step_bp
        bid_px = round(mid * (1.0 - dist_bp / 10_000.0), 2)
        ask_px = round(mid * (1.0 + dist_bp / 10_000.0), 2)
        bid_sz = round(notional_usd / bid_px, 6)
        ask_sz = round(notional_usd / ask_px, 6)
        bids.append([bid_px, bid_sz])
        asks.append([ask_px, ask_sz])
    return bids, asks


def _build_sor_venues() -> List[Dict[str, Any]]:
    """Build deterministic multi-venue L2 liquidity snapshots for BTC-PERP ($90,000 mid)."""
    mid = 90_000.0
    specs = (
        {
            "id": "intafaced",
            "name": "Intafaced",
            "order_path": "paper_staged",
            "fee_bp": 1.5,
            "maker_bp": 0.0,
            "funding_interval_h": 1,
            "latency_ms": 14,
            "half_spread_bp": 0.9,
            "step_bp": 2.4,
            "tiers_usd": [55_000, 85_000, 120_000, 160_000, 210_000, 280_000, 360_000, 480_000],
            "note": "House MM venue (decoupled adapter simulator; preferential fee schedule, tighter top depth).",
        },
        {
            "id": "deribit",
            "name": "Deribit",
            "order_path": "none",
            "fee_bp": 3.5,
            "maker_bp": 1.5,
            "funding_interval_h": 8,
            "latency_ms": 38,
            "half_spread_bp": 1.2,
            "step_bp": 2.2,
            "tiers_usd": [75_000, 115_000, 175_000, 240_000, 320_000, 420_000, 550_000, 720_000],
            "note": "Verified base perp fee 3.5 bp taker / 1.5 bp maker (continuous 8h reference funding).",
        },
        {
            "id": "hyperliquid",
            "name": "Hyperliquid",
            "order_path": "live_pilot_disarmed",
            "fee_bp": 4.5,
            "maker_bp": 1.5,
            "funding_interval_h": 1,
            "latency_ms": 28,
            "half_spread_bp": 0.8,
            "step_bp": 1.5,
            "tiers_usd": [130_000, 220_000, 340_000, 480_000, 650_000, 850_000, 1_100_000, 1_450_000],
            "note": "APEX primary perp venue (4.5 bp base taker, 1h funding clock, deep mid-book).",
        },
        {
            "id": "binance",
            "name": "Binance",
            "order_path": "none",
            "fee_bp": 5.0,
            "maker_bp": 2.0,
            "funding_interval_h": 8,
            "latency_ms": 24,
            "half_spread_bp": 0.5,
            "step_bp": 1.1,
            "tiers_usd": [260_000, 420_000, 640_000, 920_000, 1_250_000, 1_700_000, 2_250_000, 3_000_000],
            "note": "Deepest global USD-M perp liquidity (5.0 bp base taker, 8h default funding clock).",
        },
        {
            "id": "okx",
            "name": "OKX",
            "order_path": "none",
            "fee_bp": 5.0,
            "maker_bp": 2.0,
            "funding_interval_h": 8,
            "latency_ms": 34,
            "half_spread_bp": 0.8,
            "step_bp": 1.4,
            "tiers_usd": [150_000, 250_000, 390_000, 560_000, 780_000, 1_050_000, 1_400_000, 1_850_000],
            "note": "Strong institutional depth (5.0 bp base taker; contract-sized ctVal swaps).",
        },
        {
            "id": "bybit",
            "name": "Bybit",
            "order_path": "none",
            "fee_bp": 5.5,
            "maker_bp": 2.0,
            "funding_interval_h": 8,
            "latency_ms": 36,
            "half_spread_bp": 0.9,
            "step_bp": 1.5,
            "tiers_usd": [140_000, 230_000, 360_000, 520_000, 720_000, 960_000, 1_300_000, 1_750_000],
            "note": "Competitive retail+pro perp flow (5.5 bp base taker, 8h default funding clock).",
        },
    )
    venues: List[Dict[str, Any]] = []
    for sp in specs:
        bids, asks = _build_l2_ladder(
            mid=mid,
            half_spread_bp=sp["half_spread_bp"],
            level_step_bp=sp["step_bp"],
            tier_usd_sizes=sp["tiers_usd"],
        )
        venues.append(
            {
                "id": sp["id"],
                "name": sp["name"],
                "symbol": "BTC-PERP",
                "benchmark_mid": mid,
                "order_path": sp["order_path"],
                "fee_bp": sp["fee_bp"],
                "maker_bp": sp["maker_bp"],
                "funding_interval_h": sp["funding_interval_h"],
                "latency_ms": sp["latency_ms"],
                "total_bid_depth_usd": round(sum(px * sz for px, sz in bids), 2),
                "total_ask_depth_usd": round(sum(px * sz for px, sz in asks), 2),
                "bids": bids,
                "asks": asks,
                "note": sp["note"],
            }
        )
    return venues


STRATEGY_CATALOG: List[Dict[str, Any]] = [
    {
        "id": "core_carry_xsml",
        "name": "Core Carry + XS-ML",
        "category": "Funding & Cross-Sectional Alpha",
        "status": "FORWARD_LEDGER",
        "venues": ["Hyperliquid"],
        "horizon": "Daily UTC close",
        "edge_plain_english": (
            "Harvests persistent perpetual funding paid by leveraged directional longs while pairing "
            "inverse-volatility funding weights with a purged cross-sectional ML return ranker."
        ),
        "causal_test_status": "PASS — future-invariance & label-shuffle verified (HL_EDGE 12)",
        "fee_hurdle_bp": 13.0,
        "fee_hurdle_note": (
            "Round-trip 9.0 bp perp taker (2x 4.5 bp) + ~4 bp major/alt slippage; requires multi-day "
            "hold periods or maker execution to keep annual fee drag below 3%."
        ),
        "primary_risk": "Negative funding regimes (2022 Sharpe -1.46) and crowded-short squeezes.",
        "evidence_note": (
            "Hash-chained forward ledger active; pilot $5k disarmed. Forward sample remains thin "
            "(11-15 days across 292 firm trials), so high short-window Sharpe is treated with scepticism."
        ),
        "module_path": "apex/live/stack_exec.py",
    },
    {
        "id": "intafaced_house_mm",
        "name": "Intafaced House MM",
        "category": "Market Making",
        "status": "SIMULATOR_READY",
        "venues": ["Intafaced", "Hyperliquid (hedge)"],
        "horizon": "Continuous quote cycle",
        "edge_plain_english": (
            "Quotes two-sided Avellaneda-Stoikov inventory-skewed liquidity on Intafaced Exchange, "
            "capturing bid-ask spread while dynamically skewing quotes and hedging tail inventory."
        ),
        "causal_test_status": "PASS — deterministic tick/lot & crash-recovery simulator verified",
        "fee_hurdle_bp": 2.5,
        "fee_hurdle_note": (
            "Zero/rebate maker quoting on house venue; net hurdle is dominated by external taker "
            "hedge cost (4.5 bp on Hyperliquid) and adverse-selection toxicity."
        ),
        "primary_risk": "Toxic informed flow during sudden directional moves and stale-quote pickoff.",
        "evidence_note": (
            "Decoupled MultiVenueAdapter simulator complete; Intafaced exchange lives in a separate "
            "repo with zero live connectivity yet."
        ),
        "module_path": "apex/desk/intafaced_adapter.py",
    },
    {
        "id": "flashloan_mev_arb",
        "name": "Flashloan / MEV Atomic Arb",
        "category": "Atomic DeFi Arbitrage",
        "status": "SIMULATOR_READY",
        "venues": ["EVM DEXs", "L2 / HyperEVM"],
        "horizon": "Single-block atomic",
        "edge_plain_english": (
            "Captures deterministic AMM pool price discrepancies and liquidation backruns inside "
            "one atomic transaction with zero overnight inventory risk."
        ),
        "causal_test_status": "PASS — deterministic pool-curve & tip-auction simulator verified",
        "fee_hurdle_bp": 18.0,
        "fee_hurdle_note": (
            "Must clear dual pool swap fees (5-30 bp), flashloan fee, gas, and 50%-90% competitive "
            "builder tip share on positive pre-tip surplus."
        ),
        "primary_risk": "Builder-auction margin compression and revert-gas bleed on non-protected relays.",
        "evidence_note": (
            "Pure offline simulator complete; zero live RPC endpoints, private keys, or bundle relays armed."
        ),
        "module_path": "apex/strategies/flashloan_arb.py",
    },
    {
        "id": "hyperevm_hypercore_arb",
        "name": "HyperEVM <-> HyperCore",
        "category": "Cross-Domain Arbitrage",
        "status": "SIMULATOR_READY",
        "venues": ["HyperEVM AMM", "HyperCore CLOB"],
        "horizon": "Sub-second to few-second async",
        "edge_plain_english": (
            "Arbitrages temporary price dislocations between HyperEVM AMM pools and HyperCore L2 "
            "orderbooks while pricing CoreWriter async settlement drift."
        ),
        "causal_test_status": "PASS — causal quote-age gate & L2 walk simulator verified",
        "fee_hurdle_bp": 16.5,
        "fee_hurdle_note": (
            "AMM pool fee (5-10 bp) + HyperCore spot/perp taker (4.5-7.0 bp) + CoreWriter latency "
            "adverse-selection drift and non-atomic unwind tail cost."
        ),
        "primary_risk": "Non-atomic leg mismatch if HyperCore IOC order partially fills or rejects during volatility.",
        "evidence_note": (
            "Offline math spec and deterministic simulator verified; zero live bridge or CoreWriter execution."
        ),
        "module_path": "apex/strategies/hyperevm_arb.py",
    },
    {
        "id": "solana_jito_atomic",
        "name": "Solana Jito Atomic",
        "category": "Atomic DeFi Arbitrage",
        "status": "SIMULATOR_READY",
        "venues": ["Solana DEXs (Jupiter / Jito)"],
        "horizon": "Single-slot (~400 ms) atomic",
        "edge_plain_english": (
            "Submits revert-protected Jito atomic bundles across fragmented Solana CLMM/AMM pools "
            "when retail swap flow temporarily pushes pools out of parity."
        ),
        "causal_test_status": "PASS — Jito bundle tip & zero-revert-gas model verified",
        "fee_hurdle_bp": 15.0,
        "fee_hurdle_note": (
            "Pool fees across 2-3 hops + Solana priority fee + ~50% Jito validator tip; small sizes "
            "lose edge quickly to fixed slot-inclusion tips."
        ),
        "primary_risk": "Hot Solana keypair carries full custody risk (no withdraw-disabled API wallet).",
        "evidence_note": (
            "Modeled inside flashloan_arb.py with Jito bundle parameters; strictly paper/simulator only."
        ),
        "module_path": "apex/strategies/flashloan_arb.py",
    },
    {
        "id": "cross_venue_funding_basis",
        "name": "Cross-Venue Funding / Basis",
        "category": "Multi-Venue Arbitrage",
        "status": "SIMULATOR_READY",
        "venues": ["Hyperliquid", "Binance", "OKX", "Bybit", "Deribit"],
        "horizon": "Hours to days (clock-aligned)",
        "edge_plain_english": (
            "Shorts rich funding on one exchange against cheap funding on another after normalizing "
            "each venue's 1h vs 8h settlement clock, paired with multi-venue L2 SOR execution."
        ),
        "causal_test_status": "PASS — clock-normalization, ADL gate & convex SOR verified",
        "fee_hurdle_bp": 22.0,
        "fee_hurdle_note": (
            "Two-venue round-trip taker cost (~19-21 bp across HL + CEX) plus L2 depth walk and "
            "transfer/rebalance drag; requires multi-day breakeven persistence."
        ),
        "primary_risk": "ADL removing the winning hedge leg on one venue while leaving the loser naked.",
        "evidence_note": (
            "Pure simulator & SOR engine verified; CEX order paths are currently 'none' (no CEX keys)."
        ),
        "module_path": "apex/strategies/cross_venue_arb.py",
    },
    {
        "id": "liquidation_cascade",
        "name": "Liquidation Cascade",
        "category": "Event & Flow Shock",
        "status": "PAPER_TWIN",
        "venues": ["Hyperliquid"],
        "horizon": "Minutes to 4 hours",
        "edge_plain_english": (
            "Detects forced liquidation cascades, whale wallet exits, and absorption imbalances to "
            "either step aside from toxic risk or fade exhausted forced selling."
        ),
        "causal_test_status": "PASS — causal arrival-time stamp & absorb-gate tests active",
        "fee_hurdle_bp": 14.0,
        "fee_hurdle_note": (
            "Taker entry during cascades faces widened 15-50 bp spreads; passive resting bids face "
            "severe adverse selection if the cascade continues."
        ),
        "primary_risk": "Catching a falling knife when multi-wave liquidations or outages extend the drop.",
        "evidence_note": (
            "Shock recorder and absorption gate collecting live public tape events; paper-only observation."
        ),
        "module_path": "apex/hl_absorb.py",
    },
    {
        "id": "vol_surface_dispersion",
        "name": "Vol Surface Dispersion",
        "category": "Volatility & Dispersion",
        "status": "PAPER_TWIN",
        "venues": ["Hyperliquid", "Deribit"],
        "horizon": "Daily to weekly",
        "edge_plain_english": (
            "Trades cross-asset volatility dispersion and implied-vs-realized volatility risk "
            "premia, scaling position sizing defensively when tail volatility spikes."
        ),
        "causal_test_status": "PASS — causal volatility band & tail-overlay backtest checks",
        "fee_hurdle_bp": 12.0,
        "fee_hurdle_note": (
            "Perp vol-band overlay clears 9 bp round-trip taker easily on low turnover; Deribit "
            "options carry 3 bp underlying fee (capped at 12.5% of premium, unverified in account)."
        ),
        "primary_risk": "Short-vol convexity blowup during sudden regime transitions or gap opens.",
        "evidence_note": (
            "Active in paper shadow & wave-3 studies; Deribit options fee schedule must be confirmed live."
        ),
        "module_path": "apex/vol_premium.py",
    },
    {
        "id": "microstructure_ofi_vpin",
        "name": "Microstructure OFI / VPIN",
        "category": "Orderbook Microstructure",
        "status": "PAPER_TWIN",
        "venues": ["Hyperliquid"],
        "horizon": "Seconds to 1 hour",
        "edge_plain_english": (
            "Extracts short-horizon order-flow imbalance (OFI), micro-price pressure, and VPIN "
            "order-flow toxicity from recorded L2 books and trade tape."
        ),
        "causal_test_status": "PASS — 13 causal hourly tape signals gated at t >= 3.9",
        "fee_hurdle_bp": 9.0,
        "fee_hurdle_note": (
            "High-frequency alpha cannot pay 9 bp taker round-trips; viable only as a maker-quote "
            "skew/filter (3 bp round-trip maker) or execution-timing gate."
        ),
        "primary_risk": "Queue-position illusion in simulation vs real fill priority on thin L2 books.",
        "evidence_note": (
            "Tape lab updating hourly; formal statistical verdicts strictly locked to 28/56/112/182 scored days."
        ),
        "module_path": "apex/tape_micro.py",
    },
    {
        "id": "statarb_pca",
        "name": "Stat-Arb PCA",
        "category": "Statistical Arbitrage",
        "status": "PAPER_TWIN",
        "venues": ["Hyperliquid", "Binance (research)"],
        "horizon": "4 hours to 3 days",
        "edge_plain_english": (
            "Decomposes crypto cross-section returns via rolling causal PCA / orthogonal factors "
            "and mean-reverts idiosyncratic spread residuals inside volatility bands."
        ),
        "causal_test_status": "PASS — rolling causal eigen-decomposition & purged walk-forward",
        "fee_hurdle_bp": 14.0,
        "fee_hurdle_note": (
            "Frequent basket rebalancing incurs 9 bp taker fees + 3-6 bp alt slippage; edge survives "
            "only with strict entry bands and turnover throttling."
        ),
        "primary_risk": "Structural token divergence (narrative shift or unlock/delisting) breaking cointegration.",
        "evidence_note": (
            "Running in paper scoring & factor research; deflated across firm trial registry."
        ),
        "module_path": "apex/statarb.py",
    },
    {
        "id": "term_structure_basis",
        "name": "Term-Structure Basis",
        "category": "Calendar & Cash-Carry Basis",
        "status": "RESEARCH_PENDING",
        "venues": ["Hyperliquid", "Binance", "Deribit"],
        "horizon": "Weekly to quarterly expiry",
        "edge_plain_english": (
            "Captures roll yield between spot, perpetual swaps, and dated quarterly futures when "
            "leveraged retail demand pushes dated contracts into steep contango."
        ),
        "causal_test_status": "PENDING — awaiting formal HL_EDGE registration & shuffle test",
        "fee_hurdle_bp": 16.0,
        "fee_hurdle_note": (
            "Spot + perp/future entry & roll fees (11-16 bp) plus stablecoin/margin opportunity "
            "cost; unified spot collateral rules differ sharply across venues."
        ),
        "primary_risk": "Margin fragmentation between spot and futures legs during sudden basis spikes.",
        "evidence_note": (
            "Early basis module exists, but multi-venue borrow/margin rules and holdout registration are pending."
        ),
        "module_path": "apex/strategies/spot_perp_basis.py",
    },
    {
        "id": "regime_meta_allocator",
        "name": "Regime Meta-Allocator",
        "category": "Portfolio & Risk Meta-Layer",
        "status": "FORWARD_LEDGER",
        "venues": ["Cross-Sleeve Portfolio"],
        "horizon": "Daily UTC rebalance",
        "edge_plain_english": (
            "Dynamically allocates capital across uncorrelated sleeves using drawdown throttling, "
            "regime filters, clone-correlation guards, and Bayesian Evidence-to-Size shrinkage."
        ),
        "causal_test_status": "PASS — causal daily allocation ledger & DSR shrinkage governor",
        "fee_hurdle_bp": 6.0,
        "fee_hurdle_note": (
            "Low-turnover portfolio weighting layer (~4-6 bp annualized rebalance cost when netted "
            "across sleeves before order dispatch)."
        ),
        "primary_risk": "Over-allocating to short-window lucky sleeves if DSR shrinkage is bypassed.",
        "evidence_note": (
            "Daily shadow allocation log active in forward ledger; enforces hard caps and kill switches."
        ),
        "module_path": "apex/live/dynamic.py",
    },
]


def _module_present(root_path: Optional[Path], rel_path: str) -> Optional[bool]:
    """Read-only check whether a referenced repo module exists under ``root_path``."""
    if root_path is None or not rel_path:
        return None
    try:
        return (root_path / rel_path).is_file()
    except OSError:
        return False


def build_sim_studio_defaults(root: Optional[Path] = None) -> Dict[str, Any]:
    """Build the complete JSON-safe initial configuration for APEX Simulation Studio.

    Parameters
    ----------
    root : Path | str | None, optional
        Optional repository root used strictly for read-only module presence checks.
        Passing ``None`` or a directory without repo files still returns the complete,
        deterministic offline defaults.

    Returns
    -------
    dict
        Pure JSON-safe dictionary containing:
          - ``meta``: schema version, mode, and explicit simulation-only disclaimer.
          - ``pilot_guardrails``: verified APEX mainnet pilot bounds & testnet reference.
          - ``calibration``: real-tape $250k crash-flatten parameters (0.16% / 0.71% / 1.24%).
          - ``sliders``: interactive slider bounds and defaults for Capital & Risk Lab.
          - ``capital_presets``: 1-click capital scale presets ($5k pilot through $5M).
          - ``carry_model``: transparent modeled carry & turnover assumptions.
          - ``crisis_presets``: 7 historical crypto crisis shock definitions.
          - ``sor_venues``: 6 multi-venue sample L2 orderbook profiles for SOR comparison.
          - ``sor_defaults``: default trade size, quick size chips, and side.
          - ``strategies``: 12-engine APEX Strategy Lab Catalog with honest status & hurdles.
    """
    root_path: Optional[Path] = Path(root) if root is not None else None

    strategies: List[Dict[str, Any]] = []
    status_counts: Dict[str, int] = {status: 0 for status in VALID_STRATEGY_STATUSES}
    for entry in STRATEGY_CATALOG:
        item = copy.deepcopy(entry)
        status = item["status"]
        if status in status_counts:
            status_counts[status] += 1
        present = _module_present(root_path, item["module_path"])
        if present is not None:
            item["module_present"] = present
        strategies.append(item)

    return {
        "meta": {
            "schema_version": SCHEMA_VERSION,
            "mode": "INTERACTIVE_SIMULATION_ONLY",
            "title": "APEX Simulation & Strategy Studio",
            "disclaimer": (
                "Interactive Simulation (Not Live Execution) — offline decision-support sandbox; "
                "sends zero orders, holds zero keys, and never modifies live risk limits."
            ),
            "grounded_refs": [
                "docs/GROUND_TRUTH.md (§1 Venues, §4 Risk rules)",
                "docs/RISK_COMMITTEE_2026-11-20.md",
            ],
        },
        "pilot_guardrails": copy.deepcopy(PILOT_GUARDRAILS),
        "calibration": copy.deepcopy(CRASH_FLATTEN_CALIBRATION),
        "sliders": copy.deepcopy(CAPITAL_SLIDERS),
        "capital_presets": copy.deepcopy(CAPITAL_PRESETS),
        "carry_model": copy.deepcopy(CARRY_MODEL_ASSUMPTIONS),
        "crisis_presets": copy.deepcopy(CRISIS_PRESETS),
        "sor_venues": _build_sor_venues(),
        "sor_defaults": {
            "trade_usd": 250_000.0,
            "min_trade_usd": 10_000.0,
            "max_trade_usd": 5_000_000.0,
            "step_usd": 10_000.0,
            "side": "buy",
            "size_presets_usd": [25_000.0, 100_000.0, 250_000.0, 500_000.0, 1_000_000.0, 2_500_000.0],
        },
        "strategies": strategies,
        "strategy_status_counts": status_counts,
        "strategy_status_legend": {
            "FORWARD_LEDGER": "Active in append-only hash-chained forward/shadow ledger (still requires owner authorization for real capital).",
            "PAPER_TWIN": "Collecting live public tape / paper scoring telemetry; awaiting formal horizon & DSR gates.",
            "SIMULATOR_READY": "Deterministic offline simulator & math spec verified; zero live exchange connectivity armed.",
            "RESEARCH_PENDING": "Structured research candidate awaiting formal HL_EDGE registration and holdout testing.",
        },
    }
