import numpy as np
import pandas as pd

from apex.micro.features import book_imbalance, markouts, microprice, ofi_events, vpin
from apex.micro.mm import ASParams, as_quotes, kill_state, simulate


def _book(n=400, seed=0):
    rng = np.random.default_rng(seed)
    m = 100 + np.cumsum(rng.normal(0, 0.01, n))
    d = {"ts": np.arange(n) * 100}
    for i in range(5):
        d[f"bid_px_{i}"] = np.round(m - 0.05 - 0.1 * i, 2)
        d[f"ask_px_{i}"] = np.round(m + 0.05 + 0.1 * i, 2)
        d[f"bid_sz_{i}"] = rng.uniform(1, 5, n)
        d[f"ask_sz_{i}"] = rng.uniform(1, 5, n)
    return pd.DataFrame(d)


def test_ofi_sign_on_bid_size_increase():
    b = _book(3)
    b.loc[:, ["bid_px_0", "ask_px_0"]] = [[99.95, 100.05]] * 3
    b.loc[:, "ask_sz_0"] = 2.0
    b.loc[:, "bid_sz_0"] = [1.0, 3.0, 3.0]
    e = ofi_events(b)
    assert e.iloc[1] == 2.0 and e.iloc[2] == 0.0


def test_microprice_leans_to_thin_side_and_imbalance_bounds():
    b = _book(1)
    b[["bid_px_0", "ask_px_0", "bid_sz_0", "ask_sz_0"]] = [[99.0, 101.0, 9.0, 1.0]]
    assert microprice(b).iloc[0] > 100.0          # heavy bids → price leans up
    imb = book_imbalance(_book())
    assert imb.between(-1, 1).all()


def test_markout_positive_when_aggressor_right():
    b = _book(50)
    b["bid_px_0"] = np.linspace(100, 101, 50)
    b["ask_px_0"] = b["bid_px_0"] + 0.1
    t = pd.DataFrame({"ts": [100], "price": [100.1], "qty": [1.0], "buyer_maker": [False]})
    mo = markouts(t, b, horizons_ms=[1000])
    assert mo["mo_1000"].iloc[0] > 0


def test_vpin_one_sided_flow_is_one():
    t = pd.DataFrame({"ts": range(200), "price": 100.0, "qty": 1.0, "buyer_maker": False})
    v = vpin(t, bucket_volume=10, n_buckets=5)
    assert np.isclose(v.dropna().iloc[-1], 1.0)


def test_as_quotes_skew_with_inventory():
    p = ASParams(order_size=1.0, tick=0.01)
    flat = as_quotes(100.0, 0.0, 2.0, p)
    long_ = as_quotes(100.0, 3.0, 2.0, p)
    assert flat["bid"] < 100.0 < flat["ask"]
    assert long_["reservation"] < flat["reservation"]  # long inventory → quote lower to sell
    assert long_["half_spread_bps"] >= p.min_half_spread_bps


def test_kill_switches():
    p = ASParams(max_inventory=1.0)
    assert kill_state(0.0, None, None, p)["reasons"] == ["volatility_breach"]
    k = kill_state(1.0, 1.0, None, p)
    assert not k["allow_bid"] and k["allow_ask"] and "inventory_breach_long" in k["reasons"]
    assert not kill_state(0.0, 1.0, 5.0, p)["allow_ask"]


def test_simulate_runs_and_conserves_inventory():
    b = _book(2000)
    m = (b["bid_px_0"] + b["ask_px_0"]) / 2
    rng = np.random.default_rng(1)
    k = rng.integers(0, len(b), 600)
    t = pd.DataFrame({"ts": b["ts"].to_numpy()[k] + 50, "price": m.to_numpy()[k] + rng.choice([-0.3, 0.3], 600),
                      "qty": 1.0, "buyer_maker": rng.random(600) < 0.5}).sort_values("ts")
    res = simulate(b, t, ASParams(order_size=0.1, max_inventory=1.0, tick=0.01, max_vol_bps=1e6), vol_window=50)
    assert res.stats["fills"] > 0
    assert res.stats["max_inventory"] <= 1.0 + 0.1 + 1e-9
