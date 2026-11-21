"""event_blacklist on made-up prices: no look-ahead, a like-for-like control, costs charged, and a holdout that stays shut."""
import json

import numpy as np
import pandas as pd
import pytest

from apex import event_blacklist as eb
from apex.hl_angles import hl_weights
from apex.hl_hold import vol_scale
from apex.hl_plus import TOP, capped, capped_book
from apex.hl_angles import hl_net

N = 36
IDX = pd.date_range("2023-01-01", "2026-09-30", freq="D")
COINS = [f"C{i:02d}" for i in range(N)]


def world(seed=3):
    rng = np.random.default_rng(seed)
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.03, (len(IDX), N)), axis=0)), index=IDX, columns=COINS)
    V = pd.DataFrame(rng.uniform(2e6, 5e7, P.shape), index=IDX, columns=COINS)
    F = pd.DataFrame(rng.normal(0, 2e-4, P.shape), index=IDX, columns=COINS)
    sig = pd.DataFrame(rng.normal(0, 1, P.shape), index=IDX, columns=COINS).rolling(20, min_periods=1).mean()
    return {"P": P, "V": V, "F": F}, sig


def events_on(cells):
    e = pd.DataFrame(False, index=IDX, columns=COINS)
    for day, coin in cells:
        e.loc[pd.Timestamp(day), coin] = True
    return e


def many_events(w, k=40, seed=9):
    """Events placed on coins the book is long on, so legs bite."""
    rng = np.random.default_rng(seed)
    longs = np.argwhere(w.loc["2023-07-01":"2026-09-15"].to_numpy() > 0)
    pick = longs[rng.choice(len(longs), k, replace=False)]
    days = w.loc["2023-07-01":"2026-09-15"].index
    return events_on([(days[i], COINS[j]) for i, j in pick])


def test_the_three_event_kinds_are_read_onto_this_venues_names():
    PB = pd.DataFrame(1.0, index=IDX, columns=["AAAUSDT", "BBBUSDT", "1000CCCUSDT", "DDDUSDT"])
    notices = pd.DataFrame({"date": [pd.Timestamp("2024-02-01")], "kind": ["tag"], "coin": ["AAAUSDT"]})
    changes = pd.DataFrame({"date": [pd.Timestamp("2024-03-01"), pd.Timestamp("2024-03-02")], "coin": ["BBBUSDT", "DDDUSDT"],
                            "before": [50, 20], "after": [20, 50]})                          # a raise is no event
    krw = pd.DataFrame(np.nan, index=IDX, columns=["CCC", "DDD"])
    krw.loc["2024-04-01":, "CCC"] = 1.0                                                      # first day on Upbit
    krw.loc[:, "DDD"] = 1.0                                                                  # there when the record starts: no event
    e = eb.event_days(notices, changes, krw, PB, IDX, ["AAA", "BBB", "kCCC", "DDD"])
    assert e.loc["2024-02-01", "AAA"] and e.loc["2024-03-01", "BBB"] and e.loc["2024-04-01", "kCCC"]
    assert int(e.to_numpy().sum()) == 3 and not e["DDD"].any()


def test_a_suspension_covers_the_event_close_and_thirteen_more():
    S = eb.suspended(events_on([("2024-05-10", "C01")]))
    on = S.index[S["C01"]]
    assert on[0] == pd.Timestamp("2024-05-10") and len(on) == 14 and on[-1] == pd.Timestamp("2024-05-23")


def test_only_long_legs_are_suspended_and_their_weight_goes_to_nobody():
    D, sig = world()
    w = hl_weights(sig, D, top=TOP)
    ev = many_events(w)
    k = eb.keep_mask(w, eb.suspended(ev))
    assert (w.where(~k, 0.0) > 0).sum().sum() > 0 and (w.where(~k, 0.0) < 0).sum().sum() == 0        # shorts are never touched
    pos = capped(w, vol_scale(hl_net(w, D)[0]))                                                     # carry_cap's own positions
    kept = pos.where(k, 0.0)
    assert np.allclose(kept.where(k).fillna(0.0), pos.where(k).fillna(0.0))                       # every other position is exactly carry_cap's
    r = capped_book(w, D, 1.0, k)[0]
    assert np.allclose(r, hl_net(kept, D)[0].reindex(r.index))


def test_no_decision_reads_a_price_or_an_event_after_its_day():
    D, sig = world()
    t = pd.Timestamp("2024-09-01")
    w = hl_weights(sig, D, top=TOP)
    ev = many_events(w)
    B1 = eb.books(sig, D, ev)
    D2 = {k: v.copy() for k, v in D.items()}
    D2["P"].loc[t + pd.Timedelta(days=1):] *= np.exp(np.random.default_rng(1).normal(0, 0.2, D2["P"].loc[t + pd.Timedelta(days=1):].shape))
    D2["V"].loc[t + pd.Timedelta(days=1):] *= 3.0
    sig2 = sig.copy()
    sig2.loc[t + pd.Timedelta(days=1):] = -sig2.loc[t + pd.Timedelta(days=1):]
    ev2 = ev.copy()
    ev2.loc[t + pd.Timedelta(days=1):, :] = True                                                   # every coin warned after t
    B2 = eb.books(sig2, D2, ev2)
    assert B1["w"].loc[:t].equals(B2["w"].loc[:t]) and B1["S"].loc[:t].equals(B2["S"].loc[:t])
    for k in ("base", "rule", "late", "double"):
        pd.testing.assert_series_equal(B1[k].loc[:t], B2[k].loc[:t])


def test_the_control_suspends_as_many_long_legs_on_the_same_days_among_the_books_longs():
    D, sig = world()
    w = hl_weights(sig, D, top=TOP)
    S = eb.suspended(many_events(w))
    real = eb.legs(w, S)
    keep, placed = eb.control_keep(w, S, np.random.default_rng(0))
    assert placed == len(real) > 20
    off = ~keep.to_numpy()
    Sv = S.to_numpy()
    assert not (off & Sv).any()                                                                    # never a coin an event suspends
    assert (w.to_numpy()[off] > 0).all()                                                           # only long legs
    starts = sorted(t0 for _, t0, _e in real)
    first_off = sorted(int(np.flatnonzero(off[:, j])[0]) for j in range(off.shape[1]) if off[:, j].any())
    assert set(first_off) <= set(starts)                                                           # each control leg starts on a real leg's day
    assert abs(off.sum() - (eb.keep_mask(w, S).to_numpy() == False).sum()) < 0.5 * off.sum()    # about as many suspended days


def test_costs_are_charged_and_double_cost_is_twice():
    D, sig = world()
    B = eb.books(sig, D, many_events(hl_weights(sig, D, top=TOP)))
    free, one, two = B["free"], B["rule"], B["double"]
    assert B["trades"] > 0 and one.sum() < free.sum()
    assert np.allclose((free - one).to_numpy(), (one - two).to_numpy())


def _fake_load():
    D, sig = world()
    return D, sig, many_events(hl_weights(sig, D, top=TOP))


def test_the_holdout_is_refused_unless_development_passed(tmp_path, monkeypatch):
    monkeypatch.setattr(eb, "CONTROL_DRAWS", 3)
    opened = tmp_path / "opened.txt"
    monkeypatch.setattr(eb, "passes", lambda *a, **k: False)
    with pytest.raises(SystemExit):
        eb.run(True, load=_fake_load, reports=tmp_path, opened=opened)
    assert not opened.exists()
    rep = json.loads(next(tmp_path.glob("event_blacklist_*.json")).read_text())
    assert rep["holdout"].startswith("refused") and rep["development"]["pass"] is False
    monkeypatch.setattr(eb, "passes", lambda *a, **k: True)
    rep = eb.run(True, load=_fake_load, reports=tmp_path / "b", opened=opened, now=pd.Timestamp("2026-11-20 12:00", tz="UTC"))
    assert opened.read_text().split() == ["event_blacklist"] and rep["holdout"]["period"] == list(eb.HL_HOLD)
    assert (tmp_path / "b" / "event_blacklist_20261120T120000Z.json").exists()


def test_development_alone_never_reads_the_holdout_period(tmp_path, monkeypatch):
    rep = eb.run(False, load=_fake_load, reports=tmp_path, opened=tmp_path / "o.txt")
    assert "holdout" not in rep and not (tmp_path / "o.txt").exists()


def test_the_bar_is_as_registered():
    ok = dict(sr=2.0, base_sr=1.5, recorded=1.52, ann=0.2, base_ann=0.2, late=0.1, double=0.1, ctrl_mean=1.0, ctrl_sd=0.4, n_legs=20)
    assert eb.passes(**ok)
    for k, v in (("sr", 1.52), ("ann", 0.19), ("late", 0.0), ("double", -0.1), ("ctrl_mean", 1.2), ("n_legs", 19), ("base_sr", 2.0)):
        assert not eb.passes(**{**ok, k: v}), k


@pytest.mark.parametrize("argv,opened", [(["run"], False), (["run", "--open-holdout"], True), (["run", "--open-holdout", "event_blacklist"], True)])
def test_the_command_line_and_the_research_queues_form_both_parse(monkeypatch, argv, opened):
    monkeypatch.setattr(eb, "run", lambda o: {"open": o})
    assert eb.main(argv) == {"open": opened}
