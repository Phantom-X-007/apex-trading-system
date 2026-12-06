"""Comprehensive unit, game-theoretic, and adversarial tests for ``apex.mev_intelligence_engine`` (Pure Lane A)."""

from __future__ import annotations

import ast
import hashlib
import json
import re
from decimal import Decimal, localcontext
from pathlib import Path

import pytest

import apex.mev_intelligence_engine as engine
from apex.flashloan_competitor_radar import (
    DEMO_NOW_MS,
    TRIGGER_FRONT_BACK_SANDWICH,
    TRIGGER_GENERALIZED_CALLDATA_COPY,
    TRIGGER_MEMPOOL_FRONTRUN,
    TRIGGER_ORACLE_PUSH_LIQ,
    build_competitor_radar_report,
    build_demo_flashloan_dataset,
    report_to_canonical_dict as radar_to_dict,
)
from apex.mev_intelligence_engine import (
    ADVISORY_ONLY,
    BANDIT_BID_ARMS_BPS,
    BUCKET_MEDIUM_1K_10K,
    BUCKET_MEGA_50K_PLUS,
    BUCKET_SMALL_LT_1K,
    BUCKET_WHALE_10K_50K,
    CANONICAL_FLEET_SLEEVES,
    CANONICAL_LENDING_PROTOCOLS,
    DRIFT_CALIBRATED,
    DRIFT_OUTBID_STARVATION,
    DRIFT_OVERBIDDING,
    DRIFT_REVERT_ELEVATED,
    GAS_ACTION_HOLD,
    GAS_ACTION_PRIORITIZE,
    GAS_ACTION_STARVED_INVESTIGATE,
    GAS_ACTION_TOP_UP_URGENT,
    HARD_LINES_BACKRUN_ONLY,
    HARD_MAX_BID_SHARE_BPS,
    LIVE_ORDER_CAPABLE,
    MevIntelligenceInputError,
    OUTCOME_OUTBID_BY_RIVAL,
    OUTCOME_REVERTED,
    OUTCOME_UNCONTESTED_WIN,
    OUTCOME_WON,
    PAPER_SHADOW_ONLY,
    PROTO_AAVE_V3,
    PROTO_COMPOUND_V3,
    PROTO_FELIX,
    PROTO_FLUID,
    PROTO_HYPERLEND,
    PROTO_MORPHO_PRELIQ,
    PROTO_SKY,
    PredatoryStrategyForbiddenError,
    RADAR_SCHEMA,
    READ_ONLY,
    SCHEMA,
    SEVERITY_CALM,
    SEVERITY_ELEVATED,
    SEVERITY_HIGH_ALERT,
    SEVERITY_IMMINENT_WAVE,
    SEVERITY_ORDER,
    SHOCK_SCENARIOS_BPS,
    SLEEVE_DEPEG_ORACLE_REBASE,
    SLEEVE_ETH_L2_FLUID_UNIV4,
    SLEEVE_EVM_KEEPERS,
    SLEEVE_HYPEREVM_V3,
    SLEEVE_MORPHO_PRELIQ,
    SLEEVE_SOLANA_KLEND,
    SLEEVE_SUI_ZERO_CONTRACT,
    THREE_PLANE_ISOLATED,
    TamperedRadarReportError,
    ThreePlaneIsolationError,
    ContextualAuctionBandit,
    build_demo_mev_intelligence_dataset,
    build_mev_intelligence_report,
    classify_opportunity_size_bucket,
    compute_gas_reserve_allocation,
    export_mev_intelligence_json,
    main,
    mask_address,
    optimize_bid_schedule,
    render_mev_intelligence_markdown,
    report_to_canonical_dict,
    score_liquidation_cascade_cliffs,
    verify_mev_intelligence_json,
    verify_three_plane_isolation,
)

D = Decimal
ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 1. Posture, AST Purity, Determinism & LF Invariants
# ---------------------------------------------------------------------------


def test_module_posture_and_safety_flags() -> None:
    assert SCHEMA == "apex.mev_intelligence.v1"
    assert RADAR_SCHEMA == "apex.flashloan_radar.v1"
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert READ_ONLY is True
    assert engine.read_only is True
    assert engine.live_order_capable is False
    assert engine.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert THREE_PLANE_ISOLATED is True
    assert ADVISORY_ONLY is True
    assert HARD_LINES_BACKRUN_ONLY is True
    assert BANDIT_BID_ARMS_BPS == (
        D("4500"),
        D("5500"),
        D("6500"),
        D("7500"),
        D("8250"),
        D("8750"),
        D("9000"),
        D("9250"),
        D("9500"),
    )
    assert HARD_MAX_BID_SHARE_BPS == D("9500")


def test_ast_zero_live_zero_network_zero_wallclock_and_lf_endings() -> None:
    mod_path = ROOT / "apex" / "mev_intelligence_engine.py"
    test_path = Path(__file__).resolve()
    for path in (mod_path, test_path):
        raw_bytes = path.read_bytes()
        assert b"\r" not in raw_bytes, f"CR/CRLF forbidden in {path.name}"

    source = mod_path.read_text(encoding="utf-8")
    assert "http://" not in source and "https://" not in source
    assert "ws://" not in source and "wss://" not in source

    tree = ast.parse(source)
    forbidden_imports = {
        "time",
        "urllib",
        "http",
        "socket",
        "requests",
        "httpx",
        "aiohttp",
        "websockets",
        "web3",
        "eth_account",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top not in forbidden_imports
                assert not alias.name.startswith("apex.live")
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            assert top not in forbidden_imports
            assert not node.module.startswith("apex.live")


# ---------------------------------------------------------------------------
# 2. Fail-Closed Input Validation & Three-Plane Isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_value",
    [
        18000.0,
        0.5,
        True,
        False,
        float("nan"),
        float("inf"),
        float("-inf"),
        D("NaN"),
        D("sNaN"),
        D("Infinity"),
        D("-Infinity"),
        "NaN",
        "Infinity",
        "-Inf",
        "",
        "   ",
        "not_a_number",
        "-100",
        D("-0.0001"),
    ],
)
def test_bandit_rejects_float_bool_nan_inf_negative_and_malformed(bad_value: object) -> None:
    bandit = ContextualAuctionBandit()
    with pytest.raises(MevIntelligenceInputError):
        bandit.observe(
            {
                "chain": "hyperevm",
                "protocol": "morpho_blue",
                "builder": "hyperevm_canonical",
                "bid_share_bps": "7500",
                "outcome": OUTCOME_WON,
                "gross_usd": bad_value,
                "gas_usd": "5",
            },
            now_ms=DEMO_NOW_MS,
        )


@pytest.mark.parametrize("bad_now", [None, 0, -1, True, 1700000000.0, D("1700000000"), "bad", 999_999_999_999_999])
def test_explicit_now_ms_validated_fail_closed(bad_now: object) -> None:
    with pytest.raises(MevIntelligenceInputError):
        optimize_bid_schedule([], now_ms=bad_now)  # type: ignore[arg-type]


def test_future_auction_timestamp_rejected_fail_closed() -> None:
    with pytest.raises(MevIntelligenceInputError) as exc_info:
        optimize_bid_schedule(
            [
                {
                    "chain": "hyperevm",
                    "protocol": "morpho_blue",
                    "bid_share_bps": "7500",
                    "outcome": OUTCOME_WON,
                    "gross_usd": "5000",
                    "gas_usd": "2",
                    "timestamp_ms": DEMO_NOW_MS + 1,
                }
            ],
            now_ms=DEMO_NOW_MS,
        )
    assert exc_info.value.reason_code == "future_timestamp_forbidden"


@pytest.mark.parametrize(
    "forbidden_key",
    [
        "private_key",
        "operatorPrivateKey",
        "api_secret",
        "mnemonic_phrase",
        "solver_key",
        "customer_wallet",
        "customer_order_id",
        "email",
        "kyc_status",
        "ssn",
    ],
)
def test_three_plane_isolation_rejects_secrets_and_customer_fields(forbidden_key: str) -> None:
    bandit = ContextualAuctionBandit()
    with pytest.raises(ThreePlaneIsolationError):
        bandit.observe(
            {
                "chain": "hyperevm",
                "protocol": "hyperlend",
                "bid_share_bps": "6500",
                "outcome": OUTCOME_WON,
                "gross_usd": "2000",
                forbidden_key: "redacted_test_val",
            },
            now_ms=DEMO_NOW_MS,
        )


def test_three_plane_address_collision_rejected_and_distinct_masked() -> None:
    same_addr_lower = "0x1234567890abcdef1234567890abcdef1234abcd"
    same_addr_upper = "0x1234567890ABCDEF1234567890ABCDEF1234ABCD"
    with pytest.raises(ThreePlaneIsolationError) as exc_info:
        verify_three_plane_isolation(
            apex_trading_address=same_addr_lower,
            intafaced_builder_address=same_addr_upper,
        )
    assert exc_info.value.reason_code == "plane_address_collision"

    clean = verify_three_plane_isolation(
        apex_trading_address="0x111100000000000000000000000000000000aa11",
        intafaced_builder_address="0x222200000000000000000000000000000000bb22",
    )
    assert clean["three_plane_isolated"] is True
    assert clean["apex_trading_address"] == "0x1111...aa11"
    assert clean["intafaced_builder_address"] == "0x2222...bb22"
    assert clean["retail_plane_isolated"] is True


# ---------------------------------------------------------------------------
# 3. Hard Lines 1-5 + I11 Backrun-Only Enforcement (Zero Predatory MEV)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "predatory_payload",
    [
        {"trigger_class": TRIGGER_FRONT_BACK_SANDWICH},
        {"trigger_class": TRIGGER_MEMPOOL_FRONTRUN},
        {"trigger_class": TRIGGER_GENERALIZED_CALLDATA_COPY},
        {"trigger_class": "SANDWICH"},
        {"is_sandwich": True},
        {"is_frontrun": True},
        {"is_generalized_calldata_copy": True},
        {"frontrun_tx_index": 1, "victim_tx_index": 2},
        {"frontrun_tx_id": "0xaa00000000000000000000000000000000000011"},
        {"bundle_pattern": "front_back_sandwich"},
        {"tx_index": 1, "trigger_tx_index": 3, "inclusion_lag_blocks": 0},
    ],
)
def test_predatory_auction_records_rejected_fail_closed(predatory_payload: dict[str, object]) -> None:
    base_rec: dict[str, object] = {
        "chain": "ethereum",
        "protocol": "univ4",
        "builder": "titan",
        "bid_share_bps": "7500",
        "outcome": OUTCOME_WON,
        "gross_usd": "15000",
        "gas_usd": "20",
        **predatory_payload,
    }
    with pytest.raises(PredatoryStrategyForbiddenError):
        optimize_bid_schedule([base_rec], now_ms=DEMO_NOW_MS)


def test_predatory_record_smuggled_into_radar_gaps_rejected_even_if_rehashed() -> None:
    demo = build_demo_mev_intelligence_dataset()
    forged_radar = radar_to_dict(demo["radar_report"])
    # Inject a predatory sandwich class into coverage_gaps and recompute SHA-256 to simulate a forged input
    forged_radar["coverage_gaps"] = [
        {
            **forged_radar["coverage_gaps"][0],
            "trigger_classes": [TRIGGER_FRONT_BACK_SANDWICH],
        }
    ]
    without_sha = {k: v for k, v in forged_radar.items() if k != "report_sha256"}
    forged_radar["report_sha256"] = hashlib.sha256(
        json.dumps(without_sha, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()

    with pytest.raises(PredatoryStrategyForbiddenError):
        build_mev_intelligence_report(
            now_ms=demo["now_ms"],
            radar_report=forged_radar,
            auction_outcomes=demo["auction_outcomes"],
            gas_sleeves=demo["gas_sleeves"],
            ltv_buckets=demo["ltv_buckets"],
        )


def test_unexcluded_predatory_tx_in_radar_analyzed_list_rejected_fail_closed() -> None:
    demo = build_demo_mev_intelligence_dataset()
    forged_radar = radar_to_dict(demo["radar_report"])
    for tx in forged_radar["analyzed_transactions"]:
        if tx["trigger_class"] == TRIGGER_FRONT_BACK_SANDWICH:
            tx["is_clean_legal"] = True
            tx["excluded_reason"] = None
    without_sha = {k: v for k, v in forged_radar.items() if k != "report_sha256"}
    forged_radar["report_sha256"] = hashlib.sha256(
        json.dumps(without_sha, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()

    with pytest.raises(PredatoryStrategyForbiddenError):
        build_mev_intelligence_report(
            now_ms=demo["now_ms"],
            radar_report=forged_radar,
            auction_outcomes=demo["auction_outcomes"],
            gas_sleeves=demo["gas_sleeves"],
            ltv_buckets=demo["ltv_buckets"],
        )


# ---------------------------------------------------------------------------
# 4. Online Contextual-Bandit Convergence, Ceilings & Drift Detection
# ---------------------------------------------------------------------------


def test_hard_ceiling_9500_bps_enforced_never_allows_9600_or_above() -> None:
    for illegal_cap in ("9501", "9600", "9900", "10000", D("9600")):
        with pytest.raises(MevIntelligenceInputError) as exc_info:
            ContextualAuctionBandit(max_bid_share_bps=illegal_cap)
        assert exc_info.value.reason_code == "max_bid_share_exceeds_hard_ceiling"

    with pytest.raises(MevIntelligenceInputError):
        ContextualAuctionBandit(arms_bps=["4500", "9600"])

    # Custom tighter max_bid_share_bps = 8750 strictly caps eligible arms
    bandit = ContextualAuctionBandit(max_bid_share_bps="8750", min_net_profit_usd="10")
    for _ in range(10):
        bandit.observe(
            chain="ethereum",
            protocol="aave_v3",
            builder="beaverbuild",
            bid_share_bps="8250",
            rival_bid_share_bps="8600",
            outcome=OUTCOME_OUTBID_BY_RIVAL,
            gross_usd="20000",
            gas_usd="25",
        )
    sched = bandit.build_schedules()[0]
    assert sched.recommended_bid_share_bps == D("8750")
    assert sched.recommended_bid_share_bps <= D("8750") < D("9600")


def test_online_bandit_learns_to_beat_80pct_rival_on_18k_whale_trades_blind() -> None:
    """Prove pure online UCB1 exploration (zero rival_bid_share_bps leak) converges to 8250 bps vs 80% rival."""
    bandit = ContextualAuctionBandit(max_bid_share_bps="9500", min_net_profit_usd="25")
    rival_bps = D("8000")  # 80% aggressive rival on $18k whale opportunities
    gross = D("18000")
    gas = D("15")

    chosen_arms: list[Decimal] = []
    for _ in range(36):
        decision = bandit.select_arm(
            chain="hyperevm",
            protocol="hyperlend",
            builder="hyperevm_canonical",
            gross_usd=gross,
            gas_usd=gas,
            explore=True,
        )
        assert decision.should_bid is True
        assert decision.recommended_bid_share_bps <= HARD_MAX_BID_SHARE_BPS
        assert decision.expected_net_profit_usd >= D("25")
        arm = decision.recommended_bid_share_bps
        chosen_arms.append(arm)
        outcome = OUTCOME_WON if arm > rival_bps else OUTCOME_OUTBID_BY_RIVAL
        # Blind observation: do NOT pass rival_bid_share_bps!
        bandit.observe(
            chain="hyperevm",
            protocol="hyperlend",
            builder="hyperevm_canonical",
            bid_share_bps=arm,
            outcome=outcome,
            gross_usd=gross,
            gas_usd=gas,
        )

    # Last 10 online pulls must lock onto optimal 8250 bps arm
    assert chosen_arms[-10:].count(D("8250")) >= 9
    sched = bandit.build_schedules()[0]
    assert sched.context.opportunity_size_bucket == BUCKET_WHALE_10K_50K
    assert sched.recommended_bid_share_bps == D("8250")
    assert sched.retained_if_won_usd == D("3150")  # (1 - 0.825) * 18000
    assert sched.expected_net_profit_usd >= D("25")
    # Static 50% (5000 bps) and static 2 gwei both lose 100% of 80%-contested whale trades ($0)
    assert sched.static_50pct_counterfactual_net_usd == D("0")
    assert sched.static_2gwei_counterfactual_net_usd == D("0")
    assert sched.recommended_counterfactual_net_usd == D("3150") * D(36)
    assert sched.incremental_vs_static_50pct_usd > D("100000")
    assert sched.incremental_vs_static_2gwei_usd > D("100000")
    assert sched.online_realized_net_usd > D("60000")


def test_bandit_shades_down_on_uncontested_trades_and_detects_overbidding_drift() -> None:
    outcomes = [
        {
            "chain": "hyperevm",
            "protocol": "hyperswap_v3",
            "builder": "hyperevm_canonical",
            "bid_share_bps": "9000",
            "outcome": OUTCOME_UNCONTESTED_WIN,
            "gross_usd": "4000",
            "gas_usd": "3",
            "timestamp_ms": DEMO_NOW_MS - 10_000,
        }
        for _ in range(12)
    ]
    schedules = optimize_bid_schedule(outcomes, now_ms=DEMO_NOW_MS)
    assert len(schedules) == 1
    s = schedules[0]
    assert s.uncontested_win_rate == D("1")
    assert s.recommended_bid_share_bps == D("4500")
    assert s.drift_status == DRIFT_OVERBIDDING
    # Shading from 9000 bps to 4500 bps saves 45% * $4,000 = $1,800/tx across 12 txs = $21,600
    assert s.shading_savings_usd == D("21600")
    # Beats static 50% (5000 bps) by 5% * $4,000 * 12 = $2,400, and beats static 2 gwei (<1000 bps reserve)
    assert s.incremental_vs_static_50pct_usd == D("2400")
    assert s.incremental_vs_static_2gwei_usd > D("20000")


def test_bandit_detects_outbid_starvation_when_over_60pct_whale_trades_lost() -> None:
    # 7 out of 10 $15k whale trades outbid (70% > 60%), without rival_bid_share_bps (blind starvation)
    outcomes = []
    for idx in range(10):
        outcomes.append(
            {
                "chain": "arbitrum",
                "protocol": "aave_v3",
                "builder": "sequencer_fcfs",
                "bid_share_bps": "5500",
                "outcome": OUTCOME_OUTBID_BY_RIVAL if idx < 7 else OUTCOME_WON,
                "gross_usd": "15000",
                "gas_usd": "2",
                "timestamp_ms": DEMO_NOW_MS - 5_000,
            }
        )
    s = optimize_bid_schedule(outcomes, now_ms=DEMO_NOW_MS)[0]
    assert s.whale_10k_count == 10
    assert s.whale_10k_outbid_count == 7
    assert s.whale_outbid_rate == D("0.7")
    assert s.drift_status == DRIFT_OUTBID_STARVATION
    assert s.recommended_bid_share_bps > D("5500")
    assert s.recommended_bid_share_bps <= HARD_MAX_BID_SHARE_BPS


def test_exact_decimal_expected_retained_formula_and_revert_abstention() -> None:
    bandit = ContextualAuctionBandit(
        max_bid_share_bps="9500",
        min_net_profit_usd="50",
        prior_win_alpha="1",
        prior_win_beta="1",
        prior_revert_alpha="0.10",
        prior_revert_beta="9.90",
    )
    # Check exact formula at T=0 prior: win_prob = 0.5, revert_prob = 0.01
    dec = bandit.select_arm(
        chain="ethereum",
        protocol="morpho_blue",
        builder="titan",
        gross_usd="1000",
        gas_usd="100",
        explore=False,
    )
    assert dec.recommended_bid_share_bps == D("4500")
    # E[net] = 0.5 * (1 - 0.45) * 1000 - 0.01 * 100 = 275 - 1 = 274
    assert dec.expected_net_profit_usd == D("274")

    # Now hammer the context with reverts and high gas burn so expected_net_profit_usd < min_net_profit_usd ($50)
    for _ in range(15):
        bandit.observe(
            chain="ethereum",
            protocol="morpho_blue",
            builder="titan",
            bid_share_bps="4500",
            outcome=OUTCOME_REVERTED,
            gross_usd="200",
            gas_usd="80",
        )
    sched = bandit.build_schedules()[0]
    assert sched.drift_status == DRIFT_REVERT_ELEVATED
    assert sched.should_bid is False
    assert sched.recommended_bid_share_bps == D("0")


def test_context_stratification_isolates_buckets_protocols_and_builders() -> None:
    assert classify_opportunity_size_bucket("500") == BUCKET_SMALL_LT_1K
    assert classify_opportunity_size_bucket("3500") == BUCKET_MEDIUM_1K_10K
    assert classify_opportunity_size_bucket("18000") == BUCKET_WHALE_10K_50K
    assert classify_opportunity_size_bucket("75000") == BUCKET_MEGA_50K_PLUS

    outcomes = [
        {
            "chain": "ethereum",
            "protocol": "fluid",
            "builder": "titan",
            "bid_share_bps": "8250",
            "rival_bid_share_bps": "8000",
            "outcome": OUTCOME_WON,
            "gross_usd": "20000",
            "gas_usd": "20",
        },
        {
            "chain": "ethereum",
            "protocol": "fluid",
            "builder": "beaverbuild",
            "bid_share_bps": "6500",
            "outcome": OUTCOME_UNCONTESTED_WIN,
            "gross_usd": "2000",
            "gas_usd": "20",
        },
    ]
    schedules = optimize_bid_schedule(outcomes, now_ms=DEMO_NOW_MS)
    assert len(schedules) == 2
    by_builder = {s.context.builder: s for s in schedules}
    assert by_builder["titan"].recommended_bid_share_bps == D("8250")
    assert by_builder["beaverbuild"].recommended_bid_share_bps == D("4500")


# ---------------------------------------------------------------------------
# 5. Cross-Chain Gas-Reserve & Capital ROI Allocator
# ---------------------------------------------------------------------------


def test_gas_reserve_allocator_covers_all_7_sleeves_exact_roi_and_protects_floors() -> None:
    demo = build_demo_mev_intelligence_dataset()
    plan = compute_gas_reserve_allocation(
        demo["gas_sleeves"],
        now_ms=DEMO_NOW_MS,
        advisory_top_up_budget_usd="200",
    )
    assert plan.advisory_only is True
    assert plan.auto_transfer_capable is False
    assert plan.owner_approval_required is True
    assert plan.all_floors_respected is True
    assert len(plan.recommendations) == 7
    assert {r.sleeve_name for r in plan.recommendations} == set(CANONICAL_FLEET_SLEEVES)
    assert {"HYPE", "SOL", "ETH", "SUI"}.issubset({r.native_gas_token for r in plan.recommendations})

    by_sleeve = {r.sleeve_name: r for r in plan.recommendations}
    assert by_sleeve[SLEEVE_SOLANA_KLEND].action == GAS_ACTION_TOP_UP_URGENT
    assert by_sleeve[SLEEVE_HYPEREVM_V3].action == GAS_ACTION_PRIORITIZE
    assert by_sleeve[SLEEVE_MORPHO_PRELIQ].action == GAS_ACTION_PRIORITIZE
    assert by_sleeve[SLEEVE_ETH_L2_FLUID_UNIV4].action == GAS_ACTION_STARVED_INVESTIGATE
    assert by_sleeve[SLEEVE_EVM_KEEPERS].action == GAS_ACTION_HOLD
    assert by_sleeve[SLEEVE_DEPEG_ORACLE_REBASE].action == GAS_ACTION_HOLD
    assert by_sleeve[SLEEVE_SUI_ZERO_CONTRACT].action == GAS_ACTION_HOLD

    # Verify exact 60-digit Decimal marginal ROI formula on HyperEVM V3
    hv3 = by_sleeve[SLEEVE_HYPEREVM_V3]
    with localcontext(engine._CTX):
        expected_avg = D("480") / D("420")
        expected_eff = D("480") / (D("480") + D("1.40"))
        expected_marg = expected_avg * (D("1") + D("0.18") * D("0.72")) * expected_eff
    assert hv3.marginal_hourly_roi_per_usd == expected_marg

    # Every sleeve strictly respects its minimum native gas floor
    for rec in plan.recommendations:
        assert rec.recommended_target_reserve_usd >= rec.min_gas_floor_usd
        assert rec.advisory_top_up_usd >= D("0")


def test_gas_reserve_allocator_rejects_invalid_ratios_and_zero_floor() -> None:
    valid_base = {
        "sleeve_name": SLEEVE_HYPEREVM_V3,
        "expected_hourly_net_usd": "100",
        "opportunity_starved_ratio": "0.10",
        "win_rate": "0.50",
        "avg_gas_burn_usd": "1",
        "current_gas_reserve_usd": "200",
        "min_gas_floor_usd": "80",
    }
    with pytest.raises(MevIntelligenceInputError):
        compute_gas_reserve_allocation([{**valid_base, "win_rate": "1.05"}], now_ms=DEMO_NOW_MS)
    with pytest.raises(MevIntelligenceInputError):
        compute_gas_reserve_allocation([{**valid_base, "opportunity_starved_ratio": "1.2"}], now_ms=DEMO_NOW_MS)
    with pytest.raises(MevIntelligenceInputError):
        compute_gas_reserve_allocation([{**valid_base, "min_gas_floor_usd": "0"}], now_ms=DEMO_NOW_MS)


# ---------------------------------------------------------------------------
# 6. Multi-Protocol Liquidation-Cascade Cliff Early-Warning Scorer
# ---------------------------------------------------------------------------


def test_liquidation_cascade_scorer_all_7_protocols_and_monotone_shocks() -> None:
    demo = build_demo_mev_intelligence_dataset()
    report = score_liquidation_cascade_cliffs(demo["ltv_buckets"], now_ms=DEMO_NOW_MS)

    assert report.bucket_count == 7
    assert [s.shock_bps for s in report.scenarios] == list(SHOCK_SCENARIOS_BPS)
    assert [s.shock_label for s in report.scenarios] == ["-2%", "-5%", "-10%", "-15%"]

    # Monotonicity: deeper shocks never reduce liquidatable debt or seizable bonus
    debts = [s.liquidatable_debt_usd for s in report.scenarios]
    bonuses = [s.seizable_bonus_usd for s in report.scenarios]
    assert debts == sorted(debts)
    assert debts[-1] > debts[0] > D("0")
    assert bonuses == sorted(bonuses)

    # At -15% shock, all 7 canonical lending protocols are represented
    s15 = report.scenarios[-1]
    protos_at_15 = {p.protocol for p in s15.protocol_breakdown}
    assert protos_at_15 == set(CANONICAL_LENDING_PROTOCOLS)

    for sc in report.scenarios:
        assert D("0") <= sc.apex_capture_usd <= sc.seizable_bonus_usd
        assert sc.cascade_severity in SEVERITY_ORDER

    assert len(report.bot_readiness_actions) == 4
    for action in report.bot_readiness_actions:
        assert "2x floor" in action.recommended_action


def test_liquidation_severity_escalates_with_volatility_and_insolvency_cap_holds() -> None:
    near_cliff_bucket = [
        {
            "protocol": PROTO_HYPERLEND,
            "chain": "hyperevm",
            "collateral_asset": "WHYPE",
            "debt_asset": "USDC",
            "current_ltv_bps": "8400",
            "liquidation_ltv_bps": "8500",
            "debt_usd": "1100000",
        }
    ]
    calm_vol = score_liquidation_cascade_cliffs(
        near_cliff_bucket,
        now_ms=DEMO_NOW_MS,
        asset_sigma_1h_bps={"WHYPE": "60"},
    )
    spike_vol = score_liquidation_cascade_cliffs(
        near_cliff_bucket,
        now_ms=DEMO_NOW_MS,
        asset_sigma_1h_bps={"WHYPE": "220"},
    )
    assert SEVERITY_ORDER[spike_vol.scenarios[0].cascade_severity] > SEVERITY_ORDER[calm_vol.scenarios[0].cascade_severity]
    assert spike_vol.scenarios[0].cascade_severity == SEVERITY_IMMINENT_WAVE

    # Deeply underwater bucket at -15% cannot seize more collateral than post-shock collateral value
    thin_col_bucket = [
        {
            "protocol": PROTO_FELIX,
            "chain": "hyperevm",
            "collateral_asset": "WHYPE",
            "debt_asset": "FEUSD",
            "current_ltv_bps": "8950",
            "liquidation_ltv_bps": "9000",
            "collateral_usd": "100000",
            "debt_usd": "89500",
            "liquidation_bonus_bps": "500",
        }
    ]
    res = score_liquidation_cascade_cliffs(thin_col_bucket, now_ms=DEMO_NOW_MS)
    s15 = res.scenarios[-1]  # Shocked collateral = $85,000 < $89,500 debt
    assert s15.liquidatable_debt_usd + s15.seizable_bonus_usd <= D("85000.000001")


# ---------------------------------------------------------------------------
# 7. Unified Report Sealing, Tamper Detection, Viewer Masking & CLI Roundtrip
# ---------------------------------------------------------------------------


def test_tampered_radar_sha256_and_unmasked_radar_rejected_fail_closed() -> None:
    demo = build_demo_mev_intelligence_dataset()
    radar_dict = radar_to_dict(demo["radar_report"])

    # 1. Single-character digest tamper
    bad_sha = dict(radar_dict)
    bad_sha["report_sha256"] = ("0" if radar_dict["report_sha256"][0] != "0" else "1") + radar_dict["report_sha256"][1:]
    with pytest.raises(TamperedRadarReportError):
        build_mev_intelligence_report(
            now_ms=demo["now_ms"],
            radar_report=bad_sha,
            auction_outcomes=demo["auction_outcomes"],
            gas_sleeves=demo["gas_sleeves"],
            ltv_buckets=demo["ltv_buckets"],
        )

    # 2. Mutated radar payload field with original digest
    mutated = json.loads(json.dumps(radar_dict))
    mutated["summary"]["clean_total_net_profit_usd"] = "999999999.000000"
    with pytest.raises(TamperedRadarReportError):
        build_mev_intelligence_report(
            now_ms=demo["now_ms"],
            radar_report=mutated,
            auction_outcomes=demo["auction_outcomes"],
            gas_sleeves=demo["gas_sleeves"],
            ltv_buckets=demo["ltv_buckets"],
        )

    # 3. Unquoted float in radar JSON string rejected fail-closed
    with pytest.raises(MevIntelligenceInputError):
        build_mev_intelligence_report(
            now_ms=demo["now_ms"],
            radar_report='{"schema":"apex.flashloan_radar.v1","bad_float":12.34}',
            auction_outcomes=demo["auction_outcomes"],
            gas_sleeves=demo["gas_sleeves"],
            ltv_buckets=demo["ltv_buckets"],
        )


def test_unified_report_seal_constant_time_verify_and_tamper_rejection() -> None:
    demo = build_demo_mev_intelligence_dataset()
    assert demo["intafaced_builder_address"] is None
    report = build_mev_intelligence_report(
        now_ms=demo["now_ms"],
        radar_report=demo["radar_report"],
        auction_outcomes=demo["auction_outcomes"],
        gas_sleeves=demo["gas_sleeves"],
        ltv_buckets=demo["ltv_buckets"],
        advisory_top_up_budget_usd="200",
        apex_trading_address=demo["apex_trading_address"],
        intafaced_builder_address=demo["intafaced_builder_address"],
    )

    json_str = export_mev_intelligence_json(report, indent=2)
    md_str = render_mev_intelligence_markdown(report)
    assert verify_mev_intelligence_json(json_str) is True
    assert verify_mev_intelligence_json(report_to_canonical_dict(report)) is True

    # Viewer-safe: zero unmasked 40-hex 0x addresses in JSON or Markdown
    assert re.search(r"0x[0-9a-fA-F]{40}", json_str) is None
    assert re.search(r"0x[0-9a-fA-F]{40}", md_str) is None
    assert TRIGGER_FRONT_BACK_SANDWICH not in json_str

    # Tamper 1: mutate a figure in JSON without updating digest
    tampered_val = json_str.replace('"8250.00"', '"7500.00"', 1)
    assert verify_mev_intelligence_json(tampered_val) is False

    # Tamper 2: flip live_order_capable to True and re-sign -> still rejected!
    d_bad_flag = report_to_canonical_dict(report)
    d_bad_flag["live_order_capable"] = True
    no_sha = {k: v for k, v in d_bad_flag.items() if k != "report_sha256"}
    d_bad_flag["report_sha256"] = hashlib.sha256(
        json.dumps(no_sha, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    assert verify_mev_intelligence_json(d_bad_flag) is False

    # Tamper 3: inject >= 9600 bps recommended bid share and re-sign -> rejected!
    d_bad_bps = json.loads(json_str)
    d_bad_bps["bandit_optimizer"]["schedules"][0]["recommended_bid_share_bps"] = "9600.00"
    no_sha_bps = {k: v for k, v in d_bad_bps.items() if k != "report_sha256"}
    d_bad_bps["report_sha256"] = hashlib.sha256(
        json.dumps(no_sha_bps, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    assert verify_mev_intelligence_json(d_bad_bps) is False

    # Tamper 4: inject unmasked 40-hex address and re-sign -> rejected!
    d_unmasked = json.loads(json_str)
    d_unmasked["plane_isolation"]["apex_trading_address"] = "0x111100000000000000000000000000000000aa11"
    no_sha_addr = {k: v for k, v in d_unmasked.items() if k != "report_sha256"}
    d_unmasked["report_sha256"] = hashlib.sha256(
        json.dumps(no_sha_addr, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    assert verify_mev_intelligence_json(d_unmasked) is False


def test_cli_demo_and_verify_roundtrip_deterministic(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out_json = tmp_path / "mev_intel.json"
    out_md = tmp_path / "mev_intel.md"

    rc1 = main(["--demo", "--now-ms", str(DEMO_NOW_MS), "--out-json", str(out_json), "--out-md", str(out_md)])
    stdout_1 = capsys.readouterr().out
    assert rc1 == 0
    assert out_json.is_file()
    assert out_md.is_file()
    assert verify_mev_intelligence_json(stdout_1) is True

    # Second run with identical --now-ms produces byte-for-byte identical output
    rc2 = main(["--demo", "--now-ms", str(DEMO_NOW_MS)])
    stdout_2 = capsys.readouterr().out
    assert rc2 == 0
    assert stdout_1 == stdout_2

    # CLI --verify succeeds on authentic file and returns exit code 1 on tampered file
    rc_ver_ok = main(["--verify", str(out_json)])
    ver_out_ok = json.loads(capsys.readouterr().out)
    assert rc_ver_ok == 0
    assert ver_out_ok["verified"] is True

    tampered_path = tmp_path / "tampered.json"
    tampered_path.write_text(out_json.read_text(encoding="utf-8").replace('"read_only": true', '"read_only": false'), encoding="utf-8")
    rc_ver_bad = main(["--verify", str(tampered_path)])
    ver_out_bad = json.loads(capsys.readouterr().out)
    assert rc_ver_bad == 1
    assert ver_out_bad["verified"] is False


def test_mask_address_reexport_handles_evm_solana_and_sui() -> None:
    assert mask_address("0xabcdef1234567890abcdef1234567890abcdef99") == "0xabcd...ef99"
    assert mask_address("WhirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc") == "Whir...tyCc"
    assert mask_address("0x1eabed720000000000000000000000000000ce75::pool::SUI_USDC") == "0x1eab...ce75::pool::SUI_USDC"
