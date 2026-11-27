import hashlib
import json
import subprocess
import sys
from dataclasses import asdict, replace
from decimal import Decimal, ROUND_UP, localcontext

import pytest

from apex import venue_sla_engine as sla
from apex.replay_harness import prove_causality


D = Decimal
NOW = 100_000


def probe(venue="alpha", timestamp_ms=NOW, **changes):
    return replace(sla.VenueProbeSample(
        venue, timestamp_ms, D(40), D(30), D(80), D(50), D(10), 0, 100, 0,
        D(20), True,
    ), **changes)


def report(*samples, now=NOW):
    return sla.evaluate_venue_sla(samples, now_ms=now)["alpha"]


def plan(*samples, now=NOW, prior=None, config=None):
    config = config or sla.VenueSLAConfig()
    return sla.compute_failover_plan(
        sla.evaluate_venue_sla(samples, now_ms=now, config=config),
        now_ms=now, config=config, prior_venue_states=prior,
    )


@pytest.mark.parametrize("metric", ["rest_rtt", "ws_rtt", "order_ack"])
@pytest.mark.parametrize(("quantile", "expected"), [(50, "0.5"), (95, "0.95"), (99, "0.99")])
def test_exact_linear_percentiles(metric, quantile, expected):
    health = report(
        probe(timestamp_ms=NOW - 1, **{metric + "_ms": D("0.1")}),
        probe(**{metric + "_ms": D("1.1")}),
    )
    value = getattr(health, f"{metric}_p{quantile}_ms")
    assert isinstance(value, Decimal)
    assert value == D(expected) + D("0.1")


def test_aggregate_uses_counts_and_conservative_rate_limit_headroom():
    health = report(
        probe(timestamp_ms=NOW - 1, orders_sent=20, orders_rejected=2, quote_age_ms=500,
              clock_skew_ms=-600, seq_gaps=3, rate_limit_used_pct="52.25", ws_connected=False),
        probe(orders_sent=80, orders_rejected=2, seq_gaps=2, rate_limit_used_pct=10),
    )
    assert health.reject_rate_pct == D(4)
    assert health.max_quote_age_ms == D(500)
    assert health.max_abs_clock_skew_ms == D(600)
    assert health.total_seq_gaps == 5
    assert health.ws_uptime_pct == D(50)
    assert health.rate_limit_headroom_pct == D("47.75")


def test_window_includes_both_endpoints_and_ignores_future_venues_and_faults():
    cfg = sla.VenueSLAConfig(window_ms=10, stale_after_ms=10, ws_disconnect_grace_ms=5)
    rows = [probe(timestamp_ms=NOW - 11, rest_rtt_ms="NaN"),
            probe(timestamp_ms=NOW - 10, rest_rtt_ms=10), probe(rest_rtt_ms=30),
            probe(timestamp_ms=NOW + 1, rest_rtt_ms="NaN"), probe("future", NOW + 1)]
    health = sla.evaluate_venue_sla(rows, now_ms=NOW, config=cfg)
    assert list(health) == ["alpha"]
    assert health["alpha"].sample_count == 2
    assert health["alpha"].rest_rtt_p50_ms == D(20)


def test_duplicate_probes_are_idempotent_and_conflicts_fail_closed():
    row = probe()
    assert report(row, row) == report(row)
    route = plan(row, replace(row, rest_rtt_ms=300)).venues["alpha"]
    assert route.state == sla.CIRCUIT_OPEN


@pytest.mark.parametrize("changes", [
    {"rest_rtt_ms": "NaN"}, {"rest_rtt_ms": "sNaN"}, {"ws_rtt_ms": D("Infinity")},
    {"order_ack_ms": float("inf")}, {"quote_age_ms": -1}, {"order_ack_ms": -1},
    {"rest_rtt_ms": -1}, {"ws_rtt_ms": -1}, {"rest_rtt_ms": True},
    {"clock_skew_ms": False}, {"timestamp_ms": True}, {"timestamp_ms": -1},
    {"seq_gaps": -1}, {"orders_sent": False}, {"orders_sent": 1, "orders_rejected": 2},
    {"orders_rejected": -1}, {"rate_limit_used_pct": 101}, {"rate_limit_used_pct": -1},
    {"rate_limit_used_pct": "1e1000000"}, {"rest_rtt_ms": "1e-1000000"},
    {"ws_connected": 1}, {"quote_age_ms": None},
])
def test_invalid_telemetry_fails_closed(changes):
    routing = plan(probe(**changes))
    assert routing.venues["alpha"].state == sla.CIRCUIT_OPEN
    assert routing.venues["alpha"].reduce_only_allowed is True
    assert routing.global_routing_halt is True


def test_missing_field_fails_closed_with_identified_venue():
    row = asdict(probe())
    del row["ws_connected"]
    assert plan(row).venues["alpha"].state == sla.CIRCUIT_OPEN


@pytest.mark.parametrize("now", [False, -1, "100000", None])
def test_now_must_be_explicit_nonnegative_integer(now):
    with pytest.raises(ValueError, match="now_ms"):
        sla.evaluate_venue_sla([], now_ms=now)


def test_future_only_and_stale_expected_venues_fail_closed():
    baseline = plan(probe("alpha"), probe("beta"))
    prior = {venue: route.transition for venue, route in baseline.venues.items()}
    routing = plan(probe("alpha", NOW - 15_001), probe("beta", NOW + 1), prior=prior)
    assert routing.global_routing_halt
    assert all(row.state == sla.CIRCUIT_OPEN and row.emergency_flatten_required
               for row in routing.venues.values())


def test_maximum_probe_age_is_inclusive():
    assert plan(probe(timestamp_ms=NOW - 15_000)).venues["alpha"].state == sla.PRIMARY


def test_failover_cannot_reuse_a_report_from_an_earlier_decision_time():
    with pytest.raises(ValueError, match="evaluated at now_ms"):
        sla.compute_failover_plan({"alpha": report(probe())}, now_ms=NOW + 1)


def test_failover_requires_probe_evidence_even_with_a_high_score():
    empty = sla.VenueSLA("alpha", NOW, score=D("100.00"))
    routing = sla.compute_failover_plan({"alpha": empty}, now_ms=NOW)
    assert routing.venues["alpha"].state == sla.CIRCUIT_OPEN
    assert routing.global_routing_halt


def test_zero_orders_and_exact_asymmetry_edges():
    assert report(probe(orders_sent=0, orders_rejected=0)).reject_rate_pct == D(0)
    assert not report(probe(order_ack_ms=1500, orders_rejected=5, rate_limit_used_pct="89.99")
                      ).asymmetric_exec_degradation


@pytest.mark.parametrize("changes", [
    {"order_ack_ms": 1501}, {"orders_rejected": 6}, {"rate_limit_used_pct": 90},
])
def test_asymmetric_execution_degradation_blocks_only_new_risk(changes):
    row = probe(**changes)
    assert report(row).asymmetric_exec_degradation
    route = plan(row).venues["alpha"]
    assert (route.state, route.new_risk_weight, route.reduce_only_allowed) == (
        sla.REDUCE_ONLY, D("0.0000"), True,
    )


def test_limit_saturation_is_reduce_only_even_if_feed_is_unhealthy():
    row = probe(rate_limit_used_pct=90, quote_age_ms=1100)
    assert not report(row).asymmetric_exec_degradation
    assert plan(row).venues["alpha"].state == sla.REDUCE_ONLY


@pytest.mark.parametrize("changes", [
    {"rest_rtt_ms": 501}, {"ws_rtt_ms": 501}, {"order_ack_ms": 751},
    {"clock_skew_ms": 1000},
])
def test_elevated_latency_or_skew_prevents_primary_even_with_high_score(changes):
    row = probe(**changes)
    assert report(row).score >= 80
    assert plan(row).venues["alpha"].state == sla.DEGRADED


@pytest.mark.parametrize("skew", [-5000, 5000])
def test_clock_skew_at_the_critical_threshold_opens_circuit(skew):
    route = plan(probe(clock_skew_ms=skew)).venues["alpha"]
    assert route.state == sla.CIRCUIT_OPEN
    assert route.reduce_only_allowed and route.emergency_flatten_required


def test_ws_grace_measured_from_first_consecutive_disconnected_probe():
    rows = [probe(timestamp_ms=NOW - 5_001),
            probe(timestamp_ms=NOW - 5_000, ws_connected=False), probe(ws_connected=False)]
    assert plan(*rows[:-1], now=NOW - 1).venues["alpha"].state == sla.REDUCE_ONLY
    assert plan(*rows).venues["alpha"].state == sla.CIRCUIT_OPEN


def test_disconnect_without_connection_evidence_opens_circuit():
    assert plan(probe(ws_connected=False)).venues["alpha"].state == sla.CIRCUIT_OPEN


def test_score_uses_five_bounded_penalties():
    perfect = report(probe())
    poor = report(probe(rest_rtt_ms=200_000, order_ack_ms=200_000, ws_rtt_ms=200_000,
                        quote_age_ms=200_000, clock_skew_ms=10_000, seq_gaps=100,
                        orders_rejected=100, rate_limit_used_pct=100, ws_connected=False))
    assert perfect.score == D("100.00")
    assert poor.score == D("0.00")
    assert len(poor.penalties) == 5 and all(value > 0 for value in poor.penalties.values())


@pytest.mark.parametrize(("score", "state"), [
    ("100.00", "PRIMARY"), ("80.00", "PRIMARY"), ("79.99", "DEGRADED"),
    ("55.00", "DEGRADED"), ("54.99", "REDUCE_ONLY"), ("30.00", "REDUCE_ONLY"),
    ("29.99", "CIRCUIT_OPEN"), ("0.00", "CIRCUIT_OPEN"),
])
def test_traffic_light_score_boundaries(score, state):
    routing = sla.compute_failover_plan(
        {"alpha": replace(report(probe()), score=D(score))}, now_ms=NOW,
    )
    assert routing.venues["alpha"].state == state


@pytest.mark.parametrize("previous", ["CIRCUIT_OPEN", "REDUCE_ONLY", "DEGRADED"])
def test_recovery_requires_cooldown_and_buffer(previous):
    prior = {"alpha": sla.PriorVenueState(previous, NOW - 100)}
    cfg = sla.VenueSLAConfig(cooldown_ms=101)
    assert plan(probe(), prior=prior, config=cfg).venues["alpha"].state == previous
    ignored_score = replace(report(probe(), now=NOW + 1), score=D("87.99"))
    early = sla.compute_failover_plan({"alpha": ignored_score}, now_ms=NOW + 1,
                                     prior_venue_states=prior, config=cfg)
    assert early.venues["alpha"].state == sla.DEGRADED
    late = plan(probe(), now=NOW + 1, prior=prior, config=cfg)
    assert late.venues["alpha"].transition == sla.PriorVenueState(sla.PRIMARY, NOW + 1)


def test_downgrade_is_immediate_and_restarts_cooldown():
    cfg = sla.VenueSLAConfig(cooldown_ms=500)
    first = plan(probe(), config=cfg).venues["alpha"]
    downgrade = plan(probe(timestamp_ms=NOW + 1, rate_limit_used_pct=90), now=NOW + 1,
                     prior={"alpha": first.transition}, config=cfg).venues["alpha"]
    assert downgrade.transition == sla.PriorVenueState(sla.REDUCE_ONLY, NOW + 1)
    next_route = plan(probe(timestamp_ms=NOW + 500), now=NOW + 500,
                      prior={"alpha": downgrade.transition}, config=cfg).venues["alpha"]
    assert next_route.transition == downgrade.transition


def test_future_prior_state_is_rejected():
    with pytest.raises(ValueError, match="transition"):
        plan(probe(), prior={"alpha": {"state": sla.PRIMARY, "last_transition_ms": NOW + 1}})


def test_exact_rounded_weights_and_deterministic_remainder():
    routing = plan(probe("charlie"), probe("alpha"), probe("bravo"), probe("blocked", rate_limit_used_pct=90))
    weights = {venue: route.new_risk_weight for venue, route in routing.venues.items()}
    assert weights == {"alpha": D("0.3334"), "blocked": D("0.0000"),
                       "bravo": D("0.3333"), "charlie": D("0.3333")}
    assert str(sum(weights.values())) == "1.0000"
    assert not routing.global_routing_halt


def test_weight_cap_redistributes_excess_in_four_decimal_units():
    cfg = sla.VenueSLAConfig(max_single_venue_weight=D("0.55009"))
    routing = plan(probe(), probe("beta", clock_skew_ms=1000), config=cfg)
    assert routing.venues["alpha"].new_risk_weight == D("0.5500")
    assert routing.venues["beta"].new_risk_weight == D("0.4500")
    assert plan(probe(), config=cfg).venues["alpha"].new_risk_weight == D("1.0000")


def test_weight_cap_can_bind_multiple_venues_in_a_feasible_plan():
    cfg = sla.VenueSLAConfig(max_single_venue_weight=D("0.4"))
    routing = plan(probe(), probe("beta"), probe("delta", rest_rtt_ms=600), config=cfg)
    assert [route.new_risk_weight for route in routing.venues.values()] == [
        D("0.4000"), D("0.4000"), D("0.2000"),
    ]


def test_infeasible_weight_cap_halts_new_risk_but_preserves_reductions():
    cfg = sla.VenueSLAConfig(max_single_venue_weight=D("0.49"))
    routing = plan(probe(), probe("beta"), config=cfg)
    assert routing.global_routing_halt and routing.weight_cap_infeasible
    assert all(route.new_risk_weight == D("0.0000") and route.reduce_only_allowed
               for route in routing.venues.values())


def test_all_blocked_weights_are_zero_and_reductions_are_allowed():
    routing = plan(probe(rate_limit_used_pct=90), probe("beta", clock_skew_ms=5000))
    assert routing.global_routing_halt
    assert str(sum(route.new_risk_weight for route in routing.venues.values())) == "0.0000"
    assert all(route.reduce_only_allowed for route in routing.venues.values())


def test_empty_snapshot_is_halted():
    snapshot = sla.build_venue_sla_snapshot([], now_ms=NOW)
    assert sla.verify_venue_sla_snapshot(snapshot)
    assert snapshot["failover_plan"]["global_routing_halt"]
    assert snapshot["venues"] == []


@pytest.mark.parametrize("key", ["privateKey", "API-KEY", "clientSecret", "access_token",
                                 "walletSeed", "mnemonic", "Authorization", "passphrase",
                                 "wallet_key", "key", "sessionKey"])
def test_forbidden_keys_are_rejected_without_echoing_values(key):
    row = {**asdict(probe()), key: "do-not-echo"}
    with pytest.raises(ValueError, match="forbidden") as error:
        sla.build_venue_sla_snapshot([row], now_ms=NOW)
    assert "do-not-echo" not in str(error.value)


def test_addresses_are_masked_everywhere_and_preserve_distinct_venues():
    names = ["demo:0x" + "A" * 40, "demo:0x" + "b" * 64]
    snapshot = sla.build_venue_sla_snapshot(
        [probe(name, rate_limit_used_pct=90) for name in names], now_ms=NOW,
    )
    encoded = json.dumps(snapshot)
    assert "0x" not in encoded
    assert len({item["venue"] for item in snapshot["venues"]}) == 2
    assert sla.verify_venue_sla_snapshot(snapshot)
    assert not any(name in encoded for name in names)
    assert "b" * 24 not in encoded


def test_masked_venue_can_reuse_prior_state_under_case_insensitive_address():
    original = "demo:0x" + "A" * 40
    first = plan(probe(original, rate_limit_used_pct=90))
    prior = {venue: route.transition for venue, route in first.venues.items()}
    following = plan(probe(original.lower()), now=NOW + 1, prior=prior)
    assert following.venues.keys() == first.venues.keys()
    assert next(iter(following.venues.values())).state == sla.REDUCE_ONLY


def test_snapshot_order_and_decimal_context_do_not_change_digest():
    rows = [probe("beta", rest_rtt_ms="7.1100"), probe(rest_rtt_ms=D("7.11"))]
    expected = sla.build_venue_sla_snapshot(rows, now_ms=NOW)
    with localcontext() as ctx:
        ctx.prec = 2
        ctx.rounding = ROUND_UP
        assert sla.build_venue_sla_snapshot(reversed(rows), now_ms=NOW) == expected


def redigest(snapshot):
    body = {key: value for key, value in snapshot.items() if key != "content_sha256"}
    body["content_sha256"] = hashlib.sha256(json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
    ).encode("ascii")).hexdigest()
    return body


@pytest.mark.parametrize(("key", "replacement"), [
    ("schema", "wrong"), ("paper_shadow_only", 1), ("live_order_capable", True),
    ("now_ms", False), ("now_ms", -1), ("alerts", "wrong"),
    ("summary", {"nested": [{"APIKey": "do-not-echo"}]}),
    ("alerts", [{"venue": "0x" + "1" * 40}]),
])
def test_snapshot_verifier_rejects_unsafe_content_even_with_matching_hash(key, replacement):
    snapshot = sla.build_venue_sla_snapshot([probe()], now_ms=NOW)
    snapshot[key] = replacement
    assert not sla.verify_venue_sla_snapshot(redigest(snapshot))


def test_snapshot_digest_detects_tampering():
    snapshot = sla.build_venue_sla_snapshot([probe()], now_ms=NOW)
    assert sla.verify_venue_sla_snapshot(redigest(snapshot))
    snapshot["failover_plan"]["global_routing_halt"] = True
    assert not sla.verify_venue_sla_snapshot(snapshot)


def replay_frames():
    return [
        {"now_ms": NOW + index, "samples": [asdict(probe(
            timestamp_ms=NOW + index, rate_limit_used_pct=rate,
        ))]}
        for index, rate in enumerate((20, 92, 20, 25, 99, 20))
    ]


def test_strict_prefix_causality():
    proof = prove_causality(sla.venue_sla_digest_series, replay_frames(), seed=42)
    assert proof["passed"]
    assert set(proof["prefix_sha256"]) == set(range(1, 6))


def test_future_probe_lookahead_fails_causality_negative_control():
    def peek_at_next_probe(frames):
        return [
            int(sla.build_venue_sla_snapshot(
                frames[min(index + 1, len(frames) - 1)]["samples"],
                now_ms=frames[min(index + 1, len(frames) - 1)]["now_ms"],
            )["content_sha256"], 16)
            for index in range(len(frames))
        ]

    proof = prove_causality(peek_at_next_probe, replay_frames(), seed=42)
    assert not proof["passed"]
    assert (proof["cut"], proof["offending_index"]) == (1, 0)


def test_replay_carries_transition_state_between_frames():
    frames = replay_frames()[:3]
    digests = sla.venue_sla_digest_series(frames)
    manual = sla.build_venue_sla_snapshot(
        frames[2]["samples"], now_ms=frames[2]["now_ms"],
        prior_venue_states={"alpha": sla.PriorVenueState(sla.REDUCE_ONLY, NOW + 1)},
    )
    assert digests[-1] == int(manual["content_sha256"], 16)


def test_replay_rejects_out_of_order_frames_and_retains_prior_state():
    steps = replay_frames()[:3]
    bad = {"now_ms": NOW, "samples": [asdict(probe("unseen"))]}
    digests = sla.venue_sla_digest_series([*steps[:2], bad, steps[2]])
    expected = sla.venue_sla_digest_series(steps)
    assert digests[:2] + digests[3:] == expected
    assert digests[2] not in expected


def test_atomic_cli_output_replaces_prior_file_and_is_deterministic(tmp_path):
    out = tmp_path / "venue_sla.json"
    out.write_text("old snapshot")
    command = [sys.executable, "-X", "specialize=0", "-m", "apex.venue_sla_engine",
               "--offline-sample", "--out", str(out)]
    subprocess.run(command, check=True, capture_output=True, timeout=30)
    first = out.read_bytes()
    assert sla.verify_venue_sla_snapshot(json.loads(first))
    subprocess.run(command, check=True, capture_output=True, timeout=30)
    assert out.read_bytes() == first
    assert list(tmp_path.iterdir()) == [out]


def test_replace_failure_preserves_existing_file_and_cleans_temp(tmp_path, monkeypatch):
    out = tmp_path / "venue_sla.json"
    out.write_bytes(b"old")

    def fail_replace(source, target):
        assert source.parent == target.parent == tmp_path
        raise OSError("replace failure")

    monkeypatch.setattr(sla.os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failure"):
        sla.main(["--offline-sample", "--out", str(out)])
    assert out.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [out]
