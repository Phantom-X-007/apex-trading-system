import numpy as np
import pandas as pd

from apex import leg_exits as LE


def _one(path, weekly=False):
    idx = pd.date_range("2024-01-01", periods=len(path))      # a Monday
    P = pd.DataFrame({"A": path}, index=idx)
    W = pd.DataFrame({"A": 1.0}, index=idx)
    sig = pd.DataFrame({"A": 0.01}, index=idx)
    return W, P, sig


def test_take_profit_closes_at_four_sigma_and_stays_flat_until_the_signal_changes():
    W, P, s = _one([100, 101, 102, 103, 104, 105, 104, 103])
    Wo, n = LE.overlay(W, P, s, LE.RULES["tp4"], weekly=False)
    assert n == 1 and list(Wo["A"]) == [1, 1, 1, 1, 0, 0, 0, 0]


def test_trailing_exit_arms_then_closes_on_the_giveback_and_weekly_books_come_back_on_monday():
    W, P, s = _one([100, 101, 102, 103, 102, 101, 101, 101, 101, 101], weekly=True)
    Wo, n = LE.overlay(W, P, s, LE.RULES["trail2"], weekly=True)
    assert n == 1 and Wo["A"].iloc[5] == 0 and Wo["A"].iloc[6] == 0
    assert Wo["A"].iloc[7] == 1                       # 2024-01-08 is the next Monday: back in


def test_a_short_leg_counts_gain_the_other_way_and_random_exits_hit_the_asked_number():
    W, P, s = _one([100, 99, 98, 97, 96, 95, 96])
    W = -W
    Wo, n = LE.overlay(W, P, s, LE.RULES["tp4"], weekly=False)
    assert n == 1 and Wo["A"].iloc[4] == 0
    rng = np.random.default_rng(1)
    W2 = pd.DataFrame(1.0, index=pd.date_range("2024-01-01", periods=50), columns=list("ABCD"))
    P2 = pd.DataFrame(100.0, index=W2.index, columns=W2.columns)
    Wr, k = LE.overlay(W2, P2, P2 * 0 + 0.01, None, weekly=True, rng=rng, n_random=7)
    assert 1 <= k <= 7


def test_net_matches_broads_arithmetic_on_a_flat_book():
    W, P, s = _one([100, 101, 102])
    Q = pd.DataFrame({"A": 1e9}, index=P.index)
    F = pd.DataFrame({"A": 0.0}, index=P.index)
    r = LE._net(W * 0, P, Q, F)
    assert float(r.abs().sum()) == 0.0
