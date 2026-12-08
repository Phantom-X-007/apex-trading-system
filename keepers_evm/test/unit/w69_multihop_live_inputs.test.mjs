/**
 * W69 (Lane B): the standalone multi-hop flash-arb planner gets real inputs (multihop_live_source.mjs).
 *
 * Before: main() passed `backrunMultihop: null`, so the planner never ran in production. Now, with
 * KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS=1 and KEEPER_BACKRUN_MULTIHOP_POOLS_FILE set, its pools, lender liquidity, base fee
 * and pricedAtBlock / pricedAtBlockHash come from ONE attested Multicall3 batch at the cycle's Ethereum scan block.
 * With the flag at 0 nothing is read and the cycle is exactly as before.
 * Offline: every RPC and relay is an in-memory mock; nothing is signed with a real key or sent.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";

import { tickToSqrtPriceX96 } from "../../../univ4_fluid_bot/flashloan_optimal_sizer.mjs";
import * as E from "../../executor_v3_encoder.mjs";
import * as S from "../../evm_live_signer.mjs";
import { GWEI, MULTICALL3_ADDRESS, createKeeperBreaker, makeFailoverEvmRpc, openScan, padAddress, padUint256, resetFailoverHealth } from "../../evm_rpc.mjs";
import {
  CHAINLINK_ETH_USD_MAINNET, keeperBackrunMultihopSettings, keeperCascadeSettings, keeperDynamicBidSpec, loadRunnerConfig, main, openKeeperLive,
  planKeeperBackrunMultihopOverdrive, planKeeperCascadeOverdrive, rankKeeperOverdrivePlans, runKeeperCycle,
} from "../../keeper_runner.mjs";
import {
  MULTIHOP_SELECTORS, createMultihopLiveSource, keeperLiveOverdriveSources, parseMultihopPoolRegistry,
} from "../../multihop_live_source.mjs";
import { answerBatch, parentOf, signerSeesScan } from "./attested_multicall_fixture.mjs";
import { RPC_URL, RPC_URL_B, armedEnv, createMockEvm, headHashOf, tempDir, writeKeyFile } from "./live_harness.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const W = 10n ** 18n;
const DAI = "0x6b175474e89094c44da98b954eedeac495271d0f";
const WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2";
const POOL_A = A(0xaaa1); // DAI/WETH 0.05 %, tick spacing 10: DAI cheap in WETH
const POOL_B = A(0xbbb2); // DAI/WETH 0.30 %, tick spacing 60: DAI ~2 % dearer in WETH (the dislocation)
const ROUTER = A(0x3301);
const MORPHO = A(0xb0b);
const EXECUTOR = A(0xe9e9);
const HEAD = 20_000_000n; // the mock signer chain's head: the scan block the plans are priced at
const L = 10n ** 24n;
const REGISTRY = {
  chainId: 1, anchor: "WETH", maxHops: 2,
  tokens: { DAI: { address: DAI, decimals: 18 }, WETH: { address: WETH, decimals: 18 } },
  pools: [
    { id: POOL_A, kind: "v3", token0: "DAI", token1: "WETH", feePpm: 500, router: ROUTER },
    { id: POOL_B, kind: "v3", token0: "DAI", token1: "WETH", feePpm: 3000, router: ROUTER },
  ],
  lenders: [{ name: "MORPHO", flashKind: "MORPHO", provider: MORPHO, feeBps: 0 }],
};
const word = (v) => padUint256(v < 0n ? (1n << 256n) + v : v);
/** The on-chain state of each pool: tick (slot0.tick), spacing, fee, tokens, active liquidity. */
const CHAIN_POOLS = {
  [POOL_A]: { tick: -80_069n, spacing: 10n, fee: 500n, token0: DAI, token1: WETH, liquidity: L },
  [POOL_B]: { tick: -79_865n, spacing: 60n, fee: 3_000n, token0: DAI, token1: WETH, liquidity: L },
};

/** What a mainnet node answers for one non-attestation call of the batch (pool views, WETH.balanceOf, Chainlink). */
function answerCall(c, pools = CHAIN_POOLS, balances = {}) {
  const t = c.target.toLowerCase();
  const sel = c.callData.slice(0, 10);
  const p = pools[t];
  if (p) {
    const r = {
      [MULTIHOP_SELECTORS.slot0]: () => [tickToSqrtPriceX96(p.tick), p.tick, 0n, 1n, 1n, 0n, 1n].map(word).join(""),
      [MULTIHOP_SELECTORS.liquidity]: () => word(p.liquidity),
      [MULTIHOP_SELECTORS.tickSpacing]: () => word(p.spacing),
      [MULTIHOP_SELECTORS.token0]: () => padAddress(p.token0),
      [MULTIHOP_SELECTORS.token1]: () => padAddress(p.token1),
      [MULTIHOP_SELECTORS.fee]: () => word(p.fee),
    }[sel];
    return r ? { success: true, returnData: `0x${r()}` } : { success: false, returnData: "0x" };
  }
  if (t === WETH && sel === MULTIHOP_SELECTORS.balanceOf) return { success: true, returnData: `0x${word(balances[`0x${c.callData.slice(-40)}`] ?? 1_000n * W)}` };
  if (t === CHAINLINK_ETH_USD_MAINNET.toLowerCase()) {
    if (sel === "0x313ce567") return { success: true, returnData: `0x${word(8n)}` };
    const ts = BigInt(Math.floor(Date.now() / 1_000)) - 5n;
    return { success: true, returnData: `0x${[100n, 3_000n * 10n ** 8n, ts, ts, 100n].map(word).join("")}` };
  }
  return { success: false, returnData: "0x" };
}

/**
 * A minimal opened scan (unit level): block + a multicall3 that records every batch. Like a real attesting scan
 * (makeFailoverEvmRpc + openScan) it carries `attests: true`, `staleReason: null`, and `attested` turns true once a
 * batch has attested (`attestBatch: false`: the batch never attests).
 */
const fakeScan = (pools = CHAIN_POOLS, block = { number: HEAD, hash: headHashOf(HEAD), baseFeePerGas: 10n * GWEI }, { attests = true, attestBatch = true, staleReason = null, balances = {} } = {}) => {
  const batches = [];
  let attested = false;
  const scan = {
    block, attests, staleReason,
    get attested() { return attested; },
    async multicall3(calls) { batches.push(calls); if (attests && attestBatch) attested = true; return calls.map((c) => answerCall(c, pools, balances)); },
  };
  return { batches, scan };
};
const brOn = () => keeperBackrunMultihopSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
const noKeepers = { KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0" };
const jsonBig = (x) => JSON.stringify(x, (_, v) => (typeof v === "bigint" ? String(v) : v));

/** The scan node the signer hosts share a chain with (the last scanRpc built; signerSeesScan). */
let sharedScan = null;
/** A scan RPC (makeFailoverEvmRpc, attested batches) for one node at `head` (chain 1 by default; `ageS`: head age). Counts requests. */
function scanRpc({ hash, pools = CHAIN_POOLS, latencyMs = 0, ageS = 0, chainId = 1, head = HEAD, url = "https://eth-scan.example.invalid/K0" } = {}) {
  hash ??= headHashOf(head);
  const stats = { requests: 0, batches: [] };
  const wire = (n) => `0x${BigInt(n).toString(16)}`;
  const fetchImpl = async (u, init) => {
    stats.requests += 1;
    if (latencyMs) await new Promise((r) => setTimeout(r, latencyMs));
    const body = JSON.parse(init.body);
    const ok = (result) => ({ ok: true, status: 200, headers: new Headers({ "Content-Type": "application/json" }), text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }) });
    if (body.method === "eth_chainId") return ok(wire(chainId));
    if (body.method === "eth_getBlockByNumber") {
      return ok({ number: wire(head), hash, parentHash: parentOf(hash), timestamp: wire(Math.floor(Date.now() / 1_000) - ageS), baseFeePerGas: wire(10n * GWEI) });
    }
    if (body.method === "eth_call" && String(body.params[0].to).toLowerCase() === MULTICALL3_ADDRESS.toLowerCase()) {
      return ok(answerBatch(body.params[0].data, { chain: chainId, number: Number(head), parentHash: parentOf(hash) }, (calls) => {
        stats.batches.push(calls);
        return calls.map((c) => answerCall(c, pools));
      }));
    }
    throw new Error(`scan fixture: ${body.method}`);
  };
  resetFailoverHealth();
  if (chainId === 1) sharedScan = { fetchImpl, url };
  return { stats, rpc: makeFailoverEvmRpc([url], { expectedChainId: chainId, fetchImpl, health: new Map(), retries: 0, now: () => Date.now(), monotonicNow: () => 0 }) };
}

/** Mock ApexAtomicFlashExecutorV3: probe (minProfit = max) -> InsufficientProfit(actual, max); a real minProfit passes. */
const FLASH_ARGS = ["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"];
const decodeFlash = (data) => E.abiDecode(FLASH_ARGS, `0x${data.slice(10)}`);
const flashExecutor = (actual) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  if (data.slice(0, 10) !== E.V3_SELECTORS.executeFlashSteps) return { revert: E.encodeV3Error("Unauthorized()") };
  const minProfit = decodeFlash(data)[6];
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};

async function withLiveSession(onCall, fn) {
  const dir = tempDir("w69-multihop-");
  const mock = createMockEvm({ chainId: 1, executor: EXECUTOR, onCall, baseFeeWei: 10n * GWEI, headNumber: HEAD });
  sharedScan = null;
  try {
    const env = armedEnv("KEEPER", { chainId: 1, keyFile: writeKeyFile(dir), executor: EXECUTOR, extra: { KEEPER_STATE_DIR: path.join(dir, "state"), KEEPER_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}`, ...noKeepers } });
    const config = loadRunnerConfig({ ...env, KEEPER_LIVE_ARMED: "0" });
    config.o1LatencyDir = null;
    const breaker = createKeeperBreaker({ statePath: config.breakerStatePath, haltPath: config.haltPath });
    const live = await openKeeperLive({
      env, config, armedConfig: S.resolveLiveArming(env, keeperDynamicBidSpec(env)).config, breaker,
      deps: { live: { fetchImpl: signerSeesScan(mock.fetchImpl, () => sharedScan), lockDir: path.join(dir, "locks"), haltFiles: [] } },
    });
    try {
      return await fn({ live, mock, config, breaker, env, dir });
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

describe("multihop live source: one batch at the scan block", () => {
  it("selectors are the keccak256 of the Uniswap V3 / ERC-20 views", () => {
    const sigs = { slot0: "slot0()", liquidity: "liquidity()", tickSpacing: "tickSpacing()", token0: "token0()", token1: "token1()", fee: "fee()", balanceOf: "balanceOf(address)" };
    for (const [k, sig] of Object.entries(sigs)) assert.equal(MULTIHOP_SELECTORS[k], S.functionSelector(sig), sig);
  });

  it("reads every pool and lender in ONE multicall and prices the src at the scan's block number and hash", async () => {
    const { scan, batches } = fakeScan();
    const src = await createMultihopLiveSource({ registry: parseMultihopPoolRegistry(REGISTRY), executor: EXECUTOR })({ scans: new Map([[1, Promise.resolve(scan)]]) });
    assert.equal(batches.length, 1, "one batch");
    assert.equal(batches[0].length, 2 * 6 + 1);
    assert.equal(src.pricedAtBlock, HEAD);
    assert.equal(src.pricedAtBlockHash, headHashOf(HEAD));
    assert.equal(src.auctionContext.baseFeeWei, 10n * GWEI, "the scan block's own base fee");
    assert.deepEqual(src.backrunTargets, [], "no mempool feed: no whale targets");
    assert.deepEqual(src.anchors, [{ token: "WETH", decimals: 18, weiPerTokenWad: W }]);
    assert.equal(src.lenders[0].liquidity.WETH, 1_000n * W, "lender liquidity read on chain");
    // one exact segment: the tick-spacing interval holding the current tick, at liquidity()
    const a = src.pools.find((p) => p.id === POOL_A);
    assert.deepEqual(a.segments, [{ sqrtLowerX96: tickToSqrtPriceX96(-80_070n), sqrtUpperX96: tickToSqrtPriceX96(-80_060n), liquidity: L }]);
    assert.equal(src.pools.find((p) => p.id === POOL_B).segments[0].sqrtLowerX96, tickToSqrtPriceX96(-79_920n));

    const out = planKeeperBackrunMultihopOverdrive(src, brOn());
    assert.equal(out.signerPlans.length, 1, jsonBig(out.rejected));
    const plan = out.signerPlans[0];
    assert.equal(plan.source, "multihop_flash_arb");
    assert.equal(plan.pricedAtBlock, HEAD, "#774: priced at the scan block");
    assert.equal(plan.pricedAtBlockHash, headHashOf(HEAD), "#774: with that block's hash");
    assert.equal(plan.chainId, 1);
    assert.equal(plan.l1DataFeeWei, 0n);
  });

  it("a pool whose chain state disagrees with the registry is dropped on its own, with a reason", async () => {
    const pools = {
      ...CHAIN_POOLS,
      [POOL_A]: { ...CHAIN_POOLS[POOL_A], fee: 100n }, // the router would trade another pool than the one priced
      [POOL_B]: { ...CHAIN_POOLS[POOL_B], liquidity: 0n },
    };
    const { scan } = fakeScan(pools);
    const src = await createMultihopLiveSource({ registry: parseMultihopPoolRegistry(REGISTRY), executor: EXECUTOR })({ scans: new Map([[1, Promise.resolve(scan)]]) });
    assert.deepEqual(src.liveInputs.rejected, [{ id: POOL_A, reason: "POOL_FEE_MISMATCH" }, { id: POOL_B, reason: "POOL_NO_ACTIVE_LIQUIDITY" }]);
    assert.deepEqual(src.pools, []);
    const swapped = fakeScan({ ...CHAIN_POOLS, [POOL_A]: { ...CHAIN_POOLS[POOL_A], token0: WETH, token1: DAI } }).scan;
    const s2 = await createMultihopLiveSource({ registry: parseMultihopPoolRegistry(REGISTRY), executor: EXECUTOR })({ scans: new Map([[1, Promise.resolve(swapped)]]) });
    assert.deepEqual(s2.liveInputs.rejected, [{ id: POOL_A, reason: "POOL_TOKEN_MISMATCH" }]);
  });

  it("no scan, a failed scan or no base fee throws: nothing is planned on it", async () => {
    const source = createMultihopLiveSource({ registry: parseMultihopPoolRegistry(REGISTRY), executor: EXECUTOR });
    await assert.rejects(source({ scans: new Map([[1, null]]) }), { code: "MULTIHOP_SCAN_UNAVAILABLE" });
    await assert.rejects(source({}), { code: "MULTIHOP_SCAN_UNAVAILABLE" });
    await assert.rejects(source({ scans: new Map([[1, Promise.reject(new Error("STALE_HEAD"))]]) }), /STALE_HEAD/);
    const { scan } = fakeScan(CHAIN_POOLS, { number: HEAD, hash: headHashOf(HEAD) });
    await assert.rejects(source({ scans: new Map([[1, Promise.resolve(scan)]]) }), { code: "MULTIHOP_BASE_FEE_MISSING" });
  });

  it("the registry refuses what it cannot read live or price exactly", () => {
    const bad = (patch) => assert.throws(() => parseMultihopPoolRegistry({ ...REGISTRY, ...patch }), { code: "CONFIG_INVALID" });
    bad({ anchor: "DAI" }); // a USD anchor would need a price the source does not read
    bad({ chainId: 8453 });
    bad({ pools: [{ ...REGISTRY.pools[0], kind: "v2" }] }); // no V2 swap step: priced pool != traded pool
    bad({ pools: [{ ...REGISTRY.pools[0], token0: "WETH", token1: "DAI" }] });
    bad({ pools: [REGISTRY.pools[0], REGISTRY.pools[0]] });
    bad({ lenders: [{ ...REGISTRY.lenders[0], flashKind: "UNISWAP" }] });
    assert.throws(() => createMultihopLiveSource({ registry: parseMultihopPoolRegistry(REGISTRY), executor: undefined }), { code: "CONFIG_INVALID" });
  });
});

describe("armed: live inputs -> plan -> #774 gate -> signer", () => {
  const plannedMinProfit = async () => {
    const { scan } = fakeScan();
    const src = await createMultihopLiveSource({ registry: parseMultihopPoolRegistry(REGISTRY), executor: EXECUTOR })({ scans: new Map([[1, Promise.resolve(scan)]]) });
    return planKeeperBackrunMultihopOverdrive(src, brOn()).accepted[0].minProfit;
  };

  it("flag on: the plan priced at the scan block passes the armed boundary and is broadcast privately", async () => {
    const minProfit = await plannedMinProfit();
    await withLiveSession(flashExecutor(minProfit * 2n), async ({ live, mock, config, breaker }) => {
      config.backrunMultihop = brOn();
      const { rpc } = scanRpc();
      const source = createMultihopLiveSource({ registry: parseMultihopPoolRegistry(REGISTRY), executor: EXECUTOR });
      const cyc = await runKeeperCycle({ config, breaker, live, ethRpc: rpc, backrunMultihop: source, now: () => Date.now() });
      assert.equal(cyc.backrunMultihop.liveInputs.pools, 2);
      assert.equal(cyc.backrunMultihop.liveInputs.pricedAtBlock, String(HEAD), "status JSON carries the scan block");
      assert.equal(cyc.liveExecution.broadcast, 1, jsonBig(cyc.liveExecution));
      const sent = S.parseSignedEip1559(mock.bundleTxs()[0]);
      assert.equal(sent.tx.to.toLowerCase(), EXECUTOR);
      assert.equal(sent.tx.data.slice(0, 10), E.V3_SELECTORS.executeFlashSteps);
      const [, provider, loanToken] = decodeFlash(sent.tx.data);
      assert.equal(provider, MORPHO);
      assert.equal(loanToken, WETH);
      assert.ok(mock.state.relayLog.every((e) => e.method === "eth_sendBundle"), "private relay only");
    });
  });

  it("the same plan priced at a scan block the signer hosts do not hold is refused by the #774 gate (0 sent)", async () => {
    const minProfit = await plannedMinProfit();
    await withLiveSession(flashExecutor(minProfit * 2n), async ({ live, mock, config, breaker }) => {
      config.backrunMultihop = brOn();
      config.ethPriceUsdWad = 3_000n * W; // a static price, so only the plan's own block is judged
      const { rpc } = scanRpc({ hash: `0x${"5e".repeat(32)}` });
      const source = createMultihopLiveSource({ registry: parseMultihopPoolRegistry(REGISTRY), executor: EXECUTOR });
      const cyc = await runKeeperCycle({ config, breaker, live, ethRpc: rpc, backrunMultihop: source, now: () => Date.now() });
      assert.equal(cyc.backrunMultihop.signerPlanIds.length, 1, "planned");
      assert.equal(cyc.liveExecution.broadcast, 0);
      assert.match(jsonBig(cyc.liveExecution), /SCAN_BLOCK_NOT_CANONICAL/);
      assert.equal(mock.state.relayLog.length, 0);
    });
  });
});

describe("main() wiring", () => {
  const runMain = async (extraEnv, { scan = scanRpc() } = {}) => {
    const dir = tempDir("w69-multihop-main-");
    try {
      const file = path.join(dir, "multihop_pools.json");
      fs.writeFileSync(file, JSON.stringify(REGISTRY));
      let out = "";
      let err = "";
      const env = { KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: path.join(dir, "state"), ...noKeepers, KEEPER_BACKRUN_MULTIHOP_POOLS_FILE: file, APEX_EXECUTOR_V3_ADDRESS_1: EXECUTOR, ...extraEnv };
      for (const [k, v] of Object.entries(env)) if (v === undefined) delete env[k];
      const code = await main(["--once"], env, { ethRpc: scan.rpc, now: () => Date.now(), stdout: { write: (s) => { out += s; } }, stderr: { write: (s) => { err += s; } } });
      return { code, out: out ? JSON.parse(out) : null, err, stats: scan.stats };
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  };

  it("flag on + pool file: main() feeds the planner from the scan (disarmed: planned, never executed)", async () => {
    const r = await runMain({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
    assert.equal(r.code, 0, r.err);
    assert.equal(r.out.backrunMultihop.liveInputs.pools, 2);
    assert.equal(r.out.backrunMultihop.signerPlanIds.length, 1);
    assert.equal(r.out.liveExecution ?? null, null);
  });

  it("flag off (default): nothing is read or planned, the same requests as with no pool file at all", async () => {
    const off = await runMain({});
    assert.equal(off.code, 0, off.err);
    assert.equal(off.out.backrunMultihop, undefined);
    const none = await runMain({ KEEPER_BACKRUN_MULTIHOP_POOLS_FILE: undefined });
    assert.equal(off.stats.requests, none.stats.requests);
    assert.ok(off.stats.batches.every((b) => b.every((c) => !(c.target.toLowerCase() in CHAIN_POOLS))), "no pool read");
    assert.deepEqual(keeperLiveOverdriveSources({ KEEPER_BACKRUN_MULTIHOP_POOLS_FILE: "/nonexistent" }, { backrunMultihop: keeperBackrunMultihopSettings({}) }), { cascade: null, backrunMultihop: null });
  });

  it("flag on with a bad pool file or no executor: main() exits 2 before any cycle", async () => {
    const noExec = await runMain({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1", APEX_EXECUTOR_V3_ADDRESS_1: undefined });
    assert.equal(noExec.code, 2);
    assert.match(noExec.err, /APEX_EXECUTOR_V3_ADDRESS_1/);
    const missing = await runMain({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1", KEEPER_BACKRUN_MULTIHOP_POOLS_FILE: "/nonexistent/pools.json" });
    assert.equal(missing.code, 2);
    assert.match(missing.err, /KEEPER_BACKRUN_MULTIHOP_POOLS_FILE/);
    assert.equal(missing.stats.requests, 0, "no I/O");
  });
});

// =====================================================================================================================
// Round 2 (Gemini cross-vendor review of 9dae7294): P1-1 a stale / unattested scan never prices a plan; P1-2 the
// registry gets #776-class validation (unique lender names, canonical wrapped-native anchor, routerVersion, exact keys)
// =====================================================================================================================
const SCAN_NOW_S = () => Math.floor(Date.now() / 1_000);
const openChain1Scan = (rpc) => openScan(rpc, { expectedChainId: 1, nowS: SCAN_NOW_S(), maxHeadAgeS: 30, requireBaseFee: false });
const poolBatches = (batches) => batches.filter((b) => b.some((c) => c.target.toLowerCase() in CHAIN_POOLS));

describe("round 2 P1-1: a refused or unattested scan prices nothing (0 pool reads)", () => {
  it("a REAL stale openScan head (timestamp now - 120 s) resolves with staleReason: the source throws MULTIHOP_SCAN_STALE before any pool read", async () => {
    const { rpc, stats } = scanRpc({ ageS: 120 });
    const scan = await openChain1Scan(rpc);
    assert.notEqual(scan.staleReason, null, "openScan resolves (never rejects) a refused head");
    const source = createMultihopLiveSource({ registry: parseMultihopPoolRegistry(REGISTRY), executor: EXECUTOR });
    await assert.rejects(source({ scans: new Map([[1, Promise.resolve(scan)]]) }), { code: "MULTIHOP_SCAN_STALE" });
    assert.equal(poolBatches(stats.batches).length, 0, "0 pool multicalls on a refused head");
  });

  it("every staleReason refuses before the batch, whatever the scan otherwise looks like", async () => {
    for (const staleReason of ["STALE_HEAD", "HEAD_REGRESSED", "FUTURE_HEAD_ANCHOR", "FUTURE_BLOCK_TIMESTAMP", "STALE_BLOCK_TELEMETRY", "STALE_HEAD_HTTP_DATE"]) {
      const { scan, batches } = fakeScan(CHAIN_POOLS, undefined, { staleReason });
      const source = createMultihopLiveSource({ registry: parseMultihopPoolRegistry(REGISTRY), executor: EXECUTOR });
      await assert.rejects(source({ scans: new Map([[1, Promise.resolve(scan)]]) }), { code: "MULTIHOP_SCAN_STALE" }, staleReason);
      assert.equal(batches.length, 0, staleReason);
    }
  });

  it("a scan that does not attest refuses before the batch; a batch that did not attest refuses after it", async () => {
    const source = createMultihopLiveSource({ registry: parseMultihopPoolRegistry(REGISTRY), executor: EXECUTOR });
    const notAttesting = fakeScan(CHAIN_POOLS, undefined, { attests: false });
    await assert.rejects(source({ scans: new Map([[1, Promise.resolve(notAttesting.scan)]]) }), { code: "MULTIHOP_SCAN_UNATTESTED" });
    assert.equal(notAttesting.batches.length, 0, "0 pool multicalls");
    const noKey = fakeScan();
    delete noKey.scan.attests; // a client that never attests (no attests property at all) is not trusted either
    await assert.rejects(source({ scans: new Map([[1, Promise.resolve(noKey.scan)]]) }), { code: "MULTIHOP_SCAN_UNATTESTED" });
    assert.equal(noKey.batches.length, 0);
    const unattestedBatch = fakeScan(CHAIN_POOLS, undefined, { attestBatch: false });
    await assert.rejects(source({ scans: new Map([[1, Promise.resolve(unattestedBatch.scan)]]) }), { code: "MULTIHOP_SCAN_UNATTESTED" });
  });

  it("disarmed main() on a stale chain-1 head: no pool read, nothing accepted, the error is recorded (base: 1 accepted)", async () => {
    const dir = tempDir("w69-multihop-r2-main-");
    try {
      const file = path.join(dir, "multihop_pools.json");
      fs.writeFileSync(file, JSON.stringify(REGISTRY));
      const scan = scanRpc({ ageS: 120 });
      let out = "";
      let err = "";
      const env = { KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: path.join(dir, "state"), ...noKeepers, KEEPER_BACKRUN_MULTIHOP_POOLS_FILE: file, APEX_EXECUTOR_V3_ADDRESS_1: EXECUTOR, KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" };
      const code = await main(["--once"], env, { ethRpc: scan.rpc, now: () => Date.now(), stdout: { write: (x) => { out += x; } }, stderr: { write: (x) => { err += x; } } });
      assert.equal(code, 0, err);
      const status = JSON.parse(out);
      assert.match(String(status.backrunMultihop.error), /MULTIHOP_SCAN_STALE/, jsonBig(status.backrunMultihop));
      assert.equal(status.backrunMultihop.acceptedCount ?? 0, 0);
      assert.deepEqual(status.backrunMultihop.signerPlanIds ?? [], []);
      assert.equal(poolBatches(scan.stats.batches).length, 0, "0 pool multicalls");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("round 2 P1-1: ranking never lets a plan from a failed / stale scan spend the shared budget (defense in depth)", () => {
  const plan = (id, chainId) => ({ id, chainId });
  const cand = (id, chainId, net, worst) => ({ plan: plan(id, chainId), netProfitWei: net, gasUnits: 300_000n, worstCaseTxCostWei: worst });

  it("a stale chain-1 plan is ranked last and spends no budget: the fresh Base plan keeps it (base: Base dropped REVERT_BUDGET_EXHAUSTED)", () => {
    const scanHeads = new Map([[1, { failed: "HEAD_STALE_HEAD" }], [8453, 30_000_000n]]);
    const r = rankKeeperOverdrivePlans({ candidates: [cand("l1", 1, 10n * W, 5n), cand("base", 8453, W, 5n)], revertBudgetRemainingWei: 5n, scanHeads });
    assert.deepEqual(r.plans.map((p) => p.id), ["base", "l1"], "the stale plan only reaches the gate, which refuses it SCAN_FAILED");
    assert.deepEqual(r.dropped, []);
    assert.deepEqual(r.unranked, [{ id: "l1", reason: "SCAN_FAILED" }]);
  });

  it("fresh scans (or no scan map) rank exactly as before", () => {
    const cands = [cand("l1", 1, 10n * W, 5n), cand("base", 8453, W, 5n)];
    for (const scanHeads of [null, new Map([[1, 20_000_000n], [8453, 30_000_000n]]), new Map()]) {
      const r = rankKeeperOverdrivePlans({ candidates: cands, revertBudgetRemainingWei: 5n, scanHeads });
      assert.deepEqual([r.ids, r.dropped, r.unranked], [["l1"], [{ id: "base", reason: "REVERT_BUDGET_EXHAUSTED" }], undefined]);
    }
  });
});

describe("round 2 P1-1: Gemini's multi-chain starvation repro (armed chains 1 + 8453)", () => {
  const BASE_HEAD = 30_000_000n;
  const TO = "0x00000000000000000000000000000000000000c1";
  const BASE_HOSTS = { "base-rpc.invalid": "rpc.live.invalid", "base-rpc2.invalid": "rpc2.live.invalid", "base-relay.invalid": "relay.live.invalid", "base-relay2.invalid": "relay2.live.invalid" };
  const aave = {
    debt: { decimals: 6n, priceBase: 100_000_000n, userDebt: 2_000_000n * 1_000_000n },
    collateral: { decimals: 18n, priceBase: 3_000n * 100_000_000n, userBalance: 700n * W, liquidationBonusBps: 10_500n, protocolFeeBps: 1_000n },
    healthFactorE18: 980_000_000_000_000_000n,
    lenders: [{ id: "AAVE_V3", capacity: 10_000_000n * 1_000_000n }],
    pools: [{ kind: "V2", id: "uni-v2-deep", reserveIn: 20_000n * W, reserveOut: 60_000_000n * 1_000_000n, feeBps: 30n }],
    debtUnitsPerEth: 3_000n * 1_000_000n, gasUnits: 1_200_000n, gasPriceWei: 20n * GWEI, minNetProfitDebt: 100n * 1_000_000n, grid: 8n, splitChunks: 8n,
  };
  const baseCascade = (expectedProfitWei, extra = {}) => ({
    candidates: { aaveV3: [{ id: "base-liq", input: aave, livePlan: { chainId: 8453, kind: "EOA", to: TO, data: "0x12345678", value: 0n, expectedProfitWei } }] },
    baseFeeWei: 10n * GWEI, pricedAtBlock: BASE_HEAD, pricedAtBlockHash: headHashOf(BASE_HEAD), ...extra,
  });

  async function withTwoChainSession(onCall, fn) {
    const dir = tempDir("w69-multihop-r2-2chain-");
    const eth = createMockEvm({ chainId: 1, executor: EXECUTOR, onCall, baseFeeWei: 10n * GWEI, headNumber: HEAD });
    const base = createMockEvm({ chainId: 8453, headNumber: BASE_HEAD, baseFeeWei: 10n * GWEI });
    const fetchImpl = async (url, init) => {
      const u = new URL(url);
      const mapped = BASE_HOSTS[u.host];
      if (!mapped) return eth.fetchImpl(url, init);
      u.host = mapped;
      return base.fetchImpl(u.toString(), init);
    };
    try {
      const env = armedEnv("KEEPER", {
        chainId: 1, keyFile: writeKeyFile(dir), executor: EXECUTOR,
        extra: {
          KEEPER_STATE_DIR: path.join(dir, "state"), KEEPER_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}`, ...noKeepers,
          KEEPER_LIVE_CHAIN_IDS: "1,8453",
          KEEPER_LIVE_RPC_URLS_8453: "https://base-rpc.invalid/K,https://base-rpc2.invalid/K",
          KEEPER_SUBMIT_MODE_8453: "relays",
          KEEPER_RELAYS_8453: "flashbots=https://base-relay.invalid,titan=https://base-relay2.invalid",
          KEEPER_MAX_FEE_GWEI_8453: "50", KEEPER_MAX_PRIORITY_GWEI_8453: "2",
          KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ chainId: 8453, to: TO, selector: "0x12345678", maxValueWei: "0" }]),
        },
      });
      const config = loadRunnerConfig({ ...env, KEEPER_LIVE_ARMED: "0" });
      config.o1LatencyDir = null;
      const breaker = createKeeperBreaker({ statePath: config.breakerStatePath, haltPath: config.haltPath });
      const live = await openKeeperLive({
        env, config, armedConfig: S.resolveLiveArming(env, keeperDynamicBidSpec(env)).config, breaker,
        deps: { live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } },
      });
      try {
        return await fn({ live, eth, base, config, breaker });
      } finally {
        live.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }

  it("stale L1 scan + fresh Base aaveV3 cascade under a tight revert budget: the Base liquidation broadcasts (base 9dae7294: 0 broadcasts, REVERT_BUDGET_EXHAUSTED then SCAN_FAILED)", async () => {
    // what the multi-hop planner WOULD plan on the chain-1 pools (its net and worst case), and the Base plan's worst case
    const { scan } = fakeScan();
    const brAccepted = planKeeperBackrunMultihopOverdrive(await createMultihopLiveSource({ registry: parseMultihopPoolRegistry(REGISTRY), executor: EXECUTOR })({ scans: new Map([[1, Promise.resolve(scan)]]) }), brOn()).accepted[0];
    const cascadeProfit = brAccepted.netProfitWei / 4n; // the multi-hop plan would outrank the Base liquidation
    const casSettings = { ...keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "1" }), liveForwarding: true };
    const cWorst = BigInt(planKeeperCascadeOverdrive({ ...baseCascade(cascadeProfit), settings: casSettings }).entries[0].worstCaseTxCostWei);
    const budget = brAccepted.worstCaseTxCostWei > cWorst ? brAccepted.worstCaseTxCostWei : cWorst; // fits ONE plan, never both
    assert.ok(budget < brAccepted.worstCaseTxCostWei + cWorst);

    await withTwoChainSession(flashExecutor(brAccepted.minProfit * 2n), async ({ live, eth, base, config, breaker }) => {
      config.backrunMultihop = brOn();
      config.cascade = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "1" });
      config.ethPriceUsdWad = 3_000n * W;
      const ethScan = scanRpc({ ageS: 120 }); // the chain-1 head is 120 s old: openScan resolves it with staleReason
      const baseScan = scanRpc({ chainId: 8453, head: BASE_HEAD, url: "https://base-scan.example.invalid/K0" });
      const source = createMultihopLiveSource({ registry: parseMultihopPoolRegistry(REGISTRY), executor: EXECUTOR });
      const cyc = await runKeeperCycle({ config, breaker, live, ethRpc: ethScan.rpc, baseRpc: baseScan.rpc, backrunMultihop: source, cascade: baseCascade(cascadeProfit, { revertBudgetRemainingWei: budget }), now: () => Date.now() });
      assert.deepEqual(cyc.cascadeOverdrive.signerPlanIds, ["cascade:aaveV3:base-liq"], jsonBig(cyc.cascadeOverdrive));
      assert.equal(cyc.liveExecution.broadcast, 1, jsonBig({ ranking: cyc.overdriveRanking, live: cyc.liveExecution }));
      assert.equal(base.bundleTxs().length > 0, true, "the Base liquidation went to Base's private relays");
      assert.equal(eth.bundleTxs().length, 0, "nothing on chain 1");
      assert.match(String(cyc.backrunMultihop.error), /MULTIHOP_SCAN_STALE/, "no phantom chain-1 plan");
      assert.equal(poolBatches(ethScan.stats.batches).length, 0, "0 pool reads on the stale head");
    });
  });
});

describe("round 2 P1-2: the registry refuses what would misbind a plan (#776-class validation)", () => {
  const AAVE_POOL = A(0xaa7e);
  const ROUTER_V1 = "0xE592427A0AEce92De3Edee1F18E0157C05861564"; // Uniswap V3 SwapRouter (v1), EIP-55
  const refused = (raw, label) => assert.throws(() => parseMultihopPoolRegistry(raw), { code: "CONFIG_INVALID" }, label);

  it("(a) two lenders with one name are refused: the plan binds its lender by name (base: sized on Morpho, encoded AAVE)", async () => {
    const dup = [
      { name: "SAME_NAME", flashKind: "AAVE", provider: AAVE_POOL, feeBps: 9 },
      { name: "SAME_NAME", flashKind: "MORPHO", provider: MORPHO, feeBps: 0 },
    ];
    refused({ ...REGISTRY, lenders: dup }, "duplicate lender name");
    // control: with distinct names the cheap, liquid lender is the one sized AND encoded
    const lenders = [{ ...dup[0], name: "AAVE" }, { ...dup[1], name: "MORPHO" }];
    const { scan } = fakeScan(CHAIN_POOLS, undefined, { balances: { [AAVE_POOL]: 1n, [MORPHO]: 1_000n * W } });
    const src = await createMultihopLiveSource({ registry: parseMultihopPoolRegistry({ ...REGISTRY, lenders }), executor: EXECUTOR })({ scans: new Map([[1, Promise.resolve(scan)]]) });
    const plan = planKeeperBackrunMultihopOverdrive(src, brOn()).signerPlans[0];
    const [flashKind, provider] = decodeFlash(plan.data);
    assert.deepEqual([Number(flashKind), provider], [E.FLASH_KIND.MORPHO, MORPHO]);
  });

  it("(b) routerVersion \"01\" reaches the step (SwapRouter v1 selector 0x414bf389, amountIn at 164); unknown or bad values are refused", async () => {
    const reg = { ...REGISTRY, pools: REGISTRY.pools.map((p) => ({ ...p, router: ROUTER_V1, routerVersion: "01" })) };
    const parsed = parseMultihopPoolRegistry(reg);
    assert.deepEqual(parsed.pools.map((p) => p.routerVersion), ["01", "01"]);
    const { scan } = fakeScan();
    const src = await createMultihopLiveSource({ registry: parsed, executor: EXECUTOR })({ scans: new Map([[1, Promise.resolve(scan)]]) });
    assert.equal(src.poolSteps[POOL_A].routerVersion, "01");
    const plan = planKeeperBackrunMultihopOverdrive(src, brOn()).signerPlans[0];
    const steps = decodeFlash(plan.data)[4];
    assert.ok(steps.length >= 2);
    for (const st of steps) {
      assert.equal(String(st[0]).toLowerCase(), ROUTER_V1.toLowerCase());
      assert.equal(String(st[6]).slice(0, 10), "0x414bf389", "SwapRouter v1 exactInputSingle (with deadline)");
      assert.equal(BigInt(st[5]), 164n, "live amountIn patched at byte 164");
    }
    // SwapRouter02 stays the default and "02" is accepted
    assert.equal(parseMultihopPoolRegistry({ ...REGISTRY, pools: REGISTRY.pools.map((p) => ({ ...p, routerVersion: "02" })) }).pools[0].routerVersion, "02");
    assert.equal("routerVersion" in parseMultihopPoolRegistry(REGISTRY).pools[0], false);
    for (const v of ["1", "03", 1, null, ""]) refused({ ...REGISTRY, pools: [{ ...REGISTRY.pools[0], routerVersion: v }] }, `routerVersion ${String(v)}`);
  });

  it("(b) unknown keys and non-plain objects are refused at every level", () => {
    refused({ ...REGISTRY, routerVersion: "01" }, "root key");
    refused({ ...REGISTRY, pools: [{ ...REGISTRY.pools[0], routerVerison: "01" }] }, "misspelt pool key");
    refused({ ...REGISTRY, tokens: { ...REGISTRY.tokens, DAI: { ...REGISTRY.tokens.DAI, priceUsd: 1 } } }, "token key");
    refused({ ...REGISTRY, lenders: [{ ...REGISTRY.lenders[0], liquidity: "1" }] }, "lender key");
    refused({ ...REGISTRY, pools: [["v3"]] }, "array pool");
    refused({ ...REGISTRY, lenders: [null] }, "null lender");
    refused({ ...REGISTRY, tokens: { ...REGISTRY.tokens, DAI: "0x6b175474e89094c44da98b954eedeac495271d0f" } }, "string token");
    refused(Object.assign(Object.create({ inherited: 1 }), REGISTRY), "non-plain root");
    refused({ ...REGISTRY, tokens: [] }, "array tokens");
  });

  it("(c) the anchor must be the canonical WETH: the NATIVE sentinel is refused (base: accepted, the executor refuses loanToken == NATIVE)", () => {
    const NATIVE_ADDR = "0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE";
    refused({ ...REGISTRY, tokens: { DAI: REGISTRY.tokens.DAI, WETH: { address: NATIVE_ADDR, decimals: 18 } } }, "NATIVE as the anchor");
    refused({ ...REGISTRY, tokens: { ...REGISTRY.tokens, ETH: { address: NATIVE_ADDR, decimals: 18 } } }, "NATIVE as any token");
    refused({ ...REGISTRY, tokens: { DAI: REGISTRY.tokens.DAI, WETH: { address: A(0x1234), decimals: 18 } } }, "a non-canonical wrapped native");
    assert.equal(parseMultihopPoolRegistry(REGISTRY).tokens.WETH.address, WETH);
  });
});
