"""The research queue keeps entries added while a study runs (2026-11-20: five queued during an 8-hour download were dropped)."""
import types

from apex import research_jobs as rj


def test_entries_added_during_a_run_are_run_and_none_is_lost(tmp_path, monkeypatch):
    q = tmp_path / "research_queue.txt"
    q.write_text("cap_study\nnot_a_study\n", encoding="utf-8")
    monkeypatch.setattr(rj, "QUEUE", q)
    monkeypatch.setattr(rj, "LOGS", tmp_path / "logs")
    ran = []

    def fake_run(cmd, stdout=None, stderr=None, timeout=None):
        ran.append(cmd[2] if len(cmd) > 2 else cmd)
        if len(ran) == 1:                                           # someone queues more while the first study runs
            q.write_text(q.read_text(encoding="utf-8") + "pit_audit\n", encoding="utf-8")
        return types.SimpleNamespace(returncode=0)
    monkeypatch.setattr(rj.subprocess, "run", fake_run)
    assert rj.main() == 0
    assert ran == ["apex.cap_study", "apex.pit_audit"] and q.read_text(encoding="utf-8") == ""
