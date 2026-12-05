"""R-247 and R-170 (independent audit 2026-12-05, GPTBLIND-3 and OMS-A-2), on the real one_pass and the repo's fake exchange
(test_mainnet_e2e.World), exch_stops on with one of this machine's protective stops resting per position.

R-247: a Hyperliquid account answer missing szi, totalMarginUsed or the assetPositions list was read as a FLAT account, so the pass
opened on top of the hidden legs, cancelled their stops, and a FLATTEN found nothing to close. Now it is a partial answer: the pass holds
(nothing sent, nothing cancelled, still armed, FLATTEN kept for the next good read); a partial builder-dex answer is that dex unread.
R-170: a run.ps1 that could not be read for a moment (a Windows lock) or was emptied disarmed the loop with positions open, and a deleted
run.ps1 disarmed it with a FLATTEN pending, unsent. Now unreadable/emptied is soft (held, armed, nothing opens), and while the book is
being closed the launcher is not an identity line (the closes go, close-only). The tests marked old-fail fail on the code before the fix."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from apex.live import exch_stops as xs
from apex.live import mainnet as M
from apex.live import oms_switches as sw
from tests.test_mainnet_e2e import ADDR, AGENT_KEY, HOST, Resp, ready, world  # noqa: F401

ENV = {"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": AGENT_KEY, "APEX_HOST_ID": HOST}
POS = {"BTC": 0.01, "ETH": -0.3}


def armed_book(w, monkeypatch, flatten=False):
    ready(w, monkeypatch)
    c = json.loads(M.CONFIG.read_text())
    c["exch_stops"] = True
    M.CONFIG.write_text(json.dumps(c))
    real = M.make_exchange
    monkeypatch.setattr(M, "make_exchange", lambda a, k, **kw: real(a, k, factory=lambda cfg: w))
    w.pos = dict(POS)
    w.stop_rows = [{"info": {"coin": "BTC", "cloid": xs.stop_cloid("BTC", -1, 0.01, 80000.0, host=HOST), "side": "A", "sz": "0.01", "triggerPx": "80000"}},
                   {"info": {"coin": "ETH", "cloid": xs.stop_cloid("ETH", 1, 0.3, 3600.0, host=HOST), "side": "B", "sz": "0.3", "triggerPx": "3600"}}]
    w.cancelled = []
    w.fetch_open_orders = lambda *a, **k: [] if (len(a) > 3 and a[3]) else list(w.stop_rows)

    def cancel_orders(ids, sym, params):
        w.cancelled.append((sym, list(params["clientOrderId"])))
        w.stop_rows = [r for r in w.stop_rows if r["info"]["cloid"] not in params["clientOrderId"]]
    w.cancel_orders = cancel_orders
    if flatten:
        M.FLATTEN.write_text("owner", encoding="utf-8")


def partial(w, cut, dex=False):
    """w.post, with the (main or builder-dex) clearinghouseState answer cut by cut(answer) -> answer."""
    def post(url, json=None, timeout=None):
        r = w.post(url, json=json, timeout=timeout)
        if json.get("type") == "clearinghouseState" and bool(json.get("dex")) == dex:
            return Resp(cut(r.json()))
        return r
    return post


def _no_szi(a):
    for p in a["assetPositions"]:
        p["position"].pop("szi")
    return a


def _empty_szi(a):
    for p in a["assetPositions"]:
        p["position"]["szi"] = ""
    return a


def _no_margin_used(a):
    a["marginSummary"].pop("totalMarginUsed")
    return a


def _no_rows(a):
    a.pop("assetPositions")
    return a


CUTS = {"no_szi": _no_szi, "empty_szi": _empty_szi, "no_margin_used": _no_margin_used, "no_assetPositions": _no_rows,
        "finder": lambda a: _no_margin_used(_no_szi(a))}


# ------------------------------------------------------------------------------------------------ R-247: account_read itself
@pytest.mark.parametrize("cut", sorted(CUTS))
@pytest.mark.parametrize("partial_read", [True, False])
def test_a_partial_main_account_answer_is_refused_never_read_as_flat(world, cut, partial_read, monkeypatch):
    monkeypatch.setattr(sw, "PARTIAL_ACCOUNT_READ", partial_read)
    world.pos = dict(POS)
    assert M.account_read(ADDR, world.post)["positions"] == POS                     # control: the full answer is read
    with pytest.raises(RuntimeError, match="totalMarginUsed|szi|assetPositions"):
        M.account_read(ADDR, partial(world, CUTS[cut]))


@pytest.mark.parametrize("cut", sorted(CUTS))
@pytest.mark.parametrize("partial_read", [True, False])
def test_a_partial_builder_dex_answer_is_refused_never_read_as_flat(world, cut, partial_read, monkeypatch):
    """An answer that came is read in full or raised, as a NaN in it always was; only a read that failed is "unread" (PARTIAL_ACCOUNT_READ)."""
    def with_leg(a):
        a["assetPositions"] = [{"position": {"coin": "xyz:NVDA", "szi": "2"}}]
        return CUTS[cut](a)
    monkeypatch.setattr(sw, "PARTIAL_ACCOUNT_READ", partial_read)
    assert M.account_read(ADDR, partial(world, lambda a: {**a, "assetPositions": [{"position": {"coin": "xyz:NVDA", "szi": "2"}}]},
                                        dex=True))["positions"]["xyz:NVDA"] == 2.0     # control
    with pytest.raises(RuntimeError, match="totalMarginUsed|szi|assetPositions"):
        M.account_read(ADDR, partial(world, with_leg, dex=True))


@pytest.mark.parametrize("answer", [None, [], "nope"])
def test_a_builder_dex_answer_that_is_no_object_is_unread_not_a_whole_loop_hold(world, answer, monkeypatch):
    """#660 review P2: null/non-object from the builder dex marks only that dex unread (partial reads on); the main book is read."""
    monkeypatch.setattr(sw, "PARTIAL_ACCOUNT_READ", True)
    world.pos = dict(POS)
    out = M.account_read(ADDR, partial(world, lambda a: answer, dex=True))
    assert "builder_dex" in out.get("unread", []) and out["positions"] == POS


# ------------------------------------------------------------------------------------------------ R-247: the armed loop (old-fail)
@pytest.mark.parametrize("cut", sorted(CUTS))
def test_a_partial_answer_on_an_open_book_holds_sends_nothing_and_keeps_stops(world, monkeypatch, cut):
    armed_book(world, monkeypatch)
    out = M.one_pass(env=ENV, post=partial(world, CUTS[cut]))
    assert out["status"] == "held" and M.armed(), out
    assert world.sent == [] and world.cancelled == [] and world.pos == POS and len(world.stop_rows) == 2


def test_a_partial_answer_never_consumes_a_pending_flatten_which_closes_at_the_next_good_read(world, monkeypatch):
    armed_book(world, monkeypatch, flatten=True)
    out = M.one_pass(env=ENV, post=partial(world, CUTS["finder"]))
    assert out["status"] == "held" and M.armed() and M.FLATTEN.exists() and world.sent == [] and world.cancelled == []
    out = M.one_pass(env=ENV, post=world.post)
    assert out["status"] == "flattened" and world.pos == {} and all(s["reduce"] for s in world.sent)


# ------------------------------------------------------------------------------------------------ R-170: the launcher (old-fail)
def _locked_once(monkeypatch):
    real_read, n = Path.read_bytes, {"left": 1}

    def flaky(self):
        if self.name == "run.ps1" and n["left"] > 0:
            n["left"] -= 1
            raise PermissionError(13, "The process cannot access the file because it is being used by another process")
        return real_read(self)
    monkeypatch.setattr(Path, "read_bytes", flaky)


def test_a_launcher_locked_for_a_moment_holds_armed_and_opens_nothing(world, monkeypatch):
    armed_book(world, monkeypatch)
    _locked_once(monkeypatch)
    out = M.one_pass(env=ENV, post=world.post)
    assert out["status"] != "disarmed" and M.armed(), out
    assert not [s for s in world.sent if not s["reduce"]] and world.cancelled == [] and world.pos == POS
    out2 = M.one_pass(env=ENV, post=world.post)                  # readable again: the loop carries on, still armed
    assert out2["status"] != "disarmed" and M.armed() and world.cancelled == []


def test_an_emptied_launcher_with_positions_open_holds_and_never_disarms(world, monkeypatch):
    armed_book(world, monkeypatch)
    M.LAUNCHER.write_text("", encoding="utf-8")
    out = M.one_pass(env=ENV, post=world.post)
    assert out["status"] != "disarmed" and M.armed(), out
    assert not [s for s in world.sent if not s["reduce"]] and world.cancelled == [] and world.pos == POS


def test_a_deleted_launcher_with_a_flatten_pending_still_sends_the_closes(world, monkeypatch):
    armed_book(world, monkeypatch, flatten=True)
    M.LAUNCHER.unlink()
    out = M.one_pass(env=ENV, post=world.post)
    assert out["status"] == "flattened" and world.pos == {}, out
    assert world.sent and all(s["reduce"] for s in world.sent)
    assert out.get("disarmed_after_flatten") and M.armed() is None    # the book is flat now: the broken launcher then disarms, as before


def test_the_launcher_item_is_soft_only_for_a_passing_failure_and_arming_still_refuses(world, monkeypatch):
    ready(world, monkeypatch)
    M.LAUNCHER.write_text("", encoding="utf-8")
    item = next(i for i in M.readiness(post=world.post)["items"] if i["key"] == "launcher")
    assert not item["ok"] and M.is_soft(item) and item["detail"] == M.LAUNCHER_EMPTY
    M.LAUNCHER.write_text("$env:HL_MAINNET_AGENT_KEY = \"0xYOUR_API_WALLET_PRIVATE_KEY\"\n", encoding="utf-8")
    item = next(i for i in M.readiness(post=world.post)["items"] if i["key"] == "launcher")
    assert not item["ok"] and not M.is_soft(item)                # an unfilled template stays a hard identity failure
    with pytest.raises(ValueError, match="not ready"):
        M.LAUNCHER.write_text("", encoding="utf-8")
        M.arm(M.arm_phrase(M.config()), post=world.post)


def test_an_unfilled_launcher_with_positions_open_and_nothing_closing_still_disarms_with_stops_kept(world, monkeypatch):
    armed_book(world, monkeypatch)
    M.LAUNCHER.write_text("$env:HL_MAINNET_AGENT_KEY = \"0xYOUR_API_WALLET_PRIVATE_KEY\"\n", encoding="utf-8")
    out = M.one_pass(env=ENV, post=world.post)
    assert out["status"] == "disarmed" and M.armed() is None and world.sent == [] and world.cancelled == []
