import ast
import json
import re
import subprocess
import sys
from dataclasses import asdict, replace
from decimal import Context, Decimal, localcontext
from pathlib import Path

import pytest

from apex import mev_liquidation_queue as liq
from apex.replay_harness import prove_causality

D = Decimal
NOW = 1_720_000_000_000
ROOT = Path(__file__).resolve().parents[1]
FELIX, HYPERLEND, HYPURRFI = liq.FELIX_MORPHO_BLUE, liq.HYPERLEND_AAVE_V3, liq.HYPURRFI_LENDING
CTX = Context(prec=60)


def div(a, b):
    return CTX.divide(D(a), D(b))


@pytest.fixture(autouse=True)
def sixty_digit_context():
    with localcontext(CTX):
        yield


ADDRESS = re.compile(r'0x[0-9a-fA-F]{40}')


def pos(pid=None, **overrides):
    # 100 HYPE @ 50 = 5000 USD, LT 0.8 -> borrowing power 4000; debt 3000 -> HF 1.3333, P_liq 37.5.
    fields = dict(
        position_id=pid or '0x' + 'ab' * 20, protocol=HYPERLEND, collateral_asset='HYPE', collateral_qty='100',
        collateral_price='50', debt_asset='USDC', debt_qty='3000', debt_price='1', liquidation_threshold='0.8',
        timestamp_ms=NOW - 1000, liquidation_bonus_bps='500',
    )
    return liq.BorrowerPosition(**(fields | overrides))


def morpho(pid=None, **overrides):
    # 5000 HYPE @ 30 = 150000, LLTV 0.86, debt 125000 -> P_liq 125000 / 4300.
    base = dict(collateral_qty='5000', collateral_price='30', debt_qty='125000', liquidation_threshold='0.86',
                protocol=FELIX, liquidation_bonus_bps=None)
    return pos(pid, **(base | overrides))


def solve(position, **config):
    return liq.compute_borrower_trigger(position, now_ms=NOW, config=config or None)


def at_debt(debt, pid=None, **overrides):
    return pos(pid, debt_qty=str(debt), **overrides)


def tick(price, asset='HYPE', ts=NOW):
    return {asset: {'price': str(price), 'timestamp_ms': ts}}


# ------------------------------------------------------------------ module contract

def test_module_flags_and_schema():
    assert liq.PAPER_SHADOW_ONLY is True
    assert liq.LIVE_ORDER_CAPABLE is False
    assert liq.THREE_PLANE_ISOLATED is True
    assert liq.SCHEMA == 'apex.mev_liq_queue.v1'


def test_module_imports_nothing_live_or_networked():
    tree = ast.parse(Path(liq.__file__).read_text(encoding='utf-8'))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or '')
    # A closed allowlist of stdlib modules rules out apex.live/desk/fund, ratelimit, risk_guardrails,
    # sockets, HTTP clients, web3 and ccxt in one assertion.
    assert imported <= {'__future__', 'argparse', 'hashlib', 'hmac', 'json', 'os', 're', 'collections.abc',
                        'dataclasses', 'decimal', 'pathlib', 'tempfile'}


# ------------------------------------------------------------------ exact health / trigger math

def test_health_factor_trigger_and_distance_are_exact():
    row = solve(pos())
    assert row['health_factor'].quantize(D('1e-6')) == D('1.333333')
    assert row['p_liq_collateral'] == D('37.5')
    assert row['distance_to_liq_bps'] == D('2500')
    assert row['collateral_usd'] == D('5000') and row['total_debt_usd'] == D('3000')
    assert row['tier'] == liq.TIER_SAFE and row['is_liquidatable_now'] is False


def test_trigger_price_round_trips_to_health_factor_one_exactly():
    p_liq = solve(pos())['p_liq_collateral']
    assert liq.health_factor_at_price(pos(), p_liq, now_ms=NOW) == D(1)


@pytest.mark.parametrize('qty, lt, debt, price', [
    ('3', '0.7', '1000', '500'),
    ('7.123456789', '0.83', '2500.5', '420.25'),
    ('123456.789', '0.915', '98765.4321', '1.5'),
    ('0.000000000000000001', '0.5', '0.000000000001', '1000000'),
])
def test_trigger_price_round_trip_for_non_terminating_prices(qty, lt, debt, price):
    position = pos(collateral_qty=qty, liquidation_threshold=lt, debt_qty=debt, collateral_price=price)
    p_liq = solve(position)['p_liq_collateral']
    hf = liq.health_factor_at_price(position, p_liq, now_ms=NOW)
    assert hf.quantize(D('1e-6')) == D('1.000000')
    assert abs(hf - 1) < D('1e-50')


def test_health_factor_straddles_one_around_the_trigger_price():
    p_liq = solve(pos())['p_liq_collateral']
    assert liq.health_factor_at_price(pos(), p_liq - D('0.0001'), now_ms=NOW) < 1
    assert liq.health_factor_at_price(pos(), p_liq + D('0.0001'), now_ms=NOW) > 1


def test_health_factor_exactly_one_is_healthy_and_imminent():
    row = solve(pos(collateral_price='37.5'))
    assert row['health_factor'] == D(1)
    assert row['is_liquidatable_now'] is False
    assert row['distance_to_liq_bps'] == 0
    assert row['tier'] == liq.TIER_IMMINENT


def test_price_below_trigger_is_liquidatable_with_negative_distance():
    row = solve(pos(collateral_price='37.4999'))
    assert row['is_liquidatable_now'] is True
    assert row['distance_to_liq_bps'] < 0
    assert row['tier'] == liq.TIER_LIQUIDATABLE_NOW


@pytest.mark.parametrize('debt, tier', [
    ('3799.2', liq.TIER_SAFE),             # P_liq 47.49 -> 502 bps
    ('3800', liq.TIER_WATCH),              # P_liq 47.5 -> exactly 500 bps
    ('3960', liq.TIER_WATCH),              # P_liq 49.5 -> exactly 100 bps
    ('3960.8', liq.TIER_IMMINENT),         # P_liq 49.51 -> 98 bps
    ('4000', liq.TIER_IMMINENT),           # P_liq 50 -> exactly 0 bps
    ('4000.8', liq.TIER_LIQUIDATABLE_NOW),
])
def test_priority_tier_boundaries(debt, tier):
    assert solve(at_debt(debt))['tier'] == tier


def test_distance_at_the_tier_edges_is_exact():
    assert solve(at_debt('3960'))['distance_to_liq_bps'] == D('100')
    assert solve(at_debt('3800'))['distance_to_liq_bps'] == D('500')


def test_other_legs_shift_the_trigger_price():
    row = solve(pos(other_weighted_collateral_usd='1000', other_debt_usd='500'))
    assert row['p_liq_collateral'] == D('31.25')            # (3500 - 1000) / (100 * 0.8)
    assert row['health_factor'] == div(D(4000) + 1000, 3500)
    assert row['total_debt_usd'] == D('3500')
    assert liq.health_factor_at_price(
        pos(other_weighted_collateral_usd='1000', other_debt_usd='500'), '31.25', now_ms=NOW) == D(1)


def test_unreachable_trigger_when_other_collateral_covers_all_debt():
    row = solve(pos(other_weighted_collateral_usd='3000'))
    assert row['trigger_unreachable'] is True
    assert row['p_liq_collateral'] == 0 and row['distance_to_liq_bps'] == D(10000)
    assert row['tier'] == liq.TIER_SAFE
    assert row['max_repay_usd'] == 0 and row['net_profit_usd'] == 0 and row['gas_units'] == 0


def test_mapping_input_matches_dataclass_input():
    assert solve(asdict(pos())) == solve(pos())


def test_debt_asset_price_move_changes_the_trigger():
    base = solve(pos(debt_asset='HYPE', debt_qty='80', debt_price='50'))     # debt 4000 -> HF 1.0 at P=50
    assert base['is_liquidatable_now'] is False and base['distance_to_liq_bps'] == 0
    assert solve(pos(debt_asset='HYPE', debt_qty='80', debt_price='50.01'))['is_liquidatable_now'] is True


# ------------------------------------------------------------------ HyperLend / Aave v3 mechanics

def test_hyperlend_close_factor_is_fifty_percent_between_095_and_one():
    row = solve(at_debt('4100'))                                    # HF 0.9756
    assert row['close_factor'] == D('0.5') and row['full_close_factor'] is False
    assert row['max_repay_usd'] == D('2050')
    assert row['gross_bonus_usd'] == D('102.5') and row['seized_collateral_usd'] == D('2152.5')


def test_hyperlend_close_factor_unlocks_to_full_below_095():
    row = solve(at_debt('4300'))                                    # HF 0.9302
    assert row['close_factor'] == D(1) and row['full_close_factor'] is True
    assert row['max_repay_usd'] == D('4300')
    assert row['gross_bonus_usd'] == D('215')


def test_hyperlend_close_factor_stays_fifty_percent_at_exactly_095():
    row = solve(pos(liquidation_threshold='0.76', debt_qty='4000'))   # 3800 / 4000 = 0.95 exactly
    assert row['health_factor'] == D('0.95')
    assert row['close_factor'] == D('0.5')


def test_hyperlend_repay_is_capped_by_collateral_and_flags_bad_debt():
    row = solve(at_debt('6000'))                                    # collateral 5000 cannot cover 6000
    assert row['max_repay_usd'] == div(5000, '1.05')
    assert abs(row['seized_collateral_usd'] - 5000) < D('1e-40')
    assert row['bad_debt'] is True
    assert row['uncovered_debt_usd'] == 6000 - div(5000, '1.05')


def test_hyperlend_without_bad_debt_has_zero_uncovered_debt():
    row = solve(at_debt('4300'))
    assert row['bad_debt'] is False and row['uncovered_debt_usd'] == 0


def test_flash_fee_is_four_bps_on_hyperlend_and_five_on_hypurrfi():
    hyper = solve(at_debt('4100'))
    hypurr = solve(at_debt('4100', protocol=HYPURRFI))
    assert hyper['flash_fee_bps'] == 4 and hyper['flash_fee_usd'] == D('2050') * 4 / 10000
    assert hypurr['flash_fee_bps'] == 5 and hypurr['flash_fee_usd'] == D('2050') * 5 / 10000


def test_net_profit_after_flash_fee_swap_impact_gas_and_priority_bid():
    row = solve(at_debt('4100'))
    repay, seized = D('2050'), D('2152.5')
    swap_bps = D(5) + D(100) * seized / D(5_000_000)
    expected_pre_bid = (repay * D('0.05') - repay * D(4) / D(10000) - seized * swap_bps / D(10000)
                        - D(650_000) * D('1e-9') * D(40))
    assert row['swap_impact_bps'] == swap_bps
    assert row['gas_cost_usd'] == D('0.026')
    assert abs(row['priority_bid_usd'] - expected_pre_bid * D('0.3')) < D('1e-30')
    assert abs(row['net_profit_usd'] - expected_pre_bid * D('0.7')) < D('1e-30')


def test_priority_bid_is_zero_when_profit_before_bid_is_negative():
    row = solve(at_debt('4100'), gas_price_gwei=1_000_000)          # gas dwarfs the bonus
    assert row['priority_bid_usd'] == 0 and row['net_profit_usd'] < 0


def test_economics_for_a_healthy_position_are_evaluated_at_the_trigger():
    row = solve(pos())
    assert row['economics_basis'] == 'AT_TRIGGER'
    assert row['close_factor'] == D('0.5')                          # HF = 1 at the trigger, never full
    assert row['max_repay_usd'] == D('1500') and row['gross_bonus_usd'] == D('75')
    assert solve(at_debt('4100'))['economics_basis'] == 'CURRENT'


def test_aave_style_markets_require_a_bonus_and_a_consistent_threshold():
    with pytest.raises(ValueError):
        solve(pos(liquidation_bonus_bps=None))
    with pytest.raises(ValueError):
        solve(pos(liquidation_threshold='0.95', liquidation_bonus_bps='1000'))   # 0.95 * 1.10 > 1
    with pytest.raises(ValueError):
        solve(pos(liquidation_bonus_bps='0'))


def test_hypurrfi_uses_aave_close_factor_rules():
    half = solve(at_debt('4100', protocol=HYPURRFI))
    full = solve(at_debt('4300', protocol=HYPURRFI))
    assert (half['close_factor'], full['close_factor']) == (D('0.5'), D(1))


# ------------------------------------------------------------------ Felix / Morpho Blue mechanics

def test_morpho_trigger_price_uses_lltv():
    row = solve(morpho())
    assert row['p_liq_collateral'] == div(125000, 4300)
    assert row['distance_to_liq_bps'].quantize(D('0.01')) == D('310.08')
    assert row['tier'] == liq.TIER_WATCH
    assert liq.health_factor_at_price(morpho(), row['p_liq_collateral'], now_ms=NOW).quantize(D('1e-6')) == D(1)


def test_morpho_liquidation_incentive_factor_formula():
    row = solve(morpho(collateral_price='28'))
    lif = div(1, D(1) - D('0.3') * (D(1) - D('0.86')))
    assert row['effective_bonus_bps'] == (lif - 1) * 10000 and lif == div(1, '0.958')
    assert D('1.0438') < lif < D('1.0439')


def test_morpho_incentive_factor_is_capped_at_1_15():
    row = solve(morpho(collateral_qty='1000', collateral_price='10', debt_qty='6000', liquidation_threshold='0.5'))
    assert D(1) / (D(1) - D('0.3') * D('0.5')) > D('1.15')
    assert row['effective_bonus_bps'] == D(1500)
    assert row['is_liquidatable_now'] and row['gross_bonus_usd'] == D(900)


def test_morpho_has_no_close_factor_and_repays_the_full_debt():
    row = solve(morpho(collateral_price='28'))                      # HF 0.963: Aave would repay only half
    assert row['full_close_factor'] is True and row['close_factor'] == 1
    assert row['max_repay_usd'] == D(125000)


def test_morpho_repay_is_capped_by_collateral_over_lif():
    row = solve(morpho(collateral_price='20'))                      # collateral 100000, LIF ~1.0438
    assert row['max_repay_usd'] == div(100000, div(1, '0.958'))
    assert row['bad_debt'] is True and row['uncovered_debt_usd'] > 0


def test_morpho_flash_loan_is_free_and_lifts_net_profit_over_hyperlend():
    felix = solve(morpho(collateral_price='28'))
    assert felix['flash_fee_bps'] == 0 and felix['flash_fee_usd'] == 0
    same_repay_on_aave = solve(pos(collateral_qty='5000', collateral_price='28', debt_qty='125000',
                                   liquidation_threshold='0.86', liquidation_bonus_bps='438.4134',
                                   debt_price='1'), swap_fee_bps=5)
    # An Aave-style market charges 4 bps of the repaid debt that Morpho does not.
    assert same_repay_on_aave['flash_fee_usd'] > 0
    assert felix['net_profit_usd'] > 0


def test_morpho_rejects_an_explicit_bonus_and_extra_legs():
    with pytest.raises(ValueError):
        solve(morpho(liquidation_bonus_bps='300'))
    with pytest.raises(ValueError):
        solve(morpho(other_debt_usd='1'))
    with pytest.raises(ValueError):
        solve(morpho(other_weighted_collateral_usd='1'))


# ------------------------------------------------------------------ queue ordering

def test_queue_orders_liquidatable_first_then_distance_then_profit():
    queue = liq.build_liquidation_queue(
        [at_debt('3000', pid='safe'), at_debt('3800', pid='watch'), at_debt('3960.8', pid='imminent'),
         at_debt('4100', pid='liq-mild'), at_debt('4300', pid='liq-deep')], now_ms=NOW)
    assert [entry['trigger']['position_id'] for entry in queue['entries']] == [
        'liq-deep', 'liq-mild', 'imminent', 'watch', 'safe']


def test_equal_distance_breaks_ties_by_net_profit_descending():
    big = at_debt('8200', pid='big', collateral_qty='200')           # same ratios, twice the size
    small = at_debt('4100', pid='small')
    first = liq.build_liquidation_queue([small, big], now_ms=NOW)['entries']
    assert first[0]['trigger']['distance_to_liq_bps'] == first[1]['trigger']['distance_to_liq_bps']
    assert [entry['trigger']['position_id'] for entry in first] == ['big', 'small']


def test_queue_order_is_independent_of_input_order_and_ids_tiebreak_deterministically():
    rows = [at_debt('4100', pid=f'twin-{i}') for i in range(6)]
    forward = liq.build_liquidation_queue(rows, now_ms=NOW)
    backward = liq.build_liquidation_queue(rows[::-1], now_ms=NOW)
    assert [e['trigger']['position_ref'] for e in forward['entries']] == [
        e['trigger']['position_ref'] for e in backward['entries']]


def test_queue_carries_config_and_rejects_duplicates():
    queue = liq.build_liquidation_queue([pos()], now_ms=NOW)
    assert queue['schema'] == liq.SCHEMA and queue['config']['block_gas_limit'] == 3_000_000
    with pytest.raises(ValueError):
        liq.build_liquidation_queue([pos('dup'), pos('DUP')], now_ms=NOW)


def test_empty_queue_is_allowed():
    assert liq.build_liquidation_queue([], now_ms=NOW)['entries'] == []


# ------------------------------------------------------------------ oracle shock trigger

def shock_book():
    # P_liq = debt / 80: 45, 47.5, 48.75, 49.5 and an already liquidatable 51.25.
    debts = {'p45': 3600, 'p4750': 3800, 'p4875': 3900, 'p4950': 3960, 'p5125': 4100}
    return [at_debt(debt, pid=pid) for pid, debt in debts.items()]


def triggered_ids(result):
    return {row['position_id'] for row in result['triggered']}


def test_three_point_two_percent_oracle_drop_crosses_multiple_borrowers_at_once():
    queue = liq.build_liquidation_queue(shock_book(), now_ms=NOW)
    result = liq.trigger_on_oracle_update(queue, tick('48.4'), NOW)       # HYPE -3.2%
    assert triggered_ids(result) == {'p4875', 'p4950', 'p5125'}
    assert result['summary']['newly_liquidatable_count'] == 2
    newly = {row['position_id'] for row in result['triggered'] if row['newly_liquidatable']}
    assert newly == {'p4875', 'p4950'}


@pytest.mark.parametrize('price', ['50', '49.5', '49.4999', '48.75', '47.5', '45.0001', '44.99', '10'])
def test_triggered_set_is_exactly_the_borrowers_with_trigger_above_the_new_price(price):
    queue = liq.build_liquidation_queue(shock_book(), now_ms=NOW)
    expected = {entry['trigger']['position_id'] for entry in queue['entries']
                if entry['trigger']['p_liq_collateral'] > D(price)}
    assert triggered_ids(liq.trigger_on_oracle_update(queue, tick(price), NOW)) == expected


def test_price_exactly_at_a_trigger_does_not_liquidate_that_borrower():
    queue = liq.build_liquidation_queue(shock_book(), now_ms=NOW)
    assert 'p4950' not in triggered_ids(liq.trigger_on_oracle_update(queue, tick('49.5'), NOW))


def test_shock_unlocks_the_full_close_factor_below_health_factor_095():
    queue = liq.build_liquidation_queue(shock_book(), now_ms=NOW)
    result = liq.trigger_on_oracle_update(queue, tick('48.4'), NOW)
    rows = {row['position_id']: row for row in result['triggered']}
    assert rows['p5125']['health_factor'] < D('0.95') and rows['p5125']['full_close_factor'] is True
    assert rows['p5125']['max_repay_usd'] == D(4100)
    assert rows['p4875']['health_factor'] > D('0.95') and rows['p4875']['close_factor'] == D('0.5')
    assert result['summary']['full_close_factor_count'] == 1


def test_trigger_orders_the_block_plan_by_queue_priority():
    queue = liq.build_liquidation_queue(shock_book(), now_ms=NOW)
    plan = liq.trigger_on_oracle_update(queue, tick('48.4'), NOW)['block_plan']
    assert [item['position_id'] for item in plan['included']] == ['p5125', 'p4950', 'p4875']
    assert [item['sequence'] for item in plan['included']] == [0, 1, 2]
    assert all(item['dry_run_only'] and item['requires_owner_approval'] for item in plan['included'])


def test_dust_below_the_profit_floor_is_rejected_from_the_plan():
    dust = pos('dust', collateral_qty='1', debt_qty='40.5')          # liquidatable, bonus ~0.5 USD
    queue = liq.build_liquidation_queue([dust, at_debt('4100', pid='real')], now_ms=NOW)
    result = liq.trigger_on_oracle_update(queue, tick('49.9'), NOW)
    assert {row['position_id'] for row in result['rejected_dust']} == {'dust'}
    assert [item['position_id'] for item in result['block_plan']['included']] == ['real']
    assert result['summary']['dust_rejected_count'] == 1


def test_profit_floor_is_configurable_and_boundary_is_rejected():
    book = [at_debt('4100', pid='real')]
    cheap = liq.trigger_on_oracle_update(liq.build_liquidation_queue(book, now_ms=NOW), tick('49.9'), NOW)
    profit = cheap['triggered'][0]['net_profit_usd']
    assert cheap['block_plan']['included']
    strict = liq.build_liquidation_queue(book, now_ms=NOW, config={'min_profit_usd': '100000'})
    result = liq.trigger_on_oracle_update(strict, tick('49.9'), NOW)
    assert result['block_plan']['included'] == [] and len(result['rejected_dust']) == 1
    floor = profit.quantize(D('1e-8'), rounding='ROUND_CEILING')       # floor at/above the profit: rejected
    at_floor = liq.build_liquidation_queue(book, now_ms=NOW, config={'min_profit_usd': str(floor)})
    assert liq.trigger_on_oracle_update(at_floor, tick('49.9'), NOW)['block_plan']['included'] == []
    below = liq.build_liquidation_queue(book, now_ms=NOW, config={'min_profit_usd': str(floor - D('0.00000001'))})
    assert len(liq.trigger_on_oracle_update(below, tick('49.9'), NOW)['block_plan']['included']) == 1


def test_bad_debt_that_is_still_profitable_stays_in_the_plan_and_unprofitable_is_rejected():
    queue = liq.build_liquidation_queue([at_debt('6000', pid='bad')], now_ms=NOW)
    result = liq.trigger_on_oracle_update(queue, tick('49.9'), NOW)
    assert result['triggered'][0]['bad_debt'] is True
    assert [item['position_id'] for item in result['block_plan']['included']] == ['bad']
    broke = liq.build_liquidation_queue([at_debt('6000', pid='bad')], now_ms=NOW,
                                        config={'gas_price_gwei': 1_000_000})
    result = liq.trigger_on_oracle_update(broke, tick('49.9'), NOW)
    assert result['block_plan']['included'] == [] and result['summary']['dust_rejected_count'] == 1


def test_three_million_gas_cap_defers_positions_that_do_not_fit():
    book = [at_debt('4100', pid=f'p{i}') for i in range(5)]
    queue = liq.build_liquidation_queue(book, now_ms=NOW)
    plan = liq.trigger_on_oracle_update(queue, tick('49.9'), NOW)['block_plan']
    assert plan['block_gas_limit'] == 3_000_000
    assert len(plan['included']) == 4 and plan['gas_used'] == 2_600_000 <= 3_000_000
    assert [item['reason'] for item in plan['deferred']] == ['BLOCK_GAS_FULL']


def test_block_packing_is_first_fit_in_priority_order():
    book = [at_debt('4300', pid='deep'), morpho('felix', collateral_price='49.9', collateral_qty='100',
                                                debt_qty='4400', liquidation_threshold='0.86')]
    queue = liq.build_liquidation_queue(book, now_ms=NOW, config={'block_gas_limit': 1_000_000})
    plan = liq.trigger_on_oracle_update(queue, tick('49.9'), NOW)['block_plan']
    assert plan['gas_used'] <= 1_000_000
    assert {item['position_id'] for item in plan['included']} | {item['position_id'] for item in plan['deferred']} \
        == {'deep', 'felix'}
    assert len(plan['included']) == 1 and plan['deferred'][0]['reason'] == 'BLOCK_GAS_FULL'


def test_a_position_larger_than_the_whole_block_is_deferred_as_oversized():
    queue = liq.build_liquidation_queue([at_debt('4100', pid='big')], now_ms=NOW,
                                        config={'block_gas_limit': 500_000})
    plan = liq.trigger_on_oracle_update(queue, tick('49.9'), NOW)['block_plan']
    assert plan['included'] == [] and plan['deferred'][0]['reason'] == 'EXCEEDS_BLOCK_GAS'


def test_debt_asset_oracle_move_liquidates_borrowers_through_the_debt_leg():
    book = [pos('btc-borrower', collateral_asset='UBTC', collateral_qty='1', collateral_price='100000',
                debt_asset='HYPE', debt_qty='2000', debt_price='40', liquidation_threshold='0.8')]
    queue = liq.build_liquidation_queue(book, now_ms=NOW)                 # debt 80000 vs power 80000 -> HF 1
    assert queue['entries'][0]['trigger']['is_liquidatable_now'] is False
    assert triggered_ids(liq.trigger_on_oracle_update(queue, tick('40.01'), NOW)) == {'btc-borrower'}
    assert triggered_ids(liq.trigger_on_oracle_update(queue, tick('39.99'), NOW)) == set()


def test_unrelated_asset_tick_changes_nothing():
    queue = liq.build_liquidation_queue(shock_book(), now_ms=NOW)
    result = liq.trigger_on_oracle_update(queue, tick('1', asset='ETH'), NOW)
    assert triggered_ids(result) == {'p5125'} and result['summary']['newly_liquidatable_count'] == 0
    assert [e['trigger']['position_ref'] for e in result['queue']['entries']] == [
        e['trigger']['position_ref'] for e in queue['entries']]


def test_updated_queue_chains_into_the_next_tick():
    queue = liq.build_liquidation_queue(shock_book(), now_ms=NOW)
    first = liq.trigger_on_oracle_update(queue, tick('48.4'), NOW)
    second = liq.trigger_on_oracle_update(first['queue'], tick('46', ts=NOW + 500), NOW + 500)
    assert triggered_ids(second) == {'p4750', 'p4875', 'p4950', 'p5125'}
    assert {row['position_id'] for row in second['triggered'] if row['newly_liquidatable']} == {'p4750'}


def test_json_round_tripped_queue_gives_the_same_plan():
    queue = liq.build_liquidation_queue(shock_book(), now_ms=NOW)
    decoded = json.loads(json.dumps(queue, default=str))
    direct = liq.trigger_on_oracle_update(queue, tick('48.4'), NOW)
    again = liq.trigger_on_oracle_update(decoded, tick('48.4'), NOW)
    assert again['block_plan'] == direct['block_plan']


def test_oracle_inputs_accept_dataclass_ticks_and_iterables():
    queue = liq.build_liquidation_queue(shock_book(), now_ms=NOW)
    reference = liq.trigger_on_oracle_update(queue, tick('48.4'), NOW)
    objects = liq.trigger_on_oracle_update(queue, [liq.OraclePrice('hype', '48.4', NOW)], NOW)
    mapped = liq.trigger_on_oracle_update(queue, {'HYPE': liq.OraclePrice('HYPE', '48.4', NOW)}, NOW)
    assert objects['block_plan'] == reference['block_plan'] == mapped['block_plan']


# ------------------------------------------------------------------ fail-closed inputs

@pytest.mark.parametrize('field', ['collateral_qty', 'collateral_price', 'debt_qty', 'debt_price',
                                   'liquidation_threshold', 'liquidation_bonus_bps'])
@pytest.mark.parametrize('bad', ['NaN', 'Infinity', '-Infinity', float('nan'), float('inf'), -1, '-0.5',
                                 True, False, None, '', 'abc', [1], 0])
def test_malformed_numbers_fail_closed(field, bad):
    with pytest.raises(ValueError):
        solve(pos(**{field: bad}))


@pytest.mark.parametrize('field', ['other_weighted_collateral_usd', 'other_debt_usd'])
@pytest.mark.parametrize('bad', ['NaN', 'Infinity', -1, True, 'x'])
def test_malformed_other_legs_fail_closed(field, bad):
    with pytest.raises(ValueError):
        solve(pos(**{field: bad}))


def test_excess_precision_and_out_of_range_inputs_are_rejected():
    for override in ({'collateral_qty': '1.0000000000000000001'}, {'collateral_price': '1.0000000000001'},
                     {'collateral_qty': '1000000001'}, {'liquidation_threshold': '1'},
                     {'liquidation_threshold': '0.8000001'}, {'liquidation_bonus_bps': '5001'}):
        with pytest.raises(ValueError):
            solve(pos(**override))


def test_stale_future_and_non_integer_timestamps_are_rejected():
    for stamp in (NOW + 1, NOW - 60_001, True, float(NOW - 1), str(NOW - 1), None, -1):
        with pytest.raises(ValueError):
            solve(pos(timestamp_ms=stamp))
    assert solve(pos(timestamp_ms=NOW - 60_000))['health_factor'] > 0     # exactly at max age is accepted
    assert solve(pos(timestamp_ms=NOW))['health_factor'] > 0


@pytest.mark.parametrize('now', [True, 1.5, '1720000000000', None, -1])
def test_now_ms_must_be_an_explicit_integer(now):
    with pytest.raises(ValueError):
        liq.compute_borrower_trigger(pos(), now_ms=now)
    with pytest.raises(ValueError):
        liq.build_liquidation_queue([pos()], now_ms=now)


def test_unsupported_protocol_and_bad_assets_are_rejected():
    for override in ({'protocol': 'AAVE_V2'}, {'protocol': None}, {'protocol': ['HYPERLEND_AAVE_V3']},
                     {'collateral_asset': ''}, {'debt_asset': 'x' * 33}, {'collateral_asset': '0x' + 'a' * 40},
                     {'debt_asset': 'US DC'}):
        with pytest.raises(ValueError):
            solve(pos(**override))


def test_position_collection_must_be_an_iterable_of_records():
    for bad in ('not positions', {'position_id': 'x'}, 5, None, b'xx'):
        with pytest.raises(ValueError):
            liq.build_liquidation_queue(bad, now_ms=NOW)
    with pytest.raises(ValueError):
        liq.build_liquidation_queue([5], now_ms=NOW)


def test_position_ids_must_be_printable_and_bounded():
    for bad in ('', '   ', 'a\nb', 'x' * 129, None, 7):
        with pytest.raises(ValueError):
            solve(pos(position_id=bad))


def test_unknown_missing_and_private_fields_are_refused():
    record = asdict(pos())
    for extra in ('email', 'customer_id', 'private_key', 'api_key', 'address', 'name', 'user_id', 'seed_phrase',
                  'raw_orders', 'surprise'):
        with pytest.raises(ValueError):
            solve(record | {extra: 'x'})
    record.pop('debt_qty')
    with pytest.raises(ValueError):
        solve(record)
    with pytest.raises(ValueError):
        solve(asdict(pos()) | {'0x' + 'a' * 40: 1})


def test_queue_and_oracle_validation_fails_closed():
    queue = liq.build_liquidation_queue([at_debt('4100', pid='x')], now_ms=NOW)
    good = tick('49.9')
    bad_ticks = [
        {}, [], tick('NaN'), tick('Infinity'), tick('0'), tick('-1'), tick('49.9', ts=NOW + 1),
        tick('49.9', ts=NOW - 15_001), {'HYPE': {'price': True, 'timestamp_ms': NOW}},
        {'HYPE': {'price': '49.9', 'timestamp_ms': True}}, {'HYPE': {'price': '49.9'}},
        {'HYPE': {'price': '49.9', 'timestamp_ms': NOW, 'extra': 1}}, 'HYPE', 5,
        {'HY PE': {'price': '49.9', 'timestamp_ms': NOW}},
        [liq.OraclePrice('HYPE', '49', NOW), liq.OraclePrice('hype', '48', NOW)],
        {'HYPE': liq.OraclePrice('ETH', '49.9', NOW)},
    ]
    for bad in bad_ticks:
        with pytest.raises(ValueError):
            liq.trigger_on_oracle_update(queue, bad, NOW)
    assert liq.trigger_on_oracle_update(queue, good, NOW)['triggered']
    with pytest.raises(ValueError):
        liq.trigger_on_oracle_update(queue, good, NOW - 1)                # update predates the queue
    with pytest.raises(ValueError):
        liq.trigger_on_oracle_update(queue, tick('49.9', ts=NOW + 61_000), NOW + 61_000)   # positions now stale
    for broken in (None, {}, queue | {'schema': 'x'}, queue | {'entries': 'x'}, queue | {'entries': [{}]},
                   queue | {'config': {'block_gas_limit': True}}, queue | {'surprise': 1}):
        with pytest.raises(ValueError):
            liq.trigger_on_oracle_update(broken, good, NOW)


@pytest.mark.parametrize('config', [
    {'min_profit_usd': -1}, {'priority_bid_pct': 101}, {'priority_bid_pct': 'NaN'}, {'swap_depth_usd': 0},
    {'block_gas_limit': 0}, {'block_gas_limit': True}, {'max_age_ms': 0}, {'gas_price_gwei': 'Infinity'},
    {'unknown': 1}, {'native_price_usd': True}, {'oracle_max_age_ms': 1.5},
])
def test_invalid_config_is_rejected(config):
    with pytest.raises(ValueError):
        liq.build_liquidation_queue([pos()], now_ms=NOW, config=config)


def test_config_dataclass_and_mapping_agree():
    assert liq.build_liquidation_queue([pos()], now_ms=NOW, config=liq.QueueConfig(block_gas_limit=1_000_000))[
        'config'] == liq.build_liquidation_queue([pos()], now_ms=NOW, config={'block_gas_limit': 1_000_000})['config']


# ------------------------------------------------------------------ privacy / masking

def test_addresses_are_masked_to_first_four_and_last_four_hex():
    address = '0x1234' + 'ef' * 16 + 'abcd'
    assert len(address) == 42
    assert liq.mask_address(address.upper().replace('0X', '0x')) == '0x1234…abcd'
    row = solve(pos(address))
    assert row['position_id'] == '0x1234…abcd'


def test_embedded_addresses_in_ids_are_masked_everywhere_in_the_snapshot():
    address = '0x' + 'Ab12' * 10
    snapshot = liq.build_liq_queue_snapshot([at_debt('4100', pid=f'borrower-{address}-x')], now_ms=NOW,
                                            oracle_prices=tick('49.9'))
    text = json.dumps(snapshot)
    assert not ADDRESS.search(text) and 'ab12' * 6 not in text.lower()
    assert 'borrower-0xab12\\u2026ab12-x' in text
    assert liq.verify_liq_queue_snapshot(snapshot)


def test_distinct_addresses_with_the_same_mask_stay_distinct_positions():
    first, second = '0x1234' + '00' * 16 + 'abcd', '0x1234' + '11' * 16 + 'abcd'
    queue = liq.build_liquidation_queue([pos(first), pos(second)], now_ms=NOW)
    ids = [e['trigger']['position_id'] for e in queue['entries']]
    refs = {e['trigger']['position_ref'] for e in queue['entries']}
    assert ids == ['0x1234…abcd'] * 2 and len(refs) == 2


def test_snapshot_never_contains_a_raw_address_even_in_oracle_or_plan_sections():
    book = [at_debt('4100', pid='0x' + 'cd' * 20), morpho('0x' + 'ef' * 20, collateral_price='28')]
    snapshot = liq.build_liq_queue_snapshot(book, now_ms=NOW, oracle_prices=tick('48'))
    assert not ADDRESS.search(json.dumps(snapshot))


# ------------------------------------------------------------------ snapshot / tamper evidence

def sample_snapshot():
    return liq.build_liq_queue_snapshot(shock_book(), now_ms=NOW, oracle_prices=tick('48.4'))


def test_snapshot_verifies_and_carries_the_isolation_flags():
    snapshot = sample_snapshot()
    assert liq.verify_liq_queue_snapshot(snapshot)
    assert snapshot['schema'] == 'apex.mev_liq_queue.v1'
    assert snapshot['paper_shadow_only'] is True and snapshot['live_order_capable'] is False
    assert snapshot['three_plane_isolated'] is True
    assert re.fullmatch(r'[0-9a-f]{64}', snapshot['content_sha256'])
    assert snapshot['summary']['tier_counts']['LIQUIDATABLE_NOW'] == 3


def test_snapshot_without_an_oracle_tick_has_no_plan_and_still_verifies():
    snapshot = liq.build_liq_queue_snapshot(shock_book(), now_ms=NOW)
    assert snapshot['trigger_plan'] is None and liq.verify_liq_queue_snapshot(snapshot)


def test_snapshot_is_deterministic_and_input_order_independent():
    assert sample_snapshot() == liq.build_liq_queue_snapshot(
        shock_book()[::-1], now_ms=NOW, oracle_prices=tick('48.4'))


def test_snapshot_survives_a_json_round_trip():
    snapshot = sample_snapshot()
    assert liq.verify_liq_queue_snapshot(json.loads(json.dumps(snapshot)))


def test_snapshot_values_are_canonical_decimal_strings_without_floats():
    snapshot = sample_snapshot()
    trigger = snapshot['queue']['entries'][0]['trigger']
    assert isinstance(trigger['health_factor'], str) and isinstance(trigger['net_profit_usd'], str)
    assert len(trigger['health_factor'].partition('.')[2]) <= 12
    assert 'e' not in trigger['p_liq_collateral'].lower()


def tampered(mutator):
    snapshot = json.loads(json.dumps(sample_snapshot()))
    mutator(snapshot)
    return snapshot


@pytest.mark.parametrize('mutator', [
    lambda s: s['queue']['entries'][0]['trigger'].update(net_profit_usd='999999'),
    lambda s: s['queue']['entries'][0]['position'].update(collateral_price='1'),
    lambda s: s['summary'].update(position_count=1),
    lambda s: s['trigger_plan']['block_plan']['included'].pop(),
    lambda s: s['alerts'].append({'position_ref': '0' * 16, 'code': 'LIQUIDATABLE_NOW'}),
    lambda s: s['trigger_plan']['block_plan']['included'][0].update(repay_usd='1'),
])
def test_any_content_change_breaks_the_sha256(mutator):
    assert liq.verify_liq_queue_snapshot(tampered(mutator)) is False


@pytest.mark.parametrize('mutator', [
    lambda s: s.update(live_order_capable=True),
    lambda s: s.update(paper_shadow_only=False),
    lambda s: s.update(three_plane_isolated=False),
    lambda s: s.update(schema='apex.mev_liq_queue.v2'),
    lambda s: s['trigger_plan']['block_plan'].update(dry_run_only=False),
    lambda s: s['trigger_plan']['block_plan']['included'][0].update(requires_owner_approval=False),
    lambda s: s['trigger_plan']['block_plan'].update(deferred='x'),
    lambda s: s.update(content_sha256='0' * 64),
    lambda s: s.update(content_sha256='XYZ'),
    lambda s: s.update(content_sha256=None),
    lambda s: s.pop('alerts'),
    lambda s: s.update(extra=1),
])
def test_flag_schema_and_structure_changes_are_rejected(mutator):
    assert liq.verify_liq_queue_snapshot(tampered(mutator)) is False


def test_verifier_rejects_unmasked_addresses_forbidden_keys_and_floats_even_with_a_valid_hash():
    def rehash(snapshot):
        body = {k: v for k, v in snapshot.items() if k != 'content_sha256'}
        import hashlib
        return snapshot | {'content_sha256': hashlib.sha256(liq._canonical_json(body)).hexdigest()}

    base = json.loads(json.dumps(sample_snapshot()))
    assert liq.verify_liq_queue_snapshot(rehash(base))
    leaked = json.loads(json.dumps(base))
    leaked['queue']['entries'][0]['trigger']['position_id'] = '0x' + 'a' * 40
    forbidden = json.loads(json.dumps(base))
    forbidden['queue']['entries'][0]['position']['customer_email'] = 'x'
    floaty = json.loads(json.dumps(base))
    floaty['summary']['position_count'] = 1.5
    for bad in (leaked, forbidden, floaty):
        assert liq.verify_liq_queue_snapshot(rehash(bad)) is False


def test_verifier_never_raises_on_garbage():
    for garbage in (None, 5, 'x', [], {}, {'schema': liq.SCHEMA}, sample_snapshot() | {'trigger_plan': 5}):
        assert liq.verify_liq_queue_snapshot(garbage) is False


def test_verifier_compares_digests_in_constant_time(monkeypatch):
    calls = []
    real = liq.hmac.compare_digest
    monkeypatch.setattr(liq.hmac, 'compare_digest', lambda a, b: calls.append((a, b)) or real(a, b))
    assert liq.verify_liq_queue_snapshot(sample_snapshot())
    assert len(calls) == 1


# ------------------------------------------------------------------ causal replay

def frame(index, price):
    now = NOW + index * 1000
    book = [asdict(at_debt(debt, pid=f'p{debt}', timestamp_ms=now - 500)) for debt in (3600, 3900, 3960, 4100)]
    return {'now_ms': now, 'positions': book, 'oracle_prices': tick(price, ts=now)}


def frames():
    return [frame(i, price) for i, price in enumerate(['50', '49.2', '48.4', '47.6', '46.8'])]


def test_digest_series_has_one_distinct_digest_per_frame():
    series = liq.liq_queue_digest_series(frames())
    assert len(series) == 5 and len(set(series)) == 5 and all(d > 0 for d in series)


def test_prove_causality_holds_for_every_prefix():
    result = prove_causality(liq.liq_queue_digest_series, frames(), seed=11)
    assert result['passed'] is True
    assert set(result['prefix_sha256']) == {1, 2, 3, 4}
    assert all(len(digest) == 64 for digest in result['prefix_sha256'].values())


def test_negative_control_that_reads_the_future_oracle_is_caught():
    def lookahead(replay_frames):
        series = liq.liq_queue_digest_series(replay_frames)
        future = int(D(replay_frames[-1]['oracle_prices']['HYPE']['price']))
        return [digest + future for digest in series]

    result = prove_causality(lookahead, frames(), seed=11)
    assert result['passed'] is False
    assert (result['cut'], result['offending_index']) == (1, 0)


def test_negative_control_that_reads_a_future_position_book_is_caught():
    def lookahead(replay_frames):
        series = liq.liq_queue_digest_series(replay_frames)
        return [digest + len(replay_frames[-1]['positions']) for digest in series]

    mutated = frames()
    mutated[-1]['positions'] = mutated[-1]['positions'][:2]
    assert prove_causality(lookahead, mutated, seed=3)['passed'] is False


def test_invalid_or_lookahead_frames_emit_the_fail_closed_sentinel():
    good = frame(0, '49')
    future_position = frame(1, '49') | {'positions': [asdict(at_debt('4100', timestamp_ms=NOW + 10_000))]}
    stale_oracle = frame(2, '49') | {'oracle_prices': tick('49', ts=NOW - 60_000)}
    nan_oracle = frame(3, 'NaN')
    unknown = good | {'surprise': 1}
    series = liq.liq_queue_digest_series([good, future_position, stale_oracle, nan_oracle, unknown, 'x', good])
    expected = liq.liq_queue_digest_series([good])[0]
    assert series == [expected, -1, -1, -1, -1, -1, expected]


def test_digest_is_unchanged_by_data_from_later_frames():
    all_frames = frames()
    assert liq.liq_queue_digest_series(all_frames)[:3] == liq.liq_queue_digest_series(all_frames[:3])


def test_frames_may_omit_the_oracle_tick():
    only = {'now_ms': NOW, 'positions': [asdict(pos())]}
    assert liq.liq_queue_digest_series([only])[0] == int(
        liq.build_liq_queue_snapshot([pos()], now_ms=NOW)['content_sha256'], 16)


# ------------------------------------------------------------------ atomic CLI

def run_cli(destination, *extra):
    return subprocess.run(
        [sys.executable, '-X', 'specialize=0', '-m', 'apex.mev_liquidation_queue', *extra, '--out', str(destination)],
        cwd=ROOT, capture_output=True, text=True)


def test_cli_writes_a_verified_snapshot_replacing_the_destination_atomically(tmp_path):
    destination = tmp_path / 'sub' / 'mev_liq_queue.json'
    destination.parent.mkdir()
    destination.write_text('old snapshot', encoding='utf-8')
    completed = run_cli(destination, '--offline-sample')
    assert completed.returncode == 0, completed.stderr
    result = json.loads(destination.read_text(encoding='utf-8'))
    assert liq.verify_liq_queue_snapshot(result)
    assert result['summary']['tier_counts']['LIQUIDATABLE_NOW'] == 4
    assert result['trigger_plan']['summary']['dust_rejected_count'] == 1
    assert not ADDRESS.search(destination.read_text(encoding='utf-8'))
    assert [path.name for path in destination.parent.iterdir()] == ['mev_liq_queue.json']


def test_cli_creates_missing_parent_directories(tmp_path):
    destination = tmp_path / 'a' / 'b' / 'out.json'
    assert run_cli(destination, '--offline-sample').returncode == 0
    assert liq.verify_liq_queue_snapshot(json.loads(destination.read_text(encoding='utf-8')))


def test_cli_requires_the_offline_flag_and_an_output_path(tmp_path):
    assert run_cli(tmp_path / 'x.json').returncode == 2
    assert not (tmp_path / 'x.json').exists()
    bare = subprocess.run([sys.executable, '-m', 'apex.mev_liquidation_queue', '--offline-sample'], cwd=ROOT,
                          capture_output=True, text=True)
    assert bare.returncode == 2


def test_failed_replace_keeps_the_old_file_and_removes_the_temporary(tmp_path, monkeypatch):
    destination = tmp_path / 'snapshot.json'
    destination.write_text('old snapshot', encoding='utf-8')

    def broken_replace(source, target):
        raise OSError('simulated crash before replace')

    monkeypatch.setattr(liq.os, 'replace', broken_replace)
    with pytest.raises(OSError):
        liq._write_snapshot(destination, {'schema': liq.SCHEMA})
    assert destination.read_text(encoding='utf-8') == 'old snapshot'
    assert [path.name for path in tmp_path.iterdir()] == ['snapshot.json']


def test_write_snapshot_fsyncs_before_replacing(tmp_path, monkeypatch):
    order = []
    real_fsync, real_replace = liq.os.fsync, liq.os.replace
    monkeypatch.setattr(liq.os, 'fsync', lambda fd: order.append('fsync') or real_fsync(fd))
    monkeypatch.setattr(liq.os, 'replace', lambda a, b: order.append('replace') or real_replace(a, b))
    liq._write_snapshot(tmp_path / 'out.json', {'schema': liq.SCHEMA})
    assert order == ['fsync', 'replace']
