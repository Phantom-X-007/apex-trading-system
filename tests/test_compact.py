"""Offline tape compaction checks; every input/output lives under tmp_path."""
import gzip
import lzma
import os
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from apex import compact


NOW = datetime(2026, 11, 12, 12, tzinfo=timezone.utc)
PAYLOAD = b"time,coin,bid,bid_sz,ask,ask_sz\r\n" + b"1794355200000,BTC,100,1,101,2\r\n" * 300


def tape_file(root, day="2026-11-10", hour="00", payload=PAYLOAD):
    path = root / "bbo" / day / f"{hour}.csv.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    # Preserve the recorder's concatenated-member format, including split lines.
    path.write_bytes(b"".join(gzip.compress(payload[i:i + 100], mtime=0)
                             for i in range(0, len(payload), 100)))
    os.utime(path, (NOW.timestamp() - 7200,) * 2)
    return path


def test_default_is_read_only_and_only_closed_settled_hours_are_planned(tmp_path):
    root = tmp_path / "tape"
    old = tape_file(root)
    active = tape_file(root, "2026-11-12")
    future = tape_file(root, "2026-11-13")
    recent = tape_file(root, "2026-11-09")
    os.utime(recent, (NOW.timestamp(),) * 2)
    before = {p: p.read_bytes() for p in (old, active, future, recent)}
    report = compact.run(root, now=NOW)
    assert [x["status"] for x in report["files"]] == ["planned"]
    assert report["files"][0]["path"] == "bbo/2026-11-10/00.csv.gz"
    assert report["reclaimed_bytes"] == 0
    assert all(p.read_bytes() == data for p, data in before.items())


def test_recompression_is_lossless_reader_compatible_and_idempotent(tmp_path):
    from apex import hl_recorder, tape_lab

    root = tmp_path / "tape"
    source = tape_file(root)
    original = source.read_bytes()
    before = hl_recorder.read_tape("bbo", root)
    lab_before = tape_lab._read("bbo", pd.Timestamp("2026-11-10"), root)
    report = compact.run(root, apply=True, now=NOW)
    output = source
    assert report["files"][0]["status"] == "written"
    assert gzip.decompress(output.read_bytes()) == PAYLOAD
    assert output.stat().st_size < len(original)
    assert report["reclaimed_bytes"] == len(original) - output.stat().st_size
    assert report["potential_saving_bytes"] > 0
    pd.testing.assert_frame_equal(before, hl_recorder.read_tape("bbo", root))
    pd.testing.assert_frame_equal(lab_before, tape_lab._read("bbo", pd.Timestamp("2026-11-10"), root))
    os.utime(output, (NOW.timestamp() - 7200,) * 2)   # the rewrite carries the real clock; settle it before the fixed NOW again
    stamp = output.stat().st_mtime_ns
    assert compact.run(root, apply=True, now=NOW)["files"][0]["status"] == "unchanged"
    assert output.stat().st_mtime_ns == stamp


@pytest.mark.parametrize("damage", ["truncate", "crc"])
def test_corrupt_sources_never_publish(tmp_path, damage):
    root = tmp_path / "tape"
    source = tape_file(root)
    data = bytearray(source.read_bytes())
    if damage == "truncate":
        data = data[:-5]
    else:
        data[-8] ^= 1
    source.write_bytes(data)
    os.utime(source, (NOW.timestamp() - 7200,) * 2)
    report = compact.run(root, apply=True, now=NOW)
    assert report["files"][0]["status"] == "error"
    assert source.read_bytes() == data


def test_existing_lock_blocks_apply_without_touching_tape(tmp_path):
    source = tape_file(tmp_path)
    original = source.read_bytes()
    lock = tmp_path / ".compact.lock"
    lock.write_text("another compactor")
    with pytest.raises(FileExistsError):
        compact.run(tmp_path, apply=True, now=NOW)
    assert source.read_bytes() == original
    assert lock.read_text() == "another compactor"


def test_interrupted_publication_leaves_original_and_retry_works(tmp_path, monkeypatch):
    root = tmp_path / "tape"
    source = tape_file(root)
    original = source.read_bytes()
    real_replace = compact.os.replace

    def fail(*args, **kwargs):
        raise OSError("simulated publication failure")

    monkeypatch.setattr(compact.os, "replace", fail)
    assert compact.run(root, apply=True, now=NOW)["files"][0]["status"] == "error"
    assert source.read_bytes() == original
    assert not list(root.rglob("*.tmp"))
    monkeypatch.setattr(compact.os, "replace", real_replace)
    assert compact.run(root, apply=True, now=NOW)["files"][0]["status"] == "written"


def test_source_append_during_copy_is_rejected(tmp_path, monkeypatch):
    root = tmp_path / "tape"
    source = tape_file(root)
    original = compact._compress

    def append_during_copy(src, temporary):
        result = original(src, temporary)
        with src.open("ab") as stream:
            stream.write(gzip.compress(b"late data\n"))
        return result

    monkeypatch.setattr(compact, "_compress", append_during_copy)
    report = compact.run(root, apply=True, now=NOW)
    assert report["files"][0]["status"] == "error"
    assert gzip.decompress(source.read_bytes()).endswith(b"late data\n")
    assert not list(root.rglob("*.tmp"))


def test_bad_temporary_validation_keeps_original(tmp_path, monkeypatch):
    source = tape_file(tmp_path)
    before = source.read_bytes()
    original = compact._compress

    def damage(src, temporary):
        result = original(src, temporary)
        temporary.write_bytes(gzip.compress(b"wrong content"))
        return result

    monkeypatch.setattr(compact, "_compress", damage)
    assert compact.run(tmp_path, apply=True, now=NOW)["files"][0]["status"] == "error"
    assert source.read_bytes() == before


def test_unknown_names_and_recent_day_boundary_are_ignored(tmp_path):
    root = tmp_path / "tape"
    tape_file(root, "2026-11-11")
    tape_file(root, "2026-11-10", "24")
    tape_file(root, "not-a-day")
    report = compact.run(root, now=datetime(2026, 11, 12, 0, 20, tzinfo=timezone.utc))
    assert report["files"] == []


def test_naive_clock_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="timezone"):
        compact.run(tmp_path, now=datetime(2026, 11, 12))


def test_dry_run_measures_savings_without_writing_beside_the_data(tmp_path):
    root = tmp_path / "tape"
    source = tape_file(root)
    original = source.read_bytes()
    report = compact.run(root, now=NOW)
    row = report["files"][0]
    assert row["status"] == "planned" and row["after_bytes"] < row["before_bytes"]
    assert report["potential_saving_bytes"] == row["before_bytes"] - row["after_bytes"]
    assert source.read_bytes() == original
    assert sorted(p.name for p in root.rglob("*") if p.is_file()) == ["00.csv.gz"]


def test_min_age_and_min_saving_leave_files_alone(tmp_path):
    root = tmp_path / "tape"
    tape_file(root, "2026-11-10")          # closed 1.5 days before NOW
    old = tape_file(root, "2026-11-09")    # closed 2.5 days before NOW
    report = compact.run(root, now=NOW, min_age_days=2)
    assert [r["path"] for r in report["files"]] == ["bbo/2026-11-09/00.csv.gz"]
    before = old.read_bytes()
    report = compact.run(root, apply=True, now=NOW, min_age_days=2, min_saving=0.99)
    assert report["files"][0]["status"] == "unchanged" and old.read_bytes() == before


def test_apply_keeps_the_original_in_the_backup_and_the_live_file_reads_the_same(tmp_path):
    from apex import hl_recorder

    root, backup = tmp_path / "tape", tmp_path / "_before_compact" / "tape"
    source = tape_file(root)
    original = source.read_bytes()
    before = hl_recorder.read_tape("bbo", root)
    report = compact.run(root, apply=True, now=NOW, backup=backup)
    kept = backup / "bbo" / "2026-11-10" / "00.csv.gz"
    assert report["files"][0]["status"] == "written" and report["files"][0]["backup"] == str(kept)
    assert kept.read_bytes() == original
    assert report["freeable_bytes"] == len(original)
    assert gzip.decompress(source.read_bytes()) == PAYLOAD
    pd.testing.assert_frame_equal(before, hl_recorder.read_tape("bbo", root))
    os.utime(source, (NOW.timestamp() - 7200,) * 2)   # as above: the test's NOW is fixed, the rewrite's mtime is not
    assert compact.run(root, apply=True, now=NOW, backup=backup)["files"][0]["status"] == "unchanged"
    with pytest.raises(ValueError, match="outside root"):
        compact.run(root, apply=True, now=NOW, backup=root / "keep")


def test_an_unlocked_old_recorder_append_just_before_replacement_is_carried_over(tmp_path, monkeypatch):
    """A recorder running code from before the shared lock can append between the last check and the replacement."""
    root, backup = tmp_path / "tape", tmp_path / "keep"
    source = tape_file(root)
    late = gzip.compress(b"1794355299999,ETH,1,1,2,2\r\n")
    real = compact.os.replace

    def append_then_replace(src, dst):
        if Path(dst) == source:
            with open(source, "ab") as f:
                f.write(late)
        return real(src, dst)

    monkeypatch.setattr(compact.os, "replace", append_then_replace)
    row = compact.run(root, apply=True, now=NOW, backup=backup)["files"][0]
    assert row["status"] == "written" and row["late_append_bytes"] == len(late)
    want = PAYLOAD + b"1794355299999,ETH,1,1,2,2\r\n"
    assert gzip.decompress(source.read_bytes()) == want
    assert gzip.decompress((backup / "bbo" / "2026-11-10" / "00.csv.gz").read_bytes()) == want


def test_a_torn_late_append_is_reported_and_the_original_never_removed(tmp_path, monkeypatch):
    root = tmp_path / "tape"
    source = tape_file(root)
    real = compact.os.replace

    def torn_then_replace(src, dst):
        if Path(dst) == source:
            with open(source, "ab") as f:
                f.write(gzip.compress(b"half")[:-6])
        return real(src, dst)

    monkeypatch.setattr(compact.os, "replace", torn_then_replace)
    row = compact.run(root, apply=True, now=NOW)["files"][0]
    assert row["status"] == "error"
    kept = Path(row["original_kept_at"])
    assert kept.exists() and kept.name == ".00.csv.gz.orig"


def test_the_shared_lock_excludes_recorder_and_compactor(tmp_path):
    from apex import hl_recorder

    root = tmp_path / "tape"
    source = tape_file(root)
    original = source.read_bytes()
    with compact.writer_lock(root) as held:
        assert held
        row = compact.run(root, apply=True, now=NOW, lock_wait=0)["files"][0]
        assert row["status"] == "error" and "lock is held" in row["error"]
        assert source.read_bytes() == original
        t = hl_recorder.Tape(root)
        t.add("bbo", [1794355200000, "SOL", 1, 1, 2, 2])          # 2026-11-10: a closed day
        assert t.flush() == 0 and source.read_bytes() == original
    assert t.flush() == 1
    assert compact.run(root, apply=True, now=NOW)["files"][0]["status"] == "written"


def test_lock_wait_zero_fails_fast_when_held(tmp_path):
    with compact.writer_lock(tmp_path) as first:
        with compact.writer_lock(tmp_path, wait=0) as second:
            assert first and not second
    with compact.writer_lock(tmp_path, wait=0) as again:
        assert again


def outcome_day(root, day, lines, mtime=NOW.timestamp() - 7200):
    path = root / "trades" / f"{day}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\r\n") as f:     # the feed writes text mode on Windows
        f.write("".join(x + "\n" for x in lines))
    os.utime(path, (mtime, mtime))
    return path


A = '{"outcome": 1, "px": 0.5, "sz": 1.0, "taker_buys": true, "time": 1794355200000, "tid": 1, "buyer": "x", "seller": "y"}'
B = '{"outcome": 2, "px": 0.25, "sz": 2.0, "taker_buys": false, "time": 1794355200001, "tid": 2, "buyer": "y", "seller": "x"}'


def test_outcome_trades_pack_to_xz_and_both_layouts_read_the_same(tmp_path):
    from apex import hl_outcomes

    root = tmp_path / "outcomes"
    old = outcome_day(root, "2026-11-08", [A, A, B])
    outcome_day(root, "2026-11-09", [B, A])
    today = outcome_day(root, "2026-11-12", [B, '{"outcome": 3, "px"'], mtime=NOW.timestamp())
    raw = old.read_bytes()
    assert b"\r\n" in raw
    want = {u: hl_outcomes.load_trades(root, unique=u) for u in (False, True)}
    backup = tmp_path / "_before_compact" / "outcomes_trades"
    report = compact.run(root / "trades", apply=True, now=NOW, fmt="jsonl", backup=backup, min_age_days=2)
    assert [(r["path"], r["status"]) for r in report["files"]] == [("2026-11-08.jsonl", "written"), ("2026-11-09.jsonl", "written")]
    assert not old.exists() and (backup / "2026-11-08.jsonl").read_bytes() == raw
    assert lzma.decompress((root / "trades" / "2026-11-08.jsonl.xz").read_bytes()) == raw
    assert today.exists() and report["freeable_bytes"] == len(raw) + len((backup / "2026-11-09.jsonl").read_bytes())
    for u in (False, True):
        pd.testing.assert_frame_equal(want[u], hl_outcomes.load_trades(root, unique=u))
    assert [f.name for f in hl_outcomes.trade_files(root)] == ["2026-11-08.jsonl.xz", "2026-11-09.jsonl.xz", "2026-11-12.jsonl"]
    assert compact.run(root / "trades", apply=True, now=NOW, fmt="jsonl", backup=backup)["files"] == []


def test_mid_compaction_a_day_with_both_files_is_read_once(tmp_path):
    from apex import hl_outcomes

    root = tmp_path / "outcomes"
    src = outcome_day(root, "2026-11-08", [A, A])
    want = hl_outcomes.load_trades(root)
    (root / "trades" / "2026-11-08.jsonl.xz").write_bytes(lzma.compress(src.read_bytes()))
    pd.testing.assert_frame_equal(want, hl_outcomes.load_trades(root))
    assert len(want) == 2


def test_jsonl_move_failure_leaves_both_and_a_rerun_finishes(tmp_path, monkeypatch):
    from apex import hl_outcomes

    root = tmp_path / "outcomes"
    src = outcome_day(root, "2026-11-08", [A, B] * 20)
    want = hl_outcomes.load_trades(root)
    real = compact.os.replace
    backup = tmp_path / "keep"

    def refuse_move(s, d):
        if Path(d).parent == backup:
            raise OSError("simulated move failure")
        return real(s, d)

    monkeypatch.setattr(compact.os, "replace", refuse_move)
    assert compact.run(root / "trades", apply=True, now=NOW, fmt="jsonl", backup=backup)["files"][0]["status"] == "error"
    assert src.exists() and (root / "trades" / "2026-11-08.jsonl.xz").exists()
    pd.testing.assert_frame_equal(want, hl_outcomes.load_trades(root))
    monkeypatch.setattr(compact.os, "replace", real)
    assert compact.run(root / "trades", apply=True, now=NOW, fmt="jsonl", backup=backup)["files"][0]["status"] == "written"
    assert not src.exists() and not list((root / "trades").glob("*.tmp"))
    pd.testing.assert_frame_equal(want, hl_outcomes.load_trades(root))
