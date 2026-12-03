import ast
import hashlib
import json
import subprocess
import sys
from dataclasses import asdict, replace
from decimal import Decimal, localcontext
from pathlib import Path

import pytest

from apex import mev_profit_optimizer as mpo
from apex.mev_profit_optimizer import (
    ArbCycle,
    BundleCandidate,
    ConcentratedPoolLiquidity,
    ConstantProductPool,
    CycleHop,
    FlashLenderLiquidity,
    HyperEvmGasPolicy,
    TickSegment,
    UnderwaterPosition,
)
from apex.replay_harness import prove_causality

D = Decimal
NOW = 1_795_000_000_000
SEEN = NOW - 100
GAMMA = D("0.997")
ROOT = Path(__file__).resolve().parents[1]


def v2(pid, t0, t1, r0, r1, fee="0.003", seen=SEEN):
    return ConstantProductPool(pid, t0, t1, D(r0), D(r1), fee, seen)


def policy(**overrides):
    base = dict(base_fee_gwei="0.5", hype_usd=30, observed_ms=SEEN, daily_gas_budget_left_hype=10)
    return HyperEvmGasPolicy(**(base | overrides))


def lenders(morpho=1_820_000, hyperlend=5_000_000, asset="USDT0"):
    rows = []
    if morpho is not None:
        rows.append(FlashLenderLiquidity(mpo.MORPHO_ZERO_FEE, asset, morpho, SEEN))
    if hyperlend is not None:
        rows.append(FlashLenderLiquidity(mpo.HYPERLEND_4BP, asset, hyperlend, SEEN))
    return rows


CHEAP = v2("cheap_v2", "WHYPE", "USDT0", 100_000, 3_000_000)
RICH = v2("rich_v2", "WHYPE", "USDT0", 80_000, 2_480_000)
FAIR = v2("fair_v2", "WHYPE", "USDT0", 80_000, 2_400_000)


def two_pool_cycle(buy=CHEAP, sell=RICH, cycle_id="two_pool"):
    return ArbCycle(cycle_id, "USDT0", 1, [CycleHop(buy, "USDT0"), CycleHop(sell, "WHYPE")], 350_000)


def cl_pool(pid="cl_WHYPE_USDT0", seen=SEEN, segments=None, tick=34_013, fee="0.0005"):
    segments = segments if segments is not None else [TickSegment(32_000, 33_500, 1_500_000), TickSegment(33_500, 34_600, 4_000_000),
                            TickSegment(34_600, 36_000, 1_200_000)]
    return ConcentratedPoolLiquidity(pid, "WHYPE", "USDT0", fee, tick, segments, seen)


HYPE_BTC = v2("hype_btc_v2", "WHYPE", "UBTC", 90_000, 30)
BTC_USD = v2("btc_usd_v2", "UBTC", "USDT0", 40, 3_640_000)


def tri_cycle(first=None):
    return ArbCycle("tri", "USDT0", 1, [CycleHop(first or cl_pool(), "USDT0"), CycleHop(HYPE_BTC, "WHYPE"),
                                        CycleHop(BTC_USD, "UBTC")], 500_000)


THIN = v2("thin_v2", "WHYPE", "USDT0", 10_000, 300_000)
DEEP = v2("deep_v2", "WHYPE", "USDT0", 10_000_000, 300_000_000)
BORROWER = "0x" + "ab" * 20


def whale(**overrides):
    base = dict(position_id="whale", borrower=BORROWER, debt_asset="USDT0", debt_amount_usd=2_000_000,
                collateral_asset="WHYPE", collateral_amount_usd=2_050_000, health_factor="0.97",
                liquidation_bonus_bps=500, collateral_price_usd=30, observed_ms=SEEN, swap_pool=THIN)
    return UnderwaterPosition(**(base | overrides))


def arb(cycle=None, **kw):
    kw.setdefault("lenders", lenders())
    kw.setdefault("policy", policy())
    return mpo.optimize_multi_hop_arb(cycle or two_pool_cycle(), now_ms=NOW, **kw)


def liquidate(position=None, **kw):
    kw.setdefault("lenders", lenders())
    kw.setdefault("policy", policy())
    return mpo.optimize_flash_liquidation(position or whale(), now_ms=NOW, **kw)


def profit(x, cycle=None, lender=mpo.MORPHO_ZERO_FEE):
    return mpo.cycle_trade_profit_usd(cycle or two_pool_cycle(), x, lender=lender, now_ms=NOW)


def closed_form_two_pool(premium):
    with localcontext() as ctx:
        ctx.prec = 60
        a = GAMMA * GAMMA * D(100_000) * D(2_480_000)
        b = D(3_000_000) * D(80_000)
        c = GAMMA * (D(80_000) + GAMMA * D(100_000))
        return ((a * b / (1 + premium)).sqrt() - b) / c


# ---------------------------------------------------------------------------------------------------------------
# Lane A invariants
# ---------------------------------------------------------------------------------------------------------------
def test_offline_flags_and_schema():
    assert mpo.PAPER_SHADOW_ONLY is True
    assert mpo.LIVE_ORDER_CAPABLE is False
    assert mpo.SCHEMA == "apex.mev_profit_optimizer.v1"


def test_module_imports_no_live_money_path_or_network_code():
    tree = ast.parse((ROOT / "apex" / "mev_profit_optimizer.py").read_text(encoding="utf-8"))
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            modules.add(node.module or "")
    forbidden = ("apex.live", "apex.desk.execution", "apex.fund.ledger", "apex.ratelimit", "apex.risk_guardrails",
                 "socket", "requests", "urllib", "http", "aiohttp", "websocket", "web3", "eth_account", "subprocess")
    assert not [m for m in modules if m.startswith(forbidden)]
    assert not [m for m in modules if m.startswith("apex")]


def test_hyperevm_constants_match_the_sealed_kit():
    assert mpo.SMALL_BLOCK_GAS_LIMIT == 3_000_000
    assert mpo.SMALL_BLOCK_SAFE_GAS == 2_700_000
    assert mpo.DEFAULT_MAX_TX_GAS == 2_500_000
    assert mpo.FLASH_PREMIUM == {mpo.MORPHO_ZERO_FEE: D(0), mpo.HYPERLEND_4BP: D("0.0004")}
    assert (mpo.DEFAULT_BID_SHARE, mpo.MAX_BID_SHARE) == (D("0.30"), D("0.85"))
    kit = (ROOT / "mev_bot" / "keeper_engine.mjs").read_text(encoding="utf-8")
    assert '"APEX_PRIORITY_BID_SHARE", 0.3, { min: 0, max: 0.85 }' in kit
    assert '"APEX_LIQ_PRIORITY_BID_SHARE", 0.7, { min: 0, max: 0.85 }' in kit
    assert "95n * 10n ** 16n ? 1 : 0.5" in kit


# ---------------------------------------------------------------------------------------------------------------
# Closed-form V2 sizing
# ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("lender", [mpo.MORPHO_ZERO_FEE, mpo.HYPERLEND_4BP])
def test_closed_form_matches_independent_formula(lender):
    rows = {row["lender"]: row for row in arb()["per_lender"]}
    expected = closed_form_two_pool(mpo.FLASH_PREMIUM[lender])
    assert abs(rows[lender]["optimal_borrow_amount"] - expected) <= D("1e-18")
    assert rows[lender]["method"] == mpo.METHOD_CLOSED_FORM


@pytest.mark.parametrize("eps", ["1e-15", "1e-12", "1e-9", "1e-6", "1e-4", "1e-2", "0.25"])
def test_closed_form_finite_difference_never_beats_optimum(eps):
    x = arb()["optimal_borrow_amount"]
    best = profit(x)
    step = x * D(eps)
    assert profit(x - step) <= best
    assert profit(x + step) <= best


@pytest.mark.parametrize("size", [1_000, 10_000, 50_000])
def test_closed_form_beats_every_fixed_grid_size(size):
    result = arb()
    gas = result["gas_base_cost_usd"]
    assert result["net_profit_before_bid_usd"] > profit(D(size)) - gas
    grid = {row["size_usd"]: row for row in result["fixed_grid"]}
    assert result["net_profit_before_bid_usd"] >= grid[D(size)]["net_profit_before_bid_usd"]


def test_uplift_versus_grid_is_reported_exactly():
    result = arb()
    best_grid = result["best_fixed_grid_net_usd"]
    assert best_grid == max(r["net_profit_before_bid_usd"] for r in result["fixed_grid"])
    expected = (result["net_profit_before_bid_usd"] - best_grid) / best_grid * 100
    assert abs(result["uplift_vs_fixed_grid_pct"] - expected) < D("1e-4")
    assert result["uplift_vs_fixed_grid_pct"] > 0


def test_closed_form_proves_concavity_and_first_order_condition():
    proof = arb()["optimality_proof"]
    assert proof["second_derivative_usd_per_unit2"] < 0
    assert abs(proof["first_derivative_usd_per_unit"]) < D("1e-15")
    assert proof["marginal_rate_at_zero"] > proof["break_even_rate"] == 1
    assert proof["perturbations_never_beat_optimum"] is True
    assert proof["concave_second_difference"] is True


def test_golden_section_agrees_with_closed_form_on_v2_cycle():
    closed = arb()
    golden = arb(method=mpo.METHOD_GOLDEN)
    assert golden["method"] == mpo.METHOD_GOLDEN
    assert abs(golden["optimal_borrow_amount"] - closed["optimal_borrow_amount"]) < D("1e-12")
    assert abs(golden["trade_profit_usd"] - closed["trade_profit_usd"]) <= D("1e-8")


def test_two_pool_wrapper_equals_cycle_optimizer():
    wrapped = mpo.optimize_two_pool_arb(CHEAP, RICH, borrow_asset="USDT0", borrow_asset_price_usd=1,
                                        lenders=lenders(), policy=policy(), now_ms=NOW, cycle_id="two_pool",
                                        gas_estimate=350_000)
    assert wrapped == arb()


def test_mapping_inputs_match_dataclass_inputs():
    assert arb(asdict(two_pool_cycle()), lenders=[asdict(row) for row in lenders()],
               policy=asdict(policy())) == arb()


def test_no_mispricing_is_unprofitable_and_not_executable():
    result = arb(two_pool_cycle(sell=v2("same_v2", "WHYPE", "USDT0", 100_000, 3_000_000)))
    assert result["optimal_borrow_amount"] == 0
    assert result["status"] == "UNPROFITABLE_REVERT_GUARD"
    assert result["executable"] is False


def test_edge_below_fees_sizes_to_zero():
    # 0.5 % edge against 0.6 % of pool fees.
    result = arb(two_pool_cycle(sell=v2("tiny_edge_v2", "WHYPE", "USDT0", 80_000, 2_412_000)))
    assert result["optimal_borrow_amount"] == 0
    assert result["optimality_proof"]["marginal_rate_at_zero"] < 1


def test_gross_minus_flash_fee_equals_trade_profit():
    result = arb(lenders=lenders(morpho=None))
    assert result["recommended_lender"] == mpo.HYPERLEND_4BP
    assert abs(result["gross_profit_usd"] - result["flash_fee_usd"] - result["trade_profit_usd"]) <= D("2e-8")
    assert result["flash_fee_usd"] > 0


# ---------------------------------------------------------------------------------------------------------------
# Lender selection
# ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("x", ["1000", "12345.678", "18000"])
def test_morpho_beats_hyperlend_by_exactly_the_four_bp_fee_at_equal_size(x):
    gap = profit(D(x)) - profit(D(x), lender=mpo.HYPERLEND_4BP)
    assert gap == D(x) * D("0.0004")


def test_morpho_optimum_dominates_hyperlend_optimum_plus_its_fee():
    rows = {row["lender"]: row for row in arb()["per_lender"]}
    morpho, hyper = rows[mpo.MORPHO_ZERO_FEE], rows[mpo.HYPERLEND_4BP]
    x_h = hyper["optimal_borrow_amount"]
    fee = x_h * D("0.0004")
    assert profit(morpho["optimal_borrow_amount"]) >= profit(x_h, lender=mpo.HYPERLEND_4BP) + fee
    assert morpho["optimal_borrow_amount"] > x_h
    assert arb()["recommended_lender"] == mpo.MORPHO_ZERO_FEE


def test_hyperlend_wins_when_morpho_is_short_of_liquidity():
    result = arb(lenders=lenders(morpho=500))
    rows = {row["lender"]: row for row in result["per_lender"]}
    assert rows[mpo.MORPHO_ZERO_FEE]["bound"] == "LENDER_LIQUIDITY"
    assert rows[mpo.MORPHO_ZERO_FEE]["optimal_borrow_amount"] == 500
    assert result["recommended_lender"] == mpo.HYPERLEND_4BP


def test_lender_liquidity_bounds_the_optimum():
    result = arb(lenders=lenders(morpho=5_000, hyperlend=None))
    assert result["optimal_borrow_amount"] == 5_000
    assert result["bound"] == "LENDER_LIQUIDITY"
    assert result["optimality_proof"]["first_derivative_usd_per_unit"] > 0


def test_no_lender_for_asset_fails_closed():
    result = arb(lenders=lenders(asset="UBTC"))
    assert result["status"] == "NO_FLASH_LIQUIDITY"
    assert result["executable"] is False and result["recommended_lender"] is None


def test_unknown_lender_rejected():
    with pytest.raises(ValueError, match="lender"):
        arb(lenders=[FlashLenderLiquidity("AAVE_9BP", "USDT0", 1, SEEN)])


def test_duplicate_lender_rows_rejected():
    with pytest.raises(ValueError, match="duplicate"):
        arb(lenders=lenders() + lenders())


# ---------------------------------------------------------------------------------------------------------------
# Concentrated liquidity and 3-hop cycles
# ---------------------------------------------------------------------------------------------------------------
def _parsed_cl(**kw):
    with localcontext(mpo._CTX):
        return mpo._parse_pool(cl_pool(**kw), NOW, mpo.DEFAULT_MAX_AGE_MS)


def test_cl_small_swap_trades_at_the_pool_price_net_of_fee():
    pool = _parsed_cl()
    with localcontext(mpo._CTX):
        price = pool.sqrt_price ** 2
        out = mpo._cl_swap(pool, D("0.001"), True) * 1000      # 0.001 WHYPE in
        assert abs(out / (price * (1 - D("0.0005"))) - 1) < D("1e-8")
        back = mpo._cl_swap(pool, D("0.001"), False) * 1000    # 0.001 USDT0 in
        assert abs(back * price / (1 - D("0.0005")) - 1) < D("1e-8")


def test_cl_swap_crosses_ticks_and_caps_at_total_liquidity():
    pool = _parsed_cl()
    with localcontext(mpo._CTX):
        sp = pool.sqrt_price
        total0 = sum(liq * (1 / max(sp, lo) - 1 / hi) for lo, hi, liq in pool.segments if hi > sp)
        assert mpo._cl_swap(pool, D(10) ** 12, False) == total0
        capacity = mpo._cl_capacity(pool, False)
        assert mpo._cl_swap(pool, capacity, False) == pytest.approx(total0, rel=1e-30)


def test_cl_swap_is_concave_across_tick_crossings():
    pool = _parsed_cl(segments=[TickSegment(33_900, 34_020, 400_000), TickSegment(34_020, 34_100, 50_000)])
    with localcontext(mpo._CTX):
        outs = [mpo._cl_swap(pool, D(step) * 200, False) for step in range(40)]
        marginals = [b - a for a, b in zip(outs, outs[1:])]
        assert all(later <= earlier for earlier, later in zip(marginals, marginals[1:]))
        assert marginals[-1] < marginals[0] / 2


def test_cl_swap_jumps_liquidity_gaps():
    gapped = _parsed_cl(segments=[TickSegment(33_000, 34_050, 2_000_000), TickSegment(34_400, 35_000, 2_000_000)])
    with localcontext(mpo._CTX):
        cap_first = mpo._cl_capacity(
            mpo._parse_pool(cl_pool(segments=[TickSegment(33_000, 34_050, 2_000_000)]), NOW, 5_000), False)
        before = mpo._cl_swap(gapped, cap_first, False)
        after = mpo._cl_swap(gapped, cap_first + 10, False)
        rate_after_gap = (after - before) / 10
        assert rate_after_gap < 1 / mpo._sqrt_at_tick(34_400) ** 2


def test_three_hop_v3_v2_cycle_beats_fixed_grid_with_golden_section():
    result = arb(tri_cycle())
    assert result["method"] == mpo.METHOD_GOLDEN
    assert result["hop_count"] == 3
    assert result["status"] == "PROFITABLE_SIM_ONLY"
    assert result["uplift_vs_fixed_grid_pct"] > 0
    for row in result["fixed_grid"]:
        if row["net_profit_before_bid_usd"] is not None:
            assert result["net_profit_before_bid_usd"] >= row["net_profit_before_bid_usd"]


@pytest.mark.parametrize("eps", ["1e-12", "1e-9", "1e-6", "1e-3", "0.1"])
def test_three_hop_perturbations_never_beat_golden_optimum(eps):
    cycle = tri_cycle()
    x = arb(cycle)["optimal_borrow_amount"]
    best = profit(x, cycle)
    assert profit(x * (1 - D(eps)), cycle) <= best
    assert profit(x * (1 + D(eps)), cycle) <= best


def test_three_hop_all_v2_uses_closed_form_and_agrees_with_golden():
    v2_first = v2("v2_first", "WHYPE", "USDT0", 100_000, 3_000_000)
    cycle = tri_cycle(first=v2_first)
    closed = arb(cycle)
    golden = arb(cycle, method=mpo.METHOD_GOLDEN)
    assert closed["method"] == mpo.METHOD_CLOSED_FORM
    assert abs(closed["optimal_borrow_amount"] - golden["optimal_borrow_amount"]) < D("1e-12")


def test_cl_first_leg_capacity_bounds_the_optimum():
    narrow = cl_pool("narrow_cl", segments=[TickSegment(34_000, 34_020, 1_000_000)])
    rich = v2("very_rich_v2", "WHYPE", "USDT0", 1_000_000, 40_000_000)
    cycle = ArbCycle("capacity", "USDT0", 1, [CycleHop(narrow, "USDT0"), CycleHop(rich, "WHYPE")], 350_000)
    result = arb(cycle)
    assert result["bound"] == "POOL_CAPACITY"
    with localcontext(mpo._CTX):
        cap = mpo._cl_capacity(mpo._parse_pool(narrow, NOW, 5_000), False)
    assert result["optimal_borrow_amount"] == cap.quantize(D("1e-18"), rounding="ROUND_FLOOR")


def test_closed_form_method_rejected_for_concentrated_cycle():
    with pytest.raises(ValueError, match="all-V2"):
        arb(tri_cycle(), method=mpo.METHOD_CLOSED_FORM)


def test_unknown_method_rejected():
    with pytest.raises(ValueError, match="method"):
        arb(method="BRUTE")


@pytest.mark.parametrize("hops, message", [
    ([CycleHop(CHEAP, "USDT0")], "2 to 4 hops"),
    ([CycleHop(CHEAP, "USDT0"), CycleHop(HYPE_BTC, "WHYPE")], "does not return"),
    ([CycleHop(CHEAP, "USDT0"), CycleHop(BTC_USD, "UBTC")], "does not follow"),
    ([CycleHop(CHEAP, "USDT0"), CycleHop(CHEAP, "WHYPE")], "reused"),
    ([CycleHop(CHEAP, "UBTC"), CycleHop(RICH, "WHYPE")], "not in the pool|does not follow"),
])
def test_malformed_cycles_fail_closed(hops, message):
    with pytest.raises(ValueError, match=message):
        arb(ArbCycle("bad", "USDT0", 1, hops))


def test_default_gas_estimate_scales_with_hops():
    cycle = replace(two_pool_cycle(), gas_estimate=None)
    assert arb(cycle)["gas_estimate"] == mpo.BASE_CYCLE_GAS + 2 * mpo.HOP_GAS


# ---------------------------------------------------------------------------------------------------------------
# Flash liquidation
# ---------------------------------------------------------------------------------------------------------------
def test_partial_whale_liquidation_beats_full_close_on_thin_pool():
    result = liquidate()
    assert result["close_factor_applied"] == D("0.50")
    assert result["max_repayable_usd"] == 1_000_000
    assert result["partial_beats_full"] is True
    assert result["profit_at_max_repay_usd"] < 0 < result["net_profit_before_bid_usd"]
    assert result["optimal_fraction_of_max_repay"] < D("0.05")
    assert result["bound"] == "INTERIOR"
    assert result["status"] == "PROFITABLE_SIM_ONLY"


def test_liquidation_closed_form_matches_independent_formula():
    with localcontext() as ctx:
        ctx.prec = 60
        k = D("1.05") / 30
        a, b, c = D(300_000) * GAMMA * k, D(10_000), GAMMA * k
        expected = ((a * b).sqrt() - b) / c
    result = liquidate()
    assert abs(result["optimal_repay_debt_tokens"] - expected) <= D("1e-18")
    assert result["method"] == mpo.METHOD_CLOSED_FORM


def test_liquidation_marginal_bonus_equals_marginal_impact():
    result = liquidate()
    assert abs(result["marginal_bonus_minus_impact_usd_per_token"]) < D("1e-15")
    assert result["optimality_proof"]["second_derivative_usd_per_unit2"] < 0


@pytest.mark.parametrize("eps", ["1e-12", "1e-6", "1e-2", "0.5"])
def test_liquidation_perturbations_never_beat_optimum(eps):
    t = liquidate()["optimal_repay_debt_tokens"]
    f = lambda v: mpo.liquidation_trade_profit_usd(whale(), v, lender=mpo.MORPHO_ZERO_FEE, now_ms=NOW)
    assert f(t * (1 - D(eps))) <= f(t) >= f(t * (1 + D(eps)))


def test_liquidation_golden_agrees_with_closed_form():
    closed, golden = liquidate(), liquidate(method=mpo.METHOD_GOLDEN)
    assert abs(closed["optimal_repay_debt_tokens"] - golden["optimal_repay_debt_tokens"]) < D("1e-12")


@pytest.mark.parametrize("hf, close", [("0.97", D("0.50")), ("0.95", D("0.50")), ("0.9499", D(1)), ("0.5", D(1))])
def test_close_factor_switches_below_hf_095(hf, close):
    result = liquidate(whale(health_factor=hf, swap_pool=DEEP))
    assert result["close_factor_applied"] == close
    assert result["max_by_close_factor_usd"] == 2_000_000 * close


@pytest.mark.parametrize("hf", ["1", "1.0001", "2.5"])
def test_healthy_position_is_not_liquidatable(hf):
    result = liquidate(whale(health_factor=hf))
    assert result["status"] == "NOT_LIQUIDATABLE"
    assert result["executable"] is False and result["optimal_borrow_amount"] == 0


def test_deep_pool_liquidates_the_whole_close_factor():
    result = liquidate(whale(swap_pool=DEEP))
    assert result["bound"] == "CLOSE_FACTOR"
    assert result["optimal_repay_amount_usd"] == 1_000_000
    assert result["partial_beats_full"] is False


def test_collateral_caps_the_repay():
    result = liquidate(whale(health_factor="0.9", collateral_amount_usd=1_500_000, swap_pool=DEEP))
    assert result["bound"] == "COLLATERAL"
    assert abs(result["seized_collateral_usd"] - 1_500_000) < D("1e-6")


def test_zero_bonus_liquidation_hits_the_revert_guard():
    result = liquidate(whale(liquidation_bonus_bps=0))
    assert result["optimal_repay_debt_tokens"] == 0
    assert result["status"] == "UNPROFITABLE_REVERT_GUARD"
    assert result["executable"] is False


def test_revert_guard_never_below_1_2x_gas():
    result = liquidate()
    assert result["min_profit_guard_usd"] >= result["gas_base_cost_usd"] * D("1.2")
    assert result["min_profit_guard_usd"] <= result["trade_profit_usd"]


def test_same_asset_liquidation_repays_the_maximum():
    position = whale(collateral_asset="USDT0", collateral_price_usd=1, swap_pool=None)
    result = liquidate(position)
    assert result["bound"] == "CLOSE_FACTOR"
    assert result["gross_profit_usd"] == D("50000")


def test_liquidation_through_concentrated_pool_uses_golden_section():
    result = liquidate(whale(swap_pool=cl_pool()))
    assert result["method"] == mpo.METHOD_GOLDEN
    assert result["optimality_proof"]["perturbations_never_beat_optimum"] is True
    assert result["trade_profit_usd"] > 0


def test_liquidation_requires_a_matching_swap_pool():
    with pytest.raises(ValueError, match="swap-back pool"):
        liquidate(whale(swap_pool=None))
    with pytest.raises(ValueError, match="pay out|not in the pool"):
        liquidate(whale(swap_pool=HYPE_BTC))


def test_liquidation_morpho_preferred_and_hyperlend_fee_reported():
    morpho = liquidate()
    hyper = liquidate(lenders=lenders(morpho=None))
    assert morpho["recommended_lender"] == mpo.MORPHO_ZERO_FEE and morpho["flash_fee_usd"] == 0
    assert hyper["recommended_lender"] == mpo.HYPERLEND_4BP
    assert hyper["flash_fee_usd"] == (hyper["optimal_repay_amount_usd"] * D("0.0004")).quantize(
        D("1e-8"), rounding="ROUND_FLOOR")
    assert morpho["trade_profit_usd"] > hyper["trade_profit_usd"]


# ---------------------------------------------------------------------------------------------------------------
# Priority bid
# ---------------------------------------------------------------------------------------------------------------
def bid(net, gas=500_000, **kw):
    return mpo.plan_priority_bid(net, gas, policy(**kw), now_ms=NOW)


def test_default_bid_is_thirty_percent_of_net():
    result = bid(100)
    assert result["ok"] is True and result["limited_by"] == "share" and result["share_bp"] == 3000
    assert D("29.99999") < result["priority_bid_usd"] <= 30
    assert result["net_after_bid_usd"] >= 70


def test_bid_share_hard_capped_at_eighty_five_percent():
    result = bid(100, bid_share="0.9")
    assert result["share_bp"] == 8500
    assert result["priority_bid_usd"] <= 85


def test_per_tx_usd_cap_binds():
    result = bid(10_000)
    assert result["limited_by"] == "perTxCap"
    assert result["priority_bid_usd"] <= 250


def test_daily_priority_budget_binds():
    result = bid(10_000, daily_priority_budget_left_usd=40)
    assert result["limited_by"] == "dailyBudget"
    assert result["priority_bid_usd"] <= 40


def test_empty_daily_gas_budget_rejects():
    result = bid(100, daily_gas_budget_left_hype=0)
    assert result["ok"] is False and result["reason"] == "DAILY_GAS_BUDGET"


def test_net_at_or_below_min_profit_rejects():
    assert bid("0.5")["reason"] == "NET_AT_OR_BELOW_MIN_PROFIT_BEFORE_BID"
    assert bid("0.2")["ok"] is False


def test_bid_lowered_to_keep_net_above_min_profit():
    result = bid("0.6", bid_share="0.5")
    assert result["ok"] is True and result["limited_by"] == "minProfit"
    assert result["net_after_bid_usd"] >= D("0.5")


def test_bid_rejected_when_even_floor_breaches_min_profit():
    result = bid("0.5000001", bid_floor_gwei=1)
    assert result["ok"] is False and result["reason"] == "NET_AFTER_BID_AT_OR_BELOW_MIN_PROFIT"


def test_zero_per_tx_cap_rejects_below_floor():
    result = bid(100, max_priority_spend_usd=0)
    assert result["ok"] is False and result["reason"].startswith("PRIORITY_CAP_BELOW_FLOOR")


def test_bid_floor_above_cap_rejected():
    with pytest.raises(ValueError, match="bid_floor_gwei"):
        bid(100, bid_floor_gwei=10, max_priority_gwei=1)


@pytest.mark.parametrize("field, value", [("block_gas_limit", 3_000_001), ("max_tx_gas", 2_900_001),
                                          ("bid_share", "1.1"), ("profit_slack", "0.96"), ("hype_usd", 0)])
def test_policy_limits_fail_closed(field, value):
    with pytest.raises(ValueError):
        bid(100, **{field: value})


# ---------------------------------------------------------------------------------------------------------------
# Small-block bundle packing
# ---------------------------------------------------------------------------------------------------------------
RICH_BUDGETS = dict(daily_priority_budget_left_usd=100_000, max_priority_spend_usd=100_000,
                    daily_gas_budget_left_hype=1_000)


def cand(oid, net, gas=500_000, pools=None, lender=mpo.MORPHO_ZERO_FEE):
    return BundleCandidate(oid, gas, D(net), lender, pools or [f"pool_{oid}"])


def pack(cands, **kw):
    return mpo.pack_hyperevm_block_bundle(cands, policy=policy(**(RICH_BUDGETS | kw)), now_ms=NOW)


def test_bundle_fits_the_2_7m_safe_budget_of_the_3m_small_block():
    result = pack([cand(str(i), 100 - i, gas=800_000) for i in range(6)])
    assert result["block_gas_limit"] == 3_000_000 and result["safe_block_gas"] == 2_700_000
    assert result["gas_used"] <= 2_700_000
    assert len(result["included"]) == 3


def test_exact_packing_beats_greedy():
    result = pack([cand("A", 100, gas=2_000_000), cand("B", 80, gas=1_300_000), cand("C", 70, gas=1_300_000)])
    assert sorted(row["opportunity_id"] for row in result["included"]) == ["B", "C"]
    assert result["total_net_profit_after_bid_usd"] > D("0.7") * 100


def test_conflicting_pools_never_share_a_bundle():
    result = pack([cand("A", 100, pools=["p1", "p2"]), cand("B", 90, pools=["p2"]), cand("C", 50, pools=["p3"])])
    ids = [row["opportunity_id"] for row in result["included"]]
    assert ids == ["A", "C"]
    status = {row["opportunity_id"]: row["status"] for row in result["candidates"]}
    assert status["B"] == "NOT_SELECTED_CONFLICT_OR_GAS"


def test_gas_above_tx_cap_and_min_profit_rejected():
    result = pack([cand("big", 1_000, gas=2_600_000), cand("dust", "0.4"), cand("loser", "-5"), cand("ok", 10)])
    status = {row["opportunity_id"]: row["status"] for row in result["candidates"]}
    assert status == {"big": "REJECTED_GAS_ABOVE_TX_CAP", "dust": "REJECTED_NET_AT_OR_BELOW_MIN_PROFIT",
                      "loser": "REJECTED_NET_AT_OR_BELOW_MIN_PROFIT", "ok": "INCLUDED"}


def test_bundle_bids_follow_the_owner_rule_and_net_stays_above_min():
    result = pack([cand("A", 100), cand("B", 40)])
    for row in result["included"]:
        assert row["priority_bid_usd"] <= row["net_profit_before_bid_usd"] * D("0.30")
        assert row["net_profit_after_bid_usd"] > D("0.5")
    assert result["total_priority_bid_usd"] == sum(row["priority_bid_usd"] for row in result["included"])


def test_daily_priority_budget_is_consumed_across_the_bundle():
    result = pack([cand("A", 100), cand("B", 100), cand("C", 100)], daily_priority_budget_left_usd=40)
    assert result["total_priority_bid_usd"] <= 40
    assert len(result["included"]) == 2
    assert result["included"][1]["priority_bid"]["limited_by"] == "dailyBudget"


def test_candidate_limit_skips_the_tail():
    result = mpo.pack_hyperevm_block_bundle([cand(f"c{i:02d}", 100 - i) for i in range(20)],
                                            policy=policy(**RICH_BUDGETS), now_ms=NOW, max_candidates=16)
    status = {row["opportunity_id"]: row["status"] for row in result["candidates"]}
    assert [oid for oid, s in status.items() if s == "SKIPPED_CANDIDATE_LIMIT"] == ["c16", "c17", "c18", "c19"]


@pytest.mark.parametrize("bad, message", [
    ([cand("A", 10), cand("A", 20)], "duplicate"),
    ([cand("A", 10, lender="AAVE")], "lender"),
    ([BundleCandidate("A", 500_000, D(10), mpo.MORPHO_ZERO_FEE, [])], "empty"),
    ([BundleCandidate("A", 500_000, D("NaN"), mpo.MORPHO_ZERO_FEE, ["p"])], "finite"),
])
def test_bundle_inputs_fail_closed(bad, message):
    with pytest.raises(ValueError, match=message):
        pack(bad)


def test_empty_bundle_is_valid_and_zero():
    result = pack([])
    assert result["included"] == [] and result["gas_used"] == 0 and result["total_net_profit_after_bid_usd"] == 0


# ---------------------------------------------------------------------------------------------------------------
# Fail-closed inputs
# ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("reserve", [D("NaN"), D("Infinity"), D("-Infinity"), "nan", "inf", 1.5, True, None,
                                     "abc", -1, 0, D("-0.000001")])
def test_bad_v2_reserves_fail_closed(reserve):
    with pytest.raises(ValueError):
        arb(two_pool_cycle(buy=replace(CHEAP, reserve0=reserve)))


@pytest.mark.parametrize("segments, message", [
    ([TickSegment(33_000, 35_000, 0)], "positive"),
    ([TickSegment(33_000, 35_000, -5)], "positive|nonnegative"),
    ([TickSegment(35_000, 33_000, 10)], "below"),
    ([TickSegment(33_000, 34_500, 10), TickSegment(34_400, 35_000, 10)], "overlapping"),
    ([TickSegment(35_000, 36_000, 10)], "outside"),
    ([], "no liquidity"),
])
def test_bad_concentrated_liquidity_fails_closed(segments, message):
    with pytest.raises(ValueError, match=message):
        arb(tri_cycle(first=cl_pool(segments=segments)))


@pytest.mark.parametrize("fee", ["0.1000001", "1", "-0.001", 0.003])
def test_bad_fees_fail_closed(fee):
    with pytest.raises(ValueError):
        arb(two_pool_cycle(buy=replace(CHEAP, fee=fee)))


@pytest.mark.parametrize("seen, message", [(NOW - 5_001, "stale"), (NOW + 1, "lookahead")])
def test_stale_and_future_pools_fail_closed(seen, message):
    with pytest.raises(ValueError, match=message):
        arb(two_pool_cycle(buy=replace(CHEAP, observed_ms=seen)))


@pytest.mark.parametrize("seen, message", [(NOW - 10_000, "stale"), (NOW + 5, "lookahead")])
def test_stale_lender_policy_and_position_fail_closed(seen, message):
    with pytest.raises(ValueError, match=message):
        arb(lenders=[FlashLenderLiquidity(mpo.MORPHO_ZERO_FEE, "USDT0", 1_000, seen)])
    with pytest.raises(ValueError, match=message):
        arb(policy=policy(observed_ms=seen))
    with pytest.raises(ValueError, match=message):
        liquidate(whale(observed_ms=seen))


def test_unknown_mapping_fields_and_bool_clock_rejected():
    with pytest.raises(ValueError, match="unknown"):
        arb(asdict(two_pool_cycle()) | {"oracle_hint": 1})
    with pytest.raises(ValueError, match="integer"):
        arb(two_pool_cycle(buy=replace(CHEAP, observed_ms=True)))
    with pytest.raises(ValueError, match="integer"):
        mpo.optimize_multi_hop_arb(two_pool_cycle(), lenders=lenders(), policy=policy(), now_ms=float(NOW))


# ---------------------------------------------------------------------------------------------------------------
# Masking, snapshot and tamper evidence
# ---------------------------------------------------------------------------------------------------------------
def snapshot():
    return mpo.build_mev_optimizer_snapshot(**mpo.offline_sample_inputs())


def test_addresses_are_masked_everywhere():
    pool = replace(CHEAP, pool_id="0x337b56d87A6185cD46AF3Ac2cDF03CBC37070C30")
    result = arb(two_pool_cycle(buy=pool))
    assert result["pools_touched"][0] == "0x337b...0C30"
    assert liquidate()["borrower"] == "0xabab...abab"
    text = json.dumps(snapshot())
    assert not mpo._ADDRESS.search(text)
    assert "0x337b...0C30" in text and "borrower:0xabab...abab" in text


def test_snapshot_verifies_and_is_deterministic():
    first, second = snapshot(), snapshot()
    assert first == second
    assert mpo.verify_mev_optimizer_snapshot(first) is True
    assert first["summary"]["bundle_size"] == 3
    assert first["paper_shadow_only"] is True and first["live_order_capable"] is False


def test_snapshot_tamper_is_detected():
    snap = snapshot()
    snap["arbitrage"][0]["optimal_borrow_amount"] = "1"
    assert mpo.verify_mev_optimizer_snapshot(snap) is False


def _reseal(snap):
    payload = {k: v for k, v in snap.items() if k != "content_sha256"}
    return payload | {"content_sha256": hashlib.sha256(mpo._canonical_json(payload)).hexdigest()}


@pytest.mark.parametrize("mutate", [
    lambda s: s.update(live_order_capable=True),
    lambda s: s.update(paper_shadow_only=False),
    lambda s: s.update(schema="apex.mev_profit_optimizer.v0"),
    lambda s: s["bundle"].update(dry_run_only=False),
    lambda s: s["liquidations"][0].update(borrower=BORROWER),
    lambda s: s["summary"].update(now_ms=1.5),
])
def test_resealed_unsafe_snapshots_still_fail(mutate):
    snap = snapshot()
    mutate(snap)
    assert mpo.verify_mev_optimizer_snapshot(_reseal(snap)) is False


def test_snapshot_with_missing_or_extra_fields_fails():
    snap = snapshot()
    assert mpo.verify_mev_optimizer_snapshot({k: v for k, v in snap.items() if k != "bundle"}) is False
    assert mpo.verify_mev_optimizer_snapshot(snap | {"extra": 1}) is False
    assert mpo.verify_mev_optimizer_snapshot(snap | {"content_sha256": "0" * 63}) is False


def test_snapshot_rejects_duplicate_opportunity_ids():
    sample = mpo.offline_sample_inputs()
    sample["cycles"] = [sample["cycles"][0], sample["cycles"][0]]
    with pytest.raises(ValueError, match="duplicate"):
        mpo.build_mev_optimizer_snapshot(**sample)


# ---------------------------------------------------------------------------------------------------------------
# Causal replay
# ---------------------------------------------------------------------------------------------------------------
def frames(count=4):
    out = []
    for i in range(count):
        now = NOW + i * 1_000
        seen = now - 50
        cycle = ArbCycle(f"two_{i}", "USDT0", 1, [
            CycleHop(replace(CHEAP, observed_ms=seen, reserve1=D(3_000_000 - 1_000 * i)), "USDT0"),
            CycleHop(replace(RICH, observed_ms=seen), "WHYPE")], 350_000)
        out.append({
            "now_ms": now, "policy": asdict(policy(observed_ms=seen)),
            "lenders": [asdict(replace(row, observed_ms=seen)) for row in lenders()],
            "cycles": [asdict(cycle)],
            "liquidations": [asdict(whale(position_id=f"w{i}", observed_ms=seen,
                                          swap_pool=replace(THIN, observed_ms=seen)))],
        })
    return out


def test_digest_series_passes_prove_causality():
    result = prove_causality(mpo.mev_optimizer_digest_series, frames(), seed=11)
    assert result["passed"] is True
    assert set(result["prefix_sha256"]) == {1, 2, 3}
    series = mpo.mev_optimizer_digest_series(frames())
    assert len(set(series)) == 4 and -1 not in series


def test_lookahead_negative_control_is_caught():
    def leak(rows):
        digests = mpo.mev_optimizer_digest_series(rows)
        future = int(rows[-1]["cycles"][0]["hops"][0]["pool"]["reserve1"]) if rows else 0
        return [d + future for d in digests]

    result = prove_causality(leak, frames(), seed=11)
    assert result["passed"] is False
    assert (result["cut"], result["offending_index"]) == (1, 0)


def test_malformed_and_future_frames_emit_minus_one():
    good = frames(1)[0]
    future = good | {"policy": good["policy"] | {"observed_ms": good["now_ms"] + 1}}
    broken = {k: v for k, v in good.items() if k != "lenders"}
    extra = good | {"oracle": 1}
    series = mpo.mev_optimizer_digest_series([good, future, broken, extra, "junk"])
    assert series[0] > 0 and series[1:] == [-1, -1, -1, -1]


# ---------------------------------------------------------------------------------------------------------------
# Atomic CLI
# ---------------------------------------------------------------------------------------------------------------
def test_cli_writes_a_verified_snapshot_atomically(tmp_path):
    out = tmp_path / "state" / "mev_profit_optimizer.json"
    assert mpo.main(["--offline-sample", "--out", str(out)]) == 0
    first = out.read_bytes()
    assert mpo.verify_mev_optimizer_snapshot(json.loads(first)) is True
    assert mpo.main(["--offline-sample", "--out", str(out)]) == 0
    assert out.read_bytes() == first
    assert [p.name for p in out.parent.iterdir()] == ["mev_profit_optimizer.json"]


def test_failed_replace_keeps_old_file_and_leaves_no_temp(tmp_path, monkeypatch):
    out = tmp_path / "snap.json"
    out.write_text("old", encoding="utf-8")

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(mpo.os, "replace", boom)
    with pytest.raises(OSError):
        mpo.main(["--offline-sample", "--out", str(out)])
    assert out.read_text(encoding="utf-8") == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["snap.json"]


def test_cli_requires_offline_sample_flag(tmp_path):
    with pytest.raises(SystemExit):
        mpo.main(["--out", str(tmp_path / "x.json")])


def test_cli_module_entry_point(tmp_path):
    out = tmp_path / "cli.json"
    done = subprocess.run([sys.executable, "-X", "specialize=0", "-m", "apex.mev_profit_optimizer",
                           "--offline-sample", "--out", str(out)], cwd=ROOT, capture_output=True, text=True,
                          timeout=120)
    assert done.returncode == 0, done.stderr
    assert mpo.verify_mev_optimizer_snapshot(json.loads(out.read_text(encoding="ascii"))) is True
