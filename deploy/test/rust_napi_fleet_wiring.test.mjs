/**
 * APEX Wave 48-B — End-to-End 5-Bot Rust N-API Wiring, Fail-Closed Fallback & Parity Test Suite (Pure Lane A).
 *
 * Verifies all 5 zero-collateral Lane A bots wired to `rust/apex-napi/index.mjs`:
 *   1. `sui_mev_bot/deepbook_v3_prescreen.mjs`       (`mc_sui_deepbook_clob_quote`)
 *   2. `sol_jito_bot/native_speed_kernels.mjs`       (6 Solana AMM + Jito EV kernels)
 *   3. `meme_jito_bot/native_shield_kernel.mjs`      (`eval_meme_shield_bitmask`)
 *   4. `stablecoin_depeg_bot/psm_depeg_scanner.mjs`  (`mc_curve_stableswap_quote`)
 *   5. `univ4_fluid_bot/univ4_fluid_runner.mjs`      (`mc_evm_v3_v4_quote`)
 *
 * Passes BOTH when the compiled native Release binary is present (`nativeLoaded: true`)
 * AND when `APEX_NAPI_DISABLE=1` / `APEX_RUST_CORE=0` (or binary absent on CI).
 */

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import napiBridge, { EXPECTED_CONTRACTS } from "../../rust/apex-napi/index.mjs";
import {
  MULTICHAIN_AMM_CONTRACT as SUI_MC_CONTRACT,
} from "../../sui_mev_bot/deepbook_v3_prescreen.mjs";
import {
  solanaAmmContract,
  speedStackContract as solSpeedStackContract,
} from "../../sol_jito_bot/native_speed_kernels.mjs";
import {
  speedStackContract as memeSpeedStackContract,
} from "../../meme_jito_bot/native_shield_kernel.mjs";
import {
  MULTICHAIN_AMM_CONTRACT as STABLE_MC_CONTRACT,
} from "../../stablecoin_depeg_bot/psm_depeg_scanner.mjs";
import {
  MULTICHAIN_AMM_CONTRACT as UNIV4_MC_CONTRACT,
} from "../../univ4_fluid_bot/univ4_fluid_runner.mjs";
import {
  ARMED_ENV_KEYS,
  SCHEMA as BENCH_SCHEMA,
  assertFleetDisarmed,
  runRustNapiFleetBenchmark,
} from "../benchmark_rust_napi_fleet.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "..", "..");
const BENCH_SCRIPT = path.join(REPO_ROOT, "deploy", "benchmark_rust_napi_fleet.mjs");

const OWNED_MODULES = [
  "sui_mev_bot/deepbook_v3_prescreen.mjs",
  "sol_jito_bot/native_speed_kernels.mjs",
  "meme_jito_bot/native_shield_kernel.mjs",
  "stablecoin_depeg_bot/psm_depeg_scanner.mjs",
  "univ4_fluid_bot/univ4_fluid_runner.mjs",
  "deploy/benchmark_rust_napi_fleet.mjs",
];

function cleanChildEnv(extra = {}) {
  const env = {};
  for (const [k, v] of Object.entries(process.env)) {
    if (v === undefined || k === "NODE_TEST_CONTEXT") continue;
    if (/(?:RPC|URL|KEY|TOKEN|SECRET|PASSWORD|PASSPHRASE|MNEMONIC|ARMED)/i.test(k)) continue;
    env[k] = v;
  }
  for (const key of ARMED_ENV_KEYS) env[key] = "0";
  return { ...env, ...extra };
}

function runNode(args, envExtra = {}) {
  return spawnSync(process.execPath, args, {
    cwd: REPO_ROOT,
    env: cleanChildEnv(envExtra),
    encoding: "utf8",
    windowsHide: true,
    timeout: 60_000,
  });
}

test("all 5 bots match rust/apex-napi EXPECTED_CONTRACTS verbatim", () => {
  assert.equal(SUI_MC_CONTRACT, EXPECTED_CONTRACTS.multichain_amm);
  assert.equal(STABLE_MC_CONTRACT, EXPECTED_CONTRACTS.multichain_amm);
  assert.equal(UNIV4_MC_CONTRACT, EXPECTED_CONTRACTS.multichain_amm);
  assert.equal(solanaAmmContract(), EXPECTED_CONTRACTS.solana_amm);
  assert.equal(solSpeedStackContract(), EXPECTED_CONTRACTS.speed_stack);
  assert.equal(memeSpeedStackContract(), EXPECTED_CONTRACTS.speed_stack);
});

test("all 5 wired bot modules and benchmark script preserve zero external npm dependencies and valid syntax", () => {
  const importRe = /^\s*import\s[^;]*?from\s+["']([^"']+)["']/gm;
  for (const rel of OWNED_MODULES) {
    const abs = path.join(REPO_ROOT, rel);
    const src = fs.readFileSync(abs, "utf8");
    const imports = [...src.matchAll(importRe)].map((m) => m[1]);
    for (const spec of imports) {
      assert.ok(
        spec.startsWith("node:") || spec.startsWith("./") || spec.startsWith("../"),
        `${rel} has disallowed external import '${spec}'`,
      );
    }
    const check = runNode(["--check", abs]);
    assert.equal(check.status, 0, `node --check failed for ${rel}: ${check.stderr}`);
  }
});

test("fresh-process auto-load probes all 5 bots cleanly (native when built, JS twin under APEX_NAPI_DISABLE=1 & APEX_RUST_CORE=0)", () => {
  const probeScript = `
    import { getDeepBookKernelStatus } from "./sui_mev_bot/deepbook_v3_prescreen.mjs";
    import { nativeSpeedStatus } from "./sol_jito_bot/native_speed_kernels.mjs";
    import { nativeShieldStatus } from "./meme_jito_bot/native_shield_kernel.mjs";
    import { createCurveStableswapQuoteHook } from "./stablecoin_depeg_bot/psm_depeg_scanner.mjs";
    import { createEvmV3V4QuoteHook } from "./univ4_fluid_bot/univ4_fluid_runner.mjs";

    const curveHook = createCurveStableswapQuoteHook({ env: process.env });
    const evmHook = createEvmV3V4QuoteHook({ env: process.env });
    console.log(JSON.stringify({
      sui: getDeepBookKernelStatus().nativeLoaded,
      sol: nativeSpeedStatus().nativeLoaded,
      meme: nativeShieldStatus().nativeLoaded,
      stable: curveHook.nativeLoaded,
      univ4: evmHook.nativeLoaded,
    }));
  `;

  // 1. Default process env (mirrors outer process APEX_NAPI_DISABLE / compiled binary state)
  const defProc = runNode(["--input-type=module", "-e", probeScript]);
  assert.equal(defProc.status, 0, defProc.stderr);
  const defState = JSON.parse(defProc.stdout);
  const expectedNative = napiBridge.nativeLoaded === true && process.env.APEX_NAPI_DISABLE !== "1" && process.env.APEX_RUST_CORE !== "0";
  assert.deepEqual(defState, {
    sui: expectedNative,
    sol: expectedNative,
    meme: expectedNative,
    stable: expectedNative,
    univ4: expectedNative,
  });

  // 2. APEX_NAPI_DISABLE=1 forces all 5 bots to exact JS BigInt twins
  const disProc = runNode(["--input-type=module", "-e", probeScript], { APEX_NAPI_DISABLE: "1" });
  assert.equal(disProc.status, 0, disProc.stderr);
  assert.deepEqual(JSON.parse(disProc.stdout), {
    sui: false,
    sol: false,
    meme: false,
    stable: false,
    univ4: false,
  });

  // 3. APEX_RUST_CORE=0 forces all 5 bots to exact JS BigInt twins
  const offProc = runNode(["--input-type=module", "-e", probeScript], { APEX_RUST_CORE: "0", APEX_NAPI_DISABLE: "0" });
  assert.equal(offProc.status, 0, offProc.stderr);
  assert.deepEqual(JSON.parse(offProc.stdout), {
    sui: false,
    sol: false,
    meme: false,
    stable: false,
    univ4: false,
  });
});

test("deploy/benchmark_rust_napi_fleet.mjs proves 0 bit-level mismatches across all 11 bots / 17 kernels and reports hrtime.bigint() percentiles", async () => {
  // 1. Programmatic run in current environment
  const report = await runRustNapiFleetBenchmark({ iterations: 50, warmup: 10 });
  assert.equal(report.schema, BENCH_SCHEMA);
  assert.equal(report.ok, true);
  assert.equal(report.disarmedOnly, true);
  assert.equal(report.summary.botsTotal, 11);
  assert.equal(report.summary.kernelsTotal, 17);
  assert.equal(report.summary.totalMismatches, 0);
  assert.ok(report.summary.totalVectorsChecked >= 110);

  for (const k of report.kernels) {
    assert.equal(k.mismatches, 0, `${k.bot}:${k.kernel} had mismatches`);
    assert.equal(k.parityPass, true);
    assert.ok(Number.isFinite(k.jsTwin.p50_us) && k.jsTwin.p50_us >= 0);
    assert.ok(k.jsTwin.p50_us <= k.jsTwin.p95_us && k.jsTwin.p95_us <= k.jsTwin.p99_us);
    if (report.summary.allBotsNativeLoaded) {
      assert.ok(k.native !== null, `${k.bot}:${k.kernel} missing native timing`);
      assert.ok(Number.isFinite(k.native.p50_us) && k.native.p50_us >= 0);
      assert.ok(k.native.p50_us <= k.native.p95_us && k.native.p95_us <= k.native.p99_us);
    }
  }

  // 2. CLI --json under current environment (zero host path leaks)
  const cliProc = runNode([BENCH_SCRIPT, "--json", "--iterations", "40", "--warmup", "10"]);
  assert.equal(cliProc.status, 0, cliProc.stderr);
  assert.equal(cliProc.stdout.includes(REPO_ROOT), false, "JSON report must not leak host repo path");
  const cliDoc = JSON.parse(cliProc.stdout);
  assert.equal(cliDoc.ok, true);
  assert.equal(cliDoc.summary.totalMismatches, 0);

  // 3. CLI --json under APEX_NAPI_DISABLE=1 (CI fallback simulation)
  const ciProc = runNode([BENCH_SCRIPT, "--json", "--iterations", "30", "--warmup", "5"], { APEX_NAPI_DISABLE: "1" });
  assert.equal(ciProc.status, 0, ciProc.stderr);
  const ciDoc = JSON.parse(ciProc.stdout);
  assert.equal(ciDoc.ok, true);
  assert.equal(ciDoc.mode, "js_twin_fallback_only");
  assert.equal(ciDoc.summary.botsNativeLoaded, 0);
  assert.equal(ciDoc.summary.totalMismatches, 0);

  // 4. --require-native fails closed with exit 1 when APEX_NAPI_DISABLE=1
  const reqFail = runNode([BENCH_SCRIPT, "--json", "--iterations", "20", "--warmup", "5", "--require-native"], {
    APEX_NAPI_DISABLE: "1",
  });
  assert.equal(reqFail.status, 1);

  // 5. Armed env guard refuses all 5 bots with exit 2
  for (const key of ARMED_ENV_KEYS) {
    assert.throws(() => assertFleetDisarmed({ [key]: "1" }), (err) => err.code === "LIVE_ARM_FORBIDDEN");
  }
  const armedProc = runNode([BENCH_SCRIPT, "--json", "--iterations", "10", "--warmup", "0"], {
    SOL_JITO_LIVE_ARMED: "1",
  });
  assert.equal(armedProc.status, 2);
});
