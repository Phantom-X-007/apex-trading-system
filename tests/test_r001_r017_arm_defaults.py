"""R-001 and R-017 (independent audit 2026-12-05, ARM-1, ARM-5, OMS-A-1), with the shipped defaults (marker real_arm_defaults):
- R-001: arm_signed is on by default. Only an ARMED that arm() signed counts: an empty object or a hand-written record never arms the loop,
  so one_pass never trades on a record that skipped arm()'s own checks (dry run, flat start, stops on the exchange).
- R-017: flatten_keeps_stops is on by default and arm() refuses while it is off. With positions open, setting every share to 0 (or any
  other failure that is not a broken identity) leaves the loop armed close-only with its stops resting, never disarmed with the exchange
  stops cancelled; once the account is flat it disarms as before.
Real one_pass, MainnetVenue and signer on the repo's fake exchange (test_mainnet_e2e.World). Each test fails on the code before this."""
from __future__ import annotations

import json

import pytest

from apex.live import dynamic
from apex.live import mainnet as M
from tests.test_audit_exec import _stops_world
from tests.test_mainnet_e2e import HOST, env_ok, ready, world  # noqa: F401  (world is a fixture)

pytestmark = pytest.mark.real_arm_defaults
GREEN = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "x"}]}      # noqa: E731


def test_the_shipped_defaults_are_on():
    assert M.DEFAULTS["arm_signed"] is True and M.DEFAULTS["flatten_keeps_stops"] is True and M.ARM_REQUIRES == ("flatten_keeps_stops",)


@pytest.mark.parametrize("rec", [{}, {"at": "now", "host": HOST}, {"at": "now", "host": HOST, "cap_usd": 5000.0, "mac": "0" * 64}])
def test_an_armed_file_arm_did_not_sign_never_arms_and_one_pass_sends_nothing(world, monkeypatch, rec):
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    M.ARMED.write_text(json.dumps(rec), encoding="utf-8")           # written by hand, a script or a restore: not by arm()
    assert M.armed() is None
    out = M.one_pass(env=env_ok(), post=world.post)
    assert out["status"] == "off" and world.sent == [] and world.actions == []


def test_a_record_arm_signed_counts_and_trades(world, monkeypatch):
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    M.ARMED.unlink()
    rec = M.arm(M.arm_phrase(), check=GREEN)
    assert rec.get("mac") and M.armed() == rec
    assert M.one_pass(env=env_ok(), post=world.post)["status"] == "traded" and len(world.sent) == 3


def test_arm_refuses_while_flatten_keeps_stops_is_off(world, monkeypatch):
    ready(world, monkeypatch)
    M.ARMED.unlink()
    M.set_config({"flatten_keeps_stops": False})
    with pytest.raises(ValueError, match="flatten_keeps_stops must be on"):
        M.arm(M.arm_phrase(), check=GREEN)
    assert not M.ARMED.exists()
    M.set_config({"flatten_keeps_stops": True})
    assert M.arm(M.arm_phrase(), check=GREEN)["mac"]


@pytest.mark.parametrize("switch", [None, False])
def test_every_share_set_to_zero_with_positions_open_keeps_the_loop_armed_close_only_with_its_stops(world, monkeypatch, switch):
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    M.set_config({"exch_stops": True})
    _stops_world(world)
    M.ARMED.unlink()
    M.arm(M.arm_phrase(), check=GREEN)
    M.one_pass(env=env_ok(), post=world.post)
    assert len(world.pos) == 3 and len(world.open) == 3
    if switch is not None:                                          # the owner turned it off after arming: the stops still stay
        M.set_config({"flatten_keeps_stops": switch})
    monkeypatch.setattr(dynamic, "mainnet_shares", lambda *a, **k: {"sleeves": {}, "carry": 0.0, "proposals": []})
    n = len(world.sent)
    for _ in range(2):
        out = M.one_pass(env=env_ok(), post=world.post)
        assert out["status"] != "disarmed" and M.armed() and len(world.open) == 3 and len(world.pos) == 3 and world.sent[n:] == []
    world.equity = 4400.0                                           # the limits still act: a 12 % fall closes the book
    assert M.one_pass(env=env_ok(), post=world.post, limits_only=True)["status"] == "flattened" and world.pos == {}
    assert all(s["reduce"] for s in world.sent[n:])
    M.one_pass(env=env_ok(), post=world.post)                       # flat: the loop disarms as before, and nothing rests for it
    assert M.armed() is None and world.open == []
