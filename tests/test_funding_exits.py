"""apex/cross_venue.py's exits for the hedged funding gap (docs/pending/funding_exits.md): each venue's funding on its own clock, the three
exit rules and their re-entry, the random-exit control, and the holdout that waits for cluster 270's. Offline fixtures only."""
import json

import numpy as np
import pandas as pd
import pytest

from apex import cross_venue as X
from apex import venue_profiles as VP


def test_costs_come_from_the_venue_profiles_and_match_cluster_270s():
    for v, name in X.VENUE_NAME.items():
        assert VP.profile(name).taker_bp == X.TAKER_BP[v]
    assert X.side_cost("binance", "hl") == pytest.approx((5.0 + 4.5 + 2 * X.SLIP_BP) * 1e-4)


def test_a_daily_sum_is_spread_over_the_venues_own_settlements():
    d = pd.Series([0.0003, 0.0006], index=pd.to_datetime(["2024-03-04", "2024-03-05"]))
    s = X.daily_to_settlements(d, "binance")
    assert list(s.index.hour) == [0, 8, 16, 0, 8, 16] and s.iloc[0] == pytest.approx(0.0001) and s.sum() == pytest.approx(0.0009)
    s4 = X.daily_to_settlements(d, "bybit", interval_h=4)
    assert len(s4) == 12 and s4.sum() == pytest.approx(0.0009)
    h = X.daily_to_settlements(d, "hl")
    assert len(h) == 48


def test_recorded_settlements_are_used_where_they_exist(tmp_path):
    raw, hl = tmp_path / "raw", tmp_path / "hl"
    raw.mkdir()
    hl.mkdir()
    pd.DataFrame({"t": pd.to_datetime(["2025-06-01 00:00", "2025-06-01 01:00", "2025-06-01 02:00"]), "rate": [0.001, 0.002, 0.003]}).to_parquet(raw / "XUSDT.parquet")
    pd.DataFrame({"rate": [0.0001] * 24}, index=pd.date_range("2025-06-01", periods=24, freq="h")).to_parquet(hl / "X_funding.parquet")
    daily = pd.Series([1.0], index=pd.to_datetime(["2025-06-01"]))
    b = X.settlement_series("binance", "XUSDT", daily, raw, hl)
    assert list(b) == [0.001, 0.002, 0.003]                      # the hourly switch as recorded, not three a day
    assert len(X.settlement_series("hl", "XUSDT", daily, raw, hl)) == 24
    seen = []
    by = X.settlement_series("bybit", "XUSDT", daily, raw, hl, recorded=lambda v, s: seen.append((v, s)) or 4)
    assert seen == [("bybit", "XUSDT")] and len(by) == 6


def test_a_bar_pays_the_settlements_after_its_open_and_up_to_its_close():
    s = pd.Series([1.0, 2.0, 4.0], index=pd.to_datetime(["2024-01-02 00:00", "2024-01-02 08:00", "2024-01-03 00:00"]))
    T = pd.to_datetime(["2024-01-02 00:00", "2024-01-03 00:00"])
    assert list(X.accrued(s, pd.DatetimeIndex(T))) == [0.0, 6.0]   # 00:00 on the 2nd came at the entry; 00:00 on the 3rd at the close


def test_rates_are_annualised_on_their_own_interval():
    s = pd.Series([0.0001, 0.0001, 0.0001], index=pd.to_datetime(["2024-01-01 00:00", "2024-01-01 08:00", "2024-01-01 09:00"]))
    a = X.annualised_rates(s, 8)
    assert a.iloc[1] == pytest.approx(VP.annualised(0.0001, 8)) and a.iloc[2] == pytest.approx(VP.annualised(0.0001, 1))


def test_flip_runs_need_n_settlements_in_a_row_on_the_slower_clock():
    t8 = pd.date_range("2024-01-01", periods=12, freq="8h")
    t1 = pd.date_range("2024-01-01", periods=96, freq="h")
    a = pd.Series([0.0001] * 6 + [0.0005] * 6, index=t8)          # Binance-like leg; from settlement 6 it pays more than B
    b = pd.Series(0.0001 / 8, index=t1)                            # Hyperliquid-like leg, the same yearly rate
    T = pd.DatetimeIndex([t8[7], t8[8], t8[9]])
    sign, start = X.flip_runs(a, b, 8, 1, T, n=3)
    assert list(sign) == [0.0, 1.0, 1.0] and start[1] == np.datetime64(t8[6])


def _path(sig, rule, pnl=None, flips=None, forced=None, start="2024-01-01"):
    n = len(sig)
    idx = pd.date_range(start, periods=n, freq="D")
    pnl = np.zeros(n) if pnl is None else np.asarray(pnl, dtype=float)
    return X.exit_path(np.asarray(sig, dtype=float), np.ones(n, bool), np.asarray(idx.dayofweek == 0), pnl,
                       (idx + pd.Timedelta(days=1)).to_numpy(), rule, 0.001, flips, forced)


def test_time_exit_closes_after_14_days_and_waits_for_the_next_qualifying_monday():
    sig = [1.0] * 40                                               # 2024-01-01 is a Monday: in at its close
    pos, n = _path(sig, "time14")
    assert pos[13] == 1 and pos[14] == 0 and n >= 1
    assert pos[15:21].sum() == 0 and pos[21] == 1                  # day 14 is a Monday itself; back at the Monday after it
    base, n0 = _path(sig, None)
    assert base.sum() == 40 and n0 == 0


def test_cover_exit_fires_once_the_round_trip_and_one_more_are_paid():
    pnl = [0, 0.001, 0.001, 0.001, 0.001, 0.001] + [0.0] * 10
    pos, n = _path([1.0] * 16, "cover_rt", pnl=pnl)
    assert pos[3] == 1 and pos[4] == 0 and n == 1                  # 4 x 0.001 reaches 2 x 0.001 x (1 + 1)
    short, _ = _path([-1.0] * 16, "cover_rt", pnl=pnl)            # the same move against a short never covers
    assert short.min() == -1 and (short == -1).all()


def test_flip_exit_needs_the_run_to_start_after_entry():
    n = 10
    T = (pd.date_range("2024-01-01", periods=n, freq="D") + pd.Timedelta(days=1)).to_numpy()
    sign = np.r_[np.zeros(3), np.ones(7)]
    start = np.array([T[0] - np.timedelta64(1, "h")] * n)         # a run that began before the entry does not count
    pos, k = _path([1.0] * n, "flip3", flips=(sign, start))
    assert k == 0 and pos.min() == 1
    start2 = np.array([T[2]] * n)
    pos2, k2 = _path([1.0] * n, "flip3", flips=(sign, start2))
    assert k2 == 1 and pos2[3] == 0


def _panel(P, F):
    return P, pd.DataFrame(1e9, index=P.index, columns=P.columns), F


def pairs_world(seed=0, n=1300, coins=10):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2022-01-03", periods=n, freq="D")
    cols = [f"C{i}USDT" for i in range(coins)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.03, (n, coins)), axis=0)), index=idx, columns=cols)
    level = rng.normal(0, 0.002, coins)
    Fa = pd.DataFrame(0.0003 + level + rng.normal(0, 0.0003, (n, coins)), index=idx, columns=cols)
    Fb = pd.DataFrame(0.0003 + rng.normal(0, 0.0003, (n, coins)), index=idx, columns=cols)
    basis = pd.DataFrame(1 + rng.normal(0, 0.0005, (n, coins)), index=idx, columns=cols)
    return {"binance": _panel(P, Fa), "bybit": _panel(P * basis, Fb)}


def test_the_pair_earns_a_planted_gap_on_its_own_clock_and_every_rule_is_judged(tmp_path):
    panels = pairs_world()
    p = X.GapPair("binance", "bybit", panels, tmp_path / "none", tmp_path / "none", recorded=lambda v, s: None)
    base = p.returns(p.positions(None)[0])
    assert X.sharpe(base[X.CRYPTO_DEV[0]:X.CRYPTO_DEV[1]]) > 2
    out = X.exits_judge({"binance-bybit": p}, X.CRYPTO_DEV, seeds=3)
    assert out["base_sharpe"] > 2
    for r in X.EXIT_RULES:
        assert set(out[r]) >= {"sharpe", "t_diff", "control_mean", "bar", "passes", "exits"}
    assert out["time14"]["exits"] > 0


def test_the_exits_holdout_waits_for_cluster_270s(tmp_path, monkeypatch):
    panels = pairs_world()
    p = X.GapPair("binance", "bybit", panels, tmp_path / "none", tmp_path / "none", recorded=lambda v, s: None)
    monkeypatch.setattr(X, "REPORT", tmp_path / "cross_venue.json")
    monkeypatch.setattr(X, "OPENED", tmp_path / "cv_opened.txt")
    monkeypatch.setattr(X, "EXITS_REPORT", tmp_path / "exits.json")
    monkeypatch.setattr(X, "EXITS_OPENED", tmp_path / "exits_opened.txt")
    monkeypatch.setattr(X, "EXIT_CONTROL_SEEDS", 2)
    real = X.exits_judge
    monkeypatch.setattr(X, "exits_judge", lambda pairs, dates, seeds=2: {**real(pairs, dates, 2), **{r: {"passes": True} for r in X.EXIT_RULES}})
    with pytest.raises(SystemExit, match="270"):
        X.run_exits("time14", {"binance-bybit": p})
    (tmp_path / "cross_venue.json").write_text(json.dumps({"funding_gap": {"passes": True}}))
    (tmp_path / "cv_opened.txt").write_text("funding_gap\n")
    out = X.run_exits("time14", {"binance-bybit": p})
    assert "holdout" in out and (tmp_path / "exits_opened.txt").read_text().split() == ["time14"]
    with pytest.raises(SystemExit, match="unknown"):
        X.run_exits("tp4", {"binance-bybit": p})
