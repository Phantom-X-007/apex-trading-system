// Wave 58 PR-A1 — PGA chain coverage (1 / 8453 / 42161), explicit HOLD instead of fixture BIDs, chain-indexed floors.
import { describe, test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import * as RUN from "../../pga_runner.mjs";

const NOW = 1_795_996_800_000;
const GW = 1_000_000_000n;
const hx = (n) => `0x${BigInt(n).toString(16)}`;
const tmp = (tag) => fs.mkdtempSync(path.join(os.tmpdir(), `pga-w58-${tag}-`));

function fakeFetch() {
  return async (_url, init) => {
    const req = JSON.parse(init.body);
    let result;
    if (req.method === "eth_chainId") result = hx(999);
    else if (req.method === "eth_getBlockByNumber") result = { number: hx(7000n), timestamp: hx(1_700_000_000), baseFeePerGas: hx(GW / 10n) };
    else if (req.method === "eth_feeHistory") {
      const blocks = Number(BigInt(req.params[0]));
      result = {
        oldestBlock: hx(7000n - BigInt(blocks) + 1n),
        baseFeePerGas: Array.from({ length: blocks + 1 }, () => hx(GW / 10n)),
        gasUsedRatio: Array.from({ length: blocks }, () => 0.4),
        reward: Array.from({ length: blocks }, () => [10_000_000n, 20_000_000n, 50_000_000n, 100_000_000n, 200_000_000n].map(hx)),
      };
    } else return { ok: true, status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: req.id, error: { code: -32601, message: "no" } }) };
    return { ok: true, status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: req.id, result }) };
  };
}

describe("Wave 58 PGA advisory", () => {
  test("Ethereum L1, Base and Arbitrum are supported chains", () => {
    for (const id of [1, 8453, 42161]) assert.ok(RUN.CHAINS[id], `chain ${id}`);
    assert.ok(RUN.DEFAULT_CHAINS.includes(1) && RUN.DEFAULT_CHAINS.includes(8453) && RUN.DEFAULT_CHAINS.includes(42161));
  });

  test("chain-indexed profit floors: $3.00 on L1, max($0.08, 5x gas) on sub-cent chains", () => {
    assert.equal(RUN.chainMinNetProfitFloorUsdMicros(1, 50_000_000n), 3_000_000n);
    for (const id of [999, 196, 14, 8453, 42161, "sui"]) {
      assert.equal(RUN.chainMinNetProfitFloorUsdMicros(id, 1_000n), 80_000n, `floor ${id}`);
      assert.equal(RUN.chainMinNetProfitFloorUsdMicros(id, 40_000n), 200_000n, `5x gas ${id}`);
    }
    assert.ok(RUN.chainMinNetProfitFloorUsdMicros(999, 0n) < 1_500_000n, "no L1-era $1.50 floor on HyperEVM");
  });

  test("live advisory without Base/Arbitrum RPC publishes explicit HOLD, never a fixture BID", async () => {
    const dir = tmp("live");
    const env = {
      PGA_LIVE_ARMED: "0",
      PGA_CHAINS: "999,1,8453,42161",
      PGA_RPC_URLS_999: "https://rpc-a.example.invalid/v2/KEY_A",
      PGA_NATIVE_USD_MICROS_999: "25000000",
      PGA_TIERS_USD: "1,25,500",
      PGA_HALT_FILES: path.join(dir, "NO_HALT"),
    };
    const code = await RUN.main(["--once", "--out-dir", dir], env, { fetch: fakeFetch(), now: () => NOW, clockFor: () => ({ nowUs: () => 1_000_000, startTimer: (m) => m, elapsedUs: () => 5_000 }), stdout: () => {}, stderr: () => {} });
    assert.equal(code, 0);
    const adv = JSON.parse(fs.readFileSync(path.join(dir, "fee_advisory.json"), "utf8"));
    assert.equal(adv.mode, "live");
    assert.equal(RUN.verifyAdvisory(adv), true);
    for (const id of ["1", "8453", "42161"]) {
      const fast = adv.fleetFastRead.chains[id];
      assert.equal(fast.status, "NO_RPC_CONFIGURED", id);
      assert.equal(fast.decision, "HOLD", id);
      assert.equal(fast.recommendedPriorityFeeWei, null, id);
    }
    assert.equal(adv.nextgenMultiChainGas.baseFlashblocks.accepted, false);
    assert.equal(adv.nextgenMultiChainGas.baseFlashblocks.decision, "HOLD");
    assert.equal(adv.nextgenMultiChainGas.arbitrumTimeboost.decision, "HOLD");
    const text = fs.readFileSync(path.join(dir, "fee_advisory.json"), "utf8");
    assert.ok(!text.includes("nextgen_base_flashblocks"), "no fixture Base BID row in the live advisory");
    assert.equal(adv.chains["999"].status, "OK");
    assert.ok(BigInt(adv.chains["999"].params.minNetProfitUsdMicros) >= 80_000n);
  });
});
