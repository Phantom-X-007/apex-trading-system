"""Comprehensive institutional test suite for APEX Wave 14 Engine #5:
Causal Online Bandit & Bayesian Regime-Conditional Strategy Router
(`apex/fund/online_bandit_meta_router.py`).

Verifies:
  1. Pure Python stdlib AST purity (zero external deps, zero network/file I/O, zero live paths)
  2. Constitutional PAPER_SHADOW_ONLY & fail-closed PermissionError on live=True
  3. Exact bounded simplex conservation, [w_min, w_max] bounds, ENB >= min_enb, and L1 turnover cap
  4. Cold-sleeve fail-closed quarantine on NaN/Inf/stale/unhealthy/DD kill breach + hysteresis recovery
  5. Fail-closed global HALT on invalid/non-monotonic/stale/unarrived timestamps or all-quarantined sleeves
  6. Mandatory bit-for-bit lookahead shuffling invariance on OnlineBanditMetaRouter & simulation
  7. Head-to-head Bandit vs Static Equal-Weight on $200k across 10% LP, 35% Prop, and 50% Prop vol
  8. 1.0x / 1.5x / 2.0x / 3.0x cost stress monotonicity & execution realism (net < gross)
  9. Almgren-Chriss $100k -> $250M AUM capacity decay & closed-form breakeven AUM
 10. Purged Walk-Forward OOS, Bailey-Lopez de Prado DSR (N=320, FIRM_SR_SD=0.91), CSCV PBO (S=8)
 11. All 7 historical crypto crises (2020-03 .. 2025-10) survival & crisis DD improvement
 12. Strict RFC-8259 JSON serialization (`allow_nan=False`) & deterministic SHA-256 fingerprint.
"""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path
import random
import sys
import pytest

from apex.fund import online_bandit_meta_router as obmr
from apex.trials import REGISTRY_TRIALS

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "apex" / "fund" / "online_bandit_meta_router.py"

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
    "io",
    "tempfile",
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
# 1. Pure-Stdlib AST Purity, Zero Network/File I/O & Constitutional Guards
# ---------------------------------------------------------------------------
def test_pure_stdlib_zero_network_zero_io_zero_live_ast() -> None:
    assert MODULE_PATH.is_file()
    src = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(MODULE_PATH))
    stdlib_names = set(sys.stdlib_module_names)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top not in FORBIDDEN_IMPORTS, f"Forbidden import {alias.name}"
                assert top in stdlib_names, f"Non-stdlib import {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
            top = node.module.split(".")[0]
            assert not node.module.startswith("apex.live"), f"Forbidden live import {node.module}"
            assert top not in FORBIDDEN_IMPORTS, f"Forbidden import-from {node.module}"
            assert top in stdlib_names, f"Non-stdlib import-from {node.module}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in {"open", "eval", "exec", "__import__"}, (
                    f"Forbidden builtin call {node.func.id}()"
                )


def test_paper_shadow_only_and_live_true_permission_error() -> None:
    assert obmr.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert obmr.LIVE_ORDER_CAPABLE is False
    assert obmr.live_order_capable is False
    assert obmr.CANDIDATE_STATUS == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert obmr.ADVISORY_ONLY is True

    with pytest.raises(PermissionError):
        obmr.enforce_paper_shadow_only(live=True)
    with pytest.raises(PermissionError):
        obmr.enforce_paper_shadow_only(live_order_capable_flag=True)
    with pytest.raises(PermissionError):
        obmr.enforce_paper_shadow_only(execution_mode="MAINNET")
    with pytest.raises(PermissionError):
        obmr.BanditRouterConfig(live=True)
    with pytest.raises(PermissionError):
        obmr.BanditRouterConfig(live_order_capable=True)
    with pytest.raises(PermissionError):
        obmr.BanditRouterConfig(execution_mode="LIVE")
    with pytest.raises(PermissionError):
        obmr.OnlineBanditMetaRouter(live=True)

    router = obmr.OnlineBanditMetaRouter()
    sleeves = router.sleeve_names
    zeros = {s: 0.0 for s in sleeves}
    vols = {s: 0.01 for s in sleeves}
    with pytest.raises(PermissionError):
        router.step(zeros, vols, zeros, obmr.REGIME_CALM_CARRY, live=True)

    panel = obmr.build_synthetic_regime_panel(n_days=60, seed=7)
    with pytest.raises(PermissionError):
        obmr.simulate_bandit_vs_static_equal_weight(
            panel["sleeve_returns"], panel["regime_labels"], live=True
        )
    with pytest.raises(PermissionError):
        obmr.build_bandit_router_summary(starting_capital_usd=200_000.0, n_days=60, live=True)


# ---------------------------------------------------------------------------
# 2. Exact Bounded Simplex + ENB Floor Projection (`project_simplex_bounded`)
# ---------------------------------------------------------------------------
def test_project_simplex_bounded_exact_invariants_and_edge_cases() -> None:
    test_vectors = [
        [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        [0.95, 0.05, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        [1e7, 5e6, 1e4, 1.0, 0.0, 0.0, 0.0, 0.0],
        [-3.0, 5.0, 2.5, -1.0, 0.2, 0.1, -0.5, 4.0],
        [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        [0.25, 0.25, 0.25, 0.25, 0.0, 0.0, 0.0, 0.0],
        [0.18, 0.16, 0.14, 0.12, 0.11, 0.10, 0.10, 0.09],
    ]

    for vec in test_vectors:
        w = obmr.project_simplex_bounded(vec, w_min=0.02, w_max=0.25, min_enb=5.0)
        assert len(w) == len(vec)
        assert abs(sum(w) - 1.0) < 1e-12, f"Simplex violated: sum={sum(w)}"
        assert all(0.02 - 1e-12 <= wi <= 0.25 + 1e-12 for wi in w), f"Bounds violated: {w}"
        enb = 1.0 / sum(wi * wi for wi in w)
        assert enb >= 5.0 - 1e-12, f"ENB floor violated: enb={enb}"
        # Idempotence: projecting again returns identical weights
        w2 = obmr.project_simplex_bounded(w, w_min=0.02, w_max=0.25, min_enb=5.0)
        assert all(abs(a - b) < 1e-12 for a, b in zip(w, w2))

    # Case where box bounds alone permit ENB < min_enb (w_max=0.60 allows [0.60, 0.28, 0.02...], ENB ~ 2.26)
    # ENB shrinkage MUST kick in and enforce ENB >= 5.5 while preserving [0.02, 0.60] and sum == 1.0!
    spike = [0.80, 0.18, 0.02, 0.0, 0.0, 0.0, 0.0, 0.0]
    w_shrunk = obmr.project_simplex_bounded(spike, w_min=0.02, w_max=0.60, min_enb=5.5)
    assert abs(sum(w_shrunk) - 1.0) < 1e-12
    assert all(0.02 - 1e-12 <= wi <= 0.60 + 1e-12 for wi in w_shrunk)
    enb_shrunk = 1.0 / sum(wi * wi for wi in w_shrunk)
    assert enb_shrunk >= 5.5 - 1e-12
    # Must preserve strict ranking of the original spike
    assert w_shrunk[0] > w_shrunk[1] > w_shrunk[2] >= w_shrunk[3]

    # Exact max ENB == n forces uniform 1/n
    w_unif = obmr.project_simplex_bounded(spike, w_min=0.02, w_max=0.60, min_enb=8.0)
    assert all(abs(wi - 0.125) < 1e-12 for wi in w_unif)

    # Mapping API + custom equal-risk prior
    raw_map = {f"s{i}": float(10 - i) for i in range(8)}
    prior_map = {f"s{i}": 1.0 / (0.005 + 0.002 * i) for i in range(8)}
    w_map = obmr.project_simplex_bounded(
        raw_map, w_min=0.02, w_max=0.25, min_enb=5.5, prior_weights=prior_map
    )
    assert set(w_map.keys()) == set(raw_map.keys())
    assert abs(sum(w_map.values()) - 1.0) < 1e-12
    assert all(0.02 - 1e-12 <= wi <= 0.25 + 1e-12 for wi in w_map.values())
    assert obmr.compute_weight_enb(w_map) >= 5.5 - 1e-12

    # Fail-closed on non-finite and infeasible inputs
    with pytest.raises(ValueError):
        obmr.project_simplex_bounded([0.5, float("nan"), 0.5], 0.0, 1.0, 1.0)
    with pytest.raises(ValueError):
        obmr.project_simplex_bounded([0.5, float("inf"), 0.5], 0.0, 1.0, 1.0)
    with pytest.raises(ValueError):
        obmr.project_simplex_bounded([], 0.0, 1.0, 1.0)
    with pytest.raises(ValueError):
        obmr.project_simplex_bounded([0.5, 0.5], w_min=0.6, w_max=1.0, min_enb=1.0)  # 2*0.6 > 1
    with pytest.raises(ValueError):
        obmr.project_simplex_bounded([0.5, 0.5], w_min=0.0, w_max=0.4, min_enb=1.0)  # 2*0.4 < 1
    with pytest.raises(ValueError):
        obmr.project_simplex_bounded([0.5, 0.5], w_min=0.0, w_max=1.0, min_enb=3.0)  # min_enb > n


# ---------------------------------------------------------------------------
# 3. OnlineBanditMetaRouter L1 Turnover Cap, Regime Adaptation & EXP3 Mode
# ---------------------------------------------------------------------------
def test_router_bounds_enb_l1_turnover_regime_adaptation_and_exp3() -> None:
    cfg = obmr.BanditRouterConfig(
        gamma=0.95,
        eta=0.45,
        w_min=0.02,
        w_max=0.25,
        min_enb=5.0,
        max_rebalance_l1=0.08,  # Strict tight L1 turnover cap per step!
    )
    router = obmr.OnlineBanditMetaRouter(config=cfg)
    sleeves = router.sleeve_names
    panel = obmr.build_synthetic_regime_panel(n_days=160, seed=101)

    vols = {s: 0.01 for s in sleeves}
    dds = {s: -0.01 for s in sleeves}
    bar_ts_list = panel["bar_ts_ms"]

    for t in range(160):
        ret_t = {s: panel["sleeve_returns"][s][t] for s in sleeves}
        ts = bar_ts_list[t]
        res = router.step(
            ret_t, vols, dds, panel["regime_labels"][t],
            bar_ts_ms=ts, arrival_ts_ms=ts + 100, decision_ts_ms=ts + 200,
        )

        assert res.halted is False
        assert res.quarantined_sleeves == ()
        w = res.weights
        assert abs(sum(w.values()) - 1.0) < 1e-12
        assert all(cfg.w_min - 1e-12 <= wi <= cfg.w_max + 1e-12 for wi in w.values())
        assert res.enb >= cfg.min_enb - 1e-12
        assert res.turnover_l1 <= cfg.max_rebalance_l1 + 1e-12, (
            f"L1 turnover {res.turnover_l1} exceeded cap {cfg.max_rebalance_l1} at step {t}"
        )
        assert res.theoretical_regret_bound > 0.0
        assert math.isfinite(res.empirical_return_regret)

    # Verify Bayesian regime adaptation tilts toward regime-aligned sleeves:
    # Run 15 calm-carry bars vs 15 trending-momentum bars with zero returns
    r_calm = obmr.OnlineBanditMetaRouter(config=obmr.BanditRouterConfig(max_rebalance_l1=0.50))
    r_trend = obmr.OnlineBanditMetaRouter(config=obmr.BanditRouterConfig(max_rebalance_l1=0.50))
    zero_r = {s: 0.0 for s in sleeves}
    for t in range(15):
        ts = bar_ts_list[t]
        res_c = r_calm.step(
            zero_r, vols, dds, obmr.REGIME_CALM_CARRY,
            bar_ts_ms=ts, arrival_ts_ms=ts + 100, decision_ts_ms=ts + 200,
        )
        res_t = r_trend.step(
            zero_r, vols, dds, obmr.REGIME_TRENDING_MOMENTUM,
            bar_ts_ms=ts, arrival_ts_ms=ts + 100, decision_ts_ms=ts + 200,
        )
    assert res_c.weights["core_turbo_30"] > res_c.weights["bayes_band"]
    assert res_c.weights["maker_rebate"] > res_c.weights["vol_convexity_hedge"]
    assert res_t.weights["bayes_band"] > res_t.weights["maker_rebate"]

    # EXP3 partial-feedback mode obeys all exact invariants too
    r_exp3 = obmr.OnlineBanditMetaRouter(
        config=obmr.BanditRouterConfig(exp3_exploration_eps=0.05, max_rebalance_l1=0.12)
    )
    for t in range(40):
        ret_t = {s: panel["sleeve_returns"][s][t] for s in sleeves}
        ts = bar_ts_list[t]
        res_e = r_exp3.step(
            ret_t, vols, dds, panel["regime_labels"][t],
            bar_ts_ms=ts, arrival_ts_ms=ts + 100, decision_ts_ms=ts + 200,
        )
        assert abs(sum(res_e.weights.values()) - 1.0) < 1e-12
        assert all(0.02 - 1e-12 <= wi <= 0.25 + 1e-12 for wi in res_e.weights.values())
        assert res_e.enb >= 5.0 - 1e-12
        assert res_e.turnover_l1 <= 0.12 + 1e-12


# ---------------------------------------------------------------------------
# 4. Cold-Sleeve Fail-Closed Quarantine (NaN / Inf / Stale / DD Kill) & Halts
# ---------------------------------------------------------------------------
def test_cold_sleeve_quarantine_and_fail_closed_halts() -> None:
    cfg = obmr.BanditRouterConfig(
        dd_kill_threshold=0.12,
        dd_recovery_threshold=0.06,
        max_rebalance_l1=0.05,  # Even tiny L1 cap MUST NOT delay quarantine drop to 0.0!
    )
    router = obmr.OnlineBanditMetaRouter(config=cfg)
    sleeves = router.sleeve_names
    base_ret = {s: 0.001 for s in sleeves}
    base_vol = {s: 0.01 for s in sleeves}
    base_dd = {s: -0.02 for s in sleeves}
    base_health = {s: True for s in sleeves}
    t_base = 1_735_689_600_000
    day_ms = 86_400_000

    # Step 1: NaN return on core_turbo_30 + DD kill breach (-0.15) on maker_rebate + stale health on weekend_fade
    ret1 = {**base_ret, "core_turbo_30": float("nan")}
    dd1 = {**base_dd, "maker_rebate": -0.15}
    health1 = {**base_health, "weekend_fade": {"healthy": True, "age_ms": cfg.max_staleness_ms + 1}}

    res1 = router.step(
        ret1, base_vol, dd1, obmr.REGIME_CALM_CARRY, sleeve_health=health1,
        bar_ts_ms=t_base, arrival_ts_ms=t_base + 100, decision_ts_ms=t_base + 200,
    )
    assert res1.halted is False
    assert set(res1.quarantined_sleeves) == {"core_turbo_30", "maker_rebate", "weekend_fade"}
    assert res1.weights["core_turbo_30"] == 0.0
    assert res1.weights["maker_rebate"] == 0.0
    assert res1.weights["weekend_fade"] == 0.0
    # Redistributed strictly to 5 surviving healthy sleeves summing to 1.0 with ENB >= 5.0!
    assert abs(sum(res1.weights.values()) - 1.0) < 1e-12
    assert res1.healthy_count == 5
    assert res1.enb >= 5.0 - 1e-12
    for s in sleeves:
        if s not in res1.quarantined_sleeves:
            assert res1.weights[s] >= cfg.w_min - 1e-12

    # Step 2: maker_rebate drawdown improves only to -0.09 (> recovery 0.06) -> stays quarantined (hysteresis!)
    dd2 = {**base_dd, "maker_rebate": -0.09}
    ts2 = t_base + day_ms
    res2 = router.step(
        base_ret, base_vol, dd2, obmr.REGIME_CALM_CARRY, sleeve_health=base_health,
        bar_ts_ms=ts2, arrival_ts_ms=ts2 + 100, decision_ts_ms=ts2 + 200,
    )
    assert "maker_rebate" in res2.quarantined_sleeves
    assert res2.weights["maker_rebate"] == 0.0
    assert "core_turbo_30" not in res2.quarantined_sleeves
    assert "weekend_fade" not in res2.quarantined_sleeves
    assert abs(sum(res2.weights.values()) - 1.0) < 1e-12

    # Step 3: maker_rebate recovers to -0.03 (<= 0.06) -> cleanly re-admitted
    dd3 = {**base_dd, "maker_rebate": -0.03}
    ts3 = t_base + 2 * day_ms
    res3 = router.step(
        base_ret, base_vol, dd3, obmr.REGIME_CALM_CARRY, sleeve_health=base_health,
        bar_ts_ms=ts3, arrival_ts_ms=ts3 + 100, decision_ts_ms=ts3 + 200,
    )
    assert res3.quarantined_sleeves == ()
    assert res3.weights["maker_rebate"] >= cfg.w_min - 1e-12
    assert abs(sum(res3.weights.values()) - 1.0) < 1e-12

    # Step 4: Inf vol on a sleeve -> immediate 0.0 quarantine
    vol4 = {**base_vol, "bayes_band": float("inf")}
    ts4 = t_base + 3 * day_ms
    res4 = router.step(
        base_ret, vol4, base_dd, obmr.REGIME_TRENDING_MOMENTUM, sleeve_health=base_health,
        bar_ts_ms=ts4, arrival_ts_ms=ts4 + 100, decision_ts_ms=ts4 + 200,
    )
    assert res4.weights["bayes_band"] == 0.0
    assert "bayes_band" in res4.quarantined_sleeves
    assert abs(sum(res4.weights.values()) - 1.0) < 1e-12

    # Step 5: All sleeves unhealthy -> fail-closed HALT (all weights 0.0)
    all_bad = {s: False for s in sleeves}
    ts5 = t_base + 4 * day_ms
    res5 = router.step(
        base_ret, base_vol, base_dd, obmr.REGIME_CALM_CARRY, sleeve_health=all_bad,
        bar_ts_ms=ts5, arrival_ts_ms=ts5 + 100, decision_ts_ms=ts5 + 200,
    )
    assert res5.halted is True
    assert res5.halt_reason == "ALL_SLEEVES_QUARANTINED"
    assert all(w == 0.0 for w in res5.weights.values())

    # Timestamp monotonicity & staleness fail-closed halt tests
    r_ts = obmr.OnlineBanditMetaRouter()
    t0 = 1_735_689_600_000
    ok_step = r_ts.step(base_ret, base_vol, base_dd, obmr.REGIME_CALM_CARRY, bar_ts_ms=t0, arrival_ts_ms=t0 + 100, decision_ts_ms=t0 + 200)
    assert ok_step.halted is False
    # Non-monotonic timestamp -> HALT
    bad_mono = r_ts.step(base_ret, base_vol, base_dd, obmr.REGIME_CALM_CARRY, bar_ts_ms=t0, arrival_ts_ms=t0 + 100, decision_ts_ms=t0 + 200)
    assert bad_mono.halted is True and bad_mono.halt_reason == "NON_MONOTONIC_TIMESTAMP"
    assert all(w == 0.0 for w in bad_mono.weights.values())
    # Future unarrived timestamp -> HALT
    bad_future = r_ts.step(base_ret, base_vol, base_dd, obmr.REGIME_CALM_CARRY, bar_ts_ms=t0 + 86_400_000, arrival_ts_ms=t0 + 86_400_500, decision_ts_ms=t0 + 86_400_100)
    assert bad_future.halted is True and bad_future.halt_reason == "UNARRIVED_FUTURE_TIMESTAMP"
    # Stale timestamp -> HALT
    bad_stale = r_ts.step(base_ret, base_vol, base_dd, obmr.REGIME_CALM_CARRY, bar_ts_ms=t0 + 86_400_000, arrival_ts_ms=t0 + 86_400_100, decision_ts_ms=t0 + 86_400_000 + cfg.max_staleness_ms + 1)
    assert bad_stale.halted is True and bad_stale.halt_reason == "STALE_TIMESTAMP"


# ---------------------------------------------------------------------------
# 5. Mandatory Bit-for-Bit Lookahead Shuffling Invariance Tests
# ---------------------------------------------------------------------------
def test_mandatory_bit_for_bit_lookahead_shuffling_router_and_simulation() -> None:
    panel = obmr.build_synthetic_regime_panel(n_days=180, seed=4242)
    sleeve_returns = panel["sleeve_returns"]
    regime_labels = panel["regime_labels"]
    bar_ts_list = panel["bar_ts_ms"]
    cutoff = 90

    # Part A: Direct OnlineBanditMetaRouter bit-for-bit prefix invariance
    rng = random.Random(9999)
    mut_returns = {}
    for sid, seq in sleeve_returns.items():
        tail = list(seq[cutoff + 1 :])
        rng.shuffle(tail)
        mut_returns[sid] = list(seq[: cutoff + 1]) + [x * -3.0 + rng.gauss(0.0, 0.03) for x in tail]
    mut_regimes = list(regime_labels[: cutoff + 1]) + [
        rng.choice(obmr.SUPPORTED_REGIMES) for _ in range(len(regime_labels) - cutoff - 1)
    ]

    r_base = obmr.OnlineBanditMetaRouter()
    r_mut = obmr.OnlineBanditMetaRouter()
    sleeves = r_base.sleeve_names
    vols = {s: 0.01 for s in sleeves}
    dds = {s: -0.02 for s in sleeves}

    for t in range(len(regime_labels)):
        ts = bar_ts_list[t]
        res_b = r_base.step(
            {s: sleeve_returns[s][t] for s in sleeves}, vols, dds, regime_labels[t],
            bar_ts_ms=ts, arrival_ts_ms=ts + 100, decision_ts_ms=ts + 200,
        )
        res_m = r_mut.step(
            {s: mut_returns[s][t] for s in sleeves}, vols, dds, mut_regimes[t],
            bar_ts_ms=ts, arrival_ts_ms=ts + 100, decision_ts_ms=ts + 200,
        )
        if t <= cutoff:
            assert res_b.weights == res_m.weights, f"Lookahead leak in weights at t={t}"
            assert res_b.utilities == res_m.utilities, f"Lookahead leak in utilities at t={t}"
            assert res_b.enb == res_m.enb, f"Lookahead leak in ENB at t={t}"
            assert res_b.turnover_l1 == res_m.turnover_l1, f"Lookahead leak in turnover at t={t}"
            assert res_b.empirical_return_regret == res_m.empirical_return_regret

    # Part B: Full simulate_bandit_vs_static_equal_weight (unlevered + 10%/35%/50% vol targets)
    la = obmr.run_lookahead_shuffling_test(sleeve_returns, regime_labels, cutoff_idx=cutoff, seed=31415)
    assert la["passed"] is True
    assert la["checked_prefix_bars"] == cutoff + 1
    assert la["weight_mismatches"] == 0
    assert la["return_mismatches"] == 0
    assert la["enb_mismatches"] == 0
    assert la["vol_targeted_return_mismatches"] == 0


# ---------------------------------------------------------------------------
# 6. Full Institutional Benchmark Summary: $200k LP/Prop, Cost Stress,
#    Capacity ($100k -> $250M), Purged WF OOS, DSR/PBO, 7 Crises & Strict JSON
# ---------------------------------------------------------------------------
def test_bandit_router_full_institutional_summary_and_stress_suite() -> None:
    summary = obmr.build_bandit_router_summary(starting_capital_usd=200_000.0)

    # Strict RFC-8259 JSON round-trip (zero NaN/Inf) + deterministic repeatability
    raw = json.dumps(summary, allow_nan=False, sort_keys=True)
    assert "NaN" not in raw and "Infinity" not in raw
    parsed = json.loads(raw)

    summary_repeat = obmr.build_bandit_router_summary(starting_capital_usd=200_000.0)
    assert parsed["summary_sha256"] == summary_repeat["summary_sha256"]

    # Constitutional metadata
    assert parsed["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert parsed["live_order_capable"] is False
    assert parsed["candidate_status"] == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert parsed["fee_schedule_verified"] is False
    assert parsed["starting_capital_usd"] == 200_000.0
    assert parsed["firm_registry_trials"] == REGISTRY_TRIALS
    assert parsed["firm_sr_sd"] == 0.91

    # Head-to-head unlevered: execution realism (net < gross) & Bandit outperforms Static Equal-Weight
    h2h = parsed["head_to_head_unlevered"]
    b_net = h2h["bandit_net_metrics"]
    b_gross = h2h["bandit_gross_metrics"]
    s_net = h2h["static_equal_weight_net_metrics"]
    assert b_net["cumulative_return"] < b_gross["cumulative_return"]
    assert b_net["sharpe"] > s_net["sharpe"]
    assert b_net["cagr"] > s_net["cagr"]
    assert b_net["net_pnl_usd"] > s_net["net_pnl_usd"]
    assert h2h["bandit_min_enb"] >= 5.0 - 1e-6
    assert h2h["bandit_avg_enb"] >= 5.0 - 1e-6
    # Honest institutional Sharpe discipline (strictly below 3.0 skepticism threshold)
    assert 0.5 < b_net["sharpe"] < 3.0
    assert b_net["high_sharpe_skepticism_flag"] is False
    latest_w = h2h["bandit_latest_weights"]
    assert abs(sum(latest_w.values()) - 1.0) < 1e-6
    assert max(latest_w.values()) <= 0.25 + 1e-6

    # $200k Vol-targeted mandates: 10% LP vol, 35% Prop vol, 50% Prop vol
    vt = parsed["vol_targeted_mandates"]
    assert set(vt.keys()) == {"lp_10pct_vol", "prop_35pct_vol", "prop_50pct_vol"}
    for tier_name, tier_data in vt.items():
        assert tier_data["bandit"]["starting_capital_usd"] == 200_000.0
        assert tier_data["static_equal_weight"]["starting_capital_usd"] == 200_000.0
        assert tier_data["bandit"]["sharpe"] > tier_data["static_equal_weight"]["sharpe"], (
            f"Bandit did not beat static on Sharpe in {tier_name}"
        )
        assert tier_data["uplift_bandit_minus_static"]["net_pnl_usd_uplift"] > 0.0, (
            f"Bandit did not beat static on USD PnL in {tier_name}"
        )

    # 1.0x / 1.5x / 2.0x / 3.0x cost stress monotonicity
    cs = parsed["cost_stress_ladder"]
    assert cs["multipliers"] == [1.0, 1.5, 2.0, 3.0]
    assert cs["monotonic_net_sharpe"] is True
    assert cs["monotonic_cum_return"] is True
    rows_by_m = {r["cost_multiplier"]: r for r in cs["rows"]}
    assert rows_by_m[1.0]["bandit_cum_return"] > rows_by_m[1.5]["bandit_cum_return"]
    assert rows_by_m[1.5]["bandit_cum_return"] > rows_by_m[2.0]["bandit_cum_return"]
    assert rows_by_m[2.0]["bandit_cum_return"] > rows_by_m[3.0]["bandit_cum_return"]
    assert rows_by_m[2.0]["passes_positive_net"] is True
    assert rows_by_m[3.0]["passes_positive_net"] is True
    assert cs["cost_breakeven_mult"] > 3.0

    # Purged Walk-Forward OOS validation
    pwf = parsed["purged_walk_forward_oos"]
    assert pwf["n_splits"] >= 4
    assert pwf["purge_bars"] >= 5 and pwf["embargo_bars"] >= 5
    assert pwf["total_oos_bars"] >= 150
    for f in pwf["folds"]:
        assert f["test_range"][0] > f["train_range"][1] + f["purge_gap_bars"] - 1
    assert pwf["bandit_oos_metrics"]["sharpe"] > pwf["static_oos_metrics"]["sharpe"]

    # DSR (N=320, FIRM_SR_SD=0.91) & CSCV PBO (S=8 -> 70 splits)
    dsr_val = parsed["dsr_validation"]
    assert 0.0 <= dsr_val["bandit_dsr"] <= dsr_val["bandit_psr"] <= 1.0
    assert dsr_val["expected_max_sharpe_ann"] > 2.0
    pbo_val = parsed["cscv_pbo"]
    assert pbo_val["n_cscv_splits"] == 70
    assert 0.0 <= pbo_val["pbo"] <= 1.0

    # AUM capacity scaling ($100k -> $250M) monotonic decay
    cap = parsed["aum_capacity_scaling"]
    aum_list = [pt["aum_usd"] for pt in cap["aum_tiers"]]
    assert aum_list == [100_000.0, 1_000_000.0, 10_000_000.0, 50_000_000.0, 250_000_000.0]
    assert cap["monotonic_sharpe_decay"] is True
    assert cap["aum_tiers"][0]["net_sharpe"] > cap["aum_tiers"][-1]["net_sharpe"]
    assert cap["aum_tiers"][-1]["impact_bp"] > cap["aum_tiers"][0]["impact_bp"]
    assert cap["breakeven_aum_usd"] > 1_000_000.0

    # All 7 historical crypto crises
    crises = parsed["seven_crisis_stress"]
    assert crises["scenario_count"] == 7
    assert {sc["crisis_date"] for sc in crises["scenarios"]} == {
        "2020-03",
        "2021-05",
        "2022-05",
        "2022-11",
        "2023-03",
        "2024-08",
        "2025-10",
    }
    assert crises["all_crises_survived"] is True
    assert crises["bandit_worst_crisis_drawdown"] < crises["static_worst_crisis_drawdown"]
    assert crises["bandit_mean_crisis_drawdown"] < crises["static_mean_crisis_drawdown"]

    # Lookahead audit inside summary
    assert parsed["lookahead_audit"]["passed"] is True


# ---------------------------------------------------------------------------
# 7. Audit Finding #16 Standalone Regression Tests
# ---------------------------------------------------------------------------
def test_finding16_missing_clocks_and_unarrived_returns_fail_closed_before_mutation() -> None:
    """Finding #16:
    (a) Missing clock/timestamp fields on step(...) MUST fail closed (halted=True,
        all weights == 0.0, realized_router_return == 0.0, state untouched).
    (b) An unarrived bar (arrival_ts_ms > decision_ts_ms) carrying a +40% return
        MUST fail closed BEFORE updating equity, cumulative return, or bandit
        learning state (bit-for-bit unchanged vs prior state and vs -40%)."""
    # Part (a): Missing / partial clocks fail closed immediately with zero weights & zero return
    r_missing = obmr.OnlineBanditMetaRouter()
    sleeves = r_missing.sleeve_names
    plus_40 = {s: 0.40 for s in sleeves}
    minus_40 = {s: -0.40 for s in sleeves}
    vols = {s: 0.01 for s in sleeves}
    dds = {s: -0.01 for s in sleeves}

    res_no_ts = r_missing.step(plus_40, vols, dds, obmr.REGIME_CALM_CARRY)
    assert res_no_ts.halted is True
    assert res_no_ts.halt_reason == "UNKNOWN_TIMESTAMP"
    assert sum(res_no_ts.weights.values()) == 0.0
    assert all(w == 0.0 for w in res_no_ts.weights.values())
    assert res_no_ts.realized_router_return == 0.0
    assert res_no_ts.router_cum_return == 0.0
    assert r_missing.router_equity == 1.0
    assert all(eq == 1.0 for eq in r_missing.sleeve_equities.values())
    assert all(ls == 0.0 for ls in r_missing.log_skills.values())
    assert r_missing.step_count == 0
    assert r_missing.last_bar_ts_ms is None

    # Partial timestamps (bar_ts_ms only, or missing decision_ts_ms) MUST ALSO fail closed
    t0 = 1_735_689_600_000
    for partial_kwargs in (
        {"bar_ts_ms": t0},
        {"bar_ts_ms": t0, "arrival_ts_ms": t0 + 100},
        {"bar_ts_ms": t0, "decision_ts_ms": t0 + 200},
        {"arrival_ts_ms": t0 + 100, "decision_ts_ms": t0 + 200},
    ):
        r_part = obmr.OnlineBanditMetaRouter()
        res_p = r_part.step(plus_40, vols, dds, obmr.REGIME_CALM_CARRY, **partial_kwargs)
        assert res_p.halted is True
        assert res_p.halt_reason == "UNKNOWN_TIMESTAMP"
        assert sum(res_p.weights.values()) == 0.0
        assert res_p.realized_router_return == 0.0
        assert r_part.router_equity == 1.0
        assert all(ls == 0.0 for ls in r_part.log_skills.values())

    # Part (b): Warm up two identical routers, then feed an unarrived +40% vs -40% bar
    day_ms = 86_400_000
    r_pos = obmr.OnlineBanditMetaRouter()
    r_neg = obmr.OnlineBanditMetaRouter()
    warmup_rets = [
        {s: (0.004 if i % 2 == 0 else -0.001) for i, s in enumerate(sleeves)},
        {s: (0.003 if i % 3 == 0 else 0.001) for i, s in enumerate(sleeves)},
    ]
    for step_i, w_ret in enumerate(warmup_rets):
        ts = t0 + step_i * day_ms
        ok_p = r_pos.step(w_ret, vols, dds, obmr.REGIME_CALM_CARRY, bar_ts_ms=ts, arrival_ts_ms=ts + 100, decision_ts_ms=ts + 200)
        ok_n = r_neg.step(w_ret, vols, dds, obmr.REGIME_CALM_CARRY, bar_ts_ms=ts, arrival_ts_ms=ts + 100, decision_ts_ms=ts + 200)
        assert ok_p.halted is False and ok_n.halted is False

    # Snapshot exact router & bandit learning state BEFORE unarrived bar
    eq_before = r_pos.router_equity
    sleeve_eq_before = dict(r_pos.sleeve_equities)
    skills_before = dict(r_pos.log_skills)
    cum_ru_before = r_pos._cum_router_util
    cum_su_before = dict(r_pos._cum_sleeve_util)
    last_turn_before = dict(r_pos._last_sleeve_turn)
    last_ts_before = r_pos.last_bar_ts_ms
    steps_before = r_pos.step_count

    # Unarrived bar: arrival_ts_ms is 1ms PAST decision_ts_ms!
    t2 = t0 + 2 * day_ms
    res_unarr_pos = r_pos.step(
        plus_40, vols, dds, obmr.REGIME_CALM_CARRY,
        bar_ts_ms=t2, arrival_ts_ms=t2 + 500, decision_ts_ms=t2 + 499,
    )
    res_unarr_neg = r_neg.step(
        minus_40, vols, dds, obmr.REGIME_CALM_CARRY,
        bar_ts_ms=t2, arrival_ts_ms=t2 + 500, decision_ts_ms=t2 + 499,
    )

    for res_u, r_u in ((res_unarr_pos, r_pos), (res_unarr_neg, r_neg)):
        assert res_u.halted is True
        assert res_u.halt_reason == "UNARRIVED_FUTURE_TIMESTAMP"
        assert res_u.realized_router_return == 0.0
        assert sum(res_u.weights.values()) == 0.0
        assert all(w == 0.0 for w in res_u.weights.values())
        assert res_u.router_cum_return == eq_before - 1.0
        # Bit-for-bit unchanged equity & bandit learning state!
        assert r_u.router_equity == eq_before
        assert r_u.sleeve_equities == sleeve_eq_before
        assert r_u.log_skills == skills_before
        assert r_u._cum_router_util == cum_ru_before
        assert r_u._cum_sleeve_util == cum_su_before
        assert r_u._last_sleeve_turn == last_turn_before
        assert r_u.last_bar_ts_ms == last_ts_before
        assert r_u.step_count == steps_before

    # +40% and -40% unarrived bars produce bit-for-bit identical outputs & state
    assert res_unarr_pos.to_dict() == res_unarr_neg.to_dict()

    # Non-monotonic and stale +40% bars MUST ALSO leave equity & bandit learning state bit-for-bit unchanged
    res_mono = r_pos.step(
        plus_40, vols, dds, obmr.REGIME_CALM_CARRY,
        bar_ts_ms=last_ts_before, arrival_ts_ms=last_ts_before + 100, decision_ts_ms=last_ts_before + 200,
    )
    assert res_mono.halted is True and res_mono.halt_reason == "NON_MONOTONIC_TIMESTAMP"
    assert res_mono.realized_router_return == 0.0
    assert r_pos.router_equity == eq_before
    assert r_pos.log_skills == skills_before

    res_stale = r_pos.step(
        plus_40, vols, dds, obmr.REGIME_CALM_CARRY,
        bar_ts_ms=t2, arrival_ts_ms=t2 + 100, decision_ts_ms=t2 + r_pos.config.max_staleness_ms + 1,
    )
    assert res_stale.halted is True and res_stale.halt_reason == "STALE_TIMESTAMP"
    assert res_stale.realized_router_return == 0.0
    assert r_pos.router_equity == eq_before
    assert r_pos.log_skills == skills_before

    # Part (c): Full simulator with an unarrived bar (+40% vs -40%) leaves equity bit-for-bit identical
    panel = obmr.build_synthetic_regime_panel(n_days=50, seed=55)
    ts_list = list(panel["bar_ts_ms"])
    arr_list = [ts + 500 for ts in ts_list]
    dec_list = list(arr_list)
    dec_list[20] = arr_list[20] - 1  # bar 20 unarrived by 1ms

    rets_pos = {sid: list(seq) for sid, seq in panel["sleeve_returns"].items()}
    rets_neg = {sid: list(seq) for sid, seq in panel["sleeve_returns"].items()}
    for sid in rets_pos:
        rets_pos[sid][20] = 0.40
        rets_neg[sid][20] = -0.40

    sim_p = obmr.simulate_bandit_vs_static_equal_weight(
        rets_pos, panel["regime_labels"], bar_ts_ms=ts_list, arrival_ts_ms=arr_list, decision_ts_ms=dec_list, vol_targets=()
    )
    sim_n = obmr.simulate_bandit_vs_static_equal_weight(
        rets_neg, panel["regime_labels"], bar_ts_ms=ts_list, arrival_ts_ms=arr_list, decision_ts_ms=dec_list, vol_targets=()
    )
    assert sim_p["bandit_unlevered"]["net_returns"][20] == 0.0
    assert sim_p["bandit_unlevered"]["net_returns"] == sim_n["bandit_unlevered"]["net_returns"]
    assert sim_p["bandit_unlevered"]["net_metrics"]["ending_capital_usd"] == sim_n["bandit_unlevered"]["net_metrics"]["ending_capital_usd"]


# ---------------------------------------------------------------------------
# 8. Audit A Clearance Regression Test — Finding H9
# ---------------------------------------------------------------------------
def test_audit_h9_reversed_decision_clock_halts_with_zero_return_and_zero_learning() -> None:
    """Finding H9 (HIGH): Bar 1 decided at t+10,000 ms followed by a later-labelled
    bar 2 decided at t+1,000 ms with +40% return MUST fail closed (halted=True,
    all weights 0.0, zero return booked, zero equity/learning update)."""
    t0 = 1_735_689_600_000
    r_pos = obmr.OnlineBanditMetaRouter()
    r_neg = obmr.OnlineBanditMetaRouter()
    sleeves = r_pos.sleeve_names
    bar1_ret = {s: (0.004 if i % 2 == 0 else -0.001) for i, s in enumerate(sleeves)}
    plus_40 = {s: 0.40 for s in sleeves}
    minus_40 = {s: -0.40 for s in sleeves}
    vols = {s: 0.01 for s in sleeves}
    dds = {s: -0.01 for s in sleeves}

    # Bar 1 accepted at decision_ts = t0 + 10_000 ms
    res1_pos = r_pos.step(
        bar1_ret, vols, dds, obmr.REGIME_CALM_CARRY,
        bar_ts_ms=t0, arrival_ts_ms=t0 + 100, decision_ts_ms=t0 + 10_000,
    )
    res1_neg = r_neg.step(
        bar1_ret, vols, dds, obmr.REGIME_CALM_CARRY,
        bar_ts_ms=t0, arrival_ts_ms=t0 + 100, decision_ts_ms=t0 + 10_000,
    )
    assert res1_pos.halted is False and res1_neg.halted is False
    assert r_pos.last_accepted_decision_ts_ms == t0 + 10_000
    assert r_neg.last_accepted_decision_ts_ms == t0 + 10_000

    # Snapshot exact router & bandit learning state AFTER bar 1
    eq_before = r_pos.router_equity
    sleeve_eq_before = dict(r_pos.sleeve_equities)
    skills_before = dict(r_pos.log_skills)
    cum_ru_before = r_pos._cum_router_util
    cum_su_before = dict(r_pos._cum_sleeve_util)
    last_turn_before = dict(r_pos._last_sleeve_turn)
    last_bar_before = r_pos.last_bar_ts_ms
    last_dec_before = r_pos.last_accepted_decision_ts_ms
    steps_before = r_pos.step_count

    # Bar 2 has a strictly later bar_ts (t0 + 500 > t0), valid arrival (t0 + 600),
    # BUT a REVERSED decision clock (t0 + 1_000 < t0 + 10_000) carrying +40% / -40%!
    res2_pos = r_pos.step(
        plus_40, vols, dds, obmr.REGIME_TRENDING_MOMENTUM,
        bar_ts_ms=t0 + 500, arrival_ts_ms=t0 + 600, decision_ts_ms=t0 + 1_000,
    )
    res2_neg = r_neg.step(
        minus_40, vols, dds, obmr.REGIME_TRENDING_MOMENTUM,
        bar_ts_ms=t0 + 500, arrival_ts_ms=t0 + 600, decision_ts_ms=t0 + 1_000,
    )

    for res2, router_u in ((res2_pos, r_pos), (res2_neg, r_neg)):
        assert res2.halted is True
        assert res2.halt_reason == "NON_MONOTONIC_DECISION_TIMESTAMP"
        assert res2.realized_router_return == 0.0
        assert sum(res2.weights.values()) == 0.0
        assert all(w == 0.0 for w in res2.weights.values())
        assert res2.router_cum_return == eq_before - 1.0
        # Zero equity mutation & zero bandit learning mutation!
        assert router_u.router_equity == eq_before
        assert router_u.sleeve_equities == sleeve_eq_before
        assert router_u.log_skills == skills_before
        assert router_u._cum_router_util == cum_ru_before
        assert router_u._cum_sleeve_util == cum_su_before
        assert router_u._last_sleeve_turn == last_turn_before
        assert router_u.last_bar_ts_ms == last_bar_before
        assert router_u.last_accepted_decision_ts_ms == last_dec_before
        assert router_u.step_count == steps_before

    # +40% and -40% on the reversed-clock bar produce bit-for-bit identical output
    assert res2_pos.to_dict() == res2_neg.to_dict()

    # Non-increasing (equal) decision timestamp (t0 + 10_000 == t0 + 10_000) MUST ALSO halt
    res_eq = r_pos.step(
        plus_40, vols, dds, obmr.REGIME_CALM_CARRY,
        bar_ts_ms=t0 + 500, arrival_ts_ms=t0 + 600, decision_ts_ms=t0 + 10_000,
    )
    assert res_eq.halted is True
    assert res_eq.halt_reason == "NON_MONOTONIC_DECISION_TIMESTAMP"
    assert res_eq.realized_router_return == 0.0
    assert r_pos.router_equity == eq_before
    assert r_pos.log_skills == skills_before

    # Full simulator with reversed decision_ts_ms on bar 20 books 0.0 and stays bit-invariant
    panel = obmr.build_synthetic_regime_panel(n_days=50, seed=91)
    ts_list = list(panel["bar_ts_ms"])
    arr_list = [ts + 500 for ts in ts_list]
    dec_list = [ts + 600 for ts in ts_list]
    # Make bar 19 decided at bar 20 + 10_000ms (within 48h staleness), so bar 20's decision_ts is reversed!
    dec_list[19] = ts_list[20] + 10_000
    dec_list[20] = ts_list[20] + 1_000

    rets_pos = {sid: list(seq) for sid, seq in panel["sleeve_returns"].items()}
    rets_neg = {sid: list(seq) for sid, seq in panel["sleeve_returns"].items()}
    for sid in rets_pos:
        rets_pos[sid][20] = 0.40
        rets_neg[sid][20] = -0.40

    sim_p = obmr.simulate_bandit_vs_static_equal_weight(
        rets_pos, panel["regime_labels"], bar_ts_ms=ts_list, arrival_ts_ms=arr_list, decision_ts_ms=dec_list, vol_targets=()
    )
    sim_n = obmr.simulate_bandit_vs_static_equal_weight(
        rets_neg, panel["regime_labels"], bar_ts_ms=ts_list, arrival_ts_ms=arr_list, decision_ts_ms=dec_list, vol_targets=()
    )
    assert sim_p["bandit_unlevered"]["net_returns"][20] == 0.0
    assert sim_p["bandit_unlevered"]["net_returns"] == sim_n["bandit_unlevered"]["net_returns"]
    assert sim_p["bandit_unlevered"]["net_metrics"]["ending_capital_usd"] == sim_n["bandit_unlevered"]["net_metrics"]["ending_capital_usd"]

