/**
 * APEX Wave 68 Track 4 — Comprehensive Unit & 200-Trial Randomized Stress Suite
 * for `hypercore_evm_arb/hypercore_basis_overdrive.mjs` (Pure Lane A).
 *
 * Covers:
 *   1. Exact-BigInt HyperEVM L1Read precompile ABI round-trips (0x0800..0x080f:
 *      markPx, oraclePx, spotPx, bbo, l1BlockNumber, perpAssetInfo, spotInfo)
 *      across szDecimals 0..6 + fail-closed malformed/truncated/non-32-byte-aligned/
 *      inverted-BBO/stale-L1-lag tests.
 *   2. 200-trial deterministic randomized multi-DEX HyperEVM split-route (HyperSwap V2/V3,
 *      KittenSwap, PRJX, Laminar) vs HyperCore L1 BBO + depth ladder optimization proving
 *      splitOut >= bestSinglePoolOut, netProfitWei > 0n, and exact BigInt above 2^53.
 *   3. CoreWriter latency/staleness guard rejecting thin spreads < 1-block adverse selection buffer.
 *   4. Dual-block scheduler (1s 2M Small Block vs 60s 30M Big Block) + EIP-1559 priority bids
 *      strictly honoring maxTxCostWei, netProfitWei - priorityBidWei >= minNetProfitWei >= 1n,
 *      gas ceilings (1.8M / 28M), and LIVE_ORDER_CAPABLE === false.
 *   5. End-to-end planner, scanner hook, and disarmed runner hook integration.
 */
import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  BASIS_DIRECTIONS,
  BLOCK_LANES,
  DEFAULT_CORE_PERP_TAKER_FEE_PPM,
  DEFAULT_CORE_SPOT_TAKER_FEE_PPM,
  HYPEREVM_BIG_BLOCK_GAS_LIMIT,
  HYPEREVM_BIG_BLOCK_INTERVAL_MS,
  HYPEREVM_BIG_BLOCK_SAFETY_CEILING,
  HYPEREVM_SMALL_BLOCK_GAS_LIMIT,
  HYPEREVM_SMALL_BLOCK_INTERVAL_MS,
  HYPEREVM_SMALL_BLOCK_SAFETY_CEILING,
  L1READ_PRECOMPILES,
  LIVE_BROADCAST_CAPABLE,
  LIVE_ORDER_CAPABLE,
  MAX_UINT64,
  PPM,
  READ_ONLY_NON_SIGNING,
  WAD,
  checkL1BlockLagAndFreshness,
  classifyDualBlockOpportunity,
  compareProfitDensity,
  computeEip1559PriorityBid,
  decodeL1ReadBbo,
  decodeL1ReadBundle,
  decodeL1ReadL1BlockNumber,
  decodeL1ReadMarkPx,
  decodeL1ReadOraclePx,
  decodeL1ReadPerpAssetInfo,
  decodeL1ReadSpotInfo,
  decodeL1ReadSpotPx,
  encodeBboReturn,
  encodeL1ReadBboCall,
  encodeL1ReadL1BlockNumberCall,
  encodeL1ReadMarkPxCall,
  encodeL1ReadOraclePxCall,
  encodeL1ReadPerpAssetInfoCall,
  encodeL1ReadPositionCall,
  encodeL1ReadSpotBalanceCall,
  encodeL1ReadSpotInfoCall,
  encodeL1ReadSpotPxCall,
  encodePerpAssetInfoReturn,
  encodeSpotInfoReturn,
  encodeUint64Return,
  evaluateCoreWriterLatencyGuard,
  l1SpotBboAssetIndex,
  optimizeHyperCoreBasisArb,
  packBigBlockCascade,
  planHyperCoreBasisOverdrive,
  quoteHyperEvmV2ExactIn,
  quoteHyperEvmV2ExactOut,
  quoteHyperEvmV3ExactIn,
  quoteHyperEvmV3ExactOut,
  scalePerpRawPxToWad,
  scaleSpotRawPxToWad,
  scheduleDualBlockAuction,
  splitRouteHyperEvmSwap,
} from "../../hypercore_basis_overdrive.mjs";
import {
  decodeL1ReadBundle as precompileDecodeL1ReadBundle,
  encodeL1ReadPerpAssetInfoCall as precompileEncodePerpAssetInfoCall,
  wadPriceToSqrtPriceX96,
} from "../../precompile_reader.mjs";
import { evaluateBasisOverdrivePlan } from "../../dislocation_scanner.mjs";
import { evaluateHyperCoreBasisOverdrive } from "../../hypercore_arb_runner.mjs";
import { SafetyError, abiEncode } from "../../rpc_safety.mjs";

const TWO_POW_53 = 1n << 53n;

/** Deterministic SplitMix64 PRNG in pure BigInt for reproducible randomized stress tests. */
function makeRng(seedBig = 0x9e3779b97f4a7c15n) {
  let s = seedBig & MAX_UINT64;
  function nextU64() {
    s = (s + 0x9e3779b97f4a7c15n) & MAX_UINT64;
    let z = s;
    z = ((z ^ (z >> 30n)) * 0xbf58476d1ce4e5b9n) & MAX_UINT64;
    z = ((z ^ (z >> 27n)) * 0x94d049bb133111ebn) & MAX_UINT64;
    return (z ^ (z >> 31n)) & MAX_UINT64;
  }
  function rangeBig(lo, hi) {
    const span = hi - lo + 1n;
    return lo + (nextU64() % span);
  }
  return { nextU64, rangeBig };
}

/** Build a multi-tick V3/Algebra pool centered at priceWad with 3 tick segments in both directions. */
function makeMultiTickV3Pool({
  id,
  dex,
  kind = "v3",
  priceWad,
  baseDecimals,
  quoteDecimals,
  baseIsToken0 = true,
  feePpm = 500n,
  liqTier1,
  liqTier2,
  liqTier3,
}) {
  const mkSqrt = (px) => wadPriceToSqrtPriceX96(px, { baseDecimals, quoteDecimals, baseIsToken0 });
  const sqrtP = mkSqrt(priceWad);
  const pDown1 = (priceWad * 980n) / 1000n;
  const pDown2 = (priceWad * 940n) / 1000n;
  const pDown3 = (priceWad * 880n) / 1000n;
  const pUp1 = (priceWad * 1020n) / 1000n;
  const pUp2 = (priceWad * 1060n) / 1000n;
  const pUp3 = (priceWad * 1120n) / 1000n;

  if (baseIsToken0) {
    return {
      id,
      dex,
      kind,
      sqrtPriceX96: sqrtP,
      baseIsToken0: true,
      feePpm,
      rangesDown: [
        { liquidity: liqTier1, sqrtTargetX96: mkSqrt(pDown1) },
        { liquidity: liqTier2, sqrtTargetX96: mkSqrt(pDown2) },
        { liquidity: liqTier3, sqrtTargetX96: mkSqrt(pDown3) },
      ],
      rangesUp: [
        { liquidity: liqTier1, sqrtTargetX96: mkSqrt(pUp1) },
        { liquidity: liqTier2, sqrtTargetX96: mkSqrt(pUp2) },
        { liquidity: liqTier3, sqrtTargetX96: mkSqrt(pUp3) },
      ],
    };
  }
  // When base is token1, higher quote/base price corresponds to LOWER sqrtPriceX96
  return {
    id,
    dex,
    kind,
    sqrtPriceX96: sqrtP,
    baseIsToken0: false,
    feePpm,
    rangesDown: [
      { liquidity: liqTier1, sqrtTargetX96: mkSqrt(pUp1) },
      { liquidity: liqTier2, sqrtTargetX96: mkSqrt(pUp2) },
      { liquidity: liqTier3, sqrtTargetX96: mkSqrt(pUp3) },
    ],
    rangesUp: [
      { liquidity: liqTier1, sqrtTargetX96: mkSqrt(pDown1) },
      { liquidity: liqTier2, sqrtTargetX96: mkSqrt(pDown2) },
      { liquidity: liqTier3, sqrtTargetX96: mkSqrt(pDown3) },
    ],
  };
}

// -----------------------------------------------------------------------------
// 1. Exact-BigInt HyperEVM L1Read Precompile ABI Decoder & Encoder Tests
// -----------------------------------------------------------------------------
describe("Wave 68 Track 4: Exact-BigInt HyperEVM L1Read Precompile ABI Decoder", () => {
  it("exposes strictly read-only non-signing flags and canonical 0x0800..0x080f L1Read addresses", () => {
    assert.equal(LIVE_ORDER_CAPABLE, false);
    assert.equal(LIVE_BROADCAST_CAPABLE, false);
    assert.equal(READ_ONLY_NON_SIGNING, true);
    assert.equal(L1READ_PRECOMPILES.position, "0x0000000000000000000000000000000000000800");
    assert.equal(L1READ_PRECOMPILES.spotBalance, "0x0000000000000000000000000000000000000801");
    assert.equal(L1READ_PRECOMPILES.markPx, "0x0000000000000000000000000000000000000806");
    assert.equal(L1READ_PRECOMPILES.oraclePx, "0x0000000000000000000000000000000000000807");
    assert.equal(L1READ_PRECOMPILES.spotPx, "0x0000000000000000000000000000000000000808");
    assert.equal(L1READ_PRECOMPILES.l1BlockNumber, "0x0000000000000000000000000000000000000809");
    assert.equal(L1READ_PRECOMPILES.perpAssetInfo, "0x000000000000000000000000000000000000080a");
    assert.equal(L1READ_PRECOMPILES.spotInfo, "0x000000000000000000000000000000000000080b");
    assert.equal(L1READ_PRECOMPILES.bbo, "0x000000000000000000000000000000000000080e");
    assert.equal(l1SpotBboAssetIndex(107n), 10_107n);
    assert.equal(encodeL1ReadL1BlockNumberCall().callData, "0x");
    assert.equal(encodeL1ReadMarkPxCall(159n).callData.length, 66);
    assert.equal(encodeL1ReadOraclePxCall(0).target, L1READ_PRECOMPILES.oraclePx);
    assert.equal(encodeL1ReadSpotPxCall(107).target, L1READ_PRECOMPILES.spotPx);
    assert.equal(encodeL1ReadPerpAssetInfoCall(159).target, L1READ_PRECOMPILES.perpAssetInfo);
    assert.equal(encodeL1ReadSpotInfoCall(107).target, L1READ_PRECOMPILES.spotInfo);
    assert.equal(encodeL1ReadBboCall(10_107n).target, L1READ_PRECOMPILES.bbo);
    const user = "0x1111111111111111111111111111111111111111";
    assert.equal(encodeL1ReadPositionCall(user, 159).callData.length, 2 + 128);
    assert.equal(encodeL1ReadSpotBalanceCall(user, 107n).callData.length, 2 + 128);
  });

  it("round-trips markPx, oraclePx, spotPx, bbo, and l1BlockNumber across szDecimals 0..6 and values > 2^53", () => {
    for (let sz = 0; sz <= 6; sz++) {
      const rawMark = 250_000n + BigInt(sz) * 1_357n;
      const rawOracle = 249_800n + BigInt(sz) * 1_357n;
      const rawSpot = 25_000_000n + BigInt(sz) * 13_579n;
      const rawBidPerp = 249_900n + BigInt(sz) * 1_357n;
      const rawAskPerp = 250_100n + BigInt(sz) * 1_357n;
      const rawBidSpot = 24_990_000n + BigInt(sz) * 13_579n;
      const rawAskSpot = 25_010_000n + BigInt(sz) * 13_579n;

      const mark = decodeL1ReadMarkPx(encodeUint64Return(rawMark), sz);
      assert.equal(mark.ok, true);
      assert.equal(mark.scaleDecimals, 6 - sz);
      assert.equal(mark.wad, rawMark * 10n ** BigInt(12 + sz));

      const oracle = decodeL1ReadOraclePx(encodeUint64Return(rawOracle), sz);
      assert.equal(oracle.ok, true);
      assert.equal(oracle.wad, rawOracle * 10n ** BigInt(12 + sz));

      const spot = decodeL1ReadSpotPx(encodeUint64Return(rawSpot), sz);
      assert.equal(spot.ok, true);
      assert.equal(spot.scaleDecimals, 8 - sz);
      assert.equal(spot.wad, rawSpot * 10n ** BigInt(10 + sz));

      const bboPerp = decodeL1ReadBbo(encodeBboReturn(rawBidPerp, rawAskPerp), { marketKind: "perp", szDecimals: sz });
      assert.equal(bboPerp.ok, true);
      assert.equal(bboPerp.bidWad, rawBidPerp * 10n ** BigInt(12 + sz));
      assert.equal(bboPerp.askWad, rawAskPerp * 10n ** BigInt(12 + sz));
      assert.equal(bboPerp.midWad, (bboPerp.bidWad + bboPerp.askWad) / 2n);

      const bboSpot = decodeL1ReadBbo(encodeBboReturn(rawBidSpot, rawAskSpot), { marketKind: "spot", szDecimals: sz });
      assert.equal(bboSpot.ok, true);
      assert.equal(bboSpot.bidWad, rawBidSpot * 10n ** BigInt(10 + sz));
      assert.equal(bboSpot.askWad, rawAskSpot * 10n ** BigInt(10 + sz));
    }

    // Precision strictly above 2^53 (Number.MAX_SAFE_INTEGER)
    const hugeL1Block = TWO_POW_53 + 987_654_321_987n;
    const decBlock = decodeL1ReadL1BlockNumber(encodeUint64Return(hugeL1Block), {
      expectedL1BlockNumber: hugeL1Block + 3n,
      maxL1BlockLag: 5n,
    });
    assert.equal(decBlock.ok, true);
    assert.equal(decBlock.l1BlockNumber, hugeL1Block);
    assert.equal(decBlock.lagBlocks, 3n);

    const hugeRawPx = TWO_POW_53 + 123_456_789n;
    const hugeMark = decodeL1ReadMarkPx(encodeUint64Return(hugeRawPx), 2);
    assert.equal(hugeMark.ok, true);
    assert.equal(hugeMark.raw, hugeRawPx);
    assert.equal(hugeMark.wad, hugeRawPx * 10n ** 14n);
    assert.equal(hugeMark.wad / 10n ** 14n, hugeRawPx);
  });

  it("round-trips perpAssetInfo (0x080a) and spotInfo (0x080b) and cross-validates decodeL1ReadBundle", () => {
    const perpInfoHex = encodePerpAssetInfoReturn({
      coin: "HYPE",
      marginTableId: 5n,
      szDecimals: 2,
      maxLeverage: 10,
      onlyIsolated: false,
    });
    const perpInfo = decodeL1ReadPerpAssetInfo(perpInfoHex);
    assert.equal(perpInfo.ok, true);
    assert.equal(perpInfo.coin, "HYPE");
    assert.equal(perpInfo.marginTableId, 5n);
    assert.equal(perpInfo.szDecimals, 2);
    assert.equal(perpInfo.maxLeverage, 10);
    assert.equal(perpInfo.onlyIsolated, false);

    // Multi-word coin/spot name (>32 chars)
    const longSpotHex = encodeSpotInfoReturn({
      name: "HYPEREVM_LONG_TOKEN_NAME_123456789/USDC",
      tokens: [107n, 0n],
    });
    const spotInfo = decodeL1ReadSpotInfo(longSpotHex);
    assert.equal(spotInfo.ok, true);
    assert.equal(spotInfo.name, "HYPEREVM_LONG_TOKEN_NAME_123456789/USDC");
    assert.deepEqual(spotInfo.tokens, [107n, 0n]);

    const bundle = decodeL1ReadBundle({
      l1BlockNumberHex: encodeUint64Return(900_000_100n),
      expectedL1BlockNumber: 900_000_102n,
      maxL1BlockLag: 5n,
      perpAssetInfoHex: perpInfoHex,
      spotInfoHex: longSpotHex,
      markPxHex: encodeUint64Return(255_100n),
      oraclePxHex: encodeUint64Return(255_000n),
      spotPxHex: encodeUint64Return(25_500_000n),
      bboHex: encodeBboReturn(254_950n, 255_050n),
      marketKind: "perp",
    });
    assert.equal(bundle.ok, true);
    assert.equal(bundle.szDecimals, 2);
    assert.equal(bundle.l1BlockLag, 2n);
    assert.equal(bundle.markPxWad, 25_510_000_000_000_000_000n);
    assert.equal(bundle.bbo.bidWad, 25_495_000_000_000_000_000n);
    assert.equal(bundle.bbo.askWad, 25_505_000_000_000_000_000n);
  });

  it("fails closed on zero, truncated, non-32-byte-aligned, overflowed, inverted-BBO, and stale L1 lag responses", () => {
    // Non-32-byte-aligned payloads
    assert.equal(decodeL1ReadMarkPx("0x1234", 2).error, "NON_32_BYTE_ALIGNED");
    assert.equal(decodeL1ReadOraclePx(`0x${"00".repeat(31)}`, 2).error, "NON_32_BYTE_ALIGNED");
    assert.equal(decodeL1ReadSpotPx(`0x${"00".repeat(33)}`, 2).error, "NON_32_BYTE_ALIGNED");
    assert.equal(decodeL1ReadBbo(`0x${"00".repeat(40)}`, { marketKind: "perp", szDecimals: 2 }).error, "NON_32_BYTE_ALIGNED");
    assert.equal(decodeL1ReadL1BlockNumber("0x").error, "EMPTY_PRECOMPILE_RESPONSE");
    assert.equal(decodeL1ReadMarkPx("not-hex", 2).error, "MALFORMED_HEX");

    // Truncated / extra words
    assert.equal(decodeL1ReadBbo(encodeUint64Return(250_000n), { marketKind: "perp", szDecimals: 2 }).error, "TRUNCATED_RESPONSE");
    assert.equal(decodeL1ReadMarkPx(encodeBboReturn(100n, 200n), 2).error, "UNEXPECTED_WORD_COUNT");

    // Zero & uint64 overflow & JS number rejection
    assert.equal(decodeL1ReadMarkPx(encodeUint64Return(0n), 2).error, "ZERO_PRICE");
    assert.equal(decodeL1ReadL1BlockNumber(encodeUint64Return(0n)).error, "ZERO_L1_BLOCK");
    assert.equal(decodeL1ReadMarkPx(abiEncode(["uint256"], [1n << 64n]), 2).error, "UINT64_OVERFLOW");
    assert.equal(scalePerpRawPxToWad(250000, 2).error, "NON_BIGINT_PRICE");
    assert.equal(scaleSpotRawPxToWad(250000, 2).error, "NON_BIGINT_PRICE");

    // Inverted / locked / zero BBO
    assert.equal(decodeL1ReadBbo(encodeBboReturn(0n, 255_000n), { marketKind: "perp", szDecimals: 2 }).error, "ZERO_BID");
    assert.equal(decodeL1ReadBbo(encodeBboReturn(255_000n, 0n), { marketKind: "perp", szDecimals: 2 }).error, "ZERO_ASK");
    assert.equal(decodeL1ReadBbo(encodeBboReturn(255_000n, 255_000n), { marketKind: "perp", szDecimals: 2 }).error, "INVERTED_OR_LOCKED_BBO");
    assert.equal(decodeL1ReadBbo(encodeBboReturn(255_100n, 255_000n), { marketKind: "perp", szDecimals: 2 }).error, "INVERTED_OR_LOCKED_BBO");

    // Stale L1 block lag, regression & stall
    const staleLag = decodeL1ReadL1BlockNumber(encodeUint64Return(900_000_000n), {
      expectedL1BlockNumber: 900_000_010n,
      maxL1BlockLag: 5n,
    });
    assert.equal(staleLag.ok, false);
    assert.equal(staleLag.error, "STALE_L1_BLOCK_LAG");
    assert.equal(staleLag.lagBlocks, 10n);

    const regressed = checkL1BlockLagAndFreshness({ l1BlockNumber: 99n, prevL1BlockNumber: 100n });
    assert.equal(regressed.ok, false);
    assert.equal(regressed.reason, "L1_BLOCK_REGRESSED");

    const stalled = checkL1BlockLagAndFreshness({
      l1BlockNumber: 100n,
      prevL1BlockNumber: 100n,
      prevSeenAtMs: 1_000_000n,
      nowMs: 1_010_001n,
      maxStallMs: 10_000n,
    });
    assert.equal(stalled.ok, false);
    assert.equal(stalled.reason, "L1_BLOCK_STALLED");

    // Malformed perpAssetInfo / spotInfo (identical tokens, trailing garbage, non-zero padding)
    const badSpotIdentical = encodeSpotInfoReturn({ name: "BAD/BAD", tokens: [42n, 42n] });
    assert.equal(decodeL1ReadSpotInfo(badSpotIdentical).error, "IDENTICAL_SPOT_TOKENS");
    const goodPerpHex = encodePerpAssetInfoReturn({ coin: "ETH", marginTableId: 1n, szDecimals: 4, maxLeverage: 50, onlyIsolated: false });
    assert.equal(decodeL1ReadPerpAssetInfo(`${goodPerpHex}${"00".repeat(32)}`).error, "TRAILING_BYTES_IN_RESPONSE");

    // Bundle fails closed when L1 lags or szDecimals mismatches perpAssetInfo
    const staleBundle = decodeL1ReadBundle({
      l1BlockNumberHex: encodeUint64Return(1_000n),
      expectedL1BlockNumber: 1_020n,
      maxL1BlockLag: 5n,
      markPxHex: encodeUint64Return(250_000n),
      szDecimals: 2,
    });
    assert.equal(staleBundle.ok, false);
    assert.equal(staleBundle.markPxWad, null);
    assert.ok(staleBundle.errors.includes("l1BlockNumber:STALE_L1_BLOCK_LAG"));
  });
});

// -----------------------------------------------------------------------------
// 2. Multi-DEX HyperEVM Split-Route & HyperCore L1 Basis Optimizer + 200-Trial Stress
// -----------------------------------------------------------------------------
describe("Wave 68 Track 4: Multi-DEX HyperEVM Split-Route <-> HyperCore L1 Basis Optimizer", () => {
  it("quotes exact V2 and multi-tick V3 exact-in/exact-out and proves split beats best single pool", () => {
    const v2 = { reserveIn: 10_000n * WAD, reserveOut: 250_000n * 10n ** 6n, feePpm: 3_000n };
    const outV2 = quoteHyperEvmV2ExactIn(v2, 100n * WAD);
    assert.ok(outV2 > 0n);
    const reqInV2 = quoteHyperEvmV2ExactOut(v2, outV2);
    assert.ok(reqInV2 <= 100n * WAD);
    assert.ok(quoteHyperEvmV2ExactIn(v2, reqInV2) >= outV2);

    // Multi-tick V3 pool crossing 3 tick ranges (18/6 WHYPE/USDC: L ~ 5e17 gives ~1000+ WHYPE across ticks)
    const v3Base = makeMultiTickV3Pool({
      id: "prjx_v3_test",
      dex: "PRJX",
      priceWad: 25n * WAD,
      baseDecimals: 18,
      quoteDecimals: 6,
      feePpm: 500n,
      liqTier1: 300_000_000_000_000_000n,
      liqTier2: 500_000_000_000_000_000n,
      liqTier3: 900_000_000_000_000_000n,
    });
    const outV3 = quoteHyperEvmV3ExactIn({
      sqrtPriceX96: v3Base.sqrtPriceX96,
      feePpm: v3Base.feePpm,
      zeroForOne: true,
      ranges: v3Base.rangesDown,
    }, 1_500n * WAD);
    assert.ok(outV3 !== null && outV3 > 0n);
    const reqInV3 = quoteHyperEvmV3ExactOut({
      sqrtPriceX96: v3Base.sqrtPriceX96,
      feePpm: v3Base.feePpm,
      zeroForOne: true,
      ranges: v3Base.rangesDown,
    }, outV3);
    assert.ok(reqInV3 !== null && reqInV3 > 0n);
    assert.ok(reqInV3 <= 1_500n * WAD + 10n ** 14n);

    // Inverted token orientation (baseIsToken0 = false, e.g. kHYPE/WHYPE 18/18 decimals)
    const invV3 = makeMultiTickV3Pool({
      id: "nest_inv_v3",
      dex: "KittenSwap",
      priceWad: 1_030_000_000_000_000_000n,
      baseDecimals: 18,
      quoteDecimals: 18,
      baseIsToken0: false,
      feePpm: 100n,
      liqTier1: 5_000n * WAD,
      liqTier2: 10_000n * WAD,
      liqTier3: 20_000n * WAD,
    });
    const invBasis = optimizeHyperCoreBasisArb({
      direction: BASIS_DIRECTIONS.BUY_HYPEREVM_SELL_HYPERCORE,
      marketKind: "spot",
      baseDecimals: 18,
      quoteDecimals: 18,
      bbo: { bidWad: 1_055_000_000_000_000_000n, askWad: 1_057_000_000_000_000_000n },
      bids: [{ priceWad: 1_055_000_000_000_000_000n, sizeBaseRaw: 500n * WAD }],
      pools: [invV3],
      nativePriceInQuoteWad: WAD,
      coreWriter: { coreWriterDelayMs: 1_000 },
    });
    assert.equal(invBasis.ok, true);
    assert.ok(invBasis.netProfitWei > 0n);

    // 4-DEX HyperEVM split across HyperSwap V2, Laminar V2, PRJX V3, KittenSwap Algebra
    const pools = [
      { id: "hyperswap_v2", dex: "HyperSwap", kind: "v2", reserveIn: 5_000n * WAD, reserveOut: 126_000n * 10n ** 6n, feePpm: 3_000n },
      { id: "laminar_v2", dex: "Laminar", kind: "v2", reserveIn: 4_000n * WAD, reserveOut: 100_800n * 10n ** 6n, feePpm: 2_500n },
      {
        id: "prjx_v3",
        dex: "PRJX",
        kind: "v3",
        sqrtPriceX96: v3Base.sqrtPriceX96,
        zeroForOne: true,
        ranges: v3Base.rangesDown,
        feePpm: 500n,
      },
      {
        id: "kittenswap_alg",
        dex: "KittenSwap",
        kind: "algebra",
        sqrtPriceX96: v3Base.sqrtPriceX96,
        zeroForOne: true,
        ranges: v3Base.rangesDown,
        feePpm: 1_500n,
      },
    ];

    const split = splitRouteHyperEvmSwap({ amountIn: 1_200n * WAD, pools });
    assert.equal(split.ok, true);
    assert.equal(split.usedSplit, true);
    assert.ok(split.legs.length >= 2);
    assert.ok(split.amountOut > split.bestSinglePoolOut);
    assert.equal(split.legs.reduce((s, l) => s + l.amountIn, 0n), 1_200n * WAD);
    assert.equal(split.legs.reduce((s, l) => s + l.amountOut, 0n), split.amountOut);

    // Duplicate pool IDs must fail closed
    const dup = splitRouteHyperEvmSwap({ amountIn: 100n * WAD, pools: [pools[0], pools[0]] });
    assert.equal(dup.ok, false);
    assert.equal(dup.error, "DUPLICATE_POOL_ID");
  });

  it("optimizes both BUY_HYPEREVM_SELL_HYPERCORE and BUY_HYPERCORE_SELL_HYPEREVM and rejects thin/stale CoreWriter spreads", () => {
    const quoteUnit = 10n ** 6n;
    // Discounted HyperEVM pools (~$25.00) vs HyperCore L1 bid ($25.50 / ask $25.52) -> BUY_HYPEREVM_SELL_HYPERCORE
    const discountPools = [
      { id: "hyperswap_v2_d", dex: "HyperSwap", kind: "v2", baseReserve: 8_000n * WAD, quoteReserve: 200_000n * quoteUnit, feePpm: 3_000n },
      { id: "laminar_v2_d", dex: "Laminar", kind: "v2", baseReserve: 6_000n * WAD, quoteReserve: 150_300n * quoteUnit, feePpm: 2_000n },
      makeMultiTickV3Pool({
        id: "prjx_v3_d",
        dex: "PRJX",
        priceWad: 25_020_000_000_000_000_000n,
        baseDecimals: 18,
        quoteDecimals: 6,
        feePpm: 500n,
        liqTier1: 300_000_000_000_000_000n,
        liqTier2: 500_000_000_000_000_000n,
        liqTier3: 900_000_000_000_000_000n,
      }),
    ];

    const resBuyEvm = optimizeHyperCoreBasisArb({
      direction: "AUTO",
      marketKind: "perp",
      baseDecimals: 18,
      quoteDecimals: 6,
      bbo: { bidWad: 25_500_000_000_000_000_000n, askWad: 25_520_000_000_000_000_000n },
      bids: [
        { priceWad: 25_500_000_000_000_000_000n, sizeBaseRaw: 600n * WAD },
        { priceWad: 25_450_000_000_000_000_000n, sizeBaseRaw: 1_200n * WAD },
      ],
      asks: [
        { priceWad: 25_520_000_000_000_000_000n, sizeBaseRaw: 1_000n * WAD },
      ],
      pools: discountPools,
      rebalanceBufferBps: 5n,
      coreWriter: { l1BlockNumber: 500_000n, expectedL1BlockNumber: 500_002n, maxL1BlockLag: 5n, coreWriterDelayMs: 1_000 },
    });
    assert.equal(resBuyEvm.ok, true);
    assert.equal(resBuyEvm.direction, BASIS_DIRECTIONS.BUY_HYPEREVM_SELL_HYPERCORE);
    assert.equal(resBuyEvm.coreTakerFeePpm, DEFAULT_CORE_PERP_TAKER_FEE_PPM);
    assert.ok(resBuyEvm.splitOut >= resBuyEvm.bestSinglePoolOut);
    assert.ok(resBuyEvm.netProfitWei > 0n);
    assert.ok(resBuyEvm.rebalanceBufferQuote > 0n);
    assert.ok(resBuyEvm.adverseSelectionBufferBps >= 6n);

    // Premium HyperEVM pools (~$26.10) vs HyperCore L1 ask ($25.52) -> BUY_HYPERCORE_SELL_HYPEREVM (spot 0.070%)
    const premiumPools = [
      { id: "hyperswap_v2_p", dex: "HyperSwap", kind: "v2", baseReserve: 8_000n * WAD, quoteReserve: 208_800n * quoteUnit, feePpm: 3_000n },
      makeMultiTickV3Pool({
        id: "kittenswap_alg_p",
        dex: "KittenSwap",
        kind: "algebra",
        priceWad: 26_120_000_000_000_000_000n,
        baseDecimals: 18,
        quoteDecimals: 6,
        feePpm: 1_500n,
        liqTier1: 300_000_000_000_000_000n,
        liqTier2: 500_000_000_000_000_000n,
        liqTier3: 900_000_000_000_000_000n,
      }),
    ];
    const resBuyCore = optimizeHyperCoreBasisArb({
      direction: "AUTO",
      marketKind: "spot",
      baseDecimals: 18,
      quoteDecimals: 6,
      bbo: { bidWad: 25_500_000_000_000_000_000n, askWad: 25_520_000_000_000_000_000n },
      bids: [{ priceWad: 25_500_000_000_000_000_000n, sizeBaseRaw: 800n * WAD }],
      asks: [
        { priceWad: 25_520_000_000_000_000_000n, sizeBaseRaw: 500n * WAD },
        { priceWad: 25_560_000_000_000_000_000n, sizeBaseRaw: 1_000n * WAD },
      ],
      pools: premiumPools,
      coreWriter: { l1BlockNumber: 500_000n, expectedL1BlockNumber: 500_001n, maxL1BlockLag: 5n, coreWriterDelayMs: 1_000 },
    });
    assert.equal(resBuyCore.ok, true);
    assert.equal(resBuyCore.direction, BASIS_DIRECTIONS.BUY_HYPERCORE_SELL_HYPEREVM);
    assert.equal(resBuyCore.coreTakerFeePpm, DEFAULT_CORE_SPOT_TAKER_FEE_PPM);
    assert.ok(resBuyCore.splitOut >= resBuyCore.bestSinglePoolOut);
    assert.ok(resBuyCore.netProfitWei > 0n);

    // CoreWriter guard: thin spread smaller than 1-block adverse selection buffer (6 bps) MUST be rejected!
    // Pool at $25.490 vs Core bid $25.500 -> ~3.9 bps raw discount < 6 bps adverse selection buffer
    const thinPools = [
      { id: "prjx_v2_thin", dex: "PRJX", kind: "v2", baseReserve: 100_000n * WAD, quoteReserve: 2_549_000n * quoteUnit, feePpm: 0n },
    ];
    const thinRes = optimizeHyperCoreBasisArb({
      direction: BASIS_DIRECTIONS.BUY_HYPEREVM_SELL_HYPERCORE,
      marketKind: "perp",
      coreTakerFeePpm: 0n,
      baseDecimals: 18,
      quoteDecimals: 6,
      bbo: { bidWad: 25_500_000_000_000_000_000n, askWad: 25_510_000_000_000_000_000n },
      bids: [{ priceWad: 25_500_000_000_000_000_000n, sizeBaseRaw: 1_000n * WAD }],
      pools: thinPools,
      coreWriter: { coreWriterDelayMs: 1_000, sigma1dBp: 500n, zScale100: 300n },
    });
    assert.equal(thinRes.ok, false);
    assert.equal(thinRes.error, "THIN_SPREAD_BELOW_ADVERSE_SELECTION_BUFFER");

    // CoreWriter staleness / L1 block lag guard rejections
    const staleL1 = optimizeHyperCoreBasisArb({
      direction: BASIS_DIRECTIONS.BUY_HYPEREVM_SELL_HYPERCORE,
      bbo: { bidWad: 25_500_000_000_000_000_000n, askWad: 25_520_000_000_000_000_000n },
      bids: [{ priceWad: 25_500_000_000_000_000_000n, sizeBaseRaw: 500n * WAD }],
      pools: discountPools,
      coreWriter: { l1BlockNumber: 500_000n, expectedL1BlockNumber: 500_025n, maxL1BlockLag: 5n },
    });
    assert.equal(staleL1.ok, false);
    assert.equal(staleL1.error, "COREWRITER_STALE_L1_BLOCK_LAG");

    const staleClock = evaluateCoreWriterLatencyGuard({ quoteTsMs: 1_000_000n, nowMs: 1_010_000n, maxQuoteAgeMs: 5_000 });
    assert.equal(staleClock.ok, false);
    assert.ok(staleClock.reasons.includes("COREWRITER_STALE_TELEMETRY"));

    const zeroDelay = evaluateCoreWriterLatencyGuard({ coreWriterDelayMs: 0 });
    assert.equal(zeroDelay.ok, false);
    assert.ok(zeroDelay.reasons.includes("COREWRITER_DELAY_OUT_OF_BOUNDS"));
  });

  it("passes 200-trial randomized multi-DEX split-route vs HyperCore BBO stress proving splitOut >= bestSinglePoolOut, netProfitWei > 0n, and exact BigInt > 2^53", () => {
    const rng = makeRng(0x2026_1206_0068_0004n);
    const quoteUnit = 10n ** 6n;
    let multiLegSplitWins = 0;
    let above2Pow53NetProfitCount = 0;
    let above2Pow53SplitOutCount = 0;

    for (let trial = 0; trial < 200; trial++) {
      const isBuyEvm = trial % 2 === 0;
      const marketKind = trial % 3 === 0 ? "spot" : "perp";
      const coreFeePpm = marketKind === "spot" ? DEFAULT_CORE_SPOT_TAKER_FEE_PPM : DEFAULT_CORE_PERP_TAKER_FEE_PPM;

      // Base price $15..$85 in WAD (> 2^53)
      const basePriceInt = rng.rangeBig(15n, 85n);
      const basePriceWad = basePriceInt * WAD + rng.rangeBig(0n, 999n) * (WAD / 1000n);
      const bboHalfSpreadBps = rng.rangeBig(2n, 8n);
      const bidWad = (basePriceWad * (10_000n - bboHalfSpreadBps)) / 10_000n;
      const askWad = (basePriceWad * (10_000n + bboHalfSpreadBps)) / 10_000n;

      // Dislocation 80..320 bps so every trial has clear edge above fees + 1-block adverse selection buffer
      const dislocBps = rng.rangeBig(80n, 320n);
      const evmTargetMidWad = isBuyEvm
        ? (bidWad * (10_000n - dislocBps)) / 10_000n
        : (askWad * (10_000n + dislocBps)) / 10_000n;

      // Build 4 diverse HyperEVM DEX pools (HyperSwap V2, Laminar V2, PRJX V3 multi-tick, KittenSwap Algebra multi-tick)
      const jitter = (bpsRange) => {
        const d = rng.rangeBig(0n, bpsRange * 2n) - bpsRange;
        return (evmTargetMidWad * (10_000n + d)) / 10_000n;
      };

      const v2BaseA = rng.rangeBig(3_000n, 15_000n) * WAD;
      const pxA = jitter(15n);
      const v2QuoteA = (v2BaseA * pxA * quoteUnit) / (WAD * WAD);

      const v2BaseB = rng.rangeBig(2_500n, 14_000n) * WAD;
      const pxB = jitter(15n);
      const v2QuoteB = (v2BaseB * pxB * quoteUnit) / (WAD * WAD);

      const liqPrjx = rng.rangeBig(150_000_000_000_000_000n, 900_000_000_000_000_000n);
      const liqKitten = rng.rangeBig(150_000_000_000_000_000n, 900_000_000_000_000_000n);

      const pools = [
        {
          id: `hyperswap_v2_${trial}`,
          dex: "HyperSwap",
          kind: "v2",
          baseReserve: v2BaseA,
          quoteReserve: v2QuoteA,
          feePpm: rng.rangeBig(500n, 3_000n),
        },
        {
          id: `laminar_v2_${trial}`,
          dex: "Laminar",
          kind: "v2",
          baseReserve: v2BaseB,
          quoteReserve: v2QuoteB,
          feePpm: rng.rangeBig(500n, 3_000n),
        },
        makeMultiTickV3Pool({
          id: `prjx_v3_${trial}`,
          dex: "PRJX",
          kind: "v3",
          priceWad: jitter(12n),
          baseDecimals: 18,
          quoteDecimals: 6,
          feePpm: 500n,
          liqTier1: liqPrjx,
          liqTier2: (liqPrjx * 3n) / 2n,
          liqTier3: liqPrjx * 2n,
        }),
        makeMultiTickV3Pool({
          id: `kittenswap_alg_${trial}`,
          dex: "KittenSwap",
          kind: "algebra",
          priceWad: jitter(12n),
          baseDecimals: 18,
          quoteDecimals: 6,
          feePpm: rng.rangeBig(800n, 2_000n),
          liqTier1: liqKitten,
          liqTier2: (liqKitten * 3n) / 2n,
          liqTier3: liqKitten * 2n,
        }),
      ];

      // Multi-level HyperCore L1 orderbook depth ladder
      const l1BaseDepth = rng.rangeBig(400n, 1_500n) * WAD;
      const l2BaseDepth = rng.rangeBig(600n, 2_500n) * WAD;
      const bids = [
        { priceWad: bidWad, sizeBaseRaw: l1BaseDepth },
        { priceWad: (bidWad * 9_985n) / 10_000n, sizeBaseRaw: l2BaseDepth },
      ];
      const asks = [
        { priceWad: askWad, sizeBaseRaw: l1BaseDepth },
        { priceWad: (askWad * 10_015n) / 10_000n, sizeBaseRaw: l2BaseDepth },
      ];

      const l1Head = TWO_POW_53 + 100_000n + BigInt(trial);
      const res = optimizeHyperCoreBasisArb({
        direction: isBuyEvm ? BASIS_DIRECTIONS.BUY_HYPEREVM_SELL_HYPERCORE : BASIS_DIRECTIONS.BUY_HYPERCORE_SELL_HYPEREVM,
        marketKind,
        coreTakerFeePpm: coreFeePpm,
        baseDecimals: 18,
        quoteDecimals: 6,
        bbo: { bidWad, askWad },
        bids,
        asks,
        pools,
        gasPriceWei: rng.rangeBig(50_000_000n, 250_000_000n),
        nativePriceInQuoteWad: 25n * WAD,
        rebalanceBufferBps: rng.rangeBig(0n, 4n),
        coreWriter: {
          l1BlockNumber: l1Head,
          expectedL1BlockNumber: l1Head + rng.rangeBig(0n, 3n),
          maxL1BlockLag: 5n,
          coreWriterDelayMs: 1_000,
          sigma1dBp: 500n,
          zScale100: 300n,
        },
        searchChunks: 16,
        finalChunks: 32,
      });

      assert.equal(res.ok, true, `trial ${trial} failed: ${res.error}`);
      assert.equal(res.liveOrderCapable, false);
      assert.equal(res.liveBroadcastCapable, false);
      assert.ok(typeof res.splitOut === "bigint" && typeof res.bestSinglePoolOut === "bigint");
      assert.ok(res.splitOut >= res.bestSinglePoolOut, `trial ${trial}: splitOut < bestSinglePoolOut`);
      assert.ok(res.unconstrainedSplitOut >= res.bestSinglePoolOut, `trial ${trial}: unconstrainedSplitOut < bestSinglePoolOut`);
      assert.ok(res.netProfitWei > 0n, `trial ${trial}: netProfitWei <= 0n`);
      assert.ok(res.netProfitQuote > 0n, `trial ${trial}: netProfitQuote <= 0n`);

      // Exact leg sum conservation
      const legInSum = res.legs.reduce((acc, l) => acc + l.amountIn, 0n);
      const legOutSum = res.legs.reduce((acc, l) => acc + l.amountOut, 0n);
      assert.equal(legInSum, res.sizeIn, `trial ${trial}: legInSum !== sizeIn`);
      assert.equal(legOutSum, res.splitOut, `trial ${trial}: legOutSum !== splitOut`);

      if (res.usedSplit && res.splitOut > res.bestSinglePoolOut) multiLegSplitWins += 1;
      if (res.netProfitWei > TWO_POW_53) above2Pow53NetProfitCount += 1;
      if (res.splitOut > TWO_POW_53 || res.baseSizeRaw > TWO_POW_53) above2Pow53SplitOutCount += 1;
    }

    assert.ok(multiLegSplitWins >= 120, `expected strong multi-DEX split adoption across 200 trials, got ${multiLegSplitWins}`);
    assert.ok(above2Pow53NetProfitCount === 200, `expected all 200 trials to have netProfitWei > 2^53, got ${above2Pow53NetProfitCount}`);
    assert.ok(above2Pow53SplitOutCount === 200, `expected all 200 trials to process BigInt > 2^53, got ${above2Pow53SplitOutCount}`);
  });
});

// -----------------------------------------------------------------------------
// 3. HyperEVM Dual-Block Auction Scheduler (2M Small Block vs 30M Big Block)
// -----------------------------------------------------------------------------
describe("Wave 68 Track 4: HyperEVM Dual-Block Auction Scheduler (2M Small vs 30M Big)", () => {
  it("enforces canonical 2M/1.8M small-block and 30M/28M big-block gas caps and exact EIP-1559 bid invariants", () => {
    assert.equal(HYPEREVM_SMALL_BLOCK_GAS_LIMIT, 2_000_000n);
    assert.equal(HYPEREVM_SMALL_BLOCK_SAFETY_CEILING, 1_800_000n);
    assert.equal(HYPEREVM_SMALL_BLOCK_INTERVAL_MS, 1_000);
    assert.equal(HYPEREVM_BIG_BLOCK_GAS_LIMIT, 30_000_000n);
    assert.equal(HYPEREVM_BIG_BLOCK_SAFETY_CEILING, 28_000_000n);
    assert.equal(HYPEREVM_BIG_BLOCK_INTERVAL_MS, 60_000);
    assert.equal(LIVE_ORDER_CAPABLE, false);

    // Exact EIP-1559 bid: honors maxTxCostWei AND netProfitWei - priorityBidWei >= minNetProfitWei >= 1n
    const bid = computeEip1559PriorityBid({
      gasUnits: 450_000n,
      baseFeePerGasWei: 100_000_000n, // 0.1 gwei -> 45e12 wei base cost
      netProfitWei: 50_000_000_000_000_000n, // 0.05 HYPE
      maxTxCostWei: 20_000_000_000_000_000n, // 0.02 HYPE cap
      minNetProfitWei: 1_000_000_000_000_000n, // 0.001 HYPE floor
      bidShareBps: 4_000n,
    });
    assert.equal(bid.ok, true);
    assert.equal(bid.priorityBidWei, bid.maxPriorityFeePerGasWei * 450_000n);
    assert.ok(bid.totalTxCostWei <= 20_000_000_000_000_000n);
    assert.ok(bid.netProfitWei - bid.priorityBidWei >= 1_000_000_000_000_000n);
    assert.equal(bid.maxFeePerGasWei, bid.effectiveBaseFeePerGasWei + bid.maxPriorityFeePerGasWei);

    // Tight maxTxCostWei cap clamps priority bid cleanly
    const tightBid = computeEip1559PriorityBid({
      gasUnits: 500_000n,
      baseFeePerGasWei: 100_000_000n, // base cost = 50e12 wei
      netProfitWei: 10n * WAD,
      maxTxCostWei: 100_000_000_000_000n, // 100e12 wei cap -> max 50e12 priority wei
      minNetProfitWei: 1n,
      bidShareBps: 5_000n,
    });
    assert.equal(tightBid.ok, true);
    assert.ok(tightBid.totalTxCostWei <= 100_000_000_000_000n);
    assert.equal(tightBid.priorityBidWei, 50_000_000_000_000n);
    assert.ok(tightBid.netProfitAfterBidWei >= 1n);

    // Razor-thin netProfitWei === 1n with minNetProfitWei === 1n -> priorityBidWei === 0n, netAfter === 1n
    const razorBid = computeEip1559PriorityBid({
      gasUnits: 300_000n,
      baseFeePerGasWei: 100_000_000n,
      netProfitWei: 1n,
      maxTxCostWei: 1n * WAD,
      minNetProfitWei: 1n,
      bidShareBps: 9_000n,
    });
    assert.equal(razorBid.ok, true);
    assert.equal(razorBid.priorityBidWei, 0n);
    assert.equal(razorBid.netProfitAfterBidWei, 1n);

    // Fail-closed bid guards
    assert.equal(
      computeEip1559PriorityBid({ gasUnits: 300_000n, netProfitWei: 100n, maxTxCostWei: 1n * WAD, minNetProfitWei: 0n }).error,
      "MIN_NET_PROFIT_MUST_BE_AT_LEAST_1_WEI",
    );
    assert.equal(
      computeEip1559PriorityBid({ gasUnits: 300_000n, baseFeePerGasWei: 1_000_000_000n, netProfitWei: 1n * WAD, maxTxCostWei: 100_000_000_000_000n }).error,
      "BASE_FEE_EXCEEDS_MAX_TX_COST",
    );
    assert.equal(
      computeEip1559PriorityBid({ gasUnits: 300_000n, baseFeePerGasWei: 100_000_000n, netProfitWei: 500n, maxTxCostWei: 1n * WAD, minNetProfitWei: 1_000n }).error,
      "NET_PROFIT_BELOW_MIN_NET_FLOOR",
    );
  });

  it("routes high-urgency arbs to 1s SMALL_BLOCK_FAST and packs heavy cascades cleanly into 60s BIG_BLOCK_CASCADE <= 28M gas", () => {
    const opportunities = [
      // Urgent fast arbs (<= 1.8M gas -> 1s SMALL_BLOCK_FAST)
      { id: "arb_urgent_1", kind: "ARB", urgency: "URGENT", gasUnits: 420_000n, netProfitWei: 250_000_000_000_000_000n },
      { id: "arb_urgent_2", kind: "URGENT_LIQUIDATION", urgency: "URGENT", gasUnits: 680_000n, netProfitWei: 480_000_000_000_000_000n },
      { id: "arb_normal_1", kind: "ARB", urgency: "NORMAL", gasUnits: 550_000n, netProfitWei: 180_000_000_000_000_000n },
      // Overflow small-block arb: 420k + 680k + 550k = 1.65M -> adding 500k would exceed 1.8M, must defer!
      { id: "arb_normal_defer", kind: "ARB", urgency: "NORMAL", gasUnits: 500_000n, netProfitWei: 90_000_000_000_000_000n },
      // Urgent arb exceeding 1.8M with 5s max delay -> MUST reject fail-closed
      { id: "arb_too_big_urgent", kind: "ARB", urgency: "URGENT", gasUnits: 2_200_000n, netProfitWei: 1n * WAD, maxInclusionDelayMs: 5_000 },
      // Heavy multi-borrower cascades (> 1.8M gas or isCascade=true -> 60s BIG_BLOCK_CASCADE, total > 28M gas!)
      { id: "cascade_hi_density_1", kind: "CASCADE", gasUnits: 6_500_000n, netProfitWei: 4_500_000_000_000_000_000n },
      { id: "cascade_hi_density_2", kind: "CASCADE", gasUnits: 7_200_000n, netProfitWei: 5_100_000_000_000_000_000n },
      { id: "cascade_mid_density_3", kind: "CASCADE", gasUnits: 8_000_000n, netProfitWei: 3_600_000_000_000_000_000n },
      { id: "cascade_small_filler_4", kind: "CASCADE", isCascade: true, gasUnits: 5_800_000n, netProfitWei: 3_200_000_000_000_000_000n },
      { id: "cascade_low_density_5", kind: "CASCADE", gasUnits: 9_500_000n, netProfitWei: 1_200_000_000_000_000_000n },
      // Exceeds 28M big-block safety ceiling -> MUST reject
      { id: "cascade_oversize_reject", kind: "CASCADE", gasUnits: 29_000_000n, netProfitWei: 50n * WAD },
    ];

    const sched = scheduleDualBlockAuction(opportunities, {
      baseFeePerGasWei: 100_000_000n,
      maxTxCostWei: 2n * WAD,
      bigBlockMaxTxCostWei: 5n * WAD,
      minNetProfitWei: 1_000_000_000_000_000n,
    });

    assert.equal(sched.ok, true);
    assert.equal(sched.liveOrderCapable, false);
    assert.equal(sched.liveBroadcastCapable, false);
    assert.equal(sched.armed, false);

    // Small block fast lane verification
    assert.equal(sched.smallBlockFast.lane, BLOCK_LANES.SMALL_BLOCK_FAST);
    assert.equal(sched.smallBlockFast.blockIntervalMs, 1_000);
    assert.equal(sched.smallBlockFast.count, 3);
    assert.equal(sched.smallBlockFast.totalGasUnits, 1_650_000n);
    assert.ok(sched.smallBlockFast.totalGasUnits <= HYPEREVM_SMALL_BLOCK_SAFETY_CEILING);
    assert.ok(sched.smallBlockFast.totalGasUnits < HYPEREVM_SMALL_BLOCK_GAS_LIMIT);
    assert.equal(sched.smallBlockFast.deferred.length, 1);
    assert.equal(sched.smallBlockFast.deferred[0].id, "arb_normal_defer");

    // Urgent arbs come before NORMAL arb and get higher priority bid share (4000 bp vs 2500 bp)
    assert.equal(sched.smallBlockFast.scheduled[0].id, "arb_urgent_2"); // higher density among URGENT
    assert.equal(sched.smallBlockFast.scheduled[1].id, "arb_urgent_1");
    assert.equal(sched.smallBlockFast.scheduled[2].id, "arb_normal_1");
    assert.equal(sched.smallBlockFast.scheduled[0].bid.bidShareBps, 4_000n);
    assert.equal(sched.smallBlockFast.scheduled[2].bid.bidShareBps, 2_500n);
    for (const item of sched.smallBlockFast.scheduled) {
      assert.ok(item.bid.totalTxCostWei <= 2n * WAD);
      assert.ok(item.bid.netProfitWei - item.bid.priorityBidWei >= 1_000_000_000_000_000n);
    }

    // Big block cascade lane verification: packs 6.5M + 7.2M + 8.0M + 5.8M = 27.5M <= 28M!
    assert.equal(sched.bigBlockCascade.ok, true);
    assert.equal(sched.bigBlockCascade.lane, BLOCK_LANES.BIG_BLOCK_CASCADE);
    assert.equal(sched.bigBlockCascade.blockIntervalMs, 60_000);
    assert.equal(sched.bigBlockCascade.count, 4);
    assert.equal(sched.bigBlockCascade.totalGasUnits, 27_500_000n);
    assert.ok(sched.bigBlockCascade.totalGasUnits <= HYPEREVM_BIG_BLOCK_SAFETY_CEILING);
    assert.ok(sched.bigBlockCascade.totalGasUnits < HYPEREVM_BIG_BLOCK_GAS_LIMIT);
    assert.equal(sched.bigBlockCascade.totalNetProfitWei, 16_400_000_000_000_000_000n);
    assert.ok(sched.bigBlockCascade.batchBid.totalTxCostWei <= 5n * WAD);
    assert.ok(sched.bigBlockCascade.batchBid.netProfitWei - sched.bigBlockCascade.batchBid.priorityBidWei >= 1_000_000_000_000_000n);

    // Rejections verified
    const rejReasons = new Map(sched.rejected.map((r) => [r.id, r.reason]));
    assert.equal(rejReasons.get("arb_too_big_urgent"), "URGENT_EXCEEDS_SMALL_BLOCK_GAS_CAP");
    assert.equal(rejReasons.get("cascade_oversize_reject"), "EXCEEDS_BIG_BLOCK_SAFETY_CEILING");
  });

  it("uses exact cross-multiplied BigInt density above 2^53 and optimal branch-and-bound cascade packing", () => {
    // Two values whose float ratios would collide above 2^53, distinguished exactly by BigInt cross-multiplication
    const a = { id: "a", gasUnits: 1_000_000n, netProfitWei: TWO_POW_53 * 100n + 1n };
    const b = { id: "b", gasUnits: 1_000_000n, netProfitWei: TWO_POW_53 * 100n + 2n };
    assert.ok(compareProfitDensity(b, a) < 0); // b strictly denser than a

    // Classic knapsack case where exact packing beats density-greedy:
    // Cap = 28M; item A has slightly higher density (16M gas, 16.5 ETH) while B+C (14M + 14M = 28M, 14+14 = 28 ETH) beats A!
    const packed = packBigBlockCascade(
      [
        { id: "greedy_trap", gasUnits: 16_000_000n, netProfitWei: 16_500_000_000_000_000_000n },
        { id: "pair_1", gasUnits: 14_000_000n, netProfitWei: 14_000_000_000_000_000_000n },
        { id: "pair_2", gasUnits: 14_000_000n, netProfitWei: 14_000_000_000_000_000_000n },
      ],
      { maxTxCostWei: 10n * WAD, minNetProfitWei: 1n },
    );
    assert.equal(packed.ok, true);
    assert.equal(packed.exact, true);
    assert.equal(packed.totalGasUnits, 28_000_000n);
    assert.equal(packed.totalNetProfitWei, 28n * WAD);
    assert.deepEqual(packed.packed.map((x) => x.id).sort(), ["pair_1", "pair_2"]);

    // Tight maxTxCostWei constrains big-block gas ceiling automatically
    const costCapped = packBigBlockCascade(
      [
        { id: "c1", gasUnits: 10_000_000n, netProfitWei: 2n * WAD },
        { id: "c2", gasUnits: 10_000_000n, netProfitWei: 2n * WAD },
        { id: "c3", gasUnits: 8_000_000n, netProfitWei: 2n * WAD },
      ],
      {
        baseFeePerGasWei: 100_000_000n, // 0.1 gwei -> 18M gas = 0.0018 HYPE, 20M gas = 0.0020 HYPE
        maxTxCostWei: 1_900_000_000_000_000n, // 0.0019 HYPE -> caps gas at 19M -> packs c3(8M) + c1(10M) = 18M!
        minNetProfitWei: 1n,
      },
    );
    assert.equal(costCapped.ok, true);
    assert.equal(costCapped.totalGasUnits, 18_000_000n);
    assert.ok(costCapped.batchBid.totalTxCostWei <= 1_900_000_000_000_000n);
    assert.equal(classifyDualBlockOpportunity({ id: "x", gasUnits: 1_800_000n, netProfitWei: 1n }).lane, BLOCK_LANES.SMALL_BLOCK_FAST);
    assert.equal(classifyDualBlockOpportunity({ id: "y", gasUnits: 1_800_001n, netProfitWei: 1n }).lane, BLOCK_LANES.BIG_BLOCK_CASCADE);
  });
});

// -----------------------------------------------------------------------------
// 4. End-to-End Planner, Scanner Hook & Strictly Disarmed Runner Hook Integration
// -----------------------------------------------------------------------------
describe("Wave 68 Track 4: End-to-End Planner, Exports & Disarmed Runner Hook", () => {
  it("runs decode -> multi-DEX basis optimize -> dual-block schedule end-to-end and enforces HYPERCORE_ARB_LIVE_ARMED=0", () => {
    const quoteUnit = 10n ** 6n;
    const l1ReadBundle = {
      l1BlockNumberHex: encodeUint64Return(910_000_050n),
      expectedL1BlockNumber: 910_000_052n,
      maxL1BlockLag: 5n,
      perpAssetInfoHex: encodePerpAssetInfoReturn({ coin: "HYPE", marginTableId: 5n, szDecimals: 2, maxLeverage: 10, onlyIsolated: false }),
      markPxHex: encodeUint64Return(255_100n),
      oraclePxHex: encodeUint64Return(255_000n),
      bboHex: encodeBboReturn(255_000n, 255_200n),
      marketKind: "perp",
    };

    const req = {
      l1ReadBundle,
      basisRequests: [
        {
          id: "hype_discount_basis",
          direction: "AUTO",
          marketKind: "perp",
          baseDecimals: 18,
          quoteDecimals: 6,
          bids: [{ priceWad: 25_500_000_000_000_000_000n, sizeBaseRaw: 800n * WAD }],
          asks: [{ priceWad: 25_520_000_000_000_000_000n, sizeBaseRaw: 800n * WAD }],
          pools: [
            { id: "hs_v2", dex: "HyperSwap", kind: "v2", baseReserve: 6_000n * WAD, quoteReserve: 149_400n * quoteUnit, feePpm: 2_500n },
            { id: "lam_v2", dex: "Laminar", kind: "v2", baseReserve: 5_000n * WAD, quoteReserve: 124_600n * quoteUnit, feePpm: 2_000n },
          ],
          coreWriter: { coreWriterDelayMs: 1_000 },
        },
      ],
      extraCascadeOpportunities: [
        { id: "liq_cascade_batch_1", kind: "CASCADE", gasUnits: 6_000_000n, netProfitWei: 3n * WAD },
        { id: "liq_cascade_batch_2", kind: "CASCADE", gasUnits: 7_500_000n, netProfitWei: 4n * WAD },
      ],
      schedulerConfig: {
        baseFeePerGasWei: 100_000_000n,
        maxTxCostWei: 2n * WAD,
        minNetProfitWei: 1_000_000_000_000n,
      },
    };

    // Direct planner + scanner hook + precompile re-export
    const direct = planHyperCoreBasisOverdrive(req);
    assert.equal(direct.ok, true);
    assert.equal(direct.liveOrderCapable, false);
    assert.equal(direct.liveBroadcastCapable, false);
    assert.equal(direct.decodedL1.ok, true);
    assert.equal(direct.basisPlans[0].ok, true);
    assert.equal(direct.schedule.smallBlockFast.count, 1);
    assert.equal(direct.schedule.smallBlockFast.scheduled[0].id, "hype_discount_basis");
    assert.equal(direct.schedule.bigBlockCascade.count, 2);
    assert.equal(direct.schedule.bigBlockCascade.totalGasUnits, 13_500_000n);

    const viaScanner = evaluateBasisOverdrivePlan(req);
    assert.equal(viaScanner.ok, true);
    assert.equal(viaScanner.schedule.smallBlockFast.count, 1);

    assert.equal(precompileDecodeL1ReadBundle(l1ReadBundle).ok, true);
    assert.equal(precompileEncodePerpAssetInfoCall(159).target, L1READ_PRECOMPILES.perpAssetInfo);

    // Runner-wired hook enforces HYPERCORE_ARB_LIVE_ARMED=0
    const viaRunner = evaluateHyperCoreBasisOverdrive(req, { env: { HYPERCORE_ARB_LIVE_ARMED: "0" } });
    assert.equal(viaRunner.ok, true);
    assert.equal(viaRunner.runnerWired, true);
    assert.equal(viaRunner.liveArmed, false);
    assert.equal(viaRunner.liveOrderCapable, false);
    assert.equal(viaRunner.liveBroadcastCapable, false);
    assert.equal(viaRunner.broadcastsAttempted, 0);

    assert.throws(
      () => evaluateHyperCoreBasisOverdrive(req, { env: { HYPERCORE_ARB_LIVE_ARMED: "1" } }),
      (e) => e instanceof SafetyError && e.code === "LIVE_ARMED_REFUSED",
    );
  });
});
