"""Comprehensive offline unit, causal-invariance, human-gate, and Decimal conservation
tests for APEX Wave 15 System Engine #2 (`apex/fund/auto_graduation_pipeline.py`).
"""
from __future__ import annotations

from decimal import Decimal
import json
import math
import random
from typing import List

import pytest

from apex.fund import auto_graduation_pipeline as agp
from apex.fund.auto_graduation_pipeline import (
    DEFAULT_AS_OF_UTC,
    DEFAULT_OFFLINE_CERT_VERSION,
    DEFAULT_SIM_ARRIVAL_TS_MS,
    DEFAULT_SIM_DECISION_TS_MS,
    DEFAULT_SIM_EVENT_TS_MS,
    DEFAULT_SIM_EXPIRES_AT_UTC,
    EXECUTION_MODE,
    LIVE_ORDER_CAPABLE,
    PAPER_SHADOW_ONLY,
    GraduationDecision,
    GraduationStage,
    OwnerApproval,
    StrategyGraduationRecord,
    assert_paper_shadow_only,
    build_graduation_pipeline_summary,
    build_representative_fleet,
    compute_staged_ramp_cap_usd,
    evaluate_decay_sentinel_causal,
    evaluate_strategy_graduation,
    run_graduation_board,
    verify_decay_sentinel_no_lookahead,
)


_UNSET = object()


def _valid_clock_kwargs() -> dict:
    return {
        "data_age_hours": 0.25,
        "clock_skew_s": 0.0,
        "event_ts_ms": DEFAULT_SIM_EVENT_TS_MS,
        "arrival_ts_ms": DEFAULT_SIM_ARRIVAL_TS_MS,
        "decision_ts_ms": DEFAULT_SIM_DECISION_TS_MS,
    }


def _valid_owner_approval(
    strategy_id: str,
    approved_cap_usd: Decimal = Decimal("25000.00"),
    *,
    venue: str = "hyperliquid",
    account: str = "hl_pilot_main",
    evidence_version: str = "EV_TEST_2026_11_22",
    expires_at_utc: str = DEFAULT_SIM_EXPIRES_AT_UTC,
    signoff_ref: str = "SIGNOFF_VERIFIED_01",
    verified: bool = True,
) -> OwnerApproval:
    return OwnerApproval(
        strategy_id=strategy_id,
        venue=venue,
        account=account,
        approved_cap_usd=approved_cap_usd,
        evidence_version=evidence_version,
        expires_at_utc=expires_at_utc,
        signoff_ref=signoff_ref,
        verified=verified,
    )


def _make_healthy_returns(n: int = 80, seed: int = 7, mean: float = 0.0009, vol: float = 0.0045) -> List[float]:
    rng = random.Random(seed)
    return [round(mean + (rng.random() + rng.random() - 1.0) * math.sqrt(6.0) * vol, 6) for _ in range(n)]


def _perfect_record(
    *,
    strategy_id: str = "perfect_engine",
    current_stage: GraduationStage = GraduationStage.TESTNET_VERIFIED,
    venue: str = "hyperliquid",
    account: str = "hl_pilot_main",
    owner_signed_approval: bool = False,
    owner_approved_cap_usd: Decimal = Decimal("0.00"),
    owner_signoff_ref: str = "",
    owner_approval: object = _UNSET,
    fee_schedule_verified: bool = True,
    forward_days: int = 60,
    testnet_days: int = 21,
    reconciliation_breaks: int = 0,
    daily_returns: tuple = (),
    dsr: object = 0.97,
    certification_passed: bool = True,
    certification_version: str = DEFAULT_OFFLINE_CERT_VERSION,
    evidence_version: str = "EV_TEST_2026_11_22",
    include_clocks: bool = True,
) -> StrategyGraduationRecord:
    resolved_approval: OwnerApproval | None
    resolved_ref = owner_signoff_ref
    if owner_approval is _UNSET:
        if owner_signed_approval is True:
            resolved_ref = owner_signoff_ref or f"SIGNOFF_{strategy_id}"
            resolved_approval = _valid_owner_approval(
                strategy_id,
                approved_cap_usd=owner_approved_cap_usd,
                venue=venue,
                account=account,
                evidence_version=evidence_version,
                signoff_ref=resolved_ref,
            )
        else:
            resolved_approval = None
    else:
        resolved_approval = owner_approval  # type: ignore[assignment]

    clocks = _valid_clock_kwargs() if include_clocks else {}
    return StrategyGraduationRecord(
        strategy_id=strategy_id,
        display_name=f"Perfect {strategy_id}",
        pillar="core_carry_mean_rev",
        venue=venue,
        account=account,
        source_module="apex/fund/hl_shadow.py",
        current_stage=current_stage,
        lookahead_shuffling_passed=True,
        cost_2x_net_sharpe=1.65,
        pbo=0.12,
        crises_survived=7,
        security_audit_passed=True,
        dsr=dsr,  # type: ignore[arg-type]
        certification_passed=certification_passed,
        certification_version=certification_version,
        evidence_version=evidence_version,
        expected_sharpe=1.50,
        fee_model_explicit=True,
        paper_runner_attached=True,
        forward_days=forward_days,
        forward_trades=120,
        live_vs_backtest_slippage_ratio=1.15,
        forward_sharpe=1.45,
        max_dd_pct=0.035,
        dd_limit=0.10,
        testnet_days=testnet_days,
        reconciliation_breaks=reconciliation_breaks,
        fee_schedule_verified=fee_schedule_verified,
        owner_signed_approval=owner_signed_approval,
        owner_approved_cap_usd=owner_approved_cap_usd,
        owner_signoff_ref=resolved_ref,
        owner_approval=resolved_approval,
        daily_returns=daily_returns,
        realized_slippage_bps=2.2,
        modeled_slippage_bps=2.0,
        target_weight=0.20,
        **clocks,
    )


# ---------------------------------------------------------------------------
# 1. Constitutional Safety & PermissionError on live=True
# ---------------------------------------------------------------------------
def test_constitutional_constants_and_live_true_raises_permission_error() -> None:
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert agp.live_order_capable is False

    assert_paper_shadow_only(live=False)
    with pytest.raises(PermissionError):
        assert_paper_shadow_only(live=True)
    with pytest.raises(PermissionError):
        assert_paper_shadow_only(live=1)  # type: ignore[arg-type]

    rec = _perfect_record(current_stage=GraduationStage.RESEARCH)
    with pytest.raises(PermissionError):
        evaluate_strategy_graduation(rec, live=True)

    with pytest.raises(PermissionError):
        evaluate_decay_sentinel_causal([0.001, 0.002], 1.2, 2.0, 2.0, live=True)

    with pytest.raises(PermissionError):
        verify_decay_sentinel_no_lookahead(_make_healthy_returns(20), 1.2, 2.0, 2.0, live=True)

    with pytest.raises(PermissionError):
        run_graduation_board([rec], total_capital_usd=Decimal("200000.00"), live=True)

    with pytest.raises(PermissionError):
        build_graduation_pipeline_summary(total_capital_usd=200_000.0, live=True)


# ---------------------------------------------------------------------------
# 2. Mandatory Lookahead Shuffling Proof (bit-for-bit prefix invariance)
# ---------------------------------------------------------------------------
def test_decay_sentinel_bit_for_bit_lookahead_prefix_invariance() -> None:
    returns = _make_healthy_returns(90, seed=123, mean=0.0008, vol=0.005)
    proof = verify_decay_sentinel_no_lookahead(
        returns,
        expected_sharpe=1.4,
        realized_slippage_bps=2.1,
        modeled_slippage_bps=2.0,
        cutoffs=(10, 30, 55, 75),
        seed=99,
    )
    assert proof["passed"] is True
    assert len(proof["checks"]) == 4
    for chk in proof["checks"]:
        assert chk["passed"] is True
        assert chk["truncation_invariant"] is True
        assert chk["future_perturbation_invariant"] is True
        assert chk["future_nan_prefix_invariant"] is True
        assert chk["prefix_sha256_16"] == chk["mutated_prefix_sha256_16"]

    # Direct bit-for-bit equality check on every causal output series up to cutoff t
    cutoff = 40
    base_res = evaluate_decay_sentinel_causal(returns, 1.4, 2.1, 2.0, **_valid_clock_kwargs())
    wild_future = returns[: cutoff + 1] + [(-0.09 if i % 2 == 0 else 0.14) for i in range(len(returns) - cutoff - 1)]
    mut_res = evaluate_decay_sentinel_causal(wild_future, 1.4, 2.1, 2.0, **_valid_clock_kwargs())

    assert base_res.cusum_series[: cutoff + 1] == mut_res.cusum_series[: cutoff + 1]
    assert base_res.z_score_series[: cutoff + 1] == mut_res.z_score_series[: cutoff + 1]
    assert base_res.drawdown_series[: cutoff + 1] == mut_res.drawdown_series[: cutoff + 1]
    assert base_res.rolling_sharpe_series[: cutoff + 1] == mut_res.rolling_sharpe_series[: cutoff + 1]
    assert base_res.quarantined_series[: cutoff + 1] == mut_res.quarantined_series[: cutoff + 1]
    assert base_res.weight_multiplier_series[: cutoff + 1] == mut_res.weight_multiplier_series[: cutoff + 1]
    # And the wild future crash MUST diverge after cutoff
    assert mut_res.quarantine_triggered is True
    assert base_res.quarantine_triggered is False


# ---------------------------------------------------------------------------
# 3. Hard Human-Gated Wall & Non-Bypassable Stage Transitions
# ---------------------------------------------------------------------------
def test_hard_human_gate_blocks_testnet_and_staged_without_owner_signoff() -> None:
    # Perfect TESTNET_VERIFIED engine with owner_signed_approval=False CANNOT enter LIVE_ALLOCATED
    testnet_rec = _perfect_record(
        strategy_id="perfect_testnet_unapproved",
        current_stage=GraduationStage.TESTNET_VERIFIED,
        owner_signed_approval=False,
        owner_approved_cap_usd=Decimal("0.00"),
        forward_days=120,
        testnet_days=30,
        daily_returns=tuple(_make_healthy_returns(40, seed=11)),
    )
    ev1 = evaluate_strategy_graduation(testnet_rec)
    assert ev1.current_stage == GraduationStage.TESTNET_VERIFIED
    assert ev1.next_stage == GraduationStage.STAGED_MAINNET_CANDIDATE
    assert ev1.next_stage != GraduationStage.LIVE_ALLOCATED
    assert ev1.decision == GraduationDecision.AWAITING_OWNER_SIGNOFF
    assert ev1.live_capital_usd == Decimal("0.00")
    assert ev1.recommended_usd_cap == Decimal("0.00")
    assert ev1.recommended_weight_cap == 0.0
    assert "owner_signed_approval_required" in ev1.blocking_gates
    assert ev1.eligible_staged_ramp_cap_usd == Decimal("50000.00")  # 120d = 17 weeks -> $50k tier

    # Even once in STAGED_MAINNET_CANDIDATE, owner_signed_approval=False stays blocked at $0.00
    staged_rec = _perfect_record(
        strategy_id="perfect_staged_unapproved",
        current_stage=GraduationStage.STAGED_MAINNET_CANDIDATE,
        owner_signed_approval=False,
        owner_approved_cap_usd=Decimal("50000.00"),
        forward_days=120,
    )
    ev2 = evaluate_strategy_graduation(staged_rec)
    assert ev2.next_stage == GraduationStage.STAGED_MAINNET_CANDIDATE
    assert ev2.decision == GraduationDecision.AWAITING_OWNER_SIGNOFF
    assert ev2.live_capital_usd == Decimal("0.00")
    assert ev2.recommended_usd_cap == Decimal("0.00")
    assert "owner_signed_approval_required" in ev2.blocking_gates

    # Truthy non-bool owner_signed_approval (e.g. 1 or "yes") MUST also be rejected
    spoof_rec = _perfect_record(
        strategy_id="spoof_bool",
        current_stage=GraduationStage.STAGED_MAINNET_CANDIDATE,
        owner_signed_approval=1,  # type: ignore[arg-type]
        owner_approved_cap_usd=Decimal("10000.00"),
        forward_days=60,
    )
    ev_spoof = evaluate_strategy_graduation(spoof_rec)
    assert ev_spoof.next_stage == GraduationStage.STAGED_MAINNET_CANDIDATE
    assert ev_spoof.decision == GraduationDecision.AWAITING_OWNER_SIGNOFF
    assert ev_spoof.live_capital_usd == Decimal("0.00")

    # Owner approval with $0 cap is still blocked
    zero_cap_rec = _perfect_record(
        strategy_id="zero_cap_approved",
        current_stage=GraduationStage.STAGED_MAINNET_CANDIDATE,
        owner_signed_approval=True,
        owner_approved_cap_usd=Decimal("0.00"),
        forward_days=60,
    )
    ev_zero = evaluate_strategy_graduation(zero_cap_rec)
    assert ev_zero.next_stage == GraduationStage.STAGED_MAINNET_CANDIDATE
    assert ev_zero.decision == GraduationDecision.AWAITING_OWNER_SIGNOFF
    assert ev_zero.live_capital_usd == Decimal("0.00")
    assert "owner_approved_cap_usd_must_be_positive" in ev_zero.blocking_gates

    # Even if a record claims LIVE_ALLOCATED with revoked owner approval -> stripped to $0.00
    revoked_rec = _perfect_record(
        strategy_id="revoked_live",
        current_stage=GraduationStage.LIVE_ALLOCATED,
        owner_signed_approval=False,
        owner_approved_cap_usd=Decimal("25000.00"),
        forward_days=90,
    )
    ev_rev = evaluate_strategy_graduation(revoked_rec)
    assert ev_rev.next_stage == GraduationStage.STAGED_MAINNET_CANDIDATE
    assert ev_rev.decision == GraduationDecision.AWAITING_OWNER_SIGNOFF
    assert ev_rev.live_capital_usd == Decimal("0.00")
    assert ev_rev.recommended_usd_cap == Decimal("0.00")


def test_unverified_fee_schedule_blocks_staged_mainnet_and_live() -> None:
    rec_testnet = _perfect_record(
        strategy_id="deribit_unverified_fees",
        current_stage=GraduationStage.TESTNET_VERIFIED,
        fee_schedule_verified=False,
        forward_days=45,
        testnet_days=20,
        owner_signed_approval=True,
        owner_approved_cap_usd=Decimal("5000.00"),
    )
    ev = evaluate_strategy_graduation(rec_testnet)
    assert ev.next_stage == GraduationStage.TESTNET_VERIFIED
    assert ev.decision == GraduationDecision.HOLD
    assert "fee_schedule_unverified" in ev.blocking_gates
    assert ev.live_capital_usd == Decimal("0.00")

    # Even in STAGED_MAINNET_CANDIDATE with owner sign-off, unverified fees MUST block LIVE_ALLOCATED
    rec_staged = _perfect_record(
        strategy_id="deribit_staged_unverified",
        current_stage=GraduationStage.STAGED_MAINNET_CANDIDATE,
        fee_schedule_verified=False,
        forward_days=60,
        testnet_days=20,
        owner_signed_approval=True,
        owner_approved_cap_usd=Decimal("25000.00"),
    )
    ev_staged = evaluate_strategy_graduation(rec_staged)
    assert ev_staged.next_stage == GraduationStage.STAGED_MAINNET_CANDIDATE
    assert ev_staged.decision == GraduationDecision.HOLD
    assert "fee_schedule_unverified" in ev_staged.blocking_gates
    assert ev_staged.live_capital_usd == Decimal("0.00")


def test_all_stage_promotion_gates_and_staged_ramp_clamping() -> None:
    # 1. RESEARCH -> OFFLINE_CERTIFIED (fail then pass)
    bad_research = StrategyGraduationRecord(
        strategy_id="res_fail",
        current_stage=GraduationStage.RESEARCH,
        lookahead_shuffling_passed=False,
        cost_2x_net_sharpe=0.49,
        pbo=0.50,
        crises_survived=6,
        security_audit_passed=False,
    )
    ev_bad = evaluate_strategy_graduation(bad_research)
    assert ev_bad.next_stage == GraduationStage.RESEARCH
    assert ev_bad.decision == GraduationDecision.HOLD
    assert set(ev_bad.blocking_gates) == {
        "lookahead_shuffling_not_passed",
        "cost_2x_net_sharpe_lt_0_50",
        "pbo_ge_0_50_or_invalid",
        "crises_survived_ne_7",
        "security_audit_not_passed",
        "dsr_missing",
        "certification_not_passed",
        "certification_version_missing",
    }

    good_research = StrategyGraduationRecord(
        strategy_id="res_pass",
        current_stage=GraduationStage.RESEARCH,
        lookahead_shuffling_passed=True,
        cost_2x_net_sharpe=0.50,
        pbo=0.49,
        crises_survived=7,
        security_audit_passed=True,
        dsr=0.92,
        certification_passed=True,
        certification_version=DEFAULT_OFFLINE_CERT_VERSION,
    )
    ev_res = evaluate_strategy_graduation(good_research)
    assert ev_res.next_stage == GraduationStage.OFFLINE_CERTIFIED
    assert ev_res.decision == GraduationDecision.PROMOTE
    assert ev_res.live_capital_usd == Decimal("0.00")

    # 2. OFFLINE_CERTIFIED -> PAPER_MARATHON
    ev_off_hold = evaluate_strategy_graduation(
        StrategyGraduationRecord(
            strategy_id="off_hold",
            current_stage=GraduationStage.OFFLINE_CERTIFIED,
            fee_model_explicit=True,
            paper_runner_attached=False,
        )
    )
    assert ev_off_hold.next_stage == GraduationStage.OFFLINE_CERTIFIED
    assert ev_off_hold.decision == GraduationDecision.HOLD
    assert "paper_runner_not_attached" in ev_off_hold.blocking_gates

    ev_off_pass = evaluate_strategy_graduation(
        StrategyGraduationRecord(
            strategy_id="off_pass",
            current_stage=GraduationStage.OFFLINE_CERTIFIED,
            fee_model_explicit=True,
            paper_runner_attached=True,
        )
    )
    assert ev_off_pass.next_stage == GraduationStage.PAPER_MARATHON
    assert ev_off_pass.decision == GraduationDecision.PROMOTE

    # 3. PAPER_MARATHON -> TESTNET_VERIFIED
    ev_pap_hold = evaluate_strategy_graduation(
        StrategyGraduationRecord(
            strategy_id="pap_hold",
            current_stage=GraduationStage.PAPER_MARATHON,
            forward_days=13,
            forward_trades=19,
            live_vs_backtest_slippage_ratio=2.1,
            forward_sharpe=0.49,
            max_dd_pct=0.05,
            dd_limit=0.10,
            **_valid_clock_kwargs(),
        )
    )
    assert ev_pap_hold.next_stage == GraduationStage.PAPER_MARATHON
    assert ev_pap_hold.decision == GraduationDecision.HOLD
    assert {
        "forward_days_lt_14",
        "forward_trades_lt_20",
        "slippage_ratio_gt_2_0x",
        "forward_sharpe_lt_0_50",
    }.issubset(set(ev_pap_hold.blocking_gates))

    ev_pap_pass = evaluate_strategy_graduation(
        StrategyGraduationRecord(
            strategy_id="pap_pass",
            current_stage=GraduationStage.PAPER_MARATHON,
            forward_days=14,
            forward_trades=20,
            live_vs_backtest_slippage_ratio=2.0,
            forward_sharpe=0.50,
            max_dd_pct=0.10,
            dd_limit=0.10,
            **_valid_clock_kwargs(),
        )
    )
    assert ev_pap_pass.next_stage == GraduationStage.TESTNET_VERIFIED
    assert ev_pap_pass.decision == GraduationDecision.PROMOTE

    # 4. Staged ramp ladder exact boundaries ($0 -> $5k -> $25k -> $50k -> $205k)
    assert compute_staged_ramp_cap_usd(0) == Decimal("0.00")
    assert compute_staged_ramp_cap_usd(27) == Decimal("0.00")
    assert compute_staged_ramp_cap_usd(28) == Decimal("5000.00")
    assert compute_staged_ramp_cap_usd(55) == Decimal("5000.00")
    assert compute_staged_ramp_cap_usd(56) == Decimal("25000.00")
    assert compute_staged_ramp_cap_usd(111) == Decimal("25000.00")
    assert compute_staged_ramp_cap_usd(112) == Decimal("50000.00")
    assert compute_staged_ramp_cap_usd(181) == Decimal("50000.00")
    assert compute_staged_ramp_cap_usd(182) == Decimal("205000.00")
    assert compute_staged_ramp_cap_usd(365) == Decimal("205000.00")

    # Clamping: owner approves $100k, but 35 forward days (5 weeks) clamps to $5,000.00
    ev_clamp_ramp = evaluate_strategy_graduation(
        _perfect_record(
            strategy_id="clamped_by_weeks",
            current_stage=GraduationStage.STAGED_MAINNET_CANDIDATE,
            forward_days=35,
            owner_signed_approval=True,
            owner_approved_cap_usd=Decimal("100000.00"),
        ),
        as_of_utc=DEFAULT_AS_OF_UTC,
    )
    assert ev_clamp_ramp.next_stage == GraduationStage.LIVE_ALLOCATED
    assert ev_clamp_ramp.decision == GraduationDecision.PROMOTE
    assert ev_clamp_ramp.recommended_usd_cap == Decimal("5000.00")
    assert ev_clamp_ramp.live_capital_usd == Decimal("5000.00")

    # Clamping: 200 forward days ($205k tier), but owner approves $12,345.675 -> ROUND_HALF_UP $12,345.68
    ev_clamp_owner = evaluate_strategy_graduation(
        _perfect_record(
            strategy_id="clamped_by_owner",
            current_stage=GraduationStage.STAGED_MAINNET_CANDIDATE,
            forward_days=200,
            owner_signed_approval=True,
            owner_approved_cap_usd=Decimal("12345.675"),
        ),
        as_of_utc=DEFAULT_AS_OF_UTC,
    )
    assert ev_clamp_owner.next_stage == GraduationStage.LIVE_ALLOCATED
    assert ev_clamp_owner.recommended_usd_cap == Decimal("12345.68")
    assert ev_clamp_owner.live_capital_usd == Decimal("12345.68")


# ---------------------------------------------------------------------------
# 4. Real-Time Live-Decay Quarantine Sentinel (CUSUM, DD, Slippage Drift)
# ---------------------------------------------------------------------------
def test_cusum_regime_breakdown_immediately_triggers_decay_quarantine() -> None:
    # 40 healthy days followed by a sharp regime breakdown (daily -0.5% to -0.6% losses,
    # staying BELOW the 10% drawdown stop initially so CUSUM catches decay BEFORE NAV bleeds!)
    healthy = _make_healthy_returns(40, seed=42, mean=0.0008, vol=0.0040)
    breakdown = [-0.0055] * 14  # cumulative loss ~ -7.4% < 10% DD limit, yet ~ -1.3 sigma/day
    series = healthy + breakdown

    res = evaluate_decay_sentinel_causal(
        series,
        expected_sharpe=1.50,
        realized_slippage_bps=2.1,
        modeled_slippage_bps=2.0,
        dd_limit=0.10,
        **_valid_clock_kwargs(),
    )
    assert res.quarantine_triggered is True
    assert res.cusum_breached is True
    assert res.drawdown_breached is False  # Caught by CUSUM BEFORE 10% DD stop!
    assert "cusum_sharpe_decay_breach" in res.trigger_reasons
    assert res.status == GraduationStage.DECAY_QUARANTINED.value
    assert res.recommended_weight == 0.0
    assert res.recommended_weight_multiplier == 0.0
    assert res.recommended_cap_usd == Decimal("0.00")
    assert res.first_quarantine_bar is not None and res.first_quarantine_bar >= 40

    # Evaluating a LIVE_ALLOCATED strategy with this breakdown immediately demotes & zeroes weight/cap
    live_rec = _perfect_record(
        strategy_id="live_cusum_decay",
        current_stage=GraduationStage.LIVE_ALLOCATED,
        owner_signed_approval=True,
        owner_approved_cap_usd=Decimal("25000.00"),
        forward_days=90,
        daily_returns=tuple(series),
    )
    ev = evaluate_strategy_graduation(live_rec)
    assert ev.next_stage == GraduationStage.DECAY_QUARANTINED
    assert ev.decision == GraduationDecision.DEMOTE_QUARANTINE
    assert ev.recommended_weight_cap == 0.0
    assert ev.recommended_usd_cap == Decimal("0.00")
    assert ev.live_capital_usd == Decimal("0.00")
    assert "cusum_sharpe_decay_breach" in ev.blocking_gates


def test_slippage_drift_and_drawdown_breach_trigger_quarantine() -> None:
    # Slippage drift > 2.5x modeled (5.2 vs 2.0 = 2.6x)
    res_slip = evaluate_decay_sentinel_causal(
        _make_healthy_returns(20, seed=5),
        expected_sharpe=1.2,
        realized_slippage_bps=5.2,
        modeled_slippage_bps=2.0,
        **_valid_clock_kwargs(),
    )
    assert res_slip.quarantine_triggered is True
    assert res_slip.slippage_breached is True
    assert "slippage_drift_gt_2_5x" in res_slip.trigger_reasons
    assert res_slip.recommended_weight == 0.0
    assert res_slip.recommended_cap_usd == Decimal("0.00")

    # Single-day 12% drawdown breach (> 10% dd_limit)
    res_dd = evaluate_decay_sentinel_causal(
        [0.001, 0.002, -0.12],
        expected_sharpe=1.2,
        realized_slippage_bps=2.0,
        modeled_slippage_bps=2.0,
        dd_limit=0.10,
        **_valid_clock_kwargs(),
    )
    assert res_dd.quarantine_triggered is True
    assert res_dd.drawdown_breached is True
    assert "drawdown_limit_breach" in res_dd.trigger_reasons
    assert res_dd.recommended_weight == 0.0


# ---------------------------------------------------------------------------
# 5. NaN / Inf / Stale / Clock-Skew / Arrival-Latency Fail-Closed Checks
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")])
def test_nan_inf_telemetry_fails_closed_with_strict_rfc8259_json(bad_val: float) -> None:
    # 1. NaN/Inf inside daily_returns
    res = evaluate_decay_sentinel_causal(
        [0.001, 0.002, bad_val, 0.001],
        expected_sharpe=1.3,
        realized_slippage_bps=2.0,
        modeled_slippage_bps=2.0,
        **_valid_clock_kwargs(),
    )
    assert res.quarantine_triggered is True
    assert res.fail_closed_triggered is True
    assert res.recommended_weight == 0.0
    assert res.recommended_cap_usd == Decimal("0.00")
    assert "telemetry_nan_or_inf_daily_returns" in res.trigger_reasons
    raw_json = json.dumps(res.to_dict(include_series=True), allow_nan=False)
    assert "NaN" not in raw_json and "Infinity" not in raw_json

    # 2. NaN/Inf in record scalar telemetry -> fails closed to DECAY_QUARANTINED with $0.00
    bad_rec = StrategyGraduationRecord(
        strategy_id="corrupt_metric",
        current_stage=GraduationStage.LIVE_ALLOCATED,
        lookahead_shuffling_passed=True,
        cost_2x_net_sharpe=bad_val,
        pbo=0.10,
        crises_survived=7,
        security_audit_passed=True,
        fee_schedule_verified=True,
        forward_days=90,
        testnet_days=30,
        reconciliation_breaks=0,
        owner_signed_approval=True,
        owner_approved_cap_usd=Decimal("25000.00"),
        **_valid_clock_kwargs(),
    )
    ev = evaluate_strategy_graduation(bad_rec)
    assert ev.next_stage == GraduationStage.DECAY_QUARANTINED
    assert ev.decision == GraduationDecision.DEMOTE_QUARANTINE
    assert ev.live_capital_usd == Decimal("0.00")
    assert ev.recommended_usd_cap == Decimal("0.00")
    assert ev.recommended_weight_cap == 0.0
    ev_json = json.dumps(ev.to_dict(include_series=True), allow_nan=False)
    assert "NaN" not in ev_json and "Infinity" not in ev_json

    # 3. Non-finite total_capital_usd budget raises ValueError
    with pytest.raises(ValueError):
        run_graduation_board([], total_capital_usd=bad_val)


def test_stale_data_clock_skew_and_arrival_latency_fail_closed() -> None:
    stale_clk = {**_valid_clock_kwargs(), "data_age_hours": 48.1}
    res_stale = evaluate_decay_sentinel_causal(
        [0.001, 0.001], 1.2, 2.0, 2.0, **stale_clk
    )
    assert res_stale.quarantine_triggered is True
    assert res_stale.fail_closed_triggered is True
    assert "telemetry_stale_gt_48h" in res_stale.trigger_reasons

    skew_clk = {**_valid_clock_kwargs(), "clock_skew_s": 5.5}
    res_skew = evaluate_decay_sentinel_causal(
        [0.001, 0.001], 1.2, 2.0, 2.0, **skew_clk
    )
    assert res_skew.quarantine_triggered is True
    assert "telemetry_clock_skew_gt_5s" in res_skew.trigger_reasons

    res_future_arrival = evaluate_decay_sentinel_causal(
        [0.001, 0.001],
        1.2,
        2.0,
        2.0,
        data_age_hours=0.1,
        clock_skew_s=0.0,
        event_ts_ms=1_000,
        arrival_ts_ms=2_500,
        decision_ts_ms=2_000,
    )
    assert res_future_arrival.quarantine_triggered is True
    assert "telemetry_future_arrival_gt_decision" in res_future_arrival.trigger_reasons


# ---------------------------------------------------------------------------
# 6. Exact Decimal Budget Conservation & Representative Fleet Summary
# ---------------------------------------------------------------------------
def test_exact_decimal_budget_conservation_under_overshoot_rounding() -> None:
    # 3 owner-approved strategies each eligible for $205,000 against $200.00 total capital
    # Pro-rata exact is $66.6666... -> naive ROUND_HALF_UP yields $66.67 * 3 = $200.01 (overflow!).
    # Deterministic cent-shave MUST conserve $200.00 exactly with zero overflow.
    recs = [
        _perfect_record(
            strategy_id=f"strat_{i}",
            current_stage=GraduationStage.LIVE_ALLOCATED,
            forward_days=200,
            owner_signed_approval=True,
            owner_approved_cap_usd=Decimal("205000.00"),
        )
        for i in range(3)
    ]
    # Add an unapproved engine and a quarantined engine that MUST stay at $0.00
    recs.append(
        _perfect_record(
            strategy_id="unapproved_engine",
            current_stage=GraduationStage.STAGED_MAINNET_CANDIDATE,
            forward_days=200,
            owner_signed_approval=False,
            owner_approved_cap_usd=Decimal("205000.00"),
        )
    )
    recs.append(
        _perfect_record(
            strategy_id="quarantined_engine",
            current_stage=GraduationStage.DECAY_QUARANTINED,
            forward_days=200,
            owner_signed_approval=True,
            owner_approved_cap_usd=Decimal("205000.00"),
        )
    )

    board = run_graduation_board(
        recs,
        total_capital_usd=Decimal("200.00"),
        max_single_sleeve_weight=Decimal("1.00"),
        as_of_utc=DEFAULT_AS_OF_UTC,
    )
    assert board.budget_conserved is True
    assert board.scaling_applied is True
    assert board.total_allocated_usd == Decimal("200.00")
    assert board.unallocated_reserve_usd == Decimal("0.00")
    assert board.total_allocated_usd + board.unallocated_reserve_usd == Decimal("200.00")
    assert board.allocations_usd["unapproved_engine"] == Decimal("0.00")
    assert board.allocations_usd["quarantined_engine"] == Decimal("0.00")
    assert sum(board.allocations_usd.values(), Decimal("0.00")) == Decimal("200.00")
    # Verify exact cent distribution ($66.67, $66.67, $66.66)
    live_vals = sorted(board.allocations_usd[f"strat_{i}"] for i in range(3))
    assert live_vals == [Decimal("66.66"), Decimal("66.67"), Decimal("66.67")]


def test_duplicate_strategy_id_rejected() -> None:
    rec = _perfect_record(strategy_id="dup_id", current_stage=GraduationStage.RESEARCH)
    with pytest.raises(ValueError, match="duplicate strategy_id"):
        run_graduation_board([rec, rec])


def test_build_graduation_pipeline_summary_covers_all_7_stages_and_strict_json() -> None:
    fleet = build_representative_fleet()
    # Verify all 7 lifecycle stages exist in representative input fleet
    input_stages = {r.current_stage for r in fleet}
    assert input_stages == set(GraduationStage)

    summary = build_graduation_pipeline_summary(total_capital_usd=200_000.0)
    # Strict RFC-8259 JSON round-trip check
    serialized = json.dumps(summary, allow_nan=False)
    parsed = json.loads(serialized)

    assert parsed["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert parsed["paper_shadow_only"] is True
    assert parsed["live_order_capable"] is False
    assert parsed["is_live_data"] is False
    assert parsed["live_claims"] is False
    assert parsed["provenance"] == "OFFLINE_CERTIFICATION_PREVIEW"
    assert len(parsed["summary_sha256"]) == 64

    # All 7 output lifecycle stages populated
    for stage in GraduationStage:
        assert parsed["stage_counts"][stage.value] >= 1

    # All 4 governance decisions exercised
    for dec in GraduationDecision:
        assert parsed["decision_counts"][dec.value] >= 1

    cap = parsed["capital_summary"]
    assert cap["budget_conserved"] is True
    assert Decimal(cap["total_capital_usd"]) == Decimal("200000.00")
    assert Decimal(cap["total_allocated_usd"]) <= Decimal("200000.00")
    assert Decimal(cap["total_allocated_usd"]) + Decimal(cap["unallocated_reserve_usd"]) == Decimal("200000.00")
    assert Decimal(cap["unapproved_or_quarantined_live_usd"]) == Decimal("0.00")

    # Verify specific governance outcomes on the representative fleet
    evals_by_id = {ev["strategy_id"]: ev for ev in parsed["board"]["evaluations"]}
    assert evals_by_id["hl_core_carry_v2"]["next_stage"] == "LIVE_ALLOCATED"
    assert Decimal(evals_by_id["hl_core_carry_v2"]["live_capital_usd"]) == Decimal("25000.00")
    assert evals_by_id["stack_core_carry_3x"]["decision"] == "PROMOTE"
    assert evals_by_id["stack_core_carry_3x"]["next_stage"] == "LIVE_ALLOCATED"
    assert Decimal(evals_by_id["stack_core_carry_3x"]["live_capital_usd"]) == Decimal("5000.00")

    # Unapproved staged candidate stays at $0.00
    assert evals_by_id["basis_term_structure_alpha"]["decision"] == "AWAITING_OWNER_SIGNOFF"
    assert Decimal(evals_by_id["basis_term_structure_alpha"]["live_capital_usd"]) == Decimal("0.00")

    # Unverified Deribit fee schedule blocked at TESTNET_VERIFIED
    assert evals_by_id["vol_surface_skew_tail_hedge"]["next_stage"] == "TESTNET_VERIFIED"
    assert "fee_schedule_unverified" in evals_by_id["vol_surface_skew_tail_hedge"]["blocking_gates"]
    assert Decimal(evals_by_id["vol_surface_skew_tail_hedge"]["live_capital_usd"]) == Decimal("0.00")

    # Decaying live strategy immediately quarantined to $0.00 & 0.0 weight
    assert evals_by_id["high_freq_ofi_maker_legacy"]["decision"] == "DEMOTE_QUARANTINE"
    assert evals_by_id["high_freq_ofi_maker_legacy"]["next_stage"] == "DECAY_QUARANTINED"
    assert Decimal(evals_by_id["high_freq_ofi_maker_legacy"]["live_capital_usd"]) == Decimal("0.00")
    assert evals_by_id["high_freq_ofi_maker_legacy"]["recommended_weight_cap"] == 0.0
    assert "high_freq_ofi_maker_legacy" in parsed["quarantined_ids"]

    # Determinism check: identical inputs -> identical SHA-256 fingerprint
    summary2 = build_graduation_pipeline_summary(total_capital_usd=200_000.0)
    assert summary["summary_sha256"] == summary2["summary_sha256"]


# ---------------------------------------------------------------------------
# 7. Adversarial Edge Cases: Sticky Quarantine, Backdoor Guards, Wipeout, 20% Sleeve Cap
# ---------------------------------------------------------------------------
def test_adversarial_edge_cases_and_sleeve_cap_enforcement() -> None:
    # 1. Healthy 120-day positive-Sharpe stream stays HEALTHY (no false quarantine)
    healthy_res = evaluate_decay_sentinel_causal(
        _make_healthy_returns(120, seed=31, mean=0.0009, vol=0.0042),
        expected_sharpe=1.40,
        realized_slippage_bps=2.2,
        modeled_slippage_bps=2.0,
        dd_limit=0.10,
        **_valid_clock_kwargs(),
    )
    assert healthy_res.quarantine_triggered is False
    assert healthy_res.status == "HEALTHY"
    assert healthy_res.recommended_weight == 1.0

    # 2. Total wipeout (-100% return) triggers immediate quarantine with finite JSON
    wipeout_res = evaluate_decay_sentinel_causal(
        [0.002, -1.0, 0.01],
        expected_sharpe=1.0,
        realized_slippage_bps=2.0,
        modeled_slippage_bps=2.0,
        **_valid_clock_kwargs(),
    )
    assert wipeout_res.quarantine_triggered is True
    assert wipeout_res.drawdown_breached is True
    assert wipeout_res.max_drawdown_pct == 1.0
    json.dumps(wipeout_res.to_dict(include_series=True), allow_nan=False)

    # 3. Backdoor bypass at STAGED_MAINNET_CANDIDATE with failed lookahead/security audit is BLOCKED
    bad_audit = StrategyGraduationRecord(
        strategy_id="bypass_attempt",
        current_stage=GraduationStage.STAGED_MAINNET_CANDIDATE,
        lookahead_shuffling_passed=False,
        security_audit_passed=False,
        testnet_days=21,
        forward_days=60,
        reconciliation_breaks=0,
        fee_schedule_verified=True,
        owner_signed_approval=True,
        owner_approved_cap_usd=Decimal("25000.00"),
        **_valid_clock_kwargs(),
    )
    ev_bypass = evaluate_strategy_graduation(bad_audit)
    assert ev_bypass.next_stage == GraduationStage.STAGED_MAINNET_CANDIDATE
    assert ev_bypass.decision == GraduationDecision.HOLD
    assert ev_bypass.live_capital_usd == Decimal("0.00")
    assert "lookahead_shuffling_not_passed" in ev_bypass.blocking_gates
    assert "security_audit_not_passed" in ev_bypass.blocking_gates

    # 4. LIVE_ALLOCATED with reconciliation_breaks > 0 immediately quarantines to $0.00
    recon_break = _perfect_record(
        strategy_id="live_recon_break",
        current_stage=GraduationStage.LIVE_ALLOCATED,
        owner_signed_approval=True,
        owner_approved_cap_usd=Decimal("25000.00"),
        reconciliation_breaks=1,
    )
    ev_recon = evaluate_strategy_graduation(recon_break)
    assert ev_recon.next_stage == GraduationStage.DECAY_QUARANTINED
    assert ev_recon.decision == GraduationDecision.DEMOTE_QUARANTINE
    assert ev_recon.live_capital_usd == Decimal("0.00")
    assert "live_reconciliation_breaks_gt_0" in ev_recon.blocking_gates

    # 5. Sticky DECAY_QUARANTINED cannot receive capital even with owner sign-off
    sticky_q = _perfect_record(
        strategy_id="sticky_q",
        current_stage=GraduationStage.DECAY_QUARANTINED,
        owner_signed_approval=True,
        owner_approved_cap_usd=Decimal("205000.00"),
        forward_days=200,
    )
    ev_q = evaluate_strategy_graduation(sticky_q)
    assert ev_q.next_stage == GraduationStage.DECAY_QUARANTINED
    assert ev_q.decision == GraduationDecision.HOLD
    assert ev_q.live_capital_usd == Decimal("0.00")
    assert ev_q.recommended_weight_cap == 0.0

    # 6. Out-of-range Decimal("1e100") in owner_approved_cap_usd fails closed cleanly
    huge_cap = _perfect_record(
        strategy_id="huge_cap",
        current_stage=GraduationStage.LIVE_ALLOCATED,
        owner_signed_approval=True,
        owner_approved_cap_usd=Decimal("1e100"),
    )
    ev_huge = evaluate_strategy_graduation(huge_cap)
    assert ev_huge.next_stage == GraduationStage.DECAY_QUARANTINED
    assert ev_huge.live_capital_usd == Decimal("0.00")
    json.dumps(ev_huge.to_dict(), allow_nan=False)

    # 7. Default 20% single-sleeve cap clamps a $205k engine to $40,000.00 on a $200k board
    big_live = _perfect_record(
        strategy_id="big_live",
        current_stage=GraduationStage.LIVE_ALLOCATED,
        forward_days=220,
        owner_signed_approval=True,
        owner_approved_cap_usd=Decimal("205000.00"),
    )
    board = run_graduation_board(
        [big_live],
        total_capital_usd=Decimal("200000.00"),
        as_of_utc=DEFAULT_AS_OF_UTC,
    )
    assert board.allocations_usd["big_live"] == Decimal("40000.00")
    assert board.weights["big_live"] == 0.2
    assert board.unallocated_reserve_usd == Decimal("160000.00")
    assert board.budget_conserved is True


# ---------------------------------------------------------------------------
# 8. Audit Finding #1 & Finding #25 Standalone Regression Tests
# ---------------------------------------------------------------------------
def test_finding1_boolean_owner_approval_and_unverified_signoff_fail_closed() -> None:
    """Finding #1: owner_signed_approval=True + empty/unverified/mismatched/expired
    signoff MUST NEVER return LIVE_ALLOCATED or non-zero live_capital_usd."""
    # Exact audit repro: staged record with owner_signed_approval=True, $5,000 cap, empty signoff_ref
    bare_bool_rec = _perfect_record(
        strategy_id="repro_bare_bool",
        current_stage=GraduationStage.STAGED_MAINNET_CANDIDATE,
        forward_days=42,
        testnet_days=28,
        owner_signed_approval=True,
        owner_approved_cap_usd=Decimal("5000.00"),
        owner_signoff_ref="",
        owner_approval=None,
    )
    ev_bare = evaluate_strategy_graduation(bare_bool_rec, as_of_utc=DEFAULT_AS_OF_UTC)
    assert ev_bare.next_stage != GraduationStage.LIVE_ALLOCATED
    assert ev_bare.next_stage == GraduationStage.STAGED_MAINNET_CANDIDATE
    assert ev_bare.decision == GraduationDecision.AWAITING_OWNER_SIGNOFF
    assert ev_bare.recommended_usd_cap == Decimal("0.00")
    assert ev_bare.live_capital_usd == Decimal("0.00")
    assert ev_bare.recommended_weight_cap == 0.0
    assert ev_bare.owner_signed_approval is False
    assert "owner_approval_artifact_required" in ev_bare.blocking_gates
    assert "owner_signoff_ref_required" in ev_bare.blocking_gates

    # Structured approval variants that MUST ALL fail closed to AWAITING_OWNER_SIGNOFF / $0.00
    bad_approvals = [
        (
            "empty_signoff_ref",
            _valid_owner_approval("repro_case", Decimal("5000.00"), signoff_ref="   "),
            "owner_signoff_ref_required",
        ),
        (
            "unverified_flag",
            _valid_owner_approval("repro_case", Decimal("5000.00"), verified=False),
            "owner_approval_not_verified",
        ),
        (
            "strategy_id_mismatch",
            _valid_owner_approval("other_strategy", Decimal("5000.00")),
            "owner_approval_strategy_id_mismatch",
        ),
        (
            "venue_mismatch",
            _valid_owner_approval("repro_case", Decimal("5000.00"), venue="binance"),
            "owner_approval_venue_mismatch",
        ),
        (
            "empty_venue",
            _valid_owner_approval("repro_case", Decimal("5000.00"), venue=""),
            "owner_approval_venue_required",
        ),
        (
            "account_mismatch",
            _valid_owner_approval("repro_case", Decimal("5000.00"), account="wrong_acct"),
            "owner_approval_account_mismatch",
        ),
        (
            "evidence_version_mismatch",
            _valid_owner_approval("repro_case", Decimal("5000.00"), evidence_version="EV_STALE_OLD"),
            "owner_approval_evidence_version_mismatch",
        ),
        (
            "empty_evidence_version",
            _valid_owner_approval("repro_case", Decimal("5000.00"), evidence_version=""),
            "owner_approval_evidence_version_required",
        ),
        (
            "cap_mismatch",
            _valid_owner_approval("repro_case", Decimal("2500.00")),
            "owner_approval_cap_mismatch",
        ),
        (
            "expired_strictly_past",
            _valid_owner_approval("repro_case", Decimal("5000.00"), expires_at_utc="2026-11-21T23:59:59Z"),
            "owner_approval_expired",
        ),
        (
            "expired_at_boundary_eq_as_of",
            _valid_owner_approval("repro_case", Decimal("5000.00"), expires_at_utc=DEFAULT_AS_OF_UTC),
            "owner_approval_expired",
        ),
        (
            "invalid_expires_at",
            _valid_owner_approval("repro_case", Decimal("5000.00"), expires_at_utc="not-a-timestamp"),
            "owner_approval_expires_at_invalid",
        ),
    ]
    for label, approval_obj, expected_gate in bad_approvals:
        rec = _perfect_record(
            strategy_id="repro_case",
            current_stage=GraduationStage.STAGED_MAINNET_CANDIDATE,
            forward_days=42,
            testnet_days=28,
            owner_signed_approval=True,
            owner_approved_cap_usd=Decimal("5000.00"),
            owner_signoff_ref="",
            owner_approval=approval_obj,
        )
        ev = evaluate_strategy_graduation(rec, as_of_utc=DEFAULT_AS_OF_UTC)
        assert ev.next_stage != GraduationStage.LIVE_ALLOCATED, f"{label} bypassed LIVE_ALLOCATED"
        assert ev.decision == GraduationDecision.AWAITING_OWNER_SIGNOFF, f"{label} wrong decision"
        assert ev.recommended_usd_cap == Decimal("0.00"), f"{label} non-zero recommended cap"
        assert ev.live_capital_usd == Decimal("0.00"), f"{label} non-zero live capital"
        assert expected_gate in ev.blocking_gates, f"{label} missing gate {expected_gate}: {ev.blocking_gates}"

    # An existing LIVE_ALLOCATED strategy with an expired approval MUST be demoted to $0.00
    expired_live = _perfect_record(
        strategy_id="expired_live_strat",
        current_stage=GraduationStage.LIVE_ALLOCATED,
        forward_days=90,
        owner_signed_approval=True,
        owner_approved_cap_usd=Decimal("25000.00"),
        owner_approval=_valid_owner_approval(
            "expired_live_strat",
            Decimal("25000.00"),
            expires_at_utc="2026-11-20T00:00:00Z",
        ),
    )
    ev_exp_live = evaluate_strategy_graduation(expired_live, as_of_utc=DEFAULT_AS_OF_UTC)
    assert ev_exp_live.next_stage == GraduationStage.STAGED_MAINNET_CANDIDATE
    assert ev_exp_live.decision == GraduationDecision.AWAITING_OWNER_SIGNOFF
    assert ev_exp_live.live_capital_usd == Decimal("0.00")
    assert "owner_approval_expired" in ev_exp_live.blocking_gates

    # Valid, verified, scope-bound, unexpired approval cleanly promotes with exact cap
    valid_rec = _perfect_record(
        strategy_id="valid_approved_strat",
        current_stage=GraduationStage.STAGED_MAINNET_CANDIDATE,
        forward_days=42,
        testnet_days=28,
        owner_signed_approval=True,
        owner_approved_cap_usd=Decimal("5000.00"),
        owner_signoff_ref="SIGNOFF_OK_2026_11",
        owner_approval=_valid_owner_approval(
            "valid_approved_strat",
            Decimal("5000.00"),
            expires_at_utc=DEFAULT_SIM_EXPIRES_AT_UTC,
            signoff_ref="SIGNOFF_OK_2026_11",
            verified=True,
        ),
    )
    ev_ok = evaluate_strategy_graduation(valid_rec, as_of_utc=DEFAULT_AS_OF_UTC)
    assert ev_ok.next_stage == GraduationStage.LIVE_ALLOCATED
    assert ev_ok.decision == GraduationDecision.PROMOTE
    assert ev_ok.recommended_usd_cap == Decimal("5000.00")
    assert ev_ok.live_capital_usd == Decimal("5000.00")
    assert ev_ok.owner_signed_approval is True


def test_finding25_missing_clocks_and_missing_or_failing_dsr_fail_closed() -> None:
    """Finding #25: default data_age_hours is None; missing clocks fail closed in sentinel
    and on all forward stages; missing or failing DSR NEVER passes OFFLINE_CERTIFIED."""
    # 1. Default StrategyGraduationRecord MUST NOT fabricate data_age_hours=0.0 or clock_skew_s=0.0
    bare_rec = StrategyGraduationRecord(strategy_id="default_check")
    assert bare_rec.data_age_hours is None
    assert bare_rec.clock_skew_s is None
    assert bare_rec.event_ts_ms is None
    assert bare_rec.arrival_ts_ms is None
    assert bare_rec.decision_ts_ms is None

    # 2. Decay sentinel called without explicit clock telemetry MUST fail closed
    missing_clk_res = evaluate_decay_sentinel_causal(
        _make_healthy_returns(20, seed=19),
        expected_sharpe=1.4,
        realized_slippage_bps=2.0,
        modeled_slippage_bps=2.0,
    )
    assert missing_clk_res.quarantine_triggered is True
    assert missing_clk_res.fail_closed_triggered is True
    assert missing_clk_res.recommended_weight == 0.0
    assert missing_clk_res.recommended_cap_usd == Decimal("0.00")
    assert "telemetry_missing_data_age" in missing_clk_res.trigger_reasons
    assert "telemetry_missing_event_ts_ms" in missing_clk_res.trigger_reasons
    assert "telemetry_missing_arrival_ts_ms" in missing_clk_res.trigger_reasons
    assert "telemetry_missing_decision_ts_ms" in missing_clk_res.trigger_reasons

    # Partial clock telemetry (e.g. data_age_hours present, timestamps omitted) MUST fail closed
    partial_clk_res = evaluate_decay_sentinel_causal(
        _make_healthy_returns(10, seed=21),
        expected_sharpe=1.4,
        realized_slippage_bps=2.0,
        modeled_slippage_bps=2.0,
        data_age_hours=0.1,
        clock_skew_s=0.0,
    )
    assert partial_clk_res.quarantine_triggered is True
    assert partial_clk_res.fail_closed_triggered is True
    assert "telemetry_missing_event_ts_ms" in partial_clk_res.trigger_reasons

    # 3. Missing clock/freshness on ALL four forward stages -> fail-closed DECAY_QUARANTINED ($0.00)
    for fwd_stage in (
        GraduationStage.PAPER_MARATHON,
        GraduationStage.TESTNET_VERIFIED,
        GraduationStage.STAGED_MAINNET_CANDIDATE,
        GraduationStage.LIVE_ALLOCATED,
    ):
        no_clk_rec = _perfect_record(
            strategy_id=f"no_clock_{fwd_stage.value.lower()}",
            current_stage=fwd_stage,
            owner_signed_approval=True,
            owner_approved_cap_usd=Decimal("25000.00"),
            include_clocks=False,
        )
        ev_nc = evaluate_strategy_graduation(no_clk_rec, as_of_utc=DEFAULT_AS_OF_UTC)
        assert ev_nc.next_stage == GraduationStage.DECAY_QUARANTINED, f"{fwd_stage} did not quarantine on missing clock"
        assert ev_nc.decision == GraduationDecision.DEMOTE_QUARANTINE
        assert ev_nc.live_capital_usd == Decimal("0.00")
        assert ev_nc.recommended_usd_cap == Decimal("0.00")
        assert ev_nc.recommended_weight_cap == 0.0
        assert "telemetry_missing_data_age" in ev_nc.blocking_gates

    # 4. RESEARCH -> OFFLINE_CERTIFIED MUST reject missing DSR (dsr=None)
    missing_dsr_rec = StrategyGraduationRecord(
        strategy_id="res_missing_dsr",
        current_stage=GraduationStage.RESEARCH,
        lookahead_shuffling_passed=True,
        cost_2x_net_sharpe=1.50,
        pbo=0.15,
        crises_survived=7,
        security_audit_passed=True,
        dsr=None,
        certification_passed=True,
        certification_version=DEFAULT_OFFLINE_CERT_VERSION,
    )
    ev_no_dsr = evaluate_strategy_graduation(missing_dsr_rec)
    assert ev_no_dsr.next_stage == GraduationStage.RESEARCH
    assert ev_no_dsr.decision == GraduationDecision.HOLD
    assert "dsr_missing" in ev_no_dsr.blocking_gates

    # 5. RESEARCH -> OFFLINE_CERTIFIED MUST reject failing DSR (e.g. dsr=0.45 < 0.90)
    failing_dsr_rec = StrategyGraduationRecord(
        strategy_id="res_failing_dsr",
        current_stage=GraduationStage.RESEARCH,
        lookahead_shuffling_passed=True,
        cost_2x_net_sharpe=1.50,
        pbo=0.15,
        crises_survived=7,
        security_audit_passed=True,
        dsr=0.45,
        certification_passed=True,
        certification_version=DEFAULT_OFFLINE_CERT_VERSION,
    )
    ev_fail_dsr = evaluate_strategy_graduation(failing_dsr_rec)
    assert ev_fail_dsr.next_stage == GraduationStage.RESEARCH
    assert ev_fail_dsr.decision == GraduationDecision.HOLD
    assert "dsr_lt_0_90" in ev_fail_dsr.blocking_gates

    # 6. RESEARCH -> OFFLINE_CERTIFIED MUST reject missing certification badge/version even with high DSR
    uncert_rec = StrategyGraduationRecord(
        strategy_id="res_uncertified",
        current_stage=GraduationStage.RESEARCH,
        lookahead_shuffling_passed=True,
        cost_2x_net_sharpe=1.50,
        pbo=0.15,
        crises_survived=7,
        security_audit_passed=True,
        dsr=0.96,
        certification_passed=False,
        certification_version="",
    )
    ev_uncert = evaluate_strategy_graduation(uncert_rec)
    assert ev_uncert.next_stage == GraduationStage.RESEARCH
    assert ev_uncert.decision == GraduationDecision.HOLD
    assert "certification_not_passed" in ev_uncert.blocking_gates
    assert "certification_version_missing" in ev_uncert.blocking_gates


# ---------------------------------------------------------------------------
# 9. Audit A Clearance Regression Tests — Findings H1 & M4
# ---------------------------------------------------------------------------
def test_audit_h1_stale_historical_evidence_reviewed_in_future_fails_closed() -> None:
    """Finding H1 (HIGH): Staged record dated Nov 21, 2026 (age=0.25h at historical
    decision) reviewed on Nov 29, 2027 with an unexpired 2027 approval MUST fail
    closed with zero promotion and $0.00 allocation. Reversed review clocks
    (review_ts < decision_ts) MUST ALSO fail closed."""
    # Exact H1 repro: Nov 21, 2026 evidence reviewed on Nov 29, 2027
    # 2026-11-21T23:45:00Z -> 1_795_304_700_000 ms; decision 15m later = 2026-11-22T00:00:00Z
    nov_2026_event_ms = 1_795_304_700_000
    nov_2026_arrival_ms = nov_2026_event_ms + 500
    nov_2026_decision_ms = 1_795_305_600_000  # age = 0.25h at historical decision
    review_2027_utc = "2027-11-29T00:00:00Z"

    rec_old = StrategyGraduationRecord(
        strategy_id="h1_stale_nov2026_candidate",
        display_name="H1 Stale Evidence Repro",
        pillar="core_carry_mean_rev",
        venue="hyperliquid",
        account="hl_pilot_main",
        source_module="apex/fund/hl_shadow.py",
        current_stage=GraduationStage.STAGED_MAINNET_CANDIDATE,
        lookahead_shuffling_passed=True,
        cost_2x_net_sharpe=1.65,
        pbo=0.12,
        crises_survived=7,
        security_audit_passed=True,
        dsr=0.97,
        certification_passed=True,
        certification_version=DEFAULT_OFFLINE_CERT_VERSION,
        evidence_version="EV_NOV_2026_OLD",
        expected_sharpe=1.50,
        fee_model_explicit=True,
        paper_runner_attached=True,
        forward_days=42,
        forward_trades=120,
        live_vs_backtest_slippage_ratio=1.15,
        forward_sharpe=1.45,
        max_dd_pct=0.035,
        dd_limit=0.10,
        testnet_days=28,
        reconciliation_breaks=0,
        fee_schedule_verified=True,
        owner_signed_approval=True,
        owner_approved_cap_usd=Decimal("5000.00"),
        owner_signoff_ref="SIGNOFF_UNEXPIRED_2027",
        owner_approval=OwnerApproval(
            strategy_id="h1_stale_nov2026_candidate",
            venue="hyperliquid",
            account="hl_pilot_main",
            approved_cap_usd=Decimal("5000.00"),
            evidence_version="EV_NOV_2026_OLD",
            expires_at_utc="2027-12-31T00:00:00Z",  # unexpired at Nov 29, 2027!
            signoff_ref="SIGNOFF_UNEXPIRED_2027",
            verified=True,
        ),
        daily_returns=tuple(_make_healthy_returns(30, seed=17)),
        realized_slippage_bps=2.1,
        modeled_slippage_bps=2.0,
        data_age_hours=0.25,
        clock_skew_s=0.0,
        event_ts_ms=nov_2026_event_ms,
        arrival_ts_ms=nov_2026_arrival_ms,
        decision_ts_ms=nov_2026_decision_ms,
        target_weight=0.15,
    )

    ev_2027 = evaluate_strategy_graduation(rec_old, as_of_utc=review_2027_utc)
    assert ev_2027.next_stage != GraduationStage.LIVE_ALLOCATED
    assert ev_2027.next_stage == GraduationStage.DECAY_QUARANTINED
    assert ev_2027.decision == GraduationDecision.DEMOTE_QUARANTINE
    assert ev_2027.live_capital_usd == Decimal("0.00")
    assert ev_2027.recommended_usd_cap == Decimal("0.00")
    assert ev_2027.recommended_weight_cap == 0.0
    assert ev_2027.decay_sentinel.fail_closed_triggered is True
    assert "telemetry_stale_gt_48h" in ev_2027.blocking_gates
    assert "telemetry_stale_at_review_gt_48h" in ev_2027.blocking_gates
    assert "telemetry_decision_stale_at_review_gt_48h" in ev_2027.blocking_gates

    # Board-level review in Nov 2027 MUST also allocate exact $0.00
    board_2027 = run_graduation_board(
        [rec_old], total_capital_usd=Decimal("200000.00"), as_of_utc=review_2027_utc
    )
    assert board_2027.allocations_usd["h1_stale_nov2026_candidate"] == Decimal("0.00")
    assert board_2027.total_allocated_usd == Decimal("0.00")
    assert board_2027.live_allocated_ids == ()
    assert "h1_stale_nov2026_candidate" in board_2027.quarantined_ids

    # Reversed review clock (review_ts < decision_ts) MUST fail closed
    ev_rev_clock = evaluate_strategy_graduation(rec_old, as_of_utc="2026-11-21T23:59:59Z")
    assert ev_rev_clock.next_stage == GraduationStage.DECAY_QUARANTINED
    assert ev_rev_clock.live_capital_usd == Decimal("0.00")
    assert "telemetry_review_before_decision" in ev_rev_clock.blocking_gates

    # Review at exactly +48h01m past event_ts MUST fail closed, while review at decision time passes
    ev_just_stale = evaluate_strategy_graduation(rec_old, as_of_utc="2026-11-23T23:46:00Z")
    assert ev_just_stale.next_stage == GraduationStage.DECAY_QUARANTINED
    assert ev_just_stale.live_capital_usd == Decimal("0.00")
    assert "telemetry_stale_at_review_gt_48h" in ev_just_stale.blocking_gates

    ev_fresh = evaluate_strategy_graduation(rec_old, as_of_utc="2026-11-22T00:00:00Z")
    assert ev_fresh.next_stage == GraduationStage.LIVE_ALLOCATED
    assert ev_fresh.decision == GraduationDecision.PROMOTE
    assert ev_fresh.live_capital_usd == Decimal("5000.00")


def test_audit_m4_empty_or_blank_account_binding_fails_closed() -> None:
    """Finding M4 (MEDIUM): Empty, whitespace-only, or None account bindings on
    BOTH the staged record and the owner approval MUST NEVER pass equality or
    award LIVE_ALLOCATED ($5,000); non-empty canonical account binding is mandatory."""
    for label, rec_acct, app_acct in (
        ("both_empty_str", "", ""),
        ("both_whitespace", "   ", "\t "),
        ("both_none", None, None),
        ("record_empty_approval_set", "", "hl_pilot_main"),
        ("record_set_approval_empty", "hl_pilot_main", ""),
        ("record_blank_approval_none", "   ", None),
    ):
        rec = _perfect_record(
            strategy_id=f"m4_{label}",
            current_stage=GraduationStage.STAGED_MAINNET_CANDIDATE,
            forward_days=42,
            testnet_days=28,
            account=rec_acct,  # type: ignore[arg-type]
            owner_signed_approval=True,
            owner_approved_cap_usd=Decimal("5000.00"),
            owner_signoff_ref="SIGNOFF_M4_REPRO",
            owner_approval=OwnerApproval(
                strategy_id=f"m4_{label}",
                venue="hyperliquid",
                account=app_acct,  # type: ignore[arg-type]
                approved_cap_usd=Decimal("5000.00"),
                evidence_version="EV_TEST_2026_11_22",
                expires_at_utc=DEFAULT_SIM_EXPIRES_AT_UTC,
                signoff_ref="SIGNOFF_M4_REPRO",
                verified=True,
            ),
        )
        ev = evaluate_strategy_graduation(rec, as_of_utc=DEFAULT_AS_OF_UTC)
        assert ev.next_stage != GraduationStage.LIVE_ALLOCATED, f"{label} bypassed LIVE_ALLOCATED"
        assert ev.next_stage == GraduationStage.STAGED_MAINNET_CANDIDATE
        assert ev.decision == GraduationDecision.AWAITING_OWNER_SIGNOFF
        assert ev.live_capital_usd == Decimal("0.00")
        assert ev.recommended_usd_cap == Decimal("0.00")
        assert ev.recommended_weight_cap == 0.0
        assert ev.owner_signed_approval is False
        assert "owner_approval_account_required" in ev.blocking_gates

    # Canonical non-empty matching account binding (case/whitespace normalized) succeeds
    rec_canon = _perfect_record(
        strategy_id="m4_canonical_ok",
        current_stage=GraduationStage.STAGED_MAINNET_CANDIDATE,
        forward_days=42,
        testnet_days=28,
        account="  HL_Pilot_Main  ",
        owner_signed_approval=True,
        owner_approved_cap_usd=Decimal("5000.00"),
        owner_signoff_ref="SIGNOFF_M4_OK",
        owner_approval=OwnerApproval(
            strategy_id="m4_canonical_ok",
            venue="hyperliquid",
            account="hl_pilot_main",
            approved_cap_usd=Decimal("5000.00"),
            evidence_version="EV_TEST_2026_11_22",
            expires_at_utc=DEFAULT_SIM_EXPIRES_AT_UTC,
            signoff_ref="SIGNOFF_M4_OK",
            verified=True,
        ),
    )
    ev_canon = evaluate_strategy_graduation(rec_canon, as_of_utc=DEFAULT_AS_OF_UTC)
    assert ev_canon.next_stage == GraduationStage.LIVE_ALLOCATED
    assert ev_canon.decision == GraduationDecision.PROMOTE
    assert ev_canon.live_capital_usd == Decimal("5000.00")


# ---------------------------------------------------------------------------
# 10. Audit A2 Clearance Regression Test — Finding H1 (Omitted as_of_utc)
# ---------------------------------------------------------------------------
def test_audit_a2_h1_omitted_as_of_utc_fails_closed_on_single_and_board() -> None:
    """Audit A2 Finding H1: Omitting `as_of_utc` (`None`) MUST fail closed for all
    live-capital eligibility (denying LIVE_ALLOCATED / $5,000 and returning
    `REVIEW_TIMESTAMP_REQUIRED` / $0.00) on BOTH `evaluate_strategy_graduation`
    AND `run_graduation_board` (and custom-record `build_graduation_pipeline_summary`),
    NEVER falling back to historical `decision_ts_ms` or a hardcoded fixed date."""
    staged_approved = _perfect_record(
        strategy_id="a2_h1_staged_approved",
        current_stage=GraduationStage.STAGED_MAINNET_CANDIDATE,
        forward_days=42,
        testnet_days=28,
        owner_signed_approval=True,
        owner_approved_cap_usd=Decimal("5000.00"),
    )
    live_approved = _perfect_record(
        strategy_id="a2_h1_live_approved",
        current_stage=GraduationStage.LIVE_ALLOCATED,
        forward_days=90,
        testnet_days=28,
        owner_signed_approval=True,
        owner_approved_cap_usd=Decimal("25000.00"),
    )

    # 1. Single-record entry point with omitted as_of_utc -> FAIL CLOSED ($0.00)
    for rec in (staged_approved, live_approved):
        ev = evaluate_strategy_graduation(rec)
        assert ev.next_stage != GraduationStage.LIVE_ALLOCATED
        assert ev.next_stage == GraduationStage.STAGED_MAINNET_CANDIDATE
        assert ev.decision == GraduationDecision.HOLD
        assert ev.live_capital_usd == Decimal("0.00")
        assert ev.recommended_usd_cap == Decimal("0.00")
        assert ev.recommended_weight_cap == 0.0
        assert ev.owner_signed_approval is False
        assert "REVIEW_TIMESTAMP_REQUIRED" in ev.blocking_gates
        json.dumps(ev.to_dict(), allow_nan=False)

    # 2. Board/portfolio entry point with omitted as_of_utc -> FAIL CLOSED ($0.00)
    board_no_ts = run_graduation_board(
        [staged_approved, live_approved],
        total_capital_usd=Decimal("200000.00"),
    )
    assert board_no_ts.as_of_utc is None
    assert board_no_ts.total_allocated_usd == Decimal("0.00")
    assert board_no_ts.unallocated_reserve_usd == Decimal("200000.00")
    assert board_no_ts.budget_conserved is True
    assert board_no_ts.live_allocated_ids == ()
    assert board_no_ts.allocations_usd["a2_h1_staged_approved"] == Decimal("0.00")
    assert board_no_ts.allocations_usd["a2_h1_live_approved"] == Decimal("0.00")
    for ev in board_no_ts.evaluations:
        assert ev.next_stage == GraduationStage.STAGED_MAINNET_CANDIDATE
        assert ev.live_capital_usd == Decimal("0.00")
        assert "REVIEW_TIMESTAMP_REQUIRED" in ev.blocking_gates
    json.dumps(board_no_ts.to_dict(), allow_nan=False)

    # 3. Custom-records summary with omitted as_of_utc MUST also fail closed ($0.00)
    summary_no_ts = build_graduation_pipeline_summary(
        total_capital_usd=200_000.0,
        records=[staged_approved, live_approved],
    )
    assert summary_no_ts["as_of_utc"] is None
    assert Decimal(summary_no_ts["capital_summary"]["total_allocated_usd"]) == Decimal("0.00")
    assert summary_no_ts["live_allocated_ids"] == []
    json.dumps(summary_no_ts, allow_nan=False)

    # 4. Control: passing an explicit fresh as_of_utc cleanly awards exact caps on BOTH
    ev_with_ts = evaluate_strategy_graduation(staged_approved, as_of_utc=DEFAULT_AS_OF_UTC)
    assert ev_with_ts.next_stage == GraduationStage.LIVE_ALLOCATED
    assert ev_with_ts.decision == GraduationDecision.PROMOTE
    assert ev_with_ts.live_capital_usd == Decimal("5000.00")

    board_with_ts = run_graduation_board(
        [staged_approved, live_approved],
        total_capital_usd=Decimal("200000.00"),
        as_of_utc=DEFAULT_AS_OF_UTC,
    )
    assert board_with_ts.as_of_utc == DEFAULT_AS_OF_UTC
    assert board_with_ts.allocations_usd["a2_h1_staged_approved"] == Decimal("5000.00")
    assert board_with_ts.allocations_usd["a2_h1_live_approved"] == Decimal("25000.00")
    assert board_with_ts.total_allocated_usd == Decimal("30000.00")
