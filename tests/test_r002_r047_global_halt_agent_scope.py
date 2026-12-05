"""R-002 and R-047 (independent audit 2026-12-05, CEIL-5, DAY2-9, CEIL-1), on the real one_pass, MainnetVenue and signer over the repo's
fake exchange (test_mainnet_e2e.World). No network. Each test fails on the code before this.
- R-002: the deployed phone kill (/halt all) writes state/paper/GLOBAL_HALT. The mainnet loop never read it, so a phone halt left the funded
  book trading. It now counts as the loop's own HALT: nothing opens; the limits, a FLATTEN and the reductions still act. A path that
  cannot be looked at (a permission error) counts as present.
- R-047: an API wallet can trade the master and every sub-account. Readiness is red when the account names another API wallet or a
  sub-account the owner did not list (allowed_sub_accounts), and holds (never passes) when either list does not read."""
from __future__ import annotations

import json
import types
from pathlib import Path

import pytest

from apex.desk.execution import Order
from apex.live import mainnet as M
from tests.test_audit_exec import _stops_world
from tests.test_mainnet_e2e import ADDR, env_ok, ready, world  # noqa: F401  (world is a fixture)

pytestmark = pytest.mark.real_arm_defaults
GREEN = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "x"}]}      # noqa: E731
OTHER = "0x" + "d" * 40
SUB = "0x" + "e" * 40


def _armed(world, monkeypatch, stops=False):
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    if stops:
        M.set_config({"exch_stops": True})
        _stops_world(world)
    M.ARMED.unlink()
    M.arm(M.arm_phrase(), check=GREEN)


def _global_halt():
    M.GLOBAL_HALT.parent.mkdir(parents=True, exist_ok=True)
    M.GLOBAL_HALT.write_text("telegram /halt all\n", encoding="utf-8")


# ------------------------------------------------------------------------------------------------ R-002: the phone's GLOBAL_HALT
def test_global_halt_before_the_first_pass_opens_nothing(world, monkeypatch):
    _armed(world, monkeypatch)
    _global_halt()
    out = M.one_pass(env=env_ok(), post=world.post)
    assert out["full"] is False and "GLOBAL_HALT" in out["halt"] and world.sent == [] and world.pos == {} and M.armed()
    v = M.MainnetVenue(world, ADDR, 5000.0, world.post)
    assert v.openable() == set()
    f = v.submit(Order("BTC", 1, 0.001, False, 100000.0, "0x9"))
    assert not f.ok and "HALT" in f.error
    assert not any(i["ok"] for i in M.readiness(post=world.post, save=False)["items"] if i["key"] == "halt")


def test_global_halt_is_named_in_readiness_and_told_once(world, monkeypatch):
    """#665 review P2: the readiness line says which file holds the loop and how to lift it; the owner is told once, not every pass."""
    _armed(world, monkeypatch)
    _global_halt()
    told = []
    monkeypatch.setattr(M, "_alert", lambda msg: told.append(msg) or True)
    for _ in range(3):
        M.one_pass(env=env_ok(), post=world.post)
    assert sum("GLOBAL_HALT" in m for m in told) == 1, told
    halt = [i for i in M.readiness(post=world.post, save=False)["items"] if i["key"] == "halt"][0]
    assert not halt["ok"] and "state/paper/GLOBAL_HALT" in str(halt.get("detail", halt))


def test_global_halt_keeps_the_limits_and_a_flatten_still_closes_with_the_stops_resting(world, monkeypatch):
    _armed(world, monkeypatch, stops=True)
    M.one_pass(env=env_ok(), post=world.post)
    assert len(world.pos) == 3 and len(world.open) == 3
    _global_halt()
    n = len(world.sent)
    out = M.one_pass(env=env_ok(), post=world.post)                  # a full pass asked for: only the limits run
    assert out["full"] is False and "GLOBAL_HALT" in out["halt"] and world.sent[n:] == [] and len(world.open) == 3
    M.FLATTEN.write_text("x")
    out = M.one_pass(env=env_ok(), post=world.post, limits_only=True)
    assert out["status"] == "flattened" and world.pos == {} and len(world.sent) > n and all(s["reduce"] for s in world.sent[n:])


def test_an_unreadable_global_halt_counts_as_present(monkeypatch):
    def stat(p, *a, **k):
        if str(p).replace("\\", "/").endswith("paper/GLOBAL_HALT"):
            raise PermissionError(13, "denied")
        raise FileNotFoundError(2, "no such file")
    monkeypatch.setattr(M, "os", types.SimpleNamespace(stat=stat))
    assert M.halt_in_place() is True
    monkeypatch.setattr(M, "os", types.SimpleNamespace(stat=lambda p, *a, **k: (_ for _ in ()).throw(FileNotFoundError(2, "x"))))
    assert M.halt_in_place() is False


# ------------------------------------------------------------------------------------------------ R-047: other API wallets, sub-accounts
def _scope(world, monkeypatch, **cfg):
    ready(world, monkeypatch)
    if cfg:
        M._save(M.CONFIG, {**M._load(M.CONFIG), **cfg})
    r = M.readiness(post=world.post, save=False)
    return next(i for i in r["items"] if i["key"] == "agent_scope")


def test_the_configured_api_wallet_alone_and_no_sub_account_is_green(world, monkeypatch):
    assert _scope(world, monkeypatch)["ok"]


def test_another_api_wallet_on_the_account_is_red_and_arming_is_refused(world, monkeypatch):
    world.agents = world.agents + [{"address": OTHER, "name": "someone"}]
    i = _scope(world, monkeypatch)
    assert not i["ok"] and not M.is_soft(i) and "other API wallet" in i["detail"]
    M.ARMED.unlink()
    with pytest.raises(ValueError, match="other API wallet"):
        M.arm(M.arm_phrase(), post=world.post)


def test_a_sub_account_is_red_unless_the_owner_lists_it(world, monkeypatch):
    world.subs = [{"name": "side", "subAccountUser": SUB, "master": ADDR}]
    i = _scope(world, monkeypatch)
    assert not i["ok"] and not M.is_soft(i) and "sub-account" in i["detail"]
    assert _scope(world, monkeypatch, allowed_sub_accounts=[SUB.upper().replace("0X", "0x")])["ok"]
    bad = _scope(world, monkeypatch, allowed_sub_accounts="all")
    assert not bad["ok"] and not M.is_soft(bad)


@pytest.mark.parametrize("subs,agents", [(RuntimeError("timeout"), None), ({"oops": 1}, None), ([{"name": "no address"}], None),
                                         (None, [{"name": "no address"}]), (None, {"address": OTHER})])
def test_an_unreadable_agents_or_sub_accounts_answer_holds_and_never_passes(world, monkeypatch, subs, agents):
    world.subs = subs
    if agents is not None:
        world.agents = agents
    i = _scope(world, monkeypatch)
    assert not i["ok"] and M.is_soft(i) and "not verified" in i["detail"]


def test_an_extra_agent_disarms_a_flat_armed_loop(world, monkeypatch):
    _armed(world, monkeypatch)
    world.agents = world.agents + [{"address": OTHER, "name": "someone"}]
    out = M.one_pass(env=env_ok(), post=world.post)
    assert out["status"] == "disarmed" and "other API wallet" in out["reason"] and M.armed() is None and world.sent == []


def test_an_extra_agent_with_positions_open_is_close_only_with_the_stops_kept(world, monkeypatch):
    _armed(world, monkeypatch, stops=True)
    M.one_pass(env=env_ok(), post=world.post)
    assert len(world.pos) == 3 and len(world.open) == 3
    world.subs = [{"name": "side", "subAccountUser": SUB, "master": ADDR}]
    lr = M.BOOK / "last_run.json"                                    # the day's trade is due again, on new targets: a full pass would trade
    lr.write_text(json.dumps({**json.loads(lr.read_text()), "last_traded": "2000-01-01T00:00:00"}))
    tg = Path("state/fund/hl_shadow/stack_n_targets.json")
    tg.write_text(tg.read_text().replace('"SOL": 0.05', '"SOL": 0.0'))
    assert '"SOL": 0.0}' in tg.read_text()
    n = len(world.sent)
    out = M.one_pass(env=env_ok(), post=world.post)
    assert out["status"] != "disarmed" and M.armed() and world.sent[n:] == [] and len(world.open) == 3 and len(world.pos) == 3
    world.equity = 4400.0                                            # the limits still act: a 12 % fall closes the book
    assert M.one_pass(env=env_ok(), post=world.post, limits_only=True)["status"] == "flattened" and world.pos == {}


def test_an_unreadable_sub_accounts_answer_holds_the_armed_loop_and_a_flatten_still_closes(world, monkeypatch):
    _armed(world, monkeypatch)
    M.one_pass(env=env_ok(), post=world.post)
    assert len(world.pos) == 3
    world.subs = RuntimeError("timeout")
    n = len(world.sent)
    out = M.one_pass(env=env_ok(), post=world.post)
    assert out["status"] != "disarmed" and out.get("full") is not True and M.armed() and world.sent[n:] == []
    M.FLATTEN.write_text("x")
    assert M.one_pass(env=env_ok(), post=world.post, limits_only=True)["status"] == "flattened" and world.pos == {}
