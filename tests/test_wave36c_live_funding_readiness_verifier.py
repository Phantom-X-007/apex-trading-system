"""Wave 36-C: the read-only pre-funding gate and the 21-switch audit. Lane A only.

Every scenario runs against a synthetic repository in tmp_path, so the gate is tested against exactly the facts each test states, and
against the real repository only where the test says so (the real switch file, core files and registered constants).
"""
import ast
import builtins
import io
import json
import os
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from apex import live_funding_readiness_verifier as v
from apex.live_funding_readiness_verifier import (
    CATALOG_NAMES, CORE_FILES, KEEP_OFF, KEEP_OFF_NAMES, OMS_SWITCH_CATALOG, REASON_TEXT, REMEDIATION, TIER_1, TIER_1_NAMES,
    TIER_2, TIER_2_NAMES, audit_oms_switches_source, build_live_funding_readiness_snapshot, redact_text, render_oms_switch_table,
)

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "apex" / "live_funding_readiness_verifier.py"
DOC = ROOT / "docs" / "pending" / "WAVE36C_OMS_SWITCHES_AND_FUNDING_CHECKLIST.md"
NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
NOW_MS = int(NOW.timestamp() * 1000)
HOUR_MS = 3_600_000

WALLET_A = "0x" + "a" * 40
WALLET_B = "0x" + "b" * 40
BASE58 = "So11111111111111111111111111111111111111112"
SAMPLES = [WALLET_A, WALLET_B, BASE58, "https://rpc.example/?token=abc", r"C:\Users\Private\key.pem", "/home/owner/key"]


# ------------------------------------------------------------------------------------------------------------------ fixtures


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _oms_text(on=(), extra="", skip=(), omit_future=False) -> str:
    lines = [] if omit_future else ["from __future__ import annotations"]
    for name in CATALOG_NAMES:
        if name not in skip:
            lines.append(f"{name} = {name in on}")
    lines += ["MID_MAX_AGE_S = 10.0", "STAGGER_WINDOW_MIN = 20", extra]
    return "\n".join(lines) + "\n"


STACK_EXEC = "NET_CRYPTO_CAP, NET_XYZ_CAP = 0.10, 0.10\nFADE_RAMP_STEPS = (0.07, 0.25, 0.50, 1.00)\nFADE_RAMP_DEFAULT_STEP = 1\n"
MAINNET = ('MAX_GROSS, MAX_COIN, MAX_TURNOVER = 2.0, 0.05, 4.0\n'
           'DEFAULTS = {"cap_usd": 5000.0, "max_dd": 0.10, "max_day": 0.03, "runner": "stack_combo", "exch_stops": False}\n')
EXECUTION = 'CCXT_QUIET = {"builderFee": False, "refSet": True}\n'


def _repo(tmp_path, *, on=(), oms=None, stack=STACK_EXEC, mainnet=MAINNET, execution=EXECUTION, drop=()) -> Path:
    root = tmp_path / "repo"
    for rel in CORE_FILES:
        if rel in drop:
            continue
        text = {"apex/live/stack_exec.py": stack, "apex/live/mainnet.py": mainnet, "apex/desk/execution.py": execution}.get(rel, "pass\n")
        _write(root / rel, text)
    if oms is not False:
        _write(root / "apex/live/oms_switches.py", _oms_text(on) if oms is None else oms)
    return root


GREEN_ON = TIER_1_NAMES + TIER_2_NAMES


def _iso(hours_ago=0.0) -> str:
    return (NOW - timedelta(hours=hours_ago)).replace(tzinfo=None).isoformat(timespec="seconds")


def _audit(passed=7, violations=0):
    names = ("hardcoded_secrets", "static_v2_external_urls", "static_v2_xss", "unsafe_python_calls",
             "server_security_headers", "viewer_isolation", "strategy_purity")
    return {"ok": violations == 0 and passed == 7,
            "checks": {n: {"passed": i < passed, "files_scanned": 3, "violations": 0 if i < passed else violations}
                       for i, n in enumerate(names)}}


def _dry(**kw):
    base = {"ran": _iso(1), "ok": True, "preview": False, "orders": 12, "failed": 0, "held_back": [], "cap_usd": 30000.0}
    return {**base, **kw}


def _runners(**kw):
    ok = {"at_ms": NOW_MS - 60_000, "healthy": True}
    rows = {"stack_testnet": dict(ok), "fast_watch": dict(ok), "quiet_alert": dict(ok), "twin_exec": {**ok, "twin_mismatch": False}}
    for key, value in kw.items():
        rows[key] = value
    return rows


def _plane(**kw):
    base = {"apex_account_mode": "unified", "builder_account_mode": "standard", "apex_address": WALLET_A, "builder_address": WALLET_B,
            "customer_order_fields_read": False, "shared_keys_hosts_state": False}
    return {**base, **kw}


def _config(**kw):
    return {**{"cap_usd": 30000, "max_dd": 0.10, "max_day": 0.03, "exch_stops": True, "runner": "stack_combo", "address": WALLET_A}, **kw}


def _good(**kw):
    ev = {"security_audit": _audit(), "armed_present": False, "mainnet_config": _config(), "dry_run": _dry(),
          "testnet_runners": _runners(), "three_plane": _plane()}
    ev.update(kw)
    return ev


def clean_linkage_reader(body):
    """W65 R-103 fixture: the public Hyperliquid linkage of an unlinked master (no network; tests mock the reader)."""
    return {"userRole": {"role": "user"}, "subAccounts": None, "extraAgents": [], "approvedBuilders": []}[body["type"]]


def clean_linkage_capture(observed_at_ms=None):
    """The same clean answers as an apex.hl_linkage_capture.v1 file (what the owner captures at arm time)."""
    clean = {"userRole": {"role": "user"}, "subAccounts": None, "extraAgents": [], "approvedBuilders": []}
    return {"schema": "apex.hl_linkage_capture.v1", "observed_at_ms": NOW_MS if observed_at_ms is None else observed_at_ms,
            "answers": {WALLET_A: clean, WALLET_B: {"userRole": {"role": "user"}}}}


def _build(root, evidence=None, state=None, linkage_reader=clean_linkage_reader):
    return build_live_funding_readiness_snapshot(root, state if state is not None else root.parent / "no_state", now_ms=NOW_MS,
                                                 evidence=evidence, linkage_reader=linkage_reader)


def _check(snapshot, prefix):
    rows = [c for c in snapshot["checks"] if c["check_id"].startswith(prefix)]
    assert len(rows) == 1
    return rows[0]


def _canonical(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str).encode("ascii")


def _walk(value):
    yield value
    if isinstance(value, dict):
        for k, item in value.items():
            yield k
            yield from _walk(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _walk(item)


@pytest.fixture
def green(tmp_path):
    return _repo(tmp_path, on=GREEN_ON)


# ------------------------------------------------------------------------------------------------------- contract and seal


def test_schema_flags_seal_and_determinism(green):
    snap = _build(green, _good())
    assert snap["schema"] == "apex.live_funding_readiness.v1"
    assert (snap["execution_mode"], snap["paper_shadow_only"], snap["live_order_capable"]) == ("PAPER_SHADOW_ONLY", True, False)
    assert v.PAPER_SHADOW_ONLY is True and v.LIVE_ORDER_CAPABLE is False and v.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert snap["viewer_safe"] is True
    assert snap["authorizes_capital"] is False and snap["arming_performed"] is False and snap["oms_switches_edited"] is False
    unsigned = {k: val for k, val in snap.items() if k != "snapshot_sha256"}
    import hashlib
    assert snap["snapshot_sha256"] == hashlib.sha256(_canonical(unsigned)).hexdigest()
    assert snap == _build(green, _good())
    assert _build(green, _good(dry_run=_dry(orders=13)))["snapshot_sha256"] != snap["snapshot_sha256"]


def test_money_is_decimal_and_no_float_escapes(green):
    snap = _build(green, _good(mainnet_config=_config(cap_usd=29999.5)))
    assert not [x for x in _walk(snap) if isinstance(x, float)]
    risk = _check(snap, "C08")["evidence"]
    assert isinstance(risk["cap_usd"], Decimal) and risk["cap_usd"] == Decimal("29999.5")
    assert isinstance(risk["net_xyz_cap"], Decimal) and risk["net_xyz_cap"] == Decimal("0.10")
    assert risk["weekend_fade_step_1_share_pct"] == Decimal("25.00")
    assert isinstance(_check(snap, "C07")["evidence"]["age_hours"], Decimal)


def test_now_ms_must_be_a_positive_int(green):
    for bad in (0, -1, 1.5, True):
        with pytest.raises(ValueError):
            build_live_funding_readiness_snapshot(green, green / "state", now_ms=bad)


def test_every_check_has_a_title_remediation_and_stage_labels(green):
    snap = _build(green, _good())
    assert [c["check_id"][:3] for c in snap["checks"]] == [f"C{i:02d}" for i in range(1, 12)]
    assert set(REMEDIATION) == {c["check_id"] for c in snap["checks"]}
    for check in snap["checks"]:
        assert check["required_for"] and check["title"] and check["status"] in {v.PASS, v.FAIL, v.UNVERIFIED, v.OWNER_ACTION}
        assert (check["remediation"] == "") == (check["status"] == v.PASS)


# --------------------------------------------------------------------------------------------------- source-level guarantees


def _module_tree():
    return ast.parse(MODULE.read_text(encoding="utf-8"))


def test_verifier_never_imports_live_or_runtime_modules():
    imported = []
    for node in ast.walk(_module_tree()):
        if isinstance(node, ast.Import):
            imported += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            imported.append(("." * node.level) + (node.module or ""))
    assert not [m for m in imported if m == "apex.live" or m.startswith("apex.live.") or m.startswith(".")]
    banned = {"subprocess", "socket", "requests", "urllib", "http", "importlib", "pickle", "ctypes", "shelve", "asyncio", "shutil", "runpy"}
    assert not [m for m in imported if m.split(".")[0] in banned]
    assert "apex.security_audit" in imported            # the CLI-only convenience, imported lazily inside one function
    top_level = [n for n in _module_tree().body if isinstance(n, (ast.Import, ast.ImportFrom))]
    assert not [n for n in top_level if isinstance(n, ast.ImportFrom) and (n.module or "").startswith("apex")]


def test_verifier_has_no_dynamic_execution_or_write_calls():
    forbidden_names = {"eval", "exec", "compile", "__import__"}
    forbidden_attrs = {"write_text", "write_bytes", "unlink", "rmdir", "mkdir", "rename", "replace_file", "touch", "remove", "chmod",
                       "symlink_to", "makedirs", "system", "popen"}
    for node in ast.walk(_module_tree()):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_names
                assert node.func.id != "open"
            if isinstance(node.func, ast.Attribute):
                assert node.func.attr not in forbidden_attrs
                if node.func.attr == "open":
                    assert [a.value for a in node.args if isinstance(a, ast.Constant)] == ["rb"]


def test_reason_codes_all_have_catalog_text():
    used = set()
    for node in ast.walk(_module_tree()):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "append" \
                and isinstance(node.func.value, ast.Name) and node.func.value.id in {"codes", "row_codes"}:
            used |= {a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str)}
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_result":
            for arg in node.args:
                used |= {c.value for c in ast.walk(arg) if isinstance(c, ast.Constant) and isinstance(c.value, str)
                         and re.fullmatch(r"[A-Z][A-Z0-9_]{4,}", c.value)}
    used = {c for c in used if c in REASON_TEXT or re.fullmatch(r"[A-Z0-9_]+", c)} - set(v._TITLES) - {
        "PASS", "FAIL", "UNVERIFIED", "OWNER_ACTION", "STAT_ONLY", "SUPPLIED_FACT", "NOT_INSPECTED"}
    assert used and used <= set(REASON_TEXT)
    for text in REASON_TEXT.values():
        assert text and text.isascii() and "|" not in text


# -------------------------------------------------------------------------------------------------------- the switch catalog


def test_catalog_is_exactly_the_21_switches_of_the_real_file():
    tree = ast.parse((ROOT / "apex/live/oms_switches.py").read_text(encoding="utf-8"))
    file_names = [t.id for n in tree.body if isinstance(n, ast.Assign) for t in n.targets
                  if isinstance(t, ast.Name) and isinstance(n.value, ast.Constant) and type(n.value.value) is bool]
    assert list(CATALOG_NAMES) == file_names and len(file_names) == 21 and len(set(file_names)) == 21


def test_real_oms_file_ships_the_owners_launch_posture_and_gate_reads_it_without_importing():
    """Owner launch sign-off 2026-12-01: 19 of 21 ON. OWNED_RETRY and PRUNE_ACCOUNTED_FILLS are ON (tuesday_golive_preflight's critical
    18) though this catalog's recommendation files them Keep OFF: C10 reports them as owner-signed ON, not as a Keep OFF breach."""
    audit = audit_oms_switches_source((ROOT / "apex/live/oms_switches.py").read_text(encoding="utf-8"))
    assert audit["issues"] == [] and len(audit["switches"]) == 21
    assert {n for n, on in audit["switches"].items() if not on} == {"STAGGER_FULL_PASS", "TESTNET_HALT_PER_ORDER"}
    assert all(audit["switches"][n] for n in TIER_1_NAMES + TIER_2_NAMES)
    assert audit["optional"] == {}


def test_keep_off_switches_the_owner_signed_on_pass_c10_and_any_other_still_needs_review(tmp_path):
    """The owner's signed launch posture (tuesday_golive_preflight.LAUNCH_POSTURE_ON) turns OWNED_RETRY and PRUNE_ACCOUNTED_FILLS ON though
    this catalog recommends Keep OFF. With exactly that posture C10 passes and names them as owner-signed; a Keep OFF switch the posture
    does not turn ON (STAGGER_FULL_PASS) is still an owner review, and the catalog, its table and the pending doc are unchanged."""
    from apex.tuesday_golive_preflight import LAUNCH_POSTURE_OFF, LAUNCH_POSTURE_ON
    assert set(LAUNCH_POSTURE_ON) == set(GREEN_ON) | {"OWNED_RETRY", "PRUNE_ACCOUNTED_FILLS"}
    assert set(LAUNCH_POSTURE_OFF) == set(KEEP_OFF_NAMES) - {"OWNED_RETRY", "PRUNE_ACCOUNTED_FILLS"}
    snap = _build(_repo(tmp_path / "posture", on=LAUNCH_POSTURE_ON), _good())
    c10 = _check(snap, "C10")
    assert c10["status"] == v.PASS and c10["reason_codes"] == [] and c10["evidence"]["keep_off_enabled"] == []
    assert c10["evidence"]["keep_off_owner_signed_on"] == ["OWNED_RETRY", "PRUNE_ACCOUNTED_FILLS"]
    assert snap["oms_switch_audit"]["keep_off"]["owner_signed_on"] == ["OWNED_RETRY", "PRUNE_ACCOUNTED_FILLS"]
    rows = {r["name"]: r for r in snap["oms_switch_audit"]["switches"]}
    assert rows["OWNED_RETRY"]["action_needed"] == rows["PRUNE_ACCOUNTED_FILLS"]["action_needed"] == "NONE_OWNER_SIGNED_ON"
    extra = _build(_repo(tmp_path / "extra", on=tuple(LAUNCH_POSTURE_ON) + ("STAGGER_FULL_PASS",)), _good())
    c10x = _check(extra, "C10")
    assert c10x["status"] == v.OWNER_ACTION and c10x["reason_codes"] == ["OMS_KEEP_OFF_ENABLED"]
    assert c10x["evidence"]["keep_off_enabled"] == ["STAGGER_FULL_PASS"]


def test_tier_split_is_13_4_4_and_follows_the_stated_rule():
    assert (len(TIER_1_NAMES), len(TIER_2_NAMES), len(KEEP_OFF_NAMES)) == (13, 4, 4)
    assert set(TIER_2_NAMES) == {"CYCLE_ID_SUFFIX", "CARRY_NET_CAPS", "STEPPED_REENTRY", "CANONICAL_SPOT_ONLY"}
    assert set(KEEP_OFF_NAMES) == {"STAGGER_FULL_PASS", "OWNED_RETRY", "PRUNE_ACCOUNTED_FILLS", "TESTNET_HALT_PER_ORDER"}
    for s in OMS_SWITCH_CATALOG:
        if s.scope == "TESTNET_ONLY":
            assert s.tier == KEEP_OFF                      # zero mainnet capital effect: never part of the funding sign-off
        if any(d in s.drill for d in ("DR3", "DR4", "DR5", "DR6")):
            assert s.tier == TIER_1                        # the drills that gate Track 2 need these ON before arming
    assert _cat("DAY_STOP_ACROSS_GAP").requires == ("TRANSFER_ADJUST",)


def _cat(name):
    return next(s for s in OMS_SWITCH_CATALOG if s.name == name)


def test_catalog_text_is_clean_for_a_markdown_table():
    for s in OMS_SWITCH_CATALOG:
        for text in (s.guards, s.friction, s.drill, s.runbook, s.source, s.scope):
            assert text and text.isascii() and "|" not in text and "\n" not in text
        assert s.friction_level in {"NONE", "LOW", "MEDIUM"} and s.tier in {TIER_1, TIER_2, KEEP_OFF}
        assert s.scope in {"MAINNET", "MAINNET_AND_TESTNET", "TESTNET_ONLY", "MULTI_HOST"}
        assert all(r in CATALOG_NAMES for r in s.requires)
        assert redact_text(s.guards + s.friction) == s.guards + s.friction


def test_table_has_a_row_per_switch_and_pending_doc_embeds_it_verbatim():
    table = render_oms_switch_table()
    assert len(table.splitlines()) == 23 and all(f"`{n}`" in table for n in CATALOG_NAMES)
    text = DOC.read_text(encoding="utf-8")
    assert table in text
    assert "13 Tier 1" in text and "4 Tier 2" in text and "4 Keep OFF" in text
    assert "oms_switches.py" in text and "never" in text.lower()


# ------------------------------------------------------------------------------------------------------- C01 core files


def test_real_core_files_are_present_parse_and_fingerprint():
    snap = build_live_funding_readiness_snapshot(ROOT, ROOT.parent / "no_state_here", now_ms=NOW_MS)
    c01 = _check(snap, "C01")
    assert c01["status"] == v.PASS and c01["evidence"]["files_present_and_parseable"] == 16
    assert re.fullmatch(r"[0-9a-f]{64}", c01["evidence"]["core_manifest_sha256"])
    assert c01["reason_codes"] == ["CORE_MANIFEST_UNPINNED"] and c01["evidence"]["pinned_manifest_matches"] is None
    pinned = build_live_funding_readiness_snapshot(ROOT, ROOT.parent / "no_state_here", now_ms=NOW_MS, evidence={
        "expected_core_manifest_sha256": c01["evidence"]["core_manifest_sha256"]})
    assert _check(pinned, "C01")["evidence"]["pinned_manifest_matches"] is True and _check(pinned, "C01")["reason_codes"] == []


def test_core_manifest_ignores_line_endings_but_not_content():
    a = v.core_manifest_sha256({"x.py": b"a = 1\nb = 2\n"})
    assert a == v.core_manifest_sha256({"x.py": b"a = 1\r\nb = 2\r\n"})
    assert a != v.core_manifest_sha256({"x.py": b"a = 1\nb = 3\n"})
    assert a != v.core_manifest_sha256({"y.py": b"a = 1\nb = 2\n"})


def test_missing_empty_or_unparseable_core_file_fails_and_blocks_funding(tmp_path):
    root = _repo(tmp_path, on=GREEN_ON, drop=("apex/live/order_gate.py",))
    snap = _build(root, _good())
    assert _check(snap, "C01")["status"] == v.FAIL and snap["stages"]["stage_3_funded_hyperliquid_core"]["verdict"] == v.BLOCKED
    _write(root / "apex/live/inflight.py", "def broken(:\n")
    assert "SOURCE_SYNTAX_ERROR" in _check(_build(root, _good()), "C01")["reason_codes"]
    _write(root / "apex/live/reconcile.py", "   \n")
    assert "CORE_FILE_MISSING" in _check(_build(root, _good()), "C01")["reason_codes"]


def test_pinned_manifest_drift_fails(green):
    snap = _build(green, _good(expected_core_manifest_sha256="0" * 64))
    assert _check(snap, "C01")["status"] == v.FAIL and _check(snap, "C01")["reason_codes"] == ["CORE_MANIFEST_DRIFT"]


# ----------------------------------------------------------------------------------------------------------- C02 security


def test_security_audit_needs_exactly_seven_passing_checks_and_zero_violations(green):
    assert _check(_build(green, _good()), "C02")["status"] == v.PASS
    assert _check(_build(green, _good(security_audit=None)), "C02")["status"] == v.UNVERIFIED
    assert _check(_build(green, _good(security_audit="PASS")), "C02")["status"] == v.UNVERIFIED
    for bad in (_audit(passed=6, violations=2), _audit(passed=0, violations=9)):
        c02 = _check(_build(green, _good(security_audit=bad)), "C02")
        assert c02["status"] == v.FAIL and c02["reason_codes"] == ["SECURITY_AUDIT_FAILED"]
    six = _audit()
    six["checks"].pop("strategy_purity")
    assert _check(_build(green, _good(security_audit=six)), "C02")["reason_codes"] == ["SECURITY_AUDIT_SHAPE"]
    dishonest = _audit()
    dishonest["ok"] = False
    assert _check(_build(green, _good(security_audit=dishonest)), "C02")["status"] == v.FAIL
    junk = _audit()
    junk["checks"]["viewer_isolation"]["violations"] = "0"
    assert _check(_build(green, _good(security_audit=junk)), "C02")["status"] == v.FAIL


# --------------------------------------------------------------------------------------------------------- C03 disarmed


def test_armed_file_is_only_statted_never_opened(tmp_path, monkeypatch):
    state = tmp_path / "state"
    _write(state / "mainnet" / "ARMED", "arm record that must never be read")
    guarded = {"io.open": io.open, "builtins.open": builtins.open, "os.open": os.open}

    def guard(name):
        real = guarded[name]

        def wrapper(file, *a, **k):
            assert "ARMED" not in str(file), "the gate opened ARMED"
            return real(file, *a, **k)
        return wrapper

    monkeypatch.setattr(io, "open", guard("io.open"))
    monkeypatch.setattr(builtins, "open", guard("builtins.open"))
    monkeypatch.setattr(os, "open", guard("os.open"))
    root = _repo(tmp_path, on=GREEN_ON)
    snap = _build(root, {k: val for k, val in _good().items() if k != "armed_present"}, state=state)
    c03 = _check(snap, "C03")
    assert c03["status"] == v.FAIL and c03["reason_codes"] == ["ARMED_PRESENT"] and c03["evidence"]["inspected_by"] == "STAT_ONLY"
    (state / "mainnet" / "ARMED").unlink()
    c03 = _check(_build(root, {k: val for k, val in _good().items() if k != "armed_present"}, state=state), "C03")
    assert c03["status"] == v.PASS and c03["evidence"]["armed_file_present"] is False


def test_absent_state_dir_is_unverified_not_disarmed(green):
    c03 = _check(_build(green, {}), "C03")
    assert c03["status"] == v.UNVERIFIED and c03["reason_codes"] == ["STATE_DIR_ABSENT"] and c03["evidence"]["armed_file_present"] is None
    assert _check(_build(green, {"armed_present": True}), "C03")["status"] == v.FAIL
    assert _check(_build(green, {"armed_present": "no"}), "C03")["status"] == v.UNVERIFIED     # only a real bool is a fact


# ------------------------------------------------------------------------------------------------------ C04 / C05 isolation


def test_account_isolation_needs_unified_apex_standard_builder_and_distinct_addresses(green):
    assert _check(_build(green, _good()), "C04")["status"] == v.PASS
    same = _check(_build(green, _good(three_plane=_plane(builder_address=WALLET_A.upper().replace("0X", "0x")))), "C04")
    assert same["status"] == v.FAIL and "ADDRESSES_IDENTICAL" in same["reason_codes"]
    for bad in (_plane(apex_account_mode="standard"), _plane(builder_account_mode="unified")):
        c04 = _check(_build(green, _good(three_plane=bad)), "C04")
        assert c04["status"] == v.FAIL and "ISOLATION_VIOLATED" in c04["reason_codes"]
    missing = _plane()
    del missing["builder_address"]
    assert _check(_build(green, _good(three_plane=missing)), "C04")["status"] == v.UNVERIFIED
    assert _check(_build(green, _good(three_plane=_plane(builder_address="not an address"))), "C04")["reason_codes"].count("ADDRESS_INVALID") == 1
    from_config = _plane()
    del from_config["apex_address"]
    assert _check(_build(green, _good(three_plane=from_config)), "C04")["status"] == v.PASS          # falls back to the config address


def test_operational_isolation_reads_the_builder_fee_setting_statically(tmp_path):
    root = _repo(tmp_path, on=GREEN_ON)
    c05 = _check(_build(root, _good()), "C05")
    assert c05["status"] == v.PASS and c05["evidence"]["apex_pays_no_builder_fee"] is True
    fee_root = _repo(tmp_path / "fee", on=GREEN_ON, execution='CCXT_QUIET = {"builderFee": True}\n')
    assert _check(_build(fee_root, _good()), "C05")["status"] == v.FAIL
    odd = _repo(tmp_path / "odd", on=GREEN_ON, execution="CCXT_QUIET = dict(builderFee=False)\n")
    assert _check(_build(odd, _good()), "C05")["status"] == v.UNVERIFIED
    for bad in (_plane(customer_order_fields_read=True), _plane(shared_keys_hosts_state=True)):
        assert _check(_build(root, _good(three_plane=bad)), "C05")["status"] == v.FAIL
    unknown = _plane()
    del unknown["shared_keys_hosts_state"]
    assert _check(_build(root, _good(three_plane=unknown)), "C05")["status"] == v.UNVERIFIED
    assert _check(_build(root, _good(three_plane=_plane(customer_order_fields_read="no"))), "C05")["status"] == v.UNVERIFIED


# ------------------------------------------------------------------------------------------------------- C06 testnet loops


def test_all_four_loops_fresh_and_healthy_pass(green):
    c06 = _check(_build(green, _good()), "C06")
    assert c06["status"] == v.PASS and [r["runner"] for r in c06["evidence"]["runners"]] == [
        "stack_testnet", "fast_watch", "quiet_alert", "twin_exec"]
    assert c06["evidence"]["parity"]["twin_book_matches_venue"] is True


@pytest.mark.parametrize("runner,age_ms", [("stack_testnet", 2 * HOUR_MS), ("fast_watch", 30 * 60_000), ("quiet_alert", 15 * 60_000),
                                           ("twin_exec", 2 * HOUR_MS)])
def test_each_loop_has_its_own_freshness_window(green, runner, age_ms):
    at_limit = _runners(**{runner: {"at_ms": NOW_MS - age_ms, "healthy": True, "twin_mismatch": False}})
    assert _check(_build(green, _good(testnet_runners=at_limit)), "C06")["status"] == v.PASS
    stale = _runners(**{runner: {"at_ms": NOW_MS - age_ms - 1, "healthy": True, "twin_mismatch": False}})
    c06 = _check(_build(green, _good(testnet_runners=stale)), "C06")
    assert c06["status"] == v.FAIL and "RUNNER_STALE" in c06["reason_codes"]


def test_unhealthy_future_missing_and_mismatched_loops(green):
    unhealthy = _runners(fast_watch={"at_ms": NOW_MS, "healthy": False})
    assert "RUNNER_UNHEALTHY" in _check(_build(green, _good(testnet_runners=unhealthy)), "C06")["reason_codes"]
    future = _runners(quiet_alert={"at_ms": NOW_MS + 10 * 60_000, "healthy": True})
    assert "RUNNER_TIMESTAMP_INVALID" in _check(_build(green, _good(testnet_runners=future)), "C06")["reason_codes"]
    missing = _runners(twin_exec={})
    c06 = _check(_build(green, _good(testnet_runners=missing)), "C06")
    assert c06["status"] == v.UNVERIFIED and c06["reason_codes"] == ["RUNNER_MISSING"]
    mismatch = _runners(twin_exec={"at_ms": NOW_MS, "healthy": True, "twin_mismatch": True})
    c06 = _check(_build(green, _good(testnet_runners=mismatch)), "C06")
    assert c06["status"] == v.FAIL and "RUNNER_TWIN_MISMATCH" in c06["reason_codes"] and c06["evidence"]["parity"]["twin_book_matches_venue"] is False
    one_bad_one_missing = _runners(fast_watch={"at_ms": NOW_MS, "healthy": False}, twin_exec={})
    assert _check(_build(green, _good(testnet_runners=one_bad_one_missing)), "C06")["status"] == v.FAIL      # FAIL outranks UNVERIFIED


def test_halt_parity_gap_is_reported_from_the_switch_file(tmp_path):
    off = _build(_repo(tmp_path / "a"), _good())
    on = _build(_repo(tmp_path / "b", on=("TESTNET_HALT_PER_ORDER",)), _good())
    assert _check(off, "C06")["evidence"]["parity"]["halt_parity_gap_vs_mainnet"] is True
    assert _check(on, "C06")["evidence"]["parity"]["halt_parity_gap_vs_mainnet"] is False
    assert _check(off, "C06")["status"] == v.PASS                  # informational: a gap on a testnet-only switch never blocks funding


def test_loops_are_read_from_their_own_status_files(green, tmp_path):
    state = tmp_path / "state"
    _write(state / "hl_core_exec/stack_combo/testnet/testnet_status.json", json.dumps({"ran": _iso(0.1), "status": "ok"}))
    _write(state / "hl_core_exec/fast_watch.json", json.dumps({"ran": _iso(0.1), "status": "ok", "loop": True}))
    _write(state / "mainnet/quiet_alert.json", json.dumps({"checked": _iso(0.05), "status": "off"}))
    _write(state / "twin_exec/status.json", json.dumps({"ran": _iso(0.1), "connected": True, "halt": False, "mismatch": None}))
    ev = {k: val for k, val in _good().items() if k != "testnet_runners"}
    assert _check(_build(green, ev, state=state), "C06")["status"] == v.PASS
    _write(state / "hl_core_exec/stack_combo/testnet/REFUSED", "x")
    c06 = _check(_build(green, ev, state=state), "C06")
    assert c06["status"] == v.FAIL and "RUNNER_UNHEALTHY" in c06["reason_codes"]
    (state / "hl_core_exec/stack_combo/testnet/REFUSED").unlink()
    _write(state / "twin_exec/status.json", json.dumps({"ran": _iso(0.1), "connected": True, "halt": False, "mismatch": {"x": 1}}))
    assert "RUNNER_TWIN_MISMATCH" in _check(_build(green, ev, state=state), "C06")["reason_codes"]
    _write(state / "mainnet/quiet_alert.json", json.dumps({"checked": _iso(0.05), "status": "quiet"}))
    assert "RUNNER_UNHEALTHY" in _check(_build(green, ev, state=state), "C06")["reason_codes"]


def test_a_runner_name_that_could_escape_the_state_tree_is_never_used(green, tmp_path):
    state = tmp_path / "state"
    _write(state / "hl_core_exec/fast_watch.json", json.dumps({"ran": _iso(0.1), "status": "ok"}))
    ev = {k: val for k, val in _good().items() if k != "testnet_runners"}
    ev["mainnet_config"] = _config(runner="../../outside")
    c06 = _check(_build(green, ev, state=state), "C06")
    stack = next(r for r in c06["evidence"]["runners"] if r["runner"] == "stack_testnet")
    assert stack["status"] == v.UNVERIFIED and "RUNNER_NAME_INVALID" in stack["reason_codes"]


# --------------------------------------------------------------------------------------------------------- C07 dry run


def test_fresh_passing_dry_run_passes(green):
    c07 = _check(_build(green, _good()), "C07")
    assert c07["status"] == v.PASS and c07["evidence"]["age_hours"] == Decimal("1.00") and c07["evidence"]["cap_matches_config"] is True


def test_the_68_hour_stale_failed_dry_run_is_reported_honestly(green):
    stale = _dry(ran=_iso(68), ok=False, failed=3)
    c07 = _check(_build(green, _good(dry_run=stale)), "C07")
    assert c07["status"] == v.FAIL
    assert {"DRY_RUN_STALE", "DRY_RUN_NOT_OK", "DRY_RUN_FAILED_ORDERS"} <= set(c07["reason_codes"])
    assert c07["evidence"]["age_hours"] == Decimal("68.00") and c07["evidence"]["stale"] is True and c07["evidence"]["ok"] is False
    snap = _build(green, _good(dry_run=stale))
    assert snap["stages"]["stage_3_funded_hyperliquid_core"]["verdict"] == v.BLOCKED
    assert "C07_DRY_RUN_FRESH_PASSING" in snap["overall"]["failed_check_ids"]


def test_dry_run_age_boundary_is_exactly_24_hours(green):
    assert _check(_build(green, _good(dry_run=_dry(ran=_iso(24)))), "C07")["status"] == v.PASS
    just_over = (NOW - timedelta(hours=24, seconds=1)).replace(tzinfo=None).isoformat(timespec="seconds")
    assert "DRY_RUN_STALE" in _check(_build(green, _good(dry_run=_dry(ran=just_over))), "C07")["reason_codes"]


@pytest.mark.parametrize("patch,code", [
    ({"ok": False}, "DRY_RUN_NOT_OK"), ({"ok": "true"}, "DRY_RUN_NOT_OK"), ({"preview": True}, "DRY_RUN_PREVIEW_ONLY"),
    ({"orders": 0}, "DRY_RUN_ZERO_ORDERS"), ({"orders": True}, "DRY_RUN_ZERO_ORDERS"), ({"failed": 1}, "DRY_RUN_FAILED_ORDERS"),
    ({"failed": None}, "DRY_RUN_FAILED_ORDERS"), ({"held_back": ["BTC"]}, "DRY_RUN_HELD_BACK"), ({"held_back": {"x": 1}}, "DRY_RUN_HELD_BACK"),
    ({"cap_usd": 5000}, "DRY_RUN_CAP_MISMATCH"), ({"cap_usd": "NaN"}, "DRY_RUN_CAP_MISMATCH"), ({"ran": "yesterday"}, "DRY_RUN_TIMESTAMP_INVALID"),
    ({"ran": None}, "DRY_RUN_TIMESTAMP_INVALID"),
])
def test_each_dry_run_defect_fails(green, patch, code):
    c07 = _check(_build(green, _good(dry_run=_dry(**patch))), "C07")
    assert c07["status"] == v.FAIL and code in c07["reason_codes"]


def test_future_dry_run_timestamp_fails_and_cap_falls_back_to_equity(green):
    future = (NOW + timedelta(hours=1)).replace(tzinfo=None).isoformat(timespec="seconds")
    assert "DRY_RUN_TIMESTAMP_INVALID" in _check(_build(green, _good(dry_run=_dry(ran=future))), "C07")["reason_codes"]
    no_cap = _dry()
    del no_cap["cap_usd"]
    no_cap["equity"] = 30000.0
    assert _check(_build(green, _good(dry_run=no_cap)), "C07")["status"] == v.PASS


def test_dry_run_file_states_absent_unreadable_and_unsafe(green, tmp_path):
    state = tmp_path / "state"
    ev = {k: val for k, val in _good().items() if k != "dry_run"}
    assert _check(_build(green, ev, state=state), "C07")["status"] == v.UNVERIFIED                 # absent
    path = state / "mainnet" / "dry_run.json"
    good = json.dumps(_dry())
    _write(path, good)
    assert _check(_build(green, ev, state=state), "C07")["status"] == v.PASS
    for bad in ('{"ok": true, "ok": true}', '{"ok": NaN}', '{"ok": Infinity}', "[1, 2]", "not json", '{"ran": "' + "x" * 5_000_000 + '"}'):
        _write(path, bad)
        c07 = _check(_build(green, ev, state=state), "C07")
        assert c07["status"] == v.FAIL and c07["reason_codes"] == ["DRY_RUN_UNREADABLE"], bad[:30]
    path.write_bytes(b"\xff\xfe\x00bad")
    assert _check(_build(green, ev, state=state), "C07")["status"] == v.FAIL


def test_hard_linked_and_symlinked_state_files_are_refused(green, tmp_path):
    state = tmp_path / "state"
    ev = {k: val for k, val in _good().items() if k != "dry_run"}
    real = _write(tmp_path / "elsewhere" / "dry.json", json.dumps(_dry()))
    link = state / "mainnet" / "dry_run.json"
    link.parent.mkdir(parents=True)
    try:
        os.link(real, link)
    except OSError:
        pytest.skip("hard links unavailable")
    assert _check(_build(green, ev, state=state), "C07")["status"] == v.FAIL
    link.unlink()
    try:
        os.symlink(real, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    assert _check(_build(green, ev, state=state), "C07")["status"] == v.FAIL


# ----------------------------------------------------------------------------------------------------------- C08 limits


def test_real_registered_constants_are_read_from_source():
    snap = build_live_funding_readiness_snapshot(ROOT, ROOT.parent / "no_state_here", now_ms=NOW_MS, evidence={"mainnet_config": _config()})
    c08 = _check(snap, "C08")
    assert c08["status"] == v.PASS, c08["reason_codes"]
    e = c08["evidence"]
    assert e["net_xyz_cap"] == Decimal("0.10") and e["weekend_fade_default_step"] == 1 and e["weekend_fade_step_1_share_pct"] == Decimal("25.00")
    assert e["max_gross"] <= Decimal("2.0") and e["max_coin"] <= Decimal("0.05")


@pytest.mark.parametrize("patch,code", [
    ({"cap_usd": 30000.01}, "CAP_ABOVE_PILOT"), ({"cap_usd": 250000}, "CAP_ABOVE_PILOT"), ({"cap_usd": 0}, "CAP_INVALID"),
    ({"cap_usd": -5}, "CAP_INVALID"), ({"cap_usd": "NaN"}, "CAP_INVALID"), ({"cap_usd": "Infinity"}, "CAP_INVALID"),
    ({"cap_usd": True}, "CAP_INVALID"), ({"cap_usd": None}, "CAP_INVALID"), ({"cap_usd": "1e999"}, "CAP_INVALID"),
    ({"cap_usd": float("nan")}, "CAP_INVALID"), ({"max_dd": 0.11}, "MAX_DD_ABOVE_LIMIT"), ({"max_dd": 0}, "MAX_DD_ABOVE_LIMIT"),
    ({"max_day": 0.031}, "MAX_DAY_ABOVE_LIMIT"), ({"max_day": "NaN"}, "MAX_DAY_ABOVE_LIMIT"),
])
def test_config_limits_fail_closed(green, patch, code):
    c08 = _check(_build(green, _good(mainnet_config=_config(**patch))), "C08")
    assert c08["status"] == v.FAIL and code in c08["reason_codes"]


def test_cap_and_limits_at_their_ceilings_pass_and_missing_limits_use_shipped_defaults(green):
    edge = _check(_build(green, _good(mainnet_config=_config(cap_usd="30000.00", max_dd="0.10", max_day="0.03"))), "C08")
    assert edge["status"] == v.PASS and edge["evidence"]["cap_usd"] == Decimal("30000.00")
    bare = {"cap_usd": 30000, "exch_stops": True}
    c08 = _check(_build(green, _good(mainnet_config=bare, dry_run=_dry())), "C08")
    assert c08["status"] == v.PASS and c08["evidence"]["max_dd"] == Decimal("0.10") and c08["evidence"]["max_day"] == Decimal("0.03")


def test_exchange_stops_off_is_an_owner_action_not_a_failure(green):
    c08 = _check(_build(green, _good(mainnet_config=_config(exch_stops=False))), "C08")
    assert c08["status"] == v.OWNER_ACTION and c08["reason_codes"] == ["EXCH_STOPS_OFF"]
    assert _check(_build(green, _good(mainnet_config=_config(exch_stops="true"))), "C08")["status"] == v.OWNER_ACTION


def test_config_absent_is_unverified_and_unreadable_is_a_failure(green, tmp_path):
    ev = {k: val for k, val in _good().items() if k != "mainnet_config"}
    state = tmp_path / "state"
    assert _check(_build(green, ev, state=state), "C08")["status"] == v.UNVERIFIED
    _write(state / "mainnet" / "config.json", '{"cap_usd": 30000, "cap_usd": 5}')
    assert _check(_build(green, ev, state=state), "C08")["status"] == v.FAIL


@pytest.mark.parametrize("stack,mainnet,code", [
    ("NET_CRYPTO_CAP, NET_XYZ_CAP = 0.10, 0.20\n" + STACK_EXEC.split("\n", 1)[1], MAINNET, "NET_XYZ_CAP_CHANGED"),
    (STACK_EXEC.replace("FADE_RAMP_DEFAULT_STEP = 1", "FADE_RAMP_DEFAULT_STEP = 2"), MAINNET, "FADE_STEP_1_CHANGED"),
    (STACK_EXEC.replace("0.25", "0.30"), MAINNET, "FADE_STEP_1_CHANGED"),
    (STACK_EXEC, MAINNET.replace("2.0, 0.05", "2.5, 0.05"), "MAX_GROSS_ABOVE_LIMIT"),
    (STACK_EXEC, MAINNET.replace("0.05, 4.0", "0.25, 4.0"), "MAX_COIN_ABOVE_LIMIT"),
    (STACK_EXEC, MAINNET.replace('"max_dd": 0.10', '"max_dd": 0.25'), "DEFAULT_LIMIT_ABOVE"),
    (STACK_EXEC, MAINNET.replace('"max_day": 0.03', '"max_day": 0.08'), "DEFAULT_LIMIT_ABOVE"),
    ("NET_CRYPTO_CAP = 0.10\n", MAINNET, "CODE_CONSTANT_MISSING"),
    (STACK_EXEC, "MAX_GROSS = compute()\n", "CODE_CONSTANT_MISSING"),
])
def test_a_changed_registered_constant_in_source_fails(tmp_path, stack, mainnet, code):
    root = _repo(tmp_path, on=GREEN_ON, stack=stack, mainnet=mainnet)
    c08 = _check(_build(root, _good()), "C08")
    assert c08["status"] == v.FAIL and code in c08["reason_codes"]


# ----------------------------------------------------------------------------------------------------- C09 / C10 / C11 OMS


def test_all_switches_off_is_structurally_sound_but_needs_owner_signoff(tmp_path):
    snap = _build(_repo(tmp_path), _good())
    assert _check(snap, "C09")["status"] == v.PASS
    c10, c11 = _check(snap, "C10"), _check(snap, "C11")
    assert c10["status"] == c11["status"] == v.OWNER_ACTION
    assert c10["evidence"]["tier_1_enabled"] == 0 and len(c10["evidence"]["tier_1_disabled"]) == 13
    assert c11["evidence"]["tier_2_enabled"] == 0 and len(c11["evidence"]["tier_2_disabled"]) == 4
    audit = snap["oms_switch_audit"]
    assert (audit["total_expected"], audit["total_found"], audit["enabled_count"], audit["disabled_count"]) == (21, 21, 0, 21)
    assert audit["inspected_by"] == "AST_ONLY_NO_IMPORT" and audit["edited_by_verifier"] is False
    assert audit["optional_switches"] == {"MAINNET_SPOT_HEDGE": "ABSENT_MEANS_OFF"}
    rows = {r["name"]: r for r in audit["switches"]}
    assert len(rows) == 21 and all(r["current_state"] == "OFF" for r in rows.values())
    assert rows["FRESH_MID"]["action_needed"] == "ENABLE_BEFORE_FIRST_FUNDED_DOLLAR"
    assert rows["CARRY_NET_CAPS"]["action_needed"] == "ENABLE_BEFORE_10K_30K_STEP"
    assert rows["STAGGER_FULL_PASS"]["action_needed"] == "NONE" and rows["STAGGER_FULL_PASS"]["recommended_before_first_dollar"] == "OFF"
    assert rows["CARRY_NET_CAPS"]["recommended_before_first_dollar"] == "OFF" and rows["CARRY_NET_CAPS"]["recommended_at_10k_30k"] == "ON"


def test_tier_1_on_clears_the_first_dollar_gate_but_not_the_scale_gate(tmp_path):
    snap = _build(_repo(tmp_path, on=TIER_1_NAMES), _good())
    assert _check(snap, "C10")["status"] == v.PASS and _check(snap, "C11")["status"] == v.OWNER_ACTION
    three = snap["stages"]["stage_3_funded_hyperliquid_core"]
    assert three["first_funded_dollar_verdict"] == v.READY_FOR_OWNER and three["verdict"] == v.HOLD_OWNER
    assert three["exact_remaining_blockers"] == [{"check_id": "C11_OMS_TIER_2_SCALE_SIGNOFF", "status": v.OWNER_ACTION,
                                                  "action": REMEDIATION["C11_OMS_TIER_2_SCALE_SIGNOFF"]}]
    assert three["first_funded_dollar_blockers"] == []


def test_recommended_posture_passes_everything(green):
    snap = _build(green, _good())
    assert [c["status"] for c in snap["checks"] if c["check_id"][:3] in ("C09", "C10", "C11")] == [v.PASS] * 3
    assert snap["oms_switch_audit"]["enabled_count"] == 17
    assert snap["oms_switch_audit"]["keep_off"]["enabled"] == []


@pytest.mark.parametrize("kwargs,code", [
    ({"skip": ("FRESH_MID",)}, "OMS_SWITCH_MISSING"),
    ({"extra": "FRESH_MID = 1"}, "OMS_SWITCH_NOT_BOOLEAN"),
    ({"extra": "EXIT_BAND = not False"}, "OMS_SWITCH_NOT_BOOLEAN"),
    ({"extra": "FRESH_MID = False"}, "OMS_SWITCH_DUPLICATE"),
    ({"extra": "NEW_UNREVIEWED_SWITCH = False"}, "OMS_SWITCH_UNCLASSIFIED"),
    ({"extra": "import os"}, "OMS_RUNTIME_IMPORT"),
    ({"extra": "from . import mainnet"}, "OMS_RUNTIME_IMPORT"),
    ({"on": ("DAY_STOP_ACROSS_GAP",)}, "OMS_DEPENDENCY_VIOLATED"),
])
def test_structural_defects_fail_and_make_the_signoffs_unverifiable(tmp_path, kwargs, code):
    kwargs = dict(kwargs)
    text = _oms_text(on=kwargs.pop("on", ()), extra=kwargs.pop("extra", ""), skip=kwargs.pop("skip", ()))
    snap = _build(_repo(tmp_path, oms=text), _good())
    c09 = _check(snap, "C09")
    assert c09["status"] == v.FAIL and code in c09["reason_codes"]
    assert _check(snap, "C10")["status"] == _check(snap, "C11")["status"] == v.UNVERIFIED
    assert snap["stages"]["stage_3_funded_hyperliquid_core"]["verdict"] == v.BLOCKED


def test_syntax_error_and_missing_switch_file_fail(tmp_path):
    assert "OMS_SYNTAX_ERROR" in _check(_build(_repo(tmp_path / "a", oms="FRESH_MID = (\n"), _good()), "C09")["reason_codes"]
    snap = _build(_repo(tmp_path / "b", oms=False), _good())
    assert _check(snap, "C09")["status"] == v.FAIL and "OMS_FILE_MISSING" in _check(snap, "C09")["reason_codes"]
    assert snap["oms_switch_audit"]["total_found"] == 0


def test_dependency_is_satisfied_when_transfer_adjust_is_on(tmp_path):
    ok = _build(_repo(tmp_path, on=("DAY_STOP_ACROSS_GAP", "TRANSFER_ADJUST")), _good())
    assert _check(ok, "C09")["status"] == v.PASS


def test_a_keep_off_switch_turned_on_needs_owner_review(tmp_path):
    snap = _build(_repo(tmp_path, on=GREEN_ON + ("STAGGER_FULL_PASS",)), _good())
    c10 = _check(snap, "C10")
    assert c10["status"] == v.OWNER_ACTION and c10["reason_codes"] == ["OMS_KEEP_OFF_ENABLED"] and c10["evidence"]["keep_off_enabled"] == ["STAGGER_FULL_PASS"]
    row = next(r for r in snap["oms_switch_audit"]["switches"] if r["name"] == "STAGGER_FULL_PASS")
    assert row["action_needed"] == "REVIEW_THEN_DISABLE"


def test_optional_known_switch_is_reported_not_classified_as_unknown(tmp_path):
    on = _build(_repo(tmp_path / "a", oms=_oms_text(GREEN_ON, extra="MAINNET_SPOT_HEDGE = True")), _good())
    assert _check(on, "C09")["status"] == v.PASS and _check(on, "C10")["reason_codes"] == ["OMS_OPTIONAL_SWITCH_ON"]
    assert on["oms_switch_audit"]["optional_switches"] == {"MAINNET_SPOT_HEDGE": "ON"} and on["oms_switch_audit"]["enabled_count"] == 17
    off = _build(_repo(tmp_path / "b", oms=_oms_text(GREEN_ON, extra="MAINNET_SPOT_HEDGE = False")), _good())
    assert _check(off, "C10")["status"] == v.PASS and off["oms_switch_audit"]["optional_switches"] == {"MAINNET_SPOT_HEDGE": "OFF"}


def test_the_switch_file_is_parsed_never_executed():
    audit = audit_oms_switches_source("raise RuntimeError('source was executed')\n" + _oms_text(("FRESH_MID",)))
    assert audit["switches"]["FRESH_MID"] is True and audit["issues"] == []
    hostile = audit_oms_switches_source(_oms_text() + "__import__('os').system('echo executed')\nopen('x', 'w')\n")
    assert hostile["issues"] == []


def test_the_gate_leaves_the_switch_file_byte_identical(green):
    path = green / "apex/live/oms_switches.py"
    before = path.read_bytes()
    _build(green, _good())
    assert path.read_bytes() == before
    real = (ROOT / "apex/live/oms_switches.py")
    real_before = real.read_bytes()
    build_live_funding_readiness_snapshot(ROOT, ROOT.parent / "no_state_here", now_ms=NOW_MS)
    assert real.read_bytes() == real_before


# ------------------------------------------------------------------------------------------------------------- stage verdicts


def _stages(snap):
    return (snap["stages"]["stage_1_zero_collateral_atomic"], snap["stages"]["stage_2_delta_neutral_yield"],
            snap["stages"]["stage_3_funded_hyperliquid_core"])


def test_everything_green_is_ready_for_owner_review_and_never_a_go(green):
    snap = _build(green, _good())
    one, two, three = _stages(snap)
    assert one["verdict"] == three["verdict"] == three["first_funded_dollar_verdict"] == v.READY_FOR_OWNER
    assert two["verdict"] == v.RESEARCH_ONLY and two["live_capable_execution_path"] is False and len(two["structural_blockers"]) == 3
    assert snap["authorizes_capital"] is False and "not an authorization" in snap["overall"]["headline"]
    allowed = {v.BLOCKED, v.NEEDS_EVIDENCE, v.HOLD_OWNER, v.READY_FOR_OWNER, v.RESEARCH_ONLY}
    assert {s["verdict"] for s in (one, two, three)} <= allowed and not [x for x in _walk(snap) if x in ("GO", "APPROVED", "AUTHORIZED")]


def test_todays_reality_stage_1_reviewable_stage_2_research_stage_3_blocked(tmp_path):
    """0 of 21 switches, a 68 hour stale failed dry run, no state on this host: only Stage 1 can be put to the owner."""
    root = _repo(tmp_path)
    snap = _build(root, _good(dry_run=_dry(ran=_iso(68), ok=False)))
    one, two, three = _stages(snap)
    assert one["verdict"] == v.READY_FOR_OWNER and one["per_module_evidence_source"] == "apex.zero_collateral_golive_readiness"
    assert two["verdict"] == v.RESEARCH_ONLY
    assert three["verdict"] == three["first_funded_dollar_verdict"] == v.BLOCKED
    assert three["failed_check_ids"] == ["C07_DRY_RUN_FRESH_PASSING"]
    assert {"C10_OMS_TIER_1_SIGNOFF", "C11_OMS_TIER_2_SCALE_SIGNOFF"} == set(three["owner_action_check_ids"])
    assert "Do not fund" in snap["overall"]["headline"]


def test_stage_1_is_not_gated_by_any_hyperliquid_check(tmp_path):
    root = _repo(tmp_path, drop=("apex/live/mainnet.py",))
    ev = _good(dry_run=_dry(ok=False), armed_present=True, testnet_runners=_runners(fast_watch={"at_ms": 1, "healthy": False}),
               mainnet_config=_config(cap_usd=999999), three_plane=_plane(apex_account_mode="standard"))
    snap = _build(root, ev)
    one, _, three = _stages(snap)
    assert one["verdict"] == v.READY_FOR_OWNER and three["verdict"] == v.BLOCKED
    assert one["required_check_ids"] == ["C02_SECURITY_AUDIT_7_OF_7", "C05_THREE_PLANE_OPERATIONAL_ISOLATION"]
    bad = _build(root, _good(security_audit=_audit(passed=5, violations=3)))
    assert _stages(bad)[0]["verdict"] == v.BLOCKED
    shared = _build(root, _good(three_plane=_plane(shared_keys_hosts_state=True)))
    assert _stages(shared)[0]["verdict"] == v.BLOCKED
    unknown = _build(root, _good(three_plane={}))
    assert _stages(unknown)[0]["verdict"] == v.NEEDS_EVIDENCE


def test_verdict_precedence_is_fail_then_unverified_then_owner_action(tmp_path):
    root = _repo(tmp_path)                                                    # tiers OFF: owner actions pending
    only_owner = _build(root, _good())
    assert _stages(only_owner)[2]["verdict"] == v.HOLD_OWNER
    missing = _build(root, _good(testnet_runners=_runners(twin_exec={})))
    assert _stages(missing)[2]["verdict"] == v.NEEDS_EVIDENCE
    failed = _build(root, _good(testnet_runners=_runners(twin_exec={}), dry_run=_dry(ok=False)))
    assert _stages(failed)[2]["verdict"] == v.BLOCKED
    assert _worst_of(["OWNER_ACTION", "PASS"]) == "OWNER_ACTION" and _worst_of(["UNVERIFIED", "OWNER_ACTION"]) == "UNVERIFIED"
    assert _worst_of(["FAIL", "UNVERIFIED"]) == "FAIL" and _worst_of([]) == "PASS"


def _worst_of(statuses):
    return v._worst(statuses)


def test_state_dir_absent_makes_stage_3_unverifiable_rather_than_green(green):
    snap = _bare(green)
    three = _stages(snap)[2]
    assert three["verdict"] == v.NEEDS_EVIDENCE
    assert {"C03_MAINNET_DISARMED", "C06_TESTNET_RUNNERS_HEALTH_PARITY", "C07_DRY_RUN_FRESH_PASSING", "C08_RISK_LIMITS_AND_STEP_RAMP"} <= set(
        three["unverified_check_ids"])


def _bare(root):
    return _build(root, {"security_audit": _audit()})


def test_exact_remaining_blockers_are_catalog_text_per_check(tmp_path):
    snap = _build(_repo(tmp_path), _good(dry_run=_dry(ok=False)))
    three = _stages(snap)[2]
    assert [b["check_id"] for b in three["exact_remaining_blockers"]] == [
        "C07_DRY_RUN_FRESH_PASSING", "C10_OMS_TIER_1_SIGNOFF", "C11_OMS_TIER_2_SCALE_SIGNOFF"]
    assert all(b["action"] == REMEDIATION[b["check_id"]] for b in three["exact_remaining_blockers"])


# ------------------------------------------------------------------------------------------------------------- redaction


def test_redaction_removes_addresses_urls_and_host_paths():
    cleaned = redact_text(" ".join(SAMPLES) + " keep this text")
    for sample in SAMPLES:
        assert sample not in cleaned
    assert "keep this text" in cleaned
    digest = "ab12" * 16
    assert redact_text(digest) == digest                                            # a SHA-256 seal is not an address
    assert redact_text("0X" + "C" * 40) == "[REDACTED]"
    assert redact_text("wss://node.example/ws") == "[REDACTED]"


def test_nothing_from_evidence_or_state_files_is_echoed_into_the_snapshot(tmp_path):
    root = _repo(tmp_path, on=GREEN_ON)
    state = tmp_path / "state"
    _write(state / "mainnet" / "dry_run.json", json.dumps(_dry(note=SAMPLES[3], host=SAMPLES[4], address=WALLET_A, path=SAMPLES[5], legs=[BASE58])))
    _write(state / "mainnet" / "config.json", json.dumps(_config(address=WALLET_A, agent_address=WALLET_B, runner="stack_combo", note=BASE58)))
    _write(state / "unrelated.json", json.dumps(SAMPLES))
    evidence = _good(three_plane=_plane(apex_address=WALLET_A, builder_address=WALLET_B), junk=SAMPLES)
    for key in ("dry_run", "mainnet_config"):
        del evidence[key]
    wire = _canonical(_build(root, evidence, state=state)).decode()
    for sample in SAMPLES:
        assert sample not in wire
    assert not re.search(r"0[xX][0-9a-fA-F]{8,}", wire) and not re.search(r"https?://|wss?://", wire) and not re.search(r"[A-Za-z]:\\\\", wire)
    assert "not_a_secret" not in wire


def test_the_final_scrub_is_wired_in_as_a_safety_net(green, monkeypatch):
    real = v._check_core_files

    def leaky(root, evidence):
        check = real(root, evidence)
        check["evidence"]["leak"] = f"{WALLET_A} {SAMPLES[3]} {SAMPLES[4]} {BASE58}"
        return check

    monkeypatch.setattr(v, "_check_core_files", leaky)
    snap = _build(green, _good())
    wire = _canonical(snap).decode()
    assert "[REDACTED]" in wire and not [s for s in SAMPLES[:5] if s in wire]
    unsigned = {k: val for k, val in snap.items() if k != "snapshot_sha256"}
    assert snap["snapshot_sha256"] == v._seal(unsigned)               # the seal covers the scrubbed content


def test_isolation_addresses_are_compared_in_memory_and_only_a_boolean_leaves(green):
    snap = _build(green, _good(three_plane=_plane(builder_address=WALLET_B)))
    evidence = _check(snap, "C04")["evidence"]
    linkage = evidence.pop("linkage")                                # W65 R-103: booleans and counts only, never an address
    assert evidence == {"apex_account_unified": True, "builder_account_standard": True, "addresses_distinct": True}
    assert all(isinstance(x, (bool, int)) for x in linkage.values())
    assert WALLET_A not in _canonical(snap).decode() and WALLET_B not in _canonical(snap).decode()


# ------------------------------------------------------------------------------------------------------------------- CLI


def test_cli_json_reports_blocked_with_exit_2_and_changes_nothing(green, tmp_path, capsys):
    before = {p: p.read_bytes() for p in green.rglob("*") if p.is_file()}
    code = v.main(["--repo-root", str(green), "--state-dir", str(tmp_path / "none"), "--now-ms", str(NOW_MS), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and out["schema"] == "apex.live_funding_readiness.v1" and out["authorizes_capital"] is False
    assert {p: p.read_bytes() for p in green.rglob("*") if p.is_file()} == before
    assert not (tmp_path / "none").exists()


def test_cli_exit_0_only_when_the_scale_gate_is_ready_for_owner_review(green, tmp_path, capsys):
    path = _write(tmp_path / "evidence.json", json.dumps(_good()))
    linkage = _write(tmp_path / "linkage.json", json.dumps(clean_linkage_capture()))
    code = v.main(["--repo-root", str(green), "--state-dir", str(tmp_path / "none"), "--now-ms", str(NOW_MS), "--evidence", str(path),
                   "--hl-linkage", str(linkage)])
    text = capsys.readouterr().out
    assert code == 0 and "READY_FOR_OWNER_REVIEW" in text and "authorizes nothing" in text
    # W65 R-103: without the captured linkage C04 stays UNVERIFIED, so the scale gate is not ready
    assert v.main(["--repo-root", str(green), "--state-dir", str(tmp_path / "none"), "--now-ms", str(NOW_MS), "--evidence", str(path)]) == 2
    path = _write(tmp_path / "evidence2.json", json.dumps(_good(dry_run=_dry(ok=False))))
    assert v.main(["--repo-root", str(green), "--state-dir", str(tmp_path / "none"), "--now-ms", str(NOW_MS), "--evidence", str(path)]) == 2


def test_cli_prints_the_switch_table_and_reads_a_saved_audit_report(green, tmp_path, capsys):
    assert v.main(["--oms-table"]) == 0
    assert capsys.readouterr().out.strip() == render_oms_switch_table()
    report = _write(tmp_path / "audit.json", json.dumps(_audit()))
    evidence = _write(tmp_path / "evidence.json", json.dumps({k: val for k, val in _good().items() if k != "security_audit"}))
    v.main(["--repo-root", str(green), "--state-dir", str(tmp_path / "none"), "--now-ms", str(NOW_MS), "--evidence", str(evidence),
            "--security-audit-report", str(report), "--json"])
    assert _check(json.loads(capsys.readouterr().out), "C02")["status"] == v.PASS
