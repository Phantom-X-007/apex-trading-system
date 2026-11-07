import json

import numpy as np
import pandas as pd
import pytest

from apex import hl_crowd as c
from apex.data import crowd as d


def _supply():
    idx = pd.date_range("2024-01-01", periods=500)
    return idx, pd.DataFrame({"A": 100.0 * np.exp(np.arange(500) * 0.001), "B": 100.0}, index=idx)


def test_past_signal_reads_nothing_ahead():
    idx, U = _supply()
    x = c.past_signal(U, idx, ["A", "B"])
    assert x["A"].iloc[200] == pytest.approx(-(np.exp(0.09) - 1.0))
    assert x["B"].iloc[200] == 0.0 and x["A"].iloc[:90].isna().all()
    U2 = U.copy()
    U2.iloc[201:, 0] *= 5.0                    # a change to the schedule after the day read
    assert c.past_signal(U2, idx, ["A"])["A"].iloc[200] == x["A"].iloc[200]


def test_turn_signal_is_minus_next_less_past():
    idx = pd.date_range("2024-01-01", periods=300)
    u = pd.Series(100.0, index=idx)
    u.iloc[150:] = 100.0 + (np.arange(150) + 1.0)     # flat up to day 149, then growing
    x = c.turn_signal(u.to_frame("A"), idx, ["A"])["A"]
    assert x.iloc[149] < 0                     # about to speed up, so it is short
    assert x.iloc[149] == pytest.approx(-((u.iloc[239] / u.iloc[149] - 1.0) - 0.0))


def test_age_signal_grows_and_breaks_ties_by_volume_known_the_day_before():
    idx = pd.date_range("2024-01-01", periods=60)
    P = pd.DataFrame({"OLD": 1.0, "OLD2": 1.0, "NEW": np.r_[np.full(40, np.nan), np.ones(20)]}, index=idx)
    Q = pd.DataFrame({"OLD": 5.0, "OLD2": 9.0, "NEW": 1.0}, index=idx)
    s = c.age_signal(P, Q)
    assert s["NEW"].iloc[:40].isna().all()
    assert s["OLD"].iloc[59] > s["NEW"].iloc[59]
    assert s["OLD2"].iloc[59] > s["OLD"].iloc[59]      # tied in age, the more liquid first
    Q2 = Q.copy()
    Q2.loc[idx[59], "OLD"] = 1e9                # today's volume is not known at today's rank
    pd.testing.assert_series_equal(c.age_signal(P, Q2).iloc[59], s.iloc[59], check_exact=True)


def test_high_signal_ignores_today_and_uses_a_year():
    idx = pd.date_range("2024-01-01", periods=500)
    p = pd.Series(100.0, index=idx)
    p.iloc[10] = 300.0
    x = c.high_signal(p.to_frame("A"))["A"]
    assert x.iloc[200] == pytest.approx(100.0 / 300.0)
    assert x.iloc[420] == pytest.approx(1.0)    # the high has rolled out of the year
    p2 = p.copy()
    p2.iloc[200] = 900.0
    assert c.high_signal(p2.to_frame("A"))["A"].iloc[200] == x.iloc[200]


def test_surge_signal_stops_the_day_before_and_names_binance_columns():
    idx = pd.date_range("2024-01-01", periods=200)
    v = pd.DataFrame({"BTC": 100.0}, index=idx)
    v.iloc[150:157] = 300.0
    s = c.surge_signal(v, idx, ["BTCUSDT", "ETHUSDT"])
    assert s["ETHUSDT"].isna().all()
    assert s["BTCUSDT"].iloc[157] == s["BTCUSDT"].iloc[157]
    assert s["BTCUSDT"].iloc[157] < -1.5        # short the surge, and it reads through day 156
    v2 = v.copy()
    v2.iloc[157] = 1e6
    assert c.surge_signal(v2, idx, ["BTCUSDT"])["BTCUSDT"].iloc[157] == s["BTCUSDT"].iloc[157]


def test_quiet_on_is_known_only_to_the_day_before():
    idx = pd.date_range("2024-01-01", periods=300)
    v = pd.Series(100.0 + np.arange(300.0), index=idx)
    v.iloc[250:] = 1.0
    on = c.quiet_on(v, idx)
    assert not on.iloc[:89].any()              # no median yet
    v2 = v.copy()
    v2.iloc[260] = 1e6
    assert c.quiet_on(v2, idx).iloc[260] == on.iloc[260]


def _cot():
    weeks = pd.date_range("2015-01-06", periods=200, freq="W-TUE")
    rng = np.random.default_rng(2)
    net = pd.DataFrame(rng.normal(size=(200, 6)), index=weeks, columns=list("ABCDEF"))
    days = pd.bdate_range("2015-01-01", "2019-01-01")
    C = pd.DataFrame(100.0 * np.exp(rng.normal(scale=0.01, size=(len(days), 6)).cumsum(axis=0)), index=days, columns=list("ABCDEF"))
    return net, C


def test_cot_signal_is_first_used_six_days_after_the_report():
    net, C = _cot()
    z = c.cot_signal(net, C.index, C.columns)
    report = net.index[100]
    monday = report + pd.Timedelta(days=6)
    friday = report + pd.Timedelta(days=3)
    net2 = net.copy()
    net2.loc[report:, "A"] += 50.0
    z2 = c.cot_signal(net2, C.index, C.columns)
    assert z["A"].loc[friday] == z2["A"].loc[friday]    # not known on Friday's close here
    assert z["A"].loc[monday] != z2["A"].loc[monday]


def test_cot_signal_measures_against_earlier_weeks_only():
    net, C = _cot()
    z = c.cot_signal(net, C.index, C.columns)
    i = 150
    window = net["A"].iloc[i - 156 if i >= 156 else 0:i]
    want = (net["A"].iloc[i] - window.mean()) / window.std()
    assert z["A"].loc[net.index[i] + pd.Timedelta(days=6)] == pytest.approx(want)
    assert z["A"].loc[:net.index[50]].isna().all()


def test_cot_signal_goes_blank_when_reports_stop():
    net, C = _cot()
    z = c.cot_signal(net.iloc[:150], C.index, C.columns)
    assert z["A"].iloc[-1] != z["A"].iloc[-1]


def test_cot_weights_are_balanced_with_gross_one_and_change_only_on_a_report():
    net, C = _cot()
    z = c.cot_signal(net, C.index, C.columns)
    w = c.cot_weights(z, C)
    on = w.loc[w.abs().sum(axis=1) > 0]
    assert ((on.abs().sum(axis=1) - 1.0).abs() < 1e-9).all()
    assert (on.gt(0).sum(axis=1) == on.lt(0).sum(axis=1)).all()
    changed = w.diff().abs().sum(axis=1) > 0
    assert not changed[~c.cot_days(z)].any()


def test_cot_weights_are_flat_with_too_few_markets():
    net, C = _cot()
    z = c.cot_signal(net, C.index, C.columns)
    z[["D", "E", "F"]] = np.nan
    assert c.cot_weights(z, C).abs().sum().sum() == 0.0


def test_cot_net_charges_funding_on_longs_only_and_cost_each_side():
    idx = pd.date_range("2024-01-01", periods=4)
    C = pd.DataFrame({"A": 100.0, "B": 100.0}, index=idx)
    long_only = pd.DataFrame({"A": [1.0, 1.0, 1.0, 1.0], "B": 0.0}, index=idx)
    short_only = pd.DataFrame({"A": 0.0, "B": [-1.0, -1.0, -1.0, -1.0]}, index=idx)
    x, y = c.cot_net(long_only, C), c.cot_net(short_only, C)
    assert x.iloc[0] == pytest.approx(-10e-4)
    assert x.iloc[1] == pytest.approx(-0.10 / 365)
    assert y.iloc[1] == 0.0
    assert c.cot_net(long_only, C, 2.0).iloc[1] == pytest.approx(-0.20 / 365)


def test_cot_noise_arrives_on_the_same_days_for_the_same_markets():
    net, C = _cot()
    z = c.cot_signal(net, C.index, C.columns)
    n = c.cot_noise(z, np.random.default_rng(1))
    assert (n.notna() == z.notna()).all().all()
    x = n.ffill().fillna(-9.0)
    assert not x.ne(x.shift(1)).any(axis=1)[~c.cot_days(z)].iloc[1:].any()


def test_etf_panel_keeps_each_name_from_its_own_start(tmp_path):
    pd.DataFrame({"time": ["2020-01-01", "2020-01-02"], "close": [1.0, 2.0]}).to_csv(tmp_path / "A_D1.csv", index=False)
    pd.DataFrame({"time": ["2020-01-02"], "close": [5.0]}).to_csv(tmp_path / "B_D1.csv", index=False)
    x = c.etf_panel(("A", "B"), str(tmp_path))
    assert len(x) == 2 and np.isnan(x["B"].iloc[0]) and x["A"].iloc[0] == 1.0


def test_cot_rows_take_net_over_open_interest_and_skip_empty():
    r = [{"report_date_as_yyyy_mm_dd": "2020-01-07T00:00:00.000", "cftc_contract_market_code": "X", "noncomm_positions_long_all": "60", "noncomm_positions_short_all": "20", "open_interest_all": "200"},
         {"report_date_as_yyyy_mm_dd": "2020-01-14T00:00:00.000", "cftc_contract_market_code": "X", "noncomm_positions_long_all": "60", "noncomm_positions_short_all": "20", "open_interest_all": "0"}]
    x = d.cot_rows(r)
    assert len(x) == 1 and x["net"].iloc[0] == pytest.approx(0.2) and x["date"].iloc[0] == pd.Timestamp("2020-01-07")


def test_wiki_series_reads_dates():
    b = json.dumps({"items": [{"timestamp": "2024010200", "views": 7}, {"timestamp": "2024010100", "views": 5}]}).encode()
    x = d.wiki_series(b)
    assert x.iloc[0] == 5.0 and x.index[1] == pd.Timestamp("2024-01-02")


def test_a_renamed_article_adds_its_titles(monkeypatch, tmp_path):
    bodies = {"Old": [{"timestamp": "2024010100", "views": 5}], "New": [{"timestamp": "2024010100", "views": 2}, {"timestamp": "2024010200", "views": 9}]}

    def fake(url, timeout=30.0):
        for k, v in bodies.items():
            if f"/{k}/" in url:
                return json.dumps({"items": v}).encode()
        raise ValueError("no such page")

    saved = {}
    monkeypatch.setattr(d, "_get", fake)
    monkeypatch.setattr(d, "_put", lambda x, p: saved.update(x=x))
    monkeypatch.setattr(d, "ARTICLES", {"AAA": ("Old", "New"), "BBB": ("Gone",)})
    x = d.download_wiki(pause=0.0)
    assert list(x.columns) == ["AAA"]
    assert x["AAA"].iloc[0] == 7.0 and x["AAA"].iloc[1] == 9.0


def test_cot_weights_give_the_wilder_market_less():
    days = pd.bdate_range("2020-01-01", periods=200)
    rng = np.random.default_rng(3)
    scale = np.array([0.005, 0.02, 0.01, 0.01, 0.01, 0.01])
    C = pd.DataFrame(100.0 * np.exp((rng.normal(size=(200, 6)) * scale).cumsum(axis=0)), index=days, columns=list("ABCDEF"))
    z = pd.DataFrame({"A": 2.0, "B": 1.0, "C": 0.0, "D": -0.1, "E": -1.0, "F": -2.0}, index=days)     # A and B long, E and F short
    z.iloc[150:] += 0.001                           # a new report on this day, when volatility is known
    w = c.cot_weights(z, C).iloc[150]
    assert w["A"] > w["B"] > 0                      # the same side, four times the volatility, less of it
    assert w["A"] / w["B"] == pytest.approx(C["B"].pct_change().iloc[91:151].std() / C["A"].pct_change().iloc[91:151].std(), rel=0.01)
