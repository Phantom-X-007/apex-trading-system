/**
 * APEX W67-MAX (Lane B) — Multi-Lender Optimal Depeg Flashloan & Split-Route Sizer (`stablecoin_depeg_bot/`).
 *
 * Pure exact-BigInt planning & valuation engine. Zero network I/O, zero keys, zero signing, zero JS floats.
 * Ships 100% DISARMED (`STABLE_DEPEG_LIVE_ARMED=0`, `LIVE_BROADCAST_CAPABLE = false`).
 *
 * Capabilities:
 *   1. Global multi-lender flashloan optimizer (`sizeDepegFlashloan`) evaluating EVERY configured lender
 *      (`BALANCER` 0 bps, `MORPHO` 0 bps, `UNIV4` 0 bps, `SKY_FLASH` 0 bps, `AAVE_V3` 5 bps) across exact
 *      available capacities and selecting the strictly highest net-profit `(lender, borrowAmount)`.
 *      Ties break deterministically by lowest `feeBps`, then caller source order, then smallest `borrowAmount`.
 *   2. Multi-venue split-swap valuation (`quoteSplitSwap`, `makeRoundTripSplitQuote`) across heterogeneous
 *      stablecoin pools: Curve StableSwap-NG (via bit-exact `quoteCurveStableswapExactTwin`), UniV3/V4 CLMM,
 *      Sky/Maker PSM (0-bps or configured `tin`/`tout` with hard reserve/mint cap), and constant-product XYK.
 *      Enforces the proven invariant: `splitOutput >= bestSingleVenueOutput` on every feasible input.
 *   3. `KEEPERS-B-11` exact L2 L1-data-fee accounting (`computeDepegGasAccounting`, `estimateOpStackL1DataFeeWei`)
 *      summing L2 execution gas (`gasUnits * baseFeePerGasWei`), priority bid, and exact `l1DataFeeWei` so
 *      Base / Arbitrum / Optimism depeg arbs never underprice L1 blob/calldata posting.
 *   4. Dynamic profit-share priority bid (`computeDynamicPriorityBidWei`):
 *        `min(maxPriorityCapWei, maxTxCostWei - baseGasWei - l1DataFeeWei, floor(netProfitWei * bidShareBps / 10_000n))`
 *      clamped by `netProfitWei - minNetProfitWei` to guarantee `netProfitWei - priorityBidWei >= minNetProfitWei > 0n`.
 */

import {
  BPS,
  SafetyError,
  USD_MICRO,
  WAD,
  ceilDiv,
  maxBig,
  minBig,
  scaleToWad,
} from "./rpc_safety.mjs";
import {
  CLMM_FEE_DENOMINATOR,
  clmmSpotPriceFromSqrtX96,
  clmmSwapOutWad,
  quoteCurveStableswapExactTwin,
} from "./psm_depeg_scanner.mjs";

export const SCHEMA = "apex.stablecoin_depeg_bot.depeg_flashloan_optimizer.v1";
export const LIVE_BROADCAST_CAPABLE = false;
export const DISARMED_BY_DEFAULT = true;

export { BPS, USD_MICRO, WAD };
export const Q96 = 1n << 96n;
export const GWEI = 1_000_000_000n;
export const MAX_U128 = (1n << 128n) - 1n;
export const MAX_U256 = (1n << 256n) - 1n;

/** Default per-tx cost cap matching the EVM keeper/signer safety envelope (0.05 ETH). */
export const DEFAULT_MAX_TX_COST_WEI = 50_000_000_000_000_000n;
export const DEFAULT_LOTS = 512n;
export const MAX_LOTS = 4_096n;
export const DEFAULT_SPLIT_CHUNKS = 128n;
export const MAX_SPLIT_CHUNKS = 1_024n;
export const MAX_VENUES = 16;
export const MAX_LENDERS = 16;

/** Canonical flashloan lender fee table (basis points). Unknown lender IDs fail closed. */
export const DEPEG_FLASHLOAN_LENDER_FEES_BPS = Object.freeze({
  BALANCER: 0n,
  MORPHO: 0n,
  UNIV4: 0n,
  SKY_FLASH: 0n,
  AAVE_V3: 5n,
  EULER: 0n, // Euler V2 EVK vault flashLoan: no fee
});

export const DEPEG_FLASHLOAN_LENDER_ORDER = Object.freeze(Object.keys(DEPEG_FLASHLOAN_LENDER_FEES_BPS));

/**
 * Explicit allowlist of non-rollup L1 chain IDs that do NOT post L1 calldata/blobs.
 * Fail-closed KEEPERS-B-11 policy: every chain outside this allowlist (including Base, OP,
 * Arbitrum One/Nova, Sepolia L2 testnets, zkSync, Mantle, Mode, Zora, Ink, etc.) requires
 * a strictly positive `l1DataFeeWei > 0n` unless `requireL1FeeOnL2: false` is explicitly set.
 */
export const KNOWN_L1_CHAIN_IDS = Object.freeze(new Set([
  1,         // Ethereum mainnet
  11155111,  // Ethereum Sepolia
  17000,     // Ethereum Holesky
  560048,    // Ethereum Hoodi
  999,       // HyperEVM
  43114,     // Avalanche C-Chain (its own L1 consensus: no L1 data fee)
]));

/** Known major L2 rollup chain IDs (informational subset; enforcement uses `!KNOWN_L1_CHAIN_IDS.has(chainId)`). */
export const L2_ROLLUP_CHAIN_IDS = Object.freeze(new Set([
  10,        // Optimism
  130,       // Unichain
  324,       // zkSync Era
  480,       // World Chain
  5000,      // Mantle
  8453,      // Base
  34443,     // Mode
  42161,     // Arbitrum One
  42170,     // Arbitrum Nova
  57073,     // Ink
  59144,     // Linea
  81457,     // Blast
  84532,     // Base Sepolia
  421614,    // Arbitrum Sepolia
  534352,    // Scroll
  7777777,   // Zora
  11155420,  // OP Sepolia
]));

/** OP-Stack Fjord minimum billed transaction size (100 bytes => 1,600 gas units at 16 gas/byte). */
export const OP_STACK_FJORD_MIN_TX_BYTES = 100n;
export const OP_STACK_MIN_CALLDATA_GAS = OP_STACK_FJORD_MIN_TX_BYTES * 16n;

export class DepegOptimizerError extends SafetyError {
  constructor(code, message) {
    super(code, message);
    this.name = "DepegOptimizerError";
  }
}

function fail(code, message) {
  throw new DepegOptimizerError(code, message);
}

function reqBigInt(value, name, { min = 0n, max = MAX_U256 } = {}) {
  if (typeof value !== "bigint") {
    fail("INVALID_BIGINT", `${name} must be a BigInt (floats/numbers are refused)`);
  }
  if (value < min) fail("BIGINT_BELOW_MIN", `${name}=${value} < ${min}`);
  if (value > max) fail("BIGINT_ABOVE_MAX", `${name}=${value} > ${max}`);
  return value;
}

function optBigInt(value, name, def, bounds) {
  return value === undefined || value === null ? def : reqBigInt(value, name, bounds);
}

function reqSafeInt(value, name, { min = 0, max = Number.MAX_SAFE_INTEGER } = {}) {
  if (!Number.isSafeInteger(value) || value < min || value > max) {
    fail("INVALID_INT", `${name} must be a safe integer in [${min}, ${max}]`);
  }
  return value;
}

function reqPlainObj(value, name) {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    fail("INVALID_OBJECT", `${name} must be a plain object`);
  }
  return value;
}

function reqNonEmptyStr(value, name) {
  if (typeof value !== "string" || value.trim().length === 0 || value.length > 128) {
    fail("INVALID_STRING", `${name} must be a non-empty string (<= 128 chars)`);
  }
  return value.trim();
}

function pow10(decimals) {
  return 10n ** BigInt(reqSafeInt(decimals, "decimals", { min: 0, max: 36 }));
}

function scaleFromWadFloor(wadAmount, decimals) {
  reqBigInt(wadAmount, "wadAmount");
  const dec = reqSafeInt(decimals, "decimals", { min: 0, max: 36 });
  if (dec === 18) return wadAmount;
  if (dec < 18) return wadAmount / (10n ** BigInt(18 - dec));
  return wadAmount * (10n ** BigInt(dec - 18));
}

function scaleDecimalsFloor(amount, fromDecimals, toDecimals) {
  reqBigInt(amount, "amount");
  const fromD = reqSafeInt(fromDecimals, "fromDecimals", { min: 0, max: 36 });
  const toD = reqSafeInt(toDecimals, "toDecimals", { min: 0, max: 36 });
  if (fromD === toD) return amount;
  if (toD > fromD) return amount * (10n ** BigInt(toD - fromD));
  return amount / (10n ** BigInt(fromD - toD));
}

/** Exact Aave V3 PercentageMath half-up fee: `(amount * feeBps + 5000) / 10000`. */
export function computeFlashloanFee(amount, lenderId, feeBps) {
  reqBigInt(amount, "amount");
  reqBigInt(feeBps, "feeBps", { min: 0n, max: BPS });
  if (amount === 0n || feeBps === 0n) return 0n;
  if (lenderId === "AAVE_V3") {
    return (amount * feeBps + BPS / 2n) / BPS;
  }
  return ceilDiv(amount * feeBps, BPS);
}

/** Exact signed token-to-wei conversion (floor on positive profit, ceil-away-from-zero on loss). */
export function tokenProfitToWei(profitTokens, weiNumerator, weiDenominator) {
  if (typeof profitTokens !== "bigint") fail("INVALID_BIGINT", "profitTokens must be a BigInt");
  reqBigInt(weiNumerator, "weiNumerator", { min: 1n });
  reqBigInt(weiDenominator, "weiDenominator", { min: 1n });
  if (profitTokens >= 0n) {
    return (profitTokens * weiNumerator) / weiDenominator;
  }
  return -ceilDiv(-profitTokens * weiNumerator, weiDenominator);
}

/** Derive exact `(weiNumerator, weiDenominator)` from token decimals, token USD micro price, and native USD micro price. */
export function deriveWeiConversion({
  weiNumerator = null,
  weiDenominator = null,
  tokenDecimals = null,
  tokenUsdMicro = USD_MICRO,
  nativeUsdMicro = null,
} = {}) {
  if (weiNumerator !== null || weiDenominator !== null) {
    return {
      weiNumerator: reqBigInt(weiNumerator, "weiNumerator", { min: 1n }),
      weiDenominator: reqBigInt(weiDenominator, "weiDenominator", { min: 1n }),
    };
  }
  if (tokenDecimals === null || nativeUsdMicro === null) {
    fail("MISSING_WEI_CONVERSION", "provide (weiNumerator, weiDenominator) or (tokenDecimals, nativeUsdMicro)");
  }
  const scale = pow10(tokenDecimals);
  const tokUsd = reqBigInt(tokenUsdMicro, "tokenUsdMicro", { min: 1n });
  const natUsd = reqBigInt(nativeUsdMicro, "nativeUsdMicro", { min: 1n });
  return {
    weiNumerator: tokUsd * WAD,
    weiDenominator: scale * natUsd,
  };
}

// ---------------------------------------------------------------------------------------------------------------
// 1. KEEPERS-B-11 Exact L2 L1-Data-Fee Accounting & Dynamic Profit-Share Priority Bid
// ---------------------------------------------------------------------------------------------------------------

export function isKnownL1Chain(chainId) {
  return Number.isSafeInteger(chainId) && KNOWN_L1_CHAIN_IDS.has(chainId);
}

/** Fail-closed rollup classification: any valid chain outside `KNOWN_L1_CHAIN_IDS` requires L1 data-fee accounting. */
export function isL2RollupChain(chainId) {
  return Number.isSafeInteger(chainId) && chainId >= 1 && !KNOWN_L1_CHAIN_IDS.has(chainId);
}

/**
 * OP-Stack Ecotone/Fjord exact BigInt L1 data-fee estimator (Base / Optimism / Unichain / Blast):
 *   effectiveCalldataGas = max(4 * zeroBytes + 16 * nonZeroBytes + txOverheadGas, 100 * 16) [on non-empty calldata]
 *   weightedGasPrice     = 16 * baseFeeScalar * l1BaseFeeWei + blobBaseFeeScalar * blobBaseFeeWei
 *   l1DataFeeWei         = ceil((effectiveCalldataGas * weightedGasPrice) / (16 * 1e6))
 * Enforces the 100-byte Fjord minimum floor on non-empty calldata and refuses zero scalars / zero base fees
 * that would produce `l1DataFeeWei === 0n` on non-empty L2 calldata.
 */
export function estimateOpStackL1DataFeeWei({
  zeroBytes = 0n,
  nonZeroBytes = 0n,
  l1BaseFeeWei,
  blobBaseFeeWei = 0n,
  baseFeeScalar,
  blobBaseFeeScalar = 0n,
  txOverheadGas = 68n * 16n, // standard 68-byte unsigned/sig envelope
} = {}) {
  const z = reqBigInt(zeroBytes, "zeroBytes");
  const nz = reqBigInt(nonZeroBytes, "nonZeroBytes");
  const l1Base = reqBigInt(l1BaseFeeWei, "l1BaseFeeWei");
  const blobBase = reqBigInt(blobBaseFeeWei, "blobBaseFeeWei");
  const baseScalar = reqBigInt(baseFeeScalar, "baseFeeScalar");
  const blobScalar = reqBigInt(blobBaseFeeScalar, "blobBaseFeeScalar");
  const overhead = reqBigInt(txOverheadGas, "txOverheadGas");
  const hasCalldata = z + nz > 0n;
  const rawCalldataGas = 4n * z + 16n * nz + overhead;
  if (!hasCalldata && rawCalldataGas === 0n) return 0n;
  const effectiveCalldataGas = hasCalldata ? maxBig(rawCalldataGas, OP_STACK_MIN_CALLDATA_GAS) : rawCalldataGas;
  const weighted = 16n * baseScalar * l1Base + blobScalar * blobBase;
  const feeWei = ceilDiv(effectiveCalldataGas * weighted, 16_000_000n);
  if (hasCalldata && feeWei <= 0n) {
    fail("L2_L1_DATA_FEE_ZERO", "non-empty OP-Stack calldata produced l1DataFeeWei=0 (zero scalars/fees refused)");
  }
  return feeWei;
}

/**
 * KEEPERS-B-11 exact gas accounting:
 *   `baseGasWei     = gasUnits * baseFeePerGasWei`
 *   `fixedGasCostWei = baseGasWei + l1DataFeeWei`
 *   `totalTxCostWei  = baseGasWei + priorityBidWei + l1DataFeeWei`
 * Fails closed on EVERY chain outside `KNOWN_L1_CHAIN_IDS` when `requireL1FeeOnL2` is true and
 * `l1DataFeeWei` is omitted or `0n`.
 */
export function computeDepegGasAccounting({
  chainId = 1,
  gasUnits,
  baseFeePerGasWei,
  l1DataFeeWei = null,
  priorityBidWei = 0n,
  requireL1FeeOnL2 = true,
} = {}) {
  const cid = reqSafeInt(chainId, "chainId", { min: 1 });
  const units = reqBigInt(gasUnits, "gasUnits", { min: 1n });
  const baseFee = reqBigInt(baseFeePerGasWei, "baseFeePerGasWei", { min: 0n });
  const prioBid = reqBigInt(priorityBidWei, "priorityBidWei", { min: 0n });
  const isL2 = isL2RollupChain(cid);

  let l1Fee;
  if (l1DataFeeWei === null || l1DataFeeWei === undefined) {
    if (isL2 && requireL1FeeOnL2) {
      fail("L2_L1_DATA_FEE_REQUIRED", `chainId=${cid} is not in KNOWN_L1_CHAIN_IDS and requires l1DataFeeWei > 0n (KEEPERS-B-11)`);
    }
    l1Fee = 0n;
  } else {
    l1Fee = reqBigInt(l1DataFeeWei, "l1DataFeeWei", { min: 0n });
    if (isL2 && requireL1FeeOnL2 && l1Fee <= 0n) {
      fail("L2_L1_DATA_FEE_REQUIRED", `chainId=${cid} requires strictly positive l1DataFeeWei > 0n (KEEPERS-B-11)`);
    }
  }

  const baseGasWei = units * baseFee;
  const fixedGasCostWei = baseGasWei + l1Fee;
  const totalTxCostWei = fixedGasCostWei + prioBid;
  return {
    chainId: cid,
    isL2Rollup: isL2,
    gasUnits: units,
    baseFeePerGasWei: baseFee,
    baseGasWei,
    l1DataFeeWei: l1Fee,
    fixedGasCostWei,
    priorityBidWei: prioBid,
    priorityFeePerGasWei: prioBid / units,
    totalTxCostWei,
  };
}

/**
 * Dynamic profit-share priority bid:
 *   `min(maxPriorityCapWei, maxTxCostWei - baseGasWei - l1DataFeeWei, floor(netProfitWei * bidShareBps / 10_000n))`
 * bounded also by `netProfitWei - minNetProfitWei` so the invariant
 *   `netProfitWei - priorityBidWei >= minNetProfitWei > 0n`
 * holds unconditionally.
 */
export function computeDynamicPriorityBidWei({
  netProfitWei,
  baseGasWei,
  l1DataFeeWei = 0n,
  gasUnits,
  maxPriorityCapWei = DEFAULT_MAX_TX_COST_WEI,
  maxTxCostWei = DEFAULT_MAX_TX_COST_WEI,
  rollingBudgetWei = MAX_U256,
  bidShareBps = 5_000n,
  minNetProfitWei = 1n,
} = {}) {
  if (typeof netProfitWei !== "bigint") fail("INVALID_BIGINT", "netProfitWei must be a BigInt");
  const baseGas = reqBigInt(baseGasWei, "baseGasWei");
  const l1Fee = reqBigInt(l1DataFeeWei, "l1DataFeeWei");
  const units = reqBigInt(gasUnits, "gasUnits", { min: 1n });
  const prioCap = reqBigInt(maxPriorityCapWei, "maxPriorityCapWei");
  const txCap = reqBigInt(maxTxCostWei, "maxTxCostWei");
  const budgetCap = reqBigInt(rollingBudgetWei, "rollingBudgetWei");
  const shareBps = reqBigInt(bidShareBps, "bidShareBps", { min: 0n, max: BPS });
  const minNet = reqBigInt(minNetProfitWei, "minNetProfitWei", { min: 1n });

  const fixedGasCostWei = baseGas + l1Fee;
  const effectiveCostCap = minBig(txCap, budgetCap);
  if (fixedGasCostWei > effectiveCostCap) {
    return {
      feasible: false,
      reason: "FIXED_GAS_EXCEEDS_MAX_TX_COST",
      priorityBidWei: 0n,
      priorityFeePerGasWei: 0n,
      totalTxCostWei: fixedGasCostWei,
      netProfitAfterBidWei: netProfitWei,
    };
  }
  if (netProfitWei < minNet) {
    return {
      feasible: false,
      reason: "NET_PROFIT_BELOW_MIN",
      priorityBidWei: 0n,
      priorityFeePerGasWei: 0n,
      totalTxCostWei: fixedGasCostWei,
      netProfitAfterBidWei: netProfitWei,
    };
  }

  const txCostHeadroomWei = effectiveCostCap - fixedGasCostWei;
  const shareBidWei = (netProfitWei * shareBps) / BPS;
  const floorHeadroomWei = netProfitWei - minNet;
  const priorityBidWei = minBig(prioCap, txCostHeadroomWei, shareBidWei, floorHeadroomWei);
  const netProfitAfterBidWei = netProfitWei - priorityBidWei;
  const totalTxCostWei = fixedGasCostWei + priorityBidWei;

  return {
    feasible: true,
    reason: "OK",
    priorityBidWei,
    priorityFeePerGasWei: priorityBidWei / units,
    totalTxCostWei,
    netProfitAfterBidWei,
  };
}

// ---------------------------------------------------------------------------------------------------------------
// 2. Multi-Venue Exact Quote Adapters & Split-Swap Allocator
// ---------------------------------------------------------------------------------------------------------------

function normalizeCurvePool(rawPool, label) {
  const p = reqPlainObj(rawPool, `${label}.pool`);
  const balances = p.balances;
  if (!Array.isArray(balances) || balances.length < 2 || balances.length > 4) {
    fail("INVALID_CURVE_POOL", `${label}.pool.balances must have 2..4 BigInt entries`);
  }
  const normBalances = balances.map((b, idx) => reqBigInt(b, `${label}.pool.balances[${idx}]`, { min: 1n, max: MAX_U128 }));
  const rawMults = p.precision_multipliers ?? p.precisionMultipliers ?? normBalances.map(() => 1n);
  if (!Array.isArray(rawMults) || rawMults.length !== normBalances.length) {
    fail("INVALID_CURVE_POOL", `${label}.pool.precision_multipliers length must match balances`);
  }
  const normMults = rawMults.map((m, idx) => reqBigInt(m, `${label}.pool.precision_multipliers[${idx}]`, { min: 1n, max: MAX_U128 }));
  const coinIn = reqSafeInt(Number(p.coin_in ?? p.coinIn), `${label}.pool.coin_in`, { min: 0, max: normBalances.length - 1 });
  const coinOut = reqSafeInt(Number(p.coin_out ?? p.coinOut), `${label}.pool.coin_out`, { min: 0, max: normBalances.length - 1 });
  if (coinIn === coinOut) fail("INVALID_CURVE_POOL", `${label}.pool coin_in and coin_out must differ`);
  const aPrecise = reqBigInt(p.a_precise ?? p.aPrecise, `${label}.pool.a_precise`, { min: 1n, max: 100_000_000n });
  const feePpm = reqBigInt(p.fee_ppm ?? p.feePpm ?? 100n, `${label}.pool.fee_ppm`, { min: 0n, max: 999_999n });
  const offpegPpm = reqBigInt(
    p.offpeg_fee_multiplier_ppm ?? p.offpegFeeMultiplierPpm ?? 0n,
    `${label}.pool.offpeg_fee_multiplier_ppm`,
    { min: 0n, max: 100_000_000n },
  );
  const maxIter = reqSafeInt(Number(p.max_iterations ?? p.maxIterations ?? 255), `${label}.pool.max_iterations`, { min: 1, max: 255 });
  return {
    balances: normBalances,
    precision_multipliers: normMults,
    coin_in: BigInt(coinIn),
    coin_out: BigInt(coinOut),
    a_precise: aPrecise,
    fee_ppm: feePpm,
    offpeg_fee_multiplier_ppm: offpegPpm,
    max_iterations: BigInt(maxIter),
  };
}

function compileVenue(rawVenue, idx) {
  const label = `venues[${idx}]`;
  const v = reqPlainObj(rawVenue, label);
  const id = reqNonEmptyStr(v.id ?? `venue_${idx}`, `${label}.id`);
  const kind = reqNonEmptyStr(v.kind, `${label}.kind`).toUpperCase();

  if (kind === "CURVE_STABLESWAP_NG" || kind === "CURVE") {
    const pool = normalizeCurvePool(v.pool ?? v, label);
    const inIdx = Number(pool.coin_in);
    const inMult = pool.precision_multipliers[inIdx];
    const xpIn = pool.balances[inIdx] * inMult;
    const domainCap = xpIn < MAX_U128 ? (MAX_U128 - xpIn) / inMult : 0n;
    const maxInput = v.maxInput !== undefined && v.maxInput !== null
      ? minBig(reqBigInt(v.maxInput, `${id}.maxInput`), domainCap)
      : domainCap;
    const quote = (amountIn) => {
      reqBigInt(amountIn, `${id}.amountIn`);
      if (amountIn === 0n) return 0n;
      if (amountIn > maxInput) return null;
      try {
        return quoteCurveStableswapExactTwin(amountIn, pool).amount_out;
      } catch {
        return null;
      }
    };
    return { id, kind: "CURVE_STABLESWAP_NG", maxInput, quote };
  }

  if (kind === "PSM" || kind === "SKY_PSM" || kind === "MAKER_PSM") {
    const decimalsIn = reqSafeInt(v.decimalsIn ?? 6, `${id}.decimalsIn`, { min: 0, max: 36 });
    const decimalsOut = reqSafeInt(v.decimalsOut ?? decimalsIn, `${id}.decimalsOut`, { min: 0, max: 36 });
    const feeBps = optBigInt(v.feeBps, `${id}.feeBps`, 0n, { min: 0n, max: BPS - 1n });
    const capIn = optBigInt(v.capacityIn ?? v.maxInput, `${id}.capacityIn`, MAX_U128);
    const capOut = v.capacityOut !== undefined && v.capacityOut !== null
      ? reqBigInt(v.capacityOut, `${id}.capacityOut`)
      : null;

    const rawQuote = (amountIn) => {
      if (amountIn === 0n) return 0n;
      const grossOut = scaleDecimalsFloor(amountIn, decimalsIn, decimalsOut);
      const feeOut = feeBps === 0n ? 0n : ceilDiv(grossOut * feeBps, BPS);
      return grossOut > feeOut ? grossOut - feeOut : 0n;
    };

    let maxInput = capIn;
    if (capOut !== null) {
      if (capOut === 0n) {
        maxInput = 0n;
      } else {
        // Derive exact largest input whose output <= capOut via monotone binary search
        const approxUpper = minBig(
          capIn,
          scaleDecimalsFloor(ceilDiv(capOut * BPS, BPS - feeBps) + 2n, decimalsOut, decimalsIn) + pow10(Math.max(0, decimalsIn - decimalsOut)),
        );
        let lo = 0n;
        let hi = approxUpper;
        if (rawQuote(hi) <= capOut) {
          maxInput = hi;
        } else {
          while (lo < hi) {
            const mid = (lo + hi + 1n) / 2n;
            if (rawQuote(mid) <= capOut) lo = mid;
            else hi = mid - 1n;
          }
          maxInput = lo;
        }
      }
    }

    const quote = (amountIn) => {
      reqBigInt(amountIn, `${id}.amountIn`);
      if (amountIn === 0n) return 0n;
      if (amountIn > maxInput) return null;
      const out = rawQuote(amountIn);
      if (capOut !== null && out > capOut) return null;
      return out;
    };
    return { id, kind: "PSM", maxInput, quote };
  }

  if (kind === "UNIV3" || kind === "UNIV4" || kind === "CLMM") {
    const zeroForOne = typeof v.zeroForOne === "boolean" ? v.zeroForOne : true;
    const feePips = optBigInt(v.feePips, `${id}.feePips`, 100n, { min: 0n, max: CLMM_FEE_DENOMINATOR - 1n });

    if (v.activeLiquidityWad !== undefined && v.activeLiquidityWad !== null) {
      // WAD path: token decimals feed the price and the size scaling, so a missing value is refused (never an assumed
      // 6). The raw Q64.96 path below works in raw token units and needs none.
      const decimals0 = reqSafeInt(v.decimals0, `${id}.decimals0`, { min: 0, max: 36 });
      const decimals1 = reqSafeInt(v.decimals1, `${id}.decimals1`, { min: 0, max: 36 });
      const decimalsIn = zeroForOne ? decimals0 : decimals1;
      const decimalsOut = zeroForOne ? decimals1 : decimals0;
      const activeLiquidityWad = reqBigInt(v.activeLiquidityWad, `${id}.activeLiquidityWad`, { min: 1n });
      const price0In1Wad = v.sqrtPriceX96 !== undefined && v.sqrtPriceX96 !== null
        ? clmmSpotPriceFromSqrtX96(reqBigInt(v.sqrtPriceX96, `${id}.sqrtPriceX96`, { min: 1n }), decimals0, decimals1)
        : reqBigInt(v.price0In1Wad, `${id}.price0In1Wad`, { min: 1n });
      const defaultMaxWad = activeLiquidityWad / 2n;
      const maxInput = v.maxInput !== undefined && v.maxInput !== null
        ? reqBigInt(v.maxInput, `${id}.maxInput`)
        : scaleFromWadFloor(defaultMaxWad, decimalsIn);
      const quote = (amountIn) => {
        reqBigInt(amountIn, `${id}.amountIn`);
        if (amountIn === 0n) return 0n;
        if (amountIn > maxInput) return null;
        const inWad = scaleToWad(amountIn, decimalsIn);
        const outWad = clmmSwapOutWad({
          amountInWad: inWad,
          price0In1Wad,
          activeLiquidityWad,
          feePips,
          zeroForOne,
        });
        return scaleFromWadFloor(outWad, decimalsOut);
      };
      return { id, kind, maxInput, quote };
    }

    // Raw single-interval Q64.96 UniV3/V4 math (sqrtPriceX96 + raw liquidity L)
    const sqrtP = reqBigInt(v.sqrtPriceX96, `${id}.sqrtPriceX96`, { min: 1n, max: (1n << 160n) - 1n });
    const liq = reqBigInt(v.liquidity, `${id}.liquidity`, { min: 1n, max: MAX_U128 });
    const sqrtLimit = v.sqrtPriceLimitX96 !== undefined && v.sqrtPriceLimitX96 !== null
      ? reqBigInt(v.sqrtPriceLimitX96, `${id}.sqrtPriceLimitX96`, { min: 1n, max: (1n << 160n) - 1n })
      : null;
    const maxInput = optBigInt(v.maxInput, `${id}.maxInput`, MAX_U128);
    const quote = (amountIn) => {
      reqBigInt(amountIn, `${id}.amountIn`);
      if (amountIn === 0n) return 0n;
      if (amountIn > maxInput) return null;
      const effIn = (amountIn * (CLMM_FEE_DENOMINATOR - feePips)) / CLMM_FEE_DENOMINATOR;
      if (effIn === 0n) return 0n;
      if (zeroForOne) {
        const num = liq * Q96 * sqrtP;
        const den = liq * Q96 + effIn * sqrtP;
        const nextSqrt = ceilDiv(num, den);
        if (nextSqrt >= sqrtP) return 0n;
        if (sqrtLimit !== null && nextSqrt < sqrtLimit) return null;
        return (liq * (sqrtP - nextSqrt)) / Q96;
      }
      const nextSqrt = sqrtP + (effIn * Q96) / liq;
      if (nextSqrt <= sqrtP) return 0n;
      if (sqrtLimit !== null && nextSqrt > sqrtLimit) return null;
      return (liq * Q96 * (nextSqrt - sqrtP)) / (nextSqrt * sqrtP);
    };
    return { id, kind, maxInput, quote };
  }

  if (kind === "UNIV2" || kind === "XYK") {
    const reserveIn = reqBigInt(v.reserveIn, `${id}.reserveIn`, { min: 1n });
    const reserveOut = reqBigInt(v.reserveOut, `${id}.reserveOut`, { min: 1n });
    const feePpm = v.feePpm !== undefined && v.feePpm !== null
      ? reqBigInt(v.feePpm, `${id}.feePpm`, { min: 0n, max: CLMM_FEE_DENOMINATOR - 1n })
      : optBigInt(v.feeBps, `${id}.feeBps`, 30n, { min: 0n, max: BPS - 1n }) * 100n;
    const maxInput = optBigInt(v.maxInput, `${id}.maxInput`, reserveIn * 10n);
    const quote = (amountIn) => {
      reqBigInt(amountIn, `${id}.amountIn`);
      if (amountIn === 0n) return 0n;
      if (amountIn > maxInput) return null;
      const effIn = (amountIn * (CLMM_FEE_DENOMINATOR - feePpm)) / CLMM_FEE_DENOMINATOR;
      if (effIn === 0n) return 0n;
      const out = (reserveOut * effIn) / (reserveIn + effIn);
      return out < reserveOut ? out : null;
    };
    return { id, kind: "UNIV2", maxInput, quote };
  }

  if (kind === "CUSTOM") {
    if (typeof v.quote !== "function") fail("INVALID_VENUE", `${id}: CUSTOM venue requires quote(amountIn)`);
    const maxInput = optBigInt(v.maxInput, `${id}.maxInput`, MAX_U128);
    const quote = (amountIn) => {
      reqBigInt(amountIn, `${id}.amountIn`);
      if (amountIn === 0n) return 0n;
      if (amountIn > maxInput) return null;
      const out = v.quote(amountIn);
      if (out === null) return null;
      return reqBigInt(out, `${id}.quote output`);
    };
    return { id, kind: "CUSTOM", maxInput, quote };
  }

  fail("UNSUPPORTED_VENUE_KIND", `${id}: unsupported venue kind "${kind}"`);
}

function compileVenues(venues) {
  if (!Array.isArray(venues) || venues.length === 0 || venues.length > MAX_VENUES) {
    fail("INVALID_VENUES", `venues must be an array of 1..${MAX_VENUES} venues`);
  }
  const seen = new Set();
  return venues.map((v, idx) => {
    const compiled = compileVenue(v, idx);
    if (seen.has(compiled.id)) fail("DUPLICATE_VENUE", `duplicate venue id "${compiled.id}"`);
    seen.add(compiled.id);
    return compiled;
  });
}

/**
 * Exact BigInt multi-venue split-swap allocator across N pools (Curve StableSwap-NG, UniV3/V4 CLMM,
 * Sky/Maker PSM, UniV2, or custom concave venues).
 *
 * Uses cap-aware exact cross-multiplied marginal greedy allocation + pairwise shift refinement +
 * mathematical single-venue dominance fallback so `result.totalOut >= result.bestSingleOut` ALWAYS holds.
 * Returns `null` if total capacity across all venues cannot fill `amountIn`.
 */
export function quoteSplitSwap({
  amountIn,
  venues,
  maxChunks = DEFAULT_SPLIT_CHUNKS,
  refine = true,
  _compiledVenues = null,
} = {}) {
  const totalIn = reqBigInt(amountIn, "amountIn", { min: 0n });
  const compiled = _compiledVenues ?? compileVenues(venues);
  const chunks = reqBigInt(maxChunks, "maxChunks", { min: 1n, max: MAX_SPLIT_CHUNKS });

  if (totalIn === 0n) {
    return {
      totalIn: 0n,
      totalOut: 0n,
      bestSingleVenueId: compiled[0].id,
      bestSingleOut: 0n,
      splitGain: 0n,
      usedVenueCount: 0,
      legs: compiled.map((v) => ({ venueId: v.id, kind: v.kind, amountIn: 0n, amountOut: 0n, shareBps: 0n })),
    };
  }

  // Evaluate single-venue benchmark for dominance guarantee
  let bestSingleIdx = -1;
  let bestSingleOut = -1n;
  for (let i = 0; i < compiled.length; i++) {
    const out = compiled[i].quote(totalIn);
    if (out !== null && out > bestSingleOut) {
      bestSingleOut = out;
      bestSingleIdx = i;
    }
  }

  // Cap-aware greedy marginal allocation
  const n = compiled.length;
  const alloc = new Array(n).fill(0n);
  const curOut = new Array(n).fill(0n);
  const baseStep = maxBig(1n, ceilDiv(totalIn, chunks));
  let remaining = totalIn;
  let safetyIters = Number(chunks) + n * 4 + 16;

  while (remaining > 0n && safetyIters-- > 0) {
    const step = minBig(remaining, baseStep);
    let winIdx = -1;
    let winDx = 0n;
    let winDy = -1n;
    let winNextOut = 0n;

    for (let i = 0; i < n; i++) {
      const avail = compiled[i].maxInput > alloc[i] ? compiled[i].maxInput - alloc[i] : 0n;
      if (avail === 0n) continue;
      let dx = minBig(step, avail);
      let nextOut = compiled[i].quote(alloc[i] + dx);
      if (nextOut === null) {
        // Venue hit an internal domain/tick limit below maxInput; binary search exact remaining feasible slice
        let lo = 0n;
        let hi = dx;
        while (lo < hi) {
          const mid = (lo + hi + 1n) / 2n;
          if (compiled[i].quote(alloc[i] + mid) !== null) lo = mid;
          else hi = mid - 1n;
        }
        if (lo === 0n) continue;
        dx = lo;
        nextOut = compiled[i].quote(alloc[i] + dx);
        if (nextOut === null) continue;
      }
      const dy = nextOut - curOut[i];
      if (winIdx === -1) {
        winIdx = i;
        winDx = dx;
        winDy = dy;
        winNextOut = nextOut;
      } else {
        // Exact float-free marginal price comparison: dy/dx vs winDy/winDx
        const lhs = dy * winDx;
        const rhs = winDy * dx;
        if (lhs > rhs || (lhs === rhs && dx > winDx)) {
          winIdx = i;
          winDx = dx;
          winDy = dy;
          winNextOut = nextOut;
        }
      }
    }

    if (winIdx === -1) break;
    alloc[winIdx] += winDx;
    curOut[winIdx] = winNextOut;
    remaining -= winDx;
  }

  let splitTotalOut = null;
  if (remaining === 0n) {
    // Optional monotone pairwise shift refinement (step, step/2, step/4)
    if (refine && n > 1) {
      let shiftStep = baseStep;
      for (let round = 0; round < 3 && shiftStep >= 1n; round++) {
        let improved = true;
        let guard = n * 4;
        while (improved && guard-- > 0) {
          improved = false;
          for (let a = 0; a < n; a++) {
            if (alloc[a] === 0n) continue;
            const s = minBig(shiftStep, alloc[a]);
            const outA2 = compiled[a].quote(alloc[a] - s);
            if (outA2 === null) continue;
            const lossA = curOut[a] - outA2;
            let bestB = -1;
            let bestGain = lossA;
            let bestOutB2 = 0n;
            for (let b = 0; b < n; b++) {
              if (b === a) continue;
              if (alloc[b] + s > compiled[b].maxInput) continue;
              const outB2 = compiled[b].quote(alloc[b] + s);
              if (outB2 === null) continue;
              const gainB = outB2 - curOut[b];
              if (gainB > bestGain) {
                bestGain = gainB;
                bestB = b;
                bestOutB2 = outB2;
              }
            }
            if (bestB !== -1) {
              alloc[a] -= s;
              curOut[a] = outA2;
              alloc[bestB] += s;
              curOut[bestB] = bestOutB2;
              improved = true;
            }
          }
        }
        shiftStep >>= 1n;
      }
    }
    splitTotalOut = curOut.reduce((acc, x) => acc + x, 0n);
  }

  // Neither split nor any single venue could fill totalIn
  if (splitTotalOut === null && bestSingleIdx === -1) {
    return null;
  }

  // Proven dominance guard: split output MUST be >= best single venue output
  const useSingleFallback = bestSingleIdx !== -1 && (splitTotalOut === null || bestSingleOut > splitTotalOut);
  if (useSingleFallback) {
    for (let i = 0; i < n; i++) {
      alloc[i] = i === bestSingleIdx ? totalIn : 0n;
      curOut[i] = i === bestSingleIdx ? bestSingleOut : 0n;
    }
    splitTotalOut = bestSingleOut;
  }

  const normalizedBestSingleOut = bestSingleIdx !== -1 ? bestSingleOut : 0n;
  const legs = compiled.map((v, i) => ({
    venueId: v.id,
    kind: v.kind,
    amountIn: alloc[i],
    amountOut: curOut[i],
    shareBps: (alloc[i] * BPS) / totalIn,
  }));

  return {
    totalIn,
    totalOut: splitTotalOut,
    bestSingleVenueId: bestSingleIdx !== -1 ? compiled[bestSingleIdx].id : null,
    bestSingleOut: normalizedBestSingleOut,
    splitGain: bestSingleIdx !== -1 ? splitTotalOut - normalizedBestSingleOut : splitTotalOut,
    usedVenueCount: legs.filter((l) => l.amountIn > 0n).length,
    legs,
  };
}

/**
 * Build a reusable exact-BigInt round-trip split-route quote function:
 *   borrowToken --(entryVenues split)--> intermediateToken --(exitVenues split)--> borrowToken
 * Returns `{ quote(borrowAmount) -> BigInt | null, explain(borrowAmount), kinkPoints }`.
 */
export function makeRoundTripSplitQuote({
  entryVenues,
  exitVenues,
  maxChunks = DEFAULT_SPLIT_CHUNKS,
  refine = true,
} = {}) {
  const compiledEntry = compileVenues(entryVenues);
  const compiledExit = compileVenues(exitVenues);
  const entryCapSum = compiledEntry.reduce((acc, v) => minBig(MAX_U128, acc + v.maxInput), 0n);
  const kinkPoints = [];
  for (const v of compiledEntry) {
    if (v.maxInput > 0n && v.maxInput < MAX_U128) kinkPoints.push(v.maxInput);
  }
  if (entryCapSum > 0n && entryCapSum < MAX_U128) kinkPoints.push(entryCapSum);

  function explain(borrowAmount) {
    const amt = reqBigInt(borrowAmount, "borrowAmount");
    if (amt === 0n) return { borrowAmount: 0n, entry: null, exit: null, amountOut: 0n };
    const entry = quoteSplitSwap({ amountIn: amt, maxChunks, refine, _compiledVenues: compiledEntry });
    if (!entry || entry.totalOut === 0n) return null;
    const exit = quoteSplitSwap({ amountIn: entry.totalOut, maxChunks, refine, _compiledVenues: compiledExit });
    if (!exit) return null;
    return { borrowAmount: amt, entry, exit, amountOut: exit.totalOut };
  }

  function quote(borrowAmount) {
    const res = explain(borrowAmount);
    return res ? res.amountOut : null;
  }

  return { quote, explain, kinkPoints };
}

// ---------------------------------------------------------------------------------------------------------------
// 3. Global Multi-Lender Optimal Depeg Flashloan Sizer
// ---------------------------------------------------------------------------------------------------------------

function parseLenders(lenders) {
  if (!Array.isArray(lenders) || lenders.length === 0 || lenders.length > MAX_LENDERS) {
    fail("INVALID_LENDERS", `lenders must be an array of 1..${MAX_LENDERS} entries`);
  }
  const seen = new Set();
  return lenders.map((raw, order) => {
    const l = reqPlainObj(raw, `lenders[${order}]`);
    const id = reqNonEmptyStr(l.id ?? l.kind, `lenders[${order}].id`).toUpperCase();
    if (!Object.hasOwn(DEPEG_FLASHLOAN_LENDER_FEES_BPS, id)) {
      fail("UNKNOWN_LENDER", `unsupported flashloan lender "${id}"`);
    }
    const providerKey = l.provider ? `${id}:${String(l.provider).toLowerCase()}` : id;
    if (seen.has(providerKey)) fail("DUPLICATE_LENDER", `duplicate flashloan lender "${providerKey}"`);
    seen.add(providerKey);
    const feeBps = optBigInt(l.feeBps, `${id}.feeBps`, DEPEG_FLASHLOAN_LENDER_FEES_BPS[id], { min: 0n, max: BPS });
    const capacity = reqBigInt(l.capacity, `${id}.capacity`, { min: 0n });
    return {
      id,
      provider: l.provider ? String(l.provider) : null,
      feeBps,
      capacity,
      order,
    };
  });
}

function isBetterLenderResult(cand, incumbent) {
  if (!incumbent) return true;
  if (cand.netProfitWei !== incumbent.netProfitWei) return cand.netProfitWei > incumbent.netProfitWei;
  if (cand.lender.feeBps !== incumbent.lender.feeBps) return cand.lender.feeBps < incumbent.lender.feeBps;
  if (cand.lender.order !== incumbent.lender.order) return cand.lender.order < incumbent.lender.order;
  return cand.borrowAmount < incumbent.borrowAmount;
}

/**
 * Global exact-BigInt multi-lender flashloan optimizer for `stablecoin_depeg_bot`.
 *
 * Evaluates ALL available lenders (`BALANCER`, `MORPHO`, `UNIV4`, `SKY_FLASH`, `AAVE_V3`) over each lender's
 * exact feasible capacity, subtracting exact flashloan fee + L2 execution base gas + KEEPERS-B-11 `l1DataFeeWei`,
 * and picks the strictly highest net-profit `(lender, borrowAmount)` (ties: lowest `feeBps`, then source order,
 * then smallest `borrowAmount`). Then computes the dynamic profit-share priority bid guaranteeing
 * `netProfitWei - priorityBidWei >= minNetProfitWei > 0n`.
 *
 * Accepts either a direct `quote(borrowAmount)` function OR `{ entryVenues, exitVenues }` multi-venue split pools.
 * Returns `null` when no lender yields a feasible profitable trade clearing `minNetProfitWei`.
 */
export function sizeDepegFlashloan({
  lenders,
  quote = null,
  entryVenues = null,
  exitVenues = null,
  maxChunks = DEFAULT_SPLIT_CHUNKS,
  minBorrow = 1n,
  maxBorrow,
  lotSize = null,
  lots = DEFAULT_LOTS,
  kinkPoints = [],
  chainId = 1,
  gasUnits,
  baseFeePerGasWei,
  l1DataFeeWei = null,
  requireL1FeeOnL2 = true,
  weiNumerator = null,
  weiDenominator = null,
  tokenDecimals = null,
  tokenUsdMicro = USD_MICRO,
  nativeUsdMicro = null,
  maxPriorityCapWei = DEFAULT_MAX_TX_COST_WEI,
  maxTxCostWei = DEFAULT_MAX_TX_COST_WEI,
  rollingBudgetWei = MAX_U256,
  bidShareBps = 5_000n,
  minNetProfitWei = 1n,
  workLimit = 4_096,
} = {}) {
  const parsedLenders = parseLenders(lenders);
  const minB = reqBigInt(minBorrow, "minBorrow", { min: 1n });
  const maxB = reqBigInt(maxBorrow, "maxBorrow", { min: minB });
  const lotCount = reqBigInt(lots, "lots", { min: 4n, max: MAX_LOTS });
  const minNet = reqBigInt(minNetProfitWei, "minNetProfitWei", { min: 1n });
  const txCap = reqBigInt(maxTxCostWei, "maxTxCostWei");
  const budgetCap = reqBigInt(rollingBudgetWei, "rollingBudgetWei");
  const maxWork = reqSafeInt(workLimit, "workLimit", { min: 64, max: 100_000 });

  const gasBase = computeDepegGasAccounting({
    chainId,
    gasUnits,
    baseFeePerGasWei,
    l1DataFeeWei,
    priorityBidWei: 0n,
    requireL1FeeOnL2,
  });

  if (gasBase.fixedGasCostWei > minBig(txCap, budgetCap)) {
    return null;
  }

  const { weiNumerator: weiNum, weiDenominator: weiDen } = deriveWeiConversion({
    weiNumerator,
    weiDenominator,
    tokenDecimals,
    tokenUsdMicro,
    nativeUsdMicro,
  });

  let routeObj = null;
  let quoteFn = quote;
  const extraKinks = Array.isArray(kinkPoints) ? [...kinkPoints] : [];
  if (typeof quoteFn !== "function") {
    if (!entryVenues || !exitVenues) {
      fail("MISSING_QUOTE", "provide quote(amount) or both entryVenues and exitVenues");
    }
    routeObj = makeRoundTripSplitQuote({ entryVenues, exitVenues, maxChunks });
    quoteFn = routeObj.quote;
    extraKinks.push(...routeObj.kinkPoints);
  }

  const quoteCache = new Map();
  const receive = (amount) => {
    if (!quoteCache.has(amount)) {
      const raw = quoteFn(amount);
      quoteCache.set(amount, raw === null ? null : reqBigInt(raw, "quote output"));
    }
    return quoteCache.get(amount);
  };

  let winner = null;
  const evaluatedLenders = [];

  for (const lender of parsedLenders) {
    let cap = minBig(lender.capacity, maxB);
    if (cap < minB) {
      evaluatedLenders.push({ lenderId: lender.id, feeBps: lender.feeBps, capacity: lender.capacity, status: "INSUFFICIENT_CAPACITY" });
      continue;
    }

    // Binary-search exact feasible cap when route caps out below lender.capacity
    if (receive(cap) === null) {
      if (receive(minB) === null) {
        evaluatedLenders.push({ lenderId: lender.id, feeBps: lender.feeBps, capacity: lender.capacity, status: "ROUTE_INFEASIBLE" });
        continue;
      }
      let lo = minB;
      let hi = cap;
      while (lo + 1n < hi) {
        const mid = (lo + hi) / 2n;
        if (receive(mid) === null) hi = mid;
        else lo = mid;
      }
      cap = lo;
    }

    const span = cap - minB;
    const step = lotSize !== null && lotSize !== undefined
      ? reqBigInt(lotSize, "lotSize", { min: 1n })
      : span === 0n ? 1n : maxBig(1n, ceilDiv(span, lotCount));
    const lastIdx = span === 0n ? 0n : ceilDiv(span, step);
    if (lastIdx > MAX_LOTS) {
      fail("LOT_COUNT_EXCEEDED", `lotSize=${step} creates ${lastIdx} lots (> ${MAX_LOTS})`);
    }
    const amountAt = (i) => minBig(minB + i * step, cap);
    const repayment = (amount) => amount + computeFlashloanFee(amount, lender.id, lender.feeBps);

    let bestAmount = 0n;
    let bestOut = 0n;
    let bestFlashFee = 0n;
    let bestGrossToken = 0n;
    let bestGrossWei = 0n;
    let bestNetWei = null;
    let evals = 0;

    const evalAmount = (amount) => {
      if (amount < minB || amount > cap) return null;
      const out = receive(amount);
      if (out === null) return null;
      evals++;
      const fee = computeFlashloanFee(amount, lender.id, lender.feeBps);
      const grossToken = out - amount - fee;
      const grossWei = tokenProfitToWei(grossToken, weiNum, weiDen);
      const netWei = grossWei - gasBase.fixedGasCostWei;
      if (
        bestNetWei === null ||
        netWei > bestNetWei ||
        (netWei === bestNetWei && amount < bestAmount)
      ) {
        bestAmount = amount;
        bestOut = out;
        bestFlashFee = fee;
        bestGrossToken = grossToken;
        bestGrossWei = grossWei;
        bestNetWei = netWei;
      }
      return netWei;
    };

    const probeIdx = (i) => evalAmount(amountAt(i));

    const refineIntervalToUnit = (loBound, hiBound) => {
      let rLo = loBound < minB ? minB : loBound;
      let rHi = hiBound > cap ? cap : hiBound;
      for (let iter = 0; iter < 256 && rHi - rLo > 2n; iter++) {
        const third = (rHi - rLo) / 3n;
        const m1 = rLo + maxBig(1n, third);
        const m2 = rHi - maxBig(1n, third);
        const f1 = evalAmount(m1);
        const f2 = evalAmount(m2);
        if (f1 !== null && f2 !== null && f1 < f2) {
          rLo = m1;
        } else if (f1 !== null && f2 !== null && f1 > f2) {
          rHi = m2;
        } else {
          const mid = (rLo + rHi) / 2n;
          const fMid = evalAmount(mid);
          if (fMid !== null && f1 !== null && fMid > f1) {
            rLo = m1;
            rHi = m2;
          } else {
            rHi = m2;
          }
        }
      }
      for (let x = rLo; x <= rHi && x <= rLo + 4n; x++) evalAmount(x);
    };

    // Seed endpoints + kink points (e.g., PSM reserve caps)
    probeIdx(0n);
    probeIdx(lastIdx);
    for (const kp of extraKinks) {
      if (typeof kp === "bigint" && kp >= minB && kp <= cap) {
        evalAmount(kp);
      }
    }

    // Dyadic geometric probes down to minB + 1n so huge maxBorrow (e.g. 1e30) never misses small optima
    if ((lotSize === null || lotSize === undefined) && span > 0n) {
      const geoSet = new Set([minB, cap]);
      for (let delta = span; delta > 0n; delta >>= 1n) {
        geoSet.add(minB + delta);
      }
      geoSet.add(minB + 1n);
      for (const kp of extraKinks) {
        if (typeof kp === "bigint" && kp >= minB && kp <= cap) geoSet.add(kp);
      }
      const geoPoints = [...geoSet].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
      let bestGeoIdx = 0;
      let bestGeoNet = null;
      for (let gi = 0; gi < geoPoints.length; gi++) {
        const net = evalAmount(geoPoints[gi]);
        if (net !== null && (bestGeoNet === null || net > bestGeoNet)) {
          bestGeoNet = net;
          bestGeoIdx = gi;
        }
      }
      const geoLo = bestGeoIdx > 0 ? geoPoints[bestGeoIdx - 1] : minB;
      const geoHi = bestGeoIdx + 1 < geoPoints.length ? geoPoints[bestGeoIdx + 1] : cap;
      refineIntervalToUnit(geoLo, geoHi);
    }

    if (lastIdx > 0n) {
      const preLatticeBestNet = bestNetWei;
      let lo = 0n;
      let hi = lastIdx;
      while (hi - lo > 6n) {
        const third = (hi - lo) / 3n;
        const p1 = probeIdx(lo + third);
        const p2 = probeIdx(hi - third);
        if (p1 !== null && p2 !== null && p1 < p2) lo += third;
        else hi -= third;
      }
      for (let i = lo; i <= hi; i++) probeIdx(i);

      // Exact interval branch-and-bound certificate over the non-decreasing receive() lattice
      const intervals = [[0n, lastIdx]];
      let budget = maxWork;
      while (intervals.length > 0 && budget-- > 0) {
        const [left, right] = intervals.pop();
        const rightOut = receive(amountAt(right));
        if (rightOut === null) continue;
        const upperGrossToken = rightOut - repayment(amountAt(left));
        const upperNetWei = tokenProfitToWei(upperGrossToken, weiNum, weiDen) - gasBase.fixedGasCostWei;
        if (upperNetWei < minNet) continue;
        if (bestNetWei !== null && (upperNetWei < bestNetWei || (upperNetWei === bestNetWei && amountAt(left) >= bestAmount))) {
          continue;
        }
        const mid = (left + right) / 2n;
        probeIdx(mid);
        if (mid < right) intervals.push([mid + 1n, right]);
        if (left < mid) intervals.push([left, mid - 1n]);
      }

      // Local sub-lot exact polish down to unit granularity whenever the lattice improved the incumbent
      if (
        (lotSize === null || lotSize === undefined) &&
        bestAmount > 0n &&
        step > 1n &&
        (preLatticeBestNet === null || (bestNetWei !== null && bestNetWei > preLatticeBestNet))
      ) {
        refineIntervalToUnit(bestAmount > minB + step ? bestAmount - step : minB, bestAmount + step < cap ? bestAmount + step : cap);
      }
    }

    if (bestNetWei === null || bestNetWei < minNet) {
      evaluatedLenders.push({
        lenderId: lender.id,
        feeBps: lender.feeBps,
        capacity: lender.capacity,
        feasibleCap: cap,
        bestBorrowAmount: bestAmount,
        netProfitWei: bestNetWei ?? 0n,
        status: "NET_PROFIT_BELOW_MIN",
      });
      continue;
    }

    const bid = computeDynamicPriorityBidWei({
      netProfitWei: bestNetWei,
      baseGasWei: gasBase.baseGasWei,
      l1DataFeeWei: gasBase.l1DataFeeWei,
      gasUnits: gasBase.gasUnits,
      maxPriorityCapWei,
      maxTxCostWei: txCap,
      rollingBudgetWei: budgetCap,
      bidShareBps,
      minNetProfitWei: minNet,
    });

    if (!bid.feasible) {
      evaluatedLenders.push({
        lenderId: lender.id,
        feeBps: lender.feeBps,
        capacity: lender.capacity,
        feasibleCap: cap,
        bestBorrowAmount: bestAmount,
        netProfitWei: bestNetWei,
        status: bid.reason,
      });
      continue;
    }

    const candidate = {
      schema: SCHEMA,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      lender,
      lenderId: lender.id,
      flashFeeBps: lender.feeBps,
      borrowAmount: bestAmount,
      amountOut: bestOut,
      flashFee: bestFlashFee,
      grossProfitTokens: bestGrossToken,
      grossProfitWei: bestGrossWei,
      chainId: gasBase.chainId,
      isL2Rollup: gasBase.isL2Rollup,
      gasUnits: gasBase.gasUnits,
      baseFeePerGasWei: gasBase.baseFeePerGasWei,
      baseGasWei: gasBase.baseGasWei,
      l1DataFeeWei: gasBase.l1DataFeeWei,
      fixedGasCostWei: gasBase.fixedGasCostWei,
      netProfitWei: bestNetWei,
      priorityBidWei: bid.priorityBidWei,
      priorityFeePerGasWei: bid.priorityFeePerGasWei,
      totalTxCostWei: bid.totalTxCostWei,
      netProfitAfterBidWei: bid.netProfitAfterBidWei,
      lotSize: step,
      evaluations: evals,
    };

    evaluatedLenders.push({
      lenderId: lender.id,
      feeBps: lender.feeBps,
      capacity: lender.capacity,
      feasibleCap: cap,
      bestBorrowAmount: bestAmount,
      netProfitWei: bestNetWei,
      netProfitAfterBidWei: bid.netProfitAfterBidWei,
      status: "QUALIFIED",
    });

    if (isBetterLenderResult(candidate, winner)) {
      winner = candidate;
    }
  }

  if (!winner) return null;

  return {
    ...winner,
    splitRoute: routeObj ? routeObj.explain(winner.borrowAmount) : null,
    evaluatedLenders,
  };
}
