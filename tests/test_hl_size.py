import numpy as np
import pandas as pd
import pytest

from apex import hl_size as z
from apex.data import unlocks as ul
from tests.test_hl_angles import noise, venue


def test_rank_weights_use_the_whole_list_in_proportion():
    D = venue(300, 120)
    s = noise(D)
    w = z.rank_weights(s, D)
    t = [d for d in D["P"].index[200:] if d.dayofweek == 0][0]
    assert (w.loc[t] != 0).sum() >= 90
    assert w.loc[t].iloc[100:].abs().sum() == 0    # outside the 100 largest
    dv = np.log(D["P"]).diff().rolling(30, min_periods=10).std()
    assert (w.loc[t].abs() * dv.loc[t]).sum() <= 0.0105
    s2 = s.copy()
    s2.iloc[250:] *= -1
    pd.testing.assert_frame_equal(z.rank_weights(s2, D).iloc[:250], w.iloc[:250])
    pd.testing.assert_series_equal(z.rank_weights(s, D, 1).iloc[100:200, 3], w.shift(1).iloc[100:200, 3], check_names=False)


def test_rank_weights_grow_with_the_signal():
    D = venue(300, 120)
    D["P"].iloc[:] = 100 * np.exp(np.cumsum(np.random.default_rng(1).normal(0, .02, (300, 1)) * np.ones((300, 120)), axis=0))    # the same volatility everywhere
    s = pd.DataFrame(np.tile(np.arange(120.0), (300, 1)), index=D["P"].index, columns=D["P"].columns)
    x = z.rank_weights(s, D).iloc[200].iloc[:100]
    assert x.iloc[99] > x.iloc[90] > 0 > x.iloc[10] > x.iloc[0]


def test_blend_is_the_mean_of_each_horizons_rank():
    D = venue(200, 60)
    F = pd.DataFrame(np.random.default_rng(2).normal(0, .001, D["P"].shape), index=D["P"].index, columns=D["P"].columns)
    b = z.blend_signal(F, D["V"], top=50)
    from apex.hl_edge import universe
    e = universe(D["V"], 50)[0]
    t = D["P"].index[150]
    want = sum(z.rank_signal(-F.rolling(n, min_periods=max(n - 2, 1)).sum(), e).loc[t] for n in z.BLEND_DAYS) / 4
    pd.testing.assert_series_equal(b.loc[t].dropna(), want[e.loc[t]], check_names=False)
    G = F.copy()
    G.iloc[160:] *= 50
    pd.testing.assert_frame_equal(z.blend_signal(G, D["V"], top=50).iloc[:160], b.iloc[:160])
    assert b.loc[t].iloc[50:].isna().all()


def hype_frame(n=100, funding=0.20):
    idx = pd.date_range("2025-01-01", periods=n)
    d = pd.DataFrame({"spot": 100.0, "perp": 100.0, "h": 100.0, "l": 100.0}, index=idx)
    hours = pd.date_range(idx[0], periods=n * 24, freq="h")
    d.attrs["funding"] = pd.Series(funding / 8760, index=hours)
    return d


def test_hype_units_add_at_fifteen_drop_under_ten_and_need_the_sleeve_on():
    d = hype_frame(100, 0.20)
    on = pd.Series(1.0, index=d.index)
    u = z.hype_units(d.attrs["funding"], d.index, on)
    assert u.iloc[:6].eq(1.0).all() and u.iloc[20] == 2.0
    f2 = d.attrs["funding"].copy()
    f2.iloc[50 * 24:] = 0.12 / 8760                # between: stays
    assert z.hype_units(f2, d.index, on).iloc[90] == 2.0
    f3 = d.attrs["funding"].copy()
    f3.iloc[50 * 24:] = 0.05 / 8760                # under 10 %: drops
    assert z.hype_units(f3, d.index, on).iloc[90] == 1.0
    assert z.hype_units(d.attrs["funding"], d.index, on * 0).sum() == 0
    f4 = d.attrs["funding"] * 0.5                  # 10 % never reaches 15 %
    assert z.hype_units(f4, d.index, on).max() == 1.0


def test_hype_units_use_funding_settled_before_the_close():
    d = hype_frame(40, 0.20)
    on = pd.Series(1.0, index=d.index)
    u = z.hype_units(d.attrs["funding"], d.index, on)
    f = d.attrs["funding"].copy()
    f.iloc[(30 + 1) * 24:] = 0.0                   # after the close of day 30
    assert z.hype_units(f, d.index, on).iloc[30] == u.iloc[30]


def test_hype_book_earns_on_held_pays_interest_above_one_and_cost_on_changes():
    d = hype_frame(40, 0.20)
    u = pd.Series(0.0, index=d.index)
    u.iloc[5:] = 1.0
    u.iloc[20:] = 2.0
    r = z.hype_book(d, u)
    day = 0.20 / 365
    from apex.hl_edge import PERP_TAKER_BP, SLIP_LARGE_BP
    from apex.hl_pm import SPOT_SLIP_BP, SPOT_TAKER_BP
    leg = (PERP_TAKER_BP + SLIP_LARGE_BP + SPOT_TAKER_BP + SPOT_SLIP_BP) * 1e-4
    assert r.loc[d.index[10]] == pytest.approx(day, rel=1e-6)
    assert r.loc[d.index[20]] == pytest.approx(day - leg, rel=1e-6)
    assert r.loc[d.index[30]] == pytest.approx(2 * day - 0.05 / 365, rel=1e-6)
    assert z.hype_book(d, u, borrow=0.10).loc[d.index[30]] == pytest.approx(2 * day - 0.10 / 365, rel=1e-6)
    assert z.hype_book(d, u, fund_mult=0.5).loc[d.index[10]] == pytest.approx(day / 2, rel=1e-6)


def test_hype_book_counts_a_widening_basis():
    d = hype_frame(40, 0.0)
    d.loc[d.index[25]:, "spot"] = 99.0
    u = pd.Series(1.0, index=d.index)
    u.iloc[:5] = 0.0
    assert z.hype_book(d, u).loc[d.index[25]] == pytest.approx(-0.01)


def test_hype_bar():
    assert z.passes_hype(0.02, 3.0, 3.0, 0.01, 0.01)
    assert not z.passes_hype(0.019, 3.0, 3.0, 0.01, 0.01)
    assert not z.passes_hype(0.02, 2.9, 3.0, 0.01, 0.01)
    assert not z.passes_hype(0.02, 3.0, 3.0, 0.0, 0.01)
    assert not z.passes_hype(0.02, 3.0, 3.0, 0.01, 0.0)


def test_unlock_signal_is_minus_the_coming_growth_and_needs_a_schedule():
    idx = pd.date_range("2024-01-01", periods=60)
    U = pd.DataFrame({"A": 100.0, "B": 0.0}, index=pd.date_range("2024-01-01", periods=100))
    U.iloc[30:, 0] = 150.0
    s = z.unlock_signal(U, idx, ["A", "B", "C"])
    assert s.loc[idx[20], "A"] == pytest.approx(-0.5)  # 14 days on from day 20 is past the cliff at 30
    assert s.loc[idx[10], "A"] == 0
    assert s.loc[idx[35], "A"] == 0                # already past: no more to come
    assert s["B"].isna().all() and s["C"].isna().all()


def test_load_unlocks_carries_the_schedule_past_the_panels_end(tmp_path):
    idx = pd.date_range("2024-01-01", periods=10)
    pd.DataFrame({"unlocked": [1.0, 2.0]}, index=[idx[0], idx[9] + pd.Timedelta(days=10)]).to_parquet(tmp_path / "A.parquet")
    U = z.load_unlocks(idx, ["AUSDT", "BUSDT"], tmp_path)
    assert U.loc[idx[9] + pd.Timedelta(days=10), "AUSDT"] == 2.0 and U.loc[idx[5], "AUSDT"] == 1.0
    assert "BUSDT" not in U


def test_unlocked_series_sums_what_can_reach_sellers():
    doc = {"documentedData": {"data": [{"label": "Team", "data": [{"timestamp": 1704067200, "unlocked": 10}, {"timestamp": 1704153600, "unlocked": 20}]},
                                       {"label": "Investors", "data": [{"timestamp": 1704153600, "unlocked": 5}]},
                                       {"label": "DAO Treasury", "data": [{"timestamp": 1704067200, "unlocked": 1000}]}]},
           "categories": {"noncirculating": ["DAO Treasury"], "insiders": ["Team"]}}
    s = ul.unlocked_series(doc)
    assert s.tolist() == [10.0, 25.0]


def test_gecko_id_and_the_fallback_to_the_schedules_name():
    assert ul.gecko_id({"metadata": {"token": "coingecko:foo"}}) == "foo"
    assert ul.gecko_id({"gecko_id": "bar", "metadata": {"token": "arbitrum:0x"}}) == "bar"
    assert ul.gecko_id({"gecko_id": None, "metadata": {"token": "arbitrum:0x"}}) is None
    assert ul.symbol_of({"metadata": {"token": "arbitrum:0x"}}, "arbitrum", {"arbitrum": "ARB"}) == "ARB"
    assert ul.symbol_of({"metadata": {"token": "coingecko:foo"}}, "x", {"foo": "FOO"}) == "FOO"
    assert ul.symbol_of({}, "x", {}) is None


def test_insider_series_keeps_only_the_team_and_private_investors():
    doc = {"documentedData": {"data": [{"label": "Team", "data": [{"timestamp": 1704067200, "unlocked": 10}]}, {"label": "Investors", "data": [{"timestamp": 1704067200, "unlocked": 5}]}, {"label": "Airdrop", "data": [{"timestamp": 1704067200, "unlocked": 100}]}]},
           "categories": {"insiders": ["Team"], "privateSale": ["Investors"], "airdrop": ["Airdrop"]}}
    assert ul.insider_series(doc).tolist() == [15.0]
    assert ul.insider_series({"documentedData": {"data": []}, "categories": {}}).empty


def test_stale_after_a_week(tmp_path):
    assert ul.stale(tmp_path)
    pd.DataFrame({"unlocked": [1.0]}).to_parquet(tmp_path / "A.parquet")
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    assert not ul.stale(tmp_path, now=now)
    assert ul.stale(tmp_path, now=now + pd.Timedelta(days=8))


def test_unlock_signal_gives_no_signal_before_any_token_is_unlocked():
    idx = pd.date_range("2024-01-01", periods=60)
    U = pd.DataFrame({"A": 0.0}, index=pd.date_range("2024-01-01", periods=100))
    U.iloc[30:, 0] = 100.0
    assert np.isnan(z.unlock_signal(U, idx, ["A"]).loc[idx[20], "A"])       # 100 over nothing is not a growth rate


def test_rank_weights_are_smaller_for_a_wilder_coin():
    D = venue(300, 120)
    rng = np.random.default_rng(1)
    n = D["P"].shape
    vols = np.where(np.arange(120) % 2 == 0, 0.01, 0.04)
    D["P"].iloc[:] = 100 * np.exp(np.cumsum(rng.normal(0, 1, n) * vols, axis=0))
    s = pd.DataFrame(np.tile(np.r_[np.full(60, 1.0), np.full(60, -1.0)] + np.arange(120) * 1e-6, (300, 1)), index=D["P"].index, columns=D["P"].columns)
    x = z.rank_weights(s, D).iloc[250]
    assert abs(x.iloc[10]) > 2 * abs(x.iloc[11])   # even columns are the calm ones


@pytest.mark.parametrize("days", [14, 30, 60, 90])
def test_every_horizon_has_a_signal_on_the_last_day_of_the_panel(tmp_path, days):
    idx = pd.date_range("2024-01-01", periods=30)
    pd.DataFrame({"unlocked": 100.0 * np.exp(np.arange(300) * 0.001)}, index=pd.date_range("2024-01-01", periods=300)).to_parquet(tmp_path / "A.parquet")
    U = z.load_unlocks(idx, ["AUSDT"], tmp_path)
    x = z.unlock_signal(U, idx, ["AUSDT"], days)["AUSDT"]
    assert x.notna().all()
    assert x.iloc[-1] == pytest.approx(-(np.exp(days * 0.001) - 1.0))
