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
import os
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False

_IDENT_RE = re.compile(r"[^a-z0-9_]+")
_VALID_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SAFE_COL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_FORBIDDEN_STATE_PARTS = frozenset({"mainnet", "testnet", ".git"})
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


def _main_checkout_of(root: Path) -> Optional[Path]:
    """Resolve the main repository root when ``root`` is a git worktree."""
    marker = root / ".git"
    try:
        if marker.is_file():
            text = marker.read_text(encoding="utf-8", errors="replace").strip()
            if text.startswith("gitdir:"):
                gitdir = Path(text.split(":", 1)[1].strip())
                if gitdir.parent.name == "worktrees":
                    return gitdir.parent.parent.parent
    except OSError:
        return None
    return None


def _discover_dir(explicit: Optional[Path | str], env_name: str, leaf: str, *, forbid_sensitive: bool = False) -> Optional[Path]:
    if explicit is not None:
        p = Path(explicit)
        if forbid_sensitive and any(part.lower() in _FORBIDDEN_STATE_PARTS for part in p.parts):
            return None
        try:
            return p if p.is_dir() and not p.is_symlink() else None
        except OSError:
            return None
    candidates: List[Path] = []
    env = os.environ.get(env_name)
    if env:
        candidates.append(Path(env))
    repo_root = Path(__file__).resolve().parent.parent
    candidates.append(repo_root / leaf)
    main = _main_checkout_of(repo_root)
    if main is not None:
        candidates.append(main / leaf)
    for cand in candidates:
        if forbid_sensitive and any(part.lower() in _FORBIDDEN_STATE_PARTS for part in cand.parts):
            continue
        try:
            if cand.is_dir() and not cand.is_symlink():
                return cand
        except OSError:
            continue
    return None


def discover_local_data_dir(explicit: Optional[Path | str] = None) -> Optional[Path]:
    """Locate APEX's read-only local ``data/`` lake (supports git worktrees, never mutates)."""
    return _discover_dir(explicit, "APEX_DATA_DIR", "data", forbid_sensitive=False)


def discover_local_state_dir(explicit: Optional[Path | str] = None) -> Optional[Path]:
    """Locate APEX's read-only local ``state/`` directory (refuses mainnet/testnet/.git)."""
    return _discover_dir(explicit, "APEX_STATE_DIR", "state", forbid_sensitive=True)


def _quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _detect_time_column(schema_rows: Sequence[Tuple[Any, ...]]) -> Optional[str]:
    preferred = ("timestamp", "time", "ts", "open_time", "close_time", "t", "__index_level_0__", "0")
    cols = {str(r[0]): str(r[1]).upper() for r in schema_rows}
    for name in preferred:
        if name in cols and ("TIMESTAMP" in cols[name] or "DATE" in cols[name] or name in ("timestamp", "time", "ts", "open_time")):
            return name
    for name, kind in cols.items():
        if "TIMESTAMP" in kind or "DATE" in kind:
            return name
    return None


def query_parquet_duckdb(
    parquet_path: Path | str,
    *,
    columns: Optional[Sequence[str]] = None,
    start_utc: Optional[str] = None,
    end_utc: Optional[str] = None,
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    """Zero-copy read-only DuckDB query over one Parquet file with optional UTC time bounds.

    Never writes to disk or mutates the Parquet file. Falls back gracefully if ``duckdb``
    is unavailable or the file does not exist.
    """
    fp = Path(parquet_path)
    try:
        if fp.is_symlink() or not fp.is_file():
            return {"status": "ABSENT", "engine": "duckdb_zero_copy", "row_count": 0, "columns": [], "rows": []}
    except OSError:
        return {"status": "ABSENT", "engine": "duckdb_zero_copy", "row_count": 0, "columns": [], "rows": []}

    try:
        import duckdb
    except Exception:  # noqa: BLE001
        return {"status": "DUCKDB_UNAVAILABLE", "engine": "none", "row_count": 0, "columns": [], "rows": []}

    posix_path = fp.resolve().as_posix()
    con = duckdb.connect(":memory:")
    try:
        con.execute("SET TimeZone = 'UTC'")
        schema = con.execute("DESCRIBE SELECT * FROM read_parquet(?)", [posix_path]).fetchall()
        avail = [str(r[0]) for r in schema]
        time_col = _detect_time_column(schema)

        if columns is not None:
            selected: List[str] = []
            for c in columns:
                if c not in avail:
                    return {
                        "status": "MISSING_COLUMN",
                        "engine": "duckdb_zero_copy",
                        "row_count": 0,
                        "columns": avail,
                        "rows": [],
                    }
                selected.append(c)
        else:
            selected = list(avail)

        select_cols = list(selected)
        if time_col is not None and time_col not in select_cols:
            select_cols = [time_col, *select_cols]

        proj = ", ".join(_quote_ident(c) for c in select_cols)
        predicates: List[str] = []
        params: List[Any] = [posix_path]
        if time_col is not None:
            tident = _quote_ident(time_col)
            predicates.append(f"{tident} IS NOT NULL")
            if start_utc is not None:
                predicates.append(f"CAST({tident} AS TIMESTAMP) >= CAST(? AS TIMESTAMP)")
                params.append(str(start_utc))
            if end_utc is not None:
                predicates.append(f"CAST({tident} AS TIMESTAMP) <= CAST(? AS TIMESTAMP)")
                params.append(str(end_utc))

        where_sql = (" WHERE " + " AND ".join(predicates)) if predicates else ""
        order_sql = f" ORDER BY {_quote_ident(time_col)} ASC" if time_col is not None else ""
        limit_sql = ""
        if limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
                raise ValueError("limit must be a positive int")
            limit_sql = f" LIMIT {limit}"

        sql = f"SELECT {proj} FROM read_parquet(?){where_sql}{order_sql}{limit_sql}"
        raw_rows = con.execute(sql, params).fetchall()
        rows = [dict(zip(select_cols, row)) for row in raw_rows]
        return {
            "status": "OK",
            "engine": "duckdb_zero_copy",
            "time_column": time_col,
            "row_count": len(rows),
            "columns": select_cols,
            "rows": rows,
        }
    finally:
        con.close()


def mine_depth_and_m1_duckdb(
    data_dir: Optional[Path | str],
    coin: str,
    *,
    m1_start_utc: str = "2024-01-01 00:00:00",
    end_utc: str = "2026-08-31 23:59:59",
    max_m1_rows: int = 250_000,
) -> Dict[str, Any]:
    """Zero-copy DuckDB mining over ``data/depth/{COIN}USDT.parquet`` and ``data/m1/{COIN}.parquet``.

    Enforces ``<= end_utc`` so sealed holdout bars (>= 2026-09-01) are never read.
    Returns ``available=False`` cleanly when local data or DuckDB is absent (CI offline fallback).
    """
    coin_clean = re.sub(r"[^A-Za-z0-9]", "", str(coin).upper())
    if not coin_clean:
        raise ValueError("coin must be a non-empty alphanumeric symbol")
    if isinstance(max_m1_rows, bool) or not isinstance(max_m1_rows, int) or max_m1_rows <= 0:
        raise ValueError("max_m1_rows must be a positive int")

    base = discover_local_data_dir(data_dir)
    if base is None:
        return {"available": False, "coin": coin_clean, "engine": "offline_fallback", "reason": "data_dir_absent"}

    depth_path = base / "depth" / f"{coin_clean}USDT.parquet"
    m1_path = base / "m1" / f"{coin_clean}.parquet"
    has_depth = depth_path.is_file() and not depth_path.is_symlink()
    has_m1 = m1_path.is_file() and not m1_path.is_symlink()
    if not has_depth and not has_m1:
        return {"available": False, "coin": coin_clean, "engine": "offline_fallback", "reason": "depth_and_m1_absent"}

    try:
        import duckdb
    except Exception:  # noqa: BLE001
        return {"available": False, "coin": coin_clean, "engine": "duckdb_unavailable", "reason": "duckdb_not_installed"}

    result: Dict[str, Any] = {
        "available": True,
        "coin": coin_clean,
        "engine": "duckdb_zero_copy",
        "has_depth": has_depth,
        "has_m1": has_m1,
        "cutoff_end_utc": str(end_utc),
        "depth_summary": None,
        "depth_rows": [],
        "m1_summary": None,
        "m1_reset_profile": None,
        "m1_bars": [],
        "m5_bars": [],
    }
    con = duckdb.connect(":memory:")
    try:
        con.execute("SET TimeZone = 'UTC'")
        if has_depth:
            dp = depth_path.resolve().as_posix()
            d_schema = con.execute("DESCRIBE SELECT * FROM read_parquet(?)", [dp]).fetchall()
            dt_col = _detect_time_column(d_schema)
            d_cols = {str(r[0]) for r in d_schema}
            if dt_col is not None and {"depth1", "depth5", "skew5"} <= d_cols:
                t_id = _quote_ident(dt_col)
                agg = con.execute(
                    f"""
                    SELECT
                        COUNT(*)::BIGINT,
                        AVG(depth1)::DOUBLE,
                        AVG(depth5)::DOUBLE,
                        AVG(skew5)::DOUBLE,
                        STDDEV_SAMP(skew5)::DOUBLE,
                        MIN(skew5)::DOUBLE,
                        MAX(skew5)::DOUBLE
                    FROM read_parquet(?)
                    WHERE {t_id} IS NOT NULL
                      AND CAST({t_id} AS TIMESTAMP) >= CAST('2020-01-01 00:00:00' AS TIMESTAMP)
                      AND CAST({t_id} AS TIMESTAMP) <= CAST(? AS TIMESTAMP)
                    """,
                    [dp, str(end_utc)],
                ).fetchone()
                d_rows = con.execute(
                    f"""
                    SELECT
                        CAST({t_id} AS TIMESTAMP) AS ts,
                        depth1::DOUBLE,
                        depth5::DOUBLE,
                        skew5::DOUBLE
                    FROM read_parquet(?)
                    WHERE {t_id} IS NOT NULL
                      AND CAST({t_id} AS TIMESTAMP) >= CAST('2020-01-01 00:00:00' AS TIMESTAMP)
                      AND CAST({t_id} AS TIMESTAMP) <= CAST(? AS TIMESTAMP)
                    ORDER BY ts ASC
                    """,
                    [dp, str(end_utc)],
                ).fetchall()
                result["depth_summary"] = {
                    "row_count": int(agg[0] or 0),
                    "mean_depth1_usd": agg[1],
                    "mean_depth5_usd": agg[2],
                    "mean_skew5": agg[3],
                    "std_skew5": agg[4],
                    "min_skew5": agg[5],
                    "max_skew5": agg[6],
                }
                result["depth_rows"] = [
                    {"ts": r[0], "depth1": r[1], "depth5": r[2], "skew5": r[3]} for r in d_rows
                ]

        if has_m1:
            mp = m1_path.resolve().as_posix()
            m_schema = con.execute("DESCRIBE SELECT * FROM read_parquet(?)", [mp]).fetchall()
            mt_col = _detect_time_column(m_schema)
            m_cols = {str(r[0]) for r in m_schema}
            if mt_col is not None and {"open", "high", "low", "close", "qvol", "tbq"} <= m_cols:
                t_id = _quote_ident(mt_col)
                m_agg = con.execute(
                    f"""
                    SELECT
                        COUNT(*)::BIGINT,
                        MIN(CAST({t_id} AS TIMESTAMP)),
                        MAX(CAST({t_id} AS TIMESTAMP)),
                        AVG(qvol)::DOUBLE,
                        AVG(CASE WHEN qvol > 0 THEN (2.0 * tbq - qvol) / qvol ELSE NULL END)::DOUBLE
                    FROM read_parquet(?)
                    WHERE {t_id} IS NOT NULL
                      AND CAST({t_id} AS TIMESTAMP) >= CAST(? AS TIMESTAMP)
                      AND CAST({t_id} AS TIMESTAMP) <= CAST(? AS TIMESTAMP)
                    """,
                    [mp, str(m1_start_utc), str(end_utc)],
                ).fetchone()
                result["m1_summary"] = {
                    "row_count": int(m_agg[0] or 0),
                    "min_ts_utc": m_agg[1].isoformat() if m_agg[1] is not None else None,
                    "max_ts_utc": m_agg[2].isoformat() if m_agg[2] is not None else None,
                    "mean_qvol_usd": m_agg[3],
                    "mean_taker_imbalance": m_agg[4],
                }
                # Funding reset hours (00:00, 08:00, 16:00 UTC) vs mid-cycle control (04:00, 12:00, 20:00 UTC)
                reset_rows = con.execute(
                    f"""
                    WITH base AS (
                        SELECT
                            EXTRACT(HOUR FROM CAST({t_id} AS TIMESTAMP)) * 60
                              + EXTRACT(MINUTE FROM CAST({t_id} AS TIMESTAMP)) AS mod_min,
                            qvol::DOUBLE AS qvol,
                            tbq::DOUBLE AS tbq,
                            ABS(LN(NULLIF(close::DOUBLE, 0) / NULLIF(open::DOUBLE, 0))) AS abs_ret
                        FROM read_parquet(?)
                        WHERE {t_id} IS NOT NULL
                          AND CAST({t_id} AS TIMESTAMP) >= CAST(? AS TIMESTAMP)
                          AND CAST({t_id} AS TIMESTAMP) <= CAST(? AS TIMESTAMP)
                    )
                    SELECT
                        CASE
                            WHEN mod_min IN (0, 480, 960) THEN 'reset_0m'
                            WHEN mod_min IN (1439, 479, 959) THEN 'reset_minus1m'
                            WHEN mod_min IN (1, 481, 961) THEN 'reset_plus1m'
                            WHEN mod_min IN (240, 720, 1200) THEN 'control_0m'
                            ELSE 'baseline'
                        END AS bucket,
                        COUNT(*)::BIGINT AS n_bars,
                        MEDIAN(qvol)::DOUBLE AS median_qvol,
                        AVG(abs_ret)::DOUBLE AS mean_abs_ret,
                        AVG(CASE WHEN qvol > 0 THEN (2.0 * tbq - qvol) / qvol ELSE NULL END)::DOUBLE AS mean_imb
                    FROM base
                    GROUP BY 1
                    """,
                    [mp, str(m1_start_utc), str(end_utc)],
                ).fetchall()
                result["m1_reset_profile"] = {
                    str(r[0]): {
                        "n_bars": int(r[1] or 0),
                        "median_qvol": r[2],
                        "mean_abs_ret": r[3],
                        "mean_imb": r[4],
                    }
                    for r in reset_rows
                }
                # Bounded ordered 1m slice for causal signal evaluation + backtest
                m1_raw = con.execute(
                    f"""
                    SELECT
                        CAST({t_id} AS TIMESTAMP) AS ts,
                        open::DOUBLE,
                        high::DOUBLE,
                        low::DOUBLE,
                        close::DOUBLE,
                        qvol::DOUBLE,
                        tbq::DOUBLE
                    FROM read_parquet(?)
                    WHERE {t_id} IS NOT NULL
                      AND CAST({t_id} AS TIMESTAMP) >= CAST(? AS TIMESTAMP)
                      AND CAST({t_id} AS TIMESTAMP) <= CAST(? AS TIMESTAMP)
                    ORDER BY ts ASC
                    LIMIT {max_m1_rows}
                    """,
                    [mp, str(m1_start_utc), str(end_utc)],
                ).fetchall()
                result["m1_bars"] = [
                    {
                        "ts": r[0], "open": r[1], "high": r[2], "low": r[3],
                        "close": r[4], "qvol": r[5], "tbq": r[6],
                    }
                    for r in m1_raw
                ]
                # Direct 5-minute DuckDB zero-copy aggregation (causally bucketed by bar-open floor)
                m5_raw = con.execute(
                    f"""
                    WITH bounded AS (
                        SELECT
                            CAST({t_id} AS TIMESTAMP) AS ts,
                            time_bucket(INTERVAL '5 minutes', CAST({t_id} AS TIMESTAMP)) AS b5,
                            open::DOUBLE AS o,
                            high::DOUBLE AS h,
                            low::DOUBLE AS l,
                            close::DOUBLE AS c,
                            qvol::DOUBLE AS qv,
                            tbq::DOUBLE AS tb
                        FROM read_parquet(?)
                        WHERE {t_id} IS NOT NULL
                          AND CAST({t_id} AS TIMESTAMP) >= CAST(? AS TIMESTAMP)
                          AND CAST({t_id} AS TIMESTAMP) <= CAST(? AS TIMESTAMP)
                        ORDER BY ts ASC
                        LIMIT {max_m1_rows}
                    )
                    SELECT
                        b5 AS ts,
                        ARG_MIN(o, ts)::DOUBLE AS open,
                        MAX(h)::DOUBLE AS high,
                        MIN(l)::DOUBLE AS low,
                        ARG_MAX(c, ts)::DOUBLE AS close,
                        SUM(qv)::DOUBLE AS qvol,
                        SUM(tb)::DOUBLE AS tbq
                    FROM bounded
                    GROUP BY b5
                    ORDER BY b5 ASC
                    """,
                    [mp, str(m1_start_utc), str(end_utc)],
                ).fetchall()
                result["m5_bars"] = [
                    {
                        "ts": r[0], "open": r[1], "high": r[2], "low": r[3],
                        "close": r[4], "qvol": r[5], "tbq": r[6],
                    }
                    for r in m5_raw
                ]
    finally:
        con.close()
    return result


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
