// W67-MAX — durable Morpho borrower index, global multi-lender flash sizing and preLltv tiering wired into
// morpho_preliq_watcher.mjs and hidden_edges_runner.mjs. Mocked read-only RPC only: no network, no keys, no broadcast.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, before, describe, it } from "node:test";
import { fileURLToPath } from "node:url";

import * as S from "../../rpc_and_safety.mjs";
import * as I from "../../morpho_borrower_indexer.mjs";
import * as Z from "../../flashloan_optimal_sizer.mjs";
import * as W from "../../morpho_preliq_watcher.mjs";
import * as R from "../../hidden_edges_runner.mjs";

const BOT_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const WAD = 10n ** 18n;
const E6 = 10n ** 6n;
const NOW = 1_795_737_600_000;
const HEAD = 21_000_000n;
const addr = (i) => `0x${BigInt(i).toString(16).padStart(40, "0")}`;
const word = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
const q = (n) => `0x${BigInt(n).toString(16)}`;
const MORPHO = addr(0xb10);
const MKT_A = `0x${"a1".repeat(32)}`;
const MKT_B = `0x${"b2".repeat(32)}`;
const PL = { [MKT_A]: addr(0xa15), [MKT_B]: addr(0xb15) };
const ORACLE = addr(0x0c1);
const IRM_ADDR = addr(0x1e1);
const LOAN = addr(0x05dc);
const COLL = addr(0xe7);
const PRICE = 3_000n * 10n ** 24n; // WETH (18) -> USDC (6): 3000 * 1e6 * 1e36 / 1e18
const LLTV = 860n * 10n ** 15n;
const PRE_LLTV = 800n * 10n ** 15n;
const B = { hot: addr(0x1001), warm: addr(0x1002), cold: addr(0x1003), zero: addr(0x1004), big: addr(0x1005), late: addr(0x1006) };

// borrower -> [collateral WETH raw, debt USDC raw]; LTV = debt / (collateral * 3000)
const POS = new Map([
  [B.hot, [10n * WAD, 24_900n * E6]], // LTV 0.83 -> PreLiquidation window, READY
  [B.warm, [10n * WAD, 23_100n * E6]], // LTV 0.77 -> 375 bps oracle drop to preLltv -> WARM
  [B.cold, [10n * WAD, 15_000n * E6]], // LTV 0.50 -> 3750 bps -> COLD
  [B.zero, [0n, 0n]], // repaid: zero borrow shares
  [B.big, [100n * WAD, 249_000n * E6]], // LTV 0.83, 10x the size -> must rank first
  [B.late, [10n * WAD, 15_000n * E6]],
]);

const tmpDirs = [];
const tmpDir = () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "w67max-"));
  tmpDirs.push(d);
  return d;
};
let realFetch;
let fetchCalls = 0;
before(() => {
  realFetch = globalThis.fetch;
  globalThis.fetch = async () => {
    fetchCalls += 1;
    throw new Error("network is forbidden in unit tests");
  };
});
after(() => {
  globalThis.fetch = realFetch;
  for (const d of tmpDirs) fs.rmSync(d, { recursive: true, force: true });
  assert.equal(fetchCalls, 0, "no test may reach the network");
});

/** Read-only in-memory Morpho chain answering Multicall3 aggregate3 batches and Borrow eth_getLogs. */
function mockChain({ head = HEAD, events = [], positions = POS, failLogsFor = new Set(), chainId = 1n } = {}) {
  const sel = Object.fromEntries(Object.entries(W.ABI).map(([k, f]) => [f.selector, k]));
  const chain = {
    head,
    events,
    failLogsFor,
    price: PRICE,
    methods: [],
    async call(method, params = []) {
      chain.methods.push(method);
      S.assertReadOnlyMethod(method);
      if (method === "eth_chainId") return q(chainId);
      if (method === "eth_blockNumber") return q(chain.head);
      if (method === "eth_getBlockByNumber") return { number: q(chain.head), timestamp: q(BigInt(NOW / 1000)), baseFeePerGas: "0x1" };
      if (method === "eth_gasPrice") return q(1_000_000_000n);
      if (method === "eth_getLogs") {
        const f = params[0];
        if (chain.failLogsFor.has(f.topics[1])) throw new S.RpcTransportError("socket hang up", { network: true });
        const from = BigInt(f.fromBlock);
        const to = BigInt(f.toBlock);
        return chain.events
          .filter((e) => e.marketId === f.topics[1] && e.block >= from && e.block <= to)
          .map((e) => ({ address: MORPHO, topics: [f.topics[0], e.marketId, word(e.borrower), word(addr(9))], blockNumber: q(e.block), data: "0x" }));
      }
      if (method === "eth_call") {
        const [calls] = S.abiDecode(S.FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
        const rows = calls.map(([target, , cd]) => {
          const name = sel[cd.slice(0, 10)];
          const args = name ? S.abiDecode(W.ABI[name].inTypes, `0x${cd.slice(10)}`) : [];
          const out = (v) => [true, S.abiEncode(W.ABI[name].outTypes, v)];
          switch (name) {
            case "market": return out([10_000_000n * E6, 0n, 9_000_000n * E6, 9_000_000n * E6 * E6, BigInt(NOW / 1000), 0n]);
            case "idToMarketParams": return out([LOAN, COLL, ORACLE, IRM_ADDR, LLTV]);
            case "preLiquidationParams": return out([PRE_LLTV, 500n * 10n ** 15n, WAD, 1_010n * 10n ** 15n, 1_050n * 10n ** 15n, ORACLE]);
            case "position": {
              const [c, d] = positions.get(args[1]) ?? [0n, 0n];
              return out([0n, d * E6, c]);
            }
            case "isAuthorized": return out([true]);
            case "rateAtTarget": return out([(40n * 10n ** 15n) / W.SECONDS_PER_YEAR]);
            case "oraclePrice": return target === ORACLE ? out([chain.price]) : [false, "0x"];
            case "decimals": return out([6n]);
            default: return [false, "0x"];
          }
        });
        return S.abiEncode(S.FN_AGGREGATE3.outTypes, [rows]);
      }
      throw new Error(`unexpected ${method}`);
    },
  };
  return chain;
}

const DEEP = { reserveIn: (10_000n * WAD).toString(), reserveOut: (30_000_000n * E6).toString(), feeBps: "5" };
const THIN = { reserveIn: (2n * WAD).toString(), reserveOut: (6_000n * E6).toString(), feeBps: "30" };
const target = (marketId, borrower, exitCpmm = DEEP) => ({ marketId, borrower, preLiquidation: PL[marketId], loanPriceUsd: "1", ...(exitCpmm ? { exitCpmm } : {}) });
const events = (marketId = MKT_A) => [
  { marketId, borrower: B.hot, block: HEAD - 14_000n },
  { marketId, borrower: B.warm, block: HEAD - 9_000n },
  { marketId, borrower: B.cold, block: HEAD - 500n },
  { marketId, borrower: B.zero, block: HEAD - 400n },
  { marketId, borrower: B.big, block: HEAD - 20n },
];

function cfgFor(extra = {}, file = null) {
  return W.morphoConfigFromEnv({
    MORPHO_RPC_URLS: "https://x.test",
    MORPHO_BLUE: MORPHO,
    MORPHO_TARGETS_FILE: "targets.json",
    MORPHO_NATIVE_PRICE_USD: "3000",
    MORPHO_DISCOVERY_BLOCKS: "0", // isolate the durable index from the one-window discovery
    ...(file ? { HIDDEN_EDGES_MORPHO_INDEX_PATH: file, HIDDEN_EDGES_MORPHO_INDEX_START_BLOCK: String(HEAD - 15_000n) } : {}),
    ...extra,
  });
}
const scan = (cfg, chain, targets, opts = {}) =>
  W.scanMorpho({ cfg, rpc: chain, nowMs: NOW, readFile: () => ({ targets }), ...opts });
const byBorrower = (out) => new Map(out.results.map((r) => [r.borrower, r]));

// =================================================================================================================
describe("W67-MAX config defaults stay backwards compatible", () => {
  it("the durable index is off unless HIDDEN_EDGES_MORPHO_INDEX_PATH is set; sizing and tiers have safe defaults", () => {
    const cfg = cfgFor();
    assert.equal(cfg.index, null);
    assert.deepEqual(cfg.sizing.flashSources.map((s) => s.name), ["morpho_blue", "balancer_v2", "uniswap_v4"]);
    assert.equal(cfg.sizing.minNetProfitWei, 1n);
    assert.equal(cfg.sizing.rankBy, W.RANK_BY_NET);
    assert.deepEqual(cfg.tiering, { hotBps: 200n, warmBps: 800n, cadence: { HOT: 1, WARM: 2, COLD: 8 } });
    const ic = cfgFor({ HIDDEN_EDGES_MORPHO_INDEX_MARKET_START_BLOCKS: `${MKT_B.toUpperCase().replace("0X", "0x")}:123` }, "idx.json").index;
    assert.equal(ic.path, path.resolve("idx.json"));
    assert.equal(ic.startBlock, HEAD - 15_000n);
    assert.equal(ic.marketStartBlocks.get(MKT_B), 123n);
    assert.equal(ic.pruneEveryCycles, 0);
    for (const bad of [
      { HIDDEN_EDGES_MORPHO_MIN_NET_PROFIT_WEI: "0" },
      { HIDDEN_EDGES_MORPHO_TIER_CADENCE: "2,4,8" },
      { HIDDEN_EDGES_MORPHO_TIER_HOT_BPS: "900" },
      { HIDDEN_EDGES_MORPHO_RANK_BY: "usd" },
      { HIDDEN_EDGES_MORPHO_FLASH_SOURCES: "AAVE_V3:1.5" },
      { HIDDEN_EDGES_MORPHO_INDEX_PATH: "x.json", HIDDEN_EDGES_MORPHO_INDEX_MARKET_START_BLOCKS: "nope" },
    ]) assert.throws(() => cfgFor(bad), /INVALID_INPUT/, JSON.stringify(bad));
  });

  it("index disabled: no eth_chainId, no index file, every method read-only, exports kept", async () => {
    const chain = mockChain({ events: events() });
    const out = await scan(cfgFor(), chain, [target(MKT_A, B.hot)]);
    assert.equal(out.status, "OK", out.summary?.detail);
    assert.equal(out.summary.morphoIndex, undefined);
    assert.equal(out.results.length, 1);
    assert.ok(!chain.methods.includes("eth_chainId"));
    assert.ok(chain.methods.every((m) => S.READ_ONLY_METHODS.has(m)));
    for (const k of ["scanMorpho", "collectMorpho", "evaluatePreLiquidation", "planPreLiquidation", "discoverBorrowers", "parseTargets"]) {
      assert.equal(typeof W[k], "function", k);
    }
    assert.equal(Z.LIVE_BROADCAST_CAPABLE, false);
    assert.equal(I.LIVE_BROADCAST_CAPABLE, false);
  });
});

describe("W67-MAX durable borrower index wired into the watcher", () => {
  it("multi-cycle incremental indexing, merge with static targets (lower-case dedup), restart reload from disk", async () => {
    const file = path.join(tmpDir(), "morpho_index.json");
    const cfg = cfgFor({}, file);
    const chain = mockChain({ events: events() });
    // the static target is spelled upper-case: it must dedup against the indexed lower-case borrower
    const statics = [target(MKT_A, B.hot.toUpperCase().replace("0X", "0x"))];
    const out1 = await scan(cfg, chain, statics, { cycle: 1 });
    assert.equal(out1.status, "OK", out1.summary?.detail);
    const rep1 = out1.summary.morphoIndex;
    assert.equal(rep1.status, "OK");
    assert.equal(rep1.markets[MKT_A].lastIndexedBlock, HEAD);
    assert.equal(rep1.markets[MKT_A].borrowers, 5);
    assert.equal(out1.results.length, 4, "hot (static, once), warm, cold, big; the zero-share borrower is not evaluated");
    assert.equal(new Set(out1.results.map((r) => r.borrower)).size, 4);
    assert.equal(out1.summary.skipped, 1);
    assert.ok(fs.existsSync(file));

    // cycle 2: two new blocks with a new borrower; only the reorg lookback + new range is read
    chain.head = HEAD + 2n;
    chain.events.push({ marketId: MKT_A, borrower: B.late, block: HEAD + 1n });
    chain.methods.length = 0;
    const out2 = await scan(cfg, chain, statics, { cycle: 2 });
    assert.equal(out2.summary.morphoIndex.markets[MKT_A].lastIndexedBlock, HEAD + 2n);
    assert.equal(out2.summary.morphoIndex.markets[MKT_A].newBorrowers, 1);
    assert.equal(chain.methods.filter((m) => m === "eth_getLogs").length, 1, "one incremental chunk");
    assert.ok(byBorrower(out2).has(B.late));

    // restart: a fresh process re-reads the file; with the logs RPC down the persisted borrowers are still scanned
    const down = mockChain({ head: HEAD + 2n, failLogsFor: new Set([MKT_A]) });
    const out3 = await scan(cfgFor({}, file), down, statics, { cycle: 1 });
    assert.equal(out3.status, "OK");
    assert.equal(out3.summary.morphoIndex.status, "DEGRADED");
    assert.equal(out3.summary.morphoIndex.markets[MKT_A].status, "RPC_ERROR");
    assert.equal(out3.results.length, 5, "borrowers survived the restart from disk");
  });

  it("zero-share pruning runs on its cycle cadence and persists", async () => {
    const file = path.join(tmpDir(), "morpho_index.json");
    const cfg = cfgFor({ HIDDEN_EDGES_MORPHO_INDEX_PRUNE_EVERY: "2" }, file);
    const chain = mockChain({ events: events() });
    const o1 = await scan(cfg, chain, [target(MKT_A, B.hot)], { cycle: 1 });
    assert.equal(o1.summary.morphoIndex.pruneRan, false);
    assert.equal(o1.summary.morphoIndex.markets[MKT_A].borrowers, 5);
    const o2 = await scan(cfg, chain, [target(MKT_A, B.hot)], { cycle: 2 });
    assert.equal(o2.summary.morphoIndex.pruneRan, true);
    assert.equal(o2.summary.morphoIndex.markets[MKT_A].pruned, 1);
    const idx = I.loadBorrowerIndex(file, { chainId: 1, morpho: MORPHO });
    assert.deepEqual(I.borrowersForMarket(idx, MKT_A), [B.hot, B.warm, B.cold, B.big].sort());
  });

  it("corrupt, wrong-chain and symlinked index files are refused untouched; static targets are still scanned", async () => {
    const dir = tmpDir();
    const corrupt = path.join(dir, "corrupt.json");
    fs.writeFileSync(corrupt, "{not json");
    const foreign = path.join(dir, "foreign.json");
    fs.writeFileSync(foreign, I.serializeIndex(I.emptyIndex({ chainId: 8453, morpho: MORPHO })));
    const cases = [[corrupt, "INDEX_CORRUPT"], [foreign, "INDEX_CHAIN_MISMATCH"]];
    const link = path.join(dir, "link.json");
    try {
      fs.symlinkSync(foreign, link);
      cases.push([link, "INDEX_SYMLINK_REFUSED"]);
    } catch {
      /* symlinks need privileges on Windows; covered where the OS allows */
    }
    for (const [file, code] of cases) {
      const before = fs.readFileSync(file);
      const out = await scan(cfgFor({}, file), mockChain({ events: events() }), [target(MKT_A, B.hot)]);
      assert.equal(out.status, "OK");
      assert.equal(out.summary.morphoIndex.status, "REFUSED");
      assert.match(out.summary.morphoIndex.error, new RegExp(code));
      assert.equal(out.results.length, 1, "only the operator-listed target");
      assert.deepEqual(fs.readFileSync(file), before, "the refused file is never clobbered");
    }
    // a wrong-chain RPC is refused the same way and writes nothing
    const fresh = path.join(dir, "fresh.json");
    const out = await scan(cfgFor({}, fresh), mockChain({ events: events(), chainId: 8453n }), [target(MKT_A, B.hot)]);
    assert.equal(out.summary.morphoIndex.status, "REFUSED");
    assert.match(out.summary.morphoIndex.error, /RPC_WRONG_CHAIN/);
    assert.equal(fs.existsSync(fresh), false);
  });

  it("per-market fault isolation: a failing market never poisons another", async () => {
    const file = path.join(tmpDir(), "morpho_index.json");
    const chain = mockChain({ events: [...events(MKT_A), { marketId: MKT_B, borrower: B.warm, block: HEAD - 3n }], failLogsFor: new Set([MKT_B]) });
    const out = await scan(cfgFor({}, file), chain, [target(MKT_A, B.hot), target(MKT_B, B.cold)]);
    const rep = out.summary.morphoIndex;
    assert.equal(rep.status, "DEGRADED");
    assert.equal(rep.markets[MKT_A].status, "OK");
    assert.equal(rep.markets[MKT_A].borrowers, 5);
    assert.equal(rep.markets[MKT_B].status, "RPC_ERROR");
    assert.equal(out.results.filter((r) => r.marketId === MKT_A).length, 4);
    assert.deepEqual(out.results.filter((r) => r.marketId === MKT_B).map((r) => r.borrower), [B.cold]);
    // a market without any start block is reported, not indexed
    const rep2 = (await W.advanceMorphoBorrowerIndex({
      cfg: { ...cfgFor({}, file), index: { ...cfgFor({}, file).index, startBlock: null } }, rpc: chain, headNumber: HEAD, marketIds: [MKT_A],
    })).report;
    assert.equal(rep2.status, "NO_MARKETS");
    assert.equal(rep2.markets[MKT_A].status, "NO_START_BLOCK");
  });
});

// =================================================================================================================
const USDC_NATIVE = WAD / 3_000n;
function sizerInput(overrides = {}) {
  return {
    kind: "morpho_preliq",
    seize: { model: "oracle_lif", incentiveFactorWad: 1_050n * 10n ** 15n, collateralPrice: PRICE },
    amm: { model: "cpmm", reserveIn: 10_000n * WAD, reserveOut: 30_000_000n * E6, feeBps: 5n },
    flashSources: ["MORPHO", "BALANCER", "UNIV4", "AAVE_V3"],
    maxRepayAssets: 200_000n * E6,
    collateralAssets: 1_000n * WAD,
    loanToken: { decimals: 6, priceNativeWad: USDC_NATIVE },
    gasUnits: 600_000n,
    baseFeePerGasWei: 1_000_000_000n,
    bidShareBps: 5_000n,
    maxPriorityCapWei: 10n ** 17n,
    ...overrides,
  };
}

describe("W67-MAX global multi-lender flash sizing", () => {
  it("evaluates every source: a deep 5-bps AAVE_V3 beats shallow 0-bps MORPHO / UNIV4 when it nets strictly more", () => {
    const r = Z.planFlashloanLiquidationGlobal(sizerInput({
      flashSources: [{ name: "MORPHO", maxAssets: 5_000n * E6 }, { name: "UNIV4", maxAssets: 8_000n * E6 }, "AAVE_V3"],
    }));
    assert.equal(r.selection, "GLOBAL_ALL_SOURCES");
    assert.equal(r.sourcesEvaluated.length, 3, "no early stop on the first shallow lender");
    assert.equal(r.executable, true, r.reason);
    assert.equal(r.flashSource, "aave_v3");
    assert.equal(r.flashFeeBps, 5n);
    for (const s of r.sourcesEvaluated) assert.ok(r.netProfitWei >= s.netProfitWei, s.flashSource);
    assert.ok(r.netProfitWei > r.sourcesEvaluated.find((s) => s.flashSource === "uniswap_v4").netProfitWei);
    assert.ok(r.netProfitWei > 0n && r.netProfitWei - r.priorityFeeWei >= r.minNetProfitWei && r.minNetProfitWei >= 1n);
    assert.ok(r.netProfitWei >= r.naive.netProfitWei);
  });

  it("when the deep lender's fee costs more than the depth gains, the zero-fee lender wins; ties go to canonical order", () => {
    const shallowEnough = Z.planFlashloanLiquidationGlobal(sizerInput({ flashSources: ["AAVE_V3", "MORPHO"] }));
    assert.equal(shallowEnough.flashSource, "morpho_blue");
    const tie = Z.planFlashloanLiquidationGlobal(sizerInput({ flashSources: ["UNIV4", "BALANCER", "MORPHO"] }));
    assert.equal(tie.flashSource, "morpho_blue");
    assert.equal(new Set(tie.sourcesEvaluated.map((s) => s.netProfitWei)).size, 1, "identical nets");
    assert.throws(() => Z.planFlashloanLiquidationGlobal(sizerInput({ flashSources: ["MORPHO", "morpho_blue"] })), /INVALID_INPUT/);
    assert.throws(() => Z.planFlashloanLiquidationGlobal(sizerInput({ minNetProfitWei: 0n })), /INVALID_INPUT/);
    assert.equal(Z.resolveFlashSource({ name: "AAVE_V3", feeBps: 0n }).feeBps, 0n, "a stated premium wins");
  });

  it("thin exit AMM: the optimal partial repay nets strictly more than the naive 100 % repay", () => {
    const r = Z.planFlashloanLiquidationGlobal(sizerInput({ amm: { model: "cpmm", reserveIn: 20n * WAD, reserveOut: 60_000n * E6, feeBps: 30n } }));
    assert.equal(r.executable, true, r.reason);
    assert.ok(r.optimalRepayAssets < r.naive.repayAssets);
    assert.ok(r.netProfitWei > r.naive.netProfitWei);
    assert.equal(typeof r.netProfitWei, "bigint");
  });

  it("zero-seize and unprofitable positions fail closed with no bid", () => {
    const zero = Z.planFlashloanLiquidationGlobal(sizerInput({ collateralAssets: 0n }));
    assert.equal(zero.executable, false);
    assert.equal(zero.priorityFeeWei, 0n);
    const loss = Z.planFlashloanLiquidationGlobal(sizerInput({ seize: { model: "oracle_lif", incentiveFactorWad: WAD, collateralPrice: PRICE } }));
    assert.equal(loss.executable, false);
    assert.equal(loss.reason, "NOT_PROFITABLE");
    assert.equal(loss.priorityFeeWei, 0n);
    const floor = Z.planFlashloanLiquidationGlobal(sizerInput({ minNetProfitWei: 10n ** 30n }));
    assert.equal(floor.executable, false);
  });

  it("exact BigInt above 2^53: no Number on the money path", () => {
    const r = Z.planFlashloanLiquidationGlobal(sizerInput({
      amm: { model: "cpmm", reserveIn: 10n ** 30n, reserveOut: 3n * 10n ** 21n * E6, feeBps: 5n },
      maxRepayAssets: 10n ** 20n, collateralAssets: 10n ** 30n,
    }));
    assert.equal(r.executable, true, r.reason);
    assert.ok(r.optimalRepayAssets > 2n ** 53n);
    for (const k of ["optimalRepayAssets", "seizedCollateralAssets", "netProfitWei", "priorityFeeWei"]) assert.equal(typeof r[k], "bigint", k);
    assert.throws(() => Z.planFlashloanLiquidationGlobal(sizerInput({ maxRepayAssets: 1e6 })), /INVALID_INPUT/);
  });
});

// =================================================================================================================
describe("W67-MAX predictive preLltv delta, HOT / WARM / COLD tiers and priority", () => {
  const tiering = W.morphoTieringConfigFromEnv({});
  it("exact oracle drop to preLltv and lltv, tiered at 2 % / 8 %", () => {
    const d = W.preLltvDelta({ ltvNowWad: 770n * 10n ** 15n, preLltvWad: PRE_LLTV, lltvWad: LLTV }, tiering);
    assert.equal(d.tier, W.TIER_WARM);
    assert.equal(d.oracleDropToPreLltvBps, 375n); // (0.80 - 0.77) / 0.80
    assert.equal(d.oracleDropToPreLltvWad, 37_500_000_000_000_000n);
    assert.equal(d.oracleDropToLltvBps, 1_046n); // floor((0.86 - 0.77) / 0.86 * 1e4)
    assert.equal(d.ltvBufferToPreLltvWad, 30n * 10n ** 15n);
    assert.equal(W.preLltvDelta({ ltvNowWad: 784n * 10n ** 15n, preLltvWad: PRE_LLTV, lltvWad: LLTV }, tiering).tier, W.TIER_HOT); // 200 bps
    assert.equal(W.preLltvDelta({ ltvNowWad: 735n * 10n ** 15n, preLltvWad: PRE_LLTV, lltvWad: LLTV }, tiering).tier, W.TIER_COLD); // 812 bps
    const inWindow = W.preLltvDelta({ ltvNowWad: 830n * 10n ** 15n, preLltvWad: PRE_LLTV, lltvWad: LLTV }, tiering);
    assert.equal(inWindow.tier, W.TIER_HOT);
    assert.equal(inWindow.oracleDropToPreLltvWad, 0n);
    assert.equal(W.tierDue("HOT", 7, tiering.cadence), true);
    assert.equal(W.tierDue("WARM", 3, tiering.cadence), false);
    assert.equal(W.tierDue("COLD", 16, tiering.cadence), true);
    assert.equal(W.tierDue(undefined, 3, tiering.cadence), true);
  });

  it("priority: executable sized by descending exact net (or per gas), then tier, then drop", () => {
    const sized = (net, gas = 600_000n) => ({ flashSizing: { executable: true, expectedNetProfitWei: net, gasUnits: gas } });
    const xs = [
      { opportunityId: "c", preLltvDelta: { tier: "COLD", oracleDropToPreLltvWad: 9n } },
      { opportunityId: "a", ...sized(5n * 10n ** 18n + 1n) },
      { opportunityId: "h", preLltvDelta: { tier: "HOT", oracleDropToPreLltvWad: 3n } },
      { opportunityId: "b", ...sized(5n * 10n ** 18n) },
      { opportunityId: "h0", preLltvDelta: { tier: "HOT", oracleDropToPreLltvWad: 0n } },
    ];
    assert.deepEqual(xs.slice().sort((x, y) => W.compareMorphoPriority(x, y)).map((x) => x.opportunityId), ["a", "b", "h0", "h", "c"]);
    const g = [{ opportunityId: "p", ...sized(10n, 1_000n) }, { opportunityId: "q", ...sized(6n, 500n) }];
    assert.deepEqual(g.sort((x, y) => W.compareMorphoPriority(x, y, W.RANK_BY_NET_PER_GAS)).map((x) => x.opportunityId), ["q", "p"]);
  });

  it("scan: the largest pre-liquidation plan is first, sized calldata, a thin-route plan is vetoed", async () => {
    const chain = mockChain();
    const targets = [target(MKT_A, B.hot, THIN), target(MKT_A, B.warm), target(MKT_A, B.cold), target(MKT_A, B.big)];
    const out = await scan(cfgFor({ HIDDEN_EDGES_MORPHO_FLASH_SOURCES: "MORPHO,BALANCER,UNIV4,AAVE_V3" }), chain, targets);
    assert.equal(out.status, "OK", out.summary?.detail);
    const res = byBorrower(out);
    assert.equal(res.get(B.hot).preLltvDelta.tier, "HOT");
    assert.equal(res.get(B.warm).preLltvDelta.tier, "WARM");
    assert.equal(res.get(B.cold).preLltvDelta.tier, "COLD");
    assert.deepEqual(out.summary.tiers, { HOT: 2, WARM: 1, COLD: 1 });
    const big = out.plans[0];
    assert.equal(big.borrower, B.big);
    assert.equal(big.flashSizing.status, "SIZED");
    assert.equal(big.flashSizing.executable, true, big.flashSizing.reason);
    assert.equal(big.flashSizing.sourcesEvaluated.length, 4);
    assert.ok(big.expectedNetProfitWei > 0n && big.expectedNetProfitWei - big.priorityBidWei >= 1n);
    assert.ok(big.flashSizing.expectedNetProfitWei >= big.flashSizing.naiveFullRepayNetWei);
    const [, seized] = S.abiDecode(W.ABI.preLiquidate.inTypes, `0x${big.calldata.slice(10)}`);
    assert.equal(seized, big.flashSizing.seizedAssets);
    const hot = out.plans.find((p) => p.borrower === B.hot);
    assert.equal(res.get(B.hot).executable, true, "the USD model alone would execute it");
    assert.equal(hot.wouldExecute, false, "the exact thin-route sizing vetoes it");
    assert.equal(hot.calldata, null);
    assert.ok(hot.sizingVeto);
    assert.equal(out.ranking[0].opportunityId, big.opportunityId);
    assert.ok(chain.methods.every((m) => S.READ_ONLY_METHODS.has(m)));
  });

  it("tier cadence: WARM / COLD indexed borrowers wait their turn, HOT and operator-listed run every tick", async () => {
    const file = path.join(tmpDir(), "morpho_index.json");
    const cfg = cfgFor({}, file);
    const chain = mockChain({ events: events() });
    const state = W.createMorphoScanState();
    const statics = [target(MKT_A, B.cold)];
    const o1 = await scan(cfg, chain, statics, { cycle: 1, morphoState: state });
    assert.equal(o1.results.length, 4);
    assert.equal(o1.summary.tierDeferred, 0);
    const o3 = await scan(cfg, chain, statics, { cycle: 3, morphoState: state });
    assert.deepEqual(o3.results.map((r) => r.borrower).sort(), [B.cold, B.hot, B.big].sort(), "warm deferred, static cold kept");
    assert.equal(o3.summary.tierDeferred, 2, "warm + the zero-share (COLD) borrower");
    const o8 = await scan(cfg, chain, statics, { cycle: 8, morphoState: state });
    assert.equal(o8.summary.tierDeferred, 0);
  });
});

// =================================================================================================================
describe("W67-MAX runner wiring stays disarmed and read-only", () => {
  it("buildConfig carries the optional index / sizing / tiers; runCycle is dry-run with zero broadcast", async () => {
    const dir = tmpDir();
    const cfg = R.buildConfig({ HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir: dir });
    assert.equal(cfg.morpho.index, null);
    assert.ok(cfg.morpho.sizing && cfg.morpho.tiering);
    const breaker = S.createCircuitBreaker({ stateDir: dir, now: () => NOW });
    const morphoState = W.createMorphoScanState();
    const doc = await R.runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, rpcFor: () => null, lastAlerts: new Map(), say: () => {}, morphoState });
    assert.equal(doc.armed, false);
    assert.equal(doc.dryRun, true);
    assert.equal(doc.broadcastCapable, false);
    assert.equal(doc.scanners.morpho.status, "OK");
    assert.deepEqual(doc.scanners.morpho.summary.tiers, { HOT: 4, WARM: 0, COLD: 0 });
    assert.ok(morphoState.tierMemory.size >= 4, "the runner's tier memory is fed each cycle");
  });

  it("the indexer refuses write methods before any client sees them; module imports stay local", () => {
    const inner = mockChain();
    const ro = I.readOnlyRpc(inner);
    for (const m of ["eth_sendRawTransaction", "eth_sendTransaction", "eth_sign"]) {
      assert.throws(() => ro.call(m, []), (e) => e.code === "RPC_METHOD_FORBIDDEN");
    }
    assert.equal(inner.methods.length, 0);
    const src = fs.readFileSync(path.join(BOT_DIR, "morpho_preliq_watcher.mjs"), "utf8");
    const imports = [...src.matchAll(/^import[^;]*?from\s+"([^"]+)"/gm)].map((m) => m[1]);
    assert.deepEqual(imports.filter((s) => !s.startsWith("node:")).sort(), ["./flashloan_optimal_sizer.mjs", "./morpho_borrower_indexer.mjs", "./rpc_and_safety.mjs"]);
    assert.ok(!/eth_sendRawTransaction|signTransaction|privateKey/i.test(src));
  });
});

// =================================================================================================================
// Review regressions (PR #712 adversarial review: P1-1..P1-4, P2-1..P2-3)
// =================================================================================================================
const SCALE = 10n ** 36n;
const VS = 1_000_000n;
const up = (x, y, d) => (x * y + d - 1n) / d;
const PRE = { preLltvWad: PRE_LLTV, lltvWad: LLTV, preLcf1Wad: 500n * 10n ** 15n, preLcf2Wad: WAD, preLif1Wad: 1_010n * 10n ** 15n, preLif2Wad: 1_050n * 10n ** 15n };
const OPT = { minNetProfitUsdMicro: 1n, maxTelemetryAgeMs: 15_000, alertHorizonBlocks: 7_200 };

/** Independent re-statement of PreLiquidation.preLiquidate(borrower, seizedAssets, 0, data) (no accrual: lastUpdate = now). */
function contractPreLiquidate(pos, seized) {
  const collQ = (pos.collateralAssets * pos.oraclePrice) / SCALE;
  const borrowed = up(pos.borrowShares, pos.totalBorrowAssets + 1n, pos.totalBorrowShares + VS);
  const ltv = up(borrowed, WAD, collQ);
  if (!(ltv > PRE.preLltvWad && ltv <= PRE.lltvWad)) return { ok: false, why: "LTV_OUTSIDE_WINDOW" };
  const quotient = ((ltv - PRE.preLltvWad) * WAD) / (PRE.lltvWad - PRE.preLltvWad);
  const preLif = (quotient * (PRE.preLif2Wad - PRE.preLif1Wad)) / WAD + PRE.preLif1Wad;
  const preLcf = (quotient * (PRE.preLcf2Wad - PRE.preLcf1Wad)) / WAD + PRE.preLcf1Wad;
  const repaidShares = up(up(up(seized, pos.oraclePrice, SCALE), WAD, preLif), pos.totalBorrowShares + VS, pos.totalBorrowAssets + 1n);
  if (repaidShares > (pos.borrowShares * preLcf) / WAD) return { ok: false, why: "PRELIQ_CLOSE_FACTOR" };
  if (seized > pos.collateralAssets) return { ok: false, why: "INSUFFICIENT_COLLATERAL" };
  return { ok: true, repaidShares, repaidAssets: up(repaidShares, pos.totalBorrowAssets + 1n, pos.totalBorrowShares + VS) };
}

let fz = 0x712_2026_1206n;
const rand = (n) => {
  fz = (fz * 6_364_136_223_846_793_005n + 1_442_695_040_888_963_407n) & ((1n << 64n) - 1n);
  return (fz >> 11n) % n;
};

/** An 18-decimal loan (DAI) / WETH position built exactly as collectMorpho builds it. */
function pos18({ collateral, price, tba, tbs, ltvWad, exitCpmm }) {
  const collQ = (collateral * price) / SCALE;
  // share-level noise: real debt is never an exact multiple of collQ * ltv / WAD
  const borrowShares = (((collQ * ltvWad) / WAD) * (tbs + VS)) / (tba + 1n) + rand(10n ** 15n);
  const headTs = BigInt(NOW / 1000);
  return {
    opportunityId: "fuzz", chain: "ethereum", marketId: MKT_A, borrower: B.hot, preLiquidation: PL[MKT_A],
    collateralQuotedAssets: collQ, borrowedAssets: up(borrowShares, tba + 1n, tbs + VS), loanDecimals: 18, loanPriceUsdWad: WAD,
    oraclePrice: price, ...PRE, utilizationWad: 900n * 10n ** 15n, rateAtTargetPerSecWad: (40n * 10n ** 15n) / W.SECONDS_PER_YEAR,
    lastUpdateS: headTs, headTimestampS: headTs, headBlock: HEAD, blockTimeMs: 12_000n, dexSwapFeeBps: 5n, dexSlippageBps: 10n,
    flashLoanFeeBps: 0n, gasCostUsdMicro: 1_000_000n, optedIn: true, timestampMs: NOW,
    collateralAssets: collateral, borrowShares, totalBorrowAssets: tba, totalBorrowShares: tbs, exitCpmm,
  };
}
const SZ_CTX = { nativePriceUsdWad: 3_000n * WAD, baseFeePerGasWei: 1_000_000_000n, gasUnits: 600_000n };

describe("W67-MAX review P1-2: sized preLiquidate calldata respects Morpho PreLiquidation's own rounding", () => {
  it("100-trial 18-decimal DAI/WETH deep-pool fuzz: 0 close-factor reverts on every executable sized plan", () => {
    const sizing = cfgFor({ HIDDEN_EDGES_MORPHO_FLASH_SOURCES: "MORPHO,BALANCER,UNIV4,AAVE_V3" }).sizing;
    let executable = 0;
    let reverts = 0;
    let oldWouldRevert = 0;
    let clamped = 0;
    for (let i = 0; i < 100; i++) {
      const price = (2_000n + rand(2_000n)) * SCALE + rand(SCALE);
      const collateral = (1n + rand(500n)) * WAD + rand(WAD);
      const tba = (10n ** 24n) + rand(10n ** 27n);
      const tbs = tba * VS + rand(tba * VS / 5n); // shares a little cheaper than 1e6 per asset
      const ltvWad = PRE_LLTV + 5n * 10n ** 15n + rand(50n * 10n ** 15n);
      const deep = { model: "cpmm", reserveIn: 10n ** 30n, reserveOut: (10n ** 30n * price) / SCALE, feeBps: 1n };
      const pos = pos18({ collateral, price, tba, tbs, ltvWad, exitCpmm: deep });
      const r = W.evaluatePreLiquidation(pos, OPT, NOW);
      assert.equal(r.executable, true, `trial ${i}: ${r.skipReason}`);
      // the pre-fix sizing (LTV-inflated debt x preLCF) would hand the contract this seize at the full close factor
      const oldSeize = (((r.economics.repayAssets * r.economics.lifWad) / WAD) * SCALE) / price;
      if (!contractPreLiquidate(pos, oldSeize).ok) oldWouldRevert++;
      const s = W.sizeMorphoCandidate(pos, r, sizing, SZ_CTX);
      assert.equal(s.status, "SIZED", s.detail);
      if (!s.executable) continue;
      executable++;
      if (s.seizeClampedBy > 0n) clamped++;
      const sim = contractPreLiquidate(pos, s.seizedAssets);
      if (!sim.ok) reverts++;
      else {
        assert.equal(sim.repaidShares, s.repaidShares, `trial ${i}: repaidShares parity`);
        assert.equal(sim.repaidAssets, s.repayAssets, `trial ${i}: repaid assets parity`);
        assert.ok(s.expectedNetProfitWei > 0n && s.expectedNetProfitWei - s.priorityBidWei >= sizing.minNetProfitWei);
      }
    }
    assert.equal(reverts, 0, "0/100 close-factor reverts");
    assert.ok(executable >= 90, `executable ${executable}`);
    assert.ok(oldWouldRevert >= 50, `the fuzz exercises the pre-fix inflated-debt failure (${oldWouldRevert}/100)`);
    assert.ok(clamped >= 0);
  });

  it("standard liquidation sizes against the borrowed assets, never an LTV-inflated debt", () => {
    const pos = pos18({ collateral: 10n * WAD, price: 3_000n * SCALE, tba: 10n ** 25n, tbs: 10n ** 31n, ltvWad: 900n * 10n ** 15n, exitCpmm: { model: "cpmm", reserveIn: 10n ** 30n, reserveOut: 3n * 10n ** 33n, feeBps: 1n } });
    const r = W.evaluatePreLiquidation(pos, OPT, NOW);
    assert.equal(r.action, W.ACTION_STANDARD_LIQUIDATION);
    const s = W.sizeMorphoCandidate(pos, r, cfgFor().sizing, SZ_CTX);
    assert.equal(s.status, "SIZED");
    assert.ok(s.repayAssets <= pos.borrowedAssets);
  });
});

describe("W67-MAX review P1-1: a configured exit route never falls back to unsized calldata", () => {
  it("bad HIDDEN_EDGES_MORPHO_FLASH_SOURCES fail at config time", () => {
    for (const bad of ["MORPHO,morpho_blue", "MORPHO,,BALANCER", "MORPHO:0:1:2", "FOO", ",", "A1:1,A2:1,A3:1,A4:1,A5:1,A6:1,A7:1,A8:1,A9:1"]) {
      assert.throws(() => cfgFor({ HIDDEN_EDGES_MORPHO_FLASH_SOURCES: bad }), /INVALID_INPUT/, bad);
    }
    assert.deepEqual(cfgFor({ HIDDEN_EDGES_MORPHO_FLASH_SOURCES: "FOO:7:1000" }).sizing.flashSources, [{ name: "FOO", feeBps: 7n, maxAssets: 1000n }]);
  });

  it("SIZING_ERROR on a READY plan with exitCpmm vetoes it (no unsized full-repay calldata)", async () => {
    const cfg = cfgFor();
    const broken = { ...cfg, sizing: { ...cfg.sizing, flashSources: [{ name: "MORPHO" }, { name: "morpho_blue" }] } };
    const out = await scan(broken, mockChain(), [target(MKT_A, B.hot)]);
    const plan = out.plans.find((p) => p.borrower === B.hot);
    assert.equal(out.results[0].executable, true);
    assert.equal(plan.flashSizing.status, "SIZING_ERROR");
    assert.equal(plan.wouldExecute, false);
    assert.equal(plan.calldata, null);
    assert.equal(plan.sizingVeto, "INVALID_INPUT");
    // without an exit route the legacy USD-model plan is unchanged
    const legacy = await scan(cfg, mockChain(), [target(MKT_A, B.hot, null)]);
    assert.equal(legacy.plans[0].flashSizing.status, "NO_EXIT_ROUTE");
    assert.equal(legacy.plans[0].wouldExecute, true);
    assert.notEqual(legacy.plans[0].calldata, null);
  });
});

describe("W67-MAX review P1-3: sized net drives expectedNetUsdMicro and live-plan ranking", () => {
  it("a thin partial-repay plan reports its sized net, and buildMorphoPreLiqPlans ranks the deep plan first", async () => {
    const { buildMorphoPreLiqPlans } = await import("../../hidden_edges_live_plans.mjs");
    const MID = { reserveIn: (20n * WAD).toString(), reserveOut: (60_000n * E6).toString(), feeBps: "30" };
    const out = await scan(cfgFor(), mockChain(), [target(MKT_A, B.hot, MID), target(MKT_A, B.big)]);
    const thin = out.plans.find((p) => p.borrower === B.hot);
    const deep = out.plans.find((p) => p.borrower === B.big);
    for (const p of [thin, deep]) {
      assert.equal(p.flashSizing.executable, true, p.flashSizing.reason);
      assert.equal(p.expectedNetUsdMicro, (p.expectedNetProfitWei * 3_000n * WAD) / 10n ** 30n);
    }
    const linear = out.results.find((r) => r.borrower === B.hot).executableNetProfitUsdMicro;
    assert.ok(thin.expectedNetUsdMicro < linear, "the linear full-repay estimate is no longer reported");
    const route = {
      chainId: 1, loanToken: LOAN, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000",
      unwind: [{ kind: "uniV3ExactInputSingle", router: addr(0x20), tokenIn: COLL, tokenOut: LOAN, fee: 500, recipient: "$EXECUTOR" }],
    };
    const { plans } = buildMorphoPreLiqPlans({ morphoPlans: out.plans, routes: new Map([[MKT_A, route]]), executorByChain: new Map([[1, addr(0xe5e5)]]), nativeUsdMicro: 3_000_000_000n, chainId: 1 });
    assert.equal(plans.length, 2);
    // live plans carry the exact sized wei (in watcher order: deep first), never the linear USD estimate. W68 round 4:
    // the signer gates on the sized profit BEFORE gas (it deducts the landed gas itself); the sized net ranks
    const sized = out.plans.filter((p) => p.wouldExecute);
    assert.deepEqual(plans.map((lp) => lp.expectedProfitWei), sized.map((p) => p.expectedGrossProfitWei));
    assert.deepEqual(plans.map((lp) => lp.rankProfitWei), sized.map((p) => p.expectedNetProfitWei));
    for (const p of sized) assert.ok(p.expectedGrossProfitWei > p.expectedNetProfitWei, "before gas > after gas");
    const best = [...plans].sort((a, b) => (a.rankProfitWei > b.rankProfitWei ? -1 : 1))[0];
    assert.equal(best.rankProfitWei, deep.expectedNetProfitWei);
    assert.ok(deep.expectedNetProfitWei > thin.expectedNetProfitWei);
  });
});

describe("W67-MAX review P1-4: tier memory invalidation", () => {
  const setup = async () => {
    const file = path.join(tmpDir(), "morpho_index.json");
    const cfg = cfgFor({}, file);
    const chain = mockChain({ events: events() });
    const state = W.createMorphoScanState();
    const statics = [target(MKT_A, B.hot)];
    await scan(cfg, chain, statics, { cycle: 1, morphoState: state });
    return { cfg, chain, state, statics };
  };
  const key = (b) => `${MKT_A}:${b}`;

  it("a zero-price market glitch never demotes HOT to COLD", async () => {
    const { cfg, chain, state, statics } = await setup();
    assert.equal(state.tierMemory.get(key(B.big)), "HOT");
    chain.price = 0n;
    const out = await scan(cfg, chain, statics, { cycle: 2, morphoState: state });
    assert.equal(out.results.length, 0);
    assert.equal(state.tierMemory.get(key(B.big)), "HOT");
    assert.equal(state.tierMemory.get(key(B.hot)), "HOT");
    assert.equal(state.tierMemory.get(key(B.zero)), "COLD", "a real zero position is still COLD");
    assert.equal(state.lastOraclePrice.get(MKT_A), PRICE, "the glitch never resets the reference price");
  });

  it("an oracle price drop cancels WARM / COLD deferral on the very same cycle", async () => {
    const { cfg, chain, state, statics } = await setup();
    const same = await scan(cfg, chain, statics, { cycle: 3, morphoState: state });
    assert.equal(same.summary.tierDeferred, 3, "unchanged price: warm, cold and zero deferred");
    assert.equal(same.summary.oracleInvalidated, 0);
    chain.price = PRICE - 1n;
    const crash = await scan(cfg, chain, statics, { cycle: 5, morphoState: state });
    assert.equal(crash.summary.tierDeferred, 0);
    assert.equal(crash.summary.oracleInvalidated, 1);
    assert.ok(byBorrower(crash).has(B.warm));
  });

  it("a new Borrow by a COLD / WARM borrower re-evaluates it on that cycle", async () => {
    const { cfg, chain, state, statics } = await setup();
    assert.equal(state.tierMemory.get(key(B.warm)), "WARM");
    chain.head = HEAD + 2n;
    chain.events.push({ marketId: MKT_A, borrower: B.warm, block: HEAD + 1n });
    const out = await scan(cfg, chain, statics, { cycle: 3, morphoState: state });
    assert.equal(out.summary.morphoIndex.tierInvalidatedByBorrow, 1);
    assert.ok(byBorrower(out).has(B.warm), "evaluated despite its WARM cadence");
    assert.equal(out.summary.tierDeferred, 2, "only the COLD and zero-share borrowers wait");
  });
});

describe("W67-MAX review P2-1: priority order before the 2,000 cap", () => {
  it("2,005 borrowers on a COLD tick: the high-address HOT borrower is never starved", () => {
    const mk = (i) => ({ marketId: MKT_A, borrower: addr(0x10000 + i) });
    const targets = [{ marketId: MKT_A, borrower: addr(1) }, ...Array.from({ length: 2_003 }, (_, i) => mk(i)), { marketId: MKT_A, borrower: addr(0xffffff) }];
    const mem = new Map(targets.slice(1, -1).map((t) => [`${MKT_A}:${t.borrower}`, "COLD"]));
    mem.set(`${MKT_A}:${addr(0xffffff)}`, "HOT");
    const sel = W.selectMorphoTargets({ targets, staticKeys: new Set([`${MKT_A}:${addr(1)}`]), tierMemory: mem, cycle: 8, cadence: { HOT: 1, WARM: 2, COLD: 8 } });
    assert.equal(sel.targets.length, 2_000);
    assert.equal(sel.targets[0].borrower, addr(1), "static first");
    assert.equal(sel.targets[1].borrower, addr(0xffffff), "HOT next");
    assert.equal(sel.dropped, 5);
    const order = W.selectMorphoTargets({
      targets: [mk(1), mk(2), mk(3), mk(4)], staticKeys: new Set(), cycle: 8, cadence: { HOT: 1, WARM: 2, COLD: 8 },
      tierMemory: new Map([[`${MKT_A}:${mk(1).borrower}`, "COLD"], [`${MKT_A}:${mk(3).borrower}`, "WARM"], [`${MKT_A}:${mk(4).borrower}`, "HOT"]]),
    });
    assert.deepEqual(order.targets.map((t) => t.borrower), [mk(4), mk(3), mk(2), mk(1)].map((t) => t.borrower), "HOT, WARM, unseen, COLD");
  });
});

describe("W67-MAX review P2-2: global selection edge cases", () => {
  it("QUOTE_NOT_MONOTONE seen by any source fails the whole plan closed", () => {
    const quote = (x) => {
      const v = (x * PRICE) / SCALE;
      return x > 20n * WAD ? v / 2n : v; // collapses past 20 WETH
    };
    const r = Z.planFlashloanLiquidationGlobal(sizerInput({ amm: { model: "quote", quote }, flashSources: [{ name: "MORPHO", maxAssets: 5_000n * E6 }, "AAVE_V3"] }));
    const shallow = r.sourcesEvaluated.find((s) => s.flashSource === "morpho_blue");
    assert.ok(shallow.netProfitWei > 0n, "the shallow source alone looked profitable");
    assert.equal(r.sourcesEvaluated.find((s) => s.flashSource === "aave_v3").reason, "QUOTE_NOT_MONOTONE");
    assert.equal(r.executable, false);
    assert.equal(r.reason, "QUOTE_NOT_MONOTONE");
    assert.ok(r.sourcesEvaluated.every((s) => s.executable === false));
  });

  it("a source with no feasible repay (null net) ranks after any real net, without a sentinel", () => {
    const r = Z.planFlashloanLiquidationGlobal(sizerInput({
      minRepayAssets: 2n, seize: { model: "oracle_lif", incentiveFactorWad: WAD, collateralPrice: PRICE },
      flashSources: [{ name: "MORPHO", maxAssets: 1n }, "BALANCER"],
    }));
    assert.equal(r.sourcesEvaluated[0].netProfitWei, null);
    assert.equal(r.sourcesEvaluated[0].reason, "NO_FEASIBLE_REPAY");
    assert.equal(r.flashSource, "balancer_v2");
    assert.equal(typeof r.netProfitWei, "bigint");
    assert.equal(r.executable, false);
  });

  it("BELOW_MIN_NET_AFTER_BID marks the source and the plan non-executable alike", () => {
    const r = Z.planFlashloanLiquidationGlobal(sizerInput({ bidShareBps: 10_000n, maxPriorityCapWei: 10n ** 30n }));
    assert.equal(r.executable, false);
    assert.equal(r.reason, "BELOW_MIN_NET_AFTER_BID");
    assert.equal(r.priorityFeeWei, 0n);
    for (const s of r.sourcesEvaluated) {
      assert.equal(s.executable, false);
      assert.equal(s.reason, "BELOW_MIN_NET_AFTER_BID");
    }
  });
});

describe("W67-MAX review P2-3: numeric and id hygiene", () => {
  it("decimal fields refuse JS numbers (precision already lost above 2^53)", () => {
    const row = (exitCpmm) => ({ targets: [{ marketId: MKT_A, borrower: B.hot, preLiquidation: PL[MKT_A], loanPriceUsd: "1", exitCpmm }] });
    assert.throws(() => W.parseTargets(row({ reserveIn: 9007199254740993, reserveOut: "1", feeBps: "30" })), /INVALID_INPUT/);
    assert.throws(() => W.parseTargets(row({ reserveIn: "1", reserveOut: "1", feeBps: 30 })), /INVALID_INPUT/);
    assert.equal(W.parseTargets(row({ reserveIn: "9007199254740993", reserveOut: "1", feeBps: "30" }))[0].exitCpmm.reserveIn, 9_007_199_254_740_993n);
  });

  it("advanceMorphoBorrowerIndex lower-cases market ids", async () => {
    const file = path.join(tmpDir(), "morpho_index.json");
    const { byMarket, report } = await W.advanceMorphoBorrowerIndex({
      cfg: cfgFor({}, file), rpc: mockChain({ events: events() }), headNumber: HEAD, marketIds: [MKT_A.toUpperCase().replace("0X", "0x")],
    });
    assert.deepEqual(Object.keys(report.markets), [MKT_A]);
    assert.equal(byMarket.get(MKT_A).length, 5);
  });
});
