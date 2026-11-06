"""Clusters 62 to 65 on made-up prices, where the right answer can be worked out by hand."""
import numpy as np
import pandas as pd
import pytest

from apex import hl_xyz as x

SUNDAY = pd.Timestamp("2026-03-15")
HOUR = pd.Timedelta(hours=1)


def world(coins=("xyz:AAA", "xyz:BBB"), days=80, end="2026-03-20", usd=5e7, growth=True, px=100.0):
    idx = pd.date_range(end=end, periods=days, freq="D")
    P = pd.DataFrame(px, index=idx, columns=list(coins))
    rng = np.random.default_rng(1)
    P = P * np.exp(pd.DataFrame(rng.normal(0, 0.001, P.shape), index=idx, columns=list(coins)).cumsum())
    h4_idx = pd.date_range(idx[0], idx[-1] + 20 * HOUR, freq="4h")
    C = pd.DataFrame(px, index=h4_idx, columns=list(coins))
    H = pd.DataFrame(0.0, index=pd.date_range(idx[0], idx[-1] + 23 * HOUR, freq="h"), columns=list(coins))
    return {"P": P, "Q": pd.DataFrame(usd, index=idx, columns=list(coins)), "HI": P * 1.001, "LO": P * 0.999, "H4": C, "H": H,
            "F": pd.DataFrame(0.0, index=idx, columns=list(coins)), "growth": pd.Series({c: growth for c in coins})}


def weekend(d, coin, fri=100.0, entry=100.0, exit_=100.0, stale=None):
    c = d["H4"]
    c.loc[SUNDAY - 28 * HOUR:SUNDAY + 12 * HOUR, coin] = fri
    if stale is not None:
        c.loc[SUNDAY + 12 * HOUR, coin] = stale
    c.loc[SUNDAY + 16 * HOUR, coin] = entry
    c.loc[SUNDAY + 20 * HOUR:, coin] = entry
    c.loc[SUNDAY + 24 * HOUR:, coin] = exit_


# Slippage is 1 bp in the top ten. Fee 0.9 bp each side, and the Sunday side pays twice the slippage.
COST = (0.9 * 2 + 1.0 * 3) * 1e-4


def test_the_fade_goes_against_the_weekend_move_and_pays_its_costs():
    d = world(("xyz:AAA",))
    weekend(d, "xyz:AAA", fri=100.0, entry=103.0, exit_=101.0)
    r, n = x.weekend_fade(d)
    assert r.loc[SUNDAY + pd.Timedelta(days=1)] == pytest.approx(-(101.0 / 103.0 - 1) - COST)
    assert n == 2


def test_a_move_below_the_threshold_is_not_traded():
    d = world(("xyz:AAA",))
    weekend(d, "xyz:AAA", fri=100.0, entry=100.5, exit_=90.0)
    assert x.weekend_fade(d)[1] == 0


def test_the_exit_price_cannot_decide_the_signal():
    a, b = world(("xyz:AAA",)), world(("xyz:AAA",))
    weekend(a, "xyz:AAA", fri=100.0, entry=103.0, exit_=103.0)
    weekend(b, "xyz:AAA", fri=100.0, entry=103.0, exit_=90.0)
    assert x.weekend_fade(a)[1] == x.weekend_fade(b)[1] == 2
    assert x.weekend_fade(b)[0].loc[SUNDAY + pd.Timedelta(days=1)] > 0            # short, so a fall earns


def test_the_stale_signal_ignores_the_last_bar_before_entry():
    d = world(("xyz:AAA",))
    weekend(d, "xyz:AAA", fri=100.0, entry=103.0, exit_=101.0, stale=100.0)
    assert x.weekend_fade(d)[1] == 2 and x.weekend_fade(d, stale_info=True)[1] == 0


def test_a_market_too_thin_on_friday_is_left_out_and_other_dexes_are_not_counted():
    d = world(("xyz:AAA",), usd=1e5)
    weekend(d, "xyz:AAA", fri=100.0, entry=103.0, exit_=101.0)
    assert x.weekend_fade(d)[1] == 0
    d = world(("io:AAA",))
    weekend(d, "io:AAA", fri=100.0, entry=103.0, exit_=101.0)
    d["H4"]["xyz:ZZZ"] = np.nan
    assert x.weekend_fade(d)[1] == 0


def test_funding_held_through_the_reopen_is_charged_from_the_side_held():
    d = world(("xyz:AAA",))
    weekend(d, "xyz:AAA", fri=100.0, entry=103.0, exit_=103.0)
    d["H"].loc[SUNDAY + 21 * HOUR, "xyz:AAA"] = 0.001                               # inside the holding period, longs pay, and this book is short
    d["H"].loc[SUNDAY + 20 * HOUR, "xyz:AAA"] = 0.5                                 # paid at the moment of entry, before the position counts
    d["H"].loc[SUNDAY + 29 * HOUR, "xyz:AAA"] = 0.5                                 # after the exit
    assert x.weekend_fade(d)[0].loc[SUNDAY + pd.Timedelta(days=1)] == pytest.approx(0.001 - COST)


def test_standard_fees_and_double_cost_cost_what_they_should():
    d = world(("xyz:AAA",))
    weekend(d, "xyz:AAA", fri=100.0, entry=103.0, exit_=103.0)
    day = SUNDAY + pd.Timedelta(days=1)
    assert x.weekend_fade(d, standard_fee=True)[0].loc[day] == pytest.approx(-(9.0 * 2 + 3.0) * 1e-4)
    assert x.weekend_fade(d, cost_mult=2.0)[0].loc[day] == pytest.approx(-2 * COST)


def test_a_market_outside_growth_mode_always_pays_the_standard_rate():
    d = world(("xyz:AAA",), growth=False)
    weekend(d, "xyz:AAA", fri=100.0, entry=103.0, exit_=103.0)
    assert x.weekend_fade(d)[0].loc[SUNDAY + pd.Timedelta(days=1)] == pytest.approx(-(9.0 * 2 + 3.0) * 1e-4)


def test_overnight_holds_from_the_evening_bar_to_the_morning_bar():
    d = world(("xyz:XYZ100",))
    tue = pd.Timestamp("2026-03-17")
    wed = tue + pd.Timedelta(days=1)
    d["H4"].loc[tue + 16 * HOUR, "xyz:XYZ100"] = 100.0                             # 20:00 Tuesday
    d["H4"].loc[wed + 8 * HOUR, "xyz:XYZ100"] = 102.0                              # 12:00 Wednesday
    assert x.overnight(d)[0].loc[wed] == pytest.approx(0.02 - (0.9 + 1.0) * 2e-4)


def test_overnight_does_not_hold_over_a_weekend():
    d = world(("xyz:XYZ100",))
    fri = pd.Timestamp("2026-03-13")
    d["H4"].loc[fri + 16 * HOUR:, "xyz:XYZ100"] = 150.0
    r = x.overnight(d)[0]
    assert fri + pd.Timedelta(days=1) not in r.index or r.loc[fri + pd.Timedelta(days=1)] == 0.0
    assert r.loc[fri] > -0.01


def test_the_carry_book_is_short_high_funding_long_low_and_equal_sided():
    coins = [f"xyz:C{i:02d}" for i in range(18)]
    d = world(coins)
    for i, c in enumerate(coins):
        d["F"][c] = i * 1e-4
    w = x.carry_weights(d).iloc[-2]                                                 # the last row closes everything, as no later price exists
    assert (w[coins[:6]] > 0).all() and (w[coins[-6:]] < 0).all() and (w[coins[6:12]] == 0).all()
    assert w.abs().sum() == pytest.approx(1.0)


def test_the_carry_book_trades_only_on_mondays_and_a_day_late_is_later():
    coins = [f"xyz:C{i:02d}" for i in range(18)]
    d = world(coins)
    for i, c in enumerate(coins):
        d["F"][c] = i * 1e-4
    w = x.carry_weights(d).iloc[:-1]
    changed = w.diff().abs().sum(axis=1)
    trading = changed[changed > 1e-12].index
    assert len(trading) and all(t.dayofweek == 0 for t in trading)
    late = x.carry_weights(d, delay=1)
    first, first_late = w.abs().sum(axis=1).gt(0).idxmax(), late.abs().sum(axis=1).gt(0).idxmax()
    assert first_late == first + pd.Timedelta(days=1)


def test_too_few_names_means_no_carry_book():
    coins = [f"xyz:C{i:02d}" for i in range(14)]
    d = world(coins)
    for i, c in enumerate(coins):
        d["F"][c] = i * 1e-4
    assert x.carry_weights(d).abs().sum().sum() == 0


def test_pairs_find_one_underlying_on_two_dexes():
    assert set(x.pairs_of(["xyz:NVDA", "io:NVDA", "para:NVDA", "xyz:TSLA"])) == {("xyz:NVDA", "io:NVDA"), ("xyz:NVDA", "para:NVDA"), ("io:NVDA", "para:NVDA")}


def gap_world(fund_gap_year=0.30):
    d = world(("xyz:AAA", "io:AAA"), days=120)
    d["P"]["io:AAA"] = d["P"]["xyz:AAA"]
    d["HI"], d["LO"] = d["P"] * 1.001, d["P"] * 0.999
    d["F"]["xyz:AAA"] = fund_gap_year / 365
    d["growth"] = pd.Series({"xyz:AAA": True, "io:AAA": True})
    return d


def test_the_gap_trade_shorts_the_payer_and_collects():
    d = gap_world()
    r, n = x.dex_gap(d)
    assert n >= 2 and len(r)
    size = 1 / x.GAP_PAIRS / x.GAP_CAPITAL
    assert r.iloc[-1] == pytest.approx(size * 0.30 / 365)                          # identical prices, so the day's return is funding alone


def test_a_small_gap_is_not_entered():
    assert x.dex_gap(gap_world(0.10))[1] == 0


def test_different_prices_mean_different_underlyings():
    d = gap_world()
    d["P"]["io:AAA"] = d["P"]["xyz:AAA"] * 1.05
    assert x.dex_gap(d)[1] == 0


def test_a_leg_moving_past_its_margin_is_charged():
    d = gap_world()
    calm = x.dex_gap(d)[0]
    day = d["P"].index[-5]
    d["HI"].loc[day, "xyz:AAA"] = d["P"].loc[day, "xyz:AAA"] * 2                   # the short leg's high, with the close unmoved
    hit = x.dex_gap(d)[0]
    assert calm.loc[day] - hit.loc[day] == pytest.approx(x.GAP_LIQ_LOSS / x.GAP_PAIRS)


def test_the_bars_hold_as_registered():
    assert x.passes_dev(0.8, 0.1, 0.1, 0.0) and not x.passes_dev(0.75, 0.1, 0.1, 0.0)
    assert not x.passes_dev(0.8, -0.1, 0.1, 0.0) and not x.passes_dev(0.8, 0.1, -0.1, 0.0) and not x.passes_dev(0.8, 0.1, 0.1, 0.1)
    assert not x.passes_overnight_dev(0.8, 0.1, 0.1, 0.9) and x.passes_overnight_dev(0.8, 0.1, 0.1, 0.5)
    assert x.survives(0.6, 0.1, 0.1) and not x.survives(0.5, 0.1, 0.1)


def test_the_periods_do_not_overlap():
    r = pd.Series(1.0, index=pd.date_range("2026-06-01", "2026-07-31"))
    a, b = x._slice(r, False), x._slice(r, True)
    assert a.index.max() < b.index.min() and a.index.max() == pd.Timestamp(x.DEV_END) and b.index.min() == pd.Timestamp(x.HOLD_START)


def test_the_legs_are_the_positions_the_book_takes():
    d = world(("xyz:AAA", "xyz:BBB"))
    weekend(d, "xyz:AAA", fri=100.0, entry=103.0, exit_=101.0)
    weekend(d, "xyz:BBB", fri=100.0, entry=98.0, exit_=99.0)
    legs = x.fade_legs(d, SUNDAY)
    gross = legs.loc["xyz:AAA", "w"] * (-1) * (101.0 / 103.0 - 1) + legs.loc["xyz:BBB", "w"] * (99.0 / 98.0 - 1)
    assert legs.loc["xyz:AAA", "side"] == -1 and legs.loc["xyz:BBB", "side"] == 1
    assert x.weekend_fade(d)[0].loc[SUNDAY + pd.Timedelta(days=1)] == pytest.approx(gross - COST)


def book_rows(ms, coin, bid, ask, sz=10.0):
    return [{"time": ms, "coin": coin, "side": "B", "level": 0, "px": bid, "sz": sz}, {"time": ms, "coin": coin, "side": "A", "level": 0, "px": ask, "sz": sz}]


def test_real_cost_walks_the_side_each_leg_crosses_and_never_reads_thin_as_cheap():
    t = pd.Timestamp("2026-11-08 20:00")
    ms = int(t.timestamp() * 1000)
    early = book_rows(ms - 60_000, "xyz:AAA", 1.0, 900.0)                          # before the entry time, so it must not count
    book = pd.DataFrame(early + book_rows(ms + 1000, "xyz:AAA", 99.0, 101.0) + book_rows(ms + 1000, "xyz:THIN", 99.0, 101.0, sz=0.01))
    legs = pd.DataFrame({"side": [1.0, -1.0, 1.0], "w": [0.5, 0.25, 0.25], "slip": [1.0, 1.0, 8.0]}, index=["xyz:AAA", "xyz:THIN", "xyz:NONE"])
    r = x.reopen_costs(legs, book, book, t, t, 100.0)
    assert r["legs"] == 3 and r["measured"] == 1 and r["weight_measured"] == pytest.approx(0.5)
    # Buying crosses to 101 and selling back crosses to 99, each 100 bp over the mid of 100
    assert r["real_bp"] == pytest.approx(200.0) and r["assumed_bp"] == pytest.approx(3.0)


def test_the_crowd_book_is_the_opposite_side_and_pays_its_own_costs():
    coins = [f"xyz:C{i:02d}" for i in range(18)]
    d = world(coins)
    for i, c in enumerate(coins):
        d["F"][c] = i * 1e-4
    a, b = x.carry_weights(d), x.carry_weights(d, flip=True)
    assert np.allclose(a.to_numpy(), -b.to_numpy())
    plain, crowd = x.carry(d)[0], x.carry(d, flip=True)[0]
    d0 = dict(d)
    gross_plain = x.carry(d, cost_mult=0.0)[0]
    assert (plain <= gross_plain + 1e-15).all() and (crowd <= x.carry(d, cost_mult=0.0, flip=True)[0] + 1e-15).all()
    assert np.allclose(x.carry(d, cost_mult=0.0, flip=True)[0].to_numpy(), -gross_plain.to_numpy())


def test_the_combined_book_is_three_quarters_core_plus_the_fade_at_its_exposure():
    days = pd.date_range("2026-11-07", periods=4, freq="D")
    core = pd.Series(0.01, index=days)
    fade = pd.Series([0.02], index=[days[2]])
    r = x.combine(core, fade, 0.5)
    assert r.tolist() == pytest.approx([0.0075, 0.0075, 0.0075 + 0.01, 0.0075])


def test_the_levels_hold_as_registered():
    assert x.CORE_SHARE == 0.75 and dict(x.FADE_LEVELS) == {"multi_fade_25": 0.25, "multi_fade_50": 0.5, "multi_fade_100": 1.0}


TUE = pd.Timestamp("2026-03-17")


def night(d, coin, noon=100.0, late=100.0, evening=100.0, morning=100.0):
    c = d["H4"]
    c.loc[TUE + 8 * HOUR, coin], c.loc[TUE + 12 * HOUR, coin], c.loc[TUE + 16 * HOUR, coin], c.loc[TUE + 24 * HOUR, coin] = noon, late, evening, morning


def test_the_night_fade_goes_against_the_closed_hours_move_and_pays_its_costs():
    d = world(("xyz:SKHX",))
    night(d, "xyz:SKHX", noon=100.0, late=102.0, evening=103.0, morning=101.0)
    r, n = x.night_fade(d)
    assert r.loc[TUE + pd.Timedelta(days=1)] == pytest.approx(-(101.0 / 103.0 - 1) - COST) and n == 2


def test_japan_counts_its_move_from_its_own_later_close():
    d = world(("xyz:KIOXIA",))
    night(d, "xyz:KIOXIA", noon=90.0, late=100.0, evening=100.5, morning=100.0)        # 11 % from noon, but only 0.5 % since its close
    assert x.night_fade(d)[1] == 0
    d = world(("xyz:SKHX",))
    night(d, "xyz:SKHX", noon=90.0, late=100.0, evening=100.5, morning=100.0)
    assert x.night_fade(d)[1] == 2


def test_the_night_fade_leaves_out_sunday_friday_and_saturday_nights():
    d = world(("xyz:SKHX",))
    for day in pd.date_range("2026-03-13", "2026-03-15"):
        d["H4"].loc[day + 8 * HOUR, "xyz:SKHX"] = 90.0
    assert x.night_fade(d)[1] == 0
    d = world(("xyz:SKHX",))
    d["H4"].loc[pd.Timestamp("2026-03-12") + 8 * HOUR, "xyz:SKHX"] = 90.0              # a Thursday
    assert x.night_fade(d)[1] == 2


def test_markets_on_external_prices_all_night_are_not_in_the_night_fade():
    d = world(("xyz:SKHY", "xyz:TSM"))
    night(d, "xyz:SKHY", noon=90.0, evening=100.0)
    night(d, "xyz:TSM", noon=90.0, evening=100.0)
    assert x.night_fade(d)[1] == 0
    assert not {"xyz:SKHY", "xyz:TSM", "xyz:BABA", "xyz:KR200", "xyz:JP225", "xyz:NIFTY"} & set(x.NIGHT_LOCAL)


def test_the_stale_night_signal_ignores_the_last_bar():
    d = world(("xyz:SKHX",))
    night(d, "xyz:SKHX", noon=100.0, late=100.0, evening=103.0, morning=101.0)
    assert x.night_fade(d)[1] == 2 and x.night_fade(d, stale_info=True)[1] == 0


def test_the_night_book_uses_only_yesterdays_daily_figures():
    d = world(("xyz:SKHX",))
    night(d, "xyz:SKHX", noon=100.0, evening=103.0, morning=101.0)
    for k in ("P", "Q", "F"):                                                           # at 20:00 today's daily bar has not finished, so it does not exist yet
        d[k] = d[k][d[k].index < TUE]
    assert x.night_fade(d)[1] == 2


def test_funding_held_overnight_is_charged_from_the_side_held():
    d = world(("xyz:SKHX",))
    night(d, "xyz:SKHX", noon=100.0, evening=103.0, morning=103.0)
    d["H"].loc[TUE + 21 * HOUR, "xyz:SKHX"] = 0.001
    d["H"].loc[TUE + 20 * HOUR, "xyz:SKHX"] = 0.5
    d["H"].loc[TUE + 29 * HOUR, "xyz:SKHX"] = 0.5
    assert x.night_fade(d)[0].loc[TUE + pd.Timedelta(days=1)] == pytest.approx(0.001 - COST)


def twin_world(px_a=None, px_b=None, days=80):
    d = world(("xyz:SKHX", "xyz:SKHY"), days=days)
    d["PREM"] = pd.DataFrame()
    return d


def test_a_twin_gap_shorts_the_rich_listing_a_bar_after_it_is_seen_and_closes_when_it_meets():
    d = twin_world()
    idx = d["H4"].index
    i = 300
    d["H4"].iloc[i, 0] = 102.0                                                          # seen on bar i, rich, and if the fill were here it would be the same print
    d["H4"].iloc[i + 1, 0] = 102.0                                                      # filled here
    d["H4"].iloc[i + 2:, 0] = 100.0                                                     # meets
    r, n = x.twin_gap(d)
    assert n == 4
    size = 1 / x.GAP_PAIRS / x.GAP_CAPITAL
    day = idx[i + 2].floor("D")
    assert r.loc[day] > 0
    gross = size * (102.0 - 100.0) / 102.0
    costs = 2 * size * (0.9 * 2 + 2 * (1.0 + 1.0)) * 1e-4
    assert r.sum() == pytest.approx(gross - costs, rel=1e-6)


def test_a_one_bar_print_is_never_filled():
    d = twin_world()
    d["H4"].iloc[300, 0] = 102.0                                                        # gone by the next bar, where the fill would be
    r, n = x.twin_gap(d)
    assert r.sum() <= 0.0                                                               # the trade pays to be out again and earns nothing from the print


def test_a_steady_share_ratio_is_not_a_gap():
    d = twin_world()
    d["H4"]["xyz:SKHY"] = 10.0
    assert x.twin_gap(d)[1] == 0


def test_a_gap_that_never_meets_is_closed_at_its_limit():
    d = twin_world()
    d["H4"].iloc[300:, 0] = 102.0
    r, n = x.twin_gap(d)
    assert n >= 6                                                                       # out by the limit and back in, more than once, though the gap has not closed


def test_a_thin_twin_is_left_out():
    d = twin_world()
    d["Q"]["xyz:SKHY"] = 1e4
    d["H4"].iloc[300:, 0] = 102.0
    assert x.twin_gap(d)[1] == 0


def test_funding_on_a_twin_is_charged_by_side():
    d = twin_world()
    d["H4"].iloc[300:320, 0] = 102.0
    plain = x.twin_gap(d)[0].sum()
    t0 = d["H4"].index[305]
    d["H"].loc[t0 + 2 * HOUR, "xyz:SKHX"] = 0.01                                        # longs pay, and this book is short it
    assert x.twin_gap(d)[0].sum() - plain == pytest.approx(0.01 / x.GAP_PAIRS / x.GAP_CAPITAL)


def test_bar_funding_holds_the_four_payments_after_the_open():
    h = pd.DataFrame({"a": 1.0}, index=pd.date_range("2026-03-01 00:00", periods=9, freq="h"))
    f = x._bar_funding(h, pd.DatetimeIndex(["2026-03-01 00:00", "2026-03-01 04:00"]))
    assert f["a"].tolist() == [4.0, 4.0]
    one = pd.DataFrame({"a": 0.0}, index=pd.date_range("2026-03-01 00:00", periods=9, freq="h"))
    one.loc["2026-03-01 04:00", "a"] = 1.0                                              # paid at the close of the bar that opened at 00:00
    assert x._bar_funding(one, pd.DatetimeIndex(["2026-03-01 00:00", "2026-03-01 04:00"]))["a"].tolist() == [1.0, 0.0]


def lever_world():
    d = world(("xyz:SOXL", "xyz:SMH"))
    d["PREM"] = pd.DataFrame()
    return d


def test_a_lever_gap_trades_the_drift_back_for_a_day_a_bar_later():
    d = lever_world()
    d["H4"].iloc[300:, 0] = 103.0                                                       # the ETF jumps 3 % alone
    d["H4"].iloc[303:, 0] = 100.0                                                       # and comes back while the book holds, seen at 300, filled at 301
    r, n = x.lever_gap(d)
    assert n >= 2 and r.sum() > 0


def test_a_move_at_its_multiple_is_no_gap():
    d = lever_world()
    d["H4"].iloc[300:, 0] = 103.0
    d["H4"].iloc[300:, 1] = 100.0 * 1.03 ** (1 / 3)
    assert x.lever_gap(d)[1] == 0


def prem_world():
    d = world(("xyz:AAA",), end="2026-03-20", days=80)
    d["PREM"] = pd.DataFrame(0.0, index=d["H"].index, columns=["xyz:AAA"])
    return d


WED = pd.Timestamp("2026-03-18")


def test_a_premium_is_faded_for_one_bar_after_it_is_known():
    d = prem_world()
    d["PREM"].loc[WED + 8 * HOUR, "xyz:AAA"] = 0.002                                     # known at 08:00, the close of the bar that opened at 04:00
    d["H4"].loc[WED + 8 * HOUR, "xyz:AAA"] = 99.0                                        # the close at 12:00
    r, n = x.premium_fade(d)
    assert n == 2
    assert r.loc[WED] == pytest.approx(0.01 - (0.9 + 1.0) * 2e-4)


def test_a_small_premium_and_the_weekend_are_left_alone():
    d = prem_world()
    d["PREM"].loc[WED + 8 * HOUR, "xyz:AAA"] = 0.0005
    assert x.premium_fade(d)[1] == 0
    d = prem_world()
    sat = pd.Timestamp("2026-03-14")
    d["PREM"].loc[sat + 8 * HOUR, "xyz:AAA"] = 0.002
    d["PREM"].loc[sat + 28 * HOUR, "xyz:AAA"] = 0.002
    d["PREM"].loc[sat + 2 * 24 * HOUR, "xyz:AAA"] = 0.002                                # Monday 00:00, before everything has reopened
    d["PREM"].loc[pd.Timestamp("2026-03-13 20:00"), "xyz:AAA"] = 0.002                   # Friday evening, when its exit would cross the close
    assert x.premium_fade(d)[1] == 0


def test_holiday_weekends_can_be_skipped_and_others_cannot():
    d = world(("xyz:AAA",), end="2026-02-20")
    mon = pd.Timestamp("2026-02-16")
    s = mon - pd.Timedelta(days=1)
    c = d["H4"]
    c.loc[s - 28 * HOUR:s + 12 * HOUR, "xyz:AAA"] = 100.0
    c.loc[s + 16 * HOUR:, "xyz:AAA"] = 103.0
    assert x.weekend_fade(d)[1] == 2 and x.weekend_fade(d, skip_holidays=True)[1] == 0
    assert mon in x.US_HOLIDAY_MONDAYS and pd.Timestamp("2026-02-23") not in x.US_HOLIDAY_MONDAYS

