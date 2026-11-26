"""Offline tests for the deterministic Operations Sentinel (apex/ops_sentinel.py)."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from apex import ops_sentinel as S


class _Resp:
    def __init__(self, payload):
        self._p = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._p


def _fake_post(responses: dict):
    def post(url, json=None, timeout=None):
        t = json["type"]
        key = (t, json.get("dex")) if "dex" in json else t
        if key not in responses:
            raise AssertionError(f"unexpected request {key!r}")
        return _Resp(responses[key])
    return post


def test_agent_expiry_classifies_ok_warn_crit_expired_and_missing():
    now_ms = 1_800_000_000_000
    day = 86_400_000
    post = _fake_post({
        "extraAgents": [
            {"name": "healthy", "address": "0x1111", "validUntil": now_ms + 30 * day},
            {"name": "warn_5d", "address": "0x2222", "validUntil": now_ms + 5 * day},
            {"name": "crit_1d", "address": "0x3333", "validUntil": now_ms + 1 * day},
            {"name": "expired", "address": "0x4444", "validUntil": now_ms - 1000},
        ]
    })
    alerts = S.check_agent_expiry("0xmaster", post=post, now_ms=now_ms)
    by_sub = {a.subject: a.severity for a in alerts}
    assert "healthy" not in by_sub
    assert by_sub == {"warn_5d": S.WARN, "crit_1d": S.CRIT, "expired": S.CRIT}

    missing = S.check_agent_expiry("0xmaster", post=post, now_ms=now_ms, agent_address="0x9999")
    assert len(missing) == 1 and missing[0].severity == S.CRIT


def test_funding_cap_pin_flags_liquid_pinned_coins_only():
    post = _fake_post({
        "metaAndAssetCtxs": [
            {"universe": [{"name": "MOVE"}, {"name": "TINY"}, {"name": "BTC"}]},
            [
                {"funding": "-0.005", "openInterest": "2000000", "markPx": "1.0"},   # $2M OI, pinned at -0.5%/h
                {"funding": "-0.005", "openInterest": "100", "markPx": "1.0"},       # illiquid -> ignored
                {"funding": "0.0001", "openInterest": "100000", "markPx": "60000"},  # normal -> ignored
            ],
        ]
    })
    alerts = S.check_funding_cap_pins(post=post)
    assert len(alerts) == 1 and alerts[0].subject == "MOVE" and alerts[0].severity == S.WARN


def test_hip3_oracle_drift_and_dead_dex_detection():
    post = _fake_post({
        ("metaAndAssetCtxs", "xyz"): [
            {"universe": [{"name": "xyz:SKHX"}, {"name": "xyz:NVDA"}, {"name": "xyz:SP500"}]},
            [
                {"markPx": "98.0", "oraclePx": "100.0", "openInterest": "500000"},   # -200 bp -> CRIT
                {"markPx": "100.8", "oraclePx": "100.0", "openInterest": "500000"},  # +80 bp -> WARN
                {"markPx": "5000.5", "oraclePx": "5000.0", "openInterest": "1000"},  # +1 bp -> OK
            ],
        ],
        ("metaAndAssetCtxs", "dead"): [
            {"universe": [{"name": "dead:FOO"}, {"name": "dead:BAR"}]},
            [
                {"markPx": "10", "oraclePx": "10", "openInterest": "0"},
                {"markPx": "20", "oraclePx": "20", "openInterest": "0"},
            ],
        ],
    })
    alerts = S.check_hip3_oracle_drift(("xyz", "dead"), post=post)
    by_sub = {a.subject: a.severity for a in alerts}
    assert by_sub == {"xyz:SKHX": S.CRIT, "xyz:NVDA": S.WARN, "dead": S.WARN}


def test_ledger_freshness_and_recon_report_triage(tmp_path):
    now_s = 1_800_000_000.0
    now_iso = datetime.fromtimestamp(now_s - 1800, tz=timezone.utc).isoformat()
    ldir = tmp_path / "ledger"
    ldir.mkdir()
    (ldir / "ledger.jsonl").write_text(json.dumps({"at": now_iso, "hash": "abc"}) + "\n", encoding="utf-8")
    assert S.check_ledger_freshness(ldir, now_s=now_s) == []

    old_iso = datetime.fromtimestamp(now_s - 20 * 3600, tz=timezone.utc).isoformat()
    (ldir / "ledger.jsonl").write_text(json.dumps({"at": old_iso, "hash": "abc"}) + "\n", encoding="utf-8")
    stale = S.check_ledger_freshness(ldir, now_s=now_s)
    assert len(stale) == 1 and stale[0].severity == S.CRIT

    recon = tmp_path / "ledger_verify.json"
    recon.write_text(json.dumps({"status": "FLAG", "flagged": ["equity_level"], "line": "FLAG equity_level", "checked_at_ms": int(now_s * 1000)}), encoding="utf-8")
    r_alerts = S.check_recon_report(recon, now_ms=int(now_s * 1000))
    assert len(r_alerts) == 1 and r_alerts[0].severity == S.CRIT


def test_ledger_freshness_reads_real_t_field_and_flags_clock_skew_and_non_object_recon(tmp_path):
    now_s = 1_800_000_000.0
    real_t = datetime.fromtimestamp(now_s - 300, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ldir = tmp_path / "ledger"
    ldir.mkdir()
    # Matches actual APEX state/ledger/ledger.jsonl schema ("t": "...Z", "seq": 383, "kind": "fills")
    (ldir / "ledger.jsonl").write_text(json.dumps({"seq": 383, "kind": "fills", "t": real_t}) + "\n", encoding="utf-8")
    assert S.check_ledger_freshness(ldir, now_s=now_s) == []

    future_t = datetime.fromtimestamp(now_s + 3600, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (ldir / "ledger.jsonl").write_text(json.dumps({"seq": 384, "t": future_t}) + "\n", encoding="utf-8")
    skew = S.check_ledger_freshness(ldir, now_s=now_s)
    assert len(skew) == 1 and skew[0].severity == S.WARN and "future" in skew[0].message

    bad_recon = tmp_path / "bad_recon.json"
    bad_recon.write_text("[1, 2, 3]\n", encoding="utf-8")
    r_alerts = S.check_recon_report(bad_recon, now_ms=int(now_s * 1000))
    assert len(r_alerts) == 1 and r_alerts[0].severity == S.CRIT


def test_run_sentinel_aggregates_cleanly_and_isolates_network_errors(tmp_path):
    now_ms = 1_800_000_000_000
    now_iso = datetime.fromtimestamp(now_ms / 1000.0 - 600, tz=timezone.utc).isoformat()
    ldir = tmp_path / "ledger"
    ldir.mkdir()
    (ldir / "ledger.jsonl").write_text(json.dumps({"at": now_iso}) + "\n", encoding="utf-8")
    recon = tmp_path / "ledger_verify.json"
    recon.write_text(json.dumps({"status": "OK", "checked_at_ms": now_ms}), encoding="utf-8")

    def failing_post(url, json=None, timeout=None):
        raise OSError("network unreachable")

    rep = S.run_sentinel(address="0xabc", ledger_dir=ldir, recon_path=recon, hip3_dexes=("xyz",), post=failing_post, now_ms=now_ms)
    assert rep["status"] == S.WARN
    assert len(rep["errors"]) == 3  # agent_expiry, funding_cap, hip3_oracle isolated without crashing
    assert rep["alerts"] == []
