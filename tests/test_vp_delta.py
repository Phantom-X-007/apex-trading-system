import numpy as np
import pandas as pd
import pytest

from apex import vp_delta as vd


def _flat(n, px=100.0):
    return np.full(n, px), np.full(n, px + 0.01), np.full(n, px - 0.01)


def test_poc_is_the_heaviest_price_of_the_day_before_the_hour():
    n = vd.PROFILE_MIN + 120
    c = np.where(np.arange(n) % 2 == 0, 100.0, 110.0)
    v = np.where(c == 100.0, 5.0, 1.0)
    h, l = c + 0.01, c - 0.01
    m = np.arange(n) % 60
    p = vd.poc_by_hour(c, h, l, v, m)
    assert np.isnan(p[: vd.PROFILE_MIN]).all()
    assert p[vd.PROFILE_MIN] == pytest.approx(100.0, abs=0.2)
    assert p[vd.PROFILE_MIN + 59] == p[vd.PROFILE_MIN]          # one value through the hour


def test_poc_reads_nothing_from_its_own_hour():
    n = vd.PROFILE_MIN + 120
    c, h, l = _flat(n)
    c = c + np.arange(n) * 1e-3
    h, l = c + 0.01, c - 0.01
    v = np.ones(n)
    m = np.arange(n) % 60
    a = vd.poc_by_hour(c, h, l, v, m)
    v2 = v.copy()
    v2[vd.PROFILE_MIN + 5] = 1e9
    b = vd.poc_by_hour(c, h, l, v2, m)
    assert a[vd.PROFILE_MIN + 30] == b[vd.PROFILE_MIN + 30]


def test_delta_ratio_is_taker_buying_less_selling_over_five_minutes():
    v = np.full(10, 10.0)
    tb = np.full(10, 2.0)                     # 2 bought, 8 sold
    r = vd.delta_ratio(v, tb)
    assert np.isnan(r[:4]).all() and r[4] == pytest.approx(-0.6)


def _setup_bar(side=1):
    n = 20
    c = np.full(n, 101.0 if side > 0 else 99.0)
    o, h, l = c.copy(), c + 0.2, c - 0.2
    t = 10
    if side > 0:
        l[t], c[t] = 99.9, 100.5
    else:
        h[t], c[t] = 100.1, 99.5
    poc = np.full(n, 100.0)
    ratio = np.full(n, 0.0)
    ratio[t] = -0.5 * side
    return o, h, l, c, poc, ratio, np.zeros(n, dtype=np.int64), t


@pytest.mark.parametrize("side", [1, -1])
def test_setup_needs_the_touch_the_close_back_and_one_sided_delta(side):
    o, h, l, c, poc, ratio, hid, t = _setup_bar(side)
    assert vd.setups(o, h, l, c, poc, ratio, hid)[t] == side
    weak = ratio.copy()
    weak[t] = -0.1 * side
    assert vd.setups(o, h, l, c, poc, weak, hid)[t] == 0
    broke = c.copy()
    broke[t] = 99.5 if side > 0 else 100.5
    assert vd.setups(o, h, l, broke, poc, ratio, hid)[t] == 0


def test_a_minute_hitting_stop_and_target_counts_as_the_stop_and_costs_are_charged():
    n = 40
    c = np.full(n, 100.0)
    o, h, l = c.copy(), c + 0.01, c - 0.01
    sig = np.zeros(n, dtype=np.int8)
    sig[10] = 1
    l[6:11] = 99.5                            # window low, so stop near 99.48
    h[11], l[11] = 105.0, 90.0
    ent, ret, rr = vd.simulate(o, h, l, c, sig, np.zeros(n, dtype=np.int64), 0, vd.COST_RT)
    assert ent[0] == 11 and rr[0] == pytest.approx(-1.0)
    dist = (100.0 - 99.5 * (1 - vd.STOP_BUFFER)) / 100.0
    assert ret[0] == pytest.approx(min(vd.RISK / dist, 1.0) * (-dist - vd.COST_RT))


def test_target_pays_two_r_and_lag_moves_the_entry():
    n = 40
    c = np.full(n, 100.0)
    o, h, l = c.copy(), c + 0.01, c - 0.01
    sig = np.zeros(n, dtype=np.int8)
    sig[10] = 1
    l[6:11] = 99.0
    h[15] = 103.0
    ent, ret, rr = vd.simulate(o, h, l, c, sig, np.zeros(n, dtype=np.int64), 0, 0.0)
    assert rr[0] == pytest.approx(2.0)
    assert vd.simulate(o, h, l, c, sig, np.zeros(n, dtype=np.int64), 1, 0.0)[0][0] == 12


def test_one_entry_an_hour_and_no_overlap():
    n = 400
    c = np.full(n, 100.0)
    o, h, l = c.copy(), c + 0.01, c - 0.01
    sig = np.zeros(n, dtype=np.int8)
    sig[[10, 20, 70]] = 1
    hid = (np.arange(n) // 60).astype(np.int64)
    ent = vd.simulate(o, h, l, c, sig, hid, 0, 0.0)[0]
    assert list(ent) == [11]                  # 20 is the same hour, 70 falls inside the open trade
    sig[300] = 1
    assert list(vd.simulate(o, h, l, c, sig, hid, 0, 0.0)[0]) == [11, 301]


def test_random_sides_keep_the_moments():
    sig = np.array([0, 1, 0, -1, 1], dtype=np.int8)
    r = vd.random_sides(sig, np.random.default_rng(0))
    assert ((r != 0) == (sig != 0)).all()


def test_cluster_is_registered():
    from apex.hl_edge import FIRM_TRIALS
    from apex.idea_mill import EDGE_LOG
    assert FIRM_TRIALS >= 208 and "**Cluster 210: `vp_absorption`.**" in EDGE_LOG.read_text(encoding="utf-8")
