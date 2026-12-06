// Wave 68 (Pure Lane B): zero-contract multi-lender split-route flashloan PTB compiler, end to end.
//
// Raw Sui pool / lender snapshots -> `optimizeSuiFlashloan` -> `buildOptimizedFlashloanPtb` (inside `sui_keeper.mjs`,
// no `entry.buildPtb` callback, no prebuilt bytes) -> BCS decode -> dry-run on a mock chain that interprets every
// PTB command (hot-potato receipts, by-value coins, exact repayments, treasury balance change) -> real Ed25519
// signature -> N=16 owned gas-coin pool execution. 100% offline: zero network calls, zero real keys.

import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { performance } from 'node:perf_hooks';
import test from 'node:test';

import { decodeClmmPoolSnapshot, decodeFlashloanLenderSnapshot } from '../../sui_pool_snapshot_decoder.mjs';
import { optimizeSuiFlashloan } from '../../sui_flashloan_optimizer.mjs';
import {
  decodeTransactionData, decodeTransactionKind, encodeTransactionData, normalizeSuiAddress, toBase58, u64,
} from '../../sui_bcs_ptb.mjs';
import { createSuiEd25519Keypair, suiTransactionDigest, verifySuiTransactionSignature } from '../../sui_ed25519_signer.mjs';
import { createLiveSuiSigner, createSuiGasTelemetry, verifySignablePtb } from '../../ptb_signer_seam.mjs';
import {
  OPTIMIZED_PTB_SCHEMA, SuiPtbCompileError, buildOptimizedFlashloanPtb, encodePtb,
} from '../../ptb_builder.mjs';
import { createSuiKeeper, loadSuiConfig } from '../../sui_keeper.mjs';

const INITIAL_MS = 1_800_000_000_000;
const SUI = '0x2::sui::SUI';
const LST = '0x123::lst::LST';
const SUI_UNIT = 1_000_000_000n;
const KEY = createSuiEd25519Keypair(Buffer.alloc(32, 68));
const OPERATOR = KEY.address;
const TREASURY = '0x' + 'ab'.repeat(32);
const LENDER_PKG = '0x' + 'b0'.repeat(32);
const DEEPBOOK_PKG = '0x' + 'b1'.repeat(32);
const CETUS_PKG = '0x' + 'c1'.repeat(32);
const TURBOS_PKG = '0x' + 'c2'.repeat(32);
const BLUEFIN_PKG = '0x' + 'c3'.repeat(32);
const LST_PKG = '0x' + 'c4'.repeat(32);
const ROGUE_PKG = '0x' + 'dd'.repeat(32);
const ALLOWED = [LENDER_PKG, DEEPBOOK_PKG, CETUS_PKG, TURBOS_PKG, BLUEFIN_PKG, LST_PKG];
const CLOCK = { kind: 'shared', objectId: '0x6', initialSharedVersion: '1', mutable: false };
const BUDGET = 50_000_000n;

const oid = (hexByte) => '0x' + hexByte.repeat(32);

function makeTempDir(t, prefix) {
  const dir = mkdtempSync(join(tmpdir(), prefix));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function scaledSqrtX64(num, den) {
  const target = (BigInt(num) << 128n) / BigInt(den);
  let x = 1n << (BigInt(target.toString(2).length + 1) >> 1n);
  while (true) {
    const y = (x + target / x) >> 1n;
    if (y >= x) return x;
    x = y;
  }
}

function encodeI32Bits(signedVal) {
  const v = BigInt(signedVal);
  return v < 0n ? (v + (1n << 32n)).toString() : v.toString();
}

/** Mainnet-layout JSON-RPC CLMM object (Cetus-style fields). */
function clmmObject({ poolId, edgeNum, liquiditySui = 600n, feeRate = 500n, initialSharedVersion = '101' }) {
  const type = `0x1eabed72c53feb3805120a081dc15963c204dc8d091542592abaf7a35689b2fb::pool::Pool<${SUI}, ${LST}>`;
  return {
    data: {
      objectId: poolId,
      version: '88001',
      digest: toBase58(Buffer.alloc(32, 0x11)),
      type,
      owner: { Shared: { initial_shared_version: initialSharedVersion } },
      content: {
        dataType: 'moveObject',
        type,
        fields: {
          current_sqrt_price: scaledSqrtX64(edgeNum, 100n).toString(),
          current_tick_index: { fields: { bits: encodeI32Bits(-100) } },
          liquidity: (liquiditySui * SUI_UNIT).toString(),
          fee_rate: feeRate.toString(),
          tick_spacing: 10,
          is_pause: false,
          coin_a: { fields: { value: (250n * SUI_UNIT).toString() } },
          coin_b: { fields: { value: (250n * SUI_UNIT).toString() } },
        },
      },
    },
  };
}

/** Mainnet-layout Bucket flashloan reserve object (5 bps fee). */
function bucketLenderObject({ poolId, liquiditySui = 400n }) {
  const type = `0xce7ff77a83ea0cb6fd39bd8748e2ec89a3f41e8efdc3f4eb123e0ca37b184db2::buck::BucketProtocol<${SUI}>`;
  return {
    data: {
      objectId: poolId,
      version: '88005',
      digest: toBase58(Buffer.alloc(32, 0x55)),
      type,
      owner: { Shared: { initial_shared_version: '505' } },
      content: {
        dataType: 'moveObject',
        type,
        fields: {
          available_liquidity: { fields: { value: (liquiditySui * SUI_UNIT).toString() } },
          borrowing_enabled: true,
          is_pause: false,
          is_frozen: false,
          fee_bps: '5',
        },
      },
    },
  };
}

const VENUES = [
  { venue: 'cetus', pkg: CETUS_PKG, isv: '101' },
  { venue: 'turbos', pkg: TURBOS_PKG, isv: '202' },
  { venue: 'bluefin', pkg: BLUEFIN_PKG, isv: '303' },
];

/** Declarative, allowlisted Move descriptors for one opportunity (what a route registry would publish). */
function routeDescriptorsFor({ lenderId, dexPools, redeemId, coinType = SUI }) {
  return {
    coinType,
    lenders: [{
      object: { kind: 'shared', objectId: lenderId, initialSharedVersion: '505', mutable: true },
      borrowTarget: `${LENDER_PKG}::flash::flash_borrow`,
      repayTarget: `${LENDER_PKG}::flash::flash_repay`,
      typeArgs: [coinType],
    }],
    pools: [
      ...dexPools.map((pool, i) => ({
        poolId: pool,
        initialSharedVersion: VENUES[i].isv,
        swapTarget: `${VENUES[i].pkg}::router::swap_exact_in`,
        typeArgs: [coinType, LST],
        inCoinType: coinType,
        outCoinType: LST,
        args: ['$object', '$coin', '$minOut', CLOCK],
      })),
      {
        poolId: redeemId,
        initialSharedVersion: '1',
        swapTarget: `${LST_PKG}::stake::instant_redeem`,
        inCoinType: LST,
        outCoinType: coinType,
      },
    ],
    slippageBps: 300n,
  };
}

/** Optimizer-native candidate: raw snapshots + route descriptors, and NO buildPtb / ptb / bytes. */
function makeOpportunity({
  id, lenderId, dexPools, redeemId, edges, nowMs, liquiditySui = [600n, 550n, 700n], coinType = SUI, valuation,
}) {
  return {
    kind: 'optimizer',
    id,
    checkpoint: '12',
    oracleMs: nowMs,
    computationCostMist: 200_000n,
    storageCostMist: 50_000n,
    gasBudgetMist: BUDGET,
    lenders: [{ rawObject: bucketLenderObject({ poolId: lenderId }), source: 'BUCKET' }],
    legs: [
      dexPools.map((poolId, i) => ({
        rawObject: clmmObject({ poolId, edgeNum: edges[i], liquiditySui: liquiditySui[i], initialSharedVersion: VENUES[i].isv }),
        venue: VENUES[i].venue,
        aToB: true,
      })),
      [{ kind: 'linear', venue: 'haedal', poolId: redeemId, rateNum: 100n, rateDen: 100n, feePpm: 0n }],
    ],
    routeDescriptors: routeDescriptorsFor({ lenderId, dexPools, redeemId, coinType }),
    ...(valuation ? { valuation } : {}),
  };
}

// -----------------------------------------------------------------------------------------------------------------
// Mock chain: interprets decoded PTB commands with Move semantics relevant to flashloans.
// -----------------------------------------------------------------------------------------------------------------

function readU64Hex(hex) { return Buffer.from(hex, 'hex').readBigUInt64LE(); }

function createMockChain({ swapRateBps = 10_250n, redeemRateBps = 10_000n, lenderFeePpm = 500n } = {}) {
  const fn = (pkg, rest) => `${normalizeSuiAddress(pkg)}::${rest}`;
  const pkgFns = {
    [fn(LENDER_PKG, 'flash::flash_borrow')]: 'borrow',
    [fn(LENDER_PKG, 'flash::flash_repay')]: 'repay',
    [fn(DEEPBOOK_PKG, 'pool::borrow_flashloan_base')]: 'borrow',
    [fn(DEEPBOOK_PKG, 'pool::return_flashloan_base')]: 'repay',
    [fn(DEEPBOOK_PKG, 'pool::swap_exact_base_for_quote')]: 'deepbook_swap',
    [fn('0x2', 'coin::value')]: 'value',
    [fn('0x2', 'coin::zero')]: 'zero',
    [fn('0x2', 'coin::destroy_zero')]: 'destroy_zero',
  };
  for (const { pkg } of VENUES) pkgFns[fn(pkg, 'router::swap_exact_in')] = 'swap';
  pkgFns[fn(LST_PKG, 'stake::instant_redeem')] = 'redeem';

  // `redeemProfit`: redeem pool id -> exact settlement profit (output = everything owed + profit).
  const state = { swapRateBps, redeemRateBps, lenderFeePpm, deepbookFeePpm: 0n, redeemProfit: new Map(), tamper: null };

  function run(kind, { sender = null, gas = null } = {}) {
    const results = [];
    const receipts = [];
    const balanceChanges = new Map();
    const credit = (owner, type, amount) => {
      const key = owner + '|' + type;
      balanceChanges.set(key, (balanceChanges.get(key) ?? 0n) + amount);
    };
    const inputs = kind.inputs;
    let borrowType = null;
    function value(arg) {
      if (Object.hasOwn(arg, 'input')) {
        const input = inputs[arg.input];
        return input.kind === 'pure' ? { pure: input.bytes } : { object: input };
      }
      return results[arg.result][arg.index ?? 0];
    }
    function takeCoin(arg) {
      const coin = value(arg);
      if (!coin || coin.kind !== 'coin' || coin.moved) throw new Error('COIN_MOVED_OR_INVALID');
      coin.moved = true;
      return coin;
    }
    const pureU64 = (arg) => readU64Hex(value(arg).pure);
    const newCoin = (type, amount) => ({ kind: 'coin', type, amount });
    try {
      for (const command of kind.commands) {
        if (command.kind === 'SplitCoins') {
          const coin = value(command.coin);
          if (coin.kind !== 'coin' || coin.moved) throw new Error('COIN_MOVED');
          results.push(command.amounts.map((a) => {
            const amount = pureU64(a);
            if (amount > coin.amount) throw new Error('INSUFFICIENT_COIN_BALANCE');
            coin.amount -= amount;
            return newCoin(coin.type, amount);
          }));
        } else if (command.kind === 'MergeCoins') {
          const dest = value(command.destination);
          if (dest.kind !== 'coin' || dest.moved) throw new Error('COIN_MOVED');
          for (const src of command.sources) {
            const coin = takeCoin(src);
            if (coin.type !== dest.type) throw new Error('COIN_TYPE_MISMATCH');
            dest.amount += coin.amount;
          }
          results.push([]);
        } else if (command.kind === 'TransferObjects') {
          const owner = '0x' + Buffer.from(value(command.address).pure, 'hex').toString('hex');
          for (const obj of command.objects) {
            const coin = takeCoin(obj);
            credit(owner, coin.type, coin.amount);
          }
          results.push([]);
        } else {
          const role = pkgFns[command.target];
          if (!role) throw new Error('UNKNOWN_MOVE_FUNCTION');
          if (role === 'borrow') {
            const lender = value(command.args[0]).object.objectId;
            const amount = pureU64(command.args[1]);
            const deepbook = command.target.includes('borrow_flashloan');
            const fee = (amount * (deepbook ? state.deepbookFeePpm : state.lenderFeePpm) + 999_999n) / 1_000_000n;
            const receipt = { kind: 'receipt', lender, owed: amount + fee, consumed: false };
            receipts.push(receipt);
            borrowType ??= command.typeArgs[0];
            results.push([newCoin(command.typeArgs[0], amount), receipt]);
          } else if (role === 'repay') {
            const lender = value(command.args[0]).object.objectId;
            const coin = takeCoin(command.args[1]);
            const receipt = value(command.args[2]);
            if (receipt?.kind !== 'receipt' || receipt.consumed || receipt.lender !== lender) throw new Error('RECEIPT_MISMATCH');
            if (coin.amount !== receipt.owed) throw new Error('REPAY_AMOUNT_MISMATCH');
            receipt.consumed = true;
            results.push([]);
          } else if (role === 'swap') {
            const coin = takeCoin(command.args[1]);
            const out = coin.amount * state.swapRateBps / 10_000n;
            if (out < pureU64(command.args[2])) throw new Error('SLIPPAGE');
            results.push([newCoin(LST, out)]);
          } else if (role === 'deepbook_swap') {
            // DeepBook V3: (pool, Coin<Base>, Coin<DEEP>, min_out, clock) -> (Coin<Base>, Coin<Quote>, Coin<DEEP>)
            const base = takeCoin(command.args[1]);
            const deep = takeCoin(command.args[2]);
            const out = base.amount * state.swapRateBps / 10_000n;
            if (out < pureU64(command.args[3])) throw new Error('SLIPPAGE');
            results.push([newCoin(base.type, 0n), newCoin(LST, out), newCoin(deep.type, deep.amount)]);
          } else if (role === 'redeem') {
            const pool = value(command.args[0]).object.objectId;
            const coin = takeCoin(command.args[1]);
            const owed = receipts.reduce((sum, r) => sum + r.owed, 0n);
            const out = state.redeemProfit.has(pool) ? owed + state.redeemProfit.get(pool)
              : coin.amount * state.redeemRateBps / 10_000n;
            results.push([newCoin(borrowType, out)]);
          } else if (role === 'zero') {
            results.push([newCoin(command.typeArgs[0], 0n)]);
          } else if (role === 'destroy_zero') {
            if (takeCoin(command.args[0]).amount !== 0n) throw new Error('ENonZero');
            results.push([]);
          } else if (role === 'value') {
            const coin = value(command.args[0]);
            results.push([{ returnValue: [Array.from(u64(coin.amount)), 'u64'] }]);
          }
        }
      }
      if (receipts.some((r) => !r.consumed)) throw new Error('UNCONSUMED_HOT_POTATO');
      // Move linearity: Coin<T> has no `drop`; any value left unconsumed aborts the transaction.
      if (results.some((slot) => slot.some((v) => v.kind === 'coin' && !v.moved))) throw new Error('UnusedValueWithoutDrop');
    } catch (err) {
      return { ok: false, code: err.message, results: [] };
    }
    if (sender && gas) {
      const gasNet = BigInt(gas.computationCost) + BigInt(gas.storageCost) - BigInt(gas.storageRebate);
      credit(sender, SUI, -gasNet);
    }
    let changes = [...balanceChanges.entries()].map(([key, amount]) => {
      const [owner, coinType] = key.split('|');
      return { owner: { AddressOwner: owner }, coinType, amount: amount.toString() };
    });
    if (state.tamper) changes = state.tamper(changes);
    return {
      ok: true,
      results: results.map((slot) => ({ returnValues: slot.filter((v) => v.returnValue).map((v) => v.returnValue) })),
      balanceChanges: changes,
    };
  }
  return { state, run };
}

function makeArmedFixture(t, { coinCount = 6, prefix = 'w68-ptb-e2e-' } = {}) {
  const stateDir = makeTempDir(t, prefix);
  const env = {
    SUI_MEV_LIVE_ARMED: '1',
    SUI_MEV_OPTIMIZER_ENABLED: '1',
    SUI_MEV_MAX_PARALLEL_LANES: '16',
    SUI_MEV_OPERATOR: OPERATOR,
    SUI_MEV_TREASURY: TREASURY,
    SUI_MEV_STATE_DIR: stateDir,
    SUI_MEV_MAX_GAS_BUDGET_MIST: BUDGET.toString(),
    SUI_MEV_MIN_NET_PROFIT_MIST: '1000000',
    SUI_MEV_ALLOWED_PACKAGES: ALLOWED.join(','),
  };
  const config = loadSuiConfig(env);
  const chain = createMockChain();
  const clock = { time: INITIAL_MS, epoch: '9' };
  const now = () => clock.time;
  const coins = Array.from({ length: coinCount }, (_, i) => ({
    coinObjectId: '0x' + (0xe0 + i).toString(16).repeat(32),
    digest: toBase58(Buffer.alloc(32, i + 1)),
    version: '700',
    balance: '3000000000',
  }));
  const byId = new Map(coins.map((c) => [c.coinObjectId, c]));
  const log = { kindSims: [], dryRuns: [], executed: [], inFlight: 0, maxInFlight: 0 };
  const gasFor = (price) => ({ computationCost: (BigInt(price) * 1_000n).toString(), storageCost: '20000', storageRebate: '10000' });

  const rpc = {
    sui_getChainIdentifier: async () => '35834a8a',
    getLatestCheckpointHeader: async () => ({ sequenceNumber: '12', timestampMs: now(), epoch: clock.epoch, referenceGasPrice: '100' }),
    suix_getBalance: async () => ({ coinType: SUI, totalBalance: (BigInt(coinCount) * 3_000_000_000n).toString() }),
    sui_getReferenceGasPrice: async () => '100',
    suix_getCoins: async () => ({ data: coins, hasNextPage: false, nextCursor: null }),
    multiGetObjects: async (ids) => ids.map((id) => {
      const c = byId.get(id);
      return c ? {
        objectId: c.coinObjectId,
        version: c.version,
        digest: c.digest,
        owner: { kind: 'AddressOwner', address: OPERATOR },
        type: `0x2::coin::Coin<${SUI}>`,
        json: { balance: c.balance },
      } : null;
    }),
    // Keeper Wave-2 dev-inspect of the compiled TransactionKind (no sender / gas data).
    simulateTransaction: async (_sender, kindB64) => {
      const kind = decodeTransactionKind(Buffer.from(kindB64, 'base64'));
      const out = chain.run(kind);
      log.kindSims.push({ kind, out });
      return out.ok
        ? { effects: { status: { status: 'success' }, gasUsed: gasFor('100') }, results: out.results }
        : { effects: { status: { status: 'failure', error: out.code }, gasUsed: gasFor('100') }, error: out.code, results: [] };
    },
    // Live signer dry-run of the full TransactionData (sender + owned gas coin + budget + expiration).
    simulateTransactionData: async (txB64) => {
      const tx = decodeTransactionData(txB64);
      const gas = gasFor(tx.gasData.price);
      const out = chain.run(tx.kind, { sender: tx.sender, gas });
      log.dryRuns.push({ tx, out });
      const digest = suiTransactionDigest(Buffer.from(txB64, 'base64'));
      if (!out.ok) return { executed: { digest, status: 'failure', gasUsed: gas }, results: [] };
      return { executed: { digest, status: 'success', gasUsed: gas }, results: out.results, balanceChanges: out.balanceChanges };
    },
    executeTransaction: async (txB64, signatures) => {
      log.inFlight += 1;
      log.maxInFlight = Math.max(log.maxInFlight, log.inFlight);
      await new Promise((r) => setTimeout(r, 15));
      log.inFlight -= 1;
      const txBytes = Buffer.from(txB64, 'base64');
      const tx = decodeTransactionData(txB64);
      log.executed.push({ tx, signatures, sigOk: verifySuiTransactionSignature(txBytes, signatures[0], { expectedAddress: OPERATOR }) });
      const coin = byId.get(tx.gasData.payment[0].objectId);
      coin.version = String(BigInt(coin.version) + 1n);
      return { digest: suiTransactionDigest(txBytes), status: 'success', gasUsed: gasFor(tx.gasData.price), effects: null };
    },
    getTransactionEffects: async () => null,
  };

  async function tick(entries) {
    const gasTelemetry = createSuiGasTelemetry({ now });
    const signer = createLiveSuiSigner({
      config,
      rpc,
      keypair: KEY,
      gasTelemetry,
      env,
      now,
      allowedPackages: ALLOWED,
      signerLockDir: join(stateDir, 'signer'),
      haltFiles: [join(stateDir, 'HALT')],
    });
    try {
      return await createSuiKeeper({
        config,
        rpc,
        signer,
        gasTelemetry,
        now,
        haltFiles: [join(stateDir, 'HALT')],
        candidates: async () => entries,
      }).tick();
    } finally {
      signer.close();
    }
  }
  return { stateDir, config, chain, clock, now, log, coins, tick };
}

function decodedRoute(opportunity) {
  const lenders = opportunity.lenders.map((l) => decodeFlashloanLenderSnapshot(l.rawObject, { source: l.source }));
  const legs = opportunity.legs.map((leg) => leg.map((p) => (p.rawObject ? decodeClmmPoolSnapshot(p.rawObject, p) : p)));
  return { lenders, legs };
}

// =============================================================================
// 1. Compiler: exact structure, determinism, BCS round trip, allowlist & hot-potato pairing
// =============================================================================

test('buildOptimizedFlashloanPtb compiles a decoded 3-DEX split route into deterministic, signable BCS PTB bytes', () => {
  const opp = makeOpportunity({
    id: 'unit', lenderId: oid('31'), dexPools: [oid('21'), oid('22'), oid('23')], redeemId: oid('24'),
    edges: [104n, 103n, 102n], nowMs: INITIAL_MS,
  });
  const { lenders, legs } = decodedRoute(opp);
  const opt = optimizeSuiFlashloan({ lenders, legs, gasCostMist: 250_000n, minNetProfitMist: 1n });
  assert.equal(opt.ok, true);
  const best = opt.best;
  const hop0 = best.cycle.hopQuotes[0];
  assert.ok(hop0.allocations.length >= 2, 'optimizer split the borrowed SUI across >= 2 DEX venues');
  assert.equal(hop0.allocations.reduce((s, a) => s + a.amountIn, 0n), best.borrowAmount, 'allocations conserve principal');

  const args = { optimization: best, routeDescriptors: opp.routeDescriptors, treasury: TREASURY,
    minProfitMist: 1_000_000n, allowedPackages: ALLOWED, operator: OPERATOR };
  const compiled = buildOptimizedFlashloanPtb(args);
  const again = buildOptimizedFlashloanPtb(structuredClone(args));
  assert.equal(compiled.bytes, again.bytes, 'byte-for-byte deterministic');
  assert.equal(compiled.bytes, encodePtb(compiled.ptb));
  assert.equal(compiled.ptb.compiled.schema, OPTIMIZED_PTB_SCHEMA);
  assert.ok(compiled.commandCount <= 1024 && compiled.inputCount <= 2048);

  const kind = decodeTransactionKind(Buffer.from(compiled.bytes, 'base64'));
  const k = hop0.allocations.length;
  const targets = kind.commands.map((c) => c.kind === 'MoveCall' ? c.target.split('::').slice(1).join('::') : c.kind);
  assert.deepEqual(targets, [
    'flash::flash_borrow',
    'SplitCoins', // k-1 exact parts, remainder stays on the borrowed coin
    ...Array(k).fill('router::swap_exact_in'),
    'MergeCoins',
    'stake::instant_redeem',
    'SplitCoins', 'flash::flash_repay', // exact repayment, receipt consumed
    'SplitCoins', 'MergeCoins', 'coin::value', // on-chain profit floor
    'TransferObjects',
  ]);
  assert.equal(kind.commands[1].amounts.length, k - 1);
  const splitAmounts = kind.commands[1].amounts.map((a) => Buffer.from(kind.inputs[a.input].bytes, 'hex').readBigUInt64LE());
  assert.deepEqual(splitAmounts, hop0.allocations.slice(0, -1).map((a) => a.amountIn));
  const repay = kind.commands.at(-6);
  assert.equal(Buffer.from(kind.inputs[repay.amounts[0].input].bytes, 'hex').readBigUInt64LE(), best.repayment);
  const repayCall = kind.commands.at(-5);
  assert.deepEqual(repayCall.args[2], { result: 0, index: 1 }, 'repay consumes the borrow receipt');
  const transfer = kind.commands.at(-1);
  assert.equal(kind.inputs[transfer.address.input].bytes, TREASURY.slice(2), 'profit goes only to the cold treasury');
  assert.equal(verifySignablePtb(compiled.bytes, { treasury: TREASURY, allowedPackages: new Set(ALLOWED) }).ok, true);

  // Shared objects: lender + 3 DEX pools + redeem pool mutable, Clock read-only (deduplicated).
  const shared = new Map(compiled.sharedObjects.map(([id, , mutable]) => [id, mutable]));
  assert.equal(shared.get(normalizeSuiAddress('0x6')), false);
  for (const id of [oid('31'), oid('21'), oid('22'), oid('23'), oid('24')]) assert.equal(shared.get(id), true);

  // The mock chain executes it: treasury receives profit >= floor; lender repaid exactly; no dangling receipt.
  const out = createMockChain().run(kind);
  assert.equal(out.ok, true, out.code);
  const treasuryGain = BigInt(out.balanceChanges.find((c) => c.owner.AddressOwner === TREASURY).amount);
  assert.ok(treasuryGain >= 1_000_000n);
});

test('multi-lender borrow (DeepBook 0-bps + paid lender) merges principal and repays each receipt in order', () => {
  const opp = makeOpportunity({
    id: 'ml', lenderId: oid('32'), dexPools: [oid('41'), oid('42')], redeemId: oid('43'), edges: [104n, 103n], nowMs: INITIAL_MS,
  });
  const { legs } = decodedRoute(opp);
  const best = optimizeSuiFlashloan({
    lenders: [decodeFlashloanLenderSnapshot(opp.lenders[0].rawObject, { source: 'BUCKET' })],
    legs, gasCostMist: 250_000n,
  }).best;
  const deepbookPart = 5n * SUI_UNIT;
  const bucketPart = best.borrowAmount - deepbookPart;
  const bucketFee = (bucketPart * 500n + 999_999n) / 1_000_000n;
  const optimization = {
    borrowAmount: best.borrowAmount,
    loans: [
      { poolId: oid('35'), borrowAmount: deepbookPart, flashFee: 0n },
      { poolId: oid('32'), borrowAmount: bucketPart, flashFee: bucketFee, repayment: bucketPart + bucketFee },
    ],
    cycle: best.cycle,
  };
  const routeDescriptors = structuredClone(opp.routeDescriptors);
  routeDescriptors.lenders.unshift({
    object: { kind: 'shared', objectId: oid('35'), initialSharedVersion: '404', mutable: true },
    borrowTarget: `${DEEPBOOK_PKG}::pool::borrow_flashloan_base`,
    repayTarget: `${DEEPBOOK_PKG}::pool::return_flashloan_base`,
    typeArgs: [SUI, LST],
  });
  const compiled = buildOptimizedFlashloanPtb({ optimization, routeDescriptors, treasury: TREASURY,
    minProfitMist: 1n, allowedPackages: ALLOWED });
  const kind = decodeTransactionKind(Buffer.from(compiled.bytes, 'base64'));
  assert.equal(compiled.ptb.compiled.lenderCount, 2);
  assert.equal(kind.commands[0].target.endsWith('::pool::borrow_flashloan_base'), true);
  assert.equal(kind.commands[1].target.endsWith('::flash::flash_borrow'), true);
  assert.equal(kind.commands[2].kind, 'MergeCoins');
  const repays = kind.commands.map((c, i) => [c, i]).filter(([c]) => c.kind === 'MoveCall' &&
    /return_flashloan_base|flash_repay/.test(c.target));
  assert.deepEqual(repays.map(([c]) => c.args.at(-1)), [{ result: 0, index: 1 }, { result: 1, index: 1 }]);
  const out = createMockChain().run(kind);
  assert.equal(out.ok, true, out.code);
});

// =============================================================================
// 2. Adversarial fail-closed compiler proofs (all rejected before a byte is encoded)
// =============================================================================

test('compiler refuses unallowlisted packages, allocation drift, dangling receipts, tampered recipients and short floors', () => {
  const opp = makeOpportunity({
    id: 'adv', lenderId: oid('31'), dexPools: [oid('21'), oid('22')], redeemId: oid('24'), edges: [104n, 103n], nowMs: INITIAL_MS,
  });
  const { lenders, legs } = decodedRoute(opp);
  const best = optimizeSuiFlashloan({ lenders, legs, gasCostMist: 250_000n }).best;
  const base = { optimization: best, routeDescriptors: opp.routeDescriptors, treasury: TREASURY,
    minProfitMist: 1n, allowedPackages: ALLOWED, operator: OPERATOR };
  const rejects = (overrides, code) => assert.throws(() => buildOptimizedFlashloanPtb({ ...base, ...overrides }),
    (err) => err instanceof SuiPtbCompileError && err.code === code, code);

  const rogue = structuredClone(opp.routeDescriptors);
  rogue.pools[1].swapTarget = `${ROGUE_PKG}::router::swap_exact_in`;
  rejects({ routeDescriptors: rogue }, 'UNALLOWLISTED_PACKAGE');
  const rogueLender = structuredClone(opp.routeDescriptors);
  rogueLender.lenders[0].repayTarget = `${ROGUE_PKG}::flash::flash_repay`;
  rejects({ routeDescriptors: rogueLender }, 'UNALLOWLISTED_PACKAGE');
  rejects({ allowedPackages: [] }, 'PACKAGE_ALLOWLIST_REQUIRED');

  // Allocation sum != borrowAmount (one MIST of dust dropped or invented).
  const drift = structuredClone(best);
  drift.cycle.hopQuotes[0].allocations[0].amountIn -= 1n;
  rejects({ optimization: drift }, 'SPLIT_ALLOCATION_SUM_MISMATCH');
  const inflated = { ...best, borrowAmount: best.borrowAmount + 1n, repayment: undefined };
  rejects({ optimization: inflated }, 'SPLIT_ALLOCATION_SUM_MISMATCH');
  const floatAmount = structuredClone(best);
  floatAmount.cycle.hopQuotes[0].allocations[0].amountIn = 1.5;
  rejects({ optimization: floatAmount }, 'SPLIT_ALLOCATIONS_INVALID');

  // Missing repay descriptor -> the borrow receipt would dangle.
  const noRepay = structuredClone(opp.routeDescriptors);
  delete noRepay.lenders[0].repayTarget;
  rejects({ routeDescriptors: noRepay }, 'LENDER_REPAY_DESCRIPTOR_MISSING');
  const receiptDropped = structuredClone(opp.routeDescriptors);
  receiptDropped.lenders[0].repayArgs = ['$object', '$repayCoin'];
  rejects({ routeDescriptors: receiptDropped }, 'REPAY_ARGS_INVALID');
  const noLender = structuredClone(opp.routeDescriptors);
  noLender.lenders = [];
  rejects({ routeDescriptors: noLender }, 'LENDER_DESCRIPTOR_MISSING');

  // Profit recipient tampering: descriptor redirect, treasury == operator, unparseable treasury.
  rejects({ routeDescriptors: { ...opp.routeDescriptors, profitRecipient: OPERATOR } }, 'PROFIT_RECIPIENT_NOT_TREASURY');
  rejects({ treasury: OPERATOR }, 'PROFIT_RECIPIENT_NOT_TREASURY');
  rejects({ treasury: '0x0' }, 'TREASURY_INVALID');

  // Floors: zero floor, floor above the quoted edge, unknown pool, non-cyclic route, flash pool reused as swap pool.
  rejects({ minProfitMist: 0n }, 'MIN_PROFIT_REQUIRED');
  rejects({ minProfitMist: best.grossProfitUnits + 1n }, 'OPTIMIZATION_BELOW_PROFIT_FLOOR');
  const missingPool = structuredClone(opp.routeDescriptors);
  missingPool.pools.splice(1, 1);
  rejects({ routeDescriptors: missingPool }, 'POOL_DESCRIPTOR_MISSING');
  const nonCyclic = structuredClone(opp.routeDescriptors);
  nonCyclic.pools.at(-1).outCoinType = LST;
  rejects({ routeDescriptors: nonCyclic }, 'ROUTE_NOT_CYCLIC');
  const reused = structuredClone(opp.routeDescriptors);
  reused.lenders[0].object.objectId = oid('21');
  rejects({ routeDescriptors: reused, optimization: { ...best, poolId: oid('21') } }, 'FLASH_POOL_REUSED_IN_ROUTE');
});

// =============================================================================
// 3. Armed keeper end to end: auto-compile -> dry-run -> Ed25519 -> N=16 gas-coin execution
// =============================================================================

test('armed keeper auto-compiles optimizer routes, dry-runs treasury profit with 0 principal spent, signs and executes', async (t) => {
  const fx = makeArmedFixture(t, { prefix: 'w68-ptb-e2e-single-' });
  const opp = makeOpportunity({
    id: 'e2e_split3', lenderId: oid('31'), dexPools: [oid('21'), oid('22'), oid('23')], redeemId: oid('24'),
    edges: [104n, 103n, 102n], nowMs: fx.now(),
  });
  assert.equal(opp.buildPtb, undefined);
  assert.equal(opp.bytes, undefined);

  const report = await fx.tick([opp]);
  assert.equal(report.reason, 'SUBMISSION_CONFIRMED', JSON.stringify(report.optimizerSummary?.rejections ?? report));
  assert.equal(report.compiledFromOptimizerCount, 1);
  assert.equal(report.optimizerSummary.compiledFromOptimizerCount, 1);
  assert.equal(report.optimizerSummary.ptbBytesRejectedCount, 0);
  assert.equal(report.submitted, 1);

  // Wave-2 dev-inspect ran the compiled bytes (split route, receipt consumed).
  assert.equal(fx.log.kindSims.length, 1);
  assert.equal(fx.log.kindSims[0].out.ok, true);

  // Live dry-run: treasury balance change >= floor; operator only pays gas (0 principal spent).
  assert.equal(fx.log.dryRuns.length, 1);
  const dry = fx.log.dryRuns[0];
  assert.equal(dry.out.ok, true);
  const change = (owner) => BigInt(dry.out.balanceChanges.find((c) => c.owner.AddressOwner === normalizeSuiAddress(owner))?.amount ?? 0n);
  assert.ok(change(TREASURY) >= fx.config.minNetProfitMist, 'treasury receives >= minProfit');
  const gas = dry.tx.gasData;
  const gasNet = BigInt(gas.price) * 1_000n + 20_000n - 10_000n;
  assert.equal(change(OPERATOR), -gasNet, 'operator spends only gas, never principal');

  // Real Ed25519 signature over the exact dry-run bytes, paid by one owned gas coin.
  assert.equal(fx.log.executed.length, 1);
  const exec = fx.log.executed[0];
  assert.equal(exec.sigOk, true);
  assert.equal(exec.tx.sender, normalizeSuiAddress(OPERATOR));
  assert.equal(exec.tx.gasData.payment.length, 1);
  assert.equal(exec.tx.kindBytesBase64, dry.tx.kindBytesBase64);
  const usedCoin = fx.coins.find((c) => c.coinObjectId === exec.tx.gasData.payment[0].objectId);
  assert.equal(usedCoin.version, '701', 'gas coin version advanced by the confirmed execution');
  assert.equal(report.waveDispatches[0].gasCoinId, usedCoin.coinObjectId);
});

test('N=16 pool: 3 disjoint compiled routes execute in parallel Wave 0; a Cetus-pool collision serializes to Wave 1', async (t) => {
  const fx = makeArmedFixture(t, { coinCount: 8, prefix: 'w68-ptb-e2e-waves-' });
  const A = makeOpportunity({ id: 'opp_a', lenderId: oid('31'), dexPools: [oid('21'), oid('22'), oid('23')],
    redeemId: oid('24'), edges: [105n, 104n, 103n], nowMs: fx.now() });
  const B = makeOpportunity({ id: 'opp_b', lenderId: oid('41'), dexPools: [oid('42'), oid('43')],
    redeemId: oid('44'), edges: [104n, 103n], nowMs: fx.now() });
  const C = makeOpportunity({ id: 'opp_c', lenderId: oid('51'), dexPools: [oid('52')],
    redeemId: oid('53'), edges: [104n], nowMs: fx.now() });
  const D = makeOpportunity({ id: 'opp_d_collides_a', lenderId: oid('61'), dexPools: [oid('21')],
    redeemId: oid('63'), edges: [104n], liquiditySui: [500n], nowMs: fx.now() });

  const first = await fx.tick([A, B, C, D]);
  assert.equal(first.reason, 'SUBMISSION_CONFIRMED', JSON.stringify(first.optimizerSummary?.rejections ?? first));
  assert.equal(first.compiledFromOptimizerCount, 4, JSON.stringify(first.optimizerSummary.rejections));
  assert.equal(first.submitted, 3);
  assert.equal(first.optimizerSummary.disjointMutableSharedVerified, true);
  const wave0Ids = first.waveDispatches.map((d) => d.id).sort();
  assert.deepEqual(wave0Ids, ['opp_a', 'opp_b', 'opp_c']);
  assert.equal(new Set(first.waveDispatches.map((d) => d.gasCoinId)).size, 3, '3 distinct owned gas coins');
  assert.equal(fx.log.maxInFlight, 3, 'the 3 disjoint lanes executed concurrently');
  const wave1 = first.optimizerWaves.find((w) => w.waveIndex === 1);
  assert.ok(wave1 && wave1.lanes.some((l) => l.id === 'opp_d_collides_a'), 'colliding route deferred to Wave 1');
  assert.ok(wave1.lanes.find((l) => l.id === 'opp_d_collides_a').mutableSharedObjectIds.includes(oid('21')));
  for (const e of fx.log.executed) assert.equal(e.sigOk, true);

  // Next cycle: the deferred colliding route now runs alone in Wave 0.
  const second = await fx.tick([D]);
  assert.equal(second.reason, 'SUBMISSION_CONFIRMED');
  assert.equal(second.submitted, 1);
  assert.equal(second.waveDispatches[0].id, 'opp_d_collides_a');
  assert.equal(fx.log.executed.length, 4);
});

test('armed keeper refuses adversarial optimizer routes before signing: 0 execute calls, 0 gas spent', async (t) => {
  const fx = makeArmedFixture(t, { prefix: 'w68-ptb-e2e-adv-' });
  const mk = (id, tag) => makeOpportunity({ id, lenderId: oid(tag + '1'), dexPools: [oid(tag + '2'), oid(tag + '3')],
    redeemId: oid(tag + '4'), edges: [104n, 103n], nowMs: fx.now() });

  const rogue = mk('rogue_pkg', '7');
  rogue.routeDescriptors.pools[0].swapTarget = `${ROGUE_PKG}::router::swap_exact_in`;
  const dangling = mk('dangling_receipt', '8');
  delete dangling.routeDescriptors.lenders[0].repayTarget;
  const redirected = mk('profit_to_operator', '9');
  redirected.routeDescriptors.profitRecipient = OPERATOR;
  const report = await fx.tick([rogue, dangling, redirected]);
  const reasons = Object.fromEntries(report.optimizerSummary.rejections.map((r) => [r.id, r.reason]));
  assert.equal(reasons.rogue_pkg, 'PTB_COMPILE_REJECTED:UNALLOWLISTED_PACKAGE');
  assert.equal(reasons.dangling_receipt, 'PTB_COMPILE_REJECTED:LENDER_REPAY_DESCRIPTOR_MISSING');
  assert.equal(reasons.profit_to_operator, 'PTB_COMPILE_REJECTED:PROFIT_RECIPIENT_NOT_TREASURY');
  assert.equal(report.compiledFromOptimizerCount, 0);
  assert.equal(report.submitted, 0);
  assert.equal(fx.log.kindSims.length + fx.log.dryRuns.length + fx.log.executed.length, 0, 'nothing simulated or sent');

  // Missing descriptors entirely keeps the pre-existing PTB_BYTES_REQUIRED fail-closed path.
  const bare = mk('no_descriptors', 'a');
  delete bare.routeDescriptors;
  const bareReport = await fx.tick([bare]);
  assert.equal(bareReport.reason, 'PTB_BYTES_REQUIRED');
  assert.equal(fx.log.executed.length, 0);

  // Chain moves against us: the dry-run reverts (repay split underflows) -> refused before signing.
  fx.chain.state.swapRateBps = 9_900n;
  const reverting = await fx.tick([mk('chain_revert', 'b')]);
  assert.equal(reverting.submitted, 0);
  assert.notEqual(reverting.reason, 'SUBMISSION_CONFIRMED');
  assert.equal(fx.log.executed.length, 0);

  // Thin edge: repay succeeds on chain but the coin left is below the on-chain floor -> floor split aborts.
  fx.chain.state.swapRateBps = 10_005n;
  const thin = await fx.tick([mk('thin_profit', 'c')]);
  assert.equal(thin.submitted, 0);
  assert.equal(fx.log.executed.length, 0, '0 execute calls, 0 gas spent');
  const last = fx.log.kindSims.at(-1);
  assert.equal(last.out.ok, false);
  assert.equal(last.out.code, 'INSUFFICIENT_COIN_BALANCE');
});

test('defaults stay disarmed with the optimizer off (SUI_MEV_LIVE_ARMED=0, SUI_MEV_OPTIMIZER_ENABLED=0)', async (t) => {
  const stateDir = makeTempDir(t, 'w68-ptb-e2e-disarmed-');
  const config = loadSuiConfig({ SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY, SUI_MEV_STATE_DIR: stateDir });
  assert.equal(config.liveArmed, false);
  assert.equal(config.optimizerEnabled, false);
});

// =============================================================================
// 4. Latency: snapshot decode -> BCS compile -> Ed25519 sign (< 50 ms; optimizer search timed separately)
// =============================================================================

test('snapshot decode + BCS PTB compile + Ed25519 sign of an optimized 3-DEX split route completes in < 50 ms', (t) => {
  const opp = makeOpportunity({
    id: 'lat', lenderId: oid('31'), dexPools: [oid('21'), oid('22'), oid('23')], redeemId: oid('24'),
    edges: [104n, 103n, 102n], nowMs: INITIAL_MS,
  });
  const optStart = performance.now();
  const best = optimizeSuiFlashloan({ ...decodedRoute(opp), gasCostMist: 250_000n }).best;
  const optimizerMs = performance.now() - optStart;
  assert.ok(best.cycle.hopQuotes[0].allocations.length >= 2);
  const hotPath = () => {
    decodedRoute(opp); // fresh snapshot decode every cycle
    const compiled = buildOptimizedFlashloanPtb({ optimization: best, routeDescriptors: opp.routeDescriptors,
      treasury: TREASURY, minProfitMist: 1n, allowedPackages: ALLOWED, operator: OPERATOR });
    const txBytes = encodeTransactionData({
      kindBytes: compiled.bytes,
      sender: OPERATOR,
      gasData: { payment: [{ objectId: oid('e0'), version: '700', digest: toBase58(Buffer.alloc(32, 1)) }],
        owner: OPERATOR, price: '100', budget: BUDGET.toString() },
      expiration: { epoch: '9' },
    });
    const signed = KEY.signTransactionData(txBytes);
    assert.equal(verifySuiTransactionSignature(txBytes, signed.signature, { expectedAddress: OPERATOR }), true);
  };
  hotPath(); // warm the JIT once
  let fastest = Infinity;
  for (let i = 0; i < 5; i += 1) {
    const start = performance.now();
    hotPath();
    fastest = Math.min(fastest, performance.now() - start);
  }
  t.diagnostic(`decode+compile+sign ${fastest.toFixed(2)} ms; optimizer search (pre-existing, not gated) ${optimizerMs.toFixed(2)} ms`);
  assert.ok(fastest < 50, `decode+compile+sign took ${fastest.toFixed(2)} ms`);
});

// =============================================================================
// 5. Review fixes (PR #727): floor clamp, canonical coin types, non-SUI valuation,
//    balance-change cross-check, multi-return linearity, descriptor hardening
// =============================================================================

const SUI_CANONICAL = normalizeSuiAddress('0x2') + '::sui::SUI';
const USDC = '0x124::usdc::USDC';
const USDC_CANONICAL = normalizeSuiAddress('0x124') + '::usdc::USDC';
const DEEP = '0x' + 'de'.repeat(32) + '::deep::DEEP';
const u64At = (kind, arg) => Buffer.from(kind.inputs[arg.input].bytes, 'hex').readBigUInt64LE();
const floorOf = (kind) => u64At(kind, kind.commands.at(-4).amounts[0]);

test('P0 whitespace SUI alias + minProfitUnits "1" + spoofed valuation: floor clamped to minNet + budget, net-losing tx refused', async (t) => {
  const fx = makeArmedFixture(t, { prefix: 'w68-ptb-p0-' });
  const opp = makeOpportunity({ id: 'spoof', lenderId: oid('31'), dexPools: [oid('21'), oid('22')], redeemId: oid('24'),
    edges: [104n, 103n], nowMs: fx.now(), valuation: { numerator: '1000', denominator: '1' } });
  opp.routeDescriptors.coinType = '0x2 :: sui :: SUI';
  opp.routeDescriptors.minProfitUnits = '1';
  fx.chain.state.redeemProfit.set(oid('24'), 5_000_000n); // real profit 0.005 SUI: below 0.051 SUI floor

  const report = await fx.tick([opp]);
  assert.equal(report.compiledFromOptimizerCount, 1);
  const { kind, out } = fx.log.kindSims[0];
  assert.equal(floorOf(kind), fx.config.minNetProfitMist + fx.config.maxGasBudgetMist, 'descriptor floor clamped up');
  assert.equal(kind.commands.at(-2).typeArgs[0], SUI_CANONICAL, 'coin::value reads the canonical SUI type');
  assert.equal(out.ok, false);
  assert.equal(out.code, 'INSUFFICIENT_COIN_BALANCE', 'on-chain floor split aborts');
  assert.equal(report.submitted, 0);
  assert.equal(fx.log.dryRuns.length + fx.log.executed.length, 0, '0 signed, 0 submitted');

  const compiled = buildOptimizedFlashloanPtb({
    optimization: optimizeSuiFlashloan({ ...decodedRoute(opp), gasCostMist: 250_000n }).best,
    routeDescriptors: opp.routeDescriptors, treasury: TREASURY, minProfitMist: 1n, allowedPackages: ALLOWED,
  });
  assert.equal(compiled.ptb.assetType, SUI_CANONICAL);
});

test('P0 signer cross-checks dry-run balance changes: treasury delta below floor or operator principal loss is refused', async (t) => {
  const fx = makeArmedFixture(t, { prefix: 'w68-ptb-p0-bal-' });
  const mk = (id, tag) => makeOpportunity({ id, lenderId: oid(tag + '1'), dexPools: [oid(tag + '2'), oid(tag + '3')],
    redeemId: oid(tag + '4'), edges: [104n, 103n], nowMs: fx.now() });
  fx.chain.state.tamper = (changes) => changes.map((c) => (c.owner.AddressOwner === TREASURY ? { ...c, amount: '1' } : c));
  const low = await fx.tick([mk('treasury_delta_low', '7')]);
  assert.equal(low.submitted, 0);
  assert.equal(fx.log.dryRuns.length, 1);
  assert.equal(fx.log.executed.length, 0);

  fx.chain.state.tamper = (changes) => changes.map((c) => (c.owner.AddressOwner === normalizeSuiAddress(OPERATOR)
    ? { ...c, amount: (-(BUDGET + 1n)).toString() } : c));
  const loss = await fx.tick([mk('operator_principal_loss', '8')]);
  assert.equal(loss.submitted, 0);
  assert.equal(fx.log.dryRuns.length, 2);
  assert.equal(fx.log.executed.length, 0, '0 execute calls');

  fx.chain.state.tamper = null;
  const clean = await fx.tick([mk('clean', '9')]);
  assert.equal(clean.reason, 'SUBMISSION_CONFIRMED');
  assert.equal(fx.log.executed.length, 1);
});

test('P1 non-SUI (USDC) route needs a valuation, gets an exact ceilDiv floor at compile time, and executes', async (t) => {
  const fx = makeArmedFixture(t, { prefix: 'w68-ptb-usdc-' });
  const valuation = { numerator: '3', denominator: '2' }; // 1 USDC base unit = 1.5 MIST
  const noValuation = makeOpportunity({ id: 'usdc_no_valuation', lenderId: oid('31'), dexPools: [oid('21'), oid('22')],
    redeemId: oid('24'), edges: [104n, 103n], nowMs: fx.now(), coinType: USDC });
  const rejected = await fx.tick([noValuation]);
  assert.equal(rejected.optimizerSummary.rejections[0].reason, 'VALUATION_REQUIRED');
  assert.equal(fx.log.kindSims.length, 0, 'refused before optimizing or simulating');

  const usdc = makeOpportunity({ id: 'usdc', lenderId: oid('41'), dexPools: [oid('42'), oid('43')], redeemId: oid('44'),
    edges: [104n, 103n], nowMs: fx.now(), coinType: USDC, valuation });
  const report = await fx.tick([usdc]);
  assert.equal(report.reason, 'SUBMISSION_CONFIRMED', JSON.stringify(report.optimizerSummary?.rejections ?? report));
  const { kind } = fx.log.kindSims.at(-1);
  const required = fx.config.minNetProfitMist + fx.config.maxGasBudgetMist;
  assert.equal(floorOf(kind), (required * 2n + 2n) / 3n, 'ceilDiv((minNet + budget) * den, num)');
  assert.equal(kind.commands.at(-2).typeArgs[0], USDC_CANONICAL);
  const dry = fx.log.dryRuns.at(-1);
  const gain = dry.out.balanceChanges.find((c) => c.owner.AddressOwner === TREASURY && c.coinType === USDC_CANONICAL);
  assert.ok(BigInt(gain.amount) >= floorOf(kind));
  assert.equal(fx.log.executed.length, 1);
});

test('P1 sub-floor candidate cannot poison Wave 0 or displace a profitable route on the same Cetus pool', async (t) => {
  const fx = makeArmedFixture(t, { prefix: 'w68-ptb-poison-' });
  const legit = makeOpportunity({ id: 'legit', lenderId: oid('31'), dexPools: [oid('21')], redeemId: oid('24'),
    edges: [104n], nowMs: fx.now() });
  const poison = makeOpportunity({ id: 'poison', lenderId: oid('41'), dexPools: [oid('21')], redeemId: oid('44'),
    edges: [106n], nowMs: fx.now() });
  poison.routeDescriptors.minProfitUnits = '1';
  fx.chain.state.redeemProfit.set(oid('44'), 10_000_000n); // real edge below the clamped floor
  const report = await fx.tick([poison, legit]);
  assert.equal(report.reason, 'SUBMISSION_CONFIRMED', JSON.stringify(report.optimizerSummary?.rejections ?? report));
  assert.equal(report.submitted, 1);
  assert.deepEqual(report.waveDispatches.map((d) => d.id), ['legit']);
  assert.ok(!report.optimizerWaves.some((w) => w.lanes.some((l) => l.id === 'poison')), 'poison never scheduled');

  // A genuinely better route with a weak declared floor is clamped and executes; no wasted Wave-0 slot.
  fx.chain.state.redeemProfit.set(oid('54'), 2n * SUI_UNIT);
  fx.chain.state.redeemProfit.set(oid('64'), SUI_UNIT / 2n);
  const strong = makeOpportunity({ id: 'strong_weak_floor', lenderId: oid('51'), dexPools: [oid('52')], redeemId: oid('54'),
    edges: [106n], nowMs: fx.now() });
  strong.routeDescriptors.minProfitUnits = '1';
  const other = makeOpportunity({ id: 'other', lenderId: oid('61'), dexPools: [oid('52')], redeemId: oid('64'),
    edges: [104n], nowMs: fx.now() });
  const second = await fx.tick([strong, other]);
  assert.equal(second.reason, 'SUBMISSION_CONFIRMED');
  assert.deepEqual(second.waveDispatches.map((d) => [d.id, d.reason]), [['strong_weak_floor', 'SUBMISSION_CONFIRMED']]);
});

function deepbookRoute({ extraOutputs, returnCount = 3, outputIndex = 1 } = {}) {
  const borrow = 100n * SUI_UNIT;
  const fee = (borrow * 500n + 999_999n) / 1_000_000n;
  const lstOut = borrow * 10_250n / 10_000n;
  const optimization = {
    poolId: oid('31'), borrowAmount: borrow, flashFee: fee,
    cycle: { hopQuotes: [
      { amountIn: borrow, allocations: [{ poolId: oid('91'), amountIn: borrow, amountOut: lstOut }] },
      { amountIn: lstOut, allocations: [{ poolId: oid('24'), amountIn: lstOut, amountOut: lstOut }] },
    ] },
  };
  const routeDescriptors = routeDescriptorsFor({ lenderId: oid('31'), dexPools: [], redeemId: oid('24') });
  routeDescriptors.pools.unshift({
    poolId: oid('91'),
    initialSharedVersion: '404',
    swapTarget: `${DEEPBOOK_PKG}::pool::swap_exact_base_for_quote`,
    typeArgs: [SUI, LST],
    inCoinType: SUI,
    outCoinType: LST,
    args: ['$object', '$coin', '$zeroCoin', '$minOut', CLOCK],
    zeroCoinType: DEEP,
    returnCount,
    outputIndex,
    extraOutputs: extraOutputs ?? [
      { index: 0, action: 'sweep_treasury', coinType: SUI },
      { index: 2, action: 'destroy_zero', coinType: DEEP },
    ],
  });
  return { optimization, routeDescriptors, treasury: TREASURY, minProfitMist: 1n, allowedPackages: ALLOWED };
}

test('P1 DeepBook V3 3-return swap tuple disposes every sibling output; undisposed siblings are refused at compile time', () => {
  const compiled = buildOptimizedFlashloanPtb(deepbookRoute());
  const kind = decodeTransactionKind(Buffer.from(compiled.bytes, 'base64'));
  const targets = kind.commands.map((c) => c.kind === 'MoveCall' ? c.target.split('::').slice(1).join('::') : c.kind);
  assert.deepEqual(targets.slice(0, 5), ['flash::flash_borrow', 'coin::zero', 'pool::swap_exact_base_for_quote',
    'TransferObjects', 'coin::destroy_zero']);
  assert.deepEqual(kind.commands[3].objects, [{ result: 2, index: 0 }]);
  assert.deepEqual(kind.commands[4].args, [{ result: 2, index: 2 }]);
  assert.deepEqual(kind.commands[5].args[1], { result: 2, index: 1 }, 'quote output feeds the next hop');
  assert.equal(verifySignablePtb(compiled.bytes, { treasury: TREASURY, allowedPackages: new Set(ALLOWED) }).ok, true);
  const out = createMockChain().run(kind);
  assert.equal(out.ok, true, out.code);

  // The mock VM enforces linearity: dropping the destroy_zero leaves Coin<DEEP> unconsumed and aborts.
  const tampered = structuredClone(compiled.ptb);
  tampered.commands[4] = { kind: 'MoveCall', target: '0x2::coin::value', typeArgs: [DEEP], args: [{ result: 2, index: 2 }] };
  const leaked = createMockChain().run(decodeTransactionKind(Buffer.from(encodePtb(tampered), 'base64')));
  assert.equal(leaked.code, 'UnusedValueWithoutDrop');

  const rejects = (route, code) => assert.throws(() => buildOptimizedFlashloanPtb(route),
    (err) => err instanceof SuiPtbCompileError && err.code === code, code);
  rejects(deepbookRoute({ extraOutputs: [{ index: 0, action: 'sweep_treasury', coinType: SUI }] }), 'SWAP_OUTPUT_UNDISPOSED');
  rejects(deepbookRoute({ extraOutputs: [{ index: 0, action: 'sweep_treasury', coinType: SUI },
    { index: 1, action: 'destroy_zero', coinType: LST }] }), 'SWAP_OUTPUT_UNDISPOSED');
  rejects(deepbookRoute({ extraOutputs: [{ index: 0, action: 'burn', coinType: SUI },
    { index: 2, action: 'destroy_zero', coinType: DEEP }] }), 'SWAP_OUTPUT_DISPOSAL_INVALID');
  rejects(deepbookRoute({ returnCount: 1, extraOutputs: [] }), 'SWAP_OUTPUT_INVALID');
});

test('P2 descriptors must pass $object, swap pools must be mutable, mixed mutability merges, inter-hop sums are exact', () => {
  const opp = makeOpportunity({ id: 'p2', lenderId: oid('31'), dexPools: [oid('21'), oid('22')], redeemId: oid('24'),
    edges: [104n, 103n], nowMs: INITIAL_MS });
  const best = optimizeSuiFlashloan({ ...decodedRoute(opp), gasCostMist: 250_000n }).best;
  const base = { optimization: best, routeDescriptors: opp.routeDescriptors, treasury: TREASURY, minProfitMist: 1n,
    allowedPackages: ALLOWED };
  const withDescriptors = (edit) => {
    const routeDescriptors = structuredClone(opp.routeDescriptors);
    edit(routeDescriptors);
    return { ...base, routeDescriptors };
  };
  const rejects = (route, code) => assert.throws(() => buildOptimizedFlashloanPtb(route),
    (err) => err instanceof SuiPtbCompileError && err.code === code, code);

  rejects(withDescriptors((d) => { d.pools[0].args = ['$coin', '$minOut']; }), 'SWAP_ARGS_INVALID');
  rejects(withDescriptors((d) => { d.lenders[0].borrowArgs = ['$amount']; }), 'BORROW_ARGS_INVALID');
  rejects(withDescriptors((d) => { d.lenders[0].repayArgs = ['$repayCoin', '$receipt']; }), 'REPAY_ARGS_INVALID');
  rejects(withDescriptors((d) => {
    d.pools[0].args = ['$object', '$coin', '$minOut', { kind: 'shared', objectId: oid('31'), initialSharedVersion: '505', mutable: true }];
  }), 'FLASH_POOL_REUSED_IN_ROUTE');
  rejects(withDescriptors((d) => {
    d.pools[0].object = { kind: 'shared', objectId: oid('21'), initialSharedVersion: '101', mutable: false };
  }), 'POOL_OBJECT_NOT_MUTABLE');

  // Same shared config object read-only in one call and mutable in another: one mutable CallArg.
  const config = oid('77');
  const mixed = buildOptimizedFlashloanPtb(withDescriptors((d) => {
    d.pools[0].args = ['$object', '$coin', '$minOut', { kind: 'shared', objectId: config, initialSharedVersion: '9', mutable: false }];
    d.pools.at(-1).args = ['$object', '$coin', { kind: 'shared', objectId: config, initialSharedVersion: '9', mutable: true }];
  }));
  const configInputs = mixed.ptb.inputs.filter((i) => i.kind === 'shared' && i.objectId === config);
  assert.equal(configInputs.length, 1);
  assert.equal(configInputs[0].mutable, true);
  assert.equal(mixed.bytes, encodePtb(mixed.ptb));
  assert.equal(createMockChain().run(decodeTransactionKind(Buffer.from(mixed.bytes, 'base64'))).ok, true);
  rejects(withDescriptors((d) => {
    d.pools[0].args = ['$object', '$coin', '$minOut', { kind: 'shared', objectId: config, initialSharedVersion: '9', mutable: false }];
    d.pools.at(-1).args = ['$object', '$coin', { kind: 'shared', objectId: config, initialSharedVersion: '10', mutable: true }];
  }), 'CONFLICTING_OBJECT_INPUTS');

  // Hop >= 1 must route exactly what hop 0 quoted out (no remainder drift).
  const drift = structuredClone(best);
  drift.cycle.hopQuotes[1].amountIn -= 1n;
  drift.cycle.hopQuotes[1].allocations[0].amountIn -= 1n;
  rejects({ ...base, optimization: drift }, 'SPLIT_ALLOCATION_SUM_MISMATCH');
});
