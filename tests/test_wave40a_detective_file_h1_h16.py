"""Unified Detective File signal and replay contracts."""

import csv
import json
from copy import deepcopy
from decimal import Decimal as D, localcontext

import pytest

from apex import detective_file_h1_h16_engine as engine
from apex.real_mm_and_speed_holes import build_offline_sample_timeline


H = 3_600_000
T = 1_722_585_600_000  # Friday 2024-08-02 08:00 UTC


def inputs(hole, t):
    common = {"coin": "BTC"}
    sample = build_offline_sample_timeline(t)[0]
    return {
        "H1": dict(volume_usd="40000", unique_traders=100, baseline_volume_per_trader_usd=100,
                   circular_flow_ratio="0.4", shared_funder_ratio="0.6", volume_multiple=4,
                   holder_growth_ratio="0.01", round_repeat_ratio="0.6", perp_listed=True,
                   observed_ms=t),
        "H2": dict(total_supply=1000, prev_cluster_balance=380, cluster_balance=350,
                   largest_wallet_balance=275, previous_ms=t - H, observed_ms=t,
                   perp_listed=True, short_open=False),
        "H3": dict(state=sample["h3_markets"][0], plane="apex_trading",
                   aggregate_public_book=True, adverse_selection_bp="1"),
        "H4": dict(hype_usd=20, maker_fraction="0.4", stake_hurdle_apr="0.10",
                   hip3_annual_opex_usd=1000, hip3_deployer_share="0.5",
                   native_daily_volume_usd=100_000, native_capital_usd=100_000,
                   native_annual_opex_usd=1000, native_revenue_bp="2.5",
                   launchpad_daily_volume_usd=100_000, launchpad_capital_usd=100_000,
                   launchpad_annual_opex_usd=1000, launchpad_creator_fee_bp=30),
        "H5": dict(**common, telemetry_timestamp_ms=t, cex_funding_rate="0.005",
                   hl_hourly_funding_rate="0.0001"),
        "H6": dict(**common, telemetry_timestamp_ms=t, leg_a_venue="binance", leg_b_venue="hyperliquid",
                   leg_a_settlement_ms=(t // (8 * H) + 1) * 8 * H, entry_lead_minutes=30,
                   exit_lag_minutes=30, rate_a="0.005", rate_b="-0.0001"),
        "H7": dict(**common, telemetry_timestamp_ms=t, funding_rate_hourly="0.004",
                   prev_funding_rate_hourly="0.005", perp_spot_premium="0.004",
                   prev_perp_spot_premium="0.007"),
        "H8": dict(**common, telemetry_timestamp_ms=t, listing_timestamp_ms=t - H,
                   hl_funding_rate_hourly="0.005", hl_orderbook_depth_usd=100_000,
                   hedge_venue="binance_spot", hedge_orderbook_depth_usd=100_000,
                   desired_notional_usd=100, hedge_venue_available=True),
        "H9": dict(event=dict(event_id="public-event", coin="BTC", event_type="TGE_CLAIM",
                              announced_at_ms=t - H, tge_timestamp_ms=t + H, entry_price=100,
                              unlock_supply_pct_float=10, unlock_notional_usd=10_000_000,
                              adv_24h_usd=10_000_000, orderbook_depth_usd=300_000),
                   desired_notional_usd=100),
        "H10": dict(**common, cex_venue="binance", delisting_kind="CEX_SPOT",
                    announced_at_ms=t-H, spot_delist_effective_ms=t+H, hl_perp_open=True,
                    hl_delist_announced=False, entry_price=100, affected_cex_spot_vol_usd=500_000,
                    total_global_spot_vol_usd=1_000_000, hl_oi_usd=2_000_000,
                    hl_depth_usd=300_000, desired_notional_usd=100),
        "H11": dict(**common, index_name="Crypto index", announced_at_ms=t-H, effective_ms=t+H,
                    tracking_aum_usd=100_000_000, current_weight="0.01", target_weight="0.02",
                    adv_24h_usd=500_000, orderbook_depth_usd=200_000, desired_notional_usd=100),
        "H12": dict(**common, telemetry_timestamp_ms=t, expiry_timestamp_ms=T+7*24*H,
                    spot_price=99, oi_surface=[dict(strike_price=100, call_oi_contracts=100,
                                                  put_oi_contracts=100)]),
        "H13": dict(**common, telemetry_timestamp_ms=t, upbit_price_krw=150_000_000,
                    fx_krw_per_usd=1400, global_price_usd=100_000),
        "H14": dict(opp=sample["h14_opportunities"][0], trigger_swap_observed_ms=t-150,
                    public_post_swap=True, cex_bid=149, cex_ask=151),
        "H15": dict(event=sample["h15_events"][0], legs_holdable=True),
        "H16": dict(zip(("observation", "quote"), sample["h16_pairs"][0])),
    }[hole]


@pytest.mark.parametrize("hole", [f"H{n}" for n in range(1, 17)])
def test_every_signal_exact_and_prefix_invariant(hole):
    times = [T, T + H, T + 2*H, T + 3*H]
    frames = [engine.SignalFrame(t, inputs(hole, t)) for t in times]
    result = engine.evaluate_signal(hole, inputs(hole, T), now_ms=T)
    assert result == engine.evaluate_signal(hole, inputs(hole, T), now_ms=T)
    assert "INVALID" not in str(result)
    with localcontext() as ctx:
        ctx.prec = 8
        assert result == engine.evaluate_signal(hole, inputs(hole, T), now_ms=T)
    proof = engine.prove_signal_prefix(hole, frames, cutoff_ms=T+H)
    assert proof["prefix_count"] == 2
    assert proof["prefix_sha256"] == proof["shuffled_prefix_sha256"]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "NaN", "Infinity", D("-Infinity"), True])
def test_bad_numeric_inputs_are_rejected(bad):
    with pytest.raises(ValueError):
        engine.evaluate_signal("H1", dict(inputs("H1", T), volume_usd=bad), now_ms=T)


def test_h1_short_veto_and_h2_cover():
    result = engine.evaluate_signal("H1", inputs("H1", T), now_ms=T)
    assert result["action"] == "SHORT_PERP_AND_BLACKLIST"
    assert result["target_short_size_multiplier"] == "1"
    assert engine.evaluate_signal("H1", dict(inputs("H1", T), perp_listed=False),
                                  now_ms=T)["action"] == "VETO_LONG_ONLY"
    assert engine.evaluate_signal("H2", inputs("H2", T), now_ms=T)["signal"] == "SHORT_AHEAD_OF_UNLOAD"
    cover = dict(inputs("H2", T), short_open=True, cluster_balance=40, largest_wallet_balance=20)
    assert engine.evaluate_signal("H2", cover, now_ms=T)["signal"] == "COVER_INTO_DUMP"


def test_sealed_snapshot_and_viewer_projection(tmp_path):
    secret = "0x" + "a" * 40
    (tmp_path / "venue_measurements.json").write_text(json.dumps({
        "now_ms": T, "read_only_public_data": True, "live_order_capable": False,
        "paper_shadow_only": True, "schema": "apex.venue_measurements_live.v1",
        "upbit_kimchi": {"available": True, "data_origin": "live_public",
                        "hour_utc": "2024-08-02T07:00:00+00:00", "usdkrw_fixing_date": "2024-08-01",
                        "btc_krw": 150000000.0, "btc_usdt": 100000,
                        "usdkrw_daily_reference": 1400, "usdt_usd": 1, "api_key": secret},
    }))
    snapshot = engine.build_detective_file_snapshot(data_dir=tmp_path, state_dir=tmp_path, now_ms=T)
    assert snapshot["summary"]["holes_implemented"] == 16
    assert snapshot["summary"]["real_data_backtested_count"] == 0
    assert snapshot["holes"]["H13"]["signal"]["sentiment_regime"]
    assert secret not in json.dumps(snapshot, allow_nan=False)
    assert engine.verify_detective_file_snapshot(snapshot)
    changed = deepcopy(snapshot)
    changed["summary"]["holes_total"] = 15
    assert not engine.verify_detective_file_snapshot(changed)
    assert engine.build_detective_file_snapshot(data_dir=tmp_path, state_dir=tmp_path,
        now_ms=T+4*H)["holes"]["H13"]["signal"] is None


@pytest.mark.parametrize("suffix", ("csv", "parquet"))
def test_disk_replay_crosses_both_books_and_preserves_holdout(tmp_path, suffix):
    case = dict(decision_ms=T, entry_ms=T+1, exit_ms=T+2,
                signal_json=json.dumps(inputs("H5", T)), legs_json=json.dumps([
                    dict(entry_bid=99, entry_ask=101, exit_bid=108, exit_ask=110, tick="0.01",
                         lot="0.001", min_notional=10, entry_depth_usd=1000, exit_depth_usd=1000,
                         fee_bp="4.5", slippage_bp=2, funding_return="-0.0001", financing_bp=0),
                    dict(entry_bid=99, entry_ask=101, exit_bid=99, exit_ask=101, tick="0.01",
                         lot="0.001", min_notional=10, entry_depth_usd=1000, exit_depth_usd=1000,
                         fee_bp=5, slippage_bp=2, funding_return=0, financing_bp=0)]))
    path = tmp_path / f"h5.{suffix}"
    rows = [case, dict(case, decision_ms=engine.DEVELOPMENT_END, signal_json="holdout")]
    if suffix == "csv":
        with path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(case))
            writer.writeheader()
            writer.writerows(rows)
    else:
        arrow = pytest.importorskip("pyarrow")
        parquet = pytest.importorskip("pyarrow.parquet")
        parquet.write_table(arrow.Table.from_pylist(rows), path)
    report = engine.replay_development_file("H5", path)
    assert report["trade_count"] == 1
    assert D(report["net_return"]) < D("0.045")
    assert D(report["stress_net_return"]) < D(report["net_return"])
    assert report["oos_sharpe"] is None
    assert report["prefix_sha256"] == report["shuffled_prefix_sha256"]


@pytest.mark.parametrize("hole, gate, action", [
    ("H5", "tradeable_taker", True), ("H6", "action", "ENTER_SCHEDULE_CARRY"),
    ("H7", "action", "ENTER_CONVERGENCE"), ("H8", "action", "ENTER_HEDGED_CARRY"),
    ("H9", "action", "SHORT_PRE_TGE"), ("H10", "action", "SHORT_HL_PERP"),
    ("H11", "action", "LONG_INCLUSION_FLOW"),
])
def test_named_signal_branches(hole, gate, action):
    assert engine.evaluate_signal(hole, inputs(hole, T), now_ms=T)[gate] == action


def test_h13_listing_and_prefunded_arbitrage():
    signal = engine.evaluate_signal("H13", dict(inputs("H13", T), listing_announced_at_ms=T-300,
        listing_trading_open_ms=T+H, hl_perp_available=True, hl_depth_usd=200000,
        arb={"books_observed_ms": T, "upbit_bid_krw": 150_000_000,
        "upbit_ask_krw": 150_010_000, "global_bid_usd": 99900, "global_ask_usd": 100000,
        "all_in_cost_bp": 80, "both_legs_prefunded": True}), now_ms=T)
    assert signal["listing_momentum_actionable"]
    assert signal["arb_action"] == "BUY_GLOBAL_SELL_UPBIT"
    assert D(signal["arb_net_bp"]) > 0


@pytest.mark.parametrize("hole, field, bad", [
    ("H1", "observed_ms", T+1), ("H3", "plane", "builder_fee"),
    ("H5", "telemetry_timestamp_ms", T+1), ("H14", "public_post_swap", False),
])
def test_forbidden_or_future_observations_are_rejected(hole, field, bad):
    with pytest.raises(ValueError):
        engine.evaluate_signal(hole, dict(inputs(hole, T), **{field: bad}), now_ms=T)


def test_h15_h16_holdability_and_public_source():
    from dataclasses import replace

    assert engine.evaluate_signal("H15", dict(inputs("H15", T), legs_holdable=False),
                                  now_ms=T)["action"] == "REJECT_LEGS_UNAVAILABLE"
    info = inputs("H16", T)
    info["observation"] = replace(info["observation"], source_visibility="NON_PUBLIC")
    with pytest.raises(ValueError):
        engine.evaluate_signal("H16", info, now_ms=T)


def test_snapshot_does_not_run_unregistered_local_archive(tmp_path):
    cohort_dir = tmp_path / "detective"
    cohort_dir.mkdir()
    (cohort_dir / "h5.csv").write_text("unreadable cohort with deliberately invalid header")
    (tmp_path / "funding").mkdir()
    result = engine.build_detective_file_snapshot(data_dir=tmp_path, state_dir=tmp_path, now_ms=T)
    research = result["holes"]["H5"]["research"]
    assert research == {"status": "UNREGISTERED", "local_sources_present": ["funding"], "metrics": None}
    assert result["summary"]["top_ranked_holes"] == []
