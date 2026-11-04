import numpy as np
import pandas as pd

from apex.broad import run, sleeves
from apex.positioning import make_edges
from apex.edges import hourly_vol


def _daily(n=400, k=12, seed=5):
    idx = pd.date_range("2023-01-02", periods=n, freq="D")
    rng = np.random.default_rng(seed)
    P = pd.DataFrame(10 * np.exp(np.cumsum(rng.normal(0, 0.03, (n, k)), axis=0)), index=idx, columns=[f"C{i}" for i in range(k)])
    P.iloc[:100, 0] = np.nan                       # listed late
    P.iloc[300:, 1] = np.nan                       # delisted
    Q = pd.DataFrame(rng.lognormal(15, 1, (n, k)), index=idx, columns=P.columns).where(P.notna())
    F = pd.DataFrame(rng.normal(1e-4, 3e-4, (n, k)), index=idx, columns=P.columns).where(P.notna())
    return P, Q, F


def test_broad_sleeves_are_causal_and_close_delisted():
    P, Q, F = _daily()
    cut = 250
    P2, Q2, F2 = P.copy(), Q.copy(), F.copy()
    P2.iloc[cut:] *= 2.0
    Q2.iloc[cut:] *= 9
    F2.iloc[cut:] = 0.01
    a, b = sleeves(P, Q, F, top=8), sleeves(P2, Q2, F2, top=8)
    for k in a:
        pd.testing.assert_frame_equal(a[k].iloc[:cut].fillna(0), b[k].iloc[:cut].fillna(0), obj=k)
        out = run(a[k], P, Q, F)
        assert np.isfinite(out["net"]).all()


def test_positioning_edges_are_causal():
    n = 24 * 120
    idx = pd.date_range("2024-01-01", periods=n, freq="h")
    rng = np.random.default_rng(2)
    cols = ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB"]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.006, (n, 6)), axis=0)), index=idx, columns=cols)
    M = {k: pd.DataFrame(rng.lognormal(0, 0.2, (n, 6)), index=idx, columns=cols).shift(1)
         for k in ("oi_usd", "ls_top_acc", "ls_top_pos", "ls_all", "taker_ratio")}
    cut = n - 24 * 10
    P2 = P.copy(); P2.iloc[cut:] *= 1.4
    M2 = {k: v.copy() for k, v in M.items()}
    for v in M2.values():
        v.iloc[cut:] *= 3
    for name, f in make_edges(M).items():
        a = f(P, None, None, hourly_vol(P)).iloc[:cut].fillna(0)
        b = make_edges(M2)[name](P2, None, None, hourly_vol(P2)).iloc[:cut].fillna(0)
        pd.testing.assert_frame_equal(a, b, obj=name)
