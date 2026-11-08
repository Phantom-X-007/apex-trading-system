import io
import zipfile

import numpy as np
import pandas as pd

from apex import bayes_fresh2 as bf


def _zip(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("x.csv", text)
    return buf.getvalue()


def test_candidates_drop_used_renames_dated_and_non_crypto():
    used = {"BTC", "MATIC", "POL", "KPEPE", "1000PEPE"}
    syms = ["BTCUSDT", "POLUSDT", "1000PEPEUSDT", "ETHUSDT_240329", "DEFIUSDT", "USDCUSDT", "IOTAUSDT", "BATBUSD", "币安USDT"]
    assert bf.candidates(syms, used) == ["IOTAUSDT"]


def test_pick_is_earliest_first_ties_alphabetical_and_needs_history_and_funding():
    m = lambda a, n: [str(p) for p in pd.period_range(a, periods=n, freq="M")]
    listing = {"ZZZUSDT": {"klines": m("2020-01", 30), "funding": ["2020-01"]},
               "AAAUSDT": {"klines": m("2020-01", 30), "funding": ["2020-01"]},
               "LATEUSDT": {"klines": m("2021-01", 30), "funding": ["2021-01"]},
               "SHORTUSDT": {"klines": m("2019-06", 20), "funding": ["2020-01"]},
               "NOFUNDUSDT": {"klines": m("2020-01", 30), "funding": []}}
    assert bf.pick(listing, 2) == ["AAAUSDT", "ZZZUSDT"]
    assert bf.pick(listing, 5) == ["AAAUSDT", "ZZZUSDT", "LATEUSDT"]


def test_parse_klines_header_and_microseconds():
    bare = "1577836800000,1,2,0.5,1.5,10,0,0,0,0,0,0\n"
    head = "open_time,open,high,low,close,volume,close_time,qv,count,tb,tbq,ignore\n1735689600000000,1,2,0.5,1.5,10,0,0,0,0,0,0\n"
    a, b = bf.parse_klines(_zip(bare)), bf.parse_klines(_zip(head))
    assert a.index[0] == pd.Timestamp("2020-01-01") and b.index[0] == pd.Timestamp("2025-01-01")
    assert list(a.columns) == ["open", "high", "low", "close", "volume"] and a["close"].iloc[0] == 1.5


def test_roll_keeps_values_and_shifts_at_least_30_days():
    w = pd.Series(np.arange(1000.0))
    r = bf.roll(w, np.random.default_rng(0))
    assert sorted(r) == sorted(w)
    k = int(np.argmax(r.to_numpy() == 0.0))
    assert bf.MIN_SHIFT <= k <= len(w) - bf.MIN_SHIFT


def test_trading_bars_cuts_only_a_terminal_frozen_run():
    idx = pd.date_range("2024-01-01", periods=6, freq="1h")
    d = pd.DataFrame({"close": 1.0, "volume": [5, 0, 5, 5, 0, 0]}, index=idx)
    cut, was = bf.trading_bars(d)
    assert was and cut.index[-1] == idx[3]
    full, was2 = bf.trading_bars(d.assign(volume=[5, 0, 5, 5, 0, 1]))
    assert not was2 and len(full) == 6


def test_book_divides_by_fixed_slots():
    idx = pd.date_range("2024-01-01", periods=12, freq="4h")
    d = pd.DataFrame({"open": np.linspace(100, 111, 12)}, index=idx)
    w = pd.Series(1.0, index=idx)
    days = pd.date_range("2024-01-01", "2024-01-02", freq="D")
    one = bf.book({("A", 30): (d, w, None)}, days, 1)
    four = bf.book({("A", 30): (d, w, None)}, days, 4)
    assert np.allclose(one / 4, four)
