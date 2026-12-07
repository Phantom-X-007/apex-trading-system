// W69 (lane-b): the registry sizer's inputs are sound, fail closed. Fully offline, disarmed.
//
//  1. A Cetus CLMM leg quotes only inside the price range its tick state is KNOWN for: the current tick-spacing range
//     when no tick node was read, further only by positive proof from tick skip-list nodes read in the same batch.
//  2. The route floor is profit NET of gas (the keeper's gas budget, in the settle token); no gas read -> NO_GAS_PRICE.
//  3. A search that stops before its optimality tolerance is refused (NOT_CONVERGED).
//
// test/fixtures/cetus_vsui_ticks.json is the real Cetus vSUI/SUI pool and all 173 of its tick nodes, recorded read-only
// from Sui mainnet at ONE checkpoint. Its on-chain `sqrt_price` per tick and its node object ids are the references
// the tick math and the dynamic-field id derivation are checked against.
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import { normalizeSuiAddress } from '../../sui_bcs_ptb.mjs';
import { blake2b256 } from '../../sui_ed25519_signer.mjs';
import * as optimizer from '../../sui_flashloan_optimizer.mjs';
import { createSuiKeeper, loadSuiConfig } from '../../sui_keeper.mjs';
import * as producerMod from '../../sui_live_candidate_producer.mjs';
import * as decoder from '../../sui_pool_snapshot_decoder.mjs';
import { MAX_OBJECTS_PER_QUERY, ReferenceGasPriceCache } from '../../sui_rpc.mjs';
import { SAMPLE_NOW_MS, createSuiSampleFixture } from '../../sui_sample_fixture.mjs';

const { createSuiLiveCandidateProducer, validateSuiRouteRegistry } = producerMod;

const { quoteMultiHopCycle, quoteSuiClmmSwap, waterFillSuiFlashloan, optimizeSuiFlashloan } = optimizer;
const S = 1_000_000_000n; // MIST per SUI
const TICK_BOUND = 443_636n;
const addr = (byte) => normalizeSuiAddress(`0x${byte.repeat(32)}`);
const SUI = '0x2::sui::SUI';
const DEEPBOOK_PKG = addr('d1');
const DEX_PKG = addr('d2');
const LST_PKG = addr('d3');
const USDC = `${addr('e1')}::usdc::USDC`;
const LST = `${LST_PKG}::lst::LST`;
const FLASH = addr('a1');
const DEX = addr('a3');
const STAKING = addr('a4');
const GAS = { referenceGasPrice: '750', gasBudgetMist: '50000000' }; // the keeper defaults: 0.05 SUI budget

const fixture = JSON.parse(readFileSync(new URL('../fixtures/cetus_vsui_ticks.json', import.meta.url), 'utf8'));
const POOL = fixture.pool.objectId;
const option = (v) => ({ is_none: v === null, v: v ?? '0' });
const nodeRow = ([objectId, version, digest, score, nexts, prev, bits, sqrtPrice, netBits, gross]) => ({
  objectId, version, digest, owner: { kind: 'ObjectOwner' }, type: fixture.nodeType,
  json: { id: objectId, name: score, value: { score, nexts: nexts.map(option), prev: option(prev), value: { index: { bits }, sqrt_price: sqrtPrice, liquidity_net: { bits: netBits }, liquidity_gross: gross } } },
});
const NODES = fixture.nodes.map(nodeRow);
const nodeAt = (score) => NODES.find((row) => row.json.value.score === String(score));
const tickOf = (row) => row.json.value.value;
const CURRENT_SCORE = BigInt(fixture.pool.json.current_tick_index.bits) + TICK_BOUND; // tick 681
const ABOVE = NODES.filter((row) => BigInt(row.json.value.score) > CURRENT_SCORE); // ascending
const FIRST_ABOVE = ABOVE[0]; // tick 682: the first initialized tick a SUI -> vSUI swap reaches
const P_FIRST_ABOVE = BigInt(tickOf(FIRST_ABOVE).sqrt_price); // its ON-CHAIN sqrt price, not ours
const RESERVE_VSUI = BigInt(fixture.pool.json.coin_a);
const sharedRow = (objectId, isv, type, json) => ({ objectId, version: '900', digest: 'Fixture1111111111111111111111111111111111111', owner: { kind: 'Shared', initialSharedVersion: String(isv) }, type, json });

// A discount route on the REAL pool: borrow SUI, buy vSUI on Cetus (SUI is coin B, so b -> a), redeem at `rate`.
function realChain({ flashSui = 10_000_000n, rate = 1_080_000n, nodes = NODES } = {}) {
  return new Map([
    [FLASH, sharedRow(FLASH, 11, `${DEEPBOOK_PKG}::pool::Pool<${SUI}, ${USDC}>`, { vault: { base_balance: String(flashSui * S) } })],
    [STAKING, sharedRow(STAKING, 14, `${LST_PKG}::staking::Staking`, { rate_num: String(rate), rate_den: '1000000' })],
    [POOL, structuredClone(fixture.pool)],
    ...nodes.map((row) => [row.objectId, row]),
  ]);
}
const stage = (target, inputType, outputType, object) => ({ inputType, outputType, calls: [{ target, args: [{ object }, '$coin'] }] });
function route({ id = 'sized', dex = DEX, legs, minProfitUnits = '50000000', flash = {}, valuation } = {}) {
  return {
    id, kind: 'lst', protocol: 'volo', dex: 'cetus', direction: 'discount',
    flash: { packageId: DEEPBOOK_PKG, poolId: FLASH, baseType: SUI, quoteType: USDC, side: 'base', amounts: ['1000000000'], ...flash },
    stages: { swap: stage(`${DEX_PKG}::pool::swap`, SUI, LST, dex), conversion: stage(`${LST_PKG}::staking::redeem`, LST, SUI, STAKING) },
    minProfitUnits, sizing: { legs }, ...(valuation ? { valuation } : {}),
  };
}
const registry = (...routes) => validateSuiRouteRegistry({ schema: 'apex.sui_mev_bot.route_registry.v1', routes });
const LINEAR = { kind: 'linear', rateNum: { object: STAKING, path: 'rate_num' }, rateDen: { object: STAKING, path: 'rate_den' } };
const REAL_ROUTE = () => registry(route({ dex: POOL, legs: [{ kind: 'clmm', object: POOL, aToB: false, venue: 'cetus' }, LINEAR] }));

function mockRpc(objects) {
  const requested = [];
  return { requested, multiGetObjects: async (ids) => { requested.push(ids); return ids.map((id) => structuredClone(objects.get(id) ?? null)); } };
}
async function ticks(reg, objects, count, gas = GAS) {
  const producer = createSuiLiveCandidateProducer({ registry: reg });
  const rpc = mockRpc(objects);
  let entries = [];
  for (let i = 0; i < count; i += 1) entries = await producer.produce({ rpc, checkpoint: 42n, checkpointMs: SAMPLE_NOW_MS - 10, ...(gas ? { gas } : {}) });
  return { entries, describe: producer.describe(), requested: rpc.requested, producer, rpc };
}
// The base tree's own unbounded decode: constant liquidity, valid INSIDE the current tick range only.
const constantLiquidityPool = () => decoder.decodeClmmPoolSnapshot(structuredClone(fixture.pool), { venue: 'cetus', aToB: false, expectedObjectId: POOL });

// ---------------------------------------------------------------------------------------------------------------
// 1. CLMM legs never quote past their known tick range
// ---------------------------------------------------------------------------------------------------------------

test('the probe over-quote: a route on the real pool is sized inside the current tick range, never past it (fails on the base)', async () => {
  // The investigation's probe: 10M SUI through the pool row alone "buys" millions of vSUI from a pool holding ~17k.
  const probe = quoteSuiClmmSwap(10_000_000n * S, constantLiquidityPool());
  assert.ok(probe.amountOut > 400n * RESERVE_VSUI && !probe.exhausted, 'the unbounded quote is the bug being fixed');

  // First tick: no tick node has been read yet. 10M SUI is lendable and the route pays at every size on that quote.
  const { entries, describe } = await ticks(REAL_ROUTE(), realChain(), 1);
  assert.equal(entries.length, 1, JSON.stringify(describe.skipped));
  const borrow = BigInt(entries[0].plan.flash.amount);
  // The swap of the sized borrow ends below the first initialized tick above (its on-chain sqrt price): inside [680, 682).
  const swap = quoteSuiClmmSwap(borrow, constantLiquidityPool());
  assert.ok(swap.sqrtPriceEnd < P_FIRST_ABOVE, `borrow ${borrow} ends at ${swap.sqrtPriceEnd}, past tick 682 at ${P_FIRST_ABOVE}`);
  assert.ok(swap.amountOut < RESERVE_VSUI, 'never more vSUI than the pool holds');
  assert.ok(borrow < 10_000n * S, `borrow ${borrow} is bounded by the range, not by the 10M SUI lender`);
});

test('the bounded leg caps its input exactly at the range edge: [lower, upper) of the active tick, exact BigInt', () => {
  const leg = decoder.decodeCetusClmmWithinKnownRange(structuredClone(fixture.pool), { venue: 'cetus', aToB: false, expectedObjectId: POOL });
  assert.equal(leg.sqrtPriceLimitX64, P_FIRST_ABOVE - 1n, 'upper edge is exclusive: one unit below tick 682');
  const huge = quoteSuiClmmSwap(10_000_000n * S, leg);
  assert.equal(huge.exhausted, true);
  assert.ok(huge.amountOut < RESERVE_VSUI && huge.sqrtPriceEnd === P_FIRST_ABOVE - 1n);
  const cap = huge.amountInUsed;
  const atCap = quoteSuiClmmSwap(cap, leg);
  assert.equal(atCap.exhausted, false);
  assert.deepEqual([atCap.amountOut, atCap.sqrtPriceEnd], [huge.amountOut, huge.sqrtPriceEnd]);
  assert.equal(quoteSuiClmmSwap(cap + 1n, leg).exhausted, true, 'one unit more does not fit the range');
  // Inside the range the bounded quote IS the constant-liquidity quote, unit for unit ...
  for (const amount of [1n, 1_000n, S, cap / 3n, cap / 2n, (cap * 99n) / 100n]) {
    assert.equal(quoteSuiClmmSwap(amount, leg).amountOut, quoteSuiClmmSwap(amount, constantLiquidityPool()).amountOut);
  }
  // ... and on the edge itself it may only be LOWER, by at most one unit (it stops one sqrt-price unit below tick 682).
  for (const amount of [cap - 1n, cap]) {
    const short = quoteSuiClmmSwap(amount, constantLiquidityPool()).amountOut - quoteSuiClmmSwap(amount, leg).amountOut;
    assert.ok(short === 0n || short === 1n, `bounded quote is ${short} below the constant-liquidity quote`);
  }
  // a -> b: the lower edge is tick 680 (spacing 2, current tick 681), inclusive.
  const down = decoder.decodeCetusClmmWithinKnownRange(structuredClone(fixture.pool), { venue: 'cetus', aToB: true, expectedObjectId: POOL });
  assert.equal(down.sqrtPriceLimitX64, decoder.cetusSqrtPriceAtTick(680n));
  assert.equal(quoteSuiClmmSwap(10_000_000n * S, down).sqrtPriceEnd, decoder.cetusSqrtPriceAtTick(680n));
  // With the whole cycle on top, a borrow past the cap is infeasible (never a partial fill priced as a full one).
  const legs = [leg, { kind: 'linear', rateNum: 1_080_000n, rateDen: 1_000_000n }];
  assert.equal(quoteMultiHopCycle(legs, cap).ok, true);
  assert.equal(quoteMultiHopCycle(legs, cap + 1n).ok, false);
});

test('Cetus tick math: range ends, and 173 of 173 recorded mainnet ticks reproduce their on-chain sqrt price', () => {
  assert.equal(decoder.cetusSqrtPriceAtTick(-TICK_BOUND), optimizer.MIN_SQRT_PRICE_X64);
  assert.equal(decoder.cetusSqrtPriceAtTick(TICK_BOUND), optimizer.MAX_SQRT_PRICE_X64);
  assert.equal(decoder.cetusSqrtPriceAtTick(0n), 1n << 64n);
  assert.equal(NODES.length, 173);
  for (const row of NODES) {
    const node = decoder.decodeCetusTickNode(row);
    assert.equal(decoder.cetusSqrtPriceAtTick(node.score - TICK_BOUND), BigInt(tickOf(row).sqrt_price));
  }
  for (const bad of [TICK_BOUND + 1n, -TICK_BOUND - 1n, 681, '681']) assert.throws(() => decoder.cetusSqrtPriceAtTick(bad), /TICK_OUT_OF_RANGE/);
  let prev = 0n;
  for (let tick = -2_000n; tick <= 2_000n; tick += 1n) {
    const price = decoder.cetusSqrtPriceAtTick(tick);
    assert.ok(price > prev);
    prev = price;
  }
  // A node that is not the tick its score names (wrong price, wrong index, no links) is refused.
  const wrongPrice = structuredClone(FIRST_ABOVE);
  wrongPrice.json.value.value.sqrt_price = String(P_FIRST_ABOVE + 1n);
  const wrongScore = structuredClone(FIRST_ABOVE);
  wrongScore.json.value.score = String(BigInt(wrongScore.json.value.score) + 2n);
  const noLinks = structuredClone(FIRST_ABOVE);
  noLinks.json.value.nexts = [];
  for (const row of [wrongPrice, wrongScore, noLinks, null, {}]) assert.throws(() => decoder.decodeCetusTickNode(row), /INVALID_TICK_NODE|INVALID_OBJECT|MISSING_OBJECT_FIELDS|objectId/);
});

test('legs with no known tick range are refused: a non-Cetus venue, a price on the range edge, an inconsistent pool', async () => {
  const bound = (mutate, options = {}) => {
    const row = structuredClone(fixture.pool);
    mutate(row.json);
    return decoder.decodeCetusClmmWithinKnownRange(row, { venue: 'cetus', aToB: false, expectedObjectId: POOL, ...options });
  };
  assert.throws(() => bound(() => {}, { venue: 'turbos' }), /CLMM_TICK_RANGE_UNKNOWN/);
  assert.throws(() => bound(() => {}, { aToB: null }), /CLMM_TICK_RANGE_UNKNOWN/);
  // Price exactly on the upper edge (b -> a has no room) and exactly on the lower edge (a -> b has no room).
  assert.throws(() => bound((json) => { json.current_sqrt_price = String(P_FIRST_ABOVE); }), /INVALID_SQRT_PRICE_LIMIT/);
  assert.throws(() => bound((json) => { json.current_sqrt_price = String(decoder.cetusSqrtPriceAtTick(680n)); }, { aToB: true }), /INVALID_SQRT_PRICE_LIMIT/);
  // A price outside the range its own tick index names.
  assert.throws(() => bound((json) => { json.current_tick_index = { bits: 700 }; }), /TICK_PRICE_INCONSISTENT/);
  // In the producer the route is skipped with a reason, and nothing is produced.
  const objects = realChain();
  objects.get(POOL).json.current_tick_index = { bits: 700 };
  const { entries, describe } = await ticks(REAL_ROUTE(), objects, 1);
  assert.deepEqual([entries.length, describe.skipped], [0, [{ routeId: 'sized', reason: 'SIZING_STATE_UNREADABLE' }]]);
});

test('tick nodes read in the same batch extend the range by positive proof only; a missing row never counts as "no tick"', () => {
  const decode = (rows, aToB = false) => decoder.decodeCetusClmmWithinKnownRange(structuredClone(fixture.pool), {
    venue: 'cetus', aToB, expectedObjectId: POOL, tickNodes: rows.map((row) => decoder.decodeCetusTickNode(row)),
  });
  const price = (row) => BigInt(tickOf(row).sqrt_price);
  // Reference: the pool with its COMPLETE on-chain tick list, quoted by the base tree's own decoder.
  const full = decoder.decodeClmmPoolSnapshot(structuredClone(fixture.pool), { venue: 'cetus', aToB: false, expectedObjectId: POOL, ticks: NODES.map(tickOf) });
  // The first three ticks above were read: the range ends one unit below the fourth (its node was not read).
  const three = decode(ABOVE.slice(0, 3));
  assert.equal(three.ticks.length, 3);
  assert.equal(three.sqrtPriceLimitX64, price(ABOVE[3]) - 1n);
  const cap = quoteSuiClmmSwap(10_000_000n * S, three).amountInUsed;
  assert.ok(cap > quoteSuiClmmSwap(10_000_000n * S, decode([])).amountInUsed, 'crossing proven ticks reaches further than the current range');
  for (const amount of [S, cap / 2n, cap]) assert.equal(quoteSuiClmmSwap(amount, three).amountOut, quoteSuiClmmSwap(amount, full).amountOut, 'equals the full-tick quote inside the proven range');
  assert.equal(quoteSuiClmmSwap(cap + 1n, three).exhausted, true);
  // A gap: the first tick above was NOT read. The later nodes prove nothing about what lies before them.
  assert.equal(decode(ABOVE.slice(1, 6)).sqrtPriceLimitX64, P_FIRST_ABOVE - 1n);
  assert.equal(decode(ABOVE.slice(1, 6)).ticks.length, 0);
  // A gap further on stops the chain there: ticks 0 and 1 are proven, 2 is missing, 3.. are ignored.
  const gap = decode([ABOVE[0], ABOVE[1], ABOVE[3], ABOVE[4]]);
  assert.deepEqual([gap.ticks.length, gap.sqrtPriceLimitX64], [2, price(ABOVE[2]) - 1n]);
  // A neighbour whose back link disagrees (a different version of the list) ends the chain before it.
  const forged = structuredClone(ABOVE[1]);
  forged.json.value.prev = option(String(BigInt(ABOVE[0].json.value.score) + 2n));
  assert.deepEqual([decode([ABOVE[0], forged]).ticks.length, decode([ABOVE[0], forged]).sqrtPriceLimitX64], [1, price(ABOVE[1]) - 1n]);
  // Two nodes both claiming to be the first tick: no proof, back to the current range.
  const twin = structuredClone(ABOVE[1]);
  twin.json.value.prev = option(String(CURRENT_SCORE));
  assert.equal(decode([ABOVE[0], twin]).sqrtPriceLimitX64, P_FIRST_ABOVE - 1n);
  // a -> b uses the nodes at or below the current tick, walking down.
  const below = NODES.filter((row) => BigInt(row.json.value.score) <= CURRENT_SCORE).reverse();
  const down = decode(below.slice(0, 2), true);
  assert.deepEqual([down.ticks.length, down.sqrtPriceLimitX64], [2, price(below[2])]);
  const fullDown = decoder.decodeClmmPoolSnapshot(structuredClone(fixture.pool), { venue: 'cetus', aToB: true, expectedObjectId: POOL, ticks: NODES.map(tickOf) });
  const capDown = quoteSuiClmmSwap(10_000_000n * S, down).amountInUsed;
  assert.equal(quoteSuiClmmSwap(capDown, down).amountOut, quoteSuiClmmSwap(capDown, fullDown).amountOut);
});

test('the producer walks the tick skip list in its own multiGetObjects batches and only ever asks for real node ids', async () => {
  const realIds = new Set(NODES.map((row) => row.objectId));
  const routeIds = new Set([FLASH, STAKING, POOL]);
  const run = await ticks(REAL_ROUTE(), realChain(), 1);
  const firstBorrow = BigInt(run.entries[0].plan.flash.amount);
  assert.ok(run.requested.flat().every((id) => routeIds.has(id)), 'the first tick reads no tick node');
  const perTick = [];
  for (let i = 0; i < 24; i += 1) {
    const before = run.rpc.requested.length;
    run.entries = await run.producer.produce({ rpc: run.rpc, checkpoint: 43n + BigInt(i), checkpointMs: SAMPLE_NOW_MS - 10, gas: GAS });
    const asked = run.rpc.requested.slice(before).flat().filter((id) => !routeIds.has(id));
    // Every derived dynamic-field id is the object id of a real recorded node (173 on-chain ids as the reference).
    assert.ok(asked.every((id) => realIds.has(id)), 'a derived tick-node id is not a real node id');
    assert.ok(asked.length <= 16, `${asked.length} tick nodes in one tick`);
    perTick.push(new Set(asked));
  }
  // It converged on the ticks around the current one (8 a side), in the SAME batch as the pool row (one page here).
  const last = perTick.at(-1);
  for (const row of ABOVE.slice(0, 8)) assert.ok(last.has(row.objectId), `tick node ${row.json.value.score} is read`);
  assert.equal(run.rpc.requested.at(-1).length, 3 + 16);
  // ... and the sized borrow now crosses proven ticks: larger than the current-range borrow, still inside the proof.
  const borrow = BigInt(run.entries[0].plan.flash.amount);
  assert.ok(borrow > firstBorrow, `${borrow} > ${firstBorrow}`);
  const full = decoder.decodeClmmPoolSnapshot(structuredClone(fixture.pool), { venue: 'cetus', aToB: false, expectedObjectId: POOL, ticks: NODES.map(tickOf) });
  const swap = quoteSuiClmmSwap(borrow, full);
  assert.ok(swap.sqrtPriceEnd < BigInt(tickOf(ABOVE[8]).sqrt_price), 'ends before the first tick whose node was not read');
  assert.ok(swap.amountOut < RESERVE_VSUI);
  // A node that goes missing (RPC gap, pruned row) shrinks the range again on that very tick.
  const holed = realChain({ nodes: NODES.filter((row) => row !== FIRST_ABOVE) });
  const after = await run.producer.produce({ rpc: mockRpc(holed), checkpoint: 99n, checkpointMs: SAMPLE_NOW_MS - 10, gas: GAS });
  assert.equal(BigInt(after[0].plan.flash.amount), firstBorrow);
});

// ---------------------------------------------------------------------------------------------------------------
// 2. Gas: the floor is profit net of gas, in the settle token
// ---------------------------------------------------------------------------------------------------------------

const RESERVE = 690_233n * S;
const cpmmChain = (unit = 1n) => new Map([
  [FLASH, sharedRow(FLASH, 11, `${DEEPBOOK_PKG}::pool::Pool<${SUI}, ${USDC}>`, { vault: { base_balance: String(100_000n * S / unit), quote_balance: String(100_000n * S / unit) } })],
  [DEX, sharedRow(DEX, 13, `${DEX_PKG}::amm::Pool`, { reserve_in: String(RESERVE / unit), reserve_out: String(RESERVE / unit) })],
  [STAKING, sharedRow(STAKING, 14, `${LST_PKG}::staking::Staking`, { rate_num: '1020228', rate_den: '1000000' })],
]);
const CPMM = { kind: 'cpmm', reserveIn: { object: DEX, path: 'reserve_in' }, reserveOut: { object: DEX, path: 'reserve_out' } };
const MODEL_LEGS = [{ kind: 'cpmm', reserveIn: RESERVE, reserveOut: RESERVE }, { kind: 'linear', rateNum: 1_020_228n, rateDen: 1_000_000n }];

test('the gas term flips a marginal route to refused; the floor is net-after-gas profit >= minProfitUnits', async () => {
  const gross = waterFillSuiFlashloan({ lenders: [{ source: 'DEEPBOOK_V3', liquidity: 100_000n * S }], legs: MODEL_LEGS }).best.grossProfitUnits; // ~69.9 SUI
  const floor = gross - 10_000_000n; // gross clears the floor by 0.01 SUI
  const reg = registry(route({ legs: [CPMM, LINEAR], minProfitUnits: String(floor) }));
  // Almost free gas: produced, and the telemetry carries gross, gas and net.
  const cheap = await ticks(reg, cpmmChain(), 1, { referenceGasPrice: '750', gasBudgetMist: '1' });
  assert.equal(cheap.entries.length, 1);
  assert.deepEqual(
    [cheap.entries[0].sizing.expectedProfitUnits, cheap.entries[0].sizing.gasCostUnits, cheap.entries[0].sizing.netProfitUnits],
    [String(gross), '1', String(gross - 1n)],
  );
  // The keeper's 0.05 SUI budget: gross is unchanged and still above the floor, net is 0.04 SUI below it -> refused.
  const real = await ticks(reg, cpmmChain(), 1, GAS);
  assert.deepEqual([real.entries.length, real.describe.skipped], [0, [{ routeId: 'sized', reason: 'SIZED_PROFIT_BELOW_FLOOR' }]]);
  // Exactly at the floor is produced; one MIST more gas is not.
  const at = await ticks(reg, cpmmChain(), 1, { referenceGasPrice: '750', gasBudgetMist: '10000000' });
  assert.equal(at.entries[0].sizing.netProfitUnits, String(floor));
  assert.equal((await ticks(reg, cpmmChain(), 1, { referenceGasPrice: '750', gasBudgetMist: '10000001' })).entries.length, 0);
  // Gas that eats the whole edge is refused by the optimizer itself.
  const eaten = await ticks(registry(route({ legs: [CPMM, LINEAR] })), cpmmChain(), 1, { referenceGasPrice: '750', gasBudgetMist: String(gross) });
  assert.deepEqual(eaten.describe.skipped.map((s) => s.reason), ['SIZING_NET_PROFIT_BELOW_MINIMUM']);
});

test('no gas read is NO_GAS_PRICE: a sized route is never produced on an assumed gas cost; fixed sizes are untouched', async () => {
  const reg = registry(route({ legs: [CPMM, LINEAR] }));
  const refused = [{ routeId: 'sized', reason: 'NO_GAS_PRICE' }];
  for (const gas of [null, {}, { gasBudgetMist: '50000000' }, { referenceGasPrice: null, gasBudgetMist: '50000000' }, { referenceGasPrice: '750' },
    { referenceGasPrice: '0', gasBudgetMist: '50000000' }, { referenceGasPrice: '750', gasBudgetMist: '0' }, { referenceGasPrice: 'x', gasBudgetMist: '1' },
    { referenceGasPrice: '750', gasBudgetMist: 1.5 }, { referenceGasPrice: '750', gasBudgetMist: '-5' }]) {
    const run = await ticks(reg, cpmmChain(), 1, gas);
    assert.deepEqual([run.entries.length, run.describe.skipped], [0, refused], JSON.stringify(gas));
  }
  // With sizing off the route keeps its listed fixed amount and needs no gas read (the keeper prices gas after simulation).
  const producer = createSuiLiveCandidateProducer({ registry: reg, sizing: false });
  const fixed = await producer.produce({ rpc: mockRpc(cpmmChain()), checkpoint: 1n, checkpointMs: SAMPLE_NOW_MS });
  assert.deepEqual(fixed.map((entry) => [entry.plan.flash.amount, entry.sizing]), [['1000000000', undefined]]);
});

test('a route that settles in another token converts the gas budget with its own valuation, rounding gas up', async () => {
  // Borrow and settle in the DeepBook quote asset; valuation: 1 unit = 250/3 MIST. 50,000,000 MIST -> 600,000 units.
  const usdc = (valuation) => route({
    legs: [CPMM, LINEAR], flash: { side: 'quote' }, minProfitUnits: '1000', valuation,
  });
  const patch = (r) => { r.stages.swap.inputType = USDC; r.stages.conversion.outputType = USDC; return r; };
  const run = await ticks(registry(patch(usdc({ numerator: '250', denominator: '3' }))), cpmmChain(1_000n), 1);
  assert.equal(run.entries.length, 1, JSON.stringify(run.describe.skipped));
  assert.equal(run.entries[0].sizing.gasCostUnits, '600000');
  assert.equal(BigInt(run.entries[0].sizing.netProfitUnits), BigInt(run.entries[0].sizing.expectedProfitUnits) - 600_000n);
  const up = await ticks(registry(patch(usdc({ numerator: '7', denominator: '1' }))), cpmmChain(1_000n), 1);
  assert.equal(up.entries[0].sizing.gasCostUnits, '7142858', 'ceil(50,000,000 / 7)');
});

test('the keeper hands its gas-price read and gas budget to the producer; a sized candidate is charged that budget', async (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'sui-sizing-soundness-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const sample = createSuiSampleFixture({ treasury: addr('f2') });
  const config = loadSuiConfig({ ...sample.env, SUI_MEV_STATE_DIR: dir });
  assert.equal(config.liveArmed, false);
  const inner = createSuiLiveCandidateProducer({ registry: registry(route({ legs: [CPMM, LINEAR] })), operator: config.operator });
  const seen = [];
  const produced = [];
  const producer = { ...inner, produce: async (context) => { seen.push(context.gas); const entries = await inner.produce(context); produced.push(...entries); return entries; } };
  const rpc = { ...sample.rpc, ...mockRpc(cpmmChain()) };
  const report = await createSuiKeeper({ config, rpc, producer, now: sample.now }).tick();
  assert.equal(report.submitted, 0);
  assert.equal(seen.length, 1);
  assert.equal(BigInt(seen[0].gasBudgetMist), config.maxGasBudgetMist);
  assert.ok(BigInt(seen[0].referenceGasPrice) >= 1n, 'the reference gas price the keeper read');
  assert.equal(produced.length, 1);
  assert.equal(BigInt(produced[0].sizing.gasCostUnits), config.maxGasBudgetMist);
});

// ---------------------------------------------------------------------------------------------------------------
// 3. Optimality and NOT_CONVERGED
// ---------------------------------------------------------------------------------------------------------------

// Small synthetic Cetus pool rows (same Move layout as the real one) so every borrow can be brute-forced.
function smallPool({ tick, spacing, liquidity, fee = '100', sqrtPrice = null }) {
  const row = structuredClone(fixture.pool);
  Object.assign(row.json, {
    tick_spacing: spacing, fee_rate: fee, liquidity: String(liquidity), coin_a: '1000000000', coin_b: '1000000000',
    current_tick_index: { bits: tick < 0 ? 4294967296 + tick : tick },
    current_sqrt_price: String(sqrtPrice ?? (decoder.cetusSqrtPriceAtTick(BigInt(tick)) + decoder.cetusSqrtPriceAtTick(BigInt(tick) + 1n)) / 2n),
  });
  return row;
}
function bruteForce({ lenders, legs, gasCostMist = 0n, hi }) {
  // Net profit of EVERY borrow 1..hi, filled cheapest lender first (the water-fill's own rule), exact BigInt.
  const ladder = [...lenders].sort((a, b) => Number((a.feeBps ?? 0n) - (b.feeBps ?? 0n)));
  let best = null;
  for (let borrow = 1n; borrow <= hi; borrow += 1n) {
    let left = borrow;
    let fee = 0n;
    for (const lender of ladder) {
      const part = left < lender.liquidity ? left : lender.liquidity;
      fee += (part * (lender.feeBps ?? 0n) * 100n + 999_999n) / 1_000_000n;
      left -= part;
    }
    if (left !== 0n) break;
    const cycle = quoteMultiHopCycle(legs, borrow);
    if (!cycle.ok) continue;
    const net = cycle.amountOut - borrow - fee - gasCostMist;
    if (best === null || net > best.net) best = { net, borrow };
  }
  return best;
}

test('the sized optimum is within 1 unit of a brute force over every borrow, on six pool configurations', () => {
  const bounded = (row, aToB) => decoder.decodeCetusClmmWithinKnownRange(row, { venue: 'cetus', aToB, expectedObjectId: POOL });
  const db = (liquidity) => ({ source: 'DEEPBOOK_V3', liquidity });
  const configs = [
    { name: 'cpmm -> linear, interior optimum', lenders: [db(60_000n)], legs: [{ kind: 'cpmm', reserveIn: 2_000_000n, reserveOut: 2_000_000n, feeBps: 5n }, { kind: 'linear', rateNum: 1_030n, rateDen: 1_000n }] },
    { name: 'cpmm -> cpmm, lender-capped optimum', lenders: [db(9_000n)], legs: [{ kind: 'cpmm', reserveIn: 900_000n, reserveOut: 1_000_000n }, { kind: 'cpmm', reserveIn: 1_000_000n, reserveOut: 1_000_000n, feeBps: 30n }] },
    { name: 'two lenders, the second one paid', lenders: [db(3_000n), { source: 'NAVI', liquidity: 40_000n, feeBps: 6n }], legs: [{ kind: 'cpmm', reserveIn: 1_500_000n, reserveOut: 1_500_000n }, { kind: 'linear', rateNum: 1_025n, rateDen: 1_000n }] },
    { name: 'bounded clmm b->a, lender-capped optimum, gas', lenders: [db(80_000n)], gasCostMist: 7n, legs: [bounded(smallPool({ tick: 120, spacing: 60, liquidity: 40_000_000n }), false), { kind: 'linear', rateNum: 1_020n, rateDen: 1_000n }] },
    { name: 'bounded clmm a->b, interior optimum', lenders: [db(80_000n)], gasCostMist: 3n, legs: [bounded(smallPool({ tick: -1, spacing: 200, liquidity: 3_000_000n, fee: '500', sqrtPrice: 1n << 64n }), true), { kind: 'linear', rateNum: 1_012n, rateDen: 1_000n }] },
    { name: 'linear -> bounded clmm (cap on the SECOND leg)', lenders: [db(80_000n)], legs: [{ kind: 'linear', rateNum: 1_015n, rateDen: 1_000n }, bounded(smallPool({ tick: -37, spacing: 10, liquidity: 60_000_000n, fee: '0' }), true)] },
  ];
  for (const config of configs) {
    const hi = config.lenders.reduce((sum, lender) => sum + lender.liquidity, 0n);
    const brute = bruteForce({ ...config, hi });
    const sized = waterFillSuiFlashloan({ lenders: config.lenders, legs: config.legs, gasCostMist: config.gasCostMist ?? 0n, maxEvaluations: 1_024 });
    assert.ok(brute && brute.net > 0n, `${config.name}: the brute force finds a profit`);
    assert.equal(sized.ok, true, `${config.name}: ${sized.reason}`);
    const miss = brute.net - sized.best.netProfitMist;
    assert.ok(miss >= 0n && miss <= 1n, `${config.name}: sized net ${sized.best.netProfitMist} at ${sized.best.borrowAmount}, brute force ${brute.net} at ${brute.borrow}`);
    assert.ok(sized.evaluations < 510, `${config.name}: ${sized.evaluations} quotes`);
  }
});

test('NOT_CONVERGED: a search stopped by its bound before the optimality tolerance is refused, never returned as a size', async () => {
  const lenders = [{ source: 'DEEPBOOK_V3', liquidity: 100_000n * S }];
  const full = waterFillSuiFlashloan({ lenders, legs: MODEL_LEGS });
  assert.deepEqual([full.ok, full.reason], [true, 'OPTIMAL_WATER_FILL_FOUND']);
  // The coarse grid alone (~100 quotes) already holds a profitable point; the refinement is what the bound cuts off.
  for (const maxEvaluations of [1, 50, 110]) {
    const cut = waterFillSuiFlashloan({ lenders, legs: MODEL_LEGS, maxEvaluations });
    assert.deepEqual([cut.ok, cut.reason, cut.best], [false, 'NOT_CONVERGED', null], `maxEvaluations ${maxEvaluations}`);
    assert.ok(cut.evaluations < full.evaluations);
  }
  // Enough budget converges to the very same optimum.
  const enough = waterFillSuiFlashloan({ lenders, legs: MODEL_LEGS, maxEvaluations: full.evaluations });
  assert.deepEqual([enough.ok, enough.best.borrowAmount, enough.best.netProfitMist], [true, full.best.borrowAmount, full.best.netProfitMist]);
  // The single-lender optimizer refuses the lender the same way.
  const single = optimizeSuiFlashloan({ lenders, legs: MODEL_LEGS, maxEvaluations: 50 });
  assert.deepEqual([single.ok, single.best, single.rejectedLenders.map((r) => r.reason)], [false, null, ['NOT_CONVERGED']]);
  assert.equal(optimizeSuiFlashloan({ lenders, legs: MODEL_LEGS }).ok, true);
});

// ---------------------------------------------------------------------------------------------------------------
// 4. W69 round 2 cross-vendor review fixes (batch co-location, tick-node integrity, epoch gas freshness)
// ---------------------------------------------------------------------------------------------------------------

function deriveTickNodeId(parent, score) {
  const key = Buffer.alloc(16);
  key.writeBigUInt64LE(8n, 0);
  key.writeBigUInt64LE(BigInt(score), 8);
  return `0x${blake2b256(Buffer.concat([Buffer.from([0xf0]), Buffer.from(parent.slice(2), 'hex'), key, Buffer.from([0x02])])).toString('hex')}`;
}

function makeSyntheticTickRow({
  parent, tickIndex, prevTick, nextTicks, liqNet, liqGross,
  overrideId = null, overrideOwner = null, overrideType = null, overrideName = null,
}) {
  const score = BigInt(tickIndex) + TICK_BOUND;
  const objectId = overrideId ?? deriveTickNodeId(parent, score);
  const bits = tickIndex < 0 ? 4294967296 + tickIndex : tickIndex;
  const netBig = BigInt(liqNet);
  const netBits = (netBig < 0n ? (1n << 128n) + netBig : netBig).toString();
  return {
    objectId,
    version: '100',
    digest: 'Fixture1111111111111111111111111111111111111',
    owner: overrideOwner ?? { kind: 'ObjectOwner', parent },
    type: overrideType ?? fixture.nodeType,
    json: {
      id: objectId,
      name: overrideName ?? score.toString(),
      value: {
        score: score.toString(),
        nexts: nextTicks.map((t) => option(t === null ? null : String(BigInt(t) + TICK_BOUND))),
        prev: option(prevTick === null ? null : String(BigInt(prevTick) + TICK_BOUND)),
        value: {
          index: { bits },
          sqrt_price: decoder.cetusSqrtPriceAtTick(BigInt(tickIndex)).toString(),
          liquidity_net: { bits: netBits },
          liquidity_gross: String(liqGross),
        },
      },
    },
  };
}

test('round 2 finding 1: multi-page (>50 IDs) multiGetObjects keeps each CLMM pool in the same page as its tick nodes and falls back to [lower, upper) on any page split', async () => {
  // High-lexicographic pool id (0xff54...) with blake2b tick-node ids (< 0xff...), plus 12 sibling CLMM routes so total needed IDs > 50.
  const poolHi = normalizeSuiAddress(`0xff${POOL.slice(4)}`);
  const tableParent = fixture.pool.json.tick_manager.ticks.id;
  const lBase = 10_000_000_000_000n;
  const lSpike = 1_000_000_000_000_000n;

  const makePoolAt = (version, activeLiq, heads) => {
    const p = structuredClone(fixture.pool);
    p.objectId = poolHi;
    p.version = String(version);
    p.json.id = poolHi;
    p.json.liquidity = String(activeLiq);
    p.json.current_tick_index = { bits: 681 };
    p.json.current_sqrt_price = decoder.cetusSqrtPriceAtTick(681n).toString();
    p.json.tick_manager.ticks.head = heads.map((t) => option(String(BigInt(t) + TICK_BOUND)));
    return p;
  };

  // Checkpoint C: 600 <-> 684 <-> 700, active liquidity 10T.
  const node600C = makeSyntheticTickRow({ parent: tableParent, tickIndex: 600, prevTick: null, nextTicks: [684], liqNet: lBase, liqGross: lBase });
  const node684C = makeSyntheticTickRow({ parent: tableParent, tickIndex: 684, prevTick: 600, nextTicks: [700], liqNet: 5_000_000_000_000n, liqGross: 5_000_000_000_000n });
  const node700C = makeSyntheticTickRow({ parent: tableParent, tickIndex: 700, prevTick: 684, nextTicks: [null], liqNet: -(lBase + 5_000_000_000_000n), liqGross: lBase + 5_000_000_000_000n });
  const poolC = makePoolAt(100, lBase, [600, 684, 700]);

  // Checkpoint C+1: LP mints narrow [680, 682) position adding +1,000T liquidity (drops back to 10T above tick 682).
  const node680C1 = makeSyntheticTickRow({ parent: tableParent, tickIndex: 680, prevTick: 600, nextTicks: [682], liqNet: lSpike, liqGross: lSpike });
  const node682C1 = makeSyntheticTickRow({ parent: tableParent, tickIndex: 682, prevTick: 680, nextTicks: [684], liqNet: -lSpike, liqGross: lSpike });
  const node684C1 = makeSyntheticTickRow({ parent: tableParent, tickIndex: 684, prevTick: 682, nextTicks: [700], liqNet: 5_000_000_000_000n, liqGross: 5_000_000_000_000n });
  const poolC1 = makePoolAt(101, lBase + lSpike, [600, 680, 684, 700]);

  const baseObjects = new Map([
    [FLASH, sharedRow(FLASH, 11, `${DEEPBOOK_PKG}::pool::Pool<${SUI}, ${USDC}>`, { vault: { base_balance: String(10_000_000n * S) } })],
    [STAKING, sharedRow(STAKING, 14, `${LST_PKG}::staking::Staking`, { rate_num: '1080000', rate_den: '1000000' })],
  ]);
  const extraRoutes = [];
  for (let r = 0; r < 12; r += 1) {
    const pId = normalizeSuiAddress(`0x1000${r.toString(16).padStart(2, '0')}`);
    const parentId = normalizeSuiAddress(`0x2000${r.toString(16).padStart(2, '0')}`);
    const dummyPool = structuredClone(poolC);
    dummyPool.objectId = pId;
    dummyPool.json.id = pId;
    dummyPool.json.tick_manager.ticks.id = parentId;
    dummyPool.json.tick_manager.ticks.head = [0, 100, 200, 300, 400].map((t) => option(String(BigInt(t) + TICK_BOUND)));
    baseObjects.set(pId, dummyPool);
    extraRoutes.push(route({ id: `dummy-${r}`, dex: pId, legs: [{ kind: 'clmm', object: pId, aToB: false, venue: 'cetus' }, LINEAR] }));
  }
  const mainRoute = route({ id: 'target-vsui', dex: poolHi, legs: [{ kind: 'clmm', object: poolHi, aToB: false, venue: 'cetus' }, LINEAR] });
  const reg = registry(mainRoute, ...extraRoutes);
  const producer = createSuiLiveCandidateProducer({ registry: reg });

  // Tick 1 at Checkpoint C discovers tick-table heads (>50 IDs planned for Tick 2).
  const stateC = new Map([...baseObjects, [poolHi, poolC], [node600C.objectId, node600C], [node684C.objectId, node684C], [node700C.objectId, node700C]]);
  await producer.produce({ rpc: { multiGetObjects: async (ids) => ids.map((id) => structuredClone(stateC.get(id) ?? null)) }, checkpoint: 100n, checkpointMs: SAMPLE_NOW_MS - 20, gas: GAS });

  // Tick 2: pages not containing poolHi are served at Checkpoint C; the page containing poolHi is served at Checkpoint C+1.
  const stateC1 = new Map([...baseObjects, [poolHi, poolC1], [node600C.objectId, node600C], [node680C1.objectId, node680C1], [node682C1.objectId, node682C1], [node684C1.objectId, node684C1], [node700C.objectId, node700C]]);
  const pagesRequested = [];
  const entries = await producer.produce({
    rpc: {
      multiGetObjects: async (ids) => {
        pagesRequested.push([...ids]);
        const snap = ids.includes(poolHi) ? stateC1 : stateC;
        return ids.map((id) => structuredClone(snap.get(id) ?? null));
      },
    },
    checkpoint: 101n,
    checkpointMs: SAMPLE_NOW_MS - 10,
    gas: GAS,
  });

  assert.ok(pagesRequested.length >= 2, `expected multi-page fetch (>50 IDs), got ${pagesRequested.length} page(s)`);
  for (const page of pagesRequested) assert.ok(page.length <= MAX_OBJECTS_PER_QUERY, `page length ${page.length} > ${MAX_OBJECTS_PER_QUERY}`);
  const poolPage = pagesRequested.find((page) => page.includes(poolHi));
  assert.ok(poolPage, 'poolHi was fetched');
  for (const node of [node600C, node684C, node700C]) {
    assert.ok(poolPage.includes(node.objectId), `planned tick node ${node.objectId} must sit in the same page as poolHi`);
  }

  const sized = entries.find((e) => e.routeId === 'target-vsui');
  assert.ok(sized, 'target-vsui route produced');
  const borrow = BigInt(sized.plan.flash.amount);
  const truePoolC1 = decoder.decodeClmmPoolSnapshot(structuredClone(poolC1), {
    venue: 'cetus', aToB: false, expectedObjectId: poolHi,
    ticks: [node600C, node680C1, node682C1, node684C1, node700C].map((r) => r.json.value.value),
  });
  const trueSwap = quoteSuiClmmSwap(borrow, truePoolC1);
  const trueGrossProfit = (trueSwap.amountOut * 1_080_000n) / 1_000_000n - borrow;
  assert.ok(trueGrossProfit >= BigInt(mainRoute.minProfitUnits), `torn batch over-sized: borrow=${borrow} MIST gave true profit ${trueGrossProfit} MIST`);

  // Explicit co-location fallback guard: if a pool's tick nodes were ever fetched on a different page than the pool, no extension is allowed.
  assert.equal(typeof producerMod.readCetusPoolTickNodes, 'function');
  const splitFetched = new Map([[POOL, structuredClone(fixture.pool)], ...ABOVE.slice(0, 3).map((row) => [row.objectId, structuredClone(row)])]);
  const splitPlans = new Map([[POOL, ABOVE.slice(0, 3).map((row) => row.objectId)]]);
  const splitPages = new Map([[POOL, 0], ...ABOVE.slice(0, 3).map((row, idx) => [row.objectId, idx === 0 ? 1 : 0])]);
  const fallbackNodes = producerMod.readCetusPoolTickNodes(POOL, splitFetched, splitPlans, splitPages);
  assert.deepEqual(fallbackNodes, [], 'tick nodes split across pages must be dropped so the pool falls back to [lower, upper)');
});

test('round 2 finding 2a: wrong-pool tick nodes are refused by decodeCetusClmmWithinKnownRange and never widen the range', () => {
  const otherPoolParent = normalizeSuiAddress('0x9999999999999999999999999999999999999999999999999999999999999999');
  const wrongPoolNode = decoder.decodeCetusTickNode(makeSyntheticTickRow({
    parent: otherPoolParent,
    tickIndex: 2000,
    prevTick: 600,
    nextTicks: [4000],
    liqNet: 100_000_000_000_000_000n,
    liqGross: 100_000_000_000_000n,
  }));
  assert.equal(wrongPoolNode.objectId, deriveTickNodeId(otherPoolParent, 2000n + TICK_BOUND));
  assert.equal(wrongPoolNode.parentOwner, otherPoolParent);

  assert.throws(
    () => decoder.decodeCetusClmmWithinKnownRange(structuredClone(fixture.pool), {
      venue: 'cetus', aToB: false, expectedObjectId: POOL, tickNodes: [wrongPoolNode],
    }),
    /INVALID_TICK_NODE/,
  );

  // Even if objectId matched the derived id, a conflicting explicit parent owner is refused.
  const rightIdWrongOwner = decoder.decodeCetusTickNode(makeSyntheticTickRow({
    parent: fixture.pool.json.tick_manager.ticks.id,
    tickIndex: 682,
    prevTick: 680,
    nextTicks: [684],
    liqNet: 1_000n,
    liqGross: 1_000n,
    overrideOwner: { kind: 'ObjectOwner', parent: otherPoolParent },
  }));
  assert.throws(
    () => decoder.decodeCetusClmmWithinKnownRange(structuredClone(fixture.pool), {
      venue: 'cetus', aToB: false, expectedObjectId: POOL, tickNodes: [rightIdWrongOwner],
    }),
    /INVALID_TICK_NODE/,
  );
});

test('round 2 finding 2b: crafted tick-node rows (spoofed Move type, owner, field name, or score-for-objectId) are refused and never widen producer quotes', async () => {
  const tableParent = fixture.pool.json.tick_manager.ticks.id;
  const askedScore = 443_916n; // head score (+280)
  const askedId = deriveTickNodeId(tableParent, askedScore);

  // Reviewer Repro 2: crafted row at askedId claiming score 445636 (tick 2000, prev=600), AddressOwner, fake Move type.
  const craftedRow = makeSyntheticTickRow({
    parent: tableParent,
    tickIndex: 2000,
    prevTick: 600,
    nextTicks: [4000],
    liqNet: 0n,
    liqGross: 0n,
    overrideId: askedId,
    overrideOwner: { kind: 'AddressOwner', address: normalizeSuiAddress('0xdead') },
    overrideType: `${normalizeSuiAddress('0xbeef')}::fake::SpoofedNode`,
  });
  assert.throws(() => decoder.decodeCetusTickNode(craftedRow), /INVALID_TICK_NODE/);

  // Isolate each integrity check on decodeCetusTickNode: wrong Move package, wrong dynamic-field name, non-object owner.
  const wrongPkgType = fixture.nodeType.replace(/::tick::Tick>>$/, `::tick::FakeTick>>`);
  const wrongPkgRow = makeSyntheticTickRow({ parent: tableParent, tickIndex: 682, prevTick: 680, nextTicks: [684], liqNet: 0n, liqGross: 0n, overrideType: wrongPkgType });
  const unallowlistedCetusPkg = fixture.nodeType.replace(/0x[0-9a-f]{64}::tick::Tick>>$/i, `${normalizeSuiAddress('0xbeef')}::tick::Tick>>`);
  const unallowlistedRow = makeSyntheticTickRow({ parent: tableParent, tickIndex: 682, prevTick: 680, nextTicks: [684], liqNet: 0n, liqGross: 0n, overrideType: unallowlistedCetusPkg });
  const wrongNameRow = makeSyntheticTickRow({ parent: tableParent, tickIndex: 682, prevTick: 680, nextTicks: [684], liqNet: 0n, liqGross: 0n, overrideName: '0' });
  const sharedOwnerRow = makeSyntheticTickRow({ parent: tableParent, tickIndex: 682, prevTick: 680, nextTicks: [684], liqNet: 0n, liqGross: 0n, overrideOwner: { kind: 'Shared', initialSharedVersion: '1' } });
  for (const badRow of [wrongPkgRow, unallowlistedRow, wrongNameRow, sharedOwnerRow]) {
    assert.throws(() => decoder.decodeCetusTickNode(badRow), /INVALID_TICK_NODE/);
  }

  // Subtle score-for-id mismatch: valid Cetus Move type, ObjectOwner, and matching name===score (tick 2000), returned at askedId (score 443916).
  const subtleSpoof = makeSyntheticTickRow({
    parent: tableParent,
    tickIndex: 2000,
    prevTick: 600,
    nextTicks: [4000],
    liqNet: 0n,
    liqGross: 0n,
    overrideId: askedId,
  });
  const objects = realChain({ nodes: [] });
  objects.set(askedId, subtleSpoof);
  const run = await ticks(REAL_ROUTE(), objects, 1);
  const baselineBorrow = BigInt(run.entries[0].plan.flash.amount);
  const tick2 = await run.producer.produce({ rpc: run.rpc, checkpoint: 43n, checkpointMs: SAMPLE_NOW_MS - 5, gas: GAS });
  assert.equal(BigInt(tick2[0].plan.flash.amount), baselineBorrow, 'spoofed score at queried tickNodeId must not widen [680, 682)');
  await run.producer.produce({ rpc: run.rpc, checkpoint: 44n, checkpointMs: SAMPLE_NOW_MS - 2, gas: GAS });
  const spoofedFollowupId = deriveTickNodeId(tableParent, 4000n + TICK_BOUND);
  assert.ok(!run.rpc.requested.at(-1).includes(spoofedFollowupId), 'spoofed node links must never enter next tick plan');
});

test('round 2 finding 3a: ReferenceGasPriceCache.peek/get require an exact epoch match (un-epoched warmup never satisfies a new epoch)', async (t) => {
  let nowMs = SAMPLE_NOW_MS;
  let fetched = '750';
  const cache = new ReferenceGasPriceCache({
    ttlMs: 300_000,
    refreshLeadMs: 30_000,
    now: () => nowMs,
    fetcher: async () => fetched,
  });
  // Un-epoched warmup read leaves _epoch = null.
  assert.equal(await cache.get(), '750');
  assert.equal(cache.peek(), '750');
  assert.equal(cache.peek({ epoch: '991' }), null, 'un-epoched read must not satisfy an epoch-pinned peek');
  fetched = '5000';
  assert.equal(await cache.get({ epoch: '991' }), '5000', 'epoch-pinned get must refresh when cached epoch was null');
  assert.equal(cache.peek({ epoch: '991' }), '5000');
  assert.equal(cache.peek({ epoch: '992' }), null);

  // Keeper warmup at Epoch 990 (750) -> scan at Epoch 991 (5000, snapshot head omits referenceGasPrice) must refresh to 5000.
  const dir = mkdtempSync(join(tmpdir(), 'sui-gas-warmup-rollover-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  let currentEpoch = '990';
  let chainGasPrice = '750';
  const reg = registry(route({ legs: [CPMM, LINEAR] }));
  const objects = cpmmChain();
  const snapRpc = {
    sui_getChainIdentifier: async () => '35834a8a',
    sui_getReferenceGasPrice: async () => chainGasPrice,
    fetchTickSnapshot: async () => ({
      checkpoint: { sequenceNumber: '101', timestampMs: String(nowMs - 20), epoch: currentEpoch, referenceGasPrice: null },
      balance: { coinType: SUI, totalBalance: String(10n * S) },
      source: 'jsonrpc_fallback',
      checkpointRtts: 2,
      balanceRtts: 1,
      bundledRtts: 2,
    }),
    multiGetObjects: async (ids) => ids.map((id) => structuredClone(objects.get(id) ?? null)),
    sui_devInspectTransactionBlock: async () => ({
      effects: { status: { status: 'failure', error: 'stop_at_sim' }, gasUsed: { computationCost: '1000000', storageCost: '0', storageRebate: '0' } },
      results: [],
    }),
  };
  const config = loadSuiConfig({
    SUI_MEV_LIVE_ARMED: '0',
    SUI_MEV_STATE_DIR: dir,
    SUI_MEV_OPERATOR: addr('11'),
    SUI_MEV_TREASURY: addr('22'),
    SUI_MEV_GAS_PRICE_TTL_MS: '300000',
  });
  const inner = createSuiLiveCandidateProducer({ registry: reg, operator: config.operator });
  const seen = [];
  const producer = { ...inner, produce: async (ctx) => { seen.push(ctx.gas); return inner.produce(ctx); } };
  const keeper = createSuiKeeper({ config, rpc: snapRpc, producer, now: () => nowMs });

  await keeper.warmup(); // Epoch 990 -> 750
  nowMs += 10_000;
  currentEpoch = '991';
  chainGasPrice = '5000';
  const rep = await keeper.tick();
  assert.equal(rep.candidates, 1);
  assert.equal(seen[0].referenceGasPrice, '5000', 'stale Epoch-990 warmup price 750 must not leak into Epoch 991');
});

test('round 2 finding 3b: legacy JSON-RPC keeper refreshes referenceGasPrice across 990->991 and 991->992 without stale leak or NO_GAS_PRICE deadlock', async (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'sui-gas-legacy-rollover-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const reg = registry(route({ legs: [CPMM, LINEAR] }));
  const objects = cpmmChain();

  let nowMs = SAMPLE_NOW_MS;
  let currentSeq = 100n;
  let currentEpoch = '990';
  let chainRefGasPrice = '750';

  const sharedGasCache = new ReferenceGasPriceCache({
    ttlMs: 300_000,
    refreshLeadMs: 30_000,
    now: () => nowMs,
    fetcher: async () => chainRefGasPrice,
  });
  const legacyRpc = {
    gasPriceCache: sharedGasCache,
    sui_getChainIdentifier: async () => '35834a8a',
    sui_getLatestCheckpointSequenceNumber: async () => String(currentSeq),
    sui_getCheckpoint: async (seq) => ({ sequenceNumber: String(seq), timestampMs: String(nowMs - 50), epoch: currentEpoch }),
    sui_getReferenceGasPrice: async () => chainRefGasPrice,
    suix_getBalance: async () => ({ coinType: SUI, totalBalance: String(10n * S) }),
    multiGetObjects: async (ids) => ids.map((id) => structuredClone(objects.get(id) ?? null)),
    sui_devInspectTransactionBlock: async () => ({
      effects: { status: { status: 'failure', error: 'stop_at_sim' }, gasUsed: { computationCost: '1000000', storageCost: '0', storageRebate: '0' } },
      results: [],
    }),
  };

  const config = loadSuiConfig({
    SUI_MEV_LIVE_ARMED: '0',
    SUI_MEV_STATE_DIR: dir,
    SUI_MEV_OPERATOR: addr('11'),
    SUI_MEV_TREASURY: addr('22'),
    SUI_MEV_GAS_PRICE_TTL_MS: '300000',
  });
  const inner = createSuiLiveCandidateProducer({ registry: reg, operator: config.operator });
  const seenGas = [];
  const producer = {
    ...inner,
    produce: async (ctx) => {
      seenGas.push({ epoch: currentEpoch, referenceGasPrice: ctx.gas?.referenceGasPrice ?? null });
      return inner.produce(ctx);
    },
  };
  const keeper = createSuiKeeper({ config, rpc: legacyRpc, producer, now: () => nowMs });

  // Tick 1: Epoch 990 (750)
  const r1 = await keeper.tick();
  // Tick 2: +10s, Epoch 990 -> 991, chain gas price jumps 750 -> 5000
  nowMs += 10_000;
  currentSeq += 1n;
  currentEpoch = '991';
  chainRefGasPrice = '5000';
  const r2 = await keeper.tick();
  // Tick 3: +305s (past TTL), Epoch 991 seeded explicitly with its epoch (as after a snapshot/epoch-aware refresh)
  nowMs += 305_000;
  currentSeq += 1n;
  const r3 = await keeper.tick();
  sharedGasCache.seed({ gasPrice: '5000', epoch: '991', nowMs });
  // Tick 4: +10s, Epoch 991 -> 992, chain gas price jumps 5000 -> 9000 (on efeb9a8e, legacy !useSnapshotApi deadlocks in NO_GAS_PRICE!)
  nowMs += 10_000;
  currentSeq += 1n;
  currentEpoch = '992';
  chainRefGasPrice = '9000';
  const r4 = await keeper.tick();
  // Tick 5: +10s, still Epoch 992 (9000, warm cache -> 0 gas RTTs)
  nowMs += 10_000;
  currentSeq += 1n;
  const r5 = await keeper.tick();

  assert.deepEqual(
    seenGas,
    [
      { epoch: '990', referenceGasPrice: '750' },
      { epoch: '991', referenceGasPrice: '5000' },
      { epoch: '991', referenceGasPrice: '5000' },
      { epoch: '992', referenceGasPrice: '9000' },
      { epoch: '992', referenceGasPrice: '9000' },
    ],
  );
  assert.deepEqual([r1.candidates, r2.candidates, r3.candidates, r4.candidates, r5.candidates], [1, 1, 1, 1, 1]);
  assert.equal(r5.rttMetrics.gasPriceRtts, 0, 'warm same-epoch legacy tick takes 0 gas price RTTs');

  // Also verify legacy warmup() seeds the current checkpoint epoch (0 gas RTTs on same-epoch tick 1, refreshes on rollover).
  const dir2 = mkdtempSync(join(tmpdir(), 'sui-gas-legacy-warmup-'));
  t.after(() => rmSync(dir2, { recursive: true, force: true }));
  const warmCache = new ReferenceGasPriceCache({
    ttlMs: 300_000,
    refreshLeadMs: 30_000,
    now: () => nowMs,
    fetcher: async () => chainRefGasPrice,
  });
  currentEpoch = '990';
  chainRefGasPrice = '750';
  currentSeq += 1n;
  const warmSeen = [];
  const warmKeeper = createSuiKeeper({
    config: loadSuiConfig({ SUI_MEV_LIVE_ARMED: '0', SUI_MEV_STATE_DIR: dir2, SUI_MEV_OPERATOR: addr('11'), SUI_MEV_TREASURY: addr('22'), SUI_MEV_GAS_PRICE_TTL_MS: '300000' }),
    rpc: { ...legacyRpc, gasPriceCache: warmCache },
    producer: { ...inner, produce: async (ctx) => { warmSeen.push(ctx.gas?.referenceGasPrice ?? null); return inner.produce(ctx); } },
    now: () => nowMs,
  });
  await warmKeeper.warmup();
  assert.equal(warmCache.stats().cachedEpoch, '990', 'legacy warmup seeds known checkpoint epoch');
  const wr1 = await warmKeeper.tick();
  assert.equal(wr1.rttMetrics.gasPriceRtts, 0, 'warmed same-epoch legacy tick takes 0 gas price RTTs');
  nowMs += 10_000;
  currentSeq += 1n;
  currentEpoch = '991';
  chainRefGasPrice = '5000';
  const wr2 = await warmKeeper.tick();
  assert.equal(wr2.candidates, 1);
  assert.deepEqual(warmSeen, ['750', '5000']);
});
