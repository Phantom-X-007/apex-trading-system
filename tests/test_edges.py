import numpy as np
import pandas as pd

from apex.edges import EDGES, hourly_vol, run_edge


def _panel(n=24 * 200, seed=3):
    idx = pd.date_range("2024-01-01", periods=n, freq="h")
    rng = np.random.default_rng(seed)
    cols = ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB"]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.006, (n, len(cols))), axis=0)), index=idx, columns=cols)
    V = pd.DataFrame(rng.lognormal(10, 0.5, (n, len(cols))), index=idx, columns=cols)
    F = pd.DataFrame(np.nan, index=idx, columns=cols)
    settle = idx[np.isin(idx.hour, [23, 7, 15])]
    F.loc[settle] = rng.normal(1e-4, 1e-4, (len(settle), len(cols)))
    return P, V, F


def test_every_edge_is_causal():
    P, V, F = _panel()
    cut = len(P) - 24 * 20
    P2, V2, F2 = P.copy(), V.copy(), F.copy()
    P2.iloc[cut:] *= 1.5
    V2.iloc[cut:] *= 7
    F2.iloc[cut:] = 5e-3
    for name, f in EDGES.items():
        a = f(P, V, F, hourly_vol(P)).iloc[:cut].fillna(0)
        b = f(P2, V2, F2, hourly_vol(P2)).iloc[:cut].fillna(0)
        pd.testing.assert_frame_equal(a, b, obj=name)


def test_long_pays_positive_funding():
    P, V, F = _panel(24 * 60)
    P[:] = 100.0                                   # no price moves: P&L is funding and costs only
    import apex.edges as E
    E.EDGES["_long"] = lambda P, V, F, h: pd.DataFrame(0.01, index=P.index, columns=P.columns)
    try:
        out = run_edge("_long", P, V, F, hourly_vol(P))
    finally:
        E.EDGES.pop("_long")
    expected = -(F.shift(0).fillna(0) * 0.01).sum(axis=1).iloc[1:].sum()
    assert np.isclose(out["hourly"].sum() + out["cost_daily"].sum(), expected, atol=1e-9)
