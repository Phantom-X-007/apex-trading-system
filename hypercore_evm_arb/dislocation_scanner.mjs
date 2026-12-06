/**
 * APEX Wave 20-B — HyperCore-to-HyperEVM Lead-Lag & Cross-Pool Backrun Dislocation Scanner (Pure BigInt).
 *
 * Compares HyperCore L1 BBO mid (`(bid + ask) / 2`), BBO touch (`bid`/`ask`), `markPx`, `oraclePx`, and `spotPx`
 * against HyperEVM DEX pools (`HyperSwap`, `PRJX`, `KittenSwap`, `Nest`, `WOOFi`) across the canonical
 * core universe (`WHYPE/USDC`, `UBTC/USDC`, `UETH/USDC`, `HYPE/USDT0`, `kHYPE/WHYPE`, `PURR/USDC`) plus the
 * Core-cross pairs `WHYPE/UETH` and `WHYPE/UBTC` (pool registry aligned with `mev_bot/hyperevm_common.mjs`):
 *
 *   Track 1 — Zero-Capital Cross-Pool Lag Arb (Atomic HyperEVM Flash-Swap):
 *     Detects when Pool A on HyperEVM has already repriced toward HyperCore BBO while Pool B lags behind.
 *     Computes exact BigInt zero-capital flash-swap edge (`spreadBp - feeA - feeB - flashFeeBp - gasBp`)
 *     and net USD micro profit, flagging confirmed lead-lag dislocations with IMMEDIATE HyperEVM arb priority.
 *
 *   Track 2 — HyperCore <-> HyperEVM Basis & Funding-Stress Signal (Read-Only):
 *     (a) Measures actionable cross-domain basis dislocation (`dexPx` vs `coreBboBid` / `coreBboAsk` — no mid-fill mirage).
 *     (b) Measures perp mark-vs-oracle premium (`perpMarkPx` vs `oraclePx`) and perp-vs-spot basis to emit read-only
 *         funding-stress & OI-squeeze alerts.
 *
 * ZERO FLOATS. ZERO EXTERNAL DEPENDENCIES. FAIL-CLOSED ON STALE/CROSSED/INVALID READS.
 */
import {
  BPS,
  USD_MICRO,
  WAD,
  absBig,
  ceilDiv,
  computeGasCostUsdMicro,
  formatScaled,
  freshnessSkip,
  minBig,
  mulDivFloor,
  reqBig,
  reqPos,
  signedBps,
} from "./rpc_safety.mjs";
import {
  BASIS_DIRECTIONS,
  BLOCK_LANES,
  HYPEREVM_BIG_BLOCK_GAS_LIMIT,
  HYPEREVM_BIG_BLOCK_SAFETY_CEILING,
  HYPEREVM_SMALL_BLOCK_GAS_LIMIT,
  HYPEREVM_SMALL_BLOCK_SAFETY_CEILING,
  LIVE_ORDER_CAPABLE as OVERDRIVE_LIVE_ORDER_CAPABLE,
  computeEip1559PriorityBid,
  optimizeHyperCoreBasisArb,
  planHyperCoreBasisOverdrive,
  scheduleDualBlockAuction,
  splitRouteHyperEvmSwap,
} from "./hypercore_basis_overdrive.mjs";

export const DEFAULT_SCAN_CONFIG = Object.freeze({
  defaultFlashNotionalUsdMicro: 10_000n * USD_MICRO, // $10,000 standard zero-capital flash probe
  flashFeeBp: 0n,                                     // 0 bp Morpho Blue / V3 flash-swap accounting on HyperEVM
  estimatedFlashArbGasUnits: 280_000n,                // conservative 2-hop atomic flash-swap gas on HyperEVM small block
  minNetEdgeBp: 1n,                                   // minimum net edge in bps after fees + gas
  minNetProfitUsdMicro: 1n * USD_MICRO,               // $1.00 minimum net USD profit
  maxLeaderDivergenceBp: 15n,                         // Pool A within 15 bp of HyperCore BBO mid => confirmed leader
  maxTelemetryAgeMs: 15_000,                          // fail closed on block timestamps older than 15s
  // Track 2 read-only thresholds
  basisAlertThresholdBp: 20n,                         // >= 20 bp outside Core BBO touch -> BASIS_DISLOCATION alert
  extremeBasisThresholdBp: 75n,                       // >= 75 bp -> EXTREME basis dislocation
  corePerpTakerFeeBp: 5n,                             // conservative ceil of 4.5 bp HyperCore base perp taker
  coreSpotTakerFeeBp: 7n,                             // 7.0 bp HyperCore base spot taker
  markOracleAlertBp: 15n,                             // >= 15 bp |mark - oracle| -> MODERATE_STRESS alert
  oiSqueezeAlertBp: 50n,                              // >= 50 bp |mark - oracle| -> OI_SQUEEZE alert
  extremeSqueezeAlertBp: 150n,                        // >= 150 bp |mark - oracle| -> EXTREME_SQUEEZE alert
  fundingCap1hBp: 400n,                               // Hyperliquid 4%/h funding cap (GROUND_TRUTH.md)
  // kHYPE/WHYPE LST anchor band [0.90, 1.20] WAD (fail closed outside band)
  lstAnchorMinWad: 900_000_000_000_000_000n,
  lstAnchorMaxWad: 1_200_000_000_000_000_000n,
});

/** Canonical HyperEVM token addresses (chain 999) + HyperCore pair metadata. */
export const HYPEREVM_TOKENS = Object.freeze({
  WHYPE: { symbol: "WHYPE", address: "0x5555555555555555555555555555555555555555", decimals: 18 },
  UBTC: { symbol: "UBTC", address: "0x9fdbda0a5e284c32744d2f17ee5c74b284993463", decimals: 8 },
  UETH: { symbol: "UETH", address: "0xbe6727b535545c67d5caa73dea54865b92cf7907", decimals: 18 },
  USDC: { symbol: "USDC", address: "0xb88339cb7199b77e23db6e890353e22632ba630f", decimals: 6 },
  USDT0: { symbol: "USDT0", address: "0xb8ce59fc3717ada4c02eadf9682a9e934f625ebb", decimals: 6 },
  kHYPE: { symbol: "kHYPE", address: "0xfd739d4e423301ce9385c1fb8850539d657c296d", decimals: 18 },
  PURR: { symbol: "PURR", address: "0x9b498c3c8a0b8cd8ba1d9851d40d186f1872b44e", decimals: 18 },
});

/** Canonical 6-pair universe (HyperCore precompile indices + decimal specifications). */
export const DEFAULT_CORE_ASSETS = Object.freeze([
  {
    assetId: "WHYPE/USDC",
    pair: "WHYPE/USDC",
    perpIdx: 159,
    spotIdx: 107,
    bboAssetIdx: 10_107,
    bboMarketKind: "spot",
    szDecimals: 2,
    baseSzDecimals: 2,
  },
  {
    assetId: "UBTC/USDC",
    pair: "UBTC/USDC",
    perpIdx: 0,
    spotIdx: 142,
    bboAssetIdx: 10_142,
    bboMarketKind: "spot",
    szDecimals: 5,
    baseSzDecimals: 5,
  },
  {
    assetId: "UETH/USDC",
    pair: "UETH/USDC",
    perpIdx: 1,
    spotIdx: 151,
    bboAssetIdx: 10_151,
    bboMarketKind: "spot",
    szDecimals: 4,
    baseSzDecimals: 4,
  },
  {
    assetId: "HYPE/USDT0",
    pair: "HYPE/USDT0",
    perpIdx: 159,
    spotIdx: 107,
    bboAssetIdx: 10_107,
    bboMarketKind: "spot",
    szDecimals: 2,
    baseSzDecimals: 2,
  },
  {
    assetId: "kHYPE/WHYPE",
    pair: "kHYPE/WHYPE",
    perpIdx: null,
    spotIdx: null,
    bboAssetIdx: null,
    isLstRatioPair: true,
    anchorAssetId: "WHYPE/USDC",
    referenceNavWad: 1_028_800_000_000_000_000n, // 1.0288 WHYPE per kHYPE
  },
  {
    assetId: "PURR/USDC",
    pair: "PURR/USDC",
    perpIdx: null,
    spotIdx: 0,
    bboAssetIdx: 10_000,
    bboMarketKind: "spot",
    szDecimals: 0,
    baseSzDecimals: 0,
  },
  // Cross pairs priced from two HyperCore BBOs (base USD / quote USD); no direct HyperCore market exists.
  {
    assetId: "WHYPE/UETH",
    pair: "WHYPE/UETH",
    perpIdx: null,
    spotIdx: null,
    bboAssetIdx: null,
    isCoreCrossPair: true,
    baseAssetId: "WHYPE/USDC",
    quoteAssetId: "UETH/USDC",
  },
  {
    assetId: "WHYPE/UBTC",
    pair: "WHYPE/UBTC",
    perpIdx: null,
    spotIdx: null,
    bboAssetIdx: null,
    isCoreCrossPair: true,
    baseAssetId: "WHYPE/USDC",
    quoteAssetId: "UBTC/USDC",
  },
]);

/**
 * Canonical HyperEVM DEX pools. Every address, DEX, pool kind, fee tier, pair and token0 orientation is aligned with
 * the chain-verified `mev_bot/hyperevm_common.mjs` POOLS registry (factory round-trip, token0/token1, fee).
 *
 * Wave 58 corrections (the previous catalog mislabelled 7 pools):
 *   - `0xe712...` HyperSwap WHYPE/USDC is the 30 bp (fee 3000) pool, not 5 bp.
 *   - `0x10e8...` is the Nest (Algebra, dynamic fee) UBTC/USDC pool, not a PRJX V3 5 bp pool.
 *   - `0x719d...` is HyperSwap WHYPE/UETH and `0xaf80...` is ProjectX V3 WHYPE/UETH (neither is UETH/USDC; no
 *     Laminar V2 pool exists at `0xaf80...`).
 *   - kHYPE/WHYPE pools have WHYPE (`0x5555...`) as token0 (`0x5555... < 0xfd73...`), so `baseIsToken0 = false`;
 *     `0xa83d...` is the Nest Algebra pool, not KittenSwap.
 *   - `0x0d6e...` (ProjectX V3) and `0x3a36...` (HyperSwap V3) are WHYPE/UBTC pools, not PURR/USDC.
 * Unpinned V3 fee tiers default to the conservative 30 bp tier (an under-stated fee would fabricate edge).
 */
export const DEFAULT_HYPEREVM_POOLS = Object.freeze([
  // WHYPE/USDC (PRJX V3 5bp, HyperSwap V3 30bp, KittenSwap Algebra custom pool, WOOFi PMM)
  {
    poolId: "prjx_WHYPE_USDC_5bp",
    pair: "WHYPE/USDC",
    dex: "PRJX",
    poolKind: "v3",
    address: "0x6c9a33e3b592c0d65b3ba59355d5be0d38259285",
    baseToken: HYPEREVM_TOKENS.WHYPE.address,
    quoteToken: HYPEREVM_TOKENS.USDC.address,
    baseDecimals: 18,
    quoteDecimals: 6,
    baseIsToken0: true,
    feeBp: 5n,
    flashNotionalUsdMicro: 25_000n * USD_MICRO,
  },
  {
    poolId: "hyperswap_WHYPE_USDC_30bp",
    pair: "WHYPE/USDC",
    dex: "HyperSwap",
    poolKind: "v3",
    address: "0xe712d505572b3f84c1b4deb99e1beab9dd0e23c9",
    baseToken: HYPEREVM_TOKENS.WHYPE.address,
    quoteToken: HYPEREVM_TOKENS.USDC.address,
    baseDecimals: 18,
    quoteDecimals: 6,
    baseIsToken0: true,
    feeBp: 30n, // fee 3000 (hyperevm_common.mjs pin)
    flashNotionalUsdMicro: 20_000n * USD_MICRO,
  },
  {
    poolId: "kittenswap_WHYPE_USDC_alg",
    pair: "WHYPE/USDC",
    dex: "KittenSwap",
    poolKind: "algebra",
    address: "0x65818645f86f5019680ad79ba7606943d672a5e9",
    baseToken: HYPEREVM_TOKENS.WHYPE.address,
    quoteToken: HYPEREVM_TOKENS.USDC.address,
    baseDecimals: 18,
    quoteDecimals: 6,
    baseIsToken0: true,
    feeBp: 15n,
    flashNotionalUsdMicro: 10_000n * USD_MICRO,
  },
  {
    poolId: "woofi_WHYPE_USDC_pmm",
    pair: "WHYPE/USDC",
    dex: "WOOFi",
    poolKind: "woofi",
    address: "0x4c4af8dbc524681930a27b2f1af5bcc8062e6fb7",
    baseToken: HYPEREVM_TOKENS.WHYPE.address,
    quoteToken: HYPEREVM_TOKENS.USDC.address,
    baseDecimals: 18,
    quoteDecimals: 6,
    baseIsToken0: true,
    probeAmount: 10n * WAD,
    feeBp: 3n,
    flashNotionalUsdMicro: 15_000n * USD_MICRO,
  },
  // UBTC/USDC (Nest Algebra dynamic fee, WOOFi PMM). UBTC 0x9fdb... < USDC 0xb883... -> UBTC is token0.
  {
    poolId: "nest_UBTC_USDC_alg",
    pair: "UBTC/USDC",
    dex: "Nest",
    poolKind: "algebra",
    address: "0x10e8c38bf10f80316603011444d9a1ddc45781f5",
    baseToken: HYPEREVM_TOKENS.UBTC.address,
    quoteToken: HYPEREVM_TOKENS.USDC.address,
    baseDecimals: 8,
    quoteDecimals: 6,
    baseIsToken0: true,
    feeBp: 16n, // dynamic ~16 bp; globalState() fee overrides when readable
    flashNotionalUsdMicro: 10_000n * USD_MICRO,
  },
  {
    poolId: "woofi_UBTC_USDC_pmm",
    pair: "UBTC/USDC",
    dex: "WOOFi",
    poolKind: "woofi",
    address: "0x4c4af8dbc524681930a27b2f1af5bcc8062e6fb7",
    baseToken: HYPEREVM_TOKENS.UBTC.address,
    quoteToken: HYPEREVM_TOKENS.USDC.address,
    baseDecimals: 8,
    quoteDecimals: 6,
    baseIsToken0: true,
    probeAmount: 10n ** 7n, // 0.1 UBTC
    feeBp: 3n,
    flashNotionalUsdMicro: 20_000n * USD_MICRO,
  },
  // WHYPE/UETH (HyperSwap V3, ProjectX V3). WHYPE 0x5555... < UETH 0xbe67... -> WHYPE is token0.
  {
    poolId: "hyperswap_WHYPE_UETH_v3",
    pair: "WHYPE/UETH",
    dex: "HyperSwap",
    poolKind: "v3",
    address: "0x719d7f4388cb0efb6a48f3c3266e443edce6588a",
    baseToken: HYPEREVM_TOKENS.WHYPE.address,
    quoteToken: HYPEREVM_TOKENS.UETH.address,
    baseDecimals: 18,
    quoteDecimals: 18,
    baseIsToken0: true,
    feeBp: 30n,
    flashNotionalUsdMicro: 5_000n * USD_MICRO,
  },
  {
    poolId: "prjx_WHYPE_UETH_v3",
    pair: "WHYPE/UETH",
    dex: "PRJX",
    poolKind: "v3",
    address: "0xaf80230eb13222db743c21762f65a046bb5f5437",
    baseToken: HYPEREVM_TOKENS.WHYPE.address,
    quoteToken: HYPEREVM_TOKENS.UETH.address,
    baseDecimals: 18,
    quoteDecimals: 18,
    baseIsToken0: true,
    feeBp: 30n,
    flashNotionalUsdMicro: 5_000n * USD_MICRO,
  },
  // HYPE/USDT0 (PRJX 5bp, HyperSwap 5bp). WHYPE 0x5555... < USDT0 0xb8ce... -> WHYPE is token0.
  {
    poolId: "prjx_HYPE_USDT0_5bp",
    pair: "HYPE/USDT0",
    dex: "PRJX",
    poolKind: "v3",
    address: "0xbd19e19e4b70eb7f248695a42208bc1edbbfb57d",
    baseToken: HYPEREVM_TOKENS.WHYPE.address,
    quoteToken: HYPEREVM_TOKENS.USDT0.address,
    baseDecimals: 18,
    quoteDecimals: 6,
    baseIsToken0: true,
    feeBp: 5n,
    flashNotionalUsdMicro: 15_000n * USD_MICRO,
  },
  {
    poolId: "hyperswap_HYPE_USDT0_5bp",
    pair: "HYPE/USDT0",
    dex: "HyperSwap",
    poolKind: "v3",
    address: "0x337b56d87a6185cd46af3ac2cdf03cbc37070c30",
    baseToken: HYPEREVM_TOKENS.WHYPE.address,
    quoteToken: HYPEREVM_TOKENS.USDT0.address,
    baseDecimals: 18,
    quoteDecimals: 6,
    baseIsToken0: true,
    feeBp: 5n,
    flashNotionalUsdMicro: 15_000n * USD_MICRO,
  },
  // kHYPE/WHYPE (PRJX 1bp, Nest Algebra 1bp). WHYPE 0x5555... < kHYPE 0xfd73... -> WHYPE is token0 (base is token1).
  {
    poolId: "prjx_kHYPE_WHYPE_1bp",
    pair: "kHYPE/WHYPE",
    dex: "PRJX",
    poolKind: "v3",
    address: "0xbe352daf66af94ccf2012a154a67daef95facb91",
    baseToken: HYPEREVM_TOKENS.kHYPE.address,
    quoteToken: HYPEREVM_TOKENS.WHYPE.address,
    baseDecimals: 18,
    quoteDecimals: 18,
    baseIsToken0: false,
    feeBp: 1n,
    flashNotionalUsdMicro: 12_000n * USD_MICRO,
  },
  {
    poolId: "nest_kHYPE_WHYPE_alg",
    pair: "kHYPE/WHYPE",
    dex: "Nest",
    poolKind: "algebra",
    address: "0xa83d60b1a9ca6dd1d0d2d9275c700114f2f3a8d6",
    baseToken: HYPEREVM_TOKENS.kHYPE.address,
    quoteToken: HYPEREVM_TOKENS.WHYPE.address,
    baseDecimals: 18,
    quoteDecimals: 18,
    baseIsToken0: false,
    feeBp: 1n,
    flashNotionalUsdMicro: 12_000n * USD_MICRO,
  },
  // WHYPE/UBTC (ProjectX V3, HyperSwap V3). WHYPE 0x5555... < UBTC 0x9fdb... -> WHYPE is token0.
  {
    poolId: "prjx_WHYPE_UBTC_v3",
    pair: "WHYPE/UBTC",
    dex: "PRJX",
    poolKind: "v3",
    address: "0x0d6ecb912b6ee160e95bc198b618acc1bcb92525",
    baseToken: HYPEREVM_TOKENS.WHYPE.address,
    quoteToken: HYPEREVM_TOKENS.UBTC.address,
    baseDecimals: 18,
    quoteDecimals: 8,
    baseIsToken0: true,
    feeBp: 30n,
    flashNotionalUsdMicro: 5_000n * USD_MICRO,
  },
  {
    poolId: "hyperswap_WHYPE_UBTC_v3",
    pair: "WHYPE/UBTC",
    dex: "HyperSwap",
    poolKind: "v3",
    address: "0x3a36b04bcc1d5e2e303981ef643d2668e00b43e7",
    baseToken: HYPEREVM_TOKENS.WHYPE.address,
    quoteToken: HYPEREVM_TOKENS.UBTC.address,
    baseDecimals: 18,
    quoteDecimals: 8,
    baseIsToken0: true,
    feeBp: 30n,
    flashNotionalUsdMicro: 5_000n * USD_MICRO,
  },
]);

// ---------------------------------------------------------------------------------------------------------------
// 1. Track 1 — Zero-Capital Cross-Pool Lag Arb Evaluator (Exact BigInt)
// ---------------------------------------------------------------------------------------------------------------
/**
 * Evaluate a single pair of healthy HyperEVM pools `(poolA, poolB)` against a HyperCore reference mid.
 * Returns exact BigInt spread, fees, ceiling gas, net edge bps, net USD micro profit, and lead-lag classification.
 */
export function evaluateCrossPoolLagArb({
  pair,
  poolA,
  poolB,
  coreRefMidWad,
  gasCostUsdMicro,
  cfg = DEFAULT_SCAN_CONFIG,
}) {
  reqPos("poolA.priceWad", poolA.priceWad);
  reqPos("poolB.priceWad", poolB.priceWad);
  reqPos("coreRefMidWad", coreRefMidWad);
  reqBig("gasCostUsdMicro", gasCostUsdMicro, { min: 0n });
  reqBig("poolA.feeBp", poolA.feeBp, { min: 0n, max: BPS - 1n });
  reqBig("poolB.feeBp", poolB.feeBp, { min: 0n, max: BPS - 1n });

  const buyPool = poolA.priceWad <= poolB.priceWad ? poolA : poolB;
  const sellPool = poolA.priceWad <= poolB.priceWad ? poolB : poolA;

  const pxLow = buyPool.priceWad;
  const pxHigh = sellPool.priceWad;
  const diffWad = pxHigh - pxLow;
  const spreadBp = diffWad > 0n ? mulDivFloor(diffWad, BPS, pxLow) : 0n;

  const distBuyToCoreBp = mulDivFloor(absBig(pxLow - coreRefMidWad), BPS, coreRefMidWad);
  const distSellToCoreBp = mulDivFloor(absBig(pxHigh - coreRefMidWad), BPS, coreRefMidWad);

  // Leader is strictly closer to HyperCore reference mid; laggard is farther away.
  let leaderPool = null;
  let laggingPool = null;
  let leaderDistBp = 0n;
  let laggingDistBp = 0n;
  let lagDirection = "SYMMETRIC";

  if (distSellToCoreBp < distBuyToCoreBp) {
    leaderPool = sellPool;
    laggingPool = buyPool;
    leaderDistBp = distSellToCoreBp;
    laggingDistBp = distBuyToCoreBp;
    lagDirection = "BUY_LAGGING_SELL_LEADER";
  } else if (distBuyToCoreBp < distSellToCoreBp) {
    leaderPool = buyPool;
    laggingPool = sellPool;
    leaderDistBp = distBuyToCoreBp;
    laggingDistBp = distSellToCoreBp;
    lagDirection = "BUY_LEADER_SELL_LAGGING";
  }

  const maxLeaderDiv = cfg.maxLeaderDivergenceBp ?? DEFAULT_SCAN_CONFIG.maxLeaderDivergenceBp;
  const leadLagConfirmed = Boolean(
    leaderPool &&
    laggingPool &&
    diffWad > 0n &&
    leaderDistBp <= maxLeaderDiv &&
    laggingDistBp > leaderDistBp,
  );

  const flashNotionalUsdMicro = minBig(
    buyPool.flashNotionalUsdMicro ?? cfg.defaultFlashNotionalUsdMicro ?? DEFAULT_SCAN_CONFIG.defaultFlashNotionalUsdMicro,
    sellPool.flashNotionalUsdMicro ?? cfg.defaultFlashNotionalUsdMicro ?? DEFAULT_SCAN_CONFIG.defaultFlashNotionalUsdMicro,
  );
  reqPos("flashNotionalUsdMicro", flashNotionalUsdMicro);

  const flashFeeBp = cfg.flashFeeBp ?? DEFAULT_SCAN_CONFIG.flashFeeBp;
  const gasBp = ceilDiv(gasCostUsdMicro * BPS, flashNotionalUsdMicro);
  const totalFeeBp = buyPool.feeBp + sellPool.feeBp + flashFeeBp;
  const netEdgeBp = spreadBp - totalFeeBp - gasBp;

  const grossProfitUsdMicro = diffWad > 0n ? mulDivFloor(flashNotionalUsdMicro, diffWad, pxLow) : 0n;
  const feeCostUsdMicro = ceilDiv(flashNotionalUsdMicro * totalFeeBp, BPS);
  const netProfitUsdMicro = grossProfitUsdMicro - feeCostUsdMicro - gasCostUsdMicro;

  const minNetEdgeBp = cfg.minNetEdgeBp ?? DEFAULT_SCAN_CONFIG.minNetEdgeBp;
  const minNetProfitUsdMicro = cfg.minNetProfitUsdMicro ?? DEFAULT_SCAN_CONFIG.minNetProfitUsdMicro;
  const actionable = diffWad > 0n && netEdgeBp >= minNetEdgeBp && netProfitUsdMicro >= minNetProfitUsdMicro;

  let priority = "MONITOR";
  let priorityRank = 3;
  if (actionable && leadLagConfirmed) {
    priority = "IMMEDIATE_LEAD_LAG";
    priorityRank = 1;
  } else if (actionable) {
    priority = "HIGH_CROSS_POOL";
    priorityRank = 2;
  }

  const opportunityId = `${pair}:${buyPool.poolId}->${sellPool.poolId}`;
  return {
    track: "TRACK_1_CROSS_POOL_LAG",
    opportunityId,
    pair,
    actionable,
    priority,
    priorityRank,
    leadLagConfirmed,
    lagDirection,
    buyPool: {
      poolId: buyPool.poolId,
      dex: buyPool.dex,
      priceWad: buyPool.priceWad,
      priceStr: formatScaled(buyPool.priceWad, 18),
      feeBp: buyPool.feeBp,
      distToCoreBp: distBuyToCoreBp,
    },
    sellPool: {
      poolId: sellPool.poolId,
      dex: sellPool.dex,
      priceWad: sellPool.priceWad,
      priceStr: formatScaled(sellPool.priceWad, 18),
      feeBp: sellPool.feeBp,
      distToCoreBp: distSellToCoreBp,
    },
    leaderPoolId: leaderPool?.poolId ?? null,
    laggingPoolId: laggingPool?.poolId ?? null,
    leaderDistBp,
    laggingDistBp,
    coreRefMidWad,
    coreRefMidStr: formatScaled(coreRefMidWad, 18),
    spreadBp,
    feeLowBp: buyPool.feeBp,
    feeHighBp: sellPool.feeBp,
    flashFeeBp,
    gasBp,
    netEdgeBp,
    flashNotionalUsdMicro,
    flashNotionalUsd: formatScaled(flashNotionalUsdMicro, 6),
    grossProfitUsdMicro,
    grossProfitUsd: formatScaled(grossProfitUsdMicro, 6),
    feeCostUsdMicro,
    gasCostUsdMicro,
    gasCostUsd: formatScaled(gasCostUsdMicro, 6),
    netProfitUsdMicro,
    netProfitUsd: formatScaled(netProfitUsdMicro, 6),
    skipReason: actionable ? null : diffWad <= 0n ? "NO_SPREAD" : netEdgeBp < minNetEdgeBp ? "BELOW_MIN_EDGE" : "BELOW_MIN_PROFIT",
  };
}

// ---------------------------------------------------------------------------------------------------------------
// 2. Track 2 — HyperCore <-> HyperEVM Basis & Mark/Oracle Funding-Stress Evaluator (Read-Only, Exact BigInt)
// ---------------------------------------------------------------------------------------------------------------
/**
 * Measure basis dislocation of a single HyperEVM DEX pool against HyperCore BBO touch (`bid` / `ask`).
 * Uses actionable touch prices (NEVER mid-fill mirage):
 *   - `dexPx < coreBid`: `DEX_DISCOUNT_TO_CORE_BID`, actionableBasisBp = floor((coreBid - dexPx) * 10000 / dexPx)
 *   - `dexPx > coreAsk`: `DEX_PREMIUM_TO_CORE_ASK`,  actionableBasisBp = floor((dexPx - coreAsk) * 10000 / coreAsk)
 *   - `coreBid <= dexPx <= coreAsk`: `INSIDE_CORE_BBO`, actionableBasisBp = 0n
 */
export function evaluatePoolBasisSignal({
  pair,
  pool,
  coreBidWad,
  coreAskWad,
  coreMarketKind = "spot",
  cfg = DEFAULT_SCAN_CONFIG,
}) {
  reqPos("pool.priceWad", pool.priceWad);
  reqPos("coreBidWad", coreBidWad);
  reqPos("coreAskWad", coreAskWad);
  if (coreBidWad >= coreAskWad) {
    return { ok: false, error: "CROSSED_BBO" };
  }

  const coreMidWad = (coreBidWad + coreAskWad) / 2n;
  const coreSpreadBp = mulDivFloor(coreAskWad - coreBidWad, BPS, coreMidWad);
  const signedBasisBp = signedBps(pool.priceWad - coreMidWad, coreMidWad);

  let side = "INSIDE_CORE_BBO";
  let actionableBasisBp = 0n;
  if (pool.priceWad < coreBidWad) {
    side = "DEX_DISCOUNT_TO_CORE_BID";
    actionableBasisBp = mulDivFloor(coreBidWad - pool.priceWad, BPS, pool.priceWad);
  } else if (pool.priceWad > coreAskWad) {
    side = "DEX_PREMIUM_TO_CORE_ASK";
    actionableBasisBp = mulDivFloor(pool.priceWad - coreAskWad, BPS, coreAskWad);
  }

  const coreTakerFeeBp =
    coreMarketKind === "perp"
      ? (cfg.corePerpTakerFeeBp ?? DEFAULT_SCAN_CONFIG.corePerpTakerFeeBp)
      : (cfg.coreSpotTakerFeeBp ?? DEFAULT_SCAN_CONFIG.coreSpotTakerFeeBp);
  const netAfterFeesBp = actionableBasisBp - pool.feeBp - coreTakerFeeBp;

  const alertThresh = cfg.basisAlertThresholdBp ?? DEFAULT_SCAN_CONFIG.basisAlertThresholdBp;
  const extremeThresh = cfg.extremeBasisThresholdBp ?? DEFAULT_SCAN_CONFIG.extremeBasisThresholdBp;

  let severity = "NORMAL";
  let alert = false;
  if (actionableBasisBp >= extremeThresh) {
    severity = "EXTREME";
    alert = true;
  } else if (actionableBasisBp >= alertThresh) {
    severity = "ELEVATED";
    alert = true;
  }

  return {
    ok: true,
    track: "TRACK_2_BASIS_DISLOCATION",
    nonAtomicReadOnly: true,
    alertId: `basis:${pair}:${pool.poolId}`,
    pair,
    poolId: pool.poolId,
    dex: pool.dex,
    dexPxWad: pool.priceWad,
    dexPxStr: formatScaled(pool.priceWad, 18),
    coreBidWad,
    coreAskWad,
    coreMidWad,
    coreSpreadBp,
    side,
    signedBasisBp,
    actionableBasisBp,
    poolFeeBp: pool.feeBp,
    coreTakerFeeBp,
    netAfterFeesBp,
    severity,
    alert,
  };
}

/**
 * Evaluate perp markPx vs oraclePx funding-stress / OI-squeeze signal (plus optional perp-vs-spot basis).
 * Strictly read-only, exact BigInt.
 */
export function evaluateFundingStressSignal({
  assetId,
  pair,
  markPxWad,
  oraclePxWad,
  spotPxWad = null,
  cfg = DEFAULT_SCAN_CONFIG,
}) {
  reqPos("markPxWad", markPxWad);
  reqPos("oraclePxWad", oraclePxWad);

  const markOraclePremiumBp = signedBps(markPxWad - oraclePxWad, oraclePxWad);
  const absPremiumBp = absBig(markOraclePremiumBp);

  let perpSpotBasisBp = null;
  let oracleSpotDivBp = null;
  if (spotPxWad != null && spotPxWad > 0n) {
    perpSpotBasisBp = signedBps(markPxWad - spotPxWad, spotPxWad);
    oracleSpotDivBp = signedBps(oraclePxWad - spotPxWad, spotPxWad);
  }

  const direction =
    markOraclePremiumBp > 0n
      ? "LONG_CROWDING_POSITIVE_FUNDING"
      : markOraclePremiumBp < 0n
        ? "SHORT_CROWDING_NEGATIVE_FUNDING"
        : "NEUTRAL";

  const modThresh = cfg.markOracleAlertBp ?? DEFAULT_SCAN_CONFIG.markOracleAlertBp;
  const squeezeThresh = cfg.oiSqueezeAlertBp ?? DEFAULT_SCAN_CONFIG.oiSqueezeAlertBp;
  const extremeThresh = cfg.extremeSqueezeAlertBp ?? DEFAULT_SCAN_CONFIG.extremeSqueezeAlertBp;

  let regime = "NORMAL";
  let alert = false;
  if (absPremiumBp >= extremeThresh) {
    regime = "EXTREME_SQUEEZE";
    alert = true;
  } else if (absPremiumBp >= squeezeThresh) {
    regime = "OI_SQUEEZE";
    alert = true;
  } else if (absPremiumBp >= modThresh) {
    regime = "MODERATE_STRESS";
    alert = true;
  }

  // Illustrative clamped 1h funding-rate pressure proxy in bps (premium / 8h clamped to +/- 400 bp/h Hyperliquid cap)
  const cap1h = cfg.fundingCap1hBp ?? DEFAULT_SCAN_CONFIG.fundingCap1hBp;
  const raw1h = markOraclePremiumBp / 8n;
  const impliedFunding1hBp = raw1h > cap1h ? cap1h : raw1h < -cap1h ? -cap1h : raw1h;

  return {
    ok: true,
    track: "TRACK_2_FUNDING_STRESS",
    nonAtomicReadOnly: true,
    alertId: `funding:${assetId}`,
    assetId,
    pair,
    markPxWad,
    markPxStr: formatScaled(markPxWad, 18),
    oraclePxWad,
    oraclePxStr: formatScaled(oraclePxWad, 18),
    spotPxWad,
    spotPxStr: spotPxWad != null ? formatScaled(spotPxWad, 18) : null,
    markOraclePremiumBp,
    absPremiumBp,
    perpSpotBasisBp,
    oracleSpotDivBp,
    direction,
    regime,
    impliedFunding1hBp,
    alert,
  };
}

// ---------------------------------------------------------------------------------------------------------------
// 3. Full Snapshot Dislocation Scanner (Track 1 + Track 2, Fail-Closed)
// ---------------------------------------------------------------------------------------------------------------
function resolveCoreRefForPair(pair, coreAssets, assetSpecsByPair, cfg) {
  const spec = assetSpecsByPair.get(pair);
  const reading = coreAssets[pair] ?? null;

  // Direct BBO reading present and valid
  if (reading && reading.bboOk && reading.bboBidWad > 0n && reading.bboAskWad > reading.bboBidWad) {
    return {
      ok: true,
      mode: "CORE_BBO",
      refMidWad: reading.bboMidWad,
      bidWad: reading.bboBidWad,
      askWad: reading.bboAskWad,
      markPxWad: reading.markPxWad,
      oraclePxWad: reading.oraclePxWad,
      spotPxWad: reading.spotPxWad,
      marketKind: spec?.bboMarketKind ?? "spot",
    };
  }

  // LST ratio pair (e.g. kHYPE/WHYPE): anchored to validated NAV ratio band & anchor asset USD price
  if (spec?.isLstRatioPair) {
    const nav = spec.referenceNavWad;
    const minBand = cfg.lstAnchorMinWad ?? DEFAULT_SCAN_CONFIG.lstAnchorMinWad;
    const maxBand = cfg.lstAnchorMaxWad ?? DEFAULT_SCAN_CONFIG.lstAnchorMaxWad;
    if (typeof nav !== "bigint" || nav < minBand || nav > maxBand) {
      return { ok: false, error: "LST_ANCHOR_OUT_OF_BAND" };
    }
    const anchor = coreAssets[spec.anchorAssetId];
    if (!anchor || !anchor.bboOk || anchor.bboMidWad <= 0n) {
      return { ok: false, error: "LST_ANCHOR_CORE_UNAVAILABLE" };
    }
    return {
      ok: true,
      mode: "LST_NAV_ANCHOR",
      refMidWad: nav,
      bidWad: null,
      askWad: null,
      markPxWad: null,
      oraclePxWad: null,
      spotPxWad: null,
      anchorMidWad: anchor.bboMidWad,
      marketKind: "spot",
    };
  }

  // Cross pair (e.g. WHYPE/UETH): conservative synthetic touch from two HyperCore BBOs.
  //   bid = baseBid / quoteAsk (floor), ask = baseAsk / quoteBid (ceil), mid = baseMid / quoteMid.
  if (spec?.isCoreCrossPair) {
    const base = coreAssets[spec.baseAssetId];
    const quote = coreAssets[spec.quoteAssetId];
    const usable = (r) => r && r.bboOk && r.bboBidWad > 0n && r.bboAskWad > r.bboBidWad && r.bboMidWad > 0n;
    if (!usable(base) || !usable(quote)) {
      return { ok: false, error: "CROSS_PAIR_CORE_UNAVAILABLE" };
    }
    const bidWad = (base.bboBidWad * WAD) / quote.bboAskWad;
    const askWad = ceilDiv(base.bboAskWad * WAD, quote.bboBidWad);
    const refMidWad = (base.bboMidWad * WAD) / quote.bboMidWad;
    if (bidWad <= 0n || askWad <= bidWad || refMidWad <= 0n) {
      return { ok: false, error: "CROSS_PAIR_CORE_UNAVAILABLE" };
    }
    return {
      ok: true,
      mode: "CORE_CROSS_BBO",
      refMidWad,
      bidWad,
      askWad,
      markPxWad: null,
      oraclePxWad: null,
      spotPxWad: null,
      marketKind: "spot",
    };
  }

  // Fail closed on missing/crossed/failed HyperCore precompile read
  const reason = reading?.errors?.length ? reading.errors.join(",") : "CORE_PRECOMPILE_UNAVAILABLE";
  return { ok: false, error: reason };
}

/**
 * Run both Track 1 (Cross-Pool Lead-Lag Flash Arb) and Track 2 (Basis & Funding-Stress Signals)
 * over a decoded Multicall3 snapshot (`{ coreAssets, poolStates }`).
 */
export function scanDislocations({
  snapshot,
  assetSpecs = DEFAULT_CORE_ASSETS,
  blockNumber = 0n,
  blockTimestampMs = null,
  nowMs = null,
  gasPriceWei = 100_000_000n, // 0.1 gwei HyperEVM typical base fee
  hypeUsdMicro = null,
  cfg = DEFAULT_SCAN_CONFIG,
}) {
  const mergedCfg = { ...DEFAULT_SCAN_CONFIG, ...cfg };
  const coreAssets = snapshot?.coreAssets ?? {};
  const poolStates = snapshot?.poolStates ?? [];

  // Fail-closed telemetry freshness gate
  if (blockTimestampMs != null && nowMs != null) {
    const skip = freshnessSkip(blockTimestampMs, nowMs, mergedCfg.maxTelemetryAgeMs);
    if (skip) {
      return {
        scanner: "hypercore_evm_dislocation_scanner",
        status: "STALE_BLOCK",
        error: skip,
        blockNumber,
        gasCostUsdMicro: 0n,
        gasCostUsd: "0",
        track1: { actionable: [], all: [], immediateCount: 0 },
        track2: { basisAlerts: [], basisAll: [], fundingAlerts: [], fundingAll: [] },
        rejectedAssets: [],
        rejectedPools: [],
        summary: {
          pairsEvaluated: 0,
          poolsHealthy: 0,
          poolsRejected: poolStates.length,
          track1Actionable: 0,
          track1ImmediateLeadLag: 0,
          track2BasisAlerts: 0,
          track2FundingAlerts: 0,
        },
      };
    }
  }

  // Derive HYPE USD price (1e6) from WHYPE/USDC HyperCore precompile if not explicitly provided
  let resolvedHypeUsdMicro = hypeUsdMicro;
  if (resolvedHypeUsdMicro == null) {
    const hypeCore = coreAssets["WHYPE/USDC"] ?? coreAssets["HYPE/USDT0"];
    const refWad = hypeCore?.bboMidWad ?? hypeCore?.oraclePxWad ?? hypeCore?.markPxWad ?? null;
    if (refWad && refWad > 0n) {
      resolvedHypeUsdMicro = refWad / 10n ** 12n; // WAD (1e18) -> USD micro (1e6)
    }
  }
  if (!resolvedHypeUsdMicro || resolvedHypeUsdMicro <= 0n) {
    return {
      scanner: "hypercore_evm_dislocation_scanner",
      status: "ERROR",
      error: "HYPE_GAS_PRICE_UNAVAILABLE",
      blockNumber,
      gasCostUsdMicro: 0n,
      gasCostUsd: "0",
      track1: { actionable: [], all: [], immediateCount: 0 },
      track2: { basisAlerts: [], basisAll: [], fundingAlerts: [], fundingAll: [] },
      rejectedAssets: Object.values(coreAssets).filter((a) => !a.ok).map((a) => ({ assetId: a.assetId, errors: a.errors })),
      rejectedPools: poolStates.filter((p) => !p.ok).map((p) => ({ poolId: p.poolId, pair: p.pair, error: p.error })),
      summary: {
        pairsEvaluated: 0,
        poolsHealthy: 0,
        poolsRejected: poolStates.length,
        track1Actionable: 0,
        track1ImmediateLeadLag: 0,
        track2BasisAlerts: 0,
        track2FundingAlerts: 0,
      },
    };
  }

  const gasCostUsdMicro = computeGasCostUsdMicro({
    gasUnits: mergedCfg.estimatedFlashArbGasUnits,
    gasPriceWei,
    hypeUsdMicro: resolvedHypeUsdMicro,
  });

  const assetSpecsByPair = new Map(assetSpecs.map((a) => [a.pair, a]));
  const poolsByPair = new Map();
  const rejectedPools = [];
  let poolsHealthy = 0;

  for (const pool of poolStates) {
    if (!pool.ok || typeof pool.priceWad !== "bigint" || pool.priceWad <= 0n) {
      rejectedPools.push({ poolId: pool.poolId, pair: pool.pair, dex: pool.dex, error: pool.error ?? "INVALID_POOL_PRICE" });
      continue;
    }
    poolsHealthy++;
    if (!poolsByPair.has(pool.pair)) poolsByPair.set(pool.pair, []);
    poolsByPair.get(pool.pair).push(pool);
  }

  const orderedPairs = [];
  const seenPair = new Set();
  for (const spec of assetSpecs) {
    if (!seenPair.has(spec.pair)) {
      seenPair.add(spec.pair);
      orderedPairs.push(spec.pair);
    }
  }
  for (const p of [...Object.keys(coreAssets), ...poolsByPair.keys()].sort()) {
    if (!seenPair.has(p)) {
      seenPair.add(p);
      orderedPairs.push(p);
    }
  }
  const rejectedAssets = [];
  const track1All = [];
  const basisAll = [];
  const fundingAll = [];
  const seenFundingPerp = new Set();

  for (const pair of orderedPairs) {
    const coreRef = resolveCoreRefForPair(pair, coreAssets, assetSpecsByPair, mergedCfg);
    if (!coreRef.ok) {
      rejectedAssets.push({ assetId: pair, error: coreRef.error });
      continue;
    }

    const healthyPools = poolsByPair.get(pair) ?? [];

    // Track 1: pairwise cross-pool lead-lag flash arb evaluation
    for (let i = 0; i < healthyPools.length; i++) {
      for (let j = i + 1; j < healthyPools.length; j++) {
        const res = evaluateCrossPoolLagArb({
          pair,
          poolA: healthyPools[i],
          poolB: healthyPools[j],
          coreRefMidWad: coreRef.refMidWad,
          gasCostUsdMicro,
          cfg: mergedCfg,
        });
        track1All.push(res);
      }
    }

    // Track 2a: HyperCore BBO touch vs HyperEVM DEX pool basis dislocation
    if (coreRef.bidWad != null && coreRef.askWad != null) {
      for (const pool of healthyPools) {
        const basis = evaluatePoolBasisSignal({
          pair,
          pool,
          coreBidWad: coreRef.bidWad,
          coreAskWad: coreRef.askWad,
          coreMarketKind: coreRef.marketKind,
          cfg: mergedCfg,
        });
        if (basis.ok) basisAll.push(basis);
      }
    }

    // Track 2b: Perp markPx vs oraclePx funding-stress / OI-squeeze signal (deduped by perpIdx)
    const spec = assetSpecsByPair.get(pair);
    const dedupeKey = spec?.perpIdx != null ? `perp:${spec.perpIdx}` : `pair:${pair}`;
    if (!seenFundingPerp.has(dedupeKey) && coreRef.markPxWad != null && coreRef.oraclePxWad != null) {
      seenFundingPerp.add(dedupeKey);
      fundingAll.push(
        evaluateFundingStressSignal({
          assetId: pair,
          pair,
          markPxWad: coreRef.markPxWad,
          oraclePxWad: coreRef.oraclePxWad,
          spotPxWad: coreRef.spotPxWad,
          cfg: mergedCfg,
        }),
      );
    }
  }

  // Deterministic ranking for Track 1: actionable -> priorityRank (IMMEDIATE_LEAD_LAG first) -> netProfitUsdMicro desc -> netEdgeBp desc -> id asc
  track1All.sort((a, b) => {
    if (a.actionable !== b.actionable) return a.actionable ? -1 : 1;
    if (a.priorityRank !== b.priorityRank) return a.priorityRank - b.priorityRank;
    if (a.netProfitUsdMicro !== b.netProfitUsdMicro) return a.netProfitUsdMicro > b.netProfitUsdMicro ? -1 : 1;
    if (a.netEdgeBp !== b.netEdgeBp) return a.netEdgeBp > b.netEdgeBp ? -1 : 1;
    return a.opportunityId.localeCompare(b.opportunityId);
  });

  // Deterministic ranking for Track 2 alerts
  basisAll.sort((a, b) => {
    if (a.actionableBasisBp !== b.actionableBasisBp) return a.actionableBasisBp > b.actionableBasisBp ? -1 : 1;
    return a.alertId.localeCompare(b.alertId);
  });
  fundingAll.sort((a, b) => {
    if (a.absPremiumBp !== b.absPremiumBp) return a.absPremiumBp > b.absPremiumBp ? -1 : 1;
    return a.alertId.localeCompare(b.alertId);
  });

  const track1Actionable = track1All.filter((x) => x.actionable);
  const track1ImmediateLeadLag = track1Actionable.filter((x) => x.leadLagConfirmed);
  const basisAlerts = basisAll.filter((x) => x.alert);
  const fundingAlerts = fundingAll.filter((x) => x.alert);

  return {
    scanner: "hypercore_evm_dislocation_scanner",
    status: "OK",
    error: null,
    blockNumber,
    gasPriceWei,
    hypeUsdMicro: resolvedHypeUsdMicro,
    gasCostUsdMicro,
    gasCostUsd: formatScaled(gasCostUsdMicro, 6),
    track1: {
      actionable: track1Actionable,
      all: track1All,
      immediateCount: track1ImmediateLeadLag.length,
    },
    track2: {
      basisAlerts,
      basisAll,
      fundingAlerts,
      fundingAll,
    },
    rejectedAssets,
    rejectedPools,
    summary: {
      pairsEvaluated: orderedPairs.length - rejectedAssets.length,
      pairsRejected: rejectedAssets.length,
      poolsHealthy,
      poolsRejected: rejectedPools.length,
      track1Evaluated: track1All.length,
      track1Actionable: track1Actionable.length,
      track1ImmediateLeadLag: track1ImmediateLeadLag.length,
      track2BasisAlerts: basisAlerts.length,
      track2FundingAlerts: fundingAlerts.length,
    },
  };
}

/**
 * Wave 68 Track 4 — Read-only scanner hook for multi-DEX HyperEVM split-route basis
 * optimization and HyperEVM dual-block (2M small / 30M big) auction planning.
 */
export function evaluateBasisOverdrivePlan(params = {}) {
  return planHyperCoreBasisOverdrive(params);
}

export {
  BASIS_DIRECTIONS,
  BLOCK_LANES,
  HYPEREVM_BIG_BLOCK_GAS_LIMIT,
  HYPEREVM_BIG_BLOCK_SAFETY_CEILING,
  HYPEREVM_SMALL_BLOCK_GAS_LIMIT,
  HYPEREVM_SMALL_BLOCK_SAFETY_CEILING,
  OVERDRIVE_LIVE_ORDER_CAPABLE,
  computeEip1559PriorityBid,
  optimizeHyperCoreBasisArb,
  planHyperCoreBasisOverdrive,
  scheduleDualBlockAuction,
  splitRouteHyperEvmSwap,
};
