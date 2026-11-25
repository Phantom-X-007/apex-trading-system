"""Only the explicit owner role sees owner-only cockpit data; the owner's launch hub leaves missing numbers empty."""
from __future__ import annotations

import json

import pytest

from apex.app import apex2_data as A2


# ------------------------------------------------------------------------------------------------ roles fail closed
@pytest.mark.parametrize("role,owner", [("owner", True), ("OWNER", True), (" owner ", True), ("viewer", False), ("lp", False),
                                         ("", False), (None, False), ("admin", False), ("owner2", False), ("superuser", False), (1, False)])
def test_only_the_explicit_owner_role_is_owner(role, owner):
    assert A2._is_owner_role(role) is owner


@pytest.fixture
def quiet_suites(monkeypatch):
    monkeypatch.setattr(A2, "_build_flashloan_mev_suite", lambda *a, **k: {"available": False, "live_order_capable": False})
    monkeypatch.setattr(A2, "_load_total_system_12pillar_suite", lambda *a, **k: {"available": False, "live_order_capable": False})


@pytest.mark.parametrize("role", ["", None, "admin", "Owner2", "superuser"])
def test_unknown_roles_get_the_viewer_cockpit(tmp_path, quiet_suites, role):
    cfg = tmp_path / "state" / "mainnet" / "config.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"cap_usd": 30000}), encoding="utf-8")
    owner = A2._load_grand_main_live_cockpit(tmp_path, role="owner", total_system_wait_s=0.0)
    assert owner["owner_mainnet_cap_usd"] == 30000.0 and "live_launch_hub" in owner
    other = A2._load_grand_main_live_cockpit(tmp_path, role=role, total_system_wait_s=0.0)
    for k in ("owner_mainnet_cap_usd", "live_launch_hub", "internal_prop_lab", "live_edge_book", "max_profit_blueprint"):
        assert k not in other, k
    A2._cache.clear()
    assert A2.cockpit(tmp_path, role=role, ttl_s=0.0, total_system_wait_s=0.0)["role"] == "viewer"


def test_launch_hub_leaves_missing_numbers_empty(tmp_path, quiet_suites):
    hub = A2._load_grand_main_live_cockpit(tmp_path, role="owner", total_system_wait_s=0.0)["live_launch_hub"]
    sec, mev, eng = hub["security_and_readiness"], hub["live_mev_telemetry"], hub["live_engines_snapshot"]
    assert sec["mainnet_cap_usd"] is None and sec["est_deploy_gas_usd"] is None   # were $5,000 and $0.013
    assert mev["hyperevm_gas_gwei"] is None and mev["solana_jito_p50_usd"] is None and mev["solana_jito_p95_usd"] is None
    assert eng["testnet_gear"] is None
