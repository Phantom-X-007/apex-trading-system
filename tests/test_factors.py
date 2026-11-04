import numpy as np
import pandas as pd

from apex.factors import SLEEVES, run_weights, tom
from apex.portfolio import Sleeve, combine, financed


def _panel(n=1500, seed=0):
    idx = pd.bdate_range("2015-01-01", periods=n)
    rng = np.random.default_rng(seed)
    names = ["SPY", "TLT", "GLD", "USO", "UUP"]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.01, (n, len(names))), axis=0)), index=idx, columns=names)
    cls = pd.Series({"SPY": "equity", "TLT": "rates", "GLD": "metals", "USO": "energy", "UUP": "fx"})
    vol = np.log(P).diff().rolling(60, min_periods=30).std()
    return P, cls, vol


def test_weights_are_causal():
    P, cls, vol = _panel()
    cut = 1200
    P2 = P.copy()
    P2.iloc[cut:] *= 3.0                                    # change the future only
    vol2 = np.log(P2).diff().rolling(60, min_periods=30).std()
    for name, f in SLEEVES.items():
        a, b = f(P, cls, vol).iloc[:cut], f(P2, cls, vol2).iloc[:cut]
        pd.testing.assert_frame_equal(a.fillna(0), b.fillna(0), obj=name)


def test_pnl_uses_previous_weights_and_pays_costs():
    P, cls, vol = _panel(300)
    W = pd.DataFrame(0.0, index=P.index, columns=P.columns)
    W.iloc[100:, 0] = 1.0                                   # long SPY from day 100's close
    sl = run_weights("t", W, P, cls)
    r_spy = P["SPY"].pct_change()
    assert sl.returns.index[0] == P.index[101]              # first P&L day is the day after the decision
    assert np.isclose(sl.returns.iloc[0], 0.01 * r_spy.iloc[101])
    assert np.isclose(sl.net.iloc[0], 0.01) and np.isclose(sl.gross.iloc[0], 0.01)


def test_turn_of_month_window():
    P, cls, vol = _panel(400)
    W = tom(P, cls, vol)
    on = W["SPY"].fillna(0) > 0
    s = pd.Series(range(len(P)), index=P.index)
    per = P.index.to_period("M")
    from_end = s.groupby(per).transform("max") - s
    from_start = s - s.groupby(per).transform("min")
    assert (on == ((from_end <= 1) | (from_start <= 1))).iloc[60:].all()
    assert (W[["TLT", "GLD", "USO", "UUP"]].fillna(0) == 0).all().all()   # equity class only


def test_financing_charges_net_rf_and_gross_spread():
    idx = pd.bdate_range("2020-01-01", periods=10)
    s = Sleeve("x", pd.Series(0.0, index=idx), pd.DataFrame(), net=pd.Series(2.0, index=idx), gross=pd.Series(3.0, index=idx))
    rf = pd.Series(0.0001, index=idx)
    f = financed(s, rf, 0.0252)
    assert np.allclose(f.returns, -(2.0 * 0.0001 + 3.0 * 0.0252 / 252))
    rep = combine([f], 1, None, 252, var_sr=0.0, rf_daily=rf)
    assert np.allclose(rep["_returns"], f.returns + 0.0001)
