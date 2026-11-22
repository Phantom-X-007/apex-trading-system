"""Offline deterministic verification suite for apex/strategies/intent_rfq_solver.py.

Covers:
  1. Protocol profiles (`DUTCH_PROTOCOL_PROFILES`, `BRIDGE_PROTOCOL_PROFILES`) & JSON safety.
  2. Exact Dutch-auction piecewise-linear decay curve bounds (`t < t_start`, `t_start`,
     interior, `t_end`, `t > t_end`, instant zero-duration RFQ) for `user_sell` & `user_buy`.
  3. Optimal fill time `t*` shifts monotonically earlier as solver competition `lambda`
     increases, matching closed-form analytical optimum `t_be + 1/sqrt(lambda * m)` on fine
     grids, plus builder tip, toxicity pad, expiry, and stale-book gates.
  4. Strict finite-depth L2 hedge walk (NEVER mid!): multi-level slippage degrades VWAP
     strictly relative to mid/top-of-book, rejects illusory mid-profitable trades, and refuses
     insufficient depth with zero hallucinated fills.
  5. Cross-chain bridge fast-fill (`score_bridge_fast_fill`): exact USD profit & annualized
     working-capital ROE after financing, gas, canonical rebalance, and reorg risk haircut;
     monotone shrinkage with longer `repay_hours` & higher `cost_of_capital_apr`; exact
     `breakeven_repay_hours` acceptance flip.
  6. Causal RFQ toxicity classifier (`classify_rfq_toxicity_causal`): blocks toxic negative-
     markout originators (`reject=True`), widens moderately adverse/vol-burst flow in
     `[0, 50]` bp, quotes tight on benign retail flow, and strictly ignores future records
     (`fill_ts_s > current_ts_s` or `markout_ts_s > current_ts_s`).
  7. MANDATORY GROUND_TRUTH.md §0.6 / §6.5 lookahead shuffling test on
     `simulate_solver_stream_causal`: decisions `<= t0` are bit-for-bit identical under
     arbitrary future event scrambling, while future decisions `> t0` change.
  8. Causal working-capital & inventory cap enforcement with timed settlement release, plus
     delayed 30s markout reveal preventing intra-horizon leakage.
  9. Strict JSON safety (`allow_nan=False`) and static AST zero-network/signing/I/O audit.
"""
from __future__ import annotations

import ast
import copy
import json
import math
from pathlib import Path
import re

import numpy as np
import pytest

from apex.strategies.intent_rfq_solver import (
    ACTION_ACCEPT_BRIDGE_FAST_FILL,
    ACTION_FILL_DUTCH_AUCTION,
    ACTION_REJECT_CAPITAL_CAP,
    ACTION_REJECT_INSUFFICIENT_DEPTH,
    ACTION_REJECT_TOXIC_FLOW,
    BRIDGE_PROTOCOL_PROFILES,
    BridgeFillScore,
    BridgeIntent,
    DUTCH_PROTOCOL_PROFILES,
    DutchAuctionIntent,
    DutchAuctionPlan,
    FLOW_TIER_RETAIL_BENIGN,
    FLOW_TIER_TOXIC_REJECT,
    L2Book,
    OriginatorFillRecord,
    SolverDecision,
    SolverStreamConfig,
    ToxicityScore,
    classify_rfq_toxicity_causal,
    optimize_dutch_auction_fill,
    price_dutch_auction_curve,
    score_bridge_fast_fill,
    simulate_solver_stream_causal,
    walk_l2_book,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "apex" / "strategies" / "intent_rfq_solver.py"


def _make_eth_l2_book(
    mid: float = 3_000.0,
    half_spread: float = 0.50,
    level_step: float = 0.50,
    level_sz: float = 20.0,
    n_levels: int = 8,
    ts_s: float | None = 1_000.0,
) -> L2Book:
    bids = tuple((mid - half_spread - i * level_step, level_sz) for i in range(n_levels))
    asks = tuple((mid + half_spread + i * level_step, level_sz) for i in range(n_levels))
    return L2Book(bids=bids, asks=asks, venue="hyperliquid", timestamp_s=ts_s)


def _make_dutch_sell_intent(
    intent_id: str = "ux_1",
    *,
    size_base: float = 10.0,
    start_price: float = 3_006.0,
    end_price: float = 2_982.0,
    start_ts_s: float = 1_000.0,
    end_ts_s: float = 1_060.0,
    originator: str = "retail_alice",
    protocol: str = "uniswapx_arb",
    chain: str = "arbitrum",
) -> DutchAuctionIntent:
    return DutchAuctionIntent(
        intent_id=intent_id,
        protocol=protocol,
        chain=chain,
        symbol="ETH",
        side="user_sell",
        size_base=size_base,
        start_price=start_price,
        end_price=end_price,
        start_ts_s=start_ts_s,
        end_ts_s=end_ts_s,
        originator=originator,
    )


def _make_bridge_intent(
    intent_id: str = "br_1",
    *,
    amount_usd: float = 50_000.0,
    relayer_fee_bp: float = 12.0,
    repay_hours: float = 2.0,
    dest_gas_usd: float = 0.15,
    rebalance_cost_bp: float = 1.5,
    reorg_risk_bp: float = 0.5,
    protocol: str = "across",
    source_chain: str = "ethereum",
    dest_chain: str = "arbitrum",
    asset: str = "USDC",
    created_ts_s: float = 1_000.0,
) -> BridgeIntent:
    return BridgeIntent(
        intent_id=intent_id,
        protocol=protocol,
        source_chain=source_chain,
        dest_chain=dest_chain,
        asset=asset,
        amount_usd=amount_usd,
        relayer_fee_bp=relayer_fee_bp,
        repay_hours=repay_hours,
        dest_gas_usd=dest_gas_usd,
        rebalance_cost_bp=rebalance_cost_bp,
        reorg_risk_bp=reorg_risk_bp,
        created_ts_s=created_ts_s,
    )


# ---------------------------------------------------------------------------
# 1. Protocol profiles & baseline metadata
# ---------------------------------------------------------------------------


def test_protocol_profiles_json_safe_and_consistent():
    assert {"uniswapx_eth", "uniswapx_arb", "1inch_fusion_eth", "cow_protocol_eth"} <= set(
        DUTCH_PROTOCOL_PROFILES.keys()
    )
    assert {"across_arb", "across_base", "across_hyperevm", "relay_base", "cctp_arb"} <= set(
        BRIDGE_PROTOCOL_PROFILES.keys()
    )
    for prof in DUTCH_PROTOCOL_PROFILES.values():
        assert prof.block_time_s > 0.0
        assert prof.avg_gas_usd >= 0.0
        assert prof.default_competition_lambda >= 0.0
        json.dumps(prof.to_dict(), allow_nan=False)
    for prof in BRIDGE_PROTOCOL_PROFILES.values():
        assert prof.typical_repay_hours > 0.0
        assert 5.0 <= prof.typical_relayer_fee_bp <= 25.0
        json.dumps(prof.to_dict(), allow_nan=False)


# ---------------------------------------------------------------------------
# 2. Exact Dutch-auction piecewise-linear decay curve bounds
# ---------------------------------------------------------------------------


def test_dutch_auction_curve_exact_bounds_both_sides():
    # User sells ETH: price decays downward from 3010 to 2980 over [1000, 1060]
    sell_intent = _make_dutch_sell_intent(
        start_price=3_010.0, end_price=2_980.0, start_ts_s=1_000.0, end_ts_s=1_060.0
    )
    assert price_dutch_auction_curve(sell_intent, 950.0) == pytest.approx(3_010.0, rel=1e-12)
    assert price_dutch_auction_curve(sell_intent, 1_000.0) == pytest.approx(3_010.0, rel=1e-12)
    assert price_dutch_auction_curve(sell_intent, 1_015.0) == pytest.approx(3_002.5, rel=1e-12)
    assert price_dutch_auction_curve(sell_intent, 1_030.0) == pytest.approx(2_995.0, rel=1e-12)
    assert price_dutch_auction_curve(sell_intent, 1_060.0) == pytest.approx(2_980.0, rel=1e-12)
    assert price_dutch_auction_curve(sell_intent, 1_200.0) == pytest.approx(2_980.0, rel=1e-12)

    # User buys ETH: user willingness to pay rises from 2990 to 3020 over [1000, 1060]
    buy_intent = DutchAuctionIntent(
        intent_id="ux_buy",
        protocol="1inch_fusion_arb",
        symbol="ETH",
        side="user_buy",
        size_base=5.0,
        start_price=2_990.0,
        end_price=3_020.0,
        start_ts_s=1_000.0,
        end_ts_s=1_060.0,
    )
    assert price_dutch_auction_curve(buy_intent, 900.0) == pytest.approx(2_990.0, rel=1e-12)
    assert price_dutch_auction_curve(buy_intent, 1_000.0) == pytest.approx(2_990.0, rel=1e-12)
    assert price_dutch_auction_curve(buy_intent, 1_030.0) == pytest.approx(3_005.0, rel=1e-12)
    assert price_dutch_auction_curve(buy_intent, 1_060.0) == pytest.approx(3_020.0, rel=1e-12)
    assert price_dutch_auction_curve(buy_intent, 1_100.0) == pytest.approx(3_020.0, rel=1e-12)

    # Zero-duration instant RFQ (start_ts_s == end_ts_s)
    instant = _make_dutch_sell_intent(
        start_price=3_000.0, end_price=2_995.0, start_ts_s=500.0, end_ts_s=500.0
    )
    assert price_dutch_auction_curve(instant, 499.0) == pytest.approx(3_000.0)
    assert price_dutch_auction_curve(instant, 500.0) == pytest.approx(2_995.0)
    assert price_dutch_auction_curve(instant, 505.0) == pytest.approx(2_995.0)

    # Inverted price direction rejected
    with pytest.raises(ValueError):
        DutchAuctionIntent(
            intent_id="bad_sell",
            protocol="uniswapx_arb",
            symbol="ETH",
            side="user_sell",
            size_base=1.0,
            start_price=2_980.0,
            end_price=3_010.0,
            start_ts_s=0.0,
            end_ts_s=60.0,
        )
    with pytest.raises(ValueError):
        DutchAuctionIntent(
            intent_id="bad_buy",
            protocol="uniswapx_arb",
            symbol="ETH",
            side="user_buy",
            size_base=1.0,
            start_price=3_010.0,
            end_price=2_980.0,
            start_ts_s=0.0,
            end_ts_s=60.0,
        )


# ---------------------------------------------------------------------------
# 3. Optimal Dutch-auction fill time shifts earlier with higher competition lambda
# ---------------------------------------------------------------------------


def test_optimal_fill_time_shifts_earlier_as_competition_lambda_increases():
    # Deep ETH book near $3,000; user sells 10 ETH decaying from $3,005 -> $2,975 over 60s
    book = _make_eth_l2_book(mid=3_000.0, half_spread=0.50, level_step=0.50, level_sz=50.0)
    intent = _make_dutch_sell_intent(
        size_base=10.0,
        start_price=3_005.0,
        end_price=2_975.0,
        start_ts_s=1_000.0,
        end_ts_s=1_060.0,
    )

    lambdas = [0.0, 0.005, 0.02, 0.08, 0.25, 1.0]
    plans = [
        optimize_dutch_auction_fill(
            intent,
            book,
            hedge_fee_bp=4.5,
            gas_usd=0.80,
            competition_lambda=lam,
            toxicity_pad_bp=0.0,
            block_time_s=0.25,
        )
        for lam in lambdas
    ]

    for p in plans:
        assert isinstance(p, DutchAuctionPlan)
        assert p.should_fill is True
        assert p.fully_hedged is True
        assert 0.0 < p.win_probability <= 1.0
        assert p.expected_net_profit_usd == pytest.approx(
            p.win_probability * p.net_edge_usd, rel=1e-12
        )
        assert p.expected_net_profit_usd > 0.0

    # Zero competition waits all the way to auction end (t_end = 1060.0) with P_win == 1.0
    assert plans[0].optimal_fill_ts_s == pytest.approx(1_060.0, abs=1e-9)
    assert plans[0].win_probability == pytest.approx(1.0, rel=1e-12)

    # Optimal trigger time t* shifts strictly earlier as lambda increases!
    opt_times = [p.optimal_fill_ts_s for p in plans]
    for earlier_lam_t, higher_lam_t in zip(opt_times[:-1], opt_times[1:]):
        assert higher_lam_t < earlier_lam_t

    # Verify agreement with exact closed-form interior benchmark t_be + 1/sqrt(lambda * m)
    # and universal interior survival probability P_win(t*) = exp(-0.5) ≈ 0.60653
    interior = plans[3]  # lambda = 0.08
    assert interior.analytical_optimal_ts_s is not None
    assert abs(interior.optimal_fill_ts_s - interior.analytical_optimal_ts_s) <= 0.25 + 1e-9
    assert interior.win_probability == pytest.approx(math.exp(-0.5), abs=0.03)

    # Higher competition also strictly reduces solver's expected net USD profit
    evs = [p.expected_net_profit_usd for p in plans]
    for ev_low_comp, ev_high_comp in zip(evs[:-1], evs[1:]):
        assert ev_high_comp < ev_low_comp


def test_dutch_auction_user_buy_symmetry_and_cost_sensitivity():
    book = _make_eth_l2_book(mid=3_000.0, half_spread=0.50, level_step=0.50, level_sz=50.0)
    buy_intent = DutchAuctionIntent(
        intent_id="cow_buy_1",
        protocol="cow_protocol_eth",
        symbol="ETH",
        side="user_buy",
        size_base=10.0,
        start_price=2_995.0,
        end_price=3_025.0,
        start_ts_s=2_000.0,
        end_ts_s=2_060.0,
    )
    p_clean = optimize_dutch_auction_fill(
        buy_intent,
        book,
        hedge_fee_bp=4.5,
        gas_usd=0.80,
        competition_lambda=0.08,
        toxicity_pad_bp=0.0,
        block_time_s=0.5,
    )
    p_padded = optimize_dutch_auction_fill(
        buy_intent,
        book,
        hedge_fee_bp=4.5,
        gas_usd=0.80,
        competition_lambda=0.08,
        toxicity_pad_bp=15.0,
        block_time_s=0.5,
    )
    p_tipped = optimize_dutch_auction_fill(
        buy_intent,
        book,
        hedge_fee_bp=4.5,
        gas_usd=0.80,
        competition_lambda=0.08,
        toxicity_pad_bp=0.0,
        builder_tip_share=0.30,
        block_time_s=0.5,
    )
    assert p_clean.should_fill is True
    assert p_clean.hedge_vwap == pytest.approx(3_000.50, rel=1e-12)  # walked best ask, NOT mid
    assert p_padded.should_fill is True
    assert p_padded.expected_net_profit_usd < p_clean.expected_net_profit_usd
    assert p_padded.optimal_fill_ts_s > p_clean.optimal_fill_ts_s  # needs deeper decay to clear tox pad
    assert p_tipped.builder_tip_usd > 0.0
    assert p_tipped.expected_net_profit_usd < p_clean.expected_net_profit_usd

    # Expired auction and stale book are cleanly rejected
    p_expired = optimize_dutch_auction_fill(buy_intent, book, current_ts_s=2_065.0)
    assert p_expired.should_fill is False
    assert p_expired.reject_reason == "AUCTION_EXPIRED"

    stale_book = _make_eth_l2_book(ts_s=1_900.0)
    p_stale = optimize_dutch_auction_fill(
        buy_intent, stale_book, current_ts_s=2_000.0, max_book_age_s=30.0
    )
    assert p_stale.should_fill is False
    assert p_stale.reject_reason == "STALE_HEDGE_BOOK"


# ---------------------------------------------------------------------------
# 4. Finite-depth L2 hedge walk (NEVER mid!)
# ---------------------------------------------------------------------------


def test_finite_depth_l2_walk_never_uses_mid_and_rejects_thin_books():
    # Thin multi-level book: mid = 3000.0, best_bid = 2999.0 (2 ETH),
    # level 2 = 2995.0 (3 ETH), level 3 = 2985.0 (5 ETH) -> total 10 ETH
    # Exact VWAP for selling 10 ETH = (2*2999 + 3*2995 + 5*2985) / 10 = 29908 / 10 = 2990.80
    thin_book = {
        "bids": [(2_985.0, 5.0), (2_999.0, 2.0), (2_995.0, 3.0)],  # intentionally unsorted!
        "asks": [(3_001.0, 2.0), (3_006.0, 8.0)],
        "venue": "hyperliquid",
    }
    walk = walk_l2_book(thin_book, "sell", 10.0)
    assert walk.fully_filled is True
    assert walk.levels_consumed == 3
    assert walk.mid_px == pytest.approx(3_000.0, rel=1e-12)
    assert walk.best_px == pytest.approx(2_999.0, rel=1e-12)
    assert walk.vwap == pytest.approx(2_990.80, rel=1e-12)
    assert walk.vwap < walk.best_px < walk.mid_px

    # Auction ends at $2,994.00:
    # A naive MID pricer would hallucinate ($3,000 - $2,994) * 10 = +$60 gross profit!
    # Walking finite L2 depth yields ($2,990.80 - $2,994) * 10 = -$32 gross -> MUST REJECT!
    trap_intent = _make_dutch_sell_intent(
        intent_id="mid_trap",
        size_base=10.0,
        start_price=2_999.0,
        end_price=2_994.0,
        start_ts_s=1_000.0,
        end_ts_s=1_030.0,
    )
    plan_trap = optimize_dutch_auction_fill(trap_intent, thin_book, hedge_fee_bp=4.5, gas_usd=0.80)
    assert plan_trap.fully_hedged is True
    assert plan_trap.hedge_vwap == pytest.approx(2_990.80, rel=1e-12)
    assert plan_trap.hedge_mid_px == pytest.approx(3_000.0, rel=1e-12)
    assert plan_trap.gross_edge_usd < 0.0
    assert plan_trap.net_edge_usd < 0.0
    assert plan_trap.should_fill is False
    assert plan_trap.reject_reason == "UNPROFITABLE_AFTER_COSTS"

    # Insufficient depth (15 ETH requested vs 10 ETH total bids) -> MUST REJECT with 0 fills
    oversized = _make_dutch_sell_intent(
        intent_id="too_big",
        size_base=15.0,
        start_price=2_990.0,
        end_price=2_950.0,
        start_ts_s=1_000.0,
        end_ts_s=1_030.0,
    )
    plan_depth = optimize_dutch_auction_fill(oversized, thin_book)
    assert plan_depth.fully_hedged is False
    assert plan_depth.should_fill is False
    assert plan_depth.reject_reason == "INSUFFICIENT_HEDGE_DEPTH"
    assert plan_depth.expected_net_profit_usd == 0.0

    # Crossed book raises ValueError
    with pytest.raises(ValueError):
        walk_l2_book({"bids": [(3_005.0, 5.0)], "asks": [(3_000.0, 5.0)]}, "sell", 1.0)


# ---------------------------------------------------------------------------
# 5. Cross-chain bridge fast-fill ROE & monotonicity invariants
# ---------------------------------------------------------------------------


def test_bridge_fast_fill_exact_accounting_and_monotonicity():
    # Exact hand-checked accounting on $50,000 Across Arbitrum fast fill
    intent = _make_bridge_intent(
        amount_usd=50_000.0,
        relayer_fee_bp=10.0,
        repay_hours=2.0,
        dest_gas_usd=0.15,
        rebalance_cost_bp=1.5,
        reorg_risk_bp=0.5,
    )
    score = score_bridge_fast_fill(intent, cost_of_capital_apr=0.08, min_ann_roe=0.18)
    assert isinstance(score, BridgeFillScore)

    expected_gross = 50_000.0 * 10.0 / 10_000.0  # $50.00
    expected_rebal = 50_000.0 * 1.5 / 10_000.0  # $7.50
    expected_reorg = 50_000.0 * 0.5 / 10_000.0  # $2.50
    expected_cap = 50_000.0 * 0.08 * (2.0 / 8_760.0)
    expected_op = expected_gross - 0.15 - expected_rebal - expected_reorg
    expected_net = expected_op - expected_cap
    expected_roe = (expected_net / (50_000.0 + 0.15)) * (8_760.0 / 2.0)

    assert score.gross_fee_usd == pytest.approx(expected_gross, rel=1e-12)
    assert score.rebalance_cost_usd == pytest.approx(expected_rebal, rel=1e-12)
    assert score.reorg_haircut_usd == pytest.approx(expected_reorg, rel=1e-12)
    assert score.capital_cost_usd == pytest.approx(expected_cap, rel=1e-12)
    assert score.net_profit_usd == pytest.approx(expected_net, rel=1e-12)
    assert score.annualized_roe == pytest.approx(expected_roe, rel=1e-12)
    assert score.accept is True
    assert score.reject_reason is None

    # Monotonicity wrt repay_hours: longer repay_hours strictly shrinks BOTH ROE and net USD profit
    repay_grid = [0.25, 0.5, 1.0, 2.0, 6.0, 24.0, 72.0, 168.0]
    scores_by_h = [
        score_bridge_fast_fill(
            _make_bridge_intent(repay_hours=h, relayer_fee_bp=10.0),
            cost_of_capital_apr=0.08,
            min_ann_roe=0.18,
        )
        for h in repay_grid
    ]
    for s_fast, s_slow in zip(scores_by_h[:-1], scores_by_h[1:]):
        assert s_slow.annualized_roe < s_fast.annualized_roe
        assert s_slow.net_profit_usd < s_fast.net_profit_usd

    # 7-day canonical optimistic rollup delay (168h) at 10 bp is unprofitable and rejected
    assert scores_by_h[-1].net_profit_usd < 0.0
    assert scores_by_h[-1].accept is False

    # Monotonicity wrt cost_of_capital_apr: higher cost of capital strictly shrinks ROE and net profit
    cap_grid = [0.0, 0.04, 0.08, 0.15, 0.30, 0.60]
    scores_by_r = [
        score_bridge_fast_fill(
            _make_bridge_intent(repay_hours=12.0, relayer_fee_bp=8.0),
            cost_of_capital_apr=r,
            min_ann_roe=0.18,
        )
        for r in cap_grid
    ]
    for s_low_r, s_high_r in zip(scores_by_r[:-1], scores_by_r[1:]):
        assert s_high_r.annualized_roe < s_low_r.annualized_roe
        assert s_high_r.net_profit_usd < s_low_r.net_profit_usd

    # Exact breakeven_repay_hours boundary verification
    be_h = score.breakeven_repay_hours
    assert be_h > 0.0
    s_just_below = score_bridge_fast_fill(
        _make_bridge_intent(repay_hours=be_h * 0.999, relayer_fee_bp=10.0),
        cost_of_capital_apr=0.08,
        min_ann_roe=0.18,
    )
    s_just_above = score_bridge_fast_fill(
        _make_bridge_intent(repay_hours=be_h * 1.001, relayer_fee_bp=10.0),
        cost_of_capital_apr=0.08,
        min_ann_roe=0.18,
    )
    assert s_just_below.accept is True
    assert s_just_above.accept is False
    assert s_just_above.reject_reason == "ROE_BELOW_HURDLE"


# ---------------------------------------------------------------------------
# 6. Causal RFQ toxicity classifier (retail tight vs toxic blocked + zero future peek)
# ---------------------------------------------------------------------------


def test_causal_rfq_toxicity_blocks_toxic_and_quotes_tight_on_retail():
    now_s = 10_000.0

    # Benign retail originator: positive 30s markouts, tiny size-to-depth, calm vol
    retail_hist = [
        OriginatorFillRecord(
            fill_ts_s=now_s - 600.0 + 100.0 * i,
            markout_30s_bp=2.5,
            originator="retail_wallet_a",
            size_to_depth=0.02,
            vol_burst_ratio=1.0,
        )
        for i in range(5)
    ]
    tox_retail = classify_rfq_toxicity_causal(
        retail_hist,
        current_ts_s=now_s,
        max_toxic_markout_bp=-8.0,
        order_size_to_depth=0.02,
        vol_burst_ratio=1.0,
    )
    assert isinstance(tox_retail, ToxicityScore)
    assert tox_retail.reject is False
    assert tox_retail.flow_tier == FLOW_TIER_RETAIL_BENIGN
    assert 0.0 <= tox_retail.toxicity_score < 0.10
    assert 0.0 <= tox_retail.recommended_spread_pad_bp < 5.0
    assert tox_retail.n_causal_fills == 5
    assert tox_retail.n_future_ignored == 0

    # Moderately adverse + vol burst flow: widens spread without necessarily rejecting
    mixed_hist = [
        {"fill_ts_s": now_s - 400.0 + 80.0 * i, "markout_30s_bp": -4.0, "size_to_depth": 0.15}
        for i in range(4)
    ]
    tox_mixed = classify_rfq_toxicity_causal(
        mixed_hist,
        current_ts_s=now_s,
        max_toxic_markout_bp=-8.0,
        order_size_to_depth=0.20,
        vol_burst_ratio=2.0,
    )
    assert tox_mixed.reject is False
    assert tox_retail.recommended_spread_pad_bp < tox_mixed.recommended_spread_pad_bp <= 50.0
    assert tox_retail.toxicity_score < tox_mixed.toxicity_score < 0.75

    # Toxic informed arbitrageur: persistent -14 bp adverse 30s markout -> MUST REJECT
    toxic_hist = [
        {"fill_ts_s": now_s - 300.0 + 50.0 * i, "markout_30s_bp": -14.0, "size_to_depth": 0.10}
        for i in range(5)
    ]
    tox_arb = classify_rfq_toxicity_causal(
        toxic_hist,
        current_ts_s=now_s,
        max_toxic_markout_bp=-8.0,
        order_size_to_depth=0.08,
        vol_burst_ratio=1.1,
    )
    assert tox_arb.reject is True
    assert tox_arb.flow_tier == FLOW_TIER_TOXIC_REJECT
    assert tox_arb.reject_reason == "TOXIC_ADVERSE_MARKOUT"
    assert 0.85 <= tox_arb.toxicity_score <= 1.0
    assert 40.0 <= tox_arb.recommended_spread_pad_bp <= 50.0

    # Strict causal boundary: adding future toxic fills (> current_ts_s) changes NOTHING!
    retail_plus_future_toxic = list(retail_hist) + [
        OriginatorFillRecord(
            fill_ts_s=now_s + 0.01,
            markout_30s_bp=-50.0,
            originator="retail_wallet_a",
            size_to_depth=0.95,
            vol_burst_ratio=5.0,
        ),
        OriginatorFillRecord(
            fill_ts_s=now_s + 120.0,
            markout_30s_bp=-80.0,
            originator="retail_wallet_a",
            size_to_depth=1.0,
            vol_burst_ratio=6.0,
        ),
    ]
    tox_retail_future = classify_rfq_toxicity_causal(
        retail_plus_future_toxic,
        current_ts_s=now_s,
        max_toxic_markout_bp=-8.0,
        order_size_to_depth=0.02,
        vol_burst_ratio=1.0,
    )
    assert tox_retail_future.n_causal_fills == 5
    assert tox_retail_future.n_future_ignored == 2
    assert tox_retail_future.toxicity_score == tox_retail.toxicity_score
    assert tox_retail_future.recommended_spread_pad_bp == tox_retail.recommended_spread_pad_bp
    assert tox_retail_future.reject == tox_retail.reject

    # Also verify markout_horizon_s excludes fills whose 30s markout has not yet arrived
    recent_unmatured = [
        {"fill_ts_s": now_s - 10.0, "markout_30s_bp": -40.0},
    ]
    tox_horizon = classify_rfq_toxicity_causal(
        recent_unmatured,
        current_ts_s=now_s,
        max_toxic_markout_bp=-8.0,
        markout_horizon_s=30.0,
    )
    assert tox_horizon.n_causal_fills == 0
    assert tox_horizon.n_future_ignored == 1
    assert tox_horizon.reject is False


# ---------------------------------------------------------------------------
# 7. MANDATORY Lookahead Shuffling Test (GROUND_TRUTH.md §0.6 / §6.5)
# ---------------------------------------------------------------------------


def _build_mixed_solver_stream(seed: int = 42, n_steps: int = 24) -> list[dict]:
    rng = np.random.default_rng(seed)
    events: list[dict] = []
    t = 10_000.0
    for i in range(n_steps):
        t += float(rng.choice([15.0, 25.0, 40.0, 120.0]))
        if i % 3 == 0:
            # Bridge fast-fill event
            fee_bp = float(rng.uniform(7.0, 22.0))
            repay_h = float(rng.choice([0.5, 1.5, 2.0, 4.0]))
            amt = float(rng.choice([25_000.0, 50_000.0, 75_000.0]))
            events.append(
                {
                    "event_type": "bridge_fast_fill",
                    "ts_s": t,
                    "intent": BridgeIntent(
                        intent_id=f"br_{i}",
                        protocol="across",
                        source_chain="ethereum",
                        dest_chain="arbitrum" if i % 2 == 0 else "hyperevm",
                        asset="USDC",
                        amount_usd=amt,
                        relayer_fee_bp=fee_bp,
                        repay_hours=repay_h,
                        dest_gas_usd=0.12,
                        rebalance_cost_bp=1.5,
                        reorg_risk_bp=0.5,
                        created_ts_s=t,
                    ),
                }
            )
        else:
            # Dutch-auction event with mix of retail and toxic originators
            orig = "toxic_mev_bot" if i % 4 == 1 else "retail_flow_user"
            mid = 3_000.0 + float(rng.uniform(-40.0, 40.0))
            book = _make_eth_l2_book(mid=mid, half_spread=0.50, level_step=0.50, level_sz=40.0, ts_s=t)
            is_sell = (i % 2 == 0)
            size_base = float(rng.choice([5.0, 8.0, 12.0]))
            if is_sell:
                intent = DutchAuctionIntent(
                    intent_id=f"ux_{i}",
                    protocol="uniswapx_arb",
                    chain="arbitrum",
                    symbol="ETH",
                    side="user_sell",
                    size_base=size_base,
                    start_price=mid + 4.0,
                    end_price=mid - 22.0,
                    start_ts_s=t,
                    end_ts_s=t + 30.0,
                    originator=orig,
                )
            else:
                intent = DutchAuctionIntent(
                    intent_id=f"ux_{i}",
                    protocol="1inch_fusion_arb",
                    chain="arbitrum",
                    symbol="ETH",
                    side="user_buy",
                    size_base=size_base,
                    start_price=mid - 4.0,
                    end_price=mid + 22.0,
                    start_ts_s=t,
                    end_ts_s=t + 30.0,
                    originator=orig,
                )
            post_mk = -18.0 if orig == "toxic_mev_bot" else 2.5
            events.append(
                {
                    "event_type": "dutch_auction",
                    "ts_s": t,
                    "intent": intent,
                    "hedge_book": book,
                    "vol_burst_ratio": 1.1 if orig != "toxic_mev_bot" else 1.5,
                    "post_fill_markout_30s_bp": post_mk,
                }
            )
    return events


def test_mandatory_lookahead_shuffling_invariance():
    """GROUND_TRUTH.md §0.6 / §6.5: scrambling all events > t0 leaves decisions <= t0 bit-for-bit identical."""
    clean_events = _build_mixed_solver_stream(seed=2026, n_steps=24)
    cutoff_idx = 11
    t0 = clean_events[cutoff_idx]["ts_s"]

    # Build a scrambled future stream: identical prefix <= t0, radically altered suffix > t0
    scrambled_events = copy.deepcopy(clean_events[: cutoff_idx + 1])
    suffix = copy.deepcopy(clean_events[cutoff_idx + 1 :])
    rng = np.random.default_rng(9999)
    perm = rng.permutation(len(suffix))

    # Re-assign strictly increasing future timestamps > t0 while scrambling content & mutating values
    future_ts = sorted(ev["ts_s"] for ev in suffix)
    for new_pos, old_idx in enumerate(perm):
        ev = copy.deepcopy(suffix[int(old_idx)])
        new_t = future_ts[new_pos] + 5.0
        ev["ts_s"] = new_t
        if ev["event_type"] == "dutch_auction":
            old_i: DutchAuctionIntent = ev["intent"]
            ev["intent"] = DutchAuctionIntent(
                intent_id=f"{old_i.intent_id}_scram",
                protocol=old_i.protocol,
                chain=old_i.chain,
                symbol=old_i.symbol,
                side=old_i.side,
                size_base=old_i.size_base * 1.5,
                start_price=old_i.start_price + (15.0 if old_i.side == "user_sell" else -15.0),
                end_price=old_i.end_price + (15.0 if old_i.side == "user_sell" else -15.0),
                start_ts_s=new_t,
                end_ts_s=new_t + 25.0,
                originator="retail_flow_user",
            )
            ev["hedge_book"] = _make_eth_l2_book(mid=2_500.0 + 30.0 * new_pos, ts_s=new_t)
            ev["post_fill_markout_30s_bp"] = -45.0
        else:
            old_b: BridgeIntent = ev["intent"]
            ev["intent"] = BridgeIntent(
                intent_id=f"{old_b.intent_id}_scram",
                protocol=old_b.protocol,
                source_chain=old_b.source_chain,
                dest_chain=old_b.dest_chain,
                asset=old_b.asset,
                amount_usd=old_b.amount_usd * 0.5,
                relayer_fee_bp=2.0,  # unprofitable in scrambled future
                repay_hours=96.0,
                created_ts_s=new_t,
            )
        scrambled_events.append(ev)

    cfg = SolverStreamConfig(
        max_working_capital_usd=200_000.0,
        max_inventory_usd=90_000.0,
        max_single_intent_usd=100_000.0,
        markout_horizon_s=30.0,
    )

    clean_snapshot_before = copy.deepcopy(clean_events)
    res_clean = simulate_solver_stream_causal(clean_events, config=cfg)
    res_scrambled = simulate_solver_stream_causal(scrambled_events, config=cfg)

    # Confirm inputs were never mutated
    assert clean_events == clean_snapshot_before

    # Prefix decisions with ts_s <= t0 MUST be bit-for-bit identical!
    clean_prefix = [d for d in res_clean["decisions"] if d["ts_s"] <= t0]
    scram_prefix = [d for d in res_scrambled["decisions"] if d["ts_s"] <= t0]
    assert len(clean_prefix) == cutoff_idx + 1
    assert json.dumps(clean_prefix, sort_keys=True, allow_nan=False) == json.dumps(
        scram_prefix, sort_keys=True, allow_nan=False
    )

    # Test power: future suffix decisions (> t0) MUST differ!
    clean_suffix = [d for d in res_clean["decisions"] if d["ts_s"] > t0]
    scram_suffix = [d for d in res_scrambled["decisions"] if d["ts_s"] > t0]
    assert clean_suffix != scram_suffix

    # Entire outputs strictly JSON-safe
    json.dumps(res_clean, allow_nan=False)
    json.dumps(res_scrambled, allow_nan=False)


# ---------------------------------------------------------------------------
# 8. Working-capital caps, inventory caps, and delayed 30s markout causality
# ---------------------------------------------------------------------------


def test_stream_enforces_working_capital_inventory_caps_and_delayed_markout():
    book = _make_eth_l2_book(mid=3_000.0, half_spread=0.50, level_step=0.50, level_sz=50.0, ts_s=None)

    events = [
        # 1. t=0: Bridge fast-fill #1 locks ~$60,000.15 for 1.0 hour (releases at t=3600)
        {
            "event_type": "bridge_fast_fill",
            "ts_s": 0.0,
            "intent": _make_bridge_intent(
                "br_cap_1", amount_usd=60_000.0, relayer_fee_bp=15.0, repay_hours=1.0, created_ts_s=0.0
            ),
        },
        # 2. t=10: Bridge fast-fill #2 needs ~$60,000.15 -> exceeds $100k working capital cap -> REJECT
        {
            "event_type": "bridge_fast_fill",
            "ts_s": 10.0,
            "intent": _make_bridge_intent(
                "br_cap_2", amount_usd=60_000.0, relayer_fee_bp=15.0, repay_hours=1.0, created_ts_s=10.0
            ),
        },
        # 3. t=100: Toxic bot's 1st Dutch auction (cold start -> accepted, attaches -25 bp 30s markout)
        {
            "event_type": "dutch_auction",
            "ts_s": 100.0,
            "intent": _make_dutch_sell_intent(
                "ux_tox_1",
                size_base=10.0,  # ~$30k notional
                start_price=3_002.0,
                end_price=2_978.0,
                start_ts_s=100.0,
                end_ts_s=120.0,
                originator="bot_x",
            ),
            "hedge_book": book,
            "post_fill_markout_30s_bp": -25.0,
        },
        # 4. t=105: Another Dutch auction while #3 is still in 12s settlement lock (~$30k inv locked),
        #           requesting 10 ETH (~$30k) against $45k max_inventory_usd -> REJECT_CAPITAL_CAP!
        #           ALSO: even though #3 had -25 bp markout, at t=105 (< optimal_fill + 30s) it has NOT
        #           yet been revealed! So bot_x toxicity is STILL cold-start (not toxic-rejected yet!).
        {
            "event_type": "dutch_auction",
            "ts_s": 105.0,
            "intent": _make_dutch_sell_intent(
                "ux_inv_cap",
                size_base=10.0,
                start_price=3_002.0,
                end_price=2_978.0,
                start_ts_s=105.0,
                end_ts_s=125.0,
                originator="bot_x",
            ),
            "hedge_book": book,
        },
        # 5. t=200: Now > 30s after #3 filled -> -25 bp markout IS causally revealed!
        #           bot_x's new RFQ MUST now be rejected as ACTION_REJECT_TOXIC_FLOW!
        {
            "event_type": "dutch_auction",
            "ts_s": 200.0,
            "intent": _make_dutch_sell_intent(
                "ux_tox_blocked",
                size_base=5.0,
                start_price=3_002.0,
                end_price=2_978.0,
                start_ts_s=200.0,
                end_ts_s=220.0,
                originator="bot_x",
            ),
            "hedge_book": book,
        },
        # 6. t=3605: Bridge #1 lock (1.0h = 3600s) has causally matured and released!
        #            Bridge #3 ($60k) MUST now be accepted!
        {
            "event_type": "bridge_fast_fill",
            "ts_s": 3_605.0,
            "intent": _make_bridge_intent(
                "br_cap_3_released",
                amount_usd=60_000.0,
                relayer_fee_bp=15.0,
                repay_hours=1.0,
                created_ts_s=3_605.0,
            ),
        },
    ]

    cfg = {
        "max_working_capital_usd": 100_000.0,
        "max_inventory_usd": 45_000.0,
        "max_single_intent_usd": 80_000.0,
        "dutch_settlement_hold_s": 12.0,
        "markout_horizon_s": 30.0,
    }
    res = simulate_solver_stream_causal(events, config=cfg)
    decs = {d["intent_id"]: d for d in res["decisions"]}

    assert decs["br_cap_1"]["action"] == ACTION_ACCEPT_BRIDGE_FAST_FILL
    assert decs["br_cap_1"]["accepted"] is True

    assert decs["br_cap_2"]["action"] == ACTION_REJECT_CAPITAL_CAP
    assert decs["br_cap_2"]["reject_reason"] == "EXCEEDS_MAX_WORKING_CAPITAL"
    assert decs["br_cap_2"]["expected_net_profit_usd"] == 0.0

    assert decs["ux_tox_1"]["action"] == ACTION_FILL_DUTCH_AUCTION
    assert decs["ux_tox_1"]["accepted"] is True

    # At t=105, -25 bp markout is still in the future (unrevealed), and inventory cap blocks fill
    assert decs["ux_inv_cap"]["action"] == ACTION_REJECT_CAPITAL_CAP
    assert decs["ux_inv_cap"]["reject_reason"] == "EXCEEDS_MAX_INVENTORY_CAP"
    assert decs["ux_inv_cap"]["toxicity_score"] < 0.25

    # At t=200, -25 bp markout has causally arrived -> toxic originator blocked!
    assert decs["ux_tox_blocked"]["action"] == ACTION_REJECT_TOXIC_FLOW
    assert decs["ux_tox_blocked"]["accepted"] is False
    assert decs["ux_tox_blocked"]["toxicity_score"] >= 0.85

    # At t=3605, bridge #1 has repaid -> bridge #3 succeeds!
    assert decs["br_cap_3_released"]["action"] == ACTION_ACCEPT_BRIDGE_FAST_FILL
    assert decs["br_cap_3_released"]["accepted"] is True

    assert res["summary"]["peak_working_capital_usd"] <= 100_000.0 + 1e-6
    assert res["summary"]["peak_inventory_usd"] <= 45_000.0 + 1e-6
    assert res["summary"]["n_rejected_toxic"] == 1
    assert res["summary"]["n_rejected_capital_cap"] == 2
    json.dumps(res, allow_nan=False)

    # Out-of-order stream timestamps rejected
    with pytest.raises(ValueError):
        simulate_solver_stream_causal(
            [
                {"event_type": "bridge_fast_fill", "ts_s": 500.0, "intent": _make_bridge_intent("a")},
                {"event_type": "bridge_fast_fill", "ts_s": 400.0, "intent": _make_bridge_intent("b")},
            ]
        )


def test_stream_edge_cases_explicit_markouts_chain_caps_and_empty_stream():
    # Empty stream returns clean zero summary
    empty = simulate_solver_stream_causal([])
    assert empty["summary"]["n_events"] == 0
    assert empty["summary"]["n_intents"] == 0
    assert empty["summary"]["total_expected_net_profit_usd"] == 0.0
    json.dumps(empty, allow_nan=False)

    # Explicit markout_observation, thin-book depth rejection, and per-chain capital cap
    deep_book = _make_eth_l2_book(mid=3_000.0, level_sz=50.0, ts_s=None)
    tiny_book = {"bids": [(2_999.0, 1.0)], "asks": [(3_001.0, 1.0)]}

    events = [
        # Explicit causal markout observation establishing toxic_z at t=50 (for a fill at t=10)
        {
            "event_type": "markout_observation",
            "ts_s": 50.0,
            "fill_ts_s": 10.0,
            "originator": "toxic_z",
            "markout_30s_bp": -18.0,
            "size_to_depth": 0.25,
        },
        # t=60: toxic_z RFQ blocked immediately by causal markout_observation
        {
            "event_type": "dutch_auction",
            "ts_s": 60.0,
            "intent": _make_dutch_sell_intent(
                "ux_z_blocked", start_ts_s=60.0, end_ts_s=90.0, originator="toxic_z"
            ),
            "hedge_book": deep_book,
        },
        # t=70: thin book insufficient depth rejected inside stream
        {
            "event_type": "dutch_auction",
            "ts_s": 70.0,
            "intent": _make_dutch_sell_intent(
                "ux_thin", size_base=10.0, start_ts_s=70.0, end_ts_s=100.0, originator="retail_b"
            ),
            "hedge_book": tiny_book,
        },
        # t=80: bridge fill #1 on hyperevm ($35k) clears per-chain cap ($50k)
        {
            "event_type": "bridge_fast_fill",
            "ts_s": 80.0,
            "intent": _make_bridge_intent(
                "br_hevm_1", amount_usd=35_000.0, dest_chain="hyperevm", relayer_fee_bp=18.0, created_ts_s=80.0
            ),
        },
        # t=85: bridge fill #2 on hyperevm ($30k) breaches per-chain cap ($50k) while global ($200k) has room
        {
            "event_type": "bridge_fast_fill",
            "ts_s": 85.0,
            "intent": _make_bridge_intent(
                "br_hevm_2", amount_usd=30_000.0, dest_chain="hyperevm", relayer_fee_bp=18.0, created_ts_s=85.0
            ),
        },
        # t=90: bridge fill #3 on base ($30k) succeeds because base chain cap is unused!
        {
            "event_type": "bridge_fast_fill",
            "ts_s": 90.0,
            "intent": _make_bridge_intent(
                "br_base_1", amount_usd=30_000.0, dest_chain="base", relayer_fee_bp=14.0, created_ts_s=90.0
            ),
        },
    ]
    res = simulate_solver_stream_causal(
        events,
        config={"max_working_capital_usd": 200_000.0, "max_chain_capital_usd": 50_000.0},
    )
    decs = {d["intent_id"]: d for d in res["decisions"]}
    assert decs["ux_z_blocked"]["action"] == ACTION_REJECT_TOXIC_FLOW
    assert decs["ux_thin"]["action"] == ACTION_REJECT_INSUFFICIENT_DEPTH
    assert decs["br_hevm_1"]["accepted"] is True
    assert decs["br_hevm_2"]["action"] == ACTION_REJECT_CAPITAL_CAP
    assert decs["br_hevm_2"]["reject_reason"] == "EXCEEDS_MAX_CHAIN_CAPITAL"
    assert decs["br_base_1"]["accepted"] is True
    assert res["summary"]["n_markout_observations"] == 1
    assert res["summary"]["n_rejected_insufficient_depth"] == 1
    json.dumps(res, allow_nan=False)

    # Future fill_ts_s inside markout_observation rejected as causal violation
    with pytest.raises(ValueError):
        simulate_solver_stream_causal(
            [{"event_type": "markout_observation", "ts_s": 100.0, "fill_ts_s": 120.0, "markout_30s_bp": -5.0}]
        )


def test_bridge_unprofitable_and_flat_dutch_tie_breaking():
    # Unprofitable bridge (rebalance + reorg + gas > relayer fee) -> breakeven_repay_hours == 0
    bad_bridge = _make_bridge_intent(
        amount_usd=1_000.0, relayer_fee_bp=5.0, dest_gas_usd=2.0, rebalance_cost_bp=3.0, reorg_risk_bp=1.0
    )
    bad_score = score_bridge_fast_fill(bad_bridge)
    assert bad_score.operating_profit_usd < 0.0
    assert bad_score.net_profit_usd < 0.0
    assert bad_score.breakeven_repay_hours == 0.0
    assert bad_score.accept is False
    assert bad_score.reject_reason == "UNPROFITABLE_AFTER_COSTS"

    # Flat-price Dutch auction with zero competition fills immediately at t_start (earliest tie-break)
    book = _make_eth_l2_book(mid=3_000.0, half_spread=0.50, level_sz=50.0)
    flat_intent = _make_dutch_sell_intent(
        "flat_1", size_base=5.0, start_price=2_990.0, end_price=2_990.0, start_ts_s=500.0, end_ts_s=560.0
    )
    plan_flat = optimize_dutch_auction_fill(flat_intent, book, competition_lambda=0.0, block_time_s=1.0)
    assert plan_flat.should_fill is True
    assert plan_flat.optimal_fill_ts_s == pytest.approx(500.0)
    assert plan_flat.win_probability == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 9. JSON safety & AST static security audit (zero network / signing / I/O)
# ---------------------------------------------------------------------------


def test_all_dataclass_exports_strictly_json_safe():
    book = _make_eth_l2_book()
    intent = _make_dutch_sell_intent()
    plan = optimize_dutch_auction_fill(intent, book)
    b_intent = _make_bridge_intent()
    b_score = score_bridge_fast_fill(b_intent)
    rec = OriginatorFillRecord(fill_ts_s=100.0, markout_30s_bp=-5.0, originator="u1")
    tox = classify_rfq_toxicity_causal([rec], current_ts_s=200.0)
    walk = walk_l2_book(book, "sell", 5.0)
    dec = SolverDecision(
        intent_id="d1",
        vertical="dutch_auction",
        protocol="uniswapx_arb",
        ts_s=1000.0,
        originator="u1",
        accepted=True,
        action=ACTION_FILL_DUTCH_AUCTION,
        reject_reason=None,
        notional_usd=15_000.0,
        capital_committed_usd=18_000.0,
        optimal_fill_ts_s=1010.0,
        quote_price=2_990.0,
        hedge_vwap=2_999.5,
        win_probability=0.61,
        net_edge_usd=80.0,
        expected_net_profit_usd=48.8,
        annualized_roe=None,
        toxicity_score=0.05,
        spread_pad_bp=2.5,
        active_working_capital_usd=18_000.0,
        active_inventory_usd=15_000.0,
    )
    for obj in (book, walk, intent, plan, b_intent, b_score, rec, tox, dec):
        encoded = json.dumps(obj.to_dict(), allow_nan=False)
        assert isinstance(encoded, str)


def test_ast_static_security_zero_network_signing_or_io():
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    allowed_top_imports = {"__future__", "dataclasses", "math", "typing", "numpy"}
    forbidden_modules = {
        "web3",
        "eth_account",
        "eth_keys",
        "eth_abi",
        "eth_utils",
        "solders",
        "solana",
        "anchorpy",
        "ccxt",
        "requests",
        "httpx",
        "aiohttp",
        "urllib",
        "websockets",
        "socket",
        "subprocess",
        "os",
        "pathlib",
        "shutil",
        "sqlite3",
        "pickle",
        "time",
        "datetime",
    }

    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_roots.add(node.module.split(".")[0])

    assert imported_roots.isdisjoint(forbidden_modules), (
        f"Forbidden imports found: {imported_roots & forbidden_modules}"
    )
    assert imported_roots <= allowed_top_imports, (
        f"Unexpected non-pure imports found: {imported_roots - allowed_top_imports}"
    )

    forbidden_calls = {"open", "eval", "exec", "__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in forbidden_calls, f"Forbidden builtin call: {node.func.id}"

    forbidden_patterns = (
        r"\bweb3\b",
        r"\beth_account\b",
        r"\bsend_raw_transaction\b",
        r"\bsign_transaction\b",
        r"\bprivate_key\b",
        r"\bsecret_key\b",
        r"\bmnemonic\b",
        r"\bseed_phrase\b",
        r"\bAccount\.from_key\b",
        r"\bKeypair\b",
        r"\bWallet\b",
        r"https?://",
        r"wss?://",
    )
    for pat in forbidden_patterns:
        assert re.search(pat, source, flags=re.IGNORECASE) is None, (
            f"Forbidden security token matched pattern {pat!r} in {MODULE_PATH}"
        )
