"""Execution audit: stale/future tape and missing depth must never become cheap fills."""
import json

import pandas as pd
import pytest

from apex.live import execution_audit as ea

T = 1_800_000_000_000


def test_fill_summary_distinguishes_order_mean_from_dollar_cost(tmp_path):
    p = tmp_path / 'fills.jsonl'
    rows = [dict(t='2026-11-11T01:00:00Z', kind='perp', coin='BTC', side=1,
                 ok=True, filled=1, avg_px=101, mid=100, fee=0.1),
            dict(t='2026-11-11T01:00:10Z', kind='perp', coin='ETH', side=-1,
                 ok=True, filled=10, avg_px=100, mid=100, fee=None),
            dict(t='2026-11-11T01:00:20Z', kind='perp', coin='ETH', side=-1,
                 ok=True, filled=0, avg_px=100, mid=100)]
    p.write_text('\n'.join(json.dumps(r) for r in rows), encoding='utf-8')
    fills, bad = ea.read_fills(p)
    out = ea.fill_summary(fills)
    assert bad == 0
    assert out['fills'] == 2
    assert out['order_mean_bp'] == pytest.approx(50)
    assert out['dollar_mean_bp'] == pytest.approx(100 * 101 / 1101)
    assert out['known_fee_notional_share'] == pytest.approx(101 / 1101)


def fixture():
    bbo = pd.DataFrame([(T, 99.9, 100.1), (T + 1000, 199, 201)],
                       columns=['time', 'bid', 'ask'])
    book = pd.DataFrame([(T, 'A', 0, 100.1, 1), (T, 'A', 1, 100.2, 2),
                         (T, 'B', 0, 99.9, 3)], columns=['time', 'side', 'level', 'px', 'sz'])
    return bbo, book


def test_replay_walks_only_past_book_and_pays_half_spread():
    bbo, book = fixture()
    r = ea.replay_one(bbo, book, T + 500, 1, 2)
    assert r['mid'] == 100
    assert r['half_spread_bp'] == pytest.approx(10)
    assert r['sweep_bp'] == pytest.approx(15)
    assert r['depth_bp'] == pytest.approx(5)
    assert r['book_age_ms'] == 500


def test_replay_does_not_extrapolate_missing_depth():
    bbo, book = fixture()
    r = ea.replay_one(bbo, book, T, 1, 4)
    assert r['half_spread_bp'] == pytest.approx(10)
    assert r['sweep_bp'] is None
    assert r['reason'] == 'insufficient depth'


def test_replay_rejects_future_and_stale_quotes():
    bbo, book = fixture()
    assert ea.replay_one(bbo, book, T - 1, 1, 1)['reason'] == 'no fresh quote'
    assert ea.replay_one(bbo, book, T + 3001, 1, 1)['reason'] == 'no fresh quote'


def test_stale_book_keeps_quote_but_has_no_sweep():
    bbo, book = fixture()
    bbo.loc[1, 'time'] = T + 16000
    r = ea.replay_one(bbo, book, T + 16000, -1, 1)
    assert r['half_spread_bp'] == pytest.approx(50)
    assert r['sweep_bp'] is None
    assert r['reason'] == 'no fresh book'


def test_read_reports_malformed_lines_and_invalid_fills(tmp_path):
    p = tmp_path / 'fills.jsonl'
    p.write_text('not json\n' + json.dumps(dict(ok=True, kind='perp', filled=1,
                  avg_px=100, mid=0, side=1, coin='BTC', t='2026-11-11')), encoding='utf-8')
    fills, bad = ea.read_fills(p)
    assert fills == []
    assert bad == 2


def test_incremental_update_keeps_unchanged_replay_and_measures_cycle_span(tmp_path):
    state = tmp_path / 'exec' / 'stack_max'
    (state / 'testnet').mkdir(parents=True)
    rows = [dict(t='2026-11-11T01:00:10Z', kind='perp', coin='BTC', side=1,
                 ok=True, filled=1, avg_px=101, mid=100, cloid='a'),
            dict(t='2026-11-11T01:00:40Z', kind='perp', coin='ETH', side=-1,
                 ok=True, filled=1, avg_px=100, mid=100, cloid='b')]
    (state / 'testnet_fills.jsonl').write_text('\n'.join(json.dumps(r) for r in rows), encoding='utf-8')
    (state / 'testnet' / 'journal.jsonl').write_text(json.dumps(dict(ran='2026-11-11T01:00:00',
        orders=[dict(cloid='a'), dict(cloid='b')])), encoding='utf-8')
    first = ea.update(exec_dir=tmp_path / 'exec', tape=tmp_path / 'tape', state=tmp_path / 'out')
    assert first['cycle_spans'][0]['first_to_last_fill_log_seconds'] == 30
    assert first['cycle_start_to_fill_log_seconds']['maximum'] == 40
    assert first['mainnet_replay']['notional_share'] == 0
    second = ea.update(exec_dir=tmp_path / 'exec', tape=tmp_path / 'tape', state=tmp_path / 'out')
    assert second['cached_replays'] == 2
    assert second['summary'] == first['summary']


def test_book_quote_clock_gap_is_drift_not_depth():
    bbo, book = fixture()
    book['px'] += 1
    r = ea.replay_one(bbo, book, T + 500, 1, 1)
    assert r['sweep_bp'] == pytest.approx(110)
    assert r['depth_bp'] == pytest.approx(0)
    assert r['book_spread_bp'] == pytest.approx(10)
    assert r['snapshot_drift_bp'] == pytest.approx(100)


def test_incremental_replay_rechecks_when_missing_tape_arrives(tmp_path):
    state = tmp_path / 'exec' / 'stack_max'
    state.mkdir(parents=True)
    row = dict(t='2026-11-11T01:00:00.500Z', kind='perp', coin='BTC', side=1,
               ok=True, filled=1, avg_px=100.1, mid=100)
    (state / 'testnet_fills.jsonl').write_text(json.dumps(row), encoding='utf-8')
    options = dict(exec_dir=tmp_path / 'exec', tape=tmp_path / 'tape', state=tmp_path / 'out')
    assert ea.update(**options)['mainnet_replay']['notional_share'] == 0
    ms = int(pd.Timestamp('2026-11-11T01:00:00Z').timestamp() * 1000)
    for kind, frame in zip(('bbo', 'book'), fixture()):
        frame['time'] += ms - T
        frame['coin'] = 'BTC'
        path = tmp_path / 'tape' / kind / '2026-11-11' / '01.csv.gz'
        path.parent.mkdir(parents=True)
        frame.to_csv(path, index=False, compression='gzip')
    result = ea.update(**options)
    assert result['cached_replays'] == 0
    assert result['mainnet_replay']['notional_share'] == 1
    assert result['mainnet_replay']['sweep_bp'] == pytest.approx(10)


def test_repeated_order_id_uses_latest_cycle_before_fill_log(tmp_path):
    state = tmp_path / 'exec' / 'stack_max'
    (state / 'testnet').mkdir(parents=True)
    rows = [dict(t='2026-11-11T01:00:10Z', kind='perp', coin='BTC', side=1,
                 ok=True, filled=1, avg_px=100, mid=100, cloid='a'),
            dict(t='2026-11-11T01:00:40Z', kind='perp', coin='BTC', side=1,
                 ok=True, filled=1, avg_px=100, mid=100, cloid='a')]
    (state / 'testnet_fills.jsonl').write_text('\n'.join(json.dumps(r) for r in rows), encoding='utf-8')
    runs = [dict(ran='2026-11-11T01:00:00', orders=[dict(cloid='a')]),
            dict(ran='2026-11-11T01:00:30', orders=[dict(cloid='a')])]
    (state / 'testnet' / 'journal.jsonl').write_text('\n'.join(json.dumps(r) for r in runs), encoding='utf-8')
    result = ea.run(exec_dir=tmp_path / 'exec', tape=tmp_path / 'tape')
    assert result['cycle_start_to_fill_log_seconds']['median'] == 10
    assert len(result['cycle_spans']) == 2
