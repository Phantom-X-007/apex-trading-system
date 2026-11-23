import hashlib

import numpy as np
import pandas as pd
import pytest

from apex.strategies.price_action import BAR, DECISION_DELAY, build_signals


def bars(closes):
    index = pd.date_range("2026-01-01", periods=len(closes), freq=BAR)
    close = np.asarray(closes, dtype=float)
    return pd.DataFrame(
        {"open": close, "high": close + 1, "low": close - 1, "close": close,
         "arrival_ts": index + BAR + pd.Timedelta(seconds=1)},
        index=index,
    )


def test_efficient_trend_direction():
    up = bars(np.arange(100, 122))
    down = bars(np.arange(122, 100, -1))
    assert build_signals(up)["efficient_trend"].iloc[-1] == 1
    assert build_signals(down)["efficient_trend"].iloc[-1] == -1
    assert not build_signals(bars([100] * 22)).to_numpy().any()


@pytest.mark.parametrize(("low", "high", "expected"), [(99, 104, -1), (96, 101, 1), (96, 104, 0)])
def test_failed_breakout(low, high, expected):
    frame = bars([100] * 21)
    frame.loc[frame.index[-1], ["low", "high"]] = [low, high]
    assert build_signals(frame)["failed_breakout"].iloc[-1] == expected


@pytest.mark.parametrize(("close", "expected"), [(103, 1), (97, -1), (100, 0)])
def test_compression_breakout(close, expected):
    frame = bars([90, 110] * 7 + [90] + [100] * 5 + [close])
    assert build_signals(frame)["compression_breakout"].iloc[-1] == expected


def test_missing_and_late_bars_break_windows():
    frame = bars(np.arange(100, 125))
    late = frame.index[-2]
    frame.loc[late, "arrival_ts"] = late + BAR + DECISION_DELAY + pd.Timedelta(seconds=1)
    result = build_signals(frame)
    assert result.index[-1] == frame.index[-1] + BAR + DECISION_DELAY
    assert result["efficient_trend"].iloc[-1] == 0
    pd.testing.assert_frame_equal(result, build_signals(frame.drop(late)))


def test_arrival_assumption_requires_opt_in():
    frame = bars(np.arange(100, 125)).drop(columns="arrival_ts")
    with pytest.raises(ValueError, match="arrival_ts"):
        build_signals(frame)
    assert build_signals(frame, assume_on_time=True)["efficient_trend"].iloc[-1] == 1


def test_future_changes_preserve_every_prefix_hash():
    rng = np.random.default_rng(9)
    frame = bars(100 + rng.normal(0, 2, 60).cumsum())
    original = build_signals(frame)
    for cutoff in range(len(frame)):
        alternate = frame.copy()
        future = alternate.index[cutoff + 1:]
        alternate.loc[future, ["open", "high", "low", "close"]] *= rng.uniform(
            0.1, 5.0, len(future)
        )[:, None]
        left = original.iloc[:cutoff + 1].to_csv().encode()
        right = build_signals(alternate).iloc[:cutoff + 1].to_csv().encode()
        assert hashlib.sha256(left).digest() == hashlib.sha256(right).digest()


def test_cli_emits_decision_times_and_targets(tmp_path, monkeypatch, capsys):
    from apex.strategies.price_action import main

    source = tmp_path / "hourly.csv"
    frame = bars(np.arange(100, 122))
    frame.to_csv(source, index_label="open_ts")
    monkeypatch.setattr("sys.argv", ["price_action", str(source)])
    main()
    rows = capsys.readouterr().out.splitlines()
    assert rows[0] == "decision_ts,efficient_trend,failed_breakout,compression_breakout"
    assert rows[-1] == "2026-01-01 22:00:05,1,0,0"
