"""Offline deterministic unit & security tests for apex/ops_incident_sentinel.py."""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

from apex import ops_incident_sentinel as S


FIXED_NOW_TS = 1_795_331_200.0  # 2026-11-22T07:06:40Z (deterministic UTC fixture)


def _healthy_telemetry() -> Dict[str, Any]:
    """Complete healthy telemetry snapshot where all 12 production invariants pass."""
    return {
        "scope": "mainnet",
        "feed_age_s": 2.5,
        "tape_age_s": 30.0,
        "targets_age_h": 4.0,
        "ws_disconnects_5m": 0,
        "clock_skew_ms": 42.0,
        "clock_measurement_age_h": 0.5,
        "rate_limit_utilization": 0.20,
        "http_429_count_5m": 0,
        "margin_utilization": 0.35,
        "adl_priority_score": 0.25,
        "kill_switch_desync": False,
        "halt_unack_s": 0.0,
        "flatten_unack_s": 0.0,
        "flatten_incomplete": False,
        "armed_but_loop_dead": False,
        "disarmed_with_open_positions": False,
        "reconciliation_drift_usd": 0.50,
        "reconciliation_drift_bps": 1.0,
        "foreign_fills_detected": 0,
        "unmatched_open_orders": 0,
        "live_slippage_bps": 3.8,
        "runner_heartbeat_age_s": 45.0,
        "mainnet_alive_age_s": 45.0,
        "fast_watch_age_s": 60.0,
        "testnet_alive_age_s": 600.0,
        "disk_free_gb": 180.0,
        "disk_used_pct": 42.0,
        "memory_used_pct": 48.0,
        "commit_free_gb": 24.0,
        "security_posture_ok": True,
        "security_regressions": [],
        "api_wallet_days_left": 90.0,
        "tls_cert_days_left": 60.0,
        "unsigned_arm_detected": False,
        "secret_exposure_detected": False,
        "unauthenticated_bind_detected": False,
    }


# --------------------------------------------------------------------------- Healthy baseline & determinism


def test_healthy_telemetry_passes_all_12_invariants_deterministically() -> None:
    tel = _healthy_telemetry()
    d1 = S.evaluate_desk_health(tel, now_ts=FIXED_NOW_TS)
    d2 = S.evaluate_desk_health(tel, now_ts=FIXED_NOW_TS)

    assert d1 == d2
    assert d1.level == "NOMINAL"
    assert d1.highest_severity == "INFO"
    assert d1.incidents == ()
    assert d1.evaluated_invariants == S.INVARIANT_NAMES
    assert len(d1.evaluated_invariants) == 12
    assert all(status == "PASS" for status in d1.invariant_statuses.values())
    assert d1.mutated_live_state is False
    assert d1.advisory_only is True

    # Strictly JSON-safe (RFC 8259, no NaN/Inf)
    encoded = json.dumps(d1.to_dict(), allow_nan=False, sort_keys=True)
    assert '"mutated_live_state": false' in encoded
    assert '"level": "NOMINAL"' in encoded


# --------------------------------------------------------------------------- All 12 invariants boundary tests


@pytest.mark.parametrize(
    ("invariant", "breach_patch", "expected_severity", "expected_level"),
    [
        ("feed_staleness", {"feed_age_s": 30.0}, "P2", "DEGRADED_ALERT"),
        ("feed_staleness", {"feed_age_s": 120.0}, "P1", "AUTO_PAUSE_ENTRIES_RECOMMENDED"),
        ("feed_staleness", {"feed_age_s": 600.0}, "P0", "HALT_RECOMMENDED"),
        ("ws_disconnect_storm", {"ws_disconnects_5m": 3}, "P2", "DEGRADED_ALERT"),
        ("ws_disconnect_storm", {"ws_disconnects_5m": 6}, "P1", "AUTO_PAUSE_ENTRIES_RECOMMENDED"),
        ("ws_disconnect_storm", {"ws_disconnects_5m": 12}, "P0", "HALT_RECOMMENDED"),
        ("clock_skew_ms", {"clock_skew_ms": -1000.0}, "P2", "DEGRADED_ALERT"),
        ("clock_skew_ms", {"clock_skew_ms": 5000.0}, "P1", "AUTO_PAUSE_ENTRIES_RECOMMENDED"),
        ("clock_skew_ms", {"clock_skew_ms": -10000.0}, "P0", "HALT_RECOMMENDED"),
        ("rate_limit_exhaustion", {"rate_limit_utilization": 0.75}, "P2", "DEGRADED_ALERT"),
        ("rate_limit_exhaustion", {"rate_limit_utilization": 0.90}, "P1", "AUTO_PAUSE_ENTRIES_RECOMMENDED"),
        ("rate_limit_exhaustion", {"http_429_count_5m": 10}, "P0", "HALT_RECOMMENDED"),
        ("margin_utilization_spike", {"margin_utilization": 0.70}, "P2", "DEGRADED_ALERT"),
        ("margin_utilization_spike", {"margin_utilization": 0.80}, "P1", "AUTO_PAUSE_ENTRIES_RECOMMENDED"),
        ("margin_utilization_spike", {"margin_utilization": 0.90}, "P0", "HALT_RECOMMENDED"),
        ("margin_utilization_spike", {"margin_utilization": 0.95}, "P0", "EMERGENCY_FLATTEN_RECOMMENDED"),
        ("adl_priority_spike", {"adl_priority_score": 1.5}, "P2", "DEGRADED_ALERT"),
        ("adl_priority_spike", {"adl_priority_score": 3.0}, "P1", "AUTO_PAUSE_ENTRIES_RECOMMENDED"),
        ("adl_priority_spike", {"adl_priority_score": 5.0}, "P0", "HALT_RECOMMENDED"),
        ("kill_switch_desync", {"halt_unack_s": 360.0}, "P2", "DEGRADED_ALERT"),
        ("kill_switch_desync", {"disarmed_with_open_positions": True}, "P1", "AUTO_PAUSE_ENTRIES_RECOMMENDED"),
        ("kill_switch_desync", {"halt_unack_s": 600.0}, "P0", "HALT_RECOMMENDED"),
        ("kill_switch_desync", {"flatten_unack_s": 600.0}, "P0", "EMERGENCY_FLATTEN_RECOMMENDED"),
        ("kill_switch_desync", {"kill_switch_desync": True}, "P0", "EMERGENCY_FLATTEN_RECOMMENDED"),
        ("reconciliation_drift", {"reconciliation_drift_usd": 25.0}, "P2", "DEGRADED_ALERT"),
        ("reconciliation_drift", {"reconciliation_drift_usd": 100.0}, "P1", "AUTO_PAUSE_ENTRIES_RECOMMENDED"),
        ("reconciliation_drift", {"foreign_fills_detected": 1}, "P0", "HALT_RECOMMENDED"),
        ("reconciliation_drift", {"reconciliation_drift_usd": 1000.0}, "P0", "EMERGENCY_FLATTEN_RECOMMENDED"),
        ("live_slippage_blowout", {"live_slippage_bps": 15.0}, "P2", "DEGRADED_ALERT"),
        ("live_slippage_blowout", {"live_slippage_bps": 35.0}, "P1", "AUTO_PAUSE_ENTRIES_RECOMMENDED"),
        ("live_slippage_blowout", {"live_slippage_bps": 75.0}, "P0", "HALT_RECOMMENDED"),
        ("runner_heartbeat_missed", {"runner_heartbeat_age_s": 360.0}, "P2", "DEGRADED_ALERT"),
        ("runner_heartbeat_missed", {"runner_heartbeat_age_s": 600.0}, "P1", "AUTO_PAUSE_ENTRIES_RECOMMENDED"),
        ("runner_heartbeat_missed", {"runner_heartbeat_age_s": 1200.0}, "P0", "HALT_RECOMMENDED"),
        ("disk_memory_pressure", {"disk_free_gb": 40.0}, "P2", "DEGRADED_ALERT"),
        ("disk_memory_pressure", {"memory_used_pct": 92.0}, "P1", "AUTO_PAUSE_ENTRIES_RECOMMENDED"),
        ("disk_memory_pressure", {"disk_free_gb": 5.0}, "P0", "HALT_RECOMMENDED"),
        ("security_posture_regression", {"api_wallet_days_left": 14.0}, "P2", "DEGRADED_ALERT"),
        ("security_posture_regression", {"security_posture_ok": False}, "P1", "AUTO_PAUSE_ENTRIES_RECOMMENDED"),
        ("security_posture_regression", {"unsigned_arm_detected": True}, "P0", "HALT_RECOMMENDED"),
    ],
)
def test_each_invariant_triggers_cleanly_on_boundary_breach(
    invariant: str,
    breach_patch: Dict[str, Any],
    expected_severity: str,
    expected_level: str,
) -> None:
    tel = _healthy_telemetry()
    tel.update(breach_patch)

    decision = S.evaluate_desk_health(tel, now_ts=FIXED_NOW_TS)
    assert decision.mutated_live_state is False
    assert decision.level == expected_level
    assert decision.highest_severity == expected_severity
    assert len(decision.incidents) == 1

    inc = decision.incidents[0]
    assert inc.invariant == invariant
    assert inc.severity == expected_severity
    assert inc.recommended_level == expected_level
    assert decision.invariant_statuses[invariant] == f"BREACH:{expected_severity}"
    assert "\n" not in inc.diagnosis
    assert inc.diagnosis.endswith(".")
    assert len(inc.runbook_command) > 5
    assert len(inc.fingerprint) == 16
    json.dumps(decision.to_dict(), allow_nan=False)


def test_nested_kill_status_snapshot_and_corrupt_nan_fail_closed() -> None:
    # Nested apex.app.kill_status.snapshot() format (Audit A9)
    tel = _healthy_telemetry()
    tel["kill_status"] = {
        "mainnet": {
            "armed": True,
            "loop_alive": False,
            "halt": {"active": False, "acknowledged": False, "status": "inactive"},
            "flatten": {"active": False, "acknowledged": False, "status": "inactive"},
        }
    }
    decision = S.evaluate_desk_health(tel, now_ts=FIXED_NOW_TS)
    assert decision.level == "EMERGENCY_FLATTEN_RECOMMENDED"
    assert decision.incidents[0].invariant == "kill_switch_desync"
    assert "app.hyperliquid.xyz" in decision.incidents[0].runbook_command

    # NaN / Inf telemetry MUST fail closed rather than silently passing
    corrupt = _healthy_telemetry()
    corrupt["margin_utilization"] = float("nan")
    corrupt_decision = S.evaluate_desk_health(corrupt, now_ts=FIXED_NOW_TS)
    assert corrupt_decision.level == "AUTO_PAUSE_ENTRIES_RECOMMENDED"
    assert corrupt_decision.incidents[0].invariant == "margin_utilization_spike"
    assert corrupt_decision.incidents[0].severity == "P1"
    # JSON serialization must remain strictly valid RFC 8259
    json.dumps(corrupt_decision.to_dict(), allow_nan=False)


# --------------------------------------------------------------------------- 5-tier Escalation State Machine


def test_escalation_state_machine_maps_highest_severity_accurately() -> None:
    # Tier 0: NOMINAL
    t0 = _healthy_telemetry()
    assert S.evaluate_desk_health(t0, now_ts=FIXED_NOW_TS).level == "NOMINAL"

    # Tier 1: Multiple P2s -> DEGRADED_ALERT
    t1 = _healthy_telemetry()
    t1.update({"feed_age_s": 40.0, "ws_disconnects_5m": 4})
    d1 = S.evaluate_desk_health(t1, now_ts=FIXED_NOW_TS)
    assert d1.level == "DEGRADED_ALERT"
    assert d1.highest_severity == "P2"
    assert len(d1.incidents) == 2

    # Tier 2: P2 + P1 -> AUTO_PAUSE_ENTRIES_RECOMMENDED, P1 sorted first
    t2 = dict(t1, live_slippage_bps=40.0)
    d2 = S.evaluate_desk_health(t2, now_ts=FIXED_NOW_TS)
    assert d2.level == "AUTO_PAUSE_ENTRIES_RECOMMENDED"
    assert d2.highest_severity == "P1"
    assert d2.incidents[0].invariant == "live_slippage_blowout"

    # Tier 3: P2 + P1 + P0 halt-class -> HALT_RECOMMENDED
    t3 = dict(t2, clock_skew_ms=12500.0)
    d3 = S.evaluate_desk_health(t3, now_ts=FIXED_NOW_TS)
    assert d3.level == "HALT_RECOMMENDED"
    assert d3.highest_severity == "P0"
    assert d3.incidents[0].invariant == "clock_skew_ms"

    # Tier 4: P2 + P1 + P0 halt-class + P0 flatten-class -> EMERGENCY_FLATTEN_RECOMMENDED
    t4 = dict(t3, margin_utilization=0.96)
    d4 = S.evaluate_desk_health(t4, now_ts=FIXED_NOW_TS)
    assert d4.level == "EMERGENCY_FLATTEN_RECOMMENDED"
    assert d4.highest_severity == "P0"
    assert d4.incidents[0].invariant == "margin_utilization_spike"
    assert d4.mutated_live_state is False


# --------------------------------------------------------------------------- SSRF-Safe Webhook URL Validator (Audit L-03)


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://hc-ping.com/abcd-1234",
        "http://hooks.slack.com/services/T0/B0/X",
        "https://127.0.0.1/hook",
        "https://127.0.0.1:8765/api/control",
        "https://localhost/hook",
        "https://sub.localhost/hook",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.1/internal",
        "https://172.16.0.5/internal",
        "https://192.168.1.10/router",
        "https://100.64.1.5/tailscale-cgnat",
        "https://100.127.255.254/tailscale-upper",
        "https://[::1]/loopback-v6",
        "https://[::ffff:127.0.0.1]/mapped-loopback",
        "https://[::ffff:100.64.1.5]/mapped-cgnat",
        "https://[fe80::1]/link-local-v6",
        "https://[fc00::1]/ula-v6",
        "https://2130706433/decimal-loopback",
        "https://0x7f000001/hex-loopback",
        "https://0177.0.0.1/octal-loopback",
        "https://127.1/short-loopback",
        "https://evil.example/exfiltrate",
        "https://hc-ping.com.evil.example/trick",
        "https://hc-ping.com@127.0.0.1/userinfo-trick",
        "https://my-host.tail1234.ts.net/api",
        "https://hc-ping.com:8443/non-standard-port",
        "file:///etc/passwd",
        "gopher://127.0.0.1:6379/_INFO",
        "",
        "https://hc-ping.com/with space",
    ],
)
def test_validate_webhook_url_blocks_ssrf_and_unlisted_hosts(bad_url: str) -> None:
    with pytest.raises(S.WebhookValidationError):
        S.validate_webhook_url(bad_url)
    ok, reason = S.check_webhook_url(bad_url)
    assert ok is False
    assert reason != "ok"


@pytest.mark.parametrize(
    "good_url",
    [
        "https://hc-ping.com/12345678-1234-1234-1234-1234567890ab",
        "https://hc-ping.com:443/12345678-1234-1234-1234-1234567890ab",
        "https://ntfy.sh/apex-private-topic-example",
        "https://hooks.slack.com/services/T00000000/B00000000/XXXXXXXXXXXXXXXX",
        "https://discord.com/api/webhooks/1234567890/abcdefghijkl",
        "https://api.telegram.org/bot123456:ABCDEFGH12345678/sendMessage",
        "https://events.pagerduty.com/v2/enqueue",
    ],
)
def test_validate_webhook_url_accepts_public_allowlisted_https_urls(good_url: str) -> None:
    validated = S.validate_webhook_url(good_url)
    assert validated == good_url
    ok, reason = S.check_webhook_url(good_url)
    assert ok is True
    assert reason == "ok"


def test_validate_webhook_url_blocks_private_targets_even_if_in_custom_allowlist() -> None:
    # Defense in depth: private/loopback/CGNAT/localhost MUST stay blocked even with custom allowed_hosts
    for internal in ("https://127.0.0.1/a", "https://100.64.1.5/b", "https://localhost/c", "https://[::1]/d"):
        with pytest.raises(S.WebhookValidationError):
            S.validate_webhook_url(internal, allowed_hosts=["127.0.0.1", "100.64.1.5", "localhost", "::1"])

    assert S.is_blocked_ip("100.64.1.5") is True
    assert S.is_blocked_ip("169.254.169.254") is True
    assert S.is_blocked_ip("10.0.0.1") is True
    assert S.is_blocked_ip("172.16.0.1") is True
    assert S.is_blocked_ip("192.168.1.1") is True
    assert S.is_blocked_ip("::1") is True
    assert S.is_blocked_ip("::ffff:127.0.0.1") is True
    assert S.is_blocked_ip("8.8.8.8") is False


# --------------------------------------------------------------------------- Secret redaction


def test_redact_alert_text_scrubs_secrets_and_masks_wallet_addresses() -> None:
    priv_key = "0x" + "a1b2c3d4" * 8
    bare_key = "deadbeef" * 8
    wallet = "0x1234567890abcdef1234567890abcdef1234abcd"
    raw = (
        f"key={priv_key} bare={bare_key} openai=sk-proj-SuperSecretKey999 "
        f"Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig "
        f"https://api.telegram.org/bot987654:SecretBotTokenXYZ/sendMessage?token=topsecret42&ok=1 "
        f"wallet={wallet}"
    )
    redacted = S.redact_alert_text(raw)

    assert priv_key not in redacted
    assert bare_key not in redacted
    assert "SuperSecretKey999" not in redacted
    assert "eyJhbGciOiJIUzI1NiJ9" not in redacted
    assert "SecretBotTokenXYZ" not in redacted
    assert "topsecret42" not in redacted
    assert wallet not in redacted

    assert "0x[REDACTED_64HEX]" in redacted
    assert "[REDACTED_64HEX]" in redacted
    assert "sk-[REDACTED]" in redacted
    assert "Bearer [REDACTED]" in redacted
    assert "/bot[REDACTED]/sendMessage" in redacted
    assert "token=[REDACTED]&ok=1" in redacted
    assert "0x1234...abcd" in redacted

    # Strictly idempotent
    assert S.redact_alert_text(redacted) == redacted


# --------------------------------------------------------------------------- AlertDispatcher dedup, backoff, P0 bypass & 4 channels


def test_dispatcher_suppresses_alert_storms_and_applies_exponential_backoff() -> None:
    disp = S.AlertDispatcher(base_cooldown_s=300.0, max_cooldown_s=1200.0, backoff_factor=2.0)
    url = "https://hooks.slack.com/services/T00/B00/XXXX"
    tel = _healthy_telemetry()
    tel["feed_age_s"] = 45.0  # P2 DEGRADED_ALERT

    # t=0: first alert dispatches
    d0 = S.evaluate_desk_health(tel, now_ts=1000.0)
    p0 = disp.dispatch(d0, channel="slack_webhook", target_url=url, now_ts=1000.0)
    assert p0 is not None
    assert p0.severity == "P2"
    assert p0.mutated_live_state is False
    assert p0.transmitted is False

    # t=10..299: storm of duplicates suppressed
    for offset in (10.0, 60.0, 180.0, 299.0):
        d_dup = S.evaluate_desk_health(tel, now_ts=1000.0 + offset)
        assert disp.dispatch(d_dup, channel="slack_webhook", target_url=url, now_ts=1000.0 + offset) is None

    # t=300: base cooldown elapsed -> dispatches (next cooldown backs off to 600s -> t=900)
    d300 = S.evaluate_desk_health(tel, now_ts=1300.0)
    p300 = disp.dispatch(d300, channel="slack_webhook", target_url=url, now_ts=1300.0)
    assert p300 is not None

    # t=600 (only +300s after 1300): suppressed by 600s backoff!
    assert disp.dispatch(S.evaluate_desk_health(tel, now_ts=1600.0), channel="slack_webhook", target_url=url, now_ts=1600.0) is None

    # t=900 (+600s after 1300): dispatches again
    assert disp.dispatch(S.evaluate_desk_health(tel, now_ts=1900.0), channel="slack_webhook", target_url=url, now_ts=1900.0) is not None

    stats = disp.stats()
    assert stats["total_dispatched"] == 3
    assert stats["total_suppressed"] == 5
    assert stats["mutated_live_state"] is False


def test_dispatcher_p0_escalation_bypasses_cooldown_and_quiet_hours() -> None:
    # Quiet hours 06:00-10:00 UTC; FIXED_NOW_TS is 07:06:40 UTC (inside quiet hours!)
    disp = S.AlertDispatcher(base_cooldown_s=600.0, quiet_hours_utc=(6, 10))
    url = "https://events.pagerduty.com/v2/enqueue"

    # During quiet hours, P2 is suppressed
    tel_p2 = _healthy_telemetry()
    tel_p2["margin_utilization"] = 0.72
    d_p2 = S.evaluate_desk_health(tel_p2, now_ts=FIXED_NOW_TS)
    assert disp.dispatch(d_p2, channel="pagerduty_v2", target_url=url, now_ts=FIXED_NOW_TS) is None
    assert disp.stats()["total_quiet_suppressed"] == 1

    # Outside quiet hours (12:00 UTC), P2 dispatches and starts 600s cooldown
    day_ts = FIXED_NOW_TS + 5 * 3600.0  # 12:06:40 UTC
    p_day = disp.dispatch(S.evaluate_desk_health(tel_p2, now_ts=day_ts), channel="pagerduty_v2", target_url=url, now_ts=day_ts)
    assert p_day is not None

    # 15 seconds later (well inside 600s cooldown), same invariant escalates to P0 HALT -> IMMEDIATE bypass!
    tel_p0_halt = _healthy_telemetry()
    tel_p0_halt["margin_utilization"] = 0.91
    p_halt = disp.dispatch(
        S.evaluate_desk_health(tel_p0_halt, now_ts=day_ts + 15.0),
        channel="pagerduty_v2",
        target_url=url,
        now_ts=day_ts + 15.0,
    )
    assert p_halt is not None
    assert p_halt.severity == "P0"
    assert p_halt.escalation_level == "HALT_RECOMMENDED"
    assert p_halt.escalation_bypass is True

    # 5 seconds later, escalates further to P0 EMERGENCY_FLATTEN -> IMMEDIATE bypass again!
    tel_p0_flat = _healthy_telemetry()
    tel_p0_flat["margin_utilization"] = 0.96
    p_flat = disp.dispatch(
        S.evaluate_desk_health(tel_p0_flat, now_ts=day_ts + 20.0),
        channel="pagerduty_v2",
        target_url=url,
        now_ts=day_ts + 20.0,
    )
    assert p_flat is not None
    assert p_flat.escalation_level == "EMERGENCY_FLATTEN_RECOMMENDED"
    assert p_flat.escalation_bypass is True

    # Fresh P0 during quiet hours MUST bypass quiet hours immediately!
    disp_quiet = S.AlertDispatcher(quiet_hours_utc=(6, 10))
    p_quiet_p0 = disp_quiet.dispatch(
        S.evaluate_desk_health(tel_p0_flat, now_ts=FIXED_NOW_TS),
        channel="pagerduty_v2",
        target_url=url,
        now_ts=FIXED_NOW_TS,
    )
    assert p_quiet_p0 is not None
    assert p_quiet_p0.bypass_quiet_hours is True
    assert p_quiet_p0.severity == "P0"


def test_dispatcher_formats_all_4_channels_redacted_and_rejects_ssrf() -> None:
    disp = S.AlertDispatcher()
    priv = "0x" + "f0e1d2c3" * 8
    wallet = "0x1234567890abcdef1234567890abcdef1234abcd"
    tel = _healthy_telemetry()
    tel["security_regressions"] = [f"key_leak sk-ant-secret987654321 Bearer jwt_secret_token {priv} {wallet}"]

    decision = S.evaluate_desk_health(tel, now_ts=FIXED_NOW_TS)
    assert decision.level == "HALT_RECOMMENDED"

    targets = [
        {"channel": "slack_webhook", "target_url": "https://hooks.slack.com/services/T1/B1/SECRET"},
        {"channel": "discord_webhook", "target_url": "https://discord.com/api/webhooks/111/222"},
        {
            "channel": "telegram_bot",
            "target_url": "https://api.telegram.org/bot123456:SuperSecretBotToken/sendMessage",
            "chat_id": "999001",
        },
        {
            "channel": "pagerduty_v2",
            "target_url": "https://events.pagerduty.com/v2/enqueue",
            "routing_key": "raw_pd_secret_key_should_not_appear",
        },
    ]

    payloads = disp.dispatch_many(decision, targets, now_ts=FIXED_NOW_TS)
    assert len(payloads) == 4
    by_channel = {p.channel: p for p in payloads}

    # Verify channel-specific structure
    assert "blocks" in by_channel["slack_webhook"].body
    assert "embeds" in by_channel["discord_webhook"].body
    assert by_channel["telegram_bot"].body["chat_id"] == "999001"
    assert "/bot[REDACTED]/sendMessage" in by_channel["telegram_bot"].target_url
    assert by_channel["pagerduty_v2"].body["payload"]["severity"] == "critical"
    assert by_channel["pagerduty_v2"].body["routing_key"] == "[REDACTED_ROUTING_KEY]"

    # Verify strict secret redaction & advisory-only invariants across ALL 4 payloads
    for p in payloads:
        assert p.mutated_live_state is False
        assert p.transmitted is False
        blob = json.dumps(p.to_dict(), allow_nan=False)
        assert priv not in blob
        assert "secret987654321" not in blob
        assert "jwt_secret_token" not in blob
        assert "SuperSecretBotToken" not in blob
        assert "raw_pd_secret_key_should_not_appear" not in blob
        assert wallet not in blob
        assert "0x1234...abcd" in blob

    # SSRF target URL must be rejected fail-closed even for dispatch
    with pytest.raises(S.WebhookValidationError):
        disp.dispatch(decision, channel="slack_webhook", target_url="https://169.254.169.254/latest/meta-data/")


# --------------------------------------------------------------------------- Fail-closed invariants & AST pure-stdlib check


def test_mutated_live_state_and_transmitted_cannot_be_set_true() -> None:
    with pytest.raises(ValueError, match="mutated_live_state"):
        S.EscalationDecision(
            level="NOMINAL",
            highest_severity="INFO",
            incidents=(),
            evaluated_invariants=S.INVARIANT_NAMES,
            invariant_statuses={k: "PASS" for k in S.INVARIANT_NAMES},
            summary="ok",
            recommended_actions=(),
            evaluated_at_utc="2026-11-22T07:06:40Z",
            evaluated_at_ts=FIXED_NOW_TS,
            mutated_live_state=True,
        )

    with pytest.raises(ValueError, match="transmitted"):
        S.AlertPayload(
            channel="slack_webhook",
            target_url="https://hooks.slack.com/services/T1/B1/X",
            target_host="hooks.slack.com",
            severity="P2",
            escalation_level="DEGRADED_ALERT",
            fingerprint="0123456789abcdef",
            title="t",
            text="x",
            body={"text": "x"},
            headers={"Content-Type": "application/json"},
            created_at_utc="2026-11-22T07:06:40Z",
            transmitted=True,
        )


def test_sub_boundary_aliases_custom_thresholds_and_wraparound_quiet_hours() -> None:
    # Just below every P2 threshold must remain NOMINAL
    just_under = {
        "feed_age_s": 29.99,
        "tape_age_s": 599.9,
        "targets_age_h": 35.9,
        "ws_disconnects_5m": 2,
        "clock_skew_ms": 999.9,
        "clock_measurement_age_h": 2.9,
        "rate_limit_utilization": 0.749,
        "http_429_count_5m": 0,
        "margin_utilization": 0.699,
        "adl_priority_score": 1.49,
        "halt_unack_s": 359.9,
        "flatten_unack_s": 359.9,
        "reconciliation_drift_usd": 24.99,
        "reconciliation_drift_bps": 24.99,
        "live_slippage_bps": 14.99,
        "runner_heartbeat_age_s": 359.9,
        "fast_watch_age_s": 599.9,
        "disk_free_gb": 40.1,
        "disk_used_pct": 84.9,
        "memory_used_pct": 84.9,
        "commit_free_gb": 8.1,
        "api_wallet_days_left": 14.1,
        "tls_cert_days_left": 14.1,
        "security_posture_ok": True,
    }
    nominal = S.evaluate_desk_health(just_under, now_ts=FIXED_NOW_TS)
    assert nominal.level == "NOMINAL"
    assert nominal.incidents == ()

    # NOMINAL produces None on dispatch
    disp = S.AlertDispatcher(quiet_hours_utc=(22, 6))
    assert disp.dispatch(nominal, channel="slack_webhook", target_url="https://hooks.slack.com/services/T/B/X") is None

    # Wrap-around quiet hours (22:00 -> 06:00 UTC): 23:00 UTC and 02:00 UTC are quiet; 07:06 UTC is not
    assert disp.is_quiet_hour(1_795_302_000.0) is True   # 2026-11-21T23:00:00Z
    assert disp.is_quiet_hour(1_795_312_800.0) is True   # 2026-11-22T02:00:00Z
    assert disp.is_quiet_hour(FIXED_NOW_TS) is False     # 2026-11-22T07:06:40Z

    # Derived telemetry aliases: bbo_age_ms, rate_limit_remaining, margin_used_usd/equity_usd, local_ts/exchange_ts
    derived = {
        "bbo_age_ms": 150_000.0,            # 150s -> P1 feed_staleness
        "rate_limit_remaining": 100.0,      # 1100/1200 = 91.7% -> P1 rate_limit_exhaustion
        "margin_used_usd": 4_600.0,
        "equity_usd": 5_000.0,              # 92% -> P0 HALT_RECOMMENDED
        "local_ts": 1_795_331_206.0,
        "exchange_ts": 1_795_331_200.0,     # 6000ms -> P1 clock_skew_ms
    }
    d_derived = S.evaluate_desk_health(derived, now_ts=FIXED_NOW_TS)
    assert d_derived.level == "HALT_RECOMMENDED"
    assert {inc.invariant for inc in d_derived.incidents} == {
        "feed_staleness",
        "rate_limit_exhaustion",
        "margin_utilization_spike",
        "clock_skew_ms",
    }

    # Custom thresholds override must not mutate DEFAULT_THRESHOLDS
    orig_p2 = S.DEFAULT_THRESHOLDS["live_slippage_blowout"]["slippage_p2_bps"]
    custom = S.evaluate_desk_health(
        {"live_slippage_bps": 8.0},
        thresholds={"live_slippage_blowout": {"slippage_p2_bps": 5.0}},
        now_ts=FIXED_NOW_TS,
    )
    assert custom.level == "DEGRADED_ALERT"
    assert S.DEFAULT_THRESHOLDS["live_slippage_blowout"]["slippage_p2_bps"] == orig_p2


def test_ast_pure_stdlib_zero_socket_zero_io() -> None:
    module_path = Path(__file__).resolve().parents[1] / "apex" / "ops_incident_sentinel.py"
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(module_path))

    forbidden_modules = {
        "socket",
        "ssl",
        "http",
        "urllib.request",
        "requests",
        "httpx",
        "aiohttp",
        "websockets",
        "subprocess",
        "smtplib",
        "ftplib",
        "telnetlib",
        "xmlrpc",
        "asyncio",
        "multiprocessing",
        "os",
        "pathlib",
        "shutil",
        "tempfile",
        "importlib",
        "pandas",
        "numpy",
    }
    stdlib_names = getattr(sys, "stdlib_module_names", frozenset())

    imported_roots = set()
    imported_full = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_full.add(alias.name)
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module != "apex.trials":
            assert node.level == 0, "sentinel module must not use relative imports"
            if node.module:
                imported_full.add(node.module)
                imported_roots.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"open", "exec", "eval", "__import__"}, (
                f"forbidden builtin call {node.func.id!r} in pure offline sentinel"
            )

    # Every imported root module must be in Python stdlib (plus __future__)
    if stdlib_names:
        non_stdlib = imported_roots - set(stdlib_names) - {"__future__"}
        assert not non_stdlib, f"non-stdlib imports found: {sorted(non_stdlib)}"

    # Zero socket, network, subprocess, or disk I/O modules allowed
    offending = (imported_roots | imported_full) & forbidden_modules
    assert not offending, f"forbidden I/O/network modules imported: {sorted(offending)}"
