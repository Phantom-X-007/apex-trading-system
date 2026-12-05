"""Comprehensive tests for Wave 12-T1 Tuesday Go-Live Mission-Control Preflight Certifier."""
from __future__ import annotations

import ast
import copy
import hashlib
import json
from pathlib import Path
import sys
import pytest

from apex import dr_drill_verifier as ddv
from apex import tuesday_golive_preflight as tgp

REPO_ROOT = Path(__file__).resolve().parents[1]
BASE_NOW_MS = 1_795_747_200_000  # 2026-11-27T02:40:00Z
RECENT_ISO = "2026-11-27T02:35:00Z"
STALE_3H_ISO = "2026-11-26T23:00:00Z"
STALE_25H_ISO = "2026-11-26T01:00:00Z"
FUTURE_ISO = "2026-11-27T04:00:00Z"

SAMPLE_BYTECODE = "0x608060405234801561001057600080fd5b50"
SAMPLE_BYTECODE_SHA = hashlib.sha256(SAMPLE_BYTECODE.encode("utf-8")).hexdigest()


@pytest.fixture(scope="module", autouse=True)
def _dr_behaviour_drills_once():
    """R-043: every DR snapshot carries the five behaviour drills, which run the real mainnet loop and carry runner (~5 s). They run
    once, for real, per module here; each snapshot this module builds reuses that report."""
    report = ddv.behaviour.run_behaviour_drills()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ddv.behaviour, "run_behaviour_drills", lambda root=None: copy.deepcopy(report))
        yield


def _sha256_lf(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_json(path: Path, obj: object) -> Path:
    return _write(path, json.dumps(obj, indent=2) + "\n")


def _build_full_go_repo(root: Path) -> Path:
    """Populate a complete temporary repo fixture where BOTH tracks pass with verdict == GO."""
    # --- Track 1: sealed MEV files + launch_lock.json + compiled bytecode + keeper + .env ---
    sol_rel = "contracts/ApexAtomicFlashExecutor.sol"
    sol_src = "// SPDX-License-Identifier: MIT\npragma solidity 0.8.39;\ncontract ApexAtomicFlashExecutor {}\n"
    pkg_rel = "mev_bot/package.json"
    pkg_src = json.dumps({"name": "mev-bot", "dependencies": {"ethers": "6.16.0", "solc": "0.8.39"}}, indent=2) + "\n"
    _write(root / sol_rel, sol_src)
    _write(root / pkg_rel, pkg_src)

    _write_json(
        root / "mev_bot" / "launch_lock.json",
        {
            "schema": tgp.LAUNCH_LOCK_SCHEMA,
            "owner": "Phantom-X-007",
            "sealedAtUtc": "2026-11-26T03:21:55.915Z",
            "lockedFileCount": 2,
            "expectedBytecodeSha256": SAMPLE_BYTECODE_SHA,
            "files": {
                sol_rel: _sha256_lf(sol_src),
                pkg_rel: _sha256_lf(pkg_src),
            },
        },
    )
    _write_json(
        root / "mev_bot" / "artifacts" / "ApexAtomicFlashExecutor.json",
        {
            "contractName": "ApexAtomicFlashExecutor",
            "compilerVersion": "0.8.39+commit.deadbeef",
            "bytecodeSha256": SAMPLE_BYTECODE_SHA,
            "deployedBytecodeBytes": 8192,
            "bytecode": SAMPLE_BYTECODE,
        },
    )
    _write_json(
        root / "state" / "paper" / "mev_bot" / "keeper_status.json",
        {
            "asOfUtc": RECENT_ISO,
            "mode": "live_armed",
            "executor": "0xAaBbCcDdEeFf0011223344556677889900aAbBcC",
            "virtualExecutor": False,
            "armed": True,
            "breaker": {"tripped": False},
            "lastBlock": 9990001,
            "scans": 120,
            "pools": [{"label": "HYPE/USDC"}, {"label": "WHYPE/USDT0"}],
            "dailyGasHype": "0.0125",
            "totals": {"wouldCaptureUsd": "48.25"},
        },
    )
    _write(
        root / "mev_bot" / ".env",
        "\n".join([
            "APEX_HYPEREVM_RPC_URL=https://tokyo-private-node.hyperevm.internal/v1/secret-rpc-token-999",
            "APEX_EXECUTOR_ADDRESS=0xAaBbCcDdEeFf0011223344556677889900aAbBcC",
            "APEX_OWNER_ADDRESS=0x1111111111111111111111111111111111111111",
            "APEX_TREASURY_ADDRESS=0x2222222222222222222222222222222222222222",
            "APEX_MEV_LIVE_ARMED=1",
        ]) + "\n",
    )

    # --- Track 2: OMS switches (signed 19/21 LAUNCH_POSTURE_ON) + mainnet state + launcher + DR drill + ARMED ---
    oms_lines = [
        f"{name} = {'True' if name in tgp.LAUNCH_POSTURE_ON else 'False'}"
        for name in tgp.ALL_OMS_SWITCHES
    ]
    oms_lines.append("MID_MAX_AGE_S = 10.0")
    oms_lines.append('EXIT_BAND_STEPS = ("0.005", "0.02", "0.05")')
    _write(root / "apex" / "live" / "oms_switches.py", "\n".join(oms_lines) + "\n")

    mainnet = root / "state" / "mainnet"
    _write_json(
        mainnet / "config.json",
        {
            "cap_usd": 5000,
            "max_dd": 0.10,
            "max_day": 0.03,
            "runner": "stack_combo",
            "exch_stops": True,
            "address": "0x1234567890abcdef1234567890abcdef12345678",
            "agent_address": "0xfedcba0987654321fedcba0987654321fedcba09",
        },
    )
    _write_json(
        mainnet / "readiness.json",
        {
            "ran": RECENT_ISO,
            "ready": True,
            "cap_usd": 5000,
            "items": [
                {"key": "limits", "ok": True, "who": "owner", "detail": "cap $5,000"},
                {"key": "address", "ok": True, "who": "owner", "detail": "0x1234567890abcdef1234567890abcdef12345678"},
                {"key": "agent", "ok": True, "who": "owner", "detail": "0xfedcba0987654321fedcba0987654321fedcba09"},
                {"key": "account", "ok": True, "who": "system", "detail": "equity $5,000.00, 0 positions"},
                {"key": "mode", "ok": True, "who": "owner", "detail": "unifiedAccount"},
                {"key": "agent_approved", "ok": True, "who": "owner", "detail": "approved"},
                {"key": "funds", "ok": True, "who": "owner", "detail": "$5,000.00"},
                {"key": "within_cap", "ok": True, "who": "owner", "detail": "$5,000.00 against $5,000 cap"},
                {"key": "flat_start", "ok": True, "who": "owner", "detail": "flat"},
                {"key": "approved", "ok": True, "who": "owner", "detail": "4 sleeves approved"},
                {"key": "testnet", "ok": True, "who": "system", "detail": "ran 0.2 h ago, no failed orders in 24 h"},
                {"key": "clock", "ok": True, "who": "owner", "detail": "PC clock: +0.3 s"},
                {"key": "dry_run", "ok": True, "who": "owner", "detail": "12 orders"},
                {"key": "armed", "ok": True, "who": "owner", "detail": "armed"},
                {"key": "halt", "ok": True, "who": "owner", "detail": ""},
                {"key": "host", "ok": True, "who": "owner", "detail": "apex-tokyo-01"},
            ],
        },
    )
    _write_json(
        mainnet / "dry_run.json",
        {
            "ran": RECENT_ISO,
            "ok": True,
            "preview": False,
            "cap_usd": 5000,
            "equity": 5000,
            "orders": 14,
            "failed": 0,
            "held_back": [],
        },
    )
    _write_json(
        root / "state" / "hl_core_exec" / "stack_combo" / "testnet" / "testnet_status.json",
        {"ran": RECENT_ISO, "status": "ok"},
    )
    _write(
        root / "state" / "hl_core_exec" / "stack_combo" / "testnet" / "journal.jsonl",
        json.dumps({"ran": RECENT_ISO, "failed": 0, "fills": []}) + "\n",
    )
    _write_json(
        root / "state" / "fund" / "health.json",
        {"clock": {"skew_s": "0.3", "prev_skew_s": "0.2", "at": RECENT_ISO}},
    )
    _write(
        mainnet / "run.ps1",
        "\n".join([
            '$env:HL_MAINNET_ADDRESS   = "0x1234567890abcdef1234567890abcdef12345678"',
            '$env:HL_MAINNET_AGENT_KEY = "configured-agent-sentinel-value"',
            'if ($env:HL_MAINNET_AGENT_KEY -like "*YOUR_*") { Write-Host "Fill first."; exit 1 }',
        ]) + "\n",
    )
    drill_inputs = ddv.sample_fixtures(now_ms=BASE_NOW_MS)
    drill_inputs[ddv.DR1]["gas_wallet_hype_usd"] = "76"
    _write_json(
        root / "state" / "dr_drill.json",
        ddv.build_dr_drill_snapshot(drill_inputs, now_ms=BASE_NOW_MS),
    )
    _write_json(
        mainnet / "ARMED",
        {"at": RECENT_ISO, "host": "apex-tokyo-01", "mac": "a" * 64, "cap_usd": 5000},
    )
    return root


def _gate_map(track_dict: dict) -> dict[str, dict]:
    return {g["gate_id"]: g for g in track_dict["gates"]}


# ===========================================================================
# 1. Lane A Invariants, Pure Imports & Determinism
# ===========================================================================

def test_lane_a_constants_and_schema():
    assert tgp.PAPER_SHADOW_ONLY is True
    assert tgp.LIVE_ORDER_CAPABLE is False
    assert tgp.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert tgp.THREE_PLANE_ISOLATED is True
    assert tgp.SCHEMA == "apex.tuesday_golive.v1"
    assert len(tgp.ALL_OMS_SWITCHES) == 21
    assert len(tgp.CRITICAL_OMS_SWITCHES) == 18


def test_module_has_zero_forbidden_live_or_network_imports():
    src = (REPO_ROOT / "apex" / "tuesday_golive_preflight.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden_roots = {
        "apex",
        "requests",
        "urllib",
        "http",
        "socket",
        "subprocess",
        "eth_account",
        "web3",
        "ccxt",
        "importlib",
        "runpy",
        "pickle",
        "yaml",
    }
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                imported.add("apex")
            elif node.module:
                imported.add(node.module.split(".")[0])
    assert imported.isdisjoint(forbidden_roots), f"Forbidden imports found: {imported & forbidden_roots}"


@pytest.mark.parametrize("bad_now", [True, False, -1, 1.5, "1795660800000", None])
def test_invalid_now_ms_rejected_fail_closed(tmp_path: Path, bad_now):
    with pytest.raises(ValueError):
        tgp.build_tuesday_golive_snapshot(tmp_path, now_ms=bad_now)  # type: ignore[arg-type]


def test_full_go_fixture_is_deterministic_and_verified(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    snap1 = tgp.build_tuesday_golive_snapshot(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    snap2 = tgp.build_tuesday_golive_snapshot(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert snap1 == snap2
    assert snap1["content_sha256"] == snap2["content_sha256"]
    assert snap1["overall_verdict"] == tgp.VERDICT_GO
    assert snap1["track1_flashloan_mev"]["verdict"] == tgp.VERDICT_GO
    assert snap1["track2_funded_mainnet"]["verdict"] == tgp.VERDICT_GO
    assert snap1["system_blockers"] == []
    assert snap1["owner_checklist"] == []
    assert snap1["summary"]["readiness_pct"] == "100"
    assert tgp.verify_tuesday_golive_snapshot(snap1) is True


# ===========================================================================
# 2. Track 1: Launch Lock, Bytecode, HALT, Keeper Status & .env Checklist
# ===========================================================================

def test_mev_launch_lock_crlf_normalization_matches(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    sol_path = root / "contracts" / "ApexAtomicFlashExecutor.sol"
    crlf_bytes = sol_path.read_text(encoding="utf-8").replace("\n", "\r\n").encode("utf-8")
    sol_path.write_bytes(crlf_bytes)
    t1 = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert t1["launch_lock"]["ok"] is True
    assert _gate_map(t1)["mev_launch_lock_integrity"]["category"] == tgp.CATEGORY_SYSTEM_OK


def test_mev_launch_lock_missing_fails_closed(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    (root / "mev_bot" / "launch_lock.json").unlink()
    t1 = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS)
    gm = _gate_map(t1)
    assert gm["mev_launch_lock_integrity"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER
    assert gm["mev_launch_lock_integrity"]["severity"] == tgp.SEVERITY_CRIT
    assert gm["mev_compiled_bytecode_integrity"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER
    assert t1["verdict"] == tgp.VERDICT_BLOCKED_SYSTEM_FAULTS


def test_mev_launch_lock_tampered_file_hash_fails_closed(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    sol_path = root / "contracts" / "ApexAtomicFlashExecutor.sol"
    sol_path.write_text(sol_path.read_text(encoding="utf-8") + "// tampered\n", encoding="utf-8")
    t1 = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS)
    assert t1["launch_lock"]["ok"] is False
    assert "contracts/ApexAtomicFlashExecutor.sol" in t1["launch_lock"]["mismatched_files"]
    assert _gate_map(t1)["mev_launch_lock_integrity"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


def test_mev_launch_lock_missing_listed_file_fails_closed(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    (root / "contracts" / "ApexAtomicFlashExecutor.sol").unlink()
    t1 = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS)
    assert t1["launch_lock"]["ok"] is False
    assert "contracts/ApexAtomicFlashExecutor.sol" in t1["launch_lock"]["missing_files"]
    assert _gate_map(t1)["mev_launch_lock_integrity"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


def test_mev_launch_lock_path_traversal_rejected(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    lock_path = root / "mev_bot" / "launch_lock.json"
    doc = json.loads(lock_path.read_text(encoding="utf-8"))
    doc["files"]["../escape.txt"] = "a" * 64
    doc["lockedFileCount"] = len(doc["files"])
    _write_json(lock_path, doc)
    t1 = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS)
    assert t1["launch_lock"]["ok"] is False
    assert any("UNSAFE_PATH" in e for e in t1["launch_lock"]["errors"])


def test_mev_launch_lock_wrong_schema_and_count_rejected(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    lock_path = root / "mev_bot" / "launch_lock.json"
    doc = json.loads(lock_path.read_text(encoding="utf-8"))
    doc["schema"] = "APEX_MEV_LAUNCH_LOCK_V1"
    doc["lockedFileCount"] = 99
    _write_json(lock_path, doc)
    t1 = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS)
    assert t1["launch_lock"]["ok"] is False
    assert _gate_map(t1)["mev_launch_lock_integrity"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


def test_mev_unpinned_package_dependency_fails_closed(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    pkg_rel = "mev_bot/package.json"
    bad_pkg = json.dumps({"name": "mev-bot", "dependencies": {"ethers": "^6.16.0"}}, indent=2) + "\n"
    _write(root / pkg_rel, bad_pkg)
    lock_path = root / "mev_bot" / "launch_lock.json"
    doc = json.loads(lock_path.read_text(encoding="utf-8"))
    doc["files"][pkg_rel] = _sha256_lf(bad_pkg)
    _write_json(lock_path, doc)
    t1 = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS)
    assert t1["launch_lock"]["ok"] is False
    assert any("UNPINNED_DEPENDENCIES" in e for e in t1["launch_lock"]["errors"])


def test_mev_missing_compiled_bytecode_artifact_fails_closed(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    (root / "mev_bot" / "artifacts" / "ApexAtomicFlashExecutor.json").unlink()
    t1 = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS)
    assert t1["bytecode"]["artifact_present"] is False
    assert t1["bytecode"]["matches"] is False
    gate = _gate_map(t1)["mev_compiled_bytecode_integrity"]
    assert gate["category"] == tgp.CATEGORY_SYSTEM_BLOCKER
    assert gate["severity"] == tgp.SEVERITY_CRIT


def test_mev_tampered_bytecode_hash_fails_closed(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    art_path = root / "mev_bot" / "artifacts" / "ApexAtomicFlashExecutor.json"
    art = json.loads(art_path.read_text(encoding="utf-8"))
    art["bytecode"] = SAMPLE_BYTECODE + "00"
    art["bytecodeSha256"] = hashlib.sha256(art["bytecode"].encode("utf-8")).hexdigest()
    _write_json(art_path, art)
    t1 = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS)
    assert t1["bytecode"]["matches"] is False
    assert _gate_map(t1)["mev_compiled_bytecode_integrity"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


def test_mev_halt_flag_blocks_system(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    _write(root / "state" / "paper" / "mev_bot" / "HALT", "2026-11-27T02:00:00Z 3 consecutive reverts\n")
    t1 = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS)
    assert t1["halt_present"] is True
    assert _gate_map(t1)["mev_halt_flag"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER
    assert t1["verdict"] == tgp.VERDICT_BLOCKED_SYSTEM_FAULTS


def test_mev_keeper_status_missing_is_graceful_warn(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    (root / "state" / "paper" / "mev_bot" / "keeper_status.json").unlink()
    t1 = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert t1["keeper_status"]["status"] == "MISSING"
    gate = _gate_map(t1)["mev_keeper_status"]
    assert gate["category"] == tgp.CATEGORY_SYSTEM_OK
    assert gate["severity"] == tgp.SEVERITY_WARN
    assert t1["verdict"] == tgp.VERDICT_GO


def test_mev_keeper_status_stale_is_warn_and_breaker_tripped_is_blocker(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    kpath = root / "state" / "paper" / "mev_bot" / "keeper_status.json"
    kdoc = json.loads(kpath.read_text(encoding="utf-8"))
    kdoc["asOfUtc"] = STALE_3H_ISO
    _write_json(kpath, kdoc)
    t1_stale = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert t1_stale["keeper_status"]["status"] == "STALE"
    assert _gate_map(t1_stale)["mev_keeper_status"]["severity"] == tgp.SEVERITY_WARN
    assert t1_stale["verdict"] == tgp.VERDICT_GO

    kdoc["asOfUtc"] = RECENT_ISO
    kdoc["breaker"] = {"tripped": True}
    _write_json(kpath, kdoc)
    t1_trip = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert t1_trip["keeper_status"]["status"] == "BREAKER_TRIPPED"
    assert _gate_map(t1_trip)["mev_keeper_status"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


def test_mev_keeper_status_corrupt_or_nan_fails_closed(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    _write(root / "state" / "paper" / "mev_bot" / "keeper_status.json", '{"asOfUtc": "2026-11-27T02:35:00Z", "dailyGasHype": NaN}')
    t1 = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert t1["keeper_status"]["status"] == "CORRUPT"
    assert _gate_map(t1)["mev_keeper_status"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


def test_mev_env_missing_and_public_rpc_trigger_owner_action(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    (root / "mev_bot" / ".env").unlink()
    t1_missing = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert t1_missing["verdict"] == tgp.VERDICT_HOLD_OWNER_GATES
    assert t1_missing["env_checklist"]["env_exists"] is False
    assert t1_missing["env_checklist"]["private_rpc_configured"] is False
    assert t1_missing["env_checklist"]["executor_address_configured"] is False
    assert t1_missing["env_checklist"]["live_armed_flag"] is False

    _write(
        root / "mev_bot" / ".env",
        "\n".join([
            "APEX_HYPEREVM_RPC_URL=https://rpc.hyperliquid.xyz/evm",
            "APEX_EXECUTOR_ADDRESS=",
            "APEX_MEV_LIVE_ARMED=0",
        ]) + "\n",
    )
    t1_pub = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert t1_pub["env_checklist"]["env_exists"] is True
    assert t1_pub["env_checklist"]["private_rpc_configured"] is False
    assert t1_pub["env_checklist"]["executor_address_configured"] is False
    assert t1_pub["env_checklist"]["live_armed_flag"] is False
    assert t1_pub["verdict"] == tgp.VERDICT_HOLD_OWNER_GATES


def test_mev_live_armed_without_executor_is_system_blocker(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    _write(
        root / "mev_bot" / ".env",
        "\n".join([
            "APEX_HYPEREVM_RPC_URL=https://private-node.internal/evm",
            "APEX_EXECUTOR_ADDRESS=",
            "APEX_MEV_LIVE_ARMED=1",
        ]) + "\n",
    )
    t1 = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS)
    assert _gate_map(t1)["mev_live_armed"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER
    assert t1["verdict"] == tgp.VERDICT_BLOCKED_SYSTEM_FAULTS


def test_secret_values_and_raw_addresses_never_leak_into_snapshot(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    fake_priv_1 = "0x" + ("de" * 32)
    fake_priv_2 = "0x" + ("ab" * 32)
    fake_priv_3 = "0x" + ("fe" * 32)
    fake_rpc_secret = "super-secret-rpc-apikey-xyz987654"
    raw_exec_addr = "0xAaBbCcDdEeFf0011223344556677889900aAbBcC"
    raw_acct_addr = "0x1234567890abcdef1234567890abcdef12345678"
    raw_agent_addr = "0xfedcba0987654321fedcba0987654321fedcba09"

    _write(
        root / "mev_bot" / ".env",
        "\n".join([
            f"PRIVATE_KEY={fake_priv_1}",
            f"APEX_DEPLOYER_KEY={fake_priv_2}",
            f"APEX_OPERATOR_KEY={fake_priv_3}",
            f"APEX_HYPEREVM_RPC_URL=https://private.node.internal/v2/{fake_rpc_secret}",
            f"APEX_EXECUTOR_ADDRESS={raw_exec_addr}",
            "APEX_MEV_LIVE_ARMED=1",
        ]) + "\n",
    )
    _write(
        root / "state" / "mainnet" / "run.ps1",
        "\n".join([
            f'$env:HL_MAINNET_ADDRESS   = "{raw_acct_addr}"',
            f'$env:HL_MAINNET_AGENT_KEY = "{fake_priv_3}"',
            'if ($env:HL_MAINNET_AGENT_KEY -like "*YOUR_*") { exit 1 }',
        ]) + "\n",
    )

    snap = tgp.build_tuesday_golive_snapshot(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert snap["overall_verdict"] == tgp.VERDICT_GO
    assert tgp.verify_tuesday_golive_snapshot(snap) is True

    dumped = json.dumps(snap)
    for forbidden in (
        fake_priv_1,
        fake_priv_2,
        fake_priv_3,
        fake_priv_1[2:],
        fake_rpc_secret,
        raw_exec_addr,
        raw_exec_addr.lower(),
        raw_acct_addr,
        raw_agent_addr,
    ):
        assert forbidden not in dumped, f"Secret or raw address leaked: {forbidden}"

    # Verify masked addresses ARE cleanly formatted
    assert snap["track1_flashloan_mev"]["keeper_status"]["executor_masked"] == "0xaabb...bbcc"
    assert snap["track2_funded_mainnet"]["config"]["address_masked"] == "0x1234...5678"
    assert snap["track2_funded_mainnet"]["config"]["agent_address_masked"] == "0xfedc...ba09"


# ===========================================================================
# 3. Track 2: Pure AST OMS Switches Audit
# ===========================================================================

def test_oms_switches_ast_zero_enabled_reports_owner_action_without_importing(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    _write(
        root / "apex" / "live" / "oms_switches.py",
        "\n".join(f"{name} = False" for name in tgp.ALL_OMS_SWITCHES) + "\n",
    )
    was_imported = "apex.live.oms_switches" in sys.modules
    t2 = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    if not was_imported:
        assert "apex.live.oms_switches" not in sys.modules

    oms = t2["oms_switches"]
    assert oms["ok"] is True
    assert oms["total_found"] == 21
    assert oms["critical_enabled"] == []
    assert len(oms["critical_disabled"]) == 18
    gate = _gate_map(t2)["mainnet_oms_switches"]
    assert gate["category"] == tgp.CATEGORY_OWNER_ACTION
    assert "explicit owner sign-off" in gate["detail"].lower()
    assert t2["verdict"] == tgp.VERDICT_HOLD_OWNER_GATES


def test_oms_switches_ast_partial_enabled(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    half = set(tgp.CRITICAL_OMS_SWITCHES[:9])
    _write(
        root / "apex" / "live" / "oms_switches.py",
        "\n".join(f"{name} = {'True' if name in half else 'False'}" for name in tgp.ALL_OMS_SWITCHES) + "\n",
    )
    t2 = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    oms = t2["oms_switches"]
    assert len(oms["critical_enabled"]) == 9
    assert len(oms["critical_disabled"]) == 9
    assert _gate_map(t2)["mainnet_oms_switches"]["category"] == tgp.CATEGORY_OWNER_ACTION


def test_oms_switches_ast_all_critical_enabled_passes(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    t2 = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    oms = t2["oms_switches"]
    assert len(oms["critical_enabled"]) == 18
    assert oms["critical_disabled"] == []
    assert len(oms["optional_disabled"]) == 2
    assert oms["launch_posture"]["matches"] is True
    assert _gate_map(t2)["mainnet_oms_switches"]["category"] == tgp.CATEGORY_SYSTEM_OK


def test_oms_switches_day_stop_without_transfer_adjust_blocks(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    lines = [
        f"{name} = {'True' if name == 'DAY_STOP_ACROSS_GAP' else 'False'}"
        for name in tgp.ALL_OMS_SWITCHES
    ]
    _write(root / "apex" / "live" / "oms_switches.py", "\n".join(lines) + "\n")
    t2 = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert t2["oms_switches"]["ok"] is False
    assert t2["oms_switches"]["dependency_violations"]
    assert _gate_map(t2)["mainnet_oms_switches"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


def test_oms_switches_missing_syntax_error_or_non_bool_blocks(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    oms_file = root / "apex" / "live" / "oms_switches.py"
    oms_file.unlink()
    assert _gate_map(tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS))["mainnet_oms_switches"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER

    _write(oms_file, "FRESH_MID = (\n")
    assert _gate_map(tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS))["mainnet_oms_switches"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER

    lines = [f"{name} = True" for name in tgp.ALL_OMS_SWITCHES]
    lines[0] = "FRESH_MID = 1"
    _write(oms_file, "\n".join(lines) + "\n")
    t2 = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert "FRESH_MID" in t2["oms_switches"]["invalid_type_switches"]
    assert _gate_map(t2)["mainnet_oms_switches"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


# ===========================================================================
# 4. Track 2: Emergency Flags, Bounds, Stops, Freshness, Launcher & ARMED
# ===========================================================================

@pytest.mark.parametrize(
    "flag_rel",
    [
        "state/mainnet/HALT",
        "state/mainnet/FLATTEN",
        "state/mainnet/book/FLATTEN",
    ],
)
def test_mainnet_halt_and_flatten_flags_block(tmp_path: Path, flag_rel: str):
    root = _build_full_go_repo(tmp_path)
    _write(root / flag_rel, "emergency stop\n")
    t2 = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert _gate_map(t2)["mainnet_emergency_flags"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER
    assert t2["verdict"] == tgp.VERDICT_BLOCKED_SYSTEM_FAULTS


def test_mainnet_risk_json_tripped_or_corrupt_blocks(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    rpath = root / "state" / "mainnet" / "book" / "risk.json"
    _write_json(rpath, {"tripped": "drawdown 10.5% > 10%"})
    t2 = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert t2["flags"]["risk_tripped"] is True
    assert _gate_map(t2)["mainnet_emergency_flags"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER

    _write(rpath, "{corrupt")
    t2_bad = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert t2_bad["flags"]["risk_tripped"] is True
    assert _gate_map(t2_bad)["mainnet_emergency_flags"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


@pytest.mark.parametrize(
    "field,bad_val",
    [
        ("max_dd", 0.11),
        ("max_dd", 0.0),
        ("max_day", 0.031),
        ("max_day", -0.01),
        ("cap_usd", 250001),
        ("cap_usd", 50),
        ("cap_usd", True),
    ],
)
def test_mainnet_config_bounds_fail_closed(tmp_path: Path, field: str, bad_val):
    root = _build_full_go_repo(tmp_path)
    cpath = root / "state" / "mainnet" / "config.json"
    cfg = json.loads(cpath.read_text(encoding="utf-8"))
    cfg[field] = bad_val
    _write_json(cpath, cfg)
    t2 = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert _gate_map(t2)["mainnet_config_limits"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


def test_mainnet_config_same_account_and_agent_address_blocks(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    cpath = root / "state" / "mainnet" / "config.json"
    cfg = json.loads(cpath.read_text(encoding="utf-8"))
    cfg["agent_address"] = cfg["address"]
    _write_json(cpath, cfg)
    t2 = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert _gate_map(t2)["mainnet_config_limits"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


def test_mainnet_config_nan_rejected_fail_closed(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    _write(root / "state" / "mainnet" / "config.json", '{"cap_usd": NaN, "max_dd": 0.1, "max_day": 0.03, "exch_stops": true}')
    t2 = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert _gate_map(t2)["mainnet_config_limits"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER
    assert _gate_map(t2)["mainnet_exch_stops"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


def test_mainnet_exch_stops_false_is_owner_action(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    cpath = root / "state" / "mainnet" / "config.json"
    cfg = json.loads(cpath.read_text(encoding="utf-8"))
    cfg["exch_stops"] = False
    _write_json(cpath, cfg)
    t2 = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert _gate_map(t2)["mainnet_exch_stops"]["category"] == tgp.CATEGORY_OWNER_ACTION
    assert t2["verdict"] == tgp.VERDICT_HOLD_OWNER_GATES


def test_mainnet_readiness_stale_or_system_failure_blocks(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    rpath = root / "state" / "mainnet" / "readiness.json"
    rdoc = json.loads(rpath.read_text(encoding="utf-8"))
    rdoc["ran"] = STALE_3H_ISO
    _write_json(rpath, rdoc)
    t2_stale = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert _gate_map(t2_stale)["mainnet_readiness"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER

    rdoc["ran"] = RECENT_ISO
    for item in rdoc["items"]:
        if item["key"] == "account":
            item["ok"] = False
    _write_json(rpath, rdoc)
    t2_acct = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert _gate_map(t2_acct)["mainnet_readiness"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


def test_mainnet_readiness_owner_item_triggers_hold_not_system_fault(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    rpath = root / "state" / "mainnet" / "readiness.json"
    rdoc = json.loads(rpath.read_text(encoding="utf-8"))
    for item in rdoc["items"]:
        if item["key"] == "funds":
            item["ok"] = False
    _write_json(rpath, rdoc)
    t2 = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert _gate_map(t2)["mainnet_readiness"]["category"] == tgp.CATEGORY_SYSTEM_OK
    assert _gate_map(t2)["mainnet_account_owner_gates"]["category"] == tgp.CATEGORY_OWNER_ACTION
    assert t2["verdict"] == tgp.VERDICT_HOLD_OWNER_GATES


@pytest.mark.parametrize(
    "mutation",
    [
        {"ran": STALE_25H_ISO},
        {"ran": FUTURE_ISO},
        {"ok": False},
        {"preview": True},
        {"orders": 0},
        {"failed": 1},
        {"held_back": ["BTC"]},
        {"cap_usd": 10000},
    ],
)
def test_mainnet_dry_run_failures_block(tmp_path: Path, mutation: dict):
    root = _build_full_go_repo(tmp_path)
    dpath = root / "state" / "mainnet" / "dry_run.json"
    ddoc = json.loads(dpath.read_text(encoding="utf-8"))
    ddoc.update(mutation)
    _write_json(dpath, ddoc)
    t2 = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert _gate_map(t2)["mainnet_dry_run"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


def test_mainnet_testnet_soak_stale_refused_and_failed_orders_block(tmp_path: Path):
    """Wave 57 Zero-Testnet policy: mainnet_testnet_soak is retired from blocking gates and stays informational."""
    root = _build_full_go_repo(tmp_path)
    tdir = root / "state" / "hl_core_exec" / "stack_combo" / "testnet"

    # Even with stale status, rejection error, or REFUSED flag, mainnet_testnet_soak never blocks under Zero-Testnet policy
    _write_json(tdir / "testnet_status.json", {"ran": STALE_3H_ISO, "status": "ok"})
    t2_stale = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert "mainnet_testnet_soak" not in _gate_map(t2_stale)
    assert t2_stale["testnet_soak"]["retired"] is True
    assert t2_stale["testnet_soak"]["blocking"] is False
    assert t2_stale["verdict"] == tgp.VERDICT_GO

    _write(
        tdir / "journal.jsonl",
        json.dumps({"ran": RECENT_ISO, "failed": 1, "fills": [{"ok": False, "error": "invalid signature"}]}) + "\n",
    )
    _write(tdir / "REFUSED", "mismatch\n")
    t2_ref = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert "mainnet_testnet_soak" not in _gate_map(t2_ref)
    assert t2_ref["testnet_soak"]["retired"] is True
    assert t2_ref["testnet_soak"]["blocking"] is False
    assert t2_ref["verdict"] == tgp.VERDICT_GO


def test_mainnet_clock_stale_and_skew_block(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    hpath = root / "state" / "fund" / "health.json"

    # Stale > 3h
    _write_json(hpath, {"clock": {"skew_s": "0.1", "at": STALE_3H_ISO}})
    assert _gate_map(tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS))["mainnet_clock_health"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER

    # Hard skew > 10s
    _write_json(hpath, {"clock": {"skew_s": "12.5", "at": RECENT_ISO}})
    assert _gate_map(tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS))["mainnet_clock_health"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER

    # Sustained > 5s skew
    _write_json(hpath, {"clock": {"skew_s": "6.0", "prev_skew_s": "5.5", "at": RECENT_ISO}})
    assert _gate_map(tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS))["mainnet_clock_health"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER

    # Single 6.0s reading with clean previous reading -> still OK
    _write_json(hpath, {"clock": {"skew_s": "6.0", "prev_skew_s": "0.5", "at": RECENT_ISO}})
    assert _gate_map(tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS))["mainnet_clock_health"]["category"] == tgp.CATEGORY_SYSTEM_OK


def test_mainnet_launcher_ps1_template_placeholder_and_missing(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    lpath = root / "state" / "mainnet" / "run.ps1"

    # Missing
    lpath.unlink()
    t2_missing = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert t2_missing["launcher_ps1"]["exists"] is False
    assert _gate_map(t2_missing)["mainnet_launcher_ps1"]["category"] == tgp.CATEGORY_OWNER_ACTION

    # Exact template from repo still has 0xYOUR_* placeholders
    template = (REPO_ROOT / "scripts" / "mainnet_run.ps1.template").read_text(encoding="utf-8")
    _write(lpath, template)
    t2_tpl = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert t2_tpl["launcher_ps1"]["exists"] is True
    assert t2_tpl["launcher_ps1"]["has_placeholder"] is True
    assert t2_tpl["launcher_ps1"]["configured"] is False
    assert _gate_map(t2_tpl)["mainnet_launcher_ps1"]["category"] == tgp.CATEGORY_OWNER_ACTION


def test_mainnet_armed_absent_triggers_owner_action(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    (root / "state" / "mainnet" / "ARMED").unlink()
    t2 = tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert t2["flags"]["armed_present"] is False
    assert _gate_map(t2)["mainnet_armed"]["category"] == tgp.CATEGORY_OWNER_ACTION
    assert t2["verdict"] == tgp.VERDICT_HOLD_OWNER_GATES


# ===========================================================================
# 5. Combined Verdicts, Tamper Detection, Real Repo Scan & Atomic CLI
# ===========================================================================

def test_combined_verdicts_go_vs_hold_vs_blocked(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    # GO
    snap_go = tgp.build_tuesday_golive_snapshot(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert snap_go["overall_verdict"] == tgp.VERDICT_GO

    # HOLD_OWNER_GATES (remove ARMED only)
    (root / "state" / "mainnet" / "ARMED").unlink()
    snap_hold = tgp.build_tuesday_golive_snapshot(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert snap_hold["overall_verdict"] == tgp.VERDICT_HOLD_OWNER_GATES
    assert len(snap_hold["system_blockers"]) == 0
    assert len(snap_hold["owner_checklist"]) == 1
    assert tgp.verify_tuesday_golive_snapshot(snap_hold) is True

    # BLOCKED_SYSTEM_FAULTS overrides HOLD_OWNER_GATES
    _write(root / "state" / "mainnet" / "HALT", "paused\n")
    snap_block = tgp.build_tuesday_golive_snapshot(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert snap_block["overall_verdict"] == tgp.VERDICT_BLOCKED_SYSTEM_FAULTS
    assert len(snap_block["system_blockers"]) >= 1
    assert len(snap_block["owner_checklist"]) == 1
    assert tgp.verify_tuesday_golive_snapshot(snap_block) is True


def test_snapshot_tamper_detection_catches_every_mutation(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    snap = tgp.build_tuesday_golive_snapshot(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert tgp.verify_tuesday_golive_snapshot(snap) is True

    # 1. Tamper verdict
    s1 = copy.deepcopy(snap)
    s1["overall_verdict"] = tgp.VERDICT_HOLD_OWNER_GATES
    assert tgp.verify_tuesday_golive_snapshot(s1) is False

    # 2. Tamper digest
    s2 = copy.deepcopy(snap)
    s2["content_sha256"] = "0" * 64
    assert tgp.verify_tuesday_golive_snapshot(s2) is False

    # 3. Tamper Lane A invariant and recompute hash -> still rejected!
    s3 = copy.deepcopy(snap)
    s3["live_order_capable"] = True
    raw3 = {k: v for k, v in s3.items() if k != "content_sha256"}
    s3["content_sha256"] = hashlib.sha256(tgp._canonical_json(raw3)).hexdigest()
    assert tgp.verify_tuesday_golive_snapshot(s3) is False

    # 4. Inject unmasked 0x address and recompute hash -> still rejected!
    s4 = copy.deepcopy(snap)
    s4["track1_flashloan_mev"]["keeper_status"]["executor_masked"] = "0x1234567890abcdef1234567890abcdef12345678"
    raw4 = {k: v for k, v in s4.items() if k != "content_sha256"}
    s4["content_sha256"] = hashlib.sha256(tgp._canonical_json(raw4)).hexdigest()
    assert tgp.verify_tuesday_golive_snapshot(s4) is False

    # 5. Verdict inconsistent with blockers even with recomputed hash -> rejected!
    s5 = copy.deepcopy(snap)
    s5["owner_checklist"] = [{"gate_id": "fake"}]
    raw5 = {k: v for k, v in s5.items() if k != "content_sha256"}
    s5["content_sha256"] = hashlib.sha256(tgp._canonical_json(raw5)).hexdigest()
    assert tgp.verify_tuesday_golive_snapshot(s5) is False

    # 6. Extra top-level field -> rejected!
    s6 = copy.deepcopy(snap)
    s6["injected"] = True
    assert tgp.verify_tuesday_golive_snapshot(s6) is False


def test_real_repo_readonly_scan():
    snap = tgp.build_tuesday_golive_snapshot(REPO_ROOT, now_ms=BASE_NOW_MS)
    assert tgp.verify_tuesday_golive_snapshot(snap) is True

    # Every sealed MEV file on disk (16+ since kit v2.4 sealed felix_cdp_keeper.mjs) matches mev_bot/launch_lock.json
    lock = snap["track1_flashloan_mev"]["launch_lock"]
    sealed_count = len(json.loads((REPO_ROOT / "mev_bot" / "launch_lock.json").read_text(encoding="utf-8"))["files"])
    assert lock["ok"] is True
    assert lock["expected_file_count"] >= 16
    assert lock["verified_file_count"] == lock["expected_file_count"]
    assert lock["expected_file_count"] == sealed_count
    assert lock["missing_files"] == []
    assert lock["mismatched_files"] == []

    # All 21 OMS switches parsed cleanly via pure AST; the owner's 2026-12-01 launch sign-off turns all 18 critical ON, plus
    # FOREIGN_HALT_REDUCE (drill DR5), and leaves STAGGER_FULL_PASS and TESTNET_HALT_PER_ORDER OFF
    oms = snap["track2_funded_mainnet"]["oms_switches"]
    assert oms["ok"] is True
    assert oms["total_found"] == 21
    assert oms["missing_switches"] == []
    assert oms["dependency_violations"] == []
    assert oms["critical_disabled"] == []
    assert oms["critical_enabled"] == list(tgp.CRITICAL_OMS_SWITCHES)
    assert oms["optional_enabled"] == ["FOREIGN_HALT_REDUCE"]
    assert oms["optional_disabled"] == ["STAGGER_FULL_PASS", "TESTNET_HALT_PER_ORDER"]
    assert oms["launch_posture"] == {"matches": True, "unexpected_on": [], "unexpected_off": []}
    assert "19 of 21 ON" in oms["protected_file_notice"] and "ship OFF" not in oms["protected_file_notice"]
    assert _gate_map(snap["track2_funded_mainnet"])["mainnet_oms_switches"]["ok"] is True


def test_launch_posture_is_the_18_critical_plus_foreign_halt_reduce_and_drift_is_named():
    assert tgp.LAUNCH_POSTURE_ON == tgp.CRITICAL_OMS_SWITCHES + ("FOREIGN_HALT_REDUCE",) and len(tgp.LAUNCH_POSTURE_ON) == 19
    assert tgp.LAUNCH_POSTURE_OFF == ("STAGGER_FULL_PASS", "TESTNET_HALT_PER_ORDER")
    assert set(tgp.LAUNCH_POSTURE_ON) | set(tgp.LAUNCH_POSTURE_OFF) == set(tgp.ALL_OMS_SWITCHES)
    posture = {n: n in tgp.LAUNCH_POSTURE_ON for n in tgp.ALL_OMS_SWITCHES}
    assert tgp.launch_posture_drift(posture) == {"matches": True, "unexpected_on": [], "unexpected_off": []}
    drift = tgp.launch_posture_drift({**posture, "STAGGER_FULL_PASS": True, "FRESH_MID": False})
    assert drift == {"matches": False, "unexpected_on": ["STAGGER_FULL_PASS"], "unexpected_off": ["FRESH_MID"]}
    # unreadable or not a literal True never reads as ON: an empty, missing or string-valued map never matches
    assert tgp.launch_posture_drift({})["unexpected_off"] == list(tgp.LAUNCH_POSTURE_ON)
    assert tgp.launch_posture_drift({**posture, "EXIT_BAND": "True"})["unexpected_off"] == ["EXIT_BAND"]
    missing = tgp.audit_oms_switches_ast(Path("does/not/exist/oms_switches.py"))
    assert missing["launch_posture"]["matches"] is False


def test_cli_root_writes_atomic_verified_snapshot(tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch):
    root = _build_full_go_repo(tmp_path / "repo")
    monkeypatch.setattr(tgp, "SEALED_EXECUTOR_BYTECODE_SHA256", SAMPLE_BYTECODE_SHA)
    out_file = tmp_path / "out" / "tuesday_golive.json"
    rc = tgp.main(["--root", str(root), "--out", str(out_file), "--now-ms", str(BASE_NOW_MS)])
    assert rc == 0
    assert out_file.is_file()
    # Zero leftover temp files
    assert [p.name for p in out_file.parent.iterdir()] == ["tuesday_golive.json"]
    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert tgp.verify_tuesday_golive_snapshot(loaded) is True
    assert loaded["overall_verdict"] == tgp.VERDICT_GO
    captured = capsys.readouterr().out
    assert "verdict=GO" in captured


def test_cli_offline_sample_is_deterministic_and_verified(tmp_path: Path):
    out1 = tmp_path / "sample1.json"
    out2 = tmp_path / "sample2.json"
    assert tgp.main(["--offline-sample", "--out", str(out1)]) == 0
    assert tgp.main(["--offline-sample", "--out", str(out2)]) == 0

    b1 = out1.read_bytes()
    b2 = out2.read_bytes()
    assert b1 == b2
    parsed = json.loads(b1.decode("utf-8"))
    assert tgp.verify_tuesday_golive_snapshot(parsed) is True
    assert parsed["overall_verdict"] == tgp.VERDICT_HOLD_OWNER_GATES
    assert parsed["system_blockers"] == []
    assert len(parsed["owner_checklist"]) > 0


# ===========================================================================
# 6. Wave 13-A: MEV Kit v2.2 Env Allowlist, Sealed Launch Lock, Tracks & ARMED
# ===========================================================================

def test_mev_env_allowlist_covers_all_v22_keys_and_excludes_secrets():
    required_v22_keys = {
        "APEX_HYPEREVM_RPC_URLS",
        "APEX_MAX_ROLLING_REVERT_GAS_USD",
        "APEX_REVERT_WINDOW_S",
        "APEX_REVERT_COOLDOWN_S",
        "APEX_MIN_OPERATOR_HYPE",
        "APEX_MAX_BLOCK_AGE_S",
        "APEX_MAX_BLOCK_LAG",
        "APEX_SIM_CONCURRENCY",
        "APEX_LIQ_AT_RISK_HF",
        "APEX_LIQ_FULL_EVERY_MS",
        "APEX_TREASURY_ADDRESS",
    }
    assert required_v22_keys <= tgp.MEV_ENV_ALLOWLIST
    for forbidden in ("PRIVATE_KEY", "APEX_DEPLOYER_KEY", "APEX_OPERATOR_KEY", "APEX_SEARCHER_KEY"):
        assert forbidden not in tgp.MEV_ENV_ALLOWLIST


def test_mev_env_v22_rpc_urls_failover_overrides_single_url_without_leaking_secrets(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    secret_a = "chainstack-secret-token-alpha123"
    secret_b = "quicknode-secret-token-beta456"
    _write(
        root / "mev_bot" / ".env",
        "\n".join([
            "APEX_HYPEREVM_RPC_URL=https://rpc.hyperliquid.xyz/evm",
            f"APEX_HYPEREVM_RPC_URLS=https://tokyo-primary.internal/{secret_a}/evm,https://tokyo-backup.internal/{secret_b}/evm",
            "APEX_EXECUTOR_ADDRESS=0xAaBbCcDdEeFf0011223344556677889900aAbBcC",
            "APEX_TREASURY_ADDRESS=0x2222222222222222222222222222222222222222",
            "APEX_MAX_ROLLING_REVERT_GAS_USD=5.00",
            "APEX_REVERT_WINDOW_S=3600",
            "APEX_REVERT_COOLDOWN_S=60",
            "APEX_MIN_OPERATOR_HYPE=0.15",
            "APEX_MAX_BLOCK_AGE_S=8",
            "APEX_MAX_BLOCK_LAG=2",
            "APEX_SIM_CONCURRENCY=8",
            "APEX_LIQ_AT_RISK_HF=1.15",
            "APEX_LIQ_FULL_EVERY_MS=60000",
            "APEX_MEV_LIVE_ARMED=1",
        ]) + "\n",
    )
    snap = tgp.build_tuesday_golive_snapshot(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert snap["overall_verdict"] == tgp.VERDICT_GO
    assert tgp.verify_tuesday_golive_snapshot(snap) is True
    env_chk = snap["track1_flashloan_mev"]["env_checklist"]
    assert env_chk["private_rpc_configured"] is True
    assert env_chk["rpc_urls_configured"] is True
    assert env_chk["rpc_urls_count"] == 2
    assert env_chk["treasury_address_configured"] is True
    assert env_chk["v22_profile_detected"] is True
    assert env_chk["v22_config_valid"] is True
    assert env_chk["invalid_keys"] == []
    dumped = json.dumps(snap)
    assert secret_a not in dumped
    assert secret_b not in dumped


def test_mev_env_v22_rpc_urls_public_only_or_malformed_fails_closed(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    _write(
        root / "mev_bot" / ".env",
        "\n".join([
            "APEX_HYPEREVM_RPC_URL=https://private-ignored.internal/evm",
            "APEX_HYPEREVM_RPC_URLS=https://rpc.hyperliquid.xyz/evm",
            "APEX_EXECUTOR_ADDRESS=0xAaBbCcDdEeFf0011223344556677889900aAbBcC",
            "APEX_MEV_LIVE_ARMED=1",
        ]) + "\n",
    )
    t1_pub = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS)
    assert t1_pub["env_checklist"]["private_rpc_configured"] is False
    assert _gate_map(t1_pub)["mev_private_rpc"]["category"] == tgp.CATEGORY_OWNER_ACTION

    _write(
        root / "mev_bot" / ".env",
        "\n".join([
            "APEX_HYPEREVM_RPC_URLS=https://private.internal/evm,not-a-valid-url",
            "APEX_EXECUTOR_ADDRESS=0xAaBbCcDdEeFf0011223344556677889900aAbBcC",
            "APEX_MEV_LIVE_ARMED=1",
        ]) + "\n",
    )
    t1_bad = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS)
    assert "APEX_HYPEREVM_RPC_URLS" in t1_bad["env_checklist"]["invalid_keys"]
    assert _gate_map(t1_bad)["mev_env_v22_guardrails"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


def test_mev_env_example_supports_both_v21_and_v22_cleanly(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    # 1. Real v2.1 env.example from repo
    v21_example = (REPO_ROOT / "mev_bot" / "env.example").read_text(encoding="utf-8")
    _write(root / "mev_bot" / "env.example", v21_example)
    t1_v21 = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert t1_v21["env_example"]["ok"] is True
    assert t1_v21["env_example"]["ships_disarmed"] is True
    assert _gate_map(t1_v21)["mev_env_v22_guardrails"]["category"] == tgp.CATEGORY_SYSTEM_OK
    assert t1_v21["verdict"] == tgp.VERDICT_GO

    # 2. v2.2 env.example (PR #246)
    v22_example = "\n".join([
        "APEX_HYPEREVM_RPC_URL=https://rpc.hyperliquid.xyz/evm",
        "APEX_HYPEREVM_RPC_URLS=",
        "APEX_OWNER_ADDRESS=",
        "APEX_TREASURY_ADDRESS=",
        "APEX_DEPLOY_ARMED=0",
        "APEX_MEV_LIVE_ARMED=0",
        "APEX_MAX_ROLLING_REVERT_GAS_USD=5.00",
        "APEX_REVERT_WINDOW_S=3600",
        "APEX_MAX_CONSECUTIVE_REVERTS=3",
        "APEX_REVERT_COOLDOWN_S=60",
        "APEX_MIN_OPERATOR_HYPE=0.15",
        "APEX_MAX_BLOCK_AGE_S=8",
        "APEX_MAX_BLOCK_LAG=2",
        "APEX_SIM_CONCURRENCY=8",
        "APEX_MULTICALL_CHUNK=200",
        "APEX_LIQ_AT_RISK_HF=1.15",
        "APEX_LIQ_FULL_EVERY_MS=60000",
    ]) + "\n"
    _write(root / "mev_bot" / "env.example", v22_example)
    t1_v22 = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert t1_v22["env_example"]["ok"] is True
    assert t1_v22["env_example"]["version_profile"] == "v2.2"
    assert t1_v22["env_example"]["ships_disarmed"] is True
    assert t1_v22["env_example"]["invalid_keys"] == []
    assert _gate_map(t1_v22)["mev_env_v22_guardrails"]["category"] == tgp.CATEGORY_SYSTEM_OK
    assert t1_v22["verdict"] == tgp.VERDICT_GO

    # 3. Armed env.example fails closed
    _write(root / "mev_bot" / "env.example", v22_example.replace("APEX_MEV_LIVE_ARMED=0", "APEX_MEV_LIVE_ARMED=1"))
    t1_armed_ex = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS)
    assert t1_armed_ex["env_example"]["ok"] is False
    assert _gate_map(t1_armed_ex)["mev_env_v22_guardrails"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


@pytest.mark.parametrize(
    "bad_key,bad_val",
    [
        ("APEX_MAX_ROLLING_REVERT_GAS_USD", "-5"),
        ("APEX_MAX_ROLLING_REVERT_GAS_USD", "NaN"),
        ("APEX_REVERT_WINDOW_S", "30"),
        ("APEX_REVERT_COOLDOWN_S", "-1"),
        ("APEX_REVERT_COOLDOWN_S", "1.5"),
        ("APEX_MIN_OPERATOR_HYPE", "-0.15"),
        ("APEX_MAX_BLOCK_AGE_S", "0"),
        ("APEX_MAX_BLOCK_LAG", "1.5"),
        ("APEX_SIM_CONCURRENCY", "128"),
        ("APEX_LIQ_AT_RISK_HF", "0.9"),
        ("APEX_LIQ_FULL_EVERY_MS", "500"),
        ("APEX_TREASURY_ADDRESS", "not-an-eth-address"),
    ],
)
def test_mev_env_v22_invalid_guardrails_block_fail_closed(tmp_path: Path, bad_key: str, bad_val: str):
    root = _build_full_go_repo(tmp_path)
    _write(
        root / "mev_bot" / ".env",
        "\n".join([
            "APEX_HYPEREVM_RPC_URL=https://tokyo-private-node.hyperevm.internal/v1/ok",
            "APEX_EXECUTOR_ADDRESS=0xAaBbCcDdEeFf0011223344556677889900aAbBcC",
            "APEX_MEV_LIVE_ARMED=1",
            f"{bad_key}={bad_val}",
        ]) + "\n",
    )
    t1 = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS)
    assert bad_key in t1["env_checklist"]["invalid_keys"]
    assert t1["env_checklist"]["v22_config_valid"] is False
    assert _gate_map(t1)["mev_env_v22_guardrails"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER
    assert t1["verdict"] == tgp.VERDICT_BLOCKED_SYSTEM_FAULTS


def test_mev_keeper_status_v22_breaker_detail_cooldown_and_corrupt(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    kpath = root / "state" / "paper" / "mev_bot" / "keeper_status.json"

    # Cooldown pause (v2.2): temporary WARN, NOT a permanent system blocker
    _write_json(
        kpath,
        {
            "asOfUtc": RECENT_ISO,
            "kitVersion": 2.2,
            "mode": "LIVE_ARMED_ATOMIC",
            "executor": "0xAaBbCcDdEeFf0011223344556677889900aAbBcC",
            "virtualExecutor": False,
            "armed": True,
            "breaker": "REVERT_COOLDOWN: 3 reverts in a row; sending resumes at 2026-11-27T02:36:00Z",
            "breakerDetail": {
                "consecutiveReverts": 3,
                "cooldownUntilUtc": "2026-11-27T02:36:00Z",
                "rollingRevertGasUsd": 0.006,
                "tripped": None,
                "corrupt": None,
            },
            "lastBlock": 9990001,
            "scans": 120,
            "pools": [{"label": "HYPE/USDC"}],
        },
    )
    t1_cd = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS)
    assert t1_cd["keeper_status"]["status"] == "BREAKER_COOLDOWN"
    assert t1_cd["keeper_status"]["breaker_cooldown"] is True
    assert t1_cd["keeper_status"]["breaker_tripped"] is False
    assert _gate_map(t1_cd)["mev_keeper_status"]["category"] == tgp.CATEGORY_SYSTEM_OK
    assert _gate_map(t1_cd)["mev_keeper_status"]["severity"] == tgp.SEVERITY_WARN

    # Corrupt breaker_state.json reported in v2.2 breakerDetail -> SYSTEM_BLOCKER
    _write_json(
        kpath,
        {
            "asOfUtc": RECENT_ISO,
            "kitVersion": 2.2,
            "mode": "LIVE_ARMED_ATOMIC",
            "executor": "0xAaBbCcDdEeFf0011223344556677889900aAbBcC",
            "virtualExecutor": False,
            "armed": True,
            "breaker": "BREAKER_STATE_CORRUPT: breaker_state.json is not valid JSON",
            "breakerDetail": {
                "consecutiveReverts": 0,
                "cooldownUntilUtc": None,
                "tripped": None,
                "corrupt": "BREAKER_STATE_CORRUPT: breaker_state.json is not valid JSON",
            },
            "lastBlock": 9990001,
            "scans": 120,
            "pools": [{"label": "HYPE/USDC"}],
        },
    )
    t1_corrupt = tgp.evaluate_mev_track(root, now_ms=BASE_NOW_MS)
    assert t1_corrupt["keeper_status"]["status"] == "BREAKER_CORRUPT"
    assert t1_corrupt["keeper_status"]["breaker_corrupt"] is True
    assert t1_corrupt["keeper_status"]["breaker_tripped"] is True
    assert _gate_map(t1_corrupt)["mev_keeper_status"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


def test_tracks_breakdown_separates_monday_mev_from_tuesday_funded_and_preserves_legacy_keys(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    # Disarm Tuesday mainnet only -> Monday MEV stays GO, Tuesday funded is HOLD_OWNER_GATES
    (root / "state" / "mainnet" / "ARMED").unlink()
    snap = tgp.build_tuesday_golive_snapshot(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert tgp.verify_tuesday_golive_snapshot(snap) is True

    # 100% of legacy top-level keys preserved
    legacy_keys = {
        "schema",
        "paper_shadow_only",
        "live_order_capable",
        "three_plane_isolated",
        "now_ms",
        "now_utc",
        "overall_verdict",
        "summary",
        "track1_flashloan_mev",
        "track2_funded_mainnet",
        "system_blockers",
        "owner_checklist",
        "content_sha256",
    }
    assert legacy_keys <= set(snap.keys())
    assert "tracks" in snap

    monday = snap["tracks"]["monday_zero_capital_mev"]
    tuesday = snap["tracks"]["tuesday_funded_hl_strategies"]
    assert monday["verdict"] == tgp.VERDICT_GO
    assert monday["ready"] is True
    assert monday["capital_posture"] == "ZERO_COLLATERAL_FLASH_LOAN"
    assert monday["readiness_pct"] == "100"
    assert monday["system_blocker_ids"] == []
    assert monday["owner_action_ids"] == []

    assert tuesday["verdict"] == tgp.VERDICT_HOLD_OWNER_GATES
    assert tuesday["ready"] is False
    assert tuesday["capital_posture"] == "FUNDED_MAINNET_CAPITAL"
    assert tuesday["owner_action_ids"] == ["mainnet_armed"]
    assert tuesday["mainnet_armed_non_empty"] is False

    # Tampering tracks verdict/ready even with recomputed SHA-256 is rejected
    forged = copy.deepcopy(snap)
    forged["tracks"]["tuesday_funded_hl_strategies"]["verdict"] = tgp.VERDICT_GO
    forged["tracks"]["tuesday_funded_hl_strategies"]["ready"] = True
    raw = {k: v for k, v in forged.items() if k != "content_sha256"}
    forged["content_sha256"] = hashlib.sha256(tgp._canonical_json(raw)).hexdigest()
    assert tgp.verify_tuesday_golive_snapshot(forged) is False


def test_check_mev_launch_lock_validates_sealed_bytecode_sha256_on_real_repo_and_rejects_drift(tmp_path: Path):
    expected = "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642"
    assert tgp.SEALED_EXECUTOR_BYTECODE_SHA256 == expected

    real_lock = tgp.check_mev_launch_lock(REPO_ROOT)
    assert real_lock["ok"] is True
    assert real_lock["expected_bytecode_sha256"] == expected
    assert real_lock["matches_sealed_bytecode"] is True
    sealed_count = len(json.loads((REPO_ROOT / "mev_bot" / "launch_lock.json").read_text(encoding="utf-8"))["files"])
    assert real_lock["expected_file_count"] >= 16
    assert real_lock["verified_file_count"] == real_lock["expected_file_count"]
    assert real_lock["expected_file_count"] == sealed_count

    # Synthetic fixture with non-sealed bytecode SHA fails strict check_mev_launch_lock()
    root = _build_full_go_repo(tmp_path)
    drifted = tgp.check_mev_launch_lock(root)
    assert drifted["ok"] is False
    assert drifted["matches_sealed_bytecode"] is False
    assert any("BYTECODE_SEAL_MISMATCH" in err for err in drifted["errors"])

    # Updating launch_lock.json to the sealed SHA makes check_mev_launch_lock pass
    lock_path = root / "mev_bot" / "launch_lock.json"
    doc = json.loads(lock_path.read_text(encoding="utf-8"))
    doc["expectedBytecodeSha256"] = expected
    _write_json(lock_path, doc)
    sealed = tgp.check_mev_launch_lock(root)
    assert sealed["ok"] is True
    assert sealed["matches_sealed_bytecode"] is True


def test_mainnet_armed_honestly_flags_absent_empty_and_non_empty(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    armed_file = root / "state" / "mainnet" / "ARMED"

    # 1. Valid JSON ARMED receipt -> honestly flagged as present, valid & non-empty
    snap_armed = tgp.build_tuesday_golive_snapshot(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert snap_armed["track2_funded_mainnet"]["flags"]["armed_present"] is True
    assert snap_armed["track2_funded_mainnet"]["flags"]["armed_non_empty"] is True
    assert snap_armed["tracks"]["tuesday_funded_hl_strategies"]["mainnet_armed_non_empty"] is True
    armed_gate = _gate_map(snap_armed["track2_funded_mainnet"])["mainnet_armed"]
    assert armed_gate["category"] == tgp.CATEGORY_SYSTEM_OK
    assert "non-empty" in armed_gate["detail"].lower()

    # 2. Empty (0-byte or whitespace) ARMED -> fails closed as SYSTEM_BLOCKER
    _write(armed_file, "   \n")
    snap_empty = tgp.build_tuesday_golive_snapshot(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert snap_empty["track2_funded_mainnet"]["flags"]["armed_present"] is True
    assert snap_empty["track2_funded_mainnet"]["flags"]["armed_non_empty"] is False
    assert snap_empty["tracks"]["tuesday_funded_hl_strategies"]["mainnet_armed_non_empty"] is False
    empty_gate = _gate_map(snap_empty["track2_funded_mainnet"])["mainnet_armed"]
    assert empty_gate["category"] == tgp.CATEGORY_SYSTEM_BLOCKER
    assert snap_empty["track2_funded_mainnet"]["verdict"] == tgp.VERDICT_BLOCKED_SYSTEM_FAULTS

    # 3. Absent ARMED -> OWNER_ACTION (ships disarmed)
    armed_file.unlink()
    snap_absent = tgp.build_tuesday_golive_snapshot(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=SAMPLE_BYTECODE_SHA)
    assert snap_absent["track2_funded_mainnet"]["flags"]["armed_present"] is False
    assert snap_absent["track2_funded_mainnet"]["flags"]["armed_non_empty"] is False
    assert snap_absent["tracks"]["tuesday_funded_hl_strategies"]["mainnet_armed_non_empty"] is False
    assert _gate_map(snap_absent["track2_funded_mainnet"])["mainnet_armed"]["category"] == tgp.CATEGORY_OWNER_ACTION


# ===========================================================================
# R-043 (audit 2026-12-05, ARM-3): empty readiness, config-scored vs behaviour-exercised DR drills
# ===========================================================================

def test_mainnet_readiness_with_an_empty_item_list_is_a_system_blocker(tmp_path: Path):
    """The audit's probe wrote {"ready": true, "items": []} by hand and the gate read it as green: no check ran, so it is never ready."""
    root = _build_full_go_repo(tmp_path)
    rpath = root / "state" / "mainnet" / "readiness.json"
    rdoc = json.loads(rpath.read_text(encoding="utf-8"))
    rdoc["items"], rdoc["ready"] = [], True
    _write_json(rpath, rdoc)
    gate = _gate_map(tgp.evaluate_live_account_track(root, now_ms=BASE_NOW_MS))["mainnet_readiness"]
    assert gate["category"] == tgp.CATEGORY_SYSTEM_BLOCKER and gate["ok"] is False


def _reseal_dr(snap: dict) -> dict:
    body = {k: v for k, v in snap.items() if k != "content_sha256"}
    snap["content_sha256"] = hashlib.sha256(tgp._canonical_json(body)).hexdigest()
    return snap


def test_dr_gate_names_config_scored_and_behaviour_exercised_with_the_commit(tmp_path: Path):
    root = _build_full_go_repo(tmp_path)
    ok, detail, summary = tgp._evaluate_dr_drill_file(root / "state" / "dr_drill.json", now_ms=BASE_NOW_MS)
    snap = json.loads((root / "state" / "dr_drill.json").read_text(encoding="utf-8"))
    assert ok and summary["behaviour_passed_count"] == 5 and summary["code_commit"] == snap["code_under_test"]["commit"]
    assert "config scored" in detail and "behaviour drills exercised the code at " + snap["code_under_test"]["commit"][:12] in detail


@pytest.mark.parametrize("break_it", ["behaviour_failed", "behaviour_missing", "empty_checks", "v1_schema", "commit_unknown"])
def test_dr_gate_refuses_a_snapshot_without_passed_behaviour_drills(tmp_path: Path, break_it: str):
    root = _build_full_go_repo(tmp_path)
    path = root / "state" / "dr_drill.json"
    snap = json.loads(path.read_text(encoding="utf-8"))
    if break_it == "behaviour_failed":                      # honest: a module missing, sealed as such
        d = snap["behaviour_drills"][0]
        d.update({"status": "FAIL", "passed": False, "checks": [], "reasons": ["MODULE_MISSING"]})
        snap["failed_drills"], snap["all_drills_passed"], snap["behaviour_passed_count"] = [d["drill_id"]], False, 4
    elif break_it == "behaviour_missing":                   # a v1-shaped snapshot: the nine config drills only
        for key in ("behaviour_drills", "behaviour_drill_count", "behaviour_passed_count", "code_under_test"):
            snap.pop(key)
    elif break_it == "empty_checks":                        # a hand-written PASS with nothing checked
        snap["drills"][0]["checks"] = []
    elif break_it == "v1_schema":
        snap["schema"] = "apex.dr_drill.v1"
    else:
        snap["code_under_test"]["commit"] = "unknown"
        snap["failed_drills"], snap["all_drills_passed"] = [tgp.DR_CODE_UNPINNED], False
    _write_json(path, _reseal_dr(snap))
    ok, detail, summary = tgp._evaluate_dr_drill_file(path, now_ms=BASE_NOW_MS)
    assert not ok
    if break_it in ("behaviour_failed", "commit_unknown"):
        assert summary["verified"] and ("E03_" in detail or tgp.DR_CODE_UNPINNED in detail)
    else:
        assert not summary["verified"]


def test_dr_mirror_constants_match_the_verifier():
    assert tgp.DR_DRILL_SCHEMA == ddv.SCHEMA and tgp.DR_DRILL_IDS == ddv.DRILL_IDS and tgp.DR_BEHAVIOUR_IDS == ddv.BEHAVIOUR_IDS
    assert (tgp.DR_CONFIG_SCORED, tgp.DR_BEHAVIOUR_EXERCISED, tgp.DR_CODE_UNPINNED) == (
        ddv.CONFIG_SCORED, ddv.BEHAVIOUR_EXERCISED, ddv.CODE_UNPINNED)
    assert tgp._DR_SNAPSHOT_FIELDS == frozenset(ddv._SNAPSHOT_FIELDS)
