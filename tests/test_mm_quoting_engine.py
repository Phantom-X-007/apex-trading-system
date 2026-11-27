from dataclasses import asdict, replace
from decimal import Decimal as D, localcontext
import json
import os
import subprocess
import sys

import pytest

from apex import mm_quoting_engine as mm
from apex.replay_harness import prove_causality


NOW = 100_000
ADDRESS = '0x' + 'aB' * 20


def book(**changes):
    return replace(mm.PublicBookState('BTC', 'PUBLIC', D('99.75'), D('100.25'),
                                    1000, 1000, D('.05'), D('.03'), 100, D('.2'),
                                    NOW, oracle_timestamp_ms=NOW), **changes)


def inv(position=0, **changes):
    return replace(mm.InventoryState(position, 100, 1000, D('.75')), **changes)


def trade(buy=5000, sell=5000, **changes):
    return replace(mm.PublicTradeBar('BTC', 'PUBLIC', NOW, buy, sell), **changes)


def own_fill(**changes):
    return replace(mm.OwnFillMarkout('BTC', 'PUBLIC', 'BUY', 2, 99, NOW - 30_000,
                                   mm.MarkoutSample(98, NOW - 29_000),
                                   mm.MarkoutSample(100, NOW - 25_000),
                                   mm.MarkoutSample(101, NOW)), **changes)


def maker_fill(**changes):
    return replace(mm.MakerFill('BUY', 2, 99, 100, D('99.5'), 101, 2, NOW), **changes)


def flow(b=None, trades=None, **opts):
    return mm.compute_flow_toxicity(book() if b is None else b,
                                    [trade()] if trades is None else trades,
                                    now_ms=NOW, **opts)


def ladder(b=None, inventory=None, toxicity=None, **opts):
    b = book() if b is None else b
    return mm.compute_quote_ladder(b, inv() if inventory is None else inventory,
                                   flow(b) if toxicity is None else toxicity,
                                   now_ms=NOW, **opts)


@pytest.mark.parametrize(('position', 'reservation', 'skew'), [
    (5, D('99.94'), D('-6')), (-5, D('100.06'), D('6')), (0, D(100), D(0)),
])
def test_reservation_price(position, reservation, skew):
    result = ladder(inventory=inv(position), gamma=1, tau_s=3)
    assert result['reservation_price'] == reservation
    assert result['inventory_skew_bps'] == skew


@pytest.mark.parametrize(('level', 'size', 'spread'), [
    (mm.DEFCON_5_CALM, D('1.00'), D('1.00')),
    (mm.DEFCON_4_GUARDED, D('.75'), D('1.20')),
    (mm.DEFCON_3_ELEVATED, D('.50'), D('1.50')),
    (mm.DEFCON_2_SEVERE, D('.25'), D('2.00')),
    (mm.DEFCON_1_EMERGENCY, D(0), D('2.00')),
])
def test_defcon_scaling(level, size, spread):
    baseline = ladder(inventory=inv(1), quote_size_qty=3)
    result = ladder(inventory=inv(1), quote_size_qty=3, defcon=level)
    assert result['size_multiplier'] == size
    assert result['spread_multiplier'] == spread
    if level == mm.DEFCON_1_EMERGENCY:
        assert not result['bids'] and not result['asks']
    else:
        assert result['asks'][0]['quantity'] == min(3 * size, 12)
        assert bool(result['bids']) == (level != mm.DEFCON_2_SEVERE)


@pytest.mark.parametrize('position', [-15, -10, 10, 15])
def test_hard_cap_only_reduces(position):
    result = ladder(inventory=inv(position), quote_size_qty=9)
    kept = result['bids'] if position < 0 else result['asks']
    removed = result['asks'] if position < 0 else result['bids']
    assert result['reduce_only'] is True and kept and not removed
    assert all(q['reduce_only'] for q in kept)
    assert 0 < sum(q['quantity'] for q in kept) <= abs(position)


def test_headroom_and_soft_inventory_skew_limit_increasing_size():
    result = ladder(inventory=inv(D('9.6')), quote_size_qty=1)
    assert 0 < sum(q['quantity'] for q in result['bids']) <= D('.4')
    assert result['asks'][0]['quantity'] > result['bids'][0]['quantity']


@pytest.mark.parametrize('position', [-9, -1, 0, 1, 9])
def test_ladder_snaps_outward_and_stays_post_only(position):
    b = book(best_bid=D('99.991'), best_ask=D('100.009'), tick_size=D('.07'))
    result = ladder(b, inv(position), gamma=1, tau_s=2, quote_size_qty=D('.17'))
    bids, asks = result['bids'], result['asks']
    assert [q['level'] for q in bids] == ['L1', 'L2', 'L3']
    assert [q['level'] for q in asks] == ['L1', 'L2', 'L3']
    assert bids[0]['price'] <= result['reservation_price'] - result['bid_half_spread']
    assert asks[0]['price'] >= result['reservation_price'] + result['ask_half_spread']
    assert bids[0]['price'] < min(b.best_ask, asks[0]['price'])
    assert asks[0]['price'] > b.best_bid
    assert all(q['price'] % b.tick_size == q['quantity'] % b.lot_size == 0
               and q['post_only'] for q in bids + asks)
    assert bids[0]['quantity'] <= D('.17')
    assert all(a['price'] > b['price'] for a, b in zip(bids, bids[1:]))
    assert all(a['price'] < b['price'] for a, b in zip(asks, asks[1:]))


@pytest.mark.parametrize(('changes', 'reason'), [
    ({'best_bid': 101}, 'CROSSED_BOOK'), ({'best_ask': D('99.75')}, 'CROSSED_BOOK'),
    ({'tick_size': 0}, 'INVALID_BOOK'), ({'lot_size': -1}, 'INVALID_BOOK'),
    ({'best_bid': 'NaN'}, 'INVALID_BOOK'), ({'best_ask': 'Infinity'}, 'INVALID_BOOK'),
    ({'volatility_1m': None}, 'INVALID_BOOK'), ({'oracle_price': 0}, 'INVALID_ORACLE'),
    ({'oracle_timestamp_ms': None}, 'INVALID_ORACLE'),
    ({'timestamp_ms': NOW - 5001}, 'STALE_BOOK'), ({'timestamp_ms': NOW + 1}, 'FUTURE_BOOK'),
    ({'oracle_timestamp_ms': NOW - 15001}, 'STALE_ORACLE'),
    ({'oracle_timestamp_ms': NOW + 1}, 'FUTURE_ORACLE'),
    ({'bid_depth_usd': 0, 'ask_depth_usd': 0}, 'INVALID_BOOK'),
])
def test_unusable_book_full_pull(changes, reason):
    result = ladder(book(**changes), inv(15))
    assert result['bids'] == result['asks'] == []
    assert result['pull_reason'] == reason


@pytest.mark.parametrize(('buy', 'sell', 'side'), [(10000, 0, 'ASK'), (0, 10000, 'BID')])
def test_toxic_flow_pulls_adversely_selected_side(buy, sell, side):
    toxic = flow(trades=[trade(buy, sell)])
    assert toxic['vpin_score'] == 1 and toxic['regime'] == 'TOXIC_ONE_SIDED'
    assert toxic['pull_ask'] == (side == 'ASK')
    assert toxic['pull_bid'] == (side == 'BID')
    result = ladder(toxicity=toxic)
    assert result['spread_multiplier'] > ladder()['spread_multiplier']
    assert bool(result['bids']) == (side == 'ASK')
    assert bool(result['asks']) == (side == 'BID')


def test_vpin_uses_completed_equal_volume_buckets_and_latest_window():
    bars = [trade(7500, 0, close_ms=NOW - 2), trade(0, 12500, close_ms=NOW - 1),
            trade(1000, 0)]
    results = flow(trades=bars)
    assert results['vpin_score'] == D('.75')
    assert results['signed_flow_imbalance'] == D('-.25')
    assert flow(trades=bars, vpin_buckets=1)['vpin_score'] == 1


def test_equal_opposing_toxic_buckets_widen_without_directional_pull():
    result = flow(trades=[trade(10000, 0, close_ms=NOW - 1), trade(0, 10000)])
    assert result['vpin_score'] == 1
    assert result['regime'] == 'ELEVATED_FLOW'
    assert not result['pull_bid'] and not result['pull_ask']


@pytest.mark.parametrize(('oracle', 'side'), [(101, 'ask'), (99, 'bid')])
def test_oracle_drift_pulls_side_and_widens(oracle, side):
    b = book(oracle_price=oracle)
    result = flow(b)
    assert abs(result['oracle_drift_bps']) == 100
    assert result[f'pull_{side}'] and result['spread_multiplier'] > 1
    assert not ladder(b, toxicity=result)[f'{side}s']


def test_public_book_imbalance_widens_and_reports_direction():
    result = flow(book(bid_depth_usd=9000))
    assert result['obi'] == D('.8')
    assert result['regime'] == 'ELEVATED_FLOW'
    assert result['spread_multiplier'] > 1


@pytest.mark.parametrize(('bars', 'reason'), [
    ([], 'MISSING_PUBLIC_TAPE'),
    ([{'symbol': 'BTC', 'venue': 'PUBLIC', 'close_ms': NOW}], 'INVALID_PUBLIC_TAPE'),
    ([{'symbol': 'BTC', 'venue': 'PUBLIC', 'close_ms': NOW - 10001,
       'buy_volume_usd': 5000, 'sell_volume_usd': 5000}], 'STALE_PUBLIC_TAPE'),
    ([{'symbol': 'BTC', 'venue': 'PUBLIC', 'close_ms': NOW,
       'buy_volume_usd': 5, 'sell_volume_usd': 5}], 'INSUFFICIENT_PUBLIC_VOLUME'),
])
def test_missing_or_stale_tape_pulls(bars, reason):
    result = flow(trades=bars)
    assert result['pull_reason'] == reason
    assert ladder(toxicity=result)['pull_reason'] == reason


def test_trade_close_and_availability_both_gate_telemetry():
    good = trade(close_ms=NOW - 1)
    future = trade('NaN', 0, close_ms=NOW + 1, symbol='OTHER')
    late = {'symbol': 'OTHER', 'venue': 'PUBLIC', 'close_ms': NOW, 'available_ms': NOW + 1}
    assert flow(trades=[good, future, late]) == flow(trades=[good])


def test_markouts_require_horizon_and_availability_and_report_sample_counts():
    complete = own_fill()
    incomplete = own_fill(timestamp_ms=NOW - 4_000,
                          mark_1s=mm.MarkoutSample(99, NOW + 1),
                          mark_5s=mm.MarkoutSample('NaN', NOW + 1000), mark_30s=None)
    result = flow(markouts=[complete, incomplete])
    with localcontext() as ctx:
        ctx.prec = 80
        assert result['markout_bps'] == {'1s': -D(10000) / 99,
                                        '5s': D(10000) / 99, '30s': D(20000) / 99}
    assert result['markout_counts'] == {'1s': 1, '5s': 1, '30s': 1}


def test_adverse_own_markout_widens_and_has_correct_sell_sign():
    row = own_fill(side='SELL', fill_price=100, mark_1s=mm.MarkoutSample(101, NOW - 29000))
    result = flow(markouts=[row])
    assert result['markout_bps']['1s'] == -100
    assert result['spread_multiplier'] > 1


def test_invalid_realized_markout_pulls():
    result = flow(markouts=[own_fill(mark_5s=mm.MarkoutSample(101, NOW - 25001))])
    assert result['pull_reason'] == 'INVALID_OWN_MARKOUT'


def test_late_markouts_do_not_read_unavailable_prices_or_market_identity():
    waiting = asdict(own_fill(mark_30s=mm.MarkoutSample(101, NOW + 1)))
    waiting['mark_30s'].pop('mid_price')
    late = own_fill(symbol='OTHER', available_ms=NOW + 1)
    result = flow(markouts=[waiting, late])
    assert result['pull_reason'] is None
    assert result['markout_counts'] == {'1s': 1, '5s': 1, '30s': 0}


def test_toxicity_is_bound_to_same_frame():
    baseline = flow()
    assert ladder(book(bid_depth_usd=9000), toxicity=baseline)['pull_reason'] == 'INVALID_TOXICITY'
    assert mm.compute_quote_ladder(book(), inv(), baseline, now_ms=NOW + 1)['pull_reason'] == 'INVALID_TOXICITY'
    assert ladder(toxicity={**baseline, 'vpin_score': D('NaN')})['pull_reason'] == 'INVALID_TOXICITY'


def test_quote_ladder_rejects_invalid_rehashed_telemetry():
    payload = {**flow(), 'pull_reason': ADDRESS}
    payload.pop('telemetry_sha256')
    payload['telemetry_sha256'] = mm._sha256(mm._json_value(payload))
    assert ladder(toxicity=payload)['pull_reason'] == 'INVALID_TOXICITY'


def test_reduce_only_remains_bounded_when_toxicity_advises_pulling_that_side():
    result = ladder(inventory=inv(10), toxicity=flow(trades=[trade(10000, 0)]), quote_size_qty=5)
    assert not result['bids'] and result['asks']
    assert sum(q['quantity'] for q in result['asks']) <= 10


def test_severe_flat_and_sub_lot_unwind_pull():
    assert ladder(defcon=mm.DEFCON_2_SEVERE)['pull_reason'] == 'NO_SAFE_REDUCTION'
    assert ladder(inventory=inv(D('.01')), defcon=mm.DEFCON_2_SEVERE)['pull_reason'] == 'NO_SAFE_REDUCTION'


@pytest.mark.parametrize('kwargs', [{'gamma': -1}, {'tau_s': 'NaN'}, {'defcon': True},
                                    {'quote_size_qty': 0}, {'kappa': 0}, {'levels': 0}])
def test_invalid_quote_parameters_pull(kwargs):
    assert ladder(**kwargs)['pull_reason'] == 'INVALID_QUOTE_PARAMETERS'


def test_volatility_and_fee_widen_and_rebate_tightens():
    base = ladder()['bid_half_spread']
    assert ladder(book(volatility_1m=1))['bid_half_spread'] > base
    assert ladder(maker_fee_bps=7)['bid_half_spread'] > base
    assert ladder(maker_fee_bps=-7)['bid_half_spread'] < base


def test_decimal_context_does_not_leak_into_calculations():
    expected = ladder(inventory=inv(D('3.14159')))
    with localcontext() as ctx:
        ctx.prec = 3
        assert ladder(inventory=inv(D('3.14159'))) == expected
        assert ctx.prec == 3


@pytest.mark.parametrize('key', ['customer_id', 'customer_order_id', 'clientOrders', 'user_order_book',
                                'private-flow', 'custody_account', 'api_key', 'PrivateKey',
                                'accessToken', 'exchange_credentials', 'mnemonic', 'password',
                                'token', 'customerAccount', 'user_id'])
def test_forbidden_keys_in_nested_metadata_are_hard_refusals(key):
    with pytest.raises(mm.ThreePlaneIsolationError, match='Three-Plane Isolation'):
        mm.build_mm_quoting_snapshot([], now_ms=NOW, metadata={'nested': [{key: 'value'}]})


@pytest.mark.parametrize('payload', ['book', 'tape', 'markout', 'inventory', 'toxicity', 'pnl', 'replay'])
def test_all_payload_boundaries_refuse_forbidden_fields(payload):
    bad = {'private_flow': 'never echo this'}
    calls = {
        'book': lambda: flow({**asdict(book()), **bad}),
        'tape': lambda: flow(trades=[{**asdict(trade()), 'close_ms': NOW + 1, **bad}]),
        'markout': lambda: flow(markouts=[{**asdict(own_fill()), **bad}]),
        'inventory': lambda: ladder(inventory={**asdict(inv()), **bad}),
        'toxicity': lambda: ladder(toxicity={**flow(), **bad}),
        'pnl': lambda: mm.decompose_mm_pnl([{**asdict(maker_fill()), **bad}], now_ms=NOW),
        'replay': lambda: mm.mm_quoting_digest_series([bad]),
    }
    with pytest.raises(mm.ThreePlaneIsolationError) as error:
        calls[payload]()
    assert 'never echo this' not in str(error.value)


def test_pnl_components_conserve_exact_usd_and_use_realized_fills():
    future = maker_fill(available_ms=NOW + 1, fill_price='NaN')
    result = mm.decompose_mm_pnl([maker_fill(), future], now_ms=NOW)
    assert result['fill_count'] == 1
    assert result['gross_spread_captured_usd'] == 2
    assert result['adverse_selection_usd'] == 1
    assert result['maker_rebate_usd'] == D('.0396')
    assert result['inventory_reval_usd'] == 3
    assert result['net_pnl_usd'] == D('4.0396')
    assert result['gross_spread_captured_usd'] + result['maker_rebate_usd'] - result['adverse_selection_usd'] + result['inventory_reval_usd'] == result['net_pnl_usd']
    assert result['maker_rebate_bps'] == 2


def test_pnl_sell_fee_and_favorable_markout():
    result = mm.decompose_mm_pnl([maker_fill(side='SELL', fill_price=101, markout_mid=99,
                                              valuation_mid=98, maker_rebate_bps=-2)], now_ms=NOW)
    assert result['net_pnl_usd'] == D('5.9596')
    assert result['adverse_selection_usd'] == -2
    assert result['maker_rebate_bps'] == -2


def frame(**changes):
    return {'book': asdict(book()), 'inventory': asdict(inv()), 'trades': [asdict(trade())], **changes}


def test_snapshot_is_canonical_json_and_masks_addresses_in_keys_and_values():
    row = frame(book=asdict(book(symbol=ADDRESS)), trades=[asdict(trade(symbol=ADDRESS))])
    snap = mm.build_mm_quoting_snapshot([row], now_ms=NOW, metadata={ADDRESS: [ADDRESS]})
    assert snap['schema'] == mm.SCHEMA == 'apex.mm_quoting.v1'
    assert snap['paper_shadow_only'] and snap['three_plane_isolated'] and not snap['live_order_capable']
    assert ADDRESS not in json.dumps(snap)
    assert '<masked-address>' in json.dumps(snap)
    assert mm.verify_mm_quoting_snapshot(json.loads(json.dumps(snap)))
    assert snap == mm.build_mm_quoting_snapshot([row], now_ms=NOW, metadata={ADDRESS: [ADDRESS]})


@pytest.mark.parametrize('field', ['summary', 'markets', 'toxicity', 'ladders', 'pnl_attribution',
                                   'risk_warnings', 'content_sha256', 'three_plane_isolated'])
def test_snapshot_tamper_detected(field):
    snap = mm.build_mm_quoting_snapshot([frame()], now_ms=NOW)
    assert mm.verify_mm_quoting_snapshot(snap)
    snap[field] = 'changed'
    assert not mm.verify_mm_quoting_snapshot(snap)


def test_replay_prefix_proof_and_deliberate_lookahead_control():
    rows = [
        {**frame(inventory=asdict(inv(i)), trades=[asdict(trade(5000 + i * 1000, 5000))],
                 markouts=[asdict(own_fill())]), 'now_ms': NOW + i}
        for i in range(6)
    ]
    values = mm.mm_quoting_digest_series(rows)
    assert len(set(values)) == len(rows)
    proof = prove_causality(mm.mm_quoting_digest_series, rows, seed=19)
    assert proof['passed'] and set(proof['prefix_sha256']) == set(range(1, 6))

    def lookahead(frames):
        digests = mm.mm_quoting_digest_series(frames)
        return digests[1:] + digests[-1:]

    failed = prove_causality(lookahead, rows, cuts=[3])
    assert failed['passed'] is False and failed['offending_index'] == 2


def test_atomic_cli_and_repeated_snapshot(tmp_path):
    out = tmp_path / 'reports' / 'sample.json'
    cmd = [sys.executable, '-X', 'specialize=0', '-m', 'apex.mm_quoting_engine',
           '--offline-sample', '--out', str(out)]
    subprocess.run(cmd, check=True, capture_output=True)
    initial = out.read_bytes()
    assert mm.verify_mm_quoting_snapshot(json.loads(initial))
    subprocess.run(cmd, check=True, capture_output=True)
    assert out.read_bytes() == initial
    assert list(out.parent.iterdir()) == [out]


def test_atomic_replace_failure_preserves_existing_output(tmp_path, monkeypatch):
    out = tmp_path / 'sample.json'
    out.write_text('old', encoding='utf-8')

    def fail(source, target):
        assert target == out and source.parent == out.parent and source.is_file()
        raise OSError('replace failed')

    monkeypatch.setattr(os, 'replace', fail)
    with pytest.raises(OSError, match='replace failed'):
        mm.main(['--offline-sample', '--out', str(out)])
    assert out.read_text(encoding='utf-8') == 'old'
    assert list(tmp_path.iterdir()) == [out]
