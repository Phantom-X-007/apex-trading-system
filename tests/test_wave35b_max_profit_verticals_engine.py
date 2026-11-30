import importlib
import json
import numpy as np
import pandas as pd
import pytest


@pytest.fixture(scope="module")
def engine():
    return importlib.import_module("apex.max_profit_verticals_engine")


def test_snapshot_is_deterministic_and_strict_json(engine, tmp_path):
    stamp = 1_790_000_000_000
    snapshot = engine.build_max_profit_verticals_snapshot(tmp_path, stamp)
    assert snapshot == engine.build_max_profit_verticals_snapshot(tmp_path, stamp)
    assert snapshot["schema"] == "apex.max_profit_verticals.v1"
    assert snapshot["target_control_center_version"] == "21.15.0"
    assert snapshot["data_origin"] == "CI_DETERMINISTIC_BENCHMARK"
    assert snapshot["paper_shadow_only"] and snapshot["viewer_safe"]
    assert not snapshot["live_order_capable"]
    assert len(snapshot["verticals"]) == 10
    assert len({row["vertical_id"] for row in snapshot["verticals"]}) == 10
    assert snapshot["causality_proof"]["passed"]
    assert snapshot["causality_proof"]["negative_control_detected"]
    assert len(snapshot["snapshot_sha256"]) == 64
    assert str(tmp_path) not in json.dumps(snapshot, allow_nan=False)
    assert snapshot["summary"]["dsr_trials"] == 330
    assert sum(snapshot["summary"]["counts_by_verdict"].values()) == 10
    for row in snapshot["verticals"]:
        assert row["daily_returns_compact"], row["vertical_id"]
        assert row["pbo"] is not None
        assert row["trade_count"] > 0, row["vertical_id"]
    structural = snapshot["verticals"][-1]["structural_yield"]
    assert structural["verdict"] == "SUBSYSTEM_STRUCTURAL"
    assert "full_sharpe" not in structural


def test_next_close_fill_cost_funding_and_stress(engine):
    index = pd.date_range("2025-01-01", periods=6, freq="D")
    prices = pd.DataFrame({"A": [100, 110, 121, 121, 121, 121]}, index=index)
    targets = pd.DataFrame({"A": [1, 0, 0, 0, 0, 0]}, index=index)
    funding = pd.DataFrame({"A": [0, .03, .01, 0, 0, 0]}, index=index)
    result = engine._execute(prices, targets, funding, {"A": engine.PERP_COST}, "D")
    # Enter at 110, earn 121/110 - 1, pay only the settlement held through.
    assert result.net.to_list() == pytest.approx([0, -.00105, .08895, 0, 0, 0])
    assert result.stress.to_list() == pytest.approx([0, -.0021, .0879, 0, 0, 0])
    assert result.fills.sum() == 2


def test_nonfinite_marks_cannot_fill_and_gap_is_marked_when_price_returns(engine):
    index = pd.date_range("2025-01-01", periods=5, freq="h")
    prices = pd.DataFrame({"A": [100, 100, np.inf, 110, 110]}, index=index)
    targets = pd.DataFrame({"A": [1, 0, 0, 0, 0]}, index=index)
    result = engine._execute(prices, targets, None, {"A": engine.PERP_COST}, "h")
    assert result.net.to_list() == pytest.approx([0, -.00105, 0, .09895, 0])
    assert result.fills.to_list() == [0, 1, 0, 1, 0]


def test_partial_real_data_does_not_fill_missing_sleeves_with_ci_prices(engine, tmp_path):
    pytest.importorskip("pyarrow")
    source = tmp_path / "binance_bvol"
    source.mkdir()
    pd.DataFrame({"iv": [55.0, np.inf, 61.0]}, index=pd.date_range("2025-01-01", periods=3)).to_parquet(
        source / "BTC.parquet"
    )
    snapshot = engine.build_max_profit_verticals_snapshot(tmp_path, 1_750_000_000_000)
    assert snapshot["data_origin"] == "LOCAL_REAL_PARQUET"
    row = snapshot["verticals"][3]
    assert row["bar_count"] == 2
    assert row["verdict"] == "INSUFFICIENT_REAL_BARS"
    assert row["full_sharpe"] is None
    assert row["daily_returns"] == []
    assert all(row["data_provenance"] == "LOCAL_REAL_PARQUET" for row in snapshot["verticals"])


def test_funding_uses_only_prints_available_at_signal_time(engine, tmp_path):
    pytest.importorskip("pyarrow")
    stamp = pd.Timestamp("2025-01-01 01:00:00.120")
    earlier = pd.date_range(end="2025-01-01 00:00", periods=20, freq="h")
    data = pd.DataFrame({"rate": [0.0] * 20 + [.001]}, index=earlier.append(pd.DatetimeIndex([stamp])))
    path = tmp_path / "funding.parquet"
    data.to_parquet(path)
    index = pd.date_range(earlier[0], "2025-01-01 03:00", freq="h")
    observed = engine._read(path, ("rate",), pd.Timestamp("2025-01-02"))["rate"]
    estimates, cash = engine._hourly_funding({"A": observed}, index, {"A"})
    assert estimates.loc["2025-01-01 01:00", "A"] == 0
    assert estimates.loc["2025-01-01 02:00", "A"] == pytest.approx(.001)
    assert cash.loc["2025-01-01 01:00", "A"] == pytest.approx(.001)
    assert cash["A"].sum() == pytest.approx(.001)


def test_atomic_spread_rebalance_refuses_a_missing_leg(engine):
    index = pd.date_range("2025-01-01", periods=4, freq="h")
    prices = pd.DataFrame({"A": [100, 100, 100, 100], "B": [100, np.nan, 100, 100]}, index=index)
    targets = pd.DataFrame({"A": [.5, .5, 0, 0], "B": [-.5, -.5, 0, 0]}, index=index)
    costs = dict.fromkeys(prices, engine.PERP_COST)
    result = engine._execute(prices, targets, None, costs, "h", atomic_book=True)
    assert result.fills.to_list() == [0, 0, 2, 2]
    assert result.net.to_list() == pytest.approx([0, 0, -.00105, -.00105])


def test_packed_delisting_cannot_fill_at_the_next_events_price(engine):
    index = pd.date_range("2025-01-01", periods=6, freq="h")
    prices = pd.DataFrame({"P:0": [100, 100, np.nan, np.nan, 1000, 1000]}, index=index)
    targets = pd.DataFrame({"P:0": [.25, 0, 0, 0, 0, 0]}, index=index)
    cohorts = pd.DataFrame({"P:0": [1, 1, 1, np.nan, 2, 2]}, index=index)
    result = engine._execute(prices, targets, None, {"P:0": engine.PERP_COST}, "h", cohorts=cohorts)
    assert result.unpriced_event_exits == 1
    assert result.fills.to_list() == [0, 1, 0, 0, 0, 0]
    assert result.net.to_list() == pytest.approx([0, -.0002625, 0, -.25, 0, 0])


def test_daily_alignment_keeps_weekend_returns_and_applies_calendar_purge(engine):
    crypto_dates = pd.date_range("2025-01-01", periods=100, freq="D")
    etf_dates = crypto_dates[crypto_dates.dayofweek < 5]
    etf = engine._calendar(pd.Series(.04, index=etf_dates), crypto_dates[-1])
    crypto = pd.Series(.02, index=crypto_dates)
    common = engine._blend([etf, crypto], shared=True)
    assert common.loc["2025-01-04"] == pytest.approx(.01)
    ins, oos = engine._split(crypto_dates)
    assert len(ins) == 60
    assert len(oos) == 30
    assert (oos[0] - ins[-1]).days == 11


def test_unlock_cannot_trade_an_unlisted_schedule(engine):
    index = pd.date_range("2025-01-01", periods=35, freq="D")
    schedule = pd.DataFrame({"A": [100] * 31 + [103] * 4, "UNLISTED": [100] * 31 + [130] * 4}, index=index)
    prices = pd.DataFrame({"A": 100.0}, index=index)
    btc = pd.DataFrame({"BTC": np.arange(100, 135)}, index=index)
    weights = engine._unlocks(prices, schedule, btc, prices * 0)
    assert list(weights) == ["A"]
    assert weights["A"].iloc[32] == 0
    assert weights["A"].iloc[33] == 1
