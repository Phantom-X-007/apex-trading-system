"""W65 docs lint: no go-live doc may tell the owner that systemd `%H` is the fleet host id (#645, audit R-081 / R-122).

Since #645 an armed `deploy/fleet_supervisor.mjs` refuses (exit 2) an `APEX_FLEET_HOST_ID` that is missing or equal to the
machine hostname, which is what the unit's `APEX_FLEET_HOST_ID=%H` resolves to; `%H` is only the disarmed default. A doc
paragraph that ties `%H` to the fleet host id must say so ("disarmed default"). Archived and audit-patch text is history and
is not scanned. The go-live docs must also carry the drop-in, the one-off lease migration and the per-bot key/executor rule.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SCAN_DIRS = ("docs", "deploy")
SKIP_PARTS = {"archive", "audit", "node_modules"}

# `%H` as a systemd specifier; strftime use such as `%H:%M` is not one.
SYSTEMD_H_RE = re.compile(r"%H(?![:%A-Za-z0-9])")
HOST_ID_RE = re.compile(r"APEX_FLEET_HOST_ID|host[ -]id", re.IGNORECASE)
QUALIFIER = "disarmed default"

DROP_IN = "deploy/systemd/apex-mev-fleet.service.d/host-id.conf.example"
LEASE = "state/paper/fleet_owner.json"


def _docs() -> list[Path]:
    out: list[Path] = sorted(ROOT.glob("*.md"))
    for d in SCAN_DIRS:
        for p in sorted((ROOT / d).rglob("*.md")):
            rel = p.relative_to(ROOT)
            if SKIP_PARTS.intersection(rel.parts[:-1]):
                continue
            out.append(p)
    return out


def _paragraphs(text: str) -> list[str]:
    return [p for p in re.split(r"\n\s*\n", text.replace("\r\n", "\n")) if p.strip()]


def offending_paragraphs(text: str) -> list[str]:
    """Paragraphs that tie `%H` to the fleet host id without calling it the disarmed default."""
    return [
        p
        for p in _paragraphs(text)
        if SYSTEMD_H_RE.search(p) and HOST_ID_RE.search(p) and QUALIFIER not in p.lower()
    ]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_lint_catches_the_old_wording_and_passes_the_new() -> None:
    old = "The host id is `APEX_FLEET_HOST_ID` (the systemd unit sets it to `%H`, the hostname), else the hostname."
    old_runbook = "`APEX_FLEET_HOST_ID` (systemd `%H`, compose falls back to `APEX_HOST_ID`) names each supervisor's host."
    new = "The unit's `APEX_FLEET_HOST_ID=%H` is only the **disarmed default**: set an explicit id in `host-id.conf`."
    strftime = "The fleet host id is logged `(last at {watch:%H:%M} UTC)`."
    assert offending_paragraphs(old)
    assert offending_paragraphs(old_runbook)
    assert not offending_paragraphs(new)
    assert not offending_paragraphs(strftime)


def test_no_doc_says_percent_h_is_the_fleet_host_id() -> None:
    docs = _docs()
    assert len(docs) > 20, "doc scan found too few files; the glob is broken"
    bad = []
    for p in docs:
        for para in offending_paragraphs(p.read_text(encoding="utf-8", errors="replace")):
            bad.append(f"{p.relative_to(ROOT).as_posix()}: {para.strip()[:160]}")
    assert not bad, "docs tie systemd %H to the fleet host id (it is only the disarmed default since #645):\n" + "\n".join(bad)


def test_drop_in_template_exists_and_is_a_placeholder() -> None:
    text = _read(DROP_IN)
    assert "Environment=APEX_FLEET_HOST_ID=REPLACE_WITH_UNIQUE_HOST_ID" in text


def test_go_live_docs_carry_drop_in_migration_and_per_bot_signers() -> None:
    readme = _read("deploy/README.md")
    assert DROP_IN in readme and LEASE in readme
    assert "One-off migration" in readme

    fleet = _read("deploy/README_VPS_FLEET.md")
    for needle in (DROP_IN, "SIGNER_COLLISION", "<PREFIX>_EXECUTOR_V3_ADDRESS_<chainId>", "<PREFIX>_PRIVATE_KEY_FILE"):
        assert needle in fleet, needle

    for rel in ("docs/MONDAY_ZERO_CAPITAL_LAUNCH.md", "docs/LEAN_PRO_GOLIVE_RUNBOOK.md", "docs/ZERO_CAPITAL_FLEET_RUNBOOK.md"):
        text = _read(rel)
        for needle in (DROP_IN, LEASE, "SIGNER_COLLISION", "<PREFIX>_PRIVATE_KEY_FILE"):
            assert needle in text, f"{rel}: {needle}"
