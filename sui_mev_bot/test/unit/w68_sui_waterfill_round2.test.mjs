// W68 (lane-b) PR #765 review round 2: lender-call isolation, u64 bounds + bounded search, minBorrow skip, and
// lender state / object handling of the water-filled registry PTB. Fully offline, disarmed.
import assert from 'node:assert/strict';
import test from 'node:test';

import { buildDeepBookLstArbPtb, encodePtb } from '../../ptb_builder.mjs';
import { normalizeLenderCalls, verifySignablePtb } from '../../ptb_signer_seam.mjs';
import { normalizeSuiAddress } from '../../sui_bcs_ptb.mjs';
import { waterFillSuiFlashloan } from '../../sui_flashloan_optimizer.mjs';
import { createSuiLiveCandidateProducer, validateSuiRouteRegistry } from '../../sui_live_candidate_producer.mjs';
import { SAMPLE_NOW_MS } from '../../sui_sample_fixture.mjs';

const S = 1_000_000_000n;
const U64_MAX = (1n << 64n) - 1n;
const addr = (byte) => normalizeSuiAddress(`0x${byte.repeat(32)}`);
const SUI = '0x2::sui::SUI';
const DEEPBOOK_PKG = addr('d1');
const DEX_PKG = addr('d2');
const LST_PKG = addr('d3');
const SCALLOP_PKG = addr('d4');
const NAVI_PKG = addr('d5');
const USDC = `${addr('e1')}::usdc::USDC`;
const DEEP = `${addr('e2')}::deep::DEEP`;
const LST = `${LST_PKG}::lst::LST`;
const POOL = addr('a1');
const POOL2 = addr('a2');
const DEX = addr('a3');
const STAKING = addr('a4');
const SCALLOP = addr('a5');
const SCALLOP_VERSION = addr('a6');
const NAVI = addr('a7');
const INNER = addr('aa');
const TREASURY = addr('b7');
const OPERATOR = addr('b8');
const RESERVE = 690_233n * S;
const HINTS = ['1000', '5000', '10000', '20000'].map((n) => (BigInt(n) * S).toString());
const MODEL_LEGS = [{ kind: 'cpmm', reserveIn: RESERVE, reserveOut: RESERVE }, { kind: 'linear', rateNum: 1_020_228n, rateDen: 1_000_000n }];
const sui = (units) => Number(units) / 1e9;

const row = (objectId, isv, type, json, owner = { kind: 'Shared', initialSharedVersion: String(isv) }) => ({
  objectId, version: '900', digest: 'Fixture1111111111111111111111111111111111111', owner, type, json,
});

function chain({ deepbook = 100_000n * S, deepbook2 = 0n, scallop = 0n, navi = 0n, reserve = RESERVE } = {}) {
  return new Map([
    [POOL, row(POOL, 11, `${DEEPBOOK_PKG}::pool::Pool<${SUI}, ${USDC}>`, { vault: { base_balance: String(deepbook) } })],
    [POOL2, row(POOL2, 12, `${DEEPBOOK_PKG}::pool::Pool<${DEEP}, ${SUI}>`, { vault: { quote_balance: String(deepbook2) } })],
    [DEX, row(DEX, 13, `${DEX_PKG}::amm::Pool`, { reserve_sui: String(reserve), reserve_lst: String(reserve) })],
    [STAKING, row(STAKING, 14, `${LST_PKG}::staking::Staking`, { rate_num: '1020228', rate_den: '1000000' })],
    [SCALLOP, row(SCALLOP, 15, `${SCALLOP_PKG}::market::Market`, { available_liquidity: String(scallop) })],
    [SCALLOP_VERSION, row(SCALLOP_VERSION, 16, `${SCALLOP_PKG}::version::Version`, {})],
    [NAVI, row(NAVI, 17, `${NAVI_PKG}::pool::Pool`, { available_liquidity: String(navi), fee_bps: '20' })],
  ]);
}

const callLender = (source, object, pkg, extra = []) => ({
  source, object,
  borrow: { target: `${pkg}::flash_loan::borrow_flash_loan`, typeArgs: [SUI], args: [...extra, '$lender', '$amount'] },
  repay: { target: `${pkg}::flash_loan::repay_flash_loan`, typeArgs: [SUI], args: [...extra, '$lender', '$repayCoin', '$receipt'] },
});
const SCALLOP_LENDER = callLender('scallop', SCALLOP, SCALLOP_PKG, [{ object: SCALLOP_VERSION, mutable: false }]);
const NAVI_LENDER = callLender('navi', NAVI, NAVI_PKG);
const DEEPBOOK2_LENDER = { source: 'deepbook_v3', object: POOL2, baseType: DEEP, quoteType: SUI, side: 'quote' };

const stage = (pkg, name, inputType, outputType, object) => ({ inputType, outputType, calls: [{ target: `${pkg}::${name}`, args: [{ object }, '$coin'] }] });
function routeDoc({ id = 'sized', lenders = [], sizing = true, swap = stage(DEX_PKG, 'amm::swap', SUI, LST, DEX), flashState, maxBorrow } = {}) {
  return {
    id, kind: 'lst', protocol: 'haedal', dex: 'cetus', direction: 'discount',
    flash: { packageId: DEEPBOOK_PKG, poolId: POOL, baseType: SUI, quoteType: USDC, side: 'base', amounts: HINTS, ...(maxBorrow ? { maxBorrow } : {}) },
    stages: { swap, conversion: stage(LST_PKG, 'staking::redeem', LST, SUI, STAKING) },
    minProfitUnits: String(S),
    ...(sizing ? {
      sizing: {
        legs: [
          { kind: 'cpmm', reserveIn: { object: DEX, path: 'reserve_sui' }, reserveOut: { object: DEX, path: 'reserve_lst' } },
          { kind: 'linear', rateNum: { object: STAKING, path: 'rate_num' }, rateDen: { object: STAKING, path: 'rate_den' } },
        ],
        lenders,
        ...(flashState ? { flashState } : {}),
      },
    } : {}),
  };
}
const registry = (...routes) => validateSuiRouteRegistry({ schema: 'apex.sui_mev_bot.route_registry.v1', routes });

async function produce(reg, objects, options = {}) {
  const requested = [];
  const rpc = { multiGetObjects: async (ids) => { requested.push(...ids); return ids.map((id) => structuredClone(objects.get(id) ?? null)); } };
  const producer = createSuiLiveCandidateProducer({ registry: reg, operator: OPERATOR, ...options });
  const entries = await producer.produce({ rpc, checkpoint: 42n, checkpointMs: SAMPLE_NOW_MS - 10, gas: { referenceGasPrice: '750', gasBudgetMist: '50000000' } }); // W69: gas read
  return { entries, describe: producer.describe(), requested };
}
const build = (entry) => buildDeepBookLstArbPtb({ ...entry.plan, treasury: TREASURY });

// ---------------------------------------------------------------------------------------------------------------
// P1-1 lender call isolation
// ---------------------------------------------------------------------------------------------------------------

test('P1-1: lender calls never join the stage package allowlist; the signer allows them only as exact borrow -> repay pairs', async () => {
  const reg = registry(routeDoc({ lenders: [SCALLOP_LENDER] }));
  assert.ok(!reg.packages.has(SCALLOP_PKG), 'lender-only package is not allowlisted whole');
  assert.deepEqual([...reg.lenderCalls], [
    [`${SCALLOP_PKG}::flash_loan::borrow_flash_loan`, 'borrow'], [`${SCALLOP_PKG}::flash_loan::repay_flash_loan`, 'repay'],
  ]);
  const { entries } = await produce(reg, chain({ deepbook: 5_000n * S, scallop: 50_000n * S }));
  const policy = { treasury: TREASURY, allowedPackages: reg.packages, lenderPairs: reg.lenderPairs };
  assert.equal(verifySignablePtb(encodePtb(build(entries[0])), policy).ok, true);

  // A stage calling any other function of the lender package: built, but the signer refuses it.
  const plan = structuredClone(entries[0].plan);
  plan.swap.calls[0].target = `${SCALLOP_PKG}::market::withdraw`;
  const other = verifySignablePtb(encodePtb(buildDeepBookLstArbPtb({ ...plan, treasury: TREASURY })), policy);
  assert.equal(other.ok, false);
  assert.ok(other.problems.some((p) => p.startsWith('MOVE_CALL_NOT_ALLOWED')), other.problems.join());

  // Post-build tampering: a stage command re-targeted at the borrow call, or the repay re-targeted away -> unpaired.
  const ptb = build(entries[0]);
  const swapAt = ptb.commands.findIndex((c) => c.kind === 'MoveCall' && c.target.endsWith('amm::swap'));
  const stageBorrow = structuredClone(ptb);
  stageBorrow.commands[swapAt].target = `${SCALLOP_PKG}::flash_loan::borrow_flash_loan`;
  assert.ok(verifySignablePtb(encodePtb(stageBorrow), policy).problems.includes(`LENDER_CALL_UNPAIRED@${swapAt}`));
  const repayAt = ptb.commands.findIndex((c) => c.kind === 'MoveCall' && c.target.endsWith('repay_flash_loan'));
  const noRepay = structuredClone(ptb);
  noRepay.commands[repayAt].target = `${SCALLOP_PKG}::flash_loan::keep_flash_loan`;
  const unpaired = verifySignablePtb(encodePtb(noRepay), policy);
  assert.ok(unpaired.problems.some((p) => p.startsWith('LENDER_CALL_UNPAIRED@')), unpaired.problems.join());
  assert.throws(() => normalizeLenderCalls([['0x2::coin::split', 'borrow']]), /framework/);
});

test('P1-1: a stage of any route may not call a registry lender call (own route, sizing off, or a sibling route)', () => {
  const upper = `0x${'D4'.repeat(32)}`; // the lender package, spelled differently
  const borrowCall = (pkg) => ({ inputType: SUI, outputType: LST, calls: [{ target: `${pkg}::flash_loan::borrow_flash_loan`, args: [{ object: DEX }, '$coin'] }] });
  assert.throws(() => registry(routeDoc({ lenders: [SCALLOP_LENDER], swap: borrowCall(SCALLOP_PKG) })), /registry flash-loan lender call/);
  assert.throws(() => registry(routeDoc({ lenders: [SCALLOP_LENDER], swap: borrowCall(upper) })), /registry flash-loan lender call/);
  assert.throws(() => registry(routeDoc({ lenders: [SCALLOP_LENDER] }), routeDoc({ id: 'sibling', sizing: false, swap: borrowCall(SCALLOP_PKG) })),
    /registry flash-loan lender call/);
  // Framework packages cannot lend; borrow and repay must be different calls even when spelled differently.
  const framework = { ...SCALLOP_LENDER, borrow: { ...SCALLOP_LENDER.borrow, target: '0x2::coin::split' } };
  assert.throws(() => registry(routeDoc({ lenders: [framework] })), /framework/);
  const lean = { ...callLender('scallop', SCALLOP, '0xd4'), repay: { ...SCALLOP_LENDER.repay, target: '0x00d4::flash_loan::borrow_flash_loan' } };
  lean.borrow.target = '0xd4::flash_loan::borrow_flash_loan';
  assert.throws(() => registry(routeDoc({ lenders: [lean] })), /different calls/);
  // A lender-call extra argument may not be another lender's object.
  const cross = callLender('navi', NAVI, NAVI_PKG, [{ object: SCALLOP }]);
  assert.throws(() => registry(routeDoc({ lenders: [SCALLOP_LENDER, cross] })), /flash-loan lender object/);
});

test('P1-1: the builder compares lender targets normalized, refuses framework lenders and stage use of a loan object', async () => {
  const reg = registry(routeDoc({ lenders: [SCALLOP_LENDER] }));
  const { entries } = await produce(reg, chain({ deepbook: 5_000n * S, scallop: 50_000n * S }));
  const tamper = (mutate, pattern) => {
    const plan = structuredClone(entries[0].plan);
    mutate(plan);
    assert.throws(() => buildDeepBookLstArbPtb({ ...plan, treasury: TREASURY }), pattern);
  };
  // 0xd4::m::f and 0x00d4::m::f are one call: borrow == repay is refused however it is spelled.
  tamper((p) => {
    p.flash.loans[1].borrow.target = '0xd4::flash_loan::borrow_flash_loan';
    p.flash.loans[1].repay.target = '0x00d4::flash_loan::borrow_flash_loan';
  }, /Invalid flash loan/);
  tamper((p) => { p.flash.loans[1].borrow.target = '0x2::coin::split'; }, /Invalid flash loan/);
  tamper((p) => { p.swap.calls[0].args[0] = { ...p.flash.loans[1].lender }; }, /may not use a flash-loan lender object/);
});

// ---------------------------------------------------------------------------------------------------------------
// P1-2 u64 bounds and a bounded search
// ---------------------------------------------------------------------------------------------------------------

test('P1-2: totals, repayments + floor and cycle outputs stay within u64; the search is bounded on u128 liquidity', () => {
  const big = [{ kind: 'cpmm', reserveIn: 10n ** 23n, reserveOut: 10n ** 23n }, MODEL_LEGS[1]];
  const floor = 10n ** 18n;
  for (const lenders of [
    [{ source: 'deepbook', liquidity: 12n * 10n ** 18n }, { source: 'deepbook', liquidity: 12n * 10n ** 18n }],
    [{ source: 'deepbook', liquidity: 10n ** 23n }],
    [{ source: 'deepbook', liquidity: (1n << 128n) - 1n }],
  ]) {
    const r = waterFillSuiFlashloan({ lenders, legs: big, minProfitUnits: floor });
    assert.equal(r.ok, true, r.reason);
    assert.ok(r.best.borrowAmount <= U64_MAX - floor);
    assert.ok(r.best.repayment + floor <= U64_MAX, 'repayment + floor fits a u64 coin');
    assert.ok(r.best.amountOut <= U64_MAX, 'cycle output fits a u64 coin');
    for (const loan of r.best.loans) assert.ok(loan.repayment <= U64_MAX - floor);
    assert.ok(r.evaluations <= 600, `bounded search: ${r.evaluations} evaluations`);
  }
  const small = waterFillSuiFlashloan({ lenders: [{ source: 'deepbook', liquidity: 5_000n * S }, { source: 'scallop', liquidity: 10n ** 23n }], legs: MODEL_LEGS });
  assert.ok(small.evaluations <= 600, `${small.evaluations} evaluations`);
  near(sui(small.best.borrowAmount), 6_632, 2, '1e23 liquidity still finds the optimum');
});

test('P1-2: two 1.2e19 DeepBook pools on a deep route produce a buildable sized PTB (no route dropped)', async () => {
  const reg = registry(routeDoc({ lenders: [DEEPBOOK2_LENDER] }));
  const objects = chain({ deepbook: 12n * 10n ** 18n, deepbook2: 12n * 10n ** 18n, reserve: 10n ** 23n });
  const { entries, describe } = await produce(reg, objects);
  assert.equal(entries.length, 1, JSON.stringify(describe.skipped));
  const total = BigInt(entries[0].plan.flash.amount);
  assert.ok(total + BigInt(reg.routes[0].minProfitUnits) <= U64_MAX);
  assert.ok(entries[0].sizing.evaluations <= 600);
  assert.ok(build(entries[0]).commands.length > 0, 'the PTB builds');
});

// ---------------------------------------------------------------------------------------------------------------
// P2-3 minBorrow skip
// ---------------------------------------------------------------------------------------------------------------

test('P2-3: a lender whose minimum borrow exceeds the remainder is skipped, not fatal for the total', () => {
  const base = [{ source: 'deepbook', liquidity: 5_000n * S }, { source: 'navi', liquidity: 50_000n * S, feeBps: 20n }];
  const without = waterFillSuiFlashloan({ lenders: base, legs: MODEL_LEGS });
  const withScallop = waterFillSuiFlashloan({
    lenders: [base[0], { source: 'scallop', liquidity: 50_000n * S, minBorrow: 25_000n * S }, base[1]], legs: MODEL_LEGS,
  });
  assert.ok(sui(without.best.grossProfitUnits) > 66.7, `${sui(without.best.grossProfitUnits)}`);
  near(sui(withScallop.best.grossProfitUnits), sui(without.best.grossProfitUnits), 0.000_001, 'adding a big-minimum lender costs nothing');
  assert.deepEqual(withScallop.best.loans.map((l) => l.source), ['DEEPBOOK_V3', 'NAVI']);
});

// ---------------------------------------------------------------------------------------------------------------
// P2-4 lender state and objects
// ---------------------------------------------------------------------------------------------------------------

test('P2-4a: a JSON-RPC dynamic-field flash state ({ name, value: { type, fields } }) is unwrapped', async () => {
  const reg = registry(routeDoc({ flashState: INNER }));
  const objects = chain();
  objects.set(INNER, row(INNER, 0, '0x2::dynamic_field::Field<u64, PoolInner>', {
    id: { id: INNER }, name: '1',
    value: { type: `${DEEPBOOK_PKG}::pool::PoolInner`, fields: { vault: { type: `${DEEPBOOK_PKG}::vault::Vault`, fields: { base_balance: String(100_000n * S) } } } },
  }, { kind: 'ObjectOwner', address: POOL }));
  const { entries, describe } = await produce(reg, objects);
  assert.equal(entries.length, 1, JSON.stringify(describe.lenderRejections));
  near(sui(entries[0].plan.flash.amount), 6_946, 1, 'sized from the unwrapped vault');
});

test('P2-4b: a secondary DeepBook lender whose pool type does not match its declared assets is refused', async () => {
  const reg = registry(routeDoc({ lenders: [DEEPBOOK2_LENDER] }));
  const objects = chain({ deepbook: 5_000n * S, deepbook2: 50_000n * S });
  objects.get(POOL2).type = `${DEEPBOOK_PKG}::pool::Pool<${USDC}, ${SUI}>`;
  const { entries, describe } = await produce(reg, objects);
  assert.deepEqual(describe.lenderRejections.map((r) => [r.source, r.reason]), [['DEEPBOOK_V3', 'LENDER_POOL_TYPE_MISMATCH']]);
  assert.equal(entries[0].plan.flash.amount, String(5_000n * S));
  assert.equal(entries[0].plan.flash.loans, undefined);
});

test('P2-4c: a non-shared secondary lender is refused with a reason and the rest still sizes a buildable PTB', async () => {
  const reg = registry(routeDoc({ lenders: [SCALLOP_LENDER] }));
  const objects = chain({ deepbook: 5_000n * S, scallop: 50_000n * S });
  objects.get(SCALLOP).owner = { kind: 'Immutable' };
  const { entries, describe } = await produce(reg, objects);
  assert.deepEqual(describe.lenderRejections.map((r) => [r.source, r.reason]), [['SCALLOP', 'LENDER_NOT_SHARED']]);
  assert.equal(entries.length, 1);
  assert.equal(entries[0].plan.flash.amount, String(5_000n * S));
  assert.ok(build(entries[0]).commands.length > 0);
});

test('P2-4d: only lenders a sized PTB borrows from are resolved and locked; none when sizing is off', async () => {
  const reg = registry(routeDoc({ lenders: [SCALLOP_LENDER] }));
  // DeepBook alone covers the optimum: Scallop is read for sizing but neither locked nor in the plan.
  const covered = await produce(reg, chain({ deepbook: 100_000n * S, scallop: 50_000n * S }));
  assert.equal(covered.entries[0].plan.flash.loans, undefined);
  assert.ok(!covered.entries[0].sharedObjects.some(([id]) => id === SCALLOP || id === SCALLOP_VERSION), 'unused lender not locked');
  // Used: its object and its extra (read-only) argument are locked.
  const used = await produce(reg, chain({ deepbook: 5_000n * S, scallop: 50_000n * S }));
  assert.ok(used.entries[0].sharedObjects.some(([id, , mutable]) => id === SCALLOP && mutable === true));
  assert.ok(used.entries[0].sharedObjects.some(([id, , mutable]) => id === SCALLOP_VERSION && mutable === false));
  // Sizing off: lender objects are neither fetched nor required (a missing lender object does not kill fixed sizes).
  const objects = chain();
  objects.delete(SCALLOP);
  objects.delete(SCALLOP_VERSION);
  const fixed = await produce(reg, objects, { sizing: false });
  assert.equal(fixed.entries.length, 4, JSON.stringify(fixed.describe.skipped));
  assert.ok(!fixed.requested.includes(SCALLOP) && !fixed.requested.includes(SCALLOP_VERSION));
  assert.ok(fixed.entries.every((e) => !e.sharedObjects.some(([id]) => id === SCALLOP)));
  // Sizing on with the lender object missing: that lender is refused, DeepBook still sizes.
  const missing = await produce(reg, objects);
  assert.equal(missing.entries.length, 1);
  assert.deepEqual(missing.describe.lenderRejections.map((r) => r.reason), ['LENDER_OBJECT_NOT_FOUND']);
});

function near(actual, expected, tolerance, label) {
  assert.ok(Math.abs(actual - expected) <= tolerance, `${label}: ${actual} vs ${expected}`);
}
