"""W67: the War-Room / DDQ audit memo fingerprint stats the security audit's own file list.

The fingerprint used to walk its own folder list (apex/, scripts/, deploy/, mev_bot/, contracts/, the bot folders) and skip any
folder named ``data`` at any depth, so an edit to apex/data/, docs/, configs/, rust/, research/ or a root file never re-ran the
audit once PR #662 made the audit scan the ``git ls-files`` set. It now lists files through the audit (``_repo_file_list`` minus
``is_excluded_path``), caches that list between calls, and falls back to a repo-wide walk for an audit module without a list.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import types
from pathlib import Path, PurePosixPath

import pytest

from apex.app import war_room_data as WRD


@pytest.fixture(autouse=True)
def _fresh_memo():
    WRD.clear_audit_memo()
    yield
    WRD.clear_audit_memo()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _repo(tmp_path: Path) -> Path:
    for rel, text in (
        ("apex/hello.py", "VALUE = 1\n"),
        ("apex/data/fees.py", "TAKER_BPS = 4.5\n"),
        ("docs/NOTES.md", "# notes\n"),
        ("configs/app.yaml", "a: 1\n"),
        ("rust/src/lib.rs", "pub fn f() {}\n"),
        ("research/idea.py", "X = 1\n"),
        ("pyproject.toml", "[project]\nname = 'x'\n"),
        ("tests/test_x.py", "def test_x():\n    pass\n"),
        ("state/mainnet/alive.json", "{}\n"),
        ("data/h.csv", "a,b\n"),
        (".gitignore", "/state/\n/data/\n.env\n*.key\n"),
    ):
        _write(tmp_path / rel, text)
    return tmp_path


def _fake_audit(lister, excluded=lambda p: False) -> types.ModuleType:
    mod = types.ModuleType("apex.security_audit")
    mod._repo_file_list = lister
    mod.is_excluded_path = excluded
    return mod


SCANNED = ("apex/data/fees.py", "docs/NOTES.md", "configs/app.yaml", "rust/src/lib.rs", "research/idea.py", "pyproject.toml")
NOT_SCANNED = ("tests/test_x.py", "state/mainnet/alive.json", "data/h.csv")


@pytest.mark.parametrize("rel", SCANNED)
def test_edit_anywhere_the_audit_reads_changes_the_fingerprint(tmp_path: Path, rel: str):
    root = _repo(tmp_path)
    fp0 = WRD.source_tree_fingerprint(root)
    assert WRD.source_tree_fingerprint(root) == fp0
    (root / rel).write_text((root / rel).read_text(encoding="utf-8") + "# edited\n", encoding="utf-8")
    assert WRD.source_tree_fingerprint(root) != fp0, f"an edit to {rel} must invalidate the memoized audit"


@pytest.mark.parametrize("rel", NOT_SCANNED)
def test_edit_where_the_audit_never_reads_keeps_the_fingerprint(tmp_path: Path, rel: str):
    root = _repo(tmp_path)
    fp0 = WRD.source_tree_fingerprint(root)
    (root / rel).write_text("changed and longer\n", encoding="utf-8")
    assert WRD.source_tree_fingerprint(root) == fp0


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_apex_data_edit_changes_the_fingerprint_in_a_git_work_tree(tmp_path: Path):
    root = _repo(tmp_path)
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True, capture_output=True)
    fp0 = WRD.source_tree_fingerprint(root)
    _write(root / "apex" / "data" / "fees.py", "TAKER_BPS = 4.0\n")
    fp1 = WRD.source_tree_fingerprint(root)
    assert fp1 != fp0
    _write(root / "apex" / "data" / "new_table.py", "ROWS = []\n")          # a new untracked file is listed too
    assert WRD.source_tree_fingerprint(root) != fp1


def test_the_fingerprint_follows_the_audits_own_file_list(tmp_path: Path, monkeypatch):
    root = _repo(tmp_path)
    listed = ["apex/hello.py", "apex/data/fees.py", "docs/NOTES.md", "tests/test_x.py"]
    seen = []

    def lister(r):
        seen.append(Path(r))
        return list(listed), "git ls-files"

    fake = _fake_audit(lister, excluded=lambda p: PurePosixPath(p).as_posix().startswith("tests/"))
    monkeypatch.setitem(sys.modules, "apex.security_audit", fake)
    fp0 = WRD.source_tree_fingerprint(root)
    assert seen and seen[0] == root
    for rel in ("configs/app.yaml", "tests/test_x.py"):      # not listed / listed but excluded by the audit
        (root / rel).write_text("changed and longer\n", encoding="utf-8")
        assert WRD.source_tree_fingerprint(root) == fp0, rel
    (root / "apex" / "data" / "fees.py").write_text("TAKER_BPS = 9.99\n", encoding="utf-8")
    assert WRD.source_tree_fingerprint(root) != fp0


def test_the_file_list_is_cached_between_calls_and_relisted_on_a_folder_change(tmp_path: Path, monkeypatch):
    root = _repo(tmp_path)
    calls = {"n": 0}

    def lister(r):
        calls["n"] += 1
        return sorted(p.relative_to(r).as_posix() for p in Path(r).rglob("*") if p.is_file()), "git ls-files"

    monkeypatch.setitem(sys.modules, "apex.security_audit", _fake_audit(lister))
    fp0 = WRD.source_tree_fingerprint(root)
    for _ in range(5):
        assert WRD.source_tree_fingerprint(root) == fp0
    assert calls["n"] == 1, "an unchanged tree must not be listed again"

    (root / "apex" / "data" / "fees.py").write_text("TAKER_BPS = 9.99\n", encoding="utf-8")   # edit: stat change, no relist
    fp1 = WRD.source_tree_fingerprint(root)
    assert fp1 != fp0 and calls["n"] == 1

    _write(root / "apex" / "data" / "added.py", "A = 1\n")           # add: the folder's mtime moves, so the list is read again
    fp2 = WRD.source_tree_fingerprint(root)
    assert calls["n"] == 2 and fp2 not in (fp0, fp1)

    monkeypatch.setattr(WRD, "LISTING_MAX_AGE_S", -1.0)               # the age backstop relists even when no folder moved
    WRD.source_tree_fingerprint(root)
    assert calls["n"] == 3


def test_an_audit_without_a_file_list_falls_back_to_a_repo_wide_walk(tmp_path: Path, monkeypatch):
    root = _repo(tmp_path)
    old = types.ModuleType("apex.security_audit")                     # before #662: SOURCE_DIRS + bare excluded names only
    old.SOURCE_DIRS = ("apex", "scripts", "deploy", "mev_bot", "contracts")
    old.EXCLUDED_DIR_NAMES = frozenset({"data", "tests", "state"})
    monkeypatch.setitem(sys.modules, "apex.security_audit", old)
    _write(root / "mev_bot" / "node_modules" / "dep.js", "noise\n")
    _write(root / ".claude" / "worktrees" / "w1" / "apex" / "x.py", "noise\n")
    fp0 = WRD.source_tree_fingerprint(root)
    for rel in ("mev_bot/node_modules/dep.js", ".claude/worktrees/w1/apex/x.py") + NOT_SCANNED:
        (root / rel).write_text("changed and longer\n", encoding="utf-8")
        assert WRD.source_tree_fingerprint(root) == fp0, rel
    (root / "apex" / "data" / "fees.py").write_text("TAKER_BPS = 9.99\n", encoding="utf-8")
    assert WRD.source_tree_fingerprint(root) != fp0, "apex/data/ is code: the fallback never skips it by its bare name"


def test_a_broken_audit_listing_falls_back_to_the_walk_and_never_raises(tmp_path: Path, monkeypatch):
    root = _repo(tmp_path)

    def boom(_r):
        raise RuntimeError("git exploded")

    monkeypatch.setitem(sys.modules, "apex.security_audit", _fake_audit(boom))
    fp0 = WRD.source_tree_fingerprint(root)
    calls = {"n": 0}

    def audit_fn(_root):
        calls["n"] += 1
        return {"ok": True}

    assert WRD.cached_security_audit(root, audit_fn) == {"ok": True}
    assert WRD.cached_security_audit(root, audit_fn) == {"ok": True} and calls["n"] == 1
    (root / "apex" / "data" / "fees.py").write_text("TAKER_BPS = 9.99\n", encoding="utf-8")
    assert WRD.source_tree_fingerprint(root) != fp0
    assert WRD.cached_security_audit(root, audit_fn) == {"ok": True} and calls["n"] == 2
