"""Audit Y02: the server's hourly loop (scripts/hl_tick.py) records how long each step took.

The PC's fund_tick overruns its 42-minute deadline (state/fund/health.json: fwd_desk TimedOut, count 5, on the 2026-11-21 snapshot), but
neither tick records a step's duration: the only way to see where the hour went was the files' modification times. The server inherits
the same steps without a deadline, so a pass can run past the next hour's limit checks with nothing saying which step held it."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import hl_tick as tick  # noqa: E402


def test_each_step_s_duration_is_in_the_last_pass_record(tmp_path, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(tick.time, "monotonic", lambda: now[0])

    def taking(s, fail=False):
        def step():
            now[0] += s
            if fail:
                raise ValueError("boom")
            return "ok"
        return step
    tick.once({"slow": taking(12.5), "bad": taking(0.0, fail=True), "fast": taking(100.0)}, health=tmp_path / "health.json",
              last_pass=tmp_path / "last.json")
    rec = json.loads((tmp_path / "last.json").read_text(encoding="utf-8"))
    assert rec["steps_s"] == {"slow": 12.5, "bad": 0.0, "fast": 100.0}
    assert rec["failed"] == ["bad"] and rec["total_s"] == 112.5
