/**
 * W69 #818 round 3 (OpenAI cross-vendor review): the speed-stack cache published a PRICED head before the first fee
 * quorum finished. With a confirmed blockhash and a delayed fee read, getChainHead() returned zero fee samples and zero
 * percentiles, and the runner priced that head with the configured priority fee. The priced head now stays unavailable
 * (chainHeadStatus: FEE_QUORUM_NOT_READY) until a fee read succeeds; the blockhash alone (what meme_jito_bot signs its
 * exits from) stays available. Disarmed (SOL_JITO_LIVE_ARMED=0); every endpoint is the attack simulator; nothing is sent.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { createBlockhashLeaderCache } from "../../blockhash_leader_cache.mjs";
import { createSolanaReadOnlyRpcClient } from "../../sol_rpc_safety.mjs";
import { loadRunnerConfig, runScanOnce } from "../../sol_jito_runner.mjs";
import { createSolanaWorld, solPersona, solanaFetch } from "../../../tests/node/live_input_attack_sim_solana.mjs";

const ENV0 = Object.freeze({ SOL_JITO_LIVE_ARMED: "0" });
const HEAD = 400_000_000;
const URLS = ["https://a-provider.invalid/rpc", "https://b-provider.invalid/rpc"];
const NO_TIMERS = { setInterval: () => null, clearInterval: () => {} };

function honestClient() {
  const w = createSolanaWorld({ headSlot: HEAD, feeAt: (s) => 5_000 + (s % 20) * 1_000 });
  const nodes = [solPersona.honest(w), solPersona.honest(w)];
  return createSolanaReadOnlyRpcClient({ rpcUrls: URLS, fetchImpl: solanaFetch(new Map(nodes.map((n, i) => [URLS[i], n]))), env: ENV0, nowFn: () => 0 });
}

/** The quorum client with its fee read held until `release()`: the blockhash quorum finishes first. */
function delayedFees() {
  const base = honestClient();
  let release;
  const gate = new Promise((r) => {
    release = r;
  });
  const rpc = {
    getLatestBlockhash: (c) => base.getLatestBlockhash(c),
    fetchQuorumBlockhash: (c) => base.fetchQuorumBlockhash(c),
    fetchChainHead: (c) => base.fetchChainHead(c),
    fetchQuorumPrioritizationFees: async () => {
      await gate;
      return base.fetchQuorumPrioritizationFees();
    },
  };
  return { rpc, base, release };
}

test("#818 r3: a confirmed blockhash before the first fee quorum is NOT a priced head (FEE_QUORUM_NOT_READY)", async () => {
  const { rpc, release } = delayedFees();
  const cache = createBlockhashLeaderCache({ rpc, env: ENV0, nowFn: () => 1_000, timers: NO_TIMERS });
  const fees = cache.refreshFees();
  await cache.refreshBlockhash();
  assert.equal(cache.getBlockhash({ nowMs: 1_000 }).ok, true, "the confirmed blockhash itself is served");
  assert.equal(cache.getFees().reason, "FEES_UNAVAILABLE");
  assert.equal(cache.getChainHead({ nowMs: 1_000 }), null, "no head with zero fee samples / zero percentiles");
  assert.deepEqual(cache.chainHeadStatus({ nowMs: 1_000 }), { ok: false, reason: "FEE_QUORUM_NOT_READY" });

  release();
  await fees;
  const head = cache.getChainHead({ nowMs: 1_000 });
  assert.equal(head.slot, BigInt(HEAD));
  assert.ok(head.recentFeeSamples > 0 && head.p75MicroLamportsPerCu > 0n, "priced from the fee quorum");
  assert.equal(cache.chainHeadStatus({ nowMs: 1_000 }).ok, true);
});

test("#818 r3: the runner never prices the cache's fee-less head with the configured fee; it reads the quorum head", async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-fee-ready-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const { rpc, base } = delayedFees();
  const cache = createBlockhashLeaderCache({ rpc, env: ENV0, timers: NO_TIMERS });
  void cache.refreshFees(); // held: never finishes in this test
  await cache.refreshBlockhash();
  const speedStack = { cache, snapshot: () => ({ schema: "test.speed_stack" }) };
  const cfg = loadRunnerConfig(ENV0, { stateDir: dir });
  const res = await runScanOnce({ env: ENV0, config: cfg, rpcClient: base, speedStack, obligations: [], lstOpportunities: [] });
  const quorum = await base.fetchChainHead("confirmed");
  assert.equal(res.status.speedStack.chainHeadSource, "rpc", "the fee-less cached head is not used");
  assert.equal(res.status.jitoEconomics.microLamportsPerCu, quorum.p75MicroLamportsPerCu.toString(), "priced from the fee quorum");
  assert.notEqual(res.status.jitoEconomics.microLamportsPerCu, cfg.jitoConfig.microLamportsPerCu.toString());
});

test("#818 r3: meme_jito_bot's use of the cache (blockhash only, no fee reader) still serves the blockhash for exits", async () => {
  const base = honestClient();
  // the meme executor's rpc names fetchQuorumBlockhash and no fee reader; it reads getBlockhash, never getChainHead
  const cache = createBlockhashLeaderCache({ rpc: { getLatestBlockhash: (c) => base.getLatestBlockhash(c), fetchQuorumBlockhash: (c) => base.fetchQuorumBlockhash(c) }, env: ENV0, commitment: "confirmed", nowFn: () => 1_000, timers: NO_TIMERS });
  await cache.refreshAll();
  const bh = cache.getBlockhash({ nowMs: 1_000 });
  assert.equal(bh.ok, true);
  assert.equal(bh.contextSlot, BigInt(HEAD));
  assert.equal(cache.getChainHead({ nowMs: 1_000 }), null);
});
