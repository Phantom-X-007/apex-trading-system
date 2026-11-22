"""Offline deterministic test suite for APEX's Multi-Venue Chaos & Paper-Marathon Certification Harness.

Verifies:
1. `run_paper_marathon()` passes 6/6 drills strictly offline with network sockets blocked.
2. Identical `seed` yields bit-for-bit identical deterministic outcomes & evidence, and strict RFC-8259 JSON (`allow_nan=False`).
3. Zero disk pollution: never creates or modifies live `state/` or repository files.
4. `render_marathon_markdown()` formats pass and fail scorecards clearly.
5. CLI (`python -m apex.ops_paper_marathon --json` and `main(...)`) returns exit 0 on pass and exit 1 on fail.
6. Synthetic fault injection into idempotency, health gating, withdrawal walls, and static security scanning
   triggers honest `passed=False` and `certified_offline=False`.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import socket
import subprocess
import sys
from typing import Any, Dict

import pytest

from apex import ops_paper_marathon as pm
from apex.desk import ccxt_universe as cu
from apex.desk import venue_spine as vs

REPO_ROOT = Path(__file__).resolve().parents[1]


def _block_all_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    def _deny(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Network socket call attempted during strictly offline paper marathon!")

    monkeypatch.setattr(socket, "socket", _deny)
    monkeypatch.setattr(socket, "create_connection", _deny)
    monkeypatch.setattr(socket, "getaddrinfo", _deny)


def _strip_timings(report: Dict[str, Any]) -> Dict[str, Any]:
    cleaned = copy.deepcopy(report)
    cleaned.pop("total_duration_ms", None)
    for d in cleaned.get("drills", []):
        d.pop("duration_ms", None)
    return cleaned


def _drill_by_id(report: Dict[str, Any], drill_id: str) -> Dict[str, Any]:
    for d in report["drills"]:
        if d["drill_id"] == drill_id:
            return d
    raise KeyError(f"drill {drill_id!r} not found in report")


# ------------------------------------------------------------------------------------------------ 1. full offline 6/6 pass
def test_run_paper_marathon_passes_six_of_six_with_sockets_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    _block_all_sockets(monkeypatch)

    report = pm.run_paper_marathon(root=REPO_ROOT, seed=42)

    assert report["certified_offline"] is True
    assert report["passed_count"] == 6
    assert report["total_count"] == 6
    assert report["seed"] == 42
    assert report["total_assertions_checked"] >= 60
    assert report["total_duration_ms"] >= 0.0
    assert "CERTIFIED OFFLINE" in report["summary_plain_english"]
    assert [d["drill_id"] for d in report["drills"]] == list(pm.DRILL_IDS)

    for d in report["drills"]:
        assert d["passed"] is True, f"{d['drill_id']} failed: {d['failure_reason']}"
        assert d["failure_reason"] is None
        assert d["assertions_checked"] > 0
        assert d["duration_ms"] >= 0.0
        assert isinstance(d["evidence"], dict) and len(d["evidence"]) > 0

    # Verify key domain evidence across all 6 drills
    d1 = _drill_by_id(report, "DRILL_1_NORMAL_MULTI_VENUE_CYCLE")["evidence"]
    assert set(d1["venues_executed"]) == {"hyperliquid", "intafaced", "binance", "okx", "bybit", "deribit"}
    assert d1["six_venue_total_equity_usd"] > d1["ccxt_wallet_total_equity_usd"]

    d2 = _drill_by_id(report, "DRILL_2_TIMEOUT_AFTER_ACCEPT_IDEMPOTENCY")["evidence"]
    assert d2["double_fills_detected"] == 0
    assert d2["binance_ccxt_fills"] == 1
    assert d2["okx_cex_fills"] == 1
    assert d2["intafaced_fills"] == 1

    d3 = _drill_by_id(report, "DRILL_3_HTTP_429_RATE_LIMIT_ISOLATION")["evidence"]
    assert d3["venue_a_reduction_succeeded"] is True
    assert d3["venue_a_cancel_succeeded"] is True
    assert d3["venue_b_opening_succeeded"] is True
    assert d3["cex_reserve_reduction_succeeded"] is True

    d4 = _drill_by_id(report, "DRILL_4_STALE_AND_CROSSED_BOOK_VETO")["evidence"]
    assert d4["binance_stale_reduction_filled"] is True
    assert d4["hyperliquid_crossed_reduction_filled"] is True
    assert d4["intafaced_stale_reduction_filled"] is True
    assert set(d4["quote_scanner_excluded"]) == {"binance", "hyperliquid"}

    d5 = _drill_by_id(report, "DRILL_5_FLASH_CRASH_MARGIN_AND_HALT")["evidence"]
    assert d5["shock_frac"] == -0.25
    assert d5["post_shock_binance_margin_use"] > 0.80
    assert d5["all_venues_halted_and_openings_blocked"] is True
    assert d5["all_venues_flattened"] is True

    d6 = _drill_by_id(report, "DRILL_6_ZERO_WITHDRAWAL_AND_SECURITY_GATE")["evidence"]
    assert d6["ccxt_withdraw_blocked"] is True
    assert d6["ccxt_transfer_blocked"] is True
    assert d6["ccxt_paper_only_enforced"] is True
    assert d6["cex_paper_only_enforced"] is True
    assert d6["intafaced_paper_only_enforced"] is True
    assert d6["security_audit_ok"] is True
    assert d6["security_audit_critical_count"] == 0


# ------------------------------------------------------------------------------------------------ 2. determinism & strict RFC-8259 JSON
def test_run_paper_marathon_deterministic_same_seed_and_strict_json(monkeypatch: pytest.MonkeyPatch) -> None:
    _block_all_sockets(monkeypatch)

    r1 = pm.run_paper_marathon(root=REPO_ROOT, seed=42)
    r2 = pm.run_paper_marathon(root=REPO_ROOT, seed=42)

    # Strict RFC-8259 JSON serialization (forbids NaN / Infinity)
    j1 = json.dumps(_strip_timings(r1), sort_keys=True, allow_nan=False)
    j2 = json.dumps(_strip_timings(r2), sort_keys=True, allow_nan=False)
    assert j1 == j2

    # Full reports (with timings) also serialize under allow_nan=False
    parsed = json.loads(json.dumps(r1, allow_nan=False))
    assert parsed["certified_offline"] is True
    assert parsed["passed_count"] == 6

    # Different deterministic seed also passes 6/6 cleanly with shifted deterministic BTC mid
    r_alt = pm.run_paper_marathon(root=REPO_ROOT, seed=1337)
    assert r_alt["certified_offline"] is True
    assert r_alt["passed_count"] == 6
    assert (
        _drill_by_id(r_alt, "DRILL_1_NORMAL_MULTI_VENUE_CYCLE")["evidence"]["btc_mid"]
        != _drill_by_id(r1, "DRILL_1_NORMAL_MULTI_VENUE_CYCLE")["evidence"]["btc_mid"]
    )


# ------------------------------------------------------------------------------------------------ 3. zero disk pollution
def test_run_paper_marathon_never_touches_live_state_or_repo_files(monkeypatch: pytest.MonkeyPatch) -> None:
    _block_all_sockets(monkeypatch)
    state_dir = REPO_ROOT / "state"

    def _snapshot_tree(base: Path) -> Dict[str, tuple[int, int]]:
        if not base.exists():
            return {}
        return {
            p.relative_to(base).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns)
            for p in sorted(base.rglob("*"))
            if p.is_file()
        }

    state_existed_before = state_dir.exists()
    state_before = _snapshot_tree(state_dir)

    report = pm.run_paper_marathon(root=REPO_ROOT, seed=42)
    assert report["certified_offline"] is True

    assert state_dir.exists() == state_existed_before
    assert _snapshot_tree(state_dir) == state_before


# ------------------------------------------------------------------------------------------------ 4. markdown renderer & DrillResult
def test_render_marathon_markdown_and_drill_result_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    _block_all_sockets(monkeypatch)

    sample = pm.DrillResult(
        drill_id="DRILL_SAMPLE",
        name="Sample Drill",
        passed=True,
        duration_ms=1.25,
        assertions_checked=3,
        evidence={"metric": 1},
        failure_reason=None,
    )
    as_d = sample.to_dict()
    assert set(as_d.keys()) == {
        "drill_id",
        "name",
        "passed",
        "duration_ms",
        "assertions_checked",
        "evidence",
        "failure_reason",
    }

    report = pm.run_paper_marathon(root=REPO_ROOT, seed=42)
    md = pm.render_marathon_markdown(report)
    assert "PASS (CERTIFIED OFFLINE)" in md
    assert report["summary_plain_english"] in md
    for did in pm.DRILL_IDS:
        assert did in md


# ------------------------------------------------------------------------------------------------ 5. CLI tests
def test_cli_main_json_and_module_execution(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _block_all_sockets(monkeypatch)

    rc = pm.main(["--root", str(REPO_ROOT), "--seed", "42", "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["certified_offline"] is True
    assert payload["passed_count"] == 6
    assert payload["total_count"] == 6

    rc_md = pm.main(["--root", str(REPO_ROOT), "--seed", "42"])
    assert rc_md == 0
    md_out = capsys.readouterr().out
    assert "DRILL_1_NORMAL_MULTI_VENUE_CYCLE" in md_out
    assert "DRILL_6_ZERO_WITHDRAWAL_AND_SECURITY_GATE" in md_out

    # Subprocess invocation via `python -m apex.ops_paper_marathon --json`
    proc = subprocess.run(
        [sys.executable, "-m", "apex.ops_paper_marathon", "--root", str(REPO_ROOT), "--seed", "42", "--json"],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(REPO_ROOT),
    )
    assert proc.returncode == 0, f"CLI failed: stderr={proc.stderr}"
    sub_payload = json.loads(proc.stdout)
    assert sub_payload["certified_offline"] is True
    assert sub_payload["passed_count"] == 6


# ------------------------------------------------------------------------------------------------ 6. synthetic fault injection (honest passed=False)
def test_fault_injection_idempotency_regression_fails_drill_2(monkeypatch: pytest.MonkeyPatch) -> None:
    _block_all_sockets(monkeypatch)

    # Sabotage UniversalCcxtAdapter's journal gate so blind resends are wrongly allowed
    monkeypatch.setattr(cu.UniversalCcxtAdapter, "_journal_can_submit", lambda self, cid: (True, "sabotaged"))
    orig_submit_order = cu.UniversalCcxtAdapter.submit_order

    def _sabotaged_submit_order(self: cu.UniversalCcxtAdapter, *args: Any, **kwargs: Any) -> Any:
        self._submitted_in_process.clear()
        self._boot_pending_cloids.clear()
        return orig_submit_order(self, *args, **kwargs)

    monkeypatch.setattr(cu.UniversalCcxtAdapter, "submit_order", _sabotaged_submit_order)

    report = pm.run_paper_marathon(root=REPO_ROOT, seed=42)
    assert report["certified_offline"] is False
    assert report["passed_count"] < report["total_count"]

    d2 = _drill_by_id(report, "DRILL_2_TIMEOUT_AFTER_ACCEPT_IDEMPOTENCY")
    assert d2["passed"] is False
    assert d2["failure_reason"] is not None and "blind resend" in d2["failure_reason"]
    assert "NOT CERTIFIED OFFLINE" in report["summary_plain_english"]


def test_fault_injection_health_gate_regression_fails_chaos_drills(monkeypatch: pytest.MonkeyPatch) -> None:
    _block_all_sockets(monkeypatch)

    # Sabotage VenueHealth gate so openings are wrongly permitted while DEGRADED/HALTED
    monkeypatch.setattr(vs, "may_send_in_health", lambda health, reduce_only: (True, "sabotaged_ok"))

    report = pm.run_paper_marathon(root=REPO_ROOT, seed=42)
    assert report["certified_offline"] is False
    for did in (
        "DRILL_3_HTTP_429_RATE_LIMIT_ISOLATION",
        "DRILL_4_STALE_AND_CROSSED_BOOK_VETO",
        "DRILL_5_FLASH_CRASH_MARGIN_AND_HALT",
    ):
        d = _drill_by_id(report, did)
        assert d["passed"] is False, f"{did} should have honestly failed when health gate was sabotaged"
        assert d["failure_reason"]


def test_fault_injection_withdrawal_guard_regression_fails_drill_6(monkeypatch: pytest.MonkeyPatch) -> None:
    _block_all_sockets(monkeypatch)

    monkeypatch.setattr(cu.UniversalCcxtAdapter, "withdraw", lambda self, *a, **kw: {"status": "sent"})

    report = pm.run_paper_marathon(root=REPO_ROOT, seed=42)
    assert report["certified_offline"] is False
    assert report["passed_count"] == 5

    d6 = _drill_by_id(report, "DRILL_6_ZERO_WITHDRAWAL_AND_SECURITY_GATE")
    assert d6["passed"] is False
    assert d6["failure_reason"] is not None and "WithdrawalForbiddenError" in d6["failure_reason"]


def test_fault_injection_security_audit_critical_violation_fails_drill_6_and_cli_exits_1(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _block_all_sockets(monkeypatch)

    # Create a synthetic repo root with a CRITICAL hardcoded secret violation
    bad_file = tmp_path / "apex" / "synthetic_leak.py"
    bad_file.parent.mkdir(parents=True, exist_ok=True)
    synthetic_aws_key = "AKIA" + "0123456789ABCDEF"
    bad_file.write_text(f'LEAK = "{synthetic_aws_key}"\n', encoding="utf-8")

    rc = pm.main(["--root", str(tmp_path), "--seed", "42", "--json"])
    assert rc == 1
    report = json.loads(capsys.readouterr().out)

    assert report["certified_offline"] is False
    assert report["passed_count"] == 5
    assert report["total_count"] == 6

    d6 = _drill_by_id(report, "DRILL_6_ZERO_WITHDRAWAL_AND_SECURITY_GATE")
    assert d6["passed"] is False
    assert d6["evidence"]["security_audit_critical_count"] >= 1
    assert d6["failure_reason"] is not None and "CRITICAL" in d6["failure_reason"]

    md = pm.render_marathon_markdown(report)
    assert "FAIL (NOT CERTIFIED)" in md
    assert "CRITICAL" in md
