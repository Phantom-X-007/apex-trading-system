"""Tests for Wave 24-A Repo-Wide Operating Stance Auditor (`apex/app_stance_auditor.py`).

Verifies:
- Pure Lane A safety posture & AST import purity (zero live/key/signing imports)
- Exact Lane B synchronization with `scripts/check_lane_guard.py`
- AST & filesystem scanning on isolated synthetic fixture repositories
- Exact posture, lane, OMS switch, MEV launch lock, Rust hot-path & armed-default detection
- Deterministic `snapshot_sha256` and zero secret / zero raw-host-path leakage
- Live repository audit across all 27 scopes, 11 standalone bots (including `meme_jito_bot`),
  10 Master Strategy desks, 5 finding categories, Wave 26-F Rust speed-stack registration &
  live `core_bridge.hot_path_status()`, and Top-15 profit-per-hour execution queue
- CLI human summary, `--json`, `--out` atomic write, and `--top` modes
"""
from __future__ import annotations

import ast
import copy
import json
from pathlib import Path
from typing import Dict

import pytest

from apex import app_stance_auditor as asa

REPO_ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- helpers & fixtures
def _write(base: Path, rel: str, content: str) -> Path:
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8", newline="\n")
    return p


def _make_synthetic_repo(tmp_path: Path) -> Path:
    """Create a compact, deterministic synthetic repo exercising every auditor branch."""
    _write(
        tmp_path,
        "apex/live/mainnet.py",
        "from apex.live import order_gate\nLIVE_ORDER_CAPABLE = True\n",
    )
    _write(
        tmp_path,
        "apex/live/order_gate.py",
        "from decimal import Decimal\nMAX_SLIP = Decimal('0.005')\n",
    )
    _write(
        tmp_path,
        "apex/live/oms_switches.py",
        "FRESH_MID = False\nEXIT_BAND = False\nTRANSFER_ADJUST = False\n",
    )
    _write(
        tmp_path,
        "apex/strategies/causal_strat.py",
        (
            "from decimal import Decimal\n"
            "PAPER_SHADOW_ONLY = True\n"
            "LIVE_ORDER_CAPABLE = False\n"
            "SCHEMA = 'apex.test.v1'\n"
            "def prove_causality():\n"
            "    return 'prefix_sha256'\n"
        ),
    )
    _write(
        tmp_path,
        "apex/strategies/leaky_monitoring_strat.py",
        (
            '"""Monitoring-only strategy draft."""\n'
            "PAPER_SHADOW_ONLY = True\n"
            "LIVE_ORDER_CAPABLE = False\n"
            "def signal(x):\n"
            "    return x\n"
        ),
    )
    _write(
        tmp_path,
        "apex/strategies/stopgrid.py",
        '"""Research-only closed stopgrid EA."""\nPAPER_SHADOW_ONLY = True\nLIVE_ORDER_CAPABLE = False\n',
    )
    _write(
        tmp_path,
        "apex/rates/usd_rate_map.py",
        "from decimal import Decimal\nPAPER_SHADOW_ONLY = True\nLIVE_ORDER_CAPABLE = False\n",
    )
    _write(
        tmp_path,
        "apex/core_bridge.py",
        "def round_hl(x):\n    return x\n",
    )
    _write(
        tmp_path,
        "rust/apex-core/src/hl.rs",
        "pub struct Dec(pub i64);\n",
    )
    _write(
        tmp_path,
        "mev_bot/hyperevm_ws_keeper.mjs",
        "// APEX_MEV_LIVE_ARMED=1 mentioned in comment only\nconst armed = process.env.APEX_MEV_LIVE_ARMED === '1';\n",
    )
    _write(
        tmp_path,
        "mev_bot/env.example",
        "APEX_MEV_LIVE_ARMED=0\nAPEX_DEPLOY_ARMED=0\n",
    )
    _write(
        tmp_path,
        "mev_bot/launch_lock.json",
        json.dumps(
            {
                "schema": "APEX_MEV_LAUNCH_LOCK_V2",
                "lockedFileCount": 15,
                "expectedBytecodeSha256": "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642",
                "files": {f"mev_bot/f{i}.mjs": "a" * 64 for i in range(15)},
            }
        ),
    )
    _write(
        tmp_path,
        "hypercore_evm_arb/hypercore_arb_runner.mjs",
        "const armed = process.env.HYPERCORE_ARB_LIVE_ARMED === '1';\n",
    )
    _write(
        tmp_path,
        "deploy/fleet_supervisor.mjs",
        "const fleetArmed = process.env.APEX_FLEET_LIVE_ARMED === '1';\n",
    )
    _write(
        tmp_path,
        "deploy/README_VPS_FLEET.md",
        "| `hypercore_evm_arb` | not built yet |\n",
    )
    _write(
        tmp_path,
        "apex/app/version.py",
        'VERSION = "21.8.0"\nSHELL = "apex-shell-v21-8"\n',
    )
    # Excluded secret/runtime files that MUST be ignored
    _write(tmp_path, "state/mainnet/run.ps1", "HL_MAINNET_AGENT_KEY=0x" + "1" * 64 + "\n")
    _write(tmp_path, "mev_bot/.env", "APEX_MEV_LIVE_ARMED=1\nPRIVATE_KEY=0x" + "2" * 64 + "\n")
    _write(tmp_path, "mev_bot/node_modules/pkg/index.js", "const LIVE_ARMED = true;\n")
    _write(tmp_path, "rust/target/debug/gen.rs", "fn main() {}\n")
    _write(tmp_path, "apex/strategies/secret.key", "-----BEGIN PRIVATE KEY-----\n")
    return tmp_path


@pytest.fixture(scope="module")
def live_report() -> Dict[str, object]:
    return asa.audit_repository(REPO_ROOT)


# --------------------------------------------------------------------------- 1. Safety posture & Lane B sync
def test_module_safety_flags_and_schema():
    assert asa.PAPER_SHADOW_ONLY is True
    assert asa.LIVE_ORDER_CAPABLE is False
    assert asa.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert asa.SCHEMA == "apex.app_stance_audit.v1"


def test_auditor_ast_import_purity():
    src = (REPO_ROOT / "apex" / "app_stance_auditor.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden = {
        "eth_account",
        "web3",
        "ccxt",
        "hyperliquid",
        "solana",
        "solders",
        "subprocess",
        "socket",
        "urllib",
        "requests",
        "httpx",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top not in forbidden, alias.name
                assert not alias.name.startswith("apex.live"), alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            assert top not in forbidden, node.module
            assert not node.module.startswith("apex.live"), node.module


def test_lane_b_definitions_match_check_lane_guard():
    import importlib.util

    guard_path = REPO_ROOT / "scripts" / "check_lane_guard.py"
    spec = importlib.util.spec_from_file_location("_check_lane_guard_sync", guard_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert isinstance(asa.LANE_B_EXACT, frozenset)
    assert all(isinstance(p, str) for p in asa.LANE_B_EXACT)
    assert isinstance(asa.LANE_B_PREFIXES, tuple)
    assert all(isinstance(p, str) for p in asa.LANE_B_PREFIXES)
    assert asa.LANE_B_EXACT == mod.LANE_B_EXACT
    assert asa.LANE_B_PREFIXES == mod.LANE_B_PREFIXES


def test_load_lane_b_from_guard_tracks_source_and_falls_back_when_absent(tmp_path: Path):
    custom_guard = _write(
        tmp_path,
        "scripts/check_lane_guard.py",
        (
            'LANE_B_EXACT: frozenset[str] = frozenset({"apex/live/mainnet.py", "apex/new_protected.py"})\n'
            'LANE_B_PREFIXES: tuple[str, ...] = ("apex/live/", "new_protected_dir/")\n'
        ),
    )
    exact, prefixes = asa._load_lane_b_from_guard(custom_guard)
    assert isinstance(exact, frozenset)
    assert isinstance(prefixes, tuple)
    assert exact == frozenset({"apex/live/mainnet.py", "apex/new_protected.py"})
    assert prefixes == ("apex/live/", "new_protected_dir/")

    fb_exact, fb_prefixes = asa._load_lane_b_from_guard(tmp_path / "absent" / "check_lane_guard.py")
    assert fb_exact == asa._FALLBACK_LANE_B_EXACT
    assert fb_prefixes == asa._FALLBACK_LANE_B_PREFIXES

    broken_guard = _write(tmp_path, "scripts/broken_guard.py", "OTHER = 1\n")
    with pytest.raises(ValueError, match="LANE_B_EXACT"):
        asa._load_lane_b_from_guard(broken_guard)


def test_classify_lane_exact_and_prefix_rules():
    for p in (
        "apex/live/mainnet.py",
        "apex/live/oms_switches.py",
        "apex/carry_exec/engine.py",
        "apex/desk/execution.py",
        "apex/execution/brokers.py",
        "apex/fund/ledger.py",
        "apex/core_bridge.py",
        "rust/apex-core/src/hl.rs",
        "mev_bot/hyperevm_ws_keeper.mjs",
        # W58 PR-B6: Stage 1 live-signing bot folders and the armed fleet supervisor are Lane B
        "sol_jito_bot/sol_jito_runner.mjs",
        "meme_jito_bot/meme_jito_runner.mjs",
        "meme_jito_bot/meme_shadow_telemetry.mjs",
        "deploy/fleet_supervisor.mjs",
    ):
        assert asa.classify_lane(p) == asa.LANE_B, p

    for p in (
        "apex/app_stance_auditor.py",
        "apex/strategies/carry_maker24.py",
        "apex/rates/usd_rate_map.py",
        "apex/sessions/session_desk.py",
        "apex/liq_desk/cascade_and_radar.py",
        "apex/ground_truth/thermal_and_onchain.py",
        "apex/meme_desk/sniper_engine.py",
        "hypercore_evm_arb/hypercore_arb_runner.mjs",
        "pga_gas_optimizer/pga_runner.mjs",
        "deploy/soak_all_bots.mjs",
    ):
        assert asa.classify_lane(p) == asa.LANE_A, p


def test_normalize_rel_path_handles_windows_and_dot_prefix():
    assert asa.normalize_rel_path(".\\apex\\live\\mainnet.py") == "apex/live/mainnet.py"
    assert asa.normalize_rel_path("././mev_bot/chains.mjs") == "mev_bot/chains.mjs"


def test_audit_repository_rejects_missing_root(tmp_path: Path):
    missing = tmp_path / "does_not_exist"
    with pytest.raises(ValueError, match="does not exist"):
        asa.audit_repository(missing)


# --------------------------------------------------------------------------- 2. Synthetic fixture AST & scanner tests
def test_synthetic_repo_ast_flags_and_causality(tmp_path: Path):
    repo = _make_synthetic_repo(tmp_path)
    rep = asa.audit_repository(repo)
    mods = {m["path"]: m for m in rep["modules"]}

    causal = mods["apex/strategies/causal_strat.py"]
    assert causal["lane"] == asa.LANE_A
    assert causal["posture"] == asa.POSTURE_PAPER_SHADOW_ONLY
    assert causal["paper_shadow_flag"] is True
    assert causal["live_order_capable_flag"] is False
    assert causal["schema_flag"] == "apex.test.v1"
    assert causal["uses_decimal"] is True
    assert causal["has_causality_proof"] is True
    assert asa.FINDING_MISSING_WIRING not in causal["finding_categories"]

    leaky = mods["apex/strategies/leaky_monitoring_strat.py"]
    assert leaky["has_causality_proof"] is False
    assert asa.FINDING_MISSING_WIRING in leaky["finding_categories"]
    assert asa.FINDING_THROTTLED in leaky["finding_categories"]


def test_synthetic_clean_failure_not_tagged_throttled(tmp_path: Path):
    repo = _make_synthetic_repo(tmp_path)
    rep = asa.audit_repository(repo)
    mods = {m["path"]: m for m in rep["modules"]}
    sg = mods["apex/strategies/stopgrid.py"]
    assert asa.FINDING_CLEAN_FAILURE in sg["finding_categories"]
    assert asa.FINDING_THROTTLED not in sg["finding_categories"]
    assert asa.FINDING_MISSING_WIRING not in sg["finding_categories"]


def test_synthetic_live_reachability_graph(tmp_path: Path):
    repo = _make_synthetic_repo(tmp_path)
    reachable = asa.compute_live_reachable_modules(repo)
    assert "apex/live/mainnet.py" in reachable
    assert "apex/live/order_gate.py" in reachable
    assert "apex/strategies/causal_strat.py" not in reachable


def test_synthetic_oms_switches_ast_count_all_off_and_partial(tmp_path: Path):
    repo = _make_synthetic_repo(tmp_path)
    rep1 = asa.audit_repository(repo)
    oms1 = rep1["repo_summary"]["oms_switches_status"]
    assert oms1["present"] is True
    assert oms1["total_count"] == 3
    assert oms1["enabled_count"] == 0
    assert oms1["all_ship_off"] is True

    _write(repo, "apex/live/oms_switches.py", "FRESH_MID = True\nEXIT_BAND = True\nTRANSFER_ADJUST = False\n")
    rep2 = asa.audit_repository(repo)
    oms2 = rep2["repo_summary"]["oms_switches_status"]
    assert oms2["enabled_count"] == 2
    assert oms2["all_ship_off"] is False
    assert oms2["enabled_switches"] == ["EXIT_BAND", "FRESH_MID"]
    assert rep1["snapshot_sha256"] != rep2["snapshot_sha256"]


def test_synthetic_mev_launch_lock_consistent_and_corrupt(tmp_path: Path):
    repo = _make_synthetic_repo(tmp_path)
    rep1 = asa.audit_repository(repo)
    lock1 = rep1["repo_summary"]["mev_launch_lock_status"]
    assert lock1["present"] is True
    assert lock1["count_consistent"] is True
    assert lock1["locked_file_count"] == 15

    _write(repo, "mev_bot/launch_lock.json", "{not valid json")
    rep2 = asa.audit_repository(repo)
    lock2 = rep2["repo_summary"]["mev_launch_lock_status"]
    assert lock2["schema"] == "INVALID_JSON"
    assert lock2["count_consistent"] is False


def test_synthetic_rust_hot_path_unwired_then_wired(tmp_path: Path):
    repo = _make_synthetic_repo(tmp_path)
    rep1 = asa.audit_repository(repo)
    assert rep1["repo_summary"]["rust_hot_path_wired"] is False
    assert rep1["repo_summary"]["rust_speed_stack_registered"] is False
    assert rep1["repo_summary"]["rust_speed_stack_wheel_active"] is False
    mods1 = {m["path"]: m for m in rep1["modules"]}
    assert asa.FINDING_MISSING_WIRING in mods1["rust/apex-core/src/hl.rs"]["finding_categories"]

    _write(repo, "apex/live/mainnet.py", "from apex import core_bridge\nLIVE_ORDER_CAPABLE = True\n")
    _write(repo, "apex/meme_shield.py", "import apex.core_bridge\nPAPER_SHADOW_ONLY = True\n")
    rep2 = asa.audit_repository(repo)
    assert rep2["repo_summary"]["rust_hot_path_wired"] is True


def test_synthetic_rust_speed_stack_registration_and_honest_wheel_status(tmp_path: Path, monkeypatch):
    repo = _make_synthetic_repo(tmp_path)
    # Commented-out registration must NOT spoof speed_stack_registered.
    _write(repo, "rust/apex-core/src/lib.rs", "// pub mod speed_stack;\n")
    _write(repo, "rust/apex-core/src/py.rs", "// crate::speed_stack::pybind::register(m)?;\n")
    _write(repo, "rust/apex-core/src/speed_stack.rs", "// wrap_pyfunction!(eval_meme_shield_bitmask, m)\n")
    rep_commented = asa.audit_repository(repo)
    rc_commented = rep_commented["subsystems"]["E_core_systems_and_infra"]["rust_core"]
    assert rc_commented["speed_stack_registered"] is False
    assert rc_commented["py_rs_registers_speed_stack"] is False
    assert rc_commented["lib_rs_exposes_speed_stack"] is False
    assert rc_commented["speed_stack_wheel_active"] is False

    # Real Wave 26-F source registration + core_bridge speed-stack functions.
    _write(repo, "rust/apex-core/src/lib.rs", "pub mod hl;\npub mod speed_stack;\n")
    _write(
        repo,
        "rust/apex-core/src/py.rs",
        "fn apex_core(m: &Bound<'_, PyModule>) -> PyResult<()> {\n    crate::speed_stack::pybind::register(m)?;\n    Ok(())\n}\n",
    )
    _write(
        repo,
        "rust/apex-core/src/speed_stack.rs",
        (
            "pub mod pybind {\n"
            "  pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {\n"
            "    m.add_function(wrap_pyfunction!(eval_meme_shield_bitmask, m)?)?;\n"
            "    m.add_function(wrap_pyfunction!(eval_jito_ev_lamports, m)?)?;\n"
            "    m.add_function(wrap_pyfunction!(hl_alo_maker_price_str, m)?)?;\n"
            "    m.add_function(wrap_pyfunction!(speed_stack_contract, m)?)?;\n"
            "    Ok(())\n"
            "  }\n"
            "}\n"
        ),
    )
    _write(
        repo,
        "apex/core_bridge.py",
        (
            "def speed_stack_contract(): return 'speed_stack/2'\n"
            "def hot_path_status(): return {}\n"
            "def fast_meme_shield_eval(): return (True, 0)\n"
            "def fast_jito_ev_lamports(): return (True, 1)\n"
            "def fast_hl_alo_maker_price(): return '1'\n"
        ),
    )

    # Case A: wheel is built (stale 0.1.0) -> kernels stay on python -> must NOT fake activation!
    monkeypatch.setattr(
        asa,
        "_probe_core_bridge_hot_path_status",
        lambda _root, _has: {
            "rust_built": True,
            "rust_enabled": True,
            "rust_version": "0.1.0",
            "kernels": {"hl_alo": "python", "jito_ev": "python", "meme_shield": "python"},
            "reasons": {
                "hl_alo": "python: this build does not register the kernel",
                "jito_ev": "python: this build does not register the kernel",
                "meme_shield": "python: this build does not register the kernel",
            },
            "contract": "speed_stack/2",
        },
    )
    rep_stale = asa.audit_repository(repo)
    rc_stale = rep_stale["subsystems"]["E_core_systems_and_infra"]["rust_core"]
    assert rc_stale["speed_stack_registered"] is True
    assert rc_stale["py_rs_registers_speed_stack"] is True
    assert rc_stale["speed_stack_wheel_active"] is False
    assert rc_stale["speed_stack_active_rust_kernels"] == []
    assert rep_stale["repo_summary"]["rust_speed_stack_registered"] is True
    assert rep_stale["repo_summary"]["rust_speed_stack_wheel_active"] is False

    # Case B: rebuilt wheel activates all three Rust speed-stack kernels.
    monkeypatch.setattr(
        asa,
        "_probe_core_bridge_hot_path_status",
        lambda _root, _has: {
            "rust_built": True,
            "rust_enabled": True,
            "rust_version": "0.2.0",
            "kernels": {"hl_alo": "rust", "jito_ev": "rust", "meme_shield": "rust"},
            "reasons": {"hl_alo": "rust", "jito_ev": "rust", "meme_shield": "rust"},
            "contract": "speed_stack/2",
        },
    )
    rep_active = asa.audit_repository(repo)
    rc_active = rep_active["subsystems"]["E_core_systems_and_infra"]["rust_core"]
    assert rc_active["speed_stack_registered"] is True
    assert rc_active["speed_stack_wheel_active"] is True
    assert rc_active["speed_stack_active_rust_kernels"] == ["hl_alo", "jito_ev", "meme_shield"]
    assert rep_active["repo_summary"]["rust_speed_stack_wheel_active"] is True
    assert rep_stale["snapshot_sha256"] != rep_active["snapshot_sha256"]


def test_synthetic_deploy_readme_stale_hypercore_detected(tmp_path: Path):
    repo = _make_synthetic_repo(tmp_path)
    rep = asa.audit_repository(repo)
    assert rep["subsystems"]["E_core_systems_and_infra"]["deploy_readme_stale_hypercore_note"] is True
    mods = {m["path"]: m for m in rep["modules"]}
    assert asa.FINDING_MISSING_WIRING in mods["deploy/fleet_supervisor.mjs"]["finding_categories"]


def test_check_armed_default_safe_js_comments_vs_unsafe_defaults():
    safe_js = """
    /* Broadcast gate: APEX_MEV_LIVE_ARMED=1 */
    // APEX_DEPLOY_ARMED=1 only by owner
    const live = process.env.APEX_MEV_LIVE_ARMED === "1";
    const defOff = process.env.APEX_MEV_LIVE_ARMED ?? "0";
    """
    assert asa.check_armed_default_safe(safe_js, ".mjs") is True

    for unsafe in (
        "const APEX_MEV_LIVE_ARMED = true;",
        'const APEX_MEV_LIVE_ARMED = "1";',
        "const x = process.env.APEX_MEV_LIVE_ARMED ?? '1';",
        'const x = process.env.SOL_JITO_LIVE_ARMED || "1";',
    ):
        assert asa.check_armed_default_safe(unsafe, ".mjs") is False, unsafe


def test_check_armed_default_safe_shell_and_env_templates():
    safe_env = "# APEX_MEV_LIVE_ARMED=1\nAPEX_MEV_LIVE_ARMED=0\nAPEX_DEPLOY_ARMED=0\n"
    assert asa.check_armed_default_safe(safe_env, ".example") is True
    assert asa.check_armed_default_safe("APEX_MEV_LIVE_ARMED=1\n", ".example") is False
    assert asa.check_armed_default_safe("export SOL_JITO_LIVE_ARMED=true\n", ".sh") is False


def test_synthetic_bot_unsafe_env_example_marks_bot_unsafe(tmp_path: Path):
    repo = _make_synthetic_repo(tmp_path)
    _write(repo, "mev_bot/env.example", "APEX_MEV_LIVE_ARMED=1\n")
    _write(repo, "meme_jito_bot/meme_jito_runner.mjs", "const armed = process.env.MEME_JITO_LIVE_ARMED === '1';\n")
    _write(repo, "meme_jito_bot/env.example", "MEME_JITO_LIVE_ARMED=1\n")
    rep = asa.audit_repository(repo)
    fleet = {b["bot_id"]: b for b in rep["subsystems"]["C_standalone_zero_capital_bots"]["fleet"]}
    mev_entry = fleet["mev_bot"]
    assert mev_entry["armed_default_safe"] is False
    assert mev_entry["posture"] == "MISSING_OR_UNSAFE"
    meme_entry = fleet["meme_jito_bot"]
    assert meme_entry["present"] is True
    assert meme_entry["runner_present"] is True
    assert meme_entry["armed_default_safe"] is False
    assert meme_entry["posture"] == "MISSING_OR_UNSAFE"


def test_synthetic_repo_excludes_secrets_state_node_modules_target(tmp_path: Path):
    repo = _make_synthetic_repo(tmp_path)
    rep = asa.audit_repository(repo)
    paths = {m["path"] for m in rep["modules"]}
    assert not any("state/" in p for p in paths)
    assert not any(".env" in p for p in paths)
    assert not any("node_modules/" in p for p in paths)
    assert not any("target/" in p for p in paths)
    assert not any(p.endswith(".key") for p in paths)
    asa.assert_no_leaks(asa.canonical_json(rep))


def test_synthetic_python_syntax_error_handled_gracefully(tmp_path: Path):
    repo = _make_synthetic_repo(tmp_path)
    _write(repo, "apex/strategies/broken.py", "def bad(:\n    pass\n")
    rep = asa.audit_repository(repo)
    mods = {m["path"]: m for m in rep["modules"]}
    assert asa.FINDING_MISSING_WIRING in mods["apex/strategies/broken.py"]["finding_categories"]
    assert "syntax error" in mods["apex/strategies/broken.py"]["notes"].lower()


def test_assert_no_leaks_catches_host_paths_and_secrets():
    asa.assert_no_leaks('{"path":"apex/live/mainnet.py","ok":true}')
    for bad in (
        '{"path":"C:\\\\Users\\\\Alice\\\\repo"}',
        '{"path":"C:/Users/Alice/repo"}',
        '{"path":"/home/alice/repo"}',
        '{"path":"/tmp/scratch/foo"}',
        '{"k":"0x' + "a" * 64 + '"}',
        '{"k":"-----BEGIN RSA PRIVATE KEY-----"}',
        '{"k":"ghp_' + "A" * 24 + '"}',
        '{"k":"AKIA1234567890ABCDEF"}',
        '{"k":"sk-live-' + "B" * 24 + '"}',
    ):
        with pytest.raises(ValueError):
            asa.assert_no_leaks(bad)


def test_verify_report_hash_detects_tampering(tmp_path: Path):
    repo = _make_synthetic_repo(tmp_path)
    rep = asa.audit_repository(repo)
    assert asa.verify_report_hash(rep) is True

    tampered = copy.deepcopy(rep)
    tampered["repo_summary"]["total_modules_scanned"] += 1
    assert asa.verify_report_hash(tampered) is False

    bad_hash = copy.deepcopy(rep)
    bad_hash["snapshot_sha256"] = "0" * 64
    assert asa.verify_report_hash(bad_hash) is False


def test_synthetic_repo_determinism_identical_sha256(tmp_path: Path):
    repo = _make_synthetic_repo(tmp_path)
    r1 = asa.audit_repository(repo)
    r2 = asa.audit_repository(repo)
    assert r1["snapshot_sha256"] == r2["snapshot_sha256"]
    assert asa.canonical_json(r1) == asa.canonical_json(r2)


# --------------------------------------------------------------------------- 3. Live repo audit verification
def test_live_repo_schema_and_safety_flags(live_report: Dict[str, object]):
    assert live_report["schema"] == "apex.app_stance_audit.v1"
    assert live_report["paper_shadow_only"] is True
    assert live_report["live_order_capable"] is False
    assert live_report["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert asa.verify_report_hash(live_report) is True


def test_live_repo_audit_determinism_across_runs(live_report: Dict[str, object]):
    second = asa.audit_repository(REPO_ROOT)
    assert second["snapshot_sha256"] == live_report["snapshot_sha256"]
    assert asa.canonical_json(second) == asa.canonical_json(live_report)


def test_live_repo_zero_secrets_or_host_paths_leaked(live_report: Dict[str, object]):
    raw = asa.canonical_json(live_report)
    asa.assert_no_leaks(raw)
    assert str(REPO_ROOT).replace("\\", "/") not in raw
    assert str(REPO_ROOT) not in raw


def test_live_repo_all_27_target_scopes_scanned(live_report: Dict[str, object]):
    scopes = live_report["repo_summary"]["scope_counts"]
    expected_scopes = {
        "apex",
        "apex/strategies",
        "apex/alpha",
        "apex/options",
        "apex/fund",
        "apex/desk",
        "apex/execution",
        "apex/carry_exec",
        "apex/live",
        "apex/rates",
        "apex/sessions",
        "apex/liq_desk",
        "apex/ground_truth",
        "apex/meme_desk",
        "rust",
        "mev_bot",
        "sui_mev_bot",
        "keepers_evm",
        "evm_hidden_edges_bot",
        "univ4_fluid_bot",
        "oracle_rebase_bot",
        "pga_gas_optimizer",
        "sol_jito_bot",
        "meme_jito_bot",
        "stablecoin_depeg_bot",
        "hypercore_evm_arb",
        "deploy",
    }
    assert expected_scopes <= set(scopes)
    for sc in expected_scopes:
        assert scopes[sc] >= 1, sc
    assert live_report["repo_summary"]["total_modules_scanned"] == sum(scopes.values())
    assert live_report["repo_summary"]["total_modules_scanned"] >= 500


def test_live_repo_lane_and_posture_counts_sum_cleanly(live_report: Dict[str, object]):
    s = live_report["repo_summary"]
    total = s["total_modules_scanned"]
    assert sum(s["lane_counts"].values()) == total
    assert sum(s["posture_counts"].values()) == total
    assert s["lane_counts"][asa.LANE_A] > 0
    assert s["lane_counts"][asa.LANE_B] > 0
    for p in asa.ALL_POSTURES:
        assert s["posture_counts"][p] > 0, p


def test_live_repo_key_module_lanes_and_postures(live_report: Dict[str, object]):
    mods = {m["path"]: m for m in live_report["modules"]}

    assert mods["apex/live/mainnet.py"]["lane"] == asa.LANE_B
    assert mods["apex/live/mainnet.py"]["posture"] == asa.POSTURE_LIVE_CAPABLE
    assert mods["apex/live/mainnet.py"]["live_reachable"] is True

    assert mods["apex/carry_exec/engine.py"]["lane"] == asa.LANE_B
    assert mods["apex/carry_exec/engine.py"]["posture"] == asa.POSTURE_LIVE_CAPABLE

    assert mods["apex/app_stance_auditor.py"]["lane"] == asa.LANE_A
    assert mods["apex/app_stance_auditor.py"]["posture"] == asa.POSTURE_READONLY_AUDIT

    assert mods["apex/security_audit.py"]["lane"] == asa.LANE_B
    assert mods["apex/security_audit.py"]["posture"] == asa.POSTURE_READONLY_AUDIT

    assert mods["apex/rates/usd_rate_map.py"]["lane"] == asa.LANE_A
    assert mods["apex/rates/usd_rate_map.py"]["posture"] == asa.POSTURE_PAPER_SHADOW_ONLY

    assert mods["apex/sessions/session_desk.py"]["lane"] == asa.LANE_A
    assert mods["apex/sessions/session_desk.py"]["posture"] == asa.POSTURE_PAPER_SHADOW_ONLY
    assert mods["apex/sessions/session_desk.py"]["has_causality_proof"] is True

    assert mods["mev_bot/hyperevm_ws_keeper.mjs"]["lane"] == asa.LANE_B
    assert mods["mev_bot/hyperevm_ws_keeper.mjs"]["posture"] == asa.POSTURE_DISARMED_BOT_READY

    # W58 PR-B6 promoted the Stage 1 live-signing bot folders to Lane B; they still ship disarmed.
    assert mods["sol_jito_bot/sol_jito_runner.mjs"]["lane"] == asa.LANE_B
    assert mods["sol_jito_bot/sol_jito_runner.mjs"]["posture"] == asa.POSTURE_DISARMED_BOT_READY

    assert mods["meme_jito_bot/meme_jito_runner.mjs"]["lane"] == asa.LANE_B
    assert mods["meme_jito_bot/meme_jito_runner.mjs"]["posture"] == asa.POSTURE_DISARMED_BOT_READY
    assert mods["meme_jito_bot/meme_jito_runner.mjs"]["armed_default_safe"] is True
    assert mods["meme_jito_bot/meme_shadow_telemetry.mjs"]["lane"] == asa.LANE_B
    assert mods["meme_jito_bot/meme_shadow_telemetry.mjs"]["posture"] == asa.POSTURE_DISARMED_BOT_READY
    assert mods["meme_jito_bot/meme_shadow_telemetry.mjs"]["armed_default_safe"] is True


def test_live_repo_oms_switches_ship_in_the_owners_launch_posture(live_report: Dict[str, object]):
    """Owner launch sign-off 2026-12-01: 19 of 21 ON, STAGGER_FULL_PASS and TESTNET_HALT_PER_ORDER OFF (arming stays separate)."""
    oms = live_report["repo_summary"]["oms_switches_status"]
    assert oms["present"] is True
    assert oms["total_count"] == 21
    assert oms["enabled_count"] == 19
    assert oms["disabled_switches"] == ["STAGGER_FULL_PASS", "TESTNET_HALT_PER_ORDER"]
    assert oms["all_ship_off"] is False
    assert oms["launch_posture_match"] is True                     # tuesday_golive_preflight.LAUNCH_POSTURE_ON/OFF, exactly
    assert oms["launch_posture_unexpected_on"] == [] and oms["launch_posture_unexpected_off"] == []


def test_live_repo_mev_launch_lock_verified(live_report: Dict[str, object]):
    lock = live_report["repo_summary"]["mev_launch_lock_status"]
    assert lock["present"] is True
    assert lock["count_consistent"] is True
    assert lock["locked_file_count"] >= 18
    assert lock["expected_bytecode_sha256"] == "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642"


def test_live_repo_all_11_standalone_bots_disarmed_ready(live_report: Dict[str, object]):
    s = live_report["repo_summary"]
    assert s["standalone_bot_count"] == 11
    assert s["disarmed_bots_verified"] == 11
    fleet = live_report["subsystems"]["C_standalone_zero_capital_bots"]["fleet"]
    assert len(fleet) == 11
    bot_ids = {b["bot_id"] for b in fleet}
    assert "meme_jito_bot" in bot_ids
    for bot in fleet:
        assert bot["present"] is True, bot["bot_id"]
        assert bot["runner_present"] is True, bot["expected_runner"]
        assert bot["armed_default_safe"] is True, bot["bot_id"]
        assert bot["posture"] == asa.POSTURE_DISARMED_BOT_READY, bot["bot_id"]
        assert bot["owner_unblock"], bot["bot_id"]


def test_live_repo_all_10_master_strategy_desks_covered(live_report: Dict[str, object]):
    desks = live_report["subsystems"]["D_master_strategy_desks"]["desks"]
    assert len(desks) == 10
    for d in desks:
        assert d["present"] is True, d["desk"]
        assert d["verified_evidence"], d["desk"]
        assert d["next_step"], d["desk"]


def test_live_repo_hard_lines_all_enforced(live_report: Dict[str, object]):
    hl = live_report["hard_lines_compliance"]
    assert len(hl) == 5
    assert all(v == "ENFORCED" for v in hl.values())


def test_live_repo_finding_counts_match_lists(live_report: Dict[str, object]):
    counts = live_report["repo_summary"]["finding_category_counts"]
    by_cat = live_report["findings_by_category"]
    for cat in asa.ALL_FINDING_CATEGORIES:
        assert counts[cat] == len(by_cat[cat]), cat
        assert counts[cat] > 0, cat


def test_live_repo_clean_failures_verified(live_report: Dict[str, object]):
    clean_paths = {x["path"] for x in live_report["findings_by_category"][asa.FINDING_CLEAN_FAILURE]}
    throttled_paths = {x["path"] for x in live_report["findings_by_category"][asa.FINDING_THROTTLED]}
    for expected in (
        "apex/roc_reset.py",
        "apex/buy_the_breakers.py",
        "apex/shock_cross.py",
        "apex/hour_season.py",
        "apex/xyz_mom.py",
        "apex/cascade_fade.py",
        "apex/strategies/stopgrid.py",
        "apex/strategies/stopgrid_study.py",
    ):
        assert expected in clean_paths, expected
        assert expected not in throttled_paths, expected


def test_live_repo_throttled_and_undersized_verified(live_report: Dict[str, object]):
    throttled = {x["path"] for x in live_report["findings_by_category"][asa.FINDING_THROTTLED]}
    for expected in (
        "apex/live/dynamic.py",
        "apex/live/exch_stops.py",
        "apex/live/oms_switches.py",
        "apex/live/stack_exec.py",
        "apex/fade_forward.py",
        "apex/copy_book.py",
        "apex/whale_exit.py",
        "apex/live/crypto_book.py",
        "apex/stop_throttle_study.py",
    ):
        assert expected in throttled, expected


def test_live_repo_blocked_by_owner_infra_verified(live_report: Dict[str, object]):
    blocked = {x["path"]: x for x in live_report["findings_by_category"][asa.FINDING_BLOCKED_INFRA]}
    for expected in (
        "apex/vol_premium_catbond.py",
        "apex/rates/usd_rate_map.py",
        "apex/meme_shield.py",
        "apex/detective_funding_loops.py",
        "apex/weather_markets.py",
        "mev_bot/hyperevm_ws_keeper.mjs",
        "sol_jito_bot/sol_jito_runner.mjs",
        "meme_jito_bot/meme_jito_runner.mjs",
    ):
        assert expected in blocked, expected
        assert blocked[expected]["owner_unblock"], expected


def test_live_repo_duplicate_and_missing_wiring_verified(live_report: Dict[str, object]):
    dups = {x["path"] for x in live_report["findings_by_category"][asa.FINDING_DUPLICATE_NOISY]}
    for expected in ("apex/hl_pm.py", "apex/fund/hl_shadow.py", "apex/idea_mill.py", "apex/ops_reconcile.py"):
        assert expected in dups, expected

    wiring = {x["path"] for x in live_report["findings_by_category"][asa.FINDING_MISSING_WIRING]}
    for expected in ("rust/apex-core/src/hl.rs", "apex/core_bridge.py", "deploy/fleet_supervisor.mjs"):
        assert expected in wiring, expected
    assert live_report["repo_summary"]["rust_hot_path_wired"] is False


def test_live_repo_rust_speed_stack_registration_and_honest_core_bridge_status(live_report: Dict[str, object]):
    from apex import core_bridge as cb

    rust_core = live_report["subsystems"]["E_core_systems_and_infra"]["rust_core"]
    assert rust_core["speed_stack_rs_present"] is True
    assert rust_core["lib_rs_exposes_speed_stack"] is True
    assert rust_core["py_rs_registers_speed_stack"] is True
    assert rust_core["core_bridge_has_hot_path_status"] is True
    assert rust_core["speed_stack_registered"] is True
    assert rust_core["speed_stack_pyfunctions"] == [
        "eval_jito_ev_lamports",
        "eval_meme_shield_bitmask",
        "hl_alo_maker_price_str",
        "speed_stack_contract",
    ]
    assert live_report["repo_summary"]["rust_speed_stack_registered"] is True

    # Honest parity with live `core_bridge.hot_path_status()` — never fakes compiled wheel activation.
    live_cb = cb.hot_path_status()
    reported_cb = rust_core["core_bridge_hot_path_status"]
    assert reported_cb is not None
    assert reported_cb["rust_built"] == bool(live_cb["rust_built"])
    assert reported_cb["rust_enabled"] == bool(live_cb["rust_enabled"])
    assert reported_cb["kernels"] == dict(sorted(live_cb["kernels"].items()))
    assert reported_cb["contract"] == live_cb["contract"]
    expected_wheel_active = (
        bool(live_cb["rust_built"])
        and bool(live_cb["rust_enabled"])
        and bool(live_cb["kernels"])
        and all(eng == "rust" for eng in live_cb["kernels"].values())
    )
    assert rust_core["speed_stack_wheel_active"] is expected_wheel_active
    assert live_report["repo_summary"]["rust_speed_stack_wheel_active"] is expected_wheel_active


def test_live_repo_top_15_actions_structure_and_coverage(live_report: Dict[str, object]):
    actions = live_report["top_15_actions"]
    assert len(actions) == 15
    ranks = [a["rank"] for a in actions]
    assert ranks == list(range(1, 16))
    ids = [a["action_id"] for a in actions]
    assert len(set(ids)) == 15

    valid_owners = {"OWNER_ACTION", "AGENT_LANE_A", "AGENT_LANE_B_PLUS_OWNER", "JOINT_OWNER_AGENT"}
    subsystems_covered = set()
    for a in actions:
        assert a["lever"] in asa.ALL_LEVERS, a["action_id"]
        assert a["owner_type"] in valid_owners, a["action_id"]
        assert a["exact_unblock"], a["action_id"]
        assert a["expected_impact"], a["action_id"]
        assert a["hard_line_guard"], a["action_id"]
        assert len(a["existing_target_paths"]) >= 1, a["action_id"]
        subsystems_covered.add(a["subsystem"])

    assert subsystems_covered == {
        "A_live_and_testnet_books",
        "B_paper_and_research_strategies",
        "C_standalone_zero_capital_bots",
        "D_master_strategy_desks",
        "E_core_systems_and_infra",
    }


def test_live_repo_top_15_action_categories_include_key_deliverables(live_report: Dict[str, object]):
    joined = " | ".join(f"{a['title']} :: {a['exact_unblock']} :: {a['expected_impact']}" for a in live_report["top_15_actions"])
    for needle in (
        "mev_bot v2.5",
        "carry_sameday",
        "oms_switches.py",
        "4x ATR(20)",
        "1.3239",
        "Step 1 (25%)",
        "Frankfurt/AMS/NY",
        "sol_jito_bot",
        "O4 Manipulation Radar",
        "Deribit",
        "IBKR",
        "crypto_book",
        "H7",
        "delta-neutral",
        "Weather",
        "Rust apex-core",
        "MT5",
        "Phone Kill-Switch",
    ):
        assert needle.lower() in joined.lower(), f"Missing Top-15 coverage for {needle!r}"


def test_audit_report_doc_exists_complete_and_leak_free():
    doc = REPO_ROOT / "docs" / "FULL_APP_OPERATING_STANCE_AUDIT_2026-11-29.md"
    assert doc.is_file()
    txt = doc.read_text(encoding="utf-8")
    asa.assert_no_leaks(txt)
    for required_heading in (
        "apex.app_stance_audit.v1",
        "## A. Live & Testnet Books",
        "## B. Paper & Research Strategies",
        "## C. All 10 Standalone Zero-Capital Bots",
        "## D. All 10 Master Strategy Desks",
        "## E. Core Systems",
        "## F. Ranked Top-15 Immediate Profit-Per-Hour Execution Queue",
    ):
        assert required_heading in txt, required_heading


# --------------------------------------------------------------------------- 4. CLI tests
def test_cli_summary_mode(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    repo = _make_synthetic_repo(tmp_path)
    rc = asa.main(["--root", str(repo)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "APEX Operating Stance Audit (apex.app_stance_audit.v1)" in out
    assert "snapshot_sha256 :" in out
    assert "top_15_profit_per_hour_actions:" in out


def test_cli_json_mode_valid_and_verified(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    repo = _make_synthetic_repo(tmp_path)
    rc = asa.main(["--root", str(repo), "--json"])
    assert rc == 0
    raw = capsys.readouterr().out
    parsed = json.loads(raw)
    assert parsed["schema"] == "apex.app_stance_audit.v1"
    assert asa.verify_report_hash(parsed) is True


def test_cli_atomic_out_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    repo = _make_synthetic_repo(tmp_path)
    out_file = tmp_path / "out_dir" / "stance_audit.json"
    rc = asa.main(["--root", str(repo), "--out", str(out_file)])
    assert rc == 0
    capsys.readouterr()
    assert out_file.is_file()
    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    direct = asa.audit_repository(repo)
    assert loaded["snapshot_sha256"] == direct["snapshot_sha256"]


def test_cli_top_limit_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    repo = _make_synthetic_repo(tmp_path)
    rc = asa.main(["--root", str(repo), "--top", "5"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "#05 [" in out
    assert "#06 [" not in out


def test_cli_live_repo_runs_cleanly(capsys: pytest.CaptureFixture[str]):
    rc = asa.main(["--root", str(REPO_ROOT), "--top", "3"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "apex.app_stance_audit.v1" in out
    assert "#01 [" in out
    assert "#03 [" in out
    assert "#04 [" not in out
