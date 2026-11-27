import json
import os
import subprocess
import sys
import time
from dataclasses import replace
from decimal import Decimal as D, localcontext

import pytest

from apex.replay_harness import prove_causality


NOW = 1_800_000_000_000


@pytest.fixture
def radar():
    from apex import liq_squeeze_radar

    return liq_squeeze_radar


@pytest.fixture
def market(radar):
    return radar.PerpMarketState(
        "BTC", "hyperliquid", D("120"), D("1000000"), D("2000000"),
        D("-0.001"), D("-0.0004"), D("30"), NOW,
    )


def test_cluster_prices_inclusive_shock_buckets_and_conserved_notional(radar, market):
    result = radar.estimate_liq_clusters(market, NOW)
    clusters = result["clusters"]
    assert [(c["long_liq_px"], c["short_liq_px"]) for c in clusters] == [
        (D("100"), D("140")), (D("108"), D("132")), (D("114"), D("126")),
        (D("117"), D("123")), (D("117.6"), D("122.4")), (D("118.8"), D("121.2")),
    ]
    assert all(c["long_liq_px"] < market.mark_px < c["short_liq_px"] for c in clusters)
    assert sum(c["long_liq_usd"] + c["short_liq_usd"] for c in clusters) == market.oi_usd
    assert [row["shock_pct"] for row in result["shock_buckets"]] == [2, 5, 10, 15, 25]
    assert [row["short_liq_usd"] for row in result["shock_buckets"]] == [
        D("210000"), D("525000"), D("630000"), D("630000"), D("700000"),
    ]
    assert result["top_short_squeeze_magnet_px"] == D("126")
    assert result["top_long_cascade_magnet_px"] == D("114")
    assert result["long_liq_within_5pct_usd"] == D("225000")
    assert result["long_share_estimated"] is False


def test_capped_custom_weights_normalize_and_mmr_floor_applies(radar, market):
    cfg = radar.RadarConfig(tier_weights=((100, 1), (10, 1), (150, 9), (20, 2)))
    result = radar.estimate_liq_clusters(replace(market, max_leverage=D("100")), NOW, cfg)
    assert [(c["leverage"], c["weight"]) for c in result["clusters"]] == [
        (10, D("0.25")), (20, D("0.5")), (100, D("0.25")),
    ]
    assert result["clusters"][-1]["short_liq_px"] == D("120.6")
    above_floor = radar.RadarConfig(tier_weights=((150, 1),))
    row = radar.estimate_liq_clusters(replace(market, max_leverage=D(150)), NOW, above_floor)["clusters"][0]
    assert row["long_liq_px"] == D("119.8")
    assert row["short_liq_px"] == D("120.2")
    with pytest.raises(ValueError, match="leverage"):
        radar.estimate_liq_clusters(replace(market, max_leverage=D("2")), NOW)


def test_repeating_tier_weights_keep_the_nearest_tied_magnet(radar, market):
    cfg = radar.RadarConfig(tier_weights=((10, 1), (20, 1), (50, 1)))
    result = radar.estimate_liq_clusters(market, NOW, cfg)
    with localcontext() as context:
        context.prec = 40
        assert sum(row["weight"] for row in result["clusters"]) == D(1)
    assert result["top_short_squeeze_magnet_px"] == D("121.2")
    far = radar.estimate_liq_clusters(replace(market, max_leverage=D(5)), NOW)
    assert far["asymmetry_ratio_5pct"] == D(1)
    assert far["top_short_squeeze_magnet_px"] is None


@pytest.mark.parametrize("tiers", [((True, 1),), ((3, "NaN"),), ((3, 0),), ((3, 1), ("3.0", 2)), ((200, 1),)])
def test_invalid_leverage_tiers_fail_closed(radar, market, tiers):
    with pytest.raises(ValueError, match="tier"):
        radar.estimate_liq_clusters(market, NOW, radar.RadarConfig(tier_weights=tiers))


@pytest.mark.parametrize("rate,expected", [(D("-0.0045"), 40), (D(0), 50), (D("0.0045"), 60)])
def test_inferred_long_share_is_conservative_and_marked(radar, market, rate, expected):
    heatmap = radar.estimate_liq_clusters(replace(market, long_share_pct=None, funding_1h=rate), NOW)
    assert heatmap["long_share_pct"] == D(expected)
    assert heatmap["long_share_estimated"] is True


@pytest.mark.parametrize("share,expected", [(0, 100), ("0.001", 100), (100, 0)])
def test_asymmetry_is_bounded_including_zero_denominator(radar, market, share, expected):
    result = radar.estimate_liq_clusters(replace(market, long_share_pct=share), NOW)
    assert result["asymmetry_ratio_5pct"] == D(expected)


def test_directional_scoring_funding_velocity_and_crowding(radar, market):
    short = radar.score_squeeze_risk(market, NOW)
    long = radar.score_squeeze_risk(replace(
        market, funding_1h=D("0.001"), prev_funding_1h=D("0.0004"), long_share_pct=D(70),
    ), NOW)
    dilute = radar.score_squeeze_risk(replace(market, volume_24h_usd=D("20000000")), NOW)
    balanced = radar.score_squeeze_risk(replace(
        market, funding_1h=D(0), prev_funding_1h=D(0), long_share_pct=D(50),
    ), NOW)
    assert short["funding_velocity_bp_h"] == D("-6")
    assert short["oi_to_vol_ratio"] == D("0.5")
    assert short["short_squeeze_score"] > dilute["short_squeeze_score"] > short["long_cascade_score"]
    assert short["regime"] == "SHORT_SQUEEZE_IMMINENT"
    assert long["regime"] == "LONG_CASCADE_RISK"
    assert dilute["regime"] == "CROWDED_SHORT"
    assert radar.score_squeeze_risk(replace(
        market, funding_1h=D("0.001"), prev_funding_1h=D("0.0004"), long_share_pct=D(70),
        volume_24h_usd=D("20000000"),
    ), NOW)["regime"] == "CROWDED_LONG"
    assert balanced["regime"] == "BALANCED"


def test_gamma_boost_and_oev_context(radar, market):
    base = radar.score_squeeze_risk(market, NOW)
    boost = radar.score_squeeze_risk(market, NOW, gex_regime="NEGATIVE_GAMMA_ACCEL", oev_cliff_usd="750000")
    assert boost["gamma_amplified"] is True
    assert base["short_squeeze_score"] < boost["short_squeeze_score"] <= D(100)
    assert boost["oev_cliff_usd"] == D("750000")
    fusion = {"BTC": {"regime": "NEGATIVE_GAMMA_ACCEL", "zero_gamma_flip_px": "125.0", "ts_ms": NOW}}
    assert radar.build_liq_squeeze_snapshot([market], NOW, fusion)["markets"][0]["zero_gamma_flip_px"] == "125"
    fusion["BTC"]["ts_ms"] = NOW + 1
    snapshot = radar.build_liq_squeeze_snapshot([market], NOW, fusion)
    assert snapshot["markets"][0]["gamma_amplified"] is False
    assert snapshot["rejections"][0]["reason"] == "future fusion timestamp"


@pytest.mark.parametrize("field,bad", [
    ("mark_px", "NaN"), ("mark_px", 0), ("mark_px", True), ("mark_px", "1e-999999999"),
    ("oi_usd", 0), ("oi_usd", "Inf"), ("oi_usd", "1e999999999"), ("funding_1h", "sNaN"),
    ("prev_funding_1h", False), ("volume_24h_usd", 0), ("volume_24h_usd", "-Infinity"),
    ("long_share_pct", 101), ("max_leverage", True), ("ts_ms", NOW + 1),
    ("ts_ms", NOW - 300_001), ("ts_ms", True), ("ts_ms", None),
])
def test_invalid_market_rejected_without_dropping_valid_venue(radar, market, field, bad):
    invalid = replace(market, venue="bad", **{field: bad})
    with pytest.raises(ValueError):
        radar.estimate_liq_clusters(invalid, NOW)
    snapshot = radar.build_liq_squeeze_snapshot([invalid, market], NOW)
    assert snapshot["summary"]["status"] == "PARTIAL"
    assert snapshot["summary"]["markets_monitored"] == 1
    assert snapshot["rejections"][0]["venue"] == "bad"


def test_canonical_rank_tampering_and_decimal_context(radar, market):
    inputs = [market, replace(market, coin="AAA", venue="bybit"), replace(market, venue="binance")]
    snapshot = radar.build_liq_squeeze_snapshot(inputs, NOW)
    with localcontext() as context:
        context.prec = 6
        replay = radar.build_liq_squeeze_snapshot(reversed(inputs), NOW)
    assert snapshot == replay
    assert [(row["coin"], row["venue"]) for row in snapshot["markets"]] == [
        ("AAA", "bybit"), ("BTC", "binance"), ("BTC", "hyperliquid"),
    ]
    assert snapshot["summary"]["imminent_squeeze_count"] == 3
    assert snapshot["summary"]["top_short_squeeze_coin"] == "AAA"
    assert D(snapshot["summary"]["total_liq_within_5pct_usd"]) == D("2250000")
    assert radar.verify_liq_squeeze_snapshot(json.loads(json.dumps(snapshot))) is True
    snapshot["markets"][0]["short_squeeze_score"] = "1000"
    assert radar.verify_liq_squeeze_snapshot(snapshot) is False
    assert radar.verify_liq_squeeze_snapshot(None) is False
    duplicate = radar.build_liq_squeeze_snapshot([market, market], NOW)
    assert duplicate["markets"] == []
    assert duplicate["rejections"][0]["reason"] == "duplicate coin and venue"


def test_telemetry_roundtrip_preserves_partial_hip3_and_enriched_hl(radar):
    telemetry = {
        "schema": "apex.telemetry_spine.v1", "generated_ms": NOW,
        "funding_spreads": [{"coin": "BTC", "hl_rate_1h": "-0.001", "prev_funding_1h": "-0.0004"}],
        "basis_adjusted_spreads": [{"coin": "BTC", "hl_mark_usdc": "120", "oi_usd": "1000",
                                    "volume_24h_usd": "1000"}, {"coin": "ETH", "hl_mark_usdc": "120"}],
        "hip3_dislocations": {"markets": [
            {"dex": "xyz", "coin": "xyz:X", "mark_px": "120", "oi_usd": "500000"},
            {"dex": "xyz", "coin": "xyz:Y", "mark_px": "120", "oi_usd": "NaN"},
            {"dex": "xyz", "coin": "xyz:Z", "mark_px": "120", "oi_usd": "1000", "ts_ms": NOW + 1},
        ]},
    }
    markets = radar.markets_from_telemetry_spine(json.loads(json.dumps(telemetry)), NOW)
    assert [(m.coin, m.venue, m.mark_px, m.oi_usd) for m in markets] == [
        ("BTC", "hyperliquid", D(120), D(1000)), ("xyz:X", "hip3:xyz", D(120), D(500000)),
    ]
    result = radar.build_liq_squeeze_snapshot(markets, NOW)
    assert result["summary"]["status"] == "PARTIAL"
    assert result["markets"][0]["funding_velocity_bp_h"] == "-6"
    assert result["markets"][1]["short_squeeze_score"] is None
    assert result["markets"][1]["long_share_estimated"] is True
    assert result["markets"][1]["regime"] == "INSUFFICIENT_DATA"
    assert radar.markets_from_telemetry_spine(telemetry, NOW - 1) == []
    assert radar.markets_from_telemetry_spine(telemetry, NOW + 300_001) == []
    telemetry["funding_spreads"][0]["ts_ms"] = NOW + 1
    hl, _ = radar.markets_from_telemetry_spine(telemetry, NOW)
    assert hl.funding_1h is None and hl.prev_funding_1h is None


def test_replay_proves_full_snapshot_causality_and_catches_leak(radar, market):
    frames = [
        {"now_ms": NOW + i, "markets": [dict(vars(replace(market, mark_px=D(120 + i), ts_ms=NOW + i)))]}
        for i in range(6)
    ]
    proof = prove_causality(radar.squeeze_digest_series, frames, seed=11)
    assert proof["passed"] is True
    assert len(proof["prefix_sha256"]) == 5
    assert radar.squeeze_digest_series(frames)[0] == int(
        radar.build_liq_squeeze_snapshot(frames[0]["markets"], NOW)["snapshot_sha256"], 16,
    )

    def leaky(rows):
        last_digest = radar.squeeze_digest_series(rows)[-1]
        return [last_digest] * len(rows)

    assert prove_causality(leaky, frames, cuts=[3])["offending_index"] == 0


def test_cli_replaces_existing_snapshot_without_leaving_a_temp_file(radar, tmp_path):
    out = tmp_path / "radar.json"
    out.write_text("old snapshot", encoding="utf-8")
    command = [sys.executable, "-X", "specialize=0", "-m", "apex.liq_squeeze_radar"]
    run = subprocess.run([*command, "--offline-sample", "--out", str(out)],
                         check=True, capture_output=True, text=True)
    snapshot = json.loads(out.read_text(encoding="utf-8"))
    assert snapshot == json.loads(run.stdout)
    assert snapshot["summary"]["markets_monitored"] >= 2
    assert radar.verify_liq_squeeze_snapshot(snapshot)
    assert list(tmp_path.iterdir()) == [out]

    telemetry = tmp_path / "spine.json"
    telemetry.write_text(json.dumps({
        "schema": "apex.telemetry_spine.v1", "generated_ms": time.time_ns() // 1_000_000,
        "hip3_dislocations": {"markets": [{"dex": "xyz", "coin": "xyz:X", "mark_px": 120, "oi_usd": 1000}]},
    }), encoding="utf-8")
    subprocess.run([*command, "--telemetry", str(telemetry), "--out", str(out)],
                   check=True, capture_output=True, text=True)
    assert json.loads(out.read_text(encoding="utf-8"))["summary"]["markets_monitored"] == 1


def test_atomic_replace_failure_preserves_prior_file(radar, tmp_path, monkeypatch):
    out = tmp_path / "radar.json"
    out.write_text("old snapshot", encoding="utf-8")

    def fail_replace(source, target):
        assert source.parent == target.parent == tmp_path
        assert radar.verify_liq_squeeze_snapshot(json.loads(source.read_text(encoding="utf-8")))
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        radar.main(["--offline-sample", "--out", str(out)])
    assert out.read_text(encoding="utf-8") == "old snapshot"
    assert list(tmp_path.iterdir()) == [out]
