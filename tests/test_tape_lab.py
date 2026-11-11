"""The tape lab: signals from one hour of tape, the forward portfolios, and a verdict rule that cannot be read early. No network, no real tape."""
import gzip

import numpy as np
import pandas as pd
import pytest

from apex import tape_lab as tl

H0 = pd.Timestamp("2026-11-05 03:00")


def _write(tape, kind, hour, frame):
    p = tape / kind / f"{hour:%Y-%m-%d}" / f"{hour:%H}.csv.gz"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(gzip.compress(frame.to_csv(index=False).encode("utf-8")))


def _hour(tape, hour, coins=("AAA", "BBB"), minutes=59, buy_share=0.75):
    ms = int(hour.timestamp() * 1000)
    trades, bbo, book, ctx = [], [], [], []
    for i, c in enumerate(coins):
        px = 100.0 * (i + 1)
        for k in range(4):
            side = "B" if k < 4 * buy_share else "A"
            trades.append([ms + 1000 * k, c, side, px, 100.0, 10 * i + k, f"0xbuy{k}", f"0xsell{k}"])
        trades.append([ms + 1000, c, "B", px, 100.0, 10 * i, "0xbuy0", "0xsell0"])           # a replayed trade: same tid
        bbo += [[ms, c, px - 0.5, 3.0, px + 0.5, 1.0], [ms + minutes * 60_000, c, px * 1.01 - 0.5, 3.0, px * 1.01 + 0.5, 1.0]]
        book += [[ms, c, "B", 0, px - 0.5, 3.0, 1], [ms, c, "A", 0, px + 0.5, 1.0, 1]]
        ctx += [[ms, c, px, px, px, 0.0001, 0.001, 1000.0, 1e6], [ms + minutes * 60_000, c, px, px, px, 0.0002, 0.003, 1100.0, 1e6]]
    _write(tape, "trades", hour, pd.DataFrame(trades, columns=["time", "coin", "side", "px", "sz", "tid", "buyer", "seller"]))
    _write(tape, "bbo", hour, pd.DataFrame(bbo, columns=["time", "coin", "bid", "bid_sz", "ask", "ask_sz"]))
    _write(tape, "book", hour, pd.DataFrame(book, columns=["time", "coin", "side", "level", "px", "sz", "n"]))
    _write(tape, "ctx", hour, pd.DataFrame(ctx, columns=["time", "coin", "mark", "oracle", "mid", "funding", "premium", "oi", "day_ntl"]))


def test_one_hour_of_tape_gives_every_stored_signal_and_counts_a_replayed_trade_once(tmp_path):
    _hour(tmp_path, H0)
    f, w = tl.hour_features(H0, tmp_path)
    a = f.loc["AAA"]
    assert a["trades"] == 4 and a["ntl"] == pytest.approx(40_000.0)
    assert a["flow"] == pytest.approx(0.5)                     # three buys, one sell
    assert a["book_imb"] == pytest.approx((298.5 - 100.5) / (298.5 + 100.5)) and a["touch_imb"] == pytest.approx(0.5)
    assert a["ret"] == pytest.approx(0.01) and a["oi_chg"] == pytest.approx(np.log(1.1)) and a["oi_flow"] > 0
    assert a["premium"] == pytest.approx(0.002) and a["funding"] == pytest.approx(0.0002)
    assert a["taker_conc"] == pytest.approx(0.25)              # four equal wallets, signed by the buying
    assert set(w["wallet"]) == {"0xbuy0", "0xbuy1", "0xbuy2", "0xsell3"}      # the taker is the buyer on a buy and the seller on a sell


def test_an_hour_the_recorder_only_partly_covered_is_a_gap(tmp_path):
    _hour(tmp_path, H0, minutes=20)
    f, w = tl.hour_features(H0, tmp_path)
    assert not len(f) and not len(w)
    assert not len(tl.hour_features(H0 + pd.Timedelta(hours=5), tmp_path)[0])           # and so is an hour with no files


def test_update_builds_only_finished_hours_and_never_twice(tmp_path):
    tape, state = tmp_path / "tape", tmp_path / "state"
    for k in range(3):
        _hour(tape, H0 + pd.Timedelta(hours=k))
    now = H0 + pd.Timedelta(hours=2, minutes=30)               # the third hour is still being written
    assert tl.update(tape, state, now=now) == {"built": 2, "gaps": 0}
    assert tl.update(tape, state, now=now) == {"built": 0, "gaps": 0}
    assert tl.update(tape, state, now=now.tz_localize("UTC") + pd.Timedelta(hours=1))["built"] == 1
    assert len(tl.load_hours(state)) == 6


def _grid(n_hours=40, n_coins=20, seed=0):
    idx = pd.date_range(H0, periods=n_hours, freq="h")
    r = pd.DataFrame(np.random.default_rng(seed).normal(0, 0.01, (n_hours, n_coins)), index=idx, columns=[f"C{i}" for i in range(n_coins)])
    return (1 + r).cumprod(), r


def test_cohorts_are_a_fifth_each_way_and_nothing_with_too_few_coins():
    close, r = _grid()
    w = tl.cohort_weights(r)
    assert w.abs().sum(axis=1).round(9).eq(2.0).all() and w.sum(axis=1).abs().max() < 1e-9
    assert (w.gt(0).sum(axis=1) == 4).all()
    assert tl.cohort_weights(r.iloc[:, :tl.MIN_COINS - 1]).abs().to_numpy().sum() == 0


def test_a_signal_that_is_the_next_return_earns_and_noise_does_not_pay_its_cost():
    close, r = _grid(n_hours=24 * 12)
    nxt = close.shift(-1) / close - 1
    good = tl.book_returns(nxt, close, 1)
    assert good["gross"].mean() > 0.01 and good["cost"].iloc[0] == pytest.approx(2 * tl.COST_BP / 1e4)
    noise = pd.DataFrame(np.random.default_rng(9).normal(size=r.shape), index=r.index, columns=r.columns)
    c = tl.cell(noise, close, 1)
    assert c["net_bp_day"] < 0 and c["days"] == 12 and not c["book"]
    assert tl.cell(nxt, close, 1)["book"] is False             # a perfect signal still has no verdict before the first look


def test_verdicts_are_read_only_at_the_registered_days():
    assert [tl.look(n) for n in (0, 27, 28, 55, 56, 111, 112, 181, 182, 400)] == [0, 0, 28, 28, 56, 56, 112, 112, 182, 182]
    close, r = _grid(n_hours=24 * 30, seed=3)
    nxt = close.shift(-1) / close - 1
    c = tl.cell(nxt, close, 1)
    assert c["look_days"] == 28 and c["book"] and c["look_side"] == 1
    noisy = nxt + np.random.default_rng(5).normal(0, 0.01, nxt.shape)
    t = tl.timing_cell(noisy, close)
    assert t["timing"] and t["look_t_ic"] > tl.T_BAR
    assert not tl.timing_cell(r.shift(5), close)["timing"]


def test_skill_flow_never_reads_the_hour_it_is_judging(monkeypatch):
    monkeypatch.setattr(tl, "SKILL_MIN_ROWS", 1)
    hours = pd.date_range(H0, periods=4, freq="h")
    r1 = pd.DataFrame({"AAA": [0.02, -0.5, 0.0, np.nan]}, index=hours)                 # the wallet's hour-0 buy won; its hour-1 buy lost badly
    ntl = pd.DataFrame({"AAA": [1000.0] * 4}, index=hours)
    rows = pd.DataFrame({"coin": ["AAA"], "wallet": ["0xw"], "net": [500.0]})
    out = tl.skill_flow(hours, lambda h: rows, r1, ntl)
    assert np.isnan(out.loc[hours[0], "AAA"])                 # nothing judged yet
    assert out.loc[hours[1], "AAA"] == pytest.approx(0.5)      # only hour 0's result is known at the close of hour 1
    assert out.loc[hours[2], "AAA"] == pytest.approx(-0.5)     # the loss shows one hour after it happened, not before


def test_a_verdict_once_written_stays_and_is_not_written_twice(tmp_path):
    cellrow = {"universe": "crypto", "signal": "flow", "hold_h": 1, "book": True, "timing": False, "look_days": 28, "look_t_net": 4.2, "look_side": 1, "ic_days": 28}
    s = {"scored": "2026-12-10", "cells": [cellrow]}
    assert len(tl.record_verdicts(tmp_path, s)) == 1
    assert len(tl.record_verdicts(tmp_path, {"scored": "2026-12-11", "cells": [dict(cellrow, book=False)]})) == 1     # later hours cannot take it back
    assert len(tl.record_verdicts(tmp_path, s)) == 1
    assert len((tmp_path / "verdicts.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_score_end_to_end_on_a_small_tape(tmp_path, monkeypatch):
    monkeypatch.setattr(tl, "MIN_COINS", 2)
    tape, state = tmp_path / "tape", tmp_path / "state"
    for k in range(6):
        _hour(tape, H0 + pd.Timedelta(hours=k), coins=("AAA", "BBB", "CCC", "xyz:DDD", "@107"))
    tl.update(tape, state, now=H0 + pd.Timedelta(hours=10))
    s = tl.score(state)
    assert s["hours"] == 6 and len(s["cells"]) == len(tl.FEATURES) * len(tl.HORIZONS) * len(tl.UNIVERSES)
    assert s["look_days"] == 0 and s["candidates"] == []
    assert "No verdict yet" in tl.status_line(state) and "Running figures below decide nothing" in tl.table(s)
    assert tl.universe_of("@107") is None and tl.universe_of("xyz:DDD") == "xyz" and tl.universe_of("BTC") == "crypto"
    assert not tl.score_due(state) and tl.score_due(state, now=pd.Timestamp.now(tz="UTC") + pd.Timedelta(hours=21))


def test_a_forming_utc_day_cannot_trigger_the_day_28_book_or_timing_verdict():
    # Twenty-seven finished days plus an unfinished day with more than 12 hours.
    close, _ = _grid(n_hours=24 * 27 + 16, seed=3)
    nxt = close.shift(-1) / close - 1
    assert tl.cell(nxt, close, 1)["days"] == 27
    assert tl.cell(nxt, close, 1)["look_days"] == 0
    assert tl.timing_cell(nxt, close)["ic_days"] == 27
    assert not tl.timing_cell(nxt, close)["timing"]


def test_a_daily_value_is_stable_after_the_next_day_has_started():
    idx = pd.date_range("2026-11-01", periods=24 + 16, freq="h")
    x = pd.Series(1.0, index=idx)
    first = tl.daily(x)
    assert first.index.tolist() == [pd.Timestamp("2026-11-01")]
    changed = x.copy()
    changed.loc["2026-11-02":] = -1000.0
    pd.testing.assert_series_equal(first, tl.daily(changed))


def test_an_exit_to_flat_pays_cost_even_though_no_cohort_is_held_after_it():
    idx = pd.date_range("2026-11-01", periods=4, freq="h")
    cols = [f"C{i}" for i in range(20)]
    f = pd.DataFrame(np.nan, index=idx, columns=cols)
    f.iloc[0] = np.arange(20)
    close = pd.DataFrame(100., index=idx, columns=cols)
    b = tl.book_returns(f, close, 1)
    assert b.loc[idx[1], "gross"] == pytest.approx(0.)
    assert b.loc[idx[1], "cost"] == pytest.approx(2 * tl.COST_BP / 1e4)
    assert b["cost"].sum() == pytest.approx(4 * tl.COST_BP / 1e4)
    assert b.loc[idx[2]:].isna().all().all()
