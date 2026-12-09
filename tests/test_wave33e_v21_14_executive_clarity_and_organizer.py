"""Wave 33-E (Pure Lane A) tests: Control Center v21.14.0 (`apex-shell-v21-14`)
Executive Clarity, Interactive 4-Layer System Map, Guided Next-3 Actions,
Page Explainers, Searchable 138-Module Strategy Organizer & Clean Active/Archive Paper Books.

Verifies:
1. Additive Wave 33 Native Overlay AST detector in `apex/universal_strategy_infra_adapter.py`.
2. 16-stage offline refresh in `scripts/refresh_live_master_app.py` emitting
   `state/universal_strategy_registry.json` & `state/paper_book_health_audit.json`
   with zero raw floats, canonical SHA-256 verification, and honest Active vs Archive classification.
3. Viewer-safe allowlisted loaders in `apex/app/data.py` wired into `intel_summary_snapshot()`
   with strict host-path/secret/XSS/address stripping, offline fallback, and fail-closed invalid handling.
4. Node VM rendering of all 5 v21.14.0 components in `apex/app/static/v2/intel_workbench.js`
   (System Map, Next-3 Actions, Page Explainers, 138-Module Strategy Organizer, Paper-Book Health),
   viewer isolation, `hideBalance` (`••••`) masking, offline standby, and XSS escaping.
5. Playwright headless Chromium verification on Desktop (`1440×900`) and Mobile (`390×844`) across
   `#/home/launch`, `#/home/overview`, `#/home/neural`, `#/strategies/stacks`, `#/strategies/arsenal`,
   `#/risk/overview`, `#/trading/overview`, `#/treasury/overview`:
   visible components, live in-place search without losing input focus, status/desk/venue filters,
   collapsed-by-default Historical Archive `<details>`, Layer 1 navigation to `venues` tab,
   viewer isolation, `0px` horizontal overflow, and `0` console/page errors.
6. Version/shell sync (`21.14.0` / `apex-shell-v21-14`), strict CSP `'self'`, `node --check`,
   and `python -m apex.security_audit --root .` (`7/7 PASS, 0 violations`).
"""
from __future__ import annotations

import ast
import hashlib
import http.server
import json
import mimetypes
import os
import re
import shutil
import socketserver
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parent.parent
V2 = ROOT / "apex" / "app" / "static" / "v2"
SW_JS = ROOT / "apex" / "app" / "static" / "sw.js"

from apex import paper_book_health_auditor as PBHA  # noqa: E402
from apex import universal_strategy_infra_adapter as USIA  # noqa: E402
from apex.app import data as D  # noqa: E402
from apex.app import version as V  # noqa: E402
from apex import security_audit as SA  # noqa: E402
from scripts import refresh_live_master_app as RLM  # noqa: E402


# ------------------------------------------------------------------ Helpers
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


def _seed_paper_books(paper_dir: Path) -> None:
    """Seed realistic active, scheduled, archived, and empty paper books."""
    paper_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)

    # 1. Active live ticking continuous book (5 min ago)
    active = paper_dir / "live_edge_paper"
    active.mkdir(parents=True, exist_ok=True)
    t_active = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (active / "status.json").write_text(
        json.dumps(
            {
                "updated_utc": t_active,
                "equity_usd": "10450.25",
                "pnl_usd": "450.25",
                "open_positions": 3,
                "halted": False,
            }
        ),
        encoding="utf-8",
    )
    (active / "equity.csv").write_text(
        f"timestamp,equity\n{t_active},10450.25\n",
        encoding="utf-8",
    )
    os.utime(active / "status.json", (time.time() - 300, time.time() - 300))
    os.utime(active / "equity.csv", (time.time() - 300, time.time() - 300))

    # 2. Paused / scheduled daily/weekly book (18 hours ago)
    sched = paper_dir / "weekend_fade_paper"
    sched.mkdir(parents=True, exist_ok=True)
    t_sched = (now - timedelta(hours=18)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (sched / "status.json").write_text(
        json.dumps(
            {
                "updated_utc": t_sched,
                "equity_usd": "5120.00",
                "pnl_usd": "120.00",
                "open_positions": 0,
                "halted": False,
            }
        ),
        encoding="utf-8",
    )
    ts_sched = time.time() - 18 * 3600
    os.utime(sched / "status.json", (ts_sched, ts_sched))

    # 3. Historical archive completed study (20 days ago)
    arch = paper_dir / "historical_soak_study_2025"
    arch.mkdir(parents=True, exist_ok=True)
    t_arch = (now - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (arch / "status.json").write_text(
        json.dumps(
            {
                "updated_utc": t_arch,
                "equity_usd": "10088.50",
                "pnl_usd": "88.50",
                "open_positions": 0,
                "halted": False,
            }
        ),
        encoding="utf-8",
    )
    ts_arch = time.time() - 20 * 86400
    os.utime(arch / "status.json", (ts_arch, ts_arch))

    # 4. Empty uninitialized staging folder
    (paper_dir / "uninitialized_staging_book").mkdir(parents=True, exist_ok=True)


@pytest.fixture(scope="module")
def w33e_refresh_bundle(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    state_dir = tmp_path_factory.mktemp("w33e_state")
    _seed_paper_books(state_dir / "paper")
    report = RLM.run_live_master_refresh(state_dir=state_dir, offline_only=True)
    return {"state_dir": state_dir, "report": report}


# ------------------------------------------------------------------ 1. Wave 33 Native Overlay Detector
def test_wave33_native_overlay_detector_ast_and_repo_snapshot():
    # Positive synthetic checks: constants (True) and functions
    tree_pos = ast.parse(
        "WAVE33_DESK_FUSED: bool = True\n"
        "WAVE33_FUND_UPGRADED = True\n"
        "def apply_wave33_desk_fusion(x):\n    return x\n"
        "def apply_wave33_fund_overlay(x):\n    return x\n"
    )
    markers_pos = USIA._detect_wave33_overlay_markers(tree_pos)
    assert "WAVE33_DESK_FUSED" in markers_pos
    assert "WAVE33_FUND_UPGRADED" in markers_pos
    assert "apply_wave33_desk_fusion" in markers_pos
    assert "apply_wave33_fund_overlay" in markers_pos

    # Negative control: False constant or nested function must NOT count as native overlay
    tree_neg = ast.parse(
        "WAVE33_INFRA_UPGRADED = False\n"
        "def outer():\n"
        "    def apply_wave33_infra_overlay():\n"
        "        pass\n"
    )
    assert USIA._detect_wave33_overlay_markers(tree_neg) == ()

    # Live repo snapshot check (preserves all Wave 33-B counts & adds Wave 33 overlay fields)
    snap = USIA.build_universal_strategy_registry_snapshot(ROOT)
    assert USIA.verify_registry_snapshot(snap) is True
    # Wave 40-H (#388) added apex/meme_desk/m7_m10_expansion_engine.py, an active module under a scanned desk: 138 -> 139, 65 -> 66.
    # Wave 43-A (#403) added apex/ground_truth/g1_g3_public_recorders.py, an active module under the scanned GROUND_TRUTH desk: 139 -> 140, 66 -> 67.
    # Wave 48-C (#431) added apex/fund/hl_sameday_writer.py, an active causal module under the scanned CARRY desk: 140 -> 141, 67 -> 68.
    # Wave 57: carry_exec/ws_book_cache honestly catalogued as SUPPORT_HELPER (149 total modules, 73 active strategies); Wave 61: carry_exec/live_runner is EXECUTION_PLUMBING (150).
    # Wave 62: pinned to the curated catalog's own counts (161 modules, 73 active); a scanned module without a catalog
    # row fails here with "add a catalog row for apex/..." instead of silently moving the number.
    pins = USIA.catalog_derived_counts(ROOT)
    assert snap["summary"]["total_modules"] == pins["total_modules"]
    assert snap["summary"]["active_strategy_count"] == pins["active_strategy_count"]
    assert snap["summary"]["all_active_fully_covered"] is True
    assert snap["summary"]["wave33_native_overlay_count"] >= 16

    native_rows = [s for s in snap["strategies"] if s["has_wave33_native_overlay"]]
    assert len(native_rows) == snap["summary"]["wave33_native_overlay_count"]
    for row in snap["strategies"]:
        assert isinstance(row["has_wave33_native_overlay"], bool)
        assert isinstance(row["wave33_overlay_markers"], list)
        assert row["has_wave33_native_overlay"] == (len(row["wave33_overlay_markers"]) > 0)
    assert any(
        "WAVE33_INFRA_UPGRADED" in r["wave33_overlay_markers"]
        and "apply_wave33_infra_overlay" in r["wave33_overlay_markers"]
        for r in native_rows
    )


# ------------------------------------------------------------------ 2. 16-Stage Refresh & Paper Health Separation
def test_16_stage_offline_refresh_emits_registry_and_paper_health(w33e_refresh_bundle: dict[str, Any]):
    state_dir: Path = w33e_refresh_bundle["state_dir"]
    report: dict[str, Any] = w33e_refresh_bundle["report"]

    assert report["schema"] == "apex.live_master_refresh_report.v1"
    assert report["paper_shadow_only"] is True
    assert report["live_order_capable"] is False
    assert report["stages_completed"] == 51  # Wave 46-C: 26 core + 13 frontier-engine + 4 public-recorder + 8 Wave 43-46 stages
    assert report["stages_total"] == 51
    assert report["isolated_errors"] == {}

    # Stage 15: universal_strategy_registry.json
    reg_path = state_dir / "universal_strategy_registry.json"
    assert reg_path.is_file()
    reg_doc = json.loads(reg_path.read_text(encoding="utf-8"))
    assert reg_doc["schema"] == "apex.universal_strategy_registry.v1"
    assert reg_doc["paper_shadow_only"] is True
    assert reg_doc["live_order_capable"] is False
    pins = USIA.catalog_derived_counts(ROOT)  # Wave 62: the catalog's own counts
    assert reg_doc["summary"]["total_modules"] == pins["total_modules"]
    assert reg_doc["summary"]["active_strategy_count"] == pins["active_strategy_count"]
    assert reg_doc["summary"]["wave33_native_overlay_count"] >= 16
    _assert_no_raw_floats(reg_doc, "universal_strategy_registry.json")
    assert _verify_canonical_sha256(reg_doc)
    assert report["universal_strategy_registry"]["sha12"] == reg_doc["snapshot_sha256"][:12]

    # Stage 16: paper_book_health_audit.json
    pb_path = state_dir / "paper_book_health_audit.json"
    assert pb_path.is_file()
    pb_doc = json.loads(pb_path.read_text(encoding="utf-8"))
    assert pb_doc["schema"] == "apex.paper_book_health_audit.v1"
    assert pb_doc["paper_shadow_only"] is True
    assert pb_doc["live_order_capable"] is False
    assert pb_doc["active_fleet_health"] == "HEALTHY_LIVE"
    assert pb_doc["bucket_counts"]["ACTIVE_LIVE_TICKING"] == 1
    assert pb_doc["bucket_counts"]["PAUSED_OR_SCHEDULED"] == 1
    assert pb_doc["bucket_counts"]["HISTORICAL_ARCHIVE"] == 1
    assert pb_doc["bucket_counts"]["UNINITIALIZED_OR_CORRUPT"] == 1
    assert pb_doc["summary"]["corrupt_books_count"] == 0
    _assert_no_raw_floats(pb_doc, "paper_book_health_audit.json")
    assert _verify_canonical_sha256(pb_doc)
    assert PBHA.verify_snapshot_integrity(pb_doc) is True
    assert report["paper_book_health_audit"]["active_fleet_health"] == "HEALTHY_LIVE"


# ------------------------------------------------------------------ 3. apex/app/data.py Loaders, Viewer Safety & Fail-Closed
def test_data_py_loaders_viewer_safe_sanitization_and_fail_closed(
    w33e_refresh_bundle: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state_dir: Path = w33e_refresh_bundle["state_dir"]

    # Wired cleanly into intel_summary_snapshot()
    monkeypatch.setattr(D, "STATE", state_dir)
    intel = D.intel_summary_snapshot()
    usr = intel["universal_strategy_registry"]
    pbh = intel["paper_book_health_audit"]

    assert usr["available"] is True
    assert usr["status"] == "OK"
    n_total = USIA.catalog_derived_counts(ROOT)["total_modules"]  # Wave 62: the catalog's own count
    assert usr["summary"]["total_modules"] == n_total
    assert usr["summary"]["wave33_native_overlay_count"] >= 16
    assert len(usr["strategies"]) == n_total
    assert all(bool(s["plain_english_summary"]) for s in usr["strategies"])
    # No host paths leaked in viewer-safe allowlist
    usr_blob = json.dumps(usr)
    assert "C:\\" not in usr_blob and "C:/Users" not in usr_blob and "/home/" not in usr_blob

    assert pbh["available"] is True
    assert pbh["active_fleet_health"] == "HEALTHY_LIVE"
    assert pbh["bucket_counts"]["ACTIVE_LIVE_TICKING"] == 1
    assert pbh["bucket_counts"]["HISTORICAL_ARCHIVE"] == 1
    assert len(pbh["book_cards"]) == 4

    # Missing directory -> clean OFFLINE_NO_SNAPSHOT fallback
    empty_state = tmp_path / "empty_state"
    empty_state.mkdir()
    monkeypatch.setattr(D, "STATE", empty_state)
    miss_usr = D.universal_strategy_registry_snapshot()
    miss_pbh = D.paper_book_health_audit_snapshot()
    assert miss_usr["available"] is False and miss_usr["status"] == "OFFLINE_NO_SNAPSHOT"
    assert miss_pbh["available"] is False and miss_pbh["status"] == "OFFLINE_NO_SNAPSHOT"

    # Fail-closed INVALID on corrupt JSON or live_order_capable=True
    bad_state = tmp_path / "bad_state"
    bad_state.mkdir()
    (bad_state / "universal_strategy_registry.json").write_text("{corrupt", encoding="utf-8")
    (bad_state / "paper_book_health_audit.json").write_text(
        json.dumps(
            {
                "schema": "apex.paper_book_health_audit.v1",
                "paper_shadow_only": True,
                "live_order_capable": True,  # forbidden!
                "active_fleet_health": "HEALTHY_LIVE",
                "book_cards": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(D, "STATE", bad_state)
    assert D.universal_strategy_registry_snapshot()["status"] == "INVALID"
    assert D.paper_book_health_audit_snapshot()["status"] == "INVALID"

    # Host-path, URL, secret, 0x address, Base58, 64-hex, and XSS stripping in prose
    dirty_state = tmp_path / "dirty_state"
    dirty_state.mkdir()
    dirty_text = (
        "Alpha desk at C:\\Users\\Owner\\keys.json and /home/trader/.env "
        "calls https://evil.example/api with 0x1234567890abcdef1234567890abcdef12345678 "
        "and sk_live_SuperSecretToken999 <script>alert(1)</script> "
        "digest " + ("a" * 64) + " solana 9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"
    )
    (dirty_state / "universal_strategy_registry.json").write_text(
        json.dumps(
            {
                "schema": "apex.universal_strategy_registry.v1",
                "paper_shadow_only": True,
                "live_order_capable": False,
                "data_origin": "local_verified",
                "snapshot_sha256": "b" * 64,
                "summary": {
                    "total_modules": 1,
                    "active_strategy_count": 1,
                    "all_active_fully_covered": True,
                    "wave33_native_overlay_count": 1,
                    "rust_kernel_backed_active_count": 1,
                    "lifecycle_counts": {"UPGRADED_NATIVE_HOOK": 1},
                },
                "desks": [{"desk_id": "CARRY", "desk_name": "Desk 2: Carry"}],
                "venues": ["hyperliquid"],
                "strategies": [
                    {
                        "strategy_id": "test_clean_strat",
                        "human_name": "Test Clean Strat <img src=x onerror=alert(1)>",
                        "plain_english_summary": dirty_text,
                        "desk": "CARRY",
                        "desk_name": "Desk 2: Carry",
                        "lifecycle_status": "UPGRADED_NATIVE_HOOK",
                        "is_active_strategy": True,
                        "asset_class": "CRYPTO_PERPS",
                        "primary_venues": ["hyperliquid"],
                        "pod_modes_supported": ["STANDALONE"],
                        "rust_path": "RUST_KERNEL",
                        "rust_kernel_ids": ["hl_alo"],
                        "infra_upgrades_applied": {"atr4x_stop": True},
                        "infra_upgrade_sources": {"atr4x_stop": "NATIVE_HOOK"},
                        "has_wave33_native_overlay": True,
                        "wave33_overlay_markers": ["WAVE33_INFRA_UPGRADED"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(D, "STATE", dirty_state)
    clean_usr = D.universal_strategy_registry_snapshot()
    assert clean_usr["available"] is True
    summary_out = clean_usr["strategies"][0]["plain_english_summary"]
    name_out = clean_usr["strategies"][0]["human_name"]
    for forbidden in (
        "C:\\Users",
        "/home/trader",
        "https://",
        "evil.example",
        "0x1234567890abcdef1234567890abcdef12345678",
        "sk_live_SuperSecretToken999",
        "<script>",
        "alert(1)",
        "a" * 64,
        "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin",
        "<img",
    ):
        assert forbidden not in summary_out, f"Leaked {forbidden!r} in summary: {summary_out}"
        assert forbidden not in name_out, f"Leaked {forbidden!r} in name: {name_out}"
    assert "0x1234\u20265678" in summary_out or "0x1234...5678" in summary_out


# ------------------------------------------------------------------ 4. Node VM Rendering of All 5 Components
def test_node_vm_all_five_v21_14_components_security_and_masking(
    w33e_refresh_bundle: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    node = shutil.which("node")
    assert node, "Node.js is required for UI VM verification"
    pins = USIA.catalog_derived_counts(ROOT)  # Wave 62: the catalog's own counts
    n_total, n_active = pins["total_modules"], pins["active_strategy_count"]

    monkeypatch.setattr(D, "STATE", w33e_refresh_bundle["state_dir"])
    intel = D.intel_summary_snapshot()

    fx = {
        "intel_workbench": {
            "overall_status": "OK",
            "present_count": 23,
            "total_verticals": 23,
            "intel_summary": {
                **intel,
                "venue_measurements_live": {
                    "available": True,
                    "data_origin": "live_public",
                    "recorders_provenance": {
                        "upbit_kimchi": "live_public",
                        "hl_stable_peg": "live_public",
                        "r1_usd_rate_map": "live_public",
                        "i2_weather_markets": "live_public",
                        "g2_ground_truth": "live_public",
                        "hl_public_feeds": "live_public",
                    },
                    "upbit_kimchi": {"available": True, "premium_bp": "112.4"},
                    "hl_stable_peg": {"available": True, "mid": "1.0001", "below_0_97": False},
                },
                "fleet_live_audit": {
                    "available": True,
                    "data_origin": "local_verified",
                    "rust_hot_path": {
                        "active_rust_kernels_count": 13,
                        "total_kernels_count": 13,
                        "rust_version": "0.1.0",
                        "speed_stack_active_count": 3,
                        "solana_amm_active_count": 5,
                        "multichain_amm_active_count": 5,
                    },
                    "mev_launch_lock": {
                        "checked_files": 18,
                        "locked_file_count": 18,
                        "all_files_verified": True,
                        "status": "VERIFIED",
                        "bytecode_sha12": "776128b76448",
                    },
                    "standalone_fleet": {
                        "disarmed_bots_verified": 11,
                        "total_bots_expected": 11,
                        "all_disarmed_ready": True,
                        "bots": [{"bot_id": "mev_bot", "present": True, "armed_default_safe": True}],
                    },
                    "operating_stance_summary": {
                        "oms_switches_enabled": 0,
                        "oms_switches_total": 21,
                        "oms_all_ship_off": True,
                        "hard_lines_all_enforced": True,
                    },
                },
                "secrets_frontier_live": {"available": True, "engines_verified_count": 6, "engines_total": 6, "engines": {}},
            },
        }
    }

    fx_path = tmp_path / "fx.json"
    fx_path.write_text(json.dumps(fx), encoding="utf-8")

    runner = tmp_path / "vm_w33e.js"
    runner.write_text(
        r"""
const fs = require("fs");
const vm = require("vm");
const iwCode = fs.readFileSync(process.argv[2], "utf8");
const fx = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const sb = { window: {}, globalThis: {}, console, Math, Number, String, Array, Object, Date, JSON, RegExp, parseFloat, parseInt, isFinite, isNaN };
sb.window = sb; sb.globalThis = sb;
vm.runInNewContext(iwCode, sb);
const W = sb.window.ApexIntelWorkbench;

const xssFx = JSON.parse(JSON.stringify(fx));
xssFx.intel_workbench.intel_summary.universal_strategy_registry.strategies[0].human_name = '<script>alert("s")</script><img src=x onerror=alert(1)>';
xssFx.intel_workbench.intel_summary.paper_book_health_audit.active_fleet_health_headline = '<svg onload=alert(1)>Headline $12,345.00';

const corruptFx = JSON.parse(JSON.stringify(fx));
corruptFx.intel_workbench.intel_summary.paper_book_health_audit.active_fleet_health = "CORRUPT_BOOK_DETECTED";
corruptFx.intel_workbench.intel_summary.paper_book_health_audit.summary.corrupt_books_count = 2;

const staleFx = JSON.parse(JSON.stringify(fx));
staleFx.intel_workbench.intel_summary.paper_book_health_audit.active_fleet_health = "WARNING_STALE_ACTIVE";

const out = {
  version: W.version,
  sysMapOwner: W.renderSystemMapHtml(fx, { viewer: false, mainnetArmed: false }),
  sysMapViewer: W.renderSystemMapHtml(fx, { viewer: true, mainnetArmed: false }),
  sysMapOffline: W.renderSystemMapHtml({}, { viewer: false, mainnetArmed: false }),
  nextOwnerDisarmed: W.renderNextActionsBarHtml(fx, { viewer: false, mainnetArmed: false }),
  nextOwnerArmed: W.renderNextActionsBarHtml(fx, { viewer: false, mainnetArmed: true }),
  nextOwnerCorrupt: W.renderNextActionsBarHtml(corruptFx, { viewer: false, mainnetArmed: false }),
  nextOwnerStale: W.renderNextActionsBarHtml(staleFx, { viewer: false, mainnetArmed: false }),
  nextViewer: W.renderNextActionsBarHtml(fx, { viewer: true, mainnetArmed: false }),
  nextHidden: W.renderNextActionsBarHtml(fx, { viewer: false, hideBalance: true }),
  explainers: {
    home: W.renderPageExplainerHtml("home", { viewer: false, mainnetArmed: false }),
    trading: W.renderPageExplainerHtml("trading", { viewer: false, mainnetArmed: true }),
    strategies: W.renderPageExplainerHtml("strategies", { viewer: true, mainnetArmed: false }),
    risk: W.renderPageExplainerHtml("risk", { viewer: false, mainnetArmed: false }),
    capital: W.renderPageExplainerHtml("capital", { viewer: false, mainnetArmed: false }),
    neural: W.renderPageExplainerHtml("neural", { viewer: false, mainnetArmed: false }),
  },
  orgFull: W.renderStrategyOrganizerHtml(fx, {}),
  orgClosed: W.renderStrategyOrganizerHtml(fx, { status: "CLOSED" }),
  orgNative: W.renderStrategyOrganizerHtml(fx, { status: "NATIVE" }),
  orgDesk1: W.renderStrategyOrganizerHtml(fx, { desk: "CARRY" }),
  orgVenueSol: W.renderStrategyOrganizerHtml(fx, { venue: "solana_defi_jito" }),
  orgSearch: W.renderStrategyOrganizerHtml(fx, { search: "funding" }),
  orgOffline: W.renderStrategyOrganizerHtml({}, {}),
  orgXss: W.renderStrategyOrganizerHtml(xssFx, {}),
  pbHealth: W.renderPaperBookHealthHtml(fx, { hideBalance: false }),
  pbHealthHidden: W.renderPaperBookHealthHtml(fx, { hideBalance: true }),
  pbHealthOffline: W.renderPaperBookHealthHtml({}, {}),
  pbHealthXss: W.renderPaperBookHealthHtml(xssFx, {}),
};
process.stdout.write(JSON.stringify(out));
""",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [node, str(runner), str(V2 / "intel_workbench.js"), str(fx_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["version"] == "26.10.1"

    # System Map checks
    sm = out["sysMapOwner"]
    assert 'data-v21-14-system-map="1"' in sm
    for idx in ("1", "2", "3", "4"):
        assert f'data-sysmap-layer="{idx}"' in sm
    assert "6/6 Public Recorders LIVE" in sm
    assert f"{n_total}-Module Strategy Estate" in sm
    assert "13/13 Native Rust Kernels" in sm
    assert "#/treasury/golive" in sm
    assert "<svg " not in sm and "data-act=" not in sm

    smv = out["sysMapViewer"]
    assert "#/treasury/golive" not in smv
    assert 'data-sysmap-lt-tab="fleet"' in smv
    assert "<svg " not in smv

    smo = out["sysMapOffline"]
    assert "6/6 Public Recorders LIVE" not in smo
    assert "—/6 Public Recorders" in smo
    assert "NaN" not in smo and "undefined" not in smo

    # Next-3 Actions checks
    na = out["nextOwnerDisarmed"]
    assert 'data-v21-14-next-actions="1"' in na
    assert 'data-next-action="1"' in na and 'data-next-action="3"' in na
    assert "Active Paper Fleet Healthy" in na
    assert "Weekend Fade Step 1 (25%)" in na
    assert "#/treasury/golive" in na
    assert "data-act=" not in na

    assert "LIVE ARMED" in out["nextOwnerArmed"]
    assert "ACTION NEEDED" in out["nextOwnerCorrupt"]
    assert "CHECK FRESHNESS" in out["nextOwnerStale"]
    assert "#/treasury/golive" not in out["nextViewer"]
    assert "VIEW-ONLY" in out["nextViewer"]
    assert "••••" in out["nextHidden"]

    # Page Explainers across all 6 workspaces
    for ws, html in out["explainers"].items():
        assert 'data-v21-14-page-explainer="1"' in html, f"Missing explainer on {ws}"
        assert f'data-explainer-workspace="{ws}"' in html
        assert "data-act=" not in html and "<svg " not in html
    assert "LIVE-CAPABLE · ARMED" in out["explainers"]["trading"]
    assert "VIEW-ONLY" in out["explainers"]["strategies"]

    # Whole-estate Strategy Organizer (Wave 57 #482: carry_exec/ws_book_cache is SUPPORT_HELPER; Wave 62: catalog counts)
    org = out["orgFull"]
    assert 'data-v21-14-strategy-organizer="1"' in org
    assert f"Showing {n_total} of {n_total} modules ({n_active} active strategies)" in org
    assert "W33 Native" in org
    assert "so-upg native" in org and "so-upg wrapper" in org
    assert "data-act=" not in org and "NaN" not in org and "undefined" not in org
    assert 'data-strat-closed-reason="1"' in out["orgClosed"]
    assert "W33 Native" in out["orgNative"]
    assert 'data-strat-desk="CARRY"' in out["orgDesk1"]
    assert "solana" in out["orgVenueSol"].lower()
    assert "funding" in out["orgSearch"].lower()
    assert 'data-strat-id="' in out["orgSearch"]
    assert "Strategy Registry Offline Standby" in out["orgOffline"]
    assert "<script>" not in out["orgXss"] and "<img " not in out["orgXss"]
    assert "&lt;script&gt;alert(&quot;s&quot;)&lt;/script&gt;" in out["orgXss"]

    # Active vs Historical Archive Paper Books Health
    pb = out["pbHealth"]
    assert 'data-v21-14-paper-health="1"' in pb
    assert 'data-pb-health-verdict="HEALTHY_LIVE"' in pb
    assert 'data-pb-bucket="ACTIVE_LIVE_TICKING"' in pb
    assert 'data-pb-bucket="PAUSED_OR_SCHEDULED"' in pb
    assert '<details class="pb-archive-details" data-pb-bucket="HISTORICAL_ARCHIVE">' in pb
    assert '<details class="pb-archive-details" data-pb-bucket="HISTORICAL_ARCHIVE" open' not in pb
    assert "NOT A SYSTEM FAILURE" in pb
    assert "••••" in out["pbHealthHidden"]
    assert "$10,450" not in out["pbHealthHidden"]
    assert "OFFLINE STANDBY" in out["pbHealthOffline"]
    assert "<svg " not in out["pbHealthXss"]
    assert "&lt;svg onload=alert(1)&gt;" in out["pbHealthXss"]


# ------------------------------------------------------------------ 5. Playwright Desktop + Mobile Rendered E2E
def test_playwright_v21_14_desktop_mobile_all_routes_interactive_and_viewer(
    w33e_refresh_bundle: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
):
    pw = pytest.importorskip("playwright.sync_api")
    n_total = USIA.catalog_derived_counts(ROOT)["total_modules"]  # Wave 62: the catalog's own count
    monkeypatch.setattr(D, "STATE", w33e_refresh_bundle["state_dir"])
    intel = D.intel_summary_snapshot()

    overview_fx = {
        "ok": True,
        "health": {"at": "2026-11-30T00:00:00Z", "bad": []},
        "loops": [],
        "flags": [],
        "notices": [],
        "testnet": {"refused": False},
        "intel_workbench": {
            "overall_status": "OK",
            "present_count": 23,
            "total_verticals": 23,
            "intel_summary": {
                **intel,
                "venue_measurements_live": {
                    "available": True,
                    "data_origin": "live_public",
                    "recorders_provenance": {
                        "upbit_kimchi": "live_public",
                        "hl_stable_peg": "live_public",
                        "r1_usd_rate_map": "live_public",
                        "i2_weather_markets": "live_public",
                        "g2_ground_truth": "live_public",
                        "hl_public_feeds": "live_public",
                    },
                    "upbit_kimchi": {"available": True, "premium_bp": "128.0"},
                    "hl_stable_peg": {"available": True, "mid": "1.0001", "below_0_97": False},
                },
                "fleet_live_audit": {
                    "available": True,
                    "data_origin": "local_verified",
                    "rust_hot_path": {
                        "active_rust_kernels_count": 13,
                        "total_kernels_count": 13,
                        "rust_version": "0.1.0",
                        "speed_stack_active_count": 3,
                        "solana_amm_active_count": 5,
                        "multichain_amm_active_count": 5,
                    },
                    "mev_launch_lock": {
                        "checked_files": 18,
                        "locked_file_count": 18,
                        "all_files_verified": True,
                        "status": "VERIFIED",
                        "bytecode_sha12": "776128b76448",
                    },
                    "standalone_fleet": {
                        "disarmed_bots_verified": 11,
                        "total_bots_expected": 11,
                        "all_disarmed_ready": True,
                        "bots": [{"bot_id": "mev_bot", "present": True, "armed_default_safe": True}],
                    },
                    "operating_stance_summary": {
                        "oms_switches_enabled": 0,
                        "oms_switches_total": 21,
                        "oms_all_ship_off": True,
                        "hard_lines_all_enforced": True,
                    },
                },
                "secrets_frontier_live": {"available": True, "engines_verified_count": 6, "engines_total": 6, "engines": {}},
            },
        },
    }

    index_html_tpl = (V2 / "index.html").read_text(encoding="utf-8")
    api_payloads: dict[str, Any] = {
        "/api/overview": overview_fx,
        "/api/desk": {"mainnet_armed": False, "testnet_runner": "stack_core", "open": [], "trades": [], "closed": [], "live": {"ok": True}},
        "/api/mainnet": {"armed": False, "halt": False, "flatten": False, "config": {"cap_usd": 5000, "max_dd": 0.10, "max_day": 0.03}},
        "/api/runners": {"runners": [{"name": "stack_combo", "equity": 10500.0, "start_equity": 10000.0, "curve": []}]},
        "/api/apex2": {"oms_switches": {"on_count": 0, "total_count": 21, "switches": []}, "venues": [], "brand": {}, "stops": {}, "clock": {"measured": False}},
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

    all_routes = (
        "#/home/launch",
        "#/home/overview",
        "#/home/neural",
        "#/strategies/stacks",
        "#/strategies/arsenal",
        "#/risk/overview",
        "#/trading/overview",
        "#/treasury/overview",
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

                    for route_hash in all_routes:
                        page.goto(f"{base_url}/{route_hash}", wait_until="domcontentloaded", timeout=20000)
                        page.wait_for_selector('[data-v21-14-page-explainer="1"]', state="visible", timeout=15000)

                        if route_hash in ("#/home/launch", "#/home/overview", "#/home/neural"):
                            page.wait_for_selector('[data-v21-14-system-map="1"]', state="visible", timeout=15000)
                            page.wait_for_selector('[data-v21-14-next-actions="1"]', state="visible", timeout=15000)
                            page.wait_for_selector('[data-v21-13-home-command="1"]', state="visible", timeout=15000)
                            page.wait_for_selector('[data-v21-13-live-money-matrix="1"]', state="visible", timeout=15000)
                        if route_hash == "#/home/launch":
                            page.wait_for_selector("#fv-home-launch-hub", state="attached", timeout=15000)
                        if route_hash in ("#/strategies/stacks", "#/strategies/arsenal"):
                            page.wait_for_selector('[data-v21-14-strategy-organizer="1"]', state="visible", timeout=15000)

                        dims = page.evaluate(
                            "() => ({ innerWidth: window.innerWidth, docScroll: document.documentElement.scrollWidth, bodyScroll: document.body.scrollWidth })"
                        )
                        assert dims["docScroll"] <= dims["innerWidth"], f"{vp_name} {route_hash} doc overflow: {dims}"
                        assert dims["bodyScroll"] <= dims["innerWidth"], f"{vp_name} {route_hash} body overflow: {dims}"

                    # Interactive test 1: Click System Map Layer 1 on #/home/launch -> opens #/home/neural venues tab
                    page.goto(f"{base_url}/#/home/launch", wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_selector('[data-sysmap-layer="1"]', state="visible", timeout=15000)
                    page.click('[data-sysmap-layer="1"]')
                    page.wait_for_selector('[data-lt-active-tab="venues"] [data-lt-venues="1"]', state="visible", timeout=15000)

                    # Interactive test 2: Switch to Estate tab -> verify Paper-Book Health & collapsed-by-default Archive
                    page.click('[data-lt-tab="estate"]')
                    page.wait_for_selector('[data-v21-14-paper-health="1"]', state="visible", timeout=15000)
                    arch_open_initial = page.evaluate(
                        "() => { const d = document.querySelector('details[data-pb-bucket=\"HISTORICAL_ARCHIVE\"]'); return d ? d.open : null; }"
                    )
                    assert arch_open_initial is False, "Historical Archive <details> must be collapsed by default"
                    page.click('details[data-pb-bucket="HISTORICAL_ARCHIVE"] summary')
                    arch_open_after = page.evaluate(
                        "() => { const d = document.querySelector('details[data-pb-bucket=\"HISTORICAL_ARCHIVE\"]'); return d ? d.open : null; }"
                    )
                    assert arch_open_after is True

                    # Interactive test 3: 138-Module Strategy Organizer live search (keeps focus!), status, desk, venue, reset
                    page.goto(f"{base_url}/#/strategies/stacks", wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_selector('[data-v21-14-strategy-organizer="1"] [data-strat-id]', state="visible", timeout=15000)
                    initial_cards = page.locator('[data-v21-14-strategy-organizer="1"] [data-strat-id]').count()
                    assert initial_cards == n_total, f"Expected {n_total} organizer cards, got {initial_cards}"

                    # Type into live search box and verify input stays focused + count drops
                    search_input = page.locator('[data-strat-search]')
                    search_input.click()
                    search_input.fill("funding")
                    after_search = page.evaluate(
                        "() => ({ count: document.querySelectorAll('[data-v21-14-strategy-organizer=\"1\"] [data-strat-id]').length, focused: Boolean(document.activeElement && document.activeElement.hasAttribute('data-strat-search')) })"
                    )
                    assert 0 < after_search["count"] < n_total, f"Search did not filter cards: {after_search}"
                    assert after_search["focused"] is True, "Search input lost focus during live filtering"

                    # Reset back to every module, then click Closed status filter
                    page.click('[data-strat-reset]')
                    assert page.locator('[data-v21-14-strategy-organizer="1"] [data-strat-id]').count() == n_total
                    page.click('[data-strat-filter-status="CLOSED"]')
                    closed_cards = page.locator('[data-v21-14-strategy-organizer="1"] [data-strat-id]').count()
                    assert 0 < closed_cards < n_total
                    assert page.locator('[data-strat-closed-reason="1"]').count() > 0

                    # Reset, then filter by Desk and Venue
                    page.click('[data-strat-reset]')
                    page.select_option('[data-strat-filter-desk]', "CARRY")
                    desk_cards = page.locator('[data-v21-14-strategy-organizer="1"] [data-strat-id]').count()
                    assert 0 < desk_cards < n_total
                    page.select_option('[data-strat-filter-venue]', "hyperliquid")
                    desk_venue_cards = page.locator('[data-v21-14-strategy-organizer="1"] [data-strat-id]').count()
                    assert 0 < desk_venue_cards <= desk_cards
                    page.click('[data-strat-reset]')
                    assert page.locator('[data-v21-14-strategy-organizer="1"] [data-strat-id]').count() == n_total

                    dims_org = page.evaluate(
                        "() => ({ innerWidth: window.innerWidth, docScroll: document.documentElement.scrollWidth, bodyScroll: document.body.scrollWidth })"
                    )
                    assert dims_org["docScroll"] <= dims_org["innerWidth"], f"{vp_name} organizer overflow: {dims_org}"
                    assert console_errors == [], f"{vp_name} console errors: {console_errors}"
                    assert page_errors == [], f"{vp_name} page errors: {page_errors}"
                    ctx.close()

                # Viewer mode E2E isolation across Home, Strategies, Risk
                role_box["role"] = "viewer"
                vctx = browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block")
                vpage = vctx.new_page()
                v_console: list[str] = []
                v_page_err: list[str] = []
                vpage.on("console", lambda msg: v_console.append(msg.text) if msg.type == "error" else None)
                vpage.on("pageerror", lambda err: v_page_err.append(str(err)))
                for v_route in ("#/home", "#/strategies/stacks", "#/risk/overview"):
                    vpage.goto(f"{base_url}/{v_route}", wait_until="domcontentloaded", timeout=20000)
                    vpage.wait_for_selector('[data-v21-14-page-explainer="1"]', state="visible", timeout=15000)
                    v_check = vpage.evaluate(
                        "() => ({ goliveLinks: document.querySelectorAll('a[href=\"#/treasury/golive\"]').length, actBtns: document.querySelectorAll('[data-act]').length, innerWidth: window.innerWidth, docScroll: document.documentElement.scrollWidth })"
                    )
                    assert v_check["goliveLinks"] == 0, f"Viewer leaked #/treasury/golive on {v_route}"
                    assert v_check["actBtns"] == 0, f"Viewer leaked [data-act] on {v_route}"
                    assert v_check["docScroll"] <= v_check["innerWidth"], f"Viewer overflow on {v_route}"
                assert v_console == [] and v_page_err == []
                vctx.close()
            finally:
                browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()


# ------------------------------------------------------------------ 6. Version, SW Shell, CSP 'self', JS Syntax & Security Audit
def test_v21_14_version_sw_csp_js_syntax_and_security_audit():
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
