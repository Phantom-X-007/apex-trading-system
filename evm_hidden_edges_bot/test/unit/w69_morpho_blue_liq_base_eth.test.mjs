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
    assert.equal(first.status, "OK");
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
    assert.equal(second.summary.healthRound.calls, 5); // market + params + oracle + 2 positions (decimals cached)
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
    const ctx = { cfg, now: () => NOW_MS, sample: false, breaker, rpcFor: () => rpc, lastAlerts: new Map(), say: () => {}, morphoState: {} };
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
