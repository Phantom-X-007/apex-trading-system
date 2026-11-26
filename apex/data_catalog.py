"""Zero-copy DuckDB SQL catalog and SHA-256 manifest builder over APEX's file-based data lake.

Discovers Parquet datasets (e.g. `data/funding/*.parquet`, `data/xyz/*.parquet`, Hive-partitioned trees)
and Hyperliquid hourly tape streams (`data/hl/tape/<kind>/<YYYY-MM-DD>/<HH>.(parquet|csv.gz)`) and registers
them as zero-copy DuckDB views inside a single catalog file (default `state/catalog.duckdb`) without mutating
any raw data file.

Usage:
    python -m apex.data_catalog --root data --db state/catalog.duckdb
    python -m apex.data_catalog --root data --db state/catalog.duckdb --manifest state/catalog_manifest.json --hash-files
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

_IDENT_RE = re.compile(r"[^a-z0-9_]+")
_VALID_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HASH_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class DatasetSpec:
    name: str
    fmt: str                     # "parquet" | "csv_gz"
    glob_pattern: str            # POSIX glob passed to DuckDB read_parquet / read_csv_auto
    file_count: int
    total_bytes: int
    hive_partitioning: bool = False
    sample_files: Tuple[str, ...] = ()


def sanitize_view_name(raw: str) -> str:
    """Convert a relative directory path into a strict safe SQL identifier (`^[a-z][a-z0-9_]{0,63}$`)."""
    s = _IDENT_RE.sub("_", raw.lower().replace("\\", "/").strip("/")).strip("_")
    if not s:
        s = "dataset"
    if not s[0].isalpha():
        s = "ds_" + s
    s = s[:64]
    if not _VALID_IDENT_RE.fullmatch(s):
        raise ValueError(f"cannot sanitize view name from {raw!r}")
    return s


def _sql_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(_HASH_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def _discover_with_files(root: Path) -> List[Tuple[DatasetSpec, List[Path]]]:
    """Scan `root` for Parquet and hourly CSV-gz tape datasets, returning `(DatasetSpec, matched_files)`."""
    base = Path(root).resolve()
    if not base.is_dir():
        return []

    by_group: Dict[Tuple[str, str, bool], List[Path]] = {}
    for p in sorted(base.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(base)
        parts = rel.parts
        # Skip hidden / temporary / backup directories (e.g. _before_compact)
        if any(part.startswith((".", "_")) for part in parts[:-1]):
            continue
        name_low = p.name.lower()
        if name_low.endswith(".parquet"):
            fmt = "parquet"
        elif name_low.endswith(".csv.gz"):
            fmt = "csv_gz"
        else:
            continue

        parent_parts = parts[:-1]
        # Collapse Hive partitions (key=value) or YYYY-MM-DD day folders into their logical parent dataset.
        hive = any("=" in seg for seg in parent_parts)
        logical: List[str] = []
        for seg in parent_parts:
            if "=" in seg or _DATE_DIR_RE.fullmatch(seg):
                break
            logical.append(seg)
        group_key = "/".join(logical) if logical else "root"
        by_group.setdefault((group_key, fmt, hive), []).append(p)

    out: List[Tuple[DatasetSpec, List[Path]]] = []
    used_names: Dict[str, int] = {}
    for (group_key, fmt, hive), files in sorted(by_group.items()):
        suffix = "" if fmt == "parquet" else "_csv"
        base_name = sanitize_view_name(f"{group_key}{suffix}")
        idx = used_names.get(base_name, 0)
        used_names[base_name] = idx + 1
        view_name = base_name if idx == 0 else sanitize_view_name(f"{base_name}_{idx}")

        rel_dir = base if group_key == "root" else (base / group_key)
        ext = "*.parquet" if fmt == "parquet" else "*.csv.gz"
        # Use recursive glob when files sit in nested date/Hive partitions; flat glob otherwise.
        nested = any(f.parent != rel_dir for f in files)
        glob_path = (rel_dir / "**" / ext) if nested else (rel_dir / ext)
        total_bytes = sum(f.stat().st_size for f in files)
        spec = DatasetSpec(
            name=view_name,
            fmt=fmt,
            glob_pattern=glob_path.as_posix(),
            file_count=len(files),
            total_bytes=total_bytes,
            hive_partitioning=hive,
            sample_files=tuple(f.relative_to(base).as_posix() for f in files[:3]),
        )
        out.append((spec, files))
    return out


def discover_datasets(root: Path) -> List[DatasetSpec]:
    """Scan `root` for Parquet and hourly CSV-gz tape datasets, returning deterministic DatasetSpecs."""
    return [spec for spec, _ in _discover_with_files(root)]


def build_manifest(root: Path, *, hash_files: bool = False) -> dict:
    """Build an immutable JSON-serializable catalog manifest over `root`."""
    base = Path(root).resolve()
    discovered = _discover_with_files(base)
    entries: List[dict] = []
    for ds, files in discovered:
        row = asdict(ds)
        if hash_files:
            h = hashlib.sha256()
            for fp in files:
                h.update(fp.relative_to(base).as_posix().encode("utf-8"))
                h.update(b":")
                h.update(_sha256_file(fp).encode("ascii"))
                h.update(b"\n")
            row["dataset_sha256"] = h.hexdigest()
        entries.append(row)
    return {
        "schema": "apex.data_catalog.manifest.v1",
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "root": base.as_posix(),
        "dataset_count": len(entries),
        "total_files": sum(e["file_count"] for e in entries),
        "total_bytes": sum(e["total_bytes"] for e in entries),
        "datasets": entries,
    }


def build_catalog(
    root: Path,
    db_path: Path,
    *,
    manifest_path: Optional[Path] = None,
    hash_files: bool = False,
) -> dict:
    """Create or refresh DuckDB zero-copy views in `db_path` for every discovered dataset under `root`."""
    import duckdb

    manifest = build_manifest(root, hash_files=hash_files)
    db_file = Path(db_path)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(db_file))
    created: List[str] = []
    skipped: List[Dict[str, str]] = []
    try:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS _catalog_datasets (
                name VARCHAR PRIMARY KEY,
                fmt VARCHAR,
                glob_pattern VARCHAR,
                file_count BIGINT,
                total_bytes BIGINT,
                hive_partitioning BOOLEAN,
                updated_utc VARCHAR
            )
            """
        )
        con.execute("DELETE FROM _catalog_datasets")
        for ds in manifest["datasets"]:
            name = ds["name"]
            if not _VALID_IDENT_RE.fullmatch(name):
                skipped.append({"name": name, "reason": "invalid identifier"})
                continue
            glob_sql = _sql_quote(ds["glob_pattern"])
            if ds["fmt"] == "parquet":
                hive_flag = "true" if ds["hive_partitioning"] else "false"
                view_sql = (
                    f"CREATE OR REPLACE VIEW {name} AS "
                    f"SELECT * FROM read_parquet({glob_sql}, union_by_name=true, hive_partitioning={hive_flag}, filename=true)"
                )
            else:
                view_sql = (
                    f"CREATE OR REPLACE VIEW {name} AS "
                    f"SELECT * FROM read_csv_auto({glob_sql}, union_by_name=true, filename=true)"
                )
            try:
                con.execute(view_sql)
                con.execute(
                    "INSERT INTO _catalog_datasets VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [
                        name,
                        ds["fmt"],
                        ds["glob_pattern"],
                        int(ds["file_count"]),
                        int(ds["total_bytes"]),
                        bool(ds["hive_partitioning"]),
                        manifest["generated_utc"],
                    ],
                )
                created.append(name)
            except Exception as exc:
                skipped.append({"name": name, "reason": f"{type(exc).__name__}: {str(exc)[:160]}"})
    finally:
        con.close()

    manifest["db_path"] = db_file.as_posix()
    manifest["views_created"] = created
    manifest["views_skipped"] = skipped
    if manifest_path is not None:
        mp = Path(manifest_path)
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Build zero-copy DuckDB SQL catalog over APEX Parquet/tape datasets.")
    ap.add_argument("--root", default="data", help="Root data folder to scan (default: data)")
    ap.add_argument("--db", default="state/catalog.duckdb", help="Output DuckDB catalog path")
    ap.add_argument("--manifest", default="", help="Optional JSON manifest output path")
    ap.add_argument("--hash-files", action="store_true", help="Compute deterministic SHA-256 digests per dataset")
    args = ap.parse_args(argv)
    rep = build_catalog(
        Path(args.root),
        Path(args.db),
        manifest_path=Path(args.manifest) if args.manifest else None,
        hash_files=args.hash_files,
    )
    print(
        f"catalog OK: {len(rep['views_created'])} view(s), {rep['total_files']} file(s), "
        f"{rep['total_bytes'] / (1024 * 1024):.1f} MiB -> {rep['db_path']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
