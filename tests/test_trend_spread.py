import numpy as np
import pandas as pd

from apex import bayes_v2 as bv
from apex import trend_spread as T


def _bars(n, seed=0, start="2024-01-01", freq="4h", drift=0.0003):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n, freq=freq)
    c = 100 * np.exp(np.cumsum(rng.normal(drift, 0.01, n)))
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) * 1.002, "low": np.minimum(o, c) * 0.998, "close": c,
                         "volume": rng.uniform(1, 2, n)}, index=idx)


def _market(n=1500, seed=1):
    btc = _bars(n, seed)
    rng = np.random.default_rng(seed + 10)
    out = {"BTC": btc}
    rb = btc["close"].pct_change().fillna(0.0).to_numpy()
    for k, c in enumerate(("AAA", "BBB", "CCC")):
        r = 1.2 * rb + rng.normal(0, 0.008, n)
        px = 50 * np.cumprod(1 + r)
        o = np.r_[px[0], px[:-1]]
        out[c] = pd.DataFrame({"open": o, "high": np.maximum(o, px), "low": np.minimum(o, px), "close": px, "volume": 1.0}, index=btc.index)
    out["CCC"] = out["CCC"].iloc[300:]                     # listed later
    return out


def test_chassis_weight_is_bayes_v2_band_vt_on_the_same_bars():
    d = _bars(1200, seed=2)
    p = d["close"]
    sb = T.synth_bars(p)
    post = bv.posterior(sb, **bv._params(60))
    want = bv.sticky(bv.band_position(post) * bv.vol_weight(sb, 6.0))
    assert np.allclose(T.chassis_weight(p, 60), want)
    assert T.chassis_weight(p, 60).abs().max() <= bv.MAX_W + 1e-12


def test_chassis_weight_no_lookahead():
    p = _bars(1200, seed=3)["close"]
    full = T.chassis_weight(p, 30)
    q = p.copy()
    q.iloc[800:] = q.iloc[800:] * np.linspace(1, 3, len(q) - 800)   # change the future only
    cut = T.chassis_weight(q, 30)
    assert np.allclose(full.iloc[:800], cut.iloc[:800])


def test_alt_index_no_lookahead_and_late_listing():
    m = _market()
    price, avail = T.alt_index(m)
    assert not avail["CCC"].iloc[:300].any() and avail["CCC"].iloc[300:].all()
    m2 = {k: v.copy() for k, v in m.items()}
    for k in m2:
        m2[k].loc[m2[k].index[1000]:, "close"] *= 1.5
    p2, _ = T.alt_index(m2)
    assert np.allclose(price.iloc[:1000], p2.iloc[:1000])
    # the index moves by alt-minus-BTC log returns
    lr = np.log(price).diff().iloc[1:200]
    alts = pd.DataFrame({c: np.log(m[c]["close"]).diff() for c in ("AAA", "BBB")}).mean(axis=1).iloc[1:200]
    assert np.allclose(lr, alts - np.log(m["BTC"]["close"]).diff().iloc[1:200])


def test_residual_beta_is_past_only():
    m = _market(seed=4)
    price, beta = T.residual(m["AAA"], m["BTC"])
    assert len(price) and abs(beta.iloc[-1] - 1.2) < 0.15
    a2, b2 = m["AAA"].copy(), m["BTC"].copy()
    t = a2.index[1100]
    a2.loc[t:, "close"] *= 2.0
    b2.loc[t:, "close"] *= 0.5
    p2, beta2 = T.residual(a2, b2)
    pre = price.index < t
    assert np.allclose(price[pre], p2.reindex(price.index)[pre])
    assert np.allclose(beta[pre], beta2.reindex(beta.index)[pre])
    # residual return at bar t uses the beta through t-1
    rc, rb = m["AAA"]["close"].pct_change(), m["BTC"]["close"].pct_change()
    bfull = T.rolling_beta(rc, rb)
    i = price.index[50]
    j = m["AAA"].index.get_loc(i)
    e = rc.iloc[j] - bfull.iloc[j - 1] * rb.iloc[j]
    assert np.isclose(price.iloc[50] / price.iloc[49] - 1, e)


def test_hedge_beta_refreshes_only_on_resize():
    w = pd.Series([0, 1, 1, 1, -1, -1, 0.5])
    b = pd.Series([0.9, 1.0, 1.1, 1.2, 1.3, 1.4, 1.5])
    hb = T.hedge_beta(w, b)
    assert list(hb) == [0.9, 1.0, 1.0, 1.0, 1.3, 1.3, 1.5]


def test_roll_keeps_values_and_shifts_at_least_30_days():
    w = pd.Series(np.arange(1000.0))
    r = T.roll(w, np.random.default_rng(0))
    assert sorted(r) == sorted(w)
    k = int(np.argmax(r.to_numpy() == 0.0))
    assert T.MIN_SHIFT <= k <= len(w) - T.MIN_SHIFT


def test_alt_book_is_dollar_neutral_and_fills_next_open():
    m = _market(n=900, seed=5)
    rates = {c: pd.Series(dtype=float) for c in m}
    price, avail = T.alt_index(m)
    days = pd.date_range(m["BTC"].index[0].floor("D"), m["BTC"].index[-1].floor("D"), freq="D")
    h = pd.Series(0.0, index=m["BTC"].index)
    h.iloc[100:] = 1.0
    p = {"bars4": m, "rates": rates, "avail": avail, "days": days}
    tot = T._alt_slot_daily(h, p)
    # bars move only up to bar 100's close: nothing held yet, only the next-open entry cost on the day bar 101 opens
    assert np.isclose(tot.loc[: m["BTC"].index[100].floor("D") - pd.Timedelta(days=1)].abs().sum(), 0.0)
    # if no price moves, the book pays only costs: entry on both legs (2 units) and CCC's listing re-weighting the basket 1/2 -> 1/3 (2/3 unit)
    flat = {c: v.assign(open=100.0, close=100.0) for c, v in m.items()}
    p2 = {**p, "bars4": flat}
    assert np.isclose(T._alt_slot_daily(h, p2).sum(), -(2 + 2 / 3) * bv.SIDE_COST)
