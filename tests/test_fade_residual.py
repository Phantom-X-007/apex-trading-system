"""fade_residual on made-up prices: BTC on the builder clock, a beta from returns known by the reference close, a residual move that strips
what BTC explains and nothing else, every book on the same weekends, and a forward verdict that stays shut until it may open."""
import numpy as np
import pandas as pd
import pytest

from apex import fade_forward as ff
from apex import fade_residual as fr
from tests.test_fade_forward import HOUR, world


def btc_hourly(start="2025-10-01", end="2027-07-10", seed=9):
    idx = pd.date_range(start, end, freq="h")
    rng = np.random.default_rng(seed)
    return pd.DataFrame({"close": 50_000 * np.exp(np.cumsum(rng.normal(0, 0.002, len(idx)))), "volume": 1.0}, index=idx)


def rworld(**kw):
    d = world(**kw)
    d["BTC4"] = fr.btc_4h(btc_hourly(end=kw.get("end", "2027-07-10")))
    return d


def test_btc_at_a_stamps_close_is_the_hourly_bar_three_hours_on():
    h = btc_hourly(end="2026-01-03")
    b = fr.btc_4h(h)
    t = pd.Timestamp("2026-01-01 08:00")
    assert b[t] == h.at[t + 3 * HOUR, "close"] and (b.index.hour % 4 == 0).all()


def test_the_beta_is_the_slope_on_btc_clipped_and_needs_enough_pairs():
    grid = pd.date_range("2026-01-01", "2026-03-15", freq="4h")
    rng = np.random.default_rng(2)
    rb = rng.normal(0, 0.01, len(grid))
    B = pd.Series(100 * np.exp(np.cumsum(rb)), index=grid)
    C = pd.DataFrame({"xyz:A": 100 * np.exp(np.cumsum(1.5 * rb + rng.normal(0, 0.001, len(grid)))),
                      "xyz:B": 100 * np.exp(np.cumsum(3.0 * rb)), "xyz:C": np.nan}, index=grid)
    C.loc[grid[-10:], "xyz:C"] = 100.0
    bt = fr.betas(C, B, pd.Timestamp("2026-03-14"))
    assert bt.at["xyz:A", "beta"] == pytest.approx(1.5, abs=0.05) and not bt.at["xyz:A", "fallback"]
    assert bt.at["xyz:B", "beta"] == 2.0                                           # clipped
    assert bt.at["xyz:C", "fallback"] and bt.at["xyz:C", "beta"] == 0.0
    assert bt.at["xyz:A", "n"] == 360


def test_the_beta_reads_nothing_after_the_reference_close():
    d = rworld()
    ref = pd.Timestamp("2027-01-08 20:00")
    C = ff.builder(d)
    a = fr.betas(C, d["BTC4"], ref)
    C2, B2 = C.copy(), d["BTC4"].copy()
    C2.loc[C2.index > ref] *= 1.5
    B2.loc[B2.index > ref] *= 0.5
    pd.testing.assert_frame_equal(a, fr.betas(C2, B2, ref))
    C3 = C.copy()
    C3.loc[ref] *= 1.01                                                            # the reference bar's own close is known at the reference
    assert not np.allclose(a["beta"], fr.betas(C3, d["BTC4"], ref)["beta"])


def test_the_residual_strips_btcs_part_of_the_move_and_no_more():
    d = rworld()
    s = pd.Timestamp("2027-01-10")
    st = ff.stamps(s)
    C, B = ff.builder(d), d["BTC4"]
    bt = fr.betas(C, B, st["ref"])
    mv = fr.residual_move(C, B, st["ref"], st["info"], beta=bt)
    raw = np.log(C.loc[st["info"]] / C.loc[st["ref"]])
    assert np.allclose(mv, raw - bt["beta"].reindex(C.columns).fillna(0.0) * np.log(B[st["info"]] / B[st["ref"]]))
    assert fr.residual_move(C, B, st["ref"], st["info"], zero_beta=True).equals(raw)
    assert fr.residual_move(C, B.drop(st["info"]), st["ref"], st["info"]) is None


def test_a_move_btc_explains_is_not_traded_and_the_plain_fade_trades_it(monkeypatch):
    d = rworld()
    s = pd.Timestamp("2027-01-17")
    st = ff.stamps(s)
    C, B = d["H4"], d["BTC4"]
    for c in [c for c in C.columns if c.startswith("xyz:")]:
        C.loc[st["ref"]:st["info"] - 4 * HOUR, c] = 100.0
        C.loc[st["info"]:st["exit"] - 4 * HOUR, c] = 100.0
    C.loc[st["info"]:st["exit"] - 4 * HOUR, "xyz:NVDA"] = 100.0 * np.exp(0.02)       # +2 %, all of it BTC's at beta 1
    B.loc[st["info"]] = B.loc[st["ref"]] * np.exp(0.02)
    beta = lambda d_, C_, ref: pd.DataFrame({"beta": [1.0 if c == "xyz:NVDA" else 0.0 for c in C_.columns], "n": 360, "fallback": False},
                                            index=C_.columns)
    monkeypatch.setattr(fr, "cached_betas", beta)
    prep = ff.prepare(d)
    assert fr.residual_fn()(d, s, prep) is None
    assert fr.plain_fn(d, s, prep) is not None


def test_every_book_counts_the_same_weekends_and_a_weekend_without_btc_is_in_none():
    d = rworld()
    s = pd.Timestamp("2027-01-24")
    d["BTC4"] = d["BTC4"].drop(ff.stamps(s)["info"])
    res = fr.same_weekends(d, ff.FORWARD_FROM, None, fr.residual_fn())["weekly"]
    plain = fr.same_weekends(d, ff.FORWARD_FROM, None, fr.plain_fn)["weekly"]
    assert list(res.index) == list(plain.index) and s + pd.Timedelta(days=1) not in res.index


def test_with_every_beta_zero_the_rule_is_the_plain_fade():
    d = rworld()
    bc = fr.build_check(d)
    assert bc["pass"] and bc["zero_beta_equals_plain"]["in_both"] > 40 and bc["loop_equals_weekend_fade"]["pass"]


def test_nothing_after_a_weekend_changes_its_residual_book():
    d = rworld()
    base = fr.same_weekends(d, ff.FORWARD_FROM, None, fr.residual_fn())["weekly"]
    d2 = rworld()
    cut = pd.Timestamp("2027-02-01 08:00")
    d2["H4"].loc[d2["H4"].index >= cut] *= 1.2
    d2["BTC4"].loc[d2["BTC4"].index >= cut] *= 0.7
    later = fr.same_weekends(d2, ff.FORWARD_FROM, None, fr.residual_fn())["weekly"]
    k = base.index <= pd.Timestamp("2027-02-01")
    pd.testing.assert_series_equal(base[k], later[later.index <= pd.Timestamp("2027-02-01")])


def test_the_verdict_opens_once_after_its_weekends_and_is_recorded_first(tmp_path):
    opened = tmp_path / "opened.txt"
    early = fr.run(open_holdout=True, load=lambda: rworld(end="2027-02-15"), reports=tmp_path, opened=opened, draws=2)
    assert early["holdout_status"].startswith("refused") and not opened.exists()
    rep = fr.run(open_holdout=True, load=rworld, reports=tmp_path, opened=opened, draws=2, now=pd.Timestamp("2027-07-10"))
    assert rep["holdout_status"] == "opened" and opened.read_text().startswith("fade_residual ")
    v = rep["verdict"]["conditions"]
    assert {"above_plain_fade", "stale_above_0", "double_cost_above_0", "max_dd_within_15pct"} <= set(v)
    assert rep["forward"]["residual"]["weekends"] == rep["forward"]["plain"]["weekends"]
    again = fr.run(open_holdout=True, load=rworld, reports=tmp_path, opened=opened, draws=2)
    assert "opened before" in again["holdout_status"] and "forward" not in again
