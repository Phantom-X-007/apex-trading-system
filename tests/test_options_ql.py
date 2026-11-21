"""options_ql against closed forms written out here by hand (to 1e-8), finite differences for the inverse greeks, and the vol_premium flag."""
import math

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("QuantLib")

from apex import options_ql as oq
from apex import vol_premium as vp

N = lambda x: 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))                       # noqa: E731
n = lambda x: math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)                 # noqa: E731
TOL = 1e-8


def cf_black(F, K, T, s, cp):
    """Undiscounted Black-76 and d1."""
    d1 = (math.log(F / K) + 0.5 * s * s * T) / (s * math.sqrt(T))
    d2 = d1 - s * math.sqrt(T)
    return (F * N(d1) - K * N(d2) if cp == "C" else K * N(-d2) - F * N(-d1)), d1, d2


CASES = [(42.0, 40.0, 0.5, 0.2, 0.10, 0.0), (30000.0, 33000.0, 7 / 365, 0.65, 0.0, 0.0), (2000.0, 1500.0, 0.25, 0.9, 0.05, 0.02),
         (100.0, 100.0, 1.0, 0.2, 0.0, 0.0), (95000.0, 60000.0, 2 / 365, 1.2, 0.04, 0.0)]


@pytest.mark.parametrize("S,K,T,s,r,q", CASES)
@pytest.mark.parametrize("cp", ["C", "P"])
def test_black_scholes_price_and_greeks_match_the_closed_form(S, K, T, s, r, q, cp):
    F, D = S * math.exp((r - q) * T), math.exp(-r * T)
    b, d1, d2 = cf_black(F, K, T, s, cp)
    g = oq.black_scholes(S, K, T, s, cp, r, q)
    scale = max(1.0, S)                                                          # 1e-8 relative to the size of the numbers
    assert g.price == pytest.approx(D * b, abs=TOL * scale)
    delta = math.exp(-q * T) * (N(d1) if cp == "C" else N(d1) - 1.0)
    assert g.delta == pytest.approx(delta, abs=TOL)
    assert g.gamma == pytest.approx(math.exp(-q * T) * n(d1) / (S * s * math.sqrt(T)), abs=TOL)
    assert g.vega == pytest.approx(S * math.exp(-q * T) * n(d1) * math.sqrt(T), abs=TOL * scale)
    theta = (-S * math.exp(-q * T) * n(d1) * s / (2 * math.sqrt(T))
             + (-r * K * D * N(d2) + q * S * math.exp(-q * T) * N(d1) if cp == "C" else r * K * D * N(-d2) - q * S * math.exp(-q * T) * N(-d1)))
    assert g.theta == pytest.approx(theta, abs=TOL * scale)
    assert g.rho == pytest.approx(K * T * D * (N(d2) if cp == "C" else -N(-d2)), abs=TOL * scale)


@pytest.mark.parametrize("S,K,T,s,r,q", CASES)
def test_black76_on_the_forward_matches_the_closed_form_and_parity(S, K, T, s, r, q):
    F, D = S * math.exp((r - q) * T), math.exp(-r * T)
    c, p = oq.black76(F, K, T, s, "C", r), oq.black76(F, K, T, s, "P", r)
    bc, d1, _ = cf_black(F, K, T, s, "C")
    assert c.price == pytest.approx(D * bc, abs=TOL * max(1.0, F))
    assert c.price - p.price == pytest.approx(D * (F - K), abs=TOL * max(1.0, F))
    assert c.delta == pytest.approx(D * N(d1), abs=TOL) and p.delta == pytest.approx(D * (N(d1) - 1), abs=TOL)
    assert c.gamma == pytest.approx(D * n(d1) / (F * s * math.sqrt(T)), abs=TOL)
    h = 1e-6                                                                     # theta holds F fixed: -dV/dT
    up, dn = oq.black76(F, K, T + h, s, "C", r).price, oq.black76(F, K, T - h, s, "C", r).price
    assert c.theta == pytest.approx(-(up - dn) / (2 * h), rel=1e-6, abs=1e-6)


@pytest.mark.parametrize("F,K,T,s", [(30000.0, 33000.0, 7 / 365, 0.65), (95000.0, 80000.0, 30 / 365, 0.5), (2000.0, 2600.0, 0.5, 0.8)])
def test_inverse_price_is_black_over_the_index_with_coin_parity(F, K, T, s):
    for S, D in ((None, 1.0), (F * 0.995, 0.999)):
        Sx = F if S is None else S
        c, p = oq.inverse(F, K, T, s, "C", S, D), oq.inverse(F, K, T, s, "P", S, D)
        assert c.price == pytest.approx(D * cf_black(F, K, T, s, "C")[0] / Sx, abs=TOL)
        assert p.price == pytest.approx(D * cf_black(F, K, T, s, "P")[0] / Sx, abs=TOL)
        assert c.price - p.price == pytest.approx(D * (F - K) / Sx, abs=TOL)      # parity in coin


def test_inverse_payoff_pays_the_usd_difference_in_coin_and_the_price_tends_to_it():
    # Deribit's example: delivery $125,000, strike $100,000, a call pays 0.2 BTC
    assert float(oq.inverse_payoff(125000.0, 100000.0, "C")) == pytest.approx(0.2, abs=1e-15)
    assert float(oq.inverse_payoff(80000.0, 100000.0, "P")) == pytest.approx(0.25, abs=1e-15)
    assert float(oq.inverse_payoff(80000.0, 100000.0, "C")) == 0.0
    assert oq.inverse(125000.0, 100000.0, 1e-8, 0.5, "C").price == pytest.approx(0.2, abs=1e-10)


@pytest.mark.parametrize("cp", ["C", "P"])
def test_inverse_greeks_are_the_derivatives_of_the_coin_price(cp):
    F, K, T, s, basis, D = 30000.0, 31000.0, 14 / 365, 0.7, 1.002, 0.998
    S = F / basis
    g = oq.inverse(F, K, T, s, cp, S, D)
    price = lambda S_, s_=s, T_=T: oq.inverse(S_ * basis, K, T_, s_, cp, S_, D ** (T_ / T)).price      # noqa: E731  basis and rate held
    h = S * 1e-5
    dv = (price(S + h) - price(S - h)) / (2 * h)
    assert g.delta == pytest.approx(S * dv, rel=1e-6)
    assert g.delta == pytest.approx(g.delta_usd - g.price, abs=1e-15)
    delta = lambda S_: S_ * (price(S_ + h) - price(S_ - h)) / (2 * h)            # noqa: E731
    assert g.gamma == pytest.approx((delta(S + h) - delta(S - h)) / (2 * h), rel=1e-4)
    assert g.vega == pytest.approx((price(S, s + 1e-6) - price(S, s - 1e-6)) / 2e-6, rel=1e-6)
    assert g.theta == pytest.approx(-(price(S, s, T + 1e-7) - price(S, s, T - 1e-7)) / 2e-7, rel=1e-5)
    usd = lambda S_: price(S_) * S_                                              # noqa: E731
    assert g.delta_usd == pytest.approx((usd(S + h) - usd(S - h)) / (2 * h), rel=1e-6)


@pytest.mark.parametrize("cp", ["C", "P"])
@pytest.mark.parametrize("K", [20000.0, 29000.0, 30000.0, 36000.0])
def test_implied_vol_recovers_the_volatility_to_1e8(cp, K):
    F, T, s = 30000.0, 21 / 365, 0.62
    assert oq.implied_vol_black76(oq.black76(F, K, T, s, cp, 0.03).price, F, K, T, cp, math.exp(-0.03 * T)) == pytest.approx(s, abs=TOL)
    assert oq.implied_vol_inverse(oq.inverse(F, K, T, s, cp).price, F, K, T, cp) == pytest.approx(s, abs=TOL)
    assert oq.implied_vol_bs(oq.black_scholes(F, K, T, s, cp, 0.04, 0.01).price, F, K, T, cp, 0.04, 0.01) == pytest.approx(s, abs=TOL)


def test_a_price_outside_the_bounds_has_no_implied_vol():
    with pytest.raises(ValueError):
        oq.implied_vol_black76(5.0, 100.0, 90.0, 0.5, "C")                       # below intrinsic 10
    with pytest.raises(ValueError):
        oq.implied_vol_inverse(1.2, 100.0, 90.0, 0.5, "C")                       # above one coin
    with pytest.raises(ValueError):
        oq.black76(100.0, 100.0, 0.5, 0.0, "C")
    with pytest.raises(ValueError):
        oq.black_scholes(100.0, 100.0, 0.5, 0.2, "X")


def svi(k, a, b, s, rho, m):
    return a + b * (rho * (k - m) + np.sqrt((k - m) ** 2 + s * s))


def test_the_surface_fits_svi_smiles_and_interpolates_total_variance_in_time():
    p1, p2 = (0.004, 0.08, 0.15, -0.35, 0.02), (0.02, 0.12, 0.25, -0.25, 0.0)
    T1, T2, F1, F2 = 9.5 / 365, 63.3 / 365, 30000.0, 30400.0                      # fractional days, as Deribit's 08:00 expiries are
    quotes = []
    for T, F, p in ((T1, F1, p1), (T2, F2, p2)):
        for K in F * np.exp(np.linspace(-0.5, 0.5, 15)):
            iv = math.sqrt(svi(math.log(K / F), *p) / T)
            cp = "C" if K >= F else "P"
            quotes.append({"T": T, "K": K, "F": F, "price": oq.inverse(F, K, T, iv, cp).price, "cp": cp})
    surf = oq.VolSurface.from_quotes(quotes)
    assert [s.method for s in surf.slices] == ["svi", "svi"]
    for sl, p, T, F in zip(surf.slices, (p1, p2), (T1, T2), (F1, F2)):
        assert sl.rms_vol < 1e-6
        for K in (F * 0.7, F, F * 1.3):
            assert float(surf.vol(T, K, F)) == pytest.approx(math.sqrt(svi(math.log(K / F), *p) / T), abs=1e-6)
    Tm, k = 0.5 * (T1 + T2), np.array([-0.2, 0.0, 0.3])
    assert np.allclose(surf.total_variance(Tm, k), 0.5 * (svi(k, *p1) + svi(k, *p2)), atol=1e-8)
    assert float(surf.vol(T1 / 2, F1, F1)) == pytest.approx(float(surf.vol(T1, F1, F1)), abs=1e-12)     # flat vol before the first expiry
    assert surf.calendar_violations() == []


def test_a_thin_expiry_is_interpolated_linearly_and_says_so():
    surf = oq.VolSurface.from_quotes([{"T": 0.1, "K": K, "F": 100.0, "iv": iv} for K, iv in ((90.0, 0.7), (100.0, 0.6), (110.0, 0.65))])
    sl = surf.slices[0]
    assert sl.method == "linear" and "fewer than" in sl.note
    assert float(surf.vol(0.1, 100.0, 100.0)) == pytest.approx(0.6, abs=1e-12)
    assert float(surf.vol(0.1, 200.0, 100.0)) == pytest.approx(0.65, abs=1e-12)                     # flat beyond the last strike


def test_bs_price_array_handles_zero_and_missing_volatility():
    out = oq.bs_price_array(np.array([120.0, 100.0, np.nan, 100.0]), 100.0, np.array([0.0, 0.2, 0.2, np.nan]), 0.5, "C")
    assert out[0] == 20.0 and out[1] == pytest.approx(oq.black_scholes(100.0, 100.0, 0.5, 0.2).price, abs=1e-12)
    assert np.isnan(out[2]) and np.isnan(out[3])


def test_vol_premium_prices_the_same_through_quantlib_and_the_proxy_stays_the_default():
    assert vp.PRICER == "proxy"
    idx = pd.date_range("2024-01-01", periods=60, freq="D")
    rng = np.random.default_rng(3)
    spot = pd.Series(30000 * np.exp(np.cumsum(rng.normal(0, 0.03, 60))), index=idx)
    iv = pd.Series(55.0 + rng.normal(0, 5, 60), index=idx)
    S, K = np.array([90.0, 100.0, 120.0]), np.array([100.0, 100.0, 95.0])
    proxy = (vp.bs_call(S, K, 0.5, 7 / 365), vp.bs_put(S, K, 0.5, 7 / 365), vp.week_returns(spot, iv), vp.week_returns(spot, iv, 2.0, 0.25, True))
    try:
        vp.PRICER = "ql"
        ql = (vp.bs_call(S, K, 0.5, 7 / 365), vp.bs_put(S, K, 0.5, 7 / 365), vp.week_returns(spot, iv), vp.week_returns(spot, iv, 2.0, 0.25, True))
    finally:
        vp.PRICER = "proxy"
    for a, b in zip(proxy, ql):
        a, b = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
        ok = np.isfinite(b)
        assert np.allclose(a[ok], b[ok], atol=1e-10)
    # The one difference: a tranche with no volatility (here the stale stress's first day, BVOL shifted by one). The proxy prices the
    # options at intrinsic and books the whole payoff as a loss; QuantLib's path leaves the tranche out, as the docstring says it should.
    stale_proxy, stale_ql = np.asarray(proxy[3]), np.asarray(ql[3])
    assert np.isnan(stale_ql[0]) and stale_proxy[0] < -0.05
    assert np.array_equal(np.isfinite(stale_ql), np.isfinite(stale_proxy) & (np.arange(len(stale_ql)) > 0))


def test_vol_premium_main_takes_the_pricer_flag_and_leaves_the_default_alone(capsys):
    d = {}
    for i, c in enumerate(vp.COINS):
        idx = pd.date_range("2023-05-01", periods=900, freq="D")
        s = pd.Series(30000 * np.exp(np.cumsum(np.random.default_rng(i).normal(0, 0.03, 900))), index=idx)
        d[c] = {"spot": s, "iv": pd.Series(60.0, index=idx)}
    try:
        assert vp.main(["run", "--pricer", "ql"], data=d) == 0
        out_ql = capsys.readouterr().out
        assert "Priced by ql" in out_ql
        assert vp.main(["run"], data=d) == 0
        out_proxy = capsys.readouterr().out
    finally:
        vp.PRICER = "proxy"
    assert vp.PRICER == "proxy" and "Priced by" not in out_proxy
    assert out_ql.splitlines()[1] == out_proxy.splitlines()[1]                    # the same development line either way
