"""Wave 41-C — Next-Gen Zero-Cap Node.js Hot-Path Upgrades Across the 10-Bot Fleet
+ Multi-Region VPS Orchestrator (Pure Lane A).

Verifies all 6 new standalone dependency-free Node.js hot-path modules, their integration
into `deploy/soak_all_bots.mjs`, strict BigInt / exact integer arithmetic, fail-closed
edge cases, `< 1 ms` H1/H2 latency, and Pure Lane A disarmed (`LIVE_ARMED=0`) invariants.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")

NEW_MODULES = (
    "sol_jito_bot/alt_shredstream_adapter.mjs",
    "sui_mev_bot/gas_coin_pool_n16.mjs",
    "meme_jito_bot/h1_h2_wash_bundler_shield.mjs",
    "hypercore_evm_arb/corewriter_async_buffer.mjs",
    "keepers_evm/flashblocks_timeboost_router.mjs",
    "deploy/multiregion_vps_orchestrator.mjs",
)

ALL_WAVE41C_MJS = (*NEW_MODULES, "deploy/soak_all_bots.mjs")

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


def _run_node(args: list[str], *, env_extra: dict[str, str] | None = None, timeout: int = 120) -> subprocess.CompletedProcess[str]:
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
# 1. Syntax, Zero External Dependencies & Soak Harness Integration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel_path", ALL_WAVE41C_MJS)
def test_node_syntax_check_all_7_mjs(rel_path: str) -> None:
    target = ROOT / rel_path
    assert target.is_file(), f"missing {rel_path}"
    proc = _run_node(["--check", str(target)])
    assert proc.returncode == 0, f"node --check failed on {rel_path}: {proc.stderr}"


@pytest.mark.parametrize("rel_path", NEW_MODULES)
def test_zero_external_dependencies_and_self_check_pass(rel_path: str) -> None:
    text = (ROOT / rel_path).read_text(encoding="utf-8")
    for spec in _STATIC_IMPORT_RE.findall(text):
        assert spec.startswith(("node:", "./", "../")), f"{rel_path} has disallowed external import {spec!r}"
    # No live signing or broadcast methods in any new module
    for forbidden in ("eth_sendRawTransaction", "sendBundle(", "sendTransaction(", "signTransaction("):
        assert forbidden not in text, f"{rel_path} mentions forbidden live call {forbidden!r}"

    proc = _run_node([rel_path, "--self-check", "--json"])
    assert proc.returncode == 0, f"--self-check failed for {rel_path}: {proc.stderr}\n{proc.stdout}"
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["live_armed"] is False
    assert data["live_broadcast_capable"] is False
    assert data["checks_total"] > 0
    assert data["checks_passed"] == data["checks_total"]
    assert data["checks_failed"] == 0


def test_soak_all_bots_default_and_run_tests_pass_100_pct() -> None:
    # Default static + Wave 41-C next-gen soak (deterministic across repeated runs)
    p1 = _run_node(["deploy/soak_all_bots.mjs", "--json"])
    assert p1.returncode == 0, p1.stderr
    p2 = _run_node(["deploy/soak_all_bots.mjs", "--json"])
    assert p2.returncode == 0, p2.stderr
    assert p1.stdout == p2.stdout, "soak JSON report must be byte-identical across runs"

    doc = json.loads(p1.stdout)
    assert doc["verdict"] == "PASS"
    assert doc["summary"]["bots"] == 10
    assert doc["summary"]["static_pass"] == 10
    assert doc["nextgen_hotpath"]["ok"] is True
    assert doc["nextgen_hotpath"]["modules_total"] >= 6
    assert doc["nextgen_hotpath"]["modules_pass"] == doc["nextgen_hotpath"]["modules_total"]
    assert doc["nextgen_hotpath"]["modules_fail"] == 0
    assert doc["nextgen_hotpath"]["checks_total"] >= 35
    assert doc["nextgen_hotpath"]["checks_pass"] == doc["nextgen_hotpath"]["checks_total"]
    assert doc["nextgen_hotpath"]["checks_fail"] == 0
    w41c_mods = {m["file"]: m for m in doc["nextgen_hotpath"]["modules"]}
    for rel in NEW_MODULES:
        assert rel in w41c_mods and w41c_mods[rel]["ok"] is True

    # Full --run-tests soak preserves all 468/468 original bot tests AND all next-gen modules
    full = _run_node(["deploy/soak_all_bots.mjs", "--run-tests", "--json"], timeout=240)
    assert full.returncode == 0, f"soak --run-tests failed:\n{full.stderr}\n{full.stdout[-1000:]}"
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
    assert full_doc["nextgen_hotpath"]["ok"] is True
    assert full_doc["nextgen_hotpath"]["modules_pass"] == full_doc["nextgen_hotpath"]["modules_total"]
    assert full_doc["nextgen_hotpath"]["modules_pass"] >= 6


def test_existing_soak_unit_suite_remains_100_pct_green() -> None:
    proc = _run_node(["--test", "deploy/test/soak_all_bots.test.mjs"], timeout=180)
    assert proc.returncode == 0, f"existing soak_all_bots.test.mjs regressed:\n{proc.stdout[-1200:]}\n{proc.stderr}"


# ---------------------------------------------------------------------------
# 2. Module 1: sol_jito_bot/alt_shredstream_adapter.mjs
# ---------------------------------------------------------------------------


def test_solana_alt_compression_mtu_jito_tip_and_shredstream_edge_cases() -> None:
    res = _eval_node_json(
        """
        import * as mod from "./sol_jito_bot/alt_shredstream_adapter.mjs";

        // 1. Exact Wave 37 Kamino 5-hop benchmark: 1,866 B -> 758 B
        const bench = mod.packSolanaV0AltTransaction({
          instructions: mod.BENCHMARK_5HOP_KAMINO_INSTRUCTIONS,
          altTables: mod.BENCHMARK_5HOP_KAMINO_ALTS,
          env: { SOL_JITO_LIVE_ARMED: "0" },
        });

        // 2. 50-account multi-hop route compressed under 1,232 B MTU
        const accounts50 = Array.from({ length: 44 }, (_, i) => `pool_acct_${i}`);
        const ix50 = [
          { programId: "prog_kamino_klend", accounts: [["fee_payer_signer", true, true], ...accounts50.slice(0, 11).map((a) => [a, false, true])], dataBytes: 24 },
          { programId: "prog_raydium_clmm", accounts: [["fee_payer_signer", true, true], ...accounts50.slice(11, 22).map((a) => [a, false, true])], dataBytes: 32 },
          { programId: "prog_orca_whirlpool", accounts: [["fee_payer_signer", true, true], ...accounts50.slice(22, 33).map((a) => [a, false, true])], dataBytes: 32 },
          { programId: "prog_meteora_dlmm", accounts: [["fee_payer_signer", true, true], ...accounts50.slice(33, 44).map((a) => [a, false, true])], dataBytes: 32 },
          { programId: "prog_phoenix_clob", accounts: [["fee_payer_signer", true, true], ["pool_acct_0", false, true], ["pool_acct_43", false, false]], dataBytes: 24 },
        ];
        const pack50 = mod.packSolanaV0AltTransaction({
          instructions: ix50,
          altTables: { alt_a: accounts50.slice(0, 22), alt_b: accounts50.slice(22, 44) },
          env: { SOL_JITO_LIVE_ARMED: "0" },
        });
        const pack50NoAlt = mod.packSolanaV0AltTransaction({
          instructions: ix50,
          altTables: {},
          env: { SOL_JITO_LIVE_ARMED: "0" },
        });

        // 3. > 64 account locks rejected fail-closed
        const accts65 = Array.from({ length: 65 }, (_, i) => [`acct_lock_${i}`, false, true]);
        const lockOverflow = mod.packSolanaV0AltTransaction({
          instructions: [{ programId: "prog_raydium_clmm", accounts: accts65, dataBytes: 16 }],
          altTables: { alt_all: accts65.map(([a]) => a) },
          env: { SOL_JITO_LIVE_ARMED: "0" },
        });

        // 4. Jito tip floor (< 1,000n) & ceiling (>= share cap) in exact BigInt
        const lowTip = mod.validateJitoTipBounds({ grossEvLamports: 200_000n, proposedTipLamports: 500n });
        const highTip = mod.validateJitoTipBounds({ grossEvLamports: 200_000n, baseFeeLamports: 5_000n, priorityFeeLamports: 15_000n, proposedTipLamports: 90_000n, maxTipShareBp: 5_000n });
        const okTip = mod.validateJitoTipBounds({ grossEvLamports: 200_000n, baseFeeLamports: 5_000n, priorityFeeLamports: 15_000n, proposedTipLamports: 89_999n, maxTipShareBp: 5_000n });

        // 5. ShredStream + SWQoS routing: non-Jito leader & missed 20ms BAM window & sandwich refused
        const nonJito = mod.scoreShredstreamSwqosRouting({
          routeId: "r_non_jito", venues: ["raydium_clmm"], grossEvLamports: 300_000n, leaderIsJito: false, env: { SOL_JITO_LIVE_ARMED: "0" },
        });
        const lateBam = mod.scoreShredstreamSwqosRouting({
          routeId: "r_late_bam", venues: ["raydium_clmm"], grossEvLamports: 300_000n, bamElapsedMs: 25, env: { SOL_JITO_LIVE_ARMED: "0" },
        });
        const sandwich = mod.scoreShredstreamSwqosRouting({
          routeId: "r_sand", venues: ["raydium_clmm"], grossEvLamports: 300_000n, opportunityKind: "retail_sandwich", env: { SOL_JITO_LIVE_ARMED: "0" },
        });

        // 6. Armed env throws LiveArmViolationError
        let armedErrCode = null;
        try {
          mod.scoreShredstreamSwqosRouting({
            routeId: "r_armed", venues: ["raydium_clmm"], grossEvLamports: 300_000n, env: { SOL_JITO_LIVE_ARMED: "1" },
          });
        } catch (e) {
          armedErrCode = e.code;
        }

        console.log(JSON.stringify({
          bench: { accepted: bench.accepted, legacy: bench.legacyTxBytes, v0: bench.v0TxBytes, saved: bench.bytesSaved, fitsMtu: bench.fitsMtu, legacyFitsMtu: bench.legacyFitsMtu },
          pack50: { accepted: pack50.accepted, totalAccts: pack50.totalUniqueAccounts, legacy: pack50.legacyTxBytes, v0: pack50.v0TxBytes, fitsMtu: pack50.fitsMtu, legacyFitsMtu: pack50.legacyFitsMtu },
          pack50NoAlt: { accepted: pack50NoAlt.accepted, reasons: pack50NoAlt.reasons },
          lockOverflow: { accepted: lockOverflow.accepted, reasons: lockOverflow.reasons },
          lowTip: { ok: lowTip.ok, reasons: lowTip.reasons },
          highTip: { ok: highTip.ok, reasons: highTip.reasons },
          okTip: { ok: okTip.ok, planned: okTip.plannedTipLamports.toString(), net: okTip.netEvLamports.toString() },
          nonJito: { accepted: nonJito.accepted, reasons: nonJito.reasons },
          lateBam: { accepted: lateBam.accepted, reasons: lateBam.reasons },
          sandwich: { accepted: sandwich.accepted, reasons: sandwich.reasons },
          armedErrCode,
        }));
        """
    )
    assert res["bench"] == {
        "accepted": True,
        "legacy": 1866,
        "v0": 758,
        "saved": 1108,
        "fitsMtu": True,
        "legacyFitsMtu": False,
    }
    assert res["pack50"]["accepted"] is True
    assert res["pack50"]["totalAccts"] == 50
    assert res["pack50"]["legacy"] > 1866
    assert res["pack50"]["v0"] <= 1232
    assert res["pack50"]["fitsMtu"] is True and res["pack50"]["legacyFitsMtu"] is False
    assert res["pack50NoAlt"]["accepted"] is False
    assert "SOLANA_MTU_1232_EXCEEDED" in res["pack50NoAlt"]["reasons"]
    assert res["lockOverflow"]["accepted"] is False
    assert "SOLANA_ACCOUNT_LOCK_LIMIT_64_EXCEEDED" in res["lockOverflow"]["reasons"]
    assert res["lowTip"]["ok"] is False and "TIP_BELOW_JITO_MIN_LAMPORTS" in res["lowTip"]["reasons"]
    assert res["highTip"]["ok"] is False and "TIP_EXCEEDS_MAX_EV_SHARE" in res["highTip"]["reasons"]
    assert res["okTip"]["ok"] is True and res["okTip"]["planned"] == "89999" and res["okTip"]["net"] == "90001"
    assert res["nonJito"]["accepted"] is False and "NON_JITO_OR_UNVERIFIED_LEADER_REFUSED" in res["nonJito"]["reasons"]
    assert res["lateBam"]["accepted"] is False and "JITO_BAM_20MS_WINDOW_MISSED" in res["lateBam"]["reasons"]
    assert res["sandwich"]["accepted"] is False and "SANDWICH_OR_FORBIDDEN_EDGE_BLOCKED" in res["sandwich"]["reasons"]
    assert res["armedErrCode"] == "LIVE_ARM_FORBIDDEN"


# ---------------------------------------------------------------------------
# 3. Module 2: sui_mev_bot/gas_coin_pool_n16.mjs
# ---------------------------------------------------------------------------


def test_sui_n16_gas_coin_pool_equivocation_and_one_sui_floor() -> None:
    res = _eval_node_json(
        """
        import * as mod from "./sui_mev_bot/gas_coin_pool_n16.mjs";

        const tp400 = mod.computeConcurrentPtbThroughput({ poolSizeN: 16, finalityLatencyMs: 400 });
        const tp200 = mod.computeConcurrentPtbThroughput({ poolSizeN: 16, finalityLatencyMs: 200 });

        // Pool starts with 16 x 0.5 SUI = 8.00 SUI (>= 1.00 SUI floor)
        // Wave 58: synthetic gas-coin ids only in explicit offline fixture mode
        const pool = new mod.SuiGasCoinPoolN16({ offlineFixture: true, env: { SUI_MEV_LIVE_ARMED: "0" } });
        const r1 = pool.reservePtb({
          ptbId: "ptb_1",
          requiredGasBudgetMist: 50_000_000n,
          ownedObjects: [["obj_vault_a", 5n]],
          sharedObjects: [["pool_deepbook", 10n, true]],
          env: { SUI_MEV_LIVE_ARMED: "0" },
        });
        // Equivocation collision on obj_vault_a
        const eq = pool.reservePtb({
          ptbId: "ptb_2_equiv",
          requiredGasBudgetMist: 50_000_000n,
          ownedObjects: [["obj_vault_a", 5n]],
          env: { SUI_MEV_LIVE_ARMED: "0" },
        });
        // Shared mutable contention on pool_deepbook
        const sharedConflict = pool.reservePtb({
          ptbId: "ptb_3_shared",
          requiredGasBudgetMist: 50_000_000n,
          sharedObjects: [["pool_deepbook", 10n, true]],
          env: { SUI_MEV_LIVE_ARMED: "0" },
        });
        // Manual inclusion of managed gas coin in ownedObjects
        const manualCoin = pool.reservePtb({
          ptbId: "ptb_4_gas_owned",
          requiredGasBudgetMist: 50_000_000n,
          ownedObjects: [[r1.leasedGasCoinId, 1n]],
          env: { SUI_MEV_LIVE_ARMED: "0" },
        });
        // Release ptb_1 -> bumps version of obj_vault_a to 6n -> old version 5n blocked, new version 6n succeeds
        // Wave 58: new versions come strictly from the tx effects (never old + 1)
        const rel = pool.releasePtb({
          ptbId: "ptb_1",
          gasSpentMist: 7_500_000n,
          settled: true,
          effects: {
            gasObject: { reference: { objectId: r1.leasedGasCoinId, version: "2", digest: "fx" } },
            mutated: [{ reference: { objectId: "obj_vault_a", version: "6", digest: "fy" } }],
          },
          env: { SUI_MEV_LIVE_ARMED: "0" },
        });
        const stale = pool.reservePtb({ ptbId: "ptb_5_stale", requiredGasBudgetMist: 50_000_000n, ownedObjects: [["obj_vault_a", 5n]], env: { SUI_MEV_LIVE_ARMED: "0" } });
        const fresh = pool.reservePtb({ ptbId: "ptb_6_fresh", requiredGasBudgetMist: 50_000_000n, ownedObjects: [["obj_vault_a", 6n]], env: { SUI_MEV_LIVE_ARMED: "0" } });

        // 1.00 SUI floor guard: pool with 1.02 SUI cannot reserve 0.05 SUI (would dip below 1.00 SUI floor)
        const tightPool = new mod.SuiGasCoinPoolN16({
          offlineFixture: true,
          coinCount: 2,
          balancePerCoinMist: 510_000_000n, // 1.02 SUI total
          minCoinBalanceMist: 10_000_000n,
          env: { SUI_MEV_LIVE_ARMED: "0" },
        });
        const belowFloor = tightPool.reservePtb({ ptbId: "ptb_floor_breach", requiredGasBudgetMist: 50_000_000n, env: { SUI_MEV_LIVE_ARMED: "0" } });
        const withinFloor = tightPool.reservePtb({ ptbId: "ptb_floor_ok", requiredGasBudgetMist: 20_000_000n, env: { SUI_MEV_LIVE_ARMED: "0" } });

        // Cannot construct pool with minPoolReserveMist < 1.00 SUI
        let floorOverrideBlocked = false;
        try {
          new mod.SuiGasCoinPoolN16({ offlineFixture: true, minPoolReserveMist: 500_000_000n, env: { SUI_MEV_LIVE_ARMED: "0" } });
        } catch (e) {
          floorOverrideBlocked = e.code === "INVALID_MIST";
        }

        console.log(JSON.stringify({
          tp400, tp200,
          r1Ok: r1.reserved,
          eq: { reserved: eq.reserved, equiv: eq.equivocationConflict, reasons: eq.reasons },
          sharedConflict: { reserved: sharedConflict.reserved, cont: sharedConflict.sharedContention, reasons: sharedConflict.reasons },
          manualCoin: { reserved: manualCoin.reserved, reasons: manualCoin.reasons },
          rel: { released: rel.released, newVer: rel.newCoinVersion.toString(), newBal: rel.newCoinBalanceMist.toString() },
          stale: { reserved: stale.reserved, reasons: stale.reasons },
          fresh: { reserved: fresh.reserved },
          belowFloor: { reserved: belowFloor.reserved, breach: belowFloor.reserveFloorBreached, reasons: belowFloor.reasons },
          withinFloor: { reserved: withinFloor.reserved },
          floorOverrideBlocked,
        }));
        """
    )
    assert res["tp400"]["pooledMaxPtbsPerSec"] == "40.00"
    assert res["tp200"]["pooledMaxPtbsPerSec"] == "80.00"
    assert res["r1Ok"] is True
    assert res["eq"]["reserved"] is False and res["eq"]["equiv"] is True
    assert "SUI_OWNED_OBJECT_EQUIVOCATION_CONFLICT" in res["eq"]["reasons"]
    assert res["sharedConflict"]["reserved"] is False and res["sharedConflict"]["cont"] is True
    assert "SUI_SHARED_OBJECT_MUTABLE_CONTENTION" in res["sharedConflict"]["reasons"]
    assert res["manualCoin"]["reserved"] is False and "SUI_GAS_COIN_MANUAL_OWNED_CONFLICT" in res["manualCoin"]["reasons"]
    assert res["rel"] == {"released": True, "newVer": "2", "newBal": "492500000"}
    assert res["stale"]["reserved"] is False and "SUI_OWNED_OBJECT_STALE_VERSION" in res["stale"]["reasons"]
    assert res["fresh"]["reserved"] is True
    assert res["belowFloor"]["reserved"] is False and res["belowFloor"]["breach"] is True
    assert "SUI_POOL_GAS_RESERVE_BELOW_1_SUI_FLOOR" in res["belowFloor"]["reasons"]
    assert res["withinFloor"]["reserved"] is True
    assert res["floorOverrideBlocked"] is True


# ---------------------------------------------------------------------------
# 4. Module 3: meme_jito_bot/h1_h2_wash_bundler_shield.mjs
# ---------------------------------------------------------------------------


def test_h1_h2_shield_accuracy_causality_fail_closed_and_sub_1ms_latency() -> None:
    res = _eval_node_json(
        """
        import * as mod from "./meme_jito_bot/h1_h2_wash_bundler_shield.mjs";

        const nowMs = 1_795_996_800_000;
        const cleanH1 = {
          nowMs, observedMs: nowMs - 1_000, volumeUsd: "80000", uniqueTraders: 400,
          baselineVolumePerTraderUsd: "300", circularFlowRatio: "0.02", sharedFunderRatio: "0.04",
          volumeMultiple: "1.0", holderGrowthRatio: "0.20", roundRepeatRatio: "0.03", perpListed: false,
        };
        const cleanH2 = {
          nowMs, observedMs: nowMs - 1_000, previousMs: nowMs - 601_000, totalSupply: "1000000000",
          prevClusterBalance: "30000000", clusterBalance: "30000000", largestWalletBalance: "8000000",
          perpListed: false, shortOpen: false,
        };

        // Causal enforcement check: future enforcementPublishedMs > nowMs MUST NOT trigger!
        const futureEnf = mod.scoreH1WashVolume({ ...cleanH1, perpListed: true, enforcementPublishedMs: nowMs + 60_000 }, { env: { MEME_JITO_LIVE_ARMED: "0" } });
        const pastEnf = mod.scoreH1WashVolume({ ...cleanH1, perpListed: true, enforcementPublishedMs: nowMs - 1_000 }, { env: { MEME_JITO_LIVE_ARMED: "0" } });

        // H2 cover into dump when shortOpen=true and overhang <= 5%
        const cover = mod.scoreH2BundlerOverhang({
          ...cleanH2, prevClusterBalance: "80000000", clusterBalance: "40000000", perpListed: true, shortOpen: true,
        }, { env: { MEME_JITO_LIVE_ARMED: "0" } });

        // Fail-closed malformed inputs: NaN, Infinity, null, stale, future, boolean
        const badNan = mod.evaluateH1H2MemeSnipeGate({ h1: { ...cleanH1, volumeUsd: Number.NaN }, h2: cleanH2, env: { MEME_JITO_LIVE_ARMED: "0" } });
        const badInf = mod.evaluateH1H2MemeSnipeGate({ h1: cleanH1, h2: { ...cleanH2, totalSupply: Number.POSITIVE_INFINITY }, env: { MEME_JITO_LIVE_ARMED: "0" } });
        const badNull = mod.evaluateH1H2MemeSnipeGate({ h1: null, h2: cleanH2, env: { MEME_JITO_LIVE_ARMED: "0" } });
        const badStale = mod.evaluateH1H2MemeSnipeGate({ h1: { ...cleanH1, observedMs: nowMs - 4_000_000 }, h2: cleanH2, env: { MEME_JITO_LIVE_ARMED: "0" } });
        const badFuture = mod.evaluateH1H2MemeSnipeGate({ h1: { ...cleanH1, observedMs: nowMs + 5_000 }, h2: cleanH2, env: { MEME_JITO_LIVE_ARMED: "0" } });
        const badBool = mod.evaluateH1H2MemeSnipeGate({ h1: { ...cleanH1, uniqueTraders: true }, h2: cleanH2, env: { MEME_JITO_LIVE_ARMED: "0" } });

        // Sub-1ms synchronous hot-path latency benchmark
        const bench = mod.benchmarkH1H2Latency({ h1: cleanH1, h2: cleanH2, iterations: 500 });

        console.log(JSON.stringify({
          futureEnf: { decision: futureEnf.decision, enforcement: futureEnf.enforcementTrigger },
          pastEnf: { decision: pastEnf.decision, enforcement: pastEnf.enforcementTrigger, score: pastEnf.washScore0To100 },
          cover: { h2Signal: cover.h2Signal, overhang: cover.bundlerOverhangPct },
          bads: [badNan, badInf, badNull, badStale, badFuture, badBool].map((r) => ({
            ok: r.ok, failClosed: r.failClosed, decision: r.decision, snipeAllowed: r.snipeAllowed, reasons: r.reasons,
          })),
          bench,
        }));
        """
    )
    assert res["futureEnf"] == {"decision": "CLEAN", "enforcement": False}
    assert res["pastEnf"] == {"decision": "SHORT_PERP_CANDIDATE", "enforcement": True, "score": "80"}
    assert res["cover"]["h2Signal"] == "COVER_INTO_DUMP"
    for bad in res["bads"]:
        assert bad["ok"] is False
        assert bad["failClosed"] is True
        assert bad["decision"] == "VETO_LONG"
        assert bad["snipeAllowed"] is False
        assert len(bad["reasons"]) >= 1
    assert res["bench"]["under1MsP99"] is True, f"H1/H2 p99 latency exceeded 1ms: {res['bench']}"
    assert res["bench"]["p99Us"] < 1000.0


# ---------------------------------------------------------------------------
# 5. Module 4: hypercore_evm_arb/corewriter_async_buffer.mjs
# ---------------------------------------------------------------------------


def test_corewriter_non_atomic_buffer_safety_and_monotonic_volatility() -> None:
    res = _eval_node_json(
        """
        import * as mod from "./hypercore_evm_arb/corewriter_async_buffer.mjs";

        const base = {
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
          grossEdgeUsdMicro: 150_000_000n,
          minNetProfitUsdMicro: 5_000_000n,
          safetyMarginUsdMicro: 2_000_000n,
          estimatedGasUnits: 640_000n,
          gasPriceWei: 100_000_000n,
          hypeUsdMicro: 25_000_000n,
          hypeGasReserveWei: 2_000_000_000_000_000_000n,
          env: { HYPERCORE_ARB_LIVE_ARMED: "0" },
        };

        const lowVol = mod.evaluateCoreWriterAsyncBuffer({ ...base, sigma1dBp: 200n });
        const highVol = mod.evaluateCoreWriterAsyncBuffer({ ...base, sigma1dBp: 1_500n });
        const longDelay = mod.evaluateCoreWriterAsyncBuffer({ ...base, bridgeQueueDelayMs: 7_500 });
        const assumeAtomic = mod.evaluateCoreWriterAsyncBuffer({ ...base, assumeAtomicSettlement: true });
        const premiumResidual = mod.evaluateCoreWriterAsyncBuffer({ ...base, direction: "PREMIUM" });
        const staleMark = mod.evaluateCoreWriterAsyncBuffer({ ...base, coreMarkTsMs: 1_795_996_700_000 });
        const thinEdge = mod.evaluateCoreWriterAsyncBuffer({ ...base, grossEdgeUsdMicro: 10_000_000n });

        console.log(JSON.stringify({
          mode: mod.COREWRITER_SETTLEMENT_MODE,
          singleTxAtomic: mod.COREWRITER_SINGLE_TX_ATOMIC,
          repaysFlash: mod.COREWRITER_REPAYS_FLASH,
          lowVolBp: lowVol.adverseMoveBufferBp.toString(),
          highVolBp: highVol.adverseMoveBufferBp.toString(),
          longDelayBp: longDelay.adverseMoveBufferBp.toString(),
          assumeAtomic: { accepted: assumeAtomic.accepted, reasons: assumeAtomic.reasons },
          premiumResidual: { accepted: premiumResidual.accepted, reasons: premiumResidual.reasons },
          staleMark: { accepted: staleMark.accepted, reasons: staleMark.reasons },
          thinEdge: { accepted: thinEdge.accepted, reasons: thinEdge.reasons },
        }));
        """
    )
    assert res["mode"] == "ASYNCHRONOUS"
    assert res["singleTxAtomic"] is False
    assert res["repaysFlash"] is False
    assert int(res["highVolBp"]) > int(res["lowVolBp"])
    assert int(res["longDelayBp"]) > int(res["lowVolBp"])
    assert res["assumeAtomic"]["accepted"] is False
    assert "COREWRITER_NON_ATOMIC_INSTANT_SETTLEMENT_REFUSED" in res["assumeAtomic"]["reasons"]
    assert res["premiumResidual"]["accepted"] is False
    assert "COREWRITER_MODE_DISCOUNT_ONLY" in res["premiumResidual"]["reasons"]
    assert res["staleMark"]["accepted"] is False
    assert "CORE_MARK_STALE_TELEMETRY" in res["staleMark"]["reasons"]
    assert res["thinEdge"]["accepted"] is False
    assert "NET_PROFIT_BELOW_ASYNC_BUFFER_FLOOR" in res["thinEdge"]["reasons"]


# ---------------------------------------------------------------------------
# 6. Module 5: keepers_evm/flashblocks_timeboost_router.mjs
# ---------------------------------------------------------------------------


def test_flashblocks_timeboost_negative_ev_refusal_and_4builder_revm_gate() -> None:
    res = _eval_node_json(
        """
        import * as mod from "./keepers_evm/flashblocks_timeboost_router.mjs";

        const nowMs = 1_795_996_800_000;
        const revmOk = mod.verifyRevmPreGate({
          chain: "arbitrum",
          simEngine: "local_revm",
          simReverted: false,
          simulatedGasUsed: 300_000n,
          gasSafetyCeiling: 600_000n,
          gasPriceWei: 100_000_000n,
          grossProfitWei: 15_000_000_000_000_000n,
          expectedOutAmount: 1_000_000n,
          simulatedOutAmount: 999_000n,
          minOutAmount: 990_000n,
          simStateBlock: 300_000_000,
          headBlock: 300_000_000,
          simTsMs: nowMs - 50,
          nowMs,
          env: { KEEPER_LIVE_ARMED: "0" },
        });

        // Stale block revm rejection
        const revmStale = mod.verifyRevmPreGate({
          chain: "ethereum", simReverted: false, simulatedGasUsed: 200_000n, gasSafetyCeiling: 500_000n,
          gasPriceWei: 10_000_000_000n, grossProfitWei: 20_000_000_000_000_000n,
          expectedOutAmount: 1_000_000n, simulatedOutAmount: 999_000n, minOutAmount: 990_000n,
          simStateBlock: 22_000_099, headBlock: 22_000_100, simTsMs: nowMs - 50, nowMs,
          env: { KEEPER_LIVE_ARMED: "0" },
        });

        // Negative-EV Timeboost bid (bid > gross express EV) strictly refused
        const negBid = mod.evaluateArbitrumTimeboostBid({
          expectedNetProfitWei: 10_000_000_000_000_000n,
          expressLaneBidWei: 9_000_000_000_000_000n, // 9e15 > 85% * 10e15 = 8.5e15 -> negative EV!
          revmGateResult: revmOk,
          env: { KEEPER_LIVE_ARMED: "0" },
        });

        // Express bid equal to profit strictly refused
        const fullProfitBid = mod.evaluateArbitrumTimeboostBid({
          expectedNetProfitWei: 10_000_000_000_000_000n,
          expressLaneBidWei: 10_000_000_000_000_000n,
          revmGateResult: revmOk,
          env: { KEEPER_LIVE_ARMED: "0" },
        });

        // Positive EV bid within share cap accepted on express lane
        const posBid = mod.evaluateArbitrumTimeboostBid({
          expectedNetProfitWei: 10_000_000_000_000_000n,
          expressLaneBidWei: 2_500_000_000_000_000n,
          maxBidShareBp: 3_500n,
          revmGateResult: revmOk,
          env: { KEEPER_LIVE_ARMED: "0" },
        });

        // 4-builder fanout fails closed without revm pre-gate & succeeds with all 4 builders with revm
        const fanNoGate = mod.planFourBuilderBundleFanout({
          expectedNetProfitWei: 20_000_000_000_000_000n,
          estimatedGasUnits: 300_000n,
          revmGateResult: null,
          env: { KEEPER_LIVE_ARMED: "0" },
        });
        const fanDegraded = mod.planFourBuilderBundleFanout({
          expectedNetProfitWei: 20_000_000_000_000_000n,
          estimatedGasUnits: 300_000n,
          builderHealth: { Flashbots: false, Titan: false, Beaver: false, rsync: false },
          revmGateResult: revmOk,
          env: { KEEPER_LIVE_ARMED: "0" },
        });
        const fanAll4 = mod.planFourBuilderBundleFanout({
          expectedNetProfitWei: 20_000_000_000_000_000n,
          estimatedGasUnits: 300_000n,
          revmGateResult: revmOk,
          env: { KEEPER_LIVE_ARMED: "0" },
        });

        console.log(JSON.stringify({
          revmOk: revmOk.passed,
          revmStale: { passed: revmStale.passed, reasons: revmStale.reasons },
          negBid: { accepted: negBid.accepted, expressBidAccepted: negBid.expressBidAccepted, negativeEvRefused: negBid.negativeEvRefused, reasons: negBid.reasons, ev: negBid.expressLaneEvWei.toString() },
          fullProfitBid: { accepted: fullProfitBid.accepted, negativeEvRefused: fullProfitBid.negativeEvRefused },
          posBid: { accepted: posBid.accepted, path: posBid.inclusionPath, planned: posBid.plannedBidWei.toString(), ev: posBid.expressLaneEvWei.toString() },
          fanNoGate: { accepted: fanNoGate.accepted, reasons: fanNoGate.reasons, builders: fanNoGate.selectedBuilders },
          fanDegraded: { accepted: fanDegraded.accepted, reasons: fanDegraded.reasons },
          fanAll4: { accepted: fanAll4.accepted, builders: fanAll4.selectedBuilders, publicMempool: fanAll4.publicMempoolAllowed },
        }));
        """
    )
    assert res["revmOk"] is True
    assert res["revmStale"]["passed"] is False and "STALE_SIMULATION_BLOCK" in res["revmStale"]["reasons"]
    assert res["negBid"]["accepted"] is False
    assert res["negBid"]["expressBidAccepted"] is False
    assert res["negBid"]["negativeEvRefused"] is True
    assert "TIMEBOOST_NEGATIVE_EV_BID_REFUSED" in res["negBid"]["reasons"]
    assert int(res["negBid"]["ev"]) < 0
    assert res["fullProfitBid"]["accepted"] is False and res["fullProfitBid"]["negativeEvRefused"] is True
    assert res["posBid"]["accepted"] is True and res["posBid"]["path"] == "ARBITRUM_TIMEBOOST_EXPRESS_LANE"
    assert res["fanNoGate"]["accepted"] is False and "REVM_PREGATE_REQUIRED_OR_FAILED" in res["fanNoGate"]["reasons"]
    assert res["fanDegraded"]["accepted"] is False and "NO_HEALTHY_PRIVATE_BUILDERS" in res["fanDegraded"]["reasons"]
    assert res["fanAll4"] == {
        "accepted": True,
        "builders": ["Flashbots", "Titan", "Beaver", "rsync"],
        "publicMempool": False,
    }


# ---------------------------------------------------------------------------
# 7. Module 6: deploy/multiregion_vps_orchestrator.mjs
# ---------------------------------------------------------------------------


def test_multiregion_vps_orchestrator_manifest_tailscale_and_disarmed_guard(tmp_path: Path) -> None:
    # CLI --dry-run-plan emits deterministic JSON with zero OS path leaks
    cli1 = _run_node(["deploy/multiregion_vps_orchestrator.mjs", "--dry-run-plan", "--json"])
    cli2 = _run_node(["deploy/multiregion_vps_orchestrator.mjs", "--dry-run-plan", "--json"])
    assert cli1.returncode == 0, cli1.stderr
    assert cli1.stdout == cli2.stdout
    plan = json.loads(cli1.stdout)
    assert plan["ok"] is True
    assert plan["liveArmed"] is False
    assert plan["liveBroadcastCapable"] is False
    assert plan["dryRunOnly"] is True
    assert re.fullmatch(r"[0-9a-f]{64}", plan["planSha256"])
    assert [launch["regionId"] for launch in plan["launches"]] == ["tokyo_hl_hyperevm", "frankfurt_solana_evm_sui"]
    assert str(ROOT) not in cli1.stdout and ROOT.as_posix() not in cli1.stdout

    # Programmatic edge cases: Tailscale-only binds, firewall rules, LIVE_ARMED=1 refusal, synthetic armed env.example
    fake_root = tmp_path / "armed_repo"
    (fake_root / "sol_jito_bot").mkdir(parents=True)
    (fake_root / "sol_jito_bot" / "env.example").write_text("SOL_JITO_LIVE_ARMED=1\n", encoding="utf-8")

    res = _eval_node_json(
        f"""
        import * as mod from "./deploy/multiregion_vps_orchestrator.mjs";

        const m = mod.generateMultiRegionFleetManifest({{ env: {{}} }});
        const badBind = mod.generateMultiRegionFleetManifest({{
          env: {{}},
          regionOverrides: {{ tokyo_hl_hyperevm: {{ bindAddress: "0.0.0.0" }} }},
        }});
        const badEnv = mod.generateMultiRegionFleetManifest({{ env: {{ HYPERCORE_ARB_LIVE_ARMED: "1" }} }});
        const badDisk = mod.validateFleetDisarmed({{
          root: {json.dumps(str(fake_root))},
          botIds: ["sol_jito_bot"],
          env: {{}},
        }});

        const bindMatrix = {{
          loop4: mod.validateTailscaleBindAddress("127.0.0.1").ok,
          loop6: mod.validateTailscaleBindAddress("::1").ok,
          tsCgnatLow: mod.validateTailscaleBindAddress("100.64.0.1").ok,
          tsCgnatHigh: mod.validateTailscaleBindAddress("100.127.255.254").ok,
          tsIpv6: mod.validateTailscaleBindAddress("fd7a:115c:a1e0::1").ok,
          wild4: mod.validateTailscaleBindAddress("0.0.0.0").ok,
          wild6: mod.validateTailscaleBindAddress("::").ok,
          publicIp: mod.validateTailscaleBindAddress("1.1.1.1").ok,
          rfc1918: mod.validateTailscaleBindAddress("192.168.1.10").ok,
          nonCgnat100Low: mod.validateTailscaleBindAddress("100.63.255.254").ok,
          nonCgnat100High: mod.validateTailscaleBindAddress("100.128.0.1").ok,
        }};

        console.log(JSON.stringify({{
          ok: m.ok,
          totalLaneABots: m.totalLaneABots,
          tokyoRegion: m.regions.tokyo_hl_hyperevm.cloudRegion,
          tokyoBots: m.regions.tokyo_hl_hyperevm.bots.map((b) => b.id),
          frankfurtRegion: m.regions.frankfurt_solana_evm_sui.cloudRegion,
          frankfurtBots: m.regions.frankfurt_solana_evm_sui.bots.map((b) => b.id),
          sealOk: mod.verifyFleetManifestSha256(m),
          badBind: {{ ok: badBind.ok, violations: badBind.violations }},
          badEnv: {{ ok: badEnv.ok, violations: badEnv.disarmedEnforcement.violations }},
          badDisk: {{ ok: badDisk.ok, violations: badDisk.violations }},
          bindMatrix,
        }}));
        """
    )
    assert res["ok"] is True
    assert res["totalLaneABots"] == 10
    assert res["sealOk"] is True
    assert res["tokyoRegion"] == "ap-northeast-1"
    assert res["frankfurtRegion"] == "eu-central-1"
    assert len(set(res["tokyoBots"]) | set(res["frankfurtBots"])) == 10
    assert len(set(res["tokyoBots"]) & set(res["frankfurtBots"])) == 0
    assert res["badBind"]["ok"] is False
    assert any("WILDCARD_BIND_FORBIDDEN" in v for v in res["badBind"]["violations"])
    assert res["badEnv"]["ok"] is False
    assert "ENV_LIVE_ARMED_NONZERO:HYPERCORE_ARB_LIVE_ARMED" in res["badEnv"]["violations"]
    assert res["badDisk"]["ok"] is False
    assert "ENV_EXAMPLE_ARMED_NONZERO:sol_jito_bot" in res["badDisk"]["violations"]
    assert res["bindMatrix"] == {
        "loop4": True,
        "loop6": True,
        "tsCgnatLow": True,
        "tsCgnatHigh": True,
        "tsIpv6": True,
        "wild4": False,
        "wild6": False,
        "publicIp": False,
        "rfc1918": False,
        "nonCgnat100Low": False,
        "nonCgnat100High": False,
    }
