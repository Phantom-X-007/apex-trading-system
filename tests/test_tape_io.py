"""Offline parquet migration and reader compatibility; no live data writes."""
import gzip
import os
from datetime import datetime, timezone

import pandas as pd
import pytest

from apex import compact, tape_io
from apex.hl_recorder import FIELDS, read_tape

NOW = datetime(2026, 11, 12, 12, tzinfo=timezone.utc)


def source(root, kind="bbo", day="2026-11-06", hour="00", empty=False):
    path = root / kind / day / f"{hour}.csv.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    columns = FIELDS[kind]
    values = dict(time="1793923200000", coin="001", side="B", px="1.2345678901234567",
                  sz="-0.0", tid="18446744073709551615", buyer="NA", seller="0xabc",
                  bid="1.2345678901234567", ask="2.0", bid_sz="", ask_sz="1e-12",
                  level="0", n="1", mark="2", oracle="2", mid="2", funding="-0.0",
                  premium="", oi="3", day_ntl="4")
    text = ",".join(columns) + "\r\n"
    if not empty:
        text += (",".join(values[c] for c in columns) + "\r\n") * 1000
    path.write_bytes(gzip.compress(text.encode()))
    os.utime(path, (NOW.timestamp()-86400,) * 2)
    return path


@pytest.mark.parametrize("kind", FIELDS)
@pytest.mark.parametrize("empty", [False, True])
def test_round_trip_exact_tokens_dtypes_index(tmp_path, kind, empty):
    p = source(tmp_path / "csv", kind, empty=empty)
    q = tmp_path / "pq" / kind / p.parent.name / "00.parquet"
    q.parent.mkdir(parents=True)
    tape_io.write_parquet(p, q)
    for options in ({}, {"low_memory": False}, {"usecols": ["coin", "time"]},
                    {"dtype": {"coin": "string"}}, {"keep_default_na": False}):
        a, b = pd.read_csv(p, **options), tape_io.read_path(q, **options)
        pd.testing.assert_frame_equal(a, b, check_exact=True)
        assert tape_io.frame_digest(a) == tape_io.frame_digest(b)


def test_pandas_chunked_mixed_type_inference(tmp_path):
    p = tmp_path / "trades/2026-11-06/00.csv.gz"
    p.parent.mkdir(parents=True)
    header = ",".join(FIELDS["trades"]) + "\n"
    raw = header + "1,1,B,1.0000000000000002,1,1,001,NA\n" * 150000
    raw += "2,X,A,1.0000000000000004,1,text,002,\n"
    p.write_bytes(gzip.compress(raw.encode()))
    q = p.with_name("00.parquet")
    tape_io.write_parquet(p, q)
    p.rename(tmp_path / "original.gz")
    for options in ({}, {"low_memory": False}, {"usecols": ["coin", "tid"]}):
        expected = pd.read_csv(tmp_path / "original.gz", **options)
        pd.testing.assert_frame_equal(expected, tape_io.read_path(q, **options), check_exact=True)


def test_mixed_and_interrupted_publication_and_late_tail(tmp_path):
    p = source(tmp_path)
    before = tape_io.read_path(p)
    q = p.with_name("00.parquet")
    tape_io.write_parquet(p, q)
    # Both files during publication are one logical hour.
    assert tape_io.hour_paths(tmp_path, "bbo") == [p]
    pd.testing.assert_frame_equal(before, read_tape("bbo", tmp_path))
    p.rename(tmp_path / "original.gz")
    pd.testing.assert_frame_equal(before, read_tape("bbo", tmp_path))
    # The unchanged recorder recreates this hour with a new header and a replay.
    raw = gzip.decompress((tmp_path / "original.gz").read_bytes())
    p.write_bytes(gzip.compress(raw))
    expected = pd.concat([before, before], ignore_index=True)
    pd.testing.assert_frame_equal(expected, tape_io.read_path(p), check_exact=True)


def test_late_tail_is_not_lost(tmp_path):
    p = source(tmp_path)
    raw = gzip.decompress(p.read_bytes())
    q = p.with_name("00.parquet")
    tape_io.write_parquet(p, q)
    p.rename(tmp_path / "original.gz")
    tail = raw.splitlines(keepends=True)[0] + raw.splitlines(keepends=True)[1]
    p.write_bytes(gzip.compress(tail))
    expected = pd.read_csv(__import__('io').BytesIO(raw + tail.split(b'\r\n', 1)[1]))
    pd.testing.assert_frame_equal(expected, tape_io.read_path(p), check_exact=True)


def test_open_day_refused_and_backup_required(tmp_path):
    source(tmp_path, day="2026-11-12")
    source(tmp_path, day="2026-11-10")
    assert compact.run(tmp_path, fmt="parquet", now=NOW)["files"] == []
    with pytest.raises(ValueError, match="backup"):
        compact.run(tmp_path, fmt="parquet", apply=True, now=NOW)


def test_crash_keeps_original(tmp_path, monkeypatch):
    root = tmp_path / "tape"
    p = source(root)
    raw = p.read_bytes()
    def crash(*args):
        raise OSError("simulated crash before moving original")
    monkeypatch.setattr(compact.os, "rename", crash)
    # Use larger varied real-like rows to make parquet smaller than gzip.
    # Synthetic repeated gzip is too small; pad using valid empty gzip members.
    with p.open("ab") as f:
        f.write(gzip.compress(b"") * 3000)
    os.utime(p, (NOW.timestamp()-86400,) * 2)
    original = p.read_bytes()
    result = compact.run(root, fmt="parquet", apply=True, backup=tmp_path / "backup", now=NOW)
    assert result["files"][0]["status"] == "error"
    assert p.read_bytes() == original
    pd.testing.assert_frame_equal(pd.read_csv(p), tape_io.read_path(p), check_exact=True)


def test_apply_idempotent_preserves_original(tmp_path):
    root = tmp_path / "tape"
    p = source(root)
    with p.open("ab") as f:
        f.write(gzip.compress(b"") * 3000)
    os.utime(p, (NOW.timestamp()-86400,) * 2)
    original = p.read_bytes()
    before = read_tape("bbo", root)
    r = compact.run(root, fmt="parquet", apply=True, backup=tmp_path / "backup", now=NOW)
    assert r["files"][0]["status"] == "written"
    assert not p.exists()
    assert (tmp_path / "backup/parquet/bbo/2026-11-06/00.csv.gz").read_bytes() == original
    pd.testing.assert_frame_equal(before, read_tape("bbo", root), check_exact=True)
    assert compact.run(root, fmt="parquet", apply=True, backup=tmp_path / "backup", now=NOW)["files"] == []


def test_actual_readers_on_mixed_layout(tmp_path):
    from apex import tape_lab, hl_capacity, hl_maker, maker_exec, exec_meter, ops_audit, hl_xyz
    for kind in FIELDS:
        for hour in ("00", "01"):
            source(tmp_path, kind, hour=hour)
    stamp = pd.Timestamp("2026-11-06")
    def snapshot():
        result = {}
        for kind in FIELDS:
            result[kind] = tape_io.frame_digest(read_tape(kind, tmp_path))
            result[kind+"lab"] = tape_io.frame_digest(tape_lab._read(kind, stamp, tmp_path))
            paths = tape_io.hour_paths(tmp_path, kind)
            frames, skipped = hl_capacity._read(paths)
            result[kind+"capacity"] = ([tape_io.frame_digest(f) for f in frames], skipped)
            tape = maker_exec.Tape([1], tmp_path)
            result[kind+"maker"] = [tape_io.frame_digest(tape._load(p)) for p in paths]
        result["days"] = hl_maker.tape_days(tmp_path)
        result["hours"] = tape_lab.tape_hours(tmp_path)
        mids = exec_meter.Mids(tmp_path)._hour(stamp)
        result["mids"] = {k: [x.tolist() for x in v] for k, v in mids.items()}
        result["snapshot"] = tape_io.frame_digest(hl_xyz._snapshot(read_tape("book", tmp_path), stamp))
        audit = ops_audit.tape_audit(tmp_path, NOW)
        result["audit"] = {k: {a:b for a,b in v.items() if a not in ("latest_file", "validated_file", "latest_write_age_s")}
                           for k,v in audit.items()}
        return result
    before = snapshot()
    for kind in FIELDS:
        p = tape_io.hour_path(tmp_path, kind, "2026-11-06", 0)
        tape_io.write_parquet(p, p.with_name("00.parquet"))
        p.rename(tmp_path / (kind + ".original.gz"))
    assert before == snapshot()


def test_batch_failure_publishes_nothing(tmp_path, monkeypatch):
    root = tmp_path / "tape"
    p = source(root)
    q = source(root, hour="01")
    original = p.read_bytes()
    real = tape_io.write_parquet
    def fail_second(src, dest):
        if src.name.startswith("01"):
            raise ValueError("verification fault")
        return real(src, dest)
    monkeypatch.setattr(tape_io, "write_parquet", fail_second)
    result = compact.run(root, fmt="parquet", apply=True, backup=tmp_path / "backup", now=NOW)
    assert any(r["status"] == "error" for r in result["files"])
    assert p.read_bytes() == original and q.exists()
    assert not list(root.rglob("*.parquet"))


def test_source_mutation_during_preparation_refuses_publication(tmp_path, monkeypatch):
    root = tmp_path / "tape"
    p = source(root)
    real = tape_io.write_parquet
    def mutate(src, target):
        real(src, target)
        with src.open("ab") as f:
            f.write(gzip.compress(b""))
    monkeypatch.setattr(tape_io, "write_parquet", mutate)
    result = compact.run(root, fmt="parquet", apply=True, backup=tmp_path / "backup", now=NOW)
    assert result["files"][0]["status"] == "error"
    assert "changed" in result["files"][0]["error"]
    assert p.exists() and not p.with_name("00.parquet").exists()


def test_shared_writer_lock_refuses_publication(tmp_path):
    root = tmp_path / "tape"
    p = source(root)
    with p.open("ab") as f:
        f.write(gzip.compress(b"") * 3000)
    os.utime(p, (NOW.timestamp()-86400,) * 2)
    with compact.writer_lock(root, 0) as held:
        assert held
        r = compact.run(root, fmt="parquet", apply=True, backup=tmp_path / "backup", now=NOW, lock_wait=0)
    assert r["files"][0]["status"] == "error"
    assert p.exists() and not p.with_name("00.parquet").exists()


def test_execution_audit_cache_after_conversion_and_late_tail(tmp_path):
    import json
    from apex.live import execution_audit as ea
    from tests.test_execution_audit import fixture, T
    root = tmp_path / "tape"
    state = tmp_path / "exec/stack_max"
    state.mkdir(parents=True)
    stamp = pd.Timestamp("2026-11-06T01:00:00Z")
    row = dict(t=str(stamp + pd.Timedelta(milliseconds=500)), kind="perp", coin="BTC",
               side=1, ok=True, filled=1, avg_px=100.1, mid=100)
    (state / "testnet_fills.jsonl").write_text(json.dumps(row))
    for kind, frame in zip(("bbo", "book"), fixture()):
        frame["time"] += int(stamp.timestamp()*1000) - T
        frame["coin"] = "BTC"
        p = root / kind / "2026-11-06/01.csv.gz"
        p.parent.mkdir(parents=True)
        frame.to_csv(p, index=False)
    options = dict(exec_dir=tmp_path / "exec", tape=root)
    before = ea.run(**options)
    for kind in ("bbo", "book"):
        p = tape_io.hour_path(root, kind, "2026-11-06", 1)
        tape_io.write_parquet(p, p.with_name("01.parquet"))
        p.rename(tmp_path / (kind + ".original.gz"))
    after = ea.run(**options, previous=before)
    assert after["mainnet_replay"] == before["mainnet_replay"]
    assert after["cached_replays"] == 0
    assert ea.run(**options, previous=after)["cached_replays"] == 1
    # New CSV tail changes the existing cache signature without editing live code.
    p = root / "bbo/2026-11-06/01.csv.gz"
    p.write_bytes((tmp_path / "bbo.original.gz").read_bytes())
    assert ea.run(**options, previous=after)["cached_replays"] == 0


def test_hour_signature_distinguishes_absent_parquet_and_tail(tmp_path):
    args = (tmp_path, "bbo", "2026-11-06", 0)
    assert tape_io.hour_signature(*args) is None
    p = source(tmp_path)
    tape_io.write_parquet(p, p.with_name("00.parquet"))
    both = tape_io.hour_signature(*args)
    p.rename(tmp_path / "original.gz")
    base = tape_io.hour_signature(*args)
    assert base is not None and base != both
    p.write_bytes((tmp_path / "original.gz").read_bytes())
    assert tape_io.hour_signature(*args) != base


def test_execution_audit_invalidates_missing_cache_when_parquet_arrives(tmp_path):
    import json
    from apex.live import execution_audit as ea
    from tests.test_execution_audit import fixture, T
    root = tmp_path / "tape"
    state = tmp_path / "exec/stack_max"
    state.mkdir(parents=True)
    stamp = pd.Timestamp("2026-11-06T01:00:00Z")
    row = dict(t=str(stamp + pd.Timedelta(milliseconds=500)), kind="perp", coin="BTC",
               side=1, ok=True, filled=1, avg_px=100.1, mid=100)
    (state / "testnet_fills.jsonl").write_text(json.dumps(row))
    options = dict(exec_dir=tmp_path / "exec", tape=root)
    missing = ea.run(**options)
    for kind, frame in zip(("bbo", "book"), fixture()):
        frame["time"] += int(stamp.timestamp()*1000) - T
        frame["coin"] = "BTC"
        p = root / kind / "2026-11-06/01.csv.gz"
        p.parent.mkdir(parents=True)
        frame.to_csv(p, index=False)
        tape_io.write_parquet(p, p.with_name("01.parquet"))
        p.rename(tmp_path / (kind + ".original.gz"))
    fresh = ea.run(**options)
    assert fresh["mainnet_replay"]["notional_share"] == 1
    cached = ea.run(**options, previous=missing)
    assert cached["mainnet_replay"] == fresh["mainnet_replay"]


def convert_fixture(root):
    for kind in FIELDS:
        for p in tape_io.hour_paths(root, kind):
            tape_io.write_parquet(p, p.with_name(p.name[:2] + ".parquet"))
            p.rename(p.with_name(p.name + ".original"))


def test_refill_results_identical(tmp_path):
    from apex import hl_refill
    from tests.test_hl_refill import test_depth_counts_only_the_band_around_the_mid, test_replayed_trades_count_once
    test_depth_counts_only_the_band_around_the_mid(tmp_path)
    test_replayed_trades_count_once(tmp_path)
    before = [tape_io.frame_digest(hl_refill.depth_series(tmp_path, "X")),
              tape_io.frame_digest(hl_refill.flow_series(tmp_path, "X"))]
    convert_fixture(tmp_path)
    after = [tape_io.frame_digest(hl_refill.depth_series(tmp_path, "X")),
             tape_io.frame_digest(hl_refill.flow_series(tmp_path, "X"))]
    assert before == after


def test_untaped_targets_identical(tmp_path):
    from tests.test_hl_status_targets import _rig, NOW as status_now
    from apex.hl_status import untaped_targets
    shadow, tape = _rig(tmp_path, ["BTC", "HYPE", "@107"])
    before = untaped_targets(shadow, tape, status_now)
    convert_fixture(tape)
    assert before == untaped_targets(shadow, tape, status_now) == ["APT"]


def test_fade_cost_reader_and_report_identical(tmp_path, monkeypatch, capsys):
    from tests.test_xyz_shadow import fade_world, SUN, AFTER, write_book
    from apex.fund import xyz_shadow
    from apex import hl_xyz
    tape = tmp_path / "tape"
    write_book(tape, SUN + 20 * hl_xyz.HOUR, 99, 101)
    write_book(tape, SUN + 28 * hl_xyz.HOUR, 99.5, 100.5)
    before_state, after_state = tmp_path / "before", tmp_path / "after"
    before_state.mkdir()
    after_state.mkdir()
    before = xyz_shadow.record_fade_costs(fade_world(), AFTER, before_state, tape)
    monkeypatch.setattr(hl_xyz, "load", fade_world)
    hl_xyz.report_costs(str(SUN.date()), tape)
    text_before = capsys.readouterr().out
    convert_fixture(tape)
    after = xyz_shadow.record_fade_costs(fade_world(), AFTER, after_state, tape)
    hl_xyz.report_costs(str(SUN.date()), tape)
    assert before == after
    assert text_before == capsys.readouterr().out


def test_orb_quote_and_bar_readers_identical(tmp_path):
    from apex import xyz_orb
    day = pd.Timestamp("2026-11-06")
    session = xyz_orb.session_times(day)
    times = pd.date_range(session["open"], session["flat_by"], freq="min", inclusive="left")
    frame = pd.DataFrame({"time": times.astype("int64") // 1000000, "coin": "xyz:X",
                          "side": "B", "px": 100., "sz": 1., "tid": range(len(times))})
    for h, group in frame.groupby(times.floor("h")):
        p = tmp_path / "trades" / h.strftime("%Y-%m-%d") / f"{h:%H}.csv.gz"
        p.parent.mkdir(parents=True, exist_ok=True)
        group.to_csv(p, index=False)
    quotes = frame[["time", "coin"]].assign(bid=99., ask=101., bid_sz=1., ask_sz=2.)
    h = session["open"]
    p = tmp_path / "bbo" / h.strftime("%Y-%m-%d") / f"{h:%H}.csv.gz"
    p.parent.mkdir(parents=True, exist_ok=True)
    quotes.to_csv(p, index=False)
    before_quote = xyz_orb.quote_spread(tmp_path, day, ["xyz:X"])
    before_bars = xyz_orb.bars_from_tape(tmp_path, day, ["xyz:X"])
    assert before_quote is not None and before_bars
    convert_fixture(tmp_path)
    pd.testing.assert_series_equal(before_quote, xyz_orb.quote_spread(tmp_path, day, ["xyz:X"]), check_exact=True)
    after_bars = xyz_orb.bars_from_tape(tmp_path, day, ["xyz:X"])
    assert {k:tape_io.frame_digest(v) for k,v in before_bars.items()} == {
        k:tape_io.frame_digest(v) for k,v in after_bars.items()}
