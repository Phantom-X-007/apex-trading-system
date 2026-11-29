"""Comprehensive Wave 29-C test suite for Pure Lane A Fund Allocator, Margin Recycler,
Bandit Router, Regime Meta-Allocator, Graduation, Pod Governance & Execution ROI Upgrades.

Covers all 7 upgraded modules:
  1. apex/fund/auto_graduation_pipeline.py  (`evaluate_graduation_v2`, `verify_graduation_v2_causality`)
  2. apex/fund/pod_governance.py            (`audit_pod_governance_v2`, `prove_pod_governance_v2_causality`)
  3. apex/fund/portfolio_margin_recycler.py (`recycle_margin_with_r1_box_map`, `compute_regime_throttle_4x_atr`, `prove_r1_margin_recycler_causality`)
  4. apex/fund/pareto_capital_allocator.py  (`allocate_pareto_with_regime_throttle`, `prove_pareto_regime_throttle_causality`)
  5. apex/fund/online_bandit_meta_router.py (`route_bandit_with_safety_overlays`, `prove_bandit_safety_overlays_causality`)
  6. apex/strategies/regime_meta_allocator.py (`allocate_regime_meta_v2`, `prove_regime_meta_v2_causality`)
  7. apex/fund/execution_roi_monitor.py     (`analyze_execution_roi_v2`, `compute_kamino_vs_marginfi_flash_fee`, `prove_execution_roi_v2_causality`)
"""
from __future__ import annotations

import ast
from decimal import Decimal
import json
import math
from pathlib import Path
import random

import numpy as np
import pandas as pd
import pytest

from apex.fund import auto_graduation_pipeline as agp
from apex.fund import execution_roi_monitor as eroi
from apex.fund import online_bandit_meta_router as obmr
from apex.fund import pareto_capital_allocator as pca
from apex.fund import pod_governance as pg
from apex.fund import portfolio_margin_recycler as pmr
from apex.fund import solana_jito_bubloo_extractor as sjbe
from apex.strategies import regime_meta_allocator as rma
from apex.trials import REGISTRY_TRIALS

REPO_ROOT = Path(__file__).resolve().parents[1]

TARGET_MODULE_PATHS = (
    "apex/fund/auto_graduation_pipeline.py",
    "apex/fund/pod_governance.py",
    "apex/fund/portfolio_margin_recycler.py",
    "apex/fund/pareto_capital_allocator.py",
    "apex/fund/online_bandit_meta_router.py",
    "apex/strategies/regime_meta_allocator.py",
    "apex/fund/execution_roi_monitor.py",
)

ALL_CLOSED_FAILURE_FAMILIES = (
    "roc_reset",
    "buy_the_breakers",
    "lead_lag",
    "hour_season",
    "round_numbers",
    "stopgrid",
    "xyz_mom",
    "cascade_fade",
    "futures_delist",
)


def _strong_daily_returns(n: int = 120, seed: int = 101) -> list[Decimal]:
    """Generate a deterministic positive-edge daily return stream clearing the tight <5% FP bar."""
    rng = random.Random(seed)
    out: list[Decimal] = []
    for _ in range(n):
        r = 0.0018 + rng.gauss(0.0, 0.0045)
        out.append(Decimal(f"{r:.6f}"))
    return out


def _make_passing_graduation_record(
    strategy_id: str = "clean_carry_v2",
    venue: str = "hyperliquid",
    daily_returns: list[Decimal] | None = None,
) -> agp.StrategyGraduationRecord:
    rets = tuple(daily_returns if daily_returns is not None else _strong_daily_returns(120))
    return agp.StrategyGraduationRecord(
        strategy_id=strategy_id,
        display_name="Clean Carry V2",
        pillar="core_carry_mean_rev",
        venue=venue,
        account="hl_pilot_main",
        source_module="apex/fund/clean_carry_v2.py",
        current_stage=agp.GraduationStage.STAGED_MAINNET_CANDIDATE,
        lookahead_shuffling_passed=True,
        cost_2x_net_sharpe=1.45,
        pbo=0.14,
        crises_survived=7,
        security_audit_passed=True,
        dsr=0.95,
        certification_passed=True,
        certification_version=agp.DEFAULT_OFFLINE_CERT_VERSION,
        evidence_version="EV_CLEAN_CARRY_2026_11_29",
        expected_sharpe=1.50,
        fee_model_explicit=True,
        paper_runner_attached=True,
        forward_days=90,
        forward_trades=180,
        live_vs_backtest_slippage_ratio=1.10,
        forward_sharpe=1.60,
        max_dd_pct=0.045,
        dd_limit=0.10,
        testnet_days=30,
        reconciliation_breaks=0,
        fee_schedule_verified=True,
        owner_signed_approval=True,
        owner_approved_cap_usd=Decimal("25000.00"),
        owner_signoff_ref="OWNER_SIGNOFF_TEST_01",
        owner_approval=agp.OwnerApproval(
            strategy_id=strategy_id,
            venue=venue,
            account="hl_pilot_main",
            approved_cap_usd=Decimal("25000.00"),
            evidence_version="EV_CLEAN_CARRY_2026_11_29",
            expires_at_utc=agp.DEFAULT_SIM_EXPIRES_AT_UTC,
            signoff_ref="OWNER_SIGNOFF_TEST_01",
            verified=True,
        ),
        daily_returns=rets,
        realized_slippage_bps=2.0,
        modeled_slippage_bps=2.0,
        data_age_hours=0.5,
        clock_skew_s=0.1,
        event_ts_ms=agp.DEFAULT_SIM_EVENT_TS_MS,
        arrival_ts_ms=agp.DEFAULT_SIM_ARRIVAL_TS_MS,
        decision_ts_ms=agp.DEFAULT_SIM_DECISION_TS_MS,
        target_weight=0.15,
    )


# ===========================================================================
# 0. Constitutional Safety, Lane A Isolation & Lockstep Checks (All 7 Modules)
# ===========================================================================
def test_all_7_modules_enforce_paper_shadow_only_and_zero_live_imports() -> None:
    modules = (agp, pg, pmr, pca, obmr, rma, eroi)
    for mod in modules:
        assert mod.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
        assert mod.PAPER_SHADOW_ONLY is True
        assert mod.LIVE_ORDER_CAPABLE is False

    for rel in TARGET_MODULE_PATHS:
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
                imported.update(f"{node.module}.{a.name}" for a in node.names)
        live_hits = sorted(
            m for m in imported if m == "apex.live" or m.startswith("apex.live.") or m == "apex.desk.execution"
        )
        assert live_hits == [], f"{rel} illegally imports live path: {live_hits}"


def test_all_7_v2_entrypoints_reject_live_true() -> None:
    rec = _make_passing_graduation_record()
    with pytest.raises(PermissionError):
        agp.evaluate_graduation_v2(rec, as_of_utc=agp.DEFAULT_AS_OF_UTC, live=True)
    with pytest.raises(PermissionError):
        pg.audit_pod_governance_v2([], live=True)
    with pytest.raises(PermissionError):
        pmr.recycle_margin_with_r1_box_map(
            pool_equity_usd=Decimal("100000"),
            idle_collateral_usd=Decimal("50000"),
            rate_map_venues=(),
            sleeve_requests=(),
            box_spread_apr_pct=Decimal("4.85"),
            tbill_apr_pct=Decimal("4.50"),
            live=True,
        )
    specs = [pca.SleeveSpec("s1"), pca.SleeveSpec("s2")]
    mat = np.array([[0.001, 0.002], [0.002, -0.001], [0.001, 0.001]])
    with pytest.raises(PermissionError):
        pca.allocate_pareto_with_regime_throttle(mat, specs, live=True)
    with pytest.raises(PermissionError):
        obmr.route_bandit_with_safety_overlays(
            sleeve_returns={"s1": 0.001, "s2": 0.002},
            regime=obmr.REGIME_CALM_CARRY,
            bar_ts_ms=1_795_305_600_000,
            live=True,
        )
    df = pd.DataFrame({"s1": [0.001, 0.002], "s2": [0.002, -0.001]})
    mkt = pd.Series([0.001, 0.001])
    with pytest.raises(PermissionError):
        rma.allocate_regime_meta_v2(df, mkt, live=True)
    with pytest.raises(PermissionError):
        eroi.analyze_execution_roi_v2(live=True)


# ===========================================================================
# 1. Auto Graduation Pipeline V2 (`auto_graduation_pipeline.py`)
# ===========================================================================
def test_graduation_v2_admits_clean_candidate_and_checks_strict_json() -> None:
    rets = _strong_daily_returns(120, seed=7)
    rec = _make_passing_graduation_record(daily_returns=rets)
    tight = agp.compute_tight_admission_metrics(rets, n_trials=REGISTRY_TRIALS)
    assert tight["tight_bar_passed"] is True
    assert tight["n_obs"] == 120
    assert tight["active_obs"] >= 60
    assert Decimal(tight["coverage_ratio"]) >= Decimal("0.90")
    assert Decimal(tight["annualized_sharpe"]) >= Decimal("0.75")
    assert Decimal(tight["t_stat"]) >= Decimal("1.80")
    assert Decimal(tight["dsr"]) >= Decimal("0.50")
    assert Decimal(tight["max_drawdown"]) <= Decimal("0.20")
    assert Decimal(tight["net_return"]) > Decimal("0")

    res = agp.evaluate_graduation_v2(
        rec,
        as_of_utc=agp.DEFAULT_AS_OF_UTC,
        causality_prefix_sha256=tight["prefix_sha256"],
        causality_verified=True,
    )
    assert res["admitted"] is True
    assert res["tight_admission_passed"] is True
    assert res["causality_verified"] is True
    assert res["closed_failure_blocked"] is False
    assert res["drift_blocked"] is False
    assert res["o4_manipulation_freeze"] is False
    assert res["decision"] == agp.GraduationDecision.PROMOTE.value
    assert res["next_stage"] == agp.GraduationStage.LIVE_ALLOCATED.value
    assert Decimal(res["live_capital_usd"]) == Decimal("25000.00")
    json.dumps(res, allow_nan=False)


def test_graduation_v2_rejects_every_tight_bar_failure_and_bad_causality() -> None:
    # (a) Too few obs (< 90)
    short_rec = _make_passing_graduation_record(daily_returns=_strong_daily_returns(89))
    r_short = agp.evaluate_graduation_v2(short_rec, as_of_utc=agp.DEFAULT_AS_OF_UTC)
    assert r_short["admitted"] is False
    assert r_short["tight_admission_passed"] is False
    assert any("TIGHT_MIN_OBS" in g for g in r_short["v2_blocking_gates"])
    assert r_short["live_capital_usd"] == "0.00"

    # (b) Too few active obs (< 60)
    sparse = _strong_daily_returns(50) + [Decimal("0")] * 50
    r_sparse = agp.evaluate_graduation_v2(
        _make_passing_graduation_record(daily_returns=sparse),
        as_of_utc=agp.DEFAULT_AS_OF_UTC,
    )
    assert r_sparse["admitted"] is False
    assert any("TIGHT_MIN_ACTIVE_OBS" in g for g in r_sparse["v2_blocking_gates"])

    # (c) Low calendar coverage (< 90%)
    good = _strong_daily_returns(100)
    r_cov = agp.evaluate_graduation_v2(
        _make_passing_graduation_record(daily_returns=good),
        as_of_utc=agp.DEFAULT_AS_OF_UTC,
        calendar_span_days=130,
    )
    assert r_cov["admitted"] is False
    assert any("TIGHT_MIN_COVERAGE" in g for g in r_cov["v2_blocking_gates"])

    # (d) MaxDD > 20%
    crash = _strong_daily_returns(60) + [Decimal("-0.24")] + _strong_daily_returns(60, seed=99)
    r_dd = agp.evaluate_graduation_v2(
        _make_passing_graduation_record(daily_returns=crash),
        as_of_utc=agp.DEFAULT_AS_OF_UTC,
    )
    assert r_dd["admitted"] is False
    assert any("TIGHT_MAX_DD" in g for g in r_dd["v2_blocking_gates"])

    # (e) Negative net return / low Sharpe / low DSR
    neg = [Decimal("-0.0020") if i % 2 == 0 else Decimal("0.0005") for i in range(100)]
    r_neg = agp.evaluate_graduation_v2(
        _make_passing_graduation_record(daily_returns=neg),
        as_of_utc=agp.DEFAULT_AS_OF_UTC,
    )
    assert r_neg["admitted"] is False
    assert any("TIGHT_NET_RETURN_NON_POSITIVE" in g for g in r_neg["v2_blocking_gates"])
    assert any("TIGHT_MIN_SHARPE" in g for g in r_neg["v2_blocking_gates"])
    assert any("TIGHT_MIN_DSR" in g for g in r_neg["v2_blocking_gates"])

    # (f) NaN return fails closed
    nan_rets: list[object] = list(_strong_daily_returns(95))
    nan_rets[40] = float("nan")
    r_nan = agp.evaluate_graduation_v2(
        _make_passing_graduation_record(daily_returns=_strong_daily_returns(95)),
        daily_returns=nan_rets,
        as_of_utc=agp.DEFAULT_AS_OF_UTC,
    )
    assert r_nan["admitted"] is False
    assert r_nan["tight_admission_metrics"]["invalid_telemetry"] is True

    # (g) Causality prefix_sha256 mismatch fails closed
    r_bad_sha = agp.evaluate_graduation_v2(
        _make_passing_graduation_record(daily_returns=good),
        as_of_utc=agp.DEFAULT_AS_OF_UTC,
        causality_prefix_sha256="0" * 64,
    )
    assert r_bad_sha["admitted"] is False
    assert r_bad_sha["causality_verified"] is False
    assert "CAUSALITY_PREFIX_SHA256_MISMATCH" in r_bad_sha["v2_blocking_gates"]


@pytest.mark.parametrize("dead_family", ALL_CLOSED_FAILURE_FAMILIES)
def test_graduation_v2_closed_failure_blocklist_rejects_all_9_dead_families(dead_family: str) -> None:
    rec = _make_passing_graduation_record(strategy_id=f"alpha_{dead_family}_v9")
    res = agp.evaluate_graduation_v2(rec, as_of_utc=agp.DEFAULT_AS_OF_UTC)
    assert res["admitted"] is False
    assert res["closed_failure_blocked"] is True
    assert res["closed_failure_family"] == dead_family
    assert res["decision"] == agp.GraduationDecision.DEMOTE_QUARANTINE.value
    assert res["next_stage"] == agp.GraduationStage.DECAY_QUARANTINED.value
    assert res["live_capital_usd"] == "0.00"
    assert res["recommended_weight_cap"] == "0.000000"


def test_graduation_v2_drift_hard_blocklist_and_o4_freeze() -> None:
    # Drift venue / program ID hard block
    for bad_venue in ("drift", "drift_v2", agp.DRIFT_PROGRAM_ID):
        rec = _make_passing_graduation_record(venue=bad_venue)
        res = agp.evaluate_graduation_v2(rec, as_of_utc=agp.DEFAULT_AS_OF_UTC)
        assert res["admitted"] is False
        assert res["drift_blocked"] is True
        assert res["decision"] == agp.GraduationDecision.DEMOTE_QUARANTINE.value
        assert res["live_capital_usd"] == "0.00"

    # O4 manipulation self-defence freeze
    clean_rec = _make_passing_graduation_record()
    o4_res = agp.evaluate_graduation_v2(
        clean_rec,
        as_of_utc=agp.DEFAULT_AS_OF_UTC,
        o4_manipulation_freeze=True,
        o4_attack_reasons=("SINGLE_ACCOUNT_LOW_CAP_OI_CONCENTRATION",),
    )
    assert o4_res["admitted"] is False
    assert o4_res["o4_manipulation_freeze"] is True
    assert o4_res["apex_self_defence_no_hold"] is True
    assert o4_res["decision"] == agp.GraduationDecision.DEMOTE_QUARANTINE.value
    assert o4_res["live_capital_usd"] == "0.00"


def test_graduation_v2_prefix_sha256_causality_invariance() -> None:
    rets = _strong_daily_returns(110, seed=55)
    rec = _make_passing_graduation_record(daily_returns=rets)
    proof = agp.verify_graduation_v2_causality(rec, rets, cutoff_idx=55, as_of_utc=agp.DEFAULT_AS_OF_UTC)
    assert proof["passed"] is True
    assert proof["prefix_sha256_before"] == proof["prefix_sha256_after"]
    assert len(proof["prefix_sha256_before"]) == 64
    assert proof["future_mutation_detected"] is True


# ===========================================================================
# 2. Pod Governance V2 (`pod_governance.py`)
# ===========================================================================
def test_pod_governance_v2_enforces_tight_bar_blocklists_o4_and_causality() -> None:
    good_rets = _strong_daily_returns(115, seed=19)
    good_tight = agp.compute_tight_admission_metrics(good_rets)

    pods = [
        {
            "pod_id": "w01_carry",
            "strategy_id": "hl_carry_sameday",
            "venue": "hyperliquid",
            "tokens": ["BTC", "ETH"],
            "daily_returns": good_rets,
            "lookahead_shuffling_passed": True,
            "causality_prefix_sha256": good_tight["prefix_sha256"],
            "requested_scale": "1.25",
        },
        {
            "pod_id": "w02_trend",
            "strategy_id": "roc_reset_solo",
            "venue": "hyperliquid",
            "daily_returns": good_rets,
            "lookahead_shuffling_passed": True,
        },
        {
            "pod_id": "w06_flashloan_mev",
            "strategy_id": "sol_liq_keeper",
            "venue": "solana",
            "protocols": ["kamino", "drift_v2"],
            "daily_returns": good_rets,
            "lookahead_shuffling_passed": True,
        },
        {
            "pod_id": "w03_event",
            "strategy_id": "jelly_event_book",
            "venue": "hyperliquid",
            "tokens": ["JELLY"],
            "daily_returns": good_rets,
            "lookahead_shuffling_passed": True,
            "action": "FLATTEN",
        },
        {
            "pod_id": "w04_macro",
            "strategy_id": "macro_short_history",
            "venue": "hyperliquid",
            "daily_returns": good_rets[:45],
            "lookahead_shuffling_passed": True,
        },
    ]

    res = pg.audit_pod_governance_v2(pods, o4_vetoed_tokens=["JELLY"])
    by_id = {p["pod_id"]: p for p in res["pods"]}

    assert by_id["w01_carry"]["admitted"] is True
    assert by_id["w01_carry"]["effective_scale"] == "1.00"  # capped by default pm_scale=1.00
    assert by_id["w02_trend"]["closed_failure_blocked"] is True
    assert by_id["w02_trend"]["effective_scale"] == "0.00"
    assert by_id["w06_flashloan_mev"]["drift_blocked"] is True
    assert by_id["w06_flashloan_mev"]["effective_scale"] == "0.00"
    assert by_id["w03_event"]["o4_manipulation_freeze"] is True
    assert by_id["w03_event"]["effective_scale"] == "0.00"
    assert by_id["w03_event"]["risk_reduction_exempt"] is True
    assert by_id["w03_event"]["risk_reduction_allowed"] is True
    assert by_id["w04_macro"]["tight_admission_passed"] is False
    assert by_id["w04_macro"]["effective_scale"] == "0.00"
    assert len(res["prefix_sha256"]) == 64
    json.dumps(res, allow_nan=False)


def test_pod_governance_v2_causality_invariance() -> None:
    pod = {
        "pod_id": "w01_carry",
        "strategy_id": "hl_carry_sameday",
        "venue": "hyperliquid",
        "daily_returns": _strong_daily_returns(100, seed=31),
        "lookahead_shuffling_passed": True,
    }
    proof = pg.prove_pod_governance_v2_causality(pod, cutoff_idx=50)
    assert proof["passed"] is True
    assert proof["prefix_sha256_before"] == proof["prefix_sha256_after"]
    assert proof["future_mutation_detected"] is True


# ===========================================================================
# 3. Portfolio Margin Recycler V2 (`portfolio_margin_recycler.py`)
# ===========================================================================
def test_margin_recycler_r1_box_map_and_4x_atr_regime_throttle() -> None:
    now_ms = 1_795_910_400_000
    venues = [
        {"quote_id": "drift_trap", "venue": "drift_v2", "lend_apr_pct": Decimal("18.00"), "available_liquidity_usd": Decimal("500000"), "ts_ms": now_ms},
        {"quote_id": "american_box", "venue": "cboe", "exercise_style": "AMERICAN", "lend_apr_pct": Decimal("12.00"), "available_liquidity_usd": Decimal("500000"), "ts_ms": now_ms},
        {"quote_id": "stale_aave", "venue": "aave", "lend_apr_pct": Decimal("9.50"), "available_liquidity_usd": Decimal("500000"), "ts_ms": now_ms - 7_200_000},
        {"quote_id": "deribit_box_3m", "venue": "deribit", "exercise_style": "EUROPEAN", "lend_apr_pct": Decimal("7.40"), "exec_cost_apr_pct": Decimal("0.20"), "available_liquidity_usd": Decimal("100000"), "ts_ms": now_ms},
        {"quote_id": "spx_box_3m", "venue": "ibkr_spx", "exercise_style": "EUROPEAN", "lend_apr_pct": Decimal("5.00"), "exec_cost_apr_pct": Decimal("0.10"), "available_liquidity_usd": Decimal("100000"), "ts_ms": now_ms},
    ]
    sleeves = [
        {"sleeve_id": "carry_sameday", "equity_usd": Decimal("80000"), "expected_carry_apr_pct": Decimal("12.00"), "requested_borrow_usd": Decimal("60000"), "current_borrow_usd": Decimal("35000"), "passed_admission": True},
        {"sleeve_id": "unproven_sleeve", "equity_usd": Decimal("40000"), "expected_carry_apr_pct": Decimal("14.00"), "requested_borrow_usd": Decimal("15000"), "passed_admission": False},
        {"sleeve_id": "roc_reset_dead", "equity_usd": Decimal("40000"), "expected_carry_apr_pct": Decimal("15.00"), "requested_borrow_usd": Decimal("15000"), "passed_admission": True},
        {"sleeve_id": "low_spread_carry", "equity_usd": Decimal("40000"), "expected_carry_apr_pct": Decimal("5.50"), "requested_borrow_usd": Decimal("15000"), "passed_admission": True},
    ]

    # Calm regime: box_stress = (4.85 - 4.50) * 100 = 35 bp < 100 bp, BTC >= MA200
    calm = pmr.recycle_margin_with_r1_box_map(
        pool_equity_usd=Decimal("200000.00"),
        idle_collateral_usd=Decimal("100000.00"),
        rate_map_venues=venues,
        sleeve_requests=sleeves,
        box_spread_apr_pct=Decimal("4.85"),
        tbill_apr_pct=Decimal("4.50"),
        btc_price=Decimal("72000"),
        btc_ma200=Decimal("64000"),
        current_drawdown_pct=Decimal("0.03"),
        atr_20=Decimal("3600"),
        close_price=Decimal("72000"),
        now_ms=now_ms,
    )
    assert calm["idle_capital_conserved"] is True
    assert Decimal(calm["routed_idle_usd"]) + Decimal(calm["usdc_reserve_usd"]) == Decimal("100000.00")
    # Deribit offshore capped at 25% of $100k = $25,000, rest ($75,000) goes to SPX box
    alloc_map = {a["quote_id"]: Decimal(a["allocated_usd"]) for a in calm["idle_allocations"]}
    assert alloc_map["deribit_box_3m"] == Decimal("25000.00")
    assert alloc_map["spx_box_3m"] == Decimal("75000.00")
    rej_codes = {r["quote_id"]: r["reason"] for r in calm["rejected_venues"]}
    assert rej_codes["drift_trap"] == "DRIFT_PROTOCOL_HARD_BLOCKED"
    assert rej_codes["american_box"] == "AMERICAN_OPTION_REJECTED"
    assert rej_codes["stale_aave"] == "STALE_QUOTE"

    # R3 borrow cap: carry_sameday requested $60k on $80k equity -> capped at 50% = $40,000.00!
    plan_map = {p["sleeve_id"]: p for p in calm["sleeve_financing_plans"]}
    assert Decimal(plan_map["carry_sameday"]["approved_borrow_usd"]) == Decimal("40000.00")
    assert Decimal(plan_map["unproven_sleeve"]["approved_borrow_usd"]) == Decimal("0.00")
    assert Decimal(plan_map["roc_reset_dead"]["approved_borrow_usd"]) == Decimal("0.00")
    assert Decimal(plan_map["low_spread_carry"]["approved_borrow_usd"]) == Decimal("0.00")  # 5.50 - 4.85 < 2.00%
    assert calm["regime_throttle"]["multiplier"] == "1.00"
    assert calm["regime_throttle"]["atr4x_stop_pct"] == "0.2000"  # 4 * 3600 / 72000 = 0.20

    # Stress regime: box_stress = 100 bp -> 0.50x, no new borrow, de-leverage existing $35k -> $20k (50% * 50% * 80k)
    stress = pmr.recycle_margin_with_r1_box_map(
        pool_equity_usd=Decimal("200000.00"),
        idle_collateral_usd=Decimal("100000.00"),
        rate_map_venues=venues,
        sleeve_requests=sleeves,
        box_spread_apr_pct=Decimal("5.50"),
        tbill_apr_pct=Decimal("4.50"),
        btc_price=Decimal("72000"),
        btc_ma200=Decimal("64000"),
        current_drawdown_pct=Decimal("0.03"),
        now_ms=now_ms,
    )
    assert stress["box_stress_regime"] == "STRESS"
    assert stress["lend_into_box_spike"] is True
    assert stress["regime_throttle"]["multiplier"] == "0.50"
    stress_plans = {p["sleeve_id"]: p for p in stress["sleeve_financing_plans"]}
    assert Decimal(stress_plans["carry_sameday"]["approved_borrow_usd"]) == Decimal("20000.00")

    # Crisis regime: box_stress = 130 bp -> 0.25x & immediate cut of ALL borrow to $0.00
    crisis = pmr.recycle_margin_with_r1_box_map(
        pool_equity_usd=Decimal("200000.00"),
        idle_collateral_usd=Decimal("100000.00"),
        rate_map_venues=venues,
        sleeve_requests=sleeves,
        box_spread_apr_pct=Decimal("5.80"),
        tbill_apr_pct=Decimal("4.50"),
        btc_price=Decimal("72000"),
        btc_ma200=Decimal("64000"),
        current_drawdown_pct=Decimal("0.03"),
        now_ms=now_ms,
    )
    assert crisis["box_stress_regime"] == "CRISIS"
    assert crisis["regime_throttle"]["multiplier"] == "0.25"
    assert Decimal(crisis["total_approved_borrow_usd"]) == Decimal("0.00")

    # Drawdown >= 25% -> 0.00 halt; reduce_only / HALT / FLATTEN ALWAYS exempt (1.00)!
    dd_halt = pmr.compute_regime_throttle_4x_atr(
        btc_price=Decimal("72000"),
        btc_ma200=Decimal("64000"),
        box_stress_bp=Decimal("20"),
        current_drawdown_pct=Decimal("0.25"),
    )
    assert dd_halt["multiplier"] == "0.00"

    for red_kwargs in (
        {"reduce_only": True, "action": "REBALANCE"},
        {"reduce_only": False, "action": "HALT"},
        {"reduce_only": False, "action": "FLATTEN"},
    ):
        ex = pmr.compute_regime_throttle_4x_atr(
            btc_price=Decimal("40000"),
            btc_ma200=Decimal("64000"),
            box_stress_bp=Decimal("180"),
            current_drawdown_pct=Decimal("0.40"),
            **red_kwargs,
        )
        assert ex["multiplier"] == "1.00"
        assert ex["risk_reduction_exempt"] is True
        assert ex["allow_execution"] is True

    # ATR4x clamping & overflow fail-closed floor
    assert pmr.compute_atr4x_stop_pct(Decimal("1e1000000"), Decimal("100")) == Decimal("0.50")
    assert pmr.compute_atr4x_stop_pct(float("nan"), Decimal("100")) == Decimal("0.10")
    assert pmr.compute_atr4x_stop_pct(Decimal("1"), Decimal("1000")) == Decimal("0.10")

    # Hard > 50% borrow cap rejected fail-closed
    with pytest.raises(ValueError):
        pmr.recycle_margin_with_r1_box_map(
            pool_equity_usd=Decimal("100000"),
            idle_collateral_usd=Decimal("50000"),
            rate_map_venues=venues,
            sleeve_requests=sleeves,
            box_spread_apr_pct=Decimal("4.85"),
            tbill_apr_pct=Decimal("4.50"),
            max_borrow_to_equity=Decimal("0.51"),
        )


def test_margin_recycler_r1_causality_invariance() -> None:
    now_ms = 1_795_910_400_000
    venues = [
        {"quote_id": "spx_box_3m", "venue": "ibkr_spx", "exercise_style": "EUROPEAN", "lend_apr_pct": Decimal("5.00"), "available_liquidity_usd": Decimal("200000"), "ts_ms": now_ms},
    ]
    sleeves = [
        {"sleeve_id": "carry_sameday", "equity_usd": Decimal("100000"), "expected_carry_apr_pct": Decimal("11.00"), "requested_borrow_usd": Decimal("40000"), "passed_admission": True},
    ]
    steps = [
        {
            "pool_equity_usd": Decimal("200000"),
            "idle_collateral_usd": Decimal("100000"),
            "rate_map_venues": venues,
            "sleeve_requests": sleeves,
            "box_spread_apr_pct": Decimal("4.80") + Decimal(str(0.05 * i)),
            "tbill_apr_pct": Decimal("4.50"),
            "btc_price": Decimal("70000"),
            "btc_ma200": Decimal("62000"),
            "current_drawdown_pct": Decimal("0.02"),
            "now_ms": now_ms,
        }
        for i in range(6)
    ]
    proof = pmr.prove_r1_margin_recycler_causality(steps, cutoff_idx=3)
    assert proof["passed"] is True
    assert proof["prefix_sha256_before"] == proof["prefix_sha256_after"]
    assert proof["future_mutation_detected"] is True


# ===========================================================================
# 4. Pareto Capital Allocator V2 (`pareto_capital_allocator.py`)
# ===========================================================================
def test_pareto_regime_throttle_r1_overlays_and_causality() -> None:
    rng = np.random.default_rng(2026)
    ret_mat = rng.normal(0.0012, 0.012, size=(60, 4))
    specs = [
        pca.SleeveSpec("carry_sameday", category="carry", venue="hyperliquid", max_weight=0.50),
        pca.SleeveSpec("trend_vt", category="trend", venue="hyperliquid", max_weight=0.50),
        pca.SleeveSpec("roc_reset_dead", category="trend", venue="hyperliquid", max_weight=0.50),
        pca.SleeveSpec("drift_arb", category="arb", venue="drift_v2", max_weight=0.50),
    ]
    cfg = pca.ParetoConfig(population_size=16, n_generations=6, seed=42, max_sleeve_weight=0.50)
    r1_venues = [
        {"quote_id": "spx_box_3m", "venue": "ibkr_spx", "exercise_style": "EUROPEAN", "lend_apr_pct": Decimal("5.05"), "available_liquidity_usd": Decimal("500000")},
    ]

    calm = pca.allocate_pareto_with_regime_throttle(
        ret_mat,
        specs,
        total_capital_usd=Decimal("200000.00"),
        config=cfg,
        btc_price=Decimal("70000"),
        btc_ma200=Decimal("60000"),
        box_stress_bp=Decimal("35"),
        current_drawdown_pct=Decimal("0.02"),
        atr_20_by_sleeve={"carry_sameday": Decimal("2500"), "trend_vt": Decimal("5000")},
        close_by_sleeve={"carry_sameday": Decimal("50000"), "trend_vt": Decimal("50000")},
        r1_idle_yield_venues=r1_venues,
        sleeve_expected_carry_apr={"carry_sameday": Decimal("12.00")},
        sleeve_requested_borrow_usd={"carry_sameday": Decimal("50000")},
        passed_sleeves=["carry_sameday", "trend_vt"],
    )
    assert calm["capital_conserved"] is True
    assert calm["weight_conserved"] is True
    assert Decimal(calm["weights"]["roc_reset_dead"]) == Decimal("0.000000")
    assert Decimal(calm["weights"]["drift_arb"]) == Decimal("0.000000")
    assert calm["regime_throttle"]["multiplier"] == "1.00"
    assert calm["atr4x_stops"]["carry_sameday"] == "0.2000"
    assert calm["atr4x_stops"]["trend_vt"] == "0.4000"
    assert Decimal(calm["gross_weight"]) <= Decimal("1.000000")

    # Box stress >= 130 bp crisis cuts to 0.25x & zeroes financed borrow
    crisis = pca.allocate_pareto_with_regime_throttle(
        ret_mat,
        specs,
        total_capital_usd=Decimal("200000.00"),
        config=cfg,
        btc_price=Decimal("70000"),
        btc_ma200=Decimal("60000"),
        box_stress_bp=Decimal("135"),
        current_drawdown_pct=Decimal("0.02"),
        r1_idle_yield_venues=r1_venues,
        sleeve_expected_carry_apr={"carry_sameday": Decimal("12.00")},
        sleeve_requested_borrow_usd={"carry_sameday": Decimal("50000")},
        passed_sleeves=["carry_sameday", "trend_vt"],
    )
    assert crisis["regime_throttle"]["multiplier"] == "0.25"
    assert Decimal(crisis["r1_box_margin_plan"]["total_approved_borrow_usd"]) == Decimal("0.00")

    # DD >= 25% -> 0.00 weights; FLATTEN exempt -> 1.00
    halted = pca.allocate_pareto_with_regime_throttle(
        ret_mat,
        specs,
        config=cfg,
        btc_price=Decimal("70000"),
        btc_ma200=Decimal("60000"),
        box_stress_bp=Decimal("35"),
        current_drawdown_pct=Decimal("0.25"),
    )
    assert Decimal(halted["gross_weight"]) == Decimal("0.000000")

    exempt = pca.allocate_pareto_with_regime_throttle(
        ret_mat,
        specs,
        config=cfg,
        btc_price=Decimal("40000"),
        btc_ma200=Decimal("60000"),
        box_stress_bp=Decimal("150"),
        current_drawdown_pct=Decimal("0.30"),
        action="FLATTEN",
    )
    assert exempt["regime_throttle"]["multiplier"] == "1.00"
    assert exempt["regime_throttle"]["risk_reduction_exempt"] is True

    # O4 veto on pareto sleeve zeroes it cleanly
    o4_v = pca.allocate_pareto_with_regime_throttle(
        ret_mat,
        specs,
        config=cfg,
        btc_price=Decimal("70000"),
        btc_ma200=Decimal("60000"),
        box_stress_bp=Decimal("35"),
        o4_vetoed_sleeves=["trend_vt"],
    )
    assert Decimal(o4_v["weights"]["trend_vt"]) == Decimal("0.000000")
    assert o4_v["excluded_sleeves"]["trend_vt"] == "O4_MANIPULATION_SELF_DEFENCE_VETO"

    # Causality proof
    proof = pca.prove_pareto_regime_throttle_causality(
        ret_mat[:, :2],
        specs[:2],
        cutoff_idx=35,
        min_train_bars=20,
        rebalance_every=10,
        config=pca.ParetoConfig(population_size=12, n_generations=4, seed=7, max_sleeve_weight=0.70),
    )
    assert proof["passed"] is True
    assert proof["prefix_sha256_before"] == proof["prefix_sha256_after"]
    assert proof["future_mutation_detected"] is True


# ===========================================================================
# 5. Online Bandit Meta-Router V2 (`online_bandit_meta_router.py`)
# ===========================================================================
def test_bandit_safety_overlays_o4_r1_closed_failure_fail_closed_and_causality() -> None:
    ts = 1_795_910_400_000
    returns = {
        "carry_sameday": Decimal("0.0020"),
        "bayes_band": Decimal("0.0015"),
        "weekend_fade": Decimal("0.0010"),
        "buy_the_breakers": Decimal("0.0050"),
        "jelly_perp": Decimal("0.0030"),
    }

    # Normal calm step with closed-failure exclusion & O4 single-sleeve veto
    res = obmr.route_bandit_with_safety_overlays(
        sleeve_returns=returns,
        regime=obmr.REGIME_CALM_CARRY,
        bar_ts_ms=ts,
        decision_ts_ms=ts + 1_000,
        o4_vetoed_sleeves=["jelly_perp"],
        box_stress_bp=Decimal("35"),
        portfolio_drawdown_pct=Decimal("0.01"),
    )
    assert res["halted"] is False
    assert res["weight_conserved"] is True
    assert Decimal(res["gross_weight"]) <= Decimal("1.000000")
    assert Decimal(res["gross_weight"]) + Decimal(res["cash_reserve_weight"]) == Decimal("1.000000")
    assert Decimal(res["weights"]["buy_the_breakers"]) == Decimal("0.000000")
    assert Decimal(res["weights"]["jelly_perp"]) == Decimal("0.000000")
    assert "buy_the_breakers" in res["closed_failure_excluded"]
    assert "jelly_perp" in res["o4_vetoed_sleeves"]

    # R1 Box stress 100 bp -> 0.50x gross cap; 130 bp -> 0.25x gross cap
    stress = obmr.route_bandit_with_safety_overlays(
        sleeve_returns=returns,
        regime=obmr.REGIME_HIGH_VOL_STRESS,
        bar_ts_ms=ts,
        decision_ts_ms=ts + 1_000,
        box_stress_bp=Decimal("105"),
    )
    assert stress["r1_box_stress_scale"] == "0.50"
    assert Decimal(stress["gross_weight"]) <= Decimal("0.500000")

    crisis = obmr.route_bandit_with_safety_overlays(
        sleeve_returns=returns,
        regime=obmr.REGIME_CRISIS_CONTAGION,
        bar_ts_ms=ts,
        decision_ts_ms=ts + 1_000,
        box_stress_bp=Decimal("135"),
    )
    assert crisis["r1_box_stress_scale"] == "0.25"
    assert Decimal(crisis["gross_weight"]) <= Decimal("0.250000")

    # O4 global freeze -> exact 0.000000 everywhere
    o4_freeze = obmr.route_bandit_with_safety_overlays(
        sleeve_returns=returns,
        regime=obmr.REGIME_CALM_CARRY,
        bar_ts_ms=ts,
        decision_ts_ms=ts + 1_000,
        o4_global_freeze=True,
    )
    assert o4_freeze["halted"] is True
    assert o4_freeze["apex_self_defence_no_hold"] is True
    assert Decimal(o4_freeze["gross_weight"]) == Decimal("0.000000")

    # Fail-closed NaN box stress & stale telemetry
    nan_box = obmr.route_bandit_with_safety_overlays(
        sleeve_returns=returns,
        regime=obmr.REGIME_CALM_CARRY,
        bar_ts_ms=ts,
        decision_ts_ms=ts + 1_000,
        box_stress_bp=float("nan"),
    )
    assert nan_box["halted"] is True
    assert nan_box["fail_closed_triggered"] is True
    assert Decimal(nan_box["gross_weight"]) == Decimal("0.000000")

    stale = obmr.route_bandit_with_safety_overlays(
        sleeve_returns=returns,
        regime=obmr.REGIME_CALM_CARRY,
        bar_ts_ms=ts,
        decision_ts_ms=ts + 72 * 3_600_000,
        max_staleness_ms=48 * 3_600_000,
    )
    assert stale["halted"] is True
    assert "STALE_TELEMETRY" in stale["fail_closed_reasons"]
    assert Decimal(stale["gross_weight"]) == Decimal("0.000000")

    # Causality proof across multi-step stateful stream
    stream = [
        {
            "sleeve_returns": {"carry_sameday": 0.001 + 0.0002 * i, "bayes_band": 0.0008, "weekend_fade": 0.0005},
            "regime": obmr.REGIME_CALM_CARRY,
            "bar_ts_ms": ts + i * 86_400_000,
            "decision_ts_ms": ts + i * 86_400_000 + 1_000,
            "box_stress_bp": Decimal("35"),
        }
        for i in range(8)
    ]
    proof = obmr.prove_bandit_safety_overlays_causality(stream, cutoff_idx=4)
    assert proof["passed"] is True
    assert proof["prefix_sha256_before"] == proof["prefix_sha256_after"]
    assert proof["future_mutation_detected"] is True


# ===========================================================================
# 6. Regime Meta-Allocator V2 (`regime_meta_allocator.py`)
# ===========================================================================
def test_regime_meta_v2_overlays_fail_closed_and_causality() -> None:
    rng = np.random.default_rng(1234)
    n = 40
    idx = pd.date_range("2026-01-01", periods=n, freq="D")
    df = pd.DataFrame(
        {
            "carry_sameday": rng.normal(0.0012, 0.006, size=n),
            "trend_vt": rng.normal(0.0010, 0.008, size=n),
            "lead_lag_micro": rng.normal(0.0020, 0.005, size=n),
            "drift_perp": rng.normal(0.0015, 0.005, size=n),
        },
        index=idx,
    )
    mkt = pd.Series(rng.normal(0.0005, 0.015, size=n), index=idx)
    box_stress = [Decimal("35")] * 20 + [Decimal("105")] * 10 + [Decimal("135")] * 10
    o4_by_bar: list[list[str]] = [[] for _ in range(n)]
    o4_by_bar[15] = ["trend_vt"]

    res = rma.allocate_regime_meta_v2(
        df,
        mkt,
        box_stress_series=box_stress,
        o4_veto_by_bar=o4_by_bar,
        sleeve_venues={"drift_perp": "drift_v2"},
    )
    assert res["weight_conserved_all_bars"] is True
    assert "lead_lag_micro" in res["closed_failure_excluded"]
    assert "drift_perp" in res["drift_excluded"]
    assert all(Decimal(w) == Decimal("0.000000") for w in res["weights"]["lead_lag_micro"])
    assert all(Decimal(w) == Decimal("0.000000") for w in res["weights"]["drift_perp"])
    assert Decimal(res["weights"]["trend_vt"][15]) == Decimal("0.000000")
    assert res["scales"][5] == "1.00"
    assert res["scales"][25] == "0.50"
    assert res["scales"][35] == "0.25"
    assert Decimal(res["gross_weight_series"][35]) <= Decimal("0.250000")

    # Fail-closed NaN market return & stale timestamp
    mkt_nan = mkt.copy()
    mkt_nan.iloc[12] = float("nan")
    ts_ms = [1_795_000_000_000 + i * 86_400_000 for i in range(n)]
    ts_ms[22] = ts_ms[21] + 96 * 3_600_000  # > 48h stale gap
    res_fc = rma.allocate_regime_meta_v2(df, mkt_nan, timestamps_ms=ts_ms, max_staleness_ms=48 * 3_600_000)
    assert 12 in res_fc["fail_closed_bars"]
    assert 22 in res_fc["fail_closed_bars"]
    assert Decimal(res_fc["gross_weight_series"][12]) == Decimal("0.000000")
    assert Decimal(res_fc["gross_weight_series"][22]) == Decimal("0.000000")

    # Causality proof
    proof = rma.prove_regime_meta_v2_causality(df, mkt, cutoff_idx=20, box_stress_series=box_stress)
    assert proof["passed"] is True
    assert proof["prefix_sha256_before"] == proof["prefix_sha256_after"]
    assert proof["future_mutation_detected"] is True


# ===========================================================================
# 7. Execution ROI & Real Cost Attribution V2 (`execution_roi_monitor.py`)
# ===========================================================================
def test_execution_roi_v2_tca_home_vs_tokyo_alo_kamino_marginfi_jito_and_causality() -> None:
    now_ms = 1_795_910_400_000
    fills = [
        {
            "fill_id": "f1",
            "side": "buy",
            "qty": Decimal("10"),
            "decision_mid_px": Decimal("100.00"),
            "arrival_mid_px": Decimal("100.05"),
            "exec_px": Decimal("100.08"),
            "fee_usd": Decimal("0.15"),
            "is_maker": True,
            "decision_ts_ms": now_ms - 600_000,
            "exec_ts_ms": now_ms - 599_000,
            "markout_mids_by_horizon_s": {1: Decimal("100.04"), 30: Decimal("99.98"), 300: Decimal("100.18")},
        },
        {
            "fill_id": "f2",
            "side": "sell",
            "qty": Decimal("20"),
            "decision_mid_px": Decimal("100.00"),
            "arrival_mid_px": Decimal("99.95"),
            "exec_px": Decimal("99.90"),
            "fee_usd": Decimal("0.90"),
            "is_maker": False,
            "decision_ts_ms": now_ms - 400_000,
            "exec_ts_ms": now_ms - 399_000,
            "markout_mids_by_horizon_s": {1: Decimal("99.95"), 30: Decimal("100.00"), 300: Decimal("99.80")},
        },
        {
            "fill_id": "f3",
            "side": "buy",
            "qty": Decimal("15"),
            "decision_mid_px": Decimal("100.00"),
            "arrival_mid_px": Decimal("100.02"),
            "exec_px": Decimal("100.01"),
            "fee_usd": Decimal("0.225"),
            "is_maker": True,
            "decision_ts_ms": now_ms - 200_000,
            "exec_ts_ms": now_ms - 199_000,
            "markout_mids_by_horizon_s": {1: Decimal("100.00"), 30: Decimal("99.99"), 300: Decimal("100.05")},
        },
        {
            "fill_id": "f4",
            "side": "sell",
            "qty": Decimal("12"),
            "decision_mid_px": Decimal("100.00"),
            "arrival_mid_px": Decimal("99.98"),
            "exec_px": Decimal("99.96"),
            "fee_usd": Decimal("0.54"),
            "is_maker": False,
            "decision_ts_ms": now_ms - 10_000,
            "exec_ts_ms": now_ms - 9_000,
            # +300s horizon has NOT elapsed at now_ms -> must be causally excluded!
            "markout_mids_by_horizon_s": {1: Decimal("99.97"), 300: Decimal("90.00")},
        },
    ]

    # Exact Kamino ROUND_CEILING parity with Wave 27 PR1 `kamino_flash_fee_raw`
    sample_sf = (1 << 60) // 10_000  # ~1 bp in u64 2^60 fixed point
    k_ref = sjbe.kamino_flash_fee_raw(
        10_000_000_000,  # 10,000 USDC (6 dec)
        flash_loan_fee_sf=sample_sf,
        referral_fee_bps=2_000,
    )
    k_v2 = eroi.compute_kamino_vs_marginfi_flash_fee(
        lender="kamino",
        borrow_amount_raw=10_000_000_000,
        decimals=6,
        token_usd_price=Decimal("1.00"),
        flash_loan_fee_sf=sample_sf,
        referral_fee_bps=2_000,
    )
    assert k_v2["protocol_fee_raw"] == k_ref["protocol_fee_raw"]
    assert k_v2["referral_fee_raw"] == k_ref["referral_fee_raw"]
    assert k_v2["total_fee_raw"] == k_ref["total_fee_raw"]
    assert k_v2["total_fee_raw"] > 0

    m_v2 = eroi.compute_kamino_vs_marginfi_flash_fee(
        lender="marginfi_v2",
        borrow_amount_raw=10_000_000_000,
        decimals=6,
        token_usd_price=Decimal("1.00"),
    )
    assert m_v2["total_fee_raw"] == 0
    assert Decimal(m_v2["total_fee_usd"]) == Decimal("0")

    # Disabled Kamino u64::MAX sentinel and Drift lender fail closed
    with pytest.raises(ValueError, match="KAMINO_FLASH_LOANS_DISABLED"):
        eroi.compute_kamino_vs_marginfi_flash_fee(
            lender="kamino",
            borrow_amount_raw=1_000_000,
            flash_loan_fee_sf=eroi.KAMINO_U64_MAX,
        )
    with pytest.raises(ValueError, match="DRIFT_PROTOCOL_HARD_BLOCKED"):
        eroi.compute_kamino_vs_marginfi_flash_fee(lender="drift_v2", borrow_amount_raw=1_000_000)

    flash_loans = [
        {"lender": "kamino", "borrow_amount_raw": 10_000_000_000, "decimals": 6, "flash_loan_fee_sf": sample_sf, "referral_fee_bps": 2_000},
        {"lender": "marginfi_v2", "borrow_amount_raw": 10_000_000_000, "decimals": 6},
    ]
    jito_bundles = [
        {"bundle_id": "b1", "landed": True, "tip_lamports": 10_000_000, "gross_profit_usd": Decimal("18.00")},   # 0.01 SOL * $150 = $1.50
        {"bundle_id": "b2", "landed": False, "tip_lamports": 50_000_000, "gross_profit_usd": Decimal("25.00")},  # unlanded -> $0 tip burn!
        {"bundle_id": "b3", "landed": True, "tip_lamports": 20_000_000, "gross_profit_usd": Decimal("32.00")},   # 0.02 SOL * $150 = $3.00
    ]

    rep = eroi.analyze_execution_roi_v2(
        fills=fills,
        home_pc_scored_return_usd=Decimal("10000.00"),
        home_pc_realized_return_usd=Decimal("7400.00"),
        tokyo_vps_realized_return_usd=Decimal("9800.00"),
        tokyo_vps_monthly_cost_usd=Decimal("180.00"),
        alo_maker_notional_usd=Decimal("997500.00"),  # + $2,500 maker fills = $1,000,000.00 ALO notional
        flash_loans=flash_loans,
        jito_bundles=jito_bundles,
        sol_usd_price=Decimal("150.00"),
        now_ms=now_ms,
    )

    # TCA adverse selection checks + causal horizon censoring on f4
    assert rep["tca_adverse_selection"]["fills_count"] == 4
    assert "300" not in rep["tca_adverse_selection"]["fills"][3]["markouts"]
    assert "1" in rep["tca_adverse_selection"]["adverse_selection_by_horizon_s"]
    assert "30" in rep["tca_adverse_selection"]["adverse_selection_by_horizon_s"]

    # Home-PC vs Tokyo-VPS 25% lag benchmark
    hv = rep["home_pc_vs_tokyo_vps"]
    assert hv["lag_shortfall_benchmark_pct"] == "25.00"
    assert hv["home_pc_shortfall_pct"] == "26.00"
    assert hv["exceeds_25pct_lag_benchmark"] is True
    assert hv["tokyo_vps_uplift_usd"] == "2400.00"
    assert hv["tokyo_vps_net_roi_usd"] == "2220.00"

    # ALO maker savings: $1,000,000 * 3.00 bp = $300.00 exact
    alo = rep["alo_maker_savings"]
    assert alo["alo_maker_notional_usd"] == "1000000.00"
    assert alo["alo_savings_per_side_bp"] == "3.0000"
    assert alo["alo_maker_savings_usd"] == "300.00"

    # Flash loan fees: Kamino > 0, MarginFi == 0
    fl_rep = rep["flash_loan_fees"]
    assert fl_rep["kamino_never_zero_bp_assumed"] is True
    assert fl_rep["kamino_rounding_mode"] == "ROUND_CEILING"
    assert Decimal(fl_rep["kamino_total_fee_usd"]) > Decimal("0")
    assert Decimal(fl_rep["marginfi_v2_total_fee_usd"]) == Decimal("0")

    # Jito tip drag: 2 landed bundles paid $1.50 + $3.00 = $4.50 on $50.00 gross = 9.00% drag
    jito = rep["jito_tip_drag"]
    assert jito["bundles_landed"] == 2
    assert jito["bundles_unlanded_zero_tip_burn"] == 1
    assert Decimal(jito["total_jito_tips_landed_usd"]) == Decimal("4.500000")
    assert jito["jito_tip_drag_pct_of_gross_profit"] == "9.00"

    json.dumps(rep, allow_nan=False)

    # Causality proof
    proof = eroi.prove_execution_roi_v2_causality(fills, flash_loans=flash_loans, jito_bundles=jito_bundles, cutoff_idx=1)
    assert proof["passed"] is True
    assert proof["prefix_sha256_before"] == proof["prefix_sha256_after"]
    assert proof["future_mutation_detected"] is True


def test_execution_roi_v2_fail_closed_edge_cases() -> None:
    # Kamino without decoded sf NEVER assumes 0 bp
    k_def = eroi.compute_kamino_vs_marginfi_flash_fee(
        lender="kamino",
        borrow_amount_raw=10_000_000,  # 10 USDC
        decimals=6,
    )
    assert k_def["total_fee_raw"] >= 1
    assert k_def["fee_source"] == "KAMINO_ASSUMED_CONSERVATIVE_BP"

    with pytest.raises(ValueError):
        eroi.compute_kamino_vs_marginfi_flash_fee(
            lender="kamino",
            borrow_amount_raw=10_000_000,
            assumed_kamino_fee_bp=Decimal("0"),
        )

    # Non-causal fill timestamp (exec_ts_ms < decision_ts_ms) fails closed
    with pytest.raises(ValueError, match="non-causal"):
        eroi.analyze_execution_roi_v2(
            fills=[
                {
                    "side": "buy",
                    "qty": Decimal("1"),
                    "decision_mid_px": Decimal("100"),
                    "arrival_mid_px": Decimal("100"),
                    "exec_px": Decimal("100"),
                    "decision_ts_ms": 2_000,
                    "exec_ts_ms": 1_000,
                }
            ]
        )


def test_dual_trigger_regime_throttle_and_all_closed_failures_in_routers() -> None:
    # Dual trigger: BTC < MA200 AND box_stress == 100 bp -> 0.25x
    dual = pmr.compute_regime_throttle_4x_atr(
        btc_price=Decimal("58000"),
        btc_ma200=Decimal("64000"),
        box_stress_bp=Decimal("100"),
        current_drawdown_pct=Decimal("0.04"),
    )
    assert dual["multiplier"] == "0.25"

    # Single trigger: BTC < MA200 with calm box (35 bp) -> 0.50x
    btc_only = pmr.compute_regime_throttle_4x_atr(
        btc_price=Decimal("58000"),
        btc_ma200=Decimal("64000"),
        box_stress_bp=Decimal("35"),
        current_drawdown_pct=Decimal("0.04"),
    )
    assert btc_only["multiplier"] == "0.50"

    # Missing telemetry -> 0.25x floor; negative drawdown -> 0.00x
    miss = pmr.compute_regime_throttle_4x_atr(
        btc_price=None,
        btc_ma200=Decimal("64000"),
        box_stress_bp=Decimal("35"),
        current_drawdown_pct=Decimal("0.04"),
    )
    assert miss["multiplier"] == "0.25"
    neg_dd = pmr.compute_regime_throttle_4x_atr(
        btc_price=Decimal("70000"),
        btc_ma200=Decimal("64000"),
        box_stress_bp=Decimal("35"),
        current_drawdown_pct=Decimal("-0.01"),
    )
    assert neg_dd["multiplier"] == "0.00"

    # Every one of the 9 closed-failure families is zeroed in Bandit & Regime Meta V2
    ts = 1_795_910_400_000
    s_rets = {"clean_carry": Decimal("0.0015"), "clean_trend": Decimal("0.0012")}
    for fam in ALL_CLOSED_FAILURE_FAMILIES:
        s_rets[f"sleeve_{fam}"] = Decimal("0.0040")
    b_res = obmr.route_bandit_with_safety_overlays(
        sleeve_returns=s_rets,
        regime=obmr.REGIME_CALM_CARRY,
        bar_ts_ms=ts,
        decision_ts_ms=ts + 1_000,
    )
    assert b_res["weight_conserved"] is True
    for fam in ALL_CLOSED_FAILURE_FAMILIES:
        assert Decimal(b_res["weights"][f"sleeve_{fam}"]) == Decimal("0.000000")

    idx = pd.date_range("2026-01-01", periods=15, freq="D")
    df = pd.DataFrame({k: [float(v)] * 15 for k, v in s_rets.items()}, index=idx)
    mkt = pd.Series([0.001] * 15, index=idx)
    rm_res = rma.allocate_regime_meta_v2(df, mkt)
    assert rm_res["weight_conserved_all_bars"] is True
    for fam in ALL_CLOSED_FAILURE_FAMILIES:
        assert all(Decimal(w) == Decimal("0.000000") for w in rm_res["weights"][f"sleeve_{fam}"])


def test_target_7_modules_have_zero_hardcoded_trial_count_literals() -> None:
    from tests.test_trial_count_lockstep import scan_source_for_hardcoded_trials
    import hashlib

    violations: list[str] = []
    for rel in TARGET_MODULE_PATHS:
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        violations.extend(scan_source_for_hardcoded_trials(src, filename=rel))
    assert violations == [], f"Hardcoded *TRIALS* literal found: {violations}"

    # Verify pareto_capital_allocator pure FIPS 180-4 SHA-256 bit-for-bit matches hashlib.sha256
    for sample in (b"", b"abc", b"apex-wave29c-pareto-sha256" * 20):
        assert pca._sha256_hex(sample) == hashlib.sha256(sample).hexdigest()


