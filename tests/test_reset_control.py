"""The owner's Reset control (2026-11-18): resets of the testnet count used to be hand edits of state/app/desk.json."""
from __future__ import annotations

import json

import pytest

from apex.app import controls as C
from apex.app import data as D
from apex.app import trading as T


@pytest.fixture
def app_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "APP", tmp_path)
    monkeypatch.setattr(C, "AUDIT", tmp_path / "audit.jsonl")
    (tmp_path / "desk.json").write_text(json.dumps({"testnet_since": "2026-11-17T09:42:49Z", "testnet_baseline_equity": 202316.21}), encoding="utf-8")
    return tmp_path


REC = {"testnet_since": "2026-11-18T05:00:00Z", "testnet_baseline_equity": 200000.0, "testnet_baseline_positions": {"BTC": [0.1, 90000.0]},
       "testnet_baseline_shadow": {"runner": "stack_combo", "value": 12.5}, "testnet_baseline_shadow_note": "read now",
       "previous_resets": [{"testnet_since": "2026-11-17T09:42:49Z", "testnet_baseline_equity": 202316.21}]}


def test_the_reset_needs_the_typed_phrase_and_writes_exactly_the_record(app_dir, monkeypatch):
    monkeypatch.setattr(T, "reset_record", lambda: dict(REC))
    cleared = []
    monkeypatch.setattr(D.CACHE, "clear", lambda: cleared.append(1))
    before = (app_dir / "desk.json").read_text(encoding="utf-8")
    r = C.execute("testnet.reset", {}, client="owner")
    assert not r["ok"] and r["need_confirm"] == "RESET TESTNET" and (app_dir / "desk.json").read_text(encoding="utf-8") == before
    r = C.execute("testnet.reset", {"confirm": "reset testnet"}, client="owner")
    assert not r["ok"] and (app_dir / "desk.json").read_text(encoding="utf-8") == before
    r = C.execute("testnet.reset", {"confirm": "RESET TESTNET"}, client="owner")
    assert r["ok"] and r["level"] == "danger"
    assert json.loads((app_dir / "desk.json").read_text(encoding="utf-8")) == REC and cleared == [1]
    assert not list(app_dir.glob("desk.json.*"))                                 # written whole, no temp file left beside it
    lines = [json.loads(l) for l in (app_dir / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [l["action"] for l in lines].count("testnet.reset") == 3 and lines[-1]["ok"] is True


def test_a_reset_that_cannot_read_the_balance_writes_nothing(app_dir, monkeypatch):
    def unreadable():
        raise ValueError("the account balance could not be read (ConnectionError): the reset was not recorded; try again")
    monkeypatch.setattr(T, "reset_record", unreadable)
    before = (app_dir / "desk.json").read_text(encoding="utf-8")
    r = C.execute("testnet.reset", {"confirm": "RESET TESTNET"}, client="owner")
    assert not r["ok"] and "could not be read" in r["error"] and (app_dir / "desk.json").read_text(encoding="utf-8") == before


def test_the_reset_touches_no_trading_state(app_dir, monkeypatch, tmp_path):
    """Only desk.json (and the audit line) may change: not risk.json, the loops' flags, the strategies' records."""
    monkeypatch.setattr(T, "reset_record", lambda: dict(REC))
    seen = []
    real = C._atomic_write
    monkeypatch.setattr(C, "_atomic_write", lambda p, body: seen.append(p) or real(p, body))
    assert C.execute("testnet.reset", {"confirm": "RESET TESTNET"}, client="owner")["ok"]
    assert seen == [app_dir / "desk.json"]


def test_a_reset_refuses_when_the_old_record_cannot_be_read(app_dir, monkeypatch):
    """Review, 2026-11-18: an unreadable desk.json read as {} and the reset silently dropped previous_resets."""
    (app_dir / "desk.json").write_text("{ half written", encoding="utf-8")
    monkeypatch.setattr(T.D, "testnet_address", lambda: "0x" + "a" * 40)
    monkeypatch.setattr(T, "account_state", lambda *a, **k: {"equity_ok": True, "equity": 1000.0, "positions": []})
    with pytest.raises(ValueError, match="cannot be read"):
        T.reset_record(now=1_800_000_000_000, info=lambda b: {}, mids_fn=lambda: {})
    assert (app_dir / "desk.json").read_text(encoding="utf-8") == "{ half written"


def test_the_audit_never_holds_the_alert_topic(app_dir, monkeypatch):
    monkeypatch.setitem(C.ACTIONS, "test.topic", {"fn": lambda p: {"note": "made", "topic": "apex-secret-topic"}, "level": lambda p: C.SAFE, "confirm": None})
    r = C.execute("test.topic", {}, client="owner")
    assert r["result"]["topic"] == "apex-secret-topic"                             # the owner sees it once, to subscribe
    assert "apex-secret-topic" not in (app_dir / "audit.jsonl").read_text(encoding="utf-8")
