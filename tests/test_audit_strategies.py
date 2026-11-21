"""Audit 2026-11-21, strategies workstream (docs/audit/parts/strategies.md). Each test failed on the code before its fix.

S05  copy_book's verdict was decided on any number of scored days once eight CALENDAR weeks had passed: two scored days (a recorder that
     stopped on day 3) could make it a CANDIDATE. Under no skill a t of 2 on two days has a one-sided chance of about 15 %, not 2.5 %.
S08  five studies wrote "PASSES DEVELOPMENT" as their final verdict after their holdout (or locked forward reading) had been opened and
     failed (statarb_band did exactly this on 2026-11-21: reports/statarb_band_20261121T011321Z.json).
"""
import numpy as np
import pandas as pd

from apex import copy_book as cb
from apex import hl_more


# ------------------------------------------------------------------------------------------------ S05
def _two_good_days():
    first = pd.Timestamp("2026-11-22")
    days = pd.date_range(first, periods=2)
    control = pd.Series([0.000, 0.001], index=days)
    copy = control + pd.Series([0.010, 0.012], index=days)          # mean 11 bp, sd 1.4 bp: t about 11 on two days
    return copy, control, first


def test_copy_book_two_scored_days_after_eight_calendar_weeks_is_not_a_candidate():
    copy, control, first = _two_good_days()
    v = cb.verdict(copy, control, first, first + pd.Timedelta(weeks=cb.WEEKS, days=1))
    assert v["days"] == 2
    assert v["verdict"] != "CANDIDATE"                               # failed before the fix: CANDIDATE on two days
    assert v["verdict"] == "COLLECTING"
    assert "scored" in v.get("note", "")


def test_copy_book_full_record_still_judged_as_registered():
    rng = np.random.default_rng(3)
    first = pd.Timestamp("2026-11-22")
    days = pd.date_range(first, periods=7 * cb.WEEKS)
    control = pd.Series(rng.normal(0, 0.01, len(days)), index=days)
    now = first + pd.Timedelta(weeks=cb.WEEKS, days=1)
    good = control + 0.004 + pd.Series(rng.normal(0, 0.002, len(days)), index=days)
    assert cb.verdict(good, control, first, now)["verdict"] == "CANDIDATE"
    assert cb.verdict(control - 0.004, control, first, now)["verdict"] == "FAILED"


def test_copy_book_short_record_is_named_not_failed():
    """A recorder outage is not evidence either way: the verdict waits and says why."""
    copy, control, first = _two_good_days()
    v = cb.verdict(copy - 0.05, control, first, first + pd.Timedelta(weeks=cb.WEEKS + 4))
    assert v["verdict"] == "COLLECTING"


# ------------------------------------------------------------------------------------------------ S08
def test_final_verdict_names_a_failed_holdout():
    assert hl_more.final_verdict(True, {"passes": False}) == "FAILS HOLDOUT"
    assert hl_more.final_verdict(True, {"passes": True}) == "PASS"
    assert hl_more.final_verdict(True, None) == "PASSES DEVELOPMENT"
    assert hl_more.final_verdict(True, {"refused": "too few events"}) == "PASSES DEVELOPMENT"
    assert hl_more.final_verdict(False, None) == "FAIL"
    assert hl_more.final_verdict(False, {"refused": "development did not pass"}) == "FAIL"


def test_statarb_band_failed_holdout_is_reported_as_failed(tmp_path, monkeypatch):
    from apex import statarb_band as sb
    good = {"sharpe": 0.9, "late": 0.6, "double_cost": 0.3, "before_cost": 1.2, "trades": 10, "control_mean": -0.4, "control_sd": 0.5,
            "control_best": 0.6, "glide_no_band_sharpe": 0.7, "recorded_87_sharpe": 0.7, "traded_x_a_year": 50.0, "traded_glide_x_a_year": 55.0,
            "max_dd": 0.1, "mc95_dd": 0.2}
    bad = {**good, "sharpe": -2.3, "late": -2.3, "double_cost": -2.8}
    calls = iter([good, bad])
    monkeypatch.setattr(sb, "judge", lambda *a, **k: next(calls))
    out = sb.run(open_holdout=True, loader=lambda: (None, None, None), scores_fn=lambda P, Q: None, opened=tmp_path / "opened.txt")
    assert out["development"]["passes"] and not out["holdout"]["passes"]
    assert out["verdict"] == "FAILS HOLDOUT"                         # was "PASSES DEVELOPMENT"


def test_every_study_with_the_old_line_uses_the_shared_verdict():
    from apex import crowd_gate, lockup_short, rebalance_clock, statarb_band, vol_band_matched
    for m in (crowd_gate, lockup_short, rebalance_clock, statarb_band, vol_band_matched):
        assert m.final_verdict is hl_more.final_verdict, m.__name__


# ------------------------------------------------------------------------------------------------ S12
def test_cap_switch_holdout_needs_a_development_pass_and_is_recorded_once(tmp_path, monkeypatch):
    """HL_EDGE 111: 'Holdout opened once, judged the same way.' Before the fix, `run --open-holdout` read the holdout whatever development
    said (development FAILED, t 1.13, on 2026-11-20), and wrote no record of the opening."""
    from apex import cap_switch as cs
    seen = []

    def fake_measure(raw, bars, holdout=False):
        seen.append(holdout)
        return {"period": "holdout" if holdout else "development", "events": 5, "verdict": "FAIL" if not holdout else "PASS"}

    monkeypatch.setattr(cs, "measure", fake_measure)
    opened = tmp_path / "cap_switch_holdouts_opened.txt"
    res = cs.run_study({}, {}, open_holdout=True, opened=opened)
    assert seen == [False]                                           # development only: the holdout was never read
    assert "refused" in res["holdout"] and not opened.exists()

    seen.clear()
    monkeypatch.setattr(cs, "measure", lambda raw, bars, holdout=False: (seen.append(holdout), {"period": "x", "events": 5, "verdict": "PASS"})[1])
    res = cs.run_study({}, {}, open_holdout=True, opened=opened)
    assert seen == [False, True] and opened.read_text(encoding="utf-8").split()[0] == "cap_switch"
    seen.clear()
    res = cs.run_study({}, {}, open_holdout=True, opened=opened)      # a second opening is refused and reads nothing
    assert seen == [False] and "refused" in res["holdout"]
