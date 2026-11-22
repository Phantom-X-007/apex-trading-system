"""Offline verification suite for apex/strategies/flashloan_arb.py.

Covers:
  1. Closed-form analytical dx* optimality across randomized reserve/fee/provider pairs.
  2. Zero-fee (Balancer V2/V3, Morpho Blue, Uniswap V4, Solana Marginfi/Kamino) vs.
     Aave V3 (5 bp) break-even threshold and deprecated legacy dYdX rejection.
  3. MEV builder auction share + fixed gas + revert-rate expected cost filtering.
  4. Cross-venue CEX-DEX / Perp-DEX atomic vs. pre-positioned inventory break-even comparator.
  5. Deterministic repeatability, pool-order invariance, and strict lookahead-free causality.
  6. Static safety invariant: zero private-key, eth_account, web3, signing, or network I/O
     imports/tokens in apex/strategies/flashloan_arb.py.
"""
from __future__ import annotations

import ast
import math
from pathlib import Path
import re

import numpy as np
import pytest

from apex.strategies.flashloan_arb import (
    AmmPool,
    ExecutionEnvironment,
    FLASHLOAN_PROVIDERS,
    amm_amount_out,
    amm_price_impact_bp,
    breakeven_spread_bp,
    compare_atomic_vs_inventory,
    evaluate_two_pool_arb,
    optimal_two_pool_borrow,
    scan_opportunities,
    scan_opportunity_stream,
    summarize_stream_pnl,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "apex" / "strategies" / "flashloan_arb.py"


def _make_pool(
    pool_id: str,
    *,
    venue: str = "uniswap_v2",
    chain: str = "ethereum",
    base: str = "WETH",
    quote: str = "USDC",
    price: float = 3000.0,
    depth_quote: float = 1_000_000.0,
    fee_bp: float = 30.0,
    timestamp_ms: int = 1_700_000_000_000,
    max_borrow_usd: float = math.inf,
) -> AmmPool:
    return AmmPool(
        pool_id=pool_id,
        venue=venue,
        chain=chain,
        base_token=base,
        quote_token=quote,
        reserve_quote=depth_quote,
        reserve_base=depth_quote / price,
        fee_bp=fee_bp,
        timestamp_ms=timestamp_ms,
        max_borrow_usd=max_borrow_usd,
    )


# ---------------------------------------------------------------------------
# 1. Constant-product math & analytical dx* optimality
# ---------------------------------------------------------------------------


def test_amm_constant_product_invariants():
    x, y, fee_bp = 1_000_000.0, 500.0, 30.0
    dx = 10_000.0
    dy = amm_amount_out(dx, x, y, fee_bp)
    gamma = 1.0 - fee_bp / 10_000.0

    assert dy > 0.0 and dy < y
    # Post-trade effective invariant holds exactly
    assert math.isclose((x + gamma * dx) * (y - dy), x * y, rel_tol=1e-12)
    # Actual reserves strictly grow k because fee stays in pool
    assert (x + dx) * (y - dy) > x * y
    # Zero input -> zero output and zero price impact
    assert amm_amount_out(0.0, x, y, fee_bp) == 0.0
    assert amm_price_impact_bp(0.0, x, y, fee_bp) == 0.0
    # Price impact matches 1 - (dy/dx)/(gamma*y/x)
    expected_imp_bp = (1.0 - (dy / dx) / (gamma * y / x)) * 10_000.0
    assert math.isclose(amm_price_impact_bp(dx, x, y, fee_bp), expected_imp_bp, rel_tol=1e-12)


def test_analytical_dx_star_global_optimality_random_reserves():
    """Verify profit(dx*) >= profit(dx* * (1 +- eps)) across 120 randomized reserve/fee pairs."""
    rng = np.random.default_rng(20261122)
    active_evm = ["uniswap_v4", "balancer_v3", "morpho_blue", "aave_v3"]
    epsilons = (1e-4, 1e-3, 1e-2, 5e-2, 2e-1)
    env = ExecutionEnvironment(gas_cost_usd=0.0, builder_tip_frac=0.0, revert_prob=0.0)

    checked_positive = 0
    for idx in range(120):
        x1 = float(10.0 ** rng.uniform(4.0, 7.5))
        x2 = float(10.0 ** rng.uniform(4.0, 7.5))
        p_buy = float(10.0 ** rng.uniform(-1.0, 4.5))
        spread = float(rng.uniform(0.002, 0.08))  # 20 bp to 800 bp
        p_sell = p_buy * (1.0 + spread)
        fee1 = float(rng.choice([1.0, 5.0, 10.0, 30.0]))
        fee2 = float(rng.choice([1.0, 5.0, 10.0, 30.0]))
        prov = active_evm[idx % len(active_evm)]

        pool1 = _make_pool(f"p1_{idx}", price=p_buy, depth_quote=x1, fee_bp=fee1)
        pool2 = _make_pool(f"p2_{idx}", price=p_sell, depth_quote=x2, fee_bp=fee2)

        dx_star, dx_uncon, was_capped = optimal_two_pool_borrow(pool1, pool2, prov)
        if dx_star <= 0.0 or was_capped:
            continue

        checked_positive += 1
        assert math.isclose(dx_star, dx_uncon, rel_tol=1e-12)
        ev_star = evaluate_two_pool_arb(pool1, pool2, prov, env=env, borrow_usd=dx_star)
        assert ev_star.gross_profit_usd > 0.0

        for eps in epsilons:
            ev_lo = evaluate_two_pool_arb(pool1, pool2, prov, env=env, borrow_usd=dx_star * (1.0 - eps))
            ev_hi = evaluate_two_pool_arb(pool1, pool2, prov, env=env, borrow_usd=dx_star * (1.0 + eps))
            assert ev_star.gross_profit_usd >= ev_lo.gross_profit_usd - 1e-12
            assert ev_star.gross_profit_usd >= ev_hi.gross_profit_usd - 1e-12
            # Strict concavity away from boundary
            if eps >= 1e-2:
                assert ev_star.gross_profit_usd > ev_lo.gross_profit_usd
                assert ev_star.gross_profit_usd > ev_hi.gross_profit_usd

    assert checked_positive >= 80


def test_optimal_borrow_clamping_respects_provider_and_caller_caps():
    pool1 = _make_pool("p1", price=3000.0, depth_quote=5_000_000.0, fee_bp=5.0)
    pool2 = _make_pool("p2", price=3150.0, depth_quote=5_000_000.0, fee_bp=5.0)

    dx_full, dx_uncon, capped_full = optimal_two_pool_borrow(pool1, pool2, "balancer_v3")
    assert not capped_full
    assert dx_full > 50_000.0

    cap = 25_000.0
    dx_cap, dx_uncon2, capped = optimal_two_pool_borrow(
        pool1, pool2, "balancer_v3", max_borrow_usd=cap
    )
    assert capped is True
    assert math.isclose(dx_cap, cap, rel_tol=1e-12)
    assert math.isclose(dx_uncon2, dx_uncon, rel_tol=1e-12)

    # Under strict concavity below dx*, any smaller borrow than cap yields strictly less profit
    ev_cap = evaluate_two_pool_arb(pool1, pool2, "balancer_v3", max_borrow_usd=cap)
    ev_less = evaluate_two_pool_arb(pool1, pool2, "balancer_v3", borrow_usd=cap * 0.9)
    assert ev_cap.was_capped is True
    assert ev_cap.gross_profit_usd > ev_less.gross_profit_usd


# ---------------------------------------------------------------------------
# 2. Flashloan catalog: zero-fee vs. Aave V3 (5 bp) break-even & deprecated DyDx
# ---------------------------------------------------------------------------


def test_provider_catalog_fees_and_deprecation():
    assert FLASHLOAN_PROVIDERS["aave_v3"].fee_bp == 5.0
    for zero_fee_name in (
        "balancer_v2",
        "balancer_v3",
        "morpho_blue",
        "uniswap_v4",
        "solana_marginfi",
        "solana_kamino",
    ):
        prov = FLASHLOAN_PROVIDERS[zero_fee_name]
        assert prov.fee_bp == 0.0
        assert prov.active is True
        assert prov.deprecated is False

    dydx = FLASHLOAN_PROVIDERS["dydx_solo_legacy"]
    assert dydx.active is False
    assert dydx.deprecated is True


def test_zero_fee_vs_aave_v3_breakeven_threshold():
    # Two 5 bp pools -> zero-fee break-even = 10.0075 bp; Aave V3 (5 bp) break-even = 15.0125 bp.
    # Place spread at 12.5 bp: strictly profitable on zero-fee providers, rejected on Aave V3.
    pool_buy = _make_pool("buy_5bp", price=1000.0, depth_quote=5_000_000.0, fee_bp=5.0)
    pool_sell = _make_pool("sell_5bp", price=1001.25, depth_quote=5_000_000.0, fee_bp=5.0)
    env = ExecutionEnvironment(gas_cost_usd=0.0, builder_tip_frac=0.0, revert_prob=0.0)

    be_zero = breakeven_spread_bp(pool_buy, pool_sell, "uniswap_v4", env=env)
    be_aave = breakeven_spread_bp(pool_buy, pool_sell, "aave_v3", env=env)
    assert math.isclose(be_zero, (1.0 / (0.9995**2) - 1.0) * 10_000.0, rel_tol=1e-9)
    assert math.isclose(be_aave, (1.0005 / (0.9995**2) - 1.0) * 10_000.0, rel_tol=1e-9)
    assert be_zero < 12.5 < be_aave

    for zero_prov in ("balancer_v2", "balancer_v3", "morpho_blue", "uniswap_v4"):
        ev = evaluate_two_pool_arb(pool_buy, pool_sell, zero_prov, env=env)
        assert ev.executable is True
        assert ev.flashloan_fee_usd == 0.0
        assert ev.expected_net_profit_usd > 0.0

    ev_aave = evaluate_two_pool_arb(pool_buy, pool_sell, "aave_v3", env=env)
    assert ev_aave.executable is False
    assert ev_aave.optimal_borrow_usd == 0.0
    assert ev_aave.reject_reason == "no_positive_gross_spread"

    # Legacy dYdX must be strictly rejected even on huge spreads
    huge_sell = _make_pool("sell_huge", price=1100.0, depth_quote=5_000_000.0, fee_bp=5.0)
    ev_dydx = evaluate_two_pool_arb(pool_buy, huge_sell, "dydx_solo_legacy", env=env)
    assert ev_dydx.executable is False
    assert ev_dydx.reject_reason == "provider_deprecated"
    assert math.isinf(breakeven_spread_bp(pool_buy, huge_sell, "dydx_solo_legacy", env=env))


def test_closed_form_all_in_breakeven_spread_exactness():
    """Verify breakeven_spread_bp matches exact sign flip of expected_net_profit_usd."""
    env = ExecutionEnvironment(
        gas_cost_usd=18.0,
        builder_tip_frac=0.90,
        revert_prob=0.12,
        revert_gas_usd=10.0,
    )
    pool_buy = _make_pool("p_buy", price=2000.0, depth_quote=1_500_000.0, fee_bp=5.0)
    pool_ref = _make_pool("p_ref", price=2050.0, depth_quote=1_200_000.0, fee_bp=30.0)

    for prov in ("uniswap_v4", "aave_v3"):
        be_bp = breakeven_spread_bp(pool_buy, pool_ref, prov, env=env)
        assert math.isfinite(be_bp) and be_bp > 35.0

        # Just below break-even -> strictly rejected (<= 0 expected profit)
        p_below = 2000.0 * (1.0 + (be_bp - 0.05) / 10_000.0)
        sell_below = AmmPool(
            pool_id="s_below",
            venue="sushiswap",
            chain="ethereum",
            base_token="WETH",
            quote_token="USDC",
            reserve_quote=p_below * pool_ref.reserve_base,
            reserve_base=pool_ref.reserve_base,
            fee_bp=30.0,
        )
        ev_below = evaluate_two_pool_arb(pool_buy, sell_below, prov, env=env)
        assert ev_below.executable is False
        assert ev_below.expected_net_profit_usd < 0.0

        # Just above break-even -> strictly executable (> 0 expected profit)
        p_above = 2000.0 * (1.0 + (be_bp + 0.05) / 10_000.0)
        sell_above = AmmPool(
            pool_id="s_above",
            venue="sushiswap",
            chain="ethereum",
            base_token="WETH",
            quote_token="USDC",
            reserve_quote=p_above * pool_ref.reserve_base,
            reserve_base=pool_ref.reserve_base,
            fee_bp=30.0,
        )
        ev_above = evaluate_two_pool_arb(pool_buy, sell_above, prov, env=env)
        assert ev_above.executable is True
        assert ev_above.expected_net_profit_usd > 0.0


# ---------------------------------------------------------------------------
# 3. MEV builder auction share + gas + revert cost filtering
# ---------------------------------------------------------------------------


def test_mev_builder_tip_gas_and_revert_filtering():
    # Moderate 25 bp dislocation on $400k pools (5 bp DEX fee each)
    p_buy_eth = _make_pool("eth_buy", chain="ethereum", price=3000.0, depth_quote=400_000.0, fee_bp=5.0)
    p_sell_eth = _make_pool("eth_sell", chain="ethereum", price=3007.5, depth_quote=400_000.0, fee_bp=5.0)

    p_buy_hl = _make_pool(
        "hl_buy", venue="hyperevm_dex", chain="hyperevm", price=3000.0, depth_quote=400_000.0, fee_bp=5.0
    )
    p_sell_hl = _make_pool(
        "hl_sell", venue="hyperevm_dex", chain="hyperevm", price=3007.5, depth_quote=400_000.0, fee_bp=5.0
    )

    eth_l1_pbs = ExecutionEnvironment(
        gas_cost_usd=30.0,
        builder_tip_frac=0.92,
        revert_prob=0.15,
        revert_gas_usd=15.0,
    )
    hyperevm_env = ExecutionEnvironment(
        gas_cost_usd=0.05,
        builder_tip_frac=0.05,
        revert_prob=0.02,
        revert_gas_usd=0.02,
    )

    ev_eth = evaluate_two_pool_arb(p_buy_eth, p_sell_eth, "uniswap_v4", env=eth_l1_pbs)
    ev_hl = evaluate_two_pool_arb(p_buy_hl, p_sell_hl, "uniswap_v4", env=hyperevm_env)

    # Identical gross profit on identical reserves, but ETH L1 PBS + gas + revert kills it
    assert math.isclose(ev_eth.gross_profit_usd, ev_hl.gross_profit_usd, rel_tol=1e-12)
    assert ev_eth.gross_profit_usd > 0.0
    assert ev_eth.executable is False
    assert ev_eth.expected_net_profit_usd < 0.0
    assert ev_eth.reject_reason in {"gas_dominated", "mev_or_revert_dominated"}

    assert ev_hl.executable is True
    assert ev_hl.expected_net_profit_usd > 0.0
    assert ev_hl.builder_tip_usd == pytest.approx(
        0.05 * (ev_hl.gross_profit_usd - hyperevm_env.gas_cost_usd), rel=1e-12
    )

    # Scanner strictly filters out ETH L1 loser and keeps HyperEVM winner
    ops = scan_opportunities(
        [p_buy_eth, p_sell_eth, p_buy_hl, p_sell_hl],
        env_by_chain={"ethereum": eth_l1_pbs, "hyperevm": hyperevm_env},
    )
    assert len(ops) == 1
    assert ops[0].chain == "hyperevm"
    assert ops[0].buy_pool_id == "hl_buy"
    assert ops[0].sell_pool_id == "hl_sell"


def test_scanner_rejects_cross_chain_and_unprofitable_arbs():
    p_eth = _make_pool("eth_cheap", chain="ethereum", price=2500.0, depth_quote=1_000_000.0, fee_bp=5.0)
    p_sol = _make_pool("sol_rich", chain="solana", price=3500.0, depth_quote=1_000_000.0, fee_bp=5.0)
    # Huge spread across different chains must NEVER be paired as a single atomic flashloan
    ops = scan_opportunities([p_eth, p_sol])
    assert ops == []

    # Same-chain tight spread below gas cost is strictly rejected
    p1 = _make_pool("p1", chain="ethereum", price=3000.0, depth_quote=100_000.0, fee_bp=30.0)
    p2 = _make_pool("p2", chain="ethereum", price=3010.0, depth_quote=100_000.0, fee_bp=30.0)
    assert scan_opportunities([p1, p2], env=ExecutionEnvironment(gas_cost_usd=5.0)) == []


# ---------------------------------------------------------------------------
# 4. Cross-venue CEX-DEX / Perp-DEX break-even comparator
# ---------------------------------------------------------------------------


def test_cross_venue_comparator_regime_boundaries():
    # Regime A: Tight 16 bp recurring spread on Ethereum L1 (high gas + 90% PBS tip)
    # -> Pre-positioned inventory/margin beats atomic flashloan decisively.
    comp_inv = compare_atomic_vs_inventory(
        notional_usd=50_000.0,
        gross_spread_bp=16.0,
        provider="aave_v3",
        atomic_leg1_fee_bp=5.0,
        atomic_leg2_fee_bp=5.0,
        atomic_impact_bp=1.0,
        atomic_env=ExecutionEnvironment(
            gas_cost_usd=25.0, builder_tip_frac=0.90, revert_prob=0.10, revert_gas_usd=12.0
        ),
        inv_cex_fee_bp=4.5,
        inv_dex_fee_bp=4.5,
        inv_slippage_bp=1.0,
        inv_gas_usd=0.0,
        cex_leverage=4.0,
        dex_leverage=4.0,
        capital_cost_annual=0.08,
        rebalance_horizon_hours=12.0,
        rebalance_fixed_usd=0.50,
        leg_latency_seconds=0.25,
        annual_volatility=0.60,
    )
    assert comp_inv.winner == "prepositioned_inventory"
    assert comp_inv.inventory_net_profit_usd > 0.0
    assert comp_inv.inventory_net_profit_usd > comp_inv.atomic_net_profit_usd
    assert comp_inv.inventory_breakeven_spread_bp < comp_inv.atomic_breakeven_spread_bp

    # Regime B: Large episodic 65 bp dislocation on HyperEVM/L2 with 0 bp flashloan,
    # low gas, low builder tip, high volatility & slow cross-venue leg latency
    # -> Zero-fee atomic flashloan wins cleanly over pre-positioned inventory.
    comp_atom = compare_atomic_vs_inventory(
        notional_usd=250_000.0,
        gross_spread_bp=65.0,
        provider="uniswap_v4",
        atomic_leg1_fee_bp=5.0,
        atomic_leg2_fee_bp=5.0,
        atomic_impact_bp=4.0,
        atomic_env=ExecutionEnvironment(
            gas_cost_usd=0.10, builder_tip_frac=0.05, revert_prob=0.01, revert_gas_usd=0.05
        ),
        inv_cex_fee_bp=4.5,
        inv_dex_fee_bp=7.0,
        inv_slippage_bp=6.0,
        inv_gas_usd=0.10,
        cex_leverage=2.0,
        dex_leverage=1.0,
        capital_cost_annual=0.12,
        rebalance_horizon_hours=72.0,
        rebalance_fixed_usd=5.0,
        leg_latency_seconds=4.0,
        annual_volatility=1.20,
    )
    assert comp_atom.winner == "atomic_flashloan"
    assert comp_atom.atomic_net_profit_usd > comp_atom.inventory_net_profit_usd
    assert comp_atom.advantage_atomic_usd > 0.0

    # Regime C: Spread below all fees -> neither wins
    comp_none = compare_atomic_vs_inventory(
        notional_usd=20_000.0,
        gross_spread_bp=3.0,
        provider="balancer_v3",
    )
    assert comp_none.winner == "neither"
    assert comp_none.atomic_net_profit_usd < 0.0
    assert comp_none.inventory_net_profit_usd < 0.0


# ---------------------------------------------------------------------------
# 5. Deterministic repeatability & strict lookahead-free causality
# ---------------------------------------------------------------------------


def test_deterministic_repeatability_and_order_invariance():
    pools = [
        _make_pool("pool_a", chain="hyperevm", price=100.0, depth_quote=500_000.0, fee_bp=5.0),
        _make_pool("pool_b", chain="hyperevm", price=101.2, depth_quote=600_000.0, fee_bp=5.0),
        _make_pool("pool_c", chain="hyperevm", price=102.0, depth_quote=450_000.0, fee_bp=10.0),
        _make_pool("sol_1", chain="solana", price=150.0, depth_quote=800_000.0, fee_bp=5.0),
        _make_pool("sol_2", chain="solana", price=151.5, depth_quote=700_000.0, fee_bp=5.0),
    ]
    env = ExecutionEnvironment(gas_cost_usd=0.05, builder_tip_frac=0.05, revert_prob=0.01)

    res1 = scan_opportunities(pools, env=env)
    res2 = scan_opportunities(list(reversed(pools)), env=env)
    assert res1 == res2
    assert len(res1) >= 3
    # Strictly sorted descending by expected_net_profit_usd
    profits = [op.expected_net_profit_usd for op in res1]
    assert profits == sorted(profits, reverse=True)


def test_lookahead_free_causal_stream_and_staleness_guards():
    """Mutating every snapshot strictly after `cutoff` changes NOTHING at or before `cutoff`."""
    base_ts = 1_700_000_000_000
    n_steps = 20
    cutoff = 9

    rng_a = np.random.default_rng(999)
    base_prices = [(2000.0 + float(rng_a.normal(0, 4)), 2015.0 + float(rng_a.normal(0, 4))) for _ in range(n_steps)]

    stream_clean = [
        (
            base_ts + t * 1_000,
            [
                _make_pool("hl_a", chain="hyperevm", price=p1, depth_quote=500_000.0, fee_bp=5.0, timestamp_ms=base_ts + t * 1_000),
                _make_pool("hl_b", chain="hyperevm", price=p2, depth_quote=500_000.0, fee_bp=5.0, timestamp_ms=base_ts + t * 1_000),
            ],
        )
        for t, (p1, p2) in enumerate(base_prices)
    ]
    stream_mutated = [
        (
            base_ts + t * 1_000,
            [
                _make_pool(
                    "hl_a",
                    chain="hyperevm",
                    price=(p1 if t <= cutoff else 500.0),
                    depth_quote=(500_000.0 if t <= cutoff else 9_000_000.0),
                    fee_bp=5.0,
                    timestamp_ms=base_ts + t * 1_000,
                ),
                _make_pool(
                    "hl_b",
                    chain="hyperevm",
                    price=(p2 if t <= cutoff else 4500.0),
                    depth_quote=(500_000.0 if t <= cutoff else 9_000_000.0),
                    fee_bp=5.0,
                    timestamp_ms=base_ts + t * 1_000,
                ),
            ],
        )
        for t, (p1, p2) in enumerate(base_prices)
    ]

    env = ExecutionEnvironment(gas_cost_usd=0.05, builder_tip_frac=0.05, max_quote_age_ms=2_000)
    out_clean = scan_opportunity_stream(stream_clean, env=env)
    out_mutated = scan_opportunity_stream(stream_mutated, env=env)

    # Bit-for-bit identical on every step <= cutoff
    assert out_clean[: cutoff + 1] == out_mutated[: cutoff + 1]
    # Mutated future clearly differs after cutoff (proving test has power)
    assert out_clean[cutoff + 1 :] != out_mutated[cutoff + 1 :]

    # Summary helper sanity check
    summary = summarize_stream_pnl(out_clean)
    assert summary["steps"] == float(n_steps)
    assert summary["total_top_profit_usd"] > 0.0

    # Future-timestamped and stale pools strictly rejected by scan_opportunities
    as_of = base_ts + 10_000
    fresh = _make_pool("fresh", chain="hyperevm", price=100.0, depth_quote=500_000.0, fee_bp=5.0, timestamp_ms=as_of - 500)
    future = _make_pool("future", chain="hyperevm", price=120.0, depth_quote=500_000.0, fee_bp=5.0, timestamp_ms=as_of + 1)
    stale = _make_pool("stale", chain="hyperevm", price=120.0, depth_quote=500_000.0, fee_bp=5.0, timestamp_ms=as_of - 5_000)

    assert scan_opportunities([fresh, future], env=env, as_of_ms=as_of) == []
    assert scan_opportunities([fresh, stale], env=env, as_of_ms=as_of) == []


# ---------------------------------------------------------------------------
# 6. Static safety invariant: ZERO wallet / key / web3 / signing / network I/O
# ---------------------------------------------------------------------------


def test_static_safety_invariant_zero_keys_web3_signing_or_io():
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    allowed_top_imports = {"__future__", "dataclasses", "math", "typing", "numpy"}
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
        "socket",
        "subprocess",
        "os",
        "pathlib",
    }

    imported_roots = set()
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

    # Ensure zero forbidden signing / key / tx-broadcast identifiers anywhere in AST or code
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
