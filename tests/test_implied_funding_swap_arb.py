"""Comprehensive offline verification suite for APEX Wave 14 Engine #3:
Implied-vs-Realized Funding-Rate Swap & Yield-Tokenization Arbitrage
(Pendle PT/YT & Boros-Style Fixed-vs-Floating Carry).
"""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path
import random
import sys

import pytest

from apex.strategies import implied_funding_swap_arb as ifsa
from apex.trials import REGISTRY_TRIALS


# ---------------------------------------------------------------------------
# 1. Pure-Stdlib, Constitutional Safety, Honesty & Live-Block Tests
# ---------------------------------------------------------------------------
def test_pure_stdlib_imports_only() -> None:
    module_path = Path(ifsa.__file__).resolve()
    tree = ast.parse(module_path.read_text(encoding="utf-8"), filename=str(module_path))
    stdlib_names = getattr(sys, "stdlib_module_names", frozenset())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in stdlib_names, f"Non-stdlib import forbidden: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
            top = node.module.split(".")[0]
            assert top in stdlib_names, f"Non-stdlib import forbidden: {node.module}"


def test_constitutional_paper_shadow_and_live_permission_error() -> None:
    assert ifsa.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert ifsa.PAPER_SHADOW_ONLY is True
    assert ifsa.LIVE_ORDER_CAPABLE is False
    assert ifsa.live_order_capable is False
    assert ifsa.CANDIDATE_STATUS == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert ifsa.ADVISORY_ONLY is True

    with pytest.raises(PermissionError):
        ifsa.assert_paper_shadow_only(live=True)
    with pytest.raises(PermissionError):
        ifsa.ImpliedFundingArbConfig(live=True)
    with pytest.raises(ValueError):
        ifsa.ImpliedFundingArbConfig(execution_mode="LIVE")
    with pytest.raises(ValueError):
        ifsa.ImpliedFundingArbConfig(live_order_capable=True)

    obs = ifsa.make_synthetic_implied_funding_series(n_days=30, seed=7)
    with pytest.raises(PermissionError):
        ifsa.score_implied_funding_arb_causal(obs[:48], live=True)
    with pytest.raises(PermissionError):
        ifsa.simulate_implied_funding_arb(obs[:48], live=True)
    with pytest.raises(PermissionError):
        ifsa.build_implied_funding_arb_summary(starting_capital_usd=200_000.0, live=True)


def test_fee_schedule_verified_false_honesty() -> None:
    assert ifsa.FEE_SCHEDULE_VERIFIED is False
    assert ifsa.fee_schedule_verified is False
    for name, sched in ifsa.PROTOCOL_FEE_SCHEDULES.items():
        assert sched["fee_schedule_verified"] is False, f"{name} must be unverified"

    with pytest.raises(ValueError):
        ifsa.ImpliedFundingArbConfig(fee_schedule_verified=True)

    priced = ifsa.price_pt_yt_and_swap(0.25, 30.0, 50_000.0)
    assert priced["fee_schedule_verified"] is False

    obs = ifsa.make_synthetic_implied_funding_series(n_days=30, seed=11)
    sigs = ifsa.score_implied_funding_arb_causal(obs[:60])
    assert all(s.fee_schedule_verified is False for s in sigs)

    sim = ifsa.simulate_implied_funding_arb(obs[:60])
    assert sim["fee_schedule_verified"] is False


# ---------------------------------------------------------------------------
# 2. Exact Pricing Identities: PT + YT == 1.0, Theta & DV01 Finite-Difference
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("implied_apr", [-0.25, 0.0, 0.08, 0.25, 0.55, 1.10])
@pytest.mark.parametrize("days", [1.0, 7.0, 30.0, 90.0, 365.0])
def test_pt_yt_parity_conservation_and_theta(implied_apr: float, days: float) -> None:
    res = ifsa.price_pt_yt_and_swap(implied_apr, days, 100_000.0)
    tau = days / 365.0
    expected_pt = (1.0 + implied_apr) ** (-tau)

    assert math.isclose(res["pt_price"], expected_pt, rel_tol=1e-12, abs_tol=1e-14)
    assert math.isclose(res["pt_price"] + res["yt_price"], 1.0, rel_tol=0.0, abs_tol=1e-15)
    assert math.isclose(res["pt_yt_sum"], 1.0, rel_tol=0.0, abs_tol=1e-15)
    assert math.isclose(res["pt_theta_ann"] + res["yt_theta_ann"], 0.0, abs_tol=1e-15)

    if implied_apr > 0.0:
        assert 0.0 < res["pt_price"] < 1.0
        assert 0.0 < res["yt_price"] < 1.0
        assert res["pt_theta_daily"] > 0.0  # pull-to-par convergence
        assert res["yt_theta_daily"] < 0.0  # YT time decay

    # Central finite-difference check on PT & YT daily theta (when days >= 2)
    if days >= 2.0:
        dt_days = 1.0e-3
        p_later = ifsa.price_pt_yt_and_swap(implied_apr, days - dt_days, 100_000.0)
        p_earlier = ifsa.price_pt_yt_and_swap(implied_apr, days + dt_days, 100_000.0)
        fd_pt_theta_daily = (p_later["pt_price"] - p_earlier["pt_price"]) / (2.0 * dt_days)
        fd_yt_theta_daily = (p_later["yt_price"] - p_earlier["yt_price"]) / (2.0 * dt_days)
        assert math.isclose(res["pt_theta_daily"], fd_pt_theta_daily, rel_tol=1e-7, abs_tol=1e-11)
        assert math.isclose(res["yt_theta_daily"], fd_yt_theta_daily, rel_tol=1e-7, abs_tol=1e-11)


@pytest.mark.parametrize("receive_fixed", [True, False])
@pytest.mark.parametrize("days,notional", [(15.0, 50_000.0), (60.0, 200_000.0), (120.0, 500_000.0)])
def test_swap_dv01_and_pt_dv01_finite_difference(receive_fixed: bool, days: float, notional: float) -> None:
    r_fixed = 0.28
    r_imp = 0.16
    res = ifsa.price_pt_yt_and_swap(
        r_imp,
        days,
        notional,
        entry_fixed_apr=r_fixed,
        receive_fixed=receive_fixed,
    )
    tau = days / 365.0
    sign = 1.0 if receive_fixed else -1.0

    # Exact closed-form PV & DV01 formulas
    assert math.isclose(res["swap_pv_usd"], sign * notional * (r_fixed - r_imp) * tau, rel_tol=1e-12)
    assert math.isclose(res["dv01_usd"], notional * tau * 1.0e-4, rel_tol=1e-12)
    assert math.isclose(res["signed_dv01_usd"], -sign * notional * tau * 1.0e-4, rel_tol=1e-12)

    # Central finite-difference DV01 verification for swap PV and PT price
    h = 1.0e-5
    up = ifsa.price_pt_yt_and_swap(r_imp + h, days, notional, entry_fixed_apr=r_fixed, receive_fixed=receive_fixed)
    dn = ifsa.price_pt_yt_and_swap(r_imp - h, days, notional, entry_fixed_apr=r_fixed, receive_fixed=receive_fixed)

    fd_signed_dv01 = ((up["swap_pv_usd"] - dn["swap_pv_usd"]) / (2.0 * h)) * 1.0e-4
    assert math.isclose(res["signed_dv01_usd"], fd_signed_dv01, rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(res["dv01_usd"], abs(fd_signed_dv01), rel_tol=1e-9, abs_tol=1e-9)

    fd_pt_dv01 = abs(((up["pt_price"] - dn["pt_price"]) / (2.0 * h)) * notional * 1.0e-4)
    assert math.isclose(res["pt_dv01_usd"], fd_pt_dv01, rel_tol=1e-7, abs_tol=1e-9)

    # Receive-fixed breakeven must lie strictly below fixed rate; pay-fixed strictly above
    assert res["breakeven_receive_fixed_apr"] < r_fixed
    assert res["breakeven_pay_fixed_apr"] > r_fixed


# ---------------------------------------------------------------------------
# 3. Fail-Closed NaN / Inf / Non-Positive Validation Tests
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "kwargs",
    [
        {"implied_apr": float("nan"), "days_to_maturity": 30.0, "notional_usd": 10_000.0},
        {"implied_apr": float("inf"), "days_to_maturity": 30.0, "notional_usd": 10_000.0},
        {"implied_apr": -1.0, "days_to_maturity": 30.0, "notional_usd": 10_000.0},
        {"implied_apr": -1.25, "days_to_maturity": 30.0, "notional_usd": 10_000.0},
        {"implied_apr": 0.20, "days_to_maturity": 0.0, "notional_usd": 10_000.0},
        {"implied_apr": 0.20, "days_to_maturity": -5.0, "notional_usd": 10_000.0},
        {"implied_apr": 0.20, "days_to_maturity": float("nan"), "notional_usd": 10_000.0},
        {"implied_apr": 0.20, "days_to_maturity": 30.0, "notional_usd": 0.0},
        {"implied_apr": 0.20, "days_to_maturity": 30.0, "notional_usd": -100.0},
        {"implied_apr": 0.20, "days_to_maturity": 30.0, "notional_usd": float("inf")},
        {"implied_apr": True, "days_to_maturity": 30.0, "notional_usd": 10_000.0},
    ],
)
def test_price_pt_yt_and_swap_fail_closed(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        ifsa.price_pt_yt_and_swap(**kwargs)


def test_forecast_and_scorer_fail_closed_on_nan_inf() -> None:
    with pytest.raises(ValueError):
        ifsa.forecast_realized_funding_causal([])
    with pytest.raises(ValueError):
        ifsa.forecast_realized_funding_causal([0.0000125, float("nan"), 0.0000125])
    with pytest.raises(ValueError):
        ifsa.forecast_realized_funding_causal([0.0000125, float("inf")])
    with pytest.raises(ValueError):
        ifsa.forecast_realized_funding_causal([0.0000125], oi_zscore=float("nan"))
    with pytest.raises(ValueError):
        ifsa.forecast_realized_funding_causal([0.0000125], horizon_days=0.0)
    with pytest.raises(ValueError):
        ifsa.forecast_realized_funding_causal([0.0000125], funding_interval_hours=5.0)

    obs = ifsa.make_synthetic_implied_funding_series(n_days=30, seed=13)[:40]
    bad_nan_imp = ifsa.ImpliedFundingBar(**{**obs[-1].to_dict(), "implied_apr": float("nan")})
    bad_inf_fund = ifsa.ImpliedFundingBar(**{**obs[-1].to_dict(), "realized_funding_1h": float("inf")})
    bad_nan_tvl = ifsa.ImpliedFundingBar(**{**obs[-1].to_dict(), "protocol_tvl_usd": float("nan")})
    for bad in (bad_nan_imp, bad_inf_fund, bad_nan_tvl):
        sigs = ifsa.score_implied_funding_arb_causal(obs[:-1] + [bad])
        assert sigs[-1].target_weight == 0.0
        assert sigs[-1].direction == 0
        assert sigs[-1].action.startswith("REJECT_")
        assert sigs[-1].guard_triggered is True


# ---------------------------------------------------------------------------
# 4. Mandatory Bit-for-Bit Lookahead Shuffling Proofs (All 3 Core Engines)
# ---------------------------------------------------------------------------
def test_lookahead_shuffling_proof_forecast_realized_funding_causal() -> None:
    rng = random.Random(9001)
    history = [rng.gauss(0.000015, 0.000025) for _ in range(240)]
    cutoff = 120

    # Mutate + shuffle tail strictly > cutoff AND inject NaN/Inf beyond cutoff
    tail_mutated = list(history[cutoff + 1 :])
    rng.shuffle(tail_mutated)
    tail_mutated = [x * 5.0 + 0.001 for x in tail_mutated]
    tail_mutated[0] = float("nan")
    tail_mutated[-1] = float("inf")
    mutated = history[: cutoff + 1] + tail_mutated

    for idx in (0, 12, 48, 96, cutoff):
        base_fc = ifsa.forecast_realized_funding_causal(history, oi_zscore=1.2, basis_ann=0.22, as_of_idx=idx)
        mut_fc = ifsa.forecast_realized_funding_causal(mutated, oi_zscore=1.2, basis_ann=0.22, as_of_idx=idx)
        assert base_fc == mut_fc, f"Lookahead leak detected in forecast at idx={idx}"


def test_lookahead_shuffling_proof_scorer_and_simulator() -> None:
    obs = ifsa.make_synthetic_implied_funding_series(n_days=45, seed=2026)
    audit = ifsa.run_lookahead_shuffling_audit(obs, cutoff_idx=500, seed=777)
    assert audit["passed"] is True
    assert audit["signal_mismatches"] == 0
    assert audit["simulator_mismatches"] == 0

    # Also verify direct streaming bit-for-bit equality between scorer forecast and standalone forecaster
    cfg = ifsa.ImpliedFundingArbConfig()
    sigs = ifsa.score_implied_funding_arb_causal(obs[:120], cfg=cfg)
    raw_1h = [b.realized_funding_1h for b in obs[:120]]
    for check_idx in (24, 50, 100, 119):
        standalone = ifsa.forecast_realized_funding_causal(
            raw_1h,
            oi_zscore=obs[check_idx].oi_zscore,
            basis_ann=obs[check_idx].basis_ann,
            horizon_days=obs[check_idx].days_to_maturity,
            as_of_idx=check_idx,
            fast_halflife_h=cfg.fast_halflife_h,
            slow_halflife_h=cfg.slow_halflife_h,
            mean_reversion_halflife_days=cfg.mean_reversion_halflife_days,
        )
        assert math.isclose(sigs[check_idx].forecast_realized_apr, standalone["forecast_apr"], abs_tol=1e-6)
        assert math.isclose(sigs[check_idx].uncertainty_apr, standalone["uncertainty_apr"], abs_tol=1e-6)


# ---------------------------------------------------------------------------
# 5. Maturity-Cliff Guard, <=20% Protocol Cap, Pause/Depeg & Stop-Loss Tests
# ---------------------------------------------------------------------------
def test_maturity_cliff_24h_guard_and_protocol_cap() -> None:
    with pytest.raises(ValueError):
        ifsa.ImpliedFundingArbConfig(max_single_protocol_weight=0.25)
    with pytest.raises(ValueError):
        ifsa.ImpliedFundingArbConfig(maturity_roll_buffer_hours=12.0)

    # Warm up 30 calm hours, then inject massive mania inside vs outside 24h cliff
    base_ts = 1_735_689_600_000
    hour_ms = 3_600_000
    warmup = [
        ifsa.ImpliedFundingBar(
            event_ts_ms=base_ts + i * hour_ms,
            arrival_ts_ms=base_ts + i * hour_ms + 100,
            protocol="pendle",
            market_id="PENDLE-ETH-30D",
            instrument="PENDLE_PT_YT",
            implied_apr=0.12,
            realized_funding_1h=0.1095 / ifsa.HOURS_PER_YEAR,
            days_to_maturity=20.0 - i / 24.0,
        )
        for i in range(30)
    ]

    # Inside final 24h cliff (24.0h, 12.0h, 1.0h remaining) -> MUST be unconditionally flat!
    for cliff_days in (1.0, 0.5, 1.0 / 24.0):
        cliff_bar = ifsa.ImpliedFundingBar(
            event_ts_ms=base_ts + 30 * hour_ms,
            arrival_ts_ms=base_ts + 30 * hour_ms + 100,
            protocol="pendle",
            market_id="PENDLE-ETH-30D",
            instrument="PENDLE_PT_YT",
            implied_apr=0.85,  # Huge mania spread
            realized_funding_1h=0.1095 / ifsa.HOURS_PER_YEAR,
            days_to_maturity=cliff_days,
        )
        sig = ifsa.score_implied_funding_arb_causal(warmup + [cliff_bar])[-1]
        assert sig.target_weight == 0.0
        assert sig.direction == 0
        assert sig.action == "MATURITY_CLIFF_EXIT"
        assert sig.maturity_cliff_blocked is True

    # Outside 24h cliff (e.g. 20 days remaining, mania implied_apr = 0.45) -> enters <= 20%
    open_bar = ifsa.ImpliedFundingBar(
        event_ts_ms=base_ts + 30 * hour_ms,
        arrival_ts_ms=base_ts + 30 * hour_ms + 100,
        protocol="pendle",
        market_id="PENDLE-ETH-30D",
        instrument="PENDLE_PT_YT",
        implied_apr=0.45,
        realized_funding_1h=0.1095 / ifsa.HOURS_PER_YEAR,
        days_to_maturity=20.0,
    )
    open_sig = ifsa.score_implied_funding_arb_causal(warmup + [open_bar])[-1]
    assert open_sig.direction == 1
    assert 0.0 < open_sig.target_weight <= 0.20

    # Multi-market single-protocol cap across 3 Pendle markets -> total <= 0.20
    s1 = open_sig
    s2 = ifsa.ImpliedFundingSignal(**{**open_sig.to_dict(), "market_id": "PENDLE-BTC-30D"})
    s3 = ifsa.ImpliedFundingSignal(**{**open_sig.to_dict(), "market_id": "PENDLE-SOL-30D"})
    s_boros = ifsa.ImpliedFundingSignal(
        **{**open_sig.to_dict(), "protocol": "boros", "market_id": "BOROS-ETH-30D"}
    )
    alloc = ifsa.allocate_protocol_capped_weights([s1, s2, s3, s_boros])
    pendle_sum = abs(alloc["PENDLE-ETH-30D"]) + abs(alloc["PENDLE-BTC-30D"]) + abs(alloc["PENDLE-SOL-30D"])
    assert pendle_sum <= 0.20 + 1e-9
    assert abs(alloc["BOROS-ETH-30D"]) <= 0.20 + 1e-9


def test_depeg_pause_smart_contract_staleness_and_convex_stoploss() -> None:
    base_ts = 1_735_689_600_000
    hour_ms = 3_600_000
    warmup = [
        ifsa.ImpliedFundingBar(
            event_ts_ms=base_ts + i * hour_ms,
            arrival_ts_ms=base_ts + i * hour_ms + 100,
            protocol="boros",
            market_id="BOROS-BTC-30D",
            instrument="BOROS_FUNDING_SWAP",
            implied_apr=0.12,
            realized_funding_1h=0.12 / ifsa.HOURS_PER_YEAR,
            days_to_maturity=25.0 - i / 24.0,
        )
        for i in range(30)
    ]

    # Depeg, pause, smart-contract alert, unarrived, stale -> all fail closed
    guard_cases = [
        ({"underlying_peg_deviation_bp": 150.0}, "GUARD_DEPEG_PAUSE"),
        ({"protocol_paused": True}, "GUARD_PROTOCOL_PAUSED"),
        ({"smart_contract_alert": True}, "GUARD_SMART_CONTRACT_ALERT"),
        ({"protocol_tvl_usd": 5_000_000.0}, "GUARD_LOW_TVL"),
        ({"protocol_health_score": 40.0}, "GUARD_PROTOCOL_HEALTH"),
    ]
    for overrides, expected_action in guard_cases:
        bar = ifsa.ImpliedFundingBar(
            event_ts_ms=base_ts + 30 * hour_ms,
            arrival_ts_ms=base_ts + 30 * hour_ms + 100,
            protocol="boros",
            market_id="BOROS-BTC-30D",
            instrument="BOROS_FUNDING_SWAP",
            implied_apr=0.45,
            realized_funding_1h=0.12 / ifsa.HOURS_PER_YEAR,
            days_to_maturity=20.0,
            **overrides,
        )
        sig = ifsa.score_implied_funding_arb_causal(warmup + [bar])[-1]
        assert sig.target_weight == 0.0
        assert sig.action == expected_action
        assert sig.guard_triggered is True

    # Unarrived data & stale data fail closed
    unarrived_bar = ifsa.ImpliedFundingBar(
        event_ts_ms=base_ts + 30 * hour_ms,
        arrival_ts_ms=base_ts + 30 * hour_ms + 5_000,
        protocol="boros",
        market_id="BOROS-BTC-30D",
        instrument="BOROS_FUNDING_SWAP",
        implied_apr=0.45,
        realized_funding_1h=0.12 / ifsa.HOURS_PER_YEAR,
        days_to_maturity=20.0,
    )
    dec_times = [b.arrival_ts_ms for b in warmup] + [base_ts + 30 * hour_ms + 1_000]
    sig_unarr = ifsa.score_implied_funding_arb_causal(warmup + [unarrived_bar], decision_ts_series=dec_times)[-1]
    assert sig_unarr.action == "REJECT_UNARRIVED"
    assert sig_unarr.target_weight == 0.0

    # Incomplete protocol telemetry -> halved weight cap & larger haircut (never defaults to healthy!)
    incomp_bar = ifsa.ImpliedFundingBar(
        event_ts_ms=base_ts + 30 * hour_ms,
        arrival_ts_ms=base_ts + 30 * hour_ms + 100,
        protocol="boros",
        market_id="BOROS-BTC-30D",
        instrument="BOROS_FUNDING_SWAP",
        implied_apr=0.50,
        realized_funding_1h=0.12 / ifsa.HOURS_PER_YEAR,
        days_to_maturity=20.0,
        protocol_tvl_usd=None,
        protocol_health_score=None,
    )
    sig_incomp = ifsa.score_implied_funding_arb_causal(warmup + [incomp_bar])[-1]
    assert sig_incomp.effective_protocol_cap <= 0.10 + 1e-9
    assert abs(sig_incomp.target_weight) <= 0.10 + 1e-9

    # Pay-Fixed convex stop-loss trigger test
    pay_bars = list(warmup)
    # Enter pay-fixed at bar 30 when implied collapses to -0.08 vs 0.12 structural funding
    pay_bars.append(
        ifsa.ImpliedFundingBar(
            event_ts_ms=base_ts + 30 * hour_ms,
            arrival_ts_ms=base_ts + 30 * hour_ms + 100,
            protocol="boros",
            market_id="BOROS-BTC-30D",
            instrument="BOROS_FUNDING_SWAP",
            implied_apr=-0.08,
            realized_funding_1h=0.14 / ifsa.HOURS_PER_YEAR,
            days_to_maturity=30.0,
        )
    )
    # Next bar: implied plunges catastrophically to -0.35 -> MTM loss exceeds 1.5% stop-loss!
    pay_bars.append(
        ifsa.ImpliedFundingBar(
            event_ts_ms=base_ts + 31 * hour_ms,
            arrival_ts_ms=base_ts + 31 * hour_ms + 100,
            protocol="boros",
            market_id="BOROS-BTC-30D",
            instrument="BOROS_FUNDING_SWAP",
            implied_apr=-0.35,
            realized_funding_1h=0.14 / ifsa.HOURS_PER_YEAR,
            days_to_maturity=30.0 - 1.0 / 24.0,
        )
    )
    sim_stop = ifsa.simulate_implied_funding_arb(pay_bars, starting_capital_usd=200_000.0)
    assert sim_stop["executed_weights"][30] < 0.0
    assert sim_stop["stop_loss_triggers"] >= 1
    assert sim_stop["executed_weights"][31] == 0.0


# ---------------------------------------------------------------------------
# 6. Full Benchmark Summary: Cost Stress, Capacity Decay, 7 Crises, DSR/PBO, JSON
# ---------------------------------------------------------------------------
def test_build_implied_funding_arb_summary_institutional_benchmark() -> None:
    summary = ifsa.build_implied_funding_arb_summary(starting_capital_usd=200_000.0)

    # Strict RFC-8259 allow_nan=False JSON check
    encoded = json.dumps(summary, allow_nan=False, sort_keys=True)
    assert "NaN" not in encoded and "Infinity" not in encoded

    # Constitutional & honesty checks
    assert summary["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert summary["live_order_capable"] is False
    assert summary["fee_schedule_verified"] is False
    assert summary["single_protocol_cap"] == 0.20
    assert summary["maturity_roll_buffer_hours"] == 24.0
    assert summary["starting_capital_usd"] == 200_000.0

    # Baseline 1.0x performance realism, delta-neutrality & protocol cap
    b1 = summary["baseline_1x"]
    assert b1["protocol_cap_respected"] is True
    assert b1["max_observed_weight"] <= 0.20 + 1e-9
    assert b1["maturity_cliff_exits"] > 0
    assert b1["guard_halts"] > 0
    assert abs(b1["spot_beta"]) < 0.15  # Delta-neutral fixed-income lock-in
    assert b1["net_metrics"]["sharpe"] > 0.75
    assert b1["net_metrics"]["sharpe"] < 3.0  # Realistic institutional Sharpe (not an unproven >= 3.0 bug)
    assert b1["net_metrics"]["high_sharpe_bug_warning"] is False

    # 1.0x -> 1.5x -> 2.0x -> 3.0x cost stress monotonicity
    cs = summary["cost_stress"]
    assert [row["cost_mult"] for row in cs] == [1.0, 1.5, 2.0, 3.0]
    for i in range(len(cs) - 1):
        assert cs[i]["total_cost_usd"] < cs[i + 1]["total_cost_usd"]
        assert cs[i]["net_cumulative_return"] >= cs[i + 1]["net_cumulative_return"]
        assert cs[i]["net_sharpe"] >= cs[i + 1]["net_sharpe"]
    assert cs[2]["net_sharpe"] > 0.0  # Still positive at 2.0x cost stress!

    # $100k -> $250M Almgren-Chriss capacity decay monotonicity
    cap = summary["capacity_scaling"]
    tiers = cap["tiers"]
    assert [t["aum_usd"] for t in tiers] == [100_000.0, 1_000_000.0, 10_000_000.0, 50_000_000.0, 250_000_000.0]
    for i in range(len(tiers) - 1):
        assert tiers[i]["amm_market_impact_bp"] < tiers[i + 1]["amm_market_impact_bp"]
        assert tiers[i]["net_sharpe"] >= tiers[i + 1]["net_sharpe"]
    assert tiers[0]["net_sharpe"] > tiers[-1]["net_sharpe"]
    assert cap["breakeven_aum_usd"] > 0.0

    # Purged Walk-Forward OOS
    wf = summary["purged_walk_forward_oos"]
    assert wf["n_splits"] == 4
    assert wf["purge_days"] >= 2
    assert wf["embargo_days"] >= 2
    assert wf["oos_net_metrics"]["sharpe"] > 0.50

    # DSR (N=320, FIRM_SR_SD=0.91) & CSCV PBO
    stat = summary["statistical_discipline"]
    assert stat["n_trials"] == REGISTRY_TRIALS
    assert stat["firm_sr_sd"] == 0.91
    assert 0.0 <= stat["dsr"] <= 1.0
    assert stat["cscv_pbo"]["n_cscv_splits"] == 70
    assert 0.0 <= stat["cscv_pbo"]["pbo"] <= 1.0

    # All 7 historical crypto crises
    crises = summary["seven_crypto_crises"]
    assert crises["crisis_count"] == 7
    date_codes = [s["date_code"] for s in crises["scenarios"]]
    assert date_codes == ["2020-03", "2021-05", "2022-05", "2022-11", "2023-03", "2024-08", "2025-10"]
    assert crises["all_survived"] is True
    assert crises["all_outperformed_unhedged_floating"] is True
    for sc in crises["scenarios"]:
        assert sc["fixed_lockin_swap_mtm_hedge_pct"] > 0.0
        assert sc["net_strategy_pnl_pct"] > sc["unhedged_floating_carry_pnl_pct"]
    by_date = {s["date_code"]: s for s in crises["scenarios"]}
    assert by_date["2022-05"]["depeg_guard_triggered"] is True
    assert by_date["2023-03"]["depeg_guard_triggered"] is True

    # Built-in lookahead shuffling proof
    assert summary["lookahead_audit"]["passed"] is True
    assert summary["lookahead_audit"]["signal_mismatches"] == 0
    assert summary["lookahead_audit"]["simulator_mismatches"] == 0


def test_pnl_telescoping_conservation_and_no_double_counting() -> None:
    """Verify holding a fixed swap across implied moves conserves exact carry + terminal PV."""
    base_ts = 1_735_689_600_000
    hour_ms = 3_600_000
    bars = [
        ifsa.ImpliedFundingBar(
            event_ts_ms=base_ts + i * hour_ms,
            arrival_ts_ms=base_ts + i * hour_ms + 100,
            protocol="boros",
            market_id="BOROS-ETH-30D",
            instrument="BOROS_FUNDING_SWAP",
            implied_apr=0.11,
            realized_funding_1h=0.11 / ifsa.HOURS_PER_YEAR,
            days_to_maturity=30.0 - i / 24.0,
            amm_half_spread_bp=0.0,
            amm_fee_bp=0.0,
            amm_impact_bp=0.0,
            perp_fee_bp=0.0,
            perp_slippage_bp=0.0,
            gas_usd=0.0,
        )
        for i in range(25)
    ]
    # Bar 25 opens Receive-Fixed at 0.35 APR with 28.0 days remaining; bars 26..35 oscillate implied
    # rate wildly, then bar 35 lands back at 0.35 APR -> cumulative swap MTM delta must telescope to 0.0!
    implied_path = [0.35, 0.42, 0.38, 0.29, 0.33, 0.40, 0.31, 0.28, 0.36, 0.39, 0.35]
    for step, r_imp in enumerate(implied_path):
        idx = 25 + step
        bars.append(
            ifsa.ImpliedFundingBar(
                event_ts_ms=base_ts + idx * hour_ms,
                arrival_ts_ms=base_ts + idx * hour_ms + 100,
                protocol="boros",
                market_id="BOROS-ETH-30D",
                instrument="BOROS_FUNDING_SWAP",
                implied_apr=r_imp,
                realized_funding_1h=0.11 / ifsa.HOURS_PER_YEAR,
                days_to_maturity=28.0 - step / 24.0,
                amm_half_spread_bp=0.0,
                amm_fee_bp=0.0,
                amm_impact_bp=0.0,
                perp_fee_bp=0.0,
                perp_slippage_bp=0.0,
                gas_usd=0.0,
            )
        )

    sim = ifsa.simulate_implied_funding_arb(bars, starting_capital_usd=200_000.0)
    decomp = sim["pnl_decomposition_usd"]
    assert sim["total_trades"] == 1  # Opened at bar 25, held unchanged with zero churn!
    assert math.isclose(decomp["swap_mtm_pnl_usd"], 0.0, abs_tol=0.02)
    assert math.isclose(decomp["net_pnl_usd"], decomp["fixed_carry_pnl_usd"], abs_tol=0.02)
    assert decomp["fixed_carry_pnl_usd"] > 0.0


# ---------------------------------------------------------------------------
# 7. Audit Regression Tests (Findings #14, #23, #24)
# ---------------------------------------------------------------------------
def _make_controlled_swap_bars(
    implied_path: list[float],
    *,
    warmup_bars: int = 25,
    fees_zero: bool = True,
) -> list[ifsa.ImpliedFundingBar]:
    base_ts = 1_735_689_600_000
    hour_ms = 3_600_000
    fee_kwargs = (
        dict(
            amm_half_spread_bp=0.0,
            amm_fee_bp=0.0,
            amm_impact_bp=0.0,
            perp_fee_bp=0.0,
            perp_slippage_bp=0.0,
            gas_usd=0.0,
        )
        if fees_zero
        else dict(
            amm_half_spread_bp=7.0,
            amm_fee_bp=5.0,
            amm_impact_bp=3.5,
            perp_fee_bp=4.5,
            perp_slippage_bp=2.0,
            gas_usd=3.0,
        )
    )
    bars: list[ifsa.ImpliedFundingBar] = [
        ifsa.ImpliedFundingBar(
            event_ts_ms=base_ts + i * hour_ms,
            arrival_ts_ms=base_ts + i * hour_ms + 100,
            protocol="boros",
            market_id="BOROS-ETH-30D",
            instrument="BOROS_FUNDING_SWAP",
            implied_apr=0.11,
            realized_funding_1h=0.11 / ifsa.HOURS_PER_YEAR,
            days_to_maturity=30.0 - i / 24.0,
            **fee_kwargs,
        )
        for i in range(warmup_bars)
    ]
    for step, r_imp in enumerate(implied_path):
        idx = warmup_bars + step
        bars.append(
            ifsa.ImpliedFundingBar(
                event_ts_ms=base_ts + idx * hour_ms,
                arrival_ts_ms=base_ts + idx * hour_ms + 100,
                protocol="boros",
                market_id="BOROS-ETH-30D",
                instrument="BOROS_FUNDING_SWAP",
                implied_apr=r_imp,
                realized_funding_1h=0.11 / ifsa.HOURS_PER_YEAR,
                days_to_maturity=28.0 - step / 24.0,
                **fee_kwargs,
            )
        )
    return bars


def test_finding14_unarrived_bar_does_not_settle_mtm_carry_or_position() -> None:
    """Finding #14: mutating an unarrived bar's implied APR leaves ending equity bit-for-bit identical."""
    implied_path = [0.35, 0.34, 0.33, 0.32, 0.31, 0.30, 0.31, 0.32, 0.33, 0.34]
    bars_a = _make_controlled_swap_bars(implied_path, fees_zero=False)
    unarr_idx = 29  # Holding Receive-Fixed swap opened at bar 25!

    # Mark bar 29 as unarrived (arrival_ts_ms > decision_ts_ms)
    orig = bars_a[unarr_idx]
    dec_series = [b.arrival_ts_ms for b in bars_a]
    bars_a[unarr_idx] = ifsa.ImpliedFundingBar(**{**orig.to_dict(), "arrival_ts_ms": orig.event_ts_ms + 10_000})
    dec_series[unarr_idx] = orig.event_ts_ms + 50

    bars_b = list(bars_a)
    bars_b[unarr_idx] = ifsa.ImpliedFundingBar(
        **{
            **bars_a[unarr_idx].to_dict(),
            "implied_apr": 0.95,
            "realized_funding_1h": 0.80 / ifsa.HOURS_PER_YEAR,
            "basis_shock_bp": 500.0,
            "spot_return": -0.25,
        }
    )
    bars_c = list(bars_a)
    bars_c[unarr_idx] = ifsa.ImpliedFundingBar(
        **{
            **bars_a[unarr_idx].to_dict(),
            "implied_apr": -0.45,
            "realized_funding_1h": -0.50 / ifsa.HOURS_PER_YEAR,
            "basis_shock_bp": -500.0,
            "spot_return": 0.25,
        }
    )

    sigs_a = ifsa.score_implied_funding_arb_causal(bars_a, decision_ts_series=dec_series)
    assert sigs_a[unarr_idx].action == "REJECT_UNARRIVED"

    sim_a = ifsa.simulate_implied_funding_arb(bars_a, decision_ts_series=dec_series, starting_capital_usd=200_000.0)
    sim_b = ifsa.simulate_implied_funding_arb(bars_b, decision_ts_series=dec_series, starting_capital_usd=200_000.0)
    sim_c = ifsa.simulate_implied_funding_arb(bars_c, decision_ts_series=dec_series, starting_capital_usd=200_000.0)

    assert sim_a["rejected_observations"] == 1
    assert sim_a["gross_returns"][unarr_idx] == 0.0
    assert sim_a["net_returns"][unarr_idx] == 0.0
    assert sim_a["executed_weights"][unarr_idx] > 0.0  # Held position untouched on rejected bar!
    assert sim_a["executed_weights"][unarr_idx] == sim_a["held_weights"][unarr_idx]
    assert sim_a["final_equity_usd"] == sim_b["final_equity_usd"] == sim_c["final_equity_usd"]
    assert sim_a["equity_curve"] == sim_b["equity_curve"] == sim_c["equity_curve"]
    assert sim_a["executed_weights"] == sim_b["executed_weights"] == sim_c["executed_weights"]
    assert sim_a["pnl_decomposition_usd"] == sim_b["pnl_decomposition_usd"] == sim_c["pnl_decomposition_usd"]


def test_finding23_duplicate_settlement_timestamps_rejected_and_not_double_counted() -> None:
    """Finding #23: repeated settlement timestamps MUST be rejected (<=) and NEVER double-update
    the forecaster or double-accrue carry."""
    clean_bars = _make_controlled_swap_bars([0.35, 0.34, 0.33, 0.32, 0.31, 0.30], fees_zero=True)

    # Inject TWO duplicate settlement events:
    # (1) During warmup with extreme funding spike to catch forecaster double-update
    # (2) While holding Receive-Fixed to catch double carry accrual
    dup_warmup = ifsa.ImpliedFundingBar(
        **{**clean_bars[20].to_dict(), "realized_funding_1h": 0.90 / ifsa.HOURS_PER_YEAR}
    )
    dup_hold = ifsa.ImpliedFundingBar(**clean_bars[28].to_dict())
    bars_with_dups = (
        clean_bars[:21] + [dup_warmup] + clean_bars[21:29] + [dup_hold] + clean_bars[29:]
    )

    sigs_clean = ifsa.score_implied_funding_arb_causal(clean_bars)
    sigs_dups = ifsa.score_implied_funding_arb_causal(bars_with_dups)

    assert sigs_dups[21].action == "REJECT_DUPLICATE_TS"
    assert sigs_dups[30].action == "REJECT_DUPLICATE_TS"
    # Forecaster on bar 25 (index 26 with warmup dup) MUST be identical to clean bar 25!
    assert sigs_dups[26].forecast_realized_apr == sigs_clean[25].forecast_realized_apr
    assert sigs_dups[26].uncertainty_apr == sigs_clean[25].uncertainty_apr

    sim_clean = ifsa.simulate_implied_funding_arb(clean_bars, starting_capital_usd=200_000.0)
    sim_dups = ifsa.simulate_implied_funding_arb(bars_with_dups, starting_capital_usd=200_000.0)

    assert sim_dups["rejected_observations"] == 2
    assert sim_dups["gross_returns"][30] == 0.0
    assert sim_dups["net_returns"][30] == 0.0
    assert sim_dups["pnl_decomposition_usd"]["fixed_carry_pnl_usd"] == sim_clean["pnl_decomposition_usd"]["fixed_carry_pnl_usd"]
    assert sim_dups["final_equity_usd"] == sim_clean["final_equity_usd"]
    assert sim_dups["total_trades"] == sim_clean["total_trades"]


def test_finding24_contract_principal_updated_strictly_from_signed_fill() -> None:
    """Finding #24: booked contract_notional updates strictly via prev_notional + signed_fill_notional,
    and held_w = contract_notional / equity (never silently rewritten to |held_w| * new_eq)."""
    # Bars 25..31: open Receive-Fixed at 0.35, then implied drops to 0.22 (growing equity via MTM + carry!)
    # Bar 32: incomplete telemetry halves protocol cap 0.20 -> 0.10 -> forces partial reduction with real fees!
    bars = _make_controlled_swap_bars(
        [0.35, 0.30, 0.26, 0.24, 0.22, 0.22, 0.22, 0.22],
        fees_zero=False,
    )
    bars[32] = ifsa.ImpliedFundingBar(
        **{
            **bars[32].to_dict(),
            "protocol_tvl_usd": None,
            "protocol_health_score": None,
        }
    )

    sim = ifsa.simulate_implied_funding_arb(bars, starting_capital_usd=200_000.0)
    notional_series = sim["contract_notional_series"]
    eq_series = sim["equity_curve"]
    exec_w = sim["executed_weights"]

    # 1. During HOLD bars 25..31, booked contract principal MUST stay strictly constant even as equity rises!
    n_open = notional_series[25]
    assert n_open > 35_000.0
    for idx in range(26, 32):
        assert notional_series[idx] == pytest.approx(n_open, abs=1e-6)
        assert exec_w[idx] == pytest.approx(notional_series[idx] / eq_series[idx], abs=1e-5)
    assert eq_series[31] > eq_series[25] + 100.0  # Equity genuinely grew before partial reduction

    # 2. On partial reduction bar 32 (cap drops 0.20 -> 0.10):
    #    - Signed fill = notional_series[32] - notional_series[31]
    #    - Traded USD charged execution fees MUST equal |signed_fill|
    #    - Contract principal MUST NOT be silently shrunk by post-trade fee deduction (`0.10 * eq_after`)!
    n_before = notional_series[31]
    n_after = notional_series[32]
    signed_fill = n_after - n_before
    assert signed_fill < -10_000.0
    assert n_after > 10_000.0

    # Verify exact post-trade weight identity held_w == contract_notional / equity
    assert exec_w[32] == pytest.approx(n_after / eq_series[32], abs=1e-5)

    # Verify fees on bar 32 match exact executed |signed_fill| (not a phantom resized principal)
    bar_32_cost_usd = sim["bar_cost_at_1x"][32] * eq_series[31]
    expected_rate_1x = (7.0 + 3.5 + 5.0 + 4.5 + 2.0) / ifsa.BP_PER_UNIT
    expected_cost_usd = abs(signed_fill) * expected_rate_1x + 3.0
    assert bar_32_cost_usd == pytest.approx(expected_cost_usd, abs=0.05)

    # Because execution cost reduced equity after the fill, n_after == 0.10 * provisional_eq
    # which is STRICTLY greater than 0.10 * post_cost_eq (proving no silent post-equity rewrite!)
    assert n_after > 0.10 * eq_series[32] + 1.0


def test_audit_h7_unrelated_market_bar_cannot_mark_open_contract() -> None:
    """Audit A Finding H7: bind open contract principal, entry APR, PV & settlement dedupe
    strictly to canonical contract identity `(venue, protocol, market_id, symbol, instrument, maturity)`.

    Changing bar 29 on the controlled swap fixture to an unrelated market at 80% implied APR
    MUST reject bar 29 (`rejected_observations >= 1`) and leave open contract PV, principal,
    and gross/net returns completely unaffected.
    """
    implied_path = [0.35, 0.34, 0.33, 0.32, 0.31, 0.30, 0.31, 0.32, 0.33, 0.34]
    base_bars = _make_controlled_swap_bars(implied_path, fees_zero=False)
    bad_idx = 29  # Holding ~$40,000 Receive-Fixed BOROS-ETH-30D contract opened at bar 25

    mismatch_variants = [
        # 1. Completely unrelated market / venue / instrument at 80% implied APR
        {
            "protocol": "pendle",
            "venue": "pendle",
            "market_id": "PENDLE-SOL-90D",
            "instrument": "PENDLE_PT_YT",
            "implied_apr": 0.80,
        },
        # 2. Same protocol/instrument but different market_id at 80% implied APR
        {
            "market_id": "BOROS-BTC-30D",
            "implied_apr": 0.80,
        },
        # 3. Same market_id but different explicit symbol at 80% implied APR
        {
            "symbol": "SOL",
            "implied_apr": 0.80,
        },
        # 4. Same protocol/market_id but different maturity / expiry at 80% implied APR
        {
            "days_to_maturity": 90.0,
            "implied_apr": 0.80,
        },
        # 5. Same protocol/market_id but explicit mismatched maturity_ts_ms at 80% implied APR
        {
            "maturity_ts_ms": base_bars[bad_idx].event_ts_ms + 60 * 86_400_000,
            "implied_apr": 0.80,
        },
    ]

    for overrides in mismatch_variants:
        mut_80 = list(base_bars)
        mut_80[bad_idx] = ifsa.ImpliedFundingBar(**{**base_bars[bad_idx].to_dict(), **overrides})

        # Adversarial twin with extreme 250% implied APR on the same foreign bar -> must be bit-for-bit identical!
        mut_250 = list(base_bars)
        mut_250[bad_idx] = ifsa.ImpliedFundingBar(
            **{**base_bars[bad_idx].to_dict(), **overrides, "implied_apr": 2.50}
        )

        sigs = ifsa.score_implied_funding_arb_causal(mut_80)
        assert sigs[bad_idx].action in ("REJECT_MARKET_MISMATCH", "REJECT_CONTRACT_MISMATCH")
        assert sigs[bad_idx].guard_triggered is True
        assert sigs[bad_idx].target_weight == 0.0

        sim_80 = ifsa.simulate_implied_funding_arb(mut_80, starting_capital_usd=200_000.0)
        sim_250 = ifsa.simulate_implied_funding_arb(mut_250, starting_capital_usd=200_000.0)

        assert sim_80["rejected_observations"] >= 1
        assert sim_80["contract_mismatch_rejections"] >= 1
        # Bar 29 MUST NOT mark open contract PV or charge bogus -0.730972% gross return!
        assert sim_80["gross_returns"][bad_idx] == 0.0
        assert sim_80["net_returns"][bad_idx] == 0.0
        assert sim_80["swap_pv_series"][bad_idx] == sim_80["swap_pv_series"][bad_idx - 1]
        assert sim_80["contract_notional_series"][bad_idx] == sim_80["contract_notional_series"][bad_idx - 1]
        assert sim_80["equity_curve"][bad_idx] == sim_80["equity_curve"][bad_idx - 1]
        # Mutating the rejected foreign bar's implied APR MUST leave the entire simulation bit-for-bit invariant!
        assert sim_80["gross_returns"] == sim_250["gross_returns"]
        assert sim_80["net_returns"] == sim_250["net_returns"]
        assert sim_80["swap_pv_series"] == sim_250["swap_pv_series"]
        assert sim_80["contract_notional_series"] == sim_250["contract_notional_series"]
        assert sim_80["final_equity_usd"] == sim_250["final_equity_usd"]
        json.dumps(sim_80, allow_nan=False)


def test_audit_a2_h7_explicit_maturity_ts_derives_dtm_and_rejects_conflicting_dtm() -> None:
    """Audit A2 Finding H7: When `maturity_ts_ms` is explicitly bound on the contract/bar:
      1. `days_to_maturity` MUST be derived strictly from `(maturity_ts_ms - event_ts_ms) / 86_400_000.0`;
      2. A bar keeping the same `maturity_ts_ms` while supplying a conflicting `days_to_maturity=90.0`
         (`|bar.days_to_maturity - derived_dtm| > 0.25` days) MUST be rejected (`rejected_observations >= 1`)
         with open contract PV, notional, gross/net returns, and equity completely untouched!"""
    base_ts = 1_735_689_600_000
    hour_ms = 3_600_000
    fixed_maturity_ts_ms = base_ts + 30 * 86_400_000
    implied_path = [0.35, 0.34, 0.33, 0.32, 0.31, 0.30, 0.31, 0.32, 0.33, 0.34]
    warmup_bars = 25

    bound_bars: list[ifsa.ImpliedFundingBar] = []
    for i in range(warmup_bars + len(implied_path)):
        ev_ts = base_ts + i * hour_ms
        derived_dtm = (fixed_maturity_ts_ms - ev_ts) / 86_400_000.0
        r_imp = 0.11 if i < warmup_bars else implied_path[i - warmup_bars]
        bound_bars.append(
            ifsa.ImpliedFundingBar(
                event_ts_ms=ev_ts,
                arrival_ts_ms=ev_ts + 100,
                protocol="boros",
                market_id="BOROS-ETH-30D",
                instrument="BOROS_FUNDING_SWAP",
                implied_apr=r_imp,
                realized_funding_1h=0.11 / ifsa.HOURS_PER_YEAR,
                days_to_maturity=derived_dtm,
                maturity_ts_ms=fixed_maturity_ts_ms,
                amm_half_spread_bp=7.0,
                amm_fee_bp=5.0,
                amm_impact_bp=3.5,
                perp_fee_bp=4.5,
                perp_slippage_bp=2.0,
                gas_usd=3.0,
            )
        )

    bad_idx = 29  # Holding open Receive-Fixed contract opened at bar 25
    # Keep maturity_ts_ms FIXED while spoofing days_to_maturity=90.0 -> MUST reject, PV untouched!
    spoofed_bars = list(bound_bars)
    spoofed_bars[bad_idx] = ifsa.ImpliedFundingBar(
        **{**bound_bars[bad_idx].to_dict(), "days_to_maturity": 90.0}
    )

    sigs_spoof = ifsa.score_implied_funding_arb_causal(spoofed_bars)
    assert sigs_spoof[bad_idx].action == "REJECT_CONTRACT_MISMATCH"
    assert sigs_spoof[bad_idx].guard_triggered is True
    assert sigs_spoof[bad_idx].target_weight == 0.0

    sim_spoof = ifsa.simulate_implied_funding_arb(spoofed_bars, starting_capital_usd=200_000.0)
    assert sim_spoof["rejected_observations"] == 1
    assert sim_spoof["contract_mismatch_rejections"] == 1
    assert sim_spoof["gross_returns"][bad_idx] == 0.0
    assert sim_spoof["net_returns"][bad_idx] == 0.0
    assert sim_spoof["swap_pv_series"][bad_idx] == sim_spoof["swap_pv_series"][bad_idx - 1]
    assert sim_spoof["contract_notional_series"][bad_idx] == sim_spoof["contract_notional_series"][bad_idx - 1]
    assert sim_spoof["equity_curve"][bad_idx] == sim_spoof["equity_curve"][bad_idx - 1]
    json.dumps(sim_spoof, allow_nan=False)

    # Small within-tolerance drift (+0.10d <= 0.25d): accepted, AND pricing/PV MUST derive dtm
    # strictly from (maturity_ts_ms - event_ts_ms) / 86_400_000.0 (bit-for-bit identical to clean)!
    drifted_bars = list(bound_bars)
    drifted_bars[bad_idx] = ifsa.ImpliedFundingBar(
        **{**bound_bars[bad_idx].to_dict(), "days_to_maturity": bound_bars[bad_idx].days_to_maturity + 0.10}
    )
    sim_clean = ifsa.simulate_implied_funding_arb(bound_bars, starting_capital_usd=200_000.0)
    sim_drift = ifsa.simulate_implied_funding_arb(drifted_bars, starting_capital_usd=200_000.0)
    sigs_clean = ifsa.score_implied_funding_arb_causal(bound_bars)
    sigs_drift = ifsa.score_implied_funding_arb_causal(drifted_bars)
    assert sigs_drift[bad_idx].days_to_maturity == sigs_clean[bad_idx].days_to_maturity
    assert sim_drift["swap_pv_series"][bad_idx] == sim_clean["swap_pv_series"][bad_idx]
    assert sim_drift["final_equity_usd"] == sim_clean["final_equity_usd"]


def test_audit_a3_h7_bound_expiry_retained_while_flat_and_cutoff_applied_at_decision_time() -> None:
    """Audit A3 H7:
      1. Bound expiry observation timestamped 100ms BEFORE 24h cutoff and delivered 100ms AFTER
         MUST be blocked by MATURITY_CLIFF_EXIT at decision time (zero principal opened).
      2. While flat, omitting a previously bound expiry and supplying a maturity 30s longer
         MUST STILL enforce the retained bound expiry and block opening inside 24h."""
    hour_ms = 3_600_000
    day_ms = 86_400_000
    fixed_maturity = 1_738_000_000_000
    warmup = 25
    # Start warmup ~50 hours before maturity (flat during warmup), binding fixed_maturity on every bar
    start_ts = fixed_maturity - (day_ms + (warmup + 1) * hour_ms)

    def _make_bar(ev_ts: int, arr_ts: int, r_imp: float, dtm: float, mat_ts: int | None) -> ifsa.ImpliedFundingBar:
        return ifsa.ImpliedFundingBar(
            event_ts_ms=ev_ts,
            arrival_ts_ms=arr_ts,
            protocol="boros",
            market_id="BOROS-ETH-CLIFF",
            instrument="BOROS_FUNDING_SWAP",
            implied_apr=r_imp,
            realized_funding_1h=0.10 / ifsa.HOURS_PER_YEAR,
            days_to_maturity=dtm,
            maturity_ts_ms=mat_ts,
            amm_half_spread_bp=7.0,
            amm_fee_bp=5.0,
            amm_impact_bp=3.5,
            perp_fee_bp=4.5,
            perp_slippage_bp=2.0,
            gas_usd=3.0,
        )

    base_bars: list[ifsa.ImpliedFundingBar] = []
    for i in range(warmup):
        ev = start_ts + i * hour_ms
        dtm = (fixed_maturity - ev) / float(day_ms)
        base_bars.append(_make_bar(ev, ev + 50, 0.10, dtm, fixed_maturity))

    # Case 1: event_ts is 100ms BEFORE 24h cutoff, arrival_ts (decision_ts) is 100ms AFTER 24h cutoff!
    ev_cutoff = fixed_maturity - day_ms - 100
    arr_cutoff = fixed_maturity - day_ms + 100
    bars_case1 = list(base_bars) + [
        _make_bar(ev_cutoff, arr_cutoff, 0.45, (fixed_maturity - ev_cutoff) / float(day_ms), fixed_maturity)
    ]
    sigs_1 = ifsa.score_implied_funding_arb_causal(bars_case1)
    assert sigs_1[-1].action == "MATURITY_CLIFF_EXIT"
    assert sigs_1[-1].maturity_cliff_blocked is True
    assert sigs_1[-1].target_weight == 0.0
    sim_1 = ifsa.simulate_implied_funding_arb(bars_case1, starting_capital_usd=200_000.0)
    assert sim_1["contract_notional_series"][-1] == 0.0

    # Case 2: While flat, omit maturity_ts_ms=None and spoof days_to_maturity 30 seconds longer (>24h)!
    ev_inside = fixed_maturity - day_ms + 1_000
    arr_inside = ev_inside + 100
    spoofed_dtm = (day_ms + 30_000) / float(day_ms)  # 24h + 30s
    bars_case2 = list(base_bars) + [_make_bar(ev_inside, arr_inside, 0.45, spoofed_dtm, None)]
    sigs_2 = ifsa.score_implied_funding_arb_causal(bars_case2)
    assert sigs_2[-1].action == "MATURITY_CLIFF_EXIT"
    assert sigs_2[-1].maturity_cliff_blocked is True
    assert sigs_2[-1].target_weight == 0.0
    sim_2 = ifsa.simulate_implied_funding_arb(bars_case2, starting_capital_usd=200_000.0)
    assert sim_2["contract_notional_series"][-1] == 0.0

    # Case 3 (Audit A4 H7): At exact bound expiry, omitting maturity_ts_ms=None with days_to_maturity=30
    # and implied_apr=0.80 MUST NOT establish an implicit roll -> REJECT_CONTRACT_MISMATCH, $0 opened!
    bars_case3 = list(bars_case1) + [_make_bar(fixed_maturity, fixed_maturity + 100, 0.80, 30.0, None)]
    sigs_3 = ifsa.score_implied_funding_arb_causal(bars_case3)
    assert sigs_3[-1].action == "REJECT_CONTRACT_MISMATCH"
    assert sigs_3[-1].target_weight == 0.0
    sim_3 = ifsa.simulate_implied_funding_arb(bars_case3, starting_capital_usd=200_000.0)
    assert sim_3["contract_notional_series"][-1] == 0.0

    # Case 4 (Audit A5 H7): Numbered market ID roll (`-C1` -> `-C2`) at bound expiry with omitted
    # maturity_ts_ms=None MUST reject (requires explicit later maturity_ts_ms > bound_expiry)!
    c1_bars = [
        ifsa.ImpliedFundingBar(**{**b.to_dict(), "market_id": "BOROS-ETH-A5-C1"})
        for b in bars_case1
    ]
    c2_omitted = ifsa.ImpliedFundingBar(
        **{
            **_make_bar(fixed_maturity, fixed_maturity + 100, 0.80, 30.0, None).to_dict(),
            "market_id": "BOROS-ETH-A5-C2",
        }
    )
    sigs_4 = ifsa.score_implied_funding_arb_causal(c1_bars + [c2_omitted])
    assert sigs_4[-1].action == "REJECT_CONTRACT_MISMATCH"
    assert sigs_4[-1].target_weight == 0.0
    sim_4 = ifsa.simulate_implied_funding_arb(c1_bars + [c2_omitted], starting_capital_usd=200_000.0)
    assert sim_4["contract_notional_series"][-1] == 0.0

    # Explicit later maturity on `-C2` at bound expiry IS a legitimate roll!
    c2_explicit = ifsa.ImpliedFundingBar(
        **{
            **_make_bar(fixed_maturity, fixed_maturity + 100, 0.80, 30.0, fixed_maturity + 30 * day_ms).to_dict(),
            "market_id": "BOROS-ETH-A5-C2",
        }
    )
    sigs_4_ok = ifsa.score_implied_funding_arb_causal(c1_bars + [c2_explicit])
    assert not sigs_4_ok[-1].action.startswith("REJECT_")

    # Shorter explicit later roll (36 hours > 24h cliff) also rolls cleanly when expiry is explicitly bound!
    c2_short = ifsa.ImpliedFundingBar(
        **{
            **_make_bar(fixed_maturity, fixed_maturity + 100, 0.80, 1.5, fixed_maturity + 36 * hour_ms).to_dict(),
            "market_id": "BOROS-ETH-A5-C2",
        }
    )
    sigs_4_short = ifsa.score_implied_funding_arb_causal(c1_bars + [c2_short])
    assert not sigs_4_short[-1].action.startswith("REJECT_")
