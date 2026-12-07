/**
 * W68 keepers_evm, cross-vendor review round 3 of PR #731 (reviewed head 28d9b0b3) - regression tests, one block per
 * finding, built on the reviewer's repro (round3_review_repro.mjs):
 *   F1 (P1) the ETH/USD read is pinned to the scan's block, aged against that block's timestamp, on a fresh head;
 *   F2 (P1) every Multicall3 batch of a scan attests chain id, block number and parent hash IN the batch (0 extra RTT);
 *   F3 (P2) failover routing memory is keyed by chain id + endpoint list;
 *   F4 (P2) Sky bark / redo / take plans carry a return-data check.
 * Pure node:test, no network, no keys, nothing is signed or sent: the fixtures throw on any method that is not a read.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import {
  GWEI,
  MULTICALL3_ADDRESS,
  MULTICALL3_ATTESTATION_EXCEPTIONS,
  RAD,
  RAY,
  WAD,
  failoverHealthKey,
  makeEvmRpc,
  makeFailoverEvmRpc,
  openScan,
  padUint256,
  resetFailoverHealth,
} from "../../evm_rpc.mjs";
import { PEG_KEEPER_SELECTORS, scanPegKeepersV2 } from "../../pegkeeper_v2.mjs";
import { SKY_SELECTORS } from "../../sky_bark_redo.mjs";
import { applySkyPokeBark, loadRunnerConfig, readChainlinkEthUsd, runKeeperCycle } from "../../keeper_runner.mjs";
import { buildKeeperLivePlans } from "../../keeper_live_plans.mjs";
import { aggregate3Return, answerBatch, decodeAggregate3Calls, isAttested, parentOf } from "./attested_multicall_fixture.mjs";

const NOW_S = 1_800_000_000;
const KEEPER = "0x9999999999999999999999999999999999999999";
const POOL = { id: "pk0", address: "0x1111111111111111111111111111111111111111", lpTokenAddress: "0x2222222222222222222222222222222222222222" };
const DOG = "0xd0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0";
const VAT = "0x7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a";
const CLIP = "0xc1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1";
const FEED = "0x5f4ec3df9cbd43714fe2740f5e3616155c5b8419";
const w = (n) => padUint256(BigInt(n));
const wire = (n) => `0x${BigInt(n).toString(16)}`;
const hashOf = (label) => `0x${Buffer.from(label).toString("hex").padEnd(64, "0").slice(0, 64)}`;
const okWord = (v) => ({ success: true, returnData: `0x${w(v)}` });
const jsonReply = (body, result) => ({ status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }) });
const jsonError = (body, code, message) => ({ status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, error: { code, message } }) });
const tick = () => new Promise((resolve) => setImmediate(resolve));
const FEED_SEL = { latestRoundData: "0xfeaf968c", decimals: "0x313ce567" };

/**
 * One honest backend: chain `chain`, head `number` / `hash` / `parentOf(hash)` at `timestamp`. It answers EVERY read at
 * its own block (an attestation read says what it really executed on), refuses a read not pinned to its own hash, and
 * prices ETH at `usd` with a Chainlink round updated at `feedUpdatedAt`. PegKeeper pool: `profit` crvUSD to defend.
 */
function backend({ chain = 1, number = 101, hash = hashOf(`c${chain}-${number}`), timestamp = NOW_S, baseFee = 25n * GWEI, usd = 3_000, feedUpdatedAt = timestamp - 5, profit = 15n * WAD, gas = 230_000, ignoreHash = false } = {}) {
  const parentHash = parentOf(hash);
  return {
    chain, number, hash, parentHash,
    reply(body) {
      switch (body.method) {
        case "eth_chainId": return jsonReply(body, wire(chain));
        case "eth_getBlockByNumber": return jsonReply(body, { number: wire(number), hash, parentHash, timestamp: wire(timestamp), baseFeePerGas: wire(baseFee) });
        case "eth_call":
        case "eth_estimateGas": {
          const tag = body.params[1];
          if (!tag || typeof tag !== "object" || tag.requireCanonical !== true) return jsonError(body, -32602, "fixture: unpinned read");
          if (!ignoreHash && tag.blockHash !== hash) return jsonError(body, -32000, "header not found");
          if (body.method === "eth_estimateGas") return jsonReply(body, wire(gas));
          const tx = body.params[0];
          if (tx.to === MULTICALL3_ADDRESS.toLowerCase()) {
            return jsonReply(body, answerBatch(tx.data, { chain, number, parentHash }, (calls) => calls.map((c) => {
              if (c.target === FEED) {
                return c.callData === FEED_SEL.decimals ? okWord(8) : { success: true, returnData: `0x${[100, BigInt(usd) * 10n ** 8n, feedUpdatedAt, feedUpdatedAt, 100].map(w).join("")}` };
              }
              if (c.callData === PEG_KEEPER_SELECTORS.estimateCallerProfit) return okWord(profit);
              if (c.callData === PEG_KEEPER_SELECTORS.lastChange) return okWord(NOW_S - 5_000);
              if (c.callData === PEG_KEEPER_SELECTORS.actionDelay) return okWord(900);
              return okWord(10n ** 24n);
            })));
          }
          if (tx.to === FEED) { // a direct feed read (how 28d9b0b3 read it) gets the same answer
            return jsonReply(body, tx.data === FEED_SEL.decimals ? `0x${w(8)}` : `0x${[100, BigInt(usd) * 10n ** 8n, feedUpdatedAt, feedUpdatedAt, 100].map(w).join("")}`);
          }
          return jsonReply(body, `0x${w(profit)}`);
        }
        default: throw new Error(`fixture: ${body.method} must never be sent`);
      }
    },
  };
}

/** fetch over URL -> backend chooser; every request is logged. */
function net(route) {
  const log = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    const be = route(url, body);
    log.push({ url, method: body.method, backend: be?.label ?? null, at: body.params?.[1]?.blockHash ?? null, data: body.params?.[0]?.data ?? null });
    if (be instanceof Error) throw be;
    if (be && be.status) return be;
    return be.reply(body);
  };
  return { fetchImpl, log };
}

const scanPeg = (rpc, extra = {}) => scanPegKeepersV2({ rpc, pools: [POOL], ethPriceUsdWad: 3_000n * WAD, keeperAddress: KEEPER, nowS: () => NOW_S, ...extra });

/** One runner cycle on the clients the runner builds itself (global fetch), dry run, plans built at the live boundary. */
async function runnerCycle(fetchImpl, envExtra = {}, { ethRpc = null } = {}) {
  const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w68-r3-"));
  const realFetch = globalThis.fetch;
  globalThis.fetch = fetchImpl;
  resetFailoverHealth();
  try {
    const config = loadRunnerConfig({
      KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_BENEFICIARY_ADDRESS: KEEPER, KEEPER_ETH_USD_FEED: FEED,
      KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([POOL]), ...envExtra,
    }, { stateDir });
    config.o1LatencyDir = null;
    let built = null;
    const status = await runKeeperCycle({
      config, ...(ethRpc ? { ethRpc } : {}), now: () => NOW_S * 1000, breaker: { check: () => ({ ok: true, halted: false }) },
      live: { statusFields: () => ({}), async execute({ keepers, ethPriceUsdWad }) {
        built = buildKeeperLivePlans({ keepers, ethPriceUsdWad, beneficiary: KEEPER });
        return { planned: built.plans.length, broadcast: 0, results: [] };
      } },
    });
    return { status, built };
  } finally {
    globalThis.fetch = realFetch;
    resetFailoverHealth();
    fs.rmSync(stateDir, { recursive: true, force: true });
  }
}

// =====================================================================================================================
// F1 (P1): the ETH/USD read is pinned to the scan's block and aged against that block's timestamp
// =====================================================================================================================
const PRIMARY = "https://eth-lagging.example.invalid/KEY1";
const BACKUP = "https://eth-fresh.example.invalid/KEY2";

test("F1: a lagging endpoint's consistent-but-old ETH/USD ($1,000, head 3,890 s old) never prices a fresh scan (reviewer's -$22 trade)", async () => {
  // Fresh endpoint: ETH $3,000, base fee 25 gwei, 230k gas: a $15 caller share is below gas -> SKIP.
  // Lagging endpoint: head 3,890 s old, its feed 9 s before ITS head ($1,000): on 28d9b0b3 that quote was read first
  // (viaStep), then the pool scan opened on the fresh endpoint and accepted a trade that loses ~$22 at $3,000.
  const fresh = { label: "fresh", ...backend({ number: 101, usd: 3_000 }) };
  const lagging = { label: "lagging", ...backend({ number: 70, timestamp: NOW_S - 3_890, usd: 1_000, feedUpdatedAt: NOW_S - 3_899 }) };

  const healthy = await runnerCycle(net((url) => fresh).fetchImpl, { KEEPER_ETH_RPC_URLS: BACKUP });
  assert.equal(healthy.status.ethUsdOracle.ethereum.ok, true);
  assert.equal(healthy.status.ethUsdOracle.ethereum.priceUsdWad, String(3_000n * WAD));
  assert.deepEqual([healthy.status.keepers.curve_pegkeeper_v2.ready, healthy.status.keepers.curve_pegkeeper_v2.opportunities[0].skipReason], [0, "CALLER_SHARE_BELOW_GAS"]);

  // B1: the lagging primary serves the cycle's first round trips, then 503s.
  let primaryCalls = 0;
  const b1 = net((url) => {
    if (url === BACKUP) return fresh;
    primaryCalls += 1;
    return primaryCalls > 4 ? { label: "503", status: 503, text: async () => "{}" } : lagging;
  });
  // W68 r4: a cold start with two URLs compares heads, so the cycle's one scan is the fresh endpoint's (block 101,
  // $3,000) and the lagging quote is never read; a lone lagging endpoint is refused on its head (below).
  const flipped = await runnerCycle(b1.fetchImpl, { KEEPER_ETH_RPC_URLS: `${PRIMARY},${BACKUP}` });
  assert.deepEqual([flipped.status.ethUsdOracle.ethereum.ok, flipped.status.ethUsdOracle.ethereum.blockNumber, flipped.status.ethUsdOracle.ethereum.priceUsdWad], [true, "101", String(3_000n * WAD)], "the $1,000 quote is never read");
  assert.equal(flipped.status.keepers.curve_pegkeeper_v2.opportunities[0].skipReason, "CALLER_SHARE_BELOW_GAS");
  assert.equal(flipped.status.totalReady, 0);
  assert.deepEqual(flipped.built.plans, [], "no plan reaches the signer");

  // B2: zero HTTP errors, both endpoints answer: the cycle's one scan is on whichever endpoint served it, and the price
  // and every scanner use THAT scan (the fresh one: never the $1,000 quote).
  const b2 = net((url) => (url === BACKUP ? fresh : lagging));
  const quiet = await runnerCycle(b2.fetchImpl, { KEEPER_ETH_RPC_URLS: `${PRIMARY},${BACKUP}` });
  assert.equal(quiet.status.ethUsdOracle.ethereum.priceUsdWad, String(3_000n * WAD));
  assert.equal(quiet.status.totalReady, 0);
  assert.deepEqual(quiet.built.plans, []);

  // B3: the lagging endpoint alone (PC clock correct): its stale head refuses the price and every item alike
  const alone = await runnerCycle(net(() => lagging).fetchImpl, { KEEPER_ETH_RPC_URLS: PRIMARY });
  const peg = alone.status.keepers.curve_pegkeeper_v2;
  assert.equal(alone.status.ethUsdOracle.ethereum.ok, false, "the $1,000 quote is refused");
  assert.equal(alone.status.ethUsdOracle.ethereum.reason, "ORACLE_HEAD_STALE_BLOCK_TELEMETRY");
  assert.equal(alone.status.ethUsdOracle.ethereum.priceUsdWad, null);
  assert.deepEqual([peg.status, peg.ready], ["idle_fail_closed", 0]);
  assert.deepEqual(alone.built.plans, [], "no plan reaches the signer");
});

test("F1: the price, the pool reads and the simulations of a cycle share ONE endpoint and ONE block hash", async () => {
  const fresh = { label: "fresh", ...backend({ number: 101, usd: 3_000, profit: 50n * WAD }) };
  const n = net(() => fresh);
  const { status, built } = await runnerCycle(n.fetchImpl, { KEEPER_ETH_RPC_URLS: BACKUP });
  assert.equal(status.keepers.curve_pegkeeper_v2.ready, 1);
  assert.equal(status.ethUsdOracle.ethereum.blockHash, fresh.hash);
  assert.equal(status.keepers.curve_pegkeeper_v2.blockHash, fresh.hash);
  assert.deepEqual([...new Set(n.log.filter((r) => r.at).map((r) => r.at))], [fresh.hash], "every pinned read at the cycle scan's hash");
  assert.deepEqual(n.log.map((r) => r.method), ["eth_chainId", "eth_getBlockByNumber", "eth_call", "eth_call", "eth_call", "eth_estimateGas"],
    "open (1 RTT), the attested ETH/USD batch, the attested pool batch, then the simulation pair: the pool scan opens no second scan");
  assert.equal(built.plans.length, 1);
});

test("F1: readChainlinkEthUsd ages updatedAt against the scan block; missing, stale, zero, negative and future values fail closed", async () => {
  const mk = async (feed, head = {}) => {
    const be = backend({ ...head });
    const rpc = makeEvmRpc("https://eth.example.invalid/K", { expectedChainId: 1, retries: 0, fetchImpl: async (_u, init) => {
      const body = JSON.parse(init.body);
      if (body.method === "eth_call" && body.params[0].to === MULTICALL3_ADDRESS.toLowerCase()) {
        const calls = decodeAggregate3Calls(body.params[0].data);
        const rest = isAttested(calls) ? calls.slice(3) : calls;
        const att = isAttested(calls) ? [okWord(1), okWord(be.number), { success: true, returnData: be.parentHash }] : [];
        return jsonReply(body, aggregate3Return([...att, ...rest.map((c) => (c.callData === FEED_SEL.decimals ? okWord(8) : { success: true, returnData: `0x${feed.map(w).join("")}` }))]));
      }
      return be.reply(body);
    } });
    return openScan(rpc, { expectedChainId: 1, nowS: NOW_S });
  };
  const blockTs = NOW_S - 12; // the head is 12 s old: fresh; the price must be aged against IT, not the wall clock
  const round = (answer, updatedAt) => [7, answer, updatedAt, updatedAt, 7];
  const read = async (feed, head = { timestamp: blockTs }) => readChainlinkEthUsd(await mk(feed, head), { feed: FEED, maxAgeS: 3_600 });

  const ok = await read(round(3_000n * 10n ** 8n, blockTs - 3_600));
  assert.deepEqual([ok.ok, ok.ageS, ok.blockTimestamp], [true, 3_600, blockTs], "exactly maxAgeS before the block: accepted");
  assert.equal((await read(round(3_000n * 10n ** 8n, blockTs - 3_601))).reason, "ORACLE_STALE", "one second more, against the block (the wall clock would say 3,613)");
  assert.equal((await read(round(3_000n * 10n ** 8n, blockTs + 1))).reason, "ORACLE_FUTURE_TIMESTAMP", "updated after the block it was read at");
  assert.equal((await read(round(3_000n * 10n ** 8n, 0))).reason, "ORACLE_MISSING_TIMESTAMP");
  assert.equal((await read(round(0, blockTs - 5))).reason, "ORACLE_NON_POSITIVE_ANSWER");
  assert.equal((await read(round((1n << 256n) - 1n, blockTs - 5))).reason, "ORACLE_NON_POSITIVE_ANSWER", "int256 -1");
  assert.equal((await read(round(3_000n * 10n ** 8n, NOW_S - 3_899), { timestamp: NOW_S - 3_890 })).reason, "ORACLE_HEAD_STALE_BLOCK_TELEMETRY", "fresh against a stale block is still stale");
  assert.equal((await read(round(3_000n * 10n ** 8n, NOW_S + 50), { timestamp: NOW_S + 60 })).reason, "ORACLE_HEAD_FUTURE_BLOCK_TIMESTAMP");
  assert.equal((await readChainlinkEthUsd(await mk(round(1, blockTs)), { feed: FEED, maxAgeS: 0 })).reason, "ORACLE_MAX_AGE_INVALID");
  // not a scan, or a scan whose batches cannot attest themselves: no price
  assert.equal((await readChainlinkEthUsd({ eth_call: async () => "0x" }, { feed: FEED })).reason, "ORACLE_UNCONFIGURED");
  const plain = await openScan({
    verifyChainId: async () => 1n,
    eth_getBlockByNumber: async () => ({ number: 5n, hash: hashOf("p"), timestamp: BigInt(NOW_S), baseFeePerGas: 1n }),
    multicall3: async () => [okWord(1), okWord(8)],
  }, { expectedChainId: 1, nowS: NOW_S });
  assert.equal((await readChainlinkEthUsd(plain, { feed: FEED })).reason, "ORACLE_UNATTESTED");
});

test("F1: a scanner handed a price read at another block refuses the whole scan", async () => {
  const be = backend({ profit: 50n * WAD });
  const n = net(() => be);
  const rpc = makeEvmRpc("https://eth.example.invalid/K", { expectedChainId: 1, retries: 0, fetchImpl: n.fetchImpl });
  await assert.rejects(() => scanPeg(rpc, { ethPriceBlockHash: hashOf("another-block") }), /^Error: PRICE_BLOCK_MISMATCH/);
  assert.deepEqual(n.log.map((r) => r.method), ["eth_chainId", "eth_getBlockByNumber"], "refused before any state read");
  assert.equal((await scanPeg(rpc, { ethPriceBlockHash: be.hash })).ready, 1, "the same block: scans");
});

// =====================================================================================================================
// F2 (P1): every scan batch attests chain id, block number and parent hash in-batch, at zero extra round trips
// =====================================================================================================================
test("F2: a load balancer that answers eth_chainId from Ethereum and everything else from Base is refused by the batch itself (reviewer's lead A)", async () => {
  const eth = { label: "eth", ...backend({ chain: 1, number: 101, profit: 0n }) };
  const base = { label: "base", ...backend({ chain: 8453, number: 77, baseFee: 5_000_000n, profit: 50n * WAD }) };
  const n = net((_url, body) => (body.method === "eth_chainId" ? eth : base));
  const rpc = makeEvmRpc("https://lb.example.invalid/v1/KEY", { expectedChainId: 1, retries: 0, fetchImpl: n.fetchImpl });
  await assert.rejects(() => scanPeg(rpc), (err) => /^MULTICALL_ATTESTATION_FAILED: batch executed on chain 8453, scan expects chain 1/.test(err.message) && !err.message.includes("KEY"));
  assert.equal(n.log.filter((r) => r.method === "eth_estimateGas").length, 0, "nothing was simulated on Base state");
  assert.deepEqual(n.log.map((r) => r.method), ["eth_chainId", "eth_getBlockByNumber", "eth_call"]);

  // and a runner cycle on that load balancer: no price, nothing ready, no plan
  const cycle = await runnerCycle(n.fetchImpl, { KEEPER_ETH_RPC_URLS: "https://lb.example.invalid/v1/KEY" });
  assert.equal(cycle.status.ethUsdOracle.ethereum.ok, false);
  assert.equal(cycle.status.totalReady, 0);
  assert.deepEqual(cycle.built.plans, []);
});

test("F2: block number and parent hash are attested too; a failed attestation poisons the scan (nothing more is sent through it)", async () => {
  const honest = backend({ number: 101, profit: 50n * WAD });
  // a backend that serves state for the pinned hash from ANOTHER block (ignores the hash): block 102, other parent
  const wrongBlock = backend({ number: 102, hash: honest.hash, profit: 50n * WAD, ignoreHash: true });
  wrongBlock.parentHash = parentOf(hashOf("other-parent"));
  const sameNumberOtherParent = { ...backend({ number: 101, profit: 50n * WAD, ignoreHash: true }), parentHash: parentOf(hashOf("fork-B")) };
  const route = (served) => net((_url, body) => (body.method === "eth_call" && body.params[0].to === MULTICALL3_ADDRESS.toLowerCase()
    ? { reply: (b) => jsonReply(b, answerBatch(b.params[0].data, served, (calls) => calls.map(() => okWord(1)))) }
    : honest));
  for (const [served, why] of [[wrongBlock, /executed at block 102, scan head is block 101/], [sameNumberOtherParent, /executed on parent 0x9e.*scan head's parent is/]]) {
    const n = route(served);
    const scan = await openScan(makeEvmRpc("https://eth.example.invalid/K", { expectedChainId: 1, retries: 0, fetchImpl: n.fetchImpl }), { expectedChainId: 1, nowS: NOW_S });
    await assert.rejects(() => scan.multicall3([{ target: POOL.address, allowFailure: true, callData: PEG_KEEPER_SELECTORS.estimateCallerProfit }]), why);
    const sent = n.log.length;
    await assert.rejects(() => scan.eth_call({ to: POOL.address, data: "0x" }), /^Error: SCAN_ATTESTATION_FAILED/);
    await assert.rejects(() => scan.multicall3([{ target: POOL.address, allowFailure: true, callData: "0x" }]), /SCAN_ATTESTATION_FAILED/);
    assert.equal(n.log.length, sent, "refused without a request");
  }
});

test("F2: zero extra round trips - the attestation rides inside the data batch (3 + N calls, one eth_call)", async () => {
  const be = backend({ profit: 50n * WAD });
  const n = net(() => be);
  const rpc = makeEvmRpc("https://eth.example.invalid/K", { expectedChainId: 1, retries: 0, fetchImpl: n.fetchImpl });
  const res = await scanPeg(rpc);
  assert.equal(res.ready, 1, "a healthy scan still finds its plan");
  // round 2 of 28d9b0b3 sent exactly these 5 requests for a one-pool scan: open (2, one round trip), batch, sim pair
  assert.deepEqual(n.log.map((r) => r.method), ["eth_chainId", "eth_getBlockByNumber", "eth_call", "eth_call", "eth_estimateGas"]);
  const batch = decodeAggregate3Calls(n.log[2].data);
  assert.equal(batch.length, 3 + 4);
  assert.ok(isAttested(batch), "getChainId, getBlockNumber, getLastBlockHash first");
  assert.deepEqual(batch.slice(0, 3).map((c) => c.allowFailure), [false, false, false]);
});

test("F2: Arbitrum-family chains (Multicall3 block.number is the parent chain's, blockhash is not the L2 parent) are refused, not guessed", async () => {
  assert.deepEqual([...MULTICALL3_ATTESTATION_EXCEPTIONS.keys()], [42161n, 42170n, 421614n]);
  const sent = [];
  const arb = makeEvmRpc("https://arb.example.invalid/K", { expectedChainId: 42161, retries: 0, fetchImpl: async (_u, init) => {
    const body = JSON.parse(init.body);
    sent.push(body.method);
    if (body.method === "eth_chainId") return jsonReply(body, wire(42161));
    if (body.method === "eth_getBlockByNumber") return jsonReply(body, { number: "0x10", hash: hashOf("arb"), parentHash: hashOf("arb-p"), timestamp: wire(NOW_S), baseFeePerGas: "0x1" });
    throw new Error("fixture: nothing else may be sent");
  } });
  const scan = await openScan(arb, { expectedChainId: 42161, nowS: NOW_S });
  await assert.rejects(() => scan.multicall3([{ target: POOL.address, allowFailure: true, callData: "0x" }]), /^Error: MULTICALL_ATTESTATION_UNSUPPORTED: chain 42161/);
  assert.deepEqual(sent, ["eth_chainId", "eth_getBlockByNumber"], "refused before anything was sent");
  // a head without a parent hash cannot be attested either
  const noParent = makeEvmRpc("https://eth.example.invalid/K", { expectedChainId: 1, retries: 0, fetchImpl: async (_u, init) => {
    const body = JSON.parse(init.body);
    if (body.method === "eth_chainId") return jsonReply(body, "0x1");
    if (body.method === "eth_getBlockByNumber") return jsonReply(body, { number: "0x10", hash: hashOf("e"), timestamp: wire(NOW_S), baseFeePerGas: "0x1" });
    throw new Error("fixture: nothing else may be sent");
  } });
  const s2 = await openScan(noParent, { expectedChainId: 1, nowS: NOW_S });
  await assert.rejects(() => s2.multicall3([{ target: POOL.address, allowFailure: true, callData: "0x" }]), /MULTICALL_ATTESTATION_UNSUPPORTED: scan head 16 has no parentHash/);
});

// =====================================================================================================================
// F3 (P2): routing memory keyed by chain id + endpoint list
// =====================================================================================================================
test("F3: clients of two chains over the same URL list keep separate routing memory (reviewer's shared-health repro)", async () => {
  resetFailoverHealth();
  try {
    const DEAD = "https://dead.example.invalid/K0";
    const ETH = "https://eth.example.invalid/K1";
    const BASE = "https://base.example.invalid/K2";
    let clock = 1_000_000;
    let deadHits = 0;
    const fetchImpl = async (url, init) => {
      const body = JSON.parse(init.body);
      if (url === DEAD) {
        deadHits += 1;
        throw new Error("ECONNREFUSED dead");
      }
      const isEth = url === ETH;
      if (body.method === "eth_chainId") return jsonReply(body, isEth ? "0x1" : "0x2105");
      if (body.method === "eth_getBlockByNumber") return jsonReply(body, { number: wire(isEth ? 101 : 77), hash: hashOf(isEth ? "eth-101" : "base-77"), timestamp: wire(NOW_S), baseFeePerGas: wire(GWEI) });
      throw new Error(`unexpected ${body.method}`);
    };
    const ethEvents = [];
    const baseEvents = [];
    const perCycle = [];
    for (let cycle = 0; cycle < 3; cycle++) {
      const before = deadHits;
      const ethRpc = makeFailoverEvmRpc([DEAD, ETH, BASE], { expectedChainId: 1, fetchImpl, now: () => clock, retries: 0, onSwitch: (e) => ethEvents.push(e) });
      const baseRpc = makeFailoverEvmRpc([DEAD, ETH, BASE], { expectedChainId: 8453, fetchImpl, now: () => clock, retries: 0, onSwitch: (e) => baseEvents.push(e) });
      assert.equal(await ethRpc.eth_blockNumber(), 101n);
      assert.equal(await baseRpc.eth_blockNumber(), 77n);
      perCycle.push(deadHits - before);
      clock += 1_000;
    }
    // one failed opening round trip per chain (its chain-id check + head read: 2 requests), once; on 28d9b0b3 the two
    // chains overwrote each other's active endpoint and the dead primary was asked again every cycle: [4, 4, 4]
    assert.deepEqual(perCycle, [4, 0, 0], "the dead primary costs one round trip per chain once, then is remembered per chain");
    assert.equal(ethEvents.filter((e) => !e.kind).length, 1, "one switch for Ethereum (dead -> eth), no flapping");
    assert.equal(baseEvents.filter((e) => !e.kind).length, 1, "one switch for Base (dead -> base)");

    // a Base client's background check of the Ethereum URL never surfaces in an Ethereum client as a refusal
    clock += 60_000;
    const base2 = makeFailoverEvmRpc([ETH, BASE], { expectedChainId: 8453, fetchImpl, now: () => clock, retries: 0 });
    await base2.eth_blockNumber();
    clock += 60_000;
    await base2.eth_blockNumber();
    await tick();
    const leaked = [];
    const eth2 = makeFailoverEvmRpc([ETH, BASE], { expectedChainId: 1, fetchImpl, now: () => clock, retries: 0, onSwitch: (e) => leaked.push(e) });
    assert.equal(await eth2.eth_blockNumber(), 101n);
    // W68 r4: eth2's own cold start compares heads and finds the Base URL on chain 8453 (its own, true notice); nothing
    // the Base client learnt about the Ethereum URL surfaces here, and nothing switches
    assert.deepEqual(leaked.map((e) => [e.kind, e.from, e.reason]), [["endpoint_refused", "https://base.example.invalid/***", "CHAIN_ID_MISMATCH: expected 1, got 8453 from https://base.example.invalid/***"]], "no cross-chain notice, no switch");
    assert.notEqual(failoverHealthKey(1, [ETH, BASE]), failoverHealthKey(8453, [ETH, BASE]));
  } finally {
    resetFailoverHealth();
  }
});

// =====================================================================================================================
// F4 (P2): Sky bark / redo / take plans carry a return-data check
// =====================================================================================================================
test("F4: every Sky plan kind checks its simulated return: bark needs a non-zero auction id, redo / take return nothing", () => {
  const keepers = { sky_bark_redo: { opportunities: [
    { keeper: "sky_dog_bark", ilk: "ETH-A", ilkBytes32: `0x${Buffer.from("ETH-A").toString("hex").padEnd(64, "0")}`, urn: `0x${"aa".repeat(20)}`, action: "SIMULATED_READY", executable: true, grossRewardUsdWad: 100n * WAD, tx: { to: DOG, data: "0x" }, pokeRequired: true, spotterAddress: `0x${"5b".repeat(20)}` },
    { keeper: "sky_clipper_redo", ilk: "ETH-A", clipperAddress: CLIP, auctionId: "1", action: "SIMULATED_READY", executable: true, grossRewardUsdWad: 100n * WAD, tx: { to: CLIP, data: "0x" } },
  ] } };
  const takes = [{ clipper: CLIP, auctionId: 1n, amt: 1n, max: 1n, who: KEEPER, data: "0x", minProfitDaiWad: 3n * WAD }];
  const { plans } = buildKeeperLivePlans({ keepers, ethPriceUsdWad: 3_000n * WAD, beneficiary: KEEPER, takes });
  const bySource = Object.fromEntries(plans.map((p) => [p.source, p]));
  assert.deepEqual(Object.keys(bySource).sort(), ["sky_clipper_redo", "sky_clipper_take", "sky_dog_bark"]);
  for (const p of plans) assert.equal(typeof p.checkReturn, "function", `${p.source} has a return check`);

  const bark = bySource.sky_dog_bark.checkReturn;
  assert.equal(bark("0x"), "NO_AUCTION_ID", "an address without code 'succeeds' with no return: refused");
  assert.equal(bark(`0x${w(0)}`), "ZERO_AUCTION_ID");
  assert.equal(bark(`0x${w(0)}${w(1)}`), "NO_AUCTION_ID", "not exactly one word");
  assert.equal(bark(`0x${w(7)}`), null);
  for (const src of ["sky_clipper_redo", "sky_clipper_take"]) {
    assert.equal(bySource[src].checkReturn("0x"), null, `${src}: Clipper returns nothing on success`);
    assert.equal(bySource[src].checkReturn(`0x${w(1)}`), "UNEXPECTED_RETURN_DATA", `${src}: return data means the target is not a Clipper`);
  }

  // the poke+bark Multicall3 form checks the inner bark result
  const { plans: poked } = applySkyPokeBark({ plans, keepers, spotterAddress: `0x${"5b".repeat(20)}` });
  const pb = poked.find((p) => p.source === "sky_dog_bark");
  assert.equal(pb.to, MULTICALL3_ADDRESS.toLowerCase());
  assert.equal(pb.checkReturn(aggregate3Return([{ success: true, returnData: "0x" }, okWord(9)])), null);
  assert.equal(pb.checkReturn(aggregate3Return([{ success: true, returnData: "0x" }, { success: true, returnData: "0x" }])), "NO_AUCTION_ID");
  assert.equal(pb.checkReturn(aggregate3Return([{ success: true, returnData: "0x" }, okWord(0)])), "ZERO_AUCTION_ID");
  assert.equal(pb.checkReturn("0x"), "NO_AGGREGATE3_RETURN");
  // untouched selectors and units used above
  assert.equal(SKY_SELECTORS.dogIlks.length, 10);
  assert.ok(RAD > RAY);
});
