import json
import os
import subprocess
import sys
from dataclasses import asdict, replace
from decimal import Decimal as D, localcontext

import pytest

from apex import compliance_surveillance as compliance
from apex.replay_harness import prove_causality


HOUR = 3_600_000
BUILDER = '0x' + 'Ab' * 20
MANDATE = compliance.FundMandatePolicy(
    'test-fund', ('FROZEN',), ('blocked',), D('0.50'), D('0.75'), D('1.20'),
    allow_shorting=False, builder_account_ids=(BUILDER,),
)
ORDER = compliance.ProposedOrder('test-order', 'hl', 'BTC', 'buy', 100, False, 'house', 'mm', 0)


def gate(order=ORDER, *, nav=1000, positions=None, venues=None, mandate=MANDATE):
    return compliance.evaluate_pretrade_mandate(
        mandate, nav, {} if positions is None else positions,
        {'other': 100} if venues is None else venues, order, now_ms=1,
    )


def event(event_id, ts_ms, *, order_id=None, venue='hl', symbol='BTC', account_id='house',
          side='buy', event_type='FILL', qty=1, price=100, **flags):
    return compliance.OrderLifecycleEvent(
        event_id, order_id or event_id, venue, symbol, account_id, 'mm', side,
        event_type, qty, price, ts_ms, **flags,
    )


def surveillance(events, now_ms=HOUR, **config):
    return compliance.run_market_abuse_surveillance(
        events, now_ms=now_ms, cfg=compliance.SurveillanceConfig(**config),
    )


def test_mandate_checks_projected_exposure_and_risk_reduction_exemptions():
    positions = {'btc': 350, 'ETH': -750}
    venues = {'HL': 900, 'other': 100}
    order = replace(ORDER, symbol='FROZEN', venue='BLOCKED', side='sell', notional_usd=500)
    expected = {'RESTRICTED_SYMBOL', 'BLOCKED_VENUE', 'SHORTING_DISALLOWED', 'GROSS_LEVERAGE_BREACH'}
    opening = gate(order, positions=positions, venues=venues)
    assert not opening['allowed'] and set(opening['flags']) == expected
    reduced = gate(replace(order, reduce_only=True), positions=positions, venues=venues)
    assert reduced['allowed'] and set(reduced['flags']) == expected

    over = gate(replace(ORDER, notional_usd=D('150.0000000001')), positions=positions, venues=venues)
    assert set(over['flags']) == {'SINGLE_ASSET_CONCENTRATION_BREACH', 'VENUE_CONCENTRATION_BREACH',
                                 'GROSS_LEVERAGE_BREACH'}
    boundary = gate(replace(ORDER, notional_usd=150), positions={'BTC': 350, 'ETH': 700},
                    venues={'hl': 750, 'other': 300})
    assert boundary['allowed']
    assert gate(replace(ORDER, side='sell'), positions={'BTC': 200})['allowed']
    assert 'BLOCKED_VENUE' in gate(ORDER, mandate=replace(MANDATE, blocked_venues=('hyperliquid',)))['flags']


def test_three_plane_blocks_even_reductions_and_configured_builder_reuse():
    for order in (
        replace(ORDER, reduce_only=True, is_customer_flow=True),
        replace(ORDER, reduce_only=True, account_id=BUILDER.lower()),
        replace(ORDER, reduce_only=True, builder_address_reuse=True),
    ):
        result = gate(order, mandate=replace(MANDATE, require_three_plane_isolation=False))
        assert not result['allowed'] and result['flags'] == ['THREE_PLANE_BREACH']
    result = surveillance([
        event('customer', 2, is_customer_flow=True, is_internal_cross=True),
        event('builder', 3, account_id=BUILDER.lower()),
        {'extra': [{'isCustomerFlow': True, 'customerEmail': 'do-not-copy@example.org'}]},
    ], builder_account_ids=(BUILDER,))
    assert [a['code'] for a in result['alerts']] == ['THREE_PLANE_AUDIT_BREACH'] * 3
    assert all(a['severity'] == 'CRIT' for a in result['alerts'])
    assert result['rejections'] == [{'source': 'lifecycle_event', 'code': 'INVALID_EVENT'}]
    assert 'do-not-copy' not in json.dumps(result)
    assert BUILDER.lower() not in json.dumps(result).lower()


def test_wash_trade_matches_accounts_within_a_market_and_excludes_internal_crosses():
    buy = event('buy', 100, account_id='prop-a', qty=2)
    sell = event('sell', 5_100, account_id='prop-b', venue='Hyperliquid', side='sell', price=D('100.01'))
    result = surveillance([sell, buy, sell], wash_price_tol_bp=1)
    assert [(row['code'], row['event_ids'], row['matched_qty']) for row in result['alerts']] == [
        ('WASH_TRADE_ALERT', ['buy', 'sell'], '1'),
    ]
    for unrelated in (replace(sell, is_internal_cross=True), replace(sell, venue='other'),
                      replace(sell, symbol='ETH'), replace(sell, ts_ms=5_101),
                      replace(sell, price=D('100.01001'))):
        assert surveillance([buy, unrelated], wash_price_tol_bp=1)['alerts'] == []


def test_spoofing_requires_matching_lifecycle_and_separately_checks_venue_ratio():
    new = event('new', 0, order_id='quote', event_type='NEW')
    cancel = event('cancel', 1_000, order_id='quote', event_type='CANCEL')
    fill = event('fill', 700, side='sell', account_id='prop-b')
    alerts = surveillance([fill, cancel, new])['alerts']
    assert [(a['code'], a['trigger']) for a in alerts] == [('SPOOFING_LAYER_ALERT', 'rapid_pull')]
    assert surveillance([new, replace(cancel, account_id='other'), fill])['alerts'] == []
    assert surveillance([new, replace(cancel, side='sell'), fill])['alerts'] == []
    assert surveillance([new, cancel, replace(fill, symbol='ETH')])['alerts'] == []
    assert surveillance([new, cancel, replace(fill, ts_ms=2_001)])['alerts'] == []
    assert surveillance([new, cancel, replace(fill, order_id='quote', account_id='house')])['alerts'] == []
    tape = [event(f'pull-{i}', i, event_type='CANCEL') for i in range(21)]
    unrelated_fills = [event(f'other-{i}', i, venue='other') for i in range(25)]
    result = surveillance(tape + unrelated_fills)
    assert [a['trigger'] for a in result['alerts']] == ['cancel_to_fill_ratio']
    assert D(result['cancel_to_fill_ratio']) == D('0.84')
    assert surveillance(tape[:20])['alerts'] == []


def test_marking_close_uses_completed_hour_external_directional_aggressive_volume():
    tape = [event('base', 0, qty=2, side='sell'),
            event('burst-a', HOUR - 60_000, qty=3), event('burst-b', HOUR - 1, qty=5),
            event('internal', HOUR - 50, qty=100, is_internal_cross=True),
            event('on-settlement', HOUR, qty=100, price=101, side='sell')]
    cfg = {'close_volume_share_threshold': D('0.75')}
    assert surveillance(tape[:-1], HOUR - 1, **cfg)['alerts'] == []
    alerts = surveillance(tape, **cfg)['alerts']
    assert [(a['code'], a['volume_share'], a['settlement_ms']) for a in alerts] == [
        ('MARKING_THE_CLOSE_ALERT', '0.8', HOUR),
    ]
    assert not surveillance(tape, close_volume_share_threshold=D('0.8'))['alerts']
    for changed in (replace(tape[2], is_aggressive=False), replace(tape[2], side='sell'),
                    replace(tape[2], venue='other')):
        assert not surveillance([*tape[:2], changed, *tape[3:]], **cfg)['alerts']


@pytest.mark.parametrize('value', [D('NaN'), D('Inf'), True, 0, '-1', 0.125])
def test_rejects_malformed_decimals(value):
    with pytest.raises(ValueError):
        gate(replace(ORDER, notional_usd=value))
    assert surveillance([event('qty', 1, qty=value), event('price', 1, price=value)])['rejections'] == [
        {'source': 'lifecycle_event', 'code': 'INVALID_EVENT'},
        {'source': 'lifecycle_event', 'code': 'INVALID_EVENT'},
    ]


@pytest.mark.parametrize('stamp', [True, -1, '1', 1.0, HOUR + 1, 253_402_300_800_000])
def test_rejects_malformed_or_future_timestamps(stamp):
    with pytest.raises(ValueError):
        gate(replace(ORDER, ts_ms=stamp))
    assert surveillance([event('bad-timestamp', stamp)])['rejections']


def test_opening_fails_closed_on_bad_portfolio_input_and_reductions_stay_eligible():
    for bad in (None, D('NaN'), True, -1):
        decision = gate(nav=bad)
        assert decision['flags'] == ['INVALID_PORTFOLIO'] and not decision['allowed']
        assert gate(replace(ORDER, reduce_only=True), nav=bad)['allowed']
    assert not gate(positions={'privateKey': 100})['allowed']
    with pytest.raises(ValueError):
        surveillance([], wash_window_ms=True)


def test_snapshot_rejects_private_keys_masks_addresses_and_verifies_hash():
    private_event = {'metadata': [{'privateKey': 'do-not-copy'}]}
    private_order = {'metadata': {'customer_email': 'do-not-copy@example.org'}}
    orders = [replace(ORDER, order_id=f'order-{BUILDER}', symbol='FROZEN'), private_order]
    tape = [event(BUILDER, 0), event('sell', 0, side='sell'), private_event]
    args = MANDATE, 1000, {}, {'other': 100}, orders, tape, HOUR
    report = compliance.build_compliance_snapshot(*args)
    assert report['schema'] == 'apex.compliance_surveillance.v1'
    assert report['summary']['compliance_verdict'] == 'REVIEW_REQUIRED'
    assert report['summary']['blocked_openings'] == 2 and report['summary']['wash_alerts'] == 1
    assert report['summary']['rejections'] == 2
    payload = json.dumps(report)
    assert BUILDER.lower() not in payload.lower() and 'do-not-copy' not in payload
    assert '0xAbAb' in payload
    assert compliance.verify_compliance_snapshot(json.loads(payload))
    with localcontext() as context:
        context.prec = 3
        assert compliance.build_compliance_snapshot(*args) == report
    assert compliance.build_compliance_snapshot(*args[:5], tape[::-1], HOUR) == report
    report['summary']['compliance_verdict'] = 'CLEAR'
    assert not compliance.verify_compliance_snapshot(report)


def test_failed_inputs_cannot_produce_clear_or_double_count_conflicting_event_ids():
    duplicate = event('duplicate', 2)
    result = surveillance([duplicate, replace(duplicate, side='sell')])
    assert result['alerts'] == [] and result['rejections']
    report = compliance.build_compliance_snapshot(MANDATE, None, {}, {}, [], [], HOUR)
    assert report['summary']['compliance_verdict'] == 'REVIEW_REQUIRED'
    report = compliance.build_compliance_snapshot(
        MANDATE, 1000, {}, {}, [], [event('breach', 1, account_id=BUILDER)], HOUR,
    )
    assert report['summary']['compliance_verdict'] == 'ESCALATE_CRIT'


def test_replay_proves_causality_and_rejects_a_tape_wide_leak():
    frames = [
        {'now_ms': ts, 'mandate': MANDATE, 'portfolio_nav_usd': 1000,
         'current_positions_usd': {}, 'current_venue_notional_usd': {},
         'proposed_orders': [], 'lifecycle_events': [asdict(row)] if row is not None else []}
        for ts, row in [(1, event('one', 1)), (2, event('two', 2, side='sell')),
                        (3, event('future', 4, side='sell')), (4, None)]
    ]
    series = compliance.compliance_digest_series
    proof = prove_causality(series, frames, seed=9)
    assert proof['passed'] and set(proof['prefix_sha256']) == {1, 2, 3}
    def leaky_detector(rows):
        future_tape = [row for frame in rows for row in frame['lifecycle_events']]
        return [int(compliance.build_compliance_snapshot(
            MANDATE, 1000, {}, {}, [], future_tape, frame['now_ms'],
        )['snapshot_sha256'], 16) for frame in rows]

    assert not prove_causality(leaky_detector, frames)['passed']
    expected = compliance.build_compliance_snapshot(
        MANDATE, 1000, {}, {}, [], [frames[0]['lifecycle_events'][0], frames[1]['lifecycle_events'][0], None], 4,
    )
    assert series(frames)[-1] == int(expected['snapshot_sha256'], 16)


def test_replay_preserves_firewall_breach_on_rows_with_bad_timestamps():
    event_with_pii = {'timestamp': True, 'isCustomerFlow': True, 'customerEmail': 'do-not-copy@example.org'}
    frame = {'now_ms': 3, 'mandate': MANDATE, 'portfolio_nav_usd': 1000, 'current_positions_usd': {},
             'current_venue_notional_usd': {}, 'proposed_orders': [], 'lifecycle_events': [event_with_pii]}
    report = compliance.build_compliance_snapshot(MANDATE, 1000, {}, {}, [], [event_with_pii], 3)
    assert report['summary']['compliance_verdict'] == 'ESCALATE_CRIT'
    assert compliance.compliance_digest_series([frame]) == [int(report['snapshot_sha256'], 16)]


def test_offline_cli_atomically_replaces_existing_report(tmp_path, monkeypatch):
    path = tmp_path / 'nested' / 'compliance.json'
    path.parent.mkdir()
    path.write_text('{}', encoding='utf-8')
    subprocess.run([sys.executable, '-X', 'specialize=0', '-m', 'apex.compliance_surveillance',
                    '--offline-sample', '--out', str(path)], check=True)
    assert compliance.verify_compliance_snapshot(json.loads(path.read_text(encoding='utf-8')))
    previous = path.read_bytes()

    def interrupt_replace(source, target):
        assert source.parent == path.parent and target == path
        assert compliance.verify_compliance_snapshot(json.loads(source.read_bytes()))
        assert target.read_bytes() == previous
        raise OSError('replace interrupted')

    monkeypatch.setattr(os, 'replace', interrupt_replace)
    with pytest.raises(OSError, match='replace interrupted'):
        compliance.main(['--offline-sample', '--out', str(path)])
    assert path.read_bytes() == previous
    assert list(path.parent.iterdir()) == [path]
