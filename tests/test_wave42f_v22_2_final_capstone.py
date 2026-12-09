"""Wave 42-F (Pure Lane A): the v22.2.0 / ``apex-shell-v22-2`` final end-to-end capstone for Wave 42.

Wave 46-C (v22.3.0 / apex-shell-v22-3) moved the shared pins forward: the lockstep version, the refresh total (51 stages: + the 8
Wave 43-46 snapshots, Stages 44-51), the auditor's capstone wave and a sixth (Wave 43-46) Floor drawer. Everything this suite proves
about Wave 42 is unchanged.

Proves, offline (no network, no key, no order):
  1. lockstep version     ``version.py``, ``sw.js``, every versioned V2 module, the refresh banner, the auditor and the data roll-up;
  2. G2 admission fix     ``_public_overlay_valid("ground_truth_desk", ...)`` admits the live mapping-shaped
                          ``g2_onchain_thermal.protocol_reality.signals`` (212 protocols) and still fails closed on empty or corrupt input;
  3. 43-stage refresh     ``--offline-only`` runs 43/43 with zero isolated errors and zero network calls (Stages 40-43 write honest
                          SKIPPED_OFFLINE_ONLY rows and keep any earlier sealed file); with an injected public transport the 4 Wave 42-B
                          recorders seal, verify and append their tapes; a failing feed degrades honestly or keeps the last valid snapshot;
                          the disarmed sol_jito_bot telemetry graduates an empty paper book; ``--fast-public-only`` never runs them;
  4. honest audit         the 16-pillar audit (Stage 21, after 40-43) credits the 4 recorder snapshots only while their seal verifies and
                          the tapes by existence only;
  5. licensed seat        ``remote.add_viewer("Commercial Seat", role="licensed")`` issues a viewers.json record that server.py's Wave
                          42-A RBAC enforces end to end (403 on owner and LP routes, a scrubbed public payload on allowed routes, the
                          TerminalEditionClient rate map), while the default team link is byte-for-byte the old record;
  6. data layer           ``overview()["frontier_engines_v22_1"]["live_public_recorders"]`` is verified (same verdicts as
                          ``verify_frontier_recorder_snapshot``), viewer-safe, (mtime_ns, size)-cached with zero warm file opens and
                          fail-closed (``tampered`` / ``not_built``), with zero new alert-triage noise;
  7. UI                   Node VM (the fifth Floor drawer, escaped, edition gated) and headless Chromium behind the production CSP at
                          1440x900 and 390x844: APEX PRIME draws v22.2.0 and the recorder drawer, APEX INTAFACED the MM desk, APEX
                          TERMINAL sends ``X-APEX-Edition: terminal`` on every API GET and ``?edition=terminal`` on the stream, receives
                          the server-scrubbed projection (the stub applies server.py's own ``for_licensed``), never asks for a route
                          outside the licence, and draws no internal engine, state path or tail-hedge plan; zero overflow and zero
                          console errors everywhere.
"""
from __future__ import annotations

import ast
import builtins
import copy
import hashlib
import http.server
import importlib
import inspect
import io
import json
import mimetypes
import re
import shutil
import socketserver
import statistics
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from apex import estate_verticals_gap_auditor as EVGA
from apex import live_public_recorders_frontier as F
from apex import live_recorders_suite as suite
from apex import paper_book_health_auditor as PBHA
from apex import security_audit as SA
from apex.app import client_sdk as SDK
from apex.app import data as D
from apex.app import server as S
from apex.app import version as V
from scripts import check_lane_guard as LG
from scripts import refresh_all_intel as B
from scripts import refresh_live_master_app as RLM
from tests import test_wave42b_frontier_live_public_recorders as W42B
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401  (fixtures)
from tests.test_wave40e_frontend_firewall_and_perf import (
    _PRELUDE,
    CSP,
    INDEX,
    TERMINAL_FORBIDDEN_API,
    TOAST_RECORDER,
    _candles,
    _frame,
    _go,
    _no_overflow,
    _overview,
)
from tests.test_wave42a_server_licensed_rbac_and_prewarm import (
    ADDR,
    PROPRIETARY,
    PUBLIC_RATE_MAP,
    RATE_POLICY,
    RESTRICTED,
    _owner_apex2,
    _owner_overview,
    _rate_map_with_policy,
)

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "apex" / "app" / "static"
V2 = STATIC / "v2"
NODE = shutil.which("node")
NOW_MS = 1_796_100_000_000
REC_NOW = W42B.NOW                                    # the Wave 42-B fixture clock (public responses are stamped against it)
RECORDER_KEYS = ("deribit_options_live", "defi_yields_pendle_live", "prediction_weather_calibration", "stable_depeg_kimchi_live")
RECORDER_TAPES = ("deribit_options_surface.jsonl", "defi_yields_pendle.jsonl", "prediction_weather_resolutions.jsonl",
                  "stable_depeg_kimchi_episodes.jsonl")
RECORDER_PILLARS = {"deribit_options_live": "P04", "defi_yields_pendle_live": "P10", "prediction_weather_calibration": "P11",
                    "stable_depeg_kimchi_live": "P15"}
# What the licensed APEX TERMINAL edition must never draw (Wave 40-E / 41-F IP firewall, extended with the Wave 42-B recorders).
TERMINAL_LEAKS = ("Frontier Command Floor", "data-fos-frontier-floor", "Cross-Desk", "cross_desk", "Fusion Queue", "Detective File",
                  "intafaced_mm_desk", "MM Desk Telemetry", "data-fos-mm-live", "tail_hedge_plan", "Tail-Hedge", "crash-ladder",
                  "Live Public Frontier Recorders", "floor-recorders", "deribit_options_live", "Shizu", "state/", ".json",
                  "765,432", "55,555", "44,444")

CHANGED_FILES = (
    "apex/app/data.py", "apex/app/remote.py", "apex/app/version.py", "apex/app/static/sw.js",
    "apex/app/static/v2/alert_triage.js", "apex/app/static/v2/app.js", "apex/app/static/v2/edition_studio.js",
    "apex/app/static/v2/frontier_os.css", "apex/app/static/v2/frontier_viz.js", "apex/app/static/v2/intel_workbench.js",
    "apex/app/static/v2/live.js", "apex/estate_verticals_gap_auditor.py", "scripts/refresh_live_master_app.py",
    "docs/AGENT_HANDOFF.md", "docs/archive/AGENT_HANDOFF_WAVES40_41_2026-12-01.md",
    "tests/test_wave42f_v22_2_final_capstone.py", "tests/test_wave41f_v22_1_end_to_end_capstone.py",
    "tests/test_wave40k_backend_api_speed_and_parity.py", "tests/test_wave35a_estate_verticals_gap_auditor.py",
    "tests/test_app_sentinel_hud.py", "tests/test_frontier_v19_live.py", "tests/test_frontier_v20_unified_launch.py",
    "tests/test_v21_10_solana_speed_stack_terminal.py", "tests/test_v21_8_zero_cap_warroom.py", "tests/test_v21_9_master_strategy_terminal.py",
    "tests/test_wave20_uncapped_and_v18_ui.py", "tests/test_wave27_live_master_app_wiring.py",
    "tests/test_wave30d_v21_12_neural_mesh_terminal.py", "tests/test_wave33a_v21_13_home_dashboard.py",
    "tests/test_wave33e_v21_14_executive_clarity_and_organizer.py", "tests/test_wave35d_v21_15_max_profit_golive_dashboard.py",
    "tests/test_wave38c_v21_16_pre_account_14venues_dashboard.py", "tests/test_wave39b_frontier_editions_and_design.py",
    "tests/test_wave39c_v22_frontier_os_e2e.py", "tests/test_wave39e_executive_lens_and_stale_cleanup.py",
    "tests/test_wave40e_frontend_firewall_and_perf.py",
)


def _has_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, dict):
        return any(_has_float(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_float(v) for v in obj)
    return False


def _reseal(doc: dict) -> dict:
    """A hand edit that recomputes the recorder's own seal (canonical SHA-256 over every other field)."""
    body = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
    return {**body, "snapshot_sha256": suite.sha256_canonical(body)}


def _node(body: str, tmp_path: Path) -> Any:
    if NODE is None:
        pytest.skip("node is not installed")
    script = tmp_path / "w42f_vm.js"
    script.write_text((_PRELUDE % json.dumps(str(V2))) + body + "\nprocess.stdout.write(JSON.stringify(out));\n", encoding="utf-8")
    r = subprocess.run([NODE, str(script)], capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert r.returncode == 0, r.stderr[-4000:]
    return json.loads(r.stdout)


# ------------------------------------------------------------------------------------------ fixtures
@pytest.fixture(scope="module")
def capstone(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """All 51 stages once (Wave 46-C), offline, into an isolated state directory; every public transport is a tripwire."""
    state = tmp_path_factory.mktemp("w42f_state")
    calls: list[str] = []

    def tripwire(*args: Any, **kwargs: Any) -> Any:
        calls.append(str(args[:1]))
        raise AssertionError("an offline refresh used a public transport")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(F, "default_frontier_public_transport", tripwire)
        mp.setattr(RLM.recorders, "default_public_transport", tripwire)
        report = RLM.run_live_master_refresh(state_dir=state, repo_root=ROOT, offline_only=True, now_ms=NOW_MS, run_solana_bench=False,
                                             skip_subprocesses=True)
    return {"state": state, "report": report, "transport_calls": calls}


@pytest.fixture(scope="module")
def recorded(capstone, tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """The offline state, then Stages 40-43 in live mode through the Wave 42-B fixture transport (no socket), tapes under data/."""
    base = tmp_path_factory.mktemp("w42f_rec")
    state = base / "state"
    shutil.copytree(capstone["state"], state)
    (base / "data").mkdir()
    W42B._save_weather(base)                                  # a live-origin I2 snapshot for the calibration journal
    rows, provs, errs = {}, {}, {}
    for _stage, name, *_rest in RLM.FRONTIER_RECORDER_STAGES:
        rows[name], provs[name], errs[name] = RLM.run_frontier_public_recorder_stage(
            name, state_dir=state, data_dir=base / "data", now_ms=REC_NOW, timeout_s=8.0, transport=W42B._fixture(), offline=False)
    return {"base": base, "state": state, "data": base / "data", "rows": rows, "provs": provs, "errors": errs,
            "summary": D.frontier_wave40_41_engines_summary(state)}


# ------------------------------------------------------------------------------------------ 1. lockstep version
def test_lockstep_v22_2_0_across_version_shell_modules_banner_auditor_and_data():
    # Wave 47's max-profit turn-on order owns the current lockstep bump (v26.10.2 / apex-shell-v26-10-2); the Wave 42-F refresh banner line is kept.
    assert V.VERSION == "26.10.2" and V.SHELL == "apex-shell-v26-10-2"
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert 'const SHELL = "apex-shell-v26-10-2";' in sw and "apex-shell-v22-1" not in sw and "apex-shell-v22-2" not in sw
    for name in ("intel_workbench.js", "edition_studio.js", "alert_triage.js"):
        assert 'const VERSION = "26.10.2";' in (V2 / name).read_text(encoding="utf-8"), name
    assert 'version: "26.10.2",' in (V2 / "frontier_viz.js").read_text(encoding="utf-8")
    assert "v26.10.2" in (V2 / "frontier_os.css").read_text(encoding="utf-8").splitlines()[0]
    src = Path(RLM.__file__).read_text(encoding="utf-8")
    assert RLM.CONTROL_CENTER_VERSION == "26.10.2" and "v22.2.0" in src and "(51 stages)" in src
    assert EVGA.TARGET_CONTROL_CENTER_VERSION == "26.10.2" and EVGA.CAPSTONE_WAVE == "46-C"
    assert D.FRONTIER_ENGINES_V22_1_VERSION == "26.10.2" and D.FRONTIER_ENGINES_V22_1_SCHEMA == "apex.frontier_engines_v22_1.v1"
    for path in (ROOT / "apex" / "app" / "version.py", STATIC / "sw.js"):
        text = path.read_text(encoding="utf-8")
        assert "22.1.0" not in text and "apex-shell-v22-1" not in text, path.name
    for path in sorted(V2.glob("*.js")):
        assert not re.search(r'(?:const VERSION = |version: )"22\.1\.0"', path.read_text(encoding="utf-8")), path.name


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("path", [STATIC / "sw.js"] + sorted(V2.glob("*.js")), ids=lambda p: p.name)
def test_node_check_every_shipped_script(path: Path):
    r = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr


# ------------------------------------------------------------------------------------------ 2. the G2 admission fix
def _g2_mapping_doc(n: int = 212) -> dict:
    doc = copy.deepcopy(B.offline_snapshots(NOW_MS)["ground_truth_desk"])
    for stream in doc["g2_onchain_thermal"].values():
        if "events" in stream:
            stream["events"] = []
        if "signals" in stream:
            stream["signals"] = {}
    doc["g2_onchain_thermal"]["protocol_reality"]["signals"] = {
        f"TOK{i:03d}": {"token": f"TOK{i:03d}", "protocol": f"Protocol {i}", "signal": "NEUTRAL", "direction": "FLAT", "triggered": False,
                        "feeds_module": "M5_SHORT_THE_ROT", "event_ts_ms": NOW_MS - 60_000}
        for i in range(n)}
    body = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
    doc["snapshot_sha256"] = hashlib.sha256(RLM.canonical_json(body).encode("utf-8")).hexdigest()
    return doc


def test_g2_mapping_shaped_signals_are_admitted_and_empty_or_corrupt_input_still_fails_closed():
    doc = _g2_mapping_doc()
    assert len(doc["g2_onchain_thermal"]["protocol_reality"]["signals"]) == 212
    assert RLM._has_rows(doc["g2_onchain_thermal"]["protocol_reality"]["signals"]) is False      # the Wave 32-C check that rejected it
    assert RLM._public_overlay_valid("ground_truth_desk", doc) is True
    for bad in ({}, [], {"A": {}}, {"A": None, "B": "x"}, [{}], "signals", None, 7, {"A": []}):
        assert RLM._has_rows_or_mapping(bad) is False, bad
        broken = copy.deepcopy(doc)
        broken["g2_onchain_thermal"]["protocol_reality"]["signals"] = bad
        body = {k: v for k, v in broken.items() if k != "snapshot_sha256"}
        broken["snapshot_sha256"] = hashlib.sha256(RLM.canonical_json(body).encode("utf-8")).hexdigest()
        assert RLM._public_overlay_valid("ground_truth_desk", broken) is False, bad
    assert RLM._has_rows_or_mapping([{"a": 1}]) and RLM._has_rows_or_mapping({"A": {"a": 1}, "B": {}})
    for corrupt in (None, [], "x", {**doc, "schema": "apex.foreign.v1"}, {**doc, "decision_ts_ms": "now"},
                    {k: v for k, v in doc.items() if k != "g2_onchain_thermal"}):
        assert RLM._public_overlay_valid("ground_truth_desk", corrupt) is False


def test_g2_mapping_snapshot_reaches_the_live_overlay_through_the_recorder_path(monkeypatch):
    doc = _g2_mapping_doc()
    invalid = {"valid": False, "snapshot": None, "errors": [{"source": "x", "code": "TIMEOUT"}]}
    monkeypatch.setattr(RLM.recorders, "record_usd_rate_map", lambda **k: invalid)
    monkeypatch.setattr(RLM.recorders, "record_weather_markets", lambda **k: invalid)
    monkeypatch.setattr(RLM.recorders, "record_ground_truth_and_flows",
                        lambda **k: {"valid": True, "snapshot": {"ground_truth_snapshot": doc}, "errors": []})
    snapshots, origins, errors = {}, {}, {}
    rec = RLM._refresh_live_master_recorders(snapshots, origins, errors, now_ms=NOW_MS, timeout_s=8.0,
                                             recorder_transport=lambda *a, **k: None)
    assert snapshots["ground_truth_desk"] is doc and origins["ground_truth_desk"] == "live_public"
    assert rec["g2_ground_truth"] == "live_public" and "ground_truth_desk" not in errors
    assert errors["usd_rate_map"].startswith("EMPTY_OR_INVALID_PUBLIC_RESPONSE")


# ------------------------------------------------------------------------------------------ 3. the 43-stage refresh (51 since Wave 46-C)
def test_stage_table_adds_40_to_43_lazily_before_the_gap_audit():
    assert RLM.CORE_STAGES_TOTAL == 26 and len(RLM.FRONTIER_ENGINE_STAGES) == 13 and RLM.STAGES_TOTAL == 51      # + 44-51 (46-C)
    assert [r[0] for r in RLM.FRONTIER_RECORDER_STAGES] == [40, 41, 42, 43]
    assert tuple(r[1] for r in RLM.FRONTIER_RECORDER_STAGES) == RECORDER_KEYS
    assert tuple(r[3] for r in RLM.FRONTIER_RECORDER_STAGES) == RECORDER_TAPES
    for _stage, _name, fn, *_rest in RLM.FRONTIER_RECORDER_STAGES:
        assert callable(getattr(F, fn))
    tree = ast.parse(Path(RLM.__file__).read_text(encoding="utf-8"))
    top: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top.update({node.module} | {f"{node.module}.{a.name}" for a in node.names})
    assert RLM.FRONTIER_RECORDER_MODULE not in top and "apex.live_public_recorders_frontier" not in top    # imported lazily
    fast = inspect.getsource(RLM.run_fast_public_refresh) + inspect.getsource(RLM._publish_fast_refresh)
    assert "FRONTIER_RECORDER" not in fast and "run_frontier_public_recorder_stage" not in fast
    main = inspect.getsource(RLM.run_live_master_refresh)
    bridge_at = main.index("for stage_no, name, _module")
    rec_at = main.index("run_frontier_public_recorder_stage(")
    audit_at = main.index("gap_audit_doc = build_estate_verticals_gap_audit_live(")
    sol_at, health_at = main.index("emit_sol_jito_shadow_telemetry("), main.index("paper_health_doc = build_paper_book_health_audit_live(")
    assert bridge_at < rec_at < audit_at and sol_at < health_at


def test_offline_refresh_runs_43_of_43_with_zero_errors_and_zero_network(capstone):
    state, rep = capstone["state"], capstone["report"]
    assert capstone["transport_calls"] == []
    assert rep["stages_completed"] == rep["stages_total"] == 51 and rep["control_center_version"] == "26.10.2"
    assert {k: v for k, v in rep["isolated_errors"].items() if v != "BENCH_SKIPPED"} == {}
    assert rep["paper_shadow_only"] is True and rep["live_order_capable"] is False and not (state / "mainnet" / "ARMED").exists()
    pr = rep["frontier_public_recorders_v22_2"]
    assert pr["stages_total"] == pr["stages_completed"] == pr["skipped_offline_only"] == 4
    assert pr["sealed_verified"] == pr["preserved_last_valid"] == pr["degraded_no_snapshot"] == 0
    assert pr["network_calls_made"] == 0 and pr["tape_rows_appended"] == 0 and pr["live_order_capable"] is False
    assert list(pr["recorders"]) == list(RECORDER_KEYS)
    for stage, name, _fn, tape, served in RLM.FRONTIER_RECORDER_STAGES:
        row = pr["recorders"][name]
        assert row["stage"] == stage and row["status"] == "SKIPPED_OFFLINE_ONLY" and row["mode"] == "offline_only", name
        assert row["network_calls_made"] == 0 and row["live_public_feed"] is False and row["stale_alert_eligible"] is False, name
        assert row["snapshot_on_disk"] == "absent" and row["tape"] == f"recorders/{tape}" and row["serves"] == list(served), name
        assert not (state / f"{name}.json").exists(), name                                   # an offline run never writes one
    dry = pr["recorders"]["prediction_weather_calibration"]["offline_dry_run"]               # the local weather snapshot, dry-run only
    assert dry["valid"] is False and dry["status"] == "DEGRADED"
    assert pr["recorders"]["prediction_weather_calibration"]["network_requests_refused"] >= 0
    assert not (state / "__offline_no_data__").exists() and not list(state.rglob("*.jsonl"))
    assert rep["sol_jito_shadow_telemetry"] == {"status": "SKIPPED_SUBPROCESSES"}
    gap = json.loads((state / "estate_verticals_gap_audit.json").read_text(encoding="utf-8"))
    assert gap["target_control_center_version"] == "26.10.2" and gap["capstone_wave"] == "46-C"
    assert gap["summary"]["frontier_public_recorders_total"] == 4 and gap["summary"]["frontier_public_recorders_sealed"] == 0


def test_provenance_rows_for_the_4_recorders_are_merged_and_never_alert(capstone, tmp_path, monkeypatch):
    state = capstone["state"]
    side = json.loads((state / B.PROVENANCE_FILE).read_text(encoding="utf-8"))
    body = {k: v for k, v in side.items() if k != "snapshot_sha256"}
    assert side["snapshot_sha256"] == B._text_sha256(RLM.canonical_json(body))
    for name, filename in RLM.FRONTIER_RECORDER_FILES.items():
        row = side["feeds"][name]
        assert row["file"] == filename and row["origin"] == "offline_sample" and row["wire_sha256"] is None, name
        assert row["stale_alert_eligible"] is False and row["live_public_feed"] is False and row["evidence_class"] == "LIVE_PUBLIC_RECORDER"
    assert not set(D._load_snapshot_provenance(state)) & set(RLM.FRONTIER_RECORDER_FILES)    # never a triage input
    # the fast public path never runs Stages 40-43 and its merge keeps their rows
    copy_state = tmp_path / "state"
    shutil.copytree(state, copy_state)

    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the fast public path must not run a frontier recorder stage")

    monkeypatch.setattr(RLM, "run_frontier_public_recorder_stage", boom)
    monkeypatch.setattr(RLM, "_refresh_public_institutional_feeds", lambda s, o, e: None)
    monkeypatch.setattr(RLM, "_refresh_live_master_recorders", lambda s, o, e, **k: {})
    rep = RLM.run_fast_public_refresh(state_dir=copy_state, now_ms=NOW_MS + 60_000,
                                      venue_transport=RLM._build_offline_venue_transport(NOW_MS))
    assert rep["mode"] == "fast_public_only"
    after = json.loads((copy_state / B.PROVENANCE_FILE).read_text(encoding="utf-8"))
    assert set(RLM.FRONTIER_RECORDER_FILES) <= set(after["feeds"]) and set(RLM.FRONTIER_ENGINE_FILES) <= set(after["feeds"])


def test_live_recorder_stages_seal_verify_and_append_their_tapes(recorded):
    state, data = recorded["state"], recorded["data"]
    assert recorded["errors"] == dict.fromkeys(RECORDER_KEYS)
    for (stage, name, _fn, tape, _served) in RLM.FRONTIER_RECORDER_STAGES:
        row, prov = recorded["rows"][name], recorded["provs"][name]
        assert row["stage"] == stage and row["status"] == "SEALED_VERIFIED" and row["mode"] == "live_public", name
        assert row["run_status"] == "OK" and row["tape_appended_count"] >= 1, name
        # the calibration journal reads the saved I2 snapshot and asks a venue only once a contract is due to settle
        assert row["network_calls_made"] > 0 if name != "prediction_weather_calibration" else row["network_calls_made"] == 0, name
        assert row["tape_configured"] is True and row["snapshot_on_disk"] == "sealed", name
        doc = json.loads((state / f"{name}.json").read_text(encoding="utf-8"))
        assert F.verify_frontier_recorder_snapshot(doc) is True and D.live_public_recorder_snapshot_ok(doc) is True, name
        assert doc["schema"] == f"apex.{name}.v1" and doc["read_only_public_data"] is True and doc["live_order_capable"] is False
        assert row["sha12"] == doc["snapshot_sha256"][:12] and not _has_float(doc), name
        lines = (data / "recorders" / tape).read_bytes().splitlines()
        assert lines and all(F.verify_frontier_recorder_record(json.loads(x)) for x in lines), name
        assert prov["origin"] == "live_public" and prov["stale_alert_eligible"] is False and prov["sealed"] is True, name
        assert prov["wire_sha256"] == hashlib.sha256((state / f"{name}.json").read_bytes()).hexdigest(), name
    report = RLM._frontier_recorders_report(recorded["rows"])
    assert report["sealed_verified"] == report["stages_completed"] == report["snapshots_sealed_on_disk"] == 4
    assert report["tape_rows_appended"] >= 4 and report["read_only_public_data"] is True


def test_a_failing_feed_degrades_honestly_and_an_offline_run_keeps_the_last_sealed_file(recorded, tmp_path):
    def down(url: Any, params: Any = None, timeout: Any = None) -> Any:
        raise TimeoutError("public outage")

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    row, prov, err = RLM.run_frontier_public_recorder_stage("deribit_options_live", state_dir=fresh, data_dir=None, now_ms=REC_NOW,
                                                            timeout_s=2.0, transport=down, offline=False)
    assert row["status"] == "DEGRADED_NO_SNAPSHOT" and row["run_status"] == "DEGRADED" and row["snapshot_on_disk"] == "absent"
    assert err.startswith("DEGRADED_NO_SNAPSHOT:") and "TIMEOUT" in err and prov["origin"] == "offline_sample"
    assert not (fresh / "deribit_options_live.json").exists()

    kept = tmp_path / "kept"
    kept.mkdir()
    shutil.copy2(recorded["state"] / "deribit_options_live.json", kept / "deribit_options_live.json")
    before = (kept / "deribit_options_live.json").read_bytes()
    row, prov, err = RLM.run_frontier_public_recorder_stage("deribit_options_live", state_dir=kept, data_dir=None, now_ms=REC_NOW + 60_000,
                                                            timeout_s=2.0, transport=down, offline=False)
    assert row["status"] == "PRESERVED_LAST_VALID" and err.startswith("PRESERVED_LAST_VALID")
    assert (kept / "deribit_options_live.json").read_bytes() == before and prov["origin"] == "live_public"

    row, prov, err = RLM.run_frontier_public_recorder_stage("deribit_options_live", state_dir=kept, data_dir=None, now_ms=None,
                                                            timeout_s=2.0, transport=None, offline=True)
    assert err is None and row["status"] == "SKIPPED_OFFLINE_ONLY" and row["snapshot_on_disk"] == "sealed"
    assert (kept / "deribit_options_live.json").read_bytes() == before and prov["origin"] == "live_public"
    assert prov["wire_sha256"] == hashlib.sha256(before).hexdigest()

    budget = RLM._bounded_recorder_transport(lambda u, p, t: t, 8.0, 0.0, {})
    with pytest.raises(TimeoutError):
        budget("https://example.invalid", None, 8.0)                                         # the stage budget spent: never sent
    offline = RLM._NetworkRefusingTransport()
    with pytest.raises(suite.RecorderSecurityError):
        offline("https://example.invalid", None, 8.0)
    assert offline.refused == 1


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_sol_jito_shadow_telemetry_graduates_only_an_empty_book(tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_TEST_PRIVATE_KEY", "should-never-reach-a-child")
    env = RLM._child_env_disarmed()
    assert env["SOL_JITO_LIVE_ARMED"] == "0" and "APEX_TEST_PRIVATE_KEY" not in env
    state = tmp_path / "state"
    book = state / "paper" / "sol_jito_bot"
    assert RLM.emit_sol_jito_shadow_telemetry(state_dir=state, repo_root=ROOT, skip_subprocesses=False)[0]["status"] == "SKIPPED_NO_BOOK_FOLDER"
    book.mkdir(parents=True)
    assert RLM.emit_sol_jito_shadow_telemetry(state_dir=state, repo_root=ROOT, skip_subprocesses=True) == ({"status": "SKIPPED_SUBPROCESSES"}, None)
    assert not any(book.iterdir())
    out, err = RLM.emit_sol_jito_shadow_telemetry(state_dir=state, repo_root=ROOT, skip_subprocesses=False)
    assert err is None and out == {"status": "EMITTED", "live_armed": False, "broadcasts_attempted": 0, "file": "shadow_replay_summary.json"}
    summary = book / "shadow_replay_summary.json"
    assert RLM._verify_sol_jito_shadow_summary(summary)
    doc = json.loads(summary.read_text(encoding="utf-8"))
    assert doc["live_armed"] is False and doc["broadcasts_attempted"] == 0 and "://" not in summary.read_text(encoding="utf-8")
    audit = PBHA.audit_paper_books(state_dir=state / "paper", now_utc=datetime.fromtimestamp(doc["as_of_ms"] / 1000.0, tz=timezone.utc))
    card = {c["book_name"]: c for c in audit["book_cards"]}["sol_jito_bot"]
    assert card["bucket"] != PBHA.BUCKET_UNINITIALIZED_OR_CORRUPT and card["is_uninitialized"] is False
    before = summary.read_bytes()
    again = RLM.emit_sol_jito_shadow_telemetry(state_dir=state, repo_root=ROOT, skip_subprocesses=False)
    assert again == ({"status": "SKIPPED_BOOK_NOT_EMPTY"}, None) and summary.read_bytes() == before     # never overwritten


# ------------------------------------------------------------------------------------------ 4. honest audit credit
def test_gap_audit_credits_sealed_recorders_and_tapes_and_drops_a_tampered_one(recorded, tmp_path, monkeypatch):
    opened: list[str] = []
    real_open = builtins.open

    def spy(file: Any, *args: Any, **kwargs: Any) -> Any:
        opened.append(str(file).replace("\\", "/"))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy)
    snap = EVGA.build_estate_verticals_gap_audit_snapshot(recorded["data"], recorded["state"], NOW_MS)
    monkeypatch.setattr(builtins, "open", real_open)
    assert not [o for o in opened if "/recorders/" in o], "a research tape was opened"
    assert EVGA.verify_snapshot_integrity(snap) and snap["target_control_center_version"] == "26.10.2"
    s = snap["summary"]
    assert s["frontier_public_recorders_sealed"] == s["frontier_public_recorders_total"] == s["frontier_public_recorder_tapes_present"] == 4
    by = {p["pillar_id"]: p for p in snap["pillars"]}
    for key, pid in RECORDER_PILLARS.items():
        p = by[pid]
        assert "apex.live_public_recorders_frontier" in p["engine_modules"], pid
        assert p["wave_42b_recorder_snapshots_verified"] == [key] and f"state/{key}.json" in p["state_evidence_present"], pid
        assert len(p["wave_42b_recorder_tapes_present"]) == 1 and "read-only public measurements" in p["what_is_covered"], pid
    assert "mt5/APEX_Demo_ROC_Session_TripleSwap.mq5" in by["P06"]["non_python_assets_cited"]
    assert "mt5/APEX_Demo_ROC_Session_TripleSwap.mq5" not in by["P06"]["engine_modules"]        # cited, never parsed as an engine
    rows = {r["key"]: r for r in snap["frontier_public_recorder_snapshots"]}
    assert all(rows[k]["status"] == "sealed" and rows[k]["tape_present"] for k in RECORDER_KEYS)
    assert "No profit is claimed" in s["plain_english_executive_verdict"]

    state = tmp_path / "state"
    shutil.copytree(recorded["state"], state)
    p = state / "deribit_options_live.json"
    doc = json.loads(p.read_text(encoding="utf-8"))
    doc["currencies"]["BTC"]["index_price_usd"] = "1"                                       # a hand edit that keeps the old seal
    p.write_text(json.dumps(doc), encoding="utf-8")
    (state / "stable_depeg_kimchi_live.json").unlink()
    bad = EVGA.build_estate_verticals_gap_audit_snapshot(None, state, NOW_MS)
    rows = {r["key"]: r for r in bad["frontier_public_recorder_snapshots"]}
    assert rows["deribit_options_live"]["status"] == "unsealed" and rows["stable_depeg_kimchi_live"]["status"] == "absent"
    assert bad["summary"]["frontier_public_recorders_sealed"] == 2 and bad["summary"]["frontier_public_recorder_tapes_present"] == 0
    by = {x["pillar_id"]: x for x in bad["pillars"]}
    assert "state/deribit_options_live.json" in by["P04"]["state_evidence_missing"] and by["P04"]["wave_42b_recorder_snapshots_verified"] == []
    assert "state/stable_depeg_kimchi_live.json" in by["P15"]["state_evidence_missing"]


# ------------------------------------------------------------------------------------------ 5. the licensed seat, end to end
def test_add_viewer_licensed_seat_record_list_and_backward_compatible_default(phones):
    R, dan, dan_tok = phones
    assert set(dan) == {"id", "name"}                                                         # the default team link is as before
    seat = R.add_viewer("Commercial Seat", role="licensed")
    assert set(seat) == {"id", "name", "role", "edition"} and seat["role"] == "licensed" and seat["edition"] == "terminal"
    raw = json.loads(R.VIEWERS.read_text(encoding="utf-8"))["viewers"]
    rec = {v["name"]: v for v in raw}
    assert set(rec["Dan"]) == {"id", "name", "token", "created"}
    assert rec["Commercial Seat"]["role"] == "licensed" and rec["Commercial Seat"]["edition"] == "terminal"
    assert R.add_viewer("Pro Desk", edition="TERMINAL")["role"] == "licensed"
    team = R.add_viewer("Team B", role="viewer", edition="prime")                            # what the Wave 43-C Seat Manager sends
    assert set(team) == {"id", "name"}
    assert set(next(v for v in json.loads(R.VIEWERS.read_text(encoding="utf-8"))["viewers"] if v["name"] == "Team B")) == {
        "id", "name", "token", "created"}
    before = R.VIEWERS.read_bytes()
    for kwargs in ({"role": "owner"}, {"role": "admin"}, {"role": None}, {"role": "licensed", "edition": "prime"}, {"edition": ""},
                   {"edition": 3}, {"edition": "intafaced"}):
        with pytest.raises(ValueError):
            R.add_viewer("Mallory", **kwargs)
    assert R.VIEWERS.read_bytes() == before                                                   # a refusal never touches viewers.json
    listed = {v["name"]: v for v in R.list_viewers()}
    assert listed["Dan"]["role"] == "viewer" and listed["Dan"]["edition"] is None
    assert listed["Commercial Seat"] == {"id": seat["id"], "name": "Commercial Seat", "created": rec["Commercial Seat"]["created"],
                                         "role": "licensed", "edition": "terminal"}
    wire = json.dumps(R.list_viewers())
    assert "token" not in wire and all(v["token"] not in wire for v in raw)
    assert R.role(dan_tok, TOKEN) == "viewer"                                                 # remote.role is unchanged


def test_a_licensed_seat_from_add_viewer_is_enforced_by_the_server(server, phones, root, monkeypatch):
    R, _, team = phones
    R.add_viewer("Commercial Seat", role="licensed")
    tok = next(v["token"] for v in R.viewers() if v["name"] == "Commercial Seat")
    assert S._link_role(tok, TOKEN) == "licensed" and S._link_role(team, TOKEN) == "viewer"
    for path in RESTRICTED:
        code, out, _ = _req(server, path, headers={"X-APEX-Token": tok})
        assert code == 403 and json.loads(out)["error"] == "endpoint restricted in APEX TERMINAL licensed edition", path
    for path in ("/tearsheet.html", "/reports/ddq.html", "/reports/monthly_lp.html"):
        assert _req(server, path, headers={"X-APEX-Token": tok})[0] == 403, path
    code, out, _ = _req(server, "/api/control", "POST", {"action": "runner.halt", "params": {"target": "paper", "value": True}},
                        {"X-APEX-Token": tok, "Content-Type": "application/json"})
    assert code == 403 and json.loads(out) == {"ok": False, "error": "licensed edition is read-only"}
    ov = _owner_overview(root)
    server.routes["/api/overview"] = lambda q: ov
    code, out, _ = _req(server, "/api/overview", headers={"X-APEX-Token": tok})
    body = json.loads(out)
    assert code == 200 and body["edition"] == "terminal" and body["version"] == V.VERSION
    s = json.dumps(body)
    for key in PROPRIETARY:
        assert f'"{key}"' not in s, key
    assert ADDR not in s and str(root) not in s and "state/" not in s
    owner = json.loads(_req(server, "/api/overview", headers={"X-APEX-Token": TOKEN})[1])
    assert "runners" in owner and "edition" not in owner                                     # the owner without the edition is unchanged
    projected = json.loads(_req(server, "/api/overview", headers={"X-APEX-Token": TOKEN, "X-APEX-Edition": "terminal"})[1])
    assert projected["edition"] == "terminal" and "runners" not in projected                  # what the APEX TERMINAL page now asks for
    server.routes["/api/apex2"] = lambda q: _owner_apex2(root)
    monkeypatch.setattr(D, "intel_summary_snapshot", lambda *a, **k: {"master_desks_board": {"usd_rate_map": _rate_map_with_policy()}})
    client = SDK.TerminalEditionClient(SDK.ApexClientConfig(base_url=f"http://127.0.0.1:{server.port}", token=tok))
    rm = client.get_usd_rate_map()
    assert rm == {**PUBLIC_RATE_MAP, "available": True} and not any(k in json.dumps(rm) for k in RATE_POLICY)


# ------------------------------------------------------------------------------------------ 6. data layer
def test_live_public_recorders_block_is_verified_viewer_safe_cached_and_fail_closed(recorded, tmp_path, monkeypatch):
    fe = D.frontier_wave40_41_engines_summary(recorded["state"])
    out = fe["live_public_recorders"]
    assert fe["engines_verified"] == fe["engines_total"] == 13                                # the Wave 40-41 roll-up is unchanged
    assert out["schema"] == "apex.live_public_recorders_v22_2.v1" and out["version"] == "26.10.2" and out["available"] is True
    assert out["recorders_verified"] == out["recorders_total"] == 4 and out["recorders_tampered"] == out["recorders_not_built"] == 0
    assert out["read_only_public_data"] is True and out["live_order_capable"] is False and out["live_order_count"] == 0
    assert out["terminal_edition_visible"] is False and out["edition_scope"] == "prime_and_intafaced_only"
    assert [r["stage"] for r in out["recorders"].values()] == [40, 41, 42, 43]
    btc = out["deribit_options"]["currencies"]["BTC"]
    assert (btc["atm_iv_front_pct"], btc["atm_iv_back_pct"], btc["skew_25d_proxy_iv_points"]) == ("60.00", "72.00", "8.00")
    assert btc["wing_put"]["instrument"] == "BTC-25DEC26-90000-P" and btc["wing_put"]["strike_usd"] == "90000.00"
    dy = out["defi_yields"]
    assert dy["pendle_market_count"] == 2 and dy["median_fixed_vs_floating_bps"] == "234.0" and dy["hlp"]["apr_pct"] == "7.56"
    wc = out["weather_calibration"]
    assert wc["status"] == "verified" and wc["verdict"] in ("AWAITING_RESOLUTIONS", "CALIBRATION_MEASURED")
    sk = out["stable_depeg_kimchi"]
    assert sk["stablecoin_count"] == 6 and sk["depeg_threshold_bps"] == 25 and sk["kimchi"]["premium_bps"] is not None
    wire = json.dumps(out)
    for leak in ("state/", ".json", "http", "0x", ":\\\\", "C:/", "Users", "snapshot_sha256"):
        assert leak not in wire, leak
    assert not _has_float(out)

    opened: list[str] = []
    real_open = io.open

    def spy(file: Any, *args: Any, **kwargs: Any) -> Any:
        opened.append(str(file))
        return real_open(file, *args, **kwargs)

    D.frontier_wave40_41_engines_summary(recorded["state"])
    monkeypatch.setattr(io, "open", spy)
    times = []
    for _ in range(15):
        t0 = time.perf_counter()
        D.frontier_wave40_41_engines_summary(recorded["state"])
        times.append(time.perf_counter() - t0)
    monkeypatch.setattr(io, "open", real_open)
    assert not [o for o in opened if str(recorded["state"]) in o], "a warm read opened a snapshot"
    assert statistics.median(times) < 0.025, times

    state = tmp_path / "state"
    shutil.copytree(recorded["state"], state)
    p = state / "deribit_options_live.json"
    doc = json.loads(p.read_text(encoding="utf-8"))
    doc["currencies"]["BTC"]["skew_25d_proxy_iv_points"] = "99"                                # keeps the old seal
    p.write_text(json.dumps(doc), encoding="utf-8")
    (state / "defi_yields_pendle_live.json").unlink()
    (state / "stable_depeg_kimchi_live.json").write_text("{not json", encoding="utf-8")
    bad = D.frontier_wave40_41_engines_summary(state)["live_public_recorders"]
    assert bad["recorders"]["deribit_options_live"]["status"] == "tampered" and bad["deribit_options"] == {
        "status": "tampered", "sha12": None, "as_of_ms": None}
    assert bad["recorders"]["defi_yields_pendle_live"]["status"] == "not_built"
    assert bad["recorders"]["stable_depeg_kimchi_live"]["status"] == "tampered"
    assert bad["recorders_verified"] == 1 and bad["recorders_tampered"] == 2 and bad["recorders_not_built"] == 1


def test_data_verdict_matches_verify_frontier_recorder_snapshot_on_every_mutation(recorded):
    def mutations(doc: dict) -> list[dict]:
        out = [doc, {**doc, "data_origin": "edited"}]                                         # a field edit that keeps the old seal
        out.append(_reseal({**doc, "read_only_public_data": False}))
        out.append(_reseal({**doc, "live_order_capable": True}))
        out.append(_reseal({**doc, "schema": "apex.foreign.v1"}))
        out.append(_reseal({**doc, "note": "see https://example.invalid/x"}))
        out.append(_reseal({**doc, "note": "wallet " + "0x" + "ab" * 20}))
        out.append(_reseal({**doc, "note": "C:\\Users\\ops\\keys"}))
        out.append(_reseal({**doc, "note": "/home/ops/apex/state"}))
        out.append({k: v for k, v in doc.items() if k != "snapshot_sha256"})
        return out

    seen = 0
    for name in RECORDER_KEYS:
        doc = json.loads((recorded["state"] / f"{name}.json").read_text(encoding="utf-8"))
        for i, m in enumerate(mutations(doc)):
            assert D.live_public_recorder_snapshot_ok(m) is F.verify_frontier_recorder_snapshot(m), (name, i)
            seen += 1
        assert D.live_public_recorder_snapshot_ok(doc) is True
    assert seen == 40


def test_overview_carries_the_block_additively_with_zero_new_triage_noise(root, recorded):
    D.overview()
    before = D.overview()
    for name in RECORDER_KEYS:
        shutil.copy2(recorded["state"] / f"{name}.json", D.STATE / f"{name}.json")
    shutil.copy2(recorded["state"] / B.PROVENANCE_FILE, D.STATE / B.PROVENANCE_FILE)
    after = D.overview()
    assert set(before) == set(after) and "frontier_engines_v22_1" in after
    assert after["frontier_engines_v22_1"]["live_public_recorders"]["recorders_verified"] == 4
    assert set(before["frontier_engines_v22_1"]) == set(after["frontier_engines_v22_1"])
    for key in ("status", "actionable_live_count", "stale_feed_count", "simulated_fixture_count"):
        assert before["alert_triage"].get(key) == after["alert_triage"].get(key), key
    names = json.dumps(after["alert_triage"])
    assert not any(k in names for k in RECORDER_KEYS), "a public recorder reached the alert triage"


# ------------------------------------------------------------------------------------------ 7a. wire contract and Node VM
def test_app_and_live_wire_the_terminal_edition_on_every_get_and_never_on_a_post():
    app = (V2 / "app.js").read_text(encoding="utf-8")
    live = (V2 / "live.js").read_text(encoding="utf-8")
    paths = set(re.findall(r'"(/api/[a-z0-9/_-]+)"', re.search(r"const LICENSED_WIRE_PATHS = new Set\(\[([^\]]+)\]\)", app).group(1)))
    assert paths == set(S.LICENSED_ALLOWED_GET_PATHS)                                          # the client mirrors the server's licence
    api = app[app.index("async function api(path, params) {"):app.index("async function post(path, body) {")]
    assert "syncWireEdition();" in api and "if (terminal && !LICENSED_WIRE_PATHS.has(path)) throw" in api
    assert "if (terminal) hdrs[WIRE_EDITION_HEADER] = WIRE_TERMINAL;" in api and "wireEdition() === WIRE_TERMINAL" in api
    post = app[app.index("async function post(path, body) {"):app.index("function load(path, params) {")]
    code = post.splitlines()[1:]                                                         # the body, without the comment line
    code = "\n".join(code)
    assert "X-APEX-Edition" not in code and "wireHeaders" not in code and "edition" not in code.lower()   # never downgraded
    assert 'h[WIRE_EDITION_HEADER] = WIRE_TERMINAL;' in app and 'const WIRE_EDITION_HEADER = "X-APEX-Edition"' in app
    assert "NEVER_KEPT.test(k) || wireIsTerminal()) return;" in app                            # a licensed answer is never kept
    assert 'fetch("/api/ping", { headers: wireHeaders(), cache: "no-store" })' in app
    assert '"edition=terminal"' in live and 'h["X-APEX-Edition"] = "terminal";' in live
    assert "reconnect };" in live and "function reconnect()" in live and "L.ctl.abort()" in live
    sync = app[app.index("function syncWireEdition() {"):app.index("async function api(path, params) {")]
    assert "LV.reconnect()" in sync and "loadCache();" in sync and "delete DATA[k]" in sync


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_floor_draws_the_fifth_recorder_drawer_escaped_closed_and_edition_gated(recorded, tmp_path):
    fe = recorded["summary"]
    fx = copy.deepcopy(fe)
    xss = '<img src=x onerror="alert(1)">'
    fx["live_public_recorders"]["deribit_options"]["currencies"]["BTC"]["wing_put"]["instrument"] = xss
    fx["live_public_recorders"]["stable_depeg_kimchi"]["stablecoins"][0]["asset"] = xss
    out = _node(r"""
const W = load(["intel_workbench.js"]).ApexIntelWorkbench;
const fe = %s, fx = %s;
out.version = W.version;
out.floor = W.renderFrontierCommandFloorHtml(fe, {});
out.open = W.renderFrontierCommandFloorHtml(fe, { openDrawers: ["floor-recorders"] });
out.x = W.renderFrontierCommandFloorHtml(fx, {});
const noRec = JSON.parse(JSON.stringify(fe)); delete noRec.live_public_recorders;
out.none = W.renderFrontierCommandFloorHtml(noRec, {});
out.empty = W.renderFrontierCommandFloorHtml({}, {});
out.terminal = W.renderHomeUpgradeDeckHtml({ frontier_engines_v22_1: fe }, { homeLens: "alpha", frontierEngines: fe, edition: "terminal" });
out.prime = W.renderHomeUpgradeDeckHtml({}, { homeLens: "alpha", frontierEngines: fe, edition: "prime" });
""" % (json.dumps(fe), json.dumps(fx)), tmp_path)
    assert out["version"] == "26.10.2"
    floor = out["floor"]
    # Wave 46-C added a sixth (Wave 43-46) drawer after this suite's fifth; all six stay closed on first open
    assert floor.count('<details class="fos-deep-drawer" data-fos-drawer="floor-') == 6 and " open>" not in floor
    assert 'data-fos-drawer="floor-recorders">' in floor and 'data-fos-drawer="floor-recorders" open>' in out["open"]
    for text in ("Live Public Frontier Recorders (P04/P10/P11/P15) · 4/4 sealed", "READ-ONLY PUBLIC DATA · ZERO ORDERS",
                 "4/4 recorders sealed", "BTC-25DEC26-90000-P", "P04 Deribit options", "P10 Pendle / HLP yields", "P11 weather calibration",
                 "P15 pegs · Upbit kimchi", 'data-fos-floor-kpi="rec-deribit"', "a measured premium is not a harvested one"):
        assert text in floor, text
    assert "state/" not in floor and ".json" not in floor and "http" not in floor
    assert "<img" not in out["x"] and "&lt;img" in out["x"]
    assert "0/4 sealed" in out["none"] and "NOT BUILT · RUN FULL REFRESH" in out["none"]
    assert 'data-fos-drawer="floor-recorders"' in out["empty"] and "0/4 sealed" in out["empty"]
    assert "data-fos-frontier-floor" not in out["terminal"] and "Live Public Frontier Recorders" not in out["terminal"]
    assert 'data-fos-drawer="floor-recorders"' in out["prime"]


# ------------------------------------------------------------------------------------------ 7b. headless Chromium behind the CSP
class _Diag(list):
    """Console and page errors (asserted empty), carrying every failed request's URL for the failure message."""

    def __init__(self) -> None:
        super().__init__()
        self.failed_requests: list[str] = []

    def __repr__(self) -> str:
        return f"{list.__repr__(self)} | failed requests: {self.failed_requests}"


def _ctx(browser, vp: dict, init: str = ""):
    ctx = browser.new_context(viewport=vp, service_workers="block")
    ctx.add_init_script(TOAST_RECORDER)
    if init:
        ctx.add_init_script(init)
    page = ctx.new_page()
    errors = _Diag()

    def on_console(m) -> None:
        if m.type == "error":
            loc = m.location or {}
            errors.append(f"console: {m.text}" + (f" @ {loc.get('url')}:{loc.get('lineNumber')}" if loc.get("url") else ""))

    page.on("console", on_console)
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    page.on("requestfailed", lambda r: errors.failed_requests.append(f"{r.method} {r.url} ({r.failure})"))
    page.on("response", lambda r: errors.failed_requests.append(f"HTTP {r.status} {r.url}") if r.status >= 400 else None)
    return ctx, page, errors


class _WireStub:
    """The real index.html and V2 files behind the production CSP, fixture JSON, and the Wave 42-A wire firewall applied exactly as
    server.py applies it: a request asking for the APEX TERMINAL edition (X-APEX-Edition: terminal or ?edition=terminal) gets 403 for a
    GET outside S.LICENSED_ALLOWED_GET_PATHS, and every other answer, each live stream frame included, passes through S.for_licensed()."""

    def __init__(self, overview: dict) -> None:
        self.overview = overview
        self.candles = _candles()
        self.log: list[dict] = []
        self.refused: list[str] = []
        self.projected = 0
        self.posts: list[dict] = []
        tpl = INDEX.read_text(encoding="utf-8")
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # noqa: D401
                return

            def _send(self, code: int, body: bytes, ctype: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Security-Policy", CSP)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)

            def _json(self, code: int, obj: Any) -> None:
                self._send(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

            def do_POST(self) -> None:  # noqa: N802
                stub.posts.append({"path": urlparse(self.path).path, "edition_header": self.headers.get("X-APEX-Edition")})
                self._json(200, {"ok": True})

            def do_GET(self) -> None:  # noqa: N802
                u = urlparse(self.path)
                path, q = u.path, parse_qs(u.query)
                header = (self.headers.get("X-APEX-Edition") or "").strip().lower() == "terminal"
                query = (q.get("edition") or [""])[0].strip().lower() == "terminal"
                terminal = header or query
                if path in ("/", "/v2", "/v2/"):
                    page = (tpl.replace("{{TOKEN}}", "test-token").replace("{{VERSION}}", V.VERSION).replace("{{ROLE}}", "owner")
                            .replace("{{WHO}}", "owner"))
                    return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
                if path.startswith("/api/"):
                    stub.log.append({"path": path, "header": header, "query": query, "terminal": terminal, "once": "once" in q,
                                     "at": time.monotonic()})
                    if terminal and path not in S.LICENSED_ALLOWED_GET_PATHS:
                        stub.refused.append(path)
                        return self._json(403, {"ok": False, "error": "endpoint restricted in APEX TERMINAL licensed edition"})
                    view = (lambda p, o: stub._licensed(p, o)) if terminal else (lambda p, o: o)
                    if path == "/api/stream":
                        if "once" in q:
                            return self._json(200, view(path, json.loads(_frame(2).split("data: ", 1)[1])))
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Content-Security-Policy", CSP)
                        self.end_headers()
                        try:
                            for seq in range(1, 7):
                                snap = view(path, json.loads(_frame(seq).split("data: ", 1)[1]))
                                self.wfile.write(f"id: {seq}\nevent: tick\ndata: {json.dumps(snap)}\n\n".encode("utf-8"))
                                self.wfile.flush()
                                time.sleep(0.5)
                        except OSError:
                            pass
                        return
                    body: Any = {}
                    if path == "/api/overview":
                        body = stub.overview
                    elif path == "/api/candles":
                        body = {"ok": True, "candles": stub.candles, "source": "fixture candles"}
                    elif path == "/api/depth":
                        mid = 97000.0
                        body = {"ok": True, "bids": [[mid - i * 5, 0.5 + i * 0.1] for i in range(1, 30)],
                                "asks": [[mid + i * 5, 0.5 + i * 0.1] for i in range(1, 30)],
                                "analytics": {"spread_bp": 1.0, "micro_price": mid, "obi_5": 0.1, "bid_depth_usd": 2e6, "ask_depth_usd": 2e6}}
                    elif path == "/api/ping":
                        body = {"ok": True, "app": "apex-control-center", "version": V.VERSION}
                    elif path == "/api/desk":
                        body = {"mainnet_armed": False, "active": "mainnet", "live": {"ok": False, "error": "not connected yet"},
                                "open": [], "closed": []}
                    elif path == "/api/mainnet":
                        body = {"armed": False, "halt": False, "flatten": False, "config": {"cap_usd": 250000},
                                "readiness": {"ready": False, "items": []}}
                    elif path == "/api/runners":
                        body = {"runners": []}
                    elif path == "/api/apex2":
                        body = {"intafaced_mm": {"modules": [], "ready_modules": 0, "total_modules": 0}, "investor_tearsheet": {"cagr": 0.42},
                                "cross_venue_matrix": {"spreads": [], "hl_funding_leaders": []}}
                    elif path == "/api/options":
                        body = {"available": True, "underlying": "BTC", "venue": "deribit", "as_of_utc": "2026-12-01T08:00:00Z",
                                "static_arbitrage": {"is_arbitrage_free": True}, "term_structure": [], "surface_grid": [], "skew_arb_signal": {},
                                "tail_hedge_plan": {"total_cost_usd": 4321.0, "portfolio_equity_usd": 765432.0,
                                                    "realized_funding_surplus_usd": 55555.0, "net_carry_after_hedge_usd": 44444.0,
                                                    "legs": [{"strike": 80000, "cost_usd": 4321.0}]}}
                    return self._json(200, view(path, body))
                for prefix, base in (("/v2/", V2), ("/static/", STATIC)):
                    if path.startswith(prefix):
                        asset = (base / path[len(prefix):]).resolve()
                        if asset.is_file() and str(asset).startswith(str(base.resolve())):
                            ctype = mimetypes.guess_type(str(asset))[0] or "application/octet-stream"
                            if asset.suffix == ".js":
                                ctype = "text/javascript; charset=utf-8"
                            return self._send(200, asset.read_bytes(), ctype)
                self.send_response(204)
                self.end_headers()

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.httpd = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def _licensed(self, path: str, obj: Any) -> Any:
        self.projected += 1
        return S.for_licensed(path, obj)

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def _overview_with(fe: dict) -> dict:
    ov = _overview()
    ov["frontier_engines_v22_1"] = fe
    return ov


def _prime_flow(page, stub: _WireStub, label: str, *, switch: bool) -> None:
    stub.log.clear()
    _go(page, stub.url, "#/home/overview")
    page.wait_for_selector('[data-fos-frontier-floor="1"]', state="visible", timeout=20000)
    assert page.locator("#brand-edition").text_content().startswith("APEX PRIME · v26.10.2")
    assert page.get_attribute('[data-fos-frontier-floor="1"]', "data-fos-floor-version") == "26.10.2"
    assert page.locator('[data-fos-frontier-floor="1"] details[open]').count() == 0                 # compact first open
    drawer = page.locator('[data-fos-drawer="floor-recorders"]')
    assert drawer.count() == 1 and "4/4 sealed" in drawer.locator("summary").inner_text()
    # Open it and wait until the open drawer shows its content. A re-render that lands between the click and its (asynchronous)
    # toggle event while the page key is still settling can redraw the drawer closed (a pre-existing first-seconds race of every
    # Floor drawer), so the summary is clicked again only when the drawer is found closed.
    opened = "() => { const d = document.querySelector('[data-fos-drawer=\"floor-recorders\"]'); " \
             "return !!d && d.open && /recorders sealed/i.test(d.innerText); }"
    for attempt in range(3):
        if not page.evaluate("() => !!(document.querySelector('[data-fos-drawer=\"floor-recorders\"]') || {}).open"):
            drawer.locator("summary").click()
        try:
            page.wait_for_function(opened, timeout=5000)
            break
        except Exception:
            if attempt == 2:
                raise
    page.wait_for_selector('[data-fos-floor-kpi="rec-deribit"]', state="visible", timeout=5000)
    txt = page.evaluate("() => document.querySelector('[data-fos-drawer=\"floor-recorders\"]').innerText").lower()   # CSS upper-cases KPI labels
    for text in ("READ-ONLY PUBLIC DATA · ZERO ORDERS", "4/4 recorders sealed", "BTC-25DEC26-90000-P", "P10 Pendle / HLP yields",
                 "P11 weather calibration", "P15 pegs · Upbit kimchi"):
        assert text.lower() in txt, (label, text)
    _no_overflow(page, f"{label} prime home + recorder drawer")
    page.wait_for_function("() => window.ApexLive && window.ApexLive.state.snap && window.ApexLive.state.snap.accounts", timeout=15000)
    assert stub.log and not any(r["terminal"] for r in stub.log), "PRIME asked for the licensed projection"
    if not switch:
        return
    # PRIME -> APEX TERMINAL in place: every later GET carries the header, the stream reopens with ?edition=terminal, nothing read in
    # PRIME stays in the page, and back in PRIME the full answers return.
    mark = time.monotonic()
    page.locator('[data-set-edition="terminal"]:visible').first.click()
    page.wait_for_function("() => location.hash === '#/licensed' && document.body.dataset.edition === 'terminal'", timeout=10000)
    page.wait_for_function("() => window.ApexLive.state.snap && window.ApexLive.state.snap.edition === 'terminal'", timeout=15000)
    page.wait_for_function("() => { const o = D('/api/overview'); return !!o && o.edition === 'terminal'; }", timeout=15000)
    later = [r for r in stub.log if r["at"] >= mark]
    assert later and all(r["terminal"] for r in later), later
    assert any(r["path"] == "/api/stream" and r["query"] and r["header"] for r in later)
    ov = page.evaluate("() => D('/api/overview')")
    assert "intel_workbench" not in ov and "frontier_engines_v22_1" not in ov and "alert_triage" not in ov
    snap = page.evaluate("() => window.ApexLive.state.snap")
    assert "accounts" not in snap and "alerts" not in snap and "testnet" not in json.dumps(snap)
    _no_overflow(page, f"{label} prime->terminal")
    mark = time.monotonic()
    page.locator('[data-set-edition="prime"]:visible').first.click()
    page.wait_for_function("() => document.body.dataset.edition === 'prime'", timeout=10000)
    page.wait_for_function("() => { const o = D('/api/overview'); return !!o && !!o.frontier_engines_v22_1; }", timeout=15000)
    page.wait_for_function("() => window.ApexLive.state.snap && window.ApexLive.state.snap.edition !== 'terminal'", timeout=15000)
    back = [r for r in stub.log if r["at"] >= mark]
    assert back and not any(r["terminal"] for r in back), back


def _intafaced_flow(page, stub: _WireStub, label: str) -> None:
    _go(page, stub.url, "#/intafaced")
    page.wait_for_selector('[data-fos-mm-live="1"]', state="visible", timeout=20000)
    assert page.evaluate("() => document.body.dataset.edition") == "intafaced"
    txt = page.locator('[data-fos-mm-live="1"]').inner_text()
    for text in ("ISOLATION NOT CHECKED", "DRIFT HARD-BLOCKED", "MT5 DEMO_ONLY"):
        assert text in txt, (label, text)
    assert "THREE-PLANE ISOLATED · VERIFIED" not in txt, label                 # W65 R-101
    assert "ISOLATION CHECK FAILED" not in txt, label                          # W66: NOT_CHECKED is not a failure
    _no_overflow(page, f"{label} intafaced desk")


def _terminal_flow(page, stub: _WireStub, label: str) -> None:
    stub.log.clear()
    stub.refused.clear()
    before = stub.projected
    _go(page, stub.url, "#/licensed")
    page.wait_for_selector('[data-fos-ip-firewall="1"]', state="visible", timeout=20000)
    assert page.evaluate("() => document.body.dataset.edition") == "terminal"
    for route in ("#/licensed", "#/licensed/algos", "#/licensed/costs", "#/terminal", "#/markets/options", "#/markets/moving"):
        _go(page, stub.url, route)
        page.wait_for_function("() => document.querySelector('#view') && document.querySelector('#view').children.length > 0", timeout=15000)
        time.sleep(0.4)
        txt = page.locator("#view").inner_text()
        html = page.locator("#view").inner_html()
        for leak in TERMINAL_LEAKS:
            assert leak not in txt and leak not in html, (label, route, leak)
        assert page.locator("#view [data-act]").count() == 0, route
        _no_overflow(page, f"{label} terminal {route}")
    page.wait_for_function("() => window.ApexLive && window.ApexLive.state.snap && window.ApexLive.state.snap.edition === 'terminal'",
                           timeout=15000)
    ov = page.evaluate("() => D('/api/overview')")
    assert ov["edition"] == "terminal" and set(ov) <= {"now", "usd_rate_map", "version", "edition"}, sorted(ov)
    assert "frontier_engines_v22_1" not in json.dumps(ov) and "live_public_recorders" not in json.dumps(ov)
    api = [r for r in stub.log]
    assert api and all(r["terminal"] for r in api), [r for r in api if not r["terminal"]]
    assert all(r["header"] for r in api), "an API GET in APEX TERMINAL went out without X-APEX-Edition: terminal"
    assert any(r["path"] == "/api/stream" and r["query"] for r in api), "the stream was not opened with ?edition=terminal"
    assert stub.refused == [] and stub.projected > before                                     # never asked outside the licence
    assert not [r["path"] for r in api if r["path"].startswith(TERMINAL_FORBIDDEN_API)]
    assert set(r["path"] for r in api) <= set(S.LICENSED_ALLOWED_GET_PATHS)
    body = page.evaluate("() => document.body.innerText")
    assert "Frontier Command Floor" not in body and "Live Public Frontier Recorders" not in body


def test_playwright_v22_2_three_editions_wire_firewall_desktop_and_mobile_behind_csp(recorded):
    pw = pytest.importorskip("playwright.sync_api")
    stub = _WireStub(_overview_with(recorded["summary"]))
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for label, vp in (("desktop", {"width": 1440, "height": 900}), ("mobile", {"width": 390, "height": 844})):
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('prime'));")
                    _prime_flow(page, stub, label, switch=label == "desktop")
                    assert errors == [], f"{label} prime: {errors}"
                    ctx.close()

                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('intafaced'));")
                    _intafaced_flow(page, stub, label)
                    assert errors == [], f"{label} intafaced: {errors}"
                    ctx.close()

                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('terminal'));")
                    _terminal_flow(page, stub, label)
                    assert errors == [], f"{label} terminal: {errors}"
                    ctx.close()
                assert not [p for p in stub.posts if p["edition_header"]], stub.posts             # no POST ever carried the edition
            finally:
                browser.close()
    finally:
        stub.close()


# ------------------------------------------------------------------------------------------ 8. repo gates
def test_paper_shadow_posture_of_every_touched_python_module():
    for mod in (RLM, EVGA, F):
        assert mod.PAPER_SHADOW_ONLY is True and mod.LIVE_ORDER_CAPABLE is False, mod.__name__
    assert importlib.import_module("apex.live_public_recorders_frontier").READ_ONLY_PUBLIC_DATA is True


def test_security_audit_7_of_7_and_no_findings():
    report = SA.run_audit(ROOT)
    assert report["ok"] is True, report["critical_violations"][:5]
    assert len(report["checks"]) == 7 and all(c["passed"] for c in report["checks"].values()), report["checks"]
    assert len(report["findings"]) == 0


def test_lane_guard_every_capstone_file_is_lane_a():
    verdict = LG.evaluate_paths(CHANGED_FILES)
    assert verdict["verdict"] == "PASS_LANE_A", verdict
    assert verdict["lane_b_files"] == []
