"""Point-in-time research-overlay contracts for the Wave 33-F legacy engines."""

from decimal import Decimal as D
from hashlib import sha256
from importlib import import_module
import json

import pytest


NOW = 1_799_999_999_000
# An actual Friday 08:00 UTC expiry, independent of the machine time zone.
FRIDAY = 1_797_580_800_000

CASES = (
    pytest.param(
        "apex.strategies.builder_markets_super_engine",
        dict(
            growth_mode=True,
            post_only=True,
            cancel_priority=True,
            cancel_save_probability=D('.5'),
            other_cost_bp=D('.2'),
            adverse_markout_bp=D('2'),
            gross_edge_bp=D('4'),
            cascade_veto=False,
            box_stress_bp=D('60'),
        ),
        dict(
            fee_bp=D('.3'),
            net_edge_bp=D('2.5'),
            size_multiplier=D('.75'),
        ),
        [
            ("cascade_veto", True, "O2_CASCADE"),
            ("cancel_priority", False, "CANCEL_PRIORITY_REQUIRED"),
            ("growth_mode", 1, "INVALID_TELEMETRY"),
        ],
        "gross_edge_bp",
        id="builder_markets_super_engine",
    ),
    pytest.param(
        "apex.strategies.flashloan_arb",
        dict(
            provider='kamino',
            borrow_raw=10_001,
            flash_fee_sf=1,
            profit_before_fees_raw=15,
            failure_cost_raw=3,
            success_probability=D('.8'),
            bam_tip_raw=4,
        ),
        dict(
            flash_fee_raw=2,
            expected_value_raw=D('6.6'),
        ),
        [
            ("provider", "drift", "DRIFT_BLOCKED"),
            ("flash_fee_sf", 2**64 - 1, "RESERVE_DISABLED"),
            ("bam_tip_raw", 13, "NONPOSITIVE_BAM_EV"),
        ],
        "success_probability",
        id="flashloan_arb",
    ),
    pytest.param(
        "apex.strategies.founder_chassis_gold_stable_arb_engine",
        dict(
            account_mode='demo',
            gross_edge_bp=D('32'),
            depeg_sigma_bp=D('2'),
            r1_financing_annual_bp=D('365'),
            hold_hours=24,
            drift_veto=False,
            o4_veto=False,
        ),
        dict(
            depeg_buffer_bp=D('10'),
            financing_bp=D('1'),
            net_edge_bp=D('21'),
        ),
        [
            ("account_mode", "live", "MT5_DEMO_REQUIRED"),
            ("drift_veto", True, "DRIFT_BLOCKED"),
            ("o4_veto", True, "O4_VETO"),
        ],
        "depeg_sigma_bp",
        id="founder_chassis_gold_stable_arb_engine",
    ),
    pytest.param(
        "apex.strategies.funding_mechanics",
        dict(
            mechanism='H6',
            post_only=True,
            o4_veto=False,
            hl_next_settlement_ms=NOW+100,
            binance_next_settlement_ms=NOW+1000,
            hold_ms=500,
            hl_rate_bp=D('5'),
            binance_rate_bp=D('3'),
            maker_round_trip_bp=D('1.2'),
            hl_side=-1,
        ),
        dict(
            binance_rank_score_bp=D('3'),
            funding_edge_bp=D('3.8'),
            hl_settles=True,
            binance_settles=False,
        ),
        [
            ("post_only", False, "MAKER_ONLY"),
            ("o4_veto", True, "O4_VETO"),
            ("hold_ms", 1200, "SETTLEMENT_CLOCK"),
        ],
        "hl_rate_bp",
        id="funding_mechanics",
    ),
    pytest.param(
        "apex.strategies.hip3_corporate_action_guard",
        dict(
            overnight=True,
            macro_entropy=D('.2'),
            event_entropy=D('.3'),
            entropy_limit=D('.7'),
            o4_veto=False,
        ),
        dict(
            event_entropy=D('.3'),
        ),
        [
            ("overnight", False, "S1_SESSION"),
            ("macro_entropy", D('.7'), "ENTROPY_HALT"),
            ("o4_veto", True, "O4_VETO"),
        ],
        "event_entropy",
        id="hip3_corporate_action_guard",
    ),
    pytest.param(
        "apex.strategies.index_rebalance_xyz",
        dict(
            announced_ms=NOW-400,
            effective_ms=NOW+200,
            entry_window_ms=500,
            overnight=True,
            direction=1,
            flow_edge_bp=D('5.5'),
            overnight_drift_bp=D('.4'),
            other_round_trip_bp=D('1.2'),
            growth_mode=True,
            cascade_veto=False,
        ),
        dict(
            breakeven_bp=D('3'),
            net_edge_bp=D('2.9'),
        ),
        [
            ("announced_ms", NOW+1, "H11_CALENDAR"),
            ("growth_mode", False, "BELOW_BREAKEVEN"),
            ("cascade_veto", True, "O2_CASCADE"),
            ("overnight", False, "S1_SESSION"),
        ],
        "flow_edge_bp",
        id="index_rebalance_xyz",
    ),
    pytest.param(
        "apex.strategies.kalman_ecosystem_pairs_alpha",
        dict(
            break_probability=D('.05'),
            break_limit=D('.6'),
            conformal_width_bp=D('10'),
            target_width_bp=D('5'),
            desired_qty=D('-8'),
            opposing_qty=D('3'),
            o4_veto=False,
        ),
        dict(
            size_multiplier=D('.5'),
            cross_qty=D('3'),
            external_qty=D('-1'),
        ),
        [
            ("break_probability", D('.6'), "BOCPD_BREAK"),
            ("conformal_width_bp", D(0), "INVALID_TELEMETRY"),
            ("o4_veto", True, "O4_VETO"),
        ],
        "conformal_width_bp",
        id="kalman_ecosystem_pairs_alpha",
    ),
    pytest.param(
        "apex.strategies.l2_depth_maker_mm_super_engine",
        dict(
            markout_bp=dict.fromkeys((10,100,1000,10000,60000,300000,3600000), D('-1.2')),
            toxicity_limit_bp=D('2'),
            vpin=D('.25'),
            vpin_limit=D('.8'),
            kyle_lambda_bp_per_usd=D('.02'),
            signed_flow_usd=D('-100'),
            post_only=True,
            cancel_priority=True,
            cancel_save_probability=D('.5'),
        ),
        dict(
            free_cancel_option_bp=D('.60'),
            skew_bp=D('-.5'),
            worst_markout_bp=D('-1.2'),
        ),
        [
            ("markout_bp", {10: D(-1)}, "INVALID_TELEMETRY"),
            ("markout_bp", dict.fromkeys((10,100,1000,10000,60000,300000,3600000), D(-3)), "MARKOUT_TOXICITY"),
            ("vpin", D('.8'), "VPIN_TOXICITY"),
            ("post_only", False, "CANCEL_PRIORITY_REQUIRED"),
        ],
        "vpin",
        id="l2_depth_maker_mm_super_engine",
    ),
    pytest.param(
        "apex.strategies.low_turnover_blend",
        dict(
            entry_px=D('100'),
            mark_px=D('98'),
            atr=D('2.5'),
            side=1,
            btc_px=D('95'),
            btc_ma200=D('100'),
            box_stress_bp=D('60'),
            break_probability=D('.2'),
            desired_qty=D('10'),
            opposing_qty=D('1'),
        ),
        dict(
            stop_px=D('90'),
            size_multiplier=D('.40'),
            cross_qty=D('1'),
            external_qty=D('3'),
        ),
        [
            ("mark_px", D('90'), "ATR_STOP"),
            ("atr", D('0'), "INVALID_TELEMETRY"),
            ("break_probability", D('1'), "BOCPD_SHOCK"),
        ],
        "atr",
        id="low_turnover_blend",
    ),
    pytest.param(
        "apex.strategies.meme_listing_unlock_alpha",
        dict(
            mechanism='M10',
            shield_pass=True,
            bubblemap_share=D('.30'),
            team_exchange_inflow=D('100'),
            announced_ms=NOW-800,
            effective_ms=NOW+200,
            timing_window_ms=500,
        ),
        dict(
            signal_side=-1,
            event_offset_ms=200,
        ),
        [
            ("shield_pass", False, "MEME_SHIELD"),
            ("bubblemap_share", D('.30001'), "BUBBLEMAP_CONCENTRATION"),
            ("team_exchange_inflow", D(0), "G2_INFLOW_REQUIRED"),
            ("effective_ms", NOW-600, "M10_TIMING"),
        ],
        "bubblemap_share",
        id="meme_listing_unlock_alpha",
    ),
    pytest.param(
        "apex.strategies.microstructure_alpha",
        dict(
            clock='DOLLAR',
            dollar_volume=D('1000'),
            base_volume=D('2.5'),
            signed_tick_count=-8,
            bar_threshold=D('1000'),
            vpin=D('.2'),
            vpin_limit=D('.8'),
            post_only=True,
            cancel_priority=True,
            cancel_save_probability=D('.5'),
            fee_bp=D('1.25'),
            adverse_markout_bp=D('2.5'),
            gross_edge_bp=D('4'),
        ),
        dict(
            bar_ready=True,
            alo_cost_bp=D('2.50'),
            net_edge_bp=D('1.50'),
        ),
        [
            ("clock", "WALL", "INVALID_TELEMETRY"),
            ("vpin", D('.8'), "VPIN_TOXICITY"),
            ("dollar_volume", D('999'), "BAR_NOT_READY"),
            ("gross_edge_bp", D('2.5'), "ALO_COST_GATE"),
        ],
        "fee_bp",
        id="microstructure_alpha",
    ),
    pytest.param(
        "apex.strategies.onchain_defi_vrp_events_engine",
        dict(
            exercise_style='european',
            short_qty=D('2'),
            put_wing_qty=D('2'),
            call_wing_qty=D('2.5'),
            box_stress_bp=D('60'),
            macro_entropy=D('.1'),
            weather_entropy=D('.2'),
            entropy_limit=D('.8'),
            drift_veto=False,
            gross_vrp_bp=D('12.3'),
            hedge_cost_bp=D('3.2'),
        ),
        dict(
            net_vrp_bp=D('9.1'),
            size_multiplier=D('.75'),
        ),
        [
            ("exercise_style", "american", "EUROPEAN_ONLY"),
            ("put_wing_qty", D('1'), "UNCOVERED_WINGS"),
            ("weather_entropy", D('.8'), "ENTROPY_HALT"),
            ("box_stress_bp", D('100'), "R2_BOX_STRESS"),
            ("drift_veto", True, "DRIFT_BLOCKED"),
        ],
        "hedge_cost_bp",
        id="onchain_defi_vrp_events_engine",
    ),
    pytest.param(
        "apex.strategies.options_vol_surface",
        dict(
            expiry_ms=FRIDAY,
            pin_window_ms=3_600_000,
            spot_px=D('100'),
            pin_strike=D('100.02'),
            max_pin_distance_bp=D('3'),
            pin_open_interest=D('100'),
            min_open_interest=D('80'),
            box_stress_bp=D('60'),
            short_qty=D('2'),
            put_wing_qty=D('2'),
            call_wing_qty=D('2'),
            gross_vrp_bp=D('20.01'),
            wing_cost_bp=D('7.1'),
        ),
        dict(
            gamma_pin=True,
            pin_distance_bp=D('2'),
            net_vrp_bp=D('12.91'),
            size_multiplier=D('.75'),
        ),
        [
            ("expiry_ms", FRIDAY+86_400_000, "H12_EXPIRY"),
            ("put_wing_qty", D('1'), "UNCOVERED_WINGS"),
            ("pin_open_interest", D('79'), "H12_GAMMA_PIN"),
            ("box_stress_bp", D('100'), "R2_BOX_STRESS"),
        ],
        "wing_cost_bp",
        id="options_vol_surface",
    ),
    pytest.param(
        "apex.strategies.oracle_index_mark_arb",
        dict(
            now_ns=2_000_000_000,
            mark_received_ns=1_900_000_000,
            oracle_received_ns=1_800_000_000,
            max_lag_ns=200_000_000,
            oracle_px=D('100'),
            mark_px=D('100.013'),
            o4_veto=False,
            drift_veto=False,
        ),
        dict(
            oracle_lag_ns=100_000_000,
            mark_dislocation_bp=D('1.3'),
        ),
        [
            ("oracle_received_ns", 1_950_000_000, "O3_LAG"),
            ("oracle_received_ns", 1_000_000, "O3_LAG"),
            ("o4_veto", True, "O4_VETO"),
            ("drift_veto", True, "DRIFT_BLOCKED"),
        ],
        "oracle_px",
        id="oracle_index_mark_arb",
    ),
    pytest.param(
        "apex.strategies.prediction_market_arb",
        dict(
            noaa_probability=D('.65'),
            ecmwf_probability=D('.85'),
            noaa_weight=D('.25'),
            outcome='YES',
            ask_price=D('.65'),
            fee_per_contract=D('.02'),
            public_feed=True,
            published_ms=NOW-300,
            max_feed_delay_ms=400,
        ),
        dict(
            ensemble_probability=D('.8000'),
            net_edge_per_contract=D('.1300'),
        ),
        [
            ("public_feed", False, "H16_PUBLIC_FEED_REQUIRED"),
            ("published_ms", NOW-500, "H16_FEED_DELAY"),
            ("published_ms", NOW+1, "H16_FEED_DELAY"),
            ("ask_price", D('.78'), "NONPOSITIVE_EDGE"),
        ],
        "ask_price",
        id="prediction_market_arb",
    ),
    pytest.param(
        "apex.strategies.spot_perp_basis",
        dict(
            financing_annual_bp=D('550.5'),
            funding_benefit_annual_bp=D('751'),
            box_stress_bp=D('60'),
            spot_volume_14d_usd=D('100.25'),
            perp_volume_14d_usd=D('400.1'),
            carry_settlement_ms=NOW+100,
            hedge_settlement_ms=NOW+1000,
            hold_ms=500,
        ),
        dict(
            financing_spread_bp=D('200.5'),
            fee_tier_volume_usd=D('600.60'),
            hedge_settles=False,
            size_multiplier=D('.75'),
        ),
        [
            ("financing_annual_bp", D('551'), "R1_R2_FINANCING_SPREAD"),
            ("box_stress_bp", D('100'), "R2_BOX_STRESS"),
            ("hold_ms", 1000, "SETTLEMENT_CLOCK"),
        ],
        "financing_annual_bp",
        id="spot_perp_basis",
    ),
    pytest.param(
        "apex.strategies.synthetic_parity_arb",
        dict(
            option_styles=('european',)*4,
            box_side='BUY',
            strike_low=D('100'),
            strike_high=D('125.1'),
            premium_usd=D('23'),
            fees_usd=D('.2'),
            financing_cost_usd=D('.3'),
            box_stress_bp=D('60'),
            o4_veto=False,
            drift_veto=False,
        ),
        dict(
            box_payoff_usd=D('25.1'),
            net_parity_usd=D('1.6'),
            size_multiplier=D('.75'),
        ),
        [
            ("option_styles", ("european",)*3+("american",), "EUROPEAN_ONLY"),
            ("box_stress_bp", D('100'), "R2_BOX_STRESS"),
            ("o4_veto", True, "O4_VETO"),
            ("drift_veto", True, "DRIFT_BLOCKED"),
        ],
        "premium_usd",
        id="synthetic_parity_arb",
    ),
    pytest.param(
        "apex.strategies.twap_metaorder",
        dict(
            twap_start_ms=NOW-500,
            twap_end_ms=NOW+500,
            alpha_half_life_ms=500,
            twap_direction=1,
            fade_direction=-1,
            desired_qty=D('12'),
            opposing_qty=D('2.5'),
        ),
        dict(
            fade_veto=True,
            urgency=D('.5'),
            cross_qty=D('2.5'),
            external_qty=D('9.5'),
        ),
        [
            ("twap_end_ms", NOW, "TWAP_INACTIVE"),
            ("twap_start_ms", NOW+1, "TWAP_INACTIVE"),
            ("alpha_half_life_ms", 0, "INVALID_TELEMETRY"),
        ],
        "desired_qty",
        id="twap_metaorder",
    ),
    pytest.param(
        "apex.gold_sar.engine",
        dict(
            account_mode='demo',
            entry_px=D('100'),
            mark_px=D('105'),
            side=-1,
            atr=D('2.5'),
            s1_aligned=True,
            s2_aligned=True,
            box_stress_bp=D('130'),
        ),
        dict(
            stop_px=D('110'),
            size_multiplier=D('.25'),
        ),
        [
            ("account_mode", "live", "MT5_DEMO_REQUIRED"),
            ("s2_aligned", False, "SESSION_ALIGNMENT"),
            ("mark_px", D('110'), "ATR_STOP"),
        ],
        "atr",
        id="gold_sar",
    ),
)

@pytest.fixture(params=[pytest.param(case.values, id=case.id) for case in CASES])
def case(request):
    module_name, inputs, expected, vetoes, numeric_key = request.param
    module = import_module(module_name)
    now_ms = FRIDAY - 1_000 if module_name.endswith(".options_vol_surface") else NOW
    return module, {"observed_at_ms": now_ms - 100, **inputs}, now_ms, expected, vetoes, numeric_key


def _overlay(case, **changes):
    module, data, now_ms, *_ = case
    return module.apply_wave33_infra_overlay({**data, **changes}, now_ms=now_ms)


def test_native_shadow_overlay(case):
    module, _, _, expected, _, _ = case
    assert module.WAVE33_INFRA_UPGRADED is True
    assert module.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert module.PAPER_SHADOW_ONLY is True
    assert module.LIVE_ORDER_CAPABLE is False
    if hasattr(module, "__all__"):
        assert {"WAVE33_INFRA_UPGRADED", "apply_wave33_infra_overlay"} <= set(module.__all__)
    result = _overlay(case)
    assert result["allowed"] is True
    for key, value in expected.items():
        assert type(result[key]) is type(value)
        assert result[key] == value


def test_domain_vetoes(case):
    for key, value, reason in case[4]:
        decision = _overlay(case, **{key: value})
        assert decision["allowed"] is False, (key, decision)
        assert decision["reason"] == reason, (key, decision)


@pytest.mark.parametrize("bad", [D("NaN"), D("sNaN"), D("Infinity"), D("-Infinity"), float("nan"), float("inf"), True, None])
def test_invalid_numeric_telemetry_fails_closed(case, bad):
    assert _overlay(case, **{case[5]: bad}) == {"allowed": False, "reason": "INVALID_TELEMETRY"}


@pytest.mark.parametrize("skew", [-5001, 1, True, None])
def test_stale_future_and_invalid_timestamps(case, skew):
    ts = skew if skew is True or skew is None else case[2] + skew
    assert _overlay(case, observed_at_ms=ts) == {"allowed": False, "reason": "STALE_TELEMETRY"}


@pytest.mark.parametrize("intent", [{"reduce_only": True}, {"action": "HALT"}, {"action": "FLATTEN"}])
def test_reductions_bypass_missing_and_invalid_inputs(case, intent):
    module = case[0]
    result = module.apply_wave33_infra_overlay(None, now_ms=None, max_age_ms=-1, **intent)
    assert result == {"allowed": True, "reason": "RISK_REDUCTION"}


@pytest.mark.parametrize("intent", [{"reduce_only": 1}, {"action": True}, {"action": "unknown"}])
def test_only_explicit_risk_reductions_bypass_validation(case, intent):
    module, data, now_ms, *_ = case
    result = module.apply_wave33_infra_overlay(data, now_ms=now_ms, **intent)
    assert result == {"allowed": False, "reason": "INVALID_INTENT"}


@pytest.mark.parametrize("index, changes, expected", [
    (0, {"post_only": False, "growth_mode": False, "gross_edge_bp": D(12)},
     {"allowed": True, "fee_bp": D(9), "cancel_option_bp": D(0)}),
    (1, {"provider": "solana_kamino", "bam_tip_raw": 12},
     {"allowed": True, "expected_value_raw": D(".2"), "max_profitable_tip_raw": 12}),
    (1, {"flash_fee_sf": 2**60 // 2, "borrow_raw": 11},
     {"allowed": True, "flash_fee_raw": 6}),
    (1, {"flash_fee_sf": 0}, {"allowed": False, "reason": "INVALID_RESERVE_FEE"}),
    (1, {"borrow_raw": 2**64 - 1}, {"allowed": False, "reason": "REPAYMENT_OVERFLOW"}),
    (3, {"mechanism": "H5", "hold_ms": 1_200},
     {"allowed": True, "binance_settles": True, "funding_edge_bp": D(".8")}),
    (3, {"mechanism": "H7", "hl_cap_bp": D(50), "previous_hl_rate_bp": D(50)},
     {"allowed": True, "funding_edge_bp": D("3.8")}),
    (3, {"mechanism": "H7", "hl_cap_bp": D(50), "previous_hl_rate_bp": D(49)},
     {"allowed": False, "reason": "H7_CAP_RELEASE"}),
    (7, {"markout_bp": dict.fromkeys((10, 100, 1000, 10000, 60000, 300000, 3600000), D(".1"))},
     {"allowed": True, "free_cancel_option_bp": D(0)}),
    (9, {"mechanism": "M8", "announced_ms": NOW - 200, "team_exchange_inflow": None},
     {"allowed": True, "signal_side": 1}),
    (9, {"mechanism": "M8"}, {"allowed": False, "reason": "M8_TIMING"}),
    (10, {"clock": "VOLUME", "bar_threshold": D("2.5")}, {"allowed": True, "bar_ready": True}),
    (10, {"clock": "TIB", "bar_threshold": D(8)}, {"allowed": True, "bar_ready": True}),
    (13, {"mark_received_ns": 2_000_000_001}, {"allowed": False, "reason": "O3_LAG"}),
    (14, {"noaa_probability": D(".5"), "ecmwf_probability": D(".5"), "ask_price": D(".24"),
          "outcome": "NO"}, {"allowed": True, "event_entropy": D(1), "net_edge_per_contract": D(".24")}),
    (15, {"hedge_settlement_ms": NOW + 100}, {"allowed": True, "hedge_settles": True}),
    (16, {"box_side": "SELL", "premium_usd": D("27.2")}, {"allowed": True, "net_parity_usd": D("1.6")}),
    (17, {"desired_qty": D(1), "fade_direction": 1}, {"allowed": True, "fade_veto": False, "external_qty": D(0)}),
    (17, {"completion_received_ms": NOW - 150}, {"allowed": False, "reason": "TWAP_INACTIVE", "fade_veto": False}),
    (17, {"completion_received_ms": NOW - 50}, {"allowed": False, "reason": "INVALID_TELEMETRY"}),
])
def test_alternate_mechanism_paths(index, changes, expected):
    module_name, inputs, *_ = CASES[index].values
    overlay = import_module(module_name).apply_wave33_infra_overlay
    result = overlay({"observed_at_ms": NOW - 100, **inputs, **changes}, now_ms=NOW)
    assert {key: result[key] for key in expected} == expected


def test_future_snapshot_mutation_preserves_prefix_sha256(case):
    module, inputs, now_ms, *_ = case
    overlay = module.apply_wave33_infra_overlay
    observed_at = inputs["observed_at_ms"]
    future = {**inputs, "observed_at_ms": now_ms + 1_000}
    shocked_future = {**future, case[5]: D("sNaN")}

    def digest(frames):
        prefix = [
            overlay(snapshot, now_ms=now_ms)
            for snapshot in frames
            if snapshot["observed_at_ms"] <= now_ms
        ]
        return sha256(json.dumps(prefix, sort_keys=True, default=str).encode()).hexdigest()

    assert observed_at <= now_ms
    assert digest([inputs, future]) == digest([shocked_future, inputs])
