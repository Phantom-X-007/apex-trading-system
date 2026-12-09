// W69 (lane-b, stacked on #842): Morpho Blue — refuse USD prices from a reference market an attacker or one depositor
// can shape, and report dead positions (oracle reverts, bad debt nobody can repay, dust below gas) apart from the
// liquidatable ones, never planned. Offline. The Ethereum fixture is real state read at block 26,593,643
// (0xf22cc299…3038) on mainnet.gateway.tenderly.co and rpc.mevblocker.io, identical on both: the self-dealt WETH/USDC
// market 0xddac…1ee6 (~$4.7 T per WETH) and the 3 positions the shadow capture called "liquidatable".
import assert from "node:assert/strict";
import path from "node:path";
import fs from "node:fs";
import { after, describe, it } from "node:test";

import * as S from "../../morpho_blue_liq_scanner.mjs";
import * as I from "../../morpho_borrower_indexer.mjs";
import * as X from "../../morpho_blue_liq_exec.mjs";
import { ABI } from "../../morpho_preliq_watcher.mjs";
import { FN_AGGREGATE3, MULTICALL3_ADDRESS, RpcAnswerError, abiDecode, abiEncode, defineFn, makeFailoverRpc, toQuantity } from "../../rpc_and_safety.mjs";
import { encodeV3Error } from "../../../keepers_evm/executor_v3_encoder.mjs";
import { CHAINLINK_ETH_USD_BASE, CHAINLINK_ETH_USD_MAINNET, DEFAULT_ETH_USD_MAX_AGE_S } from "../../../keepers_evm/keeper_runner.mjs";
import * as F from "./morpho_blue_multi_market_fixture.mjs";

after(F.cleanupTmp);
const A = F.A;
const SCALE = 10n ** 36n;
const FN_LRD = defineFn("latestRoundData()", [], ["uint80", "int256", "uint256", "uint256", "uint80"]);
const FN_TS = defineFn("totalSupply()", [], ["uint256"]);
const SEL = (fn) => fn.selector.toLowerCase();

// ---- real Ethereum state at block 26,593,643 ----
const ETH = 1;
const HEAD = 26_593_643n;
const HASH = "0xf22cc29959f080d1aacc0f380cffd13c826372b6268a2bab22ea9f8186103038";
const TS = 1_796_831_591n;
const BASE_FEE = 5_445_344_576n;
const NOW_MS = Number(TS) * 1000 + 2_000;
const WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2";
const USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48";
const USR = "0x66a1e37c9b0eaddca17d3662d6c05f4decf3e110";
const IRM = "0x870ac11d48b15db9a138cf899d20f13f79ba00bc";
const FEED_ROUND = [129127208515966898659n, 153_120_000_000n, 1_796_831_160n, 1_796_831_171n, 129127208515966898659n]; // $1,531.20
const SUPPLY = new Map([[WETH, 2155627846635389218720653n], [USR, 6085929526436824288269831n], [USDC, 46201687949191841n]]);
const DEC = new Map([[WETH, 18n], [USR, 18n], [USDC, 6n]]);
const YETH_B = "0x6fa5d361ab8165347f636217001e22a7cef09b48";
const USR_B = "0xe47f1968d1b5e49606efca2d6156b8740759cc80";
const SAVETH_B = "0x1cde180fd33935c744623d655696eb3a77e5d891";
const HONEST_B = A(0x7001);
const REVERT_B = A(0x7002);
const REAL = {
  yeth: { id: "0x1f1ca1956b469f17c9b1b4b0290bd00147e23f6c475e7d503eb323839d3643db", params: [WETH, "0x8464f6ecae1ea58ec816c13f964030eab8ec123a", "0xd1da32f5a539f85e38b84e2cf83d0588fbe9991f", IRM, 915_000_000_000_000_000n],
    market: [9086850126604340n, 7828925916607123656155n, 9086850126604340n, 239064014891085992982n, 1794795251n, 0n], price: 946646208325687670000000000000000000n,
    pos: new Map([[YETH_B, [243300000000000000000n, 239064014891085992982n, 363913089488546n]]]) },
  usr: { id: "0x1dca6989b0d2b0a546530b3a739e91402eee2e1536a2d3ded4f5ce589a9cd1c2", params: [USR, "0x8413d2a624a9fa8b6d3ec7b22cf7f62e55d6bc83", "0x1b4a3f92e5fffd1d35a98751c9fe4472483579bb", IRM, 945_000_000_000_000_000n],
    market: [34733170858889037221050887621n, 213755234897411743251061338176482n, 34733170741236745634303150675n, 213755234173169361810464183695567n, 1789483523n, 0n], price: 1143413997606302500000000000000000000n,
    pos: new Map([[USR_B, [213755234897411743251061338176482n, 213755233846986979221893286501566n, 999999851500000000000000000n]]]) },
  saveth: { id: "0x66c19b7c49ce674e964eb917d117d987b693f508f2c1e3f71ac914454ed42e13", params: [WETH, "0xda06ee2dacf9245aa80072a4407debdea0d7e341", "0xa11b7867be57105beff6f16b295b28b08eb808eb", IRM, 945_000_000_000_000_000n],
    market: [130526415504991533n, 7752695810215458435865n, 130526415504991533n, 7705644833443171978729n, 1795492643n, 0n], price: SCALE,
    pos: new Map([[SAVETH_B, [0n, 7705644833443171978729n, 3n]]]) },
  selfDealt: { id: "0xddac43c721a67ea9f19b1c57d2de12039c99f3f271c90123f7d8fc9edb591ee6", params: [USDC, WETH, "0x70e0b687b85a79aa8d936affc8ba6f9a1fb7befe", "0x0000000000000000000000000000000000000000", 915_000_000_000_000_000n],
    market: [101985485783584n, 101985485783584000000n, 101985485783584n, 101985485783584000000n, 1796387147n, 0n], price: 4718265000000000000000000000000000000n, pos: new Map() },
};
// synthetic: an honest WETH/USDC reference (0.2 % above the feed, $50 M borrowed: smaller than the self-dealt one), an
// honest liquidatable WETH-loan position, and a market whose oracle reverts with one open position
const SYN = {
  honestRef: { params: [USDC, WETH, A(0x51), IRM, 860_000_000_000_000_000n], market: [100_000_000n * 10n ** 6n, 0n, 50_000_000n * 10n ** 6n, 50_000_000n * 10n ** 12n, 1796831000n, 0n],
    price: (153_120_000_000n * 10n ** 16n * 10_020n) / 10_000n, pos: new Map() },
  honestLiq: { params: [WETH, A(0x61), A(0x62), IRM, 860_000_000_000_000_000n], market: [200n * 10n ** 18n, 0n, 100n * 10n ** 18n, 100n * 10n ** 24n, 1796831000n, 0n], price: SCALE,
    pos: new Map([[HONEST_B, [0n, 10n * 10n ** 24n, 11n * 10n ** 18n]]]) },
  reverting: { params: [WETH, A(0x71), A(0x72), IRM, 860_000_000_000_000_000n], market: [2n * 10n ** 18n, 0n, 10n ** 18n, 10n ** 24n, 1796831000n, 0n], price: null,
    pos: new Map([[REVERT_B, [0n, 10n ** 24n, 5n]]]) },
};
for (const m of Object.values(SYN)) m.id = S.marketIdOf(m.params);
const CREATED = HEAD - 5_000n;
const BORROW_AT = HEAD - 4_000n;
const word = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
const MC3 = new Map(["getChainId()", "getBlockNumber()", "getCurrentBlockTimestamp()", "getBasefee()"].map((sig) => [defineFn(sig, [], ["uint256"]).selector.toLowerCase(), sig]));

function ethNode(mkts, { feed = FEED_ROUND } = {}) {
  const byId = new Map(mkts.map((m) => [m.id, m]));
  return {
    async call(method, params = []) {
      if (method === "eth_chainId") return toQuantity(1n);
      if (method === "eth_getBlockByNumber") return { number: toQuantity(HEAD), hash: HASH, timestamp: toQuantity(TS), baseFeePerGas: toQuantity(BASE_FEE) };
      if (method === "eth_getLogs") {
        const f = params[0];
        if (f.topics[0] === S.CREATE_MARKET_TOPIC0) return [];
        const m = byId.get(String(f.topics[1]).toLowerCase());
        const [from, to] = [BigInt(f.fromBlock), BigInt(f.toBlock)];
        if (!m || BORROW_AT < from || BORROW_AT > to) return [];
        return [...m.pos.keys()].map((who) => ({ address: S.MORPHO_BLUE_SINGLETON, topics: [I.BORROW_TOPIC0, m.id, word(who), word(A(0x999))], blockNumber: toQuantity(BORROW_AT), data: "0x" }));
      }
      if (method === "eth_call" && String(params[0].to).toLowerCase() === MULTICALL3_ADDRESS) {
        const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
        return abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([target, , cd]) => {
          const t = String(target).toLowerCase();
          const sel = cd.slice(0, 10).toLowerCase();
          const args = `0x${cd.slice(10)}`;
          if (t === MULTICALL3_ADDRESS) {
            const v = MC3.get(sel);
            return [true, abiEncode(["uint256"], [v === "getChainId()" ? 1n : v === "getBlockNumber()" ? HEAD : v === "getBasefee()" ? BASE_FEE : TS])];
          }
          const mid = () => String(abiDecode(["bytes32"], args)[0]).toLowerCase();
          if (t === S.MORPHO_BLUE_SINGLETON && sel === SEL(ABI.market)) return [true, abiEncode(ABI.market.outTypes, byId.get(mid())?.market ?? [0n, 0n, 0n, 0n, 0n, 0n])];
          if (t === S.MORPHO_BLUE_SINGLETON && sel === SEL(ABI.idToMarketParams)) return [true, abiEncode(ABI.idToMarketParams.outTypes, byId.get(mid()).params)];
          if (t === S.MORPHO_BLUE_SINGLETON && sel === SEL(ABI.position)) {
            const [id, who] = abiDecode(["bytes32", "address"], args);
            return [true, abiEncode(ABI.position.outTypes, byId.get(String(id).toLowerCase()).pos.get(String(who).toLowerCase()) ?? [0n, 0n, 0n])];
          }
          if (t === S.USD_FEEDS[ETH][WETH].feed && sel === SEL(FN_LRD)) return feed ? [true, abiEncode(FN_LRD.outTypes, feed)] : [false, "0x"];
          if (t === S.USD_FEEDS[ETH][WETH].feed && sel === SEL(ABI.decimals)) return [true, abiEncode(["uint8"], [8n])];
          const orc = mkts.find((m) => m.params[2] === t);
          if (orc && sel === SEL(ABI.oraclePrice)) return orc.price === null ? [false, "0x"] : [true, abiEncode(["uint256"], [orc.price])];
          if (DEC.has(t) && sel === SEL(ABI.decimals)) return [true, abiEncode(["uint8"], [DEC.get(t)])];
          if (SUPPLY.has(t) && sel === SEL(FN_TS)) return [true, abiEncode(["uint256"], [SUPPLY.get(t)])];
          return [false, "0x"];
        })]);
      }
      throw new Error(`unexpected ${method}`);
    },
  };
}
const HOSTS = ["https://eth.alpha.invalid/k", "https://eth.beta.invalid/k"];
/** Two cycles on Ethereum from a seeded durable market list (the cursor near the pin: no deploy-block backfill). */
async function ethScan(mkts, opts = {}) {
  const dir = F.tmpDir();
  const cfg = { enabled: true, chainId: ETH, rpcUrls: HOSTS, morpho: null, maxHeadLagS: 90, blockTimeMs: 12_000n,
    index: { path: path.join(dir, "morpho_index.json"), maxChunksPerMarket: 8, maxBorrowersPerMarket: 5000 }, ...(opts.cfg ?? {}) };
  const seed = S.createMorphoBlueLiqState();
  seed.cursor = HEAD - 10n;
  for (const m of mkts) seed.markets.set(m.id, { createdBlock: CREATED, params: Object.fromEntries(["loanToken", "collateralToken", "oracle", "irm", "lltv"].map((k, i) => [k, m.params[i]])) });
  fs.writeFileSync(S.marketsFileFor(cfg), S.serializeMarketList(seed, { chainId: ETH, morpho: S.MORPHO_BLUE_SINGLETON }));
  const nodes = HOSTS.map(() => ethNode(mkts, opts));
  const rpc = makeFailoverRpc(HOSTS, { expectChainId: ETH, retries: 0, clientFactory: (u) => nodes[HOSTS.indexOf(u)] });
  const morphoState = {};
  await S.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle: 1, morphoState });
  const second = await S.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle: 2, morphoState });
  return { second, st: morphoState.blueLiq.get(ETH) };
}
const deadOf = (scan, who) => scan.unliquidatable.find((d) => d.borrower === who);
const ALL = [REAL.yeth, REAL.usr, REAL.saveth, REAL.selfDealt, SYN.honestRef, SYN.honestLiq];
const GAS_COST = S.PLANNING_GAS_UNITS_DEFAULT * BASE_FEE;

// ---- a Base provider that also answers the Uniswap venue, the executor and its simulation (as the exec test does) ----
const V = X.UNIV3_VENUES[F.CID];
const EXEC = A(0xe0e0);
const OP = A(0x0b0b);
const MAXU = (1n << 256n) - 1n;
const QUOTE = (tokenIn, amountIn) => (tokenIn === F.COLA ? (amountIn * 999n) / 1000n : tokenIn === F.COLB ? (amountIn * 1_000n * 10n ** 6n * 999n) / (F.E18 * 1000n) : 0n);
const PROFIT = { [F.COLA]: 42_000_000_000_000_000n, [F.COLB]: 85_000_000n };
function execNode({ baseFee = 1n } = {}) {
  return F.node({
    baseFee,
    row: (t, sel, args) => {
      if ((t === V.router || t === V.quoter) && sel === F.SEL(X.FN.factory)) return [true, abiEncode(["address"], [V.factory])];
      if (t === EXEC && sel === F.SEL(X.FN.operator)) return [true, abiEncode(["address"], [OP])];
      if (t === V.quoter && sel === F.SEL(X.FN.quote)) {
        const [tin, , amt, fee] = abiDecode(X.FN.quote.inTypes, args);
        return fee === 500n ? [true, abiEncode(X.FN.quote.outTypes, [QUOTE(String(tin).toLowerCase(), amt), 0n, 1n, 90_000n])] : [false, "0x"];
      }
      return null;
    },
    raw: (method, params, n) => {
      if (method === "eth_estimateGas") return toQuantity(800_000n);
      if (method !== "eth_call" || String(params[0].to).toLowerCase() !== EXEC) return undefined;
      n.simCalls++;
      const col = String(params[0].data).toLowerCase().includes(F.COLA.slice(2)) ? F.COLA : F.COLB;
      throw new RpcAnswerError("execution reverted", 3, encodeV3Error("InsufficientProfit(uint256,uint256)", [PROFIT[col], MAXU]));
    },
  });
}

describe("untrusted USD price sources: the real self-dealt WETH/USDC market (~$4.7 T per WETH) is refused", () => {
  it("fixture fidelity: every real market id hashes its captured params; the feeds are keeper_runner's", () => {
    for (const m of Object.values(REAL)) assert.equal(S.marketIdOf(m.params), m.id);
    assert.equal(S.USD_FEEDS[1][WETH].feed, CHAINLINK_ETH_USD_MAINNET);
    assert.equal(S.USD_FEEDS[8453][F.WETH].feed, CHAINLINK_ETH_USD_BASE);
    assert.equal(S.USD_FEEDS[1][WETH].maxAgeS, BigInt(DEFAULT_ETH_USD_MAX_AGE_S));
  });
  const feedOk = () => new Map([[WETH, { spec: S.USD_FEEDS[1][WETH], check: S.checkUsdFeed({ ok: true, value: FEED_ROUND }, { ok: true, value: [8n] }, S.USD_FEEDS[1][WETH], TS) }]]);
  const dec = new Map([[WETH, 18], [USDC, 6]]);
  const ref = (m) => ({ id: m.id, oracle: m.params[2], price: m.price });
  it("alone (the largest qualifying borrow): WETH is USD_PRICE_UNTRUSTED (REF_OUTSIDE_FEED_BOUND), no usdPx", () => {
    const r = S.resolveUsdPrices({ chainId: 1, refs: new Map([[WETH, [ref(REAL.selfDealt)]]]), feeds: feedOk(), decimals: dec });
    assert.equal(r.usdPx.has(WETH), false);
    assert.deepEqual([r.report[WETH].status, r.report[WETH].reason, r.report[WETH].rejectedRefs], [S.USD_PRICE_UNTRUSTED, "REF_OUTSIDE_FEED_BOUND", [REAL.selfDealt.id]]);
    assert.equal(r.usdPx.get(USDC), SCALE); // the stable numeraire is unaffected
  });
  it("next to an honest market: the honest one prices WETH (CHAINLINK_BOUND), though the self-dealt one borrows twice as much", () => {
    const r = S.resolveUsdPrices({ chainId: 1, refs: new Map([[WETH, [ref(REAL.selfDealt), ref(SYN.honestRef)]]]), feeds: feedOk(), decimals: dec });
    assert.equal(r.usdPx.get(WETH), SYN.honestRef.price);
    assert.deepEqual([r.report[WETH].trust, r.report[WETH].refMarket, r.report[WETH].rejectedRefs], [S.TRUST.CHAINLINK_BOUND, SYN.honestRef.id, [REAL.selfDealt.id]]);
  });
  it("the bound is an exact integer ratio (+-5 %); a feed token never falls back to market-vs-market agreement", () => {
    const feedPx = 153_120_000_000n * 10n ** 16n; // $1,531.20 per WETH as micro-USD per wei x 1e36
    const at = (num) => S.resolveUsdPrices({ chainId: 1, refs: new Map([[WETH, [{ id: "0x01", oracle: A(1), price: (feedPx * num) / 10_000n }]]]), feeds: feedOk(), decimals: dec }).report[WETH].status;
    assert.deepEqual([at(10_500n), at(10_501n), at(9_524n), at(9_523n)], ["TRUSTED", S.USD_PRICE_UNTRUSTED, "TRUSTED", S.USD_PRICE_UNTRUSTED]);
    assert.equal(S.withinRatio(10_500n, 10_000n), true);
    assert.equal(S.withinRatio(10_501n, 10_000n), false);
    const spec = S.USD_FEEDS[1][WETH];
    const two = [ref(SYN.honestRef), { ...ref(SYN.honestRef), id: "0x02", oracle: A(2) }];
    for (const [rd, d, why] of [
      [{ ok: false }, { ok: true, value: [8n] }, "FEED_REVERTED"],
      [{ ok: true, value: FEED_ROUND }, { ok: true, value: [18n] }, "FEED_DECIMALS_CHANGED"],
      [{ ok: true, value: [1n, 0n, 0n, TS, 1n] }, { ok: true, value: [8n] }, "FEED_NON_POSITIVE"],
      [{ ok: true, value: [2n, 1n, 0n, TS, 1n] }, { ok: true, value: [8n] }, "FEED_INCOMPLETE_ROUND"],
      [{ ok: true, value: [1n, 1n, 0n, TS + 1n, 1n] }, { ok: true, value: [8n] }, "FEED_BAD_TIMESTAMP"],
      [{ ok: true, value: [1n, 1n, 0n, TS - spec.maxAgeS - 1n, 1n] }, { ok: true, value: [8n] }, "FEED_STALE"],
    ]) {
      const r = S.resolveUsdPrices({ chainId: 1, refs: new Map([[WETH, two]]), feeds: new Map([[WETH, { spec, check: S.checkUsdFeed(rd, d, spec, TS) }]]), decimals: dec });
      assert.deepEqual([r.report[WETH].status, r.report[WETH].reason, r.usdPx.has(WETH)], [S.USD_PRICE_UNTRUSTED, why, false], why);
    }
    assert.equal(S.checkUsdFeed({ ok: true, value: [1n, 1n, 0n, TS - spec.maxAgeS, 1n] }, { ok: true, value: [8n] }, spec, TS).ok, true);
  });
  it("no feed: >= 2 distinct oracles and EVERY qualifying market within the bound (CROSS_MARKET, ranking only), else refused", () => {
    const T = A(0xabc);
    const d = new Map([[USDC, 6]]);
    const r1 = (price, o, id) => ({ id, oracle: A(o), price });
    const res = (refs) => S.resolveUsdPrices({ chainId: 1, refs: new Map([[T, refs]]), decimals: d });
    assert.equal(res([r1(100n, 1, "0x1")]).report[T].reason, "SINGLE_REFERENCE");
    assert.equal(res([r1(100n, 1, "0x1"), r1(100n, 1, "0x2")]).report[T].reason, "SINGLE_REFERENCE"); // one oracle, two markets
    const good = res([r1(101n * 10n ** 30n, 1, "0x1"), r1(100n * 10n ** 30n, 2, "0x2")]);
    assert.deepEqual([good.report[T].trust, good.usdPx.get(T)], [S.TRUST.CROSS_MARKET, 101n * 10n ** 30n]);
    // one hostile market makes the price refused, never wrong
    assert.equal(res([r1(10n ** 45n, 3, "0x0"), r1(101n * 10n ** 30n, 1, "0x1"), r1(100n * 10n ** 30n, 2, "0x2")]).report[T].reason, "REFS_DISAGREE");
    assert.equal(res([r1(null, 3, "0x0"), r1(101n, 1, "0x1"), r1(100n, 2, "0x2")]).report[T].reason, "REF_ORACLE_UNREADABLE");
    // CROSS_MARKET ranks only: it never converts a profit to wei (an attacker can make all of a token's markets agree)
    const st = S.createMorphoBlueLiqState();
    Object.assign(st, { usdPx: new Map([[T, 5n * SCALE], [WETH, 2n * SCALE]]), usdTrust: new Map([[T, S.TRUST.CROSS_MARKET], [WETH, S.TRUST.CHAINLINK_BOUND]]) });
    assert.equal(S.toWeiOf(st, 1, T)(10n), null);
    st.usdTrust.set(T, S.TRUST.CHAINLINK_BOUND);
    assert.equal(S.toWeiOf(st, 1, T)(10n), 25n);
  });
});

describe("Ethereum scan on the real positions: dead / dust / bad debt are not liquidatable, not planned", () => {
  it("yETH/WETH and savETH/WETH are DUST_BELOW_GAS, BONDUSD/USR is BAD_DEBT_UNREPAYABLE; the honest one is the only candidate", async () => {
    const { second, st } = await ethScan(ALL);
    assert.equal(second.status, "OK", JSON.stringify(second.summary.markets, (_k, v) => (typeof v === "bigint" ? String(v) : v)));
    assert.deepEqual(second.candidates.map((c) => c.borrower), [HONEST_B]);
    assert.equal(second.summary.candidates, 1);
    assert.deepEqual(second.summary.unliquidatable.byReason, { BAD_DEBT_UNREPAYABLE: 1, DUST_BELOW_GAS: 2 });
    assert.deepEqual([second.summary.unliquidatable.gasUnits, second.summary.unliquidatable.gasSource, second.summary.unliquidatable.gasCostWei], [600_000n, "PLANNING_BOUND", GAS_COST]);
    const y = deadOf(second, YETH_B);
    // 0.000364 yETH seized for ~0.000344 WETH (~$0.53) against ~0.00327 ETH of gas at the real 5.45 gwei base fee
    assert.deepEqual([y.reason, y.plan.mode, y.plan.seizedAssets, y.seizedValueWei, y.gasCostWei], [S.UNLIQUIDATABLE.DUST_BELOW_GAS, "SEIZE_ALL_COLLATERAL", 363913089488546n, y.plan.seizedValueLoanAssets, GAS_COST]);
    assert.ok(y.seizedValueWei > 340_000_000_000_000n && y.seizedValueWei < GAS_COST);
    const sv = deadOf(second, SAVETH_B);
    assert.deepEqual([sv.reason, sv.plan.seizedAssets, sv.seizedValueWei], [S.UNLIQUIDATABLE.DUST_BELOW_GAS, 3n, 3n]);
    const u = deadOf(second, USR_B);
    assert.equal(u.reason, S.UNLIQUIDATABLE.BAD_DEBT_UNREPAYABLE);
    assert.equal(u.loanTotalSupply, SUPPLY.get(USR));
    assert.ok(u.borrowedAssets > 34_700_000_000n * 10n ** 18n && u.borrowedAssets > 5_000n * u.loanTotalSupply, "34.7 B USR owed vs a 6.09 M supply");
    for (const d of second.unliquidatable) assert.deepEqual([d.executable, d.broadcast], [false, false]);
    for (const m of [REAL.yeth, REAL.usr, REAL.saveth]) assert.deepEqual([second.summary.markets[m.id].liquidatable, second.summary.markets[m.id].unliquidatable], [0, 1]);
    // WETH is priced by the honest market inside the Chainlink bound; the self-dealt one is rejected and named
    assert.equal(st.usdPx.get(WETH), SYN.honestRef.price);
    assert.equal(second.summary.usdReferences[WETH], SYN.honestRef.id);
    assert.deepEqual(second.summary.usdPricing[WETH].rejectedRefs, [REAL.selfDealt.id]);
    const h = second.candidates[0];
    assert.equal(h.usdPrice, "TRUSTED");
    assert.equal(h.valueUsdMicro, (h.plan.seizedValueLoanAssets * SYN.honestRef.price) / SCALE); // ~10.4 WETH at ~$1,534
    assert.ok(h.valueUsdMicro < 20_000n * 10n ** 6n, "an honest ~10 WETH position is worth ~$16 k, never billions");
  });
  it("without an honest reference WETH is USD_PRICE_UNTRUSTED: ranked by raw size with the flag; dust still found (WETH is 1:1 wei)", async () => {
    const { second, st } = await ethScan(ALL.filter((m) => m !== SYN.honestRef));
    assert.equal(st.usdPx.has(WETH), false);
    assert.deepEqual([second.summary.usdPricing[WETH].status, second.summary.usdPricing[WETH].reason], [S.USD_PRICE_UNTRUSTED, "REF_OUTSIDE_FEED_BOUND"]);
    assert.equal(second.summary.usdReferences[WETH], undefined);
    const h = second.candidates[0];
    assert.deepEqual([h.borrower, h.usdPrice, h.valueUsdMicro, h.incentiveUsdMicro], [HONEST_B, S.USD_PRICE_UNTRUSTED, null, null]);
    assert.deepEqual(second.summary.unliquidatable.byReason, { BAD_DEBT_UNREPAYABLE: 1, DUST_BELOW_GAS: 2 });
  });
  it("an oracle that reverts: its open position is ORACLE_REVERTED (never a candidate); the market status and DEGRADED stay fail-closed", async () => {
    const { second } = await ethScan([...ALL, SYN.reverting]);
    assert.equal(second.status, "DEGRADED");
    assert.deepEqual(second.summary.markets[SYN.reverting.id], { status: "ORACLE_REVERTED", borrowers: 1, unliquidatable: 1 });
    const d = deadOf(second, REVERT_B);
    assert.deepEqual([d.reason, d.borrowedAssets, d.collateral], [S.UNLIQUIDATABLE.ORACLE_REVERTED, 10n ** 18n, 5n]);
    assert.equal(second.candidates.some((c) => c.borrower === REVERT_B), false);
    assert.deepEqual(second.unliquidatable.map((x) => x.reason), ["BAD_DEBT_UNREPAYABLE", "DUST_BELOW_GAS", "DUST_BELOW_GAS", "ORACLE_REVERTED"]);
  });
  it("a stale Chainlink round refuses the WETH price even beside the honest market (no fallback)", async () => {
    const { second, st } = await ethScan(ALL, { feed: [1n, 153_120_000_000n, 0n, TS - 3_901n, 1n] });
    assert.equal(st.usdPx.has(WETH), false);
    assert.equal(second.summary.usdPricing[WETH].reason, "FEED_STALE");
  });
});

describe("Base exec fixture: honest positions are still counted and planned; dust is never planned", () => {
  it("honest: both stay candidates, both SIMULATED_READY, nothing unliquidatable; the next cycle's dust gas is the last simulated", async () => {
    const nodes = [execNode(), execNode()];
    const cfg = F.cfgFor({ blueLiqExec: { executor: EXEC, maxExec: 8 } });
    const { second, st, cfg: c2 } = await F.twoCycles(nodes, cfg);
    assert.deepEqual(second.candidates.map((c) => [c.borrower, c.execution.status]), [[F.BW, "SIMULATED_READY"], [F.BU, "SIMULATED_READY"]]);
    assert.deepEqual([second.unliquidatable, second.summary.unliquidatable.total, second.summary.markets[F.MKTS[1].id].liquidatable], [[], 0, 1]);
    assert.equal(st.lastSimGas, 800_000n);
    const third = await S.scanMorphoBlueLiq({ cfg: c2, rpc: F.rpcOver(nodes), nowMs: F.NOW_MS, cycle: 3, morphoState: { blueLiq: new Map([[F.CID, st]]) } });
    assert.deepEqual([third.summary.unliquidatable.gasSource, third.summary.unliquidatable.gasUnits], ["LAST_SIMULATED", 800_000n]);
  });
  it("seized value below gas x base fee: DUST_BELOW_GAS, no candidate, 0 quotes simulated", async () => {
    const fee = 2n * 10n ** 12n; // 600k x 2e12 = 1.2 ETH > ~1.04 WETH seized (BW) and ~0.70 ETH of USDC seized (BU)
    const nodes = [execNode({ baseFee: fee }), execNode({ baseFee: fee })];
    const { second } = await F.twoCycles(nodes, F.cfgFor({ blueLiqExec: { executor: EXEC, maxExec: 8 } }));
    assert.deepEqual(second.candidates, []);
    assert.deepEqual(second.unliquidatable.map((d) => [d.borrower, d.reason]).sort(), [[F.BW, "DUST_BELOW_GAS"], [F.BU, "DUST_BELOW_GAS"]].sort());
    assert.equal(nodes[0].simCalls + nodes[1].simCalls, 0);
    assert.equal(second.summary.execution, undefined);
  });
  it("feed far from the reference market: WETH untrusted, so a USDC profit is never converted to wei (PROFIT_UNPRICED)", async () => {
    F.FEED_ANSWER.value = 1_000n * 10n ** 8n; // the $3,000 reference is now 3x the feed: outside the bound
    try {
      const nodes = [execNode(), execNode()];
      const { second } = await F.twoCycles(nodes, F.cfgFor({ blueLiqExec: { executor: EXEC, maxExec: 8 } }));
      assert.equal(second.summary.usdPricing[F.WETH].reason, "REF_OUTSIDE_FEED_BOUND");
      assert.deepEqual(second.candidates.map((c) => [c.borrower, c.usdPrice]), [[F.BU, "TRUSTED"], [F.BW, S.USD_PRICE_UNTRUSTED]]);
      assert.equal(F.cand(second, F.BU).execution.status, "PROFIT_UNPRICED");
      assert.equal(F.cand(second, F.BW).execution.status, "SIMULATED_READY"); // a WETH profit is wei 1:1
    } finally {
      F.FEED_ANSWER.value = 3_000n * 10n ** 8n;
    }
  });
});
