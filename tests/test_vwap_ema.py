import numpy as np
import pandas as pd

from apex import vwap_ema as V


def _m1(prices, start="2024-03-01"):
    idx = pd.date_range(start, periods=len(prices), freq="1min")
    p = np.asarray(prices, float)
    return pd.DataFrame({"open": p, "high": p * 1.0002, "low": p * 0.9998, "close": p, "qvol": 1e6}, index=idx)


def test_bars_are_three_minutes_with_a_vwap_anchored_each_utc_day_and_no_look_ahead():
    m = _m1(np.linspace(100, 110, 6 * 24 * 60 // 3 * 3))
    b = V.bars(m.iloc[: 3 * 24 * 60])
    assert (b.index[1] - b.index[0]) == pd.Timedelta(minutes=3)
    d2 = b[b["day"] == b["day"].iloc[-1]]
    assert abs(d2["vwap"].iloc[0] - d2["close"].iloc[0]) / d2["close"].iloc[0] < 1e-3      # the VWAP restarts at 00:00
    full = V.bars(m)
    assert np.allclose(full["vwap"].iloc[: len(b)].to_numpy(), b["vwap"].to_numpy())       # later minutes change nothing before them
    assert np.allclose(full["late_open"].iloc[:5].to_numpy(), m["open"].iloc[[1, 4, 7, 10, 13]].to_numpy())


def _arrays(c, vw, ema, o=None, h=None, l=None):
    c = np.asarray(c, float)
    n = len(c)
    o = c.copy() if o is None else np.asarray(o, float)
    h = np.maximum(o, c) if h is None else np.asarray(h, float)
    l = np.minimum(o, c) if l is None else np.asarray(l, float)
    first = np.zeros(n, np.bool_)
    first[0] = True
    last = np.zeros(n, np.bool_)
    last[-1] = True
    return o, h, l, c, o.copy(), np.asarray(vw, float), np.asarray(ema, float), first, last


def test_a_wick_through_the_vwap_in_the_emas_direction_enters_next_bar_and_the_ema_break_exits():
    c = [100, 101, 101.5, 102, 103, 104, 103.5, 103.2, 102, 102]
    vw = [100.5] * 10
    ema = [101, 101, 101, 101.5, 102, 103, 103.6, 103.0, 102.5, 102.3]
    o, h, l, c, lo, vw, ema, first, last = _arrays(c, vw, ema)
    l[2] = 100.4                                                                  # bar 2 wicks under the VWAP and closes above it
    ent, side, ret, rr = V.simulate(o, h, l, c, lo, vw, ema, first, last, 0, np.ones(10, np.int64), False, 0.0, 0.0)
    assert ent[0] == 3 and side[0] == 1
    assert ret[0] > 0                                                             # in at 102, out after bar 6 closes under the EMA


def test_the_fixed_reading_takes_two_r_and_a_flipped_control_loses_it():
    c = [100, 101, 101.5, 102, 102.5, 103, 104, 106, 106, 106]
    vw, ema = [100.5] * 10, [101] * 10
    o, h, l, c, lo, vw, ema, first, last = _arrays(c, vw, ema)
    l[2] = 100.4
    ent, side, ret, rr = V.simulate(o, h, l, c, lo, vw, ema, first, last, 1, np.ones(10, np.int64), False, 0.0, 0.0)
    assert side[0] == 1 and abs(rr[0] - 2.0) < 1e-9
    ent2, side2, ret2, _ = V.simulate(o, h, l, c, lo, vw, ema, first, last, 1, -np.ones(10, np.int64), False, 0.0, 0.0)
    assert side2[0] == -1 and ret2[0] < 0


def test_every_reading_is_out_by_the_days_last_bar():
    c = [100, 101, 101.5, 102, 102.2, 102.3]
    vw, ema = [100.5] * 6, [101] * 6
    o, h, l, c, lo, vw, ema, first, last = _arrays(c, vw, ema)
    l[2] = 100.4
    for mode in (0, 1, 2):
        ent, side, ret, rr = V.simulate(o, h, l, c, lo, vw, ema, first, last, mode, np.ones(6, np.int64), False, 0.0, 0.0)
        assert len(ent) == 1 and abs(ret[0] - (102.3 / 102 - 1)) < 1e-12


def test_judge_runs_end_to_end_on_minutes(tmp_path):
    rng = np.random.default_rng(3)
    n = 6 * 24 * 60
    p = 100 * np.exp(np.cumsum(rng.normal(0, 8e-4, n)))
    idx = pd.date_range("2024-03-01", periods=n, freq="1min")
    m = pd.DataFrame({"open": p, "high": p * (1 + rng.random(n) * 1e-3), "low": p * (1 - rng.random(n) * 1e-3), "close": p,
                      "qvol": 1e6 * (1 + rng.random(n))}, index=idx)
    m.to_parquet(tmp_path / "BTC.parquet")
    f = {"BTC": V.coin_frame("BTC", tmp_path)}
    r = V.judge(f, "vwap_ema_trail", ("2024-03-01", "2024-03-06"), seeds=2)
    assert r["trades"] > 10 and set(r) >= {"sharpe", "late", "double", "control_mean", "passes"}
