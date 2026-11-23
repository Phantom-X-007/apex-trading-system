"""Comprehensive offline test suite for Wave 10:
  - New Alpha Engine #1: apex/alpha/basis_term_structure_alpha.py
  - New Alpha Engine #2: apex/alpha/liquidation_cascade_rebound.py
  - New Alpha Engine #3: apex/alpha/lst_peg_yield_arb.py
  - New Best Stack Orchestrator: apex/fund/apex_prime_superstack.py

Covers:
  1. Pure AST stdlib / zero-network / zero-live-order / PAPER_SHADOW_ONLY invariants
  2. Mandatory Lookahead Shuffling Tests on ALL 3 new alpha engines + superstack allocator
  3. Execution realism (net < gross, zero mid-fill optimism, partial fills, min notional)
  4. Fail-closed validation (NaN, Inf, stale timestamps, unarrived data, crossed books, contagion)
  5. Engine-specific invariants (basis slope/roll/liq buffer; Hawkes decay anti-knife-catching &
     toxic OI veto; LST queue carry latency & incomplete credit telemetry cap)
  6. APEX Prime v3 Super-Stack: 12 sleeves / 5 buckets, ENB maximization, 35% bucket & 20% sleeve
     caps, >=6 active sleeves, 4-regime scaling, GP rebalancing, Purged Walk-Forward OOS, DSR/PBO,
     7-crisis stress replay, 5-stack comparison matrix, and RFC-8259 strict JSON payload.
"""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path
import sys
import pytest

from apex.alpha import basis_term_structure_alpha as basis_eng
from apex.alpha import liquidation_cascade_rebound as cascade_eng
from apex.alpha import lst_peg_yield_arb as lst_eng
from apex.fund import apex_prime_superstack as prime

REPO_ROOT = Path(__file__).resolve().parents[1]

WAVE10_MODULES = (
    REPO_ROOT / "apex" / "alpha" / "basis_term_structure_alpha.py",
    REPO_ROOT / "apex" / "alpha" / "liquidation_cascade_rebound.py",
    REPO_ROOT / "apex" / "alpha" / "lst_peg_yield_arb.py",
    REPO_ROOT / "apex" / "fund" / "apex_prime_superstack.py",
)

FORBIDDEN_IMPORTS = frozenset({
    "numpy",
    "pandas",
    "scipy",
    "sklearn",
    "torch",
    "requests",
    "httpx",
    "aiohttp",
    "urllib",
    "http",
    "socket",
    "ssl",
    "ftplib",
    "smtplib",
    "xmlrpc",
    "subprocess",
    "os",
    "pathlib",
    "shutil",
    "ccxt",
    "web3",
    "eth_account",
    "hyperliquid",
    "solana",
    "solders",
    "keyring",
    "pickle",
    "marshal",
})


# ---------------------------------------------------------------------------
# 1. AST Pure-Stdlib, Zero-Network, Zero-Live-Order & Mode Checks
# ---------------------------------------------------------------------------
def test_wave10_modules_pure_stdlib_zero_network_zero_live_ast() -> None:
    allowed_internal = {
        "apex.alpha",
        "apex.alpha.basis_term_structure_alpha",
        "apex.alpha.liquidation_cascade_rebound",
        "apex.alpha.lst_peg_yield_arb",
    }
    stdlib_names = set(sys.stdlib_module_names)

    for path in WAVE10_MODULES:
        assert path.is_file(), f"Missing module {path}"
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in FORBIDDEN_IMPORTS, f"Forbidden import {alias.name} in {path.name}"
                    assert top in stdlib_names or alias.name in allowed_internal, (
                        f"Non-stdlib import {alias.name} in {path.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module and node.module != "apex.trials":
                top = node.module.split(".")[0]
                assert not node.module.startswith("apex.live"), f"Live import in {path.name}"
                assert top not in FORBIDDEN_IMPORTS, f"Forbidden import-from {node.module} in {path.name}"
                if top != "apex":
                    assert top in stdlib_names, f"Non-stdlib import-from {node.module} in {path.name}"
                else:
                    assert node.module in allowed_internal, f"Disallowed internal import {node.module} in {path.name}"


def test_wave10_paper_shadow_only_and_fail_closed_config_guards() -> None:
    assert basis_eng.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert basis_eng.LIVE_ORDER_CAPABLE is False
    assert cascade_eng.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert cascade_eng.LIVE_ORDER_CAPABLE is False
    assert lst_eng.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert lst_eng.LIVE_ORDER_CAPABLE is False
    assert prime.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert prime.LIVE_ORDER_CAPABLE is False
    assert prime.APEX_PRIME_V3_STACK.mode == "PAPER_SHADOW_ONLY"
    assert prime.APEX_PRIME_V3_STACK.live_order_capable is False
    assert prime.APEX_PRIME_V3_STACK.candidate_status == "UNREGISTERED_RESEARCH_CANDIDATE"

    with pytest.raises(ValueError):
        basis_eng.BasisConfig(execution_mode="LIVE")
    with pytest.raises(ValueError):
        basis_eng.BasisConfig(live_order_capable=True)
    with pytest.raises(ValueError):
        cascade_eng.CascadeReboundConfig(execution_mode="MAINNET")
    with pytest.raises(ValueError):
        cascade_eng.CascadeReboundConfig(live_order_capable=True)
    with pytest.raises(ValueError):
        lst_eng.LstPegConfig(execution_mode="LIVE")
    with pytest.raises(ValueError):
        lst_eng.LstPegConfig(live_order_capable=True)
    with pytest.raises(ValueError):
        prime.PrimeAllocatorConfig(mode="LIVE")
    with pytest.raises(ValueError):
        prime.PrimeAllocatorConfig(live_order_capable=True)


# ---------------------------------------------------------------------------
# 2. Engine #1 — Basis Term-Structure Roll & Cash-and-Carry Basis Slope
# ---------------------------------------------------------------------------
def test_basis_term_structure_lookahead_shuffling() -> None:
    bars = basis_eng.make_synthetic_basis_series(n_bars=120, seed=77)
    res = basis_eng.run_lookahead_shuffling_test(bars, cutoff_idx=60, seed=999)
    assert res["passed"] is True
    assert res["mismatches"] == 0
    assert res["checked_prefix_bars"] == 61


def test_basis_term_structure_math_realism_and_fail_closed() -> None:
    # Exact funding annualization across 1h vs 8h clocks
    assert math.isclose(basis_eng.annualize_funding_rate(0.0001, 8), 0.1095, rel_tol=1e-9)
    assert math.isclose(basis_eng.annualize_funding_rate(0.0000125, 1), 0.1095, rel_tol=1e-9)

    bars = basis_eng.make_synthetic_basis_series(n_bars=180, seed=42)
    bt = basis_eng.backtest_basis_term_structure(bars)
    assert bt["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert bt["live_order_capable"] is False
    assert bt["total_trades"] > 0
    assert bt["cost_breakdown"]["spread_cost"] > 0.0
    assert bt["cost_breakdown"]["fee_cost"] > 0.0
    assert bt["cost_breakdown"]["slippage_cost"] > 0.0
    # Execution realism: net cumulative return strictly less than gross when costs occur
    assert bt["net_metrics"]["cumulative_return"] < bt["gross_metrics"]["cumulative_return"]

    # Double-cost stress strictly lowers net return
    bt_2x = basis_eng.backtest_basis_term_structure(bars, cfg=basis_eng.BasisConfig(cost_mult=2.0))
    assert bt_2x["net_metrics"]["cumulative_return"] < bt["net_metrics"]["cumulative_return"]

    # Fail-closed checks: NaN, Inf, stale quote, unarrived future quote, insufficient liq buffer
    cfg = basis_eng.BasisConfig()
    good = bars[10]

    nan_bar = basis_eng.BasisBar(**{**good.__dict__, "spot_px": float("nan")})
    sig_nan, _ = basis_eng.compute_basis_signal_bar(nan_bar, good.arrival_ts_ms, None, 0.0, cfg)
    assert sig_nan.status == "REJECT_INVALID" and sig_nan.target_weight == 0.0

    inf_bar = basis_eng.BasisBar(**{**good.__dict__, "perp_funding_rate": float("inf")})
    sig_inf, _ = basis_eng.compute_basis_signal_bar(inf_bar, good.arrival_ts_ms, None, 0.0, cfg)
    assert sig_inf.status == "REJECT_INVALID" and sig_inf.target_weight == 0.0

    sig_stale, _ = basis_eng.compute_basis_signal_bar(good, good.event_ts_ms + cfg.max_staleness_ms + 1, None, 0.0, cfg)
    assert sig_stale.status == "REJECT_STALE" and sig_stale.target_weight == 0.0

    sig_future, _ = basis_eng.compute_basis_signal_bar(good, good.arrival_ts_ms - 1, None, 0.0, cfg)
    assert sig_future.status == "REJECT_UNARRIVED" and sig_future.target_weight == 0.0

    thin_margin_bar = basis_eng.BasisBar(**{**good.__dict__, "margin_haircut": 0.45})
    sig_liq, _ = basis_eng.compute_basis_signal_bar(thin_margin_bar, good.arrival_ts_ms, None, 0.0, cfg)
    assert sig_liq.status == "REJECT_LIQ_BUFFER" and sig_liq.target_weight == 0.0

    # Strict RFC-8259 JSON serialization
    encoded = basis_eng.dumps_strict_json(bt)
    assert "NaN" not in encoded and "Infinity" not in encoded


# ---------------------------------------------------------------------------
# 3. Engine #2 — Post-Cascade Mechanical Liquidation Rebound
# ---------------------------------------------------------------------------
def test_cascade_rebound_lookahead_shuffling() -> None:
    bars = cascade_eng.make_synthetic_cascade_series(n_bars=140, seed=55)
    res = cascade_eng.run_lookahead_shuffling_test(bars, cutoff_idx=70, seed=1234)
    assert res["passed"] is True
    assert res["mismatches"] == 0
    assert res["checked_prefix_bars"] == 71


def test_cascade_rebound_anti_knife_catching_toxic_veto_and_realism() -> None:
    bars = cascade_eng.make_synthetic_cascade_series(n_bars=260, seed=42)
    cfg = cascade_eng.CascadeReboundConfig()
    sigs = cascade_eng.generate_cascade_rebound_signals(bars, cfg)

    # Never catches a falling knife on peak cascade bar (t=45, 115, 195): MUST stay flat!
    for peak_t in (45, 115, 195):
        assert sigs[peak_t].target_weight == 0.0, f"Entered during peak falling knife at bar {peak_t}!"
        assert sigs[peak_t].state in ("CASCADE_ACTIVE_WAIT", "EXHAUSTION_INCOMPLETE_WAIT", "NEUTRAL")

    # Toxic informed crash (rising OI at t=160) MUST trigger TOXIC_VETO and stay flat!
    assert sigs[160].state == "TOXIC_VETO"
    assert sigs[160].target_weight == 0.0

    # Must actually fire mechanical rebounds after Hawkes decay + OI flush + replenishment!
    rebound_bars = [i for i, s in enumerate(sigs) if s.state == "REBOUND_LONG"]
    assert len(rebound_bars) >= 2
    for i in rebound_bars:
        # On fresh entry bar, verify Hawkes intensity decayed below decay_ratio * peak!
        if i > 0 and sigs[i - 1].direction == 0:
            assert sigs[i].hawkes_lambda <= cfg.decay_ratio * sigs[i].hawkes_peak + 1e-9
            assert sigs[i].oi_flush_pct >= cfg.min_oi_flush_pct - 1e-9
            assert sigs[i].replenish_ratio >= cfg.min_replenish_ratio - 1e-9
            assert sigs[i].stop_px is not None and sigs[i].stop_px < bars[i].close_px

    # Execution realism: net strictly less than gross after spread + taker fee + slippage
    bt = cascade_eng.backtest_cascade_rebound(bars, cfg)
    assert bt["total_trades"] > 0
    assert bt["cost_breakdown"]["spread_cost"] > 0.0
    assert bt["cost_breakdown"]["fee_cost"] > 0.0
    assert bt["net_metrics"]["cumulative_return"] < bt["gross_metrics"]["cumulative_return"]

    # Fail-closed on NaN / stale / unarrived
    bad_bars = list(bars[:20])
    b10 = bad_bars[10]
    bad_bars[10] = cascade_eng.CascadeBar(**{**b10.__dict__, "oi_base": float("nan")})
    bad_sigs = cascade_eng.generate_cascade_rebound_signals(bad_bars, cfg)
    assert bad_sigs[10].state == "REJECT_INVALID" and bad_sigs[10].target_weight == 0.0

    stale_ts = [b.arrival_ts_ms for b in bars[:20]]
    stale_ts[12] = bars[12].event_ts_ms + cfg.max_staleness_ms + 5000
    stale_sigs = cascade_eng.generate_cascade_rebound_signals(bars[:20], cfg, decision_ts_series=stale_ts)
    assert stale_sigs[12].state == "REJECT_STALE" and stale_sigs[12].target_weight == 0.0


# ---------------------------------------------------------------------------
# 4. Engine #3 — LST/LRT & Yield-Curve Peg-Dislocation Arb
# ---------------------------------------------------------------------------
def test_lst_peg_arb_lookahead_shuffling() -> None:
    bars = lst_eng.make_synthetic_lst_peg_series(n_bars=120, seed=88, pair="wstETH/ETH")
    res = lst_eng.run_lookahead_shuffling_test(bars, cutoff_idx=60, seed=4321)
    assert res["passed"] is True
    assert res["mismatches"] == 0
    assert res["checked_prefix_bars"] == 61


def test_lst_peg_arb_queue_latency_incomplete_credit_and_solvency() -> None:
    cfg = lst_eng.LstPegConfig()
    base_ts = 1_735_689_600_000

    # Test all 4 canonical pairs + verify longer queue_days strictly reduces net edge!
    for pair in lst_eng.CANONICAL_LST_PAIRS:
        short_q = lst_eng.LstPegBar(
            event_ts_ms=base_ts,
            arrival_ts_ms=base_ts + 200,
            pair=pair,
            market_bid=0.982,
            market_ask=0.983,
            redemption_nav=1.000,
            queue_days=3.0,
            queue_funding_rate_apr=0.08,
            perp_funding_apr=0.05,
            credit_score=95.0,
            collateral_backing_ratio=1.0,
            tvl_usd=800_000_000.0,
            depeg_velocity_bp_per_h=10.0,
            requires_perp_hedge=(pair in ("wstETH/ETH", "jitoSOL/SOL")),
        )
        long_q = lst_eng.LstPegBar(**{**short_q.__dict__, "queue_days": 30.0})
        s_short, _, _ = lst_eng.compute_lst_peg_signal_bar(short_q, short_q.arrival_ts_ms, cfg)
        s_long, _, _ = lst_eng.compute_lst_peg_signal_bar(long_q, long_q.arrival_ts_ms, cfg)
        assert s_short.action == "ARB_DISCOUNT_REDEEM" and s_short.target_weight > 0.0
        assert s_long.queue_carry_cost_bp > s_short.queue_carry_cost_bp
        assert s_long.net_edge_bp < s_short.net_edge_bp

    # Incomplete credit telemetry MUST apply conservative haircut AND cap weight <= 25% of max!
    complete_bar = lst_eng.LstPegBar(
        event_ts_ms=base_ts,
        arrival_ts_ms=base_ts + 200,
        pair="wstETH/ETH",
        market_bid=0.960,
        market_ask=0.961,
        redemption_nav=1.000,
        queue_days=4.0,
        queue_funding_rate_apr=0.05,
        credit_score=95.0,
        collateral_backing_ratio=1.0,
        tvl_usd=1_000_000_000.0,
        depeg_velocity_bp_per_h=15.0,
    )
    incomplete_bar = lst_eng.LstPegBar(**{**complete_bar.__dict__, "credit_score": None, "tvl_usd": None})
    s_comp, _, _ = lst_eng.compute_lst_peg_signal_bar(complete_bar, complete_bar.arrival_ts_ms, cfg)
    s_inc, _, _ = lst_eng.compute_lst_peg_signal_bar(incomplete_bar, incomplete_bar.arrival_ts_ms, cfg)
    assert s_comp.credit_telemetry_complete is True
    assert s_inc.credit_telemetry_complete is False
    assert s_inc.credit_haircut_bp >= cfg.incomplete_credit_haircut_bp
    assert s_inc.effective_weight_cap <= cfg.max_position_weight * cfg.incomplete_credit_weight_cap_mult + 1e-9
    assert s_inc.target_weight <= s_inc.effective_weight_cap + 1e-9
    assert s_inc.target_weight < s_comp.target_weight

    # Solvency / death-spiral vetoes MUST force flat
    low_backing = lst_eng.LstPegBar(**{**complete_bar.__dict__, "collateral_backing_ratio": 0.85})
    s_veto, _, cd = lst_eng.compute_lst_peg_signal_bar(low_backing, low_backing.arrival_ts_ms, cfg)
    assert s_veto.action == "VETO_BACKING_BREACH" and s_veto.target_weight == 0.0 and cd == cfg.solvency_cooldown_bars

    fast_depeg = lst_eng.LstPegBar(**{**complete_bar.__dict__, "depeg_velocity_bp_per_h": 280.0})
    s_vel, _, _ = lst_eng.compute_lst_peg_signal_bar(fast_depeg, fast_depeg.arrival_ts_ms, cfg)
    assert s_vel.action == "VETO_DEPEG_VELOCITY" and s_vel.target_weight == 0.0

    # Execution realism in full backtest: net < gross
    series = lst_eng.make_synthetic_lst_peg_series(n_bars=180, seed=42, pair="jitoSOL/SOL")
    bt = lst_eng.backtest_lst_peg_arb(series, cfg)
    assert bt["total_trades"] > 0
    assert bt["cost_breakdown"]["dex_swap_cost"] > 0.0
    assert bt["cost_breakdown"]["gas_bridge_cost"] > 0.0
    assert bt["net_metrics"]["cumulative_return"] < bt["gross_metrics"]["cumulative_return"]

    # Fail-closed on NaN / stale
    nan_bar = lst_eng.LstPegBar(**{**complete_bar.__dict__, "redemption_nav": float("nan")})
    s_nan, _, _ = lst_eng.compute_lst_peg_signal_bar(nan_bar, nan_bar.arrival_ts_ms, cfg)
    assert s_nan.action == "REJECT_INVALID" and s_nan.target_weight == 0.0


# ---------------------------------------------------------------------------
# 5. APEX Prime v3 Super-Stack Orchestrator Tests
# ---------------------------------------------------------------------------
def test_prime_v3_structure_lookahead_and_hard_caps() -> None:
    stack = prime.APEX_PRIME_V3_STACK
    assert len(stack.sleeves) == 12
    assert len(stack.risk_buckets) == 5

    expected_sleeves = {
        "hl_core_v2_turbo",
        "weekend_fade_v2_meta",
        "bayes_trend_v2_smart",
        "unlock_v2_beta_neutral",
        "basis_term_structure_alpha",
        "lst_peg_yield_arb",
        "cross_venue_funding_arb",
        "whalley_wilmott_gamma_scalp",
        "rough_vol_var_swap",
        "stoikov_ofi_maker",
        "liquidation_cascade_rebound",
        "causal_whale_flow",
    }
    assert set(stack.sleeve_ids) == expected_sleeves

    sleeve_returns, market_ctx = prime.build_synthetic_prime_panel(n_days=200, seed=20261122)

    # Mandatory Super-Stack Lookahead Shuffling Test
    la = prime.run_superstack_lookahead_test(sleeve_returns, market_ctx, cutoff_idx=100, seed=31415)
    assert la["passed"] is True
    assert la["weight_mismatches"] == 0
    assert la["regime_mismatches"] == 0
    assert la["return_mismatches"] == 0

    # Verify hard constraints at EVERY bar: sleeve <= 20%, bucket <= 35%, active >= 6, regime scaling
    cfg = prime.PrimeAllocatorConfig()
    bt = prime.run_prime_v3_backtest(sleeve_returns, market_ctx, cfg=cfg, stack=stack)
    sleeve_to_bucket = {s.sleeve_id: s.risk_bucket for s in stack.sleeves}

    calm_grosses = []
    stress_grosses = []
    contagion_grosses = []

    for w_bar, reg in zip(bt["weight_history"], bt["regime_history"]):
        assert max(w_bar) <= 0.20 + 1e-6, f"Sleeve cap > 20% breached: {max(w_bar)}"
        assert min(w_bar) >= -1e-9
        b_sums = {b: 0.0 for b in stack.risk_buckets}
        for sid, wv in zip(stack.sleeve_ids, w_bar):
            b_sums[sleeve_to_bucket[sid]] += wv
        assert max(b_sums.values()) <= 0.35 + 1e-6, f"Bucket cap > 35% breached: {b_sums}"

        gross = sum(w_bar)
        if reg != prime.REGIME_FAIL_CLOSED_HALT:
            active_cnt = sum(1 for x in w_bar if x >= 1e-4)
            assert active_cnt >= 6, f"Active sleeves {active_cnt} < 6 under {reg}"
        if reg == prime.REGIME_CALM_CARRY:
            calm_grosses.append(gross)
        elif reg == prime.REGIME_HIGH_VOL_STRESS:
            stress_grosses.append(gross)
        elif reg == prime.REGIME_CONTAGION_DEFENSE:
            contagion_grosses.append(gross)

    assert calm_grosses and stress_grosses and contagion_grosses
    # Hard regime gross ceilings ALWAYS hold under GP rebalancing:
    assert max(contagion_grosses) <= 0.35 + 1e-6
    assert max(stress_grosses) <= 0.65 + 1e-6
    assert max(calm_grosses) <= 1.00 + 1e-6
    # Mean exposure strictly scales down from calm -> high-vol stress -> contagion defense
    mean_calm = sum(calm_grosses) / len(calm_grosses)
    mean_stress = sum(stress_grosses) / len(stress_grosses)
    mean_contagion = sum(contagion_grosses) / len(contagion_grosses)
    assert mean_contagion < mean_stress < mean_calm

    # Execution realism: net strictly less than gross
    assert bt["net_metrics"]["cumulative_return"] < bt["gross_metrics"]["cumulative_return"]

    # GP partial rebalancing strictly lowers turnover vs instantaneous full rebalancing,
    # while instantaneous aim weights strictly respect regime gross tiers
    bt_no_gp = prime.run_prime_v3_backtest(sleeve_returns, market_ctx, cfg=cfg, stack=stack, use_gp_rebalance=False)
    assert bt["total_turnover"] < bt_no_gp["total_turnover"]
    aim_calm = [sum(w) for w, r in zip(bt_no_gp["weight_history"], bt_no_gp["regime_history"]) if r == prime.REGIME_CALM_CARRY]
    aim_stress = [sum(w) for w, r in zip(bt_no_gp["weight_history"], bt_no_gp["regime_history"]) if r == prime.REGIME_HIGH_VOL_STRESS]
    aim_cont = [sum(w) for w, r in zip(bt_no_gp["weight_history"], bt_no_gp["regime_history"]) if r == prime.REGIME_CONTAGION_DEFENSE]
    assert max(aim_cont) <= 0.35 + 1e-6 < min(aim_stress) <= 0.65 + 1e-6 < min(aim_calm) <= 1.00 + 1e-6


def test_prime_v3_enb_purged_wf_dsr_pbo_crisis_and_dashboard_json() -> None:
    sleeve_returns, market_ctx = prime.build_synthetic_prime_panel(n_days=240, seed=20261122)
    payload = prime.build_prime_stack_dashboard_payload(sleeve_returns, market_ctx)

    # Strict RFC-8259 JSON round-trip (zero NaN/Inf)
    raw_json = json.dumps(payload, allow_nan=False, sort_keys=True)
    parsed = json.loads(raw_json)
    assert parsed["stack_id"] == "APEX_PRIME_V3_STACK"
    assert parsed["mode"] == "PAPER_SHADOW_ONLY"
    assert parsed["live_order_capable"] is False
    assert parsed["candidate_status"] == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert parsed["governance"]["caps_satisfied"] is True
    assert parsed["lookahead_audit"]["passed"] is True

    # ENB diversity must materially exceed a single-sleeve bet (ENB > 4 across 12 orthogonal sleeves)
    assert parsed["diversification"]["avg_enb"] > 4.0
    assert parsed["diversification"]["active_sleeves"] >= 6

    # Purged Walk-Forward OOS bounds & honesty
    pwf = parsed["oos_validation"]["purged_walk_forward"]
    assert pwf["n_splits"] >= 3
    assert pwf["purge_bars"] >= 5 and pwf["embargo_bars"] >= 5
    assert pwf["total_oos_bars"] >= 80
    # Verify non-overlapping strictly causal fold bounds
    for f in pwf["folds"]:
        assert f["test_range"][0] > f["train_range"][1] + f["purge_gap_bars"] - 1

    # DSR & PBO bounds (and DSR strictly <= PSR because firm trials = 320 > 1)
    dsr = parsed["oos_validation"]["dsr"]
    psr = parsed["oos_validation"]["psr"]
    pbo = parsed["oos_validation"]["cscv_pbo"]["pbo"]
    assert 0.0 <= dsr <= 1.0
    assert 0.0 <= psr <= 1.0
    assert dsr <= psr + 1e-9
    assert 0.0 <= pbo <= 1.0
    assert parsed["oos_validation"]["cscv_pbo"]["n_cscv_splits"] == 70

    # 7-Crisis Stress Replay resilience
    stress = parsed["crisis_stress_replay"]
    assert stress["scenario_count"] == 7
    assert stress["all_crises_survived"] is True
    assert stress["worst_crisis_drawdown"] < 0.20

    # Side-by-Side Stack Comparison Matrix has all 5 required stacks
    matrix = {row["stack_name"]: row for row in parsed["stack_comparison_matrix"]}
    assert set(matrix.keys()) == {
        "hl_core",
        "stack_core",
        "stack_combo",
        "apex_all_weather_superstack",
        "apex_prime_v3",
    }
    # Prime v3 should have strictly higher ENB and lower worst crisis drawdown than single-sleeve hl_core
    assert math.isclose(matrix["hl_core"]["enb"], 1.0, abs_tol=1e-6)
    assert matrix["apex_prime_v3"]["enb"] > matrix["apex_all_weather_superstack"]["enb"] > matrix["hl_core"]["enb"]
    assert matrix["apex_prime_v3"]["worst_crisis_drawdown"] < matrix["hl_core"]["worst_crisis_drawdown"]
    # Honest, realistic Sharpe check (never fabricated/inflated double-digit Sharpes)
    assert -2.0 <= matrix["apex_prime_v3"]["net_sharpe"] <= 5.0


def test_prime_v3_fail_closed_on_nan_inf_and_stale_context() -> None:
    sleeve_returns, market_ctx = prime.build_synthetic_prime_panel(n_days=60, seed=11)

    # Corrupt bar 30 with NaN in one sleeve -> MUST halt to zero exposure at bar 30!
    bad_ret = {k: list(v) for k, v in sleeve_returns.items()}
    bad_ret["basis_term_structure_alpha"][30] = float("nan")

    # Corrupt bar 40 market context with Inf vol -> MUST halt to zero exposure at bar 40!
    bad_ctx = list(market_ctx)
    c40 = bad_ctx[40]
    bad_ctx[40] = prime.MarketContextBar(**{**c40.__dict__, "realized_vol_ann": float("inf")})

    # Make bar 45 stale -> MUST halt to zero exposure at bar 45!
    dec_ts = [c.arrival_ts_ms for c in bad_ctx]
    dec_ts[45] = bad_ctx[45].event_ts_ms + prime.PrimeAllocatorConfig().max_staleness_ms + 10_000

    bt = prime.run_prime_v3_backtest(bad_ret, bad_ctx, decision_ts_series=dec_ts)
    for bad_idx in (30, 40, 45):
        assert bt["regime_history"][bad_idx] == prime.REGIME_FAIL_CLOSED_HALT
        assert all(w == 0.0 for w in bt["weight_history"][bad_idx])
