"""W62 A1: the tape recorder's disk floor, its loud skip, its warning band and its size-capped rotation.

Until 2026-12-04 the recorder exited 0 with no rows below 20 GB free (1,175 of 1,184 starts from 2026-11-29), silently starving the desk
books. Now the hard floor is 3 GB, a skipped run says so in a status file, the log and its exit code, hl_status turns that into a problem,
and the tape's own size is capped by removing whole old days under the compactor's lock.
"""
import asyncio
import contextlib
import json

import pandas as pd
import pytest

from apex import hl_recorder as hr
from apex import hl_status as hs

T = int(pd.Timestamp("2026-11-05 10:00:00").timestamp() * 1000)


def _disk(monkeypatch, gb):
    box = {"gb": gb}
    monkeypatch.setattr(hr.shutil, "disk_usage", lambda p: type("U", (), {"free": box["gb"] * 1e9})())
    return box


class FakeWS:
    def __init__(self, messages=()):
        self.messages, self.sent = list(messages), []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, s):
        self.sent.append(json.loads(s)["subscription"])

    async def recv(self):
        await asyncio.sleep(0.005)
        return self.messages.pop(0) if self.messages else json.dumps({"channel": "pong"})


class Quiet:
    def tick(self, now):
        return False


@pytest.fixture(autouse=True)
def _local(tmp_path, monkeypatch):
    monkeypatch.setattr(hr, "LOG", tmp_path / "rec.log")
    monkeypatch.setattr(hr, "MemoryWatch", Quiet)
    monkeypatch.chdir(tmp_path)


def test_thresholds_are_a_3_gb_floor_and_a_20_gb_warning():
    assert hr.MIN_FREE_GB == 3.0 and hr.WARN_FREE_GB == 20.0
    assert hr.disk_state(2.99) == "skipped_low_disk"
    assert hr.disk_state(3.0) == "recording_low_disk"
    assert hr.disk_state(19.9) == "recording_low_disk"
    assert hr.disk_state(20.0) == "recording"
    assert hr.disk_state(float("nan")) == "skipped_low_disk"                # an unreadable disk fails closed


def test_a_skipped_run_is_loud_status_log_and_exit_code(tmp_path, monkeypatch):
    _disk(monkeypatch, 2.5)
    called = []
    monkeypatch.setattr(hr, "top_coins", lambda n: called.append(n) or ["BTC"])
    assert hr.run_logged(30) == hr.SKIP_EXIT and hr.SKIP_EXIT != 0
    assert called == []                                                   # nothing is fetched or opened under the floor
    st = json.loads(hr.status_path(hr.ROOT).read_text(encoding="utf-8"))
    assert st["state"] == "skipped_low_disk" and st["free_gb"] == 2.5 and st["skips_in_row"] == 1 and st["floor_gb"] == 3.0
    first = st["skipped_since"]
    assert hr.run_logged(30) == hr.SKIP_EXIT
    st = json.loads(hr.status_path(hr.ROOT).read_text(encoding="utf-8"))
    assert st["skips_in_row"] == 2 and st["skipped_since"] == first      # the streak keeps when the tape was first lost
    assert hr.LOG.read_text(encoding="utf-8").count("SKIPPED") == 2


def test_the_status_lives_beside_the_tape_not_inside_it(tmp_path):
    assert hr.status_path(tmp_path / "x" / "tape") == tmp_path / "x" / "tape_status.json"
    assert hr.status_path(hr.ROOT).as_posix() == "data/hl/tape_status.json"


def test_after_the_disk_is_freed_a_good_run_clears_the_streak(tmp_path, monkeypatch):
    box = _disk(monkeypatch, 2.0)
    hr.run_logged(30)
    box["gb"] = 50.0

    async def fake_record(*a, **k):
        return {"rows": 7, "reconnects": 0, "coins": 1, "bad_messages": 0}

    monkeypatch.setattr(hr, "top_coins", lambda n: ["BTC"])
    monkeypatch.setattr(hr, "record", fake_record)
    assert hr.run_logged(30) == 0
    st = json.loads(hr.status_path(hr.ROOT).read_text(encoding="utf-8"))
    assert st["state"] == "finished" and st["skips_in_row"] == 0 and st["skipped_since"] is None and st["rows"] == 7


def test_between_the_floor_and_20_gb_it_records_and_warns(tmp_path, monkeypatch):
    import websockets
    _disk(monkeypatch, 10.0)
    ws = FakeWS([json.dumps({"channel": "trades", "data": [{"time": T, "coin": "BTC", "side": "B", "px": "1", "sz": "1", "tid": 1, "users": ["a", "b"]}]})])
    monkeypatch.setattr(websockets, "connect", lambda *a, **k: ws)
    tape = hr.Tape(tmp_path / "tape")
    out = asyncio.run(hr.record(["BTC"], 0.25 / 60, tape))
    assert out["rows"] == 1 and "skipped_low_disk" not in out and ws.sent
    st = json.loads(hr.status_path(tape.root).read_text(encoding="utf-8"))
    assert st["state"] == "recording_low_disk" and st["free_gb"] == 10.0
    assert hr.LOG.read_text(encoding="utf-8").count("WARNING: 10.0 GB free") == 1


def test_a_disk_that_falls_under_the_floor_mid_run_is_marked_skipped(tmp_path, monkeypatch):
    import websockets
    box = _disk(monkeypatch, 2.0)
    ws = FakeWS()
    monkeypatch.setattr(websockets, "connect", lambda *a, **k: ws)
    tape = hr.Tape(tmp_path / "tape")
    out = asyncio.run(hr.record(["BTC"], 0.1 / 60, tape))
    assert out["skipped_low_disk"] and ws.sent == [] and out["rows"] == 0
    assert json.loads(hr.status_path(tape.root).read_text(encoding="utf-8"))["state"] == "skipped_low_disk"
    box["gb"] = 30.0


def _day(root, kind, day, nbytes):
    d = root / kind / day
    d.mkdir(parents=True, exist_ok=True)
    (d / "00.csv.gz").write_bytes(b"x" * nbytes)


def test_rotation_removes_the_oldest_whole_days_down_to_the_cap(tmp_path):
    root = tmp_path / "tape"
    days = [f"2026-10-{d:02d}" for d in range(1, 11)]
    for day in days:
        for kind in ("trades", "book"):
            _day(root, kind, day, 500)                                    # 1,000 bytes a day over both kinds
    now = pd.Timestamp("2026-10-10 12:00")
    r = hr.rotate(root, cap_gb=6_500 / 1e9, keep_days=3, now=now)
    assert r["removed_days"] == days[:4] and not r["over_cap_kept"]      # 10,000 -> 6,000 bytes
    left = sorted({p.name for p in root.glob("*/*")})
    assert left == days[4:]
    assert all((root / k / d).exists() for k in ("trades", "book") for d in days[4:])   # every kind of a day goes together


def test_rotation_never_removes_the_newest_days_and_says_so(tmp_path):
    root = tmp_path / "tape"
    for day in ("2026-10-08", "2026-10-09", "2026-10-10"):
        _day(root, "trades", day, 1000)
    r = hr.rotate(root, cap_gb=1e-9, keep_days=2, now=pd.Timestamp("2026-10-10 01:00", tz="UTC"))
    assert r["removed_days"] == ["2026-10-08"] and r["over_cap_kept"]
    assert (root / "trades" / "2026-10-09").exists() and (root / "trades" / "2026-10-10").exists()


def test_rotation_is_off_at_cap_zero_and_waits_for_the_compactor_lock(tmp_path):
    root = tmp_path / "tape"
    for day in ("2026-10-01", "2026-10-02"):
        _day(root, "trades", day, 1000)
    assert hr.rotate(root, cap_gb=0, keep_days=1, now=pd.Timestamp("2026-10-30"))["removed_days"] == []

    @contextlib.contextmanager
    def busy(root, wait=0):
        yield False

    r = hr.rotate(root, cap_gb=1e-9, keep_days=1, now=pd.Timestamp("2026-10-30"), lock=busy)
    assert r["removed_days"] == [] and r["lock_busy"]
    assert len(list(root.glob("*/*"))) == 2


def test_the_cap_env_override(monkeypatch):
    monkeypatch.delenv("APEX_TAPE_CAP_GB", raising=False)
    assert hr.tape_cap_gb() == hr.TAPE_CAP_GB == 40.0
    for raw, want in (("80", 80.0), ("0", 0.0), ("-5", 40.0), ("nan", 40.0), ("junk", 40.0)):
        monkeypatch.setenv("APEX_TAPE_CAP_GB", raw)
        assert hr.tape_cap_gb() == want


def test_hl_status_turns_a_skip_into_an_owner_problem(tmp_path):
    tape = tmp_path / "data/hl/tape"
    now = pd.Timestamp("2026-12-04 12:00")
    assert hs.recorder_disk_lines(now, tape) == ([], [])                 # no status yet: the freshness check covers it
    hr.write_status({"state": "skipped_low_disk", "free_gb": 2.1, "skipped_since": "2026-11-29T00:05:00+00:00", "skips_in_row": 1175},
                    hr.status_path(tape))
    lines, bad = hs.recorder_disk_lines(now, tape)
    assert len(bad) == 1 and "SKIPPING for disk" in bad[0] and "2026-11-29 00:05" in bad[0] and "1175 starts" in bad[0]
    assert "2.1 GB" in bad[0] and "3 GB floor" in bad[0]


def test_hl_status_warns_in_the_low_disk_band_while_the_status_is_fresh(tmp_path):
    tape = tmp_path / "tape"
    hr.write_status({"state": "recording_low_disk", "free_gb": 11.0}, hr.status_path(tape))
    at = pd.Timestamp(json.loads(hr.status_path(tape).read_text(encoding="utf-8"))["at"]).tz_convert("UTC").tz_localize(None)
    lines, bad = hs.recorder_disk_lines(at + pd.Timedelta(minutes=2), tape)
    assert bad and "only 11.0 GB free" in bad[0]
    lines, bad = hs.recorder_disk_lines(at + pd.Timedelta(hours=2), tape)
    assert bad == [] and lines                                            # an old warning is not repeated; freshness alerts on its own


def test_hl_status_flags_a_cap_too_small_for_the_kept_days(tmp_path):
    tape = tmp_path / "tape"
    hr.write_status({"state": "recording", "free_gb": 60.0, "rotation": {"cap_gb": 40.0, "keep_days": 35, "tape_gb": 41.0, "over_cap_kept": True}},
                    hr.status_path(tape))
    lines, bad = hs.recorder_disk_lines(pd.Timestamp.now(tz="UTC"), tape)
    assert "tape 41.0 of 40 GB cap" in lines[0] and bad and "APEX_TAPE_CAP_GB" in bad[0]


def test_check_includes_the_recorder_disk_line(tmp_path, monkeypatch):
    tape = tmp_path / "tape"
    hr.write_status({"state": "skipped_low_disk", "free_gb": 1.0, "skips_in_row": 3}, hr.status_path(tape))
    _, bad = hs.check(now=pd.Timestamp("2026-12-04 12:00"), shadow=tmp_path / "s", exec_dir=tmp_path / "e", tape=tape, commit_gb=99.0,
                      ledger=tmp_path / "l")
    assert any("SKIPPING for disk" in b for b in bad)
