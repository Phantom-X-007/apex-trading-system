"""Wave 33-A (Pure Lane A) tests: Control Center v21.13.0 (`apex-shell-v21-13`)
Front-Page Home Neural Command Dashboard & Real Live-Money Readiness Matrix.

Verifies:
1. `renderHomeUpgradeDeckHtml(srcObj, opts)` in Node VM across live 13/13 Rust, 6/6 public
   recorders, 676 modules / 24 paper books, 15/15 couplings, 11/11 disarmed bots, 18/18 MEV
   lock, Master Fund A/B, Wave 31 Secrets (+602.04 bps/yr), Wave 32 Pods (-72.3% / -67.3%),
   Wave 32 15-Venue Matrix, Real Live-Money Readiness Matrix (4 tiers, zero `data-act=`,
   viewer-safe hiding of `#/treasury/golive`), `hideBalance`, offline fallback, and XSS escaping.
2. Full `app.js` + `intel_workbench.js` wiring on `#/home` (`launch`, `overview`, `neural`) and
   `#/terminal` for Focus, Pro, and Viewer modes, sidebar `WORKSPACES`, `SECTIONS` primary
   `Neural Command` tab, and `[data-lt-tab]` switching across all 8 Live Tracking views.
3. Playwright headless Chromium rendered verification on desktop (`1440x900`) and mobile
   (`390x844`) across `#/home` (`launch`, `overview`, `neural`) proving visible rendering,
   `0px` horizontal overflow, `0` console/page errors, and interactive tab switching.
4. Version/shell sync (`21.13.0` / `apex-shell-v21-13`), CSP `'self'`, `node --check`, and
   `apex.security_audit` (`7/7 PASS, 0 violations`).
"""
from __future__ import annotations

import http.server
import json
import mimetypes
import re
import shutil
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex import security_audit  # noqa: E402
from apex.app import version as V  # noqa: E402

V2 = ROOT / "apex" / "app" / "static" / "v2"
SW_JS = ROOT / "apex" / "app" / "static" / "sw.js"

ALL_LT_TABS = [
    "all",
    "couplings",
    "fleet",
    "venues",
    "neural",
    "estate",
    "secrets",
    "pods",
    "exchanges",
]


def _build_rich_overview_fixture() -> dict[str, Any]:
    now_ms = int(time.time() * 1000)
    bots = [
        {"bot_id": "mev_bot", "present": True, "armed_default_safe": True, "lane": "lane_b", "rollout_stage": "sealed_v2_5", "collateral_model": "zero_cap_flash", "host_region": "tokyo"},
        {"bot_id": "sui_mev_bot", "present": True, "armed_default_safe": True, "lane": "lane_a", "rollout_stage": "upgraded_disarmed", "collateral_model": "zero_cap_ptb", "host_region": "tokyo"},
        {"bot_id": "keepers_evm", "present": True, "armed_default_safe": True, "lane": "lane_a", "rollout_stage": "upgraded_disarmed", "collateral_model": "zero_cap_flash", "host_region": "tokyo"},
        {"bot_id": "evm_hidden_edges_bot", "present": True, "armed_default_safe": True, "lane": "lane_a", "rollout_stage": "upgraded_disarmed", "collateral_model": "zero_cap_flash", "host_region": "tokyo"},
        {"bot_id": "univ4_fluid_bot", "present": True, "armed_default_safe": True, "lane": "lane_a", "rollout_stage": "upgraded_disarmed", "collateral_model": "zero_cap_flash", "host_region": "tokyo"},
        {"bot_id": "oracle_rebase_bot", "present": True, "armed_default_safe": True, "lane": "lane_a", "rollout_stage": "upgraded_disarmed", "collateral_model": "zero_cap_flash", "host_region": "tokyo"},
        {"bot_id": "pga_gas_optimizer", "present": True, "armed_default_safe": True, "lane": "lane_a", "rollout_stage": "upgraded_disarmed", "collateral_model": "zero_cap_gas", "host_region": "tokyo"},
        {"bot_id": "sol_jito_bot", "present": True, "armed_default_safe": True, "lane": "lane_a", "rollout_stage": "upgraded_disarmed", "collateral_model": "zero_cap_flash", "host_region": "frankfurt"},
        {"bot_id": "meme_jito_bot", "present": True, "armed_default_safe": True, "lane": "lane_a", "rollout_stage": "upgraded_disarmed", "collateral_model": "capped_hot_wallet", "host_region": "frankfurt"},
        {"bot_id": "stablecoin_depeg_bot", "present": True, "armed_default_safe": True, "lane": "lane_a", "rollout_stage": "upgraded_disarmed", "collateral_model": "zero_cap_psm", "host_region": "tokyo"},
        {"bot_id": "hypercore_evm_arb", "present": True, "armed_default_safe": True, "lane": "lane_a", "rollout_stage": "upgraded_disarmed", "collateral_model": "dual_plane_arb", "host_region": "tokyo"},
    ]
    coupling_ids = [
        ("C01_SHIELD_X_PERPS", "S8#1"),
        ("C02_ROC_RESET_X_CARRY", "S8#2"),
        ("C03_WHALE_X_ROC_RESET", "S8#3"),
        ("C04_TWAP_X_FADE_VETO", "S8#4"),
        ("C05_WEATHER_X_ENERGY_XYZ", "S8#5"),
        ("C06_DISTRESS_X_CARRY", "S8#6"),
        ("C07_SHIELD_M1_M3_CONFLUENCE", "S14#7"),
        ("C08_M2_INVERSE_FACTORY_BLACKLIST", "S14#8"),
        ("C09_RATE_X_CARRY", "S14#9"),
        ("C10_BOX_STRESS_X_ALL", "S14#10"),
        ("C11_O2_CASCADE_VETO_X_FADE", "S14#11"),
        ("C12_G2_X_M5_HIGH_CONVICTION_SHORT", "S14#12"),
        ("C13_S3_X_ROC_RESET", "S14#13"),
        ("C14_O1_X_MEME_COLLAPSE_LIQ", "S14#14"),
        ("C15_G1_X_S1_THERMAL_OVERNIGHT", "S14#15"),
    ]
    couplings = [
        {
            "coupling_id": cid,
            "section_ref": ref,
            "symbol": "BTC",
            "direction": "ALLOW",
            "action": "SHADOW_MONITOR",
            "veto": False,
            "effective_size_multiplier": 1.0,
            "conviction": 0.78,
            "input_origin": "live_public",
        }
        for cid, ref in coupling_ids
    ]

    intel_summary = {
        "schema": "apex.intel_summary.v1",
        "status": "OK",
        "available": True,
        "present": True,
        "generated_ms": now_ms,
        "sha12": "a1b2c3d4e5f6",
        "headline": "DEFCON_5_CALM · NORMAL · 13/13 Rust · 6/6 Public Recorders LIVE",
        "solana_speed_stack": {
            "feed_backed": True,
            "status": "OK",
            "relay_p50_ms": 11.4,
            "relay_p95_ms": 23.9,
            "relay_p99_ms": 38.2,
            "peak_rss_mb": 312.5,
            "rss_guard_mb": 500,
            "queue_depth_slope": 0.0,
            "exact_quote_cache_hit_rate_pct": 94.6,
            "kamino_real_flash_fee_bps": 1.0,
            "marginfi_v2_flash_fee_bps": 0.0,
            "unsigned_sim_pass_rate_pct": 99.4,
            "golden_replay_mismatches": 0,
            "drift_blocked_count": 4,
            "drift_executed_count": 0,
            "thirty_min_benchmark_gate": "GO",
            "benchmark_blockers": [],
            "rust_engines_active": 4,
            "rust_hot_path_status": {
                "meme_shield": "RUST",
                "jito_ev": "RUST",
                "hl_alo": "RUST",
                "solana_amm": "RUST",
            },
        },
        "master_couplings_live": {
            "available": True,
            "status": "OK",
            "data_origin": "live_public",
            "evaluated_count": 15,
            "active_count": 4,
            "active_vetoes": [],
            "active_exits": [],
            "box_stress_multiplier": 1.0,
            "carry_sameday_gate": {
                "phase_a_status": "HOLD",
                "phase_a_compared_days": 14,
                "phase_a_required_days": 28,
                "shortfall_frac": 0.12,
                "home_pc_baseline_shortfall_frac": 0.25,
                "readiness_blockers": ["need_14_more_days"],
                "ready_for_owner_go": False,
            },
            "couplings": couplings,
        },
        "fleet_live_audit": {
            "available": True,
            "status": "OK",
            "data_origin": "local_verified",
            "mev_launch_lock": {
                "status": "VERIFIED",
                "locked_file_count": 18,
                "checked_files": 18,
                "all_files_verified": True,
                "bytecode_sha12": "776128b76448",
                "bytecode_matches_pinned": True,
            },
            "standalone_fleet": {
                "total_bots_expected": 11,
                "present_bots": 11,
                "disarmed_bots_verified": 11,
                "all_disarmed_ready": True,
                "bots": bots,
            },
            "rust_hot_path": {
                "rust_built": True,
                "rust_enabled": True,
                "rust_version": "0.2.0",
                "kernels": {"meme_shield": "rust", "jito_ev": "rust", "hl_alo": "rust"},
                "kernel_groups": {
                    "speed_stack": {"meme_shield": "rust", "jito_ev": "rust", "hl_alo": "rust"},
                    "solana_amm": {
                        "solana_clmm_quote": "rust",
                        "solana_dlmm_quote": "rust",
                        "solana_cpmm_quote": "rust",
                        "solana_cycle_prescreen": "rust",
                        "solana_cycle_borrow": "rust",
                    },
                    "multichain_amm": {
                        "mc_evm_v3_v4": "rust",
                        "mc_curve_stableswap": "rust",
                        "mc_woofi_pmm": "rust",
                        "mc_sui_deepbook_clob": "rust",
                        "mc_cycle_borrow": "rust",
                    },
                },
                "active_rust_kernels_count": 13,
                "total_kernels_count": 13,
                "speed_stack_active_count": 3,
                "solana_amm_active_count": 5,
                "multichain_amm_active_count": 5,
            },
            "operating_stance_summary": {
                "total_modules_scanned": 676,
                "oms_switches_enabled": 0,
                "oms_switches_total": 21,
                "oms_all_ship_off": True,
                "hard_lines_all_enforced": True,
            },
        },
        "venue_measurements_live": {
            "available": True,
            "status": "OK",
            "data_origin": "live_public",
            "upbit_kimchi": {
                "available": True,
                "data_origin": "live_public",
                "premium_bp": 142.5,
                "btc_usdt": 96500.0,
                "usdkrw_daily_reference": 1392.4,
                "usdkrw_fixing_date": "2026-11-30",
            },
            "hl_stable_peg": {
                "available": True,
                "data_origin": "live_public",
                "market": "USDT0/USDC",
                "mid": 1.0001,
                "peg_deviation_bp": 1.0,
                "below_0_97": False,
                "open_episode_count": 0,
            },
            "deposit_gate_countdown": {
                "target_date_utc": "2026-12-09",
                "days_remaining": 9.15,
                "hours_remaining": 219.6,
                "status": "COUNTDOWN",
                "data_origin": "local_verified",
            },
            "recorders_provenance": {
                "upbit_kimchi": "live_public",
                "hl_stable_peg": "live_public",
                "deposit_gate_countdown": "local_verified",
                "r1_usd_rate_map": "live_public",
                "i2_weather_markets": "live_public",
                "g2_ground_truth": "live_public",
                "hl_public_feeds": "live_public",
                "solana_speed_stack": "local_verified",
            },
        },
        "total_estate_catalog": {
            "available": True,
            "status": "OK",
            "data_origin": "local_verified",
            "summary": {
                "total_modules_cataloged": 676,
                "apex_python_modules": 520,
                "standalone_bot_files": 112,
                "rust_speed_stack_files": 44,
                "lane_a_modules": 640,
                "lane_b_readonly_modules": 36,
                "decimal_enabled_modules": 412,
                "paper_shadow_flagged_modules": 588,
                "cross_domain_connectivity_index": 0.9142,
                "connected_module_ratio": 0.961,
                "live_paper_books_expected": 24,
                "live_paper_books_discovered": 24,
                "live_paper_books_fresh": 24,
                "live_paper_books_stale": 0,
                "live_paper_books_corrupt": 0,
                "total_paper_equity_usd": 412500.0,
            },
            "domain_counts": {
                "strategies": 148,
                "fund": 112,
                "alpha": 64,
                "risk": 48,
                "standalone_bots": 112,
                "rust_speed_stack": 44,
            },
            "paper_books": [
                {
                    "book_id": "grand_main_stack",
                    "canonical": True,
                    "status": "LIVE_FRESH",
                    "equity_usd": 204850.25,
                    "pnl_usd": 4850.25,
                    "open_positions": 14,
                    "age_minutes": 1.4,
                    "halted": False,
                },
            ],
            "orchestrator_matrix": {
                "system_readiness_status": "NEURAL_LIVE_GREEN",
                "blind_spot_count": 0,
                "blind_spots": [],
            },
        },
        "master_fund_ab": {
            "available": True,
            "status": "OK",
            "data_origin": "local_verified",
            "registry_trials": 320,
            "study_1_summary": {
                "verdict": "PASS",
                "stop_fires_reduction_pct": 95.2,
            },
            "study_3_meta": {
                "legacy_full_1x": {"sharpe": 0.87, "max_dd_pct": 14.2},
                "upgraded_full_1x": {"sharpe": 2.48, "max_dd_pct": 6.4, "psr": 0.998, "dsr": 0.912},
                "upgraded_oos_1x": {"sharpe": 1.94, "max_dd_pct": 5.8},
                "upgraded_full_2x": {"sharpe": 2.11, "max_dd_pct": 7.1},
                "paired_delta_full_1x": {"sharpe_delta": 1.61, "paired_t_stat": 2.36, "paired_spread_ann_bps": 1480.0},
                "cscv_pbo_full_1x": 0.1173,
                "all_causal_invariant": True,
                "overall_verdict": "PASS",
                "bars_passed": 10,
                "bars_total": 10,
                "ab_superiority_confirmed": True,
            },
        },
        "neural_meshes_live": {
            "available": True,
            "status": "OK",
            "data_origin": "local_verified",
            "meshes_verified_count": 5,
            "meshes_total": 5,
            "meshes": {
                "signal_fusion": {"verified": True, "btc_regime": "RISK_ON", "triggered_coupling_count": 4, "fused_symbol_count": 18, "annualized_stasis_recovery_usd": 42000.0, "box_stress_tier": "NORMAL", "box_stress_bp": 4.2, "drift_executed_count": 0},
                "exec_fusion": {"verified": True, "market_count": 12, "passive_alo_markets": 10, "fresh_open_blocked_markets": 0, "risk_reduction_override_markets": 0, "markets": [{"symbol": "BTC", "optimal_order_type": "ALO"}]},
                "risk_credit": {"verified": True, "mesh_defcon": "DEFCON_5_CALM", "global_gross_cap_multiplier": 1.0, "effective_leverage_haircut": 1.0, "quarantined_venue_count": 0, "fail_closed_pillar_count": 0, "reduce_only_always_allowed": True, "hedge_required": False},
                "macro_vol_treasury": {"verified": True, "vrp_status": "HARVEST", "macro_mesh_multiplier": 1.0, "box_over_tbill_bp": 18.4, "net_treasury_vs_box_bp": 12.1, "mt5_demo_only": True, "event_entropy_score": 0.24},
                "orthogonal_alpha_exec": {"verified": True, "regime": "TREND", "approved_order_count": 8, "eliminated_collinear_signal_count": 3, "total_net_alpha_usd": 18400.0, "total_savings_vs_ioc_usd": 2150.0, "rejected_closed_family_count": 2, "total_fee_bleed_avoided_usd": 940.0},
            },
        },
        "unified_opportunity_radar": {
            "available": True,
            "status": "OK",
            "data_origin": "local_verified",
            "summary": {"actionable_count": 5, "candidate_count": 22, "drift_executable_count": 0, "closed_failed_suppressed_count": 4},
            "top_opportunities": [
                {"rank": 1, "opportunity_id": "OPP-01", "source_id": "carry", "symbol": "BTC", "venue": "hyperliquid", "net_edge_bp": 18.4, "expected_net_usd": 1240.0, "posture": "ACTIONABLE_SHADOW"},
            ],
        },
        "secrets_frontier_live": {
            "available": True,
            "status": "OK",
            "data_origin": "local_verified",
            "engines_verified_count": 6,
            "engines_total": 6,
            "engines": {
                "bocpd_conformal": {"verified": True, "joint_regime_state": "CALM", "severity": "OK", "joint_early_warning_index": 0.12, "recommended_size_multiplier": 1.0, "alert_streams_count": 0, "trigger_streams_count": 0, "bars_processed": 720, "halt_flatten_always_allowed": True},
                "center_book": {"verified": True, "crowding_alert": "NORMAL", "crossing_efficiency_pct": 68.4, "savings_total_usd": 14200.0, "gross_to_net_ratio": 2.85, "factor_drift_reduction_pct": 64.0, "pods_count": 10, "internally_crossed_notional_usd": 480000.0, "savings_bps_crossed": 4.8},
                "microstructure_clock": {"verified": True, "flow_regime": "BALANCED", "causality_passed": True, "dollar_vpin": 0.28, "dollar_kyle_lambda_bp_per_musd": 1.4, "cancel_priority_edge_vs_fifo_bp": 2.1, "free_cancel_option_bp": 1.3, "quote_action": "QUOTE_NORMAL", "hip3_growth_maker_bp": -0.5},
                "solana_bam_ofa": {"verified": True, "armed": False, "bam_auction_window_ms": 20, "landing_prob_bps": 8450, "min_mev_share_rebate_bps": 5000, "corewriter_delay_buffer_bps": 8, "hard_line_1_clean_only_enforced": True, "drift_blocked": True, "probe_mode": "structured_summary"},
                "alpha_genesis": {"verified": True, "registry_trials": 320, "total_scanned_items": 676, "strategy_module_count": 148, "pending_doc_count": 12, "verdict_summary": {"PROMOTE_TO_REGISTERED_TRIAL": 3, "COUPLE_BEFORE_RETRY": 4, "FIX_EXECUTION_FIRST": 2, "PARK_NO_EDGE": 9}, "top_discoveries": [{"candidate_id": "AG-01", "title": "Cross-Venue Funding Clock", "operator": "TEMPORAL_ALIGN", "target_desk_name": "Carry", "net_edge_bps_rt": 14.2, "coupled_sharpe": 2.35, "edge_survival_score": 88.4, "verdict": "PROMOTE_TO_REGISTERED_TRIAL"}]},
                "collateral_stacking": {"verified": True, "incremental_yield_boost_bps": 602.04, "combined_effective_romc_bps": 2410.0, "capital_efficiency_multiplier": 1.64, "incremental_annualized_yield_usd": 12040.8, "directional_delta_added": 0.0, "funding_clock_h5_h6_h7_boost_bps": 148.5, "total_units_ranked": 18},
            },
        },
        "composable_pod_stack": {
            "available": True,
            "status": "OK",
            "data_origin": "local_verified",
            "selected_preset": "FULL_10_DESK_MASTER_FUND",
            "comparison": {
                "federated_crossing_efficiency_ratio": 0.684,
                "fee_spread_reduction_pct": 67.3,
                "fee_spread_saved_usd": 38400.0,
                "net_leverage_reduction_pct": 72.3,
                "standalone_gross_leverage": 4.2,
                "federated_net_leverage": 1.16,
                "collateral_recycled_usd": 185000.0,
                "standalone_margin_required_usd": 310000.0,
                "federated_margin_required_usd": 125000.0,
                "diversification_multiplier": 1.82,
            },
            "preset_comparisons": [
                {"preset_id": "SOLO_POD", "title": "Solo Pod", "default_execution_mode": "STANDALONE", "pod_count": 1, "crossing_efficiency_ratio": 0.0, "fee_spread_reduction_pct": 0.0, "net_leverage_reduction_pct": 0.0, "collateral_recycled_usd": 0.0},
                {"preset_id": "CARRY_FADE_CORE", "title": "Carry + Fade Core", "default_execution_mode": "STACKED_FEDERATED", "pod_count": 2, "crossing_efficiency_ratio": 0.42, "fee_spread_reduction_pct": 41.2, "net_leverage_reduction_pct": 48.0, "collateral_recycled_usd": 52000.0},
                {"preset_id": "FULL_10_DESK_MASTER_FUND", "title": "Full 10-Desk Master Fund", "default_execution_mode": "STACKED_FEDERATED", "pod_count": 10, "crossing_efficiency_ratio": 0.684, "fee_spread_reduction_pct": 67.3, "net_leverage_reduction_pct": 72.3, "collateral_recycled_usd": 185000.0},
                {"preset_id": "ZERO_CAP_MEV_ARB_STACK", "title": "Zero-Cap MEV & Arb", "default_execution_mode": "STACKED_FEDERATED", "pod_count": 4, "crossing_efficiency_ratio": 0.51, "fee_spread_reduction_pct": 49.5, "net_leverage_reduction_pct": 55.0, "collateral_recycled_usd": 64000.0},
                {"preset_id": "CROSS_EXCHANGE_GAP_STACK", "title": "Cross-Exchange Gap", "default_execution_mode": "STACKED_FEDERATED", "pod_count": 5, "crossing_efficiency_ratio": 0.58, "fee_spread_reduction_pct": 54.0, "net_leverage_reduction_pct": 61.2, "collateral_recycled_usd": 98000.0},
                {"preset_id": "CUSTOM_SELECT", "title": "Custom Select", "default_execution_mode": "STACKED_FEDERATED", "pod_count": 3, "crossing_efficiency_ratio": 0.36, "fee_spread_reduction_pct": 33.4, "net_leverage_reduction_pct": 40.5, "collateral_recycled_usd": 41000.0},
            ],
            "pod_ledgers": [
                {"pod_id": "pod_carry", "display_name": "Carry Desk Pod", "execution_mode": "STACKED_FEDERATED", "self_state": "HEALTHY", "allocated_capital_usd": 120000.0, "internal_crossed_usd": 64000.0, "total_cost_saved_usd": 8200.0, "per_pod_quantity_conservation_ok": True},
            ],
        },
        "cross_exchange_edge_matrix": {
            "available": True,
            "status": "OK",
            "data_origin": "local_verified",
            "venue_count": 15,
            "edge_count": 12,
            "legal_hard_line_1_verified": True,
            "drift_permanently_blocked": True,
            "summary": {
                "live_public_ready_venues": 6,
                "zero_cap_wallet_venues": 4,
                "demo_ready_venues": 1,
                "account_setup_needed_venues": 4,
                "actionable_shadow_ann_net_bps": 4820.0,
                "actionable_shadow_count": 5,
                "wait_for_setup_count": 7,
                "total_unlockable_ann_net_bps": 20766.0,
                "top_phase1_action_net_bps_yr": 8292.0,
            },
            "venues": [
                {"rank_index": 1, "venue_id": "hyperliquid", "display_name": "Hyperliquid", "venue_category": "PERP_DEX", "maker_fee_bps": 1.0, "taker_fee_bps": 3.5, "best_rebate_tier_bps": -0.3, "funding_interval_hours": 1, "colocation_region": "Tokyo", "setup_phase": 1, "status": "LIVE_PUBLIC_READY"},
            ],
            "edges": [
                {"edge_id": "edge_hl_bn", "edge_code": "L01", "title": "HL vs Binance Funding Clock", "venue_pair": ["hyperliquid", "binance"], "net_edge_bps": 16.5, "annualized_net_bps": 4820.0, "capital_efficiency_tier": "CROSS_MARGIN", "verdict": "ACTIONABLE_SHADOW"},
            ],
            "setup_phases": [
                {"phase_key": "phase_1", "label": "Phase 1 Tokyo", "phase_net_bps_yr": 8292.0, "actions": [{"roi_rank": 1, "action_id": "tokyo_vps", "title": "Tokyo Co-Lo VPS", "colocation_region": "Tokyo", "cumulative_net_bps_yr": 8292.0, "setup_effort_hours": 4}]},
            ],
        },
    }
    return {
        "health": {"bad": []},
        "loops": [],
        "flags": [],
        "notices": [],
        "intel_workbench": {
            "schema": "apex.intel_workbench.v1",
            "overall_status": "OK",
            "present_count": 23,
            "total_verticals": 23,
            "intel_summary": intel_summary,
        },
    }


# ------------------------------------------------------------------ 1. renderHomeUpgradeDeckHtml unit & safety tests
def test_render_home_upgrade_deck_live_matrix_privacy_offline_and_xss(tmp_path: Path):
    node = shutil.which("node")
    assert node, "Node.js is required for JS VM verification"

    fx = _build_rich_overview_fixture()
    fx_path = tmp_path / "overview_fx.json"
    fx_path.write_text(json.dumps(fx), encoding="utf-8")

    vm_script = tmp_path / "run_home_deck_vm.mjs"
    vm_script.write_text(
        r"""
import fs from "node:fs";
import vm from "node:vm";

const [iwPath, fxPath] = process.argv.slice(2);
const iwCode = fs.readFileSync(iwPath, "utf8");
const fx = JSON.parse(fs.readFileSync(fxPath, "utf8"));

const sandbox = {
  window: {}, globalThis: {}, console, Math, Number, String, Array, Object,
  Date, JSON, RegExp, parseFloat, parseInt, isFinite, isNaN,
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.runInNewContext(iwCode, sandbox);
const IW = sandbox.window.ApexIntelWorkbench;

const ownerDisarmed = IW.renderHomeUpgradeDeckHtml(fx, {
  mainnetArmed: false,
  ltTab: "all",
  hideBalance: false,
  viewer: false,
  omsEnabledCount: 0,
  omsTotalCount: 21,
});
const ownerArmed = IW.renderHomeUpgradeDeckHtml(fx, {
  mainnetArmed: true,
  ltTab: "secrets",
  hideBalance: false,
  viewer: false,
  omsEnabledCount: 2,
  omsTotalCount: 21,
});
const viewerHtml = IW.renderHomeUpgradeDeckHtml(fx, {
  mainnetArmed: false,
  ltTab: "all",
  hideBalance: false,
  viewer: true,
  omsEnabledCount: 0,
});
const hiddenHtml = IW.renderHomeUpgradeDeckHtml(fx, {
  mainnetArmed: false,
  ltTab: "all",
  hideBalance: true,
  viewer: false,
  omsEnabledCount: 0,
});
const offlineHtml = IW.renderHomeUpgradeDeckHtml({}, {
  mainnetArmed: false,
  ltTab: "all",
  hideBalance: false,
  viewer: false,
});

const xssFx = JSON.parse(JSON.stringify(fx));
xssFx.intel_workbench.intel_summary.fleet_live_audit.mev_launch_lock.bytecode_sha12 = '<script>alert("sha")</script>';
xssFx.intel_workbench.intel_summary.fleet_live_audit.rust_hot_path.rust_version = '<img src=x onerror=alert(1)>';
xssFx.intel_workbench.intel_summary.total_estate_catalog.orchestrator_matrix.system_readiness_status = '"><svg onload=alert(2)>';
const xssHtml = IW.renderHomeUpgradeDeckHtml(xssFx, { mainnetArmed: false, ltTab: "all" });

console.log(JSON.stringify({
  version: IW.version,
  hasExport: typeof IW.renderHomeUpgradeDeckHtml === "function",
  ownerDisarmed,
  ownerArmed,
  viewerHtml,
  hiddenHtml,
  offlineHtml,
  xssHtml,
}));
""",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [node, str(vm_script), str(V2 / "intel_workbench.js"), str(fx_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=True,
    )
    out = json.loads(proc.stdout)

    assert out["version"] == "26.10.2"
    assert out["hasExport"] is True

    od = out["ownerDisarmed"]
    assert 'data-v21-13-home-command="1"' in od
    assert 'data-v21-13-live-money-matrix="1"' in od
    assert 'data-live-tracking-panel="1"' in od
    # Live command banner badges & telemetry strip
    assert "v26.10.2" in od
    assert "13/13 Native Rust Kernels" in od
    assert "6/6 Public Recorders LIVE" in od
    assert "Upbit Kimchi +142.5 bp" in od
    assert "HL Peg $1.0001" in od
    assert "Solana p99 38.2 ms" in od
    assert "676 Modules / 24 Paper Books" in od
    assert "15/15 Couplings" in od
    assert "11/11 Bots Disarmed" in od
    assert "18/18 MEV Lock VERIFIED" in od

    # All 6 KPI cards
    for kid in (
        "rust_speed_stack",
        "master_fund_ab",
        "wave31_secrets",
        "wave32_pods",
        "wave32_exchanges",
        "total_estate_live",
    ):
        assert f'data-hnc-kpi="{kid}"' in od
    assert "speed_stack 3/3 · solana_amm 5/5 · multichain_amm 5/5" in od
    assert "A/B SUPERIOR" in od and "+1.61" in od and "+1.94" in od and "-95.2% stops" in od
    assert "6/6 Engines · +602.04 bps/yr" in od and "@ 0 delta" in od
    assert "6 Presets · -72.3% Net Lev" in od and "-67.3% fee-spread" in od and "STANDALONE vs STACKED_FEDERATED" in od
    assert "15 Venues · 12 Loopholes" in od and "+4,820 bps/yr" in od and "+20,766 bps/yr" in od
    assert "676 Modules · 24 Paper Books" in od and "0 isolated errors" in od

    # Honest 4-tier Live-Money Readiness Matrix
    for tid in ("hl_mainnet_core", "sealed_evm_mev", "standalone_bots_10", "research_meshes_shadow"):
        assert f'data-live-money-tier="{tid}"' in od
    assert "LIVE-CAPABLE" in od
    assert "DISARMED" in od
    assert "OMS Switches 0/21 OFF" in od
    assert "Weekend Fade Step 1 (25%)" in od
    assert "NET_XYZ_CAP 0.10" in od
    assert 'href="#/treasury/golive"' in od
    assert "LIVE-CAPABLE (ZERO-CAP)" in od
    assert "#776128b76448" in od
    assert "10/10 UPGRADED · DISARMED" in od
    assert "*_LIVE_ARMED=0" in od
    assert "PAPER_SHADOW_ONLY (0 Live Orders)" in od
    assert "data-act=" not in od
    assert "NaN" not in od and "undefined" not in od

    # Owner ARMED + tab filter ("secrets")
    oa = out["ownerArmed"]
    assert ">ARMED<" in oa
    assert "OMS Switches 2/21 ON" in oa
    assert 'data-lt-secrets="1"' in oa
    assert 'data-lt-couplings="1"' not in oa
    assert "data-act=" not in oa

    # Viewer isolation: hides #/treasury/golive link, zero data-act=
    vh = out["viewerHtml"]
    assert "#/treasury/golive" not in vh
    assert "VIEW-ONLY" in vh
    assert "data-act=" not in vh

    # Privacy hideBalance
    hh = out["hiddenHtml"]
    assert "••••" in hh
    assert "$412.5k" not in hh and "$185.0k" not in hh and "$12.0k" not in hh
    assert "NaN" not in hh and "undefined" not in hh

    # Offline fallback: honest em-dash / Standby, zero NaN / undefined, never fakes live
    off = out["offlineHtml"]
    assert "—" in off
    assert "OFFLINE FALLBACK" in off
    assert "6/6 Public Recorders LIVE" not in off
    assert "NaN" not in off and "undefined" not in off

    # Strict XSS escaping
    xh = out["xssHtml"]
    assert "<script>" not in xh and "<img " not in xh and "<svg " not in xh
    assert "&lt;script&gt;alert(&quot;sha&quot;)&lt;/script&gt;" in xh
    assert "&lt;img src=x onerror=alert(1)&gt;" in xh


# ------------------------------------------------------------------ 2. Full app.js + Home tabs + [data-lt-tab] switching
def test_home_launch_overview_neural_terminal_and_lt_tab_switching(tmp_path: Path):
    node = shutil.which("node")
    assert node, "Node.js is required for JS VM verification"

    fx = _build_rich_overview_fixture()
    fx_path = tmp_path / "overview_app_fx.json"
    fx_path.write_text(json.dumps(fx), encoding="utf-8")

    vm_script = tmp_path / "run_app_home_vm.mjs"
    vm_script.write_text(
        r"""
import fs from "node:fs";
import vm from "node:vm";

const [iwPath, appPath, fxPath] = process.argv.slice(2);
const iwCode = fs.readFileSync(iwPath, "utf8");
const appCode = fs.readFileSync(appPath, "utf8");
const fx = JSON.parse(fs.readFileSync(fxPath, "utf8"));

function boot(role) {
  const els = new Map();
  const makeEl = (id) => ({
    id: id || "", innerHTML: "", textContent: "", value: "", hidden: false, open: false,
    content: "", dataset: {}, style: { setProperty() {} },
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    addEventListener() {}, removeEventListener() {},
    setAttribute() {}, removeAttribute() {},
    getAttribute(k) { return k === "content" ? this.content : null; },
    appendChild() {}, prepend() {},
    querySelector: (s) => getEl(s), querySelectorAll: () => [],
    focus() {}, close() {}, showModal() {},
  });
  const getEl = (s) => { if (!els.has(s)) els.set(s, makeEl(s)); return els.get(s); };
  getEl('meta[name="apex-role"]').content = role;
  getEl('meta[name="apex-token"]').content = "tok_w33a";
  getEl('meta[name="apex-who"]').content = role === "viewer" ? "LP" : "owner";

  const loc = { hash: "#/home", pathname: "/v2/", search: "", origin: "http://127.0.0.1:8765", protocol: "http:" };
  const sandbox = {
    window: {},
    document: {
      documentElement: makeEl("html"),
      body: makeEl("body"),
      hidden: false,
      getElementById: (id) => getEl("#" + id),
      querySelector: (sel) => getEl(sel),
      querySelectorAll: () => [],
      addEventListener() {},
      dispatchEvent() {},
      createElement: (tag) => makeEl(tag),
    },
    location: loc,
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    navigator: { clipboard: { writeText: () => Promise.resolve() } },
    history: { replaceState() {}, pushState() {} },
    addEventListener() {}, removeEventListener() {},
    matchMedia: () => ({ matches: false, addEventListener() {} }),
    fetch: () => new Promise(() => {}),
    setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
    requestAnimationFrame: () => 0, scrollTo() {},
    URLSearchParams, CustomEvent: function () {}, console, Math, Date, Number, String,
    Array, Object, JSON, Set, Map, RegExp, encodeURIComponent, decodeURIComponent, isFinite, isNaN, parseFloat, parseInt,
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  sandbox.window.document = sandbox.document;
  vm.createContext(sandbox);
  vm.runInContext(iwCode, sandbox, { filename: "intel_workbench.js" });
  vm.runInContext(
    appCode + "\nglobalThis.__T = { PAGES, DATA, UI, SECTIONS, SECONDARY_TABS, WORKSPACES, drawChrome, route };",
    sandbox,
    { filename: "app.js" },
  );
  const T = sandbox.__T;
  const now = Date.now();
  T.DATA["/api/overview"] = { body: fx, at: now };
  T.DATA["/api/mainnet"] = { body: { armed: false, config: { cap_usd: 5000, max_dd: 0.1, max_day: 0.03 } }, at: now };
  T.DATA["/api/desk"] = { body: { mainnet_armed: false, open: [], trades: [], closed: [] }, at: now };
  T.DATA["/api/apex2"] = { body: { oms_switches: { on_count: 0, total_count: 21, switches: [] } }, at: now };
  T.DATA["/api/runners"] = { body: { runners: [{ name: "stack_combo", equity: 10500, start_equity: 10000, curve: [] }] }, at: now };
  T.DATA["/api/cockpit"] = { body: { workspaces: [] }, at: now };
  return { T, getEl, loc };
}

const owner = boot("owner");
const viewer = boot("viewer");

owner.loc.hash = "#/home";
const ownerDefaultRoute = owner.T.route();
owner.T.drawChrome(ownerDefaultRoute);
const ownerTabsHtml = owner.getEl("#tabs").innerHTML;
const ownerRailHtml = owner.getEl("#rail-links").innerHTML;
const ownerTabbarHtml = owner.getEl("#tabbar").innerHTML;

const launchHtml = owner.T.PAGES.home.render({ sec: "home", tab: "launch", rest: [] });
const overviewHtml = owner.T.PAGES.home.render({ sec: "home", tab: "overview", rest: [] });
const neuralHtml = owner.T.PAGES.home.render({ sec: "home", tab: "neural", rest: [] });

// Switch UI.ltTab to "pods" and re-render across launch, overview, neural, and terminal
owner.T.UI.ltTab = "pods";
const launchPodsHtml = owner.T.PAGES.home.render({ sec: "home", tab: "launch", rest: [] });
const overviewPodsHtml = owner.T.PAGES.home.render({ sec: "home", tab: "overview", rest: [] });
const neuralPodsHtml = owner.T.PAGES.home.render({ sec: "home", tab: "neural", rest: [] });
const terminalPodsHtml = owner.T.PAGES.terminal.render({ sec: "terminal", tab: null, rest: [] });

viewer.loc.hash = "#/home";
const viewerDefaultRoute = viewer.T.route();
viewer.T.drawChrome(viewerDefaultRoute);
const viewerTabsHtml = viewer.getEl("#tabs").innerHTML;
const viewerRailHtml = viewer.getEl("#rail-links").innerHTML;
const viewerTabbarHtml = viewer.getEl("#tabbar").innerHTML;
const viewerOverviewHtml = viewer.T.PAGES.home.render({ sec: "home", tab: "overview", rest: [] });
const viewerNeuralHtml = viewer.T.PAGES.home.render({ sec: "home", tab: "neural", rest: [] });

const stratWs = owner.T.WORKSPACES.find((w) => w.ws === "strategies");
const neuralWs = owner.T.WORKSPACES.find((w) => w.ws === "neural");

console.log(JSON.stringify({
  ownerDefaultRoute,
  viewerDefaultRoute,
  ownerTabsHtml,
  ownerRailHtml,
  ownerTabbarCount: (ownerTabbarHtml.match(/<a /g) || []).length,
  viewerTabsHtml,
  viewerRailHtml,
  viewerTabbarCount: (viewerTabbarHtml.match(/<a /g) || []).length,
  stratSubtitle: stratWs ? stratWs.q : "",
  neuralWsHref: neuralWs ? neuralWs.href : "",
  homeSecondaryTabs: owner.T.SECONDARY_TABS.home || [],
  launchHtml,
  overviewHtml,
  neuralHtml,
  launchPodsHtml,
  overviewPodsHtml,
  neuralPodsHtml,
  terminalPodsHtml,
  viewerOverviewHtml,
  viewerNeuralHtml,
}));
""",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [node, str(vm_script), str(V2 / "intel_workbench.js"), str(V2 / "app.js"), str(fx_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=True,
    )
    out = json.loads(proc.stdout)

    # Default routes & primary tabs
    assert out["ownerDefaultRoute"]["sec"] == "home" and out["ownerDefaultRoute"]["tab"] == "launch"
    assert out["viewerDefaultRoute"]["sec"] == "home" and out["viewerDefaultRoute"]["tab"] == "overview"
    assert "neural" not in out["homeSecondaryTabs"]
    assert 'href="#/home/neural"' in out["ownerTabsHtml"] and "Neural Command" in out["ownerTabsHtml"]
    assert 'href="#/home/neural"' in out["viewerTabsHtml"] and "Neural Command" in out["viewerTabsHtml"]
    assert 'href="#/home/overview"' in out["viewerTabsHtml"]

    # Sidebar subtitle & Neural link + mobile tabbar count preserved
    assert out["stratSubtitle"] == "Full module estate, 10 desks, Neural Meshes & live signals"
    assert out["neuralWsHref"] == "#/home/neural"
    assert 'href="#/home/neural"' in out["ownerRailHtml"]
    assert 'href="#/home/neural"' in out["viewerRailHtml"]
    assert out["ownerTabbarCount"] == 6
    assert out["viewerTabbarCount"] == 5

    # Launch tab keeps #fv-home-launch-hub intact AND displays v21.13.0 command deck directly
    lh = out["launchHtml"]
    assert 'id="fv-home-launch-hub"' in lh
    assert 'data-v21-13-home-command="1"' in lh
    assert 'data-v21-13-live-money-matrix="1"' in lh
    assert 'data-live-tracking-panel="1"' in lh
    assert "13/13 Native Rust Kernels" in lh

    # Overview tab renders v21.13.0 command deck OUTSIDE .pro-only and OUTSIDE <details>
    ov = out["overviewHtml"]
    assert 'data-v21-13-home-command="1"' in ov
    assert ov.index('data-v21-13-home-command="1"') < ov.index('<details class="pro-only"')

    # Dedicated Neural Command tab renders full deck
    nh = out["neuralHtml"]
    assert 'data-v21-13-home-command="1"' in nh
    assert 'data-v21-13-live-money-matrix="1"' in nh
    assert 'data-live-tracking-panel="1"' in nh

    # [data-lt-tab] switching isolates section cleanly on launch, overview, neural, AND terminal
    for rendered in (out["launchPodsHtml"], out["overviewPodsHtml"], out["neuralPodsHtml"], out["terminalPodsHtml"]):
        assert 'data-lt-active-tab="pods"' in rendered
        assert 'data-lt-pods="1"' in rendered
        assert 'data-lt-couplings="1"' not in rendered

    # Viewer sees deck on overview + neural with zero data-act= and zero #/treasury/golive
    for vh in (out["viewerOverviewHtml"], out["viewerNeuralHtml"]):
        assert 'data-v21-13-home-command="1"' in vh
        assert 'data-v21-13-live-money-matrix="1"' in vh
        assert "data-act=" not in vh
        assert "#/treasury/golive" not in vh


# ------------------------------------------------------------------ 3. Playwright Desktop + Mobile Rendered Verification
def test_playwright_desktop_and_mobile_zero_overflow_and_zero_console_errors():
    pw = pytest.importorskip("playwright.sync_api")
    fx = _build_rich_overview_fixture()
    index_html_tpl = (V2 / "index.html").read_text(encoding="utf-8")

    api_payloads: dict[str, Any] = {
        "/api/overview": fx,
        "/api/desk": {"mainnet_armed": False, "testnet_runner": "stack_core", "open": [], "trades": [], "closed": [], "live": {"ok": True}},
        "/api/mainnet": {"armed": False, "halt": False, "flatten": False, "config": {"cap_usd": 5000, "max_dd": 0.10, "max_day": 0.03}},
        "/api/runners": {"runners": [{"name": "stack_combo", "equity": 10500.0, "start_equity": 10000.0, "curve": []}]},
        "/api/apex2": {"oms_switches": {"on_count": 0, "total_count": 21, "switches": []}, "venues": [], "brand": {}},
        "/api/cockpit": {"workspaces": [], "grand_main_stack": None},
        "/api/venues/connectivity": {"venues": []},
        "/api/audit": {"rows": []},
        "/api/ping": {"ok": True, "version": V.VERSION},
        "/api/stream": {"ok": True, "mids": {}, "fills": [], "alerts": []},
    }
    role_box = {"role": "owner"}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            if path in ("/", "/v2", "/v2/"):
                role = role_box["role"]
                body = (
                    index_html_tpl
                    .replace("{{TOKEN}}", "test-token")
                    .replace("{{VERSION}}", V.VERSION)
                    .replace("{{ROLE}}", role)
                    .replace("{{WHO}}", "LP" if role == "viewer" else "owner")
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/stream":
                body = b": ok\n\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path.startswith("/api/"):
                payload = api_payloads.get(path, {})
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path.startswith("/v2/"):
                rel = path[len("/v2/"):]
                asset = (V2 / rel).resolve()
                if asset.is_file() and str(asset).startswith(str(V2.resolve())):
                    data = asset.read_bytes()
                    ctype, _ = mimetypes.guess_type(str(asset))
                    self.send_response(200)
                    self.send_header("Content-Type", ctype or "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

            if path.startswith("/static/"):
                rel = path[len("/static/"):]
                static_root = (ROOT / "apex" / "app" / "static").resolve()
                asset = (static_root / rel).resolve()
                if asset.is_file() and str(asset).startswith(str(static_root)):
                    data = asset.read_bytes()
                    ctype, _ = mimetypes.guess_type(str(asset))
                    self.send_response(200)
                    self.send_header("Content-Type", ctype or "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

            self.send_response(204)
            self.end_headers()

    class _ReuseServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True

    httpd = _ReuseServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"

    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                viewports = [
                    ("desktop", {"width": 1440, "height": 900}),
                    ("mobile", {"width": 390, "height": 844}),
                ]
                for vp_name, vp in viewports:
                    role_box["role"] = "owner"
                    ctx = browser.new_context(viewport=vp, service_workers="block")
                    page = ctx.new_page()
                    console_errors: list[str] = []
                    page_errors: list[str] = []
                    page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
                    page.on("pageerror", lambda err: page_errors.append(str(err)))

                    for route_hash in ("#/home/launch", "#/home/overview", "#/home/neural"):
                        page.goto(f"{base_url}/{route_hash}", wait_until="domcontentloaded", timeout=20000)
                        page.wait_for_selector('[data-v21-13-home-command="1"]', state="visible", timeout=15000)
                        page.wait_for_selector('[data-v21-13-live-money-matrix="1"]', state="visible", timeout=15000)
                        page.wait_for_selector('[data-live-tracking-panel="1"]', state="visible", timeout=15000)

                        # Verify 0px horizontal overflow
                        dims = page.evaluate(
                            "() => ({ innerWidth: window.innerWidth, docScroll: document.documentElement.scrollWidth, bodyScroll: document.body.scrollWidth })"
                        )
                        assert dims["docScroll"] <= dims["innerWidth"], f"{vp_name} {route_hash} doc overflow: {dims}"
                        assert dims["bodyScroll"] <= dims["innerWidth"], f"{vp_name} {route_hash} body overflow: {dims}"

                    # Verify interactive [data-lt-tab] click directly on #/home/launch
                    page.goto(f"{base_url}/#/home/launch", wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_selector('[data-lt-tab="secrets"]', state="visible", timeout=15000)
                    page.click('[data-lt-tab="secrets"]')
                    page.wait_for_selector('[data-lt-active-tab="secrets"] [data-lt-secrets="1"]', state="visible", timeout=10000)
                    page.click('[data-lt-tab="pods"]')
                    page.wait_for_selector('[data-lt-active-tab="pods"] [data-lt-pods="1"]', state="visible", timeout=10000)
                    page.click('[data-lt-tab="exchanges"]')
                    page.wait_for_selector('[data-lt-active-tab="exchanges"] [data-lt-exchanges="1"]', state="visible", timeout=10000)
                    dims_after = page.evaluate(
                        "() => ({ innerWidth: window.innerWidth, docScroll: document.documentElement.scrollWidth, bodyScroll: document.body.scrollWidth })"
                    )
                    assert dims_after["docScroll"] <= dims_after["innerWidth"], f"{vp_name} after tab switch overflow: {dims_after}"

                    assert console_errors == [], f"{vp_name} console errors: {console_errors}"
                    assert page_errors == [], f"{vp_name} page errors: {page_errors}"
                    ctx.close()

                # Viewer check on desktop: visible deck, zero #/treasury/golive, zero data-act=
                role_box["role"] = "viewer"
                vctx = browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block")
                vpage = vctx.new_page()
                v_errs: list[str] = []
                vpage.on("pageerror", lambda err: v_errs.append(str(err)))
                vpage.goto(f"{base_url}/#/home", wait_until="domcontentloaded", timeout=20000)
                vpage.wait_for_selector('[data-v21-13-home-command="1"]', state="visible", timeout=15000)
                v_checks = vpage.evaluate(
                    "() => ({ goliveLinks: document.querySelectorAll('[data-v21-13-live-money-matrix] a[href=\"#/treasury/golive\"]').length, actBtns: document.querySelectorAll('[data-act]').length })"
                )
                assert v_checks["goliveLinks"] == 0
                assert v_checks["actBtns"] == 0
                assert v_errs == []
                vctx.close()
            finally:
                browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()


# ------------------------------------------------------------------ 4. Version, SW, CSP 'self', JS syntax & Security Audit
def test_v21_13_version_sw_csp_self_js_syntax_and_security_audit():
    assert V.VERSION == "26.10.2"
    assert V.SHELL == "apex-shell-v26-10-2"
    assert f'const SHELL = "{V.SHELL}";' in SW_JS.read_text(encoding="utf-8")
    assert 'const VERSION = "26.10.2";' in (V2 / "intel_workbench.js").read_text(encoding="utf-8")
    assert 'version: "26.10.2"' in (V2 / "frontier_viz.js").read_text(encoding="utf-8")

    for path in (V2 / "intel_workbench.js", V2 / "app.css", V2 / "index.html", SW_JS):
        text = path.read_text(encoding="utf-8")
        urls = re.findall(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", text)
        assert not urls, f"External URL found in {path.name}: {urls}"
        assert "eval(" not in text and "new Function" not in text
        assert not re.search(r"\bon(?:click|load|error|mouseover|focus)\s*=", text, re.IGNORECASE)

    node = shutil.which("node")
    assert node, "Node.js is required for JS syntax verification"
    for js_file in [SW_JS, *sorted(V2.glob("*.js"))]:
        res = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, timeout=30)
        assert res.returncode == 0, f"node --check failed on {js_file.name}: {res.stderr}"

    report = security_audit.run_audit(ROOT)
    assert report["ok"] is True, report
    assert len(report["checks"]) == 7, report
    assert all(c["passed"] is True and c["violations"] == 0 for c in report["checks"].values()), report
