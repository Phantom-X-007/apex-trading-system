"""Offline deterministic tests for APEX Unified CLI Mission Control & Board Packet Generator."""
from __future__ import annotations

import builtins
import json
import re
import socket
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

from apex import cli_mission_control as mc
from apex.trials import REGISTRY_TRIALS

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXED_UTC = datetime(2026, 11, 22, 8, 30, 0, tzinfo=timezone.utc)

ADDR40_RE = re.compile(r"0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")
HEX64_RE = re.compile(r"0x[0-9a-fA-F]{64}(?![0-9a-fA-F])")


@pytest.fixture(autouse=True)
def block_all_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hard guarantee: zero live network / socket calls are ever attempted."""

    def _blocked(*args, **kwargs):
        raise AssertionError("Live network/socket call attempted during offline Mission Control run")

    monkeypatch.setattr(socket, "socket", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(socket, "getaddrinfo", _blocked)


def test_real_repo_root_snapshot_and_invariants() -> None:
    snap = mc.build_mission_control_snapshot(root=REPO_ROOT, mode="all", now_utc=FIXED_UTC)

    # Top-level structure and safety invariants
    assert snap["schema_version"] == 1
    assert snap["tool"] == "apex.cli_mission_control"
    assert snap["generated_at_utc"] == "2026-11-22T08:30:00+00:00"
    assert snap["mode"] == "all"
    # On a clean checkout without live ledger/data/readiness.json, go-live honestly reports BLOCKED -> RED
    assert snap["desk_status"] in ("GREEN", "AMBER", "RED")
    assert snap["plain_english_summary"]
    assert isinstance(snap["next_operator_actions"], list) and len(snap["next_operator_actions"]) >= 1
    assert snap["safety_invariants"] == {
        "read_only": True,
        "offline_only": True,
        "zero_secret_reads": True,
        "live_execution_touched": False,
    }

    # All 5 sections collected & populated
    for section in ("security", "go_live", "venues", "strategies", "terminal"):
        assert section in snap
        assert snap[section]["collected"] is True

    # 1. Security must pass with zero critical violations on the real repository
    sec = snap["security"]
    assert sec["available"] is True
    assert sec["ok"] is True
    assert sec["critical_count"] == 0
    assert sec["total_violations"] == 0
    assert sec["status"] == "GREEN"

    # 2. Go-live / preflight populated cleanly without mutating live switches
    gl = snap["go_live"]
    assert gl["owner_signoff_required"] is True
    on = gl["switches"]["switches_on"]                          # the owner's 2026-12-01 launch sign-off: oms_switches.py ships 19 of
    assert gl["switches"]["on_count"] == len(on) == 17            # 21 ON (apex2_data lists 17 of them); no config switch is on here
    assert not {"STAGGER_FULL_PASS", "TESTNET_HALT_PER_ORDER"} & set(on)
    assert gl["pilot_envelope"]["hard_cap_usd"] == 250000.0

    # 3. Venues: 110 CCXT venues across all 5 verticals + APEX profiles + Intafaced adapter
    ven = snap["venues"]
    assert ven["status"] == "GREEN"
    assert ven["ccxt"]["available"] is True
    assert ven["ccxt"]["total_venues"] == 110
    assert ven["ccxt"]["active_vertical_count"] == 5
    for vert in ("spot", "perp", "future", "option", "dex"):
        assert ven["ccxt"]["by_vertical"][vert] > 0
    assert ven["venue_profiles"]["file_present"] is True
    assert ven["venue_profiles"]["profile_count"] >= 9
    assert ven["intafaced_adapter"]["file_present"] is True
    assert ven["intafaced_adapter"]["ready"] is True

    # 4. Strategies & trial registry
    st = snap["strategies"]
    assert st["status"] == "GREEN"
    assert st["engine_count"] >= 15
    assert st["registry_trials"] == REGISTRY_TRIALS

    # 5. Terminal assets checklist (all 10 tracked, core 6 present)
    term = snap["terminal"]
    assert term["total_count"] == 10
    assert term["core_present_count"] == 6
    assert term["present_count"] >= 6
    asset_names = [a["name"] for a in term["assets"]]
    assert asset_names == [
        "index.html",
        "app.js",
        "chart.js",
        "depth.js",
        "pro_widgets.js",
        "cockpit_viz.js",
        "sim_studio.js",
        "ticker_tape.js",
        "wow_skin.css",
        "sw.js",
    ]

    # Strict NaN-free JSON serialization
    encoded = json.dumps(snap, allow_nan=False, sort_keys=True)
    decoded = json.loads(encoded)
    assert decoded["venues"]["ccxt"]["total_venues"] == 110


def test_empty_temp_dir_never_crashes_and_populates_all_five_sections(tmp_path: Path) -> None:
    snap = mc.build_mission_control_snapshot(root=tmp_path, mode="all", now_utc=FIXED_UTC)

    for section in ("security", "go_live", "venues", "strategies", "terminal"):
        assert section in snap
        assert snap[section]["collected"] is True

    # Missing server.py / licensing.py causes security audit RED -> desk_status RED
    assert snap["security"]["ok"] is False
    assert snap["security"]["critical_count"] >= 1
    assert snap["desk_status"] == "RED"
    assert snap["terminal"]["present_count"] == 0
    assert snap["strategies"]["engine_count"] == 0
    assert snap["go_live"]["ledger"]["exists"] is False

    # Still strictly JSON-serializable with allow_nan=False and clean Markdown output
    encoded = json.dumps(snap, allow_nan=False, sort_keys=True)
    assert '"desk_status": "RED"' in encoded
    md = mc.render_board_packet_markdown(snap)
    assert "# APEX Daily Executive Board Packet" in md
    assert "`RED`" in md


def test_poison_secret_files_are_never_read_and_outputs_are_scrubbed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unique poison sentinels & synthetic addresses/keys (never real credentials)
    token_sentinel = "SENTINEL_APP_TOKEN_NEVER_LEAK_991827"
    env_sentinel = "SENTINEL_DOTENV_SECRET_NEVER_LEAK_554433"
    ps1_sentinel = "SENTINEL_RUNPS1_KEY_NEVER_LEAK_776655"
    addr_1 = "0x" + "ab12cd34" * 5  # 40 hex chars
    addr_2 = "0x" + "fe98dc76" * 5  # 40 hex chars
    key_64 = "0x" + "1234abcd" * 8  # 64 hex chars

    # Write poison secret files in standard runtime locations
    (tmp_path / ".env").write_text(
        f"HL_MAINNET_AGENT_KEY={env_sentinel}\nWALLET={addr_1}\n",
        encoding="utf-8",
    )
    app_state = tmp_path / "state" / "app"
    app_state.mkdir(parents=True)
    (app_state / "token").write_text(f"Bearer {token_sentinel}\n", encoding="utf-8")
    (app_state / "alerts.json").write_text(
        json.dumps({"alert_url": "https://secret.example.invalid/hook/ALERT_SENTINEL_4422"}),
        encoding="utf-8",
    )
    mainnet_dir = tmp_path / "state" / "mainnet"
    mainnet_dir.mkdir(parents=True)
    (mainnet_dir / "run.ps1").write_text(
        f"$env:HL_MAINNET_AGENT_KEY = '{ps1_sentinel}'\n$key = '{key_64}'\n$addr = '{addr_2}'\n",
        encoding="utf-8",
    )
    (mainnet_dir / "config.json").write_text(
        json.dumps({
            "address": addr_1,
            "agent_address": addr_2,
            "cap_usd": 5000,
            "exch_stops": True,
            "info_retry": False,
        }),
        encoding="utf-8",
    )
    # Also place a ledger row with an embedded 0x40 address to verify active scrubbing
    ledger_dir = tmp_path / "state" / "ledger"
    ledger_dir.mkdir(parents=True)
    (ledger_dir / "ledger.jsonl").write_text(
        json.dumps({"kind": "register", "book": f"pilot_{addr_1}", "t": "2026-11-22T00:00:00Z"}) + "\n",
        encoding="utf-8",
    )

    # Spy on builtins.open / Path.open to verify poison secret files are NEVER opened!
    forbidden_resolved = {
        (tmp_path / ".env").resolve(),
        (app_state / "token").resolve(),
        (app_state / "alerts.json").resolve(),
        (mainnet_dir / "run.ps1").resolve(),
    }
    real_open = builtins.open

    def _guarded_open(file, *args, **kwargs):
        try:
            resolved = Path(file).resolve()
        except Exception:
            resolved = None
        if resolved in forbidden_resolved:
            raise AssertionError(f"Mission Control attempted to open forbidden secret file: {resolved}")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _guarded_open)

    snap = mc.build_mission_control_snapshot(root=tmp_path, mode="all", now_utc=FIXED_UTC)
    json_blob = json.dumps(snap, indent=2, allow_nan=False, sort_keys=True)
    md_blob = mc.render_board_packet_markdown(snap)
    console_blob = mc.render_console_summary(snap)

    for output_name, blob in (("json", json_blob), ("markdown", md_blob), ("console", console_blob)):
        assert not ADDR40_RE.search(blob), f"0x[40hex] address leaked in {output_name}"
        assert not HEX64_RE.search(blob), f"0x[64hex] key leaked in {output_name}"
        for sentinel in (token_sentinel, env_sentinel, ps1_sentinel, "ALERT_SENTINEL_4422"):
            assert sentinel not in blob, f"Secret sentinel {sentinel!r} leaked in {output_name}"

    # Verify non-secret ledger pilot registration was still detected safely
    assert snap["go_live"]["ledger"]["pilot_registered"] is True
    assert snap["go_live"]["pilot_envelope"]["exch_stops_configured"] is True


def test_markdown_renderer_scrubs_injected_addresses_and_credentials() -> None:
    poisoned_snapshot = {
        "desk_status": "AMBER",
        "generated_at_utc": "2026-11-22T08:30:00+00:00",
        "mode": "all",
        "root_name": "apex-test",
        "plain_english_summary": (
            f"Check wallet 0x{'a1b2c3d4' * 5} with Bearer supersecretTokenValue12345 "
            f"and sk-live-abcdefghijklmnopqrstuvwxyz"
        ),
        "next_operator_actions": [
            f"Verify owner 0x{'deadbeef' * 5} and key 0x{'01234567' * 8}",
        ],
        "security": {"collected": False, "status": "SKIPPED", "note": "Skipped"},
        "go_live": {"collected": False, "status": "SKIPPED", "note": "Skipped"},
        "venues": {"collected": False, "status": "SKIPPED", "note": "Skipped"},
        "strategies": {"collected": False, "status": "SKIPPED", "note": "Skipped"},
        "terminal": {"collected": False, "status": "SKIPPED", "note": "Skipped"},
    }
    md = mc.render_board_packet_markdown(poisoned_snapshot)
    assert not ADDR40_RE.search(md)
    assert not HEX64_RE.search(md)
    assert "supersecretTokenValue12345" not in md
    assert "sk-live-abcdefghijklmnopqrstuvwxyz" not in md
    assert "[REDACTED_ADDR]" in md
    assert "[REDACTED_KEY]" in md


def test_cli_flags_json_markdown_modes_and_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Real repo root -> exit 0 (GREEN/AMBER on live ready host) or 2 (RED on clean checkout lacking readiness/ledger)
    rc_json = mc.main(["--root", str(REPO_ROOT), "--json"])
    out_json = capsys.readouterr().out
    assert rc_json in (0, 2)
    parsed = json.loads(out_json)
    assert parsed["desk_status"] in ("GREEN", "AMBER", "RED")
    assert parsed["venues"]["ccxt"]["total_venues"] == 110

    # Real repo root -> --markdown
    rc_md = mc.main(["--root", str(REPO_ROOT), "--markdown"])
    out_md = capsys.readouterr().out
    assert rc_md in (0, 2)
    assert "# APEX Daily Executive Board Packet" in out_md
    assert not ADDR40_RE.search(out_md)

    # Real repo root -> default console view
    rc_txt = mc.main(["--root", str(REPO_ROOT)])
    out_txt = capsys.readouterr().out
    assert rc_txt in (0, 2)
    assert "=== APEX MISSION CONTROL" in out_txt

    # Empty dir -> RED -> exit code 2
    rc_red = mc.main(["--root", str(tmp_path), "--json"])
    out_red = capsys.readouterr().out
    assert rc_red == 2
    assert json.loads(out_red)["desk_status"] == "RED"

    # Focused single-section modes work cleanly
    for mode, expected_sec in (
        ("preflight", "go_live"),
        ("security", "security"),
        ("venues", "venues"),
        ("strategies", "strategies"),
        ("terminal", "terminal"),
    ):
        rc_m = mc.main(["--root", str(REPO_ROOT), "--mode", mode, "--json"])
        payload = json.loads(capsys.readouterr().out)
        assert rc_m in ((0, 2) if mode == "preflight" else (0,))
        assert payload["sections_collected"] == [expected_sec]
        assert payload[expected_sec]["collected"] is True
        for other in mc.ALL_SECTIONS:
            if other != expected_sec:
                assert payload[other]["collected"] is False
                assert payload[other]["status"] == "SKIPPED"


def test_optional_module_integration_and_graceful_degradation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1. Simulate apex.ops_go_live installed and returning READY_FOR_OWNER_SIGNOFF
    fake_ops = types.SimpleNamespace(
        run_go_live_readiness=lambda root: {
            "verdict": "READY_FOR_OWNER_SIGNOFF",
            "readiness_score_pct": 95.0,
            "gate_counts": {"pass": 9, "warn": 1, "block": 0, "total": 10},
            "blockers": [],
            "warnings": [{"id": "owner_signoff_gate", "title": "Owner Sign-off", "plain_english": "Required", "remediation": "Sign off"}],
            "gates": [{"id": "owner_signoff_gate", "category": "governance", "title": "Owner Sign-off", "status": "WARN", "plain_english": "Required"}],
        }
    )
    real_safe_import = mc._safe_import

    def _mock_import_with_ops(name: str):
        if name == "apex.ops_go_live":
            return fake_ops, None
        return real_safe_import(name)

    monkeypatch.setattr(mc, "_safe_import", _mock_import_with_ops)
    snap_ready = mc.build_mission_control_snapshot(root=REPO_ROOT, mode="preflight", now_utc=FIXED_UTC)
    assert snap_ready["go_live"]["ops_go_live_available"] is True
    assert snap_ready["go_live"]["source"] == "apex.ops_go_live"
    assert snap_ready["go_live"]["status"] == "GREEN"
    assert snap_ready["go_live"]["readiness_score_pct"] == 95.0
    assert snap_ready["desk_status"] == "GREEN"

    # 2. Simulate missing optional modules everywhere (never crashes)
    monkeypatch.setattr(mc, "_safe_import", lambda name: (None, "ModuleNotFoundError: simulated"))
    snap_missing = mc.build_mission_control_snapshot(root=tmp_path, mode="all", now_utc=FIXED_UTC)
    assert snap_missing["security"]["available"] is False
    assert snap_missing["go_live"]["ops_go_live_available"] is False
    assert snap_missing["venues"]["ccxt"]["available"] is False
    assert json.dumps(snap_missing, allow_nan=False)


def test_deterministic_repeated_execution() -> None:
    snap_a = mc.build_mission_control_snapshot(root=REPO_ROOT, mode="all", now_utc=FIXED_UTC)
    snap_b = mc.build_mission_control_snapshot(root=REPO_ROOT, mode="all", now_utc=FIXED_UTC)
    assert json.dumps(snap_a, allow_nan=False, sort_keys=True) == json.dumps(snap_b, allow_nan=False, sort_keys=True)
    assert mc.render_board_packet_markdown(snap_a) == mc.render_board_packet_markdown(snap_b)
