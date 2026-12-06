"""Offline deterministic tests for apex/ops_go_live.py (Production Go-Live Readiness Gate).

Covers:
  - Clean empty temp-dir execution with zero crashes & all 10 gates present
  - Repository-root execution & owner_signoff_gate never auto-passing
  - Full READY_FOR_OWNER_SIGNOFF path when all 9 technical gates pass
  - ledger_integrity detection of pilot_core in change.add_books + fills.json & tamper blocking
  - BLOCK status forcing verdict='BLOCKED' across security_audit, config caps, adapters, and summarize_gates
  - Active HALT/FLATTEN surfacing without bypass
  - Zero secret file reads verified via poison sentinel files + patched open/read hooks
  - JSON serializability, Markdown rendering, and CLI --json exit-code behavior
"""
from __future__ import annotations

import builtins
import hashlib
import json
import subprocess
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List

import pytest

from apex import ops_go_live as GL
from apex.tuesday_golive_preflight import ALL_OMS_SWITCHES, LAUNCH_POSTURE_OFF, LAUNCH_POSTURE_ON

REPO_ROOT = Path(__file__).resolve().parents[1]


def _seed_minimal_passing_repo(
    root: Path,
    *,
    with_ledger: bool = True,
    with_fresh_data: bool = True,
    with_readiness: bool = True,
) -> None:
    """Populate a clean temp directory with minimal valid non-secret APEX files so all 9 technical gates pass."""
    files = {
        ".gitignore": "/state/\n.env\n.env.*\n*.key\n*.pem\n",
        "apex/__init__.py": "",
        # The owner's signed launch posture (2026-12-01), which gate 2 passes; drift from it is a WARN (test_gate_2_warns_on_posture_drift)
        "apex/live/oms_switches.py": "".join(f"{n} = {n in LAUNCH_POSTURE_ON}\n" for n in ALL_OMS_SWITCHES),
        "apex/live/mainnet.py": (
            'ALLOWED_ACTIONS = ("order", "cancelByCloid")\n'
            "HARD_CAP_USD = 5_000.0\n"
            "MARGIN_MAX = 0.80\n"
            "MAX_GROSS, MAX_COIN, MAX_TURNOVER = 2.0, 0.05, 4.0\n"
            "MAINNET_CORE_CARRY_MULT = 3.0\n"
            'DEFAULTS = {"cap_usd": HARD_CAP_USD, "max_dd": 0.10, "max_day": 0.03, "hedge": False, "exch_stops": False}\n'
            'RISK_UNREADABLE = "unreadable"\n'
            'ARMED = "state/mainnet/ARMED"\n'
            'def arm_phrase(cfg): return f"ARM MAINNET ${int(cfg[\'cap_usd\'])}"\n'
            "def is_mainnet_url(url): return True\n"
            "def risk_tripped(): return ''\n"
        ),
        "apex/risk/governor.py": "class RiskConfig: pass\nclass RiskGovernor: pass\n",
        # security_audit (W66) fails a strategy_purity scan of 0 files, so the minimal repo carries one pure strategy module
        "apex/strategies/pure_signal.py": "def signal(closes):\n    return closes[-1] - closes[0]\n",
        "apex/adl.py": 'ADL_FORMULA_VERIFIED = "2026-11-22"\ndef adl_priority(*a, **k): return 0.0\n',
        "apex/app/kill_status.py": "def snapshot(root): return {}\n",
        "apex/live/exch_stops.py": (
            'STOP_PCT = 0.20\nSTOP_PREFIX_V2 = "0xdeadbeef"\n'
            'def switched_on(cfg): return isinstance(cfg, dict) and cfg.get("exch_stops") is True\n'
        ),
        "apex/live/quiet_alert.py": "QUIET_MIN = 12.0\n",
        "apex/venue_profiles.py": (
            'ORDER_LIVE, ORDER_NONE = "live", "none"\n'
            'class VenueProfile:\n'
            '    def __init__(self, name, **kw): pass\n'
            'PROFILES = {\n'
            '    "hyperliquid": VenueProfile("hyperliquid", order_path=ORDER_LIVE),\n'
            '    "binance": VenueProfile("binance", order_path=ORDER_NONE),\n'
            '}\n'
        ),
        "apex/desk/venue_spine.py": "class SentJournal: pass\nclass MultiVenueAdapter: pass\n",
        "apex/desk/intafaced_adapter.py": (
            "class IntafacedVenueAdapter:\n"
            '    def __init__(self, order_path: str = "paper", allow_live: bool = False): pass\n'
        ),
        "apex/app/server.py": (
            "import hmac\n"
            'BIND = "127.0.0.1"\n'
            'OWNER_ONLY = ("/api/log", "/api/audit")\n'
            "def send_headers(self):\n"
            '    self.send_header("Content-Security-Policy", "default-src \'self\'; script-src \'self\'")\n'
            '    self.send_header("X-Frame-Options", "DENY")\n'
            '    self.send_header("X-Content-Type-Options", "nosniff")\n'
            '    self.send_header("Referrer-Policy", "no-referrer")\n'
            '    self.send_header("Set-Cookie", "session=fixture; HttpOnly; SameSite=Strict; Secure")\n'
            "def for_viewer(path, obj): return obj\n"
            "def view_response(path, obj): return for_viewer(path, obj)\n"
            "def ok(a, b): return hmac.compare_digest(a, b)\n"
        ),
        "apex/app/licensing.py": (
            'def resolve_workspace(role="viewer"):\n'
            '    can_control = False\n'
            '    return {"role": role, "can_control": can_control}\n'
        ),
        "apex/app/static/v2/index.html": '<!doctype html><script src="/v2/chart.js"></script><script src="/v2/app.js"></script>\n',
        "apex/app/static/v2/chart.js": "window.ApexChart = {};\n",
        "apex/app/static/v2/depth.js": "window.ApexDepth = {};\n",
        "apex/app/static/sw.js": (
            'const SHELL = "apex-shell-v11";\n'
            'if (url.pathname.startsWith("/api/")) return;\n'
            'if (res.status === 401 || res.status === 403) await forget(req);\n'
        ),
        "apex/fund/ledger.py": "REGISTRY = {}\n",
        "apex/fund/ledger_verify.py": "def replay(folder): return {}\n",
        "apex/recovery.py": (
            'MAINNET_EXCLUDED = frozenset({"state/mainnet/ARMED", "state/mainnet/run.ps1"})\n'
            'EXTS = (".key", ".pem")\n'
            "def create(r, o): pass\ndef verify(a): pass\ndef restore(a, d): pass\n"
        ),
        "scripts/package_hl_snapshot.py": 'SECRET_PATTERNS = (".env", ".key")\nEXCLUDED_TOP_DIRS = frozenset({"tape"})\n',
        "scripts/verify_image_pins.py": 'FORBIDDEN_PROD_PACKAGES = frozenset({"pytest"})\n',
        "scripts/keepalive.ps1": "# no direct mainnet invocation\n",
        "deploy/compose.yml": "volumes:\n  - ../state/mainnet:/app/state/mainnet:ro\nenvironment:\n  APEX_HOST_ID: ${APEX_HOST_ID:?set}\n",
        "deploy/Dockerfile": "FROM python:3.13-slim\nUSER apex\n",
    }
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

    if with_ledger:
        lg_dir = root / "state" / "ledger"
        lg_dir.mkdir(parents=True, exist_ok=True)
        line0 = json.dumps(
            {
                "seq": 0,
                "t": "2026-11-08T00:00:00Z",
                "kind": "genesis",
                "registry": {"books": {"hl_core": {}, "full_stack_b": {}}},
            }
        )
        h0 = hashlib.sha256(line0.encode("utf-8")).hexdigest()
        line1 = json.dumps(
            {
                "seq": 1,
                "t": "2026-11-22T00:00:00Z",
                "prev": h0,
                "kind": "registry",
                "change": {"add_books": {"pilot_core": {"kind": "band"}}},
            }
        )
        (lg_dir / "ledger.jsonl").write_text(line0 + "\n" + line1 + "\n", encoding="utf-8")
        (lg_dir / "fills.json").write_text(json.dumps({"sources": {"mainnet_account": {}}}), encoding="utf-8")

    if with_fresh_data:
        d1 = root / "data" / "hl" / "d1"
        d1.mkdir(parents=True, exist_ok=True)
        (d1 / "BTC.parquet").write_bytes(b"PAR1mock")

    if with_readiness:
        mn_dir = root / "state" / "mainnet"
        mn_dir.mkdir(parents=True, exist_ok=True)
        (mn_dir / "readiness.json").write_text(
            json.dumps(
                {
                    "ran": (datetime.now(timezone.utc) - timedelta(seconds=2)).isoformat(timespec="seconds"),
                    "ready": False,
                    "cap_usd": 5000.0,
                    "items": [
                        {"key": "limits", "ok": True, "label": "Limits set"},
                        {"key": "address", "ok": True, "label": "Account address entered"},
                        {"key": "agent", "ok": True, "label": "API wallet entered"},
                        {"key": "launcher", "ok": True, "label": "Key launcher in place"},
                        {"key": "clock", "ok": True, "label": "Clock synced"},
                        {"key": "testnet", "ok": True, "label": "Testnet healthy"},
                        {"key": "approved", "ok": True, "label": "Owner-approved shares"},
                        {"key": "dry_run", "ok": True, "label": "Dry run fresh"},
                        {"key": "halt", "ok": True, "label": "No HALT or FLATTEN"},
                        {"key": "host", "ok": True, "label": "Unique host id"},
                        {"key": "armed", "ok": False, "label": "Armed by the owner"},
                    ],
                }
            ),
            encoding="utf-8",
        )


def test_clean_temp_dir_zero_crashes_and_all_10_gates_present(tmp_path):
    report = GL.run_go_live_readiness(tmp_path)
    gates = report["gates"]
    assert len(gates) == 10
    assert [g["id"] for g in gates] == list(GL.GATE_ORDER)
    for g in gates:
        assert g["status"] in GL.VALID_STATUSES
        assert isinstance(g["plain_english"], str) and g["plain_english"]
        assert isinstance(g["evidence"], dict)
        assert isinstance(g["blocking"], bool)

    signoff = next(g for g in gates if g["id"] == "owner_signoff_gate")
    # Empty checkout lacks state/mainnet/readiness.json -> MUST BLOCK (never inflate score!)
    assert signoff["status"] == "BLOCK"
    assert report["owner_signoff_required"] is True
    assert report["verdict"] == GL.VERDICT_BLOCKED
    assert 0.0 <= report["readiness_score_pct"] <= 45.0

    # Strict JSON serializability
    encoded = json.dumps(report)
    decoded = json.loads(encoded)
    assert decoded["gate_counts"]["total"] == 10


def test_empty_checkout_with_code_only_blocks_honestly_and_caps_score(tmp_path):
    """Regression: a clean git checkout with NO ledger, NO data/hl, and NO readiness.json
    MUST return verdict='BLOCKED' with >= 3 blocking gates and score <= 45.0% (never 85%!)."""
    _seed_minimal_passing_repo(tmp_path, with_ledger=False, with_fresh_data=False, with_readiness=False)
    rep = GL.run_go_live_readiness(tmp_path)
    by_id = {g["id"]: g for g in rep["gates"]}
    assert by_id["ledger_integrity"]["status"] == "BLOCK"
    assert by_id["recorder_and_data_freshness"]["status"] == "BLOCK"
    assert by_id["owner_signoff_gate"]["status"] == "BLOCK"
    assert rep["verdict"] == GL.VERDICT_BLOCKED
    assert rep["readiness_score_pct"] <= 45.0


def test_readiness_json_red_items_block_owner_signoff_gate(tmp_path):
    """Any failing non-armed item, stale/NaN ran, incomplete checklist, malformed item, or leaked
    wallet address in state/mainnet/readiness.json MUST BLOCK / sanitize fail-closed."""
    _seed_minimal_passing_repo(tmp_path, with_ledger=True, with_fresh_data=True, with_readiness=False)
    mn_dir = tmp_path / "state" / "mainnet"
    mn_dir.mkdir(parents=True, exist_ok=True)
    now_iso = (datetime.now(timezone.utc) - timedelta(seconds=2)).isoformat(timespec="seconds")
    full_items = [
        {"key": "limits", "ok": True, "label": "Limits set"},
        {"key": "address", "ok": False, "label": "Account 0X111122223333444455556666777788889999AAAA bare deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"},
        {"key": "agent", "ok": True, "label": "API wallet entered"},
        {"key": "launcher", "ok": True, "label": "Key launcher in place"},
        {"key": "clock", "ok": True, "label": "Clock synced"},
        {"key": "testnet", "ok": True, "label": "Testnet healthy"},
        {"key": "approved", "ok": True, "label": "Owner-approved shares"},
        {"key": "dry_run", "ok": False, "label": "Dry run stale"},
        {"key": "halt", "ok": True, "label": "No HALT or FLATTEN"},
        {"key": "host", "ok": True, "label": "Unique host id"},
        {"key": "armed", "ok": False, "label": "Armed by the owner"},
        {"key": "0XCAFEBABECAFEBABECAFEBABECAFEBABECAFEBABE", "ok": False, "label": "extra key"},
    ]
    (mn_dir / "readiness.json").write_text(
        json.dumps({"ran": now_iso, "ready": False, "account": {"agents": ["0xABCD1234567890ABCDEF1234567890ABCDEF1234"]}, "items": full_items}),
        encoding="utf-8",
    )
    rep = GL.run_go_live_readiness(tmp_path)
    g10 = next(g for g in rep["gates"] if g["id"] == "owner_signoff_gate")
    assert g10["status"] == "BLOCK"
    assert {"address", "dry_run"}.issubset(set(g10["evidence"]["red_items"]))
    assert rep["verdict"] == GL.VERDICT_BLOCKED
    assert rep["readiness_score_pct"] <= 45.0
    assert "45.0%" in rep["score_formula"]
    raw_out = json.dumps(rep) + GL.render_go_live_markdown(rep)
    for leaked in (
        "111122223333444455556666777788889999AAAA",
        "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
        "ABCD1234567890ABCDEF1234567890ABCDEF1234",
        "CAFEBABECAFEBABECAFEBABECAFEBABECAFEBABE",
    ):
        assert leaked not in raw_out

    # 1-second-future `ran` timestamp MUST BLOCK (zero future tolerance!)
    all_ok_unarmed = [
        {"key": k, "ok": (k != "armed"), "label": k}
        for k in ("limits", "address", "agent", "launcher", "clock", "testnet", "approved", "dry_run", "halt", "host", "armed")
    ]
    fut_now = datetime(2026, 11, 23, 12, 0, 0, tzinfo=timezone.utc)
    (mn_dir / "readiness.json").write_text(
        json.dumps({"ran": "2026-11-23T12:00:01Z", "ready": False, "items": all_ok_unarmed}),
        encoding="utf-8",
    )
    rep_fut_ran = GL.run_go_live_readiness(tmp_path, now_utc=fut_now)
    assert next(g for g in rep_fut_ran["gates"] if g["id"] == "owner_signoff_gate")["status"] == "BLOCK"

    # Stale year-2000 timestamp + incomplete checklist MUST BLOCK
    (mn_dir / "readiness.json").write_text(
        json.dumps({"ran": "2000-01-01T00:00:00Z", "ready": False, "items": [{"key": "armed", "ok": False}]}),
        encoding="utf-8",
    )
    rep_stale = GL.run_go_live_readiness(tmp_path)
    assert next(g for g in rep_stale["gates"] if g["id"] == "owner_signoff_gate")["status"] == "BLOCK"
    assert rep_stale["verdict"] == GL.VERDICT_BLOCKED

    # Malformed items=[null, {}] MUST BLOCK
    (mn_dir / "readiness.json").write_text(
        json.dumps({"ran": now_iso, "ready": False, "items": [None, {}]}),
        encoding="utf-8",
    )
    rep_mal = GL.run_go_live_readiness(tmp_path)
    assert next(g for g in rep_mal["gates"] if g["id"] == "owner_signoff_gate")["status"] == "BLOCK"

    # Non-finite ran=NaN MUST BLOCK
    (mn_dir / "readiness.json").write_text(
        '{"ran": NaN, "ready": false, "items": [{"key": "armed", "ok": false}]}',
        encoding="utf-8",
    )
    rep_nan = GL.run_go_live_readiness(tmp_path)
    assert next(g for g in rep_nan["gates"] if g["id"] == "owner_signoff_gate")["status"] == "BLOCK"


def test_repo_root_passes_code_gates_and_never_auto_passes_owner_signoff():
    report = GL.run_go_live_readiness(REPO_ROOT)
    by_id = {g["id"]: g for g in report["gates"]}

    assert len(by_id) == 10
    assert report["verdict"] in (GL.VERDICT_BLOCKED, GL.VERDICT_ATTENTION, GL.VERDICT_READY)
    if (REPO_ROOT / "apex" / "security_audit.py").is_file():
        assert by_id["security_posture"]["status"] in ("PASS", "WARN")
    else:
        assert by_id["security_posture"]["status"] == "PASS"
    # The owner's 2026-12-01 launch sign-off ships 19 of 21 OMS switches ON: gate 2 checks the file against that signed posture and passes
    oms = by_id["oms_safety_defaults"]
    on = oms["evidence"]["oms_switches_default_on"]
    assert len(on) == 19 and not {"STAGGER_FULL_PASS", "TESTNET_HALT_PER_ORDER"} & set(on)
    assert oms["evidence"]["launch_posture_match"] is True, oms
    assert oms["evidence"]["posture_unexpected_on"] == [] and oms["evidence"]["posture_unexpected_off"] == []
    assert oms["evidence"]["fail_closed_risk_guard"] is True and oms["evidence"]["explicit_arm_gate"] is True
    assert oms["evidence"]["armed_flag_present"] is False
    for code_gate in (
        "oms_safety_defaults",
        "risk_envelope",
        "multi_venue_readiness",
        "terminal_and_ops_ui",
        "disaster_recovery",
    ):
        assert by_id[code_gate]["status"] == "PASS", f"{code_gate} unexpectedly {by_id[code_gate]}"
    kill_gate = by_id["kill_switch_infrastructure"]
    active_flags = kill_gate["evidence"]["active_halt_flags"] + kill_gate["evidence"]["active_flatten_flags"]
    assert kill_gate["status"] == ("WARN" if active_flags else "PASS")

    assert by_id["owner_signoff_gate"]["status"] in ("WARN", "BLOCK")
    assert report["owner_signoff_required"] is True
    assert report["readiness_score_pct"] <= 95.0

    md = GL.render_go_live_markdown(report)
    assert "# APEX Production Go-Live Readiness Gate" in md
    assert "owner_signoff_gate" in md
    assert "HARD_CAP_USD" in md


def test_ready_for_owner_signoff_when_all_nine_technical_gates_pass(tmp_path):
    _seed_minimal_passing_repo(tmp_path, with_ledger=True, with_fresh_data=True)
    report = GL.run_go_live_readiness(tmp_path)
    by_id = {g["id"]: g for g in report["gates"]}

    for gid in GL.GATE_ORDER[:-1]:
        assert by_id[gid]["status"] == "PASS", f"{gid} failed: {by_id[gid]}"
    assert by_id["owner_signoff_gate"]["status"] == "WARN"
    assert report["verdict"] == GL.VERDICT_READY
    assert report["readiness_score_pct"] == 95.0
    assert report["blockers"] == []
    assert len(report["warnings"]) == 1 and report["warnings"][0]["id"] == "owner_signoff_gate"

    md = GL.render_go_live_markdown(report)
    assert "READY FOR OWNER SIGN-OFF" in md
    assert "`READY_FOR_OWNER_SIGNOFF`" in md


def test_ledger_integrity_detects_pilot_core_in_change_add_books_and_fills_json(tmp_path):
    _seed_minimal_passing_repo(tmp_path, with_ledger=True, with_fresh_data=True)
    rep = GL.run_go_live_readiness(tmp_path)
    lg = next(g for g in rep["gates"] if g["id"] == "ledger_integrity")
    assert lg["status"] == "PASS"
    assert lg["evidence"]["pilot_core_registered"] is True
    assert "pilot_core" in lg["evidence"]["books_from_add_books"]
    assert "hl_core" in lg["evidence"]["books_from_registry"]
    assert lg["evidence"]["fills_json_present"] is True
    assert lg["evidence"]["fills_on"] is True

    # Removing fills.json downgrades ledger_integrity to WARN (not BLOCK)
    (tmp_path / "state" / "ledger" / "fills.json").unlink()
    rep2 = GL.run_go_live_readiness(tmp_path)
    lg2 = next(g for g in rep2["gates"] if g["id"] == "ledger_integrity")
    assert lg2["status"] == "WARN"
    assert rep2["verdict"] == GL.VERDICT_ATTENTION

    # Tampering with hash chain triggers BLOCK and forces verdict="BLOCKED"
    ledger_p = tmp_path / "state" / "ledger" / "ledger.jsonl"
    ledger_p.write_text(
        json.dumps({"seq": 0, "t": "2026-11-08T00:00:00Z", "kind": "genesis", "registry": {"books": {"hl_core": {}}}})
        + "\n"
        + json.dumps({"seq": 1, "t": "2026-11-22T00:00:00Z", "prev": "0" * 64, "kind": "registry", "change": {"add_books": {"pilot_core": {}}}})
        + "\n",
        encoding="utf-8",
    )
    rep3 = GL.run_go_live_readiness(tmp_path)
    lg3 = next(g for g in rep3["gates"] if g["id"] == "ledger_integrity")
    assert lg3["status"] == "BLOCK" and lg3["blocking"] is True
    assert rep3["verdict"] == GL.VERDICT_BLOCKED


def test_block_status_forces_verdict_blocked_across_gates(tmp_path, monkeypatch):
    _seed_minimal_passing_repo(tmp_path, with_ledger=True, with_fresh_data=True)

    # 1) Direct summarize_gates check: a single BLOCK gate forces verdict="BLOCKED"
    sample_gates = [
        GL.GateCheck(id="g1", category="C", title="T1", status="PASS", plain_english="ok"),
        GL.GateCheck(id="g2", category="C", title="T2", status="BLOCK", plain_english="bad", blocking=True),
        GL.GateCheck(id="owner_signoff_gate", category="H", title="Signoff", status="WARN", plain_english="sign"),
    ]
    summary = GL.summarize_gates(sample_gates, root=tmp_path)
    assert summary["verdict"] == GL.VERDICT_BLOCKED
    assert len(summary["blockers"]) == 1 and summary["blockers"][0]["id"] == "g2"

    # 2) apex.security_audit.run_audit(root) PASS, WARN, and CRITICAL->BLOCKED handling
    fake_sec = types.ModuleType("apex.security_audit")
    fake_sec.run_audit = lambda r: {"critical_count": 0, "warning_count": 0, "findings": []}  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "apex.security_audit", fake_sec)
    rep_sec_pass = GL.run_go_live_readiness(tmp_path)
    assert next(g for g in rep_sec_pass["gates"] if g["id"] == "security_posture")["status"] == "PASS"
    assert rep_sec_pass["verdict"] == GL.VERDICT_READY

    fake_sec.run_audit = lambda r: {"findings": [{"severity": "HIGH", "rule_id": "H-02", "message": "advisory"}]}  # type: ignore[attr-defined]
    rep_sec_warn = GL.run_go_live_readiness(tmp_path)
    assert next(g for g in rep_sec_warn["gates"] if g["id"] == "security_posture")["status"] == "WARN"
    assert rep_sec_warn["verdict"] == GL.VERDICT_ATTENTION

    fake_sec.run_audit = lambda r: {"findings": [{"severity": "CRITICAL", "rule_id": "H-01", "message": "exposed key"}]}  # type: ignore[attr-defined]
    rep_sec = GL.run_go_live_readiness(tmp_path)
    g_sec = next(g for g in rep_sec["gates"] if g["id"] == "security_posture")
    assert g_sec["status"] == "BLOCK"
    assert rep_sec["verdict"] == GL.VERDICT_BLOCKED
    monkeypatch.delitem(sys.modules, "apex.security_audit", raising=False)

    # 3) Config exceeding HARD_CAP_USD forces BLOCKED on oms_safety_defaults
    cfg_p = tmp_path / "state" / "mainnet" / "config.json"
    cfg_p.parent.mkdir(parents=True, exist_ok=True)
    cfg_p.write_text(json.dumps({"cap_usd": 50_000.0, "max_dd": 0.10, "max_day": 0.03}), encoding="utf-8")
    rep_cap = GL.run_go_live_readiness(tmp_path)
    assert next(g for g in rep_cap["gates"] if g["id"] == "oms_safety_defaults")["status"] == "BLOCK"
    assert rep_cap["verdict"] == GL.VERDICT_BLOCKED
    cfg_p.unlink()

    # 4) Installed CEX adapter defaulting paper_only=False forces BLOCKED on multi_venue_readiness
    cex_p = tmp_path / "apex" / "desk" / "cex_adapters.py"
    cex_p.write_text("class BinanceAdapter:\n    def __init__(self, paper_only: bool = False): pass\n", encoding="utf-8")
    rep_cex = GL.run_go_live_readiness(tmp_path)
    g_mv = next(g for g in rep_cex["gates"] if g["id"] == "multi_venue_readiness")
    assert g_mv["status"] == "BLOCK"
    assert rep_cex["verdict"] == GL.VERDICT_BLOCKED


def test_kill_switch_active_halt_flag_surfaced_never_bypassed(tmp_path):
    _seed_minimal_passing_repo(tmp_path, with_ledger=True, with_fresh_data=True)
    halt_file = tmp_path / "state" / "mainnet" / "HALT"
    halt_file.parent.mkdir(parents=True, exist_ok=True)
    halt_file.write_text("operator halt\n", encoding="utf-8")
    flatten = tmp_path / "state/hl_core_exec/fixture/testnet/FLATTEN"
    flatten.parent.mkdir(parents=True)
    flatten.touch()

    rep = GL.run_go_live_readiness(tmp_path)
    ks = next(g for g in rep["gates"] if g["id"] == "kill_switch_infrastructure")
    assert ks["status"] == "WARN"
    assert "state/mainnet/HALT" in ks["evidence"]["active_halt_flags"]
    assert "state/hl_core_exec/fixture/testnet/FLATTEN" in ks["evidence"]["active_flatten_flags"]
    assert halt_file.exists() and flatten.exists()
    assert rep["verdict"] == GL.VERDICT_ATTENTION


def test_zero_secret_file_reads_with_poison_sentinels(tmp_path, monkeypatch):
    _seed_minimal_passing_repo(tmp_path, with_ledger=True, with_fresh_data=True)

    # Plant poison sentinel secret files across all restricted patterns
    poison_files = {
        "state/app/token": "POISON_APP_TOKEN_999111",
        "state/app/token.bak": "POISON_APP_TOKEN_BAK_999112",
        "state/app/viewers.json": '{"viewer": "POISON_VIEWERS_999222"}',
        "state/app/remote.json": '{"host": "POISON_REMOTE_999333"}',
        "state/app/alerts.json": '{"url": "https://ntfy.sh/POISON_NTFY_999334"}',
        "state/mainnet/run.ps1": '$env:HL_MAINNET_KEY="POISON_MAINNET_RUNPS1_999444"',
        "state/testnet/run.ps1": '$env:HL_TESTNET_KEY="POISON_TESTNET_RUNPS1_999555"',
        ".env": "SECRET_KEY=POISON_DOTENV_999666",
        "state/app/abliteration.key": "POISON_KEYFILE_999777",
        "data/hl/d1/leaked.key": "POISON_DATA_KEY_999888",
    }
    poison_resolved = set()
    for rel, content in poison_files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        poison_resolved.add(p.resolve())

    # Also write state/mainnet/config.json with sensitive addresses alongside safe booleans
    cfg_p = tmp_path / "state" / "mainnet" / "config.json"
    cfg_p.parent.mkdir(parents=True, exist_ok=True)
    cfg_p.write_text(
        json.dumps(
            {
                "cap_usd": 5000.0,
                "max_dd": 0.10,
                "max_day": 0.03,
                "exch_stops": False,
                "address": "0xDEAD00000000000000000000000000000000BEEF",
                "agent_address": "0xCAFE00000000000000000000000000000000FACE",
            }
        ),
        encoding="utf-8",
    )

    opened_secret_paths: List[str] = []
    real_open = builtins.open
    real_path_open = Path.open

    def guarded_open(file, *args, **kwargs):
        try:
            rp = Path(file).resolve()
            if rp in poison_resolved:
                opened_secret_paths.append(str(rp))
                raise AssertionError(f"Forbidden read of poison secret file: {rp}")
        except (TypeError, OSError):
            pass
        return real_open(file, *args, **kwargs)

    def guarded_path_open(self, *args, **kwargs):
        try:
            rp = self.resolve()
            if rp in poison_resolved:
                opened_secret_paths.append(str(rp))
                raise AssertionError(f"Forbidden Path.open on poison secret file: {rp}")
        except OSError:
            pass
        return real_path_open(self, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(Path, "open", guarded_path_open)

    report = GL.run_go_live_readiness(tmp_path)
    rendered_json = json.dumps(report)
    rendered_md = GL.render_go_live_markdown(report)

    assert opened_secret_paths == []
    assert report["verdict"] == GL.VERDICT_READY
    for canary in (
        "POISON_APP_TOKEN_999111",
        "POISON_APP_TOKEN_BAK_999112",
        "POISON_VIEWERS_999222",
        "POISON_REMOTE_999333",
        "POISON_NTFY_999334",
        "POISON_MAINNET_RUNPS1_999444",
        "POISON_TESTNET_RUNPS1_999555",
        "POISON_DOTENV_999666",
        "POISON_KEYFILE_999777",
        "POISON_DATA_KEY_999888",
        "0xDEAD00000000000000000000000000000000BEEF",
        "0xCAFE00000000000000000000000000000000FACE",
    ):
        assert canary not in rendered_json
        assert canary not in rendered_md


def test_stale_and_invalid_recorder_data_blocks_and_corrupt_ledger_blocks(tmp_path):
    _seed_minimal_passing_repo(tmp_path, with_ledger=True, with_fresh_data=True)
    # 1) 25h-old market data exceeds 24h limit -> MUST BLOCK
    stale_now = datetime.now(timezone.utc) + timedelta(hours=25)
    rep = GL.run_go_live_readiness(tmp_path, now_utc=stale_now)
    g9 = next(g for g in rep["gates"] if g["id"] == "recorder_and_data_freshness")
    assert g9["status"] == "BLOCK"
    assert g9["evidence"]["mode"] == "stale_data"
    assert g9["evidence"]["latest_age_h"] >= 24.5
    assert rep["verdict"] == GL.VERDICT_BLOCKED

    # 2) Future-dated mtime (>5m ahead) -> MUST BLOCK
    past_now = datetime.now(timezone.utc) - timedelta(hours=1)
    rep_fut = GL.run_go_live_readiness(tmp_path, now_utc=past_now)
    g9_f = next(g for g in rep_fut["gates"] if g["id"] == "recorder_and_data_freshness")
    assert g9_f["status"] == "BLOCK"
    assert g9_f["evidence"]["future_mtime_detected"] is True

    # 3) Non-market notes.txt alone under data/hl -> MUST BLOCK (not PASS!)
    (tmp_path / "data" / "hl" / "d1" / "BTC.parquet").unlink()
    (tmp_path / "data" / "hl" / "notes.txt").write_text("not market data", encoding="utf-8")
    rep_txt = GL.run_go_live_readiness(tmp_path)
    g9_txt = next(g for g in rep_txt["gates"] if g["id"] == "recorder_and_data_freshness")
    assert g9_txt["status"] == "BLOCK"
    assert g9_txt["evidence"]["file_count"] == 0

    # 4) Corrupt ledger (not_a_pilot, t=true, NaN, missing prev) MUST BLOCK even if fills.json exists
    ledger_p = tmp_path / "state" / "ledger" / "ledger.jsonl"
    ledger_p.write_text(
        '{"seq": 0, "t": true, "kind": "genesis", "registry": {"books": {"not_a_pilot": {}}}}\n'
        '{"seq": 1, "t": "2026-11-22T00:00:00Z", "val": NaN}\n'
        '{"seq": 2, "t": "2026-11-22T01:00:00Z", "kind": "tick"}\n',
        encoding="utf-8",
    )
    rep_corrupt = GL.run_go_live_readiness(tmp_path)
    g3 = next(g for g in rep_corrupt["gates"] if g["id"] == "ledger_integrity")
    assert g3["status"] == "BLOCK"
    assert g3["evidence"]["pilot_core_registered"] is False
    assert g3["evidence"]["malformed_lines"] >= 2
    assert g3["evidence"]["broken_chain_links"] >= 1


def test_cli_json_and_exit_codes(tmp_path, capsys):
    # 1) Empty temp dir -> BLOCKED -> exit code 2
    rc_empty = GL.main(["--root", str(tmp_path), "--json"])
    out_empty = capsys.readouterr().out
    parsed_empty = json.loads(out_empty)
    assert rc_empty == 2
    assert parsed_empty["verdict"] == GL.VERDICT_BLOCKED

    # 2) Complete passing fixture -> READY_FOR_OWNER_SIGNOFF -> exit code 0 (even under --strict)
    _seed_minimal_passing_repo(tmp_path, with_ledger=True, with_fresh_data=True)
    rc_ready = GL.main(["--root", str(tmp_path), "--json", "--strict"])
    out_ready = capsys.readouterr().out
    parsed_ready = json.loads(out_ready)
    assert rc_ready == 0
    assert parsed_ready["verdict"] == GL.VERDICT_READY
    assert parsed_ready["readiness_score_pct"] == 95.0

    # 3) Missing fills.json -> NEEDS_ATTENTION -> exit 0 normally, exit 1 under --strict
    (tmp_path / "state" / "ledger" / "fills.json").unlink()
    rc_attn = GL.main(["--root", str(tmp_path), "--json"])
    _ = capsys.readouterr()
    assert rc_attn == 0
    rc_attn_strict = GL.main(["--root", str(tmp_path), "--strict"])
    md_out = capsys.readouterr().out
    assert rc_attn_strict == 1
    assert "NEEDS ATTENTION" in md_out

    # 4) Standalone subprocess CLI check against repo root
    proc = subprocess.run(
        [sys.executable, "-m", "apex.ops_go_live", "--root", str(REPO_ROOT), "--json"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode in (0, 2), proc.stderr
    sub_report = json.loads(proc.stdout)
    assert len(sub_report["gates"]) == 10
    assert sub_report["owner_signoff_required"] is True


def test_gate_2_passes_the_signed_posture_and_warns_on_any_drift_from_it(tmp_path):
    """Gate 2 compares oms_switches.py with the owner's signed launch posture (tuesday_golive_preflight.LAUNCH_POSTURE_ON/OFF): the
    posture itself passes, a switch ON that the posture keeps OFF or OFF that it turns ON is a non-blocking WARN that names it."""
    _seed_minimal_passing_repo(tmp_path)
    sw_p = tmp_path / "apex" / "live" / "oms_switches.py"
    g = GL._gate_2_oms_safety_defaults(tmp_path)
    assert g.status == "PASS" and g.evidence["launch_posture_match"] is True, g
    assert sorted(g.evidence["oms_switches_default_on"]) == sorted(LAUNCH_POSTURE_ON)
    assert g.evidence["launch_posture_off"] == list(LAUNCH_POSTURE_OFF) == ["STAGGER_FULL_PASS", "TESTNET_HALT_PER_ORDER"]

    on = set(LAUNCH_POSTURE_ON) | {"STAGGER_FULL_PASS"}                  # an extra switch ON
    sw_p.write_text("".join(f"{n} = {n in on}\n" for n in ALL_OMS_SWITCHES), encoding="utf-8")
    g = GL._gate_2_oms_safety_defaults(tmp_path)
    assert g.status == "WARN" and g.blocking is False and g.evidence["posture_unexpected_on"] == ["STAGGER_FULL_PASS"]
    assert "STAGGER_FULL_PASS" in g.plain_english and g.evidence["launch_posture_match"] is False

    on = set(LAUNCH_POSTURE_ON) - {"FRESH_MID"}                         # a critical switch OFF
    sw_p.write_text("".join(f"{n} = {n in on}\n" for n in ALL_OMS_SWITCHES), encoding="utf-8")
    g = GL._gate_2_oms_safety_defaults(tmp_path)
    assert g.status == "WARN" and g.blocking is False and g.evidence["posture_unexpected_off"] == ["FRESH_MID"]

    sw_p.write_text("".join(f"{n} = False\n" for n in ALL_OMS_SWITCHES), encoding="utf-8")   # the pre-sign-off all-OFF file
    g = GL._gate_2_oms_safety_defaults(tmp_path)
    assert g.status == "WARN" and sorted(g.evidence["posture_unexpected_off"]) == sorted(LAUNCH_POSTURE_ON)
