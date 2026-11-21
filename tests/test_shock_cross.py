"""shock_cross on made-up hourly bars: the shock and its 24-hour cooldown, the thirds and their weights, entry at the close of h+1 and exit
twelve bars later, costs and funding as charged, nothing after a shock hour moving what was decided at it, the build check on data/lab's bar
label, the count's stop, the funding refusal, and the holdout opened once, only after development passed, recorded first."""
import math

import numpy as np
import pandas as pd
import pytest

from apex import shock_cross as sc

HOUR = pd.Timedelta(hours=1)


def synthetic(start="2019-11-20", end="2020-08-31 23:00", n=14, shocks=40, first_shock="2020-01-03 05:00", seed=3, gap_h=125):
    idx = pd.date_range(start, end, freq="h")
    rng = np.random.default_rng(seed)
    rb = rng.normal(0, 0.003, len(idx))
    at = [idx.get_loc(pd.Timestamp(first_shock) + k * gap_h * HOUR) for k in range(shocks)]
    rb[at] = -0.03
    lab = {"BTC": pd.DataFrame({"close": 30000 * np.exp(np.cumsum(rb))}, index=idx)}
    for j in range(n):
        r = (0.5 + j / n) * rb + rng.normal(0, 0.004, len(idx))
        lab[f"C{j:02d}"] = pd.DataFrame({"close": 10 * np.exp(np.cumsum(r))}, index=idx)
    days = pd.date_range(idx[0].normalize(), idx[-1].normalize(), freq="D")
    F = pd.DataFrame(2.4e-4, index=days, columns=[f"C{j:02d}USDT" for j in range(n)])
    return {"lab": lab, "lab_by_root": {"data/lab/test": lab}, "btc": lab["BTC"]["close"], "V": None, "F": F, "raw": lambda s: None,
            "archive": lambda s, m: lab["BTC"]["close"]}, [idx[i] for i in at]


def later(x, t, f):
    y = x.copy()
    k = y.index > t
    y.loc[k] = f(y.loc[k].to_numpy())
    return y


# ------------------------------------------------------------------------------------------------ funding
def test_hourly_funding_charges_each_settlement_to_the_bar_it_ends_and_falls_back_to_the_day_sum():
    idx = pd.date_range("2022-12-31 20:00", "2023-01-01 12:00", freq="h")
    raw = pd.Series([1e-4, 2e-4], index=pd.to_datetime(["2023-01-01 00:00:00.004", "2023-01-01 08:00:00.003"]))
    daily = pd.Series([2.4e-3, 9.9], index=pd.to_datetime(["2022-12-31", "2023-01-01"]))
    f = sc.hourly_funding(raw, daily, idx)
    assert f[pd.Timestamp("2022-12-31 22:00")] == pytest.approx(1e-4)              # before the record: the day's sum / 24
    assert f[pd.Timestamp("2022-12-31 23:00")] == pytest.approx(1e-4)              # the 00:00 settlement ends the 23:00 bar
    assert f[pd.Timestamp("2023-01-01 07:00")] == pytest.approx(2e-4)
    assert f[pd.Timestamp("2023-01-01 03:00")] == 0.0                              # inside the record, a bar with no settlement pays nothing
    assert f[pd.Timestamp("2023-01-01 10:00")] == pytest.approx(9.9 / 24)          # after its last settlement: the day's sum again
    assert sc.hourly_funding(None, None, idx).isna().all()


# ------------------------------------------------------------------------------------------------ the event
def test_a_shock_is_a_btc_hour_at_or_below_minus_2_5_pct_and_a_shock_within_24_hours_is_not_new():
    idx = pd.date_range("2024-01-01", periods=80, freq="h")
    r = pd.Series(0.0, index=idx)
    r.iloc[[5, 29, 30, 60]] = [math.log(0.975), -0.03, -0.03, -0.026]
    r.iloc[10] = math.log(0.976)                                                    # -2.4 %: not a shock
    assert sc.shock_hours(r) == [idx[5], idx[30], idx[60]]                          # idx[29] is exactly 24 h after idx[5]
    b = pd.Series(100.0, index=idx).drop(idx[40])
    b.iloc[40:] = 90.0                                                              # the fall straddles a missing hour
    assert sc.shock_hours(sc.btc_returns(b)) == []


def test_the_rule_is_long_the_third_that_held_and_short_the_third_that_broke_inverse_vol_half_each():
    r = np.array([-0.01, -0.05, 0.0, -0.08, -0.02, -0.01, -0.08])
    lp, sp = sc.legs(r)
    assert list(lp) == [2, 0] and list(sp) == [3, 6]                                # ties by column order
    w = sc.leg_weights(np.array([0.01, 0.02, 0.02, 0.01, 0.03, 0.04, 0.03]), lp, sp)
    assert w[lp].sum() == pytest.approx(0.5) and w[sp].sum() == pytest.approx(-0.5) and np.abs(w).sum() == pytest.approx(1.0)
    assert w[0] / w[2] == pytest.approx(2.0)                                         # half the volatility, twice the weight
    assert (w[[1, 4, 5]] == 0).all()


def test_the_universe_needs_bars_from_h_minus_1_to_h_plus_14_and_30_days_of_history():
    data, shocks = synthetic(n=9, shocks=3)
    data["lab"]["C00"] = data["lab"]["C00"].drop(shocks[0] + 14 * HOUR)            # one bar missing at the late exit
    data["lab"]["C01"] = data["lab"]["C01"][data["lab"]["C01"].index > shocks[0] - pd.Timedelta(days=20)]
    p, rb = sc.panel_of(data)
    i = p.row(shocks[0])
    names = [p.coins[c] for c in p.members(i)]
    assert "C00" not in names and "C01" not in names and len(names) == 7
    assert sc.event_book(p, shocks[0]) is None                                      # 7 coins: under MIN_COINS, skipped
    assert sc.event_book(p, shocks[1]) is not None


def test_entry_is_the_close_of_h_plus_1_and_exit_twelve_bars_later_with_costs_and_funding_as_charged():
    data, shocks = synthetic(n=12, shocks=2)
    p, rb = sc.panel_of(data)
    ev = sc.event_book(p, shocks[0])
    r = sc.event_result(p, ev)
    i = ev["i"]
    c = p.C.iloc[:, ev["cols"]]
    gross = float((ev["w"] * (c.iloc[i + 13].to_numpy() / c.iloc[i + 1].to_numpy() - 1)).sum())
    assert r["gross"] == pytest.approx(gross)
    assert r["cost"] == pytest.approx(2 * (sc.PERP_TAKER_BP + sc.SLIP_SMALL_BP) * 1e-4)        # 1x gross, no volume record: 6 bp
    assert r["funding"] == pytest.approx(-ev["w"].sum() * 12 * 2.4e-4 / 24)                    # 12 bars at the day's sum / 24
    assert r["net"] == pytest.approx(r["gross"] - r["cost"] + r["funding"])
    assert r["path"].sum() == pytest.approx(r["net"])
    late = sc.event_result(p, ev, delay=1)
    assert late["gross"] == pytest.approx(float((ev["w"] * (c.iloc[i + 14].to_numpy() / c.iloc[i + 2].to_numpy() - 1)).sum()))
    two = sc.event_result(p, ev, cost_mult=2.0)
    assert two["cost"] == pytest.approx(2 * r["cost"]) and two["gross"] == r["gross"]


def test_the_ten_largest_pay_2_bp_on_the_last_complete_day_before_the_entry():
    data, shocks = synthetic(n=12, shocks=2)
    days = data["F"].index
    V = pd.DataFrame(1e6, index=days, columns=list(data["F"].columns) + [f"X{k}USDT" for k in range(20)])
    V.loc[:, [f"X{k}USDT" for k in range(9)]] = 1e9                                # nine others are larger than any lab coin
    V["C03USDT"] = 2e9                                                              # so C03 is the only lab coin in the ten
    data["V"] = V
    p, rb = sc.panel_of(data)
    ev = sc.event_book(p, shocks[0])
    slip = p.slip_bp(ev["i"] + 1, ev["cols"])
    names = [p.coins[c] for c in ev["cols"]]
    assert {n: s for n, s in zip(names, slip) if s == sc.SLIP_LARGE_BP} == {"C03": 2.0}


def test_nothing_after_a_shock_hour_changes_the_events_coins_or_weights_up_to_it():
    data, shocks = synthetic()
    t = shocks[10]
    p, rb = sc.panel_of(data)
    a = {h: sc.event_book(p, h) for h in sc.shock_hours(rb) if h <= t}
    rng = np.random.default_rng(9)
    d2 = dict(data)
    d2["lab"] = {c: later(x, t, lambda v: v * np.exp(rng.normal(0, 0.05, v.shape))) for c, x in data["lab"].items()}
    d2["btc"] = d2["lab"]["BTC"]["close"]
    p2, rb2 = sc.panel_of(d2)
    b = {h: sc.event_book(p2, h) for h in sc.shock_hours(rb2) if h <= t}
    assert list(a) == list(b) and len(a) == 11
    for h in a:
        assert list(a[h]["cols"]) == list(b[h]["cols"]) and np.array_equal(a[h]["w"], b[h]["w"])


def test_the_random_leg_control_uses_the_events_universe_and_leg_sizes_and_its_draw_depends_on_seed_draw_and_event_only():
    data, shocks = synthetic(n=13)
    p, rb = sc.panel_of(data)
    rule = sc.event_book(p, shocks[2])
    draw = lambda h, d: sc.event_book(p, h, np.random.default_rng([sc.SEED, 1, d, sc._key(h)]))
    x, y = draw(shocks[2], 0), draw(shocks[2], 0)
    assert np.array_equal(x["w"], y["w"]) and list(x["cols"]) == list(rule["cols"])
    assert (x["w"] > 0).sum() == (rule["w"] > 0).sum() == 13 // 3 and (x["w"] < 0).sum() == 13 // 3
    assert not np.array_equal(draw(shocks[2], 1)["w"], x["w"])


def test_the_no_shock_pool_is_calm_hours_away_from_shocks():
    data, shocks = synthetic()
    p, rb = sc.panel_of(data)
    pool = sc.calm_pool(p, rb, "2020-01-01", "2020-03-31")
    hours = [h for v in pool.values() for h in v]
    assert hours and all(abs(rb[h]) < sc.CALM for h in hours)
    assert not any(s < h <= s + sc.COOLDOWN for h in hours for s in shocks)


# ------------------------------------------------------------------------------------------------ the build check
def test_the_label_check_passes_open_labelled_bars_and_names_close_labelled_ones():
    idx = pd.date_range("2020-01-01", "2020-01-31 23:00", freq="h")
    arch = pd.Series(np.linspace(100, 120, len(idx)), index=idx)
    ok = sc.label_check(arch.copy(), arch, "2020-01")
    assert ok["ok"] and ok["max_rel_diff"] == 0.0
    shifted = pd.Series(arch.to_numpy(), index=idx + HOUR)                          # the same closes stamped at their close time
    bad = sc.label_check(shifted, arch, "2020-01")
    assert not bad["ok"] and bad["max_rel_diff_if_close_labelled"] == pytest.approx(0.0)
    assert sc.check_month(pd.Series(1.0, index=pd.date_range("2019-12-15", "2020-03-01", freq="h"))) == "2020-01"


def test_a_failed_build_check_refuses_before_anything_is_counted(tmp_path):
    data, _ = synthetic()
    data["archive"] = lambda s, m: pd.Series(data["btc"].to_numpy() * 1.001, index=data["btc"].index)
    r = sc.run(load=lambda which: data, reports=tmp_path, opened=tmp_path / "o.txt", draws=2)
    assert r["status"].startswith("refused: data/lab") and "count" not in r and not (tmp_path / "shock_cross_count.txt").exists()
    data["archive"] = lambda s, m: (_ for _ in ()).throw(OSError("no network"))
    assert sc.run(load=lambda which: data, reports=tmp_path, opened=tmp_path / "o.txt", draws=2)["status"].startswith("refused")


# ------------------------------------------------------------------------------------------------ the run
def test_too_few_events_stop_the_test_with_no_result(tmp_path):
    data, _ = synthetic(shocks=12)
    r = sc.run(load=lambda which: data, reports=tmp_path, opened=tmp_path / "o.txt", draws=2)
    assert r["status"].startswith("too few") and "development" not in r
    assert "12 events" in (tmp_path / "shock_cross_count.txt").read_text()


def test_missing_funding_refuses_before_any_return(tmp_path):
    data, _ = synthetic()
    data["F"] = data["F"].iloc[:, :3]                                               # most coins have no funding record at all
    r = sc.run(load=lambda which: data, reports=tmp_path, opened=tmp_path / "o.txt", draws=2)
    assert r["status"].startswith("refused") and "funding" in r["status"] and "development" not in r


def test_the_measure_reports_the_bar_and_every_condition(tmp_path):
    data, _ = synthetic()
    p, rb = sc.panel_of(data)
    m = sc.measure(p, rb, sc.DEV_START, sc.DEV_END, draws=3)
    assert m["events"] == 40 and m["control_random_legs"]["draws"] == 3 and m["control_no_shock"]["draws"] == 3
    v = sc.passes(m, development=True)
    assert set(v["conditions"]) == {"at_least_30_events", "mean_net_above_0_t_at_least_2", "above_random_legs_mean_plus_2sd",
                                    "above_no_shock_mean", "late_above_0", "double_cost_above_0", "event_book_max_dd_under_0.1",
                                    "mc95_dd_under_0.25"}
    assert v["pass"] == all(v["conditions"].values())
    assert "at_least_30_events" not in sc.passes(m, development=False)["conditions"]


def test_development_reads_nothing_after_its_end(tmp_path):
    data, _ = synthetic(end="2024-03-31 23:00")
    a = sc.run(load=lambda which: data, reports=tmp_path, opened=tmp_path / "o.txt", draws=2)
    end = sc.dev_cut_hour()
    d2 = dict(data)
    d2["lab"] = {c: later(x, end, lambda v: v * 3.0) for c, x in data["lab"].items()}
    d2["btc"] = d2["lab"]["BTC"]["close"]
    d2["archive"] = data["archive"]
    b = sc.run(load=lambda which: d2, reports=tmp_path, opened=tmp_path / "o.txt", draws=2)
    assert a["development"] == b["development"] and a["holdout_status"] == "locked"


def test_the_holdout_is_refused_after_a_failed_development_and_opens_once_after_a_pass(tmp_path, monkeypatch):
    dev, _ = synthetic()
    hold, _ = synthetic(start="2023-11-20", end="2024-08-31 23:00", first_shock="2024-01-03 05:00", seed=4)
    hold["lab_by_root"] = {"data/lab/build": hold["lab"]}
    load = lambda which: dev if which == "development" else hold
    opened = tmp_path / "opened.txt"
    fail = lambda m, development: {"conditions": {}, "pass": False, "dsr": 0.0, "dsr_trials": 1, "firm_dsr_gate_met": False}
    monkeypatch.setattr(sc, "passes", fail)
    r = sc.run(open_holdout=True, load=load, reports=tmp_path, opened=opened, draws=2)
    assert r["holdout_status"].startswith("refused") and not opened.exists() and "holdout" not in r
    seen = {}
    real = sc.measure

    def spy(*a, **k):
        if a[2] == sc.HOLD_START:
            seen["first"] = opened.exists()
        return real(*a, **k)

    monkeypatch.setattr(sc, "measure", spy)
    monkeypatch.setattr(sc, "passes", lambda m, development: {**fail(m, development), "pass": True})
    r = sc.run(open_holdout=True, load=load, reports=tmp_path, opened=opened, draws=2)
    assert r["holdout_status"] == "opened" and seen["first"] and (tmp_path / "shock_cross_holdout.json").exists()
    assert r["holdout"]["scale_to_10pct_vol"] == r["development"]["scale_to_10pct_vol"] and r["holdout"]["events"] == 40
    again = sc.run(open_holdout=True, load=load, reports=tmp_path, opened=opened, draws=2)
    assert "opened before" in again["holdout_status"] and "holdout" not in again
    assert opened.read_text().split().count("shock_cross") == 1


def test_a_holdout_folder_that_fails_the_label_check_is_not_opened(tmp_path, monkeypatch):
    dev, _ = synthetic()
    hold, _ = synthetic(start="2023-11-20", end="2024-04-30 23:00", first_shock="2024-01-03 05:00", shocks=10)
    hold["archive"] = lambda s, m: hold["btc"] * 1.01
    monkeypatch.setattr(sc, "passes", lambda m, development: {"conditions": {}, "pass": True, "dsr": 0.0, "dsr_trials": 1, "firm_dsr_gate_met": False})
    opened = tmp_path / "opened.txt"
    r = sc.run(open_holdout=True, load=lambda w: dev if w == "development" else hold, reports=tmp_path, opened=opened, draws=2)
    assert "label check" in r["holdout_status"] and not opened.exists()


def test_the_cli_takes_the_queues_reading_name(monkeypatch):
    seen = {}
    monkeypatch.setattr(sc, "run", lambda open_holdout=False: seen.setdefault("open", open_holdout))
    sc.main(["run", "--open-holdout", "shock_cross"])
    assert seen["open"] is True


# ------------------------------------------------------------------------------------------------ amendment 2026-11-21: the bayes_v2.funding fallback
def settlements(start="2019-11-20", end="2020-08-31 16:00", rate=1e-4):
    t = pd.date_range(start, end, freq="8h") + pd.Timedelta(milliseconds=4)          # stamped a few ms late, as the archive does
    return pd.Series(rate, index=t)


def with_fallback(rate=1e-4, keep=3):
    data, shocks = synthetic()
    data["F"] = data["F"].iloc[:, :keep] * (3e-4 / 2.4e-4)                           # the registered day sums cover three coins only, at the
                                                                                     # fallback's own 3 x 1e-4 a day where they overlap
    data["early"] = lambda coin: settlements(rate=rate) if coin != "BTC" else None
    return data, shocks


def test_the_fallback_fills_only_bars_the_registered_sources_leave_empty():
    data, shocks = with_fallback()
    data["F"] = data["F"] * 2.0                                                      # 6e-4 a day where registered, so the sources differ
    p, _ = sc.panel_of(data)
    j = p.coins.index("C00")
    k = p.coins.index("C05")
    i = p.row(pd.Timestamp("2020-02-01 07:00"))
    assert p.fr[i, j] == pytest.approx(6e-4 / 24) and not p.from_fallback[i, j]      # registered: the day's sum / 24, unchanged
    assert p.fr[i, k] == pytest.approx(1e-4) and p.from_fallback[i, k]              # the 08:00 settlement ends the 07:00 bar
    assert p.fr[i + 1, k] == 0.0 and p.from_fallback[i + 1, k]                      # inside its record, a bar without a settlement pays nothing


def test_the_fallback_has_the_registered_units_and_sign():
    data, shocks = with_fallback()
    p, _ = sc.panel_of(data)
    ev = sc.event_book(p, shocks[3])
    a = sc.event_result(p, ev)
    same = dict(data, early=None, raw=lambda s: settlements() if s not in data["F"].columns else None)   # the same, as data/funding_raw
    q, _ = sc.panel_of(same)
    b = sc.event_result(q, sc.event_book(q, shocks[3]))
    assert a["funding"] == pytest.approx(b["funding"]) and a["net"] == pytest.approx(b["net"])
    # a long pays a positive rate: a book of only longs at +1e-4 per settlement loses it
    held = p.fr[ev["i"] + 2:ev["i"] + 14][:, ev["cols"]]
    assert a["funding"] == pytest.approx(-(held * ev["w"]).sum())


def test_the_units_check_passes_matching_units_and_fails_percent_units_a_flipped_sign_or_too_little_overlap():
    days = pd.date_range("2022-01-01", "2022-06-30", freq="D")
    daily = pd.Series(3e-4, index=days)
    early = settlements("2021-12-01", "2022-07-31")
    ok = sc.units_check([("A", early, None, daily)])
    assert ok["ok"] and ok["against"]["universe"]["share_within_tol"] == 1.0 and ok["against"]["universe"]["ratio_of_sums"] == 1.0
    assert not sc.units_check([("A", early * 100, None, daily)])["ok"]
    assert not sc.units_check([("A", -early, None, daily)])["ok"]
    assert not sc.units_check([("A", early, None, daily.iloc[:20])])["ok"]           # 20 coin-days: under UNITS_MIN_DAYS
    raw = settlements("2022-03-01", "2022-06-30")
    both = sc.units_check([("A", early, raw, daily)])
    assert both["ok"] and both["against"]["funding_raw"]["coin_days"] > 100
    assert not sc.units_check([("A", early, raw * 1.5, daily)])["ok"]                 # one source disagreeing is enough to fail


def test_the_run_uses_the_fallback_when_its_units_check_and_refuses_when_they_do_not(tmp_path):
    data, _ = with_fallback()
    r = sc.run(load=lambda which: data, reports=tmp_path, opened=tmp_path / "o.txt", draws=2)
    assert r["funding_units_check"]["development"]["ok"] and r["count"]["development"]["legs_using_bayes_v2_funding"] > 0
    assert r["count"]["development"]["legs_without_funding"] == 0 and "development" in r
    assert "bayes_v2.funding fallback" in (tmp_path / "shock_cross_count.txt").read_text()
    bad, _ = with_fallback(rate=1e-2)                                                # percent-like units: 100 times the day sums
    r = sc.run(load=lambda which: bad, reports=tmp_path, opened=tmp_path / "o.txt", draws=2)
    assert r["status"].startswith("refused") and "units" in r["status"] and "development" not in r


def test_the_development_cut_bounds_the_fallback_too():
    data, _ = with_fallback()
    data["early"] = lambda coin: settlements("2019-11-20", "2024-06-30")
    end = sc.dev_cut_hour()
    assert sc.cut(data, end)["early"]("C05").index.max() <= end
