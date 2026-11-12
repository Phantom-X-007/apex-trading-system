import os
import subprocess
import sys

import pytest

from apex import xyz_orb as orb
from apex.hl_outcomes import locked


def test_interrupted_journal_publish_keeps_previous_evidence(tmp_path, monkeypatch):
    orb._append(tmp_path, {"day": "2026-11-13", "status": "scored"})
    before = (tmp_path / "journal.jsonl").read_bytes()
    def fail(*args):
        raise OSError("publication interrupted")
    monkeypatch.setattr(orb.os, "replace", fail)
    with pytest.raises(OSError):
        orb._append(tmp_path, {"day": "2026-11-16", "status": "scored"})
    assert (tmp_path / "journal.jsonl").read_bytes() == before
    assert len(orb.journal(tmp_path)) == 1 and not list(tmp_path.glob("*.tmp"))


def test_torn_legacy_tail_is_never_silently_overwritten(tmp_path):
    p = tmp_path / "journal.jsonl"
    p.write_bytes(b'{"day":"2026-11-13"')
    with pytest.raises(ValueError, match="incomplete journal"):
        orb._append(tmp_path, {"day": "2026-11-16"})
    assert p.read_bytes() == b'{"day":"2026-11-13"'


def test_other_process_cannot_score_while_writer_lock_is_held(tmp_path):
    script = "from apex import xyz_orb as o; from pathlib import Path; import sys; " \
             "o.forward('2026-11-12',state=Path(sys.argv[1]))"
    with locked(tmp_path / "journal.jsonl", wait=0):
        p = subprocess.run([sys.executable, "-c", script, str(tmp_path)], capture_output=True, text=True, timeout=30)
    assert p.returncode != 0 and "TimeoutError" in p.stderr
    assert orb.forward("2026-11-12", state=tmp_path)["status"] == "before_defined_from"
