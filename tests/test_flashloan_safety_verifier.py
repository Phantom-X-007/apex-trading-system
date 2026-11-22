"""Comprehensive offline deterministic test suite for apex/strategies/flashloan_safety_verifier.py.

Verifies all 8 Hard Pre-Flight Safety Gates, exact closed-form CPMM sandwich solver
optimality, JSON finiteness (`allow_nan=False`), deterministic repeatability,
causal timestamp guards, and AST zero-network/signing/I/O purity.
"""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path
import re

import numpy as np
import pytest

from apex.strategies.flashloan_safety_verifier import (
    CircuitBreakerState,
    DEFAULT_POLICY,
    FlashloanBundleSpec,
    GATE_BLOCK,
    GATE_PASS,
    GATE_WARN,
    LeverageLoopSpec,
    OracleSnapshot,
    PreFlightGateResult,
    PreFlightVerdict,
    RouteHop,
    TokenSecurityProfile,
    VERDICT_APPROVED,
    VERDICT_BLOCKED,
    VERDICT_WARN,
    VERIFIER_MODE,
    VerifierPolicy,
    analyze_cpmm_sandwich,
    compute_leveraged_stress_health_factor,
    compute_max_sandwich_profit_usd,
    cpmm_amount_out,
    gate_1_sandwich_and_slippage,
    gate_2_execution_channel,
    gate_3_token_and_callback_security,
    gate_4_profit_conservation,
    gate_5_gas_and_blob_stress,
    gate_6_oracle_freshness_and_twap,
    gate_7_leverage_cascade_stress,
    gate_8_capital_at_risk_and_circuit_breaker,
    verify_flashloan_bundle_preflight,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "apex" / "strategies" / "flashloan_safety_verifier.py"


# ---------------------------------------------------------------------------
# Reusable clean institutional fixtures
# ---------------------------------------------------------------------------


def _clean_tokens(chain: str = "ethereum") -> tuple[TokenSecurityProfile, TokenSecurityProfile]:
    usdc = TokenSecurityProfile(
        symbol="USDC",
        address="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
        chain=chain,
        decimals=6,
        is_mutable_proxy=True,
        proxy_whitelisted=True,
    )
    weth = TokenSecurityProfile(
        symbol="WETH",
        address="0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
        chain=chain,
        decimals=18,
    )
    return usdc, weth


def _make_clean_balancer_v3_arb_bundle(
    *,
    slippage_frac: float = 0.0,
    execution_channel: str = "private_bundle",
    revert_protection: bool = True,
    flashloan_provider: str = "balancer_v3",
    base_gas_usd: float = 12.0,
    l1_blob_fee_usd: float = 0.0,
    builder_tip_frac: float = 0.20,
    min_net_profit_usd: float = 50.0,
    tokens: tuple[TokenSecurityProfile, ...] | None = None,
    hook_address: str | None = None,
    hook_whitelisted: bool = False,
    lender_whitelisted: bool | None = None,
    lender_callback_reentrancy_guard: bool = True,
    bundle_deadline_blocks: int = 1,
    circuit_state: CircuitBreakerState | None = None,
) -> FlashloanBundleSpec:
    """Build a realistic 2-hop Balancer V3 0-bp atomic arbitrage across two $2M+ CPMM pools."""
    borrow_usd = 25_000.0
    # Pool 1 (buy WETH cheap at $2,000, $2M quote reserve, 5 bp fee)
    x1, y1, f1 = 2_000_000.0, 1_000.0, 5.0
    dy = cpmm_amount_out(borrow_usd, x1, y1, f1)
    # Pool 2 (sell WETH rich at $2,120 -> 6% dislocation on deep $2.12M pool, 5 bp fee)
    x2, y2, f2 = 2_120_000.0, 1_000.0, 5.0
    dx_out = cpmm_amount_out(dy, y2, x2, f2)  # ~$25,828.60 (+$828.60 gross profit)

    hop1 = RouteHop(
        hop_id="leg1_buy_weth",
        venue="uniswap_v4" if hook_address else "balancer_v3",
        pool_type="cpmm",
        token_in="USDC",
        token_out="WETH",
        amount_in=borrow_usd,
        expected_amount_out=dy,
        min_amount_out=dy * (1.0 - slippage_frac),
        token_in_price_usd=1.0,
        token_out_price_usd=2_000.0,
        fee_bp=f1,
        reserve_in=x1,
        reserve_out=y1,
        hook_address=hook_address,
        hook_whitelisted=hook_whitelisted,
    )
    hop2 = RouteHop(
        hop_id="leg2_sell_weth",
        venue="sushiswap_v2",
        pool_type="cpmm",
        token_in="WETH",
        token_out="USDC",
        amount_in=dy,
        expected_amount_out=dx_out,
        min_amount_out=dx_out * (1.0 - slippage_frac),
        token_in_price_usd=2_000.0,
        token_out_price_usd=1.0,
        fee_bp=f2,
        reserve_in=y2,
        reserve_out=x2,
    )

    return FlashloanBundleSpec(
        bundle_id="balv3_atomic_arb_001",
        chain="ethereum",
        route_type="arb",
        flashloan_provider=flashloan_provider,
        borrow_token="USDC",
        borrow_amount_usd=borrow_usd,
        execution_channel=execution_channel,
        relay_name="flashbots_buildernet",
        hops=(hop1, hop2),
        tokens=_clean_tokens() if tokens is None else tokens,
        base_gas_usd=base_gas_usd,
        l1_blob_fee_usd=l1_blob_fee_usd,
        builder_tip_frac=builder_tip_frac,
        pre_balance_usd=1_000.0,
        min_net_profit_usd=min_net_profit_usd,
        revert_protection=revert_protection,
        onchain_profit_check=True,
        bundle_deadline_blocks=bundle_deadline_blocks,
        lender_whitelisted=lender_whitelisted,
        lender_callback_reentrancy_guard=lender_callback_reentrancy_guard,
        circuit_state=circuit_state,
    )


# ---------------------------------------------------------------------------
# 1. Exact CPMM Sandwich Solver & Gate 1 Tests
# ---------------------------------------------------------------------------


def test_loose_5pct_min_out_on_1m_cpmm_hop_is_sandwichable_and_blocked():
    """Loose 5% slippage on a $1M CPMM hop yields exact positive sandwich profit and blocks."""
    reserve_in = 1_000_000.0  # $1M USDC
    reserve_out = 500.0  # 500 WETH ($2,000/WETH)
    fee_bp = 30.0
    amount_in = 50_000.0
    exact_out = cpmm_amount_out(amount_in, reserve_in, reserve_out, fee_bp)
    loose_min_out = exact_out * 0.95  # 5% slippage = 500 bp

    analysis = analyze_cpmm_sandwich(
        amount_in=amount_in,
        reserve_in=reserve_in,
        reserve_out=reserve_out,
        fee_bp=fee_bp,
        min_amount_out=loose_min_out,
        token_in_price_usd=1.0,
        token_out_price_usd=2_000.0,
    )
    profit_usd = compute_max_sandwich_profit_usd(
        amount_in=amount_in,
        reserve_in=reserve_in,
        reserve_out=reserve_out,
        fee_bp=fee_bp,
        min_amount_out=loose_min_out,
        token_in_price_usd=1.0,
        token_out_price_usd=2_000.0,
    )

    assert analysis.is_sandwichable is True
    assert math.isclose(profit_usd, analysis.attacker_net_profit_usd, rel_tol=1e-12)
    # Exact positive profit (~$2,100+ on $50k trade with 5% slippage in $1M pool)
    assert profit_usd > 1_500.0
    assert analysis.optimal_frontrun_usd > 20_000.0
    # Attacker pushes victim right down to min_out (non-reverting boundary)
    assert math.isclose(analysis.victim_actual_out_under_attack, loose_min_out, rel_tol=1e-9)
    assert math.isclose(analysis.slippage_tolerance_bp, 500.0, rel_tol=1e-9)

    # Full bundle with 5% loose slippage triggers BLOCKED_UNSAFE on Gate 1
    loose_bundle = _make_clean_balancer_v3_arb_bundle(slippage_frac=0.05)
    verdict_loose = verify_flashloan_bundle_preflight(loose_bundle)
    assert verdict_loose.verdict == VERDICT_BLOCKED
    assert verdict_loose.approved_for_private_sim is False
    assert verdict_loose.sandwich_extractable_usd > 0.0
    assert "SANDWICH_PROFITABLE" in verdict_loose.blocker_codes
    assert "SLIPPAGE_EXCEEDS_ATOMIC_ENVELOPE" in verdict_loose.blocker_codes
    assert verdict_loose.gates[0].status == GATE_BLOCK

    # Tight atomic min_out (0 bp slippage) drives sandwich extraction to exactly $0.0 and passes!
    tight_profit = compute_max_sandwich_profit_usd(
        amount_in=amount_in,
        reserve_in=reserve_in,
        reserve_out=reserve_out,
        fee_bp=fee_bp,
        min_amount_out=exact_out,
        token_in_price_usd=1.0,
        token_out_price_usd=2_000.0,
    )
    assert tight_profit == 0.0

    tight_bundle = _make_clean_balancer_v3_arb_bundle(slippage_frac=0.0)
    verdict_tight = verify_flashloan_bundle_preflight(tight_bundle)
    assert verdict_tight.sandwich_extractable_usd == 0.0
    assert verdict_tight.gates[0].status == GATE_PASS
    assert verdict_tight.verdict == VERDICT_APPROVED


def test_closed_form_cpmm_sandwich_solver_global_optimality_random_pools():
    """Adversarial property test: verify closed-form u* beats perturbations & dense grid on 80 pools."""
    rng = np.random.default_rng(20261122)

    for idx in range(80):
        x = float(10.0 ** rng.uniform(4.5, 7.0))
        price = float(10.0 ** rng.uniform(0.0, 3.5))
        y = x / price
        fee_bp = float(rng.choice([0.0, 1.0, 5.0, 30.0, 100.0]))
        # Span small, intermediate-peak, and large victim trades
        dx_v = x * float(10.0 ** rng.uniform(-3.0, -0.3))
        y_v0 = cpmm_amount_out(dx_v, x, y, fee_bp)
        slip_frac = float(rng.choice([0.0, 0.005, 0.05, 0.20, 0.80, 1.0]))
        y_min = 0.0 if slip_frac == 1.0 else y_v0 * (1.0 - slip_frac)

        res = analyze_cpmm_sandwich(
            amount_in=dx_v,
            reserve_in=x,
            reserve_out=y,
            fee_bp=fee_bp,
            min_amount_out=y_min,
            token_in_price_usd=1.0,
            token_out_price_usd=price,
            max_attacker_capital_usd=10_000_000.0,
        )

        # Victim must NEVER receive less than min_out under the computed attack
        assert res.victim_actual_out_under_attack >= y_min * (1.0 - 1e-9)

        # Dense grid search over feasible [0, max_slippage_frontrun_in] must never beat u*
        u_max = res.max_slippage_frontrun_in
        if u_max > 0.0:
            grid = np.unique(
                np.concatenate(
                    [
                        np.linspace(0.0, u_max, 60),
                        np.geomspace(max(1e-6, u_max * 1e-6), u_max, 40),
                    ]
                )
            )
            best_grid_profit = 0.0
            for u in grid:
                att_out = cpmm_amount_out(float(u), x, y, fee_bp)
                vic_out = cpmm_amount_out(dx_v, x + float(u), y - att_out, fee_bp)
                if vic_out < y_min * (1.0 - 1e-12):
                    continue
                back_in = cpmm_amount_out(att_out, y - att_out - vic_out, x + float(u) + dx_v, fee_bp)
                best_grid_profit = max(best_grid_profit, back_in - float(u))
            assert res.attacker_gross_profit_usd + 1e-6 >= best_grid_profit, (
                f"Grid beat closed-form on trial {idx}: closed={res.attacker_gross_profit_usd} "
                f"vs grid={best_grid_profit}"
            )


def test_gate1_blocks_impossible_min_out_and_missing_reserves():
    """Verify Gate 1 fails closed on impossible min_out > exact_out or missing CPMM reserves."""
    bundle_clean = _make_clean_balancer_v3_arb_bundle(slippage_frac=0.0)
    # 1. Impossible min_out exceeding pool exact quote -> guaranteed revert
    bad_hop = RouteHop(
        hop_id="bad_quote",
        venue="uniswap_v2",
        pool_type="cpmm",
        token_in="USDC",
        token_out="WETH",
        amount_in=10_000.0,
        expected_amount_out=5.0,
        min_amount_out=6.0,  # exceeds exact ~4.935 WETH
        token_in_price_usd=1.0,
        token_out_price_usd=2_000.0,
        fee_bp=30.0,
        reserve_in=1_000_000.0,
        reserve_out=500.0,
    )
    spec_bad_quote = FlashloanBundleSpec(
        bundle_id="bad_quote_test",
        chain="ethereum",
        route_type="arb",
        flashloan_provider="balancer_v3",
        borrow_token="USDC",
        borrow_amount_usd=10_000.0,
        execution_channel="private_bundle",
        hops=(bad_hop,),
        tokens=bundle_clean.tokens,
        expected_end_notional_usd=10_500.0,
    )
    g1_quote = gate_1_sandwich_and_slippage(spec_bad_quote)
    assert g1_quote.status == GATE_BLOCK
    assert "MIN_OUT_EXCEEDS_POOL_QUOTE" in g1_quote.blocker_codes

    # 2. Missing reserves on CPMM hop -> fail closed
    no_res_hop = RouteHop(
        hop_id="no_reserves",
        venue="uniswap_v2",
        pool_type="cpmm",
        token_in="USDC",
        token_out="WETH",
        amount_in=10_000.0,
        expected_amount_out=4.9,
        min_amount_out=4.9,
        token_in_price_usd=1.0,
        token_out_price_usd=2_000.0,
        fee_bp=30.0,
    )
    spec_no_res = FlashloanBundleSpec(
        bundle_id="no_res_test",
        chain="ethereum",
        route_type="arb",
        flashloan_provider="balancer_v3",
        borrow_token="USDC",
        borrow_amount_usd=10_000.0,
        execution_channel="private_bundle",
        hops=(no_res_hop,),
        tokens=bundle_clean.tokens,
        expected_end_notional_usd=10_500.0,
    )
    g1_no_res = gate_1_sandwich_and_slippage(spec_no_res)
    assert g1_no_res.status == GATE_BLOCK
    assert "MISSING_POOL_RESERVES_FOR_SANDWICH_PROOF" in g1_no_res.blocker_codes


# ---------------------------------------------------------------------------
# 2. Gate 2: Execution-Channel & Mempool-Protection Gate Tests
# ---------------------------------------------------------------------------


def test_public_mempool_and_missing_revert_protection_are_blocked():
    """public_mempool routing on unprotected arb MUST trigger BLOCKED_UNSAFE."""
    pub_bundle = _make_clean_balancer_v3_arb_bundle(
        execution_channel="public_mempool",
        revert_protection=False,
    )
    verdict = verify_flashloan_bundle_preflight(pub_bundle)
    assert verdict.verdict == VERDICT_BLOCKED
    assert verdict.gates[1].status == GATE_BLOCK
    assert "PUBLIC_MEMPOOL_FORBIDDEN" in verdict.blocker_codes
    assert "REVERT_PROTECTION_REQUIRED" in verdict.blocker_codes

    # Private bundle WITHOUT revert protection is also hard-blocked
    no_rev_bundle = _make_clean_balancer_v3_arb_bundle(
        execution_channel="private_bundle",
        revert_protection=False,
    )
    g2 = gate_2_execution_channel(no_rev_bundle)
    assert g2.status == GATE_BLOCK
    assert "REVERT_PROTECTION_REQUIRED" in g2.blocker_codes

    # Unknown execution channel fails closed
    unknown_bundle = _make_clean_balancer_v3_arb_bundle(
        execution_channel="untrusted_random_rpc",
        revert_protection=True,
    )
    g2_unk = gate_2_execution_channel(unknown_bundle)
    assert g2_unk.status == GATE_BLOCK
    assert "UNKNOWN_EXECUTION_CHANNEL" in g2_unk.blocker_codes

    # OEV auction with revert protection passes cleanly
    oev_bundle = _make_clean_balancer_v3_arb_bundle(
        execution_channel="oev_auction",
        revert_protection=True,
    )
    assert gate_2_execution_channel(oev_bundle).status == GATE_PASS


# ---------------------------------------------------------------------------
# 3. Gate 3: Token & Callback Reentrancy Surface Gate Tests
# ---------------------------------------------------------------------------


def test_fee_on_transfer_rebasing_erc777_untrusted_hook_and_lender_blocked():
    """Fee-on-transfer token, rebasing, ERC-777, untrusted UniV4 hook & lender all block."""
    usdc, weth = _clean_tokens()

    # A. Fee-on-transfer token
    fot_token = TokenSecurityProfile(
        symbol="WETH",
        address="0xdead000000000000000000000000000000000001",
        chain="ethereum",
        is_fee_on_transfer=True,
        transfer_tax_bp=100.0,
    )
    v_fot = verify_flashloan_bundle_preflight(_make_clean_balancer_v3_arb_bundle(tokens=(usdc, fot_token)))
    assert v_fot.verdict == VERDICT_BLOCKED
    assert "FEE_ON_TRANSFER_TOKEN" in v_fot.blocker_codes

    # B. Rebasing + ERC-777 callback + unverified mutable proxy token
    toxic_token = TokenSecurityProfile(
        symbol="WETH",
        address="0xdead000000000000000000000000000000000002",
        chain="ethereum",
        is_rebasing=True,
        has_erc777_callbacks=True,
        is_unverified_contract=True,
        is_mutable_proxy=True,
        proxy_whitelisted=False,
    )
    g3_toxic = gate_3_token_and_callback_security(
        _make_clean_balancer_v3_arb_bundle(tokens=(usdc, toxic_token))
    )
    assert g3_toxic.status == GATE_BLOCK
    for code in (
        "REBASING_TOKEN",
        "ERC777_CALLBACK_REENTRANCY_RISK",
        "UNVERIFIED_TOKEN_CONTRACT",
        "UNTRUSTED_MUTABLE_PROXY_TOKEN",
    ):
        assert code in g3_toxic.blocker_codes

    # C. Untrusted Uniswap V4 hook
    v_hook = verify_flashloan_bundle_preflight(
        _make_clean_balancer_v3_arb_bundle(
            hook_address="0xbad0000000000000000000000000000000000044",
            hook_whitelisted=False,
        )
    )
    assert v_hook.verdict == VERDICT_BLOCKED
    assert "UNWHITELISTED_UNIV4_HOOK" in v_hook.blocker_codes

    # Whitelisting the hook explicitly allows Gate 3 to pass
    v_hook_ok = verify_flashloan_bundle_preflight(
        _make_clean_balancer_v3_arb_bundle(
            hook_address="0x1111000000000000000000000000000000000044",
            hook_whitelisted=True,
        )
    )
    assert v_hook_ok.gates[2].status == GATE_PASS

    # D. Unwhitelisted flashloan lender & missing callback reentrancy guard & deprecated dYdX
    v_lender = verify_flashloan_bundle_preflight(
        _make_clean_balancer_v3_arb_bundle(
            flashloan_provider="shady_flash_vault_v1",
            lender_callback_reentrancy_guard=False,
        )
    )
    assert v_lender.verdict == VERDICT_BLOCKED
    assert "UNWHITELISTED_FLASHLOAN_LENDER" in v_lender.blocker_codes
    assert "MISSING_CALLBACK_REENTRANCY_GUARD" in v_lender.blocker_codes

    g3_dydx = gate_3_token_and_callback_security(
        _make_clean_balancer_v3_arb_bundle(flashloan_provider="dydx_solo_legacy")
    )
    assert g3_dydx.status == GATE_BLOCK
    assert "DEPRECATED_FLASHLOAN_LENDER" in g3_dydx.blocker_codes


# ---------------------------------------------------------------------------
# 4. Gate 4 & Gate 5: Profit Conservation & Gas/Blob Surge Stress Tests
# ---------------------------------------------------------------------------


def test_gas_spike_5x_turning_net_profit_negative_is_caught_and_blocked():
    """Route profitable at 1x & 2x gas, turning negative at 5x gas surge MUST be blocked."""
    # Exact clean arb yields ~$750 gross surplus before tip & gas? Let's craft an exact thin arb:
    # Borrow $50,000, return $50,095 -> gross surplus = $95.
    # Base gas = $20 + L1 blob = $5 => total 1x gas = $25.
    # 1x net (0% tip) = +$70 (> min_net $10 + worst_case 2x gas $50 => balance_delta $95 >= $60 -> Gate 4 PASS!)
    # 2x gas = $50 => net = +$45 (PASS)
    # 5x gas = $125 => net = -$30 (NEGATIVE -> Gate 5 HARD BLOCK!)
    usdc, _weth = _clean_tokens()
    rfq_hop = RouteHop(
        hop_id="rfq_leg",
        venue="rfq_solver",
        pool_type="rfq",
        token_in="USDC",
        token_out="USDC",
        amount_in=50_000.0,
        expected_amount_out=50_095.0,
        min_amount_out=50_095.0,
        token_in_price_usd=1.0,
        token_out_price_usd=1.0,
        fee_bp=0.0,
    )
    thin_bundle = FlashloanBundleSpec(
        bundle_id="thin_gas_fragile_001",
        chain="arbitrum",
        route_type="arb",
        flashloan_provider="balancer_v3",
        borrow_token="USDC",
        borrow_amount_usd=50_000.0,
        execution_channel="private_bundle",
        hops=(rfq_hop,),
        tokens=(usdc,),
        expected_end_notional_usd=50_095.0,
        base_gas_usd=20.0,
        l1_blob_fee_usd=5.0,
        builder_tip_frac=0.0,
        pre_balance_usd=500.0,
        min_net_profit_usd=10.0,
        revert_protection=True,
        onchain_profit_check=True,
    )

    verdict = verify_flashloan_bundle_preflight(thin_bundle)
    assert verdict.gates[3].status == GATE_PASS  # Passes Gate 4 at 2x worst-case gas
    assert verdict.gates[4].status == GATE_BLOCK  # Fails Gate 5 at 5x gas surge!
    assert verdict.verdict == VERDICT_BLOCKED
    assert "GAS_SURGE_5X_NEGATIVE" in verdict.blocker_codes

    scenarios_by_mult = {s["multiplier"]: s for s in verdict.gates[4].metrics["stress_scenarios"]}
    assert scenarios_by_mult[2.0]["net_profit_usd"] == pytest.approx(45.0, rel=1e-9)
    assert scenarios_by_mult[5.0]["net_profit_usd"] == pytest.approx(-30.0, rel=1e-9)
    assert scenarios_by_mult[10.0]["net_profit_usd"] == pytest.approx(-155.0, rel=1e-9)


def test_gas_spike_10x_only_triggers_warn_review_when_private_safe_revert_enabled():
    """Positive at 2x & 5x, negative only at 10x with private revert protection -> WARN_REVIEW ($0 loss)."""
    usdc, _ = _clean_tokens()
    # Gross surplus = $180, base+blob = $25 -> 2x=$50 (+$130), 5x=$125 (+$55), 10x=$250 (-$70 -> $0 safe revert)
    spec = FlashloanBundleSpec(
        bundle_id="survives_5x_reverts_10x",
        chain="ethereum",
        route_type="solver",
        flashloan_provider="balancer_v3",
        borrow_token="USDC",
        borrow_amount_usd=100_000.0,
        execution_channel="private_bundle",
        hops=(),
        tokens=(usdc,),
        expected_end_notional_usd=100_180.0,
        base_gas_usd=20.0,
        l1_blob_fee_usd=5.0,
        builder_tip_frac=0.0,
        min_net_profit_usd=20.0,
        revert_protection=True,
        onchain_profit_check=True,
    )
    verdict = verify_flashloan_bundle_preflight(spec)
    assert verdict.verdict == VERDICT_WARN
    assert verdict.gates[4].status == GATE_WARN
    assert "GAS_SURGE_10X_SAFE_REVERT_ONLY" in verdict.warning_codes
    sc_10x = [s for s in verdict.gates[4].metrics["stress_scenarios"] if s["multiplier"] == 10.0][0]
    assert sc_10x["reverts_safely_at_zero_loss"] is True
    assert sc_10x["worst_case_loss_usd"] == 0.0


def test_gate4_blocks_repayment_insolvency_and_profit_conservation_breach():
    """Gate 4 catches flashloan repayment shortfall (e.g. Aave 5 bp fee) and insufficient profit."""
    usdc, _ = _clean_tokens()
    # Borrow $100,000 on Aave V3 (5 bp = $50 fee -> must repay $100,050), return only $100,040 -> INSOLVENT!
    insolvent = FlashloanBundleSpec(
        bundle_id="aave_fee_insolvent",
        chain="ethereum",
        route_type="arb",
        flashloan_provider="aave_v3",
        borrow_token="USDC",
        borrow_amount_usd=100_000.0,
        execution_channel="private_bundle",
        tokens=(usdc,),
        expected_end_notional_usd=100_040.0,
        base_gas_usd=5.0,
        min_net_profit_usd=10.0,
    )
    g4 = gate_4_profit_conservation(insolvent)
    assert g4.status == GATE_BLOCK
    assert "FLASHLOAN_REPAYMENT_INSOLVENT" in g4.blocker_codes
    assert "NET_PROFIT_CONSERVATION_FAILED" in g4.blocker_codes


# ---------------------------------------------------------------------------
# 5. Gate 6: Oracle Freshness & TWAP-vs-Spot Manipulation Guard Tests
# ---------------------------------------------------------------------------


def test_stale_oracle_and_manipulated_spot_twap_divergence_block_liquidation():
    """Stale oracle (> heartbeat), future timestamp, or >300 bp spot-vs-TWAP blocks liquidation."""
    usdc, weth = _clean_tokens()
    now_ms = 1_750_000_000_000

    def _make_liq(oracles: tuple[OracleSnapshot, ...]) -> FlashloanBundleSpec:
        return FlashloanBundleSpec(
            bundle_id="oev_liq_eth_001",
            chain="ethereum",
            route_type="liquidation",
            flashloan_provider="morpho_blue",
            borrow_token="USDC",
            borrow_amount_usd=100_000.0,
            execution_channel="oev_auction",
            tokens=(usdc, weth),
            oracles=oracles,
            expected_end_notional_usd=103_500.0,  # 3.5% net liquidation bonus
            base_gas_usd=15.0,
            builder_tip_frac=0.50,
            min_net_profit_usd=100.0,
            revert_protection=True,
        )

    # 1. Stale Chainlink oracle (age 3,700s > 3,600s heartbeat)
    stale_oracle = OracleSnapshot(
        oracle_id="cl_eth_usd",
        provider="chainlink",
        asset="ETH/USD",
        oracle_price_usd=2_500.0,
        spot_price_usd=2_502.0,
        twap_price_usd=2_501.0,
        oracle_updated_at_ms=now_ms - 3_700_000,
        as_of_ms=now_ms,
        heartbeat_ms=3_600_000,
    )
    v_stale = verify_flashloan_bundle_preflight(_make_liq((stale_oracle,)))
    assert v_stale.verdict == VERDICT_BLOCKED
    assert v_stale.gates[5].status == GATE_BLOCK
    assert "ORACLE_STALE_HEARTBEAT_EXCEEDED" in v_stale.blocker_codes

    # 2. Flashloan-manipulated spot vs TWAP divergence (+450 bp > 300 bp cap)
    manipulated_oracle = OracleSnapshot(
        oracle_id="pyth_eth_usd",
        provider="pyth",
        asset="ETH/USD",
        oracle_price_usd=2_500.0,
        spot_price_usd=2_612.5,  # +450 bp above TWAP $2,500
        twap_price_usd=2_500.0,
        oracle_updated_at_ms=now_ms - 10_000,
        as_of_ms=now_ms,
        heartbeat_ms=60_000,
    )
    v_manip = verify_flashloan_bundle_preflight(_make_liq((manipulated_oracle,)))
    assert v_manip.verdict == VERDICT_BLOCKED
    assert "SPOT_TWAP_MANIPULATION_DIVERGENCE" in v_manip.blocker_codes

    # 3. Causal lookahead violation (oracle timestamp in the future)
    future_oracle = OracleSnapshot(
        oracle_id="redstone_future",
        provider="redstone",
        asset="ETH/USD",
        oracle_price_usd=2_500.0,
        spot_price_usd=2_500.0,
        twap_price_usd=2_500.0,
        oracle_updated_at_ms=now_ms + 1,
        as_of_ms=now_ms,
        heartbeat_ms=60_000,
    )
    g6_future = gate_6_oracle_freshness_and_twap(_make_liq((future_oracle,)))
    assert g6_future.status == GATE_BLOCK
    assert "ORACLE_FUTURE_TIMESTAMP" in g6_future.blocker_codes

    # 4. Missing oracle on mint_redeem / liquidation fails closed
    g6_missing = gate_6_oracle_freshness_and_twap(_make_liq(()))
    assert g6_missing.status == GATE_BLOCK
    assert "MISSING_REQUIRED_ORACLE_SNAPSHOT" in g6_missing.blocker_codes

    # 5. Clean fresh aligned oracle passes all 8 gates!
    clean_oracle = OracleSnapshot(
        oracle_id="cl_eth_usd_fresh",
        provider="chainlink",
        asset="ETH/USD",
        oracle_price_usd=2_500.0,
        spot_price_usd=2_505.0,  # +20 bp << 300 bp
        twap_price_usd=2_500.0,
        oracle_updated_at_ms=now_ms - 30_000,
        as_of_ms=now_ms,
        heartbeat_ms=3_600_000,
    )
    v_ok = verify_flashloan_bundle_preflight(_make_liq((clean_oracle,)))
    assert v_ok.verdict == VERDICT_APPROVED
    assert v_ok.gates[5].status == GATE_PASS


# ---------------------------------------------------------------------------
# 6. Gate 7: Leveraged Loop Liquidation-Cascade Stress Gate Tests
# ---------------------------------------------------------------------------


def test_fragile_8x_carry_loop_blocked_while_safe_2_5x_loop_passes():
    """Fragile 8x carry loop hitting HF < 1.0 under -30% crash & +300% rate spike is blocked; safe 2.5x passes."""
    usdc, weth = _clean_tokens()
    now_ms = 1_750_000_000_000
    clean_oracle = OracleSnapshot(
        oracle_id="cl_wsteth_eth",
        provider="chainlink",
        asset="wstETH/USD",
        oracle_price_usd=3_000.0,
        spot_price_usd=3_003.0,
        twap_price_usd=3_000.0,
        oracle_updated_at_ms=now_ms - 15_000,
        as_of_ms=now_ms,
        heartbeat_ms=3_600_000,
    )

    def _make_loop_bundle(bundle_id: str, pos: LeverageLoopSpec) -> FlashloanBundleSpec:
        return FlashloanBundleSpec(
            bundle_id=bundle_id,
            chain="ethereum",
            route_type="leverage_loop",
            flashloan_provider="morpho_blue",
            borrow_token="WETH",
            borrow_amount_usd=pos.post_tx_debt_usd,
            execution_channel="private_bundle",
            tokens=(usdc, weth),
            oracles=(clean_oracle,),
            # Capitalized NPV of refi/loop rate spread clears gas+min profit
            expected_end_notional_usd=pos.post_tx_debt_usd + 1_200.0,
            base_gas_usd=15.0,
            builder_tip_frac=0.05,
            min_net_profit_usd=50.0,
            revert_protection=True,
            leverage_position=pos,
        )

    # A. Fragile 8x correlated carry loop ($800k collateral, $700k debt, $100k equity, LT=0.93)
    fragile_8x = LeverageLoopSpec(
        post_tx_collateral_usd=800_000.0,
        post_tx_debt_usd=700_000.0,
        liquidation_threshold=0.93,
        base_borrow_apr=0.05,
        base_supply_apr=0.04,
        stress_horizon_days=7.0,
        debt_shock_beta=0.60,
    )
    stress_8x = compute_leveraged_stress_health_factor(fragile_8x)
    assert math.isclose(stress_8x["effective_leverage_x"], 8.0, rel_tol=1e-9)
    assert stress_8x["base_health_factor"] > 1.0  # Deceptively healthy pre-crash (~1.063)
    assert stress_8x["stressed_health_factor"] < 1.0  # Liquidated under -30% crash + +300% rate spike!

    v_8x = verify_flashloan_bundle_preflight(_make_loop_bundle("fragile_8x_loop", fragile_8x))
    assert v_8x.verdict == VERDICT_BLOCKED
    assert v_8x.gates[6].status == GATE_BLOCK
    assert "STRESS_LIQUIDATION_CASCADE_HF_BELOW_1" in v_8x.blocker_codes

    # Also verify uncorrelated 8x loop collapses even deeper (< 0.75)
    fragile_8x_uncorr = LeverageLoopSpec(
        post_tx_collateral_usd=800_000.0,
        post_tx_debt_usd=700_000.0,
        liquidation_threshold=0.90,
        base_borrow_apr=0.06,
        debt_shock_beta=0.0,
    )
    assert compute_leveraged_stress_health_factor(fragile_8x_uncorr)["stressed_health_factor"] < 0.75
    assert gate_7_leverage_cascade_stress(
        _make_loop_bundle("fragile_8x_uncorr", fragile_8x_uncorr)
    ).status == GATE_BLOCK

    # B. Safe 2.5x correlated LST carry loop ($250k collateral, $150k debt, $100k equity, LT=0.93)
    safe_2_5x = LeverageLoopSpec(
        post_tx_collateral_usd=250_000.0,
        post_tx_debt_usd=150_000.0,
        liquidation_threshold=0.93,
        base_borrow_apr=0.05,
        base_supply_apr=0.04,
        stress_horizon_days=7.0,
        debt_shock_beta=0.60,
    )
    stress_2_5x = compute_leveraged_stress_health_factor(safe_2_5x)
    assert math.isclose(stress_2_5x["effective_leverage_x"], 2.5, rel_tol=1e-9)
    assert stress_2_5x["stressed_health_factor"] >= 1.20

    v_2_5x = verify_flashloan_bundle_preflight(_make_loop_bundle("safe_2_5x_loop", safe_2_5x))
    assert v_2_5x.verdict == VERDICT_APPROVED
    assert v_2_5x.gates[6].status == GATE_PASS


# ---------------------------------------------------------------------------
# 7. Gate 8: Capital-at-Risk & Circuit-Breaker Tests
# ---------------------------------------------------------------------------


def test_gate8_circuit_breakers_and_single_tx_risk_caps():
    """Verify HALT kill switch, single-tx cap, and elevated revert-burn rate trip Gate 8."""
    clean = _make_clean_balancer_v3_arb_bundle()

    # 1. Global HALT kill switch active
    g8_halt = gate_8_capital_at_risk_and_circuit_breaker(
        clean, circuit_state=CircuitBreakerState(halt_flag_active=True)
    )
    assert g8_halt.status == GATE_BLOCK
    assert "GLOBAL_HALT_KILL_SWITCH_ACTIVE" in g8_halt.blocker_codes

    # 2. Elevated rolling revert rate (40% > 25%) + cumulative burn ($160 >= $150) + 6 consecutive reverts
    burning_state = CircuitBreakerState(
        rolling_attempts=20,
        rolling_reverts=8,
        rolling_revert_burn_usd=160.0,
        rolling_gross_profit_usd=300.0,
        consecutive_reverts=6,
    )
    v_burn = verify_flashloan_bundle_preflight(clean, circuit_state=burning_state)
    assert v_burn.verdict == VERDICT_BLOCKED
    assert "ROLLING_REVERT_RATE_CIRCUIT_BREAKER" in v_burn.blocker_codes
    assert "CONSECUTIVE_REVERTS_CIRCUIT_BREAKER" in v_burn.blocker_codes
    assert "ROLLING_REVERT_BURN_USD_CAP_EXCEEDED" in v_burn.blocker_codes
    assert "REVERT_BURN_RATIO_EXCEEDED" in v_burn.blocker_codes

    # 3. Excessive single-tx reorg / gas exposure (> $250 default cap)
    reorg_heavy = FlashloanBundleSpec(
        bundle_id="high_reorg_risk",
        chain="ethereum",
        route_type="arb",
        flashloan_provider="balancer_v3",
        borrow_token="USDC",
        borrow_amount_usd=50_000.0,
        execution_channel="private_bundle",
        tokens=clean.tokens,
        expected_end_notional_usd=51_000.0,
        base_gas_usd=10.0,
        reorg_exposure_usd=300.0,
    )
    g8_risk = gate_8_capital_at_risk_and_circuit_breaker(reorg_heavy)
    assert g8_risk.status == GATE_BLOCK
    assert "SINGLE_TX_CAPITAL_AT_RISK_EXCEEDED" in g8_risk.blocker_codes


def test_clmm_liquidity_virtual_reserves_and_fail_closed_edge_cases():
    """Verify CLMM virtual-reserve sandwich check, inflated proceeds block, and refi fail-closed."""
    usdc, weth = _clean_tokens()

    # CLMM hop defined purely via active-range liquidity L (no explicit reserve_in/reserve_out)
    clmm_L = 40_000.0  # implies x_virt = 40000 * sqrt(2000) ~= $1.789M USDC, y_virt ~= 894.4 WETH
    x_virt = clmm_L * math.sqrt(2_000.0)
    y_virt = clmm_L / math.sqrt(2_000.0)
    exact_clmm_out = cpmm_amount_out(40_000.0, x_virt, y_virt, 5.0)

    clmm_loose = RouteHop(
        hop_id="clmm_loose",
        venue="uniswap_v3",
        pool_type="clmm",
        token_in="USDC",
        token_out="WETH",
        amount_in=40_000.0,
        expected_amount_out=exact_clmm_out,
        min_amount_out=exact_clmm_out * 0.96,  # 4% loose slippage
        token_in_price_usd=1.0,
        token_out_price_usd=2_000.0,
        fee_bp=5.0,
        clmm_liquidity=clmm_L,
    )
    spec_clmm_loose = FlashloanBundleSpec(
        bundle_id="clmm_loose_bundle",
        chain="ethereum",
        route_type="arb",
        flashloan_provider="uniswap_v4",
        borrow_token="USDC",
        borrow_amount_usd=40_000.0,
        execution_channel="private_bundle",
        hops=(clmm_loose,),
        tokens=(usdc, weth),
        expected_end_notional_usd=41_000.0,
    )
    g1_clmm = gate_1_sandwich_and_slippage(spec_clmm_loose)
    assert g1_clmm.status == GATE_BLOCK
    assert g1_clmm.metrics["sandwich_extractable_usd"] > 0.0
    assert "SANDWICH_PROFITABLE" in g1_clmm.blocker_codes

    # Inflated expected_end_notional_usd exceeding simulated cycle output blocks Gate 4
    base_clean = _make_clean_balancer_v3_arb_bundle()
    inflated = FlashloanBundleSpec(
        bundle_id="inflated_proceeds",
        chain="ethereum",
        route_type="arb",
        flashloan_provider="balancer_v3",
        borrow_token="USDC",
        borrow_amount_usd=base_clean.borrow_amount_usd,
        execution_channel="private_bundle",
        hops=base_clean.hops,
        tokens=base_clean.tokens,
        expected_end_notional_usd=99_999.0,  # bogus inflated claim vs ~$25,828 simulated
        base_gas_usd=10.0,
    )
    g4_inf = gate_4_profit_conservation(inflated)
    assert g4_inf.status == GATE_BLOCK
    assert "PROCEEDS_EXCEED_HOP_SIMULATION" in g4_inf.blocker_codes

    # Missing token profile in Gate 3 fails closed
    g3_missing_tok = gate_3_token_and_callback_security(
        _make_clean_balancer_v3_arb_bundle(tokens=(usdc,))  # WETH omitted
    )
    assert g3_missing_tok.status == GATE_BLOCK
    assert "UNPROFILED_TOKEN_IN_ROUTE" in g3_missing_tok.blocker_codes

    # Refi route missing LeverageLoopSpec fails closed in Gate 7
    refi_no_pos = FlashloanBundleSpec(
        bundle_id="refi_missing_pos",
        chain="ethereum",
        route_type="refi",
        flashloan_provider="morpho_blue",
        borrow_token="USDC",
        borrow_amount_usd=100_000.0,
        execution_channel="private_bundle",
        tokens=(usdc,),
        expected_end_notional_usd=100_500.0,
        base_gas_usd=10.0,
    )
    g7_missing = gate_7_leverage_cascade_stress(refi_no_pos)
    assert g7_missing.status == GATE_BLOCK
    assert "MISSING_LEVERAGE_POSITION_SPEC" in g7_missing.blocker_codes

    # Excessive bundle TTL (>3 blocks) yields WARN_REVIEW rather than blind approval
    v_ttl_warn = verify_flashloan_bundle_preflight(
        _make_clean_balancer_v3_arb_bundle(bundle_deadline_blocks=6)
    )
    assert v_ttl_warn.verdict == VERDICT_WARN
    assert v_ttl_warn.gates[1].status == GATE_WARN
    assert "EXCESSIVE_BUNDLE_TTL_BLOCKS" in v_ttl_warn.warning_codes


# ---------------------------------------------------------------------------
# 8. End-to-End Clean 0-bp Balancer V3 Private-Bundle Approval & JSON Safety
# ---------------------------------------------------------------------------


def test_clean_0bp_balancer_v3_private_bundle_approves_and_is_strictly_json_safe():
    """Clean 0-bp Balancer V3 private-bundle atomic route passes all 8 gates cleanly."""
    clean_bundle = _make_clean_balancer_v3_arb_bundle(
        slippage_frac=0.0,
        execution_channel="private_bundle",
        revert_protection=True,
        flashloan_provider="balancer_v3",
        base_gas_usd=10.0,
        builder_tip_frac=0.20,
        min_net_profit_usd=50.0,
    )

    verdict1 = verify_flashloan_bundle_preflight(clean_bundle)
    verdict2 = verify_flashloan_bundle_preflight(clean_bundle)

    # Bit-for-bit deterministic repeatability
    assert verdict1 == verdict2
    assert verdict1.mode == VERIFIER_MODE == "DRY_RUN_VERIFIER_ONLY"
    assert verdict1.verdict == VERDICT_APPROVED
    assert verdict1.approved_for_private_sim is True
    assert verdict1.blocker_codes == ()
    assert verdict1.warning_codes == ()
    assert len(verdict1.gates) == 8
    assert all(g.status == GATE_PASS for g in verdict1.gates)
    assert verdict1.sandwich_extractable_usd == 0.0
    assert verdict1.expected_net_profit_usd > 50.0
    assert verdict1.gates[3].metrics["flashloan_fee_bp"] == 0.0
    assert verdict1.gates[3].metrics["flashloan_fee_usd"] == 0.0
    assert "APPROVED_FOR_PRIVATE_SIM" in verdict1.executive_diagnosis
    assert len(verdict1.worst_case_loss_table) >= 7

    # Strict JSON-safety (`allow_nan=False`) on both approved and blocked verdicts
    serialized = json.dumps(verdict1.to_dict(), allow_nan=False, sort_keys=True)
    assert json.loads(serialized) == verdict1.to_dict()
    assert serialized == json.dumps(json.loads(verdict1.to_json()), allow_nan=False, sort_keys=True)

    blocked = verify_flashloan_bundle_preflight(
        _make_clean_balancer_v3_arb_bundle(
            slippage_frac=0.05, execution_channel="public_mempool", revert_protection=False
        )
    )
    blocked_json = json.dumps(blocked.to_dict(), allow_nan=False)
    parsed_blocked = json.loads(blocked_json)
    assert parsed_blocked["mode"] == "DRY_RUN_VERIFIER_ONLY"
    assert parsed_blocked["verdict"] == "BLOCKED_UNSAFE"


# ---------------------------------------------------------------------------
# 9. Static AST Purity Audit: ZERO network / signing / key / filesystem I/O
# ---------------------------------------------------------------------------


def test_static_ast_purity_zero_network_signing_keys_or_io():
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    allowed_top_imports = {"__future__", "dataclasses", "json", "math", "typing", "numpy"}
    forbidden_modules = {
        "web3",
        "eth_account",
        "eth_keys",
        "eth_abi",
        "eth_utils",
        "solders",
        "solana",
        "ccxt",
        "requests",
        "httpx",
        "aiohttp",
        "urllib",
        "http",
        "socket",
        "ssl",
        "subprocess",
        "os",
        "pathlib",
        "shutil",
        "tempfile",
        "time",
        "datetime",
        "random",
    }

    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_roots.add(node.module.split(".")[0])

    assert imported_roots.isdisjoint(forbidden_modules), (
        f"Forbidden imports found: {imported_roots & forbidden_modules}"
    )
    assert imported_roots <= allowed_top_imports, (
        f"Unexpected non-pure imports found: {imported_roots - allowed_top_imports}"
    )

    # Ensure zero file-open / eval / exec / dynamic import calls in AST
    forbidden_builtins = {"open", "eval", "exec", "__import__", "compile"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in forbidden_builtins, (
                f"Forbidden builtin call {node.func.id!r} found in {MODULE_PATH}"
            )

    # Ensure zero signing / private key / broadcast tokens anywhere in source
    forbidden_patterns = (
        r"\bweb3\b",
        r"\beth_account\b",
        r"\bsend_raw_transaction\b",
        r"\bsign_transaction\b",
        r"\bprivate_key\b",
        r"\bmnemonic\b",
        r"\bAccount\.from_key\b",
        r"\bWallet\b",
    )
    for pat in forbidden_patterns:
        assert re.search(pat, source, flags=re.IGNORECASE) is None, (
            f"Forbidden safety token matched pattern {pat!r} in {MODULE_PATH}"
        )
