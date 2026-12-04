"""TWAP event counter on fixture tapes (no real state is read)."""
from __future__ import annotations

import gzip
import json
from pathlib import Path

import pandas as pd
import pytest

from apex import twap_event_counter as tc


def _row(user, tid, status, event, seen, coin="BTC", available_at=None):
    r = {"key": f"{user}:{tid}:{status}:{event}", "user": user, "twap_id": str(tid), "coin": coin, "status": status, "event": event,
         "seen": seen, "side": 1, "size": 1.0, "executed": 0.0, "executed_notional": 0.0, "start_ms": 0}
    if available_at:
        r["available_at"] = available_at
    return r


START = "2026-11-11 11:00:00"
ROWS = [
    _row("a", 1, "terminated", "2026-11-10 09:00:00", "2026-11-11 11:00:05"),                 # before start: excluded
    _row("a", 2, "activated", "2026-11-11 12:00:00", "2026-11-11 12:30:00"),                  # live when seen
    _row("a", 2, "finished", "2026-11-11 14:00:00", "2026-11-11 14:30:00"),
    _row("b", 3, "activated", "2026-11-12 01:00:00", "2026-11-12 03:00:00"),                  # already finished when first seen
    _row("b", 3, "finished", "2026-11-12 02:00:00", "2026-11-12 03:00:00"),
    _row("b", 4, "activated", "2026-11-12 05:00:00", "2026-11-12 05:10:00", coin="xyz:TSLA", available_at="2026-11-12 05:10:09"),
    _row("b", 4, "error", "2026-11-12 05:20:00", "2026-11-12 06:10:00", coin="xyz:TSLA"),
    _row("c", 5, "terminated", "2026-11-13 00:00:00", "2026-11-13 01:00:00"),                 # terminal only, never seen active
    _row("c", 6, "activated", "2026-11-13 02:00:00", "2026-11-13 02:05:00"),                  # duplicate key rows: still one TWAP
    _row("c", 6, "activated", "2026-11-13 02:00:00", "2026-11-13 03:05:00"),
]


def _tape(tmp: Path, rows, start=START, split=2) -> Path:
    st = tmp / "twap_lifecycle"
    (st / "events").mkdir(parents=True)
    (st / "registry.json").write_text(json.dumps({"started": start, "design": "HL_EDGE section 51"}), encoding="utf-8")
    for i in range(0, len(rows), split):
        blob = "\n".join(json.dumps(r) for r in rows[i:i + split]).encode("utf-8")
        (st / "events" / f"2026111{i:02d}T000000.jsonl.gz").write_bytes(gzip.compress(blob))
    with open(st / "polls.jsonl", "w", encoding="utf-8") as f:
        f.write(json.dumps({"started": "x", "completed": "2026-11-13 03:05:01", "wallets": [{"user": "a", "ok": True}, {"user": "b", "ok": False}]}))
        f.write("\n")
    return st


def test_counts_on_fixture():
    c = tc.count_events(ROWS, pd.Timestamp(START))
    assert c["rows_since_start"] == 9
    assert c["distinct_twaps"] == {"total": 5, "core": 4, "builder_dex": 1}
    assert c["live_seen_twaps"] == {"total": 3, "core": 2, "builder_dex": 1}            # twaps 2, 4, 6 (3 was over when first seen)
    assert c["terminal_twaps"] == {"total": 2, "core": 1, "builder_dex": 1}             # 4 (error), 5 (terminated)


def test_progress_from_tape_and_floor(tmp_path):
    st = _tape(tmp_path, ROWS)
    p = tc.twap_event_progress(st, floor=3)
    assert p["status"] == "COUNTED" and p["count"] == 3 and p["reached"] and p["progress"] == 1.0 and p["verdict"] is None
    assert p["last_poll"] == {"completed": "2026-11-13 03:05:01", "wallets": 2, "wallets_ok": 1}
    q = tc.twap_event_progress(st, floor=60)
    assert q["count"] == 3 and not q["reached"] and q["progress"] == 0.05


def test_count_is_order_and_segmentation_invariant(tmp_path):
    a = tc.twap_event_progress(_tape(tmp_path / "a", ROWS, split=1))["counts"]
    b = tc.twap_event_progress(_tape(tmp_path / "b", list(reversed(ROWS)), split=4))["counts"]
    assert a == b


def test_missing_recorder_and_corrupt_segment(tmp_path):
    assert tc.twap_event_progress(tmp_path / "none")["status"] == "NO_RECORDER"
    st = _tape(tmp_path, ROWS)
    (st / "events" / "zzz.jsonl.gz").write_bytes(b"not gzip")
    with pytest.raises(tc.TapeError):
        tc.twap_event_progress(st)


def test_cli_json(tmp_path, capsys):
    st = _tape(tmp_path, ROWS)
    assert tc.main(["--state", str(st), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["count"] == 3 and out["count_basis"] == "live_seen_twaps"
