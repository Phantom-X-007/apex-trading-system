"""apex/venues.py parses each venue's answers into data/universe's shape; apex/cross_venue.py earns a planted funding gap, hedged, and
nothing from noise; apex/per_market.py helps where markets truly differ and not where they do not."""
import json

import numpy as np
import pandas as pd

from apex import cross_venue as X
from apex import per_market as PM
from apex import venues as V


def fake_getter(pages):
    def get(url, **kw):
        for key, body in pages.items():
            if key in url:
                return json.dumps(body(url) if callable(body) else body).encode()
        raise AssertionError(url)
    return get


def test_bybit_bars_and_funding_become_one_daily_frame(monkeypatch):
    monkeypatch.setattr(V, "START_MS", int(pd.Timestamp("2024-01-01", tz="UTC").value // 1_000_000))
    t0 = int(pd.Timestamp("2024-01-01", tz="UTC").value // 1_000_000)
    days = [t0 + i * 86_400_000 for i in range(40)]
    kl = {"result": {"list": [[str(t), "1", "2", "0.5", "1.5", "10", "15"] for t in reversed(days)]}}
    fr = {"result": {"list": [{"fundingRate": "0.0001", "fundingRateTimestamp": str(t + h * 3_600_000)} for t in reversed(days) for h in (0, 8, 16)]}}
    get = fake_getter({"/v5/market/kline": kl, "/v5/market/funding/history": fr,
                       "instruments-info": {"result": {"list": [{"symbol": "BTCUSDT", "contractType": "LinearPerpetual", "quoteCoin": "USDT"},
                                                                {"symbol": "BTCUSDC", "contractType": "LinearPerpetual", "quoteCoin": "USDC"}]}}})
    assert V.bybit_symbols(get) == ["BTCUSDT"]
    d = V.bybit_daily("BTCUSDT", get)
    assert len(d) == 40 and d["close"].iloc[0] == 1.5 and d["qvol"].iloc[0] == 15.0
    assert abs(d["funding"].iloc[5] - 0.0003) < 1e-12                       # three payments a day, summed


def test_okx_names_line_up_with_binance_names():
    assert V.okx_name("BTC-USDT-SWAP") == "BTCUSDT" and V.okx_name("1000PEPE-USDT-SWAP") == "1000PEPEUSDT"


def _venue(tmp_path, venue, P, F):
    d = tmp_path / venue
    d.mkdir(parents=True, exist_ok=True)
    for c in P.columns:
        pd.DataFrame({"close": P[c], "qvol": 1e8, "funding": F[c]}).to_parquet(d / f"{c}.parquet")


def test_a_persistent_funding_gap_is_earned_hedged_and_noise_is_not(tmp_path, monkeypatch):
    rng = np.random.default_rng(1)
    idx = pd.date_range("2022-01-01", periods=1100, freq="D")
    coins = [f"C{i}USDT" for i in range(12)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.04, (1100, 12)), axis=0)), index=idx, columns=coins)
    basis = pd.DataFrame(1 + rng.normal(0, 0.0005, (1100, 12)), index=idx, columns=coins)
    level = rng.normal(0, 0.002, 12)                                         # each coin's lasting gap between venues
    Fa = pd.DataFrame(0.0003 + level + rng.normal(0, 0.0003, (1100, 12)), index=idx, columns=coins)
    Fb = pd.DataFrame(0.0003 + rng.normal(0, 0.0003, (1100, 12)), index=idx, columns=coins)
    monkeypatch.setattr(X, "UNIVERSE", tmp_path / "binance")
    monkeypatch.setattr(X, "VENUES", tmp_path)
    _venue(tmp_path, "binance", P, Fa)
    _venue(tmp_path, "bybit", P * basis, Fb)
    r = X.gap_returns(("binance", "bybit"), X.CRYPTO_DEV)
    assert X.sharpe(r) > 2
    _venue(tmp_path, "bybit", P * basis, Fa + rng.normal(0, 0.0003, (1100, 12)))   # no lasting gap
    r0 = X.gap_returns(("binance", "bybit"), X.CRYPTO_DEV)
    assert X.sharpe(r0) < 0.75


def test_per_market_tuning_helps_only_where_markets_really_differ():
    rng = np.random.default_rng(2)
    idx = pd.date_range("2016-01-01", periods=252 * 8, freq="B")
    cols = []
    rets = []
    for i in range(24):                                     # half the markets trend on a short horizon, half on a long one
        span = 15 if i < 12 else 150
        e = rng.normal(0, 0.01, len(idx))
        drift = pd.Series(e).rolling(span, min_periods=1).mean().shift(1).fillna(0).to_numpy() * (0.9 if span == 15 else 3.0)
        rets.append(e + drift)
        cols.append(f"M{i}")
    P = pd.DataFrame(100 * np.exp(np.cumsum(np.array(rets).T, axis=0)), index=idx, columns=cols)
    df = PM.walk(P, pd.Series(0.5, index=cols), 252)
    s = PM.summarise(df)
    assert s["market_years"] > 100 and s["mean_sharpe"]["per_market"] > s["mean_sharpe"]["fixed"]
    noise = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.01, (len(idx), 24)), axis=0)), index=idx, columns=cols)
    s0 = PM.summarise(PM.walk(noise, pd.Series(0.5, index=cols), 252))
    assert not s0["passes"]


def test_routing_puts_a_carry_leg_where_its_funding_is_better(tmp_path, monkeypatch):
    rng = np.random.default_rng(3)
    idx = pd.date_range("2022-01-01", periods=900, freq="D")
    coins = [f"C{i}USDT" for i in range(30)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.03, (900, 30)), axis=0)), index=idx, columns=coins)
    Fa = pd.DataFrame(rng.normal(0.0002, 0.0004, (900, 30)), index=idx, columns=coins)
    monkeypatch.setattr(X, "UNIVERSE", tmp_path / "binance")
    monkeypatch.setattr(X, "VENUES", tmp_path)
    monkeypatch.setattr(X, "HL_CARRY", tmp_path / "nohl")
    _venue(tmp_path, "binance", P, Fa)
    _venue(tmp_path, "bybit", P, Fa + 0.0003 * np.sign(Fa.mean()).to_numpy())    # Bybit pays more to shorts of positive-funding coins
    g = X.routing_gain()
    assert g["funding_gain_a_year_of_gross"] > 0 and g["share_of_legs_moved"] > 0
