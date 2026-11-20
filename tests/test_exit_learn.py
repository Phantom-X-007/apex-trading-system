import numpy as np
import pandas as pd

from apex import exit_learn as EL


def _panel(seed=5, n=12, start="2020-01-01", end="2023-06-30"):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, end)
    cols = [f"C{i}" for i in range(n)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.03, (len(idx), n)), axis=0)), index=idx, columns=cols)
    return P, pd.DataFrame(1e8, index=idx, columns=cols), pd.DataFrame(rng.normal(0, 1e-4, (len(idx), n)), index=idx, columns=cols)


def test_choices_use_only_the_two_years_before_each_refit():
    idx = pd.date_range("2020-01-01", "2023-01-10")
    good_late = pd.DataFrame({"A": np.where(idx >= "2022-07-01", 1.0, 0.0)}, index=idx)       # only good after the refit date
    hold = pd.DataFrame({"A": 0.0}, index=idx)
    ch = EL.pick({"hold": hold, "x": good_late}, [pd.Timestamp("2022-07-01"), pd.Timestamp("2023-01-01")], pooled=False)
    assert ch.loc["2022-07-01", "A"] == "hold" and ch.loc["2023-01-01", "A"] == "x"


def test_compose_takes_each_coins_column_from_its_rule_in_each_period():
    idx = pd.date_range("2022-01-01", "2022-12-31")
    a = pd.DataFrame(1.0, index=idx, columns=["X", "Y"])
    b = pd.DataFrame(2.0, index=idx, columns=["X", "Y"])
    ch = pd.DataFrame({"X": ["a", "b"], "Y": ["b", "b"]}, index=[pd.Timestamp("2022-01-01"), pd.Timestamp("2022-07-01")])
    W = EL.compose({"a": a, "b": b}, ch)
    assert W.loc["2022-03-01", "X"] == 1 and W.loc["2022-08-01", "X"] == 2 and (W["Y"] == 2).all()


def test_exit_events_are_counted_once_per_flat_stretch():
    W = pd.DataFrame({"A": [1, 1, 1, 1, 1, 1.0]})
    Wo = pd.DataFrame({"A": [1, 0, 0, 1, 0, 1.0]})
    assert EL._exits(Wo, W) == 2


def test_features_never_see_a_later_price():
    P, Q, F = _panel(n=4, end="2021-12-31")
    W = pd.DataFrame(1.0, index=P.index, columns=P.columns)
    sig = np.log(P).diff().rolling(30, min_periods=20).std().shift(1)
    f1 = EL.episode_features(W, P, F, sig, Q)
    P2 = P.copy()
    P2.iloc[400:] *= 1.5
    f2 = EL.episode_features(W, P2, F, EL.np.log(P2).diff().rolling(30, min_periods=20).std().shift(1), Q)
    for k in EL.FEATURES:
        a, b = f1[k][:399], f2[k][:399]
        assert np.allclose(np.nan_to_num(a, nan=-9), np.nan_to_num(b, nan=-9))
    assert np.array_equal(f1["label"][:390], f2["label"][:390])                          # labels look 5 days ahead, no further
    assert np.array_equal(f1["peak_label"][:365], f2["peak_label"][:365])                # the peak label looks 30 days ahead, no further


def test_the_peak_label_marks_the_top_of_an_episode():
    idx = pd.date_range("2021-01-01", periods=80)
    path = np.r_[np.linspace(100, 130, 40), np.linspace(130, 110, 40)]
    P = pd.DataFrame({"A": path}, index=idx)
    W = pd.DataFrame({"A": 1.0}, index=idx)
    sig = pd.DataFrame({"A": 0.01}, index=idx)
    f = EL.episode_features(W, P, P * 0, sig, P * 0 + 1e6)
    assert f["peak_label"][39, 0] == 1 and f["peak_label"][10, 0] == 0


def test_evaluate_runs_end_to_end_and_reports_every_reading():
    P, Q, F = _panel()
    EL.SEEDS, old = 2, EL.SEEDS
    try:
        r = EL.evaluate(P, Q, F, ("2022-06-01", "2023-06-30"))
    finally:
        EL.SEEDS = old
    s = r["sleeves"]["ts_trend"]
    assert {"pick_coin", "pick_pooled", "exit_meta", "exit_peak", "models"} <= set(s) and "vs_pooled_t" in s["pick_coin"]
