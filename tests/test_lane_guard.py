"""Unit tests for the mechanical Two-Lane CI path guard (`scripts/check_lane_guard.py`)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from scripts import check_lane_guard as LG

ROOT = Path(__file__).resolve().parents[1]


def test_pure_lane_a_passes_without_lane_b_label():
    res = LG.evaluate_paths(
        [
            "apex/app/static/v2/app.js",
            "apex/app/version.py",
            "apex/fund/live_edge_scanner.py",
            "tests/test_app_v2.py",
            "docs/AGENT_HANDOFF.md",
        ],
        pr_labels=[],
        require_lane_b_label=True,
    )
    assert res["ok"] is True
    assert res["verdict"] == "PASS_LANE_A"
    assert res["lane_b_files"] == []


def test_pure_lane_b_requires_label_when_enforced():
    files = ["apex/live/mainnet.py", "tests/test_mainnet.py", "docs/AGENT_HANDOFF.md"]
    no_label = LG.evaluate_paths(files, pr_labels=[], require_lane_b_label=True)
    assert no_label["ok"] is False
    assert no_label["verdict"] == "FAIL_MISSING_LANE_B_LABEL"

    with_label = LG.evaluate_paths(files, pr_labels=["lane-b"], require_lane_b_label=True)
    assert with_label["ok"] is True
    assert with_label["verdict"] == "PASS_LANE_B"
    assert with_label["lane_b_files"] == ["apex/live/mainnet.py"]


def test_pr125_and_pr127_mixed_patterns_are_blocked():
    # PR #125 pattern: mainnet cap change mixed with Wave 20 lab + UI
    pr125 = LG.evaluate_paths(
        ["apex/live/mainnet.py", "apex/app/static/v2/app.js", "apex/fund/grand_main_live_shadow.py"],
        pr_labels=["lane-b"],
        require_lane_b_label=True,
    )
    assert pr125["ok"] is False
    assert pr125["verdict"] == "FAIL_MIXED_A+B"

    # PR #127 pattern: server RBAC + workflow mixed with v19 UI
    pr127 = LG.evaluate_paths(
        ["apex/app/server.py", ".github/workflows/tests.yml", "apex/app/static/v2/frontier_viz.js"],
        pr_labels=["lane-b"],
        require_lane_b_label=True,
    )
    assert pr127["ok"] is False
    assert pr127["verdict"] == "FAIL_MIXED_A+B"


def test_protected_assets_and_guard_itself_are_lane_b():
    for protected in (
        "mev_bot/launch_lock.json",
        "contracts/ApexAtomicFlashExecutor.sol",
        ".github/CODEOWNERS",
        ".github/workflows/tests.yml",
        "apex/app/server.py",
        "apex/security_audit.py",
        "apex/live/oms_switches.py",
        "apex/trials.py",
        "docs/HL_EDGE.md",
        "tests/test_evidence_laneD.py",
        "scripts/check_lane_guard.py",
    ):
        assert LG.is_lane_b(protected), f"{protected} must be classified Lane B"

    # UI version split stays cleanly in Lane A
    assert LG.is_lane_b("apex/app/version.py") is False
    assert LG.is_lane_a_code("apex/app/version.py") is True


def test_cli_json_exit_codes():
    ok_proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "check_lane_guard.py"),
            "--files",
            "apex/app/static/v2/app.js",
            "--require-lane-b-label",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == 0
    assert json.loads(ok_proc.stdout)["verdict"] == "PASS_LANE_A"

    fail_proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "check_lane_guard.py"),
            "--files",
            "apex/live/mainnet.py",
            "apex/app/static/v2/app.js",
            "--pr-labels",
            "lane-b",
            "--require-lane-b-label",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert fail_proc.returncode == 1
    assert json.loads(fail_proc.stdout)["verdict"] == "FAIL_MIXED_A+B"
