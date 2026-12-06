"""Wave 39-A (pure Lane A): zero stale alerts in the app.

Three root causes, one test group each:

1. ``institutional_intel_snapshots()`` counted the 23 offline stress fixtures (and live feeds hours past their TTL) as live
   CRIT/WARN. Now every vertical carries ``data_origin`` / ``is_simulated`` / ``is_stale``, the ``live_*`` figures count only real,
   fresh verticals, and ``alert_triage`` (``apex.alert_triage.v1``) splits actionable live alerts, stale feeds and simulated fixtures.
2. Live public feeds went stale between full 26-stage refreshes: ``run_fast_public_refresh`` / ``--fast-public-only`` refreshes only
   the public feeds, and ``ops_telemetry()`` starts a throttled, guarded background refresh.
3. ``stream.alerts()`` carried no scope, so testnet flags toasted on the live and paper views: every alert now says
   ``scope`` / ``stale`` / ``source`` and the stream snapshot carries ``alert_triage_counts``.

Nothing here touches the network: every public read is injected, every state directory is a tmp_path.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from apex.app import data as D
from apex.app import stream as ST
from apex.intel_aggregator import canonical_json, verify_intel_summary
from scripts import refresh_all_intel as B
from scripts import refresh_live_master_app as RLM
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401  (fixtures)
from tests.test_stream import Clock, Fake, _poller

HOUR_MS = 3_600_000
ADDR = "0x1234567890abcdef1234567890abcdef12345678"
FAKE_SK = "sk-live-secret9876543210abcdef"
FAKE_PRIV = "0x" + "ab" * 32
PUBLIC_FEEDS = ("ops_sentinel", "telemetry_spine", "oev_oracle", "usd_rate_map", "weather_markets", "ground_truth_desk")


# ------------------------------------------------------------------------------------------------ shared sample state
@pytest.fixture(scope="module")
def now_ms() -> int:
    return int(time.time() * 1000)


@pytest.fixture(scope="module")
def sample_fresh(now_ms):
    """All 38 offline sample snapshots stamped now (every one of them an offline fixture)."""
    return B.offline_snapshots(now_ms)


@pytest.fixture(scope="module")
def sample_next(now_ms):
    """Samples stamped five seconds later: stand-ins for what the public feeds answer during a refresh (different bytes than the files)."""
    return B.offline_snapshots(now_ms + 5_000)


@pytest.fixture(scope="module")
def sample_old(now_ms):
    """The same samples stamped three hours ago (well past every live TTL)."""
    return B.offline_snapshots(now_ms - 3 * HOUR_MS)


def _write(state: Path, snaps) -> Path:
    B.write_snapshots_atomic(state, snaps)
    return state


def _fixtures_only(tmp_path: Path, sample_fresh) -> Path:
    return _write(tmp_path / "state", sample_fresh.copy())


def _sidecar(state: Path) -> dict:
    return json.loads((state / B.PROVENANCE_FILE).read_text(encoding="utf-8"))


def _with_digest(body: dict) -> dict:
    return {**body, "snapshot_sha256": hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()}


def _write_sidecar(state: Path, feeds: dict) -> None:
    body = {"schema": B.PROVENANCE_SCHEMA, "paper_shadow_only": True, "live_order_capable": False, "feeds": feeds}
    (state / B.PROVENANCE_FILE).write_bytes(canonical_json(_with_digest(body)).encode("utf-8") + b"\n")


# ------------------------------------------------------------------------------------------------ 1a. provenance loader
def test_provenance_missing_corrupt_or_foreign_schema_is_empty_not_an_error(tmp_path):
    assert D._load_snapshot_provenance(tmp_path) == {}
    (tmp_path / B.PROVENANCE_FILE).write_text("{not json", encoding="utf-8")
    assert D._load_snapshot_provenance(tmp_path) == {}
    (tmp_path / B.PROVENANCE_FILE).write_text(json.dumps({"schema": "apex.something.else", "feeds": {"risk": {"origin": "offline_fixture"}}}), encoding="utf-8")
    assert D._load_snapshot_provenance(tmp_path) == {}
    (tmp_path / B.PROVENANCE_FILE).write_text(json.dumps({"schema": B.PROVENANCE_SCHEMA, "feeds": ["not", "a", "dict"]}), encoding="utf-8")
    assert D._load_snapshot_provenance(tmp_path) == {}


def test_provenance_maps_every_recorded_origin_onto_the_three_words(tmp_path):
    origins = {
        "portfolio_risk": {"origin": "offline_fixture"},
        "onchain_flow": {"data_origin": "offline_sample"},
        "ops_sentinel": {"origin": "saved_producer"},                 # a live public recorder's file
        "tenant_entitlements": {"origin": "saved_producer"},          # any other producer's file
        "usd_rate_map": {"origin": "live_public"},
        "sor_plan": {"origin": "offline_fixture"},
        "mm_quoting": {"origin": "local_verified"},
        "vol_surface": {"origin": "CI_DETERMINISTIC_BENCHMARK"},      # a bound row with an unknown origin
    }
    feeds = {}
    for name, origin in origins.items():
        filename = B.SNAPSHOT_FILES[name]
        wire = canonical_json({"fixture": name}).encode("utf-8") + b"\n"
        (tmp_path / filename).write_bytes(wire)
        feeds[name] = {"file": filename, "wire_sha256": hashlib.sha256(wire).hexdigest(), **origin}
    feeds["funding_basis"] = "offline_fixture"                       # unsigned per-file marks are ignored
    feeds["foreign"] = feeds["portfolio_risk"]                       # a foreign feed cannot vouch for a canonical file
    _write_sidecar(tmp_path, feeds)
    got = D._load_snapshot_provenance(tmp_path)
    assert got == {
        "portfolio_risk": "offline_sample", "onchain_flow": "offline_sample", "ops_sentinel": "live_public",
        "tenant_entitlements": "local_verified", "usd_rate_map": "live_public", "sor_plan": "offline_sample",
        "mm_quoting": "local_verified",
    }


def test_a_fixture_mark_is_bound_to_the_exact_bytes_written(tmp_path):
    body = b'{"schema":"apex.portfolio_risk.v1"}\n'
    path = tmp_path / "portfolio_risk.json"
    path.write_bytes(body)
    row = {"file": path.name, "origin": "offline_fixture", "wire_sha256": hashlib.sha256(body).hexdigest()}
    _write_sidecar(tmp_path, {"portfolio_risk": row})
    assert D._load_snapshot_provenance(tmp_path)["portfolio_risk"] == "offline_sample"
    # A producer rewrite invalidates the old fixture binding, even if the decoded object is identical.
    path.write_bytes(body.replace(b"\n", b"\r\n"))
    provenance = D._load_snapshot_provenance(tmp_path)
    assert "portfolio_risk" not in provenance
    assert D._resolve_feed_origin(tmp_path, provenance, "portfolio_risk", filename=path.name) == "unknown"


def test_explicit_markers_inside_a_snapshot_win(tmp_path, sample_fresh):
    state = _write(tmp_path / "state", sample_fresh.copy())
    # no sidecar at all: nothing marks anything, so every vertical counts as live (never hide a real alert)
    (state / B.PROVENANCE_FILE).unlink()
    plain = D.institutional_intel_snapshots(state)
    assert plain["risk"]["data_origin"] == "unknown" and plain["risk"]["is_simulated"] is False

    for marker in ({"is_sample": True}, {"sample_fixture": True}, {"data_origin": "offline_sample"}, {"data_origin": "offline_fixture"}):
        doc = json.loads((state / "portfolio_risk.json").read_text(encoding="utf-8"))
        doc.update(marker)
        (state / "portfolio_risk.json").write_text(json.dumps(doc), encoding="utf-8")
        tagged = D.institutional_intel_snapshots(state)["risk"]
        assert tagged["data_origin"] == "offline_sample" and tagged["is_simulated"] is True, marker
        doc = {k: v for k, v in doc.items() if k not in marker}
        (state / "portfolio_risk.json").write_text(json.dumps(doc), encoding="utf-8")

    # a snapshot that says it is live beats a sidecar fixture mark: unknown provenance never hides an alert
    _write(state, sample_fresh.copy())
    doc = json.loads((state / "portfolio_risk.json").read_text(encoding="utf-8"))
    doc["data_origin"] = "live_public"
    (state / "portfolio_risk.json").write_text(json.dumps(doc), encoding="utf-8")
    assert D.institutional_intel_snapshots(state)["risk"]["data_origin"] == "live_public"


# ------------------------------------------------------------------------------------------------ 1b. intel tagging and counts
def test_offline_fixtures_never_count_as_live_but_the_old_figures_stay(tmp_path, sample_fresh):
    state = _fixtures_only(tmp_path, sample_fresh)
    intel = D.institutional_intel_snapshots(state)
    # every pre-Wave-39 top-level key survives
    for key in ("schema", "overall_status", "present_count", "total_verticals", "crit_count", "warn_count", "intel_summary", "tuesday_golive", "screener"):
        assert key in intel
    for _k, _feed, _f, _label in D._INTEL_VERTICAL_FEEDS:
        assert isinstance(intel[_k], dict)
    assert intel["total_verticals"] == 23 and intel["present_count"] == 23
    assert intel["crit_count"] > 0 and intel["overall_status"] == "CRIT"           # the raw figures keep their old meaning
    # ...but not one of them is a live emergency
    assert intel["live_overall_status"] == "MISSING"
    assert intel["live_crit_count"] == 0 and intel["live_warn_count"] == 0 and intel["stale_feed_count"] == 0
    assert intel["simulated_fixture_count"] == 23
    assert intel["simulated_crit_count"] == intel["crit_count"]
    for key, _feed, _f, _label in D._INTEL_VERTICAL_FEEDS:
        v = intel[key]
        assert v["data_origin"] == "offline_sample" and v["is_simulated"] is True and v["is_stale"] is False, key
    assert intel["screener"], "the stress rows are still listed"
    for row in intel["screener"]:
        assert row["data_origin"] == "offline_sample" and row["is_simulated"] is True and row["is_stale"] is False
        assert "age_s" in row
    tri = intel["alert_triage"]
    assert tri["schema"] == "apex.alert_triage.v1" and tri["status"] == "CLEAN"
    assert tri["actionable_live_count"] == 0 and tri["live_crit_count"] == 0 and tri["live_warn_count"] == 0
    assert tri["simulated_fixture_count"] > 0 and tri["simulated_fixtures"]
    assert all(x["data_origin"] == "offline_sample" and x["severity"] in ("CRIT", "WARN") for x in tri["simulated_fixtures"])


def test_the_vertical_table_matches_the_files_each_loader_reads(tmp_path, sample_fresh):
    """The provenance lookup is keyed by (vertical, feed, file); a drifted table would tag the wrong file as a fixture."""
    state = _fixtures_only(tmp_path, sample_fresh)
    intel = D.institutional_intel_snapshots(state)
    assert len(D._INTEL_VERTICAL_FEEDS) == 23 == intel["total_verticals"]
    for key, feed, filename, _label in D._INTEL_VERTICAL_FEEDS:
        assert intel[key]["source"] == f"state/{filename}", key
        assert B.SNAPSHOT_FILES[feed] == filename, feed


def test_a_fresh_real_vertical_is_live_and_its_alerts_stay_actionable(tmp_path, sample_fresh):
    snaps = sample_fresh.copy()
    snaps["oev_oracle"] = snaps["oev_oracle"]        # replacing the entry drops its fixture mark: a producer's file
    state = _write(tmp_path / "state", snaps)
    intel = D.institutional_intel_snapshots(state)
    oev = intel["oev"]
    assert oev["data_origin"] == "live_public" and oev["is_simulated"] is False and oev["is_stale"] is False
    assert intel["simulated_fixture_count"] == 22
    assert intel["live_overall_status"] in ("CRIT", "WARN", "OK")
    assert intel["live_crit_count"] + intel["live_warn_count"] <= 1                  # only the one real vertical can be live
    assert intel["crit_count"] > intel["live_crit_count"]                            # the old count still includes the 22 fixtures
    live_rows = [r for r in intel["screener"] if not r["is_simulated"]]
    assert live_rows and all(r["card"] == "oev" and r["data_origin"] == "live_public" for r in live_rows)
    tri = intel["alert_triage"]
    real = [x for x in tri["actionable_live"] if x["source"] == "screener"]
    assert real and all(x["scope"] == "market" and x["route"] == "#/home/neural" for x in real)
    assert len(real) == len([r for r in live_rows if r["severity"] in ("CRIT", "WARN")])   # nothing real is hidden
    assert {x["feed"] for x in tri["simulated_fixtures"]}.isdisjoint({"oev"})
    assert tri["status"] == "ACTION_NEEDED" if real else tri["status"] == "CLEAN"


def test_live_rows_outrank_simulated_rows_under_the_screener_cap(tmp_path, sample_fresh):
    snaps = sample_fresh.copy()
    snaps["oev_oracle"] = snaps["oev_oracle"]
    state = _write(tmp_path / "state", snaps)
    rows = D.institutional_intel_snapshots(state)["screener"]
    assert len(rows) <= 64
    flags = [r["is_simulated"] for r in rows]
    assert flags == sorted(flags), "real rows first, simulated rows after"


def test_stale_live_feeds_roll_up_instead_of_alerting(tmp_path, sample_fresh, sample_old):
    snaps = sample_fresh.copy()
    for name in ("oev_oracle", "ops_sentinel", "telemetry_spine"):
        snaps[name] = sample_old[name]               # real producer files, three hours old
    state = _write(tmp_path / "state", snaps)
    intel = D.institutional_intel_snapshots(state)
    assert intel["oev"]["data_origin"] == "live_public" and intel["oev"]["is_stale"] is True and intel["oev"]["age_s"] > D.LIVE_FEED_TTL_S
    assert intel["live_overall_status"] == "STALE" and intel["live_crit_count"] == 0 and intel["live_warn_count"] == 0
    assert intel["stale_feed_count"] == 1
    assert all(r["is_stale"] for r in intel["screener"] if r["card"] == "oev")
    tri = intel["alert_triage"]
    assert tri["status"] == "STALE_ONLY" and tri["actionable_live_count"] == 0
    stale = {x["feed"]: x for x in tri["stale_feeds"]}
    assert {"oev", "ops_sentinel", "telemetry_spine"} <= set(stale)
    for x in stale.values():
        assert x["route"] == "#/system/status" and x["age_s"] > x["ttl_s"] and x["data_origin"] == "live_public"
    assert not [x for x in tri["actionable_live"] if x["source"] in ("screener", "ops_sentinel", "telemetry_spine")]


def test_without_any_provenance_everything_counts_as_live(tmp_path, sample_fresh):
    state = _fixtures_only(tmp_path, sample_fresh)
    (state / B.PROVENANCE_FILE).unlink()
    intel = D.institutional_intel_snapshots(state)
    assert intel["simulated_fixture_count"] == 0
    assert intel["live_crit_count"] == intel["crit_count"] and intel["live_warn_count"] == intel["warn_count"]
    assert intel["live_overall_status"] == intel["overall_status"]
    assert intel["alert_triage"]["status"] == "ACTION_NEEDED"                        # fail toward visibility, never toward silence
    assert intel["alert_triage"]["simulated_fixtures"] == []


def test_missing_state_is_missing_not_ok(tmp_path):
    intel = D.institutional_intel_snapshots(tmp_path / "nothing")
    assert intel["overall_status"] == "MISSING" and intel["live_overall_status"] == "MISSING"
    assert intel["live_crit_count"] == 0 and intel["simulated_fixture_count"] == 0 and intel["stale_feed_count"] == 0
    assert intel["alert_triage"]["status"] == "CLEAN" and intel["alert_triage"]["last_public_refresh_age_s"] is None


# ------------------------------------------------------------------------------------------------ 1c. build_alert_triage
def _v(status="OK", *, origin="live_public", sim=False, stale=False, age=30.0, present=True) -> dict:
    return {"status": status, "present": present, "available": True, "age_s": age, "data_origin": origin, "is_simulated": sim, "is_stale": stale, "error": None}


def _row(card, sev="CRIT", *, origin="live_public", sim=False, stale=False, subject="BTC") -> dict:
    return {"category": card.upper(), "severity": sev, "subject": subject, "metric_bp": 200.0, "metric_label": "+200.0 bp", "detail": "dispersion_crit", "card": card,
            "data_origin": origin, "is_simulated": sim, "is_stale": stale, "age_s": 30.0}


def _ops(alerts=(), *, status="WARN", origin="live_public", age=30.0, available=True) -> dict:
    return {"available": available, "status": status, "age_s": age, "data_origin": origin, "alerts": list(alerts), "errors": [], "alert_count": len(alerts)}


def test_every_genuine_live_alert_stays_actionable_with_the_right_scope(tmp_path):
    o = {
        "health": {"bad": ["the tape is 2 h old"]},
        "loops": [{"name": "fast_watch", "label": "Fast watch", "running": False, "note": "stopped"},
                  {"name": "fullrate", "label": "Full rate", "running": None, "note": "not started: opt-in"}],
        "flags": [{"runner": "stack_omni/testnet", "flag": "FLATTEN"}, {"runner": "testnet", "flag": "HALT"},
                  {"runner": "mainnet", "flag": "HALT"}, {"runner": "fund", "flag": "PAUSED"}, {"runner": "crypto_book", "flag": "CIRCUIT L2"}],
        "testnet": {"refused": {"why": "margin"}},
        "ops_sentinel": _ops([{"check": "funding_cap", "severity": "CRIT", "subject": "MOVE", "message": "pinned at -50 bp/h"},
                              {"check": "hip3_oracle", "severity": "WARN", "subject": "xyz:SOXS", "message": "drift 76 bp"}], status="CRIT"),
        "telemetry_spine": {"available": True, "status": "WARN", "stale": False, "age_s": 12.0, "data_origin": "live_public", "present": True,
                            "cap_pin_count": 2, "dead_dexes": ["para"], "errors": ["bybit: timeout"]},
        "intel_workbench": {"schema": "apex.intel_workbench.v1", "oev": _v("CRIT"), "screener": [_row("oev", "CRIT"), _row("oev", "WARN", subject="ETH"), _row("oev", "INFO", subject="SOL")],
                            "tuesday_golive": _v("CRIT") | {"system_blocker_count": 2, "blockers": ["receipt missing"]}},
    }
    t = D.build_alert_triage(o, state_dir=tmp_path)
    assert t["schema"] == "apex.alert_triage.v1" and t["status"] == "ACTION_NEEDED"
    by = {}
    for x in t["actionable_live"]:
        by.setdefault((x["source"], x["scope"]), []).append(x)
    assert by[("health", "system")][0]["route"] == "#/system/status" and by[("health", "system")][0]["severity"] == "CRIT"
    assert [x["label"] for x in by[("loop", "system")]] == ["Fast watch stopped"]     # the opt-in loop that never started is not "stopped"
    flags = {(x["summary"].split()[0], x["scope"]): x for x in by_flat(t, "runner_flag")}
    assert flags[("FLATTEN", "testnet")]["severity"] == "CRIT" and flags[("HALT", "testnet")]["severity"] == "WARN"
    assert flags[("HALT", "mainnet")]["scope"] == "mainnet" and flags[("PAUSED", "paper")]["severity"] == "WARN"
    assert flags[("CIRCUIT", "paper")]["severity"] == "CRIT"
    assert all(x["route"] == "#/risk/limits" for x in by_flat(t, "runner_flag"))
    assert by[("testnet_refused", "testnet")][0]["route"] == "#/trade/testnet"
    sentinel = by[("ops_sentinel", "market")]
    assert {(x["severity"]) for x in sentinel} == {"CRIT", "WARN"} and all(x["route"] == "#/home/neural" for x in sentinel)
    spine = {x["label"] for x in by[("telemetry_spine", "market")]}
    assert spine == {"Funding cap-pins", "Dead HIP-3 dexes", "Spine feed errors"}
    shots = by[("screener", "market")]
    assert {x["severity"] for x in shots} == {"CRIT", "WARN"} and len(shots) == 2        # the INFO row is not an alert
    assert by[("tuesday_golive", "system")][0]["summary"].startswith("2 system blocker(s)")
    # severity ordering: every CRIT before every WARN
    sev = [x["severity"] for x in t["actionable_live"]]
    assert sev == sorted(sev, key=lambda s: 0 if s == "CRIT" else 1)
    assert t["actionable_live_count"] == len(t["actionable_live"])
    assert t["live_crit_count"] + t["live_warn_count"] == t["actionable_live_count"]
    assert t["stale_feed_count"] == 0 and t["simulated_fixture_count"] == 0


def by_flat(t: dict, source: str) -> list:
    return [x for x in t["actionable_live"] if x["source"] == source]


def test_simulated_and_stale_rows_never_become_actionable(tmp_path):
    o = {
        "ops_sentinel": _ops([{"check": "funding_cap", "severity": "CRIT", "subject": "OLD", "message": "stale drift"}], status="CRIT", age=7200.0),
        "telemetry_spine": {"available": True, "status": "CRIT", "stale": True, "age_s": 7200.0, "data_origin": "live_public", "present": True, "cap_pin_count": 3, "dead_dexes": [], "errors": []},
        "intel_workbench": {
            "schema": "apex.intel_workbench.v1",
            "risk": _v("CRIT", origin="offline_sample", sim=True), "onchain": _v("WARN", origin="offline_sample", sim=True),
            "oev": _v("CRIT", stale=True, age=9000.0), "vol": _v("OK"),
            "intel_summary": _v("OK", origin="unknown", stale=True, age=4000.0) | {"present": True},
            "tuesday_golive": _v("CRIT", origin="offline_sample", sim=True) | {"system_blocker_count": 5},
            "screener": [
                _row("risk", "CRIT", origin="offline_sample", sim=True, subject="2020-03 crash"), _row("onchain", "WARN", origin="offline_sample", sim=True, subject="USDC"),
                _row("oev", "CRIT", stale=True, subject="HYPE"),
            ],
        },
    }
    t = D.build_alert_triage(o, state_dir=tmp_path)
    assert t["actionable_live_count"] == 0 and t["live_crit_count"] == 0 and t["status"] == "STALE_ONLY"
    assert {x["feed"] for x in t["stale_feeds"]} == {"ops_sentinel", "telemetry_spine", "oev", "intel_summary"}
    ttl = {x["feed"]: x["ttl_s"] for x in t["stale_feeds"]}
    assert ttl["intel_summary"] == 1800.0 and ttl["ops_sentinel"] == 900.0
    sim = {x["feed"]: x for x in t["simulated_fixtures"]}
    assert set(sim) == {"risk", "onchain"} and sim["risk"]["severity"] == "CRIT" and sim["onchain"]["severity"] == "WARN"
    assert "2020-03 crash" in sim["risk"]["summary"] or "CRIT" in sim["risk"]["summary"]
    assert t["simulated_fixture_count"] == 2


def test_a_simulated_ops_sentinel_is_quarantined_not_alerted(tmp_path):
    o = {"ops_sentinel": _ops([{"check": "funding_cap", "severity": "CRIT", "subject": "X", "message": "sample"}], status="CRIT", origin="offline_sample")}
    t = D.build_alert_triage(o, state_dir=tmp_path)
    assert t["actionable_live_count"] == 0 and t["status"] == "CLEAN"
    assert [x["feed"] for x in t["simulated_fixtures"]] == ["ops_sentinel"]


def test_a_corrupt_live_feed_is_a_real_problem_and_a_missing_one_is_not(tmp_path):
    corrupt = {"available": False, "status": "CRIT", "age_s": 5.0, "alerts": [], "errors": ["state/ops_sentinel.json is unreadable or corrupt"]}
    t = D.build_alert_triage({"ops_sentinel": corrupt}, state_dir=tmp_path)
    assert [x["label"] for x in t["actionable_live"]] == ["Ops sentinel unreadable"] and t["actionable_live"][0]["severity"] == "CRIT"
    missing = {"available": False, "status": "MISSING", "alerts": [], "errors": []}
    assert D.build_alert_triage({"ops_sentinel": missing}, state_dir=tmp_path)["status"] == "CLEAN"
    bad_vertical = {"intel_workbench": {"schema": "apex.intel_workbench.v1", "tca": _v("CRIT") | {"available": False, "error": "state/tca_report.json is unreadable or corrupt"}}}
    t2 = D.build_alert_triage(bad_vertical, state_dir=tmp_path)
    assert [x["source"] for x in t2["actionable_live"]] == ["intel_vertical"] and t2["actionable_live"][0]["scope"] == "system"


def test_go_live_blockers_count_but_owner_checklist_items_do_not(tmp_path):
    base = {"schema": "apex.intel_workbench.v1", "tuesday_golive": _v("WARN", origin="unknown") | {"system_blocker_count": 0, "owner_action_count": 9, "blockers": []}}
    assert D.build_alert_triage({"intel_workbench": base}, state_dir=tmp_path)["actionable_live_count"] == 0
    blocked = {"schema": "apex.intel_workbench.v1", "tuesday_golive": _v("CRIT", origin="unknown") | {"system_blocker_count": 1, "blockers": ["pre-account receipt failed"]}}
    t = D.build_alert_triage({"intel_workbench": blocked}, state_dir=tmp_path)
    assert t["actionable_live_count"] == 1 and "pre-account receipt failed" in t["actionable_live"][0]["summary"]
    # a go-live audit is a repo audit, not a market feed: it has its own (long) TTL
    old = {"schema": "apex.intel_workbench.v1", "tuesday_golive": _v("CRIT", origin="unknown", age=3600.0) | {"system_blocker_count": 1}}
    assert D.build_alert_triage({"intel_workbench": old}, state_dir=tmp_path)["actionable_live_count"] == 1


def test_triage_lists_are_capped_but_the_counts_are_true(tmp_path):
    o = {"health": {"bad": [f"check {i} failed" for i in range(55)]},
         "intel_workbench": {"schema": "apex.intel_workbench.v1", **{k: _v("OK", origin="offline_sample", sim=True) for k in ("risk", "onchain")},
                             "screener": [_row("risk", "CRIT", origin="offline_sample", sim=True, subject=f"s{i}") for i in range(3)]}}
    t = D.build_alert_triage(o, state_dir=tmp_path)
    assert t["actionable_live_count"] == 55 and len(t["actionable_live"]) == 40
    assert len({x["id"] for x in t["actionable_live"]}) == 40                        # ids are stable and distinct
    # many simulated feeds: counted in full, listed up to 30
    feeds = {key: _v("CRIT", origin="offline_sample", sim=True) for key, *_ in D._INTEL_VERTICAL_FEEDS}
    t2 = D.build_alert_triage({"intel_workbench": {"schema": "apex.intel_workbench.v1", **feeds}}, state_dir=tmp_path)
    assert t2["simulated_fixture_count"] == 23 and len(t2["simulated_fixtures"]) == 23 <= 30 and t2["status"] == "CLEAN"


def test_triage_strings_are_redacted_and_masked(tmp_path):
    o = {"health": {"bad": [f"key {FAKE_SK} wallet {ADDR} priv {FAKE_PRIV} at {D.ROOT}/state/secret.json"]},
         "ops_sentinel": _ops([{"check": "funding_cap", "severity": "WARN", "subject": f"MOVE {ADDR}", "message": f"pinned {FAKE_PRIV}"}])}
    t = D.build_alert_triage(o, state_dir=tmp_path)
    blob = json.dumps(t)
    assert FAKE_SK not in blob and ADDR not in blob and FAKE_PRIV not in blob and str(D.ROOT) not in blob
    assert "0x1234" in blob or "…" in blob                                           # masked, not dropped


def test_triage_never_raises_and_fails_visibly(tmp_path, monkeypatch):
    for junk in (None, "x", 7, [], {"flags": "nope", "loops": 5, "health": []}):
        t = D.build_alert_triage(junk, state_dir=tmp_path)
        assert t["schema"] == "apex.alert_triage.v1" and t["status"] in ("CLEAN", "ACTION_NEEDED", "STALE_ONLY")
    monkeypatch.setattr(D, "_build_alert_triage", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    t = D.build_alert_triage({}, state_dir=tmp_path)
    assert t["status"] == "UNKNOWN" and t["error"] == "TRIAGE_FAILED" and t["actionable_live"] == []


def test_triage_reports_how_fresh_the_public_feeds_are(tmp_path):
    t = D.build_alert_triage({}, state_dir=tmp_path)
    assert t["last_public_refresh_age_s"] is None and isinstance(t["auto_refresh_supported"], bool)
    (tmp_path / "ops_sentinel.json").write_text("{}", encoding="utf-8")
    old = time.time() - 1200
    os.utime(tmp_path / "ops_sentinel.json", (old, old))
    (tmp_path / "telemetry_spine.json").write_text("{}", encoding="utf-8")
    age = D.build_alert_triage({}, state_dir=tmp_path)["last_public_refresh_age_s"]
    assert isinstance(age, float) and 0 <= age < 60                                   # the freshest of the two public files
    assert D.build_alert_triage({}, state_dir=tmp_path)["auto_refresh_supported"] is True
    os.environ["APEX_DISABLE_AUTO_PUBLIC_REFRESH"] = "1"
    try:
        assert D.build_alert_triage({}, state_dir=tmp_path)["auto_refresh_supported"] is False
    finally:
        del os.environ["APEX_DISABLE_AUTO_PUBLIC_REFRESH"]


def test_live_feed_files_the_overview_does_not_carry_are_aged_from_disk(tmp_path):
    for name in ("usd_rate_map", "weather_markets", "ground_truth_desk", "venue_measurements"):
        (tmp_path / f"{name}.json").write_text("{}", encoding="utf-8")
        old = time.time() - 4000
        os.utime(tmp_path / f"{name}.json", (old, old))
    (tmp_path / "usd_rate_map.json").write_text(json.dumps({"is_sample": True}), encoding="utf-8")   # a sample is never "stale live"
    old = time.time() - 4000
    os.utime(tmp_path / "usd_rate_map.json", (old, old))
    t = D.build_alert_triage({}, state_dir=tmp_path)
    assert {x["feed"] for x in t["stale_feeds"]} == {"weather_markets", "ground_truth_desk", "venue_measurements"}
    assert t["status"] == "STALE_ONLY"


# ------------------------------------------------------------------------------------------------ 3. the stream
def test_alert_scope_tagging_keeps_every_old_key():
    o = {"health": {"bad": ["x is down"]},
         "flags": [{"runner": "stack_omni/testnet", "flag": "FLATTEN"}, {"runner": "testnet", "flag": "HALT"}, {"runner": "mainnet", "flag": "HALT"},
                   {"runner": "stack_omni", "flag": "HALT"}, {"runner": "fund", "flag": "PAUSED"}],
         "testnet": {"refused": {"why": "margin"}},
         "loops": [{"name": "fast_watch", "label": "Fast watch", "running": False, "note": "gone"}],
         "notices": [{"text": "strategy X admitted"}]}
    out = ST.alerts(o)
    kinds = [(a["kind"], a.get("runner")) for a in out]
    assert kinds == [("health", None), ("limit", "stack_omni/testnet"), ("limit", "testnet"), ("limit", "mainnet"), ("limit", "stack_omni"),
                     ("limit", "fund"), ("limit", None), ("loop", None), ("notice", None)]
    for a in out:                                                                    # additive only
        assert {"id", "kind", "level", "text"} <= set(a) and set(a) - {"id", "kind", "level", "text", "runner", "scope", "stale", "source"} == set()
        assert a["stale"] is False
    scopes = [(a["source"], a["scope"]) for a in out]
    assert scopes == [("health", "system"), ("runner_flag", "testnet"), ("runner_flag", "testnet"), ("runner_flag", "mainnet"), ("runner_flag", "paper"),
                      ("runner_flag", "paper"), ("testnet_refused", "testnet"), ("loop_watch", "system"), ("strategy_notice", "system")]
    assert out[1]["level"] == "bad" and out[1]["text"] == "FLATTEN is in force on stack_omni/testnet"
    assert out[6]["text"] == "The testnet copy is holding after a refusal" and out[6]["level"] == "bad"
    assert out[7]["text"] == "Fast watch has stopped (gone)" and out[8]["level"] == "info"
    # the ids are exactly what they were before Wave 39-A (the page toasts new ids only)
    assert out[1]["id"] == ST._aid("flag", "stack_omni/testnetFLATTEN") and out[0]["id"] == ST._aid("health", "x is down")
    assert ST.alerts({}) == [] and ST.alerts(None) == []


def test_the_scope_rule_is_the_same_in_the_stream_and_the_triage():
    for runner in ("testnet", "stack_omni/testnet", "stack_core/testnet", "mainnet", "mainnet/spot", "stack_omni", "fund", "crypto_book", "", None, "TESTNET"):
        assert ST.alert_scope(runner) == D._flag_scope(runner), runner
    assert ST.alert_scope("stack_max/testnet") == "testnet" and ST.alert_scope("stack_max") == "paper"


def test_the_stream_snapshot_carries_compact_triage_counts_only():
    class WithTriage(Fake):
        def overview(self):
            o = super().overview()
            o["alert_triage"] = {"schema": "apex.alert_triage.v1", "status": "STALE_ONLY", "actionable_live_count": 0, "stale_feed_count": 8,
                                 "simulated_fixture_count": 16, "actionable_live": [{"text": "must not be copied"}], "stale_feeds": [{"feed": "x"}]}
            return o

    s = _poller(WithTriage(), Clock()).round()
    assert s["alert_triage_counts"] == {"status": "STALE_ONLY", "actionable_live_count": 0, "stale_feed_count": 8, "simulated_fixture_count": 16}
    assert "must not be copied" not in json.dumps(s)
    s2 = _poller(Fake(), Clock()).round()                                            # an overview with no triage: honest UNKNOWN, zeros
    assert s2["alert_triage_counts"] == {"status": "UNKNOWN", "actionable_live_count": 0, "stale_feed_count": 0, "simulated_fixture_count": 0}
    assert all("scope" in a and "source" in a and a["stale"] is False for a in s2["alerts"])
    assert ST.triage_counts({"status": "CLEAN", "actionable_live_count": True, "stale_feed_count": -3, "simulated_fixture_count": float("nan")}) == {
        "status": "CLEAN", "actionable_live_count": 0, "stale_feed_count": 0, "simulated_fixture_count": 0}


# ------------------------------------------------------------------------------------------------ 2. the fast public refresh
@pytest.fixture()
def fast_env(tmp_path, monkeypatch, sample_fresh, sample_next, now_ms):
    """A state directory holding the 38 sample files (all fixtures), a backtest file and a live venue file; public reads injected."""
    state = _write(tmp_path / "state", sample_fresh.copy())
    (state / "max_profit_verticals.json").write_text(json.dumps({"schema": "apex.max_profit_verticals.v1", "keep": "me"}) + "\n", encoding="utf-8")
    (state / "venue_measurements.json").write_text(json.dumps({"schema": RLM.VENUE_MEASUREMENTS_LIVE_SCHEMA, "data_origin": "live_public", "now_ms": 1}) + "\n", encoding="utf-8")
    (state / "intel_summary.json").write_text(json.dumps({"schema": "apex.intel_summary.v1", "old": True}) + "\n", encoding="utf-8")
    calls: dict[str, int] = {"public": 0, "recorders": 0}

    def fake_public(snapshots, origins, errors):
        calls["public"] += 1
        for n in ("ops_sentinel", "telemetry_spine", "oev_oracle"):
            snapshots[n] = sample_next[n]
            origins[n] = RLM.ORIGIN_LIVE_PUBLIC

    def fake_recorders(snapshots, origins, errors, *, now_ms, timeout_s, recorder_transport=None):
        calls["recorders"] += 1
        for n in ("usd_rate_map", "weather_markets", "ground_truth_desk"):
            snapshots[n] = sample_next[n]
            origins[n] = RLM.ORIGIN_LIVE_PUBLIC
        return {"r1_usd_rate_map": "live_public", "i2_weather_markets": "live_public", "g2_ground_truth": "live_public"}

    monkeypatch.setattr(RLM, "_refresh_public_institutional_feeds", fake_public)
    monkeypatch.setattr(RLM, "_refresh_live_master_recorders", fake_recorders)
    return state, calls


RUN_REPORT = "fast_public_refresh_status.json"


def _snapshot_bytes(state: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in state.glob("*.json")}


def test_fast_refresh_updates_the_public_feeds_and_preserves_everything_else(fast_env, now_ms):
    state, calls = fast_env
    before = _snapshot_bytes(state)
    rep = RLM.run_fast_public_refresh(state_dir=state, now_ms=now_ms, venue_transport=RLM._build_offline_venue_transport(now_ms))
    after = _snapshot_bytes(state)
    assert calls == {"public": 1, "recorders": 1}
    assert rep["schema"] == "apex.fast_public_refresh_report.v1" and rep["mode"] == "fast_public_only"
    assert rep["paper_shadow_only"] is True and rep["live_order_capable"] is False
    assert rep["feeds_refreshed"] == list(RLM.FAST_PUBLIC_FEEDS) and rep["isolated_errors"] == {}
    assert rep["input_mode"] == "live-public" and rep["provenance_updated"] is True and rep["baselines_created"] == []
    assert rep["now_ms"] >= now_ms
    changed = {k for k in after if before.get(k) != after[k]}
    # Wave 57 A3: every run also persists its own report (fast_public_refresh_status.json), never a feed
    expected = {f"{n}.json" for n in PUBLIC_FEEDS} | {"venue_measurements.json", "master_couplings.json", "intel_summary.json", B.PROVENANCE_FILE,
                                                       RUN_REPORT}
    assert changed == expected, sorted(changed ^ expected)
    assert set(after) - set(before) == {"master_couplings.json", RUN_REPORT}
    status = json.loads(after[RUN_REPORT])
    assert status["ok"] is True and status["status"] == "OK" and status["feeds_refreshed"] == rep["feeds_refreshed"]
    # everything else is byte-identical: the backtest file, and every offline fixture the sidecar vouches for
    assert after["max_profit_verticals.json"] == before["max_profit_verticals.json"]
    for name, filename in B.SNAPSHOT_FILES.items():
        if name not in PUBLIC_FEEDS:
            assert after[filename] == before[filename], name
    assert rep["preserved_feed_count"] == len(B.SNAPSHOT_FILES) - len(PUBLIC_FEEDS)

    # the roll-up is a real, self-verified summary built in live-public mode: fixtures are SIMULATED, never scored
    summary = json.loads(after["intel_summary.json"])
    assert verify_intel_summary(summary) and summary["input_mode"] == "live-public" and summary["now_ms"] == rep["now_ms"]
    assert summary["snapshot_sha256"][:12] == rep["intel_summary_sha12"]
    assert "counterparty_credit" in summary["live_provenance"]["simulated_fixture_feeds"]
    assert "oev_oracle" not in summary["live_provenance"]["simulated_fixture_feeds"]
    couplings = json.loads(after["master_couplings.json"])
    assert couplings["schema"] == RLM.MASTER_COUPLINGS_LIVE_SCHEMA and couplings["decision_ts_ms"] == rep["now_ms"]
    venues = json.loads(after["venue_measurements.json"])
    assert venues["schema"] == RLM.VENUE_MEASUREMENTS_LIVE_SCHEMA and venues["now_ms"] == rep["now_ms"]


def test_fast_refresh_merges_the_provenance_sidecar_atomically(fast_env, now_ms):
    state, _ = fast_env
    before = _sidecar(state)["feeds"]
    RLM.run_fast_public_refresh(state_dir=state, now_ms=now_ms, venue_transport=RLM._build_offline_venue_transport(now_ms))
    side = _sidecar(state)
    assert side["schema"] == B.PROVENANCE_SCHEMA and side["live_order_capable"] is False and side["paper_shadow_only"] is True
    body = {k: v for k, v in side.items() if k != "snapshot_sha256"}
    assert side["snapshot_sha256"] == hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()      # self-verifying
    for name in PUBLIC_FEEDS:
        row = side["feeds"][name]
        assert row["origin"] == "saved_producer" and row["file"] == B.SNAPSHOT_FILES[name]
        text = (state / B.SNAPSHOT_FILES[name]).read_text(encoding="utf-8")
        assert row["wire_sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()
    for name, row in before.items():
        if name not in PUBLIC_FEEDS:
            assert side["feeds"][name] == row, name                                  # every other fixture mark survives untouched
    # the strict loader the aggregator uses still trusts it, and so does the app
    fixtures = B._load_provenance(state)
    assert "counterparty_credit" in fixtures and "ops_sentinel" not in fixtures
    assert D._load_snapshot_provenance(state)["ops_sentinel"] == "live_public"
    assert D._load_snapshot_provenance(state)["counterparty_credit"] == "offline_sample"
    assert not list(state.glob(".*.tmp"))                                            # no temp file left behind


def test_after_a_fast_refresh_the_app_shows_live_feeds_fresh_and_fixtures_quarantined(fast_env, now_ms):
    state, _ = fast_env
    RLM.run_fast_public_refresh(state_dir=state, now_ms=now_ms, venue_transport=RLM._build_offline_venue_transport(now_ms))
    intel = D.institutional_intel_snapshots(state)
    assert intel["oev"]["data_origin"] == "live_public" and intel["oev"]["is_stale"] is False
    assert intel["intel_summary"]["data_origin"] in ("live_public", "unknown") and intel["intel_summary"]["is_stale"] is False
    assert intel["stale_feed_count"] == 0 and intel["simulated_fixture_count"] == 22
    tri = intel["alert_triage"]
    assert tri["stale_feeds"] == [] and tri["last_public_refresh_age_s"] is not None and tri["last_public_refresh_age_s"] < 60
    assert {x["feed"] for x in tri["simulated_fixtures"]}.isdisjoint({"oev"})


def test_a_missing_snapshot_gets_an_offline_baseline_marked_as_a_fixture(fast_env, now_ms):
    state, _ = fast_env
    (state / "sor_plan.json").unlink()
    rep = RLM.run_fast_public_refresh(state_dir=state, now_ms=now_ms, venue_transport=RLM._build_offline_venue_transport(now_ms))
    assert rep["baselines_created"] == ["sor_plan"] and (state / "sor_plan.json").is_file()
    assert _sidecar(state)["feeds"]["sor_plan"]["origin"] == "offline_fixture"
    assert D._load_snapshot_provenance(state)["sor_plan"] == "offline_sample"
    assert D.institutional_intel_snapshots(state)["sor"]["is_simulated"] is True


def test_a_corrupt_snapshot_is_left_alone_not_overwritten(fast_env, now_ms):
    state, _ = fast_env
    (state / "tca_report.json").write_text("{torn", encoding="utf-8")
    rep = RLM.run_fast_public_refresh(state_dir=state, now_ms=now_ms, venue_transport=RLM._build_offline_venue_transport(now_ms))
    assert (state / "tca_report.json").read_text(encoding="utf-8") == "{torn"
    assert "tca_report" not in rep["baselines_created"]


def test_when_no_public_feed_answers_nothing_is_restamped(fast_env, monkeypatch, now_ms):
    state, _ = fast_env
    monkeypatch.setattr(RLM, "_refresh_public_institutional_feeds", lambda s, o, e: e.update(ops_sentinel="TimeoutError", telemetry_spine="TimeoutError", oev_oracle="TimeoutError"))
    monkeypatch.setattr(RLM, "_refresh_live_master_recorders", lambda s, o, e, **k: e.update(r1_usd_rate_map="TimeoutError") or {
        "r1_usd_rate_map": "offline_sample", "i2_weather_markets": "offline_sample", "g2_ground_truth": "offline_sample"})

    def down(url, body):
        raise TimeoutError(f"simulated outage {url}")

    before = _snapshot_bytes(state)
    rep = RLM.run_fast_public_refresh(state_dir=state, now_ms=now_ms, venue_transport=down)
    after = _snapshot_bytes(state)
    assert rep["feeds_refreshed"] == [] and rep["input_mode"] is None and rep["intel_summary_sha12"] is None
    assert {"ops_sentinel", "telemetry_spine", "oev_oracle", "r1_usd_rate_map"} <= set(rep["isolated_errors"])
    # Wave 57 A3: the run persists its own outage report (a run record, not a feed); every feed file stays byte-identical
    assert RUN_REPORT not in before
    status = json.loads(after.pop(RUN_REPORT))
    assert status["ok"] is False and status["status"] == "TOTAL_OUTAGE" and status["refreshed_count"] == 0
    assert after == before, "an outage must not re-stamp stale data as fresh, nor replace a live venue file with a sample"


def test_fast_refresh_validates_the_clock_and_the_cli_flags(tmp_path, monkeypatch, capsys):
    for bad in (-1, True, 1.5, "1", RLM.MAX_NOW_MS + 1):
        with pytest.raises(ValueError):
            RLM.run_fast_public_refresh(state_dir=tmp_path, now_ms=bad)
    with pytest.raises(SystemExit) as ex:
        RLM.main(["--fast-public-only", "--offline-only", "--state-dir", str(tmp_path)])
    assert ex.value.code == 2

    seen: dict[str, Any] = {}

    def fake_fast(**kw):
        seen.update(kw)
        return {"schema": RLM.FAST_PUBLIC_REFRESH_REPORT_SCHEMA, "feeds_refreshed": ["ops_sentinel"], "isolated_errors": {}, "intel_summary_sha12": "abc123def456"}

    monkeypatch.setattr(RLM, "run_fast_public_refresh", fake_fast)
    monkeypatch.setattr(RLM, "run_live_master_refresh", lambda **k: pytest.fail("the full 26-stage refresh must not run"))
    assert RLM.main(["--fast-public-only", "--state-dir", str(tmp_path), "--timeout-s", "3", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["feeds_refreshed"] == ["ops_sentinel"]
    assert seen["state_dir"] == tmp_path and seen["timeout_s"] == 3.0 and seen["now_ms"] is None
    assert RLM.main(["--fast-public-only", "--state-dir", str(tmp_path)]) == 0
    assert "Fast Public Refresh" in capsys.readouterr().out


def test_the_fast_path_runs_no_slow_stage_and_places_no_order():
    src = Path(RLM.__file__).read_text(encoding="utf-8")
    start = src.index("def run_fast_public_refresh(")
    body = src[start:src.index("def main(argv", start)]
    for slow in ("build_total_estate", "build_max_profit", "build_retired_resurrection", "build_strategy_performance", "subprocess", "build_pre_account",
                 "build_solana_speed_stack_live", "build_tuesday_golive", "build_master_fund_ab", "build_fleet_live_audit", "apex.live"):
        assert slow not in body, slow
    assert RLM.PAPER_SHADOW_ONLY is True and RLM.LIVE_ORDER_CAPABLE is False


# ------------------------------------------------------------------------------------------------ 2b. the throttled auto-refresher
def _production_process(monkeypatch, state: Path) -> Path:
    """Look like the production app: no pytest marker (pytest sets it again for every phase, so call this inside the test), no opt-out,
    `state` as the state directory, a clean throttle."""
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("APEX_DISABLE_AUTO_PUBLIC_REFRESH", raising=False)
    monkeypatch.setattr(D, "STATE", state)
    monkeypatch.setattr(D, "_PUBLIC_REFRESH_STATE", {"last_attempt": None, "thread": None, "last_error": None, "last_finished": None})
    return state


def test_auto_refresh_never_fires_under_pytest_or_for_a_custom_state_dir(monkeypatch, tmp_path):
    started: list[int] = []
    monkeypatch.setattr(D, "_public_refresh_worker", lambda: started.append(1))
    monkeypatch.setattr(D, "STATE", tmp_path)
    assert "PYTEST_CURRENT_TEST" in os.environ
    assert D._maybe_trigger_public_refresh(None) is False                            # pytest is running
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    assert D._maybe_trigger_public_refresh(tmp_path) is False                        # a custom state directory
    assert D._maybe_trigger_public_refresh(Path("state")) is False
    monkeypatch.setenv("APEX_DISABLE_AUTO_PUBLIC_REFRESH", "1")
    assert D._maybe_trigger_public_refresh(None) is False                            # the owner's opt-out
    assert started == [] and D._PUBLIC_REFRESH_STATE["thread"] is None


def test_ops_telemetry_asks_once_for_the_production_state_and_survives_a_failure(root, monkeypatch):
    asked: list[Any] = []
    monkeypatch.setattr(D, "_maybe_trigger_public_refresh", lambda sd=None: asked.append(sd) or False)
    out = D.ops_telemetry()
    assert asked == [None] and set(out) >= {"ops_sentinel", "telemetry_spine", "intel_workbench", "margin_defense", "data_lake"}
    assert out["intel_workbench"]["alert_triage"]["schema"] == "apex.alert_triage.v1"
    monkeypatch.setattr(D, "_maybe_trigger_public_refresh", lambda sd=None: (_ for _ in ()).throw(RuntimeError("boom")))
    assert D.ops_telemetry()["intel_workbench"]["schema"] == "apex.intel_workbench.v1"
    assert threading.active_count() < 50 and not any(t.name == "apex-public-refresh" for t in threading.enumerate())


@pytest.mark.parametrize("due", ["telemetry_spine", "weather_markets"])
def test_auto_refresh_needs_a_missing_or_old_public_feed(monkeypatch, tmp_path, sample_fresh, now_ms, due):
    state = _production_process(monkeypatch, tmp_path)
    monkeypatch.setattr(D, "now_utc", lambda: now_ms / 1000)
    started: list[set[str]] = []
    monkeypatch.setattr(D, "_public_refresh_worker", lambda: started.append(D._PUBLIC_REFRESH_STATE["selected"]))
    fresh = {name: sample_fresh[name] for name in PUBLIC_FEEDS}
    fresh["venue_measurements"] = RLM.build_venue_measurements_live(
        state_dir=state, now_ms=now_ms, offline_only=False, venue_transport=RLM._build_offline_venue_transport(now_ms),
    )
    fresh["intel_summary"] = _with_digest({"schema": "apex.intel_summary.v1", "now_ms": now_ms, "input_mode": "live-public"})
    for name, doc in fresh.items():
        (state / f"{name}.json").write_text(canonical_json(doc), encoding="utf-8")
    assert D._maybe_trigger_public_refresh(None) is False and started == []

    if due == "telemetry_spine":
        old_ms = now_ms - int((D.PUBLIC_REFRESH_STALE_S + 60) * 1000)
        aged = {k: v for k, v in fresh[due].items() if k != "snapshot_sha256"}
        aged["generated_ms"] = old_ms
        (state / f"{due}.json").write_text(canonical_json(_with_digest(aged)), encoding="utf-8")
    else:
        (state / f"{due}.json").unlink()
    assert D._maybe_trigger_public_refresh(None) is True
    D._PUBLIC_REFRESH_STATE["thread"].join(5)
    assert started == [{due}]


def test_auto_refresh_starts_one_daemon_thread_and_throttles_to_one_per_five_minutes(monkeypatch, tmp_path):
    _production_process(monkeypatch, tmp_path)
    started: list[int] = []
    release = threading.Event()
    entered = threading.Event()

    def worker():
        started.append(1)
        entered.set()
        release.wait(10)

    monkeypatch.setattr(D, "_public_refresh_worker", worker)
    try:
        assert D._maybe_trigger_public_refresh(None) is True
        assert entered.wait(5)
        th = D._PUBLIC_REFRESH_STATE["thread"]
        assert th.daemon is True and th.name == "apex-public-refresh" and th.is_alive()
        assert D._PUBLIC_REFRESH_STATE["selected"] == {*PUBLIC_FEEDS, "venue_measurements", "intel_summary"}
        for _ in range(5):
            assert D._maybe_trigger_public_refresh(None) is False
        assert [t.name for t in threading.enumerate()].count("apex-public-refresh") == 1
        release.set()
        th.join(5)
        assert not th.is_alive()
        assert D._maybe_trigger_public_refresh(None) is False                        # inside the 300 s gap
        D._PUBLIC_REFRESH_STATE["last_attempt"] -= D.PUBLIC_REFRESH_MIN_GAP_S + 1
        release.clear()
        entered.clear()
        assert D._maybe_trigger_public_refresh(None) is True
        assert entered.wait(5) and started == [1, 1]
    finally:
        release.set()
        thread = D._PUBLIC_REFRESH_STATE["thread"]
        if thread is not None:
            thread.join(5)


def test_auto_refresh_without_a_state_directory_does_nothing(monkeypatch, tmp_path):
    _production_process(monkeypatch, tmp_path / "does-not-exist")
    assert D._maybe_trigger_public_refresh(None) is False


def test_the_refresh_thread_calls_the_fast_path_and_swallows_every_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(D, "STATE", tmp_path)
    monkeypatch.setattr(D, "ROOT", tmp_path)
    monkeypatch.setattr(D, "_PUBLIC_REFRESH_STATE", {"last_attempt": None, "thread": None, "last_error": None, "last_finished": None})
    seen: dict[str, Any] = {}

    def ok(**kw):
        seen.update(kw)
        return {}

    monkeypatch.setattr(RLM, "run_fast_public_refresh", ok)
    D._public_refresh_worker()
    assert seen == {"state_dir": tmp_path, "repo_root": tmp_path} and D._PUBLIC_REFRESH_STATE["last_error"] is None

    def down(**kw):
        raise OSError("the network is down")

    monkeypatch.setattr(RLM, "run_fast_public_refresh", down)
    assert D._public_refresh_worker() is None                                        # nothing escapes into the web server
    assert D._PUBLIC_REFRESH_STATE["last_error"] == "OSError" and D._PUBLIC_REFRESH_STATE["last_finished"] is not None


# ------------------------------------------------------------------------------------------------ integration: the HTTP overview
def test_the_overview_separates_live_alerts_from_stale_feeds_and_fixtures(server, root, phones, sample_fresh):
    _, _, vtok = phones
    state = root / "state"
    snaps = sample_fresh.copy()
    B.write_snapshots_atomic(state, snaps)                                           # 23 verticals, all offline fixtures with CRIT/WARN content
    (state / "ops_sentinel.json").write_text(json.dumps({
        "schema": "apex.ops_sentinel.v1", "checked_at_ms": int(time.time() * 1000), "status": "WARN", "alert_count": 1,
        "alerts": [{"check": "funding_cap", "severity": "WARN", "subject": f"MOVE {ADDR}", "message": f"pinned {FAKE_PRIV} at {root / 'state'}"}],
        "errors": []}), encoding="utf-8")                                            # rewritten by a "producer" after the sidecar: a real live alert
    for tok in (TOKEN, vtok):
        code, body, _ = _req(server, "/api/overview", headers={"X-APEX-Token": tok})
        assert code == 200
        txt = body.decode("utf-8")
        ov = json.loads(txt)
        assert ov["intel_workbench"]["crit_count"] > 0 and ov["intel_workbench"]["live_crit_count"] == 0     # the raw count is the old one
        assert ov["intel_workbench"]["simulated_fixture_count"] == 23
        tri = ov["alert_triage"]
        assert tri["schema"] == "apex.alert_triage.v1" and tri["status"] == "ACTION_NEEDED"
        real = [x for x in tri["actionable_live"] if x["source"] == "ops_sentinel"]
        assert len(real) == 1 and real[0]["scope"] == "market" and real[0]["severity"] == "WARN"
        assert not [x for x in tri["actionable_live"] if x["source"] == "screener"], "no simulated stress row is a live alert"
        assert tri["simulated_fixture_count"] > 0 and tri["simulated_fixtures"] and tri["stale_feeds"] == []
        assert ov["intel_workbench"]["alert_triage"]["schema"] == "apex.alert_triage.v1"
        assert ADDR not in txt and FAKE_PRIV not in txt                                  # zero secrets, owner and viewer alike
        if tok == vtok:                     # viewer isolation: machine.root (the PC's folder) is owner-only, dropped for viewers by server.py.
            # Checked raw and JSON-escaped: on Windows the body carries the path with doubled backslashes, so a raw-only check passed there
            # whatever the response held, while on Linux the owner's own machine.root failed it (the 2026-12-05 nightly).
            assert str(root) not in txt and json.dumps(str(root))[1:-1] not in txt
