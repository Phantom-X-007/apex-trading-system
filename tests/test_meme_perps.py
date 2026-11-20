import json

import numpy as np
import pandas as pd
import pytest

from apex import meme_perps as mp


def panel(n_coins=20, days=420, seed=0, vol_usd=2e7, drift=0.0):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=days, freq="D")
    cols = [f"C{i}" for i in range(n_coins)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(drift, 0.04, (days, n_coins)), axis=0)), index=idx, columns=cols)
    V = pd.DataFrame(vol_usd * rng.uniform(0.8, 1.2, (days, n_coins)), index=idx, columns=cols)
    F = pd.DataFrame(rng.normal(0.0003, 0.0004, (days, n_coins)), index=idx, columns=cols)
    return {"P": P, "V": V, "F": F}


def test_universe_reads_the_sector_map_maps_k_names_and_adds_the_hand_list(tmp_path):
    f = tmp_path / "sectors.json"
    f.write_text(json.dumps({"meme-token": ["pepe", "DOGE", "ZZZ"], "layer-1": ["ETH"]}))
    coins, src = mp.meme_universe(["kPEPE", "DOGE", "ETH", "WIF", "OTHER"], f)
    assert coins == ["DOGE", "WIF", "kPEPE"]          # ETH is not a meme; WIF comes from the hand list
    assert "sector map" in src
    coins, src = mp.meme_universe(["kPEPE", "ETH", "FARTCOIN"], tmp_path / "none.json")
    assert coins == ["FARTCOIN", "kPEPE"] and "hand list" in src


def test_hand_list_names_the_ones_the_owner_asked_for():
    for c in ("kPEPE", "FARTCOIN", "WIF", "POPCAT", "MEW", "BRETT", "TRUMP", "PENGU", "USELESS", "PUMP"):
        assert c in mp.HAND_MEMES


def test_liquidity_filter_uses_only_volume_known_at_the_previous_close():
    d = panel(3, 200)
    V = d["V"].copy()
    V.iloc[150:, 0] = 1e5                              # volume collapses on day 150
    e = mp.eligible(d["P"], V)
    assert e.iloc[149, 0] and e.iloc[150, 0]           # a 7-day median still carries the old volume on day 150
    assert not e.iloc[158, 0] and e.iloc[158, 1]
    assert not e.iloc[:60, 1].any()                    # too young


def test_slippage_rises_as_liquidity_falls_and_is_bounded():
    idx = pd.date_range("2025-01-01", periods=30)
    V = pd.DataFrame({"big": 2e9, "mid": 4e7, "thin": 2e6}, index=idx)
    s = mp.slip_bp(V).iloc[-1]
    assert s["big"] == mp.SLIP_MIN_BP and s["thin"] == mp.SLIP_MAX_BP
    assert s["mid"] == pytest.approx(mp.SLIP_REF_BP * mp.SLIP_REF_USD / 4e7)
    assert s["big"] < s["mid"] < s["thin"]


def test_cost_comes_from_the_venue_profile():
    assert mp.fee_bp() == 4.5


def test_size_never_passes_the_caps_and_under_invests_when_few_coins_trade():
    d = panel(30, 200)
    sides = pd.DataFrame(1.0, index=d["P"].index, columns=d["P"].columns)
    w = mp.size(sides, d["P"])
    assert w.abs().max().max() <= mp.COIN_CAP + 1e-12 and w.abs().sum(axis=1).max() <= mp.GROSS_CAP + 1e-9
    few = sides.copy()
    few.iloc[:, 8:] = 0.0
    g = mp.size(few, d["P"]).abs().sum(axis=1).iloc[-1]
    assert g == pytest.approx(8 * mp.COIN_CAP)         # 8 coins at the cap, not 1x


def test_combine_nets_families_and_keeps_the_caps():
    idx = pd.date_range("2025-01-01", periods=3)
    a = pd.DataFrame({"x": [0.05, 0.05, 0.0], "y": [0.0, -0.05, 0.0]}, index=idx)
    b = pd.DataFrame({"x": [-0.05, 0.05, 0.0], "y": [0.0, 0.0, 0.0]}, index=idx)
    w = mp.combine({"carry": a, "trend": b}, {"carry": 0.5, "trend": 0.5})
    assert w["x"].tolist() == [0.0, 0.05, 0.0]         # opposite sides net to nothing
    big = pd.DataFrame(0.05, index=idx, columns=[f"c{i}" for i in range(40)])
    assert mp.combine({"carry": big}, {"carry": 2.0}).abs().sum(axis=1).max() <= mp.GROSS_CAP + 1e-9


def test_carry_shorts_the_highest_funding_and_changes_only_on_mondays():
    d = panel(12, 200)
    F = d["F"].copy()
    F["C0"] = 0.003                                    # always pays longs the most
    F["C1"] = -0.003
    e = mp.eligible(d["P"], d["V"])
    s = mp.carry_sides(F, e)
    late = s.iloc[-30:]
    assert (late["C0"] == -1).all() and (late["C1"] == 1).all()
    chg = s.diff().abs().sum(axis=1)
    assert (chg[chg > 0].index.dayofweek == 0).all()
    few = mp.carry_sides(F.iloc[:, :5], e.iloc[:, :5])
    assert (few == 0).all().all()                      # fewer than MIN_NAMES eligible: flat


def test_weekend_sides_are_on_sunday_only_and_fade_the_move():
    d = panel(12, 200)
    P = d["P"].copy()
    sun = [t for t in P.index[100:] if t.dayofweek == 6][0]
    P.loc[sun:, "C0"] = P.loc[sun:, "C0"] * 1.5        # rallies into this Sunday's close (jump on Sunday itself)
    e = mp.eligible(P, d["V"])
    s = mp.weekend_sides(P, e)
    assert set(s.index[(s != 0).any(axis=1)].dayofweek) == {6}
    assert s.loc[sun, "C0"] == -1


def test_random_control_keeps_timing_and_spells_but_not_direction():
    d = panel(12, 300)
    e = mp.eligible(d["P"], d["V"])
    s = mp.carry_sides(d["F"], e)
    r = mp.spells_random(s, np.random.default_rng(1))
    assert ((r != 0) == (s != 0)).all().all()          # same coins, same days
    col = s["C0"].to_numpy()
    rc = r["C0"].to_numpy()
    for i in range(1, len(col)):
        if col[i] != 0 and col[i] == col[i - 1]:
            assert rc[i] == rc[i - 1]                  # one random sign for the whole spell
    assert (r.to_numpy() != s.to_numpy()).any() and (r.to_numpy() == -s.to_numpy()).any()


def test_families_do_not_look_ahead():
    d = panel(15, 320, seed=3)
    P2 = d["P"].copy()
    P2.iloc[250:] *= 3.0                               # the future changes
    a = mp.families(d["P"], d["V"], d["F"])
    b = mp.families(P2, d["V"], d["F"])
    for k in a:
        pd.testing.assert_frame_equal(a[k].iloc[:249], b[k].iloc[:249])


def test_a_trade_pays_fee_plus_slippage_and_a_held_long_pays_funding():
    idx = pd.date_range("2025-01-01", periods=6)
    P = pd.DataFrame({"A": 100.0}, index=idx)
    V = pd.DataFrame({"A": 4e7}, index=idx)
    F = pd.DataFrame({"A": 0.001}, index=idx)
    w = pd.DataFrame({"A": [0.0, 0.05, 0.05, 0.0, 0.0, 0.0]}, index=idx)
    r, n = mp.pnl(w, P, V, F)
    side = (mp.SLIP_MAX_BP + 4.5) * 1e-4              # fewer than 5 days of volume: the ceiling slippage, on entry and exit
    assert n == 2
    assert r.sum() == pytest.approx(-2 * 0.05 * 0.001 - 2 * 0.05 * side, abs=1e-15)
    assert r.iloc[0] == pytest.approx(-0.05 * side)    # the entry's cost is in the record
    assert mp.pnl(w, P, V, -F)[0].sum() > r.sum()      # a long is paid when funding is negative


def test_slippage_in_pnl_follows_liquidity():
    idx = pd.date_range("2025-01-01", periods=40)
    w = pd.DataFrame({"A": 0.0}, index=idx)
    w.iloc[20:30] = 0.05
    P, F = pd.DataFrame({"A": 100.0}, index=idx), pd.DataFrame({"A": 0.0}, index=idx)
    deep = mp.pnl(w, P, pd.DataFrame({"A": 4e8}, index=idx), F)[0].sum()
    thin = mp.pnl(w, P, pd.DataFrame({"A": 6e6}, index=idx), F)[0].sum()
    assert deep == pytest.approx(-2 * 0.05 * (mp.SLIP_MIN_BP + 4.5) * 1e-4) and thin < deep


def test_delisted_coin_is_closed_on_its_first_day_without_a_price_and_charged():
    idx = pd.date_range("2025-01-01", periods=8)
    P = pd.DataFrame({"A": [100.0] * 5 + [np.nan] * 3}, index=idx)
    V = pd.DataFrame({"A": 4e7}, index=idx)
    F = pd.DataFrame({"A": 0.0}, index=idx)
    w = pd.DataFrame({"A": [0.05] * 8}, index=idx)
    r, _ = mp.pnl(w, P, V, F)
    assert r.loc[idx[5]] < 0                           # the exit penalty lands on the day the data stops


def test_book_runs_and_reports_on_a_synthetic_panel():
    d = panel(20, 420, seed=1)
    r, n = mp.book(d, list(d["P"].columns))
    assert len(r) > 100 and n > 50 and np.isfinite(r).all()
    parts = {k: mp.book(d, list(d["P"].columns), parts=(k,))[0] for k in mp.SHARES}
    assert all(len(v) > 50 for v in parts.values())
    late, _ = mp.book(d, list(d["P"].columns), delay=1)
    dbl, _ = mp.book(d, list(d["P"].columns), cost_mult=2.0)
    assert dbl.sum() < r.sum()                          # more cost, less return


def test_random_signs_on_a_driftless_market_earn_nothing_and_cost_something():
    d = panel(20, 420, seed=2)
    coins = list(d["P"].columns)
    m, sd, best = mp.controls(d, coins, "2024-06-01", "2025-02-01", runs=8)
    assert m < 0.75 and sd > 0 and best >= m
    assert mp.controls(d, coins, "2024-06-01", "2025-02-01", runs=8) == (m, sd, best)      # seeded


def test_the_bar():
    assert mp.passes_dev(1.0, 0.2, 0.3, -0.5, 0.3)
    assert not mp.passes_dev(0.7, 0.2, 0.3, -0.5, 0.3)             # under 0.75
    assert not mp.passes_dev(1.0, -0.1, 0.3, -0.5, 0.3)            # dies one day late
    assert not mp.passes_dev(1.0, 0.2, -0.1, -0.5, 0.3)            # dies at double cost
    assert not mp.passes_dev(1.0, 0.2, 0.3, 0.6, 0.3)              # not above the control's mean plus two sd
    assert mp.survives(0.6, 0.1, 0.1) and not mp.survives(0.4, 0.1, 0.1)


def test_main_keeps_the_holdout_locked_when_development_fails(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mp, "OPENED", tmp_path / "opened.txt")
    monkeypatch.setattr(mp, "SECTORS", tmp_path / "none.json")
    monkeypatch.setattr(mp, "CONTROL_RUNS", 3)
    monkeypatch.setattr(mp, "measure", lambda *a, **k: {"passes": False, "sharpe": 0, "late": 0, "double": 0, "control_mean": 0, "control_sd": 0, "control_best": 0,
                                                       "families": {}, "report": {"cagr": 0, "max_dd": 0, "worst_period": 0, "trades": 0}})
    d = panel(8, 200)
    d["P"].columns = d["V"].columns = d["F"].columns = ["kPEPE", "WIF", "BONKX", "A", "B", "C", "D", "E"]
    assert mp.main(["run", "--open-holdout"], load=lambda: d) == 0
    out = capsys.readouterr().out
    assert "stays locked" in out and not (tmp_path / "opened.txt").exists()


def test_the_queue_form_of_the_holdout_argument_is_accepted(tmp_path, monkeypatch):
    monkeypatch.setattr(mp, "OPENED", tmp_path / "opened.txt")
    monkeypatch.setattr(mp, "SECTORS", tmp_path / "none.json")
    monkeypatch.setattr(mp, "measure", lambda *a, **k: {"passes": False, "sharpe": 0, "late": 0, "double": 0, "control_mean": 0, "control_sd": 0, "control_best": 0,
                                                       "families": {}, "report": {"cagr": 0, "max_dd": 0, "worst_period": 0, "trades": 0}})
    d = panel(8, 200)
    assert mp.main(["run", "--open-holdout", "meme_perps"], load=lambda: d) == 0
    with pytest.raises(SystemExit):
        mp.main(["run", "--open-holdout", "typo"], load=lambda: d)
