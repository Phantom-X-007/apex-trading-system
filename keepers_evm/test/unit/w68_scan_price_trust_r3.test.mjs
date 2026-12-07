/**
 * W68 keepers_evm scan price trust, review round 3 (Gemini REQUEST_CHANGES on PR #774 head 1f84e3bf). Each test is a
 * reviewer repro, ported; each failed on 1f84e3bf.
 *   R2-1 [P1] KEEPER_NATIVE_USD[_<id>]="0" (or "0.00") passed the armed preflight and priced every revert at $0, so the
 *            rolling USD breaker could never trip (`0n ?? fallback` keeps 0n).
 *   R2-2 [P2] a non-canonical suffix (KEEPER_NATIVE_USD_043114 / _0xa86a / _avax) was never looked up and silently fell
 *            back to the global (ETH) price: $3,000 for AVAX gas, an instant HALT on one small revert.
 * Throwaway keys, .invalid URLs; main() must refuse before any I/O.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import * as R from "../../keeper_runner.mjs";
import { RPC_URL, RPC_URL_B, armedEnv, tempDir, writeKeyFile } from "./live_harness.mjs";

const usdMicro = (usd) => BigInt(usd) * 1_000_000n;
const probs = (ids, env) => R.armedChainNativeUsdProblems(
  { chains: new Map(ids.map((chainId) => [chainId, { chainId }])) },
  { ethRpcUrls: [], baseRpcUrls: [], ethPriceUsdWad: null },
  env,
);

test("R2-1 resolver: a zero or non-positive KEEPER_NATIVE_USD[_<id>] is CONFIG_INVALID, never a $0 breaker divisor", () => {
  for (const env of [
    { KEEPER_NATIVE_USD_43114: "0" },
    { KEEPER_NATIVE_USD_43114: "0.00" },
    { KEEPER_NATIVE_USD_43114: "0.000000" },
    { KEEPER_NATIVE_USD: "0" },
    { KEEPER_NATIVE_USD: "0.00", KEEPER_NATIVE_USD_43114: "33" },
  ]) {
    assert.throws(() => R.keeperNativeUsdResolver(env, [43114]), /CONFIG_INVALID|must be a USD price > 0/, JSON.stringify(env));
    assert.throws(() => probs([43114], env), /must be a USD price > 0/, `preflight: ${JSON.stringify(env)}`);
  }
  // a positive price still resolves exactly as in round 2; an unset/blank variable is simply absent
  assert.equal(R.keeperNativeUsdResolver({ KEEPER_NATIVE_USD_43114: "33" }, [43114])(43114, null), usdMicro(33));
  assert.equal(R.keeperNativeUsdResolver({ KEEPER_NATIVE_USD: "", KEEPER_NATIVE_USD_43114: "33" }, [43114])(43114, null), usdMicro(33));
});

test("R2-2 resolver: a non-canonical KEEPER_NATIVE_USD_<suffix> is CONFIG_INVALID instead of silently falling back to the ETH price", () => {
  for (const key of ["KEEPER_NATIVE_USD_043114", "KEEPER_NATIVE_USD_0xa86a", "KEEPER_NATIVE_USD_avax", "KEEPER_NATIVE_USD_", "KEEPER_NATIVE_USD_43114.0"]) {
    const env = { KEEPER_NATIVE_USD: "3000", [key]: "30" };
    assert.throws(() => R.keeperNativeUsdResolver(env, [43114]), new RegExp(`${key.replace(".", "\\.")}: the suffix must be a decimal chain id`), key);
    assert.throws(() => probs([43114], env), /the suffix must be a decimal chain id/, `preflight: ${key}`);
  }
});

test("R2-1 / R2-2 main(): an armed start with a zero or misspelt native price exits 2 before any I/O (ARMED_CHAIN_NATIVE_USD_INVALID)", async () => {
  for (const extra of [{ KEEPER_NATIVE_USD_43114: "0" }, { KEEPER_NATIVE_USD: "0.00" }, { KEEPER_NATIVE_USD: "3000", KEEPER_NATIVE_USD_043114: "30" }]) {
    const dir = tempDir("apex-w68-spt-r3-main-");
    try {
      const env = armedEnv("KEEPER", {
        chainId: 43114,
        keyFile: writeKeyFile(dir),
        extra: {
          KEEPER_STATE_DIR: path.join(dir, "state"),
          KEEPER_LIVE_RPC_URLS_43114: `${RPC_URL},${RPC_URL_B}`,
          KEEPER_MAX_FEE_GWEI_43114: "50",
          KEEPER_MAX_PRIORITY_GWEI_43114: "2",
          ...extra,
        },
      });
      let err = "";
      const code = await R.main(["--once"], env, {
        stdout: { write: () => {} },
        stderr: { write: (s) => { err += s; } },
        fetchImpl: () => { throw new Error("no I/O before the preflight"); },
      });
      assert.equal(code, 2, `${JSON.stringify(extra)}: ${err}`);
      assert.match(err, /ARMED_CHAIN_NATIVE_USD_INVALID/, JSON.stringify(extra));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }
});

test("R2-1 disarmed runs are untouched: an invalid native price only matters when armed", async () => {
  const dir = tempDir("apex-w68-spt-r3-disarmed-");
  try {
    const env = { KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: path.join(dir, "state"), KEEPER_NATIVE_USD_43114: "0", KEEPER_NATIVE_USD_avax: "30" };
    const code = await R.main(["--once"], env, {
      stdout: { write: () => {} },
      stderr: { write: () => {} },
      fetchImpl: async () => { throw new Error("offline"); },
    });
    assert.notEqual(code, 2, "a disarmed start is never refused by the armed native-price preflight");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
