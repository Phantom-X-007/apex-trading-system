"""oms_switches.PARTIAL_ACCOUNT_READ: a FLATTEN or a limit trip goes ahead when only a side read of the account fails (review, 2026-11-23).

On d4ba6e7e mainnet.account_read raised on any of its five info reads, and one_pass returned "held" before any close: an HTTP 500 on
extraAgents alone, or on the builder-dex clearinghouseState alone, left the owner's FLATTEN unsent and a 20 % fall untripped. Offline:
the real one_pass, MainnetVenue, stack_exec.run and hl_core_exec on the e2e World (tests/test_mainnet_e2e.py), only the HTTP answers faked.
"""
from __future__ import annotations

import pytest
import requests

from apex.live import exch_stops as xs
from apex.live import mainnet as M
from apex.live import oms_switches as sw
from tests.test_mainnet_e2e import ADDR, AGENT_KEY, HOST, Resp, ready, world  # noqa: F401  (world fixture)
from tests.test_stack_exec import _no_venue_meta  # noqa: F401  (autouse fixture)

ENV = {"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": AGENT_KEY, "APEX_HOST_ID": HOST}


class Http500:
    def raise_for_status(self):
        r = requests.Response()
        r.status_code = 500
        raise requests.HTTPError("500 Server Error", response=r)

    def json(self):
        raise AssertionError("not read")


def failing(w, side: str, mode: str = "default"):
    """w.post, with one of account_read's side reads answering HTTP 500, and the account in the given mode."""
    def post(url, json=None, timeout=None):
        t, dex = json.get("type"), json.get("dex")
        if t == "userAbstraction" and mode != "default":
            return Resp(mode)
        if t == "spotClearinghouseState" and mode == M.UNIFIED:
            ok = Resp({"balances": [{"coin": "USDC", "total": str(w.equity), "hold": "0"}]})
            return Http500() if side == "spot" else ok
        if (side == "agents" and t == "extraAgents") or (side == "builder" and t == "clearinghouseState" and dex) \
                or (side == "mode" and t == "userAbstraction") or (side == "spot" and t == "spotClearinghouseState"):
            return Http500()
        return w.post(url, json=json, timeout=timeout)
    return post


def opened(w, monkeypatch):
    """A book of three positions, opened by a full pass while every read answers."""
    ready(w, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: w)
    M.one_pass(env=ENV, post=w.post)
    assert len(w.pos) == 3
    return len(w.sent)


# ------------------------------------------------------------------------------------------------ the switch ships on
def test_the_switch_ships_on():
    assert sw.PARTIAL_ACCOUNT_READ is True                  # the owner's launch sign-off, 2026-12-01 (runbook 2.1, row 21; drill DR6)


# ------------------------------------------------------------------------------------------------ FLATTEN with a side read failing
@pytest.mark.parametrize("side", ["agents", "builder", "spot"])
def test_on_a_flatten_goes_when_a_side_read_fails(world, monkeypatch, side):
    n = opened(world, monkeypatch)
    monkeypatch.setattr(sw, "PARTIAL_ACCOUNT_READ", True)
    M.FLATTEN.write_text("x")
    out = M.one_pass(env=ENV, post=failing(world, side), limits_only=True)
    assert out["status"] == "flattened", out
    assert world.pos == {}
    closes = world.sent[n:]
    assert closes and all(s["reduce"] for s in closes)
    assert any(s["sym"].startswith("BTC/") and s["side"] == "sell" for s in closes)
    assert any("did not answer part of the account read" in s for s in world.said), world.said


@pytest.mark.parametrize("side", ["agents", "builder"])
def test_off_a_flatten_with_a_side_read_failing_sends_nothing_as_before(world, monkeypatch, side):
    n = opened(world, monkeypatch)
    monkeypatch.setattr(sw, "PARTIAL_ACCOUNT_READ", False)   # the OFF path (ships on since 2026-12-01)
    M.FLATTEN.write_text("x")
    out = M.one_pass(env=ENV, post=failing(world, side), limits_only=True)
    assert out == {"status": "held", "reason": "the mainnet account could not be read; trying again in a few minutes"}
    assert world.sent[n:] == [] and len(world.pos) == 3


def test_on_an_unread_builder_dex_is_told_and_its_stops_are_left_resting(world, monkeypatch):
    n = opened(world, monkeypatch)
    monkeypatch.setattr(sw, "PARTIAL_ACCOUNT_READ", True)
    synced = []
    monkeypatch.setattr(xs, "switched_on", lambda cfg: True)
    monkeypatch.setattr(xs, "sync", lambda *a, **k: synced.append(1) or {"on": True})
    cancelled = []
    monkeypatch.setattr(xs, "cancel_all", lambda *a, **k: cancelled.append(1) or {"on": True})
    M.FLATTEN.write_text("x")
    out = M.one_pass(env=ENV, post=failing(world, "builder"), limits_only=True)
    assert out["status"] == "flattened" and world.pos == {} and len(world.sent) > n
    told = [s for s in world.said if "builder dex" in s]
    assert told and "next pass" in told[0], world.said
    assert synced == [] and cancelled == [], "an unread builder dex: its stops are neither cancelled nor synced away"
    assert "builder dex" in str(out["exch_stops"].get("held"))
    # read again in full: the stops are synced as before, and the notice is cleared
    out = M.one_pass(env=ENV, post=world.post, limits_only=True)
    assert synced == [1]
    assert M._load(M.TOLD).get("partial_read", "") == ""


# ------------------------------------------------------------------------------------------------ a 20 % fall with extraAgents failing
@pytest.mark.parametrize("enabled", [False, True])
def test_a_fall_trips_when_extra_agents_fails_only_with_the_switch(world, monkeypatch, enabled):
    n = opened(world, monkeypatch)
    monkeypatch.setattr(sw, "PARTIAL_ACCOUNT_READ", enabled)
    world.equity = 4000.0
    out = M.one_pass(env=ENV, post=failing(world, "agents"), limits_only=True)
    if enabled:
        assert out["status"] == "flattened", out
        assert "drawdown" in str(M.risk_tripped())
        assert world.pos == {} and all(s["reduce"] for s in world.sent[n:])
    else:
        assert out["status"] == "held"
        assert not M.risk_tripped() and len(world.pos) == 3


# ------------------------------------------------------------------------------------------------ what stays fail-closed
@pytest.mark.parametrize("side", ["agents", "builder", "spot"])
def test_on_nothing_opens_while_a_side_read_fails(world, monkeypatch, side):
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    monkeypatch.setattr(sw, "PARTIAL_ACCOUNT_READ", True)
    out = M.one_pass(env=ENV, post=failing(world, side))
    assert out.get("full") is False and out.get("held"), out
    assert world.sent == [] and world.pos == {}
    assert M.armed(), "a side read that fails holds; it never disarms"
    M.one_pass(env=ENV, post=world.post)                  # read in full again: the book opens as before
    assert len(world.pos) == 3


@pytest.mark.parametrize("side,mode", [("mode", "default"), ("spot", M.UNIFIED)])
def test_on_the_equity_reads_stay_required(world, monkeypatch, side, mode):
    """Without userAbstraction the equity is ambiguous (unified: perp accountValue is only the margin posted from spot USDC, 37,994 of
    203,003 on the testnet), and in a unified account the equity is the spot USDC. Neither is guessed: the pass holds, as before."""
    n = opened(world, monkeypatch)
    monkeypatch.setattr(sw, "PARTIAL_ACCOUNT_READ", True)
    M.FLATTEN.write_text("x")
    out = M.one_pass(env=ENV, post=failing(world, side, mode), limits_only=True)
    assert out["status"] == "held" and world.sent[n:] == []
    assert not M.risk_tripped()


def test_account_read_off_raises_on_each_side_read_and_on_reports_what_it_could_not_read(monkeypatch):
    from tests.test_mainnet_e2e import World
    w = World()
    w.pos = {"BTC": 0.01}
    monkeypatch.setattr(sw, "PARTIAL_ACCOUNT_READ", False)   # the OFF path (ships on since 2026-12-01)
    for side in ("agents", "builder", "spot", "mode"):
        with pytest.raises(requests.HTTPError):
            M.account_read(ADDR, failing(w, side))
    assert "unread" not in M.account_read(ADDR, w.post)
    monkeypatch.setattr(sw, "PARTIAL_ACCOUNT_READ", True)
    assert M.account_read(ADDR, w.post)["unread"] == []
    a = M.account_read(ADDR, failing(w, "agents"))
    assert a["unread"] == ["agents"] and a["agents"] == [] and a["equity"] == 5000.0 and a["positions"] == {"BTC": 0.01}
    a = M.account_read(ADDR, failing(w, "builder"))
    assert a["unread"] == ["builder_dex"] and a["positions"] == {"BTC": 0.01}
    a = M.account_read(ADDR, failing(w, "spot"))
    assert a["unread"] == ["spot"] and a["spot_usdc"] is None and a["equity"] == 5000.0
    with pytest.raises(requests.HTTPError):
        M.account_read(ADDR, failing(w, "mode"))
    with pytest.raises(requests.HTTPError):
        M.account_read(ADDR, failing(w, "spot", M.UNIFIED))


def test_on_nothing_opens_when_a_side_read_fails_after_readiness(world, monkeypatch):
    """Readiness reads the account in full; the pass's own read a moment later misses the builder dex (review, 2026-11-23). The pass is
    not held by readiness, so the venue itself refuses every opening order while part of the account is unread."""
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    monkeypatch.setattr(sw, "PARTIAL_ACCOUNT_READ", True)
    builder_reads = []

    def post(url, json=None, timeout=None):
        if json.get("type") == "clearinghouseState" and json.get("dex"):
            builder_reads.append(1)
            if len(builder_reads) > 1:
                return Http500()
        return world.post(url, json=json, timeout=timeout)

    M.one_pass(env=ENV, post=post)
    assert len(builder_reads) > 1, "the pass reads the account again after readiness"
    assert world.sent == [] and world.pos == {}, world.sent
