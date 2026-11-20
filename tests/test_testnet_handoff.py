"""A leg the account closes so the paper shadow can carry it (no testnet book, an isolated-only market, testnet funding) must reach the
shadow at the next pass, not at the next pass that happens to trade (finding 6, 2026-11-18); and a dust position left in a market with no
book must not keep that market's leg off both books (finding 5: SPX, $0.37 on the account, its ~$5k short held nowhere).
Stand-in exchange and info endpoint only: nothing here reaches a network."""
import json

import pytest

from apex.live import hl_core_exec as hx
from apex.live import stack_exec as s
from apex.live import stack_testnet as tn
from tests import test_stack_exec as X
from tests.test_stack_exec import _no_venue_meta  # noqa: F401


def go(tmp_path, ex, now, force=False):
    t = tmp_path / "targets.json"
    t.write_text(json.dumps(X.BASE), encoding="utf-8")
    kw = {"state": tmp_path / "stack_c", "targets_path": t, "extras": lambda n: ({"xyz:AAA": 0.1}, [])}
    if force:
        kw["force"] = True
    return tn.run_testnet("stack_c", kw, s.run, now=now, env=X.KEYS, post=X.fake_info(ex), exchange=ex, mids_fn=lambda: X.MIDS,
                          rates_fn=lambda: {c: 0.0 for c in X.MIDS})


def shadow_qty(tmp_path):
    p = tmp_path / "stack_c" / "testnet" / "shadow" / "paper_venue.json"
    return json.loads(p.read_text(encoding="utf-8"))["qty"] if p.exists() else {}


def test_a_leg_closed_on_the_account_for_the_shadow_is_opened_there_at_the_next_pass(tmp_path):
    ex = X.FakeEx()
    go(tmp_path, ex, X.SAT)
    assert ex.pos["ETH"] < 0
    t = tmp_path / "stack_c" / "testnet"
    hx._save(t / tn.NO_BOOK, {"ETH": X.SAT.isoformat()})                         # an order of ETH's found nobody
    r = go(tmp_path, ex, X.SAT + X.HOUR, force=True)                               # held for real: closed, the shadow takes it next
    assert not ex.pos.get("ETH") and "ETH" not in shadow_qty(tmp_path)
    r = go(tmp_path, ex, X.SAT + 2 * X.HOUR)                                       # nothing else would trade this hour
    assert r["status"] == "traded" and r["testnet"]["handed_to_shadow"] == ["ETH"]
    assert shadow_qty(tmp_path)["ETH"] == pytest.approx(-0.2 * r["equity"] / X.MIDS["ETH"], rel=0.02)
    assert go(tmp_path, ex, X.SAT + 3 * X.HOUR)["status"] == "watched"            # once


def test_dust_left_in_a_market_with_no_book_does_not_keep_its_leg_off_both_books(tmp_path):
    ex = X.FakeEx()
    go(tmp_path, ex, X.SAT)
    t = tmp_path / "stack_c" / "testnet"
    owned = hx._load(t / tn.OWNED)
    ex.pos["ETH"] = owned["perp"]["ETH"] = -0.5                                    # $5.50 left of the short: under the $10 minimum
    hx._save(t / tn.OWNED, owned)
    hx._save(t / tn.NO_BOOK, {"ETH": X.SAT.isoformat()})                         # and nobody on its book
    r = go(tmp_path, ex, X.SAT + X.HOUR, force=True)
    assert ex.pos["ETH"] == -0.5                                                   # the dust is left alone, as before
    assert "ETH" in r["testnet"]["shadow_legs"]                                    # the leg is carried by the shadow instead of by nobody
    assert shadow_qty(tmp_path)["ETH"] == pytest.approx(-0.2 * r["equity"] / X.MIDS["ETH"] + 0.5, rel=0.02)
    _, pos = tn.open_venue("stack_c", t, X.SAT + 2 * X.HOUR, X.KEYS, X.fake_info(ex), ex, lambda: X.MIDS, lambda: {})[0].account()
    assert pos["ETH"] == pytest.approx(-0.2 * r["equity"] / X.MIDS["ETH"], rel=0.02)    # the runner sees one leg: dust and shadow together


def test_a_real_position_over_the_minimum_is_never_moved(tmp_path):
    ex = X.FakeEx()
    go(tmp_path, ex, X.SAT)
    hx._save(tmp_path / "stack_c" / "testnet" / tn.NO_BOOK, {"ETH": X.SAT.isoformat()})
    v, _ = tn.open_venue("stack_c", tmp_path / "stack_c" / "testnet", X.SAT + X.HOUR, X.KEYS, X.fake_info(ex), ex, lambda: X.MIDS, lambda: {})
    assert v.real_coin("ETH") and "ETH" not in v.dropped


def test_a_market_left_as_dust_is_handed_to_the_shadow_at_the_next_pass_without_waiting_for_a_trade(tmp_path):
    ex = X.FakeEx()
    go(tmp_path, ex, X.SAT)
    t = tmp_path / "stack_c" / "testnet"
    hx._save(t / tn.HANDOFF, {"coins": ["ETH"]})                                  # zeroed last pass while held, and only dust is left
    owned = hx._load(t / tn.OWNED)
    ex.pos["ETH"] = owned["perp"]["ETH"] = -0.5
    hx._save(t / tn.OWNED, owned)
    hx._save(t / tn.NO_BOOK, {"ETH": X.SAT.isoformat()})
    r = go(tmp_path, ex, X.SAT + X.HOUR)
    assert r["status"] == "traded" and r["testnet"]["handed_to_shadow"] == ["ETH"] and shadow_qty(tmp_path)["ETH"] < 0


def _split(tmp_path, ex, q_account=-3.0):
    """ETH carried by the shadow while the account still holds part of it, over the minimum (MON, PAXG, FARTCOIN on 2026-11-19)."""
    go(tmp_path, ex, X.SAT)
    t = tmp_path / "stack_c" / "testnet"
    p = t / "shadow" / "paper_venue.json"
    sh = json.loads(p.read_text(encoding="utf-8"))
    total = ex.pos["ETH"]
    sh["qty"]["ETH"] = total - q_account
    sh.setdefault("px", {})["ETH"] = X.MIDS["ETH"]
    p.write_text(json.dumps(sh), encoding="utf-8")
    owned = hx._load(t / tn.OWNED)
    ex.pos["ETH"] = owned["perp"]["ETH"] = q_account
    hx._save(t / tn.OWNED, owned)
    return t, total


def test_without_the_switch_the_accounts_part_of_a_shadow_market_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(tn, "SWEEP_SWITCH", tmp_path / "SWEEP_SPLIT")
    ex = X.FakeEx()
    t, _ = _split(tmp_path, ex)
    r = go(tmp_path, ex, X.SAT + X.HOUR, force=True)
    assert ex.pos["ETH"] == -3.0 and "swept" not in r["testnet"]


def test_with_the_switch_the_accounts_part_is_closed_and_the_shadow_carries_the_whole_leg_next_pass(tmp_path, monkeypatch):
    sw = tmp_path / "SWEEP_SPLIT"
    sw.write_text("owner go", encoding="utf-8")
    monkeypatch.setattr(tn, "SWEEP_SWITCH", sw)
    ex = X.FakeEx()
    t, total = _split(tmp_path, ex)
    r = go(tmp_path, ex, X.SAT + X.HOUR)
    assert not ex.pos.get("ETH") and r["testnet"]["swept"]["ETH"]["ok"]
    assert "ETH" in (hx._load(t / tn.HANDOFF).get("split") or [])
    r = go(tmp_path, ex, X.SAT + 2 * X.HOUR)
    assert r["status"] == "traded" and not ex.pos.get("ETH")
    assert shadow_qty(tmp_path)["ETH"] == pytest.approx(-0.2 * r["equity"] / X.MIDS["ETH"], rel=0.03)
    assert "swept" not in r["testnet"]                                             # nothing left to sweep


def test_a_real_leg_and_dust_are_never_swept(tmp_path, monkeypatch):
    sw = tmp_path / "SWEEP_SPLIT"
    sw.write_text("owner go", encoding="utf-8")
    monkeypatch.setattr(tn, "SWEEP_SWITCH", sw)
    ex = X.FakeEx()
    go(tmp_path, ex, X.SAT)
    held = dict(ex.pos)
    r = go(tmp_path, ex, X.SAT + X.HOUR, force=True)
    assert "swept" not in r["testnet"] and ex.pos.get("BTC") == pytest.approx(held.get("BTC"), rel=0.05)
    ex2 = X.FakeEx()
    (tmp_path / "b").mkdir()
    _split(tmp_path / "b", ex2, q_account=-0.5)                                     # $5 of ETH: dust, left as before
    r2 = go(tmp_path / "b", ex2, X.SAT + X.HOUR)
    assert ex2.pos["ETH"] == -0.5 and "swept" not in r2["testnet"]


def test_a_pass_that_could_not_reach_the_venue_is_retried_soon_and_a_refusal_is_not():
    assert tn.network_fallback({"status": "fallback_paper", "reason": "TESTNET NOT STARTED, paper only: RuntimeError: refusing to start: "
                                                                    "could not read the account's margin mode (ConnectionError)"})
    assert tn.network_fallback({"status": "fallback_paper", "reason": "TESTNET NOT STARTED, paper only: RequestTimeout: hyperliquid POST"})
    assert not tn.network_fallback({"status": "fallback_paper", "reason": "TESTNET NOT STARTED, paper only: RuntimeError: refusing to start: "
                                                                        "account mode 'portfolioMargin'"})
    assert not tn.network_fallback({"status": "refused", "reason": "ConnectionError"})
    assert tn.NET_RETRY_S * tn.NET_RETRIES < 3600


def test_a_pass_that_found_the_runner_lock_held_is_tried_again_in_minutes(monkeypatch):
    from apex.live import stack_exec as se
    from apex import singleton
    calls, sleeps = [], []

    def one_pass(**k):
        calls.append(1)
        if len(calls) == 1:
            raise se.Locked("state/hl_core_exec/.lock is held by 46200")
        if len(calls) == 3:
            raise SystemExit(0)
        return {"status": "traded"}
    monkeypatch.setattr(tn, "one_pass", one_pass)
    monkeypatch.setattr(tn.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(singleton, "hold_or_exit", lambda name: None)
    monkeypatch.setattr("apex.alert_config.beat", lambda name: "off")
    monkeypatch.setattr("apex.runtime_release.record", lambda *a, **k: None)
    with pytest.raises(SystemExit):
        tn.main(["--loop"])
    # retried after 5 min, not at the next hour; within NET_RETRY_S + 60 of the hour's slot the loop sleeps to that slot instead (it failed
    # on the PC at 11:2x UTC, 2026-11-20: 301.9 s to the slot)
    assert (sleeps[0] == tn.NET_RETRY_S or sleeps[0] <= tn.NET_RETRY_S + 60) and len(calls) == 3
