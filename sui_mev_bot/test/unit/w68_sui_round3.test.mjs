// W68 (lane-b) PR #765 review round 3: exact borrow <-> repay bijection in the signer policy, u64-bounded intermediate
// hops in the water-fill, and lender object mutability that never leaks onto stage objects. Fully offline, disarmed.
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import { buildDeepBookLstArbPtb, encodePtb } from '../../ptb_builder.mjs';
import {
  buildFrozenPtbExecutionRequest, createLiveSuiSigner, createSuiGasTelemetry, normalizeLenderPairs, verifySignablePtb,
} from '../../ptb_signer_seam.mjs';
import { decodeTransactionKind, encodeTransactionKind, normalizeSuiAddress } from '../../sui_bcs_ptb.mjs';
import { createSuiEd25519Keypair } from '../../sui_ed25519_signer.mjs';
import { waterFillSuiFlashloan } from '../../sui_flashloan_optimizer.mjs';
import { loadSuiConfig } from '../../sui_keeper.mjs';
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
const LST = `${LST_PKG}::lst::LST`;
const POOL = addr('a1');
const DEX = addr('a3');
const STAKING = addr('a4');
const SCALLOP = addr('a5');
const SCALLOP_VERSION = addr('a6');
const NAVI = addr('a7');
const CLOCK = normalizeSuiAddress('0x6');
const TREASURY = addr('b7');
const OPERATOR = addr('b8');
const RESERVE = 690_233n * S;
const HINTS = ['1000', '5000', '10000', '20000'].map((n) => (BigInt(n) * S).toString());

const row = (objectId, isv, type, json, owner = { kind: 'Shared', initialSharedVersion: String(isv) }) => ({
  objectId, version: '900', digest: 'Fixture1111111111111111111111111111111111111', owner, type, json,
});
function chain({ deepbook = 100_000n * S, scallop = 0n, navi = 0n } = {}) {
  return new Map([
    [POOL, row(POOL, 11, `${DEEPBOOK_PKG}::pool::Pool<${SUI}, ${USDC}>`, { vault: { base_balance: String(deepbook) } })],
    [DEX, row(DEX, 13, `${DEX_PKG}::amm::Pool`, { reserve_sui: String(RESERVE), reserve_lst: String(RESERVE) })],
    [STAKING, row(STAKING, 14, `${LST_PKG}::staking::Staking`, { rate_num: '1020228', rate_den: '1000000' })],
    [SCALLOP, row(SCALLOP, 15, `${SCALLOP_PKG}::market::Market`, { available_liquidity: String(scallop) })],
    [SCALLOP_VERSION, row(SCALLOP_VERSION, 16, `${SCALLOP_PKG}::version::Version`, {})],
    [NAVI, row(NAVI, 17, `${NAVI_PKG}::pool::Pool`, { available_liquidity: String(navi), fee_bps: '20' })],
    [CLOCK, row(CLOCK, 1, '0x2::clock::Clock', {})],
  ]);
}
const callLender = (source, object, pkg, extra = []) => ({
  source, object,
  borrow: { target: `${pkg}::flash_loan::borrow_flash_loan`, typeArgs: [SUI], args: [...extra, '$lender', '$amount'] },
  repay: { target: `${pkg}::flash_loan::repay_flash_loan`, typeArgs: [SUI], args: [...extra, '$lender', '$repayCoin', '$receipt'] },
});
const SCALLOP_LENDER = callLender('scallop', SCALLOP, SCALLOP_PKG, [{ object: SCALLOP_VERSION, mutable: false }]);
const NAVI_LENDER = callLender('navi', NAVI, NAVI_PKG);
const stage = (pkg, name, inputType, outputType, args) => ({ inputType, outputType, calls: [{ target: `${pkg}::${name}`, args }] });
function routeDoc({ id = 'sized', lenders = [], sizing = true, swap = stage(DEX_PKG, 'amm::swap', SUI, LST, [{ object: DEX }, '$coin']) } = {}) {
  return {
    id, kind: 'lst', protocol: 'haedal', dex: 'cetus', direction: 'discount',
    flash: { packageId: DEEPBOOK_PKG, poolId: POOL, baseType: SUI, quoteType: USDC, side: 'base', amounts: HINTS },
    stages: { swap, conversion: stage(LST_PKG, 'staking::redeem', LST, SUI, [{ object: STAKING }, '$coin']) },
    minProfitUnits: String(S),
    ...(sizing ? {
      sizing: {
        legs: [
          { kind: 'cpmm', reserveIn: { object: DEX, path: 'reserve_sui' }, reserveOut: { object: DEX, path: 'reserve_lst' } },
          { kind: 'linear', rateNum: { object: STAKING, path: 'rate_num' }, rateDen: { object: STAKING, path: 'rate_den' } },
        ],
        lenders,
      },
    } : {}),
  };
}
const registry = (...routes) => validateSuiRouteRegistry({ schema: 'apex.sui_mev_bot.route_registry.v1', routes });
async function produce(reg, objects, options = {}) {
  const rpc = { multiGetObjects: async (ids) => ids.map((id) => structuredClone(objects.get(id) ?? null)) };
  const producer = createSuiLiveCandidateProducer({ registry: reg, operator: OPERATOR, ...options });
  const entries = await producer.produce({ rpc, checkpoint: 42n, checkpointMs: SAMPLE_NOW_MS - 10, gas: { referenceGasPrice: '750', gasBudgetMist: '50000000' } }); // W69: gas read
  return { entries, describe: producer.describe() };
}

// ---------------------------------------------------------------------------------------------------------------
// P1: exact borrow <-> repay bijection
// ---------------------------------------------------------------------------------------------------------------

const LENDER_INPUT = { kind: 'shared', objectId: SCALLOP, initialSharedVersion: '15', mutable: true };
const call = (target, args) => ({ kind: 'MoveCall', target, typeArgs: [SUI], args });
const SCALLOP_BORROW = `${SCALLOP_PKG}::flash_loan::borrow_flash_loan`;
const SCALLOP_REPAY = `${SCALLOP_PKG}::flash_loan::repay_flash_loan`;
const NAVI_BORROW = `${NAVI_PKG}::flash_loan::borrow_flash_loan`;
const NAVI_REPAY = `${NAVI_PKG}::flash_loan::repay_flash_loan`;
const kindB64 = (commands, inputs = [LENDER_INPUT, { kind: 'pure', type: 'u64', value: '1000' }, { kind: 'pure', type: 'address', value: TREASURY }]) =>
  encodeTransactionKind({ inputs, commands }).toString('base64');

// The review's fixture: two borrows into a lender-only package, ONE repay passing Result(1) (the whole second borrow)
// and NestedResult(0, 1) (the first receipt); the borrowed coin goes to the treasury.
const REVIEW_REPRO = [
  call(SCALLOP_BORROW, [{ input: 0 }, { input: 1 }]),
  call(SCALLOP_BORROW, [{ input: 0 }, { input: 1 }]),
  call(SCALLOP_REPAY, [{ input: 0 }, { result: 1 }, { result: 0, index: 1 }]),
  { kind: 'TransferObjects', objects: [{ result: 0, index: 0 }], address: { input: 2 } },
];

test('P1 repro: a Result(b) reference cannot stand in for a receipt; two borrows with one repay are refused', () => {
  const reg = registry(routeDoc({ lenders: [SCALLOP_LENDER] }));
  const policy = { treasury: TREASURY, allowedPackages: reg.packages, lenderPairs: reg.lenderPairs };
  const verdict = verifySignablePtb(kindB64(REVIEW_REPRO), policy);
  assert.equal(verdict.ok, false);
  assert.ok(verdict.problems.includes('LENDER_CALL_UNPAIRED@1'), verdict.problems.join());
  assert.ok(verdict.problems.includes('LENDER_CALL_COUNT_MISMATCH'), verdict.problems.join());

  // The same shape, correctly paired (each receipt NestedResult(b, 1) consumed by its own repay), passes.
  const paired = [
    call(SCALLOP_BORROW, [{ input: 0 }, { input: 1 }]),
    call(SCALLOP_BORROW, [{ input: 0 }, { input: 1 }]),
    call(SCALLOP_REPAY, [{ input: 0 }, { result: 1, index: 0 }, { result: 0, index: 1 }]),
    call(SCALLOP_REPAY, [{ input: 0 }, { result: 0, index: 0 }, { result: 1, index: 1 }]),
  ];
  assert.deepEqual(verifySignablePtb(kindB64(paired), policy).problems, []);

  // NestedResult(b, k >= 2), or the receipt also handed to a second command, is unpaired.
  const nested2 = structuredClone(paired);
  nested2.push({ kind: 'TransferObjects', objects: [{ result: 1, index: 2 }], address: { input: 2 } });
  assert.ok(verifySignablePtb(kindB64(nested2), policy).problems.includes('LENDER_CALL_UNPAIRED@1'));
  const twice = structuredClone(paired);
  twice[3].args[1] = { result: 0, index: 1 }; // repay 3 now holds receipts 0 and 1
  const t = verifySignablePtb(kindB64(twice), policy);
  assert.ok(t.problems.includes('LENDER_CALL_UNPAIRED@0') && t.problems.includes('LENDER_CALL_UNPAIRED@3'), t.problems.join());
  // A lone "borrow" (e.g. a single-return Coin<T> function a tampered registry calls a borrow) with no repay.
  const lone = [call(SCALLOP_BORROW, [{ input: 0 }, { input: 1 }]), { kind: 'TransferObjects', objects: [{ result: 0 }], address: { input: 2 } }];
  const l = verifySignablePtb(kindB64(lone), policy);
  assert.ok(l.problems.includes('LENDER_CALL_UNPAIRED@0') && l.problems.includes('LENDER_CALL_COUNT_MISMATCH'), l.problems.join());
});

test('P1: a borrow may only be repaid through the repay target its registry lender declared with it', () => {
  const reg = registry(routeDoc({ lenders: [SCALLOP_LENDER, NAVI_LENDER] }));
  assert.deepEqual(reg.lenderPairs.map((p) => [...p]), [[SCALLOP_BORROW, SCALLOP_REPAY], [NAVI_BORROW, NAVI_REPAY]]);
  const policy = { treasury: TREASURY, allowedPackages: reg.packages, lenderPairs: reg.lenderPairs };
  const cross = [
    call(SCALLOP_BORROW, [{ input: 0 }, { input: 1 }]),
    call(NAVI_REPAY, [{ input: 0 }, { result: 0, index: 0 }, { result: 0, index: 1 }]),
  ];
  assert.ok(verifySignablePtb(kindB64(cross), policy).problems.includes('LENDER_CALL_UNPAIRED@0'));
  cross[1].target = SCALLOP_REPAY;
  assert.deepEqual(verifySignablePtb(kindB64(cross), policy).problems, []);

  // A real two-lender sized PTB still passes end to end.
  return produce(reg, chain({ deepbook: 5_000n * S, scallop: 500n * S, navi: 50_000n * S })).then(({ entries }) => {
    assert.equal(entries[0].plan.flash.loans.length, 3);
    const ptb = buildDeepBookLstArbPtb({ ...entries[0].plan, treasury: TREASURY });
    assert.deepEqual(verifySignablePtb(encodePtb(ptb), policy).problems, []);
  });
});

test('P1: lender pairs are validated; a caller-built policy object is never trusted as normalized', () => {
  assert.throws(() => normalizeLenderPairs([['0x2::coin::split', SCALLOP_REPAY]]), /framework/);
  assert.throws(() => normalizeLenderPairs([[SCALLOP_BORROW, SCALLOP_BORROW]]), /role|differ/);
  assert.throws(() => normalizeLenderPairs([[SCALLOP_BORROW]]), /invalid/);
  assert.throws(() => normalizeLenderPairs([[SCALLOP_BORROW, NAVI_REPAY], [NAVI_REPAY, NAVI_BORROW]]), /role/);
  const forged = { roles: new Map([['0x0000000000000000000000000000000000000000000000000000000000000002::coin::split', 'borrow']]), pairs: new Map() };
  const verdict = verifySignablePtb(kindB64(REVIEW_REPRO), { treasury: TREASURY, allowedPackages: new Set([DEX_PKG]), lenderPairs: forged });
  assert.deepEqual(verdict.problems, ['LENDER_CALLS_INVALID']);
});

test('P1: the live signer refuses the review fixture (verifyTreasury false) and accepts a paired one', (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'w68-r3-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const keypair = createSuiEd25519Keypair(Buffer.alloc(32, 0x42));
  const now = () => 1_796_266_000_000;
  const config = loadSuiConfig({
    SUI_MEV_LIVE_ARMED: '1', SUI_MEV_OPERATOR: keypair.address, SUI_MEV_TREASURY: TREASURY, SUI_MEV_STATE_DIR: join(dir, 'state'),
    SUI_MEV_MAX_GAS_BUDGET_MIST: '5000000',
  });
  const gasTelemetry = createSuiGasTelemetry({ now });
  gasTelemetry.record(6_000_000_000n, now());
  const reg = registry(routeDoc({ lenders: [SCALLOP_LENDER] }));
  const rpc = { simulateTransactionData: async () => null, executeTransaction: async () => null, getTransactionEffects: async () => null };
  const signer = createLiveSuiSigner({
    config, rpc, keypair, gasTelemetry, haltFiles: [join(dir, 'GLOBAL_HALT')], signerLockDir: join(dir, 'locks'),
    allowedPackages: reg.packages, lenderPairs: reg.lenderPairs, env: {}, now,
  });
  t.after(() => signer.close());
  const request = (bytes) => buildFrozenPtbExecutionRequest({
    chainIdentifier: '35834a8a', sender: keypair.address, treasury: TREASURY, bytes, gasPrice: '750', gasBudgetMist: 5_000_000n,
    expiresAtMs: now() + 5_000, checkpointSeq: 900n, epoch: '700',
    gasCoinLease: { ptbId: 'p1', leasedGasCoinId: addr('c3'), leasedGasCoinVersion: 700n, leasedGasCoinDigest: 'Fixture1111111111111111111111111111111111111', leasedGasCoinBalanceMist: 3_000_000_000n },
  });
  return (async () => {
    assert.equal(await signer.verifyTreasury(request(kindB64(REVIEW_REPRO))), false);
    const paired = [
      call(SCALLOP_BORROW, [{ input: 0 }, { input: 1 }]),
      call(SCALLOP_REPAY, [{ input: 0 }, { result: 0, index: 0 }, { result: 0, index: 1 }]),
    ];
    assert.equal(await signer.verifyTreasury(request(kindB64(paired))), true);
    assert.throws(() => createLiveSuiSigner({
      config, rpc, keypair, gasTelemetry, lock: { ok: true, held: () => true, release() {} }, allowedPackages: reg.packages,
      lenderPairs: [['0x2::coin::split', SCALLOP_REPAY]], env: {}, now,
    }), /lender pairs are invalid/);
  })();
});

test('follow-up: a stage may not call a DeepBook flash-loan function of any flash package at load time', () => {
  const flashStage = (fn) => stage(DEEPBOOK_PKG, `pool::${fn}`, SUI, LST, [{ object: DEX }, '$coin']);
  for (const fn of ['borrow_flashloan_base', 'return_flashloan_base', 'borrow_flashloan_quote', 'return_flashloan_quote']) {
    assert.throws(() => registry(routeDoc({ swap: flashStage(fn) })), /DeepBook flash-loan call/);
    // ...also from a sibling route without sizing.
    assert.throws(() => registry(routeDoc(), routeDoc({ id: 'sibling', sizing: false, swap: flashStage(fn) })), /DeepBook flash-loan call/);
  }
  // Other DeepBook pool functions (a swap through the flash package) stay allowed.
  assert.equal(registry(routeDoc({ swap: flashStage('swap_exact_base_for_quote') })).routes.length, 1);
});

// ---------------------------------------------------------------------------------------------------------------
// P2: intermediate hop outputs are u64 coins
// ---------------------------------------------------------------------------------------------------------------

test('P2: a total whose intermediate hop output exceeds u64 is infeasible; the search finds the feasible peak', () => {
  const legs = [{ kind: 'cpmm', reserveIn: 10n ** 18n, reserveOut: 10n ** 23n }, { kind: 'linear', rateNum: 102n, rateDen: 10n ** 7n }];
  const r = waterFillSuiFlashloan({ lenders: [{ source: 'deepbook', liquidity: 10n ** 18n }], legs });
  assert.equal(r.ok, true, r.reason);
  const hops = r.best.cycle.hopQuotes;
  assert.equal(hops.length, 2);
  for (const hop of hops) assert.ok(hop.amountOut <= U64_MAX, `hop output ${hop.amountOut} fits a u64 coin`);
  assert.ok(r.best.grossProfitUnits > 0n);
  // The unconstrained optimum (~9.95e15) would put ~9.85e20 in hop 0; the u64-feasible peak sits at the hop-0 boundary.
  assert.ok(r.best.borrowAmount < 2n * 10n ** 14n && r.best.borrowAmount > 10n ** 14n, `${r.best.borrowAmount}`);
  assert.ok(hops[0].amountOut > (U64_MAX * 99n) / 100n, 'within 1% of the u64 boundary');
});

test('follow-up: an infeasible point is valued in MIST, so it never outranks a valued feasible loss', () => {
  // A losing route valued at 1 unit = 1e6 MIST. Totals in (100, 600) are unfillable (the second lender's minimum is
  // 500): unvalued, such a point (~ -150) outranked every valued loss (<= -5e6 MIST) and the result was a spurious
  // CYCLE_INFEASIBLE. Valued, every point is a real loss and the refusal is the net-profit floor.
  const legs = [{ kind: 'linear', rateNum: 9n, rateDen: 10n }, { kind: 'linear', rateNum: 1n, rateDen: 1n }];
  const lenders = [{ source: 'deepbook', liquidity: 100n, minBorrow: 50n }, { source: 'deepbook', liquidity: 1_000n, minBorrow: 500n }];
  const r = waterFillSuiFlashloan({ lenders, legs, valuation: { numerator: 1_000_000n, denominator: 1n } });
  assert.equal(r.reason, 'NET_PROFIT_BELOW_MINIMUM');
});

// ---------------------------------------------------------------------------------------------------------------
// P3: lender mutability never leaks onto stage objects
// ---------------------------------------------------------------------------------------------------------------

const clockSwap = stage(DEX_PKG, 'amm::swap', SUI, LST, [{ object: DEX }, { object: CLOCK, mutable: false }, '$coin']);
const clockLender = (mutable) => callLender('scallop', SCALLOP, SCALLOP_PKG, [mutable === undefined ? { object: CLOCK } : { object: CLOCK, mutable }]);
const clockRows = (entry) => entry.sharedObjects.filter(([id]) => id === CLOCK);

test('P3: a read-only stage Clock stays read-only when sizing is off or the lender sharing it is unused', async () => {
  const reg = registry(routeDoc({ lenders: [clockLender()], swap: clockSwap })); // lender declares the Clock mutable
  assert.deepEqual(reg.routes[0].objectRefs.get(CLOCK), { mutable: false }, 'validation never upgrades a stage object');
  const fixed = await produce(reg, chain(), { sizing: false });
  assert.equal(fixed.entries.length, 4);
  for (const entry of fixed.entries) {
    assert.deepEqual(clockRows(entry).map((r) => r[2]), [false]);
    const ptb = buildDeepBookLstArbPtb({ ...entry.plan, treasury: TREASURY });
    assert.deepEqual(ptb.inputs.filter((i) => i.objectId === CLOCK).map((i) => i.mutable), [false]);
  }
  const unused = await produce(reg, chain({ deepbook: 100_000n * S, scallop: 50_000n * S }));
  assert.equal(unused.entries[0].plan.flash.loans, undefined);
  assert.deepEqual(clockRows(unused.entries[0]).map((r) => r[2]), [false]);
});

test('P3: only a used lender that asks for an object mutably upgrades that PTB input and lock (one row, one input)', async () => {
  const used = await produce(registry(routeDoc({ lenders: [clockLender()], swap: clockSwap })), chain({ deepbook: 5_000n * S, scallop: 50_000n * S }));
  const entry = used.entries[0];
  assert.equal(entry.plan.flash.loans.length, 2);
  assert.deepEqual(clockRows(entry).map((r) => r[2]), [true], 'one merged, mutable lock row');
  const ptb = buildDeepBookLstArbPtb({ ...entry.plan, treasury: TREASURY });
  assert.deepEqual(ptb.inputs.filter((i) => i.objectId === CLOCK).map((i) => i.mutable), [true], 'one merged, mutable input');
  const kind = decodeTransactionKind(Buffer.from(encodePtb(ptb), 'base64'));
  assert.ok(kind.commands.length > 0);

  // A lender that declares the Clock read-only keeps it read-only even when used.
  const ro = await produce(registry(routeDoc({ lenders: [clockLender(false)], swap: clockSwap })), chain({ deepbook: 5_000n * S, scallop: 50_000n * S }));
  assert.equal(ro.entries[0].plan.flash.loans.length, 2);
  assert.deepEqual(clockRows(ro.entries[0]).map((r) => r[2]), [false]);
  const roPtb = buildDeepBookLstArbPtb({ ...ro.entries[0].plan, treasury: TREASURY });
  assert.deepEqual(roPtb.inputs.filter((i) => i.objectId === CLOCK).map((i) => i.mutable), [false]);
});
