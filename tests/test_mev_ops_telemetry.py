"""Unit and boundary tests for apex.mev_ops_telemetry (Wave 13-D, pure Lane A)."""
from __future__ import annotations

import ast
import copy
import json
from decimal import Decimal
from pathlib import Path

import pytest

from apex import mev_ops_telemetry as mot
from apex.mev_ops_telemetry import (
    EXPECTED_BYTECODE_SHA256,
    EXPECTED_LOCKED_FILE_COUNT,
    EXPECTED_MORPHO_MARKET_COUNT,
    GATE_FAIL,
    GATE_PASS,
    GATE_WARN,
    LIVE_ORDER_CAPABLE,
    MIN_LOCKED_FILE_COUNT,
    PAPER_SHADOW_ONLY,
    SCHEMA,
    VERDICT_BLOCKED,
    VERDICT_GO_LIVE_READY,
    VERDICT_SOAK_IN_PROGRESS,
    NonFiniteTelemetryError,
    TelemetryGateConfig,
    build_offline_sample_inputs,
    build_synthetic_run5_inputs,
    compute_decimal_percentile,
    evaluate_mev_ops_telemetry,
    load_mev_telemetry_dir,
    main,
    redact_telemetry_str,
    sanitize_telemetry_obj,
    verify_mev_dir,
    verify_telemetry_report,
)

NOW_UTC = "2026-11-29T12:00:00Z"
ROOT = Path(__file__).resolve().parents[1]


def _sample() -> dict:
    return copy.deepcopy(build_offline_sample_inputs(now_utc=NOW_UTC))


def _write_dir(tmp_path: Path, bundle: dict) -> Path:
    d = tmp_path / "mev_run"
    d.mkdir(parents=True, exist_ok=True)
    if bundle.get("keeper_status") is not None:
        (d / "keeper_status.json").write_text(json.dumps(bundle["keeper_status"]), encoding="utf-8")
    if bundle.get("breaker_state") is not None:
        (d / "breaker_state.json").write_text(json.dumps(bundle["breaker_state"]), encoding="utf-8")
    if bundle.get("ws_events") is not None:
        lines = [json.dumps(ev) for ev in bundle["ws_events"]]
        (d / "ws_events.jsonl").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    if bundle.get("launch_lock") is not None:
        (d / "launch_lock.json").write_text(json.dumps(bundle["launch_lock"]), encoding="utf-8")
    if bundle.get("halt_present"):
        (d / "HALT").write_text(bundle.get("halt_reason") or "HALT triggered\n", encoding="utf-8")
    return d


# ===========================================================================
# 1. Module Boundaries, Purity & Tamper-Evident Digest
# ===========================================================================


def test_module_flags_and_constants():
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert mot.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert SCHEMA == "apex.mev_ops_telemetry.v1"
    assert MIN_LOCKED_FILE_COUNT == 15
    assert EXPECTED_LOCKED_FILE_COUNT == 15
    assert EXPECTED_MORPHO_MARKET_COUNT == 12
    assert len(EXPECTED_BYTECODE_SHA256) == 64


def test_no_forbidden_imports_or_network_modules():
    src = (ROOT / "apex" / "mev_ops_telemetry.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden = {
        "apex.live",
        "requests",
        "httpx",
        "aiohttp",
        "socket",
        "http",
        "eth_account",
        "web3",
        "ccxt",
        "hyperliquid",
        "subprocess",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                for bad in forbidden:
                    assert alias.name != bad and not alias.name.startswith(bad + "."), alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for bad in forbidden:
                assert node.module != bad and not node.module.startswith(bad + "."), node.module
            assert node.module != "urllib.request"


def test_offline_sample_is_go_live_ready_and_digest_verifies():
    report = evaluate_mev_ops_telemetry(_sample(), now_utc=NOW_UTC)
    assert report["verdict"] == VERDICT_GO_LIVE_READY
    assert report["blockers"] == []
    assert report["warnings"] == []
    for gate in report["gates"].values():
        assert gate["status"] == GATE_PASS
    assert verify_telemetry_report(report) is True


def test_tampered_report_fails_digest_verification():
    report = evaluate_mev_ops_telemetry(_sample(), now_utc=NOW_UTC)
    tampered = copy.deepcopy(report)
    tampered["verdict"] = VERDICT_BLOCKED
    assert verify_telemetry_report(tampered) is False
    assert verify_telemetry_report({}) is False
    assert verify_telemetry_report({"content_sha256": "not-hex"}) is False


def test_decimal_percentile_exact_values():
    vals = [Decimal(100), Decimal(200), Decimal(300), Decimal(400), Decimal(500)]
    assert compute_decimal_percentile(vals, Decimal(0)) == Decimal(100)
    assert compute_decimal_percentile(vals, Decimal(50)) == Decimal(300)
    assert compute_decimal_percentile(vals, Decimal(100)) == Decimal(500)
    assert compute_decimal_percentile(vals, Decimal(25)) == Decimal(200)
    assert compute_decimal_percentile([Decimal("123.45")], Decimal(95)) == Decimal("123.45")


# ===========================================================================
# 2. Gate 1 — N+1 Latency Gate (PASS / WARN / FAIL boundaries)
# ===========================================================================


def test_gate1_latency_pass_clean():
    b = _sample()
    b["ws_events"] = [{"asOfUtc": NOW_UTC, "latencyMs": 150, "rpcOk": True} for _ in range(50)]
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g1 = r["gates"]["n_plus_1_latency"]
    assert g1["status"] == GATE_PASS
    assert g1["p50_ms"] == "150.00"
    assert g1["p95_ms"] == "150.00"
    assert g1["p99_ms"] == "150.00"
    assert r["verdict"] == VERDICT_GO_LIVE_READY


def test_gate1_latency_warn_band_p50():
    b = _sample()
    b["ws_events"] = [{"asOfUtc": NOW_UTC, "latencyMs": 350, "rpcOk": True} for _ in range(40)]
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g1 = r["gates"]["n_plus_1_latency"]
    assert g1["status"] == GATE_WARN
    assert any("LATENCY_NEAR_CEILING" in w for w in g1["warnings"])
    assert r["verdict"] == VERDICT_GO_LIVE_READY


def test_gate1_latency_warn_band_p95_just_below_850():
    b = _sample()
    # 90 samples at 200ms, 10 samples at 849ms -> p50=200ms, p95=849ms (< 850ms)
    b["ws_events"] = [
        {"asOfUtc": NOW_UTC, "latencyMs": 200 if i < 90 else 849, "rpcOk": True}
        for i in range(100)
    ]
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g1 = r["gates"]["n_plus_1_latency"]
    assert g1["status"] == GATE_WARN
    assert Decimal(g1["p95_ms"]) < Decimal("850")
    assert r["verdict"] == VERDICT_GO_LIVE_READY


def test_gate1_latency_fail_p50_at_exact_400ms_boundary():
    b = _sample()
    b["ws_events"] = [{"asOfUtc": NOW_UTC, "latencyMs": 400, "rpcOk": True} for _ in range(20)]
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g1 = r["gates"]["n_plus_1_latency"]
    assert g1["status"] == GATE_FAIL
    assert any("LATENCY_P50_EXCEEDED" in x for x in g1["blockers"])
    assert r["verdict"] == VERDICT_BLOCKED


def test_gate1_latency_fail_p95_at_exact_850ms_boundary():
    b = _sample()
    b["ws_events"] = [
        {"asOfUtc": NOW_UTC, "latencyMs": 200 if i < 90 else 850, "rpcOk": True}
        for i in range(100)
    ]
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g1 = r["gates"]["n_plus_1_latency"]
    assert g1["status"] == GATE_FAIL
    assert any("LATENCY_P95_EXCEEDED" in x for x in g1["blockers"])
    assert r["verdict"] == VERDICT_BLOCKED


def test_gate1_latency_fallback_to_keeper_status_samples():
    b = _sample()
    b["ws_events"] = []
    b["keeper_status"]["latencySamplesMs"] = [110, 140, 180, 210, 260]
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g1 = r["gates"]["n_plus_1_latency"]
    assert g1["status"] == GATE_PASS
    assert g1["sample_count"] == 5
    assert g1["p50_ms"] == "180.00"


def test_gate1_latency_no_samples_fails_closed():
    b = _sample()
    b["ws_events"] = []
    b["keeper_status"].pop("latencyMs", None)
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["gates"]["n_plus_1_latency"]["status"] == GATE_FAIL
    assert "NO_LATENCY_SAMPLES" in r["blockers"]
    assert r["verdict"] == VERDICT_BLOCKED


def test_gate1_negative_latency_fails_closed():
    b = _sample()
    b["ws_events"] = [{"asOfUtc": NOW_UTC, "latencyMs": -5, "rpcOk": True}]
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["verdict"] == VERDICT_BLOCKED
    assert any("TELEMETRY_SCHEMA_ERROR" in x for x in r["blockers"])


# ===========================================================================
# 3. Gate 2 — RPC Reliability Gate (PASS / WARN / FAIL + Home-PC Dropout)
# ===========================================================================


def test_gate2_rpc_pass_at_99_5_percent():
    b = _sample()
    b["keeper_status"]["scans"] = 200
    b["keeper_status"]["failedScans"] = 1
    b["ws_events"] = [
        {"asOfUtc": NOW_UTC, "latencyMs": 150, "rpcOk": i != 0}
        for i in range(200)
    ]
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g2 = r["gates"]["rpc_reliability"]
    assert g2["status"] == GATE_PASS
    assert g2["rpc_success_pct"] == "99.50"


def test_gate2_rpc_warn_at_exact_99_0_percent_floor():
    b = _sample()
    b["keeper_status"]["scans"] = 100
    b["keeper_status"]["failedScans"] = 1
    b["ws_events"] = [
        {"asOfUtc": NOW_UTC, "latencyMs": 150, "rpcOk": i != 0}
        for i in range(100)
    ]
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g2 = r["gates"]["rpc_reliability"]
    assert g2["status"] == GATE_WARN
    assert g2["rpc_success_pct"] == "99.00"
    assert any("RPC_SUCCESS_RATE_NEAR_FLOOR" in w for w in g2["warnings"])
    assert r["verdict"] == VERDICT_GO_LIVE_READY


def test_gate2_rpc_fail_at_98_9_percent():
    b = _sample()
    b["keeper_status"]["scans"] = 1000
    b["keeper_status"]["failedScans"] = 11
    b["ws_events"] = [
        {"asOfUtc": NOW_UTC, "latencyMs": 150, "rpcOk": i >= 11}
        for i in range(1000)
    ]
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g2 = r["gates"]["rpc_reliability"]
    assert g2["status"] == GATE_FAIL
    assert g2["rpc_success_pct"] == "98.90"
    assert g2["home_pc_dropout_detected"] is False
    assert any("RPC_SUCCESS_RATE_BELOW_FLOOR" in x for x in g2["blockers"])
    assert r["verdict"] == VERDICT_BLOCKED


def test_gate2_rpc_home_pc_50_percent_dropout_flagged_blocked():
    b = _sample()
    b["keeper_status"]["scans"] = 100
    b["keeper_status"]["failedScans"] = 50
    b["ws_events"] = [
        {"asOfUtc": NOW_UTC, "latencyMs": 150, "rpcOk": i >= 50}
        for i in range(100)
    ]
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g2 = r["gates"]["rpc_reliability"]
    assert g2["status"] == GATE_FAIL
    assert g2["home_pc_dropout_detected"] is True
    assert any("HOME_PC_RPC_DROPOUT" in x for x in g2["blockers"])
    assert r["verdict"] == VERDICT_BLOCKED


def test_gate2_ws_reconnects_and_reason_distribution():
    b = _sample()
    b["ws_events"].extend([{"asOfUtc": NOW_UTC, "event": "ws_reconnect"} for _ in range(12)])
    b["ws_events"].append(
        {"asOfUtc": NOW_UTC, "latencyMs": 160, "rpcOk": True, "revertReason": "InsufficientProfit"}
    )
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g2 = r["gates"]["rpc_reliability"]
    assert g2["ws_reconnects"] == 12
    assert g2["status"] == GATE_WARN
    assert any("WS_RECONNECTS_ELEVATED" in w for w in g2["warnings"])
    assert g2["revert_skip_reasons"]["InsufficientProfit"] == 1


def test_gate2_zero_scans_fails_closed():
    b = _sample()
    b["ws_events"] = []
    b["keeper_status"]["scans"] = 0
    b["keeper_status"]["failedScans"] = 0
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["gates"]["rpc_reliability"]["status"] == GATE_FAIL
    assert "NO_SCAN_SAMPLES" in r["blockers"]
    assert r["verdict"] == VERDICT_BLOCKED


# ===========================================================================
# 4. Gate 3 — Pool & WOOFi Coverage Gate
# ===========================================================================


def test_gate3_pool_and_woofi_100_percent_pass():
    r = evaluate_mev_ops_telemetry(_sample(), now_utc=NOW_UTC)
    g3 = r["gates"]["pool_woofi_coverage"]
    assert g3["status"] == GATE_PASS
    assert g3["configured_pools"] == 24
    assert g3["healthy_pools"] == 24
    assert g3["skipped_pools"] == 0
    assert g3["pool_coverage_ratio"] == "1.0000"
    assert g3["woofi_configured"] == 2
    assert g3["woofi_healthy"] == 2
    assert g3["woofi_coverage_ratio"] == "1.0000"


def test_gate3_rejected_pool_blocks():
    b = _sample()
    b["keeper_status"]["rejectedPools"] = [{"label": "kitten_WHYPE_USDC", "reasons": ["callback mismatch"]}]
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g3 = r["gates"]["pool_woofi_coverage"]
    assert g3["status"] == GATE_FAIL
    assert g3["skipped_pools"] == 1
    assert "kitten_WHYPE_USDC" in g3["skipped_pool_labels"]
    assert any("POOL_COVERAGE_INCOMPLETE" in x for x in g3["blockers"])
    assert r["verdict"] == VERDICT_BLOCKED


def test_gate3_inline_unhealthy_pool_blocks():
    b = _sample()
    b["keeper_status"]["pools"][0]["ok"] = False
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g3 = r["gates"]["pool_woofi_coverage"]
    assert g3["status"] == GATE_FAIL
    assert g3["healthy_pools"] == 23
    assert g3["skipped_pools"] == 1
    assert r["verdict"] == VERDICT_BLOCKED


def test_gate3_woofi_skipped_pool_blocks():
    b = _sample()
    b["keeper_status"]["woofiPools"][1]["ok"] = False
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g3 = r["gates"]["pool_woofi_coverage"]
    assert g3["status"] == GATE_FAIL
    assert g3["woofi_skipped"] == 1
    assert any("WOOFI_COVERAGE_INCOMPLETE" in x for x in g3["blockers"])
    assert r["verdict"] == VERDICT_BLOCKED


def test_gate3_zero_pools_fails_closed():
    b = _sample()
    b["keeper_status"]["pools"] = []
    b["keeper_status"]["rejectedPools"] = []
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["gates"]["pool_woofi_coverage"]["status"] == GATE_FAIL
    assert "NO_HEALTHY_POOLS" in r["blockers"]


# ===========================================================================
# 5. Gate 4 — Lending Book Indexing Gate (Morpho 12/12 & HyperLend tiers)
# ===========================================================================


def test_gate4_morpho_12_of_12_and_hyperlend_full_history_pass():
    r = evaluate_mev_ops_telemetry(_sample(), now_utc=NOW_UTC)
    g4 = r["gates"]["lending_book_indexing"]
    assert g4["status"] == GATE_PASS
    assert g4["morpho_markets_total"] == 12
    assert g4["morpho_markets_reconciled"] == 12
    assert g4["morpho_min_coverage"] == "1.0000"
    assert g4["morpho_all_reconciled"] is True
    assert g4["hyperlend_borrowers_tracked"] == 1840
    assert g4["hyperlend_backfill_tier"] == "FULL_HISTORY"


def test_gate4_morpho_11_of_12_blocks():
    b = _sample()
    b["keeper_status"]["morphoScanner"]["markets"].pop()
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g4 = r["gates"]["lending_book_indexing"]
    assert g4["status"] == GATE_FAIL
    assert any("MORPHO_MARKET_COUNT_INCOMPLETE" in x for x in g4["blockers"])
    assert r["verdict"] == VERDICT_BLOCKED


def test_gate4_morpho_coverage_below_1_0000_blocks():
    b = _sample()
    b["keeper_status"]["morphoScanner"]["markets"][3]["coverage"] = 0.9999
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g4 = r["gates"]["lending_book_indexing"]
    assert g4["status"] == GATE_FAIL
    assert g4["morpho_min_coverage"] == "0.9999"
    assert any("MORPHO_COVERAGE_INCOMPLETE" in x for x in g4["blockers"])
    assert r["verdict"] == VERDICT_BLOCKED


def test_gate4_morpho_shares_not_reconciled_blocks():
    b = _sample()
    b["keeper_status"]["morphoScanner"]["markets"][0]["sharesReconciled"] = False
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g4 = r["gates"]["lending_book_indexing"]
    assert g4["status"] == GATE_FAIL
    assert g4["morpho_all_reconciled"] is False
    assert any("MORPHO_SHARES_UNRECONCILED" in x for x in g4["blockers"])
    assert r["verdict"] == VERDICT_BLOCKED


def test_gate4_morpho_disabled_market_blocks():
    b = _sample()
    b["keeper_status"]["morphoScanner"]["disabled"] = [{"label": "UBTC/USDC@0.77", "reason": "oracle revert"}]
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["gates"]["lending_book_indexing"]["status"] == GATE_FAIL
    assert any("MORPHO_MARKETS_DISABLED" in x for x in r["blockers"])


def test_gate4_morpho_missing_scanner_blocks():
    b = _sample()
    b["keeper_status"].pop("morphoScanner", None)
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["gates"]["lending_book_indexing"]["status"] == GATE_FAIL
    assert "MORPHO_SCANNER_MISSING" in r["blockers"]


def test_gate4_hyperlend_shallow_backfill_under_500_warns():
    b = _sample()
    b["keeper_status"]["borrowersTracked"] = 499
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g4 = r["gates"]["lending_book_indexing"]
    assert g4["status"] == GATE_WARN
    assert g4["hyperlend_backfill_tier"] == "SHALLOW_BACKFILL"
    assert any("HYPERLEND_SHALLOW_BACKFILL" in w for w in g4["warnings"])


def test_gate4_hyperlend_partial_history_500_to_1499_passes():
    b = _sample()
    b["keeper_status"]["borrowersTracked"] = 500
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g4 = r["gates"]["lending_book_indexing"]
    assert g4["status"] == GATE_PASS
    assert g4["hyperlend_backfill_tier"] == "PARTIAL_HISTORY"

    b["keeper_status"]["borrowersTracked"] = 1499
    r2 = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r2["gates"]["lending_book_indexing"]["hyperlend_backfill_tier"] == "PARTIAL_HISTORY"


def test_gate4_hyperlend_full_history_at_1500_boundary():
    b = _sample()
    b["keeper_status"]["borrowersTracked"] = 1500
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g4 = r["gates"]["lending_book_indexing"]
    assert g4["status"] == GATE_PASS
    assert g4["hyperlend_backfill_tier"] == "FULL_HISTORY"


def test_gate4_hyperlend_zero_borrowers_blocks():
    b = _sample()
    b["keeper_status"]["borrowersTracked"] = 0
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g4 = r["gates"]["lending_book_indexing"]
    assert g4["status"] == GATE_FAIL
    assert g4["hyperlend_backfill_tier"] == "UNINDEXED"
    assert any("HYPERLEND_BORROWERS_UNINDEXED" in x for x in g4["blockers"])


# ===========================================================================
# 6. Gate 5 — Breaker, Gas Runway & Launch Lock Gate
# ===========================================================================


def test_gate5_rolling_revert_gas_exact_5_usd_ceiling_blocks():
    b = _sample()
    b["breaker_state"]["rolling1hRevertGasUsd"] = "5.00"
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g5 = r["gates"]["breaker_gas_runway"]
    assert g5["status"] == GATE_FAIL
    assert any("ROLLING_REVERT_GAS_HALT_EXCEEDED" in x for x in g5["blockers"])
    assert r["verdict"] == VERDICT_BLOCKED


def test_gate5_rolling_revert_gas_warn_at_4_99_usd():
    b = _sample()
    b["breaker_state"]["rolling1hRevertGasUsd"] = "4.99"
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g5 = r["gates"]["breaker_gas_runway"]
    assert g5["status"] == GATE_WARN
    assert any("ROLLING_REVERT_GAS_HIGH" in w for w in g5["warnings"])
    assert r["verdict"] == VERDICT_GO_LIVE_READY


def test_gate5_rolling_revert_gas_computed_from_revert_history_window():
    b = _sample()
    b["breaker_state"].pop("rolling1hRevertGasUsd")
    b["breaker_state"]["revertHistory"] = [
        {"timestampUtc": "2026-11-29T10:30:00Z", "gasUsd": "9.99"},  # outside 1h window
        {"timestampUtc": "2026-11-29T11:30:00Z", "gasUsd": "2.60"},
        {"timestampUtc": "2026-11-29T11:55:00Z", "gasUsd": "2.50"},
    ]
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g5 = r["gates"]["breaker_gas_runway"]
    assert g5["rolling_1h_revert_gas_usd"] == "5.10"
    assert g5["status"] == GATE_FAIL
    assert any("ROLLING_REVERT_GAS_HALT_EXCEEDED" in x for x in g5["blockers"])


def test_gate5_operator_balance_floor_and_warn_boundaries():
    # Below 0.15 HYPE -> FAIL
    b1 = _sample()
    b1["breaker_state"]["operatorBalanceHype"] = "0.1499"
    b1["keeper_status"]["operatorBalanceHype"] = "0.1499"
    r1 = evaluate_mev_ops_telemetry(b1, now_utc=NOW_UTC)
    assert r1["gates"]["breaker_gas_runway"]["status"] == GATE_FAIL
    assert any("OPERATOR_BALANCE_BELOW_FLOOR" in x for x in r1["blockers"])

    # Exact 0.15 HYPE -> WARN (< 0.50 runway)
    b2 = _sample()
    b2["breaker_state"]["operatorBalanceHype"] = "0.1500"
    b2["keeper_status"]["operatorBalanceHype"] = "0.1500"
    r2 = evaluate_mev_ops_telemetry(b2, now_utc=NOW_UTC)
    assert r2["gates"]["breaker_gas_runway"]["status"] == GATE_WARN
    assert any("OPERATOR_BALANCE_LOW_RUNWAY" in w for w in r2["warnings"])
    assert r2["verdict"] == VERDICT_GO_LIVE_READY

    # 0.4999 HYPE -> WARN
    b3 = _sample()
    b3["breaker_state"]["operatorBalanceHype"] = "0.4999"
    b3["keeper_status"]["operatorBalanceHype"] = "0.4999"
    r3 = evaluate_mev_ops_telemetry(b3, now_utc=NOW_UTC)
    assert r3["gates"]["breaker_gas_runway"]["status"] == GATE_WARN

    # Exact 0.50 HYPE -> PASS
    b4 = _sample()
    b4["breaker_state"]["operatorBalanceHype"] = "0.5000"
    b4["keeper_status"]["operatorBalanceHype"] = "0.5000"
    r4 = evaluate_mev_ops_telemetry(b4, now_utc=NOW_UTC)
    assert r4["gates"]["breaker_gas_runway"]["status"] == GATE_PASS


def test_gate5_active_cooldown_blocks_and_expired_cooldown_passes():
    b_active = _sample()
    b_active["breaker_state"]["cooldownUntilUtc"] = "2026-11-29T12:05:00Z"
    r_active = evaluate_mev_ops_telemetry(b_active, now_utc=NOW_UTC)
    assert r_active["gates"]["breaker_gas_runway"]["cooldown_active"] is True
    assert any("BREAKER_COOLDOWN_ACTIVE" in x for x in r_active["blockers"])
    assert r_active["verdict"] == VERDICT_BLOCKED

    b_expired = _sample()
    b_expired["breaker_state"]["cooldownUntilUtc"] = "2026-11-29T11:59:59Z"
    r_expired = evaluate_mev_ops_telemetry(b_expired, now_utc=NOW_UTC)
    assert r_expired["gates"]["breaker_gas_runway"]["cooldown_active"] is False
    assert r_expired["verdict"] == VERDICT_GO_LIVE_READY


def test_gate5_consecutive_reverts_warn_and_trip():
    b_warn = _sample()
    b_warn["breaker_state"]["consecutiveReverts"] = 2
    r_warn = evaluate_mev_ops_telemetry(b_warn, now_utc=NOW_UTC)
    assert r_warn["gates"]["breaker_gas_runway"]["status"] == GATE_WARN
    assert any("CONSECUTIVE_REVERTS_NONZERO" in w for w in r_warn["warnings"])

    b_trip = _sample()
    b_trip["breaker_state"]["consecutiveReverts"] = 3
    r_trip = evaluate_mev_ops_telemetry(b_trip, now_utc=NOW_UTC)
    assert r_trip["gates"]["breaker_gas_runway"]["status"] == GATE_FAIL
    assert any("CONSECUTIVE_REVERTS_TRIPPED" in x for x in r_trip["blockers"])


def test_gate5_daily_gas_budget_warn_and_exhausted():
    b_warn = _sample()
    b_warn["breaker_state"]["dailyGasWei"] = "420000000000000000"  # 0.42 HYPE (>= 80% of 0.50)
    r_warn = evaluate_mev_ops_telemetry(b_warn, now_utc=NOW_UTC)
    assert r_warn["gates"]["breaker_gas_runway"]["status"] == GATE_WARN
    assert any("DAILY_GAS_BUDGET_HIGH" in w for w in r_warn["warnings"])

    b_fail = _sample()
    b_fail["breaker_state"]["dailyGasWei"] = "500000000000000000"  # 0.50 HYPE
    r_fail = evaluate_mev_ops_telemetry(b_fail, now_utc=NOW_UTC)
    assert r_fail["gates"]["breaker_gas_runway"]["status"] == GATE_FAIL
    assert any("DAILY_GAS_BUDGET_EXHAUSTED" in x for x in r_fail["blockers"])


def test_gate5_halt_file_blocks_and_redacts_reason(tmp_path: Path):
    b = _sample()
    b["halt_present"] = True
    b["halt_reason"] = (
        "BREAKER tripped on https://user:pw@rpc.secret.io/v2/myapikey123456 at C:\\Users\\Admin\\mev_bot\\HALT"
    )
    d = _write_dir(tmp_path, b)
    r = verify_mev_dir(d, now_utc=NOW_UTC)
    g5 = r["gates"]["breaker_gas_runway"]
    assert g5["status"] == GATE_FAIL
    assert g5["halt_file_present"] is True
    assert any("HALT_FILE_PRESENT" in x for x in r["blockers"])
    serialized = json.dumps(r)
    assert "myapikey123456" not in serialized
    assert "user:pw" not in serialized
    assert "C:\\Users\\Admin" not in serialized
    assert "https://rpc.secret.io/***" in serialized


def test_gate5_corrupt_or_truncated_breaker_state_fails_closed(tmp_path: Path):
    b = _sample()
    d = _write_dir(tmp_path, b)
    # Truncated JSON on disk
    (d / "breaker_state.json").write_text('{"day": "2026-11-29", "consecutiveReverts": ', encoding="utf-8")
    r = verify_mev_dir(d, now_utc=NOW_UTC)
    g5 = r["gates"]["breaker_gas_runway"]
    assert g5["status"] == GATE_FAIL
    assert g5["breaker_state_valid"] is False
    assert any("BREAKER_STATE_CORRUPT" in x for x in r["blockers"])
    assert r["verdict"] == VERDICT_BLOCKED


def test_gate5_corrupt_breaker_non_dict_or_flagged_corrupt_blocks(tmp_path: Path):
    b = _sample()
    d = _write_dir(tmp_path, b)
    (d / "breaker_state.json").write_text("[]", encoding="utf-8")
    r = verify_mev_dir(d, now_utc=NOW_UTC)
    assert any("BREAKER_STATE_CORRUPT" in x for x in r["blockers"])

    b2 = _sample()
    b2["breaker_state"]["state"] = "CORRUPT"
    r2 = evaluate_mev_ops_telemetry(b2, now_utc=NOW_UTC)
    assert r2["gates"]["breaker_gas_runway"]["breaker_state_valid"] is False
    assert any("BREAKER_STATE_CORRUPT" in x for x in r2["blockers"])


def test_gate5_missing_breaker_state_fails_closed(tmp_path: Path):
    b = _sample()
    b["breaker_state"] = None
    d = _write_dir(tmp_path, b)
    r = verify_mev_dir(d, now_utc=NOW_UTC)
    assert r["gates"]["breaker_gas_runway"]["status"] == GATE_FAIL
    assert "BREAKER_STATE_MISSING" in r["blockers"]
    assert r["verdict"] == VERDICT_BLOCKED


def test_gate5_launch_lock_bytecode_mismatch_blocks():
    b = _sample()
    b["launch_lock"]["expectedBytecodeSha256"] = "0" * 64
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g5 = r["gates"]["breaker_gas_runway"]
    assert g5["status"] == GATE_FAIL
    assert g5["launch_lock_intact"] is False
    assert "LAUNCH_LOCK_BYTECODE_MISMATCH" in r["blockers"]


def test_gate5_launch_lock_file_count_mismatch_blocks():
    b = _sample()
    first_key = next(iter(b["launch_lock"]["files"]))
    b["launch_lock"]["files"].pop(first_key)
    b["launch_lock"]["lockedFileCount"] = 14
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g5 = r["gates"]["breaker_gas_runway"]
    assert g5["status"] == GATE_FAIL
    assert g5["launch_lock_intact"] is False
    assert any("LAUNCH_LOCK_FILE_COUNT_MISMATCH" in x for x in r["blockers"])


def test_gate5_real_repo_launch_lock_passes_verification(tmp_path: Path):
    b = _sample()
    b["launch_lock"] = None
    d = _write_dir(tmp_path, b)
    real_lock = ROOT / "mev_bot" / "launch_lock.json"
    assert real_lock.is_file()
    real_lock_data = json.loads(real_lock.read_text(encoding="utf-8"))
    sealed_count = len(real_lock_data["files"])
    assert sealed_count >= 16
    r = verify_mev_dir(d, launch_lock_path=real_lock, now_utc=NOW_UTC)
    g5 = r["gates"]["breaker_gas_runway"]
    assert g5["launch_lock_intact"] is True
    assert g5["observed_bytecode_sha256"] == EXPECTED_BYTECODE_SHA256
    assert g5["locked_file_count"] == sealed_count
    assert g5["locked_file_count"] >= MIN_LOCKED_FILE_COUNT
    assert r["verdict"] == VERDICT_GO_LIVE_READY


def test_gate5_launch_lock_15_and_16_files_pass_by_default():
    # 15-file pre-PR-M3 lock passes by default
    b15 = _sample()
    assert len(b15["launch_lock"]["files"]) == 15
    r15 = evaluate_mev_ops_telemetry(b15, now_utc=NOW_UTC)
    g5_15 = r15["gates"]["breaker_gas_runway"]
    assert g5_15["status"] == GATE_PASS
    assert g5_15["launch_lock_intact"] is True
    assert g5_15["locked_file_count"] == 15
    assert r15["verdict"] == VERDICT_GO_LIVE_READY

    # 16-file post-PR-M3 (PR #275) lock passes by default when lockedFileCount matches len(files)
    b16 = _sample()
    b16["launch_lock"]["files"]["mev_bot/felix_cdp_scanner.mjs"] = "a" * 64
    b16["launch_lock"]["lockedFileCount"] = 16
    r16 = evaluate_mev_ops_telemetry(b16, now_utc=NOW_UTC)
    g5_16 = r16["gates"]["breaker_gas_runway"]
    assert g5_16["status"] == GATE_PASS
    assert g5_16["launch_lock_intact"] is True
    assert g5_16["locked_file_count"] == 16
    assert r16["verdict"] == VERDICT_GO_LIVE_READY


def test_gate5_launch_lock_declared_count_mismatch_fails_closed():
    b = _sample()
    b["launch_lock"]["files"]["mev_bot/felix_cdp_scanner.mjs"] = "a" * 64
    # Declared count left at 15 while files has 16 entries -> must fail closed
    b["launch_lock"]["lockedFileCount"] = 15
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g5 = r["gates"]["breaker_gas_runway"]
    assert g5["status"] == GATE_FAIL
    assert g5["launch_lock_intact"] is False
    assert any("LAUNCH_LOCK_DECLARED_COUNT_MISMATCH" in x for x in r["blockers"])
    assert r["verdict"] == VERDICT_BLOCKED

    # Missing lockedFileCount also fails closed
    b_missing = _sample()
    b_missing["launch_lock"].pop("lockedFileCount")
    r_missing = evaluate_mev_ops_telemetry(b_missing, now_utc=NOW_UTC)
    assert r_missing["gates"]["breaker_gas_runway"]["launch_lock_intact"] is False
    assert r_missing["verdict"] == VERDICT_BLOCKED


def test_gate5_launch_lock_tampered_file_hash_fails_closed():
    b = _sample()
    first_key = next(iter(b["launch_lock"]["files"]))
    b["launch_lock"]["files"][first_key] = "not-a-valid-sha256"
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g5 = r["gates"]["breaker_gas_runway"]
    assert g5["status"] == GATE_FAIL
    assert g5["launch_lock_intact"] is False
    assert "LAUNCH_LOCK_INVALID_FILE_HASHES" in r["blockers"]
    assert r["verdict"] == VERDICT_BLOCKED


def test_gate5_explicit_expected_locked_file_count_enforces_exact_match():
    cfg_exact_15 = TelemetryGateConfig(expected_locked_file_count=15)

    # 15-file lock passes with exact=15
    r15 = evaluate_mev_ops_telemetry(_sample(), now_utc=NOW_UTC, config=cfg_exact_15)
    assert r15["gates"]["breaker_gas_runway"]["launch_lock_intact"] is True
    assert r15["verdict"] == VERDICT_GO_LIVE_READY

    # 16-file lock is rejected when explicit expected_locked_file_count=15 is configured
    b16 = _sample()
    b16["launch_lock"]["files"]["mev_bot/felix_cdp_scanner.mjs"] = "b" * 64
    b16["launch_lock"]["lockedFileCount"] = 16
    r16 = evaluate_mev_ops_telemetry(b16, now_utc=NOW_UTC, config=cfg_exact_15)
    g5 = r16["gates"]["breaker_gas_runway"]
    assert g5["status"] == GATE_FAIL
    assert g5["launch_lock_intact"] is False
    assert any("LAUNCH_LOCK_FILE_COUNT_MISMATCH: observed=16 expected=15" in x for x in r16["blockers"])
    assert r16["verdict"] == VERDICT_BLOCKED


# ===========================================================================
# 7. Gate 6 — Soak Duration & Visibility Gate + 3-State Verdict
# ===========================================================================


def test_gate6_soak_under_24h_with_clean_gates_returns_soak_in_progress():
    b = _sample()
    b["keeper_status"]["soakDurationHours"] = "23.99"
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g6 = r["gates"]["soak_duration_visibility"]
    assert g6["status"] == GATE_WARN
    assert g6["soak_complete"] is False
    assert r["blockers"] == []
    assert r["verdict"] == VERDICT_SOAK_IN_PROGRESS


def test_gate6_soak_at_exact_24h_boundary_is_go_live_ready():
    b = _sample()
    b["keeper_status"]["soakDurationHours"] = "24.00"
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g6 = r["gates"]["soak_duration_visibility"]
    assert g6["status"] == GATE_PASS
    assert g6["soak_complete"] is True
    assert r["verdict"] == VERDICT_GO_LIVE_READY


def test_gate6_soak_derived_from_started_at_utc():
    b = _sample()
    b["keeper_status"].pop("soakDurationHours")
    b["keeper_status"]["startedAtUtc"] = "2026-11-28T11:00:00Z"  # ~25h before NOW_UTC
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g6 = r["gates"]["soak_duration_visibility"]
    assert g6["soak_complete"] is True
    assert Decimal(g6["soak_uptime_hours"]) >= Decimal("24")
    assert r["verdict"] == VERDICT_GO_LIVE_READY


def test_gate6_soak_derived_from_ws_events_span():
    b = _sample()
    b["keeper_status"].pop("soakDurationHours")
    b["ws_events"][0]["asOfUtc"] = "2026-11-28T10:00:00Z"
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g6 = r["gates"]["soak_duration_visibility"]
    assert g6["soak_complete"] is True
    assert Decimal(g6["soak_uptime_hours"]) >= Decimal("25.9")


def test_gate6_clean_dry_run_observation_with_zero_simulated_capture_passes():
    b = _sample()
    b["keeper_status"]["totals"]["simulatedOpportunities"] = 0
    b["keeper_status"]["totals"]["wouldCaptureUsd"] = "0"
    for ev in b["ws_events"]:
        ev.pop("arbOpportunity", None)
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g6 = r["gates"]["soak_duration_visibility"]
    assert g6["status"] == GATE_PASS
    assert g6["visibility_mode"] == "CLEAN_DRY_RUN_OBSERVATION"
    assert r["verdict"] == VERDICT_GO_LIVE_READY


def test_gate6_unknown_soak_duration_blocks():
    b = _sample()
    b["keeper_status"].pop("soakDurationHours")
    b["ws_events"] = [{"latencyMs": 150, "rpcOk": True} for _ in range(10)]
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["gates"]["soak_duration_visibility"]["status"] == GATE_FAIL
    assert "SOAK_DURATION_UNKNOWN" in r["blockers"]
    assert r["verdict"] == VERDICT_BLOCKED


# ===========================================================================
# 8. Staleness, Future Skew, Corrupt JSON & NaN/Inf Fail-Closed Checks
# ===========================================================================


def test_stale_keeper_status_fails_closed():
    b = _sample()
    b["keeper_status"]["asOfUtc"] = "2026-11-29T11:54:00Z"  # 360s old > 300s default
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["verdict"] == VERDICT_BLOCKED
    assert any("STALE_KEEPER_STATUS" in x for x in r["blockers"])


def test_fresh_keeper_status_at_exact_300s_boundary_passes():
    b = _sample()
    b["keeper_status"]["asOfUtc"] = "2026-11-29T11:55:00Z"  # exactly 300.00s
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["status_age_seconds"] == "300.00"
    assert r["verdict"] == VERDICT_GO_LIVE_READY


def test_future_keeper_status_beyond_skew_fails_closed():
    b = _sample()
    b["keeper_status"]["asOfUtc"] = "2026-11-29T12:01:00Z"  # 60s in future > 30s skew
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["verdict"] == VERDICT_BLOCKED
    assert any("FUTURE_KEEPER_STATUS" in x for x in r["blockers"])


def test_missing_keeper_status_timestamp_fails_closed():
    b = _sample()
    b["keeper_status"].pop("asOfUtc")
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["verdict"] == VERDICT_BLOCKED
    assert "MISSING_STATUS_TIMESTAMP" in r["blockers"]


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf"), Decimal("NaN"), Decimal("Inf"), "NaN", "Infinity", "-inf"])
def test_nan_and_inf_rejected_in_injected_dict(bad_val):
    b = _sample()
    b["keeper_status"]["latencyMs"] = bad_val
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["verdict"] == VERDICT_BLOCKED
    assert any("TELEMETRY_NON_FINITE" in x for x in r["blockers"])


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_nan_and_inf_rejected_in_disk_json(tmp_path: Path, token: str):
    b = _sample()
    d = _write_dir(tmp_path, b)
    raw = (d / "keeper_status.json").read_text(encoding="utf-8")
    (d / "keeper_status.json").write_text(raw.replace('"latencyMs": 182', f'"latencyMs": {token}'), encoding="utf-8")
    r = verify_mev_dir(d, now_utc=NOW_UTC)
    assert r["verdict"] == VERDICT_BLOCKED
    assert any("TELEMETRY_NON_FINITE" in x for x in r["blockers"])


def test_nan_in_ws_events_jsonl_fails_closed(tmp_path: Path):
    b = _sample()
    d = _write_dir(tmp_path, b)
    with (d / "ws_events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write('{"asOfUtc": "2026-11-29T12:00:00Z", "latencyMs": NaN, "rpcOk": true}\n')
    r = verify_mev_dir(d, now_utc=NOW_UTC)
    assert r["verdict"] == VERDICT_BLOCKED
    assert any("TELEMETRY_NON_FINITE" in x for x in r["blockers"])


def test_corrupt_truncated_ws_events_line_fails_closed(tmp_path: Path):
    b = _sample()
    d = _write_dir(tmp_path, b)
    with (d / "ws_events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write('{"asOfUtc": "2026-11-29T12:00:00Z", "latencyMs": 120\n')
    r = verify_mev_dir(d, now_utc=NOW_UTC)
    assert r["verdict"] == VERDICT_BLOCKED
    assert any("WS_EVENTS_CORRUPT_LINES" in x for x in r["blockers"])


def test_missing_directory_fails_closed(tmp_path: Path):
    r = verify_mev_dir(tmp_path / "does_not_exist", now_utc=NOW_UTC)
    assert r["verdict"] == VERDICT_BLOCKED
    assert "KEEPER_STATUS_MISSING" in r["blockers"]
    assert "BREAKER_STATE_MISSING" in r["blockers"]
    assert "LAUNCH_LOCK_MISSING" in r["blockers"]


def test_boolean_rejected_where_numeric_expected():
    b = _sample()
    b["breaker_state"]["consecutiveReverts"] = True
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["verdict"] == VERDICT_BLOCKED
    assert any("BREAKER_STATE_CORRUPT" in x for x in r["blockers"])


# ===========================================================================
# 9. URL, Secret Key, Address & Windows/POSIX Path Redaction (Zero Leaks)
# ===========================================================================


def test_redact_rpc_urls_preserves_scheme_and_host_strips_credentials_and_path():
    raw = (
        "Failed on https://alice:superpass@hyper-tokyo.alchemy.com:8443/v2/secretApiKey98765?token=abc "
        "and wss://node.quiknode.pro/deadbeefcafebabe0123456789/ws."
    )
    redacted = redact_telemetry_str(raw)
    assert "https://hyper-tokyo.alchemy.com/***" in redacted
    assert "wss://node.quiknode.pro/***" in redacted
    assert "alice" not in redacted
    assert "superpass" not in redacted
    assert "secretApiKey98765" not in redacted
    assert "deadbeefcafebabe" not in redacted
    assert "token=abc" not in redacted


def test_redact_hex64_keys_and_hex40_addresses():
    fake_priv = "0x" + "ab" * 32
    fake_addr = "0x1234567890abcdef1234567890abcdef12345678"
    out = redact_telemetry_str(f"key={fake_priv} addr={fake_addr}")
    assert fake_priv not in out
    assert "abababab" not in out
    assert "0x[REDACTED_HEX64]" in out
    assert fake_addr not in out
    assert "0x1234...5678" in out


def test_redact_windows_and_posix_host_paths():
    raw = (
        "win=C:\\Users\\Haki\\Desktop\\apex\\mev_bot\\.env "
        "win_fwd=D:/Secrets/wallet/key.json "
        "unc=\\\\fileserver\\private\\keys.txt "
        "linux=/home/ubuntu/apex-mev/state/keeper.log "
        "mac=/Users/operator/Library/secrets "
        "root=/root/.ssh/id_ed25519 "
        "tilde=~/.config/mev/env"
    )
    out = redact_telemetry_str(raw)
    for forbidden in (
        "Haki",
        "Desktop",
        "Secrets",
        "fileserver",
        "ubuntu",
        "operator",
        ".ssh",
        ".config",
        "C:\\",
        "D:/",
        "/home/",
        "/Users/",
        "/root/",
    ):
        assert forbidden not in out, f"Leaked {forbidden!r} in {out!r}"
    assert out.count("<HOST_PATH>") == 7


def test_redact_bearer_api_tokens_and_pem_blocks():
    fake_bearer = "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig"
    fake_sk = "sk-live-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234"
    fake_pem = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0\n-----END PRIVATE KEY-----"
    out = redact_telemetry_str(f"{fake_bearer} | {fake_sk} | {fake_pem}")
    assert "eyJhbGci" not in out
    assert "ABCDEFGHIJKLMNOPQRSTUVWXYZ" not in out
    assert "MIIEvQIBADAN" not in out
    assert "Bearer [REDACTED]" in out
    assert "[REDACTED_TOKEN]" in out
    assert "[REDACTED_PEM]" in out


def test_redact_preserves_public_bytecode_sha256():
    out = redact_telemetry_str(f"sha={EXPECTED_BYTECODE_SHA256}")
    assert EXPECTED_BYTECODE_SHA256 in out


def test_sanitize_output_scrubs_every_field_in_full_report():
    b = _sample()
    secret_key = "0x" + "cd" * 32
    b["keeper_status"]["breaker"] = (
        f"ERR https://user:pw@rpc.private.jp/v2/my_secret_key_999 key={secret_key} /home/tokyo/mev/.env"
    )
    b["ws_events"][0]["rpcError"] = (
        "timeout at C:\\Users\\Trader\\apex\\mev_bot\\keeper.mjs wss://ws.private.jp/secret_path_777"
    )
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    raw_json = json.dumps(r)
    for leak in (
        "my_secret_key_999",
        "secret_path_777",
        "user:pw",
        "cdcdcdcd",
        "/home/tokyo",
        "C:\\Users\\Trader",
    ):
        assert leak not in raw_json, f"Secret leaked into output JSON: {leak}"
    assert "https://rpc.private.jp/***" in raw_json
    assert "wss://ws.private.jp/***" in raw_json


def test_sanitize_telemetry_obj_rejects_nonfinite():
    with pytest.raises(NonFiniteTelemetryError):
        sanitize_telemetry_obj({"x": float("nan")})
    with pytest.raises(NonFiniteTelemetryError):
        sanitize_telemetry_obj({"x": Decimal("Infinity")})


def test_env_and_key_files_in_mev_dir_are_never_read(tmp_path: Path):
    b = _sample()
    d = _write_dir(tmp_path, b)
    secret_marker = "SUPER_SECRET_NEVER_READ_99887766"
    (d / ".env").write_text(f"APEX_OPERATOR_KEY={secret_marker}\n", encoding="utf-8")
    (d / "operator.key").write_text(f"{secret_marker}\n", encoding="utf-8")
    r = verify_mev_dir(d, now_utc=NOW_UTC)
    assert r["verdict"] == VERDICT_GO_LIVE_READY
    assert secret_marker not in json.dumps(r)


def test_launch_lock_rejects_arbitrary_non_lock_filename(tmp_path: Path):
    b = _sample()
    d = _write_dir(tmp_path, b)
    env_file = d / ".env"
    env_file.write_text('{"expectedBytecodeSha256": "secret"}\n', encoding="utf-8")
    bundle = load_mev_telemetry_dir(d, launch_lock_path=env_file)
    assert bundle["artifact_states"]["launch_lock.json"] == "INVALID_FILENAME"
    assert bundle["launch_lock"] is None


# ===========================================================================
# 10. Run 5 Fixture Smoke Test (Real Repo Dir if Present, Else Synthetic)
# ===========================================================================


def test_synthetic_run5_home_pc_fixture_cleanly_returns_blocked():
    b = build_synthetic_run5_inputs(now_utc=NOW_UTC)
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["verdict"] == VERDICT_BLOCKED
    g1 = r["gates"]["n_plus_1_latency"]
    g2 = r["gates"]["rpc_reliability"]
    g3 = r["gates"]["pool_woofi_coverage"]
    g4 = r["gates"]["lending_book_indexing"]
    assert g1["status"] == GATE_FAIL
    assert Decimal(g1["p50_ms"]) == Decimal("26300.00")
    assert g2["status"] == GATE_FAIL
    assert g2["rpc_failure_pct"] == "50.70"
    assert g2["home_pc_dropout_detected"] is True
    assert any("HOME_PC_RPC_DROPOUT" in x for x in r["blockers"])
    assert any("LATENCY_P50_EXCEEDED" in x for x in r["blockers"])
    assert any("RPC_SUCCESS_RATE_BELOW_FLOOR" in x for x in r["blockers"])
    assert g3["status"] == GATE_FAIL
    assert g4["hyperlend_backfill_tier"] == "SHALLOW_BACKFILL"
    # Ensure host path in synthetic Run 5 rpcError was scrubbed
    assert "C:\\Users\\Operator" not in json.dumps(r)
    assert verify_telemetry_report(r) is True


def test_repo_run5_dir_smoke_if_present():
    run5_dir = ROOT / "state" / "paper" / "mev_bot_run5"
    if not run5_dir.is_dir():
        # Worktree has no untracked runtime state; verify synthetic Run 5 via disk roundtrip
        pytest.skip("state/paper/mev_bot_run5 not present in clean worktree (covered by synthetic Run 5 test)")
    r = verify_mev_dir(run5_dir, launch_lock_path=ROOT / "mev_bot" / "launch_lock.json")
    assert r["verdict"] in {VERDICT_BLOCKED, VERDICT_SOAK_IN_PROGRESS, VERDICT_GO_LIVE_READY}
    assert verify_telemetry_report(r) is True


# ===========================================================================
# 11. CLI Modes (--offline-sample, --mev-dir, --fail-on-blocked, atomic write)
# ===========================================================================


def test_cli_offline_sample_writes_valid_redacted_json(tmp_path: Path, capsys):
    out_file = tmp_path / "nested" / "mev_ops_telemetry.json"
    rc = main(["--offline-sample", "--out", str(out_file), "--now-utc", NOW_UTC])
    assert rc == 0
    assert out_file.is_file()
    written = json.loads(out_file.read_text(encoding="utf-8"))
    assert written["verdict"] == VERDICT_GO_LIVE_READY
    assert verify_telemetry_report(written) is True
    assert "secret_key_xyz" not in out_file.read_text(encoding="utf-8")
    stdout_obj = json.loads(capsys.readouterr().out)
    assert stdout_obj["verdict"] == VERDICT_GO_LIVE_READY
    assert stdout_obj["content_sha256"] == written["content_sha256"]


def test_cli_mev_dir_mode_and_fail_on_blocked(tmp_path: Path, capsys):
    d_good = _write_dir(tmp_path / "good", _sample())
    out_good = tmp_path / "out_good.json"
    rc_good = main(["--mev-dir", str(d_good), "--out", str(out_good), "--now-utc", NOW_UTC, "--fail-on-blocked"])
    assert rc_good == 0
    assert json.loads(out_good.read_text(encoding="utf-8"))["verdict"] == VERDICT_GO_LIVE_READY
    capsys.readouterr()

    d_bad = _write_dir(tmp_path / "bad", build_synthetic_run5_inputs(now_utc=NOW_UTC))
    out_bad = tmp_path / "out_bad.json"
    rc_bad = main(["--mev-dir", str(d_bad), "--out", str(out_bad), "--now-utc", NOW_UTC, "--fail-on-blocked"])
    assert rc_bad == 2
    assert json.loads(out_bad.read_text(encoding="utf-8"))["verdict"] == VERDICT_BLOCKED


def test_cli_full_json_stdout(capsys):
    rc = main(["--offline-sample", "--now-utc", NOW_UTC, "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == SCHEMA
    assert payload["verdict"] == VERDICT_GO_LIVE_READY
    assert verify_telemetry_report(payload) is True


# ===========================================================================
# 12. Additional Edge-Case & Custom Config Coverage (65+ tests total)
# ===========================================================================


@pytest.mark.parametrize(
    "p50,p95,expected",
    [
        (Decimal("100"), Decimal("200"), GATE_PASS),
        (Decimal("319.99"), Decimal("679.99"), GATE_PASS),
        (Decimal("320.00"), Decimal("500.00"), GATE_WARN),
        (Decimal("200.00"), Decimal("680.00"), GATE_WARN),
        (Decimal("399.99"), Decimal("849.99"), GATE_WARN),
        (Decimal("400.00"), Decimal("500.00"), GATE_FAIL),
        (Decimal("200.00"), Decimal("850.00"), GATE_FAIL),
    ],
)
def test_gate1_exact_boundary_matrix(p50: Decimal, p95: Decimal, expected: str):
    b = _sample()
    # 90 low samples at p50, 10 high samples at p95 -> exact p50 == low, exact p95 == high
    b["ws_events"] = [
        {"asOfUtc": NOW_UTC, "latencyMs": str(p50 if i < 90 else p95), "rpcOk": True}
        for i in range(100)
    ]
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["gates"]["n_plus_1_latency"]["status"] == expected


def test_gate4_morpho_index_errors_warns_when_12_of_12_reconciled():
    b = _sample()
    b["keeper_status"]["morphoScanner"]["indexErrors"] = 2
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    g4 = r["gates"]["lending_book_indexing"]
    assert g4["status"] == GATE_WARN
    assert any("MORPHO_INDEX_ERRORS_NONZERO" in w for w in g4["warnings"])


def test_gate5_keeper_status_breaker_string_blocks():
    b = _sample()
    b["keeper_status"]["breaker"] = "DAILY_GAS_BUDGET_SPENT"
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["gates"]["breaker_gas_runway"]["status"] == GATE_FAIL
    assert any("BREAKER_NOT_OK" in x for x in r["blockers"])


def test_gate5_missing_operator_balance_blocks():
    b = _sample()
    b["breaker_state"].pop("operatorBalanceHype", None)
    b["keeper_status"].pop("operatorBalanceHype", None)
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["gates"]["breaker_gas_runway"]["status"] == GATE_FAIL
    assert "OPERATOR_BALANCE_MISSING" in r["blockers"]


def test_gate5_tripped_breaker_flag_blocks():
    b = _sample()
    b["breaker_state"]["tripped"] = "TX_TIMEOUT stuck nonce"
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["gates"]["breaker_gas_runway"]["status"] == GATE_FAIL
    assert any("BREAKER_TRIPPED" in x for x in r["blockers"])


def test_gate5_negative_daily_gas_wei_marks_breaker_corrupt():
    b = _sample()
    b["breaker_state"]["dailyGasWei"] = "-100"
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["gates"]["breaker_gas_runway"]["breaker_state_valid"] is False
    assert any("BREAKER_STATE_CORRUPT" in x for x in r["blockers"])


def test_gate6_negative_soak_duration_blocks():
    b = _sample()
    b["keeper_status"]["soakDurationHours"] = "-1.5"
    r = evaluate_mev_ops_telemetry(b, now_utc=NOW_UTC)
    assert r["gates"]["soak_duration_visibility"]["status"] == GATE_FAIL
    assert any("SOAK_DURATION_NEGATIVE" in x for x in r["blockers"])


def test_custom_gate_config_override():
    cfg = TelemetryGateConfig(soak_min_hours=Decimal("48"), latency_p50_pass_ms=Decimal("100"))
    r = evaluate_mev_ops_telemetry(_sample(), now_utc=NOW_UTC, config=cfg)
    assert r["verdict"] == VERDICT_BLOCKED
    assert r["gates"]["n_plus_1_latency"]["status"] == GATE_FAIL
    assert r["gates"]["soak_duration_visibility"]["soak_complete"] is False


def test_evaluate_accepts_direct_keyword_dicts_without_payload():
    b = _sample()
    r = evaluate_mev_ops_telemetry(
        keeper_status=b["keeper_status"],
        breaker_state=b["breaker_state"],
        ws_events=b["ws_events"],
        launch_lock=b["launch_lock"],
        halt_present=False,
        now_utc=NOW_UTC,
    )
    assert r["verdict"] == VERDICT_GO_LIVE_READY
    assert verify_telemetry_report(r) is True
