// W67 over-caution fix: Morpho pre-liquidation Borrow-log discovery is on by default with a bounded window.
// Mocked RPC only; no network.
import test from "node:test";
import assert from "node:assert/strict";
import * as S from "../../rpc_and_safety.mjs";
import * as M from "../../morpho_preliq_watcher.mjs";

const NOW = 1_795_737_600_000;
const addr = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const MARKET = `0x${"ab".repeat(32)}`;
const BASE_ENV = { MORPHO_RPC_URLS: "https://x.test", MORPHO_BLUE: addr(0xb10), MORPHO_TARGETS_FILE: "t", MORPHO_NATIVE_PRICE_USD: "3000" };
const TARGETS = M.parseTargets({ targets: [{ marketId: MARKET, borrower: addr(0x16), preLiquidation: addr(0x15), loanPriceUsd: "1" }] });

/** Records eth_getLogs windows; stops collectMorpho right after discovery (at its first eth_call). */
function recordingRpc(headNumber) {
  const methods = [];
  const windows = [];
  return {
    methods,
    windows,
    async call(method, params = []) {
      methods.push(method);
      S.assertReadOnlyMethod(method);
      if (method === "eth_getBlockByNumber") return { number: S.toQuantity(headNumber), timestamp: S.toQuantity(BigInt(NOW / 1000)), baseFeePerGas: "0x1" };
      if (method === "eth_gasPrice") return S.toQuantity(1_000_000_000n);
      if (method === "eth_getLogs") {
        windows.push({ from: BigInt(params[0].fromBlock), to: BigInt(params[0].toBlock) });
        return [];
      }
      throw new Error("STOP_AFTER_DISCOVERY");
    },
  };
}

async function discoveryWindows(env, headNumber) {
  const rpc = recordingRpc(headNumber);
  await assert.rejects(() => M.collectMorpho({ cfg: M.morphoConfigFromEnv({ ...BASE_ENV, ...env }), rpc, nowMs: NOW, targets: TARGETS }), /STOP_AFTER_DISCOVERY/);
  assert.ok(rpc.methods.every((m) => S.READ_ONLY_METHODS.has(m)), "discovery is read-only");
  return rpc.windows;
}

test("default discovery window is > 0: one day of blocks at the configured block time, capped at 10,000", () => {
  assert.equal(M.MORPHO_DISCOVERY_MAX_BLOCKS, 10_000);
  assert.equal(M.morphoConfigFromEnv(BASE_ENV).discoveryBlocks, 7_200); // 86,400 s / 12 s
  assert.equal(M.morphoConfigFromEnv({ ...BASE_ENV, MORPHO_DISCOVERY_BLOCKS: "" }).discoveryBlocks, 7_200); // env.example ships it empty
  assert.equal(M.morphoConfigFromEnv({ ...BASE_ENV, MORPHO_BLOCK_TIME_MS: "1000" }).discoveryBlocks, 10_000); // 86,400 -> capped
  assert.equal(M.morphoConfigFromEnv({ ...BASE_ENV, MORPHO_BLOCK_TIME_MS: "3600000" }).discoveryBlocks, 24);
  assert.equal(M.defaultMorphoDiscoveryBlocks(12_000n), 7_200);
  assert.equal(M.defaultMorphoDiscoveryBlocks(7_000n), 10_000); // ceil(12,342.9) -> capped
  assert.equal(M.defaultMorphoDiscoveryBlocks(13_000n), 6_647); // ceil(6,646.2)
  // the owner can still set a window or turn discovery off
  assert.equal(M.morphoConfigFromEnv({ ...BASE_ENV, MORPHO_DISCOVERY_BLOCKS: "500" }).discoveryBlocks, 500);
  assert.equal(M.morphoConfigFromEnv({ ...BASE_ENV, MORPHO_DISCOVERY_BLOCKS: "0" }).discoveryBlocks, 0);
});

test("the upper bound is enforced on config and on every eth_getLogs window", async () => {
  for (const bad of ["10001", "50000", "-1", "1.5", "abc"]) {
    assert.throws(() => M.morphoConfigFromEnv({ ...BASE_ENV, MORPHO_DISCOVERY_BLOCKS: bad }), /INVALID_INPUT/, bad);
  }
  assert.equal(M.morphoConfigFromEnv({ ...BASE_ENV, MORPHO_DISCOVERY_BLOCKS: "10000" }).discoveryBlocks, 10_000);
  const rpc = recordingRpc(1n);
  await assert.rejects(() => M.discoverBorrowers({ rpc, morpho: addr(1), marketId: MARKET, fromBlock: 0n, toBlock: 10_001n }), /INVALID_INPUT/);
  assert.deepEqual(await M.discoverBorrowers({ rpc, morpho: addr(1), marketId: MARKET, fromBlock: 0n, toBlock: 10_000n }), []);
});

test("collectMorpho discovers by default, read-only, and every window stays within the bound", async () => {
  const head = 21_000_000n;
  assert.deepEqual(await discoveryWindows({}, head), [{ from: head - 7_200n, to: head }]);
  assert.deepEqual(await discoveryWindows({ MORPHO_BLOCK_TIME_MS: "1000" }, head), [{ from: head - 10_000n, to: head }]);
  assert.deepEqual(await discoveryWindows({}, 500n), [{ from: 0n, to: 500n }]); // young chain: from genesis, still bounded
  assert.deepEqual(await discoveryWindows({ MORPHO_DISCOVERY_BLOCKS: "0" }, head), []); // explicit off
  for (const w of await discoveryWindows({ MORPHO_DISCOVERY_BLOCKS: "10000" }, head)) assert.ok(w.to - w.from <= 10_000n);
});
