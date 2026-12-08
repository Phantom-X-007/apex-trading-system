import { functionSelector, keccak256Hex } from "../keepers_evm/evm_live_signer.mjs";
import {
  MULTICALL3_ADDRESS, ZERO_ADDRESS, assertReadOnlyRpcMethod, decodeAddressAt, decodeInt256At, decodeUint256At,
  encodeCall, hexToBigInt, normalizeAddress, normalizeBytes32, padAddress, padBool, padBytes32, padInt256, padUint256,
  toStrictBigInt,
} from "./rpc_safety.mjs";
import { decodeUniV4Slot0, STATE_VIEW_GET_LIQUIDITY_SELECTOR, STATE_VIEW_GET_SLOT0_SELECTOR } from "./univ4_scanner.mjs";
import {
  tickToSqrtPriceX96, v4TickPriceLimit, V4_MAX_SQRT_PRICE_X96, V4_MAX_TICK,
  V4_MIN_SQRT_PRICE_LIMIT, V4_MIN_SQRT_PRICE_X96, V4_MIN_TICK,
} from "./flashloan_optimal_sizer.mjs";
import { openPinnedQuorumSession } from "./univ4_hook_live_feed.mjs";

// Fluid's published deployments/{mainnet,arbitrum,base} and Uniswap v4's deployment registry.
const DEX_RESOLVER = "0x05bd8269a20c472b148246de20e6852091bf16ff";
export const FLUID_VAULT_REGISTRY = Object.freeze({
  1: Object.freeze({
    resolver: "0x6943ed9e53e3713bf24a92016984254311772f1a",
    vaults: Object.freeze(["0x0c8c77b7ff4c2af7f6cebbe67350a490e3dd6cb3", "0x1982cc7b1570c2503282d0a0b41f69b3b28fdcc3", "0x6f72895cf6904489bcd862c941c3d02a3e4f03e"]),
    manager: "0x000000000004444c5dc75cb358380d2e3de08a90",
    view: "0x7ffe42c4a5deea5b0fec41c94c136cf115597227",
  }),
  42161: Object.freeze({
    resolver: "0xa5c3e16523eeeddcc34706b0e6be88b4c6ea95cc",
    vaults: Object.freeze(["0xeabbfca72f8a8bf14c4ac59e69ecb2eb69f0811c", "0xa0f83fc5885cebc0420ce7c7b139adc80c4f4d91", "0xe16a6f5359abb1f61ce71e25dd0932e3e00b00eb"]),
    manager: "0x360e68faccca8ca495c1b759fd9eee466db9fb32",
    view: "0x76fd297e2d437cd7f76d50f01afe6160f86e9990",
  }),
  8453: Object.freeze({
    resolver: "0xa5c3e16523eeeddcc34706b0e6be88b4c6ea95cc",
    vaults: Object.freeze(["0xeabbfca72f8a8bf14c4ac59e69ecb2eb69f0811c", "0xbec491fef7b4f666b270f9d5e5c3f443cbf20991", "0x4045720a33193b4fe66c94dfbc8d37b0b4d9b469"]),
    manager: "0x498581ff718922c3f8e6a244956af099b2652b2b",
    view: "0xa3c0c9b65bad0b08107aa264b0f3db444b867a71",
  }),
});

const SEL = Object.freeze(Object.fromEntries(Object.entries({
  liquidation: "getVaultLiquidation(address,uint256)", state: "getVaultState(address)",
  vaultConfig: "getVaultVariables2Raw(address)", fluidReserves: "getPoolReservesAdjusted(address)",
  fluidSwap: "estimateSwapIn(address,bool,uint256,uint256)", decimals: "decimals()", manager: "poolManager()",
  balance: "balanceOf(address)", nativeBalance: "getEthBalance(address)", premium: "FLASHLOAN_PREMIUM_TOTAL()",
  aaveConfig: "getConfiguration(address)", aaveReserve: "getReserveData(address)",
  balancerCollector: "getProtocolFeesCollector()", balancerFee: "getFlashLoanFeePercentage()",
  tickBitmap: "getTickBitmap(bytes32,int16)", tickInfo: "getTickInfo(bytes32,int24)",
}).map(([k, signature]) => [k, functionSelector(signature)])));

export const STATE_VIEW_GET_TICK_BITMAP_SELECTOR = SEL.tickBitmap;
export const STATE_VIEW_GET_TICK_INFO_SELECTOR = SEL.tickInfo;

const PPM = 1_000_000n;
const Q192 = 1n << 192n;
const MAX_UINT128 = (1n << 128n) - 1n;
const I128_MIN = -(1n << 127n);
const I128_MAX = (1n << 127n) - 1n;
const MAX_SIZE = (1n << 127n) - 1n;
const INT16_MIN = -32_768n;
const INT16_MAX = 32_767n;
const DEFAULT_TICK_BITMAP_WORDS = 4n;
const MAX_TICK_BITMAP_WORDS = 4n;
const DEFAULT_MAX_TICKS_PER_POOL = 16n;
const MAX_TICKS_PER_POOL_LIMIT = 16n;
const DEFAULT_CASCADE_PROBES_PER_VAULT = 0n;
const MAX_CASCADE_PROBES_PER_VAULT = 4n;
const NATIVE_FLUID = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee";
const configInt = (v, label, min, max) => toStrictBigInt(v, label, { min, max });
const floorDiv = (a, b) => {
  const q = a / b;
  return a % b < 0n ? q - 1n : q;
};
// Uniswap V4 Pool.swap requires strictly MIN_SQRT_PRICE < sqrtPriceLimitX96 < MAX_SQRT_PRICE.
const clampSqrtPrice = (v) => v < V4_MIN_SQRT_PRICE_LIMIT ? V4_MIN_SQRT_PRICE_LIMIT
  : v > V4_MAX_SQRT_PRICE_X96 ? V4_MAX_SQRT_PRICE_X96 : v;
const address = (value) => {
  const addr = normalizeAddress(value);
  if (addr === ZERO_ADDRESS) throw new RangeError("contract address must be nonzero");
  return addr;
};
const currency = (value) => normalizeAddress(value) === NATIVE_FLUID ? ZERO_ADDRESS : normalizeAddress(value);
const request = (target, selector, ...words) => ({ target, callData: encodeCall(selector, ...words), allowFailure: true });
const getData = (row) => {
  if (!row?.success) throw new Error("READ_FAILED");
  return row.returnData;
};
const byKey = (a, b) => a.id < b.id ? -1 : a.id > b.id ? 1 : 0;

function bounded(entries, label, limit) {
  if (!Array.isArray(entries) || entries.length > limit) throw new RangeError(`${label} must contain at most ${limit} entries`);
  return entries;
}

function uniqueRows(rows) {
  return [...new Map(rows.map((row) => [row.id, row])).values()].sort(byKey);
}

function poolKey(row) {
  const token0 = normalizeAddress(row.currency0);
  const token1 = normalizeAddress(row.currency1);
  const hooks = normalizeAddress(row.hooks ?? ZERO_ADDRESS);
  const fee = configInt(row.fee, "PoolKey.fee", 0n, PPM - 1n);
  const spacing = configInt(row.tickSpacing, "PoolKey.tickSpacing", 1n, 32_767n);
  if (token0 >= token1 || hooks !== ZERO_ADDRESS) throw new RangeError("discovery needs an ordered, hookless V4 PoolKey");
  const id = keccak256Hex(Buffer.from(
    padAddress(token0) + padAddress(token1) + padUint256(fee) + padInt256(spacing) + padAddress(hooks), "hex",
  ));
  return { id, token0, token1, fee, spacing };
}

function parseConfig(config) {
  const chainId = Number(configInt(config.chainId ?? 1, "chainId", 1n, 2n ** 32n - 1n));
  if (!Object.hasOwn(FLUID_VAULT_REGISTRY, chainId)) throw new RangeError("unregistered Fluid discovery chain");
  const defaults = FLUID_VAULT_REGISTRY[chainId];
  const vaults = [...new Set(bounded(config.vaults ?? defaults.vaults, "vaults", 64).map(address))].sort();
  const v4Pools = uniqueRows(bounded(config.v4Pools ?? [], "v4Pools", 16).map(poolKey));
  const fluidPools = [...new Set(bounded(config.fluidPools ?? [], "fluidPools", 16).map(address))].sort();
  bounded([...v4Pools, ...fluidPools], "combined pools", 16);
  const manager = address(config.poolManager ?? defaults.manager);
  const sources = uniqueRows(bounded(config.flashSources ?? [], "flashSources", 16).map((row) => {
    const kind = row.kind;
    if (!["UNIV4", "MORPHO", "BALANCER", "AAVE"].includes(kind)) throw new RangeError("invalid flash source kind");
    const provider = address(row.provider ?? (kind === "UNIV4" ? manager : null));
    const token = currency(row.token);
    if ((kind === "UNIV4" && provider !== manager) || (kind !== "UNIV4" && token === ZERO_ADDRESS)) {
      throw new RangeError("flash source is incompatible with the configured manager or token");
    }
    return {
      kind, token, provider, id: `${kind}:${token}:${provider}`,
      holder: kind === "AAVE" ? address(row.balanceHolder) : provider,
      collector: kind === "BALANCER" ? address(row.feeCollector) : null,
      maxAmount: configInt(row.maxAmount ?? MAX_SIZE, "source maxAmount", 1n, MAX_SIZE),
    };
  }));
  const vaultBranches = new Map();
  if (config.vaultBranches && typeof config.vaultBranches === "object") {
    for (const [rawVault, list] of Object.entries(config.vaultBranches)) {
      const vAddr = address(rawVault);
      vaultBranches.set(vAddr, bounded(list, `vaultBranches[${vAddr}]`, 16));
    }
  }
  const cascadeProbeAmounts = new Map();
  if (config.cascadeProbeAmounts && typeof config.cascadeProbeAmounts === "object") {
    for (const [rawVault, list] of Object.entries(config.cascadeProbeAmounts)) {
      const vAddr = address(rawVault);
      const amounts = bounded(list, `cascadeProbeAmounts[${vAddr}]`, Number(MAX_CASCADE_PROBES_PER_VAULT))
        .map((amt, i) => configInt(amt, `cascadeProbeAmounts[${vAddr}][${i}]`, 1n, MAX_SIZE));
      if (amounts.length > 0) cascadeProbeAmounts.set(vAddr, amounts);
    }
  }
  return { chainId, vaults, v4Pools, fluidPools, sources, manager, vaultBranches, cascadeProbeAmounts,
    view: address(config.stateView ?? defaults.view),
    vaultResolver: address(config.vaultResolver ?? defaults.resolver),
    dexResolver: address(config.dexReservesResolver ?? DEX_RESOLVER),
    quorum: Number(configInt(config.quorum ?? 2, "quorum", 2n, 4n)),
    maxHeadAgeMs: configInt(config.maxHeadAgeMs ?? 15_000, "maxHeadAgeMs", 1n, 120_000n),
    maxHeadSpreadBlocks: configInt(config.maxHeadSpreadBlocks ?? 2, "maxHeadSpreadBlocks", 0n, 8n),
    tickBitmapWords: configInt(config.tickBitmapWords ?? DEFAULT_TICK_BITMAP_WORDS, "tickBitmapWords", 0n, MAX_TICK_BITMAP_WORDS),
    maxInitializedTicksPerPool: configInt(
      config.maxInitializedTicksPerPool ?? DEFAULT_MAX_TICKS_PER_POOL,
      "maxInitializedTicksPerPool", 0n, MAX_TICKS_PER_POOL_LIMIT,
    ),
    maxCascadeProbesPerVault: configInt(
      config.maxCascadeProbesPerVault ?? DEFAULT_CASCADE_PROBES_PER_VAULT,
      "maxCascadeProbesPerVault", 0n, MAX_CASCADE_PROBES_PER_VAULT,
    ),
    tokenWei: config.tokenWei ?? null };
}

const vaultProbe = (resolver, vault, amount = 0n) => request(resolver, SEL.liquidation, padAddress(vault), padUint256(amount));

export function decodeFluidLiquidation(data, vault) {
  const expected = normalizeAddress(vault);
  if (decodeAddressAt(data, 0) !== expected) throw new Error("VAULT_MISMATCH");
  return {
    debtToken: currency(decodeAddressAt(data, 1)), collateralToken: currency(decodeAddressAt(data, 2)),
    usesShares: decodeAddressAt(data, 3) !== ZERO_ADDRESS || decodeAddressAt(data, 4) !== ZERO_ADDRESS,
    debtAmt: decodeUint256At(data, 5), colAmt: decodeUint256At(data, 6),
  };
}
const decodeLiquidation = decodeFluidLiquidation;

export function decodeFluidVaultState(data) {
  const totalPositions = decodeUint256At(data, 0);
  const topTick = decodeInt256At(data, 1);
  const branch = decodeUint256At(data, 2);
  const totalBranch = decodeUint256At(data, 3);
  const totalBorrow = decodeUint256At(data, 4);
  const totalSupply = decodeUint256At(data, 5);
  const branchStatus = decodeUint256At(data, 6);
  const branchMinTick = decodeInt256At(data, 7);
  const branchDebtFactor = decodeUint256At(data, 8);
  const branchPartials = decodeUint256At(data, 9);
  const branchDebtLiquidity = decodeUint256At(data, 10);
  const baseBranchId = decodeUint256At(data, 11);
  const baseBranchMinima = decodeInt256At(data, 12);
  return {
    totalPositions, tick: topTick, topTick, branch, totalBranch, totalBorrow, totalSupply,
    branchStatus, branchMinTick, branchDebtFactor, branchPartials, branchDebtLiquidity,
    baseBranchId, baseBranchMinima,
  };
}

export function decodeFluidVaultLiquidationPenaltyBps(data) {
  return decodeUint256At(data, 0) >> 72n & 1023n;
}

export function decodeFluidPoolReserves(data, pool, resolver = DEX_RESOLVER) {
  const expected = normalizeAddress(pool);
  if (decodeAddressAt(data, 0) !== expected || decodeUint256At(data, 4) === 0n) throw new Error("FLUID_POOL_UNAVAILABLE");
  const token0 = currency(decodeAddressAt(data, 1));
  const token1 = currency(decodeAddressAt(data, 2));
  const feePpm = decodeUint256At(data, 3);
  const centerPrice = decodeUint256At(data, 4);
  const curves = [5, 11].map((idx) => ({
    real0: decodeUint256At(data, idx), real1: decodeUint256At(data, idx + 1),
    reserve0: decodeUint256At(data, idx + 2), reserve1: decodeUint256At(data, idx + 3),
  })).filter((c) => c.reserve0 > 0n && c.reserve1 > 0n);
  if (token0 === token1 || feePpm >= PPM || curves.length === 0) throw new Error("FLUID_POOL_UNAVAILABLE");
  return { id: expected, venue: "fluid", token0, token1, feePpm, centerPrice, curves, resolver };
}
const decodeFluidPool = decodeFluidPoolReserves;

/** Decode Uniswap v4 StateView.getTickBitmap(bytes32,int16) word into ascending initialized tick indices. */
export function decodeUniV4TickBitmapWord(wordPos, data, spacing) {
  const wp = configInt(wordPos, "wordPos", INT16_MIN, INT16_MAX);
  const sp = configInt(spacing, "tickSpacing", 1n, 32_767n);
  let mask = typeof data === "bigint" ? data : decodeUint256At(data, 0);
  if (mask === 0n) return [];
  const baseCompressed = wp << 8n;
  const ticks = [];
  while (mask !== 0n) {
    const lsb = mask & -mask;
    const bitPos = BigInt(lsb.toString(2).length - 1);
    const tick = (baseCompressed + bitPos) * sp;
    if (tick >= V4_MIN_TICK && tick <= V4_MAX_TICK) ticks.push(tick);
    mask ^= lsb;
  }
  return ticks;
}

/**
 * Decode Uniswap v4 StateView.getTickInfo(bytes32,int24):
 * `(uint128 liquidityGross, int128 liquidityNet, uint256 feeGrowthOutside0X128, uint256 feeGrowthOutside1X128)`.
 * Fails closed on overflow or `|liquidityNet| > liquidityGross`.
 */
export function decodeUniV4TickInfo(data) {
  const liquidityGross = decodeUint256At(data, 0);
  const liquidityNet = decodeInt256At(data, 1);
  const feeGrowthOutside0X128 = decodeUint256At(data, 2);
  const feeGrowthOutside1X128 = decodeUint256At(data, 3);
  if (liquidityGross > MAX_UINT128 || liquidityNet < I128_MIN || liquidityNet > I128_MAX) {
    throw new RangeError("V4_TICK_INFO_OVERFLOW");
  }
  const absNet = liquidityNet < 0n ? -liquidityNet : liquidityNet;
  if (absNet > liquidityGross) throw new RangeError("V4_TICK_INFO_NET_EXCEEDS_GROSS");
  return { liquidityGross, liquidityNet, feeGrowthOutside0X128, feeGrowthOutside1X128 };
}

/** Decode Aave V3 ReserveConfigurationMap uint256 (bits 56=active, 60=paused, 63=flashLoanEnabled). */
export function decodeAaveV3ReserveConfig(data) {
  const raw = typeof data === "bigint" ? data : decodeUint256At(data, 0);
  const flag = (bit) => ((raw >> bit) & 1n) === 1n;
  return {
    raw,
    ltvBps: raw & 0xffffn,
    liquidationThresholdBps: (raw >> 16n) & 0xffffn,
    liquidationBonusBps: (raw >> 32n) & 0xffffn,
    decimals: (raw >> 48n) & 0xffn,
    isActive: flag(56n),
    isFrozen: flag(57n),
    borrowingEnabled: flag(58n),
    stableRateBorrowingEnabled: flag(59n),
    isPaused: flag(60n),
    isolationModeBorrowingEnabled: flag(61n),
    siloedBorrowing: flag(62n),
    flashLoanEnabled: flag(63n),
    reserveFactorBps: (raw >> 64n) & 0xffffn,
  };
}

/**
 * Aggregate liquidatable debt and collateral across consecutive underwater Fluid vault branches/ticks
 * strictly within the on-chain `getVaultLiquidation(vault, 0)` protocol ceiling.
 *
 * `branches` (from `config.vaultBranches[vault]`) is an optional **explicit pre-decoded branch-summary**
 * input whose `debtAmt` / `colAmt` are already denominated in raw debt/collateral token units.
 * When `branches` is omitted, we keep the verified on-chain `VaultState` ceiling intact without mixing
 * vault-internal `branchDebtLiquidity` units into debt-token amounts.
 * Pure exact-BigInt; never exceeds `ceilingDebtAmt` or `ceilingColAmt`.
 */
export function aggregateFluidBranchCascade({
  ceilingDebtAmt,
  ceilingColAmt,
  branches = [],
  topTick = 0n,
  branch = 0n,
  branchMinTick = 0n,
  baseBranchId = 0n,
  baseBranchMinima = 0n,
  liquidationPenaltyBps = 0n,
}) {
  const maxDebt = toStrictBigInt(ceilingDebtAmt, "ceilingDebtAmt", { min: 0n });
  const maxCol = toStrictBigInt(ceilingColAmt, "ceilingColAmt", { min: 0n });
  const penalty = toStrictBigInt(liquidationPenaltyBps, "liquidationPenaltyBps", { min: 0n, max: 10_000n });
  if (maxDebt === 0n || maxCol === 0n) {
    return {
      debtAmt: 0n, colAmt: 0n, ceilingDebtAmt: maxDebt, ceilingColAmt: maxCol,
      cascadeBranchCount: 0n, cascadeTickSpan: 0n, isMultiBranchCascade: false,
      cascadeBranches: [], branchSummarySource: "empty", liquidationPenaltyBps: penalty,
    };
  }

  const hasExplicitBranches = Array.isArray(branches) && branches.length > 0;
  if (!hasExplicitBranches) {
    const tTop = toStrictBigInt(topTick, "topTick");
    const tMin = toStrictBigInt(branchMinTick, "branchMinTick");
    const curBranch = toStrictBigInt(branch, "branch", { min: 0n });
    const baseId = toStrictBigInt(baseBranchId, "baseBranchId", { min: 0n });
    const baseMin = toStrictBigInt(baseBranchMinima, "baseBranchMinima");
    const lowestMinima = baseId > 0n && baseMin < tMin ? baseMin : tMin;
    const tickSpan = tTop > lowestMinima ? tTop - lowestMinima : 0n;
    const cascadeBranchCount = baseId > 0n ? 2n : 1n;
    return {
      debtAmt: maxDebt,
      colAmt: maxCol,
      ceilingDebtAmt: maxDebt,
      ceilingColAmt: maxCol,
      cascadeBranchCount,
      cascadeTickSpan: tickSpan,
      isMultiBranchCascade: cascadeBranchCount > 1n,
      cascadeBranches: [{
        branchId: curBranch,
        topTick: tTop,
        minimaTick: lowestMinima,
        tickSpan,
        absorbedDebtAmt: maxDebt,
        absorbedColAmt: maxCol,
      }],
      branchSummarySource: "vault_state_ceiling",
      liquidationPenaltyBps: penalty,
    };
  }

  const ordered = bounded(branches, "branches", 64).map((b, idx) => {
    const bTop = toStrictBigInt(b.topTick ?? b.tick ?? 0n, `branches[${idx}].topTick`);
    const bMin = toStrictBigInt(b.minimaTick ?? b.branchMinTick ?? bTop, `branches[${idx}].minimaTick`);
    const bDebt = toStrictBigInt(b.debtAmt ?? b.debtLiquidity ?? 0n, `branches[${idx}].debtAmt`, { min: 0n });
    const bCol = b.colAmt !== undefined && b.colAmt !== null
      ? toStrictBigInt(b.colAmt, `branches[${idx}].colAmt`, { min: 0n })
      : null;
    return {
      branchId: toStrictBigInt(b.branchId ?? b.branch ?? BigInt(idx + 1), `branches[${idx}].branchId`, { min: 0n }),
      topTick: bTop,
      minimaTick: bMin,
      debtAmt: bDebt,
      colAmt: bCol,
    };
  }).sort((a, b) => (b.topTick > a.topTick ? 1 : b.topTick < a.topTick ? -1
    : b.branchId > a.branchId ? 1 : b.branchId < a.branchId ? -1 : 0));

  let remDebt = maxDebt;
  let remCol = maxCol;
  let aggDebt = 0n;
  let aggCol = 0n;
  let totalTickSpan = 0n;
  const absorbed = [];
  let usedExplicitCol = false;

  for (const b of ordered) {
    if (remDebt === 0n) break;
    if (b.debtAmt === 0n) continue;
    const takeDebt = b.debtAmt < remDebt ? b.debtAmt : remDebt;
    let takeCol;
    if (b.colAmt !== null) {
      usedExplicitCol = true;
      const rawCol = takeDebt === b.debtAmt ? b.colAmt : (takeDebt * b.colAmt) / b.debtAmt;
      takeCol = rawCol < remCol ? rawCol : remCol;
    } else {
      const proRated = (takeDebt * maxCol) / maxDebt;
      takeCol = proRated < remCol ? proRated : remCol;
    }
    const tickSpan = b.topTick > b.minimaTick ? b.topTick - b.minimaTick : 0n;
    absorbed.push({
      branchId: b.branchId,
      topTick: b.topTick,
      minimaTick: b.minimaTick,
      tickSpan,
      absorbedDebtAmt: takeDebt,
      absorbedColAmt: takeCol,
    });
    aggDebt += takeDebt;
    aggCol += takeCol;
    remDebt -= takeDebt;
    remCol -= takeCol;
    totalTickSpan += tickSpan;
  }

  // If all branches used the uniform on-chain ceiling ratio and absorbed 100% of ceilingDebtAmt,
  // distribute any floor-division dust (<= absorbed.length - 1 wei) onto the last branch within ceilingColAmt.
  if (!usedExplicitCol && aggDebt === maxDebt && aggCol < maxCol && absorbed.length > 0) {
    const dust = maxCol - aggCol;
    if (dust < BigInt(absorbed.length)) {
      absorbed[absorbed.length - 1].absorbedColAmt += dust;
      aggCol += dust;
    }
  }

  return {
    debtAmt: aggDebt,
    colAmt: aggCol,
    ceilingDebtAmt: maxDebt,
    ceilingColAmt: maxCol,
    cascadeBranchCount: BigInt(absorbed.length),
    cascadeTickSpan: totalTickSpan,
    isMultiBranchCascade: absorbed.length > 1,
    cascadeBranches: absorbed,
    branchSummarySource: "explicit_branches",
    liquidationPenaltyBps: penalty,
  };
}

/** Deterministic ranking of Fluid liquidations by exact single-tx capture value (highest first). */
export function rankFluidLiquidations(liquidations, { tokenWei = null } = {}) {
  const scoreOf = (liq) => {
    const penaltyWeight = (liq.liquidationPenaltyBps ?? 0n) > 0n ? liq.liquidationPenaltyBps : 1n;
    const rawBonus = liq.debtAmt * penaltyWeight;
    if (liq.debtToken === ZERO_ADDRESS) return rawBonus;
    const price = tokenWei?.[liq.debtToken];
    if (price?.numerator !== undefined && price?.denominator !== undefined) {
      try {
        const num = toStrictBigInt(price.numerator, "tokenWei.numerator", { min: 1n });
        const den = toStrictBigInt(price.denominator, "tokenWei.denominator", { min: 1n });
        return (rawBonus * num) / den;
      } catch {
        return rawBonus;
      }
    }
    return rawBonus;
  };
  return [...liquidations].sort((a, b) => {
    const sa = scoreOf(a);
    const sb = scoreOf(b);
    if (sb !== sa) return sb > sa ? 1 : -1;
    const ba = a.cascadeBranchCount ?? 1n;
    const bb = b.cascadeBranchCount ?? 1n;
    if (bb !== ba) return bb > ba ? 1 : -1;
    const ta = a.cascadeTickSpan ?? 0n;
    const tb = b.cascadeTickSpan ?? 0n;
    if (tb !== ta) return tb > ta ? 1 : -1;
    return a.vault < b.vault ? -1 : a.vault > b.vault ? 1 : 0;
  });
}

function directions(pool, scales) {
  return [true, false].map((zeroForOne) => {
    const tokenIn = zeroForOne ? pool.token0 : pool.token1;
    const tokenOut = zeroForOne ? pool.token1 : pool.token0;
    const leg = { ...pool, tokenIn, tokenOut, zeroForOne };
    if (pool.venue === "univ4") {
      const protocol = zeroForOne ? pool.protocolFee & 4095n : pool.protocolFee >> 12n;
      if (protocol > 1000n) throw new Error("INVALID_V4_PROTOCOL_FEE");
      leg.feePpm = protocol + pool.fee - protocol * pool.fee / PPM;
      const squared = pool.sqrtPriceX96 ** 2n;
      leg.rateNum = (zeroForOne ? squared : Q192) * (PPM - leg.feePpm);
      leg.rateDen = (zeroForOne ? Q192 : squared) * PPM;
      const dirState = pool.directionTicks?.[zeroForOne ? "zeroForOne" : "oneForZero"];
      const singleLimit = clampSqrtPrice(v4TickPriceLimit({ tick: pool.tick, spacing: pool.spacing, zeroForOne }));
      if (dirState?.effectiveLiquidity !== undefined) leg.liquidity = dirState.effectiveLiquidity;
      leg.ticks = dirState?.ticks ?? [];
      leg.sqrtPriceLimitX96 = dirState?.sqrtPriceLimitX96 ?? singleLimit;
      leg.multiTickEnabled = Boolean(dirState?.multiTickEnabled);
      leg.bitmapWordsScanned = dirState?.bitmapWordsScanned ?? 0;
    } else {
      leg.inputScale = scales.get(tokenIn);
      leg.outputScale = scales.get(tokenOut);
      if (!leg.inputScale || !leg.outputScale) throw new Error("MISSING_TOKEN_DECIMALS");
      leg.curves = pool.curves.map((c) => zeroForOne
        ? { input: c.reserve0, output: c.reserve1, realOutput: c.real1 }
        : { input: c.reserve1, output: c.reserve0, realOutput: c.real0 });
      const best = leg.curves.reduce((a, b) => a.output * b.input >= b.output * a.input ? a : b);
      leg.rateNum = best.output * leg.outputScale * (PPM - pool.feePpm);
      leg.rateDen = best.input * leg.inputScale * PPM;
    }
    return leg;
  });
}

function sourceReads(source) {
  const { token, holder, kind, provider, collector } = source;
  const balance = token === ZERO_ADDRESS
    ? request(MULTICALL3_ADDRESS, SEL.nativeBalance, padAddress(holder)) : request(token, SEL.balance, padAddress(holder));
  if (kind === "AAVE") return [balance, request(provider, SEL.premium),
    request(provider, SEL.aaveConfig, padAddress(token)), request(provider, SEL.aaveReserve, padAddress(token))];
  if (kind === "BALANCER") return [balance, request(provider, SEL.balancerCollector), request(collector, SEL.balancerFee)];
  return [balance];
}

function decodeSource(source, results) {
  const capacity = decodeUint256At(getData(results[0]));
  let feeBps = 0n;
  if (source.kind === "AAVE") {
    feeBps = decodeUint256At(getData(results[1]));
    const cfgFlags = decodeAaveV3ReserveConfig(getData(results[2]));
    if (feeBps > 10_000n || !cfgFlags.isActive || cfgFlags.isPaused || !cfgFlags.flashLoanEnabled
      || decodeAddressAt(getData(results[3]), 8) !== source.holder) throw new Error("AAVE_RESERVE_UNAVAILABLE");
  }
  if (source.kind === "BALANCER" && (decodeAddressAt(getData(results[1])) !== source.collector
    || decodeUint256At(getData(results[2])) !== 0n)) throw new Error("BALANCER_ZERO_FEE_UNAVAILABLE");
  return { ...source, feeBps, capacity: capacity < source.maxAmount ? capacity : source.maxAmount };
}

/** Quorum-attested discovery: >=2 distinct providers confirm the head and every pinned Multicall3 batch. */
export async function discoverFluidOpportunities({ rpc = null, providers = null, config, nowMs = Date.now() }) {
  const cfg = parseConfig(config);
  const session = await openPinnedQuorumSession({
    providers, rpc, chainId: cfg.chainId, quorum: cfg.quorum, maxHeadAgeMs: cfg.maxHeadAgeMs,
    maxHeadSpreadBlocks: cfg.maxHeadSpreadBlocks, ns: "DISCOVERY", wrongChainCode: "DISCOVERY_CHAIN_MISMATCH", nowMs,
  });
  const blockHash = session.pin.hash;
  const batch = async (calls, { allowEmpty = false } = {}) =>
    (allowEmpty && calls.length === 0 ? [] : (await session.readBatch(calls)).rows);
  const rethrowTrustError = (err) => {
    if (String(err?.code ?? "").startsWith("DISCOVERY_")) throw err;
  };
  const jobs = [];
  const failures = [];
  const liquidations = [];
  const pools = [];
  const sources = [];
  function job(id, calls, consume) {
    jobs.push({ id, calls, consume });
  }
  for (const vault of cfg.vaults) {
    job(vault, [vaultProbe(cfg.vaultResolver, vault), request(cfg.vaultResolver, SEL.state, padAddress(vault)),
      request(cfg.vaultResolver, SEL.vaultConfig, padAddress(vault))], (rows) => {
      const quote = decodeLiquidation(getData(rows[0]), vault);
      if (quote.debtAmt === 0n || quote.colAmt === 0n) return;
      const vaultState = decodeFluidVaultState(getData(rows[1]));
      const liquidationPenaltyBps = decodeFluidVaultLiquidationPenaltyBps(getData(rows[2]));
      liquidations.push({ ...quote, ...vaultState, vault, liquidationPenaltyBps,
        opportunityId: `fluid-liq:${cfg.chainId}:${vault}` });
    });
  }
  let managerVerified = false;
  if (cfg.v4Pools.length) job(cfg.view, [request(cfg.view, SEL.manager)], (rows) => {
    managerVerified = decodeAddressAt(getData(rows[0])) === cfg.manager;
    if (!managerVerified) throw new Error("STATE_VIEW_MANAGER_MISMATCH");
  });
  for (const key of cfg.v4Pools) {
    job(key.id, [request(cfg.view, STATE_VIEW_GET_SLOT0_SELECTOR, padBytes32(key.id)),
      request(cfg.view, STATE_VIEW_GET_LIQUIDITY_SELECTOR, padBytes32(key.id))], (rows) => {
      const slot = decodeUniV4Slot0(getData(rows[0]), { poolKeyFee: key.fee });
      const liquidity = decodeUint256At(getData(rows[1]));
      if (!managerVerified || !slot || slot.sqrtPriceX96 === 0n || liquidity === 0n
        || liquidity >= 1n << 128n || slot.lpFee !== key.fee) throw new Error("V4_POOL_UNAVAILABLE");
      pools.push({ ...key, venue: "univ4", manager: cfg.manager, liquidity, ...slot });
    });
  }
  for (const pool of cfg.fluidPools) {
    job(pool, [request(cfg.dexResolver, SEL.fluidReserves, padAddress(pool))], (rows) =>
      pools.push(decodeFluidPool(getData(rows[0]), pool, cfg.dexResolver)));
  }
  for (const source of cfg.sources) {
    job(source.id, sourceReads(source), (rows) => sources.push(decodeSource(source, rows)));
  }
  const { rows: results, attested } = await session.readBatch(jobs.flatMap((j) => j.calls));
  const blockNumber = attested.number;
  const timestampMs = attested.timestampS * 1000n;
  const baseFeePerGasWei = attested.baseFeePerGasWei;
  let offset = 0;
  for (const { id, calls, consume } of jobs) {
    try {
      consume(results.slice(offset, offset + calls.length));
    } catch {
      failures.push(id);
    }
    offset += calls.length;
  }

  const tokens = [...new Set(pools.filter((p) => p.venue === "fluid").flatMap((p) => [p.token0, p.token1]))]
    .filter((t) => t !== ZERO_ADDRESS).sort();
  // Token decimals and the V4 tick reads below both depend only on the first batch: the decimals request is sent
  // now and awaited after the tick reads, so the two share a round trip.
  const decimalsRead = batch(tokens.map((t) => request(t, SEL.decimals)), { allowEmpty: true });
  decimalsRead.catch(() => {}); // rethrown by the await below; never an unhandled rejection in between
  // Fluid's getVaultLiquidation(vault, 0) already returns the protocol maximum liquidatable ceiling.
  // Skip redundant extra eth_calls unless caller explicitly configures custom sub-probes or opts into cascade probes.
  if (cfg.cascadeProbeAmounts.size > 0 || cfg.maxCascadeProbesPerVault > 0n) {
    const cascadeCalls = [];
    const cascadeMeta = [];
    const maxProbes = Number(cfg.maxCascadeProbesPerVault);
    for (let liqIdx = 0; liqIdx < liquidations.length; liqIdx++) {
      const liq = liquidations[liqIdx];
      if (liq.usesShares) continue;
      const customProbes = cfg.cascadeProbeAmounts.get(liq.vault);
      let probeAmounts = [];
      if (customProbes && customProbes.length > 0) {
        probeAmounts = [...new Set(customProbes)];
      } else if (maxProbes > 0 && liq.totalBorrow > liq.debtAmt && (liq.baseBranchId > 0n || liq.totalBranch > 1n)) {
        const seenAmt = new Set([liq.debtAmt]);
        let mult = 2n;
        for (let p = 0; p < maxProbes - 1; p++) {
          const candidateAmt = liq.debtAmt * mult;
          const clamped = candidateAmt < liq.totalBorrow ? candidateAmt : liq.totalBorrow;
          if (!seenAmt.has(clamped)) {
            seenAmt.add(clamped);
            probeAmounts.push(clamped);
          }
          mult *= 2n;
        }
        if (!seenAmt.has(liq.totalBorrow)) probeAmounts.push(liq.totalBorrow);
        probeAmounts = probeAmounts.slice(0, maxProbes);
      }
      for (const probeAmt of probeAmounts) {
        cascadeCalls.push(vaultProbe(cfg.vaultResolver, liq.vault, probeAmt));
        cascadeMeta.push({ liqIdx, probeAmt });
      }
    }
    if (cascadeCalls.length > 0) {
      try {
        const cascadeRows = await batch(cascadeCalls);
        if (Array.isArray(cascadeRows) && cascadeRows.length === cascadeCalls.length) {
          cascadeMeta.forEach(({ liqIdx }, idx) => {
            try {
              const liq = liquidations[liqIdx];
              const q = decodeLiquidation(getData(cascadeRows[idx]), liq.vault);
              if (!q.usesShares && q.debtToken === liq.debtToken && q.collateralToken === liq.collateralToken
                && q.debtAmt > liq.debtAmt && q.debtAmt <= liq.totalBorrow && q.colAmt > liq.colAmt) {
                liq.debtAmt = q.debtAmt;
                liq.colAmt = q.colAmt;
              }
            } catch {
              // Optional cascade probe failed or reverted above ceiling; keep verified ceiling.
            }
          });
        }
      } catch (err) {
        rethrowTrustError(err);
        // Optional cascade probes unavailable; keep verified initial ceiling.
      }
    }
  }

  for (let i = 0; i < liquidations.length; i++) {
    const liq = liquidations[i];
    const cascade = aggregateFluidBranchCascade({
      ceilingDebtAmt: liq.debtAmt,
      ceilingColAmt: liq.colAmt,
      branches: cfg.vaultBranches.get(liq.vault) ?? [],
      topTick: liq.topTick,
      branch: liq.branch,
      branchMinTick: liq.branchMinTick,
      baseBranchId: liq.baseBranchId,
      baseBranchMinima: liq.baseBranchMinima,
      liquidationPenaltyBps: liq.liquidationPenaltyBps,
    });
    liquidations[i] = { ...liq, ...cascade };
  }
  const rankedLiquidations = rankFluidLiquidations(liquidations, { tokenWei: cfg.tokenWei });

  // Bounded canonical-block-pinned UniV4 tick-bitmap & tick-info hydration (up to +-4 words, max 16 ticks/pool).
  // Fails gracefully back to single-tick quote if optional StateView tick-bitmap reads are unavailable.
  const v4Discovered = pools.filter((p) => p.venue === "univ4");
  if (v4Discovered.length > 0 && cfg.tickBitmapWords > 0n && cfg.maxInitializedTicksPerPool > 0n) {
    const bitmapCalls = [];
    const poolPlans = v4Discovered.map((pool) => {
      const compressed = floorDiv(BigInt(pool.tick), pool.spacing);
      const centerWord = compressed >> 8n;
      const minWord = centerWord - cfg.tickBitmapWords < INT16_MIN ? INT16_MIN : centerWord - cfg.tickBitmapWords;
      const maxWord = centerWord + cfg.tickBitmapWords > INT16_MAX ? INT16_MAX : centerWord + cfg.tickBitmapWords;
      const words = [];
      const startOffset = bitmapCalls.length;
      for (let w = minWord; w <= maxWord; w++) {
        words.push(w);
        bitmapCalls.push(request(cfg.view, SEL.tickBitmap, padBytes32(pool.id), padInt256(w)));
      }
      return { pool, centerWord, minWord, maxWord, words, startOffset };
    });

    try {
      const bitmapRows = await batch(bitmapCalls);
      if (Array.isArray(bitmapRows) && bitmapRows.length === bitmapCalls.length) {
        const maxTicks = Number(cfg.maxInitializedTicksPerPool);
        const halfTicks = Math.floor(maxTicks / 2);
        const tickInfoCalls = [];
        const tickInfoKeys = [];
        const directionPlans = [];

        for (const plan of poolPlans) {
          const { pool, centerWord, minWord, maxWord, words, startOffset } = plan;
          const wordMap = new Map();
          words.forEach((w, idx) => {
            try {
              wordMap.set(w, decodeUint256At(getData(bitmapRows[startOffset + idx]), 0));
            } catch {
              wordMap.set(w, null);
            }
          });

          let downContiguous = false;
          let lowestWord = centerWord;
          let downWordsScanned = 0;
          const downCandidates = [];
          if (wordMap.get(centerWord) !== null) {
            downContiguous = true;
            for (let w = centerWord; w >= minWord; w--) {
              const bits = wordMap.get(w);
              if (bits === null || bits === undefined) break;
              lowestWord = w;
              downWordsScanned += 1;
              if (downCandidates.length <= maxTicks) {
                const wordTicks = decodeUniV4TickBitmapWord(w, bits, pool.spacing);
                for (let k = wordTicks.length - 1; k >= 0; k--) {
                  const t = wordTicks[k];
                  if (t <= BigInt(pool.tick)) {
                    downCandidates.push(t);
                    if (downCandidates.length > maxTicks) break;
                  }
                }
              }
            }
          }

          let upContiguous = false;
          let highestWord = centerWord;
          let upWordsScanned = 0;
          const upCandidates = [];
          if (wordMap.get(centerWord) !== null) {
            upContiguous = true;
            for (let w = centerWord; w <= maxWord; w++) {
              const bits = wordMap.get(w);
              if (bits === null || bits === undefined) break;
              highestWord = w;
              upWordsScanned += 1;
              if (upCandidates.length <= maxTicks) {
                const wordTicks = decodeUniV4TickBitmapWord(w, bits, pool.spacing);
                for (let k = 0; k < wordTicks.length; k++) {
                  const t = wordTicks[k];
                  if (t > BigInt(pool.tick)) {
                    upCandidates.push(t);
                    if (upCandidates.length > maxTicks) break;
                  }
                }
              }
            }
          }

          let downQuota = Math.min(downCandidates.length, halfTicks);
          let upQuota = Math.min(upCandidates.length, halfTicks);
          let extra = maxTicks - downQuota - upQuota;
          if (extra > 0 && downQuota < downCandidates.length) {
            const add = Math.min(extra, downCandidates.length - downQuota);
            downQuota += add;
            extra -= add;
          }
          if (extra > 0 && upQuota < upCandidates.length) {
            const add = Math.min(extra, upCandidates.length - upQuota);
            upQuota += add;
          }

          for (let i = 0; i < downQuota; i++) {
            const t = downCandidates[i];
            tickInfoCalls.push(request(cfg.view, SEL.tickInfo, padBytes32(pool.id), padInt256(t)));
            tickInfoKeys.push(`${pool.id}:${t}`);
          }
          for (let i = 0; i < upQuota; i++) {
            const t = upCandidates[i];
            tickInfoCalls.push(request(cfg.view, SEL.tickInfo, padBytes32(pool.id), padInt256(t)));
            tickInfoKeys.push(`${pool.id}:${t}`);
          }

          directionPlans.push({
            pool,
            zeroForOne: {
              contiguous: downContiguous, edgeWord: lowestWord, wordsScanned: downWordsScanned,
              candidates: downCandidates, quota: downQuota,
            },
            oneForZero: {
              contiguous: upContiguous, edgeWord: highestWord, wordsScanned: upWordsScanned,
              candidates: upCandidates, quota: upQuota,
            },
          });
        }

        const tickInfoMap = new Map();
        if (tickInfoCalls.length > 0) {
          try {
            const infoRows = await batch(tickInfoCalls);
            if (Array.isArray(infoRows) && infoRows.length === tickInfoCalls.length) {
              tickInfoKeys.forEach((key, idx) => {
                try {
                  tickInfoMap.set(key, decodeUniV4TickInfo(getData(infoRows[idx])));
                } catch {
                  tickInfoMap.set(key, null);
                }
              });
            }
          } catch (err) {
            rethrowTrustError(err);
            // Tick info batch unavailable; directions with pending ticks fail closed to single-tick limit.
          }
        }

        const buildDirectionState = (pool, zeroForOne, dirPlan) => {
          const singleLimit = clampSqrtPrice(v4TickPriceLimit({ tick: pool.tick, spacing: pool.spacing, zeroForOne }));
          if (!dirPlan.contiguous) {
            return {
              ticks: [], sqrtPriceLimitX96: singleLimit, effectiveLiquidity: pool.liquidity,
              multiTickEnabled: false, bitmapWordsScanned: 0,
            };
          }
          const verified = [];
          let effectiveLiquidity = pool.liquidity;
          let consumedCount = 0;
          let prev = pool.sqrtPriceX96;
          for (let idx = 0; idx < dirPlan.quota; idx++) {
            const t = dirPlan.candidates[idx];
            const info = tickInfoMap.get(`${pool.id}:${t}`);
            if (!info) break;
            const sTick = tickToSqrtPriceX96(t);
            if (sTick < V4_MIN_SQRT_PRICE_X96 || sTick > V4_MAX_SQRT_PRICE_X96) break;
            // Exact upper tick-boundary case: slot0.tick = T - 1 with sqrtP === sqrt(T) swapping up.
            // Uniswap V4 crosses T at zero input before advancing above sqrt(T); apply its liquidityNet
            // up front so emitted ticks stay strictly > sqrtP (matching rust/apex-core/src/multichain_amm.rs).
            if (!zeroForOne && idx === 0 && sTick === prev) {
              const nextLiq = effectiveLiquidity + info.liquidityNet;
              if (nextLiq < 0n || nextLiq > MAX_UINT128) break;
              effectiveLiquidity = nextLiq;
              consumedCount += 1;
              continue;
            }
            const ordered = zeroForOne ? (verified.length === 0 ? sTick <= prev : sTick < prev) : sTick > prev;
            if (!ordered) break;
            verified.push({
              tick: t,
              sqrtPriceX96: sTick,
              liquidityGross: info.liquidityGross,
              liquidityNet: info.liquidityNet,
            });
            prev = sTick;
            consumedCount += 1;
          }

          let safeLimit;
          if (consumedCount < dirPlan.candidates.length) {
            const stopTick = dirPlan.candidates[consumedCount];
            const stopSqrt = tickToSqrtPriceX96(stopTick);
            safeLimit = clampSqrtPrice(stopSqrt + (zeroForOne ? 1n : -1n));
          } else if (zeroForOne) {
            const unseenTick = ((dirPlan.edgeWord << 8n) - 1n) * pool.spacing;
            const boundTick = unseenTick < V4_MIN_TICK ? V4_MIN_TICK : unseenTick;
            safeLimit = boundTick === V4_MIN_TICK
              ? V4_MIN_SQRT_PRICE_LIMIT
              : clampSqrtPrice(tickToSqrtPriceX96(boundTick) + 1n);
          } else {
            const unseenTick = ((dirPlan.edgeWord + 1n) << 8n) * pool.spacing;
            const boundTick = unseenTick > V4_MAX_TICK ? V4_MAX_TICK : unseenTick;
            safeLimit = boundTick === V4_MAX_TICK
              ? V4_MAX_SQRT_PRICE_X96
              : clampSqrtPrice(tickToSqrtPriceX96(boundTick) - 1n);
          }

          const limitInDirection = zeroForOne ? safeLimit < pool.sqrtPriceX96 : safeLimit > pool.sqrtPriceX96;
          if (!limitInDirection) {
            return {
              ticks: [], sqrtPriceLimitX96: safeLimit, effectiveLiquidity: pool.liquidity,
              multiTickEnabled: false, bitmapWordsScanned: dirPlan.wordsScanned,
            };
          }

          const clippedTicks = verified.filter((tk) => (zeroForOne ? tk.sqrtPriceX96 >= safeLimit : tk.sqrtPriceX96 <= safeLimit));
          return {
            ticks: clippedTicks,
            sqrtPriceLimitX96: safeLimit,
            effectiveLiquidity,
            multiTickEnabled: true,
            bitmapWordsScanned: dirPlan.wordsScanned,
          };
        };

        for (const dp of directionPlans) {
          dp.pool.directionTicks = {
            zeroForOne: buildDirectionState(dp.pool, true, dp.zeroForOne),
            oneForZero: buildDirectionState(dp.pool, false, dp.oneForZero),
          };
        }
      }
    } catch (err) {
      rethrowTrustError(err);
      // Optional StateView.getTickBitmap unavailable on this RPC; pools stay on single-tick fallback.
    }
  }

  const decimals = await decimalsRead;
  const scales = new Map([[ZERO_ADDRESS, 10n ** 18n]]);
  tokens.forEach((token, i) => {
    try {
      const precision = decodeUint256At(getData(decimals[i]));
      if (precision > 36n) throw new Error("UNSUPPORTED_DECIMALS");
      scales.set(token, 10n ** precision);
    } catch {
      failures.push(token);
    }
  });

  const legs = pools.sort(byKey).flatMap((pool) => {
    try { return directions(pool, scales); } catch { failures.push(pool.id); return []; }
  });
  const spreads = [];
  for (const buy of legs) {
    for (const sell of legs) {
      if (buy.id === sell.id || buy.tokenIn !== sell.tokenOut || buy.tokenOut !== sell.tokenIn) continue;
      if (buy.rateNum * sell.rateNum <= buy.rateDen * sell.rateDen) continue;
      spreads.push({ opportunityId: `fluid-spread:${cfg.chainId}:${buy.id}:${sell.id}:${buy.tokenIn}`,
        debtToken: buy.tokenIn, legs: [buy, sell] });
    }
  }
  return {
    chainId: cfg.chainId, blockHash, blockNumber, timestampMs, baseFeePerGasWei, maxHeadAgeMs: session.maxPinAgeMs ?? cfg.maxHeadAgeMs,
    failures, liquidations: rankedLiquidations, spreads, legs, sources,
    async verifyHead() {
      await session.verifyCanonicalHead("DISCOVERY_HEAD_REORGED");
    },
    async verifyFluidLegs(candidate, amount, inputs) {
      const calls = [];
      const checks = [];
      if (candidate.vault) {
        calls.push(vaultProbe(cfg.vaultResolver, candidate.vault, amount));
        checks.push((data) => {
          const q = decodeLiquidation(data, candidate.vault);
          return !q.usesShares && q.debtToken === candidate.debtToken && q.collateralToken === candidate.collateralToken
            && q.debtAmt === amount && q.colAmt >= inputs[0];
        });
      }
      if (candidate.splitExit && inputs?.splitDetail) {
        candidate.legs.forEach((leg, i) => {
          if (leg.venue !== "fluid") return;
          const legIn = inputs.splitDetail.allocations[i];
          const legOut = inputs.splitDetail.outputs[i];
          if (legIn <= 0n) return;
          calls.push(request(leg.resolver, SEL.fluidSwap, padAddress(leg.id), padBool(leg.zeroForOne),
            padUint256(legIn), padUint256(0n)));
          checks.push((data) => decodeUint256At(data) >= legOut);
        });
      } else {
        candidate.legs.forEach((leg, i) => {
          if (leg.venue !== "fluid") return;
          calls.push(request(leg.resolver, SEL.fluidSwap, padAddress(leg.id), padBool(leg.zeroForOne),
            padUint256(inputs[i]), padUint256(0n)));
          checks.push((data) => decodeUint256At(data) >= inputs[i + 1]);
        });
      }
      if (calls.length === 0) return true;
      const output = await batch(calls);
      return checks.every((check, i) => check(getData(output[i])));
    },
  };
}
