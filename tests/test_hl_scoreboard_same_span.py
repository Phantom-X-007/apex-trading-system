"""The scoreboard's testnet row against its paper runner over the identical hours, and stale equity marked as such. Offline, temporary state."""
import json

import pandas as pd
import pytest

from apex import hl_scoreboard as sb
from apex.live import testnet_gap as tg

NOW = pd.Timestamp("2026-11-12 06:30")


def write_lines(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def journals(tmp_path):
    ex = tmp_path / "hl_core_exec"
    write_lines(ex / "stack_max" / "journal.jsonl", [{"ran": t, "equity": e} for t, e in (
        ("2026-11-08T13:20:00", 10000.0), ("2026-11-09T02:06:00", 10148.0), ("2026-11-10T06:18:00", 10073.0), ("2026-11-11T23:21:00", 10022.0))])
    write_lines(ex / "stack_max" / "testnet" / "journal.jsonl", [{"ran": t, "equity": e} for t, e in (
        ("2026-11-09T05:03:00", 700.0), ("2026-11-09T05:05:00", 1000.0), ("2026-11-11T05:20:00", 990.0), ("2026-11-12T06:20:00", 980.0))])
    return ex


def saved_gap(ex, to="2026-11-12 06:20:00"):
    g = {"runner": "stack_max", "status": "ok", "from": "2026-11-09 05:05:00", "to": to, "testnet_return": -0.0200, "paper_return_modelled": -0.0110,
         "gap_to_paper": -0.0090, "gap_to_paper_prices": -0.0085,
         "parts": {"testnet_prices": -0.004, "tracking": -0.007, "funding_testnet": 0.0045, "funding_tracking": -0.0001, "fees": -0.0008,
                   "slippage": -0.0011, "paper_costs": -0.0016, "rest": 0.0011}}
    p = ex / "stack_max" / "testnet" / tg.OUT
    p.write_text(json.dumps(g), encoding="utf-8")


def test_stale_flag_after_two_hours_of_no_journal_writes(tmp_path):
    ex = journals(tmp_path)
    paper = sb.runner_row(ex / "stack_max" / "journal.jsonl", now=NOW)
    copy = sb.runner_row(ex / "stack_max" / "testnet" / "journal.jsonl", now=NOW)
    assert paper["stale"] and paper["age_h"] == pytest.approx(7.15)
    assert not copy["stale"]
    assert not sb.runner_row(ex / "stack_max" / "journal.jsonl", now=pd.Timestamp("2026-11-12 01:00"))["stale"]
    rows = {l.split()[0]: l for l in sb.runner_lines(tmp_path / "shadow", ex, now=NOW) if l.startswith("stack_max")}
    assert "last trade, 11-11 23:21 UTC (7.2 h ago)" in rows["stack_max"] and "stale" not in rows["stack_max"]
    assert "stale" not in rows["stack_max/testnet"]
    later = {l.split()[0]: l for l in sb.runner_lines(tmp_path / "shadow", ex, now=NOW + pd.Timedelta(hours=24)) if l.startswith("stack_max")}
    assert "stale (31." in later["stack_max"] and "no trade in over a day" in later["stack_max"]


def test_runner_figures_are_unchanged_by_the_flag(tmp_path):
    ex = journals(tmp_path)
    r = sb.runner_row(ex / "stack_max" / "journal.jsonl", now=NOW)
    assert r["total"] == pytest.approx(10022.0 / 10000.0 - 1) and r["equity"] == 10022.0
    t = sb.runner_row(ex / "stack_max" / "testnet" / "journal.jsonl", now=NOW, resets=[pd.Timestamp("2026-11-09 05:04")])   # the owner's reset
    assert t["total"] == pytest.approx(0.98 - 1) and t["transfers"] == 1
    u = sb.runner_row(ex / "stack_max" / "testnet" / "journal.jsonl", now=NOW)      # no reset recorded: the +42.9 % is kept (HL_EDGE 95)
    assert u["transfers"] == 0 and u["large_moves_kept"] == 1 and u["total"] == pytest.approx(980.0 / 700.0 - 1)


def test_same_span_row_for_the_testnet_copy(tmp_path):
    ex = journals(tmp_path)
    saved_gap(ex)
    out = sb.runner_lines(tmp_path / "shadow", ex, now=NOW)
    i = next(k for k, l in enumerate(out) if l.startswith("stack_max/testnet"))
    same = out[i + 1]
    assert "same span 2026-11-09 05:05 to 2026-11-12 06:20" in same
    assert "testnet copy -2.00%" in same and "stack_max paper -1.10%" in same and "gap -0.90%" in same
    assert "computed" not in same                                           # the split is current
    # the paper journal over its nearest cycles: from its cycle before the copy started (02:06) to its last before the copy's last
    assert f"{10022.0 / 10148.0 - 1:+.2%}" in out[i + 2] and "11-09 02:06 to 11-11 23:21" in out[i + 2]


def test_same_span_row_says_when_the_split_is_behind_or_missing(tmp_path):
    ex = journals(tmp_path)
    out = sb.runner_lines(tmp_path / "shadow", ex, now=NOW)
    assert any("same span: not computed yet" in l for l in out)
    saved_gap(ex, to="2026-11-12 01:20:00")
    out = sb.runner_lines(tmp_path / "shadow", ex, now=NOW)
    assert any("computed 5.0 h before the copy's last cycle" in l for l in out)


def test_since_starts_from_the_cycle_at_or_before_it(tmp_path):
    ex = journals(tmp_path)
    r = sb.runner_row(ex / "stack_max" / "journal.jsonl", since=pd.Timestamp("2026-11-09 05:03"), until=pd.Timestamp("2026-11-11 00:00"), now=NOW)
    assert r["start"] == pd.Timestamp("2026-11-09 02:06") and r["last"] == pd.Timestamp("2026-11-10 06:18")
    assert r["total"] == pytest.approx(10073.0 / 10148.0 - 1)


def test_a_handed_over_copy_is_an_ended_record_not_stale(tmp_path):
    ex = journals(tmp_path)
    (ex / "stack_max" / "testnet" / "testnet_status.json").write_text(json.dumps({"status": "handed_over", "to": "stack"}), encoding="utf-8")
    rows = {l.split()[0]: l for l in sb.runner_lines(tmp_path / "shadow", ex, now=NOW + pd.Timedelta(days=3)) if l.startswith("stack_max")}
    assert "handed over to stack" in rows["stack_max/testnet"] and "stale" not in rows["stack_max/testnet"]
