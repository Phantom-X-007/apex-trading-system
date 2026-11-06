"""pm_core's live score: interest is the venue's real rate, no earlier day counts, and a failure cannot touch hl_core's record."""
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import hl_status as hs
from apex.fund import hl_shadow as h

S = h.MULTI_START


def hype(days=40):
    idx = pd.date_range(S - pd.Timedelta(days=days - 10), periods=days, freq="D")
    px = pd.Series(50.0, index=idx)
    d = pd.DataFrame({"spot": px, "perp": px, "h": px, "l": px, "usd": 1e7})
    d.attrs["funding"] = pd.Series(2e-5, index=pd.date_range(idx[0] - pd.Timedelta(days=10), periods=(days + 10) * 24, freq="h"))
    return d


def carry(d):
    return pd.Series(0.0, index=d.index)


def test_each_level_is_written_and_nothing_before_the_start_counts(tmp_path):
    d = hype()
    out = h.score_pm(d, carry(d), pd.Series(dtype=float), tmp_path)
    assert set(out) == {"pm_core_10", "pm_core_15", "pm_core_20"}
    r = pd.read_parquet(tmp_path / "pm_core_10_daily.parquet")["net"]
    assert r.index.min() == S and all(v["verdict"] == "COLLECTING" for v in out.values())


def test_a_higher_borrow_rate_costs_only_the_borrowing_levels(tmp_path):
    d = hype()
    low, high = tmp_path / "a", tmp_path / "b"
    low.mkdir(), high.mkdir()
    h.score_pm(d, carry(d), pd.Series(0.05, index=d.index), low)
    h.score_pm(d, carry(d), pd.Series(0.20, index=d.index), high)
    read = lambda p, n: pd.read_parquet(p / f"{n}_daily.parquet")["net"]
    assert read(low, "pm_core_10").equals(read(high, "pm_core_10"))
    gap = (read(low, "pm_core_20") - read(high, "pm_core_20")).iloc[-1]
    assert gap == pytest.approx(0.5 * 1.0 * 0.15 / 365)        # half of capital, one unit borrowed, 15 points more


def test_the_last_known_rate_carries_forward_and_the_record_rate_fills_before_it(tmp_path):
    d = hype()
    rate = pd.Series([0.10], index=[S + pd.Timedelta(days=5)])
    h.score_pm(d, carry(d), rate, tmp_path)
    r = pd.read_parquet(tmp_path / "pm_core_20_daily.parquet")["net"]
    tmp2 = tmp_path / "flat"
    tmp2.mkdir()
    h.score_pm(d, carry(d), pd.Series(dtype=float), tmp2)
    base = pd.read_parquet(tmp2 / "pm_core_20_daily.parquet")["net"]
    diff = base - r
    assert diff.loc[S] == pytest.approx(0.0) and diff.iloc[-1] == pytest.approx(0.5 * 0.05 / 365)


def test_the_venue_rate_is_read_and_kept_by_day(tmp_path):
    fetch = lambda body: {"borrowYearlyRate": "0.07"} if body == {"type": "borrowLendReserveState", "token": 0} else None
    a = h.record_borrow(tmp_path, fetch, pd.Timestamp("2026-11-07 05:00"))
    b = h.record_borrow(tmp_path, lambda body: {"borrowYearlyRate": "0.09"}, pd.Timestamp("2026-11-08 05:00"))
    assert a.iloc[-1] == 0.07 and list(b) == [0.07, 0.09]


def test_a_failure_cannot_stop_hl_cores_record_and_is_guarded_in_the_run():
    src = Path("apex/fund/hl_shadow.py").read_text(encoding="utf-8")
    run = src[src.index("def run("):]
    assert run.index("save_targets(") < run.index("score_pm(")
    guarded = run[run.index("score_pm(") - 40:run.index("score_pm(") + 320]
    assert "try:" in guarded and "except Exception" in guarded and "pm_error" in guarded


def test_status_lists_the_book_and_reports_a_failure(tmp_path):
    s = tmp_path / "shadow"
    s.mkdir()
    (s / "summary.json").write_text(json.dumps({"ran": "2026-11-10T00:00:00", "start": "2026-11-05", "pm_core_10": {"verdict": "COLLECTING", "weeks": 0, "total_return": 0.01, "max_dd": 0.0}, "pm_error": "KeyError: boom"}), encoding="utf-8")
    lines, bad = hs.check(now=pd.Timestamp("2026-11-10 01:00"), shadow=s, exec_dir=tmp_path / "x", tape=tmp_path / "t", commit_gb=30.0)
    assert any("pm_core_10" in x for x in lines) and any("pm_core's paper score failed" in x and "boom" in x for x in bad)
