"""W68 Blueprint PR 5: scripts/delivery_metrics.py, the read-only delivery outcome metrics.

Classification and ratio math are pure; the git-backed parts run against a throwaway repo with fixed commit dates, a shallow clone of
it, a non-git directory (must report "unknown", never 0) and, read-only, against this repository.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import delivery_metrics as DM

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_796_011_200                                    # fixed clock for the temp-repo tests
DAY = 86_400


# ------------------------------------------------------------------------------------------------ pure classification
@pytest.mark.parametrize("subject, lane", [
    ("fix(live): lookup-first resend (lane-b) (#700)", "lane_b"),
    ("feat(keepers): planner (W67-MAX, LANE-B) (#710)", "lane_b"),
    ("chore(agents): context gate (W68 BP PR 1, Pure Lane A) (#713)", "lane_a_or_other"),
    ("feat(stage1): soak orchestrator & Lane B gap proposals (Pure Lane A) (#522)", "lane_a_or_other"),
    ("fix(lane-a): AST-sync stance auditor Lane B list (#483)", "lane_a_or_other"),
    ("docs: typo", "lane_a_or_other"),
])
def test_classify_lane(subject, lane):
    assert DM.classify_lane(subject) == lane


def test_lane_a_tag_is_a_subcount_of_lane_a_or_other():
    assert DM.is_lane_a_tagged("x (Pure Lane A) (#1)")
    assert DM.is_lane_a_tagged("fix(lane-a): y")
    assert not DM.is_lane_a_tagged("docs: z")
    assert not DM.is_lane_a_tagged("fix: lane-b w/ Lane A note")      # lane-b wins


@pytest.mark.parametrize("subject, kinds", [
    ('Revert "feat(x): thing (#12)"', ["revert"]),
    ("revert: drop the cache (#13)", ["revert"]),
    ("fix(keepers): lagging-RPC revert detection (lane-b) (#703)", []),          # a feature that mentions revert
    ("test: preflight determinism (flaky on the Linux gate, W66) (#664)", ["flake"]),
    ("test(sui): looser bound on CI (Linux Fast Gate flake, W67, lane-b) (#682)", ["flake"]),
    ("fix(desk): rebuild signer (W62 G-1 follow-up, lane-b) (#612)", ["follow_up"]),
    ("fix(fleet): parity (#645 follow-ups, lane-b) (#648)", ["follow_up"]),
    ("fix(carry): stamps (#651 review P2/P3, lane-b) (#655)", ["review_p"]),
    ("ci: drop duplicate post-merge push runs (#211)", ["post_merge"]),
    ("feat(app): new panel (#700)", []),
    ("docs: review process notes", []),
])
def test_rework_kinds(subject, kinds):
    assert DM.rework_kinds(subject) == kinds


@pytest.mark.parametrize("subject, num", [
    ("feat: x (#713)", 713), ("Merge pull request #158 from org/branch", 158), ("fix: refs #12 inline", None), ("chore: y", None),
])
def test_pr_number(subject, num):
    assert DM.pr_number(subject) == num


def test_rework_ratio_math():
    assert DM.rework_ratio(0, 10) == 0.0
    assert DM.rework_ratio(3, 12) == 0.25
    assert DM.rework_ratio(1, 3) == 0.3333
    assert DM.rework_ratio(0, 0) is None                    # empty window: unknown, not a fake 0
    for bad in ((-1, 3), (4, 3), (0, -1)):
        with pytest.raises(ValueError):
            DM.rework_ratio(*bad)


def test_summarize_commits_splits_lanes_and_dedupes_prs():
    commits = [
        ("fix(live): a (lane-b) (#10)", 1),
        ("feat(app): b (Pure Lane A) (#11)", 1),
        ("test: c flaky on CI (#12)", 1),
        ("chore: local wip", 1),
        ("Merge pull request #11 from org/b", 2),            # merge of an already-counted PR: PR once, commit not counted
        ("Merge pull request #20 from org/c", 2),
        ('Revert "feat(app): b (#11)" (lane-b) (#21)', 1),
    ]
    s = DM.summarize_commits(commits)
    t, w = s["throughput"], s["rework"]
    assert t["commits_total"] == 5
    assert t["commits"] == {"lane_b": 2, "lane_a_or_other": 3}
    assert t["lane_a_tagged_commits"] == 1
    assert t["prs_landed"] == {"lane_b": 2, "lane_a_or_other": 3}          # b: 10, 21; a/other: 11, 12, 20
    assert t["prs_landed_total"] == 5
    assert w["rework_commits"] == 2 and w["by_kind"]["revert"] == 1 and w["by_kind"]["flake"] == 1
    assert w["rework_ratio"] == 0.4


def test_count_decision_items_and_missing_heading():
    text = "\n".join([
        "# Handoff", "## Recent", "- not counted",
        "## Open PRs & Owner Decisions (`2026-12-06`)", "", "- **Held:** #548", "- **Blockers:**", "  1. sync", "  2. reseal",
        "  * nested", "plain prose line", "## Next", "- not counted either",
    ])
    assert DM.count_decision_items(text) == 5
    assert DM.count_decision_items("# Handoff\n## Other\n- a\n") is None


def test_parse_worktrees():
    porcelain = ("worktree /repo\nHEAD abc\nbranch refs/heads/main\n\n"
                 "worktree /wt/a\nHEAD def\nbranch refs/heads/a\n\n"
                 "worktree /wt/b\nHEAD 123\ndetached\nprunable gitdir file points to non-existent location\n")
    assert DM.parse_worktrees(porcelain) == {"worktrees_total": 3, "non_root_worktrees": 2, "prunable_worktrees": 1}


# ------------------------------------------------------------------------------------------------ git-backed
def _git(cwd: Path, *args: str, when: int | None = None) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@example.invalid", GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    if when is not None:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"@{when} +0000"
    return subprocess.run(["git", "-c", "init.defaultBranch=main", "-c", "commit.gpgsign=false", *args], cwd=cwd, env=env,
                          check=True, capture_output=True, text=True).stdout


def _commit(repo: Path, subject: str, when: int) -> None:
    (repo / "f.txt").write_text(subject + "\n", encoding="utf-8")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-q", "-m", subject, when=when)


@pytest.fixture()
def no_parent_repo(tmp_path, monkeypatch):
    """Stop git discovery at tmp_path's parent so a temp dir is never mistaken for part of an enclosing repo."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    return tmp_path


@pytest.fixture()
def temp_repo(no_parent_repo):
    repo = no_parent_repo / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _commit(repo, "feat: ancient work (#1)", NOW - 40 * DAY)                       # outside a 14-day window
    _commit(repo, "fix(live): guard (lane-b) (#2)", NOW - 10 * DAY)
    _commit(repo, "feat(app): panel (Pure Lane A) (#3)", NOW - 5 * DAY)
    _commit(repo, "test: flaky timing on CI (#4)", NOW - 2 * DAY)
    _git(repo, "branch", "merged-old", "HEAD~1")
    _git(repo, "branch", "side")
    _git(repo, "checkout", "-q", "-b", "unmerged")
    _commit(repo, "wip: unmerged", NOW - 1 * DAY)
    _git(repo, "checkout", "-q", "main")
    _git(repo, "worktree", "add", "-q", str(no_parent_repo / "wt1"), "side")
    docs = repo / "docs"
    (docs / "pending").mkdir(parents=True)
    (docs / "pending" / "A.md").write_text("a\n", encoding="utf-8")
    (docs / "pending" / "B.md").write_text("b\n", encoding="utf-8")
    (docs / "AGENT_HANDOFF.md").write_text("# H\n## Open PRs & Owner Decisions\n- one\n- two\n  1. three\n## End\n",
                                           encoding="utf-8")
    return repo


def test_temp_git_repo_metrics(temp_repo):
    head_before = _git(temp_repo, "rev-parse", "HEAD")
    status_before = _git(temp_repo, "status", "--porcelain")
    r = DM.compute(temp_repo, days=14, base="main", now_s=NOW)
    assert r["schema"] == DM.SCHEMA and r["git"]["status"] == "ok" and r["git"]["branch"] == "main"
    t, w, s, b = r["throughput"], r["rework"], r["sprawl"], r["backlog"]
    assert t["status"] == "ok" and t["commits_total"] == 3                       # main only: the 40-day commit is outside
    assert t["commits"] == {"lane_b": 1, "lane_a_or_other": 2}
    assert t["prs_landed"] == {"lane_b": 1, "lane_a_or_other": 2}
    assert w["rework_commits"] == 1 and w["rework_ratio"] == pytest.approx(0.3333)
    assert s["status"] == "ok" and s["non_root_worktrees"] == 1 and s["prunable_worktrees"] == 0
    assert s["local_branches"] == 4                                             # main, merged-old, side, unmerged
    assert s["merged_branches"] == 3                                            # main, merged-old, side
    assert b == {"status": "ok", "open_decision_items": 3, "pending_specs": 2}
    # wider window picks up the old commit; read-only: HEAD and the work tree are untouched
    assert DM.compute(temp_repo, days=60, base="main", now_s=NOW)["throughput"]["commits_total"] == 4
    assert _git(temp_repo, "rev-parse", "HEAD") == head_before
    assert _git(temp_repo, "status", "--porcelain") == status_before


def test_missing_base_ref_is_unknown_not_zero(temp_repo):
    s = DM.compute(temp_repo, days=14, base="origin/does-not-exist", now_s=NOW)["sprawl"]
    assert s["merged_branches"] is None and s["merged_branches_status"] == "unknown"
    assert s["local_branches"] == 4


def test_empty_window_ratio_is_unknown(temp_repo):
    w = DM.compute(temp_repo, days=1, base="main", now_s=NOW + 30 * DAY)["rework"]
    assert w["status"] == "ok" and w["commits_total"] == 0 and w["rework_ratio"] is None


def test_shallow_clone_cut_inside_window_is_unknown(temp_repo, no_parent_repo):
    clone = no_parent_repo / "shallow"
    _git(no_parent_repo, "clone", "-q", "--depth", "1", "--no-local", temp_repo.resolve().as_uri(), str(clone))
    r = DM.compute(clone, days=14, base="main", now_s=NOW)
    assert r["throughput"]["status"] == "unknown" and r["throughput"]["commits_total"] is None
    assert r["rework"]["status"] == "unknown" and r["rework"]["rework_ratio"] is None
    assert "shallow" in r["throughput"]["reason"]
    # a shallow boundary older than the window does not hide anything inside it
    ok = DM.compute(clone, days=1, base="main", now_s=NOW)
    assert ok["throughput"]["status"] == "ok" and ok["throughput"]["commits_total"] == 0


def test_non_git_dir_reports_unknown_never_zero(no_parent_repo):
    plain = no_parent_repo / "plain"
    plain.mkdir()
    r = DM.compute(plain, days=14, now_s=NOW)
    assert r["git"]["status"] == "unknown"
    for key in ("throughput", "rework", "sprawl"):
        assert r[key]["status"] == "unknown", key
    assert r["throughput"]["commits_total"] is None and r["rework"]["rework_ratio"] is None
    assert r["sprawl"]["non_root_worktrees"] is None and r["sprawl"]["local_branches"] is None
    assert r["backlog"]["status"] == "unknown"
    assert r["backlog"]["open_decision_items"] is None and r["backlog"]["pending_specs"] is None
    assert "unknown" in DM.format_text(r)


def test_days_must_be_positive(tmp_path):
    with pytest.raises(ValueError):
        DM.compute(tmp_path, days=0)


def test_every_git_call_is_read_only_and_lock_free(monkeypatch, tmp_path):
    seen = []
    real_run = subprocess.run

    def spy(cmd, *a, **k):
        seen.append(list(cmd))
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(DM.subprocess, "run", spy)
    DM.compute(ROOT, days=3)
    assert seen, "no git calls made"
    writers = {"commit", "fetch", "pull", "push", "checkout", "reset", "gc", "prune", "add", "rm", "update-ref", "stash", "merge"}
    for cmd in seen:
        assert cmd[:2] == ["git", "--no-optional-locks"], cmd
        assert not (set(cmd) & writers), cmd
        assert cmd[4] != "worktree" or cmd[5] == "list", cmd


# ------------------------------------------------------------------------------------------------ real repo smoke (read-only)
def test_real_repo_smoke_json_cli():
    proc = subprocess.run([sys.executable, "-B", str(ROOT / "scripts" / "delivery_metrics.py"), "--json", "--days", "14"],
                          cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    r = json.loads(proc.stdout)
    assert r["schema"] == DM.SCHEMA and r["window_days"] == 14
    for key in ("throughput", "rework", "sprawl", "backlog"):
        assert r[key]["status"] in ("ok", "unknown"), key
    if r["git"]["status"] == "ok" and r["throughput"]["status"] == "ok":
        t = r["throughput"]
        assert t["commits_total"] == t["commits"]["lane_b"] + t["commits"]["lane_a_or_other"]
        assert r["rework"]["rework_commits"] <= t["commits_total"]
    assert r["backlog"]["pending_specs"] is None or r["backlog"]["pending_specs"] >= 0


def test_cli_text_mode_runs():
    assert DM.main(["--root", str(ROOT), "--days", "7"]) == 0
