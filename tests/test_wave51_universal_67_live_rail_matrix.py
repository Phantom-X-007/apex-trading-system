"""Wave 51-4 (Pure Lane A) tests: Universal 67+/74 Active Strategies, 10 Desks,
22 Families, 12 Master Stack Engines Live-Rail Binding & 2-Part Readiness Matrix.

Verifies:
1. All 7 Lane B live execution rails are declaratively defined (zero `apex.live` imports)
   and 100% DISARMED (`DISARMED_BY_DEFAULT`, `*=0`).
2. 100% of active strategies across all 10 desks (74/74 in repo, `active_missing_live_rail_count == 0`),
   22/22 live-marked families (1:1 parity with `tomorrow_launch_orchestrator.FAMILY_IDS`), and
   12/12 Master Stack Engines (1:1 parity with `max_profit_live_blueprint`) map to one of the 7
   real Lane B live venue rails with honest 2-part readiness (`live_rail_status` + `quant_proof_gate`).
3. 100% of retired/archived proven losers (all 23 `CLOSED_FAILED_ARCHIVED` registry modules AND
   all 31 retired `apex.registry.REGISTRY` entries) stay strictly `RETIRED_PERMANENTLY` and
   `RETIRED_FAILED_PROOF` — never resurrected or bound to live arming.
4. Strictly additive enrichment of `apex.universal_strategy_registry.v1` preserves 100%
   backward compatibility (all existing counts, keys, seals, and viewer safety).
5. Dual-sealed SHA-256 (`snapshot_sha256 == content_sha256`), exact `Decimal` strings,
   zero raw floats, fail-closed tamper rejection (including maliciously re-signed payloads),
   safe atomic persistence (refusing `state/mainnet`), and live-reachability purity.
"""
from __future__ import annotations

import ast
import copy
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from apex import tomorrow_launch_orchestrator as TLO
from apex import universal_strategy_infra_adapter as USIA
from apex.app import data as APP_DATA
from apex.fund import live_rail_promotion_matrix as MATRIX
from apex.fund import max_profit_live_blueprint as BLUEPRINT
from apex.registry import REGISTRY as ESTATE_REGISTRY, RETIRED as ESTATE_RETIRED
from tests.test_live_reachability import audit_live_lab_boundary

ROOT = Path(__file__).resolve().parents[1]

EXPECTED_SEVEN_RAILS: tuple[tuple[str, str, str], ...] = (
    ("HL_UNIVERSAL_PERP_HIP3", "apex/live/hl_universal_router.py", "APEX_HL_UNIVERSAL_LIVE_ARMED"),
    ("ZERO_CAP_MEV_FLASHLOAN_11BOTS", "apex/live/flashloan_mev_coordinator.py", "APEX_FLASHLOAN_MEV_LIVE_ARMED"),
    ("CEX_MULTI_VENUE_PERP_SPOT", "apex/live/cex_multi_venue_exec.py", "APEX_CEX_MULTI_VENUE_LIVE_ARMED"),
    ("MT5_GOLD_FX_BRIDGE", "apex/live/mt5_gold_fx_exec.py", "APEX_MT5_LIVE_ARMED"),
    ("DERIBIT_OPTIONS_VOL_SURFACE", "apex/live/deribit_options_exec.py", "APEX_DERIBIT_LIVE_ARMED"),
    ("PREDICTION_MARKETS_WEATHER", "apex/live/prediction_markets_exec.py", "APEX_PREDICTION_LIVE_ARMED"),
    ("DEFI_YIELD_ACTIVE_CLMM_LP", "apex/live/defi_yield_clmm_exec.py", "APEX_DEFI_CLMM_LIVE_ARMED"),
)


def _assert_no_raw_floats(obj: Any, where: str = "$") -> None:
    if isinstance(obj, float):
        raise AssertionError(f"Raw float found at {where}: {obj!r}")
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_raw_floats(v, f"{where}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_raw_floats(item, f"{where}[{idx}]")


def _resign_matrix(doc: dict[str, Any]) -> dict[str, Any]:
    unsigned = {k: v for k, v in doc.items() if k not in ("snapshot_sha256", "content_sha256")}
    digest = MATRIX._sha256_canonical(unsigned)
    return {**unsigned, "content_sha256": digest, "snapshot_sha256": digest}


@pytest.fixture(scope="module")
def registry_snapshot() -> dict[str, Any]:
    return USIA.build_universal_strategy_registry_snapshot(ROOT)


@pytest.fixture(scope="module")
def matrix_snapshot() -> dict[str, Any]:
    return MATRIX.build_live_rail_promotion_matrix_snapshot(ROOT)


# ---------------------------------------------------------------------------
# 1. Constitutional, AST & Live-Reachability Purity
# ---------------------------------------------------------------------------


def test_constitutional_constants_and_zero_apex_live_imports():
    assert MATRIX.PAPER_SHADOW_ONLY is True
    assert MATRIX.LIVE_ORDER_CAPABLE is False
    assert MATRIX.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert MATRIX.SCHEMA == "apex.live_rail_promotion_matrix.v1"
    assert MATRIX.ARMING_STATE_DISARMED == "DISARMED_BY_DEFAULT"
    assert USIA.PAPER_SHADOW_ONLY is True
    assert USIA.LIVE_ORDER_CAPABLE is False

    for rel in ("apex/fund/live_rail_promotion_matrix.py", "apex/universal_strategy_infra_adapter.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
            elif isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute)):
                fn_name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
                assert fn_name not in {
                    "__import__", "import_module", "exec_module", "run_module", "run_path", "eval", "exec",
                }, f"Forbidden dynamic call {fn_name} in {rel}"
        assert not any(m == "apex.live" or m.startswith("apex.live.") for m in imported), (rel, imported)
        assert not (imported & {
            "requests", "urllib.request", "socket", "http.client", "subprocess",
            "ccxt", "web3", "eth_account", "solana", "solders", "importlib",
        }), (rel, imported)

    assert audit_live_lab_boundary(ROOT) == []


# ---------------------------------------------------------------------------
# 2. All 7 Live Venue Execution Rails (100% Disarmed by Default)
# ---------------------------------------------------------------------------


def test_seven_live_rails_catalog_exact_paths_envs_and_disarmed_default(matrix_snapshot, registry_snapshot):
    assert len(MATRIX.LIVE_EXECUTION_RAILS) == 7
    assert len(matrix_snapshot["live_rails"]) == 7
    assert len(registry_snapshot["live_execution_rails"]) == 7

    got = [
        (r["rail_id"], r["target_live_rail_module"], r["target_arming_env"])
        for r in matrix_snapshot["live_rails"]
    ]
    assert tuple(got) == EXPECTED_SEVEN_RAILS

    for rail in matrix_snapshot["live_rails"]:
        assert rail["default_arming_value"] == "0"
        assert rail["default_arming_assignment"] == f"{rail['target_arming_env']}=0"
        assert rail["arming_state"] == "DISARMED_BY_DEFAULT"
        assert rail["live_rail_status"] == "LIVE_RAIL_BUILT_DISARMED"
        assert rail["lane"] == "LANE_B_LIVE_PATH"
        assert rail["active_strategy_count"] >= 1, f"Rail {rail['rail_id']} has zero active strategies"
        assert Decimal(rail["active_strategy_count_decimal"]) == Decimal(rail["active_strategy_count"])
        assert rail["owner_arming_gate"]

    assert matrix_snapshot["summary"]["live_rails_total_count"] == 7
    assert matrix_snapshot["summary"]["live_rails_covered_count"] == 7
    assert matrix_snapshot["summary"]["live_rails_disarmed_count"] == 7
    assert matrix_snapshot["summary"]["live_rails_disarmed_ratio"] == "1.0000"
    assert matrix_snapshot["summary"]["live_rails_disarmed_pct"] == "100.00"
    assert matrix_snapshot["summary"]["all_rails_disarmed_by_default"] is True


# ---------------------------------------------------------------------------
# 3. 100% Active Strategies Across All 10 Desks (Registry & Matrix)
# ---------------------------------------------------------------------------


def test_all_active_strategies_across_all_10_desks_bound_to_7_rails(registry_snapshot, matrix_snapshot):
    rs = registry_snapshot["summary"]
    ms = matrix_snapshot["summary"]

    # Wave 57: carry_exec/ws_book_cache honestly catalogued as SUPPORT_HELPER (73 active, 53 helpers, 23 retired = 149)
    # Wave 61: carry_exec/live_runner (PR-B8 Stage 2 daemon) catalogued as EXECUTION_PLUMBING helper (73 active, 54 helpers, 23 retired = 150)
    # Wave 62: counts come from the curated catalog itself (161 modules = 73 active + 65 helpers + 23 retired); every
    # scanned module must have a catalog row, so a new file fails here naming the row to add instead of moving a number.
    pins = USIA.catalog_derived_counts(ROOT)
    n_active = pins["active_strategy_count"]
    assert rs["total_modules"] == pins["total_modules"]
    assert rs["active_strategy_count"] == n_active
    assert rs["all_active_fully_covered"] is True
    assert rs["active_with_live_rail_count"] == n_active
    assert rs["active_missing_live_rail_count"] == 0
    assert rs["active_live_rail_coverage_pct"] == "100.00"
    assert rs["retired_permanently_count"] == pins["retired_permanently_count"] == 23
    assert rs["helper_only_count"] == pins["helper_only_count"]
    assert rs["live_rails_covered_count"] == 7
    assert rs["live_rails_total_count"] == 7
    assert rs["all_rails_disarmed_by_default"] is True
    assert USIA.verify_registry_snapshot(registry_snapshot) is True

    # Matrix matches registry 1:1
    assert ms["total_modules_count"] == pins["total_modules"]
    assert ms["active_strategies_count"] == n_active
    assert ms["active_with_live_rail_count"] == n_active
    assert ms["active_missing_live_rail_count"] == 0
    assert ms["active_live_rail_coverage_ratio"] == "1.0000"
    assert ms["active_live_rail_coverage_pct"] == "100.00"
    assert ms["zero_active_missing_live_rail"] is True
    assert ms["desks_total_count"] == 10
    assert ms["desks_fully_covered_count"] == 10
    assert ms["desks_covered_pct"] == "100.00"
    assert sum(ms["by_live_rail"].values()) == n_active
    assert all(v >= 1 for v in ms["by_live_rail"].values())

    # Every one of the 10 desks has >= 1 active strategy and 0 missing rails
    assert len(matrix_snapshot["desks"]) == 10
    for desk in matrix_snapshot["desks"]:
        assert desk["active_strategies"] >= 1, desk["desk_id"]
        assert desk["active_with_live_rail"] == desk["active_strategies"]
        assert desk["active_missing_live_rail"] == 0
        assert desk["active_live_rail_coverage_ratio"] == "1.0000"
        assert desk["active_live_rail_coverage_pct"] == "100.00"
        assert desk["arming_state"] == "DISARMED_BY_DEFAULT"
        assert len(desk["target_live_rail_ids"]) >= 1

    # Every active strategy in both registry and matrix has full 2-part readiness + rail metadata
    for source_name, rows in (("registry", registry_snapshot["strategies"]), ("matrix", matrix_snapshot["strategies"])):
        active_rows = [r for r in rows if r["is_active_strategy"]]
        assert len(active_rows) == n_active, source_name
        assert {r["strategy_id"] for r in active_rows} == set(pins["active_strategy_ids"]), source_name
        for row in active_rows:
            rid = row["target_live_rail_id"]
            assert rid in USIA.LIVE_RAIL_BY_ID, (source_name, row["strategy_id"])
            spec = USIA.LIVE_RAIL_BY_ID[rid]
            assert row["target_live_rail_module"] == spec.module_path
            assert row["target_arming_env"] == spec.arming_env
            assert row["live_rail_status"] == "LIVE_RAIL_BUILT_DISARMED"
            assert row["live_rail_status"] != "NO_LIVE_RAIL"
            assert row["quant_proof_gate"] in {"PROVEN_READY_FOR_OWNER_ARMING", "COLLECTING_FORWARD_PROOF"}
            assert row["arming_state"] == "DISARMED_BY_DEFAULT"
            assert row["live_order_capable"] is False

        helper_rows = [r for r in rows if r["lifecycle_status"] == USIA.STATUS_HELPER]
        assert len(helper_rows) == pins["helper_only_count"], source_name
        for row in helper_rows:
            assert row["live_rail_status"] == "HELPER_ONLY"
            assert row["quant_proof_gate"] == "NOT_APPLICABLE_HELPER"
            assert row["target_live_rail_id"] is None
            assert row["target_live_rail_module"] is None
            assert row["target_arming_env"] is None
            assert row["arming_state"] == "DISARMED_BY_DEFAULT"

    # Honest split: both PROVEN_READY_FOR_OWNER_ARMING and COLLECTING_FORWARD_PROOF are populated (no blanket inflation)
    assert ms["proven_ready_active_count"] >= 1
    assert ms["collecting_proof_active_count"] >= 1
    assert ms["proven_ready_active_count"] + ms["collecting_proof_active_count"] == n_active


# ---------------------------------------------------------------------------
# 4. 22/22 Families & 12/12 Master Stack Engines Parity & Binding
# ---------------------------------------------------------------------------


def test_all_22_families_parity_and_live_rail_binding(matrix_snapshot):
    families = matrix_snapshot["families"]
    assert len(families) == 22
    assert [f["family_id"] for f in families] == list(TLO.FAMILY_IDS)

    ms = matrix_snapshot["summary"]
    assert ms["families_total_count"] == 22
    assert ms["families_with_live_rail_count"] == 22
    assert ms["families_missing_live_rail_count"] == 0
    assert ms["families_live_rail_coverage_ratio"] == "1.0000"
    assert ms["families_live_rail_coverage_pct"] == "100.00"

    by_fid = {f["family_id"]: f for f in families}
    for fam in families:
        rid = fam["target_live_rail_id"]
        assert rid in USIA.LIVE_RAIL_BY_ID
        spec = USIA.LIVE_RAIL_BY_ID[rid]
        assert fam["target_live_rail_module"] == spec.module_path
        assert fam["target_arming_env"] == spec.arming_env
        assert fam["live_rail_status"] == "LIVE_RAIL_BUILT_DISARMED"
        assert fam["arming_state"] == "DISARMED_BY_DEFAULT"
        assert fam["live_order_capable"] is False

    # Polymarket is no longer NO_LIVE_RAIL; it binds cleanly to PREDICTION_MARKETS_WEATHER while staying honest on proof
    poly = by_fid["POLYMARKET_EVENT_ALPHA"]
    assert poly["target_live_rail_id"] == "PREDICTION_MARKETS_WEATHER"
    assert poly["target_live_rail_module"] == "apex/live/prediction_markets_exec.py"
    assert poly["target_arming_env"] == "APEX_PREDICTION_LIVE_ARMED"
    assert poly["live_rail_status"] == "LIVE_RAIL_BUILT_DISARMED"
    assert poly["quant_proof_gate"] == "COLLECTING_FORWARD_PROOF"

    # Sticky bleeder remains honestly marked RETIRED_FAILED_PROOF
    liq_reb = by_fid["LIQUIDATION_REBOUND"]
    assert liq_reb["sticky_bleeder_blocked"] is True
    assert liq_reb["quant_proof_gate"] == "RETIRED_FAILED_PROOF"


def test_all_12_master_stack_engines_parity_and_live_rail_binding(matrix_snapshot):
    bp = BLUEPRINT.build_max_profit_live_blueprint(ROOT, write=False)
    bp_engine_ids = [e["id"] for g in bp["groups"] for e in g["engines"]]
    assert len(bp_engine_ids) == 12

    engines = matrix_snapshot["master_engines"]
    assert len(engines) == 12
    assert [e["engine_id"] for e in engines] == bp_engine_ids

    ms = matrix_snapshot["summary"]
    assert ms["master_engines_total_count"] == 12
    assert ms["master_engines_with_live_rail_count"] == 12
    assert ms["master_engines_missing_live_rail_count"] == 0
    assert ms["master_engines_live_rail_coverage_ratio"] == "1.0000"
    assert ms["master_engines_live_rail_coverage_pct"] == "100.00"

    for eng in engines:
        rid = eng["target_live_rail_id"]
        assert rid in USIA.LIVE_RAIL_BY_ID
        spec = USIA.LIVE_RAIL_BY_ID[rid]
        assert eng["target_live_rail_module"] == spec.module_path
        assert eng["target_arming_env"] == spec.arming_env
        assert eng["live_rail_status"] == "LIVE_RAIL_BUILT_DISARMED"
        assert eng["quant_proof_gate"] in {"PROVEN_READY_FOR_OWNER_ARMING", "COLLECTING_FORWARD_PROOF"}
        assert eng["arming_state"] == "DISARMED_BY_DEFAULT"
        assert eng["live_order_capable"] is False


# ---------------------------------------------------------------------------
# 5. 100% Retired / Archived Proven Losers Stay Permanently Locked Out
# ---------------------------------------------------------------------------


def test_retired_proven_losers_remain_permanently_locked_out_of_live_arming(registry_snapshot, matrix_snapshot):
    reg_retired = [r for r in registry_snapshot["strategies"] if r["lifecycle_status"] == USIA.STATUS_CLOSED]
    assert len(reg_retired) == 23

    expected_estate_retired = [
        p.name for p in ESTATE_REGISTRY
        if p.status == ESTATE_RETIRED and p.kind in MATRIX.ESTATE_RETIRED_KINDS
    ]
    assert len(expected_estate_retired) == 31

    ret_block = matrix_snapshot["retired_permanently"]
    assert ret_block["resurrection_permitted"] is False
    assert ret_block["mapped_to_live_rail_count"] == 0
    assert ret_block["mapped_to_live_rail_count_decimal"] == "0"
    assert ret_block["universal_registry_retired_count"] == 23
    assert ret_block["estate_registry_retired_count"] == 31
    assert [r["strategy_id"] for r in ret_block["estate_registry_retired"]] == expected_estate_retired
    assert matrix_snapshot["summary"]["retired_never_resurrected"] is True

    for row in (*reg_retired, *ret_block["universal_registry_retired"], *ret_block["estate_registry_retired"]):
        assert row["live_rail_status"] == "RETIRED_PERMANENTLY"
        assert row["quant_proof_gate"] == "RETIRED_FAILED_PROOF"
        assert row["target_live_rail_id"] is None
        assert row["target_live_rail_module"] is None
        assert row["target_arming_env"] is None
        assert row["arming_state"] == "DISARMED_BY_DEFAULT"
        assert row["live_order_capable"] is False

    # Even if a caller spoofs an active lifecycle status for a known closed strategy ID, it stays RETIRED_PERMANENTLY!
    for closed_sid in (
        "strategies.carry_maker24",
        "strategies.carry_maker_bounded",
        "strategies.stopgrid",
        "gold_sar.engine",
        "strategies.hl_mm.policy",
        "throne.strategies.momentum_strategy",
    ):
        bound = USIA.resolve_strategy_live_rail_binding(
            strategy_id=closed_sid,
            lifecycle_status=USIA.STATUS_WRAPPER,
            desk=USIA.DESK_CARRY,
            primary_venues=("hyperliquid",),
            asset_class=USIA.AC_CRYPTO_PERP,
        )
        assert bound["live_rail_status"] == "RETIRED_PERMANENTLY", closed_sid
        assert bound["quant_proof_gate"] == "RETIRED_FAILED_PROOF", closed_sid
        assert bound["target_live_rail_id"] is None, closed_sid
        assert bound["target_arming_env"] is None, closed_sid


# ---------------------------------------------------------------------------
# 6. Dual-Seal SHA-256, Decimal Strings, Zero Floats, Tamper Rejection & Write
# ---------------------------------------------------------------------------


def test_dual_seal_decimal_strings_zero_floats_and_app_data_compatibility(matrix_snapshot, registry_snapshot):
    _assert_no_raw_floats(matrix_snapshot, "live_rail_promotion_matrix")
    _assert_no_raw_floats(registry_snapshot, "universal_strategy_registry")

    assert USIA.find_viewer_safety_violations(matrix_snapshot) == []
    assert USIA.find_viewer_safety_violations(registry_snapshot) == []

    # Dual seal: snapshot_sha256 == content_sha256, deterministic, verified by both module & apex/app/data._fe_seal_ok
    assert len(matrix_snapshot["snapshot_sha256"]) == 64
    assert matrix_snapshot["snapshot_sha256"] == matrix_snapshot["content_sha256"]
    assert MATRIX.verify_live_rail_matrix_snapshot(matrix_snapshot) is True
    assert APP_DATA._fe_seal_ok(matrix_snapshot) is True
    assert (
        MATRIX.build_live_rail_promotion_matrix_snapshot(ROOT)["snapshot_sha256"]
        == matrix_snapshot["snapshot_sha256"]
    )

    # Every entry in decimal_counts_and_ratios is an exact Decimal string
    dec_map = matrix_snapshot["summary"]["decimal_counts_and_ratios"]
    assert len(dec_map) >= 30
    for k, v in dec_map.items():
        assert isinstance(v, str), f"{k} must be Decimal string, got {type(v).__name__}"
        parsed = Decimal(v)
        assert parsed.is_finite(), f"{k} is not finite: {v!r}"
    assert dec_map["active_missing_live_rail_count"] == "0"
    assert dec_map["active_live_rail_coverage_ratio"] == "1.0000"
    assert dec_map["active_live_rail_coverage_pct"] == "100.00"
    assert dec_map["families_live_rail_coverage_ratio"] == "1.0000"
    assert dec_map["master_engines_live_rail_coverage_ratio"] == "1.0000"
    assert dec_map["live_rails_disarmed_ratio"] == "1.0000"
    assert dec_map["retired_universal_modules_count"] == "23"
    assert dec_map["retired_estate_registry_count"] == "31"
    assert dec_map["retired_mapped_to_live_rail_count"] == "0"


def test_tamper_rejection_and_malicious_resign_fail_closed(matrix_snapshot):
    # 1. Raw field edit without re-sign -> fail closed
    t1 = copy.deepcopy(matrix_snapshot)
    t1["summary"]["active_missing_live_rail_count"] = 1
    assert MATRIX.verify_live_rail_matrix_snapshot(t1) is False

    # 2. Mismatched dual seal (content_sha256 != snapshot_sha256) -> fail closed
    t2 = copy.deepcopy(matrix_snapshot)
    t2["content_sha256"] = "0" * 64
    assert MATRIX.verify_live_rail_matrix_snapshot(t2) is False

    # 3. Raw float injection -> fail closed
    t3 = copy.deepcopy(matrix_snapshot)
    t3["summary"]["active_live_rail_coverage_pct"] = 100.0
    assert MATRIX.verify_live_rail_matrix_snapshot(t3) is False

    # 4. Maliciously re-signed attempt to arm a rail -> fail closed
    t4 = copy.deepcopy(matrix_snapshot)
    t4["live_rails"][0]["arming_state"] = "ARMED"
    t4["live_rails"][0]["default_arming_value"] = "1"
    assert MATRIX.verify_live_rail_matrix_snapshot(_resign_matrix(t4)) is False

    # 5. Maliciously re-signed attempt to resurrect a retired strategy -> fail closed
    t5 = copy.deepcopy(matrix_snapshot)
    closed_row = next(s for s in t5["strategies"] if s["lifecycle_status"] == USIA.STATUS_CLOSED)
    closed_row["live_rail_status"] = "LIVE_RAIL_BUILT_DISARMED"
    closed_row["target_live_rail_id"] = "HL_UNIVERSAL_PERP_HIP3"
    closed_row["target_live_rail_module"] = "apex/live/hl_universal_router.py"
    closed_row["target_arming_env"] = "APEX_HL_UNIVERSAL_LIVE_ARMED"
    assert MATRIX.verify_live_rail_matrix_snapshot(_resign_matrix(t5)) is False

    # 6. Maliciously re-signed live_order_capable=True -> fail closed
    t6 = copy.deepcopy(matrix_snapshot)
    t6["live_order_capable"] = True
    assert MATRIX.verify_live_rail_matrix_snapshot(_resign_matrix(t6)) is False

    # 7. Maliciously re-signed viewer-safety leak (host path / URL) -> fail closed
    t7 = copy.deepcopy(matrix_snapshot)
    t7["families"][0]["honesty_note"] = "See https://evil.example/leak and C:\\Users\\Owner\\key"
    assert MATRIX.verify_live_rail_matrix_snapshot(_resign_matrix(t7)) is False

    # 8. Invalid non-mapping inputs -> fail closed
    assert MATRIX.verify_live_rail_matrix_snapshot("not-a-dict") is False  # type: ignore[arg-type]
    assert MATRIX.verify_live_rail_matrix_snapshot({}) is False


def test_atomic_write_roundtrip_mainnet_guard_synthetic_heuristics_and_cli(tmp_path: Path, capsys):
    # Safe atomic write to state/live_rail_promotion_matrix.json
    out_file = tmp_path / "state" / "live_rail_promotion_matrix.json"
    written = MATRIX.write_live_rail_promotion_matrix_snapshot(out_file, repo_root=ROOT)
    assert out_file.is_file()
    reloaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert reloaded == written
    assert MATRIX.verify_live_rail_matrix_snapshot(reloaded) is True

    # Hard refusal on state/mainnet writes
    with pytest.raises(MATRIX.LiveRailMatrixError) as exc:
        MATRIX.write_live_rail_promotion_matrix_snapshot(tmp_path / "state" / "mainnet" / "matrix.json", repo_root=ROOT)
    assert exc.value.code == "MAINNET_WRITE_FORBIDDEN"

    # Synthetic repo with freshly discovered heuristic modules still yields 0 missing live rails
    syn = tmp_path / "syn_repo"
    (syn / "apex" / "strategies").mkdir(parents=True)
    (syn / "apex" / "strategies" / "new_weather_alpha.py").write_text(
        '"""Weather prediction contract alpha."""\ndef signal():\n    return 1\n',
        encoding="utf-8",
    )
    (syn / "apex" / "strategies" / "new_option_skew.py").write_text(
        '"""Option vol surface skew signal."""\ndef signal():\n    return 1\n',
        encoding="utf-8",
    )
    syn_snap = MATRIX.build_live_rail_promotion_matrix_snapshot(syn)
    assert MATRIX.verify_live_rail_matrix_snapshot(syn_snap) is True
    assert syn_snap["summary"]["active_strategies_count"] == 2
    assert syn_snap["summary"]["active_missing_live_rail_count"] == 0
    syn_by_id = {s["strategy_id"]: s for s in syn_snap["strategies"]}
    assert syn_by_id["strategies.new_weather_alpha"]["target_live_rail_id"] == "PREDICTION_MARKETS_WEATHER"
    assert syn_by_id["strategies.new_option_skew"]["target_live_rail_id"] == "DERIBIT_OPTIONS_VOL_SURFACE"

    # CLI summary & --json modes
    assert MATRIX.main([]) == 0
    out_txt = capsys.readouterr().out
    assert "apex.live_rail_promotion_matrix.v1" in out_txt
    assert "missing=0" in out_txt
    assert "DISARMED_BY_DEFAULT" in out_txt

    assert MATRIX.main(["--json"]) == 0
    parsed_cli = json.loads(capsys.readouterr().out)
    assert MATRIX.verify_live_rail_matrix_snapshot(parsed_cli) is True
