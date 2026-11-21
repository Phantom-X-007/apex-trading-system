"""Offline runtime controls; PowerShell launches are replaced by fixture captures."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
from datetime import datetime, timezone

import pytest

from apex import ops_audit as ops
from apex import runtime_release as rr


def _release(tmp_path, monkeypatch):
    source = tmp_path / "demo.py"
    source.write_text("def decision():\n    return 'deny'\n", encoding="utf-8")
    spec = importlib.util.spec_from_file_location("runtime_control_fixture", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    report = rr.record("watch", [module], tmp_path / "state/runtime_releases")
    monkeypatch.setattr(ops, "SERVICES", {"watch": ("runtime_control_fixture", "--loop", ("demo.py",))})
    rows = [{"service": "watch", "pid": os.getpid(), "started": datetime.now(timezone.utc).timestamp() - 10,
             "cwd": str(tmp_path)}]
    proof = tmp_path / "state/runtime_releases" / f"watch-{os.getpid()}.json"
    return source, report, rows, proof


def _status(tmp_path, rows):
    return ops.runtime(tmp_path, rows)["watch"]["instances"][0]["release"]["status"]


@pytest.mark.parametrize("modules", [{}, [], None, {"demo": None}, {"demo": []}])
def test_malformed_release_inventory_is_unverified_without_crashing(tmp_path, monkeypatch, modules):
    _, report, rows, proof = _release(tmp_path, monkeypatch)
    report["modules"] = modules
    proof.write_text(json.dumps(report), encoding="utf-8")
    assert _status(tmp_path, rows) == "unverified"


@pytest.mark.parametrize("field,value", [
    ("pid", -1), ("service", "testnet"), ("created", "2000-01-01T00:00:00+00:00"),
    ("created", "invalid"), ("version", 999),
])
def test_release_identity_and_version_are_bound_to_current_process(tmp_path, monkeypatch, field, value):
    _, report, rows, proof = _release(tmp_path, monkeypatch)
    report[field] = value
    proof.write_text(json.dumps(report), encoding="utf-8")
    assert _status(tmp_path, rows) == "unverified"


def test_matching_release_and_content_drift_even_with_restored_mtime(tmp_path, monkeypatch):
    source, _, rows, _ = _release(tmp_path, monkeypatch)
    assert _status(tmp_path, rows) == "recorded"
    stat = source.stat()
    source.write_text("def decision():\n    return 'allow'\n", encoding="utf-8")
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert _status(tmp_path, rows) == "changed"


@pytest.mark.parametrize("field,value", [
    ("loaded_functions", {}), ("loaded_functions", []),
    ("mismatched_functions", ["decision"]), ("source_sha256", "bad-hash"),
])
def test_release_rejects_incomplete_or_failed_function_proof(tmp_path, monkeypatch, field, value):
    _, report, rows, proof = _release(tmp_path, monkeypatch)
    next(iter(report["modules"].values()))[field] = value
    proof.write_text(json.dumps(report), encoding="utf-8")
    assert _status(tmp_path, rows) == "unverified"


def test_release_rejects_omitted_required_source(tmp_path, monkeypatch):
    _, _, rows, _ = _release(tmp_path, monkeypatch)
    monkeypatch.setattr(ops, "SERVICES", {"watch": ("runtime_control_fixture", "--loop", ("demo.py", "risk.py"))})
    assert _status(tmp_path, rows) == "unverified"


def test_release_cannot_attest_identical_source_from_another_checkout(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    source, report, rows, proof = _release(checkout, monkeypatch)
    external = tmp_path / "demo.py"
    external.write_bytes(source.read_bytes())
    next(iter(report["modules"].values()))["path"] = str(external)
    proof.write_text(json.dumps(report), encoding="utf-8")
    assert _status(checkout, rows) == "unverified"


def test_empty_release_cannot_publish_a_successful_record(tmp_path):
    with pytest.raises((ValueError, RuntimeError)):
        rr.record("watch", [], tmp_path / "records")
    assert not list(tmp_path.rglob("*.json"))


def test_release_publish_failure_leaves_no_partial_proof(tmp_path, monkeypatch):
    source = tmp_path / "demo.py"
    source.write_text("def decision(): return 'deny'\n", encoding="utf-8")
    spec = importlib.util.spec_from_file_location("runtime_control_atomic", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def refuse(*args):
        raise OSError("fixture replace denied")

    monkeypatch.setattr(rr.os, "replace", refuse)
    with pytest.raises(OSError, match="replace denied"):
        rr.record("watch", [module], tmp_path / "records")
    assert list((tmp_path / "records").iterdir()) == []


@pytest.mark.parametrize("module_name,pass_name", [("fast_watch", "run_pass"), ("stack_testnet", "one_pass")])
def test_startup_release_failure_prevents_any_runner_pass(tmp_path, monkeypatch, module_name, pass_name):
    import importlib
    module = importlib.import_module("apex.live." + module_name)
    calls = []
    monkeypatch.setattr(module, pass_name, lambda *a, **kw: calls.append("pass"))
    monkeypatch.setattr(module.os if hasattr(module, "os") else os, "chdir", lambda *a: None)

    def refuse(*args, **kwargs):
        raise OSError("fixture release storage unavailable")

    monkeypatch.setattr(rr, "record", refuse)
    with pytest.raises(OSError, match="release storage unavailable"):
        module.main([])
    assert calls == []


def _ps_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def _keepalive_fixture(tmp_path, identity=None):
    shell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not shell or os.name != "nt":                     # off Windows keepalive.ps1 finds no python.exe (python_path.ps1) and its paths are backslashed: it launches nothing
        pytest.skip("keepalive.ps1 needs Windows PowerShell; it runs on the PC")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    source = Path(__file__).resolve().parents[1] / "scripts/keepalive.ps1"
    shutil.copyfile(source, scripts / "keepalive.ps1")
    for sib in ("python_path.ps1", "apex_ops.ps1"):                               # dot-sourced by keepalive.ps1 (lane E2)
        if (source.parent / sib).exists():
            shutil.copyfile(source.parent / sib, scripts / sib)
    if identity is not None:
        state = tmp_path / "state/testnet"
        state.mkdir(parents=True)
        (state / "run.ps1").write_text(identity, encoding="utf-8")
    capture = tmp_path / "launches.jsonl"
    harness = tmp_path / "harness.ps1"
    harness.write_text(r"""
$ErrorActionPreference = 'Stop'
function global:Get-CimInstance { param($ClassName, $Filter) return @() }
function global:Start-Process {
    param($FilePath, $WindowStyle, $WorkingDirectory, $ArgumentList)
    [ordered]@{
        command = ($ArgumentList -join ' ')
        runner = $env:APEX_STACK_TESTNET
        address = $env:HL_TESTNET_ADDRESS
        key = $env:HL_TESTNET_KEY
    } | ConvertTo-Json -Compress | Add-Content -LiteralPath CAPTURE -Encoding UTF8
}
& SCRIPT
""".replace("CAPTURE", _ps_quote(capture)).replace("SCRIPT", _ps_quote(scripts / "keepalive.ps1")), encoding="utf-8")
    env = {**os.environ, "APEX_STACK_TESTNET": "stack_max", "HL_TESTNET_ADDRESS": "ambient-address",
           "HL_TESTNET_KEY": "ambient-fixture-key"}
    result = subprocess.run([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
                            env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return [json.loads(line) for line in capture.read_text(encoding="utf-8-sig").splitlines()]


@pytest.mark.parametrize("identity", [
    None,
    '$env:APEX_STACK_TESTNET="stack"\n',
    ('$env:APEX_STACK_TESTNET="unregistered"\n'
     '$env:HL_TESTNET_ADDRESS="fixture-address"\n'
     '$env:HL_TESTNET_KEY="fixture-key"\n'),
    ('$env:APEX_STACK_TESTNET="stack"\n'
     '$env:HL_TESTNET_ADDRESS="fixture-address"\n'
     '$env:HL_TESTNET_ADDRESS="duplicate-address"\n'),
    ('$env:APEX_STACK_TESTNET="stack"\n'
     '$env:HL_TESTNET_ADDRESS="fixture-address"\n'
     '$env:HL_TESTNET_KEY=""\n'),
])
def test_keepalive_invalid_identity_cannot_enable_testnet_via_ambient_env(tmp_path, identity):
    launches = _keepalive_fixture(tmp_path, identity)
    assert not any("stack_testnet" in row["command"] for row in launches)
    assert all(not row["key"] and not row["address"] and not row["runner"] for row in launches)


def test_keepalive_scopes_configured_identity_to_private_services(tmp_path):
    identity = ('$env:APEX_STACK_TESTNET="stack"\n'
                '$env:HL_TESTNET_ADDRESS="fixture-address"\n'
                '$env:HL_TESTNET_KEY="fixture-key"\n')
    launches = _keepalive_fixture(tmp_path, identity)
    private = [row for row in launches if "fast_watch" in row["command"] or "stack_testnet" in row["command"]]
    public = [row for row in launches if "hl_outcomes" in row["command"]]
    assert len(private) == 2 and len(public) == 2
    assert all((row["runner"], row["address"], row["key"]) == ("stack", "fixture-address", "fixture-key")
               for row in private)
    assert all(not row["key"] and not row["address"] and not row["runner"] for row in public)
