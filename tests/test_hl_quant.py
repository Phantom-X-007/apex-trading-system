"""Clusters 75 to 77 on made-up data, above all that nothing can see the future."""
import numpy as np
import pandas as pd
import pytest
from sklearn.ensemble import HistGradientBoostingRegressor

from apex import hl_quant as q

SEED = 7


def world(days=800, coins=60, seed=SEED, planted=0.0):
    idx = pd.date_range("2022-01-01", periods=days, freq="D")
    names = ["BTCUSDT"] + [f"C{i:02d}USDT" for i in range(coins - 1)]
    rng = np.random.default_rng(seed)
    m = rng.normal(0, 0.02, (days, 1))
    r = m + rng.normal(0, 0.02, (days, coins))
    F = pd.DataFrame(rng.normal(0, 1e-4, (days, coins)), index=idx, columns=names)
    if planted:
        # A market's funding today says how it does over the next week: a real, learnable, causal signal
        for t in range(days - q.HORIZON):
            rk = pd.Series(F.iloc[t].to_numpy()).rank(pct=True).to_numpy() - 0.5
            r[t + 1:t + 1 + q.HORIZON] += planted * rk / q.HORIZON
    P = pd.DataFrame(100.0 * np.exp(r.cumsum(axis=0)), index=idx, columns=names)
    Q = pd.DataFrame(1e7 * np.exp(rng.normal(0, 0.1, (days, coins))), index=idx, columns=names)
    return P, Q, F


def small_model():
    return HistGradientBoostingRegressor(max_depth=3, max_iter=30, min_samples_leaf=50, early_stopping=False, random_state=1)


def test_no_feature_changes_when_the_future_changes():
    P, Q, F = world(300, 20)
    a = q.features(P, Q, F)
    P2, Q2, F2 = P.copy(), Q.copy(), F.copy()
    cut = P.index[200]
    P2.loc[P2.index > cut] *= 3.0
    Q2.loc[Q2.index > cut] *= 5.0
    F2.loc[F2.index > cut] += 0.01
    b = q.features(P2, Q2, F2)
    for k in a:
        pd.testing.assert_frame_equal(a[k].loc[:cut], b[k].loc[:cut], check_exact=False, obj=k)


def test_a_feature_changes_when_today_changes():
    P, Q, F = world(300, 20)
    P2 = P.copy()
    t = P.index[200]
    P2.loc[t, "C01USDT"] *= 1.5
    assert q.features(P2, Q, F)["ret_1"].at[t, "C01USDT"] != q.features(P, Q, F)["ret_1"].at[t, "C01USDT"]


def test_the_label_is_next_weeks_and_only_within_the_mask():
    P, Q, F = world(100, 12)
    mask = pd.DataFrame(True, index=P.index, columns=P.columns)
    mask["C01USDT"] = False
    y = q.label(P, mask)
    t = P.index[20]
    fwd = (P.shift(-7) / P - 1).loc[t].drop("C01USDT")
    assert y.loc[t].drop("C01USDT").corr(fwd, method="spearman") == pytest.approx(1.0)
    assert y["C01USDT"].isna().all() and y.iloc[-7:].isna().all().all()


def test_refits_are_the_first_monday_of_each_month():
    d = q.refit_dates(pd.date_range("2024-01-01", "2024-03-31", freq="D"))
    assert d == [pd.Timestamp("2024-01-01"), pd.Timestamp("2024-02-05"), pd.Timestamp("2024-03-04")]


class Spy:
    """Records the labels each fit sees."""
    fits = []

    def __init__(self):
        self.inner = small_model()

    def fit(self, x, y):
        Spy.fits.append((x.copy(), y.copy()))
        self.inner.fit(x, y)

    def predict(self, x):
        return self.inner.predict(x)


def test_no_fit_sees_a_label_that_reaches_past_its_refit_date(monkeypatch):
    P, Q, F = world(600, 25)
    seen = []
    real = q._stack

    def stack(X, y, days, mask):
        if y is not None:
            seen.append(days.max())
        return real(X, y, days, mask)
    monkeypatch.setattr(q, "_stack", stack)
    q.walk_forward(P, Q, F, model=small_model)
    refits = [r for r in q.refit_dates(P.index) if (P.index <= r - pd.Timedelta(days=q.EMBARGO_DAYS)).sum() >= q.MIN_TRAIN_DAYS]
    assert len(seen) == len(refits) and len(seen) > 3
    for last, r in zip(seen, refits):
        assert last + pd.Timedelta(days=q.HORIZON) < r                                   # its label has finished before the model is used


def test_nothing_is_predicted_before_a_full_year_of_training():
    P, Q, F = world(600, 25)
    s = q.walk_forward(P, Q, F, model=small_model)
    first = s.dropna(how="all").index[0]
    assert first in q.refit_dates(P.index) and (P.index <= first - pd.Timedelta(days=q.EMBARGO_DAYS)).sum() >= q.MIN_TRAIN_DAYS


def test_future_prices_cannot_change_a_prediction():
    P, Q, F = world(600, 25)
    a = q.walk_forward(P, Q, F, model=small_model)
    cut = a.dropna(how="all").index[10]
    P2 = P.copy()
    P2.loc[P2.index > cut + pd.Timedelta(days=q.HORIZON)] *= 2.0
    b = q.walk_forward(P2, Q, F, model=small_model)
    pd.testing.assert_frame_equal(a.loc[:cut], b.loc[:cut])


def test_only_the_markets_it_may_trade_get_a_prediction():
    P, Q, F = world(600, 120)
    s = q.walk_forward(P, Q, F, model=small_model)
    live = s.dropna(how="all")
    assert live.notna().sum(axis=1).max() <= q.TOP


def test_it_finds_a_signal_that_is_there_and_the_shuffle_removes_it():
    P, Q, F = world(800, 60, planted=0.25)
    real = q.walk_forward(P, Q, F, model=small_model)
    ic = q.weekly_ic(real, P)
    assert ic.mean() > 0.05 and ic.mean() / ic.std() * np.sqrt(len(ic)) > 3
    fake = q.walk_forward(P, Q, F, permute_seed=1, model=small_model)
    icf = q.weekly_ic(fake, P)
    assert abs(icf.mean()) < ic.mean() / 2 and abs(icf.mean() / icf.std() * np.sqrt(len(icf))) < 3


def test_it_finds_nothing_in_noise():
    P, Q, F = world(800, 60, planted=0.0, seed=11)
    ic = q.weekly_ic(q.walk_forward(P, Q, F, model=small_model), P)
    assert abs(ic.mean() / ic.std() * np.sqrt(len(ic))) < 3


def test_the_shuffle_keeps_each_days_labels_and_only_moves_them():
    P, Q, F = world(600, 25)
    seen = {}
    real = q._stack

    def stack(X, y, days, mask):
        if y is not None:
            seen.setdefault(id(y), y)
        return real(X, y, days, mask)
    import apex.hl_quant as m
    m_stack, m._stack = m._stack, stack
    try:
        q.walk_forward(P, Q, F, permute_seed=3, model=small_model)
    finally:
        m._stack = m_stack
    y = next(iter(seen.values()))
    true = q.label(P, q.eligible(P, Q, q.TRAIN_TOP)[0])
    t = P.index[300]
    assert np.allclose(np.sort(y.loc[t].dropna()), np.sort(true.loc[t].dropna())) and not y.loc[t].equals(true.loc[t])


# ------------------------------------------------------------------ the PCA book
def factor_world(days=200, coins=30, seed=2):
    idx = pd.date_range("2024-01-01", periods=days, freq="D")
    rng = np.random.default_rng(seed)
    f = rng.normal(0, 0.03, (days, 2))
    load = rng.normal(1.0, 0.5, (coins, 2))
    r = f @ load.T + rng.normal(0, 0.002, (days, coins))
    names = [f"C{i:02d}" for i in range(coins)]
    return pd.DataFrame(100 * np.exp(r.cumsum(axis=0)), index=idx, columns=names), r


def test_a_market_jumping_alone_above_its_mean_scores_high_and_a_factor_move_does_not():
    P, r = factor_world()
    mask = pd.DataFrame(True, index=P.index, columns=P.columns)
    base = q.s_scores(P, mask, k=2, max_tau=1e9)
    alone = r.copy()
    alone[-1, 3] += 0.05
    Pa = pd.DataFrame(100 * np.exp(alone.cumsum(axis=0)), index=P.index, columns=P.columns)
    s = q.s_scores(Pa, mask, k=2, max_tau=1e9).iloc[-1]
    assert s["C03"] > q.S_ENTER and s["C03"] > base.iloc[-1]["C03"] + 0.5 and abs(s.drop("C03").median()) < 1.5      # a jump also raises the wander it is measured against, so it damps its own score
    market = r.copy()
    market[-1] += 0.05
    Pm = pd.DataFrame(100 * np.exp(market.cumsum(axis=0)), index=P.index, columns=P.columns)
    assert q.s_scores(Pm, mask, k=2, max_tau=1e9).iloc[-1].abs().median() < 2


def test_market_wide_moves_are_taken_out_before_scoring():
    P, r = factor_world(days=120, coins=30, seed=4)
    mask = pd.DataFrame(True, index=P.index, columns=P.columns)
    trending = r.copy()
    trending[-30:] += np.linspace(0.0, 0.04, 30)[:, None]                               # every market drifts up together, far more than its own noise
    Pt = pd.DataFrame(100 * np.exp(trending.cumsum(axis=0)), index=P.index, columns=P.columns)
    with_factors = q.s_scores(Pt, mask, k=3, max_tau=1e9).iloc[-1].abs().median()
    without = q.s_scores(Pt, mask, k=0 + 1, max_tau=1e9).iloc[-1].abs().median()
    assert with_factors < 1.5 and np.isfinite(without)
    resid_only = q.s_scores(P, mask, k=2, max_tau=1e9).iloc[-1]
    assert resid_only.notna().sum() >= 10 and q.PCA_FACTORS == 5


def test_two_markets_that_differ_only_by_the_factor_score_alike():
    idx = pd.date_range("2024-01-01", periods=120, freq="D")
    rng = np.random.default_rng(9)
    f = rng.normal(0, 0.05, 120)
    own = rng.normal(0, 0.002, (120, 20))
    r = own + f[:, None] * np.linspace(0.5, 1.5, 20)
    P = pd.DataFrame(100 * np.exp(r.cumsum(axis=0)), index=idx, columns=[f"C{i:02d}" for i in range(20)])
    mask = pd.DataFrame(True, index=idx, columns=P.columns)
    full = q.s_scores(P, mask, k=1, max_tau=1e9)
    # Scores come from what is left after the factor, so their sign should not follow the factor's last move across markets
    moves = pd.Series(r[-20:].sum(axis=0), index=P.columns)
    assert abs(full.iloc[-1].corr(moves)) < 0.8
    assert (full.iloc[-1] > 0).sum() not in (0, full.iloc[-1].notna().sum())            # some above their mean and some below: a factor left in would push them all one way


def test_a_score_cannot_see_tomorrow():
    P, _ = factor_world()
    mask = pd.DataFrame(True, index=P.index, columns=P.columns)
    a = q.s_scores(P, mask, k=2, max_tau=1e9)
    P2 = P.copy()
    P2.iloc[150:] *= 2.0
    b = q.s_scores(P2, mask, k=2, max_tau=1e9)
    pd.testing.assert_frame_equal(a.iloc[:150], b.iloc[:150])


def test_a_market_outside_the_mask_gets_no_score_and_a_slow_reverter_is_refused():
    P, _ = factor_world()
    mask = pd.DataFrame(True, index=P.index, columns=P.columns)
    mask["C03"] = False
    s = q.s_scores(P, mask, k=2, max_tau=1e9)
    assert s["C03"].isna().all() and s["C04"].notna().any()
    assert q.s_scores(P, mask, k=2, max_tau=0.01).notna().sum().sum() == 0


def test_a_position_opens_past_the_entry_and_holds_until_the_score_returns():
    s = pd.DataFrame({"a": [0.0, 1.3, 1.0, 0.6, 0.4, -1.3, np.nan, 0.0]}, index=pd.date_range("2024-01-01", periods=8))
    assert q.statarb_sides(s)["a"].tolist() == [0.0, -1.0, -1.0, -1.0, 0.0, 1.0, 0.0, 0.0]


def test_a_position_can_go_straight_across_only_through_the_exit():
    s = pd.DataFrame({"a": [1.3, -1.3, 0.0]}, index=pd.date_range("2024-01-01", periods=3))
    assert q.statarb_sides(s)["a"].tolist() == [-1.0, -1.0, 0.0]                         # still past its mean: the exit is only near zero


def test_the_book_is_balanced_and_stands_flat_when_one_sided():
    idx = pd.date_range("2024-01-01", periods=60)
    rng = np.random.default_rng(1)
    names = [f"C{i}" for i in range(8)]
    P = pd.DataFrame(100 * np.exp(rng.normal(0, 0.02, (60, 8)).cumsum(axis=0)), index=idx, columns=names)
    sides = pd.DataFrame(0.0, index=idx, columns=names)
    sides.iloc[50:, :5] = 1.0                                                           # more longs than shorts, so a book balanced by count would show it
    sides.iloc[50:, 5:] = -1.0
    w = q.statarb_weights(sides, P)
    from apex.broad import _vol
    risk = w * _vol(P)
    t = idx[55]
    assert risk.loc[t, names[:5]].sum() == pytest.approx(-risk.loc[t, names[5:]].sum()) and risk.loc[t].abs().sum() == pytest.approx(0.01)
    sides.iloc[50:, 5:] = 0.0
    assert q.statarb_weights(sides, P).loc[t].abs().sum() == 0.0
    assert q.statarb_weights(sides.assign(**{n: (-1.0 if i >= 4 else 1.0) for i, n in enumerate(names)}), P, delay=1).iloc[-5].abs().sum() > 0


# ------------------------------------------------------------------ the sleeve model
def regime_inputs(months=48, seed=3):
    idx = pd.date_range("2022-01-01", periods=months * 30, freq="D")
    rng = np.random.default_rng(seed)
    a = pd.Series(rng.normal(0, 0.005, len(idx)), index=idx)
    b = pd.Series(rng.normal(0, 0.005, len(idx)), index=idx)
    ends = pd.Series(idx, index=idx).groupby([idx.year, idx.month]).last().to_numpy()
    tab = pd.DataFrame(rng.normal(0, 1, (len(ends), 3)), index=ends, columns=["x", "y", "z"])
    return tab, a, b


def test_the_model_starts_at_one_half_and_uses_only_finished_months():
    tab, a, b = regime_inputs()
    w = q.regime_weights(tab, a, b, min_months=12)
    assert (w.iloc[:12] == 0.5).all() and (w.iloc[14:] != 0.5).any() and w.between(0, 1).all()
    a2 = a.copy()
    cut = tab.index[30]
    a2[a2.index > cut] += 0.5                                                            # the months after this row must not matter to it
    assert q.regime_weights(tab, a2, b, min_months=12).iloc[:31].equals(w.iloc[:31])


def test_the_model_finds_a_regime_that_is_there():
    tab, a, b = regime_inputs()
    ends = list(tab.index)
    for t, nxt in zip(ends, ends[1:]):
        window = (a.index > t) & (a.index <= nxt)
        a[window] += 0.002 * np.sign(tab.at[t, "x"])
    w = q.regime_weights(tab, a, b, min_months=12)
    later = tab.index[24:]
    assert w[later][tab.loc[later, "x"] > 0].mean() > w[later][tab.loc[later, "x"] < 0].mean() + 0.2


def test_a_months_share_applies_only_after_the_row_it_came_from():
    idx = pd.date_range("2024-01-01", "2024-03-31")
    a, b = pd.Series(0.01, index=idx), pd.Series(0.0, index=idx)
    w = pd.Series([1.0, 0.0], index=[pd.Timestamp("2024-01-31"), pd.Timestamp("2024-02-29")])
    r = q.regime_book(w, a, b)
    assert pd.Timestamp("2024-01-31") not in r.index
    assert r.loc["2024-02-01"] == 0.01 and r.loc["2024-02-29"] == 0.01 and r.loc["2024-03-01"] == 0.0


def test_the_model_settings_are_fixed_as_registered():
    assert q.MODEL == dict(max_depth=3, learning_rate=0.05, max_iter=200, min_samples_leaf=200, l2_regularization=1.0, early_stopping=False, random_state=75)
    assert (q.HORIZON, q.EMBARGO_DAYS, q.MIN_TRAIN_DAYS, q.TRAIN_TOP, q.CONTROL_RUNS) == (7, 8, 365, 100, 5)
    assert (q.PCA_FACTORS, q.PCA_WINDOW, q.S_ENTER, q.S_EXIT, q.MAX_TAU_DAYS, q.MIN_SIDE) == (5, 60, 1.25, 0.5, 10.0, 3)


def test_the_net_label_takes_off_funding_and_the_market():
    idx = pd.date_range("2024-01-01", periods=200, freq="D")
    rng = np.random.default_rng(1)
    names = [f"C{i:02d}" for i in range(20)]
    P = pd.DataFrame(100 * np.exp(rng.normal(0, 0.02, (200, 20)).cumsum(axis=0)), index=idx, columns=names)
    F = pd.DataFrame(0.0, index=idx, columns=names)
    mask = pd.DataFrame(True, index=idx, columns=names)
    base = q.net_label(P, F, mask)
    t = idx[150]
    F2 = F.copy()
    F2.loc[t + pd.Timedelta(days=1):t + pd.Timedelta(days=7), "C01"] = 0.05              # a coin that pays a lot next week keeps little
    assert q.net_label(P, F2, mask).at[t, "C01"] < base.at[t, "C01"] and q.net_label(P, F2, mask).at[t, "C01"] == q.net_label(P, F2, mask).loc[t].min()
    F3 = F.copy()
    F3.loc[t + pd.Timedelta(days=8):, "C01"] = 0.05                                      # funding after the week is not in it
    F3.loc[:t, "C01"] = 0.05
    assert q.net_label(P, F3, mask).at[t, "C01"] == base.at[t, "C01"]
    assert q.net_label(P, F, mask).iloc[-7:].isna().all().all()


def test_a_market_move_at_a_coins_beta_is_not_something_it_kept():
    idx = pd.date_range("2024-01-01", periods=300, freq="D")
    rng = np.random.default_rng(2)
    m = rng.normal(0, 0.03, 300)
    betas = np.linspace(0.5, 2.0, 30)
    r = np.outer(m, betas) + rng.normal(0, 0.001, (300, 30))
    names = [f"C{i:02d}" for i in range(30)]
    P = pd.DataFrame(100 * np.exp(r.cumsum(axis=0)), index=idx, columns=names)
    F = pd.DataFrame(0.0, index=idx, columns=names)
    mask = pd.DataFrame(True, index=idx, columns=names)
    days = idx[150:280]
    price = q.label(P, mask).loc[days].corrwith(pd.Series(betas, index=names), axis=1, method="spearman").abs().mean()
    kept = q.net_label(P, F, mask).loc[days].corrwith(pd.Series(betas, index=names), axis=1, method="spearman").abs().mean()
    assert price > 0.8 and kept < 0.4


def test_a_beta_cannot_see_tomorrow():
    P, Q, F = world(300, 20)
    mask = pd.DataFrame(True, index=P.index, columns=P.columns)
    a = q.market_beta(P, mask)
    P2 = P.copy()
    P2.iloc[200:] *= 2.0
    pd.testing.assert_frame_equal(a.iloc[:200], q.market_beta(P2, mask).iloc[:200])


def test_the_net_model_learns_from_the_net_label_and_only_on_request(monkeypatch):
    P, Q, F = world(600, 25)
    called = []
    real = q.net_label
    monkeypatch.setattr(q, "net_label", lambda *a, **k: (called.append(1), real(*a, **k))[1])
    q.walk_forward(P, Q, F, model=small_model)
    assert not called
    q.walk_forward(P, Q, F, model=small_model, net=True)
    assert called


def test_the_neutral_book_has_no_market_beta_and_trades_on_mondays():
    P, Q, F = world(400, 40)
    mask = q.eligible(P, Q, q.TOP)[0]
    sig = pd.DataFrame(np.random.default_rng(1).normal(0, 1, P.shape), index=P.index, columns=P.columns)
    w = q.neutral_weights(sig, P, Q).iloc[:-1]
    beta = q.market_beta(P, mask).shift(1).clip(lower=0.1)
    mondays = [t for t in w.index[w.index.dayofweek == 0] if w.loc[t].abs().sum() > 0]
    assert len(mondays) > 20
    for t in mondays[-10:]:
        assert (w.loc[t] * beta.loc[t]).sum() == pytest.approx(0.0, abs=1e-9)
        assert (w.loc[t].abs() * q._vol(P).loc[t]).sum() == pytest.approx(0.01)
        assert w.loc[t].gt(0).any() and w.loc[t].lt(0).any()
    changed = w.diff().abs().sum(axis=1)
    moved = changed[changed > 1e-12].index
    assert all(d.dayofweek == 0 for d in moved)
    late = q.neutral_weights(sig, P, Q, delay=1)
    first, first_late = w.abs().sum(axis=1).gt(0).idxmax(), late.abs().sum(axis=1).gt(0).idxmax()
    assert first_late == first + pd.Timedelta(days=1)


def test_the_neutral_book_shorts_a_low_signal_and_longs_a_high_one():
    P, Q, F = world(300, 30)
    sig = pd.DataFrame(0.0, index=P.index, columns=P.columns)
    for i, c in enumerate(P.columns):
        sig[c] = float(i)
    w = q.neutral_weights(sig, P, Q).iloc[-2]
    live = w[w != 0]
    assert w[P.columns[-1]] > 0 and w[P.columns[0]] < 0 and len(live) >= 10


def test_a_coin_moving_against_the_market_cannot_blow_up_the_book():
    P, Q, F = world(400, 40)
    r = np.log(P).diff().fillna(0.0)
    mkt = r.drop(columns=["C01USDT"]).mean(axis=1)
    P["C01USDT"] = 100 * np.exp((-mkt + 0.001 * np.random.default_rng(1).normal(0, 1, len(mkt))).cumsum())       # a beta below zero
    sig = pd.DataFrame(0.0, index=P.index, columns=P.columns)
    for i, c in enumerate(P.columns):
        sig[c] = float(i)
    sig["C01USDT"] = 1e6                                                                # so it sits on the long side, where it would cancel the beta it is meant to add
    mask = q.eligible(P, Q, q.TOP)[0]
    assert q.market_beta(P, mask).iloc[-5]["C01USDT"] < 0
    beta = q.market_beta(P, mask).shift(1).clip(lower=0.1)
    w = q.neutral_weights(sig, P, Q).iloc[:-1]
    t = [d for d in w.index[w.index.dayofweek == 0] if w.loc[d].abs().sum() > 0][-1]
    assert (w.loc[t] * beta.loc[t]).sum() == pytest.approx(0.0, abs=1e-9) and w.at[t, "C01USDT"] > 0


def test_the_final_model_never_sees_a_label_past_its_embargo(monkeypatch):
    P, Q, F = world(500, 30)
    seen = []
    real = q._stack
    monkeypatch.setattr(q, "_stack", lambda X, y, days, mask: (seen.append(days.max()), real(X, y, days, mask))[1])
    q.train_final(P, Q, F, model=small_model)
    assert seen[0] == P.index[-1] - pd.Timedelta(days=q.EMBARGO_DAYS)


def test_a_frozen_model_is_trained_once(tmp_path):
    calls = []

    def train():
        calls.append(1)
        P, Q, F = world(300, 30)
        return q.train_final(P, Q, F, model=small_model)
    p = tmp_path / "m.joblib"
    a = q.frozen_model(p, train)
    b = q.frozen_model(p, train)
    assert len(calls) == 1 and p.exists() and type(a) is type(b)


def live_panel(days=200, coins=70):
    P, Q, F = world(days, coins)
    P = P.rename(columns={"BTCUSDT": "BTC"})
    Q, F = Q.rename(columns={"BTCUSDT": "BTC"}), F.rename(columns={"BTCUSDT": "BTC"})
    return P, Q, F


def test_the_live_signal_uses_only_what_the_model_may_trade_and_cannot_see_ahead():
    Pt, Qt, Ft = world(400, 60)
    m = q.train_final(Pt, Qt, Ft, model=small_model)
    P, V, F = live_panel()
    s = q.live_signal(m, P, V, F)
    assert s.notna().sum(axis=1).max() <= q.TOP and s.iloc[-1].notna().sum() > 10
    P2 = P.copy()
    P2.iloc[150:] *= 2.0
    pd.testing.assert_frame_equal(s.iloc[:150], q.live_signal(m, P2, V, F).iloc[:150])


def test_a_live_book_is_not_closed_by_having_no_price_yet_for_tomorrow():
    P, V, F = live_panel()
    sig = pd.DataFrame(np.random.default_rng(1).normal(0, 1, P.shape), index=P.index, columns=P.columns)
    assert q.neutral_weights(sig, P, V).iloc[-1].abs().sum() == 0
    assert q.neutral_weights(sig, P, V, live=True).iloc[-1].abs().sum() > 0
    gone = P.copy()
    gone.iloc[-1, 5] = np.nan
    assert q.neutral_weights(sig, gone, V, live=True).iloc[-1, 5] == 0

