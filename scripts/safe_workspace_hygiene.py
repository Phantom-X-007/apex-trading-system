"""APEX Wave 31 — Safe, Non-Destructive Workspace & Disk Hygiene Tool.

Constitutional Safety Rules:
  - NEVER deletes `data/`, `state/mainnet/`, `state/testnet/`, `state/ledger/`,
    `state/releases/`, `contracts/`, `mev_bot/`, `apex/`, or `AGENTS.md`.
  - Default mode (`--audit`): 100% READ-ONLY inspection of disk usage, stale T3
    worktrees, cold-archive candidates, rebuildable caches, and Python RAM usage.
  - `--archive-cold`: Compresses old `reports/` (>7 days) and legacy pre-compact
    backups (`state/twap_lifecycle_before_compact`) into verified `.zip` archives
    under `state/cold_archive/<YYYYMMDD>/` BEFORE releasing uncompressed copies.
    Nothing is ever permanently lost — every archived folder restores with 1 unzip.
  - `--prune-caches`: Removes ONLY regenerate-able `.pytest_cache` and `__pycache__`.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import zipfile
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
PROTECTED_PREFIXES = (
    "data",
    "contracts",
    "mev_bot",
    "apex",
    "docs",
    "tests",
    "state/mainnet",
    "state/testnet",
    "state/ledger",
    "state/releases",
    "state/cold_archive",
)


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


def audit_workspace(root: Path = ROOT) -> Dict[str, Any]:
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
    wt_root = Path.home() / ".t3" / "worktrees" / "apex-trading-system"
    wt_count = 0
    wt_mb = 0.0
    if wt_root.is_dir():
        wt_dirs = [d for d in wt_root.iterdir() if d.is_dir()]
        wt_count = len(wt_dirs)
        wt_mb = round(_dir_size_bytes(wt_root) / (1024 * 1024), 2)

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
        "reclaimable_summary_mb": {
            "reversible_cold_archive_mb": cold_total_mb,
            "python_caches_mb": cache_mb,
            "rust_target_cache_mb": rust_target_mb,
            "stale_t3_worktrees_mb": wt_mb,
            "total_potential_mb": round(cold_total_mb + cache_mb + rust_target_mb + wt_mb, 2),
        },
    }
    out_p = root / "state" / "paper" / "hygiene_audit.json"
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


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


def main() -> None:
    ap = argparse.ArgumentParser(description="APEX Safe Non-Destructive Workspace Hygiene")
    ap.add_argument("--archive-cold", action="store_true", help="Compress old reports & legacy backups into verified ZIPs in state/cold_archive/")
    ap.add_argument("--prune-caches", action="store_true", help="Clear only rebuildable __pycache__ and .pytest_cache")
    args = ap.parse_args()

    rep = audit_workspace(ROOT)
    s = rep["reclaimable_summary_mb"]
    print("================================================================================")
    print("APEX SAFE WORKSPACE HYGIENE AUDIT (ZERO PERMANENT DELETION)")
    print("================================================================================")
    print(f"Reversible Cold Archive Candidates: {s['reversible_cold_archive_mb']:.1f} MB ({len(rep['cold_archive_candidates'])} items)")
    print(f"Rebuildable Python Caches:          {s['python_caches_mb']:.1f} MB ({rep['rebuildable_python_caches']['count']} dirs)")
    print(f"Rust Target Build Cache:            {s['rust_target_cache_mb']:.1f} MB")
    print(f"Stale T3 Worktrees (Owner Review):  {s['stale_t3_worktrees_mb']:.1f} MB ({rep['stale_t3_worktrees_owner_review']['count']} worktrees)")
    print(f"Total Potential Space Reclaimable:  {s['total_potential_mb']:.1f} MB")

    if args.archive_cold:
        res = archive_cold_candidates(ROOT)
        print(f"\n[ARCHIVED COLD] {res['archived_count']} items compressed safely into state/cold_archive/ | Saved {res['total_saved_mb']:.1f} MB")
    if args.prune_caches:
        res = prune_rebuildable_caches(ROOT)
        print(f"[PRUNED CACHES] {res['removed_cache_dirs']} cache dirs cleared | Saved {res['saved_mb']:.1f} MB")


if __name__ == "__main__":
    main()
