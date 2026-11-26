"""Tests for zero-copy DuckDB SQL catalog and manifest builder (apex/data_catalog.py)."""
from __future__ import annotations

import gzip
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from apex import data_catalog as DC


def _write_parquet(path: Path, rows: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table(rows), path)


def _write_csv_gz(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write(text)


def test_sanitize_view_name_blocks_sql_injection_and_normalizes():
    assert DC.sanitize_view_name("hl/tape/trades") == "hl_tape_trades"
    assert DC.sanitize_view_name("2026-funding") == "ds_2026_funding"
    safe = DC.sanitize_view_name("bad'; DROP TABLE x; --")
    assert safe.isidentifier() and ";" not in safe and "'" not in safe


def test_build_catalog_registers_parquet_hive_and_csv_gz_views_without_mutating_raw(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    data_root = tmp_path / "data"
    # 1. Flat Parquet dataset
    _write_parquet(data_root / "funding" / "BTC.parquet", {"coin": ["BTC", "BTC"], "rate": [0.0001, 0.0002]})
    _write_parquet(data_root / "funding" / "ETH.parquet", {"coin": ["ETH"], "rate": [0.00015]})

    # 2. Hive-partitioned Parquet dataset
    _write_parquet(data_root / "lake" / "venue=hl" / "date=2026-11-26" / "part0.parquet", {"px": [60000.0, 60100.0]})
    _write_parquet(data_root / "lake" / "venue=bn" / "date=2026-11-26" / "part0.parquet", {"px": [60005.0]})

    # 3. Hourly Hyperliquid CSV-gz tape
    _write_csv_gz(data_root / "hl" / "tape" / "trades" / "2026-11-25" / "00.csv.gz", "ts,coin,px\n1,HYPE,60.5\n")
    _write_csv_gz(data_root / "hl" / "tape" / "trades" / "2026-11-26" / "01.csv.gz", "ts,coin,px\n2,HYPE,61.0\n")

    # 4. Ignored backup directory
    _write_parquet(data_root / "_before_compact" / "old.parquet", {"x": [1]})

    db_path = tmp_path / "state" / "catalog.duckdb"
    manifest_path = tmp_path / "state" / "manifest.json"
    rep = DC.build_catalog(data_root, db_path, manifest_path=manifest_path, hash_files=True)

    assert rep["views_skipped"] == []
    assert set(rep["views_created"]) == {"funding", "lake", "hl_tape_trades_csv"}
    assert rep["total_files"] == 6

    saved = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert all(len(d["dataset_sha256"]) == 64 for d in saved["datasets"])

    # Query the DuckDB views directly to prove zero-copy analytical SQL works cleanly.
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        assert con.execute("SELECT COUNT(*) FROM funding").fetchone()[0] == 3
        venues = sorted(r[0] for r in con.execute("SELECT DISTINCT venue FROM lake").fetchall())
        assert venues == ["bn", "hl"]
        assert con.execute("SELECT COUNT(*) FROM hl_tape_trades_csv").fetchone()[0] == 2
        assert con.execute("SELECT COUNT(*) FROM _catalog_datasets").fetchone()[0] == 3
    finally:
        con.close()


def test_build_manifest_is_deterministic_on_unchanged_files(tmp_path):
    data_root = tmp_path / "data"
    _write_parquet(data_root / "xyz" / "NVDA.parquet", {"mid": [140.0, 141.5]})
    m1 = DC.build_manifest(data_root, hash_files=True)
    m2 = DC.build_manifest(data_root, hash_files=True)
    assert m1["datasets"][0]["dataset_sha256"] == m2["datasets"][0]["dataset_sha256"]


def test_build_manifest_hashes_only_exact_dataset_files(tmp_path):
    data_root = tmp_path / "data"
    _write_parquet(data_root / "lake" / "date=2026-11-26" / "part0.parquet", {"px": [1.0]})
    h_before = DC.build_manifest(data_root, hash_files=True)["datasets"][0]["dataset_sha256"]

    # Adding a backup dir inside the dataset tree must not alter its hash or file count.
    _write_parquet(data_root / "lake" / "_before_compact" / "stale.parquet", {"px": [999.0]})
    m_after = DC.build_manifest(data_root, hash_files=True)
    assert m_after["dataset_count"] == 1
    assert m_after["datasets"][0]["file_count"] == 1
    assert m_after["datasets"][0]["dataset_sha256"] == h_before
