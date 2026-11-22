"""Package a read-only, secret-free `data/hl` market-history snapshot for remote paper twins (e.g. Linux CI/Nino).

Strictly excludes:
  - Raw high-volume `tape/`, `outcomes/`, `_before_compact/` directories
  - Any path matching secret patterns (`.env`, `token`, `viewers.json`, `remote.json`, `run.ps1`, `.key`, `secrets`, `mainnet.env`)
  - Any `state/` file except the optional explicitly requested frozen model `state/fund/hl_shadow/xs_ml_net.joblib`

Dry-run by default: pass `--apply` to write the `.tar.gz` archive and `.sha256` + `.manifest.json` files.
Never uploads automatically.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SECRET_PATTERNS = (
    ".env",
    "token",
    "viewers.json",
    "remote.json",
    "run.ps1",
    ".key",
    "secrets",
    "mainnet.env",
    "server_key",
    "armed",
)
EXCLUDED_TOP_DIRS = frozenset({"tape", "outcomes", "_before_compact"})
ML_MODEL_REL = Path("state/fund/hl_shadow/xs_ml_net.joblib")


def is_secret_path(rel_posix: str) -> bool:
    low = rel_posix.lower()
    return any(pat in low for pat in SECRET_PATTERNS)


def collect_files(root: Path, include_ml_model: bool = False) -> Tuple[List[Tuple[Path, str, int]], List[str]]:
    """Collect (abs_path, archive_rel_posix, size_bytes) and any blocked secret hits."""
    root = Path(root)
    hl_dir = root / "data" / "hl"
    entries: List[Tuple[Path, str, int]] = []
    secret_hits: List[str] = []

    if hl_dir.is_dir():
        for p in sorted(hl_dir.rglob("*")):
            if not p.is_file():
                continue
            rel_in_hl = p.relative_to(hl_dir).as_posix()
            top = rel_in_hl.split("/", 1)[0]
            if top in EXCLUDED_TOP_DIRS:
                continue
            rel_repo = f"data/hl/{rel_in_hl}"
            if is_secret_path(rel_repo):
                secret_hits.append(rel_repo)
                continue
            entries.append((p, rel_repo, p.stat().st_size))

    if include_ml_model:
        ml = root / ML_MODEL_REL
        if ml.is_file():
            rel_repo = ML_MODEL_REL.as_posix()
            if is_secret_path(rel_repo):
                secret_hits.append(rel_repo)
            else:
                entries.append((ml, rel_repo, ml.stat().st_size))

    return entries, secret_hits


def build_snapshot(
    root: Path,
    out_path: Path,
    include_ml_model: bool = False,
    apply: bool = False,
) -> Dict[str, Any]:
    """Dry-run or create the compressed `.tar.gz` snapshot + `.sha256` and `.manifest.json`."""
    entries, secret_hits = collect_files(root, include_ml_model=include_ml_model)
    if secret_hits:
        raise RuntimeError(f"Refusing to package snapshot: {len(secret_hits)} secret pattern hit(s): {secret_hits[:5]}")

    total_bytes = sum(sz for _, _, sz in entries)
    summary: Dict[str, Any] = {
        "created_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "apply": bool(apply),
        "include_ml_model": bool(include_ml_model),
        "file_count": len(entries),
        "uncompressed_bytes": total_bytes,
        "uncompressed_mb": round(total_bytes / (1024 * 1024), 2),
        "secret_hits": 0,
        "excluded_dirs": sorted(EXCLUDED_TOP_DIRS),
        "output": str(out_path),
    }

    if not apply:
        return summary

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".part")
    with tarfile.open(tmp_path, "w:gz", compresslevel=6) as tf:
        for abs_p, arc_rel, _ in entries:
            tf.add(abs_p, arcname=arc_rel, recursive=False)
    tmp_path.replace(out_path)

    h = hashlib.sha256()
    with open(out_path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    digest = h.hexdigest()
    comp_bytes = out_path.stat().st_size

    sha_file = Path(str(out_path) + ".sha256")
    sha_file.write_text(f"{digest}  {out_path.name}\n", encoding="utf-8")

    summary.update({
        "compressed_bytes": comp_bytes,
        "compressed_mb": round(comp_bytes / (1024 * 1024), 2),
        "sha256": digest,
        "sha256_file": str(sha_file),
    })
    manifest_file = Path(str(out_path) + ".manifest.json")
    manifest_file.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    summary["manifest_file"] = str(manifest_file)
    return summary


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Package read-only data/hl history snapshot (dry-run by default).")
    ap.add_argument("--root", default=".", help="Repository root")
    ap.add_argument("--out", default="", help="Output .tar.gz path (default: reports/hl_history_snapshot_<YYYYMMDD>.tar.gz)")
    ap.add_argument("--include-ml-model", action="store_true", help="Include frozen state/fund/hl_shadow/xs_ml_net.joblib (0.24 MB)")
    ap.add_argument("--apply", action="store_true", help="Actually write the archive (omit for dry-run)")
    a = ap.parse_args(argv)
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    out = Path(a.out) if a.out else Path(a.root) / "reports" / f"hl_history_snapshot_{day}.tar.gz"
    res = build_snapshot(Path(a.root), out, include_ml_model=a.include_ml_model, apply=a.apply)
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
