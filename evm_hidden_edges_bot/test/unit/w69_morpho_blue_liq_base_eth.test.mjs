// W69 (lane-b): Morpho Blue standard-liquidation discovery + sizing on Base (8453) and Ethereum (1). Read-only and
// disarmed: candidates land in keeper_status.json only. Offline mocks; every fixture market id is hashed from its params.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as S from "../../morpho_blue_liq_scanner.mjs";
import * as I from "../../morpho_borrower_indexer.mjs";
import * as R from "../../hidden_edges_runner.mjs";
import { ABI } from "../../morpho_preliq_watcher.mjs";
import { FN_AGGREGATE3, MULTICALL3_ADDRESS, WAD, abiDecode, abiEncode, createCircuitBreaker, defineFn, makeFailoverRpc, toQuantity } from "../../rpc_and_safety.mjs";

const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const word = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
const MORPHO = S.MORPHO_BLUE_SINGLETON;
const SCALE = 10n ** 36n;
const NOW_MS = 1_800_000_000_000;
const S0 = S.MORPHO_BLUE_LIQ_CHAINS[8453].deployBlock + 100n;
const HEAD = S0 + 999n;
const tsOf = (n) => 1_800_000_000n - (HEAD - n) * 2n;
const HOSTS = ["https://rpc.alpha.invalid/k", "https://rpc.beta.invalid/k", "https://rpc.gamma.invalid/k"];

const PARAMS = [A(0x10), A(0x11), A(0x12), A(0x13), 860_000_000_000_000_000n]; // loan, collateral, oracle, irm, lltv 86 %
const MKT = S.marketIdOf(PARAMS);
const LIQ = A(0x1001); // underwater: liquidatable
const SAFE = A(0x1002);
const PHANTOM = A(0xdead);
const PRICE = 2n * SCALE; // 1 collateral unit = 2 loan units
// market(): tsa, tss, tba, tbs, lastUpdate, fee; tba / tbs at the virtual-share ratio (1 asset : 1e6 shares)
const MARKET = [2_000_000n, 2_000_000n * 10n ** 6n, 1_000_000n, 1_000_000n * 10n ** 6n, 1_799_999_000n, 0n];
const POS = new Map([[LIQ, [0n, 200_000n * 10n ** 6n, 100_000n]], [SAFE, [0n, 100_000n * 10n ** 6n, 100_000n]]]);
const CREATED = S0 + 5n;
const createLog = (block, data = abiEncode(["address", "address", "address", "address", "uint256"], PARAMS), id = MKT) => ({ address: MORPHO, topics: [S.CREATE_MARKET_TOPIC0, id], data, blockNumber: toQuantity(block) });
const borrowLog = (who, block) => ({ address: MORPHO, topics: [I.BORROW_TOPIC0, MKT, word(who), word(A(0x999))], blockNumber: toQuantity(block), data: "0x" });
const BORROWS = [[LIQ, S0 + 50n], [SAFE, S0 + 60n]];

const SEL = (fn) => fn.selector.toLowerCase();
const MC3 = new Map(["getChainId()", "getBlockNumber()", "getCurrentBlockTimestamp()", "getBasefee()"].map((sig) => [defineFn(sig, [], ["uint256"]).selector.toLowerCase(), sig]));
const SENDS = [];
const FN_TOTAL_SUPPLY = defineFn("totalSupply()", [], ["uint256"]);

/** One provider. `lie` rewrites its logs; `state` overrides its pinned contract answers; `unpinned` = it has no pinned block. */
function node({ lie = null, state = {}, unpinned = false, headTs = null, chainId = 8453 } = {}) {
  const hashAt = (b) => `0x${b.toString(16).padStart(62, "0")}00`;
  const n = {
    calls: 0,
    async call(method, params = []) {
      n.calls++;
      if (/send|sign/i.test(method)) SENDS.push(method);
      if (method === "eth_chainId") return toQuantity(BigInt(chainId));
      if (method === "eth_getBlockByNumber") return { number: toQuantity(HEAD), hash: hashAt(HEAD), timestamp: toQuantity(headTs ?? tsOf(HEAD)), baseFeePerGas: "0x1" };
      if (method === "eth_getLogs") {
        const f = params[0];
        const [from, to] = [BigInt(f.fromBlock), BigInt(f.toBlock)];
        const inR = ([, b]) => b >= from && b <= to;
        const logs = f.topics[0] === S.CREATE_MARKET_TOPIC0 ? [[null, CREATED]].filter(inR).map(([, b]) => createLog(b)) : BORROWS.filter(inR).map(([w, b]) => borrowLog(w, b));
        return lie ? lie(logs, f) : logs;
      }
      if (method === "eth_call") {
        if (unpinned) throw new Error("header not found");
        const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
        return abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([target, , cd]) => {
          const t = String(target).toLowerCase();
          const sel = cd.slice(0, 10).toLowerCase();
          if (t === MULTICALL3_ADDRESS) {
            const v = MC3.get(sel);
            return [true, abiEncode(["uint256"], [v === "getChainId()" ? BigInt(chainId) : v === "getBlockNumber()" ? HEAD : v === "getBasefee()" ? 1n : tsOf(HEAD)])];
          }
          if (t === MORPHO && sel === SEL(ABI.market)) return [true, abiEncode(ABI.market.outTypes, state.market ?? MARKET)];
          if (t === MORPHO && sel === SEL(ABI.idToMarketParams)) return [true, abiEncode(ABI.idToMarketParams.outTypes, state.params ?? PARAMS)];
          if (t === MORPHO && sel === SEL(ABI.position)) {
            const [, who] = abiDecode(["bytes32", "address"], `0x${cd.slice(10)}`);
            return [true, abiEncode(ABI.position.outTypes, POS.get(String(who).toLowerCase()) ?? [0n, 0n, 0n])];
          }
          if (t === PARAMS[2] && sel === SEL(ABI.oraclePrice)) return state.oracleRevert ? [false, "0x"] : [true, abiEncode(["uint256"], [state.price ?? PRICE])];
          if (t === PARAMS[0] && sel === SEL(ABI.decimals)) return [true, abiEncode(["uint8"], [6n])];
          // the loan token's totalSupply() (#874 round 2: an unreadable supply refuses the row, LOAN_SUPPLY_UNREADABLE)
          if (t === PARAMS[0] && sel === SEL(FN_TOTAL_SUPPLY)) return state.supplyRevert ? [false, "0x"] : [true, abiEncode(["uint256"], [10n ** 15n])];
          return [false, "0x"];
        })]);
      }
      throw new Error(`unexpected ${method}`);
    },
  };
  return n;
}
const rpcOver = (nodes, chainId = 8453) => makeFailoverRpc(HOSTS.slice(0, nodes.length), { expectChainId: chainId, retries: 0, clientFactory: (u) => nodes[HOSTS.indexOf(u)] });

const tmpDirs = [];
const tmpIndex = () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "w69-blueliq-"));
  tmpDirs.push(d);
  return path.join(d, "morpho_index.json");
};
after(() => {
  for (const d of tmpDirs) fs.rmSync(d, { recursive: true, force: true });
});
const cfgFor = (chainId = 8453) => ({
  enabled: true, chainId, rpcUrls: HOSTS, morpho: null, maxHeadLagS: 90, blockTimeMs: chainId === 8453 ? 2000n : 12000n,
  index: { path: tmpIndex(), maxChunksPerMarket: 8, maxBorrowersPerMarket: 5000 },
});
/** Two cycles: the first finds the market and reads its totals, the second indexes and health-checks its borrowers. */
async function twoCycles(nodes, { cfg = cfgFor(), nowMs = NOW_MS } = {}) {
  const rpc = rpcOver(nodes);
  const morphoState = {};
  const first = await S.scanMorphoBlueLiq({ cfg, rpc, nowMs, cycle: 1, morphoState });
  const second = await S.scanMorphoBlueLiq({ cfg, rpc, nowMs, cycle: 2, morphoState });
  return { first, second, st: morphoState.blueLiq.get(cfg.chainId) };
}

// Independent restatement of morpho-blue src/Morpho.sol (liquidate, _isHealthy) + SharesMathLib + ConstantsLib.
const ref = (() => {
  const up = (x, y, d) => (x * y + (d - 1n)) / d;
  const down = (x, y, d) => (x * y) / d;
  const toAssetsUp = (s, a, t) => up(s, a + 1n, t + 1_000_000n);
  const toAssetsDown = (s, a, t) => down(s, a + 1n, t + 1_000_000n);
  const toSharesUp = (x, a, t) => up(x, t + 1_000_000n, a + 1n);
  const lif = (lltv) => {
    const v = down(WAD, WAD, WAD - down(300_000_000_000_000_000n, WAD - lltv, WAD));
    return v < 1_150_000_000_000_000_000n ? v : 1_150_000_000_000_000_000n;
  };
  const healthy = ({ collateral, borrowShares, totalBorrowAssets: a, totalBorrowShares: t, price, lltv }) => down(down(collateral, price, SCALE), lltv, WAD) >= toAssetsUp(borrowShares, a, t);
  const seizedFor = (repaidShares, { totalBorrowAssets: a, totalBorrowShares: t, price, lltv }) => down(down(toAssetsDown(repaidShares, a, t), lif(lltv), WAD), SCALE, price);
  const repaidFor = (seized, { totalBorrowAssets: a, totalBorrowShares: t, price, lltv }) => toSharesUp(up(up(seized, price, SCALE), WAD, lif(lltv)), a, t);
  return { lif, healthy, seizedFor, repaidFor, toAssetsUp };
})();

describe("W69 Morpho Blue Base/Ethereum: constants are the verified ones", () => {
  it("singleton, chains and deploy blocks; CreateMarket topic; real market ids hash from their on-chain params", () => {
    assert.equal(MORPHO, "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb");
    assert.deepEqual(Object.keys(S.MORPHO_BLUE_LIQ_CHAINS).sort(), ["1", "8453"]);
    assert.equal(S.MORPHO_BLUE_LIQ_CHAINS[1].deployBlock, 18_883_124n);
    assert.equal(S.MORPHO_BLUE_LIQ_CHAINS[8453].deployBlock, 13_977_148n);
    assert.equal(S.CREATE_MARKET_TOPIC0, "0xac4b2400f169220b0c0afdde7a0b32e775ba727ea1cb30b35f935cdaab8683ac");
    // params read at a pinned block 2026-12-09 (idToMarketParams on 2 providers): Base USDC/cbBTC 86 %, Ethereum USDC/wstETH 86 %
    const lltv = 860_000_000_000_000_000n;
    assert.equal(S.marketIdOf(["0x833589fcd6edb6e08f4c7c32d4f71b54bda02913", "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf", "0x663becd10dae6c4a3dcd89f1d76c1174199639b9", "0x46415998764c29ab2a25cbea6254146d50d22687", lltv]), "0x9103c3b4e834476c9a62ea009ba2c884ee42e94e6e314a26f04d312434191836");
    assert.equal(S.marketIdOf(["0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0", "0x48f7e36eb6b826b2df4b2e630b62cd25e89e40e2", "0x870ac11d48b15db9a138cf899d20f13f79ba00bc", lltv]), "0xb323495f7e4148be5643a4ea4a8221eef163e4bccfdedc2a6f4696baacbc86cc");
  });
  it("is enabled only for chain 1 / 8453 with RPC URLs and the index path", () => {
    assert.equal(S.morphoBlueLiqEnabled(cfgFor(8453)), true);
    assert.equal(S.morphoBlueLiqEnabled(cfgFor(1)), true);
    assert.equal(S.morphoBlueLiqEnabled({ ...cfgFor(), chainId: 999 }), false);
    assert.equal(S.morphoBlueLiqEnabled({ ...cfgFor(), index: null }), false);
    assert.equal(S.morphoBlueLiqEnabled({ ...cfgFor(), enabled: false }), false);
  });
});

describe("W69 Morpho Blue math: LIF, HF boundary, virtual shares, liquidate() sizing", () => {
  it("LIF = min(1.15, 1/(1 - 0.3 (1 - LLTV))) with Morpho's rounding, at Morpho's enabled LLTVs", () => {
    const want = { 980: 1_006_036_217_303_822_937n, 965: 1_010_611_419_909_044_972n, 945: 1_016_776_817_488_561_260n, 915: 1_026_167_265_264_238_070n, 860: 1_043_841_336_116_910_229n, 770: 1_074_113_856_068_743_286n, 625: 1_126_760_563_380_281_690n, 385: 1_150_000_000_000_000_000n, 0: 1_150_000_000_000_000_000n };
    for (const [milli, lif] of Object.entries(want)) {
      const lltv = BigInt(milli) * 10n ** 15n;
      assert.equal(ref.lif(lltv), lif, `ref ${milli}`);
      const plan = S.sizeMorphoBlueLiquidation({ collateral: 10n ** 18n, borrowShares: 10n ** 24n, totalBorrowAssets: 10n ** 18n, totalBorrowShares: 10n ** 24n, price: SCALE, lltv });
      assert.equal(plan.liquidationIncentiveFactorWad, lif, `scanner ${milli}`);
    }
  });
  it("HF boundary is exact: maxBorrow == borrowed is healthy, one more asset of debt is liquidatable", () => {
    const base = { collateral: 1_000_000n, totalBorrowAssets: 1_000_000n, totalBorrowShares: 10n ** 12n, price: SCALE, lltv: 860_000_000_000_000_000n };
    // borrowed(shares) = ceil(shares * (tba + 1) / (tbs + 1e6)) = ceil(shares / 1e6); maxBorrow = 860_000
    const atLimit = S.morphoBlueHealth({ ...base, borrowShares: 860_000n * 10n ** 6n });
    assert.equal(atLimit.borrowed, 860_000n);
    assert.equal(atLimit.maxBorrow, 860_000n);
    assert.equal(atLimit.liquidatable, false);
    assert.equal(atLimit.hfWad, WAD);
    const over = S.morphoBlueHealth({ ...base, borrowShares: 860_000n * 10n ** 6n + 1n }); // one share rounds up to one more asset
    assert.equal(over.borrowed, 860_001n);
    assert.equal(over.liquidatable, true);
    assert.equal(ref.healthy({ ...base, borrowShares: 860_000n * 10n ** 6n + 1n }), false);
    assert.equal(S.morphoBlueHealth({ ...base, borrowShares: 0n, collateral: 0n }).liquidatable, false);
  });
  it("virtual shares: assets = shares * (tba + 1) / (tbs + 1e6), never shares * tba / tbs", () => {
    // a young market: 5 assets over 1e6 shares. Naive shares*tba/tbs says 5; Morpho rounds ceil(1e6 * 6 / 2e6) = 3
    const h = S.morphoBlueHealth({ collateral: 4n, borrowShares: 10n ** 6n, totalBorrowAssets: 5n, totalBorrowShares: 10n ** 6n, price: SCALE, lltv: WAD - 1n });
    assert.equal(h.borrowed, 3n);
    assert.equal(h.borrowed, ref.toAssetsUp(10n ** 6n, 5n, 10n ** 6n));
    assert.equal(h.liquidatable, false); // naive math would flag it (5 > 3)
  });
  it("property: every sized plan is what liquidate() computes, and never underflows shares or collateral", () => {
    let x = 0x2545f4914f6cdd1dn;
    const rnd = (bits) => {
      x ^= (x << 13n) & ((1n << 64n) - 1n);
      x ^= x >> 7n;
      x ^= (x << 17n) & ((1n << 64n) - 1n);
      return x % (1n << BigInt(bits));
    };
    let sized = 0;
    const modes = new Set();
    for (let k = 0; k < 600; k++) {
      const tba = rnd(40) + 1n;
      const collateral = rnd(40) + 1n;
      const borrowShares = rnd(46) + 1n;
      // collateral worth 0.5x..1.5x the debt, so both liquidate() branches are reached
      const price = (borrowShares * SCALE * (500n + (rnd(20) % 1000n))) / (1000n * collateral * 10n ** 6n) + 1n;
      const pos = {
        totalBorrowAssets: tba, totalBorrowShares: tba * 10n ** 6n + rnd(30), borrowShares, collateral, price,
        lltv: [385n, 625n, 770n, 860n, 915n, 945n, 965n, 980n][k % 8] * 10n ** 15n,
      };
      const p = S.sizeMorphoBlueLiquidation(pos);
      if (p.status === "ROUNDING_EDGE") continue;
      assert.equal(p.status, "SIZED");
      sized++;
      modes.add(p.mode);
      assert.ok(p.repaidShares <= pos.borrowShares && p.seizedAssets <= pos.collateral);
      if (p.mode === "REPAY_ALL_SHARES") {
        assert.deepEqual(p.liquidateArgs, { seizedAssets: 0n, repaidShares: pos.borrowShares });
        assert.equal(p.seizedAssets, ref.seizedFor(pos.borrowShares, pos));
        assert.equal(p.badDebtShares, 0n);
      } else {
        assert.deepEqual(p.liquidateArgs, { seizedAssets: pos.collateral, repaidShares: 0n });
        assert.equal(p.repaidShares, ref.repaidFor(pos.collateral, pos));
        assert.equal(p.badDebtShares, pos.borrowShares - p.repaidShares);
      }
    }
    assert.ok(sized > 500);
    assert.deepEqual([...modes].sort(), ["REPAY_ALL_SHARES", "SEIZE_ALL_COLLATERAL"]);
  });
});

describe("W69 Morpho Blue: CreateMarket logs are bound to their market id", () => {
  const span = { morpho: MORPHO, fromBlock: S0, toBlock: HEAD };
  it("parses a real-shaped log and refuses a forged id, a foreign emitter, a bad lltv and an out-of-range block", () => {
    const ok = S.parseCreateMarketLog(createLog(CREATED), span);
    assert.equal(ok.marketId, MKT);
    assert.equal(ok.params.oracle, PARAMS[2]);
    assert.equal(ok.blockNumber, CREATED);
    assert.equal(S.parseCreateMarketLog({ ...createLog(CREATED), removed: true }, span), null);
    const code = (l) => assert.throws(() => S.parseCreateMarketLog(l, span), (e) => e.code === "RPC_MALFORMED");
    code(createLog(CREATED, undefined, `0x${"77".repeat(32)}`)); // a forged id: does not hash the params it claims
    code({ ...createLog(CREATED), address: A(0xbad) });
    const badLltv = [...PARAMS.slice(0, 4), WAD];
    code(createLog(CREATED, abiEncode(["address", "address", "address", "address", "uint256"], badLltv), S.marketIdOf(badLltv)));
    code(createLog(HEAD + 1n));
  });
});

describe("W69 Morpho Blue scan: discovery, index, one health round, fail closed", () => {
  it("finds the market, indexes its borrowers and sizes the underwater one; nothing is executable or sent", async () => {
    SENDS.length = 0;
    const nodes = [node(), node(), node()];
    const { first, second, st } = await twoCycles(nodes);
    // r2: the market this read found borrowing is indexed next cycle, so cycle 1 is not complete through the pin
    assert.equal(first.status, "BACKFILL_IN_PROGRESS");
    assert.equal(first.summary.coverage.pendingMarkets, 1);
    assert.equal(first.summary.discovery.status, "OK");
    assert.equal(first.summary.discovery.newMarkets, 1);
    assert.equal(st.markets.get(MKT).createdBlock, CREATED);
    assert.equal(st.totals.get(MKT), MARKET[2]);
    assert.equal(second.status, "OK", JSON.stringify(second.summary, (_k, v) => (typeof v === "bigint" ? String(v) : v)));
    assert.equal(second.summary.markets[MKT].open, 2);
    assert.equal(second.candidates.length, 1);
    const c = second.candidates[0];
    assert.equal(c.borrower, LIQ);
    assert.equal(c.executable, false);
    assert.equal(c.broadcast, false);
    assert.equal(c.pricedAtBlock, HEAD);
    // borrowed = 200_000; maxBorrow = 100_000 * 2 * 0.86 = 172_000 -> liquidatable; 200_000 * 1.0438 / 2 > 100_000: seize all
    assert.equal(c.borrowedAssets, 200_000n);
    assert.equal(c.maxBorrowAssets, 172_000n);
    assert.equal(c.plan.mode, "SEIZE_ALL_COLLATERAL");
    assert.equal(c.plan.seizedAssets, 100_000n);
    assert.ok(c.plan.badDebtShares > 0n);
    assert.equal(c.plan.repaidShares, ref.repaidFor(100_000n, { totalBorrowAssets: MARKET[2], totalBorrowShares: MARKET[3], price: PRICE, lltv: PARAMS[4] }));
    assert.ok(c.plan.incentiveLoanAssets > 0n);
    assert.equal(second.summary.liveBroadcastCapable, false);
    // market + params + oracle + 2 positions (loan decimals cached) + the pinned ETH/USD feed's latestRoundData and
    // decimals + WETH decimals (not a loan token here, so never cached) + the loan token's totalSupply
    assert.equal(second.summary.healthRound.calls, 9);
    assert.deepEqual(SENDS, []);
  });

  for (const [what, lie] of [
    ["omits", (logs, f) => (f.topics[0] === I.BORROW_TOPIC0 ? logs.filter((l) => l.topics[2] !== word(LIQ)) : logs)],
    ["forges", (logs, f) => (f.topics[0] === I.BORROW_TOPIC0 ? [...logs, borrowLog(PHANTOM, S0 + 70n)] : logs)],
  ]) {
    it(`a provider that ${what} a Borrow log stalls the index (DISCOVERY_BEHIND); its word never adds or hides a borrower`, async () => {
      const { second } = await twoCycles([node(), node({ lie })]);
      assert.equal(second.status, "DEGRADED");
      assert.equal(second.summary.index[MKT].status, "DISCOVERY_BEHIND");
      assert.equal(second.summary.index[MKT].borrowers, 0);
      assert.equal(second.candidates.length, 0);
    });
  }
  for (const [what, lie] of [
    ["omits", (logs, f) => (f.topics[0] === S.CREATE_MARKET_TOPIC0 ? [] : logs)],
    ["forges", (logs, f) => (f.topics[0] === S.CREATE_MARKET_TOPIC0 ? [...logs, createLog(CREATED + 1n, abiEncode(["address", "address", "address", "address", "uint256"], [A(1), A(2), A(3), A(4), 1n]), S.marketIdOf([A(1), A(2), A(3), A(4), 1n]))] : logs)],
  ]) {
    it(`a provider that ${what} a CreateMarket log stalls discovery: cursor kept, no market learned`, async () => {
      const { first, st } = await twoCycles([node(), node({ lie })]);
      assert.equal(first.status, "DEGRADED");
      assert.equal(first.summary.discovery.status, "DISCOVERY_BEHIND");
      assert.equal(st.cursor, null);
      assert.equal(st.markets.size, 0);
    });
  }
  it("a provider that cannot confirm the pin is no answer: with two providers, discovery stalls", async () => {
    const { first } = await twoCycles([node(), node({ unpinned: true })]);
    assert.notEqual(first.status, "OK");
    assert.equal(first.candidates.length, 0);
  });
  for (const [what, state] of [["market params", { params: [PARAMS[0], PARAMS[1], A(0x66), PARAMS[3], PARAMS[4]] }], ["oracle price", { price: PRICE / 2n }]]) {
    it(`providers that disagree on the ${what} fail the chain closed (SCAN_STATE_MISMATCH), no candidate`, async () => {
      const { second } = await twoCycles([node(), node({ state })]);
      assert.equal(second.status, "ERROR");
      assert.equal(second.error, "SCAN_STATE_MISMATCH");
      assert.equal(second.candidates.length, 0);
    });
  }
  it("agreed pinned params that differ from the CreateMarket log fail that market closed (PARAMS_MISMATCH)", async () => {
    const state = { params: [PARAMS[0], PARAMS[1], A(0x66), PARAMS[3], PARAMS[4]] };
    const { second } = await twoCycles([node({ state }), node({ state })]);
    assert.equal(second.summary.markets[MKT].status, "PARAMS_MISMATCH");
    assert.equal(second.candidates.length, 0);
  });
  it("an oracle revert fails that market closed (ORACLE_REVERTED); a stale head fails the chain (STALE_HEAD)", async () => {
    const reverted = await twoCycles([node({ state: { oracleRevert: true } }), node({ state: { oracleRevert: true } })]);
    assert.equal(reverted.second.status, "DEGRADED");
    assert.equal(reverted.second.summary.markets[MKT].status, "ORACLE_REVERTED");
    assert.equal(reverted.second.candidates.length, 0);
    const stale = await twoCycles([node({ headTs: tsOf(HEAD) - 600n }), node({ headTs: tsOf(HEAD) - 600n })]);
    assert.equal(stale.first.status, "ERROR");
    assert.equal(stale.first.error, "STALE_HEAD");
  });
  it("refuses a configured MORPHO_BLUE that is not the verified singleton; one provider is not a quorum", async () => {
    const bad = await S.scanMorphoBlueLiq({ cfg: { ...cfgFor(), morpho: A(0xb10) }, rpc: rpcOver([node(), node()]), nowMs: NOW_MS });
    assert.equal(bad.error, "MORPHO_ADDRESS_MISMATCH");
    const one = await S.scanMorphoBlueLiq({ cfg: cfgFor(), rpc: rpcOver([node()]), nowMs: NOW_MS });
    assert.equal(one.error, "SCAN_QUORUM_UNMET");
  });
});

describe("W69 Morpho Blue in the runner: status only, flags at 0 => no sends", () => {
  it("writes candidates + plans to keeper_status.json under scanners.morpho_blue_liq; no alert, no live path, no send", async () => {
    SENDS.length = 0;
    const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-blueliq-run-"));
    tmpDirs.push(stateDir);
    const env = {
      HIDDEN_EDGES_STATE_DIR: stateDir, HIDDEN_EDGES_LIVE_ARMED: "0", FIREPIT_ENABLED: "0", EULER_ENABLED: "0", MORPHO_CHAIN_ID: "8453", MORPHO_BLOCK_TIME_MS: "2000",
      MORPHO_RPC_URLS: HOSTS.join(","), HIDDEN_EDGES_MORPHO_INDEX_PATH: path.join(stateDir, "morpho_index.json"),
    };
    const cfg = R.buildConfig(env, { stateDir });
    const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW_MS });
    const rpc = rpcOver([node(), node(), node()]);
    // r3: the continuous loop never waits for this scan; a one-shot run (--once) waits for it, bounded: that path here
    const ctx = { cfg, now: () => NOW_MS, sample: false, breaker, rpcFor: () => rpc, lastAlerts: new Map(), say: () => {}, morphoState: {}, blueLiqWaitMs: 5000 };
    await R.runCycle({ ...ctx, cycle: 1 });
    const doc = await R.runCycle({ ...ctx, cycle: 2 });
    assert.equal(doc.armed, false);
    assert.equal(doc.broadcastCapable, false);
    const s = doc.scanners.morpho_blue_liq;
    assert.equal(s.status, "OK");
    assert.equal(s.plans, 0);
    assert.equal(s.candidates.length, 1);
    assert.equal(s.candidates[0].plan.status, "SIZED");
    const onDisk = JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8"));
    assert.equal(onDisk.scanners.morpho_blue_liq.candidates[0].borrower, LIQ);
    assert.equal(onDisk.scanners.morpho_blue_liq.candidates[0].plan.liquidateArgs.seizedAssets, "100000");
    const events = fs.existsSync(path.join(stateDir, "events.jsonl")) ? fs.readFileSync(path.join(stateDir, "events.jsonl"), "utf8") : "";
    assert.doesNotMatch(events, /morpho_blue_liq/);
    assert.deepEqual(SENDS, []);
  });
  it("stays off for another MORPHO_CHAIN_ID or without the index path (no scanner entry)", async () => {
    const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-blueliq-off-"));
    tmpDirs.push(stateDir);
    const cfg = R.buildConfig({ HIDDEN_EDGES_STATE_DIR: stateDir, FIREPIT_ENABLED: "0", EULER_ENABLED: "0", MORPHO_CHAIN_ID: "8453", MORPHO_RPC_URLS: HOSTS.join(",") }, { stateDir });
    const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW_MS });
    const doc = await R.runCycle({ cfg, now: () => NOW_MS, cycle: 1, sample: false, breaker, rpcFor: () => rpcOver([node(), node()]), lastAlerts: new Map(), say: () => {}, morphoState: {} });
    assert.equal(doc.scanners.morpho_blue_liq, undefined);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// Round 2 (Codex REQUEST_CHANGES at c107c764): each test below fails on c107c764 and passes after the fix.
// ---------------------------------------------------------------------------------------------------------------
const runnerCfg = (stateDir) => R.buildConfig({
  HIDDEN_EDGES_STATE_DIR: stateDir, HIDDEN_EDGES_LIVE_ARMED: "0", FIREPIT_ENABLED: "0", EULER_ENABLED: "0", MORPHO_CHAIN_ID: "8453", MORPHO_BLOCK_TIME_MS: "2000",
  MORPHO_RPC_URLS: HOSTS.join(","), HIDDEN_EDGES_MORPHO_INDEX_PATH: path.join(stateDir, "morpho_index.json"),
}, { stateDir });
/** The Blue-liq scan's RPC with eth_getBlockByNumber held until release(); every other scanner reads `mock`. */
function heldBlueRpc() {
  let release;
  let started;
  const held = new Promise((r) => { release = r; });
  const headStarted = new Promise((r) => { started = r; });
  const mock = rpcOver([node(), node()]);
  const blue = { ...mock, providers: mock.providers.map((p) => ({ ...p, async call(method, params) {
    if (method === "eth_getBlockByNumber") { started(); await held; }
    return p.call(method, params);
  } })) };
  return { mock, blue, release: () => release(), headStarted };
}
const stubLive = (counter) => ({ chains: [], statusFields() { return {}; }, async execute() { counter.n++; return { planned: 0, broadcast: 0, results: [] }; } });

describe("W69 Morpho Blue r2 P1: the status-only scan is never in the live.execute dependency chain", () => {
  it("live.execute runs (count 1) while the Blue-liq scan's eth_getBlockByNumber is still pending; the status lands after release", async () => {
    const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-r2-held-"));
    tmpDirs.push(stateDir);
    const cfg = runnerCfg(stateDir);
    const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW_MS });
    const h = heldBlueRpc();
    const calls = { n: 0 };
    const safety = setTimeout(h.release, 3000); // on c107c764 the cycle would wait here; release so the assertion reports
    const cycle = R.runCycle({ cfg, now: () => NOW_MS, sample: false, breaker, cycle: 1, lastAlerts: new Map(), say: () => {}, morphoState: {}, blueLiqWaitMs: 5000,
      rpcFor: (name) => (name === "morpho_blue_liq" ? h.blue : h.mock), live: stubLive(calls) });
    await h.headStarted;
    await new Promise((r) => setTimeout(r, 100));
    const beforeRelease = calls.n;
    h.release();
    clearTimeout(safety);
    const doc = await cycle;
    assert.equal(beforeRelease, 1, "live.execute must not wait for the held status-only scan");
    assert.equal(calls.n, 1);
    assert.equal(doc.scanners.morpho_blue_liq.status, "BACKFILL_IN_PROGRESS"); // first cycle: market found, index next cycle
  });
  it("a one-shot wait that runs out is TIMEOUT; the next cycle is BUSY (no second scan on the same state)", async () => {
    const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-r2-timeout-"));
    tmpDirs.push(stateDir);
    const cfg = runnerCfg(stateDir);
    const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW_MS });
    const h = heldBlueRpc();
    const calls = { n: 0 };
    const morphoState = {};
    const safety = setTimeout(h.release, 3000);
    const ctx = { cfg, now: () => NOW_MS, sample: false, breaker, lastAlerts: new Map(), say: () => {}, morphoState, blueLiqWaitMs: 50,
      rpcFor: (name) => (name === "morpho_blue_liq" ? h.blue : h.mock), live: stubLive(calls) };
    const first = await R.runCycle({ ...ctx, cycle: 1 });
    const second = await R.runCycle({ ...ctx, cycle: 2, blueLiqWaitMs: 0 });
    h.release();
    clearTimeout(safety);
    assert.equal(first.scanners.morpho_blue_liq.status, "TIMEOUT");
    assert.deepEqual(first.scanners.morpho_blue_liq.candidates, []);
    assert.equal(second.scanners.morpho_blue_liq.status, "BUSY");
    assert.equal(calls.n, 2);
    await new Promise((r) => setTimeout(r, 50)); // the background scan settles and frees the slot
    const third = await R.runCycle({ ...ctx, cycle: 3, blueLiqWaitMs: 5000 });
    assert.notEqual(third.scanners.morpho_blue_liq.status, "BUSY");
  });
});

describe("W69 Morpho Blue r2 P1: market rotation keeps the persisted index loadable (<= 256 markets)", () => {
  it("a valid 256-market index + one newly selected market: the file stays at 256 and the next scan loads it and finds the candidate", async () => {
    const cfg = cfgFor();
    const file = path.join(path.dirname(cfg.index.path), "morpho_blue_liq_index_8453.json");
    const historical = I.emptyIndex({ chainId: cfg.chainId, morpho: MORPHO });
    for (let k = 0; k < I.MAX_MARKETS; k++) historical.markets.set(`0x${k.toString(16).padStart(64, "0")}`, { startBlock: CREATED, lastIndexedBlock: HEAD, borrowers: new Map() });
    I.saveBorrowerIndex(file, historical);
    const rpc = rpcOver([node(), node()]);
    const morphoState = {};
    const results = [];
    for (const cycle of [1, 2, 3]) {
      results.push(await S.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle, morphoState }));
      const persisted = JSON.parse(fs.readFileSync(file, "utf8"));
      assert.ok(Object.keys(persisted.markets).length <= I.MAX_MARKETS, `cycle ${cycle}: ${Object.keys(persisted.markets).length} markets on disk`);
    }
    assert.equal(results[1].summary.indexEvictedMarkets, 1);
    const third = results[2];
    assert.equal(third.summary.index[MKT].status, "OK");
    assert.equal(third.status, "OK");
    assert.equal(third.candidates.length, 1);
    assert.equal(third.candidates[0].borrower, LIQ);
    assert.ok(I.loadBorrowerIndex(file, { chainId: 8453, morpho: MORPHO }).markets.has(MKT));
  });
  it("boundStoredMarkets keeps every configured market, then retainMarkets order, then id order, up to 256", () => {
    const id = (k) => `0x${k.toString(16).padStart(64, "0")}`;
    const idx = I.emptyIndex({ chainId: 8453, morpho: MORPHO });
    for (let k = 1; k <= I.MAX_MARKETS; k++) idx.markets.set(id(k), { startBlock: 1n, lastIndexedBlock: 1n, borrowers: new Map() });
    const dropped = I.boundStoredMarkets(idx, [id(9000), id(9001)], [id(256), id(255)]);
    assert.equal(idx.markets.size + 2, I.MAX_MARKETS);
    assert.ok(idx.markets.has(id(256)) && idx.markets.has(id(255)) && idx.markets.has(id(1)));
    assert.deepEqual(dropped, [id(253), id(254)]);
    assert.deepEqual(I.boundStoredMarkets(idx, [id(1)], []), []); // already within the limit: nothing dropped
  });
});

describe("W69 Morpho Blue r2 P2: a warm index whose current Borrow-log window is disputed yields no candidate", () => {
  it("two agreeing cycles, then one provider drops an in-window Borrow log: market INDEX_INCOMPLETE, index incomplete, 0 candidates", async () => {
    const cfg = cfgFor();
    let lie = false;
    const addTip = (logs, f) => (f.topics[0] === I.BORROW_TOPIC0 && BigInt(f.fromBlock) <= HEAD - 1n && BigInt(f.toBlock) >= HEAD - 1n ? [...logs, borrowLog(LIQ, HEAD - 1n)] : logs);
    const rpc = rpcOver([node({ lie: addTip }), node({ lie: (logs, f) => (lie ? logs : addTip(logs, f)) })]);
    const morphoState = {};
    await S.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle: 1, morphoState });
    const agreed = await S.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle: 2, morphoState });
    assert.equal(agreed.status, "OK");
    assert.equal(agreed.candidates.length, 1);
    lie = true;
    const third = await S.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle: 3, morphoState });
    assert.equal(third.status, "DEGRADED");
    assert.equal(third.summary.index[MKT].status, "DISCOVERY_BEHIND");
    assert.equal(third.summary.index[MKT].complete, false);
    assert.equal(third.summary.markets[MKT].status, "INDEX_INCOMPLETE");
    assert.equal(third.summary.markets[MKT].index, "DISCOVERY_BEHIND");
    assert.equal(third.summary.coverage.completeThroughPin, false);
    assert.equal(third.candidates.length, 0);
    lie = false; // providers agree again: the window is re-read and the candidate returns
    const fourth = await S.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle: 4, morphoState });
    assert.equal(fourth.status, "OK");
    assert.equal(fourth.candidates.length, 1);
  });
});

describe("W69 Morpho Blue r2 P2: a budget-limited backfill is BACKFILL_IN_PROGRESS, never OK", () => {
  it("market discovery: one 500-block chunk at startup leaves blocks unscanned -> BACKFILL_IN_PROGRESS with the blocks left", async () => {
    const cfg = cfgFor();
    const morphoState = { blueLiq: new Map([[8453, S.createMorphoBlueLiqState()]]) };
    morphoState.blueLiq.get(8453).chunkBlocks = 500n;
    const rpc = rpcOver([node(), node()]);
    const r = await S.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle: 1, morphoState, maxDiscoveryChunks: 1 });
    assert.equal(r.status, "BACKFILL_IN_PROGRESS");
    assert.equal(r.summary.discovery.status, "BACKFILL_IN_PROGRESS");
    assert.equal(r.summary.discovery.complete, false);
    assert.equal(r.summary.discovery.behindBlocks, 600n);
    assert.equal(r.summary.coverage.discoveryRemainingBlocks, 600n);
    assert.equal(r.summary.coverage.completeThroughPin, false);
    // the backfill finishes over the next cycles, then the market is indexed: only then OK
    let last;
    for (let cycle = 2; cycle <= 4; cycle++) last = await S.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle, morphoState, maxDiscoveryChunks: 1 });
    assert.equal(last.status, "OK");
    assert.equal(last.summary.coverage.completeThroughPin, true);
    assert.equal(last.candidates.length, 1);
  });
  it("borrower index: one chunk with > 10,000 blocks left -> index BACKFILL_IN_PROGRESS (complete false, blocks left), top level not OK", async () => {
    const cfg = cfgFor();
    cfg.index.maxChunksPerMarket = 1;
    const liveHead = HEAD + 12_000n;
    const high = () => {
      const n = node();
      return { async call(method, params) {
        if (method === "eth_getBlockByNumber") return { number: toQuantity(liveHead), hash: `0x${"01".repeat(32)}`, timestamp: toQuantity(tsOf(HEAD)), baseFeePerGas: "0x1" };
        if (method !== "eth_call") return n.call(method, params);
        const [rows] = abiDecode(FN_AGGREGATE3.outTypes, await n.call(method, params));
        rows[1] = [true, abiEncode(["uint256"], [liveHead])];
        return abiEncode(FN_AGGREGATE3.outTypes, [rows]);
      } };
    };
    const rpc = rpcOver([high(), high()]);
    const morphoState = {};
    await S.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle: 1, morphoState });
    const second = await S.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle: 2, morphoState });
    const row = second.summary.index[MKT];
    assert.equal(row.complete, false);
    assert.equal(row.status, "BACKFILL_IN_PROGRESS");
    assert.equal(row.remainingBlocks, liveHead - (CREATED + 10_000n - 1n));
    assert.equal(second.status, "BACKFILL_IN_PROGRESS");
    assert.equal(second.summary.coverage.indexRemainingBlocks, row.remainingBlocks);
    assert.equal(second.candidates.length, 1); // what the partial index found is real (quorum-read at the pin)
  });
});

// ---------------------------------------------------------------------------------------------------------------
// Round 3 (Codex REQUEST_CHANGES at 58b46eea): each test below fails on 58b46eea and passes after the fix.
// The round-1 fix assumed that once live.execute no longer waited on the Blue scan, awaiting it (bounded by its 30 s
// timeout) at the end of runCycle was harmless bookkeeping; but main()'s scheduler awaits runCycle, so the next cycle
// waited too. The first test pins the scheduler itself, not runCycle in isolation.
// ---------------------------------------------------------------------------------------------------------------
describe("W69 Morpho Blue r3 P1: a pending status-only scan never delays the next keeper cycle", () => {
  it("main() with --poll-ms 500: cycle 2 starts on schedule while cycle 1's Blue read is held; it reports BUSY and starts no second scan", async () => {
    const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-r3-loop-"));
    tmpDirs.push(stateDir);
    const env = {
      HIDDEN_EDGES_STATE_DIR: stateDir, HIDDEN_EDGES_LIVE_ARMED: "0", FIREPIT_ENABLED: "0", EULER_ENABLED: "0", MORPHO_CHAIN_ID: "8453", MORPHO_BLOCK_TIME_MS: "2000",
      MORPHO_RPC_URLS: HOSTS.join(","), HIDDEN_EDGES_MORPHO_INDEX_PATH: path.join(stateDir, "morpho_index.json"),
    };
    const h = heldBlueRpc();
    const safety = setTimeout(h.release, 5000); // on 58b46eea cycle 1 would wait here (30 s timeout); release so the assertion reports
    const starts = [];
    const blueStarts = [];
    const docs = [];
    const t0 = performance.now();
    const statusNow = () => JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8"));
    const code = await R.main(["--poll-ms", "500", "--state-dir", stateDir], {
      env, loadDotenv: false, now: () => NOW_MS, maxCycles: 2, stdout: { write: () => {} },
      rpcFactory: (name) => {
        if (name === "morpho") {
          starts.push(performance.now() - t0);
          if (starts.length === 2) docs.push(statusNow()); // cycle 1's document, written before cycle 2 began
        }
        if (name === "morpho_blue_liq") { blueStarts.push(performance.now() - t0); return h.blue; }
        return h.mock;
      },
    });
    const releasedAt = performance.now() - t0;
    docs.push(statusNow()); // cycle 2's document
    h.release();
    clearTimeout(safety);
    assert.equal(code, 0);
    assert.equal(starts.length, 2);
    assert.ok(starts[1] - starts[0] < 1500, `cycle 2 started ${Math.round(starts[1] - starts[0])} ms after cycle 1 (poll 500 ms)`);
    assert.ok(releasedAt < 4000, "main() returned while the Blue read was still held");
    assert.equal(blueStarts.length, 1, "one Blue scan in flight per state: cycle 2 starts none");
    const blue = docs.map((d) => d.scanners.morpho_blue_liq);
    assert.equal(blue.length, 2);
    assert.equal(blue[0].status, "PENDING");
    assert.deepEqual(blue[0].candidates, []);
    assert.equal(blue[1].status, "BUSY");
    assert.equal(blue[1].error, "PREVIOUS_SCAN_IN_FLIGHT");
    assert.deepEqual(blue[1].candidates, []);
  });
});

describe("W69 Morpho Blue r3 P1: results that settle after their cycle are reported once, late", () => {
  it("cycle 1 PENDING; cycle 2 (its own scan held) reports cycle 1's result late; cycle 3 BUSY with lastCompleted; nothing waits", async () => {
    const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-r3-late-"));
    tmpDirs.push(stateDir);
    const cfg = runnerCfg(stateDir);
    const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW_MS });
    const h1 = heldBlueRpc();
    const h2 = heldBlueRpc();
    const blues = [h1, h2];
    let n = 0;
    const calls = { n: 0 };
    const ctx = { cfg, now: () => NOW_MS, sample: false, breaker, lastAlerts: new Map(), say: () => {}, morphoState: {}, live: stubLive(calls),
      rpcFor: (name) => (name === "morpho_blue_liq" ? blues[n++].blue : h1.mock) };
    const timed = async (c) => {
      const t = performance.now();
      const doc = await R.runCycle({ ...ctx, cycle: c });
      assert.ok(performance.now() - t < 1000, `cycle ${c} waited on the held scan`);
      return doc.scanners.morpho_blue_liq;
    };
    const first = await timed(1);
    assert.equal(first.status, "PENDING");
    assert.equal(first.summary.startedCycle, 1);
    h1.release();
    await new Promise((r) => setTimeout(r, 100)); // cycle 1's scan settles after its document was written
    const second = await timed(2);
    assert.equal(second.late, true);
    assert.equal(second.scanCycle, 1);
    assert.equal(second.status, "BACKFILL_IN_PROGRESS"); // cycle 1's real result: market found, index next cycle
    const third = await timed(3);
    assert.equal(third.status, "BUSY");
    assert.equal(third.summary.startedCycle, 2);
    assert.equal(third.summary.lastCompleted.scanCycle, 1);
    assert.equal(third.late, undefined, "a late result is reported once");
    assert.equal(n, 2, "cycle 3 started no scan");
    assert.equal(calls.n, 3);
    h2.release();
  });
});

describe("W69 Morpho Blue r3 P2: an unreadable borrower index never claims complete coverage", () => {
  it("discovery at the pin, then the index file is replaced with invalid JSON: completeThroughPin false, remaining blocks unknown, status consistent", async () => {
    const cfg = cfgFor();
    const file = path.join(path.dirname(cfg.index.path), "morpho_blue_liq_index_8453.json");
    const rpc = rpcOver([node(), node()]);
    const morphoState = {};
    await S.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle: 1, morphoState });
    const warm = await S.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle: 2, morphoState });
    assert.equal(warm.status, "OK");
    assert.equal(warm.summary.discovery.complete, true);
    assert.equal(warm.summary.coverage.completeThroughPin, true);
    fs.writeFileSync(file, "{ not json");
    const r = await S.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle: 3, morphoState });
    assert.equal(r.status, "DEGRADED");
    assert.equal(r.summary.index.status, "ERROR");
    assert.match(r.summary.index.error, /INDEX_CORRUPT/);
    assert.equal(r.summary.markets[MKT].status, "INDEX_INCOMPLETE");
    assert.equal(r.candidates.length, 0);
    assert.equal(r.summary.coverage.completeThroughPin, false);
    assert.equal(r.summary.coverage.indexRemainingBlocks, null, "unknown remaining work is not zero");
    assert.equal(r.summary.coverage.indexState, "ERROR");
    assert.deepEqual(r.summary.coverage.incompleteMarkets, [MKT]);
  });
  it("coverage agrees with the market rows: every INDEX_INCOMPLETE market is listed and makes completeThroughPin false", async () => {
    const cfg = cfgFor();
    const rpc = rpcOver([node(), node()]);
    const morphoState = {};
    for (let cycle = 1; cycle <= 2; cycle++) {
      const r = await S.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle, morphoState });
      const bad = Object.entries(r.summary.markets ?? {}).filter(([, m]) => m.status === "INDEX_INCOMPLETE").map(([id]) => id);
      for (const id of bad) assert.ok(r.summary.coverage.incompleteMarkets.includes(id));
      if (r.summary.coverage.completeThroughPin) assert.equal(r.summary.coverage.incompleteMarkets.length, 0);
      assert.equal(r.status === "OK", r.summary.coverage.completeThroughPin && r.summary.coverage.indexState === "OK");
    }
  });
});

// ---------------------------------------------------------------------------------------------------------------
// Round 4 (Codex REQUEST_CHANGES at 4166e152): each test below fails on 4166e152 and passes after the fix.
// The assumption rounds 2-3 shared: "a status document only needs the newest settled Blue result", so a newer result
// could replace an older one nobody had reported yet. Every finished scan is now reported exactly once, in order.
// ---------------------------------------------------------------------------------------------------------------
/** Every Blue result one status document reports: the earlier (late) ones in completion order, then the primary one. */
const blueReports = (doc) => {
  const s = doc.scanners.morpho_blue_liq;
  return [...(s.earlierResults ?? []), s].filter((r) => r.status !== "PENDING" && r.status !== "BUSY");
};
/** The Blue scan's RPC with eth_getBlockByNumber held until release(), then failing on every provider. */
function heldFailingBlueRpc() {
  let release;
  const held = new Promise((r) => { release = r; });
  const mock = rpcOver([node(), node()]);
  const blue = { ...mock, providers: mock.providers.map((p) => ({ ...p, async call(method, params) {
    if (method === "eth_getBlockByNumber") { await held; throw Object.assign(new Error("provider down"), { transport: true, network: true }); } // (#847 r2: typed no-answer)
    return p.call(method, params);
  } })) };
  return { blue, release: () => release() };
}

describe("W69 Morpho Blue r4: a late failure is never erased by a faster successor", () => {
  it("warm index; cycle 3's held scan fails after its document; cycle 4 settles first: cycle 3's error is reported once, late, before cycle 4's", async () => {
    const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-r4-late-fail-"));
    tmpDirs.push(stateDir);
    const cfg = runnerCfg(stateDir);
    const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW_MS });
    const healthy = rpcOver([node(), node()]);
    const failing = heldFailingBlueRpc();
    let blue = healthy;
    const calls = { n: 0 };
    const ctx = { cfg, now: () => NOW_MS, sample: false, breaker, lastAlerts: new Map(), say: () => {}, morphoState: {}, live: stubLive(calls),
      rpcFor: (name) => (name === "morpho_blue_liq" ? blue : healthy) };
    const onDisk = () => JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8"));
    const docs = [];
    for (const c of [1, 2]) {
      await R.runCycle({ ...ctx, cycle: c, blueLiqWaitMs: 5000 }); // two healthy scans warm the index
    }
    blue = failing.blue;
    const third = await R.runCycle({ ...ctx, cycle: 3, blueLiqWaitMs: 0 });
    assert.equal(third.scanners.morpho_blue_liq.status, "PENDING");
    failing.release();
    await new Promise((r) => setTimeout(r, 100)); // cycle 3's scan fails after its document was written
    blue = healthy;
    for (const c of [4, 5]) {
      const doc = await R.runCycle({ ...ctx, cycle: c, blueLiqWaitMs: 5000 }); // cycle 4's own scan settles before its document
      const disk = onDisk(); // what a status consumer reads
      const key = (d) => blueReports(d).map((r) => [r.scanCycle ?? null, r.status, r.error ?? null, r.late ?? false]);
      assert.deepEqual(key(disk), key(doc), `cycle ${c}: returned == on disk`);
      docs.push(disk);
    }
    const all = docs.flatMap(blueReports);
    const fromThree = all.filter((r) => r.scanCycle === 3);
    assert.equal(fromThree.length, 1, "cycle 3's failure is reported exactly once");
    assert.equal(fromThree[0].late, true);
    assert.equal(fromThree[0].error, "SCAN_QUORUM_UNMET");
    assert.deepEqual(fromThree[0].candidates, []);
    const four = blueReports(docs[0]);
    assert.deepEqual(four.map((r) => r.scanCycle ?? 4), [3, 4], "completion order: cycle 3's late result, then cycle 4's own");
    assert.equal(four[1].status, "OK");
    assert.equal(four[1].late, undefined);
    assert.deepEqual(blueReports(docs[1]).map((r) => r.scanCycle ?? 5), [5], "nothing reported twice");
    assert.equal(calls.n, 5);
  });
  it("unreported results are bounded: past the cap the oldest go, counted in droppedUnreported, never silently", async () => {
    const holder = {};
    for (let c = 1; c <= R.BLUE_LIQ_UNREPORTED_MAX + 5; c++) {
      const run = R.startBlueLiqScan(async () => ({ scanner: "morpho_blue_liq", status: "ERROR", error: `E${c}`, evaluated: 0, candidates: [], summary: {} }), { holder, cycle: c });
      await run.promise; // settles; no cycle ever snapshots it
    }
    const last = R.startBlueLiqScan(async () => ({ scanner: "morpho_blue_liq", status: "OK", error: null, evaluated: 0, candidates: [], summary: {} }), { holder, cycle: 99 });
    await last.promise;
    const s = last.snapshot();
    assert.ok(last.ack(s), "r5: the caller acks once the document is on disk");
    assert.equal(s.status, "OK");
    assert.equal(s.earlierResults.length, R.BLUE_LIQ_UNREPORTED_MAX - 1);
    assert.equal(s.droppedUnreported, 6);
    assert.deepEqual(s.earlierResults.map((r) => r.scanCycle), Array.from({ length: R.BLUE_LIQ_UNREPORTED_MAX - 1 }, (_, i) => i + 7));
    const again = R.startBlueLiqScan(async () => ({ scanner: "morpho_blue_liq", status: "OK", error: null, evaluated: 0, candidates: [], summary: {} }), { holder, cycle: 100 });
    await again.promise;
    const s2 = again.snapshot();
    assert.equal(s2.earlierResults, undefined, "drained once");
    assert.equal(s2.droppedUnreported, undefined, "the drop count is reported once");
  });
});

// ---------------------------------------------------------------------------------------------------------------
// Round 5 (Codex REQUEST_CHANGES at b5ead379): a transient keeper_status.json write/rename failure drained the queued
// Blue results before the write, so they never reached disk. "Reported" now means on disk: the FIFO is acked only after
// the atomic write succeeds. Both runner tests below fail on b5ead379 and pass after the fix.
// ---------------------------------------------------------------------------------------------------------------
/** Wraps fs.renameSync: `shouldFail(tmp)` decides (once) to throw EBUSY for a keeper_status.json rename; every document
 *  that does reach the destination is captured, in order. restore() puts the original back. */
function statusRenameFault(shouldFail) {
  const real = fs.renameSync;
  const onDisk = [];
  const rejected = [];
  fs.renameSync = function renameSync(from, to) {
    if (String(to).endsWith("keeper_status.json")) {
      const doc = JSON.parse(fs.readFileSync(from, "utf8"));
      if (!rejected.length && shouldFail(doc)) {
        rejected.push(doc);
        throw Object.assign(new Error("EBUSY: resource busy or locked, rename (injected)"), { code: "EBUSY" });
      }
      const r = real.call(fs, from, to);
      onDisk.push(doc);
      return r;
    }
    return real.call(fs, from, to);
  };
  return { onDisk, rejected, restore: () => { fs.renameSync = real; } };
}

describe("W69 Morpho Blue r5: a failed status write keeps the queued Blue results for the next document", () => {
  it("direct runCycle: cycle 4's rename fails (EBUSY); scans 3 and 4 reach disk in cycle 5, then 6: [3, 4, 5, 6], each once", async () => {
    const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-r5-direct-"));
    tmpDirs.push(stateDir);
    const cfg = runnerCfg(stateDir);
    const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW_MS });
    const healthy = rpcOver([node(), node()]);
    const failing = heldFailingBlueRpc();
    let blue = healthy;
    const calls = { n: 0 };
    const ctx = { cfg, now: () => NOW_MS, sample: false, breaker, lastAlerts: new Map(), say: () => {}, morphoState: {}, live: stubLive(calls),
      rpcFor: (name) => (name === "morpho_blue_liq" ? blue : healthy) };
    for (const c of [1, 2]) await R.runCycle({ ...ctx, cycle: c, blueLiqWaitMs: 5000 }); // warm the index
    blue = failing.blue;
    const third = await R.runCycle({ ...ctx, cycle: 3, blueLiqWaitMs: 0 });
    assert.equal(third.scanners.morpho_blue_liq.status, "PENDING");
    failing.release();
    await new Promise((r) => setTimeout(r, 100)); // scan 3 fails after its document was written
    blue = healthy;
    const fault = statusRenameFault((doc) => doc.cycle === 4);
    try {
      await assert.rejects(R.runCycle({ ...ctx, cycle: 4, blueLiqWaitMs: 5000 }), /EBUSY/);
      assert.equal(fault.rejected.length, 1);
      assert.deepEqual(blueReports(fault.rejected[0]).map((r) => r.scanCycle ?? 4), [3, 4], "the rejected document carried scans 3 and 4");
      assert.equal(fault.onDisk.length, 0);
      assert.equal(JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8")).cycle, 3, "the status file stayed on cycle 3");
      for (const c of [5, 6]) await R.runCycle({ ...ctx, cycle: c, blueLiqWaitMs: 5000 });
    } finally {
      fault.restore();
    }
    assert.deepEqual(fault.onDisk.map((d) => d.cycle), [5, 6]);
    const scanned = fault.onDisk.flatMap((d) => blueReports(d).map((r) => r.scanCycle ?? d.cycle));
    assert.deepEqual(scanned, [3, 4, 5, 6], "every finished scan reaches disk once, in completion order");
    const three = blueReports(fault.onDisk[0])[0];
    assert.equal(three.late, true);
    assert.equal(three.scanCycle, 3);
    assert.equal(three.error, "SCAN_QUORUM_UNMET");
    const four = blueReports(fault.onDisk[0])[1];
    assert.equal(four.late, true, "scan 4 is late once its own document failed");
    assert.equal(four.scanCycle, 4);
    assert.equal(four.status, "OK");
    assert.equal(blueReports(fault.onDisk[0])[2].late, undefined, "scan 5 is cycle 5's own");
  });

  it("continuous main(): cycle 2's rename (carrying scan 1's late SCAN_QUORUM_UNMET) fails; a later on-disk document still reports it, once", async () => {
    const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-r5-loop-"));
    tmpDirs.push(stateDir);
    const env = {
      HIDDEN_EDGES_STATE_DIR: stateDir, HIDDEN_EDGES_LIVE_ARMED: "0", FIREPIT_ENABLED: "0", EULER_ENABLED: "0", MORPHO_CHAIN_ID: "8453", MORPHO_BLOCK_TIME_MS: "2000",
      MORPHO_RPC_URLS: HOSTS.join(","), HIDDEN_EDGES_MORPHO_INDEX_PATH: path.join(stateDir, "morpho_index.json"),
    };
    const failing = heldFailingBlueRpc();
    const healthy = rpcOver([node(), node()]);
    const statusFile = path.join(stateDir, "keeper_status.json");
    let blueN = 0;
    let poll = null;
    const lateErr = (d) => blueReports(d).filter((r) => r.scanCycle === 1 && r.late === true && r.error === "SCAN_QUORUM_UNMET");
    const fault = statusRenameFault((doc) => lateErr(doc).length > 0);
    const logs = [];
    let code;
    try {
      code = await R.main(["--poll-ms", "500", "--state-dir", stateDir], {
        env, loadDotenv: false, now: () => NOW_MS, maxCycles: 4, stdout: { write: (s) => { logs.push(String(s)); } },
        rpcFactory: (name) => {
          if (name !== "morpho_blue_liq") return healthy;
          if (++blueN === 1) {
            // release scan 1 only once cycle 1's document (PENDING) is on disk, so it fails late
            poll = setInterval(() => { if (fs.existsSync(statusFile)) { clearInterval(poll); failing.release(); } }, 5);
            return failing.blue;
          }
          return healthy;
        },
      });
    } finally {
      clearInterval(poll);
      fault.restore();
      failing.release();
    }
    assert.equal(fault.rejected.length, 1, "one status rename was rejected, and it carried scan 1's late error");
    assert.ok(logs.join("").includes("EBUSY"), "the runner logged the failed cycle");
    assert.equal(fault.onDisk[0].scanners.morpho_blue_liq.status, "PENDING", "cycle 1 published PENDING");
    const reached = fault.onDisk.flatMap(lateErr);
    assert.equal(reached.length, 1, "scan 1's late SCAN_QUORUM_UNMET reached disk exactly once after the failed write");
    assert.deepEqual(reached[0].candidates, []);
    assert.ok(fault.onDisk.length >= 3, `documents on disk: ${fault.onDisk.map((d) => d.cycle)}`);
    void code;
  });
});

describe("W69 Morpho Blue r5: ack semantics of the unreported FIFO", () => {
  const res = (c) => async () => ({ scanner: "morpho_blue_liq", status: "ERROR", error: `E${c}`, evaluated: 0, candidates: [], summary: {} });
  it("an un-acked report leaves everything queued; an entry the cap evicts after the read but before the ack is not counted as dropped", async () => {
    const holder = {};
    const first = R.startBlueLiqScan(res(1), { holder, cycle: 1 });
    await first.promise;
    const unacked = first.snapshot(); // the write of this report "failed": never acked
    assert.equal(unacked.error, "E1");
    const second = R.startBlueLiqScan(res(2), { holder, cycle: 2 });
    await second.promise;
    const read = second.snapshot();
    assert.deepEqual([...(read.earlierResults ?? []), read].map((r) => r.error), ["E1", "E2"], "scan 1 is still queued, now late");
    assert.equal(read.earlierResults[0].late, true);
    for (let c = 3; c <= R.BLUE_LIQ_UNREPORTED_MAX + 1; c++) await R.startBlueLiqScan(res(c), { holder, cycle: c }).promise; // evicts E1 (E2 stays queued)
    assert.ok(second.ack(read), "the document carrying E1 and E2 reached disk after all");
    assert.equal(second.ack(read), false, "ack is idempotent");
    const next = R.startBlueLiqScan(res(99), { holder, cycle: 99 });
    await next.promise;
    const s = next.snapshot();
    assert.equal(s.droppedUnreported, undefined, "E1 (evicted after the read) and E2 were on disk: neither counted as dropped");
    assert.deepEqual([...(s.earlierResults ?? []), s].map((r) => r.error), [...Array.from({ length: R.BLUE_LIQ_UNREPORTED_MAX - 1 }, (_, i) => `E${i + 3}`), "E99"]);
  });
});
