"""Unit, mutation, viewer-safety & CLI tests for Wave 59 PR-A3 Full-App Readiness Doctor."""
from __future__ import annotations

import ast
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from apex import full_app_readiness_doctor as DOC
from apex import readiness_doctor_w62 as W62
from apex.app import version as APP_VERSION
from scripts import check_lane_guard as LG

ROOT = Path(__file__).resolve().parents[1]

_RAW_ETH_ADDR_RE = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")
_RAW_HEX64_RE = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_SECRET_LEAK_RE = re.compile(
    r"(?:\bsk-[A-Za-z0-9_-]{16,}|\bgh[pousr]_[A-Za-z0-9]{16,}|\bAKIA[0-9A-Z]{16}|BEGIN [A-Z ]*PRIVATE KEY|\bBearer\s+[A-Za-z0-9._~+/=-]{16,})"
)


def _plenty_disk(_path: str):
    return shutil._ntuple_diskusage(500 * 1024 ** 3, 100 * 1024 ** 3, 400 * 1024 ** 3)


def _check_map(report: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for stage in report["stages"].values():
        for chk in stage["checks"]:
            out[chk["check_id"]] = chk
    return out


def _clone_doctor_repo(dst: Path) -> Path:
    """Copy only the real source files inspected by run_readiness_doctor(..., skip_audit=True) into dst."""
    lock_data = json.loads((ROOT / "mev_bot" / "launch_lock.json").read_text(encoding="utf-8"))
    rels: set[str] = {
        "mev_bot/launch_lock.json",
        *lock_data["files"].keys(),
        "contracts/ApexAtomicFlashExecutorV3.sol",
        "contracts/ApexRedStoneAtomAdapter.sol",
        *(b["entry"] for b in DOC.STAGE1_CORE_BOTS),
        *(b["env_example"] for b in DOC.STAGE1_CORE_BOTS),
        *DOC.STAGE1_V3_ENTRIES,
        "deploy/.env.example",
        "sol_jito_bot/sol_live_tx_signer.mjs",
        "sol_jito_bot/sol_rpc_safety.mjs",
        "meme_jito_bot/snipe_and_copy.mjs",
        "meme_jito_bot/meme_live_executor.mjs",
        "apex/core_bridge.py",
        "rust/apex-core/Cargo.toml",
        "rust/apex-napi/Cargo.toml",
        "rust/apex-napi/index.mjs",
        "rust/apex-napi/fleet_twins.mjs",
        ".dockerignore",
        "deploy/compose.yml",
        "deploy/systemd/apex-mev-fleet.service",
        "apex/live/oms_switches.py",
        *DOC.STAGE2_CORE_MONEY_PATH_FILES,
        *DOC.STAGE2_CARRY_EXEC_REQUIRED,
        *DOC.STAGE2_SUPPORT_MODULES,
        "apex/live/universal_fleet_launcher.py",
        "apex/live/mainnet_fleet_wiring.py",
        "apex/live/top_profit_live_dispatcher.py",
        "apex/app/server.py",
        "apex/app/version.py",
        "apex/app/static/sw.js",
        "scripts/check_lane_guard.py",
        ".github/CODEOWNERS",
        "apex/desk/intafaced_adapter.py",
        *W62.W62_INSPECTED_FILES,
    }
    for rel in sorted(rels):
        src = ROOT / rel
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
    return dst


# ---------------------------------------------------------------------------
# 1. Pure Lane A, Zero apex.live Imports & Real-Repo End-to-End Verification
# ---------------------------------------------------------------------------

def test_module_is_pure_lane_a_and_has_zero_apex_live_imports():
    assert DOC.PAPER_SHADOW_ONLY is True
    assert DOC.LIVE_ORDER_CAPABLE is False
    assert DOC.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert DOC.VIEWER_SAFE is True
    assert DOC.THREE_PLANE_ISOLATED is True
    assert DOC.SCHEMA == "apex.full_app_readiness_doctor.v2"

    assert LG.is_lane_a_code("apex/full_app_readiness_doctor.py") is True
    assert LG.is_lane_b("apex/full_app_readiness_doctor.py") is False
    assert LG.is_neutral("tests/test_wave59_full_app_readiness_doctor.py") is True

    src = (ROOT / "apex" / "full_app_readiness_doctor.py").read_text(encoding="utf-8")
    tree = ast.parse(src, filename="apex/full_app_readiness_doctor.py")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live"), f"Forbidden import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("apex.live"), f"Forbidden from-import: {mod}"
            if mod == "apex":
                for alias in node.names:
                    assert alias.name != "live", "Forbidden `from apex import live`"


def test_real_repo_cli_default_ascii_and_full_security_audit():
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "specialize=0", "-m", "apex.full_app_readiness_doctor", "--root", str(ROOT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    out = proc.stdout
    assert "VERDICT: READY_DISARMED" in out
    # Wave 62: 33 checks; every hard check passes (advisory WARNs -- stale native build, owner switches, disk, foreign-host journals -- vary per host)
    assert re.search(r"Checks: \d+/33 PASS, \d+ WARN \(\d+ advisory\), 0 FAIL \| Hard: (\d+)/\1 PASS", out), out[:600]
    assert "7/7 PASS, 0 violations" in out
    assert "OWNER GO-LIVE ACTION ITEMS:" in out
    # Pure color-free ASCII output
    assert "\x1b[" not in out
    assert not _RAW_ETH_ADDR_RE.search(out)
    assert not _RAW_HEX64_RE.search(out)
    assert not _SECRET_LEAK_RE.search(out)


def test_real_repo_cli_json_schema_viewer_safe_and_deterministic():
    proc1 = subprocess.run(
        [sys.executable, "-B", "-X", "specialize=0", "-m", "apex.full_app_readiness_doctor", "--root", str(ROOT), "--json", "--skip-audit"],
        capture_output=True,
        text=True,
        check=False,
    )
    proc2 = subprocess.run(
        [sys.executable, "-B", "-X", "specialize=0", "-m", "apex.full_app_readiness_doctor", "--root", str(ROOT), "--json", "--skip-audit"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc1.returncode == 0, proc1.stderr
    assert proc2.returncode == 0, proc2.stderr
    assert not _RAW_ETH_ADDR_RE.search(proc1.stdout)
    assert not _RAW_HEX64_RE.search(proc1.stdout)
    assert not _SECRET_LEAK_RE.search(proc1.stdout)

    data1 = json.loads(proc1.stdout)
    data2 = json.loads(proc2.stdout)
    assert data1["schema"] == "apex.full_app_readiness_doctor.v2"
    assert data1["overall_verdict"] == "READY_DISARMED"
    assert data1["viewer_safe"] is True
    assert data1["paper_shadow_only"] is True
    assert data1["live_order_capable"] is False
    assert data1["three_plane_isolated"] is True
    assert data1["security_audit_skipped"] is True
    summary = data1["summary"]
    assert summary["total_checks"] == 33 and summary["failed"] == 0 and summary["any_armed"] is False
    assert summary["hard_passed"] == summary["hard_checks"] and summary["hard_warned"] == 0
    assert summary["warned"] == summary["advisory_warned"]
    assert data1["content_sha256"] == data2["content_sha256"]
    assert len(data1["content_sha256"]) == 64
    assert isinstance(data1["owner_action_items"], list) and len(data1["owner_action_items"]) >= 3


def test_readiness_doctor_is_strictly_read_only(tmp_path: Path):
    repo = _clone_doctor_repo(tmp_path / "repo")
    assert not (repo / "state").exists()
    rep = DOC.run_readiness_doctor(repo, skip_audit=True, env={}, disk_usage=_plenty_disk)
    assert rep["overall_verdict"] == DOC.VERDICT_READY_DISARMED
    assert not (repo / "state").exists()


# ---------------------------------------------------------------------------
# 2. Stage 1 Fault, Tamper, HALT, Lock, Journal, Gas & Hardening Tests
# ---------------------------------------------------------------------------

def test_s1_launch_lock_detects_tampered_executor_and_tampered_artifact(tmp_path: Path):
    repo = _clone_doctor_repo(tmp_path / "repo")
    # 1. Valid compiled artifact matching expectedBytecodeSha256 passes
    lock_data = json.loads((repo / "mev_bot" / "launch_lock.json").read_text(encoding="utf-8"))
    art_path = repo / "mev_bot" / "artifacts" / "ApexAtomicFlashExecutor.json"
    art_path.parent.mkdir(parents=True, exist_ok=True)
    art_path.write_text(json.dumps({"bytecode": "0xdeadbeef"}), encoding="utf-8")
    rep_bad_art = DOC.run_readiness_doctor(repo, skip_audit=True)
    assert rep_bad_art["overall_verdict"] == DOC.VERDICT_BLOCKED
    assert _check_map(rep_bad_art)["s1_launch_lock"]["status"] == DOC.STATUS_FAIL
    assert any("bytecode_sha256_mismatch" in e for e in _check_map(rep_bad_art)["s1_launch_lock"]["details"]["errors"])

    # Remove bad artifact and tamper contracts/ApexAtomicFlashExecutor.sol
    art_path.unlink()
    exec_sol = repo / "contracts" / "ApexAtomicFlashExecutor.sol"
    exec_sol.write_text(exec_sol.read_text(encoding="utf-8") + "\n// tamper\n", encoding="utf-8")
    rep_tamper = DOC.run_readiness_doctor(repo, skip_audit=True)
    assert rep_tamper["overall_verdict"] == DOC.VERDICT_BLOCKED
    chk = _check_map(rep_tamper)["s1_launch_lock"]
    assert chk["status"] == DOC.STATUS_FAIL
    assert chk["details"]["executor_sol_verified"] is False
    assert lock_data["lockedFileCount"] == 18


def test_s1_wave58_contracts_fail_when_safety_guards_removed(tmp_path: Path):
    repo = _clone_doctor_repo(tmp_path / "repo")
    v3 = repo / "contracts" / "ApexAtomicFlashExecutorV3.sol"
    v3.write_text(v3.read_text(encoding="utf-8").replace("_isForbiddenSelector", "_removedGuard"), encoding="utf-8")
    atom = repo / "contracts" / "ApexRedStoneAtomAdapter.sol"
    atom.write_text(atom.read_text(encoding="utf-8").replace("minProfitPerHype", "removedFloor"), encoding="utf-8")

    rep = DOC.run_readiness_doctor(repo, skip_audit=True)
    chk = _check_map(rep)["s1_wave58_contracts"]
    assert chk["status"] == DOC.STATUS_FAIL
    assert "guard:_isForbiddenSelector" in chk["details"]["v3_missing_markers"]
    assert "guard:minProfitPerHype" in chk["details"]["atom_missing_markers"]


def test_s1_env_example_nonzero_arm_drift_blocklist_and_m2_guards(tmp_path: Path):
    repo = _clone_doctor_repo(tmp_path / "repo")
    # Flip arm default in sui_mev_bot/env.example to 1
    env_p = repo / "sui_mev_bot" / "env.example"
    env_p.write_text(env_p.read_text(encoding="utf-8").replace("SUI_MEV_LIVE_ARMED=0", "SUI_MEV_LIVE_ARMED=1"), encoding="utf-8")
    # Strip Drift program id from sol_live_tx_signer.mjs
    signer_p = repo / "sol_jito_bot" / "sol_live_tx_signer.mjs"
    signer_p.write_text(signer_p.read_text(encoding="utf-8").replace(DOC.DRIFT_PROGRAM_ID, "REMOVED"), encoding="utf-8")
    # Strip M2 from meme_jito_bot/snipe_and_copy.mjs
    m2_p = repo / "meme_jito_bot" / "snipe_and_copy.mjs"
    m2_p.write_text(m2_p.read_text(encoding="utf-8").replace("'M2'", "'M99'"), encoding="utf-8")

    rep = DOC.run_readiness_doctor(repo, skip_audit=True)
    assert rep["overall_verdict"] == DOC.VERDICT_BLOCKED
    chk = _check_map(rep)["s1_fleet_entries_and_hardlines"]
    assert chk["status"] == DOC.STATUS_FAIL
    assert chk["details"]["non_zero_arm_flags"]
    assert chk["details"]["drift_blocklist_ok"] is False
    assert chk["details"]["meme_m2_preserved"] is False


def test_s1_halts_signer_locks_and_pending_journals_masked_and_warn(tmp_path: Path):
    repo = _clone_doctor_repo(tmp_path / "repo")
    paper = repo / "state" / "paper"
    (paper / "mev_bot").mkdir(parents=True)
    (paper / "mev_bot_v3").mkdir(parents=True)
    (paper / "keepers_evm").mkdir(parents=True)
    (paper / "sol_jito_bot" / "live_journal").mkdir(parents=True)

    # Create HALTs
    (paper / "GLOBAL_HALT").write_text("owner halt\n", encoding="utf-8")
    (paper / "mev_bot" / "felix_HALT").write_text("breaker\n", encoding="utf-8")
    (paper / "mev_bot_v3" / "HALT").write_text("v3 halt\n", encoding="utf-8")

    # Create EVM, Sui, and Solana signer locks with synthetic full addresses/pubkeys
    raw_evm = "0x" + "ab12" * 10
    raw_sui = "0x" + "cd34" * 16
    raw_sol = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
    (paper / f".signer_lock_999_{raw_evm}.lock").write_text(json.dumps({"pid": 12345}), encoding="utf-8")
    (paper / f".signer_lock_sui_{raw_sui}.lock").write_text(json.dumps({"pid": 23456}), encoding="utf-8")
    (paper / f".signer_lock_sol_{raw_sol}.lock").write_text(json.dumps({"pid": 34567}), encoding="utf-8")

    # Create pending pre-send journals
    (paper / "mev_bot_v3" / "v3_pending_tx.json").write_text(json.dumps({"nonce": 7}), encoding="utf-8")
    (paper / "keepers_evm" / f"live_pending_tx_1_{raw_evm}.json").write_text(json.dumps({"nonce": 3}), encoding="utf-8")
    (paper / "sol_jito_bot" / "live_journal" / "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp.json").write_text(
        json.dumps({"status": "SUBMITTED"}), encoding="utf-8"
    )

    rep = DOC.run_readiness_doctor(repo, skip_audit=True)
    assert rep["overall_verdict"] == DOC.VERDICT_ATTENTION_NEEDED
    assert DOC.exit_code_for_verdict(rep["overall_verdict"]) == 2

    chk = _check_map(rep)["s1_state_halts_locks_journals"]
    assert chk["status"] == DOC.STATUS_WARN
    assert len(chk["details"]["active_halts"]) == 3
    assert len(chk["details"]["active_signer_locks"]) == 3
    assert len(chk["details"]["pending_journals"]) == 3

    # CRITICAL viewer-safety invariant: zero raw addresses/pubkeys anywhere in JSON or ASCII!
    dumped = json.dumps(rep)
    ascii_out = DOC.format_ascii_report(rep)
    for raw_secret in (raw_evm, raw_sui, raw_sol):
        assert raw_secret not in dumped
        assert raw_secret not in ascii_out
    assert not _RAW_ETH_ADDR_RE.search(dumped)
    assert not _RAW_HEX64_RE.search(dumped)
    assert "0xab12...ab12" in dumped


def test_s1_corrupt_pending_journal_fails_closed(tmp_path: Path):
    repo = _clone_doctor_repo(tmp_path / "repo")
    v3_dir = repo / "state" / "paper" / "mev_bot_v3"
    v3_dir.mkdir(parents=True)
    (v3_dir / "v3_pending_tx.json").write_text('{"nonce": NaN}', encoding="utf-8")

    rep = DOC.run_readiness_doctor(repo, skip_audit=True)
    assert rep["overall_verdict"] == DOC.VERDICT_BLOCKED
    assert _check_map(rep)["s1_state_halts_locks_journals"]["status"] == DOC.STATUS_FAIL


def test_s1_operator_gas_and_atom_bond_exact_decimal_checks(tmp_path: Path):
    repo = _clone_doctor_repo(tmp_path / "repo")
    mev_dir = repo / "state" / "paper" / "mev_bot"
    atom_dir = repo / "state" / "paper" / "mev_bot_atom"
    mev_dir.mkdir(parents=True)
    atom_dir.mkdir(parents=True)

    # 1. Above floor -> PASS
    (mev_dir / "keeper_status.json").write_text(
        json.dumps({"mode": "DRY_RUN", "operatorBalanceWei": str(750_000_000_000_000_000)}),  # 0.75 HYPE >= 0.5
        encoding="utf-8",
    )
    (atom_dir / "atom_status.json").write_text(
        json.dumps({
            "mode": "DISARMED",
            "operatorBalanceWei": str(60_000_000_000_000_000),   # 0.06 HYPE >= 0.05
            "bondBalanceWei": str(200_000_000_000_000_000),      # 0.20 HYPE >= 0.10
        }),
        encoding="utf-8",
    )
    rep_ok = DOC.run_readiness_doctor(repo, skip_audit=True)
    assert rep_ok["overall_verdict"] == DOC.VERDICT_READY_DISARMED
    assert _check_map(rep_ok)["s1_operator_gas_floats"]["status"] == DOC.STATUS_PASS

    # 2. Below floor while disarmed -> WARN (ATTENTION_NEEDED)
    (mev_dir / "keeper_status.json").write_text(
        json.dumps({"mode": "DRY_RUN", "operatorBalanceWei": str(499_999_999_999_999_999)}),  # 1 wei below 0.5 HYPE!
        encoding="utf-8",
    )
    rep_low = DOC.run_readiness_doctor(repo, skip_audit=True)
    assert rep_low["overall_verdict"] == DOC.VERDICT_ATTENTION_NEEDED
    assert _check_map(rep_low)["s1_operator_gas_floats"]["status"] == DOC.STATUS_WARN

    # 3. Below floor while live-armed -> FAIL (BLOCKED)
    (mev_dir / "keeper_status.json").write_text(
        json.dumps({"mode": "LIVE_ARMED_ATOMIC", "armed": True, "operatorBalanceWei": str(400_000_000_000_000_000)}),
        encoding="utf-8",
    )
    rep_armed_low = DOC.run_readiness_doctor(repo, skip_audit=True)
    assert rep_armed_low["overall_verdict"] == DOC.VERDICT_BLOCKED
    assert _check_map(rep_armed_low)["s1_operator_gas_floats"]["status"] == DOC.STATUS_FAIL

    # 4. NaN / non-finite JSON -> FAIL (BLOCKED)
    (mev_dir / "keeper_status.json").write_text('{"gas_balance": NaN}', encoding="utf-8")
    rep_nan = DOC.run_readiness_doctor(repo, skip_audit=True)
    assert rep_nan["overall_verdict"] == DOC.VERDICT_BLOCKED
    assert _check_map(rep_nan)["s1_operator_gas_floats"]["status"] == DOC.STATUS_FAIL


def test_s1_rust_napi_binary_detection_and_deploy_hardening_failures(tmp_path: Path):
    repo = _clone_doctor_repo(tmp_path / "repo")
    # Simulate built apex_napi.dll
    bin_path = repo / "rust" / "apex-napi" / "target" / "release" / "apex_napi.dll"
    bin_path.parent.mkdir(parents=True)
    bin_path.write_bytes(b"fake-dll")
    rep_bin = DOC.run_readiness_doctor(repo, skip_audit=True)
    rchk = _check_map(rep_bin)["s1_rust_acceleration"]
    assert rchk["status"] == DOC.STATUS_PASS
    assert rchk["details"]["node_apex_napi_binary_present"] is True
    assert rchk["details"]["napi_kernel_count"] == 16

    # Break all 3 deploy hardening invariants
    di = repo / ".dockerignore"
    di.write_text(di.read_text(encoding="utf-8").replace("**/.env*", "# removed"), encoding="utf-8")
    comp = repo / "deploy" / "compose.yml"
    comp.write_text(
        comp.read_text(encoding="utf-8").replace('APEX_FLEET_LIVE_ARMED: "0"', 'APEX_FLEET_LIVE_ARMED: "1"')
        + "\n      - ../mev_bot:/app/mev_bot\n",
        encoding="utf-8",
    )
    svc = repo / "deploy" / "systemd" / "apex-mev-fleet.service"
    svc.write_text(svc.read_text(encoding="utf-8").replace("/usr/bin/env node", "/usr/bin/node"), encoding="utf-8")

    rep_bad = DOC.run_readiness_doctor(repo, skip_audit=True)
    assert rep_bad["overall_verdict"] == DOC.VERDICT_BLOCKED
    dchk = _check_map(rep_bad)["s1_deploy_hardening"]
    assert dchk["status"] == DOC.STATUS_FAIL
    assert dchk["details"]["dockerignore_env_deny"] is False
    assert dchk["details"]["compose_fleet_disarmed"] is False
    assert dchk["details"]["compose_mev_bot_mount_lines"]
    assert dchk["details"]["systemd_uses_env_node"] is False


# ---------------------------------------------------------------------------
# 3. Stage 2 & Stage 3 Tests (ARM Posture, OMS AST, Core Files, Parity, 3-Plane)
# ---------------------------------------------------------------------------

def test_s2_armed_verdict_corrupt_arm_and_oms_switch_drift(tmp_path: Path):
    repo = _clone_doctor_repo(tmp_path / "repo")
    arm_file = repo / "state" / "mainnet" / "ARMED"
    arm_file.parent.mkdir(parents=True)
    arm_file.write_text(json.dumps({"host": "tokyo-1", "cap_usd": "5000"}), encoding="utf-8")

    rep_armed = DOC.run_readiness_doctor(repo, skip_audit=True)
    assert rep_armed["overall_verdict"] == DOC.VERDICT_READY_ARMED
    assert DOC.exit_code_for_verdict(rep_armed["overall_verdict"]) == 0
    assert _check_map(rep_armed)["s2_arm_posture"]["details"]["mainnet_armed"] is True

    # Corrupt ARMED JSON -> BLOCKED
    arm_file.write_text("{corrupt", encoding="utf-8")
    rep_corrupt = DOC.run_readiness_doctor(repo, skip_audit=True)
    assert rep_corrupt["overall_verdict"] == DOC.VERDICT_BLOCKED
    assert _check_map(rep_corrupt)["s2_arm_posture"]["status"] == DOC.STATUS_FAIL

    # Remove ARMED, flip one OMS switch -> FAIL
    arm_file.unlink()
    oms_p = repo / "apex" / "live" / "oms_switches.py"
    oms_p.write_text(oms_p.read_text(encoding="utf-8").replace("FRESH_MID = True", "FRESH_MID = False"), encoding="utf-8")
    rep_oms = DOC.run_readiness_doctor(repo, skip_audit=True)
    assert rep_oms["overall_verdict"] == DOC.VERDICT_BLOCKED
    ochk = _check_map(rep_oms)["s2_oms_switches_posture"]
    assert ochk["status"] == DOC.STATUS_FAIL
    assert "FRESH_MID" in ochk["details"]["unexpected_off"]


def test_s2_missing_core_money_path_file_blocks(tmp_path: Path):
    repo = _clone_doctor_repo(tmp_path / "repo")
    (repo / "apex" / "fund" / "ledger_verify.py").unlink()
    rep = DOC.run_readiness_doctor(repo, skip_audit=True)
    assert rep["overall_verdict"] == DOC.VERDICT_BLOCKED
    chk = _check_map(rep)["s2_core_money_path_and_carry"]
    assert chk["status"] == DOC.STATUS_FAIL
    assert "apex/fund/ledger_verify.py" in chk["details"]["missing_core"]


def test_s3_shell_mismatch_codeowners_drift_and_three_plane_contamination(tmp_path: Path):
    repo = _clone_doctor_repo(tmp_path / "repo")
    # 1. sw.js SHELL mismatch
    sw = repo / "apex" / "app" / "static" / "sw.js"
    # Version-agnostic: tamper whatever SHELL the app currently ships (apex.app.version.SHELL), never a pinned literal.
    live_shell = APP_VERSION.SHELL
    assert live_shell != "apex-shell-v99-0"
    sw_src = sw.read_text(encoding="utf-8")
    assert sw_src.count(f'"{live_shell}"') == 1, f"sw.js must declare SHELL = \"{live_shell}\" exactly once"
    tampered = sw_src.replace(f'"{live_shell}"', '"apex-shell-v99-0"')
    assert tampered != sw_src and f'"{live_shell}"' not in tampered
    sw.write_text(tampered, encoding="utf-8")
    # 2. Drop a CODEOWNERS rule so parity fails
    co = repo / ".github" / "CODEOWNERS"
    co.write_text(
        "\n".join(ln for ln in co.read_text(encoding="utf-8").splitlines() if "/sui_mev_bot/" not in ln) + "\n",
        encoding="utf-8",
    )
    # 3. Inject Intafaced cross-contamination into apex/live/mainnet.py
    mn = repo / "apex" / "live" / "mainnet.py"
    mn.write_text(mn.read_text(encoding="utf-8") + "\n# bad: INTAFACED_BUILDER_KEY\n", encoding="utf-8")

    rep = DOC.run_readiness_doctor(repo, skip_audit=True)
    assert rep["overall_verdict"] == DOC.VERDICT_BLOCKED
    cmap = _check_map(rep)
    assert cmap["s3_fleet_and_control_center"]["status"] == DOC.STATUS_FAIL
    assert cmap["s3_lane_guard_codeowners_parity"]["status"] == DOC.STATUS_FAIL
    assert any("sui_mev_bot/" in p for p in cmap["s3_lane_guard_codeowners_parity"]["details"]["uncovered"])
    assert cmap["s3_intafaced_three_plane_isolation"]["status"] == DOC.STATUS_FAIL
    assert cmap["s3_intafaced_three_plane_isolation"]["details"]["contamination_hits"]


def test_s3_three_plane_check_reports_what_the_isolation_audit_returned(tmp_path: Path, monkeypatch):
    # W66 (#650, W65 R-101): the audit says NOT_CHECKED for planes it cannot verify; the doctor never prints "isolation intact".
    from apex.desk import intafaced_adapter as IA

    root = _clone_doctor_repo(tmp_path / "repo")
    chk = DOC._check_s3_intafaced_three_plane_isolation(root)
    d = chk["details"]
    assert chk["status"] == DOC.STATUS_PASS                               # the static lint is clean; nothing failed
    assert d["isolation_audit_status"] == "NOT_CHECKED" and d["isolation_audit_verdict"] == "isolation_not_checked"
    assert d["three_plane_isolated"] is False
    assert d["plane_statuses"] == {"plane_1_apex_proprietary": "NOT_CHECKED", "plane_2_intafaced_builder": "NOT_CHECKED",
                                   "plane_3_customer_self_custody": "NOT_CHECKED"}
    assert chk["detail"].startswith("isolation audit returned NOT_CHECKED (plane_1_apex_proprietary NOT_CHECKED")
    assert "isolation is not verified here" in chk["detail"] and "intact" not in chk["detail"]

    real_audit = IA.audit_three_plane_isolation
    monkeypatch.setattr(IA, "audit_three_plane_isolation", lambda: real_audit(apex_holds_customer_funds=True))
    chk = DOC._check_s3_intafaced_three_plane_isolation(root)               # a breach the audit finds fails the check
    assert chk["status"] == DOC.STATUS_FAIL and chk["details"]["isolation_audit_status"] == "BREACH"
    assert any(e.startswith("isolation_audit_breach:APEX_MUST_NEVER_HOLD_CUSTOMER_FUNDS") for e in chk["details"]["errors"])

    def forged():                                                          # flags that claim more than the checks support
        doc = dict(real_audit())
        doc["ok"] = doc["three_plane_isolated"] = True
        doc["isolation_status"] = "ISOLATED"
        return doc
    monkeypatch.setattr(IA, "audit_three_plane_isolation", forged)
    chk = DOC._check_s3_intafaced_three_plane_isolation(root)
    assert chk["status"] == DOC.STATUS_FAIL and chk["details"]["three_plane_isolated"] is False
    assert any(e.startswith("isolation_audit_certificate_invalid:") for e in chk["details"]["errors"])

    def boom():
        raise RuntimeError("audit unavailable")
    monkeypatch.setattr(IA, "audit_three_plane_isolation", boom)
    chk = DOC._check_s3_intafaced_three_plane_isolation(root)               # an audit that cannot run never passes
    assert chk["status"] == DOC.STATUS_FAIL and "isolation_audit_unavailable:RuntimeError" in chk["details"]["errors"]


# ---------------------------------------------------------------------------
# 4. Estate Docs & Handoff Hygiene Verification
# ---------------------------------------------------------------------------

def test_wave59_estate_docs_and_handoff_hygiene():
    status_doc = ROOT / "docs" / "APEX_WAVE59_FULL_APP_STATUS.md"
    handoff_doc = ROOT / "docs" / "AGENT_HANDOFF.md"
    archive_doc = ROOT / "docs" / "archive" / "AGENT_HANDOFF_2026-12-03_PRE_W59.md"

    assert status_doc.is_file()
    assert handoff_doc.is_file()
    assert archive_doc.is_file()

    status_txt = status_doc.read_text(encoding="utf-8")
    handoff_txt = handoff_doc.read_text(encoding="utf-8")
    assert len(handoff_txt.splitlines()) <= 125

    # Verify key factual markers across Stages 1-3 in status doc
    for marker in (
        "ApexAtomicFlashExecutor.sol",
        "ApexAtomicFlashExecutorV3.sol",
        "ApexRedStoneAtomAdapter.sol",
        "16/16",
        "19/21",
        "universal_fleet_launcher.py",
        "v26.1.1",
        "apex.full_app_readiness_doctor",
    ):
        assert marker in status_txt, f"Missing {marker!r} in APEX_WAVE59_FULL_APP_STATUS.md"

    # Verify archive pointer & SHA-256 match
    archive_sha = hashlib.sha256(archive_doc.read_bytes()).hexdigest().upper()
    assert "AGENT_HANDOFF_2026-12-03_PRE_W59.md" in handoff_txt
    assert archive_sha in handoff_txt

    # Zero raw 0x 40-hex addresses or secrets in new/updated docs
    for txt in (status_txt, handoff_txt):
        assert not _RAW_ETH_ADDR_RE.search(txt)
        assert not _RAW_HEX64_RE.search(txt)
        assert not _SECRET_LEAK_RE.search(txt)
