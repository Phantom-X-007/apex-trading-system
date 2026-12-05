"""R-001 and R-017 (independent audit 2026-12-05, ARM-1, ARM-5, OMS-A-1), with the shipped defaults (marker real_arm_defaults):
- R-001: arm_signed is on by default. Only an ARMED that arm() signed counts: an empty object or a hand-written record never arms the loop,
  so one_pass never trades on a record that skipped arm()'s own checks (dry run, flat start, stops on the exchange).
- R-017: flatten_keeps_stops is on by default. Go live (arm()) turns it and arm_signed on in a config.json that holds them otherwise
  (review of #640: the app's saves had frozen both as false). With positions open, setting every share to 0 (or any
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
    assert M.DEFAULTS["arm_signed"] is True and M.DEFAULTS["flatten_keeps_stops"] is True and M.ARM_REQUIRES == ("flatten_keeps_stops", "arm_signed")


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


def test_go_live_on_a_config_saved_with_both_off_turns_them_on_and_a_hand_written_armed_never_arms(world, monkeypatch):
    """The reviewer's probe (review of #640): the owner's saved config.json holds arm_signed and flatten_keeps_stops as false (set_config
    froze the defaults of the day). Go live in the app was refused with no control to change it; now it arms and turns both on, the
    record names what it changed, and a hand-written ARMED after a disarm never arms."""
    from apex.app import controls
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    M.ARMED.unlink()
    M._save(M.CONFIG, {**M._load(M.CONFIG), "arm_signed": False, "flatten_keeps_stops": False})
    assert not M.switch_on("arm_signed") and not M.switch_on("flatten_keeps_stops")
    with monkeypatch.context() as mp:                                 # arming's own readiness, as in the other tests here
        mp.setattr(M, "readiness", GREEN)
        rec = controls.a_mainnet_arm({"confirm": M.arm_phrase()})["armed"]
    saved = M._load(M.CONFIG)
    assert saved["arm_signed"] is True and saved["flatten_keeps_stops"] is True
    assert rec["mac"] and rec["config_turned_on"] == ["flatten_keeps_stops", "arm_signed"] and M.armed() == rec
    assert M.one_pass(env=env_ok(), post=world.post)["status"] == "traded"
    M.disarm("test")
    n = len(world.sent)
    M.ARMED.write_text(json.dumps({"at": "now", "host": HOST, "cap_usd": 5000.0}), encoding="utf-8")    # by hand, not by arm()
    assert M.armed() is None
    assert M.one_pass(env=env_ok(), post=world.post)["status"] == "off" and world.sent[n:] == []
    M.ARMED.unlink()
    again = M.arm(M.arm_phrase(), check=GREEN)                       # both already on: nothing is changed or named
    assert "config_turned_on" not in again and M._load(M.CONFIG) == saved


@pytest.mark.parametrize("rec", [{}, {"at": "now", "host": HOST, "cap_usd": 5000.0}, {"at": "now", "host": HOST, "cap_usd": 5000.0, "mac": "0" * 64}])
def test_a_hand_written_armed_never_arms_on_a_config_saved_with_arm_signed_false(world, monkeypatch, rec):
    """The reviewer's probe (review of #640), before any Go live: the owner's config.json holds arm_signed and flatten_keeps_stops as
    false, as the app's saves left it. A hand-written ARMED armed the loop and one_pass traded the book; it must never count."""
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    M._save(M.CONFIG, {**M._load(M.CONFIG), "arm_signed": False, "flatten_keeps_stops": False})
    M.ARMED.write_text(json.dumps(rec), encoding="utf-8")
    assert M.armed() is None
    out = M.one_pass(env=env_ok(), post=world.post)
    assert out["status"] == "off" and world.sent == [] and world.actions == []


def test_go_live_refuses_and_keeps_config_when_config_json_cannot_be_read(world, monkeypatch):
    """Go live never replaces an unreadable config.json with the two keys it turns on."""
    ready(world, monkeypatch)
    M.ARMED.unlink()
    monkeypatch.setattr(M, "_load", lambda p, _real=M._load: {} if M.Path(p) == M.CONFIG else _real(p))
    before = M.CONFIG.read_bytes()
    with pytest.raises(ValueError, match="could not be read"):
        M.arm(M.arm_phrase(), check=GREEN)
    assert M.CONFIG.read_bytes() == before and not M.ARMED.exists()


def test_set_config_writes_only_the_keys_it_sets_or_the_file_holds(tmp_path):
    """Review of #640: set_config wrote {**DEFAULTS, **file}, freezing every default of the day into config.json."""
    p = tmp_path / "config.json"
    M._save(p, {"cap_usd": 5000.0})
    out = M.set_config({"exch_stops": True}, path=p)
    assert M._load(p) == {"cap_usd": 5000.0, "exch_stops": True}
    assert out["arm_signed"] is True and out["flatten_keeps_stops"] is True     # the merged view still carries the defaults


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
