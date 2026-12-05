"""Wave 62 A10 (Lane A): isolation guard is an allowlist run at construction; isolation attestations default False / `is True`."""
from __future__ import annotations

import pytest

from apex.app import data as app_data
from apex.app import tenant_entitlements as ent
from apex.desk import intafaced_adapter as ia
from apex.desk import intafaced_mm_engine as mm
from tests.test_tenant_entitlements import NOW, license_for

APEX = "0x" + "aa" * 20
BUILDER = "0x" + "bb" * 20


def test_allowlist_accepts_mm_inputs_and_symbol_keyed_maps():
    payload = {"symbol": "BTC", "mid": "100", "inventory_units": "1", "own_fills": [{"side": "buy", "qty": "1", "price": "99",
               "ts_ms": 1}], "mark_prices": {"BTC": "100", "ETH": "3000"}, "public_trades": [{"price": "1", "size": "2",
               "aggressor_side": "sell", "ts_ms": 2}], "cloid": "ifx-0"}
    ev = mm.verify_three_plane_isolation(APEX, BUILDER, payload=payload)
    assert ev["isolated"] is False and ev["input_guard"] == "ALLOWLIST"          # W65 R-101: screened, not certified
    assert ev["customer_order_inputs"] == 0 and ev["checks"]["payload_key_allowlist"] == "PASS"


@pytest.mark.parametrize("payload", [
    {"flow_by_account": {"acct1": 1}},                 # unknown name: no customer token, still refused
    {"own_fills": [{"side": "buy", "account": "u1"}]},  # unknown nested key
    {"mark_prices": {"BTC": {"nested": 1}}, "x": 1},
    {1: "non-string key"},
])
def test_allowlist_refuses_unknown_keys(payload):
    with pytest.raises(mm.ThreePlaneIsolationError, match="allowlist"):
        mm.verify_three_plane_isolation(APEX, BUILDER, payload=payload)


def test_denylist_still_wins_with_its_message():
    with pytest.raises(mm.ThreePlaneIsolationError, match="customer-order"):
        mm.verify_three_plane_isolation(APEX, BUILDER, payload={"mark_prices": {"customer_orders": 1}})


def test_house_mm_verifies_isolation_at_construction():
    house = ia.IntafacedHouseMM()
    assert house.isolation_evidence["isolated"] is False and house.isolation_evidence["real_addresses_verified"] is False
    assert house.isolation_evidence["real_addresses_supplied"] is False
    real = ia.IntafacedHouseMM(apex_mm_account=APEX, intafaced_builder_address=BUILDER)
    # W65 R-101: real addresses are supplied and string-compared, but entity linkage is not read here, so never "verified"
    assert real.isolation_evidence["real_addresses_supplied"] is True
    assert real.isolation_evidence["real_addresses_verified"] is False and real.isolation_evidence["status"] == "NOT_CHECKED"
    with pytest.raises(mm.ThreePlaneIsolationError):
        ia.IntafacedHouseMM(apex_mm_account=APEX, intafaced_builder_address=APEX.upper().replace("0X", "0x"))
    with pytest.raises(mm.ThreePlaneIsolationError):
        ia.IntafacedHouseMM(apex_mm_account=APEX, intafaced_builder_address=BUILDER, builder_address_mode="unified")
    with pytest.raises(ValueError):
        ia.IntafacedHouseMM(apex_mm_account=APEX)


def test_audit_pack_does_not_attest_isolation_by_default():
    pack = ent.build_audit_certificate_pack(license_for(), NOW, security_audit_passed=True)
    assert pack["three_plane_isolated"] is False and pack["compliance_verdict"] == "ATTENTION_REQUIRED"
    ok = ent.build_audit_certificate_pack(license_for(), NOW, security_audit_passed=True, three_plane_isolated=True)
    assert ok["compliance_verdict"] == "VERIFIED"


def test_ddq_bundle_default_is_not_isolated():
    import inspect

    from apex.app import ddq_packager as ddq
    assert inspect.signature(ddq.build_ddq_audit_pack_bundle).parameters["three_plane_isolated"].default is False
    assert inspect.signature(ent.build_audit_certificate_pack).parameters["three_plane_isolated"].default is False


def test_terminal_card_requires_affirmative_isolation():
    src = __import__("inspect").getsource(app_data)
    assert 'three_plane_isolated = (breaches_n == 0) and (iso_raw is True)' in src
    assert "iso_raw is not False" not in src


def test_compliance_snapshot_attests_isolation_only_when_checked_and_clean(tmp_path):
    import json

    from apex import compliance_surveillance as comp
    out = tmp_path / "comp.json"
    assert comp.main(["--offline-sample", "--out", str(out)]) == 0
    snap = json.loads(out.read_text(encoding="utf-8"))
    breaches = snap["summary"]["three_plane_breaches"]
    assert snap["three_plane_isolated"] is (breaches == 0) and comp.verify_compliance_snapshot(snap)
