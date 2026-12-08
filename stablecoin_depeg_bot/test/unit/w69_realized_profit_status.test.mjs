/**
 * W69 (Lane B): the stablecoin_depeg_bot status carries REALIZED profit (the V3 executor's ProfitSwept log of a landed
 * transaction, with the gas it paid) beside the SIMULATED soak totals, never in place of them. Offline: every RPC /
 * relay is the in-memory mock in keepers_evm/test/unit/live_harness.mjs.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { GWEI, armedEnv, createMockEvm as createMockEvmAt, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { scanBlockAt, stampScanBlock, twoSignerHosts } from "./two_provider_fixture.mjs";
import { mineSwept } from "../../../keepers_evm/test/unit/realized_profit_fixture.mjs";
import { depegLiveSpec } from "../../depeg_live_plans.mjs";
import { buildConfig, openDepegLive, runCycle } from "../../depeg_runner.mjs";
import { createCircuitBreaker } from "../../rpc_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW = 1_800_000_000_000;
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const EXECUTOR = A(0xe8e8);
const USDC = A(0x41);
const USDS = A(0x42);
const ACTUAL = 30_000_000n; // $30 USDC: what the probe simulates
const SWEPT = 29_250_000n; // what the landed transaction really swept
const GAS = 210_000n * 12n * GWEI; // the mock's receipt: gasUsed x effectiveGasPrice
const psmRoute = () => ({
  chainId: 1, path: "BATCH_STEPS", profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "250000",
  steps: [
    { kind: "psmSellGem", psm: A(0x43), gem: USDC, outToken: USDS, usr: "$EXECUTOR", amountIn: "100000000000" },
    { kind: "curveExchange", pool: A(0x44), i: 1, j: 0, tokenIn: USDS, tokenOut: USDC },
  ],
});
const mockExecutor = (actual) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  const minProfit = E.abiDecode([`${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[2];
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};

/** Both blocks, side by side: the simulated soak totals (unchanged shape) and the realized block of chain 1. */
function bothBlocks(doc) {
  assert.equal(doc.soakMetrics.schema, "apex.soak_metrics.v1");
  assert.match(doc.soakMetrics.simulatedNetProfitUsdTotal, /^-?\d+\.\d{6}$/, "the simulated total is still reported");
  assert.match(doc.soakMetrics.simulatedNetProfitUsdMicroTotal, /^-?\d+$/);
  assert.equal(doc.realizedProfit.schema, "apex.realized_profit.v1");
  assert.equal(doc.liveSigner.armed, true);
  return doc.realizedProfit.chains["1"];
}

describe("stablecoin_depeg_bot realized profit", () => {
  it("a landed USDC sweep shows in USDC base units with its gas in wei, beside the simulated soak totals", async () => {
    const dir = tempDir();
    const mock = createMockEvm({ executor: EXECUTOR, onCall: mockExecutor(ACTUAL) });
    try {
      const keyFile = writeKeyFile(dir);
      const env = {
        ...armedEnv("STABLE_DEPEG", { keyFile, executor: EXECUTOR }), ...twoSignerHosts(1), STABLE_DEPEG_NATIVE_USD: "3000", STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify({ 1: [USDC, USDS] }),
        STABLE_DEPEG_EXECUTION_ROUTES_JSON: JSON.stringify({ "eth-usds-usdc-sky-litepsm": psmRoute() }),
      };
      const cfg = buildConfig({ ...env, STABLE_DEPEG_LIVE_ARMED: "0" }, { stateDir: dir });
      const breaker = createCircuitBreaker({ stateDir: dir, ...cfg.breaker, now: () => NOW });
      const live = await openDepegLive({ env, cfg, armedConfig: S.resolveLiveArming(env, depegLiveSpec(env)).config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW });
      try {
        const first = await runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, say: () => {}, live: stampScanBlock(live, mock) });
        assert.equal(first.liveExecution.broadcast, 1, JSON.stringify(first.liveExecution));
        assert.equal(bothBlocks(first).sweptTxs, 0, "a broadcast realizes nothing");
        const hash = S.parseSignedEip1559(mock.bundleTxs()[0]).hash;
        mineSwept(mock, hash, { token: USDC, profit: SWEPT });
        const second = await runCycle({ cfg, now: () => NOW, cycle: 2, sample: true, breaker, say: () => {}, live: stampScanBlock(live, mock) });
        const realized = bothBlocks(second);
        assert.deepEqual([realized.sweptTxs, realized.sweptByToken, realized.gasPaidWei], [1, { [USDC]: SWEPT.toString() }, GAS.toString()]);
        // USDC is not 1:1 with wei: it stays in its own units (no price, no estimate) and the native leg is the gas paid
        assert.deepEqual([realized.nativeSweptWei, realized.netNativeWei], ["0", (-GAS).toString()]);
        assert.equal(realized.lastHash, hash);
      } finally {
        live.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
