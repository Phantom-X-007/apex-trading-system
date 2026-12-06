import json
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts/zero_cap_fleet_cli.py"
NOW = 1_795_996_800_000


@pytest.fixture
def ops():
    from apex import zero_cap_fleet_ops

    return zero_cap_fleet_ops


@pytest.fixture
def bot(tmp_path):
    def write(bot_id="hyperevm_mev", *, status=None, breaker=None):
        directory = tmp_path / bot_id
        directory.mkdir(exist_ok=True)
        spec = {"bot_id": bot_id, "status_path": directory / "status.json",
                "halt_path": directory / "HALT", "breaker_path": directory / "breaker_state.json"}
        heartbeat = {"heartbeat_ms": NOW - 1000, "mode": "DRY_RUN", "chain": "hyperevm",
                     "operator_balance_native": "2.4", "operator_gas_burn_native_1h": "0.10"}
        limits = {"updated_ms": NOW - 1100, "tripped": False, "consecutive_reverts": 0,
                  "rolling_revert_gas_usd_1h": "0.10", "rolling_revert_gas_limit_usd": "5.00"}
        spec["status_path"].write_text(json.dumps(heartbeat | (status or {})), encoding="utf-8")
        spec["breaker_path"].write_text(json.dumps(limits | (breaker or {})), encoding="utf-8")
        return spec

    return write


@pytest.mark.parametrize(("url", "origin"), [
    ("https://example.quiknode.pro/secret/", "https://quiknode.pro"),
    ("https://example.quicknode.com/secret/", "https://quicknode.com"),
    ("https://eth-mainnet.g.alchemy.com/v2/secret", "https://alchemy.com"),
    ("https://mainnet.infura.io/v3/secret", "https://infura.io"),
    ("https://mainnet.helius-rpc.com/?api-key=secret", "https://helius-rpc.com"),
    ("https://eth-mainnet.blastapi.io/secret", "https://blastapi.io"),
    ("https://rpc.ankr.com/eth/secret", "https://ankr.com"),
    ("wss://user:secret@rpc.example:443/path", "wss://rpc.example:443"),
    ("https://user:abc@secret@rpc.example/a?x=secret#secret", "https://rpc.example"),
    ("https://rpc.example/custom/secret?q=secret", "https://rpc.example"),
    ("https://user%40here:secret@rpc.example:443", "https://rpc.example:443"),
    ("https://user:secret@[::1]:8545/path", "https://[::1]:8545"),
    ("https://rpc.example/secret", "https://rpc.example"),
])
def test_redaction_removes_all_url_credentials(ops, url, origin):
    assert ops.redact_url(url) == origin


def test_redaction_handles_embedded_urls_and_bare_credentials(ops):
    text = "rpc=https://rpc.example?token=secret and api-key=secret token='secret with spaces'"
    assert ops.redact_url(text) == (
        "rpc=https://rpc.example and api-key=[redacted] token=[redacted]"
    )


@pytest.mark.parametrize(("status", "breaker", "want"), [
    ({}, {}, "RUNNING_DRY_RUN"),
    ({"mode": "LIVE"}, {}, "RUNNING_LIVE"),
    ({"heartbeat_ms": NOW - 120_001}, {}, "STALE"),
    ({"heartbeat_ms": NOW + 1}, {}, "CORRUPT"),
    ({}, {"updated_ms": NOW - 120_001}, "STALE"),
    ({}, {"tripped": True}, "HALTED"),
    ({}, {"rolling_revert_gas_usd_1h": "5.00"}, "HALTED"),
    ({"operator_balance_native": "0.149"}, {}, "HALTED"),
    ({"operator_balance_native": -1}, {}, "CORRUPT"),
    ({"operator_balance_native": False}, {}, "CORRUPT"),
    ({"operator_balance_native": 0.6}, {}, "CORRUPT"),
    ({"operator_gas_burn_native_1h": "NaN"}, {}, "CORRUPT"),
    ({}, {"rolling_revert_gas_usd_1h": "Infinity"}, "CORRUPT"),
    ({}, {"consecutive_reverts": -1}, "CORRUPT"),
    ({"mode": "UNKNOWN"}, {}, "CORRUPT"),
])
def test_health_fails_closed(ops, bot, status, breaker, want):
    result = ops.audit_bot_health(**bot(status=status, breaker=breaker), now_ms=NOW)
    assert result["state"] == want


@pytest.mark.parametrize("key", ["status_path", "breaker_path"])
def test_missing_and_corrupt_telemetry(ops, bot, key):
    spec = bot()
    spec[key].unlink()
    assert ops.audit_bot_health(**spec, now_ms=NOW)["state"] == "MISSING"
    spec[key].write_text("{truncated", encoding="utf-8")
    assert ops.audit_bot_health(**spec, now_ms=NOW)["state"] == "CORRUPT"


def test_halt_file_takes_precedence_without_reading_its_contents(ops, bot):
    spec = bot()
    spec["halt_path"].write_text("private incident notes", encoding="utf-8")
    spec["status_path"].unlink()
    result = ops.audit_bot_health(**spec, now_ms=NOW)
    assert result["state"] == "HALTED"
    assert "private incident notes" not in str(result)


def test_runway_uses_exact_native_amounts(ops, bot):
    result = ops.audit_bot_health(**bot(), now_ms=NOW)
    assert result["runway_hours"] == Decimal("24")
    assert result["runway_days"] == Decimal("1")
    assert result["rolling_revert_gas_usd_1h"] == Decimal("0.10")


@pytest.mark.parametrize(("mode", "other", "verdict"), [
    ("DRY_RUN", {}, "READY_DRY_RUN"),
    ("LIVE", {}, "LIVE_ACTIVE"),
    ("LIVE", {"heartbeat_ms": NOW - 120_001}, "DEGRADED"),
    ("LIVE", {"operator_balance_native": "0"}, "HALTED"),
])
def test_fleet_verdict_precedence_and_burn(ops, bot, mode, other, verdict):
    first = bot(status={"mode": mode})
    second = bot("felix_cdp", status=other, breaker={"rolling_revert_gas_usd_1h": "0.20"})
    result = ops.aggregate_fleet_status([second, first], now_ms=NOW)
    assert result["fleet_verdict"] == verdict
    assert result["total_rolling_revert_gas_usd_1h"] == (
        None if verdict == "DEGRADED" else Decimal("0.30")
    )
    assert result["halt_paths"] == [str(second["halt_path"]), str(first["halt_path"])]


def ledger_event(**overrides):
    return {"event_id": "receipt-1", "chain": "hyperevm", "strategy": "arb",
            "gross_profit_usd": "1.03", "gas_spent_usd": "0.02", "revert_gas_usd": "0.01",
            "swept_to_treasury_usd": "0.50", "treasury_received_usd": "0.50",
            "operator_topup_usd": "0.10"} | overrides


def test_treasury_conservation_and_attribution(ops):
    result = ops.reconcile_treasury_ledger([ledger_event()], opening_treasury_usd=Decimal("2"))
    assert result["totals"]["net_profit_usd"] == Decimal("1.00")
    assert result["totals"]["operator_topup_usd"] == Decimal("0.10")
    assert result["expected_operator_working_capital_usd"] == Decimal("2.50")
    assert result["conservation_ok"]
    assert result["attribution"][0]["strategy"] == "arb"


def test_treasury_detects_unmatched_sweep_and_observed_balance(ops):
    result = ops.reconcile_treasury_ledger(
        [ledger_event(treasury_received_usd="0.48")], observed_operator_working_capital_usd="0.49"
    )
    assert result["attribution"][0]["unreconciled_delta_usd"] == Decimal("0.02")
    assert result["operator_working_capital_delta_usd"] == Decimal("0.01")
    assert not result["conservation_ok"]


def test_ledger_hash_is_order_independent_and_commits_to_amounts(ops):
    first = ledger_event()
    second = ledger_event(event_id="receipt-2", chain="sui", strategy="ptb")
    reconcile = ops.reconcile_treasury_ledger
    original = reconcile([first, second])
    assert len(original["attribution"]) == 2
    assert original["ledger_sha256"] == reconcile([second, first])["ledger_sha256"]
    assert original["ledger_sha256"] != reconcile([first, second | {"gross_profit_usd": "2"}])["ledger_sha256"]


@pytest.mark.parametrize("bad", [0.1, True, "NaN", "Infinity", Decimal("-Infinity"), "-0.01"])
@pytest.mark.parametrize("field", ["gas_spent_usd", "revert_gas_usd", "operator_topup_usd"])
def test_treasury_rejects_invalid_amounts(ops, field, bad):
    with pytest.raises(ValueError):
        ops.reconcile_treasury_ledger([ledger_event(**{field: bad})])


def test_treasury_rejects_duplicate_event_ids(ops):
    with pytest.raises(ValueError):
        ops.reconcile_treasury_ledger([ledger_event(), ledger_event()])


@pytest.mark.parametrize(("chain", "chain_method", "height_method", "identifier", "height", "want"), [
    ("hyperevm", "eth_chainId", "eth_blockNumber", "0x3e7", "0x2a", "OK"),
    ("hyperevm", "eth_chainId", "eth_blockNumber", "0x1", "0x2a", "CHAIN_MISMATCH"),
    ("hyperevm", "eth_chainId", "eth_blockNumber", "0x3e7", False, "INVALID_RESPONSE"),
    ("sui", "sui_getChainIdentifier", "sui_getLatestCheckpointSequenceNumber", "35834a8a", "42", "OK"),
    ("sui", "sui_getChainIdentifier", "sui_getLatestCheckpointSequenceNumber", "4c78adac", "42", "CHAIN_MISMATCH"),
])
def test_probe_checks_chain_and_height(ops, chain, chain_method, height_method, identifier, height, want):
    def transport(url, method, timeout_s):
        return {chain_method: identifier, height_method: height}[method]

    [result] = ops.probe_rpc_endpoints([{ "chain": chain, "url": "https://rpc.example/v2/secret"}],
                                       transport=transport)
    assert result["status"] == want
    assert result["endpoint"] == "https://rpc.example"
    if want == "OK":
        assert result["block_height"] == 42
        assert result["latency_ms"] is None


def test_probe_does_not_echo_transport_error(ops):
    def timeout(url, method, timeout_s):
        raise TimeoutError(url)

    [result] = ops.probe_rpc_endpoints([{"chain": "sui", "url": "https://rpc.example/a?token=secret"}],
                                       transport=timeout)
    assert result["status"] == "TIMEOUT"
    assert "secret" not in str(result)


def test_probe_redacts_malformed_endpoint_without_calling_transport(ops):
    def transport(url, method, timeout_s):
        pytest.fail("Invalid URL reached transport")

    [result] = ops.probe_rpc_endpoints([{"chain": "sui", "url": "opaque-secret"}], transport=transport)
    assert result["status"] == "INVALID_RESPONSE"
    assert result["endpoint"] == "[redacted-url]"


def test_probe_sanitizes_unexpected_transport_errors(ops):
    def transport(url, method, timeout_s):
        raise RuntimeError(url)

    [result] = ops.probe_rpc_endpoints([{"chain": "sui", "url": "https://rpc.example/private-token"}],
                                       transport=transport)
    assert result["status"] == "TRANSPORT_ERROR"
    assert "private-token" not in str(result)


def test_snapshot_is_stable_and_commits_to_telemetry(ops, bot):
    first, second = bot(), bot("felix_cdp")
    build = ops.build_fleet_preflight_snapshot
    original = build([first, second], now_ms=NOW, events=[ledger_event()])
    assert original["schema"] == "apex.zero_cap_fleet_ops.v1"
    assert original["snapshot_sha256"] == build(
        [second, first], now_ms=NOW, events=[ledger_event()]
    )["snapshot_sha256"]
    assert original["snapshot_sha256"] != build([second], now_ms=NOW)["snapshot_sha256"]


def run_cli(*args):
    return subprocess.run([sys.executable, str(CLI), *map(str, args)], cwd=ROOT,
                          capture_output=True, text=True, env=os.environ.copy())


def test_cli_sample_outputs_consistent_snapshot(tmp_path):
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    result = run_cli("--sample", "--out", first)
    assert result.returncode == 0, result.stderr
    assert "READY_DRY_RUN" in result.stdout
    assert run_cli("--sample", "--out", second).returncode == 0
    assert first.read_bytes() == second.read_bytes()
    assert json.loads(first.read_text())["treasury"]["conservation_ok"]


def test_cli_prints_halt_commands_without_writing_halt_files(tmp_path):
    result = run_cli("--show-halt-commands", "--root", tmp_path)
    assert result.returncode == 0, result.stderr
    expected = {"mev_bot", "sui_mev_bot", "keepers_evm", "evm_hidden_edges_bot"}
    for directory in expected:
        assert f"state/paper/{directory}/HALT" in result.stdout
    assert result.stdout.count("New-Item -ItemType File") == 6
    assert result.stdout.count("touch --") == 6
    assert list(tmp_path.iterdir()) == []


def test_cli_default_audit_checks_the_sealed_launch_files(tmp_path):
    output = tmp_path / "audit.json"
    result = run_cli("--out", output)
    snapshot = json.loads(output.read_text(encoding="utf-8"))
    manifest = json.loads((ROOT / "mev_bot/launch_lock.json").read_text(encoding="utf-8"))
    assert snapshot["launch_lock"]["status"] == "VERIFIED"
    assert snapshot["launch_lock"]["checked_files"] == manifest["lockedFileCount"] == len(manifest["files"])
    assert snapshot["launch_lock"]["checked_files"] >= 15
    assert len(snapshot["fleet"]["bots"]) == 6
    assert len(snapshot["fleet"]["halt_paths"]) == 4
    assert "Launch lock: VERIFIED" in result.stdout


def test_cli_fails_closed_on_injected_launch_manifest(tmp_path):
    directory = tmp_path / "mev_bot"
    directory.mkdir()
    manifest = json.loads((ROOT / "mev_bot/launch_lock.json").read_text(encoding="utf-8"))
    manifest["files"][".env"] = "0" * 64
    (directory / "launch_lock.json").write_text(json.dumps(manifest), encoding="utf-8")
    output = tmp_path / "report.json"
    result = run_cli("--root", tmp_path, "--out", output)
    assert result.returncode == 2
    assert ".env" not in result.stdout + result.stderr
    assert json.loads(output.read_text(encoding="utf-8"))["launch_lock"]["checked_files"] == 0


LOCK = ROOT / "mev_bot/launch_lock.json"
EXECUTOR_BYTECODE_SHA256 = "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642"


@pytest.fixture
def sealed_kit(tmp_path):
    """A copy of the real sealed kit that a test can tamper with without touching the repo."""
    manifest = json.loads(LOCK.read_text(encoding="utf-8"))
    for relative in [*manifest["files"], "mev_bot/launch_lock.json"]:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / relative).read_bytes())

    def rewrite(mutate):
        edited = json.loads(LOCK.read_text(encoding="utf-8"))
        mutate(edited)
        (tmp_path / "mev_bot/launch_lock.json").write_text(json.dumps(edited), encoding="utf-8")

    return tmp_path, manifest, rewrite


def test_launch_lock_passes_the_real_sealed_manifest(ops):
    manifest = json.loads(LOCK.read_text(encoding="utf-8"))
    assert manifest["expectedBytecodeSha256"] == EXECUTOR_BYTECODE_SHA256
    result = ops.audit_launch_lock(ROOT)
    assert result["status"] == "VERIFIED", result
    assert result["checked_files"] == manifest["lockedFileCount"] == len(manifest["files"]) >= 15
    assert "code" not in result
    assert result["artifact"] == ("VERIFIED" if (ROOT / ops._LAUNCH_ARTIFACT_PATH).exists() else "MISSING")


def test_launch_lock_accepts_a_resealed_kit_at_the_fifteen_file_floor(ops, sealed_kit):
    root, manifest, rewrite = sealed_kit
    keep = sorted(path for path in manifest["files"] if path != "contracts/ApexAtomicFlashExecutor.sol")[:14]

    def trim(edited):
        edited["files"] = {path: manifest["files"][path] for path in ["contracts/ApexAtomicFlashExecutor.sol", *keep]}
        edited["lockedFileCount"] = len(edited["files"])

    rewrite(trim)
    result = ops.audit_launch_lock(root)
    assert (result["status"], result["checked_files"]) == ("VERIFIED", 15)


@pytest.mark.parametrize("path", ["contracts/ApexAtomicFlashExecutor.sol", "mev_bot/package.json"])
def test_launch_lock_fails_closed_on_a_tampered_sealed_file(ops, sealed_kit, path):
    root, _, _ = sealed_kit
    (root / path).write_bytes((root / path).read_bytes() + b"\n// tampered\n")
    result = ops.audit_launch_lock(root)
    assert result["status"] == "INVALID"
    assert result["code"] == "SEALED_FILE_HASH_MISMATCH"
    assert result["file"] == path


def test_launch_lock_fails_closed_on_a_missing_sealed_file(ops, sealed_kit):
    root, _, _ = sealed_kit
    (root / "mev_bot/chains.mjs").unlink()
    result = ops.audit_launch_lock(root)
    assert (result["status"], result["code"]) == ("INVALID", "LAUNCH_KIT_UNREADABLE")


def test_launch_lock_fails_closed_on_a_missing_manifest(ops, tmp_path):
    result = ops.audit_launch_lock(tmp_path)
    assert (result["status"], result["checked_files"], result["code"]) == ("INVALID", 0, "LAUNCH_KIT_UNREADABLE")


def drop_to_fourteen(edited):
    # Wave 67 D3: the lock seals 28 files; keep the first 14 (the executor source sorts first), one below the 15 minimum
    for path in sorted(edited["files"])[14:]:
        del edited["files"][path]
    edited["lockedFileCount"] = len(edited["files"])


def drop_the_executor_source(edited):
    del edited["files"]["contracts/ApexAtomicFlashExecutor.sol"]
    edited["lockedFileCount"] = len(edited["files"])


@pytest.mark.parametrize(("mutate", "code"), [
    (lambda edited: edited.update(lockedFileCount=edited["lockedFileCount"] - 1), "LAUNCH_SEAL_COUNT_MISMATCH"),
    (lambda edited: edited.update(lockedFileCount=str(edited["lockedFileCount"])), "LAUNCH_SEAL_COUNT_MISMATCH"),
    (lambda edited: edited.update(lockedFileCount=True), "LAUNCH_SEAL_COUNT_MISMATCH"),
    (drop_to_fourteen, "LAUNCH_SEAL_COUNT_MISMATCH"),
    (drop_the_executor_source, "LAUNCH_SEAL_COUNT_MISMATCH"),
    (lambda edited: edited.update(expectedBytecodeSha256="0" * 64), "LAUNCH_SEAL_BYTECODE_MISMATCH"),
    (lambda edited: edited.update(schema="APEX_MEV_LAUNCH_LOCK_V1"), "UNRECOGNIZED_LAUNCH_SEAL"),
    (lambda edited: edited.update(files=["not", "a", "mapping"]), "LAUNCH_SEAL_COUNT_MISMATCH"),
    (lambda edited: edited["files"].update({".env": "0" * 64}), "LAUNCH_SEAL_COUNT_MISMATCH"),
    (lambda edited: edited["files"].update({"../.env": "0" * 64}), "LAUNCH_SEAL_COUNT_MISMATCH"),
    (lambda edited: edited["files"].update({"mev_bot/chains.mjs": "XYZ"}), "LAUNCH_SEAL_INVALID_ENTRY"),
    (lambda edited: edited["files"].update({"mev_bot/chains.mjs": "A" * 64}), "LAUNCH_SEAL_INVALID_ENTRY"),
])
def test_launch_lock_fails_closed_on_a_mismatched_manifest(ops, sealed_kit, mutate, code):
    root, _, rewrite = sealed_kit
    rewrite(mutate)
    result = ops.audit_launch_lock(root)
    assert (result["status"], result["checked_files"], result["code"]) == ("INVALID", 0, code)


@pytest.mark.parametrize("injected", [".env", "../.env", "/etc/passwd", "C:/Windows/win.ini", "mev_bot/../.env",
                                      "mev_bot\\chains.mjs", "state/mainnet/ARMED"])
def test_launch_lock_rejects_injected_paths_before_reading_anything(ops, sealed_kit, injected):
    root, manifest, rewrite = sealed_kit

    def inject(edited):
        edited["files"][injected] = "0" * 64
        edited["lockedFileCount"] = len(edited["files"])

    rewrite(inject)
    result = ops.audit_launch_lock(root)
    assert (result["status"], result["checked_files"], result["code"]) == (
        "INVALID", 0, "LAUNCH_SEAL_INVALID_ENTRY")
    assert injected not in json.dumps(result)


def test_launch_lock_rejects_duplicate_manifest_keys(ops, sealed_kit):
    root, _, _ = sealed_kit
    lock = root / "mev_bot/launch_lock.json"
    text = lock.read_text(encoding="utf-8")
    lock.write_text(text.replace('"schema"', '"schema": "APEX_MEV_LAUNCH_LOCK_V2", "schema"', 1), encoding="utf-8")
    assert ops.audit_launch_lock(root)["code"] == "LAUNCH_KIT_UNREADABLE"


def test_launch_lock_fails_closed_on_a_mismatched_compiled_artifact(ops, sealed_kit):
    root, _, _ = sealed_kit
    artifact = root / "mev_bot/artifacts/ApexAtomicFlashExecutor.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text(json.dumps({"bytecode": "0x6080"}), encoding="utf-8")
    result = ops.audit_launch_lock(root)
    assert (result["status"], result["code"], result["artifact"]) == (
        "INVALID", "ARTIFACT_HASH_MISMATCH", "INVALID")
    assert result["checked_files"] >= 15


def test_cli_fails_closed_on_a_tampered_sealed_file(sealed_kit, tmp_path_factory):
    root, _, _ = sealed_kit
    (root / "mev_bot/keeper_engine.mjs").write_bytes(b"// tampered\n")
    output = tmp_path_factory.mktemp("report") / "audit.json"
    result = run_cli("--root", root, "--out", output)
    lock = json.loads(output.read_text(encoding="utf-8"))["launch_lock"]
    assert result.returncode == 2
    assert (lock["status"], lock["code"], lock["file"]) == (
        "INVALID", "SEALED_FILE_HASH_MISMATCH", "mev_bot/keeper_engine.mjs")


def test_cli_reconciles_local_ledger(tmp_path):
    ledger = tmp_path / "receipts.json"
    ledger.write_text(json.dumps({
        "events": [ledger_event()], "opening_treasury_usd": "2",
        "observed_operator_working_capital_usd": "2.50",
    }), encoding="utf-8")
    output = tmp_path / "audit.json"
    result = run_cli("--root", tmp_path, "--ledger", ledger, "--out", output)
    assert result.returncode == 2  # Missing fleet and lock still make the overall audit fail.
    assert "Treasury: RECONCILED" in result.stdout
    assert json.loads(output.read_text(encoding="utf-8"))["treasury"]["totals"]["net_profit_usd"] == "1"


def test_keeper_legacy_window_distinguishes_one_hour_and_policy_burn(ops, bot):
    spec = bot()
    spec["status_path"].write_text(json.dumps({
        "asOfUtc": "2026-11-30T00:00:00Z", "mode": "DRY_RUN_WS_KEEPER", "armed": False,
        "breaker": "OK", "breakerPolicy": {"revertWindowS": 7200, "maxRollingRevertGasUsd": 5},
        "breakerDetail": {"consecutiveReverts": 1, "corrupt": None, "persistError": None},
        "operator_balance_native": "2.4", "operator_gas_burn_native_1h": "0.10",
    }), encoding="utf-8")
    spec["breaker_path"].write_text(json.dumps({
        "schema": "APEX_MEV_BREAKER_V2", "dailyGasWei": "100", "cooldownUntil": 0,
        "consecutiveReverts": 1, "tripped": None, "haltWritten": False,
        "revertWindow": [{"t": NOW - 3_600_000, "usd": "0.3"}, {"t": NOW - 3_600_001, "usd": "4.7"}],
    }), encoding="utf-8")
    stamp_ns = (NOW - 1000) * 1_000_000
    os.utime(spec["breaker_path"], ns=(stamp_ns, stamp_ns))
    result = ops.audit_bot_health(**spec, now_ms=NOW)
    assert result["state"] == "HALTED"
    assert result["rolling_revert_gas_usd_1h"] == Decimal("0.3")
