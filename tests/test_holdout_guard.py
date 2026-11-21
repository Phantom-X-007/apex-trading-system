"""apex/validation/holdout.py: a holdout is opened once (GROUND_TRUTH section 5, audit S06). The opening is recorded before anything is
read, a second opening under the same registration is refused and reads nothing, and an owner-approved re-read is recorded with both code hashes."""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from apex import cap_study as cs
from apex import statarb as sa
from apex.validation import holdout as ho

ROOT = Path(__file__).resolve().parents[1]


def _mod(tmp_path: Path, text: str = "x = 1\n") -> Path:
    p = tmp_path / "study.py"
    p.write_text(text, encoding="utf-8")
    return p


def test_first_opening_is_recorded_and_a_second_is_refused(tmp_path):
    src, opened = _mod(tmp_path), tmp_path / "reports" / "study_opened.txt"
    assert ho.open_once("study", opened, str(src), now=pd.Timestamp("2026-11-21 08:00", tz="UTC")) is False
    assert opened.read_text(encoding="utf-8").split() == ["study"]
    rec = [json.loads(line) for line in (opened.parent / ho.RECORDS).read_text(encoding="utf-8").splitlines()]
    assert rec[0]["name"] == "study" and rec[0]["opened"] == "2026-11-21T08:00:00Z" and rec[0]["code_hash"] == ho.code_hash(str(src))
    assert rec[0]["commit"]
    with pytest.raises(SystemExit, match="opened before"):
        ho.open_once("study", opened, str(src))
    assert opened.read_text(encoding="utf-8").split() == ["study"] and len((opened.parent / ho.RECORDS).read_text().splitlines()) == 1
    assert ho.open_once("other", opened, str(src)) is False                 # another name in the same file is its own registration


def test_an_opening_written_by_the_old_code_is_honoured(tmp_path):
    opened = tmp_path / "o.txt"
    opened.write_text("2026-11-01T00:00:00+00:00 xa_pairs holdout opened: Sharpe 0.40\nstudy\n", encoding="utf-8")
    for name in ("xa_pairs", "study"):
        with pytest.raises(SystemExit):
            ho.open_once(name, opened, str(_mod(tmp_path)))


def test_an_approved_reread_needs_this_code_hash_and_records_both(tmp_path):
    src, opened = _mod(tmp_path), tmp_path / "o.txt"
    ho.open_once("study", opened, str(src))
    first = ho.code_hash(str(src))
    src.write_text("x = 2  # the scorer's bug fixed\n", encoding="utf-8")
    approval = tmp_path / "study_REOPEN_APPROVED"
    approval.write_text(first + "\n", encoding="utf-8")                    # approved for the old code: the changed code is still refused
    with pytest.raises(SystemExit):
        ho.open_once("study", opened, str(src))
    approval.write_text(ho.code_hash(str(src)) + "\n", encoding="utf-8")
    assert ho.open_once("study", opened, str(src)) is True
    last = json.loads((tmp_path / ho.RECORDS).read_text(encoding="utf-8").splitlines()[-1])
    assert last["previous_code_hash"] == first and last["code_hash"] == ho.code_hash(str(src)) and last["reopen_approved"]


def test_the_hash_ignores_line_endings(tmp_path):
    a, b = tmp_path / "a.py", tmp_path / "b.py"
    a.write_bytes(b"x = 1\ny = 2\n")
    b.write_bytes(b"x = 1\r\ny = 2\r\n")
    assert ho.code_hash(str(a)) == ho.code_hash(str(b))


def test_no_study_prints_the_old_repeat_note_any_more():
    """The old guard printed 'opened before, so this repeats the same numbers' and read the holdout again (about 40 modules)."""
    left = [p.name for p in (ROOT / "apex").rglob("*.py") if "so this repeats the same numbers" in p.read_text(encoding="utf-8", errors="ignore")]
    assert left == []


def test_cap_study_second_opening_reads_nothing(monkeypatch, tmp_path):
    """A refusal comes before the holdout is replayed: measure is called for development only."""
    monkeypatch.setattr(cs, "OPENED", tmp_path / "opened.txt")
    cs.OPENED.write_text("cap_study\n", encoding="utf-8")
    monkeypatch.setattr(cs, "prepare", lambda d: {})
    monkeypatch.setattr(cs, "cut", lambda d, e: d)
    monkeypatch.setattr(cs, "provenance", lambda d: {"coins": 0, "binance_funding_coins": 0, "band_coins": []})
    monkeypatch.setattr(cs, "coverage", lambda *a: {"days": 1, "carry_days_held": 1, "carry_legs_mean": 1, "band_days_held": 1})
    calls = []
    monkeypatch.setattr(cs, "measure", lambda *a, **k: calls.append(k.get("report_from")) or {"5%": {"cap": 0.05}})
    monkeypatch.setattr(cs, "choose", lambda dev: 0.05)
    monkeypatch.setattr(cs, "table", lambda *a: "")
    with pytest.raises(SystemExit, match="opened before"):
        cs.run(lambda: {}, open_holdout=True, now=pd.Timestamp("2026-11-21"), out_dir=tmp_path)
    assert calls == [None]


def test_statarb_records_the_opening_before_it_scores_the_holdout(monkeypatch, tmp_path):
    """statarb wrote its line after the holdout was scored, with the score in it; a crash in between left no trace."""
    monkeypatch.setattr(sa, "OPENED", tmp_path / "statarb_opened.txt")
    idx = pd.date_range("2024-01-01", "2026-12-31")
    monkeypatch.setattr(sa, "prepare", lambda d: {"spreads": []})
    good = pd.Series([0.01 if i % 2 else -0.006 for i in range(len(idx))], index=idx)
    monkeypatch.setattr(sa, "run", lambda prep, gated, **k: (-good if "rng" in k else good, 10))     # the random controls lose
    real_part = sa._part

    def part(r, a, b):
        if a == sa.HOLD_START:
            assert sa.OPENED.exists() and sa.BOOKS[0] in sa.OPENED.read_text().split()    # recorded before the holdout is read
            raise RuntimeError("crash while scoring")
        return real_part(r, a, b)
    monkeypatch.setattr(sa, "_part", part)
    monkeypatch.setattr(sa, "DEV_SHARPE", -99.0)
    with pytest.raises(RuntimeError):
        sa.evaluate({}, controls=2)
    assert sa.BOOKS[0] in sa.OPENED.read_text().split()                     # the crash still counts as the one opening
    monkeypatch.setattr(sa, "_part", real_part)
    out = sa.evaluate({}, controls=2)
    assert "opened before" in out[sa.BOOKS[0]]["verdict"] and "holdout_sharpe" not in out[sa.BOOKS[0]]
    assert "holdout_sharpe" in out[sa.BOOKS[1]]                             # the other book opened now, and its one reading is kept
    lines = sa.OPENED.read_text().splitlines()
    assert any(sa.BOOKS[1] in ln.split() and "Sharpe" in ln for ln in lines)
