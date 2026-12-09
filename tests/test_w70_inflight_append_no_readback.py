"""W70: inflight.append_lines and hl_core_exec._append_journal no longer read a file's last byte back before every append.

The old code is kept here, verbatim, as the oracle (old_append_lines, old_append_journal). The property: over random interleavings of
this process's appends with everything else that can happen to the file (another writer's whole line, a line cut off by a power cut,
a truncation, a replacement, a deletion, an in-place edit of the last line), the bytes on disk are EXACTLY the old code's, step by
step. So no order's record is lost, joined to a torn line or written twice, and a torn line is always given its end first.
Also pinned: the read-back really is gone on the path an order takes, an append that cannot be written still raises (the caller
refuses the opening order), and a close record still never raises (a reduction is never held up by its record)."""
from __future__ import annotations

import builtins
import json
import os
import random

import pytest

from apex.live import hl_core_exec as hx
from apex.live import inflight


def old_append_lines(path, recs, header=None, sync=True):
    """inflight.append_lines as it was before this change (base 5211979c)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with open(path, "ab") as f:
        if new or f.tell() == 0:
            if header is not None:
                f.write((json.dumps(dict(header)) + "\n").encode("utf-8"))
        else:
            with open(path, "rb") as r:
                r.seek(-1, os.SEEK_END)
                if r.read(1) != b"\n":
                    f.write(b"\n")
        f.write("".join(json.dumps(dict(x), default=str) + "\n" for x in recs).encode("utf-8"))
        f.flush()
        if sync:
            os.fsync(f.fileno())


def old_append_journal(path, rec):
    """hl_core_exec._append_journal as it was before this change."""
    path.parent.mkdir(parents=True, exist_ok=True)
    eol = os.linesep.encode("ascii")
    with open(path, "ab") as f:
        if f.tell() > 0:
            with open(path, "rb") as r:
                r.seek(-1, os.SEEK_END)
                if r.read(1) != b"\n":
                    f.write(eol)
        f.write(json.dumps(dict(rec), default=str).encode("utf-8") + eol)
        f.flush()


def _foreign(rng, path) -> str:
    """Something other than this process's own append happens to the file. Applied to both copies alike."""
    kind = rng.choice(["line", "torn", "cut", "replace", "delete", "edit_last", "nothing"])
    if kind == "delete":
        path.unlink(missing_ok=True)
    elif kind == "replace":
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(rng.choice([b"", b'{"since": 1}\n', b'{"c": "0xaa", "ev": "open"}\n{"c": "0xaa", "ev": "cl']))
        os.replace(tmp, path)
    elif path.exists():
        raw = path.read_bytes()
        if kind == "line":
            path.write_bytes(raw + b'{"c": "0xother", "t": 5, "ev": "close", "outcome": "fill"}\n')
        elif kind == "torn":
            path.write_bytes(raw + b'{"c": "0xother", "t": 5, "ev": "op')
        elif kind == "cut" and raw:
            with open(path, "r+b") as f:
                f.truncate(rng.randrange(len(raw)))
        elif kind == "edit_last" and raw:                 # as stack_testnet.amend_journal does: the last line rewritten in place
            body = raw.rstrip(b"\r\n")
            path.write_bytes(body[:-1] + rng.choice([b', "k": 1}\n', b', "k": 1}', b"}\n"]) if body.endswith(b"}") else raw)
    return kind


@pytest.mark.parametrize("seed", range(60))
def test_every_append_leaves_exactly_the_bytes_the_read_back_code_left(tmp_path, seed):
    rng = random.Random(seed)
    new, old = tmp_path / "new" / "sent.jsonl", tmp_path / "old" / "sent.jsonl"
    trace = []
    for step in range(50):
        if rng.random() < 0.35:
            state = rng.getstate()
            trace.append(_foreign(rng, new))
            rng.setstate(state)
            _foreign(rng, old)
        else:
            recs = [{"c": f"0x{seed:02x}{step:02x}{k:02x}", "t": step, "ev": rng.choice(["open", "close"]), "coin": "BTC"} for k in range(rng.randrange(0, 4))]
            header = rng.choice([None, {"since": step}])
            sync = rng.random() < 0.5
            inflight.append_lines(new, recs, header=header, sync=sync)
            old_append_lines(old, recs, header=header, sync=sync)
            trace.append(f"append{len(recs)}")
        a, b = (new.read_bytes() if new.exists() else None), (old.read_bytes() if old.exists() else None)
        assert a == b, f"seed {seed} step {step}: {trace[-6:]}"
    assert inflight.read(new) == inflight.read(old)       # the same records, each once


@pytest.mark.parametrize("seed", range(30))
def test_every_journal_line_leaves_exactly_the_bytes_the_read_back_code_left(tmp_path, seed):
    rng = random.Random(1000 + seed)
    new, old = tmp_path / "new" / "journal.jsonl", tmp_path / "old" / "journal.jsonl"
    for step in range(40):
        if rng.random() < 0.3:
            state = rng.getstate()
            _foreign(rng, new)
            rng.setstate(state)
            _foreign(rng, old)
        else:
            rec = {"cycle": f"hlcore-{seed}-{step}", "ran": "2026-12-09T00:00:00", "status": rng.choice(["traded", "held", "error"])}
            hx._append_journal(new, rec)
            old_append_journal(old, rec)
        assert (new.read_bytes() if new.exists() else None) == (old.read_bytes() if old.exists() else None), (seed, step)


def _read_backs(monkeypatch, path) -> list:
    """Every time the file is opened to be read back, from now on."""
    seen, real = [], builtins.open

    def spy(file, mode="r", *a, **k):
        if "r" in str(mode) and os.path.abspath(str(file)) == os.path.abspath(str(path)):
            seen.append(mode)
        return real(file, mode, *a, **k)
    monkeypatch.setattr(builtins, "open", spy)
    return seen


def test_an_orders_open_and_close_records_are_appended_with_no_read_back(tmp_path, monkeypatch):
    """The path one order takes on mainnet: its open line (fsync'd) before it goes, its close line after. Idempotent: each line once."""
    p = tmp_path / "state" / "sent_cloids.jsonl"
    inflight.record_open(p, [{"cloid": "0x00", "coin": "BTC", "side": 1, "qty": 1.0}], header={"since": 1})       # the file's first lines
    seen = _read_backs(monkeypatch, p)
    for k in range(1, 40):
        inflight.record_open(p, [{"cloid": f"0x{k:02x}", "coin": "BTC", "side": 1, "qty": 1.0}], pass_id="p", header={"since": 1})
        assert inflight.record_close(p, f"0x{k:02x}", inflight.FILL) is True
    assert seen == []
    monkeypatch.undo()
    recs = inflight.read(p)
    assert len(recs) == 40 and all(recs[f"0x{k:02x}"]["outcome"] == inflight.FILL for k in range(1, 40)) and inflight.pending(p)[0]["c"] == "0x00"
    assert p.read_text(encoding="utf-8").count("\n") == 1 + 1 + 39 * 2 and p.read_bytes().endswith(b"\n")


def test_a_line_torn_by_a_power_cut_is_given_its_end_even_when_this_process_wrote_the_file_before(tmp_path):
    p = tmp_path / "inflight.jsonl"
    inflight.append_lines(p, [{"c": "0x01", "ev": "open"}])                     # this process vouches for the file as it is now
    with open(p, "r+b") as f:                                                    # the power cut: the last line loses its end
        f.truncate(p.stat().st_size - 7)
    inflight.append_lines(p, [{"c": "0x02", "ev": "open", "coin": "ETH", "side": 1, "qty": 2}])
    lines = p.read_bytes().split(b"\n")
    assert lines[-1] == b"" and json.loads(lines[-2])["c"] == "0x02" and set(inflight.read(p)) == {"0x02"}     # the torn line is its own line
    inflight.append_lines(p, [{"c": "0x03", "ev": "open", "coin": "ETH", "side": 1, "qty": 2}])
    assert set(inflight.read(p)) == {"0x02", "0x03"}


@pytest.mark.parametrize("n", range(25))
def test_a_write_that_keeps_the_size_is_seen_at_once_whatever_the_clocks_tick(tmp_path, n):
    """Straight after this process's own append, with no pause: the last byte rewritten in place. The file's time was set back by the
    append, so the rewrite shows even inside one tick of a coarse clock; the file is read back and the next line does not join."""
    p = tmp_path / "inflight.jsonl"
    inflight.append_lines(p, [{"c": "0x01", "ev": "open"}])
    vouched = inflight._TAIL.get(inflight.path_key(p))
    with open(p, "r+b") as f:
        f.seek(-1, os.SEEK_END)
        f.write(b"X")
    assert vouched is None or inflight.look(os.stat(p)) != vouched
    inflight.append_lines(p, [{"c": "0x02", "ev": "open", "coin": "ETH"}])
    assert json.loads(p.read_bytes().split(b"\n")[-2])["c"] == "0x02"


def test_a_file_system_that_cannot_keep_the_earlier_time_is_never_vouched_for(tmp_path, monkeypatch):
    p = tmp_path / "inflight.jsonl"
    monkeypatch.setattr(os, "utime", lambda *a, **k: None)                     # the time stays where the write put it
    inflight.append_lines(p, [{"c": "0x01", "ev": "open"}])
    assert inflight.path_key(p) not in inflight._TAIL
    seen = _read_backs(monkeypatch, p)
    inflight.append_lines(p, [{"c": "0x02", "ev": "open"}])
    assert seen == ["rb"]                                                      # read back, as before this change


def test_an_append_that_cannot_be_written_still_raises_and_a_close_record_still_never_does(tmp_path):
    """Rejection: the caller refuses an opening order it could not record. Reduction: a close is never held up by its record."""
    not_a_folder = tmp_path / "file"
    not_a_folder.write_text("x", encoding="utf-8")
    with pytest.raises(OSError):
        inflight.record_open(not_a_folder / "sent.jsonl", [{"cloid": "0x01", "coin": "BTC", "side": 1, "qty": 1.0}])
    assert inflight.record_close(not_a_folder / "sent.jsonl", "0x01", inflight.FILL) is False
    assert inflight.record_close(tmp_path, "0x01", inflight.FILL) is False        # a folder, not a file
    deep = tmp_path / "a" / "b" / "inflight.jsonl"                                # a folder that is not there yet is made, as before
    inflight.record_open(deep, [{"cloid": "0x02", "coin": "BTC", "side": 1, "qty": 1.0}])
    assert set(inflight.read(deep)) == {"0x02"}
