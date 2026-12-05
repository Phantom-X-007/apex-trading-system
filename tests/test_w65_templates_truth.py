"""W65 docs/templates truth lint (Pure Lane A; reads files only).

Pins the doc fixes for audit rows R-073, R-064, R-044, N-002, N-003, N-011 and the CEIL sweep advice:

- R-073: the HyperEVM keeper reads its gas cap only from mev_bot/.env (mev_bot/keeper_engine.mjs loadConfig, default 500 gwei).
  A gas-cap line in deploy/ is read by nothing, so no file under deploy/ may name the variable, and no tracked file outside
  mev_bot/ may assign it a value (the level is the owner's decision, never pre-filled by a doc or template).
- R-064: the urgent runbook rows must never tell the owner to close by hand before FLATTEN / HALT / revoking the API wallet.
- R-044, N-002, N-003, N-011, CEIL-8: the wording the owner relies on stays accurate.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GAS_VAR = "APEX_MAX_GAS_" + "GWEI"                     # split so this file never matches its own scan
ASSIGN_RE = re.compile(r"(?m)^[\s>`#-]*" + GAS_VAR + r"\s*=\s*[0-9]")
TEMPLATES = [ROOT / "deploy" / "env_templates" / "stage1_7_tokyo.env.example",
             ROOT / "deploy" / "env_templates" / "stage1_7_eu.env.example"]
RUNBOOK = ROOT / "docs" / "RUNBOOK.md"
MONDAY = ROOT / "docs" / "MONDAY_ZERO_CAPITAL_LAUNCH.md"
FLEET_README = ROOT / "deploy" / "README_VPS_FLEET.md"

# Outside this PR's owned files; still assigns the dead 2.0 value. Remove the entry when that runbook is corrected.
KNOWN_PENDING = frozenset({"docs/TUESDAY_GO_LIVE_RUNBOOK.md"})
TEXT_SUFFIXES = {".md", ".txt", ".example", ".env", ".py", ".mjs", ".js", ".cjs", ".ts", ".sh", ".ps1", ".yml", ".yaml",
                 ".json", ".toml", ".ini", ".cfg", ".service", ".timer", ".conf", ".html", ".css"}


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def _tracked(prefix: str = "") -> list[str]:
    try:
        out = subprocess.run(["git", "ls-files", "-z", "--", prefix or "."], cwd=ROOT, capture_output=True, timeout=60, check=True)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("git ls-files unavailable")
    return [f for f in out.stdout.decode("utf-8", "replace").split("\0") if f]


def _is_text(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return Path(rel).suffix.lower() in TEXT_SUFFIXES or name.startswith(".env")


def test_no_gas_cap_anywhere_under_deploy():
    hits = []
    for rel in _tracked("deploy"):
        if not _is_text(rel):
            continue
        p = ROOT / rel
        if p.is_file() and GAS_VAR in p.read_text(encoding="utf-8", errors="replace"):
            hits.append(rel)
    assert not hits, f"{GAS_VAR} under deploy/ is read by nothing (the keeper reads mev_bot/.env): {hits}"


def test_no_gas_cap_value_assigned_outside_mev_bot():
    hits = []
    for rel in _tracked():
        if rel.startswith(("mev_bot/", "docs/archive/")) or rel in KNOWN_PENDING or not _is_text(rel):
            continue
        p = ROOT / rel
        if p.is_file() and ASSIGN_RE.search(p.read_text(encoding="utf-8", errors="replace")):
            hits.append(rel)
    assert not hits, f"{GAS_VAR} is set only in mev_bot/.env, by the owner; these files pre-fill a value: {hits}"


def test_monday_names_the_real_gas_variable_and_leaves_the_value_to_the_owner():
    text = _read(MONDAY)
    assert not ASSIGN_RE.search(text)
    i = text.index("**Gas cap (owner decision")
    block = text[i:i + 2500]
    for needle in (GAS_VAR, "mev_bot/.env", "**500 gwei**", "2 gwei cannot earn in cascades", "1.25 HYPE", "Nobody else picks it"):
        assert needle in block, needle


def test_template_gas_comment_points_to_mev_bot_env():
    for p in TEMPLATES[:1] + [ROOT / "deploy" / ".env.example"]:
        text = _read(p)
        assert "OWNER decision" in text and "mev_bot/.env" in text, p.name


def _urgent_rows() -> list[str]:
    text = _read(RUNBOOK)
    start = text.index("### Real money (urgent)")
    end = text.index("\n### ", start + 1)
    return [ln for ln in text[start:end].splitlines() if ln.startswith("| `")]


HAND_CLOSE_RE = re.compile(r"close[^|]{0,60}?(?:by hand|yourself)", re.IGNORECASE)
STOP_RE = re.compile(r"FLATTEN|HALT|revoke", re.IGNORECASE)


def test_runbook_urgent_rows_never_close_by_hand_before_flatten_or_halt():
    rows = _urgent_rows()
    assert len(rows) >= 5
    for row in rows:
        todo = row.rstrip().rstrip("|").rsplit("|", 1)[-1]
        m = HAND_CLOSE_RE.search(todo)
        if m:
            assert STOP_RE.search(todo[:m.start()]), f"urgent row says close by hand before FLATTEN/HALT/revoke: {row[:80]}"


def test_runbook_quiet_row_stops_confirms_then_closes():
    quiet = next(r for r in _urgent_rows() if "LOOP IS QUIET" in r)
    todo = quiet.rstrip().rstrip("|").rsplit("|", 1)[-1]
    i_stop, i_ack, i_close = todo.index("FLATTEN"), todo.index("acknowledgement"), todo.index("close by hand")
    assert i_stop < i_ack < i_close
    assert "revoke" in todo


def test_runbook_disarm_with_positions_points_to_halt_or_flatten():
    text = _read(RUNBOOK)
    i = text.index("**Disarm with positions open stops the limits")
    para = text[i:i + 700]
    assert "use HALT" in para and "FLATTEN" in para and "flat" in para


def test_sweep_is_on_the_operating_checklists():
    for p in (RUNBOOK, MONDAY, FLEET_README):
        assert re.search(r"[Ss]weep profits from hot wallets", _read(p)), p.name


def test_key_layout_says_separated_not_isolated():
    for p in TEMPLATES:
        text = _read(p)
        assert "SEPARATES wallets; it does NOT ISOLATE them" in text and "same Unix user" in text, p.name
    for p in (FLEET_README, MONDAY):
        assert "separates wallets; it does not isolate them" in _read(p), p.name


def test_per_bot_executor_documented():
    for p in (TEMPLATES[0], FLEET_README):
        text = _read(p)
        assert "EXECUTOR_OPERATOR_MISMATCH" in text and "<PREFIX>_EXECUTOR_V3_ADDRESS_<chainId>" in text, p.name


def test_clock_alarm_described_as_alert_only_and_no_dead_clock_line():
    for p in TEMPLATES:
        text = _read(p)
        assert not re.search(r"(?m)^APEX_CLOCK_MAX_OFFSET_MS\s*=", text), p.name
        assert "ALARM ONLY" in text and "clock_drift.json" in text, p.name
