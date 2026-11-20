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


def test_suite_chandelier_trails_from_entry_so_a_loser_is_cut_at_three_sigma():
    W, P, s = _one([100, 99, 98, 97, 96.5, 96, 95])
    Wo, n = LE.overlay(W, P, s, LE.SUITE["chand3"], weekly=False)
    assert n == 1 and list(Wo["A"])[:4] == [1, 1, 1, 0]


def test_suite_half_off_at_two_sigma_then_the_rest_trails():
    W, P, s = _one([100, 101, 102, 103, 104, 103, 102, 101, 100])
    Wo, n = LE.overlay(W, P, s, LE.SUITE["half2"], weekly=False)
    assert list(Wo["A"])[:6] == [1, 1, 0.5, 0.5, 0.5, 0.5] and Wo["A"].iloc[6] == 0 and n == 1


def test_suite_keep_half_of_the_peak_gain():
    W, P, s = _one([100, 102, 104, 103, 102, 101])
    Wo, n = LE.overlay(W, P, s, LE.SUITE["keep50"], weekly=False)
    assert n == 1 and Wo["A"].iloc[4] == 0 and Wo["A"].iloc[3] == 1     # peak 4 sigma, out when back to 2


def test_the_registered_three_rules_are_unchanged_by_the_suite():
    assert LE.RULES == {"tp4": (None, 4.0, None), "trail2": (2.0, None, 2.0), "trail3": (3.0, None, 1.5)}


def test_evaluate_runs_end_to_end_on_a_small_panel():
    rng = np.random.default_rng(5)
    idx = pd.date_range("2022-01-01", "2023-06-30")
    cols = [f"C{i}" for i in range(12)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.03, (len(idx), 12)), axis=0)), index=idx, columns=cols)
    Q = pd.DataFrame(1e8, index=idx, columns=cols)
    F = pd.DataFrame(rng.normal(0, 1e-4, (len(idx), 12)), index=idx, columns=cols)
    old = LE.SEEDS
    LE.SEEDS = 2
    try:
        r = LE.evaluate(P, Q, F, ("2022-06-01", "2023-06-30"), rules=LE.SUITE, t_bar=LE.SUITE_T)
    finally:
        LE.SEEDS = old
    assert set(r["sleeves"]) == {"xs_carry", "xs_mom", "ts_trend"} and set(r["sleeves"]["ts_trend"]) >= set(LE.SUITE)
