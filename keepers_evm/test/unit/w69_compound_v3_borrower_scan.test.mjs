// W69 (lane-b): Compound v3 (Comet) borrower discovery + 2-provider health scan on Ethereum / Base / Arbitrum.
// Offline mocks only (no network). Every Withdraw / Supply / AbsorbDebt log range and every health / collateral row rests
// on >= 2 distinct providers that agree at one pinned block; anything else yields no candidate. Candidates are a disarmed
// target list (status only).
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as C from "../../compound_v3_borrower_scan.mjs";
import { main } from "../../keeper_runner.mjs";
import { BORROW_TOPIC0, borrowersForMarket, loadBorrowerIndex, parseBorrowLog, runBorrowerIndexer } from "../../../evm_hidden_edges_bot/morpho_borrower_indexer.mjs";
import { FN_AGGREGATE3, MULTICALL3_ADDRESS, abiDecode, abiEncode, defineFn, makeFailoverRpc, toQuantity } from "../../../evm_hidden_edges_bot/rpc_and_safety.mjs";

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
  const comets = new Map(Object.values(C.COMPOUND_V3_DEPLOYMENTS[chainId].markets).map((mk) => [mk.comet, { baseToken: mk.baseToken, assets: ASSETS(), accounts: new Map(), events: [] }]));
  const usdc = comets.get(C.COMPOUND_V3_DEPLOYMENTS[chainId].markets.usdc.comet);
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
    head, comets, lie: null, lieLogs: null, staleS: 0n, forkFrom: null, holdLogs: null, methods: [], views: [], filters: [], stateCalls: 0,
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
      let v;
      if (kind === "baseToken") v = [st.baseToken];
      else if (kind === "baseTokenPriceFeed") v = [addr(0xbfee)];
      else if (kind === "numAssets") v = [BigInt(st.assets.length)];
      else if (kind === "getAssetInfo") {
        const x = st.assets[Number(args[0])];
        if (!x) return [false, "0x"]; // BadAsset
        v = [args[0], x.asset, x.feed, x.scale, 700_000_000_000_000_000n, 800_000_000_000_000_000n, x.lf, 10n ** 30n];
      } else if (kind === "isLiquidatable") v = [a?.liq ?? false];
      else if (kind === "borrowBalanceOf") v = [a?.debt ?? 0n];
      else if (kind === "userCollateral") v = [a?.coll?.[args[1]] ?? 0n, 0n];
      if (n.lie) v = n.lie(kind, String(target).toLowerCase(), args, v);
      return [true, abiEncode(fn.outTypes, v)];
    },
    async call(method, params = []) {
      n.methods.push(method);
      if (method === "eth_chainId") return toQuantity(BigInt(chainId));
      if (method === "eth_blockNumber") return toQuantity(n.head);
      if (method === "eth_getBlockByNumber") return { number: toQuantity(n.head), hash: n.hashAt(n.head), timestamp: toQuantity(n.tsOf(n.head)), baseFeePerGas: "0x7" };
      if (method === "eth_call") {
        await new Promise((r) => setTimeout(r, 2));
        let at = null;
        for (let b = n.head; b >= n.head - 5n; b--) if (n.hashAt(b) === params[1]?.blockHash) at = b;
        if (at === null) throw new Error("header not found");
        const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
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
    assert.equal(first.status, "OK", first.error);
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
    assert.deepEqual([usdc.status, usdc.scanned, usdc.unreadable, usdc.liquidatableCount], ["OK", 3, 0, 2]);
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

  it("nothing liquidatable: ONE health round per provider (every chunk in flight together), no collateral read", async () => {
    const comets = truth(1);
    const usdc = comets.get(USDC_C);
    for (const a of usdc.accounts.values()) a.liq = false;
    comets.get(WETH_C).accounts.get(LIQW).liq = false;
    const many = Array.from({ length: 300 }, (_, i) => addr(0x5000 + i));
    for (const [i, a] of many.entries()) {
      usdc.accounts.set(a, { liq: false, debt: 5n * E6, coll: {} });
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
    assert.equal(c.timing.healthRounds, 1);
    const rows = 6 * (3 + C.MAX_COMET_ASSETS) + 2 * 304;
    for (const n of nodes) {
      assert.equal(n.methods.filter((m) => m === "eth_getBlockByNumber").length, 1, "one head read per provider");
      assert.equal(n.views.filter((v) => v === "userCollateral").length, 0, "no collateral round without a candidate");
      assert.equal(n.stateCalls, Math.ceil(rows / 146), "one eth_call per chunk, no retries");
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

  it("both providers agree on an impossible row (liquidatable, zero debt) or a revert -> inconsistent / unreadable, never a candidate", async () => {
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
    assert.equal(c.status, "OK", c.error);
    const usdc = c.markets.find((x) => x.market === "usdc");
    assert.deepEqual([usdc.inconsistent, usdc.unreadable, usdc.liquidatableCount], [1, 1, 0]);
    assert.deepEqual(c.candidates.map((x) => x.borrower), [LIQW]);
  });

  it("a Comet whose baseToken() is not the verified one (on both providers) is refused alone: COMET_WIRING_CHANGED", async () => {
    const nodes = [node(), node()];
    const { src } = sourceFor({ 1: nodes });
    await src({ nowMs: NOW_MS });
    await src.indexing();
    for (const n of nodes) n.lie = (k, comet, args, v) => (k === "baseToken" && comet === USDC_C ? [PHANTOM] : v);
    const c = (await src({ nowMs: NOW_MS + 500 })).chains[0];
    assert.equal(c.status, "OK");
    assert.equal(c.markets.find((x) => x.market === "usdc").status, "COMET_WIRING_CHANGED");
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
  it("flag default 0 builds nothing; only \"0\"/\"1\"; unknown chain, one provider and bad numbers are refused; Aave URLs are the fallback", () => {
    assert.equal(C.compoundV3DiscoveryConfig({}, { stateDir: tmpDir() }), null);
    assert.equal(C.compoundV3DiscoveryConfig({ KEEPER_COMPOUND_V3_DISCOVERY: "0" }, { stateDir: tmpDir() }), null);
    for (const bad of ["yes", "true", "2", " 1x"]) assert.throws(() => C.compoundV3DiscoveryConfig({ KEEPER_COMPOUND_V3_DISCOVERY: bad }, { stateDir: tmpDir() }), /KEEPER_COMPOUND_V3_DISCOVERY/);
    const f = factoryOf({ 1: [node(), node()], 10: [node(), node()] });
    const real = (u, id) => makeFailoverRpc(u, { expectChainId: id });
    assert.throws(() => C.compoundV3DiscoveryConfig(envFor([10]), { stateDir: tmpDir(), rpcFactory: f }), /no verified Comet for chain 10/);
    assert.throws(() => C.compoundV3DiscoveryConfig(envFor([1, 1]), { stateDir: tmpDir(), rpcFactory: f }), /distinct chain ids/);
    assert.throws(() => C.compoundV3DiscoveryConfig({ ...envFor([1]), KEEPER_COMPOUND_V3_RPC_URLS_1: HOSTS[0] }, { stateDir: tmpDir(), rpcFactory: real }), /must name >= 2 distinct providers/);
    const sameProvider = "https://eth-mainnet.g.alchemy.com/v2/k1,https://eth-us.g.alchemy.com/v2/k2";
    assert.throws(() => C.compoundV3DiscoveryConfig({ ...envFor([1]), KEEPER_COMPOUND_V3_RPC_URLS_1: sameProvider }, { stateDir: tmpDir(), rpcFactory: real }), /must name >= 2 distinct providers/);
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

  it("main refuses (exit 2, before any cycle) a discovery chain without two distinct providers", async () => {
    const dir = tmpDir();
    let err = "";
    const env = { KEEPER_LIVE_ARMED: "0", KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", ...envFor([1]), KEEPER_COMPOUND_V3_RPC_URLS_1: HOSTS[0] };
    const code = await main(["--once", "--state-dir", dir], env, { stdout: { write: () => true }, stderr: { write: (s) => ((err += s), true) } });
    assert.equal(code, 2);
    assert.match(err, /KEEPER_COMPOUND_V3_RPC_URLS_1 \(or KEEPER_AAVE_V3_RPC_URLS_1\) must name >= 2 distinct providers/);
    assert.equal(fs.existsSync(path.join(dir, "keeper_status.json")), false);
  });
});
