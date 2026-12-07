/**
 * W69 univ4_fluid_bot trust hardening tests (Lane B):
 *   - Failover distinct-provider deduplication by registrable host (rpcProviderKey)
 *   - Shared openPinnedQuorumSession header attestation (unattested / liar-wins-pin / Arbitrum Nitro exception)
 *   - Discovery verifyHead() cross-provider quorum re-check (never passes by re-asking only the pinned client)
 *   - Hydration StateView.poolManager() verification, dual-provider empty-slot0 decode guard, and block-time stamping
 *   - runScanOnce scan-head freshness gate (SCAN_HEAD_STALE -> rpcHead: null, NO_CHAIN_HEAD)
 *   - Armed main() two-host preflight on signer RPCs and discovery/scan RPCs (ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS /
 *     ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS, exit 2 before any I/O)
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";

import { functionSelector } from "../../../keepers_evm/evm_live_signer.mjs";
import { RPC_URL, RPC_URL_B, armedEnv, createMockEvm, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import {
  GWEI, SEL, ZERO_ADDRESS, addrWord, contract, createEvmNode, createEvmWorld, evmFetch, evmPersona, hexWords, quantity,
} from "../../../tests/node/live_input_attack_sim.mjs";
import { tickToSqrtPriceX96 } from "../../flashloan_optimal_sizer.mjs";
import { STATE_VIEW_GET_TICK_BITMAP_SELECTOR, discoverFluidOpportunities } from "../../fluid_live_discovery.mjs";
import { makeFailoverReadOnlyRpc } from "../../rpc_safety.mjs";
import { v4PoolKey } from "../../univ4_fluid_live_plans.mjs";
import {
  armedUniv4FluidScanHostProblems, buildSampleOpportunities, hydrateUniV4OpportunitiesFromMulticall, loadRunnerConfig,
  main, runScanOnce, verifyScanHeadFreshness,
} from "../../univ4_fluid_runner.mjs";
import { PIN_MAX_TELEMETRY_AGE, STATE_VIEW_GET_LIQUIDITY_SELECTOR, STATE_VIEW_GET_SLOT0_SELECTOR, evaluateUniV4Cycle } from "../../univ4_scanner.mjs";

const T0 = 1_800_000_000;
const BLOCK_TS_S = BigInt(T0 - 4); // deliberately 4,000 ms earlier than NOW_MS so block time !== PC clock
const NOW_MS = T0 * 1_000;
const DISARMED = { UNIV4_FLUID_LIVE_ARMED: "0" };
const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const SV = "0x7ffe42c4a5deea5b0fec41c94c136cf115597227";
const PM = "0x000000000004444c5dc75cb358380d2e3de08a90";
const USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48";
const EXECUTOR = A(0xe6e6);
const POOL_MANAGER_SEL = functionSelector("poolManager()");
const KEY_500 = v4PoolKey({ currency0: ZERO_ADDRESS, currency1: USDC, fee: 500, tickSpacing: 10, hooks: ZERO_ADDRESS });
const KEY_3000 = v4PoolKey({ currency0: ZERO_ADDRESS, currency1: USDC, fee: 3000, tickSpacing: 60, hooks: ZERO_ADDRESS });
const TICK = -197_310n;

function makeWorld({ gap = 0n, manager = PM, headTimestampS = BLOCK_TS_S, chainId = 1 } = {}) {
  const head = 22_000_000n;
  const pools = new Map([
    [KEY_500.id, { tick: TICK, fee: 500 }],
    [KEY_3000.id, { tick: TICK + gap, fee: 3000 }],
  ]);
  const stateView = (data) => {
    const sel = data.slice(0, 10);
    if (sel === POOL_MANAGER_SEL) return `0x${addrWord(manager)}`;
    const p = pools.get(`0x${data.slice(10, 74)}`);
    if (!p) return null;
    if (sel === STATE_VIEW_GET_SLOT0_SELECTOR) return hexWords(tickToSqrtPriceX96(p.tick), p.tick, 0, p.fee);
    if (sel === STATE_VIEW_GET_LIQUIDITY_SELECTOR) return hexWords(10n ** 18n);
    if (sel === STATE_VIEW_GET_TICK_BITMAP_SELECTOR) return hexWords(0);
    return null;
  };
  return createEvmWorld({
    chainId,
    headNumber: head,
    headTimestampS,
    baseFeeWei: 20n * GWEI,
    contracts: new Map([
      [SV, stateView],
      [USDC, contract({ [SEL.decimals]: () => hexWords(6), [SEL.balanceOf]: () => hexWords(100_000_000n * 10n ** 6n) })],
    ]),
  });
}

const DISTINCT_URLS = ["https://rpc-alpha.invalid/v1", "https://rpc-beta.invalid/v1"];
const SAME_DOMAIN_URLS = ["https://eth-a.g.alchemy.com/v2/k1", "https://eth-b.g.alchemy.com/v2/k2"];

function makeFailover(nodes, urls = DISTINCT_URLS, expectedChainId = 1) {
  return makeFailoverReadOnlyRpc(urls.slice(0, nodes.length), {
    fetchImpl: evmFetch(new Map(nodes.map((n, i) => [urls[i], n]))),
    expectedChainId,
    retries: 0,
    sleepImpl: async () => {},
    now: () => NOW_MS,
  });
}

const DISCOVERY_CFG = {
  chainId: 1,
  vaults: [],
  fluidPools: [],
  poolManager: PM,
  stateView: SV,
  v4Pools: [KEY_500, KEY_3000].map((k) => ({ currency0: k.currency0, currency1: k.currency1, fee: Number(k.fee), tickSpacing: Number(k.tickSpacing) })),
  flashSources: [{ kind: "UNIV4", token: USDC }],
};

const HYDRATION_OPP = {
  opportunityId: "u1",
  chainId: 1,
  timestampMs: 123n,
  hops: [
    { hopId: "h0", venue: "univ4", poolId: KEY_500.id, poolKeyFee: 500, zeroForOne: true, token0Decimals: 18, token1Decimals: 6 },
    { hopId: "h1", venue: "univ4", poolId: KEY_3000.id, poolKeyFee: 3000, zeroForOne: false, token0Decimals: 18, token1Decimals: 6 },
  ],
};

describe("W69 univ4_fluid_bot shared quorum & attestation hardening", () => {
  it("deduplicates same-registrable-domain URLs in makeFailoverReadOnlyRpc so two subdomains never fake a 2-provider quorum", async () => {
    const w = makeWorld({ gap: 400n });
    const sameDomainRpc = makeFailover([evmPersona.honest(w), evmPersona.honest(w)], SAME_DOMAIN_URLS);
    assert.equal(sameDomainRpc.providers.length, 1, "two *.alchemy.com endpoints count as one provider");
    await assert.rejects(
      discoverFluidOpportunities({ rpc: sameDomainRpc, config: DISCOVERY_CFG, nowMs: NOW_MS }),
      { code: "DISCOVERY_QUORUM_UNMET" },
    );
    await assert.rejects(
      hydrateUniV4OpportunitiesFromMulticall({ rpc: sameDomainRpc, stateViewAddress: SV, opportunities: [HYDRATION_OPP], nowMs: NOW_MS, env: DISARMED }),
      { code: "HYDRATION_QUORUM_UNMET" },
    );
  });

  it("verifyHead() checks across quorum providers and refuses when the second provider reorgs or drops, even if the pinned provider still agrees", async () => {
    const w = makeWorld({ gap: 400n });
    const pinNode = evmPersona.honest(w);
    let secondReorged = false;
    let secondDown = false;
    const secondNode = createEvmNode({
      view: w.canon,
      name: "second",
      hooks: {
        request: (method, params) => {
          if (method === "eth_getBlockByNumber" && params[0] !== "latest") {
            if (secondDown) return { error: { code: -32000, message: "upstream unavailable" } };
            if (secondReorged) {
              const b = w.canon.block(w.canon.head);
              return { result: { number: quantity(b.number), hash: `0x${"ee".repeat(32)}`, timestamp: quantity(b.timestamp), baseFeePerGas: quantity(b.baseFeePerGas) } };
            }
          }
          return undefined;
        },
      },
    });
    const scan = await discoverFluidOpportunities({
      rpc: makeFailover([pinNode, secondNode]),
      config: DISCOVERY_CFG,
      nowMs: NOW_MS,
    });
    await assert.doesNotReject(() => scan.verifyHead());

    secondReorged = true;
    await assert.rejects(() => scan.verifyHead(), { code: "DISCOVERY_HEAD_REORGED" });

    secondReorged = false;
    secondDown = true;
    await assert.rejects(() => scan.verifyHead(), { code: "DISCOVERY_HEAD_REORGED" });
  });

  it("refuses unattested Multicall3 getters, liar-wins-pin headers, and Arbitrum Nitro L1 block-number chains on both discovery and hydration", async () => {
    const w = makeWorld();
    await assert.rejects(
      discoverFluidOpportunities({ rpc: makeFailover([evmPersona.unattested(w), evmPersona.unattested(w)]), config: DISCOVERY_CFG, nowMs: NOW_MS }),
      { code: "DISCOVERY_HEADER_UNATTESTED" },
    );
    await assert.rejects(
      hydrateUniV4OpportunitiesFromMulticall({
        rpc: makeFailover([evmPersona.unattested(w), evmPersona.unattested(w)]),
        stateViewAddress: SV, opportunities: [HYDRATION_OPP], nowMs: NOW_MS, env: DISARMED,
      }),
      { code: "HYDRATION_HEADER_UNATTESTED" },
    );

    const liar = evmPersona.headerLiar(w, { enforceBaseFee: false, lie: (j, b) => ({ ...j, number: quantity(b.number - 1n), baseFeePerGas: "0x1" }) });
    const honestNoFeeCheck = evmPersona.honest(w, { enforceBaseFee: false });
    await assert.rejects(
      discoverFluidOpportunities({ rpc: makeFailover([honestNoFeeCheck, liar]), config: DISCOVERY_CFG, nowMs: NOW_MS }),
      { code: "DISCOVERY_HEADER_MISMATCH" },
    );
    await assert.rejects(
      hydrateUniV4OpportunitiesFromMulticall({
        rpc: makeFailover([honestNoFeeCheck, liar]),
        stateViewAddress: SV, opportunities: [HYDRATION_OPP], nowMs: NOW_MS, env: DISARMED,
      }),
      { code: "HYDRATION_HEADER_MISMATCH" },
    );

    const arbWorld = makeWorld({ chainId: 42161 });
    const arbRpc = makeFailover([evmPersona.honest(arbWorld), evmPersona.honest(arbWorld)], DISTINCT_URLS, 42161);
    await assert.rejects(
      discoverFluidOpportunities({ rpc: arbRpc, config: { ...DISCOVERY_CFG, chainId: 42161 }, nowMs: NOW_MS }),
      { code: "DISCOVERY_HEADER_UNATTESTED" },
    );
    await assert.rejects(
      hydrateUniV4OpportunitiesFromMulticall({
        rpc: arbRpc, chainId: 42161, poolManagerAddress: PM, stateViewAddress: SV, opportunities: [{ ...HYDRATION_OPP, chainId: 42161 }], nowMs: NOW_MS, env: DISARMED,
      }),
      { code: "HYDRATION_HEADER_UNATTESTED" },
    );
  });

  it("hydration stamps attested block time (never PC clock), fails decode closed when both providers return empty slot0, and isolates per-row manager mismatch", async () => {
    const w = makeWorld();
    const res = await hydrateUniV4OpportunitiesFromMulticall({
      rpc: makeFailover([evmPersona.honest(w), evmPersona.honest(w)]),
      stateViewAddress: SV,
      opportunities: [HYDRATION_OPP, { ...HYDRATION_OPP, opportunityId: "u-bad-pm", poolManager: A(0xdead) }],
      nowMs: NOW_MS,
      env: DISARMED,
    });
    const [good, badPm] = res.opportunities;
    assert.equal(good.onChainHydrationError, undefined);
    assert.equal(good.timestampMs, BLOCK_TS_S * 1_000n, "hydrated opportunity is stamped with block time, not nowMs");
    assert.notEqual(good.timestampMs, BigInt(NOW_MS));
    assert.ok(good.hops.every((h) => h.timestampMs === BLOCK_TS_S * 1_000n && h.blockHash === w.canon.block(w.canon.head).hash));
    assert.equal(badPm.onChainHydrationError, "STATE_VIEW_MANAGER_MISMATCH");

    const emptyA = createEvmNode({ view: w.canon, name: "empty-a", hooks: { row: (row, c) => (c.callData.startsWith(STATE_VIEW_GET_SLOT0_SELECTOR) ? { success: true, returnData: "0x" } : row) } });
    const emptyB = createEvmNode({ view: w.canon, name: "empty-b", hooks: { row: (row, c) => (c.callData.startsWith(STATE_VIEW_GET_SLOT0_SELECTOR) ? { success: true, returnData: "0x" } : row) } });
    const emptyRes = await hydrateUniV4OpportunitiesFromMulticall({
      rpc: makeFailover([emptyA, emptyB]),
      stateViewAddress: SV,
      opportunities: [HYDRATION_OPP],
      nowMs: NOW_MS,
      env: DISARMED,
    });
    assert.equal(emptyRes.opportunities[0].onChainHydrationError, "STATE_VIEW_READ_FAILED");
  });

  it("runScanOnce enforces head-age bounds (SCAN_HEAD_STALE and HYDRATION_STALE_HEAD) and preserves attested block timestamps", async () => {
    assert.throws(() => verifyScanHeadFreshness({ blockNumber: 100n, timestampS: BigInt(T0 - 60) }, { nowMs: NOW_MS, maxHeadAgeMs: 15_000n }), { code: "SCAN_HEAD_STALE" });
    assert.throws(() => verifyScanHeadFreshness({ blockNumber: 100n, timestampS: BigInt(T0 + 10) }, { nowMs: NOW_MS, maxHeadAgeMs: 15_000n }), { code: "SCAN_HEAD_STALE" });

    const dir = tempDir();
    try {
      const nonHydratingCfg = loadRunnerConfig({ ...DISARMED, UNIV4_FLUID_STATE_DIR: dir });
      const staleHeadRpc = {
        async getLatestBlockSummary() {
          return { blockNumber: 22_000_000n, blockHash: `0x${"aa".repeat(32)}`, timestampS: BigInt(T0 - 120) };
        },
      };
      const nonHydOut = await runScanOnce({
        env: DISARMED,
        config: nonHydratingCfg,
        rpc: staleHeadRpc,
        inputs: buildSampleOpportunities(NOW_MS),
        now: () => NOW_MS,
      });
      assert.equal(nonHydOut.status.rpcHead, null);
      assert.equal(nonHydOut.status.rpcError, "SCAN_HEAD_STALE");
      assert.ok(nonHydOut.status.nextgenHookOevGate.evaluations.every((e) => e.reasons.includes("NO_CHAIN_HEAD")));

      const hydratingCfg = loadRunnerConfig({ ...DISARMED, UNIV4_FLUID_STATE_DIR: dir, UNIV4_STATE_VIEW_ADDRESS: SV });
      const w = makeWorld();
      const hydOk = await runScanOnce({
        env: DISARMED,
        config: hydratingCfg,
        rpc: makeFailover([evmPersona.honest(w), evmPersona.honest(w)]),
        inputs: { univ4Opportunities: [HYDRATION_OPP], fluidDexSpreads: [], fluidVaultLiquidations: [], oevAuctions: [] },
        now: () => NOW_MS,
      });
      assert.equal(hydOk.status.multicallHydration.ok, true);
      assert.equal(hydOk.status.rpcHead.timestampMs, BLOCK_TS_S * 1_000n);

      const hydStale = await runScanOnce({
        env: DISARMED,
        config: hydratingCfg,
        rpc: makeFailover([evmPersona.stale(w), evmPersona.honest(w)]),
        inputs: { univ4Opportunities: [HYDRATION_OPP], fluidDexSpreads: [], fluidVaultLiquidations: [], oevAuctions: [] },
        now: () => NOW_MS,
      });
      assert.equal(hydStale.status.rpcHead, null);
      assert.equal(hydStale.status.rpcError, "HYDRATION_STALE_HEAD");
      assert.equal(hydStale.status.multicallHydration.ok, false);
      assert.equal(hydStale.univ4Summary.results[0].skipReason, "HYDRATION_STALE_HEAD");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("W69 univ4_fluid_bot armed two-host preflight", () => {
  async function runMain(env, dir, mock) {
    const prev = process.exitCode;
    try {
      const res = await main(["--once"], env, {
        inputs: { univ4Opportunities: [], fluidDexSpreads: [], fluidVaultLiquidations: [], oevAuctions: [] },
        now: () => NOW_MS,
        live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] },
      });
      return res;
    } finally {
      process.exitCode = prev;
    }
  }

  it("refuses armed start when signer RPCs, discovery RPCs, or scan RPCs lack >=2 distinct registrable hosts", async () => {
    const dir = tempDir();
    const mock = createMockEvm({ executor: EXECUTOR, now: () => NOW_MS });
    try {
      const keyFile = writeKeyFile(dir);
      const baseArmed = {
        ...armedEnv("UNIV4_FLUID", { keyFile, executor: EXECUTOR }),
        UNIV4_FLUID_NATIVE_USD: "3000",
        UNIV4_FLUID_STATE_DIR: dir,
      };

      // 1. Single signer RPC host -> ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS before any I/O
      const oneSignerRpc = await runMain(baseArmed, dir, mock);
      assert.equal(oneSignerRpc.exitCode, 2);
      assert.match(oneSignerRpc.error, /ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS/);
      assert.equal(fs.existsSync(path.join(dir, "keeper_status.json")), false);

      // 2. Discovery enabled with two subdomains of one host -> ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS before any I/O
      const twoSignerHosts = { ...baseArmed, UNIV4_FLUID_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}` };
      const oneDiscoveryHost = await runMain({
        ...twoSignerHosts,
        UNIV4_FLUID_DISCOVERY_JSON: JSON.stringify(DISCOVERY_CFG),
        UNIV4_RPC_URLS: SAME_DOMAIN_URLS.join(","),
      }, dir, mock);
      assert.equal(oneDiscoveryHost.exitCode, 2);
      assert.match(oneDiscoveryHost.error, /ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS/);
      assert.equal(fs.existsSync(path.join(dir, "keeper_status.json")), false);

      // 3. Hydration/scan enabled on armed chain with only one scan RPC host -> ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS
      const oneScanHost = await runMain({
        ...twoSignerHosts,
        UNIV4_STATE_VIEW_ADDRESS: SV,
        UNIV4_FLUID_RPC_URLS: RPC_URL,
      }, dir, mock);
      assert.equal(oneScanHost.exitCode, 2);
      assert.match(oneScanHost.error, /ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS/);

      // 4. Two distinct signer hosts + two distinct scan/discovery hosts passes preflight cleanly
      const scanCfg = loadRunnerConfig({
        ...DISARMED,
        UNIV4_FLUID_DISCOVERY_JSON: JSON.stringify(DISCOVERY_CFG),
        UNIV4_RPC_URLS: `${RPC_URL},${RPC_URL_B}`,
        UNIV4_STATE_VIEW_ADDRESS: SV,
        UNIV4_FLUID_RPC_URLS: `${RPC_URL},${RPC_URL_B}`,
      });
      assert.deepEqual(armedUniv4FluidScanHostProblems({ chains: new Map([[1, {}]]) }, scanCfg), []);
      const ok = await runMain(twoSignerHosts, dir, mock);
      assert.equal(ok.exitCode, 0, ok.error);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

// #817 review (Codex @ 82407a0e): the session admitted a provider one block behind, but the runner's downstream 15 s checks
// still dropped the rows, and a slower third provider failed the spread check of a healthy quorum.
describe("#817: one honest provider a block behind reaches the scanner; a slow extra provider is ignored", () => {
  const T_HEAD = BigInt(T0 - 5); // newest head 5 s old; one block behind = 17 s old (past the flat 15 s bound)
  const lagged = (w) => evmPersona.stale(w, { blocksBehind: 1n });

  it("Fluid discovery pins the lagged block and reports the widened bound the runner's freshness gate uses", async () => {
    const w = makeWorld({ headTimestampS: T_HEAD });
    for (const nodes of [[evmPersona.honest(w), lagged(w)], [lagged(w), evmPersona.honest(w)]]) {
      const scan = await discoverFluidOpportunities({ rpc: makeFailover(nodes), config: DISCOVERY_CFG, nowMs: NOW_MS });
      assert.equal(scan.blockNumber, 22_000_000n - 1n);
      assert.equal(scan.maxHeadAgeMs, 39_000n, "15 s + 2 blocks x 12 s on chain 1");
      assert.ok(BigInt(NOW_MS) - scan.timestampMs <= scan.maxHeadAgeMs, "the runner's assertFresh passes");
      await scan.verifyHead();
    }
  });

  it("runScanOnce hydration with a lagged provider is not refused and its row is not STALE_TELEMETRY", async () => {
    const dir = tempDir();
    try {
      const cfg = loadRunnerConfig({ ...DISARMED, UNIV4_FLUID_STATE_DIR: dir, UNIV4_STATE_VIEW_ADDRESS: SV });
      const w = makeWorld({ headTimestampS: T_HEAD });
      const out = await runScanOnce({
        env: DISARMED, config: cfg, rpc: makeFailover([evmPersona.honest(w), lagged(w)]),
        inputs: { univ4Opportunities: [HYDRATION_OPP], fluidDexSpreads: [], fluidVaultLiquidations: [], oevAuctions: [] },
        now: () => NOW_MS,
      });
      assert.equal(out.status.rpcError ?? null, null);
      assert.equal(out.status.multicallHydration.ok, true);
      const r = out.univ4Summary.results[0];
      assert.ok(!["HYDRATION_STALE_HEAD", "STALE_TELEMETRY", "SCAN_HEAD_STALE"].includes(r.skipReason ?? r.reason), JSON.stringify(r, (_, v) => (typeof v === "bigint" ? String(v) : v)));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("the scanner honours ONLY a session-stamped pin bound (Symbol), never a plain row field, and never shortens the configured one", () => {
    const why = (r) => r.skipReason ?? r.reason;
    const opp = buildSampleOpportunities(NOW_MS - 17_000).univ4Opportunities[0];
    assert.equal(why(evaluateUniV4Cycle(opp, {}, NOW_MS)), "STALE_TELEMETRY");
    assert.notEqual(why(evaluateUniV4Cycle({ ...opp, [PIN_MAX_TELEMETRY_AGE]: 39_000n }, {}, NOW_MS)), "STALE_TELEMETRY");
    // #817 review round 2: a plain field (JSON / programmatic inputs) cannot widen its own bound
    assert.equal(why(evaluateUniV4Cycle({ ...opp, maxTelemetryAgeMs: 900_000n }, {}, NOW_MS)), "STALE_TELEMETRY");
    assert.equal(why(evaluateUniV4Cycle({ ...opp, [PIN_MAX_TELEMETRY_AGE]: 5_000n }, {}, NOW_MS)), "STALE_TELEMETRY");
    const fresh = buildSampleOpportunities(NOW_MS - 10_000).univ4Opportunities[0];
    assert.notEqual(why(evaluateUniV4Cycle({ ...fresh, [PIN_MAX_TELEMETRY_AGE]: 5_000n }, {}, NOW_MS)), "STALE_TELEMETRY", "a smaller pin bound never shortens the configured 15 s");
    assert.equal(why(evaluateUniV4Cycle({ ...opp, [PIN_MAX_TELEMETRY_AGE]: 39_000n }, {}, NOW_MS + 23_000)), "STALE_TELEMETRY", "past the pin bound still refuses");
  });

  it("runScanOnce: a 60 s-old programmatic input row that claims maxTelemetryAgeMs 900 s is still STALE_TELEMETRY", async () => {
    const dir = tempDir();
    try {
      const cfg = loadRunnerConfig({ ...DISARMED, UNIV4_FLUID_STATE_DIR: dir });
      const inputs = buildSampleOpportunities(NOW_MS - 60_000);
      inputs.univ4Opportunities = inputs.univ4Opportunities.map((o) => ({ ...o, maxTelemetryAgeMs: 900_000n }));
      const freshHead = { async getLatestBlockSummary() { return { blockNumber: 22_000_000n, blockHash: `0x${"aa".repeat(32)}`, timestampS: BigInt(T0 - 2) }; } };
      const out = await runScanOnce({ env: DISARMED, config: cfg, rpc: freshHead, inputs, now: () => NOW_MS });
      for (const r of out.univ4Summary.results) assert.equal(r.skipReason ?? r.reason, "STALE_TELEMETRY", JSON.stringify(r, (_, v) => (typeof v === "bigint" ? String(v) : v)));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("equal-height providers keep their configured order: a third provider failing the batch does not break a healthy first two", async () => {
    const w = makeWorld({ headTimestampS: BigInt(T0 - 2) });
    const urls = ["https://rpc-alpha.invalid/v1", "https://rpc-beta.invalid/v1", "https://rpc-gamma.invalid/v1"];
    const flaky = createEvmNode({ view: w.canon, name: "flaky-call", hooks: { request: (method) => (method === "eth_call" ? { error: { code: -32603, message: "temporary upstream error" } } : undefined) } });
    const scan = await discoverFluidOpportunities({ rpc: makeFailover([evmPersona.honest(w), evmPersona.honest(w), flaky], urls), config: DISCOVERY_CFG, nowMs: NOW_MS });
    assert.equal(scan.blockNumber, 22_000_000n);
  });

  it("two fresh providers at N and a third 3 blocks behind: the quorum pins N, no HEAD_DIVERGENCE", async () => {
    const w = makeWorld({ headTimestampS: BigInt(T0 - 2) });
    const urls = ["https://rpc-alpha.invalid/v1", "https://rpc-beta.invalid/v1", "https://rpc-gamma.invalid/v1"];
    const scan = await discoverFluidOpportunities({
      rpc: makeFailover([evmPersona.honest(w), evmPersona.honest(w), evmPersona.stale(w, { blocksBehind: 3n })], urls),
      config: DISCOVERY_CFG, nowMs: NOW_MS,
    });
    assert.equal(scan.blockNumber, 22_000_000n);
  });
});
