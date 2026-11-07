import json

import numpy as np
import pandas as pd
import pytest

from apex import hl_events as e
from apex import hl_more as more
from apex.data import events as ev


def stocks(n=300, seed=1):
    idx = pd.bdate_range("2020-01-01", periods=n)
    rng = np.random.default_rng(seed)
    C = pd.DataFrame({c: 100 * np.exp(np.cumsum(rng.normal(0, .02, n))) for c in ("AAA", "BBB", "CCC")}, index=idx)
    U = pd.DataFrame(1e9, index=idx, columns=C.columns)
    spy = pd.Series(100 * np.exp(np.cumsum(rng.normal(0, .01, n))), index=idx)
    return C, U, spy


def rows(*r):
    return pd.DataFrame(r, columns=["date", "symbol", "surprise"])


# ---- the calendars
def test_parse_historical_reads_short_month_names_and_leaves_out_what_was_not_scheduled():
    html = "<h5>Jan/Feb 31-1 Meeting - 2017</h5><h5>March 14-15 Meeting - 2017</h5><h5>Oct/Nov 31-1 Meeting - 2017</h5><h5>January 16 Conference Call - 2017</h5><h5>March 2 (unscheduled) Meeting - 2017</h5><h5>March 17-18 (cancelled) Meeting - 2017</h5><h5>March 19 (notation vote) - 2017</h5>"
    assert ev.parse_historical(html, 2017) == [pd.Timestamp("2017-02-01"), pd.Timestamp("2017-03-15"), pd.Timestamp("2017-11-01")]


def test_parse_calendar_reads_years_short_months_and_asterisks():
    row = '<div class="row fomc-meeting" "><div class="fomc-meeting__month col"><strong>{}</strong></div><div class="fomc-meeting__date col">{}</div></div>'
    html = "2023 FOMC Meetings" + row.format("Jan/Feb", "31-1") + row.format("March", "21-22*") + "2022 FOMC Meetings" + row.format("June", "14-15*") + row.format("October", "5 (notation vote)")
    assert ev.parse_calendar(html) == [pd.Timestamp("2023-02-01"), pd.Timestamp("2023-03-22"), pd.Timestamp("2022-06-15")]


def test_same_company_needs_a_close_price():
    idx = pd.date_range("2026-01-01", periods=30)
    a = pd.Series(100.0, index=idx)
    assert ev.same_company(a * 1.01, a) and not ev.same_company(a * 1.5, a)
    assert not ev.same_company(a.iloc[:3], a)


def test_earnings_day_reads_numbers():
    body = json.dumps({"data": {"rows": [{"symbol": "DIS", "surprise": "3.27", "eps": "$1.58", "epsForecast": "($1.53)", "time": "time-not-supplied", "noOfEsts": "9"}, {"symbol": "X", "surprise": "N/A", "eps": "N/A"}]}})
    d = ev.earnings_day(pd.Timestamp("2017-08-08"), lambda u: body)
    assert d.iloc[0][["surprise", "eps", "forecast", "ests"]].tolist() == [3.27, 1.58, -1.53, 9.0]
    assert np.isnan(d.iloc[1]["surprise"])
    assert len(ev.earnings_day(pd.Timestamp("2017-08-06"), lambda u: json.dumps({"data": {"rows": None}}))) == 0


# ---- earnings
def test_premium_holds_from_three_sessions_before_to_the_session_after():
    C, U, _ = stocks()
    t = C.index[100]
    w = e.premium_weights(rows((t, "AAA", 1.0)), C, U)["AAA"]
    earn = w.shift(1).fillna(0.0)                  # what each session earns
    assert list(earn.iloc[97:103] != 0) == [False, True, True, True, True, False]
    assert (earn != 0).sum() == 4
    assert w.iloc[100 - e.PRE_DAYS] == e.STOCK_WEIGHT and w.iloc[100 - e.PRE_DAYS - 1] == 0


def test_premium_needs_liquidity_known_at_entry_and_a_listed_name():
    C, U, _ = stocks()
    t = C.index[100]
    U2 = U.copy()
    U2["AAA"] = 1.0
    assert e.premium_weights(rows((t, "AAA", 1.0)), C, U2)["AAA"].sum() == 0
    assert e.premium_weights(rows((t, "ZZZ", 1.0)), C, U).sum().sum() == 0
    U3 = U.copy()
    U3.iloc[100 - e.PRE_DAYS:, 0] = 1.0            # only volume after the entry is low
    assert e.premium_weights(rows((t, "AAA", 1.0)), C, U3)["AAA"].sum() > 0


def test_pead_needs_the_surprise_and_the_price_to_agree_and_enters_after_the_reaction():
    C, U, _ = stocks()
    i = 100
    t = C.index[i]
    C.iloc[i + 1, 0] = C.iloc[i - 1, 0] * 1.05
    C.iloc[i + 1, 1] = C.iloc[i - 1, 1] * 0.95
    C.iloc[i + 1, 2] = C.iloc[i - 1, 2] * 1.05
    x = e.pead_events(rows((t, "AAA", 6.0), (t, "BBB", -6.0), (t, "CCC", -6.0)), C, U)
    assert x.to_dict("records") == [{"symbol": "AAA", "at": i + 1, "side": 1.0}, {"symbol": "BBB", "at": i + 1, "side": -1.0}]
    assert len(e.pead_events(rows((t, "AAA", 4.9)), C, U)) == 0
    assert len(e.pead_events(rows((t, "AAA", float("nan"))), C, U)) == 0


def test_pead_weights_hold_twenty_sessions_and_a_later_event_replaces():
    C, U, _ = stocks()
    x = pd.DataFrame([("AAA", 100, 1.0), ("AAA", 110, -1.0)], columns=["symbol", "at", "side"])
    w = e.pead_weights(x, C)["AAA"]
    assert w.iloc[99] == 0 and w.iloc[100] == e.STOCK_WEIGHT and w.iloc[109] == e.STOCK_WEIGHT
    assert w.iloc[110] == -e.STOCK_WEIGHT and w.iloc[129] == -e.STOCK_WEIGHT and w.iloc[130] == 0


def test_pead_control_keeps_dates_and_changes_sides():
    C, U, _ = stocks()
    x = pd.DataFrame([("AAA", i, 1.0) for i in range(30, 280, 25)], columns=["symbol", "at", "side"])
    r = e.pead_weights(x, C, np.random.default_rng(1))["AAA"]
    plain = e.pead_weights(x, C)["AAA"]
    assert ((r != 0) == (plain != 0)).all() and (r < 0).any() and (r > 0).any()


def test_hedged_caps_gross_and_removes_beta():
    C, U, _ = stocks()
    w = pd.DataFrame(0.0, index=C.index, columns=C.columns)
    w.iloc[100] = [0.6, 0.6, 0.0]
    beta = pd.DataFrame(2.0, index=C.index, columns=C.columns)
    h = e.hedged(w, beta, 1.0)
    assert h.iloc[100][["AAA", "BBB"]].sum() == pytest.approx(1.0)
    assert h["SPY"].iloc[100] == pytest.approx(-2.0)
    assert h["SPY"].iloc[99] == 0


def test_stock_beta_ignores_the_days_move():
    C, U, spy = stocks()
    b = e.stock_beta(C, spy)
    C2 = C.copy()
    C2.iloc[200:, 0] *= 1.3
    assert e.stock_beta(C2, spy)["AAA"].iloc[200] == pytest.approx(b["AAA"].iloc[200])


def test_stock_book_earns_after_entry_pays_both_sides_and_funds_longs_only():
    idx = pd.bdate_range("2021-01-04", periods=5)
    C = pd.DataFrame({"AAA": [100.0, 100.0, 110.0, 110.0, 110.0]}, index=idx)
    spy = pd.Series(100.0, index=idx)
    w = pd.DataFrame({"AAA": [0.0, 1.0, 1.0, 0.0, 0.0], "SPY": 0.0}, index=idx)
    r, n = e.stock_book(w, C, spy)
    side = e.ETF_SIDE_BP * 1e-4
    day = e.ETF_FUNDING / 365
    assert n == 2
    assert r.iloc[1] == pytest.approx(-side)
    assert r.iloc[2] == pytest.approx(0.10 - day)
    assert r.iloc[3] == pytest.approx(-day - side)
    s = pd.DataFrame({"AAA": [0.0, -1.0, -1.0, 0.0, 0.0], "SPY": 0.0}, index=idx)
    assert e.stock_book(s, C, spy)[0].iloc[2] == pytest.approx(-0.10)
    assert e.stock_book(w, C, spy, 0, 2.0)[0].iloc[3] == pytest.approx(2 * (-day - side))
    assert e.stock_book(w, C, spy, 1)[0].iloc[2] < 0   # a session late misses the rise


# ---- index timing
def test_fomc_earns_the_decision_day_only():
    C = pd.DataFrame({"SPY": 100.0, "QQQ": 100.0}, index=pd.bdate_range("2021-01-04", periods=10))
    d = pd.DatetimeIndex([C.index[5]])
    w = e.fomc_weights(d, C)
    assert w["SPY"].shift(1).fillna(0).tolist() == [0, 0, 0, 0, 0, .5, 0, 0, 0, 0]
    assert e.fomc_weights(d, C, 1)["QQQ"].shift(1).fillna(0).tolist() == [0, 0, 0, 0, 0, 0, .5, 0, 0, 0]


def test_vrp_signal_uses_percent_and_a_median_ending_the_day_before():
    idx = pd.bdate_range("2019-01-01", periods=400)
    rng = np.random.default_rng(3)
    spy = pd.Series(100 * np.exp(np.cumsum(rng.normal(0, .01, 400))), index=idx)
    rv = np.log(spy).diff().rolling(21).std() * np.sqrt(252) * 100
    assert 5 < rv.iloc[-1] < 40
    base = pd.Series(np.where(np.arange(400) % 2 == 0, 10.0, 12.0), index=idx) + rv.fillna(0)
    base.iloc[300] = 11.5 + rv.iloc[300]           # median before is 11. With today in it, it would be 11.5
    s = e.vrp_signal(base, spy)
    assert s.iloc[300]
    assert not s.iloc[:100].any()
    v2 = base.copy()
    v2.iloc[301:] += 100
    assert e.vrp_signal(v2, spy).iloc[300] == s.iloc[300]


def test_curve_and_credit_signals():
    v = pd.DataFrame({"vix": [10.0, 9.0, 20.0], "vix3m": [10.0, 10.1, 15.0]})
    assert e.curve_signal(v).tolist() == [False, True, False]
    idx = pd.bdate_range("2021-01-01", periods=40)
    hyg = pd.Series(np.linspace(100, 120, 40), index=idx)
    ief = pd.Series(100.0, index=idx)
    c = e.credit_signal(hyg, ief)
    assert not c.iloc[e.CREDIT_DAYS - 1] and c.iloc[e.CREDIT_DAYS]
    assert not e.credit_signal(ief, hyg).iloc[30]


def test_crypto_weights_carry_friday_over_the_weekend_and_late():
    idx = pd.date_range("2024-01-01", periods=14)          # a Monday
    P = pd.DataFrame(1.0, index=idx, columns=[more.BTC, more.ETH, "C"])
    on = pd.Series([True] * 5, index=pd.bdate_range("2024-01-01", periods=5))
    w = e.crypto_weights(on, P)
    assert w.loc["2024-01-06", more.BTC] == 0.5 and w.loc["2024-01-07", more.ETH] == 0.5 and w["C"].sum() == 0
    assert e.crypto_weights(on, P, 1).loc["2024-01-01", more.BTC] == 0
    off = pd.Series([False] * 5, index=on.index)
    assert e.crypto_weights(off, P).sum().sum() == 0


# ---- the carry core
def core(n=300, coins=60):
    idx = pd.date_range("2024-01-01", periods=n)
    rng = np.random.default_rng(2)
    cols = [f"C{i}" for i in range(coins)]
    V = pd.DataFrame(np.tile(np.arange(coins, 0, -1) * 1e7, (n, 1)), index=idx, columns=cols)
    F7 = pd.DataFrame(rng.normal(0.001, 0.002, (n, coins)), index=idx, columns=cols)
    return F7, V


def test_carry_spread_is_shorts_over_longs_at_the_time():
    F7, V = core()
    s = e.carry_spread(-F7, F7, V)
    assert (s.dropna() > 0).all()
    F2 = F7.copy()
    F2.iloc[200:] *= 10
    pd.testing.assert_series_equal(e.carry_spread(-F2, F2, V).iloc[:200], s.iloc[:200])


def test_spread_scale_limits_and_sees_only_earlier_days():
    idx = pd.date_range("2024-01-01", periods=300)
    s = pd.Series(1.0, index=idx)
    assert e.spread_scale(s).iloc[:60].eq(1.0).all()
    s2 = s.copy()
    s2.iloc[200] = 1.2
    assert e.spread_scale(s2).iloc[200] == pytest.approx(1.2)    # its own value is not in the median
    s2.iloc[200] = 100.0
    assert e.spread_scale(s2).iloc[200] == e.SCALE_HIGH
    s2.iloc[200] = 0.01
    assert e.spread_scale(s2).iloc[200] == e.SCALE_LOW


def test_tight_signal_keeps_only_the_extremes_of_the_list():
    F7, V = core()
    t = e.tight_signal(-F7, V).iloc[100]
    assert t.notna().sum() == 2 * e.TIGHT_K
    s = (-F7).iloc[100].where(pd.Series(np.arange(60) < 50, index=F7.columns))
    assert set(t.dropna().index) == set(s.nlargest(e.TIGHT_K).index) | set(s.nsmallest(e.TIGHT_K).index)


def test_hl_weights_take_a_wider_list():
    from tests.test_hl_angles import noise, venue
    D = venue(300, 120)
    w50 = e.hl_weights(noise(D), D, top=50)
    w100 = e.hl_weights(noise(D), D, top=100)
    assert (w50.iloc[200] != 0).sum() < (w100.iloc[200] != 0).sum()


def test_premium_liquidity_ends_the_day_before_entry():
    C, U, _ = stocks()
    k = 100 - e.PRE_DAYS
    low, high = e.MIN_USD * 0.8, e.MIN_USD * 1.4
    v = [low if j % 2 == 0 else high for j in range(len(C))]
    U["AAA"] = v
    U.iloc[k - 30, 0], U.iloc[k - 29, 0], U.iloc[k, 0] = low, low, high
    window = U["AAA"].iloc[k - 30:k]
    assert window.median() < e.MIN_USD <= U["AAA"].iloc[k - 29:k + 1].median()    # today would tip it
    assert e.premium_weights(rows((C.index[100], "AAA", 1.0)), C, U)["AAA"].sum() == 0


def test_pead_long_needs_the_price_to_agree_too():
    C, U, _ = stocks()
    i = 100
    C.iloc[i + 1, 0] = C.iloc[i - 1, 0] * 0.95
    assert len(e.pead_events(rows((C.index[i], "AAA", 6.0)), C, U)) == 0


def test_spread_median_ends_the_day_before():
    idx = pd.date_range("2024-01-01", periods=151)
    s = pd.Series(np.where(np.arange(151) % 2 == 0, 1.0, 2.0), index=idx)
    s.iloc[150] = 2.0                              # 150 earlier readings, half each, median 1.5. With today it would be 2
    assert e.spread_scale(s).iloc[150] == pytest.approx(2.0 / 1.5)
