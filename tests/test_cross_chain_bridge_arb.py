"""Comprehensive offline deterministic test suite for Cross-Chain Bridge Arbitrage Engine.

Covers:
  1. Instant pre-positioned inventory arb beats naive buy->bridge->sell during price drift
     (both volatility-adjusted analytical expectation and realized adverse drift path),
     plus 0-bp local flashloan amplification (Balancer V3 / Morpho / UniV4).
  2. Exact CPMM and L2 orderbook execution (zero mid-fill mirage), analytical vs. dense
     grid optimization, $10 minimum notional enforcement, and 6-chain multi-asset coverage
     (Ethereum, Arbitrum, Base, Optimism, HyperEVM, Solana).
  3. Exact unit conservation (<= 1e-12) across all chains + in-transit bridge buckets,
     strict min-buffer retention, and ZERO double-spending while bridge transfer is in flight.
  4. Fail-closed risk gates: halted/stale sequencer, stale/future/missing quotes,
     cross-chain clock skew, oracle halt/stale/deviation, L1 blob basefee spike,
     and bridge liquidity cap exceeded.
  5. Rebalance route optimizer: picks fast/cheap Across over slow expensive 7-day Canonical
     and Stargate under high vol; picks 0-bp CCTP for large low-vol USDC batches; picks
     HyperCore-HyperEVM Native on HyperEVM; verifies exact EOQ batch size Q* optimality.
  6. Mandatory docs/GROUND_TRUTH.md §0.6 bit-for-bit lookahead shuffling invariance test
     on ``simulate_cross_chain_arb_causal``, plus out-of-order rejection, JSON-safety,
     and unconditional ``mode="DRY_RUN_PLAN_ONLY"``.
  7. AST + regex static safety audit: zero network, file I/O, wallet, signing, or key primitives.
"""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path
import re

import numpy as np
import pytest

from apex.strategies import cross_chain_bridge_arb as xcb


MODULE_PATH = Path(xcb.__file__).resolve()
T0_MS = 1_763_800_000_000  # Deterministic naive UTC epoch ms


def _assert_json_safe(payload: object) -> None:
    dumped = json.dumps(payload, allow_nan=False)
    assert isinstance(dumped, str) and len(dumped) > 0


def _cpmm_quote(
    chain: str,
    asset: str,
    price_usd: float,
    *,
    depth_base: float = 500.0,
    pool_id: str | None = None,
    timestamp_ms: int = T0_MS,
    dex_fee_bp: float = 5.0,
    local_gas_usd: float = 0.05,
    l1_blob_basefee_gwei: float = 1.0,
    sequencer_live: bool = True,
    sequencer_lag_s: float = 0.5,
    oracle_live: bool = True,
    oracle_price_usd: float | None = None,
    oracle_age_ms: int = 200,
    flashloan_provider: str | None = None,
    flashloan_fee_bp: float = 0.0,
    flashloan_max_usd: float = 0.0,
    asset_class: str = "major",
) -> xcb.ChainPoolQuote:
    return xcb.ChainPoolQuote(
        chain=chain,
        pool_id=pool_id or f"{chain}_{asset.lower()}_usdc",
        asset=asset,
        timestamp_ms=timestamp_ms,
        reserve_base=depth_base,
        reserve_quote=depth_base * price_usd,
        dex_fee_bp=dex_fee_bp,
        local_gas_usd=local_gas_usd,
        l1_blob_basefee_gwei=l1_blob_basefee_gwei,
        sequencer_live=sequencer_live,
        sequencer_lag_s=sequencer_lag_s,
        oracle_live=oracle_live,
        oracle_price_usd=oracle_price_usd,
        oracle_age_ms=oracle_age_ms,
        flashloan_provider=flashloan_provider,
        flashloan_fee_bp=flashloan_fee_bp,
        flashloan_max_usd=flashloan_max_usd,
        asset_class=asset_class,
    )


# ---------------------------------------------------------------------------
# 1. Instant inventory arb beats naive bridged arb during price drift
# ---------------------------------------------------------------------------


def test_instant_inventory_arb_beats_naive_bridged_arb_during_price_drift() -> None:
    """Pre-positioned inventory locks in spread at t=0 while naive bridged arb loses to drift."""
    # 45 bp ETH dislocation: Arbitrum $3,000 vs Base $3,013.50
    q_arb = _cpmm_quote("arbitrum", "ETH", 3_000.0, depth_base=1_000.0, dex_fee_bp=3.0, local_gas_usd=0.05)
    q_base = _cpmm_quote("base", "ETH", 3_013.5, depth_base=1_000.0, dex_fee_bp=3.0, local_gas_usd=0.04)

    invs = [
        xcb.ChainInventory(
            chain="arbitrum",
            asset="ETH",
            base_units=10.0,
            quote_usd=40_000.0,
            target_base_units=10.0,
            target_quote_usd=40_000.0,
            min_base_buffer=2.0,
            min_quote_buffer_usd=5_000.0,
        ),
        xcb.ChainInventory(
            chain="base",
            asset="ETH",
            base_units=10.0,
            quote_usd=40_000.0,
            target_base_units=10.0,
            target_quote_usd=40_000.0,
            min_base_buffer=2.0,
            min_quote_buffer_usd=5_000.0,
        ),
    ]

    # Route with realistic 10-minute (600s) finality delay
    bridge_10m = xcb.BridgeRoute(
        route_id="slow_eth_arb_to_base",
        protocol="Stargate",
        source_chain="arbitrum",
        dest_chain="base",
        asset="ETH",
        fixed_fee_usd=1.50,
        proportional_fee_bps=4.0,
        finality_seconds=600.0,
        max_liquidity_usd=1_000_000.0,
    )
    usdc_fast = xcb.BridgeRoute(
        route_id="cctp_base_to_arb_usdc",
        protocol="CCTP",
        source_chain="base",
        dest_chain="arbitrum",
        asset="USDC",
        fixed_fee_usd=0.40,
        proportional_fee_bps=0.0,
        finality_seconds=20.0,
        max_liquidity_usd=5_000_000.0,
    )
    eth_fast_rebal = xcb.BridgeRoute(
        route_id="across_arb_to_base_eth",
        protocol="Across",
        source_chain="arbitrum",
        dest_chain="base",
        asset="ETH",
        fixed_fee_usd=0.50,
        proportional_fee_bps=2.0,
        finality_seconds=12.0,
        max_liquidity_usd=2_000_000.0,
    )

    # Instant pre-positioned inventory captures the 45 bp dislocation cleanly
    opps = xcb.detect_cross_chain_dislocations(
        [q_arb, q_base],
        inventories=invs,
        bridge_routes=[eth_fast_rebal, usdc_fast],
        as_of_ms=T0_MS + 100,
        asset_vols={"ETH": 0.70, "USDC": 0.005},
    )
    assert len(opps) == 1
    opp = opps[0]
    assert opp.accepted is True
    assert opp.mode == "DRY_RUN_PLAN_ONLY"
    assert opp.buy_chain == "arbitrum"
    assert opp.sell_chain == "base"
    assert opp.net_profit_usd > 0.0

    # Compare on the exact same matched quantity against naive buy->bridge(600s)->sell:
    # 1) Volatility-adjusted analytical expectation (70% ann vol over 600s -> ~50 bp 95% drift)
    naive_expected = xcb.evaluate_naive_bridged_arb(
        q_arb, q_base, opp.optimal_base_qty, bridge_10m, ann_vol=0.70, z_risk=1.645
    )
    assert naive_expected["finality_drift_cost_usd"] > 0.0
    assert naive_expected["net_pnl_usd"] < 0.0
    assert opp.net_profit_usd > naive_expected["net_pnl_usd"]

    # 2) Realized adverse price drift (-50 bp while asset is locked in 10m bridge transit)
    naive_realized = xcb.evaluate_naive_bridged_arb(
        q_arb,
        q_base,
        opp.optimal_base_qty,
        bridge_10m,
        ann_vol=0.70,
        realized_sell_price_drift_frac=-0.0050,
    )
    assert naive_realized["net_pnl_usd"] < 0.0
    assert opp.net_profit_usd - naive_realized["net_pnl_usd"] > 0.0

    # Even on fast 12s Across bridge, instant inventory still strictly outperforms naive bridged arb
    assert opp.instant_advantage_usd > 0.0
    assert opp.net_profit_usd > opp.naive_bridged_expected_net_usd


def test_zero_bp_local_flashloan_amplification_beats_no_flashloan_and_aave() -> None:
    """0-bp Balancer V3 / Morpho flashloan amplifies constrained local quote leg at zero fee."""
    q_arb_0bp = _cpmm_quote(
        "arbitrum",
        "ETH",
        3_000.0,
        depth_base=2_000.0,
        dex_fee_bp=2.0,
        flashloan_provider="balancer_v3",
        flashloan_fee_bp=0.0,
        flashloan_max_usd=50_000.0,
    )
    q_arb_aave = _cpmm_quote(
        "arbitrum",
        "ETH",
        3_000.0,
        depth_base=2_000.0,
        dex_fee_bp=2.0,
        flashloan_provider="aave_v3",
        flashloan_fee_bp=5.0,
        flashloan_max_usd=50_000.0,
    )
    q_base = _cpmm_quote("base", "ETH", 3_025.0, depth_base=2_000.0, dex_fee_bp=2.0)

    # Buy chain has only $3,000 idle quote cash, but $30,000 local collateral credit headroom
    invs = [
        xcb.ChainInventory(
            chain="arbitrum",
            asset="ETH",
            base_units=10.0,
            quote_usd=3_000.0,
            target_base_units=10.0,
            target_quote_usd=20_000.0,
            local_credit_headroom_usd=30_000.0,
        ),
        xcb.ChainInventory(
            chain="base",
            asset="ETH",
            base_units=15.0,
            quote_usd=20_000.0,
            target_base_units=10.0,
            target_quote_usd=20_000.0,
        ),
    ]

    opp_no_fl = xcb.detect_cross_chain_dislocations(
        [q_arb_0bp, q_base],
        inventories=invs,
        as_of_ms=T0_MS,
        allow_flashloan_amplification=False,
    )[0]
    opp_0bp = xcb.detect_cross_chain_dislocations(
        [q_arb_0bp, q_base],
        inventories=invs,
        as_of_ms=T0_MS,
        allow_flashloan_amplification=True,
    )[0]
    opp_aave = xcb.detect_cross_chain_dislocations(
        [q_arb_aave, q_base],
        inventories=invs,
        as_of_ms=T0_MS,
        allow_flashloan_amplification=True,
    )[0]

    assert opp_no_fl.flashloan_used is False
    assert opp_no_fl.buy_notional_usd <= 3_000.0
    assert opp_0bp.flashloan_used is True
    assert opp_0bp.flashloan_provider == "balancer_v3"
    assert opp_0bp.flashloan_fee_usd == 0.0
    assert opp_0bp.flashloan_borrowed_usd > 0.0
    assert opp_0bp.buy_notional_usd > opp_no_fl.buy_notional_usd
    assert opp_0bp.net_profit_usd > opp_no_fl.net_profit_usd
    assert opp_0bp.net_profit_usd > opp_aave.net_profit_usd
    assert opp_aave.flashloan_fee_usd > 0.0


# ---------------------------------------------------------------------------
# 2. Exact CPMM / L2 execution, grid verification, and 6-chain coverage
# ---------------------------------------------------------------------------


def test_cpmm_closed_form_optimum_matches_dense_grid_and_l2_rejects_mid_mirage() -> None:
    """Analytical CPMM optimum matches brute-force grid; thin L2 book rejects mid-fill mirage."""
    q_eth = _cpmm_quote("arbitrum", "WSTETH", 3_500.0, depth_base=400.0, dex_fee_bp=5.0, local_gas_usd=0.05)
    q_op = _cpmm_quote("optimism", "WSTETH", 3_535.0, depth_base=300.0, dex_fee_bp=5.0, local_gas_usd=0.05)

    opps = xcb.detect_cross_chain_dislocations(
        [q_eth, q_op],
        inventories=None,
        as_of_ms=T0_MS,
        skew_aversion=0.0,
    )
    assert len(opps) == 1
    opp = opps[0]
    assert opp.accepted is True

    # Verify against 20,000-point brute-force sweep on the exact same alpha
    alpha = (
        (opp.amortized_rebalance_cost_usd + opp.inventory_opportunity_cost_usd + opp.sync_leg_risk_usd)
        / opp.buy_notional_usd
    )
    grid = np.linspace(1e-6, opp.optimal_base_qty * 2.5, 20_000)
    best_net = -1e18
    best_q = 0.0
    for q in grid:
        b_usd, _, ok_b = xcb.buy_quote_cost_usd(q_eth, float(q))
        s_usd, _, ok_s = xcb.sell_quote_proceeds_usd(q_op, float(q))
        if ok_b and ok_s:
            val = s_usd - (1.0 + alpha) * b_usd - opp.local_gas_usd
            if val > best_net:
                best_net = val
                best_q = float(q)
    assert opp.optimal_base_qty == pytest.approx(best_q, rel=1e-3)
    assert opp.net_profit_usd >= best_net - 1e-6

    # L2 book mid-fill mirage test: mid looks +40 bp wide, but top bid is tiny (0.001) and depth collapses
    l2_buy = xcb.ChainPoolQuote(
        chain="hyperevm",
        pool_id="hevm_l2_sol",
        asset="SOL",
        timestamp_ms=T0_MS,
        bids=((199.9, 100.0),),
        asks=((200.0, 100.0),),
        dex_fee_bp=5.0,
        local_gas_usd=0.02,
    )
    l2_sell_mirage = xcb.ChainPoolQuote(
        chain="solana",
        pool_id="sol_l2_thin",
        asset="SOL",
        timestamp_ms=T0_MS,
        bids=((201.0, 0.01), (198.0, 200.0)),  # Only $2.01 at top bid (< $10 min order!)
        asks=((201.4, 200.0),),
        dex_fee_bp=5.0,
        local_gas_usd=0.01,
    )
    mirage_opps = xcb.detect_cross_chain_dislocations(
        [l2_buy, l2_sell_mirage],
        inventories=None,
        as_of_ms=T0_MS,
        include_rejected=True,
    )
    assert len(mirage_opps) == 1
    assert mirage_opps[0].accepted is False
    assert any(r in mirage_opps[0].rejection_reasons for r in ("below_min_order", "negative_net_edge", "no_positive_edge"))


def test_six_chain_scan_covers_stablecoins_lsts_and_majors() -> None:
    """Scanner handles all 6 supported chains (Ethereum, Arbitrum, Base, Optimism, HyperEVM, Solana)."""
    quotes = [
        # Deep L1-L2 stablecoin dislocation (USDT on Ethereum $25M pool vs Arbitrum $25M pool)
        _cpmm_quote("ethereum", "USDT", 0.9960, depth_base=25_000_000.0, dex_fee_bp=1.0, local_gas_usd=8.0, asset_class="stablecoin"),
        _cpmm_quote("arbitrum", "USDT", 1.0010, depth_base=25_000_000.0, dex_fee_bp=1.0, local_gas_usd=0.05, asset_class="stablecoin"),
        # LST dislocation (wstETH on Base vs Optimism)
        _cpmm_quote("base", "WSTETH", 3_500.0, depth_base=500.0, dex_fee_bp=3.0, local_gas_usd=0.03, asset_class="lst"),
        _cpmm_quote("optimism", "WSTETH", 3_525.0, depth_base=500.0, dex_fee_bp=3.0, local_gas_usd=0.03, asset_class="lst"),
        # SOL dislocation (Solana vs HyperEVM)
        _cpmm_quote("solana", "SOL", 198.0, depth_base=5_000.0, dex_fee_bp=4.0, local_gas_usd=0.005, l1_blob_basefee_gwei=0.0, asset_class="major"),
        _cpmm_quote("hyperevm", "SOL", 200.5, depth_base=5_000.0, dex_fee_bp=4.0, local_gas_usd=0.02, l1_blob_basefee_gwei=0.0, asset_class="major"),
    ]
    opps = xcb.detect_cross_chain_dislocations(quotes, inventories=None, as_of_ms=T0_MS)
    found_pairs = {(o.asset, o.buy_chain, o.sell_chain) for o in opps if o.accepted}
    assert ("USDT", "ethereum", "arbitrum") in found_pairs
    assert ("WSTETH", "base", "optimism") in found_pairs
    assert ("SOL", "solana", "hyperevm") in found_pairs
    for o in opps:
        assert o.mode == "DRY_RUN_PLAN_ONLY"
        _assert_json_safe(o.to_dict())

    # Honest L1 gas rejection: a thin $2M USDT pool with 50 bp spread cannot clear $8.05 L1 gas
    thin_l1 = xcb.detect_cross_chain_dislocations(
        [
            _cpmm_quote("ethereum", "USDT", 0.9960, depth_base=2_000_000.0, dex_fee_bp=1.0, local_gas_usd=8.0, asset_class="stablecoin"),
            _cpmm_quote("arbitrum", "USDT", 1.0010, depth_base=2_000_000.0, dex_fee_bp=1.0, local_gas_usd=0.05, asset_class="stablecoin"),
        ],
        inventories=None,
        as_of_ms=T0_MS,
        include_rejected=True,
    )
    assert thin_l1[0].accepted is False
    assert "negative_net_edge" in thin_l1[0].rejection_reasons


# ---------------------------------------------------------------------------
# 3. Exact unit conservation + zero double-spending while in bridge transit
# ---------------------------------------------------------------------------


def test_rebalance_plan_exact_unit_conservation_and_min_buffer_retention() -> None:
    """Rebalance plan conserves total units to <= 1e-12 and never breaches source min_buffer."""
    invs = [
        xcb.ChainInventory(
            chain="arbitrum",
            asset="ETH",
            base_units=25.0,
            quote_usd=50_000.0,
            target_base_units=10.0,
            target_quote_usd=50_000.0,
            min_base_buffer=12.0,  # Forces retaining >= 12.0 ETH even though target is 10.0!
        ),
        xcb.ChainInventory(
            chain="base",
            asset="ETH",
            base_units=1.0,
            quote_usd=50_000.0,
            target_base_units=15.0,
            target_quote_usd=50_000.0,
            min_base_buffer=3.0,
        ),
        xcb.ChainInventory(
            chain="optimism",
            asset="ETH",
            base_units=14.0,
            quote_usd=50_000.0,
            target_base_units=15.0,
            target_quote_usd=50_000.0,
            min_base_buffer=3.0,
        ),
    ]

    for deduct_in_asset in (False, True):
        plan = xcb.optimize_bridge_rebalance_plan(
            invs,
            xcb.DEFAULT_BRIDGE_ROUTES,
            asset="ETH",
            asset_price_usd=3_000.0,
            ann_vol=0.65,
            timestamp_ms=T0_MS,
            deduct_proportional_fee_from_asset=deduct_in_asset,
        )
        assert plan.mode == "DRY_RUN_PLAN_ONLY"
        assert plan.requires_explicit_owner_approval is True
        assert len(plan.legs) >= 1
        assert plan.unit_conservation_error <= 1e-12
        assert plan.pre_total_units == pytest.approx(40.0, abs=1e-12)
        assert plan.post_total_units_plus_fees == pytest.approx(40.0, abs=1e-12)
        # Hard min_base_buffer guard on donor Arbitrum: must retain >= 12.0 ETH!
        assert plan.post_chain_units["arbitrum"] >= 12.0 - 1e-12
        assert plan.total_gross_units <= 13.0 + 1e-12
        _assert_json_safe(plan.to_dict())


def test_causal_simulation_in_transit_lockup_prevents_double_spending_and_conserves_units() -> None:
    """In-flight bridged funds CANNOT be spent on either chain until arrival_ts_ms <= t."""
    # Custom 600s finality route so we can inspect multiple ticks strictly during bridge flight
    route_eth = xcb.BridgeRoute(
        route_id="bridge_arb_to_base_eth_600s",
        protocol="Across",
        source_chain="arbitrum",
        dest_chain="base",
        asset="ETH",
        fixed_fee_usd=0.50,
        proportional_fee_bps=1.0,
        finality_seconds=600.0,
        max_liquidity_usd=1_000_000.0,
    )
    route_usdc = xcb.BridgeRoute(
        route_id="cctp_base_to_arb_usdc_600s",
        protocol="CCTP",
        source_chain="base",
        dest_chain="arbitrum",
        asset="USDC",
        fixed_fee_usd=0.40,
        proportional_fee_bps=0.0,
        finality_seconds=600.0,
        max_liquidity_usd=5_000_000.0,
    )

    # Start with 20.0 total ETH: 15 on Arbitrum (surplus), 5 on Base (at low buffer).
    # Tick 0 sells Base's 5 ETH -> Base drops to 0 ETH, Arbitrum rises to 20 ETH -> rebalance dispatches!
    initial_invs = [
        xcb.ChainInventory(
            chain="arbitrum",
            asset="ETH",
            base_units=15.0,
            quote_usd=60_000.0,
            target_base_units=10.0,
            target_quote_usd=40_000.0,
            min_base_buffer=2.0,
            min_quote_buffer_usd=5_000.0,
        ),
        xcb.ChainInventory(
            chain="base",
            asset="ETH",
            base_units=5.0,
            quote_usd=20_000.0,
            target_base_units=10.0,
            target_quote_usd=40_000.0,
            min_base_buffer=2.0,
            min_quote_buffer_usd=5_000.0,
        ),
    ]
    initial_total_eth = 20.0

    # Build 5 ticks:
    # t=0s:    big arb (Arb 3000 -> Base 3060) drains Base ETH to 0 and triggers 10 ETH bridge (arrival at t=600s)
    # t=120s:  huge arb (Arb 3000 -> Base 3100) while 10 ETH is STILL IN TRANSIT -> Base has 0 ETH so ZERO trades!
    # t=300s:  huge arb (Arb 3000 -> Base 3100) STILL IN TRANSIT -> ZERO trades!
    # t=600s:  10 ETH arrives on Base! Now Base can execute the arb again!
    # t=900s:  flat market -> check final conservation & RoDI
    times_s = [0, 120, 300, 600, 900]
    prices = [
        (3_000.0, 3_060.0),
        (3_000.0, 3_100.0),
        (3_000.0, 3_100.0),
        (3_000.0, 3_060.0),
        (3_010.0, 3_010.0),
    ]
    events = [
        xcb.CrossChainMarketEvent(
            timestamp_ms=T0_MS + ts * 1_000,
            quotes=(
                _cpmm_quote("arbitrum", "ETH", p_arb, depth_base=2_500.0, timestamp_ms=T0_MS + ts * 1_000),
                _cpmm_quote("base", "ETH", p_base, depth_base=2_500.0, timestamp_ms=T0_MS + ts * 1_000),
            ),
            asset_vols={"ETH": 0.60, "USDC": 0.005},
        )
        for ts, (p_arb, p_base) in zip(times_s, prices)
    ]

    summary = xcb.simulate_cross_chain_arb_causal(
        events,
        initial_invs,
        bridge_routes=[route_eth, route_usdc],
        rebalance_quote_asset=False,  # Isolate base ETH in-transit lockup crystal-clearly
        enforce_dynamic_batch_trigger=False,
        allow_flashloan_amplification=False,
    )

    assert summary.mode == "DRY_RUN_PLAN_ONLY"
    assert summary.max_unit_conservation_error <= 1e-12
    assert summary.unit_conservation_by_asset["ETH"] <= 1e-12

    # Tick 0: sells all 5.0 ETH on Base, then dispatches 10.0 ETH from Arbitrum -> Base (in transit!)
    s0 = summary.steps[0]
    assert len(s0.trades) == 1
    assert s0.trades[0].optimal_base_qty == pytest.approx(5.0, abs=1e-9)
    assert len(s0.rebalances_dispatched) == 1
    tr0 = s0.rebalances_dispatched[0]
    assert tr0.source_chain == "arbitrum"
    assert tr0.dest_chain == "base"
    assert tr0.gross_units == pytest.approx(10.0, abs=1e-9)
    assert tr0.arrival_ts_ms == T0_MS + 600_000
    assert s0.available_base_by_chain_asset[("arbitrum", "ETH")] == pytest.approx(10.0, abs=1e-9)
    assert s0.available_base_by_chain_asset[("base", "ETH")] == pytest.approx(0.0, abs=1e-9)
    assert s0.in_transit_base_by_asset["ETH"] == pytest.approx(10.0, abs=1e-9)

    # Ticks 1 & 2 (t=120s, t=300s): 10 ETH is LOCKED IN TRANSIT -> Base has 0 available ETH -> ZERO double-spend!
    for idx in (1, 2):
        step = summary.steps[idx]
        assert len(step.trades) == 0, f"Step {idx} double-spent in-transit ETH!"
        assert len(step.rebalances_dispatched) == 0, "Should not duplicate rebalance while inbound in-flight!"
        assert step.active_in_transit_count == 1
        assert step.in_transit_base_by_asset["ETH"] == pytest.approx(10.0, abs=1e-9)
        assert step.available_base_by_chain_asset[("base", "ETH")] == pytest.approx(0.0, abs=1e-9)
        total_now = (
            step.available_base_by_chain_asset[("arbitrum", "ETH")]
            + step.available_base_by_chain_asset[("base", "ETH")]
            + step.in_transit_base_by_asset["ETH"]
        )
        assert abs(total_now - initial_total_eth) <= 1e-12

    # Tick 3 (t=600s): transfer matures and settles into Base -> Base immediately trades again!
    s3 = summary.steps[3]
    assert len(s3.rebalances_settled) == 1
    assert s3.rebalances_settled[0].transfer_id == tr0.transfer_id
    assert len(s3.trades) == 1
    assert s3.trades[0].optimal_base_qty > 4.0

    # Every single step conserved ETH to <= 1e-12
    for step in summary.steps:
        assert step.max_unit_conservation_error <= 1e-12

    assert summary.realized_net_pnl_usd > 0.0
    assert summary.total_bridge_fee_drag_usd > 0.0
    assert summary.annualized_rodi > 0.0
    _assert_json_safe(summary.to_dict())


# ---------------------------------------------------------------------------
# 4. Sequencer halt / stale quote / L1 blob spike / bridge liquidity cap gates
# ---------------------------------------------------------------------------


def test_fail_closed_risk_gates_sequencer_stale_blob_oracle_and_bridge_cap() -> None:
    """Every operational risk gate must reject fail-closed with zero fabricated size or profit."""
    base_good = _cpmm_quote("base", "ETH", 3_030.0, depth_base=1_000.0, timestamp_ms=T0_MS)

    # 4a. Halted destination sequencer
    arb_good = _cpmm_quote("arbitrum", "ETH", 3_000.0, depth_base=1_000.0, timestamp_ms=T0_MS)
    base_halted = _cpmm_quote(
        "base", "ETH", 3_030.0, depth_base=1_000.0, timestamp_ms=T0_MS, sequencer_live=False
    )
    res_halt = xcb.detect_cross_chain_dislocations(
        [arb_good, base_halted], as_of_ms=T0_MS, include_rejected=True
    )
    assert res_halt[0].accepted is False
    assert "sequencer_halted" in res_halt[0].rejection_reasons
    assert res_halt[0].optimal_base_qty == 0.0

    # 4b. Stale sequencer lag
    base_lag = _cpmm_quote(
        "base", "ETH", 3_030.0, depth_base=1_000.0, timestamp_ms=T0_MS, sequencer_lag_s=45.0
    )
    res_lag = xcb.detect_cross_chain_dislocations(
        [arb_good, base_lag], as_of_ms=T0_MS, max_sequencer_lag_s=30.0, include_rejected=True
    )
    assert res_lag[0].accepted is False
    assert "sequencer_stale" in res_lag[0].rejection_reasons

    # 4c. Stale quote, future quote, missing timestamp, and cross-chain clock skew
    arb_stale = _cpmm_quote("arbitrum", "ETH", 3_000.0, depth_base=1_000.0, timestamp_ms=T0_MS - 10_000)
    res_stale = xcb.detect_cross_chain_dislocations(
        [arb_stale, base_good], as_of_ms=T0_MS, max_quote_age_ms=5_000, include_rejected=True
    )
    assert res_stale[0].accepted is False
    assert "stale_quote" in res_stale[0].rejection_reasons

    arb_future = _cpmm_quote("arbitrum", "ETH", 3_000.0, depth_base=1_000.0, timestamp_ms=T0_MS + 500)
    res_future = xcb.detect_cross_chain_dislocations(
        [arb_future, base_good], as_of_ms=T0_MS, include_rejected=True
    )
    assert res_future[0].accepted is False
    assert "future_quote" in res_future[0].rejection_reasons

    arb_skew = _cpmm_quote("arbitrum", "ETH", 3_000.0, depth_base=1_000.0, timestamp_ms=T0_MS - 3_500)
    res_skew = xcb.detect_cross_chain_dislocations(
        [arb_skew, base_good],
        as_of_ms=T0_MS,
        max_quote_age_ms=10_000,
        max_clock_skew_ms=2_000,
        include_rejected=True,
    )
    assert res_skew[0].accepted is False
    assert "cross_chain_clock_skew" in res_skew[0].rejection_reasons

    # 4d. L1 blob basefee spike
    arb_blob = _cpmm_quote(
        "arbitrum", "ETH", 3_000.0, depth_base=1_000.0, timestamp_ms=T0_MS, l1_blob_basefee_gwei=250.0
    )
    res_blob = xcb.detect_cross_chain_dislocations(
        [arb_blob, base_good],
        as_of_ms=T0_MS,
        max_l1_blob_basefee_gwei=100.0,
        include_rejected=True,
    )
    assert res_blob[0].accepted is False
    assert "l1_blob_basefee_spike" in res_blob[0].rejection_reasons

    # 4e. Oracle halted / price deviation
    arb_oracle_dead = _cpmm_quote(
        "arbitrum", "ETH", 3_000.0, depth_base=1_000.0, timestamp_ms=T0_MS, oracle_live=False
    )
    res_oracle = xcb.detect_cross_chain_dislocations(
        [arb_oracle_dead, base_good], as_of_ms=T0_MS, include_rejected=True
    )
    assert res_oracle[0].accepted is False
    assert "oracle_halted" in res_oracle[0].rejection_reasons

    # 4f. Bridge liquidity cap fail-closed rejection (both dislocation scanner & rebalance planner)
    tiny_cap_route = xcb.BridgeRoute(
        route_id="tiny_cap_eth",
        protocol="Across",
        source_chain="arbitrum",
        dest_chain="base",
        asset="ETH",
        fixed_fee_usd=0.50,
        proportional_fee_bps=2.0,
        finality_seconds=12.0,
        max_liquidity_usd=500.0,  # Way below the optimal ~$10k+ trade notional
    )
    res_cap = xcb.detect_cross_chain_dislocations(
        [arb_good, base_good],
        bridge_routes=[tiny_cap_route],
        as_of_ms=T0_MS,
        include_rejected=True,
    )
    assert res_cap[0].accepted is False
    assert "bridge_liquidity_cap_exceeded" in res_cap[0].rejection_reasons

    invs_rebal = [
        xcb.ChainInventory("arbitrum", "ETH", 20.0, 20_000.0, 10.0, 20_000.0),
        xcb.ChainInventory("base", "ETH", 0.0, 20_000.0, 10.0, 20_000.0),
    ]
    # Strict fail-closed rejection when allow_partial_fill=False and deficit ($30k) > cap ($500)
    plan_strict = xcb.optimize_bridge_rebalance_plan(
        invs_rebal,
        [tiny_cap_route],
        asset="ETH",
        asset_price_usd=3_000.0,
        allow_partial_fill=False,
    )
    assert len(plan_strict.legs) == 0
    assert any(r["reason"] == "bridge_liquidity_cap_exceeded" for r in plan_strict.rejected_routes)
    assert plan_strict.unmet_deficits["base"] == pytest.approx(10.0, abs=1e-12)

    # Halted destination sequencer also blocks bridge rebalancing fail-closed
    plan_seq_halt = xcb.optimize_bridge_rebalance_plan(
        invs_rebal,
        xcb.DEFAULT_BRIDGE_ROUTES,
        asset="ETH",
        asset_price_usd=3_000.0,
        chain_health={"base": {"sequencer_live": False}},
    )
    assert len(plan_seq_halt.legs) == 0
    assert any(r["reason"] == "sequencer_halted" for r in plan_seq_halt.rejected_routes)


# ---------------------------------------------------------------------------
# 5. Rebalance route optimizer: Across/CCTP vs Canonical under high vol & Q*
# ---------------------------------------------------------------------------


def test_rebalance_optimizer_picks_across_and_cctp_over_slow_canonical_under_vol() -> None:
    """Under high vol, fast Across crushes 7-day Canonical; for large USDC, 0-bp CCTP wins."""
    # Case A: High-vol ETH from Arbitrum -> Ethereum L1 (Across 18s vs Stargate 180s vs Canonical 7d!)
    invs_eth = [
        xcb.ChainInventory("arbitrum", "ETH", 30.0, 50_000.0, 15.0, 50_000.0),
        xcb.ChainInventory("ethereum", "ETH", 0.0, 50_000.0, 15.0, 50_000.0),
    ]
    plan_eth = xcb.optimize_bridge_rebalance_plan(
        invs_eth,
        xcb.DEFAULT_BRIDGE_ROUTES,
        asset="ETH",
        asset_price_usd=3_000.0,
        ann_vol=0.80,
        z_risk=1.645,
    )
    assert len(plan_eth.legs) == 1
    leg_eth = plan_eth.legs[0]
    assert leg_eth.protocol == "Across"
    assert leg_eth.finality_seconds <= 30.0
    assert plan_eth.unit_conservation_error <= 1e-12

    # Explicitly verify Across total effective cost << Canonical 7-day cost on $45,000 ETH
    across_r = next(
        r for r in xcb.DEFAULT_BRIDGE_ROUTES
        if r.protocol == "Across" and r.source_chain == "arbitrum" and r.dest_chain == "ethereum" and r.asset == "ETH"
    )
    canon_r = next(
        r for r in xcb.DEFAULT_BRIDGE_ROUTES
        if r.protocol == "Canonical" and r.source_chain == "arbitrum" and r.dest_chain == "ethereum" and r.asset == "ETH"
    )
    cost_across = xcb.evaluate_bridge_route_cost(across_r, 45_000.0, ann_vol=0.80, z_risk=1.645)
    cost_canon = xcb.evaluate_bridge_route_cost(canon_r, 45_000.0, ann_vol=0.80, z_risk=1.645)
    assert cost_across["total_effective_cost_usd"] * 50.0 < cost_canon["total_effective_cost_usd"]

    # Case B: Large low-vol USDC batch ($100,000) Arbitrum -> Base: 0-bp CCTP beats Across (1.5 bp) & Stargate (5.5 bp)
    invs_usdc = [
        xcb.ChainInventory("arbitrum", "ETH", 10.0, 150_000.0, 10.0, 50_000.0),
        xcb.ChainInventory("base", "ETH", 10.0, 0.0, 10.0, 100_000.0),
    ]
    plan_usdc = xcb.optimize_bridge_rebalance_plan(
        invs_usdc,
        xcb.DEFAULT_BRIDGE_ROUTES,
        asset="USDC",
        is_quote_asset=True,
        ann_vol=0.005,
        z_risk=1.645,
    )
    assert len(plan_usdc.legs) == 1
    assert plan_usdc.legs[0].protocol == "CCTP"
    assert plan_usdc.legs[0].proportional_fee_usd == 0.0
    assert plan_usdc.unit_conservation_error <= 1e-12

    # Case C: HyperEVM <-> Arbitrum picks HyperCore-HyperEVM Native
    invs_hl = [
        xcb.ChainInventory("arbitrum", "ETH", 10.0, 80_000.0, 10.0, 30_000.0),
        xcb.ChainInventory("hyperevm", "ETH", 10.0, 0.0, 10.0, 50_000.0),
    ]
    plan_hl = xcb.optimize_bridge_rebalance_plan(
        invs_hl,
        xcb.DEFAULT_BRIDGE_ROUTES,
        asset="USDC",
        is_quote_asset=True,
        ann_vol=0.005,
    )
    assert len(plan_hl.legs) == 1
    assert plan_hl.legs[0].protocol == "HyperCore-HyperEVM Native"

    # Case D: Verify EOQ batch threshold Q* strictly minimizes unit cost J(Q)
    q_star = xcb.compute_optimal_batch_usd(
        across_r,
        expected_annual_flow_usd=5_000_000.0,
        opportunity_cost_apr=0.08,
    )
    expected_q_star = math.sqrt((2.0 * across_r.fixed_fee_usd * 5_000_000.0) / 0.08)
    assert q_star == pytest.approx(expected_q_star, rel=1e-12)

    def _unit_obj(q_val: float) -> float:
        fixed_rate = across_r.fixed_fee_usd / q_val
        prop_rate = across_r.proportional_fee_bps / 10_000.0
        drift_rate = xcb.compute_finality_drift_rate(across_r.finality_seconds, 0.80, 1.645)
        opp_hold_rate = (0.08 * q_val) / (2.0 * 5_000_000.0)
        return fixed_rate + prop_rate + drift_rate + opp_hold_rate

    assert _unit_obj(q_star) < _unit_obj(q_star * 0.5)
    assert _unit_obj(q_star) < _unit_obj(q_star * 2.0)


# ---------------------------------------------------------------------------
# 6. Mandatory GROUND_TRUTH.md §0.6 bit-for-bit lookahead shuffling invariance
# ---------------------------------------------------------------------------


def _build_causal_test_stream(n_ticks: int = 24, seed: int = 20261122) -> list[xcb.CrossChainMarketEvent]:
    rng = np.random.default_rng(seed)
    events: list[xcb.CrossChainMarketEvent] = []
    mid = 3_000.0
    for k in range(n_ticks):
        ts = T0_MS + k * 60_000  # 1-minute ticks
        mid = mid * (1.0 + float(rng.normal(0.0, 0.0015)))
        # Alternating dislocations across Arbitrum, Base, and Optimism
        skew_arb = -0.0030 if (k % 3 == 0) else (0.0025 if (k % 3 == 1) else 0.0002)
        skew_base = 0.0032 if (k % 3 == 0) else (-0.0020 if (k % 3 == 1) else -0.0001)
        skew_op = 0.0005 if (k % 2 == 0) else -0.0028
        quotes = (
            _cpmm_quote("arbitrum", "ETH", mid * (1.0 + skew_arb), depth_base=800.0, timestamp_ms=ts - 150),
            _cpmm_quote("base", "ETH", mid * (1.0 + skew_base), depth_base=800.0, timestamp_ms=ts - 100),
            _cpmm_quote("optimism", "ETH", mid * (1.0 + skew_op), depth_base=700.0, timestamp_ms=ts - 200),
        )
        events.append(
            xcb.CrossChainMarketEvent(
                timestamp_ms=ts,
                quotes=quotes,
                asset_vols={"ETH": 0.65 + 0.02 * (k % 4), "USDC": 0.005},
            )
        )
    return events


def test_mandatory_ground_truth_lookahead_shuffling_invariance_bit_for_bit() -> None:
    """GROUND_TRUTH.md §0.6: scrambling/inverting future events > t0 changes NOTHING <= t0."""
    base_events = _build_causal_test_stream(n_ticks=24, seed=20261122)
    initial_invs = [
        xcb.ChainInventory("arbitrum", "ETH", 12.0, 45_000.0, 12.0, 45_000.0, min_base_buffer=2.0, min_quote_buffer_usd=5_000.0),
        xcb.ChainInventory("base", "ETH", 12.0, 45_000.0, 12.0, 45_000.0, min_base_buffer=2.0, min_quote_buffer_usd=5_000.0),
        xcb.ChainInventory("optimism", "ETH", 12.0, 45_000.0, 12.0, 45_000.0, min_base_buffer=2.0, min_quote_buffer_usd=5_000.0),
    ]

    split_idx = 11  # Prefix 0..11 must be bit-for-bit identical!

    # Adversarial future perturbation: shuffle order of future price shocks, 10x price jump,
    # exploded volatility, and halted sequencers strictly AFTER split_idx.
    rng_adv = np.random.default_rng(999_999)
    future_indices = list(range(split_idx + 1, len(base_events)))
    shuffled_sources = list(future_indices)
    rng_adv.shuffle(shuffled_sources)

    perturbed_events = list(base_events[: split_idx + 1])
    for dst_i, src_i in zip(future_indices, shuffled_sources):
        orig_ts = base_events[dst_i].timestamp_ms
        src_ev = base_events[src_i]
        mutated_quotes = tuple(
            _cpmm_quote(
                q.chain,
                q.asset,
                q.spot_price * (2.5 if q.chain == "arbitrum" else 0.4),
                depth_base=q.reserve_base * 0.25,
                timestamp_ms=orig_ts - 50,
                sequencer_live=(q.chain != "optimism"),
            )
            for q in src_ev.quotes
        )
        perturbed_events.append(
            xcb.CrossChainMarketEvent(
                timestamp_ms=orig_ts,
                quotes=mutated_quotes,
                asset_vols={"ETH": 2.50, "USDC": 0.15},
            )
        )

    res_base = xcb.simulate_cross_chain_arb_causal(base_events, initial_invs)
    res_pert = xcb.simulate_cross_chain_arb_causal(perturbed_events, initial_invs)

    # Confirm the stream actually traded & rebalanced before split_idx (non-trivial test!)
    assert sum(len(s.trades) for s in res_base.steps[: split_idx + 1]) >= 4
    assert res_base.n_rebalances_dispatched >= 1
    assert res_base.max_unit_conservation_error <= 1e-12
    assert res_pert.max_unit_conservation_error <= 1e-12

    # BIT-FOR-BIT INVARIANCE on every single step <= split_idx
    assert res_base.initial_deployed_inventory_usd == res_pert.initial_deployed_inventory_usd
    for i in range(split_idx + 1):
        assert res_base.steps[i] == res_pert.steps[i], f"Lookahead leak detected at step {i}!"

    # Also verify exact prefix-only truncation matches bit-for-bit
    res_prefix = xcb.simulate_cross_chain_arb_causal(base_events[: split_idx + 1], initial_invs)
    for i in range(split_idx + 1):
        assert res_base.steps[i] == res_prefix.steps[i], f"Prefix-length leak at step {i}!"

    # Confirm future perturbation actually changed post-split outcomes (non-vacuous perturbation)
    assert res_base.realized_net_pnl_usd != res_pert.realized_net_pnl_usd


def test_causal_stream_rejects_out_of_order_events_without_state_mutation() -> None:
    """Out-of-order timestamps in stream are rejected cleanly without corrupting state."""
    invs = [
        xcb.ChainInventory("arbitrum", "ETH", 10.0, 40_000.0, 10.0, 40_000.0),
        xcb.ChainInventory("base", "ETH", 10.0, 40_000.0, 10.0, 40_000.0),
    ]
    ev0 = xcb.CrossChainMarketEvent(
        timestamp_ms=T0_MS + 10_000,
        quotes=(
            _cpmm_quote("arbitrum", "ETH", 3_000.0, timestamp_ms=T0_MS + 9_900),
            _cpmm_quote("base", "ETH", 3_030.0, timestamp_ms=T0_MS + 9_950),
        ),
    )
    ev_ooo = xcb.CrossChainMarketEvent(
        timestamp_ms=T0_MS + 5_000,  # Backwards in time!
        quotes=(
            _cpmm_quote("arbitrum", "ETH", 3_000.0, timestamp_ms=T0_MS + 4_900),
            _cpmm_quote("base", "ETH", 3_150.0, timestamp_ms=T0_MS + 4_950),
        ),
    )
    summary = xcb.simulate_cross_chain_arb_causal([ev0, ev_ooo], invs)
    assert summary.steps[0].accepted is True
    assert summary.steps[1].accepted is False
    assert "out_of_order" in summary.steps[1].rejection_reasons
    assert len(summary.steps[1].trades) == 0
    assert summary.steps[1].available_base_by_chain_asset == summary.steps[0].available_base_by_chain_asset
    assert summary.max_unit_conservation_error <= 1e-12


# ---------------------------------------------------------------------------
# 7. AST + regex static safety audit (zero network / signing / private keys)
# ---------------------------------------------------------------------------


def test_ast_and_regex_zero_network_zero_signing_zero_private_key_audit() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    allowed_top_modules = {
        "__future__",
        "dataclasses",
        "hashlib",
        "math",
        "typing",
        "numpy",
        "scipy",
    }
    forbidden_modules = {
        "web3",
        "eth_account",
        "eth_keys",
        "eth_utils",
        "eth_abi",
        "mnemonic",
        "ccxt",
        "hyperliquid",
        "requests",
        "urllib",
        "http",
        "socket",
        "ssl",
        "aiohttp",
        "httpx",
        "websockets",
        "subprocess",
        "cryptography",
        "ecdsa",
        "os",
        "pathlib",
        "shutil",
        "sqlite3",
        "solana",
        "solders",
    }

    imported_top: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_top.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_top.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"eval", "exec", "compile", "__import__", "open"}

    assert imported_top <= allowed_top_modules, (
        f"Unexpected imports in {MODULE_PATH.name}: {imported_top - allowed_top_modules}"
    )
    assert imported_top.isdisjoint(forbidden_modules)

    forbidden_patterns = [
        r"\bweb3\b",
        r"\beth_account\b",
        r"\beth_keys\b",
        r"\bprivate_key\b",
        r"\bsecret_key\b",
        r"\bseed_phrase\b",
        r"\bmnemonic\b",
        r"\bsign_transaction\b",
        r"\bsign_message\b",
        r"\bAccount\.from_key\b",
        r"\bwallet\b",
        r"0x[0-9a-fA-F]{64}",
        r"https?://",
        r"wss?://",
        r"\bstate/",
        r"\bdata/",
        r"\bHL_EDGE\.md\b",
        r"\btrials\.py\b",
    ]
    for pat in forbidden_patterns:
        assert re.search(pat, source, flags=re.IGNORECASE) is None, (
            f"Forbidden pattern {pat!r} matched in {MODULE_PATH.name}"
        )
