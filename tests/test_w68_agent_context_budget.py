"""Mechanical guard for APEX always-loaded agent context, instruction parity, and handoff hygiene.

Enforces (Wave 68 Blueprint PR 1, auto-discovered by Fast Gate via `tests/fast_gate_suites.py`):
  1. Always-loaded instruction budget: `AGENTS.md` + `CLAUDE.md` <= 14 KiB UTF-8.
  2. Active handoff budget: `docs/AGENT_HANDOFF.md` <= 16 KiB UTF-8 and <= 125 lines.
  3. One-home-per-fact integrity:
     - `AGENTS.md` points to `scripts/check_lane_guard.py` as the Lane B source of truth
       and does not duplicate stale inline Lane B folder/file enumerations.
     - `docs/AGENT_HANDOFF.md` does not carry stale hardcoded Control Center version `v26.1.1`
       or stale hardcoded `63 rules` CODEOWNERS counts.
     - Every `docs/archive/*.md` linked in `docs/AGENT_HANDOFF.md` exists on disk, and
       recent verbatim archive SHA-256 digests (>= 2026-12-03) match the files on disk.
  4. Protected-file rule consistency: `skills/apex-session-handoff/SKILL.md` directs trial
     proposals to `docs/pending/` and never instructs direct edits to `docs/HL_EDGE.md` or
     `apex/trials.py`.
  5. Codex config parity: `.codex/config.toml` and `configs/codex-astra.toml` match byte-for-byte,
     do not pin retired `gpt-6-astra` or `medium` reasoning effort, and use `high` effort.

Includes negative-control unit tests proving each validator fails closed on planted violations.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

MAX_ALWAYS_LOADED_BYTES = 14 * 1024
MAX_HANDOFF_BYTES = 16 * 1024
MAX_HANDOFF_LINES = 125

_ARCHIVE_SHA_RE = re.compile(
    r"\(archive/(AGENT_HANDOFF_[^)]+\.md)\)\s*\(SHA-256\s+`([0-9A-Fa-f]{64})`\)"
)
_ARCHIVE_LINK_RE = re.compile(r"\(archive/(AGENT_HANDOFF_[^)]+\.md)\)")
_DIRECT_TRIAL_EDIT_RE = re.compile(
    r"register\s+in\s+`?docs/HL_EDGE\.md`?\s+and\s+bump\s+`?apex/trials\.py`?",
    re.IGNORECASE,
)
_PINNED_SHA_ARCHIVES = (
    "AGENT_HANDOFF_2026-12-03_PRE_W59.md",
    "AGENT_HANDOFF_2026-12-05_PRE_W62.md",
    "AGENT_HANDOFF_WAVES61_63_2026-12-06.md",
)


def validate_always_loaded_budget(agents_bytes: bytes, claude_bytes: bytes) -> list[str]:
    errors: list[str] = []
    total = len(agents_bytes) + len(claude_bytes)
    if total > MAX_ALWAYS_LOADED_BYTES:
        errors.append(
            f"Always-loaded instructions exceed budget: {total} B > {MAX_ALWAYS_LOADED_BYTES} B "
            f"(AGENTS.md={len(agents_bytes)} B, CLAUDE.md={len(claude_bytes)} B)"
        )
    return errors


def validate_handoff_budget(handoff_text: str) -> list[str]:
    errors: list[str] = []
    raw_bytes = len(handoff_text.encode("utf-8"))
    lines = handoff_text.splitlines()
    if raw_bytes > MAX_HANDOFF_BYTES:
        errors.append(f"docs/AGENT_HANDOFF.md exceeds byte budget: {raw_bytes} B > {MAX_HANDOFF_BYTES} B")
    if len(lines) > MAX_HANDOFF_LINES:
        errors.append(f"docs/AGENT_HANDOFF.md exceeds line budget: {len(lines)} > {MAX_HANDOFF_LINES}")
    if "v26.1.1" in handoff_text or "apex-shell-v26-1-1" in handoff_text:
        errors.append("docs/AGENT_HANDOFF.md contains stale hardcoded Control Center version (v26.1.1)")
    if "(`63` rules)" in handoff_text or "(63 rules)" in handoff_text:
        errors.append("docs/AGENT_HANDOFF.md contains stale hardcoded CODEOWNERS count (63 rules)")
    return errors


def validate_agents_single_source(agents_text: str) -> list[str]:
    errors: list[str] = []
    if "scripts/check_lane_guard.py" not in agents_text:
        errors.append("AGENTS.md must reference scripts/check_lane_guard.py as the Lane B source of truth")
    stale_enum = "folders `apex/live/` (all of it, including `oms_switches.py`"
    if stale_enum in agents_text:
        errors.append("AGENTS.md still duplicates the drifted inline Lane B path enumeration")
    for required in ("Verdict matches every finding", "Two-failed-fixes rule", "different vendor"):
        if required not in agents_text:
            errors.append(f"AGENTS.md missing required Blueprint discipline marker: {required!r}")
    return errors


def validate_skill_protected_boundary(skill_text: str) -> list[str]:
    errors: list[str] = []
    if _DIRECT_TRIAL_EDIT_RE.search(skill_text):
        errors.append("SKILL.md contradicts AGENTS.md by instructing direct edits to docs/HL_EDGE.md and apex/trials.py")
    if "docs/pending/" not in skill_text:
        errors.append("SKILL.md must route new trial proposals to docs/pending/")
    return errors


def validate_codex_config(dot_codex_text: str, reviewable_text: str) -> list[str]:
    errors: list[str] = []
    if dot_codex_text != reviewable_text:
        errors.append(".codex/config.toml and configs/codex-astra.toml have drifted apart")
    if 'model = "gpt-6-astra"' in dot_codex_text:
        errors.append("Codex config still pins retired model gpt-6-astra")
    if 'model_reasoning_effort = "medium"' in dot_codex_text:
        errors.append("Codex config still uses retired medium-effort trial default")
    if 'model_reasoning_effort = "high"' not in dot_codex_text:
        errors.append('Codex config must set model_reasoning_effort = "high"')
    return errors


# ---------------------------------------------------------------------------
# Live repository checks
# ---------------------------------------------------------------------------

def test_always_loaded_instruction_budget():
    agents_bytes = (ROOT / "AGENTS.md").read_bytes()
    claude_bytes = (ROOT / "CLAUDE.md").read_bytes()
    assert validate_always_loaded_budget(agents_bytes, claude_bytes) == []


def test_agents_md_single_source_and_blueprint_rules():
    agents_text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert validate_agents_single_source(agents_text) == []


def test_agent_handoff_budget_and_archive_integrity():
    handoff_text = (ROOT / "docs" / "AGENT_HANDOFF.md").read_text(encoding="utf-8")
    assert validate_handoff_budget(handoff_text) == []

    archive_dir = ROOT / "docs" / "archive"
    linked = _ARCHIVE_LINK_RE.findall(handoff_text)
    assert linked, "docs/AGENT_HANDOFF.md should link archived handoffs under docs/archive/"
    for fname in linked:
        assert (archive_dir / fname).is_file(), f"Missing linked archive file: docs/archive/{fname}"

    hashed = dict(_ARCHIVE_SHA_RE.findall(handoff_text))
    for fname in _PINNED_SHA_ARCHIVES:
        assert fname in hashed, f"Missing SHA-256 entry for docs/archive/{fname}"
        actual_sha = hashlib.sha256((archive_dir / fname).read_bytes()).hexdigest().upper()
        assert actual_sha == hashed[fname].upper(), f"SHA-256 mismatch for docs/archive/{fname}"


def test_session_handoff_skill_respects_protected_files():
    skill_text = (ROOT / "skills" / "apex-session-handoff" / "SKILL.md").read_text(encoding="utf-8")
    assert validate_skill_protected_boundary(skill_text) == []


def test_codex_config_parity_and_defaults():
    dot_codex = (ROOT / ".codex" / "config.toml").read_text(encoding="utf-8")
    reviewable = (ROOT / "configs" / "codex-astra.toml").read_text(encoding="utf-8")
    assert validate_codex_config(dot_codex, reviewable) == []


# ---------------------------------------------------------------------------
# Negative-control tests (prove every validator catches planted faults)
# ---------------------------------------------------------------------------

def test_validators_catch_planted_violations():
    assert validate_always_loaded_budget(b"a" * 13_000, b"b" * 2_000)
    assert validate_handoff_budget("x" * (MAX_HANDOFF_BYTES + 1))
    assert validate_handoff_budget("\n".join(["line"] * (MAX_HANDOFF_LINES + 1)))
    assert validate_handoff_budget("Control Center (v26.1.1)")
    assert validate_handoff_budget("CODEOWNERS (`63` rules)")
    assert validate_agents_single_source("no pointer here")
    assert validate_agents_single_source(
        "scripts/check_lane_guard.py folders `apex/live/` (all of it, including `oms_switches.py` "
        "Verdict matches every finding Two-failed-fixes rule different vendor"
    )
    assert validate_skill_protected_boundary("register in `docs/HL_EDGE.md` and bump `apex/trials.py`")
    assert validate_codex_config(
        'model = "gpt-6-astra"\nmodel_reasoning_effort = "medium"\n',
        'model = "gpt-6-astra"\nmodel_reasoning_effort = "medium"\n',
    )
    assert validate_codex_config(
        'model = "gpt-6.2-astra"\nmodel_reasoning_effort = "high"\n',
        'model = "gpt-6.2-astra"\nmodel_reasoning_effort = "low"\n',
    )
