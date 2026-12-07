/**
 * W69 (Lane B) univ4_fluid_bot runner: with UNIV4_HOOK_LIVE_FEED_JSON set, the univ4 engine's candidates come from the
 * live feed (never UNIV4_OPPORTUNITIES_JSON), and an untrusted feed contributes nothing. Disarmed, in-memory RPCs only.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { loadRunnerConfig, runScanOnce } from "../../univ4_fluid_runner.mjs";
import { BLOCK, BLOCK_TS_MS, POOL_3000, POOL_500, feedConfig, mockProvider, realState, slot0AtTick, slot0Key } from "./live_feed_harness.mjs";

const NOW = BLOCK_TS_MS + 3_000;
const env = (over = {}) => ({
  UNIV4_FLUID_LIVE_ARMED: "0",
  UNIV4_FLUID_RPC_URLS: "https://rpc-a.example.invalid,https://rpc-b.example.invalid",
  UNIV4_HOOK_LIVE_FEED_JSON: JSON.stringify(feedConfig()),
  ...over,
});
const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), "apex-univ4-live-feed-"));
// the scan head the runner reads for its own cycle (the feed reads its own, attested head)
const headRpc = {
  redacted: "mock-head",
  async getLatestBlockSummary() {
    const ts = BigInt(BLOCK.timestamp);
    return { blockNumber: BigInt(BLOCK.number), timestampS: ts, timestampMs: ts * 1000n, baseFeePerGasWei: BigInt(BLOCK.baseFeePerGas), gasLimit: 45_000_000n };
  },
};
// a 2% gap between the two ETH/USDC pools (0.05% pool ~1529.6 USDC/ETH, 0.30% pool ~1500): an edge after every fee
const arbState = () => realState({
  [slot0Key(POOL_500)]: slot0AtTick(-202995, 0x07d07dn, 500n),
  [slot0Key(POOL_3000)]: slot0AtTick(-203190, 0x1f41f4n, 3000n),
});
const scan = (providers, e = env()) => {
  const config = loadRunnerConfig(e, { stateDir: tmp() });
  return runScanOnce({ env: e, config, rpc: headRpc, liveFeedProviders: providers, now: () => NOW });
};

describe("runner: the univ4 engine reads the live feed", () => {
  it("produces an executable univ4 candidate from the live feed, stamped with the attested block", async () => {
    const st = arbState();
    const out = await scan([mockProvider({ state: st }), mockProvider({ state: st })]);
    const live = out.status.hookLiveFeed;
    assert.equal(live.ok, true, String(live.error));
    assert.equal(live.blockNumber, BigInt(BLOCK.number));
    assert.equal(live.blockHash, BLOCK.hash);
    assert.equal(live.providersAgreed, 2);
    assert.equal(out.univ4Summary.scannedCount, 1);
    assert.equal(out.univ4Summary.executableCount, 1, String(out.univ4Summary.results[0]?.skipReason));
    assert.equal(out.univ4Summary.best.opportunityId, "univ4-live:1:eth-usdc-500-3000");
    assert.ok(out.univ4Summary.best.rawNetProfitUsdMicros >= 1_500_000n);
    // the candidate reached the hook / OEV / revm gate (which holds it: no simulation, exactly as for any feed row)
    const ev = out.status.nextgenHookOevGate.evaluations.find((e) => e.opportunityId === "univ4-live:1:eth-usdc-500-3000");
    assert.ok(ev, "the live candidate is evaluated by the gate");
    assert.equal(out.status.broadcastsAttempted, 0);
  });

  it("an untrusted feed (providers disagree) contributes no candidate and says why", async () => {
    const st = arbState();
    const other = realState({ [slot0Key(POOL_500)]: slot0AtTick(-202985, 0x07d07dn, 500n), [slot0Key(POOL_3000)]: slot0AtTick(-203190, 0x1f41f4n, 3000n) });
    const out = await scan([mockProvider({ state: st }), mockProvider({ state: other })]);
    assert.deepEqual(out.status.hookLiveFeed, { enabled: true, ok: false, error: "LIVE_FEED_PROVIDER_DISAGREEMENT" });
    assert.equal(out.univ4Summary.scannedCount, 0);
    assert.equal(out.univ4Summary.executableCount, 0);
    assert.equal(out.status.nextgenHookOevGate.evaluations.length, 0);
  });

  it("a stale feed head refuses the sleeve; the file feed is never consulted", async () => {
    const st = arbState();
    const e = env();
    const config = loadRunnerConfig(e, { stateDir: tmp() });
    const out = await runScanOnce({ env: e, config, rpc: headRpc, liveFeedProviders: [mockProvider({ state: st }), mockProvider({ state: st })], now: () => BLOCK_TS_MS + 60_000 });
    assert.equal(out.status.hookLiveFeed.error, "LIVE_FEED_STALE_HEAD");
    assert.equal(out.univ4Summary.scannedCount, 0);
  });

  it("config refuses both feeds at once, a single provider, and a feed chain that is not the scan chain", () => {
    const row = [{ opportunityId: "file-row", hops: [] }];
    assert.throws(() => loadRunnerConfig(env({ UNIV4_OPPORTUNITIES_JSON: JSON.stringify(row) })), /not both/);
    assert.throws(() => loadRunnerConfig(env({ UNIV4_FLUID_RPC_URLS: "https://a.rpc.example.invalid" })), /at least 2 distinct providers/);
    assert.throws(() => loadRunnerConfig(env({ UNIV4_FLUID_RPC_URLS: "https://x.alchemy.com/v2/a,https://y.alchemy.com/v2/b" })), /at least 2 distinct providers/);
    assert.throws(() => loadRunnerConfig(env({ UNIV4_FLUID_SCAN_CHAIN_ID: "43114" })), /must equal UNIV4_FLUID_SCAN_CHAIN_ID/);
    assert.equal(loadRunnerConfig(env({ UNIV4_HOOK_LIVE_FEED_JSON: "" })).hookLiveFeed, null);
  });

  it("disarmed: the feed clients are read-only (a send method throws before any network request)", async () => {
    const config = loadRunnerConfig(env(), { stateDir: tmp() });
    assert.equal(config.hookLiveFeed.providerUrls.length, 2);
    const { makeReadOnlyRpc } = await import("../../rpc_safety.mjs");
    const client = makeReadOnlyRpc(config.hookLiveFeed.providerUrls[0], { fetchImpl: () => assert.fail("no network") });
    await assert.rejects(client.call("eth_sendRawTransaction", ["0x00"]), /read-only|not allowed|ReadOnly/i);
  });
});
