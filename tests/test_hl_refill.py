"""Refill: events must be picked against usual depth, a tape gap must not pass for a lag, and too few events must not read as an answer."""
import gzip

import numpy as np
import pandas as pd
import pytest

from apex import hl_refill as hf


def _frame(depths, mids=None, step=10_000):
    t = np.arange(len(depths)) * step
    return pd.DataFrame({"mid": mids if mids is not None else [100.0] * len(depths), "bid_usd": depths, "ask_usd": depths}, index=t)


def test_depth_counts_only_the_band_around_the_mid(tmp_path):
    p = tmp_path / "book/2026-11-06/00.csv.gz"
    p.parent.mkdir(parents=True)
    rows = ["0,X,B,0,99.95,10,1", "0,X,B,1,90,1000,1", "0,X,A,0,100.05,20,1", "0,X,A,1,110,1000,1", "0,Y,B,0,1,1,1", "0,Y,A,0,2,1,1"]
    with gzip.open(p, "wt", encoding="utf-8") as f:
        f.write("time,coin,side,level,px,sz,n\n" + "\n".join(rows) + "\n")
    d = hf.depth_series(tmp_path, "X")
    assert len(d) == 1 and d["mid"].iloc[0] == pytest.approx(100.0)
    assert d["bid_usd"].iloc[0] == pytest.approx(999.5) and d["ask_usd"].iloc[0] == pytest.approx(2001.0)


def test_replayed_trades_count_once(tmp_path):
    p = tmp_path / "trades/2026-11-06/00.csv.gz"
    p.parent.mkdir(parents=True)
    with gzip.open(p, "wt", encoding="utf-8") as f:
        f.write("time,coin,side,px,sz,tid,buyer,seller\n0,X,B,100,1,7,a,b\n0,X,B,100,1,7,a,b\n0,X,A,100,2,8,a,b\n")
    assert hf.flow_series(tmp_path, "X")["usd"].sum() == pytest.approx(300.0)


def test_flow_falls_in_the_interval_after_its_snapshot_and_by_side():
    depth = _frame([1.0, 1.0, 1.0])
    flow = pd.DataFrame({"time": [0, 9_999, 10_000, 15_000, 25_000], "side": ["B", "B", "B", "A", "B"], "usd": [1.0, 2.0, 4.0, 8.0, 16.0]})
    assert list(hf.interval_flow(depth, flow, "B")) == [3.0, 4.0, 0.0]        # the last snapshot's interval has no end, so it is left out
    assert list(hf.interval_flow(depth, flow, "A")) == [0.0, 8.0, 0.0]


def test_a_burst_is_one_event():
    flow = pd.Series([0, 60, 60, 60, 0, 60], index=[0, 10_000, 20_000, 30_000, 40_000, 400_000], dtype=float)
    assert hf.pick_events(flow, usual=100.0, cooldown_s=300) == [1, 5]


def test_events_are_chosen_against_usual_depth_not_the_moment():
    assert hf.pick_events(pd.Series([40.0]), usual=100.0) == []              # large only next to a momentarily thin book


def test_quiet_means_next_to_no_flow():
    flow = pd.Series([1.0, 50.0, 2.0], index=[0, 1_000_000, 2_000_000])
    assert hf.pick_quiet(flow, usual=100.0) == [0, 2]
    assert hf.pick_quiet(flow, usual=0.0) == []


def test_lags_count_from_the_end_of_the_interval_and_moves_follow_the_flow():
    depth = _frame([100.0] * 3 + [50.0, 80.0, 100.0] + [100.0] * 5, mids=[100.0] * 3 + [101.0] * 8)
    a = hf.around(depth, [2], "ask_usd", 1, lags=(10,))
    assert a["depth_10"].iloc[0] == pytest.approx(0.8)
    assert a["move_10"].iloc[0] == pytest.approx(100.0)
    assert hf.around(depth, [2], "bid_usd", -1, lags=(10,))["move_10"].iloc[0] == pytest.approx(-100.0)


def test_a_gap_in_the_tape_does_not_pass_for_a_lag():
    t = [0, 10_000, 20_000, 500_000]
    depth = pd.DataFrame({"mid": 100.0, "bid_usd": 100.0, "ask_usd": 100.0}, index=t)
    assert np.isnan(hf.around(depth, [1], "ask_usd", 1, lags=(30,))["depth_30"].iloc[0])


def test_an_empty_side_before_the_event_is_left_out():
    assert len(hf.around(_frame([0.0, 0.0, 0.0, 5.0]), [1], "ask_usd", 1, lags=(10,))) == 0


def test_refill_is_judged_against_quiet_intervals():
    quiet = pd.DataFrame({"depth_10": [0.8], "depth_30": [0.8]})
    assert hf.refill_seconds(pd.DataFrame({"depth_10": [0.5], "depth_30": [0.76]}), quiet, lags=(10, 30)) == 30
    assert hf.refill_seconds(pd.DataFrame({"depth_10": [0.5], "depth_30": [0.6]}), quiet, lags=(10, 30)) is None


def _tape(tmp_path, bursts):
    """A flat book for two hours, with a burst of buying at each given snapshot."""
    n = 720
    book, trades = [], []
    for i in range(n):
        t = i * 10_000
        book += [f"{t},X,B,0,99.99,1000,1", f"{t},X,A,0,100.01,1000,1"]
        if i in bursts:
            trades.append(f"{t + 1},X,B,100,1000,{i},a,b")
    for kind, head, rows in (("book", "time,coin,side,level,px,sz,n", book), ("trades", "time,coin,side,px,sz,tid,buyer,seller", trades)):
        p = tmp_path / f"{kind}/2026-11-06/00.csv.gz"
        p.parent.mkdir(parents=True)
        with gzip.open(p, "wt", encoding="utf-8") as f:
            f.write(head + "\n" + "\n".join(rows) + "\n")


def test_too_few_events_gives_no_answer(tmp_path, capsys):
    _tape(tmp_path, {100, 400})
    r = hf.study(tmp_path, "X")
    assert r["events"] == 2 and "refill_s" not in r
    hf.report(tmp_path, ["X"])
    assert "too few events" in capsys.readouterr().out


def test_end_to_end_a_book_that_never_dents_reads_as_refilled_at_once(tmp_path):
    _tape(tmp_path, set(range(40, 700, 31)))
    r = hf.study(tmp_path, "X")
    assert r["events"] >= hf.MIN_EVENTS and r["quiet"] >= hf.MIN_EVENTS
    assert r["refill_s"] == 10 and r["depth_10"] == pytest.approx(1.0)


def test_a_coin_with_no_tape_is_not_an_error(tmp_path):
    assert hf.study(tmp_path, "NONE")["events"] == 0
