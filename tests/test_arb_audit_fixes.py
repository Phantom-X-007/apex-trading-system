"""Regression tests for Pre-Go-Live Cross-Model Audit findings across APEX arb engines.

Covers:
  - Finding #6  (cross_venue_arb.py): book freshness, cross-venue timestamp skew, common
    lot-size quantization, both-leg minimum notional, and non-atomic dropped/partial-hedge risk.
  - Finding #7  (flashloan_arb.py): stream reserve-state deduplication ($0 duplicate profit on
    repeated/empty frames) and default staleness expiry on ExecutionEnvironment.
  - Finding M05 (flashloan_arb.py): custom FlashloanProvider instances ranked without KeyError.
  - Finding #8  (solana_atomic_arb.py): explicit start_token_usd_price unit consistency for
    non-USD start tokens (SOL/ETH/BONK), stablecoin defaults, and unpriced token refusal.
  - Finding H08 (solana_atomic_arb.py): exact-input routes with any exhausted CLMM hop rejected
    across evaluation and borrow-size optimization.
  - Findings M07/M08/M09 (solana_atomic_arb.py): HL fee and $10 minimum enforced on actual
    walked HL leg notional; repeated pool IDs rejected in multi-hop routes and streams.
  - Finding #10 (hyperevm_arb.py & solana_atomic_arb.py): missing source timestamps and
    impossible future timestamps (event=90000, recv=1000, limit=100) rejected before caching.
  - Finding #13 (hyperevm_arb.py): exhausted unwind depth sets unwind_unresolved=True, tracks
    residual_unhedged_qty, and never fabricates finite 5% exit prices or realizable PnL.
  - Finding H06 (hyperevm_arb.py): blended (1 - p) * success + p * failure expected cashflow
    so leg_fail_prob=1.0 never yields positive expected profit.
  - Finding H07 (hyperevm_arb.py): max_notional_usd enforced as a real walked-cost USD cap in
    both directions (e.g. asks [(10,1),(15,10)] on $100 spends <= $100) and fixed-size streams.
"""
from __future__ import annotations

import math

import pytest

from apex.strategies import cross_venue_arb as xva
from apex.strategies import flashloan_arb as fl
from apex.strategies import hyperevm_arb as hevm
from apex.strategies import solana_atomic_arb as sol


# ---------------------------------------------------------------------------
# Finding #6: cross_venue_arb.py realistic two-leg execution checks
# ---------------------------------------------------------------------------


def test_finding6_stale_skewed_future_and_missing_timestamp_books_rejected() -> None:
    buy_fresh = xva.L2Book(
        bids=((99.9, 50.0),),
        asks=((100.0, 50.0),),
        venue="hyperliquid",
        timestamp_ms=10_000,
    )
    sell_fresh = xva.L2Book(
        bids=((101.0, 50.0),),
        asks=((101.1, 50.0),),
        venue="binance",
        timestamp_ms=10_100,
    )

    # Fresh, synchronized books succeed cleanly
    ok = xva.evaluate_basis_arb(
        "ETH",
        buy_fresh,
        sell_fresh,
        buy_fee_bp=4.5,
        sell_fee_bp=5.0,
        size_usd=1_000.0,
        as_of_ms=10_500,
        max_age_ms=2_000,
        max_skew_ms=500,
    )
    assert ok.executable is True
    assert ok.fully_filled is True
    assert ok.reject_reason is None
    assert ok.book_skew_ms == pytest.approx(100.0)
    assert ok.book_age_ms == pytest.approx(500.0)

    # Stale buy book (> max_age_ms) must be rejected and never marked fully executable
    res_stale = xva.evaluate_basis_arb(
        "ETH",
        buy_fresh,
        sell_fresh,
        buy_fee_bp=4.5,
        sell_fee_bp=5.0,
        size_usd=1_000.0,
        as_of_ms=15_000,
        max_age_ms=2_000,
        max_skew_ms=500,
    )
    assert res_stale.executable is False
    assert res_stale.fully_filled is False
    assert res_stale.reject_reason == "stale_book"
    assert res_stale.max_profitable_buy_usd == 0.0

    # Cross-venue timestamp skew (> max_skew_ms) rejected even without as_of_ms
    sell_skewed = xva.L2Book(
        bids=((101.0, 50.0),),
        asks=((101.1, 50.0),),
        venue="binance",
        timestamp_ms=13_500,
    )
    res_skew = xva.evaluate_basis_arb(
        "ETH",
        buy_fresh,
        sell_skewed,
        buy_fee_bp=4.5,
        sell_fee_bp=5.0,
        size_usd=1_000.0,
        max_skew_ms=1_000,
    )
    assert res_skew.executable is False
    assert res_skew.fully_filled is False
    assert res_skew.reject_reason == "book_timestamp_skew"
    assert res_skew.book_skew_ms == pytest.approx(3_500.0)
    assert res_skew.max_profitable_buy_usd == 0.0

    # Future-dated book timestamp (> as_of_ms) rejected
    res_future = xva.evaluate_basis_arb(
        "ETH",
        buy_fresh,
        sell_fresh,
        buy_fee_bp=4.5,
        sell_fee_bp=5.0,
        size_usd=1_000.0,
        as_of_ms=9_500,
        max_age_ms=2_000,
        max_skew_ms=500,
    )
    assert res_future.executable is False
    assert res_future.fully_filled is False
    assert res_future.reject_reason == "future_book_timestamp"

    # Missing timestamp on one leg or when as_of_ms is supplied is strictly rejected
    sell_no_ts = xva.L2Book(bids=((101.0, 50.0),), asks=((101.1, 50.0),), venue="binance")
    res_missing_one = xva.evaluate_basis_arb(
        "ETH",
        buy_fresh,
        sell_no_ts,
        buy_fee_bp=4.5,
        sell_fee_bp=5.0,
        size_usd=1_000.0,
    )
    assert res_missing_one.executable is False
    assert res_missing_one.fully_filled is False
    assert res_missing_one.reject_reason == "missing_timestamp"

    buy_no_ts = xva.L2Book(bids=((99.9, 50.0),), asks=((100.0, 50.0),), venue="hyperliquid")
    res_missing_both = xva.evaluate_basis_arb(
        "ETH",
        buy_no_ts,
        sell_no_ts,
        buy_fee_bp=4.5,
        sell_fee_bp=5.0,
        size_usd=1_000.0,
        as_of_ms=10_500,
    )
    assert res_missing_both.executable is False
    assert res_missing_both.reject_reason == "missing_timestamp"


def test_finding6_common_lot_size_quantization_and_both_leg_min_notional() -> None:
    buy_book = {"bids": [(99.8, 50.0)], "asks": [(100.0, 50.0)]}
    sell_book = {"bids": [(101.0, 50.0)], "asks": [(101.2, 50.0)]}

    # Venue A lot 0.02, Venue B lot 0.05 -> common step is LCM = 0.10
    # Requested $115 -> 1.15 raw qty -> quantized down to 1.10 ($110 buy, $111.10 sell)
    res_lot = xva.evaluate_basis_arb(
        "ETH",
        buy_book,
        sell_book,
        buy_fee_bp=4.5,
        sell_fee_bp=5.0,
        size_usd=115.0,
        buy_lot_size=0.02,
        sell_lot_size=0.05,
    )
    assert res_lot.common_lot_size == pytest.approx(0.10)
    assert res_lot.filled_qty == pytest.approx(1.10)
    assert res_lot.filled_buy_usd == pytest.approx(110.0)
    assert res_lot.filled_sell_usd == pytest.approx(111.1)
    assert res_lot.executable is True

    # Below 1 common lot (0.50 lot at $100 requires $50, requested $40) -> rejected
    res_sub_lot = xva.evaluate_basis_arb(
        "ETH",
        buy_book,
        sell_book,
        buy_fee_bp=4.5,
        sell_fee_bp=5.0,
        size_usd=40.0,
        lot_size=0.50,
    )
    assert res_sub_lot.executable is False
    assert res_sub_lot.fully_filled is False
    assert res_sub_lot.filled_qty == 0.0
    assert res_sub_lot.reject_reason == "below_lot_size"

    # Below default $10 min notional on both legs -> rejected even with wide spread
    res_dust = xva.evaluate_basis_arb(
        "ETH",
        buy_book,
        {"bids": [(105.0, 50.0)], "asks": [(105.5, 50.0)]},
        buy_fee_bp=4.5,
        sell_fee_bp=5.0,
        size_usd=8.0,
    )
    assert res_dust.executable is False
    assert res_dust.fully_filled is False
    assert res_dust.reject_reason == "below_min_notional"

    # Buy leg clears its min notional ($15 >= $10) but sell leg misses sell_min_notional_usd ($15.15 < $25)
    res_sell_min = xva.evaluate_basis_arb(
        "ETH",
        buy_book,
        sell_book,
        buy_fee_bp=4.5,
        sell_fee_bp=5.0,
        size_usd=15.0,
        buy_min_notional_usd=10.0,
        sell_min_notional_usd=25.0,
    )
    assert res_sell_min.executable is False
    assert res_sell_min.fully_filled is False
    assert res_sell_min.reject_reason == "below_min_notional"


def test_finding6_dropped_hedge_leg_partial_hedge_and_leg_fail_prob_risk() -> None:
    buy_book = {"bids": [(99.5, 20.0)], "asks": [(100.0, 20.0)]}
    sell_book = {"bids": [(101.0, 20.0)], "asks": [(101.2, 20.0)]}

    # Dropped hedge leg (hedge_fill_ratio == 0.0)
    dropped = xva.evaluate_basis_arb(
        "SOL",
        buy_book,
        sell_book,
        buy_fee_bp=4.5,
        sell_fee_bp=5.0,
        size_usd=1_000.0,
        hedge_fill_ratio=0.0,
    )
    assert dropped.executable is False
    assert dropped.fully_filled is False
    assert dropped.is_hedged is False
    assert dropped.hedged_qty == 0.0
    assert dropped.unhedged_qty == pytest.approx(10.0)
    assert dropped.unhedged_notional_usd == pytest.approx(1_000.0)
    assert dropped.dropped_leg_unwind_cost_usd > 0.0
    assert dropped.net_pnl_usd < 0.0
    assert dropped.reject_reason == "dropped_hedge_leg"
    assert dropped.non_atomic_risk_flag is True

    # Partial hedge (hedge_fill_ratio == 0.5)
    partial_hedge = xva.evaluate_basis_arb(
        "SOL",
        buy_book,
        sell_book,
        buy_fee_bp=4.5,
        sell_fee_bp=5.0,
        size_usd=1_000.0,
        hedge_fill_ratio=0.5,
    )
    assert partial_hedge.executable is False
    assert partial_hedge.fully_filled is False
    assert partial_hedge.is_hedged is False
    assert partial_hedge.hedged_qty == pytest.approx(5.0)
    assert partial_hedge.unhedged_qty == pytest.approx(5.0)
    assert partial_hedge.reject_reason == "partial_hedge"

    # Unwind bids too thin for dropped hedge -> infinite unwind cost, NaN PnL, unresolved flag
    thin_unwind_buy = {"bids": [(99.5, 2.0)], "asks": [(100.0, 20.0)]}
    unresolv = xva.evaluate_basis_arb(
        "SOL",
        thin_unwind_buy,
        sell_book,
        buy_fee_bp=4.5,
        sell_fee_bp=5.0,
        size_usd=1_000.0,
        hedge_fill_ratio=0.0,
    )
    assert unresolv.executable is False
    assert math.isinf(unresolv.dropped_leg_unwind_cost_usd)
    assert math.isnan(unresolv.net_pnl_usd)
    assert "unhedged_unwind_unresolved" in unresolv.reject_reasons

    # leg_fail_prob=1.0 turns positive arb negative/non-executable via blended failure expectation
    certain_fail = xva.evaluate_basis_arb(
        "SOL",
        buy_book,
        sell_book,
        buy_fee_bp=4.5,
        sell_fee_bp=5.0,
        size_usd=1_000.0,
        leg_fail_prob=1.0,
    )
    assert certain_fail.executable is False
    assert certain_fail.net_pnl_usd < 0.0
    assert certain_fail.reject_reason == "dropped_leg_risk_exceeds_edge"

    # require_full_fill=True rejects thin-book partial fill cleanly
    thin_sell = {"bids": [(101.0, 4.0)], "asks": [(101.2, 20.0)]}
    req_full = xva.evaluate_basis_arb(
        "SOL",
        buy_book,
        thin_sell,
        buy_fee_bp=4.5,
        sell_fee_bp=5.0,
        size_usd=1_000.0,
        require_full_fill=True,
    )
    assert req_full.is_partial is True
    assert req_full.executable is False
    assert req_full.fully_filled is False
    assert req_full.reject_reason == "partial_fill"
    assert req_full.leg_imbalance_qty > 0.0
    assert req_full.non_atomic_risk_flag is True


# ---------------------------------------------------------------------------
# Finding #7 & M05: flashloan_arb.py stream deduplication, default expiry, custom provider
# ---------------------------------------------------------------------------


def test_finding7_repeated_and_empty_snapshots_add_zero_duplicate_profit() -> None:
    p_buy_t0 = fl.AmmPool(
        pool_id="hl_buy",
        venue="dex_a",
        chain="hyperevm",
        base_token="WETH",
        quote_token="USDC",
        reserve_quote=500_000.0,
        reserve_base=250.0,  # $2000
        fee_bp=5.0,
        timestamp_ms=10_000,
    )
    p_sell_t0 = fl.AmmPool(
        pool_id="hl_sell",
        venue="dex_b",
        chain="hyperevm",
        base_token="WETH",
        quote_token="USDC",
        reserve_quote=515_000.0,
        reserve_base=250.0,  # $2060
        fee_bp=5.0,
        timestamp_ms=10_000,
    )
    # Same reserves with bumped timestamp (heartbeat / unchanged block)
    p_buy_same_reserves = fl.AmmPool(
        pool_id="hl_buy",
        venue="dex_a",
        chain="hyperevm",
        base_token="WETH",
        quote_token="USDC",
        reserve_quote=500_000.0,
        reserve_base=250.0,
        fee_bp=5.0,
        timestamp_ms=11_000,
    )
    p_sell_same_reserves = fl.AmmPool(
        pool_id="hl_sell",
        venue="dex_b",
        chain="hyperevm",
        base_token="WETH",
        quote_token="USDC",
        reserve_quote=515_000.0,
        reserve_base=250.0,
        fee_bp=5.0,
        timestamp_ms=11_000,
    )
    # Genuinely new reserve state on block 4
    p_sell_new_reserves = fl.AmmPool(
        pool_id="hl_sell",
        venue="dex_b",
        chain="hyperevm",
        base_token="WETH",
        quote_token="USDC",
        reserve_quote=520_000.0,
        reserve_base=250.0,  # $2080
        fee_bp=5.0,
        timestamp_ms=12_000,
    )

    env = fl.ExecutionEnvironment(gas_cost_usd=0.05, builder_tip_frac=0.05)

    # Stream with 1 initial frame + empty update + exact repeat + same-reserves heartbeat
    dup_stream = [
        (10_000, [p_buy_t0, p_sell_t0]),
        (10_500, []),
        (10_800, [p_buy_t0, p_sell_t0]),
        (11_000, [p_buy_same_reserves, p_sell_same_reserves]),
    ]
    out_dup = fl.scan_opportunity_stream(dup_stream, env=env)
    assert len(out_dup[0][1]) == 1
    first_profit = out_dup[0][1][0].expected_net_profit_usd
    assert first_profit > 0.0
    assert out_dup[1][1] == []  # empty frame adds $0
    assert out_dup[2][1] == []  # identical repeat adds $0
    assert out_dup[3][1] == []  # same reserves with new timestamp adds $0

    summary = fl.summarize_stream_pnl(out_dup)
    assert summary["total_opportunities"] == 1.0
    assert summary["total_top_profit_usd"] == pytest.approx(first_profit, rel=1e-12)

    # When reserves genuinely change in a later block, the new opportunity IS emitted
    stream_with_change = dup_stream + [(12_000, [p_sell_new_reserves])]
    out_chg = fl.scan_opportunity_stream(stream_with_change, env=env)
    assert len(out_chg[4][1]) == 1
    assert out_chg[4][1][0].expected_net_profit_usd > first_profit


def test_finding7_default_staleness_expiry_active_in_execution_environment() -> None:
    default_env = fl.ExecutionEnvironment()
    assert default_env.max_quote_age_ms == fl.DEFAULT_MAX_QUOTE_AGE_MS
    assert default_env.max_quote_age_ms is not None and default_env.max_quote_age_ms > 0

    p_old_1 = fl.AmmPool("p1", "v1", "hyperevm", "WETH", "USDC", 500_000.0, 250.0, 5.0, timestamp_ms=1_000)
    p_old_2 = fl.AmmPool("p2", "v2", "hyperevm", "WETH", "USDC", 520_000.0, 250.0, 5.0, timestamp_ms=1_000)
    # At as_of_ms = 1_000 + DEFAULT_MAX_QUOTE_AGE_MS + 1, default env expires stale pools automatically
    expired_as_of = 1_000 + fl.DEFAULT_MAX_QUOTE_AGE_MS + 1
    assert fl.scan_opportunities([p_old_1, p_old_2], env=default_env, as_of_ms=expired_as_of) == []


def test_m05_custom_flashloan_provider_ranking_no_keyerror() -> None:
    p_buy = fl.AmmPool("p1", "uni", "ethereum", "WETH", "USDC", 2_000_000.0, 1_000.0, 5.0, timestamp_ms=10_000)
    p_sell = fl.AmmPool("p2", "sushi", "ethereum", "WETH", "USDC", 2_040_000.0, 1_000.0, 5.0, timestamp_ms=10_000)
    custom_prov = fl.FlashloanProvider(
        name="custom_zero_vault",
        display_name="Custom Zero-Fee Vault",
        chain="evm",
        fee_bp=0.0,
        active=True,
        deprecated=False,
        max_borrow_usd=10_000_000.0,
    )
    env = fl.ExecutionEnvironment(gas_cost_usd=1.0, builder_tip_frac=0.0, revert_prob=0.0)

    # Both orderings must work with ZERO KeyError and pick the lower-fee custom provider
    ops_a = fl.scan_opportunities([p_buy, p_sell], providers=[custom_prov, "aave_v3"], env=env, as_of_ms=10_000)
    ops_b = fl.scan_opportunities([p_buy, p_sell], providers=["aave_v3", custom_prov], env=env, as_of_ms=10_000)
    assert len(ops_a) == 1 and len(ops_b) == 1
    assert ops_a[0].provider_name == "custom_zero_vault"
    assert ops_b[0].provider_name == "custom_zero_vault"
    assert ops_a[0] == ops_b[0]


# ---------------------------------------------------------------------------
# Finding #8, H08, M07, M08, M09: solana_atomic_arb.py
# ---------------------------------------------------------------------------


def test_finding8_sol_start_cycle_unit_conversion_and_unpriced_rejection() -> None:
    # SOL-start cycle: SOL -> USDC on Pool B ($153/SOL) -> SOL on Pool A ($150/SOL)
    sol_usd = 150.0
    pool_rich = sol.SolanaPool("rich", "orca", "SOL", "USDC", "cpmm", 5.0, 100_000.0, 15_300_000.0)
    pool_cheap = sol.SolanaPool("cheap", "raydium", "SOL", "USDC", "cpmm", 5.0, 100_000.0, 15_000_000.0)

    # Unpriced non-USD start token MUST raise ValueError (never silently subtract USD fees from raw SOL!)
    with pytest.raises(ValueError, match="start_token_usd_price"):
        sol.evaluate_jito_atomic_arb([pool_rich, pool_cheap], borrow_usd=15_000.0, start_token="SOL")
    with pytest.raises(ValueError, match="start_token_usd_price"):
        sol.optimize_jito_bundle_size([pool_rich, pool_cheap], start_token="SOL")

    # Non-USD ETH/BONK cycle without explicit price also refused
    eth_a = sol.SolanaPool("eth_a", "raydium", "ETH", "BONK", "cpmm", 5.0, 500.0, 50_000_000.0)
    eth_b = sol.SolanaPool("eth_b", "orca", "ETH", "BONK", "cpmm", 5.0, 500.0, 48_000_000.0)
    with pytest.raises(ValueError, match="start_token_usd_price"):
        sol.evaluate_jito_atomic_arb([eth_a, eth_b], borrow_usd=1_000.0, start_token="ETH")

    # Priced SOL-start cycle converts borrow_usd -> SOL tokens and output SOL -> USD cleanly
    res = sol.evaluate_jito_atomic_arb(
        [pool_rich, pool_cheap],
        borrow_usd=15_000.0,
        flash_fee_bp=2.0,
        jito_tip_frac=0.50,
        base_fee_usd=0.05,
        p_land=0.60,
        start_token="SOL",
        start_token_usd_price=sol_usd,
    )
    assert res.accepted is True
    assert res.start_token == "SOL"
    assert res.start_token_usd_price == pytest.approx(150.0)
    assert res.borrow_tokens == pytest.approx(100.0)
    assert res.route.amount_in == pytest.approx(100.0)
    assert res.amount_out_tokens == pytest.approx(res.route.amount_out)
    assert res.amount_out_usd == pytest.approx(res.route.amount_out * 150.0)
    expected_gross_usd = (res.route.amount_out - 100.0) * 150.0
    expected_flash_usd = 15_000.0 * (2.0 / 10_000.0)
    expected_surplus = expected_gross_usd - expected_flash_usd - 0.05
    assert res.gross_profit_usd == pytest.approx(expected_gross_usd, rel=1e-12)
    assert res.surplus_pre_tip_usd == pytest.approx(expected_surplus, rel=1e-12)
    assert res.expected_profit_usd == pytest.approx(0.60 * 0.50 * expected_surplus, rel=1e-12)

    # Exact unit-denomination invariance: scaling token by 1000x (mSOL @ $0.15) gives identical USD PnL!
    msol_rich = sol.SolanaPool("m_rich", "orca", "mSOL", "USDC", "cpmm", 5.0, 100_000_000.0, 15_300_000.0)
    msol_cheap = sol.SolanaPool("m_cheap", "raydium", "mSOL", "USDC", "cpmm", 5.0, 100_000_000.0, 15_000_000.0)
    res_msol = sol.evaluate_jito_atomic_arb(
        [msol_rich, msol_cheap],
        borrow_usd=15_000.0,
        flash_fee_bp=2.0,
        jito_tip_frac=0.50,
        base_fee_usd=0.05,
        p_land=0.60,
        start_token="mSOL",
        start_token_usd_price=0.15,
    )
    assert res_msol.borrow_tokens == pytest.approx(100_000.0)
    assert res_msol.gross_profit_usd == pytest.approx(res.gross_profit_usd, rel=1e-12)
    assert res_msol.surplus_pre_tip_usd == pytest.approx(res.surplus_pre_tip_usd, rel=1e-12)
    assert res_msol.expected_profit_usd == pytest.approx(res.expected_profit_usd, rel=1e-12)

    # Optimizer on SOL-start cycle and unit invariance
    opt_sol = sol.optimize_jito_bundle_size(
        [pool_rich, pool_cheap],
        min_borrow_usd=10.0,
        max_borrow_usd=500_000.0,
        start_token="SOL",
        start_token_usd_price=150.0,
    )
    opt_msol = sol.optimize_jito_bundle_size(
        [msol_rich, msol_cheap],
        min_borrow_usd=10.0,
        max_borrow_usd=500_000.0,
        start_token="mSOL",
        start_token_usd_price=0.15,
    )
    assert opt_sol.accepted and opt_msol.accepted
    assert opt_sol.optimal_borrow_usd == pytest.approx(opt_msol.optimal_borrow_usd, rel=1e-6)
    assert opt_sol.expected_profit_usd == pytest.approx(opt_msol.expected_profit_usd, rel=1e-6)

    # Explicit USD stablecoins (USDC/USDT/USD/USDS) default cleanly to 1.0
    for stable in ("USDC", "USDT", "USD", "USDS"):
        pa = sol.SolanaPool(f"a_{stable}", "raydium", stable, "SOL", "cpmm", 5.0, 1_000_000.0, 10_000.0)
        pb = sol.SolanaPool(f"b_{stable}", "orca", stable, "SOL", "cpmm", 5.0, 1_020_000.0, 10_000.0)
        ev_s = sol.evaluate_jito_atomic_arb([pa, pb], borrow_usd=5_000.0, start_token=stable)
        assert ev_s.accepted is True
        assert ev_s.start_token_usd_price == 1.0

    # Stream scanner rejects unpriced non-USD start-token routes instead of assuming $1/token
    scan_unpriced = sol.scan_solana_stream(
        [
            sol.SolanaStreamEvent(recv_ms=1_000, event_ms=980, kind="pool_update", pool=eth_a),
            sol.SolanaStreamEvent(recv_ms=1_050, event_ms=1_030, kind="pool_update", pool=eth_b),
        ],
        quote_token="USDC",
    )
    assert len(scan_unpriced.accepted_decisions) == 0
    assert scan_unpriced.total_expected_profit_usd == 0.0
    assert all(d.reject_reason == "unpriced_start_token" for d in scan_unpriced.decisions)

    # Providing token_usd_prices allows exact priced stream execution
    scan_priced = sol.scan_solana_stream(
        [
            sol.SolanaStreamEvent(recv_ms=1_000, event_ms=980, kind="pool_update", pool=eth_a),
            sol.SolanaStreamEvent(recv_ms=1_050, event_ms=1_030, kind="pool_update", pool=eth_b),
        ],
        quote_token="USDC",
        token_usd_prices={"ETH": 3_000.0},
    )
    assert len(scan_priced.accepted_decisions) == 1
    assert scan_priced.total_expected_profit_usd > 0.0


def test_h08_exhausted_clmm_hop_rejected_in_eval_and_optimizer() -> None:
    clmm_tight = sol.SolanaPool.from_clmm_prices(
        pool_id="orca_tight",
        venue="orca",
        token0="SOL",
        token1="USDC",
        price=100.0,
        price_lower=99.9,
        price_upper=100.1,
        liquidity=10_000.0,
        fee_bp=4.0,
    )
    cpmm_rich = sol.SolanaPool(
        pool_id="ray_rich",
        venue="raydium",
        token0="SOL",
        token1="USDC",
        pool_type="cpmm",
        fee_bp=5.0,
        reserve0=50_000.0,
        reserve1=5_200_000.0,  # 104 USDC/SOL
    )
    cap_usdc = clmm_tight.liquidity * (clmm_tight.sqrt_price_upper - clmm_tight.sqrt_price) / (
        1.0 - clmm_tight.fee_rate
    )
    assert cap_usdc < 100.0

    # Oversized borrow exceeding hop-0 CLMM band MUST be rejected even though raw clamped output > borrow
    ev_over = sol.evaluate_jito_atomic_arb(
        [clmm_tight, cpmm_rich],
        borrow_usd=cap_usdc * 1.02,
        start_token="USDC",
    )
    assert ev_over.exhausted_band is True
    assert ev_over.accepted is False
    assert ev_over.reject_reason == "exhausted_clmm_band"
    assert ev_over.expected_profit_usd == 0.0

    # If even min_borrow_usd exhausts the CLMM band, optimizer rejects cleanly
    opt_impossible = sol.optimize_jito_bundle_size(
        [clmm_tight, cpmm_rich],
        min_borrow_usd=cap_usdc * 2.0,
        max_borrow_usd=10_000.0,
        start_token="USDC",
    )
    assert opt_impossible.accepted is False
    assert opt_impossible.optimal_borrow_usd == 0.0
    assert opt_impossible.expected_profit_usd == 0.0
    assert opt_impossible.evaluation.reject_reason == "exhausted_clmm_band"

    # When feasible window exists, optimizer finds exact non-exhausted optimum
    opt_ok = sol.optimize_jito_bundle_size(
        [clmm_tight, cpmm_rich],
        min_borrow_usd=1.0,
        max_borrow_usd=10_000.0,
        start_token="USDC",
    )
    assert opt_ok.accepted is True
    assert opt_ok.evaluation.exhausted_band is False
    assert opt_ok.optimal_borrow_usd <= cap_usdc + 1e-9


def test_m07_m08_hl_fee_and_min_notional_on_actual_walked_hl_leg() -> None:
    # M07: 20% basis dislocation -> walked HL bid notional is $1200 on a $1000 Solana buy.
    # HL fee must be applied to actual walked HL leg notional ($1200), NOT $1000!
    book_rich = sol.L2Book(bids=((120.0, 500.0),), asks=((120.5, 500.0),))
    res = sol.evaluate_solana_hl_basis(
        coin="SOL",
        sol_dex_px=100.0,
        sol_impact_bp=0.0,
        hl_perp_l2=book_rich,
        size_usd=1_000.0,
        hl_fee_bp=10.0,
        sol_fee_bp=5.0,
        transfer_delay_s=0.0,
    )
    assert res.accepted is True
    assert res.direction == "buy_sol_sell_hl"
    assert res.hl_notional_usd == pytest.approx(1_200.0)
    expected_hl_fee_usd = 1_200.0 * (10.0 / 10_000.0)  # $1.20 (NOT $1.00!)
    expected_sol_fee_usd = 1_000.0 * (5.0 / 10_000.0)  # $0.50
    assert res.hl_fee_usd == pytest.approx(expected_hl_fee_usd, rel=1e-12)
    assert res.net_edge_usd == pytest.approx(200.0 - expected_hl_fee_usd - expected_sol_fee_usd, rel=1e-12)

    # M08: size_usd=$10.0 clears input min, but Solana impact reduces base_qty so walked HL bid
    # notional drops below $10.0 ($9.90 < $10.0) -> rejected with below_hl_min_order!
    book_below_min = sol.L2Book(bids=((99.5, 500.0),), asks=((105.0, 500.0),))
    res_min = sol.evaluate_solana_hl_basis(
        coin="SOL",
        sol_dex_px=100.0,
        sol_impact_bp=50.0,  # sol_buy_px = 100.5 -> qty = 0.0995025 -> HL bid notional = $9.9005 < $10
        hl_perp_l2=book_below_min,
        size_usd=10.0,
        hl_fee_bp=4.5,
        sol_fee_bp=5.0,
        transfer_delay_s=0.0,
    )
    assert res_min.direction == "buy_sol_sell_hl"
    assert res_min.hl_notional_usd < 10.0
    assert res_min.executable is False
    assert res_min.accepted is False
    assert res_min.reject_reason == "below_hl_min_order"


def test_m09_repeated_pool_ids_rejected_in_multihop_routes_and_stream() -> None:
    p_a = sol.SolanaPool("pool_a", "raydium", "USDC", "SOL", "cpmm", 5.0, 1_000_000.0, 10_000.0)
    p_b = sol.SolanaPool("pool_b", "orca", "USDC", "SOL", "cpmm", 5.0, 1_020_000.0, 10_000.0)

    # Repeating [A, B, A, B] would illegally reuse stale initial reserves -> must raise ValueError!
    with pytest.raises(ValueError, match="repeated pool_id"):
        sol.simulate_route([p_a, p_b, p_a, p_b], 1_000.0, start_token="USDC")
    with pytest.raises(ValueError, match="repeated pool_id"):
        sol.evaluate_jito_atomic_arb([p_a, p_b, p_a, p_b], borrow_usd=1_000.0, start_token="USDC")
    with pytest.raises(ValueError, match="repeated pool_id"):
        sol.optimize_jito_bundle_size([p_a, p_b, p_a, p_b], start_token="USDC")
    with pytest.raises(ValueError, match="repeated pool_id"):
        sol.scan_solana_stream([], routes=[("pool_a", "pool_b", "pool_a", "pool_b")])


# ---------------------------------------------------------------------------
# Finding #10: strict clock freshness & future-skew rejection (Solana + HyperEVM)
# ---------------------------------------------------------------------------


def test_finding10_solana_missing_and_future_timestamps_rejected_before_caching() -> None:
    # Exact audit witness: event=90000, recv=1000, limit=100 MUST be stale/invalid
    assert sol._is_stale(now_ms=1_000, snap_recv_ms=1_000, snap_event_ms=90_000, max_age_ms=100) is True
    assert sol._is_stale(now_ms=1_000, snap_recv_ms=1_000, snap_event_ms=None, max_age_ms=100) is True
    assert sol._is_stale(now_ms=1_000, snap_recv_ms=None, snap_event_ms=990, max_age_ms=100) is True

    p_a = sol.SolanaPool("ray_a", "raydium", "USDC", "SOL", "cpmm", 5.0, 1_000_000.0, 10_000.0)
    p_b_poison = sol.SolanaPool("orca_b", "orca", "USDC", "SOL", "cpmm", 5.0, 1_050_000.0, 10_000.0)
    p_b_valid = sol.SolanaPool("orca_b", "orca", "USDC", "SOL", "cpmm", 5.0, 1_020_000.0, 10_000.0)

    # Stream: missing timestamp + impossible future timestamp (event=90000, recv=1000, limit=100)
    # Neither may be cached, so subsequent valid update at event=1080 MUST succeed cleanly!
    scan = sol.scan_solana_stream(
        [
            sol.SolanaStreamEvent(recv_ms=1_000, event_ms=990, kind="pool_update", pool=p_a),
            sol.SolanaStreamEvent(recv_ms=1_000, event_ms=None, kind="pool_update", pool=p_b_poison),
            sol.SolanaStreamEvent(recv_ms=1_000, event_ms=90_000, kind="pool_update", pool=p_b_poison),
            sol.SolanaStreamEvent(recv_ms=1_050, event_ms=1_040, kind="pool_update", pool=p_b_valid),
        ],
        max_age_ms=100,
    )
    assert scan.stale_rejections == 2
    assert scan.decisions[0].reject_reason == "missing_timestamp"
    assert scan.decisions[1].reject_reason == "future_timestamp"
    assert len(scan.accepted_decisions) == 1
    assert scan.accepted_decisions[0].event_idx == 3

    # Direct basis evaluation with now_ms rejects missing and future timestamps too
    hl_book = sol.L2Book(bids=((102.0, 500.0),), asks=((102.1, 500.0),), timestamp_ms=990)
    res_miss = sol.evaluate_solana_hl_basis(
        "SOL", 100.0, 2.0, hl_book, 1_000.0, now_ms=1_000, sol_event_ms=None, max_age_ms=100
    )
    assert not res_miss.accepted and res_miss.reject_reason == "missing_timestamp"

    res_fut = sol.evaluate_solana_hl_basis(
        "SOL", 100.0, 2.0, hl_book, 1_000.0, now_ms=1_000, sol_event_ms=90_000, max_age_ms=100
    )
    assert not res_fut.accepted and res_fut.reject_reason == "future_timestamp"


def test_finding10_hyperevm_missing_and_future_timestamps_rejected_before_caching() -> None:
    pool_no_ts = hevm.EvmPool(coin="HYPE", reserve_base=50_000.0, reserve_quote=5_000_000.0)
    bids = ((101.0, 500.0),)
    asks = ((101.1, 500.0),)

    # 1. Stream MUST reject missing source timestamps (never silently substitute decision_time as age 0!)
    stream_events = [
        # Missing evm_quote_ms (and pool_no_ts.timestamp_ms is None)
        hevm.CrossDomainEvent(
            timestamp_ms=1_000,
            coin="HYPE",
            evm_pool=pool_no_ts,
            core_bids=bids,
            core_asks=asks,
            evm_quote_ms=None,
            core_quote_ms=990,
        ),
        # Missing core_quote_ms
        hevm.CrossDomainEvent(
            timestamp_ms=1_010,
            coin="HYPE",
            evm_pool=pool_no_ts,
            core_bids=bids,
            core_asks=asks,
            evm_quote_ms=1_000,
            core_quote_ms=None,
        ),
        # Impossible future timestamp (event=90000, recv=1000-style at ts=1020, limit=100)
        hevm.CrossDomainEvent(
            timestamp_ms=1_020,
            coin="HYPE",
            evm_pool=pool_no_ts,
            core_bids=bids,
            core_asks=asks,
            evm_quote_ms=1_010,
            core_quote_ms=90_000,
        ),
        # Subsequent valid event MUST succeed (future quote did NOT poison last_core_ts!)
        hevm.CrossDomainEvent(
            timestamp_ms=1_050,
            coin="HYPE",
            evm_pool=pool_no_ts,
            core_bids=bids,
            core_asks=asks,
            evm_quote_ms=1_030,
            core_quote_ms=1_040,
        ),
    ]
    summary = hevm.simulate_cross_domain_stream(
        stream_events,
        evm_fee_bp=5.0,
        core_fee_bp=hevm.HL_PERP_TAKER_BP,
        gas_usd=0.20,
        delay_ms=500.0,
        max_quote_age_ms=100.0,
    )
    assert summary.steps[0].accepted is False
    assert "missing_timestamp" in summary.steps[0].rejection_reasons
    assert math.isnan(summary.steps[0].quote_age_ms)
    assert summary.steps[1].accepted is False
    assert "missing_timestamp" in summary.steps[1].rejection_reasons
    assert summary.steps[2].accepted is False
    assert "future_quote" in summary.steps[2].rejection_reasons
    assert summary.steps[3].accepted is True
    assert summary.n_trades == 1

    # 2. Direct evaluation with now_ms rejects missing & future timestamps
    book_no_ts = hevm.CoreL2Book(bids=bids, asks=asks, timestamp_ms=None)
    direct_miss = hevm.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=pool_no_ts,
        core_l2_levels=book_no_ts,
        side="buy_evm_sell_core",
        size_usd=500.0,
        evm_fee_bp=5.0,
        core_fee_bp=hevm.HL_PERP_TAKER_BP,
        gas_usd=0.20,
        delay_ms=500.0,
        ann_vol=0.60,
        z_adverse=1.0,
        now_ms=1_000,
        max_quote_age_ms=100.0,
    )
    assert direct_miss.accepted is False
    assert "missing_timestamp" in direct_miss.rejection_reasons

    pool_fut = hevm.EvmPool(coin="HYPE", reserve_base=50_000.0, reserve_quote=5_000_000.0, timestamp_ms=90_000)
    book_ok = hevm.CoreL2Book(bids=bids, asks=asks, timestamp_ms=990)
    direct_fut = hevm.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=pool_fut,
        core_l2_levels=book_ok,
        side="buy_evm_sell_core",
        size_usd=500.0,
        evm_fee_bp=5.0,
        core_fee_bp=hevm.HL_PERP_TAKER_BP,
        gas_usd=0.20,
        delay_ms=500.0,
        ann_vol=0.60,
        z_adverse=1.0,
        now_ms=1_000,
        max_quote_age_ms=100.0,
    )
    assert direct_fut.accepted is False
    assert "future_quote" in direct_fut.rejection_reasons


# ---------------------------------------------------------------------------
# Finding #13, H06, H07: hyperevm_arb.py honest unwind, blended leg-fail, real walked cap
# ---------------------------------------------------------------------------


def test_finding13_exhausted_unwind_sets_unresolved_and_no_fabricated_pnl() -> None:
    # Tight upper CLMM bound (100.001) on sell_evm_buy_core: forward sell moves price DOWN into
    # [90.0, 100.0] smoothly, but unwinding base_qty (which exceeds post-fee x_net) pushes price
    # ABOVE 100.001 and exhausts the active concentrated-liquidity band!
    cl_pool = hevm.EvmPool.from_concentrated_liquidity(
        coin="HYPE",
        spot_price=100.0,
        liquidity=50_000.0,
        price_lower=90.0,
        price_upper=100.001,
        timestamp_ms=1_000,
    )

    # Case A: Partial Core fill -> actual unhedged residual (100.91 > x_net=100.71) exhausts price_upper=100.001
    res_partial = hevm.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=cl_pool,
        core_l2_levels=[(99.0, 0.1)],  # Only $9.90 available vs $10,000 target
        side="sell_evm_buy_core",
        size_usd=10_000.0,
        evm_fee_bp=30.0,
        core_fee_bp=hevm.HL_PERP_TAKER_BP,
        gas_usd=0.20,
        delay_ms=1_000.0,
        ann_vol=0.70,
        z_adverse=1.0,
    )
    assert res_partial.accepted is False
    assert res_partial.unwind_unresolved is True
    assert res_partial.residual_unhedged_qty == pytest.approx(res_partial.core_unfilled_qty)
    assert res_partial.residual_unhedged_qty > 90.0
    assert math.isnan(res_partial.unwind_cost_usd)
    assert math.isnan(res_partial.net_usd)
    assert math.isnan(res_partial.net_bp)
    assert "unwind_unresolved" in res_partial.rejection_reasons
    assert "not_executable" in res_partial.rejection_reasons

    # Case B: Full Core fill with leg_fail_prob > 0 where reverse unwind exhausts CLMM band
    res_full_fail = hevm.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=cl_pool,
        core_l2_levels=[(99.0, 500.0)],
        side="sell_evm_buy_core",
        size_usd=10_000.0,
        evm_fee_bp=30.0,
        core_fee_bp=hevm.HL_PERP_TAKER_BP,
        gas_usd=0.20,
        delay_ms=1_000.0,
        ann_vol=0.70,
        z_adverse=1.0,
        leg_fail_prob=0.10,
    )
    assert res_full_fail.accepted is False
    assert res_full_fail.unwind_unresolved is True
    assert res_full_fail.residual_unhedged_qty == pytest.approx(res_full_fail.base_qty)
    assert math.isnan(res_full_fail.unwind_cost_usd)
    assert math.isnan(res_full_fail.net_usd)
    assert "unwind_unresolved" in res_full_fail.rejection_reasons
    assert "not_executable" in res_full_fail.rejection_reasons

    # Case C: Missing post_pool on buy_evm_sell_core unwind returns (nan, True, qty) (no 5% fallback!)
    orphan_swap = hevm.EvmSwapQuote(
        base_qty=10.0,
        quote_usd=1_000.0,
        spot_px=100.0,
        effective_px=100.0,
        fee_usd=0.5,
        impact_usd=0.0,
        post_pool=None,
        exhausted=False,
    )
    u_cost, u_unres, u_res_qty = hevm._compute_unwind_cost_usd(
        canonical_side="buy_evm_sell_core",
        evm_swap=orphan_swap,
        qty_to_unwind=10.0,
        evm_fee_bp=5.0,
        gas_usd=0.20,
        d_lat=0.0,
    )
    assert math.isnan(u_cost)
    assert u_unres is True
    assert u_res_qty == pytest.approx(10.0)

    # Case D: Stream simulation excludes unresolved hedges from realizable profit
    stream_summary = hevm.simulate_cross_domain_stream(
        [
            hevm.CrossDomainEvent(
                timestamp_ms=1_050,
                coin="HYPE",
                evm_pool=cl_pool,
                core_bids=((98.5, 500.0),),
                core_asks=((99.0, 500.0),),
                evm_quote_ms=1_000,
                core_quote_ms=1_010,
            )
        ],
        evm_fee_bp=30.0,
        core_fee_bp=hevm.HL_PERP_TAKER_BP,
        gas_usd=0.20,
        delay_ms=1_000.0,
        fixed_size_usd=10_000.0,
        leg_fail_prob=0.10,
    )
    assert stream_summary.n_trades == 0
    assert stream_summary.total_net_usd == 0.0
    assert "unwind_unresolved" in stream_summary.steps[0].rejection_reasons


@pytest.mark.parametrize("side", ["buy_evm_sell_core", "sell_evm_buy_core"])
def test_h06_leg_fail_prob_blends_success_and_failure_cashflows(side: str) -> None:
    pool = hevm.EvmPool(coin="HYPE", reserve_base=10_000.0, reserve_quote=1_000_000.0)
    levels = [(102.0, 500.0)] if side == "buy_evm_sell_core" else [(98.0, 500.0)]

    # Zero fees, zero gas, zero delay -> CPMM reversal is exact zero-cost (failure_cashflow == 0.0).
    # With leg_fail_prob == 1.0, expected PnL MUST be <= 0.0 (never positive like +$98.02!).
    res_fail_100 = hevm.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=levels,
        side=side,
        size_usd=10_000.0,
        evm_fee_bp=0.0,
        core_fee_bp=0.0,
        gas_usd=0.0,
        delay_ms=0.0,
        ann_vol=0.0,
        z_adverse=0.0,
        flash_fee_bp=0.0,
        leg_fail_prob=1.0,
    )
    assert res_fail_100.success_cashflow_usd > 50.0
    assert res_fail_100.failure_cashflow_usd == pytest.approx(0.0, abs=1e-10)
    assert res_fail_100.net_usd <= 1e-10
    assert res_fail_100.net_usd == pytest.approx(0.0, abs=1e-10)
    assert res_fail_100.accepted is False

    # With realistic fees & gas, leg_fail_prob == 1.0 yields strictly negative failure cashflow
    res_p0 = hevm.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=levels,
        side=side,
        size_usd=5_000.0,
        evm_fee_bp=5.0,
        core_fee_bp=hevm.HL_PERP_TAKER_BP,
        gas_usd=0.50,
        delay_ms=1_000.0,
        ann_vol=0.80,
        z_adverse=1.0,
        flash_fee_bp=2.0,
        leg_fail_prob=0.0,
    )
    res_p40 = hevm.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=levels,
        side=side,
        size_usd=5_000.0,
        evm_fee_bp=5.0,
        core_fee_bp=hevm.HL_PERP_TAKER_BP,
        gas_usd=0.50,
        delay_ms=1_000.0,
        ann_vol=0.80,
        z_adverse=1.0,
        flash_fee_bp=2.0,
        leg_fail_prob=0.40,
    )
    res_p100 = hevm.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=levels,
        side=side,
        size_usd=5_000.0,
        evm_fee_bp=5.0,
        core_fee_bp=hevm.HL_PERP_TAKER_BP,
        gas_usd=0.50,
        delay_ms=1_000.0,
        ann_vol=0.80,
        z_adverse=1.0,
        flash_fee_bp=2.0,
        leg_fail_prob=1.0,
    )
    assert res_p0.accepted is True
    assert res_p100.accepted is False
    assert res_p100.net_usd < 0.0
    assert res_p100.net_usd == pytest.approx(res_p100.failure_cashflow_usd, rel=1e-12)
    expected_blend = 0.60 * res_p0.success_cashflow_usd + 0.40 * res_p0.failure_cashflow_usd
    assert res_p40.net_usd == pytest.approx(expected_blend, rel=1e-12)
    assert res_p0.net_usd > res_p40.net_usd > res_p100.net_usd


def test_h07_max_notional_usd_real_walked_cost_cap_and_fixed_size_stream() -> None:
    # Exact audit witness: asks [(10, 1), (15, 10)] on a $100 budget MUST spend <= $100
    # (1 @ $10 + 6 @ $15 = 7 base for $100.00), NEVER 10 base for $145.00!
    pool = hevm.EvmPool(coin="HYPE", reserve_base=10_000.0, reserve_quote=200_000.0, timestamp_ms=1_000)  # spot $20
    steep_asks = [(10.0, 1.0), (15.0, 10.0)]

    res = hevm.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=steep_asks,
        side="sell_evm_buy_core",
        size_usd=100.0,
        evm_fee_bp=5.0,
        core_fee_bp=hevm.HL_PERP_TAKER_BP,
        gas_usd=0.10,
        delay_ms=500.0,
        ann_vol=0.60,
        z_adverse=1.0,
        max_notional_usd=100.0,
    )
    assert res.accepted is True
    assert res.base_qty == pytest.approx(7.0, rel=1e-12)
    assert res.core_filled_qty == pytest.approx(7.0, rel=1e-12)
    assert res.core_notional_usd == pytest.approx(100.0, rel=1e-12)
    assert res.core_notional_usd <= 100.0 + 1e-9

    # Optimizer respects max_notional_usd=100.0 as a real walked-cost USD cap too
    opt = hevm.optimal_cross_domain_size(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=steep_asks,
        side="sell_evm_buy_core",
        evm_fee_bp=5.0,
        core_fee_bp=hevm.HL_PERP_TAKER_BP,
        gas_usd=0.10,
        delay_ms=500.0,
        ann_vol=0.60,
        z_adverse=1.0,
        max_notional_usd=100.0,
        max_pool_fraction=0.50,
    )
    assert opt.evaluation.accepted is True
    assert opt.optimal_size_usd <= 100.0 + 1e-9
    assert opt.evaluation.core_notional_usd <= 100.0 + 1e-9
    assert opt.evaluation.base_qty == pytest.approx(7.0, rel=1e-4)

    # Fixed-size stream replay MUST enforce max_notional_usd (never bypass the cap!)
    ev = hevm.CrossDomainEvent(
        timestamp_ms=1_100,
        coin="HYPE",
        evm_pool=pool,
        core_bids=((19.0, 50.0),),
        core_asks=tuple(steep_asks),
        evm_quote_ms=1_000,
        core_quote_ms=1_050,
    )
    blocked = hevm.simulate_cross_domain_stream(
        [ev],
        evm_fee_bp=5.0,
        core_fee_bp=hevm.HL_PERP_TAKER_BP,
        gas_usd=0.10,
        delay_ms=500.0,
        max_notional_usd=100.0,
        fixed_size_usd=150.0,
    )
    assert blocked.n_trades == 0
    assert blocked.steps[0].accepted is False
    assert "exceeds_max_notional" in blocked.steps[0].rejection_reasons

    allowed = hevm.simulate_cross_domain_stream(
        [ev],
        evm_fee_bp=5.0,
        core_fee_bp=hevm.HL_PERP_TAKER_BP,
        gas_usd=0.10,
        delay_ms=500.0,
        max_notional_usd=100.0,
        fixed_size_usd=100.0,
    )
    assert allowed.n_trades == 1
    assert allowed.steps[0].evaluation is not None
    assert allowed.steps[0].evaluation.core_notional_usd <= 100.0 + 1e-9
