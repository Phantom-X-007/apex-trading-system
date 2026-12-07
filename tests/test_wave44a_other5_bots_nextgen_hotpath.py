"""Wave 44-A — Complete 10/10 Fleet Parity: Next-Gen Hot-Path Upgrades & Runner Wiring
for the Remaining 5 Standalone Zero-Cap Lane A Bots + `deploy/soak_all_bots.mjs` Integration
(Pure Lane A).

Covers:
  1. `evm_hidden_edges_bot/revm_multibuilder_gate.mjs` + `hidden_edges_runner.mjs`
  2. `univ4_fluid_bot/hook_safety_and_oev_gate.mjs` + `univ4_fluid_runner.mjs`
  3. `oracle_rebase_bot/pendle_pyth_latency_gate.mjs` + `oracle_rebase_runner.mjs`
  4. `pga_gas_optimizer/flashblocks_timeboost_calibrator.mjs` + `pga_runner.mjs`
  5. `stablecoin_depeg_bot/redemption_par_arb_gate.mjs` + `depeg_runner.mjs`
  6. `deploy/soak_all_bots.mjs` (11/11 next-gen modules + 11/11 runner wirings + 468/468 unit tests)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")

NEW_HOTPATH_MODULES = (
    "evm_hidden_edges_bot/revm_multibuilder_gate.mjs",
    "univ4_fluid_bot/hook_safety_and_oev_gate.mjs",
    "oracle_rebase_bot/pendle_pyth_latency_gate.mjs",
    "pga_gas_optimizer/flashblocks_timeboost_calibrator.mjs",
    "stablecoin_depeg_bot/redemption_par_arb_gate.mjs",
)

WIRED_RUNNERS = (
    "evm_hidden_edges_bot/hidden_edges_runner.mjs",
    "univ4_fluid_bot/univ4_fluid_runner.mjs",
    "oracle_rebase_bot/oracle_rebase_runner.mjs",
    "pga_gas_optimizer/pga_runner.mjs",
    "stablecoin_depeg_bot/depeg_runner.mjs",
)

ALL_11_WAVE44A_MJS = (*NEW_HOTPATH_MODULES, *WIRED_RUNNERS, "deploy/soak_all_bots.mjs")

RUNNER_HOTPATH_PAIRS = (
    (
        "evm_hidden_edges_bot/hidden_edges_runner.mjs",
        "revm_multibuilder_gate.mjs",
        "evaluateHiddenEdgeWithRevmGate",
    ),
    (
        "univ4_fluid_bot/univ4_fluid_runner.mjs",
        "hook_safety_and_oev_gate.mjs",
        "evaluateUniv4FluidWithHookOevGate",
    ),
    (
        "oracle_rebase_bot/oracle_rebase_runner.mjs",
        "pendle_pyth_latency_gate.mjs",
        "evaluateOracleRebaseWithLatencyGate",
    ),
    (
        "pga_gas_optimizer/pga_runner.mjs",
        "flashblocks_timeboost_calibrator.mjs",
        "calibrateMultiChainNextgenGas",
    ),
    (
        "stablecoin_depeg_bot/depeg_runner.mjs",
        "redemption_par_arb_gate.mjs",
        "evaluateDepegWithRedemptionGate",
    ),
)

_STATIC_IMPORT_RE = re.compile(r'^\s*import\s[^;]*?from\s+["\']([^"\']+)["\']', re.MULTILINE)


def _clean_node_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not re.search(r"(?:RPC|URL|KEY|TOKEN|SECRET|PASSWORD|PASSPHRASE|MNEMONIC|ARMED)", k, re.IGNORECASE)
        and k != "NODE_TEST_CONTEXT"
    }
    if extra:
        env.update(extra)
    return env


def _run_node(
    args: list[str],
    *,
    env_extra: dict[str, str] | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    assert NODE is not None, "node executable is required on PATH"
    return subprocess.run(
        [NODE, *args],
        cwd=str(ROOT),
        env=_clean_node_env(env_extra),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )


def _eval_node_json(script: str, *, env_extra: dict[str, str] | None = None) -> dict:
    proc = _run_node(["--input-type=module", "-e", script], env_extra=env_extra)
    assert proc.returncode == 0, f"node eval failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


def _canonical_sha256(body: dict) -> str:
    payload = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 1. Syntax, Zero External Dependencies, Self-Checks & Runner Static Wiring
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel_path", ALL_11_WAVE44A_MJS)
def test_node_check_and_zero_external_deps_all_11_mjs(rel_path: str) -> None:
    target = ROOT / rel_path
    assert target.is_file(), f"missing {rel_path}"
    proc = _run_node(["--check", str(target)])
    assert proc.returncode == 0, f"node --check failed on {rel_path}: {proc.stderr}"

    text = target.read_text(encoding="utf-8")
    for spec in _STATIC_IMPORT_RE.findall(text):
        assert spec.startswith(("node:", "./", "../")), f"{rel_path} imports disallowed external package {spec!r}"

    code_only = re.sub(r"/\*[\s\S]*?\*/", "", text)
    code_only = re.sub(r"//[^\n]*", "", code_only)
    for forbidden in ("eth_sendRawTransaction", "sendBundle(", "sendTransaction(", "signTransaction("):
        assert forbidden not in code_only, f"{rel_path} contains forbidden live broadcast call {forbidden!r}"


@pytest.mark.parametrize("rel_path", NEW_HOTPATH_MODULES)
def test_all_5_new_hotpath_modules_self_check_disarmed_pass(rel_path: str) -> None:
    proc = _run_node([rel_path, "--self-check", "--json"])
    assert proc.returncode == 0, f"--self-check failed for {rel_path}:\n{proc.stderr}\n{proc.stdout}"
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["live_armed"] is False
    assert data["live_broadcast_capable"] is False
    assert data["checks_total"] >= 4
    assert data["checks_passed"] == data["checks_total"]
    assert data["checks_failed"] == 0


@pytest.mark.parametrize("runner_rel,module_name,export_name", RUNNER_HOTPATH_PAIRS)
def test_every_other5_runner_wires_module_and_exports_helper(
    runner_rel: str,
    module_name: str,
    export_name: str,
) -> None:
    text = (ROOT / runner_rel).read_text(encoding="utf-8")
    assert module_name in text, f"{runner_rel} does not reference {module_name}"
    assert export_name in text, f"{runner_rel} does not export {export_name}"


# ---------------------------------------------------------------------------
# 2. Soak Harness 11/11 Fleet Parity & Deploy Unit Suite
# ---------------------------------------------------------------------------


def test_soak_all_bots_verifies_11_of_11_modules_and_11_of_11_wirings_deterministically() -> None:
    p1 = _run_node(["deploy/soak_all_bots.mjs", "--json"])
    assert p1.returncode == 0, p1.stderr
    p2 = _run_node(["deploy/soak_all_bots.mjs", "--json"])
    assert p2.returncode == 0, p2.stderr
    assert p1.stdout == p2.stdout, "soak JSON report must be byte-identical across repeated runs"

    doc = json.loads(p1.stdout)
    assert doc["verdict"] == "PASS"
    assert doc["summary"]["bots"] == 10
    assert doc["summary"]["static_pass"] == 10

    ng = doc["nextgen_hotpath"]
    assert ng["ok"] is True
    assert ng["modules_total"] == 11
    assert ng["modules_pass"] == 11
    assert ng["modules_fail"] == 0
    assert ng["checks_total"] >= 61
    assert ng["checks_pass"] == ng["checks_total"]
    assert ng["checks_fail"] == 0

    rw = doc["runner_hotpath_wiring"]
    assert rw["ok"] is True
    assert rw["runners_total"] == 11
    assert rw["runners_pass"] == 11
    assert rw["runners_fail"] == 0
    assert rw["checks_total"] >= 53
    assert rw["checks_pass"] == rw["checks_total"]
    assert rw["checks_fail"] == 0

    expected_bots = {
        "sol_jito_bot",
        "sui_mev_bot",
        "meme_jito_bot",
        "hypercore_evm_arb",
        "keepers_evm",
        "evm_hidden_edges_bot",
        "univ4_fluid_bot",
        "oracle_rebase_bot",
        "pga_gas_optimizer",
        "stablecoin_depeg_bot",
        "deploy",
    }
    assert {m["bot"] for m in ng["modules"]} == expected_bots
    assert {r["bot"] for r in rw["runners"]} == expected_bots
    assert all(r["ok"] and r["source_wired"] and r["export_verified"] and r["disarmed_verified"] for r in rw["runners"])

    full = _run_node(["deploy/soak_all_bots.mjs", "--run-tests", "--json"], timeout=240)
    assert full.returncode == 0, f"soak --run-tests failed:\n{full.stderr}\n{full.stdout[-1200:]}"
    full_doc = json.loads(full.stdout)
    assert full_doc["verdict"] == "PASS"
    assert full_doc["summary"]["test_suites_pass"] == 10
    assert full_doc["summary"]["test_suites_fail"] == 0
    assert full_doc["summary"]["tests_total"] >= 468
    # Optional, environment-dependent bot cross-checks (ethers not installed; symlinks that need privileges, W58/W62/W65) report
    # as skipped, never failed. Only the bots that carry them may skip, and no test may be cancelled or todo.
    skips = {b["id"]: b["tests"]["skipped"] for b in full_doc["bots"] if b["tests"]["skipped"]}
    assert full_doc["summary"]["tests_pass"] + sum(skips.values()) == full_doc["summary"]["tests_total"]
    assert set(skips) <= {"keepers_evm", "sol_jito_bot", "sui_mev_bot"}, skips
    assert all(b["tests"]["cancelled"] == 0 and b["tests"]["todo"] == 0 for b in full_doc["bots"])
    assert full_doc["summary"]["tests_fail"] == 0
    assert full_doc["nextgen_hotpath"]["modules_pass"] == 11
    assert full_doc["runner_hotpath_wiring"]["runners_pass"] == 11


def test_deploy_soak_unit_suite_passes_100pct() -> None:
    proc = _run_node(["--test", "deploy/test/soak_all_bots.test.mjs"], timeout=180)
    assert proc.returncode == 0, f"soak_all_bots.test.mjs failed:\n{proc.stdout[-1500:]}\n{proc.stderr}"


# ---------------------------------------------------------------------------
# 3. Bot 1: evm_hidden_edges_bot — revm Gate, 4-Builder Fan-Out & Base 200ms Flashblocks
# ---------------------------------------------------------------------------


def test_evm_hidden_edges_revm_4builder_flashblocks_and_runner_cycle(tmp_path: Path) -> None:
    state_dir = tmp_path / "hidden_edges_state"
    res = _eval_node_json(
        f"""
        import fs from "node:fs";
        import path from "node:path";
        import * as runner from "./evm_hidden_edges_bot/hidden_edges_runner.mjs";

        const env0 = {{ HIDDEN_EDGES_LIVE_ARMED: "0" }};
        const nowMs = 1_795_996_800_000;
        const revmGood = {{
          simEngine: "local_revm",
          simReverted: false,
          simulatedGasUsed: 280_000n,
          gasSafetyCeiling: 500_000n,
          gasPriceWei: 15_000_000_000n, // gasCost = 4.2e15
          builderTipWei: 3_000_000_000_000_000n,
          flashFeeWei: 800_000_000_000_000n,
          grossProfitWei: 20_000_000_000_000_000n, // net = 12.0e15
          safetyMarginWei: 2_000_000_000_000_000n,
          simStateBlock: 22_000_500,
          headBlock: 22_000_500,
          simTsMs: nowMs - 40,
          nowMs,
        }};

        const ethFan4 = runner.evaluateHiddenEdgeWithRevmGate({{
          chain: "ethereum", protocol: "euler_evc", opportunityKind: "liquidation", revm: revmGood, env: env0,
        }});
        const baseFb = runner.evaluateHiddenEdgeWithRevmGate({{
          chain: "base", protocol: "morpho_preliq", opportunityKind: "preliquidation",
          revm: {{ ...revmGood, gasPriceWei: 50_000_000n }}, flashblocksElapsedMs: 60, rpcRttMs: 20, env: env0,
        }});
        const baseLate = runner.evaluateHiddenEdgeWithRevmGate({{
          chain: "base", protocol: "firepit", opportunityKind: "firepit_release",
          revm: {{ ...revmGood, gasPriceWei: 50_000_000n }}, flashblocksElapsedMs: 185, rpcRttMs: 25, env: env0,
        }});
        const revFail = runner.evaluateHiddenEdgeWithRevmGate({{
          chain: "ethereum", protocol: "morpho_preliq", opportunityKind: "preliquidation",
          revm: {{ ...revmGood, simReverted: true, simRevertReason: "HF_ABOVE_1" }}, env: env0,
        }});
        const staleBlock = runner.evaluateHiddenEdgeWithRevmGate({{
          chain: "ethereum", protocol: "morpho_preliq", opportunityKind: "preliquidation",
          revm: {{ ...revmGood, simStateBlock: 22_000_499 }}, env: env0,
        }});
        const gasOver = runner.evaluateHiddenEdgeWithRevmGate({{
          chain: "ethereum", protocol: "firepit", opportunityKind: "firepit_release",
          revm: {{ ...revmGood, simulatedGasUsed: 500_001n }}, env: env0,
        }});
        const marginTie = runner.evaluateHiddenEdgeWithRevmGate({{
          chain: "ethereum", protocol: "euler_evc", opportunityKind: "liquidation",
          revm: {{ ...revmGood, safetyMarginWei: 12_000_000_000_000_000n }}, env: env0,
        }});
        const noRevm = runner.evaluateHiddenEdgeWithRevmGate({{
          chain: "ethereum", protocol: "euler_evc", opportunityKind: "liquidation", revm: null, env: env0,
        }});
        const sandwich = runner.evaluateHiddenEdgeWithRevmGate({{
          chain: "ethereum", protocol: "morpho_preliq", opportunityKind: "sandwich_attack", revm: revmGood, env: env0,
        }});

        let armedErr = null;
        try {{
          runner.evaluateHiddenEdgeWithRevmGate({{
            chain: "ethereum", protocol: "morpho_preliq", revm: revmGood, env: {{ HIDDEN_EDGES_LIVE_ARMED: "1" }},
          }});
        }} catch (e) {{
          armedErr = e.code || e.name;
        }}

        const exitCode = await runner.main(["--once", "--offline-sample", "--state-dir", {json.dumps(str(state_dir))}], {{
          env: env0,
          loadDotenv: false,
          stdout: {{ write() {{}} }},
        }});
        const statusDoc = JSON.parse(fs.readFileSync(path.join({json.dumps(str(state_dir))}, "keeper_status.json"), "utf8"));

        console.log(JSON.stringify({{
          ethFan4: {{
            accepted: ethFan4.accepted,
            runnerWired: ethFan4.runnerWired,
            builders: ethFan4.selectedBuilders,
            publicMempool: ethFan4.publicMempoolAllowed,
            zeroLeak: ethFan4.zeroMempoolLeakage,
            netWei: ethFan4.netProfitWei.toString(),
            liveArmed: ethFan4.liveArmed,
            broadcasts: ethFan4.broadcastsAttempted,
          }},
          baseFb: {{ accepted: baseFb.accepted, path: baseFb.inclusionPath, reductionMs: baseFb.routePlan.latencyReductionMs }},
          baseLate: {{ accepted: baseLate.accepted, reasons: baseLate.reasons }},
          revFail: {{ accepted: revFail.accepted, reasons: revFail.reasons }},
          staleBlock: {{ accepted: staleBlock.accepted, reasons: staleBlock.reasons }},
          gasOver: {{ accepted: gasOver.accepted, reasons: gasOver.reasons }},
          marginTie: {{ accepted: marginTie.accepted, reasons: marginTie.reasons }},
          noRevm: {{ accepted: noRevm.accepted, reasons: noRevm.reasons }},
          sandwich: {{ accepted: sandwich.accepted, reasons: sandwich.reasons }},
          armedErr,
          exitCode,
          cycleGate: statusDoc.nextgenRevmMultiBuilder,
          scannerKeys: Object.keys(statusDoc.scanners).sort(),
        }}));
        """
    )
    assert res["ethFan4"] == {
        "accepted": True,
        "runnerWired": True,
        "builders": ["Flashbots", "Titan", "Beaver", "rsync"],
        "publicMempool": False,
        "zeroLeak": True,
        "netWei": "12000000000000000",
        "liveArmed": False,
        "broadcasts": 0,
    }
    assert res["baseFb"] == {"accepted": True, "path": "BASE_200MS_FLASHBLOCKS", "reductionMs": 1800}
    assert res["baseLate"]["accepted"] is False and "BASE_FLASHBLOCKS_200MS_WINDOW_MISSED" in res["baseLate"]["reasons"]
    assert res["revFail"]["accepted"] is False and "REVM_SIMULATION_REVERTED" in res["revFail"]["reasons"]
    assert res["staleBlock"]["accepted"] is False and "STALE_SIMULATION_BLOCK" in res["staleBlock"]["reasons"]
    assert res["gasOver"]["accepted"] is False and "GAS_EXCEEDS_SAFETY_CEILING" in res["gasOver"]["reasons"]
    assert res["marginTie"]["accepted"] is False and "NET_PROFIT_AT_OR_BELOW_SAFETY_MARGIN" in res["marginTie"]["reasons"]
    assert res["noRevm"]["accepted"] is False and "REVM_PREGATE_REQUIRED_OR_FAILED" in res["noRevm"]["reasons"]
    assert res["sandwich"]["accepted"] is False and "SANDWICH_OR_FORBIDDEN_EDGE_BLOCKED" in res["sandwich"]["reasons"]
    assert res["armedErr"] == "LIVE_ARMED_REFUSED"
    assert res["exitCode"] == 0
    assert res["scannerKeys"] == ["euler", "firepit", "morpho"]
    # W69 status truth: the cycle no longer feeds this gate an invented simulation ($3000 ETH, 12 gwei, block
    # 22_000_500 + cycle). No revm simulation runs in the scan plane, so each plan is reported "unavailable", never accepted.
    assert res["cycleGate"]["runnerWired"] is False
    assert res["cycleGate"]["simulation"] == "unavailable"
    assert res["cycleGate"]["planCount"] >= 3
    assert res["cycleGate"]["unavailableCount"] == res["cycleGate"]["planCount"] == len(res["cycleGate"]["evaluations"])
    assert res["cycleGate"]["evaluatedCount"] == res["cycleGate"]["acceptedCount"] == 0
    assert all(e["accepted"] is None and e["simulation"] == "unavailable" for e in res["cycleGate"]["evaluations"])
    assert res["cycleGate"]["liveArmed"] is False
    assert res["cycleGate"]["publicMempoolAllowed"] is False
    assert res["cycleGate"]["broadcastsAttempted"] == 0


# ---------------------------------------------------------------------------
# 4. Bot 2: univ4_fluid_bot — Hook <= 50bp Cap, RedStone OEV EV & revm Gate
# ---------------------------------------------------------------------------


def test_univ4_fluid_hook_50bp_redstone_oev_revm_and_runner_cycle(tmp_path: Path) -> None:
    state_dir = tmp_path / "univ4_state"
    res = _eval_node_json(
        f"""
        import * as runner from "./univ4_fluid_bot/univ4_fluid_runner.mjs";

        const env0 = {{ UNIV4_FLUID_LIVE_ARMED: "0" }};
        const nowMs = 1_795_996_800_000;
        const hookAddr = "0x" + "12".repeat(20);
        const revmGood = {{
          chain: "base",
          simEngine: "local_revm",
          simReverted: false,
          simulatedGasUsed: 240_000n,
          gasSafetyCeiling: 500_000n,
          gasPriceWei: 100_000_000n,
          builderTipWei: 0n,
          grossProfitWei: 15_000_000_000_000_000n,
          flashFeeWei: 0n,
          safetyMarginWei: 1_000_000_000_000_000n,
          expectedOutAmount: 1_000_000_000n,
          simulatedOutAmount: 999_000_000n,
          minOutAmount: 992_000_000n,
          simStateBlock: 25_000_100,
          headBlock: 25_000_100,
          simTsMs: nowMs - 30,
          nowMs,
          feeOnTransferOrHookBp: 20n,
        }};

        const good = runner.evaluateUniv4FluidWithHookOevGate({{
          hook: {{ hookAddress: hookAddr, hasHook: true, hookVerified: true, dynamicHookFeeBp: 30n, feeOnTransferBp: 20n }}, // exact 50bp
          oev: {{
            auctionId: "atom-ok", grossEdgeUsdMicros: 500_000_000n, swapSlippageUsdMicros: 10_000_000n,
            gasCostUsdMicros: 2_000_000n, proposedBidUsdMicros: 320_000_000n, revertLossUsdMicros: 1_000_000n,
            competitorCount: 5n, oracleTimestampMs: BigInt(nowMs - 300), nowMs: BigInt(nowMs),
          }},
          revm: revmGood,
          requireOev: true,
          env: env0,
        }});
        const hook51 = runner.evaluateUniv4FluidWithHookOevGate({{
          hook: {{ hookAddress: hookAddr, hasHook: true, hookVerified: true, dynamicHookFeeBp: 31n, feeOnTransferBp: 20n }},
          revm: revmGood,
          env: env0,
        }});
        const capBypass = runner.evaluateUniv4FluidWithHookOevGate({{
          hook: {{ hookAddress: hookAddr, hasHook: true, hookVerified: true, dynamicHookFeeBp: 10n, maxHookSlippageBp: 75n }},
          revm: revmGood,
          env: env0,
        }});
        const unverifiedHook = runner.evaluateUniv4FluidWithHookOevGate({{
          hook: {{ hookAddress: hookAddr, hasHook: true, hookVerified: false, dynamicHookFeeBp: 5n }},
          revm: revmGood,
          env: env0,
        }});
        const maliciousHook = runner.evaluateUniv4FluidWithHookOevGate({{
          hook: {{ hookAddress: hookAddr, hasHook: true, hookVerified: true, detectedFlags: ["SELFDESTRUCT_OPCODE"] }},
          revm: revmGood,
          env: env0,
        }});
        const negOev = runner.evaluateUniv4FluidWithHookOevGate({{
          hook: {{ hasHook: false }},
          oev: {{
            auctionId: "atom-neg", grossEdgeUsdMicros: 100_000_000n, swapSlippageUsdMicros: 5_000_000n,
            gasCostUsdMicros: 5_000_000n, proposedBidUsdMicros: 88_000_000n, revertLossUsdMicros: 10_000_000n,
            competitorCount: 5n, oracleTimestampMs: BigInt(nowMs - 300), nowMs: BigInt(nowMs),
          }},
          revm: revmGood,
          requireOev: true,
          env: env0,
        }});
        const revFail = runner.evaluateUniv4FluidWithHookOevGate({{
          hook: {{ hasHook: false }},
          revm: {{ ...revmGood, simReverted: true }},
          env: env0,
        }});

        let armedErr = null;
        try {{
          runner.evaluateUniv4FluidWithHookOevGate({{ hook: {{ hasHook: false }}, revm: revmGood, env: {{ UNIV4_FLUID_LIVE_ARMED: "1" }} }});
        }} catch (e) {{
          armedErr = e.name;
        }}

        const cfg = runner.loadRunnerConfig(env0, {{ stateDir: {json.dumps(str(state_dir))}, useSample: true }});
        const scan = await runner.runScanOnce({{ env: env0, config: cfg, now: () => nowMs }});

        console.log(JSON.stringify({{
          good: {{
            accepted: good.accepted,
            runnerWired: good.runnerWired,
            hookBp: good.hookGate.totalHookSlippageBp.toString(),
            oevEv: good.oevGate.expectedEvUsdMicros.toString(),
            liveArmed: good.liveArmed,
            broadcasts: good.broadcastsAttempted,
          }},
          hook51: {{ accepted: hook51.accepted, reasons: hook51.reasons }},
          capBypass: {{ accepted: capBypass.accepted, reasons: capBypass.reasons }},
          unverifiedHook: {{ accepted: unverifiedHook.accepted, reasons: unverifiedHook.reasons }},
          maliciousHook: {{ accepted: maliciousHook.accepted, reasons: maliciousHook.reasons }},
          negOev: {{ accepted: negOev.accepted, negRefused: negOev.oevNegativeEvRefused, reasons: negOev.reasons }},
          revFail: {{ accepted: revFail.accepted, reasons: revFail.reasons }},
          armedErr,
          scanGate: scan.status.nextgenHookOevGate,
        }}));
        """
    )
    assert res["good"]["accepted"] is True
    assert res["good"]["runnerWired"] is True
    assert res["good"]["hookBp"] == "50"
    assert int(res["good"]["oevEv"]) > 0
    assert res["good"]["liveArmed"] is False and res["good"]["broadcasts"] == 0
    assert res["hook51"]["accepted"] is False and "UNIV4_HOOK_SLIPPAGE_EXCEEDS_50BP_CAP" in res["hook51"]["reasons"]
    assert res["capBypass"]["accepted"] is False and "HOOK_SLIPPAGE_CAP_EXCEEDS_50BP_HARD_LIMIT" in res["capBypass"]["reasons"]
    assert res["unverifiedHook"]["accepted"] is False and "UNVERIFIED_UNIV4_HOOK_REFUSED" in res["unverifiedHook"]["reasons"]
    assert res["maliciousHook"]["accepted"] is False and "MALICIOUS_HOOK_FLAGS_DETECTED" in res["maliciousHook"]["reasons"]
    assert res["negOev"]["accepted"] is False and res["negOev"]["negRefused"] is True
    assert "REDSTONE_OEV_NEGATIVE_EV_BID_REFUSED" in res["negOev"]["reasons"]
    assert res["revFail"]["accepted"] is False and "REVM_SIMULATION_REVERTED" in res["revFail"]["reasons"]
    assert res["armedErr"] == "LiveArmViolationError"
    assert res["scanGate"]["runnerWired"] is True
    assert res["scanGate"]["evaluatedCount"] >= 4
    # Wave 58: the runner no longer fabricates sim evidence / hasHook:false; without a candidate simulation every
    # runner-side evaluation fails closed (NO_SIMULATION_EVIDENCE) instead of being accepted.
    assert res["scanGate"]["acceptedCount"] == 0
    assert res["scanGate"]["broadcastsAttempted"] == 0


# ---------------------------------------------------------------------------
# 5. Bot 3: oracle_rebase_bot — Pyth/Chainlink Latency, Pendle Spread & State Read
# ---------------------------------------------------------------------------


def test_oracle_rebase_pyth_chainlink_pendle_live_state_and_runner_cycle(tmp_path: Path) -> None:
    now_ms = 1_795_996_800_000
    pendle_body = {
        "schema": "apex.defi_yields_pendle_live.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "observed_at_ms": now_ms - 5_000,
        "pendle_markets": [
            {
                "chain_id": 1,
                "asset": "USDE",
                "market_ref_sha256": "b" * 64,
                "maturity_ts_ms": now_ms + 90 * 86_400_000,
                "liquidity_usd": "4500000.00",
                "pt_implied_fixed_apy_pct": "12.80",
                "underlying_floating_apy_pct": "9.10",
                "fixed_vs_floating_spread_bps": "370",
            }
        ],
    }
    valid_state = {**pendle_body, "snapshot_sha256": _canonical_sha256(pendle_body)}
    valid_path = tmp_path / "defi_yields_pendle_live.json"
    valid_path.write_text(json.dumps(valid_state), encoding="utf-8")

    tampered_state = {**valid_state, "observed_at_ms": now_ms - 1_000}
    tampered_path = tmp_path / "defi_yields_pendle_tampered.json"
    tampered_path.write_text(json.dumps(tampered_state), encoding="utf-8")

    state_dir = tmp_path / "oracle_state"
    res = _eval_node_json(
        f"""
        import fs from "node:fs";
        import path from "node:path";
        import * as runner from "./oracle_rebase_bot/oracle_rebase_runner.mjs";

        const env0 = {{ ORACLE_REBASE_LIVE_ARMED: "0" }};
        const nowMs = {now_ms};
        const pythOk = {{ price: 320_000_000_000n, conf: 200_000_000n, expo: -8, publishTimeMs: nowMs - 300 }};
        const clOk = {{ answer: 320_050_000_000n, decimals: 8, roundId: 100n, answeredInRound: 100n, updatedAtMs: nowMs - 8_000 }};
        const revmGood = {{
          chain: "ethereum", simEngine: "local_revm", simReverted: false,
          simulatedGasUsed: 300_000n, gasSafetyCeiling: 600_000n, gasPriceWei: 12_000_000_000n,
          builderTipWei: 2_000_000_000_000_000n, grossProfitWei: 18_000_000_000_000_000n,
          flashFeeWei: 500_000_000_000_000n, safetyMarginWei: 1_000_000_000_000_000n,
          simStateBlock: 22_000_800, headBlock: 22_000_800, simTsMs: nowMs - 30, nowMs,
        }};

        const loadedValid = runner.loadVerifiedPendleLiveState({json.dumps(str(valid_path))}, {{ nowMs }});
        const loadedTampered = runner.loadVerifiedPendleLiveState({json.dumps(str(tampered_path))}, {{ nowMs }});

        const goodWithState = runner.evaluateOracleRebaseWithLatencyGate({{
          oracle: {{ pyth: pythOk, chainlink: clOk, nowMs }},
          pendle: {{
            marketId: "pendle-usde", asset: "USDE",
            ptImpliedFixedApyBp: loadedValid.markets[0].ptImpliedFixedApyBp,
            underlyingFloatingApyBp: loadedValid.markets[0].underlyingFloatingApyBp,
            daysToMaturity: 90n,
            liquidityUsdMicro: loadedValid.markets[0].liquidityUsdMicro,
          }},
          pendleStatePath: {json.dumps(str(valid_path))},
          nowMs,
          revm: revmGood,
          env: env0,
        }});
        const tamperedGate = runner.evaluateOracleRebaseWithLatencyGate({{
          oracle: {{ pyth: pythOk, nowMs }},
          pendle: {{
            marketId: "pendle-usde", asset: "USDE", ptImpliedFixedApyBp: 1_280n, underlyingFloatingApyBp: 910n,
            daysToMaturity: 90n, liquidityUsdMicro: 4_500_000_000_000n,
          }},
          pendleStatePath: {json.dumps(str(tampered_path))},
          nowMs,
          revm: revmGood,
          env: env0,
        }});
        const stalePyth = runner.evaluateOracleRebaseWithLatencyGate({{
          oracle: {{ pyth: {{ ...pythOk, publishTimeMs: nowMs - 8_000 }}, nowMs }},
          revm: revmGood,
          env: env0,
        }});
        const wideConf = runner.evaluateOracleRebaseWithLatencyGate({{
          oracle: {{ pyth: {{ ...pythOk, conf: 2_500_000_000n }}, nowMs }},
          revm: revmGood,
          env: env0,
        }});
        const staleCl = runner.evaluateOracleRebaseWithLatencyGate({{
          oracle: {{ chainlink: {{ ...clOk, updatedAtMs: nowMs - 120_000 }}, nowMs }},
          revm: revmGood,
          env: env0,
        }});
        const diverged = runner.evaluateOracleRebaseWithLatencyGate({{
          oracle: {{ pyth: pythOk, chainlink: {{ ...clOk, answer: 350_000_000_000n }}, nowMs }},
          revm: revmGood,
          env: env0,
        }});

        let armedErr = null;
        try {{
          runner.evaluateOracleRebaseWithLatencyGate({{ oracle: {{ pyth: pythOk, nowMs }}, revm: revmGood, env: {{ ORACLE_REBASE_LIVE_ARMED: "1" }} }});
        }} catch (e) {{
          armedErr = e.code || e.name;
        }}

        const exitCode = await runner.main(["--once", "--offline-sample", "--state-dir", {json.dumps(str(state_dir))}], {{
          env: env0,
          loadDotenv: false,
          now: () => nowMs,
          stdout: {{ write() {{}} }},
        }});
        const statusDoc = JSON.parse(fs.readFileSync(path.join({json.dumps(str(state_dir))}, "keeper_status.json"), "utf8"));

        console.log(JSON.stringify({{
          loadedValid: {{ ok: loadedValid.ok, verified: loadedValid.verified, spreadBp: loadedValid.markets[0].fixedVsFloatingSpreadBp.toString() }},
          loadedTampered: {{ ok: loadedTampered.ok, reason: loadedTampered.reason }},
          goodWithState: {{
            accepted: goodWithState.accepted,
            runnerWired: goodWithState.runnerWired,
            liveStateVerified: goodWithState.liveStateVerified,
            netSpreadBp: goodWithState.pendleGate.netSpreadBp.toString(),
            liveArmed: goodWithState.liveArmed,
            broadcasts: goodWithState.broadcastsAttempted,
          }},
          tamperedGate: {{ accepted: tamperedGate.accepted, reasons: tamperedGate.reasons }},
          stalePyth: {{ accepted: stalePyth.accepted, reasons: stalePyth.reasons }},
          wideConf: {{ accepted: wideConf.accepted, reasons: wideConf.reasons }},
          staleCl: {{ accepted: staleCl.accepted, reasons: staleCl.reasons }},
          diverged: {{ accepted: diverged.accepted, reasons: diverged.reasons }},
          armedErr,
          exitCode,
          cycleGate: statusDoc.nextgenPendlePythGate,
        }}));
        """
    )
    assert res["loadedValid"] == {"ok": True, "verified": True, "spreadBp": "370"}
    assert res["loadedTampered"] == {"ok": False, "reason": "PENDLE_STATE_SHA256_MISMATCH"}
    assert res["goodWithState"] == {
        "accepted": True,
        "runnerWired": True,
        "liveStateVerified": True,
        "netSpreadBp": "330",
        "liveArmed": False,
        "broadcasts": 0,
    }
    assert res["tamperedGate"]["accepted"] is False and "PENDLE_STATE_SHA256_MISMATCH" in res["tamperedGate"]["reasons"]
    assert res["stalePyth"]["accepted"] is False and "PYTH_STALE_ORACLE_TIMESTAMP" in res["stalePyth"]["reasons"]
    assert res["wideConf"]["accepted"] is False and "PYTH_WIDE_CONFIDENCE_INTERVAL" in res["wideConf"]["reasons"]
    assert res["staleCl"]["accepted"] is False and "CHAINLINK_STALE_ORACLE_TIMESTAMP" in res["staleCl"]["reasons"]
    assert res["diverged"]["accepted"] is False and "ORACLE_CROSS_FEED_DIVERGENCE" in res["diverged"]["reasons"]
    assert res["armedErr"] == "LIVE_ARMED_REFUSED"
    assert res["exitCode"] == 0
    assert res["cycleGate"]["runnerWired"] is True
    assert res["cycleGate"]["evaluatedCount"] >= 3
    assert res["cycleGate"]["acceptedCount"] == res["cycleGate"]["evaluatedCount"]


# ---------------------------------------------------------------------------
# 6. Bot 4: pga_gas_optimizer — Base Flashblocks Bands & Arbitrum Timeboost EV Curves
# ---------------------------------------------------------------------------


def test_pga_runner_flashblocks_timeboost_and_deterministic_sample_advisory(tmp_path: Path) -> None:
    d1 = tmp_path / "pga_s1"
    d2 = tmp_path / "pga_s2"
    res = _eval_node_json(
        f"""
        import fs from "node:fs";
        import path from "node:path";
        import * as runner from "./pga_gas_optimizer/pga_runner.mjs";

        const env0 = {{ PGA_LIVE_ARMED: "0" }};
        const good = runner.calibrateMultiChainNextgenGas({{
          base: {{
            baseFeeWei: 20_000_000n,
            observedPriorityTipsWei: [2_000_000n, 5_000_000n, 15_000_000n, 40_000_000n],
            estGas: 300_000n,
            grossProfitWei: 10_000_000_000_000_000n,
            minNetProfitWei: 1_000_000_000_000_000n,
            maxBidShareBp: 3_500n,
            subBlockIndex: 1,
            flashblocksElapsedMs: 50,
            rpcRttMs: 18,
          }},
          arbitrum: {{
            expectedNetProfitWei: 12_000_000_000_000_000n,
            expressLaneBidWei: 3_000_000_000_000_000n,
            maxBidShareBp: 3_500n,
          }},
          env: env0,
        }});
        const negEv = runner.calibrateMultiChainNextgenGas({{
          arbitrum: {{
            expectedNetProfitWei: 12_000_000_000_000_000n,
            expressLaneBidWei: 11_000_000_000_000_000n,
            maxBidShareBp: 3_500n,
          }},
          env: env0,
        }});
        const fcfsFallback = runner.calibrateMultiChainNextgenGas({{
          arbitrum: {{
            expectedNetProfitWei: 12_000_000_000_000_000n,
            expressLaneBidWei: 7_000_000_000_000_000n,
            maxBidShareBp: 3_500n,
          }},
          env: env0,
        }});
        const lateFb = runner.calibrateMultiChainNextgenGas({{
          base: {{
            baseFeeWei: 20_000_000n, estGas: 300_000n, grossProfitWei: 10_000_000_000_000_000n,
            flashblocksElapsedMs: 185, rpcRttMs: 25,
          }},
          env: env0,
        }});

        let armedErr = null;
        try {{
          runner.calibrateMultiChainNextgenGas({{
            arbitrum: {{ expectedNetProfitWei: 12_000_000_000_000_000n, expressLaneBidWei: 1_000_000_000_000_000n }},
            env: {{ PGA_LIVE_ARMED: "1" }},
          }});
        }} catch (e) {{
          armedErr = e.name;
        }}

        const c1 = await runner.main(["--sample", "--out-dir", {json.dumps(str(d1))}], {{ PGA_HALT_FILES: path.join({json.dumps(str(d1))}, "NO_HALT") }}, {{ stdout() {{}}, stderr() {{}} }});
        const c2 = await runner.main(["--sample", "--out-dir", {json.dumps(str(d2))}], {{ PGA_HALT_FILES: path.join({json.dumps(str(d2))}, "NO_HALT") }}, {{ stdout() {{}}, stderr() {{}} }});
        const raw1 = fs.readFileSync(path.join({json.dumps(str(d1))}, "fee_advisory.sample.json"), "utf8");
        const raw2 = fs.readFileSync(path.join({json.dumps(str(d2))}, "fee_advisory.sample.json"), "utf8");
        const adv = JSON.parse(raw1);

        console.log(JSON.stringify({{
          good: {{
            ok: good.ok,
            runnerWired: good.runnerWired,
            fbPath: good.baseFlashblocks.inclusionPath,
            fbRecWei: good.baseFlashblocks.bandsWei.recommendedPriorityFeeWei.toString(),
            arbPath: good.arbitrumTimeboost.inclusionPath,
            arbEvWei: good.arbitrumTimeboost.expressLaneEvWei.toString(),
            curveLen: good.arbitrumTimeboost.curvePoints.length,
            liveArmed: good.liveArmed,
            broadcasts: good.broadcastsAttempted,
          }},
          negEv: {{
            ok: negEv.ok,
            negRefused: negEv.arbitrumTimeboost.negativeEvRefused,
            decision: negEv.arbitrumTimeboost.decision,
            plannedBid: negEv.arbitrumTimeboost.plannedBidWei.toString(),
            reasons: negEv.reasons,
          }},
          fcfsFallback: {{
            ok: fcfsFallback.ok,
            decision: fcfsFallback.arbitrumTimeboost.decision,
            path: fcfsFallback.arbitrumTimeboost.inclusionPath,
            plannedBid: fcfsFallback.arbitrumTimeboost.plannedBidWei.toString(),
          }},
          lateFb: {{ ok: lateFb.ok, reasons: lateFb.reasons }},
          armedErr,
          sampleCodes: [c1, c2],
          byteIdentical: raw1 === raw2,
          sealOk: runner.verifyAdvisory(adv),
          chainKeys: Object.keys(adv.chains).sort(),
          nextgenAdvisory: adv.nextgenMultiChainGas,
        }}));
        """
    )
    assert res["good"]["ok"] is True and res["good"]["runnerWired"] is True
    assert res["good"]["fbPath"] == "BASE_200MS_FLASHBLOCKS"
    assert int(res["good"]["fbRecWei"]) > 0
    assert res["good"]["arbPath"] == "ARBITRUM_TIMEBOOST_EXPRESS_LANE"
    assert res["good"]["arbEvWei"] == "7200000000000000"
    assert res["good"]["curveLen"] == 5
    assert res["good"]["liveArmed"] is False and res["good"]["broadcasts"] == 0
    assert res["negEv"] == {
        "ok": False,
        "negRefused": True,
        "decision": "REJECT_NEGATIVE_EV",
        "plannedBid": "0",
        "reasons": ["TIMEBOOST_NEGATIVE_EV_BID_REFUSED"],
    }
    assert res["fcfsFallback"] == {
        "ok": True,
        "decision": "FALLBACK_FCFS",
        "path": "ARBITRUM_STANDARD_FCFS",
        "plannedBid": "0",
    }
    assert res["lateFb"]["ok"] is False and "BASE_FLASHBLOCKS_200MS_WINDOW_MISSED" in res["lateFb"]["reasons"]
    assert res["armedErr"] == "ArmedRefusedError"
    assert res["sampleCodes"] == [0, 0]
    assert res["byteIdentical"] is True
    assert res["sealOk"] is True
    # Wave 58: Ethereum L1 / Base / Arbitrum are advised too
    assert res["chainKeys"] == ["1", "14", "196", "42161", "43114", "8453", "9745", "999"]
    assert res["nextgenAdvisory"]["runnerWired"] is True
    assert res["nextgenAdvisory"]["ok"] is True
    assert res["nextgenAdvisory"]["baseFlashblocks"]["inclusionPath"] == "BASE_200MS_FLASHBLOCKS"
    assert res["nextgenAdvisory"]["arbitrumTimeboost"]["inclusionPath"] == "ARBITRUM_TIMEBOOST_EXPRESS_LANE"


# ---------------------------------------------------------------------------
# 7. Bot 5: stablecoin_depeg_bot — I2/H15/P15 Redemption Par-Arb Parity Gate
# ---------------------------------------------------------------------------


def test_stablecoin_depeg_i2_h15_p15_redemption_gate_live_state_and_runner_cycle(tmp_path: Path) -> None:
    now_ms = 1_795_996_800_000
    depeg_body = {
        "schema": "apex.stable_depeg_kimchi_live.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "observed_at_ms": now_ms - 5_000,
        "depeg_threshold_bps": 25,
        "stablecoins": [
            {"asset": "USDC", "price_usd": "0.988000", "peg_deviation_bps": "-120", "depeg_episode": True},
            {"asset": "DAI", "price_usd": "0.992000", "peg_deviation_bps": "-80", "depeg_episode": True},
        ],
        "depeg_assets": ["USDC", "DAI"],
    }
    valid_state = {**depeg_body, "snapshot_sha256": _canonical_sha256(depeg_body)}
    valid_path = tmp_path / "stable_depeg_kimchi_live.json"
    valid_path.write_text(json.dumps(valid_state), encoding="utf-8")

    tampered_state = {**valid_state, "depeg_threshold_bps": 10}
    tampered_path = tmp_path / "stable_depeg_tampered.json"
    tampered_path.write_text(json.dumps(tampered_state), encoding="utf-8")

    state_dir = tmp_path / "depeg_state"
    res = _eval_node_json(
        f"""
        import fs from "node:fs";
        import path from "node:path";
        import * as runner from "./stablecoin_depeg_bot/depeg_runner.mjs";

        const env0 = {{ STABLE_DEPEG_LIVE_ARMED: "0" }};
        const nowMs = {now_ms};
        // Wave 58: the gate has no default-safe flags; verified callers pass every safety flag explicitly
        const VERIFIED = {{
          isBacked: true, isAlgorithmic: false, railActive: true, redemptionPaused: false, railFrozen: false,
          redemptionContractVerified: true, backingRatioBps: 10_000n, redemptionCapacityUsdMicro: 1_000_000_000_000n,
        }};

        // 1. Live verified state context supplies USDC price ($0.988 -> 120bp discount)
        const usdcFromState = runner.evaluateDepegWithRedemptionGate({{
          ...VERIFIED,
          asset: "USDC",
          redemptionRail: "CIRCLE_USDC",
          gasBps: 4n,
          swapFeeBps: 6n,
          redemptionFeeBps: 0n,
          timeValueBps: 5n,
          counterpartyHaircutBps: 10n, // 120 - 25 = 95bp > 15bp
          minNetEdgeBps: 15n,
          depegStatePath: {json.dumps(str(valid_path))},
          observedMs: nowMs - 2_000,
          nowMs,
          env: env0,
        }});

        // 2. SKY_PSM and ETHENA_MINT_REDEEM active rails pass exact formula
        const skyOk = runner.evaluateDepegWithRedemptionGate({{
          ...VERIFIED,
          asset: "USDS", redemptionRail: "SKY_PSM", parDiscountBps: 75n,
          gasBps: 3n, swapFeeBps: 5n, redemptionFeeBps: 0n, timeValueBps: 2n, counterpartyHaircutBps: 5n, // 60bp
          minNetEdgeBps: 15n, observedMs: nowMs - 1_000, nowMs, env: env0,
        }});
        const ethenaOk = runner.evaluateDepegWithRedemptionGate({{
          ...VERIFIED,
          asset: "USDe", redemptionRail: "ETHENA_MINT_REDEEM", parDiscountBps: 110n,
          gasBps: 5n, swapFeeBps: 10n, redemptionFeeBps: 10n, timeValueBps: 10n, counterpartyHaircutBps: 25n, // 50bp
          minNetEdgeBps: 15n, settlementDays: 4, observedMs: nowMs - 1_000, nowMs, env: env0,
        }});

        // 3. Hard knife-catching refusals: algorithmic UST, paused rail, undercollateralized, wrong asset for rail, tampered state
        const ustAlgo = runner.evaluateDepegWithRedemptionGate({{
          asset: "UST", redemptionRail: "TERRA_MARKET", backingModel: "ALGORITHMIC",
          isBacked: false, isAlgorithmic: true, parDiscountBps: 4_000n, env: env0,
        }});
        const pausedRail = runner.evaluateDepegWithRedemptionGate({{
          ...VERIFIED, asset: "USDC", redemptionRail: "CIRCLE_USDC", redemptionPaused: true, parDiscountBps: 300n, env: env0,
        }});
        const underBacked = runner.evaluateDepegWithRedemptionGate({{
          ...VERIFIED, asset: "DAI", redemptionRail: "SKY_PSM", backingRatioBps: 9_200n, parDiscountBps: 500n, env: env0,
        }});
        const mismatchRail = runner.evaluateDepegWithRedemptionGate({{
          asset: "DAI", redemptionRail: "CIRCLE_USDC", parDiscountBps: 150n, env: env0,
        }});
        const tamperedState = runner.evaluateDepegWithRedemptionGate({{
          asset: "USDC", redemptionRail: "CIRCLE_USDC", parDiscountBps: 120n,
          depegStatePath: {json.dumps(str(tampered_path))}, nowMs, env: env0,
        }});
        const tieEdge = runner.evaluateDepegWithRedemptionGate({{
          asset: "DAI", redemptionRail: "SKY_PSM", parDiscountBps: 30n,
          gasBps: 5n, swapFeeBps: 5n, redemptionFeeBps: 0n, timeValueBps: 2n, counterpartyHaircutBps: 3n, // 15bp == min
          minNetEdgeBps: 15n, env: env0,
        }});

        let armedErr = null;
        try {{
          runner.evaluateDepegWithRedemptionGate({{
            asset: "DAI", redemptionRail: "SKY_PSM", parDiscountBps: 100n, env: {{ STABLE_DEPEG_LIVE_ARMED: "1" }},
          }});
        }} catch (e) {{
          armedErr = e.code || e.name;
        }}

        const exitCode = await runner.main(["--sample", "--state-dir", {json.dumps(str(state_dir))}], {{
          env: env0,
          loadDotenv: false,
          now: () => nowMs,
          stdout: {{ write() {{}} }},
        }});
        const statusDoc = JSON.parse(fs.readFileSync(path.join({json.dumps(str(state_dir))}, "keeper_status.sample.json"), "utf8"));

        console.log(JSON.stringify({{
          usdcFromState: {{
            accepted: usdcFromState.accepted,
            runnerWired: usdcFromState.runnerWired,
            liveContextApplied: usdcFromState.liveContextApplied,
            liveStateVerified: usdcFromState.liveStateVerified,
            parDiscountBps: usdcFromState.parDiscountBps.toString(),
            netEdgeBps: usdcFromState.netEdgeBps.toString(),
            liveArmed: usdcFromState.liveArmed,
            broadcasts: usdcFromState.broadcastsAttempted,
          }},
          skyOk: {{ accepted: skyOk.accepted, netEdgeBps: skyOk.netEdgeBps.toString() }},
          ethenaOk: {{ accepted: ethenaOk.accepted, netEdgeBps: ethenaOk.netEdgeBps.toString() }},
          ustAlgo: {{ accepted: ustAlgo.accepted, hardBlocked: ustAlgo.hardKnifeCatchBlocked, reasons: ustAlgo.reasons }},
          pausedRail: {{ accepted: pausedRail.accepted, hardBlocked: pausedRail.hardKnifeCatchBlocked, reasons: pausedRail.reasons }},
          underBacked: {{ accepted: underBacked.accepted, hardBlocked: underBacked.hardKnifeCatchBlocked, reasons: underBacked.reasons }},
          mismatchRail: {{ accepted: mismatchRail.accepted, hardBlocked: mismatchRail.hardKnifeCatchBlocked, reasons: mismatchRail.reasons }},
          tamperedState: {{ accepted: tamperedState.accepted, reasons: tamperedState.reasons }},
          tieEdge: {{ accepted: tieEdge.accepted, reasons: tieEdge.reasons }},
          armedErr,
          exitCode,
          cycleGate: statusDoc.nextgenRedemptionParArb,
        }}));
        """
    )
    assert res["usdcFromState"] == {
        "accepted": True,
        "runnerWired": True,
        "liveContextApplied": True,
        "liveStateVerified": True,
        "parDiscountBps": "120",
        "netEdgeBps": "95",
        "liveArmed": False,
        "broadcasts": 0,
    }
    assert res["skyOk"] == {"accepted": True, "netEdgeBps": "60"}
    assert res["ethenaOk"] == {"accepted": True, "netEdgeBps": "50"}
    assert res["ustAlgo"]["accepted"] is False and res["ustAlgo"]["hardBlocked"] is True
    assert "ALGORITHMIC_OR_UNBACKED_STABLECOIN_HARD_REFUSED" in res["ustAlgo"]["reasons"]
    assert res["pausedRail"]["accepted"] is False and res["pausedRail"]["hardBlocked"] is True
    assert "REDEMPTION_RAIL_PAUSED_OR_INACTIVE" in res["pausedRail"]["reasons"]
    assert res["underBacked"]["accepted"] is False and res["underBacked"]["hardBlocked"] is True
    assert "UNDERCOLLATERALIZED_BACKING_HARD_REFUSED" in res["underBacked"]["reasons"]
    assert res["mismatchRail"]["accepted"] is False and res["mismatchRail"]["hardBlocked"] is True
    assert "ASSET_NOT_SUPPORTED_BY_REDEMPTION_RAIL" in res["mismatchRail"]["reasons"]
    assert res["tamperedState"]["accepted"] is False and "DEPEG_STATE_SHA256_MISMATCH" in res["tamperedState"]["reasons"]
    assert res["tieEdge"]["accepted"] is False and "NET_EDGE_BPS_AT_OR_BELOW_MIN" in res["tieEdge"]["reasons"]
    assert res["armedErr"] == "LIVE_ARMED_REFUSED"
    assert res["exitCode"] == 0
    assert res["cycleGate"]["runnerWired"] is True
    assert res["cycleGate"]["evaluatedCount"] >= 3
    # Wave 58: runner plans carry no verified redemption-contract identity -> refused (no default-safe flags)
    assert res["cycleGate"]["acceptedCount"] == 0
    assert res["cycleGate"]["hardKnifeCatchBlockedCount"] >= 1
    assert res["cycleGate"]["broadcastsAttempted"] == 0
