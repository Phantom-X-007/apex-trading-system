"""apex/carry_timing.py on synthetic data only: the tranche arithmetic, the live one-day signal lag, nothing read ahead, costs per tranche
trade, the bar, and the holdout opened at most once."""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from apex import cap_study as cs
from apex import carry_timing as ct
from apex.fund import hl_shadow as hs
from tests.test_cap_study import _poison, synth


@pytest.fixture(scope="module")
def data():
    return synth(days=200, seed=3)


def _on(idx: pd.DatetimeIndex, day: int) -> pd.Series:
    return pd.Series(idx.dayofweek == day, index=idx)


def _warm(tgt: pd.DataFrame) -> int:
    """The first row with a target. Before it a row is all NaN (too few names), and carry_weights then keeps the tranche it had (0 here)."""
    ok = tgt.notna().all(axis=1).to_numpy()
    first = int(np.argmax(ok))
    assert ok[first:].all() and first < 40
    return first


# ------------------------------------------------------------------------------------------------ tranches
def test_each_tranche_is_a_seventh_of_the_target_refreshed_on_its_own_weekday(data):
    P, V = data["P"], data["V"]
    sig = ct.signal_of(data)
    tgt = ct.target_weights(sig, P, V)
    seven = ct.tranche_weights(sig, P, V, ct.SEVEN)
    single = {d: hs.carry_weights(sig, P, V, days=(d,)) for d in range(7)}
    assert (seven.abs().sum(axis=1) > 0).sum() > 150
    idx = P.index
    first = _warm(tgt)
    for i in range(first + 7, len(idx)):
        t = idx[i]
        want = 0.0
        for d in range(7):
            last = idx[(idx <= t) & (idx.dayofweek == d)][-1]          # tranche d holds the target of its own latest weekday
            want = want + tgt.loc[last] / 7
            assert np.allclose(single[d].loc[t], tgt.loc[last])
        assert np.allclose(seven.loc[t], want)
        # on day t only the tranche of t's weekday is refreshed: the book moves by a seventh of that tranche's change
        own = t.dayofweek
        assert np.allclose(seven.loc[t] - seven.loc[idx[i - 1]], (tgt.loc[t] - tgt.loc[idx[i - 7]]) / 7)
        assert np.allclose(single[own].loc[t] - single[own].loc[idx[i - 1]], tgt.loc[t] - tgt.loc[idx[i - 7]])
    # a seventh each: the seven-tranche book's gross is at most the mean of the tranches' gross
    assert (seven.abs().sum(axis=1) <= sum(single[d].abs().sum(axis=1) for d in range(7)) / 7 + 1e-12).all()


def test_scheduled_copy_matches_carry_weights_itself(data):
    P, V = data["P"], data["V"]
    sig = ct.signal_of(data)
    tgt = ct.target_weights(sig, P, V)
    assert np.array_equal(ct.scheduled(tgt, P, _on(P.index, 0)).to_numpy(), hs.carry_weights(sig, P, V).to_numpy())
    seven = sum(ct.scheduled(tgt, P, _on(P.index, d)) for d in range(7)) / 7
    assert np.allclose(seven.to_numpy(), hs.carry_weights(sig, P, V, days=ct.SEVEN).to_numpy(), atol=1e-15)
    # a coin whose price stops is dropped the first day without one, as carry_weights' forward rule does
    P2 = P.copy()
    P2.iloc[150:, 4] = np.nan
    assert np.array_equal(ct.scheduled(ct.target_weights(sig, P2, V), P2, _on(P.index, 0)).to_numpy(), hs.carry_weights(sig, P2, V).to_numpy())


def test_random_weekday_control_is_one_rebalance_a_week_drawn_from_the_date_alone(data):
    idx = data["P"].index
    s = ct.random_schedule(idx, 0)
    weeks = (idx - pd.to_timedelta(idx.dayofweek, unit="D"))
    full = pd.Series(1, index=idx).groupby(weeks).transform("size") == 7
    assert (s[full].groupby(weeks[full]).sum() == 1).all()
    assert s.equals(ct.random_schedule(idx, 0))                                  # deterministic
    assert ct.random_schedule(idx[:90], 0).equals(s.iloc[:90])                   # the same weeks get the same day whatever span is loaded
    assert not s.equals(ct.random_schedule(idx, 1))
    days = pd.Series(idx.dayofweek, index=idx)[s]
    assert days.nunique() > 3                                                    # not stuck on one weekday


# ------------------------------------------------------------------------------------------------ the live signal lag, no look-ahead
def test_signal_is_the_live_forms_exactly(data):
    BF = data["BF"]
    want = -BF.rolling(7, min_periods=5).sum().shift(1)                          # hl_shadow.refresh_carry: known = B.rolling(7, 5).sum().shift(1)
    assert np.allclose(ct.signal_of(data).to_numpy(), want.reindex_like(data["P"]).to_numpy(), equal_nan=True)


def test_funding_of_day_t_first_moves_the_tranche_of_day_t_plus_one(data):
    P, V = data["P"], data["V"]
    idx = P.index
    t0 = idx[(idx.dayofweek == 2) & (idx > idx[120])][0]                        # a Wednesday
    bf = data["BF"].copy()
    bf.loc[t0] = bf.loc[t0] * -40.0                                              # rearranges the ranking
    a, b = ct.signal_of(data), ct.signal_of({**data, "BF": bf})
    assert np.allclose(a.loc[:t0].to_numpy(), b.loc[:t0].to_numpy(), equal_nan=True)          # not known at t0's close
    s7a, s7b = ct.tranche_weights(a, P, V, ct.SEVEN), ct.tranche_weights(b, P, V, ct.SEVEN)
    assert np.array_equal(s7a.loc[:t0].to_numpy(), s7b.loc[:t0].to_numpy())
    t1 = t0 + pd.Timedelta(days=1)                                               # Thursday: its tranche is the first to see it, one day late
    assert not np.allclose(s7a.loc[t1], s7b.loc[t1])
    thu_a, thu_b = hs.carry_weights(a, P, V, days=(3,)), hs.carry_weights(b, P, V, days=(3,))
    assert np.allclose(s7b.loc[t1] - s7a.loc[t1], (thu_b.loc[t1] - thu_a.loc[t1]) / 7)
    ma, mb = ct.tranche_weights(a, P, V, ct.MONDAY), ct.tranche_weights(b, P, V, ct.MONDAY)
    nxt = idx[(idx > t0) & (idx.dayofweek == 0)][0]
    assert np.array_equal(ma.loc[:nxt - pd.Timedelta(days=1)].to_numpy(), mb.loc[:nxt - pd.Timedelta(days=1)].to_numpy())
    assert not np.allclose(ma.loc[nxt], mb.loc[nxt])                             # the Monday book sees it at the next Monday's close


def _shuffle_after(d: dict, after: pd.Timestamp, seed: int = 4) -> dict:
    rng = np.random.default_rng(seed)
    out = {"bars": d["bars"]}
    late = d["P"].index > after
    order = rng.permutation(int(late.sum()))
    for k, v in d.items():
        if k == "bars":
            continue
        v = v.copy()
        v.loc[late] = v.loc[late].to_numpy()[order]
        out[k] = v
    return out


@pytest.mark.parametrize("spoil", ["poison", "shuffle"])
def test_future_data_changes_nothing_before_it(data, spoil):
    idx = data["P"].index
    t, start, end = idx[140], idx[60], idx[-1]
    bad = _poison(data, t) if spoil == "poison" else _shuffle_after(data, t)
    P, P2 = data["P"], bad["P"]
    sched = ct.random_schedule(idx, 2)
    for days in (ct.MONDAY, ct.SEVEN, None):
        if days is None:                                                         # the control's weights
            wa = ct.scheduled(ct.target_weights(ct.signal_of(data), P, data["V"]), P, sched)
            wb = ct.scheduled(ct.target_weights(ct.signal_of(bad), P2, bad["V"]), P2, sched)
            pa, pb = ct.book_prep(data, w=wa), ct.book_prep(bad, w=wb)
        else:
            pa, pb = ct.book_prep(data, days), ct.book_prep(bad, days)
        for k in ("w", "scale"):
            assert np.allclose(pa[k].loc[:t].to_numpy(), pb[k].loc[:t].to_numpy(), equal_nan=True), (days, k)
        oa, ob = {}, {}
        sa, sb = ct.replay(pa, start, end, weights_out=oa), ct.replay(pb, start, end, weights_out=ob)
        assert np.allclose(sa.loc[:t, "ret"], sb.loc[:t, "ret"]) and np.allclose(oa["weights"].loc[:t], ob["weights"].loc[:t])
        assert not np.allclose(sa.loc[t:, "ret"].iloc[2:], sb.loc[t:, "ret"].iloc[2:])     # the change did reach the later days


# ------------------------------------------------------------------------------------------------ costs
def test_each_tranche_trade_is_charged_on_its_own_day(data):
    P, V = data["P"], data["V"]
    sig = ct.signal_of(data)
    seven = ct.tranche_weights(sig, P, V, ct.SEVEN)
    tgt = ct.target_weights(sig, P, V)
    flat = pd.DataFrame(100.0, index=P.index, columns=P.columns)
    zero = flat * 0.0
    net = cs.sleeve_net(seven, flat, V, zero)                                    # no price move, no funding: the net is minus the cost
    bp = cs.cost_bp(V).reindex_like(seven) * 1e-4
    assert np.allclose(-net, (seven.diff().abs().fillna(0.0) * bp).sum(axis=1))
    first = _warm(tgt)
    for i in range(first + 7, len(P.index)):                                             # and that cost is a seventh of the day's own tranche change
        t = P.index[i]
        own = ((tgt.loc[t] - tgt.loc[P.index[i - 7]]).abs() / 7 * bp.loc[t]).sum()
        assert -net.loc[t] == pytest.approx(own, abs=1e-15)
    assert (-net.iloc[first + 7:] > 0).mean() > 0.9                                      # something trades nearly every day


def test_replay_charges_every_trade_at_its_coins_cost(data):
    prep = ct.book_prep(data, ct.SEVEN)
    flat = pd.DataFrame(100.0, index=prep["P"].index, columns=prep["P"].columns)
    p = {**prep, "P": flat, "F": flat * 0.0}                                     # weights as built, but nothing moves: the return is minus the cost
    idx = flat.index
    wo: dict = {}
    sim = ct.replay(p, idx[60], idx[-1], weights_out=wo)
    W = wo["weights"].to_numpy()
    prev = np.vstack([np.zeros(W.shape[1]), W[:-1]])
    bp = prep["bp"].reindex(index=sim.index, columns=wo["weights"].columns).to_numpy() * 1e-4
    assert np.allclose(sim["ret"].to_numpy(), -(np.abs(W - prev) * bp).sum(axis=1), atol=1e-12)
    dbl = ct.replay(p, idx[60], idx[-1], cost_mult=2.0)
    assert dbl["ret"].iloc[0] == pytest.approx(2 * sim["ret"].iloc[0])           # the stress doubles the first day's cost exactly
    assert (np.abs(W).max(axis=1) <= ct.CAP + 1e-12).all() and (np.abs(W).sum(axis=1) <= 2.0 + 1e-9).all()


# ------------------------------------------------------------------------------------------------ cap_study unchanged by default
def test_cap_study_default_is_the_monday_book(data):
    a, b = cs.prepare(data), cs.prepare(data, days=(0,))
    assert all(np.allclose(a[k].to_numpy(), b[k].to_numpy(), equal_nan=True) for k in ("w", "scale", "band", "bp"))
    w = hs.carry_weights(cs.carry_signal(data["BF"]).reindex_like(data["P"]), data["P"], data["V"])
    c = cs.prepare(data, w=w)
    assert np.allclose(a["w"].to_numpy(), c["w"].to_numpy()) and np.allclose(a["scale"].to_numpy(), c["scale"].to_numpy())
    assert ct.CAP == 0.05 and ct.MULT == 3.0 and ct.SEVEN == (0, 1, 2, 3, 4, 5, 6)


# ------------------------------------------------------------------------------------------------ the bar
def _m(seven=0.9, monday=0.3, ctrl=0.5, dbl=0.4, dd=0.08, dsr=0.2):
    row = lambda sr, d=0.05: {"sharpe": sr, "max_dd": d, "dsr": dsr, "trials": 302}
    return {"seven": row(seven, dd), "monday": row(monday), "seven_double_cost": row(dbl), "control": {"mean": ctrl}}


def test_the_bar():
    assert ct.verdict(_m())["pass"]
    v = ct.verdict(_m())
    assert not v["firm_dsr_gate_met"] and v["dsr_trials"] == 302
    assert not ct.verdict(_m(seven=0.5))["pass"]                 # must be above 0.5
    assert not ct.verdict(_m(monday=0.95))["pass"]               # must beat the Monday live form
    assert not ct.verdict(_m(ctrl=0.95))["pass"]                 # must reach the random-weekday control's mean
    assert ct.verdict(_m(ctrl=0.9))["pass"]
    assert not ct.verdict(_m(dbl=0.0))["pass"]                   # positive at double cost
    assert not ct.verdict(_m(dd=0.1001))["pass"] and ct.verdict(_m(dd=0.10))["pass"]
    assert ct.verdict(_m(dsr=0.91))["firm_dsr_gate_met"]


# ------------------------------------------------------------------------------------------------ the run and the holdout
@pytest.fixture()
def short(monkeypatch, tmp_path):
    monkeypatch.setattr(cs, "START", pd.Timestamp("2024-03-01"))
    monkeypatch.setattr(cs, "DEV_END", pd.Timestamp("2024-05-15"))
    monkeypatch.setattr(cs, "END", pd.Timestamp("2024-07-18"))
    return tmp_path


def test_development_reads_nothing_of_the_holdout_and_says_it_is_not_evidence(data, short, capsys):
    now = pd.Timestamp("2026-11-21 12:00")
    r1 = ct.run(lambda: data, now=now, reports=short / "a", opened=short / "o.txt", draws=2)
    r2 = ct.run(lambda: _poison(data, cs.DEV_END), now=now, reports=short / "b", opened=short / "o.txt", draws=2)
    assert r1["development"] == r2["development"]
    assert r1["development"]["label"] == ct.NOT_EVIDENCE and r1["holdout_status"] == "locked" and "holdout" not in r1
    assert r1["development"]["seven"]["to"] == "2024-05-15" and not (short / "o.txt").exists()
    saved = json.loads((short / "a" / "carry_timing.json").read_text(encoding="utf-8"))
    assert saved["development"]["seven"]["sharpe"] == r1["development"]["seven"]["sharpe"]
    assert set(saved["development"]["sleeve_1x_raw_sharpe"]) == {"monday", "seven", *ct.DAY_NAMES}
    out = capsys.readouterr().out
    assert "NOT EVIDENCE" in out and "HOLDOUT" not in out


def test_holdout_opens_once_and_a_second_opening_is_refused(data, short, monkeypatch, capsys):
    monkeypatch.setattr(ct, "BUILD_TOL", 1e9)                    # the synthetic Monday sleeve is not the investigation's 0.01
    opened = short / "opened.txt"
    r = ct.run(lambda: data, open_holdout=True, now=pd.Timestamp("2026-11-21"), reports=short, opened=opened, draws=2)
    assert r["holdout_status"] == "opened" and r["holdout"]["seven"]["from"] == "2024-05-16" and r["holdout"]["seven"]["to"] == "2024-07-18"
    assert set(r["verdict"]["conditions"]) == {"seven_sharpe_above_0.5", "seven_above_monday", "seven_at_or_above_control_mean",
                                               "seven_double_cost_above_0", "seven_max_dd_within_10pct"}
    assert opened.read_text(encoding="utf-8").split()[0] == "carry_timing" and len(opened.read_text(encoding="utf-8").splitlines()) == 1
    kept = (short / "carry_timing_holdout.json").read_text(encoding="utf-8")
    assert "sleeve_1x_raw_sharpe" in json.loads(kept)["holdout"] and "tue" not in json.loads(kept)["holdout"]["sleeve_1x_raw_sharpe"]
    calls = []
    monkeypatch.setattr(ct, "measure", lambda *a, **k: calls.append(k.get("since")) or ct_measure(*a, **k))
    r2 = ct.run(lambda: data, open_holdout=True, now=pd.Timestamp("2026-11-21 01:00"), reports=short, opened=opened, draws=2)
    assert r2["holdout_status"].startswith("refused: opened before") and "holdout" not in r2
    assert calls == [None]                                       # only the development replay ran: the holdout was not read again
    assert len(opened.read_text(encoding="utf-8").splitlines()) == 1
    assert (short / "carry_timing_holdout.json").read_text(encoding="utf-8") == kept
    assert "REFUSED" in capsys.readouterr().out


ct_measure = ct.measure


def test_a_failed_build_check_keeps_the_holdout_shut_and_unrecorded(data, short):
    opened = short / "opened.txt"
    r = ct.run(lambda: data, open_holdout=True, now=pd.Timestamp("2026-11-21"), reports=short, opened=opened, draws=2)
    assert not r["build_check"]["ok"] and r["holdout_status"] == "refused: build check failed"
    assert "holdout" not in r and not opened.exists()


def test_cli_accepts_the_queues_reading_name(data, monkeypatch):
    seen = {}
    monkeypatch.setattr(ct, "run", lambda load, open_holdout=False: seen.update(open=open_holdout))
    assert ct.main(["run"], load=lambda: data) == 0 and seen["open"] is False
    assert ct.main(["run", "--open-holdout", "carry_timing"], load=lambda: data) == 0 and seen["open"] is True
    assert ct.main(["run", "--open-holdout"], load=lambda: data) == 0 and seen["open"] is True
    with pytest.raises(SystemExit):
        ct.main(["run", "--open-holdout", "cap_study"], load=lambda: data)
