"""Wave 33-G: direct cross-fusion of the 5 Master Strategy Sub-Desks with the Wave 31-32 engines.

Covers all six owned sub-desk files: the WAVE33_DESK_FUSED flag, exact Decimal / integer math,
fail-closed NaN / Inf / float / bool / stale / future inputs, the Drift, Kamino-0bp, MT5-live, non-Jito
and O4 hard refusals, and unconditional reduce_only / HALT / FLATTEN immunity.
"""
from __future__ import annotations

import ast
import itertools
import sys
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D
from decimal import localcontext
from pathlib import Path

import pytest

import apex
import apex.meme_desk as meme_pkg
from apex.ground_truth import thermal_and_onchain as gt
from apex.liq_desk import cascade_and_radar as liq
from apex.meme_desk import copy_grad_rot as rot
from apex.meme_desk import sniper_engine as sniper
from apex.meme_shield import Authority, Instrument, Launch, ShieldSnapshot, Stamp
from apex.rates import usd_rate_map as rates
from apex.sessions import session_desk as sess

ROOT = Path(__file__).resolve().parents[1]
FUSED_FILES = {
    "apex/rates/usd_rate_map.py": rates,
    "apex/sessions/session_desk.py": sess,
    "apex/liq_desk/cascade_and_radar.py": liq,
    "apex/meme_desk/sniper_engine.py": sniper,
    "apex/meme_desk/copy_grad_rot.py": rot,
    "apex/ground_truth/thermal_and_onchain.py": gt,
}
REDUCTIONS = [dict(reduce_only=True), dict(action="HALT"), dict(action="flatten"), dict(action=" Reduce_Only ")]
NOW = 1_764_412_800_000


# --------------------------------------------------------------------------- module contract
@pytest.mark.parametrize("rel", sorted(FUSED_FILES))
def test_every_subdesk_is_fused_opt_in_and_paper_only(rel):
    mod = FUSED_FILES[rel]
    assert mod.WAVE33_DESK_FUSED is True
    assert callable(mod.apply_wave33_desk_fusion)
    assert mod.WAVE33_FUSION_SCHEMA.endswith("wave33g_fusion.v1")
    if rel.startswith("apex/meme_desk/"):
        assert meme_pkg.PAPER_SHADOW_ONLY is True and meme_pkg.LIVE_ORDER_CAPABLE is False
        assert meme_pkg.MEME_DESK_LIVE_ARMED is False
    else:
        assert mod.PAPER_SHADOW_ONLY is True and mod.LIVE_ORDER_CAPABLE is False
        assert mod.EXECUTION_MODE == "PAPER_SHADOW_ONLY"


@pytest.mark.parametrize("rel", sorted(FUSED_FILES))
def test_no_live_or_network_imports(rel):
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
    assert not [n for n in names if n == "apex.live" or n.startswith("apex.live.")]
    assert not [n for n in names if n.split(".")[0] in {"socket", "requests", "urllib", "http", "aiohttp", "websockets"}]


# --------------------------------------------------------------------------- 1. rates
def _leg(**kw):
    base = dict(leg_id="aave_usdc", protocol="aave_v3", base_yield_apr_pct="6.00", weight="0.5",
                utilization="0.92", kink_utilization="0.90", base_rate_apr_pct="0", slope1_apr_pct="4",
                slope2_apr_pct="60", depeg_sigma="0.002", effective_ltv="0", liquidation_ltv="0.80",
                ts_ms=NOW - 1_000, convexity_gamma="1")
    base.update(kw)
    return base


def _opt(strike, kind, bid, ask, style="EUROPEAN"):
    return rates.OptionLegQuote(strike=D(strike), option_type=kind, bid=D(bid), ask=D(ask),
                                fee_per_unit=D("0.02"), exercise_style=style, ts_ms=NOW - 5_000)


def _spx_box(style="EUROPEAN"):
    return rates.BoxSpreadQuote(
        quote_id="spx_box_3m", venue="cboe_spx", underlying="SPX", tenor_label="3m", dte_days=D("90"),
        k1=D("5500"), k2=D("6000"),
        call_k1=_opt("5500", "CALL", "420.10", "420.50", style), put_k1=_opt("5500", "PUT", "92.20", "92.60"),
        call_k2=_opt("6000", "CALL", "88.10", "88.50"), put_k2=_opt("6000", "PUT", "254.60", "255.00"),
        contract_multiplier=D("100"), available_notional_usd=D("5000000"), ts_ms=NOW - 5_000,
    )


def test_rates_exact_jump_rate_kink_convexity_and_yield_boost():
    out = rates.apply_wave33_desk_fusion(now_ms=NOW, tbill_apr_pct="4.20", box_mid_apr_pct="4.50",
                                         collateral_legs=[_leg()])
    leg = out["collateral_stacking"]["legs"][0]
    # u=0.92 above kink 0.90: excess 0.2 -> 0 + 4 + 60*0.2 + 1*60*0.04 = 18.4 %/yr
    assert leg["jump_rate_borrow_apr_pct"] == "18.400000"
    assert leg["kink_surcharge_apr_pct"] == "14.400000"
    assert leg["borrow_cost_apr_pct"] == "0.720000"           # 0 exposure + 0.05 * 14.4
    assert leg["tail_depeg_reserve_apr_pct"] == "0.100000"     # 0.10 * 5 * 0.002 * 100
    assert leg["effective_net_yield_apr_pct"] == "5.180000"
    assert out["collateral_stacking"]["yield_boost_bps_per_yr"] == "259.0000"
    assert out["action"] == "STACK_COLLATERAL" and out["r2_box_stress"]["regime"] == "NORMAL"
    below = rates.w33_jump_rate_borrow_apr_pct(D("0.45"), kink_utilization=D("0.90"), base_rate_apr_pct=D("1"),
                                               slope1_apr_pct=D("4"), slope2_apr_pct=D("60"), convexity_gamma=D("1"))
    assert below == D("3")                                      # 1 + 4 * 0.45 / 0.90


@pytest.mark.parametrize(("change", "reason"), [
    (dict(effective_ltv="0.79", liquidation_ltv="0.80"), "INSUFFICIENT_5SIGMA_DEPEG_BUFFER"),
    (dict(depeg_sigma="0.05"), "EXCESSIVE_5SIGMA_DEPEG_RISK"),
    (dict(utilization="0.95"), "UTILIZATION_LIQUIDITY_CRUNCH"),
    (dict(is_delta_neutral=False), "UNHEDGED_DIRECTIONAL_RISK"),
    (dict(base_yield_apr_pct="0.5"), "NON_POSITIVE_EFFECTIVE_NET_YIELD"),
])
def test_rates_collateral_gates_drop_legs_from_the_boost(change, reason):
    out = rates.apply_wave33_desk_fusion(now_ms=NOW, tbill_apr_pct="4.20", box_mid_apr_pct="4.50",
                                         collateral_legs=[_leg(**change)])
    leg = out["collateral_stacking"]["legs"][0]
    assert leg["eligible"] is False and reason in leg["reject_reasons"]
    assert out["collateral_stacking"]["yield_boost_bps_per_yr"] == "0.0000"
    assert out["action"] == "HOLD_IDLE_NO_ELIGIBLE_COLLATERAL"


@pytest.mark.parametrize(("box", "regime", "mult", "borrow"), [
    ("4.80", "ELEVATED", "0.75", True), ("5.20", "STRESS", "0.50", False), ("5.50", "CRISIS", "0.25", False),
])
def test_rates_r2_box_stress_broadcast_to_every_desk(box, regime, mult, borrow):
    levered = _leg(leg_id="morpho_loop", protocol="morpho_blue", borrow_exposure_ratio="0.10")
    out = rates.apply_wave33_desk_fusion(now_ms=NOW, tbill_apr_pct="4.20", box_mid_apr_pct=box,
                                         collateral_legs=[_leg(weight="0.4"), levered])
    cast = out["multi_desk_broadcast"]
    assert cast["regime"] == regime and cast["allow_new_borrowing"] is borrow
    assert set(cast["desk_multipliers"]) == {"rates", "sessions", "liq_desk", "meme_desk", "ground_truth"}
    assert set(cast["desk_multipliers"].values()) == {mult} == set(cast["sleeve_multipliers"].values())
    legs = {row["leg_id"]: row for row in out["collateral_stacking"]["legs"]}
    assert legs["aave_usdc"]["eligible"] is True
    assert ("R2_BOX_STRESS_BORROW_LOCK" in legs["morpho_loop"]["reject_reasons"]) is (not borrow)
    assert out["size_multiplier"] == mult


def test_rates_stress_threshold_boundaries_exact():
    at_100 = rates.apply_wave33_desk_fusion(now_ms=NOW, tbill_apr_pct="4.20", box_mid_apr_pct="5.20")
    at_130 = rates.apply_wave33_desk_fusion(now_ms=NOW, tbill_apr_pct="4.20", box_mid_apr_pct="5.50")
    assert at_100["r2_box_stress"]["box_over_tbill_bp"] == "100.0000" and at_100["action"] == "STRESS_DELEVER_BLOCK_NEW_BORROW"
    assert at_130["r2_box_stress"]["box_over_tbill_bp"] == "130.0000" and at_130["action"] == "CRISIS_DELEVER_LEND_INTO_SPIKE"
    assert at_130["multi_desk_broadcast"]["lend_into_spike"] is True


def test_rates_missing_benchmark_fails_closed():
    out = rates.apply_wave33_desk_fusion(now_ms=NOW, tbill_apr_pct=None, box_mid_apr_pct="4.5")
    assert out["action"] == "FAIL_CLOSED_NO_BENCHMARK"
    assert out["multi_desk_broadcast"]["allow_new_borrowing"] is False
    assert set(out["multi_desk_broadcast"]["desk_multipliers"].values()) == {"0.50"}


def test_rates_european_box_priced_and_most_stressed_rate_wins():
    priced = rates.price_european_box_spread(_spx_box(), now_ms=NOW)
    out = rates.apply_wave33_desk_fusion(now_ms=NOW, tbill_apr_pct="3.50", box_mid_apr_pct="4.00", box_quotes=[_spx_box()])
    assert out["box_quotes_priced"] == 1 and out["european_only_enforced"] is True
    assert D(out["stress_box_apr_pct"]) == priced.mid_apr_simple_pct.quantize(D("0.000001"))
    assert priced.mid_apr_simple_pct > D("4.00")
    assert out["r2_box_stress"]["regime"] == "STRESS"        # ~109 bp over a 3.50% T-bill


def test_rates_american_box_rejected():
    with pytest.raises(rates.AmericanOptionRejectedError):
        rates.apply_wave33_desk_fusion(now_ms=NOW, tbill_apr_pct="4.2", box_quotes=[_spx_box(style="AMERICAN")])


@pytest.mark.parametrize("protocol", ["drift", "drift_v2", "Drift-Protocol", rates.W33_DRIFT_PROGRAM_ID])
def test_rates_drift_hard_blocked(protocol):
    with pytest.raises(rates.RateDeskValidationError) as exc:
        rates.apply_wave33_desk_fusion(now_ms=NOW, tbill_apr_pct="4.2", collateral_legs=[_leg(protocol=protocol)])
    assert exc.value.code == "DRIFT_PROTOCOL_HARD_BLOCKED"


@pytest.mark.parametrize(("change", "code"), [
    (dict(base_yield_apr_pct=6.0), "FLOAT_INPUT_FORBIDDEN"),
    (dict(weight=True), "BOOL_NOT_ALLOWED"),
    (dict(utilization="NaN"), "NON_FINITE_NUMBER"),
    (dict(slope2_apr_pct="Infinity"), "NON_FINITE_NUMBER"),
    (dict(utilization="1.01"), "MAGNITUDE_EXCEEDED"),
    (dict(ts_ms=NOW + 1), "FUTURE_TIMESTAMP"),
    (dict(ts_ms=NOW - rates.DEFAULT_MAX_QUOTE_AGE_MS - 1), "STALE_QUOTE"),
    (dict(kink_utilization="1"), "INVALID_KINK"),
    (dict(is_delta_neutral="yes"), "BOOL_REQUIRED"),
])
def test_rates_fail_closed_inputs(change, code):
    with pytest.raises(rates.RateDeskValidationError) as exc:
        rates.apply_wave33_desk_fusion(now_ms=NOW, tbill_apr_pct="4.2", collateral_legs=[_leg(**change)])
    assert exc.value.code == code


def test_rates_weight_conservation_and_duplicates():
    with pytest.raises(rates.RateDeskValidationError) as exc:
        rates.apply_wave33_desk_fusion(now_ms=NOW, tbill_apr_pct="4.2",
                                       collateral_legs=[_leg(weight="0.6"), _leg(leg_id="b", weight="0.5")])
    assert exc.value.code == "WEIGHT_CONSERVATION_VIOLATED"
    with pytest.raises(rates.RateDeskValidationError) as exc:
        rates.apply_wave33_desk_fusion(now_ms=NOW, tbill_apr_pct="4.2", collateral_legs=[_leg(weight="0.1")] * 2)
    assert exc.value.code == "DUPLICATE_LEG_ID"


@pytest.mark.parametrize("intent", REDUCTIONS)
def test_rates_risk_reductions_never_blocked(intent):
    out = rates.apply_wave33_desk_fusion(now_ms=-1, tbill_apr_pct=float("nan"),
                                         collateral_legs=[_leg(protocol="drift")], **intent)
    assert out["risk_reduction_immune"] is True and out["blocked"] is False and out["size_multiplier"] == "1"
    with pytest.raises(rates.RateDeskValidationError):
        rates.apply_wave33_desk_fusion(now_ms=NOW, tbill_apr_pct="4.2", reduce_only="yes")


def test_rates_fusion_is_deterministic():
    a = rates.apply_wave33_desk_fusion(now_ms=NOW, tbill_apr_pct="4.2", box_mid_apr_pct="4.5", collateral_legs=[_leg()])
    b = rates.apply_wave33_desk_fusion(now_ms=NOW, tbill_apr_pct="4.2", box_mid_apr_pct="4.5", collateral_legs=[_leg()])
    c = rates.apply_wave33_desk_fusion(now_ms=NOW, tbill_apr_pct="4.2", box_mid_apr_pct="4.6", collateral_legs=[_leg()])
    assert a["fusion_sha256"] == b["fusion_sha256"] != c["fusion_sha256"]
    assert rates.evaluate_box_stress_gate(box_mid_apr_pct="4.5", tbill_apr_pct="4.2").per_sleeve_multipliers.keys() \
        == set(rates.DEFAULT_APEX_SLEEVES)   # legacy gate untouched


# --------------------------------------------------------------------------- 2. sessions
def _sess(**kw):
    base = dict(session="S1_OVERNIGHT", venue="hl_xyz", gross_edge_bp="10", now_ms=NOW, regime_state="STABLE",
                changepoint_prob="0.05", regime_ts_ms=NOW - 1_000)
    base.update(kw)
    return sess.apply_wave33_desk_fusion(**base)


def test_sessions_growth_mode_is_exactly_ninety_percent_off():
    assert sess.w33_session_fee_bp("hl_xyz", "GROWTH", "MAKER") == D("0.3") == sess.XYZ_STANDARD_MAKER_BP * D("0.1")
    assert sess.w33_session_fee_bp("hl_xyz", "GROWTH", "TAKER") == D("0.9") == sess.XYZ_STANDARD_TAKER_BP * D("0.1")
    assert sess.w33_session_fee_bp("hl_xyz", "STANDARD", "TAKER") == D("9.0")
    assert sess.w33_session_fee_bp("hyperliquid", "STANDARD", "MAKER") == D("1.5")
    assert sess.w33_session_fee_bp("mt5_demo", "STANDARD", "TAKER") == D("0")
    with pytest.raises(sess.SessionDeskValidationError) as exc:
        sess.w33_session_fee_bp("hyperliquid", "GROWTH", "MAKER")
    assert exc.value.code == "GROWTH_MODE_NOT_ON_CORE_PERPS"


def test_sessions_s1_overnight_exact_net_of_fee_breakeven():
    out = _sess(slippage_bp="0.25", funding_drag_bp="1.5", cancel_rtt_ms=30)
    # 0.3 + 0.3 maker fees + 2 * 0.25 slippage + 0 adverse (cancel priority) + 1.5 funding = 2.6 bp
    assert out["breakeven_gross_bp"] == "2.6000" and out["net_edge_bp"] == "7.4000"
    assert out["net_edge_at_2x_cost_bp"] == "4.8000" and out["growth_mode_savings_bp"] == "5.4000"
    assert out["action"] == "ENTER_SCALED" and out["size_multiplier"] == "1.0000"
    assert out["cancel_priority_protected"] is True


def test_sessions_s2_tug_of_war_charges_two_legs():
    out = _sess(session="S2_TUG_OF_WAR", gross_edge_bp="12", slippage_bp="0.5", funding_drag_bp="1.2",
                cancel_rtt_ms=25, regime_state="TRANSITION_WATCH", changepoint_prob="0.3", r2_desk_multiplier="0.75")
    assert out["legs_per_cycle"] == 2 and out["breakeven_gross_bp"] == "4.4000"
    assert out["growth_mode_savings_bp"] == "10.8000"
    assert out["bocpd"]["regime_multiplier"] == "0.7000" and out["size_multiplier"] == "0.5250"


def test_sessions_s3_crypto_core_perp_fees_and_cancel_priority_rtt_boundary():
    fast = _sess(session="S3_CRYPTO_SESSION", venue="hyperliquid", fee_tier="STANDARD", cancel_rtt_ms=40)
    slow = _sess(session="S3_CRYPTO_SESSION", venue="hyperliquid", fee_tier="STANDARD", cancel_rtt_ms=41)
    none = _sess(session="S3_CRYPTO_SESSION", venue="hyperliquid", fee_tier="STANDARD")
    assert fast["breakeven_gross_bp"] == "3.0000" and fast["cancel_priority_protected"] is True
    assert slow["breakeven_gross_bp"] == "5.0000" and slow["maker_adverse_stress_bp"] == "2.0000"
    assert none["cancel_priority_protected"] is False
    assert fast["growth_mode_savings_bp"] == "0.0000"
    with pytest.raises(sess.SessionDeskValidationError):
        _sess(session="S3_CRYPTO_SESSION", venue="mt5_demo", mt5_account_mode="DEMO")


@pytest.mark.parametrize(("state", "cp", "mult", "action"), [
    ("STABLE", "0.9", "1.0000", "ENTER_SCALED"),
    ("TRANSITION_WATCH", "0.2", "0.8000", "ENTER_SCALED"),
    ("TRANSITION_WATCH", "0.9", "0.5000", "ENTER_SCALED"),
    ("POST_SHOCK_STABILIZING", "0.1", "0.5000", "ENTER_SCALED"),
    ("CHANGEPOINT_TRIGGER", "0.99", "0.1500", "ENTER_SCALED"),
    ("UNDETERMINED", "0", "0", "BLOCKED_REGIME_UNDETERMINED"),
])
def test_sessions_bocpd_regime_break_scaling(state, cp, mult, action):
    out = _sess(regime_state=state, changepoint_prob=cp)
    assert out["action"] == action and out["size_multiplier"] == mult


@pytest.mark.parametrize(("gross", "action"), [("1.0", "NO_TRADE_BELOW_NET_BREAKEVEN"),
                                                 ("2.6", "NO_TRADE_BELOW_NET_BREAKEVEN"),
                                                 ("4.0", "LOG_ONLY_FAILS_DOUBLE_COST"),
                                                 ("5.21", "ENTER_SCALED")])
def test_sessions_pass_bar_requires_positive_net_at_double_cost(gross, action):
    out = _sess(gross_edge_bp=gross, slippage_bp="0.25", funding_drag_bp="1.5", cancel_rtt_ms=10)
    assert out["action"] == action
    assert (out["size_multiplier"] != "0") is (action == "ENTER_SCALED")


def test_sessions_r2_stress_multiplier_blocks_or_scales():
    assert _sess(r2_desk_multiplier="0")["action"] == "BLOCKED_R2_BOX_STRESS"
    with pytest.raises(sess.SessionDeskValidationError) as exc:
        _sess(r2_desk_multiplier="1.5")
    assert exc.value.code == "MULTIPLIER_OUT_OF_RANGE"


def test_sessions_mt5_demo_only_hard_guard():
    ok = _sess(venue="mt5_demo", mt5_account_mode="demo", mt5_server="ICMarketsSC-Demo", slippage_bp="0.8",
               entry_liquidity="TAKER", exit_liquidity="TAKER")
    assert ok["mt5_demo_only_enforced"] is True and ok["breakeven_gross_bp"] == "1.6000"   # spread only, no fee
    assert ok["cancel_priority_protected"] is False
    for kwargs in (dict(venue="mt5_demo", mt5_account_mode="LIVE"), dict(venue="mt5_demo"),
                   dict(venue="mt5_demo", mt5_account_mode="DEMO", mt5_server="ICMarketsSC-Live07"),
                   dict(venue="mt5_live", mt5_account_mode="DEMO"), dict(venue="MT5", mt5_account_mode="DEMO")):
        with pytest.raises(sess.SessionDeskValidationError) as exc:
            _sess(**kwargs)
        assert exc.value.code == "MT5_LIVE_BLOCKED"


@pytest.mark.parametrize(("change", "code"), [
    (dict(gross_edge_bp=10.0), "FLOAT_INPUT_FORBIDDEN"),
    (dict(slippage_bp=True), "BOOL_NOT_ALLOWED"),
    (dict(funding_drag_bp="NaN"), "NON_FINITE_NUMBER"),
    (dict(gross_edge_bp="-Infinity"), "NON_FINITE_NUMBER"),
    (dict(changepoint_prob="1.2"), "PROBABILITY_OUT_OF_RANGE"),
    (dict(regime_ts_ms=NOW + 1), "FUTURE_TIMESTAMP"),
    (dict(regime_ts_ms=NOW - sess.W33_DEFAULT_REGIME_MAX_AGE_MS - 1), "STALE_REGIME_ALERT"),
    (dict(cancel_rtt_ms=True), "INVALID_INT"),
    (dict(regime_state="CALM"), "INVALID_LABEL"),
    (dict(session="S9"), "INVALID_LABEL"),
])
def test_sessions_fail_closed_inputs(change, code):
    with pytest.raises(sess.SessionDeskValidationError) as exc:
        _sess(**change)
    assert exc.value.code == code


@pytest.mark.parametrize("intent", REDUCTIONS)
def test_sessions_risk_reductions_never_blocked(intent):
    out = sess.apply_wave33_desk_fusion(session="??", venue="mt5_live", gross_edge_bp=float("inf"), now_ms=0,
                                        regime_state="UNDETERMINED", changepoint_prob="NaN", regime_ts_ms=-5, **intent)
    assert out["risk_reduction_immune"] is True and out["blocked"] is False and out["size_multiplier"] == "1"


# --------------------------------------------------------------------------- 3. liq desk
COUNTS = [2, 3, 1, 2, 2, 12, 15, 20]


def test_liq_gamma_poisson_exact_posterior_and_acceleration():
    read = liq.w33_gamma_poisson_liq_intensity(COUNTS)
    assert read["posterior_shape"] == D(11) and read["posterior_rate"] == D(6)   # 1 + 10, 1 + 5 buckets
    assert read["predictive_mean_recent_sum"] == D("5.5")                         # 3 * 11 / 6
    assert read["predictive_var_recent_sum"] == D("8.25")                         # 5.5 + 9 * 11 / 36
    with localcontext(liq._CTX):
        assert read["acceleration_ratio"] == D(282) / D(33)                       # 47 * 6 / (3 * 11)
        assert read["z_score"] == (D(47) - D("5.5")) / D("8.25").sqrt()
    assert read["regime_state"] == "CHANGEPOINT_TRIGGER" and read["cascade_accelerating"] is True
    assert liq.w33_gamma_poisson_liq_intensity([2] * 8)["regime_state"] == "STABLE"
    watch = liq.w33_gamma_poisson_liq_intensity([100] * 10 + [125, 125, 125])     # z ~ 5.5 but only 1.37x
    assert watch["regime_state"] == "TRANSITION_WATCH" and watch["acceleration_ratio"] < D(2)


@pytest.mark.parametrize("counts", [[1, 2, True, 4, 5], [1, 2, 3.0, 4, 5], [1, -2, 3, 4, 5], [1, 2, 3, 4], "12345"])
def test_liq_intensity_fails_closed(counts):
    with pytest.raises(liq.LiqDeskValidationError):
        liq.w33_gamma_poisson_liq_intensity(counts)


def _bundle(**kw):
    base = dict(gross_edge_lamports=5_000_000, base_tip_lamports=400_000, priority_fee_lamports=50_000,
                base_fee_lamports=5_000, min_net_lamports=1_000_000, competing_bundles=2, submit_latency_ms=12,
                leader_is_jito=True, flash_provider="kamino", flash_principal_lamports=10_000_000_001)
    base.update(kw)
    return base


def test_liq_jito_bam_adaptive_tip_ev_exact_integers():
    ev = liq.w33_jito_bam_tip_ev(**_bundle())
    assert ev["adaptive_tip_lamports"] == 600_000            # ceil(400k * 150 / 100)
    assert ev["flash_fee_bps"] == D("1.0")                   # undecoded Kamino reserve: 1 bp, never 0
    assert ev["flash_fee_lamports"] == 1_000_001             # ceil(10_000_000_001 / 10_000)
    assert ev["net_lamports"] == 5_000_000 - 600_000 - 50_000 - 5_000 - 1_000_001
    assert ev["passed"] is True and ev["auction_window_ms"] == 20
    odd = liq.w33_jito_bam_tip_ev(**_bundle(base_tip_lamports=3, competing_bundles=1))
    assert odd["adaptive_tip_lamports"] == 4                 # ceil(3.75): tips round against us


@pytest.mark.parametrize(("change", "reason"), [
    (dict(leader_is_jito=False), "NON_JITO_LEADER_REFUSED"),
    (dict(submit_latency_ms=21), "MISSED_BAM_20MS_AUCTION_WINDOW"),
    (dict(competing_bundles=22), "ADAPTIVE_TIP_EXCEEDS_EDGE_SHARE"),          # 2.6M tip > 2.5M (50% of edge)
    (dict(min_net_lamports=3_344_999), "NET_EV_BELOW_HURDLE"),
])
def test_liq_jito_bam_hurdle_refusals(change, reason):
    ev = liq.w33_jito_bam_tip_ev(**_bundle(**change))
    assert ev["passed"] is False and reason in ev["reject_reasons"]
    assert liq.w33_jito_bam_tip_ev(**_bundle(submit_latency_ms=20, min_net_lamports=3_344_998))["passed"] is True


def test_liq_kamino_zero_bp_refused_unless_reserve_decoded():
    with pytest.raises(liq.LiqDeskValidationError, match="KAMINO_ZERO_FLASH_FEE_UNVERIFIED"):
        liq.w33_jito_bam_tip_ev(**_bundle(flash_fee_bps="0"))
    with pytest.raises(liq.LiqDeskValidationError, match="KAMINO_ZERO_FLASH_FEE_UNVERIFIED"):
        liq.w33_jito_bam_tip_ev(**_bundle(flash_provider="klend", flash_fee_bps=0))
    decoded = liq.w33_jito_bam_tip_ev(**_bundle(flash_fee_bps="0", kamino_reserve_decoded=True))
    assert decoded["flash_fee_lamports"] == 0
    with pytest.raises(liq.LiqDeskValidationError, match="flash_fee_bps is required"):
        liq.w33_jito_bam_tip_ev(**_bundle(flash_provider="marginfi_v2"))
    with pytest.raises(liq.LiqDeskValidationError, match="requires a flash_provider"):
        liq.w33_jito_bam_tip_ev(**_bundle(flash_provider=None))


@pytest.mark.parametrize("change", [dict(flash_provider="drift"), dict(flash_provider="Drift_V2", flash_fee_bps="0"),
                                    dict(gross_edge_lamports=5.0), dict(leader_is_jito=1), dict(base_tip_lamports=-1),
                                    dict(flash_fee_bps="NaN", flash_provider="aave_v3"), dict(kamino_reserve_decoded="no")])
def test_liq_jito_bam_fail_closed(change):
    with pytest.raises(liq.LiqDeskValidationError):
        liq.w33_jito_bam_tip_ev(**_bundle(**change))


def _liq(**kw):
    base = dict(now_ms=liq.SAMPLE_NOW_MS, coin="SOL", liq_counts=COUNTS, counts_ts_ms=liq.SAMPLE_NOW_MS - 500)
    base.update(kw)
    return liq.apply_wave33_desk_fusion(**base)


def test_liq_fusion_exports_coupling_11_veto_and_keeps_ride_chain():
    out = _liq(fade_side="SHORT", jito_bundle=_bundle())
    export = out["coupling_11_weekend_fade_veto_export"]
    assert export["consumer_sleeve"] == "weekend_fade" and export["veto"] is True
    assert export["reasons"] == ["GAMMA_POISSON_LIQ_INTENSITY_ACCELERATING"]
    assert out["sleeve_multipliers"] == {"o2_ride_chain": D(1), "weekend_fade": D(0), "o1_flash_liquidation": D(1)}
    assert out["action"] == "RIDE_ACCELERATING_CASCADE_VETO_FADE"
    assert out["jito_bam_tip_ev"]["passed"] is True
    calm = _liq(liq_counts=[2] * 8, fade_side="SHORT")
    assert calm["coupling_11_weekend_fade_veto_export"]["veto"] is False and calm["action"] == "MONITOR_CASCADE_INTENSITY"


def test_liq_fusion_folds_in_legacy_dense_cluster_veto():
    frames = liq.build_offline_sample_timeline()
    for frame, expect in ((frames[0], ["C244_RUNNING_INTO_DENSE_LONG_LIQ_CLUSTER"]), (frames[5], [])):
        liq_map = liq.build_hl_liquidation_map(frame["positions"], frame["market"], frame["now_ms"])
        out = liq.apply_wave33_desk_fusion(now_ms=frame["now_ms"], coin=frame["market"].coin, liq_counts=[2] * 8,
                                           counts_ts_ms=frame["now_ms"], fade_side="LONG", liq_map=liq_map,
                                           market=frame["market"])
        assert out["coupling_11_weekend_fade_veto_export"]["reasons"] == expect


def test_liq_o4_self_defence_zeroes_new_risk():
    out = _liq(o4_self_defence_veto=True, jito_bundle=_bundle())
    assert out["action"] == "O4_SELF_DEFENCE_NO_HOLD" and out["blocked"] is True
    assert set(out["sleeve_multipliers"].values()) == {D(0)} and out["size_multiplier"] == D(0)
    assert out["coupling_11_weekend_fade_veto_export"]["reasons"][0] == "O4_APEX_SELF_DEFENCE_NO_HOLD"


@pytest.mark.parametrize("change", [dict(coin="DRIFT"), dict(venue="drift_v2"), dict(counts_ts_ms=liq.SAMPLE_NOW_MS + 1),
                                    dict(counts_ts_ms=liq.SAMPLE_NOW_MS - 60_001), dict(o4_self_defence_veto=0),
                                    dict(fade_side="UP"), dict(jito_bundle={"gross": 1}),
                                    dict(fade_side="LONG", liq_map={"coin": "SOL"})])
def test_liq_fusion_fail_closed(change):
    with pytest.raises(liq.LiqDeskValidationError):
        _liq(**change)


@pytest.mark.parametrize("intent", REDUCTIONS)
def test_liq_risk_reductions_never_blocked(intent):
    out = liq.apply_wave33_desk_fusion(now_ms=0, coin="drift", liq_counts=[True], counts_ts_ms=-1,
                                       o4_self_defence_veto=True, **intent)
    assert out["risk_reduction_immune"] is True and out["blocked"] is False and out["size_multiplier"] == D(1)
    assert liq._sha256_canonical({k: v for k, v in out.items() if k != "fusion_sha256"}) == out["fusion_sha256"]


# --------------------------------------------------------------------------- 4. meme sniper
def _stamp(ms=0, slot=100):
    return Stamp(slot, 1_800_000_000_000 + ms, 0)


def _view(chain="solana", venue="pump.fun"):
    launch = Launch(_stamp(), "create-mint", "mint", "dev", D("100"), earlier_success=True,
                    metadata_quality=D(".9"), socials_present=True, chain=chain, venue=venue)
    return ShieldSnapshot(launch, _stamp(100), (Authority(_stamp(), "safe-auth", False, False, True),), complete=True)


def _signal(**kw):
    return sniper.plan_sniper(_view(**kw), tip_floor=sniper.TipFloor(_stamp(), "floor", D(".01")))


SHIELD = dict(mint_auth_revoked=True, freeze_auth_revoked=True, lp_burned_or_locked=True, top10_bps=2_000,
              dev_hold_bps=500, bundler_bps=100, liquidity_usd_cents=500_000, tax_bps=0, honeypot_flag=False,
              wash_flag=False)
JITO = dict(gross_edge_lamports=50_000_000, jito_tip_lamports=10_000_000, priority_fee_lamports=100_000,
            base_fee_lamports=5_000, min_net_lamports=1_000_000)


def _fuse(signal=None, **kw):
    base = dict(shield=SHIELD, jito=JITO, leader_is_jito=True, leader_slot=100)
    base.update(kw)
    return sniper.apply_wave33_desk_fusion(_signal() if signal is None else signal, **base)


def test_sniper_twin_constants_match_core_bridge_contract():
    from apex import core_bridge as cb
    assert (sniper.W33_MAX_TOP10_BPS, sniper.W33_MAX_DEV_HOLD_BPS, sniper.W33_MAX_BUNDLER_BPS,
            sniper.W33_MIN_LIQUIDITY_USD_CENTS, sniper.W33_MAX_TAX_BPS, sniper.W33_BPS_DENOM) == (
        cb.MAX_TOP10_BPS, cb.MAX_DEV_HOLD_BPS, cb.MAX_BUNDLER_BPS, cb.MIN_LIQUIDITY_USD_CENTS, cb.MAX_TAX_BPS, cb.BPS_DENOM)
    assert sniper.W33_FAIL_INVALID_INPUT == cb.FAIL_INVALID_INPUT and sniper.W33_JITO_EV_INVALID == cb.JITO_EV_INVALID
    assert cb.SPEED_STACK_CONTRACT_VERSION == 2


def test_sniper_meme_shield_twin_is_bit_exact_with_core_bridge():
    from apex import core_bridge as cb
    flags = [(True, True, True, False, False), (False, True, False, True, True), (True, 1, True, False, False)]
    amounts = itertools.product([0, 3_000, 3_001, 10_001], [2_000, 2_001], [1_000, 1_001, True],
                                [99_999, 100_000, 1.5], [500, 501, -1, 1 << 32])
    for (m, f, lp, hp, wash), (top, dev, bun, liq_c, tax) in itertools.product(flags, amounts):
        args = (m, f, lp, top, dev, bun, liq_c, tax, hp, wash)
        assert sniper.w33_meme_shield_twin(*args) == cb.fast_meme_shield_eval(*args), args


def test_sniper_jito_ev_twin_is_exact_with_core_bridge():
    from apex import core_bridge as cb
    for args in itertools.product([-5, 0, 10_000_000, 1 << 126, 2.0], [0, 10, -1], [0, 7, True], [5_000], [0, 9_999_985]):
        assert sniper.w33_jito_ev_twin(*args) == cb.fast_jito_ev_lamports(*args), args


def test_sniper_fusion_allows_clean_jito_entry():
    out = _fuse()
    assert out.allowed is True and out.action == "ENTER_SHADOW" and out.signal.strategy == "M1"
    assert out.jito_net_lamports == 39_895_000 and out.tip_budget_lamports == 11_500_000   # 0.0115 SOL
    assert out.shield_engine.startswith("core_bridge_") and out.jito_engine.startswith("core_bridge_")
    assert out.fusion_sha256 == _fuse().fusion_sha256 and out.paper_shadow_only and not out.live_order_capable


@pytest.mark.parametrize(("change", "reason"), [
    (dict(leader_is_jito=False), "NON_JITO_LEADER_REFUSED"),
    (dict(leader_slot=99), "LEADER_SLOT_OUTSIDE_ENTRY_WINDOW"),
    (dict(leader_slot=102), "LEADER_SLOT_OUTSIDE_ENTRY_WINDOW"),
    (dict(jito={**JITO, "min_net_lamports": 39_895_000}), "JITO_EV_BELOW_HURDLE"),
    (dict(jito={**JITO, "jito_tip_lamports": 11_500_001}), "TIP_ABOVE_SIGNAL_BUDGET"),
    (dict(jito={**JITO, "jito_tip_lamports": 1.0}), "JITO_EV_BELOW_HURDLE"),
])
def test_sniper_fusion_refusals(change, reason):
    out = _fuse(**change)
    assert out.allowed is False and out.signal is None and reason in out.reasons


def test_sniper_shield_fast_reject_names_failed_checks():
    out = _fuse(shield={**SHIELD, "top10_bps": 3_001, "honeypot_flag": True})
    assert out.allowed is False and out.reasons == ("MEME_SHIELD_FAST_REJECT",)
    assert out.shield_failed_checks == ("top10_concentration", "honeypot")
    bad = _fuse(shield={**SHIELD, "tax_bps": True})
    assert bad.shield_failed_checks == ("invalid_input",)


def test_sniper_graceful_exact_fallback_when_bridge_breaks(monkeypatch):
    from apex import core_bridge as cb
    reference = _fuse()
    monkeypatch.setattr(cb, "hot_path_status", lambda: (_ for _ in ()).throw(RuntimeError("broken wheel")))
    broken = _fuse()
    assert broken.shield_engine == broken.jito_engine == "local_exact_twin"
    assert (broken.allowed, broken.jito_net_lamports, broken.shield_mask) == (
        reference.allowed, reference.jito_net_lamports, reference.shield_mask)
    monkeypatch.delattr(apex, "core_bridge", raising=False)
    monkeypatch.setitem(sys.modules, "apex.core_bridge", None)
    missing = _fuse()
    assert missing.shield_engine == "local_exact_twin" and missing.allowed is True


def test_sniper_non_solana_launchpad_skips_jito():
    signal = _signal(chain="base", venue="zora")
    out = sniper.apply_wave33_desk_fusion(signal, shield=SHIELD)
    assert out.allowed is True and out.jito_engine is None and out.signal.strategy == "M7"
    with pytest.raises(ValueError, match="Solana entries only"):
        sniper.apply_wave33_desk_fusion(signal, shield=SHIELD, jito=JITO)


@pytest.mark.parametrize("change", [dict(venue_refs=("drift_v2",)), dict(venue_refs=(sniper.W33_DRIFT_PROGRAM_ID,)),
                                    dict(venue_refs="drift"), dict(leader_is_jito=1), dict(leader_slot=100.0),
                                    dict(shield={**SHIELD, "extra": 1}), dict(jito={"gross_edge_lamports": 1})])
def test_sniper_fusion_fail_closed(change):
    with pytest.raises(ValueError):
        _fuse(**change)


def test_sniper_strict_disarmed_assertion(monkeypatch):
    monkeypatch.setattr(meme_pkg, "MEME_DESK_LIVE_ARMED", True)
    with pytest.raises(RuntimeError, match="MEME_DESK_ARMED_REFUSED"):
        _fuse()
    assert _fuse(action="FLATTEN").allowed is True        # reductions still pass, even armed
    monkeypatch.setattr(meme_pkg, "MEME_DESK_LIVE_ARMED", False)
    monkeypatch.setattr(meme_pkg, "LIVE_ORDER_CAPABLE", True)
    with pytest.raises(RuntimeError, match="MEME_DESK_ARMED_REFUSED"):
        _fuse()


def test_sniper_no_signal_and_reductions():
    assert sniper.apply_wave33_desk_fusion(None, shield=SHIELD).action == "NO_SIGNAL"
    for intent in REDUCTIONS:
        out = sniper.apply_wave33_desk_fusion(None, shield={}, venue_refs=("drift",), **intent)
        assert out.allowed is True and out.risk_reduction_immune is True
    with pytest.raises(ValueError):
        sniper.apply_wave33_desk_fusion(None, shield=SHIELD, reduce_only=1)


# --------------------------------------------------------------------------- 5. copy / grad / rot
DECISION = _stamp(10_000, 120)


def _listing(active=True, asset="mint"):
    return rot.PerpListing(_stamp(), "hl", Instrument("hyperliquid", "hyperliquid", asset), active)


def _cluster(share="0.42", ms=1_000, asset="mint"):
    return rot.BubblemapCluster(_stamp(ms), "bubblemap", asset, D(share))


def _inflow(usd="400000", vol="2000000", role="TEAM", exchange="binance", ms=2_000, asset="mint"):
    return rot.TeamVcInflow(_stamp(ms), "g2", asset, role, exchange, D(usd), D(vol))


def _rot(**kw):
    base = dict(cluster=_cluster(), inflow=_inflow())
    base.update(kw)
    listing = base.pop("listing", _listing())
    return rot.apply_wave33_desk_fusion(DECISION, listing, **base)


def test_rot_coupling_12_confluence_emits_m5_short():
    out = _rot(delta_multiplier=D(".4"))
    assert out.allowed and out.action == "ENTER_ROT_SHORT_SHADOW" and out.coupling_12_confluence
    assert out.cluster_over_30pct and out.g2_team_vc_inflow and out.inflow_to_volume == D("0.2")
    short = out.rot_short
    assert (short.strategy, short.side, short.size_multiplier, short.stop_fraction, short.max_hold_ms) == (
        "M5", "short", D(".4"), D(".05"), 86_400_000)
    assert out.fusion_sha256 == _rot(delta_multiplier=D(".4")).fusion_sha256


@pytest.mark.parametrize(("kwargs", "pillar"), [
    (dict(cluster=_cluster("0.30")), "cluster"),                       # strictly above 30%
    (dict(inflow=_inflow(usd="249999.99", vol="1000000")), "g2"),
    (dict(inflow=_inflow(usd="250000", vol="5000001")), "g2"),
    (dict(inflow=_inflow(role="FOUNDATION")), "g2"),
    (dict(inflow=_inflow(exchange="uniswap")), "g2"),
])
def test_rot_single_pillar_is_not_confluence(kwargs, pillar):
    out = _rot(**kwargs)
    assert out.allowed is False and "NO_COUPLING_12_CONFLUENCE" in out.reasons
    assert (out.cluster_over_30pct if pillar == "cluster" else out.g2_team_vc_inflow) is False


def test_rot_g2_inflow_boundary_is_inclusive():
    out = _rot(inflow=_inflow(usd="250000", vol="5000000"))
    assert out.inflow_to_volume == D("0.05") and out.g2_team_vc_inflow and out.allowed


def test_rot_wallet_hit_rate_exponential_decay():
    half = rot.W33_WALLET_HALF_LIFE_MS
    decision = Stamp(200, 1_800_000_000_000 + half, 0)
    trades = (rot.FollowTrade(_stamp(), "old-win", "w", D("1"), 10, 0),
              rot.FollowTrade(Stamp(150, 1_800_000_000_000 + half, 0), "new-loss", "w", D("-1"), 10, 0),
              rot.FollowTrade(_stamp(), "other", "x", D("5"), 10, 0))
    rate, weight = rot.decayed_wallet_hit_rate(decision, trades, "w")
    assert weight == D("1.5") and rate == D("0.333333333333333333")      # 0.5 / (0.5 + 1)
    same_age = (rot.FollowTrade(_stamp(), "a", "w", D("1"), 1, 0), rot.FollowTrade(_stamp(), "b", "w", D("-1"), 1, 0))
    assert rot.decayed_wallet_hit_rate(DECISION, same_age, "w")[0] == D("0.5")
    assert rot.decayed_wallet_hit_rate(DECISION, same_age, "nobody") == (None, D(0))
    ok = _rot(copy_wallet="w", wallet_samples=same_age)
    assert ok.decayed_hit_rate == D("0.5") and ok.copy_size_multiplier == D("0.5")
    poor = _rot(copy_wallet="w", wallet_samples=same_age[1:])
    assert poor.decayed_hit_rate == D(0) and poor.copy_size_multiplier == D(0)
    with pytest.raises(ValueError, match="future"):
        rot.decayed_wallet_hit_rate(_stamp(), trades, "w")
    with pytest.raises(ValueError, match="duplicate"):
        rot.decayed_wallet_hit_rate(DECISION, same_age + same_age[:1], "w")


def test_rot_o4_manipulation_veto_blocks_new_hl_size():
    flagged = _rot(o4_self_defence_no_hold=True, copy_wallet="w",
                   wallet_samples=(rot.FollowTrade(_stamp(), "a", "w", D("1"), 1, 0),))
    assert flagged.allowed is False and flagged.action == "BLOCKED_O4" and flagged.rot_short is None
    assert flagged.o4_veto and flagged.copy_size_multiplier == D(0)
    listed = _rot(o4_vetoed_tokens=("JELLY", "mint"))
    assert listed.o4_veto and "O4_APEX_SELF_DEFENCE_NO_HOLD" in listed.reasons
    assert _rot(o4_vetoed_tokens=("JELLY",)).allowed is True


def test_rot_inactive_listing_is_not_traded():
    out = _rot(listing=_listing(active=False))
    assert out.allowed is False and out.reasons == ("HL_PERP_NOT_ACTIVE",)


@pytest.mark.parametrize("kwargs", [
    dict(cluster=_cluster(ms=20_000)),                                  # future evidence
    dict(inflow=_inflow(ms=10_001)),                                    # future by one millisecond
    dict(cluster=_cluster(asset="other")),
    dict(cluster=_cluster(share="1.01")),
    dict(cluster=rot.BubblemapCluster(_stamp(), "bm", "mint", D("NaN"))),
    dict(cluster=rot.BubblemapCluster(_stamp(), "bm", "mint", 0.42)),
    dict(inflow=_inflow(vol="0")),
    dict(inflow=_inflow(exchange="drift")),
    dict(listing=_listing(asset="DRIFT"), cluster=_cluster(asset="DRIFT"), inflow=_inflow(asset="DRIFT")),
    dict(o4_self_defence_no_hold=1),
    dict(o4_vetoed_tokens="mint"),
    dict(delta_multiplier=D(0)),
])
def test_rot_fail_closed(kwargs):
    with pytest.raises(ValueError):
        _rot(**kwargs)


def test_rot_stale_evidence_fails_closed():
    stale_decision = Stamp(500, 1_800_000_000_000 + 86_400_001 + 2_000, 0)
    with pytest.raises(ValueError, match="stale"):
        rot.apply_wave33_desk_fusion(stale_decision, _listing(), cluster=_cluster(ms=86_400_001 + 2_000), inflow=_inflow())


@pytest.mark.parametrize("intent", REDUCTIONS)
def test_rot_risk_reductions_never_blocked(intent):
    out = rot.apply_wave33_desk_fusion(DECISION, _listing(asset="DRIFT"), cluster=None, inflow=None,
                                       o4_self_defence_no_hold=True, **intent)
    assert out.allowed is True and out.risk_reduction_immune is True


# --------------------------------------------------------------------------- 6. ground truth
def _gt_report(base_ts=gt.SAMPLE_DECISION_TS_MS, site_venue=None):
    frame = gt.build_offline_sample_timeline(base_ts)[-1]
    kwargs = {k: v for k, v in frame.items() if k != "decision_ts_ms"}
    if site_venue is not None:
        kwargs["sites"] = [replace(site, venue=site_venue) for site in kwargs["sites"]]
    return frame["decision_ts_ms"], gt.evaluate_ground_truth_snapshot(frame["decision_ts_ms"], **kwargs)


def _quote(decision, **kw):
    base = dict(venue="polymarket", market_id="nyc-high-temp", source_is_public=True,
                feed_receipt_ts_ms=decision - 2_000, pm_book_receipt_ts_ms=decision - 500,
                pm_last_change_receipt_ts_ms=decision - 10_000, fair_prob="0.80", pm_best_bid="0.60",
                pm_best_ask="0.62", pm_fee_bps="100")
    base.update(kw)
    return base


def test_ground_truth_g2_m5_m10_confluence_score():
    decision, report = _gt_report()
    out = gt.apply_wave33_desk_fusion(decision, report=report)
    row = out["g2_m5_m10_confluence"]["ROTX"]
    unlock = report["g2_onchain_thermal"]["unlock_cex_inflows"]["signals"]["ROTX"]["severity_score"]
    assert row["m10_unlock_component"] == unlock and row["m5_cold_roof_component"] == D(1)
    assert row["confluence_score"] == (unlock + D(1)) / 2 and row["tier"] == "HIGH_CONVICTION"
    assert out["high_conviction_shorts"] == report["coupling_12_g2_x_m5_high_conviction_shorts"] == ["ROTX"]
    assert out["source_snapshot_sha256"] == report["snapshot_sha256"]
    assert out["fusion_sha256"] == gt.apply_wave33_desk_fusion(decision, report=report)["fusion_sha256"]


def test_ground_truth_h16_public_feed_latency_edge_exact():
    decision, report = _gt_report()
    out = gt.apply_wave33_desk_fusion(decision, report=report, h16_quotes=[_quote(decision)])
    edge = out["h16_public_feed_edges"][0]
    assert edge["book_stale_vs_public_feed"] is True and edge["latency_advantage_ms"] == 1_500
    assert edge["yes_edge_prob"] == D("0.80") - D("0.62") - D("0.62") * D("0.01")      # 0.1738 net of 1% fee
    assert edge["side"] == "BUY_YES" and edge["clock"] == "RECEIPT"
    no_side = gt.w33_h16_public_feed_edge(decision_ts_ms=decision, **_quote(decision, fair_prob="0.30"))
    assert no_side["side"] == "BUY_NO" and no_side["no_edge_prob"] == D("0.60") - D("0.30") - D("0.40") * D("0.01")
    repriced = gt.w33_h16_public_feed_edge(decision_ts_ms=decision, **_quote(decision, pm_last_change_receipt_ts_ms=decision - 1_000))
    assert repriced["book_stale_vs_public_feed"] is False and repriced["side"] == "NO_EDGE"
    assert repriced["latency_advantage_ms"] == 0


@pytest.mark.parametrize(("change", "exc"), [
    (dict(source_is_public=False), "H16_NON_PUBLIC_SOURCE_REFUSED"),
    (dict(source_is_public="yes"), "bool"),
    (dict(venue="betfair"), "H16 venue"),
    (dict(pm_best_bid="0.70"), "crossed"),
    (dict(fair_prob=0.8), "floats"),
    (dict(fair_prob="NaN"), "finite"),
    (dict(fair_prob="1.2"), r"\[0, 1\]"),
    (dict(pm_book_receipt_ts_ms=None), "exact int"),
    (dict(feed_receipt_ts_ms=1), "stale"),
    (dict(pm_book_receipt_ts_ms="NEXT_MS"), "future"),
    (dict(pm_last_change_receipt_ts_ms="NEXT_MS"), "after the book receipt"),
])
def test_ground_truth_h16_fail_closed(change, exc):
    decision, report = _gt_report()
    change = {k: (decision + 1 if v == "NEXT_MS" else v) for k, v in change.items()}
    with pytest.raises(gt.GroundTruthValidationError, match=exc):
        gt.apply_wave33_desk_fusion(decision, report=report, h16_quotes=[_quote(decision, **change)])


def test_ground_truth_coupling_15_g1_x_s1_overnight_alignment():
    decision, report = _gt_report()                                     # Sunday 00:00 New York (weekend)
    row = gt.apply_wave33_desk_fusion(decision, report=report)["coupling_15_g1_x_s1"]["AICLD"]
    assert row["s1_overnight_window_open"] is True and row["action"] == "ENTER_OVERNIGHT_S1_ALIGNED"
    monday = int(datetime(2026, 11, 30, 14, 30, tzinfo=timezone.utc).timestamp() * 1000)
    decision, report = _gt_report(monday)                               # 14:30 New York, cash session
    row = gt.apply_wave33_desk_fusion(decision, report=report)["coupling_15_g1_x_s1"]["AICLD"]
    assert row["s1_overnight_window_open"] is False and row["action"] == "WAIT_FOR_S1_OVERNIGHT_WINDOW"
    assert row["entry_now"] is False


def test_ground_truth_mt5_demo_only_and_calendar_fail_closed():
    decision, report = _gt_report(site_venue="mt5_demo")
    assert gt.apply_wave33_desk_fusion(decision, report=report, mt5_account_mode="DEMO")["coupling_15_g1_x_s1"]
    for mode in (None, "LIVE", "real", 1):
        with pytest.raises(gt.GroundTruthValidationError, match="MT5_LIVE_BLOCKED"):
            gt.apply_wave33_desk_fusion(decision, report=report, mt5_account_mode=mode)
    far = int(datetime(2028, 3, 6, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
    decision, report = _gt_report(far)
    with pytest.raises(gt.GroundTruthValidationError, match="NO_NYSE_CALENDAR"):
        gt.apply_wave33_desk_fusion(decision, report=report)


def test_ground_truth_report_must_verify_and_be_fresh():
    decision, report = _gt_report()
    tampered = {**report, "coupling_12_g2_x_m5_high_conviction_shorts": ["FAKE"]}
    with pytest.raises(gt.GroundTruthValidationError, match="verification failed"):
        gt.apply_wave33_desk_fusion(decision, report=tampered)
    with pytest.raises(gt.GroundTruthValidationError, match="stale"):
        gt.apply_wave33_desk_fusion(decision + gt.W33_REPORT_MAX_AGE_MS + 1, report=report)
    with pytest.raises(gt.PointInTimeViolationError):
        gt.apply_wave33_desk_fusion(decision - 1, report=report)
    with pytest.raises(gt.GroundTruthValidationError, match="must be a mapping without decision_ts_ms"):
        gt.apply_wave33_desk_fusion(decision, report=report, h16_quotes=[{"decision_ts_ms": decision}])


def test_ground_truth_r2_multiplier_caps_size():
    decision, report = _gt_report()
    stressed = gt.apply_wave33_desk_fusion(decision, report=report, r2_desk_multiplier="0.50")
    assert stressed["size_multiplier"] == D("0.50") and stressed["blocked"] is False
    assert gt.apply_wave33_desk_fusion(decision, report=report, r2_desk_multiplier=0)["blocked"] is True
    for bad in ("1.5", 0.5, True, "Infinity"):
        with pytest.raises(gt.GroundTruthValidationError):
            gt.apply_wave33_desk_fusion(decision, report=report, r2_desk_multiplier=bad)


@pytest.mark.parametrize("intent", REDUCTIONS)
def test_ground_truth_risk_reductions_never_blocked(intent):
    out = gt.apply_wave33_desk_fusion(-1, report={"tampered": True}, mt5_account_mode="LIVE", **intent)
    assert out["risk_reduction_immune"] is True and out["blocked"] is False and out["size_multiplier"] == D(1)


# --------------------------------------------------------------------------- cross-desk wiring
def test_r2_box_stress_broadcast_flows_into_session_and_ground_truth_sizing():
    stress = rates.apply_wave33_desk_fusion(now_ms=NOW, tbill_apr_pct="4.20", box_mid_apr_pct="5.20")
    desk = stress["multi_desk_broadcast"]["desk_multipliers"]
    session = _sess(cancel_rtt_ms=10, r2_desk_multiplier=desk["sessions"])
    assert session["size_multiplier"] == "0.5000" and session["action"] == "ENTER_SCALED"
    decision, report = _gt_report()
    ground = gt.apply_wave33_desk_fusion(decision, report=report, r2_desk_multiplier=desk["ground_truth"])
    assert ground["size_multiplier"] == D("0.50")
