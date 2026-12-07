/**
 * W69 status truth: sol_jito_bot prices USD display and liquidation sizing with a STATIC SOL/USD figure (the $150
 * built-in default, or SOL_JITO_SOL_PRICE_USD_MICROS). Before W69 neither keeper_status.json nor the shadow-replay
 * telemetry said so: USD figures read as if priced live. The status now names the price and says it is a static
 * assumption. Status only: the price used for sizing is unchanged.
 */
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { DEFAULT_SOL_PRICE_USD_MICROS } from "../../jito_tip_engine.mjs";
import { emitShadowReplayTelemetry, loadRunnerConfig, runScanOnce } from "../../sol_jito_runner.mjs";

const DISARMED = { SOL_JITO_LIVE_ARMED: "0" };
const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), "apex-w69-solpx-"));

test("keeper_status.json labels the built-in $150 SOL price a static default assumption", async () => {
  const dir = tmp();
  try {
    const cfg = loadRunnerConfig(DISARMED, { stateDir: dir, useSample: true });
    assert.equal(cfg.jitoConfig.solPriceUsdMicros, DEFAULT_SOL_PRICE_USD_MICROS, "sizing still uses the same price");
    const res = await runScanOnce({ env: DISARMED, config: cfg });
    const written = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    for (const doc of [res.status, written]) {
      assert.ok(doc.solPriceUsd, "the status carries the SOL price it priced USD figures with");
      assert.equal(String(doc.solPriceUsd.usdMicros), "150000000");
      assert.equal(doc.solPriceUsd.static, true);
      assert.equal(doc.solPriceUsd.live, false);
      assert.equal(doc.solPriceUsd.source, "STATIC_DEFAULT_ASSUMPTION");
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("an operator SOL price is labelled a static operator assumption, never live", async () => {
  const dir = tmp();
  try {
    const env = { ...DISARMED, SOL_JITO_SOL_PRICE_USD_MICROS: "172500000" };
    const cfg = loadRunnerConfig(env, { stateDir: dir, useSample: true });
    const res = await runScanOnce({ env: DISARMED, config: cfg });
    assert.deepEqual(
      [String(res.status.solPriceUsd.usdMicros), res.status.solPriceUsd.static, res.status.solPriceUsd.live, res.status.solPriceUsd.source],
      ["172500000", true, false, "STATIC_OPERATOR_ASSUMPTION"],
    );
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("the shadow-replay telemetry says its USD aggregate uses the static default SOL price", () => {
  const dir = tmp();
  try {
    const { payload } = emitShadowReplayTelemetry({ targetDir: dir, nowMs: 1_800_000_000_000, env: DISARMED });
    assert.ok(payload.sol_price_usd, "the shadow body names the SOL price behind aggregate_executable_net_profit_usd");
    assert.deepEqual(
      [payload.sol_price_usd.usd_micros, payload.sol_price_usd.static, payload.sol_price_usd.live, payload.sol_price_usd.source],
      ["150000000", true, false, "STATIC_DEFAULT_ASSUMPTION"],
    );
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
