"""Wave 38-B (Lane A): the pre-account readiness split across the three go-live engines.

Three false blockers kept readiness below 100 percent although the engineering was done:

1. The preflight and the funding verifier read the config's retired runner instead of the active testnet copy that
   ``state/testnet/runner.txt`` names.
2. A dry run held back orders only because no Hyperliquid address is connected yet (every leverage read skipped, 1x fallback),
   and that was reported as a system fault instead of an owner step.
3. No engine read the sealed ``pre_account_verification_receipt.json`` or split engineering readiness from the account connection.

Each test states its own facts. Nothing here weakens a fail-closed rule: stale, failed, tampered, unsealed or contradictory
evidence must still fail, and no receipt may stand in for the owner's RPC, gas wallet, deployment or arming.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from apex import live_funding_readiness_verifier as v
from apex import tuesday_golive_preflight as tgp
from apex.zero_collateral_golive_readiness import build_zero_collateral_golive_snapshot
from tests import test_tuesday_golive_preflight as tg
from tests import test_wave35f_zero_collateral_golive_readiness as zc
from tests import test_wave36c_live_funding_readiness_verifier as lf

ROOT = Path(__file__).resolve().parents[1]
RECEIPT_NAME = "pre_account_verification_receipt.json"
RECEIPT_SCHEMA = "apex.pre_account_verification_receipt.v1"
ZC_SYSTEMS = (
    "ZC01_EVM_ATOMIC_FLASH_MEV", "ZC02_SOLANA_ATOMIC_JITO_BAM_KAMINO", "ZC03_SUI_ATOMIC_PTB_ENGINE",
    "ZC04_HYPEREVM_LIQUIDATION_AND_COREWRITER", "ZC05_CLEAN_OFA_INTENT_SOLVER", "ZC06_DEFI_FLASH_LIQUIDATION_KEEPERS",
    "ZC07_ZERO_CAP_STANDALONE_BOT_FLEET",
)
HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS


# ---------------------------------------------------------------------------------------------------- the receipt (locked schema)


def _seal(doc: dict) -> str:
    """The locked canonical seal: SHA-256 of the JSON with ``snapshot_sha256`` popped."""
    body = {k: val for k, val in doc.items() if k != "snapshot_sha256"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                                     allow_nan=False).encode("ascii")).hexdigest()


def _attestation(at_ms: int, **over) -> dict:
    row = {
        "provenance": "OPERATOR_DRY_RUN", "observed_at_ms": at_ms, "disarmed": True,
        "production_fast_path_verified": True, "atomic_revert_verified": True, "hard_lines_verified": True,
        "disarmed_dry_run_passed": True,
        "runner_rpc_verified": False, "launch_prerequisites_verified": False, "gas_reserve_verified": False,
    }
    row.update(over)
    return row


def _receipt(at_ms: int, **over) -> dict:
    doc = {
        "schema": RECEIPT_SCHEMA, "paper_shadow_only": True, "live_order_capable": False,
        "provenance": "OPERATOR_DRY_RUN", "disarmed": True, "observed_at_ms": at_ms,
        "checks": {
            "security_audit": {"ok": True, "passed": 7, "total": 7, "violations": 0},
            "rust_hot_path": {"ok": True, "active_kernels": 13, "total_kernels": 13, "all_under_1ms": True},
            "standalone_bot_soak": {"ok": True, "bots_passed": 10, "bots_total": 10, "tests_passed": 468,
                                    "arb_ath_parity_verified": True, "executed": True},
            "mev_bot_tests": {"ok": True, "passed": 18, "failed": 0, "executed": True},
            "three_plane_operational_isolation": {"ok": True, "apex_unified_isolated_from_intafaced": True,
                                                  "no_customer_order_reads": True},
        },
        "stage_1_attestations": {sid: _attestation(at_ms) for sid in ZC_SYSTEMS},
    }
    doc.update(over)
    return doc


def _put(state: Path, doc: dict, *, sealed: bool = True, tamper=None) -> Path:
    """Write the receipt. ``tamper`` edits the already-sealed document, so the seal no longer matches."""
    body = dict(doc)
    if sealed:
        body["snapshot_sha256"] = _seal(body)
    if tamper is not None:
        tamper(body)
    path = state / RECEIPT_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    return path


def _walk(value):
    yield value
    if isinstance(value, dict):
        for k, item in value.items():
            yield k
            yield from _walk(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _walk(item)


# =========================================================================================================================
# 1. apex/zero_collateral_golive_readiness.py
# =========================================================================================================================


def _zc_state(tmp_path: Path, receipt: dict | None = None, *, fleet: dict | None = None, **put) -> Path:
    state = tmp_path / "zc_state"
    state.mkdir(parents=True, exist_ok=True)
    fields = {"now_ms": zc.NOW_MS, "data_origin": "local_verified", "operating_stance_summary": {"hard_lines_all_enforced": True}}
    fields.update(fleet or {})
    zc._write(state, "fleet_live_audit", "apex.fleet_live_audit.v1", "snapshot_sha256", **fields)
    if receipt is not None:
        _put(state, receipt, **put)
    return state


def _zc_rows(state: Path) -> dict:
    return {row["system_id"]: row for row in zc._build(state)["stage_1_zero_collateral"]}


def test_zc_baseline_has_the_two_tier_split_and_no_receipt_means_no_engineering_credit(tmp_path):
    snap = zc._build(tmp_path)
    assert snap["source_evidence"]["pre_account_verification_receipt"]["status"] == "OFFLINE_NO_SNAPSHOT"
    summary = snap["pre_account_readiness_summary"]
    assert set(summary) == {"stage_1_engineering_avg_pct", "stage_1_100pct_engineering_count", "stage_1_total",
                            "only_real_account_connection_remaining", "headline"}
    assert summary["stage_1_total"] == 7 and summary["stage_1_100pct_engineering_count"] == 0
    assert summary["only_real_account_connection_remaining"] is False
    assert isinstance(summary["stage_1_engineering_avg_pct"], str) and summary["stage_1_engineering_avg_pct"] == "20.00"
    for row in snap["stage_1_zero_collateral"]:
        assert row["code_complete"] is True
        assert list(row["engineering_checklist"]) == ["source_present", "production_fast_path_verified", "atomic_revert_evidence",
                                                      "hard_lines_evidence", "disarmed_dry_run_passed"]
        assert list(row["account_connection_checklist"]) == ["runner_rpc_verified", "launch_prerequisites_verified", "gas_reserve_verified"]
        assert isinstance(row["engineering_readiness_pct"], Decimal) and row["engineering_readiness_pct"] == Decimal("20.00")
        assert isinstance(row["account_connection_readiness_pct"], Decimal) and row["account_connection_readiness_pct"] == Decimal("0.00")
        assert row["only_account_connection_remaining"] is False
        # The original eight-gate view is untouched.
        assert list(row["launch_checklist"]) == [
            "source_present", "production_fast_path_verified", "atomic_revert_evidence", "hard_lines_evidence", "runner_rpc_verified",
            "launch_prerequisites_verified", "disarmed_dry_run_passed", "gas_reserve_verified"]
        assert row["readiness_score_pct"] == Decimal("12.5")


def test_zc_verified_receipt_makes_every_stage_1_system_100_percent_engineering_and_0_percent_account(tmp_path):
    state = _zc_state(tmp_path, _receipt(zc.NOW_MS - 60_000))
    snap = zc._build(state)
    assert snap["source_evidence"]["pre_account_verification_receipt"]["status"] == "VERIFIED_SNAPSHOT"
    for row in snap["stage_1_zero_collateral"]:
        assert row["engineering_readiness_pct"] == Decimal("100.00"), row["system_id"]
        assert all(row["engineering_checklist"].values())
        assert row["account_connection_readiness_pct"] == Decimal("0.00")
        assert not any(row["account_connection_checklist"].values())
        assert row["only_account_connection_remaining"] is True
        assert row["readiness_score_pct"] == Decimal("62.5")
        assert row["live_data_or_rpc_connected"] != "VERIFIED_LIVE"
        assert row["current_live_state"] != "DISARMED_READY_FOR_OWNER_APPROVAL"
        assert row["evidence_status"] == "UNVERIFIED"
    summary = snap["pre_account_readiness_summary"]
    assert summary["stage_1_engineering_avg_pct"] == "100.00" and summary["stage_1_100pct_engineering_count"] == 7
    assert summary["stage_1_total"] == 7 and summary["only_real_account_connection_remaining"] is True
    assert "Only the real account connection remains" in summary["headline"]
    # Every item the owner still has to supply is still listed.
    one = snap["stage_1_zero_collateral"][4]
    assert any("gas budget" in b["action"] for b in one["exact_remaining_blockers"])
    assert any("explicit owner approval" in b["action"] for b in one["exact_remaining_blockers"])
    assert snap["live_order_capable"] is False and snap["paper_shadow_only"] is True


def test_zc_a_receipt_can_never_supply_the_three_account_gates(tmp_path):
    greedy = {sid: _attestation(zc.NOW_MS - 1, runner_rpc_verified=True, launch_prerequisites_verified=True,
                                gas_reserve_verified=True, dry_run_passed=True) for sid in ZC_SYSTEMS}
    state = _zc_state(tmp_path, _receipt(zc.NOW_MS - 1, stage_1_attestations=greedy,
                                         runner_rpc_verified=True, gas_reserve_verified=True))
    for row in zc._build(state)["stage_1_zero_collateral"]:
        assert not any(row["account_connection_checklist"].values()), row["system_id"]
        assert row["account_connection_readiness_pct"] == Decimal("0.00")
        assert row["live_data_or_rpc_connected"] != "VERIFIED_LIVE"
        assert row["current_live_state"] != "DISARMED_READY_FOR_OWNER_APPROVAL"
        assert row["readiness_score_pct"] == Decimal("62.5")


def test_zc_account_gates_come_only_from_fresh_operator_evidence_in_the_fleet_audit(tmp_path):
    system_id = "ZC05_CLEAN_OFA_INTENT_SOLVER"
    operator = {"observed_at_ms": zc.NOW_MS - 1, "provenance": "OPERATOR_DRY_RUN", "disarmed": True,
                "runner_rpc_verified": True, "launch_prerequisites_verified": True, "gas_reserve_verified": True}
    state = _zc_state(tmp_path, _receipt(zc.NOW_MS - 1), fleet={"launch_evidence": {system_id: operator}})
    row = _zc_rows(state)[system_id]
    assert row["engineering_readiness_pct"] == Decimal("100.00") and row["account_connection_readiness_pct"] == Decimal("100.00")
    assert row["readiness_score_pct"] == Decimal("100") and row["current_live_state"] == "DISARMED_READY_FOR_OWNER_APPROVAL"
    assert row["live_data_or_rpc_connected"] == "VERIFIED_LIVE"
    assert [b["step"] for b in row["exact_remaining_blockers"]] == [1]       # only the explicit owner approval remains
    others = [r for sid, r in _zc_rows(state).items() if sid != system_id]
    assert all(r["account_connection_readiness_pct"] == Decimal("0.00") for r in others)
    # The same claim, 121 seconds old, is outside the heartbeat window and counts for nothing.
    operator["observed_at_ms"] = zc.NOW_MS - 120_001
    stale = _zc_rows(_zc_state(tmp_path / "stale", _receipt(zc.NOW_MS - 1), fleet={"launch_evidence": {system_id: operator}}))[system_id]
    assert stale["account_connection_readiness_pct"] == Decimal("0.00") and stale["engineering_readiness_pct"] == Decimal("100.00")


@pytest.mark.parametrize("label,tamper", [
    ("a field changed after sealing", lambda d: d["checks"]["security_audit"].update(passed=6)),
    ("an attestation changed after sealing", lambda d: d["stage_1_attestations"][ZC_SYSTEMS[0]].update(disarmed_dry_run_passed=False)),
    ("the seal removed", lambda d: d.pop("snapshot_sha256")),
    ("a malformed seal", lambda d: d.update(snapshot_sha256="G" * 64)),
])
def test_zc_a_tampered_or_unsealed_receipt_earns_nothing(tmp_path, label, tamper):
    state = _zc_state(tmp_path, _receipt(zc.NOW_MS - 1), tamper=tamper)
    snap = zc._build(state)
    evidence = snap["source_evidence"]["pre_account_verification_receipt"]
    assert evidence["status"] == "UNVERIFIED" and evidence["reason"] == "INTEGRITY_MISMATCH", label
    assert all(r["engineering_readiness_pct"] == Decimal("20.00") for r in snap["stage_1_zero_collateral"])
    assert snap["pre_account_readiness_summary"]["stage_1_100pct_engineering_count"] == 0


@pytest.mark.parametrize("over,reason", [
    ({"schema": "apex.something_else.v1"}, "SCHEMA_MISMATCH"),
    ({"paper_shadow_only": False}, "POSTURE_MISMATCH"),
    ({"live_order_capable": True}, "POSTURE_MISMATCH"),
    ({"provenance": "PRODUCTION"}, "POSTURE_MISMATCH"),
    ({"provenance": None}, "POSTURE_MISMATCH"),
    ({"disarmed": False}, "POSTURE_MISMATCH"),
    ({"disarmed": "true"}, "POSTURE_MISMATCH"),
    ({"observed_at_ms": zc.NOW_MS + 1}, "INVALID_TIMESTAMP"),
    ({"observed_at_ms": True}, "INVALID_TIMESTAMP"),
    ({"observed_at_ms": zc.NOW_MS - DAY_MS - 1}, "STALE"),
])
def test_zc_a_validly_sealed_receipt_with_the_wrong_posture_is_still_rejected(tmp_path, over, reason):
    state = _zc_state(tmp_path, _receipt(zc.NOW_MS - 1, **over))
    evidence = zc._build(state)["source_evidence"]["pre_account_verification_receipt"]
    assert evidence["status"] == "UNVERIFIED" and evidence["reason"] == reason
    assert all(r["engineering_readiness_pct"] == Decimal("20.00") for r in zc._build(state)["stage_1_zero_collateral"])


def test_zc_receipt_age_boundary_is_exactly_24_hours(tmp_path):
    at_limit = _zc_state(tmp_path / "a", _receipt(zc.NOW_MS - DAY_MS))
    assert zc._build(at_limit)["source_evidence"]["pre_account_verification_receipt"]["status"] == "VERIFIED_SNAPSHOT"
    over = _zc_state(tmp_path / "b", _receipt(zc.NOW_MS - DAY_MS - 1))
    assert zc._build(over)["source_evidence"]["pre_account_verification_receipt"]["reason"] == "STALE"


def test_zc_per_system_attestations_must_be_attributed_disarmed_and_fresh(tmp_path):
    bad = {
        ZC_SYSTEMS[0]: _attestation(zc.NOW_MS - 1, provenance="SELF_REPORTED"),
        ZC_SYSTEMS[1]: _attestation(zc.NOW_MS - 1, disarmed=False),
        ZC_SYSTEMS[2]: _attestation(zc.NOW_MS - DAY_MS - 1),
        ZC_SYSTEMS[3]: _attestation(zc.NOW_MS + 1),
        ZC_SYSTEMS[4]: _attestation(zc.NOW_MS - 1, disarmed_dry_run_passed="yes"),
    }
    good = {sid: _attestation(zc.NOW_MS - 1) for sid in ZC_SYSTEMS[5:]}
    state = _zc_state(tmp_path, _receipt(zc.NOW_MS - 1, stage_1_attestations={**bad, **good}))
    rows = _zc_rows(state)
    for sid in ZC_SYSTEMS[:4]:
        assert rows[sid]["engineering_readiness_pct"] == Decimal("20.00"), sid
    assert rows[ZC_SYSTEMS[4]]["engineering_readiness_pct"] == Decimal("80.00")          # only the dry-run gate is missing
    assert rows[ZC_SYSTEMS[4]]["engineering_checklist"]["disarmed_dry_run_passed"] is False
    assert rows[ZC_SYSTEMS[5]]["engineering_readiness_pct"] == Decimal("100.00")


def test_zc_hard_lines_evidence_needs_the_receipts_clean_7_of_7_audit_and_the_fleet_stance(tmp_path):
    dirty = _receipt(zc.NOW_MS - 1)
    dirty["checks"]["security_audit"] = {"ok": False, "passed": 5, "total": 7, "violations": 2}
    row = _zc_rows(_zc_state(tmp_path / "dirty", dirty))[ZC_SYSTEMS[4]]
    assert row["engineering_checklist"]["hard_lines_evidence"] is False and row["engineering_readiness_pct"] == Decimal("80.00")
    no_stance = _zc_rows(_zc_state(tmp_path / "nostance", _receipt(zc.NOW_MS - 1),
                                   fleet={"operating_stance_summary": {"hard_lines_all_enforced": False}}))[ZC_SYSTEMS[4]]
    assert no_stance["engineering_checklist"]["hard_lines_evidence"] is False
    missing = _receipt(zc.NOW_MS - 1)
    del missing["checks"]["security_audit"]
    assert _zc_rows(_zc_state(tmp_path / "missing", missing))[ZC_SYSTEMS[4]]["engineering_checklist"]["hard_lines_evidence"] is False


def test_zc_standalone_soak_fills_the_fleet_parity_and_soak_evidence(tmp_path):
    row = _zc_rows(_zc_state(tmp_path / "ok", _receipt(zc.NOW_MS - 1)))[ZC_SYSTEMS[6]]
    assert row["evidence"]["arb_ath_parity"] == {"expected_bots": 10, "status": "VERIFIED_SNAPSHOT"}
    assert row["evidence"]["soak_test_receipt"]["status"] == "VERIFIED_SNAPSHOT"
    assert row["evidence"]["soak_test_receipt"]["tests_passed"] == 468 and row["evidence"]["soak_test_receipt"]["reported_test_target"] == 468
    assert row["engineering_readiness_pct"] == Decimal("100.00")

    def with_soak(**over):
        doc = _receipt(zc.NOW_MS - 1)
        doc["checks"]["standalone_bot_soak"].update(over)
        return doc

    for label, over, parity, tests in (
        ("not executed", {"executed": False}, "UNVERIFIED", "UNVERIFIED"),
        ("soak not ok", {"ok": False}, "UNVERIFIED", "UNVERIFIED"),
        ("parity unproven", {"arb_ath_parity_verified": False}, "UNVERIFIED", "VERIFIED_SNAPSHOT"),
        ("nine of ten bots", {"bots_passed": 9}, "UNVERIFIED", "VERIFIED_SNAPSHOT"),
        ("eleven bots", {"bots_total": 11, "bots_passed": 11}, "UNVERIFIED", "VERIFIED_SNAPSHOT"),
        ("no tests passed", {"tests_passed": 0}, "VERIFIED_SNAPSHOT", "UNVERIFIED"),
        ("bool test count", {"tests_passed": True}, "VERIFIED_SNAPSHOT", "UNVERIFIED"),
    ):
        got = _zc_rows(_zc_state(tmp_path / label.replace(" ", "_"), with_soak(**over)))[ZC_SYSTEMS[6]]
        assert got["evidence"]["arb_ath_parity"]["status"] == parity, label
        assert got["evidence"]["soak_test_receipt"]["status"] == tests, label
        assert got["engineering_checklist"]["disarmed_dry_run_passed"] is False, label       # both proofs gate the fleet dry run
        assert got["engineering_readiness_pct"] == Decimal("80.00"), label


def test_zc_the_receipt_never_changes_what_the_fleet_audit_already_owns(tmp_path):
    system_id = ZC_SYSTEMS[4]
    operator = {"observed_at_ms": zc.NOW_MS - 1, "provenance": "OPERATOR_DRY_RUN", "disarmed": True,
                "production_fast_path_verified": True, "atomic_revert_verified": True, "hard_lines_verified": True,
                "dry_run_passed": True, "runner_rpc_verified": True, "launch_prerequisites_verified": True, "gas_reserve_verified": True}
    state = _zc_state(tmp_path, None, fleet={"launch_evidence": {system_id: operator}})
    before = _zc_rows(state)[system_id]
    assert before["readiness_score_pct"] == Decimal("100") and before["engineering_readiness_pct"] == Decimal("100.00")
    # A hostile receipt that attests nothing cannot take the fleet audit's own evidence away.
    _put(state, _receipt(zc.NOW_MS - 1, stage_1_attestations={sid: _attestation(zc.NOW_MS - 1, production_fast_path_verified=False,
                                                                                 atomic_revert_verified=False, hard_lines_verified=False,
                                                                                 disarmed_dry_run_passed=False) for sid in ZC_SYSTEMS}))
    assert _zc_rows(state)[system_id]["readiness_score_pct"] == Decimal("100")


def test_zc_receipt_text_is_never_echoed_and_the_snapshot_stays_sealed_and_deterministic(tmp_path):
    wallet, url = "0x" + "a" * 40, "https://rpc.example/?token=abc"
    doc = _receipt(zc.NOW_MS - 1, note=url, operator=wallet, host=r"C:\Users\Private\key.pem")
    doc["stage_1_attestations"][ZC_SYSTEMS[0]]["rpc_url"] = url
    doc["checks"]["security_audit"]["detail"] = wallet
    state = _zc_state(tmp_path, doc)
    snap = zc._build(state)
    wire = zc._canonical(snap).decode()
    for sample in (wallet, url, r"C:\\Users\\Private", "key.pem"):
        assert sample not in wire
    unsigned = {k: val for k, val in snap.items() if k != "snapshot_sha256"}
    assert snap["snapshot_sha256"] == hashlib.sha256(zc._canonical(unsigned)).hexdigest()
    assert snap == zc._build(state)
    assert not [x for x in _walk(snap) if isinstance(x, float)]


def test_zc_a_hard_linked_receipt_is_refused(tmp_path):
    state = _zc_state(tmp_path)
    receipt_path = _put(state, _receipt(zc.NOW_MS - 1))
    hidden = state / ".env"
    receipt_path.rename(hidden)
    try:
        receipt_path.hardlink_to(hidden)
    except OSError:
        pytest.skip("hard links unavailable")
    evidence = zc._build(state)["source_evidence"]["pre_account_verification_receipt"]
    assert evidence["status"] == "UNVERIFIED" and evidence["reason"] == "INVALID_OR_UNREADABLE"


# =========================================================================================================================
# 2. apex/live_funding_readiness_verifier.py
# =========================================================================================================================


def _lf_ev(*drop, **over) -> dict:
    ev = {k: val for k, val in lf._good().items() if k not in drop}
    ev.update(over)
    return ev


def _lf_receipt_state(tmp_path: Path, doc: dict | None = None, **put) -> Path:
    state = tmp_path / "state"
    _put(state, doc if doc is not None else _receipt(lf.NOW_MS - 60_000), **put)
    return state


def test_lf_receipt_supplies_c02_and_c05_when_the_caller_supplies_nothing(tmp_path):
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    state = _lf_receipt_state(tmp_path)
    snap = lf._build(root, _lf_ev("security_audit", "three_plane"), state=state)
    c02, c05 = lf._check(snap, "C02"), lf._check(snap, "C05")
    assert c02["status"] == v.PASS and c02["evidence"] == {"checks_reported": 7, "checks_passed": 7, "violations": 0,
                                                           "evidence_source": "pre_account_receipt"}
    assert c05["status"] == v.PASS and c05["evidence"]["facts_from_receipt"] is True and c05["evidence"]["apex_pays_no_builder_fee"] is True
    assert snap["pre_account_receipt"]["status"] == "VERIFIED" and snap["pre_account_receipt"]["schema"] == RECEIPT_SCHEMA
    assert snap["pre_account_receipt"]["used_for_check_ids"] == ["C02_SECURITY_AUDIT_7_OF_7", "C05_THREE_PLANE_OPERATIONAL_ISOLATION"]
    assert snap["pre_account_receipt"]["age_hours"] == Decimal("0.02")
    assert snap["stages"]["stage_1_zero_collateral_atomic"]["verdict"] == v.READY_FOR_OWNER
    assert snap["authorizes_capital"] is False


def test_lf_no_receipt_changes_nothing(tmp_path):
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    snap = lf._build(root, _lf_ev("security_audit", "three_plane"), state=tmp_path / "state")
    assert lf._check(snap, "C02")["status"] == v.UNVERIFIED and lf._check(snap, "C02")["reason_codes"] == ["SECURITY_AUDIT_NOT_SUPPLIED"]
    assert lf._check(snap, "C05")["status"] == v.UNVERIFIED and lf._check(snap, "C05")["reason_codes"] == ["ISOLATION_FACT_MISSING"]
    assert snap["pre_account_receipt"] == {"schema": RECEIPT_SCHEMA, "status": "ABSENT", "observed_at_ms": None, "age_hours": None,
                                           "used_for_check_ids": []}


def test_lf_caller_supplied_facts_always_win_over_the_receipt(tmp_path):
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    state = _lf_receipt_state(tmp_path)
    snap = lf._build(root, _lf_ev(security_audit=lf._audit(passed=4, violations=3), three_plane=lf._plane(shared_keys_hosts_state=True)),
                     state=state)
    assert lf._check(snap, "C02")["status"] == v.FAIL and "evidence_source" not in lf._check(snap, "C02")["evidence"]
    assert lf._check(snap, "C05")["status"] == v.FAIL
    assert snap["pre_account_receipt"]["used_for_check_ids"] == []
    assert snap["pre_account_receipt"]["status"] == "VERIFIED"           # verified, just not used


def test_lf_a_verified_receipt_fills_only_the_isolation_facts_a_supplied_plane_leaves_out(tmp_path):
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    state = _lf_receipt_state(tmp_path)
    account_only = {k: val for k, val in lf._plane().items() if k not in ("customer_order_fields_read", "shared_keys_hosts_state")}
    snap = lf._build(root, _lf_ev(three_plane=account_only), state=state)
    assert lf._check(snap, "C04")["status"] == v.PASS and lf._check(snap, "C05")["status"] == v.PASS
    assert lf._check(snap, "C05")["evidence"]["facts_from_receipt"] is True
    # A supplied violation is never overwritten by a receipt that says all is well.
    one_supplied = {**account_only, "customer_order_fields_read": True}
    assert lf._check(lf._build(root, _lf_ev(three_plane=one_supplied), state=state), "C05")["status"] == v.FAIL
    # A supplied clean fact stands, and the receipt fills the other.
    half = {**account_only, "customer_order_fields_read": False}
    c05 = lf._check(lf._build(root, _lf_ev(three_plane=half), state=state), "C05")
    assert c05["status"] == v.PASS and c05["evidence"]["facts_from_receipt"] is True
    # A receipt that is not ok turns the missing facts into violations rather than leaving them open.
    bad = _receipt(lf.NOW_MS - 1)
    bad["checks"]["three_plane_operational_isolation"]["ok"] = False
    c05 = lf._check(lf._build(root, _lf_ev(three_plane=account_only), state=_lf_receipt_state(tmp_path / "bad", bad)), "C05")
    assert c05["status"] == v.FAIL and "ISOLATION_VIOLATED" in c05["reason_codes"]


@pytest.mark.parametrize("label,doc,tamper,status,code", [
    ("tampered", None, lambda d: d["checks"]["security_audit"].update(violations=1), "INVALID", "PRE_ACCOUNT_RECEIPT_INVALID"),
    ("unsealed", None, lambda d: d.pop("snapshot_sha256"), "INVALID", "PRE_ACCOUNT_RECEIPT_INVALID"),
    ("malformed seal", None, lambda d: d.update(snapshot_sha256="not-a-digest"), "INVALID", "PRE_ACCOUNT_RECEIPT_INVALID"),
    ("wrong schema", {"schema": "apex.other.v1"}, None, "INVALID", "PRE_ACCOUNT_RECEIPT_INVALID"),
    ("shadow flag off", {"paper_shadow_only": False}, None, "INVALID", "PRE_ACCOUNT_RECEIPT_INVALID"),
    ("live capable", {"live_order_capable": True}, None, "INVALID", "PRE_ACCOUNT_RECEIPT_INVALID"),
    ("wrong provenance", {"provenance": "PRODUCTION"}, None, "INVALID", "PRE_ACCOUNT_RECEIPT_INVALID"),
    ("armed", {"disarmed": False}, None, "INVALID", "PRE_ACCOUNT_RECEIPT_INVALID"),
    ("future", {"observed_at_ms": lf.NOW_MS + 1}, None, "INVALID", "PRE_ACCOUNT_RECEIPT_INVALID"),
    ("bool time", {"observed_at_ms": True}, None, "INVALID", "PRE_ACCOUNT_RECEIPT_INVALID"),
    ("stale", {"observed_at_ms": lf.NOW_MS - DAY_MS - 1}, None, "STALE", "PRE_ACCOUNT_RECEIPT_STALE"),
])
def test_lf_an_unverifiable_receipt_is_never_used_and_says_why(tmp_path, label, doc, tamper, status, code):
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    receipt = _receipt(lf.NOW_MS - 1, **(doc or {}))
    state = _lf_receipt_state(tmp_path, receipt, tamper=tamper)
    snap = lf._build(root, _lf_ev("security_audit", "three_plane"), state=state)
    assert snap["pre_account_receipt"]["status"] == status, label
    assert snap["pre_account_receipt"]["used_for_check_ids"] == [] and snap["pre_account_receipt"]["observed_at_ms"] is None
    c02, c05 = lf._check(snap, "C02"), lf._check(snap, "C05")
    assert c02["status"] == v.UNVERIFIED and c02["reason_codes"] == ["SECURITY_AUDIT_NOT_SUPPLIED", code], label
    assert c05["status"] == v.UNVERIFIED and code in c05["reason_codes"], label
    assert snap["stages"]["stage_1_zero_collateral_atomic"]["verdict"] == v.NEEDS_EVIDENCE


def test_lf_receipt_age_boundary_and_unreadable_forms(tmp_path):
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    ev = _lf_ev("security_audit", "three_plane")
    at_limit = lf._build(root, ev, state=_lf_receipt_state(tmp_path / "a", _receipt(lf.NOW_MS - DAY_MS)))
    assert at_limit["pre_account_receipt"]["status"] == "VERIFIED" and at_limit["pre_account_receipt"]["age_hours"] == Decimal("24.00")
    for name, text in (("list", "[1, 2]"), ("duplicate key", '{"schema": "a", "schema": "b"}'), ("nan", '{"observed_at_ms": NaN}'),
                       ("not json", "not json"), ("empty", "")):
        state = tmp_path / f"bad_{name.replace(' ', '_')}"
        (state).mkdir()
        (state / RECEIPT_NAME).write_text(text, encoding="utf-8")
        snap = lf._build(root, ev, state=state)
        assert snap["pre_account_receipt"]["status"] == "INVALID", name
        assert lf._check(snap, "C02")["status"] == v.UNVERIFIED, name


def test_lf_a_linked_receipt_is_refused(tmp_path):
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    state = tmp_path / "state"
    real = _put(tmp_path / "elsewhere", _receipt(lf.NOW_MS - 1))
    link = state / RECEIPT_NAME
    state.mkdir()
    try:
        os.link(real, link)
    except OSError:
        pytest.skip("hard links unavailable")
    snap = lf._build(root, _lf_ev("security_audit", "three_plane"), state=state)
    assert snap["pre_account_receipt"]["status"] == "INVALID" and lf._check(snap, "C02")["status"] == v.UNVERIFIED
    link.unlink()
    try:
        os.symlink(real, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    assert lf._build(root, _lf_ev("security_audit", "three_plane"), state=state)["pre_account_receipt"]["status"] == "INVALID"


@pytest.mark.parametrize("block,status,codes", [
    ({"ok": False, "passed": 5, "total": 7, "violations": 2}, v.FAIL, ["SECURITY_AUDIT_FAILED"]),
    ({"ok": True, "passed": 6, "total": 7, "violations": 0}, v.FAIL, ["SECURITY_AUDIT_FAILED"]),
    ({"ok": True, "passed": 7, "total": 7, "violations": 1}, v.FAIL, ["SECURITY_AUDIT_FAILED"]),
    ({"ok": False, "passed": 7, "total": 7, "violations": 0}, v.FAIL, ["SECURITY_AUDIT_FAILED"]),
    ({"ok": True, "passed": 7, "total": 6, "violations": 0}, v.FAIL, ["SECURITY_AUDIT_SHAPE"]),
    ({"ok": True, "passed": "7", "total": 7, "violations": 0}, v.FAIL, ["SECURITY_AUDIT_SHAPE"]),
    ({"ok": True, "passed": 7, "total": 7}, v.FAIL, ["SECURITY_AUDIT_SHAPE"]),
])
def test_lf_a_receipt_that_reports_a_bad_audit_fails_it(tmp_path, block, status, codes):
    doc = _receipt(lf.NOW_MS - 1)
    doc["checks"]["security_audit"] = block
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    c02 = lf._check(lf._build(root, _lf_ev("security_audit"), state=_lf_receipt_state(tmp_path, doc)), "C02")
    assert c02["status"] == status and c02["reason_codes"] == codes


def test_lf_a_receipt_with_no_audit_block_is_unverified_not_a_pass(tmp_path):
    doc = _receipt(lf.NOW_MS - 1)
    del doc["checks"]["security_audit"]
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    c02 = lf._check(lf._build(root, _lf_ev("security_audit"), state=_lf_receipt_state(tmp_path, doc)), "C02")
    assert c02["status"] == v.UNVERIFIED and c02["reason_codes"] == ["SECURITY_AUDIT_NOT_SUPPLIED"]


@pytest.mark.parametrize("block,status,code", [
    ({"ok": False, "apex_unified_isolated_from_intafaced": True, "no_customer_order_reads": True}, v.FAIL, "ISOLATION_VIOLATED"),
    ({"ok": True, "apex_unified_isolated_from_intafaced": False, "no_customer_order_reads": True}, v.FAIL, "ISOLATION_VIOLATED"),
    ({"ok": True, "apex_unified_isolated_from_intafaced": True, "no_customer_order_reads": False}, v.FAIL, "ISOLATION_VIOLATED"),
    ({"ok": True, "apex_unified_isolated_from_intafaced": True}, v.UNVERIFIED, "ISOLATION_FACT_MISSING"),
    ({"ok": True, "apex_unified_isolated_from_intafaced": "yes", "no_customer_order_reads": True}, v.UNVERIFIED, "ISOLATION_FACT_MISSING"),
    ({"ok": "true", "apex_unified_isolated_from_intafaced": True, "no_customer_order_reads": True}, v.FAIL, "ISOLATION_VIOLATED"),
])
def test_lf_receipt_isolation_facts_must_all_be_true(tmp_path, block, status, code):
    doc = _receipt(lf.NOW_MS - 1)
    doc["checks"]["three_plane_operational_isolation"] = block
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    c05 = lf._check(lf._build(root, _lf_ev("three_plane"), state=_lf_receipt_state(tmp_path, doc)), "C05")
    assert c05["status"] == status and code in c05["reason_codes"]


def test_lf_the_receipt_cannot_override_the_static_builder_fee_fact(tmp_path):
    fee_root = lf._repo(tmp_path, on=lf.GREEN_ON, execution='CCXT_QUIET = {"builderFee": True}\n')
    c05 = lf._check(lf._build(fee_root, _lf_ev("three_plane"), state=_lf_receipt_state(tmp_path)), "C05")
    assert c05["status"] == v.FAIL and c05["evidence"]["apex_pays_no_builder_fee"] is False
    odd = lf._repo(tmp_path / "odd", on=lf.GREEN_ON, execution="CCXT_QUIET = dict(builderFee=False)\n")
    c05 = lf._check(lf._build(odd, _lf_ev("three_plane"), state=_lf_receipt_state(tmp_path / "odd2")), "C05")
    assert c05["status"] == v.UNVERIFIED and "BUILDER_FEE_STATIC_UNVERIFIED" in c05["reason_codes"]


def test_lf_the_receipt_never_supplies_c04_c06_or_c07(tmp_path):
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    snap = lf._build(root, _lf_ev("security_audit", "three_plane", "testnet_runners", "dry_run"), state=_lf_receipt_state(tmp_path))
    assert lf._check(snap, "C04")["status"] == v.UNVERIFIED          # needs the real account addresses and modes
    assert lf._check(snap, "C06")["status"] == v.UNVERIFIED
    assert lf._check(snap, "C07")["status"] == v.UNVERIFIED


# ------------------------------------------------------------------------------------------------------------- C06 active runner


def _active_state(tmp_path: Path, *, runner: str = "stack_omni", status_age: float | None = 0.95, last_age: float | None = 0.95,
                  last: dict | None = None, retired: bool = True) -> Path:
    """The real shape: runner.txt names stack_omni; the config's stack_core handed over 121.6 hours ago."""
    state = tmp_path / "state"
    lf._write(state / "testnet" / "runner.txt", f"{runner}\n")
    folder = state / "hl_core_exec" / runner / "testnet"
    if status_age is not None:
        lf._write(folder / "testnet_status.json", json.dumps({"ran": lf._iso(status_age), "status": "ok", "cycle": "flattened"}))
    if last_age is not None:
        lf._write(folder / "last_run.json", json.dumps({"ran": lf._iso(last_age), "status": "flattened", "failed": 0, **(last or {})}))
    lf._write(state / "hl_core_exec" / "fast_watch.json", json.dumps({"ran": lf._iso(0.1), "status": "ok", "loop": True}))
    lf._write(state / "mainnet" / "quiet_alert.json", json.dumps({"checked": lf._iso(0.05), "status": "off"}))
    lf._write(state / "twin_exec" / "status.json", json.dumps({"ran": lf._iso(0.1), "connected": True, "halt": False, "mismatch": None}))
    if retired:
        lf._write(state / "hl_core_exec" / "stack_core" / "testnet" / "testnet_status.json",
                  json.dumps({"ran": lf._iso(121.6), "status": "handed_over", "to": "stack_omni"}))
    return state


def _c06(tmp_path: Path, state: Path, config_runner: str = "stack_core"):
    root = lf._repo(tmp_path / "repo", on=lf.GREEN_ON)
    snap = lf._build(root, _lf_ev("testnet_runners", mainnet_config=lf._config(runner=config_runner)), state=state)
    return snap, lf._check(snap, "C06")


def test_lf_active_runner_from_runner_txt_replaces_the_retired_config_runner(tmp_path):
    snap, c06 = _c06(tmp_path, _active_state(tmp_path))
    assert c06["status"] == v.PASS and c06["reason_codes"] == []
    stack = next(r for r in c06["evidence"]["runners"] if r["runner"] == "stack_testnet")
    assert stack["status"] == v.PASS and stack["age_hours"] == Decimal("0.95")
    assert c06["evidence"]["active_runner"] == {"source": "runner_txt", "config_runner_matches_active": False}
    steps = {s["step_id"]: s for s in snap["overall"]["remaining_owner_account_steps"]}
    assert steps["CONFIG_RUNNER_ALIGNMENT"]["status"] == v.OWNER_ACTION and "runner.txt" in steps["CONFIG_RUNNER_ALIGNMENT"]["action"]


def test_lf_without_runner_txt_the_retired_config_runner_still_fails_closed(tmp_path):
    state = _active_state(tmp_path)
    (state / "testnet" / "runner.txt").unlink()
    snap, c06 = _c06(tmp_path, state)
    assert c06["status"] == v.FAIL and {"RUNNER_STALE", "RUNNER_UNHEALTHY"} <= set(c06["reason_codes"])
    assert c06["evidence"]["active_runner"] == {"source": "config", "config_runner_matches_active": None}
    assert "CONFIG_RUNNER_ALIGNMENT" not in [s["step_id"] for s in snap["overall"]["remaining_owner_account_steps"]]


def test_lf_when_the_config_runner_is_the_active_one_there_is_no_alignment_step(tmp_path):
    snap, c06 = _c06(tmp_path, _active_state(tmp_path), config_runner="stack_omni")
    assert c06["status"] == v.PASS and c06["evidence"]["active_runner"]["config_runner_matches_active"] is True
    assert "CONFIG_RUNNER_ALIGNMENT" not in [s["step_id"] for s in snap["overall"]["remaining_owner_account_steps"]]


@pytest.mark.parametrize("status", ["traded", "resized", "ok", "flattened"])
def test_lf_every_recognised_pass_status_is_healthy(tmp_path, status):
    _, c06 = _c06(tmp_path, _active_state(tmp_path, last={"status": status}))
    assert c06["status"] == v.PASS


@pytest.mark.parametrize("label,kwargs,code", [
    ("status doc stale by one second", {"status_age": 2.0 + 1 / 3600, "last_age": 0.1}, "RUNNER_STALE"),
    ("last_run failed orders", {"last": {"failed": 3}}, "RUNNER_LAST_RUN_FAILED"),
    ("last_run status error", {"last": {"status": "error"}}, "RUNNER_LAST_RUN_FAILED"),
    ("last_run status handed_over", {"last": {"status": "handed_over"}}, "RUNNER_LAST_RUN_FAILED"),
    ("last_run failed count not an int", {"last": {"failed": "0"}}, "RUNNER_LAST_RUN_FAILED"),
    ("last_run failed count a bool", {"last": {"failed": False}}, "RUNNER_LAST_RUN_FAILED"),
    ("last_run failed count missing", {"last": {"failed": None}}, "RUNNER_LAST_RUN_FAILED"),
    ("last_run only and stale", {"status_age": None, "last_age": 2.01}, "RUNNER_STALE"),
])
def test_lf_a_stale_or_failing_active_runner_still_fails_closed(tmp_path, label, kwargs, code):
    _, c06 = _c06(tmp_path, _active_state(tmp_path, **kwargs))
    assert c06["status"] == v.FAIL and code in c06["reason_codes"], label


def test_lf_last_run_alone_can_evidence_a_fresh_active_runner_and_refused_blocks_it(tmp_path):
    state = _active_state(tmp_path, status_age=None)
    assert _c06(tmp_path, state)[1]["status"] == v.PASS
    lf._write(state / "hl_core_exec" / "stack_omni" / "testnet" / "REFUSED", "mismatch")
    refused = _c06(tmp_path / "again", state)[1]
    assert refused["status"] == v.FAIL and "RUNNER_UNHEALTHY" in refused["reason_codes"]


def test_lf_an_active_runner_with_no_files_is_unverified_not_healthy(tmp_path):
    _, c06 = _c06(tmp_path, _active_state(tmp_path, status_age=None, last_age=None))
    stack = next(r for r in c06["evidence"]["runners"] if r["runner"] == "stack_testnet")
    assert stack["status"] == v.UNVERIFIED and "RUNNER_MISSING" in stack["reason_codes"]


@pytest.mark.parametrize("name", ["../outside", "Stack_Omni", "stack-omni", "", "x" * 41, "stack omni", "stack_omni\nstack_core", "..\\outside"])
def test_lf_an_unsafe_runner_txt_is_ignored_and_the_config_runner_is_used(tmp_path, name):
    state = _active_state(tmp_path)
    (state / "testnet" / "runner.txt").write_text(name, encoding="utf-8")
    _, c06 = _c06(tmp_path, state)
    assert c06["evidence"]["active_runner"]["source"] == "config"
    assert c06["status"] == v.FAIL            # the retired stack_core has handed over


def test_lf_supplied_runner_evidence_is_untouched(tmp_path):
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    c06 = lf._check(lf._build(root, lf._good(), state=_active_state(tmp_path / "s")), "C06")
    assert c06["status"] == v.PASS and c06["evidence"]["active_runner"] == {"source": "supplied", "config_runner_matches_active": None}


# --------------------------------------------------------------------------------------------------- C07 awaiting the account


def _awaiting(**over) -> dict:
    """The real pre-account record: not ok, traded, 38 orders, 18 held back, no leverage read at all."""
    base = lf._dry(ok=False, status="traded", orders=38, failed=0, gross=1.563, held_back=["LTC", "MON", "PAXG"], cap_usd=30000.0,
                   leverage_reads={"cached": 0, "read": 0, "failed": 0, "skipped": 38})
    base.update(over)
    return base


def _c07(tmp_path: Path, dry: dict | None, **cfg) -> dict:
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    ev = lf._good(dry_run=dry, mainnet_config=lf._config(address="", **cfg)) if dry is not None else _lf_ev("dry_run")
    return lf._check(lf._build(root, ev), "C07")


def test_lf_a_fresh_clean_dry_run_held_back_only_for_want_of_an_address_is_an_owner_action(tmp_path):
    c07 = _c07(tmp_path, _awaiting())
    assert c07["status"] == v.OWNER_ACTION and c07["reason_codes"] == ["DRY_RUN_AWAITING_ACCOUNT_ADDRESS_LEVERAGE"]
    assert c07["evidence"]["awaiting_account_address_leverage"] is True and c07["evidence"]["held_back_count"] == 3
    assert c07["evidence"]["leverage_reads"] == {"cached": 0, "read": 0, "failed": 0, "skipped": 38}
    assert c07["evidence"]["ok"] is False and c07["evidence"]["failed"] == 0 and c07["evidence"]["orders"] == 38
    assert "Connect the real Hyperliquid account address" in c07["remediation"] and c07["remediation"] != v.REMEDIATION[c07["check_id"]]
    assert "Hyperliquid" in c07["reasons"][0] and "1x" in c07["reasons"][0]


def test_lf_an_absent_or_blank_address_both_count_as_not_connected(tmp_path):
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    for config in (lf._config(address="   "), {k: val for k, val in lf._config().items() if k != "address"}, lf._config(address=None)):
        assert lf._check(lf._build(root, lf._good(dry_run=_awaiting(), mainnet_config=config)), "C07")["status"] == v.OWNER_ACTION


@pytest.mark.parametrize("label,over", [
    ("stale", {"ran": lf._iso(24.01)}),
    ("failed order", {"failed": 1}),
    ("failed count missing", {"failed": None}),
    ("zero orders", {"orders": 0, "leverage_reads": {"cached": 0, "read": 0, "failed": 0, "skipped": 0}}),
    ("preview", {"preview": True}),
    ("preview missing", {"preview": None}),
    ("status error", {"status": "error"}),
    ("status held", {"status": "held"}),
    ("status missing", {"status": None}),
    ("leverage was read", {"leverage_reads": {"cached": 0, "read": 1, "failed": 0, "skipped": 37}}),
    ("fewer skipped than orders", {"leverage_reads": {"cached": 0, "read": 0, "failed": 0, "skipped": 37}}),
    ("a read failed", {"leverage_reads": {"cached": 0, "read": 0, "failed": 1, "skipped": 38}}),
    ("no leverage_reads", {"leverage_reads": None}),
    ("leverage_reads not an object", {"leverage_reads": "skipped"}),
    ("read count a bool", {"leverage_reads": {"cached": 0, "read": False, "failed": 0, "skipped": 38}}),
    ("gross over the limit", {"gross": 2.5}),
    ("gross missing", {"gross": None}),
    ("cap mismatch", {"cap_usd": 5000.0}),
    ("nothing held back", {"held_back": []}),
    ("ok is true", {"ok": True}),
    ("ok missing", {"ok": None}),
    ("held_back not a list", {"held_back": {"LTC": 1}}),
])
def test_lf_every_other_dry_run_defect_is_still_a_hard_failure(tmp_path, label, over):
    c07 = _c07(tmp_path, _awaiting(**over))
    assert c07["status"] == v.FAIL, label
    assert "DRY_RUN_AWAITING_ACCOUNT_ADDRESS_LEVERAGE" not in c07["reason_codes"], label
    assert c07["evidence"]["awaiting_account_address_leverage"] is False, label
    assert c07["remediation"] == v.REMEDIATION[c07["check_id"]], label


def test_lf_with_a_connected_address_held_back_orders_are_a_real_failure(tmp_path):
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    c07 = lf._check(lf._build(root, lf._good(dry_run=_awaiting(), mainnet_config=lf._config())), "C07")      # config has an address
    assert c07["status"] == v.FAIL and {"DRY_RUN_NOT_OK", "DRY_RUN_HELD_BACK"} <= set(c07["reason_codes"])
    read = _awaiting(leverage_reads={"cached": 0, "read": 20, "failed": 0, "skipped": 18})
    assert lf._check(lf._build(root, lf._good(dry_run=read, mainnet_config=lf._config())), "C07")["status"] == v.FAIL


def test_lf_without_a_config_the_missing_address_cannot_be_established(tmp_path):
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    ev = lf._good(dry_run=_awaiting())
    del ev["mainnet_config"]
    assert lf._check(lf._build(root, ev), "C07")["status"] == v.FAIL


def test_lf_a_held_back_run_that_also_has_a_cap_mismatch_or_failures_is_not_excused(tmp_path):
    combined = _awaiting(failed=2, cap_usd=1.0)
    c07 = _c07(tmp_path, combined)
    assert c07["status"] == v.FAIL and {"DRY_RUN_FAILED_ORDERS", "DRY_RUN_CAP_MISMATCH"} <= set(c07["reason_codes"])


def test_lf_the_dry_run_file_is_judged_the_same_way_as_supplied_evidence(tmp_path):
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    state = tmp_path / "state"
    lf._write(state / "mainnet" / "dry_run.json", json.dumps(_awaiting(ran=lf._iso(0.3))))
    lf._write(state / "mainnet" / "config.json", json.dumps({**lf._config(address=""), "runner": "stack_core"}))
    ev = {k: val for k, val in lf._good().items() if k not in ("dry_run", "mainnet_config")}
    c07 = lf._check(lf._build(root, ev, state=state), "C07")
    assert c07["status"] == v.OWNER_ACTION and c07["evidence"]["held_back_count"] == 3


# ------------------------------------------------------------------------------------------------------------ the new metrics


def test_lf_engineering_reaches_100_percent_with_only_account_and_switch_items_left(tmp_path):
    root = lf._repo(tmp_path)                                    # all 21 switches OFF: Tier 1 and Tier 2 are owner steps
    state = _lf_receipt_state(tmp_path)
    # The owner's account facts are supplied; the operational isolation facts come from the verified receipt.
    plane = {k: val for k, val in lf._plane().items() if k not in ("customer_order_fields_read", "shared_keys_hosts_state")}
    ev = _lf_ev("security_audit", dry_run=_awaiting(), mainnet_config=lf._config(address=""), three_plane=plane)
    snap = lf._build(root, ev, state=state)
    assert lf._check(snap, "C05")["evidence"]["facts_from_receipt"] is True and lf._check(snap, "C04")["status"] == v.PASS
    overall = snap["overall"]
    assert overall["pre_account_engineering_checks_total"] == 8 and overall["pre_account_engineering_checks_passed"] == 8
    assert overall["pre_account_engineering_readiness_pct"] == "100.00"
    assert overall["pre_account_headline"].startswith("All engineering checks pass.")
    assert [s["step_id"] for s in overall["remaining_owner_account_steps"]] == [
        "C07_DRY_RUN_FRESH_PASSING", "C10_OMS_TIER_1_SIGNOFF", "C11_OMS_TIER_2_SCALE_SIGNOFF"]
    assert all(s["status"] == v.OWNER_ACTION and s["action"] for s in overall["remaining_owner_account_steps"])
    assert overall["failed_check_ids"] == [] and overall["unverified_check_ids"] == []
    assert snap["stages"]["stage_3_funded_hyperliquid_core"]["verdict"] == v.HOLD_OWNER
    assert snap["authorizes_capital"] is False and snap["arming_performed"] is False and snap["oms_switches_edited"] is False


def test_lf_a_failed_engineering_check_keeps_the_percentage_honest(tmp_path):
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    state = _lf_receipt_state(tmp_path)
    stale = lf._dry(ran=lf._iso(30), ok=False)
    overall = lf._build(root, _lf_ev("security_audit", "three_plane", dry_run=stale), state=state)["overall"]
    assert overall["pre_account_engineering_checks_passed"] == 7 and overall["pre_account_engineering_readiness_pct"] == "87.50"
    assert overall["pre_account_headline"].startswith("Engineering checks are still open.")
    assert overall["failed_check_ids"] == ["C07_DRY_RUN_FRESH_PASSING"]
    missing = lf._build(root, _lf_ev("security_audit", "three_plane"), state=tmp_path / "no_receipt")["overall"]
    assert missing["pre_account_engineering_checks_passed"] == 6 and missing["pre_account_engineering_readiness_pct"] == "75.00"


def test_lf_account_facts_are_owner_steps_not_engineering_failures(tmp_path):
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    ev = _lf_ev("three_plane", dry_run=_awaiting(), mainnet_config=lf._config(address=""), security_audit=lf._audit())
    snap = lf._build(root, ev, state=_lf_receipt_state(tmp_path))
    steps = {s["step_id"]: s for s in snap["overall"]["remaining_owner_account_steps"]}
    assert steps["C04_THREE_PLANE_ACCOUNT_ISOLATION"]["status"] == v.UNVERIFIED          # the real account facts are not supplied yet
    assert snap["overall"]["pre_account_engineering_readiness_pct"] == "100.00"          # C04 is not an engineering check
    assert sorted(v.ENGINEERING_CHECK_IDS + v.OWNER_ACCOUNT_CHECK_IDS) == sorted(v._TITLES)


def test_lf_exchange_stops_off_counts_as_engineering_done_but_stays_an_owner_step(tmp_path):
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    ev = _lf_ev("security_audit", "three_plane", mainnet_config=lf._config(exch_stops=False))
    snap = lf._build(root, ev, state=_lf_receipt_state(tmp_path))
    assert lf._check(snap, "C08")["status"] == v.OWNER_ACTION
    assert snap["overall"]["pre_account_engineering_readiness_pct"] == "100.00"
    assert [s["step_id"] for s in snap["overall"]["remaining_owner_account_steps"]][:1] == ["C08_RISK_LIMITS_AND_STEP_RAMP"]


def test_lf_snapshot_with_a_receipt_is_sealed_deterministic_float_free_and_leaks_nothing(tmp_path):
    wallet, url = "0x" + "b" * 40, "https://rpc.example/?token=abc"
    doc = _receipt(lf.NOW_MS - 1, note=url, operator=wallet, host=r"C:\Users\Private\key.pem")
    doc["checks"]["security_audit"]["detail"] = wallet
    root = lf._repo(tmp_path, on=lf.GREEN_ON)
    state = _lf_receipt_state(tmp_path, doc)
    snap = lf._build(root, _lf_ev("security_audit", "three_plane"), state=state)
    wire = lf._canonical(snap).decode()
    for sample in (wallet, url, "key.pem", "token=abc"):
        assert sample not in wire
    unsigned = {k: val for k, val in snap.items() if k != "snapshot_sha256"}
    assert snap["snapshot_sha256"] == hashlib.sha256(lf._canonical(unsigned)).hexdigest()
    assert snap == lf._build(root, _lf_ev("security_audit", "three_plane"), state=state)
    assert not [x for x in _walk(snap) if isinstance(x, float)]


def test_lf_every_new_reason_code_has_catalog_text_and_the_verdict_set_is_unchanged(tmp_path):
    for code in ("DRY_RUN_AWAITING_ACCOUNT_ADDRESS_LEVERAGE", "PRE_ACCOUNT_RECEIPT_STALE", "PRE_ACCOUNT_RECEIPT_INVALID",
                 "PRE_ACCOUNT_RECEIPT_CHECK_FAILED", "RUNNER_LAST_RUN_FAILED"):
        assert v.REASON_TEXT[code].isascii() and "|" not in v.REASON_TEXT[code]
    snap = lf._build(lf._repo(tmp_path, on=lf.GREEN_ON), lf._good())
    allowed = {v.BLOCKED, v.NEEDS_EVIDENCE, v.HOLD_OWNER, v.READY_FOR_OWNER, v.RESEARCH_ONLY}
    assert {s["verdict"] for s in snap["stages"].values()} <= allowed


# =========================================================================================================================
# 3. apex/tuesday_golive_preflight.py
# =========================================================================================================================

NOW = tg.BASE_NOW_MS


def _iso_naive(age_ms: int, micros: str = ".014982") -> str:
    """The shape the runners write: naive UTC with microseconds."""
    return tgp._ms_to_iso_utc(NOW - age_ms)[:-1] + micros


def _config_patch(root: Path, **over) -> None:
    path = root / "state" / "mainnet" / "config.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc.update(over)
    tg._write_json(path, doc)


def _readiness_testnet(root: Path, ok: bool, detail: str) -> None:
    path = root / "state" / "mainnet" / "readiness.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    for item in doc["items"]:
        if item["key"] == "testnet":
            item.update(ok=ok, detail=detail)
    tg._write_json(path, doc)


def _retired_runner_repo(tmp_path: Path, *, runner_txt: str | None = "stack_omni\n", last: dict | None = None,
                         status_age_ms: int | None = 3_420_000, last_age_ms: int | None = 3_420_000) -> Path:
    """The real shape: the config still names stack_core, which handed over; stack_omni is the active, ticking copy."""
    root = tg._build_full_go_repo(tmp_path)
    shutil.rmtree(root / "state" / "hl_core_exec" / "stack_combo")
    _config_patch(root, runner="stack_core")
    _readiness_testnet(root, False, "stack_core's testnet copy was handed over to stack_omni: it no longer runs stack_core")
    core = root / "state" / "hl_core_exec" / "stack_core" / "testnet"
    tg._write_json(core / "testnet_status.json", {"ran": _iso_naive(int(121.6 * 3_600_000)), "status": "handed_over", "to": "stack_omni"})
    omni = root / "state" / "hl_core_exec" / "stack_omni" / "testnet"
    if status_age_ms is not None:
        tg._write_json(omni / "testnet_status.json", {"ran": _iso_naive(status_age_ms), "status": "ok", "cycle": "flattened"})
    if last_age_ms is not None:
        tg._write_json(omni / "last_run.json", {"ran": _iso_naive(last_age_ms), "status": "flattened", "failed": 0, **(last or {})})
    tg._write(omni / "journal.jsonl", json.dumps({"ran": _iso_naive(status_age_ms or 0), "failed": 0, "fills": []}) + "\n")
    if runner_txt is not None:
        tg._write(root / "state" / "testnet" / "runner.txt", runner_txt)
    return root


def _track2(root: Path) -> dict:
    return tgp.evaluate_live_account_track(root, now_ms=NOW)


def test_pf_active_runner_replaces_the_retired_config_runner_in_the_soak_gate(tmp_path):
    t2 = _track2(_retired_runner_repo(tmp_path))
    gate = tg._gate_map(t2)["mainnet_testnet_soak"]
    assert gate["category"] == tgp.CATEGORY_SYSTEM_OK and gate["ok"] is True
    assert "flattened the demo testnet book" in gate["detail"] and "not a dead runner" in gate["detail"] and "stack_omni" in gate["detail"]
    soak = t2["testnet_soak"]
    assert soak["runner"] == "stack_omni" and soak["active_runner_source"] == "runner_txt" and soak["config_runner_matches_active"] is False
    assert soak["readiness_item_ignored"] is True and soak["source"] == "testnet_files+last_run" and soak["ok"] is True
    assert soak["last_run"] == {"present": True, "status": "flattened", "failed": 0, "age_h": "0.95", "flattened": True}
    assert soak["age_h"] == "0.95"


def test_pf_without_runner_txt_the_retired_config_runner_still_blocks(tmp_path):
    t2 = _track2(_retired_runner_repo(tmp_path, runner_txt=None))
    gate = tg._gate_map(t2)["mainnet_testnet_soak"]
    assert gate["category"] == tgp.CATEGORY_SYSTEM_BLOCKER
    assert t2["testnet_soak"]["active_runner_source"] == "config" and t2["testnet_soak"]["runner"] == "stack_core"
    assert "mainnet_runner_alignment" not in tg._gate_map(t2)


def test_pf_a_config_runner_that_is_not_the_active_one_is_an_owner_action(tmp_path):
    gates = tg._gate_map(_track2(_retired_runner_repo(tmp_path)))
    gate = gates["mainnet_runner_alignment"]
    assert gate["category"] == tgp.CATEGORY_OWNER_ACTION and gate["severity"] == tgp.SEVERITY_WARN and gate["ok"] is False
    assert "'stack_core'" in gate["detail"] and "'stack_omni'" in gate["detail"] and "state/testnet/runner.txt" in gate["detail"]
    assert gate["remediation"].startswith("Owner sets runner")


def test_pf_when_the_config_runner_is_active_the_readiness_testnet_item_still_counts(tmp_path):
    root = _retired_runner_repo(tmp_path)
    _config_patch(root, runner="stack_omni")
    gates = tg._gate_map(_track2(root))
    assert "mainnet_runner_alignment" not in gates
    assert gates["mainnet_testnet_soak"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER          # readiness says handed over: still fail closed
    assert "readiness.json testnet item failed" in gates["mainnet_testnet_soak"]["detail"]
    _readiness_testnet(root, True, "ran 0.2 h ago, no failed orders in 24 h")
    t2 = _track2(root)
    assert tg._gate_map(t2)["mainnet_testnet_soak"]["category"] == tgp.CATEGORY_SYSTEM_OK
    assert t2["testnet_soak"]["source"] == "testnet_files+readiness+last_run" and t2["testnet_soak"]["readiness_item_ignored"] is False


@pytest.mark.parametrize("label,kwargs", [
    ("status doc stale", {"status_age_ms": 2 * 3_600_000 + 1, "last_age_ms": 600_000}),
    ("last_run failed orders", {"last": {"failed": 2}}),
    ("last_run status error", {"last": {"status": "error"}}),
    ("last_run status handed_over", {"last": {"status": "handed_over"}}),
    ("last_run status missing", {"last": {"status": None}}),
    ("last_run failed count missing", {"last": {"failed": None}}),
    ("last_run failed count a string", {"last": {"failed": "0"}}),
    ("last_run failed count a bool", {"last": {"failed": False}}),
    ("last_run alone and stale", {"status_age_ms": None, "last_age_ms": 2 * 3_600_000 + 1}),
    ("last_run future", {"last_age_ms": -600_000}),
])
def test_pf_a_stale_or_failing_active_runner_still_blocks(tmp_path, label, kwargs):
    t2 = _track2(_retired_runner_repo(tmp_path, **kwargs))
    assert tg._gate_map(t2)["mainnet_testnet_soak"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER, label
    assert t2["testnet_soak"]["ok"] is False


def test_pf_the_status_doc_age_boundary_is_exactly_two_hours(tmp_path):
    ok = _track2(_retired_runner_repo(tmp_path / "a", status_age_ms=2 * 3_600_000, last_age_ms=2 * 3_600_000))
    assert tg._gate_map(ok)["mainnet_testnet_soak"]["category"] == tgp.CATEGORY_SYSTEM_OK
    over = _track2(_retired_runner_repo(tmp_path / "b", status_age_ms=2 * 3_600_000 + 1))
    assert tg._gate_map(over)["mainnet_testnet_soak"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


@pytest.mark.parametrize("status", ["traded", "resized", "ok", "flattened"])
def test_pf_every_recognised_pass_status_is_a_healthy_pass(tmp_path, status):
    t2 = _track2(_retired_runner_repo(tmp_path, last={"status": status}))
    assert tg._gate_map(t2)["mainnet_testnet_soak"]["category"] == tgp.CATEGORY_SYSTEM_OK
    assert t2["testnet_soak"]["last_run"]["flattened"] is (status == "flattened")


def test_pf_last_run_alone_evidences_a_fresh_active_runner_and_refused_blocks_it(tmp_path):
    root = _retired_runner_repo(tmp_path, status_age_ms=None)
    (root / "state" / "hl_core_exec" / "stack_omni" / "testnet" / "journal.jsonl").unlink()
    t2 = _track2(root)
    assert tg._gate_map(t2)["mainnet_testnet_soak"]["category"] == tgp.CATEGORY_SYSTEM_OK and t2["testnet_soak"]["source"] == "last_run"
    tg._write(root / "state" / "hl_core_exec" / "stack_omni" / "testnet" / "REFUSED", "mismatch\n")
    assert tg._gate_map(_track2(root))["mainnet_testnet_soak"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


def test_pf_non_thin_failed_orders_in_the_active_journal_still_block(tmp_path):
    root = _retired_runner_repo(tmp_path)
    journal = root / "state" / "hl_core_exec" / "stack_omni" / "testnet" / "journal.jsonl"
    tg._write(journal, json.dumps({"ran": _iso_naive(600_000), "failed": 1, "fills": [{"ok": False, "error": "invalid signature"}]}) + "\n")
    assert tg._gate_map(_track2(root))["mainnet_testnet_soak"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


@pytest.mark.parametrize("text", ["../outside", "Stack_Omni", "stack-omni", "", "x" * 41, "stack omni", "stack_omni\nstack_core", "..\\outside"])
def test_pf_an_unsafe_runner_txt_is_ignored_and_the_config_runner_is_used(tmp_path, text):
    t2 = _track2(_retired_runner_repo(tmp_path, runner_txt=text))
    assert t2["testnet_soak"]["active_runner_source"] == "config" and t2["testnet_soak"]["runner"] == "stack_core"
    assert tg._gate_map(t2)["mainnet_testnet_soak"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


def test_pf_an_unsafe_config_runner_is_never_used_as_a_path(tmp_path):
    root = tg._build_full_go_repo(tmp_path)
    _config_patch(root, runner="../../outside")
    t2 = _track2(root)
    assert t2["testnet_soak"]["runner"] is None and t2["testnet_soak"]["source"] != "testnet_files"


def test_pf_loop_log_is_reported_but_never_gates(tmp_path):
    root = _retired_runner_repo(tmp_path)
    stamp = tgp._ms_to_iso_utc(NOW - 3_000_000)[:-1] + ".323482+00:00"
    tg._write(root / "state" / "testnet" / "loop.log",
              "beat off\n" + stamp + ' {"status": "flattened", "trigger": "sleeves", "failed": 0, "testnet": {"ran": "x"}}\nbeat off\n')
    soak = _track2(root)["testnet_soak"]
    assert soak["loop_log"] == {"present": True, "age_h": "0.83", "status": "flattened", "failed": 0}
    # A failing latest line is reported, and a garbled or absent log changes nothing about the gate.
    tg._write(root / "state" / "testnet" / "loop.log", stamp + ' {"status": "error", "failed": 4}\n')
    assert _track2(root)["testnet_soak"]["loop_log"]["status"] == "other"
    for garbage in ("\x00\x01 not a log", stamp + " {not json", "no timestamp {}"):
        tg._write(root / "state" / "testnet" / "loop.log", garbage)
        t2 = _track2(root)
        assert tg._gate_map(t2)["mainnet_testnet_soak"]["category"] == tgp.CATEGORY_SYSTEM_OK
    (root / "state" / "testnet" / "loop.log").unlink()
    assert _track2(root)["testnet_soak"]["loop_log"] == {"present": False, "age_h": None, "status": None, "failed": None}


# --------------------------------------------------------------------------------------------------------- pre-account dry run


def _pre_account_repo(tmp_path: Path, **dry_over) -> Path:
    """The GO fixture with no Hyperliquid address connected and the dry run exactly as it reads today."""
    root = tg._build_full_go_repo(tmp_path)
    _config_patch(root, address="", agent_address="")
    dry = {
        "ran": _iso_naive(600_000, ""), "ok": False, "preview": False, "equity": 5000.0, "cap_usd": 5000.0, "status": "traded",
        "orders": 38, "gross": 1.563, "sent": 20, "failed": 0, "held_back": ["LTC", "MON", "PAXG"], "under_min": [],
        "leverage_reads": {"cached": 0, "read": 0, "failed": 0, "skipped": 38},
    }
    dry.update(dry_over)
    tg._write_json(root / "state" / "mainnet" / "dry_run.json", dry)
    return root


def test_pf_a_pre_account_dry_run_is_an_owner_action_not_a_system_blocker(tmp_path):
    t2 = _track2(_pre_account_repo(tmp_path))
    gate = tg._gate_map(t2)["mainnet_dry_run"]
    assert gate["category"] == tgp.CATEGORY_OWNER_ACTION and gate["severity"] == tgp.SEVERITY_WARN and gate["ok"] is False
    assert gate["detail"] == ("Pre-account dry run fresh & 0 failed orders; connect real Hyperliquid address "
                              "so dry run reads live per-coin leverage")
    assert "Connect the real Hyperliquid account address" in gate["remediation"]
    dry = t2["dry_run"]
    assert dry["awaiting_account_address"] is True and dry["ok"] is False and dry["held_back_count"] == 3
    assert dry["leverage_reads"] == {"cached": 0, "read": 0, "failed": 0, "skipped": 38} and dry["failed"] == 0 and dry["orders"] == 38
    assert not [g for g in t2["gates"] if g["category"] == tgp.CATEGORY_SYSTEM_BLOCKER]
    assert t2["verdict"] == tgp.VERDICT_HOLD_OWNER_GATES


def test_pf_a_blank_or_missing_address_both_count_as_not_connected(tmp_path):
    root = _pre_account_repo(tmp_path)
    for patch in ({"address": "   "}, {"address": None}):
        _config_patch(root, **patch)
        assert tg._gate_map(_track2(root))["mainnet_dry_run"]["category"] == tgp.CATEGORY_OWNER_ACTION
    path = root / "state" / "mainnet" / "config.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    del doc["address"]
    tg._write_json(path, doc)
    assert tg._gate_map(_track2(root))["mainnet_dry_run"]["category"] == tgp.CATEGORY_OWNER_ACTION


@pytest.mark.parametrize("label,over", [
    ("stale", {"ran": "2026-11-26T01:00:00"}),
    ("future", {"ran": "2026-11-27T04:00:00"}),
    ("failed order", {"failed": 1}),
    ("failed count missing", {"failed": None}),
    ("zero orders", {"orders": 0, "leverage_reads": {"cached": 0, "read": 0, "failed": 0, "skipped": 0}}),
    ("preview", {"preview": True}),
    ("preview missing", {"preview": None}),
    ("status error", {"status": "error"}),
    ("status missing", {"status": None}),
    ("leverage was read", {"leverage_reads": {"cached": 0, "read": 1, "failed": 0, "skipped": 37}}),
    ("fewer skipped than orders", {"leverage_reads": {"cached": 0, "read": 0, "failed": 0, "skipped": 37}}),
    ("a leverage read failed", {"leverage_reads": {"cached": 0, "read": 0, "failed": 2, "skipped": 38}}),
    ("no leverage_reads", {"leverage_reads": None}),
    ("leverage_reads not an object", {"leverage_reads": "skipped"}),
    ("read count a bool", {"leverage_reads": {"cached": 0, "read": False, "failed": 0, "skipped": 38}}),
    ("gross over the limit", {"gross": 2.5}),
    ("gross missing", {"gross": None}),
    ("cap mismatch", {"cap_usd": 10000.0}),
    ("nothing held back", {"held_back": []}),
    ("ok is true", {"ok": True}),
    ("ok missing", {"ok": None}),
    ("held_back not a list", {"held_back": {"LTC": 1}}),
])
def test_pf_every_other_held_back_dry_run_is_still_a_system_blocker(tmp_path, label, over):
    t2 = _track2(_pre_account_repo(tmp_path, **over))
    gate = tg._gate_map(t2)["mainnet_dry_run"]
    assert gate["category"] == tgp.CATEGORY_SYSTEM_BLOCKER and gate["ok"] is False, label
    assert gate["detail"] != tgp.PRE_ACCOUNT_DRY_RUN_DETAIL and t2["dry_run"]["awaiting_account_address"] is False, label


def test_pf_with_a_connected_address_held_back_orders_are_a_real_blocker(tmp_path):
    root = _pre_account_repo(tmp_path)
    _config_patch(root, address="0x1234567890abcdef1234567890abcdef12345678", agent_address="0xfedcba0987654321fedcba0987654321fedcba09")
    gate = tg._gate_map(_track2(root))["mainnet_dry_run"]
    assert gate["category"] == tgp.CATEGORY_SYSTEM_BLOCKER and "held-back" in gate["detail"]
    tg._write_json(root / "state" / "mainnet" / "dry_run.json", {
        "ran": _iso_naive(600_000, ""), "ok": False, "preview": False, "cap_usd": 5000.0, "status": "traded", "orders": 38, "gross": 1.5,
        "failed": 0, "held_back": ["LTC"], "leverage_reads": {"cached": 0, "read": 30, "failed": 0, "skipped": 8}})
    assert tg._gate_map(_track2(root))["mainnet_dry_run"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


def test_pf_without_a_valid_config_the_missing_address_cannot_be_established(tmp_path):
    root = _pre_account_repo(tmp_path)
    (root / "state" / "mainnet" / "config.json").write_text("{not json", encoding="utf-8")
    t2 = _track2(root)
    assert tg._gate_map(t2)["mainnet_dry_run"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER
    assert tg._gate_map(t2)["mainnet_config_limits"]["category"] == tgp.CATEGORY_SYSTEM_BLOCKER


def test_pf_the_clean_dry_run_path_is_unchanged(tmp_path):
    root = tg._build_full_go_repo(tmp_path)
    gate = tg._gate_map(_track2(root))["mainnet_dry_run"]
    assert gate["category"] == tgp.CATEGORY_SYSTEM_OK and gate["ok"] is True and gate["detail"].startswith("Dry run passed")
    assert _track2(root)["dry_run"]["awaiting_account_address"] is False


# ---------------------------------------------------------------------------------------------------------- summary and verdict


def test_pf_offline_sample_reports_ready_for_owner_account_connection():
    snap = tgp.build_offline_sample_snapshot()
    s = snap["summary"]
    assert snap["overall_verdict"] == tgp.VERDICT_HOLD_OWNER_GATES and snap["system_blockers"] == []
    assert s["system_blockers_count"] == 0 and s["pre_account_engineering_ready"] is True
    assert s["readiness_state"] == tgp.READINESS_STATE_ACCOUNT == "READY_FOR_OWNER_ACCOUNT_CONNECTION"
    assert s["system_blocker_count"] == 0                                              # the existing field is untouched
    assert tgp.verify_tuesday_golive_snapshot(snap) is True


def test_pf_summary_covers_all_green_ready_and_blocked(tmp_path):
    root = tg._build_full_go_repo(tmp_path)
    green = tgp.build_tuesday_golive_snapshot(root, now_ms=NOW)
    assert green["overall_verdict"] == tgp.VERDICT_GO
    assert (green["summary"]["pre_account_engineering_ready"], green["summary"]["readiness_state"]) == (True, "ALL_GATES_GREEN")
    (root / "state" / "mainnet" / "ARMED").unlink()
    ready = tgp.build_tuesday_golive_snapshot(root, now_ms=NOW)
    assert ready["overall_verdict"] == tgp.VERDICT_HOLD_OWNER_GATES and ready["summary"]["readiness_state"] == "READY_FOR_OWNER_ACCOUNT_CONNECTION"
    tg._write(root / "state" / "mainnet" / "HALT", "paused\n")
    blocked = tgp.build_tuesday_golive_snapshot(root, now_ms=NOW)
    s = blocked["summary"]
    assert blocked["overall_verdict"] == tgp.VERDICT_BLOCKED_SYSTEM_FAULTS and s["pre_account_engineering_ready"] is False
    assert s["system_blockers_count"] == s["system_blocker_count"] >= 1 and s["readiness_state"] == "BLOCKED_SYSTEM_FAULTS"
    for snap in (green, ready, blocked):
        assert tgp.verify_tuesday_golive_snapshot(snap) is True


def test_pf_the_real_pre_account_picture_has_no_system_blocker_and_only_owner_items(tmp_path):
    root = _retired_runner_repo(tmp_path)
    dry = json.loads((root / "state" / "mainnet" / "dry_run.json").read_text(encoding="utf-8"))
    dry.update(ok=False, status="traded", orders=38, gross=1.563, held_back=["LTC", "MON"],
               leverage_reads={"cached": 0, "read": 0, "failed": 0, "skipped": 38})
    tg._write_json(root / "state" / "mainnet" / "dry_run.json", dry)
    _config_patch(root, address="", agent_address="")
    (root / "state" / "mainnet" / "ARMED").unlink()
    snap = tgp.build_tuesday_golive_snapshot(root, now_ms=NOW)
    assert snap["system_blockers"] == [] and snap["overall_verdict"] == tgp.VERDICT_HOLD_OWNER_GATES
    assert snap["summary"]["pre_account_engineering_ready"] is True
    owner_ids = [g["gate_id"] for g in snap["owner_checklist"]]
    assert {"mainnet_dry_run", "mainnet_runner_alignment", "mainnet_armed"} <= set(owner_ids)
    assert tgp.verify_tuesday_golive_snapshot(snap) is True


def test_pf_the_verifier_rejects_inconsistent_additive_summary_fields(tmp_path):
    snap = tgp.build_offline_sample_snapshot()

    def resealed(mutate):
        forged = json.loads(json.dumps(snap))
        mutate(forged["summary"])
        body = {k: val for k, val in forged.items() if k != "content_sha256"}
        forged["content_sha256"] = hashlib.sha256(tgp._canonical_json(body)).hexdigest()
        return forged

    assert tgp.verify_tuesday_golive_snapshot(resealed(lambda s: None)) is True
    assert tgp.verify_tuesday_golive_snapshot(resealed(lambda s: s.update(pre_account_engineering_ready=False))) is False
    assert tgp.verify_tuesday_golive_snapshot(resealed(lambda s: s.update(system_blockers_count=3))) is False
    assert tgp.verify_tuesday_golive_snapshot(resealed(lambda s: s.update(system_blockers_count=False))) is False
    # A snapshot written before these fields existed still verifies.
    assert tgp.verify_tuesday_golive_snapshot(resealed(lambda s: [s.pop(k) for k in (
        "pre_account_engineering_ready", "system_blockers_count", "readiness_state")])) is True


def test_pf_snapshot_is_deterministic_secret_free_and_the_cli_reports_the_new_flag(tmp_path, capsys):
    root = _pre_account_repo(tmp_path)
    one = tgp.build_tuesday_golive_snapshot(root, now_ms=NOW)
    assert one == tgp.build_tuesday_golive_snapshot(root, now_ms=NOW)
    assert tgp.verify_tuesday_golive_snapshot(one) is True
    assert not [x for x in _walk(one) if isinstance(x, float)]
    out = tmp_path / "out" / "tuesday_golive.json"
    assert tgp.main(["--root", str(root), "--out", str(out), "--now-ms", str(NOW)]) == 0
    assert "pre_account_ready=" in capsys.readouterr().out


# =========================================================================================================================
# 4. Lane A guard for all three engines
# =========================================================================================================================


@pytest.mark.parametrize("relative", ["apex/tuesday_golive_preflight.py", "apex/live_funding_readiness_verifier.py",
                                      "apex/zero_collateral_golive_readiness.py"])
def test_engines_stay_pure_lane_a_and_never_import_runtime_modules(relative):
    tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
    imported = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            imported.append(("." * node.level) + (node.module or ""))
    assert not [m for m in imported if m == "apex.live" or m.startswith("apex.live.") or m.startswith(".")]
    banned = {"subprocess", "socket", "requests", "urllib", "http", "importlib", "pickle", "ctypes", "shelve", "asyncio", "shutil", "runpy"}
    assert not [m for m in imported if m.split(".")[0] in banned]
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"eval", "exec", "compile", "__import__"}


def test_the_engines_keep_their_lane_a_flags():
    from apex import zero_collateral_golive_readiness as zcgr
    for module in (tgp, v, zcgr):
        assert module.PAPER_SHADOW_ONLY is True and module.LIVE_ORDER_CAPABLE is False
    assert tgp.THREE_PLANE_ISOLATED is True
    assert tgp.VALID_VERDICTS == frozenset({"GO", "HOLD_OWNER_GATES", "BLOCKED_SYSTEM_FAULTS"})
