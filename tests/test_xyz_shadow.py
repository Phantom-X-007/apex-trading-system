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

