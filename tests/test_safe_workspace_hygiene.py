"""W68 PR3 — safe_workspace_hygiene git worktree / merged-branch audit & guarded pruning.

Every test builds its own throwaway git repository under ``tmp_path``; the real
APEX repository's worktrees and branches are never read for mutation or touched.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "safe_workspace_hygiene.py"
_spec = importlib.util.spec_from_file_location("safe_workspace_hygiene_w68", _SCRIPT)
hyg = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules[_spec.name] = hyg
_spec.loader.exec_module(hyg)


def _git(cwd: Path, *args: str) -> str:
    cp = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return cp.stdout.strip()


def _commit(cwd: Path, name: str, body: str = "x") -> str:
    (cwd / name).write_text(body + "\n", encoding="utf-8")
    _git(cwd, "add", name)
    _git(cwd, "commit", "-q", "-m", f"add {name}")
    return _git(cwd, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch):
    for k, v in {
        "GIT_AUTHOR_NAME": "hygiene-test", "GIT_AUTHOR_EMAIL": "hygiene@test.invalid",
        "GIT_COMMITTER_NAME": "hygiene-test", "GIT_COMMITTER_EMAIL": "hygiene@test.invalid",
        "GIT_TERMINAL_PROMPT": "0",
    }.items():
        monkeypatch.setenv(k, v)


@pytest.fixture()
def repo(tmp_path):
    """Primary checkout on feat/agent-desk plus a fan of worktrees/branches.

    Worktrees (all under tmp_path/wts):
      clean_merged    branch wt-clean-merged  at base            -> safe_to_prune
      dirty_mod       branch wt-dirty-mod     at base, modified  -> not safe
      dirty_untracked branch wt-dirty-untr    at base, untracked -> not safe
      unmerged        branch wt-unmerged      ahead of base      -> not safe
      locked          branch wt-locked        at base, locked    -> not safe
    Branches without worktree:
      merged-a, merged-b  (at/behind base)  -> safe_to_delete
      unmerged-x          (ahead of base)   -> kept
      main                (protected, merged) -> kept
    """
    root = tmp_path / "primary"
    root.mkdir()
    _git(root, "init", "-q", "-b", "feat/agent-desk")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "config", "core.autocrlf", "false")
    first = _commit(root, "README.md", "root")
    _git(root, "branch", "merged-b", first)
    base = _commit(root, "base.txt", "base")
    _git(root, "branch", "merged-a", base)
    _git(root, "branch", "main", base)
    _git(root, "branch", "unmerged-x", base)
    wts = tmp_path / "wts"
    wts.mkdir()
    paths = {}
    for key, br in (("clean_merged", "wt-clean-merged"), ("dirty_mod", "wt-dirty-mod"),
                    ("dirty_untracked", "wt-dirty-untr"), ("unmerged", "wt-unmerged"),
                    ("locked", "wt-locked")):
        p = wts / key
        _git(root, "worktree", "add", "-q", "-b", br, str(p), base)
        paths[key] = p
    (paths["dirty_mod"] / "base.txt").write_text("changed\n", encoding="utf-8")
    (paths["dirty_untracked"] / "new_untracked.txt").write_text("u\n", encoding="utf-8")
    _commit(paths["unmerged"], "ahead.txt", "ahead")
    _git(root, "worktree", "lock", "--reason", "owner hold", str(paths["locked"]))
    # unmerged-x gets a commit of its own (via a throwaway worktree, then removed)
    scratch = wts / "scratch"
    _git(root, "worktree", "add", "-q", str(scratch), "unmerged-x")
    _commit(scratch, "x.txt", "x")
    _git(root, "worktree", "remove", str(scratch))
    return {"root": root, "paths": paths, "base": base, "tmp": tmp_path}


def _by_path(report):
    return {Path(w["path"]).name: w for w in report["git_worktrees"]["worktrees"]}


def _audit(repo, **kw):
    kw.setdefault("t3_worktrees_root", repo["tmp"] / "no_t3")
    return hyg.audit_workspace(repo["root"], write_report=False, **kw)


def test_parse_worktree_porcelain_flags():
    text = (
        "worktree C:/r\nHEAD aaa\nbranch refs/heads/feat/agent-desk\n\n"
        "worktree C:/r2\nHEAD bbb\ndetached\nlocked reason here\n\n"
        "worktree C:/gone\nHEAD ccc\nbranch refs/heads/x\nprunable gitdir file points to non-existent location\n"
    )
    e = hyg.parse_worktree_porcelain(text)
    assert [x["path"] for x in e] == ["C:/r", "C:/r2", "C:/gone"]
    assert e[0]["branch"] == "feat/agent-desk" and not e[0]["detached"]
    assert e[1]["detached"] and e[1]["locked"] and e[1]["locked_reason"] == "reason here"
    assert e[2]["prunable"] and e[2]["branch"] == "x"


@pytest.mark.parametrize("path,cat", [
    ("C:/Users/U/.t3/worktrees/apex-trading-system/t3-abc", "t3"),
    ("C:/Users/U/apex-trading-system/.claude/worktrees/agent-1", "claude"),
    ("C:/Users/U/apex-wt/w42", "apex_wt"),
    ("C:/Users/U/AppData/Local/Temp/wt-x", "temp"),
    ("D:/elsewhere/checkout", "other"),
])
def test_categorize_worktree(path, cat):
    assert hyg.categorize_worktree(path) == cat


def test_audit_classifies_worktrees(repo):
    rep = _audit(repo)
    assert rep["base_ref"]["resolved"] == "feat/agent-desk"
    assert rep["base_ref"]["sha"] == repo["base"]
    gw = rep["git_worktrees"]
    assert gw["error"] is None
    assert gw["total"] == 5  # primary excluded
    assert hyg._norm_path(gw["primary_root"]) == hyg._norm_path(repo["root"])
    w = _by_path(rep)
    assert set(w) == {"clean_merged", "dirty_mod", "dirty_untracked", "unmerged", "locked"}

    cm = w["clean_merged"]
    assert cm["clean"] is True and cm["merged_into_base"] is True and not cm["locked"]
    assert cm["safe_to_prune"] is True and cm["blocked_by"] == []
    assert cm["branch"] == "wt-clean-merged" and cm["head"] == repo["base"]

    assert w["dirty_mod"]["clean"] is False and w["dirty_mod"]["merged_into_base"] is True
    assert w["dirty_mod"]["safe_to_prune"] is False and "dirty" in w["dirty_mod"]["blocked_by"]
    assert w["dirty_untracked"]["clean"] is False and w["dirty_untracked"]["safe_to_prune"] is False

    assert w["unmerged"]["clean"] is True and w["unmerged"]["merged_into_base"] is False
    assert w["unmerged"]["safe_to_prune"] is False

    lk = w["locked"]
    assert lk["locked"] is True and lk["locked_reason"] == "owner hold"
    assert lk["clean"] is True and lk["merged_into_base"] is True and lk["safe_to_prune"] is False

    assert gw["safe_to_prune_count"] == 1
    assert sum(gw["by_category"].values()) == 5
    assert not (repo["root"] / "state" / "paper" / "hygiene_audit.json").exists()


def test_audit_classifies_branches(repo):
    br = _audit(repo)["local_branches"]
    assert br["error"] is None
    assert br["total_local"] == 10
    merged = set(br["merged"])
    assert {"merged-a", "merged-b", "main", "feat/agent-desk", "wt-clean-merged", "wt-locked"} <= merged
    assert "unmerged-x" not in merged and "wt-unmerged" not in merged
    assert set(br["safe_to_delete_branches"]) == {"merged-a", "merged-b"}
    assert "wt-clean-merged" in br["checked_out_merged"]


def test_fail_closed_on_missing_path_and_unresolved_base(repo):
    import shutil
    shutil.rmtree(repo["paths"]["clean_merged"])
    w = _by_path(_audit(repo))["clean_merged"]
    assert w["exists"] is False and w["clean"] is None
    assert w["safe_to_prune"] is False and w["prunable_stale_metadata"] is True

    rep = _audit(repo, base_ref="does/not/exist")
    assert rep["base_ref"]["sha"] is None
    assert rep["git_worktrees"]["safe_to_prune_count"] == 0
    assert all(x["merged_into_base"] is None for x in rep["git_worktrees"]["worktrees"])
    assert rep["local_branches"]["safe_to_delete_branches"] == []


def test_write_report_toggle(repo):
    out = repo["root"] / "state" / "paper" / "hygiene_audit.json"
    hyg.audit_workspace(repo["root"], write_report=True, t3_worktrees_root=repo["tmp"] / "no_t3")
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["git_worktrees"]["total"] == 5


def _run_cli(repo, *argv, capsys):
    code = hyg.main(["--no-write-report", "--json", *argv], root=repo["root"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit_code"] == code
    return code, payload


def _registered(root: Path):
    return {hyg._norm_path(e["path"]) for e in
            hyg.parse_worktree_porcelain(_git(root, "worktree", "list", "--porcelain"))}


def test_prune_clean_merged_dry_run_removes_nothing(repo, capsys):
    before = _registered(repo["root"])
    code, payload = _run_cli(repo, "--prune-clean-merged", capsys=capsys)
    assert code == 0
    act = payload["actions"]["prune_clean_merged"]
    assert act["mode"] == "DRY_RUN"
    assert [Path(c).name for c in act["candidates"]] == ["clean_merged"]
    assert act["removed"] == []
    assert _registered(repo["root"]) == before
    assert all(p.is_dir() for p in repo["paths"].values())


def test_prune_clean_merged_apply_removes_only_safe(repo, capsys):
    code, payload = _run_cli(repo, "--prune-clean-merged", "--apply", capsys=capsys)
    assert code == 0
    act = payload["actions"]["prune_clean_merged"]
    assert act["mode"] == "APPLY"
    assert [Path(p).name for p in act["removed"]] == ["clean_merged"]
    assert act["git_worktree_prune"] == "ok"
    assert not repo["paths"]["clean_merged"].exists()
    reg = _registered(repo["root"])
    assert hyg._norm_path(repo["root"]) in reg
    for key in ("dirty_mod", "dirty_untracked", "unmerged", "locked"):
        assert repo["paths"][key].is_dir(), key
        assert hyg._norm_path(repo["paths"][key]) in reg, key
    # dirty content survives untouched
    assert (repo["paths"]["dirty_untracked"] / "new_untracked.txt").exists()
    assert (repo["paths"]["dirty_mod"] / "base.txt").read_text(encoding="utf-8") == "changed\n"
    # branch itself is kept (worktree removal never deletes branches)
    assert _git(repo["root"], "rev-parse", "--verify", "refs/heads/wt-clean-merged")


def test_apply_rechecks_and_skips_worktree_dirtied_after_audit(repo):
    rep = _audit(repo)
    target = repo["paths"]["clean_merged"]
    assert _by_path(rep)["clean_merged"]["safe_to_prune"] is True
    (target / "late_edit.txt").write_text("owner was mid-edit\n", encoding="utf-8")
    res = hyg.prune_clean_merged_worktrees(repo["root"], rep, apply=True)
    assert res["removed"] == []
    assert [(Path(s["path"]).name, s["reason"]) for s in res["skipped"]] == [("clean_merged", "dirty")]
    assert (target / "late_edit.txt").exists()


def test_apply_rechecks_lock_taken_after_audit(repo):
    rep = _audit(repo)
    _git(repo["root"], "worktree", "lock", str(repo["paths"]["clean_merged"]))
    res = hyg.prune_clean_merged_worktrees(repo["root"], rep, apply=True)
    assert res["removed"] == [] and res["skipped"][0]["reason"] == "locked"
    assert repo["paths"]["clean_merged"].is_dir()


def _make_link(link: Path, target: Path) -> bool:
    if os.name == "nt":
        try:
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
            return True
        except OSError:
            return False
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except OSError:
        return False


def test_apply_skips_worktree_holding_junction(repo, tmp_path):
    outside = tmp_path / "outside_keep"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep\n", encoding="utf-8")
    wt = repo["paths"]["clean_merged"]
    # ignore the link so `git status` stays clean (mirrors an ignored node_modules junction)
    gitdir = Path(_git(wt, "rev-parse", "--git-common-dir"))
    if not gitdir.is_absolute():
        gitdir = (wt / gitdir).resolve()
    (gitdir / "info").mkdir(exist_ok=True)
    (gitdir / "info" / "exclude").write_text("node_modules\n", encoding="utf-8")
    if not _make_link(wt / "node_modules", outside):
        pytest.skip("cannot create symlink/junction on this host")
    rep = _audit(repo)
    assert _by_path(rep)["clean_merged"]["safe_to_prune"] is True
    res = hyg.prune_clean_merged_worktrees(repo["root"], rep, apply=True)
    assert res["removed"] == []
    assert res["skipped"][0]["reason"].startswith("contains_link_or_junction")
    assert (outside / "precious.txt").read_text(encoding="utf-8") == "keep\n"
    os.rmdir(wt / "node_modules") if os.name == "nt" else os.unlink(wt / "node_modules")


def test_prune_merged_branches_dry_run_and_apply(repo, capsys):
    def heads():
        return set(_git(repo["root"], "for-each-ref", "--format=%(refname:short)", "refs/heads").split())

    before = heads()
    code, payload = _run_cli(repo, "--prune-merged-branches", capsys=capsys)
    assert code == 0
    act = payload["actions"]["prune_merged_branches"]
    assert act["mode"] == "DRY_RUN" and sorted(act["candidates"]) == ["merged-a", "merged-b"]
    assert act["deleted"] == [] and heads() == before

    code, payload = _run_cli(repo, "--prune-merged-branches", "--apply", capsys=capsys)
    act = payload["actions"]["prune_merged_branches"]
    assert sorted(act["deleted"]) == ["merged-a", "merged-b"]
    after = heads()
    assert after == before - {"merged-a", "merged-b"}
    for kept in ("feat/agent-desk", "main", "unmerged-x", "wt-clean-merged", "wt-unmerged",
                 "wt-locked", "wt-dirty-mod", "wt-dirty-untr"):
        assert kept in after, kept


def test_branch_apply_rechecks_checkout_after_audit(repo):
    rep = _audit(repo)
    assert "merged-a" in rep["local_branches"]["safe_to_delete_branches"]
    late = repo["tmp"] / "wts" / "late"
    _git(repo["root"], "worktree", "add", "-q", str(late), "merged-a")
    res = hyg.prune_merged_branches(repo["root"], rep, apply=True)
    assert "merged-a" not in res["deleted"]
    assert {"branch": "merged-a", "reason": "checked_out"} in res["skipped"]
    assert _git(repo["root"], "rev-parse", "--verify", "refs/heads/merged-a")


def test_check_thresholds_exit_codes(repo, capsys):
    code, payload = _run_cli(repo, "--check-thresholds", capsys=capsys)
    t = payload["actions"]["thresholds"]
    assert code == 0 and t["verdict"] == "WITHIN_LIMITS"
    assert t["max_worktrees"] == 30 and t["max_merged_branches"] == 50
    assert t["worktrees"] == 5

    code, payload = _run_cli(repo, "--check-thresholds", "--max-worktrees", "4", capsys=capsys)
    assert code == 2 and payload["actions"]["thresholds"]["verdict"] == "EXCEEDED"

    code, payload = _run_cli(repo, "--check-thresholds", "--max-merged-branches", "1", capsys=capsys)
    assert code == 2 and any("merged_branches" in b for b in payload["actions"]["thresholds"]["breaches"])

    code, payload = _run_cli(repo, "--check-thresholds", "--max-worktrees", "5",
                             "--max-merged-branches", "100", capsys=capsys)
    assert code == 0


def test_text_output_dry_run_banner(repo, capsys):
    code = hyg.main(["--no-write-report", "--check-thresholds", "--max-worktrees", "1",
                     "--prune-clean-merged", "--prune-merged-branches"], root=repo["root"])
    out = capsys.readouterr().out
    assert code == 2
    assert "[PRUNE CLEAN+MERGED WORKTREES" in out and "DRY_RUN" in out
    assert "dry-run: nothing removed" in out and "dry-run: nothing deleted" in out
    assert "[THRESHOLDS] EXCEEDED" in out
    assert all(p.is_dir() for p in repo["paths"].values())


def test_protected_paths_still_protected():
    for rel in ("data", "data/x", "state/mainnet/ARMED", "state/testnet", "state/ledger/a",
                "state/releases", "contracts/x.sol", "mev_bot", "apex/live/x.py", "docs",
                "tests/t.py", "AGENTS.md"):
        assert hyg._is_protected(rel), rel
    assert not hyg._is_protected("reports/old")
    assert not hyg._is_protected("state/twap_lifecycle_before_compact")
