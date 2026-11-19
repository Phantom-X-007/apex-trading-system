"""hl_multi's live score: the trend rule must hold real positions on live data, and no day before the registered start may count."""
import json

import numpy as np
import pandas as pd
import pytest

from apex import hl_status as hs
from apex.fund import hl_shadow as h

S = h.MULTI_START


def live_panel(days=170, coins=24, seed=4, end="2026-11-10"):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(end=end, periods=days, freq="D")
    cols = [f"C{i}" for i in range(coins)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0.001, 0.03, (days, coins)), axis=0)), index=idx, columns=cols)
    V = pd.DataFrame(5e7, index=idx, columns=cols)
    F = pd.DataFrame(0.0, index=idx, columns=cols)
    return P, V, F


def test_the_live_feed_keeps_enough_days_for_the_trend_rule():
    assert h.HISTORY_DAYS >= 120 + 10


def test_trend_holds_positions_on_the_newest_day_rather_than_closing_them():
    P, V, _ = live_panel()
    w = h.trend_weights(P, V)
    assert (w.iloc[-1] != 0).sum() > 10


def test_trend_follows_direction():
    P, V, _ = live_panel()
    P["UP"] = 100 * np.exp(np.cumsum(np.full(len(P), 0.02) + np.random.default_rng(1).normal(0, 0.01, len(P))))
    P["DOWN"] = 100 * np.exp(np.cumsum(np.full(len(P), -0.02) + np.random.default_rng(2).normal(0, 0.01, len(P))))
    V["UP"], V["DOWN"] = 5e7, 5e7
    w = h.trend_weights(P, V).iloc[-1]
    assert w["UP"] > 0 > w["DOWN"]


def test_trend_never_sees_later_prices():
    P, V, _ = live_panel()
    cut = 150
    changed = P.copy()
    changed.iloc[cut + 1:] *= 4.0
    pd.testing.assert_frame_equal(h.trend_weights(P, V).iloc[:cut], h.trend_weights(changed, V).iloc[:cut])


def test_a_coin_too_young_for_the_lookback_is_not_held():
    P, V, _ = live_panel()
    P.iloc[:-60, 0] = np.nan
    assert h.trend_weights(P, V).iloc[-1, 0] == 0


def test_a_delisted_coin_goes_flat():
    P, V, _ = live_panel()
    P.iloc[-5:, 0] = np.nan
    w = h.trend_weights(P, V)                                    # forward (HL_EDGE 95): flat from the first day without data, never before
    assert (w.iloc[-5:, 0] == 0).all()
    research = h.trend_weights(P, V, delist_exit=False)          # the backtest as it was: flat the day before, with hindsight
    assert (research.iloc[-6:, 0] == 0).all()


def test_scoring_trend_charges_no_false_close_on_the_newest_day():
    P, V, F = live_panel()
    sc = h.carry_score(h.trend_weights(P, V), P, V, F, start=S)
    assert sc["cost"].iloc[-1] < 3 * sc["cost"].iloc[:-1].median() + 1e-3


def _nets(days=20, carry=0.001, trend=0.002, hype=0.0005, start=S):
    i = pd.date_range(start, periods=days)
    return pd.Series(carry, index=i), pd.Series(trend, index=i), pd.Series(hype, index=i)


def test_no_day_before_the_registered_start_counts():
    c, t, x = _nets(start=S - pd.Timedelta(days=10))
    r = h.multi_score(c, t, x, 0.10)
    assert r.index.min() == S


def test_nothing_scored_before_the_start_is_an_empty_record_not_an_error():
    c, t, x = _nets(start=S - pd.Timedelta(days=30), days=5)
    assert h.multi_score(c, t, x, 0.10).empty
    assert h.verdict_core(pd.Series(dtype=float))["verdict"] == "COLLECTING"


def test_the_starting_scales_are_the_records():
    c, t, x = _nets(days=5)
    r = h.multi_score(c, t, x, 0.10)
    active = 0.5 * 0.001 * h.SLEEVE_SCALE + 0.5 * 0.002 * h.TREND_SCALE
    assert r.iloc[0] == pytest.approx(0.5 * active * h.ACTIVE_SCALE + 0.5 * 0.0005)


def test_the_hype_half_does_not_lever_and_the_active_half_does():
    c, t, x = _nets(days=5)
    r10, r30 = h.multi_score(c, t, x, 0.10), h.multi_score(c, t, x * 0, 0.30)
    r10_no_hype = h.multi_score(c, t, x * 0, 0.10)
    assert r30.iloc[0] == pytest.approx(3 * r10_no_hype.iloc[0])
    assert r10.iloc[0] - r10_no_hype.iloc[0] == pytest.approx(0.5 * 0.0005)


def test_the_hype_half_stays_unlevered_at_every_level():
    c, t, x = _nets(days=5)
    for vol in (0.10, 0.20, 0.30):
        with_hype, without = h.multi_score(c, t, x, vol), h.multi_score(c, t, x * 0, vol)
        assert with_hype.iloc[0] - without.iloc[0] == pytest.approx(0.5 * 0.0005)


def test_each_level_uses_its_registered_bar(tmp_path):
    """A day of -4 % fails the base level's -3 % limit. The levered levels' only limit is the 25 % drawdown."""
    P, V, F = live_panel()
    i = P.index[P.index >= S]
    hype = pd.Series(0.0, index=i)
    hype.iloc[0] = -0.08
    out = h.score_multi({"P": P, "V": V, "F": F}, pd.Series(0.0, index=i), hype, tmp_path)
    assert out["multi_10"]["verdict"] == "FAILED"
    assert out["multi_20"]["verdict"] == "COLLECTING" and out["multi_30"]["verdict"] == "COLLECTING"


def test_the_throttle_cuts_only_the_levered_levels_and_only_after_the_loss():
    i = pd.date_range(S, periods=6)
    c = pd.Series([0.0, -0.2, 0.01, 0.01, 0.01, 0.01], index=i)
    t = pd.Series(0.0, index=i)
    x = pd.Series(0.0, index=i)
    r30, r10 = h.multi_score(c, t, x, 0.30), h.multi_score(c, t, x, 0.10)
    no_cut = h.multi_score(c.where(c >= 0, 0.0), t, x, 0.30)
    assert r30.iloc[2] < no_cut.iloc[2]                        # the day after the loss is smaller than the same day without it
    assert r10.iloc[2] == pytest.approx(0.5 * 0.5 * 0.01 * h.SLEEVE_SCALE * h.ACTIVE_SCALE)   # the base level has no throttle


def test_score_multi_writes_each_level_and_uses_its_own_bar(tmp_path):
    P, V, F = live_panel()
    i = P.index[P.index >= S]
    out = h.score_multi({"P": P, "V": V, "F": F}, pd.Series(0.001, index=i), pd.Series(0.0005, index=i), tmp_path)
    assert set(out) == {"multi_10", "multi_20", "multi_30"}
    assert (tmp_path / "multi_30_daily.parquet").exists() and (tmp_path / "trend_daily.parquet").exists()
    assert "ann_return" in out["multi_10"] and out["multi_10"]["verdict"] == "COLLECTING"


def test_status_shows_the_books_and_reports_a_failed_score(tmp_path):
    s = tmp_path / "shadow"
    s.mkdir()
    (s / "summary.json").write_text(json.dumps({"ran": "2026-11-10T00:00:00", "start": "2026-11-05", "multi_10": {"verdict": "COLLECTING", "weeks": 0, "total_return": 0.01, "max_dd": 0.0}, "multi_error": "ValueError: boom"}), encoding="utf-8")
    lines, bad = hs.check(now=pd.Timestamp("2026-11-10 01:00"), shadow=s, exec_dir=tmp_path / "x", tape=tmp_path / "t", commit_gb=30.0)
    assert any("multi_10" in x for x in lines) and any("hl_multi's paper score failed" in x and "boom" in x for x in bad)
