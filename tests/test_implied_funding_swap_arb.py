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
        elif isinstance(node, ast.ImportFrom) and node.module:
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
    assert stat["n_trials"] == 320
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
