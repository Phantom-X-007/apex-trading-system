import numpy as np
import pandas as pd
import pytest

from apex import hl_plus as p
from tests.test_hl_angles import noise, venue


def test_filled_funding_prefers_binance_and_fills_the_rest():
    idx = pd.date_range("2024-01-01", periods=2)
    fb = pd.DataFrame({"A": [1.0, np.nan], "B": [np.nan, np.nan]}, index=idx)
    fh = pd.DataFrame({"A": [9.0, 9.0], "B": [5.0, 6.0]}, index=idx)
    f = p.filled_funding(fb, fh)
    assert f["A"].tolist() == [1.0, 9.0] and f["B"].tolist() == [5.0, 6.0]


def test_daily_target_rebuilds_each_day_at_full_risk_and_sees_no_later_signal():
    D = venue(300, 120)
    s = noise(D)
    t = p.daily_target(s, D)
    dv = np.log(D["P"]).diff().rolling(30, min_periods=10).std()
    assert (t.abs() * dv).sum(axis=1).iloc[200] == pytest.approx(0.01)
    assert not t.iloc[200].equals(t.iloc[201])
    assert (t.iloc[200] != 0).sum() >= 60
    s2 = s.copy()
    s2.iloc[250:] *= -1
    pd.testing.assert_frame_equal(p.daily_target(s2, D).iloc[:250], t.iloc[:250])


def test_spike_sides_hl_use_the_list_at_the_time_and_never_btc():
    D = venue(300, 120)
    fb = pd.DataFrame(0.0, index=D["P"].index, columns=D["P"].columns)
    t = D["P"].index[200]
    fb.loc[t, "C1"] = 0.003
    fb.loc[t, "C2"] = -0.003
    fb.loc[t, "BTC"] = 0.01
    fb.loc[t, "C118"] = 0.003                      # outside the 100 largest
    s, e = p.spike_sides_hl(fb, D["V"])
    assert s.loc[t, "C1"] == -1 and s.loc[t, "C2"] == 1 and s.loc[t, "BTC"] == 0 and s.loc[t, "C118"] == 0
    assert not e.loc[t, "BTC"]
    fb2 = fb.copy()
    fb2.loc[t, "C1"] = p.SPIKE - 1e-6
    assert p.spike_sides_hl(fb2, D["V"])[0].loc[t, "C1"] == 0
