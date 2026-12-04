"""Comprehensive pytest suite for Wave 31-E (Pure Lane A):
APEX Alpha-Genesis Meta-Engine & 7-Killer Institutional Pre-Mortem Adversary.
"""
from __future__ import annotations

import ast
import json
import re
from decimal import Decimal
from pathlib import Path

import pytest

from apex import alpha_genesis_meta_engine as ag
from apex.trials import REGISTRY_TRIALS

ROOT = Path(__file__).resolve().parents[1]
D = Decimal


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _make_seed(
    *,
    mechanism_id: str = "custom_seed_edge",
    title: str = "Custom Test Mechanism",
    desk_id: str = "DESK_03_FADE_SHOCKS",
    domain: str = ag.DOMAIN_CRYPTO_PERP,
    counterparty: str = "forced_market_participants",
    failure_mode: str = "NONE",
    gross_edge_bps_per_trade: Decimal = D("32.0"),
    baseline_taker_cost_bps_rt: Decimal = D("13.0"),
    observed_sharpe: Decimal | None = D("1.40"),
    observed_t_stat: Decimal | None = D("3.10"),
    annual_turnover_x: Decimal = D("40.0"),
    trades_per_year: int = 120,
    max_drawdown_pct: Decimal | None = D("9.0"),
    funding_carry_bps_per_trade: Decimal = D("2.0"),
    latency_sensitivity_ms: int = 600_000,
    hold_hours: Decimal = D("12.0"),
    summary: str = "Clean custom test mechanism for deterministic unit testing.",
    tags: tuple[str, ...] = ("custom_test",),
    uses_hip3_growth_mode: bool = False,
    is_atomic_single_tx: bool = False,
    causal_prefix_verified: bool = True,
    has_unopened_data_path: bool = True,
    parameter_dof: int = 2,
) -> ag.StrategyMechanismRecord:
    return ag.StrategyMechanismRecord(
        mechanism_id=mechanism_id,
        title=title,
        source_path="apex/strategies/custom_fixture.py",
        source_kind="master_strategy_seed",
        status="PAPER_RESEARCH",
        desk_id=desk_id,
        domain=domain,
        counterparty=counterparty,
        failure_mode=failure_mode,
        gross_edge_bps_per_trade=gross_edge_bps_per_trade,
        baseline_taker_cost_bps_rt=baseline_taker_cost_bps_rt,
        observed_sharpe=observed_sharpe,
        observed_t_stat=observed_t_stat,
        annual_turnover_x=annual_turnover_x,
        trades_per_year=trades_per_year,
        max_drawdown_pct=max_drawdown_pct,
        funding_carry_bps_per_trade=funding_carry_bps_per_trade,
        latency_sensitivity_ms=latency_sensitivity_ms,
        hold_hours=hold_hours,
        paper_shadow_only=True,
        live_order_capable=False,
        summary=summary,
        tags=tags,
        uses_hip3_growth_mode=uses_hip3_growth_mode,
        is_atomic_single_tx=is_atomic_single_tx,
        causal_prefix_verified=causal_prefix_verified,
        has_unopened_data_path=has_unopened_data_path,
        parameter_dof=parameter_dof,
    )


def _make_candidate(**overrides) -> ag.MetaEdgeCandidate:
    base_hl1 = ag.enforce_hard_line_1(name="Clean Test Edge", mechanism_text="Legal cross-venue carry edge")
    defaults = dict(
        candidate_id="test_cand_base",
        title="Clean Test Meta-Edge",
        operator=ag.OP_ORTHOGONAL_MULTI_DESK_COUPLING,
        seed_mechanism_id="seed_test",
        target_desk_id="DESK_09_WEATHER",
        partner_desk_id="DESK_02_CARRY",
        target_domain=ag.DOMAIN_PREDICTION_MARKET,
        counterparty="retail_bettors",
        mechanism_thesis="Clean legal orthogonal weather-carry test mechanism.",
        hard_line_1=base_hl1,
        gross_edge_bps_rt=D("90.0"),
        funding_bps_rt=D("0"),
        baseline_taker_cost_bps_rt=D("15.0"),
        trades_per_year=180,
        annual_turnover_x=D("40.0"),
        hold_hours=D("24.0"),
        latency_half_life_ms=1_800_000,
        expected_exec_latency_ms=1_000,
        base_depth_utilization=D("0.02"),
        expected_max_dd_pct=D("6.0"),
        uses_hip3_growth_mode=False,
        is_atomic_single_tx=False,
        is_maker_alo=False,
        has_unopened_data_path=True,
        causal_prefix_verified=True,
        reuses_peeked_holdout=False,
        crisis_beta_sensitivity=D("0.08"),
        crowding_moat_score=D("0.85"),
        parameter_dof=1,
        per_trade_vol_bps=D("85.0"),
        partner_sharpe=D("1.34"),
        run_red_team=False,
    )
    defaults.update(overrides)
    return ag._build_candidate(**defaults)


# ---------------------------------------------------------------------------
# 1. Constitutional Lane A, AST Purity & Trial Registry Lockstep
# ---------------------------------------------------------------------------
def test_lane_a_safety_flags_and_ast_purity():
    assert ag.PAPER_SHADOW_ONLY is True
    assert ag.LIVE_ORDER_CAPABLE is False
    assert ag.live_order_capable is False
    assert ag.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert ag.PROHIBITS_HARD_LINE_1 is True
    assert ag.CONTROL_CENTER_TARGET_VERSION == "21.12.0"
    assert ag.FIRM_TRIALS == REGISTRY_TRIALS
    assert sum(ag.PREMORTEM_KILLER_WEIGHTS.values(), D("0")) == D("1.00")

    src_path = ROOT / "apex" / "alpha_genesis_meta_engine.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
    forbidden_prefixes = ("apex.live", "ccxt", "web3", "eth_account", "hyperliquid", "solana", "solders")
    imported_trials = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden_prefixes), f"Forbidden import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(forbidden_prefixes), f"Forbidden import-from: {node.module}"
            if node.module == "apex.trials" and any(a.name == "REGISTRY_TRIALS" for a in node.names):
                imported_trials = True
        elif isinstance(node, ast.Call):
            fn = node.func
            fn_name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
            assert fn_name not in {"eval", "exec", "__import__", "import_module", "system", "popen"}
    assert imported_trials, "Module must import REGISTRY_TRIALS from apex.trials (GROUND_TRUTH §5)"


# ---------------------------------------------------------------------------
# 2. All 5 Operators + Deterministic Ranking Reproducibility
# ---------------------------------------------------------------------------
def test_all_five_operators_emit_and_reproduce_deterministically():
    inv = ag.scan_apex_strategy_universe(repo_root=ROOT, include_canonical_seeds=True)
    run_a = ag.synthesize_meta_opportunities(inv.seed_mechanisms, run_red_team=True)
    # Reverse input seed order — output must still be bit-for-bit identical!
    run_b = ag.synthesize_meta_opportunities(tuple(reversed(inv.seed_mechanisms)), run_red_team=True)

    assert len(run_a) >= 20
    emitted_ops = {c.operator for c in run_a}
    assert emitted_ops == set(ag.OPERATORS), f"Missing operators: {set(ag.OPERATORS) - emitted_ops}"

    assert [c.candidate_id for c in run_a] == [c.candidate_id for c in run_b]
    assert [c.candidate_sha256 for c in run_a] == [c.candidate_sha256 for c in run_b]
    assert [c.premortem.edge_survival_score for c in run_a] == [c.premortem.edge_survival_score for c in run_b]

    # Verify strict deterministic verdict + score ordering
    prio = {
        ag.VERDICT_PROMOTE_TO_REGISTERED_TRIAL: 4,
        ag.VERDICT_FIX_EXECUTION_FIRST: 3,
        ag.VERDICT_COUPLE_BEFORE_RETRY: 2,
        ag.VERDICT_PARK_NO_EDGE: 1,
    }
    for prev, cur in zip(run_a, run_a[1:]):
        assert prev.premortem is not None and cur.premortem is not None
        prev_key = (-prio[prev.premortem.verdict], -prev.premortem.edge_survival_score, -prev.net_edge_bps_rt, -prev.coupled_sharpe, prev.candidate_id)
        cur_key = (-prio[cur.premortem.verdict], -cur.premortem.edge_survival_score, -cur.net_edge_bps_rt, -cur.coupled_sharpe, cur.candidate_id)
        assert prev_key <= cur_key


def test_unknown_operator_fails_closed():
    with pytest.raises(ValueError, match="Unknown operator"):
        ag.synthesize_meta_opportunities([_make_seed()], operators=("FAKE_HALLUCINATED_OP",))


def test_inverse_operator_flips_gross_and_funding_but_never_inverts_costs():
    neg_seed = _make_seed(
        mechanism_id="custom_negative_t_strategy",
        title="Custom Negative-t Forced-Flow Signal",
        failure_mode="WRONG_SIGN_STRONG_T",
        gross_edge_bps_per_trade=D("-30.0"),
        funding_carry_bps_per_trade=D("-2.0"),
        baseline_taker_cost_bps_rt=D("13.0"),
        observed_t_stat=D("-4.20"),
    )
    out = ag.synthesize_meta_opportunities([neg_seed], operators=(ag.OP_INVERSE_COUNTERPARTY_MIRROR,))
    assert len(out) == 1
    c = out[0]
    assert c.operator == ag.OP_INVERSE_COUNTERPARTY_MIRROR
    assert c.gross_edge_bps_rt == D("30.0000")
    assert c.funding_bps_rt == D("2.0000")
    # Trading cost is STILL subtracted: 30 + 2 - 13 = +19.0000 bp (never +30 + 2 + 13!)
    assert c.execution_cost_bps_rt == D("13.0000")
    assert c.net_edge_bps_rt == D("19.0000")


def test_cross_domain_twin_operator_on_custom_tradfi_seed():
    tradfi_seed = _make_seed(
        mechanism_id="custom_tradfi_dispersion",
        title="TradFi Earnings Dispersion Flow",
        desk_id="DESK_08_SESSION",
        domain=ag.DOMAIN_TRADFI_EQUITY_RATES,
        gross_edge_bps_per_trade=D("28.0"),
        baseline_taker_cost_bps_rt=D("14.0"),
    )
    out = ag.synthesize_meta_opportunities([tradfi_seed], operators=(ag.OP_CROSS_DOMAIN_TWIN,))
    assert len(out) == 1
    assert out[0].operator == ag.OP_CROSS_DOMAIN_TWIN
    assert out[0].target_domain == ag.DOMAIN_HL_XYZ_BUILDER
    assert out[0].uses_hip3_growth_mode is True


def test_orthogonal_coupling_penalizes_correlation_overlap_and_uses_registry_trials():
    # High correlation (rho = 0.85) should be penalized vs orthogonal (rho = 0.00) and anti-correlated (rho = -0.35)
    sr_hi_corr, enb_hi = ag._compute_coupling_synergy(D("1.50"), D("1.50"), D("0.85"))
    sr_orth, enb_orth = ag._compute_coupling_synergy(D("1.50"), D("1.50"), D("0.00"))
    sr_anti, enb_anti = ag._compute_coupling_synergy(D("1.50"), D("1.50"), D("-0.35"))

    assert sr_anti > sr_orth > sr_hi_corr
    assert enb_orth > enb_hi
    assert enb_orth == D("2.0000")

    # DSR must import and scale monotonically with REGISTRY_TRIALS
    dsr_single = ag.compute_deflated_sharpe_prescreen(projected_sharpe=D("1.80"), sample_observations=365, trials=1)
    dsr_firm = ag.compute_deflated_sharpe_prescreen(projected_sharpe=D("1.80"), sample_observations=365)
    assert dsr_firm.registry_trials == REGISTRY_TRIALS
    assert dsr_firm.expected_max_sr_null > dsr_single.expected_max_sr_null
    assert dsr_firm.dsr_probability < dsr_single.dsr_probability


# ---------------------------------------------------------------------------
# 3. Hard Line 1 Rejection & Automatic Legal-Twin Flip
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "prohibited_name,prohibited_text,expected_cat,expected_twin_id",
    [
        (
            "L2 Spoofing Wall Bot",
            "Place fake orderbook walls and layering fake orders to push mid price.",
            ag.HL1_CAT_SPOOFING,
            "hl1_twin_l2_spoof_cancel_shield",
        ),
        (
            "Self Wash Volume Loop",
            "Generate fake volume via wash trading circular self-fills.",
            ag.HL1_CAT_WASH_VOLUME,
            "hl1_twin_h1_wash_radar_and_h3_real_mm",
        ),
        (
            "Bundled Launch Factory",
            "Creator-bundled wallet launch with hidden bundled wallets and coordinated dump on buyers.",
            ag.HL1_CAT_BUNDLED_DUMP,
            "hl1_twin_h2_bundler_exit_and_shield_c08",
        ),
        (
            "Mango Oracle Pusher",
            "Pushing the oracle price on a thin token to borrow inflated collateral.",
            ag.HL1_CAT_ORACLE_MANIPULATION,
            "hl1_twin_o4_manip_radar_and_o1_liquidator",
        ),
    ],
)
def test_hard_line_1_blocks_and_flips_all_four_prohibited_categories(
    prohibited_name, prohibited_text, expected_cat, expected_twin_id
):
    decision = ag.enforce_hard_line_1(name=prohibited_name, mechanism_text=prohibited_text)
    assert decision.blocked is True
    assert decision.violation_category == expected_cat
    assert decision.legal_twin_flipped is True
    assert decision.legal_twin_id == expected_twin_id

    # End-to-end synthesis must NEVER emit the prohibited strategy; ONLY its clean legal twin!
    bad_seed = _make_seed(
        mechanism_id=f"bad_{expected_cat.lower()}",
        title=prohibited_name,
        summary=prohibited_text,
        failure_mode="HARD_LINE_1_DECEPTION",
        tags=("prohibited",),
    )
    emitted = ag.synthesize_meta_opportunities([bad_seed], run_red_team=True)
    assert len(emitted) == 1
    twin = emitted[0]
    assert twin.operator == ag.OP_CLEANUP_BACKSTOP_TWIN
    assert twin.hard_line_1.blocked is True
    assert twin.hard_line_1.legal_twin_flipped is True
    assert expected_twin_id in twin.candidate_id
    # Confirm output twin text itself passes Hard Line 1 clean!
    recheck = ag.enforce_hard_line_1(name=twin.title, mechanism_text=twin.mechanism_thesis)
    assert recheck.blocked is False


def test_hard_line_1_allows_explicit_defensive_detection_mechanisms():
    clean = ag.enforce_hard_line_1(
        name="H1 Wash-Volume Radar & Short-the-Fake",
        mechanism_text="Detects wash trading circular loops and blacklists fake volume tokens to counter-trade.",
    )
    assert clean.blocked is False
    assert clean.legal_twin_flipped is False


# ---------------------------------------------------------------------------
# 4. Exact Decimal Maker / Cancel-Priority ALO / HIP-3 Growth-Mode / Spot-2x Math
# ---------------------------------------------------------------------------
def test_exact_decimal_maker_growth_mode_and_spot_2x_breakeven_flips():
    # Verify HIP-3 Growth Mode 90% discount constants are exact
    assert ag.HIP3_GROWTH_TAKER_BP == D("0.90")
    assert ag.HIP3_GROWTH_MAKER_BP == D("0.30")
    assert ag.SPOT_VOLUME_TIER_MULTIPLIER == D("2.0")

    # Case A: HIP-3 C256 Twins (16.5 bp gross + 0.2 bp funding vs 20.0 bp HIP-3 standard taker -> -3.30 bp loss)
    p_hip3 = ag.price_maker_fee_tier_reroute(
        gross_edge_bps_rt=D("16.5"),
        funding_bps_rt=D("0.2"),
        baseline_taker_cost_bps_rt=D("20.0"),
        maker_fill_prob=D("0.80"),
        raw_adverse_selection_per_side_bp=D("1.00"),
        hip3_eligible=True,
    )
    assert p_hip3.taker_net_bps_rt == D("-3.3000")
    assert p_hip3.breakeven_cost_bps_per_side == D("8.3500")
    # Exact manual check for HIP-3 Growth ALO:
    # cp_adv = 1.00 * 0.60 = 0.60; p_fill*(0.30 + 0.60) + 0.20*(0.90 + 1.00) = 0.72 + 0.38 = 1.10 bp/side -> 2.20 bp RT
    assert p_hip3.hip3_growth_alo_cost_bps_rt == D("2.2000")
    assert p_hip3.hip3_growth_alo_net_bps_rt == D("14.5000")
    assert p_hip3.recommended_route == "HIP3_GROWTH_MODE_CANCEL_PRIORITY_ALO"
    assert p_hip3.flipped_from_taker_loss is True
    assert p_hip3.recommended_2x_stress_net_bps_rt == D("12.3000")
    # Spot 2x credit saves exact half of $25M tier target = $12,500,000.00
    assert p_hip3.spot_volume_saved_by_2x_credit_usd == D("12500000.00")

    # Case B: Cost-rejected HL perp signal (4.0 bp gross vs 13.0 bp taker -> negative even at ALO base,
    # flips positive ONLY under Spot 2x top-tier maker rebate (-0.20 bp/side) with high fill prob!)
    p_spot2x = ag.price_maker_fee_tier_reroute(
        gross_edge_bps_rt=D("4.0"),
        funding_bps_rt=D("0"),
        baseline_taker_cost_bps_rt=D("13.0"),
        maker_fill_prob=D("0.92"),
        raw_adverse_selection_per_side_bp=D("0.50"),
        fallback_taker_cost_per_side_bp=D("6.50"),
        hip3_eligible=False,
    )
    # Base ALO side: 0.92*(1.5 + 0.30) + 0.08*6.50 = 1.656 + 0.52 = 2.176 -> RT 4.352 -> net -0.352
    assert p_spot2x.alo_base_effective_cost_bps_rt == D("4.3520")
    assert p_spot2x.alo_base_net_bps_rt == D("-0.3520")
    # Spot-2x Rebate side: 0.92*(-0.20 + 0.30) + 0.08*6.50 = 0.092 + 0.52 = 0.612 -> RT 1.224 -> net +2.776!
    assert p_spot2x.spot_2x_rebate_tier_cost_bps_rt == D("1.2240")
    assert p_spot2x.spot_2x_rebate_tier_net_bps_rt == D("2.7760")
    assert p_spot2x.recommended_route == "HL_SPOT_2X_TIER_REBATE_ALO"
    assert p_spot2x.flipped_from_taker_loss is True


def test_exact_decimal_rejects_binary_float_bool_nan_inf_fail_closed():
    with pytest.raises(ValueError, match="binary float rejected"):
        ag.price_maker_fee_tier_reroute(gross_edge_bps_rt=10.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ag.price_maker_fee_tier_reroute(gross_edge_bps_rt=D("NaN"))
    with pytest.raises(ValueError):
        ag.price_maker_fee_tier_reroute(gross_edge_bps_rt=D("Infinity"))
    with pytest.raises(ValueError):
        ag.price_maker_fee_tier_reroute(gross_edge_bps_rt=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ag.price_maker_fee_tier_reroute(gross_edge_bps_rt=D("10"), maker_fill_prob=D("1.5"))


# ---------------------------------------------------------------------------
# 5. All 7 Institutional Pre-Mortem Red-Team Killers & All 4 Verdicts
# ---------------------------------------------------------------------------
def test_premortem_killer_1_lookahead_leak_fatal_veto():
    leaky = _make_candidate(causal_prefix_verified=False)
    pm = ag.run_premortem_red_team(leaky)
    k1 = next(k for k in pm.killers if k.killer_id == ag.KILLER_LOOKAHEAD_LEAK)
    assert k1.severity == "FATAL"
    assert k1.passed is False
    assert k1.survival_score == D("0.00")
    assert ag.KILLER_LOOKAHEAD_LEAK in pm.fatal_killers
    assert pm.edge_survival_score <= D("25.00")
    assert pm.verdict == ag.VERDICT_PARK_NO_EDGE

    peeked = _make_candidate(reuses_peeked_holdout=True)
    pm2 = ag.run_premortem_red_team(peeked)
    assert ag.KILLER_LOOKAHEAD_LEAK in pm2.fatal_killers
    assert pm2.verdict == ag.VERDICT_PARK_NO_EDGE


def test_premortem_killer_2_latency_decay():
    # Ultra-fast alpha (half-life 150ms) executed over slow 900ms link -> 3x jitter = 2700ms -> 2^-18 ~ 0%
    slow = _make_candidate(
        gross_edge_bps_rt=D("40.0"),
        baseline_taker_cost_bps_rt=D("10.0"),
        latency_half_life_ms=150,
        expected_exec_latency_ms=900,
    )
    pm = ag.run_premortem_red_team(slow)
    k2 = next(k for k in pm.killers if k.killer_id == ag.KILLER_LATENCY_DECAY)
    assert k2.passed is False
    assert k2.severity == "SEVERE"
    assert k2.stressed_metric_value < D("0")
    assert pm.verdict in (ag.VERDICT_FIX_EXECUTION_FIRST, ag.VERDICT_PARK_NO_EDGE)


def test_premortem_killer_3_funding_borrow_flip_atomic_vs_unhedged_perp():
    atomic = _make_candidate(
        target_desk_id="DESK_05_LIQ_ORACLE",
        target_domain=ag.DOMAIN_SOLANA_EVM_ONCHAIN,
        gross_edge_bps_rt=D("200.0"),
        baseline_taker_cost_bps_rt=D("50.0"),
        hold_hours=D("0"),
        is_atomic_single_tx=True,
    )
    pm_atomic = ag.run_premortem_red_team(atomic)
    k3_atomic = next(k for k in pm_atomic.killers if k.killer_id == ag.KILLER_FUNDING_BORROW_FLIP)
    assert k3_atomic.passed is True
    assert k3_atomic.survival_score == D("98.00")

    fragile_perp = _make_candidate(
        target_desk_id="DESK_02_CARRY",
        partner_desk_id=None,
        target_domain=ag.DOMAIN_CRYPTO_PERP,
        gross_edge_bps_rt=D("16.0"),
        funding_bps_rt=D("6.0"),
        baseline_taker_cost_bps_rt=D("13.0"),
        hold_hours=D("24.0"),
    )
    pm_fragile = ag.run_premortem_red_team(fragile_perp)
    k3_frag = next(k for k in pm_fragile.killers if k.killer_id == ag.KILLER_FUNDING_BORROW_FLIP)
    assert k3_frag.passed is False
    assert k3_frag.severity == "SEVERE"
    assert k3_frag.stressed_metric_value < D("0")


def test_premortem_killer_4_fee_tier_shock_and_growth_sunset():
    # Edge that passes HIP-3 Growth Mode ALO (~2 bp RT) but dies under 10x standard sunset (9/3 bp)
    sunset_fragile = _make_candidate(
        target_domain=ag.DOMAIN_HL_XYZ_BUILDER,
        gross_edge_bps_rt=D("6.0"),
        funding_bps_rt=D("0"),
        baseline_taker_cost_bps_rt=D("20.0"),
        uses_hip3_growth_mode=True,
        is_maker_alo=True,
    )
    pm_sunset = ag.run_premortem_red_team(sunset_fragile)
    k4_sunset = next(k for k in pm_sunset.killers if k.killer_id == ag.KILLER_FEE_TIER_SHOCK)
    assert "HIP-3 Growth Mode 30d sunset risk" in k4_sunset.diagnosis
    assert k4_sunset.survival_score < D("65.00")

    # Edge that fails 2x execution cost stress outright
    cost_fragile = _make_candidate(
        gross_edge_bps_rt=D("18.0"),
        baseline_taker_cost_bps_rt=D("13.0"),
        is_maker_alo=False,
    )
    pm_cost = ag.run_premortem_red_team(cost_fragile)
    k4_cost = next(k for k in pm_cost.killers if k.killer_id == ag.KILLER_FEE_TIER_SHOCK)
    assert k4_cost.passed is False
    assert k4_cost.severity == "SEVERE"
    assert k4_cost.stressed_metric_value == D("-8.0000")


def test_premortem_killer_5_liquidity_vacuum_10x():
    # High depth utilization (0.25 -> 10x vacuum rho=2.5) blows out slippage
    illiquid = _make_candidate(
        target_domain=ag.DOMAIN_CRYPTO_PERP,
        gross_edge_bps_rt=D("30.0"),
        baseline_taker_cost_bps_rt=D("10.0"),
        base_depth_utilization=D("0.25"),
    )
    pm = ag.run_premortem_red_team(illiquid)
    k5 = next(k for k in pm.killers if k.killer_id == ag.KILLER_LIQUIDITY_VACUUM_10X)
    assert k5.passed is False
    assert k5.severity == "SEVERE"
    assert k5.stressed_metric_value < D("0")


def test_premortem_killer_6_crisis_correlation_to_1():
    high_beta = _make_candidate(
        target_desk_id="DESK_01_TREND",
        partner_desk_id=None,
        target_domain=ag.DOMAIN_CRYPTO_PERP,
        expected_max_dd_pct=D("20.0"),
        crisis_beta_sensitivity=D("0.85"),
    )
    pm = ag.run_premortem_red_team(high_beta)
    k6 = next(k for k in pm.killers if k.killer_id == ag.KILLER_CRISIS_CORRELATION_TO_1)
    assert k6.passed is False
    assert k6.severity == "SEVERE"
    assert k6.stressed_metric_value > D("25.0")
    assert pm.verdict == ag.VERDICT_COUPLE_BEFORE_RETRY


def test_premortem_killer_7_crowding_half_life_decay():
    overfit = _make_candidate(
        partner_desk_id=None,
        gross_edge_bps_rt=D("20.0"),
        baseline_taker_cost_bps_rt=D("12.0"),
        trades_per_year=24,
        parameter_dof=16,
        crowding_moat_score=D("0.05"),
        per_trade_vol_bps=D("140.0"),
    )
    pm = ag.run_premortem_red_team(overfit)
    k7 = next(k for k in pm.killers if k.killer_id == ag.KILLER_CROWDING_HALF_LIFE_DECAY)
    assert k7.passed is False
    assert k7.severity == "SEVERE"
    assert k7.stressed_metric_value < D("0.50")


def test_all_four_verdicts_and_clean_promote_case():
    strong = _make_candidate()
    pm_strong = ag.run_premortem_red_team(strong)
    assert pm_strong.verdict == ag.VERDICT_PROMOTE_TO_REGISTERED_TRIAL
    assert pm_strong.edge_survival_score >= D("72.00")
    assert pm_strong.passed_killers_count == 7
    assert len(pm_strong.killers) == 7
    assert tuple(k.killer_id for k in pm_strong.killers) == ag.PREMORTEM_KILLERS
    assert len(pm_strong.fix_playbook) >= 1

    # Pure execution failure -> FIX_EXECUTION_FIRST
    exec_only_fail = _make_candidate(
        gross_edge_bps_rt=D("19.0"),
        baseline_taker_cost_bps_rt=D("12.0"),
        is_maker_alo=False,
        trades_per_year=240,
        per_trade_vol_bps=D("50.0"),
        latency_half_life_ms=3_600_000,
    )
    pm_exec = ag.run_premortem_red_team(exec_only_fail)
    assert pm_exec.verdict == ag.VERDICT_FIX_EXECUTION_FIRST
    assert pm_exec.edge_survival_score < D("72.00")

    # Negative gross edge -> PARK_NO_EDGE
    dead = _make_candidate(gross_edge_bps_rt=D("-5.0"))
    pm_dead = ag.run_premortem_red_team(dead)
    assert pm_dead.verdict == ag.VERDICT_PARK_NO_EDGE
    assert pm_dead.edge_survival_score <= D("30.00")


# ---------------------------------------------------------------------------
# 6. Real Repo Scan Sanity & Viewer-Safe Zero-Secret Snapshot
# ---------------------------------------------------------------------------
def test_real_repo_scan_and_synthetic_repo_scan(tmp_path: Path):
    # Real checkout scan
    inv = ag.scan_apex_strategy_universe(repo_root=ROOT)
    assert inv.registry_trials == REGISTRY_TRIALS
    assert inv.strategy_module_count >= 50
    assert inv.fund_module_count >= 40
    assert inv.pending_doc_count >= 100
    assert inv.closed_registry_count >= 15
    assert inv.seed_mechanism_count >= 16
    assert len(inv.inventory_sha256) == 64

    # Idempotent re-scan
    inv2 = ag.scan_apex_strategy_universe(repo_root=ROOT)
    assert inv.inventory_sha256 == inv2.inventory_sha256

    # Synthetic minimal directory scan works cleanly without crashing
    (tmp_path / "apex" / "strategies").mkdir(parents=True)
    (tmp_path / "apex" / "strategies" / "toy_strat.py").write_text(
        '"""Toy funding carry strategy killed by taker cost."""\n'
        "PAPER_SHADOW_ONLY = True\nLIVE_ORDER_CAPABLE = False\n",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "pending").mkdir(parents=True)
    (tmp_path / "docs" / "pending" / "toy_trial.md").write_text(
        "# Toy Trial (Sharpe 1.25, t = -3.40)\nInverse candidate.\n",
        encoding="utf-8",
    )
    syn = ag.scan_apex_strategy_universe(repo_root=tmp_path, include_canonical_seeds=False)
    assert syn.strategy_module_count == 1
    assert syn.fund_module_count == 0
    assert syn.pending_doc_count == 1
    assert syn.seed_mechanism_count == 0
    toy_mod = next(r for r in syn.records if r.mechanism_id == "strategy_module__toy_strat")
    assert toy_mod.status == "COST_REJECTED"
    toy_doc = next(r for r in syn.records if r.mechanism_id == "pending_doc__toy_trial")
    assert toy_doc.observed_sharpe == D("1.25")
    assert toy_doc.observed_t_stat == D("-3.40")


def test_viewer_safe_zero_secret_snapshot_and_discoveries_report():
    snap1 = ag.build_alpha_genesis_snapshot(repo_root=ROOT, top_k=40)
    snap2 = ag.build_alpha_genesis_snapshot(repo_root=ROOT, top_k=40)

    assert snap1["schema"] == ag.SCHEMA
    assert snap1["target_control_center_version"] == "21.12.0"
    assert snap1["paper_shadow_only"] is True
    assert snap1["live_order_capable"] is False
    assert snap1["viewer_safe"] is True
    assert snap1["registry_trials"] == REGISTRY_TRIALS
    assert snap1["snapshot_sha256"] == snap2["snapshot_sha256"]
    assert snap1["operator_summary"]["hard_line_1_blocked_and_flipped_count"] == 4

    # Strict RFC-8259 JSON (no NaN/Infinity) and zero secrets/host paths
    raw = json.dumps(snap1, sort_keys=True, allow_nan=False)
    for forbidden in (
        r"\b0x[0-9a-fA-F]{40,64}\b",
        r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}",
        r"\bsk-[A-Za-z0-9_-]{16,}\b",
        r"\bgh[pousr]_[A-Za-z0-9]{16,}\b",
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----",
        r"[A-Za-z]:\\Users\\",
        r"/home/",
        r"/Users/",
    ):
        assert re.search(forbidden, raw) is None, f"Leaked forbidden pattern {forbidden}"

    # Verify secret/host-path guard fails closed if polluted
    with pytest.raises(ValueError, match="Viewer-safety invariant violated"):
        ag._assert_viewer_safe_payload({"leaked": "C:\\Users\\Alice\\secret.key"})
    with pytest.raises(ValueError, match="Viewer-safety invariant violated"):
        ag._assert_viewer_safe_payload({"wallet": "0x" + "ab" * 20})

    # Verify generated discoveries markdown matches live engine snapshot deterministically. Wave 62: the snapshot
    # hash covers every scanned module and docs/pending/*.md, so it is checked on the generator's own render of the
    # current disk; the committed copy (regenerate with `python -m apex.alpha_genesis_meta_engine --root . --top-k 40
    # --markdown-out docs/pending/alpha_genesis_wave31_discoveries.md`) is checked for shape and viewer safety.
    rendered = ag.render_discoveries_markdown(snap1)
    assert rendered == ag.render_discoveries_markdown(snap2)
    assert snap1["snapshot_sha256"] in rendered
    assert "PROMOTE_TO_REGISTERED_TRIAL" in rendered and "Hard Line 1" in rendered
    assert "C:\\Users\\" not in rendered
    report_path = ROOT / "docs" / "pending" / "alpha_genesis_wave31_discoveries.md"
    assert report_path.is_file(), "Generated discoveries report must exist in docs/pending/"
    report_text = report_path.read_text(encoding="utf-8")
    assert "snapshot_sha256" in report_text
    assert "PROMOTE_TO_REGISTERED_TRIAL" in report_text
    assert "Hard Line 1" in report_text
    assert "C:\\Users\\" not in report_text
