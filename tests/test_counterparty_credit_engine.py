import hashlib
import json
import os
import subprocess
import sys
from dataclasses import asdict, replace
from decimal import Decimal, ROUND_UP, localcontext

import pytest

from apex import counterparty_credit_engine as credit
from apex.replay_harness import prove_causality


D = Decimal
NOW = 1720000000000
NAV = D('100000')


def telemetry(venue='Exchange', **overrides):
    fields = dict(
        venue=venue, custody_type='CEX_CUSTODIAL', nav_exposure_usd=D('10000'),
        por_coverage_ratio=D('1.10'), clean_reserve_pct=D('100'), outflow_24h_pct=D('0'),
        outflow_7d_pct=D('0'), withdrawal_latency_min=D('0'), withdrawals_halted=False,
        insurance_to_oi_pct=D('5'), audit_age_days=D('0'), timestamp_ms=NOW,
    )
    return credit.CounterpartyTelemetry(**(fields | overrides))


def score(**overrides):
    return credit.score_counterparty_credit(telemetry(**overrides), now_ms=NOW)


def plan(*rows, **settings):
    return credit.plan_counterparty_rebalance(rows, now_ms=NOW, total_fund_nav_usd=NAV, **settings)


def stress(*rows, **settings):
    return credit.simulate_counterparty_contagion(rows, now_ms=NOW, total_fund_nav_usd=NAV, **settings)


def snapshot(*rows, **settings):
    return credit.build_counterparty_credit_snapshot(rows, now_ms=NOW, total_fund_nav_usd=NAV, **settings)


def harbor(venue='Cold custody', *, custody_type='SELF_CUSTODY_ONCHAIN', **overrides):
    return telemetry(venue, custody_type=custody_type, **({'nav_exposure_usd': D(0)} | overrides))


def actions(plan_result):
    return {action['venue']: action for action in plan_result['actions']}


def test_exact_expected_loss_without_cent_rounding():
    result = score(nav_exposure_usd=D('14034.23'), clean_reserve_pct=D('97.5'))
    assert result['credit_rating'] == 'AAA'
    assert result['pd_bps'] == D('10')
    assert result['lgd_pct'] == D('45.875')
    assert result['expected_credit_loss_usd'] == D('6.4382030125')
    assert isinstance(result['credit_score'], Decimal)


@pytest.mark.parametrize(('rating', 'audit_days'), [
    ('AAA', 0), ('AA', 50), ('A', 100), ('BBB', 200),
    ('BB', 300), ('B', 400), ('CCC', 500), ('DEFAULT_WATCH', 600),
])
def test_credit_rating_bands(rating, audit_days):
    assert score(audit_age_days=audit_days)['credit_rating'] == rating


@pytest.mark.parametrize(('field', 'value', 'reason'), [
    ('withdrawals_halted', True, 'WITHDRAWALS_HALTED'),
    ('por_coverage_ratio', '0.999999', 'POR_UNDERCOVERED'),
    ('outflow_24h_pct', '25.0', 'OUTFLOW_24H_CRITICAL'),
    ('outflow_24h_pct', '75', 'OUTFLOW_24H_CRITICAL'),
    ('timestamp_ms', NOW - 86_400_001, 'STALE_TELEMETRY'),
])
def test_hard_overrides_force_zero_deposit_cap(field, value, reason):
    row = telemetry(**{field: value})
    result = credit.score_counterparty_credit(row, now_ms=NOW)
    assert result['credit_rating'] == 'DEFAULT_WATCH'
    assert result['credit_score'] == 0
    assert reason in result['reasons']
    action = actions(plan(row, harbor()))['Exchange']
    assert action['action'] == 'EVACUATE_IMMEDIATELY'
    assert action['exposure_cap_usd'] == action['new_deposit_cap_usd'] == 0


def test_override_reasons_are_combined():
    result = score(withdrawals_halted=True, por_coverage_ratio='0.99', outflow_24h_pct='30')
    assert set(result['reasons']) == {'WITHDRAWALS_HALTED', 'POR_UNDERCOVERED', 'OUTFLOW_24H_CRITICAL'}


def test_freshness_boundary_and_custom_limit():
    row = telemetry(timestamp_ms=NOW - 86_400_000)
    assert credit.score_counterparty_credit(row, now_ms=NOW)['credit_rating'] == 'AAA'
    assert credit.score_counterparty_credit(row, now_ms=NOW, max_age_ms=500)['credit_rating'] == 'DEFAULT_WATCH'


def test_full_coverage_and_subcritical_outflow_do_not_trigger_hard_override():
    assert score(por_coverage_ratio='1.00', outflow_24h_pct='24.999')['reasons'] == []


def test_native_token_heavy_reserve_mix_increases_pd_lgd_and_ecl():
    clean = score(por_coverage_ratio='1.20', clean_reserve_pct='99')
    concentrated = score(por_coverage_ratio='1.20', clean_reserve_pct='35')
    assert concentrated['credit_score'] < clean['credit_score']
    for key in ('pd_bps', 'lgd_pct', 'expected_credit_loss_usd'):
        assert concentrated[key] > clean[key]


def test_protected_custody_lgd_is_lower():
    ordered = [score(custody_type=kind)['lgd_pct'] for kind in (
        'SELF_CUSTODY_ONCHAIN', 'OES_CUSTODIAN', 'PRIME_BROKER', 'CEX_CUSTODIAL',
    )]
    assert ordered == sorted(set(ordered))


@pytest.mark.parametrize(('field', 'value'), [
    ('nav_exposure_usd', '-1'), ('nav_exposure_usd', 'NaN'), ('nav_exposure_usd', 'sNaN'),
    ('nav_exposure_usd', 'Infinity'), ('nav_exposure_usd', '-Infinity'),
    ('nav_exposure_usd', float('inf')), ('nav_exposure_usd', False), ('nav_exposure_usd', None),
    ('nav_exposure_usd', '1e-19'), ('nav_exposure_usd', '1e99'),
    ('por_coverage_ratio', True), ('por_coverage_ratio', '-0.01'), ('por_coverage_ratio', 'bad'),
    ('clean_reserve_pct', '100.1'), ('clean_reserve_pct', '-1'), ('clean_reserve_pct', 'NaN'),
    ('outflow_24h_pct', '-1'), ('outflow_7d_pct', '101'), ('withdrawal_latency_min', 'NaN'),
    ('insurance_to_oi_pct', '-1'), ('audit_age_days', 'Inf'), ('withdrawals_halted', 'false'),
    ('withdrawals_halted', 0), ('timestamp_ms', NOW + 1), ('timestamp_ms', -1),
    ('timestamp_ms', True), ('timestamp_ms', str(NOW)), ('custody_type', 'UNKNOWN'),
    ('custody_type', []), ('venue', ''), ('venue', '   '), ('venue', 'Venue\nName'),
])
def test_malformed_telemetry_fails_closed(field, value):
    with pytest.raises(ValueError):
        score(**{field: value})


@pytest.mark.parametrize('field', list(asdict(telemetry())))
def test_missing_telemetry_fields_are_rejected(field):
    row = asdict(telemetry())
    row.pop(field)
    with pytest.raises(ValueError):
        credit.score_counterparty_credit(row, now_ms=NOW)


@pytest.mark.parametrize('key', ['private_key', 'apiSecret', 'walletSeed', 'customer_id', 'customerEmail', 'ssn', 'raw_orders'])
def test_forbidden_fields_are_rejected_without_echo(key):
    row = asdict(telemetry()) | {key: 'fixture-sensitive-value'}
    with pytest.raises(ValueError, match='field') as exc:
        snapshot(row)
    assert 'fixture-sensitive-value' not in str(exc.value)


@pytest.mark.parametrize('now', [True, -1, str(NOW), None, D(NOW)])
def test_invalid_clocks_are_rejected(now):
    with pytest.raises(ValueError):
        credit.score_counterparty_credit(telemetry(), now_ms=now)


@pytest.mark.parametrize('settings', [
    dict(max_single_venue_nav_pct=True), dict(max_single_venue_nav_pct='101'),
    dict(max_single_venue_nav_pct='1e-99'), dict(defcon='low'), dict(defcon=[]),
    dict(max_age_ms=False), dict(max_age_ms=0),
])
def test_invalid_plan_settings_are_rejected(settings):
    with pytest.raises(ValueError):
        plan(telemetry(), **settings)


@pytest.mark.parametrize('nav', [0, -1, True, 'NaN', 'Inf', None])
def test_invalid_nav_is_rejected(nav):
    with pytest.raises(ValueError):
        credit.plan_counterparty_rebalance([telemetry()], now_ms=NOW, total_fund_nav_usd=nav)


@pytest.mark.parametrize('function', [plan, stress, snapshot])
def test_missing_portfolio_cannot_report_solvency(function):
    with pytest.raises(ValueError, match='telemetry row'):
        function()


def test_emergency_sources_are_matched_first_with_conservative_cent_rounding():
    result = plan(
        telemetry('Oversized', nav_exposure_usd='39525.018'),
        telemetry('Run', nav_exposure_usd='24000.019', outflow_24h_pct='30'),
        harbor('Z-Self'), harbor('A-OES', custody_type='OES_CUSTODIAN'),
    )
    transfers = result['proposals']
    assert [(p['from_venue'], p['to_venue'], p['amount_usd']) for p in transfers] == [
        ('Run', 'Z-Self', D('24000.01')), ('Oversized', 'Z-Self', D('999.99')),
        ('Oversized', 'A-OES', D('13525.02')),
    ]
    assert all(p['dry_run_only'] is p['requires_owner_approval'] is True for p in transfers)
    assert sum(result['evacuation_outflows'].values()) == sum(result['safe_harbor_inflows'].values())
    assert result['total_proposed_outflow_usd'] == D('38525.02')
    assert actions(result)['Oversized']['action'] == 'TRIM_TO_CAP'
    assert actions(result)['Z-Self']['action'] == 'HOLD'
    assert actions(result)['Run']['subcent_excess_usd'] == D('0.009')


@pytest.mark.parametrize(('defcon', 'cap'), [
    ('DEFCON_5_CALM', '25000'), ('DEFCON_4_GUARDED', '25000'), ('DEFCON_3_ELEVATED', '25000'),
    ('DEFCON_2_SEVERE', '12500'), ('DEFCON_1_EMERGENCY', '6250'),
])
def test_defcon_tightens_custody_caps_without_blocking_reductions(defcon, cap):
    result = plan(telemetry(nav_exposure_usd='18000'), telemetry('Frozen', withdrawals_halted=True), harbor(),
                  defcon=defcon)
    by_venue = actions(result)
    assert by_venue['Exchange']['exposure_cap_usd'] == D(cap)
    assert by_venue['Cold custody']['exposure_cap_usd'] == D('25000')
    assert result['evacuation_outflows']['Frozen'] == D('10000')
    assert by_venue['Frozen']['new_deposit_cap_usd'] == 0


def test_rating_cap_is_binding_when_lower_than_fund_cap():
    result = plan(telemetry(audit_age_days=200), harbor(), max_single_venue_nav_pct='80')
    assert actions(result)['Exchange']['exposure_cap_usd'] == D('10000')


def test_limited_safe_harbor_capacity_keeps_remaining_evacuation_visible():
    result = plan(telemetry(withdrawals_halted=True), harbor(nav_exposure_usd='24999.99'),
                  harbor('Stale', timestamp_ms=NOW - 86_400_001), telemetry('AAA CEX', nav_exposure_usd=0))
    action = actions(result)['Exchange']
    assert action['action'] == 'EVACUATE_IMMEDIATELY'
    assert action['requested_outflow_usd'] == D('10000')
    assert action['unallocated_outflow_usd'] == D('9999.99')
    assert result['safe_harbor_inflows'] == {'Cold custody': D('0.01')}


def test_no_safe_harbor_preserves_emergency_evacuation_demand():
    result = plan(telemetry(withdrawals_halted=True))
    assert result['proposals'] == []
    assert result['evacuation_outflows'] == result['safe_harbor_inflows'] == {}
    assert result['total_unallocated_outflow_usd'] == D('10000')
    assert actions(result)['Exchange']['action'] == 'EVACUATE_IMMEDIATELY'


def test_destination_deposit_room_is_after_proposed_inflow():
    result = plan(telemetry(withdrawals_halted=True), harbor())
    assert actions(result)['Cold custody']['new_deposit_cap_usd'] == D('15000')


def test_duplicate_venues_fail_closed_including_mask_collisions():
    first = '0xAbCd' + '1' * 32 + '1234'
    second = '0xaBcD' + '2' * 32 + '1234'
    for a, b in [(' Exchange ', 'exchange'), (first, second)]:
        with pytest.raises(ValueError, match='unique'):
            plan(telemetry(a), telemetry(b))


def test_one_venue_stress_and_post_default_nav():
    result = stress(telemetry())
    assert result['worst_single_venue'] == 'Exchange'
    assert result['worst_single_venue_loss_usd'] == D('4500')
    assert result['post_worst_default_nav_pct'] == D('95.5')
    assert result['joint_default_venues'] == []
    assert result['joint_default_loss_usd'] == 0
    assert result['solvency_grade'] == 'FORTRESS'


def test_joint_stress_uses_worst_two_custodial_or_prime_losses():
    result = stress(telemetry('First', nav_exposure_usd='40000'),
                    telemetry('Second', custody_type='PRIME_BROKER', nav_exposure_usd='20000'),
                    telemetry('Third'), harbor(nav_exposure_usd='180000'))
    assert result['worst_single_venue'] == 'First'
    assert result['joint_default_venues'] == ['First', 'Second']
    assert result['joint_default_loss_usd'] == D('30625')
    assert result['post_joint_default_nav_pct'] == D('69.375')
    assert result['solvency_grade'] == 'CRITICAL_EXPOSURE'


def test_joint_uplift_is_capped_at_combined_exposure_and_nav_can_be_negative():
    result = stress(telemetry('A', nav_exposure_usd='80000', clean_reserve_pct=0),
                    telemetry('B', nav_exposure_usd='80000', clean_reserve_pct=0),
                    contagion_uplift_pct=100)
    assert result['joint_default_loss_usd'] == D('160000')
    assert result['post_joint_default_nav_pct'] == D('-60')


def test_joint_stress_selects_largest_loss_after_uplift_and_exposure_cap():
    result = stress(telemetry('A', nav_exposure_usd=50000, por_coverage_ratio='.70', clean_reserve_pct=0),
                    telemetry('B', nav_exposure_usd=50000, por_coverage_ratio='.70', clean_reserve_pct=0),
                    telemetry('C', custody_type='PRIME_BROKER', nav_exposure_usd=100000),
                    contagion_uplift_pct=100)
    assert result['joint_default_venues'] == ['A', 'C']
    assert result['joint_default_loss_usd'] == D(150000)


@pytest.mark.parametrize(('exposure', 'grade'), [(10000, 'FORTRESS'), (20000, 'RESILIENT'),
                                                (40000, 'CONCENTRATED'), (60000, 'CRITICAL_EXPOSURE')])
def test_solvency_grades(exposure, grade):
    assert stress(telemetry(nav_exposure_usd=exposure))['solvency_grade'] == grade


def test_snapshot_masks_identifiers_everywhere_and_is_permutation_invariant():
    address = '0x' + 'a1' * 20
    run = telemetry(f'Exchange {address}', withdrawals_halted=True)
    safe = harbor(f'Cold {address.upper()}')
    result = snapshot(run, safe)
    encoded = json.dumps(result)
    assert address.lower() not in encoded.lower()
    assert '0xa1a1...a1a1' in encoded
    assert result == snapshot(safe, run)
    assert result['schema'] == credit.SCHEMA == 'apex.counterparty_credit.v1'
    assert result['paper_shadow_only'] is result['three_plane_isolated'] is True
    assert result['live_order_capable'] is False
    assert result['rebalance_plan']['proposals'][0]['amount_usd'] == '10000'
    assert credit.verify_counterparty_credit_snapshot(result)


def test_context_and_equivalent_decimal_encoding_do_not_change_snapshot():
    expected = snapshot(telemetry(), harbor())
    with localcontext() as context:
        context.prec = 3
        context.rounding = ROUND_UP
        assert snapshot(telemetry(nav_exposure_usd='10000.000', audit_age_days='-0'), harbor()) == expected


def rehash(result):
    payload = {key: value for key, value in result.items() if key != 'content_sha256'}
    canonical = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)
    return payload | {'content_sha256': hashlib.sha256(canonical.encode('ascii')).hexdigest()}


@pytest.mark.parametrize('tamper', [
    'data', 'digest', 'non_ascii', 'missing', 'schema', 'plane', 'flag', 'secret', 'address', 'action_flag',
])
def test_tamper_and_privacy_violations_fail_snapshot_verification(tamper):
    result = snapshot(telemetry())
    if tamper == 'data':
        result['counterparties'][0]['pd_bps'] = '0'
    elif tamper == 'digest':
        result['content_sha256'] = '0' * 64
    elif tamper == 'non_ascii':
        result['content_sha256'] = 'é' * 64
    elif tamper == 'missing':
        result.pop('summary')
    else:
        if tamper == 'schema':
            result['schema'] = 'wrong.schema'
        elif tamper == 'plane':
            result['three_plane_isolated'] = False
        elif tamper == 'flag':
            result['live_order_capable'] = 0
        elif tamper == 'secret':
            result['summary']['customerEmail'] = 'fixture-sensitive-value'
        elif tamper == 'action_flag':
            result['rebalance_plan']['actions'][0]['requires_owner_approval'] = False
        else:
            result['counterparties'][0]['venue'] = '0x' + 'CD' * 20
        result = rehash(result)
    assert not credit.verify_counterparty_credit_snapshot(result)


def frames():
    return [dict(now_ms=NOW + delta, counterparties=[asdict(telemetry(outflow_24h_pct=D(outflow))), asdict(harbor())])
            for delta, outflow in enumerate([0, 12, 29, 4, 44, 55])]


def digest_series(replay_frames):
    return credit.counterparty_credit_digest_series(replay_frames, total_fund_nav_usd=NAV)


def test_replay_proves_every_prefix_against_future_changes():
    series = digest_series(frames())
    assert len(set(series)) == len(series)
    result = prove_causality(digest_series, frames(), seed=17)
    assert result['passed']
    assert set(result['prefix_sha256']) == set(range(1, len(series)))
    assert all(len(digest) == 64 for digest in result['prefix_sha256'].values())


def test_replay_detects_negative_control_using_future_outflows():
    def future_outflow_leak(replay_frames):
        digests = digest_series(replay_frames)
        future_outflow = int(replay_frames[-1]['counterparties'][0]['outflow_24h_pct'])
        return [digest + future_outflow for digest in digests]

    result = prove_causality(future_outflow_leak, frames(), seed=17)
    assert result['passed'] is False
    assert (result['cut'], result['offending_index']) == (1, 0)


def test_invalid_replay_frame_emits_fail_closed_sentinel():
    valid = frames()[0]
    leaked = valid | {'counterparties': [asdict(replace(telemetry(), timestamp_ms=NOW + 1))]}
    assert digest_series([valid, leaked, valid]) == [digest_series([valid])[0], -1, digest_series([valid])[0]]


def test_replay_frame_can_supply_its_available_nav():
    frame = dict(now_ms=NOW, counterparties=[asdict(telemetry())], total_fund_nav_usd='200000')
    expected = credit.build_counterparty_credit_snapshot([telemetry()], now_ms=NOW, total_fund_nav_usd='200000')
    assert digest_series([frame]) == [int(expected['content_sha256'], 16)]


def test_cli_atomically_replaces_destination_with_verified_json(tmp_path):
    destination = tmp_path / 'snapshot.json'
    destination.write_text('old snapshot', encoding='utf-8')
    command = [sys.executable, '-X', 'specialize=0', '-m', 'apex.counterparty_credit_engine',
               '--offline-sample', '--out', str(destination)]
    subprocess.run(command, check=True, capture_output=True, text=True)
    result = json.loads(destination.read_text(encoding='utf-8'))
    assert result == rehash(result)
    assert credit.verify_counterparty_credit_snapshot(result)
    first = destination.read_bytes()
    subprocess.run(command, check=True, capture_output=True, text=True)
    assert destination.read_bytes() == first
    assert list(tmp_path.iterdir()) == [destination]


def test_cli_preserves_prior_snapshot_and_cleans_temp_on_replace_failure(tmp_path, monkeypatch):
    destination = tmp_path / 'snapshot.json'
    destination.write_bytes(b'prior')
    observed = []
    real_fsync = os.fsync

    def fsync(fd):
        observed.append('sync')
        real_fsync(fd)

    def fail_replace(staged, target):
        assert staged.parent == target.parent == tmp_path
        observed.append('replace')
        raise OSError('simulated replace failure')

    monkeypatch.setattr(credit.os, 'fsync', fsync)
    monkeypatch.setattr(credit.os, 'replace', fail_replace)
    with pytest.raises(OSError, match='simulated replace failure'):
        credit.main(['--offline-sample', '--out', str(destination)])
    assert observed == ['sync', 'replace']
    assert destination.read_bytes() == b'prior'
    assert list(tmp_path.iterdir()) == [destination]
