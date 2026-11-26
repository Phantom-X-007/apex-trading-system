import sys
from datetime import datetime
from decimal import Decimal as D, localcontext
from pathlib import Path
from subprocess import run

import numpy as np
import pytest

from apex import replay_harness as replay
from apex.data_catalog import build_catalog
from apex.trials import REGISTRY_TRIALS


def test_causality_passes_exact_prefixes_and_is_seeded():
    bars = [{"close": D(i)} for i in range(1, 10)]

    def cumulative(rows):
        return [sum(row["close"] for row in rows[:i + 1]) for i in range(len(rows))]

    proof = replay.prove_causality(cumulative, bars, cuts=[2, 5, 8], seed=17)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert set(proof["prefix_sha256"]) == {2, 5, 8}
    assert all(len(digest) == 64 for digest in proof["prefix_sha256"].values())
    assert proof == replay.prove_causality(cumulative, bars, cuts=[2, 5, 8], seed=17)
    assert bars[0]["close"] == D(1)


def test_causality_reports_exact_lookahead_index():
    bars = [{"close": float(i)} for i in range(1, 9)]

    def next_close(rows):
        return [row["close"] for row in rows[1:]] + [0.0]

    proof = replay.prove_causality(next_close, bars, cuts=[4])
    assert proof["passed"] is False
    assert proof["offending_index"] == 3
    assert proof["actual_sha256"] != proof["prefix_sha256"][4]


@pytest.mark.parametrize("values", [(0.0, -0.0), (D("1.00"), D("1.0"))])
def test_causality_checks_representation_and_sample_length(values):
    def length_leak(rows):
        return [values[len(rows) == 2]] * len(rows)

    proof = replay.prove_causality(length_leak, [1, 2, 3], cuts=[2])
    assert proof["passed"] is False
    assert proof["offending_index"] == 0


def test_causality_fails_closed_on_incomplete_output():
    with pytest.raises(ValueError, match="one value per bar"):
        replay.prove_causality(lambda rows: [0.0], [1, 2, 3])


def test_replay_exact_tape_accounting():
    bars = [
        {"timestamp": "2026-01-01T00:58:00", "bid": "99", "ask": "101"},
        {"timestamp": "2026-01-01T00:59:00", "bid": "99", "ask": "101"},
        {"timestamp": "2026-01-01T01:00:00", "bid": "98", "ask": "100",
         "mark": "102", "funding_rate": "0.001"},
        {"timestamp": "2026-01-01T01:01:00", "bid": "95", "ask": "97"},
        {"timestamp": "2026-01-01T01:02:00", "bid": "95", "ask": "97"},
    ]
    targets = [D("0.129"), D("0.059"), 0, D("0.109"), 0]
    result = replay.simulate_replay(bars, targets, sz_decimals=2, initial_cash=D("1000"))
    trades = result["trades"]
    assert [(t["size"], t["price"], t["fee"]) for t in trades] == [
        (D("0.12"), D("101"), D("0.005454")),
        (D("-0.07"), D("98"), D("0.003087")),
        (D("-0.05"), D("95"), D("0.0021375")),
    ]
    assert [t["timestamp"] for t in trades] == [
        datetime(2026, 1, 1, 0, 59), datetime(2026, 1, 1, 1), datetime(2026, 1, 1, 1, 1),
    ]
    assert result["equity_curve"][2]["funding"] == D("-0.01224")
    assert result["equity_curve"][-1]["cash"] == D("999.4670815")
    assert result["equity_curve"][-1]["position"] == 0
    assert len(result["replay_sha256"]) == 64
    with localcontext() as context:
        context.prec = 8
        assert replay.simulate_replay(
            bars, targets, sz_decimals=2, initial_cash=1000,
        )["replay_sha256"] == result["replay_sha256"]
    assert result["metrics"]["total_fees"] == D("0.0106785")
    assert result["metrics"]["total_funding"] == D("-0.01224")
    assert result["metrics"]["trade_count"] == 3
    assert result["metrics"]["turnover"] == D("0.02373")
    assert result["metrics"]["total_return"] == D("-0.0005329185")
    assert result["metrics"]["max_drawdown"] > 0


@pytest.mark.parametrize(
    ("market", "liquidity", "fee"), [("perp", "maker", "0.015009"), ("spot", "taker", "0.070042")],
)
def test_fallback_spread_slippage_and_fee_tiers(market, liquidity, fee):
    bars = [{"timestamp": i, "mid": "100"} for i in range(3)]
    result = replay.simulate_replay(
        bars, [1, 0, 0], market=market, liquidity=liquidity,
        half_spread_bp=2, slip_bp=4, sz_decimals=1,
    )
    buy, sell = result["trades"]
    assert (buy["price"], sell["price"], buy["fee"]) == (D("100.06"), D("99.94"), D(fee))


def test_tape_depth_caps_fill_and_small_reversal_still_reduces():
    bars = [
        {"timestamp": i, "bid": "99", "ask": "101", "ask_sz": "0.159"} for i in range(3)
    ]
    result = replay.simulate_replay(bars, [1, D("-0.09"), 0], sz_decimals=2)
    assert [trade["size"] for trade in result["trades"]] == [D("0.15"), D("-0.15")]
    assert result["equity_curve"][-1]["position"] == 0


def test_short_funding_tick_rounding_and_exact_min_opening_notional():
    bars = [
        {"timestamp": "2026-01-01T00:58:00", "bid": "100.04", "ask": "100.06"},
        {"timestamp": "2026-01-01T00:59:00", "bid": "100.04", "ask": "100.06"},
        {"timestamp": "2026-01-01T01:00:00", "bid": "100.04", "ask": "100.06",
         "mark": "101", "funding_rate": "0.001"},
    ]
    result = replay.simulate_replay(bars, [D("-0.10"), 0, 0], sz_decimals=2, price_tick=D("0.10"))
    assert [(trade["size"], trade["price"]) for trade in result["trades"]] == [
        (D("-0.10"), D("100.00")), (D("0.10"), D("100.10")),
    ]
    assert result["metrics"]["total_funding"] == D("0.0101")


@pytest.mark.parametrize("bar", [
    {"bid": "100", "ask": "100"},
    {"bid": "NaN", "ask": "101"},
    {"bid": "99"},
])
def test_replay_rejects_unusable_quote(bar):
    with pytest.raises(ValueError):
        replay.simulate_replay([{"timestamp": 0, **bar}], [0], sz_decimals=2)


def test_non_hourly_funding_is_rejected():
    bars = [{"timestamp": 60_000, "mid": "100", "funding_rate": "0.001"}]
    with pytest.raises(ValueError, match="UTC hour"):
        replay.simulate_replay(bars, [0], sz_decimals=2)


def test_walk_forward_purges_overlapping_labels_and_enforces_embargo():
    ends = np.arange(25) + 3
    folds = list(replay.purged_walk_forward(25, label_ends=ends, min_train=10, n_splits=3, embargo=2))
    assert [(test[0], test[-1]) for _, test in folds] == [(10, 14), (15, 19), (20, 24)]
    assert [train[-1] for train, _ in folds] == [4, 9, 14]
    for train, test in folds:
        assert not np.intersect1d(train, test).size
        assert ends[train].max() < test[0] - 2
    with pytest.raises(ValueError, match="embargo"):
        list(replay.purged_walk_forward(25, embargo=0))


def test_dsr_deflates_for_multiple_trials_and_defaults_to_registry():
    returns = np.random.default_rng(45).normal(0.20, 1, size=250)
    one = replay.deflated_sharpe_ratio(returns, n_trials=1, var_sr_trials=0.01)
    many = replay.deflated_sharpe_ratio(returns, n_trials=REGISTRY_TRIALS, var_sr_trials=0.01)
    assert one > 0.95
    assert many < one - 0.5
    assert replay.deflated_sharpe_ratio(returns, var_sr_trials=0.01) == many


def test_cscv_pbo_separates_persistent_winner_from_noise():
    noise = np.random.default_rng(2).normal(size=(240, 12))
    noise_pbo = replay.probability_of_backtest_overfitting(noise, n_splits=8)
    edge = noise.copy()
    edge[:, 0] += 1.0
    assert noise_pbo >= 0.3
    assert replay.probability_of_backtest_overfitting(edge, n_splits=8) == 0.0
    assert replay.probability_of_backtest_overfitting(np.tile(noise[:, :1], (1, 4)), n_splits=8) == 1


@pytest.mark.parametrize("clock_sql", [
    "TIMESTAMP '2026-01-01' + i * INTERVAL '1 minute'",
    "1767225600000 + i * 60000",
    "CAST(TIMESTAMP '2026-01-01' + i * INTERVAL '1 minute' AS VARCHAR)",
])
def test_zero_copy_catalog_loads_parquet_with_native_and_tape_timestamps(tmp_path, clock_sql):
    duckdb = pytest.importorskip("duckdb")
    root = tmp_path / "data"
    bars_dir = root / "HL-Bars"
    bars_dir.mkdir(parents=True)
    raw = bars_dir / "sample.parquet"
    with duckdb.connect() as conn:
        conn.execute(
            f"COPY (SELECT {clock_sql} AS time, 99.00::DECIMAL(8,2) + i AS bid, "
            "101.00::DECIMAL(8,2) + i AS ask FROM range(3) AS t(i) ORDER BY i DESC) "
            "TO ? (FORMAT PARQUET)", [str(raw)],
        )
    before = raw.read_bytes()
    db = tmp_path / "catalog.duckdb"
    assert build_catalog(root, db)["views_created"] == ["hl_bars"]
    db_before = db.read_bytes()
    rows = replay.load_bars_from_catalog(
        db, "HL-Bars", start="2026-01-01T01:00:00+01:00", end=datetime(2026, 1, 1, 0, 2),
    )
    assert [row["timestamp"] for row in rows] == [
        datetime(2026, 1, 1, 0, 0), datetime(2026, 1, 1, 0, 1),
    ]
    assert [row["bid"] for row in rows] == [D("99.00"), D("100.00")]
    assert replay.simulate_replay(rows, [1, 0], sz_decimals=2)["trades"][0]["price"] == D("102")
    assert raw.read_bytes() == before
    assert db.read_bytes() == db_before


def test_module_import_does_not_load_duckdb():
    run(
        [sys.executable, "-X", "specialize=0", "-c",
         "import sys; sys.modules['duckdb'] = None; import apex.replay_harness"],
        cwd=Path(__file__).resolve().parents[1], check=True,
    )
