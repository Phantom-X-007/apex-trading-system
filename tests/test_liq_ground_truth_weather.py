"""Comprehensive test suite for Wave 21-D:
- Track C: apex.liq_desk.cascade_and_radar (O2 Liquidation Map / Cascade-Follow + O4 Mango/JELLY Radar & Self-Defence)
- Track D: apex.ground_truth.thermal_and_onchain (G1/G3 AI Data-Center Thermal & Grid + G2 5-Stream On-Chain Thermal Camera)
- Track A #2: apex.weather_markets (I2 Weather Ensemble Pricer, Kelly Sizing & Brier Tracker)

Pure offline tests with exact Decimal invariants, fail-closed validation,
and prefix_sha256 lookahead invariance proofs.
"""
from __future__ import annotations

import ast
from decimal import Decimal
from pathlib import Path

import pytest

import apex.ground_truth.thermal_and_onchain as gt_mod
import apex.liq_desk.cascade_and_radar as liq_mod
import apex.weather_markets as wx_mod

D = Decimal
ROOT = Path(__file__).resolve().parents[1]

NEW_PY_FILES = (
    "apex/liq_desk/__init__.py",
    "apex/liq_desk/cascade_and_radar.py",
    "apex/ground_truth/__init__.py",
    "apex/ground_truth/thermal_and_onchain.py",
    "apex/weather_markets.py",
)

FORBIDDEN_IMPORT_TOP = frozenset({
    "urllib",
    "http",
    "requests",
    "httpx",
    "aiohttp",
    "socket",
    "ssl",
    "ftplib",
    "smtplib",
    "ccxt",
    "web3",
    "eth_account",
    "eth_keys",
    "hyperliquid",
    "solana",
    "solders",
    "keyring",
    "mnemonic",
    "ecdsa",
})


def _assert_no_floats(obj, path: str = "root") -> None:
    assert not isinstance(obj, float), f"float leaked into output at {path}: {obj!r}"
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_no_floats(item, f"{path}[{idx}]")


# ===========================================================================
# Shared fixtures / builders
# ===========================================================================

NOW_MS = 1_795_910_400_000  # 2026-11-29T00:00:00Z
HOUR_MS = 3_600_000
DAY_MS = 86_400_000


def _make_o2_market(**overrides) -> liq_mod.MarketMomentumSnapshot:
    base = dict(
        coin="SOL",
        mark_px=D("100"),
        prev_mark_px=D("100.60"),  # -0.596% downward momentum
        oi_usd=D("20000000"),
        volume_1h_usd=D("15000000"),
        bid_depth_1pct_usd=D("200000"),
        ask_depth_1pct_usd=D("200000"),
        ts_ms=NOW_MS - 1_000,
    )
    base.update(overrides)
    return liq_mod.MarketMomentumSnapshot(**base)


def _make_o2_positions(mark_px: Decimal = D("100"), ts_ms: int = NOW_MS - 1_000) -> list[liq_mod.PublicLeveragedPosition]:
    return [
        liq_mod.PublicLeveragedPosition(
            position_id="long_near_1",
            wallet="w_long_a",
            coin="SOL",
            side="LONG",
            notional_usd=D("350000"),
            entry_px=mark_px * D("1.04"),
            liq_px=mark_px * D("0.985"),  # 1.5% below mark
            leverage=D("20"),
            ts_ms=ts_ms,
        ),
        liq_mod.PublicLeveragedPosition(
            position_id="long_near_2",
            wallet="w_long_b",
            coin="SOL",
            side="LONG",
            notional_usd=D("250000"),
            entry_px=mark_px * D("1.03"),
            liq_px=mark_px * D("0.986"),  # same 50bp bucket [-1.5%, -1.0%) -> total 600k
            leverage=D("25"),
            ts_ms=ts_ms,
        ),
        liq_mod.PublicLeveragedPosition(
            position_id="long_cluster_2",
            wallet="w_long_c",
            coin="SOL",
            side="LONG",
            notional_usd=D("700000"),
            entry_px=mark_px * D("1.02"),
            liq_px=mark_px * D("0.962"),  # 3.8% below mark (Cluster 2 for ride_chain)
            leverage=D("15"),
            ts_ms=ts_ms,
        ),
        liq_mod.PublicLeveragedPosition(
            position_id="short_near_1",
            wallet="w_short_a",
            coin="SOL",
            side="SHORT",
            notional_usd=D("550000"),
            entry_px=mark_px * D("0.96"),
            liq_px=mark_px * D("1.016"),  # 1.6% above mark
            leverage=D("20"),
            ts_ms=ts_ms,
        ),
        liq_mod.PublicLeveragedPosition(
            position_id="short_cluster_2",
            wallet="w_short_b",
            coin="SOL",
            side="SHORT",
            notional_usd=D("650000"),
            entry_px=mark_px * D("0.95"),
            liq_px=mark_px * D("1.038"),  # 3.8% above mark
            leverage=D("15"),
            ts_ms=ts_ms,
        ),
    ]


def _make_clean_oracle_state(**overrides) -> liq_mod.OracleSourceMarketState:
    base = dict(
        token="BTC",
        spot_venue="binance",
        spot_pump_pct=D("0.03"),
        pump_window_minutes=D("20"),
        spot_depth_2pct_usd=D("25000000"),
        perp_oi_usd=D("500000000"),
        perp_market_cap_usd=D("1800000000000"),
        top_account_oi_usd=D("15000000"),
        top_account_id="whale_001",
        top_account_side="LONG",
        perp_venue="hyperliquid",
        ts_ms=NOW_MS - 1_000,
    )
    base.update(overrides)
    return liq_mod.OracleSourceMarketState(**base)


def _make_g1_site(**overrides) -> gt_mod.DataCenterSite:
    base = dict(
        site_id="cluster_04_vineland",
        issuer="AICLD",
        trade_symbol="xyz:NVDA",
        venue="hl_xyz",
        claimed_mw=D("50"),
        claimed_status="LIVE",
        lat=D("39.4864"),
        lon=D("-75.0257"),
        earnings_ts_ms=NOW_MS + 10 * DAY_MS,
        registry_ts_ms=NOW_MS - 20 * DAY_MS,
    )
    base.update(overrides)
    return gt_mod.DataCenterSite(**base)


def _make_g1_obs(**overrides) -> gt_mod.SatelliteThermalObservation:
    base = dict(
        site_id="cluster_04_vineland",
        sensor="LANDSAT_9_TIRS",
        observation_ts_ms=NOW_MS - 3 * DAY_MS,
        publication_ts_ms=NOW_MS - 2 * DAY_MS,
        roof_delta_t_c=D("-1.5"),
        heat_footprint_pct=D("0.00"),
        sentinel2_construction_score=D("0.90"),
        cloud_cover_pct=D("0.05"),
    )
    base.update(overrides)
    return gt_mod.SatelliteThermalObservation(**base)


def _make_weather_buckets(decision_ts: int = NOW_MS, venue: str = "polymarket") -> tuple[wx_mod.WeatherBucketQuote, ...]:
    return (
        wx_mod.WeatherBucketQuote(
            bucket_id="lt_70",
            venue=venue,
            lower_bound=None,
            upper_bound=D("70"),
            yes_ask=D("0.20"),
            no_ask=D("0.82"),
            yes_liquidity_usd=D("1000"),
            no_liquidity_usd=D("1000"),
            yes_fee=D("0.01"),
            no_fee=D("0.01"),
            quote_ts_ms=decision_ts - 5_000,
        ),
        wx_mod.WeatherBucketQuote(
            bucket_id="70_to_75",
            venue=venue,
            lower_bound=D("70"),
            upper_bound=D("75"),
            yes_ask=D("0.35"),
            no_ask=D("0.67"),
            yes_liquidity_usd=D("1500"),
            no_liquidity_usd=D("1500"),
            yes_fee=D("0.01"),
            no_fee=D("0.01"),
            quote_ts_ms=decision_ts - 5_000,
        ),
        wx_mod.WeatherBucketQuote(
            bucket_id="ge_75",
            venue=venue,
            lower_bound=D("75"),
            upper_bound=None,
            yes_ask=D("0.46"),
            no_ask=D("0.56"),
            yes_liquidity_usd=D("1200"),
            no_liquidity_usd=D("1200"),
            yes_fee=D("0.01"),
            no_fee=D("0.01"),
            quote_ts_ms=decision_ts - 5_000,
        ),
    )


def _make_weather_market(
    decision_ts: int = NOW_MS,
    market_id: str = "KNYC_20261129",
    venue: str = "polymarket",
    buckets=None,
) -> wx_mod.WeatherMarketSpec:
    return wx_mod.WeatherMarketSpec(
        market_id=market_id,
        station_id="KNYC",
        metric="TMAX_F",
        venue=venue,
        target_date_utc="2026-11-29",
        settlement_ts_ms=decision_ts + 12 * HOUR_MS,
        buckets=buckets if buckets is not None else _make_weather_buckets(decision_ts, venue=venue),
    )


# ===========================================================================
# 1. Safety, Lane A Isolation & Static Import Purity (8 tests)
# ===========================================================================


def test_module_paper_shadow_and_live_flags():
    for mod in (liq_mod, gt_mod, wx_mod):
        assert mod.PAPER_SHADOW_ONLY is True
        assert mod.LIVE_ORDER_CAPABLE is False
        assert mod.EXECUTION_MODE == "PAPER_SHADOW_ONLY"


def test_o4_explicitly_prohibits_price_pushing():
    assert liq_mod.PROHIBITS_PRICE_PUSHING is True


@pytest.mark.parametrize("rel_path", NEW_PY_FILES)
def test_ast_zero_live_network_or_key_imports(rel_path: str):
    src = (ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(src, filename=rel_path)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top not in FORBIDDEN_IMPORT_TOP, f"forbidden import {alias.name} in {rel_path}"
                assert not alias.name.startswith("apex.live"), f"apex.live import in {rel_path}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            assert top not in FORBIDDEN_IMPORT_TOP, f"forbidden from-import {node.module} in {rel_path}"
            assert not node.module.startswith("apex.live"), f"apex.live import in {rel_path}"


def test_pending_preregistration_docs_exist():
    for rel in (
        "docs/pending/liq_cascade_o2_o4.md",
        "docs/pending/ground_truth_g1_g2.md",
        "docs/pending/weather_markets_i2.md",
    ):
        p = ROOT / rel
        assert p.is_file(), f"missing pre-registration doc: {rel}"
        assert len(p.read_text(encoding="utf-8")) > 500


# ===========================================================================
# 2. O2 Liquidation Map, Front-Run Magnet, Ride Chain, Veto & Control (26 tests)
# ===========================================================================


def test_o2_liq_map_aggregates_same_bucket_positions_with_weighted_center():
    mkt = _make_o2_market()
    positions = _make_o2_positions()
    lmap = liq_mod.build_hl_liquidation_map(positions, mkt, NOW_MS)
    _assert_no_floats(lmap)

    assert lmap["coin"] == "SOL"
    assert lmap["dense_long_count"] == 2
    assert lmap["dense_short_count"] == 2
    nearest_long = lmap["nearest_dense_long"]
    assert nearest_long is not None
    assert nearest_long["total_notional_usd"] == D("600000")
    assert nearest_long["position_count"] == 2
    assert nearest_long["unique_wallets"] == 2
    # Weighted mean: (350k * 98.5 + 250k * 98.6) / 600k = 59125000 / 600000 (computed in 50-digit context)
    expected_center = (D("350000") * D("98.5") + D("250000") * D("98.6")) / D("600000")
    assert abs(nearest_long["center_px"] - expected_center) < D("1e-25")


def test_o2_liq_map_separates_already_breached_positions():
    mkt = _make_o2_market(mark_px=D("100"), prev_mark_px=D("101"))
    positions = _make_o2_positions() + [
        liq_mod.PublicLeveragedPosition(
            position_id="breached_long",
            wallet="w_rek",
            coin="SOL",
            side="LONG",
            notional_usd=D("125000"),
            entry_px=D("105"),
            liq_px=D("100.5"),  # already breached above mark
            leverage=D("20"),
            ts_ms=NOW_MS - 500,
        ),
        liq_mod.PublicLeveragedPosition(
            position_id="other_coin",
            wallet="w_eth",
            coin="ETH",
            side="LONG",
            notional_usd=D("900000"),
            entry_px=D("3000"),
            liq_px=D("2950"),
            leverage=D("20"),
            ts_ms=NOW_MS - 500,
        ),
    ]
    lmap = liq_mod.build_hl_liquidation_map(positions, mkt, NOW_MS)
    assert lmap["already_breached_long_usd"] == D("125000")
    assert lmap["already_breached_short_usd"] == D("0")
    assert lmap["matched_position_count"] == 6


def test_o2_front_run_magnet_shorts_into_dense_long_cluster_and_covers_at_cluster():
    mkt = _make_o2_market(mark_px=D("100"), prev_mark_px=D("100.60"))  # downward momentum
    lmap = liq_mod.build_hl_liquidation_map(_make_o2_positions(), mkt, NOW_MS)
    sig = liq_mod.evaluate_front_run_magnet(lmap, mkt, NOW_MS)
    _assert_no_floats(sig)

    assert sig["active"] is True
    assert sig["action"] == "SHORT_INTO_LONG_CLUSTER"
    assert sig["direction"] == "SHORT"
    assert sig["never_fades_cascade"] is True
    assert sig["entry_px"] == D("100")
    assert sig["cover_target_px"] == lmap["nearest_dense_long"]["center_px"]
    assert sig["cover_target_px"] < sig["entry_px"]
    assert sig["stop_px"] > sig["entry_px"]
    assert sig["expected_net_pct"] > D("0")


def test_o2_front_run_magnet_longs_into_dense_short_cluster_on_upward_momentum():
    mkt = _make_o2_market(mark_px=D("100"), prev_mark_px=D("99.30"))  # upward momentum
    lmap = liq_mod.build_hl_liquidation_map(_make_o2_positions(), mkt, NOW_MS)
    sig = liq_mod.evaluate_front_run_magnet(lmap, mkt, NOW_MS)
    _assert_no_floats(sig)

    assert sig["active"] is True
    assert sig["action"] == "LONG_INTO_SHORT_CLUSTER"
    assert sig["direction"] == "LONG"
    assert sig["cover_target_px"] == D("101.6")
    assert sig["cover_target_px"] > sig["entry_px"]
    assert sig["stop_px"] < sig["entry_px"]


def test_o2_front_run_magnet_never_fades_upward_move_into_long_cluster():
    # Only LONG clusters exist below mark, but momentum is UPWARD -> must stay FLAT (never fade!)
    mkt = _make_o2_market(mark_px=D("100"), prev_mark_px=D("99.20"))
    long_only = [p for p in _make_o2_positions() if p.side == "LONG"]
    lmap = liq_mod.build_hl_liquidation_map(long_only, mkt, NOW_MS)
    sig = liq_mod.evaluate_front_run_magnet(lmap, mkt, NOW_MS)
    assert sig["active"] is False
    assert sig["direction"] == "FLAT"
    assert sig["never_fades_cascade"] is True


def test_o2_front_run_magnet_flat_when_momentum_below_threshold():
    mkt = _make_o2_market(mark_px=D("100"), prev_mark_px=D("100.10"))  # only -0.1%
    lmap = liq_mod.build_hl_liquidation_map(_make_o2_positions(), mkt, NOW_MS)
    sig = liq_mod.evaluate_front_run_magnet(lmap, mkt, NOW_MS)
    assert sig["active"] is False
    assert sig["reason"] == "MOMENTUM_BELOW_THRESHOLD"


def test_o2_front_run_magnet_rejects_cluster_when_friction_exceeds_distance():
    # Cluster only 0.15% away -> below default min distance / round-trip cost (17 bps)
    cfg = liq_mod.O2CascadeConfig(magnet_min_distance_pct=D("0.0005"))
    mkt = _make_o2_market(mark_px=D("100"), prev_mark_px=D("100.60"))
    near_pos = [
        liq_mod.PublicLeveragedPosition(
            position_id="too_close",
            wallet="w1",
            coin="SOL",
            side="LONG",
            notional_usd=D("500000"),
            entry_px=D("105"),
            liq_px=D("99.90"),  # 10 bps away < 17 bps round-trip friction
            leverage=D("25"),
            ts_ms=NOW_MS - 500,
        )
    ]
    lmap = liq_mod.build_hl_liquidation_map(near_pos, mkt, NOW_MS, cfg)
    sig = liq_mod.evaluate_front_run_magnet(lmap, mkt, NOW_MS, cfg)
    assert sig["active"] is False
    assert sig["reason"] == "EDGE_BELOW_ROUND_TRIP_FRICTION"


def test_o2_front_run_magnet_ignores_thin_non_dense_clusters():
    mkt = _make_o2_market(mark_px=D("100"), prev_mark_px=D("100.80"))
    thin_pos = [
        liq_mod.PublicLeveragedPosition(
            position_id="tiny",
            wallet="w1",
            coin="SOL",
            side="LONG",
            notional_usd=D("50000"),  # well below 250k dense floor
            entry_px=D("105"),
            liq_px=D("98.5"),
            leverage=D("20"),
            ts_ms=NOW_MS - 500,
        )
    ]
    lmap = liq_mod.build_hl_liquidation_map(thin_pos, mkt, NOW_MS)
    assert lmap["dense_long_count"] == 0
    sig = liq_mod.evaluate_front_run_magnet(lmap, mkt, NOW_MS)
    assert sig["active"] is False


def test_o2_ride_chain_short_after_cluster_1_long_fire():
    mkt = _make_o2_market(
        mark_px=D("98.40"),
        prev_mark_px=D("99.50"),
        recently_fired_cluster_px=D("98.50"),
        recently_fired_cluster_side="LONG",
        recently_fired_notional_usd=D("550000"),
        recently_fired_ts_ms=NOW_MS - 20_000,
    )
    positions = [
        liq_mod.PublicLeveragedPosition(
            position_id="c2_down",
            wallet="w_c2",
            coin="SOL",
            side="LONG",
            notional_usd=D("700000"),
            entry_px=D("104"),
            liq_px=D("95.80"),  # Cluster 2 strictly below Cluster 1 (98.50) and mark (98.40)
            leverage=D("15"),
            ts_ms=NOW_MS - 1_000,
        )
    ]
    lmap = liq_mod.build_hl_liquidation_map(positions, mkt, NOW_MS)
    chain = liq_mod.evaluate_ride_chain(lmap, mkt, NOW_MS)
    _assert_no_floats(chain)

    assert chain["active"] is True
    assert chain["action"] == "RIDE_CHAIN_SHORT_TO_CLUSTER_2"
    assert chain["direction"] == "SHORT"
    assert chain["cluster_1_px"] == D("98.50")
    assert chain["cluster_2_target_px"] == D("95.80")
    assert chain["never_fades_cascade"] is True


def test_o2_ride_chain_long_after_cluster_1_short_fire():
    mkt = _make_o2_market(
        mark_px=D("101.70"),
        prev_mark_px=D("100.50"),
        recently_fired_cluster_px=D("101.60"),
        recently_fired_cluster_side="SHORT",
        recently_fired_notional_usd=D("600000"),
        recently_fired_ts_ms=NOW_MS - 15_000,
    )
    positions = [
        liq_mod.PublicLeveragedPosition(
            position_id="c2_up",
            wallet="w_c2",
            coin="SOL",
            side="SHORT",
            notional_usd=D("750000"),
            entry_px=D("96"),
            liq_px=D("104.20"),
            leverage=D("15"),
            ts_ms=NOW_MS - 1_000,
        )
    ]
    lmap = liq_mod.build_hl_liquidation_map(positions, mkt, NOW_MS)
    chain = liq_mod.evaluate_ride_chain(lmap, mkt, NOW_MS)

    assert chain["active"] is True
    assert chain["action"] == "RIDE_CHAIN_LONG_TO_CLUSTER_2"
    assert chain["direction"] == "LONG"
    assert chain["cluster_2_target_px"] == D("104.20")


def test_o2_ride_chain_refuses_when_momentum_reverses_against_fired_cluster():
    mkt = _make_o2_market(
        mark_px=D("99.10"),
        prev_mark_px=D("98.50"),  # bouncing up after LONG fire -> do NOT force trade
        recently_fired_cluster_px=D("98.50"),
        recently_fired_cluster_side="LONG",
        recently_fired_notional_usd=D("550000"),
        recently_fired_ts_ms=NOW_MS - 15_000,
    )
    lmap = liq_mod.build_hl_liquidation_map(_make_o2_positions(mark_px=D("99.10")), mkt, NOW_MS)
    chain = liq_mod.evaluate_ride_chain(lmap, mkt, NOW_MS)
    assert chain["active"] is False
    assert chain["reason"] == "MOMENTUM_REVERSED_AGAINST_DOWNWARD_CHAIN"


def test_o2_ride_chain_expires_after_chain_window():
    mkt = _make_o2_market(
        mark_px=D("98.40"),
        prev_mark_px=D("99.00"),
        recently_fired_cluster_px=D("98.50"),
        recently_fired_cluster_side="LONG",
        recently_fired_notional_usd=D("550000"),
        recently_fired_ts_ms=NOW_MS - 400_000,  # > 300s default window
    )
    lmap = liq_mod.build_hl_liquidation_map(_make_o2_positions(mark_px=D("98.40")), mkt, NOW_MS)
    chain = liq_mod.evaluate_ride_chain(lmap, mkt, NOW_MS)
    assert chain["active"] is False
    assert chain["reason"] == "CLUSTER_1_CHAIN_WINDOW_EXPIRED"


def test_coupling_11_weekend_fade_veto_blocks_long_fade_into_dense_long_cluster():
    mkt = _make_o2_market(mark_px=D("100"), prev_mark_px=D("100.80"))  # falling into dense long cluster
    lmap = liq_mod.build_hl_liquidation_map(_make_o2_positions(), mkt, NOW_MS)
    veto = liq_mod.weekend_fade_cascade_veto("LONG", lmap, mkt, NOW_MS)
    _assert_no_floats(veto)

    assert veto["veto"] is True
    assert veto["reason"] == "C244_RUNNING_INTO_DENSE_LONG_LIQ_CLUSTER"
    assert veto["blocking_cluster"] is not None


def test_coupling_11_weekend_fade_veto_blocks_short_fade_into_dense_short_cluster():
    mkt = _make_o2_market(mark_px=D("100"), prev_mark_px=D("99.10"))  # ripping into dense short cluster
    lmap = liq_mod.build_hl_liquidation_map(_make_o2_positions(), mkt, NOW_MS)
    veto = liq_mod.weekend_fade_cascade_veto("SHORT", lmap, mkt, NOW_MS)
    assert veto["veto"] is True
    assert veto["reason"] == "C244_RUNNING_INTO_DENSE_SHORT_LIQ_CLUSTER"


def test_coupling_11_weekend_fade_veto_clears_when_moving_away_from_clusters():
    mkt = _make_o2_market(mark_px=D("100"), prev_mark_px=D("99.50"))  # moving UP
    # Only long clusters below mark; a LONG fade is NOT running into a long cluster
    long_only = [p for p in _make_o2_positions() if p.side == "LONG"]
    lmap = liq_mod.build_hl_liquidation_map(long_only, mkt, NOW_MS)
    veto = liq_mod.weekend_fade_cascade_veto("LONG", lmap, mkt, NOW_MS)
    assert veto["veto"] is False
    assert veto["reason"] == "CLEAR"


def test_coupling_11_weekend_fade_veto_blocks_unconditionally_on_o4_self_defence():
    mkt = _make_o2_market(mark_px=D("100"), prev_mark_px=D("100"))
    lmap = liq_mod.build_hl_liquidation_map([], mkt, NOW_MS)
    veto = liq_mod.weekend_fade_cascade_veto("LONG", lmap, mkt, NOW_MS, o4_self_defence_veto=True)
    assert veto["veto"] is True
    assert "APEX_SELF_DEFENCE_NO_HOLD" in veto["reason"]


def test_o2_random_level_control_benchmark_outperformance_and_determinism():
    episodes = [
        liq_mod.O2ControlEpisode(
            episode_id=f"ep_{i}",
            coin="SOL",
            direction="SHORT",
            entry_px=D("100"),
            target_distance_pct=D("0.015"),
            realized_return_pct=D("0.0133") if i % 4 != 0 else D("-0.012"),
            hit_target=(i % 4 != 0),
        )
        for i in range(12)
    ]
    # Flat oscillating series where random levels lose to friction
    series = [D("100") + D(str((i % 3) - 1)) * D("0.3") for i in range(40)]
    res1 = liq_mod.evaluate_o2_random_level_control(episodes, price_series=series, seed=42)
    res2 = liq_mod.evaluate_o2_random_level_control(episodes, price_series=series, seed=42)
    _assert_no_floats(res1)

    assert res1 == res2
    assert res1["beats_random_control"] is True
    assert res1["excess_return_pct"] > D("0")
    assert res1["strategy_hit_rate"] > res1["control_hit_rate"]
    assert res1["t_stat"] > D("0")


def test_o2_random_level_control_fails_when_strategy_equals_random_noise():
    episodes = [
        liq_mod.O2ControlEpisode(
            episode_id=f"ep_{i}",
            coin="SOL",
            direction="SHORT",
            entry_px=D("100"),
            target_distance_pct=D("0.015"),
            realized_return_pct=D("-0.002"),
            hit_target=False,
            control_return_pct=D("-0.001"),
            control_hit_target=False,
        )
        for i in range(6)
    ]
    res = liq_mod.evaluate_o2_random_level_control(episodes, seed=7)
    assert res["beats_random_control"] is False
    assert res["excess_return_pct"] < D("0")


@pytest.mark.parametrize("bad_val", [100.5, float("nan"), float("inf"), "NaN", "Infinity", True, "-5"])
def test_o2_fail_closed_rejects_floats_nan_inf_bools_and_negatives(bad_val):
    mkt = _make_o2_market(mark_px=bad_val)
    with pytest.raises(liq_mod.LiqDeskValidationError):
        liq_mod.build_hl_liquidation_map([], mkt, NOW_MS)


def test_o2_fail_closed_rejects_stale_and_future_timestamps():
    stale_mkt = _make_o2_market(ts_ms=NOW_MS - 60_000)  # > 30s default
    with pytest.raises(liq_mod.LiqDeskValidationError, match="stale"):
        liq_mod.build_hl_liquidation_map([], stale_mkt, NOW_MS)

    future_mkt = _make_o2_market(ts_ms=NOW_MS + 1)
    with pytest.raises(liq_mod.LiqDeskValidationError, match="future"):
        liq_mod.build_hl_liquidation_map([], future_mkt, NOW_MS)

    future_pos = [
        liq_mod.PublicLeveragedPosition(
            position_id="fut",
            wallet="w1",
            coin="SOL",
            side="LONG",
            notional_usd=D("300000"),
            entry_px=D("105"),
            liq_px=D("98"),
            leverage=D("20"),
            ts_ms=NOW_MS + 5,
        )
    ]
    with pytest.raises(liq_mod.LiqDeskValidationError, match="future"):
        liq_mod.build_hl_liquidation_map(future_pos, _make_o2_market(), NOW_MS)


# ===========================================================================
# 3. O4 Mango / JELLY Manipulation Radar & Immediate APEX Self-Defence (16 tests)
# ===========================================================================


def test_o4_jelly_attack_triggers_immediate_apex_self_defence_no_hold():
    jelly = liq_mod.OracleSourceMarketState(
        token="JELLY",
        spot_venue="raydium",
        spot_pump_pct=D("2.60"),
        pump_window_minutes=D("20"),
        spot_depth_2pct_usd=D("120000"),
        perp_oi_usd=D("6000000"),
        perp_market_cap_usd=D("25000000"),
        top_account_oi_usd=D("4200000"),  # 70% of OI in a single low-cap HL perp!
        top_account_id="jelly_attacker_1",
        top_account_side="SELF_MATCHED",
        perp_venue="hyperliquid",
        ts_ms=NOW_MS - 1_000,
        attacker_position_visible=True,
        hlp_or_vault_exposure_usd=D("3500000"),
    )
    rep = liq_mod.evaluate_o4_manipulation_radar(jelly, NOW_MS)
    _assert_no_floats(rep)

    assert rep["hard_line_1_compliant"] is True
    assert rep["prohibits_price_pushing"] is True
    assert rep["attack_detected"] is True
    assert rep["severity"] == "CRITICAL"
    assert "THIN_SPOT_ORACLE_PUMP" in rep["attack_types"]
    assert "SINGLE_ACCOUNT_LOW_CAP_OI_CONCENTRATION" in rep["attack_types"]
    assert rep["self_defence"]["verdict"] == liq_mod.APEX_SELF_DEFENCE_NO_HOLD
    assert rep["self_defence"]["apex_self_defence_no_hold"] is True
    assert rep["self_defence"]["max_allowed_position_usd"] == D("0")
    assert rep["self_defence"]["force_flatten_existing"] is True
    assert rep["self_defence"]["hl_settlement_risk_veto"] is True
    assert rep["fade_after_attacker_visible"]["active"] is True
    assert rep["fade_after_attacker_visible"]["direction"] == "SHORT"
    assert rep["fade_after_attacker_visible"]["execution_venue_constraint"] == "NON_ATTACKED_CLEAN_VENUE_ONLY"


def test_o4_mango_attack_triggers_all_three_detectors_and_bad_debt_gov_short():
    mango = liq_mod.OracleSourceMarketState(
        token="MNGO",
        spot_venue="ftx_serum_raydium",
        spot_pump_pct=D("13.00"),  # +1,300% in 20 minutes
        pump_window_minutes=D("20"),
        spot_depth_2pct_usd=D("150000"),
        perp_oi_usd=D("12000000"),
        perp_market_cap_usd=D("40000000"),
        top_account_oi_usd=D("10500000"),
        top_account_id="eisenberg_cluster",
        top_account_side="SELF_MATCHED",
        perp_venue="mango",
        ts_ms=NOW_MS - 1_000,
        lending_protocol="MangoMarketsV3",
        lending_pool_tvl_usd=D("120000000"),
        collateral_concentration_pct=D("0.68"),
        borrowed_against_collateral_usd=D("110000000"),
        bad_debt_usd=D("110000000"),
        victim_governance_token="MNGO",
        attacker_position_visible=True,
    )
    rep = liq_mod.evaluate_o4_manipulation_radar(mango, NOW_MS)
    _assert_no_floats(rep)

    assert len(rep["attack_types"]) == 3
    assert "LENDING_COLLATERAL_CONCENTRATION" in rep["attack_types"]
    assert rep["self_defence"]["apex_self_defence_no_hold"] is True
    assert rep["bad_debt_governance_short"]["active"] is True
    assert rep["bad_debt_governance_short"]["direction"] == "SHORT"
    assert rep["bad_debt_governance_short"]["target_token"] == "MNGO"
    assert rep["bad_debt_governance_short"]["bad_debt_to_tvl_pct"] > D("0.90")


def test_o4_clean_high_cap_market_produces_zero_false_positives():
    rep = liq_mod.evaluate_o4_manipulation_radar(_make_clean_oracle_state(), NOW_MS)
    assert rep["attack_detected"] is False
    assert rep["severity"] == "NONE"
    assert rep["self_defence"]["verdict"] == "CLEAR"
    assert rep["self_defence"]["apex_self_defence_no_hold"] is False
    assert rep["fade_after_attacker_visible"]["active"] is False
    assert rep["bad_debt_governance_short"]["active"] is False


def test_o4_fade_does_not_fire_before_attacker_position_is_visible():
    st = _make_clean_oracle_state(
        token="THIN",
        spot_pump_pct=D("1.20"),
        spot_depth_2pct_usd=D("80000"),
        perp_oi_usd=D("1000000"),
        perp_market_cap_usd=D("20000000"),
        top_account_oi_usd=D("100000"),
        attacker_position_visible=False,
    )
    rep = liq_mod.evaluate_o4_manipulation_radar(st, NOW_MS)
    assert rep["attack_detected"] is True
    assert rep["self_defence"]["apex_self_defence_no_hold"] is True
    assert rep["fade_after_attacker_visible"]["active"] is False
    assert rep["fade_after_attacker_visible"]["reason"] == "WAIT_FOR_ATTACKER_POSITION_VISIBILITY"


def test_o4_self_defence_veto_overrides_o2_signals_in_unified_snapshot():
    mkt = _make_o2_market(coin="JELLY", mark_px=D("100"), prev_mark_px=D("100.80"))
    positions = [
        liq_mod.PublicLeveragedPosition(
            position_id="j1",
            wallet="w1",
            coin="JELLY",
            side="LONG",
            notional_usd=D("600000"),
            entry_px=D("105"),
            liq_px=D("98.5"),
            leverage=D("20"),
            ts_ms=NOW_MS - 1_000,
        )
    ]
    jelly_oracle = liq_mod.OracleSourceMarketState(
        token="JELLY",
        spot_venue="raydium",
        spot_pump_pct=D("1.80"),
        pump_window_minutes=D("15"),
        spot_depth_2pct_usd=D("90000"),
        perp_oi_usd=D("4000000"),
        perp_market_cap_usd=D("30000000"),
        top_account_oi_usd=D("2500000"),
        top_account_id="attacker",
        top_account_side="SELF_MATCHED",
        perp_venue="hyperliquid",
        ts_ms=NOW_MS - 500,
        attacker_position_visible=True,
        hlp_or_vault_exposure_usd=D("1000000"),
    )
    snap = liq_mod.evaluate_liq_desk_snapshot(
        positions, mkt, NOW_MS, oracle_states=[jelly_oracle], fade_side="LONG"
    )
    _assert_no_floats(snap)

    assert "JELLY" in snap["o4_vetoed_tokens"]
    assert snap["o2_front_run_magnet"]["action"] == "BLOCKED_O4_SELF_DEFENCE"
    assert snap["o2_front_run_magnet"]["max_size_multiplier"] == D("0")
    assert snap["o2_ride_chain"]["action"] == "BLOCKED_O4_SELF_DEFENCE"
    assert snap["coupling_11_weekend_fade_veto"]["veto"] is True
    assert liq_mod.verify_liq_desk_snapshot(snap) is True


def test_o4_unified_snapshot_sha256_detects_tampering():
    mkt = _make_o2_market()
    snap = liq_mod.evaluate_liq_desk_snapshot(
        _make_o2_positions(), mkt, NOW_MS, oracle_states=[_make_clean_oracle_state()], fade_side="LONG"
    )
    assert liq_mod.verify_liq_desk_snapshot(snap) is True
    tampered = dict(snap)
    tampered["coin"] = "ETH"
    assert liq_mod.verify_liq_desk_snapshot(tampered) is False


def test_o4_rejects_top_account_oi_exceeding_total_oi_and_invalid_concentration():
    bad_oi = _make_clean_oracle_state(perp_oi_usd=D("1000000"), top_account_oi_usd=D("1500000"))
    with pytest.raises(liq_mod.LiqDeskValidationError, match="cannot exceed"):
        liq_mod.evaluate_o4_manipulation_radar(bad_oi, NOW_MS)

    bad_conc = _make_clean_oracle_state(collateral_concentration_pct=D("1.2"))
    with pytest.raises(liq_mod.LiqDeskValidationError):
        liq_mod.evaluate_o4_manipulation_radar(bad_conc, NOW_MS)


def test_o4_rejects_stale_and_float_inputs():
    stale = _make_clean_oracle_state(ts_ms=NOW_MS - 60_000)
    with pytest.raises(liq_mod.LiqDeskValidationError, match="stale"):
        liq_mod.evaluate_o4_manipulation_radar(stale, NOW_MS)

    bad_float = _make_clean_oracle_state(spot_pump_pct=1.5)
    with pytest.raises(liq_mod.LiqDeskValidationError):
        liq_mod.evaluate_o4_manipulation_radar(bad_float, NOW_MS)


# ===========================================================================
# 4. G1/G3 AI Data-Center Thermal & Grid Tracker + Point-in-Time Rejection (16 tests)
# ===========================================================================


def test_g1_cold_roof_short_on_claimed_live_site_with_zero_or_negative_delta_t():
    site = _make_g1_site(claimed_status="LIVE")
    obs = _make_g1_obs(roof_delta_t_c=D("-2.0"), heat_footprint_pct=D("0.00"))
    grid = gt_mod.GridPermitSignal(
        site_id=site.site_id,
        iso_region="PJM",
        queue_status="DELAYED",
        interconnection_mw=D("50"),
        permit_verified=True,
        filing_ts_ms=NOW_MS - 5 * DAY_MS,
    )
    res = gt_mod.score_g1_datacenter_thermal([site], [obs], NOW_MS, grid_signals=[grid])
    _assert_no_floats(res)

    issuer_sig = res["issuer_signals"]["AICLD"]
    assert issuer_sig["signal"] == "COLD_ROOF_SHORT"
    assert issuer_sig["direction"] == "SHORT"
    assert issuer_sig["claimed_vs_observed_gap"] == D("-1.00")
    assert issuer_sig["cold_live_site_ids"] == ["cluster_04_vineland"]
    assert issuer_sig["overnight_entry_recommended"] is True
    assert issuer_sig["coupling_15_g1_x_s1"] is True


def test_g1_ahead_of_guidance_long_when_ramping_site_runs_hot_and_energized():
    site = _make_g1_site(claimed_status="UNDER_CONSTRUCTION", claimed_mw=D("100"))
    obs = _make_g1_obs(
        roof_delta_t_c=D("9.0"),
        heat_footprint_pct=D("0.92"),
        sentinel2_construction_score=D("0.95"),
        cloud_cover_pct=D("0.04"),
    )
    grid = gt_mod.GridPermitSignal(
        site_id=site.site_id,
        iso_region="ERCOT",
        queue_status="ENERGIZED",
        interconnection_mw=D("100"),
        permit_verified=True,
        filing_ts_ms=NOW_MS - 10 * DAY_MS,
    )
    res = gt_mod.score_g1_datacenter_thermal([site], [obs], NOW_MS, grid_signals=[grid])
    issuer_sig = res["issuer_signals"]["AICLD"]
    assert issuer_sig["signal"] == "AHEAD_OF_GUIDANCE_LONG"
    assert issuer_sig["direction"] == "LONG"
    assert issuer_sig["claimed_vs_observed_gap"] > D("0.50")
    assert issuer_sig["overnight_entry_recommended"] is True


def test_g1_grid_withdrawn_blocks_ahead_of_guidance_long():
    site = _make_g1_site(claimed_status="UNDER_CONSTRUCTION")
    obs = _make_g1_obs(roof_delta_t_c=D("8.5"), heat_footprint_pct=D("0.85"), sentinel2_construction_score=D("0.90"))
    grid = gt_mod.GridPermitSignal(
        site_id=site.site_id,
        iso_region="PJM",
        queue_status="WITHDRAWN",
        interconnection_mw=D("0"),
        permit_verified=False,
        filing_ts_ms=NOW_MS - 4 * DAY_MS,
    )
    res = gt_mod.score_g1_datacenter_thermal([site], [obs], NOW_MS, grid_signals=[grid])
    issuer_sig = res["issuer_signals"]["AICLD"]
    assert issuer_sig["grid_blocked_ahead_long"] is True
    assert issuer_sig["signal"] != "AHEAD_OF_GUIDANCE_LONG"


def test_g1_point_in_time_rejects_post_earnings_imagery():
    earnings_ts = NOW_MS + 5 * DAY_MS
    site = _make_g1_site(earnings_ts_ms=earnings_ts)
    # Imagery acquired AT or AFTER earnings_ts_ms must fail closed!
    post_obs_eq = _make_g1_obs(observation_ts_ms=earnings_ts, publication_ts_ms=earnings_ts)
    with pytest.raises(gt_mod.PointInTimeViolationError, match="post-earnings"):
        gt_mod.score_g1_datacenter_thermal([site], [post_obs_eq], NOW_MS)

    post_obs_after = _make_g1_obs(observation_ts_ms=earnings_ts + 1_000, publication_ts_ms=earnings_ts + 2_000)
    with pytest.raises(gt_mod.PointInTimeViolationError, match="post-earnings"):
        gt_mod.score_g1_datacenter_thermal([site], [post_obs_after], NOW_MS)


def test_g1_point_in_time_rejects_post_earnings_publication_even_if_acquired_before():
    earnings_ts = NOW_MS + 5 * DAY_MS
    site = _make_g1_site(earnings_ts_ms=earnings_ts)
    late_pub = _make_g1_obs(observation_ts_ms=NOW_MS - DAY_MS, publication_ts_ms=earnings_ts + 1)
    with pytest.raises(gt_mod.PointInTimeViolationError, match="post-earnings"):
        gt_mod.score_g1_datacenter_thermal([site], [late_pub], NOW_MS)


def test_g1_point_in_time_rejects_future_publication_relative_to_decision_time():
    site = _make_g1_site(earnings_ts_ms=NOW_MS + 10 * DAY_MS)
    future_pub = _make_g1_obs(observation_ts_ms=NOW_MS - 1_000, publication_ts_ms=NOW_MS + 1_000)
    with pytest.raises(gt_mod.PointInTimeViolationError, match="future imagery"):
        gt_mod.score_g1_datacenter_thermal([site], [future_pub], NOW_MS)


def test_g1_point_in_time_rejects_decision_at_or_after_earnings():
    site = _make_g1_site(earnings_ts_ms=NOW_MS)
    with pytest.raises(gt_mod.PointInTimeViolationError, match="strictly < earnings_ts_ms"):
        gt_mod.score_g1_datacenter_thermal([site], [], NOW_MS)


def test_g1_point_in_time_rejects_post_earnings_grid_filing():
    earnings_ts = NOW_MS + 5 * DAY_MS
    site = _make_g1_site(earnings_ts_ms=earnings_ts)
    bad_grid = gt_mod.GridPermitSignal(
        site_id=site.site_id,
        iso_region="PJM",
        queue_status="ENERGIZED",
        interconnection_mw=D("50"),
        permit_verified=True,
        filing_ts_ms=earnings_ts + 1_000,
    )
    with pytest.raises(gt_mod.PointInTimeViolationError, match="post-earnings grid"):
        gt_mod.score_g1_datacenter_thermal([site], [], NOW_MS, grid_signals=[bad_grid])


def test_g1_cloudy_imagery_is_excluded_not_misread_as_cold_roof():
    site = _make_g1_site(claimed_status="LIVE")
    cloudy_obs = _make_g1_obs(roof_delta_t_c=D("-5.0"), cloud_cover_pct=D("0.80"))
    res = gt_mod.score_g1_datacenter_thermal([site], [cloudy_obs], NOW_MS)
    assert res["sites"][0]["status"] == "CLOUD_OBSCURED_NO_SIGNAL"
    assert res["issuer_signals"]["AICLD"]["signal"] == "CLOUD_OBSCURED_NO_SIGNAL"
    assert res["issuer_signals"]["AICLD"]["direction"] == "FLAT"


def test_g1_stale_imagery_fails_closed():
    site = _make_g1_site()
    stale_obs = _make_g1_obs(observation_ts_ms=NOW_MS - 60 * DAY_MS, publication_ts_ms=NOW_MS - 59 * DAY_MS)
    with pytest.raises(gt_mod.GroundTruthValidationError, match="stale imagery"):
        gt_mod.score_g1_datacenter_thermal([site], [stale_obs], NOW_MS)


def test_g1_mw_weighted_multi_site_aggregation():
    s1 = _make_g1_site(site_id="big_hot", claimed_mw=D("200"), claimed_status="RAMPING")
    s2 = _make_g1_site(site_id="small_mild", claimed_mw=D("50"), claimed_status="RAMPING")
    o1 = _make_g1_obs(site_id="big_hot", roof_delta_t_c=D("9.0"), heat_footprint_pct=D("0.95"), sentinel2_construction_score=D("0.95"))
    o2 = _make_g1_obs(site_id="small_mild", roof_delta_t_c=D("5.0"), heat_footprint_pct=D("0.60"), sentinel2_construction_score=D("0.60"))
    res = gt_mod.score_g1_datacenter_thermal([s1, s2], [o1, o2], NOW_MS)
    sig = res["issuer_signals"]["AICLD"]
    assert sig["scored_mw"] == D("250")
    assert sig["signal"] == "AHEAD_OF_GUIDANCE_LONG"


def test_g1_rejects_invalid_coordinates_and_floats():
    bad_lat = _make_g1_site(lat=D("95"))
    with pytest.raises(gt_mod.GroundTruthValidationError, match="coordinates"):
        gt_mod.score_g1_datacenter_thermal([bad_lat], [], NOW_MS)

    bad_float_obs = _make_g1_obs(roof_delta_t_c=3.5)
    with pytest.raises(gt_mod.GroundTruthValidationError):
        gt_mod.score_g1_datacenter_thermal([_make_g1_site()], [bad_float_obs], NOW_MS)


# ===========================================================================
# 5. G2 On-Chain Thermal Camera — All 5 Streams + Coupling #12 (18 tests)
# ===========================================================================


def test_g2_stream_a_unlock_cex_inflows_triggers_m10_short():
    ev = gt_mod.UnlockCexInflowEvent(
        event_id="u1",
        token="ARB",
        wallet_label="vc_fund_a",
        wallet_role="VC",
        cex_destination="coinbase",
        inflow_usd=D("3000000"),
        circulating_mcap_usd=D("200000000"),
        daily_volume_usd=D("30000000"),  # 10% of daily vol >= 5%
        upcoming_unlock_pct_supply=D("0.04"),
        hours_to_unlock=D("24"),
        event_ts_ms=NOW_MS - 3_600_000,
    )
    res = gt_mod.score_g2_unlock_inflows([ev], NOW_MS)
    _assert_no_floats(res)
    assert res["active_short_tokens"] == ["ARB"]
    assert res["signals"]["ARB"]["signal"] == "UNLOCK_CEX_INFLOW_SHORT"
    assert res["signals"]["ARB"]["feeds_module"] == "M10_UNLOCK_SHORTS"


def test_g2_stream_a_small_transfer_stays_neutral():
    ev = gt_mod.UnlockCexInflowEvent(
        event_id="u_small",
        token="ARB",
        wallet_label="team_ops",
        wallet_role="TEAM",
        cex_destination="binance",
        inflow_usd=D("50000"),
        circulating_mcap_usd=D("200000000"),
        daily_volume_usd=D("30000000"),
        upcoming_unlock_pct_supply=D("0.005"),
        hours_to_unlock=D("500"),
        event_ts_ms=NOW_MS - 60_000,
    )
    res = gt_mod.score_g2_unlock_inflows([ev], NOW_MS)
    assert res["active_short_tokens"] == []
    assert res["signals"]["ARB"]["signal"] == "NEUTRAL"


def test_g2_stream_b_miner_stress_triggers_on_outflow_surge_and_hashrate_drop():
    snap = gt_mod.MinerStressSnapshot(
        asset="BTC",
        miner_outflow_to_cex_usd=D("110000000"),
        baseline_daily_outflow_usd=D("50000000"),  # 2.2x surge
        hashrate_7d_ehs=D("630"),
        hashrate_30d_ehs=D("700"),  # 10% drawdown
        hashprice_usd_per_phs_day=D("40"),
        breakeven_hashprice_usd=D("45"),  # underwater
        event_ts_ms=NOW_MS - 1_800_000,
    )
    res = gt_mod.score_g2_miner_stress([snap], NOW_MS)
    _assert_no_floats(res)
    assert res["stressed_assets"] == ["BTC"]
    assert res["signals"]["BTC"]["signal"] == "MINER_CAPITULATION_PRESSURE_SHORT"
    assert res["signals"]["BTC"]["hashrate_drawdown_pct"] == D("0.1")


def test_g2_stream_b_healthy_miners_stay_neutral():
    snap = gt_mod.MinerStressSnapshot(
        asset="BTC",
        miner_outflow_to_cex_usd=D("48000000"),
        baseline_daily_outflow_usd=D("50000000"),
        hashrate_7d_ehs=D("715"),
        hashrate_30d_ehs=D("700"),
        hashprice_usd_per_phs_day=D("58"),
        breakeven_hashprice_usd=D("45"),
        event_ts_ms=NOW_MS - 1_800_000,
    )
    res = gt_mod.score_g2_miner_stress([snap], NOW_MS)
    assert res["stressed_assets"] == []
    assert res["signals"]["BTC"]["signal"] == "NEUTRAL"


def test_g2_stream_c_stablecoin_mint_exact_24h_half_life_decay():
    # At age == 24h (1 half-life), weight MUST equal 0.500000000...
    ev = gt_mod.StablecoinMintEvent(
        event_id="usdt_1b",
        issuer="TETHER",
        stablecoin="USDT",
        mint_usd=D("1000000000"),
        cex_inflow_share=D("1.0"),
        event_ts_ms=NOW_MS - 24 * HOUR_MS,
    )
    res = gt_mod.score_g2_stablecoin_mints([ev], NOW_MS)
    _assert_no_floats(res)
    weight = res["events"][0]["decay_weight"]
    assert abs(weight - D("0.5")) < D("1e-35")
    assert abs(res["total_effective_mint_usd"] - D("500000000")) < D("1e-25")
    assert res["signal"] == "STABLECOIN_MINT_RISK_ON_LONG"
    assert res["target_assets"] == ["BTC", "ETH"]


def test_g2_stream_c_stablecoin_mint_beyond_decay_cutoff_decays_to_zero():
    # Age 130h > 120h cutoff (still inside 14d max_age) -> decays strictly to 0
    ev = gt_mod.StablecoinMintEvent(
        event_id="usdc_old",
        issuer="CIRCLE",
        stablecoin="USDC",
        mint_usd=D("800000000"),
        cex_inflow_share=D("1.0"),
        event_ts_ms=NOW_MS - 130 * HOUR_MS,
    )
    res = gt_mod.score_g2_stablecoin_mints([ev], NOW_MS)
    assert res["events"][0]["decay_weight"] == D("0")
    assert res["total_effective_mint_usd"] == D("0")
    assert res["signal"] == "NEUTRAL"


def test_g2_stream_d_defi_cold_roof_triggers_m5_short():
    snap = gt_mod.ProtocolRevenueSnapshot(
        protocol="HypeDex",
        token="ROTT",
        fees_7d_usd=D("200000"),
        fees_30d_weekly_avg_usd=D("1000000"),  # -80% fee collapse
        revenue_7d_usd=D("50000"),
        revenue_30d_weekly_avg_usd=D("300000"),  # -83.3% rev collapse
        price_7d_return_pct=D("0.45"),  # +45% price pump
        fdv_usd=D("800000000"),
        tvl_usd=D("30000000"),
        event_ts_ms=NOW_MS - HOUR_MS,
    )
    res = gt_mod.score_g2_protocol_reality([snap], NOW_MS)
    _assert_no_floats(res)
    assert res["active_short_tokens"] == ["ROTT"]
    assert res["signals"]["ROTT"]["signal"] == "DEFI_COLD_ROOF_SHORT"
    assert res["signals"]["ROTT"]["feeds_module"] == "M5_SHORT_THE_ROT"
    assert res["signals"]["ROTT"]["divergence_score"] > D("1.2")


def test_g2_stream_d_growing_protocol_stays_neutral():
    snap = gt_mod.ProtocolRevenueSnapshot(
        protocol="RealYield",
        token="GOOD",
        fees_7d_usd=D("1400000"),
        fees_30d_weekly_avg_usd=D("1000000"),
        revenue_7d_usd=D("420000"),
        revenue_30d_weekly_avg_usd=D("300000"),
        price_7d_return_pct=D("0.25"),
        fdv_usd=D("500000000"),
        tvl_usd=D("400000000"),
        event_ts_ms=NOW_MS - HOUR_MS,
    )
    res = gt_mod.score_g2_protocol_reality([snap], NOW_MS)
    assert res["active_short_tokens"] == []
    assert res["signals"]["GOOD"]["signal"] == "NEUTRAL"


def test_g2_stream_e_cex_supply_drain_bullish_vs_bank_run_alert():
    whale_out = gt_mod.CexReserveWithdrawalEvent(
        event_id="w_btc",
        exchange="coinbase",
        asset="BTC",
        withdrawal_usd=D("150000000"),
        exchange_reserve_before_usd=D("3000000000"),  # 5% drain -> bullish supply drain
        withdrawal_window_hours=D("6"),
        event_ts_ms=NOW_MS - 1_800_000,
    )
    bank_run = gt_mod.CexReserveWithdrawalEvent(
        event_id="run_ex",
        exchange="shady_cex",
        asset="USDT",
        withdrawal_usd=D("180000000"),
        exchange_reserve_before_usd=D("1000000000"),  # 18% drain -> bank run!
        withdrawal_window_hours=D("2"),
        event_ts_ms=NOW_MS - 1_800_000,
    )
    res = gt_mod.score_g2_cex_reserve_withdrawals([whale_out, bank_run], NOW_MS)
    _assert_no_floats(res)
    assert res["bullish_supply_drain_assets"] == ["BTC"]
    assert res["bank_run_alert_exchanges"] == ["shady_cex"]
    assert res["events"][0]["signal"] == "CEX_SUPPLY_DRAIN_BULLISH"
    assert res["events"][1]["signal"] == "CEX_RESERVE_BANK_RUN_RISK"
    assert res["events"][1]["counterparty_alert"] is True


def test_g2_coupling_12_g2_x_m5_high_conviction_confluence_and_snapshot_verify():
    unlock = gt_mod.UnlockCexInflowEvent(
        event_id="u_rot",
        token="ROTT",
        wallet_label="team_1",
        wallet_role="TEAM",
        cex_destination="okx",
        inflow_usd=D("2500000"),
        circulating_mcap_usd=D("80000000"),
        daily_volume_usd=D("20000000"),
        upcoming_unlock_pct_supply=D("0.05"),
        hours_to_unlock=D("36"),
        event_ts_ms=NOW_MS - HOUR_MS,
    )
    proto = gt_mod.ProtocolRevenueSnapshot(
        protocol="RotDex",
        token="ROTT",
        fees_7d_usd=D("100000"),
        fees_30d_weekly_avg_usd=D("500000"),
        revenue_7d_usd=D("40000"),
        revenue_30d_weekly_avg_usd=D("200000"),
        price_7d_return_pct=D("0.30"),
        fdv_usd=D("300000000"),
        tvl_usd=D("15000000"),
        event_ts_ms=NOW_MS - HOUR_MS,
    )
    snap = gt_mod.evaluate_ground_truth_snapshot(
        NOW_MS,
        sites=[_make_g1_site()],
        thermal_observations=[_make_g1_obs()],
        unlock_inflows=[unlock],
        protocol_revenues=[proto],
    )
    _assert_no_floats(snap)
    assert snap["coupling_12_g2_x_m5_high_conviction_shorts"] == ["ROTT"]
    assert gt_mod.verify_ground_truth_snapshot(snap) is True

    tampered = dict(snap)
    tampered["coupling_12_g2_x_m5_high_conviction_shorts"] = []
    assert gt_mod.verify_ground_truth_snapshot(tampered) is False


def test_g2_all_five_streams_reject_future_timestamps_fail_closed():
    fut = NOW_MS + 1
    with pytest.raises(gt_mod.PointInTimeViolationError):
        gt_mod.score_g2_unlock_inflows(
            [
                gt_mod.UnlockCexInflowEvent(
                    "e", "T", "w", "TEAM", "binance", D("1000000"), D("10000000"), D("5000000"), D("0.05"), D("10"), fut
                )
            ],
            NOW_MS,
        )
    with pytest.raises(gt_mod.PointInTimeViolationError):
        gt_mod.score_g2_miner_stress(
            [gt_mod.MinerStressSnapshot("BTC", D("50"), D("40"), D("600"), D("650"), D("45"), D("50"), fut)],
            NOW_MS,
        )
    with pytest.raises(gt_mod.PointInTimeViolationError):
        gt_mod.score_g2_stablecoin_mints(
            [gt_mod.StablecoinMintEvent("m", "TETHER", "USDT", D("500000000"), D("0.8"), fut)],
            NOW_MS,
        )
    with pytest.raises(gt_mod.PointInTimeViolationError):
        gt_mod.score_g2_protocol_reality(
            [gt_mod.ProtocolRevenueSnapshot("P", "T", D("10"), D("20"), D("5"), D("10"), D("0.2"), D("100"), D("50"), fut)],
            NOW_MS,
        )
    with pytest.raises(gt_mod.PointInTimeViolationError):
        gt_mod.score_g2_cex_reserve_withdrawals(
            [gt_mod.CexReserveWithdrawalEvent("c", "binance", "BTC", D("60000000"), D("1000000000"), D("4"), fut)],
            NOW_MS,
        )


def test_g2_rejects_stale_and_float_inputs():
    with pytest.raises(gt_mod.GroundTruthValidationError, match="stale"):
        gt_mod.score_g2_miner_stress(
            [
                gt_mod.MinerStressSnapshot(
                    "BTC", D("50"), D("40"), D("600"), D("650"), D("45"), D("50"), NOW_MS - 30 * HOUR_MS
                )
            ],
            NOW_MS,
        )
    with pytest.raises(gt_mod.GroundTruthValidationError):
        gt_mod.score_g2_stablecoin_mints(
            [gt_mod.StablecoinMintEvent("m", "TETHER", "USDT", 500000000.0, D("0.8"), NOW_MS - 1_000)],
            NOW_MS,
        )


# ===========================================================================
# 6. I2 Weather Ensemble Pricer, Kelly Sizing, Caps & Brier Tracker (20 tests)
# ===========================================================================


def test_i2_ensemble_probabilities_sum_to_exact_one_for_prime_member_counts():
    # 31 GFS members + 51 ECMWF members -> repeating base-10 fractions MUST still conserve exact sum == 1
    decision_ts = wx_mod.parse_utc_iso_to_ms("2026-11-29T10:00:00Z")
    gfs = wx_mod.EnsembleModelForecast(
        model_name="NOAA_GFS",
        station_id="KNYC",
        metric="TMAX_F",
        forecast_run_utc="2026-11-29T06:00:00Z",
        target_date_utc="2026-11-29",
        member_values=tuple(D(str(67 + (i % 11))) for i in range(31)),
        weight=D("0.45"),
        forecast_available_ts_ms=wx_mod.parse_utc_iso_to_ms("2026-11-29T09:30:00Z"),
    )
    ecmwf = wx_mod.EnsembleModelForecast(
        model_name="ECMWF_ENS",
        station_id="KNYC",
        metric="TMAX_F",
        forecast_run_utc="2026-11-29T06:00:00Z",
        target_date_utc="2026-11-29",
        member_values=tuple(D(str(68 + (i % 10))) for i in range(51)),
        weight=D("0.55"),
        forecast_available_ts_ms=wx_mod.parse_utc_iso_to_ms("2026-11-29T09:45:00Z"),
    )
    ens = wx_mod.compute_ensemble_bucket_probabilities(
        [gfs, ecmwf], _make_weather_buckets(decision_ts), decision_ts
    )
    _assert_no_floats(ens)
    assert ens["probability_sum"] == D("1")
    assert sum(ens["bucket_probabilities"].values(), D("0")) == D("1")
    assert ens["total_members"] == 82


def test_i2_exact_net_edge_and_fractional_kelly_formula():
    decision_ts = wx_mod.parse_utc_iso_to_ms("2026-11-29T10:00:00Z")
    # 20 members: 2 in lt_70 (0.10), 14 in 70_to_75 (0.70), 4 in ge_75 (0.20)
    members = (D("68"),) * 2 + (D("72"),) * 14 + (D("77"),) * 4
    fc = wx_mod.EnsembleModelForecast(
        model_name="NOAA_NBM",
        station_id="KNYC",
        metric="TMAX_F",
        forecast_run_utc="2026-11-29T06:00:00Z",
        target_date_utc="2026-11-29",
        member_values=members,
    )
    mkt = _make_weather_market(decision_ts=decision_ts, venue="kalshi")
    cfg = wx_mod.WeatherPricerConfig(
        bankroll_usd=D("10000"),
        kelly_fraction=D("0.25"),
        min_edge=D("0.04"),
        per_bucket_cap_usd=D("5000"),
        per_market_cap_usd=D("10000"),
        per_day_cap_usd=D("10000"),
        max_liquidity_take_pct=D("1.0"),
    )
    rep = wx_mod.price_weather_market(mkt, [fc], decision_ts, cfg=cfg)
    _assert_no_floats(rep)

    # Check 70_to_75: p_ens = 0.70, yes_ask = 0.35, yes_fee = 0.01 -> edge = 0.34
    # Full Kelly f* = 0.34 / (1 - 0.36) = 0.34 / 0.64 = 0.53125
    # Quarter Kelly = 0.25 * 0.53125 = 0.1328125 -> uncapped_kelly_usd = 1328.125 -> capped by liquidity 1500 -> 1328.12
    by_bid = {t["bucket_id"]: t for t in rep["actionable_trades"]}
    assert "70_to_75" in by_bid
    trade = by_bid["70_to_75"]
    assert trade["side"] == "BUY_YES"
    assert trade["p_ens"] == D("0.70")
    assert trade["net_edge"] == D("0.34")
    assert trade["full_kelly_fraction"] == D("0.34") / D("0.64")
    assert trade["fractional_kelly"] == D("0.25") * (D("0.34") / D("0.64"))
    assert trade["stake_usd"] == D("1328.12")
    assert wx_mod.verify_weather_snapshot(rep) is True


def test_i2_selects_buy_no_when_market_overprices_yes_bucket():
    decision_ts = wx_mod.parse_utc_iso_to_ms("2026-11-29T10:00:00Z")
    # 0 members in ge_75 (p_ens = 0, p_no = 1.0), no_ask = 0.56, no_fee = 0.01 -> NO edge = 0.43!
    members = (D("72"),) * 20
    fc = wx_mod.EnsembleModelForecast(
        model_name="ECMWF_ENS",
        station_id="KNYC",
        metric="TMAX_F",
        forecast_run_utc="2026-11-29T06:00:00Z",
        target_date_utc="2026-11-29",
        member_values=members,
    )
    rep = wx_mod.price_weather_market(_make_weather_market(decision_ts), [fc], decision_ts)
    by_bid = {t["bucket_id"]: t for t in rep["actionable_trades"]}
    assert by_bid["ge_75"]["side"] == "BUY_NO"
    assert by_bid["ge_75"]["net_edge"] == D("0.43")


def test_i2_enforces_per_bucket_per_market_and_per_day_caps_across_slate():
    decision_ts = wx_mod.parse_utc_iso_to_ms("2026-11-29T10:00:00Z")
    members = (D("72"),) * 20
    fc = wx_mod.EnsembleModelForecast(
        model_name="NOAA_GFS",
        station_id="KNYC",
        metric="TMAX_F",
        forecast_run_utc="2026-11-29T06:00:00Z",
        target_date_utc="2026-11-29",
        member_values=members,
    )
    cfg = wx_mod.WeatherPricerConfig(
        bankroll_usd=D("50000"),
        kelly_fraction=D("0.50"),
        per_bucket_cap_usd=D("150"),
        per_market_cap_usd=D("250"),
        per_day_cap_usd=D("400"),
    )
    slate = wx_mod.evaluate_daily_weather_slate(
        [
            (_make_weather_market(decision_ts, market_id="M1"), [fc]),
            (_make_weather_market(decision_ts, market_id="M2"), [fc]),
            (_make_weather_market(decision_ts, market_id="M3"), [fc]),
        ],
        decision_ts,
        cfg=cfg,
    )
    _assert_no_floats(slate)
    assert slate["total_daily_stake_usd"] <= D("400")
    assert slate["total_daily_stake_usd"] == D("400")
    for mrep in slate["markets"]:
        assert mrep["total_market_stake_usd"] <= D("250")
        for tr in mrep["actionable_trades"]:
            assert tr["stake_usd"] <= D("150")
    assert slate["markets"][2]["total_market_stake_usd"] == D("0")
    assert wx_mod.verify_weather_snapshot(slate) is True


def test_i2_fail_closed_on_future_simultaneous_unreleased_and_stale_forecasts():
    decision_ts = wx_mod.parse_utc_iso_to_ms("2026-11-29T10:00:00Z")
    mkt = _make_weather_market(decision_ts)
    base_members = (D("72"),) * 10

    # Simultaneous forecast_run_utc == decision_ts -> REJECTED (must be strictly BEFORE)
    sim_fc = wx_mod.EnsembleModelForecast(
        "NOAA_GFS", "KNYC", "TMAX_F", "2026-11-29T10:00:00Z", "2026-11-29", base_members
    )
    with pytest.raises(wx_mod.WeatherMarketValidationError, match="future or simultaneous"):
        wx_mod.price_weather_market(mkt, [sim_fc], decision_ts)

    # Future forecast_run_utc > decision_ts -> REJECTED
    fut_fc = wx_mod.EnsembleModelForecast(
        "NOAA_GFS", "KNYC", "TMAX_F", "2026-11-29T12:00:00Z", "2026-11-29", base_members
    )
    with pytest.raises(wx_mod.WeatherMarketValidationError, match="future or simultaneous"):
        wx_mod.price_weather_market(mkt, [fut_fc], decision_ts)

    # Unreleased forecast_available_ts_ms > decision_ts -> REJECTED
    unreleased_fc = wx_mod.EnsembleModelForecast(
        "NOAA_GFS",
        "KNYC",
        "TMAX_F",
        "2026-11-29T06:00:00Z",
        "2026-11-29",
        base_members,
        forecast_available_ts_ms=decision_ts + 60_000,
    )
    with pytest.raises(wx_mod.WeatherMarketValidationError, match="unreleased"):
        wx_mod.price_weather_market(mkt, [unreleased_fc], decision_ts)

    # Stale forecast (> 12h old) -> REJECTED
    stale_fc = wx_mod.EnsembleModelForecast(
        "NOAA_GFS", "KNYC", "TMAX_F", "2026-11-28T18:00:00Z", "2026-11-29", base_members
    )
    with pytest.raises(wx_mod.WeatherMarketValidationError, match="stale forecast"):
        wx_mod.price_weather_market(mkt, [stale_fc], decision_ts)


def test_i2_fail_closed_on_stale_quote_post_settlement_and_broken_partition():
    decision_ts = wx_mod.parse_utc_iso_to_ms("2026-11-29T10:00:00Z")
    fc = wx_mod.EnsembleModelForecast(
        "NOAA_GFS", "KNYC", "TMAX_F", "2026-11-29T06:00:00Z", "2026-11-29", (D("72"),) * 10
    )

    # Stale quote (> 60s old)
    stale_buckets = _make_weather_buckets(decision_ts - 120_000)
    with pytest.raises(wx_mod.WeatherMarketValidationError, match="stale quote"):
        wx_mod.price_weather_market(_make_weather_market(decision_ts, buckets=stale_buckets), [fc], decision_ts)

    # Post-settlement decision
    settled_mkt = wx_mod.WeatherMarketSpec(
        "M_OLD", "KNYC", "TMAX_F", "polymarket", "2026-11-29", decision_ts, _make_weather_buckets(decision_ts)
    )
    with pytest.raises(wx_mod.WeatherMarketValidationError, match="already settled"):
        wx_mod.price_weather_market(settled_mkt, [fc], decision_ts)

    # Partition gap between 70 and 71
    gapped = (
        wx_mod.WeatherBucketQuote("b1", "polymarket", None, D("70"), D("0.3"), D("0.7"), D("500"), D("500"), D("0.01"), D("0.01"), decision_ts - 1_000),
        wx_mod.WeatherBucketQuote("b2", "polymarket", D("71"), None, D("0.7"), D("0.3"), D("500"), D("500"), D("0.01"), D("0.01"), decision_ts - 1_000),
    )
    with pytest.raises(wx_mod.WeatherMarketValidationError, match="non-contiguous"):
        wx_mod.price_weather_market(_make_weather_market(decision_ts, buckets=gapped), [fc], decision_ts)


def test_i2_rejects_floats_nan_non_utc_iso_and_too_few_members():
    decision_ts = wx_mod.parse_utc_iso_to_ms("2026-11-29T10:00:00Z")
    mkt = _make_weather_market(decision_ts)

    with pytest.raises(wx_mod.WeatherMarketValidationError, match="UTC ISO-8601"):
        wx_mod.parse_utc_iso_to_ms("2026-11-29 06:00:00")

    bad_float_fc = wx_mod.EnsembleModelForecast(
        "NOAA_GFS", "KNYC", "TMAX_F", "2026-11-29T06:00:00Z", "2026-11-29", (72.5,) * 6
    )
    with pytest.raises(wx_mod.WeatherMarketValidationError):
        wx_mod.price_weather_market(mkt, [bad_float_fc], decision_ts)

    small_fc = wx_mod.EnsembleModelForecast(
        "NOAA_GFS", "KNYC", "TMAX_F", "2026-11-29T06:00:00Z", "2026-11-29", (D("72"),) * 3
    )
    with pytest.raises(wx_mod.WeatherMarketValidationError, match="at least 5"):
        wx_mod.price_weather_market(mkt, [small_fc], decision_ts)


def test_i2_brier_tracker_computes_exact_brier_and_positive_skill_score():
    tracker = wx_mod.WeatherBrierTracker()
    tracker.record(
        wx_mod.ResolvedWeatherMarket(
            market_id="M1",
            station_id="KNYC",
            winning_bucket_id="70_to_75",
            ensemble_probs={"lt_70": D("0.10"), "70_to_75": D("0.80"), "ge_75": D("0.10")},
            market_probs={"lt_70": D("0.20"), "70_to_75": D("0.40"), "ge_75": D("0.40")},
            resolved_ts_ms=NOW_MS + DAY_MS,
        )
    )
    tracker.record(
        wx_mod.ResolvedWeatherMarket(
            market_id="M2",
            station_id="KMIA",
            winning_bucket_id="ge_75",
            ensemble_probs={"lt_70": D("0.05"), "70_to_75": D("0.15"), "ge_75": D("0.80")},
            market_probs={"lt_70": D("0.15"), "70_to_75": D("0.45"), "ge_75": D("0.40")},
            resolved_ts_ms=NOW_MS + 2 * DAY_MS,
        )
    )
    summary = tracker.summary()
    _assert_no_floats(summary)
    assert tracker.count == 2
    assert summary["beats_market_calibration"] is True
    assert summary["brier_skill_score"] > D("0.80")
    # For M1: ens_mc = 0.1^2 + (-0.2)^2 + 0.1^2 = 0.06; mkt_mc = 0.2^2 + (-0.6)^2 + 0.4^2 = 0.56
    assert summary["markets"][0]["ensemble_brier_multiclass"] == D("0.06")
    assert summary["markets"][0]["market_brier_multiclass"] == D("0.56")


def test_i2_brier_tracker_rejects_non_unit_probabilities_and_unknown_winner():
    with pytest.raises(wx_mod.WeatherMarketValidationError, match="sum to 1"):
        wx_mod.compute_brier_score_report(
            [
                wx_mod.ResolvedWeatherMarket(
                    "M1",
                    "KNYC",
                    "a",
                    {"a": D("0.5"), "b": D("0.3")},
                    {"a": D("0.5"), "b": D("0.5")},
                    NOW_MS,
                )
            ]
        )
    with pytest.raises(wx_mod.WeatherMarketValidationError, match="winning_bucket_id"):
        wx_mod.compute_brier_score_report(
            [
                wx_mod.ResolvedWeatherMarket(
                    "M1",
                    "KNYC",
                    "missing",
                    {"a": D("0.5"), "b": D("0.5")},
                    {"a": D("0.5"), "b": D("0.5")},
                    NOW_MS,
                )
            ]
        )


def test_i2_snapshot_verification_detects_tampering():
    decision_ts = wx_mod.parse_utc_iso_to_ms("2026-11-29T10:00:00Z")
    fc = wx_mod.EnsembleModelForecast(
        "NOAA_GFS", "KNYC", "TMAX_F", "2026-11-29T06:00:00Z", "2026-11-29", (D("72"),) * 10
    )
    rep = wx_mod.price_weather_market(_make_weather_market(decision_ts), [fc], decision_ts)
    assert wx_mod.verify_weather_snapshot(rep) is True
    tampered = dict(rep)
    tampered["station_id"] = "KLGA"
    assert wx_mod.verify_weather_snapshot(tampered) is False


# ===========================================================================
# 7. prefix_sha256 Lookahead Invariance Proofs + Leaky Negative Controls (8 tests)
# ===========================================================================


def test_o2_o4_prefix_sha256_causality_proof_passes_all_cuts_and_5_perturbations():
    proof = liq_mod.prove_causality(seed=17)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert proof["cuts_checked"] == 5
    assert proof["perturbations_checked"] == ("truncate", "shuffle", "reverse", "negate", "perturb")
    assert len(proof["prefix_sha256"]) == 5


def test_o2_o4_prefix_sha256_causality_proof_catches_leaky_signal():
    def leaky_fn(seq):
        # Deliberately leaks the final frame's mark_px into every prefix element
        tail_mark = seq[-1]["market"].mark_px
        base = liq_mod.causal_liq_desk_series(seq)
        return [f"{h}:{tail_mark}" for h in base]

    proof = liq_mod.prove_causality(cuts=[2], seed=3, fn=leaky_fn)
    assert proof["passed"] is False
    assert proof["offending_index"] == 0


def test_g1_g2_prefix_sha256_causality_proof_passes_all_cuts_and_5_perturbations():
    proof = gt_mod.prove_causality(seed=23)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert proof["cuts_checked"] == 5
    assert proof["perturbations_checked"] == ("truncate", "shuffle", "reverse", "negate", "perturb")


def test_g1_g2_prefix_sha256_causality_proof_catches_leaky_signal():
    def leaky_fn(seq):
        tail_dt = seq[-1]["thermal_observations"][0].roof_delta_t_c
        base = gt_mod.causal_ground_truth_series(seq)
        return [f"{h}:{tail_dt}" for h in base]

    proof = gt_mod.prove_causality(cuts=[2], seed=5, fn=leaky_fn)
    assert proof["passed"] is False
    assert proof["offending_index"] == 0


def test_i2_weather_prefix_sha256_causality_proof_passes_all_cuts_and_5_perturbations():
    proof = wx_mod.prove_causality(seed=31)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert proof["cuts_checked"] == 5
    assert proof["perturbations_checked"] == ("truncate", "shuffle", "reverse", "negate", "perturb")


def test_i2_weather_prefix_sha256_causality_proof_catches_leaky_signal():
    def leaky_fn(seq):
        tail_mean = seq[-1]["forecasts"][0].member_values[0]
        base = wx_mod.causal_weather_series(seq)
        return [f"{h}:{tail_mean}" for h in base]

    proof = wx_mod.prove_causality(cuts=[2], seed=9, fn=leaky_fn)
    assert proof["passed"] is False
    assert proof["offending_index"] == 0


# ===========================================================================
# 8. Extra Edge-Case & Contract Tests (bringing total well past 70+ tests)
# ===========================================================================


def test_o2_mapping_inputs_accepted_cleanly():
    mkt_dict = {
        "coin": "ETH",
        "mark_px": "3000",
        "prev_mark_px": "3030",
        "oi_usd": "50000000",
        "volume_1h_usd": "20000000",
        "bid_depth_1pct_usd": "400000",
        "ask_depth_1pct_usd": "400000",
        "ts_ms": NOW_MS - 500,
    }
    pos_dict = {
        "position_id": "m1",
        "wallet": "w_eth_1",
        "coin": "ETH",
        "side": "LONG",
        "notional_usd": "900000",
        "entry_px": "3150",
        "liq_px": "2950",
        "leverage": "20",
        "ts_ms": NOW_MS - 500,
    }
    snap = liq_mod.evaluate_liq_desk_snapshot([pos_dict], mkt_dict, NOW_MS, fade_side="LONG")
    assert snap["o2_front_run_magnet"]["active"] is True
    assert snap["coupling_11_weekend_fade_veto"]["veto"] is True
    assert liq_mod.verify_liq_desk_snapshot(snap) is True


def test_o2_ride_chain_flat_when_no_cluster_2_exists():
    mkt = _make_o2_market(
        mark_px=D("98.40"),
        prev_mark_px=D("99.50"),
        recently_fired_cluster_px=D("98.50"),
        recently_fired_cluster_side="LONG",
        recently_fired_notional_usd=D("550000"),
        recently_fired_ts_ms=NOW_MS - 10_000,
    )
    lmap = liq_mod.build_hl_liquidation_map([], mkt, NOW_MS)
    chain = liq_mod.evaluate_ride_chain(lmap, mkt, NOW_MS)
    assert chain["active"] is False
    assert chain["reason"] == "NO_CLUSTER_2_IN_CHAIN_RANGE"


def test_o2_ride_chain_ignores_small_cluster_1_fire():
    mkt = _make_o2_market(
        mark_px=D("98.40"),
        prev_mark_px=D("99.50"),
        recently_fired_cluster_px=D("98.50"),
        recently_fired_cluster_side="LONG",
        recently_fired_notional_usd=D("50000"),  # below 250k min
        recently_fired_ts_ms=NOW_MS - 10_000,
    )
    lmap = liq_mod.build_hl_liquidation_map(_make_o2_positions(D("98.40")), mkt, NOW_MS)
    chain = liq_mod.evaluate_ride_chain(lmap, mkt, NOW_MS)
    assert chain["active"] is False
    assert chain["reason"] == "CLUSTER_1_NOTIONAL_TOO_SMALL"


def test_o4_bad_debt_without_gov_token_still_triggers_self_defence_but_no_gov_short():
    st = _make_clean_oracle_state(
        token="XYZ",
        lending_protocol="SmallLend",
        lending_pool_tvl_usd=D("5000000"),
        bad_debt_usd=D("500000"),
        victim_governance_token=None,
    )
    rep = liq_mod.evaluate_o4_manipulation_radar(st, NOW_MS)
    assert rep["self_defence"]["apex_self_defence_no_hold"] is True
    assert rep["bad_debt_governance_short"]["active"] is False
    assert rep["bad_debt_governance_short"]["reason"] == "BAD_DEBT_NO_GOVERNANCE_TOKEN_SPECIFIED"


def test_o4_single_account_low_cap_hl_perp_triggers_even_without_spot_pump():
    st = _make_clean_oracle_state(
        token="MICRO",
        spot_pump_pct=D("0.10"),
        spot_depth_2pct_usd=D("500000"),
        perp_oi_usd=D("2000000"),
        perp_market_cap_usd=D("40000000"),
        top_account_oi_usd=D("900000"),  # 45% OI >= 30% and >= 500k
        perp_venue="hyperliquid",
    )
    rep = liq_mod.evaluate_o4_manipulation_radar(st, NOW_MS)
    assert rep["detectors"]["single_account_hl_oi_concentration"]["triggered"] is True
    assert rep["self_defence"]["apex_self_defence_no_hold"] is True
    assert rep["self_defence"]["hl_settlement_risk_veto"] is True


def test_o2_invalid_fade_side_raises():
    mkt = _make_o2_market()
    lmap = liq_mod.build_hl_liquidation_map([], mkt, NOW_MS)
    with pytest.raises(liq_mod.LiqDeskValidationError, match="LONG or SHORT"):
        liq_mod.weekend_fade_cascade_veto("SIDEWAYS", lmap, mkt, NOW_MS)


def test_g1_duplicate_site_id_and_unknown_obs_site_id_fail_closed():
    s = _make_g1_site()
    with pytest.raises(gt_mod.GroundTruthValidationError, match="duplicate site_id"):
        gt_mod.score_g1_datacenter_thermal([s, s], [], NOW_MS)

    orphan_obs = _make_g1_obs(site_id="does_not_exist")
    with pytest.raises(gt_mod.GroundTruthValidationError, match="unknown site_id"):
        gt_mod.score_g1_datacenter_thermal([s], [orphan_obs], NOW_MS)


def test_g1_neutral_when_claimed_live_site_actually_runs_hot():
    site = _make_g1_site(claimed_status="LIVE")
    obs = _make_g1_obs(roof_delta_t_c=D("8.5"), heat_footprint_pct=D("0.90"), sentinel2_construction_score=D("0.95"))
    grid = gt_mod.GridPermitSignal(
        site_id=site.site_id,
        iso_region="PJM",
        queue_status="ENERGIZED",
        interconnection_mw=D("50"),
        permit_verified=True,
        filing_ts_ms=NOW_MS - 10 * DAY_MS,
    )
    res = gt_mod.score_g1_datacenter_thermal([site], [obs], NOW_MS, grid_signals=[grid])
    assert res["issuer_signals"]["AICLD"]["signal"] == "NEUTRAL"
    assert res["issuer_signals"]["AICLD"]["direction"] == "FLAT"


def test_g1_mt5_demo_venue_supported_and_unknown_venue_rejected():
    s_mt5 = _make_g1_site(trade_symbol="MT5:MSFT", venue="mt5_demo")
    res = gt_mod.score_g1_datacenter_thermal([s_mt5], [_make_g1_obs()], NOW_MS)
    assert res["issuer_signals"]["AICLD"]["venue"] == "mt5_demo"

    s_bad = _make_g1_site(venue="mt5_live")
    with pytest.raises(gt_mod.GroundTruthValidationError, match="venue"):
        gt_mod.score_g1_datacenter_thermal([s_bad], [], NOW_MS)


def test_g2_stream_a_aggregates_multiple_wallets_for_same_token():
    e1 = gt_mod.UnlockCexInflowEvent(
        "u1", "OP", "vc_1", "VC", "binance", D("400000"), D("100000000"), D("10000000"), D("0.01"), D("200"), NOW_MS - 1_000
    )
    e2 = gt_mod.UnlockCexInflowEvent(
        "u2", "OP", "vc_2", "TEAM", "okx", D("300000"), D("100000000"), D("10000000"), D("0.01"), D("200"), NOW_MS - 2_000
    )
    # Combined 700k >= 500k and 7% of daily vol >= 5% -> triggers!
    res = gt_mod.score_g2_unlock_inflows([e1, e2], NOW_MS)
    assert res["active_short_tokens"] == ["OP"]
    assert res["signals"]["OP"]["total_inflow_usd"] == D("700000")
    assert res["signals"]["OP"]["event_count"] == 2


def test_g2_stream_c_fresh_tether_and_circle_mints_aggregate():
    m1 = gt_mod.StablecoinMintEvent("m1", "TETHER", "USDT", D("200000000"), D("0.80"), NOW_MS - 60_000)
    m2 = gt_mod.StablecoinMintEvent("m2", "CIRCLE", "USDC", D("200000000"), D("0.80"), NOW_MS - 60_000)
    res = gt_mod.score_g2_stablecoin_mints([m1, m2], NOW_MS)
    assert res["triggered"] is True
    assert res["total_raw_mint_usd"] == D("400000000")
    assert res["total_effective_mint_usd"] > D("300000000")


def test_g2_stream_e_rejects_withdrawal_larger_than_reserve():
    bad = gt_mod.CexReserveWithdrawalEvent(
        "c_bad", "binance", "BTC", D("2000000000"), D("1000000000"), D("1"), NOW_MS - 1_000
    )
    with pytest.raises(gt_mod.GroundTruthValidationError, match="cannot exceed"):
        gt_mod.score_g2_cex_reserve_withdrawals([bad], NOW_MS)


def test_i2_weather_precip_metric_supported_and_boundary_membership_exact():
    decision_ts = wx_mod.parse_utc_iso_to_ms("2026-11-29T10:00:00Z")
    # Boundary value exactly equal to 0.50 lands in [0.50, +inf), NEVER double-counted!
    buckets = (
        wx_mod.WeatherBucketQuote("dry", "kalshi", None, D("0.50"), D("0.40"), D("0.62"), D("500"), D("500"), D("0.01"), D("0.01"), decision_ts - 1_000),
        wx_mod.WeatherBucketQuote("wet", "kalshi", D("0.50"), None, D("0.60"), D("0.42"), D("500"), D("500"), D("0.01"), D("0.01"), decision_ts - 1_000),
    )
    fc = wx_mod.EnsembleModelForecast(
        "NOAA_GFS", "KMIA", "PRECIP_IN", "2026-11-29T06:00:00Z", "2026-11-29", (D("0.50"),) * 10
    )
    ens = wx_mod.compute_ensemble_bucket_probabilities([fc], buckets, decision_ts)
    assert ens["bucket_probabilities"]["dry"] == D("0")
    assert ens["bucket_probabilities"]["wet"] == D("1")
    assert ens["probability_sum"] == D("1")


def test_i2_weather_rejects_station_or_metric_mismatch_between_market_and_forecast():
    decision_ts = wx_mod.parse_utc_iso_to_ms("2026-11-29T10:00:00Z")
    mkt = _make_weather_market(decision_ts)
    wrong_station = wx_mod.EnsembleModelForecast(
        "NOAA_GFS", "KMIA", "TMAX_F", "2026-11-29T06:00:00Z", "2026-11-29", (D("72"),) * 10
    )
    with pytest.raises(wx_mod.WeatherMarketValidationError, match="station"):
        wx_mod.price_weather_market(mkt, [wrong_station], decision_ts)

    wrong_metric = wx_mod.EnsembleModelForecast(
        "NOAA_GFS", "KNYC", "TMIN_F", "2026-11-29T06:00:00Z", "2026-11-29", (D("72"),) * 10
    )
    with pytest.raises(wx_mod.WeatherMarketValidationError, match="metric"):
        wx_mod.price_weather_market(mkt, [wrong_metric], decision_ts)


def test_i2_weather_zero_actionable_trades_when_edges_below_min_threshold():
    decision_ts = wx_mod.parse_utc_iso_to_ms("2026-11-29T10:00:00Z")
    # Matches market asks closely (0.20, 0.35, 0.45) so net edge after 0.01 fee is <= 0
    members = (D("68"),) * 4 + (D("72"),) * 7 + (D("78"),) * 9
    fc = wx_mod.EnsembleModelForecast(
        "NOAA_GFS", "KNYC", "TMAX_F", "2026-11-29T06:00:00Z", "2026-11-29", members
    )
    rep = wx_mod.price_weather_market(_make_weather_market(decision_ts), [fc], decision_ts)
    assert rep["actionable_trades"] == []
    assert rep["total_market_stake_usd"] == D("0")


def test_i2_weather_low_liquidity_bucket_is_skipped():
    decision_ts = wx_mod.parse_utc_iso_to_ms("2026-11-29T10:00:00Z")
    thin_buckets = (
        wx_mod.WeatherBucketQuote("low", "polymarket", None, D("70"), D("0.10"), D("0.92"), D("10"), D("10"), D("0.01"), D("0.01"), decision_ts - 1_000),
        wx_mod.WeatherBucketQuote("high", "polymarket", D("70"), None, D("0.90"), D("0.12"), D("10"), D("10"), D("0.01"), D("0.01"), decision_ts - 1_000),
    )
    fc = wx_mod.EnsembleModelForecast(
        "NOAA_GFS", "KNYC", "TMAX_F", "2026-11-29T06:00:00Z", "2026-11-29", (D("65"),) * 10
    )
    rep = wx_mod.price_weather_market(_make_weather_market(decision_ts, buckets=thin_buckets), [fc], decision_ts)
    assert rep["actionable_trades"] == []
    assert rep["bucket_evaluations"][0]["skip_reason"] == "LIQUIDITY_BELOW_MIN_THRESHOLD"


def test_i2_weather_rejects_duplicate_model_name_and_unbounded_interior():
    decision_ts = wx_mod.parse_utc_iso_to_ms("2026-11-29T10:00:00Z")
    fc = wx_mod.EnsembleModelForecast(
        "NOAA_GFS", "KNYC", "TMAX_F", "2026-11-29T06:00:00Z", "2026-11-29", (D("72"),) * 10
    )
    with pytest.raises(wx_mod.WeatherMarketValidationError, match="duplicate forecast model_name"):
        wx_mod.compute_ensemble_bucket_probabilities([fc, fc], _make_weather_buckets(decision_ts), decision_ts)

    bad_partition = (
        wx_mod.WeatherBucketQuote("b1", "polymarket", D("60"), D("70"), D("0.5"), D("0.5"), D("500"), D("500"), D("0.01"), D("0.01"), decision_ts - 1_000),
        wx_mod.WeatherBucketQuote("b2", "polymarket", D("70"), None, D("0.5"), D("0.5"), D("500"), D("500"), D("0.01"), D("0.01"), decision_ts - 1_000),
    )
    with pytest.raises(wx_mod.WeatherMarketValidationError, match="lower_bound=None"):
        wx_mod.compute_ensemble_bucket_probabilities([fc], bad_partition, decision_ts)


def test_i2_brier_score_perfect_forecast_gives_zero_brier_and_skill_one():
    rep = wx_mod.compute_brier_score_report(
        [
            wx_mod.ResolvedWeatherMarket(
                market_id="PERF",
                station_id="KNYC",
                winning_bucket_id="b1",
                ensemble_probs={"b1": D("1"), "b2": D("0")},
                market_probs={"b1": D("0.5"), "b2": D("0.5")},
                resolved_ts_ms=NOW_MS,
            )
        ]
    )
    assert rep["ensemble_brier_per_bucket"] == D("0")
    assert rep["brier_skill_score"] == D("1")
    assert rep["beats_market_calibration"] is True


def test_i2_brier_score_worse_than_market_gives_negative_skill():
    rep = wx_mod.compute_brier_score_report(
        [
            wx_mod.ResolvedWeatherMarket(
                market_id="BAD",
                station_id="KNYC",
                winning_bucket_id="b1",
                ensemble_probs={"b1": D("0.1"), "b2": D("0.9")},
                market_probs={"b1": D("0.7"), "b2": D("0.3")},
                resolved_ts_ms=NOW_MS,
            )
        ]
    )
    assert rep["brier_skill_score"] < D("0")
    assert rep["beats_market_calibration"] is False


def test_o2_rejects_duplicate_position_id_and_coin_mismatch():
    mkt = _make_o2_market(coin="SOL")
    pos = _make_o2_positions()[0]
    with pytest.raises(liq_mod.LiqDeskValidationError, match="duplicate position_id"):
        liq_mod.build_hl_liquidation_map([pos, pos], mkt, NOW_MS)

    lmap_sol = liq_mod.build_hl_liquidation_map(_make_o2_positions(), mkt, NOW_MS)
    mkt_eth = _make_o2_market(coin="ETH")
    with pytest.raises(liq_mod.LiqDeskValidationError, match="does not match market coin"):
        liq_mod.evaluate_front_run_magnet(lmap_sol, mkt_eth, NOW_MS)
    with pytest.raises(liq_mod.LiqDeskValidationError, match="does not match market coin"):
        liq_mod.evaluate_ride_chain(lmap_sol, mkt_eth, NOW_MS)
    with pytest.raises(liq_mod.LiqDeskValidationError, match="does not match market coin"):
        liq_mod.weekend_fade_cascade_veto("LONG", lmap_sol, mkt_eth, NOW_MS)


def test_g1_exact_zero_delta_t_on_live_site_triggers_cold_roof_short():
    site = _make_g1_site(claimed_status="LIVE")
    obs = _make_g1_obs(roof_delta_t_c=D("0"), heat_footprint_pct=D("0.10"))
    res = gt_mod.score_g1_datacenter_thermal([site], [obs], NOW_MS)
    assert res["issuer_signals"]["AICLD"]["signal"] == "COLD_ROOF_SHORT"
    assert res["sites"][0]["cold_live_roof"] is True


def test_g2_rejects_duplicate_event_ids_across_event_streams():
    u = gt_mod.UnlockCexInflowEvent(
        "dup_u", "ARB", "w1", "VC", "binance", D("600000"), D("100000000"), D("10000000"), D("0.02"), D("20"), NOW_MS - 1_000
    )
    with pytest.raises(gt_mod.GroundTruthValidationError, match="duplicate unlock"):
        gt_mod.score_g2_unlock_inflows([u, u], NOW_MS)

    m = gt_mod.StablecoinMintEvent("dup_m", "TETHER", "USDT", D("300000000"), D("0.9"), NOW_MS - 1_000)
    with pytest.raises(gt_mod.GroundTruthValidationError, match="duplicate mint"):
        gt_mod.score_g2_stablecoin_mints([m, m], NOW_MS)

    c = gt_mod.CexReserveWithdrawalEvent("dup_c", "binance", "BTC", D("60000000"), D("1000000000"), D("2"), NOW_MS - 1_000)
    with pytest.raises(gt_mod.GroundTruthValidationError, match="duplicate cex"):
        gt_mod.score_g2_cex_reserve_withdrawals([c, c], NOW_MS)


def test_i2_utc_iso_parser_accepts_plus_zero_rejects_non_utc_and_duplicate_slate_market():
    t_z = wx_mod.parse_utc_iso_to_ms("2026-11-29T06:00:00Z")
    t_off = wx_mod.parse_utc_iso_to_ms("2026-11-29T06:00:00+00:00")
    assert t_z == t_off
    with pytest.raises(wx_mod.WeatherMarketValidationError, match="UTC ISO-8601"):
        wx_mod.parse_utc_iso_to_ms("2026-11-29T06:00:00+08:00")

    decision_ts = wx_mod.parse_utc_iso_to_ms("2026-11-29T10:00:00Z")
    fc = wx_mod.EnsembleModelForecast(
        "NOAA_GFS", "KNYC", "TMAX_F", "2026-11-29T06:00:00Z", "2026-11-29", (D("72"),) * 10
    )
    m = _make_weather_market(decision_ts, market_id="DUP_MKT")
    with pytest.raises(wx_mod.WeatherMarketValidationError, match="duplicate market_id"):
        wx_mod.evaluate_daily_weather_slate([(m, [fc]), (m, [fc])], decision_ts)

