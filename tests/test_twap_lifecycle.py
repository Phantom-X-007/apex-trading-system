"""TWAP lifecycle: no history or late observation may become an earlier signal."""
import gzip
import json
import shutil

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


def reference_abandoned(events, polls, start, at):
    """The pre-compaction rule verbatim, over a plain list of every archived event."""
    at = lc.utc(at)
    polls = [p for p in polls if lc.utc(p["completed"]) <= at]
    if not polls or not polls[-1]["wallets"] or polls[-1]["failed"] or at - lc.utc(polls[-1]["completed"]) > pd.Timedelta(hours=lc.MAX_AGE_H):
        return pd.Series(dtype=float)
    amounts = {}
    for r in events:
        if r["status"] in lc.TERMINAL and start <= lc.utc(r["event"]) <= at and lc.utc(r["event"]) > at - pd.Timedelta(hours=24) and lc.utc(r["seen"]) <= at and r.get("available_at") is not None and lc.utc(r["available_at"]) <= at:
            coin = r["coin"]
            if not coin.startswith("@") and ":" not in coin:
                amounts[coin] = amounts.get(coin, 0.) - r["side"] * (r["size"] - r["executed"])
    return pd.Series({c: x for c, x in amounts.items() if x != 0}, dtype=float)


def busy_history(tmp_path, hours=30):
    """Many wallets and coins, aborts with fractional sizes, repeats, and events arriving late."""
    users = ["0x" + f"{n:040x}" for n in range(1, 8)]
    coins = ["BTC", "ETH", "SOL", "xyz:AMD", "DOGE"]
    history = {u: [] for u in users}
    for h in range(hours):
        now = T0 + pd.Timedelta(hours=h, minutes=7)
        for i, u in enumerate(users):
            if (h + i) % 3 == 0:
                at = now - pd.Timedelta(minutes=5 + 50 * (i % 2) + 60 * (h % 4 == 1))
                history[u] = history[u] + [event(status=["terminated", "stopped", "error", "finished"][(h + i) % 4], at=at,
                                                 coin=coins[(h * i) % 5], side="AB"[(h + i) % 2], sz=f"{1 + h * 0.37 + i / 7:.6f}",
                                                 executedSz=f"{(h % 3) * 0.11:.6f}", user=u) | {"twapId": h * 10 + i}]
        lc.record(tmp_path, users=users, fetch=lambda u: list(history[u]), clock=lambda: now)
    return users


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


def flat_copy(src, dst, events=None):
    """A pre-compaction flat archive holding the same records as segment store `src`."""
    dst.mkdir()
    for name in ("registry.json", "polls.jsonl"):
        shutil.copyfile(src / name, dst / name)
    rows = lc.load(src) if events is None else events
    (dst / "events.jsonl").write_bytes("".join(json.dumps(r, allow_nan=False) + "\n" for r in rows).encode())
    raw = [json.dumps(r, allow_nan=False) + "\n" for r in lc.expand_raw(src)]
    (dst / "raw.jsonl").write_bytes("".join(raw).encode())
    return rows, raw


def test_legacy_events_without_a_poll_completion_time_cannot_enter_the_signal(tmp_path):
    poll(tmp_path / "a", T0, [])
    poll(tmp_path / "a", T0 + pd.Timedelta(hours=1), [event()])
    rows = lc.load(tmp_path / "a")
    rows[0].pop("available_at", None)
    flat_copy(tmp_path / "a", tmp_path / "b", rows)
    assert lc.migrate_legacy(tmp_path / "b")["status"] == "migrated"
    assert lc.abandoned(tmp_path / "b", T0 + pd.Timedelta(hours=1)).empty
    assert lc.abandoned(tmp_path / "a", T0 + pd.Timedelta(hours=1))["BTC"] == -7.0


def test_unfinished_jsonl_tail_is_backed_up_and_only_tail_truncated(tmp_path):
    poll(tmp_path, T0, [])
    path = tmp_path / 'polls.jsonl'
    prefix = path.read_bytes()
    damaged = prefix + b'{"started":"cut'
    path.write_bytes(damaged)
    assert 'corrupt' in ' '.join(lc.health(tmp_path, T0)).lower()
    result = poll(tmp_path, T0 + pd.Timedelta(hours=1), [])
    assert result['recovered'] == ['polls']
    assert path.read_bytes().startswith(prefix) and len(lc.load(tmp_path, 'polls')) == 2
    backups = list((tmp_path / 'quarantine').glob('polls-*.jsonl'))
    assert len(backups) == 1 and backups[0].read_bytes() == damaged


def test_complete_malformed_jsonl_line_is_never_discarded(tmp_path):
    poll(tmp_path, T0, [])
    path = tmp_path / 'polls.jsonl'
    damaged = b'not a JSON record\n'
    path.write_bytes(damaged)
    with pytest.raises(ValueError, match='corrupt'):
        poll(tmp_path, T0 + pd.Timedelta(hours=1), [])
    assert path.read_bytes() == damaged
    assert 'corrupt' in lc.status_line(tmp_path).lower()
    assert 'corrupt' in ' '.join(lc.health(tmp_path, T0)).lower()


def test_a_damaged_segment_blocks_collection_and_signals_and_is_kept(tmp_path):
    poll(tmp_path, T0, [])
    poll(tmp_path, T0 + pd.Timedelta(hours=1), [event()])
    segment = next((tmp_path / 'events').glob('*.jsonl.gz'))
    (tmp_path / 'index.sqlite').unlink()         # force readers and the writer to read the segment itself
    damaged = segment.read_bytes()[:-9]
    segment.write_bytes(damaged)
    assert 'corrupt' in ' '.join(lc.health(tmp_path, T0 + pd.Timedelta(hours=1))).lower()
    assert not lc.available(tmp_path, T0 + pd.Timedelta(hours=1))
    with pytest.raises(ValueError, match='corrupt'):
        poll(tmp_path, T0 + pd.Timedelta(hours=2), [])
    assert segment.read_bytes() == damaged


def test_valid_last_line_without_newline_gets_separator_and_is_preserved(tmp_path):
    tmp_path.mkdir(exist_ok=True)
    (tmp_path / 'polls.jsonl').write_bytes(b'{"first":1}')
    lc.append(tmp_path, 'polls', [{'next':2}])
    assert lc.load(tmp_path, 'polls') == [{'first':1}, {'next':2}]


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


# ---------------------------------------------------------------- compact storage

def test_indexed_signal_equals_the_rule_over_every_archived_event(tmp_path):
    busy_history(tmp_path)
    events, polls, start = lc.load(tmp_path), lc.load(tmp_path, "polls"), lc._registry_start(tmp_path)
    nonzero = 0
    for k in range(0, 34 * 12):
        at = T0 + pd.Timedelta(minutes=5 * k)
        new, ref = lc.abandoned(tmp_path, at), reference_abandoned(events, polls, start, at)
        assert list(new.index) == list(ref.index) and new.to_numpy().tobytes() == ref.to_numpy().tobytes()
        nonzero += len(ref) > 0
    assert nonzero > 100


def test_migration_reproduces_the_flat_archive_and_the_signal_exactly(tmp_path):
    busy_history(tmp_path / "seg")
    rows, raw = flat_copy(tmp_path / "seg", tmp_path / "flat")
    before = {name: (tmp_path / "flat" / name).read_bytes() for name in ("raw.jsonl", "events.jsonl")}
    assert "corrupt" in " ".join(lc.health(tmp_path / "flat", T0)).lower()      # unmigrated: blocked, not misread
    assert not lc.available(tmp_path / "flat", T0 + pd.Timedelta(hours=5))
    out = lc.migrate_legacy(tmp_path / "flat")
    assert out["status"] == "migrated" and out["raw"]["identical_stubs"] > 0
    kept = tmp_path / "flat_before_compact"
    assert {p.name: p.read_bytes() for p in kept.iterdir()} == before        # originals moved, byte for byte
    assert not (tmp_path / "flat" / "raw.jsonl").exists()
    assert "".join(json.dumps(r) + "\n" for r in lc.expand_raw(tmp_path / "flat")) == "".join(raw)
    assert lc.load(tmp_path / "flat") == rows
    for k in range(0, 34 * 4):
        at = T0 + pd.Timedelta(minutes=15 * k)
        a, b = lc.abandoned(tmp_path / "flat", at), lc.abandoned(tmp_path / "seg", at)
        assert list(a.index) == list(b.index) and a.to_numpy().tobytes() == b.to_numpy().tobytes()
    # and the recorder carries on from the migrated store without re-adding history
    users = ["0x" + f"{n:040x}" for n in range(1, 8)]
    assert lc.record(tmp_path / "flat", users=users, fetch=lambda u: [], clock=lambda: T0 + pd.Timedelta(hours=40))["new"] == 0
    assert lc.migrate_legacy(tmp_path / "flat")["status"] == "nothing to migrate"


def test_migration_keeps_early_windows_line_ends_recoverable_byte_for_byte(tmp_path):
    poll(tmp_path / "a", T0, [])
    poll(tmp_path / "a", T0 + pd.Timedelta(hours=1), [event()])
    poll(tmp_path / "a", T0 + pd.Timedelta(hours=2), [event()])
    flat_copy(tmp_path / "a", tmp_path / "b")
    for name in ("raw.jsonl", "events.jsonl"):
        p = tmp_path / "b" / name
        lines = p.read_bytes().splitlines(keepends=True)
        p.write_bytes(lines[0].replace(b"\n", b"\r\n") + b"".join(lines[1:]))
    raw_before, events_before = (tmp_path / "b" / "raw.jsonl").read_bytes(), (tmp_path / "b" / "events.jsonl").read_bytes()
    out = lc.migrate_legacy(tmp_path / "b")
    stored = lc.load(tmp_path / "b", "raw")
    assert [s.get("crlf", False) for s in stored] == [True, False, False] and out["raw"]["identical_stubs"] == 1
    rebuilt = b"".join(json.dumps(r).encode() + (b"\r\n" if s.get("crlf") else b"\n") for r, s in zip(lc.expand_raw(tmp_path / "b"), stored))
    assert rebuilt == raw_before
    assert gzip.decompress(next((tmp_path / "b" / "events").glob("*")).read_bytes()) == events_before
    assert lc.abandoned(tmp_path / "b", T0 + pd.Timedelta(hours=2)).equals(lc.abandoned(tmp_path / "a", T0 + pd.Timedelta(hours=2)))


def test_unchanged_response_is_stored_once_and_every_response_stays_recoverable(tmp_path):
    first, second = [event()], [event(), event(status="finished", at=T0 + pd.Timedelta(minutes=40))]
    for h, rows in enumerate([first, first, second, second, first]):
        poll(tmp_path, T0 + pd.Timedelta(hours=h + 1), rows)
    stored = lc.load(tmp_path, "raw")
    assert ["response" in r for r in stored] == [True, False, True, False, True]
    assert stored[1]["same_as"] == lc.load(tmp_path, "polls")[0]["raw"]
    assert [r["response"] for r in lc.expand_raw(tmp_path)] == [first, first, second, second, first]
    assert [r["seen"] for r in lc.expand_raw(tmp_path)] == [str(T0 + pd.Timedelta(hours=h + 1)) for h in range(5)]
    assert len(lc.load(tmp_path)) == 2           # the abort and the later finish, each once


def test_a_crash_while_publishing_leaves_no_partial_segment(tmp_path, monkeypatch):
    poll(tmp_path, T0, [])
    real = lc.os.rename
    def crash(src, dst):
        if "events" in str(dst):
            raise OSError("power lost")
        return real(src, dst)
    monkeypatch.setattr(lc.os, "rename", crash)
    monkeypatch.setattr(lc.os, "link", crash)
    with pytest.raises(OSError, match="power lost"):
        poll(tmp_path, T0 + pd.Timedelta(hours=1), [event()])
    monkeypatch.undo()
    assert not list((tmp_path / "events").glob("*")) if (tmp_path / "events").exists() else True
    assert lc.health(tmp_path, T0 + pd.Timedelta(hours=1)) == []
    assert len(lc.load(tmp_path, "polls")) == 1 and len(lc.load(tmp_path, "raw")) == 2
    poll(tmp_path, T0 + pd.Timedelta(hours=1, minutes=5), [event()])
    assert len(lc.load(tmp_path)) == 1
    assert lc.abandoned(tmp_path, T0 + pd.Timedelta(hours=2))["BTC"] == -7.0


def test_a_crash_before_indexing_is_read_from_the_segment_and_indexed_once(tmp_path, monkeypatch):
    poll(tmp_path, T0, [])
    real = lc._index_segment
    def crash(db, state, kind, name, rows, start):
        if kind == "events":
            raise OSError("power lost")
        return real(db, state, kind, name, rows, start)
    monkeypatch.setattr(lc, "_index_segment", crash)
    with pytest.raises(OSError):
        poll(tmp_path, T0 + pd.Timedelta(hours=1), [event()])
    monkeypatch.undo()
    # the events are archived but unindexed, and no poll record exists: the earlier poll is still fresh
    assert lc.abandoned(tmp_path, T0 + pd.Timedelta(hours=1, minutes=30))["BTC"] == -7.0
    assert "1 events archived" in lc._status_line(tmp_path)
    poll(tmp_path, T0 + pd.Timedelta(hours=1, minutes=40), [event()])
    assert len(lc.load(tmp_path)) == 1
    assert lc.abandoned(tmp_path, T0 + pd.Timedelta(hours=2))["BTC"] == -7.0
    assert "1 events archived" in lc._status_line(tmp_path)


def test_a_poll_landing_while_a_reader_reads_is_neither_lost_nor_counted_twice(tmp_path, monkeypatch):
    other = "0x" + "2" * 40
    poll(tmp_path, T0, [])
    poll(tmp_path, T0 + pd.Timedelta(hours=1), [event()])
    real, calls = lc._segments, []
    def racing(state, kind):
        calls.append(kind)
        if len(calls) == 3:          # the signal read has its index snapshot and is listing the disk
            lc.record(tmp_path, users=[USER, other], fetch=lambda u: [event(user=u)], clock=lambda: T0 + pd.Timedelta(hours=2))
        return real(state, kind)
    monkeypatch.setattr(lc, "_segments", racing)
    at = T0 + pd.Timedelta(hours=2, minutes=10)
    raced = lc.abandoned(tmp_path, at)
    monkeypatch.undo()
    assert len(calls) > 3 and raced["BTC"] == -14.0
    assert lc.abandoned(tmp_path, at).equals(raced)


def test_a_deleted_index_is_rebuilt_from_the_segments(tmp_path):
    busy_history(tmp_path, hours=10)
    at = T0 + pd.Timedelta(hours=9, minutes=30)
    before = lc.abandoned(tmp_path, at)
    (tmp_path / "index.sqlite").unlink()
    assert lc.abandoned(tmp_path, at).equals(before)
    users = ["0x" + f"{n:040x}" for n in range(1, 8)]
    assert lc.record(tmp_path, users=users, fetch=lambda u: [], clock=lambda: T0 + pd.Timedelta(hours=11))["new"] == 0
    assert lc.abandoned(tmp_path, at).equals(before) and (tmp_path / "index.sqlite").exists()


def test_migration_respects_the_poll_lock_and_never_overwrites_kept_originals(tmp_path):
    poll(tmp_path / "a", T0, [event()])
    flat_copy(tmp_path / "a", tmp_path / "b")
    before = (tmp_path / "b" / "raw.jsonl").read_bytes()
    with lc.poll_lock(tmp_path / "b") as held:
        assert held
        assert lc.migrate_legacy(tmp_path / "b") == {"status": "poll already running"}
    assert (tmp_path / "b" / "raw.jsonl").read_bytes() == before and not (tmp_path / "b" / "raw").exists()
    (tmp_path / "b_before_compact").mkdir()
    (tmp_path / "b_before_compact" / "raw.jsonl").write_bytes(b"earlier")
    with pytest.raises(ValueError, match="refusing to overwrite"):
        lc.migrate_legacy(tmp_path / "b")
    assert (tmp_path / "b_before_compact" / "raw.jsonl").read_bytes() == b"earlier"
    assert (tmp_path / "b" / "raw.jsonl").read_bytes() == before and not (tmp_path / "b" / "raw").exists()


def test_a_failed_migration_check_leaves_the_flat_store_in_use_and_can_be_retried(tmp_path, monkeypatch):
    poll(tmp_path / "a", T0, [])
    poll(tmp_path / "a", T0 + pd.Timedelta(hours=1), [event()])
    flat_copy(tmp_path / "a", tmp_path / "b")
    before = {n: (tmp_path / "b" / n).read_bytes() for n in ("raw.jsonl", "events.jsonl")}
    real = lc.expand_raw
    def flipped(state):              # a fault while reading back what was just written
        for r in real(state):
            yield dict(r, seen="1999-01-01")
    monkeypatch.setattr(lc, "expand_raw", flipped)
    with pytest.raises(ValueError, match="does not reproduce"):
        lc.migrate_legacy(tmp_path / "b")
    monkeypatch.undo()
    assert {n: (tmp_path / "b" / n).read_bytes() for n in before} == before
    assert not any((tmp_path / "b" / n).exists() for n in ("raw", "events", "index.sqlite"))
    assert not (tmp_path / "b_before_compact").exists()
    assert lc.migrate_legacy(tmp_path / "b")["status"] == "migrated"
    assert len(list((tmp_path / "b").glob("compact_staging-failed-*"))) == 1 and not (tmp_path / "b" / "compact_staging").exists()
    assert lc.abandoned(tmp_path / "b", T0 + pd.Timedelta(hours=1)).equals(lc.abandoned(tmp_path / "a", T0 + pd.Timedelta(hours=1)))


def test_memoised_journal_sees_appended_data(tmp_path):
    poll(tmp_path, T0, [])
    assert len(lc.load(tmp_path, "polls")) == 1
    poll(tmp_path, T0 + pd.Timedelta(hours=1), [event()])
    assert len(lc.load(tmp_path, "polls")) == 2                   # the writer's append is seen
    assert lc.abandoned(tmp_path, T0 + pd.Timedelta(hours=1))["BTC"] == -7.0
    lc.append(tmp_path, "polls", [{"started": "x"}])
    assert lc.load(tmp_path, "polls")[-1] == {"started": "x"}
    lc.load(tmp_path, "polls")[0]["started"] = "mutated"         # callers get copies
    assert lc.load(tmp_path, "polls")[0]["started"] == str(T0)


def test_segments_are_gzip_and_written_whole(tmp_path):
    poll(tmp_path, T0 + pd.Timedelta(hours=1), [event()])
    for kind in ("raw", "events"):
        (segment,) = (tmp_path / kind).glob("*")
        assert segment.name.endswith(".jsonl.gz") and gzip.decompress(segment.read_bytes()).endswith(b"\n")
