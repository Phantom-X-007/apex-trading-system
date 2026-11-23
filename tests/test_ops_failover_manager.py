"""Offline deterministic unit, split-brain, failover, canary & AST security tests for apex/ops_failover_manager.py."""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

from apex import ops_failover_manager as M


BASE_NOW_MS = 1_795_331_200_000  # 2026-11-22T07:06:40.000Z (deterministic UTC fixture)


def _tokyo_healthy(**overrides: Any) -> M.HostHealth:
    kwargs: Dict[str, Any] = {
        "host_id": "tokyo-primary",
        "region": "ap-northeast-1",
        "role": "primary",
        "venue_rtt_ms": {
            "hyperliquid": 8.0,
            "binance": 10.0,
            "bybit": 65.0,
            "okx": 45.0,
            "deribit": 125.0,
            "intafaced": 14.0,
        },
        "packet_loss_pct": 0.0,
        "clock_skew_ms": 12.0,
        "security_posture_ok": True,
        "reachable": True,
        "process_healthy": True,
        "heartbeat_age_ms": 500.0,
        "kill_switch_active": False,
        "funded_key_isolated": True,
        "ledger_hash_synced": True,
    }
    kwargs.update(overrides)
    return M.HostHealth(**kwargs)


def _singapore_healthy(**overrides: Any) -> M.HostHealth:
    kwargs: Dict[str, Any] = {
        "host_id": "singapore-standby",
        "region": "ap-southeast-1",
        "role": "standby",
        "venue_rtt_ms": {
            "hyperliquid": 24.0,
            "binance": 22.0,
            "bybit": 12.0,
            "okx": 38.0,
            "deribit": 115.0,
            "intafaced": 26.0,
        },
        "packet_loss_pct": 0.02,
        "clock_skew_ms": -18.0,
        "security_posture_ok": True,
        "reachable": True,
        "process_healthy": True,
        "heartbeat_age_ms": 800.0,
        "kill_switch_active": False,
        "funded_key_isolated": True,
        "ledger_hash_synced": True,
    }
    kwargs.update(overrides)
    return M.HostHealth(**kwargs)


def _pc_healthy(**overrides: Any) -> M.HostHealth:
    kwargs: Dict[str, Any] = {
        "host_id": "pc-operator",
        "region": "local-pc",
        "role": "operator",
        "venue_rtt_ms": {
            "hyperliquid": 78.0,
            "binance": 62.0,
            "bybit": 58.0,
            "okx": 75.0,
            "deribit": 140.0,
            "intafaced": 85.0,
        },
        "packet_loss_pct": 0.1,
        "clock_skew_ms": 35.0,
        "security_posture_ok": True,
        "reachable": True,
        "process_healthy": True,
        "heartbeat_age_ms": 1_200.0,
        "kill_switch_active": False,
        "funded_key_isolated": True,
        "ledger_hash_synced": True,
    }
    kwargs.update(overrides)
    return M.HostHealth(**kwargs)


def _baseline_metrics(**overrides: Any) -> Dict[str, Any]:
    data: Dict[str, Any] = {
        "digest": "sha256:baseline0001",
        "error_rate": 0.001,
        "p99_latency_ms": 48.0,
        "slippage_bps": 3.8,
        "reconciliation_drift_usd": 0.25,
        "reconciliation_drift_bps": 0.5,
    }
    data.update(overrides)
    return data


def _canary_metrics(**overrides: Any) -> Dict[str, Any]:
    data: Dict[str, Any] = {
        "digest": "sha256:canary0002",
        "sample_count": 120,
        "observation_minutes": 45.0,
        "error_rate": 0.0012,
        "p99_latency_ms": 51.0,
        "slippage_bps": 4.0,
        "reconciliation_drift_usd": 0.30,
        "reconciliation_drift_bps": 0.6,
        "foreign_fills_detected": 0,
    }
    data.update(overrides)
    return data


# --------------------------------------------------------------------------- 1. Monotonic Fencing-Token Lease Protocol


def test_lease_mutual_exclusion_blocks_standby_while_primary_active() -> None:
    store = M.LeaderLeaseStore(clock_skew_guard_ms=1_000)

    # Host A acquires initial lease
    ok_a, lease_a, reason_a = store.acquire_or_renew("tokyo-primary", now_ms=BASE_NOW_MS, ttl_ms=30_000)
    assert ok_a is True
    assert reason_a == "LEASE_ACQUIRED"
    assert lease_a.leader_host_id == "tokyo-primary"
    assert lease_a.fencing_token == 1
    assert lease_a.lease_epoch == 1
    assert lease_a.expires_at_ms == BASE_NOW_MS + 30_000
    assert lease_a.safe_until_ms == BASE_NOW_MS + 29_000
    assert lease_a.status == "ACTIVE"

    # Host A validates cleanly inside safe window
    valid_a, val_reason_a = store.validate_fencing_token("tokyo-primary", lease_a.fencing_token, now_ms=BASE_NOW_MS + 10_000)
    assert (valid_a, val_reason_a) == (True, "LEASE_VALID")

    # Host B attempts acquisition throughout Host A's active TTL -> MUST be rejected (mutual exclusion)
    for offset in (0, 5_000, 15_000, 29_999):
        ok_b, lease_b, reason_b = store.acquire_or_renew("singapore-standby", now_ms=BASE_NOW_MS + offset, ttl_ms=30_000)
        assert ok_b is False
        assert reason_b == "LEASE_HELD_BY_ACTIVE_LEADER"
        assert lease_b.leader_host_id == "tokyo-primary"
        assert lease_b.fencing_token == 1
        assert lease_b.lease_epoch == 1

    # Host B presenting Host A's token MUST fail validation
    valid_b, val_reason_b = store.validate_fencing_token("singapore-standby", 1, now_ms=BASE_NOW_MS + 15_000)
    assert (valid_b, val_reason_b) == (False, "FENCING_TOKEN_HOST_MISMATCH")

    # Host A renews before expiry -> keeps same fencing_token & lease_epoch, extends TTL
    ok_ren, lease_ren, reason_ren = store.acquire_or_renew("tokyo-primary", now_ms=BASE_NOW_MS + 20_000, ttl_ms=30_000)
    assert ok_ren is True
    assert reason_ren == "LEASE_RENEWED"
    assert lease_ren.fencing_token == 1
    assert lease_ren.lease_epoch == 1
    assert lease_ren.renewal_count == 1
    assert lease_ren.expires_at_ms == BASE_NOW_MS + 50_000


def test_lease_expiry_takeover_fences_stale_primary_immediately() -> None:
    store = M.LeaderLeaseStore(clock_skew_guard_ms=1_000)

    ok_a, lease_a, _ = store.acquire_or_renew("tokyo-primary", now_ms=BASE_NOW_MS, ttl_ms=30_000)
    assert ok_a is True and lease_a.fencing_token == 1

    # Inside clock-skew dead-band [29_000, 30_000): Host A refuses execution AND Host B still blocked!
    deadband_ts = BASE_NOW_MS + 29_500
    valid_deadband, reason_deadband = store.validate_fencing_token("tokyo-primary", 1, now_ms=deadband_ts)
    assert (valid_deadband, reason_deadband) == (False, "CLOCK_SKEW_GUARD_EXCEEDED")
    allowed, gate_action, _ = M.execution_gate(store, "tokyo-primary", 1, now_ms=deadband_ts)
    assert (allowed, gate_action) == (False, "REFUSE_EXECUTION")

    ok_b_early, _, reason_b_early = store.acquire_or_renew("singapore-standby", now_ms=deadband_ts, ttl_ms=30_000)
    assert ok_b_early is False
    assert reason_b_early == "LEASE_HELD_BY_ACTIVE_LEADER"

    # At exact TTL expiry (BASE_NOW_MS + 30_000): before takeover, Host A fails LEASE_EXPIRED
    expiry_ts = BASE_NOW_MS + 30_000
    valid_exp, reason_exp = store.validate_fencing_token("tokyo-primary", 1, now_ms=expiry_ts)
    assert (valid_exp, reason_exp) == (False, "LEASE_EXPIRED")

    # Host B acquires after TTL expiry -> strictly higher fencing_token and lease_epoch
    ok_b, lease_b, reason_b = store.acquire_or_renew("singapore-standby", now_ms=expiry_ts, ttl_ms=30_000)
    assert ok_b is True
    assert reason_b == "LEASE_ACQUIRED_AFTER_EXPIRY"
    assert lease_b.leader_host_id == "singapore-standby"
    assert lease_b.fencing_token == 2
    assert lease_b.fencing_token > lease_a.fencing_token
    assert lease_b.lease_epoch == 2
    assert lease_b.previous_leader_host_id == "tokyo-primary"

    # Stale Host A wakes up after partition -> MUST IMMEDIATELY fail FENCING_TOKEN_STALE -> REFUSE_EXECUTION!
    valid_stale, reason_stale = store.validate_fencing_token("tokyo-primary", lease_a.fencing_token, now_ms=expiry_ts + 100)
    assert (valid_stale, reason_stale) == (False, "FENCING_TOKEN_STALE")
    allowed_stale, gate_stale, gate_reason = M.execution_gate(store, "tokyo-primary", lease_a.fencing_token, now_ms=expiry_ts + 100)
    assert (allowed_stale, gate_stale, gate_reason) == (False, "REFUSE_EXECUTION", "FENCING_TOKEN_STALE")

    # Host B validates cleanly with new fencing token
    allowed_b, gate_b, reason_gate_b = M.execution_gate(store, "singapore-standby", lease_b.fencing_token, now_ms=expiry_ts + 100)
    assert (allowed_b, gate_b, reason_gate_b) == (True, "ALLOW_EXECUTION", "LEASE_VALID")


def test_voluntary_handoff_increments_fencing_token_monotonically_and_blocks_non_leader_eviction() -> None:
    store = M.LeaderLeaseStore(clock_skew_guard_ms=500)
    t0 = BASE_NOW_MS

    ok_a, lease_a, _ = store.acquire_or_renew("tokyo-primary", now_ms=t0, ttl_ms=30_000)
    assert ok_a is True and lease_a.fencing_token == 1

    # Non-leader MUST NOT be able to evict active leader
    evict_ok, evict_state, evict_reason = store.voluntary_step_down("singapore-standby", 1, now_ms=t0 + 1_000)
    assert evict_ok is False
    assert evict_reason == "STEP_DOWN_REJECTED_NOT_LEADER"
    assert evict_state.leader_host_id == "tokyo-primary"

    # Active leader voluntarily steps down -> old token immediately becomes FENCING_TOKEN_STALE
    sd_ok, sd_state, sd_reason = store.voluntary_step_down("tokyo-primary", lease_a.fencing_token, now_ms=t0 + 2_000)
    assert sd_ok is True
    assert sd_reason == "VOLUNTARY_STEP_DOWN"
    assert sd_state.status == "STEPPED_DOWN"
    assert sd_state.leader_host_id is None
    assert sd_state.previous_leader_host_id == "tokyo-primary"

    assert store.validate_fencing_token("tokyo-primary", lease_a.fencing_token, now_ms=t0 + 2_001) == (
        False,
        "FENCING_TOKEN_STALE",
    )

    # Standby immediately acquires without waiting for old 30s TTL -> fencing_token increments 1 -> 2
    ok_b, lease_b, reason_b = store.acquire_or_renew("singapore-standby", now_ms=t0 + 2_100, ttl_ms=30_000)
    assert ok_b is True
    assert reason_b == "LEASE_ACQUIRED_AFTER_STEP_DOWN"
    assert lease_b.fencing_token == 2
    assert lease_b.lease_epoch == 2

    # Second voluntary handoff back to Tokyo -> fencing_token increments 2 -> 3 (strictly monotonic, never reused)
    sd2_ok, _, _ = store.voluntary_step_down("singapore-standby", lease_b.fencing_token, now_ms=t0 + 5_000)
    assert sd2_ok is True
    ok_a2, lease_a2, _ = store.acquire_or_renew("tokyo-primary", now_ms=t0 + 5_100, ttl_ms=30_000)
    assert ok_a2 is True
    assert lease_a2.fencing_token == 3
    assert lease_a2.lease_epoch == 3
    assert lease_a.fencing_token < lease_b.fencing_token < lease_a2.fencing_token

    # Both prior tokens remain permanently dead
    assert store.validate_fencing_token("tokyo-primary", 1, now_ms=t0 + 5_200) == (False, "FENCING_TOKEN_STALE")
    assert store.validate_fencing_token("singapore-standby", 2, now_ms=t0 + 5_200) == (False, "FENCING_TOKEN_STALE")
    assert store.validate_fencing_token("tokyo-primary", 3, now_ms=t0 + 5_200) == (True, "LEASE_VALID")


def test_lease_clock_regression_and_atomic_file_persistence(tmp_path: Path) -> None:
    lease_file = tmp_path / "lease_state.json"
    store1 = M.LeaderLeaseStore(state_path=lease_file, clock_skew_guard_ms=1_000)

    ok1, lease1, _ = store1.acquire_or_renew("tokyo-primary", now_ms=BASE_NOW_MS + 10_000, ttl_ms=30_000)
    assert ok1 is True
    assert lease_file.exists()

    # Backward clock jump MUST be refused fail-closed
    ok_back, _, reason_back = store1.acquire_or_renew("tokyo-primary", now_ms=BASE_NOW_MS + 5_000, ttl_ms=30_000)
    assert ok_back is False
    assert reason_back == "CLOCK_REGRESSION_REFUSED"
    assert store1.validate_fencing_token("tokyo-primary", lease1.fencing_token, now_ms=BASE_NOW_MS + 5_000) == (
        False,
        "CLOCK_REGRESSION_DETECTED",
    )

    # Fresh store instance reloads persisted state atomically and preserves mutual exclusion & high-water token
    store2 = M.LeaderLeaseStore(state_path=lease_file, clock_skew_guard_ms=1_000)
    assert store2.current_lease() == lease1
    ok_b_blocked, _, reason_blocked = store2.acquire_or_renew("singapore-standby", now_ms=BASE_NOW_MS + 20_000, ttl_ms=30_000)
    assert ok_b_blocked is False
    assert reason_blocked == "LEASE_HELD_BY_ACTIVE_LEADER"

    ok_b_takeover, lease2, _ = store2.acquire_or_renew("singapore-standby", now_ms=BASE_NOW_MS + 40_000, ttl_ms=30_000)
    assert ok_b_takeover is True
    assert lease2.fencing_token == 2
    assert store1.validate_fencing_token("tokyo-primary", 1, now_ms=BASE_NOW_MS + 40_100) == (
        False,
        "FENCING_TOKEN_STALE",
    )

    # Tampered/corrupt persisted lease file MUST fail closed (never silently reset fencing_token to 0!)
    tampered = json.loads(lease_file.read_text(encoding="utf-8"))
    tampered["lease"]["fencing_token"] = 0
    lease_file.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(M.LeaseStoreCorruptError, match="checksum_sha256"):
        M.LeaderLeaseStore(state_path=lease_file)

    # Truncated torn file also fails closed
    lease_file.write_text("{truncated json", encoding="utf-8")
    with pytest.raises(M.LeaseStoreCorruptError, match="corrupt"):
        M.LeaderLeaseStore(state_path=lease_file)


# --------------------------------------------------------------------------- 2. Multi-Region Failover Matrix


def test_failover_keeps_healthy_primary_without_flapping() -> None:
    store = M.LeaderLeaseStore()
    _, lease, _ = store.acquire_or_renew("tokyo-primary", now_ms=BASE_NOW_MS, ttl_ms=30_000)
    hosts = [_tokyo_healthy(), _singapore_healthy(), _pc_healthy()]

    d1 = M.evaluate_failover(hosts, lease, now_ms=BASE_NOW_MS + 5_000)
    d2 = M.evaluate_failover(hosts, lease, now_ms=BASE_NOW_MS + 5_000)
    assert d1 == d2
    assert d1.action == "KEEP_PRIMARY"
    assert d1.target_host_id == "tokyo-primary"
    assert d1.current_leader_host_id == "tokyo-primary"
    assert d1.human_signoff_required is False
    assert d1.live_cutover_blocked_pending_signoff is False
    assert d1.mutated_live_state is False
    assert d1.advisory_only is True
    assert d1.disqualified_hosts == {}
    assert len(d1.host_rankings) == 3
    json.dumps(d1.to_dict(), allow_nan=False)


def test_failover_picks_lowest_latency_healthy_standby_on_primary_failure_or_clock_skew() -> None:
    store = M.LeaderLeaseStore()
    _, lease, _ = store.acquire_or_renew("tokyo-primary", now_ms=BASE_NOW_MS, ttl_ms=30_000)

    # Case A: Primary exceeds max_clock_skew_ms (250ms) -> pick lower-latency Singapore standby over PC operator
    hosts_skew = [
        _tokyo_healthy(clock_skew_ms=340.0),
        _pc_healthy(),
        _singapore_healthy(),
    ]
    decision_skew = M.evaluate_failover(
        hosts_skew,
        lease,
        now_ms=BASE_NOW_MS + 5_000,
        max_clock_skew_ms=250.0,
        max_rtt_ms=150.0,
        require_human_for_live_cutover=True,
    )
    assert decision_skew.action == "FAILOVER_TO_STANDBY"
    assert decision_skew.target_host_id == "singapore-standby"
    assert decision_skew.human_signoff_required is True
    assert decision_skew.live_cutover_blocked_pending_signoff is True
    assert decision_skew.mutated_live_state is False
    assert decision_skew.next_min_fencing_token == 2
    assert "tokyo-primary" in decision_skew.disqualified_hosts
    assert any("CLOCK_SKEW_EXCEEDED" in r for r in decision_skew.disqualified_hosts["tokyo-primary"])
    assert "human owner sign-off" in decision_skew.rationale.lower()
    assert len(decision_skew.required_signoff_steps) >= 3

    # Case B: Primary unreachable AND Singapore has worse RTT than PC -> picks lowest-latency healthy standby (PC!)
    hosts_rtt = [
        _tokyo_healthy(reachable=False),
        _singapore_healthy(
            venue_rtt_ms={
                "hyperliquid": 115.0,
                "binance": 110.0,
                "bybit": 105.0,
                "okx": 120.0,
                "deribit": 135.0,
                "intafaced": 115.0,
            }
        ),
        _pc_healthy(
            venue_rtt_ms={
                "hyperliquid": 25.0,
                "binance": 28.0,
                "bybit": 30.0,
                "okx": 32.0,
                "deribit": 60.0,
                "intafaced": 26.0,
            }
        ),
    ]
    decision_rtt = M.evaluate_failover(hosts_rtt, lease, now_ms=BASE_NOW_MS + 5_000, require_human_for_live_cutover=False)
    assert decision_rtt.action == "FAILOVER_TO_STANDBY"
    assert decision_rtt.target_host_id == "pc-operator"
    assert decision_rtt.human_signoff_required is False
    assert decision_rtt.live_cutover_blocked_pending_signoff is False
    assert decision_rtt.mutated_live_state is False
    json.dumps(decision_rtt.to_dict(), allow_nan=False)


def test_failover_returns_halt_no_healthy_host_when_all_hosts_fail_including_nan() -> None:
    store = M.LeaderLeaseStore()
    _, lease, _ = store.acquire_or_renew("tokyo-primary", now_ms=BASE_NOW_MS, ttl_ms=30_000)

    all_bad = [
        _tokyo_healthy(clock_skew_ms=float("nan")),  # NaN must fail closed!
        _singapore_healthy(security_posture_ok=False),
        _pc_healthy(
            venue_rtt_ms={
                "hyperliquid": 220.0,
                "binance": 210.0,
                "bybit": 200.0,
                "okx": 205.0,
                "deribit": 250.0,
                "intafaced": 190.0,
            }
        ),
    ]
    decision = M.evaluate_failover(all_bad, lease, now_ms=BASE_NOW_MS + 5_000)
    assert decision.action == "HALT_NO_HEALTHY_HOST"
    assert decision.target_host_id is None
    assert decision.human_signoff_required is True
    assert decision.live_cutover_blocked_pending_signoff is True
    assert decision.mutated_live_state is False
    assert set(decision.disqualified_hosts.keys()) == {"tokyo-primary", "singapore-standby", "pc-operator"}
    assert "CORRUPT_CLOCK_SKEW" in decision.disqualified_hosts["tokyo-primary"]
    assert "SECURITY_POSTURE_FAILED" in decision.disqualified_hosts["singapore-standby"]
    assert any("HYPERLIQUID_RTT_EXCEEDED" in r for r in decision.disqualified_hosts["pc-operator"])

    # Strictly RFC 8259 JSON-safe even when input contained NaN!
    encoded = json.dumps(decision.to_dict(), allow_nan=False)
    assert '"action": "HALT_NO_HEALTHY_HOST"' in encoded

    # Empty hosts list also fails closed
    empty_dec = M.evaluate_failover([], None, now_ms=BASE_NOW_MS)
    assert empty_dec.action == "HALT_NO_HEALTHY_HOST"
    assert empty_dec.target_host_id is None

    # Duplicate host_id fails closed with ValueError
    with pytest.raises(ValueError, match="duplicate host_id"):
        M.evaluate_failover([_tokyo_healthy(), _tokyo_healthy()], None, now_ms=BASE_NOW_MS)

    # Active kill switch disqualifies primary and triggers failover to healthy standby
    ks_dec = M.evaluate_failover(
        [_tokyo_healthy(kill_switch_active=True), _singapore_healthy(), _pc_healthy()],
        lease,
        now_ms=BASE_NOW_MS + 5_000,
    )
    assert ks_dec.action == "FAILOVER_TO_STANDBY"
    assert ks_dec.target_host_id == "singapore-standby"
    assert "KILL_SWITCH_ACTIVE" in ks_dec.disqualified_hosts["tokyo-primary"]


def test_default_in_memory_lease_store_never_touches_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail_write(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("in-memory LeaderLeaseStore must never perform disk writes")

    monkeypatch.setattr(M, "_atomic_write_json", _fail_write)
    store = M.LeaderLeaseStore()
    assert store.state_path is None
    ok1, l1, _ = store.acquire_or_renew("tokyo-primary", now_ms=BASE_NOW_MS, ttl_ms=30_000)
    assert ok1 is True
    ok2, _, _ = store.voluntary_step_down("tokyo-primary", l1.fencing_token, now_ms=BASE_NOW_MS + 1_000)
    assert ok2 is True
    ok3, l3, _ = store.acquire_or_renew("singapore-standby", now_ms=BASE_NOW_MS + 2_000, ttl_ms=30_000)
    assert ok3 is True and l3.fencing_token == 2
    assert store.validate_fencing_token("singapore-standby", 2, now_ms=BASE_NOW_MS + 3_000) == (True, "LEASE_VALID")


# --------------------------------------------------------------------------- 3. Zero-Downtime Canary Release Gate


def test_canary_gate_promotes_clean_candidate_and_holds_immature_or_mild_drift() -> None:
    base = _baseline_metrics()
    cand = _canary_metrics()

    promote = M.evaluate_canary_release(base, cand, security_audit_passed=True)
    assert promote.decision == "PROMOTE_CANARY"
    assert promote.security_audit_passed is True
    assert promote.rollback_reasons == ()
    assert promote.hold_reasons == ()
    assert promote.mutated_live_state is False
    assert promote.advisory_only is True
    assert promote.candidate_digest == "sha256:canary0002"
    json.dumps(promote.to_dict(), allow_nan=False)

    # Immature sample count -> HOLD_OBSERVE
    immature = M.evaluate_canary_release(base, _canary_metrics(sample_count=12), security_audit_passed=True)
    assert immature.decision == "HOLD_OBSERVE"
    assert any("insufficient_samples" in r for r in immature.hold_reasons)
    assert immature.rollback_reasons == ()

    # Mild yellow-zone slippage drift (+3.0 bps: >= 2.5 hold, < 5.0 rollback) -> HOLD_OBSERVE
    mild_drift = M.evaluate_canary_release(base, _canary_metrics(slippage_bps=6.8), security_audit_passed=True)
    assert mild_drift.decision == "HOLD_OBSERVE"
    assert any("slippage_elevated" in r for r in mild_drift.hold_reasons)

    # Missing required core metric -> HOLD_OBSERVE (never blindly promote)
    missing = _canary_metrics()
    del missing["slippage_bps"]
    missing_eval = M.evaluate_canary_release(base, missing, security_audit_passed=True)
    assert missing_eval.decision == "HOLD_OBSERVE"
    assert "missing_required_metric:slippage_bps" in missing_eval.hold_reasons

    # Minimal clean dicts without optional sample_count/observation_minutes promote cleanly;
    # custom thresholds must never mutate DEFAULT_CANARY_THRESHOLDS.
    orig_slip = M.DEFAULT_CANARY_THRESHOLDS["max_slippage_bps_rollback"]
    minimal_ok = M.evaluate_canary_release(
        {"error_rate": 0.001, "p99_latency_ms": 50.0, "slippage_bps": 4.0},
        {"error_rate": 0.001, "p99_latency_ms": 52.0, "slippage_bps": 4.1},
        security_audit_passed=True,
    )
    assert minimal_ok.decision == "PROMOTE_CANARY"

    strict_custom = M.evaluate_canary_release(
        {"error_rate": 0.001, "p99_latency_ms": 50.0, "slippage_bps": 4.0},
        {"error_rate": 0.001, "p99_latency_ms": 52.0, "slippage_bps": 6.0},
        security_audit_passed=True,
        thresholds={"max_slippage_bps_rollback": 5.5},
    )
    assert strict_custom.decision == "AUTO_ROLLBACK_REQUIRED"
    assert M.DEFAULT_CANARY_THRESHOLDS["max_slippage_bps_rollback"] == orig_slip


@pytest.mark.parametrize(
    ("label", "canary_patch", "sec_pass", "expected_reason_substr"),
    [
        ("security_audit_false", {}, False, "security_audit_failed"),
        ("embedded_security_false", {"security_audit_passed": False}, True, "security_audit_failed"),
        ("slippage_abs_blowout", {"slippage_bps": 16.5}, True, "slippage_blowout"),
        ("slippage_delta_blowout", {"slippage_bps": 9.2}, True, "slippage_blowout"),
        ("error_rate_abs_spike", {"error_rate": 0.025}, True, "error_rate_spike"),
        ("error_rate_delta_spike", {"error_rate": 0.012}, True, "error_rate_spike"),
        ("p99_latency_spike", {"p99_latency_ms": 265.0}, True, "p99_latency_spike"),
        ("p99_latency_ratio_spike", {"p99_latency_ms": 95.0}, True, "p99_latency_spike"),
        ("recon_drift_usd_breach", {"reconciliation_drift_usd": 30.0}, True, "reconciliation_drift_usd_breach"),
        ("recon_drift_bps_breach", {"reconciliation_drift_bps": 28.0}, True, "reconciliation_drift_bps_breach"),
        ("foreign_fills_detected", {"foreign_fills_detected": 1}, True, "foreign_fills_detected"),
        ("corrupt_nan_slippage", {"slippage_bps": float("nan")}, True, "corrupt_slippage_bps"),
        ("corrupt_inf_error_rate", {"error_rate": float("inf")}, True, "corrupt_error_rate"),
        ("rollback_dominates_hold", {"sample_count": 5, "error_rate": 0.05}, False, "security_audit_failed"),
    ],
)
def test_canary_gate_forces_auto_rollback_on_critical_breaches(
    label: str,
    canary_patch: Dict[str, Any],
    sec_pass: bool,
    expected_reason_substr: str,
) -> None:
    base = _baseline_metrics()
    cand = _canary_metrics(**canary_patch)
    ev = M.evaluate_canary_release(base, cand, security_audit_passed=sec_pass)

    assert ev.decision == "AUTO_ROLLBACK_REQUIRED", f"failed case {label}"
    assert ev.mutated_live_state is False
    assert any(expected_reason_substr in r for r in ev.rollback_reasons), f"{label}: {ev.rollback_reasons}"

    # Strictly RFC 8259 JSON-safe even when input contained NaN/Inf
    encoded = json.dumps(ev.to_dict(), allow_nan=False)
    assert '"decision": "AUTO_ROLLBACK_REQUIRED"' in encoded
    assert '"mutated_live_state": false' in encoded


# --------------------------------------------------------------------------- 4. Fail-Closed Dataclass & AST Zero-Socket Audit


def test_advisory_invariants_cannot_be_overridden_and_json_roundtrip_strict() -> None:
    with pytest.raises(ValueError, match="mutated_live_state"):
        M.FailoverDecision(
            action="HALT_NO_HEALTHY_HOST",
            current_leader_host_id=None,
            target_host_id=None,
            current_fencing_token=0,
            next_min_fencing_token=1,
            evaluated_at_ms=BASE_NOW_MS,
            evaluated_at_utc="2026-11-22T07:06:40.000Z",
            human_signoff_required=True,
            live_cutover_blocked_pending_signoff=True,
            rationale="test",
            disqualified_hosts={},
            host_rankings=(),
            mutated_live_state=True,
        )

    with pytest.raises(ValueError, match="mutated_live_state"):
        M.CanaryEvaluation(
            decision="HOLD_OBSERVE",
            candidate_digest="sha256:a",
            baseline_digest="sha256:b",
            security_audit_passed=True,
            rollback_reasons=(),
            hold_reasons=("insufficient_samples:5<50",),
            metric_deltas={},
            rationale="hold",
            mutated_live_state=True,
        )

    # Full JSON safety check on LeaseStore snapshot and HostHealth with Inf/NaN
    store = M.LeaderLeaseStore()
    store.acquire_or_renew("tokyo-primary", now_ms=BASE_NOW_MS, ttl_ms=30_000)
    json.dumps(store.snapshot(), allow_nan=False)
    json.dumps(_tokyo_healthy(clock_skew_ms=float("inf")).to_dict(), allow_nan=False)


def test_ast_pure_stdlib_zero_socket_zero_subprocess() -> None:
    module_path = Path(__file__).resolve().parents[1] / "apex" / "ops_failover_manager.py"
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(module_path))

    forbidden_modules = {
        "socket",
        "ssl",
        "http",
        "urllib",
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
        "paramiko",
        "fabric",
        "ctypes",
        "importlib",
        "pandas",
        "numpy",
    }
    stdlib_names = getattr(sys, "stdlib_module_names", frozenset())

    imported_roots: set[str] = set()
    imported_full: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_full.add(alias.name)
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module != "apex.trials":
            assert node.level == 0, "ops_failover_manager must not use relative imports"
            if node.module:
                imported_full.add(node.module)
                imported_roots.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"exec", "eval", "__import__"}, (
                f"forbidden dynamic builtin {node.func.id!r} in ops_failover_manager"
            )

    if stdlib_names:
        non_stdlib = imported_roots - set(stdlib_names) - {"__future__"}
        assert not non_stdlib, f"non-stdlib imports found: {sorted(non_stdlib)}"

    offending = (imported_roots | imported_full) & forbidden_modules
    assert not offending, f"forbidden network/socket/process modules imported: {sorted(offending)}"

    # Zero process-kill / shell-exec calls on `os`, and zero hardcoded-path `open(...)` calls
    forbidden_os_attrs = {"system", "popen", "kill", "killpg", "fork", "execv", "execl", "execve", "spawnv", "spawnl"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "os":
            assert node.attr not in forbidden_os_attrs, f"forbidden os.{node.attr} usage in ops_failover_manager"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open":
            assert node.args, "open() call must take a caller-derived path variable"
            assert not isinstance(node.args[0], ast.Constant), "open() must never target a hardcoded path literal"
