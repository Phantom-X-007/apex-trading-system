/**
 * APEX Wave 20-B — Comprehensive Unit Test Suite for hypercore_evm_arb/ (Pure Lane A).
 *
 * Covers (60+ assertions, zero network I/O, zero external dependencies):
 *   1. HyperCore precompile 0x0807/0x0808/0x0809/0x080e pure-BigInt ABI encoding/decoding & WAD scaling
 *   2. Fail-closed rejection of zero, negative, overflowed, truncated, reverted, and crossed/locked BBO reads
 *   3. Single-Multicall3 batching with V3 slot0, 6-word Slipstream, Algebra globalState, V2 getReserves, WOOFi querySwap
 *   4. Track 1 zero-capital cross-pool lead-lag arb math, leader/laggard detection & deterministic priority ranking
 *   5. Track 2 basis dislocation (no mid-fill mirage) & perp mark/oracle funding-stress / OI-squeeze alerts
 *   6. Strict 5-method read-only RPC allowlist (throws BEFORE fetch() on send/sign/tx methods)
 *   7. Wrong-chain rejection (chainId !== 999) and multi-endpoint failover
 *   8. HALT file fail-closed, persisted rolling breaker & corrupt state fail-closed
 *   9. redactUrl() & scrubSecrets() coverage
 *  10. HYPERCORE_ARB_LIVE_ARMED=0 fail-closed enforcement (exit code 2 before network I/O) & CLI --sample/--once flows
 */
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, it } from "node:test";
import {
  BROADCAST_CAPABLE,
  FN_AGGREGATE3,
  HYPEREVM_CHAIN_ID,
  MULTICALL3_ADDRESS,
  READ_ONLY_RPC_METHODS,
  SafetyError,
  USD_MICRO,
  WAD,
  abiDecode,
  abiEncode,
  appendEvent,
  assertDisarmed,
  assertReadOnlyMethod,
  checkHalt,
  computeGasCostUsdMicro,
  createCircuitBreaker,
  errText,
  makeFailoverRpc,
  makeRpc,
  redactUrl,
  scrubSecrets,
  selector,
  writeHalt,
} from "../../rpc_safety.mjs";
import {
  FN_GET_RESERVES,
  FN_GLOBAL_STATE,
  FN_LIQUIDITY,
  FN_SLOT0,
  PRECOMPILE_ADDRESSES,
  decodeBbo,
  decodeGetReservesPrice,
  decodeGlobalStatePrice,
  decodeMarkPx,
  decodeOraclePx,
  decodeSlot0Price,
  decodeSpotPx,
  decodeWoofiQueryPrice,
  encodeBboCall,
  encodeMarkPxCall,
  encodeOraclePxCall,
  encodeSpotPxCall,
  normalizePerpPxToWad,
  normalizeSpotPxToWad,
  readCoreAndPoolsSnapshot,
  spotBboAssetIndex,
  sqrtPriceX96ToPriceWad,
  wadPriceToSqrtPriceX96,
  wadToPerpRawPx,
  wadToSpotRawPx,
} from "../../precompile_reader.mjs";
import {
  DEFAULT_CORE_ASSETS,
  DEFAULT_HYPEREVM_POOLS,
  evaluateCrossPoolLagArb,
  evaluateFundingStressSignal,
  evaluatePoolBasisSignal,
  scanDislocations,
} from "../../dislocation_scanner.mjs";
import {
  DEFAULT_HYPERCORE_PERP_FEE_PPM,
  FLEET_KERNELS_CONTRACT,
  PGA_ADVISORY_SCHEMA,
  TRACK2_COREWRITER_ATOMIC_STATUS,
  createHyperEvmWsNewHeadsTrigger,
  createSampleRpc,
  evaluateDislocationWithCoreWriterBuffer,
  evaluateHypercoreEvmArbQuote,
  loadNativeHypercoreKernel,
  main,
  mcHypercoreEvmArbQuoteTwin,
  nativeHypercoreKernelStatus,
  quoteHypercoreEvmArb,
  readPgaFeeAdvisory,
  validateHyperEvmWsUrl,
} from "../../hypercore_arb_runner.mjs";

function mkTmpDir(prefix = "apex-hc-arb-") {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

function makeStdoutCapture() {
  const lines = [];
  return {
    lines,
    stream: {
      write(chunk) {
        lines.push(String(chunk));
        return true;
      },
    },
  };
}

// ---------------------------------------------------------------------------------------------------------------
// 1. Precompile ABI Encoding, Exact BigInt WAD Normalization & Fail-Closed Decoding
// ---------------------------------------------------------------------------------------------------------------
describe("HyperCore precompile encoding, decoding & exact BigInt WAD normalization", () => {
  it("verifies known Solidity selectors and canonical precompile addresses", () => {
    assert.equal(FN_AGGREGATE3.selector, "0x82ad56cb");
    assert.equal(FN_SLOT0.selector, "0x3850c7bd");
    assert.equal(FN_GLOBAL_STATE.selector, "0xe76c01e4");
    assert.equal(FN_GET_RESERVES.selector, "0x0902f1ac");
    assert.equal(FN_LIQUIDITY.selector, "0x1a686502");
    assert.equal(PRECOMPILE_ADDRESSES.markPx, "0x0000000000000000000000000000000000000806");
    assert.equal(PRECOMPILE_ADDRESSES.oraclePx, "0x0000000000000000000000000000000000000807");
    assert.equal(PRECOMPILE_ADDRESSES.spotPx, "0x0000000000000000000000000000000000000808");
    assert.equal(PRECOMPILE_ADDRESSES.l1BlockNumber, "0x0000000000000000000000000000000000000809");
    assert.equal(PRECOMPILE_ADDRESSES.bbo, "0x000000000000000000000000000000000000080e");
    assert.equal(spotBboAssetIndex(107), 10_107);
    assert.equal(spotBboAssetIndex(0), 10_000);
  });

  it("encodes raw uint32 precompile calldata without 4-byte function selector", () => {
    const m = encodeMarkPxCall(159);
    const o = encodeOraclePxCall(0);
    const s = encodeSpotPxCall(107);
    const b = encodeBboCall(10_107);

    assert.equal(m.target, PRECOMPILE_ADDRESSES.markPx);
    assert.equal(m.callData, `0x${(159n).toString(16).padStart(64, "0")}`);
    assert.equal(o.target, PRECOMPILE_ADDRESSES.oraclePx);
    assert.equal(o.callData, `0x${"0".repeat(64)}`);
    assert.equal(s.target, PRECOMPILE_ADDRESSES.spotPx);
    assert.equal(s.callData, `0x${(107n).toString(16).padStart(64, "0")}`);
    assert.equal(b.target, PRECOMPILE_ADDRESSES.bbo);
    assert.equal(b.callData, `0x${(10_107n).toString(16).padStart(64, "0")}`);
    assert.throws(() => encodeMarkPxCall(-1), (e) => e instanceof SafetyError && e.code === "INVALID_PRECOMPILE_INDEX");
    assert.throws(() => encodeBboCall(0x1_0000_0000), (e) => e instanceof SafetyError && e.code === "INVALID_PRECOMPILE_INDEX");
  });

  it("normalizes perp precompile prices by 10^(6 - szDecimals) into exact 1e18 WAD", () => {
    // BTC perp (szDecimals=5 -> 10^1): raw=950005 => $95,000.5
    const btc = normalizePerpPxToWad(950_005n, 5);
    assert.equal(btc.ok, true);
    assert.equal(btc.scaleDecimals, 1);
    assert.equal(btc.wad, 95_000_500_000_000_000_000_000n);

    // HYPE perp (szDecimals=2 -> 10^4): raw=251234 => $25.1234
    const hype = normalizePerpPxToWad(251_234n, 2);
    assert.equal(hype.ok, true);
    assert.equal(hype.scaleDecimals, 4);
    assert.equal(hype.wad, 25_123_400_000_000_000_000n);

    // ETH perp (szDecimals=4 -> 10^2): raw=320050 => $3,200.50
    const eth = normalizePerpPxToWad(320_050n, 4);
    assert.equal(eth.ok, true);
    assert.equal(eth.wad, 3_200_500_000_000_000_000_000n);

    // Integer-lot perp (szDecimals=0 -> 10^6): raw=250000 => $0.25
    const meme = normalizePerpPxToWad(250_000n, 0);
    assert.equal(meme.ok, true);
    assert.equal(meme.wad, 250_000_000_000_000_000n);

    // Max perp szDecimals=6 -> 10^0: raw=123 => $123
    const d6 = normalizePerpPxToWad(123n, 6);
    assert.equal(d6.ok, true);
    assert.equal(d6.wad, 123n * WAD);
    assert.throws(() => normalizePerpPxToWad(100n, 7), (e) => e instanceof SafetyError);
  });

  it("normalizes spot precompile prices by 10^(8 - baseSzDecimals) into exact 1e18 WAD", () => {
    // HYPE/USDC spot (baseSzDecimals=2 -> 10^6): raw=25123400 => $25.1234
    const hype = normalizeSpotPxToWad(25_123_400n, 2);
    assert.equal(hype.ok, true);
    assert.equal(hype.scaleDecimals, 6);
    assert.equal(hype.wad, 25_123_400_000_000_000_000n);

    // UBTC/USDC spot (baseSzDecimals=5 -> 10^3): raw=95000500 => $95,000.50
    const btc = normalizeSpotPxToWad(95_000_500n, 5);
    assert.equal(btc.ok, true);
    assert.equal(btc.wad, 95_000_500_000_000_000_000_000n);

    // PURR/USDC spot (baseSzDecimals=0 -> 10^8): raw=18520000 => $0.1852
    const purr = normalizeSpotPxToWad(18_520_000n, 0);
    assert.equal(purr.ok, true);
    assert.equal(purr.wad, 185_200_000_000_000_000n);

    // baseSzDecimals=8 -> 10^0: raw=42 => $42
    const d8 = normalizeSpotPxToWad(42n, 8);
    assert.equal(d8.ok, true);
    assert.equal(d8.wad, 42n * WAD);
    assert.throws(() => normalizeSpotPxToWad(100n, 9), (e) => e instanceof SafetyError);
  });

  it("decodes markPx, oraclePx, spotPx, and bbo ABI words cleanly and fails closed on invalid/crossed/zero inputs", () => {
    const markHex = abiEncode(["uint64"], [255_000n]);
    const oracleHex = abiEncode(["uint64"], [254_000n]);
    const spotHex = abiEncode(["uint64"], [25_500_000n]);
    const bboHex = abiEncode(["uint64", "uint64"], [25_490_000n, 25_510_000n]);

    assert.equal(decodeMarkPx(markHex, 2).wad, 25_500_000_000_000_000_000n);
    assert.equal(decodeOraclePx(oracleHex, 2).wad, 25_400_000_000_000_000_000n);
    assert.equal(decodeSpotPx(spotHex, 2).wad, 25_500_000_000_000_000_000n);

    const bbo = decodeBbo(bboHex, { marketKind: "spot", szDecimals: 2 });
    assert.equal(bbo.ok, true);
    assert.equal(bbo.bidWad, 25_490_000_000_000_000_000n);
    assert.equal(bbo.askWad, 25_510_000_000_000_000_000n);
    assert.equal(bbo.midWad, 25_500_000_000_000_000_000n);

    // Fail-closed: zero price, negative price, uint64 overflow, truncated hex
    assert.equal(decodeMarkPx(abiEncode(["uint64"], [0n]), 2).ok, false);
    assert.equal(decodeMarkPx(abiEncode(["uint64"], [0n]), 2).error, "ZERO_PRICE");
    assert.equal(normalizePerpPxToWad(-1n, 2).error, "NEGATIVE_PRICE");
    assert.equal(normalizeSpotPxToWad(0n, 2).error, "ZERO_PRICE");
    assert.equal(decodeSpotPx(`0x${(1n << 64n).toString(16).padStart(64, "0")}`, 2).error, "UINT64_OVERFLOW");
    assert.equal(decodeOraclePx("0x1234", 2).error, "INVALID_WORD_LENGTH");

    // Fail-closed: zero bid, zero ask, locked BBO (bid == ask), crossed BBO (bid > ask), truncated BBO
    assert.equal(decodeBbo(abiEncode(["uint64", "uint64"], [0n, 25_510_000n]), { marketKind: "spot", szDecimals: 2 }).error, "ZERO_BID");
    assert.equal(decodeBbo(abiEncode(["uint64", "uint64"], [25_490_000n, 0n]), { marketKind: "spot", szDecimals: 2 }).error, "ZERO_ASK");
    assert.equal(decodeBbo(abiEncode(["uint64", "uint64"], [25_500_000n, 25_500_000n]), { marketKind: "spot", szDecimals: 2 }).error, "CROSSED_BBO");
    assert.equal(decodeBbo(abiEncode(["uint64", "uint64"], [25_520_000n, 25_500_000n]), { marketKind: "spot", szDecimals: 2 }).error, "CROSSED_BBO");
    assert.equal(decodeBbo(markHex, { marketKind: "spot", szDecimals: 2 }).error, "INVALID_BBO_LENGTH");
  });
});

// ---------------------------------------------------------------------------------------------------------------
// 2. DEX Pool Pure-BigInt Decoders & Single Multicall3 Snapshot
// ---------------------------------------------------------------------------------------------------------------
describe("HyperEVM DEX decoders and single-Multicall3 snapshot", () => {
  it("decodes V3 slot0 (normal + inverted token ordering + 6-word Slipstream), Algebra globalState, V2 getReserves, and WOOFi querySwap", () => {
    // V3 WHYPE(18)/USDC(6) at $25.00
    const px25 = 25n * WAD;
    const sqrtNormal = wadPriceToSqrtPriceX96(px25, { baseDecimals: 18, quoteDecimals: 6, baseIsToken0: true });
    const slot0Hex = abiEncode(["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"], [sqrtNormal, -244123n, 0n, 1n, 1n, 0n, true]);
    const decNormal = decodeSlot0Price(slot0Hex, { baseDecimals: 18, quoteDecimals: 6, baseIsToken0: true });
    assert.equal(decNormal.ok, true);
    assert.equal(decNormal.tick, -244123);
    assert.ok(decNormal.priceWad >= px25 - 10n ** 12n && decNormal.priceWad <= px25 + 10n ** 12n);

    // Inverted token order: USDC(6) is token0, WHYPE(18) is token1, still $25.00
    const sqrtInv = wadPriceToSqrtPriceX96(px25, { baseDecimals: 18, quoteDecimals: 6, baseIsToken0: false });
    const slipstream6Word = abiEncode(["uint160", "int24", "uint16", "uint16", "uint16", "bool"], [sqrtInv, 244123n, 0n, 1n, 1n, true]);
    const decInv = decodeSlot0Price(slipstream6Word, { baseDecimals: 18, quoteDecimals: 6, baseIsToken0: false });
    assert.equal(decInv.ok, true);
    assert.ok(decInv.priceWad >= px25 - 10n ** 12n && decInv.priceWad <= px25 + 10n ** 12n);

    // Algebra globalState with dynamic fee 1500 ppm (15 bp)
    const algHex = abiEncode(["uint160", "int24", "uint16", "uint8", "uint16", "bool"], [sqrtNormal, 10n, 1500n, 0n, 0n, true]);
    const decAlg = decodeGlobalStatePrice(algHex, { baseDecimals: 18, quoteDecimals: 6, baseIsToken0: true });
    assert.equal(decAlg.ok, true);
    assert.equal(decAlg.dynamicFeePpm, 1500n);

    // V2 getReserves: 1000 WHYPE (18) and 25,000 USDC (6) => exact $25.00
    const v2Hex = abiEncode(["uint112", "uint112", "uint32"], [1000n * WAD, 25_000n * USD_MICRO, 1_764_220_000n]);
    const decV2 = decodeGetReservesPrice(v2Hex, { baseDecimals: 18, quoteDecimals: 6, baseIsToken0: true });
    assert.equal(decV2.ok, true);
    assert.equal(decV2.priceWad, 25n * WAD);
    assert.equal(
      decodeGetReservesPrice(abiEncode(["uint112", "uint112", "uint32"], [0n, 1000n, 1n]), { baseDecimals: 18, quoteDecimals: 6 }).error,
      "ZERO_RESERVES",
    );

    // WOOFi querySwap: 10 WHYPE -> 255 USDC => exact $25.50
    const wooHex = abiEncode(["uint256"], [255n * USD_MICRO]);
    const decWoo = decodeWoofiQueryPrice(wooHex, { fromAmount: 10n * WAD, baseDecimals: 18, quoteDecimals: 6 });
    assert.equal(decWoo.ok, true);
    assert.equal(decWoo.priceWad, 25_500_000_000_000_000_000n);
    assert.equal(
      decodeWoofiQueryPrice(abiEncode(["uint256"], [0n]), { fromAmount: 10n * WAD, baseDecimals: 18, quoteDecimals: 6 }).error,
      "ZERO_WOOFI_QUOTE",
    );
  });

  it("batches HyperCore precompiles + HyperEVM DEX reads into ONE Multicall3 aggregate3 call and fails closed on reverted precompile", async () => {
    let ethCallCount = 0;
    const sampleRpc = createSampleRpc({ nowMs: 1_764_220_000_000 });
    const countingRpc = {
      async call(method, params) {
        if (method === "eth_call") ethCallCount++;
        return sampleRpc.call(method, params);
      },
    };

    const snap = await readCoreAndPoolsSnapshot(countingRpc, {
      assets: DEFAULT_CORE_ASSETS,
      pools: DEFAULT_HYPEREVM_POOLS,
    });
    assert.equal(ethCallCount, 1, "all precompile + DEX reads must fit in ONE Multicall3 aggregate3 eth_call");
    assert.ok(snap.totalSubcalls >= 25);
    assert.equal(snap.coreAssets["WHYPE/USDC"].ok, true);
    assert.equal(snap.coreAssets["UBTC/USDC"].ok, true);
    assert.equal(snap.coreAssets["PURR/USDC"].ok, true);
    assert.equal(snap.poolStates.filter((p) => p.ok).length, DEFAULT_HYPEREVM_POOLS.length);

    // Simulate failed precompile read (e.g., RPC node without HyperCore state)
    const failingCoreRpc = {
      async call(method, params) {
        if (method === "eth_call" && params[0]?.to?.toLowerCase() === MULTICALL3_ADDRESS.toLowerCase()) {
          // Return 4 failed subcalls for markPx, oraclePx, spotPx, bbo
          return abiEncode(
            [{ array: { tuple: ["bool", "bytes"] } }],
            [[[false, "0x"], [false, "0x"], [false, "0x"], [false, "0x"]]],
          );
        }
        throw new Error("unexpected");
      },
    };
    const badSnap = await readCoreAndPoolsSnapshot(failingCoreRpc, {
      assets: [DEFAULT_CORE_ASSETS[0]],
      pools: [],
    });
    assert.equal(badSnap.coreAssets["WHYPE/USDC"].ok, false);
    assert.equal(badSnap.coreAssets["WHYPE/USDC"].bboOk, false);
    assert.ok(badSnap.coreAssets["WHYPE/USDC"].errors.includes("bbo:PRECOMPILE_CALL_FAILED"));
  });
});

// ---------------------------------------------------------------------------------------------------------------
// 3. Track 1 Cross-Pool Lag Arb & Track 2 Basis + Funding-Stress Scanner
// ---------------------------------------------------------------------------------------------------------------
describe("Track 1 cross-pool lead-lag arb & Track 2 basis / funding-stress alerts", () => {
  it("computes exact BigInt zero-capital cross-pool lead-lag edge and flags BUY_LAGGING_SELL_LEADER & BUY_LEADER_SELL_LAGGING", () => {
    const gasUsdMicro = computeGasCostUsdMicro({
      gasUnits: 280_000n,
      gasPriceWei: 100_000_000n, // 0.1 gwei
      hypeUsdMicro: 25_500_000n, // $25.50
    });
    assert.equal(gasUsdMicro, 714n); // ceil(280000 * 1e8 * 25.5e6 / 1e18) = ceil(714) = $0.000714

    // Case A: Core jumped UP to $25.50; PRJX repriced to $25.50; HyperSwap lags at $25.35 (~59 bp spread)
    const up = evaluateCrossPoolLagArb({
      pair: "WHYPE/USDC",
      poolA: { poolId: "prjx_5bp", dex: "PRJX", priceWad: 25_5000n * 10n ** 14n, feeBp: 5n, flashNotionalUsdMicro: 10_000n * USD_MICRO },
      poolB: { poolId: "hyperswap_5bp", dex: "HyperSwap", priceWad: 25_3500n * 10n ** 14n, feeBp: 5n, flashNotionalUsdMicro: 10_000n * USD_MICRO },
      coreRefMidWad: 25_5000n * 10n ** 14n,
      gasCostUsdMicro: gasUsdMicro,
    });
    assert.equal(up.actionable, true);
    assert.equal(up.leadLagConfirmed, true);
    assert.equal(up.priority, "IMMEDIATE_LEAD_LAG");
    assert.equal(up.lagDirection, "BUY_LAGGING_SELL_LEADER");
    assert.equal(up.leaderPoolId, "prjx_5bp");
    assert.equal(up.laggingPoolId, "hyperswap_5bp");
    assert.equal(up.spreadBp, 59n); // floor(0.15 * 10000 / 25.35) = 59 bp
    assert.equal(up.gasBp, 1n);     // ceil(714 * 10000 / 10_000_000_000) = 1 bp
    assert.equal(up.netEdgeBp, 48n); // 59 - 5 - 5 - 0 - 1 = 48 bp
    assert.ok(up.netProfitUsdMicro > 49n * USD_MICRO);

    // Case B: Core dropped DOWN to $25.00; PRJX repriced to $25.00; HyperSwap lags stale HIGH at $25.15
    const down = evaluateCrossPoolLagArb({
      pair: "WHYPE/USDC",
      poolA: { poolId: "prjx_5bp", dex: "PRJX", priceWad: 25_0000n * 10n ** 14n, feeBp: 5n, flashNotionalUsdMicro: 10_000n * USD_MICRO },
      poolB: { poolId: "hyperswap_5bp", dex: "HyperSwap", priceWad: 25_1500n * 10n ** 14n, feeBp: 5n, flashNotionalUsdMicro: 10_000n * USD_MICRO },
      coreRefMidWad: 25_0000n * 10n ** 14n,
      gasCostUsdMicro: gasUsdMicro,
    });
    assert.equal(down.actionable, true);
    assert.equal(down.leadLagConfirmed, true);
    assert.equal(down.lagDirection, "BUY_LEADER_SELL_LAGGING");
    assert.equal(down.leaderPoolId, "prjx_5bp");
    assert.equal(down.laggingPoolId, "hyperswap_5bp");

    // Case C: Non-confirmed cross-pool dislocation (neither pool within 15 bp of Core) gets HIGH_CROSS_POOL (rank 2)
    const noLead = evaluateCrossPoolLagArb({
      pair: "WHYPE/USDC",
      poolA: { poolId: "a", dex: "PRJX", priceWad: 25_0000n * 10n ** 14n, feeBp: 5n, flashNotionalUsdMicro: 10_000n * USD_MICRO },
      poolB: { poolId: "b", dex: "HyperSwap", priceWad: 25_2000n * 10n ** 14n, feeBp: 5n, flashNotionalUsdMicro: 10_000n * USD_MICRO },
      coreRefMidWad: 26_0000n * 10n ** 14n,
      gasCostUsdMicro: gasUsdMicro,
    });
    assert.equal(noLead.actionable, true);
    assert.equal(noLead.leadLagConfirmed, false);
    assert.equal(noLead.priority, "HIGH_CROSS_POOL");
    assert.ok(up.priorityRank < noLead.priorityRank);

    // Case D: Spread inside fee band -> not actionable
    const dead = evaluateCrossPoolLagArb({
      pair: "WHYPE/USDC",
      poolA: { poolId: "a", dex: "PRJX", priceWad: 25_5000n * 10n ** 14n, feeBp: 5n, flashNotionalUsdMicro: 10_000n * USD_MICRO },
      poolB: { poolId: "b", dex: "HyperSwap", priceWad: 25_5100n * 10n ** 14n, feeBp: 5n, flashNotionalUsdMicro: 10_000n * USD_MICRO },
      coreRefMidWad: 25_5050n * 10n ** 14n,
      gasCostUsdMicro: gasUsdMicro,
    });
    assert.equal(dead.actionable, false);
    assert.equal(dead.skipReason, "BELOW_MIN_EDGE");
  });

  it("evaluates Track 2 basis dislocation against Core BBO touch (no mid-fill mirage) and mark/oracle OI-squeeze alerts", () => {
    const coreBid = 25_4800n * 10n ** 14n;
    const coreAsk = 25_5200n * 10n ** 14n;

    // Strictly inside Core BBO -> actionableBasisBp === 0n (no mid-fill illusion!)
    const inside = evaluatePoolBasisSignal({
      pair: "WHYPE/USDC",
      pool: { poolId: "p1", dex: "PRJX", priceWad: 25_5000n * 10n ** 14n, feeBp: 5n },
      coreBidWad: coreBid,
      coreAskWad: coreAsk,
    });
    assert.equal(inside.ok, true);
    assert.equal(inside.side, "INSIDE_CORE_BBO");
    assert.equal(inside.actionableBasisBp, 0n);
    assert.equal(inside.alert, false);
    assert.equal(inside.nonAtomicReadOnly, true);

    // DEX discount below Core bid -> ELEVATED / EXTREME
    const disc = evaluatePoolBasisSignal({
      pair: "WHYPE/USDC",
      pool: { poolId: "p2", dex: "HyperSwap", priceWad: 25_2000n * 10n ** 14n, feeBp: 5n },
      coreBidWad: coreBid,
      coreAskWad: coreAsk,
    });
    assert.equal(disc.side, "DEX_DISCOUNT_TO_CORE_BID");
    assert.equal(disc.actionableBasisBp, 111n); // floor(0.28 * 10000 / 25.20) = 111 bp
    assert.equal(disc.severity, "EXTREME");
    assert.equal(disc.alert, true);

    // DEX premium above Core ask -> ELEVATED
    const prem = evaluatePoolBasisSignal({
      pair: "WHYPE/USDC",
      pool: { poolId: "p3", dex: "Laminar", priceWad: 25_6000n * 10n ** 14n, feeBp: 25n },
      coreBidWad: coreBid,
      coreAskWad: coreAsk,
    });
    assert.equal(prem.side, "DEX_PREMIUM_TO_CORE_ASK");
    assert.equal(prem.actionableBasisBp, 31n);
    assert.equal(prem.severity, "ELEVATED");
    assert.equal(prem.alert, true);

    // Crossed BBO fails closed
    assert.equal(
      evaluatePoolBasisSignal({
        pair: "WHYPE/USDC",
        pool: { poolId: "p1", dex: "PRJX", priceWad: 25_5000n * 10n ** 14n, feeBp: 5n },
        coreBidWad: coreAsk,
        coreAskWad: coreBid,
      }).ok,
      false,
    );

    // Track 2b: Funding stress & OI-squeeze alerts
    const squeeze = evaluateFundingStressSignal({
      assetId: "WHYPE/USDC",
      pair: "WHYPE/USDC",
      markPxWad: 25_6785n * 10n ** 14n,
      oraclePxWad: 25_5000n * 10n ** 14n,
      spotPxWad: 25_5000n * 10n ** 14n,
    });
    assert.equal(squeeze.alert, true);
    assert.equal(squeeze.regime, "OI_SQUEEZE");
    assert.equal(squeeze.direction, "LONG_CROWDING_POSITIVE_FUNDING");
    assert.equal(squeeze.markOraclePremiumBp, 70n);
    assert.equal(squeeze.perpSpotBasisBp, 70n);

    // Short crowding negative funding + 4%/h cap check
    const extremeShort = evaluateFundingStressSignal({
      assetId: "UETH/USDC",
      pair: "UETH/USDC",
      markPxWad: 1_500n * WAD,
      oraclePxWad: 3_000n * WAD, // -5000 bp extreme dislocation
    });
    assert.equal(extremeShort.regime, "EXTREME_SQUEEZE");
    assert.equal(extremeShort.direction, "SHORT_CROWDING_NEGATIVE_FUNDING");
    assert.equal(extremeShort.markOraclePremiumBp, -5_000n);
    assert.equal(extremeShort.impliedFunding1hBp, -400n, "1h funding proxy must clamp to Hyperliquid -400 bp/h cap");
  });

  it("scans full 6-pair HyperEVM sample snapshot, ranks IMMEDIATE_LEAD_LAG first, and rejects stale blocks fail-closed", async () => {
    const nowMs = 1_764_220_000_000;
    const rpc = createSampleRpc({ nowMs });
    const snap = await readCoreAndPoolsSnapshot(rpc, {
      assets: DEFAULT_CORE_ASSETS,
      pools: DEFAULT_HYPEREVM_POOLS,
    });
    const res = scanDislocations({
      snapshot: snap,
      assetSpecs: DEFAULT_CORE_ASSETS,
      blockNumber: 52_400_123n,
      blockTimestampMs: BigInt(nowMs - 1_000),
      nowMs: BigInt(nowMs),
      gasPriceWei: 100_000_000n,
    });
    assert.equal(res.status, "OK");
    assert.equal(res.summary.pairsEvaluated, 8, "6 core pairs + WHYPE/UETH + WHYPE/UBTC Core-cross pairs");
    assert.ok(res.track1.immediateCount >= 3);
    assert.equal(res.track1.actionable[0].priority, "IMMEDIATE_LEAD_LAG");
    assert.ok(res.track2.basisAlerts.some((b) => b.pair === "WHYPE/UBTC" && b.severity === "EXTREME"));
    assert.ok(res.track2.fundingAlerts.some((f) => f.pair === "WHYPE/USDC" && f.regime === "OI_SQUEEZE"));

    // Fail-closed on stale telemetry (> maxTelemetryAgeMs)
    const stale = scanDislocations({
      snapshot: snap,
      assetSpecs: DEFAULT_CORE_ASSETS,
      blockNumber: 52_400_123n,
      blockTimestampMs: BigInt(nowMs - 60_000),
      nowMs: BigInt(nowMs),
    });
    assert.equal(stale.status, "STALE_BLOCK");
    assert.equal(stale.error, "STALE_TELEMETRY");
    assert.equal(stale.track1.actionable.length, 0);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// 4. Read-Only RPC Allowlist, Wrong-Chain Rejection & Failover
// ---------------------------------------------------------------------------------------------------------------
describe("Read-only RPC allowlist, chainId === 999 guard & failover", () => {
  it("enforces exact 5-method allowlist and throws BEFORE fetch() on every write/sign/non-allowlisted method", async () => {
    assert.deepEqual(
      [...READ_ONLY_RPC_METHODS].sort(),
      ["eth_blockNumber", "eth_call", "eth_chainId", "eth_gasPrice", "eth_getBlockByNumber"],
    );
    let fetchCalls = 0;
    const rpc = makeRpc("https://rpc.example.invalid/token123", {
      fetchImpl: async () => {
        fetchCalls++;
        throw new Error("fetch must not be called for forbidden methods");
      },
    });
    const forbidden = [
      "eth_sendRawTransaction",
      "eth_sendTransaction",
      "eth_sign",
      "eth_signTransaction",
      "personal_sign",
      "eth_accounts",
      "eth_getLogs",
      "debug_traceTransaction",
    ];
    for (const m of forbidden) {
      assert.throws(() => assertReadOnlyMethod(m), (e) => e instanceof SafetyError && e.code === "RPC_METHOD_FORBIDDEN");
      await assert.rejects(() => rpc.call(m, []), (e) => e instanceof SafetyError && e.code === "RPC_METHOD_FORBIDDEN");
    }
    assert.equal(fetchCalls, 0, "forbidden RPC methods must throw BEFORE fetch()");
  });

  it("rejects wrong chainId (!== 999) and fails over to a healthy chain-999 endpoint", async () => {
    const fetchMock = async (url, init) => {
      const req = JSON.parse(init.body);
      if (url.includes("wrong-chain")) {
        return {
          ok: true,
          status: 200,
          text: async () => JSON.stringify({ jsonrpc: "2.0", id: req.id, result: "0x1" }), // Ethereum mainnet != 999
        };
      }
      if (req.method === "eth_chainId") {
        return {
          ok: true,
          status: 200,
          text: async () => JSON.stringify({ jsonrpc: "2.0", id: req.id, result: "0x3e7" }), // 999
        };
      }
      return {
        ok: true,
        status: 200,
        text: async () => JSON.stringify({ jsonrpc: "2.0", id: req.id, result: "0x31f8b7b" }),
      };
    };

    // Single wrong-chain endpoint -> RPC_WRONG_CHAIN
    const badOnly = makeFailoverRpc(["https://wrong-chain.example.invalid/v2/secret"], {
      expectChainId: HYPEREVM_CHAIN_ID,
      fetchImpl: fetchMock,
      retries: 0,
    });
    await assert.rejects(
      () => badOnly.call("eth_blockNumber", []),
      (e) => e instanceof SafetyError && e.code === "RPC_WRONG_CHAIN",
    );

    // Wrong-chain primary + valid chain-999 backup -> bans primary, succeeds on backup!
    let switched = false;
    const failover = makeFailoverRpc(
      ["https://wrong-chain.example.invalid/v2/secret", "https://hyperevm-ok.example.invalid/v2/secret2"],
      {
        expectChainId: HYPEREVM_CHAIN_ID,
        fetchImpl: fetchMock,
        retries: 0,
        onSwitch: () => {
          switched = true;
        },
      },
    );
    const blkHex = await failover.call("eth_blockNumber", []);
    assert.equal(blkHex, "0x31f8b7b");
    assert.equal(switched, true);
    assert.equal(failover.activeEndpoint, "https://hyperevm-ok.example.invalid/***");
  });
});

// ---------------------------------------------------------------------------------------------------------------
// 5. URL Redaction, Secret Scrubbing, HALT, Circuit Breaker & LIVE_ARMED=0 Guard
// ---------------------------------------------------------------------------------------------------------------
describe("Security redaction, HALT, rolling circuit breaker & HYPERCORE_ARB_LIVE_ARMED=0 enforcement", () => {
  it("redacts private RPC URLs and scrubs bearer/API/key tokens without leaking on truncation", () => {
    const fakeSk = ["sk", "proj", "AbCdEfGhIjKlMnOpQrSt1234"].join("-");
    const fakeGh = ["gh", "p_", "1234567890abcdefghij1234"].join("");
    const fakeAws = ["AKIA", "1234567890ABCDEF"].join("");
    const fakeHexKey = `0x${"ab".repeat(32)}`;

    assert.equal(redactUrl("https://node.quiknode.pro/supersecretkey12345/"), "https://node.quiknode.pro/***");
    assert.equal(redactUrl("https://rpc.example.com/evm?api-key=mysecret"), "https://rpc.example.com/***");
    assert.equal(redactUrl("https://alice:s3cr3t@rpc.example.com/v2/tok"), "https://rpc.example.com/***");
    assert.equal(redactUrl("https://alice:p@ss/word@rpc.example.com/v2"), "https://***/***");
    assert.equal(redactUrl("https://rpc.hyperliquid.xyz"), "https://rpc.hyperliquid.xyz");

    const scrubbed = scrubSecrets(`Authorization: Bearer eyJsecretTokenValue123456 token=${fakeSk} ${fakeGh} ${fakeAws} private_key=${fakeHexKey}`);
    assert.ok(!scrubbed.includes("eyJsecretTokenValue123456"));
    assert.ok(!scrubbed.includes(fakeSk));
    assert.ok(!scrubbed.includes(fakeGh));
    assert.ok(!scrubbed.includes(fakeAws));
    assert.ok(!scrubbed.includes(fakeHexKey));

    // Error object redaction + redact-before-slice guarantee
    const err = new Error("fetch failed for https://my-node.example.com/v2/SUPER_SECRET_API_KEY_9999999999");
    const short = errText(err, 45);
    assert.ok(!short.includes("SUPER_SECRET"));
  });

  it("enforces HALT kill switch and persisted rolling breaker (including corrupt state fail-closed)", () => {
    const dir = mkTmpDir();
    try {
      assert.equal(checkHalt(dir).halted, false);

      let ts = 1_764_220_000_000;
      const brk = createCircuitBreaker({
        stateDir: dir,
        maxRevertGasUsdMicro: 10n * USD_MICRO,
        revertWindowMs: 3_600_000,
        maxConsecutiveReverts: 3,
        now: () => ts,
      });

      const s1 = brk.recordRevert({ gasUsdMicro: 4n * USD_MICRO, reason: "sim_revert_1" });
      assert.equal(s1.tripped, false);
      assert.equal(s1.consecutiveReverts, 1);

      const s2 = brk.recordRevert({ gasUsdMicro: 7n * USD_MICRO, reason: "sim_revert_2" });
      assert.equal(s2.tripped, true, "rolling revert gas >= $10 must trip breaker");
      assert.equal(checkHalt(dir).halted, true, "tripped breaker must write HALT file");

      // Corrupt breaker_state.json in fresh dir fails closed
      const dir2 = mkTmpDir();
      fs.writeFileSync(path.join(dir2, "breaker_state.json"), "{corrupt_json");
      const brk2 = createCircuitBreaker({ stateDir: dir2 });
      assert.equal(brk2.status().tripped, true);
      assert.match(brk2.status().reason, /BREAKER_STATE_CORRUPT/);
      fs.rmSync(dir2, { recursive: true, force: true });

      // Size-rotated events.jsonl rotates cleanly when maxBytes exceeded
      const evFile = path.join(dir, "events.jsonl");
      appendEvent(evFile, { idx: 1, pad: "x".repeat(80) }, { maxBytes: 100, keep: 2 });
      appendEvent(evFile, { idx: 2, pad: "y".repeat(80) }, { maxBytes: 100, keep: 2 });
      assert.equal(fs.existsSync(`${evFile}.1`), true);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("strictly enforces HYPERCORE_ARB_LIVE_ARMED=0 and exits code 2 BEFORE network I/O on non-zero values", async () => {
    assert.equal(BROADCAST_CAPABLE, false);
    assert.equal(assertDisarmed({}), false);
    assert.equal(assertDisarmed({ HYPERCORE_ARB_LIVE_ARMED: "" }), false);
    assert.equal(assertDisarmed({ HYPERCORE_ARB_LIVE_ARMED: "0" }), false);

    for (const bad of ["1", "true", "yes", " 0 ", "00", "false"]) {
      assert.throws(
        () => assertDisarmed({ HYPERCORE_ARB_LIVE_ARMED: bad }),
        (e) => e instanceof SafetyError && e.code === "LIVE_ARMED_REFUSED",
      );
    }

    // CLI exits 2 BEFORE fetchImpl is ever called
    let fetchCalls = 0;
    const cap = makeStdoutCapture();
    const code = await main(["--once"], {
      env: { HYPERCORE_ARB_LIVE_ARMED: "1", HYPERCORE_ARB_RPC_URLS: "https://rpc.example.invalid/v2/secret" },
      loadDotenv: false,
      stdout: cap.stream,
      fetchImpl: async () => {
        fetchCalls++;
        throw new Error("must not call fetch when LIVE_ARMED != 0");
      },
    });
    assert.equal(code, 2);
    assert.equal(fetchCalls, 0);
    assert.match(cap.lines.join(""), /LIVE_ARMED_REFUSED/);
  });

  it("runs CLI --sample cleanly (exit 0, atomic keeper_status.sample.json + events.jsonl) and exits 3 when HALT exists", async () => {
    const dir = mkTmpDir();
    try {
      let fetchCalls = 0;
      const cap = makeStdoutCapture();
      const code = await main(["--sample", "--state-dir", dir], {
        env: { HYPERCORE_ARB_LIVE_ARMED: "0" },
        loadDotenv: false,
        stdout: cap.stream,
        fetchImpl: async () => {
          fetchCalls++;
          throw new Error("--sample must perform 0 network I/O");
        },
      });
      assert.equal(code, 0);
      assert.equal(fetchCalls, 0);

      const statusPath = path.join(dir, "keeper_status.sample.json");
      const eventsPath = path.join(dir, "events.jsonl");
      assert.equal(fs.existsSync(statusPath), true);
      assert.equal(fs.existsSync(eventsPath), true);

      const statusDoc = JSON.parse(fs.readFileSync(statusPath, "utf8"));
      assert.equal(statusDoc.liveArmed, false);
      assert.equal(statusDoc.broadcastCapable, false);
      assert.equal(statusDoc.chainId, "999");
      assert.equal(statusDoc.halted, false);
      assert.equal(statusDoc.scanner.status, "OK");
      assert.ok(statusDoc.scanner.summary.track1ImmediateLeadLag >= 3);
      assert.ok(statusDoc.scanner.summary.track2BasisAlerts >= 2);
      assert.ok(statusDoc.scanner.summary.track2FundingAlerts >= 2);

      // Write HALT -> --sample / --once exits 3 fail-closed
      writeHalt(dir, "OWNER_MANUAL_HALT");
      const cap2 = makeStdoutCapture();
      const haltCode = await main(["--sample", "--state-dir", dir], {
        env: { HYPERCORE_ARB_LIVE_ARMED: "0" },
        loadDotenv: false,
        stdout: cap2.stream,
      });
      assert.equal(haltCode, 3);
      const haltedDoc = JSON.parse(fs.readFileSync(statusPath, "utf8"));
      assert.equal(haltedDoc.halted, true);
      assert.equal(haltedDoc.haltReason, "OWNER_MANUAL_HALT");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

// ---------------------------------------------------------------------------------------------------------------
// 6. PR #8: WS newHeads Early Trigger, Track 2 BLOCKED_ASYNC_SETTLEMENT & PGA Fee Advisory Consumer
// ---------------------------------------------------------------------------------------------------------------
describe("PR #8: HyperEVM WS newHeads trigger, Track 2 BLOCKED_ASYNC_SETTLEMENT & PGA advisory", () => {
  function sealAdvisory(body) {
    const sortKeys = (x) =>
      Array.isArray(x)
        ? x.map(sortKeys)
        : x && typeof x === "object"
          ? Object.fromEntries(Object.keys(x).sort().map((k) => [k, sortKeys(x[k])]))
          : x;
    const sha256 = crypto.createHash("sha256").update(JSON.stringify(sortKeys(body))).digest("hex");
    return { ...body, sha256 };
  }

  it("strictly stamps Track 2 CoreWriter as BLOCKED_ASYNC_SETTLEMENT with zeroDirectionalRiskAtomic=false", async () => {
    const ev = evaluateDislocationWithCoreWriterBuffer({
      asset: "HYPE",
      direction: "DISCOUNT",
      flashPrincipalUsdMicro: 10_000n * USD_MICRO,
      atomicEvmRepaymentUsdMicro: 10_000n * USD_MICRO,
      residualNotionalUsdMicro: 2_000n * USD_MICRO,
      grossEdgeUsdMicro: 120n * USD_MICRO,
      gasPriceWei: 100_000_000n,
      hypeUsdMicro: 25n * USD_MICRO,
      quoteTsMs: 1_764_220_000_000,
      coreMarkTsMs: 1_764_220_000_000,
      nowMs: 1_764_220_000_000,
      env: { HYPERCORE_ARB_LIVE_ARMED: "0" },
    });
    assert.equal(TRACK2_COREWRITER_ATOMIC_STATUS, "BLOCKED_ASYNC_SETTLEMENT");
    assert.equal(ev.track2AtomicStatus, "BLOCKED_ASYNC_SETTLEMENT");
    assert.equal(ev.zeroDirectionalRiskAtomic, false);
    assert.equal(ev.corewriterSingleTxAtomic, false);

    const dir = mkTmpDir();
    try {
      const cap = makeStdoutCapture();
      const code = await main(["--sample", "--state-dir", dir], {
        env: { HYPERCORE_ARB_LIVE_ARMED: "0" },
        loadDotenv: false,
        stdout: cap.stream,
      });
      assert.equal(code, 0);
      const statusDoc = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.sample.json"), "utf8"));
      assert.equal(statusDoc.scanner.coreWriterAsyncBuffer.atomicExecutionStatus, "BLOCKED_ASYNC_SETTLEMENT");
      assert.equal(statusDoc.scanner.coreWriterAsyncBuffer.zeroDirectionalRiskAtomic, false);
      assert.ok(statusDoc.scanner.coreWriterAsyncBuffer.evaluations.length >= 2);
      for (const item of statusDoc.scanner.coreWriterAsyncBuffer.evaluations) {
        assert.equal(item.atomicExecutionStatus, "BLOCKED_ASYNC_SETTLEMENT");
        assert.equal(item.zeroDirectionalRiskAtomic, false);
      }
      const events = fs
        .readFileSync(path.join(dir, "events.jsonl"), "utf8")
        .trim()
        .split("\n")
        .map((l) => JSON.parse(l));
      const track2Events = events.filter((e) => e.type === "TRACK2_BASIS_DISLOCATION");
      assert.ok(track2Events.length >= 2);
      for (const e of track2Events) {
        assert.equal(e.atomicExecutionStatus, "BLOCKED_ASYNC_SETTLEMENT");
        assert.equal(e.zeroDirectionalRiskAtomic, false);
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("consumes SHA-256 sealed pga_gas_optimizer fee_advisory.json for chain 999 and fails closed on expiry/tamper/gasWar", async () => {
    const dir = mkTmpDir();
    try {
      const advPath = path.join(dir, "fee_advisory.json");
      const nowMs = 1_764_220_000_000;
      const validAdv = sealAdvisory({
        schema: PGA_ADVISORY_SCHEMA,
        mode: "live",
        armed: false,
        liveOrderCapable: false,
        halted: false,
        generatedAtMs: nowMs - 1_000,
        validUntilMs: nowMs + 10_000,
        fleetFastRead: {
          contractVersion: 1,
          chains: {
            "999": {
              status: "OK",
              blockNumber: "52400123",
              nextBaseFeeWei: "120000000",
              recommendedPriorityFeeWei: "50000000",
              recommendedMaxFeePerGasWei: "290000000",
              gasWar: false,
              decision: "BID",
            },
          },
        },
      });
      fs.writeFileSync(advPath, JSON.stringify(validAdv));

      const okRes = readPgaFeeAdvisory({ filePath: advPath, chainId: 999, nowMs });
      assert.equal(okRes.ok, true);
      assert.equal(okRes.maxFeePerGasWei, 290_000_000n);
      assert.equal(okRes.gasWar, false);

      // Expired TTL -> fail closed
      const expRes = readPgaFeeAdvisory({ filePath: advPath, chainId: 999, nowMs: nowMs + 20_000 });
      assert.equal(expRes.ok, false);
      assert.equal(expRes.reason, "ADVISORY_EXPIRED");

      // Tampered seal -> fail closed
      const tampered = { ...validAdv, fleetFastRead: { chains: { "999": { ...validAdv.fleetFastRead.chains["999"], recommendedMaxFeePerGasWei: "1" } } } };
      const tamperPath = path.join(dir, "tampered.json");
      fs.writeFileSync(tamperPath, JSON.stringify(tampered));
      const tampRes = readPgaFeeAdvisory({ filePath: tamperPath, chainId: 999, nowMs });
      assert.equal(tampRes.ok, false);
      assert.equal(tampRes.reason, "ADVISORY_SHA256_MISMATCH");

      // Run CLI --once with sample RPC + live PGA advisory -> uses 290_000_000n fee
      const cap = makeStdoutCapture();
      const rpc = createSampleRpc({ nowMs });
      const code = await main(["--once", "--state-dir", dir], {
        env: { HYPERCORE_ARB_LIVE_ARMED: "0", HYPERCORE_ARB_PGA_ADVISORY_FILE: advPath },
        loadDotenv: false,
        now: () => nowMs,
        rpc,
        stdout: cap.stream,
      });
      assert.equal(code, 0);
      const statusDoc = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
      assert.equal(statusDoc.gasPriceWei, "290000000");
      assert.equal(statusDoc.pgaAdvisory.ok, true);
      assert.equal(statusDoc.pgaAdvisory.applied, true);

      // Gas war advisory -> does NOT apply inflated fee
      const gasWarAdv = sealAdvisory({
        ...validAdv,
        sha256: undefined,
        fleetFastRead: {
          contractVersion: 1,
          chains: {
            "999": {
              ...validAdv.fleetFastRead.chains["999"],
              recommendedMaxFeePerGasWei: "999000000000",
              gasWar: true,
              decision: "BACKOFF_GAS_WAR",
            },
          },
        },
      });
      delete gasWarAdv.sha256;
      fs.writeFileSync(advPath, JSON.stringify(sealAdvisory(gasWarAdv)));
      const code2 = await main(["--once", "--state-dir", dir], {
        env: { HYPERCORE_ARB_LIVE_ARMED: "0", HYPERCORE_ARB_PGA_ADVISORY_FILE: advPath },
        loadDotenv: false,
        now: () => nowMs,
        rpc,
        stdout: cap.stream,
      });
      assert.equal(code2, 0);
      const statusDoc2 = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
      assert.equal(statusDoc2.gasPriceWei, "100000000");
      assert.equal(statusDoc2.pgaAdvisory.applied, false);
      assert.equal(statusDoc2.pgaAdvisory.gasWar, true);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("wakes continuous runner immediately on HyperEVM WS newHeads, pins Multicall3 blockTag, and validates WS URLs", async () => {
    assert.throws(() => validateHyperEvmWsUrl("ws://public.example.invalid/ws"), /wss:\/\//);
    assert.throws(() => validateHyperEvmWsUrl("wss://user:pass@rpc.example.invalid/ws"), /credentials/);
    assert.equal(validateHyperEvmWsUrl("ws://127.0.0.1:8546").loopback, true);

    assert.throws(
      () => createHyperEvmWsNewHeadsTrigger({ urls: ["wss://rpc.example.invalid/ws"], env: { HYPERCORE_ARB_LIVE_ARMED: "1" } }),
      (e) => e instanceof SafetyError && e.code === "LIVE_ARMED_REFUSED",
    );

    const sockets = [];
    class MockWs {
      constructor(url) {
        this.url = url;
        this.sent = [];
        this.closed = false;
        this.listeners = new Map();
        sockets.push(this);
        queueMicrotask(() => this.emit("open", {}));
      }
      addEventListener(type, fn) {
        if (!this.listeners.has(type)) this.listeners.set(type, []);
        this.listeners.get(type).push(fn);
      }
      send(payload) {
        this.sent.push(payload);
      }
      close() {
        this.closed = true;
      }
      emit(type, ev) {
        for (const fn of this.listeners.get(type) ?? []) fn(ev);
      }
    }

    const dir = mkTmpDir();
    try {
      const nowMs = 1_764_220_000_000;
      const baseRpc = createSampleRpc({ nowMs });
      const ethCallBlockTags = [];
      const rpc = {
        ...baseRpc,
        async call(method, params) {
          if (method === "eth_call") ethCallBlockTags.push(params[1]);
          return baseRpc.call(method, params);
        },
      };

      const t0 = Date.now();
      const cap = makeStdoutCapture();
      const runPromise = main(["--poll-ms", "60000", "--state-dir", dir], {
        env: { HYPERCORE_ARB_LIVE_ARMED: "0", HYPERCORE_ARB_WS_URLS: "wss://hyperevm-ws.example.invalid/v2/secret" },
        loadDotenv: false,
        now: () => nowMs,
        rpc,
        WebSocketImpl: MockWs,
        maxCycles: 2,
        stdout: cap.stream,
      });

      // Wait briefly for cycle 1 + WS open, then push a newHeads frame -> wakes cycle 2 immediately!
      await new Promise((r) => setTimeout(r, 40));
      assert.equal(sockets.length, 1);
      assert.equal(JSON.parse(sockets[0].sent[0]).method, "eth_subscribe");
      assert.deepEqual(JSON.parse(sockets[0].sent[0]).params, ["newHeads"]);

      const nextBlockHex = `0x${(52_400_124n).toString(16)}`;
      const tsHex = `0x${BigInt(Math.floor(nowMs / 1000)).toString(16)}`;
      sockets[0].emit("message", {
        data: JSON.stringify({
          jsonrpc: "2.0",
          method: "eth_subscription",
          params: {
            subscription: "0x1",
            result: { number: nextBlockHex, timestamp: tsHex, baseFeePerGas: "0x5f5e100" },
          },
        }),
      });

      const code = await runPromise;
      const elapsedMs = Date.now() - t0;
      assert.equal(code, 0);
      assert.ok(elapsedMs < 5_000, `WS newHeads must wake runner well before 60s poll fallback (took ${elapsedMs}ms)`);
      assert.equal(sockets[0].closed, true, "WS trigger must close cleanly on exit");
      assert.equal(ethCallBlockTags[0], "latest");
      assert.equal(ethCallBlockTags[1], nextBlockHex);

      const statusDoc = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
      assert.equal(statusDoc.triggerSource, "ws_newHeads");
      assert.equal(statusDoc.blockNumber, "52400124");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("Wave 49 S2-A: hypercore_evm_arb native_hypercore_kernel (mc_hypercore_evm_arb_quote)", () => {
  it("auto-loads fail-closed, models 4.5bp=450ppm exact USD e6 net EV, refuses stale/skew/floats, and verifies startup parity", async () => {
    const E18 = 10n ** 18n;
    const baseInput = {
      size_e18: 1_000n * E18,
      core_px_e18: 25n * E18 + E18 / 10n,
      evm_px_e18: 25n * E18,
      buy_on_evm: true,
      core_fee_ppm: DEFAULT_HYPERCORE_PERP_FEE_PPM, // 450n = 4.5 bp
      slippage_bps: 5n,
      gas_cost_wei: 600_000_000_000_000n,
      hype_px_e18: 25n * E18,
      min_profit_usd_e6: 5_000_000n,
      now_ms: 1_700_000_000_500n,
      core_quote_ms: 1_700_000_000_400n,
      evm_quote_ms: 1_700_000_000_300n,
      hype_px_ms: 1_700_000_000_000n,
      max_quote_age_ms: 1_000n,
    };
    assert.equal(DEFAULT_HYPERCORE_PERP_FEE_PPM, 450n);

    // 1. APEX_NAPI_DISABLE=1 -> NAPI_DISABLED & bit-exact JS twin
    const dis = await loadNativeHypercoreKernel({ env: { HYPERCORE_ARB_LIVE_ARMED: "0", APEX_NAPI_DISABLE: "1" }, force: true });
    assert.equal(dis.nativeLoaded, false);
    assert.equal(dis.reason, "NAPI_DISABLED");

    const jsOut = evaluateHypercoreEvmArbQuote(baseInput, { env: { HYPERCORE_ARB_LIVE_ARMED: "0" } });
    assert.equal(jsOut.engine, "js_twin");
    assert.equal(jsOut.runnerWired, true);
    assert.equal(jsOut.liveBroadcastCapable, false);
    assert.equal(jsOut.basis_bps, 40n);
    assert.equal(jsOut.gas_usd_e6, 15_000n);
    assert.equal(jsOut.profitable, true);
    assert.ok(jsOut.net_ev_usd_e6 > 5_000_000n);

    // Reverse direction is unprofitable
    const revOut = quoteHypercoreEvmArb({ ...baseInput, buy_on_evm: false });
    assert.equal(revOut.profitable, false);
    assert.ok(revOut.net_ev_usd_e6 < 0n);

    // 2. Stale quote & future clock skew & float refusals
    assert.throws(() => quoteHypercoreEvmArb({ ...baseInput, hype_px_ms: 1_700_000_000_500n - 1_001n }), RangeError);
    assert.throws(() => quoteHypercoreEvmArb({ ...baseInput, evm_quote_ms: 1_700_000_000_501n }), RangeError);
    assert.throws(() => quoteHypercoreEvmArb({ ...baseInput, core_px_e18: 25.1 }), TypeError);
    assert.throws(() => quoteHypercoreEvmArb({ ...baseInput, now_ms: Date.now() }), TypeError);

    // 3. Fallback reason codes
    const pre = await loadNativeHypercoreKernel({
      env: { HYPERCORE_ARB_LIVE_ARMED: "0" },
      importFn: async () => ({ nativeLoaded: true }),
      force: true,
    });
    assert.equal(pre.reason, "NAPI_API_MISSING");

    const unl = await loadNativeHypercoreKernel({
      env: { HYPERCORE_ARB_LIVE_ARMED: "0" },
      importFn: async () => ({ nativeLoaded: false, fleet_kernels_contract: () => null, mc_hypercore_evm_arb_quote: () => {} }),
      force: true,
    });
    assert.equal(unl.reason, "NAPI_NATIVE_UNLOADED");

    const bad = await loadNativeHypercoreKernel({
      env: { HYPERCORE_ARB_LIVE_ARMED: "0" },
      importFn: async () => ({
        nativeLoaded: true,
        fleet_kernels_contract: () => FLEET_KERNELS_CONTRACT,
        mc_hypercore_evm_arb_quote: (inp) => ({ ...mcHypercoreEvmArbQuoteTwin(inp), fees_usd_e6: 0n }),
      }),
      force: true,
    });
    assert.equal(bad.nativeLoaded, false);
    assert.equal(bad.reason, "NAPI_PARITY_MISMATCH");

    // 4. Verified mock PR-#438 native addon -> nativeLoaded=true, 0 mismatches
    const good = await loadNativeHypercoreKernel({
      env: { HYPERCORE_ARB_LIVE_ARMED: "0" },
      importFn: async () => ({
        nativeLoaded: true,
        fleet_kernels_contract: () => FLEET_KERNELS_CONTRACT,
        mc_hypercore_evm_arb_quote: (inp) => mcHypercoreEvmArbQuoteTwin(inp),
      }),
      crossCheck: true,
      force: true,
    });
    assert.equal(good.nativeLoaded, true);
    assert.equal(good.startupParityVerified, true);
    const natOut = evaluateHypercoreEvmArbQuote(baseInput, { env: { HYPERCORE_ARB_LIVE_ARMED: "0" } });
    assert.equal(natOut.engine, "rust_napi");
    assert.equal(natOut.net_ev_usd_e6, jsOut.net_ev_usd_e6);
    assert.equal(natOut.fees_usd_e6, jsOut.fees_usd_e6);
    assert.equal(nativeHypercoreKernelStatus().stats.parityMismatches, 0);

    // 5. Armed refusal
    await assert.rejects(
      () => loadNativeHypercoreKernel({ env: { HYPERCORE_ARB_LIVE_ARMED: "1" }, force: true }),
      (e) => e instanceof SafetyError && e.code === "LIVE_ARMED_REFUSED",
    );

    // Restore default loader state
    await loadNativeHypercoreKernel({ env: { HYPERCORE_ARB_LIVE_ARMED: "0" }, force: true });
  });
});
