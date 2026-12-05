"""Wave 61 B10 (Lane B): uniform cumulative `soakMetrics` block (G1) in every non-sealed Stage 1 sleeve status and the
meme_jito_bot main-loop heartbeat (G2). See docs/pending/W61_STAGE1_SOAK_LANE_B_GAPS.md.

Offline: the three bots run in their own `--sample` modes (zero network I/O) inside a temp dir; nothing is armed, no key
exists. The Lane A soak reader (`apex.stage1_dry_run_soak.extract_metrics`) is used read-only to prove it picks the block
up as cumulative totals.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from apex import stage1_dry_run_soak as SOAK
from scripts import check_lane_guard as LG

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")
HELPER = ROOT / "keepers_evm" / "soak_metrics.mjs"

RUNNERS = {
    "sui_mev_bot": "sui_mev_bot/sui_keeper.mjs",
    "keepers_evm": "keepers_evm/keeper_runner.mjs",
    "evm_hidden_edges_bot": "evm_hidden_edges_bot/hidden_edges_runner.mjs",
    "univ4_fluid_bot": "univ4_fluid_bot/univ4_fluid_runner.mjs",
    "oracle_rebase_bot": "oracle_rebase_bot/oracle_rebase_runner.mjs",
    "stablecoin_depeg_bot": "stablecoin_depeg_bot/depeg_runner.mjs",
    "sol_jito_bot": "sol_jito_bot/sol_jito_runner.mjs",
    "meme_jito_bot": "meme_jito_bot/meme_jito_runner.mjs",
}
# bot id -> (state-dir env, status file written by `--sample --once`)
OFFLINE_SAMPLES = {
    "stablecoin_depeg_bot": ("STABLE_DEPEG_STATE_DIR", "keeper_status.sample.json"),
    "univ4_fluid_bot": ("UNIV4_FLUID_STATE_DIR", "keeper_status.json"),
    "sol_jito_bot": ("SOL_JITO_STATE_DIR", "keeper_status.json"),
}
COUNTERS = ("cyclesTotal", "cyclesWithOpportunityTotal", "opportunitiesSeenTotal", "rpcCallsTotal", "rpcErrorsTotal",
            "errorsTotal", "metricsFaultsTotal", "sinceMs", "asOfMs", "uptimeMs")


def _clean_env(extra: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if not re.search(r"ARMED|RPC|URL|KEY|TOKEN|SECRET|MNEMONIC|STATE_DIR", k, re.I)}
    env.update(extra)
    return env


def _assert_block(block: dict) -> None:
    assert block["schema"] == SOAK.SOAK_METRICS_SCHEMA == "apex.soak_metrics.v1"
    for k in COUNTERS:
        assert isinstance(block[k], int) and not isinstance(block[k], bool) and block[k] >= 0, k
    assert isinstance(block["simulatedNetProfitUsdMicroTotal"], str)
    assert re.fullmatch(r"-?\d+", block["simulatedNetProfitUsdMicroTotal"])
    assert re.fullmatch(r"-?\d+\.\d{6}", block["simulatedNetProfitUsdTotal"])
    for unit, total in block["simulatedNetProfitBaseUnitsTotal"].items():
        assert re.fullmatch(r"[A-Za-z0-9_]+", unit) and re.fullmatch(r"-?\d+", total)
    assert set(block["scanLatencyMs"]) == {"p50", "p95", "max", "samples", "window"}
    assert set(block["rpc"]) == {"healthy", "consecutiveErrors", "lastOkMs", "lastErrorMs"}
    assert all(isinstance(v, int) for v in block["errorsByClass"].values())


def test_every_non_sealed_lane_b_sleeve_imports_the_one_shared_helper() -> None:
    for bot, rel in RUNNERS.items():
        src = (ROOT / rel).read_text(encoding="utf-8")
        spec = "./soak_metrics.mjs" if bot == "keepers_evm" else "../keepers_evm/soak_metrics.mjs"
        assert f'from "{spec}"' in src or f"from '{spec}'" in src, rel
        assert "soakMetrics" in src, rel
        assert LG.is_lane_b(rel)
        assert bot in SOAK.SLEEVE_BY_ID and SOAK.SLEEVE_BY_ID[bot].lane == "B"
    assert LG.is_lane_b("keepers_evm/soak_metrics.mjs")


def test_helper_is_zero_dependency_and_never_signs_or_sends() -> None:
    src = HELPER.read_text(encoding="utf-8")
    specs = re.findall(r"""^\s*import\b[^;]*?from\s+["']([^"']+)["']""", src, re.M)
    assert specs and all(s.startswith("node:") for s in specs), specs
    for banned in ("child_process", "node:net", "node:http", "fetch(", "signTransaction", "sendRawTransaction",
                   "privateKey", "_LIVE_ARMED", "process.env", "require("):
        assert banned not in src, banned
    assert b"\r\n" not in HELPER.read_bytes()


@needs_node
@pytest.mark.parametrize("bot", sorted(OFFLINE_SAMPLES))
def test_offline_sample_status_carries_the_block_and_the_soak_reads_it(bot: str, tmp_path: Path) -> None:
    env_key, status_name = OFFLINE_SAMPLES[bot]
    proc = subprocess.run([NODE, str(ROOT / RUNNERS[bot]), "--sample", "--once"], cwd=ROOT,
                          env=_clean_env({env_key: str(tmp_path)}), capture_output=True, text=True, timeout=120,
                          check=False)
    assert proc.returncode == 0, (proc.stdout + proc.stderr)[-2000:]
    status = json.loads((tmp_path / status_name).read_text(encoding="utf-8"))
    block = status["soakMetrics"]
    _assert_block(block)
    assert block["cyclesTotal"] == 1
    assert block["rpcCallsTotal"] == 0, "offline sample makes no RPC call"
    assert block["scanLatencyMs"]["samples"] == 1
    m = SOAK.extract_metrics(SOAK.SLEEVE_BY_ID[bot], status)
    assert m["source"] == "soakMetrics"
    assert m["cumulative"]["cyclesTotal"] == 1
    assert m["cumulative"]["simulatedNetProfitUsdMicroTotal"] == int(block["simulatedNetProfitUsdMicroTotal"])
    assert m["latency_ms"] is not None
    assert m["live_flag"] is False


@needs_node
def test_node_suites_for_helper_and_meme_heartbeat() -> None:
    files = [ROOT / "keepers_evm/test/unit/soak_metrics.test.mjs", ROOT / "meme_jito_bot/test/unit/soak_heartbeat.test.mjs"]
    proc = subprocess.run([NODE, "--test", "--test-reporter=tap", *map(str, files)], cwd=ROOT, env=_clean_env({}), capture_output=True,
                          text=True, timeout=300, check=False)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-4000:]
    assert re.search(r"^# fail 0$", out, re.M), out[-2000:]


def test_meme_heartbeat_is_stamped_from_the_loop_and_arming_is_untouched() -> None:
    src = (ROOT / RUNNERS["meme_jito_bot"]).read_text(encoding="utf-8")
    assert "heartbeat.beat(nowMs)" in src
    assert "readLiveArmFlag(env, MEME_ARMED_KEY)" in src and "assertDisarmed(env)" in src
    # the soak catalog still treats meme as on-change until a Lane A follow-up switches it to the heartbeat
    assert SOAK.SLEEVE_BY_ID["meme_jito_bot"].status_file == "keeper_status.json"
