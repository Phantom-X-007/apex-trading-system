"""Wave 38-C (Pure Lane A) tests: Control Center v21.16.0 (`apex-shell-v21-16`)
26-Stage Live Refresh + `100.00% Pre-Account Complete / Only Real Account Connection Left`
Dual-Meter Readiness Banner, Upgraded Stage 1 Split Cards & Universal 14-Venue Global
Execution Connector Dashboard.
"""
from __future__ import annotations

import copy
import hashlib
import http.server
import json
import mimetypes
import re
import shutil
import socketserver
import subprocess
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parent.parent
V2 = ROOT / "apex" / "app" / "static" / "v2"
SW_JS = ROOT / "apex" / "app" / "static" / "sw.js"

from apex import multi_venue_golive_connector as MVGC  # noqa: E402
from apex import pre_account_readiness_verifier as PARV  # noqa: E402
from apex import security_audit as SA  # noqa: E402
from apex import tuesday_golive_preflight as TGP  # noqa: E402
from apex import zero_cap_4chain_deployment_harness as ZC4C  # noqa: E402
from apex.app import data as D  # noqa: E402
from apex.app import version as V  # noqa: E402
from scripts import refresh_live_master_app as RLM  # noqa: E402

NEW_4_STAGE_FILES = (
    ("pre_account_verification_receipt.json", "apex.pre_account_verification_receipt.v1", "pre_account_verification_receipt"),
    ("zero_cap_4chain_preflight.json", "apex.zero_cap_4chain_preflight.v1", "zero_cap_4chain_preflight"),
    ("live_funding_readiness.json", "apex.live_funding_readiness.v1", "live_funding_readiness"),
    ("multi_venue_golive_connector.json", "apex.multi_venue_golive_connector.v1", "multi_venue_golive_connector"),
)

EXPECTED_14_LIVE_TRACK_TABS = [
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


def _make_full_100pct_pre_account_summary(base_snap: dict[str, Any]) -> dict[str, Any]:
    """Clone offline-refreshed summary and simulate a 100.00% verified full-run receipt + 16/16 public probes."""
    snap = copy.deepcopy(base_snap)
    snap["pre_account_verification_receipt"] = {
        "schema": "apex.pre_account_verification_receipt.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": "OK",
        "available": True,
        "disarmed": True,
        "observed_at_ms": 1_796_000_000_000,
        "age_s": 5.0,
        "hashed": True,
        "sha12": "a1b2c3d4e5f6",
        "run_flags": {"probe_public_rpcs": True, "run_subprocesses": True},
        "summary": {
            "all_engineering_checks_passed": True,
            "engineering_readiness_pct": 100.0,
            "engineering_checks_passed": 35,
            "engineering_checks_total": 35,
            "verification_suites_passed": 10,
            "verification_suites_total": 10,
            "failed_suites": [],
            "stage_1_systems_100pct_pre_account": 7,
            "stage_1_systems_total": 7,
            "only_real_account_connection_remaining": True,
            "owner_account_steps_remaining": [
                "CONFIGURE_PRIVATE_RPC_ON_OWNER_HOST",
                "CONFIGURE_ISOLATED_GAS_WALLET",
                "OWNER_EXPLICIT_ARMING_APPROVAL",
            ],
        },
        "checks": {
            "security_audit": {"ok": True, "passed": 7, "total": 7, "violations": 0, "executed": True},
            "rust_hot_path": {"ok": True, "active_kernels": 13, "total_kernels": 13, "all_under_1ms": True, "solana_p99_us": 146.0, "multichain_p99_us": 88.0, "speed_stack_p99_us": 22.0},
            "mev_launch_lock": {"ok": True, "checked_files": 18, "expected_files": 18, "artifact_verified": True, "bytecode_sha12": "776128b76448"},
            "mev_bot_tests": {"ok": True, "passed": 291, "failed": 0, "total": 291, "executed": True},
            "standalone_bot_soak": {"ok": True, "bots_passed": 10, "bots_total": 10, "tests_passed": 468, "tests_failed": 0, "tests_total": 468, "arb_ath_parity_verified": True, "executed": True},
            "ofa_intent_solver_tests": {"ok": True, "passed": 12, "failed": 0, "total": 12, "executed": True},
            "public_rpc_probes": {"ok": True, "passed_count": 7, "total_count": 7, "executed": True, "networks": {n: "PASS" for n in ("arbitrum", "base", "optimism", "ethereum", "solana", "sui", "hyperevm")}},
            "atomic_flash_loan_engine": {"ok": True, "patterns_verified": 5, "rust_python_parity": True, "drift_hard_blocked": True, "kamino_zero_bp_refused": True, "atomic_revert_gate_observed": True, "illegitimate_edges_refused": True},
            "nextgen_zero_cap_infra": {"ok": True, "all_primitives_verified": True, "solana_alt_under_mtu": True, "sui_gas_pool_verified": True, "evm_revm_gate_verified": True, "hyperliquid_nonce_pool_verified": True, "hard_lines_enforced": True, "three_plane_isolated": True},
            "three_plane_operational_isolation": {"ok": True, "apex_unified_isolated_from_intafaced": True, "no_customer_order_reads": True, "apex_pays_no_builder_fee": True, "python_files_scanned": 220},
        },
        "source": "state/pre_account_verification_receipt.json",
    }
    snap["zero_cap_4chain_preflight"]["pre_account_summary"].update({
        "engineering_checks_passed": 14,
        "engineering_checks_total": 14,
        "engineering_readiness_pct": 100.0,
        "all_engineering_checks_passed": True,
        "public_rpc_probed": True,
        "public_rpc_passed": 7,
        "public_rpc_total": 7,
        "public_rpc_verified": True,
        "only_account_connection_remaining": True,
    })
    snap["live_funding_readiness"]["overall"].update({
        "pre_account_engineering_checks_passed": 8,
        "pre_account_engineering_checks_total": 8,
        "pre_account_engineering_readiness_pct": 100.0,
    })
    snap["multi_venue_golive_connector"]["summary"].update({
        "public_api_probes_requested": True,
        "public_api_probes_passed": 13,
        "public_api_probes_total": 13,
        "public_api_endpoints_passed": 16,
        "public_api_endpoints_total": 16,
    })
    for row in snap["multi_venue_golive_connector"]["venues"]:
        if row["status"] == "ACTIVE":
            row["public_api_probe"] = "PASS"
    zc = snap["zero_collateral_golive"]
    zc["pre_account_readiness_summary"] = {
        "stage_1_engineering_avg_pct": 100.0,
        "stage_1_100pct_engineering_count": 7,
        "stage_1_total": 7,
        "only_real_account_connection_remaining": True,
        "headline": "All 7 Stage 1 systems pass every engineering gate. Only the real account connection remains.",
    }
    for row in zc["stage_1_zero_collateral"]:
        row["engineering_checklist"] = {k: True for k in row["engineering_checklist"]}
        row["engineering_readiness_pct"] = 100.0
        row["account_connection_checklist"] = {k: False for k in row["account_connection_checklist"]}
        row["account_connection_readiness_pct"] = 0.0
        row["only_account_connection_remaining"] = True
        row["readiness_score_pct"] = 62.5
    return snap


@pytest.fixture(scope="module")
def w38c_refresh_bundle(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Run all 26 stages once in offline-only mode into an isolated temp directory."""
    state_dir = tmp_path_factory.mktemp("w38c_v21_16_state")
    now_ms = 1_796_000_000_000
    report = RLM.run_live_master_refresh(
        state_dir=state_dir,
        repo_root=ROOT,
        offline_only=True,
        now_ms=now_ms,
        run_solana_bench=False,
    )
    summary_snap = D.intel_summary_snapshot(state_dir / "intel_summary.json")
    tuesday_snap = D.tuesday_golive_snapshot(state_dir / "tuesday_golive.json")
    return {
        "state_dir": state_dir,
        "report": report,
        "summary_snap": summary_snap,
        "tuesday_snap": tuesday_snap,
    }


# ------------------------------------------------------------------ 1. 26-Stage Refresh Wiring & Ordering
def test_26_stage_offline_refresh_outputs_zero_float_sha_verified(w38c_refresh_bundle: dict[str, Any]):
    state_dir: Path = w38c_refresh_bundle["state_dir"]
    report: dict[str, Any] = w38c_refresh_bundle["report"]

    assert report["schema"] == "apex.live_master_refresh_report.v1"
    assert report["paper_shadow_only"] is True
    assert report["live_order_capable"] is False
    assert report["offline_only"] is True
    assert report["stages_completed"] == 51  # Wave 46-C: 26 core + 13 frontier-engine + 4 public-recorder + 8 Wave 43-46 stages
    assert report["stages_total"] == 51
    non_bench_errors = {k: v for k, v in report["isolated_errors"].items() if v != "BENCH_SKIPPED"}
    assert non_bench_errors == {}, f"Unexpected isolated errors: {non_bench_errors}"
    assert not (state_dir / "mainnet" / "ARMED").exists()

    for fname, expected_schema, report_key in NEW_4_STAGE_FILES:
        fp = state_dir / fname
        assert fp.is_file(), f"Missing Wave 38-C snapshot: {fname}"
        doc = json.loads(fp.read_text(encoding="utf-8"))
        assert doc["schema"] == expected_schema
        assert doc["paper_shadow_only"] is True
        assert doc["live_order_capable"] is False
        _assert_no_raw_floats(doc, fname)
        assert _verify_canonical_sha256(doc), f"SHA-256 mismatch for {fname}"
        assert report[report_key] is not None
        assert report[report_key]["sha12"] == doc["snapshot_sha256"][:12]

    # Native module integrity verifiers pass on persisted files
    assert PARV.verify_receipt(json.loads((state_dir / "pre_account_verification_receipt.json").read_text(encoding="utf-8"))) is True
    assert ZC4C.verify_snapshot(json.loads((state_dir / "zero_cap_4chain_preflight.json").read_text(encoding="utf-8"))) is True
    assert MVGC.verify_snapshot(json.loads((state_dir / "multi_venue_golive_connector.json").read_text(encoding="utf-8"))) is True
    assert TGP.verify_tuesday_golive_snapshot(json.loads((state_dir / "tuesday_golive.json").read_text(encoding="utf-8"))) is True

    # Dependency ordering proof: Stage 23 receipt was written BEFORE Stages 22 and 25
    zc_doc = json.loads((state_dir / "zero_collateral_golive.json").read_text(encoding="utf-8"))
    assert zc_doc["source_evidence"]["pre_account_verification_receipt"]["status"] == "VERIFIED_SNAPSHOT"
    assert "pre_account_readiness_summary" in zc_doc
    lf_doc = json.loads((state_dir / "live_funding_readiness.json").read_text(encoding="utf-8"))
    assert lf_doc["pre_account_receipt"]["status"] == "VERIFIED"
    assert lf_doc["overall"]["gas_only_stage_1_verdict"] == "READY_FOR_OWNER_REVIEW"

    # Stage 26 14 active venues at 100.00% + 2 hard guards
    mv_doc = json.loads((state_dir / "multi_venue_golive_connector.json").read_text(encoding="utf-8"))
    assert mv_doc["summary"]["active_venues_count"] == 14
    assert mv_doc["summary"]["venues_100pct_engineering_ready"] == 14
    assert mv_doc["summary"]["avg_engineering_readiness_pct"] == "100.00"
    assert mv_doc["summary"]["total_venue_rows"] == 16
    assert [g["venue_id"] for g in mv_doc["guards"]] == ["drift", "icmarkets_mt5"]


# ------------------------------------------------------------------ 2. Viewer-Safe data.py Loaders & Redaction
def test_wave38c_data_loaders_wired_fail_closed_and_redacted(
    w38c_refresh_bundle: dict[str, Any],
    tmp_path: Path,
):
    snap = w38c_refresh_bundle["summary_snap"]
    assert snap["available"] is True

    # 2A: Zero-collateral dual-meter fields passed through
    zc = snap["zero_collateral_golive"]
    assert zc["available"] is True
    assert isinstance(zc["pre_account_readiness_summary"], dict)
    assert zc["pre_account_readiness_summary"]["stage_1_total"] == 7
    for row in zc["stage_1_zero_collateral"]:
        assert set(row["engineering_checklist"].keys()) == {
            "source_present",
            "production_fast_path_verified",
            "atomic_revert_evidence",
            "hard_lines_evidence",
            "disarmed_dry_run_passed",
        }
        assert set(row["account_connection_checklist"].keys()) == {
            "runner_rpc_verified",
            "launch_prerequisites_verified",
            "gas_reserve_verified",
        }
        assert row["engineering_readiness_pct"] is not None
        assert row["account_connection_readiness_pct"] == 0.0
        assert isinstance(row["only_account_connection_remaining"], bool)

    # 2B: All 4 new loaders wired into intel_summary_snapshot
    rc = snap["pre_account_verification_receipt"]
    assert rc["available"] is True
    assert rc["checks"]["security_audit"]["passed"] == 7
    assert rc["checks"]["security_audit"]["total"] == 7
    assert rc["checks"]["rust_hot_path"]["total_kernels"] == 13
    assert rc["checks"]["mev_launch_lock"]["expected_files"] == 18

    fc = snap["zero_cap_4chain_preflight"]
    assert fc["available"] is True
    assert set(fc["chains"].keys()) == {"evm", "solana", "sui", "hyperevm"}
    assert fc["gas_plan"]["starter_total_usd"] == pytest.approx(150.0)
    assert fc["gas_plan"]["full_total_usd"] == pytest.approx(450.0)

    lf = snap["live_funding_readiness"]
    assert lf["available"] is True
    assert lf["authorizes_capital"] is False
    assert len(lf["checks"]) == 11
    assert lf["overall"]["pre_account_engineering_checks_total"] == 8

    mv = snap["multi_venue_golive_connector"]
    assert mv["available"] is True
    assert mv["summary"]["active_venues_count"] == 14
    assert mv["summary"]["venues_100pct_engineering_ready"] == 14
    assert len(mv["venues"]) == 16
    by_id = {r["venue_id"]: r for r in mv["venues"]}
    assert by_id["drift"]["status"] == "HARD_BLOCKED"
    assert by_id["icmarkets_mt5"]["status"] == "LIVE_AUTHORIZED_DISARMED"
    # Strict allowlist: zero raw URLs, hosts, or signing file paths
    mv_blob = json.dumps(mv)
    assert "https://" not in mv_blob and "http://" not in mv_blob
    assert "fapi.binance.com" not in mv_blob
    assert "public_probe_hosts" not in mv_blob
    assert "signing_components" not in mv_blob

    # 2C: Missing files fail closed cleanly
    for fn in (
        D.pre_account_verification_receipt_snapshot,
        D.zero_cap_4chain_preflight_snapshot,
        D.live_funding_readiness_snapshot,
        D.multi_venue_golive_connector_snapshot,
    ):
        missing = fn(tmp_path / "missing_file.json")
        assert missing["available"] is False
        assert missing["status"] == "OFFLINE_NO_SNAPSHOT"

    # 2D: Unsafe / live_order_capable=True payloads fail closed
    for fn, schema in (
        (D.pre_account_verification_receipt_snapshot, "apex.pre_account_verification_receipt.v1"),
        (D.zero_cap_4chain_preflight_snapshot, "apex.zero_cap_4chain_preflight.v1"),
        (D.live_funding_readiness_snapshot, "apex.live_funding_readiness.v1"),
        (D.multi_venue_golive_connector_snapshot, "apex.multi_venue_golive_connector.v1"),
    ):
        bad_file = tmp_path / f"bad_{schema}.json"
        bad_file.write_text(
            json.dumps({"schema": schema, "paper_shadow_only": True, "live_order_capable": True}),
            encoding="utf-8",
        )
        res = fn(bad_file)
        assert res["available"] is False
        assert res["status"] == "INVALID"

    # 2E: Redaction proof against poison paths, URLs, 0x wallet, Base58, API key, XSS
    poison_text = (
        "Leak C:\\Users\\Owner\\.env and /home/ops/keys.json and https://leak.example.com/secret "
        "host api.secret.io wallet 0x1234567890abcdef1234567890abcdef12345678 "
        "key sk-proj-AbCdEfGhIjKlMnOpQrStUv <script>alert(1)</script> safe text"
    )
    poison_mv = tmp_path / "poison_mv.json"
    poison_mv.write_text(
        json.dumps({
            "schema": "apex.multi_venue_golive_connector.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "generated_at_ms": 1_796_000_000_000,
            "margin_cap_per_venue": "0.80",
            "venues": [{
                "venue_id": "bybit_v5",
                "display_name": poison_text,
                "tier": 2,
                "status": "ACTIVE",
                "rollout_order": 5,
                "venue_kind": "cex",
                "engineering_readiness_pct": "100.00",
                "engineering_checks_passed": 6,
                "engineering_checks_total": 6,
                "account_connected": False,
                "public_api_probe": "PASS",
                "margin_cap": "0.80",
                "required_env_vars": ["BYBIT_API_KEY", "not_a_secret=sk-proj-1234567890"],
                "enabled_strategies": ["SPOT_PERP_BASIS"],
                "connection_instructions": [poison_text],
                "notes": [poison_text],
            }],
            "guards": [],
            "summary": {"active_venues_count": 1, "venues_100pct_engineering_ready": 1, "three_plane_isolation_verified": True},
            "snapshot_sha256": "b" * 64,
        }),
        encoding="utf-8",
    )
    redacted_mv = D.multi_venue_golive_connector_snapshot(poison_mv)
    blob = json.dumps(redacted_mv)
    assert "C:\\Users\\Owner" not in blob
    assert "/home/ops/keys.json" not in blob
    assert "leak.example.com" not in blob
    assert "api.secret.io" not in blob
    assert "0x1234567890abcdef1234567890abcdef12345678" not in blob
    assert "sk-proj-" not in blob
    assert "<script>" not in blob.lower()
    assert redacted_mv["venues"][0]["required_env_vars"] == ["BYBIT_API_KEY"]


# ------------------------------------------------------------------ 3. Node VM Rendering: Dual-Meter, Split Stage 1, 14 Venues & 14 Tabs
def test_node_vm_renders_v21_16_dual_meter_14_venues_and_14_tabs(w38c_refresh_bundle: dict[str, Any]):
    node = shutil.which("node")
    assert node, "Node.js is required for JS VM verification"

    full_snap = _make_full_100pct_pre_account_summary(w38c_refresh_bundle["summary_snap"])
    tuesday_snap = copy.deepcopy(w38c_refresh_bundle["tuesday_snap"])
    tuesday_snap["system_blocker_count"] = 0
    tuesday_snap["readiness_state"] = "READY_FOR_OWNER_ACCOUNT_CONNECTION"
    tuesday_snap["pre_account_engineering_ready"] = True

    payload = {
        "intel_summary": full_snap,
        "intel_workbench": {
            "intel_summary": full_snap,
            "tuesday_golive": tuesday_snap,
        },
    }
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
  bannerOwner: IW.renderPreAccountDualMeterHtml(payload, { viewer: false, hideBalance: false }),
  bannerViewer: IW.renderPreAccountDualMeterHtml(payload, { viewer: true, hideBalance: true }),
  bannerOffline: IW.renderPreAccountDualMeterHtml({}, { viewer: false, hideBalance: false }),
  zcOwner: IW.renderZeroCollateralRolloutHtml(payload, { viewer: false, hideBalance: false }),
  mvAll: IW.renderMultiVenueConnectorHtml(payload, { mvTier: "ALL", viewer: false, hideBalance: false }),
  mvT1: IW.renderMultiVenueConnectorResultsHtml(payload, { mvTier: "TIER_1" }),
  mvT2: IW.renderMultiVenueConnectorResultsHtml(payload, { mvTier: "TIER_2" }),
  mvT3: IW.renderMultiVenueConnectorResultsHtml(payload, { mvTier: "TIER_3" }),
  mvGuards: IW.renderMultiVenueConnectorResultsHtml(payload, { mvTier: "GUARDS" }),
  homeNeural: IW.renderHomeUpgradeDeckHtml(payload, { isNeuralRoute: true, viewer: false, hideBalance: false }),
  homeViewer: IW.renderHomeUpgradeDeckHtml(payload, { isNeuralRoute: true, viewer: true, hideBalance: true }),
  tabHtmls,
};
process.stdout.write(JSON.stringify(out));
"""
    res = subprocess.run(
        [node, "-e", script, str(V2 / "intel_workbench.js")],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=True,
    )
    out = json.loads(res.stdout)
    assert out["version"] == "26.10.2"
    assert out["tabs"] == EXPECTED_14_LIVE_TRACK_TABS

    # 1. Dual-Meter Banner
    bo = out["bannerOwner"]
    assert 'data-v21-16-pre-account-banner="1"' in bo
    assert "PRE-ACCOUNT ENGINEERING READINESS:" in bo
    assert "100.00% COMPLETE" in bo
    assert "ONLY REAL ACCOUNT CONNECTION LEFT (OWNER ONLY): 0/14 CONNECTED" in bo
    assert "7/7 Stage 1 Zero-Cap" in bo
    assert "14/14 Global Venues" in bo
    assert "8/8 Pre-Funding Checks" in bo
    assert "0 System Blockers" in bo
    assert "13/13 Rust &lt; 1ms" in bo or "13/13 Rust < 1ms" in bo
    assert "18/18 MEV Lock" in bo
    assert "291/291 MEV Tests" in bo
    assert "468/468 Bot Soak" in bo
    assert "7/7 Security" in bo
    assert "16/16 Public Probes" in bo
    assert "#/treasury/golive" in bo
    assert "data-act=" not in bo

    # Viewer isolation + hideBalance masking
    bv = out["bannerViewer"]
    assert "#/treasury/golive" not in bv
    assert "VIEW-ONLY" in bv
    assert "••••" in bv
    assert "$150" not in bv and "$450" not in bv
    assert "data-act=" not in bv

    # Offline fallback
    assert "STANDBY" in out["bannerOffline"]
    assert "NaN" not in out["bannerOffline"] and "undefined" not in out["bannerOffline"]

    # 2. Upgraded Stage 1 Cards (ZC01-ZC07)
    zc_html = out["zcOwner"]
    assert zc_html.count('data-v21-16-s1-eng="1"') == 7
    assert zc_html.count('data-v21-16-s1-acct="1"') == 7
    assert "Eng 100%" in zc_html
    assert "Account 0% (Connect Wallet/RPC)" in zc_html

    # 3. 14-Venue Global Execution Connector + Tier filters
    mv_html = out["mvAll"]
    assert 'data-v21-16-multi-venue-connector="1"' in mv_html
    assert "14/14 ENG 100%" in mv_html
    assert "16/16 PROBES PASS" in mv_html
    assert "DRIFT HARD BLOCKED" in mv_html
    assert "MT5 LIVE AUTH · DISARMED" in mv_html
    assert "PERMANENTLY BLOCKED" in mv_html
    assert "DISARMED (MT5 BRIDGE)" in mv_html
    assert "BYBIT_API_KEY" in mv_html
    assert "HL_MAINNET_ADDRESS" in mv_html
    assert "data-act=" not in mv_html
    assert "https://" not in mv_html and "http://" not in mv_html
    assert out["mvT1"]["shownCount"] == 4
    assert out["mvT2"]["shownCount"] == 5
    assert out["mvT3"]["shownCount"] == 5
    assert out["mvGuards"]["shownCount"] == 2
    assert 'data-mv-venue="drift"' in out["mvGuards"]["html"]
    assert 'data-mv-venue="icmarkets_mt5"' in out["mvGuards"]["html"]

    # 4. All 14 Live Tracking Tabs + zero_cap banner + venues_14 tab
    for t in EXPECTED_14_LIVE_TRACK_TABS:
        assert f'data-lt-active-tab="{t}"' in out["tabHtmls"][t]
        assert "data-act=" not in out["tabHtmls"][t]
    assert 'data-v21-16-pre-account-banner="1"' in out["tabHtmls"]["zero_cap"]
    assert 'data-v21-16-multi-venue-connector="1"' in out["tabHtmls"]["venues_14"]

    # 5. Home Neural & Viewer Isolation
    assert 'data-v21-16-pre-account-banner="1"' in out["homeNeural"]
    assert 'data-v21-16-multi-venue-connector="1"' in out["homeNeural"]
    assert "#/treasury/golive" not in out["homeViewer"]
    assert "data-act=" not in out["homeViewer"]


# ------------------------------------------------------------------ 4. Playwright Headless Chromium Desktop + Mobile E2E
def test_playwright_v21_16_desktop_mobile_dual_meter_14venues_and_viewer_isolation(
    w38c_refresh_bundle: dict[str, Any],
):
    pw = pytest.importorskip("playwright.sync_api")

    full_snap = _make_full_100pct_pre_account_summary(w38c_refresh_bundle["summary_snap"])
    tuesday_snap = copy.deepcopy(w38c_refresh_bundle["tuesday_snap"])
    tuesday_snap["system_blocker_count"] = 0
    tuesday_snap["readiness_state"] = "READY_FOR_OWNER_ACCOUNT_CONNECTION"
    tuesday_snap["pre_account_engineering_ready"] = True
    index_html_tpl = (V2 / "index.html").read_text(encoding="utf-8")

    overview_payload = {
        "version": V.VERSION,
        "intel_summary": full_snap,
        "intel_workbench": {
            "overall_status": "OK",
            "present_count": 23,
            "total_verticals": 23,
            "intel_summary": full_snap,
            "tuesday_golive": tuesday_snap,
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
        "/api/mainnet": {
            "armed": False,
            "halt": False,
            "flatten": False,
            "hard_cap": 250000,
            "config": {"cap_usd": 5000, "max_dd": 0.10, "max_day": 0.03},
            "readiness": {"ready": False, "items": []},
            "dry_run": {},
            "allocation": {"proposals": [], "sleeves": {}},
        },
        "/api/mainnet/liquidity": {"ok": False, "error": "Offline fixture"},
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

    owner_routes = (
        "#/home/launch",
        "#/home/overview",
        "#/home/neural",
        "#/strategies/stacks",
        "#/treasury/golive",
    )

    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for label, vp in (("desktop", {"width": 1440, "height": 900}), ("mobile", {"width": 390, "height": 844})):
                    role_box["role"] = "owner"
                    ctx = browser.new_context(viewport=vp, service_workers="block")
                    page = ctx.new_page()
                    console_errors: list[str] = []
                    page_errors: list[str] = []
                    page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
                    page.on("pageerror", lambda err: page_errors.append(str(err)))

                    for route in owner_routes:
                        page.goto(f"{base_url}/{route}", wait_until="domcontentloaded", timeout=20000)
                        if route in ("#/home/launch", "#/home/overview", "#/home/neural", "#/treasury/golive"):
                            page.wait_for_selector('[data-v21-16-pre-account-banner="1"]', state="visible", timeout=15000)
                        if route == "#/home/launch":
                            page.wait_for_selector("#fv-home-launch-hub", state="attached", timeout=15000)
                            assert page.locator("#fv-home-launch-hub").count() == 1
                        if route == "#/home/neural":
                            page.wait_for_selector('[data-v21-16-multi-venue-connector="1"]', state="visible", timeout=15000)
                            assert page.locator('[data-v21-16-s1-eng="1"]').count() == 7
                            assert page.locator('[data-v21-16-s1-acct="1"]').count() == 7
                        if route == "#/strategies/stacks":
                            page.wait_for_selector('[data-v21-15-perf-ledger="1"]', state="visible", timeout=15000)

                        dims = page.evaluate(
                            "() => ({ innerWidth: window.innerWidth, docScroll: document.documentElement.scrollWidth, bodyScroll: document.body.scrollWidth })"
                        )
                        assert dims["docScroll"] <= dims["innerWidth"], f"{label} {route} doc overflow: {dims}"
                        assert dims["bodyScroll"] <= dims["innerWidth"], f"{label} {route} body overflow: {dims}"
                        if label == "mobile":
                            tabbar_cnt = page.locator("nav.tabbar a, nav.tabbar button").count()
                            assert 0 < tabbar_cnt <= 6, f"Owner mobile tabbar exceeded cap: {tabbar_cnt}"

                    # Interactive verification on desktop #/home/neural
                    if label == "desktop":
                        page.goto(f"{base_url}/#/home/neural", wait_until="domcontentloaded", timeout=20000)
                        page.wait_for_selector('[data-v21-16-multi-venue-connector="1"] [data-mv-venue]', state="visible", timeout=15000)
                        assert page.locator("[data-lt-tab]").count() == 14

                        # Tier filter pills on 14-Venue Connector
                        assert page.locator('[data-v21-16-multi-venue-connector="1"] [data-mv-venue]').count() == 16
                        for tier_id, expected_cnt in (("TIER_1", 4), ("TIER_2", 5), ("TIER_3", 5), ("GUARDS", 2), ("ALL", 16)):
                            page.click(f'[data-v21-16-multi-venue-connector="1"] [data-mv-filter-tier="{tier_id}"]')
                            got = page.locator('[data-v21-16-multi-venue-connector="1"] [data-mv-venue]').count()
                            assert got == expected_cnt, f"Tier {tier_id}: expected {expected_cnt}, got {got}"

                        # Live Tracking tab switching including new venues_14 and zero_cap
                        for tab_id in ("venues_14", "zero_cap", "couplings", "all"):
                            page.click(f'[data-lt-tab="{tab_id}"]')
                            page.wait_for_selector(f'[data-lt-active-tab="{tab_id}"]', state="visible", timeout=15000)

                    assert console_errors == [], f"{label} console errors: {console_errors}"
                    assert page_errors == [], f"{label} page errors: {page_errors}"
                    ctx.close()

                # Viewer isolation across desktop + mobile
                role_box["role"] = "viewer"
                for label, vp in (("desktop", {"width": 1440, "height": 900}), ("mobile", {"width": 390, "height": 844})):
                    ctx = browser.new_context(viewport=vp, service_workers="block")
                    page = ctx.new_page()
                    v_errors: list[str] = []
                    v_console: list[str] = []
                    page.on("console", lambda msg: v_console.append(msg.text) if msg.type == "error" else None)
                    page.on("pageerror", lambda err: v_errors.append(str(err)))
                    for route in ("#/home/overview", "#/home/neural"):
                        page.goto(f"{base_url}/{route}", wait_until="domcontentloaded", timeout=20000)
                        page.wait_for_selector('[data-v21-16-pre-account-banner="1"]', state="visible", timeout=15000)
                        assert page.locator('[data-v21-16-pre-account-banner="1"] a[href="#/treasury/golive"]').count() == 0
                        assert page.locator('[data-v21-16-pre-account-banner="1"] [data-act]').count() == 0
                        if route == "#/home/neural":
                            page.wait_for_selector('[data-v21-16-multi-venue-connector="1"]', state="visible", timeout=15000)
                            assert page.locator('[data-v21-16-multi-venue-connector="1"] [data-act]').count() == 0
                        dims = page.evaluate(
                            "() => ({ innerWidth: window.innerWidth, docScroll: document.documentElement.scrollWidth, bodyScroll: document.body.scrollWidth })"
                        )
                        assert dims["docScroll"] <= dims["innerWidth"], f"viewer {label} {route} doc overflow: {dims}"
                        assert dims["bodyScroll"] <= dims["innerWidth"], f"viewer {label} {route} body overflow: {dims}"
                        if label == "mobile":
                            tabbar_cnt = page.locator("nav.tabbar a, nav.tabbar button").count()
                            assert 0 < tabbar_cnt <= 5, f"Viewer mobile tabbar exceeded cap: {tabbar_cnt}"
                    assert v_console == [] and v_errors == []
                    ctx.close()
            finally:
                browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()


# ------------------------------------------------------------------ 5. Version, SW, Mnemonics, CSP 'self' & Security Audit
def test_v21_16_version_sw_mnemonics_csp_and_security_audit():
    assert V.VERSION == "26.10.2"
    assert V.SHELL == "apex-shell-v26-10-2"
    assert f'const SHELL = "{V.SHELL}";' in SW_JS.read_text(encoding="utf-8")
    assert 'const VERSION = "26.10.2";' in (V2 / "intel_workbench.js").read_text(encoding="utf-8")
    assert 'version: "26.10.2"' in (V2 / "frontier_viz.js").read_text(encoding="utf-8")

    app_js = (V2 / "app.js").read_text(encoding="utf-8")
    assert 'mnemonic: "VENUES14"' in app_js
    assert 'mnemonic: "PREACCT"' in app_js
    assert 'closest("[data-mv-filter-tier]")' in app_js
    # Wave 57 security firewall: static index.html #cmdk-input stays neutral (never leaks internal mnemonics to TERMINAL seats)
    idx_html = (V2 / "index.html").read_text(encoding="utf-8")
    assert 'id="cmdk-input"' in idx_html
    assert "CMDK_PLACEHOLDER_INTERNAL" in app_js and "CMDK_PLACEHOLDER_TERMINAL" in app_js

    for path in (V2 / "intel_workbench.js", V2 / "app.css", V2 / "index.html", SW_JS):
        text = path.read_text(encoding="utf-8")
        urls = re.findall(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", text)
        assert not urls, f"External URL found in {path.name}: {urls}"
        assert "eval(" not in text and "new Function" not in text

    # app.js has two pre-existing help-doc strings (tailscale.com, hc-ping.com); verify zero new external URLs or eval
    app_urls = set(re.findall(r"https?://[A-Za-z0-9.\-]+(?::\d+)?", app_js))
    assert app_urls <= {"https://tailscale.com", "https://hc-ping.com"}, f"Unexpected URL in app.js: {app_urls}"
    assert "eval(" not in app_js and "new Function" not in app_js

    audit = SA.run_audit(ROOT)
    assert audit["ok"] is True
    assert len(audit["findings"]) == 0
    assert len(audit["checks"]) == 7
    assert all(v["passed"] is True for v in audit["checks"].values())


def test_refresh_advances_readiness_wall_clock_when_now_ms_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Live wall-clock runs must refresh now_ms for readiness stages so active testnet daemons never appear in the future."""
    from scripts import refresh_live_master_app as rlm

    base_ms = 1_796_021_000_000
    calls = {"n": 0}

    def _advancing_wall_ms() -> int:
        calls["n"] += 1
        # Simulate wall clock advancing 3 minutes after initial snapshot capture
        return base_ms if calls["n"] <= 2 else base_ms + 180_000 + calls["n"] * 1_000

    observed: dict[str, int] = {}
    orig_lfr = rlm.build_live_funding_readiness_live
    orig_tue = rlm.build_tuesday_golive_live
    orig_rec = rlm.build_pre_account_verification_receipt_live

    def _spy_rec(**kwargs: Any) -> dict[str, Any]:
        observed["receipt"] = kwargs["now_ms"]
        return orig_rec(**kwargs)

    def _spy_lfr(**kwargs: Any) -> dict[str, Any]:
        observed["live_funding"] = kwargs["now_ms"]
        return orig_lfr(**kwargs)

    def _spy_tue(**kwargs: Any) -> dict[str, Any] | None:
        observed["tuesday"] = kwargs["now_ms"]
        return orig_tue(**kwargs)

    monkeypatch.setattr(rlm, "_wall_ms", _advancing_wall_ms)
    monkeypatch.setattr(rlm, "build_pre_account_verification_receipt_live", _spy_rec)
    monkeypatch.setattr(rlm, "build_live_funding_readiness_live", _spy_lfr)
    monkeypatch.setattr(rlm, "build_tuesday_golive_live", _spy_tue)

    state_live = tmp_path / "state_live"
    report_live = rlm.run_live_master_refresh(
        state_dir=state_live,
        repo_root=ROOT,
        offline_only=True,
        now_ms=None,
        run_solana_bench=False,
        skip_subprocesses=True,
    )
    assert report_live["now_ms"] == base_ms
    assert observed["receipt"] >= base_ms + 180_000
    assert observed["live_funding"] >= observed["receipt"]
    assert observed["tuesday"] >= observed["live_funding"]

    # Explicit now_ms must remain pinned deterministically across all readiness stages.
    observed.clear()
    pinned_ms = 1_796_025_000_000
    state_pinned = tmp_path / "state_pinned"
    report_pinned = rlm.run_live_master_refresh(
        state_dir=state_pinned,
        repo_root=ROOT,
        offline_only=True,
        now_ms=pinned_ms,
        run_solana_bench=False,
        skip_subprocesses=True,
    )
    assert report_pinned["now_ms"] == pinned_ms
    assert observed["receipt"] == pinned_ms
    assert observed["live_funding"] == pinned_ms
    assert observed["tuesday"] == pinned_ms
