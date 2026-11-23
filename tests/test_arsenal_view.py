"""Offline deterministic test suite for the APEX Prime v3 Stack, Complete Strategy Arsenal,
10-Pillar Benchmark Certification & Live SVI Options Surface UI module.

Covers:
  1. AST static purity audit of ``apex/app/arsenal_data.py`` (pure stdlib only,
     zero network/exec/signing imports, zero unsafe calls).
  2. ``build_arsenal_payload``: strict RFC-8259 JSON (``allow_nan=False``), zero secrets /
     zero raw addresses, accurate ``exists_on_disk`` & ``line_count`` across real repo files,
     preservation of existing ``proven_core`` strategies & stacks, honest provenance badges,
     and graceful fallback when optional Wave 10/11 or ``apex.app.data`` modules are absent.
  3. ``build_options_surface_payload``: graceful fallback when Wave 12 is absent AND full
     SVI + 25D skew arb + funding-financed OTM put crash-payoff ladder bridge when present.
  4. ``node --check`` & strict CSP ``'self'`` static audit on ``apex/app/static/v2/arsenal_viz.js``.
  5. Headless Node VM mount/render tests for BOTH ``ApexArsenal.mountArsenalView``
     (hero, 6 KPIs, Prime v3 comparison matrix, 5 bucket bars, 12 sleeves, interactive
     ``data-ar-stack`` benchmark cert selector, ``data-ar-cat`` & ``data-ar-search`` filtering,
     HTMLParser XSS DOM audit) AND ``ApexArsenal.mountOptionsView`` (fallback + full SVI
     30D/90D maturity filtering + ``-10%/-20%/-30%/-40%/-50%`` crash payoff ladder).
  6. ``apex.security_audit.run_audit`` returns 0 violations across the entire repository.
"""
from __future__ import annotations

import ast
import importlib
import json
import math
import re
import shutil
import subprocess
import sys
import types
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from apex import security_audit
from apex.app import arsenal_data as AD

ROOT = Path(__file__).resolve().parents[1]
ARSENAL_PY_PATH = ROOT / "apex" / "app" / "arsenal_data.py"
ARSENAL_JS_PATH = ROOT / "apex" / "app" / "static" / "v2" / "arsenal_viz.js"

HOSTILE_XSS_STRINGS: Tuple[str, ...] = (
    "<script>alert(1)</script>",
    '" onmouseover="x',
    "<img src=x onerror=alert('xss')>",
    "' onclick='alert(2)' data-evil='",
    "javascript:alert(3)",
    "</section><svg onload=alert(4)>",
)


class _StrictDomAuditParser(HTMLParser):
    """Collect every HTML tag, attributes, and <svg> elements to prove zero unescaped XSS injection."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: List[str] = []
        self.attrs: List[Tuple[str, str, str | None]] = []
        self.svg_tags: List[Dict[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, str | None]]) -> None:
        t = tag.lower()
        self.tags.append(t)
        attr_map: Dict[str, str | None] = {}
        for k, v in attrs:
            kl = k.lower()
            self.attrs.append((t, kl, v))
            attr_map[kl] = v
        if t == "svg":
            self.svg_tags.append(attr_map)


def _run_node(script: str, tmp_path: Path, payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    harness = tmp_path / "run_arsenal_vm.js"
    harness.write_text(script, encoding="utf-8")
    args = [node, str(harness), str(ARSENAL_JS_PATH)]
    if payload is not None:
        pfile = tmp_path / "payload.json"
        pfile.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
        args.append(str(pfile))
    res = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert res.returncode == 0, f"node failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    return json.loads(res.stdout)


def _sample_wave10_prime_payload() -> Dict[str, Any]:
    """Representative Wave 10 payload matching ``apex.fund.apex_prime_superstack``."""
    return {
        "schema_version": "apex.prime.v3.dashboard.v1",
        "stack_id": "apex_prime_v3",
        "version": "3.0.0",
        "mode": "PAPER_SHADOW_ONLY",
        "live_order_capable": False,
        "candidate_status": "UNREGISTERED_RESEARCH_CANDIDATE",
        "advisory_only": True,
        "firm_registry_trials": 320,
        "governance": {
            "max_bucket_weight_cap": 0.35,
            "max_sleeve_weight_cap": 0.15,
            "min_active_sleeves_req": 8,
            "caps_satisfied": True,
        },
        "regime": {
            "current_regime": "CALM_CARRY",
            "current_gross_scale": 1.0,
            "regime_counts": {"CALM_CARRY": 160, "TREND_DISPERSION": 50, "VOL_CRISIS": 30},
        },
        "diversification": {
            "latest_enb": 7.42,
            "avg_enb": 7.18,
            "active_sleeves": 12,
            "max_sleeve_weight": 0.125,
            "max_bucket_weight": 0.28,
            "avg_pairwise_corr": 0.084,
        },
        "buckets": [
            {"bucket_id": "CORE_CARRY", "display_name": "Core Carry & Event", "weight": 0.28, "cap": 0.35, "utilization_pct": 80.0},
            {"bucket_id": "TREND_EVENT", "display_name": "Trend & Token Unlocks", "weight": 0.20, "cap": 0.35, "utilization_pct": 57.14},
            {"bucket_id": "TERM_YIELD", "display_name": "Term Structure & Yield Arb", "weight": 0.22, "cap": 0.35, "utilization_pct": 62.86},
            {"bucket_id": "VOL_CONVEXITY", "display_name": "Volatility & Tail Convexity", "weight": 0.16, "cap": 0.35, "utilization_pct": 45.71},
            {"bucket_id": "MICRO_STRUCTURAL", "display_name": "Microstructure & Cascade", "weight": 0.14, "cap": 0.35, "utilization_pct": 40.0},
        ],
        "sleeves": [
            {
                "sleeve_id": f"sleeve_{i:02d}",
                "display_name": name,
                "risk_bucket": bkt,
                "risk_bucket_name": bkt_name,
                "source_module": mod,
                "est_roundtrip_cost_bp": cost,
                "current_weight": wt,
                "is_wave10_new_engine": is_w10,
                "mode": "PAPER_SHADOW_ONLY",
                "live_order_capable": False,
            }
            for i, (name, bkt, bkt_name, mod, cost, wt, is_w10) in enumerate(
                [
                    ("HL Core v2 Turbo Carry", "CORE_CARRY", "Core Carry & Event", "apex/strategies/legacy_upgrade_synergies.py", 9.0, 0.14, False),
                    ("Weekend Fade v2 Meta", "CORE_CARRY", "Core Carry & Event", "apex/strategies/legacy_upgrade_synergies.py", 14.0, 0.14, False),
                    ("Bayes Trend v2 Smart", "TREND_EVENT", "Trend & Token Unlocks", "apex/strategies/legacy_upgrade_synergies.py", 11.0, 0.10, False),
                    ("Unlock v2 Beta-Neutral", "TREND_EVENT", "Trend & Token Unlocks", "apex/strategies/legacy_upgrade_synergies.py", 12.0, 0.10, False),
                    ("Basis Term-Structure Alpha", "TERM_YIELD", "Term Structure & Yield Arb", "apex/alpha/basis_term_structure_alpha.py", 8.0, 0.08, True),
                    ("LST Peg & Yield Arb", "TERM_YIELD", "Term Structure & Yield Arb", "apex/alpha/lst_peg_yield_arb.py", 10.0, 0.07, True),
                    ("Cross-Venue Funding Arb", "TERM_YIELD", "Term Structure & Yield Arb", "apex/strategies/cross_venue_arb.py", 9.0, 0.07, False),
                    ("Whalley-Wilmott Gamma Scalp", "VOL_CONVEXITY", "Volatility & Tail Convexity", "apex/strategies/gamma_scalp_funding_arb.py", 15.0, 0.08, False),
                    ("Rough-Vol Variance Swap", "VOL_CONVEXITY", "Volatility & Tail Convexity", "apex/strategies/rough_vol_variance_arb.py", 16.0, 0.08, False),
                    ("Liquidation Cascade Rebound", "MICRO_STRUCTURAL", "Microstructure & Cascade", "apex/alpha/liquidation_cascade_rebound.py", 11.0, 0.05, True),
                    ("Stoikov OFI Maker", "MICRO_STRUCTURAL", "Microstructure & Cascade", "apex/micro/orderbook_microprice_alpha.py", 4.0, 0.05, False),
                    ("Fama-MacBeth 6-Factor", "MICRO_STRUCTURAL", "Microstructure & Cascade", "apex/strategies/crypto_factor_model.py", 10.0, 0.04, False),
                ],
                start=1,
            )
        ],
        "oos_validation": {
            "dsr": 0.962,
            "psr": 0.991,
            "cscv_pbo": {"pbo": 0.125, "n_blocks": 8},
            "avg_daily_turnover": 0.145,
        },
        "crisis_stress_replay": {
            "scenario_count": 7,
            "all_crises_survived": True,
            "worst_crisis_drawdown": 0.082,
            "mean_crisis_drawdown": 0.041,
        },
        "stack_comparison_matrix": [
            {"stack_name": "hl_core", "sleeve_count": 2, "gross_sharpe": 1.85, "net_sharpe": 1.48, "annualized_return": 0.18, "annualized_vol": 0.12, "max_drawdown": 0.11, "calmar": 1.64, "psr": 0.96, "dsr": 0.88, "enb": 1.85, "worst_crisis_drawdown": 0.185, "all_crises_survived": True},
            {"stack_name": "stack_core", "sleeve_count": 4, "gross_sharpe": 2.20, "net_sharpe": 1.82, "annualized_return": 0.26, "annualized_vol": 0.14, "max_drawdown": 0.10, "calmar": 2.60, "psr": 0.98, "dsr": 0.92, "enb": 3.12, "worst_crisis_drawdown": 0.152, "all_crises_survived": True},
            {"stack_name": "stack_combo", "sleeve_count": 8, "gross_sharpe": 2.45, "net_sharpe": 2.04, "annualized_return": 0.29, "annualized_vol": 0.13, "max_drawdown": 0.09, "calmar": 3.22, "psr": 0.99, "dsr": 0.94, "enb": 4.85, "worst_crisis_drawdown": 0.128, "all_crises_survived": True},
            {"stack_name": "apex_all_weather_superstack", "sleeve_count": 9, "gross_sharpe": 2.68, "net_sharpe": 2.25, "annualized_return": 0.31, "annualized_vol": 0.12, "max_drawdown": 0.075, "calmar": 4.13, "psr": 0.99, "dsr": 0.95, "enb": 5.90, "worst_crisis_drawdown": 0.104, "all_crises_survived": True},
            {"stack_name": "apex_prime_v3", "sleeve_count": 12, "gross_sharpe": 3.05, "net_sharpe": 2.62, "annualized_return": 0.34, "annualized_vol": 0.11, "max_drawdown": 0.062, "calmar": 5.48, "psr": 0.995, "dsr": 0.968, "enb": 7.42, "worst_crisis_drawdown": 0.082, "all_crises_survived": True},
        ],
        "lookahead_audit": {
            "passed": True,
            "cutoff_idx": 120,
            "checked_prefix_bars": 121,
            "weight_mismatches": 0,
            "regime_mismatches": 0,
            "return_mismatches": 0,
            "prefix_sha256_16": "a1b2c3d4e5f60718",
        },
    }


def _sample_wave11_benchmark_payload() -> Dict[str, Any]:
    """Representative Wave 11 payload matching ``apex.fund.benchmark_certifier``."""
    def _mk_stack(sid: str, name: str, grade: str, score: float, verdict: str, cert_hash: str, b_aum: float) -> Dict[str, Any]:
        return {
            "data_provenance": "OFFLINE_CERTIFICATION_PREVIEW",
            "execution_mode": "PAPER_SHADOW_ONLY",
            "live_verified": False,
            "strategy_id": sid,
            "display_name": name,
            "archetype": "MULTI_SLEEVE_STACK",
            "verdict": verdict,
            "grade": grade,
            "composite_score": score,
            "headline_metrics": {
                "net_sharpe_1x": 2.45 if sid == "apex_prime_v3" else 1.52,
                "net_sharpe_2x": 2.10 if sid == "apex_prime_v3" else 1.18,
                "net_sharpe_3x": 1.75 if sid == "apex_prime_v3" else 0.85,
                "cost_breakeven_mult": 4.80 if sid == "apex_prime_v3" else 2.90,
                "breakeven_aum_usd": b_aum,
                "zero_alpha_aum_usd": b_aum * 2.1,
                "cagr": 0.31 if sid == "apex_prime_v3" else 0.17,
                "max_drawdown": 0.062 if sid == "apex_prime_v3" else 0.115,
                "cvar_99": 0.018,
                "dsr": 0.965 if sid == "apex_prime_v3" else 0.880,
                "pbo": 0.125,
                "effective_num_bets": 7.42 if sid == "apex_prime_v3" else 2.10,
                "crisis_survival": "7/7",
            },
            "capacity_curve": [
                {"aum_usd": 100_000.0, "daily_notional_usd": 45_000.0, "participation_rate": 0.0002, "impact_bp": 0.12, "total_oneway_cost_bp": 4.62, "annual_net_return": 0.31, "net_sharpe": 2.45, "above_target_sharpe": True},
                {"aum_usd": 10_000_000.0, "daily_notional_usd": 4_500_000.0, "participation_rate": 0.012, "impact_bp": 1.85, "total_oneway_cost_bp": 6.35, "annual_net_return": 0.27, "net_sharpe": 2.14, "above_target_sharpe": True},
                {"aum_usd": 250_000_000.0, "daily_notional_usd": 112_500_000.0, "participation_rate": 0.185, "impact_bp": 19.40, "total_oneway_cost_bp": 23.90, "annual_net_return": 0.04, "net_sharpe": 0.32, "above_target_sharpe": False},
            ],
            "fee_stress": [
                {"cost_multiplier": 1.0, "effective_oneway_cost_bp": 4.5, "annual_cost_drag": 0.022, "annual_net_return": 0.31, "cagr": 0.30, "net_sharpe": 2.45, "max_drawdown": 0.062, "passes_positive_return": True},
                {"cost_multiplier": 1.5, "effective_oneway_cost_bp": 6.75, "annual_cost_drag": 0.033, "annual_net_return": 0.29, "cagr": 0.28, "net_sharpe": 2.28, "max_drawdown": 0.066, "passes_positive_return": True},
                {"cost_multiplier": 2.0, "effective_oneway_cost_bp": 9.0, "annual_cost_drag": 0.044, "annual_net_return": 0.27, "cagr": 0.26, "net_sharpe": 2.10, "max_drawdown": 0.071, "passes_positive_return": True},
                {"cost_multiplier": 3.0, "effective_oneway_cost_bp": 13.5, "annual_cost_drag": 0.066, "annual_net_return": 0.22, "cagr": 0.21, "net_sharpe": 1.75, "max_drawdown": 0.082, "passes_positive_return": True},
            ],
            "pillar_scores": [
                {"pillar_id": f"P{idx:02d}", "name": pname, "weight": 0.10, "score": score, "weighted_contribution": score * 0.10, "status": "PASS", "hard_fail": False}
                for idx, pname in enumerate(
                    [
                        "Risk-Adjusted Return", "Statistical Deflation (DSR/PBO)", "Tail & Drawdown Control",
                        "Crisis Stress Survival", "AUM Capacity Scaling", "Fee Multiplier Stress",
                        "Sleeve Orthogonality (ENB)", "Causal Invariance", "Execution Realism", "Governance & Safety",
                    ],
                    start=1,
                )
            ],
            "certificate_sha256": cert_hash,
        }

    return {
        "schema_version": "apex.benchmark.cert.v1",
        "mode": "OFFLINE_CERTIFICATION_PREVIEW",
        "execution_guard": "PAPER_SHADOW_ONLY",
        "is_live_data": False,
        "live_claims": False,
        "as_of_utc": "2026-11-22T00:00:00Z",
        "stack_count": 2,
        "stack_ids": ["apex_prime_v3", "hl_core"],
        "stacks": [
            _mk_stack("apex_prime_v3", "APEX Prime v3", "A+", 93.4, "CERTIFIED", "11" * 32, 95_000_000.0),
            _mk_stack("hl_core", "HL Core Baseline", "B+", 78.2, "CONDITIONAL", "22" * 32, 24_000_000.0),
        ],
    }


def _sample_wave12_options_payload() -> Dict[str, Any]:
    """Representative full Wave 12 SVI + 25D skew + funding-financed tail hedge payload."""
    return {
        "available": True,
        "schema_version": "apex.options.v1",
        "source": "apex.options.vol_surface_tail_hedge",
        "tab": "markets.options",
        "mode": "PAPER_SHADOW_ONLY",
        "execution_mode": "PAPER_SHADOW_ONLY",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "venue": "deribit",
        "venue_fee_verified": False,
        "underlying": "BTC",
        "spot": 100_000.0,
        "as_of_ms": AD.DEFAULT_OPTIONS_AS_OF_MS,
        "as_of_utc": "2026-11-22T00:00:00Z",
        "honest_banner": "PAPER_SHADOW_ONLY · Deribit/OKX fees unverified · Zero live order authority",
        "static_arbitrage": {
            "is_arbitrage_free": True,
            "butterfly_ok": True,
            "calendar_ok": True,
            "min_g_value": 0.4215,
            "min_g_k": -0.52,
            "min_calendar_dw": 0.0442,
            "min_calendar_k": 0.0,
            "max_lee_wing_slope": 0.185,
            "violations": [],
        },
        "term_structure": [
            {
                "tte_days": 30.0,
                "tte_years": 30.0 / 365.0,
                "forward": 100_650.0,
                "butterfly_arb_free": True,
                "fit_rmse_iv": 0.00012,
                "svi_params": {"a": 0.024, "b": 0.075, "rho": -0.32, "m": 0.01, "sigma": 0.19},
                "metrics": {"atm_iv": 0.678, "iv_25c": 0.654, "iv_25p": 0.712, "rr25": -0.058, "bf25": 0.005},
            },
            {
                "tte_days": 90.0,
                "tte_years": 90.0 / 365.0,
                "forward": 101_950.0,
                "butterfly_arb_free": True,
                "fit_rmse_iv": 0.00015,
                "svi_params": {"a": 0.068, "b": 0.145, "rho": -0.28, "m": 0.015, "sigma": 0.22},
                "metrics": {"atm_iv": 0.635, "iv_25c": 0.618, "iv_25p": 0.669, "rr25": -0.051, "bf25": 0.0085},
            },
        ],
        "surface_grid": [
            {
                "tte_days": 30.0,
                "forward": 100_650.0,
                "points": [
                    {"k": -0.25, "strike": 78_386.0, "total_variance": 0.0521, "iv": 0.796, "butterfly_g": 0.812, "delta": -0.172, "vega": 7420.0, "theta_daily": -82.4},
                    {"k": 0.0, "strike": 100_650.0, "total_variance": 0.0378, "iv": 0.678, "butterfly_g": 0.995, "delta": 0.525, "vega": 11410.0, "theta_daily": -128.5},
                    {"k": 0.25, "strike": 129_237.0, "total_variance": 0.0392, "iv": 0.691, "butterfly_g": 0.865, "delta": 0.184, "vega": 7680.0, "theta_daily": -76.2},
                ],
            },
            {
                "tte_days": 90.0,
                "forward": 101_950.0,
                "points": [
                    {"k": -0.25, "strike": 79_398.0, "total_variance": 0.1210, "iv": 0.700, "butterfly_g": 0.788, "delta": -0.235, "vega": 15210.0, "theta_daily": -55.1},
                    {"k": 0.0, "strike": 101_950.0, "total_variance": 0.0995, "iv": 0.635, "butterfly_g": 0.992, "delta": 0.541, "vega": 19680.0, "theta_daily": -71.3},
                    {"k": 0.25, "strike": 130_906.0, "total_variance": 0.1040, "iv": 0.649, "butterfly_g": 0.840, "delta": 0.254, "vega": 15890.0, "theta_daily": -52.8},
                ],
            },
        ],
        "skew_arb_signal": {
            "action": "SHORT_RR25",
            "is_valid": True,
            "reject_reason": None,
            "signal_strength": 0.64,
            "rr25": -0.058,
            "bf25": 0.005,
            "vrp": 0.065,
            "rr25_z": -1.82,
            "bf25_z": 0.41,
            "vrp_z": 1.15,
            "gross_expected_edge_usd": 412.50,
            "total_friction_usd": 148.20,
            "net_expected_edge_usd": 264.30,
        },
        "tail_hedge_plan": {
            "status": "SIZED",
            "is_valid": True,
            "portfolio_equity_usd": 100_000.0,
            "realized_funding_surplus_usd": 5_000.0,
            "funding_allocation_frac": 0.25,
            "available_budget_usd": 1_250.0,
            "total_cost_usd": 1_218.40,
            "principal_borrowed_usd": 0.0,
            "net_carry_after_hedge_usd": 3_781.60,
            "legs": [
                {"target_delta": 0.15, "strike": 76_400.0, "iv": 0.805, "all_in_unit_cost_usd": 1_080.0, "contracts": 0.55, "total_cost_usd": 594.0},
                {"target_delta": 0.25, "strike": 84_200.0, "iv": 0.742, "all_in_unit_cost_usd": 2_081.33, "contracts": 0.30, "total_cost_usd": 624.4},
            ],
            "crash_payoff_curve": [
                {"spot_shock_pct": -0.10, "shocked_spot": 90_000.0, "net_protection_payoff_usd": 0.0, "mtm_vol_spike_payoff_usd": 2_180.0, "unhedged_portfolio_loss_usd": 3_100.0, "hedged_portfolio_loss_usd": 4_318.4, "protection_offset_usd": -1_218.4, "convexity_multiple": 0.0},
                {"spot_shock_pct": -0.20, "shocked_spot": 80_000.0, "net_protection_payoff_usd": 1_240.0, "mtm_vol_spike_payoff_usd": 5_920.0, "unhedged_portfolio_loss_usd": 7_600.0, "hedged_portfolio_loss_usd": 7_578.4, "protection_offset_usd": 21.6, "convexity_multiple": 1.02},
                {"spot_shock_pct": -0.30, "shocked_spot": 70_000.0, "net_protection_payoff_usd": 7_690.0, "mtm_vol_spike_payoff_usd": 12_850.0, "unhedged_portfolio_loss_usd": 13_500.0, "hedged_portfolio_loss_usd": 7_028.4, "protection_offset_usd": 6_471.6, "convexity_multiple": 6.31},
                {"spot_shock_pct": -0.40, "shocked_spot": 60_000.0, "net_protection_payoff_usd": 16_120.0, "mtm_vol_spike_payoff_usd": 21_400.0, "unhedged_portfolio_loss_usd": 20_800.0, "hedged_portfolio_loss_usd": 5_898.4, "protection_offset_usd": 14_901.6, "convexity_multiple": 13.23},
                {"spot_shock_pct": -0.50, "shocked_spot": 50_000.0, "net_protection_payoff_usd": 24_550.0, "mtm_vol_spike_payoff_usd": 29_950.0, "unhedged_portfolio_loss_usd": 29_500.0, "hedged_portfolio_loss_usd": 6_168.4, "protection_offset_usd": 23_331.6, "convexity_multiple": 20.15},
            ],
        },
        "lookahead_audit": {
            "passed": True,
            "prefix_bit_identical": True,
            "truncated_bit_identical": True,
            "checked_bars": 4,
            "max_abs_diff": 0.0,
        },
    }


# ------------------------------------------------------------------ 1. AST Static Purity Audit
def test_arsenal_data_ast_purity_pure_stdlib_only():
    src = ARSENAL_PY_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(ARSENAL_PY_PATH))

    stdlib_names = set(getattr(sys, "stdlib_module_names", ()))
    stdlib_names.update({"__future__", "datetime", "decimal", "hashlib", "importlib", "json", "math", "pathlib", "re", "typing"})

    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module and node.module != "apex.trials":
            imported_roots.add(node.module.split(".", 1)[0])

    non_stdlib = sorted(m for m in imported_roots if m not in stdlib_names)
    assert non_stdlib == [], f"arsenal_data.py must import pure stdlib only; found: {non_stdlib}"

    forbidden = {"urllib", "http", "socket", "ssl", "subprocess", "pickle", "marshal", "yaml", "requests", "httpx", "ccxt", "web3", "eth_account"}
    assert not (imported_roots & forbidden), f"Forbidden module(s) imported: {sorted(imported_roots & forbidden)}"

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in {"eval", "exec"}:
                pytest.fail(f"Unsafe builtin {node.func.id}() at line {node.lineno}")


# ------------------------------------------------------------------ 2. build_arsenal_payload Contract & Disk Verification
def test_build_arsenal_payload_rfc8259_disk_counts_and_honest_provenance():
    payload = AD.build_arsenal_payload(root=ROOT, as_of_utc="2026-11-22T00:00:00Z")

    # Strict RFC-8259 JSON round-trip (rejects NaN / Infinity)
    serialized = json.dumps(payload, allow_nan=False)
    reparsed = json.loads(serialized)
    assert reparsed["schema_version"] == AD.SCHEMA_VERSION_ARSENAL
    assert reparsed["mode"] == "PAPER_SHADOW_ONLY"
    assert reparsed["live_order_capable"] is False
    assert len(reparsed["payload_sha256"]) == 64

    # Zero secrets and zero raw 40-hex EVM addresses anywhere in payload JSON
    assert not re.search(r"\b0x[0-9a-fA-F]{40}\b", serialized)
    assert not re.search(r"\b0x[0-9a-fA-F]{64}\b", serialized)
    assert not re.search(r"\bsk-[A-Za-z0-9_-]{20,}\b", serialized)
    assert "BEGIN PRIVATE KEY" not in serialized

    # Proven core strategies & stacks preserved from apex.app.data.strategies()
    core = reparsed["proven_core"]
    assert core["available"] is True
    core_ids = {s["id"] for s in core["strategies"]}
    stack_ids = {s["id"] for s in core["stacks"]}
    for expected_strat in ("hl_core", "weekend_fade", "bayes_band", "unlock_hl", "binance_carry", "hype_carry"):
        assert expected_strat in core_ids, f"Missing proven core strategy: {expected_strat}"
    for expected_stack in ("stack_combo", "stack_core", "stack_all", "paper"):
        assert expected_stack in stack_ids, f"Missing proven core stack: {expected_stack}"

    # Frontier catalog accuracy: 107 verified engines (Waves 1-17), pending_merge_count == 0, rich dossier metadata
    catalog = reparsed["frontier_catalog"]
    assert len(catalog) == len(AD.FRONTIER_ENGINE_SPECS) == 107
    assert len(catalog) >= 107

    seen_ids: set[str] = set()
    covered_modules: set[str] = set()
    cats: Dict[str, int] = {}
    actual_on_disk = 0
    valid_regimes = set(AD.VALID_REGIME_AFFINITIES)

    for item in catalog:
        eid = item["engine_id"]
        assert eid not in seen_ids, f"Duplicate engine_id: {eid}"
        seen_ids.add(eid)
        cats[item["category"]] = cats.get(item["category"], 0) + 1
        real_path = ROOT / item["module_path"]
        assert item["exists_on_disk"] is True, f"Module missing on disk for {eid}: {item['module_path']}"
        assert real_path.is_file(), f"Disk mismatch for {eid}: {item['module_path']}"
        actual_on_disk += 1
        assert item["line_count"] > 0
        covered_modules.add(Path(item["module_path"]).stem)

        if "companion_module" in item:
            comp_path = ROOT / item["companion_module"]
            assert item["companion_exists_on_disk"] is True, f"Companion missing for {eid}: {item['companion_module']}"
            assert comp_path.is_file()
            assert item["companion_line_count"] > 0
            covered_modules.add(Path(item["companion_module"]).stem)

        # Deep institutional dossier fields (never empty)
        assert isinstance(item.get("math_model"), str) and len(item["math_model"].strip()) >= 12, f"Empty math_model on {eid}"
        assert isinstance(item.get("cost_model"), str) and len(item["cost_model"].strip()) >= 12, f"Empty cost_model on {eid}"
        assert isinstance(item.get("promotion_gate"), str) and len(item["promotion_gate"].strip()) >= 12, f"Empty promotion_gate on {eid}"
        regimes = item.get("regime_affinity")
        assert isinstance(regimes, list) and len(regimes) >= 1, f"Empty regime_affinity on {eid}"
        assert all(r in valid_regimes for r in regimes), f"Invalid regime_affinity {regimes} on {eid}"

        # Honest posture invariant: NEVER claim unregistered frontier engines are trading live
        assert item["live_order_capable"] is False
        assert "LIVE REAL MONEY" not in item["honest_status"].upper()

    # Verify all required Wave 1-12 institutional modules on disk are cataloged
    required_module_stems = (
        "gamma_scalp_funding_arb",
        "clmm_active_lp_engine",
        "cross_chain_bridge_arb",
        "crypto_factor_model",
        "defi_liquidation_keeper",
        "intent_rfq_solver",
        "l1_qp_optimizer",
        "lead_lag_micro_alpha",
        "macro_cross_asset_alpha",
        "meta_labeling_filter",
        "orthogonal_factors",
        "peg_and_yield_arb",
        "portfolio_blender",
        "prediction_market_arb",
        "regime_overlays",
        "rough_vol_variance_arb",
        "synthetic_parity_arb",
        "twap_metaorder",
        "vol_tail_overlay",
        "whale_vault_flow_alpha",
        "xyz_clientele_tug",
        "shadow_drift_forensics",
        "fund_admin_accounting",
        "margin_yield_optimizer",
        "multi_sleeve_paper_runner",
        "strategy_stack_orchestrator",
        "ai_model_bridge",
        "carry_maker_bounded",
        "funding_dispersion_carry",
        "low_turnover_blend",
    )
    missing_required = [m for m in required_module_stems if m not in covered_modules]
    assert missing_required == [], f"Uncataloged required engines: {missing_required}"

    assert cats == {
        "CORE_SYNERGY": 8,
        "ALPHA_ARB": 43,
        "DEFI_MARKET_STRUCTURE": 11,
        "PORTFOLIO_OPTIMIZATION": 18,
        "RISK_SURVEILLANCE_INFRA": 27,
    }
    assert actual_on_disk == 107

    summary = reparsed["summary"]
    assert summary["total_engines"] == 107
    assert summary["verified_on_disk"] == 107
    assert summary["pending_merge_count"] == 0
    assert summary["frontier_alpha_count"] + summary["infra_guardrails_count"] == summary["total_engines"]
    assert summary["proven_core_count"] == len(core["strategies"])
    assert summary["proven_stacks_count"] == len(core["stacks"])
    assert summary["wave3_audit_closed"] == "16/16"


def test_build_arsenal_payload_graceful_fallback_on_empty_root_and_missing_modules(tmp_path, monkeypatch):
    real_import = importlib.import_module

    def _failing_import(name: str, package: str | None = None):
        if name in {
            "apex.app.data",
            "apex.fund.apex_prime_superstack",
            "apex.fund.benchmark_certifier",
        }:
            raise ImportError(f"Simulated absent module: {name}")
        return real_import(name, package)

    monkeypatch.setattr(AD.importlib, "import_module", _failing_import)
    payload = AD.build_arsenal_payload(root=tmp_path, as_of_utc="2026-11-22T00:00:00Z")

    json.dumps(payload, allow_nan=False)
    assert payload["proven_core"]["available"] is False
    assert payload["proven_core"]["strategies"] == []
    assert payload["prime_stack"]["available"] is False
    assert payload["benchmark_cert"]["available"] is False
    assert payload["summary"]["verified_on_disk"] == 0
    assert payload["summary"]["pending_merge_count"] == payload["summary"]["total_engines"]


def test_build_arsenal_payload_live_wave10_wave11_bridges_and_secret_scrubbing(monkeypatch):
    fake_w10 = types.SimpleNamespace(build_prime_stack_dashboard_payload=lambda: _sample_wave10_prime_payload())
    fake_w11 = types.SimpleNamespace(build_benchmark_dashboard_payload=lambda: _sample_wave11_benchmark_payload())
    real_import = importlib.import_module

    def _patched_import(name: str, package: str | None = None):
        if name == "apex.fund.apex_prime_superstack":
            return fake_w10
        if name == "apex.fund.benchmark_certifier":
            return fake_w11
        return real_import(name, package)

    monkeypatch.setattr(AD.importlib, "import_module", _patched_import)
    payload = AD.build_arsenal_payload(root=ROOT, as_of_utc="2026-11-22T00:00:00Z")

    assert payload["prime_stack"]["available"] is True
    assert payload["prime_stack"]["live_order_capable"] is False
    assert len(payload["prime_stack"]["sleeves"]) == 12
    assert len(payload["prime_stack"]["buckets"]) == 5
    assert payload["benchmark_cert"]["available"] is True
    assert payload["benchmark_cert"]["live_claims"] is False
    assert payload["benchmark_cert"]["stacks"][0]["certificate_sha256"] == "11" * 32

    # Sanitizer scrubs NaN/Inf, forbidden keys, raw 40-hex EVM addresses, and 64-hex keys
    dirty = {
        "nan_val": float("nan"),
        "inf_val": float("inf"),
        "api_secret": "super-secret",
        "note": "wallet 0x1234567890abcdef1234567890abcdef12345678 leaked",
        "certificate_sha256": "ab" * 32,
    }
    clean = AD._sanitize_json(dirty)
    assert clean["nan_val"] is None
    assert clean["inf_val"] is None
    assert "api_secret" not in clean
    assert "0x1234567890abcdef" not in clean["note"]
    assert "[redacted-address]" in clean["note"]
    assert clean["certificate_sha256"] == "ab" * 32


# ------------------------------------------------------------------ 3. build_options_surface_payload Fallback & Live Bridge
def test_build_options_surface_payload_graceful_fallback_when_wave12_absent(monkeypatch):
    real_import = importlib.import_module

    def _missing_w12(name: str, package: str | None = None):
        if name == "apex.options.vol_surface_tail_hedge":
            raise ImportError("Wave 12 not merged")
        return real_import(name, package)

    monkeypatch.setattr(AD.importlib, "import_module", _missing_w12)
    payload = AD.build_options_surface_payload(root=ROOT)

    serialized = json.dumps(payload, allow_nan=False)
    assert payload["available"] is False
    assert payload["mode"] == "PAPER_SHADOW_ONLY"
    assert payload["live_order_capable"] is False
    assert payload["venue_fee_verified"] is False
    assert "Deribit/OKX fees unverified" in payload["honest_banner"]
    assert "NaN" not in serialized


def test_build_options_surface_payload_with_live_wave12_bridge(monkeypatch):
    """Verify full Wave 12 SVI + 25D skew + funding-financed put ladder + BSM Greek enrichment."""
    class _FakeSlice:
        def __init__(
            self,
            tte: float,
            forward: float,
            as_of_ms: int = 0,
            a: float | None = None,
            b: float | None = None,
            rho: float = -0.32,
            m: float = 0.01,
            sigma: float = 0.19,
            fit_rmse_iv: float = 0.0001,
            butterfly_arb_free: bool = True,
        ):
            self.tte = tte
            self.forward = forward
            self.a = (0.024 if tte < 0.15 else 0.068) if a is None else a
            self.b = (0.075 if tte < 0.15 else 0.145) if b is None else b
            self.rho = rho
            self.m = m
            self.sigma = sigma
            self.fit_rmse_iv = fit_rmse_iv
            self.butterfly_arb_free = butterfly_arb_free
            self.as_of_ms = as_of_ms

        def surface_metrics(self) -> Dict[str, float]:
            return {
                "atm_iv": 0.68 if self.tte < 0.15 else 0.63,
                "iv_25c": 0.65,
                "iv_25p": 0.71,
                "rr25": -0.06,
                "bf25": 0.005,
                "strike_25c": self.forward * 1.12,
                "strike_25p": self.forward * 0.88,
            }

    class _FakeObs:
        def __init__(self, **kw: Any):
            self.__dict__.update(kw)

    class _FakeBar:
        def __init__(self, **kw: Any):
            self.__dict__.update(kw)

    def _fake_fit_svi_slice(strikes, ivs, forward, tte, enforce_no_arb=True, as_of_ms=None):
        assert len(strikes) == len(ivs) >= 5
        assert enforce_no_arb is True
        return _FakeSlice(tte=tte, forward=forward, as_of_ms=int(as_of_ms or 0))

    def _fake_size_tail_hedge(portfolio_equity_usd, realized_funding_surplus_usd, spot, svi_slice, **kw):
        assert portfolio_equity_usd == 100_000.0
        assert realized_funding_surplus_usd == 5_000.0
        assert kw.get("funding_allocation_frac", 0.25) <= 0.25
        return types.SimpleNamespace(to_dict=lambda: _sample_wave12_options_payload()["tail_hedge_plan"])

    def _fake_eval_skew(current, history):
        assert len(history) >= 10
        assert all(h.event_ms < current.event_ms for h in history)
        return types.SimpleNamespace(to_dict=lambda: _sample_wave12_options_payload()["skew_arb_signal"])

    def _fake_verify_no_lookahead(bars, split_index=3, seed=42):
        assert len(bars) >= 4
        return types.SimpleNamespace(to_dict=lambda: _sample_wave12_options_payload()["lookahead_audit"])

    def _fake_bsm(spot, strike, tte, vol, option_type="call"):
        delta = -0.25 if option_type == "put" else 0.50
        return types.SimpleNamespace(delta=delta, gamma=0.000012, vega=11_200.0, theta=-36_500.0)

    def _fake_build_dashboard(underlying, spot, slices, as_of_ms, skew_signal=None, tail_hedge=None, venue="deribit", lookahead_audit=None):
        assert underlying == "BTC"
        assert len(slices) == 2
        base = _sample_wave12_options_payload()
        # Strip pre-populated Greeks to verify arsenal_data enriches them via bsm_price_and_greeks
        for sl in base["surface_grid"]:
            for pt in sl["points"]:
                pt.pop("delta", None)
                pt.pop("vega", None)
                pt.pop("theta_daily", None)
        return base

    fake_w12 = types.SimpleNamespace(
        SVISlice=_FakeSlice,
        SkewObservation=_FakeObs,
        VolSurfaceBar=_FakeBar,
        fit_svi_slice=_fake_fit_svi_slice,
        size_funding_financed_tail_hedge=_fake_size_tail_hedge,
        evaluate_skew_arb_signal=_fake_eval_skew,
        verify_no_lookahead=_fake_verify_no_lookahead,
        bsm_price_and_greeks=_fake_bsm,
        build_options_dashboard_payload=_fake_build_dashboard,
    )
    real_import = importlib.import_module
    monkeypatch.setattr(
        AD.importlib,
        "import_module",
        lambda name, pkg=None: fake_w12 if name == "apex.options.vol_surface_tail_hedge" else real_import(name, pkg),
    )

    payload = AD.build_options_surface_payload(root=ROOT)
    json.dumps(payload, allow_nan=False)
    assert payload["available"] is True
    assert payload["mode"] == "PAPER_SHADOW_ONLY"
    assert payload["live_order_capable"] is False
    assert payload["venue_fee_verified"] is False
    assert payload["static_arbitrage"]["is_arbitrage_free"] is True
    assert payload["tail_hedge_plan"]["principal_borrowed_usd"] == 0.0
    assert len(payload["tail_hedge_plan"]["crash_payoff_curve"]) == 5
    # Verify BSM Greek enrichment ran on every grid point
    for sl in payload["surface_grid"]:
        for pt in sl["points"]:
            assert "delta" in pt and math.isfinite(pt["delta"])
            assert "vega" in pt and math.isfinite(pt["vega"])
            assert "theta_daily" in pt and math.isfinite(pt["theta_daily"])


# ------------------------------------------------------------------ 4. JS Syntax & Strict CSP 'self' Static Audit
def test_arsenal_viz_js_node_check_and_csp_static_audit():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    chk = subprocess.run([node, "--check", str(ARSENAL_JS_PATH)], capture_output=True, text=True, timeout=30)
    assert chk.returncode == 0, f"node --check failed:\n{chk.stderr}"

    src = ARSENAL_JS_PATH.read_text(encoding="utf-8")
    assert not re.search(r"https?://", src, re.IGNORECASE), "External URL found in arsenal_viz.js"
    assert not re.search(r"""(?:src|href|url)\s*(?:=|\()\s*['"]?//[A-Za-z0-9.-]+\.[A-Za-z]{2,}""", src, re.IGNORECASE)
    assert not re.search(r"\bfetch\s*\(", src), "fetch() must not appear in arsenal_viz.js"
    assert not re.search(r"\b(?:XMLHttpRequest|WebSocket)\b", src)
    assert not re.search(r"\b(?:eval\s*\(|new\s+Function\s*\(|document\.write)", src)
    assert not re.search(r"javascript:", src, re.IGNORECASE)
    assert not re.search(r"<script\b", src, re.IGNORECASE)
    assert not re.search(r"\bon(?:click|input|change|load|error|mouseover|submit)\s*=", src, re.IGNORECASE)


# ------------------------------------------------------------------ 5. Headless Node VM Mount, Interactivity & XSS DOM Audit
def test_node_vm_mount_arsenal_view_full_and_interactive(tmp_path):
    payload = AD.build_arsenal_payload(root=ROOT, as_of_utc="2026-11-22T00:00:00Z")
    payload["prime_stack"] = {"available": True, "source": "apex.fund.apex_prime_superstack", **_sample_wave10_prime_payload()}
    payload["benchmark_cert"] = {"available": True, "source": "apex.fund.benchmark_certifier", **_sample_wave11_benchmark_payload()}
    payload["summary"]["prime_stack_available"] = True
    payload["summary"]["benchmark_cert_available"] = True

    vm_script = r"""
const fs = require("fs");
const vm = require("vm");

const code = fs.readFileSync(process.argv[2], "utf8");
const payload = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));

const sandbox = { window: {}, globalThis: {}, console };
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(code, sandbox, { filename: "arsenal_viz.js" });

const mod = sandbox.ApexArsenal;
if (!mod || typeof mod.mountArsenalView !== "function" || typeof mod.renderArsenalView !== "function") {
  throw new Error("window.ApexArsenal exports missing");
}

const listeners = {};
const container = {
  innerHTML: "",
  addEventListener(type, fn) {
    listeners[type] = listeners[type] || [];
    listeners[type].push(fn);
  },
  removeEventListener(type, fn) {
    listeners[type] = (listeners[type] || []).filter((f) => f !== fn);
  },
};

function dispatch(type, attrs, value) {
  const target = {
    value: value,
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null;
    },
    closest(sel) {
      const m = sel.match(/^\[([a-z0-9-]+)\]$/i);
      if (m && Object.prototype.hasOwnProperty.call(attrs, m[1])) return target;
      return null;
    },
  };
  for (const fn of listeners[type] || []) {
    fn({ target });
  }
}

const ctrl = mod.mountArsenalView(container, payload, { theme: "bloomberg-amber" });
const initialHtml = container.innerHTML;

// Interactive stack switch in Section B
dispatch("click", { "data-ar-stack": "hl_core" });
const afterStackHtml = container.innerHTML;
const afterStackState = ctrl.getState();

// Interactive category filter chip in Section C
dispatch("click", { "data-ar-cat": "PROVEN_CORE" });
const afterProvenHtml = container.innerHTML;

dispatch("click", { "data-ar-cat": "ALPHA_ARB" });
const afterAlphaHtml = container.innerHTML;

// Search box filter in Section C
dispatch("click", { "data-ar-cat": "ALL" });
dispatch("input", { "data-ar-search": "1" }, "flashloan_master_engine");
const afterSearchHtml = container.innerHTML;

// Empty state & clear button
dispatch("input", { "data-ar-search": "1" }, "definitely_no_such_strategy_zzz");
const emptySearchHtml = container.innerHTML;
dispatch("click", { "data-ar-clear": "1" });
const afterClearState = ctrl.getState();

// Click-to-inspect Engine Dossier open (frontier engine with companion module)
dispatch("click", { "data-ar-inspect": "flashloan_master_engine" });
const afterInspectHtml = container.innerHTML;
const afterInspectState = ctrl.getState();

// Switch inspected engine to a Proven Core strategy
dispatch("click", { "data-ar-inspect": "weekend_fade" });
const afterInspectCoreHtml = container.innerHTML;

// Close Engine Dossier
dispatch("click", { "data-ar-inspect-close": "1" });
const afterInspectCloseHtml = container.innerHTML;
const afterInspectCloseState = ctrl.getState();

ctrl.destroy();
const remainingClick = (listeners.click || []).length;
const remainingInput = (listeners.input || []).length;

process.stdout.write(JSON.stringify({
  initialHtml,
  afterStackHtml,
  afterStackState,
  afterProvenHtml,
  afterAlphaHtml,
  afterSearchHtml,
  emptySearchHtml,
  afterClearState,
  afterInspectHtml,
  afterInspectState,
  afterInspectCoreHtml,
  afterInspectCloseHtml,
  afterInspectCloseState,
  remainingClick,
  remainingInput,
}));
"""
    out = _run_node(vm_script, tmp_path, payload=payload)

    html = out["initialHtml"]
    # Hero + 6 KPI strip
    for kpi in ("prime_badge", "verified_engines", "proven_core", "frontier_alpha", "infra_guardrails", "audit_status"):
        assert f'data-ar-kpi="{kpi}"' in html
    assert "APEX PRIME v3" in html
    assert "PAPER_SHADOW_ONLY" in html
    assert "Wave 1-16 Audited" in html

    # Section A: 5-stack comparison matrix, 5 buckets, 12 sleeves
    assert 'data-ar-section="prime-stack"' in html
    for stack_name in ("apex_prime_v3", "apex_all_weather_superstack", "stack_combo", "stack_core", "hl_core"):
        assert f'data-ar-matrix-row="{stack_name}"' in html
    assert 'data-ar-bucket="CORE_CARRY"' in html
    assert 'data-ar-sleeve="sleeve_12"' in html

    # Section B: 10-pillar cert, Grade A+, SHA-256, AUM capacity & 1x/1.5x/2x/3x fee stress + 2 inline SVGs
    assert 'data-ar-selected-stack="apex_prime_v3"' in html
    assert "A+" in html
    assert "$100k" in html and "$250M" in html
    assert "1.5x" in html and "3.0x" in html
    assert '<svg data-ar-svg="radar" viewBox="0 0 340 280"' in html
    assert '<svg data-ar-svg="capacity" viewBox="0 0 420 260"' in html
    assert "Sharpe = 1.0 Min" in html
    assert "BE: $95.0M" in html
    assert "NaN" not in html and "Infinity" not in html

    # After switching stack selector to hl_core (both SVGs react!)
    assert out["afterStackState"]["selectedStackId"] == "hl_core"
    assert 'data-ar-selected-stack="hl_core"' in out["afterStackHtml"]
    assert "B+" in out["afterStackHtml"]
    assert '<svg data-ar-svg="radar" viewBox="0 0 340 280"' in out["afterStackHtml"]
    assert '<svg data-ar-svg="capacity" viewBox="0 0 420 260"' in out["afterStackHtml"]
    assert "BE: $24.0M" in out["afterStackHtml"]

    # Category filters & search in Section C
    assert 'data-ar-engine-row="weekend_fade"' in out["afterProvenHtml"]
    assert 'data-ar-engine-row="flashloan_master_engine"' not in out["afterProvenHtml"]

    assert 'data-ar-engine-row="flashloan_master_engine"' in out["afterAlphaHtml"]
    assert 'data-ar-engine-row="weekend_fade"' not in out["afterAlphaHtml"]

    assert 'data-ar-engine-row="flashloan_master_engine"' in out["afterSearchHtml"]
    assert 'data-ar-engine-row="admin_control_plane"' not in out["afterSearchHtml"]

    assert 'data-ar-clear="1"' in out["emptySearchHtml"]
    assert out["afterClearState"]["category"] == "ALL"
    assert out["afterClearState"]["search"] == ""

    # Click-to-inspect Engine Dossier panel & close flow
    assert out["afterInspectState"]["inspectedEngineId"] == "flashloan_master_engine"
    dossier_html = out["afterInspectHtml"]
    assert 'data-ar-dossier="flashloan_master_engine"' in dossier_html
    assert 'data-ar-inspect-close="1"' in dossier_html
    assert 'data-ar-dossier-field="math_model"' in dossier_html
    assert 'data-ar-dossier-field="edge"' in dossier_html
    assert 'data-ar-dossier-field="regime_affinity"' in dossier_html
    assert 'data-ar-dossier-field="cost_model"' in dossier_html
    assert 'data-ar-dossier-field="promotion_gate"' in dossier_html
    assert "Flashloan 6-Vector Master Engine" in dossier_html
    assert "apex/strategies/flashloan_arb.py" in dossier_html
    assert "STRESS_LIQUIDATION" in dossier_html

    assert 'data-ar-dossier="weekend_fade"' in out["afterInspectCoreHtml"]
    assert out["afterInspectCloseState"]["inspectedEngineId"] == ""
    assert "data-ar-dossier=" not in out["afterInspectCloseHtml"]

    # Responsive overflow-safe layout tokens (1280px desktop & 390px mobile)
    assert "overflow-x:auto" in html
    assert "minmax(min(100%," in html

    # Clean destroy removes all listeners
    assert out["remainingClick"] == 0
    assert out["remainingInput"] == 0


def test_node_vm_mount_options_view_fallback_and_full_svi(tmp_path):
    fallback_payload = {
        "available": False,
        "mode": "PAPER_SHADOW_ONLY",
        "venue": "deribit",
        "venue_fee_verified": False,
        "underlying": "BTC",
        "as_of_utc": "2026-11-22T00:00:00Z",
        "honest_banner": "PAPER_SHADOW_ONLY · Deribit/OKX fees unverified · Wave 12 staged",
        "reason": "ImportError: Wave 12 not merged",
    }
    full_payload = _sample_wave12_options_payload()

    vm_script = r"""
const fs = require("fs");
const vm = require("vm");

const code = fs.readFileSync(process.argv[2], "utf8");
const bundle = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));

const sandbox = { window: {}, globalThis: {}, console };
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(code, sandbox, { filename: "arsenal_viz.js" });

const mod = sandbox.ApexArsenal;
const listeners = {};
const container = {
  innerHTML: "",
  addEventListener(type, fn) {
    listeners[type] = listeners[type] || [];
    listeners[type].push(fn);
  },
  removeEventListener(type, fn) {
    listeners[type] = (listeners[type] || []).filter((f) => f !== fn);
  },
};

function dispatchClick(attrs) {
  const target = {
    getAttribute(name) { return Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null; },
    closest(sel) {
      const m = sel.match(/^\[([a-z0-9-]+)\]$/i);
      return m && Object.prototype.hasOwnProperty.call(attrs, m[1]) ? target : null;
    },
  };
  for (const fn of listeners.click || []) fn({ target });
}

// 1. Fallback render
const fbCtrl = mod.mountOptionsView(container, bundle.fallback, { theme: "midnight-cyan" });
const fallbackHtml = container.innerHTML;

// 2. Update to full SVI + tail hedge payload
fbCtrl.update(bundle.full);
const fullHtml = container.innerHTML;

// 3. Filter maturity to 90D only
dispatchClick({ "data-ar-maturity": "90D" });
const mat90Html = container.innerHTML;
const stateAfter90 = fbCtrl.getState();

fbCtrl.destroy();
const remainingClick = (listeners.click || []).length;

process.stdout.write(JSON.stringify({ fallbackHtml, fullHtml, mat90Html, stateAfter90, remainingClick }));
"""
    out = _run_node(vm_script, tmp_path, payload={"fallback": fallback_payload, "full": full_payload})

    # Fallback honesty
    assert 'data-ar-options-available="false"' in out["fallbackHtml"]
    assert "PAPER_SHADOW_ONLY · DERIBIT/OKX FEES UNVERIFIED" in out["fallbackHtml"]
    assert "WAVE 12 STAGED" in out["fallbackHtml"]

    # Full SVI + 25D skew + funding-financed OTM put crash ladder
    full = out["fullHtml"]
    assert 'data-ar-options-available="true"' in full
    assert "PAPER_SHADOW_ONLY · DERIBIT/OKX FEES UNVERIFIED" in full
    for kpi in ("static_arb", "atm_skew", "tail_budget", "lookahead"):
        assert f'data-ar-opt-kpi="{kpi}"' in full
    assert "ARBITRAGE-FREE" in full
    assert "$0 Principal" in full
    assert "SHORT_RR25" in full
    assert "30D" in full and "90D" in full
    assert '<svg data-ar-svg="svi-smile" viewBox="0 0 420 240"' in full
    assert '<svg data-ar-svg="crash-payoff" viewBox="0 0 420 240"' in full
    assert "#d6fb3e" in full and "#38e8d6" in full and "#ff8a94" in full
    assert "ATM k=0" in full
    assert "g(k)&gt;=0 ARB-FREE" in full or "g(k)>=0 ARB-FREE" in full
    assert "$0 PRINCIPAL" in full
    assert "NaN" not in full and "Infinity" not in full
    for shock in ("-10%", "-20%", "-30%", "-40%", "-50%"):
        assert f'data-ar-crash-shock="{shock}"' in full

    assert out["stateAfter90"]["maturity"] == "90D"
    assert "79,398.00" in out["mat90Html"]
    assert "78,386.00" not in out["mat90Html"]
    assert out["remainingClick"] == 0


def test_node_vm_xss_escaping_htmlparser_dom_audit(tmp_path):
    """Inject hostile XSS strings across Arsenal, Dossier, SVG labels & Options and verify zero DOM escape."""
    arsenal_payload = AD.build_arsenal_payload(root=ROOT, as_of_utc="2026-11-22T00:00:00Z")
    arsenal_payload["benchmark_cert"] = {"available": True, "source": "apex.fund.benchmark_certifier", **_sample_wave11_benchmark_payload()}
    arsenal_payload["benchmark_cert"]["stacks"][0]["display_name"] = HOSTILE_XSS_STRINGS[0]
    arsenal_payload["benchmark_cert"]["stacks"][0]["pillar_scores"][0]["name"] = HOSTILE_XSS_STRINGS[5]

    arsenal_payload["honest_banner"] = HOSTILE_XSS_STRINGS[0] + " " + HOSTILE_XSS_STRINGS[1]
    eng0 = arsenal_payload["frontier_catalog"][0]
    eng0_id = eng0["engine_id"]
    eng0["display_name"] = HOSTILE_XSS_STRINGS[2]
    eng0["economic_edge"] = HOSTILE_XSS_STRINGS[3]
    eng0["math_model"] = HOSTILE_XSS_STRINGS[0] + " " + HOSTILE_XSS_STRINGS[2]
    eng0["cost_model"] = HOSTILE_XSS_STRINGS[3] + " " + HOSTILE_XSS_STRINGS[5]
    eng0["promotion_gate"] = HOSTILE_XSS_STRINGS[1] + " " + HOSTILE_XSS_STRINGS[4]
    eng0["regime_affinity"] = [HOSTILE_XSS_STRINGS[0], "CALM_CARRY"]
    eng0["module_path"] = HOSTILE_XSS_STRINGS[4]
    eng0["honest_status"] = HOSTILE_XSS_STRINGS[5]

    opt_payload = _sample_wave12_options_payload()
    opt_payload["honest_banner"] = HOSTILE_XSS_STRINGS[0]
    opt_payload["underlying"] = HOSTILE_XSS_STRINGS[1]
    opt_payload["skew_arb_signal"]["action"] = HOSTILE_XSS_STRINGS[2] + " " + HOSTILE_XSS_STRINGS[5]

    vm_script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const data = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const sandbox = { window: {}, globalThis: {} };
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(code, sandbox, { filename: "arsenal_viz.js" });
const arsenalHtml = sandbox.ApexArsenal.renderArsenalView(data.arsenal, { inspectedEngineId: data.inspectId });
const arsenalSearchHtml = sandbox.ApexArsenal.renderArsenalView(data.arsenal, { search: "<script>alert(9)</script>" });
const optionsHtml = sandbox.ApexArsenal.renderOptionsView(data.options, {});
process.stdout.write(JSON.stringify({ arsenalHtml, arsenalSearchHtml, optionsHtml }));
"""
    out = _run_node(
        vm_script,
        tmp_path,
        payload={"arsenal": arsenal_payload, "options": opt_payload, "inspectId": eng0_id},
    )

    allowed_svg_ids = {"radar", "capacity", "svi-smile", "crash-payoff"}
    for label, rendered in (
        ("arsenal", out["arsenalHtml"]),
        ("arsenal_search", out["arsenalSearchHtml"]),
        ("options", out["optionsHtml"]),
    ):
        parser = _StrictDomAuditParser()
        parser.feed(rendered)
        assert "script" not in parser.tags, f"Unescaped <script> tag in {label} DOM!"
        assert "img" not in parser.tags, f"Unescaped <img> tag in {label} DOM!"
        for svg_attrs in parser.svg_tags:
            assert svg_attrs.get("data-ar-svg") in allowed_svg_ids, f"Unescaped rogue <svg> tag in {label}: {svg_attrs}"
            assert "onload" not in svg_attrs, f"onload handler on <svg> in {label}"
        for tag, attr, val in parser.attrs:
            assert not attr.startswith("on"), f"Inline handler {attr} on <{tag}> in {label}"
            if val is not None:
                assert "javascript:" not in val.lower(), f"javascript: URI in {attr} on <{tag}> in {label}"

    assert f'data-ar-dossier="{eng0_id}"' in out["arsenalHtml"]
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in out["arsenalHtml"]
    assert "&lt;img src=x onerror=alert(&#39;xss&#39;)&gt;" in out["arsenalHtml"]
    assert "&lt;/section&gt;&lt;svg onload=alert(4)&gt;" in out["arsenalHtml"]
    assert "&lt;script&gt;alert(9)&lt;/script&gt;" in out["arsenalSearchHtml"]
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in out["optionsHtml"]


# ------------------------------------------------------------------ 6. Repository Security Audit Gate
def test_security_audit_zero_violations():
    report = security_audit.run_audit(ROOT)
    assert report["ok"] is True, f"Security audit failed: {report['findings']}"
    assert len(report["findings"]) == 0, f"Unexpected security audit findings: {report['findings']}"
