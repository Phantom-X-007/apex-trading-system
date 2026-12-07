/**
 * W68 keepers_evm, cross-vendor review round 6 of PR #731 (reviewed head 74355c2c). Regression tests built on the
 * reviewer's repros (attack_r6.mjs: POC_1A, POC_1B, POC_2A, POC_2B, POC_3):
 *   P1-1  signerHeadGate refuses a plan priced AHEAD of the signer head: pricedAtBlock > signerHead + 1 ->
 *         SCAN_SIGNER_HEAD_AHEAD (a forked / foreign scan URL, or lagging signer hosts on a non-expiring submit mode);
 *         head + 1 (the propagation race) still forwards;
 *   P1-2  the monotonic anchor ALONE never refuses a head other evidence says is current: a second chain-verified host
 *         (distinct hostname) that agrees on its time, or its own current HTTP Date (this PC's wall clock agreeing),
 *         overrides FUTURE_HEAD_ANCHOR and RESETS the anchor to that head; a lone host with no such evidence stays
 *         refused. An anchor-only refusal is never silent: the scan reports it (anchorBlocked, since when) and the
 *         keeper status says healthy=false, headEvidence.anchorBlocked, and freezes heartbeat_ms at the moment the
 *         block began (deploy/fleet_supervisor's deadman restarts it; the anchor is process memory). main() refuses an
 *         armed chain whose SCAN list has fewer than two distinct hosts (ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS);
 *   P2-1  a Sky Clipper cascade candidate is priced at its own input.currentBlock; a stated pricedAtBlock that
 *         disagrees is refused PRICED_AT_BLOCK_MISMATCH.
 * Wall clock, monotonic clock and HTTP Date are injected; nothing waits in real time. Pure node:test, no network: every
 * key is a throwaway test key, every URL is .invalid and answered by a fixture. Nothing is armed outside a test.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import {
  GWEI,
  MULTICALL3_ADDRESS,
  RAY,
  WAD,
  anchorFutureLeadS,
  headEvidenceKey,
  makeFailoverEvmRpc,
  openScan,
  padUint256,
  resetFailoverHealth,
} from "../../evm_rpc.mjs";
import { PEG_KEEPER_SELECTORS } from "../../pegkeeper_v2.mjs";
import { encodeClipperTake } from "../../executor_v3_encoder.mjs";
import {
  SCAN_SIGNER_MAX_HEAD_LEAD_BLOCKS,
  armedChainScanHostProblems,
  keeperCascadeSettings,
  keeperDynamicBidSpec,
  loadRunnerConfig,
  main as runKeeperMain,
  openKeeperLive,
  planKeeperCascadeOverdrive,
  runKeeperCycle,
  signerHeadGate,
} from "../../keeper_runner.mjs";
import * as S from "../../evm_live_signer.mjs";
import { readHeartbeat } from "../../../deploy/fleet_supervisor.mjs";
import { answerBatch, parentOf } from "./attested_multicall_fixture.mjs";
import { RPC_URL, RPC_URL_B, armedEnv, createMockEvm, headHashOf, tempDir, writeKeyFile } from "./live_harness.mjs";
import { answerPegKeeperMembership } from "./pegkeeper_membership_fixture.mjs";

const w = (n) => padUint256(BigInt(n));
const wire = (n) => `0x${BigInt(n).toString(16)}`;
const hashOf = (label) => `0x${Buffer.from(label).toString("hex").padEnd(64, "0").slice(0, 64)}`;
const okWord = (v) => ({ success: true, returnData: `0x${w(v)}` });
const MC = MULTICALL3_ADDRESS.toLowerCase();
const FEED = "0x5f4ec3df9cbd43714fe2740f5e3616155c5b8419";
const FEED_SEL = { decimals: "0x313ce567" };
const POOL = { id: "pk0", address: "0x1111111111111111111111111111111111111111", lpTokenAddress: "0x2222222222222222222222222222222222222222" };
const RELAY = "https://relay.example.invalid";
const T = 1_800_000_000;
const COMET = "0xc3d688b66703497daa19211eedff47f25384cdc3";
const ABSORB_SEL = "0x82cde6e8";
const E6 = 1_000_000n;
const E8 = 100_000_000n;
const breakerOk = () => ({ check: () => ({ ok: true, halted: false }), recordRevert: () => {}, recordSuccess: () => {} });
/** W68 scan price trust: the honest chain's hash of a historical block (the same on every honest host). */
const histHash = (chain, n) => `0x${Buffer.from(`hist-${chain}-${n}`).toString("hex").padEnd(64, "0").slice(0, 64)}`;
const httpDate = (s) => new Date(s * 1_000).toUTCString();

function reply(body, payload, date = null) {
  const headers = new Headers({ "Content-Type": "application/json" });
  if (date) headers.set("Date", date);
  return { ok: true, status: 200, headers, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, ...payload }) };
}

/** One node (the reviewer's fixture): head, ETH at `usd`, PegKeeper pays `pegRewardUsd`; also the signer-head batch. */
function nodeReply(body, node, date = null) {
  const chain = node.chain ?? 1;
  const parentHash = parentOf(node.hash);
  const ok = (result) => reply(body, { result }, date);
  switch (body.method) {
    case "eth_chainId": return ok(wire(chain));
    case "eth_getBlockByNumber": {
      // W68 scan price trust: a numbered block other than the head is history (histHash), past the head it is null
      const tag = body.params?.[0];
      if (/^0x[0-9a-fA-F]+$/.test(String(tag)) && BigInt(tag) !== BigInt(node.number)) {
        const n = BigInt(tag);
        return ok(n > BigInt(node.number) ? null : { number: wire(n), hash: histHash(chain, n), parentHash: histHash(chain, n - 1n), timestamp: wire(node.timestamp), baseFeePerGas: wire(node.baseFeeWei ?? 25n * GWEI) });
      }
      return ok({ number: wire(node.number), hash: node.hash, parentHash, timestamp: wire(node.timestamp), baseFeePerGas: wire(node.baseFeeWei ?? 25n * GWEI) });
    }
    case "eth_getBalance": return ok(wire(WAD));
    case "eth_getTransactionCount": return ok("0x0");
    case "eth_getTransactionReceipt": return ok(null);
    case "eth_estimateGas": return ok(wire(node.estimateGas ?? 230_000));
    case "eth_call": {
      const tag = body.params[1];
      if (tag && typeof tag === "object" && tag.blockHash !== node.hash) return reply(body, { error: { code: -32000, message: "header not found" } }, date);
      const tx = body.params[0];
      const pkWord = answerPegKeeperMembership(tx, [POOL]); // W69 r2: the armed startup PegKeeper membership proof
      if (pkWord) return ok(pkWord);
      if (String(tx.to).toLowerCase() === MC) {
        return ok(answerBatch(tx.data, { chain, number: node.number, parentHash }, (calls) => calls.map((c) => {
          if (c.target.toLowerCase() === FEED) {
            return c.callData === FEED_SEL.decimals ? okWord(8) : { success: true, returnData: `0x${[100, BigInt(node.usd ?? 3_000) * 10n ** 8n, node.timestamp - 5, node.timestamp - 5, 100].map(w).join("")}` };
          }
          if (c.callData === PEG_KEEPER_SELECTORS.estimateCallerProfit) return okWord((node.pegRewardUsd ?? 50n) * WAD);
          if (c.callData === PEG_KEEPER_SELECTORS.lastChange) return okWord(node.timestamp - 5_000);
          if (c.callData === PEG_KEEPER_SELECTORS.actionDelay) return okWord(900);
          return okWord(10n ** 24n);
        })));
      }
      if (node.onCall) return ok(node.onCall(tx));
      return ok(`0x${w((node.pegRewardUsd ?? 50n) * WAD)}`);
    }
    default: throw new Error(`fixture: ${body.method} must never be sent`);
  }
}

function keyFiles(dir) {
  const keyFile = path.join(dir, "op.key");
  const authFile = path.join(dir, "auth.key");
  fs.writeFileSync(keyFile, `0x${"11".repeat(32)}\n`, { mode: 0o600 });
  fs.writeFileSync(authFile, `0x${"22".repeat(32)}\n`, { mode: 0o600 });
  return { keyFile, authFile };
}

/** globalThis.fetch is the scan plane's transport (the failover client has no injected fetch in runKeeperCycle). */
async function withFetch(fetchImpl, fn) {
  const realFetch = globalThis.fetch;
  globalThis.fetch = fetchImpl;
  resetFailoverHealth();
  try {
    return await fn();
  } finally {
    globalThis.fetch = realFetch;
    resetFailoverHealth();
  }
}

/** One armed keeper session (openKeeperLive) over `fetchImpl`; fn({ cycle, bundles, config }). */
async function withArmedKeeper({ env: extraEnv, fetchImpl, nowMs }, fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w68-r6-"));
  const { keyFile, authFile } = keyFiles(dir);
  const bundles = [];
  const wrapped = async (url, init) => {
    const body = JSON.parse(init.body);
    if (url === RELAY) {
      bundles.push(body.params?.[0]?.blockNumber ?? null);
      return reply(body, { result: { bundleHash: hashOf("bundle") } });
    }
    return fetchImpl(url, init, body);
  };
  try {
    return await withFetch(wrapped, async () => {
      const env = {
        KEEPER_LIVE_ARMED: "1", KEEPER_PRIVATE_KEY_FILE: keyFile, KEEPER_RELAY_AUTH_KEY_FILE: authFile, KEEPER_RELAYS_1: `fb=${RELAY}`,
        KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_ETH_USD_FEED: FEED, KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([POOL]),
        KEEPER_STATE_DIR: path.join(dir, "state"), ...extraEnv,
      };
      const arming = S.resolveLiveArming(env, keeperDynamicBidSpec(env));
      const config = loadRunnerConfig(S.scanPlaneEnv(env, "KEEPER_LIVE_ARMED"), { stateDir: path.join(dir, "state") });
      config.o1LatencyDir = null;
      config.cascade = keeperCascadeSettings(env);
      const breaker = breakerOk();
      const live = await openKeeperLive({ env, config, armedConfig: arming.config, breaker, deps: { now: () => nowMs(), live: { fetchImpl: wrapped, lockDir: path.join(dir, "locks"), haltFiles: [] } } });
      try {
        return await fn({ cycle: (opts = {}) => runKeeperCycle({ config, breaker, now: () => nowMs(), live, ...opts }), bundles, config });
      } finally {
        live.close();
      }
    });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

/** A healthy Compound V3 absorb candidate (the reviewer's POC_2A / POC_1B source) priced at `block` on `chainId`. */
function cometCascade(block, { chainId = 1, asset = "WETH", price = 3_000n, debt = 28_000n * E6, collateral = 10n * WAD, minNet = 50n * E6, hash = hashOf(`b-${block}`) } = {}) {
  return {
    baseFeeWei: 25n * GWEI,
    pricedAtBlock: BigInt(block),
    pricedAtBlockHash: hash, // W68 scan price trust: the hash of that block on the source's chain
    candidates: {
      compoundV3: [{
        id: `comet-${block}`,
        input: {
          comet: {
            address: COMET, basePrice: E8, baseScale: E6, storeFrontPriceFactor: WAD / 2n, reserves: 5_000_000n * E6, targetReserves: 20_000_000n * E6,
            assets: [{ asset, price: price * E8, scale: WAD, liquidationFactor: 930_000_000_000_000_000n, collateralReserves: 0n, pools: [{ kind: "V2", id: "p", reserveIn: (asset === "WETH" ? 20_000n : 200_000n) * WAD, reserveOut: (asset === "WETH" ? 60_000_000n : 6_000_000n) * E6, feeBps: 30n }] }],
          },
          borrowers: [{ account: "0xA1", isLiquidatable: true, debtBase: debt, collateral: { [asset]: collateral } }],
          lenders: [{ id: "BALANCER", capacity: 1_000_000n * E6 }],
          absorber: "0xKEEPER", executor: "0xEXEC", baseUnitsPerEth: price * E6, gasPriceWei: 25n * GWEI, minNetProfitBase: minNet,
        },
        livePlan: { chainId, kind: "EOA", to: COMET, data: `${ABSORB_SEL}${"0".repeat(64)}`, value: 0n },
      }],
    },
  };
}

// =====================================================================================================================
// P1-1: a plan priced ahead of the signer head is refused (only the one-block race is admitted)
// =====================================================================================================================
test("r6 P1-1 signerHeadGate: priced at signer head + 1 forwards; head + 2 and a fork 1,000,000 blocks ahead refuse SCAN_SIGNER_HEAD_AHEAD", async () => {
  assert.equal(SCAN_SIGNER_MAX_HEAD_LEAD_BLOCKS, 1n);
  // W68 scan price trust: the plan's hash, confirmed by two distinct providers (the number window is what is tested here)
  const H = (n) => `0x${BigInt(n).toString(16).padStart(64, "0")}`;
  const plan = (pricedAtBlock) => ({ id: `p${pricedAtBlock}`, chainId: 1, pricedAtBlock, pricedAtBlockHash: H(pricedAtBlock) });
  const readBlockHashes = async (_cid, nums) => new Map(nums.map((n) => [n, ["a", "b"].map((provider) => ({ provider, number: n, hash: H(n) }))]));
  const gate = (plans, head) => signerHeadGate({ plans, scanHeads: new Map([[1, 101n]]), readHead: async () => head, readBlockHashes });
  assert.equal((await gate([plan(101n)], 100n)).forward.length, 1, "head + 1: the propagation race forwards");
  assert.equal((await gate([plan(100n)], 100n)).forward.length, 1, "at the head forwards");
  const two = await gate([plan(102n)], 100n);
  assert.deepEqual([two.forward.length, two.first.reason, two.first.signerHead], [0, "SCAN_SIGNER_HEAD_AHEAD", 100n]);
  const fork = await gate([plan(22_000_000n)], 21_000_000n);
  assert.deepEqual([fork.forward.length, fork.first.reason], [0, "SCAN_SIGNER_HEAD_AHEAD"], "signed difference -1,000,000 is no longer 'within 3'");
});

test("r6 P1-1 repro POC_1A via main(): forked scan hosts at 22,000,000 ($1,000 ETH) vs two real signer hosts at 21,000,000 -> SCAN_SIGNER_HEAD_AHEAD, 0 bundles (reviewer: BROADCAST, -$8.72)", async () => {
  const DATE = httpDate(T);
  const FORK_A = "https://anvil-fork.example.invalid/K";
  const FORK_B = "https://anvil-fork-2.example.invalid/K"; // two forked hosts pass the scan-host preflight
  const LIVE_A = "https://mainnet-a.example.invalid/K1";
  const LIVE_B = "https://mainnet-b.example.invalid/K2";
  const forkNode = { number: 22_000_000, hash: hashOf("fork-22m"), timestamp: T, usd: 1_000, baseFeeWei: 10n * GWEI, pegRewardUsd: 15n };
  const realNode = { number: 21_000_000, hash: hashOf("real-21m"), timestamp: T, usd: 3_000, pegRewardUsd: 15n };
  const dir = tempDir("r6-1a-");
  const { keyFile, authFile } = keyFiles(dir);
  const bundles = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    if (url === RELAY) {
      bundles.push(body.params[0].blockNumber);
      return reply(body, { result: { bundleHash: hashOf("b") } }, DATE);
    }
    if (url === FORK_A || url === FORK_B) return nodeReply(body, forkNode, DATE);
    if (url === LIVE_A || url === LIVE_B) return nodeReply(body, realNode, DATE);
    throw new Error(`unexpected url ${url}`);
  };
  try {
    await withFetch(fetchImpl, async () => {
      const out = [];
      const env = {
        KEEPER_LIVE_ARMED: "1", KEEPER_PRIVATE_KEY_FILE: keyFile, KEEPER_RELAY_AUTH_KEY_FILE: authFile,
        KEEPER_ETH_RPC_URLS: `${FORK_A},${FORK_B}`, KEEPER_LIVE_RPC_URLS_1: `${LIVE_A},${LIVE_B}`, KEEPER_RELAYS_1: `fb=${RELAY}`,
        KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_ETH_USD_FEED: FEED, KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([POOL]),
        KEEPER_STATE_DIR: path.join(dir, "state"),
      };
      const code = await runKeeperMain(["--once"], env, {
        now: () => T * 1_000, stdout: { write: (s) => out.push(s) }, stderr: { write: () => {} },
        live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] },
      });
      const doc = JSON.parse(out.join(""));
      assert.equal(code, 0);
      assert.equal(doc.keepers.curve_pegkeeper_v2.ready, 1, "the fork's scan priced a PegKeeper plan");
      assert.deepEqual(
        [doc.liveExecution.headDriftRefusal.reason, doc.liveExecution.headDriftRefusal.pricedAtBlock, doc.liveExecution.headDriftRefusal.signerHead],
        ["SCAN_SIGNER_HEAD_AHEAD", "22000000", "21000000"],
      );
      assert.equal(doc.liveExecution.broadcast, 0);
      assert.deepEqual(bundles, []);
    });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

/** POC_1B: Avalanche (raw eth_sendRawTransaction to a sequencer URL: non-expiring), two signer hosts at `signerBlock`. */
async function runAvaxSequencerCascade({ signerBlock, pricedAtBlock }) {
  const LIVE_A = "https://avax-a.example.invalid/K1";
  const LIVE_B = "https://avax-b.example.invalid/K2";
  const SEQ = "https://avax-seq.example.invalid/S";
  const rawSent = [];
  const node = { chain: 43114, number: signerBlock, hash: hashOf(`avax-${signerBlock}`), timestamp: T, usd: 30, estimateGas: 85_000, onCall: () => "0x" };
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    if (url === SEQ && body.method === "eth_sendRawTransaction") {
      const signed = S.parseSignedEip1559(body.params[0]);
      rawSent.push(signed.hash);
      return reply(body, { result: signed.hash });
    }
    if (url === LIVE_A || url === LIVE_B || url === SEQ) return nodeReply(body, node);
    throw new Error(`unexpected ${url}`);
  };
  const dir = tempDir("r6-1b-");
  try {
    return await withFetch(fetchImpl, async () => {
      const out = [];
      const env = {
        KEEPER_LIVE_ARMED: "1", KEEPER_PRIVATE_KEY_FILE: writeKeyFile(dir), KEEPER_LIVE_CHAIN_IDS: "43114",
        KEEPER_LIVE_RPC_URLS_43114: `${LIVE_A},${LIVE_B}`, KEEPER_SEQUENCER_URLS_43114: SEQ,
        KEEPER_MAX_FEE_GWEI_43114: "100", KEEPER_MAX_PRIORITY_GWEI_43114: "50", KEEPER_MAX_TX_COST_ETH_43114: "0.05", KEEPER_MIN_GAS_ETH_43114: "0.01",
        KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_CASCADE_LIVE_PLANS: "1",
        KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ chainId: 43114, to: COMET, selector: ABSORB_SEL, maxValueWei: "0" }]),
        KEEPER_NATIVE_USD_43114: "30", // review round 2: an armed non-ETH-gas chain prices its own gas token (AVAX)
        KEEPER_STATE_DIR: path.join(dir, "state"),
      };
      const code = await runKeeperMain(["--once"], env, {
        now: () => T * 1_000,
        cascade: cometCascade(pricedAtBlock, { chainId: 43114, asset: "WAVAX", price: 30n, debt: 280n * E6, minNet: 5n * E6, hash: hashOf(`avax-${pricedAtBlock}`) }),
        stdout: { write: (s) => out.push(s) }, stderr: { write: () => {} },
        live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] },
      });
      return { code, doc: JSON.parse(out.join("")), rawSent };
    });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test("r6 P1-1 repro POC_1B: an honest cascade plan at block 105 while BOTH signer hosts lag at 70 on a non-expiring sequencer -> SCAN_SIGNER_HEAD_AHEAD, 0 raw transactions (reviewer: BROADCAST, 1 raw tx)", async () => {
  const { code, doc, rawSent } = await runAvaxSequencerCascade({ signerBlock: 70, pricedAtBlock: 105 });
  assert.equal(code, 0);
  assert.deepEqual([doc.liveExecution.headDriftRefusal.reason, doc.liveExecution.headDriftRefusal.signerHead], ["SCAN_SIGNER_HEAD_AHEAD", "70"]);
  assert.equal(doc.liveExecution.broadcast, 0);
  assert.deepEqual(rawSent, []);
});

test("r6 P1-1 control, W68 scan price trust: priced at signer head + 1 (105 vs 104: the propagation race) passes the number window but the signer hosts do not have block 105 yet -> SCAN_BLOCK_UNCONFIRMED this cycle (never admitted on trust); once they do (105 vs 105) it forwards one raw transaction", async () => {
  const race = await runAvaxSequencerCascade({ signerBlock: 104, pricedAtBlock: 105 });
  assert.equal(race.code, 0);
  assert.deepEqual([race.doc.liveExecution.headDriftRefusal?.reason, race.doc.liveExecution.broadcast, race.rawSent.length], ["SCAN_BLOCK_UNCONFIRMED", 0, 0], JSON.stringify(race.doc.liveExecution));
  const { code, doc, rawSent } = await runAvaxSequencerCascade({ signerBlock: 105, pricedAtBlock: 105 });
  assert.equal(code, 0);
  assert.equal(doc.liveExecution.headDriftRefusal, undefined, JSON.stringify(doc.liveExecution));
  assert.equal(doc.liveExecution.broadcast, 1);
  assert.equal(rawSent.length, 1);
});

// =====================================================================================================================
// P1-2: the anchor alone never refuses a head other evidence says is current; an anchor-only refusal is never silent
// =====================================================================================================================
test("r6 P1-2 repro POC_2A: a 50 s VM pause (monotonic +0.1 s, wall / Date / blocks +50 s) with two Date-accurate hosts -> the next cycle admits and forwards; an hour later still healthy (reviewer: FUTURE_HEAD_ANCHOR wedge for hours)", async () => {
  const HOST_A = "https://eth-a.example.invalid/K1";
  const HOST_B = "https://eth-b.example.invalid/K2";
  let cur = { number: 100, timestamp: T };
  let wallMs = T * 1_000;
  let monoMs = 0;
  const fetchImpl = async (_url, _init, body) => nodeReply(body, { number: cur.number, hash: hashOf(`b-${cur.number}`), timestamp: cur.timestamp }, httpDate(cur.timestamp));
  await withArmedKeeper({
    env: {
      KEEPER_ETH_RPC_URLS: `${HOST_A},${HOST_B}`, KEEPER_LIVE_RPC_URLS_1: `${HOST_A},${HOST_B}`, KEEPER_CASCADE_LIVE_PLANS: "1",
      KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ chainId: 1, to: COMET, selector: ABSORB_SEL, maxValueWei: "0" }]),
    },
    fetchImpl, nowMs: () => wallMs,
  }, async ({ cycle }) => {
    const c1 = await cycle({ monotonicNow: () => monoMs });
    assert.equal(c1.liveExecution.broadcast, 1, "healthy before the pause");
    cur = { number: 104, timestamp: T + 50 };
    wallMs = (T + 50) * 1_000;
    monoMs += 100;
    const c2 = await cycle({ monotonicNow: () => monoMs, cascade: cometCascade(104) });
    assert.equal(c2.ethUsdOracle.ethereum.reason, null, "the oracle reads on the admitted head");
    assert.equal(c2.keepers.curve_pegkeeper_v2.status, "ok");
    assert.equal(c2.liveExecution.headDriftRefusal, undefined, JSON.stringify(c2.liveExecution.headDriftRefusal));
    assert.ok(c2.liveExecution.broadcast >= 1, "the fresh plans forward after the pause");
    assert.deepEqual([c2.healthy, c2.headEvidence.anchorBlocked, c2.heartbeat_ms], [true, null, undefined]);
    // a 120 s pause in total, then an hour of normal running
    cur = { number: 404, timestamp: T + 120 + 3_600 };
    wallMs = cur.timestamp * 1_000;
    monoMs += 3_600_000;
    const c3 = await cycle({ monotonicNow: () => monoMs, cascade: cometCascade(404) });
    assert.equal(c3.ethUsdOracle.ethereum.reason, null);
    assert.ok(c3.liveExecution.broadcast >= 1);
  });
});

test("r6 P1-2 repro POC_2B: a cold-start stale anchor (one host 120 s stale, the other 503, PC clock 120 s slow) recovers on the FIRST cycle after NTP sync with two corroborating, Date-accurate hosts (reviewer: 20.8 h wedge)", async () => {
  const HOST_A = "https://eth-cs-a.example.invalid/K1";
  const HOST_B = "https://eth-cs-b.example.invalid/K2";
  let phase = "open";
  let wallMs = (T - 120) * 1_000;
  let monoMs = 0;
  const fetchImpl = async (url, init, body) => {
    if (phase === "cycle1") {
      if (url === HOST_B && init.headers?.["User-Agent"] === "APEX-Keepers-EVM/1.0") return { ok: false, status: 503, headers: new Headers(), text: async () => "{}" };
      if (url === HOST_A) return nodeReply(body, { number: 91, hash: hashOf("cs-91"), timestamp: T - 120 }, null);
      return nodeReply(body, { number: 101, hash: hashOf("cs-101"), timestamp: T }, httpDate(T));
    }
    const ts = phase === "open" ? T : T + 3;
    const num = phase === "open" ? 101 : 102;
    return nodeReply(body, { number: num, hash: hashOf(`cs-${num}`), timestamp: ts }, httpDate(ts));
  };
  await withArmedKeeper({ env: { KEEPER_ETH_RPC_URLS: `${HOST_A},${HOST_B}`, KEEPER_LIVE_RPC_URLS_1: `${HOST_A},${HOST_B}` }, fetchImpl, nowMs: () => wallMs }, async ({ cycle, bundles }) => {
    phase = "cycle1";
    const c1 = await cycle({ monotonicNow: () => monoMs });
    assert.equal(c1.liveExecution.headDriftRefusal.reason, "SCAN_SIGNER_HEAD_DRIFT", "cycle 1 is still refused by the signer head (91 vs 101)");
    assert.deepEqual(bundles, []);
    phase = "cycle2";
    wallMs = (T + 3) * 1_000;
    monoMs = 3_000;
    const c2 = await cycle({ monotonicNow: () => monoMs });
    assert.equal(c2.ethUsdOracle.ethereum.reason, null);
    assert.deepEqual([c2.keepers.curve_pegkeeper_v2.status, c2.keepers.curve_pegkeeper_v2.ready], ["ok", 1]);
    assert.equal(c2.liveExecution.broadcast, 1);
    assert.equal(c2.healthy, true);
  });
});

/** A fixture chain over `urls` whose heads the test moves; `date: true` adds each response's HTTP Date. */
function movingChain({ date = false } = {}) {
  const st = { number: 100, timestamp: T, perUrl: new Map(), dateOverride: null };
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    const n = st.perUrl.get(url) ?? { number: st.number, timestamp: st.timestamp };
    const d = st.dateOverride ?? (date ? httpDate(n.timestamp) : null);
    return nodeReply(body, { number: n.number, hash: hashOf(`m-${n.number}-${n.timestamp}`), timestamp: n.timestamp }, d);
  };
  return { st, fetchImpl };
}

test("r6 P1-2: two hosts WITHOUT any Date header corroborate a head the anchor calls future (after a 50 s pause) -> admitted (HOSTS) and the anchor is RESET to it; the warm path asks the second host only on that verdict", async () => {
  const net = movingChain();
  const health = new Map();
  let wall = T;
  let mono = 0;
  const asked = [];
  const fetchImpl = async (url, init) => {
    asked.push(url);
    return net.fetchImpl(url, init);
  };
  const mk = () => makeFailoverEvmRpc(["https://a.example.invalid/K", "https://b.example.invalid/K"], { expectedChainId: 1, fetchImpl, health, retries: 0, now: () => wall * 1_000, monotonicNow: () => mono });
  const s1 = await openScan(mk(), { expectedChainId: 1 });
  await s1.multicall3([{ target: POOL.address, allowFailure: true, callData: "0x12345678" }]);
  assert.equal(s1.staleReason, null);
  // warm: one host asked per scan
  asked.length = 0;
  net.st.number = 101;
  net.st.timestamp = T + 12;
  wall = T + 12;
  mono = 12_000;
  assert.equal((await openScan(mk(), { expectedChainId: 1 })).staleReason, null);
  assert.equal(new Set(asked).size, 1, "a warm scan with no anchor verdict asks one host");
  // the pause: chain and wall clock +50 s, monotonic +0.1 s
  asked.length = 0;
  net.st.number = 105;
  net.st.timestamp = T + 62;
  wall = T + 62;
  mono = 12_100;
  const s3 = await openScan(mk(), { expectedChainId: 1 });
  assert.ok(s3.anchorLeadS > anchorFutureLeadS(30), "the anchor alone calls it future");
  assert.deepEqual([s3.staleReason, s3.headEvidence.anchorFutureOverride, s3.anchorBlocked], [null, "HOSTS", null]);
  assert.equal(new Set(asked).size, 2, "the second host was asked because the anchor objected");
  await s3.multicall3([{ target: POOL.address, allowFailure: true, callData: "0x12345678" }]);
  const ev = health.get(headEvidenceKey(1));
  assert.equal(ev.anchorOffsetS, T + 62 - 12.1, "the anchor was reset to the corroborated head");
  assert.equal(ev.maxNumber, 105n);
  // next cycle: no verdict at all
  net.st.number = 106;
  net.st.timestamp = T + 74;
  wall = T + 74;
  mono = 24_100;
  const s4 = await openScan(mk(), { expectedChainId: 1 });
  assert.deepEqual([s4.staleReason, s4.headEvidence.anchorFutureOverride], [null, null]);
});

test("r6 P1-2: one host's own current HTTP Date (the PC wall clock agreeing) overrides the anchor's future verdict and resets it; two URLs on ONE host are one witness", async () => {
  const net = movingChain({ date: true });
  const health = new Map();
  let wall = T;
  let mono = 0;
  const mk = (urls) => makeFailoverEvmRpc(urls, { expectedChainId: 1, fetchImpl: net.fetchImpl, health, retries: 0, now: () => wall * 1_000, monotonicNow: () => mono });
  const s1 = await openScan(mk(["https://one.example.invalid/K"]), { expectedChainId: 1 });
  await s1.multicall3([{ target: POOL.address, allowFailure: true, callData: "0x12345678" }]);
  net.st.timestamp = T + 50;
  net.st.number = 104;
  wall = T + 50;
  mono = 100;
  const s2 = await openScan(mk(["https://one.example.invalid/K"]), { expectedChainId: 1 });
  assert.deepEqual([s2.staleReason, s2.headEvidence.anchorFutureOverride], [null, "HTTP_DATE"]);
  await s2.multicall3([{ target: POOL.address, allowFailure: true, callData: "0x12345678" }]);
  assert.equal(health.get(headEvidenceKey(1)).anchorOffsetS, T + 50 - 0.1);

  // same pause, no Date, two URLs on one hostname: no second witness -> still refused by the anchor alone
  const lone = movingChain();
  const h2 = new Map();
  wall = T;
  mono = 0;
  const mk2 = () => makeFailoverEvmRpc(["https://one.example.invalid/K1", "https://ONE.example.invalid/K2"], { expectedChainId: 1, fetchImpl: lone.fetchImpl, health: h2, retries: 0, now: () => wall * 1_000, monotonicNow: () => mono });
  const l1 = await openScan(mk2(), { expectedChainId: 1 });
  await l1.multicall3([{ target: POOL.address, allowFailure: true, callData: "0x12345678" }]);
  lone.st.timestamp = T + 50;
  lone.st.number = 104;
  wall = T + 50;
  mono = 100;
  const l2 = await openScan(mk2(), { expectedChainId: 1 });
  assert.equal(l2.staleReason, "FUTURE_HEAD_ANCHOR");
  assert.equal(l2.anchorBlocked.reason, "FUTURE_HEAD_ANCHOR");
});

test("r6 P1-2 (round-5 attack kept): a lone forked host with no Date agreement stays FUTURE_HEAD_ANCHOR, withheld, and reported anchorBlocked since its first refusal; an honest head clears the record", async () => {
  const HONEST = "https://honest.example.invalid/K";
  const FORK = "https://anvil-fork.example.invalid/K";
  const st = { fork: { number: 22_000_000, hash: hashOf("fork"), timestamp: T + 86_400 }, honest: { number: 21_000_000, hash: hashOf("honest"), timestamp: T } };
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    return url === FORK ? nodeReply(body, st.fork, null) : nodeReply(body, st.honest, httpDate(st.honest.timestamp));
  };
  const health = new Map();
  let wall = T;
  let mono = 0;
  const mk = (urls) => makeFailoverEvmRpc(urls, { expectedChainId: 1, fetchImpl, health, retries: 0, now: () => wall * 1_000, monotonicNow: () => mono });
  const h = await openScan(mk([HONEST]), { expectedChainId: 1 });
  await h.multicall3([{ target: POOL.address, allowFailure: true, callData: "0x12345678" }]);
  // the PC clock agrees with the fork (wall clock would admit it): only the anchor refuses
  wall = T + 86_400;
  mono = 12_000;
  const f1 = await openScan(mk([FORK]), { expectedChainId: 1 });
  assert.deepEqual([f1.staleReason, f1.evidenceWithheld, f1.headEvidence.anchorFutureOverride], ["FUTURE_HEAD_ANCHOR", true, null]);
  assert.deepEqual([f1.anchorBlocked.reason, f1.anchorBlocked.sinceMs], ["FUTURE_HEAD_ANCHOR", (T + 86_400) * 1_000]);
  await f1.multicall3([{ target: POOL.address, allowFailure: true, callData: "0x12345678" }]);
  assert.equal(health.get(headEvidenceKey(1)).maxNumber, 21_000_000n, "the fork never raised the floor");
  wall += 30;
  mono += 30_000;
  const f2 = await openScan(mk([FORK]), { expectedChainId: 1 });
  assert.deepEqual([f2.anchorBlocked.sinceMs, f2.anchorBlocked.lastMs], [(T + 86_400) * 1_000, (T + 86_430) * 1_000], "since is kept across scans");
  // the honest host (its Date current, the PC clock back in sync) is admitted and clears the record
  wall = T + 43;
  st.honest = { number: 21_000_003, hash: hashOf("honest-3"), timestamp: T + 42 };
  const s = await openScan(mk([HONEST]), { expectedChainId: 1 });
  assert.deepEqual([s.staleReason, s.anchorBlocked], [null, null]);
  assert.equal(health.get(headEvidenceKey(1)).anchorBlocked, null);
});

test("r6 P1-2 STATED RESIDUAL: a lone fork whose own Date AND this PC's wall clock both agree with its +24 h head is admitted at the scan (indistinguishable from a 24 h VM pause on one host); the armed boundary refuses its plans SCAN_SIGNER_HEAD_AHEAD", async () => {
  const FORK = "https://anvil-fork.example.invalid/K";
  const HONEST = "https://honest.example.invalid/K";
  const fork = { number: 22_000_000, hash: hashOf("fork"), timestamp: T + 86_400 };
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    return url === FORK ? nodeReply(body, fork, httpDate(fork.timestamp)) : nodeReply(body, { number: 21_000_000, hash: hashOf("h"), timestamp: T }, httpDate(T));
  };
  const health = new Map();
  let wall = T;
  let mono = 0;
  const mk = (urls) => makeFailoverEvmRpc(urls, { expectedChainId: 1, fetchImpl, health, retries: 0, now: () => wall * 1_000, monotonicNow: () => mono });
  await (await openScan(mk([HONEST]), { expectedChainId: 1 })).multicall3([{ target: POOL.address, allowFailure: true, callData: "0x12345678" }]);
  wall = T + 86_400;
  mono = 12_000;
  const f = await openScan(mk([FORK]), { expectedChainId: 1 });
  assert.deepEqual([f.staleReason, f.headEvidence.anchorFutureOverride], [null, "HTTP_DATE"]);
  const g = await signerHeadGate({ plans: [{ id: "x", chainId: 1, pricedAtBlock: f.block.number }], scanHeads: new Map([[1, f.block.number]]), readHead: async () => 21_000_000n });
  assert.equal(g.first.reason, "SCAN_SIGNER_HEAD_AHEAD");
});

test("r6 P1-2: an anchor-only refusal makes the keeper status unhealthy (headEvidence.anchorBlocked, heartbeat_ms frozen at its start); fleet_supervisor's readHeartbeat then ages it past heartbeatStaleMs", async () => {
  const URL_ONE = "https://lone.example.invalid/K";
  const net = movingChain();
  const dir = tempDir("r6-status-");
  let wallMs = T * 1_000;
  let monoMs = 0;
  try {
    await withFetch(net.fetchImpl, async () => {
      const config = loadRunnerConfig({
        KEEPER_ETH_RPC_URLS: URL_ONE, KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_ETH_USD_FEED: FEED,
        KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([POOL]),
      }, { stateDir: dir });
      config.o1LatencyDir = null;
      const breaker = breakerOk();
      const cycle = () => runKeeperCycle({ config, breaker, now: () => wallMs, monotonicNow: () => monoMs });
      const c1 = await cycle();
      assert.deepEqual([c1.healthy, c1.headEvidence.anchorBlocked, c1.heartbeat_ms], [true, null, undefined]);
      // a lone host, no Date, after a 50 s pause: refused by the anchor alone
      net.st.number = 104;
      net.st.timestamp = T + 50;
      wallMs = (T + 50) * 1_000;
      monoMs = 100;
      const c2 = await cycle();
      assert.equal(c2.ethUsdOracle.ethereum.reason, "ORACLE_HEAD_FUTURE_HEAD_ANCHOR");
      assert.equal(c2.healthy, false);
      assert.deepEqual(c2.unhealthyReasons, ["HEAD_ANCHOR_BLOCKED"]);
      assert.deepEqual([c2.headEvidence.anchorBlocked["1"].reason, c2.headEvidence.anchorBlocked["1"].sinceMs], ["FUTURE_HEAD_ANCHOR", (T + 50) * 1_000]);
      assert.equal(c2.heartbeat_ms, (T + 50) * 1_000);
      // 3 minutes later: still blocked, the heartbeat stamp has not moved; updatedUtc has
      net.st.number = 119;
      net.st.timestamp = T + 230;
      wallMs = (T + 230) * 1_000;
      monoMs = 180_100;
      const c3 = await cycle();
      assert.deepEqual([c3.healthy, c3.heartbeat_ms, c3.updatedUtc], [false, (T + 50) * 1_000, new Date((T + 230) * 1_000).toISOString()]);
      const hb = readHeartbeat(path.join(dir, "keeper_status.json"), (T + 230) * 1_000);
      assert.deepEqual([hb.ok, hb.source, hb.age_ms], [true, "heartbeat_ms", 180_000]);
      assert.ok(hb.age_ms > 120_000, "past the supervisor's default heartbeatStaleMs: its deadman stops and restarts the keeper (the anchor is process memory)");
    });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("r6 P1-2c: armed main() needs two distinct SCAN hosts on each armed chain it scans (ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS, before any I/O); a chain with no scan list has no scan plane", async () => {
  const armed = (ids) => ({ chains: new Map(ids.map((id) => [id, { chainId: id, readRpcUrls: [] }])) });
  const cfg = (eth, base = []) => ({ ethRpcUrls: eth, baseRpcUrls: base });
  assert.deepEqual(armedChainScanHostProblems(armed([1]), cfg(["https://a.example.invalid/K", "https://b.example.invalid/K"])), []);
  assert.match(armedChainScanHostProblems(armed([1]), cfg(["https://a.example.invalid/K"]))[0], /^ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS: chain 1: 1 distinct scan RPC host\(s\); set KEEPER_ETH_RPC_URLS/);
  assert.equal(armedChainScanHostProblems(armed([1]), cfg(["https://a.example.invalid/K1", "https://A.example.invalid/K2"])).length, 1, "two keys on one host are one provider");
  assert.match(armedChainScanHostProblems(armed([8453]), cfg([], ["https://base.example.invalid/K"]))[0], /chain 8453: .*KEEPER_BASE_RPC_URLS/);
  assert.deepEqual(armedChainScanHostProblems(armed([1, 43114]), cfg([])), [], "no scan list: no scan plane to corroborate");
  assert.deepEqual(armedChainScanHostProblems(armed([43114]), cfg(["https://a.example.invalid/K"])), [], "chain 1 is not armed: its scan is not checked here");

  const dir = tempDir("r6-pre-");
  try {
    const errs = [];
    let fetched = 0;
    const env = armedEnv("KEEPER", {
      keyFile: writeKeyFile(dir),
      extra: { KEEPER_STATE_DIR: path.join(dir, "state"), KEEPER_LIVE_RPC_URLS_1: "https://rpc.live.invalid/K1,https://rpc2.live.invalid/K2", KEEPER_ETH_RPC_URLS: "https://scan.example.invalid/SCAN_SECRET_TOKEN" },
    });
    const code = await runKeeperMain(["--once"], env, { stderr: { write: (s) => errs.push(s) }, stdout: { write: () => {} }, live: { fetchImpl: async () => { fetched += 1; throw new Error("no I/O"); } } });
    assert.equal(code, 2);
    assert.match(errs.join(""), /LIVE_ARMED_REFUSED: armed preflight failed: ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS: chain 1/);
    assert.equal(fetched, 0);
    assert.ok(!errs.join("").includes("SCAN_SECRET_TOKEN"));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("r6 one-liner: the failover client's 'future' preference uses the scan's maxHeadAgeS (a 60 s scan does not demote a head leading the anchor by 60 s)", async () => {
  const net = movingChain();
  const health = new Map();
  let wall = T;
  let mono = 0;
  const A = "https://a.example.invalid/K";
  const B = "https://b.example.invalid/K";
  const mk = (urls) => makeFailoverEvmRpc(urls, { expectedChainId: 1, fetchImpl: net.fetchImpl, health, retries: 0, now: () => wall * 1_000, monotonicNow: () => mono });
  await (await openScan(mk([A]), { expectedChainId: 1 })).multicall3([{ target: POOL.address, allowFailure: true, callData: "0x12345678" }]);
  // A leads the anchor by 60 s (block 105); B, first in the list, lags two blocks (beyond the one-block order preference)
  wall = T + 60;
  mono = 0;
  net.st.perUrl.set(A, { number: 105, timestamp: T + 60 });
  net.st.perUrl.set(B, { number: 103, timestamp: T + 36 });
  const s60 = await openScan(mk([B, A]), { expectedChainId: 1, maxHeadAgeS: 60 });
  assert.equal(s60.block.number, 105n, "anchorFutureLeadS(60) = 75 s: the fresher head is not future-dated");
  assert.equal(s60.staleReason, null);
});

// =====================================================================================================================
// P2-1: a Sky Clipper candidate is priced at its own input.currentBlock
// =====================================================================================================================
const CLIPPER = "0xc1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1";
const CALLEE = "0xca11eeca11eeca11eeca11eeca11eeca11eeca11";
const TAKE_DATA = encodeClipperTake({ id: 1n, amt: 10n * WAD, max: 2_500n * RAY, who: CALLEE, data: "0x" });
const clipperCand = (currentBlock, daiUnitsPerEth, extra = {}) => ({
  id: `clip-${currentBlock}`,
  clipper: CLIPPER,
  gasUnits: 250_000n,
  input: {
    auction: { id: 1n, top: 2_500n * RAY, tic: 1_800_000_000n, lot: 10n * WAD, tab: 20_000n * 10n ** 45n, chost: 0n, tail: 3_600n, cusp: (4n * RAY) / 10n },
    calc: { kind: "LinearDecrease", tau: 3_600n },
    pools: [{ kind: "V2", id: "p", reserveIn: 10_000n * WAD, reserveOut: 30_000_000n * WAD, feeBps: 30n }],
    lenders: [{ id: "BALANCER", capacity: 1_000_000n * WAD }],
    nowTs: 1_800_000_600n, currentBlock, currentBlockHash: headHashOf(currentBlock), blockTimeSecs: 12n, gasCostWad: 5n * WAD, minNetProfitWad: 1n * WAD, daiUnitsPerEth, minNetProfitWei: 1_000_000_000_000_000n,
  },
  livePlan: { chainId: 1, kind: "EOA", to: CLIPPER, data: TAKE_DATA, value: 0n },
  ...extra,
});

test("r6 P2-1 repro POC_3 (planner): a Sky Clipper candidate is priced at its input.currentBlock; a stale one inside a fresher batch is refused PRICED_AT_BLOCK_MISMATCH (reviewer: stamped 101)", () => {
  const settings = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "1" });
  const healthy = planKeeperCascadeOverdrive({ baseFeeWei: 25n * GWEI, settings, candidates: { skyClipper: [clipperCand(101n, 3_000n * WAD)] } });
  assert.deepEqual(healthy.signerPlans.map((p) => p.pricedAtBlock), [101n], "no stated block needed: input.currentBlock is the plan's block");
  const stale = planKeeperCascadeOverdrive({ baseFeeWei: 10n * GWEI, pricedAtBlock: 101n, settings, candidates: { skyClipper: [clipperCand(70n, 1_000n * WAD)] } });
  assert.deepEqual(stale.signerPlans, []);
  assert.deepEqual(stale.rejected.map((r) => [r.id, r.reason]), [["skyClipper:clip-70", "PRICED_AT_BLOCK_MISMATCH"]]);
  for (const extra of [{ pricedAtBlock: 100n }, { pricedAtBlock: 101 }]) {
    const r = planKeeperCascadeOverdrive({ baseFeeWei: 25n * GWEI, settings, candidates: { skyClipper: [clipperCand(101n, 3_000n * WAD, extra)] } });
    assert.deepEqual([r.signerPlans.length, r.rejected[0]?.reason], [0, "PRICED_AT_BLOCK_MISMATCH"], JSON.stringify(String(extra.pricedAtBlock)));
  }
  const lp = clipperCand(101n, 3_000n * WAD);
  lp.livePlan = { ...lp.livePlan, pricedAtBlock: 99n };
  assert.equal(planKeeperCascadeOverdrive({ baseFeeWei: 25n * GWEI, settings, candidates: { skyClipper: [lp] } }).rejected[0].reason, "PRICED_AT_BLOCK_MISMATCH");
  const agree = planKeeperCascadeOverdrive({ baseFeeWei: 25n * GWEI, pricedAtBlock: 101n, settings, candidates: { skyClipper: [clipperCand(101n, 3_000n * WAD, { pricedAtBlock: 101n })] } });
  assert.deepEqual(agree.signerPlans.map((p) => p.pricedAtBlock), [101n], "every stated block agreeing: forwarded at it");
});

test("r6 P2-1 repro POC_3 (armed, signer head 101): the healthy candidate forwards; the stale one (input.currentBlock 70 in a batch stamped 101) sends 0 bundles (reviewer: 4 bundles)", async () => {
  const settings = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "1" });
  const dir = tempDir("r6-3-");
  const mock = createMockEvm({ chainId: 1, headNumber: 101n, baseFeeWei: 25n * GWEI, estimateGas: 250_000n, onCall: () => ({ result: "0x" }) });
  try {
    await withFetch(mock.fetchImpl, async () => {
      const env = armedEnv("KEEPER", {
        chainId: 1,
        keyFile: writeKeyFile(dir),
        extra: {
          KEEPER_STATE_DIR: path.join(dir, "state"), KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_SKY_TAKE_CALLEES: CALLEE,
          KEEPER_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}`, // W68 scan price trust: two providers prove the snapshot block
          KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ chainId: 1, to: CLIPPER, selector: TAKE_DATA.slice(0, 10), maxValueWei: "0" }]),
        },
      });
      const config = loadRunnerConfig({ ...env, KEEPER_LIVE_ARMED: "0" });
      config.o1LatencyDir = null;
      config.cascade = settings;
      const breaker = breakerOk();
      const live = await openKeeperLive({ env, config, armedConfig: S.resolveLiveArming(env, keeperDynamicBidSpec(env)).config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } } });
      const sent = () => mock.state.relayLog.filter((e) => e.method === "eth_sendBundle").length;
      try {
        const cStale = await runKeeperCycle({ config, breaker, live, cascade: { baseFeeWei: 10n * GWEI, pricedAtBlock: 101n, candidates: { skyClipper: [clipperCand(70n, 1_000n * WAD)] } }, now: () => T * 1_000 });
        assert.equal(cStale.liveExecution.broadcast, 0);
        assert.equal(sent(), 0);
        assert.equal(cStale.cascadeOverdrive.rejected[0].reason, "PRICED_AT_BLOCK_MISMATCH");
        const cHealthy = await runKeeperCycle({ config, breaker, live, cascade: { baseFeeWei: 25n * GWEI, candidates: { skyClipper: [clipperCand(101n, 3_000n * WAD)] } }, now: () => T * 1_000 });
        assert.equal(cHealthy.liveExecution.headDriftRefusal, undefined, JSON.stringify(cHealthy.liveExecution.headDriftRefusal));
        assert.equal(cHealthy.liveExecution.broadcast, 1, "reviewer: refused SCAN_SIGNER_HEAD_UNBOUND");
        assert.ok(sent() > 0);
      } finally {
        live.close();
      }
    });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
