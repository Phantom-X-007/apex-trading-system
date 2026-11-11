"""TWAP lifecycle: no history or late observation may become an earlier signal."""
import json

import pandas as pd
import pytest

from apex import twap_lifecycle as lc

T0 = pd.Timestamp("2026-11-11 10:00")
USER = "0x" + "1" * 40


def event(status="terminated", at=None, **changes):
    state = dict(coin="BTC", side="B", sz="10", executedSz="3", executedNtl="300", minutes=240,
                 reduceOnly=False, randomize=False, timestamp=int(T0.timestamp() * 1000), user=USER)
    state.update(changes)
    return {"time": int((at or T0 + pd.Timedelta(minutes=30)).timestamp()), "twapId": 1,
            "state": state, "status": {"status": status}}


def poll(tmp_path, now, rows=None, fetch=None):
    return lc.record(tmp_path, users=[USER], fetch=fetch or (lambda user: rows or []), clock=lambda: now)


def test_old_history_is_archived_but_not_turned_into_new_abandoned_demand(tmp_path):
    poll(tmp_path, T0, [event(at=T0 - pd.Timedelta(days=1))])
    assert lc.abandoned(tmp_path, T0 + pd.Timedelta(hours=1)).empty
    assert len(lc.load(tmp_path, "events")) == 1


def test_event_is_known_only_when_poll_finishes_and_duplicate_does_not_double_it(tmp_path):
    poll(tmp_path, T0, [])
    poll(tmp_path, T0 + pd.Timedelta(hours=1), [event()])
    assert lc.abandoned(tmp_path, T0 + pd.Timedelta(minutes=45)).empty
    assert lc.abandoned(tmp_path, T0 + pd.Timedelta(hours=1))["BTC"] == -7.0
    poll(tmp_path, T0 + pd.Timedelta(hours=2), [event()])
    assert len(lc.load(tmp_path, "events")) == 1
    assert lc.abandoned(tmp_path, T0 + pd.Timedelta(hours=2))["BTC"] == -7.0


@pytest.mark.parametrize("row", [event(status="finished"), event(status="activated"), event(reduceOnly=True),
    event(coin="@123"), event(executedSz="11"), event(sz="nan"), event(side="invalid"),
    event(at=T0 + pd.Timedelta(days=1))])
def test_non_aborts_and_invalid_or_future_events_never_supply_demand(tmp_path, row):
    poll(tmp_path, T0, [])
    poll(tmp_path, T0 + pd.Timedelta(hours=1), [row])
    assert lc.abandoned(tmp_path, T0 + pd.Timedelta(hours=1)).empty


def test_sell_abort_is_positive_and_obsolete_observation_is_unavailable(tmp_path):
    poll(tmp_path, T0, [])
    poll(tmp_path, T0 + pd.Timedelta(hours=1), [event(side="A")])
    assert lc.abandoned(tmp_path, T0 + pd.Timedelta(hours=1))["BTC"] == 7.0
    assert lc.abandoned(tmp_path, T0 + pd.Timedelta(hours=4)).empty


def test_failed_poll_is_visible_and_cannot_become_zero_flow(tmp_path):
    poll(tmp_path, T0, [])
    poll(tmp_path, T0 + pd.Timedelta(hours=1), [event()])
    def fail(user):
        raise TimeoutError("public endpoint unavailable")
    result = poll(tmp_path, T0 + pd.Timedelta(hours=2), fetch=fail)
    assert result["failed"] == 1 and result["status"] == "partial"
    assert lc.abandoned(tmp_path, T0 + pd.Timedelta(hours=2)).empty
    assert "failed 1" in lc.status_line(tmp_path)


def test_signal_values_unfilled_units_and_requires_observed_coin_and_volume(tmp_path):
    poll(tmp_path, T0, [])
    poll(tmp_path, T0 + pd.Timedelta(hours=1), [event()])
    idx = pd.date_range(T0 - pd.Timedelta(hours=24), periods=25, freq="h")
    panel = {"mid_close": pd.DataFrame({"BTC": 100., "ETH": 20.}, index=idx),
             "ntl": pd.DataFrame({"BTC": 1000., "ETH": 1000.}, index=idx)}
    sig = lc.signal(T0, panel, tmp_path)
    assert sig.to_dict() == {"BTC": pytest.approx(-700 / 24000)}
    panel["ntl"].loc[idx[1], "BTC"] = float("nan")
    assert lc.signal(T0, panel, tmp_path).empty


def test_recorder_rotates_wallets_by_oldest_success_with_a_finite_budget(tmp_path):
    users = ["0x" + f"{n:040x}" for n in range(43)]
    a = lc.record(tmp_path, users=users, fetch=lambda user: [], clock=lambda: T0)
    b = lc.record(tmp_path, users=users, fetch=lambda user: [], clock=lambda: T0 + pd.Timedelta(hours=1))
    assert a["polled"] == 40 and b["polled"] == 40
    polls = lc.load(tmp_path, "polls")
    assert len({r["user"] for p in polls for r in p["wallets"]}) == 43

def test_two_hourly_ticks_share_one_completed_poll(tmp_path):
    poll(tmp_path, T0, [])
    assert poll(tmp_path, T0 + pd.Timedelta(minutes=10), [])['status'] == 'already polled this hour'
    assert len(lc.load(tmp_path, 'polls')) == 1


def test_a_rate_limit_stops_the_poll_without_hammering_remaining_wallets(tmp_path):
    import requests
    response = requests.Response()
    response.status_code = 429
    def limited(user):
        raise requests.HTTPError('rate limited', response=response)
    users = ['0x' + f'{n:040x}' for n in range(10)]
    result = lc.record(tmp_path, users=users, fetch=limited, clock=lambda: T0)
    assert result['polled'] == 1 and result['failed'] == 1

@pytest.mark.parametrize("error", [lambda: __import__("requests").ConnectionError("venue unreachable"),
                                   lambda: __import__("requests").Timeout("read timed out"),
                                   lambda: TimeoutError("socket timeout")])
def test_an_unreachable_venue_stops_the_poll_instead_of_waiting_out_every_wallet(tmp_path, error):
    calls = []
    def down(user):
        calls.append(user)
        raise error()
    users = ['0x' + f'{n:040x}' for n in range(10)]
    result = lc.record(tmp_path, users=users, fetch=down, clock=lambda: T0)
    assert len(calls) == 1 and result['polled'] == 1 and result['failed'] == 1
    assert not lc.available(tmp_path, T0)


def test_first_run_with_no_discovered_wallets_is_unavailable_not_an_error(tmp_path):
    assert lc.health(tmp_path, T0) == ["TWAP lifecycle awaiting first native poll; twap_abort cannot decide."]
    assert lc.record(tmp_path, users=[], fetch=lambda user: pytest.fail("no wallet to poll"), clock=lambda: T0)["status"] == "no wallets"
    assert not lc.available(tmp_path, T0) and lc.abandoned(tmp_path, T0).empty


def test_desk_units_are_unvalued_so_the_desk_can_apply_its_decision_mids(tmp_path):
    poll(tmp_path, T0, [])
    poll(tmp_path, T0 + pd.Timedelta(hours=1), [event()])
    idx = pd.date_range(T0 - pd.Timedelta(hours=24), periods=25, freq="h")
    panel = {"mid_close": pd.DataFrame({"BTC": 100.}, index=idx), "ntl": pd.DataFrame({"BTC": 1000.}, index=idx)}
    assert lc.signal(T0, panel, tmp_path, value_at_mid=False).to_dict() == {"BTC": pytest.approx(-7 / 24000)}


def test_simultaneous_tick_cannot_write_the_same_events_twice(tmp_path):
    nested = []
    def fetch(user):
        nested.append(poll(tmp_path, T0, []))
        return []
    poll(tmp_path, T0, fetch=fetch)
    assert nested[0]['status'] == 'poll already running'
    assert len(lc.load(tmp_path, 'polls')) == 1

def test_health_reports_failed_and_stale_source_without_wallet_details(tmp_path):
    poll(tmp_path, T0, [])
    assert lc.health(tmp_path, T0) == []
    assert 'stale' in ' '.join(lc.health(tmp_path, T0 + pd.Timedelta(hours=3)))
    def fail(user):
        raise TimeoutError('secret-looking upstream payload')
    poll(tmp_path, T0 + pd.Timedelta(hours=1), fetch=fail)
    problems = ' '.join(lc.health(tmp_path, T0 + pd.Timedelta(hours=1)))
    assert 'failed 1' in problems and USER not in problems and 'upstream payload' not in problems


def test_a_response_before_midnight_is_unavailable_until_its_poll_batch_completes(tmp_path):
    midnight = pd.Timestamp("2026-11-12")
    poll(tmp_path, midnight - pd.Timedelta(hours=2), [])
    times = iter([midnight - pd.Timedelta(minutes=5), midnight - pd.Timedelta(minutes=2), midnight + pd.Timedelta(minutes=5)])
    lc.record(tmp_path, users=[USER], fetch=lambda user: [event(at=midnight - pd.Timedelta(minutes=3))], clock=lambda: next(times))
    # The earlier poll is still fresh, but cannot make this batch's events known.
    assert lc.available(tmp_path, midnight)
    assert lc.abandoned(tmp_path, midnight).empty
    assert lc.abandoned(tmp_path, midnight + pd.Timedelta(minutes=5))["BTC"] == -7.0
    stored = lc.load(tmp_path)[0]
    assert stored["seen"] == str(midnight - pd.Timedelta(minutes=2))
    assert stored["available_at"] == str(midnight + pd.Timedelta(minutes=5))


def test_legacy_events_without_a_poll_completion_time_cannot_enter_the_signal(tmp_path):
    poll(tmp_path, T0, [])
    poll(tmp_path, T0 + pd.Timedelta(hours=1), [event()])
    rows = lc.load(tmp_path)
    rows[0].pop("available_at", None)
    (tmp_path / "events.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    assert lc.abandoned(tmp_path, T0 + pd.Timedelta(hours=1)).empty

def test_unfinished_jsonl_tail_is_backed_up_and_only_tail_truncated(tmp_path):
    poll(tmp_path, T0, [])
    path = tmp_path / 'events.jsonl'
    prefix = b'{"key":"already_archived","status":"finished"}\n'
    damaged = prefix + b'{"key":"cut'
    path.write_bytes(damaged)
    assert 'corrupt' in ' '.join(lc.health(tmp_path, T0)).lower()
    result = poll(tmp_path, T0 + pd.Timedelta(hours=1), [])
    assert result['recovered'] == ['events']
    assert path.read_bytes() == prefix
    backups = list((tmp_path / 'quarantine').glob('events-*.jsonl'))
    assert len(backups) == 1 and backups[0].read_bytes() == damaged


def test_complete_malformed_jsonl_line_is_never_discarded(tmp_path):
    poll(tmp_path, T0, [])
    path = tmp_path / 'events.jsonl'
    damaged = b'not a JSON record\n'
    path.write_bytes(damaged)
    with pytest.raises(ValueError, match='corrupt'):
        poll(tmp_path, T0 + pd.Timedelta(hours=1), [])
    assert path.read_bytes() == damaged
    assert 'corrupt' in lc.status_line(tmp_path).lower()
    assert 'corrupt' in ' '.join(lc.health(tmp_path, T0)).lower()


def test_valid_last_line_without_newline_gets_separator_and_is_preserved(tmp_path):
    tmp_path.mkdir(exist_ok=True)
    (tmp_path / 'raw.jsonl').write_bytes(b'{"first":1}')
    lc.append(tmp_path, 'raw', [{'next':2}])
    assert lc.load(tmp_path, 'raw') == [{'first':1}, {'next':2}]


def test_registry_interruption_never_publishes_partial_start_clock(tmp_path, monkeypatch):
    def broken(*args, **kwargs):
        args[1].write('{')
        raise OSError('interrupted registry publication')
    monkeypatch.setattr(lc.json, 'dump', broken)
    with pytest.raises(OSError, match='interrupted'):
        poll(tmp_path, T0, [])
    assert not (tmp_path / 'registry.json').exists()


def test_corrupt_registry_blocks_recording_and_health_reports_it(tmp_path):
    poll(tmp_path, T0, [])
    (tmp_path / 'registry.json').write_text('{', encoding='utf-8')
    with pytest.raises(ValueError, match='corrupt'):
        poll(tmp_path, T0 + pd.Timedelta(hours=1), [])
    assert 'corrupt' in ' '.join(lc.health(tmp_path, T0)).lower()
