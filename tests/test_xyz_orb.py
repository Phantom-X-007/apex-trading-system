"""xyz_orb on synthetic bars: no network."""
import json

import numpy as np
import pandas as pd
import pytest

from apex import xyz_orb as o

DAY = pd.Timestamp("2026-11-17")          # a Tuesday, winter time: the open is 14:30 UTC
COIN = "xyz:TSLA"


def session(day=DAY, px=100.0, n=None):
    st = o.session_times(day)
    n = n or int((st["close"] - st["open"]) / o.BAR)
    idx = pd.date_range(st["open"], periods=n, freq="5min")
    return pd.DataFrame({"o": px, "h": px + 0.1, "l": px - 0.1, "c": px, "v": 1000.0}, index=idx)


def with_range(b, day=DAY, hi=101.0, lo=99.0):
    st = o.session_times(day)
    mid = (hi + lo) / 2
    for i, t in enumerate([st["open"] + k * o.BAR for k in range(3)]):
        b.loc[t, ["o", "h", "l", "c"]] = [mid, hi if i == 1 else mid + 0.01, lo if i == 2 else mid - 0.01, mid]
    return b


def lift(b, start, px):
    """Every bar from start on sits at px, 0.1 either side."""
    b.loc[start:, ["o", "h", "l", "c"]] = [px, px + 0.1, px - 0.1, px]
    return b


def at(day, hh, mm):
    return o._utc(pd.Timestamp(day).date(), hh, mm)


def test_dst_and_early_close():
    assert o.session_times("2026-11-17")["open"] == pd.Timestamp("2026-11-17 14:30")
    assert o.session_times("2026-10-30")["open"] == pd.Timestamp("2026-10-30 13:30")      # before the US clock change on 2026-11-01
    assert o.session_times("2027-03-15")["open"] == pd.Timestamp("2027-03-15 13:30")      # after it on 2027-03-14
    assert o.session_times("2027-03-12")["open"] == pd.Timestamp("2027-03-12 14:30")
    e = o.session_times("2026-11-27")
    assert e["early"] and e["flat_by"] == pd.Timestamp("2026-11-27 17:55") and e["last_entry"] == pd.Timestamp("2026-11-27 17:30")


def test_holidays_and_weekends():
    for d in ("2026-11-26", "2026-12-25", "2027-01-01", "2027-03-26", "2027-07-05", "2026-11-14"):
        assert not o.is_session(d)
    assert o.is_session("2026-11-13") and o.is_session("2026-11-27")
    with pytest.raises(ValueError):
        o.is_session("2028-01-03")
    assert [str(d.date()) for d in o.sessions("2026-11-25", "2026-11-30")] == ["2026-11-25", "2026-11-27", "2026-11-30"]


def test_defined_from_is_first_session_after_registration_and_looks():
    assert o.DEFINED_FROM == pd.Timestamp("2026-11-13") and o.is_session(o.DEFINED_FROM)
    assert o.look_dates() == {28: "2026-12-23", 56: "2027-02-04", 112: "2027-04-27", 182: "2027-08-06"}


def test_opening_range_is_three_bars_high_and_low():
    b = with_range(session())
    r = o.opening_range(b, DAY)
    assert (r["high"], r["low"], r["mid"]) == (101.0, 99.0, 100.0)
    assert r["ntl"] == pytest.approx(3 * 1000 * 100.0)
    assert o.opening_range(b.drop(b.index[1]), DAY) is None


def test_trigger_on_close_not_wick():
    b = with_range(session())
    b.loc[at(DAY, 9, 50), "h"] = 105.0                        # a wick through the high: no trigger
    b.loc[at(DAY, 10, 0), ["h", "c"]] = [101.6, 101.5]        # the 10:00 bar closes above: entry at 10:05 at 101.5
    t = o.trade(b, DAY, 1)
    assert t["status"] == "traded" and t["entry_time"] == at(DAY, 10, 5) and t["entry"] == 101.5
    assert t["stop"] == 100.0 and t["target"] == pytest.approx(103.0)
    b2 = with_range(session())
    b2.loc[at(DAY, 10, 0), "c"] = 101.0                       # a close exactly at the high is not above it
    assert o.trade(b2, DAY, 1)["status"] == "no_trigger"


def test_short_mirror():
    b = lift(with_range(session()), at(DAY, 10, 0), 98.5)
    b.loc[at(DAY, 9, 55), ["l", "c"]] = [98.4, 98.5]
    t = o.trade(b, DAY, -1)
    assert t["entry"] == 98.5 and t["stop"] == 100.0 and t["target"] == pytest.approx(97.0)
    b.loc[at(DAY, 10, 30), "l"] = 96.9
    assert o.trade(b, DAY, -1)["reason"] == "target"


def test_stop_first_when_one_bar_touches_both():
    b = with_range(session())
    b.loc[at(DAY, 10, 0), ["h", "c"]] = [101.6, 101.5]
    b.loc[at(DAY, 10, 5):, ["o", "h", "l", "c"]] = [101.5, 101.6, 101.4, 101.5]
    b.loc[at(DAY, 11, 0), ["h", "l"]] = [103.5, 99.5]         # touches the target 103 and the stop 100 in one bar
    t = o.trade(b, DAY, 1)
    assert t["reason"] == "stop" and t["exit"] == 100.0 and t["gross_R"] == pytest.approx(-1.0)


def test_gap_through_stop_fills_at_open():
    b = with_range(session())
    b.loc[at(DAY, 10, 0), ["h", "c"]] = [101.6, 101.5]
    b.loc[at(DAY, 10, 5):, ["o", "h", "l", "c"]] = [101.5, 101.6, 101.4, 101.5]
    b.loc[at(DAY, 11, 0), ["o", "h", "l", "c"]] = [99.0, 99.2, 98.8, 99.0]
    assert o.trade(b, DAY, 1)["exit"] == 99.0


def test_flat_at_1555():
    b = with_range(session())
    b.loc[at(DAY, 10, 0), ["h", "c"]] = [101.6, 101.5]
    b.loc[at(DAY, 10, 5):, ["o", "h", "l", "c"]] = [101.5, 101.6, 101.4, 101.5]
    b.loc[at(DAY, 15, 50), "c"] = 102.0
    b.loc[at(DAY, 15, 55), ["h", "c"]] = [110.0, 110.0]      # after the flat-by time: never seen
    t = o.trade(b, DAY, 1)
    assert t["reason"] == "flat" and t["exit"] == 102.0 and t["exit_time"] == at(DAY, 15, 55)


def test_no_entry_after_1530_and_gap_before_trigger_and_tight_risk():
    b = with_range(session())
    b.loc[at(DAY, 15, 30), ["h", "c"]] = [101.6, 101.5]       # closes at 15:35: too late
    assert o.trade(b, DAY, 1)["status"] == "no_trigger"
    b = with_range(session())
    b.loc[at(DAY, 15, 25), ["h", "c"]] = [101.6, 101.5]       # closes at 15:30: allowed
    assert o.trade(b, DAY, 1)["entry_time"] == at(DAY, 15, 30)
    g = with_range(session()).drop(at(DAY, 9, 50))
    g.loc[at(DAY, 10, 0), ["h", "c"]] = [101.6, 101.5]
    assert o.trade(g, DAY, 1)["status"] == "gap"
    tight = with_range(session(), hi=100.03, lo=99.99)
    tight.loc[at(DAY, 10, 0), ["h", "c"]] = [100.05, 100.04]
    assert o.trade(tight, DAY, 1)["status"] == "risk_too_tight"


def test_cost_and_funding_and_eligibility():
    b = lift(with_range(session()), at(DAY, 10, 5), 101.5)
    b.loc[at(DAY, 10, 0), ["h", "c"]] = [101.6, 101.5]
    b.loc[at(DAY, 11, 0), "h"] = 103.1
    costs = pd.DataFrame({"med_usd": [5e6, 5e5], "fee_bp": [0.9, 0.9], "slip_bp": [3.0, 1.0]}, index=[COIN, "xyz:AAPL"])
    rates = pd.Series(0.0001, index=pd.date_range("2026-11-17", periods=48, freq="h"))
    spread = pd.Series({COIN: 1.0, "xyz:AAPL": 0.5})
    rows = o.score_day(DAY, {COIN: b, "xyz:AAPL": b}, costs, [COIN, "xyz:AAPL"], spread, lambda c: rates)
    t = rows[(rows["coin"] == COIN) & (rows["cell"] == "long")].iloc[0]
    assert t["reason"] == "target" and t["cost_bp"] == pytest.approx(2 * (0.9 + 3.0))
    assert t["funding_bp"] == pytest.approx(-1.0)              # entry 10:05 ET, exit 11:05 ET: the 16:00 UTC settlement, 1 bp, a long pays
    gross = (103.0 / 101.5 - 1) * 1e4
    assert t["net_bp"] == pytest.approx(gross - 7.8 - 1.0)
    assert t["net_R"] == pytest.approx(t["net_bp"] / ((101.5 - 100.0) / 101.5 * 1e4))
    assert rows.loc[rows["coin"] == "xyz:AAPL", "why"].iloc[0] == "volume"
    wide = o.score_day(DAY, {COIN: b}, costs, [COIN], pd.Series({COIN: 3.5}))
    assert wide.loc[wide["coin"] == COIN, "why"].iloc[0] == "spread"
    thin = b.copy()
    thin["v"] = 10.0                                          # the range trades $3,000: under the $20,000 floor
    assert o.score_day(DAY, {COIN: thin}, costs, [COIN], spread).loc[lambda r: r["coin"] == COIN, "why"].iloc[0] == "range_notional"


def test_cost_table_uses_hl_xyz_model():
    idx = pd.date_range("2026-10-01", periods=40, freq="D")
    names = [f"xyz:S{i}" for i in range(35)]
    Q = pd.DataFrame({n: 1e7 - i * 1e5 for i, n in enumerate(names)}, index=idx)
    growth = pd.Series({n: i != 0 for i, n in enumerate(names)})
    c = o.cost_table("2026-11-05", d={"Q": Q, "growth": growth})
    assert c.at["xyz:S0", "fee_bp"] == 9.0 and c.at["xyz:S1", "fee_bp"] == 0.9
    assert (c.at["xyz:S5", "slip_bp"], c.at["xyz:S20", "slip_bp"], c.at["xyz:S34", "slip_bp"]) == (1.0, 3.0, 8.0)


def test_forward_refuses_before_defined_from_and_scores_once(tmp_path):
    assert o.forward("2026-11-12", state=tmp_path)["status"] == "before_defined_from"
    d = pd.Timestamp("2026-11-13")
    b = with_range(session(d), d)
    b.loc[at(d, 10, 0), ["h", "c"]] = [101.6, 101.5]
    st = o.session_times(d)
    tape = tmp_path / "tape"
    (tape / "bbo" / "2026-11-13").mkdir(parents=True)
    ms = np.arange(int(st["open"].timestamp() * 1000), int(st["or_end"].timestamp() * 1000), 1000)
    pd.DataFrame({"time": ms, "coin": COIN, "bid": 99.995, "bid_sz": 1.0, "ask": 100.005, "ask_sz": 1.0}).to_csv(tape / "bbo" / "2026-11-13" / f"{st['open']:%H}.csv.gz", index=False)
    costs = pd.DataFrame({"med_usd": [5e6], "fee_bp": [0.9], "slip_bp": [1.0]}, index=[COIN])
    calls = []

    def fetch(c, a, z):
        calls.append(c)
        return b if c == COIN else pd.DataFrame(columns=list("ohlcv"))

    now = pd.Timestamp("2026-11-13 22:00")
    assert o.forward(d, state=tmp_path, tape=tape, now=pd.Timestamp("2026-11-13 20:00"), fetch=fetch, costs=costs, listed=[COIN])["status"] == "not_finished"
    r = o.forward(d, state=tmp_path, tape=tape, now=now, fetch=fetch, costs=costs, listed=[COIN])
    assert r["status"] == "scored" and r["long_trades"] == 1 and r["short_trades"] == 0
    n = len(calls)
    again = o.forward(d, state=tmp_path, tape=tape, now=now, fetch=fetch, costs=costs, listed=[COIN])
    assert again == r and len(calls) == n and len(o.journal(tmp_path)) == 1
    assert "1 sessions scored" in o.status_line(tmp_path, now) and "bp" not in o.status_line(tmp_path, now)
    t = o.tick(now=pd.Timestamp("2026-11-12 23:00"), state=tmp_path)
    assert t["status"] == "before_defined_from"


def test_forward_waits_for_tape(tmp_path):
    r = o.forward("2026-11-13", state=tmp_path, tape=tmp_path / "none", now=pd.Timestamp("2026-11-13 22:00"), listed=[COIN])
    assert r["status"] == "waiting_tape" and not o.journal(tmp_path)


def test_verdicts_only_at_looks(tmp_path):
    for i, day in enumerate(o.sessions(o.DEFINED_FROM, "2026-12-31")[:30]):
        o._append(tmp_path, {"day": str(day.date()), "status": "scored", "long_bp": 5.0 + (i % 3), "short_bp": -1.0 + (i % 2)})
    v = o.verdicts(tmp_path)
    assert list(v["looks"]) == [28] and v["looks"][28]["long"]["verdict"] == "CANDIDATE" and v["looks"][28]["short"]["verdict"] == "NOT_YET"


def _pool_state(tmp_path, n=25, seed=3):
    rng = np.random.default_rng(seed)
    days = [d for d in pd.bdate_range("2026-09-01", "2026-11-16") if o.is_session(d) and not o.session_times(d)["early"]][-n:]
    for d in days:
        b = session(d)
        r = rng.normal(0, 0.001, len(b))
        c = 100 * np.exp(np.cumsum(r))
        b["c"], b["o"] = c, np.r_[100, c[:-1]]
        b["h"], b["l"] = np.maximum(b["o"], b["c"]) * 1.0005, np.minimum(b["o"], b["c"]) * 0.9995
        o.save_bars(tmp_path, d, {COIN: b}, "test")
    return days


def test_timemachine_seed_reproducible_and_labelled(tmp_path):
    _pool_state(tmp_path)
    b = with_range(session())
    b.loc[at(DAY, 10, 0), ["h", "c"]] = [101.6, 101.5]
    a = o.timemachine(COIN, DAY, state=tmp_path, bars=b, replays=2000)
    z = o.timemachine(COIN, DAY, state=tmp_path, bars=b, replays=2000)
    assert a["diagnostic"] and a["status"] == "ok" and a == z and a["pool_sessions"] == 25
    assert a["target_first"] + a["stop_first"] + a["neither"] == pytest.approx(1.0)
    other = o.timemachine(COIN, DAY, state=tmp_path, bars=b, replays=2000, seed=20)
    assert other["target_first"] != a["target_first"] or other["mean_R"] != a["mean_R"]
    assert o.timemachine(COIN, DAY, state=tmp_path, bars=b, replays=10, min_sessions=30)["status"].startswith("pool too small")


def test_missing_exit_bar_is_unknown_not_an_early_flat_or_later_win():
    b = lift(with_range(session()), at(DAY, 10, 0), 101.5)
    b.loc[at(DAY, 11, 0), "h"] = 103.1
    assert o.trade(b.drop(at(DAY, 10, 30)), DAY, 1)["status"] == "incomplete_exit"
    assert o.trade(b.loc[:at(DAY, 10, 0)], DAY, 1)["status"] == "incomplete_exit"
    # Data after a resolved exit cannot alter its result.
    assert o.trade(b.drop(at(DAY, 11, 30)), DAY, 1)["reason"] == "target"
    with pytest.raises(ValueError, match="side"):
        o.trade(b, DAY, 0)


@pytest.mark.parametrize("side", [1, -1])
def test_funding_boundaries_and_missing_values(side):
    entry, exit_t = at(DAY, 10, 0), at(DAY, 12, 0)
    rates = pd.Series([99.0, 0.0001, 0.0002], index=pd.date_range(entry, exit_t, freq="h"))
    bp, missing = o.funding_bp(rates, side, entry, exit_t)
    assert bp == pytest.approx(-side * 3.0) and missing == 0
    rates.iloc[1] = np.inf
    assert o.funding_bp(rates, side, entry, exit_t)[1] == 1


def forward_fixture(monkeypatch, tmp_path):
    b = lift(with_range(session()), at(DAY, 10, 0), 101.5)
    costs = pd.DataFrame({"med_usd": [5e6], "fee_bp": [0.9], "slip_bp": [1.0]}, index=[COIN])
    monkeypatch.setattr(o, "quote_spread", lambda *a: pd.Series({COIN: 0.5}))
    monkeypatch.setattr(o, "_rates_file", lambda *a: None)
    kw = dict(state=tmp_path, tape=tmp_path / "tape", root=tmp_path / "xyz",
              now=pd.Timestamp("2026-11-17 22:00"), costs=costs, listed=[COIN], fetch=lambda *a: b)
    return b, kw


def test_forward_waits_for_missing_funding_then_fills_internal_holes(monkeypatch, tmp_path):
    b, kw = forward_fixture(monkeypatch, tmp_path)
    hours = pd.date_range(at(DAY, 10, 0), at(DAY, 15, 0), freq="h")
    partial = pd.Series(0.0001, index=hours).drop(at(DAY, 12, 0))
    monkeypatch.setattr(o, "_rates_file", lambda *a: partial)
    assert o.forward(DAY, **kw)["status"] == "waiting_funding"
    assert not o.journal(tmp_path) and not (tmp_path / "trades").exists()
    fetched = []

    def funding(c, start):
        fetched.append(c)
        return pd.DataFrame({"rate": 0.0001}, index=hours)

    result = o.forward(DAY, funding_fetch=funding, **kw)
    assert result["status"] == "scored" and fetched == [COIN]
    assert len(o.journal(tmp_path)) == 1


def test_forward_retries_incomplete_exit_bars(monkeypatch, tmp_path):
    b, kw = forward_fixture(monkeypatch, tmp_path)
    missing = b.drop(at(DAY, 10, 30))
    kw["fetch"] = lambda *a: missing
    assert o.forward(DAY, **kw)["status"] == "waiting_exit_bars"
    assert not o.journal(tmp_path)
    # An incomplete stored session must not permanently prevent a repaired fetch.
    kw["fetch"] = lambda *a: b
    kw["funding_fetch"] = lambda *a: pd.DataFrame({"rate": 0.0}, index=pd.date_range(at(DAY, 10, 0), at(DAY, 15, 0), freq="h"))
    assert o.forward(DAY, **kw)["status"] == "scored"


def test_session_fetch_failure_does_not_cache_partial_universe(tmp_path):
    def fetch(coin, *a):
        if coin != COIN:
            raise RuntimeError("temporary API failure")
        return session()

    bars, source = o.session_bars(DAY, [COIN, "xyz:AAPL"], state=tmp_path,
                                  now=pd.Timestamp("2026-11-17 22:00"), fetch=fetch)
    assert not bars and source == "incomplete_candles"
    assert not o._bars_path(tmp_path, DAY).exists()


def test_verdicts_wait_for_earlier_session_and_ignore_append_order(tmp_path):
    days = o.sessions(o.DEFINED_FROM, "2026-12-31")[:29]
    for i, day in reversed(list(enumerate(days[1:], start=1))):
        o._append(tmp_path, {"day": str(day.date()), "status": "scored", "long_bp": 5.0 + i % 3, "short_bp": -1.0})
    assert o.verdicts(tmp_path) == {"scored": 0, "looks": {}}
    o._append(tmp_path, {"day": str(days[0].date()), "status": "scored", "long_bp": -1000.0, "short_bp": -1.0})
    result = o.verdicts(tmp_path)
    assert result["scored"] == 29 and result["looks"][28]["long"]["verdict"] == "NOT_YET"
