"""Wave 42-C — End-to-End Integration Verification of All 6 Wave 41-C Hot-Path Modules
Wired Directly Into the 5 Standalone Bot Runners & `deploy/fleet_supervisor.mjs`
+ Deterministic Disarmed Shadow Telemetry for `sol_jito_bot` (Pure Lane A).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from apex import paper_book_health_auditor as pbha

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")

MODIFIED_MJS = (
    "sol_jito_bot/sol_jito_runner.mjs",
    "sui_mev_bot/sui_keeper.mjs",
    "meme_jito_bot/meme_jito_runner.mjs",
    "hypercore_evm_arb/hypercore_arb_runner.mjs",
    "keepers_evm/keeper_runner.mjs",
    "deploy/fleet_supervisor.mjs",
    "deploy/soak_all_bots.mjs",
)

RUNNER_HOTPATH_PAIRS = (
    ("sol_jito_bot/sol_jito_runner.mjs", "alt_shredstream_adapter.mjs", "evaluateNextgenShadowBundle"),
    ("sui_mev_bot/sui_keeper.mjs", "gas_coin_pool_n16.mjs", "scheduleDryRunPtbWithGasPool"),
    ("meme_jito_bot/meme_jito_runner.mjs", "h1_h2_wash_bundler_shield.mjs", "evaluateMemeCandidateWithH1H2Shield"),
    ("hypercore_evm_arb/hypercore_arb_runner.mjs", "corewriter_async_buffer.mjs", "evaluateDislocationWithCoreWriterBuffer"),
    ("keepers_evm/keeper_runner.mjs", "flashblocks_timeboost_router.mjs", "planKeeperBundleWithNextgenRouter"),
    ("deploy/fleet_supervisor.mjs", "multiregion_vps_orchestrator.mjs", "auditFleetNextgenReadiness"),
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


# ---------------------------------------------------------------------------
# 1. Syntax, Zero-External-Deps Hygiene & Static Runner Wiring
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel_path", MODIFIED_MJS)
def test_node_syntax_and_zero_external_deps_all_7_modified_mjs(rel_path: str) -> None:
    target = ROOT / rel_path
    assert target.is_file(), f"missing {rel_path}"
    proc = _run_node(["--check", str(target)])
    assert proc.returncode == 0, f"node --check failed on {rel_path}: {proc.stderr}"

    text = target.read_text(encoding="utf-8")
    for spec in _STATIC_IMPORT_RE.findall(text):
        assert spec.startswith(("node:", "./", "../")), f"{rel_path} imports disallowed external package {spec!r}"
    # Strip block and line comments before checking for live broadcast method names
    code_only = re.sub(r"/\*[\s\S]*?\*/", "", text)
    code_only = re.sub(r"//[^\n]*", "", code_only)
    for forbidden in ("eth_sendRawTransaction", "sendBundle(", "sendTransaction(", "signTransaction("):
        assert forbidden not in code_only, f"{rel_path} contains forbidden live call {forbidden!r}"


@pytest.mark.parametrize("runner_rel,module_name,export_name", RUNNER_HOTPATH_PAIRS)
def test_every_runner_imports_hotpath_module_and_exports_helper(
    runner_rel: str,
    module_name: str,
    export_name: str,
) -> None:
    text = (ROOT / runner_rel).read_text(encoding="utf-8")
    assert module_name in text, f"{runner_rel} does not reference {module_name}"
    assert export_name in text, f"{runner_rel} does not export {export_name}"


# ---------------------------------------------------------------------------
# 2. Soak Harness (`runner_hotpath_wiring`) & Deploy Unit Suites
# ---------------------------------------------------------------------------


def test_soak_all_bots_includes_runner_hotpath_wiring_and_preserves_100pct_green() -> None:
    # Default deterministic soak (byte-identical across two invocations)
    p1 = _run_node(["deploy/soak_all_bots.mjs", "--json"])
    assert p1.returncode == 0, p1.stderr
    p2 = _run_node(["deploy/soak_all_bots.mjs", "--json"])
    assert p2.returncode == 0, p2.stderr
    assert p1.stdout == p2.stdout, "soak JSON must remain byte-identical across repeated runs"

    doc = json.loads(p1.stdout)
    assert doc["verdict"] == "PASS"
    assert doc["summary"]["bots"] == 10
    assert doc["summary"]["static_pass"] == 10
    assert doc["nextgen_hotpath"]["ok"] is True
    assert doc["nextgen_hotpath"]["modules_pass"] == doc["nextgen_hotpath"]["modules_total"]
    assert doc["nextgen_hotpath"]["modules_pass"] >= 6
    assert doc["nextgen_hotpath"]["checks_total"] >= 37
    assert doc["nextgen_hotpath"]["checks_fail"] == 0

    wiring = doc["runner_hotpath_wiring"]
    assert wiring["ok"] is True
    assert wiring["runners_total"] >= 6
    assert wiring["runners_pass"] == wiring["runners_total"]
    assert wiring["runners_fail"] == 0
    assert wiring["checks_total"] >= 20
    assert wiring["checks_pass"] == wiring["checks_total"]
    assert wiring["checks_fail"] == 0
    for row in wiring["runners"]:
        assert row["ok"] is True
        assert row["source_wired"] is True
        assert row["syntax_ok"] is True
        assert row["export_verified"] is True
        assert row["disarmed_verified"] is True
        assert row["failure"] is None
    w42c_runners = {row["runner"]: row for row in wiring["runners"]}
    for runner_rel, _, _ in RUNNER_HOTPATH_PAIRS:
        assert runner_rel in w42c_runners and w42c_runners[runner_rel]["ok"] is True

    # Full --run-tests soak keeps 468/468 + nextgen modules + all runner wirings green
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
    assert full_doc["runner_hotpath_wiring"]["ok"] is True
    assert full_doc["runner_hotpath_wiring"]["runners_pass"] == full_doc["runner_hotpath_wiring"]["runners_total"]
    assert full_doc["runner_hotpath_wiring"]["runners_pass"] >= 6


def test_existing_soak_and_fleet_unit_suites_pass_100pct() -> None:
    proc = _run_node(
        ["--test", "deploy/test/soak_all_bots.test.mjs", "deploy/test/fleet_supervisor.test.mjs"],
        timeout=180,
    )
    assert proc.returncode == 0, f"deploy unit suites failed:\n{proc.stdout[-1500:]}\n{proc.stderr}"


# ---------------------------------------------------------------------------
# 3. Runner 1: sol_jito_bot/sol_jito_runner.mjs + --emit-shadow-telemetry
# ---------------------------------------------------------------------------


def test_sol_jito_runner_alt_shredstream_wiring_and_fail_closed_gates(tmp_path: Path) -> None:
    sample_dir = tmp_path / "sample_run"
    res = _eval_node_json(
        f"""
        import * as runner from "./sol_jito_bot/sol_jito_runner.mjs";
        import * as alt from "./sol_jito_bot/alt_shredstream_adapter.mjs";

        const env0 = {{ SOL_JITO_LIVE_ARMED: "0" }};

        // 1. Canonical 5-hop Kamino route compressed 1,866 B -> 758 B via runner helper
        const okBench = runner.evaluateNextgenShadowBundle({{
          useBenchmarkFixture: true,
          borrowLamports: 10_000_000_000n,
          grossEvLamports: 450_000n,
          flashLender: "kamino",
          flashFeePpm: 10n,
          flashFeeVerified: true,
          minNetProfitLamports: 25_000n,
          competitorP75TipLamports: 60_000n,
          maxTipShareBp: 4_500n,
          env: env0,
        }});

        // 2. Oversized legacy route (> 1,232 B) without ALTs strictly rejected
        const mtuFail = runner.evaluateNextgenShadowBundle({{
          routeId: "sol_no_alt_5hop",
          instructions: alt.BENCHMARK_5HOP_KAMINO_INSTRUCTIONS,
          altTables: {{}},
          venues: ["raydium_clmm", "orca_whirlpool"],
          grossEvLamports: 450_000n,
          env: env0,
        }});

        // 3. Jito tip floor (< 1,000n) & ceiling (>= EV share) rejected
        const lowTip = runner.evaluateNextgenShadowBundle({{
          routeId: "sol_low_tip",
          venues: ["raydium_clmm"],
          grossEvLamports: 250_000n,
          proposedTipLamports: 500n,
          env: env0,
        }});
        const highTip = runner.evaluateNextgenShadowBundle({{
          routeId: "sol_high_tip",
          venues: ["raydium_clmm"],
          grossEvLamports: 200_000n,
          baseFeeLamports: 5_000n,
          priorityFeeLamports: 15_000n,
          proposedTipLamports: 100_000n,
          maxTipShareBp: 5_000n,
          env: env0,
        }});

        // 4. Drift hard-block & Kamino 0 bp refusal
        const drift = runner.evaluateNextgenShadowBundle({{
          routeId: "sol_drift_bad",
          venues: ["drift_v2", "raydium_clmm"],
          grossEvLamports: 450_000n,
          env: env0,
        }});
        const zeroBp = runner.evaluateNextgenShadowBundle({{
          routeId: "sol_kamino_0bp",
          venues: ["raydium_clmm", "orca_whirlpool"],
          grossEvLamports: 450_000n,
          flashLender: "kamino",
          flashFeePpm: 0n,
          flashFeeVerified: false,
          env: env0,
        }});

        // 5. Armed env throws LiveArmViolationError
        let armedErr = null;
        try {{
          runner.evaluateNextgenShadowBundle({{
            useBenchmarkFixture: true,
            env: {{ SOL_JITO_LIVE_ARMED: "1" }},
          }});
        }} catch (e) {{
          armedErr = e.name;
        }}

        // 6. Full runScanOnce(--sample) executes wired nextgenAltShredstream pipeline
        const cfg = runner.loadRunnerConfig(env0, {{ stateDir: {json.dumps(str(sample_dir))}, useSample: true }});
        const scan = await runner.runScanOnce({{ env: env0, config: cfg }});

        console.log(JSON.stringify({{
          okBench: {{
            accepted: okBench.accepted,
            legacyTxBytes: okBench.legacyTxBytes,
            v0TxBytes: okBench.v0TxBytes,
            bytesSaved: okBench.bytesSaved,
            fitsMtu: okBench.fitsMtu,
            legacyFitsMtu: okBench.legacyFitsMtu,
            latencyAdvMs: okBench.totalLatencyAdvantageMs,
            slotAdvBp: okBench.slotAdvantageBp.toString(),
            plannedTip: okBench.plannedTipLamports.toString(),
            netEv: okBench.netEvLamports.toString(),
            liveArmed: okBench.liveArmed,
            broadcastsAttempted: okBench.broadcastsAttempted,
          }},
          mtuFail: {{ accepted: mtuFail.accepted, failClosed: mtuFail.failClosed, reasons: mtuFail.reasons }},
          lowTip: {{ accepted: lowTip.accepted, reasons: lowTip.reasons }},
          highTip: {{ accepted: highTip.accepted, reasons: highTip.reasons }},
          drift: {{ accepted: drift.accepted, driftBlocked: drift.driftBlocked, reasons: drift.reasons }},
          zeroBp: {{ accepted: zeroBp.accepted, reasons: zeroBp.reasons }},
          armedErr,
          scanNextgen: scan.status.nextgenAltShredstream,
          scanBroadcasts: scan.status.broadcastsAttempted,
        }}));
        """
    )
    assert res["okBench"]["accepted"] is True
    assert res["okBench"]["legacyTxBytes"] == 1866
    assert res["okBench"]["v0TxBytes"] == 758
    assert res["okBench"]["bytesSaved"] == 1108
    assert res["okBench"]["fitsMtu"] is True
    assert res["okBench"]["legacyFitsMtu"] is False
    assert res["okBench"]["latencyAdvMs"] == 191
    assert int(res["okBench"]["slotAdvBp"]) > 0
    assert int(res["okBench"]["plannedTip"]) == 60_000
    assert int(res["okBench"]["netEv"]) > 0
    assert res["okBench"]["liveArmed"] is False
    assert res["okBench"]["broadcastsAttempted"] == 0

    assert res["mtuFail"]["accepted"] is False and "SOLANA_MTU_1232_EXCEEDED" in res["mtuFail"]["reasons"]
    assert res["lowTip"]["accepted"] is False and "TIP_BELOW_JITO_MIN_LAMPORTS" in res["lowTip"]["reasons"]
    assert res["highTip"]["accepted"] is False and "TIP_EXCEEDS_MAX_EV_SHARE" in res["highTip"]["reasons"]
    assert res["drift"]["accepted"] is False and res["drift"]["driftBlocked"] is True
    assert "DRIFT_HARD_BLOCKED" in res["drift"]["reasons"]
    assert res["zeroBp"]["accepted"] is False and "KAMINO_UNVERIFIED_ZERO_BP_REFUSED" in res["zeroBp"]["reasons"]
    assert res["armedErr"] == "LiveArmViolationError"

    # 6, not 7: the --sample dSOL arb (Drift's staked SOL) is refused by the LST scanner under Hard Line 5, so it never
    # reaches the next-gen shadow bundle evaluation (3 lending + 3 LST executable samples).
    assert res["scanNextgen"]["evaluatedCount"] == 6
    assert res["scanNextgen"]["acceptedCount"] == 6
    assert res["scanNextgen"]["rejectedCount"] == 0
    assert res["scanBroadcasts"] == 0
    # Opt-in guarantee: normal --sample run never emits shadow_replay_summary.json
    assert not (sample_dir / "shadow_replay_summary.json").exists()


def test_sol_jito_emit_shadow_telemetry_cli_and_paper_book_health_auditor_compat(tmp_path: Path) -> None:
    paper_dir = tmp_path / "state" / "paper"
    book_dir = paper_dir / "sol_jito_bot"

    # Armed CLI must exit 2 and write nothing
    armed = _run_node(
        ["sol_jito_bot/sol_jito_runner.mjs", "--emit-shadow-telemetry", str(book_dir)],
        env_extra={"SOL_JITO_LIVE_ARMED": "1"},
    )
    assert armed.returncode == 2
    assert not (book_dir / "shadow_replay_summary.json").exists()

    # Disarmed CLI emits canonical viewer-safe shadow_replay_summary.json
    proc = _run_node(
        ["sol_jito_bot/sol_jito_runner.mjs", "--emit-shadow-telemetry", str(book_dir)],
        env_extra={"SOL_JITO_LIVE_ARMED": "0"},
    )
    assert proc.returncode == 0, proc.stderr
    out_file = book_dir / "shadow_replay_summary.json"
    assert out_file.is_file()

    raw_text = out_file.read_text(encoding="utf-8")
    doc = json.loads(raw_text)
    assert doc["schema"] == "apex.sol_jito_bot.shadow_replay_summary.v1"
    assert doc["book_name"] == "sol_jito_bot"
    assert doc["status"] == "SHADOW_REPLAY_OK"
    assert doc["mode"] == "PAPER_SHADOW_ONLY"
    assert doc["paper_shadow_only"] is True
    assert doc["live_armed"] is False
    assert doc["live_order_capable"] is False
    assert doc["live_broadcast_capable"] is False
    assert doc["broadcasts_attempted"] == 0
    assert doc["viewer_safe"] is True
    assert doc["nextgen_alt_shredstream"]["benchmark_legacy_tx_bytes"] == 1866
    assert doc["nextgen_alt_shredstream"]["benchmark_v0_tx_bytes"] == 758
    assert doc["nextgen_alt_shredstream"]["benchmark_accepted"] is True

    # Viewer-safety: zero URLs, zero 0x addresses, zero host paths
    assert "://" not in raw_text
    assert not re.search(r"0x[0-9a-fA-F]{40}", raw_text)
    assert str(tmp_path) not in raw_text and tmp_path.as_posix() not in raw_text
    assert str(ROOT) not in raw_text and ROOT.as_posix() not in raw_text

    # Canonical SHA-256 integrity seal verifies cleanly
    body = {k: v for k, v in doc.items() if k not in ("integrity_sha256", "snapshot_sha256")}
    expected_sha = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")
    ).hexdigest()
    assert doc["integrity_sha256"] == expected_sha
    assert doc["snapshot_sha256"] == expected_sha

    # Deterministic byte-identical output for fixed nowMs
    det = _eval_node_json(
        f"""
        import fs from "node:fs";
        import path from "node:path";
        import {{ emitShadowReplayTelemetry }} from "./sol_jito_bot/sol_jito_runner.mjs";
        const d1 = {json.dumps(str(tmp_path / "det1"))};
        const d2 = {json.dumps(str(tmp_path / "det2"))};
        emitShadowReplayTelemetry({{ targetDir: d1, nowMs: 1_795_996_800_000, env: {{ SOL_JITO_LIVE_ARMED: "0" }} }});
        emitShadowReplayTelemetry({{ targetDir: d2, nowMs: 1_795_996_800_000, env: {{ SOL_JITO_LIVE_ARMED: "0" }} }});
        const s1 = fs.readFileSync(path.join(d1, "shadow_replay_summary.json"), "utf8");
        const s2 = fs.readFileSync(path.join(d2, "shadow_replay_summary.json"), "utf8");
        console.log(JSON.stringify({{ equal: s1 === s2, len: s1.length }}));
        """
    )
    assert det["equal"] is True and det["len"] > 200

    # End-to-end verification against Python paper_book_health_auditor!
    now_dt = datetime.fromtimestamp(doc["as_of_ms"] / 1000.0, tz=timezone.utc)
    audit = pbha.audit_paper_books(state_dir=paper_dir, now_utc=now_dt)
    cards = {c["book_name"]: c for c in audit["book_cards"]}
    assert "sol_jito_bot" in cards
    card = cards["sol_jito_bot"]
    assert card["is_uninitialized"] is False
    assert card["is_corrupt"] is False
    assert card["bucket"] == pbha.BUCKET_ACTIVE_LIVE_TICKING
    assert card["source_file"] == "shadow_replay_summary.json"
    assert audit["bucket_counts"][pbha.BUCKET_UNINITIALIZED_OR_CORRUPT] == 0


# ---------------------------------------------------------------------------
# 4. Runner 2: sui_mev_bot/sui_keeper.mjs (N=16 Owned Gas-Coin Pool)
# ---------------------------------------------------------------------------


def test_sui_keeper_gas_coin_pool_n16_equivocation_and_floor_integration(tmp_path: Path) -> None:
    res = _eval_node_json(
        f"""
        import * as keeper from "./sui_mev_bot/sui_keeper.mjs";
        import {{ buildDeepBookLstArbPtb }} from "./sui_mev_bot/ptb_builder.mjs";

        const env0 = {{ SUI_MEV_LIVE_ARMED: "0" }};

        // 1. N=16 concurrent dry-run batch via runner export (40.00 PTBs/s, zero double-spend)
        const batchPtbs = Array.from({{ length: 16 }}, (_, i) => ({{
          ptbId: `ptb_w42c_${{i}}`,
          requiredGasBudgetMist: 25_000_000n,
          ownedObjects: [[`owned_vault_${{i}}`, 10n]],
          sharedObjects: [[`shared_pool_${{i}}`, 100n, true]],
        }}));
        const batch = keeper.scheduleDryRunPtbWithGasPool({{ ptbs: batchPtbs, env: env0 }});

        // 2. 17th PTB rejected while all 16 coins leased
        const overflow = keeper.scheduleDryRunPtbWithGasPool({{
          ptbId: "ptb_w42c_17",
          requiredGasBudgetMist: 25_000_000n,
          gasPool: batch.gasPool,
          env: env0,
        }});

        // 3. Owned-object equivocation & shared mutable contention blocked via runner helper
        const first = keeper.scheduleDryRunPtbWithGasPool({{
          ptbId: "eq_first",
          requiredGasBudgetMist: 25_000_000n,
          ownedObjects: [["obj_owned_lock", 3n]],
          sharedObjects: [["obj_shared_mut", 7n, true]],
          env: env0,
        }});
        const equiv = keeper.scheduleDryRunPtbWithGasPool({{
          ptbId: "eq_second",
          requiredGasBudgetMist: 25_000_000n,
          ownedObjects: [["obj_owned_lock", 3n]],
          gasPool: first.gasPool,
          env: env0,
        }});
        const sharedCont = keeper.scheduleDryRunPtbWithGasPool({{
          ptbId: "eq_shared",
          requiredGasBudgetMist: 25_000_000n,
          sharedObjects: [["obj_shared_mut", 7n, true]],
          gasPool: first.gasPool,
          env: env0,
        }});

        // 4. < 1.00 SUI (1_000_000_000n MIST) pool reserve floor enforced
        const lowFloor = keeper.scheduleDryRunPtbWithGasPool({{
          ptbId: "ptb_low_floor",
          requiredGasBudgetMist: 50_000_000n,
          poolOptions: {{ coinCount: 4, balancePerCoinMist: 200_000_000n, minCoinBalanceMist: 50_000_000n }},
          env: env0,
        }});

        // 5. Armed env refused fail-closed
        let armedErr = null;
        try {{
          keeper.scheduleDryRunPtbWithGasPool({{ ptbId: "armed_ptb", env: {{ SUI_MEV_LIVE_ARMED: "1" }} }});
        }} catch (e) {{
          armedErr = e.code || e.name;
        }}

        // 6. Live createSuiKeeper dry-run tick uses gas pool & rejects underfunded pool fail-closed
        const now = 1_795_996_800_000;
        const operator = "0x" + "11".repeat(32);
        const treasury = "0x" + "22".repeat(32);
        const profitBytes = Buffer.alloc(8);
        profitBytes.writeBigUInt64LE(500n);
        const rpc = {{
          sui_getChainIdentifier: async () => "35834a8a",
          sui_getLatestCheckpointSequenceNumber: async () => "42",
          sui_getCheckpoint: async () => ({{ sequenceNumber: "42", timestampMs: String(now - 10) }}),
          sui_getReferenceGasPrice: async () => "750",
          suix_getBalance: async () => ({{ totalBalance: "2000000000", coinType: "0x2::sui::SUI" }}),
          // Wave 58: a configured operator leases REAL on-chain coin refs (never invented sui_gas_coin_NN ids)
          suix_getCoins: async () => ({{
            data: [
              {{ coinObjectId: "0x" + "c1".repeat(32), version: "101", digest: "CoinDigest101", balance: "2000000000" }},
              {{ coinObjectId: "0x" + "c2".repeat(32), version: "202", digest: "CoinDigest202", balance: "2000000000" }},
            ],
            nextCursor: null,
            hasNextPage: false,
          }}),
          sui_devInspectTransactionBlock: async () => ({{
            effects: {{ status: {{ status: "success" }}, gasUsed: {{ computationCost: "100", storageCost: "20", storageRebate: "40" }} }},
            results: [null, null, null, null, null, null, null, {{ returnValues: [[Array.from(profitBytes), "u64"]] }}],
          }}),
        }};
        const SUI = "0x2::sui::SUI";
        const LST = "0x9::lst::LST";
        const stage = (name, inputType, outputType) => ({{
          inputType, outputType,
          calls: [{{ target: `0x14::protocol::${{name}}`, args: ["$coin"] }}],
        }});
        const plan = {{
          flash: {{
            packageId: "0x5",
            pool: {{ objectId: "0x12", initialSharedVersion: "2", mutable: true }},
            baseType: SUI,
            quoteType: "0x8::usdc::USDC",
            side: "base",
            amount: "10000",
          }},
          treasury,
          minProfitUnits: "200",
          protocol: "spring_sui",
          dex: "cetus",
          direction: "discount",
          conversion: stage("unstake", LST, SUI),
          swap: stage("swap", SUI, LST),
        }};
        const cfgOk = keeper.loadSuiConfig({{ SUI_MEV_OPERATOR: operator, SUI_MEV_TREASURY: treasury, SUI_MEV_STATE_DIR: {json.dumps(str(tmp_path / "sui_ok"))} }});
        const kOk = keeper.createSuiKeeper({{
          config: cfgOk,
          rpc,
          candidates: async () => [{{ kind: "lst", plan, checkpoint: "42", oracleMs: now - 50, valuation: {{ numerator: "1", denominator: "1" }} }}],
          now: () => now,
        }});
        const tickOk = await kOk.tick();

        const underfundedPool = new keeper.SuiGasCoinPoolN16({{ offlineFixture: true, coinCount: 2, balancePerCoinMist: 400_000_000n, minCoinBalanceMist: 50_000_000n, env: env0 }});
        const cfgBad = keeper.loadSuiConfig({{ SUI_MEV_OPERATOR: operator, SUI_MEV_TREASURY: treasury, SUI_MEV_STATE_DIR: {json.dumps(str(tmp_path / "sui_bad"))} }});
        const kBad = keeper.createSuiKeeper({{
          config: cfgBad,
          rpc,
          gasPool: underfundedPool,
          candidates: async () => [{{ kind: "lst", plan, checkpoint: "42", oracleMs: now - 50, valuation: {{ numerator: "1", denominator: "1" }} }}],
          now: () => now,
        }});
        const tickBad = await kBad.tick();

        console.log(JSON.stringify({{
          batch: {{
            reservedCount: batch.reservedCount,
            distinctGasCoinsLeased: batch.distinctGasCoinsLeased,
            zeroDoubleSpendVerified: batch.zeroDoubleSpendVerified,
            pooledRate: batch.throughput.pooledMaxPtbsPerSec,
            liveArmed: batch.liveArmed,
            broadcastsAttempted: batch.broadcastsAttempted,
          }},
          overflow: {{ reserved: overflow.reserved, reasons: overflow.reasons }},
          equiv: {{ reserved: equiv.reserved, equivocationConflict: equiv.equivocationConflict, reasons: equiv.reasons }},
          sharedCont: {{ reserved: sharedCont.reserved, sharedContention: sharedCont.sharedContention, reasons: sharedCont.reasons }},
          lowFloor: {{ reserved: lowFloor.reserved, reserveFloorBreached: lowFloor.reserveFloorBreached, reasons: lowFloor.reasons }},
          armedErr,
          tickOk: {{
            profitable: tickOk.profitable,
            leasedGasCoinId: tickOk.latestQuote?.gasPoolLease?.leasedGasCoinId || null,
            activeLeasesAfterTick: tickOk.gasPoolStatus?.activeLeases,
          }},
          tickBad: {{
            profitable: tickBad.profitable,
            rejected: tickBad.rejected,
            gasPoolRejected: tickBad.gasPoolRejected || [],
          }},
        }}));
        """
    )
    assert res["batch"] == {
        "reservedCount": 16,
        "distinctGasCoinsLeased": 16,
        "zeroDoubleSpendVerified": True,
        "pooledRate": "40.00",
        "liveArmed": False,
        "broadcastsAttempted": 0,
    }
    assert res["overflow"]["reserved"] is False and "SUI_GAS_COIN_POOL_EXHAUSTED_OR_UNDERFUNDED" in res["overflow"]["reasons"]
    assert res["equiv"]["reserved"] is False and res["equiv"]["equivocationConflict"] is True
    assert "SUI_OWNED_OBJECT_EQUIVOCATION_CONFLICT" in res["equiv"]["reasons"]
    assert res["sharedCont"]["reserved"] is False and res["sharedCont"]["sharedContention"] is True
    assert res["lowFloor"]["reserved"] is False and res["lowFloor"]["reserveFloorBreached"] is True
    assert "SUI_POOL_GAS_RESERVE_BELOW_1_SUI_FLOOR" in res["lowFloor"]["reasons"]
    assert res["armedErr"] == "LIVE_ARM_FORBIDDEN"
    assert res["tickOk"]["profitable"] == 1
    assert res["tickOk"]["leasedGasCoinId"] is not None
    assert res["tickOk"]["activeLeasesAfterTick"] == 0
    assert res["tickBad"]["profitable"] == 0
    assert res["tickBad"]["rejected"] == 1
    assert "SUI_POOL_GAS_RESERVE_BELOW_1_SUI_FLOOR" in res["tickBad"]["gasPoolRejected"]


# ---------------------------------------------------------------------------
# 5. Runner 3: meme_jito_bot/meme_jito_runner.mjs (H1/H2 Shield Ahead of Snipes)
# ---------------------------------------------------------------------------


def test_meme_jito_runner_h1_h2_shield_gating_and_feed_integration(tmp_path: Path) -> None:
    res = _eval_node_json(
        f"""
        import fs from "node:fs";
        import path from "node:path";
        import * as runner from "./meme_jito_bot/meme_jito_runner.mjs";
        import {{ jsonExact }} from "./meme_jito_bot/meme_rpc_jito.mjs";

        const env0 = {{ MEME_JITO_LIVE_ARMED: "0" }};
        const nowMs = 1_800_000_000_015;
        const cleanH1 = {{
          nowMs, observedMs: nowMs - 1_000, volumeUsd: "120000", uniqueTraders: 400,
          baselineVolumePerTraderUsd: "350", circularFlowRatio: "0.02", sharedFunderRatio: "0.05",
          volumeMultiple: "1.1", holderGrowthRatio: "0.18", roundRepeatRatio: "0.04", perpListed: false,
        }};
        const cleanH2 = {{
          nowMs, observedMs: nowMs - 1_000, previousMs: nowMs - 601_000, totalSupply: "1000000000",
          prevClusterBalance: "40000000", clusterBalance: "40000000", largestWalletBalance: "10000000",
          perpListed: false, shortOpen: false,
        }};

        // 1. Clean candidate passes (< 1ms)
        const clean = runner.evaluateMemeCandidateWithH1H2Shield({{ h1: cleanH1, h2: cleanH2, env: env0 }});

        // 2. Spot wash-volume -> VETO_LONG
        const washH1 = {{
          ...cleanH1, volumeUsd: "900000", uniqueTraders: 300, baselineVolumePerTraderUsd: "500",
          circularFlowRatio: "0.38", sharedFunderRatio: "0.55", volumeMultiple: "4.2",
          holderGrowthRatio: "0.00", roundRepeatRatio: "0.58", perpListed: false,
        }};
        const veto = runner.evaluateMemeCandidateWithH1H2Shield({{ h1: washH1, h2: cleanH2, env: env0 }});

        // 3. Perp-listed fake -> SHORT_PERP_CANDIDATE
        const shortPerp = runner.evaluateMemeCandidateWithH1H2Shield({{
          h1: {{ ...cleanH1, perpListed: true, enforcementPublishedMs: nowMs - 60_000 }},
          h2: cleanH2,
          env: env0,
        }});

        // 4. NaN / missing inputs -> fail closed VETO_LONG
        const nanFail = runner.evaluateMemeCandidateWithH1H2Shield({{ h1: {{ ...cleanH1, volumeUsd: Number.NaN }}, h2: cleanH2, env: env0 }});
        const missingFail = runner.evaluateMemeCandidateWithH1H2Shield({{ h1: cleanH1, h2: {{ nowMs }}, env: env0 }});

        // 5. Armed env throws
        let armedRejected = false;
        try {{
          runner.evaluateMemeCandidateWithH1H2Shield({{ h1: cleanH1, h2: cleanH2, env: {{ MEME_JITO_LIVE_ARMED: "1" }} }});
        }} catch {{
          armedRejected = true;
        }}

        // 6. End-to-end runOnce() blocks long snipe & emits short_perp_candidate when H1/H2 fires!
        const dir = {json.dumps(str(tmp_path / "meme_feed"))};
        fs.mkdirSync(dir, {{ recursive: true }});
        const feedPath = path.join(dir, "feed.jsonl");
        const [firstSample] = runner.sampleFrames();
        const blockedFrame = {{
          ...firstSample,
          perpListed: true,
          h1H2: {{
            h1: {{ ...cleanH1, perpListed: true, enforcementPublishedMs: nowMs - 60_000 }},
            h2: cleanH2,
          }},
        }};
        fs.writeFileSync(feedPath, jsonExact(blockedFrame) + "\\n");
        const status = await runner.runOnce({{ stateDir: dir, feedPath, env: env0 }});
        const tape = fs.readFileSync(path.join(dir, "tape.jsonl"), "utf8").trim().split("\\n").map(JSON.parse);

        console.log(JSON.stringify({{
          clean: {{ ok: clean.ok, decision: clean.decision, snipeAllowed: clean.snipeAllowed, routeAction: clean.routeAction, liveArmed: clean.liveArmed, elapsedUs: clean.elapsedUs }},
          veto: {{ ok: veto.ok, decision: veto.decision, snipeAllowed: veto.snipeAllowed, routeAction: veto.routeAction }},
          shortPerp: {{ ok: shortPerp.ok, decision: shortPerp.decision, snipeAllowed: shortPerp.snipeAllowed, shortPerpCandidate: shortPerp.shortPerpCandidate, routeAction: shortPerp.routeAction }},
          nanFail: {{ ok: nanFail.ok, failClosed: nanFail.failClosed, decision: nanFail.decision, snipeAllowed: nanFail.snipeAllowed }},
          missingFail: {{ ok: missingFail.ok, failClosed: missingFail.failClosed, decision: missingFail.decision, snipeAllowed: missingFail.snipeAllowed }},
          armedRejected,
          feedStatus: {{ pendingCount: status.pendingCount, openCount: status.openCount, liveArmed: status.liveArmed }},
          feedActions: tape[0].actions.map((a) => ({{ kind: a.kind, reason: a.reason || null, decision: a.decision || null }})),
          feedH1H2: tape[0].h1h2,
        }}));
        """
    )
    assert res["clean"]["ok"] is True
    assert res["clean"]["decision"] == "CLEAN"
    assert res["clean"]["snipeAllowed"] is True
    assert res["clean"]["routeAction"] == "ALLOW_SHADOW_SNIPE"
    assert res["clean"]["liveArmed"] is False
    assert res["veto"]["decision"] == "VETO_LONG" and res["veto"]["snipeAllowed"] is False
    assert res["shortPerp"]["decision"] == "SHORT_PERP_CANDIDATE"
    assert res["shortPerp"]["snipeAllowed"] is False and res["shortPerp"]["shortPerpCandidate"] is True
    assert res["shortPerp"]["routeAction"] == "ROUTE_SHORT_PERP_SHADOW"
    assert res["nanFail"] == {"ok": False, "failClosed": True, "decision": "VETO_LONG", "snipeAllowed": False}
    assert res["missingFail"] == {"ok": False, "failClosed": True, "decision": "VETO_LONG", "snipeAllowed": False}
    assert res["armedRejected"] is True
    assert res["feedStatus"] == {"pendingCount": 0, "openCount": 0, "liveArmed": False}
    assert res["feedH1H2"]["decision"] == "SHORT_PERP_CANDIDATE"
    action_kinds = {a["kind"] for a in res["feedActions"]}
    assert "entry_blocked" in action_kinds
    assert "short_perp_candidate" in action_kinds
    assert "entry_intent" not in action_kinds


# ---------------------------------------------------------------------------
# 6. Runner 4: hypercore_evm_arb/hypercore_arb_runner.mjs (CoreWriter Async Buffer)
# ---------------------------------------------------------------------------


def test_hypercore_arb_runner_corewriter_async_buffer_integration(tmp_path: Path) -> None:
    sample_dir = tmp_path / "hc_sample"
    res = _eval_node_json(
        f"""
        import fs from "node:fs";
        import path from "node:path";
        import * as runner from "./hypercore_evm_arb/hypercore_arb_runner.mjs";

        const env0 = {{ HYPERCORE_ARB_LIVE_ARMED: "0" }};
        const base = {{
          asset: "HYPE",
          direction: "DISCOUNT",
          settlementMode: "COREWRITER_HEDGED_RESIDUAL",
          evmBlockLatencyMs: 1_000,
          coreSettlementBlocks: 5,
          coreBlockLatencyMs: 200,
          bridgeQueueDelayMs: 3_000,
          sigma1dBp: 500n,
          zScale100: 300n,
          extraJumpCushionBp: 2n,
          flashPrincipalUsdMicro: 50_000_000_000n,
          flashFeeUsdMicro: 0n,
          atomicEvmRepaymentUsdMicro: 50_000_000_000n,
          residualNotionalUsdMicro: 10_000_000_000n,
          grossEdgeUsdMicro: 120_000_000n,
          minNetProfitUsdMicro: 5_000_000n,
          safetyMarginUsdMicro: 2_000_000n,
          estimatedGasUnits: 640_000n,
          gasPriceWei: 100_000_000n,
          hypeUsdMicro: 25_000_000n,
          hypeGasReserveWei: 2_000_000_000_000_000_000n,
          env: env0,
        }};

        const good = runner.evaluateDislocationWithCoreWriterBuffer(base);
        const atomicRefused = runner.evaluateDislocationWithCoreWriterBuffer({{ ...base, assumeAtomicSettlement: true }});
        const singleTxRefused = runner.evaluateDislocationWithCoreWriterBuffer({{ ...base, requireSingleTxAtomic: true }});
        const repayCoreRefused = runner.evaluateDislocationWithCoreWriterBuffer({{ ...base, repaysFlashViaCoreWriter: true }});
        const gasCapRefused = runner.evaluateDislocationWithCoreWriterBuffer({{ ...base, estimatedGasUnits: 2_800_000n }});
        const hypeFloorRefused = runner.evaluateDislocationWithCoreWriterBuffer({{ ...base, hypeGasReserveWei: 400_000_000_000_000_000n }});
        const slowDelayRefused = runner.evaluateDislocationWithCoreWriterBuffer({{ ...base, corewriterDelayMsOverride: 15_000 }});

        let armedErr = null;
        try {{
          runner.evaluateDislocationWithCoreWriterBuffer({{ ...base, env: {{ HYPERCORE_ARB_LIVE_ARMED: "1" }} }});
        }} catch (e) {{
          armedErr = e.code || e.name;
        }}

        // Full offline --sample run populates scanner.coreWriterAsyncBuffer for Track 2 dislocations
        const exitCode = await runner.main(["--sample", "--state-dir", {json.dumps(str(sample_dir))}], {{
          env: env0,
          loadDotenv: false,
          stdout: {{ write() {{}} }},
        }});
        const statusDoc = JSON.parse(fs.readFileSync(path.join({json.dumps(str(sample_dir))}, "keeper_status.sample.json"), "utf8"));

        console.log(JSON.stringify({{
          good: {{
            accepted: good.accepted,
            runnerWired: good.runnerWired,
            settlementMode: good.corewriterSettlementMode,
            singleTxAtomic: good.corewriterSingleTxAtomic,
            repaysFlash: good.corewriterRepaysFlash,
            adverseMoveBufferBp: good.adverseMoveBufferBp.toString(),
            liveArmed: good.liveArmed,
            broadcastCapable: good.broadcastCapable,
          }},
          atomicRefused: {{ accepted: atomicRefused.accepted, reasons: atomicRefused.reasons }},
          singleTxRefused: {{ accepted: singleTxRefused.accepted, reasons: singleTxRefused.reasons }},
          repayCoreRefused: {{ accepted: repayCoreRefused.accepted, reasons: repayCoreRefused.reasons }},
          gasCapRefused: {{ accepted: gasCapRefused.accepted, reasons: gasCapRefused.reasons }},
          hypeFloorRefused: {{ accepted: hypeFloorRefused.accepted, reasons: hypeFloorRefused.reasons }},
          slowDelayRefused: {{ accepted: slowDelayRefused.accepted, reasons: slowDelayRefused.reasons }},
          armedErr,
          sampleExitCode: exitCode,
          sampleCoreWriter: statusDoc.scanner.coreWriterAsyncBuffer,
        }}));
        """
    )
    assert res["good"] == {
        "accepted": True,
        "runnerWired": True,
        "settlementMode": "ASYNCHRONOUS",
        "singleTxAtomic": False,
        "repaysFlash": False,
        "adverseMoveBufferBp": "14",
        "liveArmed": False,
        "broadcastCapable": False,
    }
    for key in ("atomicRefused", "singleTxRefused", "repayCoreRefused"):
        assert res[key]["accepted"] is False
        assert "COREWRITER_NON_ATOMIC_INSTANT_SETTLEMENT_REFUSED" in res[key]["reasons"]
    assert res["gasCapRefused"]["accepted"] is False
    assert "HYPEREVM_SMALL_BLOCK_2_7M_GAS_CAP_EXCEEDED" in res["gasCapRefused"]["reasons"]
    assert res["hypeFloorRefused"]["accepted"] is False
    assert "HYPE_GAS_RESERVE_BELOW_FLOOR" in res["hypeFloorRefused"]["reasons"]
    assert res["slowDelayRefused"]["accepted"] is False
    assert "COREWRITER_DELAY_ABOVE_10S_MAX" in res["slowDelayRefused"]["reasons"]
    assert res["armedErr"] == "LIVE_ARMED_REFUSED"

    assert res["sampleExitCode"] == 0
    assert res["sampleCoreWriter"]["settlementMode"] == "ASYNCHRONOUS"
    assert res["sampleCoreWriter"]["singleTxAtomic"] is False
    assert res["sampleCoreWriter"]["evaluatedCount"] >= 2


# ---------------------------------------------------------------------------
# 7. Runner 5: keepers_evm/keeper_runner.mjs (Flashblocks / Timeboost / 4-Builder)
# ---------------------------------------------------------------------------


def test_keeper_runner_flashblocks_timeboost_and_4builder_revm_integration() -> None:
    res = _eval_node_json(
        """
        import * as runner from "./keepers_evm/keeper_runner.mjs";

        const env0 = { KEEPER_LIVE_ARMED: "0" };
        const nowMs = 1_795_996_800_000;
        const revmGood = {
          simEngine: "local_revm",
          simReverted: false,
          simulatedGasUsed: 260_000n,
          gasSafetyCeiling: 500_000n,
          gasPriceWei: 15_000_000_000n,
          builderTipWei: 4_000_000_000_000_000n,
          grossProfitWei: 25_000_000_000_000_000n,
          flashLoanFeeWei: 1_000_000_000_000_000n,
          safetyMarginWei: 1_000_000_000_000_000n,
          expectedOutAmount: 1_000_000_000n,
          simulatedOutAmount: 999_500_000n,
          minOutAmount: 995_000_000n,
          simStateBlock: 22_000_100,
          headBlock: 22_000_100,
          simTsMs: nowMs - 40,
          nowMs,
        };

        const ethFanout = runner.planKeeperBundleWithNextgenRouter({
          chain: "ethereum",
          revm: revmGood,
          expectedNetProfitWei: 20_000_000_000_000_000n,
          estimatedGasUnits: 260_000n,
          env: env0,
        });
        const baseOk = runner.planKeeperBundleWithNextgenRouter({
          chain: "base",
          revm: revmGood,
          expectedNetProfitWei: 8_000_000_000_000_000n,
          estimatedGasUnits: 260_000n,
          flashblocksElapsedMs: 55,
          rpcRttMs: 18,
          env: env0,
        });
        const baseLate = runner.planKeeperBundleWithNextgenRouter({
          chain: "base",
          revm: revmGood,
          expectedNetProfitWei: 8_000_000_000_000_000n,
          estimatedGasUnits: 260_000n,
          flashblocksElapsedMs: 185,
          rpcRttMs: 30,
          env: env0,
        });
        const arbExpress = runner.planKeeperBundleWithNextgenRouter({
          chain: "arbitrum",
          revm: revmGood,
          expectedNetProfitWei: 12_000_000_000_000_000n,
          expressLaneBidWei: 3_000_000_000_000_000n,
          maxBidShareBp: 3_500n,
          env: env0,
        });
        const arbNegEv = runner.planKeeperBundleWithNextgenRouter({
          chain: "arbitrum",
          revm: revmGood,
          expectedNetProfitWei: 12_000_000_000_000_000n,
          expressLaneBidWei: 11_000_000_000_000_000n,
          maxBidShareBp: 3_500n,
          env: env0,
        });
        const noRevm = runner.planKeeperBundleWithNextgenRouter({
          chain: "ethereum",
          expectedNetProfitWei: 20_000_000_000_000_000n,
          estimatedGasUnits: 260_000n,
          env: env0,
        });
        const revertedRevm = runner.planKeeperBundleWithNextgenRouter({
          chain: "ethereum",
          revm: { ...revmGood, simReverted: true, simRevertReason: "INSUFFICIENT_OUT" },
          expectedNetProfitWei: 20_000_000_000_000_000n,
          estimatedGasUnits: 260_000n,
          env: env0,
        });
        const sandwichBlocked = runner.planKeeperBundleWithNextgenRouter({
          chain: "ethereum",
          revm: revmGood,
          opportunityKind: "retail_sandwich",
          expectedNetProfitWei: 20_000_000_000_000_000n,
          estimatedGasUnits: 260_000n,
          env: env0,
        });

        let armedErr = null;
        try {
          runner.planKeeperBundleWithNextgenRouter({
            chain: "ethereum",
            revm: revmGood,
            expectedNetProfitWei: 20_000_000_000_000_000n,
            env: { KEEPER_LIVE_ARMED: "1" },
          });
        } catch (e) {
          armedErr = e.code || e.name;
        }

        console.log(JSON.stringify({
          ethFanout: {
            accepted: ethFanout.accepted,
            builders: ethFanout.routePlan.selectedBuilders,
            publicMempoolAllowed: ethFanout.publicMempoolAllowed,
            revmGateVerified: ethFanout.revmGateVerified,
            liveArmed: ethFanout.liveArmed,
            broadcastsAttempted: ethFanout.broadcastsAttempted,
          },
          baseOk: {
            accepted: baseOk.accepted,
            inclusionPath: baseOk.inclusionPath,
            latencyReductionMs: baseOk.routePlan.latencyReductionMs,
          },
          baseLate: { accepted: baseLate.accepted, reasons: baseLate.reasons },
          arbExpress: { accepted: arbExpress.accepted, inclusionPath: arbExpress.inclusionPath },
          arbNegEv: {
            accepted: arbNegEv.accepted,
            negativeEvRefused: arbNegEv.routePlan.negativeEvRefused,
            reasons: arbNegEv.reasons,
          },
          noRevm: { accepted: noRevm.accepted, reasons: noRevm.reasons },
          revertedRevm: { accepted: revertedRevm.accepted, reasons: revertedRevm.reasons },
          sandwichBlocked: { accepted: sandwichBlocked.accepted, reasons: sandwichBlocked.reasons },
          armedErr,
        }));
        """
    )
    assert res["ethFanout"] == {
        "accepted": True,
        "builders": ["Flashbots", "Titan", "Beaver", "rsync"],
        "publicMempoolAllowed": False,
        "revmGateVerified": True,
        "liveArmed": False,
        "broadcastsAttempted": 0,
    }
    assert res["baseOk"] == {
        "accepted": True,
        "inclusionPath": "BASE_200MS_FLASHBLOCKS",
        "latencyReductionMs": 1800,
    }
    assert res["baseLate"]["accepted"] is False and "BASE_FLASHBLOCKS_200MS_WINDOW_MISSED" in res["baseLate"]["reasons"]
    assert res["arbExpress"] == {"accepted": True, "inclusionPath": "ARBITRUM_TIMEBOOST_EXPRESS_LANE"}
    assert res["arbNegEv"]["accepted"] is False and res["arbNegEv"]["negativeEvRefused"] is True
    assert "TIMEBOOST_NEGATIVE_EV_BID_REFUSED" in res["arbNegEv"]["reasons"]
    assert res["noRevm"]["accepted"] is False and "REVM_PREGATE_REQUIRED_OR_FAILED" in res["noRevm"]["reasons"]
    assert res["revertedRevm"]["accepted"] is False and "REVM_SIMULATION_REVERTED" in res["revertedRevm"]["reasons"]
    assert res["sandwichBlocked"]["accepted"] is False and "SANDWICH_OR_FORBIDDEN_EDGE_BLOCKED" in res["sandwichBlocked"]["reasons"]
    assert res["armedErr"] == "LIVE_ARMED_REFUSED"


# ---------------------------------------------------------------------------
# 8. Runner 6: deploy/fleet_supervisor.mjs (Multi-Region VPS Readiness Audit)
# ---------------------------------------------------------------------------


def test_fleet_supervisor_multiregion_vps_readiness_audit_integration() -> None:
    res = _eval_node_json(
        """
        import * as sup from "./deploy/fleet_supervisor.mjs";

        const clean = await sup.auditFleetNextgenReadiness({ env: {} });
        const badBind = await sup.auditFleetNextgenReadiness({
          env: {},
          regionOverrides: { tokyo_hl_hyperevm: { bindAddress: "0.0.0.0" } },
        });
        const badExtraBind = await sup.auditFleetNextgenReadiness({
          env: {},
          bindAddresses: ["127.0.0.1", "8.8.8.8"],
        });
        const badFirewall = await sup.auditFleetNextgenReadiness({
          env: {},
          firewallPolicy: {
            defaultInboundPolicy: "DENY",
            allowPublicSsh: true,
            inboundRules: [{ interface: "eth0", sourceCidr: "0.0.0.0/0", port: 22, proto: "tcp", action: "ALLOW" }],
          },
        });
        const badFleetArm = await sup.auditFleetNextgenReadiness({ env: { APEX_FLEET_LIVE_ARMED: "1" } });
        const badBotArm = await sup.auditFleetNextgenReadiness({ env: { SOL_JITO_LIVE_ARMED: "1" } });

        console.log(JSON.stringify({
          clean: {
            ok: clean.ok,
            runnerWired: clean.runnerWired,
            liveArmed: clean.liveArmed,
            liveBroadcastCapable: clean.liveBroadcastCapable,
            allBotsDisarmedVerified: clean.allBotsDisarmedVerified,
            tailscaleOnlyVerified: clean.tailscaleOnlyVerified,
            manifestSealVerified: clean.manifestSealVerified,
            totalLaneABots: clean.totalLaneABots,
            tokyoRegion: clean.regions.tokyo_hl_hyperevm.cloudRegion,
            frankfurtRegion: clean.regions.frankfurt_solana_evm_sui.cloudRegion,
            planSha256Len: clean.planSha256.length,
            launchRegions: clean.launchRegions,
            serializedHasHostPath: JSON.stringify(clean).includes(process.cwd()),
          },
          badBind: { ok: badBind.ok, tailscaleOnlyVerified: badBind.tailscaleOnlyVerified, violations: badBind.violations },
          badExtraBind: { ok: badExtraBind.ok, tailscaleOnlyVerified: badExtraBind.tailscaleOnlyVerified, violations: badExtraBind.violations },
          badFirewall: { ok: badFirewall.ok, tailscaleOnlyVerified: badFirewall.tailscaleOnlyVerified, violations: badFirewall.violations },
          badFleetArm: { ok: badFleetArm.ok, allBotsDisarmedVerified: badFleetArm.allBotsDisarmedVerified, violations: badFleetArm.violations },
          badBotArm: { ok: badBotArm.ok, allBotsDisarmedVerified: badBotArm.allBotsDisarmedVerified, violations: badBotArm.violations },
        }));
        """
    )
    assert res["clean"] == {
        "ok": True,
        "runnerWired": True,
        "liveArmed": False,
        "liveBroadcastCapable": False,
        "allBotsDisarmedVerified": True,
        "tailscaleOnlyVerified": True,
        "manifestSealVerified": True,
        "totalLaneABots": 10,
        "tokyoRegion": "ap-northeast-1",
        "frankfurtRegion": "eu-central-1",
        "planSha256Len": 64,
        "launchRegions": ["tokyo_hl_hyperevm", "frankfurt_solana_evm_sui"],
        "serializedHasHostPath": False,
    }
    assert res["badBind"]["ok"] is False and res["badBind"]["tailscaleOnlyVerified"] is False
    assert any("WILDCARD_BIND_FORBIDDEN" in v for v in res["badBind"]["violations"])
    assert res["badExtraBind"]["ok"] is False and res["badExtraBind"]["tailscaleOnlyVerified"] is False
    assert any("PUBLIC_OR_NON_TAILSCALE_BIND_FORBIDDEN" in v for v in res["badExtraBind"]["violations"])
    assert res["badFirewall"]["ok"] is False and res["badFirewall"]["tailscaleOnlyVerified"] is False
    assert "PUBLIC_SSH_MUST_BE_DISABLED" in res["badFirewall"]["violations"]
    assert res["badFleetArm"]["ok"] is False and res["badFleetArm"]["allBotsDisarmedVerified"] is False
    assert res["badBotArm"]["ok"] is False and res["badBotArm"]["allBotsDisarmedVerified"] is False
