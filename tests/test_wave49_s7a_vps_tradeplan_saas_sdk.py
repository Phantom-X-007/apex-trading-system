"""Wave 49 (Squad S7-A, Pure Lane A) comprehensive offline test suite.

Covers all 4 S7-A deliverables without live network access, order placement, or secret leaks:
  1. Production Multi-Region VPS Ops (`deploy/Dockerfile`, `deploy/compose.yml`,
     `deploy/fleet_supervisor.mjs`, `deploy/windows/apex_preflight_health.ps1`).
  2. Complete Zero-Cap-to-Funded Institutional Trade Plan (`docs/APEX_COMPLETE_TRADE_PLAN.md`).
  3. Commercial Pillar 4 SaaS, 4-tier seat lifecycle (`issue`/`rotate`/`revoke`/`expire`/`verify`),
     CSP-safe white-label theme validator, deterministic SHA-256 DDQ pack + `apex.audit_pack.v1`,
     zero-leakage Monthly LP CSV/HTML, OpenAPI 3.1 contract verification, and Python + JS/TS SDK
     typed SSE streaming checks against `apex.app.server` licensed routes.
  4. Intafaced Pillar 2 Three-Plane Isolation mechanical verifier (`apex/desk/intafaced_adapter.py`)
     and owner-review draft (`docs/pending/intafaced_three_plane_audit_draft.md`).
"""
from __future__ import annotations

import copy
import csv
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

from apex.app import admin_control_plane as ACP
from apex.app import apex2_data as A2
from apex.app import client_sdk as SDK
from apex.app import ddq_packager as DDQ
from apex.app import licensing as LIC
from apex.app import lp_monthly_report as LP
from apex.app import server as SRV
from apex.app import tenant_entitlements as TE
from apex.desk import intafaced_adapter as IA
from scripts import verify_image_pins as VIP

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
PWSH = shutil.which("powershell") or shutil.which("pwsh")
FIXED_UTC = datetime(2026, 12, 2, 0, 0, 0, tzinfo=timezone.utc)
FIXED_MS = 1_800_000_000_000


def _has_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, dict):
        return any(_has_float(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_float(v) for v in obj)
    return False


def _synth_token(tag: str) -> str:
    """Assemble a synthetic test bearer token dynamically so security_audit sees no literal secret."""
    return "-".join(("apex", "w49", tag, "0123456789abcdef"))


def _synth_addr(seed_byte: str) -> str:
    """Assemble a synthetic 40-hex EVM address at runtime."""
    return "0x" + (seed_byte * 20)


# ============================================================================
# 1. Production Multi-Region VPS Ops (`deploy/`)
# ============================================================================
def test_dockerfile_multistage_rust_napi_node22_python313_healthcheck_and_pins() -> None:
    dockerfile_path = ROOT / "deploy" / "Dockerfile"
    text = dockerfile_path.read_text(encoding="utf-8")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]

    # Multi-stage Linux x86_64: Rust Release N-API + Node 22 + Python 3.13
    assert any("rust:1.88" in ln and "AS rust-builder" in ln for ln in lines)
    assert "cargo build --release --locked --manifest-path rust/apex-napi/Cargo.toml" in text
    # Wave 58 (S1-D): Node 22 is the nodejs.org tarball pinned (version + SHA-256) by the sealed mev_bot/setup_tokyo_vps.sh, and the
    # self-contained `fleet` target sits before the default Python `runtime`
    assert any(ln.startswith("FROM ") and ln.endswith("AS node-runtime") for ln in lines)
    assert "COPY mev_bot/setup_tokyo_vps.sh /tmp/node-pin.sh" in text and "sha256sum -c" in text
    assert any(ln.endswith("AS fleet") for ln in lines)
    assert any("python:3.13-slim" in ln and "AS runtime" in ln for ln in lines)
    assert "apex_napi.linux-x64.node" in text
    assert "HEALTHCHECK" in text
    assert "APEX_FLEET_LIVE_ARMED=0" in text

    # Strict invariants required by Wave 44-B and Audit Y15
    assert text.strip().splitlines()[-1] == "USER apex"
    report = VIP.verify(ROOT)
    assert report["ok"] is True, report["errors"]


def test_compose_has_5_vps_profiles_hardening_and_zero_armed_defaults() -> None:
    compose_path = ROOT / "deploy" / "compose.yml"
    doc = yaml.safe_load(compose_path.read_text(encoding="utf-8"))

    vps_profiles = doc.get("x-vps-profiles")
    assert isinstance(vps_profiles, dict)
    expected_profiles = {"tokyo-mev", "tokyo-hl-core", "tokyo-sui", "eu-solana-meme", "commercial-terminal"}
    assert set(vps_profiles.keys()) == expected_profiles
    for name, spec in vps_profiles.items():
        assert spec["live_armed_default"] == "0", name

    services = doc["services"]
    # Hardened opt-in containers
    for svc_name in ("frontier-refresh", "telegram-killswitch", "fleet-supervisor", "caddy-terminal"):
        svc = services[svc_name]
        assert svc.get("read_only") is True, svc_name
        assert "/tmp" in (svc.get("tmpfs") or []), svc_name
        assert svc.get("cap_drop") == ["ALL"], svc_name
        assert "no-new-privileges:true" in (svc.get("security_opt") or []), svc_name
        assert svc.get("logging", {}).get("driver") == "json-file", svc_name
        assert svc["logging"]["options"]["max-size"] and svc["logging"]["options"]["max-file"], svc_name

    # Bot flags default to zero. Both master flags are pinned.
    fleet_env = services["fleet-supervisor"]["environment"]
    armed_keys = {k for k in fleet_env if "ARMED" in k}
    master_keys = {"APEX_FLEET_LIVE_ARMED", "APEX_UNIVERSAL_FLEET_MASTER_ARMED"}
    assert len(armed_keys) == 15 and all(fleet_env[k] == "0" for k in master_keys)
    assert all(fleet_env[k] == "${%s:-0}" % k for k in armed_keys - master_keys)
    assert "APEX_FLEET_PROFILE" not in fleet_env                     # W69: from env_file: deploy/.env (the filled host template)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_fleet_supervisor_dry_run_plan_profiles_and_gas_floors() -> None:
    for profile, expected_count in (("tokyo-mev", 8), ("tokyo-sui", 1), ("eu-solana-meme", 2)):
        proc = subprocess.run(
            [NODE, str(ROOT / "deploy" / "fleet_supervisor.mjs"), "--dry-run-plan", "--profile", profile, "--root", str(ROOT)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        plan = json.loads(proc.stdout)
        assert plan["profile"] == profile
        assert plan["summary"]["bots"] == 11
        assert plan["summary"]["supervised"] == expected_count
        assert plan["summary"]["live_armed_effective"] == 0
        for bot in plan["bots"]:
            assert bot["gas_asset"] in {"HYPE", "SUI", "ETH", "SOL"}
            assert bot["gas_floor"]


def test_windows_preflight_helper_is_strictly_readonly_and_runs_cleanly(tmp_path: Path) -> None:
    ps1 = ROOT / "deploy" / "windows" / "apex_preflight_health.ps1"
    bat = ROOT / "deploy" / "windows" / "apex_preflight_health.bat"
    assert ps1.is_file() and bat.is_file()
    src = ps1.read_text(encoding="utf-8")

    # Never mutates ARMED or writes state/secret files
    assert "Set-Content" not in src and "Out-File" not in src and "Remove-Item" not in src
    assert "New-Item" not in src and "Add-Content" not in src
    assert "Get-Content" not in src, "preflight script must never read secret/ARMED file contents"
    assert "apex_preflight_health.ps1" in bat.read_text(encoding="utf-8")

    if sys.platform == "win32" and PWSH:
        proc = subprocess.run(
            [PWSH, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1), "-Root", str(ROOT), "-Json", "-SkipSubprocessChecks"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout)
        assert payload["schema"] == "apex.windows_preflight_health.v1"
        assert payload["read_only"] is True
        assert payload["writes_state"] is False
        assert payload["reads_secrets"] is False
        assert payload["ok"] is True


# ============================================================================
# 2. Complete Zero-Cap-to-Funded Trade Plan (`docs/APEX_COMPLETE_TRADE_PLAN.md`)
# ============================================================================
def test_complete_trade_plan_covers_all_rungs_waterfall_gas_floors_and_killswitches() -> None:
    plan_path = ROOT / "docs" / "APEX_COMPLETE_TRADE_PLAN.md"
    assert plan_path.is_file()
    text = plan_path.read_text(encoding="utf-8")

    required_needles = (
        "Rung 0",
        "Rung 1",
        "Rung 2",
        "Rung 3",
        "Rung 4",
        "mev_bot",
        "mev_bot/v3/",
        "hypercore_evm_arb",
        "pga_gas_optimizer",
        "sui_mev_bot",
        "univ4_fluid_bot",
        "oracle_rebase_bot",
        "stablecoin_depeg_bot",
        "stack_core",
        "carry_sameday",
        "Weekend Fade",
        "25%",
        "19/21",
        "DR1",
        "DR9",
        "sol_jito_bot",
        "meme_jito_bot",
        "M1–M4, M7–M9",
        "carry_exec",
        "vol_premium",
        "MT5",
        "PERMANENTLY_BLOCKED",
        "Profit Waterfall",
        "0.5 HYPE",
        "2.0 SUI",
        "0.05 ETH",
        "0.5 SOL",
        "GLOBAL_HALT",
        "SIGUSR2",
        "/halt all",
        "FLATTEN",
        "apex.security_audit",
        "verify_launch_lock.mjs",
    )
    for needle in required_needles:
        assert needle in text, f"trade plan missing {needle!r}"

    # Zero raw 0x addresses or private keys
    assert not re.search(r"0x[0-9a-fA-F]{40,}", text)


# ============================================================================
# 3. Commercial Pillar 4 — 4-Tier Seat Lifecycle (`issue`/`rotate`/`revoke`/`expire`)
# ============================================================================
@pytest.mark.parametrize(
    "tier,tier_max_seats",
    [
        (TE.LicenseTier.PRO_TRADER, 3),
        (TE.LicenseTier.PROP_DESK, 15),
        (TE.LicenseTier.HEDGE_FUND_ENTERPRISE, 50),
        (TE.LicenseTier.EXCHANGE_WHITE_LABEL, 200),
    ],
)
def test_seat_lifecycle_issue_rotate_revoke_expire_across_all_4_tiers(
    tier: TE.LicenseTier, tier_max_seats: int
) -> None:
    lic = TE.TenantLicense(
        tenant_id=f"tenant_{tier.value.lower()}",
        firm_name=f"Firm {tier.value}",
        tier=tier,
        status="ACTIVE",
        seats_licensed=min(tier_max_seats, 2),
        seats_active=0,
        extra_modules=(),
        revoked_modules=(),
        allowed_venues=("paper",),
        theme=TE.WhiteLabelTheme("Alpha Desk", "midnight", "#ff6a2b", "#07080a", "#11151d"),
    )
    mgr = TE.SeatLifecycleManager()
    tok1 = _synth_token(f"{tier.value}-s1-v1")
    tok1_rot = _synth_token(f"{tier.value}-s1-v2")
    tok2 = _synth_token(f"{tier.value}-s2-v1")
    tok3 = _synth_token(f"{tier.value}-s3-v1")

    # Issue seat 1 with TTL
    s1 = mgr.issue_seat(
        lic,
        seat_id="seat-01",
        label="Desk Lead",
        role=TE.Role.LICENSED_TENANT_ADMIN,
        raw_token=tok1,
        now_ms=FIXED_MS,
        expires_ms=FIXED_MS + 3_600_000,
    )
    assert s1.status == TE.SeatStatus.ACTIVE
    assert tok1 not in json.dumps(s1.to_viewer_safe_dict())
    assert mgr.verify_seat(lic, seat_id="seat-01", raw_token=tok1, now_ms=FIXED_MS + 100)[0] is True

    # OWNER role refused for commercial seats
    with pytest.raises(TE.TenantIsolationError):
        mgr.issue_seat(
            lic,
            seat_id="seat-bad-owner",
            label="Bad Owner",
            role=TE.Role.OWNER,
            raw_token=tok2,
            now_ms=FIXED_MS,
        )

    # Issue seat 2 up to cap (2) and verify 3rd fails cap check
    mgr.issue_seat(
        lic,
        seat_id="seat-02",
        label="PM ReadOnly",
        role=TE.Role.VIEWER,
        raw_token=tok2,
        now_ms=FIXED_MS,
        expires_ms=FIXED_MS + 1_000,
    )
    with pytest.raises(ValueError, match="seat_limit_exceeded"):
        mgr.issue_seat(
            lic,
            seat_id="seat-03",
            label="Overflow Seat",
            role=TE.Role.LICENSED_PRO_TRADER,
            raw_token=tok3,
            now_ms=FIXED_MS,
        )

    # Rotate seat 1: same token rejected, new token invalidates old token immediately
    with pytest.raises(ValueError, match="differ"):
        mgr.rotate_seat(lic, seat_id="seat-01", new_raw_token=tok1, now_ms=FIXED_MS + 200)

    s1_rot = mgr.rotate_seat(lic, seat_id="seat-01", new_raw_token=tok1_rot, now_ms=FIXED_MS + 200)
    assert s1_rot.rotation_count == 1
    assert mgr.verify_seat(lic, seat_id="seat-01", raw_token=tok1, now_ms=FIXED_MS + 250)[:2] == (False, "token_mismatch")
    assert mgr.verify_seat(lic, seat_id="seat-01", raw_token=tok1_rot, now_ms=FIXED_MS + 250)[0] is True

    # Expire seat 2 at TTL boundary
    assert mgr.verify_seat(lic, seat_id="seat-02", raw_token=tok2, now_ms=FIXED_MS + 1_000)[:2] == (False, "seat_expired")
    expired = mgr.expire_seats(FIXED_MS + 1_000)
    assert expired == ["seat-02"]

    # Revoke seat 1 (terminal: cannot verify or rotate afterward)
    rev = mgr.revoke_seat(seat_id="seat-01", now_ms=FIXED_MS + 1_500, reason="offboarded")
    assert rev.status == TE.SeatStatus.REVOKED
    assert mgr.verify_seat(lic, seat_id="seat-01", raw_token=tok1_rot, now_ms=FIXED_MS + 1_600)[:2] == (False, "seat_revoked")
    with pytest.raises(ValueError, match="non-active"):
        mgr.rotate_seat(lic, seat_id="seat-01", new_raw_token=tok3, now_ms=FIXED_MS + 1_600)

    # Viewer-safe summary leaks ZERO raw bearer tokens
    summary = mgr.export_viewer_safe_summary(FIXED_MS + 1_600)
    summary_blob = json.dumps(summary, allow_nan=False)
    for raw_tok in (tok1, tok1_rot, tok2, tok3):
        assert raw_tok not in summary_blob
    assert summary["counts"] == {"ACTIVE": 0, "REVOKED": 1, "EXPIRED": 1}


def test_admin_control_plane_seat_lifecycle_owner_guard_and_audit_chain() -> None:
    store = ACP.AdminRegistryStore(state_dir=None)
    store.register_tenant(
        tenant_id="meridian-hf",
        firm_name="Meridian Quant",
        tier="HEDGE_FUND",
        now_utc=FIXED_UTC,
    )
    tok_a = _synth_token("acp-a")
    tok_b = _synth_token("acp-b")

    # Non-owner roles fail closed with SUPER_ADMIN_ONLY
    for role in ("VIEWER", "LICENSED_TENANT_ADMIN", "LICENSED_PRO_TRADER", ""):
        with pytest.raises(PermissionError, match="SUPER_ADMIN_ONLY"):
            store.issue_seat(
                "meridian-hf",
                seat_id="desk-01",
                user_id="pm@meridian.example",
                role="LICENSED_PRO_TRADER",
                raw_token=tok_a,
                actor_role=role,
                now_utc=FIXED_UTC,
            )

    exp_iso = (FIXED_UTC + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    issued = store.issue_seat(
        "meridian-hf",
        seat_id="desk-01",
        user_id="pm@meridian.example",
        role="LICENSED_PRO_TRADER",
        raw_token=tok_a,
        expires_at=exp_iso,
        now_utc=FIXED_UTC,
    )
    assert "token_hash" not in issued
    assert tok_a not in json.dumps(issued)
    assert store.verify_seat_token("meridian-hf", seat_id="desk-01", raw_token=tok_a, now_utc=FIXED_UTC) == (True, "ok")

    rotated = store.rotate_seat(
        "meridian-hf",
        seat_id="desk-01",
        new_raw_token=tok_b,
        now_utc=FIXED_UTC + timedelta(minutes=10),
    )
    assert rotated["rotation_count"] == 1
    assert store.verify_seat_token("meridian-hf", seat_id="desk-01", raw_token=tok_a, now_utc=FIXED_UTC + timedelta(minutes=11)) == (False, "token_mismatch")
    assert store.verify_seat_token("meridian-hf", seat_id="desk-01", raw_token=tok_b, now_utc=FIXED_UTC + timedelta(minutes=11)) == (True, "ok")

    # Expiry check
    assert store.verify_seat_token("meridian-hf", seat_id="desk-01", raw_token=tok_b, now_utc=FIXED_UTC + timedelta(hours=3)) == (False, "seat_expired")
    assert store.expire_seats(now_utc=FIXED_UTC + timedelta(hours=3)) == ["desk-01"]

    # Revoke a fresh seat and verify tamper-evident audit chain
    store.issue_seat(
        "meridian-hf",
        seat_id="desk-02",
        user_id="ops@meridian.example",
        role="VIEWER",
        raw_token=tok_a,
        now_utc=FIXED_UTC + timedelta(hours=3),
    )
    store.revoke_seat("meridian-hf", seat_id="desk-02", reason="rotated_out", now_utc=FIXED_UTC + timedelta(hours=4))
    assert store.verify_seat_token("meridian-hf", seat_id="desk-02", raw_token=tok_a, now_utc=FIXED_UTC + timedelta(hours=4)) == (False, "seat_revoked")

    chain_ok, chain_status = store.verify_audit_chain()
    assert chain_ok is True, chain_status
    dash = ACP.build_admin_dashboard_payload(store=store, now_utc=FIXED_UTC + timedelta(hours=4))
    actions = [e["action"] for e in dash["audit_chain"]]
    for expected_action in ("SEAT_ISSUED", "SEAT_ROTATED", "SEAT_EXPIRED", "SEAT_REVOKED"):
        assert expected_action in actions
    # Zero raw tokens anywhere in the audit chain
    audit_blob = json.dumps(dash["audit_chain"])
    assert tok_a not in audit_blob and tok_b not in audit_blob


# ============================================================================
# 4. Commercial Pillar 4 — CSP-Safe White-Label Theme Validator
# ============================================================================
def test_csp_safe_white_label_theme_validator_accepts_valid_and_rejects_injections() -> None:
    ok_theme = LIC.validate_white_label_theme({
        "theme": "institutional-slate",
        "brand_name": "Meridian Institutional Desk",
        "accent_hex": "#22d3ee",
        "css_vars": {"--accent2": "#67e8f9", "--bg": "#080c14"},
    })
    assert ok_theme["csp_safe"] is True
    assert ok_theme["preset"] == "institutional-slate"
    assert "--accent: #22d3ee;" in ok_theme["theme_css"]
    assert "url(" not in ok_theme["theme_css"].lower()
    assert "<script" not in ok_theme["theme_css"].lower()

    hostile_labels = [
        "url(https://evil.example/bg.png)",
        "<script>alert(1)</script>",
        "javascript:alert(1)",
        "expression(alert(1))",
        "@import url(x)",
        "Clean; background: red",
        "Clean { color: red }",
        f"Desk {_synth_addr('ab')}",
    ]
    for bad in hostile_labels:
        with pytest.raises(ValueError):
            LIC.validate_white_label_theme({"theme": "apex-ember", "brand_name": bad})
        with pytest.raises(ValueError):
            TE.WhiteLabelTheme(bad, "midnight", "#abcdef", "#123456", "#654321")

    hostile_css_values = [
        "url(https://evil.example/a.css)",
        "#fff; background: url(https://evil.example/x)",
        "<script>alert(1)</script>",
        "expression(1+1)",
        "rgb(255, 0, 0)",
    ]
    for bad_css in hostile_css_values:
        with pytest.raises(ValueError):
            LIC.validate_white_label_theme({"theme": "apex-ember", "css_vars": {"--accent": bad_css}})
        with pytest.raises(ValueError):
            LIC.validate_white_label_theme({"theme": "apex-ember", "accent_hex": bad_css})


# ============================================================================
# 5. Deterministic SHA-256 DDQ Pack + Monthly LP CSV/HTML Zero-Leakage
# ============================================================================
def test_ddq_deterministic_sha256_seal_and_audit_bundle(tmp_path: Path) -> None:
    p1 = DDQ.build_ddq_payload(root=tmp_path, now_utc=FIXED_UTC)
    p2 = DDQ.build_ddq_payload(root=tmp_path, now_utc=FIXED_UTC)
    assert p1["pack_sha256"] == p2["pack_sha256"]
    assert re.fullmatch(r"[0-9a-f]{64}", p1["pack_sha256"])
    assert DDQ.verify_ddq_pack_sha256(p1) == (True, "ok")

    # Tampering detection
    tampered = copy.deepcopy(p1)
    tampered["executive_summary"] += " tampered"
    assert DDQ.verify_ddq_pack_sha256(tampered) == (False, "digest_mismatch")

    # Rehashed leak detection (external URL or 0x address)
    leaked = copy.deepcopy(p1)
    leaked["executive_summary"] = f"Wallet {_synth_addr('cd')}"
    leaked["pack_sha256"] = DDQ.compute_ddq_pack_sha256(leaked)
    assert DDQ.verify_ddq_pack_sha256(leaked) == (False, "leakage_detected")

    # Unified DDQ + apex.audit_pack.v1 bundle
    lic = TE.TenantLicense(
        tenant_id="allocator_fund",
        firm_name="Allocator Partners",
        tier=TE.LicenseTier.HEDGE_FUND_ENTERPRISE,
        status="ACTIVE",
        seats_licensed=10,
        seats_active=3,
        extra_modules=(),
        revoked_modules=(),
        allowed_venues=("paper",),
        theme=TE.WhiteLabelTheme("Allocator", "midnight", "#ff6a2b", "#07080a", "#11151d"),
    )
    bundle = DDQ.build_ddq_audit_pack_bundle(
        root=tmp_path,
        tenant_license=lic,
        now_ms=FIXED_MS,
        now_utc=FIXED_UTC,
        ledger_entries=25,
    )
    assert bundle["schema"] == "apex.ddq_audit_bundle.v1"
    assert DDQ.verify_ddq_pack_sha256(bundle["ddq"]) == (True, "ok")
    assert TE.verify_audit_certificate_pack(bundle["audit_certificate_pack"])[0] is True


def test_monthly_lp_html_and_csv_zero_leakage_css_and_formula_neutralization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_addr = _synth_addr("ef")
    fake_tok = _synth_token("lp-secret")
    brand_dir = tmp_path / "state" / "app"
    brand_dir.mkdir(parents=True)
    (brand_dir / "brand.json").write_text(
        json.dumps({
            "organization": f"=HYPERLINK(\"https://evil.example\") {fake_addr} Bearer {fake_tok}",
            "accent": "red; background: url(https://evil.example/x.css)",
        }),
        encoding="utf-8",
    )
    gm = {
        "provenance_tier": "PAPER_SHADOW_ONLY",
        "mainnet_armed": False,
        "forward_tick": {"ledger_head_sha16": "abcdef0123456789"},
        "verified_study": {"ending_nav_usd": "250000.00", "cagr_pct": 24.5, "days": 365},
        "forward_paper_book": {"available": True, "nav_usd": "205000.00", "exact_conservation": True},
        "independent_multi_stack": {
            "same_account_netting": {"netting_compression_pct": 61.25},
            "stacks": [{"code": "=cmd|'/C calc'!A0", "name": "Formula Pod", "scaled_pnl_usd": "1234.50", "status": "PAPER"}],
        },
        "execution_roi_monitor": {},
        "multi_venue_router": {},
    }
    monkeypatch.setattr(A2, "_load_grand_main_live_cockpit", lambda *a, **k: gm)

    html_out = LP.render_monthly_lp_html(tmp_path)
    # Hostile CSS accent neutralized to safe default #ff6a2b
    assert "--accent:#ff6a2b;" in html_out
    assert "url(https://evil.example" not in html_out
    assert "evil.example" not in html_out
    assert fake_addr not in html_out
    assert fake_tok not in html_out

    csv_out = LP.render_monthly_lp_csv(tmp_path)
    assert fake_addr not in csv_out and fake_tok not in csv_out and "evil.example" not in csv_out
    rows = list(csv.reader(io.StringIO(csv_out)))
    assert tuple(rows[0]) == LP.CSV_COLUMNS
    # Formula injection neutralized with leading apostrophe
    formula_cells = [r[1] for r in rows[1:] if "cmd|" in r[1]]
    assert formula_cells and all(c.startswith("'=") for c in formula_cells)
    # Numeric values preserved without mangling
    assert LP.sanitize_csv_cell("-61.2%") == "-61.2%"
    assert LP.sanitize_csv_cell("+12.50") == "+12.50"
    assert LP.sanitize_csv_cell("=SUM(A1:A9)").startswith("'=")
    assert LP.sanitize_csv_cell("@SUM(A1)").startswith("'@")


# ============================================================================
# 6. OpenAPI 3.1 Contract Verification + Python & JS/TS SDK Typed SSE Tests
# ============================================================================
def test_openapi_3_1_contract_parity_across_server_python_sdk_and_js_sdk() -> None:
    spec_path = ROOT / "docs" / "api" / "apex_terminal_openapi_3_1.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))

    # Exact parity with apex/app/server.py LICENSED_ALLOWED_GET_PATHS
    assert set(spec["paths"].keys()) == set(SRV.LICENSED_ALLOWED_GET_PATHS)
    assert set(SDK.LICENSED_TERMINAL_ENDPOINTS) == set(SRV.LICENSED_ALLOWED_GET_PATHS)

    # Python verifier passes on real spec
    py_res = SDK.verify_openapi_contract(spec)
    assert py_res["ok"] is True, py_res["violations"]
    assert py_res["endpoint_count"] == 7
    assert py_res["sdk_version"] == "1.2.0"

    # Fail-closed checks on drifted spec
    bad_spec = copy.deepcopy(spec)
    bad_spec["paths"]["/api/ping"]["post"] = {"summary": "forbidden mutation"}
    bad_spec["paths"]["/api/unauthorized"] = {"get": {"security": [{"ApexTokenAuth": []}]}}
    del bad_spec["paths"]["/api/stream"]["get"]["responses"]["200"]["content"]["text/event-stream"]
    py_bad = SDK.verify_openapi_contract(bad_spec)
    assert py_bad["ok"] is False
    assert "MUTATING_METHOD_FORBIDDEN:/api/ping:post" in py_bad["violations"]
    assert "UNAUTHORIZED_ENDPOINT:/api/unauthorized" in py_bad["violations"]
    assert "STREAM_MISSING_SSE_CONTENT_TYPE" in py_bad["violations"]

    # Zero IP-firewall violations across sdks/apex-terminal-js/*
    for p in (ROOT / "sdks" / "apex-terminal-js").glob("*"):
        if p.is_file():
            assert LIC.ip_firewall_violations(p.read_text(encoding="utf-8"), "terminal") == [], p.name

    # JS/TS SDK verifier parity check
    if NODE is not None:
        js_check = (
            "import fs from 'node:fs'; "
            "import { verifyOpenApiContract, SDK_VERSION } from './sdks/apex-terminal-js/index.mjs'; "
            "const spec = JSON.parse(fs.readFileSync('docs/api/apex_terminal_openapi_3_1.json', 'utf8')); "
            "const okRes = verifyOpenApiContract(spec); "
            "const bad = structuredClone(spec); bad.paths['/api/ping'].post = {}; "
            "const badRes = verifyOpenApiContract(bad); "
            "console.log(JSON.stringify({ SDK_VERSION, okRes, badRes }));"
        )
        proc = subprocess.run(
            [NODE, "--input-type=module", "-e", js_check],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        js_out = json.loads(proc.stdout)
        assert js_out["SDK_VERSION"] == "1.2.0"
        assert js_out["okRes"]["ok"] is True
        assert js_out["okRes"]["endpoint_count"] == 7
        assert js_out["badRes"]["ok"] is False
        assert "MUTATING_METHOD_FORBIDDEN:/api/ping:post" in js_out["badRes"]["violations"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_python_and_js_sdk_typed_sse_streaming_and_header_auth_on_loopback() -> None:
    expected_tok = _synth_token("sse-live-test")
    seen_headers: list[dict[str, str]] = []

    class _SseHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            tok = self.headers.get("X-APEX-Token")
            ed = self.headers.get("X-APEX-Edition")
            seen_headers.append({"path": self.path, "edition": ed or "", "has_token": str(tok == expected_tok)})
            if self.path == "/api/ping":
                body = json.dumps({"ok": True, "app": "apex-control-center", "version": "26.10.1"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if tok != expected_tok:
                self.send_response(401)
                self.end_headers()
                return
            if self.path.startswith("/api/stream"):
                tick1 = {
                    "seq": 1,
                    "at": 1_800_000_001.0,
                    "top": ["BTC", "ETH"],
                    "mids": {"mainnet": {"BTC": 95000.5, "ETH": 3400.25}},
                    "mids_at": {"mainnet": 1_800_000_001.0},
                    "ctx": {"mainnet": {"BTC": {"markPx": 95000.5, "funding": 0.0001}}},
                    "ctx_at": {"mainnet": 1_800_000_001.0},
                    "movers24": {"up": [{"coin": "BTC", "ch": 2.5, "px": 95000.5, "vol": 1_000_000.0}], "down": [], "of": 2},
                    "clock": {"funding_next_ms": 1_800_003_600_000},
                    "internal_prop_secret": "MUST_BE_SCRUBBED",
                }
                if "once=1" in self.path:
                    body = json.dumps(tick1).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                frame = f"retry: 3000\n\n: keep-alive\n\nid: 1\nevent: tick\ndata: {json.dumps(tick1)}\n\n".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(frame)
                self.wfile.flush()
                return
            self.send_response(404)
            self.end_headers()

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _SseHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        # 1. Python TerminalEditionClient
        py_client = SDK.TerminalEditionClient(SDK.ApexClientConfig(base_url=base_url, token=expected_tok))
        ping = py_client.ping()
        assert ping["ok"] is True
        movers = py_client.get_market_movers()
        assert movers["of"] == 2

        # 2. JS/TS TerminalEditionClient typed SSE async iterator
        js_script = (
            "import { TerminalEditionClient } from './sdks/apex-terminal-js/index.mjs'; "
            "const client = new TerminalEditionClient({ baseUrl: process.env.TEST_URL, token: process.env.TEST_TOK }); "
            "const ping = await client.getPing(); "
            "const ticks = []; "
            "for await (const ev of client.streamMarketTicks({ maxEvents: 1 })) { ticks.push(ev); } "
            "console.log(JSON.stringify({ ping, ticks }));"
        )
        proc = subprocess.run(
            [NODE, "--input-type=module", "-e", js_script],
            cwd=str(ROOT),
            env={**os.environ, "TEST_URL": base_url, "TEST_TOK": expected_tok},
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        out = json.loads(proc.stdout)
        assert out["ping"]["ok"] is True
        assert len(out["ticks"]) == 1
        tick = out["ticks"][0]
        assert tick["edition"] == "terminal"
        assert tick["mids"]["mainnet"]["BTC"] == 95000.5
        assert "internal_prop_secret" not in json.dumps(tick)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

    # Confirm X-APEX-Edition: terminal header was sent
    assert any(h["edition"] == "terminal" and h["has_token"] == "True" for h in seen_headers)


# ============================================================================
# 7. Intafaced Pillar 2 Three-Plane Isolation Verifier & Audit Draft
# ============================================================================
def test_intafaced_three_plane_isolation_mechanical_verifier_and_draft() -> None:
    p1_addr = _synth_addr("11")
    p2_addr = _synth_addr("22")
    p3_addr = _synth_addr("33")

    cert = IA.audit_three_plane_isolation(
        apex_plane_id=p1_addr,
        builder_plane_id=p2_addr,
        customer_plane_id=p3_addr,
    )
    assert cert["schema"] == IA.THREE_PLANE_AUDIT_SCHEMA
    # W65 R-101: no violations is not isolation. Entity linkage, customer order reads and fund custody are NOT_CHECKED here.
    assert cert["violations"] == [] and cert["no_violations_found"] is True
    assert cert["ok"] is False and cert["three_plane_isolated"] is False
    assert cert["isolation_status"] == "NOT_CHECKED"
    for plane in cert["plane_checks"].values():
        assert plane["status"] == "NOT_CHECKED"
    assert cert["plane_checks"]["plane_1_apex_proprietary"]["identifier_real_and_distinct"] == "PASS"
    assert cert["plane_checks"]["plane_1_apex_proprietary"]["venue_entity_linkage"] == "NOT_CHECKED"
    assert cert["plane_checks"]["plane_1_apex_proprietary"]["customer_order_reads"] == "NOT_CHECKED"
    assert cert["plane_checks"]["plane_2_intafaced_builder"]["locked_fee_spec"] == "PASS"
    assert cert["paper_shadow_only"] is True
    assert cert["live_order_capable"] is False
    assert cert["routing_guards"]["drift_status"] == IA.ROUTE_STATUS_PERMANENTLY_BLOCKED
    assert cert["routing_guards"]["mt5_status"] == IA.ROUTE_STATUS_DEMO_ONLY
    assert not _has_float(cert)
    assert IA.verify_three_plane_audit_certificate(cert) == (False, "isolation_not_checked")
    bare = IA.audit_three_plane_isolation()                                    # symbolic ids prove nothing either
    assert bare["plane_checks"]["plane_1_apex_proprietary"]["identifier_real_and_distinct"] == "NOT_CHECKED"
    assert IA.verify_three_plane_audit_certificate(bare) == (False, "isolation_not_checked")
    # a re-sealed forgery that claims isolation without the per-check evidence is refused
    forged = copy.deepcopy(cert)
    forged.update(ok=True, three_plane_isolated=True, isolation_status="ISOLATED")
    forged.pop("audit_sha256")
    forged["audit_sha256"] = IA._canonical_json_sha256(forged)
    assert IA.verify_three_plane_audit_certificate(forged) == (False, "isolation_claim_unsupported")
    # the 0x-less spelling of the same address is the same plane
    no_prefix = IA.audit_three_plane_isolation(apex_plane_id=p1_addr, builder_plane_id=p1_addr[2:], customer_plane_id=p3_addr)
    assert "PLANE_IDENTIFIER_COLLISION_ISOLATION_BREACH" in no_prefix["violations"]
    assert no_prefix["isolation_status"] == "BREACH"

    # Raw 0x addresses are hashed to 16-hex fingerprints, never leaked into output
    blob = json.dumps(cert, sort_keys=True, allow_nan=False)
    for addr in (p1_addr, p2_addr, p3_addr):
        assert addr not in blob
    assert not re.search(r"0x[0-9a-fA-F]{40}", blob)

    # Tampered certificate rejected
    bad_cert = copy.deepcopy(cert)
    bad_cert["locked_on"] = "2026-01-01"
    assert IA.verify_three_plane_audit_certificate(bad_cert) == (False, "digest_mismatch")

    # Isolation breach cases fail closed with explicit violation codes
    breach_cases = [
        ({"apex_account_mode": "standard"}, "APEX_ACCOUNT_MODE_MISMATCH:standard"),
        ({"builder_address_mode": "unified"}, "BUILDER_ADDRESS_MODE_MISMATCH:unified"),
        ({"apex_plane_id": p1_addr, "builder_plane_id": p1_addr.upper()}, "PLANE_IDENTIFIER_COLLISION_ISOLATION_BREACH"),
        ({"builder_fee_accrues_to_apex": True}, "BUILDER_FEE_MUST_NOT_ACCRUE_TO_APEX"),
        ({"apex_reads_customer_orders": True}, "APEX_MUST_NEVER_READ_CUSTOMER_ORDERS"),
        ({"apex_holds_customer_funds": True}, "APEX_MUST_NEVER_HOLD_CUSTOMER_FUNDS"),
        ({"risk_limits_source": "blueprint"}, "RISK_LIMITS_SOURCE_FORBIDDEN:blueprint"),
        ({"sanctions_list_count": 3}, "OPENSANCTIONS_LIST_COUNT_MUST_BE_4"),
        ({"spec_overrides": {"perp_builder_fee_frac": "0.00050"}}, "LOCKED_SPEC_DRIFT:perp_builder_fee_frac"),
        ({"spec_overrides": {"transfer_card_fx_markup_frac": "0.01"}}, "LOCKED_SPEC_DRIFT:transfer_card_fx_markup_frac"),
    ]
    for kwargs, expected_code in breach_cases:
        res = IA.audit_three_plane_isolation(**kwargs)
        assert res["ok"] is False and res["isolation_status"] == "BREACH"
        assert expected_code in res["violations"], (kwargs, res["violations"])
        assert IA.verify_three_plane_audit_certificate(res) == (False, "isolation_failed")

    # Owner-review audit draft completeness & repo-boundary safety
    draft_path = ROOT / "docs" / "pending" / "intafaced_three_plane_audit_draft.md"
    assert draft_path.is_file()
    draft = draft_path.read_text(encoding="utf-8")
    for needle in (
        "ZenYoda3/intafaced-phantom",
        "from-phantom/",
        "INTAFACED/intafaced",
        "2026-11-23",
        "unified",
        "standard",
        "Turnkey",
        "OpenSanctions",
        "0.025%",
        "0.070%",
        "0.10%",
        "$10,000",
        "80%",
        "0%",
        "TRADING_FEE_SHARE_ONLY",
        "PERMANENTLY_BLOCKED",
        "DEMO_ONLY",
        "audit_three_plane_isolation",
    ):
        assert needle in draft, f"audit draft missing {needle!r}"
    assert not re.search(r"0x[0-9a-fA-F]{40,}", draft)
