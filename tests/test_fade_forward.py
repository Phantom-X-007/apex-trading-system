"""fade_forward, the engine of the three forward-judged weekend-fade studies, on made-up prices: its weekend loop is weekend_fade's own, the
fade_event additions change nothing when left out, a weekend counts only once it is final, nothing after a weekend changes it, and the
forward verdict's guard holds."""
import numpy as np
import pandas as pd
import pytest

from apex import fade_forward as ff
from apex import hl_xyz as x

HOUR = pd.Timedelta(hours=1)
MARKETS = ("xyz:AAPL", "xyz:MSFT", "xyz:NVDA", "xyz:TSLA", "xyz:SP500", "xyz:XYZ100", "xyz:CL", "xyz:SILVER", "xyz:SKHX", "io:AAPL")
SEEN = ("2025-10-13", "2026-11-06")


def world(start="2025-10-01", end="2027-07-10", seed=3, markets=MARKETS, usd=5e7):
    """4-hour closes with livelier weekends, daily closes taken from them, flat volume, small hourly funding."""
    h4 = pd.date_range(start, end, freq="4h")
    rng = np.random.default_rng(seed)
    ret = rng.normal(0, 0.003, (len(h4), len(markets)))
    wk = np.asarray((h4.dayofweek == 5) | ((h4.dayofweek == 6) & (h4.hour <= 16)))
    ret[wk] += rng.normal(0, 0.006, (int(wk.sum()), len(markets)))
    C = pd.DataFrame(100 * np.exp(np.cumsum(ret, axis=0)), index=h4, columns=list(markets))
    days = pd.date_range(start, end, freq="D")[:-1]
    P = C.resample("D").last().reindex(days)
    hours = pd.date_range(start, end, freq="h")
    H = pd.DataFrame(rng.normal(1e-5, 2e-5, (len(hours), len(markets))), index=hours, columns=list(markets))
    return {"P": P, "Q": pd.DataFrame(usd, index=days, columns=list(markets)), "H4": C, "H": H,
            "F": H.groupby(H.index.floor("D")).sum().reindex(days), "growth": pd.Series({m: True for m in markets}), "live": list(markets)}


def test_the_fade_event_additions_change_nothing_when_left_out():
    d = world()
    prep = ff.prepare(d)
    C = ff.builder(d)
    seen = 0
    for s in ff.sundays(d, pd.Timestamp("2026-01-01"), pd.Timestamp("2026-06-30")):
        st = ff.stamps(s)
        args = (C, d["H"], prep["med"], prep["vol"], prep["slip"], x.fee_bp(d["growth"], C.columns), st["ref"], st["info"], st["entry"], st["exit"], st["fri"])
        plain = x.fade_event(*args)
        out: dict = {}
        same = x.fade_event(*args, move=np.log(C.loc[st["info"]] / C.loc[st["ref"]]), legs_out=out)
        assert (plain is None) == (same is None)
        if plain is None:
            continue
        seen += 1
        assert same == plain
        L = out["legs"]
        assert float((L["w"] * (L["side"] * L["u"] - L["cost"])).sum()) == pytest.approx(plain[0], abs=1e-15)
        assert L["w"].sum() == pytest.approx(1.0) and set(L["side"]) <= {-1.0, 1.0}
    assert seen > 10


def test_this_loop_is_weekend_fades_own():
    d = world()
    bc = ff.build_check(d, SEEN)
    assert bc["pass"] and bc["in_both"] > 40
    other_dex = ff.plain_fade(d, pd.Timestamp(SEEN[0]), pd.Timestamp(SEEN[1]))
    assert len(other_dex) == bc["in_both"]


def test_a_broken_loop_fails_the_build_check(monkeypatch):
    d = world()
    real = ff.weekend
    monkeypatch.setattr(ff, "weekend", lambda *a, **k: (lambda g: None if g is None else (g[0] + 1e-6, g[1], g[2]))(real(*a, **k)))
    assert not ff.build_check(d, SEEN)["pass"]


def test_a_weekend_counts_only_once_its_bars_are_final():
    d = world(end="2026-12-08")
    prep = ff.prepare(d)
    s = pd.Timestamp("2026-12-06")
    d2 = {**d, "H4": d["H4"][d["H4"].index <= s + 24 * HOUR]}               # the exit bar is in, but nothing after it
    assert not ff.complete(d2, s, prep)
    d3 = {**d, "H4": d["H4"][d["H4"].index <= s + 28 * HOUR]}             # Monday 04:00's bar: still under STOP_CONFIRM_H past the exit
    assert not ff.complete(d3, s, prep)
    d4 = {**d, "H4": d["H4"][d["H4"].index <= s + 32 * HOUR]}             # Monday 08:00's bar: 8 h past it
    assert x.STOP_CONFIRM_H <= 8 and ff.complete(d4, s, prep)


def fn_all(d, s, prep, **kw):
    got = ff.weekend(d, s, prep, delist_exit=True, **kw)
    return None if got is None else got[:2]


def test_nothing_after_a_weekend_changes_it_or_any_before_it():
    d = world()
    base = ff.run_book(d, fn_all, ff.FORWARD_FROM)["weekly"]
    cut = pd.Timestamp("2027-02-01 08:00")                                   # after the exit of the weekend of 2027-01-31
    d2 = world()
    d2["H4"].loc[d2["H4"].index >= cut] *= 1.3
    d2["H"].loc[d2["H"].index > cut] += 0.01
    later = ff.run_book(d2, fn_all, ff.FORWARD_FROM)["weekly"]
    before = base.index <= pd.Timestamp("2027-02-01")
    assert len(base[before]) > 5
    pd.testing.assert_series_equal(base[before], later[later.index <= pd.Timestamp("2027-02-01")])
    assert not np.allclose(base[~before].to_numpy(), later[later.index > pd.Timestamp("2027-02-01")].to_numpy())


def test_the_forward_book_never_computes_a_weekend_before_its_start(monkeypatch):
    d = world()
    calls = []
    def spy(d_, s, prep, **kw):
        calls.append(s)
        return fn_all(d_, s, prep, **kw)
    ff.run_book(d, spy, ff.FORWARD_FROM)
    assert calls and min(calls) == ff.FORWARD_FROM


def test_the_verdict_opens_only_at_26_weekends_with_15_traded_or_at_52():
    assert not ff.ready({"weekends": 25, "traded": 25})["ready"]
    assert not ff.ready({"weekends": 26, "traded": 14})["ready"]
    assert ff.ready({"weekends": 26, "traded": 15})["ready"]
    assert ff.ready({"weekends": 52, "traded": 3})["ready"]


def test_the_guard_refuses_a_second_opening_a_failed_build_and_an_early_reading(tmp_path):
    opened = tmp_path / "opened.txt"
    ok = {"weekends": 30, "traded": 20, "ready": True}
    assert ff.open_guard("s", ok, True, opened) is None
    assert "build check" in ff.open_guard("s", ok, False, opened)
    assert "counted weekends" in ff.open_guard("s", {"weekends": 3, "traded": 3, "ready": False}, True, opened)
    ff.note_opened("s", opened, pd.Timestamp("2027-06-01"))
    assert "opened before" in ff.open_guard("s", ok, True, opened)
    assert ff.open_guard("other", ok, True, opened) is None


def test_scoring_puts_each_weekend_on_its_monday_with_flat_days_at_zero():
    w = pd.Series([0.01, 0.0, -0.005], index=pd.to_datetime(["2026-11-30", "2026-12-07", "2026-12-14"]))
    r = ff.daily(w)
    assert len(r) == 15 and r.sum() == pytest.approx(0.005) and (r[r != 0].index == w.index[[0, 2]]).all()
    s = ff.score(w, pd.Series([True, False, True], index=w.index), n_trials=302)
    assert s["weekends"] == 3 and s["traded"] == 2 and s["trials"] == 302 and s["worst_weekend"] == pytest.approx(-0.005)
