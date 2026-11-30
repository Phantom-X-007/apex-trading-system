"""Wave 38-A (Pure Lane A): sealed pre-account verification receipt.

Every field in the receipt comes from a verification that ran in this build.
Nothing is assumed:

* ``security_audit`` runs ``apex.security_audit.run_audit`` in this process.
* ``rust_hot_path``, ``mev_launch_lock`` and ``public_rpc_probes`` come from
  ``apex.zero_cap_4chain_deployment_harness``: the native kernel benchmarks, the
  18-file seal plus pinned executor bytecode, and the fixed public read-only probes.
* ``atomic_flash_loan_engine`` builds the five-pattern snapshot twice, once on
  the Rust kernels and once on the Python twins, and compares the deterministic
  content digests.
* ``nextgen_zero_cap_infra`` runs the Wave 37-B self-verification snapshot.
* ``mev_bot_tests``, ``standalone_bot_soak`` and ``ofa_intent_solver_tests`` start
  ``node`` only when ``run_subprocesses=True``. Otherwise they are recorded as
  ``executed=False, ok=False``.
* ``three_plane_operational_isolation`` reads the source statically. APEX pays
  no builder fee, imports no Intafaced package and calls no Intafaced host.

``arb_ath_parity_verified`` requires two results. The fleet parity suite
``deploy/test/remaining_evm_bots_accelerator.test.mjs`` must pass, and all ten
standalone bot suites must pass in the soak.

Every stage-1 system gets five engineering checks. Each is computed from the
results above, and each is false when its backing result failed or did not run:
``production_fast_path_verified``, ``atomic_revert_verified``,
``hard_lines_verified``, ``disarmed_dry_run_passed`` and
``public_read_path_verified``. ``runner_rpc_verified``,
``launch_prerequisites_verified`` and ``gas_reserve_verified`` need the owner's
own accounts. A pre-account receipt always records them as false, and
``verify_receipt`` rejects a receipt that claims otherwise.

The seal is SHA-256 over JSON that omits ``snapshot_sha256``, with
``sort_keys=True``, ``separators=(",", ":")``, ``ensure_ascii=True`` and
``allow_nan=False``. The receipt holds no OS path, URL, wallet address, key or
token; ``build_pre_account_receipt`` refuses to return one that does. Paper and
shadow only: this module imports no ``apex.live`` code and arms nothing.
"""

from __future__ import annotations

import ast
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from decimal import Context, Decimal, ROUND_DOWN, localcontext
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, Tuple

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.pre_account_verification_receipt.v1"
PROVENANCE = "OPERATOR_DRY_RUN"

ROOT = Path(__file__).resolve().parents[1]
RECEIPT_PATH = Path("state/pre_account_verification_receipt.json")

STAGE_1_SYSTEM_IDS = (
    "ZC01_EVM_ATOMIC_FLASH_MEV",
    "ZC02_SOLANA_ATOMIC_JITO_BAM_KAMINO",
    "ZC03_SUI_ATOMIC_PTB_ENGINE",
    "ZC04_HYPEREVM_LIQUIDATION_AND_COREWRITER",
    "ZC05_CLEAN_OFA_INTENT_SOLVER",
    "ZC06_DEFI_FLASH_LIQUIDATION_KEEPERS",
    "ZC07_ZERO_CAP_STANDALONE_BOT_FLEET",
)
ENGINEERING_CHECKS = (
    "production_fast_path_verified",
    "atomic_revert_verified",
    "hard_lines_verified",
    "disarmed_dry_run_passed",
    "public_read_path_verified",
)
# Owner credentials are the only way these become true, and a pre-account receipt has none.
OWNER_ONLY_FIELDS = ("runner_rpc_verified", "launch_prerequisites_verified", "gas_reserve_verified")
CHECK_NAMES = (
    "security_audit", "rust_hot_path", "mev_launch_lock", "mev_bot_tests", "standalone_bot_soak",
    "atomic_flash_loan_engine", "nextgen_zero_cap_infra", "public_rpc_probes",
    "three_plane_operational_isolation", "ofa_intent_solver_tests",
)

SECURITY_CHECKS_TOTAL = 7
RUST_KERNELS_TOTAL = 13
LAUNCH_LOCK_FILES = 18
FLASH_PATTERNS_TOTAL = 5
PUBLIC_NETWORKS = ("arbitrum", "base", "optimism", "ethereum", "solana", "sui", "hyperevm")
SOAK_BOTS = (
    "sui_mev_bot", "keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot",
    "pga_gas_optimizer", "sol_jito_bot", "stablecoin_depeg_bot", "hypercore_evm_arb", "meme_jito_bot",
)
_TRACKS = ("evm", "solana", "sui", "hyperevm")
_RUST_GROUPS = ("speed_stack", "solana_amm", "multichain_amm")
_FL = {
    "FL01": "FL01_MULTI_DEX_ATOMIC_ARB",
    "FL02": "FL02_ATOMIC_FLASH_LIQUIDATION_AND_PRELIQ",
    "FL03": "FL03_ONE_TX_COLLATERAL_ROTATION_AND_DELEVERAGE",
    "FL04": "FL04_ONE_TX_DELTA_NEUTRAL_YIELD_LOOP_AND_UNWIND",
    "FL05": "FL05_HYPEREVM_COREWRITER_DEPEG_AND_BASIS",
}
_EVM_NETWORKS = ("arbitrum", "base", "optimism", "ethereum")

# Which verification results back each stage-1 system's five engineering checks.
_SYSTEMS = {
    "ZC01_EVM_ATOMIC_FLASH_MEV": {
        "tracks": ("evm", "hyperevm"), "rust": ("multichain_amm",), "families": ("EVM", "HYPEREVM"),
        "patterns": ("FL01",), "nextgen": ("evm_revm_gate_verified",), "launch_lock": True,
        "mev_bot": True, "bots": (), "ofa": False, "fleet": False, "networks": _EVM_NETWORKS + ("hyperevm",),
    },
    "ZC02_SOLANA_ATOMIC_JITO_BAM_KAMINO": {
        "tracks": ("solana",), "rust": ("solana_amm", "speed_stack"), "families": ("SOLANA",),
        "patterns": ("FL01",), "nextgen": ("solana_alt_under_mtu",), "launch_lock": False,
        "mev_bot": False, "bots": ("sol_jito_bot", "meme_jito_bot"), "ofa": False, "fleet": False,
        "networks": ("solana",),
    },
    "ZC03_SUI_ATOMIC_PTB_ENGINE": {
        "tracks": ("sui",), "rust": ("multichain_amm",), "families": ("SUI",),
        "patterns": ("FL01",), "nextgen": ("sui_gas_pool_verified",), "launch_lock": False,
        "mev_bot": False, "bots": ("sui_mev_bot",), "ofa": False, "fleet": False, "networks": ("sui",),
    },
    "ZC04_HYPEREVM_LIQUIDATION_AND_COREWRITER": {
        "tracks": ("hyperevm",), "rust": ("multichain_amm",), "families": ("HYPEREVM",),
        "patterns": ("FL02", "FL05"), "nextgen": ("hyperliquid_nonce_pool_verified",), "launch_lock": True,
        "mev_bot": True, "bots": ("hypercore_evm_arb",), "ofa": False, "fleet": False, "networks": ("hyperevm",),
    },
    "ZC05_CLEAN_OFA_INTENT_SOLVER": {
        "tracks": (), "rust": ("multichain_amm", "speed_stack"), "families": ("EVM",),
        "patterns": (), "nextgen": ("evm_revm_gate_verified",), "launch_lock": False,
        "mev_bot": False, "bots": (), "ofa": True, "fleet": False, "networks": _EVM_NETWORKS,
        "extra_owner_steps": ("REGISTER_WITH_SOLVER_VENUES",),
    },
    "ZC06_DEFI_FLASH_LIQUIDATION_KEEPERS": {
        "tracks": ("evm", "hyperevm"), "rust": ("multichain_amm",), "families": ("EVM", "HYPEREVM"),
        "patterns": ("FL02",), "nextgen": ("evm_revm_gate_verified",), "launch_lock": True,
        "mev_bot": True, "bots": ("keepers_evm", "evm_hidden_edges_bot"), "ofa": False, "fleet": False,
        "networks": _EVM_NETWORKS + ("hyperevm",),
    },
    "ZC07_ZERO_CAP_STANDALONE_BOT_FLEET": {
        "tracks": _TRACKS, "rust": _RUST_GROUPS, "families": ("EVM", "SOLANA", "SUI", "HYPEREVM"),
        "patterns": tuple(_FL), "nextgen": ("all_primitives_verified",), "launch_lock": False,
        "mev_bot": False, "bots": SOAK_BOTS, "ofa": False, "fleet": True, "networks": PUBLIC_NETWORKS,
    },
}
_ACCOUNT_STEP_CODES = {
    "private_rpc_configured": "CONFIGURE_PRIVATE_RPC_ON_OWNER_HOST",
    "gas_wallet_configured": "CONFIGURE_ISOLATED_GAS_WALLET",
    "executor_address_configured": "DEPLOY_OR_VERIFY_EXECUTOR_ADDRESS",
    "fork_gas_runway": "RECORD_FORK_GAS_RUNWAY_EVIDENCE",
    "fork_atomic_simulation": "RECORD_FORK_ATOMIC_SIMULATION_EVIDENCE",
}
_OWNER_FINAL_STEPS = (
    "VERIFY_RUNNER_RPC_FROM_OWNER_HOST",
    "VERIFY_LAUNCH_PREREQUISITES",
    "FUND_AND_VERIFY_GAS_RESERVE",
    "OWNER_EXPLICIT_ARMING_APPROVAL",
)

_MEV_TEST_DIR = Path("mev_bot/test/unit")
_SOAK_SCRIPT = "deploy/soak_all_bots.mjs"
_ARB_ATH_PARITY_TEST = "deploy/test/remaining_evm_bots_accelerator.test.mjs"
_OFA_SOLVER_TEST = "deploy/test/w31_leader_tip_and_ofa_solver.test.mjs"
_EXECUTION_SOURCE = Path("apex/desk/execution.py")
_NODE_TIMEOUT_S = 900.0
_SOAK_TIMEOUT_S = 1800.0
_MAX_SOAK_JSON = 8 * 1024 * 1024
_DECIMAL_CONTEXT = Context(prec=48, rounding=ROUND_DOWN)
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_TAP_COUNT = re.compile(r"^# (tests|pass|fail|cancelled|skipped|todo) ([0-9]{1,9})\s*$", re.MULTILINE)
# Built from parts so this file never matches its own scan.
_INTAFACED_IMPORT = re.compile(r"^[ \t]*(?:from|import)[ \t]+" + "inta" + r"faced\b", re.MULTILINE)
_INTAFACED_HOST = re.compile(r"(?:https?|wss?)://(?:[A-Za-z0-9-]+\.)*" + "inta" + r"faced\.com\b", re.IGNORECASE)
_ENV_PASSTHROUGH = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
    "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE", "OS", "LANG", "LC_ALL",
)
_ARMING_KEYS = (
    "APEX_MEV_LIVE_ARMED", "APEX_DEPLOY_ARMED", "APEX_MULTICHAIN_LIVE_ARMED", "APEX_FELIX_LIVE_ARMED",
    "HIDDEN_EDGES_LIVE_ARMED", "EVM_MEV_LIVE_ARMED", "SOLANA_BOT_LIVE_ARMED", "SOL_JITO_LIVE_ARMED",
    "SUI_PTB_LIVE_ARMED", "SUI_MEV_LIVE_ARMED", "HYPEREVM_BOT_LIVE_ARMED",
)
# Viewer safety: no wallet address, Base58 key, URL or OS path may reach the receipt.
_UNSAFE_TEXT = (
    re.compile(r"0x[0-9a-fA-F]{40}"),
    re.compile(r"(?<![0-9A-Za-z])[1-9A-HJ-NP-Za-km-z]{32,44}(?![0-9A-Za-z])"),
    re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://"),
    re.compile(r"(?<![A-Za-z])[A-Za-z]:[\\/]|\\\\|(?:^|[\s\"'])/(?:home|Users|usr|etc|var|tmp|mnt|opt|root|srv)/"),
)
_SWITCH_LOCK = threading.Lock()

Runner = Callable[[Tuple[str, ...], Path, float], Tuple[Optional[int], str]]


# ------------------------------------------------------------------------------------------------ helpers
def _count(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


def _percent(passed: int, total: int) -> str:
    if total <= 0:
        return "0.00"
    with localcontext(_DECIMAL_CONTEXT):
        return format((100 * Decimal(passed) / total).quantize(Decimal("0.01")), "f")


def _get(mapping: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(mapping, Mapping):
            return None
        mapping = mapping.get(key)
    return mapping


def _canonical(body: Mapping[str, Any]) -> str:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _seal(body: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical(body).encode("ascii")).hexdigest()


def _strict_json(raw: str) -> Any:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result

    def constant(_value):
        raise ValueError("Non-finite JSON value")

    return json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)


def _unsafe_strings(value: Any, found: list) -> None:
    if isinstance(value, str):
        if any(pattern.search(value) for pattern in _UNSAFE_TEXT):
            found.append(value[:16])
    elif isinstance(value, Mapping):
        for key, item in value.items():
            _unsafe_strings(key, found)
            _unsafe_strings(item, found)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _unsafe_strings(item, found)


def is_viewer_safe(payload: Any, *, root: Optional[Path] = None) -> bool:
    """False when any key or value carries an address, Base58 key, URL or OS path."""
    found: list = []
    _unsafe_strings(payload, found)
    if found:
        return False
    if root is not None:
        text = json.dumps(payload, ensure_ascii=True)
        resolved = str(Path(root).resolve())
        return all(marker not in text for marker in (resolved, resolved.replace("\\", "\\\\"), Path(root).as_posix()))
    return True


@contextmanager
def _python_kernels(switch: str):
    """Route core_bridge to the Python twins for the duration (restores the caller's value)."""
    with _SWITCH_LOCK:
        previous = os.environ.get(switch)
        os.environ[switch] = "0"
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop(switch, None)
            else:
                os.environ[switch] = previous


# ------------------------------------------------------------------------------------------------ subprocesses
def _child_env() -> dict:
    """OS basics only: no RPC, key or token variable reaches a test process, and every arming key is 0."""
    env = {name: os.environ[name] for name in _ENV_PASSTHROUGH if name in os.environ}
    env.update(dict.fromkeys(_ARMING_KEYS, "0"))
    return env


def default_runner(argv: Tuple[str, ...], cwd: Path, timeout_s: float) -> Tuple[Optional[int], str]:
    """Run ``node`` with fixed in-repo arguments. Returns (exit code or None, stdout)."""
    node = shutil.which("node")
    if node is None:
        return None, ""
    try:
        proc = subprocess.run(
            [node, *argv], cwd=str(cwd), env=_child_env(), stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=timeout_s, check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None, ""
    return proc.returncode, proc.stdout or ""


def _tap_counts(stdout: str) -> dict:
    counts: dict = {}
    for key, value in _TAP_COUNT.findall(stdout or ""):
        counts[key] = int(value)          # the run summary is printed last and wins
    return counts


def _node_suite(run: Runner, argv: Tuple[str, ...], cwd: Path, enabled: bool) -> dict:
    if not enabled:
        return {"ok": False, "passed": 0, "failed": 0, "skipped": 0, "total": 0, "executed": False}
    code, stdout = run(argv, cwd, _NODE_TIMEOUT_S)
    counts = _tap_counts(stdout)
    total, passed, failed = counts.get("tests", 0), counts.get("pass", 0), counts.get("fail", 0)
    skipped = counts.get("skipped", 0) + counts.get("todo", 0)
    executed = code is not None and "tests" in counts
    ok = (executed and code == 0 and total > 0 and passed == total and failed == 0
          and counts.get("cancelled", 0) == 0 and skipped == 0)
    return {"ok": ok, "passed": passed, "failed": failed, "skipped": skipped, "total": total, "executed": executed}


def _mev_bot_tests(run: Runner, root: Path, enabled: bool) -> dict:
    files = tuple(sorted(path.relative_to(root / "mev_bot").as_posix()
                         for path in (root / _MEV_TEST_DIR).glob("*.test.mjs") if path.is_file()))
    if enabled and not files:
        return {"ok": False, "passed": 0, "failed": 0, "skipped": 0, "total": 0, "executed": False}
    return _node_suite(run, ("--test", "--test-reporter=tap", *files), root / "mev_bot", enabled)


def _soak(run: Runner, root: Path, enabled: bool, parity_suite: Mapping[str, Any]) -> Tuple[dict, dict]:
    suites = dict.fromkeys(SOAK_BOTS, False)
    result = {"ok": False, "bots_passed": 0, "bots_total": len(SOAK_BOTS), "tests_passed": 0,
              "tests_failed": 0, "tests_total": 0, "arb_ath_parity_verified": False, "executed": False,
              "arb_ath_parity_suite": dict(parity_suite)}
    if not enabled:
        return result, suites
    code, stdout = run((_SOAK_SCRIPT, "--run-tests", "--json"), root, _SOAK_TIMEOUT_S)
    try:
        report = _strict_json(stdout) if len(stdout) <= _MAX_SOAK_JSON else None
    except ValueError:
        report = None
    summary = _get(report, "summary")
    bots = _get(report, "bots")
    if not isinstance(summary, Mapping) or not isinstance(bots, list):
        return result, suites
    reported = set()
    for bot in bots:
        bot_id = _get(bot, "id")
        if bot_id in suites and bot_id not in reported:
            reported.add(bot_id)
            suites[bot_id] = (_get(bot, "ok") is True and _get(bot, "static", "ok") is True
                              and _get(bot, "tests", "ok") is True and _count(_get(bot, "tests", "fail")) == 0
                              and _count(_get(bot, "tests", "tests")) > 0)
    total, passed, failed = (_count(summary.get(key)) for key in ("tests_total", "tests_pass", "tests_fail"))
    executed = summary.get("tests_requested") is True
    ok = (executed and code == 0 and _get(report, "verdict") == "PASS" and _count(summary.get("bots")) == len(SOAK_BOTS)
          and len(bots) == len(SOAK_BOTS) and all(suites.values()) and total > 0 and passed == total and failed == 0)
    result.update({
        "ok": ok, "bots_passed": sum(suites.values()), "tests_passed": passed, "tests_failed": failed,
        "tests_total": total, "executed": executed,
        "arb_ath_parity_verified": ok and parity_suite.get("ok") is True,
    })
    return result, suites


# ------------------------------------------------------------------------------------------------ in-process suites
def _security_audit(root: Path) -> Tuple[dict, bool]:
    try:
        from apex import security_audit

        report = security_audit.run_audit(root)
        checks = report["checks"]
        passed = sum(1 for item in checks.values() if item.get("passed") is True)
        violations = len(report["findings"])
        result = {"ok": report.get("ok") is True and len(checks) == SECURITY_CHECKS_TOTAL
                  and passed == SECURITY_CHECKS_TOTAL and violations == 0,
                  "passed": passed, "total": len(checks), "violations": violations, "executed": True}
        return result, _get(checks, "viewer_isolation", "passed") is True
    except Exception:                    # any failure to run the audit is a failed audit
        return {"ok": False, "passed": 0, "total": SECURITY_CHECKS_TOTAL, "violations": 0, "executed": False}, False


def _rust_hot_path(harness: Mapping[str, Any]) -> Tuple[dict, dict]:
    groups = _get(harness, "rust", "groups") or {}
    group_ok = {}
    for name in _RUST_GROUPS:
        group = groups.get(name) if isinstance(groups, Mapping) else None
        group_ok[name] = (isinstance(group, Mapping) and _count(group.get("native_kernels")) > 0
                          and group.get("native_kernels") == group.get("expected_kernels")
                          and group.get("under_1ms") is True)

    def p99(name: str) -> str:
        value = _get(groups, name, "p99_us")
        return value if isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,12})?", value) else "NOT_MEASURED"

    active = _count(_get(harness, "rust", "native_kernels"))
    total = _count(_get(harness, "rust", "expected_kernels"))
    result = {
        "ok": active == total == RUST_KERNELS_TOTAL and all(group_ok.values()),
        "active_kernels": active, "total_kernels": total, "all_under_1ms": all(group_ok.values()),
        "solana_p99_us": p99("solana_amm"), "multichain_p99_us": p99("multichain_amm"),
        "speed_stack_p99_us": p99("speed_stack"),
    }
    return result, group_ok


def _launch_lock(harness: Mapping[str, Any]) -> dict:
    lock = _get(harness, "launch_lock") or {}
    digest = lock.get("expected_bytecode_sha256") if isinstance(lock, Mapping) else None
    checked = _count(_get(lock, "checked_files"))
    artifact = _get(lock, "artifact") == "VERIFIED"
    return {
        "ok": _get(lock, "status") == "VERIFIED" and checked == LAUNCH_LOCK_FILES
        and _get(lock, "expected_files") == LAUNCH_LOCK_FILES and artifact,
        "checked_files": checked, "expected_files": LAUNCH_LOCK_FILES, "artifact_verified": artifact,
        "bytecode_sha12": digest[:12] if isinstance(digest, str) and _SHA256_HEX.fullmatch(digest) else "NONE",
    }


def _flash_engine(now_ms: int) -> Tuple[dict, dict]:
    facts = {"patterns": frozenset(), "families": frozenset(), "illegitimate_edges_refused": False}
    result = {"ok": False, "patterns_verified": 0, "rust_python_parity": False, "drift_hard_blocked": False,
              "kamino_zero_bp_refused": False, "atomic_revert_gate_observed": False,
              "illegitimate_edges_refused": False, "internal_errors": 0, "deterministic_content_sha256": "NONE"}
    try:
        from apex import atomic_flash_loan_engine as engine
        from apex import core_bridge

        native = engine.build_snapshot(now_ms=now_ms)
        with _python_kernels(core_bridge.SWITCH):
            python = engine.build_snapshot(now_ms=now_ms)
        summary, decisions = native["summary"], native["decisions"]

        def refused(reason: str) -> bool:
            hits = [d for d in decisions if reason in d.get("reasons", ())]
            return bool(hits) and all(d.get("verdict") == "REFUSED" for d in hits)

        det = native["deterministic_content_sha256"]
        parity = (engine.verify_snapshot(native) and engine.verify_snapshot(python)
                  and hmac.compare_digest(det, python["deterministic_content_sha256"])
                  and native["rust_core"]["rust_kernel_count"] == RUST_KERNELS_TOTAL
                  and python["rust_core"]["rust_kernel_count"] == 0)
        patterns = frozenset(summary["patterns_executable"]) & frozenset(engine.PATTERN_IDS)
        gate = any(d.get("verdict") == "REVERT_NO_TRADE" and "ATOMIC_REVERT_GATE_FAILED" in d.get("reasons", ())
                   for d in decisions)
        edges = refused("RETAIL_SANDWICH_FORBIDDEN") and _count(summary["illegitimate_edge_refusals"]) > 0
        errors = _count(summary["internal_errors"])
        result.update({
            "patterns_verified": len(patterns), "rust_python_parity": parity,
            "drift_hard_blocked": refused("DRIFT_PROTOCOL_HARD_BLOCKED"),
            "kamino_zero_bp_refused": refused("KAMINO_ZERO_BP_UNVERIFIED"),
            "atomic_revert_gate_observed": gate, "illegitimate_edges_refused": edges,
            "internal_errors": errors,
            "deterministic_content_sha256": det if _SHA256_HEX.fullmatch(det) else "NONE",
        })
        result["ok"] = (len(patterns) == FLASH_PATTERNS_TOTAL and parity and gate and edges and errors == 0
                        and result["drift_hard_blocked"] and result["kamino_zero_bp_refused"])
        facts = {"patterns": patterns, "families": frozenset(summary["chain_families_executable"]),
                 "illegitimate_edges_refused": edges}
    except Exception:                    # a crash in the engine is a failed check, never a pass
        pass
    return result, facts


def _nextgen(now_ms: int) -> Tuple[dict, bool, str]:
    result = {"ok": False, "all_primitives_verified": False, "solana_alt_under_mtu": False,
              "sui_gas_pool_verified": False, "evm_revm_gate_verified": False,
              "hyperliquid_nonce_pool_verified": False, "hard_lines_enforced": False, "three_plane_isolated": False}
    try:
        from apex import nextgen_zero_cap_infra_kit as kit

        snap = kit.build_nextgen_zero_cap_infra_snapshot(now_ms=now_ms)
        prims = snap["primitives"]
        sol, bench = prims["solana_alt_and_multipath"], prims["solana_alt_and_multipath"]["alt_packing_benchmark"]
        sui, evm = prims["sui_gas_coin_pool_and_equivocation_guard"], prims["evm_multibuilder_and_revm_gate"]
        hyper = prims["hyperliquid_nonce_pool_and_v10_l2_scorer"]
        size, ceiling = bench["v0_tx_bytes"], bench["mtu_ceiling_bytes"]
        hard = snap["hard_lines_enforced"]
        result.update({
            "all_primitives_verified": kit.verify_nextgen_infra_snapshot(snap) and snap["all_primitives_verified"] is True
            and len(prims) == 4 and all(p.get("verified") is True for p in prims.values()),
            "solana_alt_under_mtu": sol["verified"] is True and bench["accepted"] is True and bench["fits_mtu"] is True
            and type(size) is int and type(ceiling) is int and 0 < size <= ceiling == 1232
            and sol["mtu_overflow_rejection_verified"] is True,
            "sui_gas_pool_verified": sui["verified"] is True and sui["disjoint_lease_1"]["reserved"] is True
            and sui["disjoint_lease_2"]["reserved"] is True and sui["equivocation_conflict_blocked"]["reserved"] is False
            and sui["equivocation_conflict_blocked"]["fail_closed"] is True,
            "evm_revm_gate_verified": evm["verified"] is True and evm["revm_gate_pass_example"]["allow_broadcast"] is True
            and evm["revm_gate_revert_block_example"]["allow_broadcast"] is False
            and evm["revm_gate_revert_block_example"]["fail_closed"] is True,
            "hyperliquid_nonce_pool_verified": hyper["verified"] is True
            and hyper["nonce_pool_status"]["priority_never_blocked_invariant"] is True
            and set(hyper["priority_exits_allocated"]) == {"reduce_only", "halt", "flatten"}
            and all(v is True for v in hyper["priority_exits_allocated"].values()),
            "hard_lines_enforced": isinstance(hard, Mapping) and len(hard) >= 5 and all(v is True for v in hard.values()),
            "three_plane_isolated": snap["three_plane_isolated"] is True,
        })
        result["ok"] = all(value is True for key, value in result.items() if key != "ok")
        seal = snap["snapshot_sha256"]
        return result, result["three_plane_isolated"], seal if _SHA256_HEX.fullmatch(seal) else "NONE"
    except Exception:                    # fail closed
        return result, False, "NONE"


def _builder_fee_disabled(root: Path) -> bool:
    try:
        tree = ast.parse((root / _EXECUTION_SOURCE).read_text(encoding="utf-8"))
        for node in tree.body:
            if (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "CCXT_QUIET"):
                value = ast.literal_eval(node.value)
                return isinstance(value, dict) and value.get("builderFee") is False
    except (OSError, SyntaxError, ValueError, RecursionError, UnicodeDecodeError):
        return False
    return False


def _three_plane(root: Path, viewer_isolation: bool, nextgen_isolated: bool) -> dict:
    imports = hosts = scanned = 0
    for base in ("apex", "scripts"):
        directory = root / base
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("*.py")):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return {"ok": False, "apex_unified_isolated_from_intafaced": False, "no_customer_order_reads": False,
                        "apex_pays_no_builder_fee": False, "intafaced_package_imports": imports,
                        "intafaced_network_endpoints": hosts, "python_files_scanned": scanned}
            scanned += 1
            imports += _INTAFACED_IMPORT.search(text) is not None
            hosts += _INTAFACED_HOST.search(text) is not None
    fee = _builder_fee_disabled(root)
    isolated = fee and imports == 0 and viewer_isolation and nextgen_isolated and scanned > 0
    no_reads = imports == 0 and hosts == 0 and scanned > 0
    return {"ok": isolated and no_reads, "apex_unified_isolated_from_intafaced": isolated,
            "no_customer_order_reads": no_reads, "apex_pays_no_builder_fee": fee,
            "intafaced_package_imports": imports, "intafaced_network_endpoints": hosts,
            "python_files_scanned": scanned}


def _public_rpc(harness: Mapping[str, Any], probed: bool) -> dict:
    raw = _get(harness, "public_rpc") or {}
    networks = {name: (raw.get(name) if isinstance(raw.get(name), str) else "MISSING") for name in PUBLIC_NETWORKS}
    passed = sum(status == "PASS" for status in networks.values())
    return {"ok": probed and passed == len(PUBLIC_NETWORKS), "passed_count": passed,
            "total_count": len(PUBLIC_NETWORKS), "networks": networks, "executed": probed}


# ------------------------------------------------------------------------------------------------ attestations
def _attestation(system_id: str, now_ms: int, disarmed: bool, harness: Mapping[str, Any], checks: Mapping[str, Any],
                 rust_groups: Mapping[str, bool], flash_facts: Mapping[str, Any], bot_suites: Mapping[str, bool]) -> dict:
    spec = _SYSTEMS[system_id]
    tracks = _get(harness, "chains") or {}
    track_engineering = all(
        _get(tracks, name, "engineering_readiness_pct") == "100.00" and not _get(tracks, name, "engineering_blockers")
        for name in spec["tracks"]
    )
    nextgen = checks["nextgen_zero_cap_infra"]
    flash = checks["atomic_flash_loan_engine"]
    fast = all(rust_groups.get(group) is True for group in spec["rust"])
    atomic = (flash["ok"] is True and track_engineering
              and set(spec["families"]) <= flash_facts["families"]
              and {_FL[p] for p in spec["patterns"]} <= flash_facts["patterns"]
              and all(nextgen.get(key) is True for key in spec["nextgen"])
              and (checks["mev_launch_lock"]["ok"] is True or not spec["launch_lock"]))
    hard_lines = (checks["security_audit"]["ok"] is True and checks["three_plane_operational_isolation"]["ok"] is True
                  and nextgen["hard_lines_enforced"] is True and flash["drift_hard_blocked"] is True
                  and flash["kamino_zero_bp_refused"] is True and flash_facts["illegitimate_edges_refused"] is True)
    soak = checks["standalone_bot_soak"]
    dry_run = (disarmed
               and (checks["mev_bot_tests"]["ok"] is True or not spec["mev_bot"])
               and all(bot_suites.get(bot) is True for bot in spec["bots"])
               and (checks["ofa_intent_solver_tests"]["ok"] is True or not spec["ofa"])
               and (soak["ok"] is True and soak["arb_ath_parity_verified"] is True or not spec["fleet"]))
    rpc = checks["public_rpc_probes"]
    read_path = rpc["executed"] is True and all(rpc["networks"].get(n) == "PASS" for n in spec["networks"])
    values = dict(zip(ENGINEERING_CHECKS, (fast, atomic, hard_lines, dry_run, read_path)))
    passed = sum(values.values())

    steps: list = []
    for track in spec["tracks"]:
        for blocker in _get(tracks, track, "account_connection_blockers") or ():
            code = _ACCOUNT_STEP_CODES.get(blocker)
            if code is not None and code not in steps:
                steps.append(code)
    steps.extend(spec.get("extra_owner_steps", ()))
    steps.extend(_OWNER_FINAL_STEPS)

    attestation = {
        "provenance": PROVENANCE,
        "observed_at_ms": now_ms,
        "disarmed": disarmed,
        **values,
        "runner_rpc_verified": False,
        "launch_prerequisites_verified": False,
        "gas_reserve_verified": False,
        "engineering_checks_passed": passed,
        "engineering_checks_total": len(ENGINEERING_CHECKS),
        "engineering_readiness_pct": _percent(passed, len(ENGINEERING_CHECKS)),
        "owner_account_steps_remaining": steps,
        # Same value under the field name zero_collateral_golive_readiness reads today.
        "dry_run_passed": dry_run,
    }
    if spec["fleet"]:
        attestation |= {
            "arb_ath_parity_bots": soak["bots_passed"] if soak["arb_ath_parity_verified"] else 0,
            "soak_tests_total": soak["tests_total"],
            "soak_tests_passed": soak["tests_passed"],
        }
    return attestation


# ------------------------------------------------------------------------------------------------ public API
def build_pre_account_receipt(
    *,
    root: Path | str = ROOT,
    now_ms: Optional[int] = None,
    environ: Optional[Mapping[str, str]] = None,
    probe_public_rpcs: bool = False,
    run_subprocesses: bool = False,
    rpc_transport: Optional[Callable[..., Any]] = None,
    runner: Optional[Runner] = None,
) -> dict:
    """Run every verification suite and return the sealed, viewer-safe receipt."""
    from apex import zero_cap_4chain_deployment_harness as harness_module

    root = Path(root).resolve()
    clock_ms = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    if type(clock_ms) is not int or not 0 < clock_ms < 2**63:
        raise ValueError("now_ms must be a positive int of UTC epoch milliseconds")
    run = default_runner if runner is None else runner
    probed, spawn = bool(probe_public_rpcs), bool(run_subprocesses)

    # The native benchmarks run first, before anything else competes for the CPU.
    harness = harness_module.run_4chain_preflight_snapshot(
        root=root, environ=os.environ if environ is None else environ,
        probe_public_rpcs=probed, rpc_transport=rpc_transport,
    )
    rust, rust_groups = _rust_hot_path(harness)
    flash, flash_facts = _flash_engine(clock_ms)
    nextgen, nextgen_isolated, nextgen_seal = _nextgen(clock_ms)
    security, viewer_isolation = _security_audit(root)
    mev_tests = _mev_bot_tests(run, root, spawn)
    parity = _node_suite(run, ("--test", "--test-reporter=tap", _ARB_ATH_PARITY_TEST), root, spawn)
    soak, bot_suites = _soak(run, root, spawn, parity)
    ofa = _node_suite(run, ("--test", "--test-reporter=tap", _OFA_SOLVER_TEST), root, spawn)

    checks = {
        "security_audit": security,
        "rust_hot_path": rust,
        "mev_launch_lock": _launch_lock(harness),
        "mev_bot_tests": mev_tests,
        "standalone_bot_soak": soak,
        "atomic_flash_loan_engine": flash,
        "nextgen_zero_cap_infra": nextgen,
        "public_rpc_probes": _public_rpc(harness, probed),
        "three_plane_operational_isolation": _three_plane(root, viewer_isolation, nextgen_isolated),
        "ofa_intent_solver_tests": ofa,
    }
    disarmed = all(_get(harness, "chains", track, "checks", "disarmed") is True for track in _TRACKS)
    attestations = {
        system_id: _attestation(system_id, clock_ms, disarmed, harness, checks, rust_groups, flash_facts, bot_suites)
        for system_id in STAGE_1_SYSTEM_IDS
    }
    passed = sum(a["engineering_checks_passed"] for a in attestations.values())
    total = sum(a["engineering_checks_total"] for a in attestations.values())
    failed_suites = [name for name in CHECK_NAMES if checks[name]["ok"] is not True]
    all_passed = not failed_suites and passed == total and total > 0
    steps: list = []
    for attestation in attestations.values():
        steps.extend(step for step in attestation["owner_account_steps_remaining"] if step not in steps)

    body = {
        "schema": SCHEMA,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "viewer_safe": True,
        "provenance": PROVENANCE,
        "disarmed": disarmed,
        "now_ms": clock_ms,
        "observed_at_ms": clock_ms,
        "run_flags": {"probe_public_rpcs": probed, "run_subprocesses": spawn},
        "checks": checks,
        "stage_1_attestations": attestations,
        "summary": {
            "all_engineering_checks_passed": all_passed,
            "engineering_readiness_pct": _percent(passed, total),
            "engineering_checks_passed": passed,
            "engineering_checks_total": total,
            "verification_suites_passed": len(CHECK_NAMES) - len(failed_suites),
            "verification_suites_total": len(CHECK_NAMES),
            "failed_suites": failed_suites,
            "stage_1_systems_100pct_pre_account": sum(
                a["engineering_readiness_pct"] == "100.00" for a in attestations.values()),
            "stage_1_systems_total": len(STAGE_1_SYSTEM_IDS),
            "only_real_account_connection_remaining": all_passed and disarmed and bool(steps),
            "owner_account_steps_remaining": steps,
        },
        "source_seals": {
            "zero_cap_4chain_preflight": harness["snapshot_sha256"],
            "atomic_flash_loan_engine_deterministic": flash["deterministic_content_sha256"],
            "nextgen_zero_cap_infra_kit": nextgen_seal,
        },
    }
    if not is_viewer_safe(body, root=root):
        raise ValueError("RECEIPT_NOT_VIEWER_SAFE")
    return body | {"snapshot_sha256": _seal(body)}


def verify_receipt(receipt: Any) -> bool:
    """True when the seal matches and the receipt claims no owner-only verification (authorises nothing)."""
    try:
        if (not isinstance(receipt, Mapping) or receipt.get("schema") != SCHEMA
                or receipt.get("paper_shadow_only") is not True or receipt.get("live_order_capable") is not False
                or receipt.get("execution_mode") != EXECUTION_MODE or receipt.get("provenance") != PROVENANCE):
            return False
        attestations = receipt.get("stage_1_attestations")
        if not isinstance(attestations, Mapping) or set(attestations) != set(STAGE_1_SYSTEM_IDS):
            return False
        if any(not isinstance(a, Mapping) or any(a.get(field) is not False for field in OWNER_ONLY_FIELDS)
               for a in attestations.values()):
            return False
        claimed = receipt.get("snapshot_sha256")
        if not isinstance(claimed, str) or not _SHA256_HEX.fullmatch(claimed):
            return False
        body = {key: value for key, value in receipt.items() if key != "snapshot_sha256"}
        return hmac.compare_digest(claimed, _seal(body))
    except (TypeError, ValueError, RecursionError):
        return False


def write_receipt(root: Path | str, receipt: Mapping[str, Any]) -> Path:
    """Atomically write the verified receipt to state/pre_account_verification_receipt.json only."""
    from apex.fsutil import write_durable

    base = Path(root).resolve()
    path = base / RECEIPT_PATH
    state = path.parent
    if not verify_receipt(receipt) or state != base / "state":
        raise ValueError("Receipt or destination rejected")
    if state.exists() and (state.is_symlink() or state.resolve() != state or not state.is_dir()):
        raise ValueError("Receipt destination rejected")
    if path.exists() and (path.is_symlink() or not path.is_file()):
        raise ValueError("Receipt destination rejected")
    write_durable(path, dict(receipt), indent=2, backup=False)
    return path


__all__: Sequence[str] = (
    "PAPER_SHADOW_ONLY", "LIVE_ORDER_CAPABLE", "EXECUTION_MODE", "SCHEMA", "PROVENANCE", "RECEIPT_PATH",
    "STAGE_1_SYSTEM_IDS", "ENGINEERING_CHECKS", "OWNER_ONLY_FIELDS", "CHECK_NAMES",
    "build_pre_account_receipt", "verify_receipt", "write_receipt", "is_viewer_safe", "default_runner",
)
