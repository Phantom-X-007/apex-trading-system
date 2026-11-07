import numpy as np
import pandas as pd
import pytest

from apex import hl_term as ht
from apex.hl_multi import TAKER_BP

IDX = pd.date_range("2024-01-01", periods=120)
E1, E2 = IDX[40], IDX[100]


def _contracts(premium=0.01):
    """Two contracts that converge linearly on a flat perp of 100."""
    out = {}
    for e in (E1, E2):
        days = IDX[IDX <= e]
        left = (e - days).days.to_numpy(dtype=float)
        out[e] = pd.Series(100.0 * (1 + premium * left / 40.0), index=days)
    return out


PERP = pd.Series(100.0, index=IDX)
ZERO = pd.Series(0.0, index=IDX)


def test_chosen_takes_the_nearest_with_enough_days_left():
    p = ht.chosen(IDX, _contracts())
    assert p[IDX[0]] == E1 and p[E1 - pd.Timedelta(days=ht.MIN_LEFT)] == E1
    assert p[E1 - pd.Timedelta(days=ht.MIN_LEFT - 1)] == E2
    assert pd.isna(p[E2 - pd.Timedelta(days=ht.MIN_LEFT - 1)])


def test_premium_is_annualised_on_days_left():
    c = _contracts()
    p = ht.premium(IDX, PERP, c, ht.chosen(IDX, c))
    assert p[IDX[0]] == pytest.approx(0.01 * 365 / 40.0)


def test_carry_on_needs_premium_over_funding_by_the_edge():
    prem = pd.Series(0.10, index=IDX)
    assert ht.carry_on(prem, pd.Series(0.05 / 365, index=IDX)).iloc[-1] == 1.0
    assert ht.carry_on(prem, pd.Series(0.09 / 365, index=IDX)).iloc[-1] == 0.0
    assert ht.carry_on(prem, pd.Series(0.05 / 365, index=IDX)).iloc[ht.FUNDING_MIN - 2] == 0.0    # no funding history, no trade


def test_a_converging_future_pays_the_premium_less_costs():
    c = {E1: _contracts()[E1]}
    pick = pd.Series(E1, index=IDX[:41]).reindex(IDX)
    pos = pd.Series(1.0, index=IDX).where(pick.notna(), 0.0)
    r, n = ht.spread_return(pos, pick, PERP, ZERO, c)
    leg = (TAKER_BP + ht.SLIP_BP) * 1e-4
    assert r.iloc[1:41].sum() == pytest.approx(0.01, abs=1e-3)
    assert r.iloc[0] == pytest.approx(-2 * leg) and r.iloc[41] == pytest.approx(-2 * leg)


def test_funding_is_paid_by_the_long_perp():
    c = _contracts(0.0)
    pick = ht.chosen(IDX, c)
    pos = pd.Series(1.0, index=IDX).where(pick.notna(), 0.0)
    a = ht.spread_return(pos, pick, PERP, ZERO, c, cost_mult=0.0)[0]
    b = ht.spread_return(pos, pick, PERP, pd.Series(0.001, index=IDX), c, cost_mult=0.0)[0]
    assert (b - a).iloc[5] == pytest.approx(-0.001)


def test_a_roll_pays_the_future_leg_both_ways_and_does_not_book_the_price_jump():
    c = _contracts(0.01)
    pick = ht.chosen(IDX, c)
    pos = pd.Series(1.0, index=IDX).where(pick.notna(), 0.0)
    r = ht.spread_return(pos, pick, PERP, ZERO, c)[0]
    free = ht.spread_return(pos, pick, PERP, ZERO, c, cost_mult=0.0)[0]
    roll_day = pick.index[pick.ne(pick.shift()) & pick.notna() & pick.shift().notna()][0]
    assert (free - r).loc[roll_day] == pytest.approx(2 * (TAKER_BP + ht.SLIP_BP) * 1e-4)
    assert abs(free.loc[roll_day]) < 0.002             # the new contract's higher price is not a loss on the old one


def test_a_position_earns_only_from_the_day_after_its_close():
    c = _contracts(0.01)
    pick = ht.chosen(IDX, c)
    pos = pd.Series(0.0, index=IDX)
    pos.iloc[10:] = 1.0
    pos = pos.where(pick.notna(), 0.0)
    r = ht.spread_return(pos, pick, PERP, ZERO, c, cost_mult=0.0)[0]
    assert (r.iloc[:11] == 0).all() and r.iloc[11] > 0
    late = ht.spread_return(pos, pick, PERP, ZERO, c, delay=1, cost_mult=0.0)[0]
    assert late.iloc[11] == 0 and late.iloc[12] > 0


def test_control_holds_each_contract_on_one_random_side():
    c = _contracts()
    pick = ht.chosen(IDX, c)
    pos = ht.random_pos(pick, np.random.default_rng(1))
    for e in (E1, E2):
        assert pos[pick == e].nunique() == 1 and abs(pos[pick == e].iloc[0]) == 1.0
    assert (pos[pick.isna()] == 0).all()


def test_book_is_half_each_coin_and_control_differs_only_by_position():
    P = pd.DataFrame({"BTCUSDT": PERP, "ETHUSDT": PERP})
    F = pd.DataFrame({"BTCUSDT": ZERO, "ETHUSDT": ZERO})
    d = {"BTC": _contracts(0.01), "ETH": _contracts(0.01)}
    one = ht.spread_return(ht.carry_on(ht.premium(IDX, PERP, d["BTC"], ht.chosen(IDX, d["BTC"])), ZERO).where(ht.chosen(IDX, d["BTC"]).notna(), 0.0), ht.chosen(IDX, d["BTC"]), PERP, ZERO, d["BTC"])[0]
    r, _ = ht.book(P, F, d)
    pd.testing.assert_series_equal(r, one)            # both halves identical here, so the book equals one of them


def test_cluster_is_registered():
    from apex.idea_mill import EDGE_LOG
    from apex.hl_edge import FIRM_TRIALS
    assert FIRM_TRIALS >= 206 and "**Cluster 208: `term_carry`.**" in EDGE_LOG.read_text(encoding="utf-8")
