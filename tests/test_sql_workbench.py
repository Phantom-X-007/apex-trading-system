"""Tests for the zero-trust read-only DuckDB SQL research workbench (apex/sql_workbench.py).

Firewall, preset, sanitisation and manifest tests are pure Python and always run (DuckDB is not in the Linux
CI lock file). Only tests that execute SQL against DuckDB call ``pytest.importorskip("duckdb")``.
"""
from __future__ import annotations

import ast
import json
import math
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from apex import sql_workbench as W

ROOT = Path(__file__).resolve().parents[1]
ADDR_HEX = "ab12" * 10  # 40 hex chars
SECRET_HEX = "cd34" * 16  # 64 hex chars (built at runtime so no literal key sits in source)


# ---------------------------------------------------------------------------------------------- module contract


def test_module_constants_and_lazy_duckdb_import():
    assert W.PAPER_SHADOW_ONLY is True
    assert W.LIVE_ORDER_CAPABLE is False
    assert W.SCHEMA == "apex.sql_workbench.v1"
    tree = ast.parse((ROOT / "apex" / "sql_workbench.py").read_text(encoding="utf-8"))
    top_imports = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_imports.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_imports.add(node.module)
    assert "duckdb" not in top_imports
    assert not any(m.startswith("apex.live") for m in top_imports)
    src = (ROOT / "apex" / "sql_workbench.py").read_text(encoding="utf-8")
    assert "apex.live" not in src.replace('"apex.live"', "")
    for net in ("import socket", "import requests", "import urllib", "import http"):
        assert net not in src


# ---------------------------------------------------------------------------------------------- firewall: blocks


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE funding",
        "INSERT INTO funding VALUES (1)",
        "UPDATE funding SET rate = 0",
        "DELETE FROM funding",
        "ATTACH 'evil.db' AS e",
        "COPY funding TO 'out.csv'",
        "PRAGMA database_list",
        "INSTALL httpfs",
        "LOAD httpfs",
        "SET enable_external_access = true",
        "CREATE TABLE x AS SELECT 1",
        "ALTER VIEW funding RENAME TO x",
        "EXPORT DATABASE 'dir'",
        "CALL pragma_version()",
        "BEGIN TRANSACTION",
        "CHECKPOINT",
        "DESCRIBE funding",
        "SHOW TABLES",
        "SELECT 1 FROM funding WHERE 1 = (SELECT 1 FROM (DELETE FROM funding))",
        "WITH x AS (SELECT 1) INSERT INTO t SELECT * FROM x",
        "WITH x AS (UPDATE t SET a = 1 RETURNING *) SELECT * FROM x",
        "select 1 union select 2 from funding where exists (drop table x)",
    ],
)
def test_blocks_dml_ddl_and_admin_statements(sql):
    with pytest.raises(W.SqlSandboxError):
        W.validate_readonly_sql(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_parquet('/etc/passwd')",
        "SELECT * FROM READ_CSV('C:/Users/x/secret.csv')",
        "SELECT * FROM read_csv_auto('x.csv')",
        "SELECT * FROM read_text('/etc/shadow')",
        "SELECT * FROM read_blob('id_rsa')",
        "SELECT * FROM read_json_auto('a.json')",
        "SELECT * FROM glob('*')",
        "SELECT getenv('HOME')",
        "SELECT current_setting('home_directory')",
        "SELECT * FROM duckdb_secrets()",
        "SELECT * FROM duckdb_settings()",
        "SELECT * FROM duckdb_extensions()",
        "SELECT * FROM duckdb_databases()",
        "SELECT * FROM duckdb_views()",
        "SELECT * FROM parquet_metadata('x.parquet')",
        "SELECT * FROM sqlite_scan('x.db', 't')",
        "SELECT * FROM postgres_scan('dsn', 'public', 't')",
        "SELECT * FROM iceberg_scan('s3://b/t')",
        "SELECT * FROM delta_scan('s3://b/t')",
        "SELECT http_get('example')",
        "SELECT * FROM query('SELECT 42')",
        "SELECT * FROM query_table('funding')",
        'SELECT * FROM "read_parquet"(\'x.parquet\')',
        "SELECT * FROM main.read_text('x')",
        "SELECT * FROM '/etc/passwd'",
        "SELECT * FROM 'data/funding/BTC.parquet'",
        "SELECT * FROM funding, 'C:/secrets.csv'",
        "SELECT * FROM funding JOIN 'other.csv' USING (coin)",
        'SELECT * FROM "secret.csv"',
        'SELECT * FROM "C:\\\\x"',
    ],
)
def test_blocks_file_system_and_external_functions(sql):
    with pytest.raises(W.SqlSandboxError):
        W.validate_readonly_sql(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; DROP TABLE x",
        "SELECT 1;; ",
        "SELECT /* */ 1; DROP TABLE x",
        "SELECT 1 -- harmless\n; SELECT 2",
        "SELECT 1 /* /* nested */ */",
        "SELECT 1 /* unclosed",
        "SELECT 1 */",
        "SELECT 'unterminated",
        'SELECT "unterminated',
        "SELECT E'\\'; DROP TABLE x; --'",
        "SELECT $$x$$",
        "SELECT $1",
        "SELECT ?",
        "SELECT `x`",
        "SELECT 1\x00",
        "",
        "   -- only a comment",
        ";",
        "(SELECT 1)",
        "VALUES (1)",
        "FROM funding",
        "SELECT (1",
        "SELECT 1)",
    ],
)
def test_blocks_multi_statement_comment_and_lexer_obfuscation(sql):
    with pytest.raises(W.SqlSandboxError):
        W.validate_readonly_sql(sql)


def test_blocks_over_length_and_non_string():
    with pytest.raises(W.SqlSandboxError, match="max length"):
        W.validate_readonly_sql("SELECT " + "1 + " * 1200 + "1")
    with pytest.raises(W.SqlSandboxError, match="max length"):
        W.validate_readonly_sql("SELECT 1 " + " " * 40, max_sql_chars=20)
    with pytest.raises(W.SqlSandboxError):
        W.validate_readonly_sql(b"SELECT 1")  # type: ignore[arg-type]


def test_forbidden_words_inside_strings_and_comments_do_not_trigger():
    sql = "SELECT 'DROP TABLE x; read_parquet(/etc/passwd)' AS note -- DELETE everything\n FROM funding"
    clean = W.validate_readonly_sql(sql, allowed_views=["funding"])
    assert "DELETE" not in clean
    assert clean.startswith("SELECT 'DROP TABLE x;")
    assert W.validate_readonly_sql("SELECT 'it''s; fine' AS s") == "SELECT 'it''s; fine' AS s"


# ---------------------------------------------------------------------------------------------- firewall: allows


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "select coin, avg(rate) as r from funding group by coin order by r desc limit 10;",
        "WITH cte AS (SELECT coin, rate FROM funding) SELECT coin, max(rate) FROM cte GROUP BY coin",
        "WITH RECURSIVE a(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM a WHERE n < 3), b AS (SELECT * FROM a) SELECT * FROM b",
        "SELECT f.coin FROM funding f JOIN lake AS l ON f.coin = l.coin",
        "SELECT * FROM main.funding",
        "SELECT extract(year FROM ts) AS y, trim(' ' FROM coin) FROM funding",
        "SELECT * FROM (SELECT coin FROM funding) sub, lake",
        "SELECT * FROM range(5) r",
        "SELECT table_name FROM information_schema.tables WHERE table_type = 'VIEW'",
        "SELECT coin, rate, lag(rate) OVER (PARTITION BY coin ORDER BY ts) FROM funding QUALIFY rate > 0",
        "SELECT query FROM funding",  # column named `query` is fine; only query(...) is blocked
    ],
)
def test_allows_clean_select_and_with(sql):
    out = W.validate_readonly_sql(sql, allowed_views=["funding", "lake"])
    assert out and not out.endswith(";")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM secret_table",
        "SELECT * FROM _catalog_datasets",
        "SELECT * FROM information_schema.views",
        "SELECT * FROM other_db.main.funding",
        "SELECT * FROM funding JOIN hidden ON true",
        "SELECT * FROM funding, hidden",
        "SELECT array(SELECT 1 FROM hidden)",
        "SELECT * FROM generate_subscripts([1], 1)",
        "WITH cte AS (SELECT 1) SELECT * FROM cte, hidden",
    ],
)
def test_allowlist_rejects_unregistered_relations(sql):
    with pytest.raises(W.SqlSandboxError):
        W.validate_readonly_sql(sql, allowed_views=["funding"])


def test_cte_names_are_excluded_from_allowlist_but_unknown_tables_are_not():
    sql = "WITH hidden AS (SELECT * FROM funding) SELECT * FROM hidden"
    assert W.validate_readonly_sql(sql, allowed_views=["funding"])
    # Without the allowlist the firewall is purely lexical.
    assert W.validate_readonly_sql("SELECT * FROM anything_at_all")


def test_returns_comment_free_sql_safe_to_wrap():
    clean = W.validate_readonly_sql("SELECT 1 AS a -- trailing comment would swallow the wrapper\n;")
    assert clean == "SELECT 1 AS a"
    clean2 = W.validate_readonly_sql("SELECT /* x */ 2")
    assert "/*" not in clean2 and clean2.replace(" ", "") == "SELECT2"


# ---------------------------------------------------------------------------------------------- sanitisation


def test_address_masking_and_secret_hex_redaction():
    addr = "0x" + ADDR_HEX
    secret = "0x" + SECRET_HEX
    out = W.sanitize_cell(f"wallet {addr} key {secret}")
    assert addr not in out and secret not in out
    assert "0xab12\u2026ab12" in out
    assert "<redacted-hex>" in out
    assert W.sanitize_cell({"owner": addr})["owner"] == W.mask_address(ADDR_HEX)


def test_nan_inf_decimal_timestamp_and_blob_sanitization():
    assert W.sanitize_cell(float("nan")) is None
    assert W.sanitize_cell(float("inf")) is None
    assert W.sanitize_cell(float("-inf")) is None
    assert W.sanitize_cell(1.5) == 1.5
    assert W.sanitize_cell(Decimal("0.000123456789012345678901")) == "0.000123456789012345678901"
    assert W.sanitize_cell(Decimal("NaN")) is None
    assert W.sanitize_cell(datetime(2026, 11, 27, 1, 2, 3, tzinfo=timezone.utc)) == "2026-11-27T01:02:03+00:00"
    assert W.sanitize_cell(date(2026, 11, 27)) == "2026-11-27"
    assert W.sanitize_cell(b"\x00\x01") == "<blob 2 bytes>"
    assert W.sanitize_cell(2**60) == str(2**60)
    assert W.sanitize_cell([1.0, float("nan"), {"x": float("inf")}]) == [1.0, None, {"x": None}]
    assert W.sanitize_cell({"api_key": "abc", "px": 1}) == {"api_key": "<redacted>", "px": 1}
    json.dumps(W.sanitize_cell([float("nan"), Decimal("1.10")]), allow_nan=False)


def test_host_paths_are_scrubbed_from_errors_and_cells():
    raw = (
        'IO Error: No files found that match the pattern "C:\\Users\\User\\apex\\data\\funding\\*.parquet" '
        "and /home/haki/apex/state/catalog.duckdb or file:///etc/passwd or \\\\nas\\share\\x"
    )
    msg = W.sanitize_error_message(RuntimeError(raw))
    for leak in ("Users", "User\\", "/home", "haki", "/etc", "nas", "share", "catalog.duckdb"):
        assert leak not in msg, (leak, msg)
    assert msg.startswith("RuntimeError: IO Error")
    assert "<path>" in msg
    assert len(W.sanitize_error_message("x" * 5000)) <= W.MAX_ERROR_CHARS
    assert W.sanitize_cell("C:/Users/User/data/x.parquet") == "<path>"
    # Ordinary market strings survive.
    assert W.sanitize_cell("BTC/USDT perp 2026/11/27") == "BTC/USDT perp 2026/11/27"


def test_secret_column_detection():
    for name in ("private_key", "API_KEY", "wallet_secret", "password", "auth_token", "mnemonic", "token"):
        assert W.is_secret_column(name), name
    for name in ("coin", "rate", "token_symbol", "px", "funding_rate"):
        assert not W.is_secret_column(name), name


def test_result_sha256_is_deterministic_and_content_sensitive():
    a = W.result_digest(["a", "b"], [[1, "x"], [2, None]])
    b = W.result_digest(["a", "b"], [[1, "x"], [2, None]])
    c = W.result_digest(["a", "b"], [[1, "x"], [3, None]])
    assert a == b and a != c and len(a) == 64


# ---------------------------------------------------------------------------------------------- presets / manifest


def _fake_manifest(tmp_path: Path) -> Path:
    raw = {
        "schema": "apex.data_catalog.manifest.v1",
        "root": str(tmp_path / "secret_root"),
        "db_path": str(tmp_path / "state" / "catalog.duckdb"),
        "datasets": [
            {"name": "funding", "fmt": "parquet", "glob_pattern": str(tmp_path / "d" / "*.parquet"),
             "file_count": 3, "total_bytes": 3000, "hive_partitioning": False, "sample_files": ["funding/BTC.parquet"]},
            {"name": "xyz_hip3", "fmt": "parquet", "glob_pattern": "/home/u/x/*.parquet",
             "file_count": 1, "total_bytes": 9000, "hive_partitioning": True},
            {"name": "hl_tape_trades_csv", "fmt": "csv_gz", "file_count": 2, "total_bytes": 50},
            {"name": "bad'; DROP", "fmt": "parquet", "file_count": 1, "total_bytes": 1},
            {"name": "neg", "fmt": "parquet", "file_count": -1, "total_bytes": 1},
        ],
        "views_created": ["funding", "xyz_hip3", "hl_tape_trades_csv"],
    }
    mp = tmp_path / "manifest.json"
    mp.write_text(json.dumps(raw), encoding="utf-8")
    return mp


def test_curated_presets_cover_required_ids_and_pass_the_firewall():
    required = {
        "lake_catalog_views", "dataset_inventory_top", "funding_rates_preview",
        "hip3_markets_preview", "schema_columns_inspect", "row_count_audit",
    }
    assert required <= set(W.CURATED_QUERIES)
    assert len(W.CURATED_QUERIES) >= 6
    views = ["funding", "xyz_hip3", "lake"]
    for pid, preset in W.CURATED_QUERIES.items():
        if preset.kind != "sql":
            continue
        sql = W.resolve_preset_sql(pid, views)
        assert sql is not None, pid
        W.validate_readonly_sql(sql, allowed_views=views)
    assert W.resolve_preset_sql("funding_rates_preview", views) == "SELECT * FROM funding LIMIT 50"
    assert W.resolve_preset_sql("hip3_markets_preview", views) == "SELECT * FROM xyz_hip3 LIMIT 50"
    assert W.resolve_preset_sql("funding_rates_preview", ["lake"]) is None
    lake_sql = W.CURATED_QUERIES["lake_catalog_views"].sql_template.lower()
    assert "information_schema.tables" in lake_sql and "duckdb_views" not in lake_sql and " sql" not in lake_sql


def test_preset_view_override_must_be_registered():
    with pytest.raises(W.SqlSandboxError):
        W.resolve_preset_sql("row_count_audit", ["funding"], view="secret")
    with pytest.raises(W.SqlSandboxError):
        W.resolve_preset_sql("row_count_audit", ["funding"], view="funding; DROP TABLE x")
    with pytest.raises(W.SqlSandboxError):
        W.resolve_preset_sql("nope", ["funding"])
    assert "FROM funding" in W.resolve_preset_sql("row_count_audit", ["funding"], view="FUNDING")


def test_manifest_preset_is_pure_python_and_path_free(tmp_path):
    status, manifest = W.load_manifest(_fake_manifest(tmp_path))
    assert status == "OK"
    assert [d["name"] for d in manifest["datasets"]] == ["funding", "hl_tape_trades_csv", "xyz_hip3"]
    res = W.run_preset("dataset_inventory_top", manifest=manifest)
    assert res["schema"] == W.SCHEMA and res["paper_shadow_only"] is True
    assert res["rows"][0][0] == "xyz_hip3"  # largest first
    blob = json.dumps(res)
    assert str(tmp_path) not in blob and "/home/u" not in blob and "glob_pattern" not in blob


def test_load_manifest_missing_and_invalid(tmp_path):
    assert W.load_manifest(tmp_path / "nope.json") == ("MISSING", None)
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert W.load_manifest(bad) == ("INVALID", None)
    bad.write_text(json.dumps({"datasets": "x"}), encoding="utf-8")
    assert W.load_manifest(bad) == ("INVALID", None)


def test_snapshot_manifest_only_when_db_missing_is_deterministic_and_path_free(tmp_path):
    mp = _fake_manifest(tmp_path)
    missing_db = tmp_path / "state" / "catalog.duckdb"
    s1 = W.build_workbench_snapshot(missing_db, mp, 1_764_201_600_000)
    s2 = W.build_workbench_snapshot(missing_db, mp, 1_764_201_600_000)
    assert s1["schema"] == W.SCHEMA
    assert s1["db_status"] == "MISSING" and s1["manifest_status"] == "OK"
    assert s1["registered_view_count"] == 3 and s1["registered_view_source"] == "manifest"
    assert s1["sample_query_result"] is None
    assert s1["snapshot_sha256"] == s2["snapshot_sha256"] and len(s1["snapshot_sha256"]) == 64
    assert W.build_workbench_snapshot(missing_db, mp, 1)["snapshot_sha256"] != s1["snapshot_sha256"]
    avail = {p["id"]: p["available"] for p in s1["presets"]}
    assert avail["dataset_inventory_top"] is True and avail["funding_rates_preview"] is False
    blob = json.dumps(s1)
    assert str(tmp_path) not in blob and str(tmp_path).replace("\\", "/") not in blob and "/home/u" not in blob
    assert s1["top_datasets"][0]["name"] == "xyz_hip3"
    assert {"forbidden_keywords", "forbidden_functions", "max_rows_cap"} <= set(s1["sandbox_policy"])


def test_snapshot_with_nothing_present(tmp_path):
    snap = W.build_workbench_snapshot(tmp_path / "a.duckdb", tmp_path / "b.json", 0)
    assert snap["db_status"] == "MISSING" and snap["manifest_status"] == "MISSING"
    assert snap["registered_view_count"] == 0 and snap["top_datasets"] == []
    with pytest.raises(W.SqlSandboxError):
        W.build_workbench_snapshot(None, None, -1)


def test_cli_manifest_only_writes_atomically(tmp_path, capsys):
    out = tmp_path / "out" / "sql_workbench.json"
    rc = W.main([
        "--db", str(tmp_path / "absent.duckdb"), "--manifest", str(_fake_manifest(tmp_path)),
        "--out", str(out), "--now-ms", "123",
    ])
    assert rc == 0
    snap = json.loads(out.read_text(encoding="utf-8"))
    assert snap["db_status"] == "MISSING" and snap["generated_ms"] == 123
    assert [p.name for p in out.parent.iterdir()] == ["sql_workbench.json"]  # no temp leftovers
    assert "MISSING" in capsys.readouterr().out


def test_execute_rejects_blocked_sql_before_touching_db(tmp_path):
    # Works without duckdb: the firewall runs first, so a missing DB is never even opened.
    with pytest.raises(W.SqlSandboxError, match="multiple statements"):
        W.execute_readonly_query(tmp_path / "none.duckdb", "SELECT 1; DROP TABLE x")
    with pytest.raises(W.SqlSandboxError, match="forbidden function"):
        W.execute_readonly_query(tmp_path / "none.duckdb", "SELECT * FROM read_text('/etc/passwd')")
    assert not (tmp_path / "none.duckdb").exists()


# ---------------------------------------------------------------------------------------------- DuckDB execution


def _build_catalog(tmp_path: Path):
    pytest.importorskip("duckdb")
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    from apex import data_catalog as DC

    data_root = tmp_path / "data"
    (data_root / "funding").mkdir(parents=True)
    pq.write_table(
        pa.table({"coin": ["BTC"] * 300 + ["ETH"] * 300, "rate": [0.0001 * i for i in range(600)]}),
        data_root / "funding" / "BTC.parquet",
    )
    (data_root / "xyz").mkdir(parents=True)
    pq.write_table(
        pa.table({
            "market": ["xyz:NVDA", "xyz:TSLA"],
            "mid": [140.0, float("nan")],
            "owner": ["0x" + ADDR_HEX, None],
            "api_key": ["sk-should-never-leak-0000", "x"],
        }),
        data_root / "xyz" / "markets.parquet",
    )
    (tmp_path / "outside_secret.csv").write_text("user,pw\nroot,hunter2\n", encoding="utf-8")
    db = tmp_path / "state" / "catalog.duckdb"
    mp = tmp_path / "state" / "catalog_manifest.json"
    rep = DC.build_catalog(data_root, db, manifest_path=mp)
    assert set(rep["views_created"]) == {"funding", "xyz"}
    return db, mp


def test_execute_select_with_truncation_and_sanitization(tmp_path):
    db, _ = _build_catalog(tmp_path)
    res = W.execute_readonly_query(db, "SELECT coin, count(*) AS n, avg(rate) AS r FROM funding GROUP BY coin ORDER BY coin")
    assert res["status"] == "OK" and res["columns"] == ["coin", "n", "r"]
    assert [r[:2] for r in res["rows"]] == [["BTC", 300], ["ETH", 300]]
    assert res["truncated"] is False and res["row_count"] == 2

    cte = W.execute_readonly_query(
        db, "WITH t AS (SELECT rate FROM funding WHERE coin = 'ETH') SELECT count(*) AS n FROM t;"
    )
    assert cte["rows"] == [[300]]

    big = W.execute_readonly_query(db, "SELECT rate FROM funding ORDER BY rate", max_rows=10)
    assert big["truncated"] is True and big["row_count"] == 10 and "truncated_at_max_rows" in big["warnings"]
    clamped = W.execute_readonly_query(db, "SELECT rate FROM funding", max_rows=10_000)
    assert clamped["row_count"] == W.MAX_ROWS_CAP and clamped["truncated"] is True
    assert "max_rows_clamped_to_500" in clamped["warnings"]

    again = W.execute_readonly_query(db, "SELECT rate FROM funding ORDER BY rate", max_rows=10)
    assert again["result_sha256"] == big["result_sha256"]

    x = W.execute_readonly_query(db, "SELECT market, mid, owner, api_key, filename FROM xyz ORDER BY market")
    assert x["rows"][0][2] == W.mask_address(ADDR_HEX)
    assert x["rows"][1][1] is None  # NaN -> null
    assert all(r[3] == "<redacted>" for r in x["rows"])
    assert "secret_column_redacted:api_key" in x["warnings"]
    blob = json.dumps(x, allow_nan=False)
    assert str(tmp_path) not in blob and "Users" not in blob and "sk-should" not in blob
    assert x["rows"][0][4] == "<path>"


def test_execute_blocks_unregistered_relations_and_engine_file_access(tmp_path):
    db, _ = _build_catalog(tmp_path)
    with pytest.raises(W.SqlSandboxError, match="registered catalog view"):
        W.execute_readonly_query(db, "SELECT * FROM _catalog_datasets")
    with pytest.raises(W.SqlSandboxError, match="registered catalog view"):
        W.execute_readonly_query(db, "SELECT * FROM information_schema.views")
    with pytest.raises(W.SqlSandboxError):
        W.execute_readonly_query(db, "SELECT * FROM funding", allowed_views=["xyz"])
    # Engine guard (defence in depth below the lexer): the hardened connection itself denies file scans
    # outside the catalog dataset directories, config changes and writes.
    outside = (tmp_path / "outside_secret.csv").as_posix()
    duckdb = pytest.importorskip("duckdb")
    con, views, _ = W._open_sandbox(db, threads=1, memory_limit="256MB")
    try:
        assert views == ["funding", "xyz"]
        with pytest.raises(duckdb.Error):
            con.execute(f"SELECT * FROM read_csv('{outside}')").fetchall()
        with pytest.raises(duckdb.Error):
            con.execute("SET enable_external_access = true")
        with pytest.raises(duckdb.Error):
            con.execute("CREATE TABLE pwn AS SELECT 1")
        assert con.execute("SELECT count(*) FROM funding").fetchone()[0] == 600
    finally:
        con.close()


def test_blocked_injection_never_executes(tmp_path):
    db, _ = _build_catalog(tmp_path)
    for sql in (
        "SELECT 1; DROP VIEW funding",
        "SELECT /* */ 1; DROP VIEW funding",
        "SELECT 1 -- x\n; DROP VIEW funding",
        "WITH x AS (SELECT 1) DROP VIEW funding",
    ):
        with pytest.raises(W.SqlSandboxError):
            W.execute_readonly_query(db, sql)
    assert W.registered_views(db) == ["funding", "xyz"]
    assert W.execute_readonly_query(db, "SELECT count(*) AS n FROM funding")["rows"] == [[600]]


def test_runtime_errors_are_sanitized(tmp_path):
    db, _ = _build_catalog(tmp_path)
    with pytest.raises(W.SqlSandboxError) as ei:
        W.execute_readonly_query(db, "SELECT no_such_column FROM funding")
    msg = str(ei.value)
    assert msg.startswith("query failed:") and str(tmp_path) not in msg and "Users" not in msg


def test_presets_and_snapshot_against_real_catalog(tmp_path, capsys):
    db, mp = _build_catalog(tmp_path)
    lake = W.run_preset("lake_catalog_views", db_path=db)
    assert lake["columns"] == ["table_schema", "table_name"]
    assert [r[1] for r in lake["rows"]] == ["funding", "xyz"]
    cols = W.run_preset("schema_columns_inspect", db_path=db)
    assert ["funding", "coin", "VARCHAR"] in cols["rows"]
    assert W.run_preset("funding_rates_preview", db_path=db)["row_count"] == 50
    assert W.run_preset("hip3_markets_preview", db_path=db)["row_count"] == 2
    assert W.run_preset("row_count_audit", db_path=db, view="funding")["rows"] == [["funding", 600]]

    s1 = W.build_workbench_snapshot(db, mp, 1_764_201_600_000)
    s2 = W.build_workbench_snapshot(db, mp, 1_764_201_600_000)
    assert s1["db_status"] == "OK" and s1["registered_view_count"] == 2
    assert s1["snapshot_sha256"] == s2["snapshot_sha256"]
    assert s1["sample_query_result"]["preset_id"] == "lake_catalog_views"
    assert all(p["available"] for p in s1["presets"])
    blob = json.dumps(s1, allow_nan=False)
    assert str(tmp_path) not in blob and tmp_path.as_posix() not in blob and "Users" not in blob

    out = tmp_path / "state" / "sql_workbench.json"
    assert W.main(["--db", str(db), "--manifest", str(mp), "--out", str(out), "--now-ms", "1764201600000"]) == 0
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["snapshot_sha256"] == s1["snapshot_sha256"]
    assert not [p for p in out.parent.iterdir() if p.name.endswith(".tmp")]
    assert "sql_workbench OK" in capsys.readouterr().out
    assert math.isfinite(float(saved["sample_query_result"]["elapsed_ms"]))
