import ast
import json
import os
import subprocess
import sys
from dataclasses import asdict, replace
from decimal import Decimal as D, localcontext
from pathlib import Path

import pytest

from apex import margin_tier_engine as mte
from apex.replay_harness import prove_causality

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_798_675_200_000
ADDRESS = "0x" + "Ab" * 20


def prof(**kw):
    base = dict(
        symbol="BTC", mark_price=D(95_000), l2_depth_1pct_usd=D(8_000_000),
        l2_depth_5pct_usd=D(60_000_000), daily_volume_usd=D(2_000_000_000), sigma_1d=D("0.03"),
        max_1h_jump_pct=D("0.02"), oracle_cadence_ms=3_000, tick_size=D(1), timestamp_ms=NOW,
    )
    base.update(kw)
    return mte.AssetLiquidityProfile(**base)


def risk(**kw):
    base = dict(insurance_fund_usd=D(20_000_000))
    base.update(kw)
    return mte.MarginRiskConfig(**base)


def calib(profile=None, config=None, now_ms=NOW):
    return mte.calibrate_margin_tiers(profile or prof(), config or risk(), now_ms=now_ms)


def small_prof(**kw):
    base = dict(mark_price=D(100), l2_depth_1pct_usd=D(1_000_000), l2_depth_5pct_usd=D(10_000_000),
                tick_size=D("0.01"))
    base.update(kw)
    return prof(**base)


def bucket(side, liq, notional, lev):
    return mte.AggregateOIBucket(side, D(liq), D(notional), D(lev))


def cascade(buckets, fund=D(1_000_000), shocks=None, profile=None, **kw):
    return mte.simulate_cascade_bad_debt(profile or small_prof(), buckets, fund, shocks,
                                         now_ms=NOW, **kw)


def coll(asset="USDC", **kw):
    base = dict(asset=asset, spot_price=D("0.9999"), peg_target=D(1), depeg_bps=D(1),
                sigma_1d=D("0.0005"), l2_depth_2pct_usd=D(500_000_000), is_stablecoin=True,
                correlation_to_exposure=D(0), timestamp_ms=NOW)
    base.update(kw)
    return mte.CollateralAssetSpec(**base)


def volatile(asset="ETH", rho=D("0.5"), **kw):
    base = dict(spot_price=D(3_000), peg_target=None, depeg_bps=D(0), sigma_1d=D("0.04"),
                l2_depth_2pct_usd=D(100_000_000), is_stablecoin=False, correlation_to_exposure=rho)
    base.update(kw)
    return coll(asset, **base)


def haircut(spec, **kw):
    return mte.compute_collateral_haircuts([spec], now_ms=NOW, **kw)[0]


SAMPLE_BUCKETS = [
    bucket("LONG", 90_000, 40_000_000, 10), bucket("LONG", 82_000, 90_000_000, 6),
    bucket("SHORT", 100_000, 35_000_000, 12), bucket("SHORT", 115_000, 30_000_000, 4),
]


def snapshot(**kw):
    args = dict(profile=prof(), risk_config=risk(), oi_buckets=SAMPLE_BUCKETS,
                collateral_specs=[coll(), volatile()], now_ms=NOW)
    args.update(kw)
    return mte.build_margin_tier_snapshot(**args)


def bars(n=16):
    out = []
    for i in range(n):
        out.append({
            "symbol": "BTC", "mark_price": D(90_000 + 500 * (i % 7)),
            "l2_depth_1pct_usd": D(6_000_000 + 250_000 * (i % 5)),
            "l2_depth_5pct_usd": D(40_000_000 + 1_000_000 * (i % 3)),
            "daily_volume_usd": D(1_500_000_000 + 10_000_000 * i), "sigma_1d": D("0.02") + D(i % 4) / 1000,
            "max_1h_jump_pct": D("0.01") + D(i % 5) / 500, "oracle_cadence_ms": 3_000,
            "tick_size": D(1), "timestamp_ms": NOW + 60_000 * i,
        })
    return out


# --------------------------------------------------------------------------- invariants & imports


def test_lane_a_invariants():
    assert mte.PAPER_SHADOW_ONLY is True
    assert mte.LIVE_ORDER_CAPABLE is False
    assert mte.THREE_PLANE_ISOLATED is True
    assert mte.SCHEMA == "apex.margin_tier.v1"


def test_no_live_or_network_imports():
    tree = ast.parse((ROOT / "apex" / "margin_tier_engine.py").read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
    forbidden = ("apex.live", "apex.desk.execution", "apex.fund.ledger", "apex.ratelimit",
                 "apex.risk_guardrails", "apex.fsutil", "requests", "httpx", "aiohttp", "urllib",
                 "socket", "http", "websocket", "ccxt")
    assert not [n for n in names if n.startswith(forbidden)]


# --------------------------------------------------------------------------- margin tiers


def test_tiers_are_contiguous_and_strictly_increasing():
    tiers = calib().tiers
    assert tiers[0].notional_floor_usd == 0
    for prev, cur in zip(tiers, tiers[1:]):
        assert cur.notional_floor_usd == prev.notional_cap_usd
        assert cur.notional_cap_usd > prev.notional_cap_usd
        assert cur.tier_index == prev.tier_index + 1
    assert tiers[-1].notional_cap_usd == calib().max_single_position_usd


def test_imr_strictly_above_mmr_every_tier():
    for config in (risk(), risk(max_leverage_cap=3), risk(tier_count=8)):
        for tier in calib(config=config).tiers:
            assert tier.initial_margin_rate > tier.maintenance_margin_rate > 0
            assert tier.initial_margin_rate >= 2 * tier.maintenance_margin_rate


def test_mmr_covers_slippage_plus_jump_and_floor():
    c = calib()
    for tier in c.tiers:
        assert tier.maintenance_margin_rate >= tier.liquidation_slippage_rate + c.jump_buffer - D("0.000002")
        assert tier.maintenance_margin_rate >= D("0.005")
    floored = calib(prof(sigma_1d=D("0.0001"), max_1h_jump_pct=D("0.0001")), risk(floor_mmr=D("0.02")))
    assert floored.tiers[0].maintenance_margin_rate == D("0.02")


def test_rates_and_leverage_are_monotone():
    tiers = calib(config=risk(tier_count=8)).tiers
    for prev, cur in zip(tiers, tiers[1:]):
        assert cur.maintenance_margin_rate >= prev.maintenance_margin_rate
        assert cur.initial_margin_rate >= prev.initial_margin_rate
        assert cur.max_leverage <= prev.max_leverage


def test_leverage_cap_respected():
    for cap in (1, 3, 20, 50):
        assert all(1 <= t.max_leverage <= cap for t in calib(config=risk(max_leverage_cap=cap)).tiers)


def test_maintenance_requirement_continuous_at_every_boundary():
    tiers = calib(config=risk(tier_count=7)).tiers
    with localcontext() as ctx:
        ctx.prec = 60
        for left, right in zip(tiers, tiers[1:]):
            b = left.notional_cap_usd
            assert (b * left.maintenance_margin_rate - left.maintenance_deduction_usd
                    == b * right.maintenance_margin_rate - right.maintenance_deduction_usd)


def test_initial_requirement_continuous_at_every_boundary():
    tiers = calib().tiers
    for left, right in zip(tiers, tiers[1:]):
        b = left.notional_cap_usd
        assert (b * left.initial_margin_rate - left.initial_deduction_usd
                == b * right.initial_margin_rate - right.initial_deduction_usd)


def test_requirement_has_no_cliff_across_boundary():
    c = calib()
    b = c.tiers[0].notional_cap_usd
    below = mte.maintenance_requirement_usd(c, b)
    above = mte.maintenance_requirement_usd(c, b + D("0.01"))
    assert D(0) < above - below <= D("0.01")


def test_requirement_monotone_and_covers_liquidation_cost():
    c = calib()
    previous = D(-1)
    cap = c.max_single_position_usd
    for step in range(1, 101):
        n = cap * step / 100
        req = mte.maintenance_requirement_usd(c, n)
        assert req > previous
        assert req >= mte.liquidation_cost_usd(prof(), n) + c.jump_buffer * n - D("0.000001") * n
        assert mte.initial_requirement_usd(c, n) > req
        previous = req


def test_requirement_zero_and_overflow():
    c = calib()
    assert mte.maintenance_requirement_usd(c, 0) == 0
    with pytest.raises(ValueError):
        mte.maintenance_requirement_usd(c, c.max_single_position_usd + 1)
    with pytest.raises(ValueError):
        mte.maintenance_requirement_usd(c, -1)


def test_oi_cap_scales_with_depth():
    thin = calib(prof(l2_depth_5pct_usd=D(20_000_000)))
    deep = calib(prof(l2_depth_5pct_usd=D(80_000_000)))
    assert deep.recommended_oi_cap_usd > thin.recommended_oi_cap_usd
    assert deep.max_single_position_usd >= thin.max_single_position_usd


def test_oi_cap_linear_in_liquidity():
    base = calib()
    double = calib(prof(l2_depth_1pct_usd=D(16_000_000), l2_depth_5pct_usd=D(120_000_000),
                        daily_volume_usd=D(4_000_000_000)), risk(insurance_fund_usd=D(10**9)))
    assert abs(double.recommended_oi_cap_usd - 2 * base.recommended_oi_cap_usd) <= 2
    assert base.recommended_oi_cap_usd >= base.max_single_position_usd


def test_bad_debt_budget_binds_max_position():
    c = calib(config=risk(insurance_fund_usd=D(2_000_000)))
    assert c.binding_constraint == "BAD_DEBT_BUDGET"
    budget = c.bad_debt_budget_usd
    assert budget == D(500_000)
    assert mte.liquidation_cost_usd(prof(), c.max_single_position_usd) <= budget
    assert mte.liquidation_cost_usd(prof(), c.max_single_position_usd + 1) > budget


def test_depth_binds_with_large_fund():
    c = calib(config=risk(insurance_fund_usd=D(10**9)))
    assert c.binding_constraint == "L2_DEPTH_5PCT"
    assert c.max_single_position_usd == D(60_000_000)


def test_bigger_fund_never_shrinks_max_position():
    sizes = [calib(config=risk(insurance_fund_usd=D(f))).max_single_position_usd
             for f in (1_000_000, 2_000_000, 5_000_000, 50_000_000)]
    assert sizes == sorted(sizes)


def test_longer_horizon_raises_jump_buffer():
    short = calib(config=risk(target_liquidation_horizon_min=5))
    long = calib(config=risk(target_liquidation_horizon_min=240))
    assert long.jump_buffer > short.jump_buffer
    assert long.tiers[0].maintenance_margin_rate > short.tiers[0].maintenance_margin_rate


def test_tier_count_parameter():
    assert len(calib(config=risk(tier_count=1)).tiers) == 1
    assert len(calib(config=risk(tier_count=9)).tiers) == 9


def test_unlistable_asset_refused():
    with pytest.raises(mte.MarginCalibrationError):
        calib(prof(max_1h_jump_pct=D("0.9")), risk(target_liquidation_horizon_min=60))


def test_tiny_budget_refused():
    with pytest.raises(mte.MarginCalibrationError):
        calib(config=risk(insurance_fund_usd=D("0.0001")))


def test_stale_and_future_profile_fail_closed():
    with pytest.raises(mte.StaleInputError):
        calib(prof(timestamp_ms=NOW - 60_001))
    with pytest.raises(mte.StaleInputError):
        calib(prof(timestamp_ms=NOW + 1))
    assert calib(prof(timestamp_ms=NOW - 60_000)).tiers


@pytest.mark.parametrize("field,value", [
    ("mark_price", float("nan")), ("mark_price", D("NaN")), ("mark_price", float("inf")),
    ("mark_price", D("-Infinity")), ("mark_price", True), ("mark_price", "nan"), ("mark_price", 0),
    ("l2_depth_5pct_usd", -1), ("sigma_1d", D(0)), ("max_1h_jump_pct", D(2)),
    ("oracle_cadence_ms", True), ("oracle_cadence_ms", 0), ("timestamp_ms", False),
    ("tick_size", D(10_000)), ("symbol", ""), ("daily_volume_usd", None),
])
def test_profile_corrupt_fields_fail_closed(field, value):
    with pytest.raises(ValueError):
        calib(prof(**{field: value}))


def test_depth_ordering_enforced():
    with pytest.raises(ValueError):
        calib(prof(l2_depth_5pct_usd=D(8_000_000)))


def test_mapping_inputs_match_dataclass_inputs():
    as_map = mte.calibrate_margin_tiers(asdict(prof()), {"insurance_fund_usd": "20000000"}, now_ms=NOW)
    assert as_map == calib()


def test_unknown_and_missing_fields_rejected():
    with pytest.raises(ValueError):
        mte.calibrate_margin_tiers({**asdict(prof()), "venue_note": "x"}, risk(), now_ms=NOW)
    row = asdict(prof())
    row.pop("tick_size")
    with pytest.raises(ValueError):
        mte.calibrate_margin_tiers(row, risk(), now_ms=NOW)


@pytest.mark.parametrize("now_ms", [-1, True, 1.5, None])
def test_now_ms_validated(now_ms):
    with pytest.raises(ValueError):
        calib(now_ms=now_ms)


# --------------------------------------------------------------------------- cascade stress


def test_default_shocks():
    assert mte.DEFAULT_SHOCKS == tuple(D(s) for s in ("-0.10", "-0.20", "-0.35", "-0.50",
                                                      "0.20", "0.35", "0.50"))
    assert len(cascade([bucket("LONG", 95, 1_000_000, 10)]).scenarios) == 7


def test_exact_conservation_every_scenario():
    report = mte.simulate_cascade_bad_debt(prof(), SAMPLE_BUCKETS, D(5_000_000), now_ms=NOW)
    for s in report.scenarios:
        assert s.insurance_fund_drawdown_usd + s.adl_socialized_loss_usd == s.gross_bad_debt_usd
        assert s.insurance_fund_remaining_usd == D(5_000_000) - s.insurance_fund_drawdown_usd >= 0
        assert s.total_liquidated_usd == s.initial_liquidated_usd + s.cascade_liquidated_usd
        assert s.total_liquidated_usd == s.long_liquidated_usd + s.short_liquidated_usd
        assert s.adl_triggered is (s.adl_socialized_loss_usd > 0)


def test_hand_computed_bad_debt_and_adl():
    s = cascade([bucket("LONG", 95, 1_000_000, 10)], fund=D(30_000), shocks=[D("-0.20")],
                impact_coeff=0).scenarios[0]
    assert s.gross_bad_debt_usd == D(100_000)
    assert s.insurance_fund_drawdown_usd == D(30_000)
    assert s.adl_socialized_loss_usd == D(70_000)
    assert s.insurance_fund_remaining_usd == 0
    assert s.adl_triggered and s.survival_grade == "EMERGENCY_DELEVERAGE"


def test_no_crossing_is_safe():
    s = cascade([bucket("LONG", 80, 1_000_000, 4)], shocks=[D("-0.10")]).scenarios[0]
    assert s.total_liquidated_usd == 0 and s.gross_bad_debt_usd == 0
    assert s.survival_grade == "SAFE" and s.iterations == 0 and s.final_shock_pct == D("-0.1")


def test_feedback_loop_cascades_through_second_bucket():
    buckets = [bucket("LONG", 92, 20_000_000, 5), bucket("LONG", 85, 1_000_000, 4)]
    s = cascade(buckets, shocks=[D("-0.10")]).scenarios[0]
    assert s.initial_liquidated_usd == D(20_000_000)
    assert s.cascade_liquidated_usd == D(1_000_000)
    assert s.iterations == 2 and s.converged
    assert s.final_shock_pct == D("-0.205")
    assert s.survival_grade == "WATCH"


def test_zero_impact_has_no_cascade():
    buckets = [bucket("LONG", 92, 20_000_000, 5), bucket("LONG", 85, 1_000_000, 4)]
    s = cascade(buckets, shocks=[D("-0.10")], impact_coeff=0).scenarios[0]
    assert s.cascade_liquidated_usd == 0 and s.iterations == 1


def test_iteration_cap_terminates_and_flags():
    buckets = [bucket("LONG", 92, 20_000_000, 5), bucket("LONG", 85, 1_000_000, 4)]
    s = cascade(buckets, shocks=[D("-0.10")], max_iterations=1).scenarios[0]
    assert s.iterations == 1 and s.converged is False
    assert s.survival_grade == "REDUCE_CAPS"


def test_long_chain_terminates_deterministically():
    chain = [bucket("LONG", D(99) - D(i) / 5, 2_000_000, 1) for i in range(200)]
    first = cascade(chain, shocks=[D("-0.02")], impact_coeff=D("0.2"))
    second = cascade(chain, shocks=[D("-0.02")], impact_coeff=D("0.2"))
    assert first == second
    s = first.scenarios[0]
    assert s.converged and 1 <= s.iterations <= 200
    assert s.total_liquidated_usd <= D(400_000_000)


def test_positive_shock_liquidates_shorts_only():
    buckets = [bucket("SHORT", 110, 3_000_000, 5), bucket("LONG", 90, 3_000_000, 5)]
    s = cascade(buckets, shocks=[D("0.20")]).scenarios[0]
    assert s.short_liquidated_usd == D(3_000_000) and s.long_liquidated_usd == 0
    assert s.final_shock_pct > D("0.20")


def test_insurance_exhaustion_vs_large_fund():
    buckets = [bucket("LONG", 95, 50_000_000, 10)]
    small = cascade(buckets, fund=D(1_000), shocks=[D("-0.50")]).scenarios[0]
    large = cascade(buckets, fund=D(10**10), shocks=[D("-0.50")]).scenarios[0]
    assert small.adl_triggered and small.insurance_fund_remaining_usd == 0
    assert not large.adl_triggered and large.adl_socialized_loss_usd == 0
    assert large.gross_bad_debt_usd == small.gross_bad_debt_usd


def test_drawdown_over_budget_reduces_caps():
    s = cascade([bucket("LONG", 95, 1_000_000, 10)], fund=D(200_000), shocks=[D("-0.20")],
                impact_coeff=0).scenarios[0]
    assert not s.adl_triggered and s.survival_grade == "REDUCE_CAPS"


def test_worst_grade_reported():
    report = mte.simulate_cascade_bad_debt(prof(), SAMPLE_BUCKETS, D(1_000_000), now_ms=NOW)
    ranks = [mte.SURVIVAL_GRADES.index(s.survival_grade) for s in report.scenarios]
    assert report.worst_survival_grade == mte.SURVIVAL_GRADES[max(ranks)]
    assert report.total_oi_usd == report.long_oi_usd + report.short_oi_usd == D(195_000_000)


@pytest.mark.parametrize("key", [
    "customer_id", "user_id", "wallet_address", "account_id", "client_orders", "user_positions",
    "private_key", "api_key", "Customer-ID", "seedPhrase",
])
def test_bucket_pii_keys_refused(key):
    row = {**asdict(bucket("LONG", 95, 1_000_000, 10)), key: "x"}
    with pytest.raises(mte.ThreePlaneIsolationError):
        cascade([row])


def test_nested_pii_and_raw_address_refused():
    row = asdict(bucket("LONG", 95, 1_000_000, 10))
    with pytest.raises(mte.ThreePlaneIsolationError):
        cascade([{**row, "meta": {"nested": [{"wallet": "w"}]}}])
    with pytest.raises(mte.ThreePlaneIsolationError):
        cascade([{**row, "side": ADDRESS}])
    assert issubclass(mte.ThreePlaneIsolationError, ValueError)


def test_profile_and_config_pii_refused():
    with pytest.raises(mte.ThreePlaneIsolationError):
        mte.calibrate_margin_tiers({**asdict(prof()), "api_key": "k"}, risk(), now_ms=NOW)
    with pytest.raises(mte.ThreePlaneIsolationError):
        mte.calibrate_margin_tiers(prof(), {"insurance_fund_usd": 1, "private_key": "k"}, now_ms=NOW)


@pytest.mark.parametrize("row", [
    ("long", 95, 1_000_000, 10), ("LONG", 101, 1_000_000, 10), ("LONG", 89, 1_000_000, 10),
    ("SHORT", 99, 1_000_000, 10), ("LONG", 95, float("nan"), 10), ("LONG", 95, 0, 10),
    ("LONG", 95, 1_000_000, D("0.5")), ("LONG", 95, 1_000_000, True),
])
def test_invalid_buckets_fail_closed(row):
    side, liq, notional, lev = row
    with pytest.raises(ValueError):
        cascade([mte.AggregateOIBucket(side, liq, notional, lev)])


@pytest.mark.parametrize("shocks", [[D(0)], [D("-1")], [D(6)], [], [float("inf")], "-0.1"])
def test_invalid_shocks(shocks):
    with pytest.raises(ValueError):
        cascade([bucket("LONG", 95, 1_000_000, 10)], shocks=shocks)


def test_cascade_rejects_stale_profile_and_bad_fund():
    with pytest.raises(mte.StaleInputError):
        cascade([bucket("LONG", 95, 1_000_000, 10)], profile=small_prof(timestamp_ms=NOW - 10**6))
    for fund in (0, -1, D("NaN"), True):
        with pytest.raises(ValueError):
            cascade([bucket("LONG", 95, 1_000_000, 10)], fund=fund)


# --------------------------------------------------------------------------- collateral haircuts


def test_usdc_high_weight():
    h = haircut(coll())
    assert h.status == "OK" and h.depeg_haircut == 0
    assert D("0.99") < h.collateral_weight < 1


def test_fdusd_depeg_penalty():
    h = haircut(coll("FDUSD", spot_price=D("0.9949"), depeg_bps=D(-51), sigma_1d=D("0.002"),
                     l2_depth_2pct_usd=D(40_000_000)))
    assert h.status == "DEPEG_WATCH" and h.effective_depeg_bps == D(51)
    assert h.depeg_haircut == D("0.0153")
    assert h.collateral_weight < haircut(coll()).collateral_weight


def test_severe_depeg_zero_weight():
    h = haircut(coll("UST", spot_price=D("0.98"), depeg_bps=D(200)))
    assert h.status == "DEPEGGED_ZERO" and h.collateral_weight == D("0.00") and h.total_haircut == 1
    near = haircut(coll("UST", spot_price=D("0.9801"), depeg_bps=D(199)))
    assert near.collateral_weight > 0


def test_spot_vs_peg_overrides_understated_quote():
    h = haircut(coll("XUSD", spot_price=D("0.97"), depeg_bps=D(0)))
    assert h.effective_depeg_bps == D(300) and h.collateral_weight == 0


def test_wrong_way_haircut_monotone_in_correlation():
    weights, cuts = [], []
    for rho in ("-1", "-0.5", "0", "0.25", "0.5", "0.75", "1"):
        h = haircut(volatile(rho=D(rho)))
        weights.append(h.collateral_weight)
        cuts.append(h.wrong_way_haircut)
    assert cuts == sorted(cuts) and weights == sorted(weights, reverse=True)
    assert cuts[0] == cuts[1] == cuts[2] == 0
    assert cuts[3] < cuts[4] < cuts[5] < cuts[6]


def test_liquidity_haircut_grows_with_size():
    small = haircut(volatile(), posted_usd={"ETH": D(1_000_000)})
    big = haircut(volatile(), posted_usd={"ETH": D(500_000_000)})
    assert big.liquidity_haircut > small.liquidity_haircut
    huge = haircut(volatile(), posted_usd={"ETH": D(10**12)})
    assert huge.collateral_weight == 0 and huge.total_haircut == 1


def test_weight_is_exactly_one_minus_total():
    for spec in (coll(), volatile(), volatile(rho=D(1))):
        h = haircut(spec)
        assert 0 <= h.collateral_weight <= 1
        assert h.collateral_weight == 1 - h.total_haircut
        assert h.total_haircut == (h.base_haircut + h.depeg_haircut + h.liquidity_haircut
                                   + h.wrong_way_haircut)


def test_stale_and_future_collateral_zero_weight():
    assert haircut(coll(timestamp_ms=NOW - 60_001)).status == "STALE_QUOTE"
    assert haircut(coll(timestamp_ms=NOW + 5)).collateral_weight == 0


@pytest.mark.parametrize("field,value", [
    ("spot_price", float("nan")), ("spot_price", D("Infinity")), ("spot_price", 0),
    ("sigma_1d", float("inf")), ("is_stablecoin", 1), ("correlation_to_exposure", D("1.5")),
    ("l2_depth_2pct_usd", True), ("peg_target", None), ("depeg_bps", "NaN"), ("timestamp_ms", "x"),
])
def test_corrupt_collateral_zero_weight(field, value):
    h = haircut(coll(**{field: value}))
    assert h.collateral_weight == D("0.00") and h.status == "CORRUPT_QUOTE"


def test_non_stable_with_peg_is_corrupt():
    assert haircut(volatile(peg_target=D(1))).status == "CORRUPT_QUOTE"


def test_collateral_address_masked():
    h = haircut(volatile(asset=ADDRESS))
    assert h.asset == "0xAbAb...AbAb" and ADDRESS not in json.dumps(mte._jsonable(h))
    assert mte.mask_addresses(f"a {ADDRESS} b") == "a 0xAbAb...AbAb b"


def test_collateral_pii_refused():
    with pytest.raises(mte.ThreePlaneIsolationError):
        mte.compute_collateral_haircuts([{**asdict(coll()), "user_id": "u"}], now_ms=NOW)
    with pytest.raises(mte.ThreePlaneIsolationError):
        mte.compute_collateral_haircuts([coll()], now_ms=NOW, posted_usd={"wallet_address": 1})


def test_duplicate_collateral_rejected():
    with pytest.raises(ValueError):
        mte.compute_collateral_haircuts([coll(), coll()], now_ms=NOW)


# --------------------------------------------------------------------------- snapshot


def test_snapshot_verifies_with_flags():
    snap = snapshot()
    assert snap["schema"] == mte.SCHEMA and snap["paper_shadow_only"] is True
    assert snap["live_order_capable"] is False and snap["three_plane_isolated"] is True
    assert set(snap) >= {"summary", "margin_tiers", "cascade_stress", "collateral_haircuts",
                         "risk_warnings", "content_sha256"}
    assert mte.verify_margin_tier_snapshot(snap)
    assert mte.verify_margin_tier_snapshot(json.loads(json.dumps(snap)))


def test_snapshot_is_deterministic_and_float_free():
    first, second = snapshot(), snapshot()
    assert first == second
    text = json.dumps(first)

    def walk(value):
        assert not isinstance(value, float)
        if isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
    walk(json.loads(text))


@pytest.mark.parametrize("mutate", [
    lambda s: s["margin_tiers"]["tiers"][0].__setitem__("maintenance_margin_rate", "0.0001"),
    lambda s: s["summary"].__setitem__("recommended_oi_cap_usd", "1"),
    lambda s: s.__setitem__("live_order_capable", True),
    lambda s: s.__setitem__("paper_shadow_only", False),
    lambda s: s.__setitem__("three_plane_isolated", False),
    lambda s: s["risk_warnings"].append("FORGED"),
    lambda s: s.__setitem__("content_sha256", "0" * 64),
    lambda s: s.__setitem__("content_sha256", 7),
    lambda s: s.pop("content_sha256"),
    lambda s: s.__setitem__("schema", "apex.margin_tier.v0"),
])
def test_snapshot_tamper_detected(mutate):
    snap = json.loads(json.dumps(snapshot()))
    mutate(snap)
    assert not mte.verify_margin_tier_snapshot(snap)


def test_verify_rejects_non_mappings():
    for value in (None, [], "x", 1):
        assert not mte.verify_margin_tier_snapshot(value)


def test_snapshot_warnings_and_masked_symbol():
    snap = snapshot(profile=prof(symbol=ADDRESS), oi_buckets=SAMPLE_BUCKETS * 3,
                    collateral_specs=[coll("UST", spot_price=D("0.9"), depeg_bps=D(1000))])
    assert snap["summary"]["symbol"] == "0xAbAb...AbAb"
    assert ADDRESS not in json.dumps(snap)
    assert "OI_ABOVE_RECOMMENDED_CAP" in snap["risk_warnings"]
    assert "COLLATERAL_ZERO_WEIGHT:UST:DEPEGGED_ZERO" in snap["risk_warnings"]
    assert snap["summary"]["zero_weight_collateral"] == 1


def test_snapshot_refuses_pii():
    with pytest.raises(mte.ThreePlaneIsolationError):
        snapshot(oi_buckets=[{**asdict(SAMPLE_BUCKETS[0]), "customer_id": "c1"}])


# --------------------------------------------------------------------------- causal replay


def test_digest_series_is_causal():
    series = bars()
    digests = mte.margin_tier_digest_series(series)
    assert len(digests) == len(series) and all(d > 0 for d in digests)
    result = prove_causality(mte.margin_tier_digest_series, series, seed=7)
    assert result["passed"], result
    assert result["offending_index"] is None and result["prefix_sha256"]


def test_lookahead_leak_fails_causality():
    def leaky(rows):
        digests = mte.margin_tier_digest_series(rows)
        return digests[1:] + [0]

    result = prove_causality(leaky, bars(), seed=7)
    assert result["passed"] is False and result["offending_index"] is not None


def test_digest_series_invalid_and_out_of_order_bars_emit_zero():
    series = bars(6)
    clean = mte.margin_tier_digest_series(series)
    broken = list(series)
    broken[2] = {**series[2], "mark_price": D("NaN")}
    assert mte.margin_tier_digest_series(broken)[2] == 0
    assert mte.margin_tier_digest_series(broken)[:2] == clean[:2]
    shuffled = list(series)
    shuffled[3] = {**series[3], "timestamp_ms": NOW - 1}
    assert mte.margin_tier_digest_series(shuffled)[3] == 0


def test_digest_series_conservative_state():
    series = bars(4)
    spike = [dict(series[0], max_1h_jump_pct=D("0.30")), *series[1:]]
    assert mte.margin_tier_digest_series(spike)[1:] != mte.margin_tier_digest_series(series)[1:]
    with pytest.raises(mte.ThreePlaneIsolationError):
        mte.margin_tier_digest_series([{**series[0], "account_id": "a"}])


# --------------------------------------------------------------------------- CLI & atomic write


def test_cli_offline_sample_subprocess(tmp_path):
    out = tmp_path / "nested" / "margin.json"
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    proc = subprocess.run(
        [sys.executable, "-X", "specialize=0", "-m", "apex.margin_tier_engine", "--offline-sample",
         "--out", str(out)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    snap = json.loads(out.read_text(encoding="ascii"))
    assert mte.verify_margin_tier_snapshot(snap)
    assert json.loads(proc.stdout)["content_sha256"] == snap["content_sha256"]
    assert [p.name for p in out.parent.iterdir()] == ["margin.json"]


def test_cli_requires_offline_flag(tmp_path):
    with pytest.raises(SystemExit):
        mte.main(["--out", str(tmp_path / "x.json")])


def test_cli_overwrites_atomically(tmp_path, capsys):
    out = tmp_path / "margin.json"
    out.write_text("old", encoding="ascii")
    assert mte.main(["--offline-sample", "--out", str(out)]) == 0
    capsys.readouterr()
    assert mte.verify_margin_tier_snapshot(json.loads(out.read_text(encoding="ascii")))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["margin.json"]


def test_atomic_write_failure_keeps_original(tmp_path, monkeypatch):
    out = tmp_path / "margin.json"
    out.write_text("original", encoding="ascii")

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(mte.os, "replace", boom)
    with pytest.raises(OSError):
        mte._atomic_write(out, b"new")
    assert out.read_text(encoding="ascii") == "original"
    assert [p.name for p in tmp_path.iterdir()] == ["margin.json"]


def test_dataclass_replace_does_not_bypass_validation():
    with pytest.raises(ValueError):
        calib(replace(prof(), mark_price=D("-5")))
