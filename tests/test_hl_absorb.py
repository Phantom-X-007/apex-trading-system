import numpy as np
import pandas as pd
import pytest

from apex import hl_absorb as ha

IDX = pd.date_range("2023-01-01", periods=60)
COINS = [f"C{i}" for i in range(25)]


def _returns(common: float, seed: int = 1) -> pd.DataFrame:
    g = np.random.default_rng(seed)
    one = g.standard_normal((len(IDX), 1))
    return pd.DataFrame(common * one + (1 - common) * g.standard_normal((len(IDX), len(COINS))), index=IDX, columns=COINS)


MASK = pd.DataFrame(True, index=IDX, columns=COINS)


def test_share_is_high_when_coins_move_as_one_and_low_when_they_do_not():
    assert ha.absorption(_returns(0.95), MASK).iloc[-1] > 0.9
    assert ha.absorption(_returns(0.0), MASK).iloc[-1] < 0.3


def test_share_needs_a_full_window_and_enough_coins():
    s = ha.absorption(_returns(0.5), MASK)
    assert s.iloc[:ha.WINDOW - 1].isna().all() and s.iloc[ha.WINDOW - 1:].notna().all()
    few = MASK.copy()
    few[COINS[ha.MIN_COINS - 1:]] = False
    assert ha.absorption(_returns(0.5), few).isna().all()


def test_share_ignores_coins_off_the_list_and_coins_with_gaps():
    r = _returns(0.5)
    base = ha.absorption(r, MASK).iloc[-1]
    gap = r.copy()
    gap["X"] = 1.0
    assert ha.absorption(gap, MASK.assign(X=False)).iloc[-1] == pytest.approx(base)
    gap["X"] = r["C0"].where(r.index != IDX[-3])
    assert ha.absorption(gap, MASK.assign(X=True)).iloc[-1] == pytest.approx(base)


def test_share_reads_nothing_after_its_day():
    r = _returns(0.5)
    changed = r.copy()
    changed.iloc[-1] = 9.0
    pd.testing.assert_series_equal(ha.absorption(r, MASK).iloc[:-1], ha.absorption(changed, MASK).iloc[:-1])


def test_on_compares_today_with_the_median_before_today_and_needs_history():
    idx = pd.date_range("2023-01-01", periods=ha.PAST_MIN + 3)
    s = pd.Series(0.5, index=idx)
    s.iloc[-1], s.iloc[-2] = 0.4, 0.6
    on = ha.absorb_on(s)
    assert on.iloc[-1] and not on.iloc[-2]
    assert not on.iloc[:ha.PAST_MIN].any()          # no history, no position
    assert on.dtype == bool


def test_a_blank_share_is_out_of_the_market():
    idx = pd.date_range("2023-01-01", periods=ha.PAST_MIN + 3)
    s = pd.Series(0.5, index=idx)
    s.iloc[-1] = np.nan
    assert not ha.absorb_on(s).iloc[-1]


def test_cluster_is_registered():
    from apex.hl_edge import FIRM_TRIALS
    from apex.idea_mill import EDGE_LOG
    assert FIRM_TRIALS >= 207 and "**Cluster 209: `absorb_low`.**" in EDGE_LOG.read_text(encoding="utf-8")
