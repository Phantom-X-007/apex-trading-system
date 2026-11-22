"""Offline deterministic test suite for `apex/strategies/prediction_market_arb.py`
(`docs/pending/STRAT_PREDICTION_MARKET_ARB.md`, Frontier Edge #8).

Covers:
  1. Kalshi exact quadratic cent-rounded taker fee (peaking strictly at P = 0.50, exact symmetry,
     no IEEE-754 float ceil artifacts) & Polymarket symmetric CTF fee model.
  2. Multi-Outcome Dutch-Book & NegRisk complement arbitrage:
       - Fair mutually exclusive bundle (sum == 1.0) returns executable=False.
       - Deliberate mispriced bundle (sum == 0.94) walks multi-level finite L2 depth, stops
         before losing deep levels, caps at max_size_usd, and matches analytical net profit & ROE.
       - MINT_SELL_ALL bundle (sum of bids > 1.0) works symmetrically.
       - Stale, future-dated, skewed, thin, and crossed books are strictly rejected.
       - Annualized ROE gating rejects low-yield long-lockup bundles.
  3. Cross-Venue Identical-Event Spread Arbitrage (Polymarket vs. Kalshi):
       - Rejects when Kalshi quadratic fees + resolution_risk_bp exceed gross spread.
       - Executes accurately on finite multi-level L2 books when spread clears all costs.
       - Enforces strict cross-venue timestamp skew and freshness limits.
       - complement_l2_book exact YES -> NO book mapping.
  4. Crypto-Barrier Binary vs. Deribit Options Parity:
       - Exact One-Touch mathematical dominance: P_touch > P_digital for identical OTM barriers
         (both above and below, zero and positive interest rates).
       - Reflection-principle boundary limits: P_touch(S == B) == 1.0 and
         P_digital(S == K, r=0, sigma->0) -> 0.5.
       - Exact call-spread / put-spread convexity sandwich (lower <= fair <= upper) and
         exact semi-static reflection identity 2*Digital(B) +/- Vanilla(B)/B == P_touch (r=0).
       - Deep-OTM numerical overflow resistance (zero NaN/Inf).
       - Dislocation detector executes strictly against pm_yes_bid / pm_yes_ask (never mid)
         and rejects within replication_cost_bp.
  5. Strictly Causal Stream Evaluator:
       - Anti-double-counting of unchanged repeated orderbook snapshots.
       - Out-of-order and future-dated frame rejection.
       - MANDATORY lookahead shuffling test (GROUND_TRUTH.md §0.2, §6.5): scrambling/mutating
         future frames (> t0) leaves every decision and cumulative PnL at <= t0 bit-for-bit identical.
       - 100% JSON-safe finite output verification (`json.dumps(..., allow_nan=False)`).
  6. Static AST Zero-Network / Zero-Signing / Zero-I/O Safety Audit.
"""
from __future__ import annotations

import ast
import copy
import json
import math
from pathlib import Path

import numpy as np
import pytest

from apex.strategies import prediction_market_arb as PMA


# ---------------------------------------------------------------------------
# 1. Venue Fee Models (Kalshi Quadratic Cent-Ceiling & Polymarket CTF)
# ---------------------------------------------------------------------------
def test_kalshi_quadratic_fee_peaks_at_half_and_is_symmetric_without_float_artifacts():
    # Exact cent arithmetic: 0.07 * 100 * 0.50 * 0.50 = 1.75 (must NOT round up to 1.76!)
    assert PMA.kalshi_fee_usd(0.50, contracts=100.0) == 1.75

    # Strict quadratic peak at P = 0.50 across dense probability grid:
    # - Unrounded quadratic fee is strictly maximized at P = 0.50 for any contracts > 0
    # - Cent-rounded fee at 10,000 contracts separates 0.49 ($174.93) < 0.50 ($175.00) strictly
    # - Cent-rounded fee at 1,000 contracts has exact ceil_cent(17.493) == 17.50 <= peak
    grid = [round(i / 100.0, 2) for i in range(1, 100)]
    peak_10k = PMA.kalshi_fee_usd(0.50, contracts=10_000.0)
    peak_raw = PMA.kalshi_fee_usd(0.50, contracts=1.0, round_to_cent=False)
    peak_1k = PMA.kalshi_fee_usd(0.50, contracts=1_000.0)
    assert peak_10k == 175.00
    assert peak_1k == 17.50
    for p in grid:
        f_10k = PMA.kalshi_fee_usd(p, contracts=10_000.0)
        f_raw = PMA.kalshi_fee_usd(p, contracts=1.0, round_to_cent=False)
        f_1k = PMA.kalshi_fee_usd(p, contracts=1_000.0)
        assert f_1k <= peak_1k
        if p == 0.50:
            assert f_10k == peak_10k
            assert f_raw == peak_raw
        else:
            assert f_10k < peak_10k, f"Expected 10k fee at {p} ({f_10k}) < peak at 0.50 ({peak_10k})"
            assert f_raw < peak_raw, f"Expected raw fee at {p} ({f_raw}) < peak at 0.50 ({peak_raw})"

    # Exact YES/NO symmetry: fee(P) == fee(1 - P)
    for p in (0.01, 0.07, 0.15, 0.33, 0.42, 0.50):
        assert PMA.kalshi_fee_usd(p, contracts=250.0) == PMA.kalshi_fee_usd(round(1.0 - p, 2), contracts=250.0)

    # Single-contract ceil_cent behavior: 0.07 * 1 * 0.5 * 0.5 = 0.0175 -> $0.02
    assert PMA.kalshi_fee_usd(0.50, contracts=1.0) == 0.02
    # 0.07 * 1 * 0.1 * 0.9 = 0.0063 -> $0.01
    assert PMA.kalshi_fee_usd(0.10, contracts=1.0) == 0.01

    # Boundary zeros
    assert PMA.kalshi_fee_usd(0.0, contracts=100.0) == 0.0
    assert PMA.kalshi_fee_usd(1.0, contracts=100.0) == 0.0
    assert PMA.kalshi_fee_usd(0.50, contracts=0.0) == 0.0
    assert PMA.kalshi_fee_usd(0.50, contracts=100.0, fee_mult=0.0) == 0.0

    # Invalid inputs raise ValueError
    with pytest.raises(ValueError):
        PMA.kalshi_fee_usd(-0.01)
    with pytest.raises(ValueError):
        PMA.kalshi_fee_usd(1.01)
    with pytest.raises(ValueError):
        PMA.kalshi_fee_usd(0.50, contracts=-5.0)


def test_polymarket_fee_tiers_and_symmetry():
    # Default zero-fee standard CLOB market
    assert PMA.polymarket_fee_usd(0.50, contracts=500.0) == 0.0

    # Symmetric CTF min(P, 1-P) fee tier
    assert PMA.polymarket_fee_usd(0.20, contracts=100.0, fee_rate=0.02) == pytest.approx(0.40)
    assert PMA.polymarket_fee_usd(0.80, contracts=100.0, fee_rate=0.02) == pytest.approx(0.40)
    assert PMA.polymarket_fee_usd(0.50, contracts=100.0, fee_rate=0.02) == pytest.approx(1.00)
    assert PMA.polymarket_fee_usd(0.50, contracts=100.0, fee_rate=0.02) > PMA.polymarket_fee_usd(
        0.10, contracts=100.0, fee_rate=0.02
    )

    # Alternative sensitivity modes
    assert PMA.polymarket_fee_usd(0.50, contracts=100.0, fee_rate=0.02, fee_mode="quadratic") == pytest.approx(0.50)
    assert PMA.polymarket_fee_usd(0.80, contracts=100.0, fee_rate=0.02, fee_mode="notional") == pytest.approx(1.60)
    with pytest.raises(ValueError):
        PMA.polymarket_fee_usd(0.50, 10.0, 0.01, fee_mode="invalid")


# ---------------------------------------------------------------------------
# 2. Pillar 1: Multi-Outcome Dutch-Book & NegRisk Complement Arb
# ---------------------------------------------------------------------------
def test_dutch_book_fair_bundle_sum_one_returns_not_executable():
    # 3 mutually exclusive outcomes with ask sum == 1.00 and bid sum == 0.97
    books = {
        "A": {"bids": [(0.49, 1000.0)], "asks": [(0.50, 1000.0)], "timestamp_ms": 10_000},
        "B": {"bids": [(0.29, 1000.0)], "asks": [(0.30, 1000.0)], "timestamp_ms": 10_200},
        "C": {"bids": [(0.19, 1000.0)], "asks": [(0.20, 1000.0)], "timestamp_ms": 10_500},
    }
    res = PMA.detect_dutch_book_arb(books, resolution_days=30.0)
    assert res["executable"] is False
    assert res["direction"] == "NONE"
    assert res["executable_contracts"] == 0.0
    assert res["executable_size_usd"] == 0.0
    assert res["net_profit_usd"] == 0.0
    assert res["ann_roe"] == 0.0
    assert res["top_of_book_ask_sum"] == pytest.approx(1.0)
    assert res["reject_reason"] == "no_positive_edge"
    json.dumps(res, allow_nan=False)


def test_dutch_book_mispriced_094_walks_finite_l2_depth_and_computes_exact_profit_and_roe():
    # 3 mutually exclusive outcomes with multi-level L2 asks:
    #   Level 1 (0..500):   0.30 + 0.31 + 0.33 = 0.94  (marginal profit +0.06/bundle)
    #   Level 2 (500..800): 0.31 + 0.32 + 0.34 = 0.97  (marginal profit +0.03/bundle)
    #   Level 3 (800..1500): 0.34 + 0.34 + 0.35 = 1.03 (marginal LOSS   -0.03/bundle -> MUST STOP at 800!)
    books = {
        "CAND_A": {
            "bids": [(0.29, 1000.0)],
            "asks": [(0.30, 500.0), (0.31, 300.0), (0.34, 700.0)],
            "timestamp_ms": 20_000,
        },
        "CAND_B": {
            "bids": [(0.30, 1000.0)],
            "asks": [(0.31, 500.0), (0.32, 300.0), (0.34, 700.0)],
            "timestamp_ms": 20_500,
        },
        "CAND_C": {
            "bids": [(0.32, 1000.0)],
            "asks": [(0.33, 500.0), (0.34, 300.0), (0.35, 700.0)],
            "timestamp_ms": 21_000,
        },
    }
    res = PMA.detect_dutch_book_arb(
        books,
        resolution_days=30.0,
        fee_fn=None,
        max_size_usd=10_000.0,
        min_ann_roe=0.10,
        max_skew_ms=2_000,
    )
    assert res["executable"] is True
    assert res["direction"] == "BUY_ALL_BUNDLE"
    # Must stop strictly at Q = 800 (NOT consume losing Level 3!)
    assert res["executable_contracts"] == pytest.approx(800.0)
    expected_capital = 500.0 * 0.94 + 300.0 * 0.97  # 470 + 291 = 761.0
    expected_profit = 800.0 - expected_capital       # 39.0
    expected_simple_roe = expected_profit / expected_capital
    expected_ann_roe = expected_simple_roe * (365.0 / 30.0)

    assert res["executable_size_usd"] == pytest.approx(expected_capital, rel=1e-12)
    assert res["net_profit_usd"] == pytest.approx(expected_profit, rel=1e-12)
    assert res["simple_roe"] == pytest.approx(expected_simple_roe, rel=1e-12)
    assert res["ann_roe"] == pytest.approx(expected_ann_roe, rel=1e-12)
    assert res["bundle_sum_price"] == pytest.approx(expected_capital / 800.0, rel=1e-12)
    assert len(res["legs"]) == 3
    assert all(leg["levels_consumed"] == 2 for leg in res["legs"])

    # Now verify capital cap binding strictly below depth (max_size_usd = 470.0 -> exact Q = 500.0)
    res_capped = PMA.detect_dutch_book_arb(
        books, resolution_days=30.0, max_size_usd=470.0, min_ann_roe=0.10
    )
    assert res_capped["executable"] is True
    assert res_capped["executable_contracts"] == pytest.approx(500.0, rel=1e-9)
    assert res_capped["executable_size_usd"] == pytest.approx(470.0, rel=1e-9)
    assert res_capped["net_profit_usd"] == pytest.approx(30.0, rel=1e-9)
    assert res_capped["ann_roe"] == pytest.approx((30.0 / 470.0) * (365.0 / 30.0), rel=1e-9)
    json.dumps(res, allow_nan=False)


def test_dutch_book_mint_sell_all_and_rejection_guards():
    # MINT_SELL_ALL: sum of bids == 1.06 > 1.00 across 3 outcomes
    books_sell = {
        "X": {"bids": [(0.42, 400.0), (0.39, 400.0)], "asks": [(0.45, 400.0)], "timestamp_ms": 50_000},
        "Y": {"bids": [(0.34, 400.0), (0.31, 400.0)], "asks": [(0.37, 400.0)], "timestamp_ms": 50_100},
        "Z": {"bids": [(0.30, 400.0), (0.28, 400.0)], "asks": [(0.33, 400.0)], "timestamp_ms": 50_200},
    }
    res_sell = PMA.detect_dutch_book_arb(books_sell, resolution_days=15.0, min_ann_roe=0.10)
    assert res_sell["executable"] is True
    assert res_sell["direction"] == "MINT_SELL_ALL"
    # Level 1 bids sum = 1.06 (+0.06), Level 2 bids sum = 0.98 (-0.02) -> stop strictly at 400
    assert res_sell["executable_contracts"] == pytest.approx(400.0)
    assert res_sell["executable_size_usd"] == pytest.approx(400.0)
    assert res_sell["net_profit_usd"] == pytest.approx(24.0)
    assert res_sell["ann_roe"] == pytest.approx((24.0 / 400.0) * (365.0 / 15.0))

    # Skewed timestamps (> max_skew_ms) must be rejected
    books_skew = copy.deepcopy(books_sell)
    books_skew["Z"]["timestamp_ms"] = 55_000  # 5000ms skew > 2000ms
    res_skew = PMA.detect_dutch_book_arb(books_skew, resolution_days=15.0, max_skew_ms=2000)
    assert res_skew["executable"] is False
    assert res_skew["reject_reason"] == "timestamp_skew_exceeded"

    # Stale books relative to as_of_ms must be rejected
    res_stale = PMA.detect_dutch_book_arb(
        books_sell, resolution_days=15.0, as_of_ms=60_000, max_age_ms=2000
    )
    assert res_stale["executable"] is False
    assert res_stale["reject_reason"] == "stale_book"

    # Future-dated books relative to as_of_ms must be rejected
    res_future = PMA.detect_dutch_book_arb(
        books_sell, resolution_days=15.0, as_of_ms=50_050, max_age_ms=2000
    )
    assert res_future["executable"] is False
    assert res_future["reject_reason"] == "future_timestamp"

    # Thin book (missing bids on one outcome and unprofitable asks) must be rejected
    books_thin = {
        "X": {"bids": [], "asks": [], "timestamp_ms": 50_000},
        "Y": {"bids": [(0.60, 400.0)], "asks": [(0.65, 400.0)], "timestamp_ms": 50_000},
    }
    res_thin = PMA.detect_dutch_book_arb(books_thin, resolution_days=15.0)
    assert res_thin["executable"] is False
    assert res_thin["reject_reason"] == "thin_book"

    # Low annualized ROE over long lockup rejected by min_ann_roe
    # 0.99 bundle = +1.01% ROE over 365 days = 1.01% ann ROE < 10% min_ann_roe
    books_slow = {
        "YES": {"bids": [(0.48, 500.0)], "asks": [(0.495, 500.0)], "timestamp_ms": 1000},
        "NO": {"bids": [(0.48, 500.0)], "asks": [(0.495, 500.0)], "timestamp_ms": 1000},
    }
    res_slow = PMA.detect_dutch_book_arb(books_slow, resolution_days=365.0, min_ann_roe=0.10)
    assert res_slow["executable"] is False
    assert res_slow["reject_reason"] == "below_min_ann_roe"


# ---------------------------------------------------------------------------
# 3. Pillar 2: Cross-Venue Identical-Event Spread Arb (Polymarket vs. Kalshi)
# ---------------------------------------------------------------------------
def test_cross_venue_event_arb_rejects_when_fees_and_resolution_risk_exceed_spread():
    # Raw spread = 1.00 - (0.49 + 0.49) = 0.02 (200 bp)
    # Kalshi fee at P=0.49: ~0.07 * 0.49 * 0.51 = 0.017493 (~175 bp)
    # Resolution risk: 50 bp = 0.0050
    # Total friction ~225 bp > 200 bp raw spread -> MUST REJECT!
    pm_yes = {"venue": "polymarket", "outcome": "YES", "asks": [(0.49, 1000.0)], "timestamp_ms": 100_000}
    kalshi_no = {"venue": "kalshi", "outcome": "NO", "asks": [(0.49, 1000.0)], "timestamp_ms": 100_200}

    res_rej = PMA.detect_cross_venue_event_arb(
        yes_book_a=pm_yes,
        no_book_b=kalshi_no,
        resolution_days=30.0,
        fee_a_fn=PMA.polymarket_fee_usd,
        fee_b_fn=PMA.kalshi_fee_usd,
        resolution_risk_bp=50.0,
        max_skew_ms=2_000,
    )
    assert res_rej["executable"] is False
    assert res_rej["reject_reason"] == "exceeded_by_fees_and_resolution_risk"
    assert res_rej["net_profit_usd"] == 0.0

    # Now widen the raw spread to 0.46 + 0.48 = 0.94 (600 bp > ~175 bp Kalshi fee + 50 bp res risk)
    pm_yes_wide = {
        "venue": "polymarket",
        "outcome": "YES",
        "asks": [(0.46, 500.0), (0.50, 500.0)],
        "timestamp_ms": 100_000,
    }
    kalshi_no_wide = {
        "venue": "kalshi",
        "outcome": "NO",
        "asks": [(0.48, 500.0), (0.52, 500.0)],
        "timestamp_ms": 100_400,
    }
    res_ok = PMA.detect_cross_venue_event_arb(
        yes_book_a=pm_yes_wide,
        no_book_b=kalshi_no_wide,
        resolution_days=30.0,
        fee_a_fn=PMA.polymarket_fee_usd,
        fee_b_fn=PMA.kalshi_fee_usd,
        resolution_risk_bp=50.0,
        max_skew_ms=2_000,
    )
    assert res_ok["executable"] is True
    assert res_ok["direction"] == "BUY_YES_A_BUY_NO_B"
    assert res_ok["executable_contracts"] == pytest.approx(500.0)
    expected_fee_b = PMA.kalshi_fee_usd(0.48, 500.0)
    expected_cap = 500.0 * 0.46 + 500.0 * 0.48 + expected_fee_b
    expected_res_usd = 500.0 * (50.0 / 10_000.0)
    expected_adj_net = 500.0 - expected_res_usd - expected_cap
    assert res_ok["fee_a_usd"] == 0.0
    assert res_ok["fee_b_usd"] == pytest.approx(expected_fee_b)
    assert res_ok["executable_size_usd"] == pytest.approx(expected_cap)
    assert res_ok["resolution_risk_usd"] == pytest.approx(expected_res_usd)
    assert res_ok["net_profit_usd"] == pytest.approx(expected_adj_net, rel=1e-12)
    assert res_ok["ann_roe"] == pytest.approx((expected_adj_net / expected_cap) * (365.0 / 30.0))

    # Skewed cross-venue quotes must be rejected
    kalshi_skew = dict(kalshi_no_wide, timestamp_ms=103_000)
    res_skew = PMA.detect_cross_venue_event_arb(
        pm_yes_wide, kalshi_skew, 30.0, PMA.polymarket_fee_usd, PMA.kalshi_fee_usd, max_skew_ms=2_000
    )
    assert res_skew["executable"] is False
    assert res_skew["reject_reason"] == "timestamp_skew_exceeded"

    # complement_l2_book check
    no_from_yes = PMA.complement_l2_book(
        {"outcome": "YES", "bids": [(0.52, 300.0), (0.48, 200.0)], "asks": [(0.55, 100.0)], "timestamp_ms": 100_000}
    )
    assert no_from_yes["asks"] == [(0.48, 300.0), (0.52, 200.0)]
    assert no_from_yes["bids"] == [(0.45, 100.0)]
    json.dumps(res_ok, allow_nan=False)


# ---------------------------------------------------------------------------
# 4. Pillar 3: Crypto-Barrier Binary vs. Deribit Options Parity
# ---------------------------------------------------------------------------
def test_onetouch_dominates_european_digital_and_satisfies_exact_boundary_limits():
    # Mathematical dominance: P_touch > P_digital for every OTM barrier (above & below, r=0 & r>0)
    cases = [
        (100_000.0, 120_000.0, 30.0 / 365.0, 0.70, "above", 0.0),
        (100_000.0, 140_000.0, 90.0 / 365.0, 0.85, "above", 0.05),
        (100_000.0, 80_000.0, 30.0 / 365.0, 0.70, "below", 0.0),
        (100_000.0, 65_000.0, 90.0 / 365.0, 0.85, "below", 0.05),
    ]
    for spot, barrier, tte, iv, direction, rate in cases:
        dig = PMA.price_crypto_binary_and_onetouch(
            spot, barrier, tte, iv, direction=direction, is_one_touch=False, rate=rate
        )
        ot = PMA.price_crypto_binary_and_onetouch(
            spot, barrier, tte, iv, direction=direction, is_one_touch=True, rate=rate
        )
        assert 0.0 < dig["fair_probability"] < ot["fair_probability"] < 1.0
        assert ot["fair_price"] > dig["fair_price"]
        assert ot["one_touch_hit_price"] >= ot["one_touch_expiry_price"] - 1e-12

        # Exact call/put-spread convexity sandwich on European digital
        rep = dig["replication"]
        assert rep["lower_bound"] <= dig["fair_price"] + 1e-12
        assert dig["fair_price"] <= rep["upper_bound"] + 1e-12
        assert rep["centered_estimate"] == pytest.approx(0.5 * (rep["lower_bound"] + rep["upper_bound"]))

        # At r == 0, verify exact semi-static reflection identity:
        #   Up-and-In:   2 * N(d2)  + C(B)/B == P_touch
        #   Down-and-In: 2 * N(-d2) - P(B)/B == P_touch
        if rate == 0.0:
            vanilla_px, _ = PMA._bs_vanilla_price_delta(
                spot, barrier, tte, iv, "call" if direction == "above" else "put", rate=0.0
            )
            sign = 1.0 if direction == "above" else -1.0
            decomp = 2.0 * dig["fair_probability"] + sign * (vanilla_px / barrier)
            assert decomp == pytest.approx(ot["fair_probability"], abs=1e-12)
            assert len(ot["replication"]["hedge_legs"]) == 3
            json.dumps(ot, allow_nan=False)

    # Reflection-principle exact boundary: P_touch(S == B) == 1.0 (both directions)
    for direction in ("above", "below"):
        at_b = PMA.price_crypto_binary_and_onetouch(
            100_000.0, 100_000.0, 30.0 / 365.0, 0.75, direction=direction, is_one_touch=True, rate=0.0
        )
        assert at_b["fair_probability"] == 1.0
        assert at_b["fair_price"] == 1.0
        assert at_b["already_touched"] is True

    # Limit check: P_digital(S == K, r=0, sigma -> 0+) -> 0.5
    for direction in ("above", "below"):
        lim_small = PMA.price_crypto_binary_and_onetouch(
            100_000.0, 100_000.0, 30.0 / 365.0, 1e-6, direction=direction, is_one_touch=False, rate=0.0
        )
        assert lim_small["fair_probability"] == pytest.approx(0.5, abs=1e-6)
        lim_zero = PMA.price_crypto_binary_and_onetouch(
            100_000.0, 100_000.0, 30.0 / 365.0, 0.0, direction=direction, is_one_touch=False, rate=0.0
        )
        assert lim_zero["fair_probability"] == 0.5

    # Overflow resilience: deep OTM barrier with high rate & low vol (must stay finite & in [0, 1])
    extreme = PMA.price_crypto_binary_and_onetouch(
        100_000.0, 500_000.0, 1.0, 0.05, direction="above", is_one_touch=True, rate=0.15
    )
    assert 0.0 <= extreme["fair_probability"] <= 1.0
    assert 0.0 <= extreme["fair_price"] <= 1.0
    json.dumps(extreme, allow_nan=False)


def test_prediction_vs_options_dislocation_respects_bid_ask_and_replication_friction():
    # Fair One-Touch probability for BTC spot=100k, barrier=120k, 30d, 70% IV
    fair = PMA.price_crypto_binary_and_onetouch(
        100_000.0, 120_000.0, 30.0 / 365.0, 0.70, direction="above", is_one_touch=True
    )
    p_fair = fair["fair_price"]

    # Case 1: PM is fairly priced around p_fair within 150 bp replication cost -> NOT executable
    res_fair = PMA.detect_prediction_vs_options_dislocation(
        pm_yes_bid=max(0.0, p_fair - 0.01),
        pm_yes_ask=min(1.0, p_fair + 0.01),
        spot=100_000.0,
        barrier=120_000.0,
        tte_years=30.0 / 365.0,
        iv=0.70,
        direction="above",
        is_one_touch=True,
        replication_cost_bp=150.0,
    )
    assert res_fair["executable"] is False
    assert res_fair["action"] == "NONE"

    # Case 2: PM quotes look cheap on MID (p_fair - 0.025) ONLY because of a wide spread,
    # while executable pm_yes_ask is only 0.01 below fair (< 150 bp cost) -> MUST NOT execute on mid!
    res_mid_trap = PMA.detect_prediction_vs_options_dislocation(
        pm_yes_bid=max(0.0, p_fair - 0.04),
        pm_yes_ask=max(0.0, p_fair - 0.01),
        spot=100_000.0,
        barrier=120_000.0,
        tte_years=30.0 / 365.0,
        iv=0.70,
        direction="above",
        is_one_touch=True,
        replication_cost_bp=150.0,
    )
    assert res_mid_trap["executable"] is False
    assert res_mid_trap["reject_reason"] == "exceeded_by_replication_cost"

    # Case 3: Genuine PM underpricing (retail prices One-Touch near European Digital -> 1500+ bp cheap!)
    p_dig = fair["european_digital_price"]
    res_buy = PMA.detect_prediction_vs_options_dislocation(
        pm_yes_bid=max(0.0, p_dig - 0.01),
        pm_yes_ask=min(1.0, p_dig + 0.01),
        spot=100_000.0,
        barrier=120_000.0,
        tte_years=30.0 / 365.0,
        iv=0.70,
        direction="above",
        is_one_touch=True,
        replication_cost_bp=150.0,
    )
    assert res_buy["executable"] is True
    assert res_buy["action"] == "BUY_PM_YES_SELL_OPT_SYNTHETIC"
    assert res_buy["net_edge"] == pytest.approx(p_fair - (p_dig + 0.01) - 0.015, abs=1e-12)
    assert len(res_buy["hedge_legs"]) == 3

    # Case 4: Genuine PM overpricing (pm_yes_bid 600 bp above fair -> SELL PM YES, BUY options)
    res_sell = PMA.detect_prediction_vs_options_dislocation(
        pm_yes_bid=min(1.0, p_fair + 0.06),
        pm_yes_ask=min(1.0, p_fair + 0.08),
        spot=100_000.0,
        barrier=120_000.0,
        tte_years=30.0 / 365.0,
        iv=0.70,
        direction="above",
        is_one_touch=True,
        replication_cost_bp=150.0,
    )
    assert res_sell["executable"] is True
    assert res_sell["action"] == "SELL_PM_YES_BUY_OPT_SYNTHETIC"
    assert res_sell["net_edge"] == pytest.approx(0.06 - 0.015, abs=1e-12)

    # Crossed PM book must be rejected cleanly
    res_crossed = PMA.detect_prediction_vs_options_dislocation(
        pm_yes_bid=0.60,
        pm_yes_ask=0.55,
        spot=100_000.0,
        barrier=120_000.0,
        tte_years=30.0 / 365.0,
        iv=0.70,
    )
    assert res_crossed["executable"] is False
    assert res_crossed["reject_reason"] == "crossed_pm_book"
    json.dumps(res_buy, allow_nan=False)


# ---------------------------------------------------------------------------
# 5. Strictly Causal Stream & MANDATORY Lookahead Shuffling Invariance Test
# ---------------------------------------------------------------------------
def _make_dutch_frame(ts_ms: int, market_id: str, ask_a: float, ask_b: float, size: float = 500.0) -> dict:
    return {
        "kind": "dutch_book",
        "market_id": market_id,
        "timestamp_ms": ts_ms,
        "resolution_days": 30.0,
        "outcome_books": {
            "YES": {"bids": [(max(0.01, ask_a - 0.02), size)], "asks": [(ask_a, size)], "timestamp_ms": ts_ms - 100},
            "NO": {"bids": [(max(0.01, ask_b - 0.02), size)], "asks": [(ask_b, size)], "timestamp_ms": ts_ms - 50},
        },
    }


def _make_cross_venue_frame(ts_ms: int, market_id: str, yes_a: float, no_b: float, size: float = 400.0) -> dict:
    return {
        "kind": "cross_venue",
        "market_id": market_id,
        "timestamp_ms": ts_ms,
        "resolution_days": 30.0,
        "fee_a_fn": "polymarket",
        "fee_b_fn": "kalshi",
        "yes_book_a": {"venue": "polymarket", "asks": [(yes_a, size)], "timestamp_ms": ts_ms - 100},
        "no_book_b": {"venue": "kalshi", "asks": [(no_b, size)], "timestamp_ms": ts_ms - 120},
    }


def _make_options_frame(ts_ms: int, market_id: str, pm_bid: float, pm_ask: float, spot: float) -> dict:
    return {
        "kind": "options_parity",
        "market_id": market_id,
        "timestamp_ms": ts_ms,
        "pm_timestamp_ms": ts_ms - 100,
        "options_timestamp_ms": ts_ms - 80,
        "pm_yes_bid": pm_bid,
        "pm_yes_ask": pm_ask,
        "spot": spot,
        "barrier": 120_000.0,
        "tte_years": 30.0 / 365.0,
        "iv": 0.70,
        "direction": "above",
        "is_one_touch": True,
        "contracts": 200.0,
    }


def test_causal_stream_no_double_counting_unchanged_books_and_ordering_guards():
    frames = [
        # 0: Fresh Dutch-Book arb (0.46 + 0.48 = 0.94) -> EXECUTE
        _make_dutch_frame(1_000, "MKT_1", 0.46, 0.48),
        # 1: Unchanged book heartbeat (identical prices & sizes) -> REJECT (no double-counting!)
        _make_dutch_frame(1_500, "MKT_1", 0.46, 0.48),
        # 2: Still unchanged -> REJECT
        _make_dutch_frame(2_000, "MKT_1", 0.46, 0.48),
        # 3: Out-of-order timestamp (1_800 < 2_000) -> REJECT
        _make_dutch_frame(1_800, "MKT_1", 0.45, 0.47),
        # 4: Book clears to fair (0.50 + 0.50 = 1.00) -> REJECT (resets consumed fingerprint)
        _make_dutch_frame(2_500, "MKT_1", 0.50, 0.50),
        # 5: Genuinely new dislocation after clearing -> EXECUTE
        _make_dutch_frame(3_000, "MKT_1", 0.46, 0.48),
        # 6: Future-dated book timestamp inside frame -> REJECT
        {
            "kind": "dutch_book",
            "market_id": "MKT_2",
            "timestamp_ms": 3_500,
            "resolution_days": 30.0,
            "outcome_books": {
                "YES": {"asks": [(0.45, 500.0)], "timestamp_ms": 4_000},  # future!
                "NO": {"asks": [(0.45, 500.0)], "timestamp_ms": 3_400},
            },
        },
    ]

    out = PMA.simulate_prediction_arb_stream_causal(frames)
    assert out["n_frames"] == len(frames)
    assert out["n_executed"] == 2  # frames 0 and 5 ONLY
    assert out["decisions"][0]["executable"] is True
    assert out["decisions"][1]["executable"] is False
    assert out["decisions"][1]["reject_reason"] == "unchanged_book_already_consumed"
    assert out["decisions"][2]["executable"] is False
    assert out["decisions"][2]["reject_reason"] == "unchanged_book_already_consumed"
    assert out["decisions"][3]["executable"] is False
    assert out["decisions"][3]["reject_reason"] == "out_of_order"
    assert out["decisions"][4]["executable"] is False
    assert out["decisions"][4]["reject_reason"] == "no_positive_edge"
    assert out["decisions"][5]["executable"] is True
    assert out["decisions"][6]["executable"] is False
    assert out["decisions"][6]["reject_reason"] == "future_timestamp"
    assert out["total_net_profit_usd"] == pytest.approx(60.0)  # 2 * (500 * 0.06)
    json.dumps(out, allow_nan=False)


def test_mandatory_lookahead_shuffling_invariance():
    """MANDATORY GROUND_TRUTH.md §0.2 & §6.5 lookahead shuffling test.

    Scrambling, mutating, and appending arbitrary frames strictly AFTER cutoff t0 MUST leave
    every decision, fill size, net profit, annualized ROE, and cumulative PnL at index <= t0
    BIT-FOR-BIT identical.
    """
    base_frames = [
        _make_dutch_frame(10_000, "ELECTION", 0.46, 0.48, 500.0),      # 0: exec
        _make_dutch_frame(11_000, "ELECTION", 0.46, 0.48, 500.0),      # 1: unchanged reject
        _make_cross_venue_frame(12_000, "FED_CUT", 0.45, 0.48, 400.0), # 2: exec
        _make_options_frame(13_000, "BTC_120K", 0.14, 0.16, 100_000.0),# 3: exec (OT fair ~0.35)
        _make_dutch_frame(14_000, "ELECTION", 0.50, 0.50, 500.0),      # 4: fair reject
        _make_cross_venue_frame(15_000, "FED_CUT", 0.49, 0.49, 400.0), # 5: fee+res reject
        # --- cutoff t0 = index 5 (ts = 15_000) ---
        _make_dutch_frame(16_000, "ELECTION", 0.44, 0.48, 600.0),      # 6: future
        _make_cross_venue_frame(17_000, "FED_CUT", 0.42, 0.46, 800.0), # 7: future
        _make_options_frame(18_000, "BTC_120K", 0.60, 0.62, 100_000.0),# 8: future
        _make_dutch_frame(19_000, "ELECTION", 0.40, 0.45, 1000.0),     # 9: future
        _make_options_frame(20_000, "BTC_120K", 0.10, 0.12, 105_000.0),# 10: future
    ]
    t0_idx = 5
    cfg = {"max_size_usd": 5_000.0, "min_ann_roe": 0.10, "max_total_locked_usd": 50_000.0}

    baseline = PMA.simulate_prediction_arb_stream_causal(base_frames, config=cfg)
    prefix_baseline = json.dumps(baseline["decisions"][: t0_idx + 1], sort_keys=True, allow_nan=False)

    # Perturbation 1: Randomly scramble future frames (indices > t0_idx) across multiple seeds
    for seed in (7, 42, 2026):
        rng = np.random.default_rng(seed)
        scrambled = copy.deepcopy(base_frames)
        tail = scrambled[t0_idx + 1 :]
        perm = rng.permutation(len(tail))
        scrambled[t0_idx + 1 :] = [tail[int(i)] for i in perm]

        # Also violently mutate future prices/spots/volumes
        for f in scrambled[t0_idx + 1 :]:
            if f["kind"] == "dutch_book":
                f["outcome_books"]["YES"]["asks"] = [(0.10, 9999.0)]
            elif f["kind"] == "cross_venue":
                f["yes_book_a"]["asks"] = [(0.11, 9999.0)]
            elif f["kind"] == "options_parity":
                f["spot"] = 180_000.0
                f["pm_yes_ask"] = 0.05

        out_mut = PMA.simulate_prediction_arb_stream_causal(scrambled, config=cfg)
        prefix_mut = json.dumps(out_mut["decisions"][: t0_idx + 1], sort_keys=True, allow_nan=False)
        assert prefix_mut == prefix_baseline, f"Lookahead leak detected under seed={seed}!"

    # Perturbation 2: Truncate stream strictly at t0_idx (zero future frames at all)
    out_trunc = PMA.simulate_prediction_arb_stream_causal(base_frames[: t0_idx + 1], config=cfg)
    prefix_trunc = json.dumps(out_trunc["decisions"], sort_keys=True, allow_nan=False)
    assert prefix_trunc == prefix_baseline

    # Sanity check: baseline actually executed trades in the prefix (not trivially empty)
    assert sum(1 for d in baseline["decisions"][: t0_idx + 1] if d["executable"]) == 3


def test_monte_carlo_brownian_bridge_verification_of_digital_and_onetouch():
    """Independent deterministic Monte Carlo cross-check of European Digital & One-Touch formulas.

    Uses exact Brownian-bridge continuous barrier-crossing probabilities inside each discrete
    step so discrete-monitoring bias is eliminated completely.
    """
    rng = np.random.default_rng(20261122)
    spot = 100_000.0
    tte = 45.0 / 365.0
    iv = 0.75
    rate = 0.04
    n_paths = 40_000
    n_steps = 48
    dt = tte / n_steps
    nu = rate - 0.5 * iv * iv

    z = rng.standard_normal((n_paths, n_steps))
    increments = nu * dt + iv * math.sqrt(dt) * z
    log_path = np.concatenate(
        [np.full((n_paths, 1), math.log(spot)), math.log(spot) + np.cumsum(increments, axis=1)],
        axis=1,
    )
    terminal_log = log_path[:, -1]

    for barrier, direction in ((120_000.0, "above"), (82_000.0, "below")):
        log_b = math.log(barrier)
        if direction == "above":
            mc_dig = float(np.mean(terminal_log >= log_b))
            direct_hit = np.any(log_path >= log_b, axis=1)
            # Continuous Brownian-bridge hit probability inside non-crossing intervals
            x0 = log_path[:, :-1]
            x1 = log_path[:, 1:]
            both_below = (x0 < log_b) & (x1 < log_b)
            p_step = np.where(
                both_below,
                np.exp(-2.0 * (log_b - x0) * (log_b - x1) / (iv * iv * dt)),
                0.0,
            )
        else:
            mc_dig = float(np.mean(terminal_log <= log_b))
            direct_hit = np.any(log_path <= log_b, axis=1)
            x0 = log_path[:, :-1]
            x1 = log_path[:, 1:]
            both_above = (x0 > log_b) & (x1 > log_b)
            p_step = np.where(
                both_above,
                np.exp(-2.0 * (x0 - log_b) * (x1 - log_b) / (iv * iv * dt)),
                0.0,
            )

        p_survive_bridge = np.prod(1.0 - p_step, axis=1)
        p_hit_path = np.where(direct_hit, 1.0, 1.0 - p_survive_bridge)
        mc_ot = float(np.mean(p_hit_path))

        closed = PMA.price_crypto_binary_and_onetouch(
            spot, barrier, tte, iv, direction=direction, is_one_touch=True, rate=rate
        )
        # 40k paths => SE <= 0.0025; 4-sigma tolerance = 0.01
        assert abs(closed["european_digital_prob"] - mc_dig) < 0.01
        assert abs(closed["one_touch_prob"] - mc_ot) < 0.01
        assert closed["already_touched"] is False


def test_dutch_book_eva_hurdle_stops_before_sub_hurdle_depth_and_handles_unsorted_books():
    # Unsorted L2 asks + Kalshi fee + EVA hurdle check:
    #   Level 1 (0..500):  0.40 + 0.40 = 0.80 (25% simple ROE over 365d > 10% hurdle)
    #   Level 2 (500..1000): 0.495 + 0.495 = 0.99 (1.01% marginal ROE over 365d << 10% hurdle -> STOP at 500!)
    books = {
        "YES": {
            "asks": [(0.495, 500.0), (0.40, 500.0)],  # deliberately unsorted
            "timestamp_ms": 1_000,
        },
        "NO": {
            "asks": [(0.495, 500.0), (0.40, 500.0)],  # deliberately unsorted
            "timestamp_ms": 1_000,
        },
    }
    res = PMA.detect_dutch_book_arb(books, resolution_days=365.0, min_ann_roe=0.10, max_size_usd=10_000.0)
    assert res["executable"] is True
    assert res["executable_contracts"] == pytest.approx(500.0)
    assert res["executable_size_usd"] == pytest.approx(400.0)
    assert res["net_profit_usd"] == pytest.approx(100.0)
    assert res["ann_roe"] == pytest.approx(0.25)


def test_causal_stream_cooldown_budget_and_stale_glitch_preserves_consumed_guard():
    frames = [
        _make_dutch_frame(1_000, "M1", 0.46, 0.48, 500.0),  # 0: exec (capital=470)
        # 1: Stale glitch on M1 must NOT reset consumed fingerprint!
        {
            "kind": "dutch_book",
            "market_id": "M1",
            "timestamp_ms": 5_000,
            "resolution_days": 30.0,
            "outcome_books": {
                "YES": {"asks": [(0.45, 500.0)], "timestamp_ms": 1_000},  # 4000ms stale
                "NO": {"asks": [(0.45, 500.0)], "timestamp_ms": 1_000},
            },
        },
        # 2: Same original book A returns -> still rejected as unchanged_book_already_consumed!
        _make_dutch_frame(5_500, "M1", 0.46, 0.48, 500.0),
        # 3: Different market M2 executes, but capped by remaining max_total_locked_usd (600 - 470 = 130)
        _make_dutch_frame(6_000, "M2", 0.46, 0.48, 500.0),
        # 4: Third market M3 rejected because portfolio capital budget is exhausted
        _make_dutch_frame(6_500, "M3", 0.46, 0.48, 500.0),
    ]
    out = PMA.simulate_prediction_arb_stream_causal(
        frames, config={"max_total_locked_usd": 600.0, "max_age_ms": 2_000}
    )
    assert out["decisions"][0]["executable"] is True
    assert out["decisions"][1]["reject_reason"] == "stale_book"
    assert out["decisions"][2]["reject_reason"] == "unchanged_book_already_consumed"
    assert out["decisions"][3]["executable"] is True
    assert out["decisions"][3]["capital_required_usd"] == pytest.approx(130.0, rel=1e-6)
    assert out["decisions"][4]["executable"] is False
    assert out["decisions"][4]["reject_reason"] == "capital_budget_exhausted"
    assert out["total_capital_deployed_usd"] == pytest.approx(600.0, rel=1e-6)
    json.dumps(out, allow_nan=False)

    # Also verify cooldown_ms blocks immediate re-trade on updated book levels
    cd_frames = [
        _make_dutch_frame(1_000, "M1", 0.46, 0.48, 500.0),
        _make_dutch_frame(1_500, "M1", 0.45, 0.48, 500.0),  # changed book within 1000ms cooldown
        _make_dutch_frame(2_500, "M1", 0.45, 0.48, 500.0),  # after cooldown elapsed -> executes
    ]
    cd_out = PMA.simulate_prediction_arb_stream_causal(cd_frames, config={"cooldown_ms": 1_000})
    assert cd_out["decisions"][0]["executable"] is True
    assert cd_out["decisions"][1]["executable"] is False
    assert cd_out["decisions"][1]["reject_reason"] == "cooldown_active"
    assert cd_out["decisions"][2]["executable"] is True


# ---------------------------------------------------------------------------
# 6. Static AST Zero-Network / Zero-Signing / Zero-I/O Safety Audit
# ---------------------------------------------------------------------------
def test_prediction_market_arb_ast_zero_network_signing_and_io_safety():
    mod_path = Path(PMA.__file__).resolve()
    src = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(src)

    allowed_imports = {
        "__future__",
        "decimal",
        "hashlib",
        "math",
        "typing",
        "numpy",
        "scipy",
    }
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])

    assert imported <= allowed_imports, f"Forbidden imports detected: {imported - allowed_imports}"

    forbidden_calls = {"open", "exec", "eval", "__import__", "compile", "input", "print"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in forbidden_calls:
                raise AssertionError(f"Forbidden builtin call {node.func.id!r} in pure offline module")

    # Exclude module docstring and check executable code for forbidden network/signing/IO tokens
    code_lines = src.splitlines()
    doc_end = tree.body[0].end_lineno if (tree.body and isinstance(tree.body[0], ast.Expr)) else 0
    code_only = "\n".join(code_lines[doc_end:])
    for banned_token in (
        "requests",
        "urllib",
        "httpx",
        "aiohttp",
        "socket",
        "websocket",
        "subprocess",
        "ccxt",
        "web3",
        "eth_account",
        "py_clob_client",
        "pathlib",
        "shutil",
        "os.environ",
        "private_key",
        "mnemonic",
        "wallet",
        "HL_EDGE.md",
        "trials.py",
        "state/",
        "data/",
    ):
        assert banned_token not in code_only, f"Forbidden token {banned_token!r} found in executable code"
