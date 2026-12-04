import json
import subprocess
import sys
from collections import UserList
from dataclasses import replace
from decimal import Decimal, localcontext
from hashlib import sha256
from pathlib import Path

import pytest

from apex.app import tenant_entitlements as ent


NOW = 1_800_000_000_000
ADDRESS = "0x1234" + "a" * 32 + "abcd"
FULL_DIGEST = "fedcba987654" + "a" * 52
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "export_audit_pack.py"


def license_for(**changes):
    return replace(
        ent.TenantLicense(
            tenant_id="sample_fund",
            firm_name="Sample Fund",
            tier=ent.LicenseTier.HEDGE_FUND_ENTERPRISE,
            status="ACTIVE",
            seats_licensed=3,
            seats_active=2,
            extra_modules=(),
            revoked_modules=(),
            allowed_venues=("paper",),
            theme=ent.WhiteLabelTheme("Sample", "midnight", "#abcdef", "#123456", "#654321"),
        ),
        **changes,
    )


@pytest.mark.parametrize(
    "tier,seats,monthly,annual,modules",
    [
        ("PRO_TRADER", 3, "2500.00", "30000.00", 4),
        ("PROP_DESK", 15, "7500.00", "90000.00", 9),
        ("HEDGE_FUND_ENTERPRISE", 50, "15000.00", "180000.00", 14),
        ("EXCHANGE_WHITE_LABEL", 200, "25000.00", "300000.00", 14),
    ],
)
def test_tier_billing_and_seat_caps(tier, seats, monthly, annual, modules):
    license = license_for(tier=tier, seats_licensed=seats)
    bill = ent.compute_tenant_billing(license)
    assert bill["mrr_usd"] == Decimal(monthly)
    assert bill["arr_usd"] == Decimal(annual)
    assert len(ent.build_audit_certificate_pack(license, NOW, security_audit_passed=True)["entitled_modules"]) == modules
    with pytest.raises(ValueError, match="seats_licensed"):
        replace(license, seats_licensed=seats + 1)


@pytest.mark.parametrize("status", ["TRIAL", "SUSPENDED", "REVOKED"])
def test_nonbillable_statuses(status):
    bill = ent.compute_tenant_billing(license_for(status=status, monthly_price_override_usd="12.345"))
    assert bill == {"mrr_usd": Decimal("0.00"), "arr_usd": Decimal("0.00"), "seat_utilization_pct": Decimal("66.67")}


def test_billing_remains_exact_under_caller_decimal_context():
    license = license_for(monthly_price_override_usd="12345.67890123")
    other = license_for(tenant_id="other_fund", monthly_price_override_usd="0.00000001")
    with localcontext(prec=3):
        assert ent.compute_tenant_billing(license)["arr_usd"] == Decimal("148148.14681476")
        snapshot = ent.build_viewer_snapshot([license, other], NOW)
        assert snapshot["total_mrr_usd"] == "12345.67890124"
        assert snapshot["total_arr_usd"] == "148148.14681488"


@pytest.mark.parametrize("bad", [True, -1, "-0.01", Decimal("NaN"), Decimal("sNaN"), "Infinity", float("inf"), float("nan")])
def test_nonfinite_bool_and_negative_money_denied(bad):
    with pytest.raises(ValueError, match="monthly_price_override_usd"):
        license_for(monthly_price_override_usd=bad)


@pytest.mark.parametrize("field", ["seats_active", "seats_licensed", "expires_ms"])
def test_booleans_are_not_counts_or_timestamps(field):
    with pytest.raises(ValueError, match=field):
        license_for(**{field: True})
    assert not ent.check_entitlement(license_for(), "OWNER", "terminal_core", True).allowed


@pytest.mark.parametrize("role", ["VIEWER", "LICENSED_TENANT_ADMIN", "LICENSED_PRO_TRADER"])
def test_prop_modules_always_return_owner_only_403_for_licensees(role):
    for module_id in ent.OWNER_ONLY_MODULES:
        decision = ent.check_entitlement(license_for(), role, module_id, NOW)
        assert (decision.allowed, decision.reason) == (False, "owner_only_403")
        assert (decision.tenant_id, decision.role, decision.module_id) == ("sample_fund", role, module_id)


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"status": "SUSPENDED"}, "license_inactive"),
        ({"status": "REVOKED"}, "license_inactive"),
        ({"expires_ms": NOW - 1}, "license_expired"),
        ({"seats_active": 4}, "seat_limit_exceeded"),
        ({"revoked_modules": ("terminal_core",)}, "module_not_entitled"),
    ],
)
def test_license_gates_deny_even_privileged_tenant_roles(changes, reason):
    decision = ent.check_entitlement(license_for(**changes), "OWNER", "terminal_core", NOW)
    assert (decision.allowed, decision.reason) == (False, reason)


def test_readonly_roles_expiry_boundary_and_overrides():
    license = license_for(
        tier="PRO_TRADER", status="TRIAL", expires_ms=NOW,
        extra_modules=("terminal_core", "portfolio_crossing_router"), revoked_modules=("terminal_core",),
    )
    check = lambda role, module: ent.check_entitlement(license, role, module, NOW).allowed
    assert check("VIEWER", "sim_studio_sor")
    assert not check("VIEWER", "terminal_core")
    assert not check("OWNER", "apex_prop_mainnet")
    assert not check("UNRECOGNIZED", "sim_studio_sor")
    for module in ("white_label_studio", "multi_venue_oms_spine", "portfolio_crossing_router"):
        assert not ent.check_entitlement(license_for(), "VIEWER", module, NOW).allowed
        assert ent.check_entitlement(license_for(), "LICENSED_TENANT_ADMIN", module, NOW).allowed
    assert check("LICENSED_PRO_TRADER", "portfolio_crossing_router")


@pytest.mark.parametrize("tenant_id", ["../secret", "ok/secret", "ok\\secret", "a..b", "HasCaps", "has space", "ab", "con"])
def test_state_and_license_reject_unsafe_tenant_ids(tmp_path, tenant_id):
    with pytest.raises(ValueError, match="tenant_id"):
        license_for(tenant_id=tenant_id)
    with pytest.raises(ValueError, match="tenant_id"):
        ent.tenant_state_dir(tmp_path, tenant_id)


def test_state_paths_do_not_alias_another_tenant(tmp_path):
    root = tmp_path / "state"
    tenants = root / "tenants"
    tenants.mkdir(parents=True)
    assert ent.tenant_state_dir(root, "sample_fund") == tenants.resolve() / "sample_fund"
    other = tenants / "other_fund"
    other.mkdir()
    alias = tenants / "sample_fund"
    try:
        alias.symlink_to(other, target_is_directory=True)
    except OSError:
        if sys.platform != "win32":
            raise
        subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(alias), str(other)], check=True, capture_output=True)
    with pytest.raises(ent.TenantIsolationError):
        ent.tenant_state_dir(root, "sample_fund")


@pytest.mark.parametrize("label", ["<script>", "https://host", "HTTP://host", "JaVaScRiPt:alert(1)", "data:text/html,", "url(//host)", "//host"])
def test_theme_rejects_markup_and_external_references(label):
    theme = license_for().theme
    with pytest.raises(ValueError):
        replace(theme, brand_name=label)
    with pytest.raises(ValueError):
        replace(theme, theme_preset=label)


@pytest.mark.parametrize("field", ["accent_hex", "bg_hex", "surface_hex"])
def test_theme_requires_six_digit_hex_colors(field):
    with pytest.raises(ValueError):
        replace(license_for().theme, **{field: "#123; color:red"})
    assert replace(license_for().theme, brand_name="  Sample  ").brand_name == "Sample"


@pytest.mark.parametrize("module", ["apex_mev_keys", "unregistered"])
def test_extra_modules_cannot_smuggle_unauthorized_capabilities(module):
    with pytest.raises(ent.TenantIsolationError):
        ent.assert_tenant_isolation(license_for(extra_modules=(module,)))


@pytest.mark.parametrize("key", ["private_key", "privkey", "secret", "seed", "mnemonic", "api_secret", "mev_key", "mainnet_armed", "customer_orders", "customer_funds", "PrivateKey"])
def test_nested_secret_error_exposes_only_key_path(key):
    with pytest.raises(ent.TenantIsolationError) as raised:
        ent.assert_tenant_isolation(license_for(), {"proofs": [{key: "must-never-appear"}]})
    assert str(raised.value) == f"$.proofs[0].{key}"


def test_external_audit_pack_redacts_evidence_and_masks_addresses():
    license = license_for(firm_name=f"Fund {ADDRESS} ops@example.test")
    assert ent.mask_addresses(f"Fund {ADDRESS}") == "Fund 0x1234\u2026abcd"
    pack = ent.build_audit_certificate_pack(
        license, NOW, security_audit_passed=True, ledger_entries=12, data_catalog_sha12=FULL_DIGEST,
        causality_proofs=[{"passed": True, "prefix_sha256": FULL_DIGEST, "source_path": "C:/host/source"}],
        three_plane_isolated=True,                                     # W62 A10: attested explicitly, never by default
    )
    assert pack["schema"] == "apex.audit_pack.v1"
    assert pack["owner_only_isolated"] is True
    assert pack["compliance_verdict"] == "VERIFIED"
    assert pack["data_catalog_sha12"] == "fedcba987654"
    assert pack["causality_proofs"] == [{"passed": True, "sha12": "fedcba987654"}]
    assert pack["ledger_entries"] == "12"
    assert pack["billing"]["mrr_usd"] == "15000.00"
    assert pack["entitled_modules"] == sorted(pack["entitled_modules"])
    assert all(value not in json.dumps(pack) for value in (FULL_DIGEST, ADDRESS, "source_path", "C:/host/source", "ops@example.test"))
    assert ent.verify_audit_certificate_pack(json.loads(json.dumps(pack)))[0]
    assert not ent.verify_audit_certificate_pack({**pack, "ledger_entries": "13"})[0]
    assert not ent.verify_audit_certificate_pack({**pack, "schema": "unexpected"})[0]


def test_rehashed_pack_with_forbidden_data_is_rejected():
    pack = ent.build_audit_certificate_pack(license_for(), NOW, security_audit_passed=True)
    pack.pop("pack_sha256")
    pack["causality_proofs"] = [{"passed": True, "private_key": "never-render-this"}]
    pack["pack_sha256"] = sha256(json.dumps(pack, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    valid, reason = ent.verify_audit_certificate_pack(pack)
    assert not valid
    assert "never-render-this" not in reason


@pytest.mark.parametrize("mutation", [
    {"firm_name": "C:/host/data"},
    {"raw_digest": FULL_DIGEST},
    {"entitled_modules": ["apex_prop_mainnet"]},
    {"causality_proofs": [{"passed": True, "sha12": FULL_DIGEST}]},
    {"ledger_chain_ok": False},
])
def test_rehashed_pack_with_invalid_schema_or_verdict_is_rejected(mutation):
    pack = ent.build_audit_certificate_pack(license_for(), NOW, security_audit_passed=True, three_plane_isolated=True)
    pack.pop("pack_sha256")
    pack.update(mutation)
    pack["pack_sha256"] = sha256(json.dumps(pack, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert not ent.verify_audit_certificate_pack(pack)[0]


def test_proof_sequence_cannot_bypass_nested_key_checks():
    proofs = UserList([{"passed": True, "private_key": "never-render-this"}])
    with pytest.raises(ent.TenantIsolationError) as raised:
        ent.build_audit_certificate_pack(license_for(), NOW, security_audit_passed=True, causality_proofs=proofs)
    assert str(raised.value) == "$[0].private_key"


@pytest.mark.parametrize("changes", [
    {"security_audit_passed": False}, {"ledger_chain_ok": False}, {"three_plane_isolated": False},
    {"causality_proofs": [{"passed": False}]}, {"causality_proofs": [{"passed": 1}]},
    {"causality_proofs": [{}]},
])
def test_audit_marks_failing_evidence(changes):
    pack = ent.build_audit_certificate_pack(license_for(), NOW, **({"security_audit_passed": True} | changes))
    assert pack["compliance_verdict"] == "ATTENTION_REQUIRED"
    assert ent.verify_audit_certificate_pack(pack)[0]


def test_viewer_snapshot_is_deterministic_and_privacy_safe():
    licenses = [license_for(firm_name=f"Fund {ADDRESS} ops@example.test"),
                license_for(tenant_id="trial_fund", status="TRIAL"),
                license_for(tenant_id="suspend_fund", status="SUSPENDED")]
    snapshot = ent.build_viewer_snapshot(licenses, NOW)
    assert snapshot == ent.build_viewer_snapshot(reversed(licenses), NOW)
    assert snapshot["schema"] == "apex.tenant_entitlements.v1"
    assert [snapshot[k] for k in ("active_tenants", "trial_tenants", "suspended_tenants")] == [1, 1, 1]
    assert snapshot["total_mrr_usd"] == "15000.00"
    assert snapshot["total_arr_usd"] == "180000.00"
    assert snapshot["module_adoption"]["terminal_core"] == 2
    assert snapshot["module_adoption"]["white_label_studio"] == 2
    assert "white_label_studio" not in snapshot["tenants"][0]["entitled_modules"]
    assert len(snapshot["snapshot_sha256"]) == 64
    assert ADDRESS not in json.dumps(snapshot) and "@example.test" not in json.dumps(snapshot)
    with pytest.raises(ValueError, match="duplicate tenant_id"):
        ent.build_viewer_snapshot([licenses[0], licenses[0]], NOW)


def run_export(workdir, *flags):
    return subprocess.run([sys.executable, "-X", "specialize=0", str(SCRIPT), "--now-ms", str(NOW), *flags],
                          cwd=workdir, text=True, capture_output=True)


def test_cli_exports_default_snapshot_and_optional_pack_atomically(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    snapshot_path = state / "tenant_entitlements_snapshot.json"
    snapshot_path.write_text("old snapshot")
    result = run_export(tmp_path, "--tenant", "sample_fund", "--audit-pack-out", "pack.json")
    assert result.returncode == 0, result.stderr
    assert len(json.loads(snapshot_path.read_text(encoding="utf-8"))["tenants"]) == 4
    pack = json.loads((tmp_path / "pack.json").read_text(encoding="utf-8"))
    assert pack["tenant_id"] == "sample_fund"
    assert pack["compliance_verdict"] == "ATTENTION_REQUIRED"
    assert ent.verify_audit_certificate_pack(pack)[0]
    assert list(state.iterdir()) == [snapshot_path]
    assert {p.name for p in tmp_path.iterdir()} == {"state", "pack.json"}


def test_cli_reads_tenant_json_and_leaves_previous_output_on_bad_input(tmp_path):
    source = tmp_path / "tenants.json"
    row = {"tenant_id": "custom_fund", "firm_name": "Custom Fund", "tier": "PRO_TRADER", "status": "ACTIVE",
           "seats_licensed": 3, "seats_active": 1, "theme": {"brand_name": "Custom", "theme_preset": "midnight",
           "accent_hex": "#abcdef", "bg_hex": "#123456", "surface_hex": "#654321"}}
    source.write_text(json.dumps([row]).replace(
        '"status": "ACTIVE"', '"status": "ACTIVE", "monthly_price_override_usd": 12.12345678901234567890',
    ))
    result = run_export(tmp_path, "--tenants-json", str(source))
    assert result.returncode == 0, result.stderr
    target = tmp_path / "state" / "tenant_entitlements_snapshot.json"
    previous = target.read_bytes()
    assert json.loads(previous)["total_mrr_usd"] == "12.12345678901234567890"
    row["private_key"] = "never-render-this"
    source.write_text(json.dumps([row]))
    result = run_export(tmp_path, "--tenants-json", str(source))
    assert result.returncode != 0 and "never-render-this" not in result.stderr
    assert target.read_bytes() == previous


def test_cli_failed_replace_removes_sibling_temp_file(tmp_path):
    destination = tmp_path / "existing_directory"
    destination.mkdir()
    result = run_export(tmp_path, "--tenant", "sample_fund", "--audit-pack-out", destination.name)
    assert result.returncode != 0
    assert destination.is_dir()
    assert {p.name for p in tmp_path.iterdir()} == {"state", destination.name}
