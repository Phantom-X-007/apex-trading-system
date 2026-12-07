/**
 * W68 keepers_evm scan price trust (Lane B; design: docs/pending/keepers_scan_price_trust.md). A scan RPC can serve a
 * consistent fork inside every clock tolerance (the #731 residual); its block NUMBER passes signerHeadGate's window, so
 * its prices (ETH/USD, PegKeeper reward, Sky auction state, cascade sizing) could price an armed plan that the signer's
 * honest simulation does not revert but that loses money. Fixed by a canonical-block proof at the armed boundary:
 *   - every plan carries (pricedAtBlock, pricedAtBlockHash); the signer's read URLs must answer that hash for that
 *     number on >= 2 DISTINCT providers and none may contradict it (SCAN_BLOCK_NOT_CANONICAL / SCAN_BLOCK_UNCONFIRMED /
 *     SCAN_BLOCK_HASH_UNBOUND), read in the SAME parallel round as the signer head (0 added round trips);
 *   - the breaker's USD divisor (state.ethUsdWad) only moves to a price whose block passed that proof;
 *   - settlement, revert charging and HALT are never blocked by it.
 * Wall clock and HTTP are injected; nothing waits in real time. Throwaway keys, .invalid URLs answered by fixtures.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { GWEI, MULTICALL3_ADDRESS, WAD, makeFailoverEvmRpc, padUint256, resetFailoverHealth } from "../../evm_rpc.mjs";
import { PEG_KEEPER_SELECTORS } from "../../pegkeeper_v2.mjs";
import {
  keeperCascadeSettings,
  keeperDynamicBidSpec,
  loadRunnerConfig,
  openKeeperLive,
  planKeeperCascadeOverdrive,
  readCanonicalBlockHashes,
  runKeeperCycle,
  signerHeadGate,
} from "../../keeper_runner.mjs";
import * as S from "../../evm_live_signer.mjs";
import { answerBatch, parentOf } from "./attested_multicall_fixture.mjs";
import { RPC_URL, RPC_URL_B, armedEnv, createMockEvm, headHashOf, tempDir, writeKeyFile } from "./live_harness.mjs";
import { pegKeeperRow } from "./pegkeeper_membership_fixture.mjs";
import { answerPegKeeperMembership } from "./pegkeeper_membership_fixture.mjs";

const w = (n) => padUint256(BigInt(n));
const wire = (n) => `0x${BigInt(n).toString(16)}`;
const hashOf = (label) => `0x${Buffer.from(label).toString("hex").padEnd(64, "0").slice(0, 64)}`;
const histHash = (n) => hashOf(`honest-${n}`);
const okWord = (v) => ({ success: true, returnData: `0x${w(v)}` });
const MC = MULTICALL3_ADDRESS.toLowerCase();
const FEED = "0x5f4ec3df9cbd43714fe2740f5e3616155c5b8419";
const FEED_SEL = { latestRoundData: "0xfeaf968c", decimals: "0x313ce567" };
const POOL = { id: "pk0", address: "0x1111111111111111111111111111111111111111", lpTokenAddress: "0x2222222222222222222222222222222222222222" };
const RELAY = "https://relay.example.invalid";
const T0 = 1_800_000_000;
const jsonBig = (x) => JSON.stringify(x, (_, v) => (typeof v === "bigint" ? String(v) : v));
const H = (n) => `0x${BigInt(n).toString(16).padStart(64, "0")}`;

function reply(body, payload) {
  return { ok: true, status: 200, headers: new Headers({ "Content-Type": "application/json" }), text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, ...payload }) };
}
const http503 = () => ({ ok: false, status: 503, headers: new Headers(), text: async () => "{}" });

/**
 * One node: head `number` / `hash` at `timestamp`, ETH at `usd`, PegKeeper estimateCallerProfit and update() pay `peg`
 * LP. A numbered block below the head is the honest chain's history (histHash), past it null.
 */
function nodeReply(body, node) {
  const parentHash = parentOf(node.hash);
  const ok = (result) => reply(body, { result });
  switch (body.method) {
    case "eth_chainId": return ok("0x1");
    case "eth_getBlockByNumber": {
      const tag = body.params?.[0];
      if (/^0x[0-9a-fA-F]+$/.test(String(tag)) && BigInt(tag) !== BigInt(node.number)) {
        const n = BigInt(tag);
        return ok(n > BigInt(node.number) ? null : { number: wire(n), hash: histHash(n), parentHash: histHash(n - 1n), timestamp: wire(node.timestamp), baseFeePerGas: wire(25n * GWEI) });
      }
      return ok({ number: wire(node.number), hash: node.hash, parentHash, timestamp: wire(node.timestamp), baseFeePerGas: wire(25n * GWEI) });
    }
    case "eth_getBalance": return ok(wire(WAD));
    case "eth_getTransactionCount": return ok("0x0");
    case "eth_getTransactionReceipt": return ok(null);
    case "eth_estimateGas": return ok(wire(230_000));
    case "eth_call": {
      const tag = body.params[1];
      if (tag && typeof tag === "object" && tag.blockHash !== node.hash) return reply(body, { error: { code: -32000, message: "header not found" } });
      const tx = body.params[0];
      const pkWord = answerPegKeeperMembership(tx, [POOL]); // W69 r2: the armed startup PegKeeper membership proof
      if (pkWord) return ok(pkWord);
      if (String(tx.to).toLowerCase() === MC) {
        return ok(answerBatch(tx.data, { chain: 1, number: node.number, parentHash }, (calls) => calls.map((c) => {
          if (c.target.toLowerCase() === FEED) {
            return c.callData === FEED_SEL.decimals ? okWord(8) : { success: true, returnData: `0x${[100, BigInt(node.usd) * 10n ** 8n, node.timestamp - 5, node.timestamp - 5, 100].map(w).join("")}` };
          }
          if (c.callData === PEG_KEEPER_SELECTORS.estimateCallerProfit) return okWord(node.peg);
          if (c.callData === PEG_KEEPER_SELECTORS.lastChange) return okWord(node.timestamp - 5_000);
          if (c.callData === PEG_KEEPER_SELECTORS.actionDelay) return okWord(900);
          return okWord(10n ** 24n);
        })));
      }
      return ok(`0x${w(node.peg)}`); // PegKeeper.update(beneficiary)
    }
    default: throw new Error(`fixture: ${body.method} must never be sent`);
  }
}

// =====================================================================================================================
// The reviewer's armed fork scenario (Gemini, w68_head_date_adversary 1B), inside every clock tolerance
// =====================================================================================================================
const SCAN_PRIMARY = "https://eth-scan-primary.example.invalid/K0";
const SCAN_BACKUP = "https://eth-scan-backup.example.invalid/K9";
const LIVE_A = "https://eth-live-a.example.invalid/K1";
const LIVE_B = "https://eth-live-b.example.invalid/K2";
/** The honest chain: ETH $3,000, PegKeeper pays 5 LP ($5): below the ~$40 worst-case gas, a net loss. */
const HONEST = { number: 22_000_000, hash: histHash(22_000_000), timestamp: T0, usd: 3_000, peg: 5n * WAD };

/** One armed cycle: the primary scan host is down, the BACKUP scan host serves `scanNode`, the signer hosts `liveNode` (honest). */
async function armedForkCycle(scanNode, liveNode = HONEST) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w68-spt-"));
  const keyFile = path.join(dir, "op.key");
  const authFile = path.join(dir, "auth.key");
  fs.writeFileSync(keyFile, `0x${"11".repeat(32)}\n`, { mode: 0o600 });
  fs.writeFileSync(authFile, `0x${"22".repeat(32)}\n`, { mode: 0o600 });
  const bundles = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    if (url === RELAY) {
      bundles.push(body.params?.[0]?.blockNumber ?? null);
      return reply(body, { result: { bundleHash: hashOf("bundle") } });
    }
    if (url === SCAN_PRIMARY) return http503();
    if (url === SCAN_BACKUP) return nodeReply(body, scanNode);
    if (url === LIVE_A || url === LIVE_B) return nodeReply(body, liveNode);
    throw new Error(`unexpected ${url}`);
  };
  const realFetch = globalThis.fetch;
  globalThis.fetch = fetchImpl;
  resetFailoverHealth();
  try {
    const env = {
      KEEPER_LIVE_ARMED: "1", KEEPER_PRIVATE_KEY_FILE: keyFile, KEEPER_RELAY_AUTH_KEY_FILE: authFile, KEEPER_RELAYS_1: `fb=${RELAY}`,
      KEEPER_ETH_RPC_URLS: `${SCAN_PRIMARY},${SCAN_BACKUP}`, KEEPER_LIVE_RPC_URLS_1: `${LIVE_A},${LIVE_B}`, KEEPER_ETH_USD_FEED: FEED,
      KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([POOL]), KEEPER_STATE_DIR: path.join(dir, "state"),
    };
    const arming = S.resolveLiveArming(env, keeperDynamicBidSpec(env));
    const config = loadRunnerConfig(S.scanPlaneEnv(env, "KEEPER_LIVE_ARMED"), { stateDir: path.join(dir, "state") });
    config.o1LatencyDir = null;
    const breaker = { check: () => ({ ok: true, halted: false }), recordRevert: () => {}, recordSuccess: () => {} };
    const live = await openKeeperLive({ env, config, armedConfig: arming.config, breaker, deps: { now: () => T0 * 1_000, live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } } });
    try {
      const ethRpc = makeFailoverEvmRpc([SCAN_PRIMARY, SCAN_BACKUP], { expectedChainId: 1, fetchImpl, health: new Map(), retries: 0, now: () => T0 * 1_000, monotonicNow: () => 0 });
      const c = await runKeeperCycle({ config, breaker, now: () => T0 * 1_000, live, ethRpc });
      return { c, bundles };
    } finally {
      live.close();
    }
  } finally {
    globalThis.fetch = realFetch;
    resetFailoverHealth();
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

for (const [label, fork, reason] of [
  ["a consistent fork ONE block ahead (+8 s, inside FUTURE_SKEW_S): the signer hosts do not have its block", { number: 22_000_001, hash: hashOf("fork-22000001"), timestamp: T0 + 8, usd: 200, peg: 5n * WAD }, "SCAN_BLOCK_UNCONFIRMED"],
  ["a fork at the SAME height: the signer hosts have another block there", { number: 22_000_000, hash: hashOf("fork-22000000"), timestamp: T0, usd: 200, peg: 5n * WAD }, "SCAN_BLOCK_NOT_CANONICAL"],
]) {
  test(`armed fork repro (reviewer 1B, ported to base): backup scan RPC serves ${label}, priced at $200/ETH; signer RPCs honest -> ${reason}, 0 bundles (base: 1 money-losing bundle)`, async () => {
    const { c, bundles } = await armedForkCycle(fork);
    assert.equal(c.ethUsdOracle.ethereum.blockHash, fork.hash, "the scan admitted the fork (the #731 residual)");
    assert.equal(c.ethUsdOracle.ethereum.priceUsdWad, String(200n * WAD), "and read the fork's $200 ETH");
    assert.equal(c.keepers.curve_pegkeeper_v2.ready, 1, "the fork's $5 reward looks profitable at $200/ETH");
    assert.equal(c.liveExecution.headDriftRefusal?.reason, reason, jsonBig(c.liveExecution));
    assert.deepEqual(c.liveExecution.results.map((r) => [r.source, r.outcome, r.reason]), [["curve_pegkeeper_v2", "SKIPPED", reason]]);
    assert.equal(c.liveExecution.broadcast, 0);
    assert.deepEqual(bundles, [], "no bundle reached the relay");
  });
}

test("armed control: priced on the honest chain (ETH $3,000) the same $5 reward is no opportunity at all (the scanner itself skips it); a $150 reward passes the canonical proof and broadcasts once", async () => {
  const loser = await armedForkCycle(HONEST);
  assert.equal(loser.c.ethUsdOracle.ethereum.priceUsdWad, String(3_000n * WAD));
  assert.equal(loser.c.keepers.curve_pegkeeper_v2.ready, 0, "at the real price the trade is a net loss");
  assert.deepEqual([loser.c.liveExecution.results, loser.bundles], [[], []]);
  const winner = await armedForkCycle({ ...HONEST, peg: 150n * WAD }, { ...HONEST, peg: 150n * WAD });
  assert.equal(winner.c.liveExecution.headDriftRefusal, undefined, jsonBig(winner.c.liveExecution));
  assert.equal(winner.c.liveExecution.broadcast, 1, jsonBig(winner.c.liveExecution.results));
  assert.equal(winner.bundles.length, 1);
});

// =====================================================================================================================
// signerHeadGate + readCanonicalBlockHashes: the proof itself
// =====================================================================================================================
const plan = (n = 100n, extra = {}) => ({ id: `p${n}`, chainId: 1, pricedAtBlock: n, pricedAtBlockHash: H(n), ...extra });
/** probes: [{ provider, blocks: Map(n -> { number, hash } | null) | "throw" }] -> read clients the gate's reader sees. */
const probesOf = (specs) => specs.map((s) => ({
  provider: s.provider,
  call: async (method, params) => {
    assert.equal(method, "eth_getBlockByNumber");
    assert.equal(params[1], false, "header only");
    if (s.blocks === "throw") throw new Error("ECONNRESET");
    const n = BigInt(params[0]);
    const b = s.blocks(n);
    return b === null ? null : { number: wire(b.number ?? n), hash: b.hash };
  },
}));
const honestBlocks = (n) => ({ hash: H(n) });
const gateWith = (specs, plans = [plan()]) => signerHeadGate({
  plans, scanHeads: new Map([[1, 100n]]), readHead: async () => 100n, readBlockHashes: (_cid, nums) => readCanonicalBlockHashes(probesOf(specs), nums),
});
const reasons = (g) => g.refused.map((r) => r.reason);

test("canonical proof: two distinct providers confirming forwards; ANY provider answering another hash refuses SCAN_BLOCK_NOT_CANONICAL even when two others confirm", async () => {
  const ok = await gateWith([{ provider: "alchemy.com", blocks: honestBlocks }, { provider: "infura.io", blocks: honestBlocks }]);
  assert.deepEqual([ok.forward.length, reasons(ok), [...ok.canonical]], [1, [], [`1:100:${H(100n)}`]]);
  const mismatch = await gateWith([
    { provider: "alchemy.com", blocks: honestBlocks }, { provider: "infura.io", blocks: honestBlocks },
    { provider: "quiknode.pro", blocks: () => ({ hash: hashOf("other-100") }) },
  ]);
  assert.deepEqual([mismatch.forward.length, reasons(mismatch)], [0, ["SCAN_BLOCK_NOT_CANONICAL"]]);
  assert.match(mismatch.first.detail, /quiknode\.pro has block 100/);
  // a provider answering ANOTHER block for that number, or a malformed hash, contradicts it as well
  const otherNumber = await gateWith([{ provider: "alchemy.com", blocks: honestBlocks }, { provider: "infura.io", blocks: honestBlocks }, { provider: "x.io", blocks: (n) => ({ number: n + 1n, hash: H(n) }) }]);
  assert.deepEqual(reasons(otherNumber), ["SCAN_BLOCK_NOT_CANONICAL"]);
  const malformed = await gateWith([{ provider: "alchemy.com", blocks: honestBlocks }, { provider: "infura.io", blocks: honestBlocks }, { provider: "x.io", blocks: () => ({ hash: "0x1234" }) }]);
  assert.deepEqual(reasons(malformed), ["SCAN_BLOCK_NOT_CANONICAL"]);
  // case never matters
  const upper = await gateWith([{ provider: "alchemy.com", blocks: (n) => ({ hash: H(n).toUpperCase().replace("0X", "0x") }) }, { provider: "infura.io", blocks: honestBlocks }]);
  assert.equal(upper.forward.length, 1);
});

test("canonical proof: a single provider (two URLs, one registrable domain), missing blocks, failed reads or no reader at all -> SCAN_BLOCK_UNCONFIRMED", async () => {
  const one = await gateWith([{ provider: "alchemy.com", blocks: honestBlocks }, { provider: "alchemy.com", blocks: honestBlocks }]);
  assert.deepEqual([one.forward.length, reasons(one)], [0, ["SCAN_BLOCK_UNCONFIRMED"]]);
  assert.match(one.first.detail, /confirmed by 1 distinct signer provider\(s\), 2 required/);
  const missing = await gateWith([{ provider: "alchemy.com", blocks: honestBlocks }, { provider: "infura.io", blocks: () => null }]);
  assert.deepEqual(reasons(missing), ["SCAN_BLOCK_UNCONFIRMED"]);
  const failed = await gateWith([{ provider: "alchemy.com", blocks: honestBlocks }, { provider: "infura.io", blocks: "throw" }]);
  assert.deepEqual(reasons(failed), ["SCAN_BLOCK_UNCONFIRMED"]);
  // a down provider is tolerated when two others confirm
  const tolerated = await gateWith([{ provider: "alchemy.com", blocks: honestBlocks }, { provider: "infura.io", blocks: honestBlocks }, { provider: "x.io", blocks: "throw" }]);
  assert.equal(tolerated.forward.length, 1);
  const noReader = await signerHeadGate({ plans: [plan()], scanHeads: new Map([[1, 100n]]), readHead: async () => 100n });
  assert.deepEqual(reasons(noReader), ["SCAN_BLOCK_UNCONFIRMED"], "fail closed: no reader is no proof");
  const throwing = await signerHeadGate({ plans: [plan()], scanHeads: new Map([[1, 100n]]), readHead: async () => 100n, readBlockHashes: () => { throw new Error("boom"); } });
  assert.deepEqual(reasons(throwing), ["SCAN_BLOCK_UNCONFIRMED"]);
  // the number window still decides first (its reasons are unchanged), and a plan without a hash is never read
  let asked = [];
  const g = await signerHeadGate({
    plans: [plan(96n), { id: "nohash", chainId: 1, pricedAtBlock: 100n }, plan(100n, { pricedAtBlockHash: "0xabc" })],
    scanHeads: new Map([[1, 100n]]), readHead: async () => 100n, readBlockHashes: async (_cid, nums) => { asked = nums; return new Map(); },
  });
  assert.deepEqual(reasons(g), ["SCAN_SIGNER_HEAD_DRIFT", "SCAN_BLOCK_HASH_UNBOUND", "SCAN_BLOCK_HASH_UNBOUND"]);
  assert.deepEqual(asked, [96n], "only bound plans' blocks are read");
});

test("the ETH/USD price block is proven in the same round even when only another chain has plans; the head is read for every chain with a plan or a price block (review round 2 F1: the price block is gated by its own chain's head); an idle cycle reads nothing", async () => {
  const heads = [];
  const hashes = [];
  const readBlockHashes = async (cid, nums) => {
    hashes.push([cid, nums]);
    return new Map(nums.map((n) => [n, ["a.io", "b.io"].map((provider) => ({ provider, number: n, hash: H(n) }))]));
  };
  const g = await signerHeadGate({
    plans: [{ id: "avax", chainId: 43114, pricedAtBlock: 50n, pricedAtBlockHash: H(50n) }], scanHeads: new Map(),
    readHead: async (cid) => { heads.push(cid); return cid === 1 ? 100n : 50n; }, readBlockHashes, extraBlocks: [{ chainId: 1, number: 100n, hash: H(100n) }],
  });
  assert.deepEqual([g.forward.length, [...g.canonical].sort()], [1, [`1:100:${H(100n)}`, `43114:50:${H(50n)}`]]);
  assert.deepEqual([heads.sort((a, b) => a - b), hashes.sort((a, b) => a[0] - b[0])], [[1, 43114], [[1, [100n]], [43114, [50n]]]]);
  hashes.length = 0;
  const idle = await signerHeadGate({ plans: [], readHead: async () => 1n, readBlockHashes, extraBlocks: [{ chainId: 1, number: 100n, hash: H(100n) }] });
  assert.deepEqual([idle.canonical.size, hashes.length], [0, 0]);
});

test("armed boundary, one provider: openKeeperLive with two signer URLs of ONE registrable domain cannot prove a block -> SCAN_BLOCK_UNCONFIRMED, 0 bundles; two providers forward", async () => {
  for (const [urls, want] of [[["https://a.alchemy.com/v2/K1", "https://b.alchemy.com/v2/K2"], "SCAN_BLOCK_UNCONFIRMED"], [["https://eth.alchemy.com/v2/K1", "https://mainnet.infura.io/v3/K2"], null]]) {
    await withMockKeeper({ urls }, async ({ live, mock, exec }) => {
      const out = await exec(live, mock, honestPrice(mock));
      assert.equal(out.headDriftRefusal?.reason ?? null, want, jsonBig(out));
      assert.equal(out.broadcast, want ? 0 : 1);
    });
  }
});

// =====================================================================================================================
// Armed sessions over the in-memory chain (live_harness): plan sources, the ETH/USD divisor, HALT and settlement
// =====================================================================================================================
const PK_POOL = "0x9999999999999999999999999999999999999991";
const pegOpp = { keeper: "curve_pegkeeper_v2", poolId: "pk", poolAddress: PK_POOL, action: "SIMULATED_READY", executable: true, rewardDecimals: 18, rewardTokenPriceUsdWad: WAD, estimatedCallerProfitRaw: (50n * WAD).toString(), grossRewardUsdWad: 50n * WAD };
const honestPrice = (mock) => ({ number: mock.state.headNumber, hash: headHashOf(mock.state.headNumber) });
const forkPrice = (mock) => ({ number: mock.state.headNumber, hash: hashOf("fork-at-head") });

/** An armed keeper session over createMockEvm; `exec(live, mock, ethPriceAt, extra)` runs one execute with a PegKeeper opportunity. */
async function withMockKeeper({ urls = [RPC_URL, RPC_URL_B], extraEnv = {}, haltFile = null, breakerLog = null, onCall = null } = {}, fn) {
  const dir = tempDir("apex-w68-spt-mock-");
  const mock = createMockEvm({ onCall: onCall ?? (({ to }) => (to === PK_POOL ? { result: `0x${w(50n * WAD)}` } : null)) });
  const fetchImpl = (url, init) => {
    const u = new URL(url);
    return mock.fetchImpl(u.host.endsWith(".invalid") ? url : `${RPC_URL}`, init);
  };
  try {
    const env = armedEnv("KEEPER", { keyFile: writeKeyFile(dir), extra: { KEEPER_STATE_DIR: path.join(dir, "state"), KEEPER_LIVE_RPC_URLS_1: urls.join(","), KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([pegKeeperRow(PK_POOL)]), ...extraEnv } });
    const config = loadRunnerConfig({ ...env, KEEPER_LIVE_ARMED: "0" });
    const breaker = {
      check: () => ({ ok: true, halted: false }),
      recordRevert: (x) => breakerLog?.push(x),
      recordSuccess: () => {},
    };
    const live = await openKeeperLive({ env, config, armedConfig: S.resolveLiveArming(env, keeperDynamicBidSpec(env)).config, breaker, deps: { live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: haltFile ? [haltFile(dir)] : [] } } });
    const exec = (l, m, ethPriceAt, extra = {}) => l.execute({ scanHeads: new Map([[1, m.state.headNumber]]), keepers: { curve_pegkeeper_v2: { baseFeeWei: String(m.state.baseFeeWei), opportunities: [pegOpp] } }, ethPriceUsdWad: 3_000n * WAD, ethPriceAt, ...extra });
    try {
      return await fn({ live, mock, exec, dir, config });
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test("Part D PegKeeper: a PegKeeper plan binds to the ETH/USD read's block; a scanner result on another block than the price's is unbound (SCAN_BLOCK_HASH_UNBOUND), never re-stamped", async () => {
  await withMockKeeper({}, async ({ live, mock }) => {
    const head = mock.state.headNumber;
    const keepers = (blockHash) => ({ curve_pegkeeper_v2: { blockNumber: head.toString(), blockHash, baseFeeWei: String(mock.state.baseFeeWei), opportunities: [pegOpp] } });
    const off = await live.execute({ scanHeads: new Map([[1, head]]), keepers: keepers(hashOf("another-scan")), ethPriceUsdWad: 3_000n * WAD, ethPriceAt: honestPrice(mock) });
    assert.deepEqual(off.results.map((r) => [r.source, r.reason]), [["curve_pegkeeper_v2", "SCAN_BLOCK_HASH_UNBOUND"]]);
    const fork = await live.execute({ scanHeads: new Map([[1, head]]), keepers: keepers(forkPrice(mock).hash), ethPriceUsdWad: 3_000n * WAD, ethPriceAt: forkPrice(mock) });
    assert.deepEqual(fork.results.map((r) => [r.source, r.reason]), [["curve_pegkeeper_v2", "SCAN_BLOCK_NOT_CANONICAL"]]);
    assert.equal(mock.state.relayLog.length, 0);
    const same = await live.execute({ scanHeads: new Map([[1, head]]), keepers: keepers(headHashOf(head)), ethPriceUsdWad: 3_000n * WAD, ethPriceAt: honestPrice(mock) });
    assert.equal(same.broadcast, 1, jsonBig(same.results));
    // no proven price block at all (no read, no static override): the plan carries no block -> refused, never trusted
    const none = await live.execute({ scanHeads: new Map([[1, head + 1n]]), keepers: { curve_pegkeeper_v2: { opportunities: [pegOpp] } }, ethPriceUsdWad: 3_000n * WAD });
    assert.deepEqual(none.results.filter((r) => r.source === "curve_pegkeeper_v2").map((r) => r.reason), ["SCAN_SIGNER_HEAD_UNBOUND"]);
  });
});

test("Part C sky_clipper_take: the owner take, priced with the scan's ETH/USD, binds to that read's block: a forked price block refuses it SCAN_BLOCK_NOT_CANONICAL; the honest one reaches the signer", async () => {
  const CLIPPER = "0x8000000000000000000000000000000000000800";
  const CALLEE = "0x9000000000000000000000000000000000000900";
  const extraEnv = {
    KEEPER_SKY_TAKE_CALLEES: CALLEE,
    KEEPER_SKY_TAKES_JSON: JSON.stringify([{ clipper: CLIPPER, auctionId: "42", amt: "1000000000000000000", max: "3000000000000000000000000000000", who: CALLEE, data: "0x1234", minProfitDaiWad: "25000000000000000000" }]),
  };
  await withMockKeeper({ extraEnv, onCall: () => ({ result: "0x" }) }, async ({ live, mock }) => {
    // the cycle's scan block, as runKeeperCycle hands it over (W69 round 2: its base fee is part of what the gate proves)
    const scanBlocks = new Map([[1, { number: mock.state.headNumber, hash: headHashOf(mock.state.headNumber), baseFeePerGas: mock.state.baseFeeWei }]]);
    const run = (ethPriceAt) => live.execute({ scanHeads: new Map([[1, mock.state.headNumber]]), keepers: {}, ethPriceUsdWad: 3_000n * WAD, ethPriceAt, scanBlocks });
    const fork = await run(forkPrice(mock));
    assert.deepEqual(fork.results.map((r) => [r.source, r.outcome, r.reason]), [["sky_clipper_take", "SKIPPED", "SCAN_BLOCK_NOT_CANONICAL"]]);
    assert.equal(mock.state.readLog.includes("eth_estimateGas"), false, "nothing was simulated for signing");
    const honest = await run(honestPrice(mock));
    assert.equal(honest.results.length, 1);
    assert.equal(honest.results[0].source, "sky_clipper_take");
    assert.ok(!String(honest.results[0].reason ?? "").startsWith("SCAN_"), `the take passed the armed boundary (${jsonBig(honest.results[0])})`);
  });
});

test("Part C external plans: cascade_* and multihop_flash_arb plans without pricedAtBlockHash are refused SCAN_BLOCK_HASH_UNBOUND; the planners carry the hash paired with its number", async () => {
  // planner pairing: the hash travels from the same place as the number (candidate > livePlan > batch); a Sky Clipper
  // snipe's is its input.currentBlockHash
  const lp = { chainId: 1, kind: "EOA", to: "0x00000000000000000000000000000000000000c1", data: "0x12345678", value: 0n };
  const settings = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "1" });
  const src = (extra = {}) => ({
    baseFeeWei: 10n * GWEI, settings,
    candidates: { skyClipper: [{
      id: "clip", clipper: lp.to, gasUnits: 250_000n,
      input: {
        auction: { id: 1n, top: 2_500n * 10n ** 27n, tic: 1_800_000_000n, lot: 10n * WAD, tab: 20_000n * 10n ** 45n, chost: 0n, tail: 3_600n, cusp: 4n * 10n ** 26n },
        calc: { kind: "LinearDecrease", tau: 3_600n },
        pools: [{ kind: "V2", id: "p", reserveIn: 10_000n * WAD, reserveOut: 30_000_000n * WAD, feeBps: 30n }],
        lenders: [{ id: "BALANCER", capacity: 1_000_000n * WAD }],
        nowTs: 1_800_000_600n, currentBlock: 101n, blockTimeSecs: 12n, gasCostWad: 5n * WAD, minNetProfitWad: 1n * WAD, daiUnitsPerEth: 3_000n * WAD, minNetProfitWei: 10n ** 15n,
        ...extra,
      },
      livePlan: lp,
    }] },
  });
  assert.equal(planKeeperCascadeOverdrive(src()).signerPlans[0].pricedAtBlockHash, undefined, "no hash stated: none invented");
  assert.equal(planKeeperCascadeOverdrive(src({ currentBlockHash: H(101) })).signerPlans[0].pricedAtBlockHash, H(101));
  assert.deepEqual([planKeeperCascadeOverdrive({ ...src(), pricedAtBlock: 101n, pricedAtBlockHash: H(1) }).signerPlans[0].pricedAtBlockHash], [H(1)], "the batch's pair applies to a snipe on the same block");

  await withMockKeeper({ extraEnv: { KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ chainId: 1, to: lp.to, selector: "0x12345678", maxValueWei: "0" }]) } }, async ({ live, mock }) => {
    const head = mock.state.headNumber;
    const cascade = { id: "cascade:aaveV3:x", source: "cascade_aaveV3", ...lp, expectedProfitWei: WAD, pricedAtBlock: head };
    const multihop = { id: "multihop_flash_arb:y", source: "multihop_flash_arb", ...lp, expectedProfitWei: WAD, pricedAtBlock: head, l1DataFeeWei: 0n, maxTxCostCapWei: 10n ** 20n };
    const out = await live.execute({ scanHeads: new Map(), keepers: {}, cascadePlans: [cascade, multihop] });
    assert.deepEqual(out.results.map((r) => [r.source, r.reason]).sort(), [["cascade_aaveV3", "SCAN_BLOCK_HASH_UNBOUND"], ["multihop_flash_arb", "SCAN_BLOCK_HASH_UNBOUND"]]);
    const wrong = await live.execute({ scanHeads: new Map(), keepers: {}, cascadePlans: [{ ...cascade, pricedAtBlockHash: hashOf("source-fork") }] });
    assert.deepEqual(wrong.results.map((r) => r.reason), ["SCAN_BLOCK_NOT_CANONICAL"]);
    assert.equal(mock.state.relayLog.length, 0);
    const bound = await live.execute({ scanHeads: new Map(), keepers: {}, cascadePlans: [{ ...cascade, pricedAtBlockHash: headHashOf(head) }] });
    assert.equal(bound.broadcast, 1, jsonBig(bound.results));
  });
  // (the backrun / multi-hop planner's src.pricedAtBlockHash: w68_review_r5 "planners carry pricedAtBlock ...")
});

test("Part B ethUsdWad: the breaker's USD divisor moves only to a price whose block was proven; a fork's $1 ETH never becomes it (base: revert charged at $1, 3000x under)", async () => {
  const charges = [];
  await withMockKeeper({ breakerLog: charges }, async ({ live, mock, exec }) => {
    const a = await exec(live, mock, honestPrice(mock));
    assert.equal(a.broadcast, 1, jsonBig(a.results));
    const hash = S.parseSignedEip1559(mock.bundleTxs()[0]).hash;
    mock.mine(hash, 0); // the transaction reverts on chain: 210,000 gas at 12 gwei
    // next cycle: a forked scan says ETH = $1 (unproven): the revert is still charged, at the last VERIFIED $3,000
    const b = await exec(live, mock, forkPrice(mock), { ethPriceUsdWad: WAD });
    assert.deepEqual(b.results.map((r) => r.reason), ["SCAN_BLOCK_NOT_CANONICAL"]);
    assert.equal(charges.length, 1, "settlement and revert charging ran although the gate refused every plan");
    const gasCostWei = 210_000n * 12n * GWEI;
    assert.equal(charges[0].gasUsdWad, S.weiToUsdUnits(gasCostWei, 3_000_000_000n, 18), "charged at $3,000 (verified), not $1 (fork)");
    assert.notEqual(charges[0].gasUsdWad, S.weiToUsdUnits(gasCostWei, 1_000_000n, 18));
  });
});

test("Part B fail closed: a scan price that was offered but never proven, with no earlier verified one, lets no plan open risk (ETH_USD_UNVERIFIED) even when the plan's own block is canonical; the first proven price clears it", async () => {
  const LP = { chainId: 1, kind: "EOA", to: "0x00000000000000000000000000000000000000c1", data: "0x12345678", value: 0n };
  await withMockKeeper({ extraEnv: { KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ chainId: 1, to: LP.to, selector: "0x12345678", maxValueWei: "0" }]) } }, async ({ live, mock }) => {
    const head = mock.state.headNumber;
    const cascade = { id: "cascade:aaveV3:x", source: "cascade_aaveV3", ...LP, expectedProfitWei: WAD, pricedAtBlock: head, pricedAtBlockHash: headHashOf(head) };
    const unproven = await live.execute({ scanHeads: new Map([[1, head]]), keepers: {}, ethPriceUsdWad: WAD, ethPriceAt: forkPrice(mock), cascadePlans: [cascade] });
    assert.deepEqual(unproven.results.map((r) => [r.source, r.reason]), [["cascade_aaveV3", "ETH_USD_UNVERIFIED"]]);
    assert.equal(unproven.headDriftRefusal.reason, "ETH_USD_UNVERIFIED");
    assert.equal(mock.state.relayLog.length, 0);
    const proven = await live.execute({ scanHeads: new Map([[1, head]]), keepers: {}, ethPriceUsdWad: 3_000n * WAD, ethPriceAt: honestPrice(mock), cascadePlans: [cascade] });
    assert.equal(proven.broadcast, 1, jsonBig(proven.results));
  });
});

test("HALT / settlement never blocked: with the HALT file present and a forked price, nothing is signed, the pending revert is still settled and charged (at the configured native price when no price was ever verified), and the session reports halted", async () => {
  const charges = [];
  const LP = { chainId: 1, kind: "EOA", to: "0x00000000000000000000000000000000000000c1", data: "0x12345678", value: 0n };
  await withMockKeeper({ breakerLog: charges, haltFile: (dir) => path.join(dir, "HALT"), extraEnv: { KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ chainId: 1, to: LP.to, selector: "0x12345678", maxValueWei: "0" }]) } }, async ({ live, mock, dir }) => {
    const head = mock.state.headNumber;
    // a cascade plan with no scan price offered at all (no ETH scan): the divisor stays the configured native price
    const cascade = { id: "cascade:aaveV3:x", source: "cascade_aaveV3", ...LP, expectedProfitWei: WAD, pricedAtBlock: head, pricedAtBlockHash: headHashOf(head) };
    const a = await live.execute({ scanHeads: new Map(), keepers: {}, cascadePlans: [cascade] });
    assert.equal(a.broadcast, 1, jsonBig(a.results));
    mock.mine(S.parseSignedEip1559(mock.bundleTxs()[0]).hash, 0);
    fs.writeFileSync(path.join(dir, "HALT"), "halt\n");
    const b = await live.execute({ scanHeads: new Map([[1, head + 1n]]), keepers: { curve_pegkeeper_v2: { opportunities: [pegOpp] } }, ethPriceUsdWad: WAD, ethPriceAt: forkPrice(mock), cascadePlans: [{ ...cascade, id: "cascade:aaveV3:y" }] });
    assert.equal(b.broadcast, 0);
    assert.equal(charges.length, 1, "the revert was settled and charged");
    assert.equal(charges[0].gasUsdWad, S.weiToUsdUnits(210_000n * 12n * GWEI, 5_000_000_000n, 18), "charged at the configured fallback ($5,000), never skipped, never the fork's $1");
    assert.equal(live.statusFields().liveSigner.halted, true, "HALT still governs the session");
  });
});

// =====================================================================================================================
// Zero added round trips: the canonical-block reads go out in the SAME round as the signer head batch
// =====================================================================================================================
test("0 added sequential round trips: every eth_getBlockByNumber is sent before ANY head batch answers (one parallel round per chain)", async () => {
  const log = [];
  const pending = [];
  const probe = (provider) => ({
    provider,
    call: (method, params) => new Promise((resolve) => {
      log.push(`${provider}:${method}`);
      pending.push(() => resolve(method === "eth_getBlockByNumber" ? { number: params[0], hash: H(BigInt(params[0])) } : null));
    }),
  });
  const probes = [probe("a.io"), probe("b.io")];
  let headAnswered = false;
  const gateP = signerHeadGate({
    plans: [plan(100n), plan(99n)], scanHeads: new Map([[1, 100n]]),
    readHead: () => new Promise((resolve) => { pending.push(() => { headAnswered = true; resolve(100n); }); log.push("head"); }),
    readBlockHashes: (_cid, nums) => readCanonicalBlockHashes(probes, nums),
  });
  await new Promise((r) => setImmediate(r));
  assert.equal(headAnswered, false);
  assert.deepEqual(log.sort(), ["a.io:eth_getBlockByNumber", "a.io:eth_getBlockByNumber", "b.io:eth_getBlockByNumber", "b.io:eth_getBlockByNumber", "head"], "all reads in flight together, before any answer");
  for (const release of pending.splice(0)) release();
  const g = await gateP;
  assert.deepEqual([g.forward.length, g.refused.length], [2, 0]);
});
