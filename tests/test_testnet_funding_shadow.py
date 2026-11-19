"""Legs that pay the testnet's own funding (2026-11-18: -$479 in nine hours where mainnet's rates on the same positions came to about +$4).
Behind the owner's switch file state/testnet/FUNDING_SHADOW (NEEDS OWNER GO) such a leg is moved to the paper shadow, the path a market
with no book takes, and kept there; its target is untouched. Stand-in exchange and info endpoint only: nothing here reaches a network."""
import json

import pytest

from apex.live import stack_exec as s
from apex.live import stack_testnet as tn
from tests import test_stack_exec as X
from tests.test_stack_exec import _no_venue_meta  # noqa: F401  (margin modes, USDC rates and the lock kept off the network and the PC)


def post_with(ex, reads):
    """fake_info, plus the testnet's metaAndAssetCtxs from ex.tn_funding; each read is counted in reads."""
    base = X.fake_info(ex)

    def post(url, json, timeout):
        if json["type"] == "metaAndAssetCtxs":
            reads.append(1)
            f = getattr(ex, "tn_funding", {})
            names = sorted(set(X.TN_MIDS) | set(f))
            return X.Resp([{"universe": [{"name": n} for n in names]}, [{"funding": str(f.get(n, 0.0))} for n in names]])
        return base(url, json, timeout)
    return post


def go(tmp_path, ex, now, reads, force=False):
    t = tmp_path / "targets.json"
    t.write_text(json.dumps(X.BASE), encoding="utf-8")
    kw = {"state": tmp_path / "stack_c", "targets_path": t, "extras": lambda n: ({"xyz:AAA": 0.1}, [])}
    if force:
        kw["force"] = True
    return tn.run_testnet("stack_c", kw, s.run, now=now, env=X.KEYS, post=post_with(ex, reads), exchange=ex, mids_fn=lambda: X.MIDS,
                          rates_fn=lambda: {c: 0.0 for c in X.MIDS})


def shadow_qty(tmp_path):
    p = tmp_path / "stack_c" / "testnet" / "shadow" / "paper_venue.json"
    return json.loads(p.read_text(encoding="utf-8"))["qty"] if p.exists() else {}


def test_without_the_switch_no_testnet_funding_is_read_and_nothing_moves(tmp_path):
    ex, reads = X.FakeEx(), []
    go(tmp_path, ex, X.SAT, reads)
    ex.tn_funding = {"ETH": -0.0015}                                               # the short pays 0.15 %/h on the testnet
    for h in range(1, 4):
        go(tmp_path, ex, X.SAT + h * X.HOUR, reads)
    assert reads == [] and ex.pos["ETH"] < 0 and "ETH" not in shadow_qty(tmp_path)


def test_with_the_switch_a_leg_paying_testnet_funding_two_hours_running_moves_to_the_shadow_at_its_weight(tmp_path, monkeypatch):
    tn.FUNDING_SWITCH.write_text("", encoding="utf-8")
    ex, reads = X.FakeEx(), []
    go(tmp_path, ex, X.SAT, reads)
    eth = ex.pos["ETH"]
    assert eth < 0
    ex.tn_funding = {"ETH": -0.0015, "BTC": -0.0015}                               # against the ETH short; the BTC long receives it
    r = go(tmp_path, ex, X.SAT + X.HOUR, reads)                                    # one print is not two
    assert r["status"] == "watched" and ex.pos["ETH"] == eth and r["testnet"]["testnet_funding"]["moved_now"] == []
    r = go(tmp_path, ex, X.SAT + 2 * X.HOUR, reads)                                # the second: closed on the account in this pass
    assert r["testnet"]["testnet_funding"]["moved_now"] == ["ETH"] and not ex.pos.get("ETH") and ex.pos["BTC"] > 0
    r = go(tmp_path, ex, X.SAT + 3 * X.HOUR, reads)                                # and carried by the shadow from the next, at once
    sh = shadow_qty(tmp_path)
    assert r["status"] == "traded" and sh["ETH"] == pytest.approx(-0.2 * r["equity"] / X.MIDS["ETH"], rel=0.02)
    assert "ETH" in r["testnet"]["shadow_legs"] and "ETH" not in r["testnet"]["real_legs"] and not ex.pos.get("ETH")
    assert reads and len(reads) == 4


def test_a_print_under_the_rate_starts_the_count_again_and_the_hedge_never_moves(tmp_path, monkeypatch):
    monkeypatch.setattr(tn, "PAPER_ON_TESTNET", frozenset())                       # HYPE's perp leg real, so it is held and has prints
    tn.FUNDING_SWITCH.write_text("", encoding="utf-8")
    ex, reads = X.FakeEx(), []
    go(tmp_path, ex, X.SAT, reads)
    assert ex.pos["HYPE"] < 0
    for h, r in ((1, -0.0015), (2, -0.0005), (3, -0.0015)):
        ex.tn_funding = {"ETH": r, "HYPE": -0.01}
        out = go(tmp_path, ex, X.SAT + h * X.HOUR, reads)
        assert out["testnet"]["testnet_funding"]["moved_now"] == []
    assert ex.pos["ETH"] < 0 and ex.pos["HYPE"] < 0


def test_a_shadow_leg_is_not_readmitted_while_held_out_or_while_the_testnet_still_charges_its_side(tmp_path, monkeypatch):
    monkeypatch.setattr(s, "margin_modes", lambda *a, **k: {c: {"mode": "cross", "lev": 10, "delisted": False} for c in X.MIDS})
    monkeypatch.setitem(X.TN_MIDS, "ETH", 10.1)                                    # within READMIT_GAP of mainnet's 10, so readmit() would take it
    tn.FUNDING_SWITCH.write_text("", encoding="utf-8")
    ex, reads = X.FakeEx(), []
    go(tmp_path, ex, X.SAT, reads)
    ex.tn_funding = {"ETH": -0.0015}
    for h in (1, 2, 3):
        go(tmp_path, ex, X.SAT + h * X.HOUR, reads)
    assert shadow_qty(tmp_path).get("ETH", 0.0) < 0 and not ex.pos.get("ETH")
    r = go(tmp_path, ex, X.SAT + 5 * X.HOUR, reads)                                # a deep book would readmit it: held out instead
    assert "ETH" not in (r["testnet"].get("returned") or []) and not ex.pos.get("ETH")
    r = go(tmp_path, ex, X.SAT + 30 * X.HOUR, reads)                               # past the hold, the testnet still charges the short
    assert "ETH" not in (r["testnet"].get("returned") or []) and not ex.pos.get("ETH")
    ex.tn_funding = {"ETH": 0.0}
    r = go(tmp_path, ex, X.SAT + 31 * X.HOUR, reads)                               # calm again: back to the account, as any shadow leg
    assert "ETH" in r["testnet"]["returned"] and ex.pos.get("ETH", 0.0) < 0


def test_when_the_testnet_funding_cannot_be_read_every_leg_moved_for_it_stays_on_the_shadow(tmp_path, monkeypatch):
    """Review of 2026-11-18: an unread funding counted as 0 %/h, so a leg past its 24-hour hold was readmitted blind."""
    monkeypatch.setattr(s, "margin_modes", lambda *a, **k: {c: {"mode": "cross", "lev": 10, "delisted": False} for c in X.MIDS})
    monkeypatch.setitem(X.TN_MIDS, "ETH", 10.1)
    tn.FUNDING_SWITCH.write_text("", encoding="utf-8")
    ex, reads = X.FakeEx(), []
    go(tmp_path, ex, X.SAT, reads)
    ex.tn_funding = {"ETH": -0.0015}
    for h in (1, 2, 3):
        go(tmp_path, ex, X.SAT + h * X.HOUR, reads)
    assert shadow_qty(tmp_path).get("ETH", 0.0) < 0

    def broken(ex, reads):
        base = post_with(ex, reads)

        def post(url, json, timeout):
            if json["type"] == "metaAndAssetCtxs":
                raise X.requests.ConnectionError("no answer")
            return base(url, json, timeout)
        return post
    t = tmp_path / "targets.json"
    kw = {"state": tmp_path / "stack_c", "targets_path": t, "extras": lambda n: ({"xyz:AAA": 0.1}, [])}
    r = tn.run_testnet("stack_c", kw, s.run, now=X.SAT + 30 * X.HOUR, env=X.KEYS, post=broken(ex, reads), exchange=ex,
                       mids_fn=lambda: X.MIDS, rates_fn=lambda: {c: 0.0 for c in X.MIDS})
    assert "ETH" not in (r["testnet"].get("returned") or []) and not ex.pos.get("ETH") and "error" in r["testnet"]["testnet_funding"]
    ex.tn_funding = {"ETH": 0.0}
    r = go(tmp_path, ex, X.SAT + 31 * X.HOUR, reads)                               # read again and calm: back, and its mark is gone
    assert "ETH" in r["testnet"]["returned"]
    assert "ETH" not in json.loads((tmp_path / "stack_c" / "testnet" / tn.TN_FUNDING).read_text(encoding="utf-8"))["moved"]
