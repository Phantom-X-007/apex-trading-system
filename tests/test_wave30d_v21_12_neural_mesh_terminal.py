"""Wave 30-D Grand Finale tests: Control Center v21.12.0 Neural Mesh, 661+ Estate & 22 Paper Books,
Wave 31 "Secrets of the Secret" Cockpit, Wave 32 Pod Composer & 15-Venue Exchange Matrix.

Covers:
1. E2E `python -m scripts.refresh_live_master_app --offline-only --state-dir <tmp> --json`
   verifying ALL 14 stages complete with zero isolated errors, strict decimal-string JSON
   (zero raw floats), canonical SHA-256 self-verification, native module verifiers, and
   honest `data_origin` provenance without touching `state/mainnet/ARMED`.
2. Stage 8 live `state/paper/*` book hydration alongside the 22 canonical paper books.
3. Viewer-safe, fail-closed, allowlist-only loaders in `apex/app/data.py` for all 7 new
   snapshots attached conditionally to `intel_summary_snapshot()` (100% backwards-compatible).
4. Zero-trust viewer isolation: injected secrets, URLs, 0x wallets, Solana Base58 pubkeys,
   raw 64-hex hashes, XSS payloads, unallowlisted keys, and unsafe flags are stripped or rejected.
5. Control Center v21.12.0 UI rendering in Node VM across all 8 Live Tracking Panel tabs
   (`couplings`, `fleet`, `venues`, `neural`, `estate`, `secrets`, `pods`, `exchanges` + `all`),
   5 new command palette mnemonics (`NEURAL`, `ESTATE`, `SECRETS`, `PODS`, `EXCHANGES`),
   privacy `hideBalance` mode, offline standby, and strict XSS escaping.
6. Static CSP `'self'`, `node --check` on `sw.js` + all `v2/*.js`, `21.12.0` / `apex-shell-v21-12`
   sync, and `apex.security_audit` `7/7 PASS, 0 violations`.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex import composable_pod_stack_runtime as cpsr
from apex import cross_exchange_edge_loophole_matrix as ceelm
from apex import security_audit
from apex import unified_opportunity_radar as uor
from apex.app import data as D
from apex.app import version as V
from apex.intel_aggregator import canonical_json
from scripts import refresh_live_master_app as RLM

V2 = ROOT / "apex" / "app" / "static" / "v2"
SW_JS = ROOT / "apex" / "app" / "static" / "sw.js"

RAW_HEX64_RE = re.compile(r"\b[0-9a-fA-F]{64}\b")
RAW_0X_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{40}\b")

NEW_7_FILES = (
    ("total_estate_catalog.json", "apex.total_estate_catalog.v1", "total_estate_catalog"),
    ("unified_opportunity_radar.json", "apex.unified_opportunity_radar.v1", "unified_opportunity_radar"),
    ("master_fund_ab.json", "apex.master_fund_ab.v1", "master_fund_ab"),
    ("neural_meshes_live.json", "apex.neural_meshes_live.v1", "neural_meshes_live"),
    ("secrets_frontier_live.json", "apex.secrets_frontier_live.v1", "secrets_frontier_live"),
    ("composable_pod_stack.json", "apex.composable_pod_stack.v1", "composable_pod_stack"),
    ("cross_exchange_edge_matrix.json", "apex.cross_exchange_edge_matrix.v1", "cross_exchange_edge_matrix"),
)

ALL_LIVE_TRACK_TABS = [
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


def _verify_canonical_sha256(doc: dict[str, Any], hash_key: str = "snapshot_sha256") -> bool:
    claimed = doc.get(hash_key)
    if not isinstance(claimed, str) or len(claimed) != 64:
        return False
    body = {k: v for k, v in doc.items() if k != hash_key}
    computed = hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()
    return claimed == computed


@pytest.fixture(scope="module")
def w30d_offline_bundle(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Run all 14 stages once via CLI in `--offline-only` mode into an isolated temp state directory."""
    state_dir = tmp_path_factory.mktemp("w30d_v21_12_state")
    # Seed 2 synthetic live paper books under state/paper/* to verify live book harvesting too
    paper_dir = state_dir / "paper" / "grand_main_stack"
    paper_dir.mkdir(parents=True, exist_ok=True)
    (paper_dir / "status.json").write_text(
        json.dumps({
            "equity_usd": "254320.50",
            "initial_equity_usd": "250000.00",
            "pnl_usd": "4320.50",
            "open_positions": 4,
            "ts_utc": "2026-11-30T00:00:00Z",
        }),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "specialize=0",
            "-m",
            "scripts.refresh_live_master_app",
            "--offline-only",
            "--state-dir",
            str(state_dir),
            "--now-ms",
            "1795996800000",
            "--json",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        # The full offline refresh takes ~110 s on the owner's PC and longer on the 2-vCPU CI runner, where a 120 s cap timed the
        # module fixture out (every test in the file then errored, 2026-12-05 nightly). Still bounded, never a hang.
        timeout=600,
        check=True,
    )
    report = json.loads(proc.stdout)
    return {"state_dir": state_dir, "report": report}


# ------------------------------------------------------------------ 1. E2E 14-Stage Refresh & SHA-256 Verification
def test_e2e_14_stage_offline_refresh_generates_and_verifies_all_snapshots(w30d_offline_bundle: dict[str, Any]):
    state_dir: Path = w30d_offline_bundle["state_dir"]
    report: dict[str, Any] = w30d_offline_bundle["report"]

    assert report["schema"] == "apex.live_master_refresh_report.v1"
    assert report["paper_shadow_only"] is True
    assert report["live_order_capable"] is False
    assert report["offline_only"] is True
    assert report["stages_completed"] == 51  # Wave 46-C: 26 core + 13 frontier-engine + 4 public-recorder + 8 Wave 43-46 stages
    assert report["stages_total"] == 51
    assert report["isolated_errors"] == {}
    assert report["feeds_total"] == 38
    assert report["feeds_written"] == 38
    assert not (state_dir / "mainnet" / "ARMED").exists()

    # Validate all 7 new Wave 30-D snapshots (strict decimal JSON, SHA-256, origin, safety flags)
    for fname, expected_schema, report_key in NEW_7_FILES:
        fp = state_dir / fname
        assert fp.is_file(), f"Missing Wave 30-D snapshot: {fname}"
        doc = json.loads(fp.read_text(encoding="utf-8"))
        assert doc["schema"] == expected_schema
        assert doc["paper_shadow_only"] is True
        assert doc["live_order_capable"] is False
        assert doc["data_origin"] in ("local_verified", "offline_sample")
        _assert_no_raw_floats(doc, fname)
        assert _verify_canonical_sha256(doc), f"SHA-256 self-verification failed for {fname}"
        assert report[report_key] is not None and report[report_key]["sha12"] == doc["snapshot_sha256"][:12]

    # Native module verifiers pass on persisted files
    radar_doc = json.loads((state_dir / "unified_opportunity_radar.json").read_text(encoding="utf-8"))
    pods_doc = json.loads((state_dir / "composable_pod_stack.json").read_text(encoding="utf-8"))
    exch_doc = json.loads((state_dir / "cross_exchange_edge_matrix.json").read_text(encoding="utf-8"))
    assert uor.verify_unified_opportunity_radar(radar_doc) is True
    assert cpsr.verify_composable_pod_stack_snapshot(pods_doc)["ok"] is True
    assert ceelm.verify_snapshot_integrity(exch_doc) is True

    # Estate catalog reflects real 661+ AST modules and harvested live paper book
    estate_doc = json.loads((state_dir / "total_estate_catalog.json").read_text(encoding="utf-8"))
    assert estate_doc["summary"]["total_modules_cataloged"] >= 661
    assert estate_doc["summary"]["live_paper_books_expected"] == 22
    assert estate_doc["summary"]["live_paper_books_discovered"] == 1
    assert len(estate_doc["paper_books"]) == 22
    grand = next(b for b in estate_doc["paper_books"] if b["book_id"] == "grand_main_stack")
    assert grand["status"] == "LIVE_FRESH"
    assert grand["equity_usd"] == "254320.5"
    assert grand["open_positions"] == 4

    # All 5 Neural Meshes & all 6 Wave 31 Secrets engines verified
    neural_doc = json.loads((state_dir / "neural_meshes_live.json").read_text(encoding="utf-8"))
    assert neural_doc["meshes_verified_count"] == 5
    assert neural_doc["meshes_total"] == 5

    secrets_doc = json.loads((state_dir / "secrets_frontier_live.json").read_text(encoding="utf-8"))
    assert secrets_doc["engines_verified_count"] == 6
    assert secrets_doc["engines_total"] == 6
    assert secrets_doc["engines"]["solana_bam_ofa"]["armed"] is False
    assert secrets_doc["engines"]["solana_bam_ofa"]["drift_blocked"] is True
    assert secrets_doc["engines"]["solana_bam_ofa"]["hard_line_1_clean_only_enforced"] is True
    assert float(secrets_doc["engines"]["collateral_stacking"]["incremental_yield_boost_bps"]) > 600.0

    # Wave 32-A 6 presets & Wave 32-B 15 venues / 12 loopholes / 3 phases
    assert len(pods_doc["preset_comparisons"]) == 6
    assert exch_doc["venue_count"] == 15
    assert exch_doc["edge_count"] == 12
    assert set(exch_doc["setup_blueprint"]["phases"].keys()) == {"phase_1", "phase_2", "phase_3"}


# ------------------------------------------------------------------ 2. data.py Wiring & Backwards Compatibility
def test_data_intel_summary_loads_all_7_wave30d_snapshots_and_omits_when_absent(
    w30d_offline_bundle: dict[str, Any],
    tmp_path: Path,
):
    state_dir: Path = w30d_offline_bundle["state_dir"]
    snap = D.intel_summary_snapshot(state_dir / "intel_summary.json")
    assert snap["available"] is True

    for _, expected_schema, key in NEW_7_FILES:
        blk = snap[key]
        assert blk["schema"] == expected_schema
        assert blk["available"] is True
        assert blk["paper_shadow_only"] is True
        assert blk["live_order_capable"] is False
        assert blk["status"] in ("OK", "WARN")
        assert isinstance(blk["sha12"], str) and len(blk["sha12"]) == 12

    assert snap["total_estate_catalog"]["summary"]["total_modules_cataloged"] >= 661
    assert len(snap["total_estate_catalog"]["paper_books"]) == 22
    assert snap["unified_opportunity_radar"]["summary"]["drift_executable_count"] == 0
    assert snap["master_fund_ab"]["study_3_meta"]["all_causal_invariant"] is True
    assert snap["neural_meshes_live"]["meshes_verified_count"] == 5
    assert snap["secrets_frontier_live"]["engines_verified_count"] == 6
    assert len(snap["composable_pod_stack"]["preset_comparisons"]) == 6
    assert snap["cross_exchange_edge_matrix"]["venue_count"] == 15
    assert snap["cross_exchange_edge_matrix"]["edge_count"] == 12
    assert len(snap["cross_exchange_edge_matrix"]["setup_phases"]) == 3

    # Zero raw 64-hex hashes or raw 0x wallet addresses anywhere in viewer snapshot
    dumped = json.dumps(snap)
    assert not RAW_HEX64_RE.search(dumped), f"Raw 64-hex leaked: {RAW_HEX64_RE.findall(dumped)}"
    assert not RAW_0X_ADDR_RE.search(dumped), f"Raw 0x address leaked: {RAW_0X_ADDR_RE.findall(dumped)}"

    # Backwards-compatibility: intel_summary.json alone cleanly omits all 7 new keys
    iso = tmp_path / "legacy_iso"
    iso.mkdir()
    shutil.copy2(state_dir / "intel_summary.json", iso / "intel_summary.json")
    legacy_snap = D.intel_summary_snapshot(iso / "intel_summary.json")
    assert legacy_snap["available"] is True
    for _, _, key in NEW_7_FILES:
        assert key not in legacy_snap


# ------------------------------------------------------------------ 3. Zero-Trust Viewer Isolation & Fail-Closed Corruption
def test_viewer_isolation_and_fail_closed_across_all_7_new_loaders(
    w30d_offline_bundle: dict[str, Any],
    tmp_path: Path,
):
    src_dir: Path = w30d_offline_bundle["state_dir"]
    work = tmp_path / "poison_w30d"
    work.mkdir()
    shutil.copy2(src_dir / "intel_summary.json", work / "intel_summary.json")
    for fname, _, _ in NEW_7_FILES:
        shutil.copy2(src_dir / fname, work / fname)

    secrets = (
        "sk-live-secret9876543210",
        "ghp_zyxwvutsrqponmlkjihgfedcba123456",
        "AKIAIOSFODNN7EXAMPLE",
        "https://private-rpc.attacker.io/v1?api_key=leak",
        "wss://secret.rpcpool.com/token",
        "0xdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
        "So11111111111111111111111111111111111111112",
    )

    # Poison every new JSON with unallowlisted keys + URLs/secrets/wallets/Base58/XSS in allowed fields
    def _mutate(fname: str, fn) -> None:
        p = work / fname
        d = json.loads(p.read_text(encoding="utf-8"))
        d["rpc_url"] = secrets[3]
        d["private_key"] = secrets[0]
        fn(d)
        p.write_text(json.dumps(d), encoding="utf-8")

    _mutate("total_estate_catalog.json", lambda d: d["paper_books"][0].update({"book_id": secrets[5]}))
    _mutate("unified_opportunity_radar.json", lambda d: d["opportunities"][0].update({"symbol": "<script>alert(1)</script>"}))
    _mutate("master_fund_ab.json", lambda d: d["study_3_meta"].update({"engine_sha12": secrets[4]}))
    _mutate("neural_meshes_live.json", lambda d: d["meshes"]["signal_fusion"].update({"btc_regime": secrets[1]}))
    _mutate("secrets_frontier_live.json", lambda d: d["engines"]["alpha_genesis"]["top_discoveries"][0].update({"title": "<img src=x onerror=alert(1)>"}))
    _mutate("composable_pod_stack.json", lambda d: d["preset_comparisons"][0].update({"title": secrets[6]}))
    _mutate("cross_exchange_edge_matrix.json", lambda d: d["venues"][0].update({"display_name": secrets[2], "colocation_region": secrets[3]}))

    snap = D.intel_summary_snapshot(work / "intel_summary.json")
    serialized = json.dumps(snap)
    for sec in secrets:
        assert sec not in serialized, f"Secret leaked into viewer snapshot: {sec}"
    assert "rpc_url" not in serialized
    assert "private_key" not in serialized
    assert "<script>" not in serialized
    assert "onerror=" not in serialized
    assert not RAW_HEX64_RE.search(serialized)
    assert not RAW_0X_ADDR_RE.search(serialized)

    # Fail-closed on unsafe flags, wrong schema, and corrupt JSON syntax
    for idx, (fname, _, key) in enumerate(NEW_7_FILES):
        p = work / fname
        d = json.loads(p.read_text(encoding="utf-8"))
        if idx % 3 == 0:
            d["live_order_capable"] = True
        elif idx % 3 == 1:
            d["paper_shadow_only"] = False
        else:
            d["schema"] = "apex.bogus.v999"
        p.write_text(json.dumps(d), encoding="utf-8")

    bad_snap = D.intel_summary_snapshot(work / "intel_summary.json")
    for _, _, key in NEW_7_FILES:
        assert bad_snap[key]["status"] == "INVALID"
        assert bad_snap[key]["available"] is False
        assert bad_snap[key]["live_order_capable"] is False

    # Corrupt JSON fails closed cleanly across all 7 loaders
    for fname, loader in (
        ("total_estate_catalog.json", D._load_total_estate_catalog),
        ("unified_opportunity_radar.json", D._load_unified_opportunity_radar),
        ("master_fund_ab.json", D._load_master_fund_ab),
        ("neural_meshes_live.json", D._load_neural_meshes_live),
        ("secrets_frontier_live.json", D._load_secrets_frontier_live),
        ("composable_pod_stack.json", D._load_composable_pod_stack),
        ("cross_exchange_edge_matrix.json", D._load_cross_exchange_edge_matrix),
    ):
        cp = work / fname
        cp.write_text("{corrupt!!!", encoding="utf-8")
        res = loader(cp)
        assert res is not None and res["status"] == "INVALID" and res["available"] is False


# ------------------------------------------------------------------ 4. Node VM UI Render across All 8 Tabs & 5 Mnemonics
def test_node_vm_v21_12_all_8_tabs_5_mnemonics_privacy_and_xss(
    w30d_offline_bundle: dict[str, Any],
    tmp_path: Path,
):
    node = shutil.which("node")
    assert node, "Node.js is required for UI VM verification"

    state_dir: Path = w30d_offline_bundle["state_dir"]
    intel_sum = D.intel_summary_snapshot(state_dir / "intel_summary.json")
    fx_path = tmp_path / "w30d_ui_fixture.json"
    fx_path.write_text(
        json.dumps({
            "intel_workbench": {
                "overall_status": "OK",
                "present_count": 23,
                "total_verticals": 23,
                "intel_summary": intel_sum,
            }
        }),
        encoding="utf-8",
    )

    vm_script = tmp_path / "run_w30d_vm.mjs"
    vm_script.write_text(
        r"""
import fs from "node:fs";
import vm from "node:vm";

const [iwPath, appPath, htmlPath, fxPath] = process.argv.slice(2);
const iwCode = fs.readFileSync(iwPath, "utf8");
const appCode = fs.readFileSync(appPath, "utf8");
const htmlCode = fs.readFileSync(htmlPath, "utf8");
const fx = JSON.parse(fs.readFileSync(fxPath, "utf8"));

const sandbox = {
  window: {}, globalThis: {}, console, Math, Number, String, Array, Object,
  Date, JSON, RegExp, parseFloat, parseInt, isFinite, isNaN,
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.runInNewContext(iwCode, sandbox);
const IW = sandbox.window.ApexIntelWorkbench;

const tabHtml = {};
for (const t of IW.LIVE_TRACK_TABS) {
  tabHtml[t] = IW.renderLiveTrackingPanelHtml(fx, { ltTab: t, hideBalance: false });
}
const hiddenHtml = IW.renderLiveTrackingPanelHtml(fx, { ltTab: "all", hideBalance: true });
const offlineHtml = IW.renderLiveTrackingPanelHtml({}, { ltTab: "all", hideBalance: false });

const xssFx = JSON.parse(JSON.stringify(fx));
xssFx.intel_workbench.intel_summary.neural_meshes_live.meshes.signal_fusion.btc_regime = '<script>alert("nm")</script>';
xssFx.intel_workbench.intel_summary.total_estate_catalog.paper_books[0].book_id = '<img src=x onerror=alert(2)>';
xssFx.intel_workbench.intel_summary.secrets_frontier_live.engines.alpha_genesis.top_discoveries[0].title = '"><svg onload=alert(3)>';
xssFx.intel_workbench.intel_summary.composable_pod_stack.pod_ledgers[0].display_name = '<script>alert("pod")</script>';
xssFx.intel_workbench.intel_summary.cross_exchange_edge_matrix.venues[0].display_name = '<img src=x onerror=alert(4)>';
const xssHtml = IW.renderLiveTrackingPanelHtml(xssFx, { ltTab: "all" });

const mnemonics = ["NEURAL", "ESTATE", "SECRETS", "PODS", "EXCHANGES", "COUPLINGS", "FLEET11", "KIMCHI"];
const mnemonicChecks = {};
for (const m of mnemonics) {
  // Wave 57 A2 (#480) shortened the cmdk placeholder copy: the mnemonics stay registered in app.js and the
  // command palette input must still exist in index.html.
  mnemonicChecks[m] = appCode.includes(`mnemonic: "${m}"`) && htmlCode.includes('id="cmdk-input"');
}

console.log(JSON.stringify({
  version: IW.version,
  tabs: IW.LIVE_TRACK_TABS,
  tabHtml,
  hiddenHtml,
  offlineHtml,
  xssHtml,
  mnemonicChecks,
}));
""",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [node, str(vm_script), str(V2 / "intel_workbench.js"), str(V2 / "app.js"), str(V2 / "index.html"), str(fx_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=True,
    )
    out = json.loads(proc.stdout)

    assert out["version"] == "26.10.2"
    assert out["tabs"] == ALL_LIVE_TRACK_TABS
    for m, ok in out["mnemonicChecks"].items():
        assert ok is True, f"Mnemonic {m} not registered in app.js (or the cmdk input is missing from index.html)"

    full_html = out["tabHtml"]["all"]
    section_markers = {
        "couplings": 'data-lt-couplings="1"',
        "fleet": 'data-lt-fleet="1"',
        "venues": 'data-lt-venues="1"',
        "neural": 'data-lt-neural="1"',
        "estate": 'data-lt-estate="1"',
        "secrets": 'data-lt-secrets="1"',
        "pods": 'data-lt-pods="1"',
        "exchanges": 'data-lt-exchanges="1"',
    }

    # Full tab contains all 8 sections; each single tab renders ONLY its own section
    for tab_id, marker in section_markers.items():
        assert marker in full_html, f"Missing {marker} in all-tab render"
        single = out["tabHtml"][tab_id]
        assert marker in single, f"Missing {marker} in {tab_id}-tab render"
        for other_id, other_marker in section_markers.items():
            if other_id != tab_id:
                assert other_marker not in single, f"{other_marker} leaked into {tab_id}-tab render"
        assert "NaN" not in single and "undefined" not in single and "data-act=" not in single

    # Rich Wave 28–32 content assertions
    for mesh_id in ("signal_fusion", "exec_fusion", "risk_credit", "macro_vol_treasury", "orthogonal_alpha_exec"):
        assert f'data-lt-mesh="{mesh_id}"' in out["tabHtml"]["neural"]
    assert 'data-lt-master-ab="1"' in out["tabHtml"]["neural"]
    assert 'data-lt-radar="1"' in out["tabHtml"]["neural"]

    assert 'data-lt-book="grand_main_stack"' in out["tabHtml"]["estate"]
    assert "LIVE FRESH" in out["tabHtml"]["estate"]

    for sec_id in ("bocpd_conformal", "center_book", "microstructure_clock", "solana_bam_ofa", "alpha_genesis", "collateral_stacking"):
        assert f'data-lt-secret="{sec_id}"' in out["tabHtml"]["secrets"]
    assert "+602.0 bp" in out["tabHtml"]["secrets"]

    for pid in ("SOLO_POD", "CARRY_FADE_CORE", "FULL_10_DESK_MASTER_FUND", "ZERO_CAP_MEV_ARB_STACK", "CROSS_EXCHANGE_GAP_STACK", "CUSTOM_SELECT"):
        assert f'data-lt-pod-preset="{pid}"' in out["tabHtml"]["pods"]

    assert 'data-lt-ex-venue="hyperliquid"' in out["tabHtml"]["exchanges"]
    assert 'data-lt-ex-phase="phase_1"' in out["tabHtml"]["exchanges"]
    assert 'data-lt-ex-phase="phase_2"' in out["tabHtml"]["exchanges"]
    assert 'data-lt-ex-phase="phase_3"' in out["tabHtml"]["exchanges"]

    # Privacy hideBalance & offline standby
    assert "••••" in out["hiddenHtml"]
    assert "NaN" not in out["hiddenHtml"] and "undefined" not in out["hiddenHtml"]
    assert "OFFLINE FALLBACK" in out["offlineHtml"]
    assert "Standby" in out["offlineHtml"]
    assert "NaN" not in out["offlineHtml"] and "undefined" not in out["offlineHtml"]

    # Strict XSS escaping (v21.15.0 renders legitimate CSP-'self' inline <svg> charts; verify zero XSS tags or on* event attributes via HTMLParser)
    from html.parser import HTMLParser

    class _XssTagCheck(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.tags: list[str] = []
            self.on_attrs: list[tuple[str, str]] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            t = tag.lower()
            self.tags.append(t)
            for k, _ in attrs:
                if k.lower().startswith("on"):
                    self.on_attrs.append((t, k.lower()))

    xss_html = out["xssHtml"]
    parser = _XssTagCheck()
    parser.feed(xss_html)
    assert "script" not in parser.tags
    assert "img" not in parser.tags
    assert parser.on_attrs == [], f"Unexpected inline event handlers: {parser.on_attrs}"
    assert "<script>" not in xss_html
    assert "<img " not in xss_html
    assert "<svg onload=" not in xss_html
    assert "&lt;svg onload=alert(3)&gt;" in xss_html
    assert "&lt;script&gt;alert(&quot;nm&quot;)&lt;/script&gt;" in xss_html
    assert "&lt;script&gt;alert(&quot;pod&quot;)&lt;/script&gt;" in xss_html


# ------------------------------------------------------------------ 5. Version, SW, CSP 'self', node --check & Security Audit
def test_v21_12_version_sw_csp_self_js_syntax_and_security_audit():
    assert V.VERSION == "26.10.2"
    assert V.SHELL == "apex-shell-v26-10-2"
    assert f'const SHELL = "{V.SHELL}";' in SW_JS.read_text(encoding="utf-8")
    assert 'const VERSION = "26.10.2";' in (V2 / "intel_workbench.js").read_text(encoding="utf-8")
    assert 'version: "26.10.2"' in (V2 / "frontier_viz.js").read_text(encoding="utf-8")

    # Strict CSP 'self' audit on modified static assets (app.js is checked by security_audit below)
    for path in (V2 / "intel_workbench.js", V2 / "app.css", V2 / "index.html", SW_JS):
        text = path.read_text(encoding="utf-8")
        urls = re.findall(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", text)
        assert not urls, f"External URL found in {path.name}: {urls}"
        assert "eval(" not in text and "new Function" not in text

    # `node --check` on sw.js and EVERY v2/*.js
    node = shutil.which("node")
    assert node, "Node.js is required for JS syntax verification"
    for js_file in [SW_JS, *sorted(V2.glob("*.js"))]:
        res = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, timeout=30)
        assert res.returncode == 0, f"node --check failed on {js_file.name}: {res.stderr}"

    # Zero-trust security audit: 7/7 PASS, 0 violations
    report = security_audit.run_audit(ROOT)
    assert report["ok"] is True, report
    assert len(report["checks"]) == 7, report
    assert all(c["passed"] is True and c["violations"] == 0 for c in report["checks"].values()), report
