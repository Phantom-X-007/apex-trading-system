"""Wave 40-D regression canaries use temporary state and isolated public transports."""
from __future__ import annotations

import hashlib
import io
import json
import time
import threading
from concurrent.futures import ThreadPoolExecutor

from apex import alert_config, hl_status
from apex.app import apex2_data as A2, data as D, stream as ST
from apex.intel_aggregator import aggregate_institutional_intel, canonical_json, verify_intel_summary
from scripts import refresh_all_intel as B
from scripts import refresh_live_master_app as RLM
from tests.test_app import _req, phones, root, server  # noqa: F401
from tests.test_stream import Fake, _poller


def test_health_exception_is_safe_on_viewer_overview_and_stream(server, phones, monkeypatch):
    secret = "synthetic-canary-47cff807"

    def fail():
        raise RuntimeError(f"connection detail {secret}")

    health = D.Health()
    monkeypatch.setattr(hl_status, "check", fail)
    monkeypatch.setattr(D, "HEALTH", health)
    health.run_once()
    poller = _poller(Fake(), None, poll_s=0.05, stream_max_s=0.2, keepalive_s=0.1, idle_stop_s=0.2)
    poller.src.overview = D.overview
    monkeypatch.setattr(ST, "POLLER", poller)
    headers = {"X-APEX-Token": phones[2]}
    for path in ("/api/overview", "/api/stream?once=1", "/api/stream"):
        code, body, _ = _req(server, path, headers=headers)
        assert code == 200
        assert secret.encode() not in body
        assert b"HEALTH_CHECK_ERROR:RuntimeError" in body


def test_warm_overview_opens_alert_config_at_most_once(root, monkeypatch):
    config = D.APP / "alerts.json"
    config.parent.mkdir()
    config.write_text('{"topic":"test-private-topic"}', encoding="utf-8")
    monkeypatch.setattr(alert_config, "FILE", config)
    B.write_snapshots_atomic(D.STATE, B.offline_snapshots(int(time.time() * 1000)))
    opens = 0
    open_file = io.open

    def counted(file, *args, **kwargs):
        nonlocal opens
        if file == config:
            opens += 1
        return open_file(file, *args, **kwargs)

    monkeypatch.setattr(io, "open", counted)
    D.overview()
    D.overview()
    assert opens <= 1
    assert D.redact("test-private-topic") == "[alert-topic]"


def test_provenance_rejects_unsigned_foreign_and_replaced_rows(tmp_path):
    content = '{"schema":"apex.portfolio_risk.v1"}\n'
    risk = tmp_path / "portfolio_risk.json"
    risk.write_bytes(content.encode())
    (tmp_path / "foreign.json").write_bytes(content.encode())
    row = {"file": risk.name, "origin": "offline_fixture", "wire_sha256": hashlib.sha256(content.encode()).hexdigest()}
    sidecar = tmp_path / B.PROVENANCE_FILE
    body = {"schema": B.PROVENANCE_SCHEMA, "feeds": {
        "portfolio_risk": row, "funding_basis": row | {"file": "foreign.json"},
    }}
    sidecar.write_text(canonical_json(body), encoding="utf-8")
    assert D._load_snapshot_provenance(tmp_path) == {}
    digest = hashlib.sha256(canonical_json(body).encode()).hexdigest()
    sidecar.write_text(canonical_json(body | {"snapshot_sha256": digest}), encoding="utf-8")
    assert D._load_snapshot_provenance(tmp_path) == {"portfolio_risk": "offline_sample"}
    risk.write_text(content.replace("v1", "v2"), encoding="utf-8")
    assert D._load_snapshot_provenance(tmp_path) == {}


def test_alert_scope_and_feed_integrity(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "LOOPS", ("fast_watch",))
    monkeypatch.setattr(D, "_loop_state", lambda name: (False, None, None, "stopped"))
    overview = {
        "loops": D.loops(),
        "flags": [{"runner": "mainnet", "flag": "HALT", "stale": True},
                  {"runner": "paper", "flag": "FLATTEN", "is_simulated": True}],
        "ops_sentinel": {"available": True, "status": "CRIT", "age_s": None, "alerts": [{"severity": "CRIT"}]},
        "telemetry_spine": {"available": True, "status": "CRIT", "age_s": 1, "hash_verified": False, "cap_pin_count": 2},
    }
    triage = D.build_alert_triage(overview, state_dir=tmp_path)
    assert [item["feed"] for item in triage["stale_feeds"]] == ["ops_sentinel"]
    assert {(r["source"], r["scope"]) for r in triage["actionable_live"]} == {
        ("loop", "testnet"), ("telemetry_spine", "system"),
    }
    assert [(r["kind"], r["scope"]) for r in ST.alerts(overview)] == [("loop", "testnet")]


def test_intel_summary_explicit_origin_covers_new_and_previous_wire_formats(tmp_path):
    path = tmp_path / "intel_summary.json"
    for mode, origin in (("live-public", "live_public"), ("saved", "local_verified"), ("offline-sample", "offline_sample")):
        summary = aggregate_institutional_intel({}, now_ms=1, input_mode=mode)
        assert summary["data_origin"] == origin and verify_intel_summary(summary)
        previous = {k: v for k, v in summary.items() if k not in {"data_origin", "snapshot_sha256"}}
        previous["snapshot_sha256"] = hashlib.sha256(canonical_json(previous).encode()).hexdigest()
        path.write_text(canonical_json(previous), encoding="utf-8")
        assert D._resolve_feed_origin(tmp_path, {}, "intel_summary", filename=path.name) == origin


def test_empty_signed_telemetry_cannot_replace_saved_live_data(tmp_path, monkeypatch):
    now = 1796000000000
    previous = B.offline_snapshots(now)
    previous["telemetry_spine"] = previous["telemetry_spine"]
    B.write_snapshots_atomic(tmp_path, previous)
    path = tmp_path / "telemetry_spine.json"
    before = path.read_bytes(), path.stat().st_mtime_ns
    body = {"schema": "apex.telemetry_spine.v1", "generated_ms": now + 1000, "funding_spreads": [],
            "hip3_dislocations": {"markets": []}, "errors": [{"source": "hyperliquid", "error": "TimeoutError"}]}
    empty = body | {"snapshot_sha256": hashlib.sha256(canonical_json(body).encode()).hexdigest()}
    monkeypatch.setattr(RLM, "_fetch_spine", lambda budget: empty)
    report = RLM.run_fast_public_refresh(state_dir=tmp_path, now_ms=now + 1000, feeds={"telemetry_spine"})
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert report["feeds_refreshed"] == [] and "telemetry_spine" in report["isolated_errors"]


def test_cold_flashloan_single_flight_never_waits_for_compute(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def compute():
        calls.append(threading.get_ident())
        entered.set()
        release.wait(5)
        with A2._SUITE_LOCK:
            A2._FLASHLOAN_MEV_CACHE["payload"] = {"available": True}
        return {"available": True}

    monkeypatch.setattr(A2, "_FLASHLOAN_MEV_CACHE", {})
    monkeypatch.setattr(A2, "_FLASHLOAN_WARM_THREAD", None)
    monkeypatch.setattr(A2, "_FLASHLOAN_RETRY_AT", 0)
    monkeypatch.setattr(A2, "_compute_flashloan_mev_suite", compute)
    try:
        assert A2._build_flashloan_mev_suite({}, direct=False)["status"] == "COMPUTING_CACHE"
        assert entered.wait(2)
        assert A2._build_flashloan_mev_suite({}, direct=False)["status"] == "COMPUTING_CACHE"
        assert len(calls) == 1 and calls[0] != threading.get_ident()
    finally:
        release.set()
        if A2._FLASHLOAN_WARM_THREAD:
            A2._FLASHLOAN_WARM_THREAD.join(5)
    assert A2._build_flashloan_mev_suite({}, direct=False) == {"available": True}


def test_snapshot_cache_copies_roles_and_updates_age(tmp_path, monkeypatch):
    stamp = 1796000000
    path = tmp_path / "tenant_entitlements_snapshot.json"
    path.write_text(json.dumps({"schema": "apex.tenant_entitlements.v1", "generated_ms": stamp * 1000,
                                "total_mrr_usd": "500", "total_arr_usd": "6000",
                                "tenants": [{"tier": "STANDARD"}]}), encoding="utf-8")
    monkeypatch.setattr(D, "now_utc", lambda: stamp + 1)
    owner = D.tenant_entitlements_snapshot(path, include_owner_billing=True)
    owner["tier_counts"].clear()
    assert owner["billing_visible"] and owner["age_s"] == 1
    monkeypatch.setattr(D, "now_utc", lambda: stamp + 21)
    viewer = D.tenant_entitlements_snapshot(path)
    assert viewer["total_mrr_usd"] is None and viewer["billing_visible"] is False
    assert viewer["tier_counts"] == {"STANDARD": 1} and viewer["age_s"] == 21
    assert D._parse_snapshot.cache_info().maxsize <= 128


def test_overview_resolves_provenance_and_classifies_once(root, monkeypatch):
    loads, builds = [], []
    load, build = D._load_snapshot_provenance, D._build_alert_triage

    def tracked_load(*args, **kwargs):
        loads.append(1)
        return load(*args, **kwargs)

    def tracked_build(*args, **kwargs):
        builds.append(1)
        return build(*args, **kwargs)

    monkeypatch.setattr(D, "_load_snapshot_provenance", tracked_load)
    monkeypatch.setattr(D, "_build_alert_triage", tracked_build)
    out = D.overview()
    assert loads == builds == [1]
    assert out["alert_triage"] == out["intel_workbench"]["alert_triage"]


def test_active_disk_flags_survive_runner_reader_failure(root, monkeypatch):
    (D.STATE / "mainnet" / "book").mkdir(parents=True)
    (D.STATE / "mainnet" / "book" / "HALT").touch()
    (D.EXEC / "paper" / "FLATTEN").touch()
    refused = D.EXEC / "stack_max" / "testnet" / "REFUSED"
    refused.touch()

    def unavailable(*args):
        raise ValueError("unreadable runner status")

    monkeypatch.setattr(D, "runner_summary", unavailable)
    triage = D.overview()["alert_triage"]
    flags = {(row["scope"], row["summary"].split()[0]) for row in triage["actionable_live"] if row["source"] == "runner_flag"}
    assert ("mainnet", "HALT") in flags and ("testnet", "REFUSED") in flags and ("paper", "FLATTEN") in flags
    refused.unlink()
    assert not any(row["summary"].startswith("REFUSED") for row in D.overview()["alert_triage"]["actionable_live"])


def test_partial_venue_failure_preserves_the_failed_measurement_clock(tmp_path):
    now = 1796000000000
    next_hour = now + 3600000
    both = RLM._build_offline_venue_transport(now)
    RLM.run_fast_public_refresh(state_dir=tmp_path, now_ms=now, feeds={"venue_measurements"}, venue_transport=both)
    path = tmp_path / "venue_measurements.json"
    original = json.loads(path.read_bytes())
    next_sample = RLM._build_offline_venue_transport(next_hour)

    def no_peg(url, body):
        if body is not None:
            raise TimeoutError("simulated peg outage")
        return next_sample(url, body)

    report = RLM.run_fast_public_refresh(state_dir=tmp_path, now_ms=next_hour, feeds={"venue_measurements"},
                                         venue_transport=no_peg)
    latest = json.loads(path.read_bytes())
    assert latest["upbit_kimchi"]["hour_utc"] > original["upbit_kimchi"]["hour_utc"]
    assert latest["upbit_kimchi"]["data_origin"] == "live_public"
    assert latest["hl_stable_peg"] == original["hl_stable_peg"]
    assert latest["hl_stable_peg"]["book_time_ms"] < latest["now_ms"]
    assert report["isolated_errors"]["hl_stable_peg"] == "TimeoutError"


def test_parallel_budget_returns_without_late_publication(tmp_path, monkeypatch):
    now = 1796000000000
    known = B.offline_snapshots(now)["telemetry_spine"]
    entered = threading.Event()
    release = threading.Event()

    def blocked(budget):
        entered.set()
        release.wait(5)
        return known

    monkeypatch.setattr(RLM, "_fetch_spine", blocked)
    monkeypatch.setattr(RLM, "_fetch_sentinel", lambda budget: (_ for _ in ()).throw(ValueError()))
    try:
        report = RLM.run_fast_public_refresh(state_dir=tmp_path, now_ms=now, timeout_s=0.25,
                                             feeds={"ops_sentinel", "telemetry_spine"})
        assert entered.is_set() and not release.is_set()
        assert report["isolated_errors"] == {"ops_sentinel": "ValueError", "telemetry_spine": "PUBLIC_REFRESH_TIMEOUT"}
        assert report["feeds_refreshed"] == []
    finally:
        release.set()
    assert not (tmp_path / "telemetry_spine.json").exists()


def test_concurrent_publishers_merge_and_bind_provenance(tmp_path, monkeypatch):
    now = 1796000000000
    snapshots = B.offline_snapshots(now)
    barrier = threading.Barrier(2)

    def snapshot(feed):
        barrier.wait(5)
        return snapshots[feed]

    monkeypatch.setattr(RLM, "_fetch_spine", lambda budget: snapshot("telemetry_spine"))
    monkeypatch.setattr(RLM, "_fetch_oracle", lambda budget: snapshot("oev_oracle"))
    with ThreadPoolExecutor(2) as callers:
        results = [callers.submit(RLM.run_fast_public_refresh, state_dir=tmp_path, now_ms=now, feeds={feed})
                   for feed in ("telemetry_spine", "oev_oracle")]
        assert all(result.result(timeout=10)["provenance_updated"] for result in results)
    assert {"telemetry_spine": "live_public", "oev_oracle": "live_public", "intel_summary": "live_public"}.items() <= (
        D._load_snapshot_provenance(tmp_path).items()
    )


def test_refresh_worker_preserves_partial_errors_and_backs_off_by_feed(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "STATE", tmp_path)
    status = {"selected": {"telemetry_spine", "weather_markets", "venue_measurements"}}
    monkeypatch.setattr(D, "_PUBLIC_REFRESH_STATE", status)
    report = {"feeds_refreshed": ["telemetry_spine", "venue_measurements"],
              "isolated_errors": {"telemetry_spine": "PARTIAL:bybit:TimeoutError", "weather_markets": "TimeoutError",
                                  "hl_stable_peg": "TimeoutError"}}
    monkeypatch.setattr(RLM, "run_fast_public_refresh", lambda **kw: report)
    D._public_refresh_worker()
    assert status["partial_errors"] == report["isolated_errors"]
    assert set(status["backoff"]) == {"venue_measurements", "weather_markets"}
    assert status["backoff"]["weather_markets"][0] == 1
    D._public_refresh_worker()
    assert status["backoff"]["weather_markets"][0] == 2


def test_live_recorder_admission_validates_all_three_observation_sets(tmp_path):
    now = 1796000000000
    transport = RLM.recorders.build_sample_transport(now)
    names = {"usd_rate_map", "weather_markets", "ground_truth_desk"}
    report = RLM.run_fast_public_refresh(state_dir=tmp_path, now_ms=now, feeds=names, recorder_transport=transport)
    assert names <= set(report["feeds_refreshed"]), report["isolated_errors"]
    assert all(D._load_snapshot_provenance(tmp_path)[name] == "live_public" for name in names)


def test_full_refresh_retains_public_files_and_provenance_during_total_outage(tmp_path, monkeypatch):
    now = 1796000000000
    samples = B.offline_snapshots(now)
    monkeypatch.setattr(RLM, "_fetch_sentinel", lambda budget: samples["ops_sentinel"] | {"observation_count": 1})
    monkeypatch.setattr(RLM, "_fetch_spine", lambda budget: samples["telemetry_spine"])
    monkeypatch.setattr(RLM, "_fetch_oracle", lambda budget: samples["oev_oracle"])
    recorder = RLM.recorders.build_sample_transport(now)
    venue = RLM._build_offline_venue_transport(now)
    RLM.run_fast_public_refresh(state_dir=tmp_path, now_ms=now, recorder_transport=recorder, venue_transport=venue)
    public_paths = [tmp_path / filename for filename in RLM._PUBLIC_STATE_FILES.values()]
    prior = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in public_paths}

    def down(*args, **kwargs):
        raise TimeoutError("simulated public outage")

    for name in ("_fetch_sentinel", "_fetch_spine", "_fetch_oracle"):
        monkeypatch.setattr(RLM, name, down)
    for name in ("build_master_fund_ab_live", "build_neural_meshes_live", "build_secrets_frontier_live"):
        monkeypatch.setattr(RLM, name, down)
    report = RLM.run_live_master_refresh(state_dir=tmp_path, data_dir=tmp_path / "no-data", now_ms=now + 1000,
                                         recorder_transport=down, venue_transport=down,
                                         run_solana_bench=False, skip_subprocesses=True)
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in public_paths} == prior
    assert set(RLM._PUBLIC_STATE_FILES) <= D._load_snapshot_provenance(tmp_path).keys()
    assert report["isolated_errors"]["telemetry_spine"] == "TimeoutError"
