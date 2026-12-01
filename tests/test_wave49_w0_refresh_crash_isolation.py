"""Wave 49-W0 (Pure Lane A): CPython 3.13 native-crash subprocess isolation for refresh_live_master_app.

Proves, offline (zero network, zero keys, zero orders):
  1. Native crash exit-code classification (Windows 0xC0000005 / 3221225477, signed -1073741819,
     POSIX -11 SIGSEGV / -6 SIGABRT / 139) and sanitized ASCII error codes (zero paths/secrets).
  2. Automatic vs explicit (--isolate-heavy-stages / --no-isolate-heavy-stages) isolation policy,
     preserving fast in-process behavior for offline/mocked tests while isolating Stage 19 and
     Stages 45-50 automatically on live runs.
  3. Minimal allowlisted child environment strips secret keys/tokens and forces all arming flags to 0.
  4. Real isolated subprocess execution (--isolate-heavy-stages) completes 51/51 stages with zero
     isolated errors, zero raw floats, and verified atomic seals on disk.
  5. Simulated native crashes (3221225477 and -11) and partial/corrupt staging writes leave prior
     sealed state JSON files byte-for-byte intact (PRESERVED_LAST_VALID), leave zero stray temp files,
     and allow every downstream stage through Stage 51 and Stage 21 to complete cleanly.
  6. Transient native-crash retry recovery, fail-fast non-zero exit (rc=1), timeout handling,
     unverified/raw-float child output rejection, and Stage 19 post-Stage-51 reseal crash fallback.
  7. Pure Lane A posture: zero apex.live imports, zero floats, zero secrets, PASS_LANE_A.
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from apex import estate_verticals_gap_auditor as EVGA
from apex import strategy_performance_ledger as SPL
from scripts import check_lane_guard as LG
from scripts import refresh_live_master_app as RLM

ROOT = Path(__file__).resolve().parent.parent
NOW_MS = 1_796_200_000_000
OWNED_FILES = (
    "docs/pending/alpha_genesis_wave31_discoveries.md",
    "tests/test_wave46c_v22_3_unified_launch_capstone.py",
    "scripts/refresh_live_master_app.py",
    "tests/test_wave49_w0_refresh_crash_isolation.py",
)

_SECRET_OR_PATH_RE = re.compile(
    r"(?:\bsk-[A-Za-z0-9_-]{16,}|\bgh[pousr]_[A-Za-z0-9]{16,}|\bAKIA[0-9A-Z]{16}"
    r"|BEGIN [A-Z ]*PRIVATE KEY|\b0x[0-9a-fA-F]{40}\b|[A-Za-z]:\\Users\\|[A-Za-z]:/Users/|/home/[a-z])"
)


def _has_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, dict):
        return any(_has_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_float(v) for v in obj)
    return False


def _stage_arg(cmd: list[str], flag: str) -> str | None:
    try:
        idx = cmd.index(flag)
    except ValueError:
        return None
    return cmd[idx + 1] if idx + 1 < len(cmd) else None


@pytest.fixture(scope="module")
def isolated_baseline(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Full 51-stage offline refresh executed once with real --isolate-heavy-stages subprocesses."""
    state = tmp_path_factory.mktemp("w49_iso_baseline")
    report = RLM.run_live_master_refresh(
        state_dir=state,
        repo_root=ROOT,
        offline_only=True,
        now_ms=NOW_MS,
        run_solana_bench=False,
        skip_subprocesses=True,
        isolate_heavy_stages=True,
        stage_crash_retries=1,
    )
    return {"state": state, "report": report}


# --------------------------------------------------------------------------- 1. Crash classification & mode policy
def test_native_crash_exit_code_classification_and_sanitized_codes():
    for non_crash in (0, 1, 2, 5, 127):
        assert RLM.is_native_crash_exit_code(non_crash) is False, non_crash
    for native_rc in (-11, -6, -4, 139, 134, 3221225477, -1073741819, 3221225725):
        assert RLM.is_native_crash_exit_code(native_rc) is True, native_rc
    assert RLM._format_subprocess_failure_code(3221225477) == "SUBPROCESS_NATIVE_CRASH_0XC0000005"
    assert RLM._format_subprocess_failure_code(-1073741819) == "SUBPROCESS_NATIVE_CRASH_0XC0000005"
    assert RLM._format_subprocess_failure_code(-11) == "SUBPROCESS_NATIVE_CRASH_SIG_11"
    assert RLM._format_subprocess_failure_code(139) == "SUBPROCESS_NATIVE_CRASH_RC_139"
    assert RLM._format_subprocess_failure_code(1) == "SUBPROCESS_EXIT_1"
    assert RLM._format_subprocess_failure_code(None, timed_out=True) == "SUBPROCESS_TIMEOUT"
    for code in (
        RLM._format_subprocess_failure_code(3221225477),
        RLM._format_subprocess_failure_code(-11),
        RLM._format_subprocess_failure_code(1),
        RLM._format_subprocess_failure_code(None, timed_out=True),
    ):
        assert code.isascii() and code.replace("_", "").isalnum() and len(code) <= 48


def test_isolation_mode_policy_auto_live_opt_in_and_opt_out():
    # Default (None): automatic isolation on live full refreshes, in-process on offline / mocked / skip_subprocesses.
    assert RLM._resolve_isolate_heavy_stages(
        isolate_heavy_stages=None, offline_only=False, mocked_transports=False, skip_subprocesses=False
    ) is True
    assert RLM._resolve_isolate_heavy_stages(
        isolate_heavy_stages=None, offline_only=True, mocked_transports=False, skip_subprocesses=False
    ) is False
    assert RLM._resolve_isolate_heavy_stages(
        isolate_heavy_stages=None, offline_only=False, mocked_transports=True, skip_subprocesses=False
    ) is False
    assert RLM._resolve_isolate_heavy_stages(
        isolate_heavy_stages=None, offline_only=False, mocked_transports=False, skip_subprocesses=True
    ) is False
    # Explicit overrides always win.
    assert RLM._resolve_isolate_heavy_stages(
        isolate_heavy_stages=True, offline_only=True, mocked_transports=True, skip_subprocesses=True
    ) is True
    assert RLM._resolve_isolate_heavy_stages(
        isolate_heavy_stages=False, offline_only=False, mocked_transports=False, skip_subprocesses=False
    ) is False
    assert RLM.HEAVY_ISOLATED_STAGE_NUMBERS == (19, 45, 46, 47, 48, 49, 50)
    assert RLM.HEAVY_ISOLATED_STAGE_NAMES == frozenset({
        "strategy_performance_ledger",
        "coupled_alpha_discovery_lab",
        "shadow_wallet_runners",
        "p02_intraday_1h_grid",
        "p14_hl_maker_residual",
        "p05_unified_event_book",
        "master_couplings_real_data_lab",
    })


def test_isolated_child_env_strips_secrets_and_forces_disarmed(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APEX_TEST_PRIVATE_KEY", "DUMMY_PRIVATE_VAL")
    monkeypatch.setenv("BINANCE_API_SECRET", "DUMMY_SECRET_VAL")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "DUMMY_TOKEN_VAL")
    monkeypatch.setenv("SOL_JITO_LIVE_ARMED", "1")
    monkeypatch.setenv("APEX_DEPLOY_ARMED", "1")
    monkeypatch.setenv("APEX_MEV_LIVE_ARMED", "1")
    monkeypatch.setenv("PYTHONMALLOC", "debug")

    env = RLM._child_env_python_isolated(ROOT)
    assert "APEX_TEST_PRIVATE_KEY" not in env
    assert "BINANCE_API_SECRET" not in env
    assert "TELEGRAM_BOT_TOKEN" not in env
    assert "PYTHONMALLOC" not in env
    assert env["SOL_JITO_LIVE_ARMED"] == "0"
    assert env["APEX_DEPLOY_ARMED"] == "0"
    assert env["APEX_MEV_LIVE_ARMED"] == "0"
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert env["PYTHONUTF8"] == "1"
    assert str(ROOT.resolve()) in env["PYTHONPATH"]


# --------------------------------------------------------------------------- 2. Normal isolated 51/51 execution
def test_real_isolated_subprocesses_complete_51_of_51_cleanly(isolated_baseline: dict[str, Any]):
    state: Path = isolated_baseline["state"]
    rep: dict[str, Any] = isolated_baseline["report"]

    assert rep["schema"] == "apex.live_master_refresh_report.v1"
    assert rep["paper_shadow_only"] is True
    assert rep["live_order_capable"] is False
    assert rep["stages_completed"] == 51
    assert rep["stages_total"] == 51
    assert {k: v for k, v in rep["isolated_errors"].items() if v != "BENCH_SKIPPED"} == {}

    iso = rep["stage_crash_isolation"]
    assert iso["enabled"] is True
    assert iso["mode"] == "forced_subprocess"
    assert iso["isolated_stage_numbers"] == [19, 45, 46, 47, 48, 49, 50]
    assert iso["native_crash_events"] == []
    assert iso["preserved_last_valid_count"] == 0
    assert iso["failed_no_snapshot_count"] == 0
    assert iso["paper_shadow_only"] is True and iso["live_order_capable"] is False

    # Stage 19 + Strategy Tab reseal verified on disk
    assert rep["strategy_performance_ledger"]["status"] == "SEALED_VERIFIED"
    assert rep["strategy_tab_reseal"]["status"] == "RESEALED_AFTER_STAGE_51"
    ledger = json.loads((state / "strategy_performance_ledger.json").read_text(encoding="utf-8"))
    assert SPL.verify_ledger_snapshot(ledger) is True
    assert not _has_float(ledger)

    # Stages 45-50 ran via subprocess isolation and verified on disk; Stage 51 ran in-process
    w46 = rep["wave43_46_snapshots_v22_3"]["snapshots"]
    for name in (
        "coupled_alpha_discovery_lab",
        "shadow_wallet_runners",
        "p02_intraday_1h_grid",
        "p14_hl_maker_residual",
        "p05_unified_event_book",
        "master_couplings_real_data_lab",
    ):
        assert w46[name]["status"] == "SEALED_VERIFIED", name
        assert w46[name]["execution_isolation"] == "subprocess", name
        assert w46[name]["native_crash_retries"] == 0, name
        doc = json.loads((state / f"{name}.json").read_text(encoding="utf-8"))
        assert RLM.wave43_46_snapshot_ok(name, doc) is True, name
        assert not _has_float(doc), name
    assert w46["tomorrow_launch_manifest"]["status"] == "SEALED_VERIFIED"
    assert "execution_isolation" not in w46["tomorrow_launch_manifest"]

    # Zero floats and zero leaked secrets/paths in the canonical JSON report
    assert not _has_float(rep)
    wire = RLM.canonical_json(rep)
    assert not _SECRET_OR_PATH_RE.search(wire)


# --------------------------------------------------------------------------- 3. Simulated native crashes (Stages 45-50)
@pytest.mark.parametrize(
    ("returncode", "expected_code"),
    [
        (3221225477, "SUBPROCESS_NATIVE_CRASH_0XC0000005"),
        (-11, "SUBPROCESS_NATIVE_CRASH_SIG_11"),
    ],
)
def test_stage_subprocess_native_crash_preserves_last_valid_atomically(
    isolated_baseline: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    expected_code: str,
):
    state = tmp_path / "state"
    shutil.copytree(isolated_baseline["state"], state)
    target = state / "p05_unified_event_book.json"
    before_bytes = target.read_bytes()
    before_sha = hashlib.sha256(before_bytes).hexdigest()
    before_doc = json.loads(before_bytes.decode("utf-8"))

    calls: list[list[str]] = []

    def fake_crash(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        # Even if the child wrote truncated garbage into its temp staging path before crashing natively,
        # STATE_DIR/p05_unified_event_book.json must never be touched or corrupted.
        stage_out = _stage_arg(cmd, "--stage-out")
        if stage_out:
            Path(stage_out).write_text('{"corrupt_partial": ', encoding="utf-8")
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=returncode,
            stdout="",
            stderr="Windows fatal exception: access violation",
        )

    monkeypatch.setattr(RLM.subprocess, "run", fake_crash)
    row, prov, err = RLM.run_wave43_46_snapshot_stage(
        "p05_unified_event_book",
        state_dir=state,
        data_dir=state / "__offline_no_data__",
        repo_root=ROOT,
        now_ms=NOW_MS + 60_000,
        offline_only=True,
        isolate_subprocess=True,
        crash_retries=1,
    )

    assert len(calls) == 2  # initial attempt + 1 native-crash retry
    assert "-X" in calls[0] and "specialize=0" in calls[0]
    assert row["status"] == "PRESERVED_LAST_VALID"
    assert row["execution_isolation"] == "subprocess"
    assert row["subprocess_returncode"] == returncode
    assert row["native_crash"] is True
    assert row["timed_out"] is False
    assert row["subprocess_attempts"] == 2
    assert row["error_code"] == expected_code
    assert row["sha12"] == before_doc["snapshot_sha256"][:12]
    assert row["snapshot_on_disk"] == "sealed"
    assert err == expected_code

    # Atomic preservation & clean directory
    assert target.read_bytes() == before_bytes
    assert prov["sealed"] is True and prov["wire_sha256"] == before_sha
    assert not [p for p in state.iterdir() if p.name.endswith(".tmp")]

    # Without a prior file on disk, fails closed cleanly as FAILED_NO_SNAPSHOT without writing anything
    target.unlink()
    row2, prov2, err2 = RLM.run_wave43_46_snapshot_stage(
        "p05_unified_event_book",
        state_dir=state,
        data_dir=state / "__offline_no_data__",
        repo_root=ROOT,
        now_ms=NOW_MS + 120_000,
        offline_only=True,
        isolate_subprocess=True,
        crash_retries=0,
    )
    assert row2["status"] == "FAILED_NO_SNAPSHOT"
    assert row2["snapshot_on_disk"] == "absent"
    assert row2["sha12"] is None
    assert err2 == expected_code
    assert not target.exists()
    assert prov2["sealed"] is False


def test_transient_native_crash_recovers_on_retry_and_non_crash_errors_fail_fast(
    isolated_baseline: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state = tmp_path / "state"
    shutil.copytree(isolated_baseline["state"], state)
    target = state / "p05_unified_event_book.json"
    before_bytes = target.read_bytes()

    real_run = subprocess.run
    seen = {"n": 0}

    def flaky_once(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen["n"] += 1
        if seen["n"] == 1:
            return subprocess.CompletedProcess(args=cmd, returncode=3221225477, stdout="", stderr="access violation")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(RLM.subprocess, "run", flaky_once)
    row, prov, err = RLM.run_wave43_46_snapshot_stage(
        "p05_unified_event_book",
        state_dir=state,
        data_dir=state / "__offline_no_data__",
        repo_root=ROOT,
        now_ms=NOW_MS + 60_000,
        offline_only=True,
        isolate_subprocess=True,
        crash_retries=1,
    )
    assert seen["n"] == 2 and err is None
    assert row["status"] == "SEALED_VERIFIED"
    assert row["subprocess_attempts"] == 2
    assert row["native_crash_retries"] == 1
    assert len(row["crash_events"]) == 1 and row["crash_events"][0]["action"] == "RETRY"
    assert prov["sealed"] is True

    # Normal Python exit 1 fails fast (zero retries) and preserves prior valid file
    after_retry_bytes = target.read_bytes()
    fail_calls = {"n": 0}

    def exit_one(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        fail_calls["n"] += 1
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="RuntimeError")

    monkeypatch.setattr(RLM.subprocess, "run", exit_one)
    row_e1, _prov_e1, err_e1 = RLM.run_wave43_46_snapshot_stage(
        "p05_unified_event_book",
        state_dir=state,
        data_dir=state / "__offline_no_data__",
        repo_root=ROOT,
        now_ms=NOW_MS + 120_000,
        offline_only=True,
        isolate_subprocess=True,
        crash_retries=2,
    )
    assert fail_calls["n"] == 1  # never retried on normal rc=1
    assert row_e1["status"] == "PRESERVED_LAST_VALID"
    assert row_e1["native_crash"] is False
    assert err_e1 == "SUBPROCESS_EXIT_1"
    assert target.read_bytes() == after_retry_bytes

    # Timeout preserves prior valid file
    def timed_out(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=1.0)

    monkeypatch.setattr(RLM.subprocess, "run", timed_out)
    row_to, _prov_to, err_to = RLM.run_wave43_46_snapshot_stage(
        "p05_unified_event_book",
        state_dir=state,
        data_dir=state / "__offline_no_data__",
        repo_root=ROOT,
        now_ms=NOW_MS + 180_000,
        offline_only=True,
        isolate_subprocess=True,
        crash_retries=1,
    )
    assert row_to["status"] == "PRESERVED_LAST_VALID"
    assert row_to["timed_out"] is True
    assert err_to == "SUBPROCESS_TIMEOUT"
    assert target.read_bytes() == after_retry_bytes

    # Child exiting 0 with unverified / raw-float JSON is rejected and preserves prior valid file
    def bad_output(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        stage_out = _stage_arg(cmd, "--stage-out")
        assert stage_out is not None
        Path(stage_out).write_text(json.dumps({"schema": "apex.p05_unified_event_book.v1", "bad_float": 1.25}), encoding="utf-8")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(RLM.subprocess, "run", bad_output)
    row_bad, _prov_bad, err_bad = RLM.run_wave43_46_snapshot_stage(
        "p05_unified_event_book",
        state_dir=state,
        data_dir=state / "__offline_no_data__",
        repo_root=ROOT,
        now_ms=NOW_MS + 240_000,
        offline_only=True,
        isolate_subprocess=True,
        crash_retries=0,
    )
    assert row_bad["status"] == "PRESERVED_LAST_VALID"
    assert err_bad == "SUBPROCESS_UNVERIFIED_OUTPUT"
    assert target.read_bytes() == after_retry_bytes
    assert before_bytes  # sanity check baseline existed


# --------------------------------------------------------------------------- 4. Full 51-stage pipeline resilience under crash
def test_full_pipeline_survives_stage19_and_stage49_native_crashes_preserving_sealed_artifacts(
    isolated_baseline: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state = tmp_path / "state"
    shutil.copytree(isolated_baseline["state"], state)
    ledger_path = state / "strategy_performance_ledger.json"
    p05_path = state / "p05_unified_event_book.json"
    prior_ledger_bytes = ledger_path.read_bytes()
    prior_p05_bytes = p05_path.read_bytes()
    prior_ledger_sha12 = json.loads(prior_ledger_bytes.decode("utf-8"))["snapshot_sha256"][:12]
    prior_p05_sha12 = json.loads(prior_p05_bytes.decode("utf-8"))["snapshot_sha256"][:12]

    real_run = subprocess.run

    def selective_crash(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        stage = _stage_arg(cmd, "--run-isolated-stage")
        if stage == "strategy_performance_ledger":
            return subprocess.CompletedProcess(args=cmd, returncode=3221225477, stdout="", stderr="0xC0000005")
        if stage == "p05_unified_event_book":
            return subprocess.CompletedProcess(args=cmd, returncode=-11, stdout="", stderr="SIGSEGV")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(RLM.subprocess, "run", selective_crash)
    rep = RLM.run_live_master_refresh(
        state_dir=state,
        repo_root=ROOT,
        offline_only=True,
        now_ms=NOW_MS + 60_000,
        run_solana_bench=False,
        skip_subprocesses=True,
        isolate_heavy_stages=True,
        stage_crash_retries=0,
    )

    # Pipeline completed all remaining 49/51 stages without aborting
    assert rep["schema"] == "apex.live_master_refresh_report.v1"
    assert rep["paper_shadow_only"] is True
    assert rep["live_order_capable"] is False
    assert rep["stages_total"] == 51
    assert rep["stages_completed"] == 49

    # Prior valid sealed files are byte-for-byte untouched and still verified
    assert ledger_path.read_bytes() == prior_ledger_bytes
    assert p05_path.read_bytes() == prior_p05_bytes
    assert SPL.verify_ledger_snapshot(json.loads(ledger_path.read_text(encoding="utf-8"))) is True
    assert RLM.wave43_46_snapshot_ok("p05_unified_event_book", json.loads(p05_path.read_text(encoding="utf-8"))) is True

    # Honest PRESERVED_LAST_VALID reporting and isolated error codes
    assert rep["strategy_performance_ledger"]["status"] == "PRESERVED_LAST_VALID"
    assert rep["strategy_performance_ledger"]["sha12"] == prior_ledger_sha12
    assert rep["strategy_tab_reseal"]["status"] == "PRESERVED_LAST_VALID"
    assert rep["isolated_errors"]["strategy_performance_ledger"] == "SUBPROCESS_NATIVE_CRASH_0XC0000005"
    assert rep["isolated_errors"]["p05_unified_event_book"] == "SUBPROCESS_NATIVE_CRASH_SIG_11"

    w46 = rep["wave43_46_snapshots_v22_3"]
    assert w46["preserved_last_valid"] == 1
    assert w46["failed_or_degraded"] == 0
    assert w46["snapshots"]["p05_unified_event_book"]["status"] == "PRESERVED_LAST_VALID"
    assert w46["snapshots"]["p05_unified_event_book"]["sha12"] == prior_p05_sha12

    # Downstream stages after both crashes completed cleanly
    assert rep["max_profit_cherry_pick"] is not None
    assert rep["zero_collateral_golive"] is not None
    assert rep["live_funding_readiness"] is not None
    assert w46["snapshots"]["master_couplings_real_data_lab"]["status"] == "SEALED_VERIFIED"
    assert w46["snapshots"]["tomorrow_launch_manifest"]["status"] == "SEALED_VERIFIED"
    assert rep["estate_verticals_gap_audit"] is not None
    gap = json.loads((state / "estate_verticals_gap_audit.json").read_text(encoding="utf-8"))
    assert EVGA.verify_snapshot_integrity(gap) is True

    iso = rep["stage_crash_isolation"]
    assert iso["enabled"] is True
    assert iso["preserved_last_valid_count"] == 2
    assert iso["failed_no_snapshot_count"] == 0
    by_name = {ev["name"]: ev for ev in iso["native_crash_events"]}
    assert by_name["strategy_performance_ledger"]["returncode"] == 3221225477
    assert by_name["strategy_performance_ledger"]["native_crash"] is True
    assert by_name["p05_unified_event_book"]["returncode"] == -11
    assert by_name["p05_unified_event_book"]["native_crash"] is True

    # Zero raw floats and zero secret/path leaks in the full report
    assert not _has_float(rep)
    assert not _SECRET_OR_PATH_RE.search(RLM.canonical_json(rep))


def test_stage19_reseal_crash_preserves_fresh_stage19_snapshot(
    isolated_baseline: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state = tmp_path / "state"
    shutil.copytree(isolated_baseline["state"], state)
    real_run = subprocess.run
    ledger_calls = {"n": 0}

    def crash_on_reseal(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if _stage_arg(cmd, "--run-isolated-stage") == "strategy_performance_ledger":
            ledger_calls["n"] += 1
            if ledger_calls["n"] >= 2:
                return subprocess.CompletedProcess(args=cmd, returncode=3221225477, stdout="", stderr="0xC0000005")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(RLM.subprocess, "run", crash_on_reseal)
    rep = RLM.run_live_master_refresh(
        state_dir=state,
        repo_root=ROOT,
        offline_only=True,
        now_ms=NOW_MS + 180_000,
        run_solana_bench=False,
        skip_subprocesses=True,
        isolate_heavy_stages=True,
        stage_crash_retries=0,
    )
    assert ledger_calls["n"] == 2
    assert rep["stages_completed"] == 51 and rep["stages_total"] == 51
    assert rep["strategy_performance_ledger"]["status"] == "SEALED_VERIFIED"
    assert rep["strategy_tab_reseal"]["status"] == "PRESERVED_LAST_VALID"
    assert rep["strategy_tab_reseal"]["error_code"] == "SUBPROCESS_NATIVE_CRASH_0XC0000005"
    assert rep["isolated_errors"]["strategy_performance_ledger_reseal"] == "SUBPROCESS_NATIVE_CRASH_0XC0000005"
    assert SPL.verify_ledger_snapshot(json.loads((state / "strategy_performance_ledger.json").read_text(encoding="utf-8"))) is True


# --------------------------------------------------------------------------- 5. CLI, Lane A & zero Lane B imports
def test_cli_flags_and_worker_entrypoint_and_lane_a_invariants(tmp_path: Path):
    # CLI worker runs a single isolated stage cleanly to --stage-out without creating anything in state_dir
    state = tmp_path / "cli_state"
    state.mkdir()
    stage_out = tmp_path / "staged" / "p05_unified_event_book.json"
    proc = subprocess.run(
        [
            sys.executable, "-B", "-X", "specialize=0", "-m", "scripts.refresh_live_master_app",
            "--run-isolated-stage", "p05_unified_event_book",
            "--stage-out", str(stage_out),
            "--state-dir", str(state),
            "--data-dir", str(state / "__offline_no_data__"),
            "--root", str(ROOT),
            "--now-ms", str(NOW_MS),
            "--offline-only",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert stage_out.is_file()
    assert not (state / "p05_unified_event_book.json").exists()
    doc = json.loads(stage_out.read_text(encoding="utf-8"))
    assert RLM.wave43_46_snapshot_ok("p05_unified_event_book", doc) is True
    assert not _has_float(doc)

    # Zero apex.live / Lane B imports in refresh_live_master_app.py
    src = (ROOT / "scripts" / "refresh_live_master_app.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.update(f"{node.module}.{a.name}" for a in node.names)
    assert not any(m == "apex.live" or m.startswith("apex.live.") for m in imported), sorted(imported)
    assert RLM.PAPER_SHADOW_ONLY is True and RLM.LIVE_ORDER_CAPABLE is False

    # Existing CLI flags + new --isolate-heavy-stages flag preserved
    for flag in ("--state-dir", "--data-dir", "--offline-only", "--skip-subprocesses", "--json",
                 "--now-ms", "--root", "--timeout-s", "--no-solana-bench", "--run-master-ab-full",
                 "--fast-public-only", "--isolate-heavy-stages", "--no-isolate-heavy-stages"):
        assert f'"{flag}"' in src, flag

    # Pure Lane A guard on all owned Wave 49-W0 files
    verdict = LG.evaluate_paths(OWNED_FILES)
    assert verdict["verdict"] == "PASS_LANE_A", verdict
    assert verdict["lane_b_files"] == []
