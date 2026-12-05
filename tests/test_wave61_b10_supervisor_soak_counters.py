"""Wave 61 B10 PR2 (G5, Lane B): per-sleeve soak counters in deploy/fleet_supervisor.mjs status.

Runs the node suite tests/node/wave61_b10_fleet_supervisor_counters.test.mjs (real `node -e` children in a temp dir,
nothing armed, no network) and checks the dry-run plan for both Stage 1 hosts still resolves with every bot disarmed.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")
SUPERVISOR = ROOT / "deploy" / "fleet_supervisor.mjs"
COUNTERS = ("first_started_ms", "cumulative_uptime_ms", "restarts_total", "last_exit_code", "deadman_stops_total")


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not re.search(r"ARMED|^APEX_FLEET_", k, re.I)}
    env.update(extra or {})
    return env


def test_status_snapshot_exposes_every_counter() -> None:
    src = SUPERVISOR.read_text(encoding="utf-8")
    for key in COUNTERS:
        assert f"{key}:" in src, key
    assert b"\r\n" not in SUPERVISOR.read_bytes()


@needs_node
def test_node_counter_suite() -> None:
    proc = subprocess.run([NODE, "--test", "--test-reporter=tap", str(ROOT / "tests/node/wave61_b10_fleet_supervisor_counters.test.mjs")],
                          cwd=ROOT, env=_clean_env(), capture_output=True, text=True, timeout=300, check=False)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-4000:]
    assert re.search(r"^# fail 0$", out, re.M), out[-2000:]


def _template_env(name: str) -> dict[str, str]:
    """The FLEET / PROFILE / ARMED lines of a Stage 1 env template (no secrets live in the templates)."""
    out: dict[str, str] = {}
    for line in (ROOT / "deploy" / "env_templates" / name).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if re.match(r"^APEX_(FLEET_(PROFILE|ONLY|LIVE_ARMED)|UNIVERSAL_FLEET_MASTER_ARMED)$", key):
            out[key] = value
    return out


@needs_node
@pytest.mark.parametrize("template", ["stage1_7_tokyo.env.example", "stage1_7_eu.env.example"])
def test_dry_run_plan_for_stage1_templates_stays_disarmed(template: str) -> None:
    env = _template_env(template)
    assert env.get("APEX_FLEET_LIVE_ARMED") == "0"
    proc = subprocess.run([NODE, str(SUPERVISOR), "--dry-run-plan"], cwd=ROOT, env=_clean_env(env),
                          capture_output=True, text=True, timeout=120, check=False)
    assert proc.returncode == 0, (proc.stdout + proc.stderr)[-2000:]
    plan = json.loads(proc.stdout)
    assert plan["fleet_live_armed"] is False
    assert plan["summary"]["live_armed_effective"] == 0
    assert plan["summary"]["supervised"] >= 2
