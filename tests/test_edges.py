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


def _hourly(end, n=48):
    idx = pd.date_range(end=end, periods=n, freq="1h")
    return pd.DataFrame({"close": np.linspace(100, 101, n), "volume": 1.0}, index=idx)


def test_a_delisted_coin_is_skipped_by_live_readers_but_kept_in_the_history_list(tmp_path):
    from apex.desk.analyst import load_cached_panel
    from apex.edges import COINS, fresh_coins
    from apex.live.crypto_book import HyperliquidFeed
    assert "TON" in COINS                                                     # the backtests still need its history
    now = pd.Timestamp("2026-11-09 12:00")
    keep, notes = fresh_coins({"BTC": now - pd.Timedelta(hours=1), "ETH": now - pd.Timedelta(hours=2), "TON": pd.Timestamp("2026-06-15"), "NEW": None})
    assert keep == ["BTC", "ETH"] and any(n.startswith("TON: last bar 2026-06-15") for n in notes) and any(n.startswith("NEW") for n in notes)
    assert fresh_coins({"BTC": now - pd.Timedelta(hours=20), "ETH": now - pd.Timedelta(hours=21)})[0] == ["BTC", "ETH"]   # a whole-feed outage skips nothing
    _hourly(now - pd.Timedelta(hours=1)).to_parquet(tmp_path / "BTC_1h.parquet")
    _hourly(pd.Timestamp("2026-06-15")).to_parquet(tmp_path / "TON_1h.parquet")
    P, V, F = load_cached_panel(str(tmp_path), now=now)
    assert list(P.columns) == ["BTC"] and P.attrs["skipped"][0].startswith("TON")

    class Feed(HyperliquidFeed):
        def candles(self, coin, now_ms):
            return pd.read_parquet(self.dir / f"{coin}_1h.parquet")

        def funding(self, coin, now_ms):
            return pd.Series([0.0001], index=[now - pd.Timedelta(hours=2)], name="rate")
    feed = Feed(coins=["BTC", "TON"], cache_dir=str(tmp_path))
    P, V, F = feed.panel(now)
    assert list(P.columns) == ["BTC"] and feed.skipped and feed.skipped[0].startswith("TON")


def test_the_hourly_cache_never_stores_a_bar_that_is_still_forming(tmp_path, monkeypatch):
    import pandas as pd
    from apex.live import crypto_book as cb
    now = pd.Timestamp("2026-11-11 10:07")
    bar = lambda t, c: {"t": int(pd.Timestamp(t).timestamp() * 1000), "c": str(c), "v": "1"}
    monkeypatch.setattr(cb, "_post", lambda body: [bar("2026-11-11 08:00", 100), bar("2026-11-11 09:00", 101), bar("2026-11-11 10:00", 150)])
    feed = cb.HyperliquidFeed(coins=["BTC"], cache_dir=str(tmp_path), pause=0.0)
    got = feed.candles("BTC", int(now.timestamp() * 1000))
    stored = pd.read_parquet(tmp_path / "BTC_1h.parquet")
    assert got.index.max() == pd.Timestamp("2026-11-11 10:00") and stored.index.max() == pd.Timestamp("2026-11-11 09:00")
    later = pd.Timestamp("2026-11-11 12:30")                   # the book missed 11:00; a reader of the cache now sees no 10:00 bar at 150
    assert 150.0 not in stored[stored.index + pd.Timedelta(hours=1) <= later]["close"].values
