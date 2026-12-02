import hashlib
import json
from decimal import Decimal
from pathlib import Path

import pytest

from apex.zero_collateral_golive_readiness import build_zero_collateral_golive_snapshot


NOW_MS = 1_796_003_600_000
ROOT = Path(__file__).resolve().parents[1]


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode()


def _write(directory, name, schema, seal, **fields):
    body = {"schema": schema, "paper_shadow_only": True, "live_order_capable": False, **fields}
    body[seal] = hashlib.sha256(_canonical(body)).hexdigest()
    (directory / f"{name}.json").write_bytes(_canonical(body))


def _build(state_dir, root=ROOT):
    return build_zero_collateral_golive_snapshot(repo_root=root, state_dir=state_dir, now_ms=NOW_MS)


def test_rollout_order_and_decimal_contract(tmp_path):
    snapshot = _build(tmp_path)
    assert snapshot["schema"] == "apex.zero_collateral_golive.v1"
    assert snapshot["target_control_center_version"] == "21.15.0"
    assert snapshot["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert snapshot["paper_shadow_only"] and snapshot["viewer_safe"]
    assert snapshot["live_order_capable"] is False
    assert snapshot["evidence_status"] == "OFFLINE_NO_SNAPSHOT"
    stages = [snapshot[key] for key in (
        "stage_1_zero_collateral", "stage_2_delta_neutral", "stage_3_high_alpha_directional",
    )]
    assert [len(rows) for rows in stages] == [7, 5, 3]
    assert [[row["system_id"][:4] for row in rows] for rows in stages] == [
        [f"ZC{i:02d}" for i in range(1, 8)], [f"DN{i:02d}" for i in range(1, 6)],
        [f"HA{i:02d}" for i in range(1, 4)],
    ]
    for row in stages[0]:
        assert row["capital_required_usd"] == Decimal("0")
        assert isinstance(row["capital_required_usd"], Decimal)
        assert isinstance(row["gas_only_usd"], Decimal)
        assert isinstance(row["readiness_score_pct"], Decimal)
        assert Decimal("0") <= row["readiness_score_pct"] < Decimal("100")
        assert row["live_data_or_rpc_connected"] != "VERIFIED_LIVE"
        assert row["exact_remaining_blockers"][0]["step"] == 1
    assert [step["step"] for step in snapshot["ordered_rollout_steps"]] == list(range(1, 9))
    assert [step["stage"] for step in snapshot["ordered_rollout_steps"][:3]] == [1, 2, 3]
    audit = snapshot["anti_self_sabotage_audit"]
    assert len(audit["HARD_LINES_NEVER_WEAKEN"]) == 5
    assert len(audit["SELF_SABOTAGE_FRICTION_IDENTIFIED"]) == 7
    unsigned = {key: value for key, value in snapshot.items() if key != "snapshot_sha256"}
    assert snapshot["snapshot_sha256"] == hashlib.sha256(_canonical(unsigned)).hexdigest()
    assert snapshot == _build(tmp_path)


def test_live_public_venue_measurements_cannot_verify_private_relay(tmp_path):
    _write(tmp_path, "venue_measurements", "apex.venue_measurements_live.v1", "snapshot_sha256",
           now_ms=NOW_MS - 1, data_origin="live_public", read_only_public_data=True,
           hl_stable_peg={"available": True, "data_origin": "live_public", "peg_deviation_bp": "-2.25",
                          "book_time_ms": NOW_MS - 1},
           upbit_kimchi={"available": True, "data_origin": "live_public", "premium_bp": "177.0501",
                         "hour_utc": "2026-11-30T00:00:00+00:00"})
    snapshot = _build(tmp_path)
    venue = snapshot["stage_2_delta_neutral"][3]["public_measurements"]
    assert venue["hl_peg_deviation_bp"] == Decimal("-2.25")
    assert venue["upbit_kimchi_premium_bp"] == Decimal("177.0501")
    assert venue["status"] == "VERIFIED_LIVE"
    assert all(row["live_data_or_rpc_connected"] != "VERIFIED_LIVE"
               for row in snapshot["stage_1_zero_collateral"])


def test_snapshot_allowlist_drops_untrusted_text_and_scripts_never_execute(tmp_path):
    root = tmp_path / "repository"
    state = tmp_path / "state"
    state.mkdir()
    wallet = "0x" + "a" * 40
    base58 = "So11111111111111111111111111111111111111112"
    samples = [wallet, base58, "https://rpc.example/?token=abc", r"C:\Users\Private\key.pem", "sk_live_example"]
    _write(state, "fleet_live_audit", "apex.fleet_live_audit.v1", "snapshot_sha256",
           now_ms=NOW_MS, data_origin="local_verified", host_path=samples[3],
           standalone_fleet={"bots": [{"bot_id": value, "posture": value} for value in samples]},
           rust_hot_path={"active_rust_kernels_count": samples[0], "hot_path_wired": "true"})
    core = root / "apex/live/stack_exec.py"
    core.parent.mkdir(parents=True)
    core.write_text("raise RuntimeError('source was executed')\n", encoding="utf-8")
    (state / "unrelated.json").write_text(json.dumps(samples), encoding="utf-8")
    wire = _canonical(_build(state, root)).decode()
    for sample in samples:
        assert sample not in wire


@pytest.mark.parametrize("bad_value", ["NaN", "Infinity", "1e99999", '"NaN"', "true"])
def test_nonfinite_or_invalid_measurements_never_pass(tmp_path, bad_value):
    file = tmp_path / "venue_measurements.json"
    _write(tmp_path, "venue_measurements", "apex.venue_measurements_live.v1", "snapshot_sha256",
           now_ms=NOW_MS, data_origin="live_public", read_only_public_data=True,
           upbit_kimchi={"available": True, "data_origin": "live_public", "premium_bp": "replace_me",
                         "hour_utc": "2026-11-30T00:00:00Z"})
    body = file.read_text().replace('"replace_me"', bad_value)
    file.write_text(body, encoding="utf-8")
    snapshot = _build(tmp_path)
    assert snapshot["source_evidence"]["venue_measurements"]["status"] == "UNVERIFIED"
    assert snapshot["stage_2_delta_neutral"][3]["public_measurements"]["upbit_kimchi_premium_bp"] is None


def test_sol_benchmark_and_locally_active_rust_are_not_production_wiring(tmp_path):
    # Without Node N-API loaded, Python core_bridge alone reports 0 active Solana AMM kernels
    _write(tmp_path, "fleet_live_audit", "apex.fleet_live_audit.v1", "snapshot_sha256",
           now_ms=NOW_MS, data_origin="local_verified",
           rust_hot_path={"active_rust_kernels_count": 13, "total_kernels_count": 13,
                          "solana_amm_active_count": 5, "node_napi_loaded": False, "hot_path_wired": False},
           operating_stance_summary={"hard_lines_all_enforced": True})
    _write(tmp_path, "solana_speed_stack", "apex.solana_speed_stack.v1", "content_sha256", now_ms=NOW_MS,
           drift_blocked_count=20, drift_executed_count=0, golden_replay_mismatches=0,
           kamino_real_flash_fee_bps="1", thirty_min_benchmark_gate={"verdict": "GO", "blockers": []})
    assert _build(tmp_path)["stage_1_zero_collateral"][1]["evidence"]["solana_amm_active_kernels"] == 0

    # Even with Node N-API loaded locally, hot_path_wired=False still blocks production readiness
    _write(tmp_path, "fleet_live_audit", "apex.fleet_live_audit.v1", "snapshot_sha256",
           now_ms=NOW_MS, data_origin="local_verified",
           rust_hot_path={"active_rust_kernels_count": 13, "total_kernels_count": 13,
                          "solana_amm_active_count": 5, "node_napi_loaded": True, "hot_path_wired": False},
           operating_stance_summary={"hard_lines_all_enforced": True})
    sol = _build(tmp_path)["stage_1_zero_collateral"][1]
    assert sol["evidence"]["active_rust_kernels"] == 13
    assert sol["evidence"]["solana_amm_active_kernels"] == 5
    assert sol["evidence"]["kamino_reported_flash_fee_bps"] == Decimal("1")
    assert sol["rust_or_fast_path_ready"] is False
    assert sol["live_data_or_rpc_connected"] != "VERIFIED_LIVE"


def test_stale_and_future_audits_cannot_clear_readiness(tmp_path):
    for at_ms in (NOW_MS + 1, NOW_MS - 86_400_001):
        _write(tmp_path, "fleet_live_audit", "apex.fleet_live_audit.v1", "snapshot_sha256",
               now_ms=at_ms, data_origin="local_verified", rust_hot_path={"hot_path_wired": True})
        result = _build(tmp_path)
        assert result["source_evidence"]["fleet_live_audit"]["status"] == "UNVERIFIED"
        assert not any(row["rust_or_fast_path_ready"] for row in result["stage_1_zero_collateral"])


def test_owner_review_readiness_is_per_system_and_independent_of_directional_proof(tmp_path):
    system_id = "ZC05_CLEAN_OFA_INTENT_SOLVER"
    receipt = {
        "observed_at_ms": NOW_MS - 1, "provenance": "OPERATOR_DRY_RUN", "disarmed": True,
        "production_fast_path_verified": True, "atomic_revert_verified": True, "hard_lines_verified": True,
        "runner_rpc_verified": True, "launch_prerequisites_verified": True, "dry_run_passed": True,
        "gas_reserve_verified": True,
    }
    fields = {"now_ms": NOW_MS, "data_origin": "local_verified",
              "operating_stance_summary": {"hard_lines_all_enforced": True},
              "launch_evidence": {system_id: receipt}}
    for observed_at_ms in (NOW_MS - 1, NOW_MS - 120_001):
        receipt["observed_at_ms"] = observed_at_ms
        _write(tmp_path, "fleet_live_audit", "apex.fleet_live_audit.v1", "snapshot_sha256", **fields)
        snapshot = _build(tmp_path)
        rows = snapshot["stage_1_zero_collateral"]
        ready = [row for row in rows if row["current_live_state"] == "DISARMED_READY_FOR_OWNER_APPROVAL"]
        if observed_at_ms == NOW_MS - 1:
            assert [row["system_id"] for row in ready] == [system_id]
            assert ready[0]["readiness_score_pct"] == Decimal("100")
            assert ready[0]["live_data_or_rpc_connected"] == "VERIFIED_LIVE"
            assert len(ready[0]["exact_remaining_blockers"]) == 1
            assert "explicit owner approval" in ready[0]["exact_remaining_blockers"][0]["action"]
        else:
            assert not ready
        assert snapshot["stage_3_high_alpha_directional"][1]["promotion_status"] == "UNVERIFIED"
        assert snapshot["live_order_capable"] is False


def test_research_artifacts_report_causal_and_oos_evidence_without_approving_promotion(tmp_path):
    proof = {"causal_invariant_holds": True, "negative_control_detects_lookahead": True, "prefix_sha256": "a" * 64}
    _write(tmp_path, "max_profit_cherry_pick", "apex.max_profit_cherry_pick.v1", "snapshot_sha256",
           as_of_ms=NOW_MS - 90_000_000, data_origin="LOCAL_REAL_PARQUET", causality_proof=proof,
           window={"fold_count": 17}, overfit_audit={"cscv_pbo": "0.2", "firm_trial_dsr": "0.97"},
           portfolios={"P2_OOS_CHERRY_PICKED_ALPHA_1X": {"oos_sharpe": "1.25"}})
    _write(tmp_path, "strategy_performance_ledger", "apex.strategy_performance_ledger.v1", "snapshot_sha256",
           as_of_ms=NOW_MS, data_origin="LOCAL_PARQUET", causality_proof=proof)
    research = _build(tmp_path)["stage_3_high_alpha_directional"][1]["research_evidence"]
    assert research["cherry_pick_prefix_proof_reported"] and research["ledger_prefix_proof_reported"]
    assert research["cherry_pick_real_parquet"] and research["ledger_real_parquet"]
    assert research["reported_cscv_pbo"] == Decimal("0.2")
    assert research["reported_firm_trial_dsr"] == Decimal("0.97")
    assert research["reported_oos_sharpe"] == Decimal("1.25")
    assert research["purged_fold_count_reported"] == 17
    assert research["purged_oos_dsr_and_pbo_promotion_proof"] == "UNVERIFIED"


def test_registry_routes_atomic_and_directional_research_and_retains_archives(tmp_path):
    paths = {
        "apex/strategies/flashloan_arb.py": "UPGRADED_VIA_UNIVERSAL_WRAPPER",
        "apex/strategies/spot_perp_basis.py": "CLOSED_FAILED_ARCHIVED",
        "apex/alpha/intraday_breadth_engine.py": "UPGRADED_NATIVE_HOOK",
        "../private/key.py": "UPGRADED_NATIVE_HOOK",
    }
    _write(tmp_path, "universal_strategy_registry", "apex.universal_strategy_registry.v1", "snapshot_sha256",
           as_of_ms=NOW_MS, summary={"total_modules": len(paths)},
           strategies=[{"module_path": path, "lifecycle_status": status} for path, status in paths.items()])
    inventory = _build(tmp_path)["estate_inventory"]
    assert inventory["registry_modules_present"] == 3
    rows = [inventory["strategy_index"][hashlib.sha256(path.encode()).hexdigest()] for path in list(paths)[:3]]
    assert [row["rollout_stage"] for row in rows] == [1, 2, 3]
    assert rows[1]["disposition"] == "ARCHIVED_REQUIRES_REREGISTRATION"
    assert rows[2]["disposition"] == "STAGE_3_RESEARCH_QUEUE"


def test_linked_snapshot_is_rejected_even_when_its_contents_are_valid(tmp_path):
    _write(tmp_path, "fleet_live_audit", "apex.fleet_live_audit.v1", "snapshot_sha256", now_ms=NOW_MS)
    source = tmp_path / "fleet_live_audit.json"
    disallowed = tmp_path / ".env"
    source.rename(disallowed)
    source.hardlink_to(disallowed)
    evidence = _build(tmp_path)["source_evidence"]["fleet_live_audit"]
    assert evidence["status"] == "UNVERIFIED"
    assert evidence["reason"] == "INVALID_OR_UNREADABLE"
