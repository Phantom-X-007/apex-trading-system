"""Audit S09: the app says "ready for review" only on a book's own registered verdict (apex/app/data.py notices and research_desk)."""
from __future__ import annotations

import json

import numpy as np

from apex.app import data as D


def _row(verdict, weeks=4, ret=0.01):
    return {"name": "lab_book", "where": "forward", "tested": "passed", "forward": {"verdict": verdict, "weeks": weeks, "return": ret}}


def _said(notes):
    return [n["text"] for n in notes if n["kind"] == "candidate"]


def test_four_weeks_and_a_gain_is_not_ready_for_review_while_the_verdict_is_collecting():
    """Until 2026-11-21 four calendar weeks and any gain said "ready for review", which a book with no edge does about half the time."""
    assert _said(D.notices([_row("COLLECTING", weeks=4, ret=0.01)], {})) == []
    assert _said(D.notices([_row("COLLECTING", weeks=11, ret=0.05)], {})) == []


def test_a_registered_candidate_or_pass_is_still_announced():
    for v in ("CANDIDATE", "PASSED"):
        (text,) = _said(D.notices([_row(v, weeks=12)], {}))
        assert "lab_book" in text and "ready for review" in text and f"({v})" in text
    assert _said(D.notices([_row("FAILED", weeks=12)], {})) == []


def _desk_journal(tmp_path, monkeypatch, nets):
    st = tmp_path / "state"
    (st / "desk_books").mkdir(parents=True)
    eq, lines = 1.0, []
    for i, n in enumerate(nets):
        eq *= 1 + n
        lines.append({"day": f"2026-10-{1 + i:02d}" if i < 31 else f"2026-11-{i - 30:02d}", "book": "whale_follow", "weights": {"BTC": 0.1},
                      "net": n, "cost": 0.0, "equity": eq, "scored": True})
    (st / "desk_books" / "journal.jsonl").write_text("".join(json.dumps(j) + "\n" for j in lines), encoding="utf-8")
    monkeypatch.setattr(D, "STATE", st)
    D.CACHE._d.clear()
    desk = D.research_desk()
    D.CACHE._d.clear()
    return desk


def test_a_desk_book_with_28_days_and_a_tiny_gain_is_not_ready(tmp_path, monkeypatch):
    """HL_EDGE 46's bar is t >= 3.9 and both halves positive at the look; until 2026-11-21 the notice needed 28 days and any gain."""
    rng = np.random.default_rng(3)
    nets = list(rng.normal(0.0, 0.01, 28))
    nets[-1] += 0.0001 - (np.prod([1 + n for n in nets]) - 1)          # ends up +0.01 %: a gain, and nothing like the bar
    desk = _desk_journal(tmp_path, monkeypatch, nets)
    (b,) = desk["books"]
    assert b["days"] == 28 and b["return"] > 0 and b["verdict"] != "CANDIDATE" and b["ready"] is False
    assert _said(D.notices([], {}, desk)) == []


def test_a_desk_book_at_its_registered_candidate_is_ready(tmp_path, monkeypatch):
    rng = np.random.default_rng(4)
    desk = _desk_journal(tmp_path, monkeypatch, list(0.004 + rng.normal(0.0, 0.002, 28)))
    (b,) = desk["books"]
    assert b["verdict"] == "CANDIDATE" and b["ready"] is True
    (text,) = _said(D.notices([], {}, desk))
    assert "whale_follow" in text and "CANDIDATE" in text
