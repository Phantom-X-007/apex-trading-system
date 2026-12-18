"""The PR gate runs a test for every Lane B core money-path file (AGENTS.md), so a change there cannot go green untested.

Until 2026-11-26 Fast Gate ran only the mainnet, reachability, lane-guard and UI suites: stack_exec.py, exch_stops.py, the
ledger and the carry executor were tested nightly only. This pins the list so it cannot shrink back silently.
"""
from __future__ import annotations

import re
from pathlib import Path

from tests import fast_gate_suites as FGS

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "tests.yml"

# Each Lane B core module and the test file(s) that must run in the fast-gate job.
CORE_TESTS = {
    "apex/live/mainnet.py": [
        "tests/test_mainnet.py",
        "tests/test_mainnet_e2e.py",
        "tests/test_mainnet_finite_reads.py",
        "tests/test_mainnet_decimal_and_transfers.py",
        "tests/test_mainnet_warmup_and_testnet_gate.py",
    ],
    "apex/live/stack_testnet.py": ["tests/test_testnet_exch_stops.py", "tests/test_testnet_check.py"],
    "apex/live/stack_exec.py": ["tests/test_stack_exec.py", "tests/test_fast_watch.py"],
    "apex/live/hl_core_exec.py": ["tests/test_hl_core_exec.py"],
    "apex/live/order_gate.py": ["tests/test_order_gate.py", "tests/test_oms_core_failclosed.py"],
    "apex/live/inflight.py": ["tests/test_inflight.py"],
    "apex/live/reconcile.py": ["tests/test_reconcile.py"],
    "apex/live/exch_stops.py": ["tests/test_exch_stops.py"],
    "apex/live/dynamic.py": ["tests/test_dynamic.py"],
    "apex/live/restart_on_boot.py": ["tests/test_restart_on_boot.py", "tests/test_shared_root_loops.py"],
    "apex/live/quiet_alert.py": ["tests/test_quiet_alert.py", "tests/test_shared_root_loops.py"],
    "apex/desk/execution.py": ["tests/test_oms_core_failclosed.py"],
    "apex/ratelimit.py": ["tests/test_e08_ratelimit_metering.py"],
    "apex/risk_guardrails.py": ["tests/test_risk_guardrails.py", "tests/test_mainnet_decimal_and_transfers.py"],
    "apex/fsutil.py": ["tests/test_fsutil.py"],
    "apex/fund/ledger.py": ["tests/test_ledger.py", "tests/test_ledger_fills.py"],
    "apex/carry_exec/engine.py": ["tests/test_carry_exec_engine.py", "tests/test_carry_exec_margin_defense.py"],
    "apex/carry_exec/executor.py": ["tests/test_carry_exec_sim.py"],
    "apex/carry_exec/hl_perp.py": ["tests/test_carry_exec_hl.py"],
    "apex/carry_exec/binance_spot.py": ["tests/test_carry_exec_binance.py"],
    "apex/carry_exec/gate.py": ["tests/test_carry_exec_engine.py"],
    "apex/carry_exec/ws_book_cache.py": ["tests/test_carry_exec_sim.py"],
    "apex/app/controls.py": [
        "tests/test_runtime_controls.py", "tests/test_order_recovery_controls.py", "tests/test_controls_hardening.py"],
    "apex/app/server.py": ["tests/test_server_viewer_hardening.py"],
    "apex/security_audit.py": ["tests/test_security_audit_hardening.py"],
    # Wave 2 & Wave 3 catch-up: direct guards around the money path, shared locks, installers, telemetry & HUD.
    "apex/singleton.py": ["tests/test_singleton.py", "tests/test_script_singleton_locks.py"],
    "scripts/keepalive.ps1": ["tests/test_installers.py"],
    "apex/core_bridge.py": ["tests/test_core_bridge.py"],
    "apex/fund/nav.py": ["tests/test_unified_nav.py"],
    "apex/execution/brokers.py": ["tests/test_ccxt_broker_modify_sl.py"],
    "apex/ops_sentinel.py": ["tests/test_ops_sentinel.py"],
    "apex/telemetry_spine.py": ["tests/test_telemetry_spine.py"],
    "apex/app/data.py": ["tests/test_app_sentinel_hud.py"],
    "apex/data_catalog.py": ["tests/test_data_catalog.py"],
    "apex/replay_harness.py": ["tests/test_replay_harness.py"],
    "apex/fund/portfolio_router.py": ["tests/test_portfolio_router.py"],
    "apex/arb_router.py": ["tests/test_arb_router.py"],
    # Wave 5 & Wave 6 catch-up: institutional engines (oracle/OEV, tenancy, multi-exec, vol, TCA, VaR, on-chain).
    "apex/oev_oracle_engine.py": ["tests/test_oev_oracle_engine.py"],
    "apex/app/tenant_entitlements.py": ["tests/test_tenant_entitlements.py"],
    "apex/fund/multi_exec_orchestrator.py": ["tests/test_multi_exec_orchestrator.py"],
    "apex/vol_surface_engine.py": ["tests/test_vol_surface_engine.py"],
    "apex/tca_microstructure.py": ["tests/test_tca_microstructure.py"],
    "apex/fund/portfolio_risk_engine.py": ["tests/test_portfolio_risk_engine.py"],
    "apex/onchain_flow_engine.py": ["tests/test_onchain_flow_engine.py"],
    "apex/intel_aggregator.py": ["tests/test_intel_aggregator.py"],
}


# Wave 12-CI: the 17 institutional engine suites merged in Waves 7-11 stay regression-gated in Fast Gate.
WAVE_7_11_TESTS = [
    "tests/test_live_public_feeds.py",
    "tests/test_sor_planner.py",
    "tests/test_sql_workbench.py",
    "tests/test_liq_squeeze_radar.py",
    "tests/test_prediction_arb_engine.py",
    "tests/test_prime_admin_suite.py",
    "tests/test_alpha_combiner_engine.py",
    "tests/test_regime_detector_engine.py",
    "tests/test_compliance_surveillance.py",
    "tests/test_treasury_yield_engine.py",
    "tests/test_funding_basis_engine.py",
    "tests/test_mm_quoting_engine.py",
    "tests/test_margin_tier_engine.py",
    "tests/test_factor_hedge_engine.py",
    "tests/test_venue_sla_engine.py",
    "tests/test_counterparty_credit_engine.py",
    "tests/test_options_hedger_engine.py",
]


# Wave 12-16 CI Lock #2: mainnet readiness, Monday MEV, and zero-capital extraction suites stay regression-gated in Fast Gate.
WAVE_12_16_TESTS = [
    "tests/test_dr_drill_verifier.py",
    "tests/test_tuesday_golive_preflight.py",
    "tests/test_mev_liquidation_queue.py",
    "tests/test_capital_scaling_engine.py",
    "tests/test_infra_resilience_monitor.py",
    "tests/test_mev_profit_optimizer.py",
    "tests/test_redstone_atom_oev_sim.py",
    "tests/test_execution_alpha_optimizer.py",
    "tests/test_live_edge_validator.py",
    "tests/test_zero_capital_orchestrator.py",
    "tests/test_redstone_atom_bid_optimizer.py",
    "tests/test_mev_ops_telemetry.py",
    "tests/test_tuesday_strategy_certifier.py",
    "tests/test_multichain_mev_venue_scorer.py",
    "tests/test_felix_cdp_liquidation_watcher.py",
    "tests/test_hyperevm_arb_telemetry.py",
    "tests/test_multichain_dropin_pack.py",
    "tests/test_quiet_day_yield_extractors.py",
    "tests/test_avalanche_xlayer_scanner.py",
    "tests/test_mev_gas_and_pga_game_theory.py",
    "tests/test_zero_cap_meta_orchestrator.py",
    "tests/test_univ4_and_fluid_flash_engine.py",
    "tests/test_oracle_lag_and_rebase_arb_engine.py",
    "tests/test_sui_ptb_zero_contract_engine.py",
    "tests/test_firepit_preliq_evc_engine.py",
]


# W62 J-1 + W65 (audit R-006/R-029): the Wave 58+ live money-path suites (EVM/Solana/Sui live signers, kill switch, readiness
# doctor, Lane B transports, relays, carry runner, fleet reconciler, status feeds) ran only in the weekly full suite until W62/W65.
# The Fast Gate step no longer lists them by hand: tests/fast_gate_suites.py discovers every tests/test_waveNN_*.py and
# tests/test_wNN_*.py (NN >= 58) at run time, minus a reasoned EXEMPT dict, so a Lane A PR that adds one never edits .github/.
# Fast Gate is a fan-out of component jobs joined by the `fast-gate` job (the check name the ruleset requires). The pytest job
# runs explicit suite lists (core-N shards) and discovered Wave 58+ shards (wave58-N, `fast_gate_suites.py --shard I/N`).
COMPONENT_JOBS = ("static", "node", "pytest")
WAVE58_STEP = "pytest shard (xdist, one process per vCPU)"
DISCOVERY_CALL = 'listing=$(.venv/bin/python -B tests/fast_gate_suites.py --shard "$DISCOVER_SHARD")'
AUDIT_SUITES = FGS.MUST_RUN

# W65 (audit R-006): every live-signing bot folder whose node unit suite must run in Fast Gate (mev_bot runs via `npm test`).
NODE_BOT_SUITES = [
    "keepers_evm",
    "evm_hidden_edges_bot",
    "oracle_rebase_bot",
    "stablecoin_depeg_bot",
    "univ4_fluid_bot",
    "sol_jito_bot",
    "meme_jito_bot",
    "sui_mev_bot",
    "hypercore_evm_arb",
    "pga_gas_optimizer",
]
# Node suite globs outside the bot folders: fleet supervisor (tests/node) and deploy/test (fleet_supervisor.mjs GLOBAL_HALT,
# multichain_route_cache_engine.mjs, soak, relay; no other CI job ran them before W65).
NODE_GLOBS = ["tests/node/*.test.mjs", "deploy/test/*.test.mjs"]
NODE_STEP = "Live-signing bot unit suites + fleet supervisor tests (node)"
DOCTOR_STEP = "Full-app readiness doctor (fails unless READY_DISARMED or ATTENTION_NEEDED)"
SETUP_GUARD = "!cancelled() && steps.venv.outcome == 'success'"


def _fast_gate_text() -> str:
    text = WORKFLOW.read_text(encoding="utf-8")
    start = text.index("\n  static:")
    end = text.index("  full-suite:")
    return text[start:end]


def _workflow() -> dict:
    import yaml

    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _job_steps(job: str) -> list[dict]:
    return _workflow()["jobs"][job]["steps"]


def _fast_gate_steps() -> list[dict]:
    """Every step of every Fast Gate component job, in job order (static, node, pytest)."""
    workflow = _workflow()
    gate = workflow["jobs"]["fast-gate"]
    assert gate["name"] == "Fast Gate (Security, JS, Live & UI)", "the ruleset requires this exact check name"
    assert tuple(workflow["jobs"][j]["name"] != gate["name"] for j in COMPONENT_JOBS) == (True,) * len(COMPONENT_JOBS), \
        "only the join job may carry the required check name"
    return [step for job in COMPONENT_JOBS for step in workflow["jobs"][job]["steps"]]


def _matrix(job: str) -> list[dict]:
    return _workflow()["jobs"][job]["strategy"]["matrix"]["include"]


def _step(name: str) -> dict:
    steps = [s for s in _fast_gate_steps() if s.get("name") == name]
    assert len(steps) == 1, f"Fast Gate must have exactly one step named {name!r}"
    return steps[0]


def _step_run(name: str) -> str:
    return _step(name)["run"]


def test_every_lane_b_core_file_has_its_tests_in_the_fast_gate_job():
    gate = _fast_gate_text()
    missing = [t for tests in CORE_TESTS.values() for t in tests if t not in gate]
    missing += [t for t in WAVE_7_11_TESTS if t not in gate]
    missing += [t for t in WAVE_12_16_TESTS if t not in gate]
    assert not missing, f"Fast Gate does not run: {', '.join(missing)}"


def test_every_pinned_module_and_test_file_exists():
    absent = [p for mod, tests in CORE_TESTS.items() for p in (mod, *tests) if not (ROOT / p).exists()]
    absent += [t for t in WAVE_7_11_TESTS if not (ROOT / t).exists()]
    absent += [t for t in WAVE_12_16_TESTS if not (ROOT / t).exists()]
    absent += [t for t in (*FGS.EXEMPT, *FGS.EXTRA, *FGS.MUST_RUN) if not (ROOT / t).exists()]
    absent += [f"{b}/test/unit/*.test.mjs" for b in NODE_BOT_SUITES if not list((ROOT / b / "test" / "unit").glob("*.test.mjs"))]
    absent += [g for g in NODE_GLOBS if not list(ROOT.glob(g))]
    assert not absent, f"pinned but not in the repo: {', '.join(absent)}"


def test_the_wave_58_plus_step_runs_the_discovered_list_and_fails_closed():
    """The step runs a shard of `python tests/fast_gate_suites.py`'s output, under pipefail, and stops on an empty list."""
    run = _step_run(WAVE58_STEP)
    assert "set -euo pipefail" in run
    assert DISCOVERY_CALL in run, "the Wave 58+ step must run the list discovered by tests/fast_gate_suites.py"
    assert 'mapfile -t SUITES <<< "$listing"' in run
    assert '[ -z "$listing" ]' in run and "exit 1" in run, "an empty discovered list must fail the step"
    assert re.search(r'-m pytest .*"\$\{SUITES\[@\]\}"\s*$', run.strip(), re.S), "pytest must run the discovered suites"
    assert not re.search(r"tests/test_w(ave)?\d+_", run), "Wave 58+ suites are discovered, not listed by hand"
    assert "-n logical" in run, "`-n auto` counts physical cores under psutil (half the vCPUs); the gate uses every vCPU"
    assert FGS.main([]) == 0


def test_discovery_gates_every_wave_58_plus_suite_not_exempted():
    found = FGS.suites()
    assert found and len(found) == len(set(found)), "empty or duplicated discovered list"
    waves = FGS.wave_files()
    assert all(t in found for t in waves if t not in FGS.EXEMPT)
    assert not set(found) & set(FGS.EXEMPT), "a suite cannot be both gated and exempt"
    assert all(t in found for t in FGS.EXTRA)
    stale = [t for t in FGS.EXEMPT if t not in waves]
    assert not stale, f"EXEMPT names a file that is not a Wave 58+ suite in the repo: {', '.join(stale)}"


def test_audit_suites_are_discovered_and_never_exempted():
    """Audit R-006/R-029: the signer, kill-switch and doctor suites must run in the Wave 58+ step, never be exempted."""
    found = FGS.suites()
    assert not set(AUDIT_SUITES) & set(FGS.EXEMPT), "an audit-named suite (R-006/R-029) cannot be exempted"
    missing = [t for t in AUDIT_SUITES if t not in found]
    assert not missing, f"audit-named suites not in the discovered Fast Gate list: {', '.join(missing)}"
    for must in ("tests/test_wave58_evm_live_signers.py", "tests/test_wave58_solana_live_signers.py",
                 "tests/test_wave58_sui_live_signer.py", "tests/test_couplings_and_telegram_killswitch.py",
                 "tests/test_wave59_full_app_readiness_doctor.py", "tests/test_wave62_readiness_doctor.py"):
        assert must in AUDIT_SUITES, must


def test_wave_58_plus_exemptions_are_reasoned_and_lane_b_only_for_browsers():
    """Each exemption names its kind and reason; a suite that exercises Lane B code (by what it imports and the paths it
    reads, see fast_gate_suites.lane_b_targets) may be exempted only when it needs a browser."""
    for test, reason in FGS.EXEMPT.items():
        kind, _, why = reason.partition(":")
        assert kind in {"playwright", "slow"} and why.strip(), f"{test}: exemption needs 'playwright: ...' or 'slow: ...'"
        m = FGS.WAVE_FILE.match(Path(test).name)
        assert m and int(m.group(1)) >= FGS.WAVE_FLOOR, f"{test} is not a Wave 58+ suite"
        if kind != "playwright":
            targets = FGS.lane_b_targets(test)
            assert not targets, f"{test}: a suite that tests Lane B code ({', '.join(targets[:3])}) may skip Fast Gate only " \
                                f"when it needs a browser"
        if kind == "playwright":
            assert "playwright" in (ROOT / test).read_text(encoding="utf-8").lower(), f"{test}: not a Playwright suite"


def test_lane_b_classifier_reads_what_a_suite_tests(tmp_path):
    """lane_b_targets() follows imports, import_module, tests.* imports and built paths; a compared string is not a target."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tmp_path / "keepers_evm").mkdir()
    (tmp_path / "keepers_evm" / "keeper_runner.mjs").write_text("", encoding="utf-8")
    cases = {
        "test_w70_a1_imports.py": ("from apex.live import mainnet\n", True),
        "test_w70_a2_nested.py": ("def test_x():\n    import apex.carry_exec.engine as e\n", True),
        "test_w70_a3_dynamic.py": ("import importlib\nM = importlib.import_module('apex.fsutil')\n", True),
        "test_w70_a4_path.py": ("from pathlib import Path\nROOT = Path('.')\nX = ROOT / 'sui_mev_bot' / 'a.mjs'\n", True),
        "test_w70_a5_src.py": ("def _src(r):\n    return r\nX = _src('keepers_evm/keeper_runner.mjs')\n", True),
        "test_w70_a6_via_test.py": ("from tests.test_w70_a1_imports import mainnet\n", True),
        "test_w70_a7_lane_a.py": ("import apex.stage1_dry_run_soak as s\nBAD = ('apex.live', 'apex/live/')\nS = {'keepers_evm': 1}\n",
                                  False),
    }
    for name, (src, _) in cases.items():
        (tests_dir / name).write_text(src, encoding="utf-8")
    got = {name: bool(FGS.lane_b_targets(f"tests/{name}", tmp_path)) for name in cases}
    assert got == {name: want for name, (_, want) in cases.items()}


def test_every_live_signing_bot_node_suite_runs_in_fast_gate():
    """Audit R-006: each bot folder's test/unit suite, tests/node and deploy/test run on every PR, all of them even if one fails,
    each in exactly one node matrix entry."""
    run = _step_run(NODE_STEP)
    entries = _matrix("node")
    listed = [b for e in entries for b in e["bots"].split()]
    assert sorted(listed) == sorted(NODE_BOT_SUITES), f"node matrix bots differ from the pinned list: {sorted(listed)}"
    globs = sorted(g for e in entries for g in e["globs"].split())
    assert globs == sorted(g.rsplit("/*", 1)[0] for g in NODE_GLOBS), f"node matrix globs differ: {globs}"
    assert '"$bot"/test/unit/*.test.mjs' in run and '"$dir"/*.test.mjs' in run and "node --test" in run
    assert "$NODE_BOTS" in run and "$NODE_GLOBS" in run
    # Collect-then-fail: a red bot must not stop the later bots, tests/node or deploy/test from running.
    assert 'failed+=("$label")' in run and '"${#failed[@]}" -gt 0' in run
    assert run.rstrip().endswith("fi") and run.count("exit 1") == 1, "the only exit is the final collected-failure check"
    # A folder with its own node unit suite (mev_bot excepted: it runs via `npm test` in the MEV kit step) must be listed.
    discovered = sorted(p.parent.parent.name for p in ROOT.glob("*/test/unit") if p.is_dir() and list(p.glob("*.test.mjs")))
    unlisted = [d for d in discovered if d != "mev_bot" and d not in NODE_BOT_SUITES]
    assert not unlisted, f"bot folders with node unit suites not in Fast Gate: {', '.join(unlisted)}"
    step = _step(NODE_STEP)
    assert step.get("env", {}).get("APEX_ETHERS_MODULE", "").endswith("mev_bot/node_modules/ethers/lib.esm/index.js")
    names = [s.get("name", "") for s in _job_steps("node")]
    assert names.index(NODE_STEP) > names.index("mev_bot dependencies (npm ci, no install scripts)"), \
        "the node step needs mev_bot's npm ci (ethers) to have run first"
    mev = [e for e in entries if e["mev_kit"] == "true"]
    assert len(mev) == 1, "the sealed MEV kit (compile, bytecode seal, npm test) must run in exactly one node entry"
    mev_step = _step("MEV kit - pinned compile, bytecode seal, unit + adversarial tests")
    assert "matrix.mev_kit == 'true'" in mev_step["if"]
    for needle in ("npm run compile", "verify_launch_lock.mjs --require-artifact", "npm test"):
        assert needle in mev_step["run"], needle


def _doctor_allowlist(run: str) -> set[str]:
    m = re.search(r'case "\$verdict" in\s*\n\s*([A-Z_|]+)\)\s*\n\s*;;\s*\n\s*\*\)(.*?)esac', run, re.S)
    assert m, "the doctor step must read the verdict through a `case` allowlist with a failing `*)` branch"
    assert "exit 1" in m.group(2), "an unlisted verdict must fail the step"
    return set(m.group(1).split("|"))


def test_the_readiness_doctor_runs_and_fails_closed_on_any_unlisted_verdict():
    """Audit R-029: the doctor runs on every PR; only READY_DISARMED and ATTENTION_NEEDED (exit 2, advisory WARNs) pass.
    BLOCKED, READY_ARMED, an unknown verdict or a crash fail the job."""
    run = _step_run(DOCTOR_STEP)
    assert "-m apex.full_app_readiness_doctor --json --skip-audit" in run
    assert "|| rc=$?" in run, "a non-zero doctor exit (2 = ATTENTION_NEEDED) must not end the step before the verdict is read"
    assert "set -euo pipefail" in run, "a crash or missing JSON must still fail the step"
    from apex import full_app_readiness_doctor as doctor

    assert _doctor_allowlist(run) == {doctor.VERDICT_READY_DISARMED, doctor.VERDICT_ATTENTION_NEEDED}
    assert doctor.VERDICT_BLOCKED == "BLOCKED" and doctor.VERDICT_READY_ARMED not in _doctor_allowlist(run)
    assert doctor.exit_code_for_verdict(doctor.VERDICT_ATTENTION_NEEDED) == 2


def test_check_steps_run_after_an_earlier_failure_but_not_after_broken_setup():
    """One red step must not hide the others: every check step after a job's setup runs unless the run was cancelled or the
    setup failed; the job itself still fails when any step failed."""
    total = 0
    for job, setup_id in (("static", "venv"), ("node", "deps"), ("pytest", "venv")):
        steps = _job_steps(job)
        idx = [i for i, st in enumerate(steps) if st.get("id") == setup_id]
        assert len(idx) == 1, f"{job}: exactly one setup step with id {setup_id}"
        guard = f"!cancelled() && steps.{setup_id}.outcome == 'success'"
        checks = [st for st in steps[idx[0] + 1:] if not st.get("name", "").startswith("Install pytest-xdist")
                  and not str(st.get("uses", "")).startswith("astral-sh/")]
        unguarded = [st["name"] for st in checks if guard not in str(st.get("if", ""))]
        assert not unguarded, f"{job}: check steps without `if: ${{{{ {guard} }}}}`: {', '.join(unguarded)}"
        total += len(checks)
    assert total >= 7
    assert not [st["name"] for st in _fast_gate_steps() if "continue-on-error" in st], "continue-on-error would hide a red step"
    assert "github.event_name == 'pull_request'" in _step("Two-Lane PR path guard (Lane A vs Lane B separation)")["if"]


def test_the_join_job_is_the_required_check_and_fails_unless_every_component_job_succeeded():
    """The ruleset requires the check named `Fast Gate (Security, JS, Live & UI)`. That job joins every component job, always runs
    (so a failed or cancelled component turns it red rather than leaving it unreported) and fails on anything but success."""
    workflow = _workflow()
    gate = workflow["jobs"]["fast-gate"]
    assert gate["name"] == "Fast Gate (Security, JS, Live & UI)"
    others = {j for j in workflow["jobs"] if j not in {"fast-gate", "full-suite"}}
    assert others == set(COMPONENT_JOBS), f"a Fast Gate component job is not pinned here: {sorted(others)}"
    assert set(gate["needs"]) == set(COMPONENT_JOBS), "the join job must wait for every component job"
    assert "always()" in str(gate["if"])
    assert "continue-on-error" not in gate and not any("continue-on-error" in st for st in gate["steps"])
    run = "\n".join(st.get("run", "") for st in gate["steps"])
    env = {k: v for st in gate["steps"] for k, v in st.get("env", {}).items()}
    for job in COMPONENT_JOBS:
        assert f"needs.{job}.result" in " ".join(env.values()), f"the join job does not read needs.{job}.result"
        assert f"{job}=$" in run.replace("${", "$"), f"{job} is not in the verdict loop"
    assert '!= "success"' in run and "exit" in run, "anything but success (skipped, cancelled, failure) must fail the join"
    for job in COMPONENT_JOBS:
        assert workflow["jobs"][job]["name"] != gate["name"]


def test_pytest_shards_partition_the_explicit_suites_and_the_discovered_wave_58_list():
    """Sharding must never lose or duplicate a suite: explicit core-N lists have no repeats and every file exists; the
    wave58-I/N entries are exactly 1..N of one N and their union is the discovered list."""
    entries = _matrix("pytest")
    explicit = [t for e in entries if "files" in e for t in e["files"].split()]
    assert explicit and len(explicit) == len(set(explicit)), "a suite is listed in two shards (or none are listed)"
    assert not [t for t in explicit if not (ROOT / t).is_file()], "an explicit shard lists a suite that does not exist"
    names = [e["name"] for e in entries]
    assert len(names) == len(set(names)), "shard names must be unique"
    discover = [e["shard"] for e in entries if "shard" in e]
    counts = {int(d.split("/")[1]) for d in discover}
    assert len(counts) == 1, "every discovered shard must use the same shard count"
    n = counts.pop()
    assert sorted(int(d.split("/")[0]) for d in discover) == list(range(1, n + 1)), "each discovered shard index must appear once"
    full = FGS.suites()
    parts = [FGS.shard(full, i, n) for i in range(1, n + 1)]
    assert sorted(t for p in parts for t in p) == sorted(full), "the shards are not a partition of the discovered suites"
    assert all(parts), "an empty discovered shard"


def test_shards_stay_a_partition_whatever_the_weights_say():
    suites = [f"tests/test_w99_{i}.py" for i in range(37)]
    for weights in ({}, {s: 1.0 for s in suites}, {suites[0]: 1e9}, {s: float(i % 5) for i, s in enumerate(suites)}):
        for n in (1, 2, 3, 5, 8):
            parts = [FGS.shard(suites, i, n, weights) for i in range(1, n + 1)]
            assert sorted(t for p in parts for t in p) == sorted(suites)
            assert all(len(set(p)) == len(p) for p in parts)
    import pytest

    for bad in ((0, 3), (4, 3), (1, 0)):
        with pytest.raises(ValueError):
            FGS.shard(suites, *bad)


def test_the_coverage_rule_catches_a_new_wave_6x_suite_automatically(tmp_path):
    """Mutation: a fresh tests/test_wave62_b1_*.py or tests/test_w66_b2_*.py is gated with no edit anywhere; wave < 58 is not."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    for t in (*FGS.wave_files(), *FGS.EXEMPT):
        (tmp_path / t).write_text("", encoding="utf-8")
    for name in ("test_wave62_b1_new_money_path.py", "test_w66_b2_new_signer.py", "test_wave57_old.py", "test_w57_old.py"):
        (tests_dir / name).write_text("", encoding="utf-8")
    found = FGS.suites(tmp_path)
    assert "tests/test_wave62_b1_new_money_path.py" in found and "tests/test_w66_b2_new_signer.py" in found
    assert "tests/test_wave57_old.py" not in found and "tests/test_w57_old.py" not in found
    assert not set(found) & set(FGS.EXEMPT)


def _with_workflow(monkeypatch, old: str, new: str) -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert old in text, old
    mutated = text.replace(old, new, 1)
    orig = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: mutated if self == WORKFLOW else orig(self, *a, **k))


def test_dropping_the_discovery_from_the_workflow_is_caught(monkeypatch):
    import pytest

    _with_workflow(monkeypatch, DISCOVERY_CALL, 'listing="tests/test_wave62_strategy_catalog_completeness.py"')
    with pytest.raises(AssertionError):
        test_the_wave_58_plus_step_runs_the_discovered_list_and_fails_closed()


def test_dropping_a_bot_from_the_node_step_is_caught(monkeypatch):
    import pytest

    _with_workflow(monkeypatch, ' pga_gas_optimizer"', '"')
    with pytest.raises(AssertionError):
        test_every_live_signing_bot_node_suite_runs_in_fast_gate()


def test_stopping_the_node_step_at_the_first_red_bot_is_caught(monkeypatch):
    import pytest

    _with_workflow(monkeypatch, 'failed+=("$label")\n', 'failed+=("$label")\n              exit 1\n')
    with pytest.raises(AssertionError):
        test_every_live_signing_bot_node_suite_runs_in_fast_gate()


def test_letting_a_blocked_doctor_pass_is_caught(monkeypatch):
    import pytest

    _with_workflow(monkeypatch, "READY_DISARMED|ATTENTION_NEEDED)", "READY_DISARMED|ATTENTION_NEEDED|BLOCKED)")
    with pytest.raises(AssertionError):
        test_the_readiness_doctor_runs_and_fails_closed_on_any_unlisted_verdict()


def test_dropping_a_component_job_from_the_join_is_caught(monkeypatch):
    import pytest

    _with_workflow(monkeypatch, "needs: [static, node, pytest]", "needs: [static, node]")
    with pytest.raises(AssertionError):
        test_the_join_job_is_the_required_check_and_fails_unless_every_component_job_succeeded()


def test_letting_a_skipped_component_job_pass_the_join_is_caught(monkeypatch):
    import pytest

    _with_workflow(monkeypatch, 'if [ "${pair#*=}" != "success" ]; then', 'if [ "${pair#*=}" = "failure" ]; then')
    with pytest.raises(AssertionError):
        test_the_join_job_is_the_required_check_and_fails_unless_every_component_job_succeeded()


def test_exempting_an_audit_suite_is_caught(monkeypatch):
    import pytest

    monkeypatch.setitem(FGS.EXEMPT, "tests/test_wave58_sui_live_signer.py", "playwright: not really")
    with pytest.raises(AssertionError):
        test_audit_suites_are_discovered_and_never_exempted()


def test_exempting_a_lane_b_suite_as_slow_is_caught(monkeypatch):
    import pytest

    monkeypatch.setitem(FGS.EXEMPT, "tests/test_wave61_a4_latency_bench.py", "slow: imports apex.live.live_signers")
    with pytest.raises(AssertionError):
        test_wave_58_plus_exemptions_are_reasoned_and_lane_b_only_for_browsers()


# --- the explicit pytest deselect list --------------------------------------------------------------------------------------------
# Each deselected test is ONLY a pytest wrapper that re-runs (same env, same files, `node --test`, exit 0 and `# fail 0`) a node
# suite one of the node jobs already runs. nodeid -> the node files it wraps (repo-relative). Anything else in PYTEST_DESELECT, or a
# wrapped file no node job runs, fails here. Wrappers that ALSO pin TAP titles (the Solana ones) are deliberately NOT deselected.
DESELECT_WRAPS = {
    "tests/test_wave58_evm_live_signers.py::test_bot_node_suites_pass_including_live_signer_suites": [
        f"{b}/test/unit" for b in ("keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot", "stablecoin_depeg_bot")],
    "tests/test_wave58_sui_live_signer.py::test_node_unit_suite_wave58_sui_live_signer_passes": ["sui_mev_bot/test/unit"],
    "tests/test_w62_evm_child_key_env.py::test_node_evm_child_key_env_suite": ["tests/node/w62_evm_child_key_env.test.mjs"],
    "tests/test_w62_meme_child_key_env.py::test_node_meme_child_key_env_suite": ["tests/node/w62_meme_child_key_env.test.mjs"],
    "tests/test_w62_supervisor_state_root.py::test_node_state_root_suite": ["tests/node/w62_supervisor_state_root.test.mjs"],
    "tests/test_wave61_b10_supervisor_soak_counters.py::test_node_counter_suite": ["tests/node/wave61_b10_fleet_supervisor_counters.test.mjs"],
    "tests/test_wave61_b10_soak_status_counters.py::test_node_suites_for_helper_and_meme_heartbeat": [
        "keepers_evm/test/unit/soak_metrics.test.mjs", "meme_jito_bot/test/unit/soak_heartbeat.test.mjs"],
}
PYTEST_STEP_NAME = "pytest shard (xdist, one process per vCPU)"


def _deselected() -> list[str]:
    env = _step(PYTEST_STEP_NAME)["env"]["PYTEST_DESELECT"]
    return [line.strip() for line in env.splitlines() if line.strip()]


def _node_runs() -> tuple[set[str], set[str]]:
    """(bot folders, extra node dirs) the node matrix runs."""
    entries = _matrix("node")
    return {b for e in entries for b in e["bots"].split()}, {g for e in entries for g in e["globs"].split()}


def test_the_pytest_deselect_list_is_exactly_the_reviewed_node_wrapper_duplicates():
    import ast

    assert sorted(_deselected()) == sorted(DESELECT_WRAPS), "PYTEST_DESELECT differs from the reviewed duplicate-wrapper list"
    bots, dirs = _node_runs()
    for nodeid, wrapped in DESELECT_WRAPS.items():
        path, _, func = nodeid.partition("::")
        tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
        assert any(isinstance(n, ast.FunctionDef) and n.name == func for n in ast.walk(tree)), f"{nodeid}: no such test"
        for w in wrapped:
            assert (ROOT / w).exists(), f"{nodeid}: wrapped node path {w} does not exist"
            top = w.split("/")[0]
            run_by_bot = top in bots and "/test/unit" in w
            run_by_dir = any(w == d or w.startswith(d + "/") for d in dirs)
            assert run_by_bot or run_by_dir, f"{nodeid}: {w} is run by no node job, so deselecting the wrapper would lose it"
        src = (ROOT / path).read_text(encoding="utf-8")
        assert "--test" in src, f"{nodeid}: the file no longer shells out to `node --test`"


def test_each_evm_bot_still_has_its_wave58_live_signer_node_suite():
    """The deselected EVM wrapper also asserted each bot ships a wave58 live-signer suite; that stays a static check here."""
    for bot in ("keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot", "stablecoin_depeg_bot"):
        files = [p.name for p in (ROOT / bot / "test" / "unit").glob("*.test.mjs")]
        assert any("wave58" in n and "live" in n for n in files), f"{bot} lacks its wave58 live-signer suite"


def test_the_pytest_job_installs_mev_bot_deps_so_ethers_gated_suites_do_not_silently_skip():
    names = [s.get("name", "") for s in _job_steps("pytest")]
    assert "mev_bot dependencies (npm ci, no install scripts)" in names
    assert names.index("mev_bot dependencies (npm ci, no install scripts)") < names.index(PYTEST_STEP_NAME)
    env = _step(PYTEST_STEP_NAME)["env"]
    assert env["APEX_ETHERS_MODULE"].endswith("mev_bot/node_modules/ethers/lib.esm/index.js")
    for gated in ("tests/test_wave60_b2_multibuilder_and_v3_deploy.py", "tests/test_wave60_b6_rust_stage1_7_kernels.py"):
        assert "node_modules" in (ROOT / gated).read_text(encoding="utf-8") and gated in FGS.suites()


def test_deselecting_a_money_path_suite_from_the_gate_is_caught(monkeypatch):
    import pytest

    _with_workflow(monkeypatch, "            tests/test_w62_supervisor_state_root.py::test_node_state_root_suite\n",
                   "            tests/test_w62_supervisor_state_root.py::test_node_state_root_suite\n"
                   "            tests/test_order_gate.py\n")
    with pytest.raises(AssertionError):
        test_the_pytest_deselect_list_is_exactly_the_reviewed_node_wrapper_duplicates()
