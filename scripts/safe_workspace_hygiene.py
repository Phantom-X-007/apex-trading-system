"""APEX Wave 31 — Safe, Non-Destructive Workspace & Disk Hygiene Tool.

Constitutional Safety Rules:
  - NEVER deletes `data/`, `state/mainnet/`, `state/testnet/`, `state/ledger/`,
    `state/releases/`, `contracts/`, `mev_bot/`, `apex/`, `docs/`, `tests/`, or
    `AGENTS.md`.
  - Default mode (`--audit`): 100% READ-ONLY inspection of disk usage, stale T3
    worktrees, cold-archive candidates, rebuildable caches, git worktrees and
    local branches merged into the base ref.
  - `--archive-cold`: Compresses old `reports/` (>7 days) and legacy pre-compact
    backups (`state/twap_lifecycle_before_compact`) into verified `.zip` archives
    under `state/cold_archive/<YYYYMMDD>/` BEFORE releasing uncompressed copies.
    Nothing is ever permanently lost — every archived folder restores with 1 unzip.
  - `--prune-caches`: Removes ONLY regenerate-able `.pytest_cache` and `__pycache__`.

W68 PR3 — multi-root git worktree & merged-branch audit (fail closed):
  - Every registered worktree (`git worktree list --porcelain`, all roots) is
    inventoried and categorised (`t3`, `claude`, `apex_wt`, `temp`, `other`); the
    primary checkout is never a candidate.
  - `safe_to_prune` = not locked, not the current checkout, clean
    (`git status --porcelain` empty, untracked included) and HEAD an ancestor of
    the base ref. Any git error, missing or unreadable path => False.
  - `--prune-clean-merged` and `--prune-merged-branches` are DRY-RUN unless
    `--apply` is also passed. With `--apply`, every candidate is re-checked right
    before removal; worktrees go through `git worktree remove` (never `--force`)
    and branches through `git branch -d` (never `-D`). A worktree holding a
    symlink/junction is skipped so removal can never reach through a link into
    another checkout.
  - `--check-thresholds` exits 2 when worktree or merged-branch counts exceed
    `--max-worktrees` / `--max-merged-branches`.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

ROOT = Path(__file__).resolve().parents[1]
PROTECTED_PREFIXES = (
    "data",
    "contracts",
    "mev_bot",
    "apex",
    "docs",
    "tests",
    "agents.md",
    "state/mainnet",
    "state/testnet",
    "state/ledger",
    "state/releases",
    "state/cold_archive",
)
PROTECTED_BRANCHES = frozenset({"feat/agent-desk", "main", "master"})
BASE_REF_CANDIDATES = ("origin/feat/agent-desk", "feat/agent-desk", "HEAD")
WORKTREE_CATEGORIES = ("t3", "claude", "apex_wt", "temp", "other")
DEFAULT_MAX_WORKTREES = 30
DEFAULT_MAX_MERGED_BRANCHES = 50
GIT_TIMEOUT_S = 120
EXIT_OK = 0
EXIT_THRESHOLD_EXCEEDED = 2


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    total = 0
    for dirpath, _, filenames in os.walk(path):
        for fn in filenames:
            try:
                total += (Path(dirpath) / fn).stat().st_size
            except OSError:
                pass
    return total


def _is_protected(rel_posix: str) -> bool:
    norm = rel_posix.strip("/").lower()
    for pref in PROTECTED_PREFIXES:
        if norm == pref or norm.startswith(pref + "/"):
            return True
    return False


# ---------------------------------------------------------------------------
# git helpers (read-only unless explicitly named remove/delete)
# ---------------------------------------------------------------------------

def _git(args: Sequence[str], cwd: Path) -> Tuple[int, str, str]:
    """Run git without optional locks; any spawn failure maps to rc=-1 (fail closed)."""
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        cp = subprocess.run(
            ["git", "--no-optional-locks", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT_S,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, "", f"{type(exc).__name__}: {exc}"
    return cp.returncode, cp.stdout, cp.stderr


def _norm_path(p: str | Path) -> str:
    try:
        resolved = Path(p).resolve()
    except (OSError, RuntimeError):
        resolved = Path(os.path.abspath(str(p)))
    return os.path.normcase(str(resolved))


def _is_within(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent.rstrip("\\/") + os.sep)


def parse_worktree_porcelain(text: str) -> List[Dict[str, Any]]:
    """Parse `git worktree list --porcelain` into dicts (first entry = primary)."""
    entries: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    for raw in text.splitlines():
        line = raw.rstrip("\r")
        if not line:
            if cur is not None:
                entries.append(cur)
                cur = None
            continue
        key, _, val = line.partition(" ")
        if key == "worktree":
            if cur is not None:
                entries.append(cur)
            cur = {
                "path": val,
                "head": None,
                "branch": None,
                "detached": False,
                "bare": False,
                "locked": False,
                "locked_reason": None,
                "prunable": False,
                "prunable_reason": None,
            }
            continue
        if cur is None:
            continue
        if key == "HEAD":
            cur["head"] = val or None
        elif key == "branch":
            cur["branch"] = val[len("refs/heads/"):] if val.startswith("refs/heads/") else val
        elif key == "detached":
            cur["detached"] = True
        elif key == "bare":
            cur["bare"] = True
        elif key == "locked":
            cur["locked"] = True
            cur["locked_reason"] = val or None
        elif key == "prunable":
            cur["prunable"] = True
            cur["prunable_reason"] = val or None
    if cur is not None:
        entries.append(cur)
    return entries


def categorize_worktree(path: str) -> str:
    """Bucket a worktree path into t3 / claude / apex_wt / temp / other."""
    norm = path.replace("\\", "/").lower()
    parts = [p for p in norm.split("/") if p]
    if "/.t3/worktrees/" in norm:
        return "t3"
    if "/.claude/worktrees/" in norm or ".claude" in parts:
        return "claude"
    if any(p.startswith(("apex-wt", "apex_wt")) for p in parts):
        return "apex_wt"
    tmp_roots = {_norm_path(tempfile.gettempdir())}
    for env_key in ("TEMP", "TMP", "TMPDIR"):
        if os.environ.get(env_key):
            tmp_roots.add(_norm_path(os.environ[env_key]))
    np_ = _norm_path(path)
    if any(_is_within(np_, t) for t in tmp_roots) or "temp" in parts or "tmp" in parts:
        return "temp"
    return "other"


def resolve_base_ref(root: Path, base_ref: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    """Return (ref_name, commit_sha). An explicit ref that does not resolve => (ref, None)."""
    candidates = (base_ref,) if base_ref else BASE_REF_CANDIDATES
    for ref in candidates:
        rc, out, _ = _git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], root)
        if rc == 0 and out.strip():
            return ref, out.strip()
    return (base_ref, None) if base_ref else (None, None)


def _is_ancestor(root: Path, head: Optional[str], base_sha: Optional[str]) -> Optional[bool]:
    if not head or not base_sha:
        return None
    rc, _, _ = _git(["merge-base", "--is-ancestor", head, base_sha], root)
    if rc == 0:
        return True
    if rc == 1:
        return False
    return None


def _worktree_clean(path: Path) -> Optional[bool]:
    """True only when `git status --porcelain` (untracked included) is empty."""
    try:
        if not path.is_dir():
            return None
    except OSError:
        return None
    rc, out, _ = _git(["status", "--porcelain", "--untracked-files=all"], path)
    if rc != 0:
        return None
    return out.strip() == ""


def _is_link_or_junction(p: Path) -> bool:
    try:
        if p.is_symlink():
            return True
        is_junction = getattr(p, "is_junction", None)
        if callable(is_junction) and is_junction():
            return True
        st = os.lstat(p)
    except OSError:
        return True  # unreadable => treat as unsafe
    attrs = getattr(st, "st_file_attributes", 0)
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attrs & reparse)


def find_links(path: Path, limit: int = 5) -> List[str]:
    """List symlinks/junctions inside a worktree (never followed). Errors count as links."""
    found: List[str] = []
    stack = [path]
    while stack and len(found) < limit:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError:
            found.append(str(cur))
            continue
        for e in entries:
            if e.name == ".git" and cur == path:
                continue
            ep = Path(e.path)
            if _is_link_or_junction(ep):
                found.append(str(ep))
                if len(found) >= limit:
                    break
                continue
            try:
                if e.is_dir(follow_symlinks=False):
                    stack.append(ep)
            except OSError:
                found.append(str(ep))
    return found


def _current_paths(root: Path) -> Set[str]:
    cur = {_norm_path(root)}
    try:
        cur.add(_norm_path(os.getcwd()))
    except OSError:
        pass
    return cur


def _is_current(wt_path: str, current: Iterable[str]) -> bool:
    np_ = _norm_path(wt_path)
    return any(_is_within(c, np_) for c in current)


def _list_worktrees(root: Path) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    rc, out, err = _git(["worktree", "list", "--porcelain"], root)
    if rc != 0:
        return [], (err.strip() or f"git worktree list rc={rc}")
    return parse_worktree_porcelain(out), None


def _evaluate_worktree(root: Path, entry: Dict[str, Any], base_sha: Optional[str],
                       current: Set[str]) -> Dict[str, Any]:
    path = entry["path"]
    p = Path(path)
    try:
        exists = p.is_dir()
    except OSError:
        exists = False
    is_current = _is_current(path, current)
    clean = _worktree_clean(p) if exists else None
    merged = _is_ancestor(root, entry.get("head"), base_sha)
    reasons: List[str] = []
    if entry.get("locked"):
        reasons.append("locked")
    if is_current:
        reasons.append("current_checkout")
    if not exists:
        reasons.append("path_missing")
    elif clean is None:
        reasons.append("status_error")
    elif not clean:
        reasons.append("dirty")
    if merged is None:
        reasons.append("ancestry_unknown")
    elif not merged:
        reasons.append("not_merged")
    safe = (not entry.get("locked")) and (not is_current) and exists and clean is True and merged is True
    return {
        "path": path,
        "category": categorize_worktree(path),
        "branch": entry.get("branch"),
        "detached": bool(entry.get("detached")),
        "head": entry.get("head"),
        "locked": bool(entry.get("locked")),
        "locked_reason": entry.get("locked_reason"),
        "exists": exists,
        "is_current_cwd": is_current,
        "clean": clean,
        "merged_into_base": merged,
        "prunable_stale_metadata": bool(entry.get("prunable")) or not exists,
        "safe_to_prune": bool(safe),
        "blocked_by": reasons,
    }


def audit_git_worktrees(root: Path, base_sha: Optional[str], *, max_workers: int = 8) -> Dict[str, Any]:
    entries, err = _list_worktrees(root)
    if err is not None:
        return {"error": err, "primary_root": None, "total": 0, "by_category": {},
                "safe_to_prune_count": 0, "stale_metadata_count": 0, "worktrees": [],
                "checked_out_branches": []}
    primary = entries[0]["path"] if entries else None
    others = [e for e in entries[1:] if not e.get("bare")]
    current = _current_paths(root)
    with cf.ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        rows = list(pool.map(lambda e: _evaluate_worktree(root, e, base_sha, current), others))
    rows.sort(key=lambda r: r["path"].lower())
    by_cat = {c: 0 for c in WORKTREE_CATEGORIES}
    for r in rows:
        by_cat[r["category"]] += 1
    checked_out = sorted({e["branch"] for e in entries if e.get("branch")})
    return {
        "error": None,
        "primary_root": primary,
        "total": len(rows),
        "by_category": by_cat,
        "safe_to_prune_count": sum(1 for r in rows if r["safe_to_prune"]),
        "stale_metadata_count": sum(1 for r in rows if r["prunable_stale_metadata"]),
        "worktrees": rows,
        "checked_out_branches": checked_out,
    }


def _list_branches(root: Path, merged_sha: Optional[str] = None) -> Optional[List[str]]:
    args = ["for-each-ref", "--format=%(refname:short)"]
    if merged_sha:
        args.append(f"--merged={merged_sha}")
    args.append("refs/heads")
    rc, out, _ = _git(args, root)
    if rc != 0:
        return None
    return sorted(line.strip() for line in out.splitlines() if line.strip())


def audit_branches(root: Path, base_ref: Optional[str], base_sha: Optional[str],
                   checked_out: Iterable[str]) -> Dict[str, Any]:
    all_b = _list_branches(root)
    if all_b is None:
        return {"error": "git for-each-ref failed", "total_local": 0, "merged_count": 0,
                "merged": [], "safe_to_delete_branches": [], "safe_to_delete_count": 0}
    merged = _list_branches(root, base_sha) if base_sha else []
    if merged is None:
        return {"error": "git for-each-ref --merged failed", "total_local": len(all_b),
                "merged_count": 0, "merged": [], "safe_to_delete_branches": [],
                "safe_to_delete_count": 0}
    out_set = set(checked_out)
    exclude = set(PROTECTED_BRANCHES)
    if base_ref:
        exclude.add(base_ref)
    safe = [b for b in merged if b not in exclude and b not in out_set]
    return {
        "error": None if base_sha else "base_ref unresolved; nothing marked merged",
        "total_local": len(all_b),
        "merged_count": len(merged),
        "merged": merged,
        "protected": sorted(PROTECTED_BRANCHES),
        "checked_out_merged": sorted(b for b in merged if b in out_set),
        "safe_to_delete_branches": safe,
        "safe_to_delete_count": len(safe),
    }


# ---------------------------------------------------------------------------
# audit
# ---------------------------------------------------------------------------

def audit_workspace(root: Path = ROOT, *, base_ref: Optional[str] = None, write_report: bool = True,
                    t3_worktrees_root: Optional[Path] = None) -> Dict[str, Any]:
    root = Path(root)
    now = dt.datetime.now(dt.timezone.utc)
    cutoff_7d = now - dt.timedelta(days=7)

    top_folders: List[Dict[str, Any]] = []
    for child in sorted(root.iterdir()):
        if child.is_dir() and child.name != ".git":
            sz = _dir_size_bytes(child)
            top_folders.append({"folder": child.name, "size_mb": round(sz / (1024 * 1024), 2)})
    top_folders.sort(key=lambda x: x["size_mb"], reverse=True)

    # Cold-archive candidates (reversible zip only — never permanent deletion)
    cold_candidates: List[Dict[str, Any]] = []
    pre_compact = root / "state" / "twap_lifecycle_before_compact"
    if pre_compact.is_dir():
        cold_candidates.append({
            "rel_path": "state/twap_lifecycle_before_compact",
            "reason": "Legacy pre-compaction backup (safe to zip into cold archive)",
            "size_mb": round(_dir_size_bytes(pre_compact) / (1024 * 1024), 2),
        })

    reports_dir = root / "reports"
    if reports_dir.is_dir():
        for item in sorted(reports_dir.iterdir()):
            try:
                mtime = dt.datetime.fromtimestamp(item.stat().st_mtime, tz=dt.timezone.utc)
            except OSError:
                continue
            if mtime < cutoff_7d:
                sz_mb = round(_dir_size_bytes(item) / (1024 * 1024), 2)
                if sz_mb >= 1.0:
                    cold_candidates.append({
                        "rel_path": f"reports/{item.name}",
                        "reason": f"Historical report older than 7d (last modified {mtime.strftime('%Y-%m-%d')})",
                        "size_mb": sz_mb,
                    })

    # Rebuildable caches
    cache_dirs: List[Path] = []
    for cand in (root / ".pytest_cache",):
        if cand.is_dir():
            cache_dirs.append(cand)
    for dirpath, dirnames, _ in os.walk(root):
        rel = Path(dirpath).relative_to(root).as_posix()
        if rel.startswith(".git") or rel.startswith("data") or "node_modules" in rel:
            dirnames[:] = []
            continue
        if "__pycache__" in dirnames:
            cache_dirs.append(Path(dirpath) / "__pycache__")
            dirnames.remove("__pycache__")
    cache_mb = round(sum(_dir_size_bytes(p) for p in cache_dirs) / (1024 * 1024), 2)

    rust_target = root / "rust" / "apex-core" / "target"
    rust_target_mb = round(_dir_size_bytes(rust_target) / (1024 * 1024), 2) if rust_target.is_dir() else 0.0

    # External T3 worktrees (read-only audit — NEVER deleted by this script)
    wt_root = t3_worktrees_root if t3_worktrees_root is not None else (
        Path.home() / ".t3" / "worktrees" / "apex-trading-system")
    wt_count = 0
    wt_mb = 0.0
    if wt_root.is_dir():
        wt_dirs = [d for d in wt_root.iterdir() if d.is_dir()]
        wt_count = len(wt_dirs)
        wt_mb = round(_dir_size_bytes(wt_root) / (1024 * 1024), 2)

    # Git worktrees (all roots) + local branches merged into base ref — read-only.
    resolved_ref, base_sha = resolve_base_ref(root, base_ref)
    git_wt = audit_git_worktrees(root, base_sha)
    branches = audit_branches(root, resolved_ref, base_sha, git_wt.get("checked_out_branches", []))

    cold_total_mb = round(sum(c["size_mb"] for c in cold_candidates), 2)
    report = {
        "as_of_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mode": "READ_ONLY_AUDIT",
        "top_folders_mb": top_folders[:12],
        "cold_archive_candidates": cold_candidates,
        "cold_archive_total_mb": cold_total_mb,
        "rebuildable_python_caches": {"count": len(cache_dirs), "size_mb": cache_mb},
        "rust_build_target_mb": rust_target_mb,
        "stale_t3_worktrees_owner_review": {
            "path": str(wt_root),
            "count": wt_count,
            "size_mb": wt_mb,
            "note": "Never auto-deleted; owner can archive/remove finished T3 threads or run git worktree prune.",
        },
        "base_ref": {"requested": base_ref, "resolved": resolved_ref, "sha": base_sha},
        "git_worktrees": git_wt,
        "local_branches": branches,
        "reclaimable_summary_mb": {
            "reversible_cold_archive_mb": cold_total_mb,
            "python_caches_mb": cache_mb,
            "rust_target_cache_mb": rust_target_mb,
            "stale_t3_worktrees_mb": wt_mb,
            "total_potential_mb": round(cold_total_mb + cache_mb + rust_target_mb + wt_mb, 2),
        },
    }
    if write_report:
        out_p = root / "state" / "paper" / "hygiene_audit.json"
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


# ---------------------------------------------------------------------------
# guarded pruning (dry-run unless apply=True)
# ---------------------------------------------------------------------------

def prune_clean_merged_worktrees(root: Path, report: Dict[str, Any], *, apply: bool = False) -> Dict[str, Any]:
    """Remove clean, merged, unlocked, non-current worktrees. Dry-run unless apply=True.

    Each candidate is re-checked immediately before removal (fresh porcelain lock
    state, cleanliness, ancestry, link scan); `git worktree remove` is used
    without `--force` so git itself refuses dirty or locked trees as a second guard.
    """
    root = Path(root)
    candidates = [w for w in report.get("git_worktrees", {}).get("worktrees", []) if w.get("safe_to_prune")]
    base_sha = (report.get("base_ref") or {}).get("sha")
    result: Dict[str, Any] = {
        "action": "prune_clean_merged_worktrees",
        "mode": "APPLY" if apply else "DRY_RUN",
        "base_sha": base_sha,
        "candidates": [w["path"] for w in candidates],
        "removed": [],
        "skipped": [],
        "git_worktree_prune": None,
    }
    if not apply:
        return result
    current = _current_paths(root)
    primary = report.get("git_worktrees", {}).get("primary_root")
    for w in candidates:
        path = w["path"]
        entries, err = _list_worktrees(root)
        if err is not None:
            result["skipped"].append({"path": path, "reason": f"worktree_list_error: {err}"})
            continue
        fresh = next((e for e in entries[1:] if _norm_path(e["path"]) == _norm_path(path)), None)
        reason: Optional[str] = None
        if fresh is None:
            reason = "no_longer_registered"
        elif primary and _norm_path(path) == _norm_path(primary):
            reason = "primary_root"
        elif fresh.get("locked"):
            reason = "locked"
        elif _is_current(path, current):
            reason = "current_checkout"
        elif fresh.get("head") != w.get("head"):
            reason = "head_moved"
        else:
            clean = _worktree_clean(Path(path))
            if clean is not True:
                reason = "dirty" if clean is False else "status_error"
            elif _is_ancestor(root, fresh.get("head"), base_sha) is not True:
                reason = "not_merged_or_unknown"
            else:
                links = find_links(Path(path))
                if links:
                    reason = f"contains_link_or_junction: {links[0]}"
        if reason is not None:
            result["skipped"].append({"path": path, "reason": reason})
            continue
        rc, _, err_txt = _git(["worktree", "remove", path], root)
        if rc == 0:
            result["removed"].append(path)
        else:
            result["skipped"].append({"path": path, "reason": f"git_worktree_remove_refused: {err_txt.strip()[:300]}"})
    rc, _, err_txt = _git(["worktree", "prune"], root)
    result["git_worktree_prune"] = "ok" if rc == 0 else f"failed: {err_txt.strip()[:300]}"
    return result


def prune_merged_branches(root: Path, report: Dict[str, Any], *, apply: bool = False) -> Dict[str, Any]:
    """Delete merged local branches via `git branch -d` (never -D). Dry-run unless apply=True."""
    root = Path(root)
    br = report.get("local_branches", {})
    candidates = list(br.get("safe_to_delete_branches", []))
    base = report.get("base_ref") or {}
    result: Dict[str, Any] = {
        "action": "prune_merged_branches",
        "mode": "APPLY" if apply else "DRY_RUN",
        "base_sha": base.get("sha"),
        "candidates": candidates,
        "deleted": [],
        "skipped": [],
    }
    if not apply:
        return result
    base_sha = base.get("sha")
    exclude = set(PROTECTED_BRANCHES)
    if base.get("resolved"):
        exclude.add(base["resolved"])
    for b in candidates:
        if b in exclude:
            result["skipped"].append({"branch": b, "reason": "protected"})
            continue
        entries, err = _list_worktrees(root)
        if err is not None:
            result["skipped"].append({"branch": b, "reason": f"worktree_list_error: {err}"})
            continue
        if any(e.get("branch") == b for e in entries):
            result["skipped"].append({"branch": b, "reason": "checked_out"})
            continue
        rc, sha, _ = _git(["rev-parse", "--verify", "--quiet", f"refs/heads/{b}"], root)
        if rc != 0 or not sha.strip():
            result["skipped"].append({"branch": b, "reason": "missing"})
            continue
        if _is_ancestor(root, sha.strip(), base_sha) is not True:
            result["skipped"].append({"branch": b, "reason": "not_merged_or_unknown"})
            continue
        rc, _, err_txt = _git(["branch", "-d", b], root)
        if rc == 0:
            result["deleted"].append(b)
        else:
            result["skipped"].append({"branch": b, "reason": f"git_branch_d_refused: {err_txt.strip()[:300]}"})
    return result


def check_thresholds(report: Dict[str, Any], *, max_worktrees: int = DEFAULT_MAX_WORKTREES,
                     max_merged_branches: int = DEFAULT_MAX_MERGED_BRANCHES) -> Dict[str, Any]:
    wt_count = int(report.get("git_worktrees", {}).get("total", 0))
    mb_count = int(report.get("local_branches", {}).get("merged_count", 0))
    breaches: List[str] = []
    if wt_count > max_worktrees:
        breaches.append(f"worktrees {wt_count} > max {max_worktrees}")
    if mb_count > max_merged_branches:
        breaches.append(f"merged_branches {mb_count} > max {max_merged_branches}")
    return {
        "worktrees": wt_count,
        "max_worktrees": max_worktrees,
        "merged_branches": mb_count,
        "max_merged_branches": max_merged_branches,
        "verdict": "EXCEEDED" if breaches else "WITHIN_LIMITS",
        "breaches": breaches,
        "exit_code": EXIT_THRESHOLD_EXCEEDED if breaches else EXIT_OK,
    }


def archive_cold_candidates(root: Path = ROOT) -> Dict[str, Any]:
    """Compress cold candidates into verified ZIPs under state/cold_archive/ (100% reversible)."""
    audit = audit_workspace(root)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
    dest_dir = root / "state" / "cold_archive" / stamp
    dest_dir.mkdir(parents=True, exist_ok=True)

    archived: List[Dict[str, Any]] = []
    for item in audit["cold_archive_candidates"]:
        rel = item["rel_path"]
        if _is_protected(rel):
            continue
        src = root / rel
        if not src.exists():
            continue
        safe_name = rel.replace("/", "__") + ".zip"
        zip_path = dest_dir / safe_name
        before_bytes = _dir_size_bytes(src)
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            if src.is_file():
                zf.write(src, arcname=src.name)
            else:
                for dirpath, _, filenames in os.walk(src):
                    for fn in filenames:
                        fp = Path(dirpath) / fn
                        zf.write(fp, arcname=fp.relative_to(src.parent).as_posix())
        # Verify archive CRC integrity before releasing uncompressed original
        with zipfile.ZipFile(zip_path, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                zip_path.unlink(missing_ok=True)
                raise RuntimeError(f"Archive integrity check failed for {rel}: bad entry {bad}")
        after_bytes = zip_path.stat().st_size
        if src.is_dir():
            shutil.rmtree(src)
        else:
            src.unlink()
        archived.append({
            "rel_path": rel,
            "archive_path": zip_path.relative_to(root).as_posix(),
            "before_mb": round(before_bytes / (1024 * 1024), 2),
            "after_mb": round(after_bytes / (1024 * 1024), 2),
            "saved_mb": round((before_bytes - after_bytes) / (1024 * 1024), 2),
        })
    return {
        "archived_count": len(archived),
        "total_saved_mb": round(sum(a["saved_mb"] for a in archived), 2),
        "items": archived,
    }


def prune_rebuildable_caches(root: Path = ROOT) -> Dict[str, Any]:
    """Remove only rebuildable Python bytecode caches (__pycache__, .pytest_cache)."""
    removed = 0
    saved_bytes = 0
    for dirpath, dirnames, _ in os.walk(root):
        rel = Path(dirpath).relative_to(root).as_posix()
        if rel.startswith(".git") or rel.startswith("data") or "node_modules" in rel:
            dirnames[:] = []
            continue
        for target in ("__pycache__", ".pytest_cache"):
            if target in dirnames:
                p = Path(dirpath) / target
                saved_bytes += _dir_size_bytes(p)
                shutil.rmtree(p, ignore_errors=True)
                dirnames.remove(target)
                removed += 1
    return {"removed_cache_dirs": removed, "saved_mb": round(saved_bytes / (1024 * 1024), 2)}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _print_text(rep: Dict[str, Any], actions: Dict[str, Any]) -> None:
    s = rep["reclaimable_summary_mb"]
    print("================================================================================")
    print("APEX SAFE WORKSPACE HYGIENE AUDIT (ZERO PERMANENT DELETION BY DEFAULT)")
    print("================================================================================")
    print(f"Reversible Cold Archive Candidates: {s['reversible_cold_archive_mb']:.1f} MB ({len(rep['cold_archive_candidates'])} items)")
    print(f"Rebuildable Python Caches:          {s['python_caches_mb']:.1f} MB ({rep['rebuildable_python_caches']['count']} dirs)")
    print(f"Rust Target Build Cache:            {s['rust_target_cache_mb']:.1f} MB")
    print(f"Stale T3 Worktrees (Owner Review):  {s['stale_t3_worktrees_mb']:.1f} MB ({rep['stale_t3_worktrees_owner_review']['count']} worktrees)")
    print(f"Total Potential Space Reclaimable:  {s['total_potential_mb']:.1f} MB")
    base = rep["base_ref"]
    gw = rep["git_worktrees"]
    br = rep["local_branches"]
    print("--------------------------------------------------------------------------------")
    print(f"Base ref:                           {base['resolved']} ({(base['sha'] or 'UNRESOLVED')[:12]})")
    if gw.get("error"):
        print(f"Git worktrees:                      ERROR {gw['error']}")
    else:
        cats = ", ".join(f"{k}={v}" for k, v in gw["by_category"].items())
        print(f"Git worktrees (excl. primary):      {gw['total']} ({cats})")
        print(f"  safe_to_prune (clean+merged):     {gw['safe_to_prune_count']}")
        print(f"  stale metadata (path missing):    {gw['stale_metadata_count']}")
    print(f"Local branches:                     {br['total_local']} total, {br['merged_count']} merged into base")
    print(f"  safe_to_delete_branches:          {br['safe_to_delete_count']}")
    if br.get("error"):
        print(f"  note: {br['error']}")

    for key in ("archive_cold", "prune_caches"):
        if key in actions:
            res = actions[key]
            if key == "archive_cold":
                print(f"\n[ARCHIVED COLD] {res['archived_count']} items compressed safely into state/cold_archive/ | Saved {res['total_saved_mb']:.1f} MB")
            else:
                print(f"[PRUNED CACHES] {res['removed_cache_dirs']} cache dirs cleared | Saved {res['saved_mb']:.1f} MB")
    if "prune_clean_merged" in actions:
        res = actions["prune_clean_merged"]
        print(f"\n[PRUNE CLEAN+MERGED WORKTREES — {res['mode']}] {len(res['candidates'])} candidate(s)")
        for c in res["candidates"]:
            print(f"  candidate: {c}")
        if res["mode"] == "DRY_RUN":
            print("  dry-run: nothing removed (pass --apply to remove; uses git worktree remove, never --force)")
        else:
            for c in res["removed"]:
                print(f"  removed:   {c}")
            for sk in res["skipped"]:
                print(f"  skipped:   {sk['path']} ({sk['reason']})")
            print(f"  git worktree prune: {res['git_worktree_prune']}")
    if "prune_merged_branches" in actions:
        res = actions["prune_merged_branches"]
        print(f"\n[PRUNE MERGED BRANCHES — {res['mode']}] {len(res['candidates'])} candidate(s)")
        for c in res["candidates"]:
            print(f"  candidate: {c}")
        if res["mode"] == "DRY_RUN":
            print("  dry-run: nothing deleted (pass --apply to delete; uses git branch -d, never -D)")
        else:
            for c in res["deleted"]:
                print(f"  deleted:   {c}")
            for sk in res["skipped"]:
                print(f"  skipped:   {sk['branch']} ({sk['reason']})")
    if "thresholds" in actions:
        t = actions["thresholds"]
        print(f"\n[THRESHOLDS] {t['verdict']}: worktrees {t['worktrees']}/{t['max_worktrees']}, "
              f"merged branches {t['merged_branches']}/{t['max_merged_branches']}")
        for b in t["breaches"]:
            print(f"  breach: {b}")


def main(argv: Optional[Sequence[str]] = None, *, root: Optional[Path] = None) -> int:
    ap = argparse.ArgumentParser(description="APEX Safe Non-Destructive Workspace Hygiene")
    ap.add_argument("--archive-cold", action="store_true", help="Compress old reports & legacy backups into verified ZIPs in state/cold_archive/")
    ap.add_argument("--prune-caches", action="store_true", help="Clear only rebuildable __pycache__ and .pytest_cache")
    ap.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    ap.add_argument("--no-write-report", action="store_true", help="Do not write state/paper/hygiene_audit.json")
    ap.add_argument("--base-ref", default=None, help="Ref that 'merged' is measured against (default: origin/feat/agent-desk -> feat/agent-desk -> HEAD)")
    ap.add_argument("--prune-clean-merged", action="store_true", help="List clean+merged worktrees to remove (DRY-RUN unless --apply)")
    ap.add_argument("--prune-merged-branches", action="store_true", help="List merged, un-checked-out, unprotected local branches to delete (DRY-RUN unless --apply)")
    ap.add_argument("--apply", action="store_true", help="Actually execute --prune-clean-merged / --prune-merged-branches after re-checking each candidate")
    ap.add_argument("--check-thresholds", action="store_true", help="Exit 2 when worktree or merged-branch counts exceed the limits")
    ap.add_argument("--max-worktrees", type=int, default=DEFAULT_MAX_WORKTREES)
    ap.add_argument("--max-merged-branches", type=int, default=DEFAULT_MAX_MERGED_BRANCHES)
    args = ap.parse_args(argv)
    root_p = Path(root) if root is not None else ROOT

    rep = audit_workspace(root_p, base_ref=args.base_ref, write_report=not args.no_write_report)
    actions: Dict[str, Any] = {}
    if args.archive_cold:
        actions["archive_cold"] = archive_cold_candidates(root_p)
    if args.prune_caches:
        actions["prune_caches"] = prune_rebuildable_caches(root_p)
    if args.prune_clean_merged:
        actions["prune_clean_merged"] = prune_clean_merged_worktrees(root_p, rep, apply=args.apply)
    if args.prune_merged_branches:
        actions["prune_merged_branches"] = prune_merged_branches(root_p, rep, apply=args.apply)
    exit_code = EXIT_OK
    if args.check_thresholds:
        actions["thresholds"] = check_thresholds(rep, max_worktrees=args.max_worktrees,
                                                 max_merged_branches=args.max_merged_branches)
        exit_code = actions["thresholds"]["exit_code"]

    if args.json:
        print(json.dumps({"report": rep, "actions": actions, "exit_code": exit_code}, indent=2))
    else:
        _print_text(rep, actions)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
