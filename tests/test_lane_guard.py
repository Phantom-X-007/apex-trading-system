"""Unit tests for the mechanical Two-Lane CI path guard (`scripts/check_lane_guard.py`)."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import check_lane_guard as LG

ROOT = Path(__file__).resolve().parents[1]
CODEOWNERS = ROOT / ".github" / "CODEOWNERS"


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


def test_whole_live_folder_github_folder_controls_and_runners_are_lane_b():
    for path in (
        "apex/live/fast_watch.py",
        "apex/live/twin_exec.py",
        "apex/live/testnet_check.py",
        "apex/live/brand_new_runner.py",
        ".github/actions/x/action.yml",
        ".github/dependabot.yml",
        "apex/app/controls.py",
        "scripts/fund_tick.py",
        "scripts/keepalive.ps1",
        "scripts/install_all_tasks.ps1",
        "apex/research_jobs.py",
        "apex/carry_exec/engine.py",
        "apex/carry_exec/hl_perp.py",
        "apex/execution/brokers.py",
        "apex/singleton.py",
        "apex/core_bridge.py",
        "rust/apex-core/src/hl.rs",
    ):
        assert LG.is_lane_b(path), f"{path} must be classified Lane B"
    # Decision pinned: licensing.py only computes descriptive can_control metadata for client_sdk/ddq exports;
    # no request-authorization path (apex/app/server.py) consumes it, so it stays Lane A.
    assert LG.is_lane_a_code("apex/app/licensing.py")



def test_version_guard_compact_and_lock_are_lane_b_and_need_label():
    # version_guard gates the mainnet signer's ccxt; requirements.lock pins that ccxt; compact rewrites recorded tape.
    for path in ("apex/version_guard.py", "apex/compact.py", "requirements.lock"):
        assert path in LG.LANE_B_EXACT, path
        assert LG.is_lane_b(path) and not LG.is_neutral(path) and not LG.is_lane_a_code(path), path
        res = LG.evaluate_paths([path], pr_labels=[], require_lane_b_label=True)
        assert res["verdict"] == "FAIL_MISSING_LANE_B_LABEL", (path, res)
        ok = LG.evaluate_paths([path], pr_labels=["lane-b"], require_lane_b_label=True)
        assert ok["verdict"] == "PASS_LANE_B", (path, ok)
    # Bundling any of them with Lane A code is a mixed PR.
    mixed = LG.evaluate_paths(["requirements.lock", "apex/strategies/x.py"], pr_labels=["lane-b"], require_lane_b_label=True)
    assert mixed["verdict"] == "FAIL_MIXED_A+B", mixed

def test_gate_tests_are_lane_b_not_neutral():
    for gate in (
        "tests/test_lane_guard.py",
        "tests/test_live_reachability.py",
        "tests/test_runner_names.py",
        "tests/test_evidence_laneD.py",
    ):
        assert LG.is_lane_b(gate) and not LG.is_neutral(gate), gate
    # An unlabeled PR that only edits the reachability test cannot pass as "shared tests".
    res = LG.evaluate_paths(["tests/test_live_reachability.py"], pr_labels=[], require_lane_b_label=True)
    assert res["verdict"] == "FAIL_MISSING_LANE_B_LABEL"
    # Ordinary tests stay neutral.
    assert LG.is_neutral("tests/test_mainnet.py")


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True, encoding="utf-8")


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_rename_and_non_ascii_paths_cannot_hide_lane_b(tmp_path: Path):
    repo = tmp_path / "repo"
    (repo / "apex" / "live").mkdir(parents=True)
    (repo / "apex" / "live" / "order_gate.py").write_text("GATE = 1\n", encoding="utf-8")
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _git(repo.parent, "init", "-q", str(repo))
    for k, v in (("user.email", "t@example.invalid"), ("user.name", "t"), ("commit.gpgsign", "false"),
                 ("diff.renames", "copies"), ("core.quotePath", "true")):   # worst-case config for the guard
        _git(repo, "config", k, v)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()

    _git(repo, "mv", "apex/live/order_gate.py", "apex/live/order_gate_v2.py")
    _git(repo, "commit", "-q", "-m", "rename")
    renamed = LG.evaluate_paths(LG._git_changed_files(repo, base, "HEAD"), require_lane_b_label=True)
    assert renamed["verdict"] == "FAIL_MISSING_LANE_B_LABEL", renamed
    assert "apex/live/order_gate.py" in renamed["lane_b_files"]       # old path reported, not only the new one

    rc = LG.main(["--root", str(repo), "--base", base, "--head", "HEAD", "--require-lane-b-label", "--pr-labels", ""])
    assert rc == 1

    # Renaming a Lane B file OUT of a protected folder is still Lane B (the delete side).
    (repo / "apex" / "lab").mkdir()
    _git(repo, "mv", "apex/live/order_gate_v2.py", "apex/lab/order_gate.py")
    _git(repo, "commit", "-q", "-m", "move out")
    moved = LG.evaluate_paths(LG._git_changed_files(repo, base, "HEAD"), require_lane_b_label=True)
    assert "apex/live/order_gate.py" in moved["lane_b_files"] and not moved["ok"], moved

    # git C-quotes non-ASCII names in --name-only output; -z keeps them raw so prefixes still match.
    wf = repo / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "déploy.yml").write_text("on: push\n", encoding="utf-8")
    _git(repo, "add", "-A")
    working = LG.evaluate_paths(LG._git_working_tree_files(repo), require_lane_b_label=True)
    assert any(p.startswith(".github/workflows/") for p in working["lane_b_files"]), working


def _codeowners_rules() -> list[tuple[str, list[str]]]:
    rules = []
    for raw in CODEOWNERS.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            pattern, *owners = line.split()
            rules.append((pattern, owners))
    return rules


def _codeowners_last_match(rules, path: str):
    """Last matching rule wins (GitHub semantics) for anchored literal patterns: `/dir/` or `/file`."""
    hit = None
    for pattern, owners in rules:
        lit = pattern.lstrip("/")
        if (pattern.endswith("/") and path.startswith(lit)) or path == lit or path.startswith(lit + "/"):
            hit = (pattern, owners)
    return hit


def test_codeowners_covers_every_lane_b_path():
    rules = _codeowners_rules()
    assert rules, "CODEOWNERS has no rules"
    for pattern, owners in rules:
        # Keep the coverage proof exact: only anchored literal paths, each with an owner.
        assert pattern.startswith("/") and not any(c in pattern for c in "*?[!"), f"unsupported CODEOWNERS pattern {pattern}"
        assert owners and all(o.startswith("@") for o in owners), f"CODEOWNERS rule without owner: {pattern}"
    probes = sorted(LG.LANE_B_EXACT) + [prefix + "codeowners_probe/new_file.py" for prefix in LG.LANE_B_PREFIXES]
    uncovered = [p for p in probes if not _codeowners_last_match(rules, p)]
    assert uncovered == [], f"Lane B paths not covered by .github/CODEOWNERS: {uncovered}"
