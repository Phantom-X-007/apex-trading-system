"""Offline tests for Sprint 4 audits: A10 (owner token rotation), A15 (owner SSE/candle reservation),
Y12 (hl_tick lock + deadline), Y14 (API-wallet expiry alert), V09 (Deribit profile + vol_premium pin), V10 (funding capture monitor)."""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pandas as pd
import pytest

from apex import funding_monitor as FM
from apex import hl_status as HS
from apex import venue_profiles as VP
from apex import vol_premium as VPREM
from apex.app import apex2_data as A2
from apex.app import controls as C
from apex.app import server as S
from apex.app import stream as ST


def test_a10_owner_token_rotation_revokes_old_token_immediately(monkeypatch, tmp_path):
    tok_file = tmp_path / "token"
    audit_file = tmp_path / "audit.jsonl"
    old_tok = "old_" + "a" * 36
    tok_file.write_text(old_tok, encoding="utf-8")
    monkeypatch.setattr(S, "TOKEN_FILE", tok_file)
    monkeypatch.setattr(S.D, "APP", tmp_path)
    monkeypatch.setattr(C, "AUDIT", audit_file)

    # Without confirmation phrase, refused
    r0 = C.execute("phone", {"value": "rotate_owner"})
    assert r0["ok"] is False and r0["need_confirm"] == "ROTATE OWNER LINK"
    assert tok_file.read_text(encoding="utf-8").strip() == old_tok

    srv = S.App(("127.0.0.1", 0), old_tok)
    port = srv.port
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    try:
        # Rotate with phrase -> old token stops working immediately, new token works
        r1 = C.execute("phone", {"value": "rotate_owner", "confirm": "ROTATE OWNER LINK"})
        assert r1["ok"] is True and r1["result"]["rotated"] is True
        new_tok = tok_file.read_text(encoding="utf-8").strip()
        assert new_tok != old_tok and len(new_tok) >= 32
        assert srv.token == new_tok

        # Neither token appears in audit log
        log_txt = audit_file.read_text(encoding="utf-8")
        assert old_tok not in log_txt and new_tok not in log_txt

        with pytest.raises(urllib.error.HTTPError) as e_old:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/controls", headers={"X-APEX-Token": old_tok}), timeout=5)
        assert e_old.value.code == 401

        with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/controls", headers={"X-APEX-Token": new_tok}), timeout=5) as ok_r:
            assert ok_r.status == 200
    finally:
        srv.shutdown()
        srv.server_close()


def test_a15_owner_reserved_sse_slots_and_candle_budget(monkeypatch):
    # 1. SSE Poller reserves OWNER_RESERVED_SLOTS (2 of 8) for owner
    p = ST.Poller(max_streams=8)
    monkeypatch.setattr(p, "_ensure_thread", lambda: None)
    for _ in range(6):
        assert p.acquire(role="viewer") is True
    assert p.acquire(role="viewer") is False, "7th viewer must be blocked to preserve 2 owner slots"
    assert p.acquire(role="owner") is True
    assert p.acquire(role="owner") is True
    assert p.acquire(role="owner") is False
    for _ in range(8):
        p.release()

    # 2. Candle budget caps viewers at CANDLE_READS_MIN - VIEWER_CANDLE_RESERVE (20), while owner still reads
    A2._cache.clear()
    now = time.time()
    A2._cache["candle_reads"] = (now, [now] * (A2.CANDLE_READS_MIN - A2.VIEWER_CANDLE_RESERVE))
    fake_post = lambda body: [{"t": 1700000000000, "o": "100", "h": "101", "l": "99", "c": "100.5", "v": "10"}]
    v_res = A2.candles("BTC", "1h", post=fake_post, role="viewer")
    assert v_res["ok"] is False and "last minute" in v_res["error"]
    o_res = A2.candles("BTC", "1h", post=fake_post, role="owner")
    assert o_res["ok"] is True and len(o_res["candles"]) == 1
    A2._cache.clear()


def test_y12_hl_tick_lock_and_pass_deadline(tmp_path):
    import scripts.hl_tick as HT

    lock = tmp_path / "hl_tick.lock"
    assert HT.acquire_lock(lock_path=lock, stale_s=300) is True
    assert HT.acquire_lock(lock_path=lock, stale_s=300) is False
    # Stale lock is automatically recovered
    old_t = time.time() - 600
    os.utime(lock, (old_t, old_t))
    assert HT.acquire_lock(lock_path=lock, stale_s=300) is True
    lock.unlink(missing_ok=True)

    # Deadline skips remaining steps cleanly and records skipped_deadline
    health = tmp_path / "health.json"
    last_pass = tmp_path / "hl_tick.json"
    ran = []
    done = HT.once(
        steps={"s1": lambda: ran.append("s1"), "s2": lambda: ran.append("s2")},
        health=health,
        last_pass=last_pass,
        deadline_s=0.0,
    )
    assert ran == []
    assert done == {"s1": False, "s2": False}
    rec = json.loads(last_pass.read_text(encoding="utf-8"))
    assert rec["skipped_deadline"] == ["s1", "s2"]


def test_y14_api_wallet_expiry_alerts(tmp_path):
    cfg = tmp_path / "config.json"
    now = pd.Timestamp("2026-11-21T12:00:00Z")

    # Missing config -> quiet
    assert HS.api_wallet_expiry_lines(now, config_path=cfg) == ([], [])

    # 30 days left -> info line, no alert
    cfg.write_text(json.dumps({"agent_expires": "2026-12-21"}), encoding="utf-8")
    lines, bad = HS.api_wallet_expiry_lines(now, config_path=cfg)
    assert len(lines) == 1 and bad == []

    # 10 days left -> warning alert
    cfg.write_text(json.dumps({"agent_expires": "2026-12-01"}), encoding="utf-8")
    lines, bad = HS.api_wallet_expiry_lines(now, config_path=cfg)
    assert len(bad) == 1 and "expires in" in bad[0]

    # Expired -> critical alert
    cfg.write_text(json.dumps({"agent_expires": "2026-11-20"}), encoding="utf-8")
    lines, bad = HS.api_wallet_expiry_lines(now, config_path=cfg)
    assert len(bad) == 1 and "expired" in bad[0]


def test_v09_deribit_profile_and_vol_premium_registered_fee_pin():
    d = VP.profile("deribit")
    assert d.maker_bp == pytest.approx(1.5)
    assert d.taker_bp == pytest.approx(3.5)
    assert "taker_bp" in d.verified and "maker_bp" in d.verified
    # vol_premium retains its registered 5 bp pin so HL_EDGE 118 numbers never drift
    assert VPREM.REGISTERED_FEE_BP == pytest.approx(5.0)
    assert float(VPREM.fee(1000.0, 100_000.0)) == pytest.approx(50.0)


def test_v10_weekly_funding_capture_monitor():
    idx = pd.date_range("2026-11-01", periods=7, freq="D")
    exp = pd.Series([0.0005] * 7, index=idx)  # +35 bp expected over 7d

    # Healthy capture (90%)
    rep_ok = FM.evaluate_funding_capture(exp, exp * 0.90)
    assert rep_ok["status"] == "ok" and rep_ok["alert"] is None and rep_ok["capture_ratio"] == pytest.approx(0.9)

    # Decay / lag (50% < 70%)
    rep_lag = FM.evaluate_funding_capture(exp, exp * 0.50)
    assert rep_lag["status"] == "warn_decay" and rep_lag["alert"] is not None

    # Funding compression (expected <= 0)
    rep_comp = FM.evaluate_funding_capture(-exp, -exp)
    assert rep_comp["status"] == "warn_compression" and "compression" in rep_comp["alert"]

    # Per-coin ranking puts largest shortfall first
    gaps = FM.per_coin_funding_gaps({"BTC": 0.001, "SOL": 0.003}, {"BTC": 0.0009, "SOL": 0.0005})
    assert gaps[0]["coin"] == "SOL" and gaps[0]["gap_bp"] < gaps[1]["gap_bp"]
