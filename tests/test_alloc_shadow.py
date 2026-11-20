import json

import numpy as np
import pandas as pd

from apex.fund import alloc_shadow as a

CAPS = (0.10, 0.10)


def series(seed, n=70, base=None, noise=0.0, scale=0.01):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-09-01", periods=n, freq="D")
    x = rng.normal(0, scale, n) if base is None else base.values + rng.normal(0, noise, n)
    return pd.Series(x, index=idx)


def clones():
    t = series(1)
    return {"trend": t, "bayes_band": series(2, base=t, noise=0.0005), "ml": series(3), "macro": series(4)}


def test_net_cap_scales_only_the_books_pushing_the_net_and_lands_on_the_cap():
    legs = {"a": {"BTC": 0.30}, "b": {"ETH": 0.20}, "c": {"SOL": -0.10}}
    k, binds = a.net_cap(legs, {"a": 1.0, "b": 1.0, "c": 1.0}, CAPS)
    assert k["c"] == 1.0 and k["a"] == k["b"] < 1.0
    assert abs(0.30 * k["a"] + 0.20 * k["b"] - 0.10 - 0.10) < 1e-9
    assert [x["bucket"] for x in binds] == ["crypto"] and binds[0]["holds"] and binds[0]["net_before"] == 0.4


def test_no_cap_binds_when_the_net_is_inside_it_even_with_large_gross():
    legs = {"a": {"BTC": 0.5}, "b": {"BTC": -0.45}}
    k, binds = a.net_cap(legs, {"a": 1.0, "b": 1.0}, CAPS)
    assert k == {"a": 1.0, "b": 1.0} and binds == []


def test_xyz_and_crypto_are_separate_buckets_and_a_short_net_is_capped_too():
    legs = {"a": {"BTC": 0.05, "xyz:GOLD": -0.4}, "b": {"xyz:SILVER": -0.2}}
    k, binds = a.net_cap(legs, {"a": 1.0, "b": 1.0}, CAPS)
    assert [x["bucket"] for x in binds] == ["xyz"]
    assert abs(a.nets(legs, {b: k[b] for b in k})["xyz"] + 0.10) < 1e-9


def test_cap_holds_when_a_cut_for_one_bucket_moves_the_other():
    legs = {"a": {"BTC": 0.3, "xyz:X": 0.1}, "b": {"ETH": 0.1, "xyz:Y": 0.3}}
    k, binds = a.net_cap(legs, {"a": 1.0, "b": 1.0}, CAPS)
    n = a.nets(legs, k)
    assert abs(n["crypto"]) <= 0.10 + 1e-6 and abs(n["xyz"]) <= 0.10 + 1e-6 and all(b["holds"] for b in binds)


def test_allocate_applies_the_guard_then_the_cap_and_only_lowers():
    legs = {"trend": {"BTC": 0.3}, "bayes_band": {"BTC": 0.3}, "ml": {"ETH": 0.05}, "macro": {"xyz:GOLD": 0.02}}
    shares = {"trend": 1.0, "bayes_band": 0.12, "ml": 1.0, "macro": 1.0}
    r = a.allocate(shares, legs, clones(), CAPS)
    assert r["groups"] == [["bayes_band", "trend"]]
    assert abs(abs(r["after_guard"]["trend"]) + abs(r["after_guard"]["bayes_band"]) - 1.0) < 1e-9
    assert r["cap_bound"] == ["crypto"] and r["net_exposure"]["shadow"]["crypto"] <= 0.10 + 1e-6
    assert all(abs(r["output_weights"][b]) <= abs(shares[b]) + 1e-12 for b in shares)
    assert r["diff_vs_fixed"]["macro"] == 0.0 and r["diff_vs_fixed"]["trend"] < 0


def test_tick_writes_the_file_and_logs_the_first_tick_of_a_day_only(tmp_path):
    legs = {"trend": {"BTC": 0.05}, "ml": {"ETH": 0.02}}
    shares = {"trend": 1.0, "ml": 1.0}
    r = a.tick(pd.Timestamp("2026-12-01 03:00"), shares, legs, clones(), tmp_path, CAPS)
    assert r["mode"] == "shadow" and r["trades"] is False and r["cap_bound"] == []
    saved = json.loads((tmp_path / "alloc_shadow.json").read_text())
    assert set(saved) >= {"input_weights", "output_weights", "groups", "cap_bound", "diff_vs_fixed"}
    a.tick(pd.Timestamp("2026-12-01 09:00"), {"trend": 0.5, "ml": 1.0}, legs, clones(), tmp_path, CAPS)
    log = json.loads((tmp_path / "alloc_shadow_log.json").read_text())
    assert list(log) == ["2026-12-01"] and log["2026-12-01"]["in"]["trend"] == 1.0


def test_stats_on_a_known_series():
    s = a.stats(pd.Series([0.10, -0.20, 0.05]))
    assert s["worst_day"] == -0.2 and abs(s["total_return"] - (1.1 * 0.8 * 1.05 - 1)) < 1e-5 and abs(s["max_dd"] - 0.2) < 1e-5


def test_score_compares_series_and_applies_the_bar():
    idx = pd.date_range("2026-11-01", periods=70, freq="D")
    r = {"x": pd.Series(0.001, index=idx), "y": pd.Series([0.02, -0.03] * 35, index=idx)}
    s = a.score(r, {"x": 1.0, "y": 1.0}, {"x": 1.0, "y": 0.2})
    assert s["fixed"]["days"] == 70 and s["shadow"]["max_dd"] < s["fixed"]["max_dd"] and s["lower_max_dd"]
    assert s["result"] in ("PASS", "FAIL") and s["weeks"] == 10.0
    short = a.score({k: v.iloc[:20] for k, v in r.items()}, {"x": 1.0, "y": 1.0}, {"x": 1.0, "y": 0.2})
    assert short["result"] == "NOT YET"
    same = a.score(r, {"x": 1.0, "y": 1.0}, {"x": 1.0, "y": 1.0})
    assert same["result"] == "FAIL"                     # equal drawdown is not lower


def test_score_fails_when_return_falls_more_than_ten_percent_below_fixed():
    idx = pd.date_range("2026-11-01", periods=70, freq="D")
    r = {"x": pd.Series(0.002, index=idx), "y": pd.Series([0.001, -0.001] * 35, index=idx)}
    s = a.score(r, {"x": 1.0, "y": 0.0}, {"x": 0.5, "y": 0.0})
    assert not s["return_within_10pct"] and s["result"] == "FAIL"


def test_replay_decides_each_day_from_earlier_days_and_log_score_reads_the_log(tmp_path):
    ret = clones()
    legs = {"trend": {"BTC": 0.05}}
    fixed, shadow = a.replay(ret, {"trend": 1.0, "bayes_band": 0.12, "ml": 1.0, "macro": 1.0}, legs, CAPS)
    assert (shadow.abs() <= fixed.abs() + 1e-12).all().all() and shadow["trend"].iloc[-1] < 1.0
    assert a.score(ret, fixed, shadow)["weeks"] == round(len(fixed) / 7, 1)
    assert a.score_log(tmp_path)["result"] == "NOT YET"
    for name, rel in a.RETURN_FILES.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        ret[name].to_frame("net").to_parquet(p)
    for d in ret["trend"].index[-3:]:
        a.tick(d + pd.Timedelta(hours=1), {"trend": 1.0, "bayes_band": 0.12}, {}, None, tmp_path, CAPS)
    s = a.score_log(tmp_path)
    assert s["result"] == "NOT YET" and s["fixed"]["days"] == 3
