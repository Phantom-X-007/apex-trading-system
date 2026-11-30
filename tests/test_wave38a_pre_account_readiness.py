"""Wave 38-A: sealed pre-account verification receipt and the public RPC probe fixes."""

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError

import pytest

from apex import pre_account_readiness_verifier as V
from apex import zero_cap_4chain_deployment_harness as H

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "apex/pre_account_readiness_verifier.py"
CLI = ROOT / "scripts/run_pre_account_readiness_check.py"
NOW = 1_796_011_000_000
LOCAL_SUITES = ("security_audit", "rust_hot_path", "mev_launch_lock", "atomic_flash_loan_engine",
                "nextgen_zero_cap_infra", "three_plane_operational_isolation")
VALID_RPC = {
    "arbitrum": "0xa4b1", "base": "0x2105", "optimism": "0xa", "ethereum": "0x1", "solana": 475_625_556,
    "sui": {"epoch": "1327", "protocolVersion": "142", "chainIdentifier": "35834a8a"}, "hyperevm": "0x3e7",
}
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58encode(raw):
    value, out = int.from_bytes(raw, "big"), ""
    while value:
        value, rem = divmod(value, 58)
        out = B58[rem] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + out


def transport_for(overrides=None):
    def transport(network, request, timeout):
        value = (overrides or {}).get(network, VALID_RPC[network])
        if isinstance(value, Exception):
            raise value
        return {"jsonrpc": "2.0", "id": request["id"], "result": value}
    return transport


def tap(total, failed=0, skipped=0):
    return (f"TAP version 13\nok 1 - x\n1..1\n# tests {total}\n# suites 1\n# pass {total - failed - skipped}\n"
            f"# fail {failed}\n# cancelled 0\n# skipped {skipped}\n# todo 0\n# duration_ms 10\n")


def soak_json(failing=()):
    bots = [{"id": bot, "ok": bot not in failing, "static": {"ok": True},
             "tests": {"ok": bot not in failing, "tests": 40, "pass": 40 - (bot in failing),
                       "fail": int(bot in failing)}} for bot in V.SOAK_BOTS]
    return json.dumps({
        "schema": "apex.bot_soak_report.v1", "verdict": "FAIL" if failing else "PASS",
        "summary": {"bots": 10, "tests_requested": True, "tests_total": 400,
                    "tests_pass": 400 - len(failing), "tests_fail": len(failing)},
        "bots": bots,
    })


class FakeRunner:
    """Stands in for node: suite results are fixed, the calls are recorded."""

    def __init__(self, fail=(), soak_failing=(), missing=False):
        self.fail, self.soak_failing, self.missing, self.calls = set(fail), soak_failing, missing, []

    def __call__(self, argv, cwd, timeout_s):
        assert 0 < timeout_s <= 1800
        self.calls.append((argv, Path(cwd)))
        if self.missing:
            return None, ""
        if argv[0] == "deploy/soak_all_bots.mjs":
            assert argv == ("deploy/soak_all_bots.mjs", "--run-tests", "--json") and Path(cwd) == ROOT
            return (1 if self.soak_failing else 0), soak_json(self.soak_failing)
        assert argv[:2] == ("--test", "--test-reporter=tap")
        name = ("mev_bot" if Path(cwd).name == "mev_bot" else "parity"
                if "remaining_evm_bots_accelerator" in argv[2] else "ofa")
        return (1, tap(50, failed=1)) if name in self.fail else (0, tap(291 if name == "mev_bot" else 30))


@pytest.fixture(scope="module")
def offline():
    def no_rpc(*args):
        raise AssertionError("an offline receipt probed an RPC")

    def no_node(*args):
        raise AssertionError("an offline receipt started node")

    return V.build_pre_account_receipt(root=ROOT, now_ms=NOW, environ={}, rpc_transport=no_rpc, runner=no_node)


@pytest.fixture(scope="module")
def cached_security(offline):
    # A 7/7 audit includes viewer_isolation, the second value _security_audit returns.
    security = dict(offline["checks"]["security_audit"])
    return security, security["ok"] is True


@pytest.fixture
def build(monkeypatch, cached_security):
    monkeypatch.setattr(V, "_security_audit", lambda root: (dict(cached_security[0]), cached_security[1]))

    def run(environ=None, overrides=None, **runner):
        return V.build_pre_account_receipt(
            root=ROOT, now_ms=NOW, environ={} if environ is None else environ, probe_public_rpcs=True,
            run_subprocesses=True, rpc_transport=transport_for(overrides), runner=FakeRunner(**runner),
        )
    return run


def dry_runs(receipt):
    return {k: v["disarmed_dry_run_passed"] for k, v in receipt["stage_1_attestations"].items()}


# ------------------------------------------------------------------------------------------------ module contract
def test_entry_points_flags_and_no_live_imports():
    assert V.PAPER_SHADOW_ONLY is True and V.LIVE_ORDER_CAPABLE is False and V.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert V.SCHEMA == "apex.pre_account_verification_receipt.v1"
    assert V.RECEIPT_PATH == Path("state/pre_account_verification_receipt.json")
    assert CLI.is_file()
    for path in (MODULE, CLI):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
        names += [node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
        assert not any(name == "apex.live" or name.startswith("apex.live.") for name in names)


def test_owner_only_fields_are_never_true_literals():
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value in V.OWNER_ONLY_FIELDS:
                    assert isinstance(value, ast.Constant) and value.value is False


# ------------------------------------------------------------------------------------------------ offline receipt
def test_offline_receipt_is_honest_about_what_did_not_run(offline):
    assert offline["schema"] == "apex.pre_account_verification_receipt.v1"
    assert offline["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert offline["paper_shadow_only"] is True and offline["live_order_capable"] is False
    assert offline["viewer_safe"] is True and offline["provenance"] == "OPERATOR_DRY_RUN"
    assert offline["disarmed"] is True
    assert offline["now_ms"] == offline["observed_at_ms"] == NOW
    checks = offline["checks"]
    assert tuple(checks) == V.CHECK_NAMES
    for name in ("mev_bot_tests", "standalone_bot_soak", "ofa_intent_solver_tests", "public_rpc_probes"):
        assert checks[name]["executed"] is False and checks[name]["ok"] is False
    assert set(checks["public_rpc_probes"]["networks"].values()) == {"NOT_REQUESTED"}
    assert checks["public_rpc_probes"]["total_count"] == 7
    assert checks["security_audit"]["total"] == 7 and checks["rust_hot_path"]["total_kernels"] == 13
    assert checks["mev_launch_lock"]["expected_files"] == 18
    assert checks["standalone_bot_soak"]["bots_total"] == 10
    assert set(offline["stage_1_attestations"]) == set(V.STAGE_1_SYSTEM_IDS)
    for row in offline["stage_1_attestations"].values():
        assert row["provenance"] == "OPERATOR_DRY_RUN" and row["observed_at_ms"] == NOW and row["disarmed"] is True
        assert row["disarmed_dry_run_passed"] is False and row["public_read_path_verified"] is False
        assert all(row[field] is False for field in V.OWNER_ONLY_FIELDS)
        assert row["engineering_checks_total"] == 5 and row["engineering_checks_passed"] <= 3
        assert row["engineering_readiness_pct"] in {"0.00", "20.00", "40.00", "60.00"}
        assert row["owner_account_steps_remaining"][-1] == "OWNER_EXPLICIT_ARMING_APPROVAL"
    summary = offline["summary"]
    assert summary["all_engineering_checks_passed"] is False
    assert summary["only_real_account_connection_remaining"] is False
    assert summary["stage_1_systems_100pct_pre_account"] == 0 and summary["stage_1_systems_total"] == 7
    assert {"mev_bot_tests", "standalone_bot_soak", "public_rpc_probes"} <= set(summary["failed_suites"])
    assert V.verify_receipt(offline)


def test_seal_is_canonical_and_tamper_evident(offline):
    body = {k: v for k, v in offline.items() if k != "snapshot_sha256"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    assert hashlib.sha256(canonical.encode()).hexdigest() == offline["snapshot_sha256"]
    tampered = json.loads(json.dumps(offline))
    tampered["summary"]["engineering_readiness_pct"] = "100.00"
    assert not V.verify_receipt(tampered)
    forged = json.loads(json.dumps(offline))
    forged["stage_1_attestations"]["ZC01_EVM_ATOMIC_FLASH_MEV"]["runner_rpc_verified"] = True
    forged_body = {k: v for k, v in forged.items() if k != "snapshot_sha256"}
    forged["snapshot_sha256"] = hashlib.sha256(json.dumps(
        forged_body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()).hexdigest()
    assert not V.verify_receipt(forged)          # resealing cannot make an owner-only claim valid
    assert not V.verify_receipt({**offline, "live_order_capable": True})
    assert not V.verify_receipt(None)


def test_receipt_is_viewer_safe(offline):
    text = json.dumps(offline)
    assert "://" not in text and not re.search(r"0x[0-9a-fA-F]{40}", text)
    for marker in (str(ROOT), ROOT.as_posix(), str(Path.home())):
        assert marker not in text
    assert V.is_viewer_safe({"sha": "a" * 64, "id": "ZC02_SOLANA_ATOMIC_JITO_BAM_KAMINO", "p99": "88.8"})
    for unsafe in ({"a": "0x" + "ab" * 20}, {"u": "https://rpc.invalid/token"}, {"p": "C:\\Users\\x"},
                   {"p": "C:/Users/x"}, {"p": "/home/user/x"}, {"k": b58encode(bytes(range(1, 33)))},
                   {"0x" + "cd" * 20: True}):
        assert not V.is_viewer_safe(unsafe)


# ------------------------------------------------------------------------------------------------ executed suites
def test_full_run_reaches_100_only_when_every_local_suite_passes(build):
    receipt = build()
    checks = receipt["checks"]
    assert checks["mev_bot_tests"] == {"ok": True, "passed": 291, "failed": 0, "skipped": 0, "total": 291,
                                       "executed": True}
    soak = checks["standalone_bot_soak"]
    assert soak["ok"] and soak["executed"] and soak["bots_passed"] == 10 and soak["tests_passed"] == 400
    assert soak["arb_ath_parity_verified"] is True and soak["arb_ath_parity_suite"]["ok"] is True
    assert checks["ofa_intent_solver_tests"]["ok"] is True
    rpc = checks["public_rpc_probes"]
    assert rpc["ok"] and rpc["passed_count"] == 7 and set(rpc["networks"].values()) == {"PASS"}
    for row in receipt["stage_1_attestations"].values():
        assert row["disarmed_dry_run_passed"] is True and row["public_read_path_verified"] is True
        assert row["dry_run_passed"] is True and all(row[field] is False for field in V.OWNER_ONLY_FIELDS)
    fleet = receipt["stage_1_attestations"]["ZC07_ZERO_CAP_STANDALONE_BOT_FLEET"]
    assert fleet["arb_ath_parity_bots"] == 10 and fleet["soak_tests_total"] == fleet["soak_tests_passed"] == 400
    local_ok = all(checks[name]["ok"] for name in LOCAL_SUITES)
    summary = receipt["summary"]
    if local_ok:      # true on a checkout with the Rust core and the compiled executor artifact
        assert summary["engineering_readiness_pct"] == "100.00"
        assert summary["all_engineering_checks_passed"] is True
        assert summary["stage_1_systems_100pct_pre_account"] == 7
        assert summary["only_real_account_connection_remaining"] is True
        assert all(r["engineering_readiness_pct"] == "100.00" for r in receipt["stage_1_attestations"].values())
    else:
        assert summary["only_real_account_connection_remaining"] is False
        assert set(summary["failed_suites"]) <= set(LOCAL_SUITES)
    assert V.verify_receipt(receipt)


def test_failed_mev_bot_suite_fails_only_its_systems(build):
    receipt = build(fail={"mev_bot"})
    assert receipt["checks"]["mev_bot_tests"]["ok"] is False and receipt["checks"]["mev_bot_tests"]["failed"] == 1
    assert dry_runs(receipt) == {
        "ZC01_EVM_ATOMIC_FLASH_MEV": False, "ZC02_SOLANA_ATOMIC_JITO_BAM_KAMINO": True,
        "ZC03_SUI_ATOMIC_PTB_ENGINE": True, "ZC04_HYPEREVM_LIQUIDATION_AND_COREWRITER": False,
        "ZC05_CLEAN_OFA_INTENT_SOLVER": True, "ZC06_DEFI_FLASH_LIQUIDATION_KEEPERS": False,
        "ZC07_ZERO_CAP_STANDALONE_BOT_FLEET": True,
    }
    assert receipt["summary"]["only_real_account_connection_remaining"] is False


def test_failed_soak_bot_and_parity_suite_block_the_fleet(build):
    receipt = build(soak_failing=("sui_mev_bot",))
    soak = receipt["checks"]["standalone_bot_soak"]
    assert soak["ok"] is False and soak["bots_passed"] == 9 and soak["tests_failed"] == 1
    assert soak["arb_ath_parity_verified"] is False
    rows = dry_runs(receipt)
    assert rows["ZC03_SUI_ATOMIC_PTB_ENGINE"] is False and rows["ZC07_ZERO_CAP_STANDALONE_BOT_FLEET"] is False
    assert rows["ZC02_SOLANA_ATOMIC_JITO_BAM_KAMINO"] is True and rows["ZC01_EVM_ATOMIC_FLASH_MEV"] is True

    receipt = build(fail={"parity"})
    soak = receipt["checks"]["standalone_bot_soak"]
    assert soak["ok"] is True and soak["arb_ath_parity_verified"] is False
    fleet = receipt["stage_1_attestations"]["ZC07_ZERO_CAP_STANDALONE_BOT_FLEET"]
    assert fleet["disarmed_dry_run_passed"] is False and fleet["arb_ath_parity_bots"] == 0


def test_missing_node_or_skipped_tests_are_never_a_pass(build, monkeypatch):
    receipt = build(missing=True)
    for name in ("mev_bot_tests", "standalone_bot_soak", "ofa_intent_solver_tests"):
        assert receipt["checks"][name]["executed"] is False and receipt["checks"][name]["ok"] is False
    assert not any(dry_runs(receipt).values())
    skipped = V._node_suite(lambda *a: (0, tap(10, skipped=1)), ("--test",), ROOT, True)
    assert skipped["executed"] is True and skipped["ok"] is False and skipped["skipped"] == 1
    garbage = V._soak(lambda *a: (0, "{not json"), ROOT, True, {"ok": True})[0]
    assert garbage["executed"] is False and garbage["ok"] is False


def test_public_network_failure_fails_only_its_systems(build):
    receipt = build(overrides={"sui": {"epoch": "x", "protocolVersion": "1"}, "hyperevm": TimeoutError("down")})
    rpc = receipt["checks"]["public_rpc_probes"]
    assert rpc["ok"] is False and rpc["passed_count"] == 5
    assert rpc["networks"]["sui"] == "INVALID_RESPONSE" and rpc["networks"]["hyperevm"] == "UNAVAILABLE"
    paths = {k: v["public_read_path_verified"] for k, v in receipt["stage_1_attestations"].items()}
    assert paths == {
        "ZC01_EVM_ATOMIC_FLASH_MEV": False, "ZC02_SOLANA_ATOMIC_JITO_BAM_KAMINO": True,
        "ZC03_SUI_ATOMIC_PTB_ENGINE": False, "ZC04_HYPEREVM_LIQUIDATION_AND_COREWRITER": False,
        "ZC05_CLEAN_OFA_INTENT_SOLVER": True, "ZC06_DEFI_FLASH_LIQUIDATION_KEEPERS": False,
        "ZC07_ZERO_CAP_STANDALONE_BOT_FLEET": False,
    }


def test_any_armed_flag_fails_the_dry_run_everywhere(build):
    receipt = build(environ={"APEX_MEV_LIVE_ARMED": "1"})
    assert receipt["disarmed"] is False
    assert all(row["disarmed"] is False for row in receipt["stage_1_attestations"].values())
    assert not any(dry_runs(receipt).values())
    assert receipt["summary"]["only_real_account_connection_remaining"] is False


def test_child_environment_carries_no_credentials(monkeypatch):
    monkeypatch.setenv("EVM_RPC_ARB", "https://private.invalid/secret")
    monkeypatch.setenv("APEX_MEV_LIVE_ARMED", "1")
    env = V._child_env()
    assert "EVM_RPC_ARB" not in env and env["APEX_MEV_LIVE_ARMED"] == "0"
    assert set(env) <= set(V._ENV_PASSTHROUGH) | set(V._ARMING_KEYS)


# ------------------------------------------------------------------------------------------------ state + CLI
def test_write_receipt_writes_only_the_state_receipt(tmp_path, offline):
    path = V.write_receipt(tmp_path, offline)
    assert path == tmp_path.resolve() / "state/pre_account_verification_receipt.json"
    assert json.loads(path.read_text(encoding="utf-8")) == offline
    assert sorted(p.name for p in (tmp_path / "state").iterdir()) == ["pre_account_verification_receipt.json"]
    with pytest.raises(ValueError):
        V.write_receipt(tmp_path, {**offline, "disarmed": False})
    path.unlink()
    path.mkdir()
    with pytest.raises(ValueError):
        V.write_receipt(tmp_path, offline)


def test_cli_prints_a_sealed_receipt_without_writing_state(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-X", "specialize=0", str(CLI), "--json"],
        env={**os.environ, "APEX_RUST_CORE": "0"}, cwd=tmp_path, capture_output=True, text=True, timeout=240,
    )
    assert proc.returncode == 2, proc.stderr[-400:]
    receipt = json.loads(proc.stdout)
    assert V.verify_receipt(receipt)
    assert receipt["checks"]["rust_hot_path"]["ok"] is False       # Python twins only: not a native pass
    assert receipt["checks"]["atomic_flash_loan_engine"]["rust_python_parity"] is False
    assert receipt["summary"]["only_real_account_connection_remaining"] is False
    assert not (tmp_path / "state").exists()


# ------------------------------------------------------------------------------------------------ harness fixes
class FakeResponse:
    def __init__(self, payload):
        self.body = BytesIO(json.dumps(payload).encode())

    def read(self, limit):
        return self.body.read(limit)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_probe_sends_user_agent_and_falls_back_to_the_mirror(monkeypatch):
    seen = []

    class Opener:
        def open(self, request, timeout):
            seen.append((request.full_url, request.get_header("User-agent"), timeout))
            if request.full_url == "https://arb1.arbitrum.io/rpc":
                raise HTTPError(request.full_url, 403, "Forbidden", {}, None)
            return FakeResponse({"jsonrpc": "2.0", "id": 1, "result": "0xa4b1"})

    def opener(*handlers):
        assert any(isinstance(h, H.ProxyHandler) for h in handlers)
        assert any(isinstance(h, H._NoRedirect) for h in handlers)
        return Opener()

    monkeypatch.setattr(H, "build_opener", opener)
    message = {"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []}
    reply = H._rpc_http("arbitrum", message, H._RPC_TIMEOUT_S)
    assert reply["result"] == "0xa4b1"
    assert [url for url, _, _ in seen] == ["https://arb1.arbitrum.io/rpc", "https://arbitrum-one-rpc.publicnode.com"]
    assert {agent for _, agent, _ in seen} == {"apex-preflight/1.0"}
    assert H._RPC_DEADLINE_S >= 2 * H._RPC_TIMEOUT_S
    assert all(len(endpoints) == 2 for endpoints in H._PUBLIC_RPC_ENDPOINTS.values())
    assert set(H._PUBLIC_RPC_ENDPOINTS) == set(H._PUBLIC_RPC)


def test_invalid_primary_reply_uses_mirror_and_total_failure_is_unavailable(monkeypatch):
    replies = {"https://rpc.hyperliquid.xyz/evm": {"jsonrpc": "2.0", "id": 1, "error": {"code": -32005}},
               "https://hyperliquid.drpc.org": {"jsonrpc": "2.0", "id": 1, "result": "0x3e7"}}
    monkeypatch.setattr(H, "_post_json", lambda url, payload, timeout, limit=0: replies[url])
    message = {"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []}
    assert H._rpc_http("hyperevm", message, 1.0)["result"] == "0x3e7"
    replies["https://hyperliquid.drpc.org"] = {"jsonrpc": "2.0", "id": 1, "result": "0x1"}
    assert H._rpc_http("hyperevm", message, 1.0)["result"] == "0x1"          # reported as INVALID_RESPONSE

    def down(*args, **kwargs):
        raise OSError("https://private.invalid/api-token")

    monkeypatch.setattr(H, "_post_json", down)
    with pytest.raises(RuntimeError):
        H._rpc_http("hyperevm", message, 1.0)
    for bad in ({**message, "params": [1]}, {**message, "method": "eth_sendRawTransaction"}, {**message, "id": 2}):
        with pytest.raises(ValueError):
            H._rpc_http("hyperevm", bad, 1.0)


def test_sui_graphql_reply_must_carry_the_mainnet_genesis_digest(monkeypatch):
    assert H._SUI_MAINNET_GENESIS_DIGEST_HEX.startswith(H._SUI_MAINNET_CHAIN)
    mainnet = b58encode(bytes.fromhex(H._SUI_MAINNET_GENESIS_DIGEST_HEX))
    graphql = {"data": {"chainIdentifier": mainnet, "epoch": {"epochId": 1327, "protocolConfigs": {"protocolVersion": 142}}}}
    mirror = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "Method not found"}}
    calls = []

    def post(url, payload, timeout, limit=0):
        calls.append((url, payload))
        return graphql if url.endswith("/graphql") else mirror

    monkeypatch.setattr(H, "_post_json", post)
    message = {"jsonrpc": "2.0", "id": 1, "method": "suix_getLatestSuiSystemState", "params": []}
    reply = H._rpc_http("sui", message, 1.0)
    assert reply["result"] == {"epoch": "1327", "protocolVersion": "142", "chainIdentifier": "35834a8a"}
    assert H._rpc_reply_passes("suix_getLatestSuiSystemState", None, reply)
    assert calls == [("https://graphql.mainnet.sui.io/graphql", {"query": H._SUI_GRAPHQL_QUERY})]
    for broken in ({"chainIdentifier": b58encode(bytes(range(7, 39))), "epoch": graphql["data"]["epoch"]},
                   {"chainIdentifier": mainnet, "epoch": {"epochId": "1327", "protocolConfigs": {"protocolVersion": 142}}},
                   {"chainIdentifier": mainnet, "epoch": {"epochId": 1327, "protocolConfigs": {"protocolVersion": 0}}}):
        graphql["data"] = broken
        assert not H._rpc_reply_passes("suix_getLatestSuiSystemState", None, H._rpc_http("sui", message, 1.0))
    graphql.update({"data": {"chainIdentifier": mainnet}, "errors": [{"message": "x"}]})
    assert not H._rpc_reply_passes("suix_getLatestSuiSystemState", None, H._rpc_http("sui", message, 1.0))
    assert not H._valid_rpc_result("suix_getLatestSuiSystemState", None,
                                   {"epoch": "1", "protocolVersion": "1", "chainIdentifier": "4c78adac"})


def test_harness_splits_engineering_from_account_blockers():
    snapshot = H.run_4chain_preflight_snapshot(environ={
        "SOLANA_PRIVATE_RPC_CONFIGURED": "1", "JITO_BLOCK_ENGINE_CONFIGURED": "1", "SOLANA_GAS_WALLET_CONFIGURED": "1",
    })
    assert H.verify_snapshot(snapshot)
    for name, chain in snapshot["chains"].items():
        assert set(chain["account_connection_blockers"]) <= set(H.ACCOUNT_CONNECTION_CHECKS)
        assert not set(chain["engineering_blockers"]) & set(H.ACCOUNT_CONNECTION_CHECKS)
        engineering = [k for k in chain["checks"] if k not in H.ACCOUNT_CONNECTION_CHECKS]
        assert chain["engineering_checks_total"] == len(engineering)
        assert chain["engineering_checks_passed"] == sum(chain["checks"][k] for k in engineering)
        assert set(chain["blockers"]) == set(chain["engineering_blockers"]) | set(chain["account_connection_blockers"])
        assert re.fullmatch(r"[0-9]{1,3}\.[0-9]{2}", chain["engineering_readiness_pct"])
        if not chain["engineering_blockers"]:
            assert chain["engineering_readiness_pct"] == "100.00"
    assert snapshot["chains"]["solana"]["account_connection_blockers"] == ["fork_gas_runway", "fork_atomic_simulation"]
    assert "executor_address_configured" in snapshot["chains"]["evm"]["account_connection_blockers"]
    summary = snapshot["pre_account_summary"]
    assert summary["public_rpc_probed"] is False and summary["public_rpc_verified"] is False
    assert summary["account_connection_remaining"] is True and summary["only_account_connection_remaining"] is False
    assert summary["public_rpc_total"] == 7
    total = sum(chain["engineering_checks_total"] for chain in snapshot["chains"].values())
    assert summary["engineering_checks_total"] == total


def test_harness_summary_counts_probes(monkeypatch):
    snapshot = H.run_4chain_preflight_snapshot(environ={}, probe_public_rpcs=True, rpc_transport=transport_for())
    summary = snapshot["pre_account_summary"]
    assert set(snapshot["public_rpc"].values()) == {"PASS"}
    assert summary["public_rpc_passed"] == 7 and summary["public_rpc_verified"] is True
    assert summary["only_account_connection_remaining"] is summary["all_engineering_checks_passed"]
