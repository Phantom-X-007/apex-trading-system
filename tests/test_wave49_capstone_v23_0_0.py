"""Wave 49 Sequential Capstone Integrator (v23.0.0 / apex-shell-v23-0 — Pure Lane A) — Gate 8 Verification.

Verifies offline (no network, no private key, zero live orders):
  1. Lockstep v23.0.0 / apex-shell-v23-0 across version.py, sw.js, V2 assets, data.py, EVGA, and refresh_live_master_app.py,
     plus `node --check` on sw.js and every V2 JS file.
  2. Eradication of residual stale strings (`676-module`, `v21.14`, `v21.16.0`, `138-Module`, `167+ Rows`) in `app.js`,
     preservation of all `data-v21-*` Playwright hooks, strict `esc()` discipline, and Wave 49 `Ctrl+K` mnemonics
     (`FRONTIERS`, `RATEMAP`, `FLEET11`, `LADDER`, `WATERFALL`).
  3. Honest EVGA (`apex/estate_verticals_gap_auditor.py`): 16/16 pillars built & verified, 8/8 Wave 49 frontier modules,
     11/11 N-API bot fleet wiring, `missed_frontiers_unbuilt_count == 0` with sealed `frontiers_v2_suite.json`,
     fail-closed on tampering, zero raw floats, zero fake live profit claims.
  4. Max-Profit Turn-On Ladder (`apex/max_profit_turn_on_ladder.py`): Rungs 0-4, Profit Waterfall Priorities 1-4
     (25% + 50% + 25% = 100.00% post-gas net split), 11/11 zero-cap fleet, exact Decimal strings (zero floats),
     strictly inside owner-only `live_launch_hub`.
  5. Backend hub wiring (`data.py`, `apex2_data.py`, `arsenal_data.py`): zero live-reachability violations in `data.py`,
     fail-closed mtime-cached Wave 49 summaries, and strict `for_viewer` / `for_licensed` stripping.
  6. Real HTTP RBAC (`apex.app.server`): HTTP 403 on `OWNER_ONLY` routes for viewer & licensed tokens, `live_launch_hub`
     stripped for viewers & 403 for licensees, and live SSE `/api/stream` event delivery (`app_version == "26.10.2"`).
  7. Gate 8 Headless Chromium Playwright Matrix: ALL 8 Workspaces, ALL 3 Editions (`PRIME`, `INTAFACED`, `TERMINAL`),
     Owner + Viewer + Licensed Seat roles, at `1440x900`, `1280x800`, and `390x844` behind production CSP `'self'`:
     0px horizontal overflow, 0 console/page/network errors, 0 stale `v21.x`/`676-module` visible strings,
     new v23 panels rendered for owner & firewalled for viewer/licensee, and live SSE frame delivery.
  8. Security Audit (7/7 PASS, 0 violations) and Pure Lane A guard compliance.
"""
from __future__ import annotations

import ast
import copy
import http.client
import http.server
import json
import mimetypes
import re
import shutil
import socketserver
import subprocess
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from apex import estate_verticals_gap_auditor as EVGA
from apex import max_profit_turn_on_ladder as LAD
from apex import security_audit as SA
from apex.app import apex2_data as A2
from apex.app import arsenal_data as ARD
from apex.app import data as D
from apex.app import kill_status as KS
from apex.app import server as S
from apex.app import stream as ST
from apex.app import version as V
from apex.frontiers import suite as FSUITE
from scripts import check_lane_guard as LG
from scripts import refresh_live_master_app as RLM
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401
from tests.test_wave40e_frontend_firewall_and_perf import CSP, INDEX, _go, _no_overflow
from tests.test_wave42f_v22_2_final_capstone import _candles, _ctx, _overview

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "apex" / "app" / "static"
V2 = STATIC / "v2"
NODE = shutil.which("node")
NOW_MS = 1_796_200_000_000
STALE_VISIBLE_RE = re.compile(r"(?:676-module|\bv21\.\d+(?:\.\d+)?\b)", re.IGNORECASE)

CAPSTONE_LANE_A_FILES = (
    "apex/app/version.py",
    "apex/app/data.py",
    "apex/app/apex2_data.py",
    "apex/app/arsenal_data.py",
    "apex/app/static/sw.js",
    "apex/app/static/v2/app.js",
    "apex/app/static/v2/index.html",
    "apex/app/static/v2/alert_triage.js",
    "apex/app/static/v2/edition_studio.js",
    "apex/app/static/v2/frontier_os.css",
    "apex/app/static/v2/frontier_viz.js",
    "apex/app/static/v2/intel_workbench.js",
    "apex/estate_verticals_gap_auditor.py",
    "apex/max_profit_turn_on_ladder.py",
    "scripts/refresh_live_master_app.py",
    "docs/pending/alpha_genesis_wave31_discoveries.md",
    "docs/AGENT_HANDOFF.md",
    "docs/archive/AGENT_HANDOFF_WAVES46_48_2026-12-02.md",
    "tests/test_wave49_capstone_v23_0_0.py",
)

ALL_8_WORKSPACES_OWNER = (
    ("home", "#/home"),
    ("neural", "#/home/neural"),
    ("trading", "#/trade/positions"),
    ("strategies", "#/strategies/stacks"),
    ("risk", "#/risk/limits"),
    ("risk_warroom", "#/risk/warroom"),
    ("money", "#/treasury/venues"),
    ("admin", "#/admin"),
    ("system", "#/system/status"),
)

VIEWER_WORKSPACES = (
    ("home", "#/home"),
    ("neural", "#/home/neural"),
    ("trading", "#/trade/positions"),
    ("strategies", "#/strategies/stacks"),
    ("risk", "#/risk/limits"),
    ("money", "#/treasury/licensing"),
    ("system", "#/system/guide"),
)


def _has_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, dict):
        return any(_has_float(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_float(v) for v in obj)
    return False


def _real_failures(errors: Any) -> list[str]:
    return [f for f in errors.failed_requests if not ("/api/stream" in f and "ERR_ABORTED" in f)]


@pytest.fixture(scope="module")
def w49_frontier_state(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Build a sealed Wave 49 F01-F08 frontiers snapshot + EVGA audit in an isolated state directory."""
    state = tmp_path_factory.mktemp("w49_capstone_state")
    f_path = state / "frontiers_v2_suite.json"
    f_raw = FSUITE.build_frontiers_v2_suite_snapshot(state_dir=state, now_ms=NOW_MS)
    f_txt = FSUITE.canonical_json(f_raw)
    f_doc = json.loads(f_txt)
    assert FSUITE.verify_frontiers_v2_suite_snapshot(f_doc) is True
    f_path.write_text(f_txt, encoding="utf-8")
    evga_raw = EVGA.build_estate_verticals_gap_audit_snapshot(repo_root=ROOT, state_dir=state, now_ms=NOW_MS)
    evga_wire = json.loads(EVGA.canonical_json(evga_raw))
    return {"state": state, "frontiers_path": f_path, "frontiers_doc": f_doc, "evga": evga_raw, "evga_wire": evga_wire}


# ------------------------------------------------------------------------------------------ 1. Lockstep v26.10.2 & JS syntax
def test_lockstep_v23_0_0_and_shell_across_every_hub_file():
    assert V.VERSION == "26.10.2"
    assert V.SHELL == "apex-shell-v26-10-2"
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert 'const SHELL = "apex-shell-v26-10-2";' in sw
    assert "apex-shell-v22-3-2" not in sw
    for name in ("intel_workbench.js", "edition_studio.js", "alert_triage.js"):
        txt = (V2 / name).read_text(encoding="utf-8")
        assert 'const VERSION = "26.10.2";' in txt, name
        assert '"22.3.2"' not in txt, name
    assert 'version: "26.10.2",' in (V2 / "frontier_viz.js").read_text(encoding="utf-8")
    assert "v26.10.2" in (V2 / "frontier_os.css").read_text(encoding="utf-8").splitlines()[0]
    assert D.FRONTIER_ENGINES_V22_1_VERSION == "26.10.2"
    assert EVGA.TARGET_CONTROL_CENTER_VERSION == "26.10.2"
    assert RLM.CONTROL_CENTER_VERSION == "26.10.2"
    assert RLM.STAGES_TOTAL == 51


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("path", [STATIC / "sw.js"] + sorted(V2.glob("*.js")), ids=lambda p: p.name)
def test_node_check_sw_and_every_v2_script(path: Path):
    r = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, f"{path.name}: {r.stderr}"


# ------------------------------------------------------------------------------------------ 2. app.js staleness, hooks & Ctrl+K
def test_app_js_zero_stale_strings_preserved_hooks_csp_and_wave49_ctrl_k_mnemonics():
    app_js = (V2 / "app.js").read_text(encoding="utf-8")
    code_lines = "\n".join(line for line in app_js.splitlines() if not line.lstrip().startswith("//"))
    for stale in ("676-module", "v21.14", "v21.16.0", "138-Module", "167+ Rows"):
        assert stale not in code_lines, f"Residual stale string {stale!r} in app.js"
    # Preserved Playwright hooks
    for hook in (
        "data-v21-14-strategy-organizer",
        "data-v21-15-perf-ledger",
        "data-v21-16-multi-venue-connector",
        "data-turn-on-ladder",
        "data-ladder-rungs",
        "data-v23-export",
    ):
        assert hook in app_js, f"Missing hook {hook} in app.js"
    # Wave 49 Ctrl+K Bloomberg mnemonics
    for code in ("FRONTIERS", "RATEMAP", "FLEET11", "LADDER", "WATERFALL"):
        assert f'mnemonic: "{code}"' in app_js, f"Missing Ctrl+K mnemonic {code}"
    # LADDER stays strictly owner-only in Ctrl+K
    assert re.search(r'if \(!VIEWER && !isLicensed\(\)\)[^;]*mnemonic:\s*"LADDER"', app_js), "LADDER mnemonic must be owner-only"
    # Wave 57 firewall: static index.html #cmdk-input stays clean/neutral (zero internal mnemonic leakage to TERMINAL seats),
    # while app.js dynamically swaps CMDK_PLACEHOLDER_INTERNAL vs CMDK_PLACEHOLDER_TERMINAL.
    idx_html = (V2 / "index.html").read_text(encoding="utf-8")
    cmdk_m = re.search(r'<input[^>]*id="cmdk-input"[^>]*>', idx_html)
    assert cmdk_m, "Missing #cmdk-input in index.html"
    for leaked in ("LADDER", "FRONTIERS"):
        assert leaked not in cmdk_m.group(0), f"Static index.html must not leak {leaked} to TERMINAL seats"
    assert "CMDK_PLACEHOLDER_INTERNAL" in app_js and "CMDK_PLACEHOLDER_TERMINAL" in app_js
    # Strict CSP / esc() discipline in turnOnLadderHtml and killStatusHtml
    ladder_body = app_js[app_js.index("function turnOnLadderHtml()"):app_js.index("function stacksHtml()")]
    assert "innerHTML" not in ladder_body and "eval(" not in ladder_body
    assert 'if (VIEWER || isLicensed()) return "";' in ladder_body


# ------------------------------------------------------------------------------------------ 3. Honest EVGA & Refresh crash isolation
def test_evga_reports_16_of_16_pillars_0_unbuilt_frontiers_and_11_of_11_napi(w49_frontier_state):
    evga = w49_frontier_state["evga"]
    evga_wire = w49_frontier_state["evga_wire"]
    assert EVGA.PAPER_SHADOW_ONLY is True and EVGA.LIVE_ORDER_CAPABLE is False
    assert _has_float(evga_wire) is False, "EVGA snapshot must contain zero raw floats"
    assert EVGA.verify_snapshot_integrity(evga) is True
    s = evga["summary"]
    assert s["pillar_count"] == 16 and s["pillars_built_verified_count"] == 16
    assert s["missed_frontier_count"] == 8
    assert s["missed_frontiers_unbuilt_count"] == 0
    assert s["frontiers_built_causal_proofed"] == 8
    assert s["wave49_frontier_modules_verified"] == 8
    assert s["wave49_frontier_modules_total"] == 8
    assert s["wave49_napi_bots_wired"] == 11
    assert s["wave49_napi_bots_total"] == 11
    # Strict honesty: zero fake live profit claims
    assert s["frontiers_real_data_backtested"] == 0
    assert s["wave49_frontiers_v2_suite_sealed"] is True
    assert len(evga["wave49_napi_fleet_wiring"]) == 11 and all(r["wired"] for r in evga["wave49_napi_fleet_wiring"])
    assert evga["wave49_frontiers_v2_suite"]["seal_verified"] is True
    assert evga["wave49_frontiers_v2_suite"]["summary"]["causal_proofs_passed"] == 8
    for row in evga["missed_frontiers"]:
        assert row["coverage_status"] == "BUILT_BUT_UNDER_EXPLOITED", row["frontier_id"]
        assert row["engine_built_and_causal_proofed"] is True, row["frontier_id"]


def test_evga_fails_closed_when_frontiers_v2_suite_is_tampered(tmp_path: Path):
    f_path = tmp_path / "frontiers_v2_suite.json"
    raw = FSUITE.build_frontiers_v2_suite_snapshot(state_dir=tmp_path, now_ms=NOW_MS)
    doc = json.loads(FSUITE.canonical_json(raw))
    doc["summary"]["causal_proofs_passed"] = 99
    f_path.write_text(json.dumps(doc), encoding="utf-8")
    evga = EVGA.build_estate_verticals_gap_audit_snapshot(repo_root=ROOT, state_dir=tmp_path, now_ms=NOW_MS)
    assert EVGA.verify_snapshot_integrity(evga) is True
    assert evga["summary"]["frontiers_built_causal_proofed"] == 0
    assert evga["summary"]["missed_frontiers_unbuilt_count"] == 8
    assert evga["wave49_frontiers_v2_suite"]["seal_verified"] is False


def test_refresh_preserves_cpython313_crash_isolation_and_writes_frontiers_sidecar():
    src = Path(RLM.__file__).read_text(encoding="utf-8")
    assert "--isolate-heavy-stages" in src
    assert "_run_isolated_stage_subprocess" in src
    assert "frontiers_v2_suite.json" in src
    assert RLM.STAGES_TOTAL == 51


# ------------------------------------------------------------------------------------------ 4. Turn-On Ladder Rungs 0-4 & Waterfall
def test_turn_on_ladder_rungs_0_to_4_profit_waterfall_and_11_bots_exact_decimal():
    assert LAD.PAPER_SHADOW_ONLY is True and LAD.LIVE_ORDER_CAPABLE is False
    lad = LAD.build_turn_on_ladder(manifest={"bot_count": 11, "bots": []})
    assert _has_float(lad) is False, "Turn-on ladder must use exact Decimal strings (zero floats)"
    assert lad["schema"] == LAD.SCHEMA
    assert len(lad["stages"]) == 8
    rungs = lad["complete_trade_plan_rungs"]
    assert [r["rung_index"] for r in rungs] == [0, 1, 2, 3, 4]
    wf = lad["profit_waterfall"]
    assert wf["accounting_mode"] == "EXACT_DECIMAL_ZERO_FLOAT"
    assert wf["saas_mrr_plane_isolated"] is True
    assert len(wf["priorities"]) == 4
    pct_sum = sum(Decimal(p["allocation_pct"]) for p in wf["priorities"] if p["allocation_pct"] is not None)
    assert pct_sum == Decimal("100.00")
    assert wf["net_surplus_allocation_sum_pct"] == "100.00"
    assert len(wf["gas_floor_targets"]) == 4
    fleet = lad["zero_cap_fleet_11_bots"]
    assert fleet["total_bots"] == 11
    assert fleet["core_13_napi_bots"] == 6 and fleet["fleet_kernels_1_napi_bots"] == 5
    assert fleet["all_disarmed_default"] is True
    assert len(fleet["bots"]) == 11
    # Viewer / licensed firewalls never pass live_launch_hub
    cockpit = {"grand_main_stack": {"live_launch_hub": {"available": True, "max_profit_turn_on_ladder": lad}}}
    assert "live_launch_hub" not in S.for_viewer("/api/cockpit", cockpit)["grand_main_stack"]
    assert "live_launch_hub" not in S.for_licensed("/api/cockpit", cockpit)


# ------------------------------------------------------------------------------------------ 5. Backend Hubs & Hygiene
def test_data_py_has_zero_forbidden_imports_and_wires_wave49_fail_closed(w49_frontier_state, tmp_path: Path):
    src = (ROOT / "apex" / "app" / "data.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    for bad in ("apex.strategies", "apex.options", "apex.alpha", "apex.frontiers"):
        assert not any(m == bad or m.startswith(bad + ".") for m in imported), f"Forbidden import {bad} in data.py"

    # Valid sealed snapshot
    f_sum = D._build_frontiers_v2_suite_summary(w49_frontier_state["state"])
    assert f_sum["available"] is True and f_sum["status"] == "verified"
    assert f_sum["causal_proofs_passed"] == 8 and f_sum["frontiers_built"] == 8
    assert len(f_sum["frontiers"]) == 8

    # Tampered snapshot fails closed
    bad_state = tmp_path / "bad_state"
    bad_state.mkdir()
    tampered = copy.deepcopy(w49_frontier_state["frontiers_doc"])
    tampered["summary"]["causal_proofs_passed"] = 0
    (bad_state / "frontiers_v2_suite.json").write_text(json.dumps(tampered), encoding="utf-8")
    f_bad = D._build_frontiers_v2_suite_summary(bad_state)
    assert f_bad["available"] is False and f_bad["status"] == "tampered"

    # Rust N-API telemetry + 11-bot kill_status
    napi = D._build_rust_napi_telemetry(w49_frontier_state["state"])
    assert napi["total_bots"] == 11 and napi["wired_bots"] == 11 and napi["all_11_wired"] is True
    ks_brief = D._kill_status_zero_cap_brief(ROOT)
    assert ks_brief["zero_cap_bots"]["total"] == 11 and ks_brief["unified"]["zero_cap_bots_total"] == 11

    # Licensed projection strips Wave 49 internal overview keys
    raw_ov = {
        "now": "2026-12-02T00:00:00Z",
        "missed_frontiers_f01_f08": f_sum,
        "rust_napi_telemetry": napi,
        "kill_status": ks_brief,
    }
    lic_ov = S.for_licensed("/api/overview", raw_ov)
    for k in ("missed_frontiers_f01_f08", "rust_napi_telemetry", "kill_status"):
        assert k not in lic_ov


def test_apex2_and_arsenal_wave49_views_and_handoff_hygiene(w49_frontier_state):
    # apex2_data owner-only hub views
    a2_src = (ROOT / "apex" / "app" / "apex2_data.py").read_text(encoding="utf-8")
    assert a2_src.count('"max_profit_turn_on_ladder"') == 1
    assert '"wave49_frontiers_v2_suite": _load_frontiers_v2_suite_view(base)' in a2_src
    assert '"kill_status_11bot": _load_kill_status_11bot_view(base)' in a2_src
    fake_base = w49_frontier_state["state"].parent / "a2_base"
    (fake_base / "state").mkdir(parents=True, exist_ok=True)
    shutil.copy2(w49_frontier_state["frontiers_path"], fake_base / "state" / "frontiers_v2_suite.json")
    fv = A2._load_frontiers_v2_suite_view(fake_base)
    assert fv["available"] is True and fv["status"] == "verified" and fv["causal_proofs_passed"] == 8
    kv = A2._load_kill_status_11bot_view(fake_base)
    assert kv["available"] is True and kv["total_bots"] == 11

    # arsenal_data keeps 110 spec pin and loads Wave 49 suite
    assert len(ARD.FRONTIER_ENGINE_SPECS) == 110
    ard_view = ARD._load_wave49_frontiers_suite_payload(fake_base)
    assert ard_view["available"] is True and ard_view["status"] == "verified" and ard_view["causal_proofs_passed"] == 8

    # Handoff & archive hygiene
    handoff = (ROOT / "docs" / "AGENT_HANDOFF.md").read_text(encoding="utf-8")
    archive = ROOT / "docs" / "archive" / "AGENT_HANDOFF_WAVES46_48_2026-12-02.md"
    assert archive.is_file()
    assert len(handoff.splitlines()) <= 140
    assert "AGENT_HANDOFF_WAVES46_48_2026-12-02.md" in handoff
    assert "23.0.0" in handoff and "Wave 46-C" in handoff and "22.3.0" in handoff and "51" in handoff


# ------------------------------------------------------------------------------------------ 6. Real HTTP RBAC & SSE /api/stream
def test_real_server_http_rbac_403_live_launch_hub_isolation_and_sse_stream(server, root, phones, w49_frontier_state, monkeypatch):
    R, _v, vtok = phones
    R.add_viewer("Wave49 Terminal Seat", role="licensed")
    lic_tok = next(v["token"] for v in R.viewers() if v.get("role") == "licensed")

    # 1. OWNER_ONLY routes -> 403 for Viewer AND Licensed Seat, never 200
    for path in ("/api/admin/control-plane", "/api/logs", "/api/audit", "/api/account/raw", "/api/services"):
        code_v, _, _ = _req(server, path, headers={"X-APEX-Token": vtok})
        code_l, _, _ = _req(server, path, headers={"X-APEX-Token": lic_tok})
        assert code_v == 403, f"Viewer expected 403 on {path}, got {code_v}"
        assert code_l == 403, f"Licensed expected 403 on {path}, got {code_l}"

    # 2. /api/cockpit live_launch_hub reaches Owner only; stripped for Viewer; 403 for Licensed Seat
    lad = LAD.build_turn_on_ladder(manifest={"bot_count": 11, "bots": []})
    owner_cockpit = {
        "role": "owner",
        "grand_main_stack": {
            "available": True,
            "live_launch_hub": {
                "available": True,
                "max_profit_turn_on_ladder": lad,
                "frontiers_v2_suite": D._build_frontiers_v2_suite_summary(w49_frontier_state["state"]),
                "kill_status_11bot": D._kill_status_zero_cap_brief(ROOT),
            },
        },
    }
    monkeypatch.setattr(A2, "cockpit", lambda *a, **k: copy.deepcopy(owner_cockpit))
    code_o, body_o, _ = _req(server, "/api/cockpit", headers={"X-APEX-Token": TOKEN})
    assert code_o == 200
    parsed_o = json.loads(body_o)
    assert parsed_o["grand_main_stack"]["live_launch_hub"]["max_profit_turn_on_ladder"]["zero_cap_fleet_11_bots"]["total_bots"] == 11

    code_v, body_v, _ = _req(server, "/api/cockpit", headers={"X-APEX-Token": vtok})
    assert code_v == 200 and b"live_launch_hub" not in body_v and b"max_profit_turn_on_ladder" not in body_v

    code_l, body_l, _ = _req(server, "/api/cockpit", headers={"X-APEX-Token": lic_tok})
    assert code_l == 403 and b"live_launch_hub" not in body_l

    # 3. Live SSE /api/stream delivery via real HTTP socket + app_version == "26.10.2" + licensed firewall
    sample_snap = {
        "v": 1,
        "ok": True,
        "at": NOW_MS / 1000.0,
        "seq": 1,
        "poll_s": 5.0,
        "app_version": V.VERSION,
        "mids": {"mainnet": {"BTC": 97000.0}, "testnet": {"BTC": 97000.0}},
        "ctx": {"mainnet": {"BTC": {"mark": 97000.0, "funding": 0.0001}}, "testnet": {}},
        "top": ["BTC"],
        "movers24": [{"coin": "BTC", "chg": 1.2}],
        "accounts": {"mainnet": {"equity": 999999.0}},
        "fills": {"mainnet": [{"coin": "BTC", "sz": 1.0}]},
    }
    monkeypatch.setattr(ST.POLLER, "once", lambda: copy.deepcopy(sample_snap))

    # ?once=1 check for Owner vs Licensed Seat
    code_so, body_so, _ = _req(server, "/api/stream?once=1", headers={"X-APEX-Token": TOKEN})
    assert code_so == 200
    so_json = json.loads(body_so)
    assert so_json["app_version"] == "26.10.2" and "accounts" in so_json

    code_sl, body_sl, _ = _req(server, "/api/stream?once=1", headers={"X-APEX-Token": lic_tok})
    assert code_sl == 200
    sl_json = json.loads(body_sl)
    assert sl_json["app_version"] == "26.10.2" and "accounts" not in sl_json and "fills" not in sl_json

    # Real text/event-stream SSE framing check
    def _fake_serve(h, poller=None, view=None, still_ok=None, role="owner", **kwargs):
        snap = view(copy.deepcopy(sample_snap)) if view else copy.deepcopy(sample_snap)
        body = f"id: 1\nevent: tick\ndata: {json.dumps(snap)}\n\n".encode("utf-8")
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream; charset=utf-8")
        h.send_header("Cache-Control", "no-store")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)
        h.wfile.flush()

    monkeypatch.setattr(ST, "serve", _fake_serve)
    host, port = server.server_address[:2]
    conn = http.client.HTTPConnection(host, port, timeout=5)
    try:
        conn.request("GET", "/api/stream", headers={"X-APEX-Token": lic_tok})
        resp = conn.getresponse()
        assert resp.status == 200
        assert "text/event-stream" in (resp.getheader("Content-Type") or "")
        raw_sse = resp.read().decode("utf-8")
        assert "id: 1\n" in raw_sse and "event: tick\n" in raw_sse
        data_line = next(line[6:] for line in raw_sse.splitlines() if line.startswith("data: "))
        frame = json.loads(data_line)
        assert frame["app_version"] == "26.10.2" and "accounts" not in frame and "fills" not in frame
    finally:
        conn.close()

    # Wave 49-S6A topic envelopes are registered on apex.app.stream
    assert set(ST.TOPICS) >= {"pnl", "fleet", "risk", "alerts", "carry", "meme_shield"}


# ------------------------------------------------------------------------------------------ 7. Gate 8 Playwright Matrix
class _Gate8Stub:
    """Production-CSP HTTP stub supporting all 8 workspaces, 3 editions, 3 roles (owner/viewer/licensed), and SSE."""

    def __init__(self, state_dir: Path, evga_doc: dict[str, Any]) -> None:
        self.role = "owner"
        self.evga_doc = evga_doc
        self.f_sum = D._build_frontiers_v2_suite_summary(state_dir)
        self.napi = D._build_rust_napi_telemetry(state_dir)
        self.ks = D._kill_status_zero_cap_brief(ROOT)
        self.lad = LAD.build_turn_on_ladder(manifest={"bot_count": 11, "bots": []})
        self.candles = _candles()
        self.sse_sent = 0
        self.refused_403: list[tuple[str, str]] = []
        tpl = INDEX.read_text(encoding="utf-8")

        ov = _overview()
        ov["missed_frontiers_f01_f08"] = self.f_sum
        ov["rust_napi_telemetry"] = self.napi
        ov["kill_status"] = self.ks
        ov["estate_verticals_gap_audit"] = evga_doc
        ov["frontier_engines_v22_1"] = {
            "schema": D.FRONTIER_ENGINES_V22_1_SCHEMA,
            "version": V.VERSION,
            "available": True,
            "frontiers_v2_suite": self.f_sum,
            "rust_napi_telemetry": self.napi,
            "wave43_46_snapshots": {"available": False, "sealed_count": 0, "total_count": 8, "snapshots": {}},
        }
        self.overview = ov

        self.owner_cockpit = {
            "role": "owner",
            "workspaces": [],
            "grand_main_stack": {
                "available": True,
                "live_launch_hub": {
                    "available": True,
                    "max_profit_turn_on_ladder": self.lad,
                    "frontiers_v2_suite": self.f_sum,
                    "kill_status_11bot": self.ks,
                    "security_and_readiness": {"lock_sealed": True, "locked_file_count": 18, "mainnet_armed": False},
                },
            },
        }

        self.war_room = {
            "defcon": {"level": 5, "label": "DEFCON 5 · PEACETIME", "color": "#22c55e", "triggers": []},
            "profit_waterfall": self.lad["profit_waterfall"],
            "zero_cap_fleet_11_bots": self.lad["zero_cap_fleet_11_bots"],
            "gas_watchdog": {"status": "STANDBY", "chains": self.lad["profit_waterfall"]["gas_floor_targets"]},
            "data_origin": "PAPER_SHADOW_ONLY",
        }

        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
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
                if stub.role != "owner":
                    stub.refused_403.append((stub.role, urlparse(self.path).path))
                    return self._json(403, {"ok": False, "error": "view-only"})
                self._json(200, {"ok": True})

            def do_GET(self) -> None:  # noqa: N802
                u = urlparse(self.path)
                path, q = u.path, parse_qs(u.query)
                role = stub.role
                terminal = (
                    role == "licensed"
                    or (self.headers.get("X-APEX-Edition") or "").strip().lower() == "terminal"
                    or (q.get("edition") or [""])[0].strip().lower() == "terminal"
                )
                if path in ("/", "/v2", "/v2/"):
                    html_role = "viewer" if role in ("viewer", "licensed") else "owner"
                    page = (
                        tpl.replace("{{TOKEN}}", f"token-{role}")
                        .replace("{{VERSION}}", V.VERSION)
                        .replace("{{ROLE}}", html_role)
                        .replace("{{WHO}}", role)
                    )
                    return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")

                if path.startswith("/api/"):
                    if terminal and path not in S.LICENSED_ALLOWED_GET_PATHS:
                        stub.refused_403.append((role, path))
                        return self._json(403, {"ok": False, "error": "endpoint restricted in APEX TERMINAL licensed edition"})
                    if role != "owner" and path in S.OWNER_ONLY:
                        stub.refused_403.append((role, path))
                        return self._json(403, {"ok": False, "error": "owner-only endpoint (view-only link)"})

                    def project(p: str, obj: Any) -> Any:
                        if terminal:
                            return S.for_licensed(p, obj)
                        if role == "viewer":
                            return S.for_viewer(p, obj)
                        return obj

                    if path == "/api/stream":
                        frame = {
                            "v": 1,
                            "ok": True,
                            "at": time.time(),
                            "seq": 1,
                            "poll_s": 5.0,
                            "app_version": V.VERSION,
                            "mids": {"mainnet": {"BTC": 97000.0, "ETH": 3500.0, "SOL": 210.0}},
                            "ctx": {"mainnet": {"BTC": {"mark": 97000.0, "funding": 0.0001}}},
                            "top": ["BTC", "ETH", "SOL"],
                            "movers24": [{"coin": "BTC", "chg": 1.4}],
                            "accounts": {"mainnet": {"equity": 100000.0, "positions": []}},
                        }
                        if "once" in q:
                            return self._json(200, project(path, frame))
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Content-Security-Policy", CSP)
                        self.end_headers()
                        try:
                            for seq in range(1, 4):
                                frame["seq"] = seq
                                payload = project(path, copy.deepcopy(frame))
                                self.wfile.write(f"id: {seq}\nevent: tick\ndata: {json.dumps(payload)}\n\n".encode("utf-8"))
                                self.wfile.flush()
                                stub.sse_sent += 1
                                time.sleep(0.15)
                        except OSError:
                            pass
                        return

                    responses: dict[str, Any] = {
                        "/api/ping": {"ok": True, "app": "apex-control-center", "version": V.VERSION, "app_build": V.VERSION},
                        "/api/overview": stub.overview,
                        "/api/cockpit": stub.owner_cockpit,
                        "/api/war-room": stub.war_room,
                        "/api/strategies": {"rows": {}, "stacks": [], "dynamic": {}, "desk": {}},
                        "/api/runners": {"runners": []},
                        "/api/desk": {"mainnet_armed": False, "active": "mainnet", "live": {"ok": False, "error": "disarmed"}, "open": [], "closed": []},
                        "/api/mainnet": {"armed": False, "halt": False, "flatten": False, "config": {"cap_usd": 250000}, "readiness": {"ready": False, "items": []}},
                        "/api/candles": {"ok": True, "candles": stub.candles, "source": "fixture"},
                        "/api/depth": {"ok": True, "bids": [[96990.0, 1.0]], "asks": [[97010.0, 1.0]], "analytics": {"spread_bp": 2.0, "micro_price": 97000.0}},
                        "/api/apex2": {"intafaced_mm": {"modules": [], "ready_modules": 0, "total_modules": 0}, "investor_tearsheet": {"cagr": 0.42}, "cross_venue_matrix": {"spreads": [], "hl_funding_leaders": []}},
                        "/api/options": {"available": True, "underlying": "BTC", "venue": "deribit", "static_arbitrage": {"is_arbitrage_free": True}, "term_structure": [], "surface_grid": [], "skew_arb_signal": {}},
                        "/api/venues/connectivity": {"venues": [], "ready_count": 0, "total_count": 14},
                        "/api/services": {"ok": True, "services": [], "intel_workbench": stub.overview.get("intel_workbench", {}), "kill_status": stub.ks},
                        "/api/admin/control-plane": {"ok": True, "tenants": [], "mrr_usd": 0, "audit_chain_ok": True, "license_seats": []},
                        "/api/arsenal": {"available": True, "engines": [], "wave49_frontiers_suite": stub.f_sum},
                        "/api/portfolio": {"accounts": [], "plans": []},
                        "/api/controls": {"controls": [], "switches": []},
                        "/api/ddq": {"available": True, "sections": []},
                        "/api/sim-studio": {"available": True, "scenarios": []},
                        "/api/predictions": {"available": True, "markets": []},
                        "/api/research": {"trials": [], "count": 320},
                        "/api/docs": {"files": []},
                        "/api/guide": {"sections": []},
                        "/api/logs": {"lines": []},
                        "/api/audit": {"entries": []},
                    }
                    body = responses.get(path, {"ok": True})
                    return self._json(200, project(path, copy.deepcopy(body)))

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

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def _assert_clean_page(page: Any, errors: Any, label: str) -> str:
    _no_overflow(page, label)
    txt = page.evaluate("() => document.body.innerText || ''")
    stale = STALE_VISIBLE_RE.findall(txt)
    assert not stale, f"{label} has visible stale string(s): {stale}"
    assert errors == [] and _real_failures(errors) == [], f"{label} console/page/network errors: {errors}"
    return txt


def test_gate8_playwright_all_8_workspaces_3_editions_3_roles_3_viewports_behind_csp(w49_frontier_state):
    pw = pytest.importorskip("playwright.sync_api")
    stub = _Gate8Stub(w49_frontier_state["state"], w49_frontier_state["evga_wire"])
    viewports = (
        ("desktop_1440", {"width": 1440, "height": 900}),
        ("laptop_1280", {"width": 1280, "height": 800}),
        ("mobile_390", {"width": 390, "height": 844}),
    )
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for vp_name, vp in viewports:
                    # 1. OWNER in APEX PRIME — ALL 8 Workspaces + War Room + Wave 49 Panels + SSE + Ctrl+K
                    stub.role = "owner"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('prime'));")
                    _go(page, stub.url, "#/home")
                    page.wait_for_selector("#view", state="attached", timeout=20000)
                    page.wait_for_function("() => document.querySelector('#brand-edition')?.textContent?.includes('v26.10.2')", timeout=15000)
                    # Verify live SSE delivery into Chromium
                    page.wait_for_function(
                        "() => window.ApexLive && window.ApexLive.state && window.ApexLive.state.snap && window.ApexLive.state.snap.app_version === '26.10.2'",
                        timeout=15000,
                    )
                    _assert_clean_page(page, errors, f"{vp_name} owner prime #/home")

                    for ws_name, route_hash in ALL_8_WORKSPACES_OWNER[1:]:
                        page.evaluate("(h) => { location.hash = h; }", route_hash)
                        page.wait_for_timeout(350)
                        if route_hash == "#/strategies/stacks":
                            page.wait_for_selector('[data-turn-on-ladder="1"]', state="visible", timeout=15000)
                            assert page.locator('[data-turn-on-ladder="1"] [data-ladder-stage]').count() == 8
                            assert page.locator('[data-turn-on-ladder="1"] [data-ladder-rungs="1"]').count() == 1
                        elif route_hash == "#/risk/limits":
                            page.wait_for_selector('[data-v23-fleet-rust-panel="1"]', state="visible", timeout=15000)
                            page.wait_for_selector('[data-v23-frontiers-truth="1"]', state="visible", timeout=15000)
                        elif route_hash == "#/risk/warroom":
                            page.wait_for_selector('[data-v23-profit-gas-card="1"]', state="visible", timeout=15000)
                        _assert_clean_page(page, errors, f"{vp_name} owner prime {ws_name} ({route_hash})")

                    # Verify Ctrl+K palette resolves Wave 49 mnemonics on desktop
                    if vp_name == "desktop_1440":
                        page.keyboard.press("Control+k")
                        page.wait_for_selector("#cmdk-input", state="visible", timeout=5000)
                        for mnemonic in ("FRONTIERS", "RATEMAP", "FLEET11", "LADDER", "WATERFALL"):
                            page.fill("#cmdk-input", mnemonic)
                            page.wait_for_timeout(120)
                            res_txt = page.locator("#cmdk-list").inner_text()
                            assert mnemonic in res_txt, f"Ctrl+K missing mnemonic {mnemonic}: {res_txt[:200]}"
                        page.keyboard.press("Escape")
                    ctx.close()

                    # 2. OWNER in INTAFACED Edition
                    stub.role = "owner"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('intafaced'));")
                    _go(page, stub.url, "#/intafaced")
                    page.wait_for_selector("#view", state="attached", timeout=20000)
                    page.wait_for_timeout(350)
                    assert page.locator("#brand-edition").text_content().startswith("APEX INTAFACED · v26.10.2")
                    _assert_clean_page(page, errors, f"{vp_name} owner intafaced #/intafaced")
                    ctx.close()

                    # 3. VIEWER in APEX PRIME — non-owner workspaces clean, zero ladder / live_launch_hub, #/admin blocked
                    stub.role = "viewer"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('prime'));")
                    _go(page, stub.url, "#/home")
                    page.wait_for_selector("#view", state="attached", timeout=20000)
                    page.wait_for_timeout(350)
                    _assert_clean_page(page, errors, f"{vp_name} viewer prime #/home")
                    for ws_name, route_hash in VIEWER_WORKSPACES[1:]:
                        page.evaluate("(h) => { location.hash = h; }", route_hash)
                        page.wait_for_timeout(300)
                        assert page.locator('[data-turn-on-ladder="1"]').count() == 0, f"Viewer saw ladder on {route_hash}"
                        _assert_clean_page(page, errors, f"{vp_name} viewer prime {ws_name} ({route_hash})")
                    # Viewer attempting #/admin gets redirected away from admin
                    page.evaluate("() => { location.hash = '#/admin'; }")
                    page.wait_for_timeout(300)
                    assert not page.evaluate("() => location.hash.startsWith('#/admin')")
                    _assert_clean_page(page, errors, f"{vp_name} viewer prime admin redirect")
                    ctx.close()

                    # 4. LICENSED SEAT in APEX TERMINAL Edition — IP firewall enforced across routes
                    stub.role = "licensed"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('terminal'));")
                    _go(page, stub.url, "#/licensed")
                    page.wait_for_selector("#view", state="attached", timeout=20000)
                    page.wait_for_timeout(350)
                    assert page.locator("#brand-edition").text_content().startswith("APEX TERMINAL · v26.10.2")
                    for lic_route in ("#/licensed", "#/licensed/markets", "#/licensed/algos", "#/licensed/costs"):
                        page.evaluate("(h) => { location.hash = h; }", lic_route)
                        page.wait_for_timeout(250)
                        assert page.locator('[data-turn-on-ladder="1"]').count() == 0
                        assert page.locator('[data-v23-fleet-rust-panel="1"]').count() == 0
                        assert page.locator('[data-v23-frontiers-truth="1"]').count() == 0
                        _assert_clean_page(page, errors, f"{vp_name} licensed terminal {lic_route}")
                    # Attempting owner / internal routes redirects back to #/licensed
                    for blocked in ("#/admin", "#/strategies/stacks", "#/intafaced"):
                        page.evaluate("(h) => { location.hash = h; }", blocked)
                        page.wait_for_timeout(250)
                        assert page.evaluate("() => location.hash.startsWith('#/licensed')"), f"Terminal escaped firewall on {blocked}"
                    _assert_clean_page(page, errors, f"{vp_name} licensed terminal firewall check")
                    ctx.close()

                assert stub.sse_sent >= 1, "SSE /api/stream must deliver live events during Gate 8 Chromium run"
            finally:
                browser.close()
    finally:
        stub.close()


# ------------------------------------------------------------------------------------------ 8. Security Audit & Pure Lane A
def test_security_audit_7_of_7_pass_and_capstone_files_are_pure_lane_a():
    report = SA.run_audit(ROOT)
    assert report["ok"] is True and report["critical_violations"] == [] and len(report["checks"]) == 7, report
    assert all(c["passed"] for c in report["checks"].values()), report["checks"]
    res = LG.evaluate_paths(list(CAPSTONE_LANE_A_FILES))
    assert res["ok"] is True and res["verdict"] == "PASS_LANE_A" and res["lane_b_files"] == [], res
