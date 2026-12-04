"""W62 A2: desk-book days lost to recorder gaps are journalled, never decided late, and the registered window is unchanged.

The 23:00 reading with the 22:00 and 21:00 hours standing in is part of the registered design (docs/HL_EDGE.md section 46), so the scored
books keep it. A wider window is proposed as separate books in docs/pending/W62_DESK_BOOKS_WIDE_WINDOW.md; `signals(stand_in_h=...)` is
the hook it would use, and it must stay causal.
"""
import json

import numpy as np
import pandas as pd

from apex import desk_books as db
from apex import tape_lab as tl

COINS = [f"C{i:02d}" for i in range(20)]
DAY = pd.Timestamp("2026-11-12")


def _panel(hours=30):
    idx = pd.date_range(DAY - pd.Timedelta(hours=hours), periods=hours + 30, freq="h")
    frame = lambda v: pd.DataFrame(v, index=idx, columns=COINS)
    return {"mid_close": frame(100.0), "ntl": frame(1e6), "spread_bp": frame(1.0), "funding": frame(0.0), "skill_flow": frame(0.0)}


def _sig(row, p):
    return {b: pd.Series(np.arange(20, dtype=float), index=COINS) for b in db.BOOKS}


PX = lambda: {c: 100.0 for c in COINS}


def test_the_registered_stand_in_window_is_unchanged():
    assert db.STAND_IN_H == 2 and db.LAST_HOUR == 12                    # 21:00-23:00 UTC, decided before 12:00 (HL_EDGE section 46)
    import inspect
    assert inspect.signature(db.signals).parameters["stand_in_h"].default == db.STAND_IN_H


def test_a_day_the_recorder_missed_is_journalled_and_never_decided_after_the_deadline(tmp_path):
    p = _panel()
    short = {k: v[v.index < DAY - pd.Timedelta(hours=3)] for k, v in p.items()}       # the evening is missing
    for minutes in (6, 66, 126):
        assert db.decide(tmp_path, DAY + pd.Timedelta(minutes=minutes), short, PX, _sig)["status"] == "waiting for the 23:00 hour"
    assert db.decide(tmp_path, DAY + pd.Timedelta(hours=db.LAST_HOUR), short, PX, _sig)["status"] == "past the hour for today"
    # The tape arrives late (a backfill, a restored folder): the day stays missed, nothing is decided for it.
    assert db.decide(tmp_path, DAY + pd.Timedelta(hours=db.LAST_HOUR, minutes=30), p, PX, _sig)["status"] == "past the hour for today"
    assert db.journal(tmp_path) == []
    m = db.misses(tmp_path)
    assert [(x["day"], x["status"]) for x in m] == [("2026-11-12", "waiting for the 23:00 hour"), ("2026-11-12", "past the hour for today")]
    assert db.missed_days(tmp_path) == [{"day": "2026-11-12", "reason": "waiting for the 23:00 hour"}]


def test_a_decided_day_writes_no_miss_and_the_status_line_counts_lost_days(tmp_path):
    p = _panel()
    assert db.decide(tmp_path, DAY + pd.Timedelta(minutes=6), p, PX, _sig)["status"] == "ok"
    assert db.decide(tmp_path, DAY + pd.Timedelta(hours=1), p, PX, _sig)["status"] == "decided today"
    assert db.misses(tmp_path) == []
    nxt = DAY + pd.Timedelta(days=1)
    db.decide(tmp_path, nxt + pd.Timedelta(minutes=6), p, PX, lambda row, p: {})                  # no reading
    db.decide(tmp_path, nxt + pd.Timedelta(hours=db.LAST_HOUR), p, PX, lambda row, p: {})
    assert db.missed_days(tmp_path) == [{"day": "2026-11-13", "reason": "no reading for today"}]
    assert "1 decision day(s) lost since the last decision (2026-11-13: no reading for today)" in db.status_line(tmp_path)


def test_a_torn_miss_line_does_not_hide_the_others(tmp_path):
    (tmp_path / db.MISSES).write_text(json.dumps({"day": "2026-11-12", "status": "past the hour for today"}) + "\n{\"day\": ", encoding="utf-8")
    assert db.missed_days(tmp_path) == [{"day": "2026-11-12", "reason": "no tick before the deadline"}]


def test_a_wider_stand_in_window_only_reads_hours_at_or_before_the_reading(tmp_path, monkeypatch):
    """Causality of the proposed wide-window variant: future hours never change it, and it finds a reading the registered window cannot."""
    monkeypatch.setattr(db, "FLOW_MIN", 1)
    p = _panel()
    row = DAY - pd.Timedelta(hours=1)
    p["ntl"].loc[row - pd.Timedelta(hours=3):row] = 0.0                 # 20:00-23:00 lost: the registered window has nothing
    p["skill_flow"].loc[row - pd.Timedelta(hours=4)] = pd.Series(np.arange(20, dtype=float), index=COINS)
    args = (tmp_path / "w", tmp_path / "l", tmp_path / "t", tmp_path / "k")
    assert db.signals(row, p, *args) == {}
    wide = db.signals(row, p, *args, stand_in_h=5)
    assert wide["informed_flow"].idxmax() == "C19" and len(wide["informed_flow"]) >= tl.MIN_COINS
    future = {k: v.copy() for k, v in p.items()}
    after = future["mid_close"].index > row
    for k in future:
        future[k].loc[after] = np.random.default_rng(0).normal(size=future[k].loc[after].shape) * 1e6
    again = db.signals(row, future, *args, stand_in_h=5)
    pd.testing.assert_series_equal(wide["informed_flow"], again["informed_flow"])
