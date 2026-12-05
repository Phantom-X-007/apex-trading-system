"""W62 (Lane B): deploy/fleet_supervisor.mjs --state-root / APEX_FLEET_STATE_ROOT.

Runs the node suite tests/node/w62_supervisor_state_root.test.mjs (stub bots in temp roots, nothing armed, no network) and
checks the real checkout's supervisor from the Stage 1 soak tool's side: it now takes a state root, its read-only
--dry-run-plan puts every path under that root and lists the sleeves whose own code fixes their state in state/paper,
and the soak's preflight stops refusing a dedicated state root for plans without those sleeves.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from apex import stage1_dry_run_soak as soak

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
SUPERVISOR = ROOT / "deploy" / "fleet_supervisor.mjs"


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not re.search(r"ARMED|^APEX_FLEET_", k, re.I)}


def test_soak_tool_sees_the_flag_and_lf_endings() -> None:
    assert soak.supervisor_supports_state_root(ROOT) is True
    src = SUPERVISOR.read_bytes()
    assert b"\r\n" not in src and b"APEX_FLEET_STATE_ROOT" in src and b"STATE_NOT_RELOCATABLE" in src


def test_soak_preflight_state_root_now_passes_for_relocatable_plans(tmp_path: Path) -> None:
    sr = soak.default_state_root(ROOT)
    assert soak.state_root_problems(ROOT, sr, "eu-solana", "real") == []
    assert soak.state_root_problems(ROOT, sr, "tokyo-v3", "real") == [
        "STATE_ROOT_FIXED_DIR_SLEEVES:mev_bot_v3,mev_bot_felix_v3,mev_bot_atom"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_real_checkout_plan_relocates_everything_and_lists_fixed_sleeves(tmp_path: Path) -> None:
    sr = tmp_path / "paper_state"
    proc = subprocess.run([NODE, str(SUPERVISOR), "--dry-run-plan", "--state-root", str(sr), "--profile", "tokyo-v3"],
                          cwd=ROOT, env=_clean_env(), capture_output=True, text=True, timeout=120, check=False)
    assert proc.returncode == 0, proc.stderr[-2000:]
    plan = json.loads(proc.stdout)
    base = str(sr.resolve()).replace("\\", "/")
    assert plan["state_root"] == base and plan["state_root_default"] is False
    assert sorted(plan["state_not_relocatable"]) == sorted(soak.FIXED_STATE_DIR_SLEEVES)
    assert set(plan["state_not_relocatable"]) == set(soak.FIXED_STATE_DIR_SLEEVES)     # the soak's list matches the supervisor's
    for b in plan["bots"]:
        assert b["state_dir"].startswith(base + "/") and b["halt_file"].startswith(base + "/"), b["id"]
        assert b["live_armed_effective"] == "0"
        if b["id"] in soak.FIXED_STATE_DIR_SLEEVES:
            assert b["plan"] != "SUPERVISE" and b["state_relocatable"] is False, b["id"]
        if b["id"] in ("mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom"):                    # selected by tokyo-v3, never spawned
            assert b["plan"] == "DISABLED (STATE_NOT_RELOCATABLE)", b["id"]
        if b["id"] == "mev_bot":
            assert b["plan"] == "DISABLED"                                                    # not in tokyo-v3 at all
    for p in (plan["paths"]["lock"], plan["paths"]["status"], plan["paths"]["owner_lease"], plan["global_halt"]["path"]):
        assert p.startswith(base + "/"), p
    assert not sr.exists(), "a plan writes nothing"


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_real_checkout_default_plan_is_unchanged() -> None:
    proc = subprocess.run([NODE, str(SUPERVISOR), "--dry-run-plan"], cwd=ROOT, env=_clean_env(), capture_output=True, text=True,
                          timeout=120, check=False)
    assert proc.returncode == 0, proc.stderr[-2000:]
    plan = json.loads(proc.stdout)
    assert plan["state_root"] == "state/paper" and plan["state_root_default"] is True
    assert plan["paths"]["lock"] == "state/paper/fleet_supervisor.lock"
    assert plan["paths"]["owner_lease"] == "state/paper/fleet_owner.json"
    assert plan["global_halt"]["path"] == "state/paper/GLOBAL_HALT"
    assert not any(b["plan"] == "DISABLED (STATE_NOT_RELOCATABLE)" for b in plan["bots"])


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_node_state_root_suite() -> None:
    proc = subprocess.run([NODE, "--test", "--test-reporter=tap", str(ROOT / "tests/node/w62_supervisor_state_root.test.mjs")],
                          cwd=ROOT, env=_clean_env(), capture_output=True, text=True, timeout=300, check=False)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-4000:]
    assert re.search(r"^# fail 0$", out, re.M), out[-2000:]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_real_checkout_relocated_plan_is_forced_disarmed_and_watches_the_real_global_halt(tmp_path: Path) -> None:
    """W62 review P1-1 / P1-2: a relocated root never arms and still names the checkout's real state/paper/GLOBAL_HALT."""
    env = {**_clean_env(), "APEX_FLEET_LIVE_ARMED": "1", "SUI_MEV_LIVE_ARMED": "1"}
    proc = subprocess.run([NODE, str(SUPERVISOR), "--dry-run-plan", "--state-root", str(tmp_path / "paper_state")],
                          cwd=ROOT, env=env, capture_output=True, text=True, timeout=120, check=False)
    assert proc.returncode == 0, proc.stderr[-2000:]
    plan = json.loads(proc.stdout)
    assert plan["fleet_live_armed"] is False and plan["fleet_arm_note"] == "STATE_ROOT_RELOCATED_DISARMED"
    assert plan["summary"]["live_armed_effective"] == 0
    assert plan["global_halt"]["default_path"] == "state/paper/GLOBAL_HALT"
    run = subprocess.run([NODE, str(SUPERVISOR), "--once", "--state-root", str(tmp_path / "paper_state"), "--only", "sui_mev_bot"],
                         cwd=ROOT, env=env, capture_output=True, text=True, timeout=120, check=False)
    assert run.returncode == 2 and "DISARMED soaks only" in run.stderr, run.stderr[-2000:]
    assert not (tmp_path / "paper_state").exists()
    bad = subprocess.run([NODE, str(SUPERVISOR), "--dry-run-plan", "--state-root", "state/mainnet"], cwd=ROOT, env=_clean_env(),
                         capture_output=True, text=True, timeout=120, check=False)
    assert bad.returncode == 2 and "state/soak" in bad.stderr
