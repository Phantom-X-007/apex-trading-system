"""Wave 46-C (Pure Lane A): the v22.3.0 / ``apex-shell-v22-3`` final unified launch capstone.

Proves, offline (no network, no key, no order):
  1. lockstep version      ``version.py``, ``sw.js``, every versioned V2 module, the 51-stage refresh banner, the auditor (46-C) and data;
  2. 51-stage refresh      ``--offline-only`` runs 51/51 with zero isolated errors and zero network calls: Stages 44-51 seal the 8
                           Wave 43-46 snapshots (Stage 44, the G1/G3 public recorder, is an honest SKIPPED_OFFLINE_ONLY row with an
                           offline dry run); every file passes its module's own verifier AND the canonical seal when read back from
                           disk; their provenance rows are ``stale_alert_eligible: false`` and survive a fast merge; Stage 44 live
                           (through the Wave 43-A fixtures, no socket) seals, appends its tape and degrades honestly; a failing or
                           unverifiable lab writes nothing and keeps the last sealed file;
  3. Solana seal           ``solana_speed_stack.json`` is sealed by ``content_sha256`` (the aggregator's field), verified after
                           every full refresh, and the Wave 46-B ledger now loads it (its refusal was the seal-field mismatch);
  4. Strategy Tab          the Stage 19 ledger is re-sealed after Stage 51 and loads every fresh snapshot; ``data.py`` keeps every
                           Wave 46-B provenance tag and up to 32 verdicts (two unreadable keys add up under OTHER);
  5. write_atomic          ``scripts/run_portfolio_multi_exec.write_atomic`` retries transient Windows reader contention through
                           ``apex.fsutil.replace_retry`` (the refresh uses the same writer);
  6. honest audit          ``estate_verticals_gap_auditor`` 22.3.0 / 46-C credits a Wave 43-46 seal only for what it proves (a
                           synthetic lab is plumbing, a real-data lab that found nothing is a recorded failure, never a grade) and
                           counts the 5 Wave 44-A gates as wired only when their runners import them;
  7. data + owner-only     ``overview()["frontier_engines_v22_1"]["wave43_46_snapshots"]`` is verified, viewer-safe, cached and
                           fail-closed with zero triage noise; the sealed launch manifest reaches only the owner, inside
                           ``live_launch_hub``, and is dropped for viewers and APEX TERMINAL (403 over HTTP for a licensed seat);
  8. UI                    Node VM (the launch card reads the hub manifest: 22 families, 11 bots, 18/18 lock; the Floor's sixth
                           drawer, escaped, closed, edition gated) and headless Chromium behind the production CSP at 1440x900 and
                           390x844 across APEX PRIME / INTAFACED / TERMINAL: zero overflow, zero console errors, zero failed requests;
  9. gates                 CI Lock #3 covers Waves 44-46 and the launcher MJS, docs, security audit 7/7 and a Lane A diff.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import html
import importlib
import inspect
import io
import json
import os
import re
import shutil
import statistics
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from apex import estate_verticals_gap_auditor as EVGA
from apex import fsutil
from apex import live_public_recorders_frontier as F
from apex import security_audit as SA
from apex import strategy_performance_ledger as SPL
from apex.app import apex2_data as A2
from apex.app import data as D
from apex.app import server as S
from apex.app import version as V
from apex.ground_truth import g1_g3_public_recorders as G13
from scripts import check_lane_guard as LG
from scripts import refresh_all_intel as B
from scripts import refresh_live_master_app as RLM
from scripts import run_ci_lock3_wave17_43_gate as GATE
from scripts import run_portfolio_multi_exec as RPME
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401  (fixtures)
from tests.test_wave40e_frontend_firewall_and_perf import _PRELUDE, _go, _no_overflow
from tests.test_wave42f_v22_2_final_capstone import TERMINAL_LEAKS, _ctx, _intafaced_flow, _overview_with, _terminal_flow, _WireStub
from tests.test_wave43a_g1_g3_public_recorders import DAY, HOUR, NOW as G_NOW, _make_stac_fc, _mock_ercot_json

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "apex" / "app" / "static"
V2 = STATIC / "v2"
NODE = shutil.which("node")
NOW_MS = 1_796_100_000_000
W46_KEYS = ("g1_g3_ground_truth_live", "coupled_alpha_discovery_lab", "shadow_wallet_runners", "p02_intraday_1h_grid",
            "p14_hl_maker_residual", "p05_unified_event_book", "master_couplings_real_data_lab", "tomorrow_launch_manifest")
SEALED_OFFLINE = W46_KEYS[1:]
LABS = ("coupled_alpha_discovery_lab", "p02_intraday_1h_grid", "p14_hl_maker_residual", "p05_unified_event_book",
        "master_couplings_real_data_lab")
VERIFIERS = {row[1]: getattr(importlib.import_module(row[2]), row[5]) for row in RLM.WAVE43_46_STAGES}
GATES_44A = ("evm_hidden_edges_bot/revm_multibuilder_gate.mjs", "univ4_fluid_bot/hook_safety_and_oev_gate.mjs",
             "oracle_rebase_bot/pendle_pyth_latency_gate.mjs", "pga_gas_optimizer/flashblocks_timeboost_calibrator.mjs")
# What the licensed APEX TERMINAL edition must never draw, extended with the Wave 43-46 drawer and the launch manifest.
TERMINAL_LEAKS_46C = TERMINAL_LEAKS + ("Wave 43-46", "floor-wave43-46", "tomorrow_launch", "Tomorrow launch summary",
                                       "LAUNCH PROMOTION MATRIX", "SYNTHETIC PLUMBING")

CHANGED_FILES = (
    "apex/app/apex2_data.py", "apex/app/data.py", "apex/app/version.py", "apex/app/static/sw.js",
    "apex/app/static/v2/alert_triage.js", "apex/app/static/v2/edition_studio.js", "apex/app/static/v2/frontier_os.css",
    "apex/app/static/v2/frontier_viz.js", "apex/app/static/v2/intel_workbench.js", "apex/estate_verticals_gap_auditor.py",
    "apex/strategy_performance_ledger.py", "scripts/refresh_live_master_app.py", "scripts/run_portfolio_multi_exec.py",
    "scripts/run_ci_lock3_wave17_43_gate.py", "deploy/COMMERCIAL_TERMINAL_DEPLOYMENT.md", "deploy/README.md", "docs/AGENT_HANDOFF.md",
    "docs/archive/AGENT_HANDOFF_WAVES17_42_2026-12-01.md",
    "tests/test_wave46c_v22_3_unified_launch_capstone.py", "tests/test_wave42f_v22_2_final_capstone.py",
    "tests/test_wave41f_v22_1_end_to_end_capstone.py", "tests/test_wave35a_estate_verticals_gap_auditor.py",
    "tests/test_app_sentinel_hud.py", "tests/test_frontier_v19_live.py", "tests/test_frontier_v20_unified_launch.py",
    "tests/test_v21_10_solana_speed_stack_terminal.py", "tests/test_v21_8_zero_cap_warroom.py", "tests/test_v21_9_master_strategy_terminal.py",
    "tests/test_wave20_uncapped_and_v18_ui.py", "tests/test_wave27_live_master_app_wiring.py",
    "tests/test_wave30d_v21_12_neural_mesh_terminal.py", "tests/test_wave33a_v21_13_home_dashboard.py",
    "tests/test_wave33e_v21_14_executive_clarity_and_organizer.py", "tests/test_wave35d_v21_15_max_profit_golive_dashboard.py",
    "tests/test_wave38c_v21_16_pre_account_14venues_dashboard.py", "tests/test_wave39b_frontier_editions_and_design.py",
    "tests/test_wave39c_v22_frontier_os_e2e.py", "tests/test_wave39e_executive_lens_and_stale_cleanup.py",
    "tests/test_wave40e_frontend_firewall_and_perf.py", "tests/test_wave45a_rust_bridge_shadows_sw.py",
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
    """A hand edit that recomputes the canonical seal (SHA-256 over the sorted, compact ASCII body)."""
    body = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")).hexdigest()
    return {**body, "snapshot_sha256": digest}


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _node(body: str, tmp_path: Path) -> Any:
    if NODE is None:
        pytest.skip("node is not installed")
    script = tmp_path / "w46c_vm.js"
    script.write_text((_PRELUDE % json.dumps(str(V2))) + body + "\nprocess.stdout.write(JSON.stringify(out));\n", encoding="utf-8")
    r = subprocess.run([NODE, str(script)], capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert r.returncode == 0, r.stderr[-4000:]
    return json.loads(r.stdout)


def _top_level_imports(path: Path) -> set[str]:
    top: set[str] = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Import):
            top.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top.update({node.module} | {f"{node.module}.{a.name}" for a in node.names})
    return top


# ------------------------------------------------------------------------------------------ fixtures
@pytest.fixture(scope="module")
def capstone(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """All 51 stages once, offline, into an isolated state directory; every public transport is a tripwire."""
    state = tmp_path_factory.mktemp("w46c_state")
    calls: list[str] = []

    def tripwire(*args: Any, **kwargs: Any) -> Any:
        calls.append(str(args[:1]))
        raise AssertionError("an offline refresh used a public transport")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(F, "default_frontier_public_transport", tripwire)
        mp.setattr(RLM.recorders, "default_public_transport", tripwire)
        mp.setattr(G13, "default_g1_g3_transport", tripwire)
        report = RLM.run_live_master_refresh(state_dir=state, repo_root=ROOT, offline_only=True, now_ms=NOW_MS, run_solana_bench=False,
                                             skip_subprocesses=True)
    return {"state": state, "report": report, "transport_calls": calls, "summary": D.frontier_wave40_41_engines_summary(state)}


@pytest.fixture(scope="module")
def manifest_base(capstone, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A repo-shaped folder holding only the sealed Stage 51 manifest (what apex2_data reads for the owner)."""
    base = tmp_path_factory.mktemp("w46c_base")
    (base / "state").mkdir()
    shutil.copy2(capstone["state"] / "tomorrow_launch_manifest.json", base / "state" / "tomorrow_launch_manifest.json")
    return base


# ------------------------------------------------------------------------------------------ 1. lockstep version
def test_lockstep_v22_3_0_across_version_shell_modules_banner_auditor_and_data():
    assert V.VERSION == "26.10.1" and V.SHELL == "apex-shell-v26-10-1"
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert 'const SHELL = "apex-shell-v26-10-1";' in sw and "apex-shell-v22-2" not in sw
    for name in ("intel_workbench.js", "edition_studio.js", "alert_triage.js"):
        assert 'const VERSION = "26.10.1";' in (V2 / name).read_text(encoding="utf-8"), name
    assert 'version: "26.10.1",' in (V2 / "frontier_viz.js").read_text(encoding="utf-8")
    assert "v26.10.1" in (V2 / "frontier_os.css").read_text(encoding="utf-8").splitlines()[0]
    src = Path(RLM.__file__).read_text(encoding="utf-8")
    assert RLM.CONTROL_CENTER_VERSION == "26.10.1" and "(51 stages)" in src and "Wave 46-C" in src
    assert EVGA.TARGET_CONTROL_CENTER_VERSION == "26.10.1" and EVGA.CAPSTONE_WAVE == "46-C"
    assert D.FRONTIER_ENGINES_V22_1_VERSION == "26.10.1" and D.WAVE43_46_SNAPSHOTS_SCHEMA == "apex.wave43_46_snapshots_v22_3.v1"
    for path in (ROOT / "apex" / "app" / "version.py", STATIC / "sw.js"):
        text = path.read_text(encoding="utf-8")
        assert "22.2.0" not in text and "apex-shell-v22-2" not in text, path.name
    for path in sorted(V2.glob("*.js")):
        assert not re.search(r'(?:const VERSION = |version: )"22\.2\.0"', path.read_text(encoding="utf-8")), path.name


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("path", [STATIC / "sw.js"] + sorted(V2.glob("*.js")) + [ROOT / "deploy" / "tomorrow_golive_launch.mjs"],
                         ids=lambda p: p.name)
def test_node_check_every_shipped_script_and_the_launcher(path: Path):
    r = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr


# ------------------------------------------------------------------------------------------ 2. the 51-stage refresh
def test_stage_table_44_to_51_is_lazy_and_ordered_before_the_ledger_reseal_and_the_audit():
    assert RLM.CORE_STAGES_TOTAL == 26 and RLM.STAGES_TOTAL == 51
    assert [r[0] for r in RLM.WAVE43_46_STAGES] == list(range(44, 52))
    assert tuple(r[1] for r in RLM.WAVE43_46_STAGES) == W46_KEYS
    assert RLM.WAVE43_46_FILES == {k: f"{k}.json" for k in W46_KEYS}
    for _stage, _name, mod, builder, schema, verifier, cls, served in RLM.WAVE43_46_STAGES:
        module = importlib.import_module(mod)
        assert callable(getattr(module, builder)) and callable(getattr(module, verifier)) and module.SCHEMA == schema, mod
        assert cls in ("LIVE_PUBLIC_RECORDER", "RESEARCH_VERDICT", "DESK_SNAPSHOT") and served and all(p.startswith("P") for p in served)
    top = _top_level_imports(Path(RLM.__file__))
    assert not top & {r[2] for r in RLM.WAVE43_46_STAGES}, "Stages 44-51 import their modules lazily"
    fast = inspect.getsource(RLM.run_fast_public_refresh) + inspect.getsource(RLM._publish_fast_refresh)
    for marker in ("WAVE43_46", "run_wave43_46_snapshot_stage", "run_g1_g3_ground_truth_stage", "strategy_tab_reseal"):
        assert marker not in fast, marker
    main = inspect.getsource(RLM.run_live_master_refresh)
    order = [main.index(s) for s in (
        "perf_ledger_doc = build_strategy_performance_ledger_live(", "zero_cap_golive_doc = build_zero_collateral_golive_live(",
        "run_frontier_public_recorder_stage(", "run_g1_g3_ground_truth_stage(", "run_wave43_46_snapshot_stage(",
        "resealed = build_strategy_performance_ledger_live(", "gap_audit_doc = build_estate_verticals_gap_audit_live(")]
    assert order == sorted(order), order
    assert "**WAVE43_46_FILES" in inspect.getsource(RLM._merge_provenance_sidecar)


def test_offline_refresh_runs_51_of_51_with_zero_network_and_every_new_seal_valid(capstone):
    state, rep = capstone["state"], capstone["report"]
    assert capstone["transport_calls"] == []
    assert rep["stages_completed"] == rep["stages_total"] == 51 and rep["control_center_version"] == "26.10.1"
    assert {k: v for k, v in rep["isolated_errors"].items() if v != "BENCH_SKIPPED"} == {}
    assert rep["paper_shadow_only"] is True and rep["live_order_capable"] is False and not (state / "mainnet" / "ARMED").exists()
    w = rep["wave43_46_snapshots_v22_3"]
    assert w["stages_total"] == w["stages_completed"] == 8 and w["sealed_verified"] == 7 and w["skipped_offline_only"] == 1
    assert w["preserved_last_valid"] == w["failed_or_degraded"] == 0 and w["snapshots_sealed_on_disk"] == 7
    assert w["network_calls_made"] == 0 and w["stale_alert_eligible"] is False and w["live_order_capable"] is False
    assert [r["stage"] for r in w["snapshots"].values()] == list(range(44, 52))
    g = w["snapshots"]["g1_g3_ground_truth_live"]
    assert g["status"] == "SKIPPED_OFFLINE_ONLY" and g["mode"] == "offline_only" and g["network_calls_made"] == 0
    assert g["snapshot_on_disk"] == "absent" and g["tape"] == "recorders/g1_g3_ground_truth.jsonl" and g["serves"] == ["P12"]
    assert g["offline_dry_run"] == {"status": "OFFLINE_CATALOG_ONLY", "valid": True, "site_count": 24, "causal_proof_passed": True}
    assert not (state / "g1_g3_ground_truth_live.json").exists()
    for name in SEALED_OFFLINE:
        row = w["snapshots"][name]
        assert row["status"] == "SEALED_VERIFIED" and row["snapshot_on_disk"] == "sealed" and row["stale_alert_eligible"] is False, name
        assert row["data_origin"] == "offline_sample" and row["live_public_feed"] is False and row["network_calls_made"] == 0, name
        doc = _load(state / f"{name}.json")
        assert VERIFIERS[name](doc) is True and RLM.frontier_snapshot_seal_ok(doc) and RLM.wave43_46_snapshot_ok(name, doc), name
        assert doc["snapshot_sha256"][:12] == row["sha12"] and not _has_float(doc), name
    for lab in LABS:
        assert w["snapshots"][lab]["declared_data_origin"] == "SYNTHETIC_FALLBACK", lab
    man = _load(state / "tomorrow_launch_manifest.json")
    assert man["summary"]["family_count"] == 22 and man["summary"]["zero_collateral_bot_count"] == 11
    assert man["zero_collateral_launch_fleet"]["launch_lock"]["locked_file_count"] == 18
    assert man["summary"]["all_live_paths_currently_disarmed"] is True
    assert not (state / "__offline_no_data__").exists() and not list(state.rglob("*.jsonl"))


def test_stage_44_51_provenance_never_alerts_and_survives_a_fast_merge(capstone, tmp_path, monkeypatch):
    state = capstone["state"]
    side = _load(state / B.PROVENANCE_FILE)
    body = {k: v for k, v in side.items() if k != "snapshot_sha256"}
    assert side["snapshot_sha256"] == B._text_sha256(RLM.canonical_json(body))
    for stage, name in zip(range(44, 52), W46_KEYS):
        row = side["feeds"][name]
        assert row["file"] == f"{name}.json" and row["stage"] == stage and row["stale_alert_eligible"] is False, name
        assert row["live_public_feed"] is False and row["refresh_mode"] == "offline_only", name
        if name == "g1_g3_ground_truth_live":
            assert row["sealed"] is False and row["wire_sha256"] is None and row["origin"] == "offline_sample"
        else:
            assert row["sealed"] is True and row["wire_sha256"] == hashlib.sha256((state / f"{name}.json").read_bytes()).hexdigest(), name
    assert not set(D._load_snapshot_provenance(state)) & set(W46_KEYS)                      # never an alert-triage input
    copy_state = tmp_path / "state"
    shutil.copytree(state, copy_state)

    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the fast public path must not run a Stage 44-51 builder")

    for fn in ("run_wave43_46_snapshot_stage", "run_g1_g3_ground_truth_stage", "run_frontier_public_recorder_stage",
               "build_wave43_46_snapshot_live"):
        monkeypatch.setattr(RLM, fn, boom)
    monkeypatch.setattr(RLM, "_refresh_public_institutional_feeds", lambda s, o, e: None)
    monkeypatch.setattr(RLM, "_refresh_live_master_recorders", lambda s, o, e, **k: {})
    rep = RLM.run_fast_public_refresh(state_dir=copy_state, now_ms=NOW_MS + 60_000,
                                      venue_transport=RLM._build_offline_venue_transport(NOW_MS))
    assert rep["mode"] == "fast_public_only"
    after = _load(copy_state / B.PROVENANCE_FILE)
    assert {k: after["feeds"][k] for k in W46_KEYS} == {k: side["feeds"][k] for k in W46_KEYS}


def _g13_fixture(calls: list[str]):
    def transport(url: str, params: Any, timeout_s: float) -> Any:
        calls.append(url)
        if url == G13.PLANETARY_COMPUTER_STAC_SEARCH_URL:
            return _make_stac_fc(scene_id="LC09_W46C", acq_ts_ms=G_NOW - DAY, pub_ts_ms=G_NOW - HOUR)
        return _mock_ercot_json(G_NOW)
    return transport


def test_stage_44_live_seals_verifies_appends_its_tape_and_degrades_honestly(tmp_path):
    state, data = tmp_path / "state", tmp_path / "data"
    state.mkdir()
    data.mkdir()
    path = state / "g1_g3_ground_truth_live.json"
    calls: list[str] = []
    row, prov, err = RLM.run_g1_g3_ground_truth_stage(state_dir=state, data_dir=data, now_ms=G_NOW, timeout_s=8.0,
                                                      transport=_g13_fixture(calls), offline=False)
    assert err is None and row["status"] == "SEALED_VERIFIED" and row["run_status"] == "OK" and row["mode"] == "live_public"
    assert row["network_calls_made"] == len(calls) == len(G13.G1_AI_DATACENTER_SITES) + 1
    assert row["tape_appended_count"] == 1 and row["tape_configured"] is True and row["stale_alert_eligible"] is False
    doc = _load(path)
    assert G13.verify_g1_g3_snapshot(doc) and RLM.frontier_snapshot_seal_ok(doc) and RLM.wave43_46_snapshot_ok("g1_g3_ground_truth_live", doc)
    assert doc["data_origin"] == "live_public" and doc["snapshot_sha256"][:12] == row["sha12"]
    assert prov["sealed"] is True and prov["origin"] == "live_public" and prov["live_public_feed"] is True
    assert prov["wire_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest() and prov["stale_alert_eligible"] is False
    assert len((data / "recorders" / "g1_g3_ground_truth.jsonl").read_text(encoding="utf-8").splitlines()) == 1
    before = path.read_bytes()

    def down(url: str, params: Any, timeout_s: float) -> Any:
        raise TimeoutError("simulated outage")

    row2, prov2, err2 = RLM.run_g1_g3_ground_truth_stage(state_dir=state, data_dir=data, now_ms=G_NOW + 60_000, timeout_s=8.0,
                                                         transport=down, offline=False)
    assert row2["status"] == "PRESERVED_LAST_VALID" and err2.startswith("PRESERVED_LAST_VALID") and path.read_bytes() == before
    assert row2["tape_appended_count"] == 0 and prov2["sealed"] is True
    row3, prov3, err3 = RLM.run_g1_g3_ground_truth_stage(state_dir=state, data_dir=data, now_ms=G_NOW, timeout_s=8.0, transport=None,
                                                         offline=True)
    assert err3 is None and row3["status"] == "SKIPPED_OFFLINE_ONLY" and row3["snapshot_on_disk"] == "sealed" and row3["network_calls_made"] == 0
    assert prov3["sealed"] is True and prov3["origin"] == "live_public" and path.read_bytes() == before
    ent = EVGA.load_wave43_46_snapshots(state)["g1_g3_ground_truth_live"]
    assert ent["seal_verified"] and ent["credited"] and ent["credit_basis"] == "LIVE_PUBLIC_RECORDING" and ent["pillars"] == ["P12"]
    rollup = D.frontier_wave40_41_engines_summary(state)["wave43_46_snapshots"]["g1_g3_ground_truth"]
    assert rollup["status"] == "verified" and rollup["evidence_basis"] == "LIVE_PUBLIC_RECORDING" and rollup["site_count"] == 24


def test_a_failing_or_unverifiable_lab_writes_nothing_and_keeps_the_last_sealed_file(capstone, tmp_path, monkeypatch):
    state = tmp_path / "state"
    shutil.copytree(capstone["state"], state)
    path = state / "p05_unified_event_book.json"
    before = path.read_bytes()
    module = importlib.import_module("apex.p05_unified_event_book")
    real = module.build_p05_unified_event_book_snapshot
    kwargs = dict(state_dir=state, data_dir=state / "__none__", repo_root=ROOT, now_ms=NOW_MS, offline_only=True)

    def broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("lab crashed")

    monkeypatch.setattr(module, "build_p05_unified_event_book_snapshot", broken)
    row, prov, err = RLM.run_wave43_46_snapshot_stage("p05_unified_event_book", **kwargs)
    assert row["status"] == "PRESERVED_LAST_VALID" and err == "RuntimeError" and path.read_bytes() == before and prov["sealed"] is True

    def tampered(*a: Any, **k: Any) -> Any:
        doc = real(*a, **k)
        doc["events_total"] = int(doc["events_total"]) + 1          # the body changed after sealing: the module verifier refuses it
        return doc

    monkeypatch.setattr(module, "build_p05_unified_event_book_snapshot", tampered)
    row, prov, err = RLM.run_wave43_46_snapshot_stage("p05_unified_event_book", **kwargs)
    assert row["status"] == "PRESERVED_LAST_VALID" and err == "RuntimeError" and path.read_bytes() == before
    path.unlink()
    row, prov, err = RLM.run_wave43_46_snapshot_stage("p05_unified_event_book", **kwargs)
    assert row["status"] == "FAILED_NO_SNAPSHOT" and row["snapshot_on_disk"] == "absent" and not path.exists() and prov["sealed"] is False
    assert not (state / "__none__").exists()


# ------------------------------------------------------------------------------------------ 3. the Solana speed-stack seal
def test_solana_speed_stack_is_sealed_by_content_sha256_and_the_ledger_now_loads_it(capstone):
    state, rep = capstone["state"], capstone["report"]["solana_speed_stack"]
    assert rep["seal_verified"] is True and rep["seal_field"] == "content_sha256" and rep["status"] == "OK"
    doc = _load(state / "solana_speed_stack.json")
    assert RLM.solana_speed_stack_seal_ok(doc) is True and "snapshot_sha256" not in doc
    # the Wave 46-B refusal, root-caused: the ledger only knew the snapshot_sha256 seal
    assert SPL._seal_ok(doc) is False and SPL._seal_ok(doc, "content_sha256") is True
    spec = next(s for s in SPL.ENGINE_SNAPSHOT_SPECS if s.key == "solana_speed_stack")
    assert spec.seal_field == "content_sha256" and {s.seal_field for s in SPL.ENGINE_SNAPSHOT_SPECS if s is not spec} == {"snapshot_sha256"}
    ev = {r["snapshot"]: r for r in _load(state / "strategy_performance_ledger.json")["engine_snapshot_evidence"]}
    assert ev["solana_speed_stack"]["status"] == "LOADED_SEAL_VERIFIED"
    tampered = {**doc, "drift_executed_count": 3}
    assert RLM.solana_speed_stack_seal_ok(tampered) is False and SPL._seal_ok(tampered, "content_sha256") is False
    assert RLM.solana_speed_stack_seal_ok({**doc, "snapshot_sha256": "a" * 64}) is False       # never a second (circular) seal
    assert RLM.solana_speed_stack_seal_ok({**doc, "live_order_capable": True}) is False


# ------------------------------------------------------------------------------------------ 4. Strategy Tab and the data layer's ledger view
def test_strategy_tab_is_resealed_after_stage_51_and_loads_every_fresh_snapshot(capstone):
    st = capstone["report"]["strategy_tab_reseal"]
    assert st["status"] == "RESEALED_AFTER_STAGE_51"
    ledger = _load(capstone["state"] / "strategy_performance_ledger.json")
    assert SPL.verify_ledger_snapshot(ledger) and ledger["snapshot_sha256"][:12] == st["sha12"]
    assert capstone["report"]["strategy_performance_ledger"]["sha12"] == st["sha12"]
    ev = {r["snapshot"]: r for r in ledger["engine_snapshot_evidence"]}
    for name in SEALED_OFFLINE:
        assert ev[name]["status"] == "LOADED_SEAL_VERIFIED", name
    assert ev["g1_g3_ground_truth_live"]["status"] == "NOT_LOADED_SEE_SOURCE_ARTIFACTS"
    assert st["engine_snapshots_loaded"] == sum(1 for r in ev.values() if r["status"] == "LOADED_SEAL_VERIFIED") >= 21


def test_data_ledger_keeps_every_wave46b_tag_and_every_verdict_uncapped(capstone, tmp_path):
    assert set(SPL.DATA_PROVENANCE_TAGS) <= D._W35_SPL_PROVENANCES and "AWAITING_EXTERNAL_VENUE_DATA" in D._W35_SPL_PROVENANCES
    assert D._W35_SPL_MAX_VERDICTS == 32
    verdicts = {f"VERDICT_{i:02d}_STATE": i + 1 for i in range(24)}
    verdicts.update({"N/A_INFRASTRUCTURE_HELPER": 50, "bad key!": 3, "another bad": 4})
    rows = [{"strategy_id": "alpha.archived_one", "category": "RETIRED_ARCHIVED", "data_provenance": "ARCHIVED_RECORDED_FAILURE",
             "performance_verdict": "ARCHIVED_NO_RESCORE_RECORDED_FAILURE_STANDS"},
            {"strategy_id": "alpha.awaiting_one", "data_provenance": "AWAITING_EXTERNAL_VENUE_DATA",
             "performance_verdict": "AWAITING_EXTERNAL_VENUE_DATA"},
            {"strategy_id": "alpha.unknown_one", "data_provenance": "MADE_UP_TAG"}]
    doc = {"schema": "apex.strategy_performance_ledger.v1", "paper_shadow_only": True, "live_order_capable": False, "as_of_ms": NOW_MS,
           "summary": {"row_count": 3, "by_performance_verdict": verdicts,
                       "by_data_provenance": {"ARCHIVED_RECORDED_FAILURE": 1, "AWAITING_EXTERNAL_VENUE_DATA": 1}},
           "strategy_rows": rows}
    p = tmp_path / "strategy_performance_ledger.json"
    p.write_text(json.dumps(doc), encoding="utf-8")
    out = D.strategy_performance_ledger_snapshot(p)
    bv = out["summary"]["by_performance_verdict"]
    assert len(bv) == 26 and bv["OTHER"] == 7 and bv["N/A_INFRASTRUCTURE_HELPER"] == 50 and sum(bv.values()) == sum(verdicts.values())
    assert all(bv[f"VERDICT_{i:02d}_STATE"] == i + 1 for i in range(24))                    # nothing truncated past 16
    assert out["summary"]["by_data_provenance"] == {"ARCHIVED_RECORDED_FAILURE": 1, "AWAITING_EXTERNAL_VENUE_DATA": 1}
    prov = {r["strategy_id"]: r["data_provenance"] for r in out["strategy_rows"]}
    assert prov == {"alpha.archived_one": "ARCHIVED_RECORDED_FAILURE", "alpha.awaiting_one": "AWAITING_EXTERNAL_VENUE_DATA",
                    "alpha.unknown_one": "NOT_YET_BACKTESTED"}
    real = _load(capstone["state"] / "strategy_performance_ledger.json")
    shown = D.strategy_performance_ledger_snapshot(capstone["state"] / "strategy_performance_ledger.json")
    assert shown["summary"]["by_performance_verdict"] == real["summary"]["by_performance_verdict"]
    raw_prov = {r["strategy_id"]: r["data_provenance"] for r in real["strategy_rows"]}
    assert {r["strategy_id"]: r["data_provenance"] for r in shown["strategy_rows"]} == raw_prov


# ------------------------------------------------------------------------------------------ 5. write_atomic
def test_write_atomic_retries_transient_windows_reader_contention(tmp_path, monkeypatch):
    src = inspect.getsource(RPME.write_atomic)
    assert "replace_retry(temporary, path)" in src and "os.replace(" not in src
    assert RLM.write_atomic is RPME.write_atomic and B.write_atomic is RPME.write_atomic
    target = tmp_path / "portfolio_multi_exec.json"
    target.write_text("old\n", encoding="utf-8")
    real_replace = os.replace
    seen = {"n": 0}

    def flaky(src_path: Any, dst_path: Any) -> None:
        seen["n"] += 1
        if seen["n"] <= 3:                                               # a Control Center reader holds the file for a moment
            raise PermissionError(32, "The process cannot access the file because it is being used by another process")
        real_replace(src_path, dst_path)

    monkeypatch.setattr(fsutil.time, "sleep", lambda _s: None)
    monkeypatch.setattr(fsutil.os, "replace", flaky)
    RPME.write_atomic(target, "new\n")
    monkeypatch.setattr(fsutil.os, "replace", real_replace)
    assert target.read_text(encoding="utf-8") == "new\n" and seen["n"] == 4
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]

    def denied(_s: Any, _d: Any) -> None:
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(fsutil.os, "replace", denied)
    with pytest.raises(PermissionError):
        RPME.write_atomic(target, "newer\n")
    monkeypatch.setattr(fsutil.os, "replace", real_replace)
    assert target.read_text(encoding="utf-8") == "new\n" and not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


# ------------------------------------------------------------------------------------------ 6. the honest 16-pillar audit
def test_gap_audit_22_3_0_46c_credits_wave43_46_seals_only_for_what_they_prove(capstone, tmp_path):
    state = capstone["state"]
    gap = _load(state / "estate_verticals_gap_audit.json")
    assert EVGA.verify_snapshot_integrity(gap) and gap["target_control_center_version"] == "26.10.1" and gap["capstone_wave"] == "46-C"
    s = gap["summary"]
    assert s["wave43_46_snapshots_total"] == 8 and s["wave43_46_snapshots_sealed"] == 7 and s["wave43_46_snapshots_credited"] == 1
    assert s["wave43_46_real_data_recorded_failures"] == 0
    assert s["wave44a_hot_path_gates_wired"] == s["wave44a_hot_path_gates_total"] == 5
    rows = {e["key"]: e for e in gap["wave43_46_snapshots"]}
    assert rows["tomorrow_launch_manifest"]["credited"] is True
    assert rows["tomorrow_launch_manifest"]["credit_basis"] == "LAUNCH_MANIFEST_ALL_LIVE_PATHS_DISARMED"
    assert rows["tomorrow_launch_manifest"]["summary"]["mev_lock_files"] == "18/18"
    for lab in LABS:
        assert rows[lab]["seal_verified"] and not rows[lab]["credited"], lab
        assert rows[lab]["credit_basis"] == "SYNTHETIC_PLUMBING_ONLY_NOT_EVIDENCE", lab
    assert rows["shadow_wallet_runners"]["credit_basis"] == "WAITING_FOR_WALLET_TAPE" and rows["g1_g3_ground_truth_live"]["status"] == "absent"
    assert all(g["wired"] and g["runner_imports_gate"] and g["runner_exports_wiring"] for g in gap["wave44a_hot_path_gates"])
    pil = {p["pillar_id"]: p for p in gap["pillars"]}
    for pid in ("P08", "P09", "P16"):
        assert "state/tomorrow_launch_manifest.json" in pil[pid]["state_evidence_present"], pid
        assert pil[pid]["wave_43_46_snapshots_credited"] == ["tomorrow_launch_manifest"], pid
    assert "state/p02_intraday_1h_grid.json" in pil["P02"]["state_evidence_missing"]
    assert "SYNTHETIC_PLUMBING_ONLY_NOT_EVIDENCE" in pil["P02"]["what_is_missed_or_blocking"]
    assert pil["P09"]["wave_44a_hot_path_gates_wired"] == list(GATES_44A)
    assert pil["P15"]["wave_44a_hot_path_gates_wired"] == ["stablecoin_depeg_bot/redemption_par_arb_gate.mjs"]
    assert set(GATES_44A) <= set(pil["P09"]["engine_modules"]) and "apex.tomorrow_launch_orchestrator" in pil["P16"]["engine_modules"]
    for pid, mod in (("P02", "apex.p02_intraday_1h_grid_lab"), ("P05", "apex.p05_unified_event_book"), ("P14", "apex.p14_hl_maker_residual_book"),
                     ("P13", "apex.master_couplings_real_data_lab"), ("P12", "apex.ground_truth.g1_g3_public_recorders")):
        assert mod in pil[pid]["engine_modules"], (pid, mod)

    # a real-data lab that found no edge is credited as the registered run, never as an edge or a status upgrade
    st2 = tmp_path / "state"
    shutil.copytree(state, st2)
    p02 = _load(st2 / "p02_intraday_1h_grid.json")
    p02.update(data_origin="LOCAL_REAL_PARQUET", survivors_count=0, overall_verdict="NO_SURVIVOR_AFTER_DSR_PBO")
    (st2 / "p02_intraday_1h_grid.json").write_text(json.dumps(_reseal(p02)), encoding="utf-8")
    man = _load(st2 / "tomorrow_launch_manifest.json")
    man["summary"]["family_count"] = 99                                    # a hand edit that keeps the old seal
    (st2 / "tomorrow_launch_manifest.json").write_text(json.dumps(man), encoding="utf-8")
    real = EVGA.build_estate_verticals_gap_audit_snapshot(None, st2, NOW_MS, repo_root=ROOT)
    ent = {e["key"]: e for e in real["wave43_46_snapshots"]}
    assert ent["p02_intraday_1h_grid"]["credited"] and ent["p02_intraday_1h_grid"]["credit_basis"] == "REAL_DATA_REGISTERED_RUN_RECORDED_FAILURE"
    assert ent["tomorrow_launch_manifest"]["status"] == "unsealed" and not ent["tomorrow_launch_manifest"]["credited"]
    p2 = {p["pillar_id"]: p for p in real["pillars"]}["P02"]
    assert p2["coverage_status"] == p2["curated_target_status"] == "BUILT_BUT_UNDER_EXPLOITED"
    assert "recorded no edge" in p2["what_is_missed_or_blocking"] and "NO_SURVIVOR_AFTER_DSR_PBO" in p2["what_is_missed_or_blocking"]
    assert real["summary"]["wave43_46_real_data_recorded_failures"] == 1
    assert "state/tomorrow_launch_manifest.json" in {p["pillar_id"]: p for p in real["pillars"]}["P16"]["state_evidence_missing"]


# ------------------------------------------------------------------------------------------ 7. the data layer and the owner-only manifest
def test_wave43_46_block_is_verified_viewer_safe_cached_and_fail_closed(capstone, tmp_path, monkeypatch):
    fe = D.frontier_wave40_41_engines_summary(capstone["state"])
    out = fe["wave43_46_snapshots"]
    assert fe["version"] == "26.10.1" and fe["engines_verified"] == fe["engines_total"] == 13
    assert out["schema"] == "apex.wave43_46_snapshots_v22_3.v1" and out["version"] == "26.10.1" and out["available"] is True
    assert out["snapshots_total"] == 8 and out["snapshots_verified"] == 7 and out["snapshots_not_built"] == 1 and out["snapshots_tampered"] == 0
    assert out["synthetic_plumbing_labs"] == 5 and out["real_data_labs"] == 0 and out["live_order_count"] == 0
    assert out["paper_shadow_only"] is True and out["live_order_capable"] is False
    assert out["terminal_edition_visible"] is False and out["edition_scope"] == "prime_and_intafaced_only"
    assert [r["stage"] for r in out["snapshots"].values()] == list(range(44, 52))
    assert out["g1_g3_ground_truth"]["status"] == "not_built"
    tl = out["tomorrow_launch"]
    assert tl["family_count"] == 22 and tl["zero_collateral_bot_count"] == 11 and tl["mev_lock_files"] == "18/18"
    assert tl["all_live_paths_disarmed"] is True and tl["evidence_basis"] == "ALL_LIVE_PATHS_DISARMED" and tl["kill_switch_verdict"]
    assert out["p02_grid"]["evidence_basis"] == "SYNTHETIC_PLUMBING_ONLY" and out["p02_grid"]["overall_verdict"] == "SYNTHETIC_PLUMBING_ONLY_NOT_EVIDENCE"
    assert out["shadow_wallet_runners"]["evidence_basis"] == "WAITING_FOR_WALLET_TAPE"
    assert out["couplings_lab"]["couplings_registered"] == 15
    wire = json.dumps(out)
    for leak in ("state/", ".json", "http", "0x", ":\\\\", "C:/", "Users", "snapshot_sha256", "APEX_", "node deploy", "day1", "net_pnl",
                 "cap_usd", "owner_secret"):
        assert leak not in wire, leak
    assert not _has_float(out)

    opened: list[str] = []
    real_open = io.open

    def spy(file: Any, *args: Any, **kwargs: Any) -> Any:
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
    assert statistics.median(times) < 0.03, times

    state = tmp_path / "state"
    shutil.copytree(capstone["state"], state)
    doc = _load(state / "p02_intraday_1h_grid.json")
    doc["survivors_count"] = 7                                                                # keeps the old seal
    (state / "p02_intraday_1h_grid.json").write_text(json.dumps(doc), encoding="utf-8")
    (state / "p05_unified_event_book.json").unlink()
    (state / "coupled_alpha_discovery_lab.json").write_text("{not json", encoding="utf-8")
    bad = D.frontier_wave40_41_engines_summary(state)["wave43_46_snapshots"]
    assert bad["p02_grid"] == {"status": "tampered", "sha12": None, "as_of_ms": None, "evidence_basis": None}
    assert bad["snapshots"]["p05_unified_event_book"]["status"] == "not_built"
    assert bad["snapshots"]["coupled_alpha_discovery_lab"]["status"] == "tampered"
    assert bad["snapshots_verified"] == 4 and bad["snapshots_tampered"] == 2 and bad["snapshots_not_built"] == 2


def test_data_verdict_agrees_with_each_module_verifier_and_fails_closed_on_unsafe_text(capstone):
    seen = 0
    for name in SEALED_OFFLINE:
        doc = _load(capstone["state"] / f"{name}.json")
        verify = VERIFIERS[name]
        assert D.wave43_46_snapshot_ok(doc) is True and verify(doc) is True, name
        agreeing = [{**doc, "note": "edited"},                                               # a field edit that keeps the old seal
                    _reseal({**doc, "paper_shadow_only": False}), _reseal({**doc, "live_order_capable": True}),
                    _reseal({**doc, "schema": "apex.foreign.v1"}), {k: v for k, v in doc.items() if k != "snapshot_sha256"}]
        for i, m in enumerate(agreeing):
            assert D.wave43_46_snapshot_ok(m) is False and verify(m) is False, (name, i)
            seen += 1
        for note in ("see https://example.invalid/x", "wallet 0x" + "ab" * 20, "C:\\Users\\ops\\keys", "/home/ops/apex/state"):
            assert D.wave43_46_snapshot_ok(_reseal({**doc, "note": note})) is False, (name, note)     # fail closed on unsafe text
    assert seen == 35


def test_overview_carries_the_wave43_46_block_additively_with_zero_new_triage_noise(root, capstone):
    D.overview()
    before = D.overview()
    for name in SEALED_OFFLINE:
        shutil.copy2(capstone["state"] / f"{name}.json", D.STATE / f"{name}.json")
    shutil.copy2(capstone["state"] / B.PROVENANCE_FILE, D.STATE / B.PROVENANCE_FILE)
    after = D.overview()
    assert set(before) == set(after) and set(before["frontier_engines_v22_1"]) == set(after["frontier_engines_v22_1"])
    assert before["frontier_engines_v22_1"]["wave43_46_snapshots"]["snapshots_verified"] == 0
    assert after["frontier_engines_v22_1"]["wave43_46_snapshots"]["snapshots_verified"] == 7
    for key in ("status", "actionable_live_count", "stale_feed_count", "simulated_fixture_count"):
        assert before["alert_triage"].get(key) == after["alert_triage"].get(key), key
    names = json.dumps(after["alert_triage"])
    assert not any(k in names for k in W46_KEYS), "a Wave 43-46 snapshot reached the alert triage"


def test_owner_only_launch_manifest_lives_inside_live_launch_hub_and_never_reaches_a_viewer(manifest_base, tmp_path, monkeypatch):
    view = A2._load_tomorrow_launch_manifest_view(manifest_base)
    assert view["status"] == "verified" and view["verified"] is True and view["available"] is True
    assert view["schema"] == "apex.tomorrow_launch_manifest_view.v1" and view["source_schema"] == "apex.tomorrow_launch_manifest.v1"
    assert view["family_count"] == len(view["families"]) == 22 and view["bot_count"] == len(view["bots"]) == 11
    assert view["mev_lock"]["verified"] == view["mev_lock"]["total"] == 18 and view["mev_lock"]["sealed"] is True
    assert view["kill_switch"]["state"] == "KILL_SWITCH_VERIFIED" and len(view["vps_regions"]) == 2
    assert all(f["live_today"] is False for f in view["families"]) and {b["status"] for b in view["bots"]} == {"DISARMED"}
    assert {f["launch_badge"] for f in view["families"]} <= set(A2._TLM_BADGES.values())
    assert view["summary"]["all_live_paths_currently_disarmed"] is True and view["audience"] == "OWNER_AND_INTERNAL_TEAM_ONLY"
    wire = json.dumps(view)
    for leak in ("APEX_", "node deploy", "state/", "0x", "http", "owner_secret", "required_rpc_env", "SECRET"):
        assert leak not in wire, leak
    assert not _has_float(view)
    assert "apex.tomorrow_launch_orchestrator" not in _top_level_imports(Path(A2.__file__))      # verified lazily, never at import

    opened: list[str] = []
    real_open = io.open
    monkeypatch.setattr(io, "open", lambda f, *a, **k: (opened.append(str(f)), real_open(f, *a, **k))[1])
    assert A2._load_tomorrow_launch_manifest_view(manifest_base) == view                       # cached on (mtime_ns, size)
    monkeypatch.setattr(io, "open", real_open)
    assert not [o for o in opened if "tomorrow_launch_manifest" in o]

    bad = tmp_path / "bad"
    (bad / "state").mkdir(parents=True)
    man = _load(manifest_base / "state" / "tomorrow_launch_manifest.json")
    man["summary"]["zero_collateral_bot_count"] = 12                                           # keeps the old seal
    (bad / "state" / "tomorrow_launch_manifest.json").write_text(json.dumps(man), encoding="utf-8")
    assert A2._load_tomorrow_launch_manifest_view(bad) == {"schema": A2.TOMORROW_LAUNCH_VIEW_SCHEMA, "available": False, "verified": False,
                                                           "status": "tampered"}
    resealed = _reseal({**man, "summary": {**man["summary"], "zero_collateral_bot_count": 11}})
    resealed["twenty_family_launch_book"]["families"][0]["live_today"] = True                  # sealed again, still refused
    (bad / "state" / "tomorrow_launch_manifest.json").write_text(json.dumps(_reseal(resealed)), encoding="utf-8")
    assert A2._load_tomorrow_launch_manifest_view(bad)["status"] == "tampered"
    assert A2._load_tomorrow_launch_manifest_view(tmp_path / "nothing")["status"] == "not_built"

    own = A2._load_grand_main_live_cockpit(manifest_base, role="owner", total_system_wait_s=0.0)
    assert own["live_launch_hub"]["tomorrow_launch_manifest"]["family_count"] == 22
    for role in ("viewer", "licensed", "investor", ""):
        other = A2._load_grand_main_live_cockpit(manifest_base, role=role, total_system_wait_s=0.0)
        assert "live_launch_hub" not in other and "tomorrow_launch_manifest" not in json.dumps(other), role
    assert "live_launch_hub" in S.GM_OWNER_ONLY and "live_launch_hub" in S.LICENSED_DROP_KEYS
    assert "/api/cockpit" not in S.LICENSED_ALLOWED_GET_PATHS
    assert "tomorrow_launch_manifest" not in json.dumps(S.for_viewer("/api/cockpit", {"grand_main_stack": own}))
    assert "tomorrow_launch_manifest" not in json.dumps(S.for_licensed("/api/cockpit", {"grand_main_stack": own}))
    assert "tomorrow_launch_manifest" not in json.dumps(S.for_licensed("/api/apex2", {"grand_main_stack": own}))


def test_the_manifest_over_http_reaches_the_owner_only_and_a_terminal_seat_gets_403(server, root, phones, manifest_base, monkeypatch):
    R, _v, vtok = phones
    view = A2._load_tomorrow_launch_manifest_view(manifest_base)
    owner_gm = {"available": True, "live_launch_hub": {"available": True, "tomorrow_launch_manifest": view}}
    monkeypatch.setattr(A2, "cockpit", lambda *a, **k: {"grand_main_stack": copy.deepcopy(owner_gm), "role": "owner"})
    code, body, _ = _req(server, "/api/cockpit", headers={"X-APEX-Token": TOKEN})
    assert code == 200 and json.loads(body)["grand_main_stack"]["live_launch_hub"]["tomorrow_launch_manifest"]["bot_count"] == 11
    for hdr in ({"X-APEX-Token": vtok}, {"X-APEX-Token": TOKEN, "X-APEX-View-As": "viewer"}):
        code, body, _ = _req(server, "/api/cockpit", headers=hdr)
        assert code == 200 and b"tomorrow_launch_manifest" not in body and b"live_launch_hub" not in body
    R.add_viewer("Terminal Seat", role="licensed")
    lic = next(v["token"] for v in R.viewers() if v.get("role") == "licensed")
    code, body, _ = _req(server, "/api/cockpit", headers={"X-APEX-Token": lic})
    assert code == 403 and b"tomorrow_launch_manifest" not in body
    code, body, _ = _req(server, "/api/cockpit", headers={"X-APEX-Token": TOKEN, "X-APEX-Edition": "terminal"})
    assert code == 403 and b"tomorrow_launch_manifest" not in body


# ------------------------------------------------------------------------------------------ 8a. UI in a Node VM
@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_launch_card_reads_the_hub_manifest_22_families_11_bots_18_of_18_and_stays_firewalled(manifest_base, tmp_path):
    view = A2._load_tomorrow_launch_manifest_view(manifest_base)
    gm = {"live_launch_hub": {"available": True, "security_and_readiness": {"lock_sealed": True, "locked_file_count": 18,
                                                                            "frozen_bundle_ready": False, "mainnet_armed": False},
                              "tomorrow_launch_manifest": view}}
    gx = copy.deepcopy(gm)
    gx["live_launch_hub"]["tomorrow_launch_manifest"]["bots"][0]["name"] = '<img src=x onerror="alert(1)">'
    out = _node(r"""
const A = load(["frontier_viz.js"]).ApexFrontier;
const gm = %s, gx = %s;
out.version = A.version;
out.found = !!A.launchManifestOf(gm);
const m = A.buildLaunchReadinessModel(gm);
out.source = m.source; out.families = m.families.length; out.bots = m.tier0.botCount;
out.lock = [m.tier0.mevLockVerified, m.tier0.mevLockTotal, m.tier0.mevLockSealed]; out.regions = m.tier0.vpsRegions.length;
out.html = A.renderLaunchReadinessHtml(m, { owner: true, edition: "prime" });
out.terminal = A.renderLaunchReadinessHtml(m, { owner: true, edition: "terminal" });
out.viewer = A.renderLaunchReadinessHtml(m, { owner: true, viewer: true, edition: "prime" });
out.notOwner = A.renderLaunchReadinessHtml(m, { edition: "prime" });
out.x = A.renderLaunchReadinessHtml(A.buildLaunchReadinessModel(gx), { owner: true, edition: "prime" });
const tampered = JSON.parse(JSON.stringify(gm)); tampered.live_launch_hub.tomorrow_launch_manifest = { available: false, verified: false, status: "tampered" };
out.tampered = A.launchManifestOf(tampered);
out.legacy = !!A.launchManifestOf({ tomorrow_launch_manifest: gm.live_launch_hub.tomorrow_launch_manifest });
""" % (json.dumps(gm), json.dumps(gx)), tmp_path)
    assert out["version"] == "26.10.1" and out["found"] is True and out["source"] == "TOMORROW_LAUNCH_MANIFEST"
    assert out["families"] == 22 and out["bots"] == 11 and out["lock"] == [18, 18, True] and out["regions"] == 2
    page = out["html"]
    assert 'data-v46-launch-readiness="1"' in page and 'data-v46-source="TOMORROW_LAUNCH_MANIFEST"' in page
    assert "18/18 files locked" in page and "22-FAMILY LAUNCH PROMOTION MATRIX" in page and "Sealed launch manifest #" + view["sha12"] in page
    assert page.count('data-v46-family="') == 22 and "Kill switch GLOBAL_HALT: KILL_SWITCH_VERIFIED" in page
    for bot in view["bots"]:
        assert html.escape(bot["name"], quote=False) in page, bot["name"]
    for fw in ("terminal", "viewer", "notOwner"):
        assert out[fw] == '<div class="small muted" data-v46-launch-readiness="firewalled">Launch readiness is an internal owner view and is not part of this edition.</div>', fw
    assert "<img" not in out["x"] and "&lt;img" in out["x"]
    assert out["tampered"] is None and out["legacy"] is True


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_floor_draws_the_sixth_wave43_46_drawer_escaped_closed_and_edition_gated(capstone, tmp_path):
    fe = capstone["summary"]
    fx = copy.deepcopy(fe)
    xss = '<img src=x onerror="alert(1)">'
    fx["wave43_46_snapshots"]["snapshots"]["p02_intraday_1h_grid"]["label"] = xss
    fx["wave43_46_snapshots"]["p02_grid"]["overall_verdict"] = xss
    out = _node(r"""
const W = load(["intel_workbench.js"]).ApexIntelWorkbench;
const fe = %s, fx = %s;
out.version = W.version;
out.floor = W.renderFrontierCommandFloorHtml(fe, {});
out.open = W.renderFrontierCommandFloorHtml(fe, { openDrawers: ["floor-wave43-46"] });
out.viewer = W.renderFrontierCommandFloorHtml(fe, { viewer: true, openDrawers: ["floor-wave43-46"] });
out.x = W.renderFrontierCommandFloorHtml(fx, { openDrawers: ["floor-wave43-46"] });
const none = JSON.parse(JSON.stringify(fe)); delete none.wave43_46_snapshots;
out.none = W.renderFrontierCommandFloorHtml(none, {});
out.empty = W.renderFrontierCommandFloorHtml({}, {});
out.terminal = W.renderHomeUpgradeDeckHtml({ frontier_engines_v22_1: fe }, { homeLens: "alpha", frontierEngines: fe, edition: "terminal" });
out.prime = W.renderHomeUpgradeDeckHtml({}, { homeLens: "alpha", frontierEngines: fe, edition: "prime" });
""" % (json.dumps(fe), json.dumps(fx)), tmp_path)
    assert out["version"] == "26.10.1"
    floor = out["floor"]
    assert floor.count('<details class="fos-deep-drawer" data-fos-drawer="floor-') == 6 and " open>" not in floor
    assert 'data-fos-drawer="floor-wave43-46">' in floor and 'data-fos-drawer="floor-wave43-46" open>' in out["open"]
    for text in ("Wave 43-46 Sealed Snapshots (G1/G3 · P02/P05/P14 · Couplings · Wallet Shadows · Launch) · 7/8 sealed",
                 "PAPER SHADOW · PRE-HOLDOUT · ZERO LIVE ORDERS", "7/8 snapshots sealed", "5 lab(s) on synthetic plumbing",
                 "SYNTHETIC PLUMBING · NOT EVIDENCE", "ALL LIVE PATHS DISARMED", "WAITING FOR WALLET TAPE", "NOT BUILT · RUN FULL REFRESH",
                 'data-fos-floor-kpi="w46-launch"', "22 families · 11 bots", "MEV lock 18/18", "live paths all disarmed",
                 "copy_book #284 · whale_exit #281", "owner-only launch hub"):
        assert text in floor, text
    assert "state/" not in floor and ".json" not in floor and "http" not in floor
    assert "Launch detail (families, bots, rails) is an owner view." in out["viewer"]
    assert "<img" not in out["x"] and "&lt;img" in out["x"]
    assert "0/8 sealed" in out["none"] and "0/8 sealed" in out["empty"] and 'data-fos-drawer="floor-wave43-46"' in out["empty"]
    assert "data-fos-frontier-floor" not in out["terminal"] and "Wave 43-46" not in out["terminal"]
    assert 'data-fos-drawer="floor-wave43-46"' in out["prime"]


# ------------------------------------------------------------------------------------------ 8b. headless Chromium behind the CSP
def _prime_flow(page, stub: _WireStub, label: str) -> None:
    stub.log.clear()
    _go(page, stub.url, "#/home/overview")
    page.wait_for_selector('[data-fos-frontier-floor="1"]', state="visible", timeout=20000)
    assert page.locator("#brand-edition").text_content().startswith("APEX PRIME · v26.10.1")
    assert page.get_attribute('[data-fos-frontier-floor="1"]', "data-fos-floor-version") == "26.10.1"
    assert page.locator('[data-fos-frontier-floor="1"] details[open]').count() == 0                 # compact first open
    drawer = page.locator('[data-fos-drawer="floor-wave43-46"]')
    assert drawer.count() == 1 and "7/8 sealed" in drawer.locator("summary").inner_text()
    opened = ("() => { const d = document.querySelector('[data-fos-drawer=\"floor-wave43-46\"]'); "
              "return !!d && d.open && /snapshots sealed/i.test(d.innerText); }")
    for attempt in range(3):       # a first-seconds re-render can redraw a just-opened drawer closed (see the Wave 42-F flow)
        if not page.evaluate("() => !!(document.querySelector('[data-fos-drawer=\"floor-wave43-46\"]') || {}).open"):
            drawer.locator("summary").click()
        try:
            page.wait_for_function(opened, timeout=5000)
            break
        except Exception:
            if attempt == 2:
                raise
    page.wait_for_selector('[data-fos-floor-kpi="w46-launch"]', state="visible", timeout=5000)
    txt = page.evaluate("() => document.querySelector('[data-fos-drawer=\"floor-wave43-46\"]').innerText").lower()
    for text in ("paper shadow · pre-holdout · zero live orders", "7/8 snapshots sealed", "synthetic plumbing · not evidence",
                 "all live paths disarmed", "22 families · 11 bots", "mev lock 18/18", "waiting for wallet tape"):
        assert text in txt, (label, text)
    _no_overflow(page, f"{label} prime home + Wave 43-46 drawer")
    page.wait_for_function("() => window.ApexLive && window.ApexLive.state.snap && window.ApexLive.state.snap.accounts", timeout=15000)
    assert stub.log and not any(r["terminal"] for r in stub.log), "PRIME asked for the licensed projection"


def _real_failures(errors) -> list[str]:
    """Failed requests other than the live stream aborted by a navigation (the page leaving, not the app failing)."""
    return [f for f in errors.failed_requests if not ("/api/stream" in f and "ERR_ABORTED" in f)]


def test_playwright_v22_3_three_editions_desktop_and_mobile_behind_csp(capstone):
    pw = pytest.importorskip("playwright.sync_api")
    stub = _WireStub(_overview_with(capstone["summary"]))
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for label, vp in (("desktop", {"width": 1440, "height": 900}), ("mobile", {"width": 390, "height": 844})):
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('prime'));")
                    _prime_flow(page, stub, label)
                    assert errors == [] and _real_failures(errors) == [], f"{label} prime: {errors}"
                    ctx.close()

                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('intafaced'));")
                    _intafaced_flow(page, stub, label)
                    assert errors == [] and _real_failures(errors) == [], f"{label} intafaced: {errors}"
                    ctx.close()

                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('terminal'));")
                    _terminal_flow(page, stub, label)                     # the Wave 42-F leak list on every licensed route
                    body = page.evaluate("() => document.body.innerText")
                    view = page.locator("#view").inner_html()
                    for leak in TERMINAL_LEAKS_46C[len(TERMINAL_LEAKS):]:
                        assert leak not in body and leak not in view, (label, leak)
                    assert 'data-v46-launch-readiness="1"' not in view
                    assert errors == [] and _real_failures(errors) == [], f"{label} terminal: {errors}"
                    ctx.close()
                assert not [p for p in stub.posts if p["edition_header"]], stub.posts             # no POST ever carried the edition
            finally:
                browser.close()
    finally:
        stub.close()


# ------------------------------------------------------------------------------------------ 9. gates and docs
def test_ci_lock3_runner_covers_waves_44_to_46_and_the_launcher_mjs():
    suites, missing = GATE.resolve_suites(ROOT)
    assert missing == []
    by = {s.path: s for s in suites}
    for rel in ("tests/test_wave44a_other5_bots_nextgen_hotpath.py", "tests/test_wave45c_p05_14c_and_couplings.py",
                "tests/test_wave46a_tomorrow_launch_orchestrator.py", "tests/test_wave46b_strategy_tab_completeness_and_certifier.py",
                "tests/test_wave46c_v22_3_unified_launch_capstone.py", "tests/test_wave43b_strategy_specs_and_ci_lock3_runner.py"):
        assert by[rel].exists and by[rel].tier == "wave35_43", rel
    assert by["tests/test_wave46c_v22_3_unified_launch_capstone.py"].playwright_tests is True
    fast = {s.path for s in GATE.select_suites(suites, GATE.FAST_TIERS)}
    assert "tests/test_wave46c_v22_3_unified_launch_capstone.py" in fast and "tests/test_wave44b_telegram_11bot_and_deploy_profiles.py" in fast
    assert "deploy/tomorrow_golive_launch.mjs" in GATE.PINNED_MJS and set(GATE.WAVE_41C_42C_MJS) <= set(GATE.PINNED_MJS)
    found = set(GATE.discover_mjs(ROOT))
    assert set(GATE.PINNED_MJS) <= found and all((ROOT / rel).is_file() for rel in GATE.PINNED_MJS)
    assert GATE.GATE_NAME == "CI Lock #3 (Waves 17-46)" and GATE.ALL_TIERS == ("anchor", "engine", "wave17_34", "wave35_43")


def test_docs_commercial_seat_line_deploy_profiles_systemd_units_and_a_concise_handoff():
    com = (ROOT / "deploy" / "COMMERCIAL_TERMINAL_DEPLOYMENT.md").read_text(encoding="utf-8")
    assert "`POST /api/viewer/add` is live on `apex/app/server.py`" in com and "PR #410" in com
    assert "does not expose `POST /api/viewer/add`" not in com
    readme = (ROOT / "deploy" / "README.md").read_text(encoding="utf-8")
    compose = (ROOT / "deploy" / "compose.yml").read_text(encoding="utf-8")
    for profile, service in (("frontier-refresh", "frontier-refresh"), ("telegram-killswitch", "telegram-killswitch"),
                             ("fleet", "fleet-supervisor"), ("commercial-terminal", "caddy-terminal")):
        assert f"--profile {profile} up -d {service}" in readme and f'profiles: ["{profile}"]' in compose, profile
    for unit in ("apex-frontier-refresh.service", "apex-frontier-refresh.timer", "apex-telegram-killswitch.service", "apex-mev-fleet.service"):
        assert unit in readme and (ROOT / "deploy" / "systemd" / unit).is_file(), unit
    assert "node deploy/tomorrow_golive_launch.mjs --dry-run-manifest --json" in readme
    handoff = (ROOT / "docs" / "AGENT_HANDOFF.md").read_text(encoding="utf-8")
    assert len(handoff.splitlines()) <= 140 and "Wave 46-C" in handoff and "22.3.0" in handoff and "51" in handoff
    secret = re.compile(r"(?:\bsk-[A-Za-z0-9_-]{16,}|\bgh[pousr]_[A-Za-z0-9]{16,}|\bAKIA[0-9A-Z]{16}|BEGIN [A-Z ]*PRIVATE KEY|\b0x[0-9a-fA-F]{40}\b)")
    for text in (com, readme, handoff):
        assert not secret.search(text)


def test_protected_trial_registry_files_untouched_on_this_branch():
    """Protected trial-registry files stay untouched; docs/pending/*.md proposals are allowed by AGENTS.md."""
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is not installed")
    base = subprocess.run([git, "merge-base", "HEAD", "origin/feat/agent-desk"], cwd=ROOT, capture_output=True, text=True)
    if base.returncode != 0 or not base.stdout.strip():
        pytest.skip("origin/feat/agent-desk is not available in this checkout")
    diff = subprocess.run(
        [git, "diff", "--name-only", base.stdout.strip(), "--", "docs/HL_EDGE.md", "apex/trials.py"],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert diff.returncode == 0 and diff.stdout.strip() == "", diff.stdout


def test_paper_shadow_posture_of_every_touched_python_module():
    for mod in (RLM, EVGA, SPL, RPME):
        assert mod.PAPER_SHADOW_ONLY is True and mod.LIVE_ORDER_CAPABLE is False, mod.__name__
    assert GATE.PAPER_SHADOW_ONLY is True and GATE.LIVE_ORDER_CAPABLE is False


def test_security_audit_7_of_7_and_no_findings():
    report = SA.run_audit(ROOT)
    assert report["ok"] is True, report["critical_violations"][:5]
    assert len(report["checks"]) == 7 and all(c["passed"] for c in report["checks"].values()), report["checks"]
    assert len(report["findings"]) == 0


def test_lane_guard_every_capstone_file_is_lane_a():
    verdict = LG.evaluate_paths(CHANGED_FILES)
    assert verdict["verdict"] == "PASS_LANE_A", verdict
    assert verdict["lane_b_files"] == []
