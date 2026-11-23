"""Offline deterministic test suite for APEX Owner-Only Super-Admin Control Plane.

Covers:
  1. AST static purity audit of `apex/app/admin_control_plane.py` (pure Python stdlib only,
     zero network modules, zero subprocess/eval/exec/pickle, zero secret file reads).
  2. Tenant registration, tier upgrade/downgrade, seat-cap enforcement, status transitions
     (TRIAL -> ACTIVE -> SUSPENDED -> REVOKED + terminal REVOKED lock), and exact Decimal
     MRR / ARR / Trial Pipeline calculations (suspended/revoked/trial/prop excluded from active MRR).
  3. Token fingerprinting (16-hex salted SHA-256) & raw secret refusal (0x private keys,
     sk-... API keys, PEM keys, GitHub PATs, AWS keys, Bearer tokens all raise ValueError
     and NEVER persist).
  4. Storage isolation (refuses state/mainnet, state/testnet, state/app, .env, token, viewers.json,
     *.key/*.pem) and atomic tmp+fsync+os.replace persistence round-trip.
  5. Tamper-evident SHA-256 admin audit chain passes cleanly and detects single-byte tampering.
  6. Fail-closed `for_viewer_guard` blocks every non-owner role with PermissionError("SUPER_ADMIN_ONLY").
  7. `build_admin_dashboard_payload` strict RFC-8259 JSON safety (`allow_nan=False`), demo vs live mode.
  8. `node --check apex/app/static/v2/admin_console.js` passes cleanly.
  9. Headless Node VM renders `ApexAdminConsole.renderAdminConsole(payload)` and exercises
     `mountAdminConsole` search/tier/status/inspector interactions, verifies ZERO external URLs,
     ZERO inline `on*=` handlers, fail-closed non-owner lock, and HTMLParser DOM XSS audit on
     hostile payloads injected into tenant names, user IDs, routes, and audit summaries.
"""
from __future__ import annotations

import ast
import dataclasses
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from apex.app import admin_control_plane as ACP

ROOT = Path(__file__).resolve().parents[1]
ACP_PY_PATH = ROOT / "apex" / "app" / "admin_control_plane.py"
ACP_JS_PATH = ROOT / "apex" / "app" / "static" / "v2" / "admin_console.js"
SPEC_MD_PATH = ROOT / "docs" / "pending" / "ADMIN_CONTROL_PLANE_SPEC.md"

FIXED_NOW = datetime(2026, 11, 22, 12, 0, 0, tzinfo=timezone.utc)

HOSTILE_XSS_STRINGS: Tuple[str, ...] = (
    "<script>alert(1)</script>",
    '" onmouseover="x',
    "<img src=x onerror=alert('xss')>",
    "' onclick='alert(2)' data-evil='",
    "javascript:alert(3)",
    "</section><svg onload=alert(4)>",
)


class _StrictDomAuditParser(HTMLParser):
    """Collect every HTML tag, attribute, and text node to verify zero XSS injection."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: List[str] = []
        self.attrs: List[Tuple[str, str, str | None]] = []
        self.text_parts: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, str | None]]) -> None:
        t = tag.lower()
        self.tags.append(t)
        for k, v in attrs:
            self.attrs.append((t, k.lower(), v))

    def handle_data(self, data: str) -> None:
        self.text_parts.append(data)


def _run_node(script: str, tmp_path: Path, payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    harness = tmp_path / "run_admin_console_vm.js"
    harness.write_text(script, encoding="utf-8")
    args = [node, str(harness), str(ACP_JS_PATH)]
    if payload is not None:
        pfile = tmp_path / "payload.json"
        pfile.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
        args.append(str(pfile))
    res = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert res.returncode == 0, f"node failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    return json.loads(res.stdout)


# ------------------------------------------------------------------ 1. AST Static Purity Audit
def test_admin_control_plane_ast_purity_stdlib_only_no_network_no_unsafe_calls():
    src = ACP_PY_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(ACP_PY_PATH))

    stdlib_names = set(getattr(sys, "stdlib_module_names", ()))
    stdlib_names.update(
        {"__future__", "dataclasses", "datetime", "decimal", "hashlib", "hmac", "json", "math", "os", "pathlib", "re", "typing"}
    )

    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module and node.module != "apex.trials":
            imported_roots.add(node.module.split(".", 1)[0])

    non_stdlib = sorted(m for m in imported_roots if m not in stdlib_names)
    assert non_stdlib == [], f"admin_control_plane.py must be pure stdlib only; found: {non_stdlib}"

    forbidden_mods = {
        "urllib",
        "http",
        "socket",
        "ssl",
        "ftplib",
        "smtplib",
        "subprocess",
        "pickle",
        "marshal",
        "yaml",
        "requests",
        "httpx",
        "aiohttp",
        "eth_account",
        "web3",
    }
    overlap = sorted(imported_roots & forbidden_mods)
    assert overlap == [], f"Forbidden network/exec/signing modules imported: {overlap}"

    # Verify zero eval/exec/os.system/os.popen calls
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in {"eval", "exec"}:
                pytest.fail(f"Unsafe builtin {node.func.id}() at line {node.lineno}")
            if (
                isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "os"
                and node.func.attr in {"system", "popen"}
            ):
                pytest.fail(f"Unsafe os.{node.func.attr}() at line {node.lineno}")

    assert SPEC_MD_PATH.is_file(), "Architecture spec docs/pending/ADMIN_CONTROL_PLANE_SPEC.md must exist"


# ------------------------------------------------------------------ 2. Tier Catalog, Lifecycle, Seat Caps & Exact Decimal MRR/ARR
def test_tier_catalog_exact_pricing_seats_and_modules():
    assert ACP.TIER_CATALOG["TRIAL_14D"]["mrr_usd"] == Decimal("0.00")
    assert ACP.TIER_CATALOG["PRO_TRADER"]["mrr_usd"] == Decimal("299.00")
    assert ACP.TIER_CATALOG["PRO_TRADER"]["max_seats"] == 1
    assert ACP.TIER_CATALOG["FAMILY_OFFICE"]["mrr_usd"] == Decimal("2500.00")
    assert ACP.TIER_CATALOG["FAMILY_OFFICE"]["max_seats"] == 10
    assert ACP.TIER_CATALOG["HEDGE_FUND"]["mrr_usd"] == Decimal("7500.00")
    assert ACP.TIER_CATALOG["HEDGE_FUND"]["max_seats"] == 25
    assert ACP.TIER_CATALOG["EXCHANGE_PARTNER"]["mrr_usd"] == Decimal("15000.00")
    assert ACP.TIER_CATALOG["EXCHANGE_PARTNER"]["max_seats"] == 100
    assert "intafaced_mm" in ACP.TIER_CATALOG["EXCHANGE_PARTNER"]["entitled_modules"]
    assert "market_surveillance" in ACP.TIER_CATALOG["EXCHANGE_PARTNER"]["entitled_modules"]


def test_tenant_lifecycle_tier_changes_seat_caps_and_exact_decimal_mrr_arr():
    store = ACP.AdminRegistryStore(state_dir=None)

    # Register proprietary desk ($0 external MRR) + commercial tenants
    store.register_tenant(
        tenant_id="apex-main",
        firm_name="APEX Prop Desk",
        tier="PROPRIETARY_DESK",
        used_seats=3,
        now_utc=FIXED_NOW,
    )
    t_trial = store.register_tenant(
        tenant_id="alpha-trial",
        firm_name="Alpha Trial Fund",
        tier="TRIAL_14D",
        pipeline_target_tier="HEDGE_FUND",
        now_utc=FIXED_NOW,
    )
    assert t_trial.status == "TRIAL"
    assert t_trial.mrr_usd == Decimal("0.00")

    t_pro = store.register_tenant(
        tenant_id="solo-pro",
        firm_name="Solo Pro Trader",
        tier="PRO_TRADER",
        now_utc=FIXED_NOW,
    )
    t_fo = store.register_tenant(
        tenant_id="zurich-fo",
        firm_name="Zurich Family Office",
        tier="FAMILY_OFFICE",
        used_seats=4,
        now_utc=FIXED_NOW,
    )
    t_ex = store.register_tenant(
        tenant_id="intafaced-ops",
        firm_name="Intafaced Exchange",
        tier="EXCHANGE_PARTNER",
        used_seats=12,
        now_utc=FIXED_NOW,
    )

    # Seat-cap enforcement on PRO_TRADER (max_seats=1)
    store.record_user_activity(
        tenant_id=t_pro.tenant_id,
        user_id="trader-1@solo.io",
        role="LICENSED_PRO_TRADER",
        raw_token="session-alpha-0001",
        now_utc=FIXED_NOW,
    )
    # Same token hitting another route succeeds (still 1 seat)
    store.record_user_activity(
        tenant_id=t_pro.tenant_id,
        user_id="trader-1@solo.io",
        role="LICENSED_PRO_TRADER",
        raw_token="session-alpha-0001",
        route="/v2/cockpit",
        now_utc=FIXED_NOW,
    )
    # Second distinct seat must be rejected with SEAT_CAP_EXCEEDED
    with pytest.raises(ValueError, match="SEAT_CAP_EXCEEDED"):
        store.record_user_activity(
            tenant_id=t_pro.tenant_id,
            user_id="trader-2@solo.io",
            role="LICENSED_PRO_TRADER",
            raw_token="session-beta-0002",
            now_utc=FIXED_NOW,
        )

    # Downgrade with too many used seats fails cleanly
    with pytest.raises(ValueError, match="SEAT_CAP_EXCEEDED_ON_DOWNGRADE"):
        store.change_tenant_tier(t_fo.tenant_id, "PRO_TRADER", now_utc=FIXED_NOW)

    # Upgrade TRIAL -> HEDGE_FUND converts status to ACTIVE and updates MRR to exact $7,500.00
    upgraded = store.change_tenant_tier(t_trial.tenant_id, "HEDGE_FUND", now_utc=FIXED_NOW)
    assert upgraded.status == "ACTIVE"
    assert upgraded.tier == "HEDGE_FUND"
    assert upgraded.mrr_usd == Decimal("7500.00")
    assert upgraded.max_seats == 25

    # Active MRR = $7,500 (alpha-trial) + $299 (solo-pro) + $2,500 (zurich-fo) + $15,000 (intafaced-ops) = $25,299.00
    p1 = ACP.build_admin_dashboard_payload(store=store, now_utc=FIXED_NOW)
    assert p1["total_mrr_usd_exact"] == "25299.00"
    assert p1["total_arr_usd_exact"] == "303588.00"
    assert p1["trial_pipeline_mrr_usd_exact"] == "0.00"

    # Suspend zurich-fo -> excluded from active MRR immediately! ($25,299 - $2,500 = $22,799.00)
    s_fo = store.update_tenant_status(t_fo.tenant_id, "SUSPENDED", reason="Invoice overdue", now_utc=FIXED_NOW)
    assert s_fo.status == "SUSPENDED"
    p2 = ACP.build_admin_dashboard_payload(store=store, now_utc=FIXED_NOW)
    assert p2["total_mrr_usd_exact"] == "22799.00"
    assert p2["total_arr_usd_exact"] == "273588.00"
    assert p2["kpis"]["suspended_tenants"] == 1

    # Revoke solo-pro -> excluded from active MRR ($22,799 - $299 = $22,500.00) and sessions revoked
    r_pro = store.update_tenant_status(t_pro.tenant_id, "REVOKED", reason="Contract terminated", now_utc=FIXED_NOW)
    assert r_pro.status == "REVOKED"
    assert all(s.status == "REVOKED" for s in store.list_sessions(t_pro.tenant_id))

    # REVOKED is terminal (cannot be reactivated or tier-changed)
    with pytest.raises(ValueError, match="REVOKED_TENANT_TERMINAL"):
        store.update_tenant_status(t_pro.tenant_id, "ACTIVE", now_utc=FIXED_NOW)
    with pytest.raises(ValueError, match="REVOKED_TENANT_TERMINAL"):
        store.change_tenant_tier(t_pro.tenant_id, "FAMILY_OFFICE", now_utc=FIXED_NOW)

    p3 = ACP.build_admin_dashboard_payload(store=store, now_utc=FIXED_NOW)
    assert p3["total_mrr_usd_exact"] == "22500.00"
    assert p3["total_arr_usd_exact"] == "270000.00"
    assert p3["kpis"]["revoked_tenants"] == 1

    # Downgrade intafaced-ops after reducing seats below 25 succeeds
    store.update_tenant_seats(t_ex.tenant_id, used_seats=10, now_utc=FIXED_NOW)
    downgraded = store.change_tenant_tier(t_ex.tenant_id, "HEDGE_FUND", now_utc=FIXED_NOW)
    assert downgraded.tier == "HEDGE_FUND"
    assert downgraded.mrr_usd == Decimal("7500.00")
    p4 = ACP.build_admin_dashboard_payload(store=store, now_utc=FIXED_NOW)
    assert p4["total_mrr_usd_exact"] == "15000.00"
    assert p4["total_arr_usd_exact"] == "180000.00"


# ------------------------------------------------------------------ 3. Token Fingerprinting & Raw Secret Refusal
def test_token_fingerprinting_and_raw_secret_refusal(tmp_path):
    store = ACP.AdminRegistryStore(state_dir=tmp_path / "safe_admin_state")
    store.register_tenant(
        tenant_id="secure-hf",
        firm_name="Secure Quant LP",
        tier="HEDGE_FUND",
        now_utc=FIXED_NOW,
    )

    raw_session_tok = "opaque-session-nonce-987654"
    ev = store.record_user_activity(
        tenant_id="secure-hf",
        user_id="alice.quant@securequant.fund",
        role="LICENSED_TENANT_ADMIN",
        raw_token=raw_session_tok,
        route="/v2/terminal",
        now_utc=FIXED_NOW,
    )
    assert re.fullmatch(r"[0-9a-f]{16}", ev.token_fingerprint)
    assert ev.masked_user_id != "alice.quant@securequant.fund"
    assert "@" in ev.masked_user_id and "***" in ev.masked_user_id

    # Verify raw token NEVER appears in serialized payload or persisted JSON file
    payload_text = json.dumps(ACP.build_admin_dashboard_payload(store=store, now_utc=FIXED_NOW), allow_nan=False)
    assert raw_session_tok not in payload_text
    assert "alice.quant@securequant.fund" not in payload_text
    disk_text = (tmp_path / "safe_admin_state" / "admin_registry.json").read_text(encoding="utf-8")
    assert raw_session_tok not in disk_text
    assert ev.token_fingerprint in disk_text

    # Dynamically construct synthetic secret strings so test source never holds real literals
    fake_eth_priv = "0x" + "a1b2c3d4" * 8
    fake_sk_key = "sk-live-" + "Z9y8X7w6V5u4T3s2R1q0"
    fake_pem = "-----BEGIN " + "PRIVATE KEY-----"
    fake_gh = "ghp_" + "A1B2C3D4E5F6G7H8I9J0"
    fake_aws = "AKIA" + "1234567890ABCDEF"
    fake_bearer = "Bearer " + "AbCdEfGhIjKlMnOpQrSt"

    for secret in (fake_eth_priv, fake_sk_key, fake_pem, fake_gh, fake_aws, fake_bearer):
        before_events = len(store.list_events())
        with pytest.raises(ValueError):
            store.record_user_activity(
                tenant_id="secure-hf",
                user_id="desk-user",
                role="LICENSED_TENANT_ADMIN",
                raw_token=secret,
                now_utc=FIXED_NOW,
            )
        with pytest.raises(ValueError):
            store.record_user_activity(
                tenant_id="secure-hf",
                user_id="desk-user",
                role="LICENSED_TENANT_ADMIN",
                raw_token="safe-tok-1234",
                detail=f"leaked {secret}",
                now_utc=FIXED_NOW,
            )
        with pytest.raises(ValueError):
            store.register_tenant(
                tenant_id="bad-firm-test",
                firm_name=f"Firm {secret}",
                tier="PRO_TRADER",
                now_utc=FIXED_NOW,
            )
        assert len(store.list_events()) == before_events
        persisted = (tmp_path / "safe_admin_state" / "admin_registry.json").read_text(encoding="utf-8")
        assert secret not in persisted

    # Forbidden dict keys caught by assert_no_secrets
    with pytest.raises(ValueError, match="Forbidden secret key"):
        ACP.assert_no_secrets({"nested": {"private_key": "anything"}})


# ------------------------------------------------------------------ 4. Storage Path Guard & Atomic Persistence
def test_state_dir_isolation_and_atomic_round_trip(tmp_path):
    forbidden_dirs = [
        tmp_path / "state" / "mainnet",
        tmp_path / "state" / "mainnet" / "admin",
        tmp_path / "state" / "testnet",
        tmp_path / "state" / "app",
        tmp_path / ".env",
        tmp_path / "token",
        tmp_path / "viewers.json",
        tmp_path / "wallet.key",
        tmp_path / "cert.pem",
    ]
    for bad_dir in forbidden_dirs:
        with pytest.raises(ValueError):
            ACP.AdminRegistryStore(state_dir=bad_dir)

    # Default store (state_dir=None) writes nothing to disk
    mem_store = ACP.AdminRegistryStore()
    assert mem_store.state_dir is None
    mem_store.register_tenant(tenant_id="mem-only", firm_name="Mem Only LP", tier="PRO_TRADER", now_utc=FIXED_NOW)
    assert mem_store.registry_path is None

    # Safe state_dir persists atomically and reloads cleanly with verified audit chain
    safe_dir = tmp_path / "isolated_admin_registry"
    s1 = ACP.AdminRegistryStore(state_dir=safe_dir)
    s1.register_tenant(tenant_id="persist-hf", firm_name="Persist Quant LP", tier="HEDGE_FUND", now_utc=FIXED_NOW)
    s1.record_user_activity(
        tenant_id="persist-hf",
        user_id="ops-pm@persist.fund",
        role="LICENSED_TENANT_ADMIN",
        raw_token="persist-tok-8888",
        event_type="DDQ_EXPORT",
        route="/api/ddq/export",
        now_utc=FIXED_NOW,
    )
    assert (safe_dir / "admin_registry.json").is_file()
    # Ensure no leftover .tmp files remain after atomic os.replace
    assert [p.name for p in safe_dir.iterdir()] == ["admin_registry.json"]

    s2 = ACP.AdminRegistryStore(state_dir=safe_dir)
    assert s2.get_tenant("persist-hf").mrr_usd == Decimal("7500.00")
    assert len(s2.list_sessions("persist-hf")) == 1
    ok, msg = s2.verify_audit_chain()
    assert ok is True, msg


# ------------------------------------------------------------------ 5. SHA-256 Tamper-Evident Audit Chain
def test_sha256_audit_chain_verification_and_single_byte_tamper_detection():
    store = ACP.build_sample_demo_registry(now_utc=FIXED_NOW)
    ok, msg = store.verify_audit_chain()
    assert ok is True
    assert "SHA-256 VERIFIED" in msg
    assert len(store.list_audit_chain()) >= 7

    # Single-byte tamper on entry summary breaks verification immediately
    entries_dicts = [e.to_dict() for e in store.list_audit_chain()]
    assert ACP.verify_audit_entries(entries_dicts)[0] is True

    tampered = json.loads(json.dumps(entries_dicts))
    orig_summary = tampered[2]["summary"]
    flipped_char = "X" if orig_summary[-1] != "X" else "Y"
    tampered[2]["summary"] = orig_summary[:-1] + flipped_char
    t_ok, t_msg = ACP.verify_audit_entries(tampered)
    assert t_ok is False
    assert "TAMPER_DETECTED" in t_msg

    # Single-byte tamper on entry_hash breaks downstream prev_hash linkage
    tampered_hash = json.loads(json.dumps(entries_dicts))
    eh = tampered_hash[0]["entry_hash"]
    tampered_hash[0]["entry_hash"] = ("0" if eh[0] != "0" else "1") + eh[1:]
    h_ok, h_msg = ACP.verify_audit_entries(tampered_hash)
    assert h_ok is False
    assert "TAMPER_DETECTED" in h_msg

    # Deleting an entry breaks sequence numbering & prev_hash chain
    truncated_mid = entries_dicts[:1] + entries_dicts[2:]
    d_ok, d_msg = ACP.verify_audit_entries(truncated_mid)
    assert d_ok is False
    assert "TAMPER_DETECTED" in d_msg


# ------------------------------------------------------------------ 6. Fail-Closed Role Guard
@pytest.mark.parametrize(
    "denied_role",
    [
        "viewer",
        "lp",
        "lp_viewer",
        "LP_READ_ONLY_VIEWER",
        "licensee",
        "LICENSED_TENANT_ADMIN",
        "LICENSED_PRO_TRADER",
        "admin",
        "tenant_admin",
        "operator",
        "trader",
        "auditor",
        "",
        "   ",
        None,
        123,
        True,
        {"role": "SUPER_ADMIN"},
    ],
)
def test_for_viewer_guard_blocks_all_non_owner_roles(denied_role):
    with pytest.raises(PermissionError, match="SUPER_ADMIN_ONLY"):
        ACP.for_viewer_guard(denied_role)
    with pytest.raises(PermissionError, match="SUPER_ADMIN_ONLY"):
        ACP.build_admin_dashboard_payload(actor_role=denied_role, now_utc=FIXED_NOW)


@pytest.mark.parametrize("allowed_role", ["SUPER_ADMIN", "super_admin", "owner", "OWNER", " SUPER_ADMIN "])
def test_for_viewer_guard_allows_only_owner_super_admin(allowed_role):
    assert ACP.for_viewer_guard(allowed_role) == "SUPER_ADMIN"


# ------------------------------------------------------------------ 7. Dashboard Payload & Demo Mode
def test_build_admin_dashboard_payload_demo_mode_and_strict_json():
    payload = ACP.build_admin_dashboard_payload(now_utc=FIXED_NOW)
    encoded = json.dumps(payload, allow_nan=False)
    decoded = json.loads(encoded)

    assert decoded["schema_version"] == 1
    assert decoded["owner_only"] is True
    assert decoded["mode"] == "DEMO_PREVIEW_SAMPLE"
    assert decoded["is_demo_sample"] is True
    assert decoded["audit_chain_verified"] is True
    # Demo: $15,000 + $7,500 + $2,500 + $299 = $25,299.00 MRR, $303,588.00 ARR, $7,500.00 pipeline
    assert decoded["total_mrr_usd_exact"] == "25299.00"
    assert decoded["total_arr_usd_exact"] == "303588.00"
    assert decoded["trial_pipeline_mrr_usd_exact"] == "7500.00"
    assert decoded["kpis"]["proprietary_desks"] == 1
    assert decoded["kpis"]["active_tenants"] == 4
    assert decoded["kpis"]["trial_tenants"] == 1
    assert len(decoded["tenants"]) == 6
    assert len(decoded["live_sessions"]) >= 6
    assert decoded["security_anomaly_count"] >= 1
    assert len(decoded["audit_chain"]) >= 7
    ACP.assert_no_secrets(decoded)


# ------------------------------------------------------------------ 8. JS Syntax & Static Security Audit
def test_admin_console_js_syntax_and_zero_urls_zero_inline_handlers():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    res = subprocess.run([node, "--check", str(ACP_JS_PATH)], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, f"node --check failed:\n{res.stderr}"

    js_src = ACP_JS_PATH.read_text(encoding="utf-8")
    assert not re.search(r"https?://", js_src, re.IGNORECASE), "External http(s) URL found in admin_console.js"
    assert not re.search(r"(?:src|href|url)\s*(?:=|\()\s*['\"]?//[A-Za-z0-9.-]+\.[A-Za-z]{2,}", js_src, re.IGNORECASE)
    assert not re.search(r"\b(?:eval|new\s+Function|document\.write|fetch)\s*\(", js_src)
    assert not re.search(
        r"\bon(?:click|dblclick|input|change|mouseover|mouseenter|mouseleave|load|error|submit|focus|blur|keydown|keyup)\s*=",
        js_src,
        re.IGNORECASE,
    ), "Inline DOM event handler found in admin_console.js"


# ------------------------------------------------------------------ 9. Headless Node VM Render, Interactivity & XSS DOM Audit
def test_node_vm_render_mount_interactions_and_fail_closed(tmp_path):
    payload = ACP.build_admin_dashboard_payload(now_utc=FIXED_NOW)

    vm_script = r"""
const fs = require("fs");
const vm = require("vm");

const jsPath = process.argv[2];
const payloadPath = process.argv[3];
const code = fs.readFileSync(jsPath, "utf8");
const payload = JSON.parse(fs.readFileSync(payloadPath, "utf8"));

const sandbox = { window: {}, globalThis: {}, console };
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(code, sandbox, { filename: "admin_console.js" });

const mod = sandbox.ApexAdminConsole;
if (!mod || typeof mod.renderAdminConsole !== "function" || typeof mod.mountAdminConsole !== "function") {
  throw new Error("window.ApexAdminConsole exports missing");
}

// 1. Fail-closed check when owner_only !== true
const lockedHtml = mod.renderAdminConsole(Object.assign({}, payload, { owner_only: false }));

// 2. Full render check
const fullHtml = mod.renderAdminConsole(payload);

// 3. Interactive mountAdminConsole check with mock DOM element
const listeners = {};
const container = {
  innerHTML: "",
  addEventListener(type, fn) {
    listeners[type] = listeners[type] || [];
    listeners[type].push(fn);
  },
  removeEventListener(type, fn) {
    listeners[type] = (listeners[type] || []).filter((f) => f !== fn);
  },
};

const ctrl = mod.mountAdminConsole(container, payload, { theme: "midnight-cyan" });
const initialHtml = container.innerHTML;

// Simulate clicking Hedge Fund tier filter chip
function dispatch(type, attrs, value) {
  const target = {
    value: value,
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null;
    },
    closest(sel) {
      const m = sel.match(/^\[([a-z0-9-]+)\]$/i);
      if (m && Object.prototype.hasOwnProperty.call(attrs, m[1])) return target;
      return null;
    },
  };
  for (const fn of listeners[type] || []) {
    fn({ target });
  }
}

dispatch("click", { "data-acp-tier": "HEDGE_FUND" });
const afterTierHtml = container.innerHTML;
const afterTierState = ctrl.getState();

// Reset tier, filter by status TRIAL
dispatch("click", { "data-acp-tier": "ALL" });
dispatch("click", { "data-acp-status": "TRIAL" });
const afterStatusHtml = container.innerHTML;

// Reset status, type search query "Helvetia"
dispatch("click", { "data-acp-status": "ALL" });
dispatch("input", { "data-acp-search": "1" }, "Helvetia");
const afterSearchHtml = container.innerHTML;

// Clear search, click inspect on intafaced-exchange
dispatch("input", { "data-acp-search": "1" }, "");
dispatch("click", { "data-acp-inspect": "intafaced-exchange" });
const afterInspectHtml = container.innerHTML;
const finalState = ctrl.getState();

// Clean destroy removes all listeners
ctrl.destroy();
const remainingClickListeners = (listeners.click || []).length;
const remainingInputListeners = (listeners.input || []).length;

process.stdout.write(JSON.stringify({
  lockedHtml,
  fullHtml,
  initialHtml,
  afterTierHtml,
  afterTierState,
  afterStatusHtml,
  afterSearchHtml,
  afterInspectHtml,
  finalState,
  remainingClickListeners,
  remainingInputListeners,
}));
"""
    out = _run_node(vm_script, tmp_path, payload=payload)

    # Verify fail-closed locked panel
    assert "SUPER_ADMIN_ONLY" in out["lockedHtml"]
    assert "403" in out["lockedHtml"]
    assert "Kestrel Systematic Quant LP" not in out["lockedHtml"]

    # Verify all 5 luxury console sections & 6 KPI tiles present
    html_full = out["fullHtml"]
    assert "OWNER-ONLY CONTROL PLANE" in html_full
    assert "DEMO PREVIEW SAMPLE" in html_full
    assert "SHA-256 VERIFIED" in html_full
    assert "$25,299.00" in html_full
    assert "$303,588.00" in html_full
    assert 'data-acp-kpi="mrr"' in html_full
    assert 'data-acp-kpi="arr"' in html_full
    assert 'data-acp-kpi="tenants"' in html_full
    assert 'data-acp-kpi="seats"' in html_full
    assert 'data-acp-kpi="actions"' in html_full
    assert 'data-acp-kpi="anomalies"' in html_full
    assert "Live Licensed-User Tracking" in html_full
    assert "Tamper-Evident SHA-256 Admin Audit Trail" in html_full

    # Verify interactive filter & inspector behavior
    assert out["afterTierState"]["tierFilter"] == "HEDGE_FUND"
    assert "Kestrel Systematic Quant LP" in out["afterTierHtml"]
    assert 'data-acp-tenant-row="vektor-pro-01"' not in out["afterTierHtml"]

    assert 'data-acp-tenant-row="meridian-trial"' in out["afterStatusHtml"]
    assert 'data-acp-tenant-row="kestrel-quant-hf"' not in out["afterStatusHtml"]

    assert 'data-acp-tenant-row="helvetia-fo"' in out["afterSearchHtml"]
    assert 'data-acp-tenant-row="intafaced-exchange"' not in out["afterSearchHtml"]

    assert out["finalState"]["selectedTenantId"] == "intafaced-exchange"
    assert 'data-acp-selected-tenant="intafaced-exchange"' in out["afterInspectHtml"]
    assert "Intafaced MM" in out["afterInspectHtml"]
    assert "Read-Only CLI Inspection Snippet" in out["afterInspectHtml"]

    # Verify clean destroy
    assert out["remainingClickListeners"] == 0
    assert out["remainingInputListeners"] == 0

    # Zero external URLs or inline event handlers in rendered output
    assert not re.search(r"https?://", html_full, re.IGNORECASE)
    parser = _StrictDomAuditParser()
    parser.feed(html_full)
    assert "script" not in parser.tags
    for tag, attr, _ in parser.attrs:
        assert not attr.startswith("on"), f"Inline event handler {attr} on <{tag}>"


def test_node_vm_xss_escaping_htmlparser_dom_audit(tmp_path):
    """Inject hostile XSS payloads into tenant names, user IDs, routes, and audit summaries and verify zero DOM escape."""
    payload = ACP.build_admin_dashboard_payload(now_utc=FIXED_NOW)

    # Inject hostile XSS payloads across every user-facing rendered string surface
    payload["tenants"][0]["firm_name"] = HOSTILE_XSS_STRINGS[0] + " " + HOSTILE_XSS_STRINGS[1]
    payload["tenants"][0]["region"] = HOSTILE_XSS_STRINGS[2]
    payload["tenants"][0]["theme_accent"] = "red; background:url(javascript:alert(9))"
    payload["tenants"][0]["users"][0]["masked_user_id"] = HOSTILE_XSS_STRINGS[3]
    payload["live_sessions"][0]["masked_user_id"] = HOSTILE_XSS_STRINGS[0]
    payload["live_sessions"][0]["firm_name"] = HOSTILE_XSS_STRINGS[1]
    payload["live_sessions"][0]["active_workspace"] = HOSTILE_XSS_STRINGS[4]
    payload["security_anomalies"][0]["detail"] = HOSTILE_XSS_STRINGS[5]
    payload["audit_chain"][0]["summary"] = HOSTILE_XSS_STRINGS[0] + HOSTILE_XSS_STRINGS[5]

    vm_script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const payload = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const sandbox = { window: {}, globalThis: {} };
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(code, sandbox, { filename: "admin_console.js" });
const html = sandbox.ApexAdminConsole.renderAdminConsole(payload);
process.stdout.write(JSON.stringify({ html }));
"""
    out = _run_node(vm_script, tmp_path, payload=payload)
    rendered = out["html"]

    parser = _StrictDomAuditParser()
    parser.feed(rendered)

    # ZERO injected tags (<script>, <img>, <svg>) beyond our own safe inline icons (<svg> with no onload)
    assert "script" not in parser.tags, "Unescaped <script> tag injected into DOM!"
    assert "img" not in parser.tags, "Unescaped <img> tag injected into DOM!"

    for tag, attr, val in parser.attrs:
        assert not attr.startswith("on"), f"Unescaped inline event handler {attr} on <{tag}>"
        if val is not None:
            assert "javascript:" not in val.lower(), f"Executable javascript: URI in {attr} on <{tag}>: {val}"
            assert "url(" not in val.lower(), f"CSS url(...) injection in {attr} on <{tag}>: {val}"

    # Verify hostile text was safely escaped (appears as literal text, never active markup)
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "&quot; onmouseover=&quot;x" in rendered
    assert "javascript:alert(9)" not in rendered
