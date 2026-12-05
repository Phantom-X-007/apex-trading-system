"""H-4 / H-5 (Lane B): fleet supervisor lock recovery and per-host state lease.

Runs the node suite tests/node/fleet_supervisor_recovery_lease.test.mjs (real `node -e` children in a temp dir, nothing
armed, no network) and pins the systemd unit: transient failures (exit 1) restart forever with a back-off, deliberate
refusals (exit 2/3) never restart, and the unit documents the host lease. Review fixes: a stale .recovery is cleared by one
start that exits 1 (never clear-and-continue), the lock records the pid namespace, a lost lock or lease stops every bot and
exits 2, generic host ids are refused.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
SUPERVISOR = ROOT / "deploy" / "fleet_supervisor.mjs"
UNIT = ROOT / "deploy" / "systemd" / "apex-mev-fleet.service"


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not re.search(r"ARMED|^APEX_FLEET_", k, re.I)}


def test_unit_restarts_transient_failures_and_never_refusals() -> None:
    unit = UNIT.read_text(encoding="utf-8")
    assert re.search(r"^StartLimitIntervalSec=0$", unit, re.M), "exit-1 retries must never hit a start limit"
    assert not re.search(r"^StartLimitBurst=", unit, re.M)
    assert re.search(r"^Restart=on-failure$", unit, re.M)
    assert re.search(r"^RestartPreventExitStatus=2 3$", unit, re.M)
    assert re.search(r"^RestartSec=5$", unit, re.M)
    assert re.search(r"^RestartSteps=\d+$", unit, re.M), "back-off between exit-1 retries (systemd >= 254)"
    assert re.search(r"^RestartMaxDelaySec=300$", unit, re.M)
    assert "systemd >= 254" in unit, "the back-off's systemd requirement is documented"
    assert re.search(r"^Environment=APEX_FLEET_HOST_ID=%H$", unit, re.M)
    assert "fleet_owner.json" in unit


def test_supervisor_source_reads_the_host_id_and_lease() -> None:
    src = SUPERVISOR.read_text(encoding="utf-8")
    for needle in ("APEX_FLEET_HOST_ID", "fleet_owner.json", "apex.fleet_owner.v1", "FLEET_LEASE_LOST", "LOCK_RECOVERY_STALE_CLEARED",
                   "LOCK_LOST", "/proc/self/ns/pid", "GENERIC_HOST_IDS", "verifyLockHeld", "failClosed"):
        assert needle in src, needle
    # the stale-recovery clearance never continues into the critical section, and never deletes a folder it did not judge
    enter = src[src.index("  enterRecovery(recovery) {"):src.index("  leaveRecovery(recovery, nonce) {")]
    after_clear = enter.split("this.clearStaleRecovery(")[1].splitlines()
    assert after_clear[1].strip() == "throw new LockError(", "clearing a stale recovery must exit 1"
    assert "fs.renameSync(recovery, grave)" in src and "st.ino === judged.ino" in src
    assert b"\r\n" not in SUPERVISOR.read_bytes()


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_node_recovery_lease_suite() -> None:
    proc = subprocess.run([NODE, "--test", "--test-reporter=tap", str(ROOT / "tests/node/fleet_supervisor_recovery_lease.test.mjs")],
                          cwd=ROOT, env=_clean_env(), capture_output=True, text=True, timeout=300, check=False)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-4000:]
    assert re.search(r"^# fail 0$", out, re.M), out[-2000:]
