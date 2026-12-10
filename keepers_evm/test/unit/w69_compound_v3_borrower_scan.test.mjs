// W69 (lane-b): Compound v3 (Comet) borrower discovery + 2-provider health scan on Ethereum / Base / Arbitrum.
// Offline mocks only (no network). Every Withdraw / Supply / AbsorbDebt log range and every health / collateral row rests
// on >= 2 distinct providers that agree at one pinned block; anything else yields no candidate. Candidates are a disarmed
// target list (status only).
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as A from "../../aave_v3_borrower_scan.mjs";
import * as C from "../../compound_v3_borrower_scan.mjs";
import { keeperCascadeSettings, loadRunnerConfig, main, runKeeperCycle } from "../../keeper_runner.mjs";
import {
  BORROW_TOPIC0, INDEX_FILE_MAX_BYTES, INDEX_SCHEMA, MAX_BORROWERS_PER_MARKET_LIMIT, borrowersForMarket, loadBorrowerIndex, markReorgEvidence, parseBorrowLog,
  quorumBorrowLogs, runBorrowerIndexer, saveBorrowerIndex,
} from "../../../evm_hidden_edges_bot/morpho_borrower_indexer.mjs";
import {
  FN_AGGREGATE3, MULTICALL3_ADDRESS, RpcAnswerError, RpcNoAnswerError, abiDecode, abiEncode, defineFn, makeFailoverRpc, openScanQuorum, toQuantity,
} from "../../../evm_hidden_edges_bot/rpc_and_safety.mjs";

const E6 = 10n ** 6n;
const E18 = 10n ** 18n;
const addr = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const word = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
const HOSTS = ["https://rpc.alpha.invalid/k", "https://rpc.beta.invalid/k", "https://rpc.gamma.invalid/k"];
const NOW_MS = 1_800_000_000_000;
const NOW_S = BigInt(NOW_MS / 1000);
// every Comet of the chain starts its index at HEAD - 999 (KEEPER_COMPOUND_V3_START_BLOCK_<id>), one chunk each
const HEADS = { 1: 21_900_000n, 8453: 26_100_000n, 42161: 224_000_000n };
const D1 = C.COMPOUND_V3_DEPLOYMENTS[1].markets;
const [USDC_C, WETH_C] = [D1.usdc.comet, D1.weth.comet];
const [WETH, WBTC] = [addr(0xe7e7), addr(0xb7b7)];
const SAFE = addr(0x1001); // borrows, healthy
const LIQ = addr(0x1002); // liquidatable, 10,000 USDC debt, 5 WETH collateral
const LIQ2 = addr(0x1003); // liquidatable, 2,000 USDC debt, seen only through a Supply (a partial repayment)
const REPAID = addr(0x1004); // borrowed, repaid: pruned
const ABSORBED = addr(0x1005); // absorbed by the protocol: no debt any more, pruned
const LENDER = addr(0x1006); // only supplied base: pruned
const LIQW = addr(0x2001); // liquidatable on the WETH Comet (3 WETH debt)
const PHANTOM = addr(0xdead);
const OTHER = addr(0x7777);
const SEND_METHODS = /send|sign|Bundle|PrivateTransaction/i;
const MC3_VIEWS = new Map(["getChainId()", "getBlockNumber()", "getCurrentBlockTimestamp()", "getBasefee()"].map((sig) => [defineFn(sig, [], ["uint256"]).selector.toLowerCase(), sig]));
const SEL = new Map(Object.entries(C.FN).map(([k, fn]) => [fn.selector.toLowerCase(), [k, fn]]));
/** Pinned Chainlink-style prices (8 decimals) per feed: WETH $2,000, WBTC $30,000; the base feed is per Comet. */
const PRICES = new Map([[addr(0xfeed1), 2_000n * 10n ** 8n], [addr(0xfeed2), 30_000n * 10n ** 8n]]);
const BASE_FEED = addr(0xbfee);
const ASSETS = () => [
  { asset: WETH, feed: addr(0xfeed1), scale: E18, lf: 930_000_000_000_000_000n },
  { asset: WBTC, feed: addr(0xfeed2), scale: 10n ** 8n, lf: 900_000_000_000_000_000n },
];

const tmp = [];
const tmpDir = () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "w69-comet-"));
  tmp.push(d);
  return d;
};
after(() => tmp.forEach((d) => fs.rmSync(d, { recursive: true, force: true })));

/** Chain truth: every Comet of the chain (verified base token, two assets); USDC / WETH Comets carry the fixtures. */
function truth(chainId) {
  const S0 = HEADS[chainId] - 999n;
  const comets = new Map(Object.values(C.COMPOUND_V3_DEPLOYMENTS[chainId].markets).map((mk) => [mk.comet, { baseToken: mk.baseToken, assets: ASSETS(), accounts: new Map(), events: [], baseScale: E6, basePrice: 10n ** 8n, borrowIndex: 10n ** 15n }]));
  const usdc = comets.get(C.COMPOUND_V3_DEPLOYMENTS[chainId].markets.usdc.comet);
  // (liq: the fixture's intent; the mock Comet computes isLiquidatable itself from the exact accounting, cometModel)
  const acct = (liq, debt, coll = {}) => ({ liq, debt, coll });
  usdc.accounts = new Map([
    [SAFE, acct(false, 1_000n * E6, { [WETH]: 10n * E18 })],
    [LIQ, acct(true, 10_000n * E6, { [WETH]: 5n * E18 })],
    [LIQ2, acct(true, 2_000n * E6, { [WBTC]: 3_000_000n })],
  ]);
  usdc.events = [
    { kind: "Withdraw", who: SAFE, block: S0 + 10n },
    { kind: "Withdraw", who: LIQ, block: S0 + 500n },
    { kind: "Supply", who: LIQ2, block: S0 + 600n },
    { kind: "Withdraw", who: REPAID, block: S0 + 20n },
    { kind: "AbsorbDebt", who: ABSORBED, block: HEADS[chainId] - 3n },
    { kind: "Supply", who: LENDER, block: S0 + 30n },
  ];
  const weth = comets.get(C.COMPOUND_V3_DEPLOYMENTS[chainId].markets.weth.comet);
  Object.assign(weth, { baseScale: E18, basePrice: 2_000n * 10n ** 8n });
  weth.accounts = new Map([[LIQW, acct(true, 3n * E18, { [WBTC]: 20_000_000n })]]);
  weth.events = [{ kind: "Withdraw", who: LIQW, block: S0 + 40n }];
  return comets;
}
const topicsOf = (e) => {
  const t0 = C.COMET_TOPICS[e.kind];
  if (e.kind === "Withdraw") return [t0, word(e.who), word(OTHER)]; // Withdraw(src, to): the borrower is src
  return [t0, word(OTHER), word(e.who)]; // Supply(from, dst) / AbsorbDebt(absorber, borrower)
};

/**
 * One provider's node: answers the Comet views from `comets` (rewritable through `lie(kind, comet, args, value)`),
 * its canonical logs (`lieLogs`), `staleS` ages its head, `forkFrom` puts it on another branch from that block on,
 * `holdLogs` makes eth_getLogs wait. Records every method and every Comet view it was asked.
 */
function node({ chainId = 1, head = HEADS[chainId], comets = truth(chainId) } = {}) {
  const n = {
    head, comets, lie: null, lieLogs: null, staleS: 0n, forkFrom: null, holdLogs: null, methods: [], views: [], filters: [], stateCalls: 0, refuseConfirm: false,
    priceOf: (st, feed) => (feed === BASE_FEED ? st.basePrice : PRICES.get(feed) ?? null),
    hashAt: (b) => `0x${b.toString(16).padStart(62, "0")}${n.forkFrom !== null && b >= n.forkFrom ? "fb" : "00"}`,
    tsOf: (b) => NOW_S - n.staleS - (n.head - b) * 2n,
    view(target, cd) {
      const st = n.comets.get(String(target).toLowerCase());
      assert.ok(st, `call to an unknown contract ${target}`);
      const [kind, fn] = SEL.get(cd.slice(0, 10).toLowerCase()) ?? [];
      assert.ok(fn, `unexpected selector ${cd.slice(0, 10)}`);
      n.views.push(kind);
      const args = abiDecode(fn.inTypes, `0x${cd.slice(10)}`);
      const a = st.accounts.get(args[0]);
      const model = (acc) => cometModel(st, acc, n.priceOf);
      let v;
      if (kind === "baseToken") v = [st.baseToken];
      else if (kind === "baseTokenPriceFeed") v = [BASE_FEED];
      else if (kind === "numAssets") v = [BigInt(st.assets.length)];
      else if (kind === "getAssetInfo") {
        const x = st.assets[Number(args[0])];
        if (!x) return [false, "0x"]; // BadAsset
        v = [args[0], x.asset, x.feed, x.scale, 700_000_000_000_000_000n, 800_000_000_000_000_000n, x.lf, 10n ** 30n];
      } else if (kind === "isLiquidatable") v = [a ? model(a).liquidatable : false];
      else if (kind === "borrowBalanceOf") v = [a?.debt ?? 0n];
      else if (kind === "userCollateral") v = [a?.coll?.[args[1]] ?? 0n, 0n];
      else if (kind === "baseScale") v = [st.baseScale];
      else if (kind === "totalsBasic") v = [10n ** 15n, st.borrowIndex, 0n, 0n, 0n, 0n, NOW_S, 0n];
      else if (kind === "userBasic") v = a ? [model(a).principal, 0n, 0n, model(a).assetsIn, 0n] : [0n, 0n, 0n, 0n, 0n];
      else if (kind === "getPrice") {
        const p = n.priceOf(st, args[0]);
        if (p === null) return [false, "0x"]; // BadPrice / a dead feed
        v = [p];
      }
      if (n.lie) v = n.lie(kind, String(target).toLowerCase(), args, v);
      return [true, abiEncode(fn.outTypes, v)];
    },
    async call(method, params = []) {
      n.methods.push(method);
      if (method === "eth_chainId") return toQuantity(BigInt(chainId));
      if (method === "eth_blockNumber") return toQuantity(n.head);
      if (method === "eth_getBlockByNumber") {
        const b = params[0] === "latest" ? n.head : BigInt(params[0]); // r2: the cursor-ancestry read names a number
        return b > n.head ? null : { number: toQuantity(b), hash: n.hashAt(b), timestamp: toQuantity(n.tsOf(b)), baseFeePerGas: "0x7" };
      }
      if (method === "eth_call") {
        await new Promise((r) => setTimeout(r, 2));
        let at = null;
        for (let b = n.head; b >= n.head - 5n; b--) if (n.hashAt(b) === params[1]?.blockHash) at = b;
        if (at === null) throw new Error("header not found");
        const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
        if (n.refuseConfirm && calls.length === MC3_VIEWS.size) throw new Error("header not found"); // R1 fixture: only its pin confirmations fail
        if (calls.length > MC3_VIEWS.size) n.stateCalls++; // (a header-only batch is a pin confirmation)
        return abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([target, , cd]) => {
          const mv = String(target).toLowerCase() === MULTICALL3_ADDRESS ? MC3_VIEWS.get(cd.slice(0, 10).toLowerCase()) : null;
          if (mv) return [true, abiEncode(["uint256"], [mv === "getChainId()" ? BigInt(chainId) : mv === "getBlockNumber()" ? at : mv === "getBasefee()" ? 7n : n.tsOf(at)])];
          return n.view(target, cd);
        })]);
      }
      if (method === "eth_getLogs") {
        const f = params[0];
        n.filters.push(f);
        if (n.holdLogs) await n.holdLogs;
        const st = n.comets.get(f.address);
        const [from, to] = [BigInt(f.fromBlock), BigInt(f.toBlock)];
        const logs = (st?.events ?? []).filter((e) => e.block >= from && e.block <= to)
          .map((e) => ({ address: f.address, topics: topicsOf(e), blockNumber: toQuantity(e.block), data: "0x" }));
        return n.lieLogs ? n.lieLogs(logs, f.address) : logs;
      }
      throw new Error(`unexpected ${method}`);
    },
  };
  return n;
}
const rpcOver = (nodes, chainId = 1) => makeFailoverRpc(HOSTS.slice(0, nodes.length), { expectChainId: chainId, retries: 0, clientFactory: (u) => nodes[HOSTS.indexOf(u)] });
const factoryOf = (byChain) => (urls, chainId) => rpcOver(byChain[chainId], chainId);
const envFor = (chains, extra = {}) => ({
  KEEPER_COMPOUND_V3_DISCOVERY: "1", KEEPER_COMPOUND_V3_CHAINS: chains.join(","),
  ...Object.fromEntries(chains.flatMap((c) => [[`KEEPER_COMPOUND_V3_RPC_URLS_${c}`, HOSTS.slice(0, 2).join(",")], ...(HEADS[c] ? [[`KEEPER_COMPOUND_V3_START_BLOCK_${c}`, String(HEADS[c] - 999n)]] : [])])),
  ...extra,
});
function sourceFor(byChain, extra = {}) {
  const dir = tmpDir();
  const chains = Object.keys(byChain).map(Number);
  const cfg = { ...C.compoundV3DiscoveryConfig(envFor(chains, extra), { stateDir: dir, rpcFactory: factoryOf(byChain) }), indexEveryMs: 1_000 };
  return { dir, cfg, src: C.createCompoundV3DiscoverySource(cfg) };
}
const stored = (dir, comet = USDC_C, chainId = 1) => {
  const f = path.join(dir, `compound_v3_borrowers_${chainId}_${comet}.json`);
  return fs.existsSync(f) ? borrowersForMarket(loadBorrowerIndex(f, { chainId, morpho: comet }), C.ALL_ACCOUNTS_MARKET) : [];
};
/** Cycle 1 (empty index: kicks the log index), then wait for it; cycle 2 scans the indexed borrowers. */
async function twoCycles(src) {
  const first = await src({ nowMs: NOW_MS });
  await src.indexing();
  const second = await src({ nowMs: NOW_MS + 1_000 });
  await src.indexing();
  return { first: first.chains[0], second: second.chains[0] };
}
const SORTED = (xs) => [...xs].sort();
/**
 * The mock Comet's own accounting (independent of the module under test): principal from the debt at the stored index
 * (= the accrued one here), assetsIn from the non-zero balances, isLiquidatable by CWEAL:418-453 in exact BigInt.
 */
function cometModel(st, a, priceOf) {
  const principal = -((a.debt * 10n ** 15n) / st.borrowIndex);
  let assetsIn = 0n;
  st.assets.forEach((x, i) => { if ((a.coll?.[x.asset] ?? 0n) > 0n) assetsIn |= 1n << BigInt(i); });
  if (principal >= 0n) return { principal, assetsIn, liquidatable: false };
  let liquidity = (-((-principal * st.borrowIndex) / 10n ** 15n) * st.basePrice) / st.baseScale;
  for (const [i, x] of st.assets.entries()) {
    if (((assetsIn >> BigInt(i)) & 1n) === 0n) continue;
    if (liquidity >= 0n) return { principal, assetsIn, liquidatable: false };
    liquidity += (((a.coll[x.asset] * priceOf(st, x.feed)) / x.scale) * 800_000_000_000_000_000n) / E18;
  }
  return { principal, assetsIn, liquidatable: liquidity < 0n };
}

// =====================================================================================================================
describe("W69 Compound v3: verified constants", () => {
  it("event topics, view selectors and every Comet of the official deployments list", () => {
    // keccak of the CometMainInterface event signatures (comet @ f766f515 CMI:37-46)
    assert.equal(C.COMET_TOPICS.Withdraw, "0x9b1bfa7fa9ee420a16e124f794c35ac9f90472acc99140eb2f6447c714cad8eb");
    assert.equal(C.COMET_TOPICS.Supply, "0xd1cf3d156d5f8f0d50f6c122ed609cec09d35c9b9fb3fff6ea0959134dae424e");
    assert.equal(C.COMET_TOPICS.AbsorbDebt, "0x1547a878dc89ad3c367b6338b4be6a65a5dd74fb77ae044da1e8747ef1f4f62f");
    assert.equal(C.FN.isLiquidatable.selector, "0x042e02cf");
    assert.equal(C.FN.borrowBalanceOf.selector, "0x374c49b4");
    assert.equal(C.FN.userCollateral.selector, "0x2b92a07d");
    const count = Object.fromEntries(Object.entries(C.COMPOUND_V3_DEPLOYMENTS).map(([id, d]) => [id, Object.keys(d.markets).length]));
    assert.deepEqual(count, { 1: 6, 8453: 5, 42161: 4 });
    assert.equal(D1.usdc.comet, "0xc3d688b66703497daa19211eedff47f25384cdc3");
    assert.equal(D1.usdc.startBlock, 15_331_586n);
    assert.equal(C.COMPOUND_V3_DEPLOYMENTS[8453].markets.usdc.comet, "0xb125e6687d4313864e53df431d5425969c15eb2f");
    assert.equal(C.COMPOUND_V3_DEPLOYMENTS[42161].markets.usdc.comet, "0x9c4ec768c28520b50860ea7a15bd7213a9ff58bf");
    for (const d of Object.values(C.COMPOUND_V3_DEPLOYMENTS)) {
      for (const mk of Object.values(d.markets)) {
        assert.match(mk.comet, /^0x[0-9a-f]{40}$/);
        assert.match(mk.baseToken, /^0x[0-9a-f]{40}$/);
        assert.equal(typeof mk.startBlock, "bigint");
      }
    }
    assert.equal(C.LIVE_BROADCAST_CAPABLE, false);
    assert.throws(() => C.compoundV3Deployment(10), /CHAIN_UNSUPPORTED/);
  });

  it("shared indexer, several event shapes: borrower = Withdraw topic1 / Supply topic2 / AbsorbDebt topic2; anything else malformed", () => {
    const at = { morpho: USDC_C, marketId: C.ALL_ACCOUNTS_MARKET, fromBlock: 0n, toBlock: 100n, event: C.COMET_EVENT };
    const log = (topics) => ({ address: USDC_C, topics, blockNumber: "0x5" });
    assert.equal(parseBorrowLog(log([C.COMET_TOPICS.Withdraw, word(LIQ), word(OTHER)]), at).borrower, LIQ);
    assert.equal(parseBorrowLog(log([C.COMET_TOPICS.Supply, word(OTHER), word(LIQ2)]), at).borrower, LIQ2);
    assert.equal(parseBorrowLog(log([C.COMET_TOPICS.AbsorbDebt, word(OTHER), word(ABSORBED)]), at).borrower, ABSORBED);
    assert.throws(() => parseBorrowLog(log([C.COMET_TOPICS.Withdraw, word(LIQ), word(OTHER), word(OTHER)]), at), /needs 3 topics/);
    const transfer = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef";
    assert.throws(() => parseBorrowLog(log([transfer, word(LIQ), word(OTHER)]), at), /topic0 is not Borrow/);
    assert.throws(() => parseBorrowLog(log([C.COMET_TOPICS.Withdraw, `0x${"ff".repeat(32)}`, word(OTHER)]), at), /clean address word/);
    // the default (Morpho / Aave) profile is unchanged: 4 topics, borrower = topic2
    assert.throws(() => parseBorrowLog(log([BORROW_TOPIC0, word(LIQ), word(OTHER)]), { ...at, event: undefined }), /needs 4 topics/);
    assert.throws(() => parseBorrowLog(log([C.COMET_TOPICS.Withdraw, word(LIQ), word(OTHER), word(OTHER)]), { ...at, event: undefined }), /topic0 is not Borrow/);
  });

  it("an event profile with shapes is refused when it filters by market, repeats a topic0 or names an impossible topic", async () => {
    const base = { rpc: { call: async () => "0x1" }, file: path.join(tmpDir(), "x.json"), chainId: 1, morpho: USDC_C, markets: [{ marketId: C.ALL_ACCOUNTS_MARKET, startBlock: 1n }], verifyChainId: false, headBlock: 1n };
    const bad = [
      { ...C.COMET_EVENT, byMarket: true },
      { ...C.COMET_EVENT, shapes: [...C.COMET_EVENT.shapes, C.COMET_EVENT.shapes[0]] },
      { ...C.COMET_EVENT, shapes: [{ topic0: C.COMET_TOPICS.Withdraw, topicCount: 3, borrowerTopic: 3 }] },
      { ...C.COMET_EVENT, shapes: [{ topic0: C.COMET_TOPICS.Withdraw, topicCount: 5, borrowerTopic: 1 }] },
      { ...C.COMET_EVENT, shapes: [] },
    ];
    for (const event of bad) await assert.rejects(runBorrowerIndexer({ ...base, event }), /INVALID_INPUT/);
  });
});

describe("W69 Compound v3: discovery + health scan through the 2-provider quorum", () => {
  it("honest baseline: Withdraw / Supply / AbsorbDebt indexed per Comet, zero-debt accounts pruned, candidates with collateral at the pin", async () => {
    const nodes = [node(), node()];
    const { dir, src } = sourceFor({ 1: nodes });
    const { first, second } = await twoCycles(src);
    assert.equal(first.status, "BACKFILL_IN_PROGRESS", "R7: no log coverage yet is incomplete, never OK");
    assert.equal(first.scanned, 0, "empty index: nothing to scan yet, the index runs in the background");
    assert.deepEqual(stored(dir), SORTED([SAFE, LIQ, LIQ2]), "REPAID, ABSORBED, LENDER pruned (borrowBalanceOf == 0 on both providers)");
    assert.deepEqual(stored(dir, WETH_C), [LIQW]);
    for (const n of nodes) {
      const own = n.filters.filter((f) => f.address === USDC_C);
      assert.ok(own.length > 0);
      for (const f of own) assert.deepEqual(f.topics, [[C.COMET_TOPICS.Withdraw, C.COMET_TOPICS.Supply, C.COMET_TOPICS.AbsorbDebt]], "one eth_getLogs, topic0 OR-list");
    }
    assert.equal(second.status, "OK", second.error);
    assert.equal(second.block, HEADS[1]);
    assert.equal(second.scanned, 4);
    assert.equal(second.liquidatableCount, 3);
    const usdc = second.markets.find((x) => x.market === "usdc");
    assert.deepEqual([usdc.status, usdc.scanned, usdc.healthy, usdc.flagged, usdc.live, usdc.dead, usdc.refused], ["OK", 3, 1, 2, 2, 0, 0]);
    assert.deepEqual(second.coverage.incompleteComets, []);
    assert.ok(second.markets.every((x) => x.status === "OK"));
    assert.equal(second.index.usdc.status, "OK");
    assert.equal(second.index.usdc.complete, true);
    // each Comet's largest debt first, then round-robin (raw base units are never compared across Comets)
    assert.deepEqual(second.candidates.map((c) => [c.market, c.borrower]), [["usdc", LIQ], ["weth", LIQW], ["usdc", LIQ2]]);
    const liq = second.candidates[0];
    assert.equal(liq.borrowBalance, 10_000n * E6);
    assert.equal(liq.collateralReadable, true);
    assert.deepEqual(liq.collateral, [{ asset: WETH, balance: 5n * E18 }], "zero balances (WBTC) are left out");
    assert.equal(liq.baseToken, D1.usdc.baseToken);
    assert.equal(Object.keys(liq).includes("assets"), false, "asset infos are not in the status document");
    assert.equal(liq.assets.length, 2);
    assert.equal(liq.baseFeed, addr(0xbfee));
    assert.equal(Object.keys(liq).includes("baseFeed"), false);
    assert.equal(second.timing.healthRounds, 2, "health round + collateral round");
    for (const n of nodes) assert.equal(n.methods.some((m) => SEND_METHODS.test(m)), false);
  });

  it("nothing liquidatable: ONE health round + ONE verify round per provider (#847 r2: every borrower recomputed, both directions)", async () => {
    const comets = truth(1);
    const usdc = comets.get(USDC_C);
    // (the mock Comet computes isLiquidatable from its accounting: enough collateral makes every account healthy)
    for (const a of usdc.accounts.values()) a.coll = { [WETH]: 1_000n * E18 };
    comets.get(WETH_C).accounts.get(LIQW).coll = { [WBTC]: 10n ** 10n };
    const many = Array.from({ length: 300 }, (_, i) => addr(0x5000 + i));
    for (const [i, a] of many.entries()) {
      usdc.accounts.set(a, { liq: false, debt: 5n * E6, coll: { [WETH]: E18 } });
      usdc.events.push({ kind: "Withdraw", who: a, block: HEADS[1] - 999n + BigInt(i) });
    }
    const nodes = [node({ comets }), node({ comets })];
    const { src } = sourceFor({ 1: nodes });
    await src({ nowMs: NOW_MS });
    await src.indexing();
    let release;
    const hold = new Promise((r) => (release = r)); // the next index run's logs never answer during this cycle
    for (const n of nodes) {
      n.views = [];
      n.methods = [];
      n.stateCalls = 0;
      n.holdLogs = hold;
    }
    const c = (await src({ nowMs: NOW_MS + 2_000 })).chains[0];
    assert.equal(c.status, "OK", c.error);
    assert.equal(c.scanned, 304);
    assert.deepEqual(c.candidates, []);
    assert.equal(c.timing.healthRounds, 2, "health + verify");
    const rows = 6 * (5 + C.MAX_COMET_ASSETS) + 3 * 304; // per Comet: 3 views + 24 asset infos + baseScale + totalsBasic; per account 3
    // verify: the two Comets with borrowers (USDC, WETH) price their base and 2 assets; one asset in each account's assetsIn
    const verifyRows = 2 * 3 + 304;
    for (const n of nodes) {
      assert.equal(n.methods.filter((m) => m === "eth_getBlockByNumber").length, 1, "one head read per provider");
      assert.equal(n.views.filter((v) => v === "userCollateral").length, 304, "only the assets each account is in");
      assert.equal(n.stateCalls, Math.ceil(rows / 146) + Math.ceil(verifyRows / 146), "one eth_call per chunk, no retries");
    }
    release();
    await src.indexing();
  });

  for (const [what, lie] of [
    ["omits LIQ's Withdraw log", (logs) => logs.filter((l) => l.topics[1] !== word(LIQ))],
    ["forges a Withdraw log for PHANTOM", (logs, comet) => (comet === USDC_C ? [...logs, { ...logs[0], topics: [C.COMET_TOPICS.Withdraw, word(PHANTOM), word(OTHER)] }] : logs)],
    ["marks LIQ2's Supply log removed", (logs) => logs.map((l) => (l.topics[2] === word(LIQ2) ? { ...l, removed: true } : l))],
  ]) {
    it(`counterexample: one provider ${what} -> DISCOVERY_BEHIND for that Comet, nothing indexed there, the range is retried`, async () => {
      const liar = node();
      liar.lieLogs = lie;
      const { dir, src } = sourceFor({ 1: [node(), liar] });
      const { second } = await twoCycles(src);
      assert.equal(second.index.usdc.status, "DISCOVERY_BEHIND");
      assert.equal(second.index.usdc.lastIndexedBlock, null, "cursor did not move");
      assert.deepEqual(stored(dir), []);
      assert.deepEqual(second.candidates.filter((c) => c.market === "usdc"), [], "no USDC Comet candidate from an unagreed range");
      liar.lieLogs = null; // the provider turns honest: the same range is read again and committed
      await src({ nowMs: NOW_MS + 2_000 });
      await src.indexing();
      assert.deepEqual(stored(dir), SORTED([SAFE, LIQ, LIQ2]));
    });
  }

  for (const [what, lie, code] of [
    ["claims a healthy borrower is liquidatable", (k, comet, args, v) => (k === "isLiquidatable" && args[0] === SAFE ? [true] : v), "SCAN_STATE_MISMATCH"],
    ["hides the liquidatable borrower", (k, comet, args, v) => (k === "isLiquidatable" && args[0] === LIQ ? [false] : v), "SCAN_STATE_MISMATCH"],
    ["inflates a borrow balance", (k, comet, args, v) => (k === "borrowBalanceOf" && args[0] === LIQ ? [v[0] + 1n] : v), "SCAN_STATE_MISMATCH"],
    ["shrinks a collateral balance (collateral round)", (k, comet, args, v) => (k === "userCollateral" && args[0] === LIQ && v[0] > 0n ? [v[0] - 1n, 0n] : v), "SCAN_STATE_MISMATCH"],
  ]) {
    it(`counterexample: one provider ${what} -> ${code}, no candidate on that chain`, async () => {
      const nodes = [node(), node()];
      const { src } = sourceFor({ 1: nodes });
      await src({ nowMs: NOW_MS });
      await src.indexing();
      nodes[1].lie = lie;
      const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
      assert.equal(c.status, code);
      assert.deepEqual(c.candidates, []);
    });
  }

  it("both providers agree on an impossible row (liquidatable, zero debt) or a revert -> refused (closed code), never a candidate, chain DEGRADED", async () => {
    const nodes = [node(), node()];
    const { src } = sourceFor({ 1: nodes });
    await src({ nowMs: NOW_MS });
    await src.indexing();
    for (const n of nodes) {
      n.lie = (k, comet, args, v) => (k === "borrowBalanceOf" && args[0] === LIQ ? [0n] : v);
      const view = n.view;
      n.view = (target, cd) => (cd.slice(0, 10) === C.FN.isLiquidatable.selector && cd.endsWith(LIQ2.slice(2)) ? [false, "0x"] : view(target, cd));
    }
    const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
    assert.equal(c.status, "DEGRADED", "R7: a refused account is never an OK scan");
    const usdc = c.markets.find((x) => x.market === "usdc");
    assert.equal(usdc.status, "DEGRADED");
    assert.deepEqual(usdc.refusedBy, { LIQUIDATABLE_WITHOUT_DEBT: 1, ROW_UNREADABLE: 1 });
    assert.deepEqual([usdc.healthy, usdc.live, usdc.refused], [1, 0, 2]);
    assert.deepEqual(c.candidates.map((x) => x.borrower), [LIQW]);
  });

  it("a Comet whose baseToken() is not the verified one (on both providers) is refused alone: COMET_WIRING_CHANGED", async () => {
    const nodes = [node(), node()];
    const { src } = sourceFor({ 1: nodes });
    await src({ nowMs: NOW_MS });
    await src.indexing();
    for (const n of nodes) n.lie = (k, comet, args, v) => (k === "baseToken" && comet === USDC_C ? [PHANTOM] : v);
    const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
    assert.equal(c.status, "DEGRADED");
    assert.equal(c.markets.find((x) => x.market === "usdc").status, "COMET_WIRING_CHANGED");
    assert.deepEqual(c.markets.find((x) => x.market === "usdc").refusedBy, { COMET_WIRING_CHANGED: 3 }, "every account of that Comet is refused");
    assert.deepEqual(c.candidates.map((x) => x.borrower), [LIQW], "the WETH Comet still reports");
  });

  it("stale head on every provider -> STALE_HEAD, nothing read; one provider down -> no quorum", async () => {
    const nodes = [node(), node()];
    const { src } = sourceFor({ 1: nodes });
    await src({ nowMs: NOW_MS });
    await src.indexing();
    for (const n of nodes) {
      n.staleS = 31n;
      n.methods = [];
    }
    let c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
    assert.equal(c.status, "STALE_HEAD");
    assert.deepEqual(c.candidates, []);
    assert.deepEqual(nodes.map((n) => n.methods.filter((m) => m === "eth_call").length), [0, 0]);
    nodes[0].staleS = 0n;
    c = (await src({ nowMs: NOW_MS + 1_000 })).chains[0];
    assert.equal(c.status, "STALE_HEAD", "one fresh provider is not a quorum");
    assert.deepEqual(c.candidates, []);
  });

  it("unconfirmed pin: a provider on another branch at the pinned block -> SCAN_BLOCK_NOT_CANONICAL, no candidate", async () => {
    const nodes = [node(), node()];
    const { src } = sourceFor({ 1: nodes });
    await src({ nowMs: NOW_MS });
    await src.indexing();
    nodes[1].forkFrom = HEADS[1];
    const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
    assert.equal(c.status, "SCAN_BLOCK_NOT_CANONICAL");
    assert.deepEqual(c.candidates, []);
  });

  it("three chains in parallel: a lying Base provider stalls only Base", async () => {
    const byChain = { 1: [node({ chainId: 1 }), node({ chainId: 1 })], 8453: [node({ chainId: 8453 }), node({ chainId: 8453 })], 42161: [node({ chainId: 42161 }), node({ chainId: 42161 })] };
    const { src } = sourceFor(byChain);
    await src({ nowMs: NOW_MS });
    await src.indexing();
    byChain[8453][0].lie = (k, comet, args, v) => (k === "isLiquidatable" && args[0] === LIQ ? [false] : v);
    const out = await src({ nowMs: NOW_MS + 500 });
    assert.equal(out.liveBroadcastCapable, false);
    const by = Object.fromEntries(out.chains.map((c) => [c.chainId, c]));
    assert.deepEqual(by[1].candidates.map((c) => c.borrower), [LIQ, LIQW, LIQ2]);
    assert.deepEqual(by[42161].candidates.map((c) => c.borrower), [LIQ, LIQW, LIQ2]);
    assert.equal(by[8453].status, "SCAN_STATE_MISMATCH");
    assert.deepEqual(by[8453].candidates, []);
  });
});

describe("W69 Compound v3: config and the disarmed runner", () => {
  it("flag default 0 builds nothing; only \"0\"/\"1\"; unknown chain and bad numbers throw, a provider shortfall refuses that chain alone; Aave URLs are the fallback", () => {
    assert.equal(C.compoundV3DiscoveryConfig({}, { stateDir: tmpDir() }), null);
    assert.equal(C.compoundV3DiscoveryConfig({ KEEPER_COMPOUND_V3_DISCOVERY: "0" }, { stateDir: tmpDir() }), null);
    for (const bad of ["yes", "true", "2", " 1x"]) assert.throws(() => C.compoundV3DiscoveryConfig({ KEEPER_COMPOUND_V3_DISCOVERY: bad }, { stateDir: tmpDir() }), /KEEPER_COMPOUND_V3_DISCOVERY/);
    const f = factoryOf({ 1: [node(), node()], 10: [node(), node()] });
    const real = (u, id) => makeFailoverRpc(u, { expectChainId: id });
    assert.throws(() => C.compoundV3DiscoveryConfig(envFor([10]), { stateDir: tmpDir(), rpcFactory: f }), /no verified Comet for chain 10/);
    assert.throws(() => C.compoundV3DiscoveryConfig(envFor([1, 1]), { stateDir: tmpDir(), rpcFactory: f }), /distinct chain ids/);
    // r2: a provider shortfall (one URL, one registrable domain, none, or a URL the client refuses) refuses that chain
    // alone (status, no rpc), never a throw that stops the keeper; the production client is the capped one
    const sameProvider = "https://eth-mainnet.g.alchemy.com/v2/k1,https://eth-us.g.alchemy.com/v2/k2";
    const short = [HOSTS[0], sameProvider, "", "ftp://a.invalid,ftp://b.invalid"];
    for (const urls of short) {
      for (const rpcFactory of [real, undefined]) {
        const cfg = C.compoundV3DiscoveryConfig({ ...envFor([1, 8453]), KEEPER_COMPOUND_V3_RPC_URLS_1: urls }, { stateDir: tmpDir(), ...(rpcFactory ? { rpcFactory } : {}) });
        const [c, b] = cfg.chains;
        assert.equal(c.rpc, null, urls);
        assert.equal(c.refused.status, urls.startsWith("ftp") ? "RPC_URL_INVALID" : "RPC_PROVIDERS_INSUFFICIENT", urls);
        // #847 r2 (R8): closed code + numeric context, never a sentence naming the env variables
        if (!urls.startsWith("ftp")) assert.deepEqual(c.refused.context, { required: 2, distinct: urls ? 1 : 0 });
        else assert.deepEqual(c.refused.context, { required: 2, urls: 2 });
        assert.equal("error" in c.refused, false);
        assert.equal(c.markets.length, 6, "the refused chain keeps its Comet list (status per chain)");
        assert.equal(b.refused, null, "Base still configured");
        assert.equal(b.rpc.providers.length, 2);
      }
    }
    assert.equal(C.compoundV3Rpc, A.aaveV3Rpc, "the Aave scan's capped client, shared");
    assert.equal(C.COMPOUND_V3_MAX_RPC_RESPONSE_BYTES, 2 * 1024 * 1024);
    assert.throws(() => C.compoundV3DiscoveryConfig(envFor([1], { KEEPER_COMPOUND_V3_START_BLOCK_1: "-5" }), { stateDir: tmpDir(), rpcFactory: f }), /START_BLOCK_1/);
    assert.throws(() => C.compoundV3DiscoveryConfig(envFor([1], { KEEPER_COMPOUND_V3_INDEX_CHUNKS_PER_RUN: "0" }), { stateDir: tmpDir(), rpcFactory: f }), /INDEX_CHUNKS_PER_RUN/);
    // the start block only moves a Comet LATER than its creation block
    const early = C.compoundV3DiscoveryConfig(envFor([1], { KEEPER_COMPOUND_V3_START_BLOCK_1: "1" }), { stateDir: tmpDir(), rpcFactory: f });
    assert.equal(early.chains[0].markets.find((x) => x.name === "usdc").startBlock, D1.usdc.startBlock);
    const late = C.compoundV3DiscoveryConfig(envFor([1]), { stateDir: tmpDir(), rpcFactory: f });
    assert.equal(late.chains[0].markets.find((x) => x.name === "usdc").startBlock, HEADS[1] - 999n);
    // no Compound URL list: the Aave scan's list (>= 2 providers) is used
    const env = { KEEPER_COMPOUND_V3_DISCOVERY: "1", KEEPER_COMPOUND_V3_CHAINS: "1", KEEPER_AAVE_V3_RPC_URLS_1: HOSTS.slice(0, 2).join(",") };
    assert.equal(C.compoundV3DiscoveryConfig(env, { stateDir: tmpDir(), rpcFactory: real }).chains[0].rpc.providers.length, 2);
  });

  it("main --once with KEEPER_LIVE_ARMED=0: the liquidatable accounts reach keeper_status.json as a disarmed target list; nothing signs or sends", async () => {
    const nodes = [node(), node()];
    const dir = tmpDir();
    const env = { KEEPER_LIVE_ARMED: "0", KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_CASCADE_LIVE_PLANS: "1", ...envFor([1]) };
    const deps = { stdout: { write: () => true }, stderr: { write: () => true }, now: () => NOW_MS, compoundV3RpcFactory: factoryOf({ 1: nodes }) };
    assert.equal(await main(["--once", "--state-dir", dir], env, deps), 0); // cycle 1 + its index run
    let out = "";
    assert.equal(await main(["--once", "--state-dir", dir], env, { ...deps, stdout: { write: (s) => ((out += s), true) } }), 0);
    const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    for (const doc of [status, JSON.parse(out)]) {
      assert.equal(doc.mode, "DRY_RUN_SIMULATION_ONLY");
      assert.equal(doc.liveBroadcastCapable, false);
      assert.equal("liveExecution" in doc, false);
      assert.equal(doc.broadcastedCount, 0);
      const c = doc.compoundV3Discovery.chains[0];
      assert.equal(c.status, "OK", c.error);
      assert.deepEqual(c.candidates.map((x) => x.borrower), [LIQ, LIQW, LIQ2]);
      assert.equal(c.candidates[0].borrowBalance, String(10_000n * E6));
      assert.equal(doc.cascadeOverdrive, undefined, "no cascade plan is built from a discovery candidate");
    }
    const methods = new Set(nodes.flatMap((n) => n.methods));
    for (const m of methods) assert.ok(["eth_chainId", "eth_blockNumber", "eth_getBlockByNumber", "eth_call", "eth_getLogs"].includes(m), m);
  });

  it("r2 finding 1: Base with ONE provider is refused alone; Ethereum keeps scanning and the keeper cycle still runs", async () => {
    const eth = [node(), node()];
    const baseNode = node({ chainId: 8453 });
    const dir = tmpDir();
    const env = {
      KEEPER_LIVE_ARMED: "0", KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0",
      ...envFor([1, 8453]), KEEPER_COMPOUND_V3_RPC_URLS_8453: HOSTS[0],
    };
    let clock = NOW_MS;
    const deps = { stdout: { write: () => true }, stderr: { write: () => true }, now: () => clock, compoundV3RpcFactory: factoryOf({ 1: eth, 8453: [baseNode] }) };
    assert.equal(await main(["--once", "--state-dir", dir], env, deps), 0, "one chain's providers never exit the keeper");
    const first = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    clock = NOW_MS + 1_000;
    let out = "";
    assert.equal(await main(["--once", "--state-dir", dir], env, { ...deps, stdout: { write: (s) => ((out += s), true) } }), 0);
    const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    assert.notEqual(status.updatedUtc, first.updatedUtc, "keeper_status.json is rewritten every cycle");
    for (const doc of [status, JSON.parse(out)]) {
      assert.equal(doc.mode, "DRY_RUN_SIMULATION_ONLY");
      assert.equal(doc.liveBroadcastCapable, false);
      const by = Object.fromEntries(doc.compoundV3Discovery.chains.map((c) => [c.chainId, c]));
      assert.equal(by[1].status, "OK", by[1].error);
      assert.deepEqual(by[1].candidates.map((x) => x.borrower), [LIQ, LIQW, LIQ2]);
      assert.equal(by[8453].status, "RPC_PROVIDERS_INSUFFICIENT");
      assert.deepEqual(by[8453].context, { required: 2, distinct: 1 }, "#847 r2 (R8): numeric context, no prose");
      assert.deepEqual(by[8453].candidates, []);
    }
    assert.deepEqual(baseNode.methods, [], "the refused chain does no I/O at all");
    assert.ok(eth.every((n) => n.methods.includes("eth_call")), "Ethereum scanned on both providers");
    assert.equal(fs.readdirSync(dir).some((f) => f.startsWith("compound_v3_borrowers_8453_")), false, "no Base index file");
  });

  it("static config typos still exit 2 before any cycle (flag / chain list / start block / chunk count are not provider outages)", async () => {
    for (const extra of [{ KEEPER_COMPOUND_V3_START_BLOCK_1: "-5" }, { KEEPER_COMPOUND_V3_CHAINS: "1,10" }, { KEEPER_COMPOUND_V3_INDEX_CHUNKS_PER_RUN: "0" }]) {
      const dir = tmpDir();
      let err = "";
      const env = { KEEPER_LIVE_ARMED: "0", KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", ...envFor([1]), ...extra };
      const code = await main(["--once", "--state-dir", dir], env, { stdout: { write: () => true }, stderr: { write: (s) => ((err += s), true) }, compoundV3RpcFactory: factoryOf({ 1: [node(), node()] }) });
      assert.equal(code, 2, JSON.stringify(extra));
      assert.match(err, /KEEPER_COMPOUND_V3_(START_BLOCK_1|CHAINS|INDEX_CHUNKS_PER_RUN)/);
      assert.equal(fs.existsSync(path.join(dir, "keeper_status.json")), false);
    }
  });
});

describe("W69 Compound v3 r2: reorg below the durable index cursor (the Aave scan's check, per Comet)", () => {
  const HEAD = HEADS[1];
  const seeded = async () => {
    const eth = [node(), node()];
    const base = [node({ chainId: 8453 }), node({ chainId: 8453 })];
    const { dir, src } = sourceFor({ 1: eth, 8453: base });
    await src({ nowMs: NOW_MS });
    await src.indexing();
    const ok = await src({ nowMs: NOW_MS + 100 });
    assert.equal(ok.chains[0].status, "OK", ok.chains[0].error);
    for (const x of Object.values(ok.chains[0].index)) assert.equal(x.lastIndexedBlock, HEAD, "every Ethereum Comet's cursor is at HEAD");
    return { eth, base, dir, src };
  };
  const by = (out) => Object.fromEntries(out.chains.map((c) => [c.chainId, c]));

  it("reviewer's fixture: both providers agree on HEAD - 1 (fork from HEAD - 3) -> INDEX_AHEAD_OF_HEAD, no candidate; rewind through the lookback, then OK", async () => {
    const { eth, src } = await seeded();
    for (const n of eth) {
      n.head = HEAD - 1n;
      n.forkFrom = HEAD - 3n;
    }
    const r1 = by(await src({ nowMs: NOW_MS + 200 })); // within the index interval of the last start
    assert.equal(r1[1].status, "INDEX_AHEAD_OF_HEAD");
    assert.deepEqual(r1[1].candidates, []);
    assert.equal(r1[1].block, HEAD - 1n);
    assert.deepEqual(SORTED(r1[8453].candidates.map((c) => c.borrower)), SORTED([LIQ, LIQW, LIQ2]), "Base unaffected");
    await src.indexing(); // started at once by the refusal, not on the interval
    const r2 = by(await src({ nowMs: NOW_MS + 1_500 }));
    for (const x of Object.values(r2[1].index)) {
      assert.equal(x.rewoundFrom, HEAD, "every Comet's cursor was rewound");
      assert.equal(x.lastIndexedBlock, HEAD - 1n);
      assert.equal(x.status, "OK");
    }
    assert.equal(r2[1].status, "OK", r2[1].error);
    assert.equal(r2[1].block, HEAD - 1n);
    assert.deepEqual(r2[1].candidates.map((c) => c.borrower), [LIQ, LIQW, LIQ2], "candidates only once the index matches the agreed chain");
  });

  it("a drop deeper than the reorg lookback is never rewound: INDEX_AHEAD_OF_HEAD every cycle, never OK + candidate", async () => {
    const { eth, src } = await seeded();
    for (const n of eth) n.head = HEAD - 20n; // Ethereum lookback is 12 blocks
    for (const t of [200, 1_500, 2_500]) { // each refusal starts the index run at once (no interval wait)
      const r = by(await src({ nowMs: NOW_MS + t }));
      await src.indexing();
      assert.equal(r[1].status, "INDEX_AHEAD_OF_HEAD");
      assert.deepEqual(r[1].candidates, []);
    }
    const last = by(await src({ nowMs: NOW_MS + 3_000 }));
    assert.equal(last[1].status, "INDEX_AHEAD_OF_HEAD");
    assert.equal(last[1].index.usdc.status, "HEAD_BEHIND_INDEX");
    assert.equal(last[1].index.usdc.lastIndexedBlock, HEAD);
  });

  it("a pin past the cursor whose ancestry does not contain the cursor block -> REORG_BELOW_CURSOR, no candidate; re-read, then OK", async () => {
    const { eth, src } = await seeded();
    for (const n of eth) {
      n.head = HEAD + 2n;
      n.forkFrom = HEAD - 3n; // block HEAD (every Comet's cursor) now has another hash on both providers
    }
    const r1 = by(await src({ nowMs: NOW_MS + 200 }));
    assert.equal(r1[1].status, "REORG_BELOW_CURSOR");
    assert.deepEqual(r1[1].candidates, []);
    assert.deepEqual(SORTED(r1[8453].candidates.map((c) => c.borrower)), SORTED([LIQ, LIQW, LIQ2]));
    await src.indexing();
    const r2 = by(await src({ nowMs: NOW_MS + 1_500 }));
    assert.equal(r2[1].status, "OK", r2[1].error);
    assert.equal(r2[1].index.usdc.lastIndexedBlock, HEAD + 2n);
    assert.deepEqual(r2[1].candidates.map((c) => c.borrower), [LIQ, LIQW, LIQ2]);
  });

  it("same number, another hash at the cursor -> REORG_BELOW_CURSOR; an honest chain moving past the cursor stays OK (one ancestry read per provider)", async () => {
    const { eth, src } = await seeded();
    for (const n of eth) n.forkFrom = HEAD;
    const r1 = by(await src({ nowMs: NOW_MS + 200 }));
    assert.equal(r1[1].status, "REORG_BELOW_CURSOR");
    assert.deepEqual(r1[1].candidates, []);
    await src.indexing();
    for (const n of eth) {
      n.head = HEAD + 3n;
      n.methods = [];
    }
    const r2 = by(await src({ nowMs: NOW_MS + 1_000 }));
    // R7: the index covers through HEAD, the pin is HEAD + 3 (> two index intervals on chain 1): incomplete, not OK
    assert.equal(r2[1].status, "BACKFILL_IN_PROGRESS", r2[1].error);
    assert.deepEqual(r2[1].candidates.map((c) => c.borrower), [LIQ, LIQW, LIQ2]);
    for (const n of eth) assert.equal(n.methods.filter((m) => m === "eth_getBlockByNumber").length, 2, "head + the one shared cursor block of all 6 Comets, same round as the health batch");
  });
});

describe("W69 Compound v3 r3: reorg evidence persists per Comet until an agreed re-read reconciles its index (same fix as #830 r3)", () => {
  const HEAD = HEADS[1];
  const NEWLIQ = addr(0x1007); // only on the fork: liquidatable on the USDC Comet, larger debt than LIQ
  const by = (out) => Object.fromEntries(out.chains.map((c) => [c.chainId, c]));
  const fileOf = (dir, comet = USDC_C) => path.join(dir, `compound_v3_borrowers_1_${comet}.json`);
  const marketOf = (dir, comet = USDC_C) => loadBorrowerIndex(fileOf(dir, comet), { chainId: 1, morpho: comet }).markets.get(C.ALL_ACCOUNTS_MARKET);
  const seeded = async () => {
    const eth = [node(), node()];
    const base = [node({ chainId: 8453 }), node({ chainId: 8453 })];
    const { dir, cfg, src } = sourceFor({ 1: eth, 8453: base });
    await src({ nowMs: NOW_MS });
    await src.indexing();
    const ok = by(await src({ nowMs: NOW_MS + 100 }));
    assert.equal(ok[1].status, "OK", ok[1].error);
    assert.deepEqual(ok[1].candidates.map((c) => c.borrower), [LIQ, LIQW, LIQ2]);
    for (const x of Object.values(ok[1].index)) assert.equal(x.lastIndexedBlock, HEAD);
    return { eth, base, dir, cfg, src };
  };
  /** Same height, another branch from HEAD - 3: ABSORBED's AbsorbDebt at HEAD - 3 is NEWLIQ's Withdraw on the fork. */
  const sameHeightFork = (eth) => {
    for (const n of eth) {
      n.forkFrom = HEAD - 3n;
      const usdc = n.comets.get(USDC_C);
      usdc.events = usdc.events.map((e) => (e.who === ABSORBED ? { kind: "Withdraw", who: NEWLIQ, block: e.block } : e));
      usdc.accounts.set(NEWLIQ, { liq: true, debt: 20_000n * E6, coll: { [WETH]: 8n * E18 } });
    }
  };
  const omitCanonical = (logs) => logs.filter((l) => l.topics[1] !== word(NEWLIQ)); // one provider drops a canonical log
  const RECONCILED = [NEWLIQ, LIQW, LIQ, LIQ2];

  it("Codex r2 #1 on Comet: a failed same-height re-read (DISCOVERY_BEHIND) keeps the chain reconciling: no candidate until an agreed re-read lands", async () => {
    const { eth, dir, src } = await seeded();
    sameHeightFork(eth);
    eth[0].lieLogs = omitCanonical;
    const r1 = by(await src({ nowMs: NOW_MS + 200 }));
    assert.equal(r1[1].status, "REORG_BELOW_CURSOR", r1[1].error);
    assert.deepEqual(r1[1].candidates, []);
    await src.indexing();
    for (const t of [400, 1_400, 2_400]) { // every cycle, on and off the index interval, the failed re-read stays a refusal
      const r = by(await src({ nowMs: NOW_MS + t }));
      assert.equal(r[1].index.usdc.status, "DISCOVERY_BEHIND");
      assert.notEqual(r[1].status, "OK", "the unchanged index never publishes after a failed re-read");
      assert.deepEqual(r[1].candidates, []);
      assert.deepEqual(SORTED(r[8453].candidates.map((c) => c.borrower)), SORTED([LIQ, LIQW, LIQ2]), "Base unaffected");
      await src.indexing();
      assert.equal(marketOf(dir).reconciling, true, "the USDC Comet's reconciling state is on disk");
    }
    eth[0].lieLogs = null;
    const r3 = by(await src({ nowMs: NOW_MS + 2_600 }));
    assert.deepEqual(r3[1].candidates, [], "still pending until the agreed re-read has landed");
    await src.indexing();
    const r4 = by(await src({ nowMs: NOW_MS + 2_800 }));
    assert.equal(r4[1].status, "OK", r4[1].error);
    assert.deepEqual(r4[1].candidates.map((c) => c.borrower), RECONCILED, "the reconciled index");
    for (const mk of Object.values(D1)) assert.equal(marketOf(dir, mk.comet).reconciling, false);
  });

  it("Codex r2 #1 on Comet (byte cap): a same-height re-read ending RANGE_LIMIT_AT_FLOOR keeps the chain reconciling", async () => {
    const { eth, src } = await seeded();
    sameHeightFork(eth);
    for (const n of eth) n.lieLogs = (logs, address) => {
      if (address !== USDC_C) return logs;
      throw Object.assign(new Error("reply over the byte cap"), { code: "RPC_RESPONSE_TOO_LARGE" });
    };
    assert.equal(by(await src({ nowMs: NOW_MS + 200 }))[1].status, "REORG_BELOW_CURSOR");
    await src.indexing();
    const r2 = by(await src({ nowMs: NOW_MS + 400 }));
    assert.equal(r2[1].index.usdc.status, "RANGE_LIMIT_AT_FLOOR");
    assert.notEqual(r2[1].status, "OK");
    assert.deepEqual(r2[1].candidates, []);
  });

  it("Codex r2 #2 on Comet: restart while a same-height fork is pending -> the persisted anchor refuses before the re-read lands; then the new index", async () => {
    const { eth, dir, cfg } = await seeded();
    sameHeightFork(eth);
    let release;
    const hold = new Promise((r) => { release = r; });
    for (const n of eth) n.holdLogs = hold;
    const src2 = C.createCompoundV3DiscoverySource(cfg); // a fresh process over the same files
    const r1 = by(await src2({ nowMs: NOW_MS + 200 }));
    assert.equal(r1[1].status, "REORG_BELOW_CURSOR", r1[1].error);
    assert.deepEqual(r1[1].candidates, [], "the old index never publishes after a restart");
    assert.deepEqual(SORTED(r1[8453].candidates.map((c) => c.borrower)), SORTED([LIQ, LIQW, LIQ2]));
    await new Promise((r) => setTimeout(r, 20));
    const r2 = by(await src2({ nowMs: NOW_MS + 400 })); // the re-read is still held
    assert.equal(r2[1].status, "RECONCILING_INDEX", r2[1].error);
    assert.deepEqual(r2[1].candidates, []);
    assert.equal(marketOf(dir).reconciling, true);
    release();
    await src2.indexing();
    const r3 = by(await src2({ nowMs: NOW_MS + 600 }));
    assert.equal(r3[1].status, "OK", r3[1].error);
    assert.deepEqual(r3[1].candidates.map((c) => c.borrower), RECONCILED);
    assert.ok(stored(dir).includes(NEWLIQ), "the fork's borrower is indexed");
  });

  it("the reconciling state survives a restart even when the providers return to the indexed branch: refused until a re-read agrees", async () => {
    const { eth, cfg, src } = await seeded();
    sameHeightFork(eth);
    eth[0].lieLogs = omitCanonical;
    await src({ nowMs: NOW_MS + 200 });
    await src.indexing(); // the failed re-read: reconciling on disk
    for (const n of eth) {
      n.forkFrom = null;
      n.comets = truth(1);
      n.lieLogs = null;
    }
    const src2 = C.createCompoundV3DiscoverySource(cfg);
    const r1 = by(await src2({ nowMs: NOW_MS + 400 }));
    assert.equal(r1[1].status, "RECONCILING_INDEX", r1[1].error);
    assert.deepEqual(r1[1].candidates, []);
    await src2.indexing();
    const r2 = by(await src2({ nowMs: NOW_MS + 600 }));
    assert.equal(r2[1].status, "OK", r2[1].error);
    assert.deepEqual(r2[1].candidates.map((c) => c.borrower), [LIQ, LIQW, LIQ2]);
  });

  // r4 (Codex r3 on #830, same gap here): reorg evidence seen while an ordinary index pass is in flight must reach every
  // indexed Comet's file before the scan returns, not when that pass ends.
  const heldOrdinaryPass = async (eth, src) => {
    let release;
    const hold = new Promise((r) => { release = r; });
    for (const n of eth) n.holdLogs = hold;
    assert.equal(by(await src({ nowMs: NOW_MS + 1_100 }))[1].status, "OK"); // past the interval: an ordinary pass starts
    assert.equal(by(await src({ nowMs: NOW_MS + 1_150 }))[1].indexRunning, true, "the ordinary pass is held in flight");
    return release;
  };
  const allFlagged = (dir) => Object.values(D1).every((mk) => marketOf(dir, mk.comet).reconciling === true);

  it("Codex r3 fixture 1 on Comet: same-height fork during an in-flight pass -> every Comet flagged on disk before the scan returns; a restart stays RECONCILING_INDEX", async () => {
    const { eth, dir, cfg, src } = await seeded();
    const release = await heldOrdinaryPass(eth, src);
    for (const n of eth) n.forkFrom = HEAD - 3n;
    const r1 = by(await src({ nowMs: NOW_MS + 1_200 }));
    assert.equal(r1[1].status, "REORG_BELOW_CURSOR", r1[1].error);
    assert.deepEqual(r1[1].candidates, []);
    assert.ok(allFlagged(dir), "the evidence is durable on every Comet when the scan returns");
    for (const n of eth) n.forkFrom = null;
    const src2 = C.createCompoundV3DiscoverySource(cfg); // a fresh process over the same files
    const r2 = by(await src2({ nowMs: NOW_MS + 1_300 }));
    assert.equal(r2[1].status, "RECONCILING_INDEX", r2[1].error);
    assert.deepEqual(r2[1].candidates, []);
    assert.deepEqual(SORTED(r2[8453].candidates.map((c) => c.borrower)), SORTED([LIQ, LIQW, LIQ2]), "Base unaffected");
    release();
    await src.indexing();
    await src2.indexing();
    await src2({ nowMs: NOW_MS + 1_400 });
    await src2.indexing();
    const r4 = by(await src2({ nowMs: NOW_MS + 1_500 }));
    assert.equal(r4[1].status, "OK", r4[1].error);
    assert.deepEqual(r4[1].candidates.map((c) => c.borrower), [LIQ, LIQW, LIQ2]);
  });

  it("Codex r3 fixture 2 on Comet: forward pin whose ancestry left the anchors, during an in-flight pass -> flagged on disk; a restart stays RECONCILING_INDEX", async () => {
    const { eth, dir, cfg, src } = await seeded();
    const release = await heldOrdinaryPass(eth, src);
    for (const n of eth) {
      n.head = HEAD + 2n;
      n.forkFrom = HEAD - 3n;
    }
    const r1 = by(await src({ nowMs: NOW_MS + 2_300 }));
    assert.equal(r1[1].status, "REORG_BELOW_CURSOR", r1[1].error);
    assert.deepEqual(r1[1].candidates, []);
    assert.ok(allFlagged(dir), "the evidence is durable on every Comet when the scan returns");
    for (const n of eth) n.forkFrom = null;
    const src2 = C.createCompoundV3DiscoverySource(cfg);
    const r2 = by(await src2({ nowMs: NOW_MS + 2_400 }));
    assert.equal(r2[1].status, "RECONCILING_INDEX", r2[1].error);
    assert.deepEqual(r2[1].candidates, []);
    release();
    await src.indexing();
    await src2.indexing();
    await src2({ nowMs: NOW_MS + 2_500 });
    await src2.indexing();
    const r4 = by(await src2({ nowMs: NOW_MS + 2_600 }));
    assert.equal(r4[1].status, "OK", r4[1].error);
    assert.deepEqual(r4[1].candidates.map((c) => c.borrower), [LIQ, LIQW, LIQ2]);
  });

  it("a reconciling pass pinned before newer evidence clears no Comet, including the Comets it reaches only after that evidence", async () => {
    const { eth, dir, src } = await seeded();
    for (const n of eth) n.forkFrom = HEAD; // same height, another hash: refusal + a reconciling pass on this pin
    let release;
    const hold = new Promise((r) => { release = r; });
    for (const n of eth) n.holdLogs = hold;
    assert.equal(by(await src({ nowMs: NOW_MS + 200 }))[1].status, "REORG_BELOW_CURSOR");
    await new Promise((r) => setTimeout(r, 30)); // the pass holds its first Comet's log read
    for (const mk of Object.values(D1)) markReorgEvidence(fileOf(dir, mk.comet), { chainId: 1, morpho: mk.comet, marketId: C.ALL_ACCOUNTS_MARKET });
    release();
    await src.indexing();
    assert.ok(allFlagged(dir), "no Comet cleared by a pass pinned before the newer evidence");
    const r2 = by(await src({ nowMs: NOW_MS + 400 }));
    assert.equal(r2[1].status, "RECONCILING_INDEX");
    await src.indexing(); // a reconciling pass started after it clears
    const r3 = by(await src({ nowMs: NOW_MS + 600 }));
    assert.equal(r3[1].status, "OK", r3[1].error);
    for (const mk of Object.values(D1)) assert.equal(marketOf(dir, mk.comet).reconciling, false);
    for (const bad of [-1, 1.5, "0", Number.MAX_VALUE]) {
      const before = fs.readFileSync(fileOf(dir), "utf8");
      await assert.rejects(runBorrowerIndexer({ rpc: rpcOver(eth), file: fileOf(dir), chainId: 1, morpho: USDC_C, event: C.COMET_EVENT, markets: [{ marketId: C.ALL_ACCOUNTS_MARKET, startBlock: HEAD - 999n }], evidenceSeq: bad }), { code: "INVALID_INPUT" });
      assert.equal(fs.readFileSync(fileOf(dir), "utf8"), before, "refused before any read or write");
    }
  });

  it("a Comet cursor with no persisted anchor (a file from before r3) is never trusted: refused, re-read, then OK", async () => {
    const { eth, dir, cfg } = await seeded();
    const j = JSON.parse(fs.readFileSync(fileOf(dir, WETH_C), "utf8"));
    const mk = j.markets[C.ALL_ACCOUNTS_MARKET];
    assert.equal(mk.anchorBlock, HEAD.toString());
    assert.equal(mk.anchorHash, eth[0].hashAt(HEAD));
    delete mk.anchorBlock;
    delete mk.anchorHash;
    fs.writeFileSync(fileOf(dir, WETH_C), `${JSON.stringify(j)}\n`);
    const src2 = C.createCompoundV3DiscoverySource(cfg);
    const r1 = by(await src2({ nowMs: NOW_MS + 200 }));
    assert.equal(r1[1].status, "CURSOR_UNANCHORED", r1[1].error);
    assert.deepEqual(r1[1].candidates, []);
    await src2.indexing();
    const r2 = by(await src2({ nowMs: NOW_MS + 400 }));
    assert.equal(r2[1].status, "OK", r2[1].error);
    assert.deepEqual(r2[1].candidates.map((c) => c.borrower), [LIQ, LIQW, LIQ2]);
    assert.equal(marketOf(dir, WETH_C).anchor.hash, eth[0].hashAt(HEAD));
  });
});

describe("W69 Compound v3 r2: RPC reply memory is bounded by the byte cap (the Aave scan's capped client)", () => {
  const PIECE = 64 * 1024;
  const enc = new TextEncoder();
  /** A lazily generated streamed body: `parts` yields strings; nothing past what the reader pulls is ever built. */
  function streamOf(parts, meter) {
    const iter = parts[Symbol.iterator]();
    let pending = "";
    return new ReadableStream({
      pull(ctl) {
        while (pending.length < PIECE) {
          const nx = iter.next();
          if (nx.done) break;
          pending += nx.value;
        }
        if (!pending.length) return ctl.close();
        const bytes = enc.encode(pending.slice(0, PIECE));
        pending = pending.slice(PIECE);
        meter.pulled += bytes.byteLength;
        ctl.enqueue(bytes);
      },
    }, { highWaterMark: 0 });
  }
  const S0 = HEADS[1] - 999n;
  function* logsReply(id, comet, from, to, total) {
    yield `{"jsonrpc":"2.0","id":${id},"result":[`;
    let first = true;
    for (let i = 0; comet === USDC_C && i < total; i++) {
      const block = S0 + BigInt(i % 1000);
      if (block < from || block > to) continue;
      yield `${first ? "" : ","}{"address":"${comet}","topics":["${C.COMET_TOPICS.Withdraw}","${word(addr(0x100000 + i))}","${word(OTHER)}"],"blockNumber":"${toQuantity(block)}","data":"0x"}`;
      first = false;
    }
    yield "]}";
  }
  /** The reviewer's shape: the production transport (default rpcFactory, real makeRpc) over a fixture fetch. */
  async function run(total) {
    const comets = truth(1);
    comets.get(USDC_C).accounts = { get: () => ({ liq: false, debt: 5n * E6, coll: { [WETH]: E18 } }) }; // every indexed account owes (healthy)
    const nodes = Object.fromEntries(HOSTS.slice(0, 2).map((h) => [h, node({ comets })]));
    const replies = [];
    const fetchImpl = async (url, init) => {
      const req = JSON.parse(init.body);
      const meter = { method: req.method, address: req.params?.[0]?.address ?? null, pulled: 0 };
      replies.push(meter);
      const host = HOSTS.find((h) => url.startsWith(h.replace(/\/k$/, "")));
      const parts = req.method === "eth_getLogs"
        ? logsReply(req.id, req.params[0].address, BigInt(req.params[0].fromBlock), BigInt(req.params[0].toBlock), total)
        : [JSON.stringify({ jsonrpc: "2.0", id: req.id, result: await nodes[host].call(req.method, req.params) })];
      return new Response(streamOf(parts, meter), { status: 200, headers: { "content-type": "application/json" } });
    };
    const dir = tmpDir();
    const saved = globalThis.fetch;
    globalThis.fetch = fetchImpl; // the default client reads globalThis.fetch when it is built
    let cfg;
    try {
      cfg = C.compoundV3DiscoveryConfig(envFor([1]), { stateDir: dir }); // production rpcFactory
    } finally {
      globalThis.fetch = saved;
    }
    const src = C.createCompoundV3DiscoverySource(cfg); // production interval: cycle 2 starts no second index run
    const c1 = (await src({ nowMs: NOW_MS })).chains[0];
    await src.indexing();
    const c2 = (await src({ nowMs: NOW_MS + 1_000 })).chains[0];
    await src.indexing();
    const logReplies = replies.filter((r) => r.method === "eth_getLogs" && r.address === USDC_C);
    return { c1, c2, dir, logReplies, maxPulled: Math.max(...replies.map((r) => r.pulled)), logBytes: logReplies.reduce((a, r) => a + r.pulled, 0) };
  }

  it("500 Withdraw logs per provider: under the cap, OK, 500 accounts kept and scanned", async () => {
    const { c2, dir, maxPulled } = await run(500);
    assert.equal(c2.index.usdc.status, "OK", c2.index.usdc.error);
    assert.equal(stored(dir).length, 500);
    assert.equal(c2.status, "OK", c2.error);
    assert.equal(c2.markets.find((x) => x.market === "usdc").scanned, 500);
    assert.ok(maxPulled < C.COMPOUND_V3_MAX_RPC_RESPONSE_BYTES);
  });

  it("25,000 Withdraw logs per provider: every reply refused at the cap (RPC_RESPONSE_TOO_LARGE), range halved to the floor, nothing kept", async () => {
    const cap = C.COMPOUND_V3_MAX_RPC_RESPONSE_BYTES;
    const { c1, c2, dir, logReplies, maxPulled, logBytes } = await run(25_000);
    assert.equal(c1.status, "BACKFILL_IN_PROGRESS", "the health scan is unaffected (no coverage yet)");
    assert.equal(c2.status, "BACKFILL_IN_PROGRESS", "R7: a Comet whose index run failed is never an OK scan (#847 r2: and its coverage is incomplete)");
    assert.deepEqual([c2.coverage.complete, c2.coverage.failedComets], [false, ["usdc"]]);
    assert.equal(c2.index.usdc.status, "RANGE_LIMIT_AT_FLOOR");
    assert.equal("error" in c2.index.usdc, false, "R8: the index run's free text (it can carry provider text) never reaches the status");
    assert.equal(c2.index.usdc.lastIndexedBlock ?? null, null, "cursor did not move");
    assert.deepEqual(stored(dir), []);
    assert.equal(c2.index.weth.status, "OK", "the other Comets of the chain still index");
    assert.equal(logReplies.length, 4, "1000-block range, then the 500-block floor, on both providers");
    assert.ok(maxPulled <= cap + PIECE, `at most cap + one network chunk read per reply (read ${maxPulled})`);
    // the full replies are ~7.3 MB (1000 blocks) and ~3.6 MB (500 blocks) each: ~22 MB if buffered whole
    assert.ok(logBytes <= 4 * (cap + PIECE), `log bytes read ${logBytes}`);
    console.log(`[w69 compound memory] 25,000 logs/provider: max bytes read per reply ${maxPulled}, USDC Comet log bytes read ${logBytes}`);
  });
});

// =====================================================================================================================
// Restack + pre-review hardening (rules from the #833 / #842 / #874 reviews): R1 pin confirmation, R2 shared answer
// classification + strict pinned reads + distinct providers, R7 bucket accounting + coverage, R8 inputs, R9 cross-check.
describe("W69 Compound v3 hardening: R1 / R2 / R7 / R8 / R9 (restack onto #833 / #842)", () => {
  const H = HEADS[1];
  /** Index everything at HEAD on `nodes`, then move every provider's head past the anchor (an ancestry read is due). */
  async function indexedThenPast(nodes, extra = {}) {
    const { src, dir } = sourceFor({ 1: nodes }, extra);
    await src({ nowMs: NOW_MS });
    await src.indexing();
    for (const n of nodes) n.head = H + 1n;
    return { src, dir };
  }
  const answerError = (message, code = -32000, httpStatus = 500) => new RpcAnswerError(message, code, undefined, { rpcError: { code, message }, httpStatus });
  const onMethod = (n, method, fn) => {
    const call = n.call.bind(n);
    n.call = async (m, params) => ((m === method && fn(params)) ? fn(params)() : call(m, params));
  };

  it("R1: an anchor-block answer counts only when that provider's pin confirmation succeeds after it landed -> CURSOR_UNCONFIRMED", async () => {
    const nodes = [node(), node()];
    const { src } = await indexedThenPast(nodes);
    nodes[1].refuseConfirm = true; // answers the anchor read with the right hash, but cannot confirm the pin afterwards
    const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
    assert.equal(c.status, "CURSOR_UNCONFIRMED");
    assert.deepEqual(c.candidates, []);
    nodes[1].refuseConfirm = false;
    const ok = (await src({ nowMs: NOW_MS + 600 })).chains[0];
    assert.notEqual(ok.status, "CURSOR_UNCONFIRMED");
    assert.deepEqual(ok.candidates.map((x) => x.borrower), [LIQ, LIQW, LIQ2]);
    await src.indexing();
  });

  it("R2: a well-formed JSON-RPC error (HTTP 500) answering the anchor read is an ANSWER: it refuses (CURSOR_ANSWER_MISMATCH), never outvoted by two agreeing providers", async () => {
    const nodes = [node(), node(), node()];
    const { src } = await indexedThenPast(nodes);
    onMethod(nodes[2], "eth_getBlockByNumber", (p) => (p[0] !== "latest" ? () => { throw answerError("block range unsupported"); } : null));
    const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
    assert.equal(c.status, "CURSOR_ANSWER_MISMATCH");
    assert.deepEqual(c.candidates, []);
    await src.indexing();
  });

  it("R2: one provider's JSON-RPC error answer on the health batch refuses it (SCAN_STATE_MISMATCH), whatever two others agree", async () => {
    const nodes = [node(), node(), node()];
    const { src } = sourceFor({ 1: nodes });
    await src({ nowMs: NOW_MS });
    await src.indexing();
    onMethod(nodes[2], "eth_call", (p) => {
      const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${p[0].data.slice(10)}`);
      return calls.length > MC3_VIEWS.size ? () => { throw answerError("execution reverted: rate guard", 3, 500); } : null;
    });
    const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
    assert.equal(c.status, "SCAN_STATE_MISMATCH");
    assert.deepEqual(c.candidates, []);
    await src.indexing();
  });

  it("R2: two provider clients of ONE registrable domain are one provider: the chain is refused alone (RPC_PROVIDERS_INSUFFICIENT)", () => {
    const call = async () => { throw new Error("no I/O expected"); };
    const rpcFactory = () => ({ providers: [{ provider: "https://eth-mainnet.g.alchemy.com/v2/***", call }, { provider: "https://eth-us.g.alchemy.com/v2/***", call }] });
    const cfg = C.compoundV3DiscoveryConfig(envFor([1]), { stateDir: tmpDir(), rpcFactory });
    assert.equal(cfg.chains[0].rpc, null);
    assert.equal(cfg.chains[0].refused.status, "RPC_PROVIDERS_INSUFFICIENT");
    assert.equal(C.providerIdentityOf({ provider: "  " }), null, "a blank identity never counts");
  });

  it("R7 property: every scanned account lands in exactly one bucket; flagged = live + dead + refused; refused codes are closed-list", async () => {
    const rnd = (() => {
      let a = 0x5eed;
      return () => {
        a = (a + 0x6d2b79f5) >>> 0;
        let t = Math.imul(a ^ (a >>> 15), a | 1);
        t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
        return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
      };
    })();
    const pick = (xs) => xs[Math.floor(rnd() * xs.length)];
    const big = (max) => BigInt(Math.floor(rnd() * max));
    const markets = Object.entries(D1).slice(0, 3).map(([name, mk]) => ({ name, ...mk }));
    for (let iter = 0; iter < 150; iter++) {
      const borrowers = new Map(markets.map((mk) => [mk.comet, Array.from({ length: 1 + Math.floor(rnd() * 40) }, () => addr(0x9000 + Math.floor(rnd() * 60)))])); // (repeats on purpose: one account, one entry)
      const nAssets = new Map(markets.map((mk) => [mk.comet, Math.floor(rnd() * 4)]));
      const row = (it) => {
        if (rnd() < 0.06) return { ok: false, error: "CALL_REVERTED", value: null };
        const k = Object.entries(C.FN).find(([, fn]) => fn === it.fn)[0];
        const mk = markets.find((x) => x.comet === it.target);
        const n = nAssets.get(it.target);
        switch (k) {
          case "baseToken": return { ok: true, value: [rnd() < 0.05 ? PHANTOM : mk.baseToken] };
          case "baseTokenPriceFeed": return { ok: true, value: [BASE_FEED] };
          case "numAssets": return { ok: true, value: [BigInt(n)] };
          case "getAssetInfo": return Number(it.args[0]) < n ? { ok: true, value: [it.args[0], addr(0xa000 + Number(it.args[0])), addr(0xf000 + Number(it.args[0])), pick([E18, 10n ** 8n]), 7n * 10n ** 17n, 8n * 10n ** 17n, 9n * 10n ** 17n, 10n ** 30n] } : { ok: false, error: "CALL_REVERTED", value: null };
          case "baseScale": return { ok: true, value: [E6] };
          case "totalsBasic": return { ok: true, value: [10n ** 15n, 10n ** 15n + big(10 ** 15), 0n, 0n, 0n, 0n, NOW_S, 0n] };
          case "isLiquidatable": return { ok: true, value: [rnd() < 0.6] };
          case "borrowBalanceOf": return { ok: true, value: [pick([0n, big(10 ** 12), big(10 ** 6)])] };
          case "getPrice": return { ok: true, value: [pick([1n, big(10 ** 12) + 1n])] };
          case "userBasic": return { ok: true, value: [pick([-big(10 ** 12) - 1n, big(10 ** 6), 0n]), 0n, 0n, big(16), 0n] };
          case "userCollateral": return { ok: true, value: [pick([0n, big(10 ** 20)]), 0n] };
          default: throw new Error(`unexpected view ${k}`);
        }
      };
      const quorum = { head: { number: H, hash: `0x${"ab".repeat(32)}` }, callMany: async (items, o) => (assert.equal(o?.mismatchCode, "SCAN_STATE_MISMATCH", "R2: every batch names the state-mismatch refusal (#847 r3: strict is the shared reader's only mode, no option to pass)"), items.map(row)) };
      const h = await C.scanCompoundV3Health({ quorum, markets, borrowers });
      let live = 0;
      for (const st of h.markets) {
        const who = new Set(borrowers.get(st.comet));
        assert.equal(st.ledger.size, who.size, "every scanned account has exactly one ledger entry");
        assert.deepEqual(SORTED([...st.ledger.keys()]), SORTED([...who]));
        assert.equal(st.scanned, who.size);
        assert.equal(st.healthy + st.live + st.dead + st.refused, st.scanned);
        assert.equal(st.flagged, st.live + st.dead + st.refused);
        assert.equal(Object.values(st.refusedBy).reduce((a, b) => a + b, 0), st.refused);
        assert.equal(Object.values(st.deadBy).reduce((a, b) => a + b, 0), st.dead);
        for (const [code] of Object.entries(st.refusedBy)) assert.ok(C.ACCOUNT_REFUSAL_CODES.includes(code), code);
        for (const [code] of Object.entries(st.deadBy)) assert.ok(C.DEAD_CODES.includes(code), code);
        for (const { bucket, code } of st.ledger.values()) assert.equal(bucket === "healthy" || bucket === "live" ? code === null : typeof code === "string", true);
        if (st.refused > 0) assert.notEqual(st.status, "OK", "a refused account is never an OK Comet");
        if (st.status === "OK") assert.equal(st.refused, 0);
        live += st.live;
      }
      assert.equal(h.candidates.length, live, "the candidates are exactly the live accounts");
      assert.equal(h.liquidatableCount, live);
      for (const c of h.candidates) assert.equal(h.markets.find((x) => x.comet === c.comet).ledger.get(c.borrower).bucket, "live");
      assert.ok(h.candidates.length <= C.MAX_CANDIDATES);
    }
  });

  it("R7: a chunk-budget-limited backfill is BACKFILL_IN_PROGRESS (incomplete coverage named per Comet), never OK", async () => {
    const nodes = [node(), node()];
    const { src } = sourceFor({ 1: nodes }, { KEEPER_COMPOUND_V3_START_BLOCK_1: String(H - 25_000n), KEEPER_COMPOUND_V3_INDEX_CHUNKS_PER_RUN: "1" });
    await src({ nowMs: NOW_MS });
    await src.indexing();
    const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
    assert.equal(c.index.usdc.complete, false, "the run was cut by its chunk budget");
    assert.equal(c.status, "BACKFILL_IN_PROGRESS");
    assert.equal(c.coverage.complete, false);
    assert.equal(c.coverage.incompleteComets.length, 6);
    await src.indexing();
  });

  it("R7: over the per-chain cap, the rest are refused OVER_CANDIDATE_CAP (DEGRADED); a liquidatable account with nothing to seize is dead (NO_COLLATERAL), not refused", async () => {
    const comets = truth(1);
    const usdc = comets.get(USDC_C);
    const many = Array.from({ length: 70 }, (_, i) => addr(0x6000 + i));
    for (const [i, a] of many.entries()) {
      usdc.accounts.set(a, { debt: 100n * E6 + BigInt(70 - i), coll: i === 0 ? {} : { [WETH]: E18 / 100n } }); // many[0]: the largest of them, nothing to seize
      usdc.events.push({ kind: "Withdraw", who: a, block: H - 999n + BigInt(i) });
    }
    const nodes = [node({ comets }), node({ comets })];
    const { src } = sourceFor({ 1: nodes });
    await src({ nowMs: NOW_MS });
    await src.indexing();
    const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
    const st = c.markets.find((x) => x.market === "usdc");
    assert.equal(c.status, "DEGRADED");
    assert.equal(st.scanned, 73);
    assert.equal(st.live + st.dead + st.refused, st.flagged);
    // #847 r2: every borrowing account is cross-checked (both directions); the cap bounds the published candidates
    assert.equal(c.candidates.length, C.MAX_CANDIDATES, "exactly the cap is published");
    assert.equal(st.refusedBy.OVER_CANDIDATE_CAP, 71 - (C.MAX_CANDIDATES - 1), "71 live on this Comet (72 liquidatable, one dead), the WETH Comet's one shares the cap");
    assert.deepEqual(st.ledger.get(many[0]), { bucket: "dead", code: "NO_COLLATERAL" });
    assert.deepEqual([st.dead, st.deadBy], [1, { NO_COLLATERAL: 1 }]);
    assert.equal(c.candidates.some((x) => x.borrower === many[0]), false);
    assert.deepEqual(st.ledger.get(many[69]), { bucket: "refused", code: "OVER_CANDIDATE_CAP" }, "the smallest debt is past the cap");
    await src.indexing();
  });

  it("R7: a held or exploding Compound scan never delays the existing live.execute call; its failure is a closed code in keeper_status.json", async () => {
    const recordingLive = (calls) => ({ execute: async (a) => (calls.push(a), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) });
    const cfgOf = () => {
      const config = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: tmpDir(), KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0" });
      config.cascade = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "1" });
      return config;
    };
    let release;
    const held = new Promise((r) => (release = r));
    const calls = [];
    const done = runKeeperCycle({ config: cfgOf(), live: recordingLive(calls), compoundV3Discovery: () => held, now: () => NOW_MS });
    for (let i = 0; i < 500 && calls.length < 1; i++) await new Promise((r) => setImmediate(r));
    assert.equal(calls.length, 1, "the existing call happens before the Compound scan resolves");
    release({ chains: [] });
    await done;
    const config = cfgOf();
    const out = await runKeeperCycle({ config, live: recordingLive([]), compoundV3Discovery: () => Promise.reject(Object.assign(new Error("provider said: secret-token-abc"), { code: -32000 })), now: () => NOW_MS });
    assert.ok(out);
    const doc = JSON.parse(fs.readFileSync(config.statusPath, "utf8"));
    assert.equal(doc.compoundV3Discovery.status, "SCAN_ERROR", "#847 r2: the scanner's one status builder, a closed code");
    assert.equal(doc.compoundV3Discovery.liveBroadcastCapable, false);
    assert.equal(JSON.stringify(doc).includes("secret-token-abc"), false, "R8: no provider text in the status file");
  });

  it("R8: provider / disk JSON is type-checked before any regex; nothing is String()-ed (an object whose toString is not a function)", () => {
    const evil = { toString: 1, valueOf: 1 };
    const log = { address: USDC_C, topics: [evil, word(LIQ), word(OTHER)], blockNumber: toQuantity(H), data: "0x" };
    assert.throws(() => parseBorrowLog(log, { morpho: USDC_C, marketId: C.ALL_ACCOUNTS_MARKET, fromBlock: H - 10n, toBlock: H, event: C.COMET_EVENT }), (e) => e.code === "RPC_MALFORMED");
    const f = path.join(tmpDir(), "idx.json");
    fs.writeFileSync(f, JSON.stringify({ schema: INDEX_SCHEMA, chainId: { toString: 1 }, morpho: USDC_C, markets: {} }));
    assert.throws(() => loadBorrowerIndex(f, { chainId: 1, morpho: USDC_C }), (e) => e.code === "INDEX_CHAIN_MISMATCH");
  });

  it("R8: a full Comet index (MAX_BORROWERS_PER_COMET accounts, widest fields) stays under the load limit and loads back", () => {
    assert.ok(C.MAX_BORROWERS_PER_COMET <= MAX_BORROWERS_PER_MARKET_LIMIT);
    const big = 10n ** 12n - 1n;
    const borrowers = new Map(Array.from({ length: C.MAX_BORROWERS_PER_COMET }, (_, i) => [addr(0x10_0000_0000n + BigInt(i)), { firstSeenBlock: big - 1n, lastSeenBlock: big, borrowShares: (1n << 256n) - 1n }]));
    const index = { schema: INDEX_SCHEMA, chainId: 42161, morpho: USDC_C, markets: new Map([[C.ALL_ACCOUNTS_MARKET, { startBlock: 1n, lastIndexedBlock: big, borrowers, anchor: { block: big, hash: `0x${"ff".repeat(32)}` }, reconciling: true }]]) };
    const f = path.join(tmpDir(), "full.json");
    saveBorrowerIndex(f, index);
    const bytes = fs.statSync(f).size;
    assert.ok(bytes <= INDEX_FILE_MAX_BYTES, `${bytes} bytes > ${INDEX_FILE_MAX_BYTES}`);
    assert.equal(loadBorrowerIndex(f, { chainId: 42161, morpho: USDC_C }).markets.get(C.ALL_ACCOUNTS_MARKET).borrowers.size, C.MAX_BORROWERS_PER_COMET);
  });

  it("R8: a chain whose client throws anything (even an unprintable value) reports SCAN_ERROR with no text; the source never rejects", async () => {
    const cfg = { chains: [{ chainId: 1, blockTimeMs: 12_000n, markets: [], refused: null, rpc: { get providers() { throw Object.assign(Object.create(null), { message: "provider said: secret-token-abc" }); } } }], indexEveryMs: 1_000, chunksPerRun: 1 };
    const out = await C.createCompoundV3DiscoverySource(cfg)({ nowMs: NOW_MS });
    assert.equal(out.chains[0].status, "SCAN_ERROR");
    assert.equal(out.chains[0].context, null);
    assert.equal("error" in out.chains[0], false);
    assert.equal(JSON.stringify(out).includes("secret-token-abc"), false);
  });

  it("R9: a refused pinned price read is never replaced: the account is refused PRICE_UNREADABLE and no candidate is published for it", async () => {
    const nodes = [node(), node()];
    const { src } = sourceFor({ 1: nodes });
    await src({ nowMs: NOW_MS });
    await src.indexing();
    for (const n of nodes) {
      const view = n.view;
      n.view = (target, cd) => (cd.slice(0, 10) === C.FN.getPrice.selector && String(target).toLowerCase() === USDC_C && cd.endsWith(BASE_FEED.slice(2)) ? [false, "0x"] : view(target, cd));
    }
    const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
    assert.equal(c.status, "DEGRADED");
    // #847 r2: every borrowing account is recomputed (both directions), so the healthy-flagged SAFE needs the price too
    assert.deepEqual(c.markets.find((x) => x.market === "usdc").refusedBy, { PRICE_UNREADABLE: 3 });
    assert.deepEqual(c.candidates.map((x) => x.borrower), [LIQW], "the WETH Comet's price is readable");
    await src.indexing();
  });

  it("R9: isLiquidatable is cross-checked with the protocol's own accounting at the pin (both providers agreeing on a wrong flag, or an accrued debt below the stored one, is ACCOUNTING_MISMATCH)", async () => {
    for (const lie of [
      (k, comet, args, v) => (k === "isLiquidatable" && args[0] === SAFE ? [true] : v),
      (k, comet, args, v) => (k === "borrowBalanceOf" && args[0] === LIQ ? [v[0] - 1n] : v),
    ]) {
      const nodes = [node(), node()];
      const { src } = sourceFor({ 1: nodes });
      await src({ nowMs: NOW_MS });
      await src.indexing();
      for (const n of nodes) n.lie = lie;
      const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
      assert.equal(c.status, "DEGRADED");
      assert.deepEqual(c.markets.find((x) => x.market === "usdc").refusedBy, { ACCOUNTING_MISMATCH: 1 });
      const bad = c.markets.find((x) => x.market === "usdc").ledger;
      assert.equal(c.candidates.some((x) => x.borrower === SAFE), false);
      assert.equal([...bad.values()].filter((x) => x.code === "ACCOUNTING_MISMATCH").length, 1);
      await src.indexing();
    }
  });

  it("R9 exact arithmetic: Comet's scaling and Solidity's truncation toward zero, liquidity 0 is not liquidatable, assets 16..23 read _reserved", () => {
    const base = { baseBorrowIndex: 10n ** 15n, basePrice: 1n, baseScale: 2n, assets: [], balances: [], prices: [], assetsIn: 0n, reserved: 0n };
    // -1 * 1 / 2 truncates to 0 (a floor would give -1 and call it liquidatable)
    assert.equal(C.cometLiquidity({ ...base, principal: -1n }).liquidatable, false);
    assert.equal(C.cometLiquidity({ ...base, principal: -2n }).liquidatable, true);
    assert.equal(C.cometLiquidity({ ...base, principal: 5n }).liquidatable, false);
    const a = { scale: E18, liquidateCollateralFactor: E18 };
    const assets = Array.from({ length: 17 }, () => a);
    // debt $100 (1e8 at basePrice 1, scale 1) vs asset 16 worth exactly $100: liquidity 0 -> not liquidatable
    const at16 = { baseBorrowIndex: 10n ** 15n, basePrice: 1n, baseScale: 1n, assets, balances: [...Array(16).fill(0n), E18], prices: Array(17).fill(100n), assetsIn: 0n };
    assert.equal(C.cometLiquidity({ ...at16, principal: -100n, reserved: 1n }).liquidatable, false, "bit 0 of _reserved is asset 16");
    assert.equal(C.cometLiquidity({ ...at16, principal: -101n, reserved: 1n }).liquidatable, true);
    assert.equal(C.cometLiquidity({ ...at16, principal: -100n, reserved: 0n }).liquidatable, true, "not in the asset: not counted");
    // a needed price that was refused is never guessed
    assert.deepEqual(C.cometLiquidity({ ...at16, principal: -100n, reserved: 1n, prices: [...Array(16).fill(100n), null] }), { liquidatable: null, liquidity: null, missingPrice: true });
    assert.equal(C.cometLiquidity({ ...at16, principal: -100n, reserved: 1n, basePrice: null }).missingPrice, true);
  });
});

// =====================================================================================================================
// #847 round 2 (Codex REQUEST_CHANGES at 4aba3f42): every blocker has a regression test below that fails on 4aba3f42.
//   B1 accounting cross-check in BOTH directions (accountingBucket)      B2 coverage = [configured start, pin] (cometCoverage)
//   B3 ONE answer rule at the logs, head, anchor and pinned-state sites  B4 the scan never delays the existing execution
//   B5 the status document: closed codes and numbers only (one builder)
// =====================================================================================================================
describe("W69 Compound v3 round 2 (Codex REQUEST_CHANGES at 4aba3f42)", () => {
  const H = HEADS[1];
  const sourceWith = (rpcFactory, extra = {}, urls = HOSTS) => {
    const dir = tmpDir();
    const env = envFor([1], { KEEPER_COMPOUND_V3_RPC_URLS_1: urls.join(","), ...extra });
    const cfg = { ...C.compoundV3DiscoveryConfig(env, { stateDir: dir, rpcFactory }), indexEveryMs: 1_000 };
    return { dir, cfg, src: C.createCompoundV3DiscoverySource(cfg) };
  };
  const rnd = (seed) => {
    let a = seed >>> 0;
    return () => {
      a = (a + 0x6d2b79f5) >>> 0;
      let t = Math.imul(a ^ (a >>> 15), a | 1);
      t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  };

  // ---- B1 ---------------------------------------------------------------------------------------------------------
  it("B1: accountingBucket -- all four (flag, recomputation) combinations and the boundary liquidity -1 / 0 / +1", () => {
    const cases = [
      [true, -1n, "liquidatable"], [false, -1n, "ACCOUNTING_MISMATCH"],
      [true, 0n, "ACCOUNTING_MISMATCH"], [false, 0n, "healthy"],
      [true, 1n, "ACCOUNTING_MISMATCH"], [false, 1n, "healthy"],
      [true, null, "ACCOUNTING_MISMATCH"], [false, null, "healthy"], // (null: no debt, principal >= 0)
    ];
    for (const [flag, liq, want] of cases) assert.equal(C.accountingBucket(flag, liq), want, `${flag} ${liq}`);
    for (const bad of [[1, -1n], ["true", 0n], [true, -1], [false, undefined]]) assert.equal(C.accountingBucket(...bad), "ACCOUNTING_MISMATCH", String(bad));
  });

  it("B1: Codex's hand-worked fixture (principal -101, index 1.25e15, base price 100,000,001, CFs 85% / 75%): liquidity -1 / 0 / +1, bucketed in both flag directions", () => {
    const assets = [{ scale: 1n, liquidateCollateralFactor: 850_000_000_000_000_000n }, { scale: 1n, liquidateCollateralFactor: 750_000_000_000_000_000n }];
    const base = { principal: -101n, assetsIn: 3n, reserved: 0n, baseBorrowIndex: 1_250_000_000_000_000n, basePrice: 100_000_001n, baseScale: 1_000_000n, assets, prices: [1n, 1n] };
    // stored debt 126, signed liability -12,600; adjusted contributions (2,552, 10,047), (2,552, 10,048), (2,550, 10,051)
    for (const [balances, liquidity] of [[[3003n, 13396n], -1n], [[3003n, 13398n], 0n], [[3000n, 13402n], 1n]]) {
      const v = C.cometLiquidity({ ...base, balances });
      assert.equal(v.liquidity, liquidity);
      assert.equal(C.accountingBucket(true, v.liquidity), liquidity < 0n ? "liquidatable" : "ACCOUNTING_MISMATCH");
      assert.equal(C.accountingBucket(false, v.liquidity), liquidity < 0n ? "ACCOUNTING_MISMATCH" : "healthy");
    }
  });

  it("B1 (Codex fixture): an indexed underwater account whose isLiquidatable BOTH providers report false is refused ACCOUNTING_MISMATCH and the chain is DEGRADED", async () => {
    const nodes = [node(), node()];
    const { src } = sourceFor({ 1: nodes });
    await src({ nowMs: NOW_MS });
    await src.indexing();
    for (const n of nodes) n.lie = (k, comet, args, v) => (k === "isLiquidatable" && args[0] === LIQ ? [false] : v);
    const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
    assert.equal(c.status, "DEGRADED");
    const usdc = c.markets.find((x) => x.market === "usdc");
    assert.deepEqual(usdc.ledger.get(LIQ), { bucket: "refused", code: "ACCOUNTING_MISMATCH" });
    assert.deepEqual(usdc.refusedBy, { ACCOUNTING_MISMATCH: 1 });
    assert.deepEqual(c.candidates.map((x) => x.borrower), [LIQ2, LIQW], "the rest still bucketed by the cross-check");
    await src.indexing();
  });

  // ---- B2 ---------------------------------------------------------------------------------------------------------
  it("B2: cometCoverage -- complete only for [configured start, pin]: a later stored start, a run cut below its own pin or lag past polling is BACKFILL; one cycle of polling lag after a finished backfill is COMPLETE", () => {
    const done = { startBlock: 100n, cursor: 1_000n, anchor: { block: 1_000n, hash: `0x${"ab".repeat(32)}` } };
    const cov = (entry, o = {}) => C.cometCoverage({ entry, configuredStart: 100n, pin: 1_001n, maxLagBlocks: 10n, ...o });
    assert.equal(cov(done), "COMPLETE", "a finished backfill, one block of polling lag");
    assert.equal(cov(done, { pin: 1_010n }), "COMPLETE");
    assert.equal(cov(done, { pin: 1_011n }), "BACKFILL", "past ordinary polling lag");
    assert.equal(cov({ ...done, cursor: 999n }), "BACKFILL", "the last committed run stopped below its own pin (chunk budget), even 2 blocks from this pin");
    assert.equal(cov(done, { configuredStart: 99n }), "BACKFILL", "the index was built from a later start than the configured one");
    assert.equal(cov(done, { configuredStart: 150n }), "COMPLETE", "an earlier stored start covers more");
    assert.equal(cov({ startBlock: null, cursor: null, anchor: null }), "BACKFILL", "no index yet");
    assert.equal(cov({ ...done, anchor: null }), "BACKFILL");
  });

  it("B2 (Codex fixture 1): first block 21,890,000, pin 21,900,000, chunk budget 1: cursor 21,899,999 is BACKFILL_IN_PROGRESS; once a run reaches its pin, one block of polling lag is OK", async () => {
    const comets = truth(1);
    const AT_PIN = addr(0x1111);
    comets.get(USDC_C).events.push({ kind: "Withdraw", who: AT_PIN, block: H }); // the pin-block withdrawal
    const nodes = [node({ comets }), node({ comets })];
    const { src, dir } = sourceFor({ 1: nodes }, { KEEPER_COMPOUND_V3_START_BLOCK_1: "21890000", KEEPER_COMPOUND_V3_INDEX_CHUNKS_PER_RUN: "1" });
    await src({ nowMs: NOW_MS });
    await src.indexing();
    const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
    assert.equal(c.index.usdc.lastIndexedBlock, H - 1n);
    assert.equal(c.index.usdc.complete, false);
    assert.equal(stored(dir).includes(AT_PIN), false, "the pin-block withdrawal is not indexed");
    assert.equal(c.status, "BACKFILL_IN_PROGRESS");
    assert.equal(c.coverage.complete, false);
    assert.equal(c.coverage.incompleteComets.length, 6);
    // the next run (one chunk) reaches its pin; a later pin one block on is ordinary polling lag
    await src({ nowMs: NOW_MS + 2_000 });
    await src.indexing();
    for (const n of nodes) n.head = H + 1n;
    const ok = (await src({ nowMs: NOW_MS + 3_000 })).chains[0];
    assert.equal(ok.index.usdc.lastIndexedBlock, H);
    assert.equal(ok.status, "OK", JSON.stringify(ok.coverage, (k, v) => (typeof v === "bigint" ? `${v}` : v)));
    assert.equal(ok.coverage.complete, true);
    await src.indexing();
  });

  it("B2 (Codex fixture 2): a complete index, then a restart with the start 50,000 blocks earlier: BACKFILL_IN_PROGRESS before and after a budget-limited run, never OK from the old coverage", async () => {
    const nodes = [node(), node()];
    const { src, dir } = sourceFor({ 1: nodes });
    const { second } = await twoCycles(src);
    assert.equal(second.status, "OK");
    const env = envFor([1], { KEEPER_COMPOUND_V3_START_BLOCK_1: String(H - 999n - 50_000n), KEEPER_COMPOUND_V3_INDEX_CHUNKS_PER_RUN: "1" });
    const restarted = C.createCompoundV3DiscoverySource({ ...C.compoundV3DiscoveryConfig(env, { stateDir: dir, rpcFactory: factoryOf({ 1: nodes }) }), indexEveryMs: 1_000 });
    const r1 = (await restarted({ nowMs: NOW_MS + 5_000 })).chains[0];
    assert.equal(r1.status, "BACKFILL_IN_PROGRESS");
    assert.deepEqual([r1.coverage.complete, r1.coverage.incompleteComets.length], [false, 6]);
    await restarted.indexing();
    const r2 = (await restarted({ nowMs: NOW_MS + 5_500 })).chains[0];
    assert.equal(r2.index.usdc.complete, false, "one chunk of the 51,000-block backfill");
    assert.equal(r2.status, "BACKFILL_IN_PROGRESS");
    assert.equal(r2.coverage.complete, false);
    await restarted.indexing();
  });

  // ---- B3: the production transport over the fixture nodes (HTTP replies, makeRpc's own classification) -------------
  /** makeRpc (the capped client) over `nodes` with a stub fetch; `reply(i, body)` may replace provider i's HTTP reply. */
  const httpFactory = (nodes, reply = () => null) => (urls, chainId) => A.aaveV3Rpc(urls, chainId, {
    retries: 0, rateLimitRetries: 0,
    fetchImpl: async (url, init) => {
      const i = HOSTS.indexOf(String(url));
      const body = JSON.parse(init.body);
      const json = (status, o) => new Response(JSON.stringify({ jsonrpc: "2.0", id: body.id, ...o }), { status, headers: { "content-type": "application/json" } });
      const over = reply(i, body);
      if (over) return json(over.status, { error: over.error });
      try {
        return json(200, { result: await nodes[i].call(body.method, body.params) });
      } catch (e) {
        return json(200, { error: { code: -32000, message: String(e.message) } });
      }
    },
  });
  const FAULT = { code: -32010, message: "provider fault" };
  const isStateBatch = (b) => b.method === "eth_call" && abiDecode(FN_AGGREGATE3.inTypes, `0x${b.params[0].data.slice(10)}`)[0].length > MC3_VIEWS.size;

  for (const status of [200, 418, 429, 503]) {
    it(`B3a: a pin-confirmed third provider's JSON-RPC error answer to eth_getLogs at HTTP ${status} holds the cursor (DISCOVERY_BEHIND), the chain is not OK`, async () => {
      const nodes = [node(), node(), node()];
      const { src, dir } = sourceWith(httpFactory(nodes, (i, b) => (i === 2 && b.method === "eth_getLogs" ? { status, error: FAULT } : null)));
      await src({ nowMs: NOW_MS });
      await src.indexing();
      const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
      assert.equal(c.index.usdc.status, "DISCOVERY_BEHIND");
      assert.equal(c.index.usdc.lastIndexedBlock ?? null, null, "cursor held");
      assert.deepEqual(stored(dir), []);
      assert.notEqual(c.status, "OK");
      await src.indexing();
    });

    it(`B3a: a third provider's JSON-RPC error answer to the latest-header read at HTTP ${status} refuses the chain (SCAN_HEADER_MISMATCH), no candidates`, async () => {
      const nodes = [node(), node(), node()];
      let fail = false;
      const { src } = sourceWith(httpFactory(nodes, (i, b) => (fail && i === 2 && b.method === "eth_getBlockByNumber" && b.params[0] === "latest" ? { status, error: FAULT } : null)));
      await src({ nowMs: NOW_MS });
      await src.indexing();
      fail = true;
      const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
      assert.equal(c.status, "SCAN_HEADER_MISMATCH");
      assert.deepEqual(c.candidates, []);
      await src.indexing();
    });
  }

  it("B3b: a third provider's genuine PIN_REFUSED on the pinned health batch makes it ABSENT: the two agreeing providers proceed (never SCAN_BLOCK_NOT_CANONICAL)", async () => {
    const nodes = [node(), node(), node()];
    let refuse = false;
    const pinRefusal = { status: 200, error: { code: -32000, message: "header not found" } };
    const { src } = sourceWith(httpFactory(nodes, (i, b) => (refuse && i === 2 && isStateBatch(b) ? pinRefusal : null)));
    await src({ nowMs: NOW_MS });
    await src.indexing();
    refuse = true;
    const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
    assert.equal(c.status, "OK");
    assert.deepEqual(c.candidates.map((x) => x.borrower), [LIQ, LIQW, LIQ2]);
    // with only two providers, a pin refusal leaves one: refused under the code it always had
    const two = [node(), node()];
    let r2 = false;
    const s2 = sourceWith(httpFactory(two, (i, b) => (r2 && i === 1 && isStateBatch(b) ? pinRefusal : null)), {}, HOSTS.slice(0, 2));
    await s2.src({ nowMs: NOW_MS });
    await s2.src.indexing();
    r2 = true;
    assert.equal((await s2.src({ nowMs: NOW_MS + 500 })).chains[0].status, "SCAN_BLOCK_NOT_CANONICAL");
    await Promise.all([src.indexing(), s2.src.indexing()]);
  });

  it("B3c: a log vote counts only after that provider's pin confirmation: an unconfirmed forger or error answer is absent; a confirmed error answer holds the window", async () => {
    const L = [addr(0xa1)];
    const parse = (raw) => {
      if (!Array.isArray(raw)) throw Object.assign(new Error("bad"), { code: "RPC_MALFORMED" });
      return new Map([[1n, new Set(raw)]]);
    };
    const p = (i, logs, { confirmed = true } = {}) => ({
      provider: `https://p${i}.invalid`,
      call: async () => (logs instanceof Error ? Promise.reject(logs) : logs),
      pinned: async () => true,
      reconfirm: async () => {
        if (!confirmed) throw new Error("SCAN_BLOCK_NOT_CANONICAL");
        return true;
      },
    });
    const err = new RpcAnswerError("provider fault", -32010, undefined, { rpcError: FAULT, httpStatus: 503 });
    const got = (ps) => quorumBorrowLogs(ps, {}, parse).then((m) => [...m.get(1n)], (e) => e.code);
    assert.deepEqual(await got([p(0, L), p(1, L), p(2, [addr(0xbad)], { confirmed: false })]), L, "an unconfirmed forger is absent");
    assert.deepEqual(await got([p(0, L), p(1, L), p(2, err, { confirmed: false })]), L, "an unconfirmed error answer is absent");
    assert.equal(await got([p(0, L), p(1, L), p(2, err)]), "DISCOVERY_BEHIND", "a confirmed error answer never agrees");
    assert.equal(await got([p(0, L), p(1, L, { confirmed: false })]), "DISCOVERY_BEHIND", "one confirmed answer is not a quorum");
  });

  it("B3 model: random per-provider outcomes (result A / B, error answer at any HTTP status, every no-answer kind) for 2-3 providers at the logs, head, anchor and pinned-state sites match an independent reference of the rule", async () => {
    const NO_ANSWER = ["NETWORK", "TIMEOUT", "RATE_LIMITED", "ARCHIVE_UNAVAILABLE", "HTTP_503", "PIN_REFUSED", "PIN_UNCONFIRMED"];
    // the reference (written from the rule text, not from the code): no-answers are absent; an error answer or two
    // different results refuse; fewer than 2 agreeing answers is unmet; else the agreed result
    const reference = (outs) => {
      const ans = outs.filter((k) => !NO_ANSWER.includes(k));
      if (ans.includes("ERR") || new Set(ans).size > 1) return "REFUSE";
      return ans.length >= 2 ? ans[0] : "UNMET";
    };
    const r = rnd(0x847b3);
    const pick = (xs) => xs[Math.floor(r() * xs.length)];
    const errorOf = (k) => {
      if (k === "ERR") return new RpcAnswerError("provider fault", -32010, undefined, { rpcError: FAULT, httpStatus: pick([200, 418, 429, 503]) });
      if (k === "PIN_REFUSED") return new RpcAnswerError("header not found", -32000, undefined, { rpcError: { code: -32000, message: "header not found" }, httpStatus: 200 });
      return new RpcNoAnswerError(`no answer (${k})`, k, k === "RATE_LIMITED" ? { code: "RPC_RATE_LIMITED", httpStatus: 429 } : {});
    };
    const N = 21_900_000n;
    const hashOf = (k) => `0x${(k === "B" ? "bb" : "aa").repeat(32)}`;
    const block = (k, number = N) => ({ number: toQuantity(number), hash: hashOf(k), timestamp: toQuantity(NOW_S), baseFeePerGas: "0x7" });
    const PROBE = defineFn("probe()", [], ["uint256"]);
    const aggregate = (params, k) => {
      const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
      const head = [1n, N, NOW_S, 7n].map((v) => [true, abiEncode(["uint256"], [v])]);
      return abiEncode(FN_AGGREGATE3.outTypes, [[...head, ...calls.slice(4).map(() => [true, abiEncode(["uint256"], [k === "B" ? 2n : 1n])])]]);
    };
    const sites = {
      async logs(outs) {
        const ps = outs.map((k, i) => ({
          provider: `https://p${i}.invalid`,
          call: async () => {
            if (k === "A" || k === "B" || k === "PIN_UNCONFIRMED") return [k === "B" ? "b" : "a"];
            throw errorOf(k);
          },
          pinned: async () => true,
          reconfirm: async () => {
            if (k === "PIN_UNCONFIRMED") throw new Error("unconfirmed");
            return true;
          },
        }));
        return quorumBorrowLogs(ps, {}, (raw) => new Map([[1n, new Set(raw)]])).then((m) => ([...m.get(1n)][0] === "b" ? "B" : "A"), (e) => (e.code === "DISCOVERY_BEHIND" ? "NOT_AGREED" : `THREW ${e.code}`));
      },
      async head(outs) {
        const ps = outs.map((k, i) => ({
          provider: `https://p${i}.invalid`,
          call: async () => {
            if (k === "A" || k === "B") return block(k);
            throw errorOf(k);
          },
        }));
        return openScanQuorum({ providers: ps }, { chainId: 1, nowMs: NOW_MS, maxHeadLagS: 30 }).then((q) => (q.head.hash === hashOf("B") ? "B" : "A"), (e) => e.code);
      },
      async anchor(outs) {
        const ps = outs.map((k, i) => ({
          kind: k, provider: `https://p${i}.invalid`,
          call: async (m, params) => {
            if (k === "A" || k === "B" || k === "PIN_UNCONFIRMED") return block(k === "B" ? "B" : "A", BigInt(params[0]));
            throw errorOf(k);
          },
        }));
        const q = {
          scanProviders: ps,
          confirmPin: async (p) => {
            if (p.kind === "PIN_UNCONFIRMED") throw new Error("unconfirmed");
            return true;
          },
        };
        return C.anchorsOnPinnedChain(q, [{ block: N - 10n, hash: hashOf("A") }]).then((gone) => (gone.length ? "GONE" : "A"), (e) => e.code);
      },
      async state(outs) {
        const ps = outs.map((k, i) => ({
          provider: `https://p${i}.invalid`,
          call: async (m, params) => {
            if (m === "eth_getBlockByNumber") return block("A");
            if (k === "A" || k === "B") return aggregate(params, k);
            throw errorOf(k);
          },
        }));
        const q = await openScanQuorum({ providers: ps }, { chainId: 1, nowMs: NOW_MS, maxHeadLagS: 30 });
        return q.callMany([{ target: OTHER, fn: PROBE }], { mismatchCode: "SCAN_STATE_MISMATCH" }).then((rows) => (rows[0].value[0] === 2n ? "B" : "A"), (e) => e.code);
      },
    };
    const noPinWitness = NO_ANSWER.filter((k) => k !== "PIN_UNCONFIRMED"); // (head / pinned batch: the read itself is the pin's witness)
    const kindsFor = { logs: ["A", "B", "ERR", ...NO_ANSWER], head: ["A", "B", "ERR", ...noPinWitness], anchor: ["A", "B", "ERR", ...NO_ANSWER], state: ["A", "B", "ERR", ...noPinWitness] };
    const errCode = { logs: "NOT_AGREED", head: "SCAN_HEADER_MISMATCH", anchor: "CURSOR_ANSWER_MISMATCH", state: "SCAN_STATE_MISMATCH" };
    let checked = 0;
    for (const [site, run] of Object.entries(sites)) {
      for (let iter = 0; iter < 250; iter++) {
        const outs = Array.from({ length: 2 + Math.floor(r() * 2) }, () => pick(kindsFor[site]));
        const want = reference(outs);
        const got = await run(outs);
        const tag = `${site} ${outs.join(",")} -> ${got} (reference ${want})`;
        if (want === "A" || want === "B") {
          // agreement: the agreed result, whatever no-answers sit beside it (anchor: "A" = on the pinned chain, "B" = gone)
          assert.equal(got, site === "anchor" && want === "B" ? "GONE" : want, tag);
        } else {
          // refuse / unmet: never an accepted result (anchor: never "on the pinned chain"); an error answer is a contradiction
          assert.ok(site === "anchor" ? got !== "A" : !["A", "B"].includes(got), tag);
          if (outs.includes("ERR")) assert.equal(got, errCode[site], tag);
        }
        checked++;
      }
    }
    assert.equal(checked, 1_000);
  });

  // ---- B4 ---------------------------------------------------------------------------------------------------------
  /**
   * A fast provider for 100,000 accounts: answers each aggregate3 chunk from a per-pattern cache (the calldata is walked
   * by offset, not ABI-decoded), every account a healthy borrower (1 USDC debt, 1 WETH collateral), and the fixture
   * Comet's own views for the per-Comet header rows.
   */
  function fastNode() {
    const base = node();
    const cache = new Map();
    const hex = (d, byte) => d.slice(10 + 2 * byte, 10 + 2 * byte + 64);
    const num = (d, byte) => Number.parseInt(hex(d, byte), 16);
    const ACCT = new Map([
      [C.FN.isLiquidatable.selector, [true, abiEncode(["bool"], [false])]],
      [C.FN.borrowBalanceOf.selector, [true, abiEncode(["uint256"], [E6])]],
      [C.FN.userBasic.selector, [true, abiEncode(["int104", "uint64", "uint64", "uint16", "uint8"], [-E6, 0n, 0n, 1n, 0n])]],
      [C.FN.userCollateral.selector, [true, abiEncode(["uint128", "uint128"], [E18, 0n])]],
    ].map(([s, v]) => [s.toLowerCase(), v]));
    return {
      async call(method, params = []) {
        if (method !== "eth_call") return base.call(method, params);
        await new Promise((r) => setImmediate(r)); // (a reply arrives in a later turn, as from the network)
        const d = params[0].data;
        const len = num(d, 32);
        const calls = [];
        for (let i = 0; i < len; i++) {
          const t = 64 + num(d, 64 + 32 * i);
          const bo = num(d, t + 64);
          const bl = num(d, t + bo);
          const start = 10 + 2 * (t + bo + 32);
          calls.push({ target: `0x${hex(d, t).slice(24)}`, cd: `0x${d.slice(start, start + 2 * bl)}` });
        }
        const key = calls.map((c) => (ACCT.has(c.cd.slice(0, 10)) ? c.cd.slice(0, 10) : `${c.target}${c.cd}`)).join("|");
        let out = cache.get(key);
        if (!out) {
          out = abiEncode(FN_AGGREGATE3.outTypes, [calls.map((c, i) => {
            if (i < MC3_VIEWS.size) return [true, abiEncode(["uint256"], [[1n, H, NOW_S, 7n][i]])];
            return ACCT.get(c.cd.slice(0, 10)) ?? base.view(c.target, c.cd);
          })]);
          cache.set(key, out);
        }
        return out;
      },
    };
  }
  /** A 100,000-account USDC Comet index at the pin, the chain's other Comets indexed with no account (complete coverage). */
  function bigIndex(dir) {
    for (const mk of Object.values(D1)) {
      const n = mk.comet === USDC_C ? 100_000 : 0;
      const borrowers = new Map(Array.from({ length: n }, (_, i) => [addr(0x20_0000_0000n + BigInt(i)), { firstSeenBlock: H - 900n, lastSeenBlock: H - 800n, borrowShares: E6 }]));
      const m = { startBlock: H - 999n, lastIndexedBlock: H, borrowers, anchor: { block: H, hash: node().hashAt(H) }, reconciling: false };
      saveBorrowerIndex(path.join(dir, `compound_v3_borrowers_1_${mk.comet}.json`), { schema: INDEX_SCHEMA, chainId: 1, morpho: mk.comet, markets: new Map([[C.ALL_ACCOUNTS_MARKET, m]]) });
    }
  }
  /** The longest gap between consecutive runs of a setTimeout(0) chain while `start()` is pending. */
  async function maxTimerGap(start) {
    let gap = 0;
    let last = performance.now();
    let on = true;
    const tick = () => {
      const t = performance.now();
      gap = Math.max(gap, t - last);
      last = t;
      if (on) setTimeout(tick, 0);
    };
    setTimeout(tick, 0);
    const out = await start();
    on = false;
    return { gap: Math.max(gap, performance.now() - last), out };
  }
  const scanCfg = (dir, nodes) => ({ ...C.compoundV3DiscoveryConfig(envFor([1]), { stateDir: dir, rpcFactory: (urls, id) => rpcOver(nodes, id) }), indexEveryMs: 60_000 });

  it("B4: with a 100,000-account index the existing live.execute call starts as early as with discovery disabled, and before any Compound scan work", async () => {
    const dir = tmpDir();
    bigIndex(dir);
    const cfgOf = () => loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: tmpDir(), KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0" });
    const order = [];
    const cycle = async (discovery) => {
      const at = {};
      const t0 = performance.now();
      const live = {
        execute: async () => {
          at.ms = performance.now() - t0;
          order.push("execute");
          return { planned: 0, broadcast: 0, results: [] };
        },
        statusFields: () => ({}),
      };
      await runKeeperCycle({ config: cfgOf(), live, compoundV3Discovery: discovery, now: () => NOW_MS });
      return at.ms;
    };
    await cycle(null); // (warm the runner path)
    const control = await cycle(null);
    const real = C.createCompoundV3DiscoverySource(scanCfg(dir, [fastNode(), fastNode()]));
    let scanned = null;
    const withScan = await cycle(async (a) => {
      order.push("compound");
      const out = await real(a);
      scanned = out.chains[0];
      return out;
    });
    assert.deepEqual(order.slice(-2), ["execute", "compound"], "the existing call starts before any Compound work");
    assert.equal(scanned.status, "OK");
    assert.equal(scanned.scanned, 100_000);
    console.log(`[w69 compound B4] execute started at ${control.toFixed(1)} ms (discovery off) vs ${withScan.toFixed(1)} ms (100,000-account scan on)`);
    assert.ok(withScan - control < 25, `execution started ${withScan - control} ms later than the discovery-disabled control (4aba3f42: ~85 ms)`);
    await real.indexing();
  });

  it("B4: the real scan of a 100,000-account index never starves a concurrent timer (index parsed off the main thread, rows in slices); an unchanged file is not parsed again", async () => {
    const dir = tmpDir();
    bigIndex(dir);
    const loadIndex = C.createCometIndexLoader?.(); // (optional: so this test runs, and fails on its timing, on 4aba3f42 too)
    const src = C.createCompoundV3DiscoverySource(scanCfg(dir, [fastNode(), fastNode()]), loadIndex ? { loadIndex } : {});
    const t0 = performance.now();
    const { gap, out } = await maxTimerGap(() => src({ nowMs: NOW_MS }));
    console.log(`[w69 compound B4] 100,000-account scan took ${(performance.now() - t0).toFixed(0)} ms`);
    const c = out.chains[0];
    console.log(`[w69 compound B4] longest event-loop turn during a 100,000-account scan: ${gap.toFixed(1)} ms`);
    // (measured here: 19-36 ms with every stub reply landing in the same turn; 4aba3f42 parsed the file alone in one
    // 85-112 ms turn, then decoded all 200,000 health rows in one more)
    assert.ok(gap < 75, `a concurrent timer waited ${gap} ms (bound 75 ms)`);
    assert.equal(c.status, "OK");
    assert.equal(c.scanned, 100_000);
    assert.equal(c.timing.healthRounds, 2, "health + verify (every account borrows)");
    assert.equal(loadIndex.stats.workerLoads, 1, "the 100,000-account file is parsed in a worker");
    await src.indexing();
    // the loader: an unchanged file is not read again; a replaced file is; a refusal is never cached
    const f = path.join(dir, `compound_v3_borrowers_1_${USDC_C}.json`);
    const l2 = C.createCometIndexLoader();
    const e1 = await l2(f, 1, USDC_C);
    assert.equal(await l2(f, 1, USDC_C), e1, "same identity: the validated copy");
    assert.deepEqual([l2.stats.loads, l2.stats.hits], [1, 1]);
    const text = fs.readFileSync(f);
    fs.rmSync(f);
    fs.writeFileSync(f, text);
    await l2(f, 1, USDC_C);
    assert.equal(l2.stats.loads, 2, "a replaced file is loaded again");
    fs.writeFileSync(f, "{");
    await assert.rejects(l2(f, 1, USDC_C), (e) => e.code === "INDEX_CORRUPT");
    await assert.rejects(l2(f, 1, USDC_C), (e) => e.code === "INDEX_CORRUPT", "a refusal is never cached");
  });

  // ---- B5 ---------------------------------------------------------------------------------------------------------
  it("B5 property: no string value in the serialized status is outside closed-list codes, hex hashes / addresses, decimal strings and ISO timestamps", async () => {
    const CLOSED = new Set([...C.SCAN_STATUS_CODES, ...C.ACCOUNT_REFUSAL_CODES, ...C.DEAD_CODES, ...(C.INDEX_RUN_CODES ?? []), ...(C.MARKET_NAMES ?? []), C.COMPOUND_V3_SCAN_SCHEMA]);
    const OK_RE = /^(?:0x[0-9a-f]{40}|0x[0-9a-f]{64}|-?\d+|\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z)$/;
    const strings = (v, at = "$", out = []) => {
      if (typeof v === "string") out.push([at, v]);
      else if (Array.isArray(v)) v.forEach((x, i) => strings(x, `${at}[${i}]`, out));
      else if (v && typeof v === "object") for (const [k, x] of Object.entries(v)) strings(x, `${at}.${k}`, out);
      return out;
    };
    const check = (doc, tag) => {
      const json = JSON.parse(JSON.stringify(doc, (k, v) => (typeof v === "bigint" ? v.toString() : v)));
      for (const [at, s] of strings(json)) assert.ok(CLOSED.has(s) || OK_RE.test(s), `${tag} ${at} = ${JSON.stringify(s)}`);
    };
    // real records: a one-provider chain, a URL the client refuses, backfill, OK, degraded, a reorg refusal, a broken client
    const one = C.compoundV3DiscoveryConfig({ ...envFor([1, 8453]), KEEPER_COMPOUND_V3_RPC_URLS_8453: HOSTS[0] }, { stateDir: tmpDir(), rpcFactory: factoryOf({ 1: [node(), node()], 8453: [node({ chainId: 8453 })] }) });
    const shortSrc = C.createCompoundV3DiscoverySource({ ...one, indexEveryMs: 1_000 });
    const refusedDoc = await shortSrc({ nowMs: NOW_MS });
    assert.equal(refusedDoc.chains[1].status, "RPC_PROVIDERS_INSUFFICIENT");
    assert.deepEqual(refusedDoc.chains[1].context, { required: 2, distinct: 1 });
    check(refusedDoc, "provider shortfall");
    await shortSrc.indexing();
    const ftp = C.compoundV3DiscoveryConfig({ ...envFor([1]), KEEPER_COMPOUND_V3_RPC_URLS_1: "ftp://a.invalid,ftp://b.invalid" }, { stateDir: tmpDir() });
    check(await C.createCompoundV3DiscoverySource(ftp)({ nowMs: NOW_MS }), "client refusal");
    const nodes = [node(), node()];
    const { src } = sourceFor({ 1: nodes });
    const { first, second } = await twoCycles(src);
    check({ chains: [first, second] }, "backfill + OK");
    for (const n of nodes) n.lie = (k, comet, args, v) => (k === "isLiquidatable" && args[0] === LIQ ? [false] : v);
    check(await src({ nowMs: NOW_MS + 2_000 }), "degraded");
    await src.indexing();
    for (const n of nodes) n.head = H - 1n; // the pin below every cursor: INDEX_AHEAD_OF_HEAD with its numeric context
    const ahead = await src({ nowMs: NOW_MS + 4_000 });
    assert.equal(ahead.chains[0].status, "INDEX_AHEAD_OF_HEAD");
    check(ahead, "reorg refusal");
    await src.indexing();
    const broken = { chains: [{ chainId: 1, blockTimeMs: 12_000n, markets: [], refused: null, rpc: { get providers() { throw new Error("https://secret.invalid/key said no"); } } }], indexEveryMs: 1_000, chunksPerRun: 1 };
    check(await C.createCompoundV3DiscoverySource(broken)({ nowMs: NOW_MS }), "broken client");
    // the builder itself: anything outside the closed lists is dropped or replaced, whatever a caller hands it
    const r = rnd(0x847b5);
    const junk = ["provider said: secret-token", "https://x.invalid/key", "KEEPER_COMPOUND_V3_RPC_URLS_1 must name", "usdc", "OK", 7, 7n, -1, null, { nested: "prose" }, ["usdc", "prose"]];
    for (let i = 0; i < 300; i++) {
      const pick = () => junk[Math.floor(r() * junk.length)];
      const context = Object.fromEntries(["required", "distinct", "urls", "market", "cursor", "pin", "anchorBlock", "unpersisted", "error", "message"].map((k) => [k, pick()]));
      const rec = C.compoundV3ChainStatus({ chainId: 1, status: pick(), context });
      assert.ok(C.SCAN_STATUS_CODES.has(rec.status));
      check(C.compoundV3StatusDoc({ chains: [rec], status: pick() }), `builder ${i}`);
    }
  });
});

// =====================================================================================================================
// #847 round 3 (Codex REQUEST_CHANGES at e4c747b5, finding 3): Codex's two production-transport replays on the Compound
// scan. The third provider sits behind the real transport (compoundV3Rpc = makeFailoverRpc + makeRpc, 2 MiB cap) over a
// fixture fetch; a range limit (or a failed pin confirmation) never vetoes two confirmed, agreeing log lists.
// (The model test of the one log-read function and the Aave / Morpho replays: w69_one_answer_rule_r3.test.mjs.)
describe("#847 r3 finding 3: Compound v3 log quorum through the production transport", () => {
  const callsIn = (params) => {
    const data = String(params?.[0]?.data ?? "");
    return data.length >= 138 ? Number(BigInt(`0x${data.slice(74, 138)}`)) : -1;
  };
  /** A fetch over three fixture nodes; `mode` makes the third misbehave (down / range35 / tooLarge / refuseConfirm). */
  function fetchOver(nodes, mode) {
    return async (url, init) => {
      const i = HOSTS.findIndex((h) => new URL(h).host === new URL(url).host);
      const { id, method, params } = JSON.parse(init.body);
      const reply = (status, body) => new Response(typeof body === "string" ? body : JSON.stringify({ jsonrpc: "2.0", id, ...body }), { status, headers: { "content-type": "application/json" } });
      if (i === 2) {
        if (mode.down) throw new TypeError("fetch failed");
        if (method === "eth_getLogs" && mode.range35) return reply(400, { error: { code: 35, message: "ranges over 100 blocks are not supported on free plan" } });
        if (method === "eth_getLogs" && mode.tooLarge) return reply(200, `{"jsonrpc":"2.0","id":${id},"result":[{"data":"0x${"00".repeat(C.COMPOUND_V3_MAX_RPC_RESPONSE_BYTES)}"}]}`);
        if (method === "eth_call" && mode.refuseConfirm && callsIn(params) === MC3_VIEWS.size) return reply(200, { error: { code: -32000, message: "header not found" } });
      }
      try {
        return reply(200, { result: await nodes[i].call(method, params) });
      } catch (e) {
        return reply(200, { error: { code: -32000, message: String(e?.message ?? e) } });
      }
    };
  }
  async function replay(setMode) {
    const nodes = [node(), node(), node()];
    const mode = {};
    setMode(mode);
    const dir = tmpDir();
    const rpc = C.compoundV3Rpc(HOSTS, 1, { fetchImpl: fetchOver(nodes, mode), retries: 0 });
    const cfg = { ...C.compoundV3DiscoveryConfig(envFor([1], { KEEPER_COMPOUND_V3_RPC_URLS_1: HOSTS.join(",") }), { stateDir: dir, rpcFactory: () => rpc }), indexEveryMs: 1_000 };
    const { second } = await twoCycles(C.createCompoundV3DiscoverySource(cfg));
    return { second, dir, nodes };
  }
  it("3a: the third provider always answers HTTP 400 code 35 -> the two agreeing providers advance every Comet (was DISCOVERY_BEHIND at e4c747b5)", async () => {
    const { second, dir, nodes } = await replay((m) => { m.range35 = true; });
    assert.equal(second.index.usdc.status, "OK");
    assert.deepEqual(SORTED(stored(dir)), SORTED([SAFE, LIQ, LIQ2]));
    assert.equal(nodes[2].filters.length, 0, "the third provider's eth_getLogs never reached its node");
    assert.equal(second.status, "OK");
  });
  it("3b: the third provider exceeds the response cap AND fails its pin confirmation -> absent; every Comet advances (was RANGE_LIMIT_AT_FLOOR at e4c747b5)", async () => {
    const { second, dir } = await replay((m) => { m.tooLarge = true; m.refuseConfirm = true; });
    assert.equal(second.index.usdc.status, "OK");
    assert.deepEqual(SORTED(stored(dir)), SORTED([SAFE, LIQ, LIQ2]));
    assert.equal(second.status, "OK");
  });
  it("control: the third provider down at the network -> every Comet advances", async () => {
    const { second, dir } = await replay((m) => { m.down = true; });
    assert.equal(second.index.usdc.status, "OK");
    assert.deepEqual(SORTED(stored(dir)), SORTED([SAFE, LIQ, LIQ2]));
  });
});
