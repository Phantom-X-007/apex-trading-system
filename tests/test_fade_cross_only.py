"""fade_cross_only on made-up prices: the pilot's cross-margin markets by the venue's own flags, the list frozen once, the pilot's size, a
book that never touches an isolated market, and a forward verdict that stays shut until its weekends exist and opens once."""
import json

import numpy as np
import pandas as pd
import pytest

from apex import fade_cross_only as fc
from apex import fade_forward as ff
from apex.live import stack_exec as se
from tests.test_fade_forward import HOUR, world

UNIVERSE = {"xyz": [{"name": "xyz:CL"}, {"name": "xyz:SILVER", "marginMode": None, "onlyIsolated": False}, {"name": "xyz:SP500"},
                    {"name": "xyz:XYZ100"}, {"name": "xyz:AAPL", "marginMode": "strictIsolated"}, {"name": "xyz:MSFT", "marginMode": "noCross"},
                    {"name": "xyz:NVDA", "onlyIsolated": True}, {"name": "xyz:TSLA", "marginMode": "strictIsolated"},
                    {"name": "xyz:SKHX", "marginMode": "strictIsolated"}, {"name": "xyz:GONE", "isDelisted": True}],
            "io": [{"name": "io:AAPL"}], "para": []}
CROSS = ["xyz:CL", "xyz:SILVER", "xyz:SP500", "xyz:XYZ100"]


def files(tmp_path, listed=UNIVERSE):
    u = tmp_path / "universe.json"
    u.write_text(json.dumps(listed), encoding="utf-8")
    return u, tmp_path / "frozen.json"


def test_the_cross_set_is_the_pilots_rule_on_the_venues_flags():
    assert fc.cross_markets(UNIVERSE) == CROSS
    assert set(se.ISOLATED) == {"noCross", "strictIsolated"}


def test_the_list_is_frozen_at_the_first_run_and_cannot_be_edited(tmp_path):
    u, f = files(tmp_path)
    first = fc.frozen_markets(u, f, pd.Timestamp("2026-11-22"))
    assert first["markets"] == CROSS and first["added_since"] == []
    later = dict(UNIVERSE, xyz=UNIVERSE["xyz"] + [{"name": "xyz:GOLD"}])
    u.write_text(json.dumps(later), encoding="utf-8")
    again = fc.frozen_markets(u, f)
    assert again["markets"] == CROSS and again["added_since"] == ["xyz:GOLD"] and again["frozen_at"] == first["frozen_at"]
    rec = json.loads(f.read_text())
    rec["markets"].append("xyz:AAPL")
    f.write_text(json.dumps(rec))
    with pytest.raises(SystemExit):
        fc.frozen_markets(u, f)


def test_the_pilot_size_is_the_stress_scale_then_the_net_cap():
    legs = pd.DataFrame({"side": [-1.0, -1.0, -1.0, -1.0], "w": [0.25] * 4, "u": 0.0, "cost": 0.0}, index=CROSS)
    k = fc.pilot_scale(legs)
    stress = se.FADE_STRESS_LOSS / se.FADE_STRESS_MOVE
    assert k == pytest.approx(min(1.0, stress) * se.NET_XYZ_CAP / stress)        # net -0.267 cut to -0.10
    hedged = pd.DataFrame({"side": [-1.0, 1.0], "w": [0.5, 0.5], "u": 0.0, "cost": 0.0}, index=CROSS[:2])
    assert fc.pilot_scale(hedged) == pytest.approx(stress)                     # no net, no cut


def test_an_isolated_market_never_enters_the_book():
    d = world()
    s = pd.Timestamp("2027-01-10")
    C = d["H4"]
    C.loc[s - 28 * HOUR:s + 12 * HOUR, "xyz:AAPL"] = 100.0
    C.loc[s + 16 * HOUR:s + 20 * HOUR, "xyz:AAPL"] = 110.0                       # a 10 % weekend move on an isolated market
    for m in CROSS:
        C.loc[s - 28 * HOUR:s + 20 * HOUR, m] = 100.0                             # the cross markets do not move
    prep = ff.prepare(d)
    assert fc.book_fn(CROSS)(d, s, prep) is None
    assert ff.weekend(d, s, prep, delist_exit=True) is not None                   # the full fade would trade it


def test_double_cost_costs_twice_and_the_exit_never_decides_the_side():
    d = world()
    s = pd.Timestamp("2027-01-17")
    C = d["H4"]
    for m in CROSS:
        C.loc[s - 28 * HOUR:s + 12 * HOUR, m] = 100.0
        C.loc[s + 16 * HOUR:s + 20 * HOUR, m] = 100.0
    C.loc[s + 16 * HOUR:s + 20 * HOUR, "xyz:CL"] = 103.0
    prep = ff.prepare(d)
    one = ff.weekend(d, s, prep, columns=CROSS, delist_exit=True)
    two = ff.weekend(d, s, prep, columns=CROSS, delist_exit=True, cost_mult=2.0)
    L = one[2]
    assert list(L.index) == ["xyz:CL"] and L.at["xyz:CL", "side"] == -1.0
    assert one[0] - two[0] == pytest.approx(float(L.at["xyz:CL", "cost"]))
    C.loc[s + 24 * HOUR, "xyz:CL"] = 200.0                                        # a wild exit changes the return, not the leg
    again = ff.weekend(d, s, prep, columns=CROSS, delist_exit=True)
    assert list(again[2].index) == ["xyz:CL"] and again[2].at["xyz:CL", "side"] == -1.0 and again[0] < one[0]


def test_the_forward_verdict_stays_locked_until_its_weekends_exist(tmp_path):
    u, f = files(tmp_path)
    opened = tmp_path / "opened.txt"
    early = world(end="2027-03-01")
    rep = fc.run(open_holdout=True, load=lambda: early, universe=u, frozen=f, reports=tmp_path, opened=opened, draws=3, restate=False,
                 now=pd.Timestamp("2027-03-01"))
    assert rep["holdout_status"].startswith("refused") and not opened.exists() and "forward" not in rep
    assert rep["forward_counts"]["weekends"] < ff.MIN_WEEKENDS


def test_the_forward_verdict_opens_once_and_records_it_first(tmp_path, monkeypatch):
    u, f = files(tmp_path)
    opened = tmp_path / "opened.txt"
    d = world()
    seen = {}
    real = fc.books
    def spy(*a, **k):
        seen["opened_first"] = opened.exists()
        return real(*a, **k)
    monkeypatch.setattr(fc, "books", spy)
    rep = fc.run(open_holdout=True, load=lambda: d, universe=u, frozen=f, reports=tmp_path, opened=opened, draws=3, restate=False,
                 now=pd.Timestamp("2027-07-10"))
    assert rep["holdout_status"] == "opened" and seen["opened_first"] and rep["build_check"]["pass"]
    assert rep["forward"]["research"]["weekends"] >= ff.MIN_WEEKENDS and set(rep["verdict"]["conditions"]) >= {"sharpe_above_0.5", "max_dd_within_15pct"}
    assert (tmp_path / "fade_cross_only_verdict.json").exists()
    again = fc.run(open_holdout=True, load=lambda: d, universe=u, frozen=f, reports=tmp_path, opened=opened, draws=3, restate=False)
    assert "opened before" in again["holdout_status"] and "forward" not in again
    assert opened.read_text().count("fade_cross_only") == 1


def test_the_restatement_is_labelled_not_evidence(tmp_path):
    u, f = files(tmp_path)
    rep = fc.run(load=lambda: world(end="2026-12-20"), universe=u, frozen=f, reports=tmp_path, opened=tmp_path / "o.txt", draws=0)
    r = rep["restatement_seen_dates"]
    assert r["label"].startswith("NOT EVIDENCE") and "less risk" in r["label"] and "control" not in r
    assert r["research"]["weekends"] > 40 and r["research"]["traded"] > 0
