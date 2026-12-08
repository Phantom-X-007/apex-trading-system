/**
 * W68 keepers_evm scan price trust, review round 2 (Gemini REQUEST_CHANGES on PR #774 head 5123def7). Each test below
 * is a reviewer repro, ported; each failed on 5123def7.
 *   F1 [P1] extraBlocks (the ETH/USD read's block) skipped SCAN_FAILED / signer head / LEAD / DRIFT: a STALE canonical
 *          block (historical blocks are all canonical) set the breaker's USD divisor, bypassing ETH_USD_UNVERIFIED and
 *          letting the keeper escape its breaker; and the divisor moved BEFORE the cycle's own reconciliation.
 *   F2 [P1] a non-L1 armed chain (Base / Avalanche) without chain 1: the unprobed L1 read could never be proven, so every
 *          plan was refused ETH_USD_UNVERIFIED forever; and recordRevert priced EVERY chain's gas at ETH/USD.
 *   F3 [P1] forwarded plans carried no minBlockNumber: a signer endpoint on a fork one block behind simulated and signed.
 *   F4 [P2] the canonical-block probes never proved their chain id: a URL rerouted to Base contradicted every block.
 *   F5 [P2] malformed inputs: a scanner block without a usable hash was re-stamped (broadcast); a block object with a
 *          bad number read as "no answer" instead of a contradiction.
 * Wall clock and HTTP are injected; nothing waits in real time. Throwaway keys, .invalid URLs answered by fixtures.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { GWEI, MULTICALL3_ADDRESS, WAD, makeFailoverEvmRpc, padUint256, resetFailoverHealth } from "../../evm_rpc.mjs";
import * as R from "../../keeper_runner.mjs";
import * as S from "../../evm_live_signer.mjs";
import { answerBatch, parentOf } from "./attested_multicall_fixture.mjs";
import {
  RPC_URL, RPC_URL_B, SIGNER_HEAD_BATCH, aggregate3WordsReturn, armedEnv, createMockEvm, headHashOf, tempDir, writeKeyFile,
} from "./live_harness.mjs";
import { answerPegKeeperMembership, pegKeeperRow } from "./pegkeeper_membership_fixture.mjs";

const { keeperDynamicBidSpec, loadRunnerConfig, openKeeperLive, readCanonicalBlockHashes, signerHeadGate } = R;
const w = (n) => padUint256(BigInt(n));
const wire = (n) => `0x${BigInt(n).toString(16)}`;
const hashOf = (label) => `0x${Buffer.from(label).toString("hex").padEnd(64, "0").slice(0, 64)}`;
const H = (n) => `0x${BigInt(n).toString(16).padStart(64, "0")}`;
const jsonBig = (x) => JSON.stringify(x, (_, v) => (typeof v === "bigint" ? String(v) : v));
const reasons = (g) => g.refused.map((r) => r.reason);
const usdMicro = (usd) => BigInt(usd) * 1_000_000n;
/** The mock's mined revert: 210,000 gas at 12 gwei. */
const REVERT_WEI = 210_000n * 12n * GWEI;

function reply(body, payload) {
  return { ok: true, status: 200, headers: new Headers({ "Content-Type": "application/json" }), text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, ...payload }) };
}

// =====================================================================================================================
// Armed sessions over the in-memory chain, any chain id, with per-URL routing for adversarial signer endpoints
// =====================================================================================================================
const PK_POOL = "0x9999999999999999999999999999999999999991";
const TO = "0x00000000000000000000000000000000000000c1";
const pegOpp = { keeper: "curve_pegkeeper_v2", poolId: "pk", poolAddress: PK_POOL, action: "SIMULATED_READY", executable: true, rewardDecimals: 18, rewardTokenPriceUsdWad: WAD, estimatedCallerProfitRaw: (50n * WAD).toString(), grossRewardUsdWad: 50n * WAD };
const cascadeOf = (mock, chainId, id = "x", at = mock.state.headNumber) => ({
  id: `cascade:aaveV3:${id}`, source: "cascade_aaveV3", chainId, kind: "EOA", to: TO, data: "0x12345678", value: 0n,
  expectedProfitWei: WAD, pricedAtBlock: at, pricedAtBlockHash: headHashOf(at),
});
const at = (n) => ({ number: n, hash: headHashOf(n) });

async function withSession({ chainId = 1, urls = [RPC_URL, RPC_URL_B], route = null, extraEnv = {}, charges = null } = {}, fn) {
  const dir = tempDir("apex-w68-spt-r2-");
  const mock = createMockEvm({ chainId, onCall: ({ to }) => (to === PK_POOL ? { result: `0x${w(50n * WAD)}` } : null) });
  const fetchImpl = async (url, init) => (route ? await route(url, init, mock) : undefined) ?? mock.fetchImpl(url, init);
  try {
    const env = armedEnv("KEEPER", {
      chainId,
      keyFile: writeKeyFile(dir),
      extra: {
        KEEPER_STATE_DIR: path.join(dir, "state"), [`KEEPER_LIVE_RPC_URLS_${chainId}`]: urls.join(","),
        [`KEEPER_MAX_FEE_GWEI_${chainId}`]: "50", [`KEEPER_MAX_PRIORITY_GWEI_${chainId}`]: "2",
        KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([pegKeeperRow(PK_POOL)]),
        KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ chainId, to: TO, selector: "0x12345678", maxValueWei: "0" }]),
        ...extraEnv,
      },
    });
    const config = loadRunnerConfig({ ...env, KEEPER_LIVE_ARMED: "0" });
    const breaker = { check: () => ({ ok: true, halted: false }), recordRevert: (x) => charges?.push(x), recordSuccess: () => {} };
    const arming = S.resolveLiveArming(env, keeperDynamicBidSpec(env));
    const live = await openKeeperLive({ env, config, armedConfig: arming.config, breaker, deps: { live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } } });
    try {
      return await fn({ live, mock, dir });
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}
const lastTxHash = (mock) => S.parseSignedEip1559(mock.bundleTxs().at(-1)).hash;

// =====================================================================================================================
// F1: extra blocks pass the same freshness gates as a plan's own block
// =====================================================================================================================
const HEAD = 22_000_000n;
const twoProviders = async (_cid, nums) => new Map(nums.map((n) => [n, ["a.io", "b.io"].map((provider) => ({ provider, number: n, hash: H(n) }))]));

test("F1 gate: an extra block is proven only when its chain's scan did not fail, every head was read, and it lies inside the LEAD / DRIFT window (base: any canonical historical block was accepted)", async () => {
  const gate = (extraBlocks, { heads = { 1: HEAD, 8453: 30_000_000n }, scanHeads = new Map([[1, HEAD]]), readHeadLog = [] } = {}) => signerHeadGate({
    plans: [{ id: "p", chainId: 1, pricedAtBlock: HEAD, pricedAtBlockHash: H(HEAD) }],
    scanHeads,
    readHead: async (cid) => {
      readHeadLog.push(cid);
      if (heads[cid] instanceof Error) throw heads[cid];
      return heads[cid];
    },
    readBlockHashes: twoProviders,
    extraBlocks,
  });
  const key = (cid, n) => `${cid}:${n}:${H(n)}`;
  for (const [label, n, ok] of [
    ["block 10,000,000 (canonical, years old)", 10_000_000n, false],
    ["a lagging backup 4 blocks (48 s) old", HEAD - 4n, false],
    ["2 blocks past the signer head", HEAD + 2n, false],
    ["the drift limit (3 blocks)", HEAD - 3n, true],
    ["the one-block propagation lead", HEAD + 1n, true],
    ["the signer head itself", HEAD, true],
  ]) {
    const g = await gate([{ chainId: 1, number: n, hash: H(n) }]);
    assert.equal(g.canonical.has(key(1, n)), ok, `${label}: ${[...g.canonical]}`);
    assert.equal(g.forward.length, 1, "the plan's own proof is unaffected");
  }
  // an extra block on a chain WITHOUT a plan: its head is read in the same round and gates it the same way
  const log = [];
  const other = await gate([{ chainId: 8453, number: 30_000_000n, hash: H(30_000_000n) }], { readHeadLog: log });
  assert.deepEqual([log.sort((a, b) => a - b), other.canonical.has(key(8453, 30_000_000n))], [[1, 8453], true]);
  const stale = await gate([{ chainId: 8453, number: 29_000_000n, hash: H(29_000_000n) }]);
  assert.equal(stale.canonical.has(key(8453, 29_000_000n)), false, "a stale block of a plan-less chain");
  // that chain's head unreadable: the extra is never proven, the other chain's plans still forward
  const unreadable = await gate([{ chainId: 8453, number: 30_000_000n, hash: H(30_000_000n) }], { heads: { 1: HEAD, 8453: new Error("down") } });
  assert.deepEqual([unreadable.canonical.has(key(8453, 30_000_000n)), unreadable.forward.length], [false, 1]);
  // its scan failed this cycle: never proven
  const failed = await gate([{ chainId: 8453, number: 30_000_000n, hash: H(30_000_000n) }], { scanHeads: new Map([[1, HEAD], [8453, { failed: "head refused" }]]) });
  assert.deepEqual([failed.canonical.has(key(8453, 30_000_000n)), failed.forward.length], [false, 1]);
  // and the reason is reported
  assert.deepEqual(failed.extraRefused?.map((e) => e.reason), ["SCAN_FAILED"]);
});

test("F1 armed: a STALE canonical price block (block 10,000,000 at $200/ETH) never verifies the divisor: the cascade plan is refused ETH_USD_UNVERIFIED (base: broadcast, its revert then charged at $200)", async () => {
  await withSession({}, async ({ live, mock }) => {
    const out = await live.execute({ scanHeads: new Map([[1, mock.state.headNumber]]), keepers: {}, ethPriceUsdWad: 200n * WAD, ethPriceAt: at(10_000_000n), cascadePlans: [cascadeOf(mock, 1)] });
    assert.deepEqual(out.results.map((r) => [r.source, r.reason]), [["cascade_aaveV3", "ETH_USD_UNVERIFIED"]], jsonBig(out.results));
    assert.match(out.results[0].detail, /SCAN_SIGNER_HEAD_DRIFT/, "the price block's own refusal is named");
    assert.equal(mock.state.relayLog.length, 0);
  });
});

test("F1 breaker escape: after an honest $3,000 broadcast reverts, a stale canonical $200 price in the next cycle does not cut its charge (base: charged $0.50, 15x under)", async () => {
  const charges = [];
  await withSession({ charges }, async ({ live, mock }) => {
    const head = mock.state.headNumber;
    const a = await live.execute({ scanHeads: new Map([[1, head]]), keepers: { curve_pegkeeper_v2: { baseFeeWei: String(mock.state.baseFeeWei), opportunities: [pegOpp] } }, ethPriceUsdWad: 3_000n * WAD, ethPriceAt: at(head) });
    assert.equal(a.broadcast, 1, jsonBig(a.results));
    mock.mine(lastTxHash(mock), 0);
    await live.execute({ scanHeads: new Map([[1, head]]), keepers: { curve_pegkeeper_v2: { opportunities: [pegOpp] } }, ethPriceUsdWad: 200n * WAD, ethPriceAt: at(head - 1_000n) });
    assert.equal(charges.length, 1);
    assert.equal(charges[0].gasUsdWad, S.weiToUsdUnits(REVERT_WEI, usdMicro(3_000), 18), "charged at the verified $3,000");
  });
});

test("F1 reconcile at the send-time price: a FRESH proven price arriving in the reconciling cycle prices only later reverts, never the one being settled (base: the earlier revert charged at the new $200)", async () => {
  const charges = [];
  await withSession({ charges }, async ({ live, mock }) => {
    const head = mock.state.headNumber;
    const exec = (usd) => live.execute({ scanHeads: new Map([[1, head]]), keepers: {}, ethPriceUsdWad: usd * WAD, ethPriceAt: at(head), cascadePlans: [cascadeOf(mock, 1, `c${usd}`)] });
    assert.equal((await exec(3_000n)).broadcast, 1);
    mock.mine(lastTxHash(mock), 0);
    const b = await exec(200n); // reconciles the $3,000 tx, then broadcasts at $200 (a proven, fresh price)
    assert.equal(b.broadcast, 1, jsonBig(b.results));
    mock.mine(lastTxHash(mock), 0);
    await live.execute({ scanHeads: new Map(), keepers: {} });
    assert.deepEqual(charges.map((c) => c.gasUsdWad), [S.weiToUsdUnits(REVERT_WEI, usdMicro(3_000), 18), S.weiToUsdUnits(REVERT_WEI, usdMicro(200), 18)]);
  });
});

// =====================================================================================================================
// F2: a non-L1 armed chain: the price comes from a probed chain only, and each chain's gas is priced in its own token
// =====================================================================================================================
test("F2 Base armed without chain 1: the unprobed L1 read is ignored (base: ETH_USD_UNVERIFIED on every cycle, forever); the Base feed proven on 8453 prices the breaker, and a forked Base feed still fails closed", async () => {
  const charges = [];
  await withSession({ chainId: 8453, charges }, async ({ live, mock }) => {
    const head = mock.state.headNumber;
    const l1 = { ethPriceUsdWad: 3_000n * WAD, ethPriceAt: { number: 22_000_000n, hash: H(22_000_000n) } };
    for (let i = 0; i < 2; i++) {
      const out = await live.execute({ scanHeads: new Map([[1, 22_000_000n], [8453, head]]), keepers: {}, ...l1, cascadePlans: [cascadeOf(mock, 8453, `l1-${i}`)] });
      assert.equal(out.broadcast, 1, jsonBig(out.results));
      mock.mine(lastTxHash(mock), 1);
    }
    // an L1 keeper plan (the dry-run L1 scan found a PegKeeper) is refused alone: it never refuses the Base plans as
    // SCAN_SIGNER_HEAD_UNREADABLE (chain 1 has no signer head in this session)
    const mixed = await live.execute({ scanHeads: new Map([[1, 22_000_000n], [8453, head]]), keepers: { curve_pegkeeper_v2: { opportunities: [pegOpp] } }, ...l1, cascadePlans: [cascadeOf(mock, 8453, "mixed")] });
    assert.deepEqual(mixed.results.filter((r) => r.outcome === "SKIPPED").map((r) => [r.source, r.reason]), [["curve_pegkeeper_v2", "CHAIN_NOT_ARMED"]], jsonBig(mixed.results));
    assert.equal(mixed.broadcast, 1, jsonBig(mixed.results));
  });
  await withSession({ chainId: 8453, charges }, async ({ live, mock }) => {
    const head = mock.state.headNumber;
    const fork = await live.execute({ scanHeads: new Map([[8453, head]]), keepers: {}, basePriceUsdWad: 3_100n * WAD, basePriceAt: { number: head, hash: hashOf("base-fork") }, cascadePlans: [cascadeOf(mock, 8453, "f")] });
    assert.deepEqual(fork.results.map((r) => r.reason), ["ETH_USD_UNVERIFIED"], "the armed chain's own feed still fails closed");
    const ok = await live.execute({ scanHeads: new Map([[8453, head]]), keepers: {}, basePriceUsdWad: 3_100n * WAD, basePriceAt: at(head), cascadePlans: [cascadeOf(mock, 8453, "b")] });
    assert.equal(ok.broadcast, 1, jsonBig(ok.results));
    mock.mine(lastTxHash(mock), 0);
    await live.execute({ scanHeads: new Map(), keepers: {} });
    // (the OP-stack receipt adds its few-wei L1 data fee to the gas cost)
    assert.equal(charges.length, 1);
    assert.ok(charges[0].gasUsdWad >= S.weiToUsdUnits(REVERT_WEI, usdMicro(3_100), 18) && charges[0].gasUsdWad < S.weiToUsdUnits(REVERT_WEI + 1_000n, usdMicro(3_100), 18), `charged at the Base feed's proven ETH/USD ($3,100): ${charges[0].gasUsdWad}`);
  });
});

test("F2 recordRevert per chain: an Avalanche revert is charged at KEEPER_NATIVE_USD_43114 (base: at ETH/USD or $5,000, 150x over, an instant HALT)", async () => {
  const charges = [];
  await withSession({ chainId: 43114, charges, extraEnv: { KEEPER_NATIVE_USD_43114: "33" } }, async ({ live, mock }) => {
    const out = await live.execute({ scanHeads: new Map(), keepers: {}, cascadePlans: [cascadeOf(mock, 43114)] });
    assert.equal(out.broadcast, 1, jsonBig(out.results));
    mock.mine(lastTxHash(mock), 0);
    await live.execute({ scanHeads: new Map(), keepers: {} });
    assert.deepEqual(charges.map((c) => c.gasUsdWad), [S.weiToUsdUnits(REVERT_WEI, usdMicro(33), 18)]);
  });
});

test("F2 resolver: ETH-gas chains use the proven ETH/USD, other chains only their own KEEPER_NATIVE_USD_<id> (the global only when it is the single armed chain); nothing is priced with another chain's token", () => {
  assert.equal(typeof R.keeperNativeUsdResolver, "function", "keeperNativeUsdResolver is exported");
  const multi = R.keeperNativeUsdResolver({ KEEPER_NATIVE_USD: "3000", KEEPER_NATIVE_USD_43114: "33" }, [1, 8453, 43114, 999]);
  assert.equal(multi(1, 3_200n * WAD), usdMicro(3_200), "proven ETH/USD on L1");
  assert.equal(multi(8453, 3_200n * WAD), usdMicro(3_200), "proven ETH/USD on an ETH-gas rollup");
  assert.equal(multi(8453, null), usdMicro(3_000), "KEEPER_NATIVE_USD prices ETH gas");
  assert.equal(multi(43114, 3_200n * WAD), usdMicro(33), "AVAX gas never at ETH/USD");
  assert.equal(multi(999, 3_200n * WAD), null, "HYPE gas: no price of its own in a multi-chain session");
  assert.equal(R.keeperNativeUsdResolver({ KEEPER_NATIVE_USD: "33" }, [43114])(43114, 3_200n * WAD), usdMicro(33), "single chain: the global is that chain's");
  assert.throws(() => R.keeperNativeUsdResolver({ KEEPER_NATIVE_USD_43114: "abc" }, [43114]), /KEEPER_NATIVE_USD_43114/);
});

test("F2 armed preflight: every armed chain without a proven native/USD scan feed needs KEEPER_NATIVE_USD_<id> (or KEEPER_NATIVE_USD, single chain); ETH-gas chains may use a scanned ETH/USD feed", async () => {
  assert.equal(typeof R.armedChainNativeUsdProblems, "function", "armedChainNativeUsdProblems is exported");
  const probs = (ids, env = {}, config = {}) => R.armedChainNativeUsdProblems({ chains: new Map(ids.map((chainId) => [chainId, { chainId }])) }, { ethRpcUrls: [], baseRpcUrls: [], ethPriceUsdWad: null, ...config }, env);
  const twoEth = { ethRpcUrls: ["https://a.example/1", "https://b.example/2"] };
  assert.match(probs([43114]).join(";"), /ARMED_CHAIN_NEEDS_NATIVE_USD: chain 43114 .*KEEPER_NATIVE_USD_43114/);
  assert.deepEqual(probs([43114], { KEEPER_NATIVE_USD_43114: "33" }), []);
  assert.deepEqual(probs([43114], { KEEPER_NATIVE_USD: "33" }), [], "single chain: the global is accepted");
  assert.match(probs([1, 43114], { KEEPER_NATIVE_USD: "3000" }, twoEth).join(";"), /chain 43114/, "multi-chain: the global never prices AVAX");
  assert.deepEqual(probs([1, 43114], { KEEPER_NATIVE_USD_43114: "33" }, twoEth), []);
  assert.deepEqual(probs([1], {}, twoEth), [], "chain 1 armed with its scan feed");
  assert.deepEqual(probs([8453], {}, { baseRpcUrls: ["https://a.example/1"] }), [], "Base armed with its own scan feed");
  assert.deepEqual(probs([42161, 1], {}, twoEth), [], "an ETH-gas rollup uses the proven ETH/USD");
  assert.match(probs([42161]).join(";"), /chain 42161/, "no feed and no price: refused");
  assert.match(probs([1]).join(";"), /chain 1 /, "chain 1 armed without a scan feed and no price");
  assert.deepEqual(probs([1], { KEEPER_NATIVE_USD: "3000" }), []);
  assert.deepEqual(probs([1, 42161], {}, { ethPriceUsdWad: 3_000n * WAD }), [], "the operator's static ETH price");
  // and main() refuses an armed start with it, before any I/O
  const dir = tempDir("apex-w68-spt-r2-main-");
  try {
    const env = armedEnv("KEEPER", { chainId: 43114, keyFile: writeKeyFile(dir), extra: { KEEPER_STATE_DIR: path.join(dir, "state"), KEEPER_LIVE_RPC_URLS_43114: `${RPC_URL},${RPC_URL_B}`, KEEPER_MAX_FEE_GWEI_43114: "50", KEEPER_MAX_PRIORITY_GWEI_43114: "2" } });
    let err = "";
    const code = await R.main(["--once"], env, { stdout: { write: () => {} }, stderr: { write: (s) => { err += s; } }, fetchImpl: () => { throw new Error("no I/O before the preflight"); } });
    assert.equal(code, 2, err);
    assert.match(err, /ARMED_CHAIN_NEEDS_NATIVE_USD: chain 43114/);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("F2 runner: runKeeperCycle hands the armed session BOTH scanned ETH/USD reads with their blocks (the Base feed on 8453)", async () => {
  const ETH_URL = "https://eth-scan.example.invalid/K0";
  const BASE_URL = "https://base-scan.example.invalid/K1";
  const T0 = 1_800_000_000;
  const node = (chain, number, usd) => ({ chain, number, hash: hashOf(`c${chain}-${number}`), usd });
  const nodes = { [ETH_URL]: node(1, 22_000_000, 3_000), [BASE_URL]: node(8453, 30_000_000, 3_100) };
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    const n = nodes[url];
    if (!n) throw new Error(`unexpected ${url}`);
    const ok = (result) => reply(body, { result });
    if (body.method === "eth_chainId") return ok(wire(n.chain));
    if (body.method === "eth_getBlockByNumber") return ok({ number: wire(n.number), hash: n.hash, parentHash: parentOf(n.hash), timestamp: wire(T0), baseFeePerGas: wire(GWEI) });
    if (body.method === "eth_call" && String(body.params[0].to).toLowerCase() === MULTICALL3_ADDRESS.toLowerCase()) {
      return ok(answerBatch(body.params[0].data, { chain: n.chain, number: n.number, parentHash: parentOf(n.hash) }, (calls) => calls.map((c) => (
        c.callData === "0x313ce567" ? { success: true, returnData: `0x${w(8)}` } : { success: true, returnData: `0x${[100, BigInt(n.usd) * 10n ** 8n, T0 - 5, T0 - 5, 100].map(w).join("")}` }
      ))));
    }
    throw new Error(`fixture: ${body.method}`);
  };
  resetFailoverHealth();
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w68-spt-r2-run-"));
  try {
    const config = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0" });
    config.o1LatencyDir = null;
    let seen = null;
    const live = { execute: async (args) => { seen = args; return { planned: 0, broadcast: 0, results: [] }; }, statusFields: () => ({}), close: () => {} };
    const mk = (url, chainId) => makeFailoverEvmRpc([url], { expectedChainId: chainId, fetchImpl, health: new Map(), retries: 0, now: () => T0 * 1_000, monotonicNow: () => 0 });
    const breaker = { check: () => ({ ok: true, halted: false }), recordRevert: () => {}, recordSuccess: () => {} };
    await R.runKeeperCycle({ config, breaker, now: () => T0 * 1_000, live, ethRpc: mk(ETH_URL, 1), baseRpc: mk(BASE_URL, 8453) });
    assert.ok(seen, "the live session was called");
    const ref = (x) => (x && typeof x === "object" ? [BigInt(x.number), x.hash] : x);
    assert.deepEqual([seen.ethPriceUsdWad, ref(seen.ethPriceAt)], [3_000n * WAD, [22_000_000n, nodes[ETH_URL].hash]]);
    assert.deepEqual([seen.basePriceUsdWad, ref(seen.basePriceAt)], [3_100n * WAD, [30_000_000n, nodes[BASE_URL].hash]]);
  } finally {
    resetFailoverHealth();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// =====================================================================================================================
// F3: forwarded plans never simulate below their priced block
// =====================================================================================================================
test("F3 fork one block behind: the ACTIVE signer endpoint on a fork at N-1 (null for N, counted missing) never simulates or signs: forwarded plans carry minBlockNumber = pricedAtBlock and the signer fails over to a canonical N (base: simulated on the fork)", async () => {
  const P0 = "https://p0.forked.invalid/K0";
  const p0Sims = [];
  const route = async (url, init, mock) => {
    if (url !== P0) return undefined;
    const body = JSON.parse(init.body);
    const N1 = mock.state.headNumber - 1n;
    const forkHash = hashOf(`fork-${N1}`);
    const nowS = BigInt(Math.floor(Date.now() / 1_000));
    const blk = (n, hash) => ({ number: wire(n), hash, parentHash: headHashOf(n - 1n), timestamp: wire(nowS), baseFeePerGas: wire(mock.state.baseFeeWei) });
    if (body.method === "eth_getBlockByNumber") {
      const tag = body.params[0];
      if (tag === "latest") return reply(body, { result: blk(N1, forkHash) });
      const n = BigInt(tag);
      return reply(body, { result: n > N1 ? null : blk(n, n === N1 ? forkHash : headHashOf(n)) });
    }
    if (body.method === "eth_call" && String(body.params[0].data).toLowerCase() === SIGNER_HEAD_BATCH) return reply(body, { result: aggregate3WordsReturn([1n, N1, 0xabcdefn]) });
    // W69 r2: the armed startup PegKeeper membership proof reads every chain-1 client once; it is no plan simulation
    if (body.method === "eth_call" && answerPegKeeperMembership(body.params[0])) return mock.fetchImpl(RPC_URL, init);
    if (body.method === "eth_call" || body.method === "eth_estimateGas") p0Sims.push([body.method, body.params[1]]);
    return mock.fetchImpl(RPC_URL, init);
  };
  await withSession({ urls: [P0, RPC_URL, RPC_URL_B], route }, async ({ live, mock }) => {
    const out = await live.execute({ scanHeads: new Map([[1, mock.state.headNumber]]), keepers: {}, cascadePlans: [cascadeOf(mock, 1)] });
    assert.deepEqual(p0Sims, [], "nothing simulated on the forked endpoint");
    assert.equal(out.broadcast, 1, jsonBig(out.results));
  });
  // the gate stamps it, keeping any higher floor the plan already states
  await withSession({}, async ({ live, mock }) => {
    const head = mock.state.headNumber;
    const sent = [];
    const real = live.session.executePlans;
    live.session.executePlans = (plans) => { sent.push(...plans); return real(plans); };
    await live.execute({ scanHeads: new Map([[1, head]]), keepers: {}, cascadePlans: [cascadeOf(mock, 1, "a", head - 1n), { ...cascadeOf(mock, 1, "b", head - 1n), minBlockNumber: head }] });
    assert.deepEqual(sent.map((p) => [p.id, p.minBlockNumber]), [["cascade:aaveV3:a", head - 1n], ["cascade:aaveV3:b", head]]);
  });
});

// =====================================================================================================================
// F4: the canonical-block probes prove their chain id
// =====================================================================================================================
test("F4 a third signer URL rerouted to Base answers Base's block hash: it is excluded by its chain id, not a contradiction of every block (base: SCAN_BLOCK_NOT_CANONICAL every cycle)", async () => {
  const BASE = "https://rerouted.base.invalid/K3";
  let rerouted = false; // honest at session open (which proves every URL's chain id), rerouted to Base afterwards
  const route = async (url, init, mock) => {
    if (url !== BASE) return undefined;
    if (!rerouted) return mock.fetchImpl(RPC_URL, init);
    const body = JSON.parse(init.body);
    const n = mock.state.headNumber;
    if (body.method === "eth_chainId") return reply(body, { result: "0x2105" });
    if (body.method === "eth_getBlockByNumber") {
      const b = body.params[0] === "latest" ? n : BigInt(body.params[0]);
      return reply(body, { result: { number: wire(b), hash: hashOf(`base-${b}`), timestamp: wire(Math.floor(Date.now() / 1_000)), baseFeePerGas: wire(GWEI) } });
    }
    if (body.method === "eth_call") return reply(body, { result: aggregate3WordsReturn([8453n, n, 0xabcdefn]) });
    return reply(body, { error: { code: -32601, message: "no" } });
  };
  await withSession({ urls: [RPC_URL, RPC_URL_B, BASE], route }, async ({ live, mock }) => {
    rerouted = true;
    const out = await live.execute({ scanHeads: new Map([[1, mock.state.headNumber]]), keepers: {}, cascadePlans: [cascadeOf(mock, 1)] });
    assert.equal(out.headDriftRefusal, undefined, jsonBig(out));
    assert.equal(out.broadcast, 1, jsonBig(out.results));
  });
});

test("F4 readCanonicalBlockHashes asks each probe's own endpoint once (callAt: no failover, no single-URL retry pause)", async () => {
  const probe = (provider) => ({
    provider,
    call: async () => { throw new Error("call() retries a single URL after a pause: never used here"); },
    callAt: async (idx, method, params) => {
      assert.equal(idx, 0);
      assert.equal(method, "eth_getBlockByNumber");
      return { number: params[0], hash: H(BigInt(params[0])) };
    },
  });
  const out = await readCanonicalBlockHashes([probe("a.io"), probe("b.io")], [100n]);
  assert.deepEqual(out.get(100n).map((a) => [a.provider, a.number, a.hash]), [["a.io", 100n, H(100n)], ["b.io", 100n, H(100n)]]);
});

test("F4 readCanonicalBlockHashes with chainId: each probe proves its chain id in the SAME round as its block reads; a probe on another chain (or one that cannot say) is no answer, never a contradiction", async () => {
  const sent = [];
  let release;
  const gate = new Promise((r) => { release = r; });
  const probe = (provider, chainHex) => ({
    provider,
    callAt: async (_idx, method, params) => {
      sent.push(`${provider}:${method}`);
      await gate;
      if (method === "eth_chainId") {
        if (chainHex instanceof Error) throw chainHex;
        return chainHex;
      }
      return { number: params[0], hash: provider === "base.io" ? hashOf("base-block") : H(BigInt(params[0])) };
    },
  });
  const p = readCanonicalBlockHashes([probe("a.io", "0x1"), probe("b.io", "0x1"), probe("base.io", "0x2105"), probe("down.io", new Error("timeout"))], [100n], { chainId: 1 });
  await new Promise((r) => setImmediate(r));
  assert.equal(sent.length, 8, `every chain-id and block read in flight before any answer: ${sent}`);
  release();
  const out = await p;
  assert.deepEqual(out.get(100n).map((a) => [a.provider, a.number, a.hash]), [["a.io", 100n, H(100n)], ["b.io", 100n, H(100n)], ["base.io", null, null], ["down.io", null, null]]);
});

// =====================================================================================================================
// F5: malformed inputs refuse, never repair
// =====================================================================================================================
test("F5a a PegKeeper scan result naming a block without a usable hash (or a hash without a number, or a bad number) is unbound, never re-stamped with the price's block (base: broadcast)", async () => {
  await withSession({}, async ({ live, mock }) => {
    const head = mock.state.headNumber;
    for (const res of [{ blockNumber: head.toString() }, { blockNumber: head.toString(), blockHash: "0x1234" }, { blockHash: headHashOf(head) }, { blockNumber: "zz", blockHash: headHashOf(head) }]) {
      const out = await live.execute({ scanHeads: new Map([[1, head]]), keepers: { curve_pegkeeper_v2: { ...res, opportunities: [pegOpp] } }, ethPriceUsdWad: 3_000n * WAD, ethPriceAt: at(head) });
      assert.deepEqual(out.results.map((r) => [r.source, r.reason]), [["curve_pegkeeper_v2", "SCAN_BLOCK_HASH_UNBOUND"]], `${jsonBig(res)}: ${jsonBig(out.results)}`);
    }
    // under an operator static price (no read to bind to) it carries no block at all
    const st = await live.execute({ scanHeads: new Map([[1, head]]), keepers: { curve_pegkeeper_v2: { blockNumber: head.toString(), opportunities: [pegOpp] } }, ethPriceUsdWad: 3_000n * WAD, ethPriceAt: "STATIC" });
    assert.deepEqual(st.results.map((r) => r.reason), ["SCAN_SIGNER_HEAD_UNBOUND"]);
    assert.equal(mock.state.relayLog.length, 0);
  });
});

test("F5b a signer provider answering a block object with a malformed or missing number contradicts the block (base: read as no answer, the plan forwarded)", async () => {
  for (const bad of [{ number: "garbage", hash: hashOf("other") }, { hash: H(100n) }, { number: "garbage", hash: H(100n) }]) {
    const probes = [
      { provider: "a.io", call: async (_m, p) => ({ number: p[0], hash: H(BigInt(p[0])) }) },
      { provider: "b.io", call: async (_m, p) => ({ number: p[0], hash: H(BigInt(p[0])) }) },
      { provider: "c.io", call: async () => bad },
    ];
    const g = await signerHeadGate({
      plans: [{ id: "p", chainId: 1, pricedAtBlock: 100n, pricedAtBlockHash: H(100n) }], scanHeads: new Map([[1, 100n]]), readHead: async () => 100n,
      readBlockHashes: (_cid, nums) => readCanonicalBlockHashes(probes, nums),
    });
    assert.deepEqual([g.forward.length, reasons(g)], [0, ["SCAN_BLOCK_NOT_CANONICAL"]], jsonBig(bad));
  }
});
