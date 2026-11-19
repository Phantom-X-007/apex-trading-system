"""Clusters 267 to 269 (HL_EDGE 99): each rule finds what is planted in synthetic data, finds nothing in noise, and reads nothing from after
its decision."""
import math

import numpy as np
import pandas as pd

from apex import hl_inflow as I
from apex import lvn_reject as L
from apex import move_fade as M


def minutes(days=120, seed=0, revert=0.0, start="2024-01-01"):
    """1-minute bars. With revert > 0, each day is pulled back toward its open (a mean-reverting day)."""
    rng = np.random.default_rng(seed)
    n = days * 1440
    idx = pd.date_range(start, periods=n, freq="min")
    px = np.empty(n)
    p = 100.0
    for d in range(days):
        op = p
        for m in range(1440):
            i = d * 1440 + m
            p *= math.exp(rng.normal(0, 0.0006) - revert * math.log(p / op))
            px[i] = p
    c = px
    o = np.concatenate([[c[0]], c[:-1]])
    h = np.maximum(o, c) * (1 + rng.uniform(0, 2e-4, n))
    l = np.minimum(o, c) * (1 - rng.uniform(0, 2e-4, n))
    q = rng.uniform(1e5, 1e6, n)
    return pd.DataFrame({"open": o, "high": h, "low": l, "close": c, "qvol": q, "tbq": q * rng.uniform(0.3, 0.7, n)}, index=idx)


def frame_from(df, tmp_path, coin="ZZZ"):
    (tmp_path / "m1").mkdir(exist_ok=True)
    df.to_parquet(tmp_path / "m1" / f"{coin}.parquet")
    return M.coin_frame(coin, tmp_path / "m1", tmp_path / "nobvol", tmp_path / "nometrics")


def test_the_expected_move_uses_yesterday_only(tmp_path):
    days = pd.date_range("2024-01-01", periods=60, freq="D")
    close = pd.Series(np.exp(np.cumsum(np.random.default_rng(1).normal(0, 0.02, 60))), index=days)
    sd = M.expected_sd("ZZZ", close, tmp_path)
    close2 = close.copy()
    close2.iloc[40:] *= 3                                    # change the future
    sd2 = M.expected_sd("ZZZ", close2, tmp_path)
    pd.testing.assert_series_equal(sd.iloc[:40], sd2.iloc[:40])
    (tmp_path / "BTC.parquet").write_bytes(b"")
    pd.DataFrame({"iv": np.full(60, 73.0)}, index=days).to_parquet(tmp_path / "BTC.parquet")
    iv = M.expected_sd("BTC", close, tmp_path)
    assert math.isnan(iv.iloc[0]) and abs(iv.iloc[1] - 0.73 / math.sqrt(365)) < 1e-12   # implied vol / sqrt(365), a day late


def test_the_fade_earns_where_days_revert_and_loses_its_costs_where_they_do_not(tmp_path):
    fr = frame_from(minutes(days=90, seed=2, revert=0.004), tmp_path)
    frames = {"ZZZ": fr}
    r = M.judge(frames, "move_fade", ("2024-02-05", "2024-03-30"), seeds=5)
    assert r["trades"] > 10 and r["sharpe"] > 1 and r["mean_R"] > 0
    fr0 = frame_from(minutes(days=90, seed=3, revert=0.0), tmp_path, "YYY")
    r0 = M.judge({"YYY": fr0}, "move_fade", ("2024-02-05", "2024-03-30"), seeds=5)
    assert r0["before_cost"] < 1.5 and r0["sharpe"] < r["sharpe"]


def test_lvn_zones_are_found_where_a_one_sided_burst_crossed_thin_ground():
    rng = np.random.default_rng(4)
    a = 3 * 1440
    c = np.concatenate([rng.normal(100, 0.05, a // 2), np.linspace(100.2, 101.8, 20), rng.normal(102, 0.05, a // 2 - 20)])
    h, l = c + 0.01, c - 0.01
    vol = np.full(a, 1e5)
    tbq = np.where((c > 100.2) & (c < 101.8), vol * 0.95, vol * 0.5)     # buyers crossed the gap
    z = L.zones_for_day(0, a, h, l, c, vol, tbq)
    assert len(z) >= 1 and (z[:, 2] > 0).all() and (z[:, 0] > 100.1).all() and (z[:, 1] < 101.9).all()


def test_the_lvn_rule_runs_end_to_end_on_noise_and_finds_nothing(tmp_path):
    df = minutes(days=40, seed=5)
    (tmp_path / "m1").mkdir()
    df.to_parquet(tmp_path / "m1" / "ZZZ.parquet")
    fr = L.coin_frame("ZZZ", tmp_path / "m1")
    r = L.judge({"ZZZ": fr}, ("2024-01-05", "2024-02-08"), seeds=3)
    assert not r["passes"]


def test_the_inflow_signal_is_a_day_late_and_finds_a_planted_lead():
    days = pd.date_range("2023-01-01", periods=900, freq="D")
    rng = np.random.default_rng(6)
    flow = pd.Series(rng.normal(0, 0.02, 900), index=days)
    tvl = pd.Series(np.exp(np.cumsum(flow)) * 1e9, index=days)
    sig = I.signal(tvl)
    tvl2 = tvl.copy()
    tvl2.iloc[500:] *= 2
    pd.testing.assert_series_equal(sig.iloc[:500], I.signal(tvl2).iloc[:500])
    lead = flow.rolling(7).sum()
    r = pd.Series(rng.normal(0, 0.03, 900), index=days) + 0.01 * np.sign(lead - lead.rolling(90).mean()).shift(2).fillna(0)  # pays the day after it is known
    out = I.judge("inflow_majors", ("2023-06-01", "2025-06-01"), tvl, r_basket=r, seeds=5)
    assert out["sharpe"] > 1 and out["sharpe"] > out["bar"]
    noise = I.judge("inflow_majors", ("2023-06-01", "2025-06-01"), tvl, r_basket=pd.Series(rng.normal(0, 0.03, 900), index=days), seeds=5)
    assert not noise["passes"]
