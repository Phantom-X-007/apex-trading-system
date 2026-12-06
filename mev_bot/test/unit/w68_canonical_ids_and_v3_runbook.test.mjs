// W68 mev_bot audit: (1) the v3 planners compare borrower / feed / pool ids by a canonical key, so one object under two
// spellings (address case, stray whitespace) is never tracked, sized, packed or quoted twice and never slips past the
// NOT_NEWER rule; (2) README_DEPLOY.md is the operator's reference for the v3 layer (env.example is sealed and lists none
// of its switches): every arming switch, key, endpoint, address and code-loading path the kit reads is documented.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test, { describe } from "node:test";
import { fileURLToPath } from "node:url";
import {
  createCascadeScheduler, crossingMarket, healthFactorWad, packCascade, planOracleTick, precomputeCascade,
} from "../../v3/v3_cascade_scheduler.mjs";
import { canonicalId, splitSwap } from "../../v3/v3_split_swap_router.mjs";

const KIT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const WAD = 10n ** 18n;
const U18 = 10n ** 18n;
const U6 = 10n ** 6n;
const BORROWER = `0x${"Ab".repeat(20)}`;                 // one borrower; its other spellings are below
const FEED = `0x${"Fe".repeat(32)}`;                     // a bytes32 feed id as an on-chain config spells it
const position = (id, feedId = FEED) => ({
  id, protocol: "hyperlend",
  collateral: [{ feedId, amount: 100n * U18, unit: U18, thresholdWad: 8n * WAD / 10n }],
  debt: [{ feedId: "USD", amount: 3_000n * U6, unit: U6 }],
});
const book = () => ({ [FEED]: { priceWad: 40n * WAD, publishTime: 100 }, USD: { priceWad: WAD, publishTime: 100 } });
const size = () => ({ netProfitWei: 5n * WAD, gasUnits: 400_000n });
const pack = { maxBatchGas: 1_800_000n, blockGasLimit: 2_000_000n };

describe("canonical ids: one borrower, one feed, one pool, whatever the spelling", () => {
  test("canonicalId trims and lower-cases strings and is empty for everything else", () => {
    assert.equal(canonicalId(` ${BORROWER}\n`), BORROWER.toLowerCase());
    for (const bad of [null, undefined, 7, 7n, {}, "", "   "]) assert.equal(canonicalId(bad), "");
  });

  test("a borrower upserted under two spellings is tracked, crossed, sized and packed ONCE", () => {
    const s = createCascadeScheduler({ prices: book() });
    s.upsert(position(BORROWER));
    s.upsert(position(BORROWER.toLowerCase()));
    s.upsert(position(` ${BORROWER.toUpperCase().replace("0X", "0x")} `));
    assert.deepEqual(s.tiers(), { hot: 0, warm: 1, cold: 0 });
    assert.equal(s.due(1).length, 1);
    const tick = planOracleTick(s, { feedId: FEED, newPrice: 37n * WAD, publishTime: 110 }, { nowSec: 111, size, pack });
    assert.equal(tick.crossings.length, 1);
    assert.equal(tick.ranked.length, 1);
    assert.equal(tick.batch.count, 1, "the position is liquidated once: a second leg would revert the whole batch");
    assert.equal(tick.batch.totalNetProfitWei, 5n * WAD, "its profit is counted once");
    // every spelling reaches the same entry, and remove() takes any of them
    assert.equal(s.get(BORROWER).hfWad, s.get(BORROWER.toLowerCase()).hfWad);
    assert.equal(s.remove(BORROWER.toLowerCase()), true);
    assert.equal(s.get(BORROWER), null);
  });

  test("NOT_NEWER cannot be evaded by re-spelling the feed id, and a re-spelled tick still re-prices the borrower", () => {
    const s = createCascadeScheduler({ prices: book() });
    s.upsert(position(BORROWER));
    const fresh = s.onOracleUpdate({ feedId: FEED.toLowerCase(), newPrice: 37n * WAD, publishTime: 110 }, { nowSec: 111 });
    assert.equal(fresh.accepted, true);
    assert.equal(fresh.crossings.length, 1, "the borrower's feed moved: it is re-priced under any spelling of the id");
    assert.equal(fresh.previousPriceWad, 40n * WAD, "the previous price is the seeded one, not 'no price'");
    for (const spelling of [FEED, FEED.toLowerCase(), ` ${FEED}`]) {
      const older = s.onOracleUpdate({ feedId: spelling, newPrice: 1n * WAD, publishTime: 105 }, { nowSec: 111 });
      assert.equal(older.accepted, false);
      assert.equal(older.reason, "NOT_NEWER");
    }
    assert.equal(s.price(FEED).priceWad, 37n * WAD, "the older tick never replaced the newer price");
    assert.equal(s.price(FEED.toLowerCase()).publishTime, 110);
    assert.equal(healthFactorWad(position("x", FEED.toLowerCase()), s.prices()), healthFactorWad(position("x", FEED), s.prices()));
  });

  test("a seed price book that spells one feed twice is refused (which price is on chain is ambiguous)", () => {
    assert.throws(() => createCascadeScheduler({ prices: { ...book(), [FEED.toLowerCase()]: { priceWad: WAD, publishTime: 1 } } }), RangeError);
    assert.throws(() => createCascadeScheduler({ prices: { " ": { priceWad: WAD, publishTime: 1 } } }), RangeError);
  });

  test("packCascade and precomputeCascade dedupe by the canonical id", () => {
    const cands = [BORROWER, BORROWER.toLowerCase(), ` ${BORROWER}`].map((id) => ({ id, ...size() }));
    const batch = packCascade(cands, pack);
    assert.equal(batch.count, 1);
    assert.deepEqual(batch.positions, [BORROWER], "the first spelling is the one reported");
    assert.equal(packCascade([...cands, { id: `0x${"cd".repeat(20)}`, ...size() }], pack).count, 2, "a different borrower still packs");
    let sizedTimes = 0;
    const ranked = precomputeCascade({
      crossings: [{ id: BORROWER, hfWadAfter: WAD / 2n }, { id: BORROWER.toLowerCase(), hfWadAfter: WAD / 2n }],
      borrowers: [position(BORROWER.toLowerCase())], size: () => (sizedTimes += 1, size()),
    });
    assert.equal(sizedTimes, 1);
    assert.equal(ranked.length, 1);
  });

  test("crossingMarket matches the moved feed under any spelling and re-prices the total debt once", () => {
    const b = { id: "b", collateral: [{ feedId: "COLL", amount: 10n, unit: 1n, thresholdWad: WAD }], debt: [{ feedId: FEED, amount: 4n, unit: 1n }] };
    const market = { protocol: "hyperlend", collateralPerDebtNumerator: 1n, collateralPerDebtDenominator: 1n, debtPriceBase: 100n, collateralPriceBase: 100n, totalDebtBase: 400n };
    const prices = new Map([[canonicalId(FEED), { priceWad: 2n * WAD }], ["coll", { priceWad: WAD }]]);
    const ctx = (feedId) => crossingMarket(b, market, { hfWad: WAD / 2n, feedId, priceWad: 2n * WAD, previousPriceWad: WAD, prices });
    const exact = ctx(canonicalId(FEED));
    assert.equal(exact.debtPriceBase, 200n);
    assert.equal(exact.totalDebtBase, 800n);
    assert.deepEqual(ctx(FEED), exact, "the same feed spelled as the borrower spells it");
    assert.equal(ctx("0xother").debtPriceBase, 100n, "another feed moves nothing");
  });

  test("splitSwap refuses one pool listed under two spellings (its depth would be counted twice)", () => {
    const POOL = `0x${"Cd".repeat(20)}`;
    const pool = (id) => ({ id, kind: "v2", reserveIn: 1_000n * U18, reserveOut: 40_000n * U6, feeBps: 30n });
    const once = splitSwap({ amountIn: 200n * U18, pools: [pool(POOL)] });
    assert.ok(once.amountOut > 0n);
    assert.equal(splitSwap({ amountIn: 200n * U18, pools: [pool(POOL), pool(POOL.toLowerCase())] }), null);
    assert.equal(splitSwap({ amountIn: 200n * U18, pools: [pool(POOL), pool(`${POOL} `)] }), null);
    const hops = (a, b) => [[pool(a)], [{ id: b, kind: "v2", reserveIn: 40_000n * U6, reserveOut: 40_000n * U6, feeBps: 5n }]];
    assert.equal(splitSwap({ amountIn: 200n * U18, pools: [pool(POOL)], bridges: [{ id: "via", hops: hops(POOL.toUpperCase().replace("0X", "0x"), "h2") }] }), null,
      "the same pool inside a bridge hop");
    assert.equal(splitSwap({ amountIn: 200n * U18, pools: [pool("PoolA")], bridges: [{ id: "poola", hops: hops("h1", "h2") }] }), null, "a bridge id shadowing a pool id");
    assert.equal(splitSwap({ amountIn: 200n * U18, pools: [pool("p")], bridges: [{ id: "B", hops: hops("h1", "h2") }, { id: "b ", hops: hops("h3", "h4") }] }), null);
    assert.equal(splitSwap({ amountIn: 200n * U18, pools: [pool("   ")] }), null, "a blank id names nothing");
    const two = splitSwap({ amountIn: 200n * U18, pools: [pool(POOL), pool(`0x${"ef".repeat(20)}`)] });
    assert.ok(two.amountOut > once.amountOut, "two DIFFERENT pools still split");
  });
});

describe("README_DEPLOY.md documents what an operator must set", () => {
  const read = (rel) => fs.readFileSync(path.join(KIT, rel), "utf-8");
  const readme = read("README_DEPLOY.md");
  const documented = new Set([...`${readme}\n${read("env.example")}`.matchAll(/\bAPEX_[A-Z0-9_]*[A-Z0-9]\b/g)].map((m) => m[0]));
  const sources = [".", "v3"].flatMap((dir) => fs.readdirSync(path.join(KIT, dir)).filter((f) => f.endsWith(".mjs")).map((f) => path.join(dir, f)));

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
    const at = readme.indexOf("## v3 fast layer");
    assert.ok(at > 0, "README_DEPLOY.md has a v3 section");
    const v3 = readme.slice(at, readme.indexOf("\n## ", at + 1));
    for (const needle of [
      "`APEX_MEV_V3_LIVE_ARMED=1` AND\n  `APEX_MEV_LIVE_ARMED=1`", "`APEX_MEV_V3_LIVE_ARMED=1` AND `APEX_FELIX_LIVE_ARMED=1`",
      "Run v2.5 or v3 on a key, never both", "state/paper/mev_bot_v3/HALT", "state/paper/GLOBAL_HALT", "not in the frozen bundle",
      "v3_pending_tx.json", "do not arm yet", "LIVE_ORDER_CAPABLE = false",
    ]) assert.ok(v3.includes(needle), `v3 section mentions: ${needle}`);
    // the template block ships every switch at 0 and never a value that arms
    const block = v3.slice(v3.indexOf("```") + 3, v3.lastIndexOf("```"));
    const armed = [...block.matchAll(/^(APEX_[A-Z0-9_]*ARMED)=(.*)$/gm)];
    assert.ok(armed.length >= 2);
    for (const [, name, value] of armed) assert.equal(value.trim(), "0", `${name} ships disarmed`);
  });
});
