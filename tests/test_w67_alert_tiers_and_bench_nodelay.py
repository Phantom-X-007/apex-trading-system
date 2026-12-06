"""Wave 67 Pure Lane A regression tests (audit R-066 / DAY2-6, R-070 / DAY2-11, R-237 / SPEED-9).

1. R-066 / DAY2-6 (apex/hl_status.py): three distinct alert priority classes
   - URGENT (priority=5, tag rotating_light, title APEX URGENT, never batched with lower-priority notes)
   - OPS (priority=3, title APEX)
   - RESEARCH (priority=2, title APEX Research, incl. daily digest)
2. R-070 / DAY2-11 (apex/hl_status.py): incrementing a failure streak (1 -> 2 -> N hours/starts/cycles in a row)
   keeps one stable alert identity key and never emits a false "Cleared:" while the failure continues.
3. R-237 / SPEED-9 (apex/latency_bench.py): LoopbackTlsServer sets socket.TCP_NODELAY on accepted sockets so
   the pooled-TLS benchmark measures APEX rather than a 43 ms Nagle + delayed-ACK stall.

No external network: every HTTP call is mocked and LoopbackTlsServer binds only to 127.0.0.1.
"""
from __future__ import annotations

import json
import socket
from pathlib import Path

import pandas as pd
import pytest
import requests

from apex import alert_config as AC
from apex import hl_status as H
from apex import latency_bench as LB
from apex.app import daily

ROOT = Path(__file__).resolve().parents[1]
FAKE_TOKEN = "tk_fake_w67_token"
FAKE_AUTH = {"Authorization": f"Bearer {FAKE_TOKEN}"}
T0 = pd.Timestamp("2026-12-02T00:30:00Z")


@pytest.fixture()
def isolated_alerts(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(requests, "post", lambda *a, **k: pytest.fail("unexpected real HTTP POST"))
    monkeypatch.setattr(requests, "delete", lambda *a, **k: pytest.fail("unexpected real HTTP DELETE"))
    monkeypatch.setattr(H, "ALERT_LOG", tmp_path / "logs" / "hl_alerts.log")
    monkeypatch.setattr(H, "MAINNET", tmp_path / "no_mainnet")
    monkeypatch.setattr(AC, "FILE", tmp_path / "alerts.json")
    for env_key in ("APEX_ALERT_URL", "APEX_NTFY_TOKEN"):
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.setenv("APEX_NO_SCREEN", "1")
    return tmp_path


class _OkResp:
    status_code = 200

    def raise_for_status(self) -> None:
        return None


# ================================================================================================ R-066 / DAY2-6
def test_r066_classify_alert_covers_urgent_ops_and_research():
    assert H.ALERT_URGENT == "URGENT"
    assert H.ALERT_OPS == "OPS"
    assert H.ALERT_RESEARCH == "RESEARCH"
    assert H.ALERT_TIERS[H.ALERT_URGENT]["priority"] == 5
    assert H.ALERT_TIERS[H.ALERT_URGENT]["tags"] == "rotating_light"
    assert H.ALERT_TIERS[H.ALERT_URGENT]["title"].startswith("APEX URGENT")
    assert H.ALERT_TIERS[H.ALERT_OPS]["priority"] == 3
    assert H.ALERT_TIERS[H.ALERT_RESEARCH]["priority"] == 2

    urgent_samples = [
        "APEX MAINNET LOOP IS QUIET: armed, and no limit check has completed for 13 min (last at 02:45 UTC). "
        "The 10 % and 3 % stops are not being checked on this PC.",
        "APEX mainnet loop is still quiet: 1.2 h without a limit check, armed. Reminder 1.",
        "APEX: mainnet is armed and its quiet-loop watcher is not running, so a silent loop is noticed hourly, not within 12 minutes.",
        "mainnet is DISARMED with 2 position(s) open (BTC, ETH): nothing manages them and no limit closes them.",
        "APEX MAINNET DISARMED: readiness failed. Nothing manages the real account now: open it and check its positions.",
        "(from 02:55 UTC) APEX MAINNET DISARMED: readiness failed.",
        "mainnet is flat after a limit: daily loss 3%.",
        "APEX MAINNET: a limit tripped (drawdown 10.2%). The loop is flattening the book.",
        "mainnet's state/mainnet/book/risk.json cannot be read, so it counts as TRIPPED",
        "circuit breaker tripped on live ETH perp",
        "ALARM: FLATTEN incomplete at 2026-12-05T02:55:00+00:00; still open: BTC",
        "APEX MAINNET: the flatten left BTC still open. The loop tries again every pass.",
        "flatten_incomplete: BTC still open",
        "APEX MAINNET: the HYPE hedge short is larger than its spot (a naked short). The next pass cuts it to the spot.",
        "unhedged leg open on HYPE perp",
        "mainnet: the venue and the book disagree (size BTC). Report only, nothing was changed: read state/mainnet/reconcile.json",
        "boot reconcile disagreement while armed: BTC size mismatch",
        "Zero-cap fleet UNKNOWN fail-closed (3/14 unknown: mev_bot, sol_jito_bot, sui_mev_bot)",
        "fleet quarantine: mev_bot quarantined after 5 crashes",
        "APEX MAINNET HALTED: 1 fill(s) on the account carry no client id while the loop is armed",
        "ALARM: HALT (mainnet HALT) written 2026-12-05T02:50:00 not picked up for 620s",
        "carry_exec (LIVE_MAINNET_CANARY) ALERT LOCK LOST (owner=other)",
        "carry_exec (production) ARMED but heartbeat stale/missing",
        "BTC short is in the top ADL-risk band (index 0.91: 1.20x price factor)",
        "mainnet API wallet expired on 2026-12-01: rotate on app.hyperliquid.xyz -> API before arming",
    ]
    for msg in urgent_samples:
        assert H.classify_alert(msg) == H.ALERT_URGENT, msg

    ops_samples = [
        "hourly step hl_books failed at 2026-12-02 00:30 UTC (KeyError): read logs/fund_tick.log",
        "the market recorder is recording with only 11.0 GB free; it stops under 3 GB. Free disk space",
        "the market recorder is SKIPPING for disk: 2.1 GB free, under its 3 GB floor. No tape since 2026-11-29 00:05 UTC (2 starts in a row)",
        "disk is low: 17 GB free; the recorder warns under 20 and stops at 3",
        "telegram kill-switch poll failing: last_poll_ok=False with 5 consecutive failures",
        "mainnet API wallet expires in 10 days (2026-12-15): schedule rotation before expiry",
        "stack_max testnet copy's flatten left 1 position(s) open: BTC",
        "stack_max testnet copy: the venue and the book disagree (size BTC). Report only, nothing was changed: read x",
        "APEX mainnet loop is watching again: a limit check completed at 03:15 UTC after 18 min of silence.",
        "APEX: Cleared: mainnet is DISARMED with 2 position(s) open (BTC, ETH)",
        "APEX mainnet is disarmed.",
        "APEX mainnet is holding (account unreadable) for 15 min: stops still run where the account can be read, nothing new is traded.",
        "APEX test",
    ]
    for msg in ops_samples:
        assert H.classify_alert(msg) == H.ALERT_OPS, msg

    research_samples = [
        "funding is low: the 30-day carry spread is under half its usual level or HYPE's rate is under 5.5 %.",
        "hl_core has FAILED its forward rule",
        "paper scoring is stale: 40 h old. Is the APEX fund task running?",
        "the paper runner has never run",
        "paper runner is flat after a limit: drawdown.",
        "APEX daily · REAL MONEY · equity $1,000.00\nLast 24 h: P&L +$12.00",
        "APEX daily (testnet): the account could not be read: timeout. Check the Control Center.",
        "APEX: Cleared: funding is low: the 30-day carry spread is under half its usual level",
    ]
    for msg in research_samples:
        assert H.classify_alert(msg) == H.ALERT_RESEARCH, msg


def test_r066_popup_sends_distinct_priority_tags_and_title_per_tier(isolated_alerts, monkeypatch):
    AC.save({"server": "https://ntfy.example.invalid", "topic": "fake-topic-w67", "token": FAKE_TOKEN})
    seen = []

    def fake_post(url, data=None, headers=None, timeout=None, **kw):
        seen.append((data.decode("utf-8"), dict(headers or {})))
        return _OkResp()

    monkeypatch.setattr(requests, "post", fake_post)

    H.popup("APEX MAINNET LOOP IS QUIET: armed, and no limit check has completed for 13 min.", screen=False)
    H.popup("hourly step hl_books failed at 2026-12-02 00:30 UTC (KeyError): read logs/fund_tick.log", screen=False)
    H.popup("funding is low: the 30-day carry spread is under half its usual level", screen=False)
    daily.send_if_due(
        now=T0.timestamp(),
        build=lambda: ({"active": "live", "live": {"ok": False, "error": "timeout"}}, []),
    )
    H.popup("custom urgent override", screen=False, tier=H.ALERT_URGENT)

    assert len(seen) == 5
    # All five carry the protected-topic bearer token
    assert all(hdr.get("Authorization") == FAKE_AUTH["Authorization"] for _, hdr in seen)

    # 1. URGENT (quiet loop)
    assert seen[0][1]["Priority"] == "5"
    assert seen[0][1]["Tags"] == "rotating_light"
    assert seen[0][1]["Title"].startswith("APEX URGENT")

    # 2. OPS (hourly step failure)
    assert seen[1][1]["Priority"] == "3"
    assert seen[1][1]["Title"] == "APEX"
    assert seen[1][1]["Tags"] != "rotating_light"

    # 3. RESEARCH (funding note)
    assert seen[2][1]["Priority"] == "2"
    assert seen[2][1]["Title"] == "APEX Research"
    assert seen[2][1]["Tags"] != "rotating_light"

    # 4. RESEARCH (daily digest)
    assert seen[3][1]["Priority"] == "2"
    assert seen[3][1]["Title"] == "APEX Research"

    # 5. Explicit tier override
    assert seen[4][1]["Priority"] == "5"
    assert seen[4][1]["Tags"] == "rotating_light"
    assert seen[4][1]["Title"].startswith("APEX URGENT")

    with pytest.raises(ValueError):
        H.popup("bad tier", screen=False, tier="INVALID_TIER")


def test_r066_urgent_alerts_are_never_batched_with_ops_research_or_cleared(isolated_alerts, monkeypatch):
    AC.save({"server": "https://ntfy.example.invalid", "topic": "fake-topic-w67", "token": FAKE_TOKEN})
    sent = []

    def fake_post(url, data=None, headers=None, timeout=None, **kw):
        sent.append((data.decode("utf-8"), dict(headers or {})))
        return _OkResp()

    monkeypatch.setattr(requests, "post", fake_post)
    path = isolated_alerts / "hl_alerts.json"

    old_ops = "the market recorder has stopped: last write 15 min ago. Tape cannot be recovered afterwards"
    monkeypatch.setattr(H, "check", lambda **kw: ([], [old_ops]))
    H.alert(path, now=T0)
    assert len(sent) == 1 and sent[0][1]["Priority"] == "3"
    sent.clear()

    urgent_1 = "mainnet is DISARMED with 2 position(s) open (BTC, ETH): nothing manages them and no limit closes them."
    urgent_2 = "ALARM: FLATTEN incomplete at 2026-12-05T02:55:00+00:00; still open: BTC"
    ops_new = "hourly step hl_books failed at 2026-12-02 01:30 UTC (KeyError): read logs/fund_tick.log"
    res_new = "funding is low: the 30-day carry spread is under half its usual level"

    # old_ops clears while urgent_1, urgent_2, ops_new, res_new all fire in the same tick
    monkeypatch.setattr(H, "check", lambda **kw: ([], [res_new, ops_new, urgent_1, urgent_2]))
    H.alert(path, now=T0 + pd.Timedelta(hours=1))

    assert len(sent) == 4, sent

    # Urgent alarms come FIRST, each isolated in its own Priority 5 rotating_light message
    for idx, expected_urgent in enumerate((urgent_1, urgent_2)):
        body, hdr = sent[idx]
        assert hdr["Priority"] == "5"
        assert hdr["Tags"] == "rotating_light"
        assert hdr["Title"].startswith("APEX URGENT")
        assert expected_urgent in body
        assert ops_new not in body and res_new not in body and "Cleared:" not in body

    # OPS batch: Priority 3, carries ops_new and the Cleared notice, zero urgent or research
    ops_body, ops_hdr = sent[2]
    assert ops_hdr["Priority"] == "3"
    assert ops_hdr["Title"] == "APEX"
    assert ops_new in ops_body and "Cleared:" in ops_body and old_ops in ops_body
    assert urgent_1 not in ops_body and urgent_2 not in ops_body and res_new not in ops_body

    # RESEARCH batch: Priority 2, carries res_new only
    res_body, res_hdr = sent[3]
    assert res_hdr["Priority"] == "2"
    assert res_hdr["Title"] == "APEX Research"
    assert res_new in res_body
    assert urgent_1 not in res_body and ops_new not in res_body and "Cleared:" not in res_body


def test_r066_partial_batch_failure_persists_delivered_urgent_and_retries_ops(isolated_alerts, monkeypatch):
    AC.save({"server": "https://ntfy.example.invalid", "topic": "fake-topic-w67", "token": FAKE_TOKEN})
    calls = []

    def flaky_post(url, data=None, headers=None, timeout=None, **kw):
        calls.append((data.decode("utf-8"), dict(headers or {})))
        if len(calls) == 2:
            raise requests.ConnectionError("transient drop on second batch")
        return _OkResp()

    monkeypatch.setattr(requests, "post", flaky_post)
    path = isolated_alerts / "hl_alerts.json"
    urgent = "mainnet is DISARMED with 2 position(s) open (BTC, ETH): nothing manages them and no limit closes them."
    ops = "hourly step hl_books failed at 2026-12-02 00:30 UTC (KeyError): read logs/fund_tick.log"
    monkeypatch.setattr(H, "check", lambda **kw: ([], [ops, urgent]))

    with pytest.raises(H.AlertFailed):
        H.alert(path, now=T0)
    # First batch (URGENT) was delivered and recorded; second (OPS) failed and stays pending
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert H._kind(urgent) in saved["problems"]
    assert H._kind(ops) not in saved["problems"]

    # Ten minutes later (before URGENT's 60 min repeat): only the failed OPS batch retries
    calls.clear()
    monkeypatch.setattr(requests, "post", lambda url, data=None, headers=None, timeout=None, **kw: calls.append((data.decode("utf-8"), dict(headers or {}))) or _OkResp())
    H.alert(path, now=T0 + pd.Timedelta(minutes=10))
    assert len(calls) == 1
    assert ops in calls[0][0] and urgent not in calls[0][0]
    assert calls[0][1]["Priority"] == "3"


# ================================================================================================ R-070 / DAY2-11
def test_r070_step_lines_streak_increment_never_emits_false_cleared(isolated_alerts, monkeypatch):
    health = isolated_alerts / "health.json"
    alerts_path = isolated_alerts / "hl_alerts.json"
    sent = []

    def tick(hour_offset: int, failed_steps: dict) -> None:
        health.write_text(json.dumps({"failed_steps": failed_steps}), encoding="utf-8")
        _, bad = H.step_lines(health)
        monkeypatch.setattr(H, "check", lambda **kw: ([], list(bad)))
        H.alert(alerts_path, notify=lambda text: sent.append((hour_offset, text)) or {"phone": "sent"},
                now=T0 + pd.Timedelta(hours=hour_offset))

    # Hour 1 (count=1): no ", N hours in a row" suffix
    tick(0, {"hl_books": {"at": "2026-12-02T00:30:00+00:00", "type": "KeyError", "count": 1}})
    assert len(sent) == 1
    assert "hourly step hl_books failed" in sent[0][1]
    assert "hours in a row" not in sent[0][1]
    assert "Cleared:" not in sent[0][1]

    # Hour 2 (count=2): adds ", 2 hours in a row" — MUST NOT emit a false "Cleared:" or duplicate alert!
    tick(1, {"hl_books": {"at": "2026-12-02T01:30:00+00:00", "type": "KeyError", "count": 2}})
    assert len(sent) == 1, f"false alert/cleared on hour 2: {sent[1:]}"

    # Hour 3 (count=3): still failing — still silent
    tick(2, {"hl_books": {"at": "2026-12-02T02:30:00+00:00", "type": "KeyError", "count": 3}})
    assert len(sent) == 1, f"false alert/cleared on hour 3: {sent[1:]}"

    # Hour 4: step recovers -> NOW emits exactly one Cleared message
    tick(3, {})
    assert len(sent) == 2
    assert sent[1][1].startswith("APEX: Cleared: hourly step hl_books failed")


def test_r070_kind_strips_streaks_normalizes_plurals_and_migrates_legacy_state(isolated_alerts, monkeypatch):
    k = H._kind
    # Hourly step failure across 1, 1 explicit, 2, 12 hours in a row
    s1 = "hourly step hl_books failed at 2026-12-02T00:30 UTC (KeyError): read logs/fund_tick.log"
    s1_explicit = "hourly step hl_books failed at 2026-12-02T00:30 UTC (KeyError), 1 hour in a row: read logs/fund_tick.log"
    s2 = "hourly step hl_books failed at 2026-12-02T01:30 UTC (KeyError), 2 hours in a row: read logs/fund_tick.log"
    s12 = "hourly step hl_books failed at 2026-12-02T11:30 UTC (KeyError), 12 hours in a row: read logs/fund_tick.log"
    assert k(s1) == k(s1_explicit) == k(s2) == k(s12)

    # Distinct step name or distinct error type stays distinct
    s_other_step = "hourly step hl_other failed at 2026-12-02T01:30 UTC (KeyError), 2 hours in a row: read logs/fund_tick.log"
    s_other_err = "hourly step hl_books failed at 2026-12-02T01:30 UTC (ValueError), 2 hours in a row: read logs/fund_tick.log"
    assert k(s1) != k(s_other_step)
    assert k(s1) != k(s_other_err)

    # Recorder disk skip: "(1 start in a row)" == "(2 starts in a row)" == "(1175 starts in a row)"
    r1 = "the market recorder is SKIPPING for disk: 2.1 GB free, under its 3 GB floor. No tape since 2026-11-29 00:05 UTC (1 start in a row); free space"
    r2 = "the market recorder is SKIPPING for disk: 2.0 GB free, under its 3 GB floor. No tape since 2026-11-29 00:05 UTC (2 starts in a row); free space"
    r3 = "the market recorder is SKIPPING for disk: 1.9 GB free, under its 3 GB floor. No tape since 2026-11-29 00:05 UTC (1175 starts in a row); free space"
    assert k(r1) == k(r2) == k(r3)

    # Failed order detail: ", 1 cycle in a row" == ", 2 cycles in a row"
    f1 = "stack_max testnet copy's latest cycle had 1 failed orders (SPX: no resting order inside the price band, 1 cycle in a row)"
    f2 = "stack_max testnet copy's latest cycle had 1 failed orders (SPX: no resting order inside the price band, 2 cycles in a row)"
    assert k(f1) == k(f2)

    # Plain streak singular/plural: "for 1 hour in a row" == "for 3 hours in a row"
    assert k("failed for 1 hour in a row") == k("failed for 3 hours in a row")

    # Idempotence on all samples
    for sample in (s1, s2, r1, r2, f1, f2):
        assert k(k(sample)) == k(sample)

    # Legacy state file containing old-format ", # hours in a row" key does NOT emit false Cleared after upgrade
    alerts_path = isolated_alerts / "hl_alerts.json"
    legacy_key = "hourly step hl_books failed at # UTC (KeyError), # hours in a row: read logs/fund_tick.log"
    alerts_path.write_text(json.dumps({
        "problems": [legacy_key],
        "texts": {legacy_key: s2},
        "told_at": {legacy_key: T0.isoformat()},
    }), encoding="utf-8")
    sent = []
    monkeypatch.setattr(H, "check", lambda **kw: ([], [s12]))
    H.alert(alerts_path, notify=lambda text: sent.append(text) or {"phone": "sent"}, now=T0 + pd.Timedelta(hours=1))
    assert sent == [], f"unexpected alert/cleared on legacy state migration: {sent}"


# ================================================================================================ R-237 / SPEED-9
def test_r237_loopback_tls_server_sets_tcp_nodelay_on_accepted_sockets(tmp_path):
    pytest.importorskip("cryptography")
    from apex.live import pooled_http as P

    srv = LB.LoopbackTlsServer(tmp_path)
    observed_nodelay = []
    orig_finish = srv.httpd.finish_request

    def spy_finish_request(request, client_address):
        observed_nodelay.append(request.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))
        return orig_finish(request, client_address)

    srv.httpd.finish_request = spy_finish_request
    try:
        # Listening socket also enables TCP_NODELAY so accepted sockets inherit it before TLS handshake
        assert srv.httpd.socket.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) != 0

        resolver = lambda host, port: [LB.PUBLIC_IP]  # noqa: E731
        warm = P.PooledMainnetHttpClient(allow_network=True, resolver=resolver, connection_factory=srv.factory())
        cold = P.PooledMainnetHttpClient(allow_network=True, resolver=resolver, connection_factory=srv.factory(), max_idle_per_host=0)
        try:
            for endpoint in ("/info", "/exchange", "/info"):
                status, raw = warm.request(
                    "POST",
                    f"https://api.hyperliquid.xyz{endpoint}",
                    {"Content-Type": "application/json"},
                    '{"type":"orderStatus"}',
                )
                assert status == 200 and json.loads(raw)

            status, raw = cold.request(
                "POST",
                "https://api.hyperliquid.xyz/exchange",
                {"Content-Type": "application/json"},
                '{"type":"order"}',
            )
            assert status == 200 and json.loads(raw)["status"] == "ok"
        finally:
            warm.close()
            cold.close()
    finally:
        srv.close()

    assert len(observed_nodelay) >= 2, f"expected >= 2 accepted sockets, got {observed_nodelay}"
    assert all(flag != 0 for flag in observed_nodelay), f"TCP_NODELAY not set on accepted sockets: {observed_nodelay}"


def test_w67_edited_files_are_pure_lane_a_and_lf():
    from scripts.check_lane_guard import evaluate_paths

    files = [
        "apex/hl_status.py",
        "apex/latency_bench.py",
        "tests/test_w67_alert_tiers_and_bench_nodelay.py",
        "tests/test_w65_phone_alerts.py",
    ]
    res = evaluate_paths(files)
    assert res["verdict"] == "PASS_LANE_A", res
    assert res["lane_b_files"] == []
    for rel in files:
        assert b"\r\n" not in (ROOT / rel).read_bytes(), f"{rel} has CRLF line endings"
