"""Cluster 243 (apex/lead_lag.py): no lookahead, fills at the next open, the catch-up direction, and the hold."""
import numpy as np
import pandas as pd

from apex import lead_lag as ll


def _closes(n=1600, seed=0):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq="h")
    b = rng.normal(0, 0.005, n)
    alt1 = 1.2 * b + rng.normal(0, 0.004, n)
    alt2 = 0.8 * b + rng.normal(0, 0.004, n)
    px = lambda r: 100 * np.exp(np.cumsum(r))
    return pd.DataFrame({"BTC": px(b), "A1": px(alt1), "A2": px(alt2)}, index=idx)


def test_features_at_t_ignore_the_future():
    c = _closes()
    t = 1200
    b0, sd0, w0 = ll.features(c)
    c2 = c.copy()
    c2.iloc[t + 1:] *= np.random.default_rng(9).uniform(0.5, 2.0, size=c2.iloc[t + 1:].shape)
    b1, sd1, w1 = ll.features(c2)
    pd.testing.assert_series_equal(sd0.iloc[: t + 1], sd1.iloc[: t + 1])
    pd.testing.assert_frame_equal(w0.iloc[: t + 1], w1.iloc[: t + 1])
    tr0 = ll.trigger_hours(b0, sd0, 2.0)[: t + 1]
    tr1 = ll.trigger_hours(b1, sd1, 2.0)[: t + 1]
    assert (tr0 == tr1).all()


def test_sd_excludes_the_trigger_hour():
    c = _closes()
    t = 1200
    c2 = c.copy()
    c2.iloc[t:, 0] *= 1.10                              # a 10 % BTC jump in hour t
    b, sd, _ = ll.features(c2)
    b0, sd0, _ = ll.features(c)
    assert sd.iloc[t] == sd0.iloc[t]                    # the jump does not inflate its own threshold
    assert ll.trigger_hours(b, sd, 3.0)[t]


def test_lagging_alt_is_bought_and_overreacting_alt_sold():
    c = _closes()
    t = 1200
    c2 = c.copy()
    c2.iloc[t:, 0] *= 1.05                              # BTC +5 %
    c2.iloc[t:, 1] *= 1.00                              # A1 flat: under-reacted, expect long
    c2.iloc[t:, 2] *= 1.15                              # A2 +15 %, beta ~0.8: over-reacted, expect short
    b, sd, w = ll.features(c2)
    assert w["A1"].iloc[t] > 0 and w["A2"].iloc[t] < 0
    assert "BTC" not in w.columns


def test_hold_and_next_open_fill():
    idx = pd.date_range("2024-01-01", periods=12, freq="h")
    w = pd.DataFrame({"A": 0.5}, index=idx)
    trig = np.zeros(12, dtype=bool)
    trig[3] = True
    W = ll.book_weights(trig, w, 3)
    assert list(W["A"].to_numpy()) == [0, 0, 0, .5, .5, .5, 0, 0, 0, 0, 0, 0]
    # opens rise only between open 3 and open 4 (inside the trigger bar): a next-open fill must not earn it
    o = pd.DataFrame({"A": [100.0] * 4 + [110.0] * 8}, index=idx)
    d = ll.daily_pnl(W, o, 0.0, None)
    assert abs(d.sum()) < 1e-12
    # a move during the hold (open 5 -> open 6) is earned once
    o2 = pd.DataFrame({"A": [100.0] * 6 + [110.0] * 6}, index=idx)
    assert abs(ll.daily_pnl(W, o2, 0.0, None).sum() - 0.5 * 0.10) < 1e-12
    # a move at exit (open 7 -> 8) is not
    o3 = pd.DataFrame({"A": [100.0] * 8 + [110.0] * 4}, index=idx)
    assert abs(ll.daily_pnl(W, o3, 0.0, None).sum()) < 1e-12


def test_cost_is_per_side_on_turnover():
    idx = pd.date_range("2024-01-01", periods=10, freq="h")
    w = pd.DataFrame({"A": 1.0}, index=idx)
    trig = np.zeros(10, dtype=bool)
    trig[2] = True
    W = ll.book_weights(trig, w, 2)
    o = pd.DataFrame({"A": 100.0}, index=idx)
    assert abs(ll.daily_pnl(W, o, 4.5, None).sum() + 2 * 4.5e-4) < 1e-12
