"""R-016 (independent audit 2026-12-05, OMS-B-1 / GPTBLIND-1 / OMS-A-3): a full disk, or an exception in a step before the kill path,
stopped FLATTEN and the drawdown/day limits on the Stage 2 mainnet loop: every pass raised before its first close. The real one_pass ->
stack_exec.run -> hl_core_exec -> MainnetVenue -> signer on the repo's fake exchange (test_mainnet_e2e.World). A full disk is simulated
deterministically: every write of bytes under the test's folder (or to the named files) raises ENOSPC; the open itself succeeds and a
"w" open truncates, as on a really full disk. Reads, renames and the OS lock are untouched. (a), (b) and (d) fail on the code before the
fix; (c) guards that the degraded path never opens."""
from __future__ import annotations

import builtins
import errno
import io
import os

import pytest

from apex.live import mainnet as M
from tests.test_mainnet_e2e import ADDR, AGENT_KEY, HOST, ready, world  # noqa: F401

ENV = {"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": AGENT_KEY, "APEX_HOST_ID": HOST}
_open = builtins.open


class _Full:
    def __init__(self, f):
        self._f = f

    def write(self, *a, **k):
        raise OSError(errno.ENOSPC, "No space left on device")

    writelines = write

    def __getattr__(self, n):
        return getattr(self._f, n)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self._f.close()


def full_disk(monkeypatch, names=None):
    """Writes under the cwd fail with ENOSPC: every file, or only those named (a durable write's temporary name included)."""
    root = os.path.normcase(os.path.abspath(os.getcwd()))

    def fake(file, mode="r", *a, **k):
        f = _open(file, mode, *a, **k)
        if isinstance(file, int) or not any(c in mode for c in "wax+"):
            return f
        p = os.path.abspath(os.fspath(file))
        base = os.path.basename(p)
        if os.path.normcase(p).startswith(root) and (names is None or any(base == n or base.startswith(n + ".") for n in names)):
            return _Full(f)
        return f
    monkeypatch.setattr(builtins, "open", fake)
    monkeypatch.setattr(io, "open", fake)


def arm(world, monkeypatch, pos=None, flatten=False):
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    monkeypatch.setattr(M, "LOCK_WAIT_S", 0.5)        # the old code waited this long for a token it could never write
    if pos is not None:
        world.pos = dict(pos)
    if flatten:
        M.FLATTEN.write_text("owner", encoding="utf-8")


def closes(world, n=0):
    return [s for s in world.sent[n:] if s["reduce"]]


@pytest.mark.parametrize("names", [None, ("readiness.json",), (".lock",), ("last_watch.json",), ("told.json", "readiness.json", "last_watch.json"),
                                   ("risk.json", "last_run.json", "journal.jsonl", "sent_cloids.jsonl")])
def test_a_disk_full_on_each_pre_kill_write_with_flatten_still_sends_the_closes(world, monkeypatch, names):
    arm(world, monkeypatch, pos={"BTC": 0.01, "ETH": -0.3}, flatten=True)
    full_disk(monkeypatch, names)
    out = M.one_pass(env=ENV, post=world.post)
    assert out["status"] == "flattened" and world.pos == {} and M.armed()
    sent = closes(world)
    assert len(sent) == 2 == len(world.sent) and len({s["cloid"] for s in sent}) == 2      # reduce-only, one id each
    assert all(s["cloid"].startswith(M.ORDER_PREFIX + M.xs.host_tag(HOST)) for s in sent)  # the same deterministic, host-tagged ids
    assert bool(out.get("degraded")) == (names is None or bool({"readiness.json", ".lock"} & set(names)))   # close-only: opens nothing


@pytest.mark.parametrize("fault", ["helper_raises", "disk_full"])
def test_b_an_early_fault_with_a_drawdown_trip_still_flattens(world, monkeypatch, fault):
    arm(world, monkeypatch)
    M.one_pass(env=ENV, post=world.post)              # space free: the book opens
    assert len(world.pos) == 3
    n = len(world.sent)
    world.equity = 4400.0                             # a 12 % fall: past the 10 % drawdown limit
    if fault == "helper_raises":
        monkeypatch.setattr(M, "testnet_health", lambda now, runner: (_ for _ in ()).throw(ValueError("injected")))
    else:
        full_disk(monkeypatch)
    out = M.one_pass(env=ENV, post=world.post, limits_only=True)
    assert out["status"] == "flattened" and world.pos == {} and len(closes(world, n)) == len(world.sent) - n == 3


@pytest.mark.parametrize("fault", ["helper_raises", "disk_full", "token_only"])
def test_c_the_same_faults_with_no_flag_and_no_trip_open_nothing(world, monkeypatch, fault):
    arm(world, monkeypatch)                           # flat, shares approved: a healthy pass here opens 3 legs (test_mainnet_e2e c1)
    if fault == "helper_raises":
        monkeypatch.setattr(M, "other_hosts_stops", lambda *a, **k: (_ for _ in ()).throw(ValueError("injected")))
    else:
        full_disk(monkeypatch, None if fault == "disk_full" else (".lock",))
    try:
        out = M.one_pass(env=ENV, post=world.post)
    except OSError:                                   # a full disk with nothing to close may still fail the pass: it fails closed
        out = {"status": "raised"}
    assert world.sent == [] and world.pos == {} and M.armed()
    if fault == "token_only":                         # the OS lock alone: the limits run, the pass is close-only (it raised Locked before)
        assert out["full"] is False and out["degraded"]
    elif fault == "helper_raises":
        assert out["status"] == "held" and out["degraded"]


def test_d_a_restart_after_a_full_disk_flatten_replays_nothing_and_keeps_the_trip(world, monkeypatch):
    arm(world, monkeypatch)
    M.one_pass(env=ENV, post=world.post)
    world.equity = 4400.0
    with monkeypatch.context() as mp:                 # the disk is full: the trip is acted on from memory, nothing is recorded
        full_disk(mp)
        assert M.one_pass(env=ENV, post=world.post, limits_only=True)["status"] == "flattened" and world.pos == {}
    assert not M.risk_tripped()                       # the trip could not be saved
    n = len(world.sent)
    M.drop_exchange()                                 # the restart, with space free again
    M.take_over_lock()
    for limits_only in (True, False, False):
        M.one_pass(env=ENV, post=world.post, limits_only=limits_only)
    assert world.sent[n:] == [] and world.pos == {}   # no stale intent is replayed and nothing reopens
    assert M.risk_tripped()                           # found again from the same peak, and saved this time
