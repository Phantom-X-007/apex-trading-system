"""Wave 41-F (Pure Lane A): the v22.1.0 / ``apex-shell-v22-1`` end-to-end capstone for Waves 40-41.

Proves, end to end and offline (no network, no key, no order):
  1. lockstep version      ``version.py``, ``sw.js``, every versioned V2 module, the refresh banner and the auditor target;
  2. 39-stage refresh      Stages 27-39 seal all 13 Wave 40-41 engine snapshots (each passes its own ``verify_*`` AND the shared seal,
                           zero raw floats), the cross-desk bridge runs after 27-38, the 16-pillar audit runs after 39, every new file
                           is recorded in the provenance sidecar as research/offline evidence, and ``--fast-public-only`` never runs them;
  3. honest audit credit   every new engine is cited on its pillar, F01-F08 are credited BUILT + causal only from the sealed Wave 40-B
                           snapshot (real-data and live status reported, never inflated), a tampered snapshot loses all credit;
  4. data layer            ``frontier_wave40_41_engines_summary`` is verified, viewer-safe, (mtime_ns, size)-cached with zero warm file
                           opens, fail-closed on tampering, exposed on ``overview()`` without one new triage item; ``/api/depth`` lifts
                           ``microstructure`` to the top level;
  5. UI (Node VM + headless Chromium behind the production CSP, 1440x900 and 390x844): APEX PRIME draws v22.1.0, the Frontier Command
     Floor, the instrument header on #/terminal and the cockpit strip on #/home/cockpit; APEX INTAFACED draws the live MM desk; APEX
     TERMINAL stays behind the IP firewall (no internal engine, fusion queue, MM desk, tail-hedge plan or state path), zero overflow and
     zero console errors everywhere.

Wave 42-F (v22.2.0 / apex-shell-v22-2) moved the shared pins forward: the lockstep version, the refresh total (43 stages: 26 core +
13 frontier engines + 4 Wave 42-B public recorders), the auditor's capstone wave and the Floor's fifth (recorder) drawer. Wave 46-C
(v22.3.0 / apex-shell-v22-3) moved them again: 51 stages (+ the 8 Wave 43-46 snapshots, Stages 44-51), capstone wave 46-C and a sixth
(Wave 43-46) Floor drawer. Everything this suite proves about Waves 40-41 is unchanged. Playwright diagnostics now name the URL of every
console error and failed request.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import importlib
import inspect
import io
import json
import shutil
import statistics
import subprocess
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from apex import estate_verticals_gap_auditor as EVGA
from apex import security_audit as SA
from apex.app import apex2_data as A2
from apex.app import data as D
from apex.app import version as V
from apex.intel_aggregator import canonical_json
from scripts import check_lane_guard as LG
from scripts import refresh_all_intel as B
from scripts import refresh_live_master_app as RLM
from tests.test_app import root  # noqa: F401  (fixture)
from tests.test_wave40e_frontend_firewall_and_perf import (
    _PRELUDE,
    TERMINAL_FORBIDDEN_API,
    TOAST_RECORDER,
    _go,
    _no_overflow,
    _overview,
    _Stub,
)

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "apex" / "app" / "static"
V2 = STATIC / "v2"
NODE = shutil.which("node")
NOW_MS = 1_796_100_000_000

FRONTIER_FILES = {
    "atomic_flash_loan_engine.json", "shizu_plus_alpha_lab.json", "nextgen_zero_cap_infra_kit.json", "detective_file_h1_h16.json",
    "missed_frontiers_f01_f08.json", "sweep_14c_closure.json", "meme_m7_m10_expansion.json", "hl_kalman_statarb.json",
    "prediction_weather_live_edge.json", "frontier_ml_ensemble.json", "mt5_demo_desk.json", "intafaced_mm_desk.json",
    "cross_desk_alpha_bridge.json",
}
NEW_ENGINE_MODULES = {
    "apex.atomic_flash_loan_engine", "apex.shizu_plus_alpha_lab", "apex.nextgen_zero_cap_infra_kit", "apex.detective_file_h1_h16_engine",
    "apex.sweep_14c_closure_engine", "apex.meme_desk.m7_m10_expansion_engine", "apex.hl_tradable_kalman_statarb",
    "apex.prediction_weather_live_edge", "apex.features.frontier_feature_store", "apex.ml.causal_meta_labeler",
    "apex.ensemble.frontier_meta_ensemble", "apex.mt5_demo_desk", "apex.desk.intafaced_mm_engine", "apex.cross_desk_alpha_bridge",
    "sol_jito_bot/alt_shredstream_adapter.mjs", "meme_jito_bot/h1_h2_wash_bundler_shield.mjs", "sui_mev_bot/gas_coin_pool_n16.mjs",
    "hypercore_evm_arb/corewriter_async_buffer.mjs", "keepers_evm/flashblocks_timeboost_router.mjs", "deploy/multiregion_vps_orchestrator.mjs",
}
# What the licensed APEX TERMINAL edition must never draw (Wave 40-E IP firewall, extended by Wave 41-F).
TERMINAL_LEAKS = ("Frontier Command Floor", "data-fos-frontier-floor", "Cross-Desk", "cross_desk", "Fusion Queue", "Detective File",
                  "detective_file", "H1-H16", "F01-F08", "intafaced_mm_desk", "MM Desk Telemetry", "data-fos-mm-live", "tail_hedge_plan",
                  "Tail-Hedge", "crash-ladder", "Shizu", "state/", ".json", "765,432", "55,555", "44,444")

CHANGED_FILES = (
    "apex/app/apex2_data.py", "apex/app/data.py", "apex/app/version.py", "apex/app/static/sw.js",
    "apex/app/static/v2/alert_triage.js", "apex/app/static/v2/app.js", "apex/app/static/v2/arsenal_viz.js",
    "apex/app/static/v2/edition_studio.js", "apex/app/static/v2/frontier_os.css", "apex/app/static/v2/frontier_viz.js",
    "apex/app/static/v2/intel_workbench.js", "apex/ensemble/frontier_meta_ensemble.py", "apex/estate_verticals_gap_auditor.py",
    "apex/features/frontier_feature_store.py", "docs/AGENT_HANDOFF.md", "scripts/refresh_live_master_app.py",
    "tests/test_wave41f_v22_1_end_to_end_capstone.py", "tests/test_wave35a_estate_verticals_gap_auditor.py",
    "tests/test_wave27_live_master_app_wiring.py", "tests/test_wave33e_v21_14_executive_clarity_and_organizer.py",
    "tests/test_wave40e_frontend_firewall_and_perf.py", "docs/archive/AGENT_HANDOFF_WAVES38_39_2026-11-30.md",
)


class _Diag(list):
    """Console and page errors (asserted empty) that also carry, for the failure message only, every failed request's URL."""

    def __init__(self) -> None:
        super().__init__()
        self.failed_requests: list[str] = []

    def __repr__(self) -> str:
        return f"{list.__repr__(self)} | failed requests: {self.failed_requests}"


def _ctx(browser, vp: dict, init: str = ""):
    """The Wave 40-E browser context, with the URL (and line) of each console error and a log of every failed request (Wave 42-F)."""
    ctx = browser.new_context(viewport=vp, service_workers="block")
    ctx.add_init_script(TOAST_RECORDER)
    if init:
        ctx.add_init_script(init)
    page = ctx.new_page()
    errors = _Diag()

    def on_console(m) -> None:
        if m.type != "error":
            return
        loc = m.location or {}
        where = f" @ {loc.get('url')}:{loc.get('lineNumber')}" if loc.get("url") else ""
        errors.append(f"console: {m.text}{where}")

    def on_failed(req) -> None:
        errors.failed_requests.append(f"{req.method} {req.url} ({req.failure})")

    page.on("console", on_console)
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    page.on("requestfailed", on_failed)
    page.on("response", lambda r: errors.failed_requests.append(f"HTTP {r.status} {r.url}") if r.status >= 400 else None)
    return ctx, page, errors


def _node(body: str, tmp_path: Path) -> Any:
    """The Wave 40-E Node VM prelude, run from a script file (the sealed payloads exceed the Windows command-line limit)."""
    if NODE is None:
        pytest.skip("node is not installed")
    script = tmp_path / "w41f_vm.js"
    script.write_text((_PRELUDE % json.dumps(str(V2))) + body + "\nprocess.stdout.write(JSON.stringify(out));\n", encoding="utf-8")
    r = subprocess.run([NODE, str(script)], capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert r.returncode == 0, r.stderr[-4000:]
    return json.loads(r.stdout)


def _has_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, dict):
        return any(_has_float(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_float(v) for v in obj)
    return False


@pytest.fixture(scope="module")
def capstone(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """All 39 stages once, offline, into an isolated state directory."""
    state = tmp_path_factory.mktemp("w41f_state")
    report = RLM.run_live_master_refresh(state_dir=state, repo_root=ROOT, offline_only=True, now_ms=NOW_MS, run_solana_bench=False)
    return {"state": state, "report": report, "summary": D.frontier_wave40_41_engines_summary(state)}


# ------------------------------------------------------------------------------------------ 1. lockstep version
def test_lockstep_v22_1_0_across_version_shell_modules_banner_and_auditor():
    # Wave 47's max-profit turn-on order owns the current lockstep bump (v26.10.1 / apex-shell-v26-10-1); the Wave 41-F roll-up keeps its v22_1 key and schema.
    assert V.VERSION == "26.10.1" and V.SHELL == "apex-shell-v26-10-1"
    assert 'const SHELL = "apex-shell-v26-10-1";' in (STATIC / "sw.js").read_text(encoding="utf-8")
    for name in ("intel_workbench.js", "edition_studio.js", "alert_triage.js"):
        assert 'const VERSION = "26.10.1";' in (V2 / name).read_text(encoding="utf-8"), name
    assert 'version: "26.10.1",' in (V2 / "frontier_viz.js").read_text(encoding="utf-8")
    assert "v26.10.1" in (V2 / "frontier_os.css").read_text(encoding="utf-8").splitlines()[0]
    src = Path(RLM.__file__).read_text(encoding="utf-8")
    assert RLM.CONTROL_CENTER_VERSION == "26.10.1" and "v22.1.0" in src and "v22.0.0" not in src
    assert EVGA.TARGET_CONTROL_CENTER_VERSION == "26.10.1" and D.FRONTIER_ENGINES_V22_1_VERSION == "26.10.1"
    assert D.FRONTIER_ENGINES_V22_1_SCHEMA == "apex.frontier_engines_v22_1.v1"
    for path in [STATIC / "sw.js", ROOT / "apex" / "app" / "version.py", V2 / "frontier_os.css", *sorted(V2.glob("*.js"))]:
        text = path.read_text(encoding="utf-8")
        assert "22.0.0" not in text and "apex-shell-v22-0" not in text, path.name


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("path", [STATIC / "sw.js"] + sorted(V2.glob("*.js")), ids=lambda p: p.name)
def test_node_check_every_shipped_script(path: Path):
    r = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr


# ------------------------------------------------------------------------------------------ 2. the 39-stage refresh
def test_stage_table_is_27_to_39_with_lazy_engine_imports_and_no_fast_path_use():
    assert RLM.CORE_STAGES_TOTAL == 26 and RLM.STAGES_TOTAL == 51           # Wave 42-F added Stages 40-43, Wave 46-C Stages 44-51
    rows = RLM.FRONTIER_ENGINE_STAGES
    assert [r[0] for r in rows] == list(range(27, 40)) and rows[-1][1] == "cross_desk_alpha_bridge"
    assert set(RLM.FRONTIER_ENGINE_FILES.values()) == FRONTIER_FILES
    tree = ast.parse(Path(RLM.__file__).read_text(encoding="utf-8"))
    top: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top.update(f"{node.module}.{a.name}" for a in node.names)
    assert not top & {r[2] for r in rows}, "engines are imported lazily so --fast-public-only never loads them"
    fast = inspect.getsource(RLM.run_fast_public_refresh) + inspect.getsource(RLM._publish_fast_refresh)
    assert "FRONTIER_ENGINE" not in fast and "build_frontier_engine_snapshot_live" not in fast
    main = inspect.getsource(RLM.run_live_master_refresh)
    bridge_at, audit_at = main.index("for stage_no, name, _module"), main.index("gap_audit_doc = build_estate_verticals_gap_audit_live(")
    assert main.index("multi_venue_connector_doc = build_multi_venue_golive_connector_live(") < bridge_at < audit_at


def test_offline_refresh_runs_39_stages_and_seals_all_13_snapshots(capstone):
    state, rep = capstone["state"], capstone["report"]
    assert rep["stages_completed"] == rep["stages_total"] == 51 and rep["control_center_version"] == "26.10.1"
    assert {k: v for k, v in rep["isolated_errors"].items() if v != "BENCH_SKIPPED"} == {}
    assert rep["paper_shadow_only"] is True and rep["live_order_capable"] is False
    assert not (state / "mainnet" / "ARMED").exists()
    fe = rep["frontier_engines_v22_1"]
    assert fe["stages_completed"] == fe["stages_total"] == 13
    for stage, name, module, schema, verifier, cls in RLM.FRONTIER_ENGINE_STAGES:
        raw = (state / f"{name}.json").read_text(encoding="utf-8")
        assert raw.endswith("\n") and raw.count("\n") == 1, name                     # canonical one-line wire
        doc = json.loads(raw)
        assert doc["schema"] == schema and doc["paper_shadow_only"] is True and doc["live_order_capable"] is False, name
        assert RLM.frontier_snapshot_seal_ok(doc), name
        assert not _has_float(doc), f"{name}: raw float in an exact-Decimal state file"
        if verifier:
            assert getattr(importlib.import_module(module), verifier)(doc) is True, name
        row = fe["engines"][name]
        assert row == {"stage": stage, "status": "SEALED_VERIFIED", "evidence_class": cls, "data_origin": "offline_sample",
                       "live_public_feed": False, "sha12": doc["snapshot_sha256"][:12]}, name
    bridge = json.loads((state / "cross_desk_alpha_bridge.json").read_text(encoding="utf-8"))
    loaded = {s["name"]: s for s in bridge["sources"]}
    for name in ("detective_file_h1_h16.json", "missed_frontiers_f01_f08.json", "shizu_plus_alpha_lab.json",
                 "atomic_flash_loan_engine.json", "nextgen_zero_cap_infra_kit.json"):
        assert loaded[name]["integrity_verified"] is True, name                    # Stage 39 fused the fresh Stage 27-38 seals
    assert bridge["summary"]["live_order_count"] == 0 and bridge["summary"]["live_actionable_count"] == 0   # offline fixtures stay shadow
    assert rep["cross_desk_alpha_bridge"]["live_order_count"] == 0
    assert rep["cross_desk_alpha_bridge"]["sources_verified"] == rep["cross_desk_alpha_bridge"]["sources_total"] == len(bridge["sources"])


def test_provenance_sidecar_marks_every_frontier_file_research_offline_never_live(capstone):
    state = capstone["state"]
    side = json.loads((state / B.PROVENANCE_FILE).read_text(encoding="utf-8"))
    body = {k: v for k, v in side.items() if k != "snapshot_sha256"}
    assert side["snapshot_sha256"] == B._text_sha256(canonical_json(body))
    for name, filename in RLM.FRONTIER_ENGINE_FILES.items():
        row = side["feeds"][name]
        assert row["file"] == filename and row["origin"] == "offline_sample", name
        assert row["live_public_feed"] is False and row["stale_alert_eligible"] is False, name
        assert row["wire_sha256"] == hashlib.sha256((state / filename).read_bytes()).hexdigest(), name
    assert not set(D._load_snapshot_provenance(state)) & set(RLM.FRONTIER_ENGINE_FILES)     # never a live feed for the triage


def test_fast_public_refresh_never_runs_the_frontier_engines_and_keeps_their_rows(capstone, tmp_path, monkeypatch):
    state = tmp_path / "state"
    shutil.copytree(capstone["state"], state)
    before = {f: (state / f).read_bytes() for f in FRONTIER_FILES}

    def boom(*_a, **_k):
        raise AssertionError("the fast public path must not build a frontier engine")

    monkeypatch.setattr(RLM, "build_frontier_engine_snapshot_live", boom)
    monkeypatch.setattr(RLM, "_refresh_public_institutional_feeds", lambda s, o, e: None)
    monkeypatch.setattr(RLM, "_refresh_live_master_recorders", lambda s, o, e, **k: {})
    rep = RLM.run_fast_public_refresh(state_dir=state, now_ms=NOW_MS + 60_000, venue_transport=RLM._build_offline_venue_transport(NOW_MS))
    assert rep["mode"] == "fast_public_only" and rep["live_order_capable"] is False
    assert {f: (state / f).read_bytes() for f in FRONTIER_FILES} == before
    side = json.loads((state / B.PROVENANCE_FILE).read_text(encoding="utf-8"))
    assert set(RLM.FRONTIER_ENGINE_FILES) <= set(side["feeds"])                   # the merge keeps the research rows


# ------------------------------------------------------------------------------------------ 3. honest 16-pillar / 20-domain credit
def test_gap_audit_runs_last_and_credits_every_new_engine_honestly(capstone):
    gap = json.loads((capstone["state"] / "estate_verticals_gap_audit.json").read_text(encoding="utf-8"))
    assert EVGA.verify_snapshot_integrity(gap) and gap["target_control_center_version"] == "26.10.1" and gap["capstone_wave"] == "46-C"
    s = gap["summary"]
    assert s["frontier_engine_snapshots_sealed"] == s["frontier_engine_snapshots_total"] == 13
    assert s["frontiers_built_causal_proofed"] == 8 and s["frontiers_real_data_backtested"] == 0      # offline: nothing inflated
    assert "none live" in s["plain_english_executive_verdict"] and "No profit is claimed" in s["plain_english_executive_verdict"]
    for f in gap["missed_frontiers"]:
        assert f["engine_built_and_causal_proofed"] is True and f["coverage_status"] == "BUILT_BUT_UNDER_EXPLOITED", f["frontier_id"]
        assert Decimal("25") <= Decimal(f["build_progress_pct"]) < Decimal("50"), f["frontier_id"]
        ev = f["wave_40b_evidence"]
        assert ev["seal_verified"] is True and ev["built"] is True and ev["causal_proof_passed"] is True and ev["real_data_backtested"] is False
        assert "Built is not live" in f["current_status_in_apex"] and f["building_blocks_absent"], f["frontier_id"]   # data/venue gaps remain
    cited = {m for p in gap["pillars"] for m in p["engine_modules"]}
    assert NEW_ENGINE_MODULES <= cited, sorted(NEW_ENGINE_MODULES - cited)
    served = {p["pillar_id"]: p["wave_40_41_snapshots_verified"] for p in gap["pillars"]}
    for pid in ("P01", "P02", "P03", "P06", "P07", "P08", "P09", "P10", "P11", "P12", "P13", "P14", "P15", "P16"):
        assert served[pid], pid
    assert {"P11": "prediction_weather_live_edge", "P12": "meme_m7_m10_expansion", "P14": "hl_kalman_statarb"}.items() <= {
        k: next((x for x in v if x in ("prediction_weather_live_edge", "meme_m7_m10_expansion", "hl_kalman_statarb")), None) for k, v in served.items()}.items()
    ml = gap["data_lake"]["ml_feature_store"]
    assert ml["domains_total"] == 20 and ml["domains_mapped"] == 18 and len(ml["feature_families"]) == 7
    assert sum(1 for d in gap["data_lake"]["domains"] if d["ml_feature_family"]) == 18


def test_gap_audit_drops_all_credit_for_a_tampered_or_missing_snapshot(capstone, tmp_path):
    state = tmp_path / "state"
    shutil.copytree(capstone["state"], state)
    p = state / "missed_frontiers_f01_f08.json"
    doc = json.loads(p.read_text(encoding="utf-8"))
    doc["summary"]["causal_proofs_passed"] = 99                                     # a hand edit that keeps the old seal
    p.write_text(json.dumps(doc), encoding="utf-8")
    (state / "hl_kalman_statarb.json").unlink()
    snap = EVGA.build_estate_verticals_gap_audit_snapshot(None, state, NOW_MS)
    assert snap["summary"]["frontiers_built_causal_proofed"] == 0 and snap["summary"]["frontier_engine_snapshots_sealed"] == 11
    assert all(f["coverage_status"] == "MISSED_UNBUILT_OPPORTUNITY" and f["build_progress_pct"] <= Decimal("25") for f in snap["missed_frontiers"])
    by = {e["key"]: e for e in snap["frontier_engine_snapshots"]}
    assert by["missed_frontiers_f01_f08"]["status"] == "unsealed" and by["hl_kalman_statarb"]["status"] == "absent"
    p14 = next(x for x in snap["pillars"] if x["pillar_id"] == "P14")
    assert "state/hl_kalman_statarb.json" in p14["state_evidence_missing"] and p14["wave_40_41_snapshots_verified"] == []


# ------------------------------------------------------------------------------------------ 4. data layer
def test_frontier_engines_summary_is_verified_viewer_safe_cached_and_fail_closed(capstone, tmp_path, monkeypatch):
    out = D.frontier_wave40_41_engines_summary(capstone["state"])
    assert out["schema"] == "apex.frontier_engines_v22_1.v1" and out["version"] == "26.10.1"
    assert out["engines_verified"] == out["engines_total"] == 13 and out["engines_tampered"] == out["engines_not_built"] == 0
    assert out["paper_shadow_only"] is True and out["live_order_capable"] is False and out["live_order_count"] == 0
    assert out["terminal_edition_visible"] is False and out["edition_scope"] == "prime_and_intafaced_only"
    assert [e["stage"] for e in out["engines"].values()] == list(range(27, 40))
    mm = out["intafaced_mm_desk"]
    # W65 R-101: the paper desk cannot verify entity linkage, so it never claims isolation (fail closed in the UI)
    assert mm["three_plane_isolated"] is False and mm["apex_holds_customer_funds"] is False and mm["customer_order_inputs"] is None
    # W66: the summary carries what the check returned so the desk can say NOT CHECKED instead of FAILED
    assert mm["isolation_status"] == "NOT_CHECKED"
    assert mm["isolation_checks"]["identifiers_distinct"] == "PASS" and mm["isolation_checks"]["venue_entity_linkage"] == "NOT_CHECKED"
    assert set(mm["isolation_checks"].values()) <= {"PASS", "NOT_CHECKED"} and "FAIL" not in mm["isolation_checks"].values()
    assert mm["hedge_router"]["active_venue_count"] == 14 and mm["hedge_router"]["guard_count"] == 2
    assert mm["hedge_router"]["drift_status"] == "PERMANENTLY_BLOCKED" and mm["hedge_router"]["mt5_status"] == "DEMO_ONLY"
    ik = out["zero_cap_hot_path"]["infra_kit"]
    assert (ik["solana_alt_legacy_tx_bytes"], ik["solana_alt_v0_tx_bytes"], ik["sui_gas_pool_n"]) == (1866, 758, 16)
    assert out["cross_desk_alpha_bridge"]["live_order_count"] == 0 and out["cross_desk_alpha_bridge"]["execution_label"] == "PAPER SHADOW · ZERO LIVE ORDERS"
    assert out["pillars_quant"]["mt5_demo"]["mt5_demo_only"] is True and out["pillars_quant"]["mt5_demo"]["promotion_claim"] == "NONE"
    assert out["structural_edges"]["missed_frontiers"]["causal_proofs_passed"] == 8
    wire = json.dumps(out)
    for leak in ("state/", ".json", "http", "0x", ":\\\\", "C:/", "Users"):
        assert leak not in wire, leak

    opened: list[str] = []
    real_open = io.open

    def spy(file, *args, **kwargs):
        opened.append(str(file))
        return real_open(file, *args, **kwargs)

    D.frontier_wave40_41_engines_summary(capstone["state"])
    monkeypatch.setattr(io, "open", spy)
    times = []
    for _ in range(15):
        t0 = time.perf_counter()
        D.frontier_wave40_41_engines_summary(capstone["state"])
        times.append(time.perf_counter() - t0)
    monkeypatch.setattr(io, "open", real_open)
    assert not [o for o in opened if str(capstone["state"]) in o], "a warm read opened a snapshot"
    assert statistics.median(times) < 0.025, times

    state = tmp_path / "state"
    shutil.copytree(capstone["state"], state)
    p = state / "cross_desk_alpha_bridge.json"
    doc = json.loads(p.read_text(encoding="utf-8"))
    doc["summary"]["live_actionable_count"] = 7
    p.write_text(json.dumps(doc), encoding="utf-8")
    (state / "detective_file_h1_h16.json").unlink()
    (state / "intafaced_mm_desk.json").write_text("{not json", encoding="utf-8")
    bad = D.frontier_wave40_41_engines_summary(state)
    assert bad["engines"]["cross_desk_alpha_bridge"]["status"] == "tampered" and bad["engines"]["cross_desk_alpha_bridge"]["summary"] == {}
    assert bad["engines"]["detective_file_h1_h16"]["status"] == "not_built"
    assert bad["engines"]["intafaced_mm_desk"]["status"] == "tampered"
    assert bad["engines_verified"] == 10 and bad["engines_tampered"] == 2 and bad["engines_not_built"] == 1
    assert "live_actionable_count" not in bad["cross_desk_alpha_bridge"] and bad["executive_strip"][0]["tone"] == "crit"


def test_overview_exposes_the_roll_up_with_zero_new_triage_noise_and_stays_fast(root, capstone):
    D.overview()
    before = D.overview()
    for name in FRONTIER_FILES | {B.PROVENANCE_FILE}:
        shutil.copy2(capstone["state"] / name, D.STATE / name)
    after = D.overview()
    assert after["frontier_engines_v22_1"]["engines_verified"] == 13
    assert set(before) | {"frontier_engines_v22_1"} == set(after)                 # additive: every existing key kept
    for key in ("status", "actionable_live_count", "stale_feed_count", "simulated_fixture_count"):
        assert before["alert_triage"].get(key) == after["alert_triage"].get(key), key
    names = json.dumps(after["alert_triage"])
    assert not any(f[:-5] in names for f in FRONTIER_FILES), "a research snapshot reached the alert triage"
    times = []
    for _ in range(7):
        t0 = time.perf_counter()
        D.overview()
        times.append(time.perf_counter() - t0)
    assert statistics.median(times) < 0.100, times


def test_depth_lifts_microstructure_to_the_top_level_and_keeps_analytics():
    A2._cache.pop("depth:BTC", None)
    A2._cache.pop("depth_reads", None)
    levels = [[{"px": str(97000 - i * 5), "sz": "1.5", "n": 2} for i in range(1, 25)],
              [{"px": str(97000 + i * 5), "sz": "1.5", "n": 2} for i in range(1, 25)]]
    res = A2.depth("BTC", post=lambda body: {"levels": levels})
    A2._cache.pop("depth:BTC", None)
    assert res["ok"] is True and "analytics" in res and "microstructure" in res["analytics"]
    assert res["microstructure"] == res["analytics"]["microstructure"] and res["microstructure"]["available"] is True


# ------------------------------------------------------------------------------------------ 5a. Node VM: floor, Edition 2 and the licensed guard
@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_floor_intafaced_desk_and_options_guard_render_escaped_and_edition_gated(capstone, tmp_path):
    fe = capstone["summary"]
    xss = '<img src=x onerror="alert(1)">'
    fx = copy.deepcopy(fe)
    fx["executive_strip"][0]["label"] = xss
    fx["cross_desk_alpha_bridge"]["top_actions"] = [{"queue": "SHADOW_MODEL", "tier": 1, "symbol": xss, "venue": xss, "direction": "LONG",
                                                     "net_edge_bp": "12.5", "evidence_class": "SIMULATED_FIXTURE"}]
    options = {"available": True, "underlying": "BTC", "venue": "deribit", "static_arbitrage": {"is_arbitrage_free": True}, "term_structure": [],
               "surface_grid": [], "skew_arb_signal": {}, "tail_hedge_plan": {"total_cost_usd": 4321.0, "portfolio_equity_usd": 765432.0,
                                                                          "realized_funding_surplus_usd": 55555.0, "net_carry_after_hedge_usd": 44444.0,
                                                                          "legs": [{"strike": 80000, "cost_usd": 4321.0}]}}
    out = _node(r"""
const W = load(["intel_workbench.js"]).ApexIntelWorkbench;
const S = load(["edition_studio.js"]).ApexEditionStudio;
const A = load(["arsenal_viz.js"]).ApexArsenal;
const fe = %s, fx = %s, op = %s;
out.version = [W.version, S.VERSION];
out.floor = W.renderFrontierCommandFloorHtml(fe, {});
out.floorOpen = W.renderFrontierCommandFloorHtml(fe, { openDrawers: ["floor-fusion"] });
out.floorX = W.renderFrontierCommandFloorHtml(fx, {});
out.floorViewer = W.renderFrontierCommandFloorHtml(fe, { viewer: true });
out.empty = W.renderFrontierCommandFloorHtml({}, {});
out.decks = ["alpha", "desks", "all"].map((l) => W.renderHomeUpgradeDeckHtml({}, { homeLens: l, frontierEngines: fe, edition: "prime" }));
out.pulse = W.renderHomeUpgradeDeckHtml({}, { homeLens: "pulse", frontierEngines: fe, edition: "prime" });
out.deckTerminal = W.renderHomeUpgradeDeckHtml({ frontier_engines_v22_1: fe }, { homeLens: "alpha", frontierEngines: fe, edition: "terminal" });
out.deckNoOpt = W.renderHomeUpgradeDeckHtml({ frontier_engines_v22_1: fe }, { homeLens: "alpha" });
out.mm = S.renderIntafacedDeskHtml({ frontier_engines_v22_1: fe }, {});
out.mmMissing = S.renderIntafacedDeskHtml({}, {});
out.mmTampered = S.renderIntafacedDeskHtml({ frontier_engines_v22_1: { intafaced_mm_desk: { status: "tampered" } } }, {});
out.mmViewer = S.renderIntafacedDeskHtml({ frontier_engines_v22_1: fe }, { viewer: true });
const iso = (patch) => { const f = JSON.parse(JSON.stringify(fe)); Object.assign(f.intafaced_mm_desk, patch); return S.renderIntafacedDeskHtml({ frontier_engines_v22_1: f }, {}); };
out.mmBreach = iso({ isolation_status: "BREACH" });
out.mmCheckFail = iso({ isolation_checks: Object.assign({}, fe.intafaced_mm_desk.isolation_checks, { venue_entity_linkage: "FAIL" }) });
out.mmFunds = iso({ apex_holds_customer_funds: true });
out.mmVerified = iso({ three_plane_isolated: true, isolation_status: "ISOLATED", isolation_checks: { identifiers_distinct: "PASS", venue_entity_linkage: "PASS" } });
out.mmClaimOnly = iso({ three_plane_isolated: true, isolation_status: "NOT_CHECKED" });
out.mmNoStatus = iso({ isolation_status: null, isolation_checks: {} });
out.mmBadCheck = iso({ isolation_checks: { "<img src=x>": "PASS", venue_entity_linkage: "MAYBE" } });
out.licensed = ["overview", "algos", "costs", "research"].map((t) => S.renderLicensedTerminalHtml({ frontier_engines_v22_1: fe, usd_rate_map: null, stream: {} }, { tab: t }));
out.optLicensed = A.renderOptionsView(op, { licensed: true });
out.optTerminal = A.renderOptionsView(op, { edition: "terminal" });
out.optOwner = A.renderOptionsView(op, {});
""" % (json.dumps(fe), json.dumps(fx), json.dumps(options)), tmp_path)
    assert out["version"] == ["26.10.1", "26.10.1"]
    floor = out["floor"]
    assert 'data-fos-frontier-floor="1"' in floor and 'data-fos-floor-version="26.10.1"' in floor and "13/13 engines sealed" in floor
    # Wave 42-F added the fifth (public recorder) drawer, Wave 46-C the sixth (Wave 43-46 snapshots); all six stay closed on first open
    assert floor.count('<details class="fos-deep-drawer" data-fos-drawer="floor-') == 6 and " open>" not in floor
    assert 'data-fos-drawer="floor-fusion" open>' in out["floorOpen"]
    for text in ("PAPER SHADOW · ZERO LIVE ORDERS", "Cross-Desk Alpha Fusion Queue (40-J)", "Structural Edges · H1-H16 · F01-F08",
                 "Zero-Cap Flash-Loan · Shizu-Plus · 10-Bot Hot-Path (41-C)", "Pillars P11 / P12 / P14", "1866→758 B", "N=16", "DEMO_ONLY",
                 "NO REAL-DATA OOS", "not measured in this snapshot"):
        assert text in floor, text
    assert "state/" not in floor and ".json" not in floor
    assert "<img" not in out["floorX"] and "&lt;img" in out["floorX"]
    assert "Ranked actions are an owner view." in out["floorViewer"] and "Ranked actions</b>" not in out["floorViewer"]
    assert "NOT BUILT · RUN FULL REFRESH" in out["empty"] and "0/13 engines sealed" in out["empty"]
    assert all('data-fos-frontier-floor="1"' in d for d in out["decks"])
    for html in (out["pulse"], out["deckTerminal"], out["deckNoOpt"]):
        assert "data-fos-frontier-floor" not in html
    mm = out["mm"]
    for text in ('data-fos-mm-live="1"', "ISOLATION NOT CHECKED", "DRIFT HARD-BLOCKED", "MT5 DEMO_ONLY", "14 active · 2 guards",
                 "PAPER SHADOW · ZERO LIVE ORDERS", "R1 idle margin yield", 'data-fos-iso-state="NOT_CHECKED"', 'data-fos-iso-checks="1"',
                 '<span class="fos-pill is-ok">IDENTIFIERS DISTINCT · PASS</span>',
                 '<span class="fos-pill is-warn">VENUE ENTITY LINKAGE · NOT CHECKED</span>'):
        assert text in mm, text
    assert "THREE-PLANE ISOLATED · VERIFIED" not in mm and 'data-fos-isolation="1"' in mm   # W65 R-101: never from constants
    # W66: NOT_CHECKED is amber, never the red FAILED pill and never a breach banner
    assert "ISOLATION CHECK FAILED" not in mm and "is-breach" not in mm and "VERIFIED BY DESIGN" not in mm
    for key in ("mmBreach", "mmCheckFail", "mmFunds"):                           # red only when a check actually failed
        assert "is-breach" in out[key] and "ISOLATION CHECK FAILED · QUOTING MUST STAY OFF" in out[key], key
        assert 'data-fos-iso-state="FAILED"' in out[key] and "ISOLATION NOT CHECKED" not in out[key], key
    assert '<span class="fos-pill is-crit">VENUE ENTITY LINKAGE · FAIL</span>' in out["mmCheckFail"]
    assert 'data-fos-iso-state="VERIFIED"' in out["mmVerified"] and "THREE-PLANE ISOLATED · VERIFIED" in out["mmVerified"]
    for key in ("mmClaimOnly", "mmNoStatus"):                                    # a bare flag or a missing status never verifies
        assert 'data-fos-iso-state="NOT_CHECKED"' in out[key] and "THREE-PLANE ISOLATED · VERIFIED" not in out[key], key
        assert "ISOLATION CHECK FAILED" not in out[key], key
    assert 'data-fos-iso-checks="1"' not in out["mmNoStatus"]
    bad = out["mmBadCheck"]                                                      # unknown values dropped, names escaped
    assert "MAYBE" not in bad and "<img" not in bad and "&lt;IMG SRC=X&gt; · PASS" in bad
    assert 'data-fos-mm-live="0"' in out["mmMissing"] and "AWAITING SEALED DESK SNAPSHOT" in out["mmMissing"]
    assert "SNAPSHOT FAILED ITS SEAL · HIDDEN" in out["mmTampered"] and "data-fos-mm-live" not in out["mmViewer"]
    for html in out["licensed"]:
        for leak in TERMINAL_LEAKS:
            assert leak not in html, leak
    for html in (out["optLicensed"], out["optTerminal"]):
        assert "crash-ladder" not in html and "765,432" not in html and "55,555" not in html and "Tail-Hedge" not in html
    assert 'data-ar-opt-section="crash-ladder"' in out["optOwner"] and "765,432" in out["optOwner"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_app_js_wiring_for_instrument_header_cockpit_strip_options_and_edition_payloads():
    src = (V2 / "app.js").read_text(encoding="utf-8")
    assert "function isLicensed() { return UI.edition === \"terminal\"; }" in src
    assert "if (isLicensed()) return null;" in src                                # TERMINAL never receives the roll-up
    assert "frontier_engines_v22_1: frontierEnginesForEdition() };" in src and "frontierEngines: frontierEnginesForEdition()," in src
    assert "const opOpts = { theme: UI.themeId, licensed: isLicensed(), viewer: VIEWER || isLicensed() };" in src
    assert src.count("instrumentHeaderHtml(c)") == 3 and "window.ApexWidgets.renderInstrumentHeader(" in src
    assert "window.ApexCockpit.renderCockpitStrip(" in src and "briefCardHtml(false, { strip: !ckStrip })" in src
    lic = src[src.index("function licensedPayload(o) {"):src.index("function liveSnap() {")]
    assert "frontier" not in lic                                                   # the licensed payload is unchanged (Wave 40-E)


# ------------------------------------------------------------------------------------------ 5b. headless Chromium behind the CSP
def _overview_with(fe: dict) -> dict:
    ov = _overview()
    ov["frontier_engines_v22_1"] = fe
    return ov


def _view_text(page) -> str:
    page.wait_for_function("() => document.querySelector('#view') && document.querySelector('#view').children.length > 0", timeout=15000)
    time.sleep(0.4)
    return page.locator("#view").inner_text()


def _prime_flow(page, url: str, label: str) -> None:
    _go(page, url, "#/home/overview")
    page.wait_for_selector('[data-fos-frontier-floor="1"]', state="visible", timeout=20000)
    assert page.locator("#brand-edition").text_content().startswith("APEX PRIME · v26.10.1")
    assert page.get_attribute('[data-fos-frontier-floor="1"]', "data-fos-floor-version") == "26.10.1"
    page.wait_for_function("() => /13\\/13/.test((document.querySelector('[data-fos-floor-strip=\"1\"]') || {}).innerText || '')", timeout=15000)
    assert page.locator('[data-fos-frontier-floor="1"] details[open]').count() == 0             # compact first open
    page.locator('[data-fos-drawer="floor-fusion"] > summary').click()
    page.wait_for_selector('[data-fos-floor-kpi="fusion-live"]', state="visible", timeout=5000)
    assert "PAPER SHADOW · ZERO LIVE ORDERS" in page.locator('[data-fos-frontier-floor="1"]').inner_text()
    _no_overflow(page, f"{label} prime home")
    _go(page, url, "#/terminal")
    page.wait_for_selector('[data-fos-strip="instrument"]', state="visible", timeout=15000)
    assert "btc instrument" in page.locator('[data-fos-strip="instrument"]').inner_text().lower()
    _no_overflow(page, f"{label} prime terminal")
    _go(page, url, "#/home/cockpit")
    page.wait_for_selector('[data-fos-cockpit-strip-row="1"] [data-fos-strip="cockpit"]', state="visible", timeout=15000)
    assert page.locator('[data-fos-strip="cockpit"]').count() == 1                               # one strip, never stacked
    _no_overflow(page, f"{label} prime cockpit")


def _intafaced_flow(page, url: str, label: str) -> None:
    _go(page, url, "#/intafaced")
    page.wait_for_selector('[data-fos-mm-live="1"]', state="visible", timeout=20000)
    assert page.evaluate("() => document.body.dataset.edition") == "intafaced"
    txt = page.locator('[data-fos-mm-live="1"]').inner_text()
    for text in ("ISOLATION NOT CHECKED", "DRIFT HARD-BLOCKED", "MT5 DEMO_ONLY", "14 active · 2 guards", "VENUE ENTITY LINKAGE · NOT CHECKED"):
        assert text in txt, (label, text)
    assert "THREE-PLANE ISOLATED · VERIFIED" not in txt, label                 # W65 R-101
    assert "ISOLATION CHECK FAILED" not in txt, label                          # W66: NOT_CHECKED is not a failure
    assert page.locator('[data-fos-mm-quotes="1"] tbody tr').count() >= 1
    _no_overflow(page, f"{label} intafaced desk")


def _terminal_flow(page, stub: _Stub, url: str, label: str) -> None:
    stub.requests.clear()
    _go(page, url, "#/licensed")
    page.wait_for_selector('[data-fos-ip-firewall="1"]', state="visible", timeout=20000)
    assert page.evaluate("() => document.body.dataset.edition") == "terminal"
    for route in ("#/licensed", "#/licensed/algos", "#/licensed/costs", "#/terminal", "#/markets/options", "#/strategies/research"):
        _go(page, url, route)
        txt = _view_text(page)
        html = page.locator("#view").inner_html()
        for leak in TERMINAL_LEAKS:
            assert leak not in txt and leak not in html, (label, route, leak)
        assert page.locator("#view [data-act]").count() == 0, route
        _no_overflow(page, f"{label} terminal {route}")
    _go(page, url, "#/terminal")
    page.wait_for_selector('[data-fos-strip="instrument"]', state="visible", timeout=15000)       # the public header is licensed too
    body = page.evaluate("() => document.body.innerText")
    assert "Frontier Command Floor" not in body and "MM Desk Telemetry" not in body
    bad = sorted({p for p in stub.requests if p.startswith(TERMINAL_FORBIDDEN_API)})
    assert bad == [], (label, bad)


def test_playwright_v22_1_three_editions_desktop_and_mobile_behind_csp(capstone):
    pw = pytest.importorskip("playwright.sync_api")
    stub = _Stub()
    stub.overview = _overview_with(capstone["summary"])
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for label, vp in (("desktop", {"width": 1440, "height": 900}), ("mobile", {"width": 390, "height": 844})):
                    stub.role, stub.quiet = "owner", False
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('prime'));")
                    _prime_flow(page, stub.url, label)
                    assert errors == [], f"{label} prime: {errors}"
                    ctx.close()

                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('intafaced'));")
                    _intafaced_flow(page, stub.url, label)
                    assert errors == [], f"{label} intafaced: {errors}"
                    ctx.close()

                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('terminal'));")
                    _terminal_flow(page, stub, stub.url, label)
                    assert errors == [], f"{label} terminal: {errors}"
                    ctx.close()
            finally:
                browser.close()
    finally:
        stub.close()


# ------------------------------------------------------------------------------------------ 6. repo gates
def test_security_audit_7_of_7_and_no_findings():
    report = SA.run_audit(ROOT)
    assert report["ok"] is True, report["critical_violations"][:5]
    assert len(report["checks"]) == 7 and all(c["passed"] for c in report["checks"].values()), report["checks"]
    assert len(report["findings"]) == 0


def test_lane_guard_every_capstone_file_is_lane_a():
    verdict = LG.evaluate_paths(CHANGED_FILES)
    assert verdict["verdict"] == "PASS_LANE_A", verdict
    assert verdict["lane_b_files"] == []
