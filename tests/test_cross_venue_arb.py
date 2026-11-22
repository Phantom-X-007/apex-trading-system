"""Offline unit & property tests for cross-venue funding arb, L2 basis arb, and smart order router.

Covers every requirement in docs/pending/CROSS_VENUE_ARB_SPEC.md and docs/GROUND_TRUTH.md §1.2, §5, §6:
  - 1h vs 8h venue-clock annualisation parity (rejecting raw-rate comparison bugs)
  - Zero mid-fill L2 depth walking & thin-book partial fill handling
  - Verified ADL `HIGH` strict rejection & `WATCH` penalty monotonicity via `apex.adl`
  - Convex/greedy multi-venue smart order router beating/matching best single venue & respecting caps
  - Cost monotonicity across funding arb, basis arb, smart router, and panel signals
  - Bit-for-bit lookahead invariance & shuffled-label near-zero edge on `causal_funding_arb_signals`
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from apex import adl
from apex import venue_profiles as vp
from apex.strategies import cross_venue_arb as xva


# ---------------------------------------------------------------------------
# 1. Venue-clock annualisation parity & funding-arb evaluator
# ---------------------------------------------------------------------------


def test_1h_vs_8h_annualisation_parity_and_raw_rate_bug_rejection():
    # Identical annualised carry: 1 bp/1h on Hyperliquid == 8 bp/8h on Binance == 87.6%/yr
    hl_ann = xva.annualised_funding(0.0001, 1)
    bn_ann = xva.annualised_funding(0.0008, 8)
    assert hl_ann == pytest.approx(vp.annualised(0.0001, 1))
    assert bn_ann == pytest.approx(vp.annualised(0.0008, 8))
    assert hl_ann == pytest.approx(bn_ann)
    assert hl_ann == pytest.approx(0.876)

    # Identical raw rates (1 bp) on 1h vs 8h differ by 8x -> 76.65%/yr gross spread
    assert xva.annualised_funding(0.0001, 8) == pytest.approx(0.1095)
    assert hl_ann - xva.annualised_funding(0.0001, 8) == pytest.approx(0.7665)

    # Parity case: raw rates differ (0.0008 vs 0.0001) yet annualised carry is identical -> NO arb!
    parity_quotes = {
        "hyperliquid": {"rate": 0.0001, "interval_h": 1},
        "binance": {"rate": 0.0008, "interval_h": 8},
    }
    assert xva.evaluate_funding_arb("BTC", parity_quotes, hold_days=7.0, borrow_apr=0.0, adl_scores={}) == []
    diag = xva.evaluate_funding_arb(
        "BTC", parity_quotes, hold_days=7.0, borrow_apr=0.0, adl_scores={}, include_rejected=True
    )
    assert len(diag) == 2
    assert all(not o.accepted and o.reject_reason == "non_positive_net_edge" for o in diag)
    assert all(o.gross_ann_spread == pytest.approx(0.0, abs=1e-12) for o in diag)

    # Same raw rate (0.0001) on 1h HL vs 8h Binance -> true +76.65%/yr spread: SHORT HL / LONG Binance
    same_raw_quotes = {
        "hyperliquid": {"rate": 0.0001},  # resolves interval_h=1, taker_bp=4.5 from venue_profiles
        "binance": {"rate": 0.0001},      # resolves interval_h=8, taker_bp=5.0 from venue_profiles
    }
    opps = xva.evaluate_funding_arb("BTC", same_raw_quotes, hold_days=7.0, borrow_apr=0.05, adl_scores={})
    assert len(opps) == 1
    top = opps[0]
    assert top.short_venue == "hyperliquid"
    assert top.long_venue == "binance"
    assert top.short_interval_h == 1 and top.long_interval_h == 8
    assert top.gross_ann_spread == pytest.approx(0.7665)
    # 2x round-trip taker+slippage: 2*(4.5+2.0) + 2*(5.0+2.0) = 13 + 14 = 27 bp
    assert top.round_trip_cost_bp == pytest.approx(27.0)
    expected_amort = (27.0 * 1e-4 / 7.0) * 365.0
    assert top.amortised_cost_ann == pytest.approx(expected_amort)
    assert top.borrow_drag_ann == pytest.approx(0.05)
    assert top.net_ann_edge == pytest.approx(0.7665 - 0.05 - expected_amort)
    assert top.breakeven_days == pytest.approx(365.0 * 27.0 * 1e-4 / (0.7665 - 0.05))
    assert top.breakeven_days < 7.0

    # Invalid funding intervals (must divide 24) and non-finite rates are rejected
    for bad_h in (0, -1, 5, 7, 1.5, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            xva.annualised_funding(0.0001, bad_h)
    with pytest.raises(ValueError):
        xva.annualised_funding(float("nan"), 1)


def test_funding_arb_ranking_and_adl_high_strict_rejection():
    quotes = {
        "hyperliquid": xva.VenueFundingQuote(rate=0.00012, interval_h=1, taker_bp=4.5, slippage_bp=2.0),  # 105.12%/yr
        "binance": xva.VenueFundingQuote(rate=0.00010, interval_h=8, taker_bp=5.0, slippage_bp=2.0),      # 10.95%/yr
        "bybit": xva.VenueFundingQuote(rate=0.00005, interval_h=8, taker_bp=5.5, slippage_bp=2.0),        # 5.475%/yr
        "deribit": xva.VenueFundingQuote(rate=0.00008, interval_h=8, taker_bp=3.5, slippage_bp=2.0),      # 8.76%/yr
    }
    # Clean ADL -> all positive pairs accepted and ranked strictly descending by net_ann_edge
    clean = xva.evaluate_funding_arb("ETH", quotes, hold_days=14.0, borrow_apr=0.04, adl_scores={})
    assert len(clean) >= 3
    assert clean[0].short_venue == "hyperliquid" and clean[0].long_venue == "bybit"
    for a, b in zip(clean, clean[1:]):
        assert a.net_ann_edge >= b.net_ann_edge
        assert a.net_ann_edge > 0.0

    # ADL HIGH on short venue (hyperliquid >= ADL_HIGH=3.0) strictly rejects ALL pairs using hyperliquid
    adl_high_short = {"hyperliquid": adl.ADL_HIGH, "binance": 0.1, "bybit": 0.1, "deribit": 0.1}
    filtered_short = xva.evaluate_funding_arb("ETH", quotes, hold_days=14.0, borrow_apr=0.04, adl_scores=adl_high_short)
    assert all(o.short_venue != "hyperliquid" and o.long_venue != "hyperliquid" for o in filtered_short)

    diag_short = xva.evaluate_funding_arb(
        "ETH", quotes, hold_days=14.0, borrow_apr=0.04, adl_scores=adl_high_short, include_rejected=True
    )
    hl_bybit = [o for o in diag_short if o.short_venue == "hyperliquid" and o.long_venue == "bybit"][0]
    assert not hl_bybit.accepted
    assert hl_bybit.reject_reason == "adl_high"
    assert hl_bybit.short_adl_band == "HIGH"
    assert hl_bybit.net_ann_edge > 0.0  # rejected purely due to ADL HIGH despite huge positive edge

    # ADL HIGH on long venue (bybit via verified adl_priority dict input: 1.5x gain * 2.5x notional/eq = 3.75)
    adl_high_long = {
        "bybit": {
            "mark_price": 150.0,
            "entry_price": 100.0,
            "notional": 2500.0,
            "account_value": 1000.0,
            "upnl": 800.0,
            "side": "long",
        }
    }
    filtered_long = xva.evaluate_funding_arb("ETH", quotes, hold_days=14.0, borrow_apr=0.04, adl_scores=adl_high_long)
    assert all(o.long_venue != "bybit" and o.short_venue != "bybit" for o in filtered_long)
    assert filtered_long[0].short_venue == "hyperliquid" and filtered_long[0].long_venue == "deribit"

    # ADL WATCH band (1.5 <= score < 3.0) applies monotonic penalty without hard-rejecting profitable trade
    low_opp = xva.evaluate_funding_arb("ETH", quotes, hold_days=14.0, borrow_apr=0.04, adl_scores={"hyperliquid": 0.5})[0]
    w1_opp = xva.evaluate_funding_arb("ETH", quotes, hold_days=14.0, borrow_apr=0.04, adl_scores={"hyperliquid": 1.5})[0]
    w2_opp = xva.evaluate_funding_arb("ETH", quotes, hold_days=14.0, borrow_apr=0.04, adl_scores={"hyperliquid": 2.7})[0]
    assert low_opp.short_adl_band == "low" and low_opp.adl_penalty_ann == 0.0
    assert w1_opp.short_adl_band == "WATCH" and w2_opp.short_adl_band == "WATCH"
    assert 0.0 < w1_opp.adl_penalty_ann < w2_opp.adl_penalty_ann
    assert low_opp.net_ann_edge > w1_opp.net_ann_edge > w2_opp.net_ann_edge


def test_funding_arb_cost_monotonicity():
    base_hl = {"rate": 0.00010, "interval_h": 1, "taker_bp": 4.5, "slippage_bp": 2.0}
    base_bn = {"rate": 0.00010, "interval_h": 8, "taker_bp": 5.0, "slippage_bp": 2.0}

    # Increasing slippage monotonically reduces net edge and increases breakeven days
    edges, bes = [], []
    for slip in (0.0, 2.0, 6.0, 15.0, 40.0):
        q = {"hyperliquid": {**base_hl, "slippage_bp": slip}, "binance": {**base_bn, "slippage_bp": slip}}
        res = xva.evaluate_funding_arb("SOL", q, hold_days=7.0, borrow_apr=0.03, include_rejected=True)
        pair = [o for o in res if o.short_venue == "hyperliquid" and o.long_venue == "binance"][0]
        edges.append(pair.net_ann_edge)
        bes.append(pair.breakeven_days)
    assert all(edges[i] > edges[i + 1] for i in range(len(edges) - 1))
    assert all(bes[i] < bes[i + 1] for i in range(len(bes) - 1))

    # Increasing borrow_apr strictly reduces net edge
    b_edges = []
    for br in (0.0, 0.05, 0.20, 0.50):
        res = xva.evaluate_funding_arb(
            "SOL", {"hyperliquid": base_hl, "binance": base_bn}, hold_days=7.0, borrow_apr=br, include_rejected=True
        )
        pair = [o for o in res if o.short_venue == "hyperliquid"][0]
        b_edges.append(pair.net_ann_edge)
    assert all(b_edges[i] > b_edges[i + 1] for i in range(len(b_edges) - 1))


# ---------------------------------------------------------------------------
# 2. Zero mid-fill L2 basis arb & thin-book partial fill handling
# ---------------------------------------------------------------------------


def test_basis_arb_zero_mid_fills_and_exact_l2_depth_walk():
    # Case A: sell_mid > buy_mid by +10 bp, yet wide bid-ask spreads mean executable touch is inverted!
    # buy_book mid = 100.00 (bid 99.85, ask 100.15)
    # sell_book mid = 100.10 (bid 99.95, ask 100.25)
    # Naive mid-fill claims +10 bp gross; real L2 walk buys @ 100.15 and sells @ 99.95 -> -19.97 bp!
    buy_wide = {"bids": [(99.85, 50.0)], "asks": [(100.15, 50.0)]}
    sell_wide = {"bids": [(99.95, 50.0)], "asks": [(100.25, 50.0)]}
    res_wide = xva.evaluate_basis_arb("ETH", buy_wide, sell_wide, buy_fee_bp=4.5, sell_fee_bp=5.0, size_usd=1000.0)
    assert res_wide.mid_basis_bps == pytest.approx(10.0)
    assert res_wide.buy_vwap == pytest.approx(100.15)
    assert res_wide.sell_vwap == pytest.approx(99.95)
    assert res_wide.gross_bps < 0.0
    assert res_wide.net_bps < res_wide.gross_bps
    assert not res_wide.executable
    assert res_wide.reject_reason == "non_positive_net_edge"
    assert res_wide.max_profitable_buy_usd == 0.0

    # Case B: Exact multi-level synchronous L2 depth walk (unsorted inputs verified too)
    # buy asks: 10 @ 100.0 ($1000), 20 @ 101.0 ($2020)
    # sell bids: 15 @ 102.0, 20 @ 100.5
    # For size_usd = $2010:
    #   Slice 1: 10 qty @ buy 100.0 ($1000), sell 102.0 ($1020)
    #   Slice 2: 5 qty  @ buy 101.0 ($505),  sell 102.0 ($510)
    #   Slice 3: 5 qty  @ buy 101.0 ($505),  sell 100.5 ($502.5)
    # Totals: qty=20, buy=$2010 (vwap=100.5), sell=$2032.5 (vwap=101.625)
    buy_l2 = {"bids": [(99.5, 10.0)], "asks": [(101.0, 20.0), (100.0, 10.0)]}
    sell_l2 = {"bids": [(100.5, 20.0), (102.0, 15.0)], "asks": [(102.5, 10.0)]}
    res = xva.evaluate_basis_arb(
        "BTC", buy_l2, sell_l2, buy_fee_bp=4.5, sell_fee_bp=5.0, size_usd=2010.0, transfer_penalty_bp=3.0
    )
    assert res.fully_filled and not res.is_partial
    assert res.unfilled_usd == 0.0
    assert res.filled_qty == pytest.approx(20.0)
    assert res.filled_buy_usd == pytest.approx(2010.0)
    assert res.filled_sell_usd == pytest.approx(2032.5)
    assert res.buy_vwap == pytest.approx(100.5)
    assert res.sell_vwap == pytest.approx(101.625)
    expected_pnl = 2032.5 * (1.0 - 5.0e-4) - 2010.0 * (1.0 + 4.5e-4 + 3.0e-4)
    assert res.net_pnl_usd == pytest.approx(expected_pnl)
    assert res.net_bps == pytest.approx((expected_pnl / 2010.0) * 1e4)
    assert res.executable
    # Slice 3 had ask 101.0 > bid 100.5 (unprofitable), so max profitable buy depth stops after Slices 1+2 ($1505)
    assert res.max_profitable_buy_usd == pytest.approx(1505.0)


def test_basis_arb_thin_book_partial_fills_and_cost_monotonicity():
    # Thin buy book: only 4 units @ 100 = $400 vs requested $1,000
    buy_thin = {"bids": [(99.0, 10.0)], "asks": [(100.0, 4.0)]}
    sell_deep = {"bids": [(101.0, 100.0)], "asks": [(101.5, 100.0)]}
    r1 = xva.evaluate_basis_arb("SOL", buy_thin, sell_deep, buy_fee_bp=4.5, sell_fee_bp=5.0, size_usd=1000.0)
    assert r1.is_partial and not r1.fully_filled
    assert r1.filled_qty == pytest.approx(4.0)
    assert r1.filled_buy_usd == pytest.approx(400.0)
    assert r1.unfilled_usd == pytest.approx(600.0)
    assert r1.fill_ratio == pytest.approx(0.4)
    assert r1.executable

    # Thin sell book caps matched base quantity (delta-neutrality): 3 units on sell bid vs 50 on buy ask
    buy_deep = {"bids": [(99.0, 50.0)], "asks": [(100.0, 50.0)]}
    sell_thin = {"bids": [(101.0, 3.0)], "asks": [(101.5, 50.0)]}
    r2 = xva.evaluate_basis_arb("SOL", buy_deep, sell_thin, buy_fee_bp=4.5, sell_fee_bp=5.0, size_usd=1000.0)
    assert r2.is_partial and not r2.fully_filled
    assert r2.filled_qty == pytest.approx(3.0)
    assert r2.filled_buy_usd == pytest.approx(300.0)
    assert r2.unfilled_usd == pytest.approx(700.0)

    # Empty side -> zero fill, full unfilled_usd, non-executable
    empty_ask = {"bids": [(99.0, 10.0)], "asks": []}
    r_empty = xva.evaluate_basis_arb("SOL", empty_ask, sell_deep, buy_fee_bp=4.5, sell_fee_bp=5.0, size_usd=500.0)
    assert r_empty.filled_qty == 0.0 and r_empty.unfilled_usd == pytest.approx(500.0)
    assert not r_empty.executable and r_empty.reject_reason == "no_liquidity"

    # Crossed book is rejected as corrupted input
    with pytest.raises(ValueError, match="crossed"):
        xva.evaluate_basis_arb("SOL", {"bids": [(101.0, 5.0)], "asks": [(100.0, 5.0)]}, sell_deep, 4.5, 5.0, 100.0)

    # Cost monotonicity in size_usd, fees, and transfer_penalty_bp
    tiered_buy = {"bids": [(99.0, 100.0)], "asks": [(100.0, 5.0), (100.5, 5.0), (101.5, 10.0)]}
    tiered_sell = {"bids": [(102.0, 5.0), (101.2, 5.0), (100.2, 10.0)], "asks": [(102.5, 100.0)]}
    size_nets = [
        xva.evaluate_basis_arb("SOL", tiered_buy, tiered_sell, 4.5, 5.0, sz, transfer_penalty_bp=2.0).net_bps
        for sz in (300.0, 500.0, 1000.0, 1800.0)
    ]
    assert all(size_nets[i] >= size_nets[i + 1] for i in range(len(size_nets) - 1))
    assert size_nets[0] > size_nets[-1]

    xfer_nets = [
        xva.evaluate_basis_arb("SOL", tiered_buy, tiered_sell, 4.5, 5.0, 500.0, transfer_penalty_bp=tp).net_bps
        for tp in (0.0, 5.0, 15.0, 50.0)
    ]
    assert all(xfer_nets[i] > xfer_nets[i + 1] for i in range(len(xfer_nets) - 1))


# ---------------------------------------------------------------------------
# 3. Convex / greedy multi-venue smart order router (SOR)
# ---------------------------------------------------------------------------


def test_smart_router_beats_best_single_venue_and_respects_caps_and_fees():
    # Three venues with overlapping L2 depth: splitting across venues strictly beats every single venue
    books = {
        "hyperliquid": {
            "bids": [(99.90, 4.0), (99.40, 10.0)],
            "asks": [(100.10, 4.0), (100.80, 10.0)],
        },
        "binance": {
            "bids": [(99.92, 5.0), (99.30, 10.0)],
            "asks": [(100.12, 5.0), (100.90, 10.0)],
        },
        "deribit": {
            "bids": [(99.88, 6.0), (99.50, 10.0)],
            "asks": [(100.11, 6.0), (100.60, 10.0)],
        },
    }
    fees = {"hyperliquid": 4.5, "binance": 5.0, "deribit": 3.5}

    # BUY 10 units: router takes 6 @ deribit (eff 100.1450385) + 4 @ hyperliquid (eff 100.145045)
    # Any single venue has to walk into its 100.60+ second level!
    res_buy = xva.smart_route_order("buy", 10.0, books, fees, venue_caps_qty=None)
    assert res_buy.fully_filled and res_buy.filled_qty == pytest.approx(10.0)
    assert res_buy.savings_vs_best_single_bps is not None and res_buy.savings_vs_best_single_bps > 15.0
    assert res_buy.effective_all_in_price < res_buy.best_single_venue_all_in_price
    assert res_buy.allocations["deribit"].qty == pytest.approx(6.0)
    assert res_buy.allocations["hyperliquid"].qty == pytest.approx(4.0)
    assert res_buy.allocations["binance"].qty == pytest.approx(0.0)

    # SELL 10 units: router takes top bids across binance (5) + hyperliquid (4) + deribit (1)
    res_sell = xva.smart_route_order("sell", 10.0, books, fees, venue_caps_qty=None)
    assert res_sell.fully_filled and res_sell.filled_qty == pytest.approx(10.0)
    assert res_sell.savings_vs_best_single_bps is not None and res_sell.savings_vs_best_single_bps > 15.0
    assert res_sell.effective_all_in_price > res_sell.best_single_venue_all_in_price

    # Venue caps strictly enforced (even when deribit is cheapest)
    caps = {"deribit": 2.5, "hyperliquid": 3.0, "binance": 10.0}
    res_capped = xva.smart_route_order("buy", 10.0, books, fees, venue_caps_qty=caps)
    assert res_capped.fully_filled
    for v, cap in caps.items():
        assert res_capped.allocations[v].qty <= cap + 1e-12
    assert res_capped.allocations["deribit"].qty == pytest.approx(2.5)
    assert res_capped.allocations["deribit"].capped
    assert res_capped.allocations["hyperliquid"].qty == pytest.approx(3.0)
    assert res_capped.allocations["hyperliquid"].capped
    assert res_capped.allocations["binance"].qty == pytest.approx(4.5)
    assert res_capped.effective_all_in_price >= res_buy.effective_all_in_price  # tighter caps cannot improve optimum

    # Fee trade-off: venue A has lower raw ask (100.00 vs 100.02) yet higher fee (20 bp vs 2 bp) -> B is cheaper all-in!
    fee_books = {
        "venue_a": {"bids": [(99.9, 10.0)], "asks": [(100.00, 10.0)]},  # eff buy = 100.20
        "venue_b": {"bids": [(99.9, 10.0)], "asks": [(100.02, 10.0)]},  # eff buy = 100.04
    }
    res_fee = xva.smart_route_order("buy", 5.0, fee_books, {"venue_a": 20.0, "venue_b": 2.0}, None)
    assert res_fee.allocations["venue_b"].qty == pytest.approx(5.0)
    assert res_fee.allocations["venue_a"].qty == pytest.approx(0.0)
    assert res_fee.savings_vs_best_single_bps == pytest.approx(0.0)

    # Combined caps smaller than target -> clean partial fill with exact unfilled_qty
    res_part = xva.smart_route_order("buy", 10.0, books, fees, {"deribit": 2.0, "hyperliquid": 1.0, "binance": 0.0})
    assert not res_part.fully_filled
    assert res_part.filled_qty == pytest.approx(3.0)
    assert res_part.unfilled_qty == pytest.approx(7.0)
    assert res_part.allocations["binance"].qty == 0.0


def test_smart_router_randomized_kkt_optimality_and_cost_monotonicity():
    rng = np.random.default_rng(20261122)
    venue_names = ["hyperliquid", "binance", "okx", "bybit", "deribit"]

    for trial in range(30):
        side = "buy" if trial % 2 == 0 else "sell"
        v_books = {}
        v_fees = {}
        v_caps = {}
        total_avail = 0.0
        for v in venue_names:
            mid = 100.0 + float(rng.normal(0.0, 0.08))
            bid_pxs = np.cumsum(rng.uniform(0.02, 0.25, size=5))
            ask_pxs = np.cumsum(rng.uniform(0.02, 0.25, size=5))
            bids = [(round(mid - d, 4), round(float(rng.uniform(1.0, 12.0)), 3)) for d in bid_pxs]
            asks = [(round(mid + d, 4), round(float(rng.uniform(1.0, 12.0)), 3)) for d in ask_pxs]
            v_books[v] = {"bids": bids, "asks": asks}
            v_fees[v] = float(rng.uniform(1.0, 12.0))
            depth = sum(q for _, q in (asks if side == "buy" else bids))
            cap = float(rng.uniform(0.3, 1.3)) * depth
            v_caps[v] = cap
            total_avail += min(depth, cap)

        target_qty = float(rng.uniform(0.15, 0.85)) * total_avail
        res = xva.smart_route_order(side, target_qty, v_books, v_fees, v_caps)

        # 1. Exact quantity conservation & strict cap adherence
        assert res.fully_filled
        assert sum(s.qty for s in res.allocations.values()) == pytest.approx(target_qty, rel=1e-9, abs=1e-9)
        for v in venue_names:
            assert 0.0 <= res.allocations[v].qty <= v_caps[v] + 1e-9

        # 2. Strictly beats or matches EVERY feasible single venue
        if res.best_single_venue is not None:
            assert res.savings_vs_best_single_bps is not None
            assert res.savings_vs_best_single_bps >= -1e-12
            if side == "buy":
                assert res.effective_all_in_price <= res.best_single_venue_all_in_price + 1e-12
            else:
                assert res.effective_all_in_price >= res.best_single_venue_all_in_price - 1e-12

        # 3. Verify cost monotonicity wrt target_qty (larger order cannot have strictly better marginal all-in price)
        smaller_qty = 0.5 * target_qty
        res_small = xva.smart_route_order(side, smaller_qty, v_books, v_fees, v_caps)
        if side == "buy":
            assert res.effective_all_in_price >= res_small.effective_all_in_price - 1e-12
        else:
            assert res.effective_all_in_price <= res_small.effective_all_in_price + 1e-12

        # 4. Verify cost monotonicity wrt venue fees (doubling all fees strictly worsens all-in price)
        higher_fees = {v: f + 5.0 for v, f in v_fees.items()}
        res_hi_fee = xva.smart_route_order(side, target_qty, v_books, higher_fees, v_caps)
        if side == "buy":
            assert res_hi_fee.total_all_in_usd > res.total_all_in_usd
        else:
            assert res_hi_fee.total_all_in_usd < res.total_all_in_usd


# ---------------------------------------------------------------------------
# 4. Pure panel signals: parity, hysteresis, ADL gate, lookahead & shuffle tests
# ---------------------------------------------------------------------------


def _synthetic_funding_panel(n_bars: int = 260, seed: int = 42, persistence: float = 0.92):
    """Build a synthetic 2-venue (HL 1h vs Binance 8h), 4-coin funding panel with persistent regime spread."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2025-01-01", periods=n_bars, freq="1D")
    coins = ["BTC", "ETH", "SOL", "DOGE"]

    # Persistent AR(1) annualised funding spreads per coin
    hl_rates = np.zeros((n_bars, len(coins)), dtype=float)
    bn_rates = np.zeros((n_bars, len(coins)), dtype=float)

    for ci in range(len(coins)):
        base_ann = 0.1095  # 10.95%/yr floor
        spread_ann = 0.0
        for t in range(n_bars):
            spread_ann = persistence * spread_ann + float(rng.normal(0.0, 0.22))
            hl_ann = base_ann + 0.5 * spread_ann + float(rng.normal(0.0, 0.03))
            bn_ann = base_ann - 0.5 * spread_ann + float(rng.normal(0.0, 0.03))
            # Convert back to each venue's own native per-interval clock (1h vs 8h)
            hl_rates[t, ci] = hl_ann / (24.0 * 365.0)
            bn_rates[t, ci] = bn_ann / (3.0 * 365.0)

    frames = {
        "hyperliquid": pd.DataFrame(hl_rates, index=idx, columns=coins),
        "binance": pd.DataFrame(bn_rates, index=idx, columns=coins),
    }
    interval_map = {"hyperliquid": 1, "binance": 8}
    return frames, interval_map


def test_causal_panel_1h_vs_8h_parity_hysteresis_and_adl_exit():
    idx = pd.date_range("2025-01-01", periods=10, freq="1D")

    # 1. Equal annualised carry (1 bp/1h vs 8 bp/8h) -> strictly flat
    eq_frames = {
        "hyperliquid": pd.DataFrame({"BTC": np.full(10, 0.0001)}, index=idx),
        "binance": pd.DataFrame({"BTC": np.full(10, 0.0008)}, index=idx),
    }
    sig_eq = xva.causal_funding_arb_signals(
        eq_frames, {"hyperliquid": 1, "binance": 8}, cost_bp=20.0, entry_ann=0.05, exit_ann=0.01
    )
    assert (sig_eq.to_numpy() == 0.0).all()

    # 2. Hysteresis deadband & ADL HIGH forced exit
    # cost_bp=27 bp over hold_days=7 -> amortised hurdle = 0.1407857/yr
    # entry_ann=0.05 -> enter iff gross spread > 0.1907857/yr
    # exit_ann=0.03 -> stay in while gross spread >= 0.03/yr; exit only below 0.03/yr
    # Spread trajectory (annualised HL - BN):
    # t=0: 0.10 (below entry -> flat)
    # t=1: 0.30 (above entry -> enter SHORT HL / LONG BN)
    # t=2: 0.12 (inside deadband [0.03, 0.19] -> HOLD!)
    # t=3: 0.05 (still >= exit 0.03 -> HOLD!)
    # t=4: 0.02 (below exit 0.03 -> EXIT to flat!)
    # t=5: 0.12 (still below entry 0.19 -> STAY FLAT!)
    # t=6: 0.35 (above entry -> re-enter)
    # t=7: 0.35 but ADL spikes to HIGH (3.2) -> forced EXIT to flat!
    spreads = np.array([0.10, 0.30, 0.12, 0.05, 0.02, 0.12, 0.35, 0.35, 0.35, 0.01])
    hl_df = pd.DataFrame({"BTC": (0.10 + spreads) / (24.0 * 365.0)}, index=idx)
    bn_df = pd.DataFrame({"BTC": np.full(10, 0.10 / (3.0 * 365.0))}, index=idx)
    adl_hl = pd.DataFrame({"BTC": [0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 3.2, 0.1, 0.1]}, index=idx)

    sig = xva.causal_funding_arb_signals(
        {"hyperliquid": hl_df, "binance": bn_df},
        {"hyperliquid": 1, "binance": 8},
        cost_bp=27.0,
        entry_ann=0.05,
        exit_ann=0.03,
        hold_days=7.0,
        adl_frames={"hyperliquid": adl_hl},
    )
    hl_w = sig[("hyperliquid", "BTC")].tolist()
    bn_w = sig[("binance", "BTC")].tolist()
    expected_hl = [0.0, -1.0, -1.0, -1.0, 0.0, 0.0, -1.0, 0.0, -1.0, 0.0]
    assert hl_w == expected_hl
    assert bn_w == [-x for x in expected_hl]
    # Exact per-coin dollar neutrality on every bar
    assert np.allclose(sig.xs("BTC", level="coin", axis=1).sum(axis=1).to_numpy(), 0.0)

    # 3. Cost monotonicity on panel signals: higher cost_bp monotonically reduces/preserves active bars
    frames, imap = _synthetic_funding_panel(n_bars=180, seed=11)
    active_counts = []
    for c_bp in (0.0, 20.0, 60.0, 150.0):
        s = xva.causal_funding_arb_signals(frames, imap, cost_bp=c_bp, entry_ann=0.05, exit_ann=0.02, lookback_bars=3)
        active_counts.append(int((s.abs().sum(axis=1) > 0).sum()))
    assert all(active_counts[i] >= active_counts[i + 1] for i in range(len(active_counts) - 1))
    assert active_counts[0] > active_counts[-1]

    # Inverted hysteresis rejected
    with pytest.raises(ValueError, match="hysteresis"):
        xva.causal_funding_arb_signals(frames, imap, cost_bp=20.0, entry_ann=0.02, exit_ann=0.05)


@pytest.mark.parametrize("lookback,lag", [(1, 0), (5, 0), (7, 1)])
def test_lookahead_invariance_bit_for_bit_truncation_and_future_mutation(lookback, lag):
    """Bit-for-bit Lookahead Shuffling Test (GROUND_TRUTH.md §0.2, §6.5):
    Truncating OR aggressively mutating all bars strictly after `cutoff` must leave
    every signal row at index <= `cutoff` bit-for-bit identical."""
    frames, imap = _synthetic_funding_panel(n_bars=200, seed=2026)
    base = xva.causal_funding_arb_signals(
        frames,
        imap,
        cost_bp=27.0,
        entry_ann=0.08,
        exit_ann=0.02,
        lookback_bars=lookback,
        signal_lag=lag,
    )
    assert (base.abs().sum(axis=1) > 0).sum() > 20  # ensure non-trivial signal activity

    rng = np.random.default_rng(999 + lookback * 10 + lag)
    for cut in (40, 100, 155):
        # A. Prefix truncation invariance
        trunc_frames = {v: df.iloc[: cut + 1].copy() for v, df in frames.items()}
        sig_trunc = xva.causal_funding_arb_signals(
            trunc_frames,
            imap,
            cost_bp=27.0,
            entry_ann=0.08,
            exit_ann=0.02,
            lookback_bars=lookback,
            signal_lag=lag,
        )
        pd.testing.assert_frame_equal(base.iloc[: cut + 1], sig_trunc, check_exact=True)

        # B. Aggressive future perturbation (extreme shocks, sign flips, NaNs after `cut`)
        mut_frames = {v: df.copy(deep=True) for v, df in frames.items()}
        tail = len(next(iter(mut_frames.values()))) - (cut + 1)
        for v, df in mut_frames.items():
            shock = rng.normal(0.0, 0.05, size=(tail, df.shape[1]))
            df.iloc[cut + 1 :] = -5.0 * df.iloc[cut + 1 :].to_numpy() + shock
            df.iloc[cut + 2, 0] = np.nan
        sig_mut = xva.causal_funding_arb_signals(
            mut_frames,
            imap,
            cost_bp=27.0,
            entry_ann=0.08,
            exit_ann=0.02,
            lookback_bars=lookback,
            signal_lag=lag,
        )
        pd.testing.assert_frame_equal(base.iloc[: cut + 1], sig_mut.iloc[: cut + 1], check_exact=True)


def test_shuffled_labels_produce_near_zero_edge():
    """Shuffled-label null control (GROUND_TRUTH.md §5, §6.5):
    Permuting time order on a zero-mean persistent funding spread destroys real carry:
      1. Re-running `causal_funding_arb_signals` on shuffled bars yields near-zero funding PnL
         and negative net PnL after costs (a lookahead bug would still profit here).
      2. Permuting forward funding labels against fixed real signals also collapses funding PnL
         near zero, with real persistent carry beating the null distribution by > +5 sd."""
    rng_gen = np.random.default_rng(77)
    n_bars = 400
    idx = pd.date_range("2025-01-01", periods=n_bars, freq="1D")
    coins = ["BTC", "ETH", "SOL", "DOGE"]

    # Zero-mean persistent AR(1) annualised spreads so time-shuffled expectation is strictly 0
    hl_rates = np.zeros((n_bars, len(coins)), dtype=float)
    bn_rates = np.zeros((n_bars, len(coins)), dtype=float)
    for ci in range(len(coins)):
        spread = np.zeros(n_bars, dtype=float)
        for t in range(1, n_bars):
            spread[t] = 0.93 * spread[t - 1] + float(rng_gen.normal(0.0, 0.22))
        spread -= float(np.mean(spread))  # exact zero sample mean per coin
        base_ann = 0.1095
        hl_rates[:, ci] = (base_ann + 0.5 * spread) / (24.0 * 365.0)
        bn_rates[:, ci] = (base_ann - 0.5 * spread) / (3.0 * 365.0)

    frames = {
        "hyperliquid": pd.DataFrame(hl_rates, index=idx, columns=coins),
        "binance": pd.DataFrame(bn_rates, index=idx, columns=coins),
    }
    imap = {"hyperliquid": 1, "binance": 8}

    sig = xva.causal_funding_arb_signals(
        frames,
        imap,
        cost_bp=27.0,
        entry_ann=0.08,
        exit_ann=0.02,
        hold_days=7.0,
        lookback_bars=3,
    )
    real_bt = xva.simulate_funding_arb_pnl(sig, frames, imap, cost_bp=27.0, bar_hours=24.0)
    real_net_total = float(real_bt["net"].sum())
    real_fund_total = float(real_bt["funding_pnl"].sum())
    assert real_net_total > 0.25  # strong genuine carry on persistent spread

    rng = np.random.default_rng(12345)
    fixed_sig_shuf_fund = []
    rerun_shuf_fund = []
    rerun_shuf_net = []

    for _ in range(40):
        perm = rng.permutation(n_bars)
        shuf_frames = {
            v: pd.DataFrame(df.to_numpy()[perm], index=idx, columns=df.columns)
            for v, df in frames.items()
        }
        # Control 1: fixed real signal evaluated against shuffled forward funding labels
        bt_fixed = xva.simulate_funding_arb_pnl(sig, shuf_frames, imap, cost_bp=27.0, bar_hours=24.0)
        fixed_sig_shuf_fund.append(float(bt_fixed["funding_pnl"].sum()))

        # Control 2: causal signal re-computed directly on shuffled time order (detects any lookahead)
        sig_shuf = xva.causal_funding_arb_signals(
            shuf_frames,
            imap,
            cost_bp=27.0,
            entry_ann=0.08,
            exit_ann=0.02,
            hold_days=7.0,
            lookback_bars=3,
        )
        bt_rerun = xva.simulate_funding_arb_pnl(sig_shuf, shuf_frames, imap, cost_bp=27.0, bar_hours=24.0)
        rerun_shuf_fund.append(float(bt_rerun["funding_pnl"].sum()))
        rerun_shuf_net.append(float(bt_rerun["net"].sum()))

    mean_fixed = float(np.mean(fixed_sig_shuf_fund))
    sd_fixed = float(np.std(fixed_sig_shuf_fund, ddof=1))
    mean_rerun_fund = float(np.mean(rerun_shuf_fund))
    sd_rerun_fund = float(np.std(rerun_shuf_fund, ddof=1))
    mean_rerun_net = float(np.mean(rerun_shuf_net))

    # Shuffled labels produce near-zero expected edge; real carry beats null by > 5 sd
    assert abs(mean_fixed) < 0.05 * real_fund_total
    assert real_fund_total > mean_fixed + 5.0 * sd_fixed
    assert abs(mean_rerun_fund) < 0.05 * real_fund_total
    assert mean_rerun_net <= 0.0
    assert real_fund_total > mean_rerun_fund + 5.0 * sd_rerun_fund

    # Independent white-noise funding panel (persistence=0.0) also produces zero/negative net carry
    noise_frames, noise_imap = _synthetic_funding_panel(n_bars=400, seed=314, persistence=0.0)
    noise_sig = xva.causal_funding_arb_signals(
        noise_frames, noise_imap, cost_bp=27.0, entry_ann=0.05, exit_ann=0.01, lookback_bars=1
    )
    noise_bt = xva.simulate_funding_arb_pnl(noise_sig, noise_frames, noise_imap, cost_bp=27.0, bar_hours=24.0)
    assert float(noise_bt["net"].sum()) <= 0.05


def test_module_safety_boundaries_no_network_keys_or_signing():
    src = open(xva.__file__, encoding="utf-8").read()
    for forbidden in ("import requests", "import urllib", "import http", "import ccxt", "import socket", "AGENT_KEY", "sign_", "/exchange"):
        assert forbidden not in src
