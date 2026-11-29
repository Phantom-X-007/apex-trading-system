"""Comprehensive Wave 29-D (Pure Lane A) verification suite:
- `apex/estate_full_telemetry_harvester.py`
- `apex/fund/apex_total_system_orchestrator.py` (Wave 29-D Neural System Readiness & Coverage Matrix)

Covers:
1. Real-repo AST estate cataloging (550+ modules across all 15 required domains, zero code execution,
   zero `apex.live.*` runtime imports, zero reads of `run.ps1` / `.env*` / secret files).
2. Synthetic `state/paper/*` multi-book harvesting across JSON, JSONL, and CSV formats:
   - `LIVE_FRESH`, `STALE`, `EMPTY_OR_OFFLINE`, and fail-closed `DATA_CORRUPT` (corrupt JSON,
     duplicate JSON keys, `NaN`/`Infinity`, non-numeric equity, future timestamp skew);
   - Exact `decimal.Decimal` equity, PnL, and return % accounting;
   - Viewer-safe redaction stripping URLs, `0x` EVM addresses, Base58 Solana addresses,
     private keys, API tokens, and raw OS host paths;
   - Refusal of `state/mainnet` paths & skipping of `run.ps1`, `.env`, `.key`, `token` files.
3. Clean CI graceful degradation when `state/paper/` is absent (no crash, honest `0.00%` live wiring).
4. Total System Orchestrator Readiness & Coverage Matrix (`apex.total_system_orchestrator.v1`)
   composing Estate Catalog + Live 22 Paper Books + 10 Desks + 11 Bots + 15 Couplings,
   deterministic SHA-256 seals, `live=True` fail-closed `PermissionError`, and zero-secret validation.
"""
from __future__ import annotations

import ast
import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

import pytest

from apex import estate_full_telemetry_harvester as harvester
from apex.fund import apex_total_system_orchestrator as orchestrator

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXED_NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# 1. Constitutional Safety Boundaries & Static AST Purity
# ---------------------------------------------------------------------------
def test_module_safety_flags_and_zero_apex_live_imports() -> None:
    assert harvester.PAPER_SHADOW_ONLY is True
    assert harvester.LIVE_ORDER_CAPABLE is False
    assert harvester.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert harvester.SCHEMA == "apex.total_estate_catalog.v1"

    assert orchestrator.PAPER_SHADOW_ONLY is True
    assert orchestrator.LIVE_ORDER_CAPABLE is False
    assert orchestrator.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert orchestrator.ORCHESTRATOR_MATRIX_SCHEMA == "apex.total_system_orchestrator.v1"

    # Neither module imports apex.live.* anywhere in AST
    for mod in (harvester, orchestrator):
        src = Path(mod.__file__).resolve().read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("apex.live"), f"forbidden import {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("apex.live"), f"forbidden from-import {node.module}"

    with pytest.raises(PermissionError, match="PAPER_SHADOW_ONLY"):
        harvester.build_total_estate_snapshot(repo_root=REPO_ROOT, state_dir=REPO_ROOT / "state" / "paper", live=True)

    with pytest.raises(PermissionError, match="PAPER_SHADOW_ONLY"):
        orchestrator.build_total_system_orchestrator_matrix(repo_root=REPO_ROOT, live=True)


# ---------------------------------------------------------------------------
# 2. Real-Repo Full-Estate AST Cataloging (550+ Engines, All 15 Domains)
# ---------------------------------------------------------------------------
def test_real_repo_ast_cataloging_discovers_550_plus_modules_and_all_domains() -> None:
    catalog = harvester.catalog_apex_estate(REPO_ROOT)

    assert catalog["paper_shadow_only"] is True
    assert catalog["live_order_capable"] is False
    assert catalog["total_modules"] >= 550
    assert catalog["apex_python_modules"] >= 500
    assert catalog["standalone_bot_files"] >= 11
    assert catalog["rust_speed_stack_files"] >= 1
    assert catalog["flags_summary"]["ast_parse_errors"] == 0
    assert catalog["flags_summary"]["uses_decimal"] > 50
    assert catalog["flags_summary"]["paper_shadow_only_true"] > 30
    assert catalog["flags_summary"]["live_order_capable_false"] > 30

    # All 15 requested estate domains exist and are populated on the real repo
    domain_counts = catalog["domain_counts"]
    for dom in harvester.ESTATE_DOMAINS:
        assert dom in domain_counts, f"missing required domain {dom}"
        assert domain_counts[dom] > 0, f"expected non-zero modules in domain {dom}"

    # All 11 standalone bot directories discovered
    assert len(catalog["standalone_bot_counts"]) == 11
    for bot_id in harvester.STANDALONE_BOT_DIRS:
        assert catalog["standalone_bot_counts"][bot_id] > 0, f"expected bot files for {bot_id}"

    # Lane B read-only summary counts all 16 core live files strictly read-only
    lb = catalog["live_lane_b_readonly_summary"]
    assert lb["strictly_readonly_metadata_only"] is True
    assert lb["core_live_16_present"] == 16
    assert lb["total_lane_b_modules"] >= 30

    # Cross-module connectivity graph is populated & exact Decimal strings
    graph = catalog["connectivity_graph"]
    assert graph["total_internal_edges"] > 100
    assert graph["cross_domain_edges"] > 50
    assert graph["connected_python_modules"] > 100
    conn_idx = Decimal(graph["cross_domain_connectivity_index"])
    assert Decimal("0") < conn_idx <= Decimal("1")
    assert len(graph["top_hubs"]) > 0
    assert len(graph["top_orchestrators"]) > 0


def test_catalog_never_executes_files_and_never_reads_run_ps1_or_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Build a synthetic repo containing a trap Python file that raises if executed, plus secret files
    (tmp_path / "apex" / "strategies").mkdir(parents=True)
    (tmp_path / "apex" / "live").mkdir(parents=True)
    (tmp_path / "mev_bot").mkdir(parents=True)
    (tmp_path / "rust" / "apex-core" / "src").mkdir(parents=True)

    (tmp_path / "apex" / "strategies" / "trap_strat.py").write_text(
        'from decimal import Decimal\n'
        'PAPER_SHADOW_ONLY = True\n'
        'LIVE_ORDER_CAPABLE = False\n'
        'raise RuntimeError("MUST NEVER EXECUTE DURING AST CATALOGING")\n',
        encoding="utf-8",
    )
    (tmp_path / "apex" / "live" / "mainnet.py").write_text(
        "# read-only lane b stub\nX = 1\n",
        encoding="utf-8",
    )
    (tmp_path / "mev_bot" / "hyperevm_ws_keeper.mjs").write_text(
        "const LIVE_ORDER_CAPABLE = false; const x = BigInt(1);\n",
        encoding="utf-8",
    )
    (tmp_path / "rust" / "apex-core" / "src" / "lib.rs").write_text(
        "pub fn add(a: i128, b: i128) -> i128 { a + b }\n",
        encoding="utf-8",
    )

    # Secret files & PowerShell launchers that MUST NEVER be opened
    forbidden_paths = [
        tmp_path / "apex" / "run.ps1",
        tmp_path / "apex" / ".env",
        tmp_path / "apex" / "mainnet.env",
        tmp_path / "apex" / "operator.key",
        tmp_path / "apex" / "token.txt",
        tmp_path / "mev_bot" / "run.ps1",
        tmp_path / "mev_bot" / ".env",
        tmp_path / "mev_bot" / "secrets.json",
    ]
    for fp in forbidden_paths:
        fp.write_text("TOP_SECRET_VALUE_SHOULD_NEVER_BE_READ\n", encoding="utf-8")

    opened_files: List[str] = []
    orig_open = Path.open

    def _spy_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        opened_files.append(self.name.lower())
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _spy_open)

    cat = harvester.catalog_apex_estate(tmp_path)

    assert cat["total_modules"] == 4
    assert cat["skipped_secret_or_script_files"] >= len(forbidden_paths)
    for bad in ("run.ps1", ".env", "mainnet.env", "operator.key", "token.txt", "secrets.json"):
        assert bad not in opened_files, f"Harvester unexpectedly opened forbidden file: {bad}"
    rel_paths = {m["rel_path"] for m in cat["modules"]}
    assert rel_paths == {
        "apex/live/mainnet.py",
        "apex/strategies/trap_strat.py",
        "mev_bot/hyperevm_ws_keeper.mjs",
        "rust/apex-core/src/lib.rs",
    }


# ---------------------------------------------------------------------------
# 3. Synthetic `state/paper/*` Multi-Book Harvesting, Fail-Closed & Redaction
# ---------------------------------------------------------------------------
def _make_synthetic_paper_state(paper_root: Path) -> None:
    paper_root.mkdir(parents=True, exist_ok=True)

    # 1. LIVE_FRESH JSON book with sensitive wallet/URL/secret fields that MUST be stripped/masked
    b_fresh = paper_root / "grand_main_stack"
    b_fresh.mkdir()
    fake_evm_addr = "0x" + "1234567890abcdef" * 2 + "12345678"
    fake_b58_wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
    fake_url = "https://rpc.example-private-provider.invalid/v2/secret_token_9999999999"
    (b_fresh / "paper_book_state.json").write_text(
        json.dumps({
            "equity_usd": "215432.55",
            "starting_capital_usd": "200000.00",
            "open_positions": [{"coin": "BTC", "qty": "1.5"}, {"coin": "ETH", "qty": "-10"}],
            "last_updated_utc": "2026-11-30T11:45:00Z",
            "wallet": fake_evm_addr,
            "rpc": fake_url,
            "note": f"Synced from {fake_url} wallet {fake_evm_addr} sol {fake_b58_wallet} path C:\\Users\\Owner\\secret.txt",
            "api_key": "DO_NOT_LEAK_API_KEY_1234567890",
        }),
        encoding="utf-8",
    )
    # Forbidden files inside book dir that MUST NEVER be read
    (b_fresh / "run.ps1").write_text("$env:HL_KEY='SHOULD_NEVER_READ'\n", encoding="utf-8")
    (b_fresh / ".env").write_text("SECRET=SHOULD_NEVER_READ\n", encoding="utf-8")

    # 2. STALE JSONL book (5 hours old > 120 min threshold)
    b_stale = paper_root / "carry_book"
    b_stale.mkdir()
    (b_stale / "journal.jsonl").write_text(
        json.dumps({"equity_usd": "100000.00", "pnl_usd": "0.00", "ts_utc": "2026-11-30T05:00:00Z"}) + "\n"
        + json.dumps({
            "equity_usd": "104250.25",
            "starting_capital_usd": "100000.00",
            "open_positions": 3,
            "ts_utc": "2026-11-30T07:00:00Z",
        }) + "\n",
        encoding="utf-8",
    )

    # 3. LIVE_FRESH CSV book
    b_csv = paper_root / "live_edge_book"
    b_csv.mkdir()
    (b_csv / "summary.csv").write_text(
        "last_updated_utc,equity_usd,pnl_usd,return_pct,open_positions\n"
        "2026-11-30T11:00:00Z,50000.00,100.00,0.20,1\n"
        "2026-11-30T11:50:00Z,51250.00,1250.00,2.50,4\n",
        encoding="utf-8",
    )

    # 4. Top-level JSON book file (like state/paper/usd_rate_map.json)
    (paper_root / "usd_rate_map.json").write_text(
        json.dumps({
            "equity_usd": "100000.00",
            "pnl_usd": "450.00",
            "return_pct": "0.45",
            "open_positions": 2,
            "as_of_utc": "2026-11-30T11:55:00Z",
        }),
        encoding="utf-8",
    )

    # 5. EMPTY_OR_OFFLINE book (directory exists with only ENABLED gate file)
    b_empty = paper_root / "weather_markets"
    b_empty.mkdir()
    (b_empty / "ENABLED").write_text("1\n", encoding="utf-8")

    # 6. DATA_CORRUPT book (malformed JSON)
    b_corrupt_json = paper_root / "omni_market_stack"
    b_corrupt_json.mkdir()
    (b_corrupt_json / "omni_stack_summary.json").write_text('{"equity_usd": "100.00", BROKEN', encoding="utf-8")

    # 7. DATA_CORRUPT book (non-finite NaN value — fail closed!)
    b_corrupt_nan = paper_root / "unified_real_stack"
    b_corrupt_nan.mkdir()
    (b_corrupt_nan / "unified_stack_summary.json").write_text('{"equity_usd": NaN, "ts": "2026-11-30T11:59:00Z"}', encoding="utf-8")

    # 8. DATA_CORRUPT book (duplicate JSON keys — fail closed!)
    b_corrupt_dup = paper_root / "live_marathon"
    b_corrupt_dup.mkdir()
    (b_corrupt_dup / "marathon_summary.json").write_text(
        '{"equity_usd": "100.00", "equity_usd": "999999.00", "ts": "2026-11-30T11:59:00Z"}',
        encoding="utf-8",
    )

    # 9. Forbidden top-level files that MUST be skipped without reading
    (paper_root / "run.ps1").write_text("NEVER_READ_TOP_PS1\n", encoding="utf-8")
    (paper_root / "token.txt").write_text("NEVER_READ_TOKEN\n", encoding="utf-8")


def test_synthetic_paper_books_harvesting_health_decimal_and_redaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paper_dir = tmp_path / "state" / "paper"
    _make_synthetic_paper_state(paper_dir)

    opened: List[str] = []
    orig_open = Path.open

    def _spy_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        opened.append(self.name.lower())
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _spy_open)

    res = harvester.harvest_live_paper_books(paper_dir, now_utc=FIXED_NOW)

    # Forbidden files were NEVER opened
    for bad in ("run.ps1", ".env", "token.txt"):
        assert bad not in opened, f"Forbidden file opened during harvest: {bad}"

    assert res["state_dir_exists"] is True
    assert res["degraded_clean_ci"] is False
    assert res["discovered_book_count"] == 8
    assert res["expected_book_count"] == 22
    assert res["skipped_secret_or_script_files"] >= 4

    by_name: Dict[str, Dict[str, Any]] = {b["book_name"]: b for b in res["books"]}

    # LIVE_FRESH JSON
    gm = by_name["grand_main_stack"]
    assert gm["health_status"] == harvester.HEALTH_LIVE_FRESH
    assert gm["equity_usd"] == "215432.55"
    assert gm["pnl_usd"] == "15432.55"
    assert gm["return_pct"] == "7.7163"
    assert gm["open_positions"] == 2
    assert gm["age_minutes"] == "15.00"
    assert gm["last_updated_utc"] == "2026-11-30T11:45:00Z"

    # STALE JSONL
    cb = by_name["carry_book"]
    assert cb["health_status"] == harvester.HEALTH_STALE
    assert cb["equity_usd"] == "104250.25"
    assert cb["pnl_usd"] == "4250.25"
    assert cb["return_pct"] == "4.2503"
    assert cb["open_positions"] == 3
    assert cb["age_minutes"] == "300.00"

    # LIVE_FRESH CSV
    le = by_name["live_edge_book"]
    assert le["health_status"] == harvester.HEALTH_LIVE_FRESH
    assert le["equity_usd"] == "51250.00"
    assert le["pnl_usd"] == "1250.00"
    assert le["return_pct"] == "2.5000"
    assert le["open_positions"] == 4
    assert le["age_minutes"] == "10.00"

    # Top-level JSON
    rm = by_name["usd_rate_map"]
    assert rm["health_status"] == harvester.HEALTH_LIVE_FRESH
    assert rm["equity_usd"] == "100000.00"
    assert rm["pnl_usd"] == "450.00"
    assert rm["open_positions"] == 2

    # EMPTY_OR_OFFLINE
    wm = by_name["weather_markets"]
    assert wm["health_status"] == harvester.HEALTH_EMPTY_OR_OFFLINE
    assert wm["equity_usd"] is None
    assert wm["open_positions"] == 0

    # All 3 corrupt variants fail closed as DATA_CORRUPT with zero fabricated figures
    for cname in ("omni_market_stack", "unified_real_stack", "live_marathon"):
        cbk = by_name[cname]
        assert cbk["health_status"] == harvester.HEALTH_DATA_CORRUPT
        assert cbk["equity_usd"] is None
        assert cbk["pnl_usd"] is None
        assert cbk["open_positions"] == 0

    # Exact Decimal totals across valid (LIVE_FRESH + STALE) books only
    assert res["health_counts"] == {
        "LIVE_FRESH": 3,
        "STALE": 1,
        "EMPTY_OR_OFFLINE": 1,
        "DATA_CORRUPT": 3,
    }
    expected_eq = Decimal("215432.55") + Decimal("104250.25") + Decimal("51250.00") + Decimal("100000.00")
    expected_pnl = Decimal("15432.55") + Decimal("4250.25") + Decimal("1250.00") + Decimal("450.00")
    assert res["totals"]["equity_usd"] == format(expected_eq, "f")
    assert res["totals"]["pnl_usd"] == format(expected_pnl, "f")
    assert res["totals"]["open_positions"] == 11

    # Strict zero-secret / zero-URL / zero-raw-wallet / zero-host-path verification
    serialized = harvester.canonical_json(res)
    assert "https://" not in serialized
    assert "http://" not in serialized
    assert "DO_NOT_LEAK" not in serialized
    assert "1234567890abcdef1234567890abcdef" not in serialized
    assert "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU" not in serialized
    assert "C:\\Users\\Owner" not in serialized
    assert "0x1234...5678" in serialized
    assert "7xKX...gAsU" in serialized
    assert "[REDACTED_URL]" in serialized


def test_harvester_refuses_state_mainnet_and_degrades_gracefully_on_clean_ci(tmp_path: Path) -> None:
    mainnet_dir = tmp_path / "state" / "mainnet"
    mainnet_dir.mkdir(parents=True)
    with pytest.raises(PermissionError, match="state/mainnet"):
        harvester.harvest_live_paper_books(mainnet_dir, now_utc=FIXED_NOW)

    # Absent state/paper/ -> clean CI degradation, zero crash, zero fabricated numbers
    missing_dir = tmp_path / "clean_ci" / "state" / "paper"
    clean = harvester.harvest_live_paper_books(missing_dir, now_utc=FIXED_NOW)
    assert clean["state_dir_exists"] is False
    assert clean["degraded_clean_ci"] is True
    assert clean["discovered_book_count"] == 0
    assert clean["expected_book_count"] == 22
    assert clean["canonical_books_missing_count"] == 22
    assert clean["books"] == []
    assert clean["totals"]["equity_usd"] == "0.00"
    assert clean["totals"]["pnl_usd"] == "0.00"
    assert clean["totals"]["open_positions"] == 0
    assert "STATE_PAPER_DIR_ABSENT_CLEAN_CI" in clean["warnings"]


# ---------------------------------------------------------------------------
# 4. Canonical Snapshot + Total System Orchestrator Readiness & Coverage Matrix
# ---------------------------------------------------------------------------
def test_canonical_snapshot_and_orchestrator_matrix_on_clean_ci_and_synthetic_books(tmp_path: Path) -> None:
    # A. Clean CI mode against the real repository with absent state/paper/
    missing_state = tmp_path / "absent_state_paper"
    snap_ci = harvester.build_total_estate_snapshot(
        repo_root=REPO_ROOT,
        state_dir=missing_state,
        now_utc=FIXED_NOW,
    )
    assert snap_ci["schema"] == "apex.total_estate_catalog.v1"
    assert snap_ci["target_control_center_version"] == "21.12.0"
    assert snap_ci["paper_shadow_only"] is True
    assert snap_ci["live_order_capable"] is False
    assert snap_ci["viewer_safe"] is True
    assert snap_ci["read_only"] is True
    assert snap_ci["summary"]["degraded_clean_ci"] is True
    assert snap_ci["summary"]["total_modules_cataloged"] >= 550
    assert harvester.verify_snapshot_integrity(snap_ci) is True

    # Determinism check (same inputs + fixed now_utc -> bit-for-bit identical SHA-256)
    snap_ci_replay = harvester.build_total_estate_snapshot(
        repo_root=REPO_ROOT,
        state_dir=missing_state,
        now_utc=FIXED_NOW,
    )
    assert snap_ci_replay["integrity_sha256"] == snap_ci["integrity_sha256"]

    # Tampering invalidates integrity check
    tampered_snap = dict(snap_ci)
    tampered_snap["summary"] = dict(snap_ci["summary"], total_modules_cataloged=999999)
    assert harvester.verify_snapshot_integrity(tampered_snap) is False

    # Orchestrator matrix on clean CI snapshot
    matrix_ci = orchestrator.build_total_system_orchestrator_matrix(estate_snapshot=snap_ci)
    assert matrix_ci["schema"] == "apex.total_system_orchestrator.v1"
    assert matrix_ci["paper_shadow_only"] is True
    assert matrix_ci["live_order_capable"] is False
    assert matrix_ci["order_submission_enabled"] is False
    assert matrix_ci["viewer_safe"] is True
    assert orchestrator.verify_orchestrator_matrix_integrity(matrix_ci) is True

    cov_ci = matrix_ci["coverage_summary"]
    assert cov_ci["desks_total"] == 10
    assert cov_ci["bots_total"] == 11
    assert cov_ci["couplings_total"] == 15
    assert cov_ci["desks_code_present"] == 10
    assert cov_ci["bots_code_present"] == 11
    assert cov_ci["couplings_code_wired"] == 15
    assert cov_ci["code_architecture_coverage_pct"] == "100.00"
    assert cov_ci["live_wiring_coverage_pct"] == "0.00"
    assert matrix_ci["system_readiness_status"] == "CODE_COMPLETE_TELEMETRY_OFFLINE"
    assert any(a["alert_id"] == "BSA-CLEAN-CI-NO-STATE" for a in matrix_ci["blind_spot_alerts"])
    assert len(matrix_ci["ten_desks_matrix"]) == 10
    assert len(matrix_ci["eleven_bots_matrix"]) == 11
    assert len(matrix_ci["fifteen_couplings_matrix"]) == 15
    assert len(matrix_ci["prioritized_integration_health"]) == 21  # 10 desks + 11 bots

    # B. Live synthetic state/paper/* with fresh + stale + corrupt books
    paper_dir = tmp_path / "live_state" / "paper"
    _make_synthetic_paper_state(paper_dir)
    matrix_live = orchestrator.build_total_system_orchestrator_matrix(
        repo_root=REPO_ROOT,
        state_dir=paper_dir,
        now_utc=FIXED_NOW,
    )
    assert orchestrator.verify_orchestrator_matrix_integrity(matrix_live) is True
    assert matrix_live["system_readiness_status"] == "DEGRADED_STALE_OR_CORRUPT"
    cov_live = matrix_live["coverage_summary"]
    assert Decimal(cov_live["live_wiring_coverage_pct"]) > Decimal("0.00")
    assert cov_live["paper_books_fresh"] == 3
    assert cov_live["paper_books_stale"] == 1
    assert cov_live["paper_books_corrupt"] == 3
    assert cov_live["total_paper_equity_usd"] == "470932.80"
    assert cov_live["total_paper_pnl_usd"] == "21382.80"

    alert_ids = {a["alert_id"] for a in matrix_live["blind_spot_alerts"]}
    assert "BSA-CORRUPT-BOOKS" in alert_ids
    assert "BSA-STALE-BOOKS" in alert_ids
    assert "BSA-EMPTY-OFFLINE-BOOKS" in alert_ids
    assert "BSA-UNBACKED-SAFETY-VETOES" in alert_ids

    # Prioritized integration health ranks CRITICAL degraded items first
    top_item = matrix_live["prioritized_integration_health"][0]
    assert top_item["priority_rank"] == 1
    assert top_item["severity"] == "CRITICAL"

    # Zero-secret / zero-URL / zero-raw-address check on full orchestrator output
    raw_json = orchestrator.dumps_strict_json(matrix_live)
    assert re.search(r"https?://", raw_json) is None
    assert re.search(r"\b0x[0-9a-fA-F]{40}\b", raw_json) is None
    assert re.search(r"\b0x[0-9a-fA-F]{64}\b", raw_json) is None
    assert "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU" not in raw_json
    assert "DO_NOT_LEAK" not in raw_json
    assert "NaN" not in raw_json
    assert "Infinity" not in raw_json


def test_full_22_book_neural_live_green_global_halt_and_future_skew_fail_closed(tmp_path: Path) -> None:
    # 1. Populate all 22 canonical books fresh -> NEURAL_LIVE_GREEN
    paper_all = tmp_path / "all22" / "state" / "paper"
    paper_all.mkdir(parents=True)
    for idx, bname in enumerate(harvester.CANONICAL_PAPER_BOOKS):
        bdir = paper_all / bname
        bdir.mkdir()
        (bdir / "summary.json").write_text(
            json.dumps({
                "equity_usd": f"{10000 + idx * 100}.00",
                "starting_capital_usd": "10000.00",
                "open_positions": {"BTC": "0.5", "ETH": "0"},
                "last_updated_utc": "2026-11-30T11:55:00Z",
            }),
            encoding="utf-8",
        )

    mat_green = orchestrator.build_total_system_orchestrator_matrix(
        repo_root=REPO_ROOT,
        state_dir=paper_all.parent,  # auto-resolves state/ -> state/paper/
        now_utc=FIXED_NOW,
    )
    assert orchestrator.verify_orchestrator_matrix_integrity(mat_green) is True
    assert mat_green["system_readiness_status"] == "NEURAL_LIVE_GREEN"
    cov = mat_green["coverage_summary"]
    assert cov["paper_books_fresh"] == 22
    assert cov["paper_books_live_fresh_pct"] == "100.00"
    assert cov["desks_live_wired"] == 10
    assert cov["couplings_live_backed"] == 15
    assert cov["total_paper_open_positions"] == 22  # zero-qty ETH excluded, non-zero BTC counted
    assert Decimal(cov["live_wiring_coverage_pct"]) >= Decimal("80.00")

    # 2. GLOBAL_HALT + future timestamp skew (+2 hours) -> fail closed
    (paper_all / "GLOBAL_HALT").write_text("STOP\n", encoding="utf-8")
    (paper_all / "grand_main_stack" / "summary.json").write_text(
        json.dumps({
            "equity_usd": "999999.00",
            "last_updated_utc": "2026-11-30T14:00:00Z",  # 2h in the future
        }),
        encoding="utf-8",
    )
    mat_halt = orchestrator.build_total_system_orchestrator_matrix(
        repo_root=REPO_ROOT,
        state_dir=paper_all,
        now_utc=FIXED_NOW,
    )
    alert_ids = {a["alert_id"] for a in mat_halt["blind_spot_alerts"]}
    assert "BSA-GLOBAL-HALT" in alert_ids
    assert "BSA-CORRUPT-BOOKS" in alert_ids
    assert mat_halt["paper_books_health"]["global_halt_present"] is True
    gm_row = next(b for b in mat_halt["paper_books_health"]["books"] if b["book_name"] == "grand_main_stack")
    assert gm_row["health_status"] == harvester.HEALTH_DATA_CORRUPT
    assert gm_row["equity_usd"] is None

