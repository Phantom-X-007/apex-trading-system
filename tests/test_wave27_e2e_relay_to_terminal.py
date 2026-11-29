"""Wave 27 PR 11: the real relay benchmark producer feeds the intel aggregator and the viewer-safe terminal payload.

``node deploy/benchmark_solana_relay.mjs --emit-intel-snapshot`` is run for real (no fixture, no mock). Its file is read
back through the aggregator's own strict saved-snapshot loader (JSON floats and duplicate keys are refused there),
aggregated alongside the deterministic offline snapshots, and pushed through ``apex.app.data`` exactly as the Control
Center ``SOLMEV`` card receives it.

The gate verdict is the repository's own ``evaluateThirtyMinBenchmarkGate`` over what the run measured, so a healthy
1 second offline run authorises a read-only shadow run (GO) and a run that failed its own RSS ceiling is NO_GO.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from hashlib import sha256
from pathlib import Path

import pytest

from apex.app import data as D
from apex.intel_aggregator import aggregate_institutional_intel, canonical_json, verify_intel_summary
from scripts import refresh_all_intel as refresh

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "deploy" / "benchmark_solana_relay.mjs"
FEED = "solana_speed_stack"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is required to run the real relay benchmark producer")

SNAPSHOT_KEYS = {
    "schema", "paper_shadow_only", "live_order_capable", "now_ms", "relay", "thirty_min_benchmark_gate",
    "golden_replay_mismatches", "kamino_real_flash_fee_bps", "unsigned_sim_pass_rate_pct", "drift_blocked_count",
    "drift_executed_count", "rust_hot_path_status", "content_sha256",
}
RELAY_KEYS = {
    "p50_ms", "p95_ms", "p99_ms", "peak_rss_mb", "queue_depth_slope", "exact_quote_cache_hit_rate_pct",
}
SECRET_SHAPES = re.compile(
    r"(?i)[a-z][a-z0-9+.-]*://|\bwss?:|\bhttps?:|api[-_]?key|bearer|x-token|0x[0-9a-f]{40}|[1-9A-HJ-NP-Za-km-z]{32,}"
)


def _env() -> dict[str, str]:
    """Inherited environment minus every arming flag, so the disarmed guard sees a clean shell."""
    return {key: value for key, value in os.environ.items() if not key.endswith("_LIVE_ARMED")}


def _run_bench(out: Path, *extra: str) -> subprocess.CompletedProcess:
    cmd = [
        NODE, str(BENCH), "--duration-sec", "1", "--mode", "offline-bench",
        "--emit-intel-snapshot", str(out), *extra,
    ]
    return subprocess.run(cmd, cwd=out.parent, env=_env(), capture_output=True, text=True, timeout=120)


def _no_floats(literal: str):
    raise AssertionError(f"JSON float in producer output: {literal}")


def _state_dir(tmp_path: Path, snapshot_path: Path) -> tuple[Path, dict, dict]:
    """A saved state directory: the producer's exact file plus every other feed's deterministic offline snapshot."""
    produced = refresh.load_snapshots(snapshot_path.parent)[FEED]
    assert produced is not None, "the aggregator's strict loader refused the producer's file"
    now_ms = produced["now_ms"]
    others = refresh.offline_snapshots(now_ms)
    others.pop(FEED)
    state = tmp_path / "state"
    state.mkdir()
    refresh.write_snapshots_atomic(state, others)
    shutil.copyfile(snapshot_path, state / "solana_speed_stack.json")
    return state, produced, others


def _aggregate_saved(state: Path, now_ms: int) -> dict:
    assert refresh.main(["--state-dir", str(state), "--now-ms", str(now_ms)]) == 0
    summary = json.loads((state / "intel_summary.json").read_text(encoding="utf-8"))
    assert verify_intel_summary(summary)
    assert summary["input_mode"] == "saved"
    return summary


def test_cli_emits_a_float_free_canonical_zero_secret_snapshot(tmp_path):
    out = tmp_path / "solana_speed_stack.json"
    proc = _run_bench(out)
    assert proc.returncode == 0, proc.stderr
    assert "gate=GO" in proc.stderr
    # Atomic write: only the finished file exists, never a temp sibling.
    assert sorted(path.name for path in tmp_path.iterdir()) == ["solana_speed_stack.json"]

    raw = out.read_text(encoding="utf-8")
    doc = json.loads(raw, parse_float=_no_floats)
    assert set(doc) == SNAPSHOT_KEYS and set(doc["relay"]) == RELAY_KEYS
    assert doc["schema"] == "apex.solana_speed_stack.v1"
    assert doc["paper_shadow_only"] is True and doc["live_order_capable"] is False
    assert isinstance(doc["now_ms"], int) and not isinstance(doc["now_ms"], bool)
    # Every measurement is an exact decimal string, every count an integer.
    for value in doc["relay"].values():
        assert isinstance(value, str) and re.fullmatch(r"-?\d+(\.\d+)?", value), value
    assert doc["golden_replay_mismatches"] == 0 and doc["drift_executed_count"] == 0
    assert doc["drift_blocked_count"] > 0
    assert doc["kamino_real_flash_fee_bps"] == "1"  # never 0 bp: that is reserved for MarginFi V2
    assert doc["thirty_min_benchmark_gate"] == {"verdict": "GO", "blockers": []}
    assert set(doc["rust_hot_path_status"].values()) == {"DISABLED"}  # this producer never loads the Rust kernels

    # Cross-language canonical form: Node's bytes are exactly Python's, and the stamped hash verifies.
    assert raw == canonical_json(doc) + "\n"
    body = {key: value for key, value in doc.items() if key != "content_sha256"}
    assert doc["content_sha256"] == sha256(canonical_json(body).encode("utf-8")).hexdigest()

    # Zero URLs, wallets, keys or other long opaque tokens, apart from the stamped digest itself.
    assert not SECRET_SHAPES.search(raw.replace(doc["content_sha256"], ""))
    assert len(re.findall(r"[0-9a-f]{64}", raw)) == 1


def test_producer_file_flows_through_aggregator_and_viewer_safe_terminal_payload(tmp_path):
    out = tmp_path / "solana_speed_stack.json"
    assert _run_bench(out).returncode == 0
    state, produced, _ = _state_dir(tmp_path, out)

    summary = _aggregate_saved(state, produced["now_ms"])
    row = summary["upstreams"][FEED]
    assert row["status"] == "OK" and row["integrity"] == "VERIFIED" and row["age_ms"] == 0
    assert len(summary["upstreams"]) == 38
    assert "SOLANA_SPEED_STACK_INVARIANT_BREACH" not in summary["compound_alerts"]

    board = summary["solana_speed_stack"]
    assert board["schema"] == "apex.solana_speed_stack_board.v1"
    assert board["paper_shadow_only"] is True and board["live_order_capable"] is False
    assert board["status"] == "OK" and board["feed_backed"] is True
    assert board["thirty_min_benchmark_gate"] == "GO" and board["benchmark_blockers"] == []
    assert board["invariants_breached"] is False and board["invariant_flags"] == []
    assert board["golden_replay_mismatches"] == 0 and board["drift_executed_count"] == 0
    assert board["drift_blocked_count"] == produced["drift_blocked_count"]
    assert board["kamino_real_flash_fee_bps"] == "1" and board["marginfi_v2_flash_fee_bps"] == "0"
    assert board["kamino_fee_premium_bps"] == "1"
    assert board["rust_engines_active"] == 0
    # The card shows exactly what the producer measured, as exact decimal text.
    assert board["relay_p50_ms"] == produced["relay"]["p50_ms"]
    assert board["relay_p95_ms"] == produced["relay"]["p95_ms"]
    assert board["relay_p99_ms"] == produced["relay"]["p99_ms"]
    assert board["peak_rss_mb"] == produced["relay"]["peak_rss_mb"] and board["rss_guard_breached"] is False
    assert board["queue_depth_slope"] == produced["relay"]["queue_depth_slope"]
    assert board["exact_quote_cache_hit_rate_pct"] == produced["relay"]["exact_quote_cache_hit_rate_pct"]
    assert board["unsigned_sim_pass_rate_pct"] == produced["unsigned_sim_pass_rate_pct"]

    # Viewer path: the same sanitizer and payload builder the HTTP layer uses.
    loaded = D.intel_summary_snapshot(state / "intel_summary.json")
    sol = loaded["solana_speed_stack"]
    assert sol["feed_backed"] is True and sol["status"] == "OK"
    assert sol["thirty_min_benchmark_gate"] == "GO" and sol["benchmark_blockers"] == []
    # The viewer sanitizer rounds for display: latencies to 2 decimals, RSS to 1.
    assert sol["relay_p99_ms"] == round(float(produced["relay"]["p99_ms"]), 2)
    assert sol["peak_rss_mb"] == round(float(produced["relay"]["peak_rss_mb"]), 1)
    assert sol["kamino_real_flash_fee_bps"] == 1.0 and sol["marginfi_v2_flash_fee_bps"] == 0.0
    assert sol["invariants_breached"] is False and sol["rust_engines_active"] == 0

    payload = D.institutional_intel_snapshots(state, include_owner_billing=False)
    wire = json.dumps(payload)
    assert payload["intel_summary"]["solana_speed_stack"]["thirty_min_benchmark_gate"] == "GO"
    assert produced["content_sha256"] not in wire
    assert "content_sha256" not in json.dumps(payload["intel_summary"]["solana_speed_stack"])
    assert not re.search(r"(?i)[a-z][a-z0-9+.-]*://|api[-_]?key|bearer|x-token|0x[0-9a-f]{40}", wire)


def test_a_run_that_fails_its_own_ceiling_is_no_go_and_warns_but_never_reports_go(tmp_path):
    out = tmp_path / "solana_speed_stack.json"
    # A 32 MB ceiling is below Node's own baseline RSS, so the benchmark stops with RSS_LIMIT_EXCEEDED.
    proc = _run_bench(out, "--rss-limit-mb", "32")
    assert proc.returncode == 1, proc.stderr
    assert "gate=NO_GO" in proc.stderr

    doc = refresh.load_snapshots(tmp_path)[FEED]
    assert doc is not None
    gate = doc["thirty_min_benchmark_gate"]
    assert gate["verdict"] == "NO_GO" and "bench_not_pass" in gate["blockers"]
    assert 0 < len(gate["blockers"]) <= 16

    state, produced, _ = _state_dir(tmp_path, out)
    summary = _aggregate_saved(state, produced["now_ms"])
    assert summary["upstreams"][FEED]["status"] == "WARN"
    assert summary["solana_speed_stack"]["thirty_min_benchmark_gate"] == "NO_GO"
    assert summary["solana_speed_stack"]["benchmark_blockers"] == gate["blockers"]
    assert summary["metrics"]["solana_bench_gate"] == "NO_GO"
    # A NO_GO is a warning, not a breach: the two zero-invariants still hold.
    assert summary["solana_speed_stack"]["invariants_breached"] is False
    assert "SOLANA_SPEED_STACK_INVARIANT_BREACH" not in summary["compound_alerts"]


def test_tampered_producer_file_is_rejected_by_the_aggregator(tmp_path):
    out = tmp_path / "solana_speed_stack.json"
    assert _run_bench(out).returncode == 0
    produced = refresh.load_snapshots(tmp_path)[FEED]
    assert produced is not None
    others = refresh.offline_snapshots(produced["now_ms"])

    forged = json.loads(json.dumps(produced))
    forged["relay"]["p99_ms"] = "0.0001"  # looks faster, hash no longer matches
    others[FEED] = forged
    summary = aggregate_institutional_intel(others, now_ms=produced["now_ms"])
    assert summary["upstreams"][FEED]["status"] == "INVALID"
    assert summary["upstreams"][FEED]["reason"] == "integrity"
    assert summary["solana_speed_stack"]["feed_backed"] is False
    assert summary["solana_speed_stack"]["thirty_min_benchmark_gate"] is None


def test_armed_or_conflicting_invocations_write_no_snapshot(tmp_path):
    out = tmp_path / "solana_speed_stack.json"
    armed = subprocess.run(
        [NODE, str(BENCH), "--duration-sec", "1", "--emit-intel-snapshot", str(out)],
        cwd=tmp_path, env={**_env(), "SOL_JITO_LIVE_ARMED": "1"}, capture_output=True, text=True, timeout=60,
    )
    assert armed.returncode == 2
    clash = subprocess.run(
        [NODE, str(BENCH), "--output", str(out), "--emit-intel-snapshot", str(out)],
        cwd=tmp_path, env=_env(), capture_output=True, text=True, timeout=60,
    )
    assert clash.returncode == 2
    assert not out.exists()
