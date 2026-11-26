"""Tests proving run_master_all_stacks --loop and run_carry_book acquire their singleton locks."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from apex import singleton

REPO = Path(__file__).resolve().parents[1]


def test_run_carry_book_skips_cleanly_when_singleton_lock_is_held(tmp_path):
    h = singleton.hold("carry_book", root=tmp_path)
    assert h is not None
    try:
        r = subprocess.run(
            [sys.executable, "-X", "specialize=0", str(REPO / "scripts" / "run_carry_book.py"), "--root", str(tmp_path), "--if-due"],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode == 0
        assert "another tick holds" in r.stdout
    finally:
        h.release()


def test_run_master_all_stacks_loop_exits_3_when_singleton_lock_is_held(tmp_path):
    # Verify in a subprocess with singleton.ROOT pointed at tmp_path so we never touch repo state/locks.
    code = (
        "import sys; from pathlib import Path; "
        "from apex import singleton; "
        "singleton.ROOT = Path(sys.argv[1]); "
        "h = singleton.hold('master_all_stacks'); "
        "assert h is not None; "
        "import scripts.run_master_all_stacks as m; "
        "sys.argv = ['run_master_all_stacks.py', '--loop', '--offline']; "
        "m.main()"
    )
    r = subprocess.run(
        [sys.executable, "-X", "specialize=0", "-c", code, str(tmp_path)],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 3
    assert "another copy of master_all_stacks" in r.stdout
