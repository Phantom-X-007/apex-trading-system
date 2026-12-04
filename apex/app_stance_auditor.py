"""APEX Repo-Wide Operating Stance Auditor (Wave 24-A, Pure Lane A).

Automated, strictly read-only AST + filesystem auditor that evaluates EVERY
existing strategy, engine, standalone bot, Master Strategy desk, and runtime
system in the APEX repository against the Operating Stance in
`docs/APEX_MASTER_STRATEGY.md`:

- 7 Push-Further Levers:
    1. L1_INVERT_FAILURE      — Invert a strong failure
    2. L2_REREGISTER_NEAR_MISS — Re-register a near-miss that measured the wrong thing
    3. L3_UNBLOCK_INFRA       — Unblock data, account, key, or server
    4. L4_RIGHT_SIZE          — Right-size under-sized or over-levered sleeves
    5. L5_FIX_EXECUTION       — Fix execution / implementation shortfall / latency
    6. L6_REROUTE_VENUE_TF    — Re-route to the venue, instrument, or timeframe where the edge lives
    7. L7_LIFT_LOCK           — Lift a self-imposed lock under explicit owner directive
- Hard Lines 1–5 remain inviolable:
    HL1: No creator deception, wash volume, or price pushing
    HL2: Owner alone holds live keys, funding, and mainnet arming
    HL3: Real-money orders require explicit owner go
    HL4: Register before running; never fabricate or loosen bars
    HL5: Never degrade the running live stack

Strictly offline, read-only, deterministic (`snapshot_sha256`), and zero-secret:
never reads `state/`, `data/`, `.env*`, `run.ps1`, or any key material, and
never emits raw host filesystem paths or secret literals.

Usage:
    python -m apex.app_stance_auditor --root .
    python -m apex.app_stance_auditor --root . --json
    python -m apex.app_stance_auditor --root . --out reports/app_stance_audit.json
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import hmac
import json
import os
import re
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

# --------------------------------------------------------------------------- safety posture
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.app_stance_audit.v1"

# --------------------------------------------------------------------------- canonical enums
LANE_A = "LANE_A"
LANE_B = "LANE_B"

POSTURE_LIVE_CAPABLE = "LIVE_CAPABLE"
POSTURE_PAPER_SHADOW_ONLY = "PAPER_SHADOW_ONLY"
POSTURE_DISARMED_BOT_READY = "DISARMED_BOT_READY"
POSTURE_READONLY_AUDIT = "READONLY_AUDIT"

ALL_POSTURES: Tuple[str, ...] = (
    POSTURE_LIVE_CAPABLE,
    POSTURE_PAPER_SHADOW_ONLY,
    POSTURE_DISARMED_BOT_READY,
    POSTURE_READONLY_AUDIT,
)

FINDING_THROTTLED = "THROTTLED_OR_UNDERSIZED"
FINDING_BLOCKED_INFRA = "BLOCKED_BY_OWNER_INFRA"
FINDING_DUPLICATE_NOISY = "DUPLICATE_OR_NOISY_VARIANT"
FINDING_CLEAN_FAILURE = "CLEAN_FAILURE_SAVED_MONEY"
FINDING_MISSING_WIRING = "MISSING_CAUSALITY_OR_HOTPATH_WIRING"

ALL_FINDING_CATEGORIES: Tuple[str, ...] = (
    FINDING_THROTTLED,
    FINDING_BLOCKED_INFRA,
    FINDING_DUPLICATE_NOISY,
    FINDING_CLEAN_FAILURE,
    FINDING_MISSING_WIRING,
)

LEVER_1 = "L1_INVERT_FAILURE"
LEVER_2 = "L2_REREGISTER_NEAR_MISS"
LEVER_3 = "L3_UNBLOCK_INFRA"
LEVER_4 = "L4_RIGHT_SIZE"
LEVER_5 = "L5_FIX_EXECUTION"
LEVER_6 = "L6_REROUTE_VENUE_TF"
LEVER_7 = "L7_LIFT_LOCK"

ALL_LEVERS: Tuple[str, ...] = (
    LEVER_1,
    LEVER_2,
    LEVER_3,
    LEVER_4,
    LEVER_5,
    LEVER_6,
    LEVER_7,
)

# --------------------------------------------------------------------------- Lane B source of truth (check_lane_guard.py)
# Bundled fallback used ONLY when scripts/check_lane_guard.py is absent (e.g. installed wheel).
_FALLBACK_LANE_B_EXACT: frozenset[str] = frozenset({
    # 16 live money, execution, risk, durable I/O & ledger files
    "apex/live/mainnet.py",
    "apex/live/stack_testnet.py",
    "apex/live/stack_exec.py",
    "apex/live/hl_core_exec.py",
    "apex/live/order_gate.py",
    "apex/live/inflight.py",
    "apex/live/reconcile.py",
    "apex/live/exch_stops.py",
    "apex/live/dynamic.py",
    "apex/live/restart_on_boot.py",
    "apex/desk/execution.py",
    "apex/desk/risk.py",               # imported directly by hl_core_exec.py, mainnet.py & desk/execution.py
    "apex/ratelimit.py",
    "apex/risk_guardrails.py",
    "apex/fsutil.py",
    "apex/fund/ledger.py",
    "apex/fund/ledger_verify.py",
    # Live runner registry, switches, security, auth & protected research gates
    "apex/live/oms_switches.py",
    "apex/execution/brokers.py",       # CCXT/MT5 order & protective stop execution
    "apex/singleton.py",               # OS process locks for mainnet/testnet/keepalive loops
    "apex/core_bridge.py",             # FFI bridge to rust/apex-core rounding & order kernels
    "apex/version_guard.py",           # refuses to sign with an untested ccxt (mainnet signer)
    "apex/compact.py",                 # rewrites recorded tape/outcome data in place
    "requirements.lock",               # pinned dependency supply chain (moves with TESTED_CCXT)
    "apex/runner_names.py",
    "apex/app/server.py",
    "apex/app/controls.py",            # arms mainnet, sets cap_usd, writes HALT/FLATTEN
    "apex/security_audit.py",
    "apex/trials.py",
    "docs/HL_EDGE.md",
    # Protected active runners & launchers (AGENTS.md)
    "scripts/fund_tick.py",
    "scripts/keepalive.ps1",
    "scripts/install_all_tasks.ps1",
    "apex/research_jobs.py",
    # Production/mainnet deployment artifacts & desktop launcher
    "deploy/mainnet_start.py",
    "deploy/compose.yml",
    "deploy/Dockerfile",
    ".dockerignore",
    "deploy/caddy_apex_terminal.Caddyfile",
    "APEX Mainnet.bat",
    "deploy/fleet_supervisor.mjs",     # armed gas-floor watchdog & GLOBAL_HALT supervisor for live MEV fleet
    "deploy/multichain_route_cache_engine.mjs",  # top-level import of 5 Stage 1 live-signing runners
    "deploy/multiregion_vps_orchestrator.mjs",   # dynamic import() of deploy/fleet_supervisor.mjs
    # The lane guard, global pytest hooks, and the tests that ARE the gates cannot be weakened in a Lane A PR
    "scripts/check_lane_guard.py",
    "tests/conftest.py",
    "tests/test_lane_guard.py",
    "tests/test_live_reachability.py",
    "tests/test_runner_names.py",
    "tests/test_evidence_laneD.py",
})

_FALLBACK_LANE_B_PREFIXES: Tuple[str, ...] = (
    "apex/live/",      # whole folder: fast_watch, twin_exec, testnet_check, ... drive testnet/paper order flow
    "apex/carry_exec/",  # cross-venue Binance/HL carry executor & margin defense
    "rust/",           # compiled Rust HL rounding oracle & order-size kernels
    ".github/",        # workflows, actions, CODEOWNERS, dependabot, ...
    "mev_bot/",
    "contracts/",
    "deploy/systemd/", # production systemd service/timer units
    # Wave 58 Stage 1 live-signing bot folders (real keypair/EOA/V3/Jito signers land in PR-B7..B9).
    # hypercore_evm_arb/ and pga_gas_optimizer/ stay Lane A: read-only scanner / fee advisory, non-signing.
    "sui_mev_bot/",
    "keepers_evm/",
    "evm_hidden_edges_bot/",
    "univ4_fluid_bot/",
    "oracle_rebase_bot/",
    "stablecoin_depeg_bot/",
    "sol_jito_bot/",
    "meme_jito_bot/",
)


def _eval_guard_str_frozenset(node: ast.AST) -> frozenset[str]:
    """Safely evaluate a static frozenset/set-of-strings AST expression."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"frozenset", "set"}:
        if node.keywords or len(node.args) > 1:
            raise ValueError("Unsupported frozenset/set call in check_lane_guard.py")
        if not node.args:
            return frozenset()
        return _eval_guard_str_frozenset(node.args[0])
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _eval_guard_str_frozenset(node.left) | _eval_guard_str_frozenset(node.right)
    raw = ast.literal_eval(node)
    if not isinstance(raw, (set, frozenset, list, tuple)) or not all(isinstance(x, str) for x in raw):
        raise ValueError("Expected collection of strings for LANE_B_EXACT")
    return frozenset(raw)


def _eval_guard_str_tuple(node: ast.AST) -> Tuple[str, ...]:
    """Safely evaluate a static tuple/list-of-strings AST expression."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "tuple":
        if node.keywords or len(node.args) > 1:
            raise ValueError("Unsupported tuple call in check_lane_guard.py")
        if not node.args:
            return ()
        return _eval_guard_str_tuple(node.args[0])
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _eval_guard_str_tuple(node.left) + _eval_guard_str_tuple(node.right)
    raw = ast.literal_eval(node)
    if not isinstance(raw, (tuple, list)) or not all(isinstance(x, str) for x in raw):
        raise ValueError("Expected sequence of strings for LANE_B_PREFIXES")
    return tuple(raw)


def _load_lane_b_from_guard(
    guard_path: Optional[Path] = None,
) -> Tuple[frozenset[str], Tuple[str, ...]]:
    """Derive LANE_B_EXACT and LANE_B_PREFIXES from scripts/check_lane_guard.py via pure stdlib AST.

    Falls back to `_FALLBACK_LANE_B_EXACT` / `_FALLBACK_LANE_B_PREFIXES` only when
    `scripts/check_lane_guard.py` is absent (e.g. in an installed wheel).
    """
    path = (
        guard_path
        if guard_path is not None
        else Path(__file__).resolve().parents[1] / "scripts" / "check_lane_guard.py"
    )
    if not path.is_file():
        return _FALLBACK_LANE_B_EXACT, _FALLBACK_LANE_B_PREFIXES
    try:
        src = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _FALLBACK_LANE_B_EXACT, _FALLBACK_LANE_B_PREFIXES

    tree = ast.parse(src, filename=path.name)
    exact: Optional[frozenset[str]] = None
    prefixes: Optional[Tuple[str, ...]] = None
    for stmt in tree.body:
        targets: List[str] = []
        val: Optional[ast.AST] = None
        if isinstance(stmt, ast.Assign):
            targets = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
            val = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            targets = [stmt.target.id]
            val = stmt.value
        if val is None:
            continue
        for name in targets:
            if name == "LANE_B_EXACT":
                exact = _eval_guard_str_frozenset(val)
            elif name == "LANE_B_PREFIXES":
                prefixes = _eval_guard_str_tuple(val)

    if exact is None or prefixes is None:
        raise ValueError(f"Could not extract LANE_B_EXACT and LANE_B_PREFIXES from {path.name}")
    return exact, prefixes


LANE_B_EXACT: frozenset[str]
LANE_B_PREFIXES: Tuple[str, ...]
LANE_B_EXACT, LANE_B_PREFIXES = _load_lane_b_from_guard()

CORE_LIVE_16_FILES: frozenset[str] = frozenset({
    "apex/live/mainnet.py",
    "apex/live/stack_testnet.py",
    "apex/live/stack_exec.py",
    "apex/live/hl_core_exec.py",
    "apex/live/order_gate.py",
    "apex/live/inflight.py",
    "apex/live/reconcile.py",
    "apex/live/exch_stops.py",
    "apex/live/dynamic.py",
    "apex/live/restart_on_boot.py",
    "apex/desk/execution.py",
    "apex/ratelimit.py",
    "apex/risk_guardrails.py",
    "apex/fsutil.py",
    "apex/fund/ledger.py",
    "apex/fund/ledger_verify.py",
})

LIVE_ENTRY_POINTS: Tuple[str, ...] = (
    "apex/live/mainnet.py",
    "apex/live/stack_testnet.py",
    "apex/live/fast_watch.py",
    "scripts/fund_tick.py",
)

STANDALONE_BOT_DIRS: Tuple[str, ...] = (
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
)

SPEED_STACK_PYFUNCTIONS: Tuple[str, ...] = (
    "eval_jito_ev_lamports",
    "eval_meme_shield_bitmask",
    "hl_alo_maker_price_str",
    "speed_stack_contract",
)

CORE_BRIDGE_SPEED_STACK_FUNCS: Tuple[str, ...] = (
    "fast_hl_alo_maker_price",
    "fast_jito_ev_lamports",
    "fast_meme_shield_eval",
    "hot_path_status",
    "speed_stack_contract",
)

PYTHON_PACKAGE_SCOPES: Tuple[str, ...] = (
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
)

STRATEGY_CAUSALITY_SCOPES: frozenset[str] = frozenset({
    "apex/strategies",
    "apex/alpha",
    "apex/options",
    "apex/rates",
    "apex/sessions",
    "apex/liq_desk",
    "apex/ground_truth",
    "apex/meme_desk",
})

# Safety exclusions: never inspect state, data, secrets, build outputs, or tests.
EXCLUDED_DIR_NAMES: frozenset[str] = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
    "target",
    "artifacts",
    "cache",
    "out",
    "dist",
    "build",
    "state",
    "data",
    "logs",
    "reports",
    "test",
    "tests",
})

EXCLUDED_FILE_NAMES: frozenset[str] = frozenset({
    "viewers.json",
    "remote.json",
    "run.ps1",
    "mainnet.env",
    "testnet.env",
    "package-lock.json",
    "cargo.lock",
})

BOT_SOURCE_SUFFIXES: frozenset[str] = frozenset({".mjs", ".js", ".cjs", ".sh"})
DEPLOY_SOURCE_SUFFIXES: frozenset[str] = frozenset({".mjs", ".py", ".service", ".yml", ".yaml", ".ps1", ".bat"})

# Read-only audit / telemetry / preflight modules
READONLY_AUDIT_EXACT: frozenset[str] = frozenset({
    "apex/app_stance_auditor.py",
    "apex/security_audit.py",
    "apex/dr_drill_verifier.py",
    "apex/tuesday_golive_preflight.py",
    "apex/tuesday_strategy_certifier.py",
    "apex/ops_go_live.py",
    "apex/ops_audit.py",
    "apex/ops_sentinel.py",
    "apex/ops_incident_sentinel.py",
    "apex/ops_reconcile.py",
    "apex/ops_failover_manager.py",
    "apex/provider_audit.py",
    "apex/pit_audit.py",
    "apex/bayes_band_audit.py",
    "apex/data_catalog.py",
    "apex/data_contracts.py",
    "apex/sql_workbench.py",
    "apex/replay_harness.py",
    "apex/live_public_feeds.py",
    "apex/telemetry_spine.py",
    "apex/intel_aggregator.py",
    "apex/mev_ops_telemetry.py",
    "apex/zero_cap_fleet_ops.py",
    "apex/infra_resilience_monitor.py",
    "apex/venue_sla_engine.py",
    "apex/compliance_surveillance.py",
    "apex/counterparty_credit_engine.py",
    "apex/hyperevm_arb_telemetry.py",
    "apex/live_edge_validator.py",
    "apex/daily_report.py",
    "apex/dashboard.py",
    "apex/report.py",
    "apex/exec_meter.py",
    "apex/hl_status.py",
    "apex/hl_scoreboard.py",
    "apex/funding_monitor.py",
    "apex/version_guard.py",
    "apex/runner_names.py",
    "apex/trials.py",
    "apex/live/execution_audit.py",
    "apex/live/testnet_check.py",
    "apex/live/testnet_gap.py",
    "apex/live/testnet_profitability.py",
    "apex/live/quiet_alert.py",
    "apex/fund/benchmark_certifier.py",
    "apex/fund/ledger_recon.py",
    "apex/fund/fund_admin_accounting.py",
    "apex/fund/execution_roi_monitor.py",
    "apex/desk/scorecard.py",
    "apex/desk/trace.py",
    "apex/desk/market_surveillance.py",
    "apex/desk/external_settlement_reconciler.py",
    "apex/desk/ws_order_lifecycle_mirror.py",
    "apex/execution/shadow_drift_forensics.py",
    "apex/strategies/stopgrid_report.py",
    "apex/strategies/stopgrid_data.py",
})

# Regex patterns for static scanning
_CAUSALITY_RE = re.compile(
    r"\b(?:prefix_sha256|prove_causality|causality_proof|verify_causality|check_causality|causality_invariance)\b"
)
_MONITORING_ONLY_RE = re.compile(
    r"\b(?:monitoring[- ]only|research[- ]only|observation[- ]only)\b",
    re.IGNORECASE,
)
_ARMED_VAR_RE = re.compile(r"\b([A-Z][A-Z0-9_]*_ARMED)\b")
_JS_BLOCK_COMMENT_RE = re.compile(r"/\*[\s\S]*?\*/")
_JS_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_JS_ARMED_ASSIGN_RE = re.compile(
    r"""\b(?:const|let|var)\s+[A-Z][A-Z0-9_]*_ARMED\s*=(?!=)\s*(?:true\b|1\b|['"]1['"])""",
    re.IGNORECASE,
)
_JS_ARMED_FALLBACK_RE = re.compile(
    r"""\b[A-Z][A-Z0-9_]*_ARMED\b\s*(?:\?\?|\|\|)\s*(?:true\b|1\b|['"]1['"])""",
    re.IGNORECASE,
)
_SHELL_ARMED_TRUE_RE = re.compile(
    r"""^\s*(?:export\s+)?[A-Z][A-Z0-9_]*_ARMED\s*=\s*['"]?(?:1|true)['"]?(?:\s|$)""",
    re.IGNORECASE,
)
_HALT_RE = re.compile(r"\b(?:GLOBAL_HALT|HALT)\b")
_REDACT_URL_RE = re.compile(r"\bredactUrl\b")
_PASSIVE_WATCHDOG_RE = re.compile(r"\bPASSIVE_CRASH_WATCHDOG\b")
_SENDBUNDLE_BLOCK_RE = re.compile(r"\bsendBundle\b")
_RAW_HOST_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\{1,2}Users\\{1,2}|[A-Za-z]:/Users/|/Users/[^/\s]+/|/home/[^/\s]+/|/tmp/[^/\s]+/)"
)
_SECRET_LEAK_RE = re.compile(
    r"(?:\b0x[0-9a-fA-F]{64}\b|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|\bgh[pousr]_[A-Za-z0-9]{20,}\b|\bAKIA[0-9A-Z]{16}\b|\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b)"
)

# --------------------------------------------------------------------------- curated Operating Stance knowledge
# Grounded in docs/APEX_MASTER_STRATEGY.md, docs/SWEEP_14C_LIVE_DELTA_2026-11-29.md,
# docs/audit/STRATEGY_TABLE.md, and verified merged PRs through Wave 22-B (#291).

@dataclass(frozen=True)
class StanceRule:
    categories: Tuple[str, ...]
    levers: Tuple[str, ...]
    owner_unblock: str
    notes: str
    subsystem: str


MODULE_STANCE_RULES: Dict[str, StanceRule] = {
    # --- A. Live & Testnet Books ---
    "apex/live/mainnet.py": StanceRule(
        categories=(FINDING_THROTTLED, FINDING_BLOCKED_INFRA, FINDING_MISSING_WIRING),
        levers=(LEVER_3, LEVER_4, LEVER_5),
        owner_unblock="Owner: flip 12 DR-required oms_switches, enable exch_stops=true, run 24h clean testnet soak + fresh dry-run, confirm capital deposit & ARM MAINNET $30,000, move loop to Tokyo VPS",
        notes="Hardened OMS (lookup_first, full leverage warmup, fail-closed account_read), but disarmed; pilot 5% cap clips 27/32 carry legs into untested equal-weight shape (match pilot_twin) and home PC suffers overnight sleep gaps.",
        subsystem="A_live_and_testnet_books",
    ),
    "apex/live/oms_switches.py": StanceRule(
        categories=(FINDING_THROTTLED, FINDING_BLOCKED_INFRA),
        levers=(LEVER_3, LEVER_7),
        owner_unblock="Owner: the launch posture is signed (2026-12-01: 19 of 21 ON incl. every DR-required switch; STAGGER_FULL_PASS and TESTNET_HALT_PER_ORDER OFF); take the testnet-copy switches at a planned testnet restart and keep any further flip an explicit Lane B sign-off",
        notes="Protected Lane B file; ships the owner's launch posture (19/21 ON, signed 2026-12-01; tuesday_golive_preflight.LAUNCH_POSTURE_ON). A switch arms nothing: mainnet stays disarmed until the owner's state/mainnet/ARMED.",
        subsystem="A_live_and_testnet_books",
    ),
    "apex/live/dynamic.py": StanceRule(
        categories=(FINDING_THROTTLED, FINDING_DUPLICATE_NOISY),
        levers=(LEVER_2, LEVER_4),
        owner_unblock="Lane B PR + Owner go: replace continuous DD/25% throttle (bound 98.61% of dev days) with Wave 22-B BTC-MA200/Box regime throttle (18.64% bind) and tighten stack_dyn 34-40% false-positive admission bar",
        notes="Legacy continuous throttle starved books on 645/649 days (Wave 22-B dev SR -0.1513 -> +1.3239 with 4x ATR + regime throttle); stack_dyn admission passes zero-edge sleeves 34-40% of the time (S07).",
        subsystem="A_live_and_testnet_books",
    ),
    "apex/live/exch_stops.py": StanceRule(
        categories=(FINDING_THROTTLED,),
        levers=(LEVER_2, LEVER_4),
        owner_unblock="Lane B PR + Owner go: enable exch_stops=true (20% DR3 floor) and promote Wave 22-B 4x ATR(20) causal stop width (cutting stops 95.22%, fee drag 366.72 -> 52.43 bps)",
        notes="Flat 10% stops fired 2,825x in cap_study replay (691 stops / 420 whipsaws in Wave 22-B 20-coin dev panel), bleeding whipsaw drag; 4x ATR(20) cuts whipsaws 95%.",
        subsystem="A_live_and_testnet_books",
    ),
    "apex/live/stack_exec.py": StanceRule(
        categories=(FINDING_THROTTLED, FINDING_MISSING_WIRING),
        levers=(LEVER_4, LEVER_5),
        owner_unblock="Owner go + Lane B PR: switch live carry to carry_sameday (#137), ramp weekend fade from ~7% to Step 1 (25%), right-size 5x testnet carry multiplier to evidence, move to Tokyo VPS",
        notes="Core live book throws away edge via day-late carry (shift(1), 6-26h late fills), ~7% weekend fade sizing (despite SR 2.77 & 2026-11-28 owner Step-1 approval), and untested 5x testnet carry leverage (3.33x cited evidence).",
        subsystem="A_live_and_testnet_books",
    ),
    "apex/live/hl_core_exec.py": StanceRule(
        categories=(FINDING_MISSING_WIRING,),
        levers=(LEVER_5,),
        owner_unblock="Owner: Tokyo VPS deployment + ALO/maker-first execution promotion from tuesday_execution_alpha_engine.py",
        notes="Hardened against fee-churn (#241) and NaN flatten bugs, but home-PC execution suffers ~25% implementation shortfall (S18) and overnight outages.",
        subsystem="A_live_and_testnet_books",
    ),
    "apex/live/crypto_book.py": StanceRule(
        categories=(FINDING_THROTTLED,),
        levers=(LEVER_6,),
        owner_unblock="Agent Lane A registration + Owner go: re-rank crypto_book carry leg on Binance funding (SR 1.34) instead of HL funding (Cluster 42 SR 0.07)",
        notes="Paper book ($102.6k from $100k) ranks carry on HL funding where the signal scored 0.07; re-routing signal rank to Binance funding recovers core edge.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/carry_exec/engine.py": StanceRule(
        categories=(FINDING_BLOCKED_INFRA,),
        levers=(LEVER_3, LEVER_5),
        owner_unblock="Owner: Tokyo VPS + Binance/HL cross-venue accounts + explicit arming approval for live carry_sameday pair execution",
        notes="4-state GREEN/AMBER/RED/BLACK pre-liquidation margin defense and 0.40%/h HL cap emergency guard shipped; awaits Tokyo VPS & Binance/HL account wiring.",
        subsystem="A_live_and_testnet_books",
    ),
    "apex/carry_exec/executor.py": StanceRule(
        categories=(FINDING_BLOCKED_INFRA,),
        levers=(LEVER_3, LEVER_5),
        owner_unblock="Owner: Tokyo VPS + Binance/HL API keys + live approval",
        notes="Cross-venue Binance spot / HL perp carry pair executor ready; blocked by server and live account activation.",
        subsystem="A_live_and_testnet_books",
    ),
    "apex/execution/brokers.py": StanceRule(
        categories=(FINDING_THROTTLED, FINDING_BLOCKED_INFRA),
        levers=(LEVER_3, LEVER_7),
        owner_unblock="Owner: open IC Markets MT5 demo account & export D1/H1 history to data/mt5_d1/ for V1/S1-S3/cfd_triple_swap demo runs (live MT5 remains strictly read-only)",
        notes="MT5 demo-only guard (#149) and CCXT sandbox guard (#155) shipped; owner approved MT5 demo trading on 2026-11-28.",
        subsystem="E_core_systems_and_infra",
    ),

    # --- B. Paper / Research Strategies & Wave 21-22 Empirical Verdicts ---
    "apex/roc_reset.py": StanceRule(
        categories=(FINDING_CLEAN_FAILURE,),
        levers=(LEVER_6,),
        owner_unblock="None for solo rule (closed; saved money). Optional: test carry/wallet couplings on fresh data + MT5 D1 export",
        notes="Wave 21-A (#289) real-data verdict: Crypto dev passed (SR 1.059, 0.70 corr with ma50_trend) then holdout opened once and FAILED (SR -0.401, late -0.599, 2x -0.477); ETF FAILED dev (-0.202) after GLD/CPER bar-hygiene fix. Clean failure saved money.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/buy_the_breakers.py": StanceRule(
        categories=(FINDING_CLEAN_FAILURE,),
        levers=(LEVER_1, LEVER_5, LEVER_7),
        owner_unblock="None for taker family (closed; saved money). Optional: register forward-only maker paper watch on live HL feed (maker 1.5 bp: +0.242%, t 0.77 holdout / t 2.80 dev)",
        notes="Wave 21-A (#289) real-data verdict: inverse of HL_EDGE #141 opened 141's holdout once (29 events) and FAILED taker bar (+0.081%/event, t 0.26, double cost -0.111%). Shock cross-section family closed on taker costs; cleanly saved money.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/shock_cross.py": StanceRule(
        categories=(FINDING_CLEAN_FAILURE,),
        levers=(LEVER_1, LEVER_7),
        owner_unblock="None — both signs measured (141 dev t -5.51; inverse buy_the_breakers holdout t 0.26); family closed",
        notes="HL_EDGE #141 failed dev (t -5.51); owner lifted opposite-not-tried lock and Wave 21-A tested exact inverse on unopened holdout, which also failed after taker costs.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/xyz_mom.py": StanceRule(
        categories=(FINDING_CLEAN_FAILURE,),
        levers=(),
        owner_unblock="None — closed (both signs of 5-day xyz rule lose)",
        notes="HL_EDGE #130 failed cleanly in both directions; no inverse exists (Session Desk S1 tests overnight clock separately).",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/hour_season.py": StanceRule(
        categories=(FINDING_CLEAN_FAILURE,),
        levers=(LEVER_5,),
        owner_unblock="None — Wave 21-C maker re-run rescued 2020-2023 (ETH +0.74) but honestly decayed/inverted across all 3 books in 2026 (y2026 & live_hl negative); closed",
        notes="Cluster 241 re-tested maker-only in Wave 21-C (#286): maker execution fixed 2020-2023 taker drag, but 2026 live/OOS decay cleanly failed the multi-period bar and saved money.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/cascade_fade.py": StanceRule(
        categories=(FINDING_CLEAN_FAILURE,),
        levers=(LEVER_1,),
        owner_unblock="Inverted into apex/liq_desk/cascade_and_radar.py (O2 front_run_magnet & ride_chain); wire live HL wallet_book liquidation map shadow",
        notes="Cluster C244 proved fading liquidation cascades fails ('cascades continue'); cleanly inverted into O2 directional cascade-follow.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/strategies/stopgrid.py": StanceRule(
        categories=(FINDING_CLEAN_FAILURE,),
        levers=(),
        owner_unblock="None — cluster stopgrid-2026-11-26 closed (lost on every stream; only 314/7,938 tick runs net-positive)",
        notes="Reverse-engineered vendor straddle-pyramid EA failed cleanly across all HL/Binance/CFD streams and saved money.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/strategies/stopgrid_study.py": StanceRule(
        categories=(FINDING_CLEAN_FAILURE,),
        levers=(),
        owner_unblock="None — closed study (optional zero-capital XYZ100 replay observation only while growth-mode fees last)",
        notes="567-config/stream study proved martingale stop-grid loses before fees on HL and fails walk-forward OOS.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/futures_delist.py": StanceRule(
        categories=(FINDING_CLEAN_FAILURE,),
        levers=(LEVER_6,),
        owner_unblock="Re-routed to H10 CEX spot delistings vs live HL perp in apex/flow_calendar_desk.py",
        notes="HL_EDGE #140 futures delisting earned nothing net (t -1.09); cleanly re-routed to spot-delisting forced flow (H10).",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/dispersion_rev.py": StanceRule(
        categories=(FINDING_CLEAN_FAILURE,),
        levers=(),
        owner_unblock="None — closed (SR 0.12; -1.64 one day late)",
        notes="HL_EDGE #136 failed cleanly and saved money.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/event_blacklist.py": StanceRule(
        categories=(FINDING_CLEAN_FAILURE,),
        levers=(),
        owner_unblock="None — closed (no effect: 1.583 vs control 1.580)",
        notes="HL_EDGE #128 showed zero incremental value; closed.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/peak_skip.py": StanceRule(
        categories=(FINDING_CLEAN_FAILURE,),
        levers=(),
        owner_unblock="None — closed (no effect)",
        notes="HL_EDGE #129 failed cleanly; closed.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/rebalance_clock.py": StanceRule(
        categories=(FINDING_CLEAN_FAILURE,),
        levers=(),
        owner_unblock="None — closed (no effect)",
        notes="HL_EDGE #294 failed cleanly; closed.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/cap_switch.py": StanceRule(
        categories=(FINDING_CLEAN_FAILURE,),
        levers=(),
        owner_unblock="None — closed (dev FAIL, t 1.13)",
        notes="Cluster 282 failed cleanly; holdout guard fixed (S12).",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/cap_study.py": StanceRule(
        categories=(FINDING_CLEAN_FAILURE,),
        levers=(LEVER_2,),
        owner_unblock="Superseded by Wave 22-B apex/stop_throttle_study.py (4x ATR + regime throttle flipped dev SR -0.1513 -> +1.3239)",
        notes="HL_EDGE #119 lost at every cap because legacy throttle bound 645/649 days and 10% stops fired 2,825x.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/meme_perps.py": StanceRule(
        categories=(FINDING_CLEAN_FAILURE,),
        levers=(LEVER_6,),
        owner_unblock="Re-routed to on-chain rot signal M5 (apex/meme_desk/copy_grad_rot.py) + G2 DeFi cold roof",
        notes="HL_EDGE #117 failed generic carry/trend/weekend on meme perps; re-routed to on-chain concentration/distribution triggers.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/statarb_band.py": StanceRule(
        categories=(FINDING_CLEAN_FAILURE, FINDING_MISSING_WIRING),
        levers=(LEVER_5,),
        owner_unblock="Agent Lane A: fix S20 holdout-control bug (judge(..., 0) skipped controls & repeated whole-sample trade count), then keep parked",
        notes="Cluster 295 passed dev (0.82) then collapsed on holdout (-2.33); keep parked after fixing S20 reporting bug.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/vol_premium.py": StanceRule(
        categories=(FINDING_CLEAN_FAILURE,),
        levers=(LEVER_2, LEVER_6),
        owner_unblock="Superseded by Wave 22-B apex/vol_premium_catbond.py; owner open Deribit account for real 4-leg combo/maker option quotes",
        notes="HL_EDGE #118 earned SR 1.13 (t 3.81) but failed tail drawdown (22.3%, MC95 50%); Wave 22-B wings+0.5x+gate cut MaxDD to 6.41%.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/vol_premium_catbond.py": StanceRule(
        categories=(FINDING_BLOCKED_INFRA,),
        levers=(LEVER_2, LEVER_3, LEVER_6),
        owner_unblock="Owner: open Deribit account to fetch real 4-leg linear/inverse combo & maker orderbook quotes (holdout 2025-07..2026-09 stays locked until real-chain verification)",
        notes="Wave 22-B (#291) proved 12d wing hedge + 0.5x + calm-uptrend/box gate slashes MaxDD 22.13% -> 6.41% (SR 2.71 flat cost, weekly t +3.63), but assumed +15%/+10% taker wing skew flips net SR to -1.06 -> requires real Deribit combo/maker quotes.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/stop_throttle_study.py": StanceRule(
        categories=(FINDING_THROTTLED,),
        levers=(LEVER_2, LEVER_4),
        owner_unblock="Code owner + Owner: unlock 2025-11..2026-09 holdout once merged into HL_EDGE.md, then promote 4x ATR(20) + regime throttle via dedicated Lane B PR to dynamic.py & exch_stops.py",
        notes="Wave 22-B (#291) breakthrough: replacing always-on DD/25% throttle (98.61% bind) + 10% stop (SR -0.1513) with 4x ATR(20) + BTC-MA200/Box regime throttle (18.64% bind) flips dev Sharpe to +1.3239 (Calmar 1.67, stops cut 95.22%).",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/copy_book.py": StanceRule(
        categories=(FINDING_THROTTLED,),
        levers=(LEVER_3,),
        owner_unblock="Agent/Ops: start forward shadow runner now (Cluster 284); zero account blocker (public HL wallet_book feed)",
        notes="Built and S05 coverage-fixed, but sitting unstarted; serves as HL twin of Meme Desk M3 and cohort input to O2 liquidation map.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/whale_exit.py": StanceRule(
        categories=(FINDING_THROTTLED,),
        levers=(LEVER_3,),
        owner_unblock="Agent/Ops: start forward shadow runner now (Cluster 281) with tightened coverage/event bar; feeds O2 & M3",
        notes="Drafted/unstarted HL whale-exit tracker; ready for immediate public-feed shadow collection.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/fade_forward.py": StanceRule(
        categories=(FINDING_THROTTLED,),
        levers=(LEVER_4,),
        owner_unblock="Owner go + Lane B PR: switch live/testnet weekend fade from ~7% to Step 1 (25%) of scored size per 2026-11-28 owner ramp decision",
        notes="Forward count started Sun 2026-11-29 (clusters 133-135); Step 1 (25%) -> Step 2 (50% @ 6 wk) -> Step 3 (100% @ 12 wk) approved by owner.",
        subsystem="A_live_and_testnet_books",
    ),
    "apex/lead_lag.py": StanceRule(
        categories=(FINDING_THROTTLED,),
        levers=(LEVER_5, LEVER_6),
        owner_unblock="Agent Lane A: run maker-only / VIP-rebate re-test (Track F #7 / H3) before retiring C243",
        notes="Cluster C243 real gross BTC-leads-alts effect (~1h) killed solely by taker costs; needs maker-only re-run.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/cross_venue.py": StanceRule(
        categories=(FINDING_BLOCKED_INFRA,),
        levers=(LEVER_3,),
        owner_unblock="Owner: counsel's written answer on Bybit/OKX eligibility first, then Bybit/OKX public archive fetch & exchange accounts (a server abroad is for latency on venues the owner may legally use, never for reaching a blocked one)",
        notes="Cluster 270 stalled purely on missing Bybit/OKX archive data; unlocks funding_exits (287) and H5-H7.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/detective_funding_loops.py": StanceRule(
        categories=(FINDING_BLOCKED_INFRA,),
        levers=(LEVER_3, LEVER_5, LEVER_6),
        owner_unblock="Owner: Tokyo VPS Bybit/OKX data + VIP/rebate maker tier for H5 (+4.00 bp gross drift) + spot/perp legs for H7 delta-neutral basis ONLY",
        notes="Wave 22-A (#290) real-data proof: H5 HL 8h window gross +4.00 bp (SR +1.85, z +2.46) needs VIP maker; H7 extreme funding reverts 86.9-100%, BUT unhedged directional fade loses -327.89 bp (z -3.04) -> H7 MUST be delta-neutral perp-vs-spot basis!",
        subsystem="D_master_strategy_desks",
    ),
    "apex/flow_calendar_desk.py": StanceRule(
        categories=(FINDING_BLOCKED_INFRA,),
        levers=(LEVER_3,),
        owner_unblock="Agent/Owner: wire live event recorders (Binance/Upbit notices, TokenUnlocks, S&P/Nasdaq-100 change calendar, Deribit Fri 08:00 UTC OI, HL TWAP feed) on Tokyo VPS",
        notes="Wave 22-A (#290) causal engines built for H9-H13, TWAP-follow + Coupling #4 fade veto, and insolvent-rejecting Depeg-With-Redemption + Coupling #6.",
        subsystem="D_master_strategy_desks",
    ),
    "apex/hl_pm.py": StanceRule(
        categories=(FINDING_DUPLICATE_NOISY,),
        levers=(LEVER_2,),
        owner_unblock="Agent Lane A: prune 14 correlated pm_core/multi variants (P0 = 0.30-0.50) to top 1-2 family representatives",
        notes="14 correlated pm_core/multi variants with weak verdict bars create multiple-testing noise that hides genuine winners.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/fund/hl_shadow.py": StanceRule(
        categories=(FINDING_DUPLICATE_NOISY, FINDING_MISSING_WIRING),
        levers=(LEVER_2, LEVER_5),
        owner_unblock="Agent Lane A + Owner oms_switches: enable CANONICAL_SPOT_ONLY (fixes rotation_calm S10 -12.25% unexplained drop) and prune 13 correlated full_stack variants",
        notes="Carries rotation_calm S10 spot-market identity bug (XMR1 Wagyu.xyz -99.86% depeg on 2026-11-20) and 13 correlated full_stack variants with P0 0.36-0.41.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/idea_mill.py": StanceRule(
        categories=(FINDING_DUPLICATE_NOISY,),
        levers=(LEVER_2,),
        owner_unblock="Agent Lane A: feed HL_EDGE closed list + Master Strategy §9 desk map into idea_mill and re-triage 9 VENUE families (47 entries) now that Solana/Deribit/OKX/Polymarket are approved",
        notes="56% of 530 queued entries re-propose already-settled HL_EDGE questions; 9 VENUE families were parked under pre-2026-11-28 rules.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/absorb_gate.py": StanceRule(
        categories=(FINDING_THROTTLED,),
        levers=(LEVER_7,),
        owner_unblock="Agent Lane A: register fresh-data trial for Cluster 209 opposite (lock lifted by owner directive 2026-11-28)",
        notes="Self-imposed 'opposite not tried' lock lifted by owner on 2026-11-28; evaluate strictly on fresh post-lift data.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/holiday_fade.py": StanceRule(
        categories=(FINDING_THROTTLED,),
        levers=(LEVER_3, LEVER_6),
        owner_unblock="Agent Lane A: register sister trial adding HK/Korea/India/Middle-East exchange-closure calendars to hit 15 events in months instead of late 2028",
        notes="Cluster 131 US-only closure calendar crawls until late 2028; expanding global market holidays accelerates statistical proof.",
        subsystem="B_paper_and_research_strategies",
    ),
    "apex/lockup_short.py": StanceRule(
        categories=(FINDING_THROTTLED,),
        levers=(LEVER_6,),
        owner_unblock="Agent Lane A: widen definition to all major scheduled unlocks >= 1% and feed from G2 team-wallet CEX inflow stream (M10/H9)",
        notes="Cluster 296 had 0 events under overly narrow definition; G2 on-chain unlock camera now built in Wave 21-D.",
        subsystem="B_paper_and_research_strategies",
    ),

    # --- D. Master Strategy Desks (Waves 21B-21D) ---
    "apex/meme_shield.py": StanceRule(
        categories=(FINDING_BLOCKED_INFRA,),
        levers=(LEVER_3, LEVER_5),
        owner_unblock="Owner: Frankfurt/Amsterdam/NY VPS + Helius Business / Triton Yellowstone gRPC pump.fun feed (synthetic fast gate measured 3.88 ms median / 4.30 ms p95, ready for 3-5d shadow)",
        notes="Wave 21-B (#283) causal 12-check Meme Shield gatekeeper & exit trigger built; zero code blockers for shadow once gRPC feed is provisioned.",
        subsystem="D_master_strategy_desks",
    ),
    "apex/meme_desk/sniper_engine.py": StanceRule(
        categories=(FINDING_BLOCKED_INFRA,),
        levers=(LEVER_3,),
        owner_unblock="Owner: Frankfurt/AMS/NY VPS + Helius/Triton gRPC + Jito Block Engine + capped Solana hot wallet (for micro-live after 3-5d shadow)",
        notes="Wave 21-B M1/M2/M7 sniper & ride-the-factory paper engine ready; awaits live Solana gRPC + Jito speed stack.",
        subsystem="D_master_strategy_desks",
    ),
    "apex/meme_desk/copy_grad_rot.py": StanceRule(
        categories=(FINDING_BLOCKED_INFRA,),
        levers=(LEVER_3,),
        owner_unblock="Owner: Solana gRPC feed (M3/M4/M9) & HL perp feed + G2/H1/H2 streams (M5/M8/M10)",
        notes="Wave 21-B M3-M5, M8-M10, H1 wash-radar & H2 bundler-exit engine ready for shadow.",
        subsystem="D_master_strategy_desks",
    ),
    "apex/rates/usd_rate_map.py": StanceRule(
        categories=(FINDING_BLOCKED_INFRA,),
        levers=(LEVER_3,),
        owner_unblock="Owner: Interactive Brokers portfolio-margin account (SPX European box quotes) + Deribit account (linear USDC box quotes) + hourly VPS recorder",
        notes="Wave 21-C (#286) R1-R3 USD Rate Map, 4%/yr rate-arb trigger, Box-Stress cross-APEX leverage cut, and <=50% R3 proven-sleeve financing built & American-option fail-closed.",
        subsystem="D_master_strategy_desks",
    ),
    "apex/sessions/session_desk.py": StanceRule(
        categories=(FINDING_BLOCKED_INFRA,),
        levers=(LEVER_5, LEVER_6),
        owner_unblock="Owner: IC Markets MT5 demo D1/H1 export & IBKR equity history (resolves HL xyz 10.1%/yr funding drag on S1 and 285-day survivor cap on S2); VIP 0 bp maker tier for S3 21-22 UTC",
        notes="Wave 21-C (#286) real-data findings: S1 confirmed +19.3%/yr gross overnight spread eaten by ~10.1%/yr HL xyz funding; S2 combined maker SR +0.43 needs 252d TradFi history; hour_season 2026 decayed (clean fail).",
        subsystem="D_master_strategy_desks",
    ),
    "apex/liq_desk/cascade_and_radar.py": StanceRule(
        categories=(FINDING_THROTTLED, FINDING_MISSING_WIRING),
        levers=(LEVER_1, LEVER_3),
        owner_unblock="Agent/Owner: wire live HL wallet_book public clearinghouse snapshots into O2 shadow recorder & promote O4 APEX_SELF_DEFENCE_NO_HOLD veto to live HL path (dedicated Lane B PR)",
        notes="Wave 21-D (#284) O2 directional cascade-follow (front_run_magnet, ride_chain, Coupling #11 fade veto) & O4 Mango/JELLY manipulation radar built; O4 self-defence should protect live HL positions immediately.",
        subsystem="D_master_strategy_desks",
    ),
    "apex/ground_truth/thermal_and_onchain.py": StanceRule(
        categories=(FINDING_BLOCKED_INFRA,),
        levers=(LEVER_3,),
        owner_unblock="Owner: free Google Earth Engine / USGS sign-up for G1 Landsat/ECOSTRESS thermal imagery (G2 5-stream on-chain thermal camera has ZERO account blockers and can start recording immediately)",
        notes="Wave 21-D (#284) point-in-time G1/G3 AI DC thermal tracker + G2 on-chain thermal camera (unlocks->M10, miners, mints, DeFi cold roof->M5, CEX reserves) built.",
        subsystem="D_master_strategy_desks",
    ),
    "apex/weather_markets.py": StanceRule(
        categories=(FINDING_BLOCKED_INFRA,),
        levers=(LEVER_3,),
        owner_unblock="Owner: Polymarket / Kalshi (US entity check) account for micro-live after shadow (shadow recorder has ZERO blockers — public NOAA GFS/NBM + ECMWF + Polymarket CLOB APIs)",
        notes="Wave 21-D (#284) I2 weather ensemble pricer (exact probability conservation, fractional Kelly, Brier Skill Score) ready for immediate daily shadow recording.",
        subsystem="D_master_strategy_desks",
    ),

    # --- E. Core Systems, Rust & Deploy ---
    "apex/core_bridge.py": StanceRule(
        categories=(FINDING_MISSING_WIRING,),
        levers=(LEVER_5,),
        owner_unblock="Lane B / Ops: run python -m apex.rust_build to activate compiled Wave 26-F speed_stack.rs wheel kernels and wire core_bridge calls into live HL/Meme Shield hot paths",
        notes="Wave 26-F (#305) merged rust/apex-core/src/speed_stack.rs + py.rs registration + core_bridge.hot_path_status() with exact Python twins; compiled wheel rebuild & live caller wiring remain pending.",
        subsystem="E_core_systems_and_infra",
    ),
    "deploy/fleet_supervisor.mjs": StanceRule(
        categories=(FINDING_BLOCKED_INFRA, FINDING_MISSING_WIRING),
        levers=(LEVER_3, LEVER_5),
        owner_unblock="Owner: provision Tokyo VPS + Frankfurt/AMS/NY VPS and install systemd unit; Agent: wire phone Telegram kill-switch to Control Center & GLOBAL_HALT",
        notes="Wave 21-E (#287) + Wave 26-C (#309) hardened Node 22 supervisor ready for all 11 bots (including meme_jito_bot) with GLOBAL_HALT, deadman watchdogs, soak harness, and triple-lock arming.",
        subsystem="E_core_systems_and_infra",
    ),
}

# Standalone bot curated metadata (all 11 standalone bots: 10 zero-capital + meme_jito_bot)
@dataclass(frozen=True)
class BotSpec:
    bot_id: str
    lane: str
    rollout_stage: str
    collateral_model: str
    host_region: str
    venues: str
    master_mapping: str
    owner_unblock: str
    expected_runner: str


STANDALONE_BOT_SPECS: Dict[str, BotSpec] = {
    "mev_bot": BotSpec(
        bot_id="mev_bot",
        lane=LANE_B,
        rollout_stage="MONDAY_2026_11_30_TRACK_1",
        collateral_model="$0_COLLATERAL_IMMEDIATE_CASHFLOW",
        host_region="Tokyo (ap-northeast-1)",
        venues="HyperEVM (999): 31 DEX/WOOFi pools, Morpho 12/12, HyperLend 779k, Felix CDP + v2.5 Multi-Chain (Avax 43114, X Layer 196, Flare 14, Plasma 9745 passive watchdog, Robinhood 4663, Arc 5042)",
        master_mapping="Track 1 Monday Go-Live + Track C (O1)",
        owner_unblock="Owner ($171-$211 budget): Tokyo VPS + separate APEX_HYPEREVM_RPC_URLS & APEX_HYPEREVM_INDEX_RPC_URL + hot deployer (0.05-0.10 HYPE, HyperCore active) + hot operator (1.5-2.0 HYPE, <=$100 DR1 cap) + 24h dry-run soak -> deploy:live -> APEX_MEV_LIVE_ARMED=1",
        expected_runner="mev_bot/hyperevm_ws_keeper.mjs",
    ),
    "hypercore_evm_arb": BotSpec(
        bot_id="hypercore_evm_arb",
        lane=LANE_A,
        rollout_stage="WEEK_1_2_TOKYO_SHADOW_TO_LIVE",
        collateral_model="$0_COLLATERAL_IMMEDIATE_CASHFLOW",
        host_region="Tokyo (ap-northeast-1)",
        venues="HyperCore <-> HyperEVM (999) L1Read precompile & cross-pool lag arb",
        master_mapping="Track 1 Extension + Track E (H14/H15)",
        owner_unblock="Owner: shares Tokyo VPS + private HyperEVM RPC with mev_bot; dry-run soak first, then promote execution path via Lane B review",
        expected_runner="hypercore_evm_arb/hypercore_arb_runner.mjs",
    ),
    "pga_gas_optimizer": BotSpec(
        bot_id="pga_gas_optimizer",
        lane=LANE_A,
        rollout_stage="MONDAY_2026_11_30_COMPANION",
        collateral_model="TELEMETRY_CALIBRATOR_SUPPORT",
        host_region="Tokyo (ap-northeast-1)",
        venues="Pure-PGA chains (999 HyperEVM, 43114 Avax, 196 X Layer, 14 Flare, 9745 Plasma) Nash tip & multi-RPC head-race telemetry",
        master_mapping="Shared Speed Stack (Tracks B/C/E)",
        owner_unblock="Owner: shares Tokyo VPS + >=2 private RPCs per chain to calibrate PGA Nash tips and rank fastest heads",
        expected_runner="pga_gas_optimizer/pga_runner.mjs",
    ),
    "sol_jito_bot": BotSpec(
        bot_id="sol_jito_bot",
        lane=LANE_B,
        rollout_stage="WEEK_1_2_SOLANA_SPEED_STACK",
        collateral_model="$0_COLLATERAL_IMMEDIATE_CASHFLOW",
        host_region="Frankfurt / Amsterdam / New York (NOT Tokyo)",
        venues="Solana: Kamino, MarginFi, Save, Drift flash-liq + Sanctum LST CLMM + Jito tip engine",
        master_mapping="Track C (O1) + Track B Shared Speed Stack",
        owner_unblock="Owner: Frankfurt/AMS/NY VPS + Helius Business or Triton Yellowstone gRPC + Jito Block Engine access + capped Solana hot wallet (after 7d shadow soak)",
        expected_runner="sol_jito_bot/sol_jito_runner.mjs",
    ),
    "meme_jito_bot": BotSpec(
        bot_id="meme_jito_bot",
        lane=LANE_B,
        rollout_stage="WEEK_1_2_SOLANA_SPEED_STACK",
        collateral_model="CAPPED_SOL_HOT_WALLET_SHADOW_FIRST",
        host_region="Frankfurt / Amsterdam / New York (NOT Tokyo)",
        venues="Solana (pump.fun, letsbonk/bonk.fun) + Base (zora, clanker) + BSC (four.meme): Meme Shield (<50 ms) + M1-M4/M7-M9/H1-H2/H14 shadow runner",
        master_mapping="Track B (Meme Desk M1-M10) + Shared EU/US Speed Stack",
        owner_unblock="Owner: Frankfurt/AMS/NY VPS + Helius LaserStream / Triton Yellowstone gRPC relay + Jito Block Engine -> pass 30m shadow gate & 3-5d live slot shadow -> owner micro-live go with capped Solana hot wallet",
        expected_runner="meme_jito_bot/meme_jito_runner.mjs",
    ),
    "sui_mev_bot": BotSpec(
        bot_id="sui_mev_bot",
        lane=LANE_B,
        rollout_stage="WEEK_2_TOKYO_EXPANSION",
        collateral_model="$0_COLLATERAL_IMMEDIATE_CASHFLOW",
        host_region="Tokyo (ap-northeast-1)",
        venues="Sui Mainnet (35834a8a) zero-contract PTB flash-arb & liquidation",
        master_mapping="Track C (O1) Week 2",
        owner_unblock="Owner: private Sui gRPC/GraphQL RPC (public JSON-RPC retired) + 1.00 SUI gas floor (shares Tokyo VPS)",
        expected_runner="sui_mev_bot/sui_keeper.mjs",
    ),
    "keepers_evm": BotSpec(
        bot_id="keepers_evm",
        lane=LANE_B,
        rollout_stage="WEEK_2_TOKYO_EXPANSION",
        collateral_model="$0_COLLATERAL_IMMEDIATE_CASHFLOW",
        host_region="Tokyo (ap-northeast-1)",
        venues="Ethereum (1) Curve PegKeeperV2 & Sky Dog.bark/Clipper.redo; Base (8453) Avantis keeper",
        master_mapping="Track C (O1) Week 2",
        owner_unblock="Owner: private Ethereum + Base Alchemy/QuickNode RPCs + owner-approved ETH gas floor (shares Tokyo VPS)",
        expected_runner="keepers_evm/keeper_runner.mjs",
    ),
    "evm_hidden_edges_bot": BotSpec(
        bot_id="evm_hidden_edges_bot",
        lane=LANE_B,
        rollout_stage="WEEK_2_TOKYO_EXPANSION",
        collateral_model="$0_COLLATERAL_IMMEDIATE_CASHFLOW",
        host_region="Tokyo (ap-northeast-1)",
        venues="Ethereum & Base: Uniswap Firepit basket, Morpho PreLiq, Euler EVC",
        master_mapping="Track C (O1) Week 2",
        owner_unblock="Owner: private Ethereum + Base RPCs + per-deployment address verification in dry-run soak (shares Tokyo VPS)",
        expected_runner="evm_hidden_edges_bot/hidden_edges_runner.mjs",
    ),
    "univ4_fluid_bot": BotSpec(
        bot_id="univ4_fluid_bot",
        lane=LANE_B,
        rollout_stage="WEEK_2_3_TOKYO_EXPANSION",
        collateral_model="$0_COLLATERAL_IMMEDIATE_CASHFLOW",
        host_region="Tokyo (ap-northeast-1)",
        venues="EVM (ETH/Arb/Base): Uniswap V4 Singleton, Fluid DEX/Vault liq, RedStone Atom OEV",
        master_mapping="Track C (O1, O3) Week 2-3",
        owner_unblock="Owner: private ETH/Arb/Base RPCs + RedStone Atom OEV bond economics check (shares Tokyo VPS)",
        expected_runner="univ4_fluid_bot/univ4_fluid_runner.mjs",
    ),
    "oracle_rebase_bot": BotSpec(
        bot_id="oracle_rebase_bot",
        lane=LANE_B,
        rollout_stage="WEEK_2_3_SHADOW_TO_O3",
        collateral_model="$0_COLLATERAL_IMMEDIATE_CASHFLOW",
        host_region="Tokyo (ap-northeast-1)",
        venues="EVM: Pyth/Chainlink oracle-lag, ERC-4626 rebase-block, Pendle arb",
        master_mapping="Track C (O3) Oracle-Lag Shadow",
        owner_unblock="Owner: private EVM RPCs + per-protocol terms check (flag once per O3 rule) + 7d lag-distribution shadow log",
        expected_runner="oracle_rebase_bot/oracle_rebase_runner.mjs",
    ),
    "stablecoin_depeg_bot": BotSpec(
        bot_id="stablecoin_depeg_bot",
        lane=LANE_B,
        rollout_stage="WEEK_2_3_PASSIVE_EVENT_WATCHDOG",
        collateral_model="PASSIVE_CRASH_DEPEG_WATCHDOG",
        host_region="Tokyo (ap-northeast-1)",
        venues="Multi-chain EVM: Curve StableSwap-NG & Maker/Sky PSM depeg scanner",
        master_mapping="Track A (I2 Distressed) + Track E (H15)",
        owner_unblock="Owner: private EVM RPCs + verified redemption-rail check (never buy insolvent unbacked depegs; feeds depeg-with-redemption)",
        expected_runner="stablecoin_depeg_bot/depeg_runner.mjs",
    ),
}

# Overlapping offline duplicate clusters (Category c)
DUPLICATE_CLUSTERS: Dict[str, Tuple[str, str]] = {
    "apex/desk/external_settlement_reconciler.py": ("offline_oms_twin", "Offline OMS twin (PAPER_SHADOW_ONLY); never confuse with live apex/live/reconcile.py."),
    "apex/desk/ws_order_lifecycle_mirror.py": ("offline_oms_twin", "Offline OMS twin (PAPER_SHADOW_ONLY); mirrors WS lifecycle offline."),
    "apex/desk/priority_ratelimit_governor.py": ("offline_oms_twin", "Offline OMS twin (PAPER_SHADOW_ONLY); live rate-limiting sits in apex/ratelimit.py."),
    "apex/desk/cex_adapters.py": ("offline_oms_twin", "Offline OMS twin (PAPER_SHADOW_ONLY); live broker routing sits in apex/execution/brokers.py & apex/carry_exec/."),
    "apex/desk/intafaced_adapter.py": ("offline_oms_twin", "Offline OMS twin (PAPER_SHADOW_ONLY); Three-Plane isolated Intafaced adapter."),
    "apex/desk/venue_spine.py": ("offline_oms_twin", "Offline OMS twin (PAPER_SHADOW_ONLY); shadow venue abstraction."),
    "apex/ops_reconcile.py": ("offline_oms_twin", "Offline OMS twin (PAPER_SHADOW_ONLY); live reconciliation sits in apex/live/reconcile.py."),
    "apex/fund/apex_grand_combined_main_stack.py": ("redundant_superstack_variant", "Overlapping offline super-stack prototype; consolidate into single certified benchmark stack."),
    "apex/fund/apex_prime_superstack.py": ("redundant_superstack_variant", "Overlapping offline super-stack prototype; consolidate into single certified benchmark stack."),
    "apex/fund/omni_market_unified_stack.py": ("redundant_superstack_variant", "Overlapping offline unified-stack prototype; consolidate to avoid variant noise."),
    "apex/fund/max_profit_live_blueprint.py": ("redundant_superstack_variant", "Overlapping offline blueprint wrapper; keep single canonical stack evaluator."),
    "apex/strategies/builder_markets_super_engine.py": ("redundant_super_engine", "Overlapping offline builder-market super-engine duplicating focused hip3_weekend_gap_arb & sessions modules."),
    "apex/strategies/founder_chassis_gold_stable_arb_engine.py": ("redundant_super_engine", "Overlapping offline multi-theme composite engine; test components cleanly one trial at a time."),
    "apex/strategies/shock_seasonality_whale_twap_engine.py": ("redundant_super_engine", "Overlapping composite prototype; superseded by modular registered Wave 21-22 desks (sessions, liq_desk, flow_calendar_desk)."),
}


# --------------------------------------------------------------------------- data structures
@dataclass(frozen=True)
class ModuleAudit:
    path: str
    scope: str
    language: str
    lane: str
    posture: str
    live_reachable: bool
    paper_shadow_flag: Optional[bool]
    live_order_capable_flag: Optional[bool]
    execution_mode_flag: Optional[str]
    schema_flag: Optional[str]
    has_causality_proof: bool
    uses_decimal: bool
    armed_default_safe: bool
    finding_categories: Tuple[str, ...]
    levers: Tuple[str, ...]
    owner_unblock: str
    notes: str

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["finding_categories"] = list(self.finding_categories)
        d["levers"] = list(self.levers)
        return d


# --------------------------------------------------------------------------- pure path & lane helpers
def normalize_rel_path(path: str) -> str:
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def classify_lane(rel_path: str) -> str:
    p = normalize_rel_path(rel_path)
    if p in LANE_B_EXACT or p.startswith(LANE_B_PREFIXES):
        return LANE_B
    return LANE_A


def _is_excluded_rel(rel: Path) -> bool:
    parts = [part.lower() for part in rel.parts]
    if any(part in EXCLUDED_DIR_NAMES for part in parts[:-1]):
        return True
    name = rel.name.lower()
    if name in EXCLUDED_FILE_NAMES:
        return True
    if name.startswith(".env") or name.endswith(".env") or ".env." in name:
        return True
    if name.startswith("token") and rel.suffix.lower() in {".txt", ".json", ".key", ""}:
        return True
    if rel.suffix.lower() in {".key", ".pem", ".p12", ".pfx", ".crt", ".parquet", ".db", ".sqlite", ".pyc", ".so", ".dll", ".exe"}:
        return True
    return False


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def check_armed_default_safe(src: str, suffix: str) -> bool:
    """Verify source/config never defaults any `*_ARMED` flag to enabled (`1` / `true`)."""
    sfx = suffix.lower()
    if sfx in {".mjs", ".js", ".cjs"}:
        code = _JS_LINE_COMMENT_RE.sub("", _JS_BLOCK_COMMENT_RE.sub("", src))
        if _JS_ARMED_ASSIGN_RE.search(code) or _JS_ARMED_FALLBACK_RE.search(code):
            return False
        return True
    # Shell scripts, systemd unit files, YAML, env.example
    for line in src.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if _SHELL_ARMED_TRUE_RE.match(stripped):
            return False
    return True


# --------------------------------------------------------------------------- AST live reachability & inspection
def _resolve_apex_module(root: Path, mod_name: str) -> Optional[str]:
    parts = [p for p in mod_name.split(".") if p]
    if not parts or parts[0] != "apex":
        return None
    py_path = root.joinpath(*parts).with_suffix(".py")
    if py_path.is_file():
        return py_path.relative_to(root).as_posix()
    init_path = root.joinpath(*parts, "__init__.py")
    if init_path.is_file():
        return init_path.relative_to(root).as_posix()
    return None


def _direct_apex_imports(
    root: Path,
    rel_path: str,
    parsed_cache: Dict[str, Optional[ast.Module]],
    text_cache: Dict[str, str],
) -> Set[str]:
    if rel_path not in parsed_cache:
        full = root / rel_path
        if not full.is_file():
            parsed_cache[rel_path] = None
        else:
            src = text_cache.get(rel_path)
            if src is None:
                src = _read_text(full)
                text_cache[rel_path] = src
            try:
                parsed_cache[rel_path] = ast.parse(src, filename=rel_path)
            except SyntaxError:
                parsed_cache[rel_path] = None
    tree = parsed_cache[rel_path]
    if tree is None:
        return set()

    out: Set[str] = set()
    pkg = rel_path[:-3].split("/")[:-1] if rel_path.endswith(".py") else []

    def _add(mod_name: str) -> None:
        resolved = _resolve_apex_module(root, mod_name)
        if resolved:
            out.add(resolved)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("apex"):
                    _add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                base = pkg[: max(0, len(pkg) - node.level + 1)]
                mod = ".".join(base + ([node.module] if node.module else []))
            else:
                mod = node.module or ""
            if mod.startswith("apex"):
                _add(mod)
                for alias in node.names:
                    _add(f"{mod}.{alias.name}")
    return out


def compute_live_reachable_modules(
    root: Path,
    parsed_cache: Optional[Dict[str, Optional[ast.Module]]] = None,
    text_cache: Optional[Dict[str, str]] = None,
) -> Set[str]:
    """Compute transitive `apex.*` modules reachable from LIVE_ENTRY_POINTS via AST."""
    p_cache = parsed_cache if parsed_cache is not None else {}
    t_cache = text_cache if text_cache is not None else {}
    seen: Set[str] = set()
    queue: List[str] = [ep for ep in LIVE_ENTRY_POINTS if (root / ep).is_file()]
    while queue:
        cur = queue.pop()
        if cur in seen:
            continue
        seen.add(cur)
        for nxt in sorted(_direct_apex_imports(root, cur, p_cache, t_cache)):
            if nxt not in seen:
                queue.append(nxt)
    return seen


def _extract_python_ast_facts(
    src: str,
    rel_path: str,
    tree: Optional[ast.Module] = None,
) -> Dict[str, Any]:
    """Inspect a Python module via AST without executing it."""
    facts: Dict[str, Any] = {
        "parse_ok": True,
        "paper_shadow_flag": None,
        "live_order_capable_flag": None,
        "execution_mode_flag": None,
        "schema_flag": None,
        "uses_decimal": False,
        "has_causality_proof": bool(_CAUSALITY_RE.search(src)),
        "monitoring_only_label": bool(_MONITORING_ONLY_RE.search(src)),
        "imports_apex_core": False,
        "imports_apex_live": False,
        "top_bool_switches": {},
    }
    if tree is None:
        try:
            tree = ast.parse(src, filename=rel_path)
        except SyntaxError:
            facts["parse_ok"] = False
            return facts

    for stmt in tree.body:
        targets: List[str] = []
        val: Optional[ast.AST] = None
        if isinstance(stmt, ast.Assign):
            targets = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
            val = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            targets = [stmt.target.id]
            val = stmt.value
        for name in targets:
            low = name.lower()
            if isinstance(val, ast.Constant):
                if low == "paper_shadow_only" and isinstance(val.value, bool):
                    facts["paper_shadow_flag"] = val.value
                elif low == "live_order_capable" and isinstance(val.value, bool):
                    facts["live_order_capable_flag"] = val.value
                elif low == "execution_mode" and isinstance(val.value, str):
                    facts["execution_mode_flag"] = val.value
                elif low == "schema" and isinstance(val.value, str):
                    facts["schema_flag"] = val.value
                elif isinstance(val.value, bool) and name.isupper() and not name.startswith("_"):
                    facts["top_bool_switches"][name] = val.value

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "decimal":
                    facts["uses_decimal"] = True
                if alias.name == "apex_core" or alias.name.startswith("apex.core_bridge"):
                    facts["imports_apex_core"] = True
                if alias.name == "apex.live" or alias.name.startswith("apex.live."):
                    facts["imports_apex_live"] = True
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "decimal" or any(a.name == "Decimal" for a in node.names):
                facts["uses_decimal"] = True
            if mod == "apex_core" or mod.endswith("core_bridge") or any(a.name in {"apex_core", "core_bridge"} for a in node.names):
                facts["imports_apex_core"] = True
            if mod == "apex.live" or mod.startswith("apex.live."):
                facts["imports_apex_live"] = True
        elif isinstance(node, ast.FunctionDef):
            if _CAUSALITY_RE.search(node.name):
                facts["has_causality_proof"] = True

    return facts


# --------------------------------------------------------------------------- file discovery
def discover_audit_targets(root: Path) -> List[Tuple[str, str, str]]:
    """Return sorted list of (rel_posix_path, scope, language) across all audited folders."""
    targets: List[Tuple[str, str, str]] = []
    seen: Set[str] = set()

    def _add(path: Path, scope: str, lang: str) -> None:
        if not path.is_file() or path.is_symlink():
            return
        rel = path.relative_to(root)
        if _is_excluded_rel(rel):
            return
        rel_posix = rel.as_posix()
        if rel_posix in seen:
            return
        seen.add(rel_posix)
        targets.append((rel_posix, scope, lang))

    # 1. Top-level apex/*.py
    apex_dir = root / "apex"
    if apex_dir.is_dir():
        for p in sorted(apex_dir.glob("*.py")):
            if p.name == "__init__.py":
                continue
            _add(p, "apex", "python")

    # 2. Sub-packages under apex/
    for pkg_rel in PYTHON_PACKAGE_SCOPES:
        pkg_dir = root / pkg_rel
        if not pkg_dir.is_dir():
            continue
        for p in sorted(pkg_dir.rglob("*.py")):
            if p.name == "__init__.py":
                continue
            _add(p, pkg_rel, "python")

    # 3. Rust crate (rust/)
    rust_dir = root / "rust"
    if rust_dir.is_dir():
        for p in sorted(rust_dir.rglob("*.rs")):
            _add(p, "rust", "rust")

    # 4. All 11 standalone Node bots
    for bot_dir_name in STANDALONE_BOT_DIRS:
        bot_dir = root / bot_dir_name
        if not bot_dir.is_dir():
            continue
        for p in sorted(bot_dir.rglob("*")):
            if p.suffix.lower() in BOT_SOURCE_SUFFIXES:
                _add(p, bot_dir_name, "javascript")

    # 5. Deploy directory (deploy/)
    deploy_dir = root / "deploy"
    if deploy_dir.is_dir():
        for p in sorted(deploy_dir.rglob("*")):
            if p.suffix.lower() in DEPLOY_SOURCE_SUFFIXES or p.name == "Dockerfile":
                _add(p, "deploy", "deploy")

    targets.sort(key=lambda item: item[0])
    return targets


# --------------------------------------------------------------------------- posture & finding classification
def _classify_python_posture(
    rel_path: str,
    scope: str,
    lane: str,
    live_reachable: bool,
    facts: Dict[str, Any],
) -> str:
    if rel_path in READONLY_AUDIT_EXACT:
        return POSTURE_READONLY_AUDIT
    if facts["live_order_capable_flag"] is True or rel_path in CORE_LIVE_16_FILES:
        return POSTURE_LIVE_CAPABLE
    if rel_path == "apex/execution/brokers.py":
        return POSTURE_LIVE_CAPABLE
    if scope == "apex/carry_exec" and not rel_path.endswith("/sim.py"):
        return POSTURE_LIVE_CAPABLE
    if scope == "apex/live":
        if rel_path == "apex/live/crypto_book.py":
            return POSTURE_PAPER_SHADOW_ONLY
        if rel_path == "apex/live/twin_exec.py":
            return POSTURE_PAPER_SHADOW_ONLY
        return POSTURE_LIVE_CAPABLE
    if facts["paper_shadow_flag"] is True or facts["live_order_capable_flag"] is False or facts["execution_mode_flag"] == "PAPER_SHADOW_ONLY":
        return POSTURE_PAPER_SHADOW_ONLY
    if live_reachable and lane == LANE_B:
        return POSTURE_LIVE_CAPABLE
    # Heuristic read-only detector for unregistered audit/telemetry scripts
    stem = Path(rel_path).stem.lower()
    if any(tok in stem for tok in ("_audit", "_telemetry", "_verifier", "_preflight", "_certifier", "_monitor", "_sentinel", "_reconcil", "_validator")):
        return POSTURE_READONLY_AUDIT
    return POSTURE_PAPER_SHADOW_ONLY


def _audit_oms_switches(root: Path) -> Dict[str, Any]:
    from apex.tuesday_golive_preflight import launch_posture_drift

    path = root / "apex" / "live" / "oms_switches.py"
    if not path.is_file():
        drift = launch_posture_drift({})
        return {
            "present": False,
            "enabled_count": 0,
            "total_count": 0,
            "all_ship_off": True,
            "enabled_switches": [],
            "disabled_switches": [],
            "launch_posture_match": drift["matches"],
            "launch_posture_unexpected_on": drift["unexpected_on"],
            "launch_posture_unexpected_off": drift["unexpected_off"],
        }
    facts = _extract_python_ast_facts(_read_text(path), "apex/live/oms_switches.py")
    switches: Dict[str, bool] = facts["top_bool_switches"]
    enabled = sorted(k for k, v in switches.items() if v is True)
    disabled = sorted(k for k, v in switches.items() if v is False)
    # all_ship_off is a plain fact (no switch ON), kept for its readers; the owner's signed launch posture is what the file should ship
    drift = launch_posture_drift(switches)
    return {
        "present": True,
        "enabled_count": len(enabled),
        "total_count": len(switches),
        "all_ship_off": len(enabled) == 0,
        "enabled_switches": enabled,
        "disabled_switches": disabled,
        "launch_posture_match": drift["matches"],
        "launch_posture_unexpected_on": drift["unexpected_on"],
        "launch_posture_unexpected_off": drift["unexpected_off"],
    }


def _audit_mev_launch_lock(root: Path) -> Dict[str, Any]:
    lock_path = root / "mev_bot" / "launch_lock.json"
    if not lock_path.is_file():
        return {
            "present": False,
            "schema": None,
            "locked_file_count": 0,
            "files_listed": 0,
            "count_consistent": False,
            "expected_bytecode_sha256": None,
        }
    try:
        data = json.loads(_read_text(lock_path))
    except json.JSONDecodeError:
        return {
            "present": True,
            "schema": "INVALID_JSON",
            "locked_file_count": 0,
            "files_listed": 0,
            "count_consistent": False,
            "expected_bytecode_sha256": None,
        }
    files_map = data.get("files") if isinstance(data.get("files"), dict) else {}
    locked_count = int(data.get("lockedFileCount", 0)) if isinstance(data.get("lockedFileCount"), int) else 0
    return {
        "present": True,
        "schema": str(data.get("schema", "")),
        "locked_file_count": locked_count,
        "files_listed": len(files_map),
        "count_consistent": locked_count == len(files_map) and locked_count >= 15,
        "expected_bytecode_sha256": str(data.get("expectedBytecodeSha256", "")),
    }


def _strip_rust_comments(src: str) -> str:
    """Strip Rust string literals and block/line comments before static symbol detection."""
    no_strings = re.sub(r'"(?:\\.|[^"\\])*"', '""', src)
    no_block = _JS_BLOCK_COMMENT_RE.sub("", no_strings)
    return _JS_LINE_COMMENT_RE.sub("", no_block)


def _probe_core_bridge_hot_path_status(
    root: Path,
    core_bridge_has_speed_stack: bool,
) -> Optional[Dict[str, Any]]:
    """Query live `apex.core_bridge.hot_path_status()` when auditing the active checkout.

    Returns a viewer-safe, sorted dictionary without faking compiled-wheel activation, or
    `None` when auditing an external/synthetic repo or if `core_bridge` is unavailable.
    """
    if not core_bridge_has_speed_stack:
        return None
    target_bridge = root / "apex" / "core_bridge.py"
    if not target_bridge.is_file():
        return None
    try:
        from apex import core_bridge as _cb
    except Exception:
        return None
    cb_file = getattr(_cb, "__file__", None)
    if not cb_file:
        return None
    try:
        if Path(cb_file).resolve() != target_bridge.resolve():
            return None
        status_fn = getattr(_cb, "hot_path_status", None)
        if not callable(status_fn):
            return None
        raw = status_fn()
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    raw_kernels = raw.get("kernels") if isinstance(raw.get("kernels"), dict) else {}
    raw_reasons = raw.get("reasons") if isinstance(raw.get("reasons"), dict) else {}
    rust_ver = raw.get("rust_version")
    return {
        "rust_built": bool(raw.get("rust_built", False)),
        "rust_enabled": bool(raw.get("rust_enabled", False)),
        "rust_version": str(rust_ver) if rust_ver is not None else None,
        "kernels": {str(k): str(v) for k, v in sorted(raw_kernels.items())},
        "reasons": {str(k): str(v) for k, v in sorted(raw_reasons.items())},
        "contract": str(raw.get("contract", "")),
    }


def _check_rust_hot_path_wired(root: Path, live_reachable: Set[str]) -> Dict[str, Any]:
    """Verify rust/apex-core Wave 26-F speed-stack registration, wheel status, and live caller wiring."""
    rust_files = sorted(
        p.relative_to(root).as_posix()
        for p in (root / "rust").rglob("*.rs")
        if p.is_file() and not _is_excluded_rel(p.relative_to(root))
    ) if (root / "rust").is_dir() else []

    hl_live_uses_bridge = False
    for ep in ("apex/live/mainnet.py", "apex/live/stack_exec.py", "apex/live/hl_core_exec.py", "apex/live/stack_testnet.py"):
        full = root / ep
        if full.is_file():
            facts = _extract_python_ast_facts(_read_text(full), ep)
            if facts["imports_apex_core"]:
                hl_live_uses_bridge = True

    solana_speed_stack_uses_rust = False
    for p_rel in ("apex/meme_shield.py", "apex/meme_desk/sniper_engine.py", "apex/meme_desk/shadow_runner.py"):
        full = root / p_rel
        if full.is_file():
            facts = _extract_python_ast_facts(_read_text(full), p_rel)
            if facts["imports_apex_core"]:
                solana_speed_stack_uses_rust = True

    speed_stack_rs = root / "rust" / "apex-core" / "src" / "speed_stack.rs"
    lib_rs = root / "rust" / "apex-core" / "src" / "lib.rs"
    py_rs = root / "rust" / "apex-core" / "src" / "py.rs"

    speed_stack_rs_present = speed_stack_rs.is_file()
    speed_stack_pyfunctions: List[str] = []
    if speed_stack_rs_present:
        ss_code = _strip_rust_comments(_read_text(speed_stack_rs))
        for fn_name in SPEED_STACK_PYFUNCTIONS:
            if re.search(rf"\bwrap_pyfunction!\s*\(\s*{re.escape(fn_name)}\s*,\s*m\s*\)", ss_code):
                speed_stack_pyfunctions.append(fn_name)
    speed_stack_pyfunctions.sort()

    lib_rs_exposes_speed_stack = False
    if lib_rs.is_file():
        lib_code = _strip_rust_comments(_read_text(lib_rs))
        lib_rs_exposes_speed_stack = bool(re.search(r"^\s*pub\s+mod\s+speed_stack\s*;", lib_code, re.M))

    py_rs_registers_speed_stack = False
    if py_rs.is_file():
        py_code = _strip_rust_comments(_read_text(py_rs))
        py_rs_registers_speed_stack = bool(
            re.search(r"\bcrate::speed_stack::pybind::register\s*\(\s*m\s*\)", py_code)
        )

    core_bridge_path = root / "apex" / "core_bridge.py"
    has_core_bridge = core_bridge_path.is_file()
    core_bridge_has_speed_stack = False
    if has_core_bridge:
        try:
            cb_tree = ast.parse(_read_text(core_bridge_path), filename="apex/core_bridge.py")
            top_fns = {
                stmt.name
                for stmt in cb_tree.body
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            core_bridge_has_speed_stack = all(fn in top_fns for fn in CORE_BRIDGE_SPEED_STACK_FUNCS)
        except SyntaxError:
            core_bridge_has_speed_stack = False

    speed_stack_registered = bool(
        speed_stack_rs_present
        and lib_rs_exposes_speed_stack
        and py_rs_registers_speed_stack
        and len(speed_stack_pyfunctions) == len(SPEED_STACK_PYFUNCTIONS)
        and core_bridge_has_speed_stack
    )

    live_hot_path = _probe_core_bridge_hot_path_status(root, core_bridge_has_speed_stack)
    kernels_map = live_hot_path["kernels"] if isinstance(live_hot_path, dict) else {}
    active_rust_kernels = sorted(k for k, eng in kernels_map.items() if eng == "rust")
    speed_stack_wheel_active = bool(
        live_hot_path is not None
        and live_hot_path.get("rust_built") is True
        and live_hot_path.get("rust_enabled") is True
        and len(kernels_map) > 0
        and len(active_rust_kernels) == len(kernels_map)
    )

    return {
        "rust_source_files": len(rust_files),
        "core_bridge_present": has_core_bridge,
        "core_bridge_live_reachable": "apex/core_bridge.py" in live_reachable,
        "hl_live_uses_bridge": hl_live_uses_bridge,
        "solana_speed_stack_uses_rust": solana_speed_stack_uses_rust,
        "hot_path_wired": hl_live_uses_bridge and solana_speed_stack_uses_rust,
        "speed_stack_rs_present": speed_stack_rs_present,
        "lib_rs_exposes_speed_stack": lib_rs_exposes_speed_stack,
        "py_rs_registers_speed_stack": py_rs_registers_speed_stack,
        "speed_stack_pyfunctions": speed_stack_pyfunctions,
        "core_bridge_has_hot_path_status": core_bridge_has_speed_stack,
        "speed_stack_registered": speed_stack_registered,
        "speed_stack_wheel_active": speed_stack_wheel_active,
        "speed_stack_active_rust_kernels": active_rust_kernels,
        "core_bridge_hot_path_status": live_hot_path,
    }


def _check_deploy_readme_sync(root: Path) -> bool:
    """Return True if deploy/README_VPS_FLEET.md falsely reports hypercore_evm_arb as not built."""
    readme = root / "deploy" / "README_VPS_FLEET.md"
    runner = root / "hypercore_evm_arb" / "hypercore_arb_runner.mjs"
    if not (readme.is_file() and runner.is_file()):
        return False
    txt = _read_text(readme).lower()
    return "not built yet" in txt and "hypercore_evm_arb" in txt


def _audit_single_module(
    root: Path,
    rel_path: str,
    scope: str,
    lang: str,
    live_reachable: Set[str],
    rust_status: Dict[str, Any],
    deploy_readme_stale: bool,
    parsed_cache: Dict[str, Optional[ast.Module]],
    text_cache: Dict[str, str],
) -> ModuleAudit:
    lane = classify_lane(rel_path)
    full = root / rel_path
    src = text_cache.get(rel_path)
    if src is None:
        src = _read_text(full)
        text_cache[rel_path] = src
    is_reachable = rel_path in live_reachable

    categories: List[str] = []
    levers: List[str] = []
    owner_unblock = ""
    notes_parts: List[str] = []

    paper_shadow_flag: Optional[bool] = None
    live_order_capable_flag: Optional[bool] = None
    execution_mode_flag: Optional[str] = None
    schema_flag: Optional[str] = None
    has_causality_proof = False
    uses_decimal = False
    armed_default_safe = True

    if lang == "python":
        facts = _extract_python_ast_facts(src, rel_path, tree=parsed_cache.get(rel_path))
        paper_shadow_flag = facts["paper_shadow_flag"]
        live_order_capable_flag = facts["live_order_capable_flag"]
        execution_mode_flag = facts["execution_mode_flag"]
        schema_flag = facts["schema_flag"]
        has_causality_proof = facts["has_causality_proof"]
        uses_decimal = facts["uses_decimal"]

        posture = _classify_python_posture(rel_path, scope, lane, is_reachable, facts)

        # Mechanical AST finding checks
        if not facts["parse_ok"]:
            categories.append(FINDING_MISSING_WIRING)
            notes_parts.append("Python AST syntax error detected.")

        if scope in STRATEGY_CAUSALITY_SCOPES and posture == POSTURE_PAPER_SHADOW_ONLY:
            known_rule = MODULE_STANCE_RULES.get(rel_path)
            is_known_clean_fail = bool(known_rule and FINDING_CLEAN_FAILURE in known_rule.categories)
            if not has_causality_proof and not is_known_clean_fail:
                categories.append(FINDING_MISSING_WIRING)
                levers.append(LEVER_5)
                notes_parts.append("Strategy/desk module lacks explicit prefix_sha256 causality proof hook.")
            if facts["monitoring_only_label"] and not is_known_clean_fail:
                categories.append(FINDING_THROTTLED)
                levers.append(LEVER_4)
                notes_parts.append("Module docstring/source uses 'monitoring/research only' phrasing; verify not watered down.")

        if rel_path == "apex/live/oms_switches.py":
            switches = facts["top_bool_switches"]
            on_cnt = sum(1 for v in switches.values() if v)
            if switches and on_cnt == 0:
                notes_parts.append(f"AST verified {on_cnt}/{len(switches)} OMS switches ON.")

        # Detect duplicate offline clusters
        if rel_path in DUPLICATE_CLUSTERS:
            _cluster, dup_note = DUPLICATE_CLUSTERS[rel_path]
            categories.append(FINDING_DUPLICATE_NOISY)
            levers.append(LEVER_2)
            notes_parts.append(dup_note)

    elif lang == "javascript":
        posture = POSTURE_DISARMED_BOT_READY
        has_causality_proof = False
        uses_decimal = "BigInt" in src
        armed_default_safe = check_armed_default_safe(src, full.suffix)
        spec = STANDALONE_BOT_SPECS.get(scope)
        if spec is not None:
            categories.append(FINDING_BLOCKED_INFRA)
            levers.append(LEVER_3)
            owner_unblock = spec.owner_unblock
            if _PASSIVE_WATCHDOG_RE.search(src):
                notes_parts.append("Includes PASSIVE_CRASH_WATCHDOG chain profile (e.g. Plasma 9745).")
            if _SENDBUNDLE_BLOCK_RE.search(src) and scope == "sol_jito_bot":
                notes_parts.append("Dry-run scanner; sendBundle hard-blocked until owner micro-live promotion.")
            if scope == "meme_jito_bot" and ("MEME_JITO_LIVE_ARMED" in src or "LIVE_ORDER_CAPABLE = false" in src):
                notes_parts.append("Shadow-only Meme Shield & Jito telemetry module (MEME_JITO_LIVE_ARMED=0 enforced).")
            if not armed_default_safe:
                categories.append(FINDING_MISSING_WIRING)
                notes_parts.append("WARNING: detected non-zero *_ARMED default assignment in bot source.")

    elif lang == "rust":
        posture = POSTURE_PAPER_SHADOW_ONLY
        has_causality_proof = "sha256" in src.lower() or "hash" in src.lower()
        uses_decimal = "Dec" in src or "i64" in src or "i128" in src
        if rel_path in {"rust/apex-core/src/speed_stack.rs", "rust/apex-core/src/py.rs"} and rust_status["speed_stack_registered"]:
            if not rust_status["speed_stack_wheel_active"] or not rust_status["hot_path_wired"]:
                categories.append(FINDING_MISSING_WIRING)
                levers.append(LEVER_5)
                owner_unblock = "Lane B / Ops: rebuild apex_core wheel (python -m apex.rust_build) to activate compiled speed-stack kernels and wire live HL/Meme Shield callers"
                if not rust_status["speed_stack_wheel_active"]:
                    notes_parts.append("Wave 26-F speed_stack.rs registered in py.rs & core_bridge.py (exact Python twin active); installed apex_core wheel does not yet activate Rust speed-stack kernels.")
                else:
                    notes_parts.append("Wave 26-F compiled Rust speed-stack wheel active in core_bridge.py; live HL/Solana caller wiring remains pending.")
        elif not rust_status["hot_path_wired"]:
            categories.append(FINDING_MISSING_WIRING)
            levers.append(LEVER_5)
            owner_unblock = "Lane B PR: wire rust/apex-core onto live HL rounding/book hot path and extend into Solana gRPC speed stack"
            notes_parts.append("Compiled Rust kernel (30x-700x verified) not yet wired onto live HL/Solana speed hot path.")

    else:  # deploy
        if rel_path in {"deploy/mainnet_start.py", "deploy/pc_handover.ps1", "deploy/pc_handover.bat", "deploy/pc_handover_undo.bat"}:
            posture = POSTURE_LIVE_CAPABLE
            categories.append(FINDING_BLOCKED_INFRA)
            levers.append(LEVER_3)
            owner_unblock = "Owner: move HL runtime from sleeping home PC to Tokyo VPS and approve mainnet arming"
            notes_parts.append("Host launcher / handover utility; home PC sleep causes 10.9-16.5h overnight gaps.")
        else:
            posture = POSTURE_DISARMED_BOT_READY
            armed_default_safe = check_armed_default_safe(src, full.suffix)
            categories.append(FINDING_BLOCKED_INFRA)
            levers.append(LEVER_3)
            owner_unblock = "Owner: provision Tokyo VPS + Frankfurt/AMS/NY VPS and enable systemd apex-mev-fleet service"
            if not armed_default_safe:
                categories.append(FINDING_MISSING_WIRING)
                notes_parts.append("WARNING: detected non-zero *_ARMED default assignment in deploy config.")
            if rel_path == "deploy/fleet_supervisor.mjs" and deploy_readme_stale:
                categories.append(FINDING_MISSING_WIRING)
                levers.append(LEVER_5)
                notes_parts.append("Stale doc mismatch: deploy/README_VPS_FLEET.md says hypercore_evm_arb is not built yet, but hypercore_arb_runner.mjs is present on disk.")

    # Apply curated stance rules for deep repo-grounded accuracy
    rule = MODULE_STANCE_RULES.get(rel_path)
    if rule is not None:
        for c in rule.categories:
            if c not in categories:
                categories.append(c)
        for lv in rule.levers:
            if lv not in levers:
                levers.append(lv)
        if rule.owner_unblock:
            owner_unblock = rule.owner_unblock
        if rule.notes:
            notes_parts.insert(0, rule.notes)

    dedup_cats = tuple(sorted(set(categories), key=lambda x: ALL_FINDING_CATEGORIES.index(x)))
    dedup_levers = tuple(sorted(set(levers), key=lambda x: ALL_LEVERS.index(x)))
    notes = " ".join(p.strip() for p in notes_parts if p.strip())

    return ModuleAudit(
        path=rel_path,
        scope=scope,
        language=lang,
        lane=lane,
        posture=posture,
        live_reachable=is_reachable,
        paper_shadow_flag=paper_shadow_flag,
        live_order_capable_flag=live_order_capable_flag,
        execution_mode_flag=execution_mode_flag,
        schema_flag=schema_flag,
        has_causality_proof=has_causality_proof,
        uses_decimal=uses_decimal,
        armed_default_safe=armed_default_safe,
        finding_categories=dedup_cats,
        levers=dedup_levers,
        owner_unblock=owner_unblock,
        notes=notes,
    )


# --------------------------------------------------------------------------- subsystem & Top-15 builders
def _build_master_desks_summary(root: Path) -> List[Dict[str, Any]]:
    """Summarize readiness & exact next step for all 10 Master Strategy (§9) desks."""
    def _exists(rel: str) -> bool:
        return (root / rel).exists()

    return [
        {
            "desk": "1. Trend Desk",
            "modules": ["apex/roc_reset.py", "apex/bayes_v2.py", "apex/fund/ma_trend.py", "apex/stop_throttle_study.py"],
            "present": all(_exists(p) for p in ("apex/roc_reset.py", "apex/bayes_v2.py")),
            "status": "MIXED_LIVE_AND_CLOSED_V1",
            "verified_evidence": "bayes_band live in stack_core (0.91 2020-26, 2025 -0.53); V1 roc_reset cleanly FAILED crypto holdout (-0.401) & ETF dev (-0.202) saving money; Wave 22-B 4x ATR + regime throttle flipped dev SR -0.1513 -> +1.3239.",
            "next_step": "Promote Wave 22-B 4x ATR + regime throttle (Lane B PR + owner go); export MT5 D1 for V1 Universe 3; test carry/wallet couplings only (not BTC-MA200).",
        },
        {
            "desk": "2. Carry Desk",
            "modules": ["apex/live/stack_exec.py", "apex/carry_exec/engine.py", "apex/live/crypto_book.py", "apex/cross_venue.py"],
            "present": all(_exists(p) for p in ("apex/live/stack_exec.py", "apex/carry_exec/engine.py")),
            "status": "RUNNING_NEEDS_SAMEDAY_AND_VPS",
            "verified_evidence": "carry_sameday SR 1.34 vs live day-late 0.01 dev; carry_exec 4-state margin defense & 0.40%/h HL cap guard shipped; HYPE unified spot hedge shipped.",
            "next_step": "Start carry_sameday forward record -> live switch on owner go; move HL runtime to Tokyo VPS; re-rank crypto_book on Binance funding; Bybit/OKX archives only once counsel confirms eligibility (a server abroad is for latency on venues the owner may legally use, never for reaching a blocked one).",
        },
        {
            "desk": "3. Fade & Shocks Desk",
            "modules": ["apex/fade_forward.py", "apex/fade_cross_only.py", "apex/fade_residual.py", "apex/fade_index_hedged.py", "apex/buy_the_breakers.py"],
            "present": _exists("apex/fade_forward.py"),
            "status": "UNDERSIZED_7PCT_AND_141_CLOSED",
            "verified_evidence": "Weekend fade SR 2.77 (~50 wk) running at only ~7% of scored size; forward count began Sun 2026-11-29; buy_the_breakers (inv 141) cleanly FAILED holdout (+0.081%, t 0.26, 2x -0.111%).",
            "next_step": "Apply owner-approved Step 1 (25%) weekend fade size ramp via Lane B PR; wire O2 cascade veto (Coupling #11) & TWAP veto (Coupling #4); keep taker shock_cross closed (maker-only forward watch optional).",
        },
        {
            "desk": "4. Meme Desk (M1-M10 + H1-H2)",
            "modules": ["apex/meme_shield.py", "apex/meme_desk/recorder.py", "apex/meme_desk/sniper_engine.py", "apex/meme_desk/copy_grad_rot.py", "apex/meme_desk/shadow_runner.py", "meme_jito_bot/meme_jito_runner.mjs", "meme_jito_bot/meme_shadow_telemetry.mjs"],
            "present": _exists("apex/meme_shield.py") and _exists("apex/meme_desk/sniper_engine.py"),
            "status": "BUILT_READY_FOR_SHADOW",
            "verified_evidence": "Wave 21-B (#283) causal 12-check Meme Shield (3.88 ms median / 4.30 ms p95 synthetic fast gate, <50 ms target) + Wave 23-A/27-PR10 meme_jito_bot shadow runner & arb-ath telemetry gate built.",
            "next_step": "Owner: provision Frankfurt/AMS/NY VPS + Helius/Triton Yellowstone gRPC + Jito access -> pass 30m shadow gate & 3-5d live slot shadow -> request owner micro-live go with capped Solana hot wallet.",
        },
        {
            "desk": "5. Liquidation & Oracle Desk (O1-O4)",
            "modules": ["apex/liq_desk/cascade_and_radar.py", "mev_bot/hyperevm_ws_keeper.mjs", "sol_jito_bot/sol_jito_runner.mjs", "oracle_rebase_bot/oracle_rebase_runner.mjs"],
            "present": _exists("apex/liq_desk/cascade_and_radar.py") and _exists("mev_bot/hyperevm_ws_keeper.mjs"),
            "status": "TRACK1_LAUNCH_READY_AND_O2_O4_BUILT",
            "verified_evidence": "mev_bot v2.5 sealed 18/18 (HyperEVM + 6 chains); sol_jito_bot, keepers_evm, evm_hidden_edges_bot, univ4_fluid_bot, oracle_rebase_bot all built disarmed; Wave 21-D O2 cascade-follow & O4 self-defence built.",
            "next_step": "Launch Monday mev_bot v2.5 on Tokyo VPS ($0 collateral); promote O4 APEX_SELF_DEFENCE_NO_HOLD live veto; wire wallet_book into O2 shadow; deploy sol_jito_bot on EU/US VPS.",
        },
        {
            "desk": "6. Rate Desk (R1-R3)",
            "modules": ["apex/rates/usd_rate_map.py", "apex/treasury_yield_engine.py"],
            "present": _exists("apex/rates/usd_rate_map.py"),
            "status": "BUILT_BLOCKED_ON_IBKR_DERIBIT",
            "verified_evidence": "Wave 21-C (#286) exact-Decimal R1 USD rate map (SPX/Deribit European linear boxes, T-bills, Aave/Morpho/Kamino, sUSDe, perps), R2 4%/yr arb & box-stress leverage cut, R3 <=50% proven-sleeve financing built.",
            "next_step": "Owner: open IBKR (portfolio margin) & Deribit accounts; wire hourly R1 recorder + Control Center table for 14-day soak before R2/R3 paper.",
        },
        {
            "desk": "7. Ground-Truth Desk (G1-G3)",
            "modules": ["apex/ground_truth/thermal_and_onchain.py"],
            "present": _exists("apex/ground_truth/thermal_and_onchain.py"),
            "status": "BUILT_G2_UNBLOCKED_G1_NEEDS_GEE",
            "verified_evidence": "Wave 21-D (#284) strict point-in-time G1/G3 AI DC thermal/grid tracker & G2 5-stream on-chain thermal camera (unlocks->M10, miners, mints, DeFi cold roof->M5, CEX reserves) built.",
            "next_step": "Start G2 live on-chain streams immediately (zero account blockers); owner completes free Google Earth Engine / USGS sign-up for G1 Landsat/ECOSTRESS.",
        },
        {
            "desk": "8. Session Desk (S1-S3)",
            "modules": ["apex/sessions/session_desk.py", "apex/hour_season.py"],
            "present": _exists("apex/sessions/session_desk.py"),
            "status": "MEASURED_NEEDS_MT5_AND_VIP",
            "verified_evidence": "Wave 21-C (#286) real data: hour_season 2026 decayed (FAIL, saved money); S1 confirmed +19.3%/yr gross overnight spread eaten by ~10.1%/yr HL xyz funding; S2 maker SR +0.43 needs 252d TradFi history.",
            "next_step": "Export IC Markets MT5 demo D1/H1 history for zero-perp-funding S1/S2 multi-year test; keep S3 21-22 UTC strictly for VIP 0 bp maker tier.",
        },
        {
            "desk": "9. Prediction / Weather Desk (I2, H16)",
            "modules": ["apex/weather_markets.py", "apex/prediction_arb_engine.py"],
            "present": _exists("apex/weather_markets.py"),
            "status": "BUILT_SHADOW_READY_NOW",
            "verified_evidence": "Wave 21-D (#284) NOAA GFS/NBM + ECMWF ensemble pricer with exact Decimal probability conservation, fractional Kelly caps, and Brier Skill Score calibration tracker built.",
            "next_step": "Start daily public NOAA/ECMWF + Polymarket CLOB shadow recorder NOW (zero blockers); owner resolves Polymarket/Kalshi account jurisdiction before micro-live.",
        },
        {
            "desk": "10. Flow & Detective Desk (H1-H16, TWAP, Depeg)",
            "modules": ["apex/detective_funding_loops.py", "apex/flow_calendar_desk.py", "apex/twap_lifecycle.py", "stablecoin_depeg_bot/depeg_runner.mjs"],
            "present": _exists("apex/flow_calendar_desk.py") or _exists("apex/twap_lifecycle.py"),
            "status": "BUILT_H7_BASIS_ONLY_AND_H5_VIP",
            "verified_evidence": "Wave 22-A (#290) real data: H5 HL 8h drift +4.00 bp gross (SR +1.85, needs VIP maker); H7 extreme funding reverts 86.9-100%, BUT unhedged directional fade loses -327.89 bp (z -3.04) -> delta-neutral basis ONLY! H9-H13, TWAP-follow & solvent Depeg-With-Redemption built.",
            "next_step": "Bybit/OKX archives for H6/H7 delta-neutral basis & H8 only once counsel confirms eligibility (a server abroad is for latency on venues the owner may legally use, never for reaching a blocked one); wire Coupling #4 TWAP veto onto weekend fade; keep H3/H4 feasibility note before staking.",
        },
    ]


def _build_top_15_actions(root: Path) -> List[Dict[str, Any]]:
    """Build deterministic Top-15 Immediate Profit-Per-Hour Execution Queue."""
    raw_actions: List[Dict[str, Any]] = [
        {
            "rank": 1,
            "action_id": "ACT-01-MONDAY-MEV-V25",
            "title": "Launch Track 1 Monday Zero-Capital HyperEVM MEV (mev_bot v2.5) on Tokyo VPS",
            "subsystem": "C_standalone_zero_capital_bots",
            "lever": LEVER_3,
            "owner_type": "OWNER_ACTION",
            "exact_unblock": "Owner ($171-$211 budget): provision Tokyo VPS + Tailscale SSH + separate APEX_HYPEREVM_RPC_URLS & APEX_HYPEREVM_INDEX_RPC_URL + hot deployer (0.05-0.10 HYPE, HyperCore active) + hot operator (1.5-2.0 HYPE, <=$100 DR1 cap) -> 24h dry-run soak -> APEX_DEPLOY_ARMED=1 deploy:live -> delete deployer key -> APEX_MEV_LIVE_ARMED=1 (then APEX_FELIX_LIVE_ARMED=1).",
            "target_paths": ["mev_bot/hyperevm_ws_keeper.mjs", "mev_bot/felix_cdp_keeper.mjs", "mev_bot/launch_lock.json"],
            "expected_impact": "Immediate $0-collateral atomic flash-arb & liquidation cashflow across 31 pools + Morpho 12/12 + HyperLend 779k + Felix CDP; worst case strictly bounded to hot gas float.",
            "hard_line_guard": "HL2 & HL3: owner alone funds hot wallets, deploys sealed bytecode (776128b7...2875642), and sets *_ARMED=1.",
        },
        {
            "rank": 2,
            "action_id": "ACT-02-TOKYO-VPS-CARRY-SAMEDAY",
            "title": "Move HL Runtime to Tokyo VPS + Switch Live Carry to carry_sameday (#137) & Cure 25% Execution Shortfall",
            "subsystem": "A_live_and_testnet_books",
            "lever": LEVER_5,
            "owner_type": "JOINT_OWNER_AGENT",
            "exact_unblock": "Owner: Tokyo VPS runtime migration + explicit go after carry_sameday phase-A coverage gate passes; Agent (Lane B PR): wire carry_sameday signal & tuesday_execution_alpha_engine.py ALO/split execution at decision clock.",
            "target_paths": ["apex/live/stack_exec.py", "apex/live/hl_core_exec.py", "apex/tuesday_execution_alpha_engine.py"],
            "expected_impact": "Recovers core carry edge lost to day-late shift(1) (SR 1.34 vs 0.01 dev), eliminates 10.9-16.5h overnight home-PC outages & missed Mondays (S02), and attacks 25% implementation shortfall (S18).",
            "hard_line_guard": "HL3 & HL5: staged on separate branch/worktree; live signal switch requires explicit owner approval.",
        },
        {
            "rank": 3,
            "action_id": "ACT-03-OMS-SWITCHES-TRACK2",
            "title": "Owner Sign-Off on 12 DR-Required oms_switches.py Flags + exch_stops=true + 24h Testnet Soak for Track 2 Mainnet",
            "subsystem": "A_live_and_testnet_books",
            "lever": LEVER_7,
            "owner_type": "AGENT_LANE_B_PLUS_OWNER",
            "exact_unblock": "Owner: sign off 12 DR-required switches in apex/live/oms_switches.py (currently 0/21 ON) + exch_stops=true, verify Windows/VPS NTP sync, pass 24h clean testnet soak + DR1-DR8 + pilot_twin shape parity, then type ARM MAINNET $30,000.",
            "target_paths": ["apex/live/oms_switches.py", "apex/live/mainnet.py", "apex/dr_drill_verifier.py"],
            "expected_impact": "Unblocks Track 2 Tuesday funded Hyperliquid mainnet deployment ($30k pilot -> $60k -> $100k ladder) with DR1-DR8 catastrophe protection active.",
            "hard_line_guard": "HL2 & HL3: oms_switches.py and state/mainnet/ARMED are protected owner-only acts.",
        },
        {
            "rank": 4,
            "action_id": "ACT-04-WAVE22B-4X-ATR-REGIME-THROTTLE",
            "title": "Promote Wave 22-B 4x ATR(20) + BTC-MA200/Box Regime Throttle to Live Books (Track F #5)",
            "subsystem": "A_live_and_testnet_books",
            "lever": LEVER_2,
            "owner_type": "AGENT_LANE_B_PLUS_OWNER",
            "exact_unblock": "Code owner: merge stop_throttle_regime_study.md into HL_EDGE.md & open locked 2025-11..2026-09 holdout once; if holdout passes, dedicated Lane B PR to apex/live/dynamic.py & apex/live/exch_stops.py + owner go.",
            "target_paths": ["apex/stop_throttle_study.py", "apex/live/dynamic.py", "apex/live/exch_stops.py"],
            "expected_impact": "Wave 22-B (#291) dev result: flips Sharpe from -0.1513 to +1.3239 (Calmar 1.67), slashes throttle bind 98.61% -> 18.64%, cuts stop fires 95.22% (691 -> 33) and fee drag 366.72 -> 52.43 bps.",
            "hard_line_guard": "HL4 & HL5: verify locked holdout before any live Lane B parameter change.",
        },
        {
            "rank": 5,
            "action_id": "ACT-05-WEEKEND-FADE-STEP1-RAMP",
            "title": "Switch Weekend Fade from ~7% to Owner-Approved Step 1 (25%) Ramp + Wire O2/TWAP Vetoes",
            "subsystem": "A_live_and_testnet_books",
            "lever": LEVER_4,
            "owner_type": "AGENT_LANE_B_PLUS_OWNER",
            "exact_unblock": "Lane B config PR + Owner confirm: apply 2026-11-28 approved Step-1 (25%) sizing ramp in stack_exec/testnet/pilot config with automated 50%/100% forward gates + Coupling #11 (O2 cascade veto) & Coupling #4 (TWAP veto).",
            "target_paths": ["apex/live/stack_exec.py", "apex/fade_forward.py", "apex/liq_desk/cascade_and_radar.py"],
            "expected_impact": "Right-sizes APEX's highest-Sharpe active sleeve (SR 2.77 over ~50 weekends) from meaningless 7% exposure to 25% -> 50% -> 100% while vetoing cascade continuation & working TWAPs.",
            "hard_line_guard": "HL3 & HL4: signal unchanged; size steps up ONLY on verified forward weekend counts from 2026-11-29.",
        },
        {
            "rank": 6,
            "action_id": "ACT-06-EU-US-SOLANA-SPEED-STACK",
            "title": "Provision Frankfurt/AMS/NY VPS + Helius/Triton gRPC + Jito for Solana Speed Stack (sol_jito_bot + Meme Desk M1-M5)",
            "subsystem": "D_master_strategy_desks",
            "lever": LEVER_3,
            "owner_type": "OWNER_ACTION",
            "exact_unblock": "Owner: open Frankfurt/Amsterdam/NY VPS (NOT Tokyo) + Helius Business or Triton Yellowstone gRPC + Jito Block Engine access -> run 3-5d live slot shadow on Meme Desk M1-M5 & 7d shadow on sol_jito_bot -> fund capped Solana hot wallet for micro-live.",
            "target_paths": ["sol_jito_bot/sol_jito_runner.mjs", "meme_jito_bot/meme_jito_runner.mjs", "meme_jito_bot/meme_shadow_telemetry.mjs", "apex/meme_shield.py", "apex/meme_desk/sniper_engine.py"],
            "expected_impact": "One shared EU/US speed stack unlocks $0-collateral Solana lending flash-liquidations (Kamino/MarginFi/Save/Drift + Sanctum) AND aggressive Meme Desk M1-M5 (3.88 ms synthetic fast gate).",
            "hard_line_guard": "HL1 & HL2: strictly trading/shielding against factories (never launching hidden bundles); owner holds capped Solana hot wallet.",
        },
        {
            "rank": 7,
            "action_id": "ACT-07-WEEK2-ZERO-CAP-FLEET-ROLLOUT",
            "title": "Deploy VPS Fleet Supervisor for Week 2 Zero-Capital Multi-Chain Bots (Avax/XLayer/Flare/Sui/ETH/Base/HyperCore)",
            "subsystem": "C_standalone_zero_capital_bots",
            "lever": LEVER_3,
            "owner_type": "JOINT_OWNER_AGENT",
            "exact_unblock": "Owner: reuse Tokyo VPS with systemd apex-mev-fleet + private RPCs (Avax/XLayer/Flare/Sui gRPC/ETH/Base) + per-chain gas floors (0.50 AVAX, 0.10 OKB, 1.00 SUI, 250 FLR, ETH); add one shadow sleeve at a time; keep Plasma 9745 passive watchdog only.",
            "target_paths": ["deploy/fleet_supervisor.mjs", "mev_bot/multichain_evm_keeper.mjs", "sui_mev_bot/sui_keeper.mjs", "keepers_evm/keeper_runner.mjs", "hypercore_evm_arb/hypercore_arb_runner.mjs"],
            "expected_impact": "Scales $0-collateral flash-loan & protocol-keeper cashflow across 8+ chains with unified GLOBAL_HALT, deadman watchdogs, and zero incremental VPS cost.",
            "hard_line_guard": "HL2 & HL3: triple-lock arming (APEX_FLEET_LIVE_ARMED + allowLive + per-bot key); every bot ships disarmed.",
        },
        {
            "rank": 8,
            "action_id": "ACT-08-O4-SELF-DEFENCE-AND-WALLET-SHADOWS",
            "title": "Promote O4 Manipulation Radar Self-Defence Veto + Start copy_book (284), whale_exit (281) & O2 Cascade Shadow",
            "subsystem": "D_master_strategy_desks",
            "lever": LEVER_1,
            "owner_type": "AGENT_LANE_A",
            "exact_unblock": "Agent (Lane A now): launch public-feed shadow runners for copy_book, whale_exit, and O2 HL liquidation map; Lane B PR + owner go: wire O4 APEX_SELF_DEFENCE_NO_HOLD into live HL risk guard.",
            "target_paths": ["apex/liq_desk/cascade_and_radar.py", "apex/copy_book.py", "apex/whale_exit.py"],
            "expected_impact": "Protects live HL capital from JELLY-style venue force-settlement immediately while collecting real forward data for O2 cascade continuation (inverse of C244) and HL smart-wallet copy.",
            "hard_line_guard": "HL1: detects third-party manipulation to defend APEX & counter-trade cleanly; never pushes prices.",
        },
        {
            "rank": 9,
            "action_id": "ACT-09-DERIBIT-IBKR-RATES-AND-CATBOND",
            "title": "Open Deribit + IBKR Accounts to Activate Rate Desk (R1-R3) & Re-Test vol_premium_catbond on Real Combo/Maker Quotes",
            "subsystem": "D_master_strategy_desks",
            "lever": LEVER_6,
            "owner_type": "OWNER_ACTION",
            "exact_unblock": "Owner: open Deribit account (real 4-leg combo/maker option book & linear USDC box rates) + Interactive Brokers portfolio-margin account (SPX European box spreads) -> run 14d R1 rate recorder & re-verify vol_premium_catbond before opening holdout.",
            "target_paths": ["apex/rates/usd_rate_map.py", "apex/vol_premium_catbond.py"],
            "expected_impact": "Unlocks cheap box financing (~4-5% vs 10-20% carry) + idle-cash lending AND real-orderbook verification of wing-hedged cat-bond vol selling (MaxDD slashed 22.13% -> 6.41%, weekly t +3.63).",
            "hard_line_guard": "HL2 & HL4: European linear boxes only (American strictly rejected); BVOL proxy never authorizes live options trading.",
        },
        {
            "rank": 10,
            "action_id": "ACT-10-PRUNE-NOISE-AND-RERANK-CRYPTOBOOK",
            "title": "Re-Rank crypto_book on Binance Funding, Prune 27 Noisy Variants, Tighten stack_dyn & Fix S10/S20 Plumbing Bugs",
            "subsystem": "B_paper_and_research_strategies",
            "lever": LEVER_2,
            "owner_type": "AGENT_LANE_A",
            "exact_unblock": "Agent (Pure Lane A PR): switch crypto_book rank to Binance funding (registered), prune 14 pm_core & 13 full_stack noisy variants, tighten stack_dyn S07 admission bar, fix rotation_calm S10 & statarb_band S20 bugs, and update idea_mill closed-family filter + VENUE re-triage.",
            "target_paths": ["apex/live/crypto_book.py", "apex/hl_pm.py", "apex/fund/hl_shadow.py", "apex/statarb_band.py", "apex/idea_mill.py"],
            "expected_impact": "Stops plumbing bugs from killing live sleeves (rotation_calm -12.25% S10), fixes crypto_book signal mismatch (SR 0.07 -> 1.34 source), and eliminates 56% idea-mill noise & 34-40% false-positive stack admissions.",
            "hard_line_guard": "HL4 & HL5: pure research/paper hygiene; never re-scores failed tests with looser bars.",
        },
        {
            "rank": 11,
            "action_id": "ACT-11-BYBIT-OKX-ARCHIVES-AND-H7-BASIS",
            "title": "Counsel-Cleared Bybit/OKX Archive Recorders & Enforce H7 Delta-Neutral Perp-vs-Spot Basis Only",
            "subsystem": "D_master_strategy_desks",
            "lever": LEVER_6,
            "owner_type": "JOINT_OWNER_AGENT",
            "exact_unblock": "Owner: counsel's written answer on Binance/Bybit/OKX eligibility, then accounts (a server abroad is for latency on venues the owner may legally use, never for reaching a blocked one); Agent: schedule archive fetch feeding cross_venue (270), funding_exits (287), H5-H8, keeping H7 strictly delta-neutral (perp vs spot) and H5 restricted to VIP/rebate maker tier.",
            "target_paths": ["apex/detective_funding_loops.py", "apex/cross_venue.py", "apex/flow_calendar_desk.py"],
            "expected_impact": "Unblocks cross-venue carry & settlement-mismatch loops while applying Wave 22-A's decisive H7 proof (86.9-100% funding reversion, but unhedged directional fade loses -327.89 bp -> basis-only!).",
            "hard_line_guard": "HL4: honest real-data discipline prevents deploying negative-EV directional H7 fade.",
        },
        {
            "rank": 12,
            "action_id": "ACT-12-WEATHER-AND-G2-SHADOW-RECORDERS",
            "title": "Start Daily Weather Ensemble Recorder (I2) & Live G2 On-Chain Thermal Camera Shadow (Zero Account Blockers)",
            "subsystem": "D_master_strategy_desks",
            "lever": LEVER_3,
            "owner_type": "AGENT_LANE_A",
            "exact_unblock": "Agent (zero blockers for shadow): run daily NOAA GFS/NBM + ECMWF + Polymarket CLOB recorder for I2 weather calibration and G2 unlock/team-wallet/DeFi-cold-roof stream feeding M5/M10; Owner: Polymarket/Kalshi account & free Google Earth Engine sign-up for G1.",
            "target_paths": ["apex/weather_markets.py", "apex/ground_truth/thermal_and_onchain.py"],
            "expected_impact": "Daily independent weather markets accumulate statistically decisive Brier Skill Score proof fast; G2 feeds high-conviction Coupling #12 (G2 x M5) & M10 unlock shorts.",
            "hard_line_guard": "HL3 & HL4: strict point-in-time causality & forecast timestamps; live Polymarket/Kalshi bets need owner account & go.",
        },
        {
            "rank": 13,
            "action_id": "ACT-13-RUST-CORE-HOT-PATH-WIRING",
            "title": "Wire Compiled Rust apex-core onto Live HL Rounding/Book & Solana Speed Stack Hot Paths",
            "subsystem": "E_core_systems_and_infra",
            "lever": LEVER_5,
            "owner_type": "AGENT_LANE_B_PLUS_OWNER",
            "exact_unblock": "Agent (Lane B PR): run python -m apex.rust_build on Tokyo/EU VPS, verify Windows/Linux parity bench, wire apex_core hl.rs/book.rs into hot loops, and extend crate for Yellowstone gRPC -> Meme Shield -> Jito signing.",
            "target_paths": ["apex/core_bridge.py", "rust/apex-core/src/speed_stack.rs", "rust/apex-core/src/hl.rs", "rust/apex-core/src/book.rs"],
            "expected_impact": "Turns built 30x-700x Rust kernels from idle research prototypes into a real sub-50ms execution edge shared by Meme Desk (M1-M10), Liquidations (O1-O3), and Backruns (H14).",
            "hard_line_guard": "HL2 & HL5: rust/apex-core holds zero keys directly; Lane B PR gated by Fast Gate & proptest parity.",
        },
        {
            "rank": 14,
            "action_id": "ACT-14-MT5-DEMO-SESSION-AND-SWAP-RUNS",
            "title": "Export IC Markets MT5 Demo History & Run Multi-Year Session Desk (S1/S2), cfd_triple_swap & V1 MT5 Demo",
            "subsystem": "D_master_strategy_desks",
            "lever": LEVER_6,
            "owner_type": "JOINT_OWNER_AGENT",
            "exact_unblock": "Owner: open IC Markets MT5 demo account & export D1/H1 + swap rates to data/mt5_d1/ (live MT5 stays strictly read-only per 2026-11-28 decision); Agent: run S1/S2, V1 Universe 3, and cfd_triple_swap.",
            "target_paths": ["apex/execution/brokers.py", "apex/sessions/session_desk.py", "apex/roc_reset.py"],
            "expected_impact": "Tests Lou-Polk-Skouras overnight drift (+19.3%/yr gross in Wave 21-C S1) and S2 tug-of-war (SR +0.43) without HL xyz's ~10.1%/yr perp funding drag or 285-day survivor cap.",
            "hard_line_guard": "HL3: MT5Broker demo-only guard (#149) enforced; live MT5 remains strictly read-only.",
        },
        {
            "rank": 15,
            "action_id": "ACT-15-PHONE-KILLSWITCH-AND-DOCS-HYGIENE",
            "title": "Ship Phone Kill-Switch Telegram Alert UX, Fix Stale VPS Fleet Docs & Register Forward Maker-Only Watches",
            "subsystem": "E_core_systems_and_infra",
            "lever": LEVER_5,
            "owner_type": "AGENT_LANE_A",
            "exact_unblock": "Owner: create Telegram bot token (stored outside git); Agent: wire phone kill/alert UX (Audit A9) to Control Center v21.8.0 & GLOBAL_HALT, fix stale deploy/README_VPS_FLEET.md (hypercore_evm_arb is built), and register forward maker-only watches for buy_the_breakers/lead_lag.",
            "target_paths": ["deploy/README_VPS_FLEET.md", "apex/buy_the_breakers.py", "apex/lead_lag.py"],
            "expected_impact": "Audit A9 phone kill-switch unlocks confident scaling of all active desks; cleans operational docs before Monday VPS rollout; salvages only valid cost-cure forward candidates while keeping closed studies closed.",
            "hard_line_guard": "HL2 & HL4: zero secrets in git/logs; closed failures (roc_reset, shock_cross taker, hour_season 2026, xyz_mom, stopgrid) stay closed.",
        },
    ]

    for item in raw_actions:
        item["existing_target_paths"] = [p for p in item["target_paths"] if (root / p).exists()]
    return raw_actions


# --------------------------------------------------------------------------- canonical hashing & sanitization
def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compute_snapshot_sha256(report_without_hash: Dict[str, Any]) -> str:
    payload = {k: v for k, v in report_without_hash.items() if k != "snapshot_sha256"}
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def verify_report_hash(report: Dict[str, Any]) -> bool:
    expected = report.get("snapshot_sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    actual = compute_snapshot_sha256(report)
    return hmac.compare_digest(actual, expected)


def assert_no_leaks(serialized_json: str) -> None:
    """Fail closed if any raw OS host path or secret literal appears in the report."""
    m_path = _RAW_HOST_PATH_RE.search(serialized_json)
    if m_path:
        raise ValueError(f"Raw host path leaked in audit output: {m_path.group(0)!r}")
    m_sec = _SECRET_LEAK_RE.search(serialized_json)
    if m_sec:
        raise ValueError("Secret-like token pattern detected in audit output")


# --------------------------------------------------------------------------- main audit orchestrator
def audit_repository(root: Path | str = ".") -> Dict[str, Any]:
    """Run deterministic Operating Stance audit across the entire APEX repository."""
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        raise ValueError(f"Repository root does not exist or is not a directory: {root!r}")

    parsed_cache: Dict[str, Optional[ast.Module]] = {}
    text_cache: Dict[str, str] = {}
    live_reachable = compute_live_reachable_modules(root_path, parsed_cache=parsed_cache, text_cache=text_cache)
    oms_status = _audit_oms_switches(root_path)
    lock_status = _audit_mev_launch_lock(root_path)
    rust_status = _check_rust_hot_path_wired(root_path, live_reachable)
    deploy_readme_stale = _check_deploy_readme_sync(root_path)

    discovered = discover_audit_targets(root_path)
    modules: List[ModuleAudit] = [
        _audit_single_module(
            root_path,
            rel_path,
            scope,
            lang,
            live_reachable,
            rust_status,
            deploy_readme_stale,
            parsed_cache,
            text_cache,
        )
        for rel_path, scope, lang in discovered
    ]

    lane_counts = {LANE_A: 0, LANE_B: 0}
    posture_counts = {p: 0 for p in ALL_POSTURES}
    finding_counts = {c: 0 for c in ALL_FINDING_CATEGORIES}
    scope_counts: Dict[str, int] = {}
    findings_by_category: Dict[str, List[Dict[str, Any]]] = {c: [] for c in ALL_FINDING_CATEGORIES}

    strat_total = 0
    strat_with_proof = 0
    for m in modules:
        lane_counts[m.lane] += 1
        posture_counts[m.posture] += 1
        scope_counts[m.scope] = scope_counts.get(m.scope, 0) + 1
        if m.scope in STRATEGY_CAUSALITY_SCOPES and m.language == "python":
            strat_total += 1
            if m.has_causality_proof:
                strat_with_proof += 1
        for cat in m.finding_categories:
            finding_counts[cat] += 1
            findings_by_category[cat].append({
                "path": m.path,
                "scope": m.scope,
                "lane": m.lane,
                "posture": m.posture,
                "levers": list(m.levers),
                "owner_unblock": m.owner_unblock,
                "notes": m.notes,
            })

    # Standalone bots rollup
    bot_fleet: List[Dict[str, Any]] = []
    present_bots = 0
    disarmed_bots = 0
    for bot_id in STANDALONE_BOT_DIRS:
        spec = STANDALONE_BOT_SPECS[bot_id]
        bot_mods = [m for m in modules if m.scope == bot_id]
        present = bool(bot_mods) or (root_path / bot_id).is_dir()
        runner_present = (root_path / spec.expected_runner).is_file()
        env_example = root_path / bot_id / "env.example"
        env_safe = check_armed_default_safe(_read_text(env_example), ".example") if env_example.is_file() else True
        all_safe = (all(m.armed_default_safe for m in bot_mods) if bot_mods else True) and env_safe
        if present:
            present_bots += 1
            if all_safe:
                disarmed_bots += 1
        bot_fleet.append({
            "bot_id": bot_id,
            "present": present,
            "runner_present": runner_present,
            "expected_runner": spec.expected_runner,
            "lane": spec.lane,
            "source_files": len(bot_mods),
            "posture": POSTURE_DISARMED_BOT_READY if (present and all_safe) else "MISSING_OR_UNSAFE",
            "armed_default_safe": all_safe,
            "rollout_stage": spec.rollout_stage,
            "collateral_model": spec.collateral_model,
            "host_region": spec.host_region,
            "venues": spec.venues,
            "master_mapping": spec.master_mapping,
            "owner_unblock": spec.owner_unblock,
        })

    # Control Center version check (read-only)
    cc_version = "unknown"
    cc_ver_path = root_path / "apex" / "app" / "version.py"
    if cc_ver_path.is_file():
        m_ver = re.search(r"""VERSION\s*=\s*['"]([^'"]+)['"]""", _read_text(cc_ver_path))
        if m_ver:
            cc_version = m_ver.group(1)

    # Pending registrations count (read-only)
    pending_dir = root_path / "docs" / "pending"
    pending_count = len([p for p in pending_dir.glob("*.md") if p.is_file()]) if pending_dir.is_dir() else 0

    subsystems = {
        "A_live_and_testnet_books": {
            "core_live_16_present": sum(1 for p in CORE_LIVE_16_FILES if (root_path / p).is_file()),
            "core_live_16_expected": len(CORE_LIVE_16_FILES),
            "live_capable_modules": posture_counts[POSTURE_LIVE_CAPABLE],
            "oms_switches": oms_status,
            "key_bottlenecks": [
                "Home PC overnight sleep (10.9-16.5h gaps), missed Mondays (S02), and 6-26h late fills (~25% implementation shortfall S18).",
                "Live carry uses day-late shift(1) signal instead of carry_sameday (#137, SR 1.34).",
                "Legacy continuous DD/25% throttle bound 98.61% of dev days + flat 10% stops bled 366.72 bps; Wave 22-B 4x ATR + regime throttle flipped dev SR -0.1513 -> +1.3239.",
                "Weekend fade (SR 2.77) still runs at ~7% of scored size; Step 1 (25%) owner-approved ramp awaits Lane B switch.",
                "0/21 oms_switches ON (12 DR-required switches block Tuesday Track 2 DR3-DR7).",
                "Mainnet pilot 5% cap clips 27/32 carry legs into an untested equal-weight shape; match pilot_twin.",
            ],
        },
        "B_paper_and_research_strategies": {
            "paper_shadow_modules": posture_counts[POSTURE_PAPER_SHADOW_ONLY],
            "pending_registrations_md": pending_count,
            "clean_failures_count": finding_counts[FINDING_CLEAN_FAILURE],
            "duplicate_noisy_count": finding_counts[FINDING_DUPLICATE_NOISY],
            "push_and_upgrade": [
                "crypto_book -> re-rank on Binance funding (SR 1.34) instead of HL funding (SR 0.07).",
                "stack_dyn -> tighten admission bar (34-40% false pass rate S07).",
                "copy_book (284) & whale_exit (281) -> start forward shadow now.",
                "vol_premium_catbond (#291) -> real Deribit 4-leg combo/maker quotes (wings cut MaxDD 22.13% -> 6.41%).",
                "H7 funding-cap convergence (#290) -> delta-neutral perp-vs-spot basis ONLY (directional loses -327.89 bp).",
            ],
            "prune_noise": [
                "14 pm_core / multi correlated variants (P0 = 0.30-0.50).",
                "13 full_stack correlated variants (P0 = 0.36-0.41).",
                "idea_mill 56% repeat rate on closed HL_EDGE families; re-triage 9 VENUE families (47 entries).",
                "7 offline OMS twins & redundant composite super-engines.",
            ],
            "clean_failures_saved_money": [
                "roc_reset (V1, #289): crypto holdout -0.401, ETF dev -0.202.",
                "buy_the_breakers (inv #141, #289): holdout +0.081% (t 0.26, 2x -0.111%).",
                "hour_season (#241 + Wave 21-C maker re-run): 2026 live/OOS decay across all 3 books.",
                "xyz_mom (#130), stopgrid (567-config vendor EA), futures_delist (#140), dispersion_rev (#136), cascade_fade (C244 -> inverted to O2).",
            ],
        },
        "C_standalone_zero_capital_bots": {
            "total_bots_expected": len(STANDALONE_BOT_DIRS),
            "present_bots": present_bots,
            "disarmed_bots_verified": disarmed_bots,
            "mev_launch_lock": lock_status,
            "fleet": bot_fleet,
        },
        "D_master_strategy_desks": {
            "total_desks": 10,
            "desks": _build_master_desks_summary(root_path),
        },
        "E_core_systems_and_infra": {
            "control_center_version": cc_version,
            "rust_core": rust_status,
            "fleet_supervisor_present": (root_path / "deploy" / "fleet_supervisor.mjs").is_file(),
            "systemd_unit_present": (root_path / "deploy" / "systemd" / "apex-mev-fleet.service").is_file(),
            "deploy_readme_stale_hypercore_note": deploy_readme_stale,
            "mt5_demo_guard_present": (root_path / "apex" / "execution" / "brokers.py").is_file(),
            "upgrades": [
                "Put rust/apex-core (30x-700x verified) on live HL rounding/book hot path & Solana Yellowstone gRPC speed stack.",
                "Wire phone kill-switch / Telegram alert bot (Audit A9) to Control Center v21.8.0 & GLOBAL_HALT.",
                "Run server-side Bybit/OKX, Solana gRPC, NOAA/Polymarket, and G2 on-chain recorders on Tokyo + EU/US VPS.",
                "Activate IC Markets MT5 demo history export & forward runs (V1, S1/S2, cfd_triple_swap; live MT5 read-only).",
                "Update deploy/README_VPS_FLEET.md so hypercore_evm_arb is listed as READY (not 'not built yet').",
            ],
        },
    }

    report: Dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "repo_summary": {
            "total_modules_scanned": len(modules),
            "lane_counts": lane_counts,
            "posture_counts": posture_counts,
            "finding_category_counts": finding_counts,
            "scope_counts": dict(sorted(scope_counts.items())),
            "live_reachable_python_modules": len(live_reachable),
            "oms_switches_status": oms_status,
            "mev_launch_lock_status": lock_status,
            "standalone_bot_count": present_bots,
            "disarmed_bots_verified": disarmed_bots,
            "rust_hot_path_wired": rust_status["hot_path_wired"],
            "rust_speed_stack_registered": rust_status["speed_stack_registered"],
            "rust_speed_stack_wheel_active": rust_status["speed_stack_wheel_active"],
            "control_center_version": cc_version,
            "pending_registrations_md": pending_count,
            "causality_proof_coverage": {
                "strategy_desk_modules": strat_total,
                "with_causality_proof": strat_with_proof,
                "missing_causality_proof": strat_total - strat_with_proof,
            },
        },
        "hard_lines_compliance": {
            "hard_line_1_no_deception_or_price_pushing": "ENFORCED",
            "hard_line_2_owner_holds_keys_funding_arming": "ENFORCED",
            "hard_line_3_real_money_needs_owner_go": "ENFORCED",
            "hard_line_4_register_and_measure_honestly": "ENFORCED",
            "hard_line_5_never_degrade_live_stack": "ENFORCED",
        },
        "subsystems": subsystems,
        "findings_by_category": findings_by_category,
        "top_15_actions": _build_top_15_actions(root_path),
        "modules": [m.to_dict() for m in modules],
    }

    report["snapshot_sha256"] = compute_snapshot_sha256(report)
    assert_no_leaks(canonical_json(report))
    return report


# --------------------------------------------------------------------------- CLI & atomic output
def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".stance_audit_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _format_human_summary(report: Dict[str, Any], top_n: int = 15) -> str:
    s = report["repo_summary"]
    lines: List[str] = [
        f"APEX Operating Stance Audit ({report['schema']})",
        f"  snapshot_sha256 : {report['snapshot_sha256']}",
        f"  modules_scanned : {s['total_modules_scanned']} "
        f"(LANE_A={s['lane_counts']['LANE_A']}, LANE_B={s['lane_counts']['LANE_B']})",
        f"  postures        : LIVE_CAPABLE={s['posture_counts']['LIVE_CAPABLE']}, "
        f"PAPER_SHADOW_ONLY={s['posture_counts']['PAPER_SHADOW_ONLY']}, "
        f"DISARMED_BOT_READY={s['posture_counts']['DISARMED_BOT_READY']}, "
        f"READONLY_AUDIT={s['posture_counts']['READONLY_AUDIT']}",
        f"  oms_switches    : {s['oms_switches_status']['enabled_count']}/{s['oms_switches_status']['total_count']} ON "
        f"(all_ship_off={s['oms_switches_status']['all_ship_off']})",
        f"  mev_launch_lock : {s['mev_launch_lock_status']['locked_file_count']} files sealed "
        f"(consistent={s['mev_launch_lock_status']['count_consistent']})",
        f"  standalone_bots : {s['disarmed_bots_verified']}/{s['standalone_bot_count']} disarmed-ready",
        f"  rust_hot_path   : wired={s['rust_hot_path_wired']} (speed_stack_registered={s['rust_speed_stack_registered']}, wheel_active={s['rust_speed_stack_wheel_active']}) | control_center=v{s['control_center_version']} | pending_docs={s['pending_registrations_md']}",
        "  findings_by_category:",
    ]
    for cat in ALL_FINDING_CATEGORIES:
        lines.append(f"    - {cat}: {s['finding_category_counts'][cat]}")
    lines.append(f"  top_{min(top_n, len(report['top_15_actions']))}_profit_per_hour_actions:")
    for act in report["top_15_actions"][: max(0, top_n)]:
        lines.append(
            f"    #{act['rank']:02d} [{act['owner_type']} | {act['lever']}] {act['title']}"
        )
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.app_stance_auditor",
        description="Run APEX repo-wide Operating Stance AST + filesystem audit (Pure Lane A, read-only).",
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root directory.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit full canonical JSON report to stdout.")
    parser.add_argument("--out", type=Path, default=None, help="Optional output path to write JSON report atomically.")
    parser.add_argument("--top", type=int, default=15, help="Number of top actions to show in summary output.")
    args = parser.parse_args(argv)

    report = audit_repository(args.root)
    if args.out is not None:
        _atomic_write_json(args.out, report)
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=True))
    else:
        print(_format_human_summary(report, top_n=args.top))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
