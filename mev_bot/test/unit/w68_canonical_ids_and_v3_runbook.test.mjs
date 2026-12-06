// W68 mev_bot audit: (1) the v3 planners compare borrower / feed / pool ids by ONE canonical key (canonicalId), so one
// object under two spellings (address case, 0x or not) is never tracked, sized, packed, priced or quoted twice and never
// slips past the NOT_NEWER rule, while case-sensitive ids stay distinct and a padded id or a duplicate is refused;
// (2) README_DEPLOY.md is the operator's reference for the v3 layer (env.example is sealed and lists none of its
// switches): every arming switch, key, endpoint, address and code-loading path the kit reads is documented, and what it
// says about a switch is what the code that reads the switch does.
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import test, { describe } from "node:test";
import { fileURLToPath } from "node:url";
import dotenv from "dotenv";
import { Interface, keccak256 } from "ethers";
import {
  byDensity, createCascadeScheduler, crossingMarket, healthFactorWad, packCascade, planOracleTick, precomputeCascade,
} from "../../v3/v3_cascade_scheduler.mjs";
import { validateDeployConfig } from "../../v3/deploy_v3_and_atom.mjs";
import { loadV3Config } from "../../v3/v3_fast_keeper.mjs";
import { loadNapiSizer } from "../../v3/v3_local_sizer.mjs";
import { buildOraclePushPlan } from "../../v3/v3_oracle_push_liquidator.mjs";
import { canonicalId, splitSwap } from "../../v3/v3_split_swap_router.mjs";

const KIT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const WAD = 10n ** 18n;
const U18 = 10n ** 18n;
const U6 = 10n ** 6n;
const BORROWER = `0x${"Ab".repeat(20)}`;                 // one borrower; its other spellings are below
const FEED = `0x${"Fe".repeat(32)}`;                     // a bytes32 feed id as an on-chain config spells it
const upperDigits = (id) => `0x${id.slice(2).toUpperCase()}`;
const bare = (id) => id.slice(2);                        // no 0x: the form Pyth Hermes returns
const position = (id, feedId = FEED) => ({
  id, protocol: "hyperlend",
  collateral: [{ feedId, amount: 100n * U18, unit: U18, thresholdWad: 8n * WAD / 10n }],
  debt: [{ feedId: "USD", amount: 3_000n * U6, unit: U6 }],
});
const book = () => ({ [FEED]: { priceWad: 40n * WAD, publishTime: 100 }, USD: { priceWad: WAD, publishTime: 100 } });
const size = () => ({ netProfitWei: 5n * WAD, gasUnits: 400_000n });
const pack = { maxBatchGas: 1_800_000n, blockGasLimit: 2_000_000n };

describe("canonical ids: one borrower, one feed, one pool, whatever the spelling", () => {
  test("canonicalId: 20 / 32-byte hex folds to one lower-case 0x form, anything else is kept, padding is refused", () => {
    // folded: every spelling of one address / one feed id is one key
    for (const id of [BORROWER, FEED]) {
      const key = id.toLowerCase();
      for (const spelling of [id, key, upperDigits(id), bare(id), bare(id).toLowerCase(), bare(id).toUpperCase(), `0X${bare(id)}`]) {
        assert.equal(canonicalId(spelling), key, spelling);
      }
      assert.equal(canonicalId(canonicalId(id)), key, "idempotent");
    }
    // refused, never trimmed or coerced
    for (const bad of [null, undefined, 7, 7n, {}, [BORROWER], "", "   ", ` ${BORROWER}`, `${BORROWER} `, `${BORROWER}\n`, `\t${FEED}`, " usd", "usd\r\n"]) {
      assert.equal(canonicalId(bad), "", JSON.stringify(String(bad)));
    }
    // kept byte for byte: case-sensitive ids are NOT merged
    const B58 = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU";
    for (const id of ["USD", "usd", "WHYPE", B58, B58.toLowerCase(), "0xAbC", `0x${"Ab".repeat(21)}`, `0x${"Ab".repeat(19)}`, `felix:${BORROWER}`, "a b"]) {
      assert.equal(canonicalId(id), id);
    }
    assert.notEqual(canonicalId(B58), canonicalId(B58.toLowerCase()));
  });

  test("a borrower upserted under every spelling of its address is tracked, crossed, sized and packed ONCE", () => {
    const s = createCascadeScheduler({ prices: book() });
    for (const id of [BORROWER, BORROWER.toLowerCase(), upperDigits(BORROWER), bare(BORROWER)]) s.upsert(position(id));
    assert.deepEqual(s.tiers(), { hot: 0, warm: 1, cold: 0 });
    assert.equal(s.due(1).length, 1);
    const tick = planOracleTick(s, { feedId: FEED, newPrice: 37n * WAD, publishTime: 110 }, { nowSec: 111, size, pack });
    assert.equal(tick.crossings.length, 1);
    assert.equal(tick.ranked.length, 1);
    assert.equal(tick.batch.count, 1, "the position is liquidated once: a second leg would revert the whole batch");
    assert.equal(tick.batch.totalNetProfitWei, 5n * WAD, "its profit is counted once");
    // every spelling reaches the same entry, and remove() takes any of them
    assert.equal(s.get(BORROWER).hfWad, s.get(bare(BORROWER).toLowerCase()).hfWad);
    assert.equal(s.remove(BORROWER.toLowerCase()), true);
    assert.equal(s.get(BORROWER), null);
  });

  test("a whitespace-padded id is refused, not trimmed: nothing is tracked or emitted under it", () => {
    const s = createCascadeScheduler({ prices: book() });
    for (const id of [` ${BORROWER}`, `${BORROWER} `, `${BORROWER}\n`]) {
      assert.throws(() => s.upsert(position(id)), RangeError);
      assert.throws(() => s.checked(position(id), 1), RangeError);
      assert.equal(s.get(id), null);
    }
    assert.deepEqual(s.tiers(), { hot: 0, warm: 0, cold: 0 });
    s.upsert(position(BORROWER));
    const padded = s.onOracleUpdate({ feedId: ` ${FEED}`, newPrice: 37n * WAD, publishTime: 110 }, { nowSec: 111 });
    assert.deepEqual([padded.accepted, padded.reason], [false, "INVALID"]);
    assert.equal(s.price(FEED).priceWad, 40n * WAD, "the padded tick moved no price");
    assert.equal(s.price(` ${FEED}`), null);
    // a padded candidate is not a position (and not a duplicate of the clean spelling): it is left out
    const batch = packCascade([{ id: BORROWER, ...size() }, { id: `${BORROWER} `, netProfitWei: 9n * WAD, gasUnits: 400_000n }], pack);
    assert.deepEqual(batch.positions, [BORROWER]);
  });

  test("NOT_NEWER cannot be evaded by re-spelling the feed id (case, or no 0x), and a re-spelled tick re-prices the borrower", () => {
    for (const fresh of [FEED.toLowerCase(), upperDigits(FEED), bare(FEED), bare(FEED).toLowerCase()]) {
      const s = createCascadeScheduler({ prices: book() });
      s.upsert(position(BORROWER));
      const tick = s.onOracleUpdate({ feedId: fresh, newPrice: 37n * WAD, publishTime: 110 }, { nowSec: 111 });
      assert.equal(tick.accepted, true);
      assert.equal(tick.crossings.length, 1, `the borrower's feed moved: it is re-priced under the spelling ${fresh}`);
      assert.equal(tick.previousPriceWad, 40n * WAD, "the previous price is the seeded one, not 'no price'");
      for (const spelling of [FEED, FEED.toLowerCase(), upperDigits(FEED), bare(FEED), bare(FEED).toLowerCase(), `0X${bare(FEED)}`]) {
        const older = s.onOracleUpdate({ feedId: spelling, newPrice: 1n * WAD, publishTime: 105 }, { nowSec: 111 });
        assert.deepEqual([older.accepted, older.reason], [false, "NOT_NEWER"], spelling);
      }
      assert.equal(s.price(FEED).priceWad, 37n * WAD, "the older tick never replaced the newer price");
      assert.equal(s.price(bare(FEED)).publishTime, 110);
      assert.equal([...s.prices().keys()].filter((k) => k.toLowerCase().includes("fefe")).length, 1, "one book entry for the feed");
      assert.equal(healthFactorWad(position("x", bare(FEED)), s.prices()), healthFactorWad(position("x", FEED), s.prices()));
    }
  });

  test("case-sensitive ids that are not hex stay distinct: two borrowers, two feeds", () => {
    const [A, B] = ["7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU", "7xkxtg2cw87d97txjsdpbd5jbkhetqa83tzrujosgasu"];
    const s = createCascadeScheduler({ prices: { Px: { priceWad: 40n * WAD, publishTime: 100 }, px: { priceWad: 20n * WAD, publishTime: 100 }, USD: { priceWad: WAD, publishTime: 100 } } });
    const a = s.upsert(position(A, "Px"));
    const b = s.upsert(position(B, "px"));
    assert.deepEqual(s.tiers(), { hot: 1, warm: 1, cold: 0 }, "two borrowers are tracked");
    assert.notEqual(a.hfWad, b.hfWad, "each feed keeps its own price");
    assert.equal(s.price("Px").priceWad, 40n * WAD);
    assert.equal(s.price("px").priceWad, 20n * WAD);
    const batch = packCascade([{ id: A, ...size() }, { id: B, ...size() }], pack);
    assert.equal(batch.count, 2, "two positions, both packed");
    assert.equal(precomputeCascade({ crossings: [{ id: A, hfWadAfter: WAD / 2n }, { id: B, hfWadAfter: WAD / 2n }], borrowers: [position(A), position(B)], size }).length, 2);
    const pool = (id) => ({ id, kind: "v2", reserveIn: 1_000n * U18, reserveOut: 40_000n * U6, feeBps: 30n });
    assert.ok(splitSwap({ amountIn: 200n * U18, pools: [pool("PoolA"), pool("poola")] }).amountOut > 0n, "two pools");
  });

  test("a seed price book that spells one feed twice, or carries a bad publishTime, is refused", () => {
    const p = { priceWad: WAD, publishTime: 1 };
    for (const twin of [FEED.toLowerCase(), upperDigits(FEED), bare(FEED), bare(FEED).toLowerCase()]) {
      assert.throws(() => createCascadeScheduler({ prices: { ...book(), [twin]: p } }), RangeError, twin);
    }
    for (const key of [" ", ` ${FEED}`, "usd "]) assert.throws(() => createCascadeScheduler({ prices: { [key]: p } }), RangeError);
    // a NaN publishTime would make `publishTime <= prev.publishTime` false for every later tick (NOT_NEWER bypassed)
    for (const publishTime of [NaN, 1.5, -1, "100", 10n, Infinity]) {
      assert.throws(() => createCascadeScheduler({ prices: { USD: { priceWad: WAD, publishTime } } }), RangeError, String(publishTime));
    }
    assert.equal(createCascadeScheduler({ prices: { USD: { priceWad: WAD } } }).price("USD").publishTime, 0);
  });

  test("packCascade refuses one borrower listed twice instead of keeping the first quote", () => {
    const cheap = { id: BORROWER, netProfitWei: 1n, gasUnits: 400_000n };
    const rich = { id: BORROWER.toLowerCase(), netProfitWei: 10n * WAD, gasUnits: 400_000n };
    assert.deepEqual(packCascade([rich], pack).positions, [rich.id]);
    for (const twin of [rich, { ...rich, id: BORROWER }, { ...rich, id: bare(BORROWER) }, { ...rich, id: upperDigits(BORROWER) }]) {
      assert.equal(packCascade([cheap, twin], pack), null, `1 wei must not win over 10 HYPE (${twin.id})`);
      assert.equal(packCascade([twin, cheap], pack), null, "whatever the order");
    }
    // the duplicate is refused even when one of the two could not be packed on its own
    assert.equal(packCascade([rich, { ...cheap, netProfitWei: 0n }], pack), null);
    assert.equal(packCascade([rich, { ...cheap, gasUnits: 10n ** 9n }], pack), null);
    assert.equal(packCascade([rich, { id: `0x${"cd".repeat(20)}`, ...size() }], pack).count, 2, "a different borrower still packs");
  });

  test("precomputeCascade refuses a duplicate borrower or crossing instead of picking one by position", () => {
    const one = { ...position(BORROWER), tag: "first" };
    const two = { ...position(BORROWER.toLowerCase()), tag: "second" };
    const crossing = (id) => ({ id, hfWadAfter: WAD / 2n });
    let sizedTimes = 0;
    const counting = () => (sizedTimes += 1, size());
    assert.throws(() => precomputeCascade({ crossings: [crossing(BORROWER)], borrowers: [one, two], size: counting }), RangeError);
    assert.throws(() => precomputeCascade({ crossings: [crossing(BORROWER)], borrowers: new Map([[one.id, one], [bare(two.id), two]]), size: counting }), RangeError);
    assert.throws(() => precomputeCascade({ crossings: [crossing(BORROWER), crossing(bare(BORROWER))], borrowers: [one], size: counting }), RangeError);
    assert.throws(() => precomputeCascade({ crossings: [crossing(BORROWER), crossing(BORROWER)], borrowers: [one], size: counting }), RangeError);
    assert.equal(sizedTimes, 0, "nothing is sized from an ambiguous input");
    // one spelling per side still matches across spellings; entries without an id are skipped, not duplicates of each other
    const ranked = precomputeCascade({
      crossings: [crossing(upperDigits(BORROWER)), crossing(""), crossing(` ${BORROWER}`), { hfWadAfter: 1n }],
      borrowers: [two, { id: "" }, { id: null }, null], size: counting,
    });
    assert.equal(sizedTimes, 1);
    assert.deepEqual(ranked.map((r) => r.id), [upperDigits(BORROWER)]);
  });

  test("a caller's price Map is re-keyed once: raw mixed-case keys price a borrower that spells the feed differently", () => {
    const prices = new Map([[FEED, { priceWad: 40n * WAD }], ["USD", { priceWad: WAD }]]);   // raw keys, as a caller builds it
    const expected = 100n * 40n * WAD * 8n / (10n * 3_000n);
    for (const spelling of [FEED, FEED.toLowerCase(), upperDigits(FEED), bare(FEED)]) {
      assert.equal(healthFactorWad(position("x", spelling), prices), expected, spelling);
    }
    assert.equal(healthFactorWad(position("x", "usd"), prices), null, "USD is not hex: usd is another (unpriced) feed");
    // one feed under two keys: which price applies would depend on the insertion order, so there is no HF
    assert.equal(healthFactorWad(position("x"), new Map([...prices, [FEED.toLowerCase(), { priceWad: 1n }]])), null);
    assert.equal(healthFactorWad(position("x"), new Map([...prices, [bare(FEED), { priceWad: 40n * WAD }]])), null);
    assert.equal(healthFactorWad(position("x"), new Map([...prices, [" pad", { priceWad: WAD }]])), null);
    assert.equal(healthFactorWad(position("x"), Object.fromEntries(prices)), null, "not a Map");
  });

  test("crossingMarket matches the moved feed under any spelling and re-prices the total debt once", () => {
    const b = { id: "b", collateral: [{ feedId: "COLL", amount: 10n, unit: 1n, thresholdWad: WAD }], debt: [{ feedId: FEED.toLowerCase(), amount: 4n, unit: 1n }] };
    const market = { protocol: "hyperlend", collateralPerDebtNumerator: 1n, collateralPerDebtDenominator: 1n, debtPriceBase: 100n, collateralPriceBase: 100n, totalDebtBase: 400n };
    const ctx = (feedId, prices) => crossingMarket(b, market, { hfWad: WAD / 2n, feedId, priceWad: 2n * WAD, previousPriceWad: WAD, prices });
    const canonical = new Map([[FEED.toLowerCase(), { priceWad: 2n * WAD }], ["COLL", { priceWad: WAD }]]);
    const exact = ctx(FEED.toLowerCase(), canonical);
    assert.equal(exact.debtPriceBase, 200n);
    assert.equal(exact.totalDebtBase, 800n);
    // a caller's Map keyed by the raw mixed-case id, the borrower spelling the feed lower-case, the tick a third way
    for (const key of [FEED, upperDigits(FEED), bare(FEED)]) {
      const raw = new Map([[key, { priceWad: 2n * WAD }], ["COLL", { priceWad: WAD }]]);
      for (const moved of [FEED, FEED.toLowerCase(), bare(FEED)]) assert.deepEqual(ctx(moved, raw), exact, `${key} / ${moved}`);
    }
    assert.equal(ctx("0xother", canonical).debtPriceBase, 100n, "another feed moves nothing");
    // fail closed, never a throw: one feed under two keys, or no price for the debt position
    assert.equal(ctx(FEED, new Map([...canonical, [FEED, { priceWad: 9n * WAD }]])), null);
    assert.equal(ctx(FEED, new Map([["COLL", { priceWad: WAD }]])), null);
  });

  test("ties are ordered by the canonical id, so the plan does not depend on how an id is spelled", () => {
    const [lo, hi] = [`0x${"0a".repeat(20)}`, `0x${"0B".repeat(20)}`];       // raw order: "0x0B…" < "0x0a…"; canonical: 0a < 0b
    assert.ok(byDensity({ id: lo, ...size() }, { id: hi, ...size() }) < 0);
    assert.equal(byDensity({ id: hi, ...size() }, { id: hi.toLowerCase(), ...size() }), 0);
    const s = createCascadeScheduler({ prices: book() });
    for (const id of [hi, lo]) s.upsert(position(id));
    assert.deepEqual(s.due(1, { peek: true }), [lo, hi]);
    const tick = planOracleTick(s, { feedId: FEED, newPrice: 37n * WAD, publishTime: 110 }, { nowSec: 111, size, pack: { ...pack, maxBatchCount: 1 } });
    assert.deepEqual(tick.crossings.map((c) => c.id), [lo, hi]);
    assert.deepEqual(tick.ranked.map((r) => r.id), [lo, hi]);
    assert.deepEqual(tick.batch.positions, [lo]);
  });

  test("splitSwap refuses one pool listed under two spellings (its depth would be counted twice)", () => {
    const POOL = `0x${"Cd".repeat(20)}`;
    const OTHER = `0x${"Ef".repeat(20)}`;
    const pool = (id) => ({ id, kind: "v2", reserveIn: 1_000n * U18, reserveOut: 40_000n * U6, feeBps: 30n });
    const once = splitSwap({ amountIn: 200n * U18, pools: [pool(POOL)] });
    assert.ok(once.amountOut > 0n);
    for (const twin of [POOL.toLowerCase(), upperDigits(POOL), bare(POOL), POOL]) {
      assert.equal(splitSwap({ amountIn: 200n * U18, pools: [pool(POOL), pool(twin)] }), null, twin);
    }
    assert.equal(splitSwap({ amountIn: 200n * U18, pools: [pool(POOL), pool(`${POOL} `)] }), null, "a padded id is not a pool");
    const hops = (a, b) => [[pool(a)], [{ id: b, kind: "v2", reserveIn: 40_000n * U6, reserveOut: 40_000n * U6, feeBps: 5n }]];
    assert.equal(splitSwap({ amountIn: 200n * U18, pools: [pool(POOL)], bridges: [{ id: "via", hops: hops(upperDigits(POOL), "h2") }] }), null,
      "the same pool inside a bridge hop");
    assert.equal(splitSwap({ amountIn: 200n * U18, pools: [pool(POOL)], bridges: [{ id: bare(POOL), hops: hops("h1", "h2") }] }), null, "a bridge id shadowing a pool id");
    assert.equal(splitSwap({ amountIn: 200n * U18, pools: [pool("p")], bridges: [{ id: OTHER, hops: hops("h1", "h2") }, { id: OTHER.toLowerCase(), hops: hops("h3", "h4") }] }), null);
    assert.equal(splitSwap({ amountIn: 200n * U18, pools: [pool("p")], bridges: [{ id: "b ", hops: hops("h1", "h2") }] }), null, "a padded bridge id");
    assert.equal(splitSwap({ amountIn: 200n * U18, pools: [pool("   ")] }), null, "a blank id names nothing");
    const two = splitSwap({ amountIn: 200n * U18, pools: [pool(POOL), pool(OTHER)] });
    assert.ok(two.amountOut > once.amountOut, "two DIFFERENT pools still split");
  });
});

// ------------------------------------------------------------------------------------------ oracle-push planner
const addr = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const [EXECUTOR, OPERATOR, ORACLE, POOL_ADDR, DEBT_TOKEN, COLL_TOKEN, LENDER, ROUTER] = Array.from({ length: 8 }, (_, i) => addr(i + 1));
const EXEC = new Interface([
  "function executeFlashSteps(uint8,address,address,uint256,(address target,address tokenIn,address tokenOut,uint8 mode,uint256 amountIn,uint256 patchOffset,bytes callData)[],address,uint256)",
  "function executeBatchSteps((address target,address tokenIn,address tokenOut,uint8 mode,uint256 amountIn,uint256 patchOffset,bytes callData)[],address,uint256)",
  "error InsufficientProfit(uint256 actualProfit,uint256 minProfit)",
]);
const NOW_MS = 10_000;
const tickAt = (priceWad) => ({ priceWad, publishedAtMs: NOW_MS - 100 });

/** One HyperLend position that a collateral price push (2 -> 1) takes under HF 1; every feed spelling is the caller's. */
function pushPlan({ collFeed, debtFeed, currentPricesWad, updatePrices }) {
  const collateral = { feed: collFeed, amount: 1_300n, unit: 1n, liquidationThresholdWad: 9n * WAD / 10n };
  const debt = { feed: debtFeed, amount: 1_200n, unit: 1n };
  const code = "0x6001";
  return buildOraclePushPlan({
    env: {}, executor: EXECUTOR, operator: OPERATOR, executorCodeHash: keccak256(code), oracleTarget: ORACLE,
    maxOracleAgeMs: 500, now: () => NOW_MS, gasLimit: 100_000n, minNetProfitWei: 1_000n, minProfitWei: 2_000n,
    readSnapshot: async () => ({
      borrower: addr(9), protocol: "hyperlend", currentHfWad: WAD, collateralPositions: [collateral], debtPositions: [debt],
      currentPricesWad, debtReserve: debt, collateralReserve: collateral, liquidationTarget: POOL_ADDR, debtToken: DEBT_TOKEN,
      collateralToken: COLL_TOKEN, amm: { reserveIn: 1_000n, reserveOut: 1_200n, feeBps: 30n },
      providers: [{ kind: "hyperlend", provider: POOL_ADDR, liquidity: 600n }, { kind: "morpho", provider: LENDER, liquidity: 600n }],
      profitUnit: 1n, profitUnitWei: 10n ** 16n, nativeUsdWad: 30n * WAD,
      market: {
        protocol: "hyperlend", debt: 1_200n, collateral: 1_300n, hfWad: 96n * WAD / 100n, dustDebt: 100n,
        collateralPerDebtNumerator: 1n, collateralPerDebtDenominator: 1n, liquidationBonusBps: 10_500n, protocolFeeBps: 0n,
      },
    }),
    readSignedUpdate: async () => ({ source: "redstone", target: ORACLE, calldata: "0x11223344", prices: updatePrices }),
    buildUnwind: () => [{ target: ROUTER, tokenIn: COLL_TOKEN, tokenOut: DEBT_TOKEN, mode: 0, amountIn: 0n, patchOffset: 4n, callData: `0x55667788${"00".repeat(32)}` }],
    rpc: { async call(method, params) {
      if (method === "eth_chainId") return "0x3e7";
      if (method === "eth_getBlockByNumber") return { hash: `0x${"ab".repeat(32)}`, baseFeePerGas: "0x3b9aca00" };
      if (method === "eth_getCode") return code;
      const { args, name } = EXEC.parseTransaction(params[0]);
      const minProfit = (name === "executeFlashSteps" ? args.slice(4) : args)[2];
      if (minProfit !== (1n << 256n) - 1n) return "0x";
      throw Object.assign(new Error("execution reverted"), { data: EXEC.encodeErrorResult("InsufficientProfit", [12n, minProfit]) });
    } },
  });
}

describe("oracle-push planner: feed ids are compared canonically", () => {
  const COLL = `0x${"Fe".repeat(32)}`;
  const DEBT = `0x${"Dd".repeat(32)}`;
  const [coll, debt] = [COLL.toLowerCase(), DEBT.toLowerCase()];
  const canonical = () => pushPlan({ collFeed: coll, debtFeed: debt, currentPricesWad: { [coll]: 2n * WAD, [debt]: WAD }, updatePrices: { [coll]: tickAt(WAD) } });

  test("scheduler.prices() (canonical keys) prices a snapshot that spells its feeds in mixed case", async () => {
    const plan = await canonical();
    assert.ok(plan && plan.expectedNetProfitWei > 0n, "the all-lower-case spelling plans");
    const s = createCascadeScheduler({ prices: { [COLL]: { priceWad: 2n * WAD, publishTime: 1 }, [DEBT]: { priceWad: WAD, publishTime: 1 } } });
    const currentPricesWad = Object.fromEntries([...s.prices()].map(([feed, p]) => [feed, p.priceWad]));
    assert.deepEqual(await pushPlan({ collFeed: COLL, debtFeed: DEBT, currentPricesWad, updatePrices: { [COLL]: tickAt(WAD) } }), plan);
  });

  test("an update is matched to the snapshot feed under any spelling (lower case, upper case, no 0x)", async () => {
    const plan = await canonical();
    const currentPricesWad = { [COLL]: 2n * WAD, [DEBT]: WAD };
    for (const key of [coll, upperDigits(COLL), bare(COLL), bare(COLL).toLowerCase()]) {
      assert.deepEqual(await pushPlan({ collFeed: COLL, debtFeed: DEBT, currentPricesWad, updatePrices: { [key]: tickAt(WAD) } }), plan, key);
    }
    assert.deepEqual(await pushPlan({ collFeed: bare(COLL), debtFeed: upperDigits(DEBT), currentPricesWad, updatePrices: { [COLL]: tickAt(WAD) } }), plan);
  });

  test("a multi-feed update writes the pushed price to the key that is read, never to an unused spelling", async () => {
    const both = (collKey, debtKey) => ({ [debtKey]: tickAt(WAD), [collKey]: tickAt(WAD) });
    const plan = await pushPlan({ collFeed: coll, debtFeed: debt, currentPricesWad: { [coll]: 2n * WAD, [debt]: WAD }, updatePrices: both(coll, debt) });
    assert.ok(plan, "the pushed collateral price (1) is the one read, not the stale 2");
    assert.deepEqual(await pushPlan({ collFeed: COLL, debtFeed: DEBT, currentPricesWad: { [COLL]: 2n * WAD, [DEBT]: WAD }, updatePrices: both(coll, DEBT) }), plan);
  });

  test("one feed spelled twice in the update or in the current prices gives no plan (which value applies is ambiguous)", async () => {
    const currentPricesWad = { [COLL]: 2n * WAD, [DEBT]: WAD };
    const args = { collFeed: COLL, debtFeed: DEBT, currentPricesWad, updatePrices: { [COLL]: tickAt(WAD) } };
    assert.ok(await pushPlan(args));
    for (const twin of [coll, upperDigits(COLL), bare(COLL)]) {
      assert.equal(await pushPlan({ ...args, updatePrices: { [COLL]: tickAt(WAD), [twin]: tickAt(3n * WAD) } }), null, `update: ${twin}`);
      assert.equal(await pushPlan({ ...args, updatePrices: { [twin]: tickAt(3n * WAD), [COLL]: tickAt(WAD) } }), null, "whatever the order");
      assert.equal(await pushPlan({ ...args, currentPricesWad: { ...currentPricesWad, [twin]: 5n * WAD } }), null, `current: ${twin}`);
    }
    assert.equal(await pushPlan({ ...args, updatePrices: { [COLL]: tickAt(WAD), [` ${DEBT}`]: tickAt(WAD) } }), null, "a padded key is not a feed");
    assert.equal(await pushPlan({ ...args, collFeed: ` ${COLL}` }), null, "a padded snapshot feed is not a feed");
  });
});

// ------------------------------------------------------------------------- canonical inputs: output is unchanged
const json = (value) => JSON.stringify(value, (_k, v) => (typeof v === "bigint" ? `${v}n` : v instanceof Map ? [...v] : v));

describe("inputs that were already canonical plan exactly as before", () => {
  test("lower-case 0x ids: the scheduler, the cascade, the router and the oracle-push plan are byte-identical", async () => {
    const F = (c) => `0x${c.repeat(32)}`;
    const [hype, usd, btc] = [F("fe"), F("dd"), F("b7")];
    const R = 10n ** 9n;
    const v2 = (id, reserveIn, reserveOut) => ({ id, kind: "v2", reserveIn, reserveOut, feeBps: 30n });
    const opportunity = (collateral, debtAmount, gasUnits, tag) => ({
      market: { protocol: "hyperlend", debt: debtAmount, collateral, hfWad: 90n * WAD / 100n, dustDebt: 0n, collateralPerDebtNumerator: 1n,
        collateralPerDebtDenominator: 1n, liquidationBonusBps: 10_500n, protocolFeeBps: 0n },
      amm: { reserveIn: R, reserveOut: R, feeBps: 30n }, providers: [{ kind: "morpho", provider: LENDER, liquidity: 10n ** 12n }],
      baseGasCost: 0n, gasUnits, profitUnit: 1n, profitUnitWei: 10n ** 9n,
      routing: { pools: [v2(addr(0xa0 + tag), R, R), v2(addr(0xb0 + tag), R, R)] },
    });
    const borrower = (n, collateralAmount, extra = {}) => ({
      id: addr(0x1000 + n), protocol: "hyperlend",
      collateral: [{ feedId: hype, amount: collateralAmount, unit: 1n, thresholdWad: 80n * WAD / 100n }],
      debt: [{ feedId: usd, amount: 3_200n, unit: 1n }], ...extra,
    });
    const out = {};
    const s = createCascadeScheduler({ prices: { [hype]: { priceWad: 40n * WAD, publishTime: 1_000 }, [usd]: { priceWad: WAD, publishTime: 1_000 }, [btc]: { priceWad: 9n * WAD } } });
    out.upserts = [
      s.upsert(borrower(3, 101n, { opportunity: opportunity(20_000_000n, 18_000_000n, 900_000n, 1) })),
      s.upsert(borrower(1, 102n, { opportunity: opportunity(2_000_000n, 1_800_000n, 400_000n, 2) })),
      s.upsert(borrower(2, 102n, { opportunity: opportunity(2_000_000n, 1_800_000n, 400_000n, 3) })),
      s.upsert(borrower(4, 200n, { opportunity: opportunity(2_000_000n, 1_800_000n, 400_000n, 4) })),
      s.upsert({ ...borrower(5, 1n), collateral: [{ feedId: btc, amount: 1n, unit: 1n, thresholdWad: WAD }] }),
    ];
    out.tiers = s.tiers();
    out.due = [s.due(7, { peek: true }), s.due(7), s.due(8)];
    out.rejected = [
      s.onOracleUpdate({ feedId: hype, newPrice: 30n * WAD, publishTime: 1_000 }, { nowSec: 1_002 }),
      s.onOracleUpdate({ feedId: hype, newPrice: 30n * WAD, publishTime: 900 }, { nowSec: 1_002 }),
    ];
    out.tick = planOracleTick(s, { feedId: hype, newPrice: 38n * WAD, publishTime: 1_001 }, {
      nowSec: 1_002, pack: { maxBatchCount: 4, maxBatchGas: 1_800_000n, blockGasLimit: 2_000_000n, priorityFeeWei: 1n },
    });
    out.book = s.prices();
    out.get = s.get(addr(0x1001));
    out.hf = healthFactorWad(borrower(9, 150n), s.prices());
    const cands = [1, 2, 3, 4].map((n) => ({ id: addr(0x2000 + n), netProfitWei: 5n * WAD, gasUnits: 400_000n }));
    out.pack = packCascade(cands, { maxBatchCount: 3, maxBatchGas: 1_800_000n, blockGasLimit: 2_000_000n });
    out.ranked = precomputeCascade({ crossings: cands.map(({ id }) => ({ id, hfWadAfter: WAD / 2n })), borrowers: cands.map(({ id }) => ({ id })), size });
    out.crossing = crossingMarket(
      { id: addr(7), collateral: [{ feedId: hype, amount: 10n, unit: 1n, thresholdWad: WAD }], debt: [{ feedId: usd, amount: 4n, unit: 1n }] },
      { protocol: "hyperlend", collateralPerDebtNumerator: 1n, collateralPerDebtDenominator: 1n, debtPriceBase: 100n, collateralPriceBase: 100n, totalDebtBase: 400n },
      { hfWad: WAD / 2n, feedId: usd, priceWad: 2n * WAD, previousPriceWad: WAD, prices: new Map([[usd, { priceWad: 2n * WAD }], [hype, { priceWad: WAD }]]) },
    );
    out.split = splitSwap({
      amountIn: 300_000_000n, pools: [v2(addr(0xc1), R, R), v2(addr(0xc2), 2n * R, 2n * R)],
      bridges: [{ id: addr(0xc3), via: addr(0xc4), hops: [[v2(addr(0xc5), R, R)], [v2(addr(0xc6), R, R)]] }],
    });
    out.push = await pushPlan({ collFeed: hype, debtFeed: usd, currentPricesWad: { [hype]: 2n * WAD, [usd]: WAD }, updatePrices: { [hype]: tickAt(WAD) } });
    assert.equal(out.tick.batch.count, 3, "the scenario packs a real batch");
    assert.ok(out.tick.ranked.some((r) => r.route), "and uses the split router");
    assert.ok(out.split.legs.length > 1 && out.push && out.pack.count === 3 && out.crossing.totalDebtBase === 800n);
    // SHA-256 of the planner output at 3fbf8025 (before the canonical rule changed): any drift on canonical input fails here
    assert.equal(crypto.createHash("sha256").update(json(out)).digest("hex"), "02860f0dd6d4f29dc5c2d038d1302a3eff356e42d6dbc899431c09faf00060c5");
  });
});

describe("README_DEPLOY.md documents what an operator must set", () => {
  const read = (rel) => fs.readFileSync(path.join(KIT, rel), "utf-8");
  const readme = read("README_DEPLOY.md");
  const documented = new Set([...`${readme}\n${read("env.example")}`.matchAll(/\bAPEX_[A-Z0-9_]*[A-Z0-9]\b/g)].map((m) => m[0]));
  const sources = [".", "v3"].flatMap((dir) => fs.readdirSync(path.join(KIT, dir)).filter((f) => f.endsWith(".mjs")).map((f) => path.join(dir, f)));
  const at = readme.indexOf("## v3 fast layer");
  const v3 = readme.slice(at, readme.indexOf("\n## ", at + 1));
  const block = v3.slice(v3.indexOf("```") + 3, v3.lastIndexOf("```"));
  const flat = v3.replace(/\s+/g, " ");

  test("every arming switch, key, endpoint, address and code-loading path the kit reads is in env.example or the README", () => {
    const SENSITIVE = /_(ARMED|KEY|URL|URLS|ADDRESS|CONTRACT|MODULE)$/;
    const missing = new Map();
    for (const rel of sources) {
      for (const [name] of read(rel).matchAll(/\bAPEX_[A-Z0-9_]*[A-Z0-9]\b/g)) {
        if (SENSITIVE.test(name) && !documented.has(name)) missing.set(name, rel);
      }
    }
    assert.deepEqual([...missing].map(([name, rel]) => `${name} (${rel})`), [], "undocumented settings an operator could not find");
    assert.ok(sources.length >= 20, "the scan saw the kit and its v3 layer");
  });

  test("the v3 section states the two-switch rule, the v2.5 / v3 exclusion, the kill switch and that v3 is not in the bundle", () => {
    assert.ok(at > 0, "README_DEPLOY.md has a v3 section");
    for (const needle of [
      "`APEX_MEV_V3_LIVE_ARMED=1` AND\n  `APEX_MEV_LIVE_ARMED=1`", "`APEX_MEV_V3_LIVE_ARMED=1` AND `APEX_FELIX_LIVE_ARMED=1`",
      "Run v2.5 or v3 on a key, never both", "state/paper/mev_bot_v3/HALT", "state/paper/GLOBAL_HALT", "not in the frozen bundle",
      "v3_pending_tx.json", "do not arm yet", "LIVE_ORDER_CAPABLE = false",
    ]) assert.ok(v3.includes(needle), `v3 section mentions: ${needle}`);
    // the template block ships every switch at 0 and never a value that arms
    const armed = [...block.matchAll(/^(APEX_[A-Z0-9_]*ARMED)=(.*)$/gm)];
    assert.ok(armed.length >= 2);
    for (const [, name, value] of armed) assert.equal(value.trim(), "0", `${name} ships disarmed`);
  });

  test("the Rust kernel switches are described as the code reads them: APEX_NAPI_DISABLE=1 is the one that covers all", async () => {
    // the code: the local sizer (v3_fast_keeper.mjs) honours APEX_NAPI_DISABLE only; APEX_RUST_CORE=0 does not stop it
    const loaded = [];
    const importer = async (p) => (loaded.push(p), {});
    assert.equal((await loadNapiSizer({ env: { APEX_RUST_CORE: "0" }, modulePath: "kernel", exists: () => true, importer })).reason, "NAPI_API_MISSING");
    assert.equal(loaded.length, 1, "APEX_RUST_CORE=0: the sizer still loads the native module");
    assert.equal((await loadNapiSizer({ env: { APEX_NAPI_DISABLE: "1" }, modulePath: "kernel", exists: () => true, importer })).reason, "NAPI_DISABLED");
    assert.equal(loaded.length, 1, "APEX_NAPI_DISABLE=1: nothing is loaded");
    const readers = (name) => sources.filter((rel) => rel.startsWith("v3") && new RegExp(`env\\??\\.${name}\\b`).test(read(rel))).map((rel) => path.basename(rel)).sort();
    assert.deepEqual(readers("APEX_RUST_CORE"), ["atom_oev_solver.mjs", "v3_felix_ws_keeper.mjs"]);
    assert.deepEqual(readers("APEX_NAPI_DISABLE"), ["atom_oev_solver.mjs", "v3_felix_ws_keeper.mjs", "v3_local_sizer.mjs"]);
    // the README says exactly that, and no longer offers APEX_RUST_CORE=0 as an equivalent off switch
    assert.ok(!/`APEX_NAPI_DISABLE=1` or `APEX_RUST_CORE=0`/.test(flat));
    assert.ok(flat.includes("`APEX_NAPI_DISABLE=1` switches off every one of them"));
    assert.ok(flat.includes("`APEX_RUST_CORE=0` switches off only the last two: the local sizer does not read it"));
  });

  test("the v3 template block, copied verbatim into the environment, changes no default and breaks no command", () => {
    const env = dotenv.parse(block);
    assert.ok(Object.keys(env).length >= 6, "the block was parsed");
    assert.ok(!("APEX_V3_DEPLOY_RPC_URL" in env), "the deploy URL ships commented out: an empty value would override the fallback");
    assert.match(block, /^# APEX_V3_DEPLOY_RPC_URL=\S/m, "but it is still shown");
    const HYPE_RPC = "https://rpc.example-hyperevm.xyz/evm";
    const deploy = (extra) => validateDeployConfig({ env: { ...env, APEX_HYPEREVM_RPC_URL: HYPE_RPC, ...extra }, broadcast: true });
    assert.ok(!deploy({}).errors.some((e) => e.startsWith("RPC_URL_MISSING")), "the documented default (APEX_HYPEREVM_RPC_URL) applies");
    assert.equal(deploy({}).config.rpcUrl, HYPE_RPC);
    // the code fact the README warns about: an EMPTY value is not "unset"
    assert.ok(deploy({ APEX_V3_DEPLOY_RPC_URL: "" }).errors.some((e) => e.startsWith("RPC_URL_MISSING")));
    assert.ok(flat.includes("it overrides the fallback and --broadcast fails with RPC_URL_MISSING"));
    // every value the block leaves empty keeps the code's default
    const defaults = loadV3Config({});
    assert.deepEqual(loadV3Config(env), defaults);
    assert.equal(defaults.minProfitUsd, null);
    assert.equal(defaults.gasFloorWei, 5n * 10n ** 17n);
    // deploy_v3_and_atom.mjs and atom_oev_solver.mjs never load mev_bot/.env, and the README says so
    for (const rel of ["v3/deploy_v3_and_atom.mjs", "v3/atom_oev_solver.mjs"]) assert.ok(!/dotenv/.test(read(rel)), rel);
    for (const rel of ["v3/v3_fast_keeper.mjs", "v3/v3_felix_ws_keeper.mjs"]) assert.ok(/dotenv/.test(read(rel)), rel);
    assert.ok(flat.includes("do not: they read only the shell environment"));
  });
});
