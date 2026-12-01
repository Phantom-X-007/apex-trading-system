"""The PR gate runs a test for every Lane B core money-path file (AGENTS.md), so a change there cannot go green untested.

Until 2026-11-26 Fast Gate ran only the mainnet, reachability, lane-guard and UI suites: stack_exec.py, exch_stops.py, the
ledger and the carry executor were tested nightly only. This pins the list so it cannot shrink back silently.
"""
from __future__ import annotations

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


def _fast_gate_text() -> str:
    text = WORKFLOW.read_text(encoding="utf-8")
    start = text.index("  fast-gate:")
    end = text.index("  full-suite:")
    return text[start:end]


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
    assert not absent, f"pinned but not in the repo: {', '.join(absent)}"
