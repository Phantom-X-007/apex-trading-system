import numpy as np
import pandas as pd

from apex import bayes_band_audit as A
from apex import bayes_v2 as bv


def _bars(n, freq="1h", seed=0):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq=freq)
    c = 100 * np.exp(np.cumsum(rng.normal(0.0003, 0.01, n)))
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) * 1.002, "low": np.minimum(o, c) * 0.998, "close": c,
                         "volume": rng.uniform(1, 2, n)}, index=idx)


def test_band_position_defaults_match_bayes_v2():
    p = pd.Series(np.random.default_rng(1).uniform(0, 1, 300))
    assert (A.band_position_p(p) == bv.band_position(p)).all()
    wide = A.band_position_p(p, 0.65, 0.35)
    assert (wide.abs() <= bv.band_position(p).abs() + 1).all()


def test_weights_and_components_reproduce_continuous_daily():
    raw = _bars(24 * 90, seed=2)
    rate = pd.Series(1e-4, index=pd.date_range("2024-01-01", periods=90 * 3, freq="8h"))
    d, w = A.weights(raw, 30, {})
    d2, w2 = bv.positions(raw, "band_vt", 30, "4h")
    assert np.allclose(w, w2)
    c = A.components(d, w, rate)
    x = bv.continuous_daily(d2, w2, rate)
    assert np.allclose(A.net(c).reindex(x.index, fill_value=0.0), x)
    assert np.allclose(c["tL"] + c["tS"], d.assign(t=w.shift(1).fillna(0).diff().abs().fillna(w.shift(1).fillna(0).abs()))["t"].groupby(d.index.floor("D")).sum())


def test_delay_shifts_and_fill_adjustment_sign():
    raw = _bars(24 * 60, seed=3)
    d, w = A.weights(raw, 30, {})
    c0, c1 = A.components(d, w), A.components(d, w, delay=1)
    assert abs((c0["tL"] + c0["tS"]).sum() - (c1["tL"] + c1["tS"]).sum()) < 1e-6 + float(w.abs().iloc[-1])
    fill = d["open"] * 1.001                                    # always filling 10 bp worse than the open
    c2 = A.components(d, w, fill_px=fill)
    turn = (w.shift(1).fillna(0.0).diff().fillna(w.shift(1).fillna(0.0)))
    assert np.isclose(c2["vadj"].sum(), -(turn * 0.001).sum())


def test_breakeven_and_drawdown_helpers():
    idx = pd.date_range("2024-01-01", periods=400, freq="D")
    rng = np.random.default_rng(4)
    c = pd.DataFrame({"gL": rng.normal(0.002, 0.01, 400), "gS": 0.0, "tL": 0.1, "tS": 0.0, "fL": 0.0, "fS": 0.0, "vadj": 0.0,
                      "expo": 1.0, "expoL": 1.0, "expoS": 0.0}, index=idx)
    be = A.breakeven_bp(c)
    if be is not None and be < 500:
        from apex import strat_lab as sl
        assert abs(sl.sharpe(A.net(c, be)) - 0.75) < 1e-3
    assert A.longest_drawdown_days(pd.Series([0.01, -0.02, 0.005, 0.005, 0.02, -0.01])) == 3


def test_first_hour_typical_takes_the_first_hour_of_each_bin():
    raw = _bars(8, seed=5)
    fh = A.first_hour_typical(raw, "4h")
    tp = (raw["high"] + raw["low"] + raw["close"]) / 3
    assert np.isclose(fh.iloc[0], tp.iloc[0]) and np.isclose(fh.iloc[1], tp.iloc[4])
