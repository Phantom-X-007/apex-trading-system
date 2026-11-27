"""Comprehensive unit, security, causality, and CLI tests for apex.infra_resilience_monitor."""
from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
from dataclasses import asdict, replace
from decimal import Decimal, ROUND_UP, localcontext
from pathlib import Path

import pytest

from apex import infra_resilience_monitor as irm
from apex.replay_harness import prove_causality

D = Decimal
NOW = 1_795_752_000_000


def rpc(name: str = "tokyo-primary", **overrides) -> irm.RpcEndpointTelemetry:
    base = irm.RpcEndpointTelemetry(
        name=name,
        url_hint="https://rpc.internal/evm",
        tier=irm.PRIMARY_PRIVATE,
        rtt_ms=D("25"),
        block_height=10_000,
        error_rate_pct=D("0"),
        ws_connected=True,
        using_big_blocks=False,
        timestamp_ms=NOW - 1_000,
    )
    return replace(base, **overrides)


def host(host_id: str = "tokyo-mev-vps", **overrides) -> irm.HostTelemetry:
    base = irm.HostTelemetry(
        host_id=host_id,
        host_role=irm.MEV_TOKYO_VPS,
        uptime_7d_pct=D("99.95"),
        sleep_gaps_7d_count=0,
        longest_gap_min=D("0"),
        ntp_skew_ms=D("15"),
        ntp_measured_age_s=D("120"),
        dns_primary_ok=True,
        dns_doh_fallback_ok=True,
        heartbeat_age_s=D("10"),
        disk_free_pct=D("60"),
        ram_free_pct=D("55"),
        timestamp_ms=NOW - 2_000,
    )
    return replace(base, **overrides)


def redigest(snapshot: dict) -> dict:
    body = {k: v for k, v in snapshot.items() if k != "content_sha256"}
    body["content_sha256"] = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")
    ).hexdigest()
    return body


# --------------------------------------------------------------------------- 1. Pure Lane A & import isolation
def test_lane_a_invariants_and_zero_forbidden_imports():
    assert irm.PAPER_SHADOW_ONLY is True
    assert irm.LIVE_ORDER_CAPABLE is False
    assert irm.SCHEMA == "apex.infra_resilience.v1"

    mod_path = Path(irm.__file__)
    tree = ast.parse(mod_path.read_text(encoding="utf-8"))
    forbidden_roots = {
        "urllib", "http", "socket", "requests", "httpx", "aiohttp", "websockets",
        "ccxt", "web3", "eth_account", "hyperliquid",
    }
    forbidden_apex = (
        "apex.live", "apex.desk.execution", "apex.fund.ledger",
        "apex.ratelimit", "apex.risk_guardrails",
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden_roots
                assert not alias.name.startswith(forbidden_apex)
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in forbidden_roots
            assert not node.module.startswith(forbidden_apex)


# --------------------------------------------------------------------------- 2. URL redaction & 0x masking
@pytest.mark.parametrize(
    ("raw_url", "expected_sanitized", "forbidden_secret"),
    [
        (
            "https://rpc.example.com/evm?api_key=SECRET123",
            "https://rpc.example.com/evm?[redacted]",
            "SECRET123",
        ),
        (
            "https://rpc.example.com/evm?apikey=SECRET123&network=mainnet",
            "https://rpc.example.com/evm?[redacted]",
            "SECRET123",
        ),
        (
            "https://mainnet.infura.io/v3/SECRETKEY456",
            "https://mainnet.infura.io/v3/[redacted]",
            "SECRETKEY456",
        ),
        (
            "https://hyperevm.g.alchemy.com/v2/ALCHEMY_SECRET_999",
            "https://hyperevm.g.alchemy.com/v2/[redacted]",
            "ALCHEMY_SECRET_999",
        ),
        (
            "wss://rpc.provider.io/v3/SECRETKEY456?api_key=SECRET123#fragSECRET",
            "wss://rpc.provider.io/v3/[redacted]?[redacted]#[redacted]",
            "SECRET",
        ),
        (
            "https://admin:SUPERPASS777@tokyo-rpc.internal:8545/evm",
            "https://[redacted]@tokyo-rpc.internal:8545/evm",
            "SUPERPASS777",
        ),
        (
            "https://node.quiknode.pro/deadbeef1234567890cafebabe/evm",
            "https://node.quiknode.pro/[redacted]/evm",
            "deadbeef1234567890cafebabe",
        ),
        (
            "https://rpc.example.com/key/MY_TOKEN_XYZ",
            "https://rpc.example.com/key/[redacted]",
            "MY_TOKEN_XYZ",
        ),
        (
            "https://rpc.hyperliquid.xyz/evm",
            "https://rpc.hyperliquid.xyz/evm",
            "NOT_PRESENT",
        ),
    ],
)
def test_url_hint_redaction_strips_query_and_path_keys(raw_url, expected_sanitized, forbidden_secret):
    sanitized = irm.sanitize_url_hint(raw_url)
    assert sanitized == expected_sanitized
    assert forbidden_secret not in sanitized
    # Idempotency
    assert irm.sanitize_url_hint(sanitized) == sanitized

    # Immediate redaction on dataclass construction
    ep = rpc(url_hint=raw_url)
    assert ep.url_hint == expected_sanitized
    assert forbidden_secret not in ep.url_hint

    # Redaction persists through snapshot serialization
    snap = irm.build_infra_resilience_snapshot([ep], [host()], now_ms=NOW)
    encoded = json.dumps(snap)
    assert forbidden_secret not in encoded
    assert irm.verify_infra_resilience_snapshot(snap)


def test_raw_mapping_url_secrets_never_appear_in_snapshot_or_even_on_invalid_endpoint():
    raw_map = {
        "name": "bad-rpc",
        "url_hint": "https://rpc.example.com/v3/SECRETKEY456?api_key=SECRET123",
        "tier": irm.PRIMARY_PRIVATE,
        "rtt_ms": "NaN",  # triggers INVALID_TELEMETRY
        "block_height": 1000,
        "error_rate_pct": "0",
        "ws_connected": True,
        "using_big_blocks": False,
        "timestamp_ms": NOW - 500,
    }
    snap = irm.build_infra_resilience_snapshot([raw_map], [host()], now_ms=NOW)
    encoded = json.dumps(snap)
    assert "SECRET123" not in encoded
    assert "SECRETKEY456" not in encoded
    assert "[redacted]" in encoded
    assert irm.verify_infra_resilience_snapshot(snap)


def test_0x_addresses_masked_everywhere_in_rpc_and_host_names():
    addr40 = "0x" + "AbCdEf1234" * 4
    addr64 = "0x" + "9" * 64
    ep1 = rpc(name=f"rpc-{addr40}", url_hint=f"https://rpc.example.com/{addr40}/evm")
    ep2 = rpc(name=f"rpc-{addr64}", tier=irm.SECONDARY_PRIVATE)
    h1 = host(host_id=f"vps-{addr40}")
    snap = irm.build_infra_resilience_snapshot([ep1, ep2], [h1], now_ms=NOW)
    encoded = json.dumps(snap)
    assert "0x" not in encoded
    assert addr40.lower() not in encoded.lower()
    assert "9" * 30 not in encoded
    assert irm.verify_infra_resilience_snapshot(snap)


@pytest.mark.parametrize(
    "forbidden_key",
    ["api_key", "API-KEY", "privateKey", "secret", "access_token", "password", "mnemonic", "Authorization"],
)
def test_forbidden_secret_keys_rejected_without_echoing_value(forbidden_key):
    row = {**asdict(rpc()), forbidden_key: "ULTRA_SECRET_DO_NOT_ECHO"}
    with pytest.raises(ValueError, match="forbidden") as exc:
        irm.evaluate_rpc_pool([row], now_ms=NOW)
    assert "ULTRA_SECRET_DO_NOT_ECHO" not in str(exc.value)

    hrow = {**asdict(host()), forbidden_key: "ULTRA_SECRET_DO_NOT_ECHO"}
    with pytest.raises(ValueError, match="forbidden") as exc2:
        irm.evaluate_host_resilience(hrow, now_ms=NOW)
    assert "ULTRA_SECRET_DO_NOT_ECHO" not in str(exc2.value)


# --------------------------------------------------------------------------- 3. Multi-RPC evaluator tests
def test_rpc_pool_redundant_private_and_deterministic_failover_order():
    endpoints = [
        rpc("pub-1", tier=irm.FALLBACK_PUBLIC, rtt_ms=D("10"), block_height=10_000),
        rpc("sec-b", tier=irm.SECONDARY_PRIVATE, rtt_ms=D("40"), block_height=10_000),
        rpc("sec-a", tier=irm.SECONDARY_PRIVATE, rtt_ms=D("40"), block_height=10_000),
        rpc("pri-slow", tier=irm.PRIMARY_PRIVATE, rtt_ms=D("55"), block_height=10_000),
        rpc("pri-fast", tier=irm.PRIMARY_PRIVATE, rtt_ms=D("15"), block_height=10_000),
    ]
    res = irm.evaluate_rpc_pool(endpoints, now_ms=NOW)
    assert res.rpc_redundancy_grade == irm.REDUNDANT_PRIVATE
    assert res.eligible_private_count == 4
    assert res.eligible_public_count == 1
    assert res.highest_valid_block_height == 10_000
    assert res.failover_order == ("pri-fast", "pri-slow", "sec-a", "sec-b", "pub-1")
    assert res.active_primary == "pri-fast"
    assert res.endpoints["pri-fast"].failover_rank == 1
    assert res.endpoints["pub-1"].failover_rank == 5
    assert not res.big_blocks_leak_detected


def test_rpc_block_lag_exact_decimal_boundary_2_allowed_3_rejected():
    endpoints = [
        rpc("leader", tier=irm.PRIMARY_PRIVATE, block_height=50_000),
        rpc("lag-2-ok", tier=irm.SECONDARY_PRIVATE, block_height=49_998),
        rpc("lag-3-bad", tier=irm.SECONDARY_PRIVATE, block_height=49_997),
    ]
    res = irm.evaluate_rpc_pool(endpoints, now_ms=NOW)
    assert res.highest_valid_block_height == 50_000
    assert res.endpoints["leader"].block_lag == D("0")
    assert res.endpoints["lag-2-ok"].block_lag == D("2")
    assert res.endpoints["lag-2-ok"].eligible is True
    assert "BLOCK_LAG_MINOR_WARN" in res.endpoints["lag-2-ok"].warnings
    assert res.endpoints["lag-3-bad"].block_lag == D("3")
    assert res.endpoints["lag-3-bad"].eligible is False
    assert "BLOCK_LAG_EXCEEDED" in res.endpoints["lag-3-bad"].faults
    assert res.failover_order == ("leader", "lag-2-ok")
    assert res.rpc_redundancy_grade == irm.REDUNDANT_PRIVATE


def test_rpc_big_blocks_leak_crit_disqualifies_and_blocks_go_live():
    endpoints = [
        rpc("pri-leaking", tier=irm.PRIMARY_PRIVATE, using_big_blocks=True, block_height=10_000),
        rpc("sec-clean-1", tier=irm.SECONDARY_PRIVATE, using_big_blocks=False, block_height=10_000),
        rpc("sec-clean-2", tier=irm.SECONDARY_PRIVATE, using_big_blocks=False, block_height=10_000),
    ]
    res = irm.evaluate_rpc_pool(endpoints, now_ms=NOW)
    assert res.big_blocks_leak_detected is True
    assert "BIG_BLOCKS_LEAK_CRIT" in res.critical_alerts
    assert res.endpoints["pri-leaking"].eligible is False
    assert "BIG_BLOCKS_LEAK_CRIT" in res.endpoints["pri-leaking"].faults
    assert "pri-leaking" not in res.failover_order
    assert res.failover_order == ("sec-clean-1", "sec-clean-2")

    # Even with 2 clean secondary RPCs, big blocks leak makes overall snapshot NOT_SAFE_FOR_LIVE
    snap = irm.build_infra_resilience_snapshot(endpoints, [host()], now_ms=NOW)
    assert snap["summary"]["big_blocks_leak_detected"] is True
    assert snap["summary"]["overall_grade"] == irm.NOT_SAFE_FOR_LIVE
    assert snap["summary"]["go_live_ready"] is False


def test_rpc_single_private_spof_grade():
    endpoints = [
        rpc("pri-1", tier=irm.PRIMARY_PRIVATE),
        rpc("pub-1", tier=irm.FALLBACK_PUBLIC),
    ]
    res = irm.evaluate_rpc_pool(endpoints, now_ms=NOW)
    assert res.rpc_redundancy_grade == irm.SINGLE_PRIVATE_SPOF
    assert "SINGLE_PRIVATE_SPOF" in res.warnings
    assert res.failover_order == ("pri-1", "pub-1")


def test_rpc_public_only_uncompetitive_grade():
    endpoints = [
        rpc("pri-down", tier=irm.PRIMARY_PRIVATE, ws_connected=False),
        rpc("pub-1", tier=irm.FALLBACK_PUBLIC),
    ]
    res = irm.evaluate_rpc_pool(endpoints, now_ms=NOW)
    assert res.rpc_redundancy_grade == irm.PUBLIC_ONLY_UNCOMPETITIVE
    assert "PUBLIC_ONLY_UNCOMPETITIVE" in res.critical_alerts
    assert res.failover_order == ("pub-1",)
    assert "WS_DISCONNECTED" in res.endpoints["pri-down"].faults


def test_rpc_outage_fail_closed_when_empty_or_all_unhealthy():
    empty_res = irm.evaluate_rpc_pool([], now_ms=NOW)
    assert empty_res.rpc_redundancy_grade == irm.OUTAGE_FAIL_CLOSED
    assert empty_res.failover_order == ()
    assert empty_res.active_primary is None

    all_bad = irm.evaluate_rpc_pool(
        [
            rpc("stale-1", timestamp_ms=NOW - 15_001),
            rpc("err-1", error_rate_pct=D("5.01")),
            rpc("slow-1", rtt_ms=D("2001")),
        ],
        now_ms=NOW,
    )
    assert all_bad.rpc_redundancy_grade == irm.OUTAGE_FAIL_CLOSED
    assert "STALE_TELEMETRY" in all_bad.endpoints["stale-1"].faults
    assert "ERROR_RATE_EXCEEDED" in all_bad.endpoints["err-1"].faults
    assert "RTT_TIMEOUT_EXCEEDED" in all_bad.endpoints["slow-1"].faults


def test_rpc_stale_boundary_is_inclusive_and_stale_height_does_not_skew_leader():
    endpoints = [
        rpc("fresh-ok", tier=irm.PRIMARY_PRIVATE, block_height=10_000, timestamp_ms=NOW - 15_000),
        rpc("stale-ahead", tier=irm.SECONDARY_PRIVATE, block_height=99_999, timestamp_ms=NOW - 15_001),
    ]
    res = irm.evaluate_rpc_pool(endpoints, now_ms=NOW)
    assert res.highest_valid_block_height == 10_000
    assert res.endpoints["fresh-ok"].eligible is True
    assert res.endpoints["fresh-ok"].block_lag == D("0")
    assert res.endpoints["stale-ahead"].eligible is False
    assert "STALE_TELEMETRY" in res.endpoints["stale-ahead"].faults


def test_rpc_duplicate_idempotent_and_conflict_fails_closed():
    ep = rpc("pri-1")
    same = irm.evaluate_rpc_pool([ep, ep], now_ms=NOW)
    assert same.endpoints["pri-1"].eligible is True

    conflict = irm.evaluate_rpc_pool([ep, replace(ep, block_height=ep.block_height + 1)], now_ms=NOW)
    assert conflict.endpoints["pri-1"].eligible is False
    assert "CONFLICTING_TELEMETRY" in conflict.endpoints["pri-1"].faults


@pytest.mark.parametrize(
    "bad_override",
    [
        {"rtt_ms": "NaN"},
        {"rtt_ms": "sNaN"},
        {"rtt_ms": D("Infinity")},
        {"rtt_ms": float("nan")},
        {"rtt_ms": float("inf")},
        {"rtt_ms": -1},
        {"rtt_ms": True},
        {"block_height": -1},
        {"block_height": True},
        {"block_height": 10.5},
        {"error_rate_pct": "100.01"},
        {"error_rate_pct": -0.1},
        {"error_rate_pct": False},
        {"ws_connected": 1},
        {"using_big_blocks": 0},
        {"tier": "UNKNOWN_TIER"},
        {"timestamp_ms": -1},
        {"timestamp_ms": True},
        {"url_hint": ""},
        {"url_hint": "https://bad url/evm"},
    ],
)
def test_rpc_invalid_telemetry_fails_closed(bad_override):
    res = irm.evaluate_rpc_pool([rpc("bad-ep", **bad_override)], now_ms=NOW)
    assert res.rpc_redundancy_grade == irm.OUTAGE_FAIL_CLOSED
    assert res.endpoints["bad-ep"].eligible is False
    assert "INVALID_TELEMETRY" in res.endpoints["bad-ep"].faults


def test_rpc_future_telemetry_is_ignored_for_causality():
    past = rpc("pri-1", block_height=10_000, timestamp_ms=NOW - 1_000)
    future_bad = rpc("pri-1", block_height=10_005, using_big_blocks=True, timestamp_ms=NOW + 1)
    future_new = rpc("future-only", timestamp_ms=NOW + 10)
    res = irm.evaluate_rpc_pool([past, future_bad, future_new], now_ms=NOW)
    assert list(res.endpoints) == ["pri-1"]
    assert res.endpoints["pri-1"].eligible is True
    assert not res.big_blocks_leak_detected


# --------------------------------------------------------------------------- 4. Host resilience scorer tests
def test_host_production_ready_for_all_three_roles():
    for role in irm.HOST_ROLES:
        rep = irm.evaluate_host_resilience(host(f"node-{role}", host_role=role), now_ms=NOW)
        assert rep.host_grade == irm.PRODUCTION_READY
        assert rep.clock_gate_ok is True
        assert rep.dns_resilient is True
        assert rep.dead_man_ok is True
        assert rep.critical_faults == ()
        assert rep.warnings == ()
        assert rep.remediations == ()
        assert rep.score == D("99.00")
    perfect = irm.evaluate_host_resilience(host("perfect-vps", uptime_7d_pct=D("100")), now_ms=NOW)
    assert perfect.score == D("100.00")


@pytest.mark.parametrize("skew", [D("1000.01"), D("-1000.01"), D("1500"), D("-5000")])
def test_host_ntp_skew_exceeding_1000ms_triggers_clock_gate_fail(skew):
    rep = irm.evaluate_host_resilience(host(ntp_skew_ms=skew), now_ms=NOW)
    assert rep.host_grade == irm.NOT_SAFE_FOR_LIVE
    assert rep.clock_gate_ok is False
    assert "CLOCK_GATE_FAIL" in rep.critical_faults
    assert any("NTP" in r for r in rep.remediations)


def test_host_ntp_skew_exact_1000ms_boundary_passes_clock_gate_with_warn():
    for skew in (D("1000"), D("-1000")):
        rep = irm.evaluate_host_resilience(host(ntp_skew_ms=skew), now_ms=NOW)
        assert rep.clock_gate_ok is True
        assert "CLOCK_GATE_FAIL" not in rep.critical_faults
        assert "NTP_SKEW_ELEVATED_WARN" in rep.warnings
        assert rep.host_grade == irm.DEGRADED_WARN


def test_host_ntp_3h_staleness_gate_boundary():
    ok = irm.evaluate_host_resilience(host(ntp_measured_age_s=D("10800")), now_ms=NOW)
    assert ok.clock_gate_ok is True
    assert ok.host_grade == irm.PRODUCTION_READY

    stale = irm.evaluate_host_resilience(host(ntp_measured_age_s=D("10800.01")), now_ms=NOW)
    assert stale.clock_gate_ok is False
    assert "CLOCK_GATE_FAIL" in stale.critical_faults
    assert stale.host_grade == irm.NOT_SAFE_FOR_LIVE


def test_host_sleep_gap_and_low_uptime_trigger_host_sleep_hazard():
    # Residential PC overnight sleep (like 2026-11-26 incident!)
    slept = irm.evaluate_host_resilience(
        host(sleep_gaps_7d_count=1, longest_gap_min=D("570"), uptime_7d_pct=D("99.9")),
        now_ms=NOW,
    )
    assert slept.host_grade == irm.NOT_SAFE_FOR_LIVE
    assert "HOST_SLEEP_HAZARD" in slept.critical_faults
    assert any("sleep" in r.lower() for r in slept.remediations)

    # Boundary uptime 99.5 passes; 99.49 triggers HOST_SLEEP_HAZARD
    edge_ok = irm.evaluate_host_resilience(host(uptime_7d_pct=D("99.5")), now_ms=NOW)
    assert edge_ok.host_grade == irm.PRODUCTION_READY

    edge_fail = irm.evaluate_host_resilience(host(uptime_7d_pct=D("99.49")), now_ms=NOW)
    assert edge_fail.host_grade == irm.NOT_SAFE_FOR_LIVE
    assert "HOST_SLEEP_HAZARD" in edge_fail.critical_faults


def test_host_dns_outage_matrix():
    # Both primary + DoH down -> DNS_TOTAL_OUTAGE_CRIT
    both_down = irm.evaluate_host_resilience(
        host(dns_primary_ok=False, dns_doh_fallback_ok=False), now_ms=NOW
    )
    assert both_down.host_grade == irm.NOT_SAFE_FOR_LIVE
    assert both_down.dns_resilient is False
    assert "DNS_TOTAL_OUTAGE_CRIT" in both_down.critical_faults

    # Primary down, DoH fallback healthy -> DEGRADED_WARN
    doh_active = irm.evaluate_host_resilience(
        host(dns_primary_ok=False, dns_doh_fallback_ok=True), now_ms=NOW
    )
    assert doh_active.host_grade == irm.DEGRADED_WARN
    assert "DNS_PRIMARY_FAIL_DOH_ACTIVE_WARN" in doh_active.warnings

    # Primary ok, DoH fallback missing -> DEGRADED_WARN
    no_doh = irm.evaluate_host_resilience(
        host(dns_primary_ok=True, dns_doh_fallback_ok=False), now_ms=NOW
    )
    assert no_doh.host_grade == irm.DEGRADED_WARN
    assert "DNS_DOH_FALLBACK_UNAVAILABLE_WARN" in no_doh.warnings


def test_host_dead_man_switch_300s_boundary():
    ok = irm.evaluate_host_resilience(host(heartbeat_age_s=D("300")), now_ms=NOW)
    assert ok.dead_man_ok is True
    assert ok.host_grade == irm.PRODUCTION_READY

    late = irm.evaluate_host_resilience(host(heartbeat_age_s=D("300.01")), now_ms=NOW)
    assert late.dead_man_ok is False
    assert late.host_grade == irm.NOT_SAFE_FOR_LIVE
    assert "DEAD_MAN_SWITCH_ALERT" in late.critical_faults


def test_host_disk_and_ram_thresholds():
    warn = irm.evaluate_host_resilience(host(disk_free_pct=D("15"), ram_free_pct=D("15")), now_ms=NOW)
    assert warn.host_grade == irm.DEGRADED_WARN
    assert "DISK_SPACE_LOW_WARN" in warn.warnings
    assert "RAM_FREE_LOW_WARN" in warn.warnings

    crit = irm.evaluate_host_resilience(host(disk_free_pct=D("9.99"), ram_free_pct=D("9.99")), now_ms=NOW)
    assert crit.host_grade == irm.NOT_SAFE_FOR_LIVE
    assert "DISK_SPACE_CRIT" in crit.critical_faults
    assert "RAM_FREE_CRIT" in crit.critical_faults


def test_host_stale_and_future_telemetry_fail_closed():
    stale = irm.evaluate_host_resilience(host(timestamp_ms=NOW - 60_001), now_ms=NOW)
    assert stale.host_grade == irm.NOT_SAFE_FOR_LIVE
    assert "STALE_TELEMETRY" in stale.critical_faults
    assert stale.score == D("0.00")

    future = irm.evaluate_host_resilience(host(timestamp_ms=NOW + 1), now_ms=NOW)
    assert future.host_grade == irm.NOT_SAFE_FOR_LIVE
    assert "FUTURE_TELEMETRY_REJECTED" in future.critical_faults


@pytest.mark.parametrize(
    "bad_override",
    [
        {"uptime_7d_pct": "NaN"},
        {"uptime_7d_pct": D("Infinity")},
        {"uptime_7d_pct": float("-inf")},
        {"uptime_7d_pct": "100.01"},
        {"uptime_7d_pct": -1},
        {"uptime_7d_pct": True},
        {"sleep_gaps_7d_count": -1},
        {"sleep_gaps_7d_count": False},
        {"longest_gap_min": "NaN"},
        {"ntp_skew_ms": "NaN"},
        {"ntp_skew_ms": float("inf")},
        {"ntp_skew_ms": True},
        {"ntp_measured_age_s": -1},
        {"dns_primary_ok": 1},
        {"dns_doh_fallback_ok": "true"},
        {"heartbeat_age_s": None},
        {"disk_free_pct": "101"},
        {"ram_free_pct": "-0.01"},
        {"host_role": "RESIDENTIAL_LAPTOP"},
        {"timestamp_ms": False},
        {"timestamp_ms": -5},
    ],
)
def test_host_invalid_telemetry_fails_closed(bad_override):
    rep = irm.evaluate_host_resilience(host(**bad_override), now_ms=NOW)
    assert rep.host_grade == irm.NOT_SAFE_FOR_LIVE
    assert "INVALID_TELEMETRY" in rep.critical_faults
    assert rep.score == D("0.00")


@pytest.mark.parametrize("bad_now", [False, True, -1, "1000", 1.5, None])
def test_explicit_now_ms_required_everywhere(bad_now):
    with pytest.raises(ValueError, match="now_ms"):
        irm.evaluate_rpc_pool([], now_ms=bad_now)
    with pytest.raises(ValueError, match="now_ms"):
        irm.evaluate_host_resilience(host(), now_ms=bad_now)
    with pytest.raises(ValueError, match="now_ms"):
        irm.build_infra_resilience_snapshot([], [], now_ms=bad_now)


# --------------------------------------------------------------------------- 5. Snapshot, tampering & Decimal context
def test_snapshot_go_live_ready_and_decimal_context_invariance():
    rpcs = [
        rpc("pri-tokyo", tier=irm.PRIMARY_PRIVATE, rtt_ms="18.1000"),
        rpc("sec-sg", tier=irm.SECONDARY_PRIVATE, rtt_ms=D("32.50")),
    ]
    hosts = [
        host("tokyo-mev", host_role=irm.MEV_TOKYO_VPS),
        host("mainnet-exec", host_role=irm.MAINNET_EXEC_HOST),
    ]
    expected = irm.build_infra_resilience_snapshot(rpcs, hosts, now_ms=NOW)
    assert expected["summary"]["overall_grade"] == irm.PRODUCTION_READY
    assert expected["summary"]["go_live_ready"] is True
    assert irm.verify_infra_resilience_snapshot(expected)

    with localcontext() as ctx:
        ctx.prec = 3
        ctx.rounding = ROUND_UP
        again = irm.build_infra_resilience_snapshot(reversed(rpcs), reversed(hosts), now_ms=NOW)
    assert again == expected


def test_snapshot_empty_fleet_fails_closed():
    snap = irm.build_infra_resilience_snapshot(
        [rpc("pri-1"), rpc("sec-1", tier=irm.SECONDARY_PRIVATE)], [], now_ms=NOW
    )
    assert snap["summary"]["overall_grade"] == irm.NOT_SAFE_FOR_LIVE
    assert snap["summary"]["go_live_ready"] is False
    assert irm.verify_infra_resilience_snapshot(snap)


def test_snapshot_detects_tampering_via_hmac_compare_digest():
    snap = irm.build_infra_resilience_snapshot(
        [rpc("pri-1"), rpc("sec-1", tier=irm.SECONDARY_PRIVATE)],
        [host("tokyo-mev")],
        now_ms=NOW,
    )
    assert irm.verify_infra_resilience_snapshot(snap)

    tampered = json.loads(json.dumps(snap))
    tampered["summary"]["go_live_ready"] = False
    assert irm.verify_infra_resilience_snapshot(tampered) is False

    bad_hash = json.loads(json.dumps(snap))
    bad_hash["content_sha256"] = "0" * 64
    assert irm.verify_infra_resilience_snapshot(bad_hash) is False


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("schema", "wrong.v1"),
        ("paper_shadow_only", False),
        ("live_order_capable", True),
        ("now_ms", False),
        ("now_ms", -1),
        ("alerts", "not-a-list"),
        ("remediations", ["https://rpc.example.com/evm?api_key=SECRET123"]),
        ("remediations", ["https://rpc.example.com/v3/SECRETKEY456"]),
        ("remediations", ["https://user:pass@rpc.example.com/evm"]),
        ("remediations", ["wallet 0x" + "a" * 40]),
        ("summary", {"nested": {"apiKey": "leaked"}}),
    ],
)
def test_verifier_rejects_unsafe_content_even_when_redigested(key, value):
    snap = irm.build_infra_resilience_snapshot(
        [rpc("pri-1"), rpc("sec-1", tier=irm.SECONDARY_PRIVATE)],
        [host("tokyo-mev")],
        now_ms=NOW,
    )
    snap[key] = value
    assert irm.verify_infra_resilience_snapshot(redigest(snap)) is False


# --------------------------------------------------------------------------- 6. Causality proof + negative control
def _replay_frames() -> list[dict]:
    specs = [
        (False, True, D("12"), 0),
        (False, True, D("40"), 0),
        (False, False, D("1500"), 1),  # DNS outage + NTP skew + sleep gap
        (True, True, D("20"), 0),      # big-blocks leak
        (False, True, D("15"), 0),     # recovered
        (False, True, D("18"), 0),
    ]
    frames = []
    for idx, (big_blocks, dns_ok, skew, sleep_gaps) in enumerate(specs):
        t = NOW + idx * 5_000
        frames.append(
            {
                "now_ms": t,
                "rpc_endpoints": [
                    asdict(rpc("pri-tokyo", using_big_blocks=big_blocks, block_height=10_000 + idx, timestamp_ms=t)),
                    asdict(rpc("sec-sg", tier=irm.SECONDARY_PRIVATE, block_height=10_000 + idx, timestamp_ms=t)),
                ],
                "hosts": [
                    asdict(
                        host(
                            "tokyo-mev",
                            dns_primary_ok=dns_ok,
                            dns_doh_fallback_ok=dns_ok,
                            ntp_skew_ms=skew,
                            sleep_gaps_7d_count=sleep_gaps,
                            timestamp_ms=t,
                        )
                    )
                ],
            }
        )
    return frames


def test_prove_causality_strict_prefix_invariance():
    proof = prove_causality(irm.infra_resilience_digest_series, _replay_frames(), seed=77)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert set(proof["prefix_sha256"]) == {1, 2, 3, 4, 5}


def test_future_outage_lookahead_negative_control_fails_causality():
    def leaky_future_outage_detector(frames):
        digests = []
        for idx, frame in enumerate(frames):
            # Deliberate lookahead bug: peek at next frame's host outage and evaluate it at current now_ms!
            peek = frames[min(idx + 1, len(frames) - 1)]
            leaked_hosts = [{**h, "timestamp_ms": frame["now_ms"]} for h in peek["hosts"]]
            snap = irm.build_infra_resilience_snapshot(
                frame["rpc_endpoints"], leaked_hosts, now_ms=frame["now_ms"]
            )
            digests.append(int(snap["content_sha256"], 16))
        return digests

    proof = prove_causality(leaky_future_outage_detector, _replay_frames(), seed=77)
    assert proof["passed"] is False
    assert (proof["cut"], proof["offending_index"]) == (1, 0)


def test_replay_rejects_out_of_order_frame_without_polluting_state():
    frames = _replay_frames()[:3]
    bad = {"now_ms": frames[0]["now_ms"], "rpc_endpoints": [], "hosts": []}
    with_bad = irm.infra_resilience_digest_series([frames[0], frames[1], bad, frames[2]])
    clean = irm.infra_resilience_digest_series(frames)
    assert with_bad[:2] + with_bad[3:] == clean
    assert with_bad[2] not in clean


# --------------------------------------------------------------------------- 7. Atomic CLI tests
def test_atomic_cli_offline_sample_is_deterministic_and_verified(tmp_path):
    out = tmp_path / "nested" / "infra_resilience.json"
    cmd = [
        sys.executable,
        "-X",
        "specialize=0",
        "-m",
        "apex.infra_resilience_monitor",
        "--offline-sample",
        "--out",
        str(out),
    ]
    subprocess.run(cmd, check=True, capture_output=True, timeout=30)
    first = out.read_bytes()
    parsed = json.loads(first)
    assert irm.verify_infra_resilience_snapshot(parsed)
    assert parsed["summary"]["overall_grade"] == irm.PRODUCTION_READY
    assert parsed["summary"]["go_live_ready"] is True
    assert "PLACEHOLDER" not in first.decode("ascii")

    subprocess.run(cmd, check=True, capture_output=True, timeout=30)
    assert out.read_bytes() == first
    assert list(out.parent.iterdir()) == [out]


def test_atomic_cli_replace_failure_preserves_existing_file_and_cleans_temp(tmp_path, monkeypatch):
    out = tmp_path / "infra_resilience.json"
    out.write_bytes(b"existing-snapshot")

    def fail_replace(src, dst):
        assert Path(src).parent == Path(dst).parent == tmp_path
        raise OSError("simulated replace failure")

    monkeypatch.setattr(irm.os, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        irm.main(["--offline-sample", "--out", str(out)])
    assert out.read_bytes() == b"existing-snapshot"
    assert list(tmp_path.iterdir()) == [out]
