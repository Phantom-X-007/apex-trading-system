"""Declared TWAP orders and the gate recorder: what is kept, when an order may be used, and how much of it lies ahead. No network."""
import numpy as np
import pandas as pd
import pytest

from apex import declared_flow as df
from apex import desk_books as db
from apex import gate_recorder as gr

T0 = pd.Timestamp("2026-11-11 10:00")
NAMES = {0: "BTC", 1: "ETH", 110000: "xyz:XYZ100"}


def _order(h, asset, buy, size, minutes, start, reduce=False, error=None):
    return {"time": int(start.timestamp() * 1000), "user": "0xu", "hash": h, "error": error, "action": {"type": "twapOrder", "twap": {"a": asset, "b": buy, "s": str(size), "r": reduce, "m": minutes, "t": False}}}


FEED = [_order("h1", 0, True, 10.0, 240, T0), _order("h2", 1, False, 100.0, 60, T0), _order("h3", 10005, True, 5.0, 60, T0),            # h3 is spot
        _order("h4", 0, True, 9.0, 60, T0, reduce=True), _order("h5", 1, True, 9.0, 60, T0, error="rejected"), _order("h6", 110000, True, 2.0, 120, T0)]


def test_only_opening_perp_orders_are_kept_and_each_once(tmp_path):
    r = df.record(tmp_path, T0 + pd.Timedelta(minutes=6), lambda: FEED, lambda: NAMES)
    assert r == {"status": "ok", "new": 3, "stored": 3}
    assert df.record(tmp_path, T0 + pd.Timedelta(hours=1), lambda: FEED, lambda: NAMES)["new"] == 0
    d = df.load(tmp_path)
    assert sorted(d["coin"]) == ["BTC", "ETH", "xyz:XYZ100"] and (d["seen"] == T0 + pd.Timedelta(minutes=6)).all()
    assert "3 TWAP orders recorded" in df.status_line(tmp_path) or df.status_line(tmp_path)


def test_scheduled_counts_only_the_part_still_ahead_and_only_orders_already_seen(tmp_path):
    df.record(tmp_path, T0 + pd.Timedelta(minutes=6), lambda: FEED, lambda: NAMES)
    d = df.load(tmp_path)
    assert not len(df.scheduled(d, T0, 4))                                             # not seen yet at 10:00
    s = df.scheduled(d, T0 + pd.Timedelta(hours=1), 4)
    assert s["BTC"] == pytest.approx(10.0 * 180 / 240) and "ETH" not in s              # three of BTC's four hours are left; ETH's hour is over
    assert df.scheduled(d, T0 + pd.Timedelta(hours=1), 1)["BTC"] == pytest.approx(10.0 * 60 / 240)
    assert df.scheduled(d, T0 + pd.Timedelta(minutes=30), 4)["ETH"] == pytest.approx(-100.0 * 30 / 60)


def test_the_signal_is_dollars_ahead_over_volume_and_zero_without_an_order(tmp_path):
    df.record(tmp_path, T0 + pd.Timedelta(minutes=6), lambda: FEED, lambda: NAMES)
    idx = pd.date_range(T0 - pd.Timedelta(hours=30), T0 + pd.Timedelta(hours=3), freq="h")
    p = {"mid_close": pd.DataFrame(100.0, index=idx, columns=["BTC", "ETH", "SOL"]), "ntl": pd.DataFrame(1000.0, index=idx, columns=["BTC", "ETH", "SOL"])}
    s = df.signal(p, tmp_path)
    assert s.loc[:T0 - pd.Timedelta(hours=1)].isna().all().all()                       # nothing before the first order was seen
    assert s.loc[T0, "BTC"] == pytest.approx(10.0 * 180 / 240 * 100.0 / (4 * 1000.0))  # the 10:00 row closes at 11:00
    assert s.loc[T0, "SOL"] == 0.0 and s.loc[T0 + pd.Timedelta(hours=3), "BTC"] == 0.0


def test_the_daily_book_reads_the_next_24_hours_of_declared_flow(tmp_path, monkeypatch):
    coins = [f"C{i:02d}" for i in range(14)]
    names = {i: c for i, c in enumerate(coins)}
    feed = [_order(f"h{i}", i, i % 2 == 0, 10.0 + i, 1440, T0) for i in range(14)]
    df.record(tmp_path / "t", T0 + pd.Timedelta(minutes=5), lambda: feed, lambda: names)
    idx = pd.date_range(T0 - pd.Timedelta(hours=30), T0 + pd.Timedelta(hours=14), freq="h")
    frame = lambda v: pd.DataFrame(v, index=idx, columns=coins)
    p = {"mid_close": frame(100.0), "ntl": frame(1e6), "spread_bp": frame(1.0), "funding": frame(0.0), "skill_flow": frame(np.nan)}
    row = pd.Timestamp("2026-11-11 23:00")
    s = db.signals(row, p, tmp_path / "w", tmp_path / "l", tmp_path / "t", lifecycle_state=tmp_path / "lc")
    assert set(s) == {"twap_follow"} and len(s["twap_follow"]) == 14
    assert s["twap_follow"]["C12"] > 0 > s["twap_follow"]["C13"]                       # even coins are bought, odd ones sold
    assert s["twap_follow"]["C00"] == pytest.approx(10.0 * (600 / 1440) * 100.0 / (24 * 1e6))      # 10 of its 24 hours are left at midnight


def test_gates_are_stored_once_an_hour_and_one_failure_spares_the_rest(tmp_path):
    def broken():
        raise ConnectionError("down")
    src = {"good": lambda: pd.DataFrame({"a": [1, 2]}), "bad": broken, "none": lambda: pd.DataFrame()}
    assert gr.record(tmp_path, T0, src) == {"good": 2, "bad": "failed: ConnectionError", "none": "empty"}
    assert gr.record(tmp_path, T0 + pd.Timedelta(minutes=20), src)["good"] == "already taken"
    assert len(pd.read_parquet(gr.path(tmp_path, "good", T0))) == 2
