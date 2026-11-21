"""Audit S07: a forward book with no edge must rarely read CANDIDATE (apex/forward_bars.py, scripts/forward_bar_odds.py)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import forward_bars as fb
from apex.fund import hl_shadow, statarb_shadow

spec = importlib.util.spec_from_file_location("forward_bar_odds", Path(__file__).resolve().parents[1] / "scripts" / "forward_bar_odds.py")
odds = importlib.util.module_from_spec(spec)
spec.loader.exec_module(odds)

NAMES = [b[0] for b in odds.BARS]


def test_a_book_with_no_edge_rarely_reads_candidate_over_its_first_year():
    """The simulation the owner reruns, small: the record is read every week from its date to the last look, as the hourly scorers read
    it every day. Before this file: 59 % (hl_core) and 45 % (xyz, 12 weeks) of books with no edge read CANDIDATE at some point."""
    rows = odds.odds(draws=200, sharpes=(0.0,), before=False, reference=False, bars=[0, 4], workers=1)
    for r in rows:
        assert r["ever|now|0"] <= fb.FALSE_PASS + 0.02, r


def test_at_its_date_every_bar_is_near_the_chosen_false_pass_rate_and_the_registered_bar_alone_is_not():
    rows = odds.odds(draws=300, sharpes=(0.0,), before=True, reference=False, ever=False, workers=1)
    assert [r["bar"] for r in rows] == NAMES
    for r in rows:
        assert r["at|now|0"] <= fb.FALSE_PASS + 0.02, r
    assert min(r["at|before|0"] for r in rows) >= 0.15                       # the audit's table: 0.19 (26 weeks) to about 0.5
    assert fb.PSR_MIN == pytest.approx(1 - 0.05 / 3)                         # the simulation restores the owner's number


def test_the_simulation_is_seeded():
    a = odds.odds(draws=40, sharpes=(0.0, 2.0), bars=[0], ever=False, workers=1)
    assert a == odds.odds(draws=40, sharpes=(0.0, 2.0), bars=[0], ever=False, workers=1)


def _days(values, start="2026-01-05"):
    return pd.Series(values, index=pd.date_range(start, periods=len(values), freq="D"), dtype=float)


def test_the_added_bar_never_changes_failed_or_collecting_and_never_makes_failed():
    assert fb.gate({"verdict": "FAILED", "weeks": 20}, _days([0.01] * 140)) == {"verdict": "FAILED", "weeks": 20}
    assert fb.gate({"verdict": "COLLECTING", "weeks": 3}, _days([0.01] * 21)) == {"verdict": "COLLECTING", "weeks": 3}
    rng = np.random.default_rng(5)
    weak = _days(rng.normal(0.0002, 0.003, 84))
    out = fb.gate({"verdict": "CANDIDATE", "weeks": 12}, weak)
    assert out["verdict"] == "COLLECTING" and out["psr_look_weeks"] == 12 and "apex/forward_bars.py" in out["bar_note"]


def test_a_strong_record_still_reads_candidate():
    rng = np.random.default_rng(6)
    strong = rng.normal(0.003, 0.003, 84)                                  # a daily Sharpe of 1: unmistakable at 12 weeks
    assert hl_shadow.verdict_core(_days(strong))["verdict"] == "CANDIDATE"
    s = _days(strong, start=str(statarb_shadow.START.date()))
    assert statarb_shadow.verdict(s, statarb_shadow.START + pd.Timedelta(weeks=12))["verdict"] == "CANDIDATE"


def test_between_looks_the_latest_look_decides():
    """Read every day, a no-edge record would cross a fixed PSR bar on some day; a look only counts at 12, 26 and 52 weeks."""
    rng = np.random.default_rng(7)
    flat = list(rng.normal(0.0, 0.003, 84))
    good = list(rng.normal(0.004, 0.003, 7 * 8))                          # weeks 13 to 20 are strong: the record's PSR is high by week 20
    r = _days(flat + good)
    assert fb.psr(r) >= fb.PSR_MIN and fb.psr(r.iloc[:84]) < fb.PSR_MIN
    assert fb.gate({"verdict": "CANDIDATE", "weeks": 20}, r)["verdict"] == "COLLECTING"           # still the 12-week reading
    more = _days(flat + good + list(rng.normal(0.004, 0.003, 7 * 6)))
    out = fb.gate({"verdict": "CANDIDATE", "weeks": 26}, more)
    assert out["verdict"] == "CANDIDATE" and out["psr_look_weeks"] == 26


def test_the_yield_bar_still_fails_a_book_under_cash():
    """verdict_yield takes the floor's verdict before the added bar: a book under the 4 % hurdle stays FAILED, not COLLECTING."""
    i = pd.date_range("2026-11-05", periods=7 * 12, freq="D")
    rng = np.random.default_rng(8)
    r = pd.Series(1e-4 + rng.normal(0, 1e-5, len(i)), index=i)            # about 3.7 % a year, positive every day
    assert hl_shadow.verdict_floor(r)["verdict"] == "CANDIDATE"
    assert hl_shadow.verdict_yield(r)["verdict"] == "FAILED"


def test_the_review_report_says_pass_only_where_the_verdict_would():
    """apex/fund/review.py judges on the same constants; a book the added bar holds at COLLECTING is NOT YET there, not PASS."""
    from apex.fund import review
    rule = review.registered_rule("hl_core") or review.registered_rule("multi_10")
    rng = np.random.default_rng(5)
    weak = _days(rng.normal(0.0008, 0.003, 84))                           # +1.8 % in 12 weeks: meets the 4 % bar, PSR 0.77
    assert hl_shadow.verdict_core(weak)["verdict"] == "COLLECTING" and review.judge(weak, rule) == "NOT YET"
    strong = _days(np.random.default_rng(6).normal(0.003, 0.003, 84))
    assert review.judge(strong, rule) == "PASS"
