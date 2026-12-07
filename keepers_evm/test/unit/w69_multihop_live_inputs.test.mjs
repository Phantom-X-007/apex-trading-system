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
import { GWEI, MULTICALL3_ADDRESS, createKeeperBreaker, makeFailoverEvmRpc, padAddress, padUint256, resetFailoverHealth } from "../../evm_rpc.mjs";
import {
  CHAINLINK_ETH_USD_MAINNET, keeperBackrunMultihopSettings, keeperDynamicBidSpec, loadRunnerConfig, main, openKeeperLive,
  planKeeperBackrunMultihopOverdrive, runKeeperCycle,
} from "../../keeper_runner.mjs";
import {
  MULTIHOP_SELECTORS, createMultihopLiveSource, keeperLiveOverdriveSources, parseMultihopPoolRegistry,
} from "../../multihop_live_source.mjs";
import { answerBatch, parentOf } from "./attested_multicall_fixture.mjs";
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
function answerCall(c, pools = CHAIN_POOLS) {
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
  if (t === WETH && sel === MULTIHOP_SELECTORS.balanceOf) return { success: true, returnData: `0x${word(1_000n * W)}` };
  if (t === CHAINLINK_ETH_USD_MAINNET.toLowerCase()) {
    if (sel === "0x313ce567") return { success: true, returnData: `0x${word(8n)}` };
    const ts = BigInt(Math.floor(Date.now() / 1_000)) - 5n;
    return { success: true, returnData: `0x${[100n, 3_000n * 10n ** 8n, ts, ts, 100n].map(word).join("")}` };
  }
  return { success: false, returnData: "0x" };
}

/** A minimal opened scan (unit level): block + a multicall3 that records every batch. */
const fakeScan = (pools = CHAIN_POOLS, block = { number: HEAD, hash: headHashOf(HEAD), baseFeePerGas: 10n * GWEI }) => {
  const batches = [];
  return { batches, scan: { block, async multicall3(calls) { batches.push(calls); return calls.map((c) => answerCall(c, pools)); } } };
};
const brOn = () => keeperBackrunMultihopSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
const noKeepers = { KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0" };
const jsonBig = (x) => JSON.stringify(x, (_, v) => (typeof v === "bigint" ? String(v) : v));

/** A scan RPC (makeFailoverEvmRpc, attested batches) for one chain-1 node at `block`. Counts requests. */
function scanRpc({ hash = headHashOf(HEAD), pools = CHAIN_POOLS, latencyMs = 0 } = {}) {
  const url = "https://eth-scan.example.invalid/K0";
  const stats = { requests: 0, batches: [] };
  const wire = (n) => `0x${BigInt(n).toString(16)}`;
  const fetchImpl = async (u, init) => {
    stats.requests += 1;
    if (latencyMs) await new Promise((r) => setTimeout(r, latencyMs));
    const body = JSON.parse(init.body);
    const ok = (result) => ({ ok: true, status: 200, headers: new Headers({ "Content-Type": "application/json" }), text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }) });
    if (body.method === "eth_chainId") return ok("0x1");
    if (body.method === "eth_getBlockByNumber") {
      return ok({ number: wire(HEAD), hash, parentHash: parentOf(hash), timestamp: wire(Math.floor(Date.now() / 1_000)), baseFeePerGas: wire(10n * GWEI) });
    }
    if (body.method === "eth_call" && String(body.params[0].to).toLowerCase() === MULTICALL3_ADDRESS.toLowerCase()) {
      return ok(answerBatch(body.params[0].data, { chain: 1, number: Number(HEAD), parentHash: parentOf(hash) }, (calls) => {
        stats.batches.push(calls);
        return calls.map((c) => answerCall(c, pools));
      }));
    }
    throw new Error(`scan fixture: ${body.method}`);
  };
  resetFailoverHealth();
  return { stats, rpc: makeFailoverEvmRpc([url], { expectedChainId: 1, fetchImpl, health: new Map(), retries: 0, now: () => Date.now(), monotonicNow: () => 0 }) };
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
  try {
    const env = armedEnv("KEEPER", { chainId: 1, keyFile: writeKeyFile(dir), executor: EXECUTOR, extra: { KEEPER_STATE_DIR: path.join(dir, "state"), KEEPER_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}`, ...noKeepers } });
    const config = loadRunnerConfig({ ...env, KEEPER_LIVE_ARMED: "0" });
    config.o1LatencyDir = null;
    const breaker = createKeeperBreaker({ statePath: config.breakerStatePath, haltPath: config.haltPath });
    const live = await openKeeperLive({
      env, config, armedConfig: S.resolveLiveArming(env, keeperDynamicBidSpec(env)).config, breaker,
      deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } },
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
