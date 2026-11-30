import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path

import pytest

from apex import core_bridge

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts/run_4chain_zero_cap_preflight.py"


def test_harness_entry_points_exist():
    assert importlib.util.find_spec("apex.zero_cap_4chain_deployment_harness") is not None
    assert CLI.is_file()


@pytest.fixture
def harness():
    from apex import zero_cap_4chain_deployment_harness

    return zero_cap_4chain_deployment_harness


def test_offline_snapshot_has_four_fail_closed_tracks(harness):
    def unexpected_probe(*args):
        pytest.fail("Default snapshot attempted a public RPC")

    snapshot = harness.run_4chain_preflight_snapshot(environ={}, rpc_transport=unexpected_probe)
    assert snapshot["schema"] == "apex.zero_cap_4chain_preflight.v1"
    assert snapshot["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert snapshot["live_order_capable"] is False
    assert set(snapshot["chains"]) == {"evm", "solana", "sui", "hyperevm"}
    assert all(chain["status"] == "BLOCKED" for chain in snapshot["chains"].values())
    assert all(result == "NOT_REQUESTED" for result in snapshot["public_rpc"].values())
    assert snapshot["launch_lock"]["checked_files"] == 18
    assert snapshot["launch_lock"]["source_sha256"] == (
        "83718c4da2b6530e0a7f1d04522e84f5c161d619242812c637e98c3f99fb2e79"
    )
    assert snapshot["chains"]["hyperevm"]["corewriter_cross_domain_atomic"] is False
    for name, total in (("starter", Decimal(150)), ("full", Decimal(450))):
        tier = snapshot["gas_plan"][name]
        assert sum(map(Decimal, tier["allocations_usd"].values())) == Decimal(tier["total_usd"]) == total
    assert harness.verify_snapshot(snapshot)
    snapshot["chains"]["sui"]["status"] = "READY"
    assert not harness.verify_snapshot(snapshot)


def test_environment_metadata_never_escapes_and_arming_fails_closed(harness):
    class RestrictedEnv(dict):
        def get(self, name, default=None):
            assert name in self.allowed
            return super().get(name, default)

    secret = "secret-string-for-rpc-path"
    address = "0x" + "ab" * 20
    env = RestrictedEnv(EVM_RPC_ARB=f"https://private.invalid/{secret}",
                        EVM_RPC_BASE="not-a-url", EVM_FLASH_EXECUTOR_ADDR=address,
                        SOLANA_BOT_LIVE_ARMED="ambiguous")
    env.allowed = {
        "EVM_RPC_ARB", "EVM_RPC_BASE", "EVM_RPC_OP", "EVM_RPC_ETH",
        "EVM_FLASH_EXECUTOR_ADDR", "EVM_GAS_WALLET_CONFIGURED", "EVM_MEV_LIVE_ARMED",
        "SOLANA_PRIVATE_RPC_CONFIGURED", "JITO_BLOCK_ENGINE_CONFIGURED",
        "SOLANA_GAS_WALLET_CONFIGURED", "SOLANA_BOT_LIVE_ARMED",
        "SUI_PRIVATE_RPC_CONFIGURED", "SUI_GAS_WALLET_CONFIGURED", "SUI_PTB_LIVE_ARMED",
        "HYPEREVM_RPC_CONFIGURED", "HYPEREVM_GAS_WALLET_CONFIGURED", "HYPEREVM_BOT_LIVE_ARMED",
        "APEX_MULTICHAIN_LIVE_ARMED", "APEX_DEPLOY_ARMED", "SOL_JITO_LIVE_ARMED", "SUI_MEV_LIVE_ARMED",
        "APEX_MEV_LIVE_ARMED", "APEX_FELIX_LIVE_ARMED", "HIDDEN_EDGES_LIVE_ARMED",
    }
    snapshot = harness.run_4chain_preflight_snapshot(environ=env)
    assert snapshot["chains"]["evm"]["environment"]["EVM_RPC_ARB"] is True
    assert snapshot["chains"]["evm"]["environment"]["EVM_RPC_BASE"] is False
    assert snapshot["chains"]["evm"]["environment"]["EVM_FLASH_EXECUTOR_ADDR"] is True
    assert snapshot["chains"]["solana"]["checks"]["disarmed"] is False
    raw = json.dumps(snapshot)
    for value in (secret, address, "private.invalid", "ambiguous", str(ROOT)):
        assert value not in raw


def test_public_probes_refuse_errors_and_check_mainnet_results(harness):
    responses = {
        "arbitrum": "0xa4b1", "base": "0x1", "optimism": "0xa", "ethereum": "0x1",
        "solana": True, "sui": {"epoch": "123", "protocolVersion": "99"}, "hyperevm": "0x3e7",
    }
    visited = {}

    def transport(network, request, timeout):
        assert request["method"] in {"eth_chainId", "getSlot", "suix_getLatestSuiSystemState"}
        assert request["params"] == []
        assert 0 < timeout <= 5
        visited[network] = request["method"]
        if network == "hyperevm":
            raise TimeoutError("https://private.invalid/api-token")
        return {"jsonrpc": "2.0", "id": request["id"], "result": responses[network]}

    snapshot = harness.run_4chain_preflight_snapshot(
        environ={}, probe_public_rpcs=True, rpc_transport=transport,
    )
    assert set(visited) == set(responses)
    assert snapshot["public_rpc"] == {
        "arbitrum": "PASS", "base": "INVALID_RESPONSE", "optimism": "PASS", "ethereum": "PASS",
        "solana": "INVALID_RESPONSE", "sui": "PASS", "hyperevm": "UNAVAILABLE",
    }
    assert "api-token" not in json.dumps(snapshot)


def test_runner_armed_flag_cannot_be_hidden_by_preflight_flag(harness):
    snapshot = harness.run_4chain_preflight_snapshot(
        environ={"HYPEREVM_BOT_LIVE_ARMED": "0", "APEX_MEV_LIVE_ARMED": "1"},
    )
    assert snapshot["chains"]["hyperevm"]["checks"]["disarmed"] is False


def test_fork_evidence_requires_fresh_strictly_profitable_atomic_cases(harness, tmp_path):
    file = tmp_path / harness.FORK_EVIDENCE_PATH
    file.parent.mkdir()
    row = {
        "chain": "35834a8a", "pinned_height": 24000, "reads_only": True, "gas_runway_verified": True,
        "profitable_case_succeeded": True, "unprofitable_case_reverted": True, "principal_repaid": True,
        "no_residual_exposure": True, "no_directional_sharpe_gate": True, "flash_receipt_repaid": True,
        "deepbook_pool_params_verified": True, "gross_profit_usd": "1.35", "flash_fee_usd": "0.60",
        "gas_usd": "0.20", "tip_usd": "0.05",
        "untrusted_diagnostic": "0x" + "aa" * 32,
    }
    evidence = {
        "schema": "apex.zero_cap_4chain_fork_evidence.v1",
        "checked_at_unix_s": int(time.time()) - 2,
        "networks": {"sui": row},
    }

    def snapshot():
        file.write_text(json.dumps(evidence), encoding="utf-8")
        return harness.run_4chain_preflight_snapshot(root=tmp_path, environ={}, include_fork_evidence=True)

    report = snapshot()
    assert report["chains"]["sui"]["checks"]["fork_atomic_simulation"] is True  # net exactly 0.50
    assert report["chains"]["sui"]["status"] == "BLOCKED"
    assert row["untrusted_diagnostic"] not in json.dumps(report)
    for gross in ("0.85", "1.349999999999", "NaN", 1.35):
        row["gross_profit_usd"] = gross
        assert snapshot()["chains"]["sui"]["checks"]["fork_atomic_simulation"] is False
    row["gross_profit_usd"] = "1.35"
    evidence["checked_at_unix_s"] -= 86_401
    assert snapshot()["fork_evidence_status"] == "INVALID_OR_STALE"
    assert snapshot()["chains"]["sui"]["checks"]["fork_atomic_simulation"] is False


def test_native_benchmarks_skip_python_fallback(harness, monkeypatch):
    monkeypatch.setenv("APEX_RUST_CORE", "0")
    snapshot = harness.run_4chain_preflight_snapshot(environ={})
    assert snapshot["rust"]["native_kernels"] == 0
    assert all(group["p99_us"] is None for group in snapshot["rust"]["groups"].values())


def test_native_benchmarks_measure_current_bridge(harness):
    bridge_status = core_bridge.hot_path_status()
    routes = (bridge_status, bridge_status["solana_amm"], bridge_status["multichain_amm"])
    expected = sum(value == "rust" for group in routes for value in group["kernels"].values())
    snapshot = harness.run_4chain_preflight_snapshot(environ={})
    assert snapshot["rust"]["native_kernels"] == expected
    for name in ("solana_amm", "multichain_amm"):
        if bridge_status[name]["kernels"]["cycle_borrow"] == "rust":
            assert Decimal(snapshot["rust"]["groups"][name]["p99_us"]) > 0


def test_failed_native_solver_is_not_timed_through_python_fallback(harness, monkeypatch):
    def failed_native(*args):
        raise RuntimeError("native fixture failure")

    original_route = core_bridge._amm_route
    monkeypatch.setattr(
        core_bridge, "_amm_route",
        lambda kernel: (failed_native, "rust") if kernel == "cycle_borrow" else original_route(kernel),
    )
    snapshot = harness.run_4chain_preflight_snapshot(environ={})
    assert snapshot["rust"]["groups"]["solana_amm"]["p99_us"] is None
    assert snapshot["chains"]["solana"]["checks"]["native_solver"] is False


def test_unrecognized_seal_does_not_open_manifest_paths(harness, tmp_path):
    (tmp_path / "mev_bot").mkdir()
    manifest = json.loads((ROOT / "mev_bot/launch_lock.json").read_bytes())
    manifest["files"]["mev_bot/wallet_secret.json"] = manifest["files"].pop("mev_bot/env.example")
    (tmp_path / "mev_bot/launch_lock.json").write_text(json.dumps(manifest), encoding="utf-8")
    snapshot = harness.run_4chain_preflight_snapshot(root=tmp_path, environ={})
    assert snapshot["launch_lock"]["checked_files"] == 0
    assert snapshot["launch_lock"]["status"] == "INVALID"
    assert "wallet_secret" not in json.dumps(snapshot)


def test_changed_sealed_source_fails_closed(harness, tmp_path):
    manifest_path = ROOT / "mev_bot/launch_lock.json"
    for relative in [*json.loads(manifest_path.read_bytes())["files"], "mev_bot/launch_lock.json"]:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, target)
    with (tmp_path / "contracts/ApexAtomicFlashExecutor.sol").open("ab") as source:
        source.write(b"\n// altered")
    snapshot = harness.run_4chain_preflight_snapshot(root=tmp_path, environ={})
    assert snapshot["launch_lock"]["status"] == "INVALID"
    assert snapshot["chains"]["evm"]["checks"]["sealed_executor_source"] is False


def test_cli_json_is_written_without_live_state(harness, tmp_path):
    spec = importlib.util.spec_from_file_location("w36b_cli", CLI)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    proc = subprocess.run(
        [sys.executable, "-X", "specialize=0", str(CLI), "--json"],
        env={**os.environ, "APEX_RUST_CORE": "0"}, cwd=tmp_path, capture_output=True, text=True,
        timeout=30,
    )
    assert proc.returncode == 2
    report = json.loads(proc.stdout)
    digest = report.pop("snapshot_sha256")
    canonical = json.dumps(report, sort_keys=True, separators=(",", ":")).encode()
    assert hashlib.sha256(canonical).hexdigest() == digest
    cli.write_report(tmp_path, report | {"snapshot_sha256": digest})
    assert json.loads((tmp_path / "reports/zero_cap_4chain_preflight.json").read_bytes()) == (
        report | {"snapshot_sha256": digest}
    )
    assert not (tmp_path / "state").exists()
