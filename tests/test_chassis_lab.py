"""Fast synthetic checks for cluster 235's chassis (apex/chassis_lab.py). No data files are read."""
import numpy as np
import pandas as pd

from apex import chassis_lab as cl
from apex import strat_lab as sl


def _bars(n=900, seed=1, freq="4h"):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq=freq)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) * 1.002, "low": np.minimum(o, c) * 0.998, "close": c,
                         "volume": rng.uniform(1, 2, n)}, index=idx)


def test_hold_side_stop_and_reverse():
    s = pd.Series([0, 0, 1, 0, 0, -1, 0, 1, 1, 0])
    assert cl.hold_side(s).tolist() == [0, 0, 1, 1, 1, -1, -1, 1, 1, 1]


def test_hold_side_no_lookahead():
    rng = np.random.default_rng(3)
    s = pd.Series(rng.choice([-1, 0, 0, 0, 1], 500))
    full = cl.hold_side(s)
    for t in (50, 200, 499):
        assert full.iloc[:t + 1].equals(cl.hold_side(s.iloc[:t + 1]))
        changed = s.copy()
        changed.iloc[t + 1:] = -changed.iloc[t + 1:]            # rewriting the future must not change the past
        assert cl.hold_side(changed).iloc[:t + 1].equals(full.iloc[:t + 1])


def test_weights_no_lookahead_and_sign():
    d = _bars()
    sig = pd.Series(0, index=d.index)
    sig.iloc[[250, 400, 600]] = [1, -1, 1]
    for flt in ("none", "trend"):
        w = cl.weights(d, sig, flt, "4h")
        for t in (300, 500, 700):
            wt = cl.weights(d.iloc[:t + 1], sig.iloc[:t + 1], flt, "4h")
            np.testing.assert_allclose(w.iloc[:t + 1].to_numpy(), wt.to_numpy())
    w = cl.weights(d, sig, "none", "4h")
    assert (w.iloc[:250] == 0).all() and (w.iloc[250:400] > 0).all() and (w.iloc[400:600] < 0).all() and (w.iloc[600:] > 0).all()
    assert w.abs().max() <= 2.0


def test_shift_at_least_30_days():
    w = pd.Series(np.arange(1000.0))
    for seed in range(20):
        s = cl.shift_weights(w, np.random.default_rng(seed), 6.0)
        k = int(np.argmax(s.to_numpy() == 0))
        assert 180 <= k <= 1000 - 180


def test_book_smoke(monkeypatch):
    data = {"AAA": _bars(seed=1), "BBB": _bars(seed=2)}
    monkeypatch.setattr(cl, "_data", lambda period: (data, None))
    monkeypatch.setattr(cl, "_funding", lambda coin: pd.Series(dtype=float))
    monkeypatch.setitem(sl.FAMILIES, "_toy", lambda d: np.sign(d["close"].diff(20)).fillna(0).astype(int))
    monkeypatch.setitem(cl.ENTRIES, "_toy", "lab")
    b, ctrl = cl.book("_toy", "4h", "none", "build", draws=3)
    assert len(ctrl) == 3 and len(b) == len(cl._span("build"))
    assert np.isfinite(b).all() and b.abs().sum() > 0
    assert not all(c.equals(b) for c in ctrl)
