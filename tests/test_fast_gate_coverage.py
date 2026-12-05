"""The PR gate runs a test for every Lane B core money-path file (AGENTS.md), so a change there cannot go green untested.

Until 2026-11-26 Fast Gate ran only the mainnet, reachability, lane-guard and UI suites: stack_exec.py, exch_stops.py, the
ledger and the carry executor were tested nightly only. This pins the list so it cannot shrink back silently.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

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
# doctor, Lane B transports, relays, carry runner, fleet reconciler, status feeds). Until W62/W65 they ran only in the weekly
# full suite. Covers both naming schemes: tests/test_waveNN_*.py and tests/test_wNN_*.py.
WAVE_58_PLUS_TESTS = [
    "tests/test_w61_a11_o1_liquidation_shadow_log.py",
    "tests/test_w61_a11_o2_liq_map_adapter.py",
    "tests/test_w61_a11_o4_alert_writer.py",
    "tests/test_w61_a12_replay_outcomes_listings.py",
    "tests/test_w61_meme_feed_bridge_and_tape.py",
    "tests/test_w61_track_c_recorders.py",
    "tests/test_w62_a1_recorder_disk.py",
    "tests/test_w62_a2_desk_book_misses.py",
    "tests/test_w62_a9_host_tag_strict_default.py",
    "tests/test_w62_a9_untagged_ownership_host.py",
    "tests/test_w62_b15_bundler_unload_parity.py",
    "tests/test_w62_b15_label_feed_parity.py",
    "tests/test_w62_b15_m8_listing_parity.py",
    "tests/test_w62_b15_relay_24h_probe.py",
    "tests/test_w62_b15_wash_tape_parity.py",
    "tests/test_w62_b16_o1_measured_latency.py",
    "tests/test_w62_b16_o3_onchain_age_rows.py",
    "tests/test_w62_b16_order_gate_o4_seal.py",
    "tests/test_w62_b2_clock_gate.py",
    "tests/test_w62_bridge_reduction_lookup_first.py",
    "tests/test_w62_bridge_reduction_lookup_first_bound.py",
    "tests/test_w62_c1_meme_cusum_kill_rule.py",
    "tests/test_w62_carry_journal_failover.py",
    "tests/test_w62_carry_pending_isolation.py",
    "tests/test_w62_certifier_effective_trials.py",
    "tests/test_w62_controls_disk_halt.py",
    "tests/test_w62_d3_soak_arming_state_root.py",
    "tests/test_w62_evm_child_key_env.py",
    "tests/test_w62_g1_fast_batch_signer.py",
    "tests/test_w62_g2_keepalive_info_reads.py",
    "tests/test_w62_holdout_window_guard.py",
    "tests/test_w62_i4_a15_account_separation.py",
    "tests/test_w62_meme_child_key_env.py",
    "tests/test_w62_supervisor_state_root.py",
    "tests/test_w62_testnet_disk_close.py",
    "tests/test_w63_holdout_guard_conversions.py",
    "tests/test_w63_host_stamp_carry_journal.py",
    "tests/test_w63_host_stamp_rail_journals.py",
    "tests/test_w63_host_stamp_router_journal.py",
    "tests/test_wave58_deploy_hardening.py",
    "tests/test_wave58_evm_live_signers.py",
    "tests/test_wave58_rust_dlmm_fee_power.py",
    "tests/test_wave58_s1_bots_bugfixes.py",
    "tests/test_wave58_s1_supervisor_and_solana.py",
    "tests/test_wave58_solana_live_signers.py",
    "tests/test_wave58_sui_live_signer.py",
    "tests/test_wave59_full_app_readiness_doctor.py",
    "tests/test_wave59_security_audit_all_bots.py",
    "tests/test_wave59_stage1_telemetry_and_killswitch.py",
    "tests/test_wave59_supervisor_secret_isolation_and_v3_profiles.py",
    "tests/test_wave60_a2_mt5_live_ea_protocol.py",
    "tests/test_wave60_a3_stage1_7_vps_kit.py",
    "tests/test_wave60_a4_signal_envelope_bridge.py",
    "tests/test_wave60_b1_live_signers_and_pooled_http.py",
    "tests/test_wave60_b2_multibuilder_and_v3_deploy.py",
    "tests/test_wave60_b3_live_ws_and_coinbase.py",
    "tests/test_wave60_b4_mt5_live_bridge.py",
    "tests/test_wave60_b5_stage5_7_live_executors.py",
    "tests/test_wave60_b6_rust_stage1_7_kernels.py",
    "tests/test_wave60_b8_carry_live_runner.py",
    "tests/test_wave60_b9_fleet_reconciler.py",
    "tests/test_wave61_a10_core_bridge_dispatch.py",
    "tests/test_wave61_b10_soak_status_counters.py",
    "tests/test_wave61_b10_supervisor_soak_counters.py",
    "tests/test_wave61_b12_binance_query_fastpath.py",
    "tests/test_wave61_b12_json_safe_fastpath.py",
    "tests/test_wave61_b1_relay_reduction_gas_floor.py",
    "tests/test_wave61_b2_pooled_http_deadline_and_signer_vectors.py",
    "tests/test_wave61_b4_wiring_providers.py",
    "tests/test_wave61_b5_poly_index_journal.py",
    "tests/test_wave61_b6_signer_precompute.py",
    "tests/test_wave61_b7_pooled_http_prewarm.py",
    "tests/test_wave61_b9_transport_hotspots.py",
    "tests/test_wave61_desk_status_feeds.py",
    "tests/test_wave61_live_status_feeds.py",
    "tests/test_wave61_live_status_writers.py",
    "tests/test_wave62_a10_isolation_guard_and_attestation.py",
    "tests/test_wave62_a10b_own_fill_toxicity_and_inventory.py",
    "tests/test_wave62_a4_o2_participation_cap.py",
    "tests/test_wave62_a5_meme_self_trade_prevention.py",
    "tests/test_wave62_a6_hip3_fee_tier_ledger.py",
    "tests/test_wave62_a7_o3_tos_gate.py",
    "tests/test_wave62_a7_relay_simulation_retry.py",
    "tests/test_wave62_a8_sanctions_screen.py",
    "tests/test_wave62_a9_gate_recorder_licensing.py",
    "tests/test_wave62_b1_bundle_order_rule.py",
    "tests/test_wave62_b2_pred_counsel_gate.py",
    "tests/test_wave62_c1_relay_reduction_proof.py",
    "tests/test_wave62_fleet_reconciler_recovery.py",
    "tests/test_wave62_forward_books_recording_fix.py",
    "tests/test_wave62_forward_books_significance.py",
    "tests/test_wave62_live_signers_hardening.py",
    "tests/test_wave62_phone_killswitch_replay_diskfull.py",
    "tests/test_wave62_poly_journal_crash.py",
    "tests/test_wave62_pred_journal_append.py",
    "tests/test_wave62_providers_read_lock.py",
    "tests/test_wave62_readiness_doctor.py",
    "tests/test_wave62_stage7_boot_per_protocol_shapes.py",
    "tests/test_wave62_strategy_catalog_completeness.py",
]

# Wave 58+ suites deliberately left to the weekly full suite. A Lane B suite (`_bN` in its name) may be exempted only when it
# needs a browser; everything else must name a reason. Adding a tests/test_wave6N_*.py or tests/test_w6N_*.py file without
# listing it in WAVE_58_PLUS_TESTS (and the workflow) or here fails test_every_wave_58_plus_suite_is_gated_or_exempted.
WAVE_58_PLUS_EXEMPT = {
    "tests/test_wave59_ui_stage1_fleet_panel.py": "playwright: rendered Stage 1 fleet panel (browser suites stay weekly)",
    "tests/test_wave61_live_stack_status_panel.py": "playwright: rendered UI panel (browser suites stay weekly)",
    "tests/test_wave62_desk_feeds_panel.py": "playwright: rendered desk feeds panel (browser suites stay weekly)",
    "tests/test_wave61_a4_latency_bench.py": "slow: Lane A offline latency benchmark (~31 s), no live code path changes",
    "tests/test_wave61_a5_stage1_soak.py": "slow: Lane A DISARMED dry-run soak orchestrator (~25 s), imports no Lane B module",
    "tests/test_w65_soak_full_window_gate.py": "slow: Lane A 24h soak-gate replay (~25 s), imports no Lane B module",
}

# W65 (audit R-006): the suites the independent audit named. A planted break in the three signer files showed up in zero Fast
# Gate outputs while these suites caught it, so each is pinned by name on top of the wave rule above.
AUDIT_R006_SIGNER_TESTS = [
    "tests/test_wave58_evm_live_signers.py",
    "tests/test_wave58_solana_live_signers.py",
    "tests/test_wave58_sui_live_signer.py",
    "tests/test_wave62_live_signers_hardening.py",
]
AUDIT_R006_KILL_SWITCH_TESTS = [
    "tests/test_couplings_and_telegram_killswitch.py",
    "tests/test_wave59_stage1_telemetry_and_killswitch.py",
    "tests/test_wave62_phone_killswitch_replay_diskfull.py",
]
# W65 (audit R-029): the doctor's own suites, next to the doctor run itself (see test_the_readiness_doctor_runs_and_fails_on_blocked_only).
AUDIT_R029_DOCTOR_TESTS = [
    "tests/test_wave59_full_app_readiness_doctor.py",
    "tests/test_wave62_readiness_doctor.py",
]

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
NODE_STEP = "Live-signing bot unit suites + fleet supervisor tests (node)"
DOCTOR_STEP = "Full-app readiness doctor (fails on BLOCKED only)"

_WAVE_FILE = re.compile(r"^test_w(?:ave)?(\d+)_(.+)\.py$")


def _wave_58_plus_files() -> list[str]:
    out = []
    for path in sorted((ROOT / "tests").glob("test_w*.py")):
        m = _WAVE_FILE.match(path.name)
        if m and int(m.group(1)) >= 58:
            out.append(f"tests/{path.name}")
    return out


def _fast_gate_text() -> str:
    text = WORKFLOW.read_text(encoding="utf-8")
    start = text.index("  fast-gate:")
    end = text.index("  full-suite:")
    return text[start:end]


def _fast_gate_steps() -> list[dict]:
    import yaml

    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["fast-gate"]
    assert job["name"] == "Fast Gate (Security, JS, Live & UI)", "the ruleset requires this exact check name"
    return job["steps"]


def _step_run(name: str) -> str:
    steps = [s for s in _fast_gate_steps() if s.get("name") == name]
    assert len(steps) == 1, f"Fast Gate must have exactly one step named {name!r}"
    return steps[0]["run"]


def test_every_lane_b_core_file_has_its_tests_in_the_fast_gate_job():
    gate = _fast_gate_text()
    missing = [t for tests in CORE_TESTS.values() for t in tests if t not in gate]
    missing += [t for t in WAVE_7_11_TESTS if t not in gate]
    missing += [t for t in WAVE_12_16_TESTS if t not in gate]
    missing += [t for t in WAVE_58_PLUS_TESTS if t not in gate]
    missing += [t for t in AUDIT_R006_SIGNER_TESTS + AUDIT_R006_KILL_SWITCH_TESTS + AUDIT_R029_DOCTOR_TESTS if t not in gate]
    assert not missing, f"Fast Gate does not run: {', '.join(missing)}"


def test_every_pinned_module_and_test_file_exists():
    absent = [p for mod, tests in CORE_TESTS.items() for p in (mod, *tests) if not (ROOT / p).exists()]
    absent += [t for t in WAVE_7_11_TESTS if not (ROOT / t).exists()]
    absent += [t for t in WAVE_12_16_TESTS if not (ROOT / t).exists()]
    absent += [t for t in WAVE_58_PLUS_TESTS if not (ROOT / t).exists()]
    absent += [t for t in WAVE_58_PLUS_EXEMPT if not (ROOT / t).exists()]
    absent += [t for t in AUDIT_R006_SIGNER_TESTS + AUDIT_R006_KILL_SWITCH_TESTS + AUDIT_R029_DOCTOR_TESTS
               if not (ROOT / t).exists()]
    absent += [f"{b}/test/unit/*.test.mjs" for b in NODE_BOT_SUITES if not list((ROOT / b / "test" / "unit").glob("*.test.mjs"))]
    absent += ["tests/node/*.test.mjs"] if not list((ROOT / "tests" / "node").glob("*.test.mjs")) else []
    assert not absent, f"pinned but not in the repo: {', '.join(absent)}"


def test_audit_suites_are_never_exempted():
    named = AUDIT_R006_SIGNER_TESTS + AUDIT_R006_KILL_SWITCH_TESTS + AUDIT_R029_DOCTOR_TESTS
    assert not set(named) & set(WAVE_58_PLUS_EXEMPT), "an audit-named suite (R-006/R-029) cannot be exempted"


def test_every_wave_58_plus_suite_is_gated_or_exempted():
    """A new tests/test_wave6N_*.py or tests/test_w6N_*.py (wave >= 58) must run in Fast Gate or carry a reasoned exemption."""
    gate = _fast_gate_text()
    unlisted = [t for t in _wave_58_plus_files() if t not in WAVE_58_PLUS_TESTS and t not in WAVE_58_PLUS_EXEMPT]
    assert not unlisted, (
        f"Wave 58+ suites neither in Fast Gate nor exempted: {', '.join(unlisted)}. Add each to WAVE_58_PLUS_TESTS and the "
        f"'Wave 58+ live money-path suite' step of {WORKFLOW.relative_to(ROOT).as_posix()}, or to WAVE_58_PLUS_EXEMPT with a reason")
    assert not set(WAVE_58_PLUS_TESTS) & set(WAVE_58_PLUS_EXEMPT), "a suite cannot be both gated and exempt"
    assert len(WAVE_58_PLUS_TESTS) == len(set(WAVE_58_PLUS_TESTS)), "duplicate entry in WAVE_58_PLUS_TESTS"
    stale = [t for t in WAVE_58_PLUS_EXEMPT if t in gate]
    assert not stale, f"exempted suites already run in Fast Gate (drop the exemption): {', '.join(stale)}"


def test_wave_58_plus_exemptions_are_reasoned_and_lane_b_only_for_browsers():
    for test, reason in WAVE_58_PLUS_EXEMPT.items():
        kind, _, why = reason.partition(":")
        assert kind in {"playwright", "slow"} and why.strip(), f"{test}: exemption needs 'playwright: ...' or 'slow: ...'"
        m = _WAVE_FILE.match(Path(test).name)
        assert m and int(m.group(1)) >= 58, f"{test} is not a Wave 58+ suite"
        if re.match(r"b\d", m.group(2)):
            assert kind == "playwright", f"{test}: a Lane B suite may skip Fast Gate only when it needs a browser"


def test_every_live_signing_bot_node_suite_runs_in_fast_gate():
    """Audit R-006: each bot folder's test/unit suite and the tests/node supervisor suites run on every PR."""
    run = _step_run(NODE_STEP)
    missing = [b for b in NODE_BOT_SUITES if not re.search(rf"(^|\s){re.escape(b)}(\s|\\|;|$)", run, re.M)]
    assert not missing, f"node step does not run: {', '.join(missing)}"
    assert '"$bot"/test/unit/*.test.mjs' in run and "node --test" in run
    assert "tests/node/*.test.mjs" in run
    # A folder with its own node unit suite (mev_bot excepted: it runs via `npm test` in the MEV kit step) must be listed.
    discovered = sorted(p.parent.parent.name for p in ROOT.glob("*/test/unit") if p.is_dir() and list(p.glob("*.test.mjs")))
    unlisted = [d for d in discovered if d != "mev_bot" and d not in NODE_BOT_SUITES]
    assert not unlisted, f"bot folders with node unit suites not in Fast Gate: {', '.join(unlisted)}"
    step = [s for s in _fast_gate_steps() if s.get("name") == NODE_STEP][0]
    assert step.get("env", {}).get("APEX_ETHERS_MODULE", "").endswith("mev_bot/node_modules/ethers/lib.esm/index.js")
    names = [s.get("name", "") for s in _fast_gate_steps()]
    assert names.index(NODE_STEP) > next(i for i, n in enumerate(names) if n.startswith("MEV kit")), \
        "the node step needs mev_bot's npm ci (ethers) to have run first"


def test_the_readiness_doctor_runs_and_fails_on_blocked_only():
    """Audit R-029: the doctor runs on every PR; BLOCKED fails the job, ATTENTION_NEEDED (exit 2) and advisory WARNs do not."""
    run = _step_run(DOCTOR_STEP)
    assert "-m apex.full_app_readiness_doctor --json --skip-audit" in run
    assert "|| rc=$?" in run, "a non-zero doctor exit (2 = ATTENTION_NEEDED) must not end the step before the verdict is read"
    assert '"$verdict" = "BLOCKED"' in run and "exit 1" in run
    assert "set -euo pipefail" in run, "a crash or missing JSON must still fail the step"
    from apex import full_app_readiness_doctor as doctor

    assert doctor.VERDICT_BLOCKED == "BLOCKED"
    assert doctor.exit_code_for_verdict(doctor.VERDICT_ATTENTION_NEEDED) == 2


def test_the_coverage_rule_catches_a_new_unlisted_wave_6x_lane_b_suite(tmp_path, monkeypatch):
    """Mutation: a fresh tests/test_wave62_b1_*.py or tests/test_w63_b2_*.py that nobody listed must be reported."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    for t in (*WAVE_58_PLUS_TESTS, *WAVE_58_PLUS_EXEMPT):
        (tmp_path / t).write_text("", encoding="utf-8")
    (tests_dir / "test_wave62_b1_new_money_path.py").write_text("", encoding="utf-8")
    (tests_dir / "test_w63_b2_new_signer.py").write_text("", encoding="utf-8")
    (tests_dir / "test_wave57_old.py").write_text("", encoding="utf-8")
    (tests_dir / "test_w57_old.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    found = [t for t in _wave_58_plus_files() if t not in WAVE_58_PLUS_TESTS and t not in WAVE_58_PLUS_EXEMPT]
    assert found == ["tests/test_w63_b2_new_signer.py", "tests/test_wave62_b1_new_money_path.py"]


def test_dropping_an_audit_suite_from_the_workflow_is_caught(monkeypatch):
    """Mutation: deleting a signer suite, a bot folder or the doctor's BLOCKED check from the workflow fails these tests."""
    import pytest

    text = WORKFLOW.read_text(encoding="utf-8")
    module = sys.modules[__name__]
    for victim in ("            tests/test_wave58_sui_live_signer.py \\\n", " pga_gas_optimizer;", '"$verdict" = "BLOCKED"'):
        assert victim in text, victim
        mutated = text.replace(victim, " ;" if victim == " pga_gas_optimizer;" else "", 1)
        monkeypatch.setattr(Path, "read_text", lambda self, *a, _m=mutated, **k: _m if self == WORKFLOW else _orig(self, *a, **k))
        with pytest.raises(AssertionError):
            module.test_every_lane_b_core_file_has_its_tests_in_the_fast_gate_job()
            module.test_every_live_signing_bot_node_suite_runs_in_fast_gate()
            module.test_the_readiness_doctor_runs_and_fails_on_blocked_only()
        monkeypatch.undo()


_orig = Path.read_text
