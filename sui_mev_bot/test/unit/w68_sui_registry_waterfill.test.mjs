// W68 (lane-b): registry routes are sized by the optimizer against live object state, and an optimum larger than the
// DeepBook flash pool is water-filled from the next-cheapest lenders into ONE PTB. Fully offline, disarmed.
//
// Model (the flash-loan audit's case): a constant-product SUI -> LST pool with 690,233 SUI on each side and an LST
// redemption at 1.020228 SUI. Listed fixed sizes 1k / 5k / 10k / 20k SUI earn at best 64.45 SUI (5k); the exact
// optimum is ~6,946 SUI for 69.90 SUI.
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import { buildDeepBookLstArbPtb, encodePtb, validateHotPotatoBalance } from '../../ptb_builder.mjs';
import { verifySignablePtb } from '../../ptb_signer_seam.mjs';
import { decodeTransactionKind, normalizeSuiAddress } from '../../sui_bcs_ptb.mjs';
import { quoteMultiHopCycle, waterFillSuiFlashloan } from '../../sui_flashloan_optimizer.mjs';
import { createSuiKeeper, loadSuiConfig } from '../../sui_keeper.mjs';
import { createSuiLiveCandidateProducer, validateSuiRouteRegistry } from '../../sui_live_candidate_producer.mjs';
import { SAMPLE_NOW_MS, createSuiSampleFixture } from '../../sui_sample_fixture.mjs';

const S = 1_000_000_000n; // MIST per SUI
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
const CETUS = addr('a8');
const BUCKET = addr('a9');
const RESERVE = 690_233n * S;
const RATE = [1_020_228n, 1_000_000n];
const MODEL_LEGS = [{ kind: 'cpmm', reserveIn: RESERVE, reserveOut: RESERVE }, { kind: 'linear', rateNum: RATE[0], rateDen: RATE[1] }];
const HINTS = ['1000', '5000', '10000', '20000'].map((n) => (BigInt(n) * S).toString());

const row = (objectId, isv, type, json) => ({
  objectId, version: '900', digest: 'Fixture1111111111111111111111111111111111111', owner: { kind: 'Shared', initialSharedVersion: String(isv) }, type, json,
});

function chain({ deepbook = 100_000n, deepbook2 = 0n, scallop = 0n, navi = 0n, naviBps = '100' } = {}) {
  return new Map([
    [POOL, row(POOL, 11, `${DEEPBOOK_PKG}::pool::Pool<${SUI}, ${USDC}>`, { vault: { base_balance: String(deepbook * S) } })],
    [POOL2, row(POOL2, 12, `${DEEPBOOK_PKG}::pool::Pool<${DEEP}, ${SUI}>`, { vault: { quote_balance: String(deepbook2 * S) } })],
    [DEX, row(DEX, 13, `${DEX_PKG}::amm::Pool`, { reserve_sui: String(RESERVE), reserve_lst: String(RESERVE) })],
    [STAKING, row(STAKING, 14, `${LST_PKG}::staking::Staking`, { rate_num: String(RATE[0]), rate_den: String(RATE[1]) })],
    [SCALLOP, row(SCALLOP, 15, `${SCALLOP_PKG}::market::Market`, { available_liquidity: String(scallop * S) })],
    [SCALLOP_VERSION, row(SCALLOP_VERSION, 16, `${SCALLOP_PKG}::version::Version`, {})],
    [NAVI, row(NAVI, 17, `${NAVI_PKG}::pool::Pool`, { available_liquidity: String(navi * S), fee_bps: naviBps })],
    [CETUS, row(CETUS, 18, `${DEX_PKG}::pool::Pool`, { coin_a: '1', is_pause: false, fee_rate: '2500' })],
    [BUCKET, row(BUCKET, 19, `${DEX_PKG}::flash::Pool`, { available_liquidity: '1' })],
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

function registry({ lenders = [], maxBorrow, sizing = true } = {}) {
  const stage = (pkg, name, inputType, outputType, object) => ({ inputType, outputType, calls: [{ target: `${pkg}::${name}`, args: [{ object }, '$coin'] }] });
  return validateSuiRouteRegistry({
    schema: 'apex.sui_mev_bot.route_registry.v1',
    routes: [{
      id: 'lst-discount-sized', kind: 'lst', protocol: 'haedal', dex: 'cetus', direction: 'discount',
      flash: { packageId: DEEPBOOK_PKG, poolId: POOL, baseType: SUI, quoteType: USDC, side: 'base', amounts: HINTS, ...(maxBorrow ? { maxBorrow } : {}) },
      stages: { swap: stage(DEX_PKG, 'amm::swap', SUI, LST, DEX), conversion: stage(LST_PKG, 'staking::redeem', LST, SUI, STAKING) },
      minProfitUnits: String(1n * S),
      ...(sizing ? {
        sizing: {
          legs: [
            { kind: 'cpmm', reserveIn: { object: DEX, path: 'reserve_sui' }, reserveOut: { object: DEX, path: 'reserve_lst' } },
            { kind: 'linear', rateNum: { object: STAKING, path: 'rate_num' }, rateDen: { object: STAKING, path: 'rate_den' } },
          ],
          lenders,
        },
      } : {}),
    }],
  });
}

function objectRpc(objects) {
  return { multiGetObjects: async (ids) => ids.map((id) => structuredClone(objects.get(id) ?? null)) };
}

async function produce(reg, objects, options = {}) {
  const producer = createSuiLiveCandidateProducer({ registry: reg, ...options });
  // W69: a sized route needs the keeper's gas read (0.05 SUI budget here), else it is refused with NO_GAS_PRICE.
  const entries = await producer.produce({ rpc: objectRpc(objects), checkpoint: 42n, checkpointMs: SAMPLE_NOW_MS - 10, gas: { referenceGasPrice: '750', gasBudgetMist: '50000000' } });
  return { entries, describe: producer.describe() };
}

const TREASURY = addr('b7');
const sui = (units) => Number(units) / 1e9;
const near = (actual, expected, tolerance, label) => assert.ok(Math.abs(actual - expected) <= tolerance, `${label}: ${actual} vs ${expected}`);

test('the optimizer reproduces the audit: fixed sizes peak at 64.45 SUI, the optimum is ~6,946 SUI for >= 69.9 SUI', () => {
  const fixed = HINTS.map((h) => quoteMultiHopCycle(MODEL_LEGS, BigInt(h)).amountOut - BigInt(h));
  near(sui(fixed.reduce((a, b) => (b > a ? b : a))), 64.45, 0.01, 'best fixed size');
  const r = waterFillSuiFlashloan({ lenders: [{ source: 'deepbook', liquidity: 100_000n * S }], legs: MODEL_LEGS, borrowHints: HINTS });
  assert.equal(r.ok, true);
  near(sui(r.best.borrowAmount), 6_946, 1, 'optimal size');
  assert.ok(r.best.grossProfitUnits >= 69_900_000_000n, `profit ${sui(r.best.grossProfitUnits)}`);
});

test('a registry route with live state is sized to ~6,946 SUI (one candidate, legacy single-loan PTB) instead of 4 fixed sizes', async () => {
  const { entries, describe } = await produce(registry(), chain());
  assert.equal(entries.length, 1);
  const [entry] = entries;
  near(sui(entry.plan.flash.amount), 6_946, 1, 'sized borrow');
  assert.equal(entry.plan.flash.loans, undefined, 'one DeepBook loan compiles exactly like before');
  assert.ok(BigInt(entry.sizing.expectedProfitUnits) >= 69_900_000_000n);
  assert.deepEqual(entry.sizing.lenders.map((l) => l.source), ['DEEPBOOK_V3']);
  assert.equal(describe.sized, 1);
  const ptb = buildDeepBookLstArbPtb({ ...entry.plan, treasury: TREASURY });
  assert.equal(validateHotPotatoBalance(ptb), true);

  // Owner kill switch (SUI_MEV_REGISTRY_SIZING=0) and routes without a sizing model keep the listed fixed sizes.
  assert.equal((await produce(registry(), chain(), { sizing: false })).entries.length, 4);
  assert.deepEqual((await produce(registry({ sizing: false }), chain())).entries.map((e) => e.plan.flash.amount), HINTS);
  // The owner's maxBorrow still bounds the total.
  const capped = await produce(registry({ maxBorrow: String(3_000n * S) }), chain());
  assert.equal(capped.entries[0].plan.flash.amount, String(3_000n * S));
});

test('an optimum above the DeepBook pool fills from the next-cheapest lender in ONE PTB; every repay is principal + fee', async () => {
  const reg = registry({ lenders: [NAVI_LENDER, SCALLOP_LENDER] }); // NAVI listed first but dearer: fee order wins
  const { entries } = await produce(reg, chain({ deepbook: 5_000n, scallop: 50_000n, navi: 50_000n, naviBps: '20' }));
  const flash = entries[0].plan.flash;
  assert.deepEqual(flash.loans.map((l) => l.kind), ['deepbook_v3', 'call']);
  assert.equal(flash.loans[0].amount, String(5_000n * S));
  assert.equal(flash.loans[1].lender.objectId, SCALLOP);
  const scallopPart = BigInt(flash.loans[1].amount);
  assert.equal(BigInt(flash.loans[1].fee), (scallopPart * 900n + 999_999n) / 1_000_000n, '9 bp, rounded up');
  assert.equal(BigInt(flash.amount), 5_000n * S + scallopPart);
  near(sui(flash.amount), 6_632, 2, 'total shrinks a little for the 9 bp fee');
  assert.ok(BigInt(entries[0].sizing.expectedProfitUnits) > 68n * S, 'beats every fixed size (64.45 SUI)');
  assert.ok(entries[0].sharedObjects.some(([id, , mutable]) => id === SCALLOP && mutable === true), 'lender object is locked');

  const ptb = buildDeepBookLstArbPtb({ ...entries[0].plan, treasury: TREASURY });
  const kind = decodeTransactionKind(Buffer.from(encodePtb(ptb), 'base64'));
  const u64 = (arg) => Buffer.from(kind.inputs[arg.input].bytes, 'hex').readBigUInt64LE();
  const targets = kind.commands.map((c) => (c.kind === 'MoveCall' ? c.target.split('::').slice(1).join('::') : c.kind));
  assert.deepEqual(targets, [
    'pool::borrow_flashloan_base', 'flash_loan::borrow_flash_loan', 'MergeCoins', 'amm::swap', 'staking::redeem',
    'SplitCoins', 'pool::return_flashloan_base', 'SplitCoins', 'flash_loan::repay_flash_loan',
    'SplitCoins', 'MergeCoins', 'coin::value', 'TransferObjects',
  ]);
  assert.equal(u64(kind.commands[5].amounts[0]), 5_000n * S, 'DeepBook repaid its principal');
  assert.deepEqual(kind.commands[6].args[2], { result: 0, index: 1 });
  assert.equal(u64(kind.commands[7].amounts[0]), scallopPart + BigInt(flash.loans[1].fee), 'Scallop repaid principal + fee');
  assert.deepEqual(kind.commands[8].args.at(-1), { result: 1, index: 1 });
  assert.equal(verifySignablePtb(encodePtb(ptb), { treasury: TREASURY, allowedPackages: reg.packages, lenderPairs: reg.lenderPairs }).ok, true);
  assert.ok(!reg.packages.has(SCALLOP_PKG), 'a lender-only package is never allowlisted whole');

  // A short repay, a dropped or reused receipt, or a stage calling the lender is refused before any byte is encoded.
  const tamper = (mutate, pattern) => {
    const plan = structuredClone(entries[0].plan);
    mutate(plan);
    assert.throws(() => buildDeepBookLstArbPtb({ ...plan, treasury: TREASURY }), pattern);
  };
  tamper((p) => { p.flash.loans[1].repay.args = p.flash.loans[1].repay.args.filter((a) => a !== '$receipt'); }, /flash-loan call arguments/);
  tamper((p) => { p.flash.loans[1].amount = String(BigInt(p.flash.loans[1].amount) - 1n); }, /do not match the borrow/);
  tamper((p) => { p.flash.loans[0].fee = '1'; }, /Invalid DeepBook flash loan/);
  tamper((p) => { p.swap.calls[0].target = p.flash.loans[1].repay.target; }, /belong to the composer/);
});

test('a second lender whose fee exceeds the marginal edge is not used; a zero-liquidity lender is skipped with a reason', async () => {
  // Marginal edge at 5,000 SUI is ~55 bp: a 100 bp lender adds nothing, the plan stays on DeepBook at its cap.
  const dear = await produce(registry({ lenders: [NAVI_LENDER] }), chain({ deepbook: 5_000n, navi: 50_000n, naviBps: '100' }));
  assert.equal(dear.entries[0].plan.flash.amount, String(5_000n * S));
  assert.equal(dear.entries[0].plan.flash.loans, undefined);
  near(sui(dear.entries[0].sizing.expectedProfitUnits), 64.45, 0.01, 'DeepBook-only profit');

  // Scallop (cheapest paid) is empty: skipped; the second DeepBook pool (SUI as quote) fills the rest at 0 bp.
  const reg = registry({ lenders: [SCALLOP_LENDER, DEEPBOOK2_LENDER] });
  const { entries, describe } = await produce(reg, chain({ deepbook: 5_000n, deepbook2: 50_000n, scallop: 0n }));
  assert.deepEqual(describe.lenderRejections.map((r) => [r.source, r.reason]), [['SCALLOP', 'INSUFFICIENT_LENDER_LIQUIDITY']]);
  const loans = entries[0].plan.flash.loans;
  assert.deepEqual(loans.map((l) => [l.kind, l.side, l.pool.objectId]), [['deepbook_v3', 'base', POOL], ['deepbook_v3', 'quote', POOL2]]);
  near(sui(entries[0].plan.flash.amount), 6_946, 1, 'two 0 bp pools reach the unconstrained optimum');
  const ptb = buildDeepBookLstArbPtb({ ...entries[0].plan, treasury: TREASURY });
  assert.equal(validateHotPotatoBalance(ptb), true, 'both DeepBook receipts returned with exact principal');
});

test('lenders the builder cannot encode are refused with a reason and never enter the PTB', async () => {
  const reg = registry({ lenders: [{ source: 'cetus', object: CETUS }, { source: 'bucket', object: BUCKET }] });
  const { entries, describe } = await produce(reg, chain({ deepbook: 5_000n }));
  assert.deepEqual(describe.lenderRejections.map((r) => [r.source, r.reason]), [
    ['CETUS_FLASH_SWAP', 'LENDER_CALL_NOT_ENCODED'], ['BUCKET', 'LENDER_CALL_NOT_ENCODED'],
  ]);
  assert.equal(entries[0].plan.flash.amount, String(5_000n * S));
  assert.ok(!entries[0].sharedObjects.some(([id]) => id === CETUS || id === BUCKET));
  assert.throws(() => registry({ lenders: [{ source: 'unknown', object: CETUS }] }), /source is not a lender the decoders read/);
  assert.throws(() => registry({ lenders: [{ ...SCALLOP_LENDER, object: DEX }] }), /already used by this route/);
  // Unreadable state or an unprofitable optimum skips the route with a reason (no candidate, nothing simulated).
  const broken = chain();
  broken.get(STAKING).json = {};
  assert.deepEqual((await produce(registry(), broken)).describe.skipped, [{ routeId: 'lst-discount-sized', reason: 'SIZING_STATE_UNREADABLE' }]);
  const flat = chain();
  flat.get(STAKING).json.rate_num = '1000000';
  assert.deepEqual((await produce(registry(), flat)).describe.skipped.map((s) => s.reason), ['SIZING_NET_PROFIT_BELOW_MINIMUM']);
});

test('a CLMM leg is decoded from the pool object every tick and sizes the same route', async () => {
  const objects = chain();
  objects.set(DEX, row(DEX, 13, `${DEX_PKG}::pool::Pool<${SUI}, ${LST}>`, {
    // W69: a CLMM leg quotes only inside its current tick range, so the model's range is made wide enough for the
    // optimum: tick -1 of a 6000-spacing pool, price on the upper edge (was tick 0, spacing 60, unbounded quote).
    current_sqrt_price: (1n << 64n).toString(), current_tick_index: { bits: 4294967295 }, liquidity: String(RESERVE),
    fee_rate: '0', tick_spacing: '6000', is_pause: false,
  }));
  const doc = registry();
  const raw = {
    schema: doc.schema,
    routes: [{
      id: 'lst-discount-clmm', kind: 'lst', protocol: 'haedal', dex: 'cetus', direction: 'discount',
      flash: { packageId: DEEPBOOK_PKG, poolId: POOL, baseType: SUI, quoteType: USDC, side: 'base', amounts: HINTS },
      stages: {
        swap: { inputType: SUI, outputType: LST, calls: [{ target: `${DEX_PKG}::pool::swap_a2b`, args: [{ object: DEX }, '$coin'] }] },
        conversion: { inputType: LST, outputType: SUI, calls: [{ target: `${LST_PKG}::staking::redeem`, args: [{ object: STAKING }, '$coin'] }] },
      },
      minProfitUnits: String(S),
      sizing: { legs: [{ kind: 'clmm', object: DEX, aToB: true, venue: 'cetus' }, { kind: 'linear', rateNum: { object: STAKING, path: 'rate_num' }, rateDen: { value: '1000000' } }] },
    }],
  };
  const { entries } = await produce(validateSuiRouteRegistry(raw), objects);
  near(sui(entries[0].plan.flash.amount), 6_946, 1, 'CLMM-sized borrow');
  assert.ok(BigInt(entries[0].sizing.expectedProfitUnits) >= 69_900_000_000n);
  objects.get(DEX).json.is_pause = true;
  assert.deepEqual((await produce(validateSuiRouteRegistry(raw), objects)).describe.skipped.map((s) => s.reason), ['SIZING_STATE_UNREADABLE']);
  raw.routes[0].sizing.legs[0].venue = 'uniswap';
  assert.throws(() => validateSuiRouteRegistry(raw), /decoded CLMM venue/);
});

// Dev-inspect stub: executes the model on the decoded PTB (sum of borrows through the pool, minus every repay split).
function modelInspect(sample) {
  return async (_sender, bytes) => {
    const kind = decodeTransactionKind(Buffer.from(bytes, 'base64'));
    const u64 = (arg) => Buffer.from(kind.inputs[arg.input].bytes, 'hex').readBigUInt64LE();
    const borrows = kind.commands.filter((c) => c.kind === 'MoveCall' && /borrow_flash/.test(c.target)).map((c) => u64(c.args.find((a) => kind.inputs[a.input]?.kind === 'pure')));
    const total = borrows.reduce((a, b) => a + b, 0n);
    const valueAt = kind.commands.findIndex((c) => c.kind === 'MoveCall' && c.target.endsWith('::coin::value'));
    const repaid = kind.commands.slice(0, valueAt).filter((c) => c.kind === 'SplitCoins').slice(0, borrows.length).reduce((a, c) => a + u64(c.amounts[0]), 0n);
    const profit = quoteMultiHopCycle(MODEL_LEGS, total).amountOut - repaid;
    const gasUsed = { computationCost: '100', storageCost: '20', storageRebate: '40' };
    if (profit < 0n) return { effects: { status: { status: 'failure', error: 'MoveAbort' }, gasUsed }, results: [] };
    const out = Buffer.alloc(8);
    out.writeBigUInt64LE(profit);
    const results = [];
    results[valueAt] = { returnValues: [[Array.from(out), 'u64']] };
    sample.calls.modelInspect = (sample.calls.modelInspect ?? 0) + 1;
    return { effects: { status: { status: 'success' }, gasUsed }, results };
  };
}

async function keeperTick(t, { sizing }) {
  const dir = mkdtempSync(join(tmpdir(), 'sui-waterfill-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const sample = createSuiSampleFixture({ treasury: TREASURY });
  const objects = chain({ deepbook: 5_000n, scallop: 50_000n });
  const rpc = { ...sample.rpc, ...objectRpc(objects), sui_devInspectTransactionBlock: modelInspect(sample) };
  const config = loadSuiConfig({ ...sample.env, SUI_MEV_STATE_DIR: dir, SUI_MEV_REGISTRY_SIZING: sizing });
  assert.equal(config.liveArmed, false);
  const producer = createSuiLiveCandidateProducer({ registry: registry({ lenders: [SCALLOP_LENDER] }), operator: config.operator, sizing: config.registrySizing });
  const keeper = createSuiKeeper({ config, rpc, producer, now: sample.now });
  return { report: await keeper.tick(), sample };
}

test('disarmed keeper simulates the water-filled two-lender PTB and plans it; with sizing off it plans the best fixed size', async (t) => {
  assert.equal(loadSuiConfig({}).registrySizing, true, 'registry sizing is on by default');
  assert.throws(() => loadSuiConfig({ SUI_MEV_REGISTRY_SIZING: 'yes' }), /SUI_MEV_REGISTRY_SIZING/);
  const sized = await keeperTick(t, { sizing: '1' });
  assert.equal(sized.report.reason, 'SCAN_COMPLETE');
  assert.equal(sized.report.submitted, 0);
  assert.equal(sized.report.candidates, 1);
  assert.equal(sized.report.profitable, 1);
  assert.equal(sized.sample.calls.modelInspect, 1);
  const sizedEdge = BigInt(sized.report.latestQuote.grossEdgeMist);
  assert.ok(sizedEdge > 68n * S, `sized edge ${sui(sizedEdge)}`);

  const fixed = await keeperTick(t, { sizing: '0' });
  assert.equal(fixed.report.candidates, 4);
  const fixedEdge = BigInt(fixed.report.latestQuote.grossEdgeMist);
  assert.ok(fixedEdge < sizedEdge, `fixed ${sui(fixedEdge)} < sized ${sui(sizedEdge)}`);
});
