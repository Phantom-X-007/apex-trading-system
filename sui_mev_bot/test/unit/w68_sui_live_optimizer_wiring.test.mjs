// Wave 68 Track 2 (Pure Lane B) — Sui live pool snapshot decoder + flashloan optimizer
// wiring + N=16 parallel multi-wave dispatch in `sui_keeper.mjs`.
// 100% offline, disarmed by default (`SUI_MEV_LIVE_ARMED=0`), zero network calls, zero key reads,
// exact BigInt throughout (zero Number precision loss above 2^53).

import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import {
  DEEPBOOK_FLOAT_SCALING,
  LIVE_BROADCAST_CAPABLE as DECODER_LIVE_BROADCAST_CAPABLE,
  READ_ONLY_RPC_METHODS,
  SCHEMA as DECODER_SCHEMA,
  SuiPoolSnapshotDecoderError,
  assertReadOnlyGraphqlQuery,
  assertReadOnlyRpcMethod,
  assertReadOnlyRpcRequest,
  decodeClmmPoolSnapshot,
  decodeDeepBookV3PoolSnapshot,
  decodeFlashloanLenderSnapshot,
  decodeSuiI128,
  decodeSuiI32,
  decodeSuiPoolSnapshot,
  fetchReadOnlySuiObjects,
  normalizeCanonicalSuiObjectId,
  orientClmmPoolSnapshot,
} from '../../sui_pool_snapshot_decoder.mjs';
import {
  Q64_ONE,
  Q96_ONE,
  optimizeSplitExecution,
  optimizeSuiFlashloan,
  quoteSuiClmmSwap,
} from '../../sui_flashloan_optimizer.mjs';
import { quoteDeepBookV3Clob } from '../../deepbook_v3_prescreen.mjs';
import { SUI_MIN_POOL_GAS_RESERVE_MIST, SuiGasCoinPoolN16 } from '../../gas_coin_pool_n16.mjs';
import { toBase58 } from '../../sui_bcs_ptb.mjs';
import { buildDeepBookLstArbPtb, encodePtb } from '../../ptb_builder.mjs';
import {
  BREAKER_STATE_FILE,
  COIN_QUARANTINES_FILE,
  LIVE_BROADCAST_CAPABLE,
  MAX_CONSECUTIVE_UNRESOLVED,
  createSuiBreaker,
  createSuiKeeper,
  loadSuiConfig,
  resetBreakerTripState,
} from '../../sui_keeper.mjs';

const INITIAL_MS = 1_800_000_000_000;
const SUI = '0x2::sui::SUI';
const USDC = '0x124::usdc::USDC';
const LST = '0x123::lst::LST';
const OPERATOR = '0x' + '1a'.repeat(32);
const TREASURY = '0x' + '2b'.repeat(32);
const SUI_UNIT = 1_000_000_000n;

function makeTempDir(t, prefix = 'w68-sui-opt-') {
  const dir = mkdtempSync(join(tmpdir(), prefix));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function oid(hexByte) {
  return '0x' + hexByte.repeat(32);
}

/** Exact BigInt Q64.64 sqrt(num / den) * 2^64. */
function scaledSqrtX64(num, den) {
  const target = (BigInt(num) << 128n) / BigInt(den);
  let x = 1n << (BigInt(target.toString(2).length + 1) >> 1n);
  while (true) {
    const y = (x + target / x) >> 1n;
    if (y >= x) return x;
    x = y;
  }
}

/** Two's-complement u32 encoding matching Sui `integer_mate::i32::I32 { bits }`. */
function encodeI32Bits(signedVal) {
  const v = BigInt(signedVal);
  return v < 0n ? (v + (1n << 32n)).toString() : v.toString();
}

/** Two's-complement u128 encoding matching Sui `integer_mate::i128::I128 { bits }`. */
function encodeI128Bits(signedVal) {
  const v = BigInt(signedVal);
  return v < 0n ? (v + (1n << 128n)).toString() : v.toString();
}

function makeGasCoins(count, balanceEachMist = 2_000_000_000n, startTag = 0xc0) {
  return Array.from({ length: count }, (_, i) => ({
    coinId: '0x' + (startTag + i).toString(16).padStart(2, '0').repeat(32),
    version: 700n + BigInt(i),
    digest: toBase58(Buffer.alloc(32, i + 1)),
    balanceMist: balanceEachMist,
  }));
}

function makeMockRpc({
  now,
  balanceMist = 32_000_000_000n,
  referenceGasPrice = '100',
  checkpointSeq = '42',
  epoch = '9',
  simProfit = 2_000_000n,
  gasUsed = { computationCost: '100000', storageCost: '20000', storageRebate: '10000' },
} = {}) {
  const profitBuf = Buffer.alloc(8);
  profitBuf.writeBigUInt64LE(simProfit);
  const profitBytes = Array.from(profitBuf);
  return {
    transportKind: 'graphql',
    sui_getChainIdentifier: async () => '35834a8a',
    fetchTickSnapshot: async ({ owner }) => ({
      checkpoint: {
        sequenceNumber: checkpointSeq,
        timestampMs: String(now()),
        epoch,
        referenceGasPrice,
      },
      balance: owner ? { totalBalance: balanceMist.toString(), coinType: SUI } : null,
      checkpointRtts: 1,
      balanceRtts: 0,
      bundledRtts: 1,
      source: 'graphql_poll',
    }),
    sui_getReferenceGasPrice: async () => referenceGasPrice,
    suix_getBalance: async () => ({ totalBalance: balanceMist.toString(), coinType: SUI }),
    simulateTransaction: async () => ({
      effects: { status: { status: 'success' }, gasUsed },
      results: Array.from({ length: 12 }, () => ({ returnValues: [[profitBytes, 'u64']] })),
    }),
  };
}

/** Build a mainnet-layout JSON-RPC Cetus CLMM object. */
function makeCetusPoolJsonRpc({
  poolId,
  sqrtPrice,
  tickIndex = -120,
  liquidity = 600_000_000_000n,
  feeRate = 500n,
  tickSpacing = 10,
  isPause = false,
  coinA = 250n * SUI_UNIT,
  coinB = 250n * SUI_UNIT,
  initialSharedVersion = '101',
} = {}) {
  return {
    data: {
      objectId: poolId,
      version: '88001',
      digest: toBase58(Buffer.alloc(32, 0x11)),
      type: `0x1eabed72c53feb3805120a081dc15963c204dc8d091542592abaf7a35689b2fb::pool::Pool<${SUI}, ${LST}>`,
      owner: { Shared: { initial_shared_version: initialSharedVersion } },
      content: {
        dataType: 'moveObject',
        type: `0x1eabed72c53feb3805120a081dc15963c204dc8d091542592abaf7a35689b2fb::pool::Pool<${SUI}, ${LST}>`,
        fields: {
          current_sqrt_price: sqrtPrice.toString(),
          current_tick_index: { type: '0x714a63a0dba6da4f017b42d5d0fb78867f18bcde904868e51d951a5a6f5b7f57::i32::I32', fields: { bits: encodeI32Bits(tickIndex) } },
          liquidity: liquidity.toString(),
          fee_rate: feeRate.toString(),
          tick_spacing: tickSpacing,
          is_pause: isPause,
          coin_a: { fields: { value: coinA.toString() } },
          coin_b: { fields: { value: coinB.toString() } },
        },
      },
    },
  };
}

/** Build a mainnet-layout GraphQL Turbos CLMM object. */
function makeTurbosPoolGraphql({
  poolId,
  sqrtPrice,
  tickIndex = -60,
  liquidity = 550_000_000_000n,
  fee = 500n,
  tickSpacing = 10,
  unlocked = true,
  initialSharedVersion = '202',
} = {}) {
  return {
    address: poolId,
    version: '88002',
    digest: toBase58(Buffer.alloc(32, 0x22)),
    owner: { __typename: 'Shared', initialSharedVersion },
    asMoveObject: {
      contents: {
        type: { repr: `0x91bfbc386a41afcfd9b2533058d7e915a1d3829089cc268ff4333d54d6339ca1::pool::Pool<${SUI}, ${LST}, 0x2::sui::SUI>` },
        json: {
          sqrt_price: sqrtPrice.toString(),
          tick_current_index: { bits: encodeI32Bits(tickIndex) },
          liquidity: liquidity.toString(),
          fee: fee.toString(),
          tick_spacing: tickSpacing,
          unlocked,
        },
      },
    },
  };
}

/** Build a mainnet-layout GraphQL Bluefin CLMM object. */
function makeBluefinPoolGraphql({
  poolId,
  sqrtPrice,
  tickIndex = 40,
  liquidity = 700_000_000_000n,
  feeRate = 300n,
  tickSpacing = 20,
  isPaused = false,
  initialSharedVersion = '303',
} = {}) {
  return {
    address: poolId,
    version: '88003',
    digest: toBase58(Buffer.alloc(32, 0x33)),
    owner: { __typename: 'Shared', initialSharedVersion },
    asMoveObject: {
      contents: {
        type: { repr: `0x3492c874c1e3b3e2984e8c41b589e642d4d0a5d6459e5a9cfc2d52fd7c89c267::pool::Pool<${SUI}, ${LST}>` },
        json: {
          current_sqrt_price: sqrtPrice.toString(),
          current_tick_index: { bits: encodeI32Bits(tickIndex) },
          liquidity: liquidity.toString(),
          fee_rate: feeRate.toString(),
          ticks_manager: { tick_spacing: tickSpacing },
          is_paused: isPaused,
        },
      },
    },
  };
}

/** Build a mainnet-layout JSON-RPC DeepBook V3 CLOB + 0-bps flashloan vault object. */
function makeDeepBookV3JsonRpc({
  poolId,
  lotSize = 1_000_000_000n,
  minSize = 1_000_000_000n,
  tickSize = 1_000n,
  takerFee1e9 = 500_000n, // 500 ppm = 5 bps
  bids = [],
  asks = [],
  baseVaultMist = 5n * SUI_UNIT,
  quoteVaultMist = 50n * SUI_UNIT,
  isPause = false,
  flashLoanEnabled = true,
  initialSharedVersion = '404',
} = {}) {
  return {
    data: {
      objectId: poolId,
      version: '88004',
      digest: toBase58(Buffer.alloc(32, 0x44)),
      type: `0x2c8d603bc51326b8c13cef9dd07031a408a48dddb541963357661df5d3204809::pool::Pool<${SUI}, ${LST}>`,
      owner: { Shared: { initial_shared_version: initialSharedVersion } },
      content: {
        dataType: 'moveObject',
        type: `0x2c8d603bc51326b8c13cef9dd07031a408a48dddb541963357661df5d3204809::pool::Pool<${SUI}, ${LST}>`,
        fields: {
          inner: {
            fields: {
              is_pause: isPause,
              flash_loan_enabled: flashLoanEnabled,
              book: {
                fields: {
                  lot_size: lotSize.toString(),
                  min_size: minSize.toString(),
                  tick_size: tickSize.toString(),
                  bids,
                  asks,
                },
              },
              state: {
                fields: {
                  governance: {
                    fields: {
                      trade_params: {
                        fields: {
                          taker_fee: takerFee1e9.toString(),
                        },
                      },
                    },
                  },
                },
              },
              vault: {
                fields: {
                  base_balance: { fields: { value: baseVaultMist.toString() } },
                  quote_balance: { fields: { value: quoteVaultMist.toString() } },
                  deep_balance: { fields: { value: '10000000000' } },
                },
              },
            },
          },
        },
      },
    },
  };
}

/** Build a mainnet-layout Scallop / NAVI / Bucket flashloan reserve object. */
function makeReserveLenderJsonRpc({
  poolId,
  protocolType,
  liquidity,
  feeFields = {},
  borrowingEnabled = true,
  isPause = false,
  isFrozen = false,
  initialSharedVersion = '505',
} = {}) {
  return {
    data: {
      objectId: poolId,
      version: '88005',
      digest: toBase58(Buffer.alloc(32, 0x55)),
      type: protocolType,
      owner: { Shared: { initial_shared_version: initialSharedVersion } },
      content: {
        dataType: 'moveObject',
        type: protocolType,
        fields: {
          available_liquidity: { fields: { value: liquidity.toString() } },
          borrowing_enabled: borrowingEnabled,
          is_pause: isPause,
          is_frozen: isFrozen,
          ...feeFields,
        },
      },
    },
  };
}

// =============================================================================
// 1. CLMM Mainnet Layout Decoding (Cetus, Turbos, Bluefin, Momentum)
// =============================================================================

test('decodes Cetus/Turbos/Bluefin/Momentum mainnet CLMM objects with negative i32/i128 Bits ticks & fails closed on pause/corruption', () => {
  assert.equal(DECODER_LIVE_BROADCAST_CAPABLE, false);
  assert.equal(DECODER_SCHEMA, 'apex.sui_mev_bot.pool_snapshot_decoder.v1');

  // Exact two's-complement negative i32 & i128 Bits wrapping (> 2^53)
  assert.equal(decodeSuiI32({ fields: { bits: '4294967196' } }), -100n);
  assert.equal(decodeSuiI32({ bits: '4294967295' }), -1n);
  assert.equal(decodeSuiI32({ bits: '2147483648' }), -2_147_483_648n);
  assert.equal(decodeSuiI128({ fields: { bits: encodeI128Bits(-9_007_199_254_740_997n) } }), -9_007_199_254_740_997n);

  // P2-4: Direct signed decodeSuiI128 enforces strict signed 128-bit range [-(2^127), 2^127 - 1]
  const I128_MIN = -(1n << 127n);
  const I128_MAX = (1n << 127n) - 1n;
  assert.equal(decodeSuiI128(I128_MIN), I128_MIN);
  assert.equal(decodeSuiI128(I128_MAX), I128_MAX);
  assert.equal(decodeSuiI128(I128_MAX.toString()), I128_MAX);
  for (const oob of [1n << 127n, (1n << 128n) - 1n, -(1n << 127n) - 1n, (1n << 127n).toString()]) {
    assert.throws(
      () => decodeSuiI128(oob),
      (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'OUT_OF_RANGE',
    );
  }

  const bigLiquidity = 90_000_000_000_000_000_003n; // > 2^56, odd trailing digit preserved
  const cetusRaw = makeCetusPoolJsonRpc({
    poolId: oid('01'),
    sqrtPrice: scaledSqrtX64(104n, 100n),
    tickIndex: -120,
    liquidity: bigLiquidity,
    feeRate: 500n,
    tickSpacing: 10,
    isPause: false,
  });
  const cetusTicks = [
    {
      index: { fields: { bits: encodeI32Bits(-140) } },
      sqrt_price: scaledSqrtX64(100n, 100n).toString(),
      liquidity_net: { fields: { bits: encodeI128Bits(10_000_000_000_000_000_001n) } },
      liquidity_gross: '20000000000000000000',
    },
    {
      index: { fields: { bits: encodeI32Bits(-180) } },
      sqrt_price: scaledSqrtX64(96n, 100n).toString(),
      liquidity_net: { fields: { bits: encodeI128Bits(-5_000_000_000_000_000_002n) } },
      liquidity_gross: '20000000000000000000',
    },
  ];

  const cetus = decodeClmmPoolSnapshot(cetusRaw, { aToB: true, ticks: cetusTicks });
  assert.equal(cetus.venue, 'cetus');
  assert.equal(cetus.poolId, oid('01'));
  assert.equal(cetus.currentTickIndex, -120n);
  assert.equal(cetus.liquidity, bigLiquidity, 'preserves exact BigInt liquidity above 2^53');
  assert.equal(cetus.feePpm, 500n);
  assert.equal(cetus.tickSpacing, 10n);
  assert.equal(cetus.ticks.length, 2);
  assert.equal(cetus.ticks[0].tickIndex, -140n);
  assert.equal(cetus.ticks[1].tickIndex, -180n);
  assert.ok(cetus.ticks[0].sqrtPrice > cetus.ticks[1].sqrtPrice, 'aToB=true sorts ticks descending');

  // Directly consumable by `quoteSuiClmmSwap`!
  const qCetus = quoteSuiClmmSwap(50n * SUI_UNIT, cetus);
  assert.equal(qCetus.ok, true);
  assert.ok(qCetus.amountOut > 50n * SUI_UNIT);

  // Turbos GraphQL object (uses `unlocked: true` and negative tick)
  const turbos = decodeClmmPoolSnapshot(
    makeTurbosPoolGraphql({ poolId: oid('02'), sqrtPrice: scaledSqrtX64(103n, 100n), tickIndex: -60, unlocked: true }),
    { aToB: true },
  );
  assert.equal(turbos.venue, 'turbos');
  assert.equal(turbos.currentTickIndex, -60n);
  assert.equal(turbos.feePpm, 500n);

  // Bluefin GraphQL object (uses `ticks_manager.tick_spacing` & `is_paused: false`)
  const bluefin = decodeClmmPoolSnapshot(
    makeBluefinPoolGraphql({ poolId: oid('03'), sqrtPrice: scaledSqrtX64(102n, 100n), tickIndex: 40, isPaused: false }),
    { aToB: true },
  );
  assert.equal(bluefin.venue, 'bluefin');
  assert.equal(bluefin.tickSpacing, 20n);
  assert.equal(bluefin.feePpm, 300n);

  // Momentum Q64.96 layout + orientClmmPoolSnapshot helper
  const mmtRaw = {
    objectId: oid('04'),
    version: '123',
    type: `0x70285592c97965e811e0c6f98dccc3a9c2b4ad854b3594faab9597ada267b860::pool::Pool<${SUI}, ${LST}>`,
    owner: { kind: 'Shared', initialSharedVersion: '77' },
    json: {
      current_sqrt_price_x96: Q96_ONE.toString(),
      tick_index: { bits: encodeI32Bits(0) },
      liquidity: '500000000000000',
      swap_fee_rate: '250',
      tick_spacing: '60',
      is_pause: false,
    },
  };
  const mmt = orientClmmPoolSnapshot(decodeClmmPoolSnapshot(mmtRaw, { venue: 'momentum', priceShift: 96 }), false);
  assert.equal(mmt.venue, 'momentum');
  assert.equal(mmt.priceShift, 96);
  assert.equal(mmt.sqrtPriceX96, Q96_ONE);
  assert.equal(quoteSuiClmmSwap(1n * SUI_UNIT, mmt).ok, true);

  // Fail-closed: Cetus `is_pause=true`, Turbos `unlocked=false`, Bluefin `is_paused=true`
  assert.throws(
    () => decodeClmmPoolSnapshot(makeCetusPoolJsonRpc({ poolId: oid('01'), sqrtPrice: Q64_ONE, isPause: true })),
    (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'POOL_PAUSED',
  );
  assert.throws(
    () => decodeClmmPoolSnapshot(makeTurbosPoolGraphql({ poolId: oid('02'), sqrtPrice: Q64_ONE, unlocked: false })),
    (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'POOL_PAUSED',
  );
  assert.throws(
    () => decodeClmmPoolSnapshot(makeBluefinPoolGraphql({ poolId: oid('03'), sqrtPrice: Q64_ONE, isPaused: true })),
    (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'POOL_PAUSED',
  );

  // Fail-closed: tick spacing misalignment & liquidity-delta underflow below 0
  assert.throws(
    () => decodeClmmPoolSnapshot(cetusRaw, {
      aToB: true,
      ticks: [{ index: -125, sqrt_price: scaledSqrtX64(100n, 100n).toString(), liquidity_net: '0' }],
    }),
    (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'TICK_SPACING_VIOLATION',
  );
  assert.throws(
    () => decodeClmmPoolSnapshot(makeCetusPoolJsonRpc({ poolId: oid('01'), sqrtPrice: scaledSqrtX64(104n, 100n), liquidity: 1000n }), {
      aToB: true,
      ticks: [{ index: -140, sqrt_price: scaledSqrtX64(100n, 100n).toString(), liquidity_net: '2000' }],
    }),
    (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'CLMM_TICK_LIQUIDITY_DELTA_INVALID',
  );
});

// =============================================================================
// 2. DeepBook V3 CLOB + 0-bps Hot-Potato Flashloan Vault Decoding
// =============================================================================

test('decodes DeepBook V3 CLOB levels (Q64.64 & 1e9 float-scaled) + 0-bps flashloan vaults and refuses malformed/paused books', () => {
  const dbRaw1e9 = makeDeepBookV3JsonRpc({
    poolId: oid('05'),
    lotSize: 1_000_000_000n,
    minSize: 2_000_000_000n,
    takerFee1e9: 500_000n, // 500 ppm (5 bps)
    bids: [
      { price: (1_050_000_000n).toString(), quantity: (20n * SUI_UNIT).toString() }, // 1.05
      { price: (1_030_000_000n).toString(), quantity: (30n * SUI_UNIT).toString() }, // 1.03
    ],
    asks: [
      { price: (1_060_000_000n).toString(), quantity: (25n * SUI_UNIT).toString() }, // 1.06
      { price: (1_080_000_000n).toString(), quantity: (40n * SUI_UNIT).toString() }, // 1.08
    ],
    baseVaultMist: 120_000_000_000_000_003n, // > 2^53 exact BigInt!
    quoteVaultMist: 500n * SUI_UNIT,
  });

  const decoded = decodeDeepBookV3PoolSnapshot(dbRaw1e9, { sellBase: true, priceScale: 'float_1e9' });
  assert.equal(decoded.kind, 'clob');
  assert.equal(decoded.venue, 'deepbook_v3');
  assert.equal(decoded.poolId, oid('05'));
  assert.equal(decoded.takerFeePpm, 500n);
  assert.equal(decoded.lotSize, 1_000_000_000n);
  assert.equal(decoded.minSize, 2_000_000_000n);
  assert.equal(decoded.levels.length, 2);
  assert.equal(decoded.levels[0][0], (1_050_000_000n << 64n) / DEEPBOOK_FLOAT_SCALING);
  assert.equal(decoded.vault.baseBalance, 120_000_000_000_000_003n);
  assert.equal(decoded.flashloanLenders.base.source, 'DEEPBOOK_V3');
  assert.equal(decoded.flashloanLenders.base.feeBps, 0n, 'DeepBook V3 hot-potato flashloan is 0 bps');
  assert.equal(decoded.flashloanLenders.base.feePpm, 0n);
  assert.equal(decoded.flashloanLenders.base.liquidity, 120_000_000_000_000_003n);
  assert.equal(decoded.flashloanLenders.base.poolId, oid('05'));

  // Directly quotable by `quoteDeepBookV3Clob`! (With lotSize=1 SUI and 5 bps fee, 10 SUI fills 9 lots at 1.05 = 9.45 SUI > 9.0045 SUI used!)
  const q = quoteDeepBookV3Clob(10n * SUI_UNIT, decoded);
  assert.equal(q.ok, true);
  assert.equal(q.baseFilledTotal, 9n * SUI_UNIT);
  assert.ok(q.amountOut > q.amountInUsed, '9 lots filled at 1.05 strictly exceed amountInUsed');

  // Fail-closed: paused book, non-lot-aligned qty, non-monotonic bids
  assert.throws(
    () => decodeDeepBookV3PoolSnapshot(makeDeepBookV3JsonRpc({ poolId: oid('05'), isPause: true })),
    (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'POOL_PAUSED',
  );
  assert.throws(
    () => decodeDeepBookV3PoolSnapshot(makeDeepBookV3JsonRpc({
      poolId: oid('05'),
      lotSize: 1_000_000_000n,
      bids: [{ priceQ64: Q64_ONE.toString(), qty: '1500000000' }],
    }), { sellBase: true }),
    (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'INVALID_LOT_ALIGNMENT',
  );
  assert.throws(
    () => decodeDeepBookV3PoolSnapshot(makeDeepBookV3JsonRpc({
      poolId: oid('05'),
      bids: [
        { priceQ64: Q64_ONE.toString(), qty: (10n * SUI_UNIT).toString() },
        { priceQ64: (Q64_ONE + 100n).toString(), qty: (10n * SUI_UNIT).toString() },
      ],
    }), { sellBase: true }),
    (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'UNORDERED_DEEPBOOK_LEVELS',
  );
});

// =============================================================================
// 3. Flashloan Lenders (DEEPBOOK_V3, CETUS_FLASH_SWAP, BUCKET, SCALLOP, NAVI)
// =============================================================================

test('decodes all 5 Sui flashloan lenders, enforces CETUS_FLASH_SWAP positive fee + P2-B disjoint poolId, refuses paused/disabled', () => {
  const dbLender = decodeFlashloanLenderSnapshot(
    makeDeepBookV3JsonRpc({ poolId: oid('10'), baseVaultMist: 5n * SUI_UNIT }),
    { source: 'DEEPBOOK_V3', side: 'base' },
  );
  assert.equal(dbLender.source, 'DEEPBOOK_V3');
  assert.equal(dbLender.feePpm, 0n);
  assert.equal(dbLender.liquidity, 5n * SUI_UNIT);

  const cetusLender = decodeFlashloanLenderSnapshot(
    makeCetusPoolJsonRpc({ poolId: oid('11'), sqrtPrice: Q64_ONE, feeRate: 200n, coinA: 40n * SUI_UNIT }),
    { source: 'CETUS_FLASH_SWAP', side: 'a' },
  );
  assert.equal(cetusLender.source, 'CETUS_FLASH_SWAP');
  assert.equal(cetusLender.poolId, oid('11'));
  assert.equal(cetusLender.feePpm, 200n);
  assert.equal(cetusLender.liquidity, 40n * SUI_UNIT);

  // P2-B: CETUS_FLASH_SWAP with 0 fee MUST fail closed
  assert.throws(
    () => decodeFlashloanLenderSnapshot(
      makeCetusPoolJsonRpc({ poolId: oid('11'), sqrtPrice: Q64_ONE, feeRate: 0n }),
      { source: 'CETUS_FLASH_SWAP', side: 'a' },
    ),
    (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'CETUS_FLASH_SWAP_FEE_REQUIRED',
  );

  // Scallop rational fee `{ fee_numerator: 9, fee_denominator: 10000 }` -> 900 ppm (9 bps)
  const scallopLender = decodeFlashloanLenderSnapshot(
    makeReserveLenderJsonRpc({
      poolId: oid('12'),
      protocolType: `0xefe8b36d5b2e43728cc323298626b83177803521d195cfb11e15b910e892fddf::market::Market<${SUI}>`,
      liquidity: 1_000n * SUI_UNIT,
      feeFields: { flash_loan_fee: { fields: { fee_numerator: '9', fee_denominator: '10000' } } },
    }),
    { source: 'SCALLOP' },
  );
  assert.equal(scallopLender.source, 'SCALLOP');
  assert.equal(scallopLender.feePpm, 900n);
  assert.equal(scallopLender.liquidity, 1_000n * SUI_UNIT);

  // NAVI reserve with `fee_bps: 6` -> 600 ppm
  const naviLender = decodeFlashloanLenderSnapshot(
    makeReserveLenderJsonRpc({
      poolId: oid('13'),
      protocolType: `0xd899cf7d2b5db716bd2cf55599fb0d5ee38a3061e7b6bb6eebf73fa5bc4c81ca::storage::ReserveData<${SUI}>`,
      liquidity: 600n * SUI_UNIT,
      feeFields: { flash_loan_fee_bps: '6' },
    }),
    { source: 'NAVI' },
  );
  assert.equal(naviLender.source, 'NAVI');
  assert.equal(naviLender.feePpm, 600n);

  // Bucket reserve with `fee_bps: 5` -> 500 ppm
  const bucketLender = decodeFlashloanLenderSnapshot(
    makeReserveLenderJsonRpc({
      poolId: oid('14'),
      protocolType: `0xce7ff77a83ea0cb6fd39bd8748e2ec89a3f41e8efdc3f4eb123e0ca37b184db2::buck::BucketProtocol<${SUI}>`,
      liquidity: 400n * SUI_UNIT,
      feeFields: { fee_bps: '5' },
    }),
    { source: 'BUCKET' },
  );
  assert.equal(bucketLender.source, 'BUCKET');
  assert.equal(bucketLender.feePpm, 500n);

  // Fail-closed on disabled borrowing / frozen / paused reserves
  assert.throws(
    () => decodeFlashloanLenderSnapshot(
      makeReserveLenderJsonRpc({ poolId: oid('12'), protocolType: '0x2::scallop::Market', liquidity: 100n * SUI_UNIT, borrowingEnabled: false }),
      { source: 'SCALLOP' },
    ),
    (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'LENDER_PAUSED_OR_DISABLED',
  );
  assert.throws(
    () => decodeFlashloanLenderSnapshot(
      makeReserveLenderJsonRpc({ poolId: oid('13'), protocolType: '0x2::navi::Reserve', liquidity: 100n * SUI_UNIT, isFrozen: true }),
      { source: 'NAVI' },
    ),
    (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'LENDER_PAUSED_OR_DISABLED',
  );
  assert.throws(
    () => decodeFlashloanLenderSnapshot(
      makeReserveLenderJsonRpc({ poolId: oid('14'), protocolType: '0x2::bucket::Vault', liquidity: 100n * SUI_UNIT, isPause: true }),
      { source: 'BUCKET' },
    ),
    (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'LENDER_PAUSED_OR_DISABLED',
  );

  // Batch decoder excludes paused pool & disabled lender while keeping healthy ones
  const batch = decodeSuiPoolSnapshot({
    clmmPools: [
      { raw: makeCetusPoolJsonRpc({ poolId: oid('01'), sqrtPrice: Q64_ONE, isPause: false }), aToB: true },
      { raw: makeCetusPoolJsonRpc({ poolId: oid('02'), sqrtPrice: Q64_ONE, isPause: true }), aToB: true },
    ],
    lenders: [
      { raw: makeReserveLenderJsonRpc({ poolId: oid('14'), protocolType: '0x2::bucket::Vault', liquidity: 400n * SUI_UNIT, feeFields: { fee_bps: '5' } }), source: 'BUCKET' },
      { raw: makeReserveLenderJsonRpc({ poolId: oid('12'), protocolType: '0x2::scallop::Market', liquidity: 100n * SUI_UNIT, borrowingEnabled: false }), source: 'SCALLOP' },
    ],
  });
  assert.equal(batch.ok, true);
  assert.equal(batch.pools.length, 1);
  assert.equal(batch.rejectedPools.length, 1);
  assert.equal(batch.rejectedPools[0].code, 'POOL_PAUSED');
  assert.equal(batch.lenders.length, 1);
  assert.equal(batch.rejectedLenders.length, 1);
  assert.equal(batch.rejectedLenders[0].code, 'LENDER_PAUSED_OR_DISABLED');
});

// =============================================================================
// 4. Read-Only RPC & GraphQL Allowlist + Malformed/Float/Short-ID Refusals
// =============================================================================

test('enforces strict read-only RPC/GraphQL allowlist, refuses write/dry-run RPCs, and rejects malformed/float/short IDs', async () => {
  // Allowed read-only RPC methods
  for (const method of READ_ONLY_RPC_METHODS) {
    assert.equal(assertReadOnlyRpcMethod(method), method);
  }
  assert.equal(assertReadOnlyRpcMethod('sui_multiGetObjects'), 'sui_multiGetObjects');
  assert.equal(assertReadOnlyRpcMethod('sui_getObject'), 'sui_getObject');
  assert.equal(assertReadOnlyRpcMethod('suix_getReferenceGasPrice'), 'suix_getReferenceGasPrice');

  // Refused write / execution / dry-run methods
  for (const bad of [
    'sui_executeTransactionBlock',
    'sui_dryRunTransactionBlock',
    'sui_devInspectTransactionBlock',
    'unsafe_moveCall',
    'unsafe_transferObject',
  ]) {
    assert.throws(
      () => assertReadOnlyRpcMethod(bad),
      (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'FORBIDDEN_RPC_METHOD',
    );
    assert.throws(
      () => assertReadOnlyRpcRequest({ method: bad }),
      (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'FORBIDDEN_RPC_METHOD',
    );
  }

  // P2-5: Refuse ambiguous RPC requests carrying BOTH `method` and `query` fields!
  for (const ambiguous of [
    { method: 'sui_getObject', query: 'mutation { executeTransaction(transactionDataBcs: "AA==") { digest } }' },
    { method: 'sui_getObject', query: 'query { objects { nodes { address } } }' },
    { method: 'sui_multiGetObjects', query: '' },
  ]) {
    assert.throws(
      () => assertReadOnlyRpcRequest(ambiguous),
      (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'AMBIGUOUS_RPC_REQUEST',
    );
  }

  // GraphQL read-only `objects` / `multiGetObjects` pass; `mutation`, `executeTransaction`, `simulateTransaction` refused!
  assert.equal(
    assertReadOnlyGraphqlQuery('query ReadPools { objects(first: 10, filter: { type: "0x2::sui::SUI" }) { nodes { address } } }').ok,
    true,
  );
  assert.equal(
    assertReadOnlyGraphqlQuery('query { multiGetObjects(keys: []) { address } }').ok,
    true,
  );
  for (const badGql of [
    'mutation Exec { executeTransaction(transactionDataBcs: "AA==", signatures: ["AA=="]) { effects { digest } } }',
    'query { simulateTransaction(transaction: {}) { effects { status } } }',
    'query { dryRunTransactionBlock(txBytes: "AA==") { effects { status } } }',
    'query { objects { nodes { address } } executeTransaction(x: 1) { digest } }',
    'subscription { checkpoints { sequenceNumber } }',
  ]) {
    assert.throws(
      () => assertReadOnlyGraphqlQuery(badGql),
      (err) => err instanceof SuiPoolSnapshotDecoderError &&
        (err.code === 'FORBIDDEN_GRAPHQL_OPERATION' || err.code === 'INVALID_GRAPHQL_QUERY'),
    );
  }

  // `fetchReadOnlySuiObjects` refuses write/dry-run method BEFORE ever calling `rpcCall`!
  let rpcCallsMade = 0;
  await assert.rejects(
    () => fetchReadOnlySuiObjects({
      rpcCall: async () => { rpcCallsMade += 1; return []; },
      objectIds: [oid('aa')],
      method: 'sui_executeTransactionBlock',
    }),
    (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'FORBIDDEN_RPC_METHOD',
  );
  await assert.rejects(
    () => fetchReadOnlySuiObjects({
      rpcCall: async () => { rpcCallsMade += 1; return []; },
      objectIds: [oid('aa')],
      method: 'sui_dryRunTransactionBlock',
    }),
    (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'FORBIDDEN_RPC_METHOD',
  );
  assert.equal(rpcCallsMade, 0, 'forbidden RPC methods must fail closed BEFORE any network/rpcCall dispatch');

  // Allowed `sui_multiGetObjects` succeeds cleanly
  const fetched = await fetchReadOnlySuiObjects({
    rpcCall: async (method, params) => {
      assert.equal(method, 'sui_multiGetObjects');
      rpcCallsMade += 1;
      return params[0].map((id) => makeCetusPoolJsonRpc({ poolId: id, sqrtPrice: Q64_ONE }));
    },
    objectIds: [oid('aa')],
    method: 'sui_multiGetObjects',
  });
  assert.equal(rpcCallsMade, 1);
  assert.equal(fetched.length, 1);

  // Canonical 64-hex Sui object ID validation: reject short, zero, non-hex, wrong length
  assert.equal(normalizeCanonicalSuiObjectId('0x' + 'AB'.repeat(32)), '0x' + 'ab'.repeat(32));
  for (const badId of ['0x1234', '0x' + '00'.repeat(32), 'ab'.repeat(32), '0x' + 'zz'.repeat(32), '', null, 123]) {
    assert.throws(
      () => normalizeCanonicalSuiObjectId(badId),
      (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'INVALID_OBJECT_ID',
    );
  }

  // Reject float, negative, NaN, missing fields fail-closed
  const baseCetus = makeCetusPoolJsonRpc({ poolId: oid('01'), sqrtPrice: Q64_ONE });
  assert.throws(
    () => decodeClmmPoolSnapshot({ ...baseCetus, data: { ...baseCetus.data, content: { ...baseCetus.data.content, fields: { ...baseCetus.data.content.fields, liquidity: 12.5 } } } }),
    (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'INVALID_UINT',
  );
  assert.throws(
    () => decodeClmmPoolSnapshot({ ...baseCetus, data: { ...baseCetus.data, content: { ...baseCetus.data.content, fields: { ...baseCetus.data.content.fields, fee_rate: '-10' } } } }),
    (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'INVALID_UINT',
  );
  assert.throws(
    () => decodeClmmPoolSnapshot({ ...baseCetus, data: { ...baseCetus.data, content: { ...baseCetus.data.content, fields: { ...baseCetus.data.content.fields, liquidity: Number.NaN } } } }),
    (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'INVALID_UINT',
  );
  assert.throws(
    () => decodeClmmPoolSnapshot({ ...baseCetus, data: { ...baseCetus.data, content: { ...baseCetus.data.content, fields: { ...baseCetus.data.content.fields, is_pause: 'false' } } } }),
    (err) => err instanceof SuiPoolSnapshotDecoderError && err.code === 'INVALID_BOOL',
  );
});

// =============================================================================
// 5. E2E Keeper Cycle (Disarmed): Live Snapshot -> Multi-Lender Split-Route ->
//    4 Parallel Wave-1 Opportunities + Conflicting Pool #5 Deferred to Wave 2!
// =============================================================================

/** Build 5 realistic multi-hop live-snapshot opportunities: #1..#4 use disjoint pools, #5 conflicts with #1's pool! */
function buildFiveWaveOpportunities({ nowMs, checkpoint = '42', congestionFloorMist = 0n } = {}) {
  // Opportunity #1: Multi-lender (shallow 0-bps DeepBook 5 SUI vs deep 5-bps Bucket 400 SUI vs Scallop 9-bps)
  // + cross-DEX split across Cetus + Turbos + Bluefin CLMM (decoded directly from raw mainnet JSON-RPC/GraphQL objects!)
  // -> linear 1:1 LST instant redemption.
  const opp1Cetus = makeCetusPoolJsonRpc({
    poolId: oid('21'),
    sqrtPrice: scaledSqrtX64(104n, 100n),
    tickIndex: -100,
    liquidity: 600n * SUI_UNIT,
    feeRate: 500n,
  });
  const opp1Turbos = makeTurbosPoolGraphql({
    poolId: oid('22'),
    sqrtPrice: scaledSqrtX64(103n, 100n),
    tickIndex: -80,
    liquidity: 550n * SUI_UNIT,
    fee: 500n,
  });
  const opp1Bluefin = makeBluefinPoolGraphql({
    poolId: oid('23'),
    sqrtPrice: scaledSqrtX64(102n, 100n),
    tickIndex: -40,
    liquidity: 700n * SUI_UNIT,
    feeRate: 300n,
  });
  const opp1PausedPool = makeCetusPoolJsonRpc({
    poolId: oid('2f'),
    sqrtPrice: scaledSqrtX64(120n, 100n),
    liquidity: 500n * SUI_UNIT,
    isPause: true, // MUST be filtered out fail-closed by decoder so it never inflates quote!
  });
  const opp1DeepBookLender = makeDeepBookV3JsonRpc({
    poolId: oid('31'),
    baseVaultMist: 5n * SUI_UNIT, // shallow 0-bps lender!
  });
  const opp1BucketLender = makeReserveLenderJsonRpc({
    poolId: oid('32'),
    protocolType: `0xce7ff77a83ea0cb6fd39bd8748e2ec89a3f41e8efdc3f4eb123e0ca37b184db2::buck::BucketProtocol<${SUI}>`,
    liquidity: 400n * SUI_UNIT, // deep 5-bps paid lender beats shallow 5 SUI DeepBook!
    feeFields: { fee_bps: '5' },
  });
  const opp1ScallopLender = makeReserveLenderJsonRpc({
    poolId: oid('33'),
    protocolType: `0xefe8b36d5b2e43728cc323298626b83177803521d195cfb11e15b910e892fddf::market::Market<${SUI}>`,
    liquidity: 1_000n * SUI_UNIT,
    feeFields: { flash_loan_fee: { fields: { fee_numerator: '9', fee_denominator: '10000' } } },
  });

  const makeDisjointTwoHop = ({ id, cetusId, lenderId, redeemId, edgeNum, liqSui = 500n }) => ({
    kind: 'optimizer',
    id,
    checkpoint,
    oracleMs: nowMs,
    computationCostMist: 200_000n,
    storageCostMist: 50_000n,
    gasBudgetMist: 50_000_000n,
    ...(congestionFloorMist > 0n ? { congestionFloorMist } : {}),
    lenders: [
      {
        rawObject: makeReserveLenderJsonRpc({
          poolId: lenderId,
          protocolType: `0xce7ff77a83ea0cb6fd39bd8748e2ec89a3f41e8efdc3f4eb123e0ca37b184db2::buck::BucketProtocol<${SUI}>`,
          liquidity: 200n * SUI_UNIT,
          feeFields: { fee_bps: '5' },
        }),
        source: 'BUCKET',
      },
    ],
    legs: [
      [
        {
          rawObject: makeCetusPoolJsonRpc({
            poolId: cetusId,
            sqrtPrice: scaledSqrtX64(edgeNum, 100n),
            liquidity: liqSui * SUI_UNIT,
            feeRate: 500n,
          }),
          venue: 'cetus',
          aToB: true,
        },
      ],
      [
        { kind: 'linear', venue: 'haedal', poolId: redeemId, rateNum: 100n, rateDen: 100n, feePpm: 0n },
      ],
    ],
  });

  const opp1 = {
    kind: 'optimizer',
    id: 'opp_1_split_deep_lender',
    checkpoint,
    oracleMs: nowMs,
    computationCostMist: 200_000n,
    storageCostMist: 50_000n,
    gasBudgetMist: 50_000_000n,
    ...(congestionFloorMist > 0n ? { congestionFloorMist } : {}),
    lenders: [
      { rawObject: opp1DeepBookLender, source: 'DEEPBOOK_V3', side: 'base' },
      { rawObject: opp1BucketLender, source: 'BUCKET' },
      { rawObject: opp1ScallopLender, source: 'SCALLOP' },
    ],
    legs: [
      [
        { rawObject: opp1Cetus, venue: 'cetus', aToB: true },
        { rawObject: opp1Turbos, venue: 'turbos', aToB: true },
        { rawObject: opp1Bluefin, venue: 'bluefin', aToB: true },
        { rawObject: opp1PausedPool, venue: 'cetus', aToB: true },
      ],
      [
        { kind: 'linear', venue: 'haedal', poolId: oid('24'), rateNum: 100n, rateDen: 100n, feePpm: 0n },
      ],
    ],
  };

  const opp2 = makeDisjointTwoHop({ id: 'opp_2_disjoint', cetusId: oid('41'), lenderId: oid('42'), redeemId: oid('43'), edgeNum: 103n });
  const opp3 = makeDisjointTwoHop({ id: 'opp_3_disjoint', cetusId: oid('51'), lenderId: oid('52'), redeemId: oid('53'), edgeNum: 103n, liqSui: 450n });
  const opp4 = makeDisjointTwoHop({ id: 'opp_4_disjoint', cetusId: oid('61'), lenderId: oid('62'), redeemId: oid('63'), edgeNum: 102n, liqSui: 420n });

  // Opportunity #5 deliberately shares mutable CLMM pool `oid('21')` with Opportunity #1 (lower edge so #1 wins Wave 1, #5 defers to Wave 2)!
  const opp5Conflicting = makeDisjointTwoHop({
    id: 'opp_5_conflicts_opp1_pool',
    cetusId: oid('21'), // OVERLAPS WITH opp_1_split_deep_lender!
    lenderId: oid('72'),
    redeemId: oid('73'),
    edgeNum: 102n,
    liqSui: 300n,
  });

  return {
    entries: [opp1, opp2, opp3, opp4, opp5Conflicting],
    conflictPoolId: oid('21'),
    opp1Refs: { opp1Cetus, opp1Turbos, opp1Bluefin, opp1DeepBookLender, opp1BucketLender },
  };
}

test('E2E disarmed keeper: live snapshot -> deep multi-lender split-route beats single-pool + shallow lender -> 4 parallel Wave-1 lanes & #5 deferred to Wave 2 with 0 broadcasts', async (t) => {
  const stateDir = makeTempDir(t, 'w68-disarmed-e2e-');
  const now = () => INITIAL_MS;
  const config = loadSuiConfig({
    SUI_MEV_LIVE_ARMED: '0',
    SUI_MEV_OPTIMIZER_ENABLED: '1',
    SUI_MEV_MAX_PARALLEL_LANES: '16',
    SUI_MEV_OPERATOR: OPERATOR,
    SUI_MEV_TREASURY: TREASURY,
    SUI_MEV_STATE_DIR: stateDir,
    SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000',
    SUI_MEV_MIN_NET_PROFIT_MIST: '1',
  });
  assert.equal(config.liveArmed, false);
  assert.equal(config.optimizerEnabled, true);
  assert.equal(config.maxParallelLanes, 16);

  const { entries, conflictPoolId, opp1Refs } = buildFiveWaveOpportunities({ nowMs: now() });
  // Independently prove that opp1's cross-DEX split + deep Bucket lender strictly beats single-pool AND shallow 0-bps DeepBook!
  const decodedCetus = decodeClmmPoolSnapshot(opp1Refs.opp1Cetus, { aToB: true });
  const decodedTurbos = decodeClmmPoolSnapshot(opp1Refs.opp1Turbos, { aToB: true });
  const decodedBluefin = decodeClmmPoolSnapshot(opp1Refs.opp1Bluefin, { aToB: true });
  const splitProof = optimizeSplitExecution([decodedCetus, decodedTurbos, decodedBluefin], 30n * SUI_UNIT);
  assert.equal(splitProof.splitUsed, true, 'cross-DEX split across Cetus+Turbos+Bluefin is used');
  assert.ok(splitProof.amountOut > splitProof.bestSinglePoolOut, 'cross-DEX split strictly beats every single pool');

  const shallowOnly = optimizeSuiFlashloan({
    lenders: [decodeFlashloanLenderSnapshot(opp1Refs.opp1DeepBookLender, { source: 'DEEPBOOK_V3', side: 'base' })],
    legs: [[decodedCetus, decodedTurbos, decodedBluefin], [{ kind: 'linear', venue: 'haedal', poolId: oid('24'), rateNum: 100n, rateDen: 100n, feePpm: 0n }]],
    gasCostMist: 250_000n,
  });

  const gasPool = new SuiGasCoinPoolN16({ coins: makeGasCoins(16), env: { SUI_MEV_LIVE_ARMED: '0' } });
  let submitCalls = 0;
  const injectedSeam = {
    ready: true,
    submit: async () => { submitCalls += 1; return 'SUBMISSION_CONFIRMED'; },
    reconcilePending: async () => ({ action: 'NONE', reason: 'NO_PENDING_SUBMISSION' }),
  };

  const keeper = createSuiKeeper({
    config,
    rpc: makeMockRpc({ now }),
    candidates: async () => entries,
    gasPool,
    ptbSubmissionSeam: injectedSeam,
    now,
  });

  const report = await keeper.tick();
  assert.equal(report.reason, 'SCAN_COMPLETE');
  assert.equal(report.liveBroadcastCapable, false);
  assert.equal(report.submitted, 0, 'disarmed mode attempts 0 submissions');
  assert.equal(submitCalls, 0, 'disarmed mode never invokes ptbSubmissionSeam');
  assert.equal(report.optimizerEnabled, true);
  assert.equal(report.optimizerWaves.length, 2, '4 non-conflicting opps on Wave 1 + conflicting opp #5 on Wave 2');
  assert.equal(report.scheduledBatches.length, 2);
  assert.equal(report.scheduledBatches[0].dispatched, false, 'disarmed mode never dispatches');

  // Wave 1 (waveIndex 0): 4 non-conflicting opportunities across 4 distinct gas coins!
  const wave1 = report.optimizerWaves[0];
  assert.equal(wave1.waveIndex, 0);
  assert.equal(wave1.waveNumber, 1);
  assert.equal(wave1.scheduledCount, 4);
  assert.equal(wave1.distinctGasCoinsUsed, 4);
  const wave1Ids = wave1.lanes.map((l) => l.id);
  assert.equal(wave1Ids.includes('opp_1_split_deep_lender'), true);
  assert.equal(wave1Ids.includes('opp_5_conflicts_opp1_pool'), false, 'conflicting pool #5 MUST NOT share Wave 1 with opp #1');

  // Verify opp #1 selected deep BUCKET lender + cross-DEX split route strictly beating shallow 0-bps DeepBook!
  const opp1Lane = wave1.lanes.find((l) => l.id === 'opp_1_split_deep_lender');
  assert.equal(opp1Lane.lenderSource, 'BUCKET', 'deep paid Bucket lender beats shallow 5-SUI 0-bps DeepBook');
  assert.equal(opp1Lane.splitExecutionUsed, true, 'cross-DEX split execution selected');
  assert.ok(opp1Lane.netProfitMist > shallowOnly.best.netProfitMist, 'deep multi-lender split strictly beats shallow 0-bps lender');
  assert.equal(opp1Lane.mutableSharedObjectIds.includes(oid('2f')), false, 'paused pool 0x2f was rejected fail-closed');

  // Wave 2 (waveIndex 1): conflicting opportunity #5 cleanly deferred!
  const wave2 = report.optimizerWaves[1];
  assert.equal(wave2.waveIndex, 1);
  assert.equal(wave2.waveNumber, 2);
  assert.equal(wave2.scheduledCount, 1);
  assert.equal(wave2.lanes[0].id, 'opp_5_conflicts_opp1_pool');
  assert.equal(report.optimizerSummary.deferred.length, 1);
  assert.equal(report.optimizerSummary.deferred[0].reason, 'SHARED_OBJECT_MUTABLE_CONTENTION');
  assert.deepEqual(report.optimizerSummary.deferred[0].conflictingObjects, [conflictPoolId]);

  // All 4 Wave-1 dry-run leases verified & released cleanly (activeLeases === 0)
  assert.equal(report.gasPoolLeases.length, 4);
  assert.equal(new Set(report.gasPoolLeases.map((l) => l.leasedGasCoinId)).size, 4);
  assert.equal(gasPool.activeLeaseCount(), 0);
});

// =============================================================================
// 6. Armed Parallel Wave-0 Dispatch + `SUI_MEV_MAX_PARALLEL_LANES` Enforcement
// =============================================================================

test('E2E armed keeper with injected ptbSubmissionSeam caps parallel Wave-0 dispatch to 3-unresolved breaker budget (3 lanes) while deferring remaining & #5 to later waves, and respects SUI_MEV_MAX_PARALLEL_LANES', async (t) => {
  const stateDir = makeTempDir(t, 'w68-armed-parallel-');
  const now = () => INITIAL_MS;
  const { entries } = buildFiveWaveOpportunities({ nowMs: now() });

  // Part A: SUI_MEV_MAX_PARALLEL_LANES=16 + armed 3-unresolved breaker cap -> dispatches min(16, 3 - 0) = 3 lanes in parallel!
  let currentInFlight = 0;
  let maxConcurrent = 0;
  const dispatched = [];

  const parallelSeam = {
    ready: true,
    reconcilePending: async () => ({ action: 'NONE', reason: 'NO_PENDING_SUBMISSION' }),
    submit: async (req) => {
      currentInFlight += 1;
      if (currentInFlight > maxConcurrent) maxConcurrent = currentInFlight;
      // Yield so all concurrent Wave-0 lanes overlap in flight.
      await new Promise((r) => setTimeout(r, 15));
      dispatched.push({
        laneIndex: req.laneIndex,
        waveIndex: req.waveIndex,
        opportunityId: req.opportunityId,
        gasCoinId: req.gasCoinId,
        gasPrice: req.gasPrice,
        sharedObjects: req.row.sharedObjects,
        lenderSource: req.optimization?.source,
        splitExecutionUsed: req.optimization?.splitExecutionUsed,
      });
      currentInFlight -= 1;
      return 'SUBMISSION_CONFIRMED';
    },
  };

  const keeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPTIMIZER_ENABLED: '1',
      SUI_MEV_MAX_PARALLEL_LANES: '16',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: stateDir,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000',
    }),
    rpc: makeMockRpc({ now }),
    candidates: async () => entries,
    gasPool: new SuiGasCoinPoolN16({ coins: makeGasCoins(16), env: { SUI_MEV_LIVE_ARMED: '0' } }),
    ptbSubmissionSeam: parallelSeam,
    haltFiles: [join(stateDir, 'HALT')],
    now,
  });

  const report = await keeper.tick();
  assert.equal(report.reason, 'SUBMISSION_CONFIRMED');
  assert.equal(report.liveBroadcastCapable, true);
  assert.equal(report.optimizerSummary.armedWaveLaneCap, MAX_CONSECUTIVE_UNRESOLVED);
  assert.equal(report.submitted, 3);
  assert.equal(dispatched.length, 3, 'armed wave-0 is strictly capped by 3-unresolved breaker budget');
  assert.equal(maxConcurrent, 3, 'all 3 armed Wave-1 opportunities execute concurrently in parallel');
  assert.equal(new Set(dispatched.map((d) => d.gasCoinId)).size, 3, '3 distinct owned gas coins used');
  assert.equal(dispatched.some((d) => d.opportunityId === 'opp_5_conflicts_opp1_pool'), false, 'conflicting #5 NOT dispatched in Wave 1');
  assert.equal(
    report.optimizerWaves.slice(1).some((w) => w.lanes.some((l) => l.id === 'opp_5_conflicts_opp1_pool')),
    true,
    'conflicting #5 deferred cleanly to a later wave',
  );
  assert.equal(report.scheduledBatches[0].dispatched, true);
  assert.equal(report.scheduledBatches[1].dispatched, false);

  // Verify zero mutable shared-object overlap across all 3 dispatched Wave-1 opportunities
  const seenShared = new Set();
  for (const d of dispatched) {
    for (const [sid, _ver, mut] of d.sharedObjects) {
      if (mut) {
        assert.equal(seenShared.has(sid), false, `shared object ${sid} must never overlap within Wave 1`);
        seenShared.add(sid);
      }
    }
  }

  // Part B: SUI_MEV_MAX_PARALLEL_LANES=2 caps Wave-1 dispatch to strictly 2 lanes!
  const capDir = makeTempDir(t, 'w68-armed-cap2-');
  const capDispatched = [];
  const capKeeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPTIMIZER_ENABLED: '1',
      SUI_MEV_MAX_PARALLEL_LANES: '2',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: capDir,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000',
    }),
    rpc: makeMockRpc({ now }),
    candidates: async () => entries,
    gasPool: new SuiGasCoinPoolN16({ coins: makeGasCoins(16), env: { SUI_MEV_LIVE_ARMED: '0' } }),
    ptbSubmissionSeam: {
      ready: true,
      reconcilePending: async () => ({ action: 'NONE', reason: 'NO_PENDING_SUBMISSION' }),
      submit: async (req) => { capDispatched.push(req); return 'SUBMISSION_CONFIRMED'; },
    },
    haltFiles: [join(capDir, 'HALT')],
    now,
  });

  const capReport = await capKeeper.tick();
  assert.equal(capReport.reason, 'SUBMISSION_CONFIRMED');
  assert.equal(capDispatched.length, 2, 'SUI_MEV_MAX_PARALLEL_LANES=2 strictly caps Wave-1 dispatch to 2 lanes');
  assert.equal(capReport.optimizerWaves[0].scheduledCount, 2);
  assert.ok(capReport.optimizerWaves.length >= 2, 'remaining lanes deferred into subsequent waves');
});

// =============================================================================
// 7. Congestion-Floor Refusal (`CONGESTION_FLOOR_UNMET`)
// =============================================================================

test('congestion-floor bidding raises affordable gas bid and fails closed with CONGESTION_FLOOR_UNMET when congestion exceeds cap', async (t) => {
  const now = () => INITIAL_MS;
  const { entries } = buildFiveWaveOpportunities({ nowMs: now() });

  // A. Unaffordable congestion floor (500_000 MIST/gas > 10x RGP=1000 & budget) -> fails closed with CONGESTION_FLOOR_UNMET & 0 dispatches!
  const blockedDir = makeTempDir(t, 'w68-congestion-blocked-');
  let blockedDispatches = 0;
  const blockedKeeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPTIMIZER_ENABLED: '1',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: blockedDir,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000',
      SUI_MEV_GAS_PRICE_MAX_MULTIPLE: '10',
      SUI_MEV_CONGESTION_FLOOR_MIST: '500000', // >> 10 * 100 = 1000 cap!
    }),
    rpc: makeMockRpc({ now, referenceGasPrice: '100' }),
    candidates: async () => entries,
    gasPool: new SuiGasCoinPoolN16({ coins: makeGasCoins(8), env: { SUI_MEV_LIVE_ARMED: '0' } }),
    ptbSubmissionSeam: {
      ready: true,
      reconcilePending: async () => ({ action: 'NONE', reason: 'NO_PENDING_SUBMISSION' }),
      submit: async () => { blockedDispatches += 1; return 'SUBMISSION_CONFIRMED'; },
    },
    haltFiles: [join(blockedDir, 'HALT')],
    now,
  });

  const blockedReport = await blockedKeeper.tick();
  assert.equal(blockedReport.reason, 'CONGESTION_FLOOR_UNMET');
  assert.equal(blockedDispatches, 0, 'zero dispatches when congestion floor exceeds profitable cap');
  assert.equal(blockedReport.optimizerWaves.length, 0);
  assert.equal(blockedReport.optimizerSummary.congestionRejectedCount, 5);

  // B. Affordable congestion floor (400 MIST/gas within 10x RGP=1000 and budget) -> lifts bid to >= 400 and dispatches!
  const okDir = makeTempDir(t, 'w68-congestion-ok-');
  const okPrices = [];
  const okKeeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPTIMIZER_ENABLED: '1',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: okDir,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000',
      SUI_MEV_GAS_BID_BPS: '100',
      SUI_MEV_GAS_PRICE_MAX_MULTIPLE: '10',
      SUI_MEV_CONGESTION_FLOOR_MIST: '400',
    }),
    rpc: makeMockRpc({ now, referenceGasPrice: '100' }),
    candidates: async () => entries,
    gasPool: new SuiGasCoinPoolN16({ coins: makeGasCoins(8), env: { SUI_MEV_LIVE_ARMED: '0' } }),
    ptbSubmissionSeam: {
      ready: true,
      reconcilePending: async () => ({ action: 'NONE', reason: 'NO_PENDING_SUBMISSION' }),
      submit: async (req) => { okPrices.push(req.gasPrice); return 'SUBMISSION_CONFIRMED'; },
    },
    haltFiles: [join(okDir, 'HALT')],
    now,
  });

  const okReport = await okKeeper.tick();
  assert.equal(okReport.reason, 'SUBMISSION_CONFIRMED');
  assert.equal(okPrices.length, 3);
  for (const p of okPrices) assert.ok(p >= 400n && p <= 1000n, `gas price ${p} clears 400 floor within 10x RGP cap`);
});

// =============================================================================
// 8. Quarantined Coins Excluded from `1.00 SUI` Spendable Reserve Floor
// =============================================================================

test('durable coin_quarantines.json excludes quarantined coins from 1.00 SUI spendable reserve floor and never schedules them', async (t) => {
  const now = () => INITIAL_MS;
  const { entries } = buildFiveWaveOpportunities({ nowMs: now() });
  const QUARANTINED_COIN = oid('f1');
  const SPENDABLE_LOW = oid('f2');

  // Case A: Quarantined coin holds 5.00 SUI, spendable coin holds 0.80 SUI -> total 5.80 SUI, spendable 0.80 SUI < 1.00 SUI floor!
  const lowDir = makeTempDir(t, 'w68-quarantine-low-');
  writeFileSync(join(lowDir, COIN_QUARANTINES_FILE), JSON.stringify({
    version: 1,
    quarantined: [{
      coinId: QUARANTINED_COIN,
      version: '700',
      expirationEpoch: '9',
      budgetMist: '50000000',
      txDigest: toBase58(Buffer.alloc(32, 9)),
      fingerprint: 'a'.repeat(64),
      accounted: false,
    }],
  }) + '\n');

  let lowDispatches = 0;
  const lowKeeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPTIMIZER_ENABLED: '1',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: lowDir,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000',
    }),
    rpc: makeMockRpc({ now, balanceMist: 5_800_000_000n }),
    candidates: async () => entries,
    gasPool: new SuiGasCoinPoolN16({
      coins: [
        { coinId: QUARANTINED_COIN, version: 700n, digest: toBase58(Buffer.alloc(32, 1)), balanceMist: 5_000_000_000n },
        { coinId: SPENDABLE_LOW, version: 701n, digest: toBase58(Buffer.alloc(32, 2)), balanceMist: 800_000_000n },
      ],
      env: { SUI_MEV_LIVE_ARMED: '0' },
    }),
    ptbSubmissionSeam: {
      ready: true,
      reconcilePending: async () => ({ action: 'NONE', reason: 'NO_PENDING_SUBMISSION' }),
      submit: async () => { lowDispatches += 1; return 'SUBMISSION_CONFIRMED'; },
    },
    haltFiles: [join(lowDir, 'HALT')],
    now,
  });

  const lowReport = await lowKeeper.tick();
  assert.equal(lowReport.reason, 'GAS_POOL_REJECTED');
  assert.equal(lowDispatches, 0, 'quarantined 5 SUI coin MUST NOT satisfy 1.00 SUI spendable reserve floor');
  assert.equal(lowReport.optimizerSummary.spendablePoolBalanceMist, 800_000_000n);
  assert.equal(lowReport.optimizerSummary.totalPoolBalanceMist, 5_800_000_000n);
  assert.equal(lowReport.optimizerSummary.minPoolReserveMist, SUI_MIN_POOL_GAS_RESERVE_MIST);
  assert.ok(lowReport.gasPoolRejected.includes('SUI_POOL_GAS_RESERVE_BELOW_1_SUI_FLOOR'));

  // Case B: Add 4 spendable coins (0.60 SUI each = 2.40 SUI spendable >= 1.00 SUI) -> dispatches ONLY spendable coins, NEVER QUARANTINED_COIN!
  const okDir = makeTempDir(t, 'w68-quarantine-ok-');
  writeFileSync(join(okDir, COIN_QUARANTINES_FILE), JSON.stringify({
    version: 1,
    quarantined: [{
      coinId: QUARANTINED_COIN,
      version: '700',
      expirationEpoch: '9',
      budgetMist: '50000000',
      txDigest: toBase58(Buffer.alloc(32, 9)),
      fingerprint: 'b'.repeat(64),
      accounted: false,
    }],
  }) + '\n');

  const usedCoins = [];
  const okKeeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPTIMIZER_ENABLED: '1',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: okDir,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000',
    }),
    rpc: makeMockRpc({ now, balanceMist: 7_400_000_000n }),
    candidates: async () => entries,
    gasPool: new SuiGasCoinPoolN16({
      coins: [
        { coinId: QUARANTINED_COIN, version: 700n, digest: toBase58(Buffer.alloc(32, 1)), balanceMist: 5_000_000_000n },
        ...makeGasCoins(4, 600_000_000n, 0xd0),
      ],
      env: { SUI_MEV_LIVE_ARMED: '0' },
    }),
    ptbSubmissionSeam: {
      ready: true,
      reconcilePending: async () => ({ action: 'NONE', reason: 'NO_PENDING_SUBMISSION' }),
      submit: async (req) => { usedCoins.push(req.gasCoinId); return 'SUBMISSION_CONFIRMED'; },
    },
    haltFiles: [join(okDir, 'HALT')],
    now,
  });

  const okReport = await okKeeper.tick();
  assert.equal(okReport.reason, 'SUBMISSION_CONFIRMED');
  assert.equal(usedCoins.length, 3);
  assert.equal(new Set(usedCoins).size, 3);
  assert.equal(usedCoins.includes(QUARANTINED_COIN), false, 'quarantined coin is NEVER leased or dispatched');
});

// =============================================================================
// 9. Breaker 3-Unresolved HALT & GLOBAL_HALT Stop All Waves
// =============================================================================

test('createSuiBreaker 3-unresolved HALT and GLOBAL_HALT stop ALL optimizer waves; resetBreakerTripState preserves coin_quarantines.json', async (t) => {
  const stateDir = makeTempDir(t, 'w68-breaker-halt-');
  const now = () => INITIAL_MS;
  const { entries } = buildFiveWaveOpportunities({ nowMs: now() });
  const breaker = createSuiBreaker({ stateDir });
  const coins = makeGasCoins(8);

  // Record 3 consecutive unresolved submissions -> trips breaker & writes local HALT latch + 3 coin quarantines!
  for (let i = 0; i < 3; i += 1) {
    breaker.recordSubmission(
      {
        fingerprint: String(i).repeat(64),
        txDigest: toBase58(Buffer.alloc(32, i + 10)),
        ptbId: `unresolved_${i}`,
        gasCoinId: coins[i].coinId,
        gasCoinVersion: coins[i].version.toString(),
        gasBudgetMist: '50000000',
        epoch: '9',
        timestampMs: INITIAL_MS + i,
      },
      'unresolved',
      0n,
      50_000_000n,
      INITIAL_MS + i,
    );
  }
  assert.equal(breaker.status(now()).blocked, true);

  let dispatched = [];
  const keeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPTIMIZER_ENABLED: '1',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: stateDir,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000',
    }),
    rpc: makeMockRpc({ now }),
    candidates: async () => entries,
    breaker,
    gasPool: new SuiGasCoinPoolN16({ coins, env: { SUI_MEV_LIVE_ARMED: '0' } }),
    ptbSubmissionSeam: {
      ready: true,
      reconcilePending: async () => ({ action: 'NONE', reason: 'NO_PENDING_SUBMISSION' }),
      submit: async (req) => { dispatched.push(req.gasCoinId); return 'SUBMISSION_CONFIRMED'; },
    },
    haltFiles: [join(stateDir, 'HALT'), join(stateDir, 'GLOBAL_HALT')],
    now,
  });

  // Breaker HALT stops ALL waves immediately!
  const haltedReport = await keeper.tick();
  assert.equal(haltedReport.reason, 'HALT');
  assert.equal(dispatched.length, 0, '3-unresolved HALT stops 100% of waves');

  // Operator calls resetBreakerTripState(): clears HALT/unresolved while preserving ALL 3 quarantined coins!
  const reset = resetBreakerTripState({ stateDir });
  assert.equal(reset.haltCleared, true);
  assert.equal(reset.activeQuarantines, 3);

  const resumedReport = await keeper.tick();
  assert.equal(resumedReport.reason, 'SUBMISSION_CONFIRMED');
  assert.equal(dispatched.length, 3);
  const quarantinedSet = new Set(coins.slice(0, 3).map((c) => c.coinId));
  for (const cid of dispatched) {
    assert.equal(quarantinedSet.has(cid), false, 'post-reset dispatch NEVER reuses any of the 3 quarantined coins');
  }

  // GLOBAL_HALT stops ALL waves immediately even after breaker reset!
  dispatched = [];
  writeFileSync(join(stateDir, 'GLOBAL_HALT'), 'GLOBAL_HALT: emergency stop\n');
  const globalHalted = await keeper.tick();
  assert.equal(globalHalted.reason, 'GLOBAL_HALT');
  assert.equal(dispatched.length, 0, 'GLOBAL_HALT stops 100% of waves');
});

// =============================================================================
// 10. Disarmed Default Posture, Config Validation & Live-Signer Compiled PTB Path
// =============================================================================

test('enforces 100% disarmed default, strict optimizer config bounds, and compiled PTB Wave-2 sim -> Wave-0 dispatch', async (t) => {
  assert.equal(LIVE_BROADCAST_CAPABLE, false);
  const defCfg = loadSuiConfig({});
  assert.equal(defCfg.liveArmed, false, 'SUI_MEV_LIVE_ARMED defaults to 0 (disarmed)');
  assert.equal(defCfg.optimizerEnabled, false, 'SUI_MEV_OPTIMIZER_ENABLED defaults to 0 (backwards compatible)');
  assert.equal(defCfg.maxParallelLanes, 16);

  // Invalid config values fail closed
  assert.throws(() => loadSuiConfig({ SUI_MEV_OPTIMIZER_ENABLED: 'true' }), /Invalid SUI_MEV_OPTIMIZER_ENABLED/);
  assert.throws(() => loadSuiConfig({ SUI_MEV_MAX_PARALLEL_LANES: '0' }), /Invalid max parallel lanes/);
  assert.throws(() => loadSuiConfig({ SUI_MEV_MAX_PARALLEL_LANES: '17' }), /Invalid max parallel lanes/);

  // Compiled LST PTB + optimizer route runs full Wave-2 simulateTransaction AND Wave-0 parallel dispatch!
  const stateDir = makeTempDir(t, 'w68-compiled-ptb-');
  const now = () => INITIAL_MS;
  const shared = (objectId) => ({ kind: 'shared', objectId, initialSharedVersion: '1', mutable: true });
  const makeCompiledEntry = (id, flashPool, swapPool, redeemPool) => ({
    kind: 'lst',
    id,
    checkpoint: '42',
    oracleMs: now(),
    plan: {
      minProfitUnits: '600000',
      protocol: 'haedal',
      dex: 'cetus',
      direction: 'discount',
      flash: { packageId: '0xa1', pool: shared(flashPool), baseType: SUI, quoteType: USDC, side: 'base', amount: '1000000000' },
      swap: { inputType: SUI, outputType: LST, calls: [{ target: '0xa2::pool::swap', args: ['$coin', shared(swapPool)] }] },
      conversion: { inputType: LST, outputType: SUI, calls: [{ target: '0xa3::stake::redeem', args: ['$coin', shared(redeemPool)] }] },
    },
    optimizer: {
      lenders: [
        { rawObject: makeDeepBookV3JsonRpc({ poolId: flashPool, baseVaultMist: 50n * SUI_UNIT }), source: 'DEEPBOOK_V3', side: 'base' },
      ],
      legs: [
        [{ rawObject: makeCetusPoolJsonRpc({ poolId: swapPool, sqrtPrice: scaledSqrtX64(104n, 100n), liquidity: 400n * SUI_UNIT }), venue: 'cetus', aToB: true }],
        [{ kind: 'linear', venue: 'haedal', poolId: redeemPool, rateNum: 100n, rateDen: 100n, feePpm: 0n }],
      ],
    },
  });

  // Verify buildDeepBookLstArbPtb works and keeper runs Wave-2 sim + Wave-0 disarmed telemetry
  const entryA = makeCompiledEntry('lst_a', oid('81'), oid('82'), oid('83'));
  const entryB = makeCompiledEntry('lst_b', oid('91'), oid('92'), oid('93'));
  assert.ok(buildDeepBookLstArbPtb({ ...entryA.plan, treasury: TREASURY }));

  const keeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '0',
      SUI_MEV_OPTIMIZER_ENABLED: '1',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: stateDir,
    }),
    rpc: makeMockRpc({ now, simProfit: 3_000_000n }),
    candidates: async () => [entryA, entryB],
    gasPool: new SuiGasCoinPoolN16({ coins: makeGasCoins(8), env: { SUI_MEV_LIVE_ARMED: '0' } }),
    now,
  });

  const rep = await keeper.tick();
  assert.equal(rep.reason, 'SCAN_COMPLETE');
  assert.equal(rep.simulated, 2, 'Wave-2 parallel simulateTransaction ran on both compiled PTBs');
  assert.equal(rep.optimizerWaves.length, 1);
  assert.equal(rep.optimizerWaves[0].scheduledCount, 2);
  assert.equal(rep.optimizerWaves[0].distinctGasCoinsUsed, 2);
  assert.equal(rep.submitted, 0);
});

// =============================================================================
// 11. P2-B End-to-End Decoder Disjointness + Built-In Armed Seam Fail-Closed
// =============================================================================

test('P2-B end-to-end decoded Cetus flash-swap disjointness & built-in armed seam refuses uncompiled optimizer routes', async (t) => {
  // Part A: Same Cetus mainnet object decoded as both CLMM leg & CETUS_FLASH_SWAP lender -> P2-B rejects reuse!
  const sharedCetusObj = makeCetusPoolJsonRpc({
    poolId: oid('ab'),
    sqrtPrice: scaledSqrtX64(105n, 100n),
    liquidity: 800n * SUI_UNIT,
    feeRate: 200n,
    coinA: 400n * SUI_UNIT,
  });
  const cetusLeg = decodeClmmPoolSnapshot(sharedCetusObj, { aToB: true });
  const cetusLender = decodeFlashloanLenderSnapshot(sharedCetusObj, { source: 'CETUS_FLASH_SWAP', side: 'a' });
  const bucketLender = decodeFlashloanLenderSnapshot(
    makeReserveLenderJsonRpc({
      poolId: oid('ac'),
      protocolType: `0xce7ff77a83ea0cb6fd39bd8748e2ec89a3f41e8efdc3f4eb123e0ca37b184db2::buck::BucketProtocol<${SUI}>`,
      liquidity: 400n * SUI_UNIT,
      feeFields: { fee_bps: '5' },
    }),
    { source: 'BUCKET' },
  );
  const opt = optimizeSuiFlashloan({
    lenders: [cetusLender, bucketLender],
    legs: [[cetusLeg], [{ kind: 'linear', venue: 'haedal', poolId: oid('ad'), rateNum: 100n, rateDen: 100n, feePpm: 0n }]],
    gasCostMist: 200_000n,
  });
  assert.equal(opt.ok, true);
  assert.equal(opt.best.source, 'BUCKET', 'Bucket wins when decoded CETUS_FLASH_SWAP poolId collides with route leg');
  assert.equal(
    opt.rejectedLenders.find((r) => r.source === 'CETUS_FLASH_SWAP')?.reason,
    'FLASH_SWAP_POOL_REUSED_IN_ROUTE',
  );

  // Part B: Armed keeper WITHOUT injected ptbSubmissionSeam refuses optimizer-native route lacking compiled PTB bytes!
  const stateDir = makeTempDir(t, 'w68-builtin-seam-failclosed-');
  const now = () => INITIAL_MS;
  const { entries } = buildFiveWaveOpportunities({ nowMs: now() });
  let signerCalls = 0;
  const builtInKeeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPTIMIZER_ENABLED: '1',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: stateDir,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000',
    }),
    rpc: makeMockRpc({ now }),
    candidates: async () => [entries[0]],
    gasPool: new SuiGasCoinPoolN16({ coins: makeGasCoins(4), env: { SUI_MEV_LIVE_ARMED: '0' } }),
    signer: async () => { signerCalls += 1; return { status: 'success' }; },
    verifyTreasury: async () => true,
    haltFiles: [join(stateDir, 'HALT')],
    now,
  });
  const rep = await builtInKeeper.tick();
  assert.equal(rep.reason, 'PTB_BYTES_REQUIRED');
  assert.equal(signerCalls, 0, 'built-in armed seam never signs without compiled & simulated PTB bytes');
  assert.equal(rep.submitted, 0);
});

// =============================================================================
// Shared Helper for Real-Seam Compiled LST + Optimizer Candidates (P0-1, P1-2, P1-3, P2-6, P2-7, P2-9)
// =============================================================================

function makeRealSeamCompiledEntry({
  id,
  nowMs,
  checkpoint = '42',
  flashPool,
  swapPool,
  redeemPool,
  minProfitUnits = '55000000', // >= minNetProfitMist (1) + maxGasBudgetMist (50_000_000)
  edgeNum = 104n,
} = {}) {
  const shared = (objectId) => ({ kind: 'shared', objectId, initialSharedVersion: '1', mutable: true });
  return {
    kind: 'lst',
    id,
    checkpoint,
    oracleMs: nowMs,
    plan: {
      minProfitUnits,
      protocol: 'haedal',
      dex: 'cetus',
      direction: 'discount',
      flash: { packageId: '0xa1', pool: shared(flashPool), baseType: SUI, quoteType: USDC, side: 'base', amount: '1000000000' },
      swap: { inputType: SUI, outputType: LST, calls: [{ target: '0xa2::pool::swap', args: ['$coin', shared(swapPool)] }] },
      conversion: { inputType: LST, outputType: SUI, calls: [{ target: '0xa3::stake::redeem', args: ['$coin', shared(redeemPool)] }] },
    },
    optimizer: {
      lenders: [
        { rawObject: makeDeepBookV3JsonRpc({ poolId: flashPool, baseVaultMist: 50n * SUI_UNIT }), source: 'DEEPBOOK_V3', side: 'base' },
      ],
      legs: [
        [{ rawObject: makeCetusPoolJsonRpc({ poolId: swapPool, sqrtPrice: scaledSqrtX64(edgeNum, 100n), liquidity: 400n * SUI_UNIT }), venue: 'cetus', aToB: true }],
        [{ kind: 'linear', venue: 'haedal', poolId: redeemPool, rateNum: 100n, rateDen: 100n, feePpm: 0n }],
      ],
    },
  };
}

// =============================================================================
// 12. P2-9: Real `createPtbSubmissionSeam` N=3 Concurrent Wave-0 Dispatch
// =============================================================================

test('P2-9 real createPtbSubmissionSeam executes N=3 Wave-0 lanes concurrently with 3 simultaneous gas-coin leases and clean release', async (t) => {
  const stateDir = makeTempDir(t, 'w68-real-seam-n3-');
  const now = () => INITIAL_MS;
  const gasPool = new SuiGasCoinPoolN16({ coins: makeGasCoins(6, 2_000_000_000n, 0x50), env: { SUI_MEV_LIVE_ARMED: '0' } });

  const entries = [
    makeRealSeamCompiledEntry({ id: 'real_lane_0', nowMs: now(), flashPool: oid('61'), swapPool: oid('62'), redeemPool: oid('63'), edgeNum: 105n }),
    makeRealSeamCompiledEntry({ id: 'real_lane_1', nowMs: now(), flashPool: oid('64'), swapPool: oid('65'), redeemPool: oid('66'), edgeNum: 104n }),
    makeRealSeamCompiledEntry({ id: 'real_lane_2', nowMs: now(), flashPool: oid('67'), swapPool: oid('68'), redeemPool: oid('69'), edgeNum: 103n }),
  ];

  let inFlight = 0;
  let maxConcurrent = 0;
  let maxSimultaneousLeases = 0;
  const signedByCoin = new Map();

  const keeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPTIMIZER_ENABLED: '1',
      SUI_MEV_MAX_PARALLEL_LANES: '16',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: stateDir,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000',
      SUI_MEV_MIN_NET_PROFIT_MIST: '1',
    }),
    rpc: makeMockRpc({ now, simProfit: 60_000_000n }),
    candidates: async () => entries,
    gasPool,
    verifyTreasury: async () => true,
    signer: async (request) => {
      inFlight += 1;
      if (inFlight > maxConcurrent) maxConcurrent = inFlight;
      const leasesNow = gasPool.activeLeaseCount();
      if (leasesNow > maxSimultaneousLeases) maxSimultaneousLeases = leasesNow;
      assert.ok(request.gasPayment?.coinId, 'real seam passes leased gasPayment coin');
      signedByCoin.set(request.gasPayment.coinId, request);
      await new Promise((r) => setTimeout(r, 25));
      inFlight -= 1;
      return {
        status: 'success',
        digest: toBase58(Buffer.alloc(32, 0x30 + signedByCoin.size)),
        gasUsed: { computationCost: '100000', storageCost: '20000', storageRebate: '10000' },
      };
    },
    haltFiles: [join(stateDir, 'HALT')],
    now,
  });

  const report = await keeper.tick();
  assert.equal(report.reason, 'SUBMISSION_CONFIRMED');
  assert.equal(report.submitted, 3);
  assert.equal(report.profitable, 3);
  assert.equal(maxConcurrent, 3, 'all 3 real createPtbSubmissionSeam lanes overlapped concurrently');
  assert.equal(maxSimultaneousLeases, 3, '3 distinct gas coins were actively leased simultaneously');
  assert.equal(signedByCoin.size, 3, 'signer received 3 distinct leased gas coins');
  assert.equal(gasPool.activeLeaseCount(), 0, 'all 3 gas-coin leases released cleanly');

  // Every reported dispatch & batch lane matches an actually signed gas coin!
  const reportedCoins = report.waveDispatches.map((d) => d.gasCoinId);
  assert.equal(new Set(reportedCoins).size, 3);
  for (const cid of reportedCoins) {
    assert.equal(signedByCoin.has(cid), true, `reported gasCoinId ${cid} matches actual leased coin`);
  }
  assert.equal(existsSync(join(stateDir, 'submission_pending')), false);
  assert.equal(existsSync(join(stateDir, 'submission_pending.lane_1')), false);
  assert.equal(existsSync(join(stateDir, 'submission_pending.lane_2')), false);
});

// =============================================================================
// 13. P0-1: Crash on `submission_pending.lane_2` + Restart with `SUI_MEV_OPTIMIZER_ENABLED=0`
// =============================================================================

test('P0-1 crash leaving submission_pending.lane_2 is reconciled and quarantined after restart with SUI_MEV_OPTIMIZER_ENABLED=0 (zero gas-coin equivocation)', async (t) => {
  const stateDir = makeTempDir(t, 'w68-p0-crash-toggle-');
  let clockMs = INITIAL_MS;
  const now = () => clockMs;
  const coins = makeGasCoins(5, 2_000_000_000n, 0x70);

  const entries = [
    makeRealSeamCompiledEntry({ id: 'crash_l0', nowMs: now(), flashPool: oid('81'), swapPool: oid('82'), redeemPool: oid('83'), edgeNum: 105n }),
    makeRealSeamCompiledEntry({ id: 'crash_l1', nowMs: now(), flashPool: oid('84'), swapPool: oid('85'), redeemPool: oid('86'), edgeNum: 104n }),
    makeRealSeamCompiledEntry({ id: 'crash_l2', nowMs: now(), flashPool: oid('87'), swapPool: oid('88'), redeemPool: oid('89'), edgeNum: 103n }),
  ];

  // Process 1 (SUI_MEV_OPTIMIZER_ENABLED=1): lanes 0 & 1 settle cleanly, lane 2 crashes mid-broadcast!
  let callIndex = 0;
  const keeper1 = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPTIMIZER_ENABLED: '1',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: stateDir,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000',
      SUI_MEV_MIN_NET_PROFIT_MIST: '1',
    }),
    rpc: makeMockRpc({ now, simProfit: 60_000_000n }),
    candidates: async () => entries,
    gasPool: new SuiGasCoinPoolN16({ coins, env: { SUI_MEV_LIVE_ARMED: '0' } }),
    verifyTreasury: async () => true,
    signer: async (request) => {
      const idx = callIndex;
      callIndex += 1;
      if (idx === 2) {
        throw new Error('simulated transport drop on lane 2');
      }
      return {
        status: 'success',
        digest: toBase58(Buffer.alloc(32, 0x40 + idx)),
        gasUsed: { computationCost: '100000', storageCost: '20000', storageRebate: '10000' },
      };
    },
    haltFiles: [join(stateDir, 'HALT')],
    now,
  });

  const crashReport = await keeper1.tick();
  assert.equal(crashReport.reason, 'SUBMISSION_RECONCILIATION_REQUIRED');
  assert.equal(existsSync(join(stateDir, 'submission_pending')), false, 'lane 0 settled and unlinked');
  assert.equal(existsSync(join(stateDir, 'submission_pending.lane_1')), false, 'lane 1 settled and unlinked');
  assert.equal(existsSync(join(stateDir, 'submission_pending.lane_2')), true, 'lane 2 pending journal persisted on crash');

  const lane2Pending = JSON.parse(readFileSync(join(stateDir, 'submission_pending.lane_2'), 'utf8'));
  const crashedCoinId = lane2Pending.gasCoinId;
  assert.ok(crashedCoinId, 'lane 2 pending journal captured leased gasCoinId');

  // Process 2 restarts on the SAME stateDir with SUI_MEV_OPTIMIZER_ENABLED=0 and a fresh gas pool containing crashedCoinId!
  const restartSignedCoins = [];
  const keeper2 = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPTIMIZER_ENABLED: '0',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: stateDir,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000',
      SUI_MEV_MIN_NET_PROFIT_MIST: '1',
    }),
    rpc: makeMockRpc({ now, simProfit: 60_000_000n }),
    candidates: async () => [
      makeRealSeamCompiledEntry({ id: 'classic_after_restart', nowMs: now(), flashPool: oid('91'), swapPool: oid('92'), redeemPool: oid('93') }),
    ],
    gasPool: new SuiGasCoinPoolN16({ coins, env: { SUI_MEV_LIVE_ARMED: '0' } }),
    verifyTreasury: async () => true,
    signer: {
      ready: true,
      reconcilePending: async () => ({ status: 'unknown' }),
      signAndExecute: async (request) => {
        restartSignedCoins.push(request.gasPayment.coinId);
        return {
          status: 'success',
          digest: toBase58(Buffer.alloc(32, 0x55)),
          gasUsed: { computationCost: '100000', storageCost: '20000', storageRebate: '10000' },
        };
      },
    },
    haltFiles: [join(stateDir, 'HALT')],
    now,
  });

  // Step A: Inside reconciliation grace window -> MUST refuse ALL submissions even with SUI_MEV_OPTIMIZER_ENABLED=0!
  clockMs += 10_000;
  const blockedTick = await keeper2.tick();
  assert.equal(blockedTick.reason, 'SUBMISSION_RECONCILIATION_REQUIRED');
  assert.equal(blockedTick.pendingReconciliation?.action, 'KEEP');
  assert.equal(restartSignedCoins.length, 0, 'zero broadcasts while lane_2 journal awaits grace');
  assert.equal(existsSync(join(stateDir, 'submission_pending.lane_2')), true);

  // Step B: Past grace window -> reconciles lane_2, durably quarantines crashedCoinId, and NEVER reuses it!
  clockMs += 130_000;
  const recoveredTick = await keeper2.tick();
  assert.equal(recoveredTick.pendingReconciliation?.action, 'CLEARED');
  assert.equal(recoveredTick.pendingReconciliation?.reason, 'RECONCILED_EXPIRED_QUARANTINED');
  assert.equal(existsSync(join(stateDir, 'submission_pending.lane_2')), false, 'lane_2 journal cleared after quarantine');

  const qLedger = JSON.parse(readFileSync(join(stateDir, COIN_QUARANTINES_FILE), 'utf8'));
  assert.equal(
    qLedger.quarantined.some((q) => q.coinId === crashedCoinId),
    true,
    'crashed lane_2 gas coin durably written to coin_quarantines.json',
  );
  assert.equal(recoveredTick.reason, 'SUBMISSION_CONFIRMED');
  assert.equal(restartSignedCoins.length, 1);
  assert.notEqual(restartSignedCoins[0], crashedCoinId, 'post-restart dispatch NEVER equivocates crashed lane_2 gas coin');
});

// =============================================================================
// 14. P1-2: Armed 3-Unresolved Concurrency Cap + Numeric Lane Order + Confirmed Never Erases Unresolved
// =============================================================================

test('P1-2 enforces dynamic armed breaker cap, numeric lane_1..lane_10 reconciliation order, and confirmed sibling never erasing unresolved outcomes', async (t) => {
  // Part A: Dynamic armed concurrency cap shrinks strictly with breaker.unresolved (0->3, 1->2, 2->1)
  const capDir = makeTempDir(t, 'w68-p1-2-cap-');
  let capClock = INITIAL_MS;
  const capNow = () => capClock;
  const breaker = createSuiBreaker({ stateDir: capDir });
  const coins = makeGasCoins(10, 2_000_000_000n, 0x80);
  const fourCompiled = [
    makeRealSeamCompiledEntry({ id: 'cap_0', nowMs: capNow(), flashPool: oid('11'), swapPool: oid('12'), redeemPool: oid('13'), edgeNum: 105n }),
    makeRealSeamCompiledEntry({ id: 'cap_1', nowMs: capNow(), flashPool: oid('14'), swapPool: oid('15'), redeemPool: oid('16'), edgeNum: 104n }),
    makeRealSeamCompiledEntry({ id: 'cap_2', nowMs: capNow(), flashPool: oid('17'), swapPool: oid('18'), redeemPool: oid('19'), edgeNum: 103n }),
    makeRealSeamCompiledEntry({ id: 'cap_3', nowMs: capNow(), flashPool: oid('1a'), swapPool: oid('1b'), redeemPool: oid('1c'), edgeNum: 102n }),
  ];

  const capKeeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPTIMIZER_ENABLED: '1',
      SUI_MEV_MAX_PARALLEL_LANES: '16',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: capDir,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000',
      SUI_MEV_MIN_NET_PROFIT_MIST: '1',
    }),
    rpc: makeMockRpc({ now: capNow, simProfit: 60_000_000n }),
    candidates: async () => fourCompiled.map((e) => ({ ...e, oracleMs: capNow() })),
    breaker,
    gasPool: new SuiGasCoinPoolN16({ coins, env: { SUI_MEV_LIVE_ARMED: '0' } }),
    verifyTreasury: async () => true,
    signer: async () => ({
      status: 'success',
      digest: toBase58(Buffer.alloc(32, 0x61)),
      gasUsed: { computationCost: '100000', storageCost: '20000', storageRebate: '10000' },
    }),
    haltFiles: [join(capDir, 'HALT')],
    now: capNow,
  });

  // unresolved=0 -> cap=3
  const r0 = await capKeeper.tick();
  assert.equal(r0.optimizerSummary.armedWaveLaneCap, 3);
  assert.equal(r0.submitted, 3);

  // Record 1 unresolved -> cap=2 (and clean 2-lane confirmation resets unresolved back to 0!)
  breaker.recordSubmission(
    { fingerprint: '1'.repeat(64), txDigest: toBase58(Buffer.alloc(32, 1)), ptbId: 'u1', gasCoinId: coins[9].coinId, gasCoinVersion: '709', gasBudgetMist: '50000000', epoch: '9', timestampMs: capClock },
    'unresolved',
    0n,
    50_000_000n,
    capClock,
  );
  assert.equal(breaker.status(capNow()).unresolved, 1);
  const r1 = await capKeeper.tick();
  assert.equal(r1.optimizerSummary.armedWaveLaneCap, 2);
  assert.equal(r1.submitted, 2);
  assert.equal(breaker.status(capNow()).unresolved, 0, 'clean multi-lane wave resets unresolved to 0');

  // Record 2 unresolved -> cap=1
  capClock += 5;
  breaker.recordSubmission(
    { fingerprint: '2'.repeat(64), txDigest: toBase58(Buffer.alloc(32, 2)), ptbId: 'u2', gasCoinId: coins[8].coinId, gasCoinVersion: '708', gasBudgetMist: '50000000', epoch: '9', timestampMs: capClock - 2 },
    'unresolved',
    0n,
    50_000_000n,
    capClock - 2,
  );
  breaker.recordSubmission(
    { fingerprint: '3'.repeat(64), txDigest: toBase58(Buffer.alloc(32, 3)), ptbId: 'u3', gasCoinId: coins[7].coinId, gasCoinVersion: '707', gasBudgetMist: '50000000', epoch: '9', timestampMs: capClock - 1 },
    'unresolved',
    0n,
    50_000_000n,
    capClock - 1,
  );
  assert.equal(breaker.status(capNow()).unresolved, 2);
  const r2 = await capKeeper.tick();
  assert.equal(r2.optimizerSummary.armedWaveLaneCap, 1);
  assert.equal(r2.submitted, 1);
  assert.equal(breaker.status(capNow()).unresolved, 0, 'clean single-lane confirmation resets unresolved to 0');

  // Part B: Numeric lane reconciliation order (`submission_pending`, `lane_1`, `lane_2`, `lane_10` — NOT lexicographical!)
  const orderDir = makeTempDir(t, 'w68-p1-2-order-');
  const orderNow = () => INITIAL_MS + 200_000;
  const plantPending = (dir, filename, ptbId, coinId, fpChar, tsMs = INITIAL_MS) => {
    writeFileSync(join(dir, filename), JSON.stringify({
      schema: 'apex.sui_mev_bot.presend_journal.v1',
      phase: 'EXTERNAL_HANDOFF',
      fingerprint: fpChar.repeat(64),
      txDigest: toBase58(Buffer.alloc(32, fpChar.charCodeAt(0))),
      ptbId,
      gasCoinId: coinId,
      gasCoinVersion: '700',
      gasBudgetMist: '50000000',
      timestampMs: tsMs,
      expiresAtMs: tsMs + 1_000,
      epoch: '9',
    }) + '\n');
  };

  plantPending(orderDir, 'submission_pending', 'lane_0', oid('a0'), 'a');
  plantPending(orderDir, 'submission_pending.lane_10', 'lane_10', oid('aa'), 'b');
  plantPending(orderDir, 'submission_pending.lane_2', 'lane_2', oid('a2'), 'c');
  plantPending(orderDir, 'submission_pending.lane_1', 'lane_1', oid('a1'), 'd');

  const reconciledOrder = [];
  const orderKeeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '0',
      SUI_MEV_OPTIMIZER_ENABLED: '0', // Also proves P0-1 numeric scan with optimizer OFF!
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: orderDir,
    }),
    rpc: makeMockRpc({ now: orderNow }),
    candidates: async () => [],
    signer: {
      ready: false,
      reconcilePending: async (_fp, p) => {
        reconciledOrder.push(p.ptbId);
        return { status: 'success', gasUsed: { computationCost: '100000', storageCost: '0', storageRebate: '0' } };
      },
    },
    now: orderNow,
  });
  await orderKeeper.tick();
  assert.deepEqual(reconciledOrder, ['lane_0', 'lane_1', 'lane_2', 'lane_10'], 'strict numeric lane order');

  // Part C: Prior unresolved=1 + crashed wave (lane 0 confirms, lane 1 & lane 2 expire unresolved) -> trips HALT at 3!
  const haltDir = makeTempDir(t, 'w68-p1-2-preserve-');
  const haltNow = () => INITIAL_MS + 200_000;
  const haltBreaker = createSuiBreaker({ stateDir: haltDir });
  haltBreaker.recordSubmission(
    { fingerprint: 'e'.repeat(64), txDigest: toBase58(Buffer.alloc(32, 0xe0)), ptbId: 'prior_u', gasCoinId: oid('e0'), gasCoinVersion: '700', gasBudgetMist: '50000000', epoch: '9', timestampMs: INITIAL_MS - 1_000 },
    'unresolved',
    0n,
    50_000_000n,
    INITIAL_MS - 1_000,
  );
  assert.equal(haltBreaker.status(haltNow()).unresolved, 1);

  plantPending(haltDir, 'submission_pending', 'wave_l0', oid('e1'), '1');
  plantPending(haltDir, 'submission_pending.lane_1', 'wave_l1', oid('e2'), '2');
  plantPending(haltDir, 'submission_pending.lane_2', 'wave_l2', oid('e3'), '3');

  let haltSignerCalls = 0;
  const haltKeeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPTIMIZER_ENABLED: '1',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: haltDir,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000',
    }),
    rpc: makeMockRpc({ now: haltNow, simProfit: 60_000_000n }),
    candidates: async () => [makeRealSeamCompiledEntry({ id: 'after_halt', nowMs: haltNow(), flashPool: oid('91'), swapPool: oid('92'), redeemPool: oid('93') })],
    breaker: haltBreaker,
    gasPool: new SuiGasCoinPoolN16({ coins: makeGasCoins(4, 2_000_000_000n, 0xb0), env: { SUI_MEV_LIVE_ARMED: '0' } }),
    verifyTreasury: async () => true,
    signer: {
      ready: true,
      reconcilePending: async (_fp, p) => {
        if (p.ptbId === 'wave_l0') {
          return { status: 'success', gasUsed: { computationCost: '100000', storageCost: '0', storageRebate: '0' } };
        }
        return { status: 'unknown' };
      },
      signAndExecute: async () => { haltSignerCalls += 1; return { status: 'success' }; },
    },
    haltFiles: [join(haltDir, 'HALT')],
    now: haltNow,
  });

  const haltReport = await haltKeeper.tick();
  const persistedBreaker = JSON.parse(readFileSync(join(haltDir, BREAKER_STATE_FILE), 'utf8'));
  assert.equal(persistedBreaker.unresolved, 3, 'lane 0 confirmation MUST NOT erase priorUnresolved before lanes 1 & 2 expire');
  assert.equal(persistedBreaker.tripped, true, 'breaker durably tripped at 3 unresolved');
  assert.equal(persistedBreaker.haltReason, 'three consecutive unresolved submissions');
  assert.equal(haltBreaker.status(haltNow()).blocked, true);
  assert.equal(haltBreaker.status(haltNow()).reason, 'HALT');
  assert.equal(existsSync(join(haltDir, 'HALT')), true, 'HALT file durably written at 3 unresolved');
  assert.equal(haltReport.reason, 'HALT');
  assert.equal(haltSignerCalls, 0);
  const qAfterHalt = JSON.parse(readFileSync(join(haltDir, COIN_QUARANTINES_FILE), 'utf8')).quarantined.map((q) => q.coinId);
  assert.equal(qAfterHalt.includes(oid('e2')), true, 'lane 1 unresolved coin quarantined');
  assert.equal(qAfterHalt.includes(oid('e3')), true, 'lane 2 unresolved coin quarantined');

  // Part D: Staggered cross-tick expiry (lane 0 expires on tick 1 while lane 1 is still KEEP; lane 1 confirms on tick 2 -> unresolved stays 1!)
  const stagDir = makeTempDir(t, 'w68-p1-2-stagger-');
  let stagClock = INITIAL_MS + 121_050;
  const stagNow = () => stagClock;
  const stagBreaker = createSuiBreaker({ stateDir: stagDir });
  plantPending(stagDir, 'submission_pending', 'stag_l0', oid('d1'), '4', INITIAL_MS);
  plantPending(stagDir, 'submission_pending.lane_1', 'stag_l1', oid('d2'), '5', INITIAL_MS + 5_000);

  let lane1Confirmed = false;
  const stagKeeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '0',
      SUI_MEV_OPTIMIZER_ENABLED: '1',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: stagDir,
    }),
    rpc: makeMockRpc({ now: stagNow }),
    candidates: async () => [],
    breaker: stagBreaker,
    signer: {
      ready: false,
      reconcilePending: async (_fp, p) => {
        if (p.ptbId === 'stag_l1' && lane1Confirmed) {
          return { status: 'success', gasUsed: { computationCost: '100000', storageCost: '0', storageRebate: '0' } };
        }
        return { status: 'unknown' };
      },
    },
    now: stagNow,
  });

  // Tick 1: stag_l0 expires (unresolved -> 1), stag_l1 is still KEEP (only 116s old)
  const stag1 = await stagKeeper.tick();
  assert.equal(stag1.pendingReconciliation?.action, 'KEEP');
  assert.equal(stagBreaker.status(stagNow()).unresolved, 1);
  assert.equal(existsSync(join(stagDir, 'submission_pending')), false);
  assert.equal(existsSync(join(stagDir, 'submission_pending.lane_1')), true);

  // Tick 2: stag_l1 confirms -> MUST NOT erase stag_l0's unresolved outcome from the same wave!
  stagClock += 1_000;
  lane1Confirmed = true;
  const stag2 = await stagKeeper.tick();
  assert.equal(stag2.pendingReconciliation?.action, 'CLEARED');
  assert.equal(stagBreaker.status(stagNow()).unresolved, 1, 'late sibling confirmation never wipes unresolved from same wave');
});

// =============================================================================
// 15. P1-3: Untrusted Prebuilt `entry.bytes` Tampering & Spoofed `entry.ptb` Refusal
// =============================================================================

test('P1-3 refuses tampered prebuilt entry.bytes, spoofed minProfitUnits, and mismatched treasury fail-closed', async (t) => {
  const now = () => INITIAL_MS;
  const validEntrySpec = makeRealSeamCompiledEntry({
    id: 'prebuilt_valid',
    nowMs: now(),
    flashPool: oid('41'),
    swapPool: oid('42'),
    redeemPool: oid('43'),
  });
  const validPtb = buildDeepBookLstArbPtb({ ...validEntrySpec.plan, treasury: TREASURY });
  const validBytes = encodePtb(validPtb);

  // Build attacker PTB draining to attacker treasury (valid BCS bytes, different from validPtb!)
  const attackerPtb = buildDeepBookLstArbPtb({ ...validEntrySpec.plan, treasury: oid('99') });
  const attackerBytes = encodePtb(attackerPtb);
  assert.notEqual(attackerBytes, validBytes);

  // Build PTB whose `minProfitUnits` metadata is spoofed higher than on-chain SplitCoins floor!
  const spoofedFloorPtb = structuredClone(validPtb);
  spoofedFloorPtb.minProfitUnits = 999_999_999n;
  const spoofedFloorBytes = encodePtb(spoofedFloorPtb);

  const runSingle = async (candidateEntry) => {
    const dir = makeTempDir(t, 'w68-p1-3-');
    let signerCalls = 0;
    const keeper = createSuiKeeper({
      config: loadSuiConfig({
        SUI_MEV_LIVE_ARMED: '1',
        SUI_MEV_OPTIMIZER_ENABLED: '1',
        SUI_MEV_OPERATOR: OPERATOR,
        SUI_MEV_TREASURY: TREASURY,
        SUI_MEV_STATE_DIR: dir,
        SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000',
        SUI_MEV_MIN_NET_PROFIT_MIST: '1',
      }),
      rpc: makeMockRpc({ now, simProfit: 60_000_000n }),
      candidates: async () => [candidateEntry],
      gasPool: new SuiGasCoinPoolN16({ coins: makeGasCoins(4), env: { SUI_MEV_LIVE_ARMED: '0' } }),
      verifyTreasury: async () => true,
      signer: async () => {
        signerCalls += 1;
        return {
          status: 'success',
          digest: toBase58(Buffer.alloc(32, 0x77)),
          gasUsed: { computationCost: '100000', storageCost: '20000', storageRebate: '10000' },
        };
      },
      haltFiles: [join(dir, 'HALT')],
      now,
    });
    const report = await keeper.tick();
    return { report, signerCalls };
  };

  // Case 1: Tampered `entry.bytes` != `encodePtb(entry.ptb)` -> refused with PTB_BYTES_MISMATCH!
  const tamperedRes = await runSingle({
    kind: 'optimizer',
    id: 'tampered_bytes',
    checkpoint: '42',
    oracleMs: now(),
    optimizer: validEntrySpec.optimizer,
    ptb: validPtb,
    bytes: attackerBytes,
  });
  assert.equal(tamperedRes.signerCalls, 0);
  assert.equal(tamperedRes.report.submitted, 0);
  assert.equal(tamperedRes.report.optimizerSummary.rejections[0]?.reason, 'PTB_BYTES_MISMATCH');

  // Case 2: Spoofed `ptb.minProfitUnits` != on-chain SplitCoins floor -> refused with PTB_PROFIT_FLOOR_MISMATCH!
  const spoofedFloorRes = await runSingle({
    kind: 'optimizer',
    id: 'spoofed_floor',
    checkpoint: '42',
    oracleMs: now(),
    optimizer: validEntrySpec.optimizer,
    ptb: spoofedFloorPtb,
    bytes: spoofedFloorBytes,
  });
  assert.equal(spoofedFloorRes.signerCalls, 0);
  assert.equal(spoofedFloorRes.report.submitted, 0);
  assert.equal(spoofedFloorRes.report.optimizerSummary.rejections[0]?.reason, 'PTB_PROFIT_FLOOR_MISMATCH');

  // Case 3: Spoofed treasury -> refused with PTB_TREASURY_MISMATCH!
  const wrongTreasuryRes = await runSingle({
    kind: 'optimizer',
    id: 'wrong_treasury',
    checkpoint: '42',
    oracleMs: now(),
    optimizer: validEntrySpec.optimizer,
    ptb: attackerPtb,
    bytes: attackerBytes,
  });
  assert.equal(wrongTreasuryRes.signerCalls, 0);
  assert.equal(wrongTreasuryRes.report.submitted, 0);
  assert.equal(wrongTreasuryRes.report.optimizerSummary.rejections[0]?.reason, 'PTB_TREASURY_MISMATCH');

  // Case 4: Valid deterministic prebuilt PTB + exact canonical bytes -> passes parity and confirms!
  const validRes = await runSingle({
    kind: 'optimizer',
    id: 'valid_prebuilt',
    checkpoint: '42',
    oracleMs: now(),
    optimizer: validEntrySpec.optimizer,
    ptb: validPtb,
    bytes: validBytes,
  });
  assert.equal(validRes.signerCalls, 1);
  assert.equal(validRes.report.reason, 'SUBMISSION_CONFIRMED');
  assert.equal(validRes.report.submitted, 1);

  // Case 5: `entry.buildPtb` returning tampered bytes mismatched from its returned `ptb` -> refused fail-closed!
  const badBuilderRes = await runSingle({
    kind: 'optimizer',
    id: 'bad_builder_bytes',
    checkpoint: '42',
    oracleMs: now(),
    optimizer: validEntrySpec.optimizer,
    buildPtb: () => ({ ptb: validPtb, bytes: attackerBytes }),
  });
  assert.equal(badBuilderRes.signerCalls, 0);
  assert.equal(badBuilderRes.report.submitted, 0);
  assert.equal(badBuilderRes.report.optimizerSummary.rejections[0]?.reason, 'PTB_BYTES_MISMATCH');

  // Case 6: `SUI_MEV_ALLOWED_PACKAGES` enforced via `verifySignablePtb` on prebuilt PTBs!
  const pkgDir = makeTempDir(t, 'w68-p1-3-pkg-');
  let pkgSignerCalls = 0;
  const pkgKeeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPTIMIZER_ENABLED: '1',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: pkgDir,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000',
      SUI_MEV_MIN_NET_PROFIT_MIST: '1',
      SUI_MEV_ALLOWED_PACKAGES: oid('f9'), // does NOT include 0xa1/0xa2/0xa3!
    }),
    rpc: makeMockRpc({ now, simProfit: 60_000_000n }),
    candidates: async () => [{
      kind: 'optimizer',
      id: 'disallowed_pkg_prebuilt',
      checkpoint: '42',
      oracleMs: now(),
      optimizer: validEntrySpec.optimizer,
      ptb: validPtb,
      bytes: validBytes,
    }],
    gasPool: new SuiGasCoinPoolN16({ coins: makeGasCoins(4), env: { SUI_MEV_LIVE_ARMED: '0' } }),
    verifyTreasury: async () => true,
    signer: async () => { pkgSignerCalls += 1; return { status: 'success' }; },
    haltFiles: [join(pkgDir, 'HALT')],
    now,
  });
  const pkgReport = await pkgKeeper.tick();
  assert.equal(pkgSignerCalls, 0);
  assert.equal(pkgReport.submitted, 0);
  assert.match(pkgReport.optimizerSummary.rejections[0]?.reason ?? '', /^PTB_SAFETY_REJECTED:/);
});

// =============================================================================
// 16. P2-6 & P2-7: Actual Leased `gasCoinId` Parity + Armed Unexecutable Exclusion
// =============================================================================

test('P2-6 reports actual leased gasCoinId even when pool cursor differs from scheduler hint, and P2-7 excludes uncompiled armed routes before scheduling or profitable count', async (t) => {
  const now = () => INITIAL_MS;
  const stateDir = makeTempDir(t, 'w68-p2-6-7-');

  // Advance gasPool's round-robin cursor by 2 coins so reservePtb leases coin[2]/coin[3] while scheduler preview hints coin[0]/coin[1]!
  const coins = makeGasCoins(6, 2_000_000_000n, 0x30);
  const gasPool = new SuiGasCoinPoolN16({ coins, env: { SUI_MEV_LIVE_ARMED: '0' } });
  for (let k = 0; k < 2; k += 1) {
    const preLease = gasPool.reservePtb({
      ptbId: `advance_cursor_${k}`,
      requiredGasBudgetMist: 50_000_000n,
      nowMs: now(),
      checkpointTsMs: now(),
      maxCheckpointAgeMs: 5_000,
      env: { SUI_MEV_LIVE_ARMED: '0' },
    });
    assert.equal(preLease.reserved, true);
    gasPool.releasePtb({ ptbId: `advance_cursor_${k}`, gasSpentMist: 0n, settled: false, env: { SUI_MEV_LIVE_ARMED: '0' } });
  }

  // Mix 1 HUGE-profit optimizer-only uncompiled entry + 2 compiled executable entries!
  const { entries: uncompiledEntries } = buildFiveWaveOpportunities({ nowMs: now() });
  const hugeUncompiled = { ...uncompiledEntries[0], id: 'uncompiled_huge_route' };
  const exec1 = makeRealSeamCompiledEntry({ id: 'exec_compiled_1', nowMs: now(), flashPool: oid('a1'), swapPool: oid('a2'), redeemPool: oid('a3'), edgeNum: 104n });
  const exec2 = makeRealSeamCompiledEntry({ id: 'exec_compiled_2', nowMs: now(), flashPool: oid('a4'), swapPool: oid('a5'), redeemPool: oid('a6'), edgeNum: 103n });

  const signedCoins = [];
  const keeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPTIMIZER_ENABLED: '1',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: stateDir,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000',
      SUI_MEV_MIN_NET_PROFIT_MIST: '1',
    }),
    rpc: makeMockRpc({ now, simProfit: 60_000_000n }),
    candidates: async () => [hugeUncompiled, exec1, exec2],
    gasPool,
    verifyTreasury: async () => true,
    signer: async (request) => {
      signedCoins.push(request.gasPayment.coinId);
      return {
        status: 'success',
        digest: toBase58(Buffer.alloc(32, 0x80 + signedCoins.length)),
        gasUsed: { computationCost: '100000', storageCost: '20000', storageRebate: '10000' },
      };
    },
    haltFiles: [join(stateDir, 'HALT')],
    now,
  });

  const report = await keeper.tick();
  assert.equal(report.reason, 'SUBMISSION_CONFIRMED');

  // P2-7: uncompiled optimizer-only route was excluded BEFORE scheduling, gas leasing, and `report.profitable`!
  assert.equal(report.optimizerSummary.ptbBytesRejectedCount, 1);
  assert.equal(report.optimizerWaves[0].scheduledCount, 2, 'zero Wave-0 lanes wasted on uncompiled route');
  assert.equal(report.profitable, 2, 'report.profitable counts ONLY executable dispatched lanes');
  assert.equal(report.submitted, 2);
  assert.equal(report.waveDispatches.length, 2);
  assert.equal(report.waveDispatches.some((d) => d.id === 'uncompiled_huge_route'), false);

  // P2-6: Reported `gasCoinId` in waveDispatches, scheduledBatches, and optimizerWaves MUST match ACTUAL signed coins (`coins[2]`, `coins[3]`), NOT stale scheduler hints (`coins[0]`, `coins[1]`)!
  assert.deepEqual(signedCoins, [coins[2].coinId, coins[3].coinId], 'pool round-robin cursor leased coins[2] and coins[3]');
  assert.deepEqual(
    report.waveDispatches.map((d) => d.gasCoinId),
    signedCoins,
    'waveDispatches[].gasCoinId matches ACTUAL leased coins from createPtbSubmissionSeam',
  );
  assert.deepEqual(
    report.scheduledBatches[0].lanes.map((l) => l.gasCoinId),
    signedCoins,
    'scheduledBatches[0].lanes[].gasCoinId matches ACTUAL leased coins',
  );
  assert.deepEqual(
    report.optimizerWaves[0].lanes.map((l) => l.gasCoinId),
    signedCoins,
    'optimizerWaves[0].lanes[].gasCoinId matches ACTUAL leased coins',
  );
  assert.notEqual(
    report.waveDispatches[0].gasCoinId,
    report.waveDispatches[0].scheduledGasCoinId,
    'proves actual leased coin diverged from scheduler preview hint and report tracked the actual coin',
  );
});
