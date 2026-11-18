"""What the nightly evidence copy takes from state/ and what it must leave (scripts/evidence_backup.py)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("evidence_backup", Path("scripts/evidence_backup.py"))
eb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eb)


@pytest.mark.parametrize("rel", ["app/token", "app/viewers.json", "app/remote.json", "app/alerts.json", "app/Token", "APP/ALERTS.JSON"])
def test_the_control_centers_credentials_are_never_copied(rel):
    """Security review, 2026-11-18: the copy of 2026-11-17 committed the owner token (it authorises halt, flatten and arm), the team's
    view-only links and the remote-access host to the evidence branch. Nothing excluded them."""
    assert not eb.wanted(Path(rel))


@pytest.mark.parametrize("rel", ["app/desk.json", "app/audit.jsonl", "app/equity_log.jsonl", "fund/token_unlocks.json", "fund/hl_shadow/unlock_hl_daily.parquet",
                                 "app/jobs/20261117T110728-tests_all.log", "mainnet/dry_run.json", "mainnet/readiness.json", "fund/dynamic/day.json"])
def test_the_exclusion_is_those_exact_files_and_evidence_with_a_similar_name_is_still_copied(rel):
    assert eb.wanted(Path(rel))


@pytest.mark.parametrize("rel", ["testnet/run.ps1", "mainnet/run.ps1", "hl_core_exec/stack_combo/testnet/testnet_status.json", "locks/mainnet.lock",
                                 "app/.env", "x/secret_notes.txt", "mainnet/agent.key"])
def test_what_was_already_left_out_still_is(rel):
    assert not eb.wanted(Path(rel))


def test_a_plan_over_a_state_folder_leaves_the_credentials_and_takes_the_rest(tmp_path):
    for rel in ("app/token", "app/viewers.json", "app/remote.json", "app/alerts.json", "app/desk.json", "fund/summary.json"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")
    keep, big = eb.plan(tmp_path)
    assert sorted(r.as_posix() for r, _ in keep) == ["app/desk.json", "fund/summary.json"] and big == []
