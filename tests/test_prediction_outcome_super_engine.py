"""Comprehensive offline institutional tests for APEX Wave 17 Engine #3:
Omni-Venue Prediction & Outcome Markets Super-Engine (Hyperliquid Outcomes + Polymarket + Kalshi).

Covers:
  - Constitutional safety (PAPER_SHADOW_ONLY, LIVE_ORDER_CAPABLE=False, PermissionError on live=True)
  - Top-level pure-stdlib purity (no numpy/scipy/pandas at module top level, zero datetime.now())
  - Pure-stdlib math.erf Black-Scholes European digital pricing accuracy & boundary invariants
  - Venue-specific exact fee models (Kalshi quadratic cent-rounded Decimal, Polymarket 0-20 bp CTF, HL)
  - Binary Fractional-Kelly bankroll caps (<= 2% contract, <= 15% expiry cluster, zero leverage/ruin)
  - No-mid-fill execution, finite depth caps, crossed-book & wide-spread rejection
  - Sleeve 1 (HL digital fair value), Sleeve 2 (Dutch-Book BUY/MINT + 10% ann ROE gate),
    Sleeve 3 (Cross-venue Poly/Kalshi/HL + 50 bp haircut + <= 2000 ms skew guard + HL_ONLY zero weight),
    Sleeve 4 (Passive binary MM >= 6h gamma cliff + inventory skew + vol-spike widening/halt)
  - Exact Decimal NAV conservation ($0.00 residual) & per-sleeve additive attribution
  - Mandatory Lookahead Shuffling Proof (bit-for-bit prefix_sha256_16) + shuffled-label null control
  - Cost stress (1x/1.5x/2x/3x + breakeven), finite-depth binary capacity curve, 7-crisis stress
    (including oracle dispute & liquidity freeze), Purged Walk-Forward OOS, CSCV PBO, DSR (N=320),
    Meucci ENB, VaR/CVaR monotonicity, isolated real-schema parquet disk loader, and strict RFC-8259 JSON.
"""
from __future__ import annotations

import ast
from decimal import Decimal
import json
import math
from pathlib import Path

import pandas as pd
import pytest

from apex.strategies import prediction_outcome_super_engine as poe


# ---------------------------------------------------------------------------
# 1. Constitutional Safety, Purity & No-Wall-Clock Audits
# ---------------------------------------------------------------------------
def test_constitutional_safety_and_live_fail_closed() -> None:
    assert poe.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert poe.PAPER_SHADOW_ONLY is True
    assert poe.LIVE_ORDER_CAPABLE is False
    assert poe.live_order_capable is False
    assert poe.FEE_SCHEDULE_VERIFIED is False
    assert poe.CANDIDATE_STATUS == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert poe.ADVISORY_ONLY is True

    with pytest.raises(PermissionError):
        poe.assert_paper_shadow_only(live=True)
    with pytest.raises(PermissionError):
        poe.assert_paper_shadow_only(execution_mode="LIVE_MAINNET")
    with pytest.raises(PermissionError):
        poe.assert_paper_shadow_only(live_capable=True)
    with pytest.raises(PermissionError):
        poe.PredictionOutcomeConfig(execution_mode="LIVE")

    panel = poe.build_prediction_fixture_panel(n_days=30, seed=101)
    cfg = poe.PredictionOutcomeConfig()

    for fn_call in (
        lambda: poe.simulate_prediction_outcome_engine(panel, cfg, live=True),
        lambda: poe.verify_prediction_lookahead_invariance(panel, cfg, live=True),
        lambda: poe.run_prediction_cost_stress(panel, cfg, live=True),
        lambda: poe.run_prediction_capacity_curve(panel, cfg, live=True),
        lambda: poe.run_prediction_purged_walk_forward(panel, cfg, live=True),
        lambda: poe.compute_prediction_cscv_pbo(panel, cfg, live=True),
        lambda: poe.run_prediction_seven_crisis_stress(cfg, live=True),
        lambda: poe.build_prediction_outcome_summary(panel, cfg, live=True),
    ):
        with pytest.raises(PermissionError):
            fn_call()


def test_top_level_pure_stdlib_and_no_wall_clock_reads() -> None:
    src_path = Path(poe.__file__).resolve()
    src = src_path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(src_path))

    allowed_stdlib = {
        "__future__",
        "dataclasses",
        "datetime",
        "decimal",
        "hashlib",
        "itertools",
        "json",
        "math",
        "pathlib",
        "random",
        "statistics",
        "typing",
    }
    # Check ONLY top-level imports (module body) are pure stdlib
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in allowed_stdlib, f"Non-stdlib top-level import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
            assert node.module.split(".")[0] in allowed_stdlib, f"Non-stdlib top-level import: {node.module}"

    # Verify pandas is imported ONLY inside load_outcomes_panel_from_disk
    pandas_import_parents = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Import) and any(a.name == "pandas" for a in sub.names):
                    pandas_import_parents.append(node.name)
                if isinstance(sub, ast.ImportFrom) and sub.module and sub.module.startswith("pandas") and getattr(sub, "module", None) != "apex.trials":
                    pandas_import_parents.append(node.name)
    assert pandas_import_parents == ["load_outcomes_panel_from_disk"]

    # Zero datetime.now / utcnow / time.time wall-clock calls anywhere in module
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in {"now", "utcnow", "today"}, f"Forbidden wall-clock call: .{node.attr}"


# ---------------------------------------------------------------------------
# 2. Pure-Stdlib Black-Scholes Digital Pricing (`math.erf`)
# ---------------------------------------------------------------------------
def test_black_scholes_digital_pricing_math_erf_properties() -> None:
    # Exact standard normal CDF landmarks via math.erf
    assert math.isclose(poe.norm_cdf(0.0), 0.5, abs_tol=1e-12)
    assert math.isclose(poe.norm_cdf(1.0), 0.8413447460685429, abs_tol=1e-12)
    assert math.isclose(poe.norm_cdf(-1.959963984540054), 0.025, abs_tol=1e-9)

    # Complementarity: P(S_T >= K) + P(S_T <= K) == 1.0
    above = poe.price_european_digital_bs(100_000.0, 102_000.0, 7.0 / 365.0, 0.60, direction="above")
    below = poe.price_european_digital_bs(100_000.0, 102_000.0, 7.0 / 365.0, 0.60, direction="below")
    assert math.isclose(above["fair_prob"] + below["fair_prob"], 1.0, abs_tol=1e-7)
    assert 0.0 < above["fair_prob"] < 0.5
    assert above["digital_delta"] > 0.0
    assert below["digital_delta"] < 0.0

    # Monotonicity in spot and strike
    hi_spot = poe.price_european_digital_bs(105_000.0, 102_000.0, 7.0 / 365.0, 0.60)
    hi_strike = poe.price_european_digital_bs(100_000.0, 110_000.0, 7.0 / 365.0, 0.60)
    assert hi_spot["fair_prob"] > above["fair_prob"] > hi_strike["fair_prob"]

    # Boundary: tte == 0 exact terminal indicator
    assert poe.price_european_digital_bs(100.0, 100.0, 0.0, 0.5)["fair_prob"] == 1.0
    assert poe.price_european_digital_bs(99.99, 100.0, 0.0, 0.5)["fair_prob"] == 0.0
    assert poe.price_european_digital_bs(99.99, 100.0, 0.0, 0.5, direction="below")["fair_prob"] == 1.0

    # Boundary: sigma == 0 deterministic forward
    assert poe.price_european_digital_bs(105.0, 100.0, 0.25, 0.0)["fair_prob"] == 1.0
    assert poe.price_european_digital_bs(95.0, 100.0, 0.25, 0.0)["fair_prob"] == 0.0


# ---------------------------------------------------------------------------
# 3. Exact Venue Fee Models & Binary Fractional-Kelly Constitutional Caps
# ---------------------------------------------------------------------------
def test_venue_fee_models_kalshi_polymarket_hl() -> None:
    # Kalshi quadratic cent-rounded taker fee: 0.07 * 0.5 * 0.5 * 100 = 1.75 exact (no phantom cent!)
    assert poe.kalshi_taker_fee_usd(0.50, 100.0) == Decimal("1.75")
    # Cent ceiling test: 0.07 * 0.5 * 0.5 * 1 = 0.0175 -> ceil to $0.02
    assert poe.kalshi_taker_fee_usd(0.50, 1.0) == Decimal("0.02")
    # Symmetry around P = 0.50
    assert poe.kalshi_taker_fee_usd(0.20, 50.0) == poe.kalshi_taker_fee_usd(0.80, 50.0)
    assert poe.kalshi_taker_fee_usd(0.50, 50.0) > poe.kalshi_taker_fee_usd(0.20, 50.0)
    assert poe.kalshi_taker_fee_usd(0.0, 50.0) == Decimal("0.00")
    assert poe.kalshi_taker_fee_usd(1.0, 50.0) == Decimal("0.00")
    assert poe.kalshi_maker_fee_usd(0.50, 100.0) < poe.kalshi_taker_fee_usd(0.50, 100.0)

    # Polymarket configurable 0-20 bp CTF tier
    assert poe.polymarket_fee_usd(0.40, 1000.0, fee_bp=0.0) == Decimal("0.00")
    # 10 bp * min(0.40, 0.60) * 1000 = 0.001 * 0.40 * 1000 = $0.40
    assert poe.polymarket_fee_usd(0.40, 1000.0, fee_bp=10.0, fee_mode="ctf_min") == Decimal("0.40")
    assert poe.polymarket_fee_usd(0.40, 1000.0, fee_bp=20.0, fee_mode="ctf_min") == Decimal("0.80")
    with pytest.raises(ValueError):
        poe.polymarket_fee_usd(0.40, 1000.0, fee_bp=25.0)

    # Hyperliquid Outcomes taker > maker
    hl_taker = poe.hl_outcome_fee_usd(0.50, 1000.0, is_maker=False)
    hl_maker = poe.hl_outcome_fee_usd(0.50, 1000.0, is_maker=True)
    assert hl_taker > hl_maker > Decimal("0.00")


def test_binary_fractional_kelly_and_constitutional_caps() -> None:
    # Exact binary Kelly: p=0.60, c=0.50 -> f* = (0.60 - 0.50) / (1 - 0.50) = 0.20
    # Quarter-Kelly = 0.05, hard-capped at 0.02 (2.0%)!
    k = poe.compute_binary_kelly_fraction(0.60, 0.50, kelly_fraction=0.25)
    assert math.isclose(k["full_kelly_frac"], 0.20, abs_tol=1e-8)
    assert math.isclose(k["fractional_kelly_frac"], 0.05, abs_tol=1e-8)
    assert math.isclose(k["capped_risk_frac"], 0.02, abs_tol=1e-8)

    # Small edge stays below 2% cap: p=0.52, c=0.50 -> f* = 0.04, quarter-Kelly = 0.01
    k_small = poe.compute_binary_kelly_fraction(0.52, 0.50, kelly_fraction=0.25)
    assert math.isclose(k_small["capped_risk_frac"], 0.01, abs_tol=1e-8)

    # Zero/negative edge -> strictly zero stake
    assert poe.compute_binary_kelly_fraction(0.50, 0.50)["capped_risk_frac"] == 0.0
    assert poe.compute_binary_kelly_fraction(0.40, 0.55)["capped_risk_frac"] == 0.0

    # Constitutional cap violations fail closed in config validation
    with pytest.raises(ValueError):
        poe.PredictionOutcomeConfig(max_contract_risk_frac=0.025)
    with pytest.raises(ValueError):
        poe.PredictionOutcomeConfig(max_expiry_cluster_lockup_frac=0.20)
    with pytest.raises(ValueError):
        poe.PredictionOutcomeConfig(max_total_lockup_frac=1.25)
    with pytest.raises(ValueError):
        poe.PredictionOutcomeConfig(mm_min_tte_h=4.0)
    with pytest.raises(ValueError):
        poe.PredictionOutcomeConfig(mm_max_inventory_frac=0.05)
    with pytest.raises(ValueError):
        poe.PredictionOutcomeConfig(cross_max_quote_skew_ms=3_000)


# ---------------------------------------------------------------------------
# 4. Sleeve Microstructure Unit Tests (No-Mid, Dutch-Book, Cross-Venue, MM)
# ---------------------------------------------------------------------------
def test_dutch_book_question_arb_buy_and_mint_and_roe_gate() -> None:
    cfg = poe.PredictionOutcomeConfig(venue_mode=poe.VENUE_MODE_ALL_VENUES)
    now_ms = 1_770_000_000_000
    exp_7d = now_ms + 7 * poe.MS_PER_DAY
    exp_180d = now_ms + 180 * poe.MS_PER_DAY

    # BUY_ALL_BUNDLE: sum asks = 0.30 + 0.32 + 0.33 = 0.95 < 1.0
    q_buy = poe.DutchBookQuestionSnapshot(
        question_id="Q_BUY",
        venue=poe.VENUE_POLYMARKET,
        ts_ms=now_ms - 100,
        expiry_ts_ms=exp_7d,
        outcomes=(
            poe.OutcomeLegQuote("L1", 0.28, 0.30, 3000.0, 3000.0, now_ms - 100),
            poe.OutcomeLegQuote("L2", 0.30, 0.32, 3000.0, 3000.0, now_ms - 150),
            poe.OutcomeLegQuote("L3", 0.31, 0.33, 3000.0, 3000.0, now_ms - 120),
        ),
    )
    ev_buy = poe.evaluate_dutch_book_question(q_buy, now_ms, cfg)
    assert ev_buy["executable"] is True
    assert ev_buy["direction"] == "BUY_ALL_BUNDLE"
    assert ev_buy["ann_roe"] >= 0.10

    # MINT_SELL_ALL: sum bids = 0.40 + 0.36 + 0.30 = 1.06 > 1.0
    q_sell = poe.DutchBookQuestionSnapshot(
        question_id="Q_SELL",
        venue=poe.VENUE_HL_OUTCOMES,
        ts_ms=now_ms - 100,
        expiry_ts_ms=exp_7d,
        outcomes=(
            poe.OutcomeLegQuote("L1", 0.40, 0.43, 3000.0, 3000.0, now_ms - 100),
            poe.OutcomeLegQuote("L2", 0.36, 0.39, 3000.0, 3000.0, now_ms - 100),
            poe.OutcomeLegQuote("L3", 0.30, 0.33, 3000.0, 3000.0, now_ms - 100),
        ),
    )
    ev_sell = poe.evaluate_dutch_book_question(q_sell, now_ms, cfg)
    assert ev_sell["executable"] is True
    assert ev_sell["direction"] == "MINT_SELL_ALL"
    assert ev_sell["ann_roe"] >= 0.10

    # Below 10% annualized ROE gate on long 180-day lockup with tiny 1.5% edge -> REJECT
    q_low_roe = poe.DutchBookQuestionSnapshot(
        question_id="Q_LOW_ROE",
        venue=poe.VENUE_HL_OUTCOMES,
        ts_ms=now_ms - 100,
        expiry_ts_ms=exp_180d,
        outcomes=(
            poe.OutcomeLegQuote("L1", 0.47, 0.492, 5000.0, 5000.0, now_ms - 100),
            poe.OutcomeLegQuote("L2", 0.47, 0.493, 5000.0, 5000.0, now_ms - 100),
        ),
    )
    ev_low = poe.evaluate_dutch_book_question(q_low_roe, now_ms, cfg)
    assert ev_low["executable"] is False
    assert ev_low["reject_reason"] == "below_min_ann_roe"

    # HL_ONLY mode blocks Polymarket Dutch-Book question
    ev_hl_veto = poe.evaluate_dutch_book_question(
        q_buy, now_ms, poe.PredictionOutcomeConfig(venue_mode=poe.VENUE_MODE_HL_ONLY)
    )
    assert ev_hl_veto["executable"] is False
    assert ev_hl_veto["reject_reason"] == "hl_only_venue_veto"


def test_cross_venue_poly_kalshi_hl_arb_guards() -> None:
    cfg_all = poe.PredictionOutcomeConfig(venue_mode=poe.VENUE_MODE_ALL_VENUES)
    cfg_hl = poe.PredictionOutcomeConfig(venue_mode=poe.VENUE_MODE_HL_ONLY)
    now_ms = 1_770_000_000_000
    exp_7d = now_ms + 7 * poe.MS_PER_DAY

    # Valid cross-venue parity arb: Poly YES ask 0.44 + Kalshi NO ask (1 - 0.51 = 0.49) = 0.93
    good_pair = poe.CrossVenueBinaryPair(
        pair_id="XV_GOOD",
        event_name="BTC_ABOVE_100K",
        venue_a=poe.VENUE_POLYMARKET,
        venue_b=poe.VENUE_KALSHI,
        expiry_ts_ms=exp_7d,
        ts_a_ms=now_ms - 500,
        yes_bid_a=0.42,
        yes_ask_a=0.44,
        yes_bid_usd_a=5000.0,
        yes_ask_usd_a=5000.0,
        ts_b_ms=now_ms - 900,
        yes_bid_b=0.51,
        yes_ask_b=0.53,
        yes_bid_usd_b=5000.0,
        yes_ask_usd_b=5000.0,
    )
    ev_ok = poe.evaluate_cross_venue_binary_pair(good_pair, now_ms, cfg_all)
    assert ev_ok["executable"] is True
    assert ev_ok["direction"] == "YES_A_NO_B"
    assert ev_ok["resolution_haircut"] == pytest.approx(0.005, abs=1e-9)
    assert ev_ok["skew_ms"] == 400

    # HL_ONLY mode unconditionally vetoes
    ev_hl = poe.evaluate_cross_venue_binary_pair(good_pair, now_ms, cfg_hl)
    assert ev_hl["executable"] is False
    assert ev_hl["reject_reason"] == "hl_only_venue_veto"

    # Quote-skew freshness guard (> 2000 ms between A and B)
    skewed_pair = poe.replace(good_pair, ts_a_ms=now_ms - 100, ts_b_ms=now_ms - 2_500)
    ev_skew = poe.evaluate_cross_venue_binary_pair(skewed_pair, now_ms, cfg_all)
    assert ev_skew["executable"] is False
    assert ev_skew["reject_reason"] == "quote_skew_exceeded"

    # Stale quote guard (both quotes synced, but 3500 ms old > 2000 ms)
    stale_pair = poe.replace(good_pair, ts_a_ms=now_ms - 3_500, ts_b_ms=now_ms - 3_600)
    ev_stale = poe.evaluate_cross_venue_binary_pair(stale_pair, now_ms, cfg_all)
    assert ev_stale["executable"] is False
    assert ev_stale["reject_reason"] == "stale_quote"

    # Resolution-rule mismatch haircut (50 bp) vetoes thin 30 bp nominal edge
    # Poly YES ask 0.490 + HL NO ask (1 - 0.494 = 0.506) = 0.996 (40 bp raw -> < 50 bp haircut!)
    thin_pair = poe.CrossVenueBinaryPair(
        pair_id="XV_THIN",
        event_name="THIN_SPREAD",
        venue_a=poe.VENUE_POLYMARKET,
        venue_b=poe.VENUE_HL_OUTCOMES,
        expiry_ts_ms=exp_7d,
        ts_a_ms=now_ms - 200,
        yes_bid_a=0.480,
        yes_ask_a=0.490,
        yes_bid_usd_a=5000.0,
        yes_ask_usd_a=5000.0,
        ts_b_ms=now_ms - 300,
        yes_bid_b=0.494,
        yes_ask_b=0.504,
        yes_bid_usd_b=5000.0,
        yes_ask_usd_b=5000.0,
    )
    ev_thin = poe.evaluate_cross_venue_binary_pair(thin_pair, now_ms, cfg_all)
    assert ev_thin["executable"] is False
    assert ev_thin["reject_reason"] == "below_resolution_haircut"


def test_passive_binary_mm_gamma_cliff_inventory_skew_and_vol_spike() -> None:
    cfg = poe.PredictionOutcomeConfig()
    now_ms = 1_770_000_000_000

    base_q = poe.PassiveMMQuoteSnapshot(
        contract_id="MM_1",
        venue=poe.VENUE_HL_OUTCOMES,
        ts_ms=now_ms - 100,
        expiry_ts_ms=now_ms + 24 * poe.MS_PER_HOUR,
        bid=0.48,
        ask=0.52,
        bid_usd=5000.0,
        ask_usd=5000.0,
        order_flow_buy_usd=8000.0,
        order_flow_sell_usd=8000.0,
    )

    # Gamma cliff veto inside 6 hours
    near_exp = poe.replace(base_q, expiry_ts_ms=now_ms + int(5.5 * poe.MS_PER_HOUR))
    r_cliff = poe.compute_passive_mm_quotes(near_exp, now_ms, 0.0, 1.0, 0.50, cfg)
    assert r_cliff["active"] is False
    assert r_cliff["reject_reason"] == "gamma_cliff_veto"

    # Normal calm quoting: strictly passive (never crosses touch)
    r_calm = poe.compute_passive_mm_quotes(base_q, now_ms, 0.0, 1.0, 0.50, cfg)
    assert r_calm["active"] is True
    assert r_calm["quote_bid"] <= base_q.bid + 1e-9
    assert r_calm["quote_ask"] >= base_q.ask - 1e-9

    # Positive YES inventory skews reservation price DOWN; negative skews UP
    r_long = poe.compute_passive_mm_quotes(base_q, now_ms, 0.015, 1.0, 0.50, cfg)
    r_short = poe.compute_passive_mm_quotes(base_q, now_ms, -0.015, 1.0, 0.50, cfg)
    assert r_long["reservation_px"] < r_calm["reservation_px"] < r_short["reservation_px"]

    # At full +2% inventory cap, allow_bid flips False (blocks accumulating more YES!)
    r_cap = poe.compute_passive_mm_quotes(base_q, now_ms, 0.02, 1.0, 0.50, cfg)
    assert r_cap["allow_bid"] is False
    assert r_cap["allow_ask"] is True

    # Causal vol spike widens spread; extreme vol spike halts quoting completely
    r_spike = poe.compute_passive_mm_quotes(base_q, now_ms, 0.0, 1.90, 0.50, cfg)
    assert r_spike["active"] is True
    assert r_spike["quoted_spread"] > r_calm["quoted_spread"]
    assert r_spike["adverse_mult"] > 1.5

    r_halt = poe.compute_passive_mm_quotes(base_q, now_ms, 0.0, 2.75, 0.50, cfg)
    assert r_halt["active"] is False
    assert r_halt["reject_reason"] == "vol_spike_halt"


def test_no_mid_fill_and_depth_cap_on_digital_entry() -> None:
    # Construct a 15-day mini panel where a digital contract has fair_prob ~ 0.65,
    # bid = 0.50, ask = 0.64 (mid = 0.57 -> mid-fill would falsely claim 8c edge,
    # but executable ask = 0.64 gives only 1c < digital_min_edge 3.5c -> MUST NOT TRADE!).
    start_ms = 1_770_000_000_000
    days = []
    for t in range(15):
        b_open = start_ms + t * poe.MS_PER_DAY
        b_close = b_open + poe.MS_PER_DAY
        dec_ms = b_close + 1000
        quotes = ()
        if t == 10:
            # Fair prob for ATM 3-day BTC digital at 60% vol is ~0.49; set strike below spot for ~0.65
            # Check exact BS prob so ask sits strictly within 1c of fair_prob while mid is 8c below!
            fair_p = poe.price_european_digital_bs(100_000.0, 97_500.0, 3.0 / 365.0, 0.60)["fair_prob"]
            q_nomid = poe.OutcomeQuoteBar(
                ts_ms=dec_ms - 100,
                outcome_id="NO_MID_TRAP",
                name="template:binaryPrice",
                venue=poe.VENUE_HL_OUTCOMES,
                bid=round(fair_p - 0.075, 4),
                ask=round(fair_p - 0.010, 4),  # Only 1.0c below fair (below 3.5c min_edge), while mid is 4.25c below!
                bid_usd=5000.0,
                ask_usd=5000.0,
                perp="BTC",
                strike_k=97_500.0,
                expiry_ts_ms=dec_ms + 3 * poe.MS_PER_DAY,
                px=100_000.0,
            )
            # Also include a genuine mispriced contract with tiny $250 depth to verify depth capping!
            q_thin_depth = poe.OutcomeQuoteBar(
                ts_ms=dec_ms - 100,
                outcome_id="DEPTH_CAP_TEST",
                name="template:binaryPrice",
                venue=poe.VENUE_HL_OUTCOMES,
                bid=round(fair_p - 0.14, 4),
                ask=round(fair_p - 0.10, 4),
                bid_usd=250.0,
                ask_usd=250.0,  # Hard touch depth cap of $250 despite 2% NAV = $4,000!
                perp="BTC",
                strike_k=97_500.0,
                expiry_ts_ms=dec_ms + 3 * poe.MS_PER_DAY,
                px=100_000.0,
            )
            quotes = (q_nomid, q_thin_depth)
        days.append(
            poe.PredictionDayBar(
                date_str=poe._date_str_from_ms(b_open),
                bar_open_ts_ms=b_open,
                bar_close_ts_ms=b_close,
                arrival_ts_ms=b_close + 200,
                decision_ts_ms=dec_ms,
                spot_prices={"BTC": 100_000.0},
                bvol_iv={"BTC": 0.60},
                digital_quotes=quotes,
                settlements={"DEPTH_CAP_TEST": 1.0} if t == 13 else {},
                settlement_arrival_ts_ms={"DEPTH_CAP_TEST": dec_ms} if t == 13 else {},
            )
        )
    panel = poe.PredictionOutcomePanel(days=tuple(days))
    sim = poe.simulate_prediction_outcome_engine(
        panel,
        poe.PredictionOutcomeConfig(initial_capital_usd=200_000.0, digital_bvol_blend=1.0),
    )
    entered_ids = {r["contract_key"] for r in sim["settled_contracts"] + sim["open_contracts"]}
    assert "NO_MID_TRAP" not in entered_ids
    assert "DEPTH_CAP_TEST" in entered_ids
    depth_rec = [r for r in sim["settled_contracts"] if r["contract_key"] == "DEPTH_CAP_TEST"][0]
    assert depth_rec["stake_usd"] <= 250.0
    assert sim["nav_conservation_residual_usd"] == 0.0


# ---------------------------------------------------------------------------
# 5. Full Simulation: Exact Decimal NAV Accounting, Mode Isolation, Caps & Fail-Closed
# ---------------------------------------------------------------------------
def test_simulation_exact_decimal_nav_conservation_and_zero_ruin() -> None:
    panel = poe.build_prediction_fixture_panel(n_days=200, seed=20261123, venue_mode=poe.VENUE_MODE_ALL_VENUES)
    cfg = poe.PredictionOutcomeConfig(venue_mode=poe.VENUE_MODE_ALL_VENUES, initial_capital_usd=200_000.0)
    sim = poe.simulate_prediction_outcome_engine(panel, cfg)

    assert sim["n_days"] == 200
    assert sim["nav_conservation_residual_usd"] == 0.0
    assert sim["min_free_cash_usd"] >= 0.0
    assert sim["binary_ruin_events"] == 0
    assert sim["max_single_contract_risk_frac_observed"] <= 0.02 + 1e-6
    assert sim["max_expiry_cluster_lockup_frac_observed"] <= 0.15 + 1e-6
    assert sim["max_total_lockup_frac_observed"] <= 1.0
    assert len(sim["daily_dates"]) == 200
    assert len(sim["daily_net_returns"]) == 200
    assert len(sim["daily_nav_curve"]) == 200
    assert len(sim["prefix_sha256_16"]) == 16

    # All 4 sleeves active and trading in ALL_VENUES mode
    for sid in poe.SLEEVE_IDS:
        assert sim["sleeve_attribution"][sid]["active"] is True
        assert sim["sleeve_attribution"][sid]["trade_count"] > 0

    # Per-sleeve daily net returns sum identically to portfolio daily net return!
    for t in range(sim["n_days"]):
        s_sum = sum(sim["sleeve_attribution"][sid]["daily_net_returns"][t] for sid in poe.SLEEVE_IDS)
        assert math.isclose(s_sum, sim["daily_net_returns"][t], abs_tol=1e-6)

    # Positive net performance & realistic non-buggy risk/return profile
    assert sim["total_net_pnl_usd"] > 0.0
    assert sim["net_metrics"]["sharpe"] > 0.8
    assert sim["net_metrics"]["max_drawdown"] < 0.15

    # Intentional decoys inside fixture exercised guards
    assert sim["rejections"]["quote_skew_exceeded"] > 0
    assert sim["rejections"]["below_resolution_haircut"] > 0
    assert sim["rejections"]["gamma_cliff_veto"] > 0


def test_hl_only_vs_all_venues_mode_isolation() -> None:
    panel = poe.build_prediction_fixture_panel(n_days=120, seed=20261123, venue_mode=poe.VENUE_MODE_ALL_VENUES)
    sim_hl = poe.simulate_prediction_outcome_engine(
        panel, poe.PredictionOutcomeConfig(venue_mode=poe.VENUE_MODE_HL_ONLY)
    )
    sim_all = poe.simulate_prediction_outcome_engine(
        panel, poe.PredictionOutcomeConfig(venue_mode=poe.VENUE_MODE_ALL_VENUES)
    )

    xv_hl = sim_hl["sleeve_attribution"][poe.SLEEVE_CROSS_VENUE]
    assert xv_hl["active"] is False
    assert xv_hl["trade_count"] == 0
    assert xv_hl["total_net_pnl_usd"] == 0.0
    assert all(r == 0.0 for r in xv_hl["daily_net_returns"])
    assert sim_hl["rejections"]["hl_only_venue_veto"] > 0
    assert sim_hl["nav_conservation_residual_usd"] == 0.0

    # In ALL_VENUES mode, cross-venue sleeve actively trades
    xv_all = sim_all["sleeve_attribution"][poe.SLEEVE_CROSS_VENUE]
    assert xv_all["active"] is True
    assert xv_all["trade_count"] > 0
    assert xv_all["total_net_pnl_usd"] > 0.0


def test_expiry_cluster_lockup_cap_strict_enforcement() -> None:
    # 16 simultaneous mispriced binary contracts ALL sharing the exact same expiry cluster!
    # At 2% each, unconstrained would lock 32% > 15%; engine MUST cap strictly <= 15%!
    start_ms = 1_770_000_000_000
    days = []
    shared_exp_ms = start_ms + 14 * poe.MS_PER_DAY + 1000
    for t in range(16):
        b_open = start_ms + t * poe.MS_PER_DAY
        b_close = b_open + poe.MS_PER_DAY
        dec_ms = b_close + 1000
        quotes = []
        if t == 10:
            fair_p = poe.price_european_digital_bs(100_000.0, 98_000.0, 4.0 / 365.0, 0.60)["fair_prob"]
            for i in range(16):
                quotes.append(
                    poe.OutcomeQuoteBar(
                        ts_ms=dec_ms - 100,
                        outcome_id=f"CLUSTER_C_{i:02d}",
                        name="template:binaryPrice",
                        venue=poe.VENUE_HL_OUTCOMES,
                        bid=round(fair_p - 0.16, 4),
                        ask=round(fair_p - 0.12, 4),
                        bid_usd=20_000.0,
                        ask_usd=20_000.0,
                        perp="BTC",
                        strike_k=98_000.0,
                        expiry_ts_ms=shared_exp_ms,
                        px=100_000.0,
                        expiry_cluster="SHARED_CLUSTER_X",
                    )
                )
        settle_map = {f"CLUSTER_C_{i:02d}": 1.0 for i in range(16)} if t == 14 else {}
        days.append(
            poe.PredictionDayBar(
                date_str=poe._date_str_from_ms(b_open),
                bar_open_ts_ms=b_open,
                bar_close_ts_ms=b_close,
                arrival_ts_ms=b_close + 200,
                decision_ts_ms=dec_ms,
                spot_prices={"BTC": 100_000.0},
                bvol_iv={"BTC": 0.60},
                digital_quotes=tuple(quotes),
                settlements=settle_map,
            )
        )

    sim = poe.simulate_prediction_outcome_engine(
        poe.PredictionOutcomePanel(days=tuple(days)),
        poe.PredictionOutcomeConfig(
            initial_capital_usd=200_000.0,
            kelly_fraction=0.40,
            digital_max_concurrent_frac=0.25,
            digital_bvol_blend=1.0,
        ),
    )
    assert sim["max_single_contract_risk_frac_observed"] <= 0.02 + 1e-6
    assert sim["max_expiry_cluster_lockup_frac_observed"] <= 0.15 + 1e-6
    assert sim["rejections"]["expiry_cluster_cap"] > 0
    assert sim["nav_conservation_residual_usd"] == 0.0


def test_fail_closed_clock_disorder_stale_bar_and_nan_rejection() -> None:
    start_ms = 1_770_000_000_000
    b0_open = start_ms
    b0_close = b0_open + poe.MS_PER_DAY
    b1_open = b0_open + poe.MS_PER_DAY
    b1_close = b1_open + poe.MS_PER_DAY
    b2_open = b1_open + poe.MS_PER_DAY
    b2_close = b2_open + poe.MS_PER_DAY

    bad_quote = poe.OutcomeQuoteBar(
        ts_ms=b0_close + 500,
        outcome_id="NAN_Q",
        name="template:binaryPrice",
        venue=poe.VENUE_HL_OUTCOMES,
        bid=float("nan"),
        ask=0.55,
        bid_usd=5000.0,
        ask_usd=5000.0,
        perp="BTC",
        strike_k=95_000.0,
        expiry_ts_ms=b0_close + 3 * poe.MS_PER_DAY,
        px=100_000.0,
    )
    crossed_quote = poe.replace(bad_quote, outcome_id="CROSSED_Q", bid=0.60, ask=0.55)

    days = (
        # Day 0: valid clock, invalid/crossed quotes rejected cleanly
        poe.PredictionDayBar(
            date_str=poe._date_str_from_ms(b0_open),
            bar_open_ts_ms=b0_open,
            bar_close_ts_ms=b0_close,
            arrival_ts_ms=b0_close + 200,
            decision_ts_ms=b0_close + 1000,
            spot_prices={"BTC": 100_000.0},
            bvol_iv={"BTC": 0.60},
            digital_quotes=(bad_quote, crossed_quote),
        ),
        # Day 1: non-monotonic bar_open_ts_ms (duplicate of day 0) -> fail closed unknown_timestamp
        poe.PredictionDayBar(
            date_str=poe._date_str_from_ms(b0_open),
            bar_open_ts_ms=b0_open,
            bar_close_ts_ms=b0_close,
            arrival_ts_ms=b0_close + 200,
            decision_ts_ms=b0_close + 1000,
            spot_prices={"BTC": 100_000.0},
            bvol_iv={"BTC": 0.60},
        ),
        # Day 2: stale bar (> 48h old at decision_ts_ms) -> fail closed stale_bar
        poe.PredictionDayBar(
            date_str=poe._date_str_from_ms(b2_open),
            bar_open_ts_ms=b2_open,
            bar_close_ts_ms=b2_close,
            arrival_ts_ms=b2_close + 200,
            decision_ts_ms=b2_close + 3 * poe.MS_PER_DAY,
            spot_prices={"BTC": 100_000.0},
            bvol_iv={"BTC": 0.60},
        ),
    )

    sim = poe.simulate_prediction_outcome_engine(poe.PredictionOutcomePanel(days=days))
    assert sim["rejections"]["invalid_market_data"] >= 1
    assert sim["rejections"]["crossed_book"] >= 1
    assert sim["rejections"]["unknown_timestamp"] >= 1
    assert sim["rejections"]["stale_bar"] >= 1
    assert sim["contract_audit"]["total_entered"] == 0
    assert sim["nav_conservation_residual_usd"] == 0.0


# ---------------------------------------------------------------------------
# 6. Full Institutional Proof Suite (Lookahead, Cost Stress, Capacity, Crises, PWF, PBO, DSR)
# ---------------------------------------------------------------------------
def test_mandatory_lookahead_shuffling_proof_and_null_control() -> None:
    panel = poe.build_prediction_fixture_panel(n_days=140, seed=20261123)
    cfg = poe.PredictionOutcomeConfig()
    audit = poe.verify_prediction_lookahead_invariance(panel, cfg, cutoff_idx=70, seed=999, n_null_shuffles=5)

    assert audit["prefix_invariance_passed"] is True
    assert audit["mismatches"] == 0
    assert audit["base_prefix_sha256_16"] == audit["mutated_prefix_sha256_16"]
    assert len(audit["prefix_sha256_16"]) == 16
    assert audit["null_control_passed"] is True
    assert audit["passed"] is True
    assert audit["null_digital_mean_pnl_usd"] < audit["baseline_digital_pnl_usd"]


def test_cost_stress_1x_to_3x_monotonic_and_breakeven() -> None:
    panel = poe.build_prediction_fixture_panel(n_days=180, seed=20261123)
    cfg = poe.PredictionOutcomeConfig()
    cs = poe.run_prediction_cost_stress(panel, cfg)

    mults = [row["cost_mult"] for row in cs["ladder"]]
    assert mults == [1.0, 1.5, 2.0, 3.0]
    assert cs["monotonic_return_decay"] is True
    assert cs["monotonic_sharpe_decay"] is True
    row_2x = [r for r in cs["ladder"] if r["cost_mult"] == 2.0][0]
    assert row_2x["positive_net_return"] is True
    assert cs["cost_breakeven_mult"] > 2.0
    assert cs["regating_2x_net_return"] > 0.0


def test_capacity_curve_reflects_real_binary_depth_limits() -> None:
    panel = poe.build_prediction_fixture_panel(n_days=120, seed=20261123)
    cfg = poe.PredictionOutcomeConfig()
    cap = poe.run_prediction_capacity_curve(panel, cfg)

    assert len(cap["curve"]) == len(poe.DEFAULT_CAPACITY_AUM_TIERS_USD)
    assert cap["depth_saturation_observed"] is True
    first_pt = cap["curve"][0]
    last_pt = cap["curve"][-1]
    assert last_pt["depth_fill_utilization"] < first_pt["depth_fill_utilization"]
    assert cap["ann_return_250m"] < cap["ann_return_100k"]
    assert cap["effective_depth_ceiling_usd"] > 0.0
    assert cap["breakeven_aum_usd"] > 0.0


def test_seven_crisis_stress_with_oracle_dispute_and_liquidity_freeze() -> None:
    cfg = poe.PredictionOutcomeConfig(venue_mode=poe.VENUE_MODE_ALL_VENUES)
    crises = poe.run_prediction_seven_crisis_stress(cfg, survival_dd_limit=0.15)

    assert crises["total_scenarios"] == 7
    assert crises["survived_count"] == 7
    assert crises["all_survived"] is True
    assert crises["insolvency_count"] == 0
    assert crises["worst_guarded_drawdown"] <= 0.15

    expected_ids = {cid for cid, _ in poe.CANONICAL_SEVEN_CRISES}
    observed_ids = {s["scenario_id"] for s in crises["scenarios"]}
    assert observed_ids == expected_ids

    for sc in crises["scenarios"]:
        assert sc["guarded_drawdown"] < sc["unguarded_drawdown"]
        assert sc["oracle_dispute_haircut"] > 0.0
        assert sc["liquidity_freeze_frac"] > 0.0
        assert sc["mm_vol_spike_halted"] is True


def test_purged_walk_forward_oos_and_cscv_pbo_and_dsr() -> None:
    panel = poe.build_prediction_fixture_panel(n_days=180, seed=20261123)
    cfg = poe.PredictionOutcomeConfig()

    pwf = poe.run_prediction_purged_walk_forward(panel, cfg, n_splits=4, purge_days=5, embargo_days=3)
    assert pwf["n_splits"] >= 3
    assert pwf["purge_days"] == 5
    assert pwf["embargo_days"] == 3
    for fold in pwf["folds"]:
        # Strict purge + embargo gap between train_end and test_start
        assert fold["test_range"][0] - fold["train_range"][1] == 1 + 5 + 3
    assert pwf["oos_net_metrics"]["cumulative_return"] > 0.0

    pbo = poe.compute_prediction_cscv_pbo(panel, cfg, n_blocks=8)
    assert pbo["n_combinations"] == 70  # C(8, 4) = 70
    assert 0.0 <= pbo["pbo"] <= 1.0
    assert pbo["passes_pbo_gate"] is True

    # DSR evaluated strictly at firm N=320 and FIRM_SR_SD=0.91
    sim = poe.simulate_prediction_outcome_engine(panel, cfg)
    nm = sim["net_metrics"]
    assert nm["expected_max_sharpe_ann"] > 2.0
    assert 0.0 <= nm["dsr"] <= 1.0
    assert 0.0 <= nm["psr"] <= 1.0


def test_meucci_enb_and_var_cvar_monotonicity() -> None:
    panel = poe.build_prediction_fixture_panel(n_days=180, seed=20261123, venue_mode=poe.VENUE_MODE_ALL_VENUES)
    sim = poe.simulate_prediction_outcome_engine(panel, poe.PredictionOutcomeConfig())

    enb = sim["meucci_enb"]
    assert enb["active_sleeves"] == 4
    assert enb["enb"] > 1.8
    assert enb["max_abs_pairwise_corr"] < 0.85

    nm = sim["net_metrics"]
    assert nm["var_95"] <= nm["cvar_95"] + 1e-9
    assert nm["var_99"] <= nm["cvar_99"] + 1e-9
    assert nm["var_95"] <= nm["var_99"] + 1e-9
    assert nm["cvar_95"] <= nm["cvar_99"] + 1e-9


# ---------------------------------------------------------------------------
# 7. Isolated Disk Loader (Empty State & Real HL Outcomes + Binance BVOL Schema)
# ---------------------------------------------------------------------------
def test_isolated_disk_loader_empty_and_real_parquet_schema(tmp_path: Path) -> None:
    # 1. Missing directories -> honest empty panel (zero fabricated rows)
    empty_panel = poe.load_outcomes_panel_from_disk(tmp_path)
    assert empty_panel.provenance == "DISK_EMPTY_NO_DATA"
    assert len(empty_panel.days) == 0
    empty_sim = poe.simulate_prediction_outcome_engine(empty_panel)
    assert empty_sim["n_days"] == 0
    assert empty_sim["nav_conservation_residual_usd"] == 0.0
    assert empty_sim["final_nav_usd"] == empty_sim["initial_capital_usd"]

    # 2. Populate exact real on-disk schema: data/hl/outcomes/*.parquet, questions/*.parquet, data/binance_bvol/*.parquet
    outcomes_dir = tmp_path / "data" / "hl" / "outcomes"
    questions_dir = outcomes_dir / "questions"
    bvol_dir = tmp_path / "data" / "binance_bvol"
    questions_dir.mkdir(parents=True)
    bvol_dir.mkdir(parents=True)

    # Binance BVOL daily parquet (index = UTC dates, column = "iv" in vol points e.g. 58.0 -> 0.58)
    bvol_dates = pd.date_range("2026-11-08", periods=8, freq="D")
    pd.DataFrame({"iv": [58.0, 60.0, 62.0, 61.0, 59.0, 57.0, 58.5, 60.0]}, index=bvol_dates).to_parquet(
        bvol_dir / "BTC.parquet"
    )
    pd.DataFrame({"iv": [72.0, 74.0, 73.0, 71.0, 70.0, 69.0, 71.0, 73.0]}, index=bvol_dates).to_parquet(
        bvol_dir / "ETH.parquet"
    )

    # Hyperliquid outcomes daily parquet files matching exact hl_outcomes.py columns:
    # ts, outcome, name, bid, ask, bid_usd, ask_usd, perp, K, expiry, px
    # Recorded fresh at 23:59:50 UTC (11s before daily decision_ms = next day 00:00:01 UTC).
    for d_off, (d_str, btc_p) in enumerate(
        [
            ("2026-11-10", 95_000.0),
            ("2026-11-11", 96_200.0),
            ("2026-11-12", 97_500.0),
            ("2026-11-13", 98_400.0),
            ("2026-11-14", 99_100.0),
        ]
    ):
        rows = [
            {
                "ts": pd.Timestamp(f"{d_str} 23:59:50"),
                "arrival_ts": pd.Timestamp(f"{d_str} 23:59:52"),
                "outcome": 5001,
                "name": "template:binaryPrice",
                "bid": 0.34 if d_off == 0 else (0.95 if d_off == 3 else 0.62),
                "ask": 0.38 if d_off == 0 else (0.98 if d_off == 3 else 0.66),
                "bid_usd": 4_200.0,
                "ask_usd": 4_200.0,
                "perp": "BTC",
                "K": 94_500.0,
                "expiry": pd.Timestamp("2026-11-13 20:00:00"),
                "px": btc_p,
            }
        ]
        if d_off == 4:
            rows[0]["outcome"] = 5002
            rows[0]["K"] = 100_000.0
            rows[0]["expiry"] = pd.Timestamp("2026-11-17 20:00:00")
            rows[0]["bid"] = 0.44
            rows[0]["ask"] = 0.48
        pd.DataFrame(rows).to_parquet(outcomes_dir / f"{d_str}.parquet")

    # Optional HL questions parquet: complete recorded bid-only multi-leg book with explicit expiry & receipt
    pd.DataFrame(
        [
            {
                "ts": pd.Timestamp("2026-11-11 23:59:50"),
                "arrival_ts": pd.Timestamp("2026-11-11 23:59:52"),
                "question": "Who wins weekly volume crown?",
                "n": 3,
                "expiry": pd.Timestamp("2026-11-18 20:00:00"),
                "leg_outcome_ids": ["6001", "6002", "6003"],
                "leg_bids": [0.40, 0.36, 0.30],
                "leg_bid_usds": [2_200.0, 2_000.0, 1_800.0],
            }
        ]
    ).to_parquet(questions_dir / "2026-11-11.parquet")

    loaded = poe.load_outcomes_panel_from_disk(tmp_path)
    assert loaded.provenance == "DISK_PARQUET_REAL"
    assert len(loaded.days) == 5
    # Verify causal 1-day BVOL availability lag (2026-11-09 BVOL=60.0 -> 0.60 available on 2026-11-10!)
    assert loaded.days[0].bvol_iv["BTC"] == pytest.approx(0.60, abs=1e-6)
    assert loaded.days[0].bvol_iv["ETH"] == pytest.approx(0.74, abs=1e-6)
    # Without authoritative resolution file/column, NO settlements are fabricated from quotes!
    assert all(d.settlements == {} for d in loaded.days)

    sim_disk = poe.simulate_prediction_outcome_engine(
        loaded, poe.PredictionOutcomeConfig(venue_mode=poe.VENUE_MODE_HL_ONLY)
    )
    assert sim_disk["n_days"] == 5
    assert sim_disk["nav_conservation_residual_usd"] == 0.0
    assert sim_disk["contract_audit"]["total_entered"] >= 1
    assert sim_disk["sleeve_attribution"][poe.SLEEVE_DUTCH_BOOK]["trade_count"] >= 1
    assert sim_disk["sleeve_attribution"][poe.SLEEVE_CROSS_VENUE]["trade_count"] == 0


# ---------------------------------------------------------------------------
# 8. Master Institutional Summary, Strict RFC-8259 JSON & Determinism
# ---------------------------------------------------------------------------
def test_build_prediction_outcome_summary_strict_rfc8259_json_and_determinism() -> None:
    s1 = poe.build_prediction_outcome_summary(n_days=140, seed=20261123)
    s2 = poe.build_prediction_outcome_summary(n_days=140, seed=20261123)

    assert len(s1["summary_sha256"]) == 64
    assert s1["summary_sha256"] == s2["summary_sha256"]
    assert s1["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert s1["live_order_capable"] is False
    assert s1["fee_schedule_verified"] is False
    assert s1["benchmark"]["nav_conservation_residual_usd"] == 0.0
    assert s1["hl_only_verification"]["cross_venue_trade_count"] == 0
    assert s1["hl_only_verification"]["cross_venue_net_pnl_usd"] == 0.0
    assert s1["lookahead_invariance_audit"]["passed"] is True
    assert s1["seven_crisis_stress"]["all_survived"] is True

    # Strict RFC-8259 JSON serialization check (`allow_nan=False`, no negative-zero tokens)
    import re
    raw_json = json.dumps(s1, allow_nan=False, sort_keys=True)
    assert "NaN" not in raw_json
    assert "Infinity" not in raw_json
    assert re.search(r"-0\.0(?=[,}\]\s])", raw_json) is None
    roundtrip = json.loads(raw_json)
    assert roundtrip["summary_sha256"] == s1["summary_sha256"]


# ---------------------------------------------------------------------------
# 9. Adversarial Audit W17-A Regressions (Settlements, Stale/Future Quotes, Bid-Only Dutch, Null, Stress)
# ---------------------------------------------------------------------------
def test_w17a_no_retroactive_settlement_inference_requires_authoritative_resolution_arrival(
    tmp_path: Path,
) -> None:
    # Part 1: Disk loader NEVER infers binary cash settlement from later quotes (mid >= 0.90)
    outcomes_dir = tmp_path / "data" / "hl" / "outcomes"
    outcomes_dir.mkdir(parents=True)
    for d_str, bid_v, ask_v, oid in (
        ("2026-11-10", 0.34, 0.38, 7001),
        ("2026-11-11", 0.96, 0.99, 7001),
        ("2026-11-12", 0.50, 0.54, 7002),
    ):
        pd.DataFrame(
            [
                {
                    "ts": pd.Timestamp(f"{d_str} 23:59:50"),
                    "outcome": oid,
                    "name": "template:binaryPrice",
                    "bid": bid_v,
                    "ask": ask_v,
                    "bid_usd": 4_000.0,
                    "ask_usd": 4_000.0,
                    "perp": "BTC",
                    "K": 94_000.0,
                    "expiry": pd.Timestamp("2026-11-11 20:00:00") if oid == 7001 else pd.Timestamp("2026-11-15 20:00:00"),
                    "px": 95_000.0,
                }
            ]
        ).to_parquet(outcomes_dir / f"{d_str}.parquet")

    loaded_no_res = poe.load_outcomes_panel_from_disk(tmp_path)
    assert all(d.settlements == {} for d in loaded_no_res.days)

    # Part 2: Simulator NEVER settles from daily spot_prices fallback or future resolution arrival!
    start_ms = 1_770_000_000_000
    exp_day2_ms = start_ms + 3 * poe.MS_PER_DAY  # Expires at end of day 2
    fair_p = poe.price_european_digital_bs(100_000.0, 97_500.0, 2.0 / 365.0, 0.60)["fair_prob"]

    days = []
    for t in range(5):
        b_open = start_ms + t * poe.MS_PER_DAY
        b_close = b_open + poe.MS_PER_DAY
        dec_ms = b_close + 1_000
        quotes = ()
        if t == 0:
            quotes = (
                poe.OutcomeQuoteBar(
                    ts_ms=dec_ms - 500,
                    outcome_id="AUTH_SETTLE_1",
                    name="template:binaryPrice",
                    venue=poe.VENUE_HL_OUTCOMES,
                    bid=round(fair_p - 0.14, 4),
                    ask=round(fair_p - 0.10, 4),
                    bid_usd=5_000.0,
                    ask_usd=5_000.0,
                    perp="BTC",
                    strike_k=97_500.0,
                    expiry_ts_ms=exp_day2_ms,
                    px=100_000.0,
                ),
            )
        settles = {}
        settle_arr = {}
        if t == 3:
            # Future resolution_arrival_ts_ms > decision_ts_ms -> MUST NOT settle on day 3!
            settles = {"AUTH_SETTLE_1": 1.0}
            settle_arr = {"AUTH_SETTLE_1": dec_ms + 5_000}
        elif t == 4:
            # Genuine authoritative resolution arrival <= decision_ts_ms -> settles cleanly on day 4!
            settles = {"AUTH_SETTLE_1": 1.0}
            settle_arr = {"AUTH_SETTLE_1": dec_ms - 100}
        days.append(
            poe.PredictionDayBar(
                date_str=poe._date_str_from_ms(b_open),
                bar_open_ts_ms=b_open,
                bar_close_ts_ms=b_close,
                arrival_ts_ms=b_close + 200,
                decision_ts_ms=dec_ms,
                spot_prices={"BTC": 120_000.0},  # Way above strike — must NEVER settle from daily spot!
                bvol_iv={"BTC": 0.60},
                digital_quotes=quotes,
                settlements=settles,
                settlement_arrival_ts_ms=settle_arr,
            )
        )

    cfg = poe.PredictionOutcomeConfig(digital_bvol_blend=1.0)
    # Through day 3 (matured on day 2, no valid arrival by day 3): position MUST stay OPEN!
    sim_day3 = poe.simulate_prediction_outcome_engine(poe.PredictionOutcomePanel(days=tuple(days[:4])), cfg)
    assert sim_day3["contract_audit"]["settled"] == 0
    assert sim_day3["contract_audit"]["open"] == 1
    assert sim_day3["open_contracts"][0]["contract_key"] == "AUTH_SETTLE_1"
    assert sim_day3["rejections"]["unknown_timestamp"] >= 1

    # Through day 4 (genuine resolution_arrival_ts_ms <= decision_ts_ms): settles cleanly on day 4!
    sim_day4 = poe.simulate_prediction_outcome_engine(poe.PredictionOutcomePanel(days=tuple(days)), cfg)
    assert sim_day4["contract_audit"]["settled"] == 1
    assert sim_day4["contract_audit"]["open"] == 0
    assert sim_day4["settled_contracts"][0]["settle_date"] == days[4].date_str
    assert sim_day4["nav_conservation_residual_usd"] == 0.0


def test_w17a_stale_50401s_quotes_and_future_quotes_fail_closed_for_fills_and_nav() -> None:
    start_ms = 1_770_000_000_000
    fair_p = poe.price_european_digital_bs(100_000.0, 97_500.0, 3.0 / 365.0, 0.60)["fair_prob"]

    b0_open = start_ms
    b0_close = b0_open + poe.MS_PER_DAY
    dec0 = b0_close + 1_000
    exp3 = dec0 + 3 * poe.MS_PER_DAY

    b1_open = b0_open + poe.MS_PER_DAY
    b1_close = b1_open + poe.MS_PER_DAY
    dec1 = b1_close + 1_000

    # Quote 1: 50,401s stale (14h 00m 01s old) -> MUST fail closed on entry!
    q_stale_entry = poe.OutcomeQuoteBar(
        ts_ms=dec0 - 50_401_000,
        outcome_id="STALE_50401S_ENTRY",
        name="template:binaryPrice",
        venue=poe.VENUE_HL_OUTCOMES,
        bid=round(fair_p - 0.14, 4),
        ask=round(fair_p - 0.10, 4),
        bid_usd=5_000.0,
        ask_usd=5_000.0,
        perp="BTC",
        strike_k=97_500.0,
        expiry_ts_ms=exp3,
        px=100_000.0,
    )
    # Quote 2: Future arrival_ts_ms > decision_ts_ms -> MUST fail closed on entry!
    q_future_arrival = poe.replace(
        q_stale_entry,
        outcome_id="FUTURE_ARRIVAL_ENTRY",
        ts_ms=dec0 - 200,
        arrival_ts_ms=dec0 + 2_000,
    )
    # Quote 3: Valid fresh quote -> enters on day 0 with bid = fair_p - 0.14
    q_fresh_entry = poe.replace(
        q_stale_entry,
        outcome_id="VALID_OPEN_POS",
        ts_ms=dec0 - 500,
        arrival_ts_ms=dec0 - 100,
    )

    # On day 1, inject ONLY future + 50,401s stale MTM quotes with extreme 0.95 bid -> MUST NOT mark NAV!
    q_day1_future_mtm = poe.replace(
        q_fresh_entry,
        ts_ms=dec1 + 5_000,
        arrival_ts_ms=dec1 + 5_000,
        bid=0.95,
        ask=0.98,
    )
    q_day1_stale_mtm = poe.replace(
        q_fresh_entry,
        ts_ms=dec1 - 50_401_000,
        arrival_ts_ms=dec1 - 50_401_000,
        bid=0.94,
        ask=0.97,
    )

    days = (
        poe.PredictionDayBar(
            date_str=poe._date_str_from_ms(b0_open),
            bar_open_ts_ms=b0_open,
            bar_close_ts_ms=b0_close,
            arrival_ts_ms=b0_close + 200,
            decision_ts_ms=dec0,
            spot_prices={"BTC": 100_000.0},
            bvol_iv={"BTC": 0.60},
            digital_quotes=(q_stale_entry, q_future_arrival, q_fresh_entry),
        ),
        poe.PredictionDayBar(
            date_str=poe._date_str_from_ms(b1_open),
            bar_open_ts_ms=b1_open,
            bar_close_ts_ms=b1_close,
            arrival_ts_ms=b1_close + 200,
            decision_ts_ms=dec1,
            spot_prices={"BTC": 100_000.0},
            bvol_iv={"BTC": 0.60},
            digital_quotes=(q_day1_future_mtm, q_day1_stale_mtm),
        ),
    )

    sim = poe.simulate_prediction_outcome_engine(
        poe.PredictionOutcomePanel(days=days),
        poe.PredictionOutcomeConfig(digital_bvol_blend=1.0),
    )
    entered_ids = {r["contract_key"] for r in sim["open_contracts"] + sim["settled_contracts"]}
    assert entered_ids == {"VALID_OPEN_POS"}
    assert sim["rejections"]["stale_quote"] >= 1
    assert sim["rejections"]["unknown_timestamp"] >= 1
    # Day 1 NAV MUST stay identical to Day 0 NAV (neither future nor 50,401s stale quote marked NAV!)
    assert sim["daily_nav_curve"][1] == sim["daily_nav_curve"][0]
    assert sim["daily_net_returns"][1] == 0.0
    assert sim["nav_conservation_residual_usd"] == 0.0


def test_w17a_dutch_book_bid_only_independent_validation_and_disk_fail_closed(tmp_path: Path) -> None:
    cfg = poe.PredictionOutcomeConfig(venue_mode=poe.VENUE_MODE_HL_ONLY)
    now_ms = 1_770_000_000_000
    exp_7d = now_ms + 7 * poe.MS_PER_DAY

    # 1. Pure unit test: bid-only multi-leg book (ask=None, ask_usd=None) validly trades MINT_SELL_ALL!
    q_bid_only = poe.DutchBookQuestionSnapshot(
        question_id="Q_BID_ONLY_MINT",
        venue=poe.VENUE_HL_OUTCOMES,
        ts_ms=now_ms - 200,
        expiry_ts_ms=exp_7d,
        outcomes=(
            poe.OutcomeLegQuote("L1", 0.40, None, 3_000.0, None, now_ms - 200),
            poe.OutcomeLegQuote("L2", 0.36, None, 3_000.0, None, now_ms - 150),
            poe.OutcomeLegQuote("L3", 0.30, None, 3_000.0, None, now_ms - 100),
        ),
    )
    ev = poe.evaluate_dutch_book_question(q_bid_only, now_ms, cfg)
    assert ev["executable"] is True
    assert ev["direction"] == "MINT_SELL_ALL"
    assert ev["sum_price"] == pytest.approx(1.06)

    # 2. Missing expiry fails closed cleanly (never fabricates 7-day expiry!)
    q_no_exp = poe.replace(q_bid_only, question_id="Q_NO_EXP", expiry_ts_ms=None)
    ev_no_exp = poe.evaluate_dutch_book_question(q_no_exp, now_ms, cfg)
    assert ev_no_exp["executable"] is False
    assert ev_no_exp["reject_reason"] == "missing_expiry"

    # 3. Disk loader: summary-only row (no per-leg quotes, no expiry) MUST fail closed;
    #    complete recorded multi-leg bid-only row MUST load with ask=None and execute MINT_SELL_ALL!
    outcomes_dir = tmp_path / "data" / "hl" / "outcomes"
    questions_dir = outcomes_dir / "questions"
    questions_dir.mkdir(parents=True)
    pd.DataFrame(
        [
            {
                "ts": pd.Timestamp("2026-11-11 23:59:50"),
                "arrival_ts": pd.Timestamp("2026-11-11 23:59:52"),
                "outcome": 8001,
                "name": "template:binaryPrice",
                "bid": 0.48,
                "ask": 0.52,
                "bid_usd": 4_000.0,
                "ask_usd": 4_000.0,
                "perp": "BTC",
                "K": 95_000.0,
                "expiry": pd.Timestamp("2026-11-18 20:00:00"),
                "px": 95_000.0,
            }
        ]
    ).to_parquet(outcomes_dir / "2026-11-11.parquet")

    # Summary-only legacy file without per-leg quotes or expiry -> must be rejected!
    pd.DataFrame(
        [
            {
                "ts": pd.Timestamp("2026-11-11 23:59:50"),
                "arrival_ts": pd.Timestamp("2026-11-11 23:59:52"),
                "question": "Legacy summary-only question",
                "n": 3,
                "sum_bids": 1.08,
                "edge": 0.08,
                "size_usd": 2_000.0,
            }
        ]
    ).to_parquet(questions_dir / "2026-11-11_legacy.parquet")

    loaded_legacy = poe.load_outcomes_panel_from_disk(tmp_path)
    assert loaded_legacy.days[0].dutch_book_questions == ()
    assert loaded_legacy.metadata["skipped_incomplete_dutch_questions"] == 1

    # Complete recorded bid-only multi-leg book with explicit expiry & receipt -> loads & trades MINT_SELL_ALL!
    pd.DataFrame(
        [
            {
                "ts": pd.Timestamp("2026-11-11 23:59:50"),
                "arrival_ts": pd.Timestamp("2026-11-11 23:59:52"),
                "question": "Complete 3-leg bid-only question",
                "n": 3,
                "expiry": pd.Timestamp("2026-11-18 20:00:00"),
                "leg_outcome_ids": ["9001", "9002", "9003"],
                "leg_bids": [0.41, 0.36, 0.29],
                "leg_bid_usds": [2_500.0, 2_500.0, 2_500.0],
            }
        ]
    ).to_parquet(questions_dir / "2026-11-11_complete.parquet")

    loaded_both = poe.load_outcomes_panel_from_disk(tmp_path)
    qs = loaded_both.days[0].dutch_book_questions
    assert len(qs) == 1
    assert all(leg.ask is None and leg.ask_usd is None for leg in qs[0].outcomes)
    sim_db = poe.simulate_prediction_outcome_engine(loaded_both, cfg)
    assert sim_db["sleeve_attribution"][poe.SLEEVE_DUTCH_BOOK]["trade_count"] == 1
    assert sim_db["open_contracts"][0]["side"] == "MINT_SELL_ALL"
    assert sim_db["nav_conservation_residual_usd"] == 0.0


def test_w17a_null_control_fails_insufficient_evidence_on_empty_days_and_synthetic_stress_label() -> None:
    # 12 empty days with zero quotes/trades/settlements MUST fail closed with INSUFFICIENT_EVIDENCE!
    start_ms = 1_770_000_000_000
    empty_days = tuple(
        poe.PredictionDayBar(
            date_str=poe._date_str_from_ms(start_ms + t * poe.MS_PER_DAY),
            bar_open_ts_ms=start_ms + t * poe.MS_PER_DAY,
            bar_close_ts_ms=start_ms + (t + 1) * poe.MS_PER_DAY,
            arrival_ts_ms=start_ms + (t + 1) * poe.MS_PER_DAY + 200,
            decision_ts_ms=start_ms + (t + 1) * poe.MS_PER_DAY + 1_000,
            spot_prices={"BTC": 95_000.0},
            bvol_iv={"BTC": 0.60},
        )
        for t in range(12)
    )
    audit = poe.verify_prediction_lookahead_invariance(
        poe.PredictionOutcomePanel(days=empty_days),
        poe.PredictionOutcomeConfig(),
        cutoff_idx=6,
    )
    assert audit["passed"] is False
    assert audit["null_control_passed"] is False
    assert audit["status"] == "INSUFFICIENT_EVIDENCE"

    # 7-crisis stress MUST be explicitly tagged synthetic
    crises = poe.run_prediction_seven_crisis_stress(poe.PredictionOutcomeConfig())
    assert crises["is_synthetic_stress"] is True
    assert crises["historical_replay_verified"] is False
    assert crises["stress_methodology"] == "SYNTHETIC_PRESCRIBED_EXPOSURE_STRESS"
    for sc in crises["scenarios"]:
        assert sc["is_synthetic_stress"] is True
        assert sc["historical_replay_verified"] is False


# ---------------------------------------------------------------------------
# 10. Codex Re-Audit R2 Regression Tests (P1, P2, P3)
# ---------------------------------------------------------------------------
def test_r2_p1_causal_settlement_receipt_and_quoteless_resolution_day(tmp_path: Path) -> None:
    """P1: Never substitute event time (`resolution_ts`) for receipt; settle on quote-less resolution dates."""
    outcomes_dir = tmp_path / "data" / "hl" / "outcomes"
    bvol_dir = tmp_path / "data" / "binance_bvol"
    outcomes_dir.mkdir(parents=True)
    bvol_dir.mkdir(parents=True)

    # Provide causal BVOL so digital entry fires cleanly on 2026-11-10
    bvol_dates = pd.date_range("2026-11-08", periods=4, freq="D")
    pd.DataFrame({"iv": [60.0, 60.0, 60.0, 60.0]}, index=bvol_dates).to_parquet(bvol_dir / "BTC.parquet")

    # Quote ONLY on 2026-11-10 (contract expires 2026-11-12 20:00:00 UTC)
    # No quote rows exist on 2026-11-13 or 2026-11-14!
    pd.DataFrame(
        [
            {
                "ts": pd.Timestamp("2026-11-10 23:59:50"),
                "arrival_ts": pd.Timestamp("2026-11-10 23:59:52"),
                "outcome": 9101,
                "name": "template:binaryPrice",
                "bid": 0.30,
                "ask": 0.34,
                "bid_usd": 5_000.0,
                "ask_usd": 5_000.0,
                "perp": "BTC",
                "K": 94_000.0,
                "expiry": pd.Timestamp("2026-11-12 20:00:00"),
                "px": 95_000.0,
            }
        ]
    ).to_parquet(outcomes_dir / "2026-11-10.parquet")

    # Case 1: Dedicated resolutions.parquet with ONLY `resolution_ts` (NO explicit receipt column)
    # MUST fail closed (never substitute `resolution_ts` for actual receipt!).
    res_path = outcomes_dir / "resolutions.parquet"
    pd.DataFrame(
        [
            {
                "outcome": 9101,
                "settlement": 1.0,
                "resolution_ts": pd.Timestamp("2026-11-12 20:05:00"),
                "expiry": pd.Timestamp("2026-11-12 20:00:00"),
            }
        ]
    ).to_parquet(res_path)

    panel_no_receipt = poe.load_outcomes_panel_from_disk(tmp_path)
    assert all(d.settlements == {} for d in panel_no_receipt.days)
    sim_no_receipt = poe.simulate_prediction_outcome_engine(
        panel_no_receipt, poe.PredictionOutcomeConfig(venue_mode=poe.VENUE_MODE_HL_ONLY, digital_bvol_blend=1.0)
    )
    assert sim_no_receipt["contract_audit"]["total_entered"] == 1
    assert sim_no_receipt["contract_audit"]["settled"] == 0
    assert sim_no_receipt["contract_audit"]["open"] == 1

    # Case 2: Embedded resolution columns in outcomes/*.parquet with ONLY `resolution_ts` -> MUST also fail closed!
    pd.DataFrame(
        [
            {
                "ts": pd.Timestamp("2026-11-12 23:59:50"),
                "outcome": 9101,
                "name": "template:binaryPrice",
                "bid": 0.90,
                "ask": 0.94,
                "bid_usd": 5_000.0,
                "ask_usd": 5_000.0,
                "perp": "BTC",
                "K": 94_000.0,
                "expiry": pd.Timestamp("2026-11-12 20:00:00"),
                "px": 98_000.0,
                "settlement": 1.0,
                "resolution_ts": pd.Timestamp("2026-11-12 20:05:00"),
            }
        ]
    ).to_parquet(outcomes_dir / "2026-11-12.parquet")
    res_path.unlink()
    panel_emb_no_rcpt = poe.load_outcomes_panel_from_disk(tmp_path)
    assert all(d.settlements == {} for d in panel_emb_no_rcpt.days)
    (outcomes_dir / "2026-11-12.parquet").unlink()

    # Case 3: Receipt BEFORE event (`resolution_arrival_ts < resolution_ts`) -> MUST fail closed!
    pd.DataFrame(
        [
            {
                "outcome": 9101,
                "settlement": 1.0,
                "resolution_ts": pd.Timestamp("2026-11-13 12:00:00"),
                "resolution_arrival_ts": pd.Timestamp("2026-11-13 10:00:00"),
                "expiry": pd.Timestamp("2026-11-12 20:00:00"),
            }
        ]
    ).to_parquet(res_path)
    panel_early_rcpt = poe.load_outcomes_panel_from_disk(tmp_path)
    assert all(d.settlements == {} for d in panel_early_rcpt.days)

    # Case 4: Valid explicit receipt arriving on quote-less date 2026-11-14 (event on 2026-11-12, receipt on 2026-11-14)
    # MUST generate a PredictionDayBar for 2026-11-14, NOT settle early, and settle cleanly on 2026-11-14!
    pd.DataFrame(
        [
            {
                "outcome": 9101,
                "settlement": 1.0,
                "resolution_ts": pd.Timestamp("2026-11-12 20:05:00"),
                "resolution_arrival_ts": pd.Timestamp("2026-11-14 08:00:00"),
                "expiry": pd.Timestamp("2026-11-12 20:00:00"),
            }
        ]
    ).to_parquet(res_path)

    panel_quoteless = poe.load_outcomes_panel_from_disk(tmp_path)
    loaded_dates = [d.date_str for d in panel_quoteless.days]
    assert loaded_dates == ["2026-11-10", "2026-11-14"]
    assert panel_quoteless.days[0].settlements == {}
    assert panel_quoteless.days[1].digital_quotes == ()
    assert panel_quoteless.days[1].settlements == {"9101": 1.0}

    sim_ql = poe.simulate_prediction_outcome_engine(
        panel_quoteless, poe.PredictionOutcomeConfig(venue_mode=poe.VENUE_MODE_HL_ONLY, digital_bvol_blend=1.0)
    )
    assert sim_ql["contract_audit"]["total_entered"] == 1
    assert sim_ql["contract_audit"]["settled"] == 1
    assert sim_ql["contract_audit"]["open"] == 0
    assert sim_ql["settled_contracts"][0]["settle_date"] == "2026-11-14"
    assert sim_ql["nav_conservation_residual_usd"] == 0.0


def test_r2_p2_named_leg_join_receipt_time_and_no_late_spot_in_vol_history(tmp_path: Path) -> None:
    """P2: Named-leg join preserves leg receipt timestamps; late quotes never leak into spot_prices / vol history."""
    outcomes_dir = tmp_path / "data" / "hl" / "outcomes"
    questions_dir = outcomes_dir / "questions"
    questions_dir.mkdir(parents=True)

    # Day 2026-11-11 has decision_ms = 2026-11-12 00:00:01 UTC.
    # Both legs have event ts = 23:59:50, but ACTUAL receipt arrival_ts = 2026-11-12 00:05:00 (AFTER decision!).
    # Also attach extreme late px = 500_000.0 which MUST NOT enter day.spot_prices!
    pd.DataFrame(
        [
            {
                "ts": pd.Timestamp("2026-11-11 23:59:50"),
                "arrival_ts": pd.Timestamp("2026-11-12 00:05:00"),
                "outcome": 9201,
                "name": "template:multi",
                "bid": 0.56,
                "ask": 0.59,
                "bid_usd": 3_000.0,
                "ask_usd": 3_000.0,
                "perp": "BTC",
                "K": 95_000.0,
                "expiry": pd.Timestamp("2026-11-18 20:00:00"),
                "px": 500_000.0,
            },
            {
                "ts": pd.Timestamp("2026-11-11 23:59:50"),
                "arrival_ts": pd.Timestamp("2026-11-12 00:05:00"),
                "outcome": 9202,
                "name": "template:multi",
                "bid": 0.52,
                "ask": 0.55,
                "bid_usd": 3_000.0,
                "ask_usd": 3_000.0,
                "perp": "BTC",
                "K": 95_000.0,
                "expiry": pd.Timestamp("2026-11-18 20:00:00"),
                "px": 500_000.0,
            },
        ]
    ).to_parquet(outcomes_dir / "2026-11-11.parquet")

    # Named-leg question referencing 9201 & 9202 (sum_bids = 1.08 -> would be MINT_SELL_ALL if receipt ignored!)
    # Even if question also has arrival_ts = 2026-11-12 00:05:00, legs MUST preserve their late arrival_ts_ms!
    pd.DataFrame(
        [
            {
                "ts": pd.Timestamp("2026-11-11 23:59:50"),
                "arrival_ts": pd.Timestamp("2026-11-12 00:05:00"),
                "question": "Late receipt 2-leg MINT_SELL_ALL probe",
                "n": 2,
                "named_outcomes": ["9201", "9202"],
            }
        ]
    ).to_parquet(questions_dir / "2026-11-11.parquet")

    panel = poe.load_outcomes_panel_from_disk(tmp_path)
    assert len(panel.days) == 1
    day0 = panel.days[0]

    # 1. Late quote-derived spot MUST NOT enter day.spot_prices (and thus never enters spot_history!)
    assert day0.spot_prices == {}, f"Late quote spot leaked into day.spot_prices: {day0.spot_prices}"

    # 2. If question was loaded, every leg MUST preserve actual receipt > decision_ts_ms (never event ts!)
    for q in day0.dutch_book_questions:
        for leg in q.outcomes:
            assert leg.arrival_ts_ms is not None and leg.arrival_ts_ms > day0.decision_ts_ms

    # 3. Simulator MUST reject MINT_SELL_ALL with zero trades!
    sim = poe.simulate_prediction_outcome_engine(
        panel, poe.PredictionOutcomeConfig(venue_mode=poe.VENUE_MODE_HL_ONLY)
    )
    assert sim["sleeve_attribution"][poe.SLEEVE_DUTCH_BOOK]["trade_count"] == 0
    assert sim["contract_audit"]["total_entered"] == 0

    # 4. Also verify question with ON-TIME receipt cannot join legs that arrived AFTER question receipt!
    pd.DataFrame(
        [
            {
                "ts": pd.Timestamp("2026-11-11 23:59:50"),
                "arrival_ts": pd.Timestamp("2026-11-11 23:59:52"),
                "question": "On-time question with late legs",
                "n": 2,
                "named_outcomes": ["9201", "9202"],
            }
        ]
    ).to_parquet(questions_dir / "2026-11-11.parquet")
    panel_ontime_q = poe.load_outcomes_panel_from_disk(tmp_path)
    assert panel_ontime_q.days[0].dutch_book_questions == ()


def test_r2_p3_named_leg_join_uses_min_expiry_and_rejects_any_expired_leg(tmp_path: Path) -> None:
    """P3: Named-leg join uses min(leg_expiries) and evaluate_dutch_book_question rejects ANY expired leg."""
    cfg = poe.PredictionOutcomeConfig(venue_mode=poe.VENUE_MODE_HL_ONLY)
    now_ms = 1_770_000_000_000

    # 1. Direct unit test: question.expiry_ts_ms is in the future, but one leg is ALREADY expired -> REJECT!
    q_mixed_exp = poe.DutchBookQuestionSnapshot(
        question_id="Q_ONE_EXPIRED_LEG",
        venue=poe.VENUE_HL_OUTCOMES,
        ts_ms=now_ms - 100,
        expiry_ts_ms=now_ms + 7 * poe.MS_PER_DAY,
        outcomes=(
            poe.OutcomeLegQuote("L_EXPIRED", 0.56, 0.59, 3_000.0, 3_000.0, now_ms - 100, now_ms - 50, expiry_ts_ms=now_ms - 1_000),
            poe.OutcomeLegQuote("L_LIVE", 0.52, 0.55, 3_000.0, 3_000.0, now_ms - 100, now_ms - 50, expiry_ts_ms=now_ms + 7 * poe.MS_PER_DAY),
        ),
    )
    ev = poe.evaluate_dutch_book_question(q_mixed_exp, now_ms, cfg)
    assert ev["executable"] is False
    assert ev["reject_reason"] == "expired_contract"

    # 2. Disk loader Path 3 named-leg join: Leg 1 already expired (2026-11-11 20:00), Leg 2 live (2026-11-18 20:00).
    outcomes_dir = tmp_path / "data" / "hl" / "outcomes"
    questions_dir = outcomes_dir / "questions"
    questions_dir.mkdir(parents=True)

    pd.DataFrame(
        [
            {
                "ts": pd.Timestamp("2026-11-11 23:59:50"),
                "arrival_ts": pd.Timestamp("2026-11-11 23:59:52"),
                "outcome": 9301,
                "name": "template:multi",
                "bid": 0.56,
                "ask": 0.59,
                "bid_usd": 3_000.0,
                "ask_usd": 3_000.0,
                "perp": "BTC",
                "K": 95_000.0,
                "expiry": pd.Timestamp("2026-11-11 20:00:00"),  # Already expired before decision_ms!
                "px": 95_000.0,
            },
            {
                "ts": pd.Timestamp("2026-11-11 23:59:50"),
                "arrival_ts": pd.Timestamp("2026-11-11 23:59:52"),
                "outcome": 9302,
                "name": "template:multi",
                "bid": 0.52,
                "ask": 0.55,
                "bid_usd": 3_000.0,
                "ask_usd": 3_000.0,
                "perp": "BTC",
                "K": 95_000.0,
                "expiry": pd.Timestamp("2026-11-18 20:00:00"),
                "px": 95_000.0,
            },
        ]
    ).to_parquet(outcomes_dir / "2026-11-11.parquet")

    pd.DataFrame(
        [
            {
                "ts": pd.Timestamp("2026-11-11 23:59:50"),
                "arrival_ts": pd.Timestamp("2026-11-11 23:59:53"),
                "question": "Mixed expiry 2-leg MINT_SELL_ALL probe",
                "n": 2,
                "named_outcomes": ["9301", "9302"],
            }
        ]
    ).to_parquet(questions_dir / "2026-11-11.parquet")

    panel = poe.load_outcomes_panel_from_disk(tmp_path)
    assert len(panel.days) == 1
    assert len(panel.days[0].dutch_book_questions) == 1
    q_loaded = panel.days[0].dutch_book_questions[0]
    exp_min_expected = int(pd.Timestamp("2026-11-11 20:00:00", tz="UTC").timestamp() * 1000)
    assert q_loaded.expiry_ts_ms == exp_min_expected
    assert q_loaded.outcomes[0].expiry_ts_ms == exp_min_expected

    sim = poe.simulate_prediction_outcome_engine(panel, cfg)
    assert sim["sleeve_attribution"][poe.SLEEVE_DUTCH_BOOK]["trade_count"] == 0
    assert sim["rejections"]["expired_contract"] >= 1
    assert sim["nav_conservation_residual_usd"] == 0.0


def test_final_audit_p1_p2_empty_receipt_map_quoteless_standalone_and_missing_quote_receipts(tmp_path: Path) -> None:
    """P1 & P2 Final-Audit Regressions:
    - P1a: Simulator MUST NOT settle an open binary position when `settlement_arrival_ts_ms` is empty.
    - P1b: Standalone `resolutions.parquet` with ZERO quote files MUST still emit resolution days (never DISK_EMPTY).
    - P2: Quote/question parquets lacking explicit receipt columns (`arrival_ts_ms`/`arrival_ts`) MUST fail closed
      (0 trades, and zero spot price leakage into `spot_prices`/vol history).
    """
    # P1a: Open position with settlements populated but settlement_arrival_ts_ms EMPTY -> MUST NOT settle!
    start_ms = 1_770_000_000_000
    days = []
    for t in range(15):
        b_open = start_ms + t * poe.MS_PER_DAY
        b_close = b_open + poe.MS_PER_DAY
        dec_ms = b_close + 1000
        quotes = ()
        if t == 10:
            fair_p = poe.price_european_digital_bs(100_000.0, 97_500.0, 3.0 / 365.0, 0.60)["fair_prob"]
            quotes = (
                poe.OutcomeQuoteBar(
                    ts_ms=dec_ms - 100,
                    outcome_id="NO_RCPT_SETTLE",
                    name="template:binaryPrice",
                    venue=poe.VENUE_HL_OUTCOMES,
                    bid=round(fair_p - 0.14, 4),
                    ask=round(fair_p - 0.10, 4),
                    bid_usd=1_000.0,
                    ask_usd=1_000.0,
                    perp="BTC",
                    strike_k=97_500.0,
                    expiry_ts_ms=dec_ms + 3 * poe.MS_PER_DAY,
                    px=100_000.0,
                ),
            )
        days.append(
            poe.PredictionDayBar(
                date_str=poe._date_str_from_ms(b_open),
                bar_open_ts_ms=b_open,
                bar_close_ts_ms=b_close,
                arrival_ts_ms=b_close + 200,
                decision_ts_ms=dec_ms,
                spot_prices={"BTC": 100_000.0},
                bvol_iv={"BTC": 0.60},
                digital_quotes=quotes,
                settlements={"NO_RCPT_SETTLE": 1.0} if t == 13 else {},
                settlement_arrival_ts_ms={},  # Empty receipt map!
            )
        )
    sim_empty_rcpt = poe.simulate_prediction_outcome_engine(
        poe.PredictionOutcomePanel(days=tuple(days)),
        poe.PredictionOutcomeConfig(initial_capital_usd=200_000.0, digital_bvol_blend=1.0),
    )
    assert sim_empty_rcpt["contract_audit"]["total_entered"] == 1
    assert sim_empty_rcpt["contract_audit"]["settled"] == 0, "Position MUST NOT settle with empty receipt map"
    assert sim_empty_rcpt["contract_audit"]["open"] == 1

    # P1b: Standalone resolutions.parquet with ZERO quote parquet files -> MUST load resolution day!
    res_only_root = tmp_path / "p1b_res_only"
    res_dir = res_only_root / "data" / "hl" / "outcomes"
    res_dir.mkdir(parents=True)
    pd.DataFrame(
        [
            {
                "outcome": 9901,
                "settlement": 1.0,
                "resolution_ts": pd.Timestamp("2026-11-12 20:05:00"),
                "resolution_arrival_ts": pd.Timestamp("2026-11-14 08:00:00"),
                "expiry": pd.Timestamp("2026-11-12 20:00:00"),
            }
        ]
    ).to_parquet(res_dir / "resolutions.parquet")
    panel_res_only = poe.load_outcomes_panel_from_disk(res_only_root)
    assert panel_res_only.provenance == "DISK_PARQUET_REAL"
    assert len(panel_res_only.days) == 1
    assert panel_res_only.days[0].date_str == "2026-11-14"
    assert panel_res_only.days[0].settlements == {"9901": 1.0}

    # P2: Quote & question parquets WITHOUT explicit receipt columns (`arrival_ts_ms`/`arrival_ts`) MUST fail closed!
    no_rcpt_root = tmp_path / "p2_no_quote_rcpt"
    out_dir = no_rcpt_root / "data" / "hl" / "outcomes"
    q_dir = out_dir / "questions"
    bvol_dir = no_rcpt_root / "data" / "binance_bvol"
    q_dir.mkdir(parents=True)
    bvol_dir.mkdir(parents=True)
    pd.DataFrame({"iv": [60.0, 60.0, 60.0]}, index=pd.date_range("2026-11-09", periods=3, freq="D")).to_parquet(
        bvol_dir / "BTC.parquet"
    )
    pd.DataFrame(
        [
            {
                "ts": pd.Timestamp("2026-11-11 23:59:50"),
                "outcome": 9951,
                "name": "template:binaryPrice",
                "bid": 0.30,
                "ask": 0.34,
                "bid_usd": 5_000.0,
                "ask_usd": 5_000.0,
                "perp": "BTC",
                "K": 94_000.0,
                "expiry": pd.Timestamp("2026-11-15 20:00:00"),
                "px": 95_000.0,
            }
        ]
    ).to_parquet(out_dir / "2026-11-11.parquet")
    pd.DataFrame(
        [
            {
                "ts": pd.Timestamp("2026-11-11 23:59:50"),
                "question": "No receipt multi-leg question",
                "n": 2,
                "expiry": pd.Timestamp("2026-11-18 20:00:00"),
                "leg_outcome_ids": ["9961", "9962"],
                "leg_bids": [0.56, 0.52],
                "leg_bid_usds": [3_000.0, 3_000.0],
            }
        ]
    ).to_parquet(q_dir / "2026-11-11.parquet")

    panel_no_q_rcpt = poe.load_outcomes_panel_from_disk(no_rcpt_root)
    assert len(panel_no_q_rcpt.days) == 1
    assert panel_no_q_rcpt.days[0].spot_prices == {}, "Receipt-less quotes MUST NOT leak spot prices into vol history"
    assert panel_no_q_rcpt.days[0].dutch_book_questions == ()
    sim_no_q_rcpt = poe.simulate_prediction_outcome_engine(
        panel_no_q_rcpt, poe.PredictionOutcomeConfig(venue_mode=poe.VENUE_MODE_HL_ONLY, digital_bvol_blend=1.0)
    )
    assert sim_no_q_rcpt["contract_audit"]["total_entered"] == 0
    assert sim_no_q_rcpt["sleeve_attribution"][poe.SLEEVE_DUTCH_BOOK]["trade_count"] == 0
