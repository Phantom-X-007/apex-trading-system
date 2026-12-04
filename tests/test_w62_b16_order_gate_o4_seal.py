"""W62 B16 (W61_LIQ_LANE_B_GAPS B4): the order gate verifies the O4 writer's seal.

A sealed snapshot from apex.liq_desk.o4_alert_writer (#537) must match its `alert_sha256`, so editing a token out of a
live alert file cannot clear a veto. A failed seal is an invalid snapshot: opening orders are blocked with
APEX_MANIPULATION_ALERT_INVALID, reductions always pass. The bare {now_ms, o4_vetoed_tokens} form stays valid.
"""
from __future__ import annotations

import json
import random
from datetime import datetime, timezone
from pathlib import Path

import pytest

from apex.desk.execution import Order
from apex.desk.risk import RiskDecision
from apex.liq_desk import o4_alert_writer as w
from apex.live import order_gate as og

NOW_MS = w.FIXTURE_NOW_MS


def _gate(tmp_path: Path, ms: int, path: Path, **kw) -> og.OrderGate:
    now = datetime.fromtimestamp(ms / 1000, tz=timezone.utc).replace(tzinfo=None)
    return og.OrderGate(tmp_path / "gate", now, 1.0, 1000, 0.08, manipulation_alert_path=path, **kw)


def _sealed(tmp_path: Path, *, jelly_pump: bool = True) -> tuple[Path, dict]:
    res = w.run_o4_poll(watch=["BTC", "JELLY"], post=w.fixture_post(jelly_pump=jelly_pump), clock=w._fixture_clock(),
                        shadow_path=tmp_path / "alert.json", history_path=tmp_path / "hist.json",
                        status_path=tmp_path / "status.json", log_path=tmp_path / "log.jsonl")
    assert res["status"] == "OK"
    path = tmp_path / "alert.json"
    return path, json.loads(path.read_text(encoding="utf-8"))


def _rewrite(path: Path, doc: dict) -> None:
    path.write_text(json.dumps(doc), encoding="utf-8")


def test_writer_seal_verifies_in_the_gate(tmp_path):
    path, doc = _sealed(tmp_path)
    assert len(doc["alert_sha256"]) == 64 and w.verify_alert_doc(doc)
    assert _gate(tmp_path, NOW_MS + 1_000, path)._read_manipulation_alert() == frozenset({"JELLY"})
    _rewrite(path, doc)                                     # a plain re-serialisation keeps the same canonical body
    assert _gate(tmp_path, NOW_MS + 1_000, path)._read_manipulation_alert() == frozenset({"JELLY"})


@pytest.mark.parametrize("tamper", [
    lambda d: d.update(o4_vetoed_tokens=[]),                # a veto edited out: must not clear it
    lambda d: d.update(now_ms=d["now_ms"] + 1),             # a re-stamped snapshot
    lambda d: d["coins"].pop(next(iter(d["coins"]))),       # any body change
    lambda d: d.update(alert_sha256="0" * 64),
    lambda d: d.update(alert_sha256=d["alert_sha256"][:63]),
    lambda d: d.update(alert_sha256=None),
    lambda d: d.update(alert_sha256=d["alert_sha256"].upper()),
])
def test_tampered_sealed_snapshot_blocks_openings_only(tmp_path, tamper):
    path, doc = _sealed(tmp_path)
    tamper(doc)
    _rewrite(path, doc)
    g = _gate(tmp_path, NOW_MS + 1_000, path)
    assert g._read_manipulation_alert() is None
    close = Order("JELLY", -1, 2, True, 10, "close")
    opening = Order("BTC", 1, 0.001, False, 10, "btc_open")
    passed, blocked, summary = g.check([close, opening], RiskDecision(True, {"BTC": 0.0001}), 1000, {"JELLY": 2})
    assert passed == [close]
    assert summary["blocked_codes"] == {"BTC": og.APEX_MANIPULATION_ALERT_INVALID}


def test_float_injected_into_sealed_body_fails_closed(tmp_path):
    path, doc = _sealed(tmp_path, jelly_pump=False)
    raw = path.read_text(encoding="utf-8").replace('"now_ms":', '"x_float":1.5,"now_ms":', 1)
    path.write_text(raw, encoding="utf-8")
    assert _gate(tmp_path, NOW_MS + 1_000, path)._read_manipulation_alert() is None


def test_unsealed_bare_form_stays_compatible(tmp_path):
    path = tmp_path / "bare.json"
    _rewrite(path, {"now_ms": NOW_MS, "o4_vetoed_tokens": ["jelly"]})
    assert _gate(tmp_path, NOW_MS + 1_000, path)._read_manipulation_alert() == frozenset({"JELLY"})


def test_reading_is_idempotent_and_duplicate_cloids_still_rejected(tmp_path):
    path, _ = _sealed(tmp_path)
    g = _gate(tmp_path, NOW_MS + 1_000, path)
    assert g._read_manipulation_alert() == g._read_manipulation_alert() == frozenset({"JELLY"})
    a = Order("BTC", 1, 0.001, False, 10, "same")
    b = Order("BTC", 1, 0.001, False, 10, "same")
    passed, blocked, _ = g.check([a, b], RiskDecision(True, {"BTC": 0.0002}), 1000, {})
    assert passed == [a] and "duplicate" in blocked["BTC"]


def test_reductions_never_blocked_under_a_tampered_seal_property(tmp_path):
    path, doc = _sealed(tmp_path)
    doc["o4_vetoed_tokens"] = []
    _rewrite(path, doc)
    rng = random.Random(62)
    for i in range(60):
        coin = rng.choice(["JELLY", "BTC", "ETH"])
        held = round(rng.uniform(0.5, 5.0), 3) * rng.choice((1, -1))
        qty = round(rng.uniform(0.01, abs(held)), 3)
        g = _gate(tmp_path / str(i), NOW_MS + rng.randint(0, 29_000), path)
        red = Order(coin, -1 if held > 0 else 1, qty, True, 10, f"r{i}")
        opening = Order("SOL", 1, 0.01, False, 10, f"o{i}")
        passed, _, _ = g.check([red, opening], RiskDecision(True, {"SOL": 0.001}), 1000, {coin: held})
        assert passed == [red]
