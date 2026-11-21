"""Sprint 6 audit regression tests:
- quiet_alert read-only state/mainnet:ro fallback (PR #6 reviewer catch)
- V08: ntfy Bearer token + per-install dead-man sequence IDs
- V12: expanded VenueProfile metadata + Polymarket / Kalshi profiles
- V02: multi-venue OMS spine (client-id codec, durable SentJournal, lookup-before-resend, health gating, CrossVenueRiskBook fan-out)
- Y11 + Y10: tamper-evident hash-chained live fills & equity ledger + offline verifier + external anchor receipt
- V13: execution.py docstring accuracy
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd
import pytest

from apex import alert_config as AC
from apex import venue_profiles as vp
from apex.desk import execution as dex
from apex.desk import venue_spine as vs
from apex.fund import live_ledger as ll
from apex.live import quiet_alert as qa


# ------------------------------------------------------------------------------------------------ quiet_alert Y07 read-only fallback
def test_quiet_alert_read_only_mainnet_falls_back_without_alert_spam(tmp_path, monkeypatch):
    """PR #6 reviewer finding: if state/mainnet is mounted read-only (Y07), quiet_alert must persist
    episode.alerted to FALLBACK_STATE so it sends ONE alert + paced reminders, never 1 alert/minute."""
    mn = tmp_path / "state" / "mainnet"
    app = tmp_path / "state" / "app"
    mn.mkdir(parents=True)
    app.mkdir(parents=True)
    (mn / "ARMED").write_text(json.dumps({"at": "2026-11-21T00:00:00Z"}), encoding="utf-8")

    ro_state = mn / "quiet_alert.json"
    fb_state = app / "quiet_alert.json"
    monkeypatch.setattr(qa, "MAINNET", mn)
    monkeypatch.setattr(qa, "ARMED", mn / "ARMED")
    monkeypatch.setattr(qa, "HALT", mn / "HALT")
    monkeypatch.setattr(qa, "WATCH", mn / "alive.json")
    monkeypatch.setattr(qa, "HELD", mn / "held.json")
    monkeypatch.setattr(qa, "STATE", ro_state)
    monkeypatch.setattr(qa, "FALLBACK_STATE", fb_state)
    monkeypatch.setattr(qa, "armed_elsewhere", lambda env=None: None)
    monkeypatch.delenv("APEX_QUIET_ALERT_STATE", raising=False)

    real_save = qa._save

    def fake_save(p: Path, d: dict) -> None:
        if Path(p) == ro_state:
            raise PermissionError("Read-only file system")
        real_save(p, d)

    monkeypatch.setattr(qa, "_save", fake_save)

    sent: List[str] = []
    for minute in (20, 21, 22):
        r = qa.check(pd.Timestamp(f"2026-11-21 00:{minute:02d}:00"), notify=sent.append, deadman=False)
        assert r["status"] == "quiet"

    assert len(sent) == 1, f"expected 1 alert (not spam), got {len(sent)}"
    assert fb_state.exists() and not ro_state.exists()


# ------------------------------------------------------------------------------------------------ V08: ntfy auth + per-install dead-man IDs
def test_v08_ntfy_bearer_token_and_per_install_deadman_ids(tmp_path, monkeypatch):
    cfg_path = tmp_path / "alerts.json"
    monkeypatch.setattr(AC, "FILE", cfg_path)
    monkeypatch.delenv("APEX_NTFY_TOKEN", raising=False)

    cfg = AC.ensure_deadman_ids({"server": "https://ntfy.example", "topic": "apex-priv-123", "token": "tk_secret_abc"})
    AC.save(cfg, cfg_path)

    assert AC.ntfy_headers(cfg_path) == {"Authorization": "Bearer tk_secret_abc"}
    assert AC.deadman_id(cfg_path).startswith("apex-dm-") and AC.deadman_id(cfg_path) != AC.DEADMAN_ID
    assert AC.tick_deadman_id(cfg_path).startswith("apex-dmt-") and AC.tick_deadman_id(cfg_path) != AC.TICK_DEADMAN_ID
    assert AC.deadman_url(cfg_path) == f"https://ntfy.example/apex-priv-123/{cfg['deadman_id']}"

    # Verify quiet_alert sends the Bearer header on dead-man POST
    seen_headers = []

    class Resp:
        def raise_for_status(self):
            return None

    def fake_post(url, data=None, headers=None, timeout=15):
        seen_headers.append((url, headers))
        return Resp()

    dm = qa._deadman({}, pd.Timestamp("2026-11-21 01:00:00"), False, lambda m: True, fake_post, None)
    assert dm["status"] == "scheduled"
    assert seen_headers[0][0].endswith(cfg["deadman_id"])
    assert seen_headers[0][1]["Authorization"] == "Bearer tk_secret_abc"


# ------------------------------------------------------------------------------------------------ V12: expanded venue profiles
def test_v12_venue_profiles_metadata_and_outcome_venues():
    assert {"hyperliquid", "binance", "okx", "bybit", "deribit", "icmarkets", "polymarket", "kalshi", "solana_dex"} <= set(vp.PROFILES)
    assert vp.profile("okx").contract_unit == "contract_ctVal" and vp.profile("okx").cloid_max_len == 32
    assert vp.profile("binance").cloid_uniqueness == "open_only"
    assert vp.profile("deribit").carry_kind == "continuous" and vp.profile("deribit").margin_currency == "BTC/ETH"
    assert vp.profile("polymarket").order_path == vp.ORDER_NONE and vp.profile("kalshi").order_path == vp.ORDER_NONE
    # Every venue with a client-id alphabet accepts its encoded ID
    for name, prof in vp.PROFILES.items():
        if prof.cloid_alphabet and prof.cloid_max_len:
            cid = vs.encode_client_id(name, "cyc-20261121-01", "BTC", "leg0")
            assert len(cid) <= prof.cloid_max_len
            assert re.fullmatch(prof.cloid_alphabet, cid), (name, cid)
        else:
            with pytest.raises(ValueError):
                vs.encode_client_id(name, "cyc-20261121-01", "BTC", "leg0")


# ------------------------------------------------------------------------------------------------ V02: multi-venue OMS spine
class FakeVenueAdapter(vs.MultiVenueAdapter):
    def __init__(self, venue_name: str, health_state: vs.VenueHealth = vs.VenueHealth.UP):
        self.venue_name = venue_name
        self._health = health_state
        self.fail_next_submit = False
        self.lookup_status = "filled"
        self.submitted: List[str] = []
        self.halted = False
        self.flattened = False
        self.fail_kill = False

    def instrument(self, symbol: str) -> vs.InstrumentSpec:
        return vs.InstrumentSpec(self.venue_name, symbol, 0.01, 0.001, 10.0)

    def lookup(self, client_id: str) -> vs.OrderLookup:
        return vs.OrderLookup(client_id=client_id, status=self.lookup_status, filled_qty=1.0 if self.lookup_status == "filled" else 0.0)

    def open_orders(self) -> List[Dict[str, Any]]:
        return []

    def fills(self, since_ms: int) -> List[Dict[str, Any]]:
        return []

    def cancel(self, client_id: str) -> bool:
        return True

    def health(self) -> vs.VenueHealth:
        return self._health

    def submit(self, client_id: str, coin: str, side: str, qty: float, limit_px: float, reduce_only: bool) -> vs.OrderLookup:
        self.submitted.append(client_id)
        if self.fail_next_submit:
            self.fail_next_submit = False
            raise TimeoutError("simulated gateway timeout")
        return vs.OrderLookup(client_id=client_id, status="filled", filled_qty=qty, avg_px=limit_px)

    def halt(self, reason: str) -> Dict[str, Any]:
        if self.fail_kill:
            raise ConnectionError("venue unreachable")
        self.halted = True
        return {"halted": True, "reason": reason}

    def flatten(self, reason: str) -> Dict[str, Any]:
        if self.fail_kill:
            raise ConnectionError("venue unreachable")
        self.flattened = True
        return {"flattened": True, "reason": reason}


def test_v02_idempotent_submit_blocks_timeout_resend_and_open_only_double_fill(tmp_path):
    journal = vs.SentJournal(tmp_path / "sent.jsonl")
    bn = FakeVenueAdapter("binance")

    # 1) Normal IOC fill on Binance (open_only)
    ok, st, lk = vs.submit_idempotent(bn, journal, "c1", "ETH", "buy", 1.0, 3000.0, reduce_only=False)
    assert ok is True and st == "filled" and lk is not None
    # Resending same cycle/coin/leg MUST be blocked so Binance cannot double-fill a filled IOC
    ok2, st2, _ = vs.submit_idempotent(bn, journal, "c1", "ETH", "buy", 1.0, 3000.0, reduce_only=False)
    assert ok2 is False and st2 == "already_filled" and len(bn.submitted) == 1

    # 2) Timeout leaves unknown outcome -> MUST refuse resend until reconcile_unknown() runs lookup
    bn.fail_next_submit = True
    ok3, st3, _ = vs.submit_idempotent(bn, journal, "c2", "BTC", "sell", 0.5, 90000.0, reduce_only=False)
    assert ok3 is False and st3.startswith("submit_uncertain_")
    ok4, st4, _ = vs.submit_idempotent(bn, journal, "c2", "BTC", "sell", 0.5, 90000.0, reduce_only=False)
    assert ok4 is False and st4 == "unknown_outcome_lookup_required"
    assert len(bn.submitted) == 2  # did NOT resend blindly

    resolved = vs.reconcile_unknown(bn, journal)
    assert len(resolved) == 1 and resolved[0].status == "filled"
    assert journal.pending_unknown("binance") == []

    # 3) Degraded venue blocks openings but allows reductions
    okx = FakeVenueAdapter("okx", health_state=vs.VenueHealth.DEGRADED)
    ok_open, why_open, _ = vs.submit_idempotent(okx, journal, "c3", "SOL", "buy", 5.0, 150.0, reduce_only=False)
    assert ok_open is False and why_open == "openings_blocked_venue_degraded"
    ok_red, why_red, _ = vs.submit_idempotent(okx, journal, "c3", "SOL", "sell", 5.0, 150.0, reduce_only=True)
    assert ok_red is True and why_red == "filled"


def test_v02_cross_venue_risk_book_and_kill_fanout():
    risk = vs.CrossVenueRiskBook(max_venue_share=0.70, max_venue_margin_use=0.80)
    snaps = [
        vs.VenueSnapshot("hyperliquid", equity_usd=80_000.0, margin_used_usd=68_000.0, positions_usd={"BTC": 50_000.0, "ETH": -20_000.0}),
        vs.VenueSnapshot("binance", equity_usd=20_000.0, margin_used_usd=5_000.0, positions_usd={"BTC": -50_000.0}),
    ]
    rep = risk.summarize(snaps)
    assert rep["ok"] is False
    assert rep["net_by_asset_usd"] == {"ETH": -20_000.0}      # BTC netted to 0 cross-venue
    assert rep["gross_by_asset_usd"]["BTC"] == 100_000.0      # gross preserved
    assert any("margin_use" in b for b in rep["breaches"])    # HL 85% margin flagged even though BTC is hedged on Binance
    assert any("capital share" in b for b in rep["breaches"])

    a1, a2 = FakeVenueAdapter("hyperliquid"), FakeVenueAdapter("binance")
    a1.fail_kill = True
    res = risk.fanout_flatten([a1, a2], "global_emergency")
    assert res["hyperliquid"]["ok"] is False
    assert res["binance"]["ok"] is True and a2.flattened is True


# ------------------------------------------------------------------------------------------------ Y11 + Y10: live fills ledger
def test_y11_y10_live_fills_ledger_chain_verification_tamper_and_anchor(tmp_path):
    led = ll.LiveFillsLedger(tmp_path / "live_led")
    g = led.init_genesis(account="0x1111222233334444555566667777888899990000", venue="hyperliquid", book="pilot_stack_core",
                         created_at="2026-11-21T00:00:00Z")
    assert g["seq"] == 0 and g["prev"] == ll.ZERO_HASH

    r1 = led.append_snapshot(
        equity=5012.50,
        positions={"BTC": 0.02, "ETH": -0.5},
        fills=[{"tid": "f1", "coin": "BTC", "fee": 0.45, "closedPnl": 0.0}],
        funding=[{"coin": "ETH", "usdc": 1.25}],
        ts="2026-11-21T01:00:00Z",
    )
    assert r1["seq"] == 1 and r1["prev"] == g["sha256"] and r1["fees_usd"] == pytest.approx(0.45)

    # Duplicate fill f1 is deduplicated cleanly; new fill f2 is recorded
    r2 = led.append_snapshot(
        equity=5025.00,
        positions={"BTC": 0.02},
        fills=[{"tid": "f1", "coin": "BTC", "fee": 0.45}, {"tid": "f2", "coin": "ETH", "fee": 0.30, "closedPnl": 12.80}],
        ts="2026-11-21T02:00:00Z",
    )
    assert len(r2["fills"]) == 1 and r2["fills"][0]["tid"] == "f2"
    assert r2["equity_delta_usd"] == pytest.approx(12.50)

    # Non-monotonic timestamp refused
    with pytest.raises(ValueError, match="non-monotonic"):
        led.append_snapshot(equity=5025.00, positions={}, ts="2026-11-21T01:30:00Z")

    v = ll.verify_chain(led.folder, expected_genesis_hash=g["sha256"])
    assert v["ok"] is True and v["lines"] == 3 and v["total_fills"] == 2 and v["head_hash"] == r2["sha256"]

    anc = ll.anchor_receipt(led.folder)
    assert anc["genesis_hash"] == g["sha256"] and anc["head_hash"] == r2["sha256"] and anc["head_seq"] == 2

    # Wrong genesis pin fails (Y10)
    assert ll.verify_chain(led.folder, expected_genesis_hash="f" * 64)["ok"] is False

    # Single-byte tamper in middle line fails verification
    raw = led.path.read_text(encoding="utf-8")
    tampered = raw.replace("5012.5", "5099.5", 1)
    led.path.write_text(tampered, encoding="utf-8")
    vt = ll.verify_chain(led.folder)
    assert vt["ok"] is False and any("sha256 mismatch" in e for e in vt["errors"])


# ------------------------------------------------------------------------------------------------ V13: docstring accuracy
def test_v13_execution_docstring_acknowledges_mainnet_venue():
    doc = dex.__doc__ or ""
    assert "There is no\nmainnet venue in this codebase" not in doc
    assert "MainnetVenue" in doc and "apex/live/mainnet.py" in doc
