"""Comprehensive pytest suite for Wave 31-C:
Information-Driven Microstructure Clock, Multi-Horizon Fill Markout & Toxicity
Engine, and Hyperliquid Cancel-Priority + Growth-Mode Advantage Pricer.
"""
from __future__ import annotations

import ast
from decimal import Decimal
import json
from pathlib import Path

import pytest

from apex import microstructure_clock_markout_engine as mce
from apex.microstructure_clock_markout_engine import (
    BAR_TYPE_DOLLAR,
    BAR_TYPE_TICK_IMBALANCE,
    BAR_TYPE_VOLUME,
    CALIBRATED_STRATEGY_PROFILES,
    CONTROL_CENTER_TARGET,
    EXECUTION_MODE,
    HL_CORE_MAKER_MAX_PCT,
    HL_CORE_MAKER_MIN_PCT,
    LIVE_ORDER_CAPABLE,
    MARKET_CLASS_CORE_PERP,
    MARKET_CLASS_HIP3_GROWTH,
    MARKET_CLASS_HIP3_STANDARD,
    MARKET_CLASS_SPOT,
    MARKET_CLASS_SPOT_STABLE,
    MARKOUT_HORIZON_LABELS,
    MARKOUT_HORIZONS_MS,
    PAPER_SHADOW_ONLY,
    REGIME_BALANCED_TWO_SIDED,
    REGIME_BENIGN_RETAIL,
    REGIME_CASCADE_ONE_WAY,
    REGIME_TOXIC_LATENCY_ARB,
    SCHEMA,
    THREE_PLANE_ISOLATED,
    CancelPriorityInputs,
    FillRecord,
    HyperliquidFeeProfile,
    HyperliquidMicrostructurePricer,
    InformationBarAggregator,
    InformationBarConfig,
    MarketTick,
    MarkoutCurveAnalyzer,
    MicrostructureClockError,
    StrategyCostProfile,
    assert_viewer_safe_snapshot,
    build_microstructure_clock_snapshot,
    build_offline_sample_fills,
    build_offline_sample_ticks,
    verify_information_clock_causality,
)

D = Decimal


# ---------------------------------------------------------------------------
# 1. Lane A Boundary & Static Safety Checks
# ---------------------------------------------------------------------------


def test_lane_a_flags_and_zero_live_imports() -> None:
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert THREE_PLANE_ISOLATED is True
    assert CONTROL_CENTER_TARGET == "v21.12.0"
    assert SCHEMA == "apex.microstructure_clock_markout.w31c.v1"

    src_path = Path(mce.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
    forbidden_roots = {
        "ccxt",
        "hyperliquid",
        "web3",
        "eth_account",
        "requests",
        "urllib",
        "http",
        "socket",
        "subprocess",
        "time",
        "datetime",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live")
                assert alias.name.split(".")[0] not in forbidden_roots
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("apex.live")
            assert mod.split(".")[0] not in forbidden_roots


# ---------------------------------------------------------------------------
# 2. Information-Driven Clocks: Exact Conservation, Adaptive TIB & Causality
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bar_type,threshold", [
    (BAR_TYPE_VOLUME, D("3.75")),
    (BAR_TYPE_DOLLAR, D("225000")),
    (BAR_TYPE_TICK_IMBALANCE, D("6")),
])
def test_information_bars_exact_conservation_and_contiguity(bar_type: str, threshold: Decimal) -> None:
    base_ts = 1_795_900_000_000
    ticks: list[MarketTick] = []
    px = D("60123.4567")
    for i in range(65):
        side = "BUY" if (i % 5 not in (1, 3)) else "SELL"
        qty = D("0.3333333") + D("0.1111111") * Decimal(i % 7)
        px = px + (D("2.3456") if side == "BUY" else D("-1.7891"))
        ticks.append(
            MarketTick(
                ts_ms=base_ts + i * 100,
                recv_ts_ms=base_ts + i * 100 + 8,
                symbol="BTC",
                price=px,
                qty=qty,
                aggressor_side=side,
                trade_id=f"T{i}",
            )
        )

    cfg = InformationBarConfig(
        bar_type=bar_type,
        threshold=threshold,
        vpin_bucket_volume=D("2.5"),
        vpin_window_buckets=5,
        kyle_window_bars=10,
        kyle_min_bars=3,
    )
    agg = InformationBarAggregator(cfg)
    bars = agg.ingest_ticks(ticks)
    assert len(bars) >= 3

    report = agg.conservation_report()
    assert report["all_exact"] is True
    assert report["volume_conserved"] is True
    assert report["dollar_volume_conserved"] is True
    assert report["ticks_conserved"] is True
    assert report["buy_sell_split_conserved"] is True
    assert report["vpin_bucket_volume_conserved"] is True

    expected_vol = sum((t.qty for t in ticks), D("0"))
    expected_usd = sum((t.dollar_volume for t in ticks), D("0"))
    assert report["total_ingested_volume"] == expected_vol
    assert report["total_ingested_dollar_volume"] == expected_usd
    assert report["completed_volume"] + report["pending_volume"] == expected_vol
    assert report["completed_dollar_volume"] + report["pending_dollar_volume"] == expected_usd
    assert report["completed_ticks"] + report["pending_ticks"] == len(ticks)

    for idx, bar in enumerate(bars):
        assert bar.bar_index == idx
        assert bar.close_tick_index - bar.open_tick_index + 1 == bar.tick_count
        assert bar.buy_volume + bar.sell_volume == bar.volume
        assert bar.buy_dollar_volume + bar.sell_dollar_volume == bar.dollar_volume
        assert bar.low_px <= bar.vwap <= bar.high_px
        assert bar.available_ts_ms >= bar.close_ts_ms >= bar.open_ts_ms
        if idx > 0:
            assert bar.open_tick_index == bars[idx - 1].close_tick_index + 1
        if bar_type == BAR_TYPE_VOLUME:
            assert bar.volume >= bar.threshold_used
        elif bar_type == BAR_TYPE_DOLLAR:
            assert bar.dollar_volume >= bar.threshold_used
        else:
            assert Decimal(abs(bar.signed_tick_imbalance)) >= bar.threshold_used


def test_tick_imbalance_bar_causal_ewma_adaptation_and_tick_rule() -> None:
    """Verify TIB threshold adapts strictly post-bar and tick rule infers sides when None."""
    base_ts = 1_795_900_000_000
    # Feed prices with aggressor_side=None: upticks (+1), zero-ticks (preserve), downticks (-1)
    prices = [
        D("100"), D("101"), D("101"), D("102"), D("103"), D("104"),  # 6 buys
        D("103"), D("103"), D("102"), D("101"), D("100"), D("99"),   # 6 sells
        D("98"), D("97"), D("96"),                                    # 3 more sells -> crosses adapted threshold 4.48
        D("97"), D("98"), D("99"), D("100"), D("101"), D("102"),     # 6 buys
    ]
    ticks = [
        MarketTick(ts_ms=base_ts + i * 50, symbol="ETH", price=p, qty=D("1"), aggressor_side=None)
        for i, p in enumerate(prices)
    ]
    cfg = InformationBarConfig(
        bar_type=BAR_TYPE_TICK_IMBALANCE,
        threshold=D("8"),
        initial_expected_imbalance=D("0.5"),  # initial threshold = 8 * 0.5 = 4
        ewma_span_ticks=4,
        ewma_span_imbalance=4,
        vpin_bucket_volume=D("2"),
        vpin_window_buckets=3,
    )
    agg = InformationBarAggregator(cfg)
    bars = agg.ingest_ticks(ticks)
    assert len(bars) >= 2
    # Bar 0 MUST use initial pre-bar threshold = 4 (never updated retroactively)
    assert bars[0].threshold_used == D("4.00000000")
    assert bars[0].signed_tick_imbalance == 4
    assert bars[0].tick_count == 4
    # Bar 1 threshold adapts causally from bar 0's realized tick_count (4) and mean sign (+1)
    assert bars[1].threshold_used != bars[0].threshold_used
    assert bars[1].ewma_expected_ticks_pre is not None
    assert bars[1].ewma_expected_ticks_pre < D("8")
    assert bars[1].ewma_expected_imbalance_pre is not None
    assert bars[1].ewma_expected_imbalance_pre > D("0.5")


def test_prefix_sha256_causality_under_future_shuffling() -> None:
    """Bit-for-bit prefix_sha256 invariance across Volume, Dollar, and Tick-Imbalance bars."""
    ticks = build_offline_sample_ticks(count=96)
    proof_mid = verify_information_clock_causality(ticks, cut_index=48, seed=11)
    assert proof_mid["passed"] is True
    assert proof_mid["offending_clock"] is None
    assert set(proof_mid["clocks"].keys()) == {BAR_TYPE_VOLUME, BAR_TYPE_DOLLAR, BAR_TYPE_TICK_IMBALANCE}

    for cname, cdata in proof_mid["clocks"].items():
        assert cdata["passed"] is True, f"Clock {cname} failed causality"
        assert cdata["prefix_equal"] is True
        assert cdata["future_changed_something"] is True
        assert cdata["prefix_bar_count"] >= 2
        base_hash = cdata["prefix_sha256"]
        for vname in ("truncate", "shuffle", "reverse", "shock"):
            assert cdata["variant_prefix_sha256"][vname] == base_hash

    # Verify across another cut and seed
    proof_early = verify_information_clock_causality(ticks, cut_index=32, seed=99)
    assert proof_early["passed"] is True
    assert proof_early["prefix_sha256"] != proof_mid["prefix_sha256"]


# ---------------------------------------------------------------------------
# 3. VPIN Spike Detection & Kyle's Lambda Monotonicity
# ---------------------------------------------------------------------------


def test_vpin_spikes_ahead_of_toxic_directional_sweep() -> None:
    base_ts = 1_795_900_000_000
    cfg = InformationBarConfig(
        bar_type=BAR_TYPE_DOLLAR,
        threshold=D("500000"),
        vpin_bucket_volume=D("10"),
        vpin_window_buckets=5,
        kyle_window_bars=10,
        kyle_min_bars=3,
    )
    agg = InformationBarAggregator(cfg)

    # Phase 1: Perfectly balanced 50/50 alternating retail flow (100 base vol = 10 buckets)
    px = D("1000")
    for i in range(40):
        side = "BUY" if i % 2 == 0 else "SELL"
        px = D("1000.10") if side == "BUY" else D("1000.00")
        agg.ingest_tick(MarketTick(ts_ms=base_ts + i * 100, symbol="SOL", price=px, qty=D("2.5"), aggressor_side=side))

    vpin_calm = agg.current_vpin()
    assert vpin_calm is not None
    assert vpin_calm <= D("0.10")

    # Phase 2: Sudden toxic one-way directional buy sweep (60 base vol = 6 buckets)
    for j in range(24):
        px = px + D("0.50")
        agg.ingest_tick(
            MarketTick(ts_ms=base_ts + (40 + j) * 100, symbol="SOL", price=px, qty=D("2.5"), aggressor_side="BUY")
        )

    vpin_toxic = agg.current_vpin()
    assert vpin_toxic is not None
    assert vpin_toxic >= D("0.95")
    assert vpin_toxic > vpin_calm + D("0.85")
    assert agg.conservation_report()["vpin_bucket_volume_conserved"] is True


def test_vpin_dollar_buckets_conservation() -> None:
    cfg = InformationBarConfig(
        bar_type=BAR_TYPE_DOLLAR,
        threshold=D("50000"),
        vpin_bucket_volume=D("25000"),
        vpin_use_dollar_buckets=True,
        vpin_window_buckets=4,
    )
    agg = InformationBarAggregator(cfg)
    agg.ingest_ticks(build_offline_sample_ticks(count=40))
    assert agg.current_vpin() is not None
    assert D("0") <= agg.current_vpin() <= D("1")
    assert agg.conservation_report()["all_exact"] is True


def test_kyle_lambda_exact_recovery_and_strict_monotonicity() -> None:
    """Verify Kyle's lambda scales monotonically with price impact and inverse liquidity."""
    def _run_synthetic(impact_scale: Decimal, qty_scale: Decimal) -> Decimal:
        cfg = InformationBarConfig(
            bar_type=BAR_TYPE_VOLUME,
            threshold=D("10") * qty_scale,
            vpin_bucket_volume=D("5") * qty_scale,
            vpin_window_buckets=4,
            kyle_window_bars=12,
            kyle_min_bars=3,
        )
        agg = InformationBarAggregator(cfg)
        px = D("1000.00")
        ts = 1_795_900_000_000
        # 8 bars alternating directional net flow with exact proportional price impact
        bar_dirs = [1, 1, -1, 1, -1, -1, 1, 1]
        for b_idx, b_dir in enumerate(bar_dirs):
            # 10 ticks per bar, 8 in direction b_dir and 2 opposite -> net signed flow = 6 * qty_scale
            for k in range(10):
                is_aligned = k < 8
                side = ("BUY" if b_dir > 0 else "SELL") if is_aligned else ("SELL" if b_dir > 0 else "BUY")
                step = (D("0.20") * impact_scale * Decimal(b_dir)) if k == 9 else D("0")
                px = px + step
                agg.ingest_tick(
                    MarketTick(
                        ts_ms=ts,
                        symbol="ETH",
                        price=px,
                        qty=D("1") * qty_scale,
                        aggressor_side=side,
                    )
                )
                ts += 50
        lam = agg.current_kyle_lambda_bp_per_musd()
        assert lam is not None
        return lam

    lam_1x = _run_synthetic(impact_scale=D("1"), qty_scale=D("1"))
    lam_2x = _run_synthetic(impact_scale=D("2"), qty_scale=D("1"))
    lam_4x = _run_synthetic(impact_scale=D("4"), qty_scale=D("1"))
    assert lam_1x > D("0")
    assert lam_4x > lam_2x > lam_1x

    # Halving liquidity (qty_scale = 0.5 for same price impact) strictly raises Kyle's lambda
    lam_thin = _run_synthetic(impact_scale=D("1"), qty_scale=D("0.5"))
    assert lam_thin > lam_1x


def test_kyle_lambda_zero_net_flow_returns_none_safely() -> None:
    cfg = InformationBarConfig(
        bar_type=BAR_TYPE_VOLUME,
        threshold=D("2"),
        vpin_bucket_volume=D("2"),
        vpin_window_buckets=2,
        kyle_min_bars=2,
    )
    agg = InformationBarAggregator(cfg)
    ts = 1_795_900_000_000
    for i in range(6):
        # Every bar has 1 BUY + 1 SELL at identical price -> signed_dollar_flow == 0
        agg.ingest_tick(MarketTick(ts_ms=ts + i * 20, symbol="BTC", price=D("100"), qty=D("1"), aggressor_side="BUY"))
        agg.ingest_tick(MarketTick(ts_ms=ts + i * 20 + 10, symbol="BTC", price=D("100"), qty=D("1"), aggressor_side="SELL"))
    assert len(agg.completed_bars) == 6
    assert agg.current_kyle_lambda_bp_per_musd() is None


# ---------------------------------------------------------------------------
# 4. Multi-Horizon Markout Curve (7 Horizons) & Exact Decimal Identity
# ---------------------------------------------------------------------------


def test_markout_curve_exact_decimal_identity_all_7_horizons() -> None:
    """Exact Decimal identity gross_spread == realized_spread + adverse_selection across all 7 horizons."""
    t0 = 1_795_900_000_000
    fills = [
        FillRecord(
            fill_id="M_BUY_1",
            symbol="SOL",
            side="BUY",
            role="MAKER",
            qty=D("123.456"),
            exec_px=D("70.71"),
            arrival_mid_px=D("70.73"),
            fee_bp=D("-0.30"),  # MM3 continuous rebate
            exec_ts_ms=t0,
            markout_mids_ms={
                10: D("70.728"),
                100: D("70.722"),
                1_000: D("70.715"),
                10_000: D("70.705"),
                60_000: D("70.740"),
                300_000: D("70.810"),
                3_600_000: D("71.150"),
            },
        ),
        FillRecord(
            fill_id="M_SELL_2",
            symbol="SOL",
            side="SELL",
            role="MAKER",
            qty=D("89.123"),
            exec_px=D("70.76"),
            arrival_mid_px=D("70.73"),
            fee_bp=D("0.30"),  # HIP-3 growth maker fee
            exec_ts_ms=t0 + 2_000,
            markout_mids_ms={
                10: D("70.735"),
                100: D("70.742"),
                1_000: D("70.755"),
                10_000: D("70.770"),
                60_000: D("70.720"),
                300_000: D("70.690"),
                3_600_000: D("70.450"),
            },
        ),
        FillRecord(
            fill_id="T_BUY_3",
            symbol="SOL",
            side="BUY",
            role="TAKER",
            qty=D("45.678"),
            exec_px=D("70.77"),
            arrival_mid_px=D("70.73"),
            fee_bp=D("4.50"),
            exec_ts_ms=t0 + 4_000,
            markout_mids_ms={
                10: D("70.740"),
                100: D("70.760"),
                1_000: D("70.790"),
                10_000: D("70.820"),
                60_000: D("70.880"),
                300_000: D("70.950"),
                3_600_000: D("71.200"),
            },
        ),
    ]

    analyzer = MarkoutCurveAnalyzer()
    analyzer.add_fills(fills)

    # Check per-fill exactness across all 7 horizons
    for fill in fills:
        dec = analyzer.decompose_fill(fill)
        assert set(dec["horizons"].keys()) == set(MARKOUT_HORIZONS_MS)
        for h_ms in MARKOUT_HORIZONS_MS:
            hm = dec["horizons"][h_ms]
            assert hm.horizon_label == MARKOUT_HORIZON_LABELS[h_ms]
            assert hm.identity_exact is True
            assert hm.gross_spread_usd == hm.realized_spread_usd + hm.adverse_selection_usd
            assert hm.gross_spread_bp == hm.realized_spread_bp + hm.adverse_selection_bp
            assert hm.net_pnl_usd == hm.realized_spread_usd - hm.fee_usd
            assert hm.net_pnl_bp == hm.realized_spread_bp - hm.fee_bp

    # Negative maker rebate on M_BUY_1 must strictly increase net PnL above pre-fee realized spread
    m1_dec = analyzer.decompose_fill(fills[0])
    assert m1_dec["fee_usd"] < D("0")
    assert m1_dec["horizons"][1_000].net_pnl_usd > m1_dec["horizons"][1_000].realized_spread_usd

    # Check aggregate curve exactness across all 7 horizons (all fills + maker-only)
    for role_filter in (None, "MAKER", "TAKER"):
        curve = analyzer.build_markout_curve(role=role_filter)
        assert tuple(curve.keys()) == MARKOUT_HORIZONS_MS
        for h_ms, hm in curve.items():
            assert hm.identity_exact is True
            assert hm.gross_spread_usd == hm.realized_spread_usd + hm.adverse_selection_usd
            assert hm.gross_spread_bp == hm.realized_spread_bp + hm.adverse_selection_bp
            assert hm.net_pnl_usd == hm.realized_spread_usd - hm.fee_usd
            assert hm.net_pnl_bp == hm.realized_spread_bp - hm.fee_bp

    # Verify causal horizon gating with now_ms: only horizons with exec_ts_ms + h <= now_ms appear
    partial_curve = analyzer.build_markout_curve(now_ms=t0 + 5_500)
    assert set(partial_curve.keys()) == {10, 100, 1_000}
    assert partial_curve[1_000].fill_count == 3  # 0+1s, 2s+1s, 4s+1s all <= 5.5s
    assert 10_000 not in partial_curve


def test_flow_toxicity_classifier_all_four_regimes() -> None:
    t0 = 1_795_900_000_000

    # 1. BENIGN_RETAIL: maker captures 2 bp gross spread, tiny adverse selection (0.2 bp), low VPIN/OFI
    benign_fill = FillRecord(
        fill_id="BEN1",
        symbol="BTC",
        side="BUY",
        role="MAKER",
        qty=D("1"),
        exec_px=D("9998"),
        arrival_mid_px=D("10000"),
        fee_bp=D("-0.10"),
        exec_ts_ms=t0,
        markout_mids_ms={10: D("9999.9"), 100: D("9999.8"), 1_000: D("10000.2"), 60_000: D("10001")},
    )
    a_ben = MarkoutCurveAnalyzer()
    a_ben.add_fill(benign_fill)
    c_ben = a_ben.classify_flow_regime(vpin=D("0.18"), signed_ofi=D("0.12"), lead_lag_velocity_bp_s=D("2.0"))
    assert c_ben.regime == REGIME_BENIGN_RETAIL
    assert c_ben.quote_action == "TIGHTEN_ALO_HARVEST_REBATE"
    assert c_ben.alo_spread_multiplier < D("1")
    assert c_ben.pull_quotes is False
    assert c_ben.feed_o2_cascade_follow is False

    # 2. BALANCED_TWO_SIDED: moderate adverse selection (1.1 bp vs 2 bp gross), moderate VPIN (0.40)
    bal_fill = FillRecord(
        fill_id="BAL1",
        symbol="BTC",
        side="BUY",
        role="MAKER",
        qty=D("1"),
        exec_px=D("9998"),
        arrival_mid_px=D("10000"),
        fee_bp=D("0.30"),
        exec_ts_ms=t0,
        markout_mids_ms={10: D("9999.5"), 100: D("9999.0"), 1_000: D("9998.9"), 60_000: D("9999.2")},
    )
    a_bal = MarkoutCurveAnalyzer()
    a_bal.add_fill(bal_fill)
    c_bal = a_bal.classify_flow_regime(vpin=D("0.40"), signed_ofi=D("0.20"), lead_lag_velocity_bp_s=D("4.0"))
    assert c_bal.regime == REGIME_BALANCED_TWO_SIDED
    assert c_bal.quote_action == "STANDARD_TWO_SIDED_ALO"
    assert c_bal.alo_spread_multiplier == D("1")
    assert c_bal.pull_quotes is False
    assert c_bal.feed_o2_cascade_follow is False

    # 3. TOXIC_LATENCY_ARB: fast 100ms-1s adverse selection (4.5 bp) wipes out gross spread
    tox_fill = FillRecord(
        fill_id="TOX1",
        symbol="BTC",
        side="BUY",
        role="MAKER",
        qty=D("1"),
        exec_px=D("9998"),
        arrival_mid_px=D("10000"),
        fee_bp=D("0.30"),
        exec_ts_ms=t0,
        markout_mids_ms={10: D("9998.0"), 100: D("9996.0"), 1_000: D("9995.5"), 60_000: D("9996.0")},
    )
    a_tox = MarkoutCurveAnalyzer()
    a_tox.add_fill(tox_fill)
    c_tox = a_tox.classify_flow_regime(vpin=D("0.60"), signed_ofi=D("-0.35"), lead_lag_velocity_bp_s=D("20.0"))
    assert c_tox.regime == REGIME_TOXIC_LATENCY_ARB
    assert c_tox.quote_action == "WIDEN_SKEW_PULL_STALE"
    assert c_tox.alo_spread_multiplier > D("1")
    assert c_tox.pull_quotes is True
    assert c_tox.feed_o2_cascade_follow is False

    # 4. CASCADE_ONE_WAY: runaway adverse markout + high VPIN + one-way OFI -> step aside & feed O2
    cas_fill = FillRecord(
        fill_id="CAS1",
        symbol="BTC",
        side="BUY",
        role="MAKER",
        qty=D("1"),
        exec_px=D("9998"),
        arrival_mid_px=D("10000"),
        fee_bp=D("0.30"),
        exec_ts_ms=t0,
        markout_mids_ms={10: D("9995.0"), 100: D("9992.0"), 1_000: D("9988.0"), 60_000: D("9970.0")},
    )
    a_cas = MarkoutCurveAnalyzer()
    a_cas.add_fill(cas_fill)
    c_cas = a_cas.classify_flow_regime(vpin=D("0.88"), signed_ofi=D("-0.82"), lead_lag_velocity_bp_s=D("-45.0"))
    assert c_cas.regime == REGIME_CASCADE_ONE_WAY
    assert c_cas.quote_action == "STEP_ASIDE_FEED_O2_CASCADE"
    assert c_cas.alo_spread_multiplier == D("0")
    assert c_cas.pull_quotes is True
    assert c_cas.feed_o2_cascade_follow is True
    assert c_cas.o2_cascade_direction == "DOWN"


# ---------------------------------------------------------------------------
# 5. Hyperliquid Cancel-Priority, ALO Quotes, HIP-3 Growth Mode & Spot 2x
# ---------------------------------------------------------------------------


def test_hl_cancel_priority_strict_monotonicity_with_latency_velocity_and_queue() -> None:
    pricer = HyperliquidMicrostructurePricer()
    latencies = [D("0"), D("10"), D("30"), D("80"), D("150"), D("300"), D("600"), D("1500")]
    results = [
        pricer.price_cancel_priority_and_quotes(
            CancelPriorityInputs(
                symbol="BTC",
                mid_px=D("60000"),
                best_bid=D("59999"),
                best_ask=D("60001"),
                tick_size=D("1"),
                lead_lag_velocity_bp_s=D("25"),
                lat_cancel_ms=lat,
                queue_depth_usd=D("50000"),
            )
        )
        for lat in latencies
    ]

    for earlier, later in zip(results, results[1:]):
        # Faster cancel strictly increases free-cancel option value and priority edge over FIFO
        assert earlier["free_cancel_option_bp"] > later["free_cancel_option_bp"]
        assert earlier["cancel_priority_edge_vs_fifo_bp"] > later["cancel_priority_edge_vs_fifo_bp"]
        # Faster cancel strictly lowers residual unprotected adverse selection
        assert earlier["residual_adverse_selection_bp"] < later["residual_adverse_selection_bp"]
        # Hyperliquid cancel-priority survival strictly beats FIFO at every latency
        assert earlier["cancel_survival_prob_hl"] > earlier["cancel_survival_prob_fifo"]
        assert earlier["cancel_priority_edge_vs_fifo_bp"] > D("0")

    # Zero lead-lag velocity -> zero option value; higher velocity -> higher option value
    v0 = pricer.price_cancel_priority_and_quotes(
        CancelPriorityInputs(
            symbol="BTC", mid_px=D("60000"), best_bid=D("59999"), best_ask=D("60001"),
            tick_size=D("1"), lead_lag_velocity_bp_s=D("0"), lat_cancel_ms=D("50"), queue_depth_usd=D("50000"),
        )
    )
    v20 = pricer.price_cancel_priority_and_quotes(
        CancelPriorityInputs(
            symbol="BTC", mid_px=D("60000"), best_bid=D("59999"), best_ask=D("60001"),
            tick_size=D("1"), lead_lag_velocity_bp_s=D("20"), lat_cancel_ms=D("50"), queue_depth_usd=D("50000"),
        )
    )
    v40 = pricer.price_cancel_priority_and_quotes(
        CancelPriorityInputs(
            symbol="BTC", mid_px=D("60000"), best_bid=D("59999"), best_ask=D("60001"),
            tick_size=D("1"), lead_lag_velocity_bp_s=D("40"), lat_cancel_ms=D("50"), queue_depth_usd=D("50000"),
        )
    )
    assert v0["free_cancel_option_bp"] == D("0")
    assert v40["free_cancel_option_bp"] > v20["free_cancel_option_bp"] > D("0")

    # Deeper queue ahead strictly improves cancel survival probability & free-cancel option value
    q_low = pricer.price_cancel_priority_and_quotes(
        CancelPriorityInputs(
            symbol="BTC", mid_px=D("60000"), best_bid=D("59999"), best_ask=D("60001"),
            tick_size=D("1"), lead_lag_velocity_bp_s=D("20"), lat_cancel_ms=D("100"), queue_depth_usd=D("5000"),
        )
    )
    q_high = pricer.price_cancel_priority_and_quotes(
        CancelPriorityInputs(
            symbol="BTC", mid_px=D("60000"), best_bid=D("59999"), best_ask=D("60001"),
            tick_size=D("1"), lead_lag_velocity_bp_s=D("20"), lat_cancel_ms=D("100"), queue_depth_usd=D("100000"),
        )
    )
    assert q_high["queue_shield_ms"] > q_low["queue_shield_ms"]
    assert q_high["free_cancel_option_bp"] > q_low["free_cancel_option_bp"]


def test_avellaneda_stoikov_inventory_skew_and_post_only_alo_quotes() -> None:
    pricer = HyperliquidMicrostructurePricer()

    def _quote(inv: Decimal, regime: str = REGIME_BALANCED_TWO_SIDED) -> dict:
        return pricer.price_cancel_priority_and_quotes(
            CancelPriorityInputs(
                symbol="ETH",
                mid_px=D("3000.00"),
                best_bid=D("2999.90"),
                best_ask=D("3000.10"),
                tick_size=D("0.10"),
                lead_lag_velocity_bp_s=D("15"),
                lat_cancel_ms=D("50"),
                queue_depth_usd=D("30000"),
                inventory_fraction=inv,
                maker_fee_bp=D("-0.10"),
                flow_regime=regime,
            )
        )

    flat = _quote(D("0"))
    long_inv = _quote(D("0.60"))
    short_inv = _quote(D("-0.60"))

    assert flat["bid_offset_bp"] == flat["ask_offset_bp"]
    assert long_inv["inventory_skew_bp"] < D("0")
    assert long_inv["bid_offset_bp"] > long_inv["ask_offset_bp"]
    assert long_inv["alo_bid_px"] <= flat["alo_bid_px"]
    assert long_inv["alo_ask_px"] <= flat["alo_ask_px"]

    assert short_inv["inventory_skew_bp"] > D("0")
    assert short_inv["ask_offset_bp"] > short_inv["bid_offset_bp"]
    assert short_inv["alo_bid_px"] >= flat["alo_bid_px"]
    assert short_inv["alo_ask_px"] >= flat["alo_ask_px"]

    for q in (flat, long_inv, short_inv):
        assert q["post_only_non_crossing"] is True
        assert q["alo_bid_px"] < D("3000.10")
        assert q["alo_ask_px"] > D("2999.90")
        assert q["alo_bid_px"] < q["alo_ask_px"]
        assert (q["alo_bid_px"] % D("0.10")) == D("0")
        assert (q["alo_ask_px"] % D("0.10")) == D("0")
        assert q["alo_quotes_active"] is True

    cascade = _quote(D("0"), regime=REGIME_CASCADE_ONE_WAY)
    assert cascade["alo_quotes_active"] is False
    assert cascade["step_aside_for_o2"] is True


def test_hip3_growth_mode_90pct_discount_spot_2x_multiplier_and_rebate_band() -> None:
    pricer = HyperliquidMicrostructurePricer()

    # 1. HIP-3 Standard vs Growth Mode (exact 90% fee & rate-limit reduction)
    hip3_std = pricer.compute_fee_schedule(
        HyperliquidFeeProfile(market_class=MARKET_CLASS_HIP3_STANDARD, growth_mode=False)
    )
    hip3_gm = pricer.compute_fee_schedule(
        HyperliquidFeeProfile(market_class=MARKET_CLASS_HIP3_GROWTH, growth_mode=True)
    )
    assert hip3_std["maker_fee_bp"] == D("3.0000")
    assert hip3_std["taker_fee_bp"] == D("9.0000")
    assert hip3_std["rate_limit_weight_multiplier"] == D("1")
    assert hip3_std["rate_limit_headroom_multiplier"] == D("1")

    assert hip3_gm["maker_fee_bp"] == D("0.3000")
    assert hip3_gm["taker_fee_bp"] == D("0.9000")
    assert hip3_gm["growth_mode_fee_reduction_pct"] == D("90")
    assert hip3_gm["rate_limit_weight_multiplier"] == D("0.10")
    assert hip3_gm["rate_limit_headroom_multiplier"] == D("10")
    assert hip3_gm["maker_fee_bp"] == hip3_std["maker_fee_bp"] * D("0.10")
    assert hip3_gm["taker_fee_bp"] == hip3_std["taker_fee_bp"] * D("0.10")

    # 2. HL Spot 2x Volume Multiplier: $250M spot == $500M weighted -> Tier 4 (0 bp maker)
    spot_250m = pricer.compute_fee_schedule(
        HyperliquidFeeProfile(perp_14d_vol_usd=D("0"), spot_14d_vol_usd=D("250000000"), market_class=MARKET_CLASS_CORE_PERP)
    )
    perp_250m = pricer.compute_fee_schedule(
        HyperliquidFeeProfile(perp_14d_vol_usd=D("250000000"), spot_14d_vol_usd=D("0"), market_class=MARKET_CLASS_CORE_PERP)
    )
    assert spot_250m["weighted_14d_vol_usd"] == D("500000000")
    assert spot_250m["volume_tier"] == "TIER_4"
    assert spot_250m["maker_fee_bp"] == D("0")

    assert perp_250m["weighted_14d_vol_usd"] == D("250000000")
    assert perp_250m["volume_tier"] == "TIER_3"
    assert perp_250m["maker_fee_bp"] == D("0.4000")

    # 3. Continuous maker range: +0.015% (Base Tier 0) down to -0.003% (MM3 rebate)
    core_base = pricer.compute_fee_schedule(HyperliquidFeeProfile(market_class=MARKET_CLASS_CORE_PERP))
    core_mm1 = pricer.compute_fee_schedule(
        HyperliquidFeeProfile(maker_volume_share_pct=D("0.5"), market_class=MARKET_CLASS_CORE_PERP)
    )
    core_mm3 = pricer.compute_fee_schedule(
        HyperliquidFeeProfile(maker_volume_share_pct=D("3.0"), market_class=MARKET_CLASS_CORE_PERP)
    )
    assert core_base["maker_fee_pct"] == HL_CORE_MAKER_MAX_PCT  # +0.015%
    assert core_mm1["maker_fee_pct"] == D("-0.00100000")
    assert core_mm3["maker_fee_pct"] == HL_CORE_MAKER_MIN_PCT   # -0.003%

    # 4. HYPE Silver staking (-15%) reduces positive fees but preserves negative MM rebates
    silver = pricer.compute_fee_schedule(
        HyperliquidFeeProfile(staked_hype=D("1000"), market_class=MARKET_CLASS_CORE_PERP)
    )
    silver_mm3 = pricer.compute_fee_schedule(
        HyperliquidFeeProfile(staked_hype=D("1000"), maker_volume_share_pct=D("3.0"), market_class=MARKET_CLASS_CORE_PERP)
    )
    assert silver["staking_tier"] == "SILVER"
    assert silver["maker_fee_bp"] == D("1.2750")
    assert silver["taker_fee_bp"] == D("3.8250")
    assert silver_mm3["maker_fee_bp"] == D("-0.3000")  # rebate never shrunk by staking

    # 5. Spot Stable -80% check
    spot_stable = pricer.compute_fee_schedule(HyperliquidFeeProfile(market_class=MARKET_CLASS_SPOT_STABLE))
    assert spot_stable["maker_fee_bp"] == D("0.8000")
    assert spot_stable["taker_fee_bp"] == D("1.4000")


def test_strategy_breakeven_flips_hour_season_lead_lag_and_xyz_mm() -> None:
    pricer = HyperliquidMicrostructurePricer()
    by_name = {s.strategy_name: s for s in CALIBRATED_STRATEGY_PROFILES}
    assert set(by_name.keys()) == {"hour_season", "lead_lag", "xyz_mm"}

    flips = pricer.evaluate_default_strategies(free_cancel_option_bp=D("1.50"))
    flip_map = {r["strategy_name"]: r for r in flips}
    for name in ("hour_season", "lead_lag", "xyz_mm"):
        res = flip_map[name]
        assert res["baseline_rejected_net_bp"] < D("0")
        assert res["flips_net_positive"] is True
        assert res["net_edge_per_turn_bp"] > D("0")
        assert res["breakeven_side_fee_bp"] > res["effective_side_fee_bp"]
        assert res["minimum_unlocking_tier"] is not None
        assert res["required_spot_only_14d_vol_usd"] == res["required_14d_weighted_vol_usd"] / D("2")

    # Verify xyz_mm fails on HIP-3 standard (3.0 bp) and flips strictly positive on HIP-3 Growth (0.3 bp)
    xyz_strat = by_name["xyz_mm"]
    std_sched = pricer.compute_fee_schedule(HyperliquidFeeProfile(market_class=MARKET_CLASS_HIP3_STANDARD, growth_mode=False))
    gm_sched = pricer.compute_fee_schedule(HyperliquidFeeProfile(market_class=MARKET_CLASS_HIP3_GROWTH, growth_mode=True))

    xyz_std = pricer.evaluate_strategy_breakeven(xyz_strat, std_sched, free_cancel_option_bp=D("1.50"))
    xyz_gm = pricer.evaluate_strategy_breakeven(xyz_strat, gm_sched, free_cancel_option_bp=D("1.50"))
    assert xyz_std["flips_net_positive"] is False
    assert xyz_std["net_edge_per_turn_bp"] < D("0")
    assert xyz_gm["flips_net_positive"] is True
    assert xyz_gm["net_edge_per_turn_bp"] > D("0")
    assert xyz_gm["minimum_unlocking_tier"] == "HIP3_GROWTH_BASE"


# ---------------------------------------------------------------------------
# 6. Fail-Closed Validation (NaN/Inf/bool/float/negative-price) & Viewer Safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_price", [
    D("NaN"),
    D("sNaN"),
    D("Infinity"),
    D("-Infinity"),
    float("nan"),
    float("inf"),
    100.5,
    True,
    False,
    D("0"),
    D("-1.5"),
    "nan",
    "inf",
    "",
])
def test_fail_closed_invalid_prices_and_numerics(bad_price: object) -> None:
    with pytest.raises(MicrostructureClockError):
        MarketTick(ts_ms=1_795_900_000_000, symbol="BTC", price=bad_price, qty=D("1"))  # type: ignore[arg-type]


def test_fail_closed_booleans_bad_clocks_crossed_books_and_bad_horizons() -> None:
    # Boolean rejected where int is required
    with pytest.raises(MicrostructureClockError):
        MarketTick(ts_ms=True, symbol="BTC", price=D("100"), qty=D("1"))  # type: ignore[arg-type]

    # Receipt timestamp preceding exchange timestamp rejected
    with pytest.raises(MicrostructureClockError):
        MarketTick(ts_ms=2_000, recv_ts_ms=1_999, symbol="BTC", price=D("100"), qty=D("1"))

    # Non-monotonic ticks rejected
    agg = InformationBarAggregator()
    agg.ingest_tick(MarketTick(ts_ms=2_000, symbol="BTC", price=D("100"), qty=D("1")))
    with pytest.raises(MicrostructureClockError):
        agg.ingest_tick(MarketTick(ts_ms=1_999, symbol="BTC", price=D("100"), qty=D("1")))

    # Mixed symbols rejected
    with pytest.raises(MicrostructureClockError):
        agg.ingest_tick(MarketTick(ts_ms=2_100, symbol="ETH", price=D("100"), qty=D("1")))

    # Unsupported markout horizon rejected
    with pytest.raises(MicrostructureClockError):
        FillRecord(
            fill_id="BAD_H",
            symbol="BTC",
            side="BUY",
            role="MAKER",
            qty=D("1"),
            exec_px=D("100"),
            arrival_mid_px=D("100"),
            fee_bp=D("0"),
            exec_ts_ms=1_000,
            markout_mids_ms={5_000: D("100")},  # 5s is not in the 7 canonical horizons
        )

    # Future fill lookahead rejected
    fill = build_offline_sample_fills()[0]
    with pytest.raises(MicrostructureClockError):
        MarkoutCurveAnalyzer.decompose_fill(fill, now_ms=fill.exec_ts_ms - 1)

    # Crossed/locked book and negative cancel latency rejected
    with pytest.raises(MicrostructureClockError):
        CancelPriorityInputs(
            symbol="BTC", mid_px=D("100"), best_bid=D("101"), best_ask=D("100"),
            tick_size=D("1"), lead_lag_velocity_bp_s=D("10"), lat_cancel_ms=D("50"), queue_depth_usd=D("1000"),
        )
    with pytest.raises(MicrostructureClockError):
        CancelPriorityInputs(
            symbol="BTC", mid_px=D("100"), best_bid=D("99"), best_ask=D("101"),
            tick_size=D("1"), lead_lag_velocity_bp_s=D("10"), lat_cancel_ms=D("-1"), queue_depth_usd=D("1000"),
        )

    # Conflicting HIP3_STANDARD + growth_mode=True rejected
    with pytest.raises(MicrostructureClockError):
        HyperliquidFeeProfile(market_class=MARKET_CLASS_HIP3_STANDARD, growth_mode=True)


def test_viewer_safe_canonical_snapshot_and_secret_rejection() -> None:
    snap1 = build_microstructure_clock_snapshot()
    snap2 = build_microstructure_clock_snapshot()
    assert snap1 == snap2
    assert snap1["content_sha256"] == snap2["content_sha256"]
    assert snap1["paper_shadow_only"] is True
    assert snap1["live_order_capable"] is False
    assert snap1["viewer_safe"] is True
    assert snap1["control_center_target"] == "v21.12.0"
    assert snap1["summary"]["causality_passed"] is True
    assert snap1["summary"]["all_markout_identities_exact"] is True
    assert assert_viewer_safe_snapshot(snap1) is True

    # Verify JSON serialization succeeds cleanly with zero floats
    raw_json = json.dumps(snap1)
    parsed = json.loads(raw_json)
    assert assert_viewer_safe_snapshot(parsed) is True

    # Verify sub-cent asset prices work cleanly in snapshot (dynamic 5-sig-fig tick)
    tiny_ticks = [
        MarketTick(ts_ms=1_795_900_000_000 + i * 100, symbol="kPEPE", price=D("0.00420") + D("0.00001") * Decimal(i % 5), qty=D("10000"), aggressor_side="BUY" if i % 2 == 0 else "SELL")
        for i in range(16)
    ]
    tiny_snap = build_microstructure_clock_snapshot(ticks=tiny_ticks)
    assert tiny_snap["viewer_safe"] is True
    assert tiny_snap["hl_microstructure_pricer"]["cancel_priority_quote"]["post_only_non_crossing"] is True

    # Verify viewer-safety guard rejects secret keys, customer keys, raw 0x addresses, and floats
    for bad_payload in (
        {"private_key": "redacted"},
        {"nested": {"api_key": "abc"}},
        {"customer_order": "123"},
        {"wallet": "0x" + "ab" * 20},
        {"digest": "0x" + "cd" * 32},
        {"lossy_float": 1.2345},
    ):
        with pytest.raises(MicrostructureClockError):
            assert_viewer_safe_snapshot(bad_payload)
