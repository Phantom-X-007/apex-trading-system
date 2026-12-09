"""Wave 59 PR-A2 (Pure Lane A, v26.10.1 / apex-shell-v26-10-1) — Control Center Stage 1
Zero-Collateral Live Fleet & Liquidation Command Panel + Drifted UI Regression Tests.

Verifies offline (no network, no private keys, zero live orders):
  1. Version/SW lockstep (`26.10.1` / `apex-shell-v26-10-1`, canonical patch=='0' format),
     `node --check` on all modified JS files, CSP 'self' invariants, security audit 7/7,
     and Pure Lane A path guard.
  2. Node VM verification of `ApexWarRoom.renderStage1FleetCommand(fleet, opts)`:
     - Full 14-sleeve Stage 1 fleet payload (Tokyo + Solana, 3 smart-contract cards,
       posture bar: DISARMED / ARMED, GLOBAL_HALT, 18/18 SEALED LOCK, DRIFT BLOCKED,
       M2 ACTIVE, signer readiness, signer lock, pending journals, gas-floor breach states,
       and host/attention filters).
     - Graceful fallback for null/undefined/empty payloads without throwing.
     - Strict HTMLParser XSS escaping across every dynamic string field.
     - APEX TERMINAL edition IP firewall.
  3. Regression check for `intel_workbench.js` IC Markets MT5 `LIVE_AUTHORIZED_DISARMED`
     handling (stays inside GUARDS filter and displays honest live-authorized disarmed copy).
  4. Rendered headless Chromium Playwright verification across Desktop (`1440x900`) and
     Mobile (`390x844`, `360x800`) behind strict production CSP `'self'`:
     0px horizontal overflow, >=44px mobile filter tap targets, interactive filter switching,
     zero console/page/CSP errors, and graceful empty-telemetry fallback.
"""
from __future__ import annotations

import http.server
import json
import mimetypes
import re
import shutil
import socketserver
import subprocess
import threading
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

from apex import security_audit as SA
from apex.app import version as V
from scripts import check_lane_guard as LG

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "apex" / "app" / "static"
V2 = STATIC / "v2"
SW_JS = STATIC / "sw.js"
WAR_ROOM_JS = V2 / "war_room_viz.js"
APP_JS = V2 / "app.js"
APP_CSS = V2 / "app.css"
IW_JS = V2 / "intel_workbench.js"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
    "object-src 'none'; form-action 'self'"
)


class _StrictHtmlInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        self.tags.append(t)
        for k, v in attrs:
            self.attrs.append((t, k.lower(), v))


def _make_14_sleeve_stage1_fleet(
    *,
    global_halt: bool = False,
    any_armed: bool = False,
    lock_ok: bool = True,
) -> dict[str, Any]:
    """Build a realistic 14-sleeve Stage 1 zero-collateral MEV & liquidation fleet payload."""
    sleeves = [
        {
            "id": "mev_bot",
            "label": "HyperEVM MEV Keeper (Sealed v2.5)",
            "host_profile": "TOKYO",
            "execution_rail": "HyperEVM · ApexAtomicFlashExecutor v2.5",
            "live_signer_ready": True,
            "armed": any_armed,
            "halt_state": "CLEAR",
            "gas_balance": "1.2500",
            "gas_floor": "0.5000",
            "gas_asset": "HYPE",
            "signer_lock_active": True,
            "pending_journal_count": 0,
            "safety_tags": ["18/18-sealed", "global-halt-bound", "fail-closed-gas"],
        },
        {
            "id": "mev_bot_v3",
            "label": "HyperEVM V3 Multi-Path Arb & Liq",
            "host_profile": "TOKYO",
            "execution_rail": "HyperEVM · ApexAtomicFlashExecutorV3",
            "live_signer_ready": True,
            "armed": False,
            "halt_state": "CLEAR",
            "gas_balance": "0.9000",
            "gas_floor": "0.5000",
            "gas_asset": "HYPE",
            "signer_lock_active": True,
            "pending_journal_count": 0,
            "safety_tags": ["v25-mutex", "os-signer-lock", "cross-stage-priority"],
        },
        {
            "id": "mev_bot_v3_felix",
            "label": "Felix CDP V3 Liquidation Keeper",
            "host_profile": "TOKYO",
            "execution_rail": "HyperEVM · Felix CDP + HyperCore Check",
            "live_signer_ready": True,
            "armed": False,
            "halt_state": "CLEAR",
            "gas_balance": "0.6200",
            "gas_floor": "0.5000",
            "gas_asset": "HYPE",
            "signer_lock_active": True,
            "pending_journal_count": 1,
            "safety_tags": ["felix-500bp-band", "500gwei-cap", "25usd-revert-cap"],
        },
        {
            "id": "atom_oev_solver",
            "label": "RedStone Atom OEV Auction Solver",
            "host_profile": "TOKYO",
            "execution_rail": "HyperEVM · ApexRedStoneAtomAdapter",
            "live_signer_ready": True,
            "armed": False,
            "halt_state": "CLEAR",
            "gas_balance": "1.1000",
            "gas_floor": "0.5000",
            "gas_asset": "HYPE",
            "signer_lock_active": False,
            "pending_journal_count": 0,
            "safety_tags": ["eip-191-signed", "oev-78-86pct", "single-use-bidid"],
        },
        {
            "id": "sui_mev_bot",
            "label": "Sui Zero-Contract PTB Keeper",
            "host_profile": "TOKYO",
            "execution_rail": "Sui Mainnet · Ed25519 BCS + Shio",
            "live_signer_ready": True,
            "armed": False,
            "halt_state": "CLEAR",
            "gas_balance": "4.80",
            "gas_floor": "2.00",
            "gas_asset": "SUI",
            "signer_lock_active": True,
            "pending_journal_count": 0,
            "safety_tags": ["shio-soft-bundle", "gas-coin-pool", "zero-contract"],
        },
        {
            "id": "keepers_evm",
            "label": "EVM Protocol Keepers (PegKeeper / Sky / Avantis)",
            "host_profile": "TOKYO",
            "execution_rail": "Ethereum / Base · Private Builder + V3",
            "live_signer_ready": True,
            "armed": False,
            "halt_state": "CLEAR",
            "gas_balance": "0.1400",
            "gas_floor": "0.0500",
            "gas_asset": "ETH",
            "signer_lock_active": False,
            "pending_journal_count": 0,
            "safety_tags": ["private-builder", "zero-approval-reset"],
        },
        {
            "id": "evm_hidden_edges_bot",
            "label": "EVM Hidden Edges (Firepit / PreLiq / Euler EVC)",
            "host_profile": "TOKYO",
            "execution_rail": "Ethereum / Base · V3 Path 3 PreLiq",
            "live_signer_ready": True,
            "armed": False,
            "halt_state": "BOT_HALTED",
            "gas_balance": "0.0200",
            "gas_floor": "0.0500",
            "gas_asset": "ETH",
            "gas_status": "GAS_FLOOR_BREACHED",
            "signer_lock_active": False,
            "pending_journal_count": 2,
            "safety_tags": ["evc-onbehalfof", "gas-floor-auto-halt"],
        },
        {
            "id": "univ4_fluid_bot",
            "label": "Uniswap v4 / Fluid / OEV Flash Bot",
            "host_profile": "TOKYO",
            "execution_rail": "Ethereum / Base · V3 Path 1 UniV4 Unlock",
            "live_signer_ready": True,
            "armed": False,
            "halt_state": "CLEAR",
            "gas_balance": "0.1200",
            "gas_floor": "0.0500",
            "gas_asset": "ETH",
            "signer_lock_active": False,
            "pending_journal_count": 0,
            "safety_tags": ["univ4-unlock", "allowlist-only"],
        },
        {
            "id": "oracle_rebase_bot",
            "label": "Oracle-Lag, Rebase & Pendle Bot",
            "host_profile": "TOKYO",
            "execution_rail": "Ethereum · V3 Path 2 Flash Steps",
            "live_signer_ready": True,
            "armed": False,
            "halt_state": "CLEAR",
            "gas_balance": "0.1100",
            "gas_floor": "0.0500",
            "gas_asset": "ETH",
            "signer_lock_active": False,
            "pending_journal_count": 0,
            "safety_tags": ["net-of-gas-floor", "zero-principal"],
        },
        {
            "id": "stablecoin_depeg_bot",
            "label": "Stablecoin Depeg, StableSwap-NG & PSM",
            "host_profile": "TOKYO",
            "execution_rail": "Ethereum · V3 Path 4 Atomic Batch",
            "live_signer_ready": True,
            "armed": False,
            "halt_state": "CLEAR",
            "gas_balance": "0.0950",
            "gas_floor": "0.0500",
            "gas_asset": "ETH",
            "signer_lock_active": False,
            "pending_journal_count": 0,
            "safety_tags": ["atomic-revert", "psm-batch"],
        },
        {
            "id": "pga_gas_optimizer",
            "label": "PGA Gas-Auction Calibrator",
            "host_profile": "TOKYO",
            "execution_rail": "HyperEVM · Advisory Fee Oracle",
            "live_signer_ready": False,
            "armed": False,
            "halt_state": "CLEAR",
            "gas_balance": None,
            "gas_floor": "0.5000",
            "gas_asset": "HYPE",
            "signer_lock_active": False,
            "pending_journal_count": 0,
            "safety_tags": ["non-signing", "fee-advisory-only"],
        },
        {
            "id": "hypercore_evm_arb",
            "label": "HyperEVM <-> HyperCore Precompile Arb Radar",
            "host_profile": "TOKYO",
            "execution_rail": "HyperEVM · Read-Only Precompile Scanner",
            "live_signer_ready": False,
            "armed": False,
            "halt_state": "CLEAR",
            "gas_balance": None,
            "gas_floor": "0.5000",
            "gas_asset": "HYPE",
            "signer_lock_active": False,
            "pending_journal_count": 0,
            "safety_tags": ["non-signing", "precompile-0x800"],
        },
        {
            "id": "sol_jito_bot",
            "label": "Solana Jito Flash-Liq & LST Scanner",
            "host_profile": "SOLANA",
            "execution_rail": "Solana · Ed25519 + Kamino/MarginFi + Jito",
            "live_signer_ready": True,
            "armed": False,
            "halt_state": "CLEAR",
            "gas_balance": "1.65",
            "gas_floor": "0.50",
            "gas_asset": "SOL",
            "signer_lock_active": True,
            "pending_journal_count": 0,
            "safety_tags": ["drift-hard-blocked", "jito-bundle", "kamino-0bp-refused"],
        },
        {
            "id": "meme_jito_bot",
            "label": "Solana Meme-Launch Jito Speed Bot",
            "host_profile": "SOLANA",
            "execution_rail": "Solana · Jito Bundle + 12-Check Meme Shield",
            "live_signer_ready": True,
            "armed": False,
            "halt_state": "CLEAR",
            "gas_balance": "0.95",
            "gas_floor": "0.50",
            "gas_asset": "SOL",
            "signer_lock_active": False,
            "pending_journal_count": 0,
            "safety_tags": ["meme-shield-12", "rust-napi-ev"],
        },
    ]
    return {
        "schema": "apex.stage1_live_fleet.v1",
        "available": True,
        "data_origin": "local_verified",
        "armed": any_armed,
        "global_halt": global_halt,
        "global_halt_reason": "Emergency operator stop file detected" if global_halt else "",
        "sealed_lock": {
            "checked_files": 18 if lock_ok else 17,
            "locked_file_count": 18,
            "verified": lock_ok,
            "status": "VERIFIED" if lock_ok else "TAMPERED",
        },
        "drift_blocked": True,
        "m2_active": True,
        "generated_at_utc": "2026-12-03T12:30:00Z",
        "sleeves": sleeves,
    }


def _run_node(script: str, payload: Any = None) -> Any:
    res = subprocess.run(
        [NODE, "-e", script, str(WAR_ROOM_JS), str(IW_JS)],
        input=json.dumps(payload) if payload is not None else "",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert res.returncode == 0, f"Node VM failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
    return json.loads(res.stdout)


# ------------------------------------------------------------------ 1. Lockstep Version, JS Syntax, CSP & Security Audit
def test_wave59_version_shell_js_syntax_security_and_lane_a():
    assert V.VERSION == "26.10.1"
    assert V.SHELL == "apex-shell-v26-10-1"
    sw = SW_JS.read_text(encoding="utf-8")
    assert 'const SHELL = "apex-shell-v26-10-1";' in sw

    assert NODE is not None, "Node.js is required for JS syntax verification"
    for js_file in (
        SW_JS,
        WAR_ROOM_JS,
        APP_JS,
        IW_JS,
        V2 / "frontier_viz.js",
        V2 / "atelier_gallery.js",
        V2 / "edition_studio.js",
        V2 / "alert_triage.js",
    ):
        r = subprocess.run([NODE, "--check", str(js_file)], capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, f"node --check failed on {js_file.name}: {r.stderr}"

    # Strict CSP 'self' checks on modified war_room_viz.js and app.css
    for path in (WAR_ROOM_JS, APP_CSS):
        txt = path.read_text(encoding="utf-8")
        assert "http://" not in txt.lower() and "https://" not in txt.lower()
        assert "eval(" not in txt and "new Function" not in txt
        assert not re.search(r"\bon[a-z]+\s*=", txt, re.IGNORECASE), f"Inline handler found in {path.name}"

    # War Room mounts Stage 1 Fleet Command cleanly and registers STAGE1 mnemonic
    app_txt = APP_JS.read_text(encoding="utf-8")
    assert "renderStage1FleetCommand" in app_txt
    assert "wr.stage1_live_fleet" in app_txt
    assert 'mnemonic: "STAGE1"' in app_txt
    assert 'closest("[data-stage1-filter]")' in app_txt

    audit = SA.run_audit(ROOT)
    assert audit["ok"] is True and audit["critical_violations"] == [] and len(audit["checks"]) == 7, audit
    assert all(c["passed"] and c["violations"] == 0 for c in audit["checks"].values()), audit

    lg = LG.evaluate_paths([
        "apex/app/static/v2/war_room_viz.js",
        "apex/app/static/v2/app.js",
        "apex/app/static/v2/app.css",
        "apex/app/static/v2/intel_workbench.js",
        "apex/app/static/sw.js",
        "apex/app/version.py",
        "tests/test_wave59_ui_stage1_fleet_panel.py",
    ])
    assert lg["ok"] is True and lg["verdict"] == "PASS_LANE_A" and lg["lane_b_files"] == [], lg


# ------------------------------------------------------------------ 2. Node VM: Full 14-Sleeve Stage 1 Fleet & States
@needs_node
def test_render_stage1_fleet_command_full_14_sleeves_states_and_filters_node_vm():
    fleet_default = _make_14_sleeve_stage1_fleet(global_halt=False, any_armed=False, lock_ok=True)
    fleet_halt = _make_14_sleeve_stage1_fleet(global_halt=True, any_armed=False, lock_ok=True)
    fleet_armed = _make_14_sleeve_stage1_fleet(global_halt=False, any_armed=True, lock_ok=False)

    script = r"""
const fs = require("fs");
const vm = require("vm");
const data = JSON.parse(fs.readFileSync(0, "utf8"));
const ctx = { window: {}, globalThis: {}, console, Math, Number, String, Array, Object, Date, JSON, RegExp, WeakMap, isFinite, isNaN };
ctx.window = ctx; ctx.globalThis = ctx;
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), ctx);
const WR = ctx.window.ApexWarRoom;

const out = {
  exported: typeof WR.renderStage1FleetCommand === "function",
  full: WR.renderStage1FleetCommand(data.defaultFleet, { theme: "obsidian-acid", filter: "ALL" }),
  tokyo: WR.renderStage1FleetCommand(data.defaultFleet, { filter: "TOKYO" }),
  solana: WR.renderStage1FleetCommand(data.defaultFleet, { filter: "SOLANA" }),
  attention: WR.renderStage1FleetCommand(data.defaultFleet, { filter: "ATTENTION" }),
  globalHalt: WR.renderStage1FleetCommand(data.haltFleet, {}),
  armedAndLockBreach: WR.renderStage1FleetCommand(data.armedFleet, {}),
  terminalFirewalled: WR.renderStage1FleetCommand(data.defaultFleet, { edition: "terminal" }),
};
process.stdout.write(JSON.stringify(out));
"""
    out = _run_node(
        script,
        {"defaultFleet": fleet_default, "haltFleet": fleet_halt, "armedFleet": fleet_armed},
    )
    assert out["exported"] is True

    full = out["full"]
    assert 'data-war-room="stage1-live-fleet"' in full
    assert "Stage 1 · Zero-Collateral MEV &amp; Liquidation Fleet" in full
    # Posture bar pills
    assert "DISARMED" in full
    assert "GLOBAL_HALT CLEAR" in full
    assert "18/18 SEALED LOCK" in full
    assert "DRIFT BLOCKED" in full
    assert "M2 ACTIVE" in full
    assert "1 GAS BREACH" in full
    # All 3 Smart-Contract Cards
    assert "ApexAtomicFlashExecutor" in full and "v2.5 Sealed 18/18" in full
    assert "ApexAtomicFlashExecutorV3" in full and "UniV4 / Morpho / Balancer / Aave / Euler / PreLiq / Batch" in full
    assert "ApexRedStoneAtomAdapter" in full and "EIP-191 OEV 78–86%" in full
    # Full 14-sleeve roster rendered
    assert full.count('data-stage1-sleeve="') == 14
    for sid in (
        "mev_bot", "mev_bot_v3", "mev_bot_v3_felix", "atom_oev_solver", "sui_mev_bot",
        "keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot",
        "stablecoin_depeg_bot", "pga_gas_optimizer", "hypercore_evm_arb", "sol_jito_bot", "meme_jito_bot",
    ):
        assert f'data-stage1-sleeve="{sid}"' in full
    assert "TOKYO" in full and "SOLANA" in full
    assert "SIGNER READY" in full and "SHADOW / READ-ONLY" in full
    assert "LOCK ACTIVE" in full and "LOCK IDLE" in full
    assert "2 pending journals" in full and "1 pending journal" in full
    assert "HALTED · BOT_HALTED" in full
    assert "GAS BREACH" in full
    assert "18/18-sealed" in full and "drift-hard-blocked" in full
    assert "NaN" not in full and "undefined" not in full

    # Filter slices: 12 Tokyo + 2 Solana = 14
    assert out["tokyo"].count('data-stage1-sleeve="') == 12
    assert out["solana"].count('data-stage1-sleeve="') == 2
    assert 'data-stage1-sleeve="sol_jito_bot"' in out["solana"]
    assert 'data-stage1-sleeve="meme_jito_bot"' in out["solana"]
    # Attention catches halted/breached/low-gas/pending-journal sleeves (evm_hidden_edges_bot + mev_bot_v3_felix)
    assert out["attention"].count('data-stage1-sleeve="') == 2
    assert 'data-stage1-sleeve="evm_hidden_edges_bot"' in out["attention"]
    assert 'data-stage1-sleeve="mev_bot_v3_felix"' in out["attention"]

    # GLOBAL_HALT active state
    gh = out["globalHalt"]
    assert 'data-stage1-global-halt="true"' in gh
    assert "GLOBAL_HALT ACTIVE" in gh
    assert 'data-stage1-global-halt-banner="1"' in gh
    assert "Emergency operator stop file detected" in gh

    # ARMED + LOCK BREACH fail-closed state
    ab = out["armedAndLockBreach"]
    assert 'data-stage1-armed="true"' in ab
    assert "ARMED · 1/14" in ab
    assert "17/18 LOCK BREACH" in ab

    # TERMINAL edition firewall
    tf = out["terminalFirewalled"]
    assert 'data-stage1-firewalled="true"' in tf
    assert "mev_bot" not in tf and "ApexAtomicFlashExecutor" not in tf


# ------------------------------------------------------------------ 3. Node VM: Null / Empty Graceful Fallback
@needs_node
def test_render_stage1_fleet_command_null_empty_graceful_fallback_node_vm():
    script = r"""
const fs = require("fs");
const vm = require("vm");
const ctx = { window: {}, globalThis: {}, console, Math, Number, String, Array, Object, Date, JSON, RegExp, WeakMap, isFinite, isNaN };
ctx.window = ctx; ctx.globalThis = ctx;
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), ctx);
const WR = ctx.window.ApexWarRoom;
process.stdout.write(JSON.stringify({
  fromNull: WR.renderStage1FleetCommand(null),
  fromUndef: WR.renderStage1FleetCommand(undefined),
  fromEmptyObj: WR.renderStage1FleetCommand({}),
  fromEmptyList: WR.renderStage1FleetCommand({ sleeves: [] }),
}));
"""
    out = _run_node(script)
    for key, html in out.items():
        assert 'data-war-room="stage1-live-fleet"' in html, key
        assert 'data-stage1-empty="1"' in html, key
        assert "Stage 1 · Zero-Collateral MEV &amp; Liquidation Fleet" in html, key
        assert "Awaiting Stage 1 fleet telemetry snapshot" in html, key
        assert "DISARMED" in html and "18/18 SEALED LOCK" in html and "DRIFT BLOCKED" in html and "M2 ACTIVE" in html, key
        assert "ApexAtomicFlashExecutor" in html and "ApexAtomicFlashExecutorV3" in html and "ApexRedStoneAtomAdapter" in html, key
        assert "NaN" not in html and "undefined" not in html, key


# ------------------------------------------------------------------ 4. Node VM: Strict XSS Escaping Across Every Field
@needs_node
def test_render_stage1_fleet_command_xss_escaping_every_field_node_vm():
    xss_payload = {
        "available": True,
        "global_halt": True,
        "global_halt_reason": '<script>alert("gh")</script>" onclick="alert(1)',
        "generated_at_utc": '<img src=x onerror=alert("ts")>',
        "contracts": [
            {
                "id": "v25_sealed",
                "name": 'ApexAtomicFlashExecutor<script>alert("c1")</script>',
                "badge": '" onmouseover="alert(2)',
                "scope": "<svg onload=alert(3)>scope",
                "summary": "</section><script>alert(4)</script>",
                "tags": ['<img src=x onerror=alert(5)>'],
            }
        ],
        "sleeves": [
            {
                "id": 'evil_<script>alert("id")</script>',
                "label": '<img src=x onerror=alert("lbl")>Evil Sleeve',
                "host_profile": '" onclick="alert(6)"',
                "execution_rail": 'javascript:alert(7)<script>x()</script>',
                "live_signer_ready": True,
                "armed": True,
                "halt_state": 'HALT_<svg onload=alert(8)>',
                "gas_balance": "0.01",
                "gas_floor": "0.50",
                "gas_asset": '<script>ETH</script>',
                "gas_status": 'BREACH" onclick="alert(9)',
                "signer_lock_active": True,
                "pending_journal_count": 3,
                "safety_tags": ['<script>alert("tag")</script>', '" onclick="alert(10)'],
            }
        ],
    }
    script = r"""
const fs = require("fs");
const vm = require("vm");
const data = JSON.parse(fs.readFileSync(0, "utf8"));
const ctx = { window: {}, globalThis: {}, console, Math, Number, String, Array, Object, Date, JSON, RegExp, WeakMap, isFinite, isNaN };
ctx.window = ctx; ctx.globalThis = ctx;
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), ctx);
process.stdout.write(JSON.stringify({ html: ctx.window.ApexWarRoom.renderStage1FleetCommand(data, {}) }));
"""
    html = _run_node(script, xss_payload)["html"]
    parser = _StrictHtmlInspector()
    parser.feed(html)
    assert "script" not in parser.tags
    assert "img" not in parser.tags
    assert "iframe" not in parser.tags
    for tag, attr_name, attr_val in parser.attrs:
        assert not attr_name.startswith("on"), f"Unescaped inline handler {attr_name} on <{tag}>"
        if attr_name in ("href", "src") and attr_val:
            assert not attr_val.strip().lower().startswith("javascript:"), f"JS URI on <{tag}>"
    assert "<script>" not in html.lower()
    assert "&lt;script&gt;alert(&quot;gh&quot;)&lt;/script&gt;" in html
    assert "&quot; onclick=&quot;alert(10)" in html


# ------------------------------------------------------------------ 5. Regression: MT5 LIVE_AUTHORIZED_DISARMED UI Fix
@needs_node
def test_intel_workbench_mt5_live_authorized_disarmed_ui_fix_node_vm():
    payload = {
        "intel_summary": {
            "multi_venue_golive_connector": {
                "available": True,
                "summary": {
                    "active_venues_count": 1,
                    "venues_100pct_engineering_ready": 1,
                    "avg_engineering_readiness_pct": 100.0,
                    "venues_account_connected": 0,
                    "guards_verified": 2,
                    "guards_total": 2,
                    "live_authorized_disarmed_venues_count": 1,
                },
                "venues": [
                    {
                        "venue_id": "hyperliquid",
                        "display_name": "Hyperliquid",
                        "tier": 1,
                        "status": "ACTIVE",
                        "engineering_readiness_pct": 100.0,
                        "engineering_checks_passed": 6,
                        "engineering_checks_total": 6,
                        "public_api_probe": "PASS",
                        "account_connected": False,
                    },
                    {
                        "venue_id": "drift",
                        "display_name": "Drift Protocol",
                        "tier": None,
                        "status": "HARD_BLOCKED",
                        "guard_verified": True,
                        "public_api_probe": "REFUSED_HARD_BLOCKED",
                    },
                    {
                        "venue_id": "icmarkets_mt5",
                        "display_name": "IC Markets (MT5, Live Real · Disarmed)",
                        "tier": None,
                        "status": "LIVE_AUTHORIZED_DISARMED",
                        "guard_verified": True,
                        "public_api_probe": "LOCAL_MT5_BRIDGE_DISARMED",
                        "required_env_vars": ["APEX_MT5_LIVE_ARMED", "APEX_MT5_BRIDGE_ARMED"],
                    },
                ],
            }
        }
    }
    script = r"""
const fs = require("fs");
const vm = require("vm");
const data = JSON.parse(fs.readFileSync(0, "utf8"));
const ctx = { window: {}, globalThis: {}, console, Math, Number, String, Array, Object, Date, JSON, RegExp, isFinite, isNaN };
ctx.window = ctx; ctx.globalThis = ctx;
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), ctx);
const IW = ctx.window.ApexIntelWorkbench;
process.stdout.write(JSON.stringify({
  allHtml: IW.renderMultiVenueConnectorHtml(data, { mvTier: "ALL" }),
  guards: IW.renderMultiVenueConnectorResultsHtml(data, { mvTier: "GUARDS" }),
}));
"""
    out = _run_node(script, payload)
    assert out["guards"]["shownCount"] == 2
    assert 'data-mv-venue="drift"' in out["guards"]["html"]
    assert 'data-mv-venue="icmarkets_mt5"' in out["guards"]["html"]
    assert "MT5 LIVE AUTH · DISARMED" in out["allHtml"]
    assert "LIVE AUTHORIZED" in out["allHtml"]
    assert "DISARMED (MT5 BRIDGE)" in out["allHtml"]
    assert "Eng 0%" not in out["guards"]["html"]


# ------------------------------------------------------------------ 6. Playwright Desktop (1440) + Mobile (390 & 360) Verification
def test_playwright_war_room_stage1_fleet_desktop_and_mobile_zero_overflow():
    pw = pytest.importorskip("playwright.sync_api")
    index_tpl = (V2 / "index.html").read_text(encoding="utf-8")
    stage1_box: dict[str, Any] = {"fleet": _make_14_sleeve_stage1_fleet()}

    def _war_room_payload() -> dict[str, Any]:
        return {
            "schema_version": 1,
            "read_only": True,
            "advisory_only": True,
            "owner_signoff_required": True,
            "pnl_waterfall": {
                "start_equity": 100000.0,
                "end_equity": 100000.0,
                "source": "sample_institutional_model",
                "period_label": "Offline Fixture",
            },
            "liquidation_clusters": {
                "symbol": "BTC-PERP",
                "venue": "Hyperliquid",
                "mark_price": 95000.0,
                "imbalance_ratio": 0.0,
                "nearest_magnet_bp": 45.0,
                "long_clusters": [{"price": 94200.0, "notional_usd": 1200000.0, "leverage_tier": "25x"}],
                "short_clusters": [{"price": 95800.0, "notional_usd": 1350000.0, "leverage_tier": "25x"}],
            },
            "ai_council": {
                "protocol": "Blind Round 1 -> Round 2 Critique",
                "consensus_score_pct": 100.0,
                "outcome": "UNANIMOUS_PASS",
                "veto_count": 0,
                "providers": [],
            },
            "go_live": {
                "verdict": "READY_FOR_OWNER_SIGNOFF",
                "readiness_score_pct": 95.0,
                "gates": [
                    {"id": "security_posture", "category": "Security", "title": "7/7 Security Audit", "status": "PASS", "plain_english": "All 7 checks passed."},
                    {"id": "owner_signoff_gate", "category": "Governance", "title": "Owner Sign-Off Lock", "status": "WARN", "plain_english": "Awaiting human owner sign-off."},
                ],
            },
            "stage1_live_fleet": stage1_box["fleet"],
        }

    api_static: dict[str, Any] = {
        "/api/overview": {"ok": True, "health": {"bad": []}, "loops": [], "flags": [], "notices": []},
        "/api/mainnet": {"armed": False, "halt": False, "flatten": False, "config": {"cap_usd": 5000, "max_dd": 0.10, "max_day": 0.03}},
        "/api/apex2": {"oms_switches": {"on_count": 19, "total_count": 21, "switches": []}, "venues": [], "brand": {}, "stops": {}, "clock": {"measured": False}},
        "/api/ddq": {"overall_status": "VERIFIED", "section_counts": {"verified": 6, "total": 6}, "sections": {}},
        "/api/kill_status": {"mainnet": {}, "testnet": {}, "emergency_runbook": []},
        "/api/desk": {"mainnet_armed": False, "live": {"ok": False}, "open": [], "closed": []},
        "/api/runners": {"runners": []},
        "/api/ping": {"ok": True, "version": V.VERSION},
    }

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path in ("/", "/v2", "/v2/"):
                html = (
                    index_tpl.replace("{{TOKEN}}", "w59-token")
                    .replace("{{VERSION}}", V.VERSION)
                    .replace("{{ROLE}}", "owner")
                    .replace("{{WHO}}", "owner")
                )
                return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            if path == "/api/stream":
                return self._send(200, b": ok\n\n", "text/event-stream")
            if path == "/api/war-room":
                return self._send(200, json.dumps(_war_room_payload()).encode("utf-8"), "application/json; charset=utf-8")
            if path.startswith("/api/"):
                return self._send(200, json.dumps(api_static.get(path, {})).encode("utf-8"), "application/json; charset=utf-8")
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

    class _Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    httpd = _Server(("127.0.0.1", 0), _Handler)
    base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    csp_recorder = "window.__csp = []; document.addEventListener('securitypolicyviolation', (e) => window.__csp.push(e.violatedDirective));"
    viewports = (
        ("desktop_1440", {"width": 1440, "height": 900}),
        ("mobile_390", {"width": 390, "height": 844}),
        ("mobile_360", {"width": 360, "height": 800}),
    )

    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for label, vp in viewports:
                    stage1_box["fleet"] = _make_14_sleeve_stage1_fleet()
                    ctx = browser.new_context(viewport=vp, service_workers="block")
                    ctx.add_init_script(csp_recorder)
                    page = ctx.new_page()
                    errors: list[str] = []
                    page.on("console", lambda m: errors.append(f"console: {m.text}") if m.type == "error" else None)
                    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))

                    page.goto(f"{base_url}/#/risk/warroom", wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_selector('[data-war-room="stage1-live-fleet"]', state="visible", timeout=15000)
                    assert page.locator('[data-war-room="stage1-live-fleet"] [data-stage1-contract]').count() == 3
                    assert page.locator('[data-war-room="stage1-live-fleet"] [data-stage1-sleeve]').count() == 14

                    # Interactive host / attention filters
                    page.click('[data-stage1-filter="SOLANA"]')
                    assert page.locator('[data-war-room="stage1-live-fleet"] [data-stage1-sleeve]').count() == 2
                    page.click('[data-stage1-filter="TOKYO"]')
                    assert page.locator('[data-war-room="stage1-live-fleet"] [data-stage1-sleeve]').count() == 12
                    page.click('[data-stage1-filter="ATTENTION"]')
                    assert page.locator('[data-war-room="stage1-live-fleet"] [data-stage1-sleeve]').count() == 2
                    page.click('[data-stage1-filter="ALL"]')
                    assert page.locator('[data-war-room="stage1-live-fleet"] [data-stage1-sleeve]').count() == 14

                    # Switch to Tab 3 (Go-Live Mission Control) and verify Stage 1 sits right alongside it
                    page.click('[data-wr-tab="gates"]')
                    page.wait_for_selector('[data-war-room="go-live-mission-control"]', state="visible", timeout=10000)
                    assert page.locator('[data-war-room="stage1-live-fleet"]').is_visible()

                    dims = page.evaluate(
                        "() => ({ w: window.innerWidth, d: document.documentElement.scrollWidth, b: document.body.scrollWidth })"
                    )
                    assert dims["d"] <= dims["w"] and dims["b"] <= dims["w"], f"{label} overflow: {dims}"

                    if label.startswith("mobile"):
                        heights = page.evaluate(
                            "() => Array.from(document.querySelectorAll('[data-stage1-filter]')).map((e) => e.getBoundingClientRect().height)"
                        )
                        assert heights and min(heights) >= 44, f"{label} filter tap targets < 44px: {heights}"

                    assert page.evaluate("() => window.__csp") == [], f"{label} CSP violations"
                    assert errors == [], f"{label} errors: {errors}"
                    ctx.close()

                # Graceful absent/null stage1_live_fleet fallback on desktop
                stage1_box["fleet"] = None
                ctx = browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block")
                ctx.add_init_script(csp_recorder)
                page = ctx.new_page()
                errors = []
                page.on("console", lambda m: errors.append(f"console: {m.text}") if m.type == "error" else None)
                page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
                page.goto(f"{base_url}/#/risk/warroom", wait_until="domcontentloaded", timeout=20000)
                page.wait_for_selector('[data-stage1-empty="1"]', state="visible", timeout=15000)
                assert "Awaiting Stage 1 fleet telemetry snapshot" in page.locator('[data-stage1-empty="1"]').inner_text()
                assert page.evaluate("() => window.__csp") == []
                assert errors == []
                ctx.close()
            finally:
                browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
