"""Wave 35-D (Pure Lane A) tests: Control Center v21.15.0 (`apex-shell-v21-15`)
22-Stage Live Refresh + Zero-Collateral-First Go-Live Command, Causal OOS
Cherry-Picked Max-Profit Inline SVG Performance Dashboard, Unified All-Strategies
Performance Ledger, 23-Strategy Retired Resurrection Lab & 16-Pillar Gap Map.
"""
from __future__ import annotations

import hashlib
import http.server
import json
import mimetypes
import re
import shutil
import socketserver
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parent.parent
V2 = ROOT / "apex" / "app" / "static" / "v2"
SW_JS = ROOT / "apex" / "app" / "static" / "sw.js"

from apex import estate_verticals_gap_auditor as EVGA  # noqa: E402
from apex import max_profit_cherry_pick_allocator as MPCP  # noqa: E402
from apex import retired_strategy_resurrection_lab as RRL  # noqa: E402
from apex import security_audit as SA  # noqa: E402
from apex import strategy_performance_ledger as SPL  # noqa: E402
from apex.app import data as D  # noqa: E402
from apex.app import version as V  # noqa: E402
from scripts import refresh_live_master_app as RLM  # noqa: E402

NEW_6_STAGE_FILES = (
    ("retired_resurrection_lab.json", "apex.retired_resurrection_lab.v1", "retired_resurrection_lab"),
    ("max_profit_verticals.json", "apex.max_profit_verticals.v1", "max_profit_verticals"),
    ("strategy_performance_ledger.json", "apex.strategy_performance_ledger.v1", "strategy_performance_ledger"),
    ("max_profit_cherry_pick.json", "apex.max_profit_cherry_pick.v1", "max_profit_cherry_pick"),
    ("estate_verticals_gap_audit.json", "apex.estate_verticals_gap_audit.v1", "estate_verticals_gap_audit"),
    ("zero_collateral_golive.json", "apex.zero_collateral_golive.v1", "zero_collateral_golive"),
)

EXPECTED_LIVE_TRACK_TABS = [
    "all",
    "couplings",
    "fleet",
    "venues",
    "neural",
    "estate",
    "secrets",
    "pods",
    "exchanges",
    "zero_cap",
    "cherry_pick",
    "perf_ledger",
    "resurrection",
    "venues_14",
]


def _assert_no_raw_floats(obj: Any, path: str = "$") -> None:
    if isinstance(obj, float):
        raise AssertionError(f"Raw float found at {path}: {obj!r}")
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_raw_floats(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _assert_no_raw_floats(v, f"{path}[{i}]")


def _verify_canonical_sha256(doc: dict[str, Any]) -> bool:
    digest = str(doc.get("snapshot_sha256") or "")
    if len(digest) != 64:
        return False
    body = {k: v for k, v in doc.items() if k not in ("snapshot_sha256", "integrity_sha256")}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest() == digest


@pytest.fixture(scope="module")
def w35d_refresh_bundle(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Run all 22 stages once in offline-only mode into an isolated temp directory."""
    state_dir = tmp_path_factory.mktemp("w35d_v21_15_state")
    now_ms = 1_796_000_000_000
    report = RLM.run_live_master_refresh(
        state_dir=state_dir,
        repo_root=ROOT,
        offline_only=True,
        now_ms=now_ms,
        run_solana_bench=False,
    )
    summary_snap = D.intel_summary_snapshot(state_dir / "intel_summary.json")
    return {
        "state_dir": state_dir,
        "report": report,
        "summary_snap": summary_snap,
    }


# ------------------------------------------------------------------ 1. 22-Stage Refresh Wiring & Integrity
def test_22_stage_offline_refresh_outputs_zero_float_sha_verified(w35d_refresh_bundle: dict[str, Any]):
    state_dir: Path = w35d_refresh_bundle["state_dir"]
    report: dict[str, Any] = w35d_refresh_bundle["report"]

    assert report["schema"] == "apex.live_master_refresh_report.v1"
    assert report["paper_shadow_only"] is True
    assert report["live_order_capable"] is False
    assert report["offline_only"] is True
    assert report["stages_completed"] == 51  # Wave 46-C: 26 core + 13 frontier-engine + 4 public-recorder + 8 Wave 43-46 stages
    assert report["stages_total"] == 51
    # Only BENCH_SKIPPED is allowed when run_solana_bench=False
    non_bench_errors = {k: v for k, v in report["isolated_errors"].items() if v != "BENCH_SKIPPED"}
    assert non_bench_errors == {}, f"Unexpected isolated errors: {non_bench_errors}"
    assert not (state_dir / "mainnet" / "ARMED").exists()
    assert (state_dir / "tuesday_golive.json").is_file()
    assert report["tuesday_golive"] is not None

    for fname, expected_schema, report_key in NEW_6_STAGE_FILES:
        fp = state_dir / fname
        assert fp.is_file(), f"Missing Wave 35-D snapshot: {fname}"
        doc = json.loads(fp.read_text(encoding="utf-8"))
        assert doc["schema"] == expected_schema
        assert doc["paper_shadow_only"] is True
        assert doc["live_order_capable"] is False
        _assert_no_raw_floats(doc, fname)
        assert _verify_canonical_sha256(doc), f"SHA-256 mismatch for {fname}"
        assert report[report_key] is not None
        assert report[report_key]["sha12"] == doc["snapshot_sha256"][:12]

    # Native module integrity verifiers pass on persisted files
    assert RRL.verify_resurrection_snapshot(json.loads((state_dir / "retired_resurrection_lab.json").read_text(encoding="utf-8"))) is True
    assert SPL.verify_ledger_snapshot(json.loads((state_dir / "strategy_performance_ledger.json").read_text(encoding="utf-8"))) is True
    assert MPCP.verify_snapshot_sha256(json.loads((state_dir / "max_profit_cherry_pick.json").read_text(encoding="utf-8"))) is True
    assert EVGA.verify_snapshot_integrity(json.loads((state_dir / "estate_verticals_gap_audit.json").read_text(encoding="utf-8"))) is True

    # Stage 22 verified upstream artifacts
    zc_doc = json.loads((state_dir / "zero_collateral_golive.json").read_text(encoding="utf-8"))
    assert zc_doc["evidence_status"] == "VERIFIED_SNAPSHOT"
    assert len(zc_doc["stage_1_zero_collateral"]) == 7
    assert len(zc_doc["stage_2_delta_neutral"]) == 5
    assert len(zc_doc["stage_3_high_alpha_directional"]) == 3
    assert len(zc_doc["ordered_rollout_steps"]) == 8


# ------------------------------------------------------------------ 2. Viewer-Safe data.py Loaders & Redaction
def test_data_loaders_wired_into_intel_summary_and_fail_closed(
    w35d_refresh_bundle: dict[str, Any],
    tmp_path: Path,
):
    snap = w35d_refresh_bundle["summary_snap"]
    assert snap["available"] is True

    rr = snap["retired_resurrection_lab"]
    assert rr["available"] is True
    assert len(rr["results"]) == 23
    assert rr["causality_proof"]["all_ok"] is True

    vt = snap["max_profit_verticals"]
    assert vt["available"] is True
    assert len(vt["verticals"]) == 10
    assert all("daily_returns" not in v for v in vt["verticals"])

    pl = snap["strategy_performance_ledger"]
    assert pl["available"] is True
    assert len(pl["strategy_rows"]) >= 140
    assert len(pl["equity_curve"]) >= 40
    # Strict allowlist: never emit module_path / raw file paths
    assert all("module_path" not in r for r in pl["strategy_rows"])

    cp = snap["max_profit_cherry_pick"]
    assert cp["available"] is True
    assert len(cp["portfolios"]) == 6
    assert cp["portfolios"]["P5_INSAMPLE_ORACLE_CHERRY_PICK"]["in_sample_tag"] == "IN_SAMPLE_UPPER_BOUND_NOT_TRADEABLE"
    assert len(cp["individual_strategies"]) == 25
    assert len(cp["equity_curve"]) >= 40
    assert cp["collateral_overlay_comparison"]["blended_into_alpha"] is False
    assert cp["collateral_overlay_comparison"]["overlay_bps_per_year"] == pytest.approx(602.04, abs=0.5)

    pg = snap["estate_verticals_gap_audit"]
    assert pg["available"] is True
    assert len(pg["pillars"]) == 16
    assert len(pg["data_lake"]["domains"]) == 20
    assert len(pg["missed_frontiers"]) == 8

    zc = snap["zero_collateral_golive"]
    assert zc["available"] is True
    assert len(zc["stage_1_zero_collateral"]) == 7
    assert len(zc["stage_2_delta_neutral"]) == 5
    assert len(zc["stage_3_high_alpha_directional"]) == 3
    assert len(zc["anti_self_sabotage_audit"]["HARD_LINES_NEVER_WEAKEN"]) == 5
    assert len(zc["anti_self_sabotage_audit"]["SELF_SABOTAGE_FRICTION_IDENTIFIED"]) == 7
    assert len(zc["ordered_rollout_steps"]) == 8

    # Missing files fail closed cleanly
    for fn in (
        D.retired_resurrection_lab_snapshot,
        D.max_profit_verticals_snapshot,
        D.strategy_performance_ledger_snapshot,
        D.max_profit_cherry_pick_snapshot,
        D.estate_verticals_gap_audit_snapshot,
        D.zero_collateral_golive_snapshot,
    ):
        missing = fn(tmp_path / "does_not_exist.json")
        assert missing["available"] is False
        assert missing["status"] == "OFFLINE_NO_SNAPSHOT"

    # Corrupt / unsafe live_order_capable=True payloads fail closed
    bad_file = tmp_path / "unsafe.json"
    bad_file.write_text(
        json.dumps({"schema": "apex.zero_collateral_golive.v1", "paper_shadow_only": True, "live_order_capable": True}),
        encoding="utf-8",
    )
    bad_res = D.zero_collateral_golive_snapshot(bad_file)
    assert bad_res["available"] is False
    assert bad_res["status"] == "INVALID"

    # Redaction test across sensitive patterns (host paths, URLs, 0x wallet, API secret, XSS)
    poison_text = (
        "Check C:\\Users\\Admin\\keys.env and /home/ops/.env and https://evil.example/leak "
        "wallet 0x1234567890abcdef1234567890abcdef12345678 secret sk-proj-AbCdEfGhIjKlMnOpQrStUv "
        "<script>alert(1)</script> safe summary"
    )
    poison_path = tmp_path / "poison_zc.json"
    poison_path.write_text(
        json.dumps({
            "schema": "apex.zero_collateral_golive.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "as_of_ms": 1_796_000_000_000,
            "evidence_status": "VERIFIED_SNAPSHOT",
            "stage_1_zero_collateral": [{
                "system_id": "ZC01_EVM_ATOMIC_FLASH_MEV",
                "code_complete": True,
                "extraction_upside_note": poison_text,
                "exact_remaining_blockers": [{"step": 1, "action": poison_text}],
                "readiness_score_pct": "50.0",
                "gas_only_usd": "250",
            }],
            "stage_2_delta_neutral": [],
            "stage_3_high_alpha_directional": [],
            "anti_self_sabotage_audit": {"HARD_LINES_NEVER_WEAKEN": [], "SELF_SABOTAGE_FRICTION_IDENTIFIED": []},
            "ordered_rollout_steps": [],
            "snapshot_sha256": "a" * 64,
        }),
        encoding="utf-8",
    )
    redacted = D.zero_collateral_golive_snapshot(poison_path)
    blob = json.dumps(redacted)
    assert "C:\\Users\\Admin" not in blob
    assert "/home/ops/.env" not in blob
    assert "evil.example" not in blob
    assert "0x1234567890abcdef1234567890abcdef12345678" not in blob
    assert "sk-proj-AbCdEfGhIjKlMnOpQrStUv" not in blob
    assert "<script>" not in blob.lower()


# ------------------------------------------------------------------ 3. Node VM UI Rendering, SVG, Viewer & HideBalance
def test_node_vm_renders_all_5_v21_15_modules_svg_and_12_tabs(w35d_refresh_bundle: dict[str, Any]):
    node = shutil.which("node")
    assert node, "Node.js is required for JS VM verification"

    snap = w35d_refresh_bundle["summary_snap"]
    payload_json = json.dumps({"intel_summary": snap})
    script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[1], "utf8");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const ctx = { window: {}, globalThis: {}, console };
ctx.window = ctx;
ctx.globalThis = ctx;
vm.runInNewContext(code, ctx);
const IW = ctx.ApexIntelWorkbench;

const tabHtmls = {};
for (const t of IW.LIVE_TRACK_TABS) {
  tabHtmls[t] = IW.renderLiveTrackingPanelHtml(payload, { ltTab: t, hideBalance: false, viewer: false });
}

const out = {
  version: IW.version,
  tabs: IW.LIVE_TRACK_TABS,
  zcOwner: IW.renderZeroCollateralRolloutHtml(payload, { viewer: false, hideBalance: false }),
  zcViewer: IW.renderZeroCollateralRolloutHtml(payload, { viewer: true, hideBalance: true }),
  cpFull: IW.renderCherryPickDashboardHtml(payload, { viewer: false, hideBalance: false }),
  cpOffline: IW.renderCherryPickDashboardHtml({}, { viewer: false, hideBalance: false }),
  perfFull: IW.renderUnifiedPerfLedgerHtml(payload, { viewer: false, hideBalance: false }),
  perfMasked: IW.renderUnifiedPerfLedgerHtml(payload, { viewer: false, hideBalance: true }),
  perfFiltered: IW.renderUnifiedPerfLedgerResultsHtml(payload, { category: "RETIRED_ARCHIVED", search: "", provenance: "ALL" }),
  rrlFull: IW.renderResurrectionLabHtml(payload, { viewer: false, hideBalance: false }),
  pillarsFull: IW.renderPillarsGapMapHtml(payload, { viewer: false, hideBalance: false }),
  homeNeural: IW.renderHomeUpgradeDeckHtml(payload, { isNeuralRoute: true, viewer: false, hideBalance: false }),
  homeViewer: IW.renderHomeUpgradeDeckHtml(payload, { isNeuralRoute: true, viewer: true, hideBalance: true }),
  tabHtmls,
};
process.stdout.write(JSON.stringify(out));
"""
    res = subprocess.run(
        [node, "-e", script, str(V2 / "intel_workbench.js")],
        input=payload_json,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=True,
    )
    out = json.loads(res.stdout)
    assert out["version"] == "26.10.1"
    assert out["tabs"] == EXPECTED_LIVE_TRACK_TABS

    # 1. Zero-Collateral Rollout
    assert 'data-v21-15-zero-cap-rollout="1"' in out["zcOwner"]
    assert "ZC01_EVM_ATOMIC_FLASH_MEV" in out["zcOwner"]
    assert "DN01_COLLATERAL_STACKING_YIELD_RAIL" in out["zcOwner"]
    assert "HA01_HL_MAINNET_CORE_16_FILES" in out["zcOwner"]
    assert 'data-v21-15-anti-sabotage="1"' in out["zcOwner"]
    assert 'data-v21-15-rollout-playbook="1"' in out["zcOwner"]
    assert "#/treasury/golive" in out["zcOwner"]
    assert "#/treasury/golive" not in out["zcViewer"]
    assert "••••" in out["zcViewer"]
    assert "data-act=" not in out["zcOwner"]

    # 2. Cherry-Pick SVG Dashboard
    cp_html = out["cpFull"]
    assert 'data-v21-15-cherry-pick-chart="1"' in cp_html
    assert 'data-v21-15-svg-equity="1"' in cp_html
    assert 'data-v21-15-svg-dd="1"' in cp_html
    assert "<polyline" in cp_html
    assert "IN_SAMPLE_UPPER_BOUND_NOT_TRADEABLE" in cp_html
    assert "602.04" in cp_html
    assert "http://" not in cp_html and "https://" not in cp_html and "xmlns=" not in cp_html
    assert 'data-v21-15-svg-equity="1"' in out["cpOffline"]

    # 3. Unified Performance Ledger & 10 Verticals
    assert 'data-v21-15-perf-ledger="1"' in out["perfFull"]
    assert 'data-v21-15-meta-svg="1"' in out["perfFull"]
    assert 'data-v21-15-verticals-table="1"' in out["perfFull"]
    assert "V01_INTRADAY_1H_TREND_BREAKOUT" in out["perfFull"]
    assert out["perfFiltered"]["shownCount"] == 23

    # 4. Resurrection Lab
    assert 'data-v21-15-resurrection-lab="1"' in out["rrlFull"]
    assert "STILL_FAILED_CONFIRMED" in out["rrlFull"]
    assert 'data-rrl-verdict="COMPANION_HARNESS_LINKED"' in out["rrlFull"]
    assert "COMPANION HARNESS LINKED" in out["rrlFull"]

    # 5. 16-Pillar Estate & Missed Profit Map
    assert 'data-v21-15-pillars-gap="1"' in out["pillarsFull"]
    assert 'data-v21-15-pillar-card="P01"' in out["pillarsFull"]
    assert 'data-v21-15-pillar-card="P16"' in out["pillarsFull"]
    assert 'data-v21-15-datalake="1"' in out["pillarsFull"]
    assert 'data-v21-15-missed-frontiers="1"' in out["pillarsFull"]

    # All 13 tabs render cleanly with zero data-act
    for t in EXPECTED_LIVE_TRACK_TABS:
        assert f'data-lt-active-tab="{t}"' in out["tabHtmls"][t]
        assert "data-act=" not in out["tabHtmls"][t]

    # Home Neural + Viewer Isolation
    assert 'data-v21-15-zero-cap-rollout="1"' in out["homeNeural"]
    assert 'data-v21-15-cherry-pick-chart="1"' in out["homeNeural"]
    assert 'data-v21-15-pillars-gap="1"' in out["homeNeural"]
    assert "#/treasury/golive" not in out["homeViewer"]
    assert "data-act=" not in out["homeViewer"]


# ------------------------------------------------------------------ 4. Playwright Headless Chromium Desktop + Mobile E2E
def test_playwright_v21_15_desktop_mobile_svg_tabs_filters_and_viewer_isolation(
    w35d_refresh_bundle: dict[str, Any],
):
    pw = pytest.importorskip("playwright.sync_api")

    snap = w35d_refresh_bundle["summary_snap"]
    index_html_tpl = (V2 / "index.html").read_text(encoding="utf-8")

    overview_payload = {
        "version": V.VERSION,
        "intel_summary": snap,
        "intel_workbench": {
            "overall_status": "OK",
            "present_count": 23,
            "total_verticals": 23,
            "intel_summary": snap,
        },
        "health": {"bad": []},
        "flags": [],
        "notices": [],
    }
    api_payloads: dict[str, Any] = {
        "/api/overview": overview_payload,
        "/api/services": {"intel_workbench": overview_payload["intel_workbench"], "items": []},
        "/api/desk": {"mainnet_armed": False, "live": {"ok": False}, "mainnet": {"ok": False}, "open": [], "closed": []},
        "/api/runners": {"rows": []},
        "/api/mainnet": {"armed": False, "halt": False, "flatten": False, "config": {"cap_usd": 5000}},
        "/api/apex2": {"oms_switches": {"on_count": 0, "total_count": 21, "switches": []}, "trials": 320, "venues": []},
        "/api/cockpit": {"workspaces": [], "grand_main_stack": None},
        "/api/venues/connectivity": {"venues": []},
        "/api/strategies": {"rows": {}, "stacks": [], "dynamic": {}, "desk": {}, "forward_only": [], "retired": [], "overview": [], "notices": []},
        "/api/papers": {"books": []},
        "/api/arsenal": {"groups": [], "total": 0},
        "/api/portfolio": {"accounts": [], "returns": {}, "plans": []},
        "/api/kill_status": {"mainnet": {}, "testnet": {}, "emergency_runbook": []},
        "/api/audit": {"rows": []},
        "/api/ping": {"ok": True, "version": V.VERSION},
        "/api/stream": {"ok": True, "mids": {}, "fills": [], "alerts": []},
    }
    role_box = {"role": "owner"}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path in ("/", "/v2", "/v2/"):
                role = role_box["role"]
                body = (
                    index_html_tpl
                    .replace("{{TOKEN}}", "test-token")
                    .replace("{{VERSION}}", V.VERSION)
                    .replace("{{ROLE}}", role)
                    .replace("{{WHO}}", "LP" if role == "viewer" else "owner")
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/stream":
                body = b": ok\n\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path.startswith("/api/"):
                body = json.dumps(api_payloads.get(path, {})).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path.startswith("/v2/"):
                asset = (V2 / path[len("/v2/"):]).resolve()
                if asset.is_file() and str(asset).startswith(str(V2.resolve())):
                    data = asset.read_bytes()
                    ctype, _ = mimetypes.guess_type(str(asset))
                    self.send_response(200)
                    self.send_header("Content-Type", ctype or "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

            if path.startswith("/static/"):
                static_root = (ROOT / "apex" / "app" / "static").resolve()
                asset = (static_root / path[len("/static/"):]).resolve()
                if asset.is_file() and str(asset).startswith(str(static_root)):
                    data = asset.read_bytes()
                    ctype, _ = mimetypes.guess_type(str(asset))
                    self.send_response(200)
                    self.send_header("Content-Type", ctype or "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

            self.send_response(204)
            self.end_headers()

    class _ReuseServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True

    httpd = _ReuseServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"

    routes = (
        "#/home/launch",
        "#/home/overview",
        "#/home/neural",
        "#/strategies/stacks",
        "#/strategies/arsenal",
        "#/risk/overview",
    )

    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for vp_name, vp in (("desktop", {"width": 1440, "height": 900}), ("mobile", {"width": 390, "height": 844})):
                    role_box["role"] = "owner"
                    ctx = browser.new_context(viewport=vp, service_workers="block")
                    page = ctx.new_page()
                    console_errors: list[str] = []
                    page_errors: list[str] = []
                    page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
                    page.on("pageerror", lambda err: page_errors.append(str(err)))

                    for route_hash in routes:
                        page.goto(f"{base_url}/{route_hash}", wait_until="domcontentloaded", timeout=20000)
                        page.wait_for_selector('[data-v21-14-page-explainer="1"]', state="visible", timeout=15000)

                        if route_hash in ("#/home/launch", "#/home/overview", "#/home/neural"):
                            page.wait_for_selector('[data-v21-15-zero-cap-rollout="1"]', state="visible", timeout=15000)
                            page.wait_for_selector('[data-v21-15-cherry-kpi="1"]', state="visible", timeout=15000)
                            page.wait_for_selector('[data-v21-13-home-command="1"]', state="visible", timeout=15000)
                            page.wait_for_selector('[data-v21-14-system-map="1"]', state="visible", timeout=15000)
                        if route_hash == "#/home/launch":
                            page.wait_for_selector("#fv-home-launch-hub", state="attached", timeout=15000)
                        if route_hash == "#/home/neural":
                            page.wait_for_selector('[data-v21-15-cherry-pick-chart="1"]', state="visible", timeout=15000)
                            page.wait_for_selector('[data-v21-15-pillars-gap="1"]', state="visible", timeout=15000)
                            svg_boxes = page.evaluate(
                                """() => {
                                    const eq = document.querySelector('[data-v21-15-svg-equity="1"]');
                                    const dd = document.querySelector('[data-v21-15-svg-dd="1"]');
                                    const eb = eq ? eq.getBoundingClientRect() : null;
                                    const db = dd ? dd.getBoundingClientRect() : null;
                                    return {
                                      eqW: eb ? eb.width : 0, eqH: eb ? eb.height : 0,
                                      ddW: db ? db.width : 0, ddH: db ? db.height : 0
                                    };
                                }"""
                            )
                            assert svg_boxes["eqW"] > 200 and svg_boxes["eqH"] > 60, f"{vp_name} equity SVG box invalid: {svg_boxes}"
                            assert svg_boxes["ddW"] > 200 and svg_boxes["ddH"] > 30, f"{vp_name} dd SVG box invalid: {svg_boxes}"
                        if route_hash == "#/strategies/stacks":
                            page.wait_for_selector('[data-v21-15-cherry-pick-chart="1"]', state="visible", timeout=15000)
                            page.wait_for_selector('[data-v21-15-perf-ledger="1"]', state="visible", timeout=15000)
                            page.wait_for_selector('[data-v21-15-pillars-gap="1"]', state="visible", timeout=15000)
                            meta_box = page.evaluate(
                                "() => { const el = document.querySelector('[data-v21-15-meta-svg=\"1\"]'); const r = el ? el.getBoundingClientRect() : null; return r ? {w: r.width, h: r.height} : {w: 0, h: 0}; }"
                            )
                            assert meta_box["w"] > 200 and meta_box["h"] > 50, f"{vp_name} meta SVG invalid: {meta_box}"
                        if route_hash == "#/strategies/arsenal":
                            page.wait_for_selector('[data-v21-15-perf-ledger="1"]', state="visible", timeout=15000)
                            page.wait_for_selector('[data-v21-15-resurrection-lab="1"]', state="visible", timeout=15000)

                        dims = page.evaluate(
                            "() => ({ innerWidth: window.innerWidth, docScroll: document.documentElement.scrollWidth, bodyScroll: document.body.scrollWidth })"
                        )
                        assert dims["docScroll"] <= dims["innerWidth"], f"{vp_name} {route_hash} doc overflow: {dims}"
                        assert dims["bodyScroll"] <= dims["innerWidth"], f"{vp_name} {route_hash} body overflow: {dims}"

                    # Interactive check 1: All 12+1 [data-lt-tab] buttons switch cleanly on #/home/neural
                    page.goto(f"{base_url}/#/home/neural", wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_selector('[data-lt-tab="zero_cap"]', state="visible", timeout=15000)
                    assert page.locator("[data-lt-tab]").count() == 14
                    for tab_id in ("zero_cap", "cherry_pick", "perf_ledger", "resurrection", "couplings", "all"):
                        page.click(f'[data-lt-tab="{tab_id}"]')
                        page.wait_for_selector(f'[data-lt-active-tab="{tab_id}"]', state="visible", timeout=15000)

                    # Interactive check 2: Live [data-perf-search] + [data-perf-filter-cat] + reset on #/strategies/stacks
                    page.goto(f"{base_url}/#/strategies/stacks", wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_selector('[data-v21-15-perf-ledger="1"] [data-perf-row]', state="visible", timeout=15000)
                    initial_rows = page.locator('[data-v21-15-perf-ledger="1"] [data-perf-row]').count()
                    assert initial_rows >= 140

                    perf_input = page.locator('[data-perf-search]')
                    perf_input.click()
                    perf_input.fill("funding")
                    after_search = page.evaluate(
                        "() => ({ count: document.querySelectorAll('[data-v21-15-perf-ledger=\"1\"] [data-perf-row]').length, focused: Boolean(document.activeElement && document.activeElement.hasAttribute('data-perf-search')) })"
                    )
                    assert 0 < after_search["count"] < initial_rows, f"{vp_name} perf search failed: {after_search}"
                    assert after_search["focused"] is True, f"{vp_name} perf search input lost focus"

                    page.click('[data-perf-reset]')
                    assert page.locator('[data-v21-15-perf-ledger="1"] [data-perf-row]').count() == initial_rows
                    page.click('[data-perf-filter-cat="RETIRED_ARCHIVED"]')
                    retired_cnt = page.locator('[data-v21-15-perf-ledger="1"] [data-perf-row]').count()
                    assert retired_cnt == 23, f"Expected 23 retired rows, got {retired_cnt}"
                    page.click('[data-perf-reset]')
                    assert page.locator('[data-v21-15-perf-ledger="1"] [data-perf-row]').count() == initial_rows

                    # Mobile tabbar cap check (<= 6 owner)
                    if vp_name == "mobile":
                        tabbar_count = page.locator("nav.tabbar a, nav.tabbar button").count()
                        assert tabbar_count <= 6, f"Mobile owner tabbar exceeded cap 6: {tabbar_count}"

                    assert console_errors == [], f"{vp_name} console errors: {console_errors}"
                    assert page_errors == [], f"{vp_name} page errors: {page_errors}"
                    ctx.close()

                # Viewer mode isolation on desktop + mobile
                role_box["role"] = "viewer"
                for vp_name, vp in (("desktop", {"width": 1440, "height": 900}), ("mobile", {"width": 390, "height": 844})):
                    vctx = browser.new_context(viewport=vp, service_workers="block")
                    vpage = vctx.new_page()
                    v_console: list[str] = []
                    v_page_err: list[str] = []
                    vpage.on("console", lambda msg: v_console.append(msg.text) if msg.type == "error" else None)
                    vpage.on("pageerror", lambda err: v_page_err.append(str(err)))
                    for v_route in ("#/home", "#/home/neural", "#/strategies/stacks", "#/strategies/arsenal", "#/risk/overview"):
                        vpage.goto(f"{base_url}/{v_route}", wait_until="domcontentloaded", timeout=20000)
                        vpage.wait_for_selector('[data-v21-14-page-explainer="1"]', state="visible", timeout=15000)
                        chk = vpage.evaluate(
                            "() => ({ goliveLinks: document.querySelectorAll('a[href=\"#/treasury/golive\"]').length, actBtns: document.querySelectorAll('[data-act]').length, innerWidth: window.innerWidth, docScroll: document.documentElement.scrollWidth })"
                        )
                        assert chk["goliveLinks"] == 0, f"Viewer leaked #/treasury/golive on {vp_name} {v_route}"
                        assert chk["actBtns"] == 0, f"Viewer leaked [data-act] on {vp_name} {v_route}"
                        assert chk["docScroll"] <= chk["innerWidth"], f"Viewer overflow on {vp_name} {v_route}: {chk}"
                    if vp_name == "mobile":
                        v_tabbar = vpage.locator("nav.tabbar a, nav.tabbar button").count()
                        assert v_tabbar <= 5, f"Mobile viewer tabbar exceeded cap 5: {v_tabbar}"
                    assert v_console == [] and v_page_err == []
                    vctx.close()
            finally:
                browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()


# ------------------------------------------------------------------ 5. Version, SW Shell, Strict CSP 'self', JS Syntax & Security Audit
def test_v21_15_version_sw_csp_js_syntax_and_security_audit():
    assert V.VERSION == "26.10.1"
    assert V.SHELL == "apex-shell-v26-10-1"
    assert f'const SHELL = "{V.SHELL}";' in SW_JS.read_text(encoding="utf-8")
    assert 'const VERSION = "26.10.1";' in (V2 / "intel_workbench.js").read_text(encoding="utf-8")
    assert 'version: "26.10.1"' in (V2 / "frontier_viz.js").read_text(encoding="utf-8")

    for path in (V2 / "intel_workbench.js", V2 / "app.css", V2 / "index.html", SW_JS):
        text = path.read_text(encoding="utf-8")
        urls = re.findall(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", text)
        assert not urls, f"External URL found in {path.name}: {urls}"
        assert "eval(" not in text and "new Function" not in text
        assert not re.search(r"\bon(?:click|change|input|load|error|mouseover|focus)\s*=", text, re.IGNORECASE)

    node = shutil.which("node")
    assert node, "Node.js is required for JS syntax verification"
    for js_file in [SW_JS, *sorted(V2.glob("*.js"))]:
        res = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, timeout=30)
        assert res.returncode == 0, f"node --check failed on {js_file.name}: {res.stderr}"

    audit = SA.run_audit(ROOT)
    assert audit["ok"] is True, audit
    assert len(audit["checks"]) == 7, audit
    assert all(c["passed"] is True and c["violations"] == 0 for c in audit["checks"].values()), audit
