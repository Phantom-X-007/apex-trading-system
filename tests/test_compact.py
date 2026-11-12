"""Offline tape compaction checks; every input/output lives under tmp_path."""
import gzip
import os
from datetime import datetime, timezone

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
