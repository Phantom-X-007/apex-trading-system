"""The forward paper run for clusters 62 to 65: what is due, what is refreshed, and a record that cannot be rewritten."""
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import hl_status as hs
from apex import hl_xyz as x
from apex.fund import xyz_shadow as z

NOW = pd.Timestamp("2026-11-20 05:00")
LISTED = {"xyz": [{"name": "xyz:AAA", "growthMode": "enabled"}, {"name": "xyz:GONE", "isDelisted": True}, {"name": "xyz:BBB", "growthMode": "enabled"}],
          "io": [{"name": "io:AAA"}, {"name": "io:ALONE"}], "para": []}


def bars(*_a, **_k):
    i = pd.date_range("2026-11-19", periods=3, freq="4h")
    return pd.DataFrame({"o": 1.0, "h": 1.0, "l": 1.0, "c": 1.0, "v": 1.0}, index=i)


def rates(*_a, **_k):
    return pd.DataFrame({"rate": 1e-5, "premium": 0.0}, index=pd.date_range("2026-11-19", periods=3, freq="h"))


def test_nothing_runs_until_the_whole_history_exists(tmp_path):
    assert not z.due(tmp_path, tmp_path, NOW)
    (tmp_path / x.COMPLETE).write_text("done")
    assert z.due(tmp_path, tmp_path, NOW)


def test_it_is_due_once_a_day(tmp_path):
    (tmp_path / x.COMPLETE).write_text("done")
    (tmp_path / "xyz_summary.json").write_text(json.dumps({"ran": (NOW - pd.Timedelta(hours=5)).isoformat()}))
    assert not z.due(tmp_path, tmp_path, NOW)
    assert z.due(tmp_path, tmp_path, NOW + pd.Timedelta(hours=16))


def test_only_live_markets_and_those_that_can_pair_are_refreshed():
    assert z.to_refresh(LISTED) == ["xyz:AAA", "xyz:BBB", "io:AAA"]


def test_a_tick_out_of_time_resumes_where_it_stopped_and_finishes(tmp_path):
    seen = []
    ticks = iter([0, 0, 100, 100, 100, 100, 100, 100, 100])
    args = dict(root=tmp_path, budget_s=50, fetch_meta=lambda dex: LISTED[dex], funding=rates)
    assert not z.refresh(NOW, candles=lambda c, i, s: (seen.append(c), bars())[1], clock=lambda: next(ticks), **args)
    first = len(set(seen))
    assert first == 1
    assert z.refresh(NOW, candles=lambda c, i, s: (seen.append(c), bars())[1], clock=lambda: 0, **args)
    assert set(seen) == {"xyz:AAA", "xyz:BBB", "io:AAA"} and seen.count("xyz:AAA") == 2          # 4-hour and daily, once each
    assert not x._file("xyz:GONE", "d1", tmp_path).exists()


def test_a_new_day_starts_over_and_a_new_market_gets_its_whole_history(tmp_path):
    starts = {}
    args = dict(root=tmp_path, fetch_meta=lambda dex: LISTED[dex], funding=rates, clock=lambda: 0)
    z.refresh(NOW, candles=lambda c, i, s: (starts.setdefault(c, []).append(s), bars())[1], **args)
    assert starts["xyz:AAA"][0] == 0
    z.refresh(NOW + pd.Timedelta(days=1), candles=lambda c, i, s: (starts[c].append(s), bars())[1], **args)
    assert starts["xyz:AAA"][-1] == int((NOW + pd.Timedelta(days=1 - z.LOOK_BACK_DAYS)).timestamp() * 1000)


def test_a_bar_still_forming_when_fetched_is_not_stored(tmp_path):
    """The 2026-11-09 fault: a Monday 00:00 bar fetched minutes after it opened was stored, and load took its price so far as the 04:00 close."""
    now = pd.Timestamp("2026-11-09 00:06")
    def four_hour(c, interval, start):
        i = pd.date_range("2026-11-08 16:00", periods=3, freq="4h") if interval == "4h" else pd.date_range("2026-11-07", periods=3, freq="1D")
        return pd.DataFrame({"o": 1.0, "h": 1.0, "l": 1.0, "c": [1.0, 1.0, 9.9], "v": 1.0}, index=i)
    args = dict(root=tmp_path, fetch_meta=lambda dex: LISTED[dex], funding=rates, clock=lambda: 0)
    z.refresh(now, candles=four_hour, **args)
    h4 = pd.read_parquet(x._file("xyz:AAA", "h4", tmp_path))
    assert h4.index.max() == pd.Timestamp("2026-11-08 20:00") and 9.9 not in h4["c"].to_numpy()        # the bar that opened at 00:00 is left out
    (tmp_path / "universe.json").write_text(json.dumps(LISTED), encoding="utf-8")
    d = x.load(now + pd.Timedelta(hours=22), tmp_path)
    assert d["H4"].index.max() == pd.Timestamp("2026-11-08 20:00")                                     # and no later load can find it
    assert len(pd.read_parquet(x._file("xyz:AAA", "d1", tmp_path))) == 2                               # the day still running is left out too


def test_a_day_that_can_still_change_is_not_appended():
    now = pd.Timestamp("2026-11-10 19:14")
    r = pd.Series([1.0, 2.0, 3.0], index=pd.to_datetime(["2026-11-08", "2026-11-09", "2026-11-10"]))
    assert z.settled("twin_gap", r, now).index.max() == pd.Timestamp("2026-11-09")              # the run day holds 4 of its 6 bars
    assert z.settled("xyz_carry", r.iloc[:2], now).index.max() == pd.Timestamp("2026-11-08")    # the newest day has no next price yet
    assert len(z.settled("weekend_fade", r, now)) == 3                                         # a whole trade is booked once it is over


def test_a_bar_read_again_replaces_the_unfinished_one(tmp_path):
    p = tmp_path / "a.parquet"
    i = pd.DatetimeIndex(["2026-11-19 00:00"])
    z._merge(p, pd.DataFrame({"c": [1.0]}, index=i))
    z._merge(p, pd.DataFrame({"c": [2.0]}, index=i))
    assert pd.read_parquet(p)["c"].tolist() == [2.0]


def test_unfinished_bars_never_reach_a_score(tmp_path):
    (tmp_path / "universe.json").write_text(json.dumps({"xyz": [{"name": "xyz:AAA", "growthMode": "enabled"}], "io": [], "para": []}))
    i4 = pd.date_range("2026-11-19 00:00", periods=4, freq="4h")          # the last opens 12:00 and closes 16:00
    i1 = pd.date_range("2026-11-18", periods=2, freq="D")                 # the last closes on the 20th
    for kind, i in (("h4", i4), ("d1", i1)):
        x._file("xyz:AAA", kind, tmp_path).parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame({"o": 1.0, "h": 1.0, "l": 1.0, "c": 1.0, "v": 1.0}, index=i).to_parquet(x._file("xyz:AAA", kind, tmp_path))
    x._file("xyz:AAA", "funding", tmp_path).parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"rate": 1e-5}, index=pd.date_range("2026-11-19 10:00", periods=8, freq="h")).to_parquet(x._file("xyz:AAA", "funding", tmp_path))
    d = x.load(pd.Timestamp("2026-11-19 15:00"), tmp_path)
    assert d["H4"].index.max() == pd.Timestamp("2026-11-19 08:00") and d["P"].index.max() == pd.Timestamp("2026-11-18") and d["H"].index.max() == pd.Timestamp("2026-11-19 15:00")


def test_a_scored_day_is_never_rewritten(tmp_path):
    p = tmp_path / "b.parquet"
    d = pd.date_range("2026-11-07", periods=3, freq="D")
    z.append_days(p, pd.Series([0.01, 0.02, 0.03], index=d))
    d2 = pd.date_range("2026-11-07", periods=4, freq="D")
    kept = z.append_days(p, pd.Series([-0.5, -0.5, -0.5, 0.04], index=d2))
    assert kept.tolist() == [0.01, 0.02, 0.03, 0.04]


DAYS = pd.date_range("2026-11-07", periods=200, freq="D")
GOOD = pd.Series(np.where(np.arange(200) % 2, 0.002, 0.001), index=DAYS)


def test_a_verdict_waits_for_its_date_even_for_a_book_with_few_rows():
    assert z.verdict("weekend_fade", GOOD[:5], z.START + pd.Timedelta(days=25 * 7))["verdict"] == "COLLECTING"
    assert z.verdict("weekend_fade", GOOD, z.START + pd.Timedelta(days=26 * 7))["verdict"] == "CANDIDATE"
    assert z.verdict("overnight", GOOD, z.START + pd.Timedelta(days=11 * 7))["verdict"] == "COLLECTING"
    assert z.verdict("overnight", GOOD, z.START + pd.Timedelta(days=12 * 7))["verdict"] == "CANDIDATE"


def test_a_loss_or_a_large_drawdown_fails():
    assert z.verdict("xyz_carry", -GOOD, z.START + pd.Timedelta(days=12 * 7))["verdict"] == "FAILED"
    fall = pd.Series([0.001] * 5 + [-0.11] + [0.001] * 5, index=pd.date_range(z.START, periods=11, freq="D"))
    assert z.verdict("xyz_carry", fall, z.START + pd.Timedelta(days=14))["verdict"] == "FAILED"


def test_a_small_loss_or_a_weak_gain_fails_at_its_date():
    when = z.START + pd.Timedelta(days=12 * 7)
    assert z.verdict("xyz_carry", -GOOD[:84] * 0.1, when)["verdict"] == "FAILED"
    noisy = pd.Series(np.where(np.arange(84) % 2, 0.02, -0.0195), index=DAYS[:84])
    out = z.verdict("xyz_carry", noisy, when)
    assert out["total_return"] > 0 and out["verdict"] == "FAILED"


def test_overnight_must_beat_simply_holding():
    better = GOOD * 1.0 + pd.Series(np.where(np.arange(200) % 3, 0.001, 0.0), index=DAYS)
    assert z.verdict("overnight", GOOD, z.START + pd.Timedelta(days=12 * 7), held=better)["verdict"] == "FAILED"


def test_nothing_before_the_start_is_scored(tmp_path):
    idx = pd.date_range("2026-09-01", "2026-11-20", freq="D")
    d = {"P": pd.DataFrame(100.0, index=idx, columns=["xyz:XYZ100"]), "Q": pd.DataFrame(5e7, index=idx, columns=["xyz:XYZ100"]), "F": pd.DataFrame(0.0, index=idx, columns=["xyz:XYZ100"]),
         "HI": pd.DataFrame(100.0, index=idx, columns=["xyz:XYZ100"]), "LO": pd.DataFrame(100.0, index=idx, columns=["xyz:XYZ100"]),
         "H4": pd.DataFrame(100.0, index=pd.date_range(idx[0], idx[-1], freq="4h"), columns=["xyz:XYZ100"]), "H": pd.DataFrame(0.0, index=pd.date_range(idx[0], idx[-1], freq="h"), columns=["xyz:XYZ100"]),
         "growth": pd.Series({"xyz:XYZ100": True})}
    out = z.score(d, NOW, tmp_path)
    assert set(out) >= {"weekend_fade", "overnight", "xyz_carry", "dex_gap"} and out["capital"] == 0
    r = pd.read_parquet(tmp_path / "overnight_daily.parquet")["net"]
    assert r.index.min() >= z.START and len(r)


def test_status_lists_the_books_and_reports_when_they_stop(tmp_path):
    s = tmp_path / "shadow"
    s.mkdir()
    (s / "summary.json").write_text(json.dumps({"ran": "2026-11-10T00:00:00", "start": "2026-11-05"}), encoding="utf-8")
    now = pd.Timestamp("2026-11-10 01:00")
    args = dict(shadow=s, exec_dir=tmp_path / "x", tape=tmp_path / "t", commit_gb=30.0)
    assert not any("builder" in b for b in hs.check(now=now, **args)[1])              # not started is not a fault
    (s / "xyz_summary.json").write_text(json.dumps({"ran": "2026-11-08T00:00:00", "weekend_fade": {"verdict": "FAILED", "weeks": 0, "total_return": -0.11, "max_dd": 0.11}}), encoding="utf-8")
    lines, bad = hs.check(now=now, **args)
    assert any("weekend_fade" in l for l in lines)
    assert any("builder" in b and "stale" in b for b in bad) and any("weekend_fade has FAILED" in b for b in bad)


def test_ticks_run_it_after_orders_and_cannot_stop_the_rest():
    src = Path("scripts/hl_tick.py").read_text(encoding="utf-8")
    assert "xyz_shadow.tick()" in src
    fund = Path("scripts/fund_tick.py").read_text(encoding="utf-8")
    assert fund.index('isolated("hl_core_exec"') < fund.index('isolated("hl_xyz"') < fund.index('isolated("hl_health"')


def small_world():
    idx = pd.date_range("2026-09-01", "2026-11-20", freq="D")
    c = ["xyz:XYZ100"]
    return {"P": pd.DataFrame(100.0, index=idx, columns=c), "Q": pd.DataFrame(5e7, index=idx, columns=c), "F": pd.DataFrame(0.0, index=idx, columns=c),
            "HI": pd.DataFrame(100.0, index=idx, columns=c), "LO": pd.DataFrame(100.0, index=idx, columns=c),
            "H4": pd.DataFrame(100.0, index=pd.date_range(idx[0], idx[-1], freq="4h"), columns=c), "H": pd.DataFrame(0.0, index=pd.date_range(idx[0], idx[-1], freq="h"), columns=c),
            "growth": pd.Series({c[0]: True})}


def test_the_combined_books_wait_for_pm_core_then_use_it(tmp_path):
    out = z.score(small_world(), NOW, tmp_path)
    assert "multi_fade_50" not in out and "xyz_crowd" in out
    days = pd.date_range("2026-11-07", periods=5, freq="D")
    pd.Series(0.01, index=days).to_frame("net").to_parquet(tmp_path / "pm_core_10_daily.parquet")
    out = z.score(small_world(), NOW, tmp_path)
    assert set(out) >= {"multi_fade_25", "multi_fade_50", "multi_fade_100"}
    r = pd.read_parquet(tmp_path / "multi_fade_100_daily.parquet")["net"]
    assert r.tolist() == pytest.approx([0.0075] * 5)


def test_a_combined_book_must_beat_pm_core_alone():
    when = z.START + pd.Timedelta(days=26 * 7)
    assert z.verdict("multi_fade_50", GOOD, when, held=GOOD + pd.Series(np.where(np.arange(200) % 3, 0.001, 0.0), index=DAYS))["verdict"] == "FAILED"
    assert z.verdict("multi_fade_50", GOOD, z.START + pd.Timedelta(days=25 * 7))["verdict"] == "COLLECTING"


SUN = pd.Timestamp("2026-11-08")


def fade_world():
    idx = pd.date_range("2026-09-01", "2026-11-09", freq="D")
    c = ["xyz:AAA"]
    h4 = pd.DataFrame(100.0, index=pd.date_range(idx[0], "2026-11-09 20:00", freq="4h"), columns=c)
    h4.loc[SUN - 28 * x.HOUR:SUN + 12 * x.HOUR, c[0]] = 100.0
    h4.loc[SUN + 16 * x.HOUR:, c[0]] = 103.0
    rng = np.random.default_rng(3)
    P = pd.DataFrame(100.0 * np.exp(rng.normal(0, 0.001, (len(idx), 1)).cumsum(axis=0)), index=idx, columns=c)
    return {"P": P, "Q": pd.DataFrame(5e7, index=idx, columns=c), "F": pd.DataFrame(0.0, index=idx, columns=c), "HI": P, "LO": P, "H4": h4,
            "H": pd.DataFrame(0.0, index=pd.date_range(idx[0], "2026-11-09 23:00", freq="h"), columns=c), "growth": pd.Series({c[0]: True})}


def write_book(tape, t, bid, ask):
    f = tape / "book" / t.strftime("%Y-%m-%d") / f"{t.strftime('%H')}.csv.gz"
    f.parent.mkdir(parents=True, exist_ok=True)
    ms = int(t.timestamp() * 1000) + 500
    rows = [{"time": ms, "coin": "xyz:AAA", "side": "B", "level": 0, "px": bid, "sz": 1e6, "n": 1}, {"time": ms, "coin": "xyz:AAA", "side": "A", "level": 0, "px": ask, "sz": 1e6, "n": 1}]
    pd.DataFrame(rows).to_csv(f, index=False, compression="gzip")


AFTER = SUN + 30 * x.HOUR


def test_a_finished_weekend_is_measured_once_and_uses_the_side_each_leg_crosses(tmp_path):
    tape = tmp_path / "tape"
    write_book(tape, SUN + 20 * x.HOUR, 99.0, 101.0)                                    # short at entry, so sells at the bid: 100 bp
    write_book(tape, SUN + 28 * x.HOUR, 99.5, 100.5)                                    # buys back at the ask: 50 bp
    rows = z.record_fade_costs(fade_world(), AFTER, tmp_path, tape)
    assert len(rows) == 2 and rows[0]["real_bp"] == pytest.approx(150.0) and rows[0]["assumed_bp"] == pytest.approx(3.0)
    assert len(z.record_fade_costs(fade_world(), AFTER, tmp_path, tape)) == 2


def test_a_weekend_not_finished_is_not_measured(tmp_path):
    assert z.record_fade_costs(fade_world(), SUN + 28 * x.HOUR, tmp_path, tmp_path) == []


def test_a_weekend_with_no_tape_is_said_and_never_counts_as_cheap(tmp_path):
    rows = z.record_fade_costs(fade_world(), AFTER, tmp_path, tmp_path / "none")
    assert rows[0]["no_tape"] and rows[0]["real_bp"] is None
    r = pd.Series([0.01], index=[SUN + pd.Timedelta(days=1)])
    assert z.after_real_costs(r, rows).iloc[0] == 0.01


def test_real_slippage_replaces_the_assumed_on_the_measured_share_at_the_first_size():
    m = SUN + pd.Timedelta(days=1)
    r = pd.Series([0.01], index=[m])
    rows = [{"sunday": str(SUN.date()), "size": 10_000.0, "real_bp": 50.0, "assumed_bp": 10.0, "weight_measured": 0.5}, {"sunday": str(SUN.date()), "size": 100_000.0, "real_bp": 500.0, "assumed_bp": 10.0, "weight_measured": 1.0}]
    assert z.after_real_costs(r, rows).iloc[0] == pytest.approx(0.01 - 40 * 0.5 * 1e-4)


def test_a_cost_check_that_breaks_is_reported_and_the_scores_still_save(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise ValueError("bad tape")
    monkeypatch.setattr(z, "record_fade_costs", boom)
    out = z.score(small_world(), NOW, tmp_path)
    assert "bad tape" in out["fade_cost_error"] and (tmp_path / "xyz_summary.json").exists()


def test_status_shows_real_cost_and_alerts_only_on_a_measured_double(tmp_path):
    s = tmp_path / "shadow"
    s.mkdir()
    (s / "summary.json").write_text(json.dumps({"ran": "2026-11-10T00:00:00", "start": "2026-11-05"}), encoding="utf-8")
    now = pd.Timestamp("2026-11-10 01:00")
    args = dict(shadow=s, exec_dir=tmp_path / "x", tape=tmp_path / "t", commit_gb=30.0)

    def write(real, weight):
        (s / "xyz_summary.json").write_text(json.dumps({"ran": "2026-11-10T00:00:00", "weekend_fade_cost": {"weekends_measured": 1, "no_tape": 0, "return_assumed": 0.01, "return_real": 0.005,
                                                       "latest": {"10000": {"sunday": "2026-11-08", "size": 10000.0, "real_bp": real, "assumed_bp": 10.0, "weight_measured": weight}}}}), encoding="utf-8")
    write(15.0, 0.9)
    lines, bad = hs.check(now=now, **args)
    assert any("real slippage" in l or "at real slippage" in l for l in lines) and not any("real slippage" in b for b in bad)
    write(25.0, 0.9)
    assert any("real slippage is 25 bp" in b for b in hs.check(now=now, **args)[1])
    write(25.0, 0.3)
    assert not any("real slippage" in b for b in hs.check(now=now, **args)[1])
    (s / "xyz_summary.json").write_text(json.dumps({"ran": "2026-11-10T00:00:00", "fade_cost_error": "ValueError: boom"}), encoding="utf-8")
    assert any("cost check failed" in b for b in hs.check(now=now, **args)[1])


def test_one_books_fault_costs_only_that_book_and_is_reported(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise ValueError("broke")
    monkeypatch.setattr(z.x, "twin_gap", boom)
    out = z.score(small_world(), NOW, tmp_path)
    assert "broke" in out["book_errors"]["twin_gap"] and "lever_gap" in out and "weekend_fade" in out and "twin_gap" not in out
    s = tmp_path / "shadow"
    s.mkdir()
    (s / "summary.json").write_text(json.dumps({"ran": "2026-11-10T00:00:00", "start": "2026-11-05"}), encoding="utf-8")
    (s / "xyz_summary.json").write_text(json.dumps({"ran": "2026-11-10T00:00:00", "book_errors": {"twin_gap": "ValueError: broke"}, "growth_lost": ["xyz:AAA"]}), encoding="utf-8")
    bad = hs.check(now=pd.Timestamp("2026-11-10 01:00"), shadow=s, exec_dir=tmp_path / "x", tape=tmp_path / "t", commit_gb=30.0)[1]
    assert any("twin_gap was not scored" in b for b in bad) and any("growth mode" in b and "xyz:AAA" in b for b in bad)


def test_a_market_leaving_growth_mode_is_kept_on_the_list_and_one_never_in_it_is_not():
    import tempfile
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        assert z.watch_growth(pd.Series({"a": True, "b": False}), t) == []
        assert z.watch_growth(pd.Series({"a": False, "b": False}), t) == ["a"]
        assert z.watch_growth(pd.Series({"a": True, "b": False}), t) == ["a"]            # the alert does not clear itself


def test_the_scoreboard_shows_started_and_unstarted_books(tmp_path):
    from apex import hl_scoreboard as sb
    pd.Series([0.01, -0.02], index=pd.date_range("2026-11-07", periods=2, freq="D")).to_frame("net").to_parquet(tmp_path / "weekend_fade_daily.parquet")
    (tmp_path / "xyz_summary.json").write_text(json.dumps({"weekend_fade": {"verdict": "COLLECTING"}, "weekend_fade_cost": {"weekends_measured": 1, "return_real": 0.001, "return_assumed": 0.002}}), encoding="utf-8")
    text = "\n".join(sb.table(tmp_path))
    line = [l for l in text.splitlines() if l.startswith("weekend_fade ")][0]
    assert "-1.02%" in line and "COLLECTING" in line and "2.00%" in line
    assert "not started" in [l for l in text.splitlines() if l.startswith("full_stack")][0] and "at real slippage: +0.10%" in text and "No real money" in text


def test_the_scoreboard_shows_each_order_runner_and_leaves_a_deposit_out(tmp_path):
    from apex import hl_scoreboard as sb
    shadow, ex = tmp_path / "fund" / "hl_shadow", tmp_path / "hl_core_exec"
    (ex / "stack").mkdir(parents=True)
    shadow.mkdir(parents=True)
    pd.Series([0.03], index=pd.date_range("2026-11-07", periods=1, freq="D")).to_frame("net").to_parquet(shadow / "full_stack_daily.parquet")
    rows = [("2026-11-07T00:00:00", 700.0), ("2026-11-07T01:00:00", 1000.0), ("2026-11-08T00:00:00", 990.0), ("2026-11-09T00:00:00", 1009.8)]
    (ex / "stack" / "journal.jsonl").write_text("".join(json.dumps({"ran": t, "equity": e}) + "\n" for t, e in rows) + "not json\n", encoding="utf-8")
    assert sb.runner_row(ex / "stack" / "journal.jsonl")["transfers"] == 0      # HL_EDGE 95: a big move alone is P&L, not a transfer
    with open(ex / "stack" / "journal.jsonl", "a", encoding="utf-8") as f:     # the runner says the deposit happened
        f.write(json.dumps({"ran": "2026-11-07T00:30:00", "event": "deposit"}) + "\n")
    r = sb.runner_row(ex / "stack" / "journal.jsonl")
    assert r["transfers"] == 1 and abs(r["total"] - 0.0098) < 1e-9 and abs(r["dd"] - 0.01) < 1e-9 and r["equity"] == 1009.8
    text = "\n".join(sb.table(shadow))
    line = [l for l in text.splitlines() if l.startswith("stack ")][0]
    assert "+0.98%" in line and "scored full_stack +3.00%" in line and "1 transfer left out" in line and "Quote the runner" in text
    assert sb.runner_lines(shadow, tmp_path / "nothing") == []


def test_xs_ml_net_scores_from_its_start_and_a_failure_is_reported_apart(tmp_path, monkeypatch):
    from sklearn.ensemble import HistGradientBoostingRegressor
    from apex import hl_quant as q
    from apex.fund import hl_shadow as h
    idx = pd.date_range(h.MULTI_START - pd.Timedelta(days=140), periods=180, freq="D")
    rng = np.random.default_rng(4)
    names = ["BTC"] + [f"C{i:02d}" for i in range(69)]
    P = pd.DataFrame(100 * np.exp(rng.normal(0, 0.02, (180, 70)).cumsum(axis=0)), index=idx, columns=names)
    V = pd.DataFrame(1e8 * np.exp(rng.normal(0, 0.1, (180, 70))), index=idx, columns=names)
    F = pd.DataFrame(0.0, index=idx, columns=names)
    tx = pd.date_range("2022-01-01", periods=400, freq="D")
    tn = ["BTCUSDT"] + [f"T{i:02d}USDT" for i in range(39)]
    TP = pd.DataFrame(100 * np.exp(rng.normal(0, 0.02, (400, 40)).cumsum(axis=0)), index=tx, columns=tn)
    TQ = pd.DataFrame(1e8, index=tx, columns=tn)
    TF = pd.DataFrame(0.0, index=tx, columns=tn)
    train = lambda: q.train_final(TP, TQ, TF, model=lambda: HistGradientBoostingRegressor(max_depth=2, max_iter=10, min_samples_leaf=20, random_state=1))
    out = h.score_ml({"P": P, "V": V, "F": F}, tmp_path, train)
    r = pd.read_parquet(tmp_path / "xs_ml_net_daily.parquet")["net"]
    assert r.index.min() >= h.MULTI_START and len(r) and out["xs_ml_net"]["verdict"] == "COLLECTING" and out["xs_ml_net"]["longs"] > 0 and out["xs_ml_net"]["shorts"] > 0
    assert (tmp_path / "xs_ml_net.joblib").exists()
    src = Path("apex/fund/hl_shadow.py").read_text(encoding="utf-8")
    run = src[src.index("def run("):]
    assert run.index("save_targets(") < run.index("score_ml(")
    guarded = run[run.index("score_ml(") - 40:run.index("score_ml(") + 200]
    assert "try:" in guarded and "except Exception" in guarded and "ml_error" in guarded
    s = tmp_path / "shadow"
    s.mkdir()
    (s / "summary.json").write_text(json.dumps({"ran": "2026-11-10T00:00:00", "start": "2026-11-05", "xs_ml_net": {"verdict": "COLLECTING", "weeks": 0, "total_return": 0.01, "max_dd": 0.0}, "ml_error": "KeyError: boom"}), encoding="utf-8")
    lines, bad = hs.check(now=pd.Timestamp("2026-11-10 01:00"), shadow=s, exec_dir=tmp_path / "x", tape=tmp_path / "t", commit_gb=30.0)
    assert any("xs_ml_net" in x for x in lines) and any("xs_ml_net's paper score failed" in x for x in bad)



def test_carry_weights_all_seven_days_are_the_mean_of_each_and_monday_stays_the_default():
    from apex.fund import hl_shadow as hs
    idx = pd.date_range("2025-01-01", periods=120)
    rng = np.random.default_rng(1)
    cols = [f"C{i}" for i in range(30)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.02, (120, 30)), axis=0)), index=idx, columns=cols)
    V = pd.DataFrame(1e7, index=idx, columns=cols)
    sig = pd.DataFrame(rng.normal(size=(120, 30)), index=idx, columns=cols)
    mon = hs.carry_weights(sig, P, V)
    pd.testing.assert_frame_equal(mon, hs.carry_weights(sig, P, V, days=(0,)))
    assert mon.diff().abs().sum(axis=1)[mon.index.dayofweek != 0].iloc[40:].sum() == 0
    seven = hs.carry_weights(sig, P, V, days=tuple(range(7)))
    each = sum(hs.carry_weights(sig, P, V, days=(d,)) for d in range(7)) / 7
    pd.testing.assert_frame_equal(seven, each)
    assert (seven.diff().abs().sum(axis=1).iloc[40:] > 0).all()


@pytest.mark.parametrize("book,core", [("full_stack_7", "pm_core_7_daily.parquet"), ("full_stack_w", "pm_core_w_daily.parquet"), ("full_stack_c", "pm_core_c_daily.parquet"), ("full_stack_c2", "pm_core_c2_daily.parquet"), ("full_stack_n", "pm_core_n_daily.parquet"), ("full_stack_m", "pm_core_m_daily.parquet")])
def test_stack_books_wait_for_their_core_and_use_it(tmp_path, book, core):
    from apex.fund import xyz_shadow as zs
    days = pd.date_range(zs.START, periods=3)
    now = days[-1] + pd.Timedelta(days=1)
    pd.DataFrame({"net": [0.01, 0.0, -0.01]}, index=days).to_parquet(tmp_path / "weekend_fade_daily.parquet")
    pd.DataFrame({"net": [0.5, 0.5, 0.5]}, index=days).to_parquet(tmp_path / "pm_core_10_daily.parquet")
    assert zs.score_stack_core(book, core, tmp_path, now) is None
    pd.DataFrame({"net": [0.001, 0.002, 0.003]}, index=days).to_parquet(tmp_path / core)
    assert zs.score_stack_core(book, core, tmp_path, now) is not None
    kept = pd.read_parquet(tmp_path / f"{book}_daily.parquet")["net"]
    assert kept.iloc[0] == pytest.approx(2 * 0.001 + 0.01 - 0.25 * 0.05 / 365)
    assert zs.DD_LIMIT[book] == 0.25 and zs.WEEKS[book] == 26


def test_score_stagger_writes_both_books_each_on_its_own_list(tmp_path, monkeypatch):
    from apex import hl_pm
    from apex.fund import hl_shadow as hs
    days = pd.date_range(hs.MULTI_START, periods=5)
    idx = days
    seen = []

    def weights(signal, P, V, days=(0,), top=50, floor=5e5):
        seen.append((days, top, floor))
        return pd.DataFrame({"A": float(top)}, index=idx)

    monkeypatch.setattr(hs, "carry_weights", weights)
    monkeypatch.setattr(hs, "carry_score", lambda w, P, V, F, start: pd.DataFrame({"net": 0.001 if w["A"].iloc[0] == 50 else 0.003}, index=days))
    monkeypatch.setattr(hl_pm, "pm_hype", lambda h, units, borrow: (pd.Series(0.002, index=days), 0))
    d = {"signal": None, "P": None, "V": None, "F": None}
    out = hs.score_stagger(d, pd.DataFrame(index=days), pd.Series(dtype=float), tmp_path)
    assert seen == [(tuple(range(7)), 50, 5e5), (tuple(range(7)), 100, 1e6)]
    a = pd.read_parquet(tmp_path / "pm_core_7_daily.parquet")["net"]
    w = pd.read_parquet(tmp_path / "pm_core_w_daily.parquet")["net"]
    assert a.iloc[0] == pytest.approx(0.5 * 0.001 * hs.STAGGER_SCALE + 0.5 * 0.002)
    assert w.iloc[0] == pytest.approx(0.5 * 0.003 * hs.WIDE_SCALE + 0.5 * 0.002)
    assert out["pm_core_w"]["verdict"] == "COLLECTING"
    assert (tmp_path / "pm_core_c_daily.parquet").exists() and out["pm_core_c"]["verdict"] == "COLLECTING"


def test_carry_weights_take_a_wider_list():
    from apex.fund import hl_shadow as hs
    idx = pd.date_range("2025-01-01", periods=120)
    rng = np.random.default_rng(1)
    cols = [f"C{i}" for i in range(120)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.02, (120, 120)), axis=0)), index=idx, columns=cols)
    V = pd.DataFrame(np.tile(np.arange(120, 0, -1) * 1e6, (120, 1)), index=idx, columns=cols)
    sig = pd.DataFrame(rng.normal(size=(120, 120)), index=idx, columns=cols)
    a = hs.carry_weights(sig, P, V, days=tuple(range(7)))
    b = hs.carry_weights(sig, P, V, days=tuple(range(7)), top=100, floor=1e6)
    assert (a.iloc[100] != 0).sum() < (b.iloc[100] != 0).sum()
    assert (b.iloc[100, 100:] == 0).all()


def test_full_stack_max_sums_the_added_books_and_waits_for_its_base(tmp_path):
    from apex.fund import xyz_shadow as zs
    state = tmp_path / "hl_shadow"
    state.mkdir()
    (tmp_path / "macro_shadow").mkdir()
    days = pd.date_range(zs.START, periods=3)
    now = days[-1] + pd.Timedelta(days=1)
    assert zs.score_stack_max(state, now) is None
    pd.DataFrame({"net": 0.01}, index=days).to_parquet(state / "full_stack_w_daily.parquet")
    pd.DataFrame({"net": 0.001}, index=days).to_parquet(state / "trend_daily.parquet")
    pd.DataFrame({"net": 0.002}, index=days).to_parquet(state / "xs_ml_net_daily.parquet")
    pd.DataFrame({"net": 0.003}, index=days[:1]).to_parquet(tmp_path / "macro_shadow" / "daily.parquet")
    assert zs.score_stack_max(state, now) is not None
    r = pd.read_parquet(state / "full_stack_max_daily.parquet")["net"]
    assert r.iloc[0] == pytest.approx(0.01 + 0.001 * zs.TREND_SCALE + 0.002 + 0.003)
    assert len(r) == 1                                                       # HL_EDGE 95: macro lags, so its later days wait for it
    pd.DataFrame({"net": [0.003, 0.0]}, index=days[:2]).to_parquet(tmp_path / "macro_shadow" / "daily.parquet")
    zs.score_stack_max(state, now)
    r = pd.read_parquet(state / "full_stack_max_daily.parquet")["net"]
    assert len(r) == 2 and r.iloc[1] == pytest.approx(0.01 + 0.001 * zs.TREND_SCALE + 0.002)
    assert zs.DD_LIMIT["full_stack_max"] == 0.25 and zs.WEEKS["full_stack_max"] == 26


def test_record_borrow_keeps_the_supply_rate_too(tmp_path):
    from apex.fund import hl_shadow as hs
    now = pd.Timestamp("2026-11-07 03:00")
    r = hs.record_borrow(tmp_path, lambda b: {"borrowYearlyRate": "0.05", "supplyYearlyRate": "0.0322"}, now)
    assert r.iloc[-1] == 0.05
    assert pd.read_parquet(tmp_path / "usdc_supply.parquet")["rate"].iloc[-1] == 0.0322
    assert hs.record_borrow(tmp_path, lambda b: {"borrowYearlyRate": "0.06"}, now + pd.Timedelta(days=1)).iloc[-1] == 0.06


def _watch_frames(level=0.001):
    idx = pd.date_range("2026-01-01", periods=300)
    cols = [f"C{i}" for i in range(30)]
    rng = np.random.default_rng(3)
    f7 = pd.DataFrame(rng.normal(0, level, (300, 30)) * 7, index=idx, columns=cols)
    V = pd.DataFrame(1e8, index=idx, columns=cols)
    return -f7, V


def test_funding_watch_quiet_when_usual_and_alerts_when_it_shrinks_or_hype_falls():
    from apex.fund import hl_shadow as hs
    sig, V = _watch_frames()
    hype = pd.Series(0.10 / 8760, index=pd.date_range("2026-01-01", periods=7000, freq="h"))
    w = hs.funding_watch(sig, V, hype)
    assert w["low"] is False and w["carry_spread_30d"] > 0
    assert w["hype_funding_30d"] == pytest.approx(0.10, abs=1e-3)
    shrunk = sig.copy()
    shrunk.iloc[-30:] *= 0.2
    assert hs.funding_watch(shrunk, V, hype)["low"] is True
    assert hs.funding_watch(sig, V, hype * 0.3)["low"] is True


def test_funding_watch_annualises_the_seven_day_sum():
    from apex.fund import hl_shadow as hs
    idx = pd.date_range("2026-01-01", periods=60)
    cols = [f"C{i}" for i in range(30)]
    daily = pd.Series(np.linspace(-0.001, 0.001, 30), index=cols)
    f7 = pd.DataFrame([daily.to_numpy() * 7] * 60, index=idx, columns=cols)
    V = pd.DataFrame(1e8, index=idx, columns=cols)
    w = hs.funding_watch(-f7, V, pd.Series(dtype=float))
    top, bottom = daily.nlargest(10).mean(), daily.nsmallest(10).mean()
    assert w["carry_spread_30d"] == pytest.approx(round((top - bottom) * 365, 4), abs=2e-3)


def test_score_stagger_caps_each_coin_after_the_scale(tmp_path, monkeypatch):
    from apex import hl_pm
    from apex.fund import hl_shadow as hs
    days = pd.date_range(hs.MULTI_START, periods=5)
    w = pd.DataFrame({"A": 0.03, "B": -0.001}, index=days)
    seen = []

    def score(x, P, V, F, start):
        seen.append(x)
        return pd.DataFrame({"net": 0.001}, index=days)

    monkeypatch.setattr(hs, "carry_weights", lambda *a, **k: w)
    monkeypatch.setattr(hs, "carry_score", score)
    monkeypatch.setattr(hl_pm, "pm_hype", lambda h, units, borrow: (pd.Series(0.002, index=days), 0))
    hs.score_stagger({"signal": None, "P": None, "V": None, "F": None}, pd.DataFrame(index=days), pd.Series(dtype=float), tmp_path)
    capped = seen[-1]
    assert (capped["A"] == hs.COIN_CAP).all()      # 0.03 times a scale over 2 is past the cap
    assert capped["B"].iloc[0] == pytest.approx(-0.001 * hs.WIDE_SCALE)
    c = pd.read_parquet(tmp_path / "pm_core_c_daily.parquet")["net"]
    assert c.iloc[0] == pytest.approx(0.5 * 0.001 + 0.5 * 0.002)    # the positions already carry the scale, so it is not applied twice


def test_capped_targets_size_for_the_coming_day_and_stack_exec_gets_the_cap():
    from apex.fund import hl_shadow as hs
    from apex.live import stack_exec as se
    days = pd.date_range(hs.MULTI_START, periods=5)
    w = pd.DataFrame({"A": 0.03, "B": -0.001, "C": 0.0}, index=days)
    t = hs.capped_targets(w, pd.Series(0.0, index=days), pd.DataFrame(index=days))
    assert t["as_of"] == str(days[-1].date())
    assert t["binance_sleeve_perps"]["A"] == pytest.approx(hs.COIN_CAP * 0.5)
    assert t["binance_sleeve_perps"]["B"] == pytest.approx(-0.001 * hs.WIDE_SCALE * 0.5)
    assert "C" not in t["binance_sleeve_perps"]
    assert t["hype_sleeve"]["spot_HYPE"] == 0
    held = se.stack_targets(t, {})["binance_sleeve_perps"]
    assert held["A"] == pytest.approx(hs.COIN_CAP) and held["B"] == pytest.approx(-0.001 * hs.WIDE_SCALE)


def test_capped_targets_follow_the_hype_rule(monkeypatch):
    from apex.fund import hl_shadow as hs
    days = pd.date_range(hs.MULTI_START, periods=5)
    h = pd.DataFrame(index=days)
    h.attrs["funding"] = pd.Series([0.1], index=days[:1])
    monkeypatch.setattr(hs, "carry_positions", lambda f, idx: pd.Series(1.0, index=idx))
    t = hs.capped_targets(pd.DataFrame({"A": 0.001}, index=days), pd.Series(0.0, index=days), h)
    assert t["hype_sleeve"]["spot_HYPE"] > 0


def test_score_stagger_writes_the_runners_file(tmp_path, monkeypatch):
    from apex import hl_pm
    from apex.fund import hl_shadow as hs
    days = pd.date_range(hs.MULTI_START, periods=5)
    w = pd.DataFrame({"A": 0.03}, index=days)
    monkeypatch.setattr(hs, "carry_weights", lambda *a, **k: w)
    monkeypatch.setattr(hs, "carry_score", lambda x, P, V, F, start: pd.DataFrame({"net": 0.001}, index=days))
    monkeypatch.setattr(hl_pm, "pm_hype", lambda h, units, borrow: (pd.Series(0.002, index=days), 0))
    hs.score_stagger({"signal": None, "P": None, "V": None, "F": None}, pd.DataFrame(index=days), pd.Series(dtype=float), tmp_path)
    t = __import__("json").loads((tmp_path / "stack_c_targets.json").read_text(encoding="utf-8"))
    assert t["binance_sleeve_perps"]["A"] == pytest.approx(hs.COIN_CAP * 0.5)


def test_hourly_capped_uses_its_own_state_and_targets(monkeypatch, tmp_path):
    from apex.live import stack_exec as se
    monkeypatch.setattr(se, "LOCK", tmp_path / ".lock")             # never the runners' real lock in state/hl_core_exec (lane E1 guard)
    seen = {}

    def run(**k):
        seen.update(k)
        return {"status": "watched"}

    monkeypatch.setattr(se, "run", run)
    se.hourly(capped=True)
    assert seen["state"] == se.STATE_C and seen["targets_path"] == se.TARGETS_C
    seen.clear()
    se.hourly()
    assert "state" not in seen


def test_the_doubled_book_doubles_the_scale_and_keeps_the_cap(tmp_path, monkeypatch):
    from apex import hl_pm
    from apex.fund import hl_shadow as hs
    days = pd.date_range(hs.MULTI_START, periods=5)
    w = pd.DataFrame({"A": 0.001, "B": -0.03}, index=days)
    seen = []

    def score(x, P, V, F, start):
        seen.append(x)
        return pd.DataFrame({"net": 0.001}, index=days)

    monkeypatch.setattr(hs, "carry_weights", lambda *a, **k: w)
    monkeypatch.setattr(hs, "carry_score", score)
    monkeypatch.setattr(hl_pm, "pm_hype", lambda h, units, borrow: (pd.Series(0.002, index=days), 0))
    out = hs.score_stagger({"signal": None, "P": None, "V": None, "F": None}, pd.DataFrame(index=days), pd.Series(dtype=float), tmp_path)
    two, one = seen[-2], seen[-1]
    assert two["A"].iloc[0] == pytest.approx(2 * one["A"].iloc[0])
    assert two["B"].iloc[0] == -hs.COIN_CAP and one["B"].iloc[0] == -hs.COIN_CAP
    assert (tmp_path / "pm_core_c2_daily.parquet").exists() and "pm_core_c2" in out


def test_full_stack_u_adds_the_unlock_book_and_waits_for_both(tmp_path):
    from apex.fund import xyz_shadow as zs
    days = pd.date_range(zs.START, periods=3)
    now = days[-1] + pd.Timedelta(days=1)
    assert zs.score_stack_u(tmp_path, now) is None
    pd.DataFrame({"net": 0.01}, index=days).to_parquet(tmp_path / "full_stack_c_daily.parquet")
    assert zs.score_stack_u(tmp_path, now) is None
    pd.DataFrame({"net": 0.002}, index=days[:2]).to_parquet(tmp_path / "unlock_hl_daily.parquet")
    assert zs.score_stack_u(tmp_path, now) is not None
    r = pd.read_parquet(tmp_path / "full_stack_u_daily.parquet")["net"]
    assert r.tolist() == pytest.approx([0.012, 0.012])                      # HL_EDGE 95: the third day waits for the unlock book
    assert zs.DD_LIMIT["full_stack_u"] == 0.25 and zs.WEEKS["full_stack_u"] == 26


def test_score_unlock_on_a_small_panel_caps_and_writes_its_file(tmp_path):
    from apex.fund import hl_shadow as hs
    idx = pd.date_range(hs.MULTI_START - pd.Timedelta(days=100), periods=120)
    rng = np.random.default_rng(1)
    cols = [f"C{i}" for i in range(60)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, .02, (120, 60)), axis=0)), index=idx, columns=cols)
    V = pd.DataFrame(5e7, index=idx, columns=cols)
    F = pd.DataFrame(0.0, index=idx, columns=cols)
    root = tmp_path / "u"
    root.mkdir()
    future = pd.date_range(idx[0], periods=200)
    for i, c in enumerate(cols):
        pd.DataFrame({"unlocked": 100.0 * np.exp(np.arange(200) * 0.001 * i)}, index=future).to_parquet(root / f"{c}.parquet")
    out = hs.score_unlock({"P": P, "V": V, "F": F}, tmp_path, root)
    assert (tmp_path / "unlock_hl_daily.parquet").exists()
    assert out["unlock_hl"]["longs"] > 0 and out["unlock_hl"]["shorts"] > 0


def test_the_30_day_stack_uses_its_own_book(tmp_path):
    from apex.fund import xyz_shadow as zs
    days = pd.date_range(zs.START, periods=2)
    now = days[-1] + pd.Timedelta(days=1)
    pd.DataFrame({"net": 0.01}, index=days).to_parquet(tmp_path / "full_stack_c_daily.parquet")
    pd.DataFrame({"net": 0.5}, index=days).to_parquet(tmp_path / "unlock_hl_daily.parquet")
    pd.DataFrame({"net": 0.002}, index=days).to_parquet(tmp_path / "unlock_30_hl_daily.parquet")
    assert zs.score_stack_u(tmp_path, now, zs.START, "full_stack_u30", "unlock_30_hl_daily.parquet") is not None
    assert pd.read_parquet(tmp_path / "full_stack_u30_daily.parquet")["net"].iloc[0] == pytest.approx(0.012)
    assert zs.WEEKS["full_stack_u30"] == 26 and zs.DD_LIMIT["full_stack_u30"] == 0.25


def test_score_unlock_trades_the_wide_list_with_the_cap_at_both_horizons(tmp_path, monkeypatch):
    from apex.fund import hl_shadow as hs
    idx = pd.date_range(hs.MULTI_START - pd.Timedelta(days=100), periods=120)
    rng = np.random.default_rng(1)
    cols = [f"C{i}" for i in range(130)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, .001, (120, 130)), axis=0)), index=idx, columns=cols)   # low volatility, so inverse volatility reaches the cap
    V = pd.DataFrame(np.tile(np.arange(130, 0, -1) * 1e7, (120, 1)), index=idx, columns=cols)
    F = pd.DataFrame(0.0, index=idx, columns=cols)
    root = tmp_path / "u"
    root.mkdir()
    future = pd.date_range(idx[0], periods=200)
    for i, c in enumerate(cols):
        pd.DataFrame({"unlocked": 100.0 * np.exp(np.arange(200) * 0.0001 * i)}, index=future).to_parquet(root / f"{c}.parquet")
    seen = []
    real = hs.carry_score

    def spy(w, P_, V_, F_, start):
        seen.append(w)
        return real(w, P_, V_, F_, start=start)

    monkeypatch.setattr(hs, "carry_score", spy)
    out = hs.score_unlock({"P": P, "V": V, "F": F}, tmp_path, root)
    assert set(out) == {"unlock_hl", "unlock_30_hl"}
    assert (tmp_path / "unlock_30_hl_daily.parquet").exists()
    for raw, capped in (seen[0:2], seen[2:4]):
        assert (raw.iloc[-1] != 0).sum() > 50      # more than the 50 largest
        assert (raw.iloc[-1, 100:] == 0).all()     # and none past the 100 largest
        assert capped.abs().max().max() <= hs.COIN_CAP + 1e-12


def test_each_unlock_stack_is_paired_with_its_own_book():
    from apex.fund import xyz_shadow as zs
    assert dict(zs.UNLOCK_STACKS) == {"full_stack_u": "unlock_hl_daily.parquet", "full_stack_u30": "unlock_30_hl_daily.parquet"}


def test_the_two_unlock_books_read_different_horizons(tmp_path, monkeypatch):
    from apex.fund import hl_shadow as hs
    idx = pd.date_range(hs.MULTI_START - pd.Timedelta(days=100), periods=120)
    rng = np.random.default_rng(1)
    cols = [f"C{i}" for i in range(60)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, .02, (120, 60)), axis=0)), index=idx, columns=cols)
    V = pd.DataFrame(5e7, index=idx, columns=cols)
    root = tmp_path / "u"
    root.mkdir()
    future = pd.date_range(idx[0], periods=200)
    for i, c in enumerate(cols):
        x = pd.Series(100.0, index=future)
        x.iloc[110 + i % 40:] = 100.0 + i          # different coins step up between 10 and 50 days after the last row but one
        x.to_frame("unlocked").to_parquet(root / f"{c}.parquet")
    seen = []
    real = hs.carry_score

    def spy(w, P_, V_, F_, start):
        seen.append(w)
        return real(w, P_, V_, F_, start=start)

    monkeypatch.setattr(hs, "carry_score", spy)
    hs.score_unlock({"P": P, "V": V, "F": pd.DataFrame(0.0, index=idx, columns=cols)}, tmp_path, root)
    assert not seen[0].iloc[-1].equals(seen[2].iloc[-1])


def _net_day(tmp_path, n=120, coins=130):
    from apex.fund import hl_shadow as hs
    idx = pd.date_range(hs.MULTI_START - pd.Timedelta(days=100), periods=n)
    rng = np.random.default_rng(1)
    cols = [f"C{i}" for i in range(coins)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, .001, (n, coins)), axis=0)), index=idx, columns=cols)
    V = pd.DataFrame(np.tile(np.arange(coins, 0, -1) * 1e7, (n, 1)), index=idx, columns=cols)
    F = pd.DataFrame(0.0, index=idx, columns=cols)
    root = tmp_path / "u"
    root.mkdir()
    future = pd.date_range(idx[0], periods=240)
    for i, c in enumerate(cols):
        pd.DataFrame({"unlocked": 100.0 * np.exp(np.arange(240) * 0.0001 * i)}, index=future).to_parquet(root / f"{c}.parquet")
    sig = pd.DataFrame(rng.normal(size=(n, coins)), index=idx, columns=cols)
    return {"P": P, "V": V, "F": F, "signal": sig}, root, idx


def test_score_net_nets_then_caps_what_is_held_and_writes_the_runners_file(tmp_path, monkeypatch):
    from apex import hl_pm
    from apex.fund import hl_shadow as hs
    d, root, idx = _net_day(tmp_path)
    monkeypatch.setattr(hl_pm, "pm_hype", lambda h, units, borrow: (pd.Series(0.002, index=idx), 0))
    seen = []
    real = hs.carry_score

    def spy(w, P_, V_, F_, start):
        seen.append(w)
        return real(w, P_, V_, F_, start=start)

    monkeypatch.setattr(hs, "carry_score", spy)
    out = hs.score_net(d, pd.DataFrame(index=idx), pd.Series(dtype=float), tmp_path, root)
    assert set(out) >= {"pm_core_n", "pm_core_m", "net_coins"}
    n, m = seen[2], seen[3]                        # the two carry and unlock raw scores come first
    assert n.abs().max().max() <= hs.COIN_CAP + 1e-12 and m.abs().max().max() <= hs.COIN_CAP + 1e-12
    assert (n.iloc[-1] != 0).sum() > 50
    assert (tmp_path / "pm_core_n_daily.parquet").exists() and (tmp_path / "pm_core_m_daily.parquet").exists()
    t = __import__("json").loads((tmp_path / "stack_n_targets.json").read_text(encoding="utf-8"))
    assert t["binance_sleeve_perps"] and max(abs(x) for x in t["binance_sleeve_perps"].values()) <= hs.COIN_CAP * 0.5 + 1e-9


def test_the_netted_book_is_both_signals_and_differs_from_carry_alone(tmp_path, monkeypatch):
    from apex import hl_pm
    from apex.fund import hl_shadow as hs
    d, root, idx = _net_day(tmp_path)
    monkeypatch.setattr(hl_pm, "pm_hype", lambda h, units, borrow: (pd.Series(0.002, index=idx), 0))
    seen = []
    real = hs.carry_score

    def spy(w, P_, V_, F_, start):
        seen.append(w)
        return real(w, P_, V_, F_, start=start)

    monkeypatch.setattr(hs, "carry_score", spy)
    hs.score_net(d, pd.DataFrame(index=idx), pd.Series(dtype=float), tmp_path, root)
    wc, wu, n = seen[0], seen[1], seen[2]
    t = idx[-1]
    c, u, x = wc.loc[t], wu.loc[t], n.loc[t]
    assert not c.equals(u)
    agree = (c * u >= 0) & ((c != 0) | (u != 0))   # one book alone, or both on one side
    assert agree.any() and (x[agree] != 0).all()
    assert (np.sign(x[agree]) == np.sign((c + u)[agree])).all()
    assert (x[(c == 0) & (u == 0)] == 0).all()
    against = c * u < 0                            # opposite sides partly or wholly cancel
    assert against.any() and (x[against].abs() < hs.COIN_CAP).all()


def test_hourly_netted_uses_its_own_state_and_targets(monkeypatch, tmp_path):
    from apex.live import stack_exec as se
    monkeypatch.setattr(se, "LOCK", tmp_path / ".lock")             # never the runners' real lock in state/hl_core_exec (lane E1 guard)
    seen = {}

    def run(**k):
        seen.update(k)
        return {"status": "watched"}

    monkeypatch.setattr(se, "run", run)
    se.hourly(netted=True)
    assert seen["state"] == se.STATE_N and seen["targets_path"] == se.TARGETS_N


def test_each_stack_is_paired_with_its_own_core():
    from apex.fund import xyz_shadow as zs
    assert dict(zs.STACK_CORES) == {"full_stack_7": "pm_core_7_daily.parquet", "full_stack_w": "pm_core_w_daily.parquet", "full_stack_c": "pm_core_c_daily.parquet", "full_stack_c2": "pm_core_c2_daily.parquet", "full_stack_n": "pm_core_n_daily.parquet", "full_stack_m": "pm_core_m_daily.parquet", "full_stack_b": "pm_core_b_daily.parquet", "full_stack_90": "pm_core_90_daily.parquet"}


def test_the_book_reads_unlocks_at_30_days(tmp_path, monkeypatch):
    from apex import hl_pm
    from apex import hl_size as hz
    from apex.fund import hl_shadow as hs
    d, root, idx = _net_day(tmp_path)
    monkeypatch.setattr(hl_pm, "pm_hype", lambda h, units, borrow: (pd.Series(0.002, index=idx), 0))
    seen, real = [], hz.unlock_signal

    def spy(U, index, columns, days=14):
        seen.append(days)
        return real(U, index, columns, days)

    monkeypatch.setattr(hz, "unlock_signal", spy)
    hs.score_net(d, pd.DataFrame(index=idx), pd.Series(dtype=float), tmp_path, root)
    assert seen == [30]


def test_the_mix_moves_risk_and_the_runner_holds_the_equal_book(tmp_path, monkeypatch):
    from apex import hl_onchain, hl_pm
    from apex.fund import hl_shadow as hs
    d, root, idx = _net_day(tmp_path, coins=60)
    cols = d["P"].columns
    wc = pd.DataFrame(0.0, index=idx, columns=cols)
    wu = pd.DataFrame(0.0, index=idx, columns=cols)
    wc["C0"], wu["C1"] = 0.001, 0.001              # one coin in each book, far under the cap
    calls = iter([wc, wu])
    monkeypatch.setattr(hs, "carry_weights", lambda *a, **k: next(calls))
    seen = []

    def score(w, P, V, F, start):
        seen.append(w)
        return pd.DataFrame({"net": 0.0}, index=idx)

    monkeypatch.setattr(hs, "carry_score", score)
    monkeypatch.setattr(hl_pm, "pm_hype", lambda h, units, borrow: (pd.Series(0.002, index=idx), 0))
    monkeypatch.setattr(hl_onchain, "mix_share", lambda s: pd.Series(0.5, index=idx))
    hs.score_net(d, pd.DataFrame(index=idx), pd.Series(dtype=float), tmp_path, root)
    n, m = seen[2].iloc[-1], seen[3].iloc[-1]
    assert n["C0"] == pytest.approx(0.001 * hs.WIDE_SCALE) and n["C1"] == pytest.approx(0.001 * hs.UNLOCK_SCALE)
    assert m["C0"] == pytest.approx(0.5 * n["C0"]) and m["C1"] == pytest.approx(1.5 * n["C1"])
    t = __import__("json").loads((tmp_path / "stack_n_targets.json").read_text(encoding="utf-8"))
    assert t["binance_sleeve_perps"]["C1"] == pytest.approx(round(0.5 * n["C1"], 5))    # stack_exec doubles it back


def test_score_net_more_writes_both_books_on_their_own_signals_with_the_cap(tmp_path, monkeypatch):
    from apex import hl_pm, hl_size, hl_supply, hl_turnover
    from apex.fund import hl_shadow as hs
    d, root, idx = _net_day(tmp_path)
    monkeypatch.setattr(hl_pm, "pm_hype", lambda h, units, borrow: (pd.Series(0.002, index=idx), 0))
    asked, real = [], hl_size.unlock_signal

    def spy(U, index, columns, days=14):
        asked.append(days)
        return real(U, index, columns, days)

    monkeypatch.setattr(hl_size, "unlock_signal", spy)
    seen, score = [], hs.carry_score

    def spy_score(w, P_, V_, F_, start):
        seen.append(w)
        return score(w, P_, V_, F_, start=start)

    monkeypatch.setattr(hs, "carry_score", spy_score)
    called = []
    fixed = pd.DataFrame(np.random.default_rng(9).normal(size=d["P"].shape), index=idx, columns=d["P"].columns)

    def stub_blend(*a, **k):
        called.append(1)
        return fixed

    monkeypatch.setattr(hl_supply, "blend_signal", stub_blend)
    scales = []

    def stub_sticky(x):
        scales.append(x)
        return pd.Series(0.0, index=d["P"].index)

    monkeypatch.setattr(hl_turnover, "sticky_scale", stub_sticky)
    out = hs.score_net_more(d, pd.DataFrame(index=idx), pd.Series(dtype=float), tmp_path, root)
    assert set(out) == {"pm_core_b", "pm_core_band", "pm_core_slow", "pm_core_90"} and called == [1]
    assert (tmp_path / "pm_core_band_daily.parquet").exists() and (tmp_path / "pm_core_slow_daily.parquet").exists()
    assert asked == [90]                           # the blend is stubbed here, so this is the 90-day book's own request
    assert (tmp_path / "pm_core_b_daily.parquet").exists() and (tmp_path / "pm_core_90_daily.parquet").exists()
    raw_b, held_b, band, slow, raw_90, held_90 = seen[1], seen[2], seen[3], seen[4], seen[5], seen[6]    # carry's raw score first, then the blend's raw, its held, its two variants, and the other book
    turn = lambda w: w.diff().abs().sum().sum()
    assert turn(band) < turn(held_b)               # the band trades less on the same targets
    assert band.abs().max().max() <= hs.COIN_CAP + 1e-12 and slow.abs().max().max() <= hs.COIN_CAP + 1e-12
    assert len(scales) == 2 and (slow.iloc[-1] == 0.0).all() and not (held_b.iloc[-1] == 0.0).all()   # the slow book sizes both sleeves by what sticky_scale gave, here nothing
    assert not raw_b.iloc[-1].equals(raw_90.iloc[-1])
    assert held_b.abs().max().max() <= hs.COIN_CAP + 1e-12 and held_90.abs().max().max() <= hs.COIN_CAP + 1e-12
