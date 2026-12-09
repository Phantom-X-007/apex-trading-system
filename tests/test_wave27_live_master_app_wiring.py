"""Wave 27 PR 13 tests: Live All-Desks Control Center Wiring, Real Public Data Refresh & Full 15-Coupling / 11-Bot / Venue Tracking.

Covers:
1. End-to-end `python -m scripts.refresh_live_master_app --offline-only --state-dir <tmp> --json`
   writing all 38 feeds + `intel_summary.json` + `master_couplings.json` + `fleet_live_audit.json`
   + `venue_measurements.json` + `solana_speed_stack.json` with strict decimal-string JSON and SHA-256.
2. Fault isolation & honest `data_origin` (`live_public` vs `local_verified` vs `offline_sample`)
   under both simulated external timeouts and mocked live public payloads.
3. Viewer-safe, fail-closed, allowlist-only loaders in `apex/app/data.py` attached to
   `intel_summary_snapshot()` (including backwards-compatibility when absent).
4. Zero-trust viewer isolation: injected secrets, URLs, wallet addresses, Base58 pubkeys,
   raw 64-hex hashes, XSS payloads, and unsafe live-capable flags are stripped or rejected.
5. Control Center v21.11.0 UI rendering in Node VM (all 15 couplings, 11-bot fleet, 18/18 MEV lock,
   Rust hot-path, venue recorders, tab filters, offline standby, XSS escaping, `COUPLINGS`/`FLEET11`/`KIMCHI` mnemonics).
6. Static CSP `'self'`, `node --check` on all JS, version/SW sync (`21.11.0` / `apex-shell-v21-11`),
   and `apex.security_audit` `7/7 PASS`.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex import security_audit
from apex.app import data as D
from apex.app import version as V
from scripts import refresh_live_master_app as RLM

V2 = ROOT / "apex" / "app" / "static" / "v2"
SW_JS = ROOT / "apex" / "app" / "static" / "sw.js"

EXPECTED_15_COUPLINGS = (
    "C01_SHIELD_X_PERPS",
    "C02_ROC_RESET_X_CARRY",
    "C03_WHALE_X_ROC_RESET",
    "C04_TWAP_X_FADE_VETO",
    "C05_WEATHER_X_ENERGY_XYZ",
    "C06_DISTRESS_X_CARRY",
    "C07_SHIELD_M1_M3_CONFLUENCE",
    "C08_M2_INVERSE_FACTORY_BLACKLIST",
    "C09_RATE_X_CARRY",
    "C10_BOX_STRESS_X_ALL",
    "C11_O2_CASCADE_VETO_X_FADE",
    "C12_G2_X_M5_HIGH_CONVICTION_SHORT",
    "C13_S3_X_ROC_RESET",
    "C14_O1_X_MEME_COLLAPSE_LIQ",
    "C15_G1_X_S1_THERMAL_OVERNIGHT",
)

EXPECTED_11_BOTS = (
    "mev_bot",
    "sui_mev_bot",
    "keepers_evm",
    "evm_hidden_edges_bot",
    "univ4_fluid_bot",
    "oracle_rebase_bot",
    "pga_gas_optimizer",
    "sol_jito_bot",
    "meme_jito_bot",
    "stablecoin_depeg_bot",
    "hypercore_evm_arb",
)

RAW_HEX64_RE = re.compile(r"\b[0-9a-fA-F]{64}\b")


def _assert_no_raw_floats(obj: Any, path: str = "$") -> None:
    if isinstance(obj, float):
        raise AssertionError(f"Raw float found in strict snapshot JSON at {path}: {obj!r}")
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_raw_floats(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _assert_no_raw_floats(v, f"{path}[{i}]")


@pytest.fixture(scope="module")
def offline_refresh_bundle(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Run the full CLI once in `--offline-only` mode into an isolated temp state directory."""
    state_dir = tmp_path_factory.mktemp("w27_pr13_state")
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


# ------------------------------------------------------------------ 1. End-to-End Refresh & Strict JSON
def test_e2e_offline_refresh_writes_all_38_feeds_and_new_tracking_files(offline_refresh_bundle: dict[str, Any]):
    state_dir: Path = offline_refresh_bundle["state_dir"]
    report: dict[str, Any] = offline_refresh_bundle["report"]

    assert report["schema"] == "apex.live_master_refresh_report.v1"
    assert report["paper_shadow_only"] is True
    assert report["live_order_capable"] is False
    assert report["offline_only"] is True
    assert report["isolated_errors"] == {}
    assert report["feeds_total"] == 38
    assert report["feeds_written"] == 38
    assert report["upstream_status_counts"]["INVALID"] == 0
    assert report["upstream_status_counts"]["MISSING"] == 0
    assert report["master_desks_count"] == 10

    # Never creates or arms mainnet
    assert not (state_dir / "mainnet" / "ARMED").exists()

    # Verify every new tracking artifact + intel_summary + solana_speed_stack exists with strict decimal JSON
    for name, expected_schema, hash_key in (
        ("master_couplings.json", "apex.master_couplings_live.v1", "snapshot_sha256"),
        ("fleet_live_audit.json", "apex.fleet_live_audit.v1", "snapshot_sha256"),
        ("venue_measurements.json", "apex.venue_measurements_live.v1", "snapshot_sha256"),
        ("solana_speed_stack.json", "apex.solana_speed_stack.v1", "content_sha256"),
        ("intel_summary.json", "apex.intel_summary.v1", "snapshot_sha256"),
    ):
        fp = state_dir / name
        assert fp.is_file(), f"Missing output artifact: {name}"
        parsed = json.loads(fp.read_text(encoding="utf-8"))
        assert parsed["schema"] == expected_schema
        assert isinstance(parsed.get(hash_key), str) and len(parsed[hash_key]) == 64
        if name in ("master_couplings.json", "fleet_live_audit.json", "venue_measurements.json", "solana_speed_stack.json"):
            _assert_no_raw_floats(parsed)
            assert parsed["paper_shadow_only"] is True
            assert parsed["live_order_capable"] is False

    # Honest data_origin tagging: offline run NEVER pretends simulated feeds are live_public
    couplings_doc = json.loads((state_dir / "master_couplings.json").read_text(encoding="utf-8"))
    fleet_doc = json.loads((state_dir / "fleet_live_audit.json").read_text(encoding="utf-8"))
    venues_doc = json.loads((state_dir / "venue_measurements.json").read_text(encoding="utf-8"))

    assert couplings_doc["data_origin"] == "offline_sample"
    assert len(couplings_doc["couplings"]) == 15
    assert fleet_doc["data_origin"] == "local_verified"
    assert fleet_doc["mev_launch_lock"]["all_files_verified"] is True
    assert fleet_doc["mev_launch_lock"]["checked_files"] == 18
    assert fleet_doc["mev_launch_lock"]["expectedBytecodeSha256"] == (
        "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642"
    )
    assert fleet_doc["standalone_fleet"]["disarmed_bots_verified"] == 11
    assert venues_doc["data_origin"] == "offline_sample"
    assert venues_doc["upbit_kimchi"]["data_origin"] == "offline_sample"
    assert venues_doc["hl_stable_peg"]["data_origin"] == "offline_sample"
    assert venues_doc["deposit_gate_countdown"]["target_date_utc"] == "2026-12-09"
    assert report["solana_speed_stack"]["data_origin"] == "local_verified"


# ------------------------------------------------------------------ 2. Fault Isolation & Honest Live Public Provenance
def test_fault_isolation_and_honest_live_public_provenance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Skip the slow full-repo stance scan in this unit test by returning a minimal local audit dict
    stub_fleet = {
        "schema": "apex.fleet_live_audit.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "data_origin": "local_verified",
        "now_ms": 1_764_500_000_000,
        "mev_launch_lock": {
            "status": "VERIFIED",
            "schema": "APEX_MEV_LAUNCH_LOCK_V2",
            "locked_file_count": 18,
            "checked_files": 18,
            "files_verified_ratio": "18/18",
            "all_files_verified": True,
            "artifact": "MISSING",
            "expectedBytecodeSha256": "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642",
            "bytecode_sha12": "776128b76448",
            "bytecode_matches_pinned": True,
        },
        "standalone_fleet": {
            "total_bots_expected": 11,
            "present_bots": 11,
            "disarmed_bots_verified": 11,
            "all_disarmed_ready": True,
            "bots": [
                {
                    "bot_id": bid,
                    "lane": "LANE_B" if bid == "mev_bot" else "LANE_A",
                    "posture": "DISARMED_BOT_READY",
                    "present": True,
                    "runner_present": True,
                    "armed_default_safe": True,
                    "rollout_stage": "STAGED",
                    "collateral_model": "ZERO_CAPITAL",
                    "host_region": "LOCAL",
                }
                for bid in EXPECTED_11_BOTS
            ],
        },
        "rust_hot_path": {
            "rust_built": False,
            "rust_enabled": False,
            "rust_version": None,
            "kernels": {"meme_shield": "python", "jito_ev": "python", "hl_alo": "python"},
            "active_rust_kernels_count": 0,
            "total_kernels_count": 3,
            "speed_stack_registered": True,
            "speed_stack_wheel_active": False,
            "hot_path_wired": True,
        },
        "operating_stance_summary": {
            "total_modules_scanned": 569,
            "lane_a_count": 500,
            "lane_b_count": 69,
            "live_capable_modules": 16,
            "paper_shadow_modules": 400,
            "disarmed_bot_modules": 11,
            "readonly_audit_modules": 20,
            "oms_switches_enabled": 0,
            "oms_switches_total": 21,
            "oms_all_ship_off": True,
            "control_center_version": V.VERSION,
            "pending_registrations_md": 1,
            "hard_lines_all_enforced": True,
            "stance_audit_sha12": "abcdef012345",
        },
        "snapshot_sha256": "a" * 64,
    }
    monkeypatch.setattr(RLM, "build_fleet_live_audit", lambda **kw: stub_fleet)
    # Prevent any live network call in base_refresh public helpers during mocked tests
    def _raise_timeout(*_a: Any, **_kw: Any) -> Any:
        raise TimeoutError("mocked_timeout")

    monkeypatch.setattr(RLM.base_refresh, "_public_ops", _raise_timeout)
    monkeypatch.setattr(RLM.base_refresh, "_public_telemetry", _raise_timeout)
    monkeypatch.setattr(RLM.base_refresh, "_public_oracle", _raise_timeout)
    # Wave 40-D moved the public sentinel / spine / oracle reads into the orchestrator itself; stub them too (Wave 41-F found the
    # conftest network guard flagging this test), so nothing leaves the machine and the three feeds time out honestly.
    monkeypatch.setattr(RLM, "_refresh_public_institutional_feeds",
                        lambda s, o, e: e.update(ops_sentinel="TimeoutError", telemetry_spine="TimeoutError", oev_oracle="TimeoutError"))

    # Case A: Every public recorder transport raises TimeoutError -> fault-isolated, honest offline_sample
    def _always_timeout(url: str, *, method: str = "GET", payload: Any = None, timeout_s: float = 8.0) -> Any:
        raise TimeoutError(f"simulated timeout on {url}")

    def _venue_timeout(url: str, body: dict | None) -> Any:
        raise TimeoutError(f"simulated venue timeout on {url}")

    dir_fail = tmp_path / "timeout_case"
    empty_data = tmp_path / "empty_data"
    rep_fail = RLM.run_live_master_refresh(
        state_dir=dir_fail,
        repo_root=ROOT,
        data_dir=empty_data,
        offline_only=False,
        now_ms=1_764_500_000_000,
        recorder_transport=_always_timeout,
        venue_transport=_venue_timeout,
    )
    assert rep_fail["feeds_total"] == 38
    assert rep_fail["upstream_status_counts"]["INVALID"] == 0
    assert rep_fail["venue_measurements"]["data_origin"] == "offline_sample"
    assert rep_fail["fleet"]["data_origin"] == "local_verified"
    assert len(rep_fail["isolated_errors"]) >= 1

    # Case B: Mocked public JSON responses for Upbit KRW-BTC, Coinbase BTC-USDT/USDT-USD, Frankfurter USD/KRW, and HL spot depeg < 0.97
    now_ms = 1_764_500_000_000
    base_sample = RLM._build_offline_venue_transport(now_ms)

    def _mock_venue_transport(url: str, body: dict | None) -> Any:
        if body is not None and url == RLM.vmr.HL_INFO and body.get("type") == "l2Book":
            return {
                "coin": "@166",
                "time": now_ms - 1_500,
                "levels": [
                    [{"px": "0.9640", "sz": "250000", "n": 4}],
                    [{"px": "0.9660", "sz": "250000", "n": 4}],
                ],
            }
        return base_sample(url, body)

    dir_live = tmp_path / "live_case"
    rep_live = RLM.run_live_master_refresh(
        state_dir=dir_live,
        repo_root=ROOT,
        data_dir=empty_data,
        offline_only=False,
        now_ms=now_ms,
        recorder_transport=_always_timeout,
        venue_transport=_mock_venue_transport,
    )
    assert rep_live["venue_measurements"]["data_origin"] == "live_public"
    snap = D.intel_summary_snapshot(dir_live / "intel_summary.json")
    vn = snap["venue_measurements_live"]
    assert vn["available"] is True
    assert vn["data_origin"] == "live_public"
    assert vn["upbit_kimchi"]["data_origin"] == "live_public"
    assert vn["upbit_kimchi"]["premium_bp"] > 100.0
    assert vn["hl_stable_peg"]["data_origin"] == "live_public"
    assert vn["hl_stable_peg"]["mid"] == pytest.approx(0.965, abs=1e-4)
    assert vn["hl_stable_peg"]["below_0_97"] is True
    # < 0.97 depeg escalates venue_measurements_live status to CRIT
    assert vn["status"] == "CRIT"


# ------------------------------------------------------------------ 3. data.py Wiring & Backwards Compatibility
def test_data_intel_summary_snapshot_loads_all_boards_and_tracks_backwards_compat(
    offline_refresh_bundle: dict[str, Any],
    tmp_path: Path,
):
    state_dir: Path = offline_refresh_bundle["state_dir"]
    snap = D.intel_summary_snapshot(state_dir / "intel_summary.json")

    assert snap["available"] is True
    assert snap["present"] is True
    assert snap["master_desks_board"]["summary_counts"]["total_desks"] == 10
    assert snap["zero_capital_warroom"]["schema"] == "apex.zero_capital_warroom.v1"
    assert snap["solana_speed_stack"]["feed_backed"] is True

    # 1) All 15 couplings + carry_sameday Phase-A gate
    cp = snap["master_couplings_live"]
    assert cp["schema"] == "apex.master_couplings_live.v1"
    assert cp["available"] is True
    assert cp["paper_shadow_only"] is True
    assert cp["live_order_capable"] is False
    assert cp["evaluated_count"] == 15
    assert tuple(c["coupling_id"] for c in cp["couplings"]) == EXPECTED_15_COUPLINGS
    assert len(cp["active_vetoes"]) >= 1
    gate = cp["carry_sameday_gate"]
    assert gate["phase_a_required_days"] == 28
    assert gate["home_pc_baseline_shortfall_frac"] == 0.25
    assert gate["phase_a_status"] in ("PASS", "COLLECTING", "FAIL_VOID")

    # 2) 11-bot fleet + 18/18 MEV lock + Rust hot-path + operating stance
    fl = snap["fleet_live_audit"]
    assert fl["schema"] == "apex.fleet_live_audit.v1"
    assert fl["available"] is True
    assert fl["data_origin"] == "local_verified"
    lock = fl["mev_launch_lock"]
    assert lock["status"] == "VERIFIED"
    assert lock["locked_file_count"] == 18
    assert lock["checked_files"] == 18
    assert lock["all_files_verified"] is True
    assert lock["bytecode_sha12"] == "776128b76448"
    assert lock["bytecode_matches_pinned"] is True
    assert "expectedBytecodeSha256" not in lock  # raw 64-hex never exposed to viewers
    fleet = fl["standalone_fleet"]
    assert fleet["total_bots_expected"] == 11
    assert fleet["disarmed_bots_verified"] == 11
    assert fleet["all_disarmed_ready"] is True
    assert tuple(b["bot_id"] for b in fleet["bots"]) == EXPECTED_11_BOTS
    assert set(fl["rust_hot_path"]["kernels"].keys()) == {"meme_shield", "jito_ev", "hl_alo"}
    assert fl["operating_stance_summary"]["oms_switches_enabled"] == 19          # the owner's 2026-12-01 launch sign-off: 19 of 21 ON
    assert fl["operating_stance_summary"]["oms_all_ship_off"] is False
    assert fl["operating_stance_summary"]["hard_lines_all_enforced"] is True

    # 3) Live public venue recorders
    vn = snap["venue_measurements_live"]
    assert vn["schema"] == "apex.venue_measurements_live.v1"
    assert vn["available"] is True
    assert vn["upbit_kimchi"]["available"] is True
    assert vn["hl_stable_peg"]["available"] is True
    assert vn["deposit_gate_countdown"]["target_date_utc"] == "2026-12-09"
    assert vn["deposit_gate_countdown"]["days_remaining"] >= 0.0
    assert "r1_usd_rate_map" in vn["recorders_provenance"]

    # Zero raw 64-hex hashes anywhere in the viewer-safe snapshot
    raw_dump = json.dumps(snap)
    assert not RAW_HEX64_RE.search(raw_dump), f"Raw 64-hex hash leaked in viewer snapshot: {RAW_HEX64_RE.findall(raw_dump)}"

    # Backwards-compatibility: intel_summary.json alone without the 3 new sibling files omits the 3 optional keys
    iso_dir = tmp_path / "legacy_only"
    iso_dir.mkdir()
    shutil.copy2(state_dir / "intel_summary.json", iso_dir / "intel_summary.json")
    legacy_snap = D.intel_summary_snapshot(iso_dir / "intel_summary.json")
    assert legacy_snap["available"] is True
    assert "master_couplings_live" not in legacy_snap
    assert "fleet_live_audit" not in legacy_snap
    assert "venue_measurements_live" not in legacy_snap


# ------------------------------------------------------------------ 4. Viewer Isolation & Fail-Closed Corruption
def test_viewer_isolation_strips_secrets_urls_wallets_and_fails_closed(
    offline_refresh_bundle: dict[str, Any],
    tmp_path: Path,
):
    src_dir: Path = offline_refresh_bundle["state_dir"]
    work = tmp_path / "poisoned"
    work.mkdir()
    for fname in ("intel_summary.json", "master_couplings.json", "fleet_live_audit.json", "venue_measurements.json"):
        shutil.copy2(src_dir / fname, work / fname)

    secrets = (
        "sk-live-secret1234567890",
        "ghp_abcdefghijklmnopqrstuvwxyz123456",
        "AKIAIOSFODNN7EXAMPLE",
        "https://rpc.secret-provider.io/v1?api_key=leak",
        "wss://laserstream.private.rpcpool.com/token",
        "0x1111111111111111111111111111111111111111",
        "So11111111111111111111111111111111111111112",
    )

    # Poison master_couplings.json with unallowlisted keys + URLs/secrets/XSS inside allowed fields
    cp_p = work / "master_couplings.json"
    cp_doc = json.loads(cp_p.read_text(encoding="utf-8"))
    cp_doc["rpc_url"] = secrets[3]
    cp_doc["private_key"] = secrets[0]
    cp_doc["couplings"][0]["symbol"] = secrets[5]
    cp_doc["couplings"][0]["action"] = "<script>alert(1)</script>"
    cp_doc["couplings"][0]["reason_codes"] = [secrets[1], secrets[4], "OK_CODE"]
    cp_doc["carry_sameday_gate"]["readiness_blockers"] = [secrets[2], secrets[6]]
    cp_p.write_text(json.dumps(cp_doc), encoding="utf-8")

    # Poison fleet_live_audit.json
    fl_p = work / "fleet_live_audit.json"
    fl_doc = json.loads(fl_p.read_text(encoding="utf-8"))
    fl_doc["owner_token"] = secrets[0]
    fl_doc["standalone_fleet"]["bots"][0]["host_region"] = secrets[3]
    fl_doc["standalone_fleet"]["bots"][0]["rollout_stage"] = secrets[6]
    fl_p.write_text(json.dumps(fl_doc), encoding="utf-8")

    # Poison venue_measurements.json
    vn_p = work / "venue_measurements.json"
    vn_doc = json.loads(vn_p.read_text(encoding="utf-8"))
    vn_doc["api_secret"] = secrets[1]
    vn_doc["hl_stable_peg"]["market"] = secrets[4]
    vn_doc["upbit_kimchi"]["usdkrw_fixing_date"] = "<img src=x onerror=alert(1)>"
    vn_p.write_text(json.dumps(vn_doc), encoding="utf-8")

    snap = D.intel_summary_snapshot(work / "intel_summary.json")
    serialized = json.dumps(snap)
    for secret in secrets:
        assert secret not in serialized, f"Secret leaked into viewer snapshot: {secret}"
    assert "rpc_url" not in serialized
    assert "private_key" not in serialized
    assert "owner_token" not in serialized
    assert "api_secret" not in serialized
    assert "<script>" not in serialized
    assert "onerror=" not in serialized
    assert not RAW_HEX64_RE.search(serialized)

    # Fail-closed tests: live_order_capable=True, wrong schema, corrupt JSON
    for bad_path, mutator in (
        (cp_p, lambda d: {**d, "live_order_capable": True}),
        (fl_p, lambda d: {**d, "schema": "apex.wrong.v99"}),
        (vn_p, lambda d: {**d, "paper_shadow_only": False}),
    ):
        orig = json.loads(bad_path.read_text(encoding="utf-8"))
        bad_path.write_text(json.dumps(mutator(orig)), encoding="utf-8")

    bad_snap = D.intel_summary_snapshot(work / "intel_summary.json")
    for key in ("master_couplings_live", "fleet_live_audit", "venue_measurements_live"):
        assert bad_snap[key]["status"] == "INVALID"
        assert bad_snap[key]["available"] is False
        assert bad_snap[key]["live_order_capable"] is False

    # Corrupt JSON syntax fails closed cleanly
    cp_p.write_text("{corrupt json!!!", encoding="utf-8")
    corrupt_cp = D._load_master_couplings_live(cp_p)
    assert corrupt_cp is not None and corrupt_cp["status"] == "INVALID" and corrupt_cp["available"] is False


# ------------------------------------------------------------------ 5. Node VM UI Rendering, XSS & Mnemonics
def test_node_vm_live_tracking_ui_render_tabs_xss_and_mnemonics(
    offline_refresh_bundle: dict[str, Any],
    tmp_path: Path,
):
    node = shutil.which("node")
    assert node, "Node.js is required for UI VM verification"

    state_dir: Path = offline_refresh_bundle["state_dir"]
    intel_sum = D.intel_summary_snapshot(state_dir / "intel_summary.json")
    fixture_payload = {
        "intel_workbench": {
            "overall_status": "OK",
            "present_count": 23,
            "total_verticals": 23,
            "intel_summary": intel_sum,
        }
    }
    fx_path = tmp_path / "ui_fixture.json"
    fx_path.write_text(json.dumps(fixture_payload), encoding="utf-8")

    vm_script = tmp_path / "run_ui_vm.mjs"
    vm_script.write_text(
        r"""
import fs from "node:fs";
import vm from "node:vm";

const [iwPath, appPath, fxPath] = process.argv.slice(2);
const iwCode = fs.readFileSync(iwPath, "utf8");
const appCode = fs.readFileSync(appPath, "utf8");
const fx = JSON.parse(fs.readFileSync(fxPath, "utf8"));

const sandbox = {
  window: {},
  globalThis: {},
  console,
  Math,
  Number,
  String,
  Array,
  Object,
  Date,
  JSON,
  RegExp,
  parseFloat,
  parseInt,
  isFinite,
  isNaN,
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.runInNewContext(iwCode, sandbox);
const IW = sandbox.window.ApexIntelWorkbench;

const fullHtml = IW.renderWorkbenchHtml(fx, { isViewer: true, hideBalance: false });
const couplingsTabHtml = IW.renderLiveTrackingPanelHtml(fx, { ltTab: "couplings" });
const fleetTabHtml = IW.renderLiveTrackingPanelHtml(fx, { ltTab: "fleet" });
const venuesTabHtml = IW.renderLiveTrackingPanelHtml(fx, { ltTab: "venues" });
const offlineHtml = IW.renderLiveTrackingPanelHtml({}, { ltTab: "all" });

// XSS stress fixture
const xssFx = JSON.parse(JSON.stringify(fx));
xssFx.intel_workbench.intel_summary.master_couplings_live.couplings[0].symbol = '<script>alert("x")</script>';
xssFx.intel_workbench.intel_summary.master_couplings_live.couplings[0].action = '<img src=x onerror=alert(1)>';
xssFx.intel_workbench.intel_summary.fleet_live_audit.standalone_fleet.bots[0].host_region = '"><svg onload=alert(1)>';
const xssHtml = IW.renderLiveTrackingPanelHtml(xssFx, { ltTab: "all" });

const hasCouplingsMnemonic = appCode.includes('mnemonic: "COUPLINGS"') && appCode.includes('[data-lt-couplings="1"]');
const hasFleetMnemonic = appCode.includes('mnemonic: "FLEET11"') && appCode.includes('[data-lt-fleet="1"]');
const hasKimchiMnemonic = appCode.includes('mnemonic: "KIMCHI"') && appCode.includes('[data-lt-venues="1"]');
const hasLtTabHandler = appCode.includes('closest("[data-lt-tab]")');

console.log(JSON.stringify({
  version: IW.version,
  tabs: IW.LIVE_TRACK_TABS,
  couplingCatalogLen: IW.MASTER_COUPLING_CATALOG.length,
  botCatalogLen: IW.STANDALONE_BOT_CATALOG.length,
  fullHtml,
  couplingsTabHtml,
  fleetTabHtml,
  venuesTabHtml,
  offlineHtml,
  xssHtml,
  hasCouplingsMnemonic,
  hasFleetMnemonic,
  hasKimchiMnemonic,
  hasLtTabHandler,
}));
""",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [node, str(vm_script), str(V2 / "intel_workbench.js"), str(V2 / "app.js"), str(fx_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=True,
    )
    out = json.loads(proc.stdout)

    assert out["version"] == "26.10.2"
    assert out["tabs"][:4] == ["all", "couplings", "fleet", "venues"]
    assert out["couplingCatalogLen"] == 15
    assert out["botCatalogLen"] == 11
    assert out["hasCouplingsMnemonic"] is True
    assert out["hasFleetMnemonic"] is True
    assert out["hasKimchiMnemonic"] is True
    assert out["hasLtTabHandler"] is True

    full_html: str = out["fullHtml"]
    assert 'data-live-tracking-panel="1"' in full_html
    assert 'data-lt-couplings="1"' in full_html
    assert 'data-lt-fleet="1"' in full_html
    assert 'data-lt-venues="1"' in full_html
    # Preserves strict board ordering invariant
    assert (
        full_html.index('data-master-desks-board="1"')
        < full_html.index('data-solana-speed-stack="1"')
        < full_html.index('data-live-tracking-panel="1"')
        < full_html.index('class="iw-grid"')
    )
    # All 15 couplings & all 11 bots rendered
    for cid in EXPECTED_15_COUPLINGS:
        assert f'data-lt-coupling="{cid}"' in full_html
    for bid in EXPECTED_11_BOTS:
        assert f'data-lt-bot="{bid}"' in full_html
    assert "18/18 VERIFIED" in full_html
    assert "#776128b76448" in full_html
    assert "11/11 DISARMED" in full_html
    assert "carry_sameday Phase-A Gate" in full_html
    assert "2026-12-09" in full_html
    assert "OFFLINE SAMPLE" in full_html
    assert "LOCAL VERIFIED" in full_html
    assert "data-act=" not in full_html
    assert "NaN" not in full_html and "undefined" not in full_html

    # Tab isolation
    assert 'data-lt-couplings="1"' in out["couplingsTabHtml"]
    assert 'data-lt-fleet="1"' not in out["couplingsTabHtml"]
    assert 'data-lt-fleet="1"' in out["fleetTabHtml"]
    assert 'data-lt-venues="1"' not in out["fleetTabHtml"]
    assert 'data-lt-venues="1"' in out["venuesTabHtml"]
    assert 'data-lt-couplings="1"' not in out["venuesTabHtml"]

    # Offline standby renders cleanly with zero fabricated values
    off_html: str = out["offlineHtml"]
    assert "OFFLINE FALLBACK" in off_html
    assert "Standby" in off_html
    assert "NaN" not in off_html and "undefined" not in off_html

    # Strict XSS escaping & zero inline event handlers (v21.15.0 renders legitimate CSP-'self' inline <svg> charts)
    xss_html: str = out["xssHtml"]
    assert "<script>" not in xss_html
    assert "<img " not in xss_html
    assert "<svg onload=" not in xss_html
    assert not re.search(r"<[^>]*\bon[a-z]+\s*=", xss_html, re.IGNORECASE)
    assert "&lt;svg onload=alert(1)&gt;" in xss_html
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in xss_html
    assert "&lt;img src=x onerror=alert(1)&gt;" in xss_html


# ------------------------------------------------------------------ 6. Version, SW, CSP 'self', node --check & Security Audit
def test_version_sw_csp_self_js_syntax_and_security_audit():
    assert V.VERSION == "26.10.2"
    assert V.SHELL == "apex-shell-v26-10-2"
    assert f'const SHELL = "{V.SHELL}";' in SW_JS.read_text(encoding="utf-8")
    assert 'const VERSION = "26.10.2";' in (V2 / "intel_workbench.js").read_text(encoding="utf-8")
    assert 'version: "26.10.2"' in (V2 / "frontier_viz.js").read_text(encoding="utf-8")

    # Strict CSP 'self' audit on modified static assets
    for path in (V2 / "intel_workbench.js", V2 / "app.css", V2 / "index.html", SW_JS):
        text = path.read_text(encoding="utf-8")
        urls = re.findall(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", text)
        assert not urls, f"External URL found in {path.name}: {urls}"
        assert "eval(" not in text and "new Function" not in text

    # `node --check` on sw.js and every v2/*.js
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
