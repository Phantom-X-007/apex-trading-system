/**
 * APEX W67-MAX — Multi-chain EVM zero-collateral liquidation & flashloan cascade planner (`keepers_evm/`).
 *
 * Pure planning functions. Exact BigInt on every amount, price, fee and gas value; JS number floats are refused.
 * No I/O, no network, no keys, no signing. `LIVE_BROADCAST_CAPABLE = false`: the output is a plan that the
 * existing disarmed signer path would have to re-simulate and gate before anything could be sent.
 *
 *   1. `sizeEvmFlashloanLiquidation`  Aave V3.3 / Spark liquidation sized across every flashloan lender
 *      (BALANCER, MORPHO, UNIV4 at 0 bps; AAVE_V3, SPARK at 5 bps). Each lender is searched over its own
 *      capacity; the strictly highest net profit wins; ties go to the lower fee, then the configured order.
 *      Close factor and the MUST_NOT_LEAVE_DUST leftover rule mirror Aave V3.3 LiquidationLogic.
 *      Seized collateral is valued through a greedy split across several V2 / V3 pools.
 *   2. `planCompoundV3AtomicAbsorbBuy`  Comet absorb -> flash borrow base -> buyCollateral -> swap -> repay -> sweep.
 *   3. `planSkyDutchAuctionSnipe`  Sky Clipper take: earliest block where the auction price makes the take
 *      clear `minNetProfit` (LinearDecrease / StairstepExponentialDecrease, exact ray math, Clipper chost rule).
 *   4. `packCascadeBatch` / `computeKeeperPriorityBid`  profit-per-gas knapsack batching and a profit-share
 *      priority bid bounded by the per-tx cost cap, the revert-gas budget and the net-profit floor.
 */

export const SCHEMA = "apex.keepers_evm.flashloan_cascade_planner.v1";
export const LIVE_BROADCAST_CAPABLE = false;

export const BPS = 10_000n;
export const PIPS = 1_000_000n;
export const WAD = 10n ** 18n;
export const RAY = 10n ** 27n;
export const Q96 = 1n << 96n;
export const GWEI = 1_000_000_000n;
export const ETH = WAD;

/** Default flashloan fee table (bps). A lender id outside this table is refused. */
export const FLASHLOAN_LENDER_FEES_BPS = Object.freeze({
  BALANCER: 0n,
  MORPHO: 0n,
  UNIV4: 0n,
  AAVE_V3: 5n,
  SPARK: 5n,
});

/** Aave V3.3 LiquidationLogic constants (base currency is USD with 8 decimals). */
export const AAVE_CLOSE_FACTOR_HF_THRESHOLD = 950_000_000_000_000_000n; // 0.95e18
export const AAVE_DEFAULT_LIQUIDATION_CLOSE_FACTOR_BPS = 5_000n;
export const AAVE_MAX_LIQUIDATION_CLOSE_FACTOR_BPS = 10_000n;
export const AAVE_MIN_BASE_MAX_CLOSE_FACTOR_THRESHOLD = 2_000n * 10n ** 8n; // $2,000
export const AAVE_MIN_LEFTOVER_BASE = 1_000n * 10n ** 8n; // $1,000
export const HEALTH_FACTOR_LIQUIDATION_THRESHOLD = WAD;
/** `sizeEvmFlashloanLiquidation({ ruleset })`: AAVE_V3_3 (default, unchanged) or AAVE_V3_8 (exact; needs totalDebtBase). */
export const AAVE_RULESET_V3_3 = "AAVE_V3_3";
export const AAVE_RULESET_V3_8 = "AAVE_V3_8";

/** Comet factor scale. */
export const COMET_FACTOR_SCALE = WAD;

/** Existing KEEPERS per-tx cost cap (0.05 ETH). */
export const DEFAULT_MAX_TX_COST_CAP_WEI = 50_000_000_000_000_000n;

const MAX_GRID = 256n;
const MAX_SPLIT_CHUNKS = 1_024n;
const MAX_POOLS = 16;
const MAX_LENDERS = 16;
const MAX_CANDIDATES = 4_096;
const MAX_SNIPE_BLOCKS = 1_000_000n;
const MAX_REFINE_ROUNDS = 12;
const U256_MAX = (1n << 256n) - 1n;

// -----------------------------------------------------------------------------
// Errors & validation
// -----------------------------------------------------------------------------

export class CascadePlannerError extends Error {
  constructor(code, message) {
    super(`[${code}] ${message}`);
    this.name = "CascadePlannerError";
    this.code = code;
  }
}

const fail = (code, message) => {
  throw new CascadePlannerError(code, message);
};

function big(value, name, { min = 0n, max = U256_MAX } = {}) {
  if (typeof value !== "bigint") fail("INVALID_BIGINT", `${name} must be a BigInt (floats are refused)`);
  if (value < min) fail("BIGINT_BELOW_MIN", `${name}=${value} < ${min}`);
  if (value > max) fail("BIGINT_ABOVE_MAX", `${name}=${value} > ${max}`);
  return value;
}

function optBig(value, name, dflt, bounds) {
  return value === undefined ? dflt : big(value, name, bounds);
}

function obj(value, name) {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    fail("INVALID_OBJECT", `${name} must be a plain object`);
  }
  return value;
}

function arr(value, name, { min = 1, max = MAX_CANDIDATES } = {}) {
  if (!Array.isArray(value)) fail("INVALID_ARRAY", `${name} must be an array`);
  if (value.length < min || value.length > max) {
    fail("ARRAY_LENGTH", `${name} must hold between ${min} and ${max} entries (got ${value.length})`);
  }
  return value;
}

function str(value, name) {
  if (typeof value !== "string" || value.length === 0 || value.length > 128) {
    fail("INVALID_STRING", `${name} must be a non-empty string of at most 128 chars`);
  }
  return value;
}

const minBig = (a, b) => (a < b ? a : b);
const maxBig = (a, b) => (a > b ? a : b);
const ceilDiv = (a, b) => (a === 0n ? 0n : (a + b - 1n) / b);
const pow10 = (decimals) => 10n ** big(decimals, "decimals", { max: 36n });

/** Aave WadRayMath/PercentageMath half-up percentMul. */
export const percentMul = (value, percentage) => (value * percentage + BPS / 2n) / BPS;
/** Aave PercentageMath half-up percentDiv. */
export const percentDiv = (value, percentage) => (value * BPS + percentage / 2n) / percentage;

/** Convert a wei gas cost into debt-token units, rounding up (cost is never understated). */
export function gasCostInDebtUnits(gasCostWei, debtUnitsPerEth) {
  big(gasCostWei, "gasCostWei");
  big(debtUnitsPerEth, "debtUnitsPerEth", { min: 1n });
  return ceilDiv(gasCostWei * debtUnitsPerEth, ETH);
}

/** Convert debt-token units into wei, rounding toward zero (signed). */
export function debtUnitsToWei(amount, debtUnitsPerEth) {
  big(debtUnitsPerEth, "debtUnitsPerEth", { min: 1n });
  if (typeof amount !== "bigint") fail("INVALID_BIGINT", "amount must be a BigInt");
  return (amount * ETH) / debtUnitsPerEth;
}

// -----------------------------------------------------------------------------
// Flashloan lenders
// -----------------------------------------------------------------------------

function parseLenders(lenders) {
  arr(lenders, "lenders", { max: MAX_LENDERS });
  const seen = new Set();
  return lenders.map((raw, order) => {
    const l = obj(raw, `lenders[${order}]`);
    const id = str(l.id, `lenders[${order}].id`);
    if (!Object.hasOwn(FLASHLOAN_LENDER_FEES_BPS, id)) fail("UNKNOWN_LENDER", `lender ${id} is not configured`);
    if (seen.has(id)) fail("DUPLICATE_LENDER", `lender ${id} listed twice`);
    seen.add(id);
    const feeBps = optBig(l.feeBps, `${id}.feeBps`, FLASHLOAN_LENDER_FEES_BPS[id], { max: 100n });
    return { id, order, feeBps, capacity: big(l.capacity, `${id}.capacity`) };
  });
}

/** Flash fee rounded up so the repay amount is never understated. */
export const flashFee = (amount, feeBps) => ceilDiv(amount * feeBps, BPS);

// -----------------------------------------------------------------------------
// DEX pools & split-swap valuation
// -----------------------------------------------------------------------------

function parsePools(pools) {
  arr(pools, "pools", { max: MAX_POOLS });
  return pools.map((raw, i) => {
    const p = obj(raw, `pools[${i}]`);
    const kind = str(p.kind, `pools[${i}].kind`);
    if (kind === "V2") {
      return {
        kind,
        id: p.id ?? `pool${i}`,
        reserveIn: big(p.reserveIn, `pools[${i}].reserveIn`, { min: 1n }),
        reserveOut: big(p.reserveOut, `pools[${i}].reserveOut`, { min: 1n }),
        feeBps: big(p.feeBps, `pools[${i}].feeBps`, { max: BPS - 1n }),
      };
    }
    if (kind === "V3") {
      if (typeof p.zeroForOne !== "boolean") fail("INVALID_BOOL", `pools[${i}].zeroForOne must be boolean`);
      const sqrtPriceX96 = big(p.sqrtPriceX96, `pools[${i}].sqrtPriceX96`, { min: 1n, max: (1n << 160n) - 1n });
      const limit = optBig(p.sqrtPriceLimitX96, `pools[${i}].sqrtPriceLimitX96`, null, { min: 1n, max: (1n << 160n) - 1n });
      if (limit !== null && (p.zeroForOne ? limit >= sqrtPriceX96 : limit <= sqrtPriceX96)) {
        fail("INVALID_PRICE_LIMIT", `pools[${i}].sqrtPriceLimitX96 is on the wrong side of the price`);
      }
      return {
        kind,
        id: p.id ?? `pool${i}`,
        liquidity: big(p.liquidity, `pools[${i}].liquidity`, { min: 1n, max: (1n << 128n) - 1n }),
        sqrtPriceX96,
        sqrtPriceLimitX96: limit,
        zeroForOne: p.zeroForOne,
        feePips: big(p.feePips, `pools[${i}].feePips`, { max: PIPS - 1n }),
      };
    }
    return fail("INVALID_POOL_KIND", `pools[${i}].kind must be V2 or V3`);
  });
}

/** Exact single-pool output. V2: constant product. V3: one active liquidity range, clamped at the price limit. */
export function poolAmountOut(pool, amountIn) {
  if (amountIn <= 0n) return 0n;
  if (pool.kind === "V2") {
    const inWithFee = amountIn * (BPS - pool.feeBps);
    return (inWithFee * pool.reserveOut) / (pool.reserveIn * BPS + inWithFee);
  }
  const L = pool.liquidity;
  const sqrtP = pool.sqrtPriceX96;
  const amt = (amountIn * (PIPS - pool.feePips)) / PIPS;
  if (amt === 0n) return 0n;
  if (pool.zeroForOne) {
    // getNextSqrtPriceFromAmount0RoundingUp, then getAmount1Delta rounding down.
    const num = L * Q96;
    let next = ceilDiv(num * sqrtP, num + amt * sqrtP);
    if (pool.sqrtPriceLimitX96 != null && next < pool.sqrtPriceLimitX96) next = pool.sqrtPriceLimitX96;
    return (L * (sqrtP - next)) / Q96;
  }
  // getNextSqrtPriceFromAmount1RoundingDown, then getAmount0Delta rounding down.
  let next = sqrtP + (amt * Q96) / L;
  if (pool.sqrtPriceLimitX96 != null && next > pool.sqrtPriceLimitX96) next = pool.sqrtPriceLimitX96;
  return ((L * Q96 * (next - sqrtP)) / next) / sqrtP;
}

/**
 * Greedy marginal split of `amountIn` across pools in `chunks` equal slices (remainder on the last slice).
 * Each slice goes to the pool with the largest marginal output (ties: lowest pool index).
 */
export function quoteSplitSwap(pools, amountIn, { chunks = 32n } = {}) {
  big(amountIn, "amountIn");
  big(chunks, "chunks", { min: 1n, max: MAX_SPLIT_CHUNKS });
  const alloc = pools.map(() => 0n);
  const outs = pools.map(() => 0n);
  if (amountIn > 0n) {
    const n = amountIn < chunks ? amountIn : chunks;
    const slice = amountIn / n;
    for (let k = 0n; k < n; k += 1n) {
      const piece = k === n - 1n ? amountIn - slice * (n - 1n) : slice;
      let bestIdx = 0;
      let bestGain = -1n;
      let bestOut = 0n;
      for (let i = 0; i < pools.length; i += 1) {
        const o = poolAmountOut(pools[i], alloc[i] + piece);
        const gain = o - outs[i];
        if (gain > bestGain) {
          bestGain = gain;
          bestIdx = i;
          bestOut = o;
        }
      }
      alloc[bestIdx] += piece;
      outs[bestIdx] = bestOut;
    }
  }
  const allocations = [];
  let amountOut = 0n;
  for (let i = 0; i < pools.length; i += 1) {
    amountOut += outs[i];
    if (alloc[i] > 0n) allocations.push({ poolId: pools[i].id, kind: pools[i].kind, amountIn: alloc[i], amountOut: outs[i] });
  }
  // Never return less than the best single pool; on a tie prefer the single hop.
  if (amountIn > 0n) {
    let bestIdx = -1;
    let bestSingle = -1n;
    for (let i = 0; i < pools.length; i += 1) {
      const o = poolAmountOut(pools[i], amountIn);
      if (o > bestSingle) {
        bestSingle = o;
        bestIdx = i;
      }
    }
    if (bestSingle > amountOut || (bestSingle === amountOut && allocations.length > 1)) {
      const pool = pools[bestIdx];
      return {
        amountIn,
        amountOut: bestSingle,
        allocations: [{ poolId: pool.id, kind: pool.kind, amountIn, amountOut: bestSingle }],
      };
    }
  }
  return { amountIn, amountOut, allocations };
}

/** Public wrapper with validation. */
export function quoteSplitSwapValidated(pools, amountIn, opts = {}) {
  return quoteSplitSwap(parsePools(pools), amountIn, opts);
}

// -----------------------------------------------------------------------------
// Deterministic integer search over [0, xmax]
// -----------------------------------------------------------------------------

/**
 * Deterministic integer search. Round 0 probes a linear grid plus geometric points xmax >> k down to 1, so small
 * optima on a huge range are found. Later rounds refine linearly between the probes that bracket the best point,
 * until the bracket is exhausted (every integer probed) or MAX_REFINE_ROUNDS is hit.
 * `evaluate(x)` returns `{ x, net, ... }` or null (infeasible). `beats(a, b)`: true when b ranks strictly before a
 * (default: higher `net`, ties keep the smaller x; AAVE_V3_8 passes compareAaveChoices).
 */
const higherNetSmallerX = (a, b) => b.net > a.net || (b.net === a.net && b.x < a.x);
function maximizeOverRange(xmax, evaluate, grid, seeds = [], beats = higherNetSmallerX) {
  if (xmax <= 0n) return null;
  let best = null;
  const seen = new Set();
  const probes = [];
  const consider = (x) => {
    if (x <= 0n || x > xmax || seen.has(x)) return;
    seen.add(x);
    probes.push(x);
    const r = evaluate(x);
    if (r === null) return;
    if (best === null || beats(best, r)) best = r;
  };
  const steps0 = xmax < grid ? xmax : grid;
  for (let k = 1n; k <= steps0; k += 1n) consider((xmax * k) / steps0);
  for (let g = xmax >> 1n; g > 0n; g >>= 1n) consider(g);
  for (const sd of seeds) consider(sd);
  for (let round = 0; round < MAX_REFINE_ROUNDS && best !== null; round += 1) {
    const anchor = best.x;
    let lo = 0n;
    let hi = xmax + 1n;
    for (const x of probes) {
      if (x < anchor && x > lo) lo = x;
      if (x > anchor && x < hi) hi = x;
    }
    if (hi > xmax) hi = xmax;
    const span = hi - lo;
    if (span <= 1n) break;
    const steps = span < grid ? span : grid;
    const before = probes.length;
    for (let k = 1n; k < steps; k += 1n) consider(lo + (span * k) / steps);
    if (probes.length === before) break;
  }
  return best;
}

/** Keep the better of two search results (`beats`, as in maximizeOverRange). */
function better(a, b, beats = higherNetSmallerX) {
  if (a === null) return b;
  if (b === null) return a;
  return beats(a, b) ? b : a;
}

/**
 * THE AAVE_V3_8 choice order — the only place two Aave v3.8 choices (a pair search, a pair's best, the best across
 * pairs, the planner's search) are compared. A TOTAL order over (net, actualDebtRepaid, request, debtIndex,
 * collateralIndex); returns < 0 when `a` ranks before `b`, 0 only when every key is equal (the same pair and request,
 * hence the same executed outcome):
 *   1. higher net
 *   2. smaller actual repayment (what LiquidationLogic.sol:445-449 pulls)
 *   3. LARGER request (the same outcome: a request at the cap still seizes the whole balance if the collateral
 *      accrues interest before inclusion, one at the boundary may not)
 *   4. smaller debt reserve index, 5. smaller collateral reserve index — the index of the reserve in the Pool's
 *      getReservesList() read at the pinned block (debt first, then collateral; one fixed pair: both 0)
 * choice: { net, actualDebtRepaid, request, debtIndex, collateralIndex } (BigInt amounts, integer indices).
 */
export function compareAaveChoices(a, b) {
  const cmp = (x, y) => (x < y ? -1 : x > y ? 1 : 0);
  return cmp(b.net, a.net) || cmp(a.actualDebtRepaid, b.actualDebtRepaid) || cmp(b.request, a.request) || cmp(a.debtIndex, b.debtIndex) || cmp(a.collateralIndex, b.collateralIndex);
}

// -----------------------------------------------------------------------------
// 1. Aave V3.3 / Spark liquidation sized across every flashloan lender
// -----------------------------------------------------------------------------

function parseAaveInput(input) {
  const i = obj(input, "liquidation input");
  const d = obj(i.debt, "debt");
  const c = obj(i.collateral, "collateral");
  const debt = {
    unit: pow10(d.decimals),
    price: big(d.priceBase, "debt.priceBase", { min: 1n }),
    userDebt: big(d.userDebt, "debt.userDebt", { min: 1n }),
  };
  const bonus = big(c.liquidationBonusBps, "collateral.liquidationBonusBps", { min: BPS + 1n, max: 2n * BPS });
  const collateral = {
    unit: pow10(c.decimals),
    price: big(c.priceBase, "collateral.priceBase", { min: 1n }),
    userBalance: big(c.userBalance, "collateral.userBalance", { min: 1n }),
    bonus,
    protocolFeeBps: optBig(c.protocolFeeBps, "collateral.protocolFeeBps", 0n, { max: BPS }),
  };
  // AAVE_V3_8 only, optional: what the collateral reserve can pay out in underlying (aaveV38Executed step 6)
  if (c.liquidity !== undefined) {
    const l = obj(c.liquidity, "collateral.liquidity");
    if (typeof l.sameReserve !== "boolean") fail("INVALID_INPUT", "collateral.liquidity.sameReserve must be a boolean");
    collateral.liquidity = { virtualBalance: big(l.virtualBalance, "collateral.liquidity.virtualBalance"), underlyingBalance: big(l.underlyingBalance, "collateral.liquidity.underlyingBalance"), sameReserve: l.sameReserve };
  }
  const hf = big(i.healthFactorE18, "healthFactorE18");
  if (hf >= HEALTH_FACTOR_LIQUIDATION_THRESHOLD) fail("NOT_LIQUIDATABLE", "health factor is at or above 1.0");
  const ruleset = i.ruleset ?? AAVE_RULESET_V3_3;
  if (ruleset !== AAVE_RULESET_V3_3 && ruleset !== AAVE_RULESET_V3_8) fail("UNKNOWN_RULESET", "ruleset must be AAVE_V3_3 or AAVE_V3_8");
  const totalDebtBase = ruleset === AAVE_RULESET_V3_8 ? big(i.totalDebtBase, "totalDebtBase", { min: 1n }) : null;
  if (collateral.liquidity && ruleset !== AAVE_RULESET_V3_8) fail("INVALID_INPUT", "collateral.liquidity is an AAVE_V3_8 input");
  return { debt, collateral, hf, ruleset, totalDebtBase };
}

/**
 * Exact Aave v3.8 `Pool.liquidationCall(collateral, debt, user, debtToCoverRequested, false)` arithmetic — THE single
 * step-1 model every AAVE_V3_8 caller uses (close factor, outcome, pair chooser, planner search and replay). Source:
 * aave-dao/aave-v3-origin branch feat/V3.8 @ aedc9dd4 (POOL_REVISION 12), src/contracts/protocol/libraries/: "LL" =
 * logic/LiquidationLogic.sol, "VL" = logic/ValidationLogic.sol, "PM" = math/PercentageMath.sol. In LL order:
 *   0. VL:281-284 HF < 1e18 and VL:291 reserve debt != 0, else the call reverts
 *   1. close-factor cap (LL:247-278): reserve debt in base mulDivCeil (:247-251), reserve collateral in base floor
 *      (:254-256); 50 % applies only when both are >= $2,000 AND HF > 0.95e18 (strict), and then only when the reserve
 *      debt exceeds 50 % (PM:25-39 percentMul, half-up) of the ACCOUNT's total debt: cap = that half * unit / price
 *   2. actualDebtToLiquidate = min(debtToCoverRequested, cap)                                     (LL:280-282)
 *   3. _calculateAvailableCollateralToLiquidate (LL:284-297 -> :583-625): baseCollateral floor (:599-601);
 *      maxCollateral = percentMulFloor(base, bonus) (:603, PM:59-71); if that exceeds the balance the WHOLE balance is
 *      seized and the debt repaid is REDUCED to percentDivCeil(value of the balance, bonus) (:605-608, PM:107-119) —
 *      so a request ABOVE a funding limit can repay an amount WITHIN it; else the debt repaid is the request
 *      (:609-612); protocol fee = percentMulCeil(collateral - percentDivFloor(collateral, bonus), fee) (:614-623)
 *   4. MUST_NOT_LEAVE_DUST unless all reserve debt or all collateral goes: leftover debt mulDivCeil, leftover
 *      collateral floor, each >= $1,000                                                            (LL:299-325)
 *   5. the Pool pulls actualDebtRepaid from the liquidator                                         (LL:445-449)
 *   6. (optional `collateral.liquidity`) receiveAToken = false: _burnCollateralATokens (LL:410 -> :469-492) first
 *      subtracts collateralReceived from the collateral reserve's virtualUnderlyingBalance (LL:474-480 ->
 *      ReserveLogic.sol:163-165, checked uint128: underflow reverts) and then the aToken burn transfers that much
 *      underlying out of the aToken (LL:483-491 -> tokenization/AToken.sol:80-97 safeTransfer). The repayment is
 *      flash-borrowed from the DEBT reserve (Pool.flashLoanSimple, the only funding the Aave sizer uses):
 *      FlashLoanLogic.sol:180-182 (-> AToken.sol:156-158) takes it
 *      from that reserve's virtual balance and underlying before the call, and LL:378-388 -> :546-552 adds it back to
 *      the virtual balance BEFORE the burn while the underlying only arrives after it (LL:445-449). So:
 *        distinct reserves:  collateralReceived <= virtualBalance and <= underlyingBalance
 *        the same reserve:   collateralReceived <= virtualBalance (- A + A) and <= underlyingBalance - A
 *      (A = actualDebtRepaid), else COLLATERAL_LIQUIDITY_SHORT. Checked after the dust rule, as in LL order.
 *      Receiving aTokens instead (receiveAToken = true, LL:390-399) needs no liquidity; it is not modelled here.
 * Balances are the pinned index-scaled balanceOf values. Not modelled (neither changes the amounts above): the 1-wei
 * scaled-balance cap on the fee transfer (LL:419-427) and the deficit/bad-debt burn (LL:327-388, :437-442).
 * Every limit a caller applies (flash capacity, profit) applies to what this RETURNS, never to the request.
 * p: { totalDebtBase, hf, debt: { unit, price, userDebt }, collateral: { unit, price, userBalance, bonus, protocolFeeBps } }
 * -> { closeFactorBps, maxLiquidatableDebt, debtBase, collateralBase, actualDebtRepaid, collateralReceived, protocolFee,
 *      collateralLimited, reverts: null | HEALTH_FACTOR_NOT_BELOW_THRESHOLD | SPECIFIED_CURRENCY_NOT_BORROWED |
 *      DIVISION_BY_ZERO | MUST_NOT_LEAVE_DUST | COLLATERAL_LIQUIDITY_SHORT }. A reverting call moves nothing: on
 *      MUST_NOT_LEAVE_DUST and COLLATERAL_LIQUIDITY_SHORT the amounts are step 3's (for diagnostics), on the other
 *      reverts 0n. Callers check `reverts` before using any amount.
 * p.collateral.liquidity (optional; absent = not bounded): { virtualBalance, underlyingBalance, sameReserve } of the
 *      collateral reserve at the pin — getVirtualUnderlyingBalance(asset), asset.balanceOf(aToken), debt reserve ==
 *      collateral reserve.
 */
export function aaveV38Executed(p, debtToCoverRequested) {
  const { debt, collateral } = p;
  if (typeof debtToCoverRequested !== "bigint" || debtToCoverRequested < 0n) fail("INVALID_BIGINT", "debtToCoverRequested must be a non-negative BigInt");
  const none = { actualDebtRepaid: 0n, collateralReceived: 0n, protocolFee: 0n, collateralLimited: false };
  if (debt.price <= 0n || collateral.price <= 0n || debt.unit <= 0n || collateral.unit <= 0n || collateral.bonus <= 0n) {
    return { closeFactorBps: AAVE_MAX_LIQUIDATION_CLOSE_FACTOR_BPS, maxLiquidatableDebt: 0n, debtBase: 0n, collateralBase: 0n, ...none, reverts: "DIVISION_BY_ZERO" };
  }
  // 1. LL:247-278
  const debtBase = ceilDiv(debt.userDebt * debt.price, debt.unit);
  const collateralBase = (collateral.userBalance * collateral.price) / collateral.unit;
  let closeFactorBps = AAVE_MAX_LIQUIDATION_CLOSE_FACTOR_BPS;
  let maxLiquidatableDebt = debt.userDebt;
  if (collateralBase >= AAVE_MIN_BASE_MAX_CLOSE_FACTOR_THRESHOLD && debtBase >= AAVE_MIN_BASE_MAX_CLOSE_FACTOR_THRESHOLD && p.hf > AAVE_CLOSE_FACTOR_HF_THRESHOLD) {
    closeFactorBps = AAVE_DEFAULT_LIQUIDATION_CLOSE_FACTOR_BPS;
    const halfTotal = percentMul(p.totalDebtBase, AAVE_DEFAULT_LIQUIDATION_CLOSE_FACTOR_BPS);
    if (debtBase > halfTotal) maxLiquidatableDebt = (halfTotal * debt.unit) / debt.price;
  }
  const cap = { closeFactorBps, maxLiquidatableDebt, debtBase, collateralBase };
  // 0. VL:281-284, VL:291
  if (p.hf >= HEALTH_FACTOR_LIQUIDATION_THRESHOLD) return { ...cap, ...none, reverts: "HEALTH_FACTOR_NOT_BELOW_THRESHOLD" };
  if (debt.userDebt === 0n) return { ...cap, ...none, reverts: "SPECIFIED_CURRENCY_NOT_BORROWED" };
  // 2. LL:280-282
  const requested = minBig(debtToCoverRequested, maxLiquidatableDebt);
  // 3. LL:599-623
  const baseCollateral = (debt.price * requested * collateral.unit) / (collateral.price * debt.unit);
  const maxCollateral = (baseCollateral * collateral.bonus) / BPS; // percentMulFloor
  const collateralLimited = maxCollateral > collateral.userBalance;
  let collateralAmount = maxCollateral;
  let actualDebtRepaid = requested;
  if (collateralLimited) {
    collateralAmount = collateral.userBalance;
    actualDebtRepaid = ceilDiv(((collateral.price * collateralAmount * debt.unit) / (debt.price * collateral.unit)) * BPS, collateral.bonus); // percentDivCeil
  }
  let protocolFee = 0n;
  if (collateral.protocolFeeBps !== 0n) {
    const bonusCollateral = collateralAmount - (collateralAmount * BPS) / collateral.bonus; // percentDivFloor
    protocolFee = ceilDiv(bonusCollateral * collateral.protocolFeeBps, BPS); // percentMulCeil
    collateralAmount -= protocolFee;
  }
  // 4. LL:303-325
  let reverts = null;
  if (actualDebtRepaid < debt.userDebt && collateralAmount + protocolFee < collateral.userBalance) {
    const leftDebtBase = ceilDiv((debt.userDebt - actualDebtRepaid) * debt.price, debt.unit);
    const leftCollBase = ((collateral.userBalance - collateralAmount - protocolFee) * collateral.price) / collateral.unit;
    reverts = leftDebtBase < AAVE_MIN_LEFTOVER_BASE || leftCollBase < AAVE_MIN_LEFTOVER_BASE ? "MUST_NOT_LEAVE_DUST" : null;
  }
  // 6. LL:469-492, ReserveLogic.sol:163-165, FlashLoanLogic.sol:180-182 (see above)
  const liq = collateral.liquidity;
  if (liq !== undefined && (typeof liq.virtualBalance !== "bigint" || typeof liq.underlyingBalance !== "bigint")) fail("INVALID_BIGINT", "collateral.liquidity balances must be BigInt");
  if (reverts === null && liq) {
    const underlying = liq.sameReserve ? liq.underlyingBalance - actualDebtRepaid : liq.underlyingBalance;
    if (collateralAmount > liq.virtualBalance || collateralAmount > underlying) reverts = "COLLATERAL_LIQUIDITY_SHORT";
  }
  // 5. LL:445-449 (on MUST_NOT_LEAVE_DUST the amounts are what step 3 computed before the require; nothing moves)
  return { ...cap, actualDebtRepaid, collateralReceived: collateralAmount, protocolFee, collateralLimited, reverts };
}

/** Smallest x in [lo, hi] with pred(x) true for a predicate that is false then true (hi + 1n if none). */
function firstTrue(lo, hi, pred) {
  if (lo > hi || !pred(hi)) return hi + 1n;
  let bad = lo - 1n;
  let good = hi;
  while (good - bad > 1n) {
    const mid = (bad + good) / 2n;
    if (pred(mid)) good = mid;
    else bad = mid;
  }
  return good;
}

/** Largest x in [lo, hi] with pred(x) true for a predicate that is true then false (lo - 1n if none). */
function lastTrue(lo, hi, pred) {
  if (lo > hi || !pred(lo)) return lo - 1n;
  let good = lo;
  let bad = hi + 1n;
  while (bad - good > 1n) {
    const mid = (good + bad) / 2n;
    if (pred(mid)) good = mid;
    else bad = mid;
  }
  return good;
}

/**
 * The structure of aaveV38Executed over requests 1..cap, found from its OUTPUTS by binary search (each predicate is
 * monotone in the request: maxCollateral and both leftovers are monotone, LL:599-603, :308-319):
 *   fullSeizureFrom  smallest request whose collateral received + protocol fee is the whole balance; from there no dust
 *                    check applies (LL:305), the repayment is the request until the balance binds, then the constant
 *                    percentDivCeil amount (LL:605-608) — so `cap` represents that constant region
 *   prefixTop        largest request below fullSeizureFrom and below the whole reserve debt that does not revert
 *                    (MUST_NOT_LEAVE_DUST: both leftovers fall as the request grows; COLLATERAL_LIQUIDITY_SHORT: the
 *                    collateral received and the repayment grow with it) AND whose actual repayment is <= `capacity`;
 *                    on that prefix the repayment IS the request
 *   userDebt         repaying the whole reserve debt skips the dust check (LL:304)
 * -> { maxLiquidatableDebt, fullSeizureFrom (or null), prefixTop (0n if none), requests: the distinct candidates }
 */
export function aaveV38StructuralRequests(p, capacity) {
  const ex = (r) => aaveV38Executed(p, r);
  const e0 = ex(0n);
  const maxLiq = e0.maxLiquidatableDebt;
  if (maxLiq === 0n || (e0.reverts !== null && e0.reverts !== "MUST_NOT_LEAVE_DUST")) return { maxLiquidatableDebt: maxLiq, fullSeizureFrom: null, prefixTop: 0n, requests: [] };
  const bal = p.collateral.userBalance;
  // full seizure is a property of step 3 alone (the dust rule never applies there, LL:305); the collateral liquidity
  // (step 6) is not part of it: a liquidity-short full seizure is still evaluated (and refused) at rFull and the cap
  const rFull = firstTrue(1n, maxLiq, (r) => {
    const e = ex(r);
    return (e.reverts === null || e.reverts === "COLLATERAL_LIQUIDITY_SHORT") && e.collateralReceived + e.protocolFee >= bal;
  });
  const top = minBig(minBig(rFull - 1n, p.debt.userDebt - 1n), maxLiq);
  const rDust = lastTrue(1n, top, (r) => ex(r).reverts !== "MUST_NOT_LEAVE_DUST");
  // on 1..rDust the repayment IS the request and the collateral received never falls: the liquidity bound (step 6)
  // and the capacity bound are both prefixes there
  const prefixTop = rDust >= 1n ? maxBig(lastTrue(1n, rDust, (r) => {
    const e = ex(r);
    return e.reverts === null && e.actualDebtRepaid <= capacity;
  }), 0n) : 0n;
  const requests = [];
  for (const r of [prefixTop, rFull <= maxLiq ? rFull : 0n, rFull <= maxLiq ? maxLiq : 0n, p.debt.userDebt <= maxLiq ? p.debt.userDebt : 0n]) {
    if (r >= 1n && !requests.includes(r)) requests.push(r);
  }
  return { maxLiquidatableDebt: maxLiq, fullSeizureFrom: rFull <= maxLiq ? rFull : null, prefixTop, requests };
}

/**
 * Aave max liquidatable debt for this reserve pair (close factor 50% or 100%). AAVE_V3_3 (default): 50% of this
 * reserve's debt. AAVE_V3_8: exactly aaveV38Executed's step 1 (LiquidationLogic.sol:247-278, feat/V3.8 @ aedc9dd4).
 */
export function aaveCloseFactor(p) {
  if (p.ruleset === AAVE_RULESET_V3_8) {
    const { closeFactorBps, maxLiquidatableDebt, debtBase, collateralBase } = aaveV38Executed(p, 0n);
    return { closeFactorBps, maxLiquidatableDebt, debtBase, collateralBase };
  }
  const debtBase = (p.debt.userDebt * p.debt.price) / p.debt.unit;
  const collBase = (p.collateral.userBalance * p.collateral.price) / p.collateral.unit;
  const half =
    debtBase >= AAVE_MIN_BASE_MAX_CLOSE_FACTOR_THRESHOLD &&
    collBase >= AAVE_MIN_BASE_MAX_CLOSE_FACTOR_THRESHOLD &&
    p.hf > AAVE_CLOSE_FACTOR_HF_THRESHOLD;
  const closeFactorBps = half ? AAVE_DEFAULT_LIQUIDATION_CLOSE_FACTOR_BPS : AAVE_MAX_LIQUIDATION_CLOSE_FACTOR_BPS;
  return {
    closeFactorBps,
    maxLiquidatableDebt: half ? percentMul(p.debt.userDebt, closeFactorBps) : p.debt.userDebt,
    debtBase,
    collateralBase: collBase,
  };
}

/**
 * Exact outcome of `liquidationCall(debtToCover)`, including the MUST_NOT_LEAVE_DUST check. AAVE_V3_3 (default): the
 * V3.3 half-up arithmetic below. AAVE_V3_8: aaveV38Executed (any revert sets dustRevert; `reverts` names it).
 * `debtToCover` in the result is the amount Aave actually pulls, which can be BELOW the request.
 */
export function aaveLiquidationOutcome(p, maxLiquidatableDebt, debtToCover) {
  const { debt, collateral } = p;
  const requested = minBig(debtToCover, maxLiquidatableDebt);
  if (p.ruleset === AAVE_RULESET_V3_8) {
    const e = aaveV38Executed(p, requested);
    return { debtToCover: e.actualDebtRepaid, collateralToLiquidator: e.collateralReceived, protocolFee: e.protocolFee, dustRevert: e.reverts !== null, reverts: e.reverts };
  }
  const baseCollateral = (debt.price * requested * collateral.unit) / (collateral.price * debt.unit);
  const maxCollateral = percentMul(baseCollateral, collateral.bonus);
  let collateralAmount;
  let debtAmount;
  if (maxCollateral > collateral.userBalance) {
    collateralAmount = collateral.userBalance;
    debtAmount = percentDiv((collateral.price * collateralAmount * debt.unit) / (debt.price * collateral.unit), collateral.bonus);
  } else {
    collateralAmount = maxCollateral;
    debtAmount = requested;
  }
  let protocolFee = 0n;
  if (collateral.protocolFeeBps !== 0n) {
    const bonusCollateral = collateralAmount - percentDiv(collateralAmount, collateral.bonus);
    protocolFee = percentMul(bonusCollateral, collateral.protocolFeeBps);
    collateralAmount -= protocolFee;
  }
  let dustRevert = false;
  if (debtAmount < debt.userDebt && collateralAmount + protocolFee < collateral.userBalance) {
    const leftDebtBase = ((debt.userDebt - debtAmount) * debt.price) / debt.unit;
    const leftCollBase = ((collateral.userBalance - collateralAmount - protocolFee) * collateral.price) / collateral.unit;
    dustRevert = leftDebtBase < AAVE_MIN_LEFTOVER_BASE || leftCollBase < AAVE_MIN_LEFTOVER_BASE;
  }
  return { debtToCover: debtAmount, collateralToLiquidator: collateralAmount, protocolFee, dustRevert };
}

/** Largest debtToCover <= x that does not revert MUST_NOT_LEAVE_DUST (0n if none). */
function dustSafeDebt(p, maxDebt, x) {
  if (!aaveLiquidationOutcome(p, maxDebt, x).dustRevert) return x;
  let lo = 0n;
  let hi = x;
  while (hi - lo > 1n) {
    const mid = (lo + hi) / 2n;
    if (aaveLiquidationOutcome(p, maxDebt, mid).dustRevert) hi = mid;
    else lo = mid;
  }
  return lo;
}

/**
 * Size an Aave V3.3 / Spark liquidation across every lender and return the strictly highest-net plan.
 * All profit figures are in debt-token units; `netProfitWei` is the same figure converted to wei.
 */
export function sizeEvmFlashloanLiquidation(input) {
  const p = parseAaveInput(input);
  const lenders = parseLenders(input.lenders);
  const pools = parsePools(input.pools);
  const debtUnitsPerEth = big(input.debtUnitsPerEth, "debtUnitsPerEth", { min: 1n });
  const gasUnits = big(input.gasUnits, "gasUnits", { min: 1n, max: 30_000_000n });
  const gasPriceWei = big(input.gasPriceWei, "gasPriceWei");
  const minNetProfitDebt = optBig(input.minNetProfitDebt, "minNetProfitDebt", 1n, { min: 1n });
  const minNetProfitWei = optBig(input.minNetProfitWei, "minNetProfitWei", 1n, { min: 1n });
  const grid = optBig(input.grid, "grid", 32n, { min: 2n, max: MAX_GRID });
  const splitChunks = optBig(input.splitChunks, "splitChunks", 32n, { min: 1n, max: MAX_SPLIT_CHUNKS });

  const cf = aaveCloseFactor(p);
  // optional exact `gasCostDebt` (debt units, already rounded UP by the caller from its own exact price ratio): a
  // caller whose debtUnitsPerEth would be a rounded integer passes the exact ceiling instead (absent: unchanged)
  const gasCostDebt = input.gasCostDebt === undefined ? gasCostInDebtUnits(gasUnits * gasPriceWei, debtUnitsPerEth) : big(input.gasCostDebt, "gasCostDebt");
  const swapCache = new Map();
  const swap = (amount) => {
    let q = swapCache.get(amount);
    if (q === undefined) {
      q = quoteSplitSwap(pools, amount, { chunks: splitChunks });
      swapCache.set(amount, q);
    }
    return q;
  };

  // AAVE_V3_8: every request in 1..cap is evaluated through aaveV38Executed as is (no pre-Aave shrink: the dust rule
  // is not monotone in the request once the whole balance is seized), and the lender's capacity bounds the amount Aave
  // actually pulls, never the request. Optional `seedDebtToCover` requests are tried for every lender.
  const v38 = p.ruleset === AAVE_RULESET_V3_8;
  const seeds = input.seedDebtToCover === undefined ? [] : arr(input.seedDebtToCover, "seedDebtToCover", { min: 0, max: 16 }).map((s, k) => big(s, `seedDebtToCover[${k}]`));
  // AAVE_V3_8: compareAaveChoices on the planner's own net (one fixed pair: both reserve indices 0)
  const choice = (r) => ({ net: r.net, actualDebtRepaid: r.outcome.debtToCover, request: r.x, debtIndex: 0, collateralIndex: 0 });
  const prefer = v38 ? (a, b) => compareAaveChoices(choice(b), choice(a)) < 0 : higherNetSmallerX;
  const evaluateFor = (lender) => (x) => {
    const safe = v38 ? x : dustSafeDebt(p, cf.maxLiquidatableDebt, x);
    if (safe === 0n) return null;
    const o = aaveLiquidationOutcome(p, cf.maxLiquidatableDebt, safe);
    if (o.dustRevert || o.debtToCover === 0n || o.debtToCover > lender.capacity) return null;
    const q = swap(o.collateralToLiquidator);
    const fee = flashFee(o.debtToCover, lender.feeBps);
    const net = q.amountOut - o.debtToCover - fee - gasCostDebt;
    // x is the requested debtToCover passed to liquidationCall; o.debtToCover is what Aave actually pulls.
    return { x: safe, net, outcome: o, swap: q, fee };
  };
  const searched = lenders.map((lender) => {
    if (!v38) {
      const xmax = minBig(cf.maxLiquidatableDebt, lender.capacity);
      return { lender, xmax, best: maximizeOverRange(xmax, evaluateFor(lender), grid) };
    }
    const xmax = lender.capacity === 0n ? 0n : cf.maxLiquidatableDebt;
    const structural = xmax === 0n ? [] : aaveV38StructuralRequests(p, lender.capacity).requests;
    return { lender, xmax, best: maximizeOverRange(xmax, evaluateFor(lender), grid, [...structural, ...seeds], prefer) };
  });
  // Cross-seed: every lender also tries every other lender's best size, so a cheaper lender with at least the
  // same capacity can never lose to a costlier one because of search granularity.
  for (const s1 of searched) {
    const ev = evaluateFor(s1.lender);
    for (const s2 of searched) {
      if (s2 === s1 || s2.best === null || s2.best.x > s1.xmax) continue;
      s1.best = better(s1.best, ev(s2.best.x), prefer);
    }
  }
  const perLender = [];
  for (const { lender, xmax, best } of searched) {
    if (best === null) {
      perLender.push({ lender: lender.id, feeBps: lender.feeBps, feasible: false, reason: xmax === 0n ? "NO_CAPACITY" : "DUST_ZONE" });
      continue;
    }
    // Round trip: replaying the emitted debtToCover must reproduce the same outcome and never hit the dust revert.
    const replay = aaveLiquidationOutcome(p, cf.maxLiquidatableDebt, best.x);
    if (
      replay.dustRevert ||
      replay.debtToCover > lender.capacity ||
      replay.debtToCover !== best.outcome.debtToCover ||
      replay.collateralToLiquidator !== best.outcome.collateralToLiquidator ||
      replay.protocolFee !== best.outcome.protocolFee
    ) {
      fail("ROUND_TRIP_MISMATCH", `Aave replay of debtToCover=${best.x} does not reproduce the planned outcome`);
    }
    perLender.push({
      lender: lender.id,
      order: lender.order,
      feeBps: lender.feeBps,
      feasible: true,
      borrowAmount: best.outcome.debtToCover,
      debtToCover: best.x,
      collateralSeized: best.outcome.collateralToLiquidator,
      protocolFee: best.outcome.protocolFee,
      swapOut: best.swap.amountOut,
      splits: best.swap.allocations,
      flashFee: best.fee,
      gasCostDebt,
      netProfitDebt: best.net,
    });
  }

  let winner = null;
  for (const c of perLender) {
    if (!c.feasible) continue;
    if (
      winner === null ||
      c.netProfitDebt > winner.netProfitDebt ||
      (c.netProfitDebt === winner.netProfitDebt &&
        (c.feeBps < winner.feeBps || (c.feeBps === winner.feeBps && c.order < winner.order)))
    ) {
      winner = c;
    }
  }
  const profitable =
    winner !== null &&
    winner.netProfitDebt >= minNetProfitDebt &&
    debtUnitsToWei(winner.netProfitDebt, debtUnitsPerEth) >= minNetProfitWei;
  const plan = profitable
    ? {
        ...winner,
        netProfitWei: debtUnitsToWei(winner.netProfitDebt, debtUnitsPerEth),
        gasUnits,
        minSwapOut: winner.borrowAmount + winner.flashFee + gasCostDebt + minNetProfitDebt,
      }
    : null;
  return {
    schema: SCHEMA,
    kind: "AAVE_V3_FLASHLOAN_LIQUIDATION",
    profitable,
    reason: profitable ? null : winner === null ? "NO_FEASIBLE_LENDER" : "BELOW_MIN_NET_PROFIT",
    closeFactorBps: cf.closeFactorBps,
    maxLiquidatableDebt: cf.maxLiquidatableDebt,
    plan,
    candidates: perLender,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
  };
}

// -----------------------------------------------------------------------------
// 2. Compound V3 (Comet) atomic absorb + buyCollateral + swap
// -----------------------------------------------------------------------------

/** Comet `quoteCollateral(asset, baseAmount)`, exact. */
export function cometQuoteCollateral(comet, asset, baseAmount) {
  const discountFactor = (comet.storeFrontPriceFactor * (COMET_FACTOR_SCALE - asset.liquidationFactor)) / COMET_FACTOR_SCALE;
  const assetPriceDiscounted = (asset.price * (COMET_FACTOR_SCALE - discountFactor)) / COMET_FACTOR_SCALE;
  if (assetPriceDiscounted === 0n) fail("INVALID_COMET_PRICE", `discounted price of ${asset.asset} is zero`);
  return (comet.basePrice * baseAmount * asset.scale) / assetPriceDiscounted / comet.baseScale;
}

function parseComet(raw) {
  const c = obj(raw, "comet");
  const assets = arr(c.assets, "comet.assets", { max: 24 }).map((a, i) => {
    const o = obj(a, `comet.assets[${i}]`);
    return {
      asset: str(o.asset, `comet.assets[${i}].asset`),
      price: big(o.price, `comet.assets[${i}].price`, { min: 1n }),
      scale: big(o.scale, `comet.assets[${i}].scale`, { min: 1n }),
      liquidationFactor: big(o.liquidationFactor, `comet.assets[${i}].liquidationFactor`, { max: COMET_FACTOR_SCALE }),
      collateralReserves: big(o.collateralReserves, `comet.assets[${i}].collateralReserves`),
      pools: parsePools(o.pools),
      gasUnits: optBig(o.gasUnits, `comet.assets[${i}].gasUnits`, 250_000n, { min: 1n }),
    };
  });
  return {
    address: str(c.address, "comet.address"),
    basePrice: big(c.basePrice, "comet.basePrice", { min: 1n }),
    baseScale: big(c.baseScale, "comet.baseScale", { min: 1n }),
    storeFrontPriceFactor: big(c.storeFrontPriceFactor, "comet.storeFrontPriceFactor", { max: COMET_FACTOR_SCALE }),
    reserves: (() => {
      if (typeof c.reserves !== "bigint") fail("INVALID_BIGINT", "comet.reserves must be a BigInt");
      return c.reserves;
    })(),
    targetReserves: big(c.targetReserves, "comet.targetReserves"),
    assets: (() => {
      const names = new Set();
      for (const a of assets) {
        if (names.has(a.asset)) fail("DUPLICATE_COMET_ASSET", `comet asset ${a.asset} listed twice`);
        names.add(a.asset);
      }
      return assets;
    })(),
  };
}

/**
 * Plan one atomic Comet sequence: absorb(absorber, accounts) -> flash borrow base -> buyCollateral per asset ->
 * split-swap collateral to base -> repay -> sweep. Profit is in base-token units.
 */
export function planCompoundV3AtomicAbsorbBuy(input) {
  const i = obj(input, "Compound V3 input");
  const comet = parseComet(i.comet);
  const lenders = parseLenders(i.lenders);
  const absorber = str(i.absorber, "absorber");
  const executor = str(i.executor, "executor");
  const baseUnitsPerEth = big(i.baseUnitsPerEth, "baseUnitsPerEth", { min: 1n });
  const gasPriceWei = big(i.gasPriceWei, "gasPriceWei");
  const absorbGasPerAccount = optBig(i.absorbGasPerAccount, "absorbGasPerAccount", 150_000n, { min: 1n });
  const baseGasUnits = optBig(i.baseGasUnits, "baseGasUnits", 120_000n);
  const minNetProfitBase = optBig(i.minNetProfitBase, "minNetProfitBase", 1n, { min: 1n });
  const minNetProfitWei = optBig(i.minNetProfitWei, "minNetProfitWei", 1n, { min: 1n });
  const grid = optBig(i.grid, "grid", 32n, { min: 2n, max: MAX_GRID });
  const splitChunks = optBig(i.splitChunks, "splitChunks", 32n, { min: 1n, max: MAX_SPLIT_CHUNKS });

  const byAsset = new Map(comet.assets.map((a) => [a.asset, a]));
  const accounts = [];
  const skipped = [];
  const absorbed = new Map();
  let absorbedDebtBase = 0n;
  let absorbedValueBase = 0n;
  const seenAccounts = new Set();
  for (const [k, rawB] of arr(i.borrowers, "borrowers", { max: 64 }).entries()) {
    const b = obj(rawB, `borrowers[${k}]`);
    const account = str(b.account, `borrowers[${k}].account`);
    if (seenAccounts.has(account.toLowerCase())) fail("DUPLICATE_BORROWER", `borrower ${account} listed twice`);
    seenAccounts.add(account.toLowerCase());
    if (b.isLiquidatable !== true) {
      skipped.push({ account, reason: "NOT_LIQUIDATABLE" });
      continue;
    }
    const debtBase = big(b.debtBase, `borrowers[${k}].debtBase`, { min: 1n });
    let deltaValue = 0n;
    for (const [assetName, amt] of Object.entries(obj(b.collateral, `borrowers[${k}].collateral`))) {
      const a = byAsset.get(assetName);
      if (!a) fail("UNKNOWN_COMET_ASSET", `borrower ${account} holds unlisted asset ${assetName}`);
      const amount = big(amt, `borrowers[${k}].collateral.${assetName}`);
      absorbed.set(assetName, (absorbed.get(assetName) ?? 0n) + amount);
      const value = (amount * a.price) / a.scale;
      deltaValue += (value * a.liquidationFactor) / COMET_FACTOR_SCALE;
    }
    // Comet divPrice: value (price units) -> base units.
    const deltaBalance = (deltaValue * comet.baseScale) / comet.basePrice;
    absorbedDebtBase += debtBase;
    absorbedValueBase += maxBig(debtBase, deltaBalance);
    accounts.push(account);
  }
  if (accounts.length === 0) {
    return { schema: SCHEMA, kind: "COMET_ABSORB_BUY", profitable: false, reason: "NO_LIQUIDATABLE_ACCOUNTS", plan: null, skipped, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE };
  }
  // Reserves = balance - totalSupply + totalBorrow; absorb removes `debt` of borrow and credits max(0, delta - debt).
  const reservesAfter = comet.reserves - absorbedValueBase;
  if (reservesAfter >= comet.targetReserves) {
    return { schema: SCHEMA, kind: "COMET_ABSORB_BUY", profitable: false, reason: "NOT_FOR_SALE", reservesAfter, plan: null, skipped, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE };
  }

  const absorbGas = absorbGasPerAccount * BigInt(accounts.length);
  const assetOrder = new Map(comet.assets.map((a, k) => [a.asset, k]));

  // Best single buyCollateral leg for asset `a` with at most `cap` base units and lender fee `feeBps`.
  const bestLeg = (a, cap, feeBps) => {
    const available = a.collateralReserves + (absorbed.get(a.asset) ?? 0n);
    if (available === 0n || cap === 0n) return null;
    // Largest base amount whose quote stays within available reserves (buyCollateral reverts InsufficientReserves).
    let hiBase = cap;
    if (cometQuoteCollateral(comet, a, hiBase) > available) {
      let lo = 0n;
      let hi = hiBase;
      while (hi - lo > 1n) {
        const mid = (lo + hi) / 2n;
        if (cometQuoteCollateral(comet, a, mid) > available) hi = mid;
        else lo = mid;
      }
      hiBase = lo;
    }
    const legGasCost = gasCostInDebtUnits(a.gasUnits * gasPriceWei, baseUnitsPerEth);
    const best = maximizeOverRange(
      hiBase,
      (x) => {
        const collateralOut = cometQuoteCollateral(comet, a, x);
        if (collateralOut === 0n) return null;
        const q = quoteSplitSwap(a.pools, collateralOut, { chunks: splitChunks });
        const fee = flashFee(x, feeBps);
        return { x, net: q.amountOut - x - fee - legGasCost, collateralOut, swap: q, fee };
      },
      grid,
    );
    return best === null || best.net <= 0n ? null : best;
  };

  const perLender = [];
  for (const lender of lenders) {
    // Rank assets by their stand-alone leg profit, then buy in that order. Each buyCollateral call reverts
    // NotForSale() once reserves reach targetReserves, and every buy adds its baseAmount to reserves.
    const ranked = [];
    for (const a of comet.assets) {
      const r = bestLeg(a, lender.capacity, lender.feeBps);
      if (r !== null) ranked.push({ a, net: r.net });
    }
    ranked.sort((u, v) => (u.net !== v.net ? (u.net > v.net ? -1 : 1) : assetOrder.get(u.a.asset) - assetOrder.get(v.a.asset)));
    let remaining = lender.capacity;
    let runningReserves = reservesAfter;
    const legs = [];
    const droppedLegs = [];
    let gasUnits = baseGasUnits + absorbGas;
    for (const { a } of ranked) {
      if (runningReserves >= comet.targetReserves) {
        droppedLegs.push({ asset: a.asset, reason: "NOT_FOR_SALE" });
        continue;
      }
      const best = bestLeg(a, remaining, lender.feeBps);
      if (best === null) {
        droppedLegs.push({ asset: a.asset, reason: remaining === 0n ? "NO_CAPACITY" : "NOT_PROFITABLE" });
        continue;
      }
      remaining -= best.x;
      gasUnits += a.gasUnits;
      legs.push({
        asset: a.asset,
        reservesBefore: runningReserves,
        baseAmount: best.x,
        minAmount: best.collateralOut,
        collateralOut: best.collateralOut,
        swapOut: best.swap.amountOut,
        splits: best.swap.allocations,
        flashFee: best.fee,
        netProfitBase: best.net,
      });
      runningReserves += best.x;
    }
    const borrow = legs.reduce((s, l) => s + l.baseAmount, 0n);
    const fee = flashFee(borrow, lender.feeBps);
    const swapOut = legs.reduce((s, l) => s + l.swapOut, 0n);
    const gasCostBase = gasCostInDebtUnits(gasUnits * gasPriceWei, baseUnitsPerEth);
    perLender.push({
      lender: lender.id,
      order: lender.order,
      feeBps: lender.feeBps,
      feasible: legs.length > 0,
      borrowAmount: borrow,
      flashFee: fee,
      swapOut,
      gasUnits,
      gasCostBase,
      netProfitBase: legs.length > 0 ? swapOut - borrow - fee - gasCostBase : 0n,
      reservesAfterBuys: runningReserves,
      legs,
      droppedLegs,
    });
  }

  let winner = null;
  for (const c of perLender) {
    if (!c.feasible) continue;
    if (
      winner === null ||
      c.netProfitBase > winner.netProfitBase ||
      (c.netProfitBase === winner.netProfitBase &&
        (c.feeBps < winner.feeBps || (c.feeBps === winner.feeBps && c.order < winner.order)))
    ) {
      winner = c;
    }
  }
  const profitable =
    winner !== null &&
    winner.netProfitBase >= minNetProfitBase &&
    debtUnitsToWei(winner.netProfitBase, baseUnitsPerEth) >= minNetProfitWei;
  let plan = null;
  if (profitable) {
    const steps = [{ op: "ABSORB", comet: comet.address, absorber, accounts: [...accounts] }];
    steps.push({ op: "FLASH_BORROW", lender: winner.lender, amount: winner.borrowAmount, feeBps: winner.feeBps });
    for (const leg of winner.legs) {
      steps.push({ op: "BUY_COLLATERAL", comet: comet.address, asset: leg.asset, minAmount: leg.minAmount, baseAmount: leg.baseAmount, recipient: executor });
      steps.push({ op: "SWAP", asset: leg.asset, amountIn: leg.collateralOut, splits: leg.splits });
    }
    const repay = winner.borrowAmount + winner.flashFee;
    steps.push({ op: "REPAY_FLASH", lender: winner.lender, amount: repay });
    steps.push({ op: "SWEEP", minBalanceAfterRepay: winner.gasCostBase + minNetProfitBase, to: executor });
    plan = {
      ...winner,
      accounts: [...accounts],
      reservesAfter,
      steps,
      netProfitWei: debtUnitsToWei(winner.netProfitBase, baseUnitsPerEth),
    };
  }
  return {
    schema: SCHEMA,
    kind: "COMET_ABSORB_BUY",
    profitable,
    reason: profitable ? null : winner === null ? "NO_PROFITABLE_LEG" : "BELOW_MIN_NET_PROFIT",
    absorbedDebtBase,
    reservesAfter,
    plan,
    candidates: perLender,
    skipped,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
  };
}

// -----------------------------------------------------------------------------
// 3. Sky Clipper Dutch-auction sniper
// -----------------------------------------------------------------------------

const rmul = (x, y) => (x * y) / RAY;

/** MakerDAO abaci `rpow` (exact, rounds half-up like the assembly implementation). */
export function rpow(x, n, b) {
  if (x === 0n) return n === 0n ? b : 0n;
  const half = b / 2n;
  let z = n % 2n === 0n ? b : x;
  let xx = x;
  for (let k = n / 2n; k > 0n; k /= 2n) {
    xx = (xx * xx + half) / b;
    if (k % 2n === 1n) z = (z * xx + half) / b;
  }
  return z;
}

/** Clipper abacus price at `dur` seconds after `tic`. */
export function clipperPrice(calc, top, dur) {
  if (calc.kind === "LinearDecrease") {
    if (dur >= calc.tau) return 0n;
    return rmul(top, ((calc.tau - dur) * RAY) / calc.tau);
  }
  if (calc.kind === "StairstepExponentialDecrease") {
    return rmul(top, rpow(calc.cut, dur / calc.step, RAY));
  }
  return fail("INVALID_ABACUS", "calc.kind must be LinearDecrease or StairstepExponentialDecrease");
}

/** Clipper.take slice/owe arithmetic for a requested amount `amt` at `price` (ray). owe is rad. */
export function clipperTake(auction, amt, price) {
  let slice = minBig(auction.lot, amt);
  let owe = slice * price;
  if (owe > auction.tab) {
    owe = auction.tab;
    slice = owe / price;
  } else if (owe < auction.tab && slice < auction.lot) {
    if (auction.tab - owe < auction.chost) {
      if (auction.tab <= auction.chost) return null; // Clipper/no-partial-purchase
      owe = auction.tab - auction.chost;
      slice = owe / price;
    }
  }
  if (slice === 0n) return null;
  return { slice, owe, oweWad: ceilDiv(owe, RAY) };
}

function parseCalc(raw) {
  const c = obj(raw, "calc");
  if (c.kind === "LinearDecrease") return { kind: c.kind, tau: big(c.tau, "calc.tau", { min: 1n }) };
  if (c.kind === "StairstepExponentialDecrease") {
    return { kind: c.kind, cut: big(c.cut, "calc.cut", { max: RAY }), step: big(c.step, "calc.step", { min: 1n }) };
  }
  return fail("INVALID_ABACUS", "calc.kind must be LinearDecrease or StairstepExponentialDecrease");
}

/**
 * Earliest block-aligned time t* at which the best take clears `minNetProfitWad`.
 * Profit = dexOut(slice) - ceil(owe/RAY) - flashFee - gasCost, all in DAI/USDS wad.
 * Price is non-increasing in t, so the best achievable profit is non-decreasing until the auction needs a reset;
 * the search is a binary search over blocks.
 */
export function planSkyDutchAuctionSnipe(input) {
  const i = obj(input, "Sky snipe input");
  const a = obj(i.auction, "auction");
  const auction = {
    id: big(a.id, "auction.id"),
    top: big(a.top, "auction.top", { min: 1n }),
    tic: big(a.tic, "auction.tic"),
    lot: big(a.lot, "auction.lot", { min: 1n }),
    tab: big(a.tab, "auction.tab", { min: 1n }),
    chost: optBig(a.chost, "auction.chost", 0n),
    tail: big(a.tail, "auction.tail", { min: 1n }),
    cusp: big(a.cusp, "auction.cusp", { max: RAY }),
  };
  const calc = parseCalc(i.calc);
  const pools = parsePools(i.pools);
  const lenders = parseLenders(i.lenders);
  const nowTs = big(i.nowTs, "nowTs");
  if (nowTs < auction.tic) fail("CLOCK_SKEW", "nowTs is before auction.tic");
  const currentBlock = big(i.currentBlock, "currentBlock");
  const blockTimeSecs = big(i.blockTimeSecs, "blockTimeSecs", { min: 1n, max: 3_600n });
  const gasCostWad = big(i.gasCostWad, "gasCostWad");
  const minNetProfitWad = optBig(i.minNetProfitWad, "minNetProfitWad", 1n, { min: 1n });
  const daiUnitsPerEth = optBig(i.daiUnitsPerEth, "daiUnitsPerEth", null, { min: 1n });
  const minNetProfitWei = optBig(i.minNetProfitWei, "minNetProfitWei", 1n, { min: 1n });
  const grid = optBig(i.grid, "grid", 32n, { min: 2n, max: MAX_GRID });
  const splitChunks = optBig(i.splitChunks, "splitChunks", 32n, { min: 1n, max: MAX_SPLIT_CHUNKS });

  const needsRedo = (t) => {
    const dur = t - auction.tic;
    const price = clipperPrice(calc, auction.top, dur);
    // A zero price is terminal too (covers cusp == 0 with a LinearDecrease that reaches zero).
    return price === 0n || dur > auction.tail || (price * RAY) / auction.top < auction.cusp;
  };
  const swapCache = new Map();
  const swap = (amount) => {
    let q = swapCache.get(amount);
    if (q === undefined) {
      q = quoteSplitSwap(pools, amount, { chunks: splitChunks });
      swapCache.set(amount, q);
    }
    return q;
  };
  const bestAt = (t) => {
    const price = clipperPrice(calc, auction.top, t - auction.tic);
    if (price === 0n) return null;
    let best = null;
    const tabWad = ceilDiv(auction.tab, RAY);
    for (const lender of lenders) {
      // Largest requested amt whose repay fits this lender: any amt when the whole tab fits, else
      // slice * price <= capacity * RAY.
      const bound = tabWad <= lender.capacity ? auction.lot : minBig(auction.lot, (lender.capacity * RAY) / price);
      const r = maximizeOverRange(
        bound,
        (amt) => {
          const tk = clipperTake(auction, amt, price);
          if (tk === null || tk.oweWad > lender.capacity) return null;
          const q = swap(tk.slice);
          const fee = flashFee(tk.oweWad, lender.feeBps);
          // `amt` is what Clipper.take receives; replaying it reproduces `tk` exactly.
          return { x: tk.slice, amt, net: q.amountOut - tk.oweWad - fee - gasCostWad, take: tk, swap: q, fee, lender, price };
        },
        grid,
      );
      if (r === null) continue;
      if (
        best === null ||
        r.net > best.net ||
        (r.net === best.net && (r.lender.feeBps < best.lender.feeBps || (r.lender.feeBps === best.lender.feeBps && r.lender.order < best.lender.order)))
      ) {
        best = r;
      }
    }
    return best;
  };

  const base = { schema: SCHEMA, kind: "SKY_CLIPPER_SNIPE", auctionId: auction.id, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE };
  if (needsRedo(nowTs)) return { ...base, ready: false, reason: "NEEDS_REDO", readyNow: false, plan: null };

  // Last block-aligned offset k with t = now + k*blockTime before the auction needs a reset.
  let lo = 0n;
  let hi = MAX_SNIPE_BLOCKS;
  if (!needsRedo(nowTs + hi * blockTimeSecs)) {
    // Auction would never need a reset in range: clamp the search to MAX_SNIPE_BLOCKS.
    lo = hi;
  } else {
    while (hi - lo > 1n) {
      const mid = (lo + hi) / 2n;
      if (needsRedo(nowTs + mid * blockTimeSecs)) hi = mid;
      else lo = mid;
    }
  }
  const kMax = lo;
  const ok = (k) => {
    const b = bestAt(nowTs + k * blockTimeSecs);
    if (b === null || b.net < minNetProfitWad) return null;
    if (daiUnitsPerEth !== null && debtUnitsToWei(b.net, daiUnitsPerEth) < minNetProfitWei) return null;
    return b;
  };
  if (ok(kMax) === null) {
    return { ...base, ready: false, reason: "NEVER_PROFITABLE_BEFORE_REDO", readyNow: false, lastBlockBeforeRedo: currentBlock + kMax, plan: null };
  }
  let kStar;
  if (ok(0n) !== null) {
    kStar = 0n;
  } else {
    let l = 0n;
    let h = kMax;
    while (h - l > 1n) {
      const mid = (l + h) / 2n;
      if (ok(mid) !== null) h = mid;
      else l = mid;
    }
    kStar = h;
  }
  const best = ok(kStar);
  const targetTs = nowTs + kStar * blockTimeSecs;
  const replay = clipperTake(auction, best.amt, best.price);
  if (replay === null || replay.slice !== best.take.slice || replay.owe !== best.take.owe || replay.oweWad !== best.take.oweWad) {
    fail("ROUND_TRIP_MISMATCH", "Clipper.take replay of takeAmt does not reproduce the planned slice/owe");
  }
  return {
    ...base,
    ready: true,
    reason: null,
    readyNow: kStar === 0n,
    waitSeconds: targetTs - nowTs,
    waitBlocks: kStar,
    targetBlock: currentBlock + kStar,
    targetTimestamp: targetTs,
    lastBlockBeforeRedo: currentBlock + kMax,
    plan: {
      lender: best.lender.id,
      feeBps: best.lender.feeBps,
      priceRay: best.price,
      optimalLot: best.take.slice,
      takeAmt: best.amt,
      takeMaxPriceRay: best.price,
      oweRad: best.take.owe,
      repayWad: best.take.oweWad,
      flashFee: best.fee,
      swapOut: best.swap.amountOut,
      splits: best.swap.allocations,
      gasCostWad,
      expectedNetProfitWad: best.net,
      expectedNetProfitWei: daiUnitsPerEth === null ? null : debtUnitsToWei(best.net, daiUnitsPerEth),
    },
  };
}

// -----------------------------------------------------------------------------
// 4. Knapsack-density cascade batcher & profit-share priority bid
// -----------------------------------------------------------------------------

/**
 * Rank independent candidates by netProfitWei / gasUnits (exact cross-multiplication) and greedily pack them.
 * Candidates sharing a `conflictKey` (same borrower / vault / auction) are never batched together.
 */
export function packCascadeBatch(input) {
  const i = obj(input, "batch input");
  const maxBatchGas = big(i.maxBatchGas, "maxBatchGas", { min: 1n, max: 60_000_000n });
  const maxBatchCountRaw = big(i.maxBatchCount, "maxBatchCount", { min: 1n, max: 256n });
  const mode = i.mode ?? "NONCE_SEQUENCE";
  if (mode !== "NONCE_SEQUENCE" && mode !== "BATCH_STEPS") fail("INVALID_MODE", "mode must be NONCE_SEQUENCE or BATCH_STEPS");
  const baseNonce = mode === "NONCE_SEQUENCE" ? big(i.baseNonce, "baseNonce") : null;
  const batchOverheadGas = optBig(i.batchOverheadGas, "batchOverheadGas", mode === "BATCH_STEPS" ? 30_000n : 0n);
  const seenIds = new Set();
  const cands = arr(i.candidates, "candidates", { min: 0 }).map((raw, k) => {
    const c = obj(raw, `candidates[${k}]`);
    const id = str(c.id, `candidates[${k}].id`);
    if (seenIds.has(id)) fail("DUPLICATE_CANDIDATE", `candidate ${id} listed twice`);
    seenIds.add(id);
    if (typeof c.netProfitWei !== "bigint") fail("INVALID_BIGINT", `candidates[${k}].netProfitWei must be a BigInt`);
    return {
      id,
      netProfitWei: c.netProfitWei,
      gasUnits: big(c.gasUnits, `candidates[${k}].gasUnits`, { min: 1n, max: 30_000_000n }),
      conflictKey: c.conflictKey === undefined ? id : str(c.conflictKey, `candidates[${k}].conflictKey`),
      plan: c.plan ?? null,
    };
  });
  const ranked = cands
    .filter((c) => c.netProfitWei > 0n)
    .sort((a, b) => {
      const l = a.netProfitWei * b.gasUnits;
      const r = b.netProfitWei * a.gasUnits;
      if (l !== r) return l > r ? -1 : 1;
      if (a.netProfitWei !== b.netProfitWei) return a.netProfitWei > b.netProfitWei ? -1 : 1;
      return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
    });
  const maxBatchCount = Number(maxBatchCountRaw);
  const picked = [];
  const skipped = cands.filter((c) => c.netProfitWei <= 0n).map((c) => ({ id: c.id, reason: "NON_POSITIVE_PROFIT" }));
  const usedKeys = new Set();
  let gas = batchOverheadGas;
  for (const c of ranked) {
    if (picked.length >= maxBatchCount) {
      skipped.push({ id: c.id, reason: "BATCH_COUNT_FULL" });
      continue;
    }
    if (usedKeys.has(c.conflictKey)) {
      skipped.push({ id: c.id, reason: "CONFLICT_KEY" });
      continue;
    }
    if (gas + c.gasUnits > maxBatchGas) {
      skipped.push({ id: c.id, reason: "BATCH_GAS_FULL" });
      continue;
    }
    gas += c.gasUnits;
    usedKeys.add(c.conflictKey);
    picked.push(c);
  }
  const totalNetProfitWei = picked.reduce((s, c) => s + c.netProfitWei, 0n);
  const entries = picked.map((c, k) => ({
    id: c.id,
    netProfitWei: c.netProfitWei,
    gasUnits: c.gasUnits,
    ...(mode === "NONCE_SEQUENCE" ? { nonce: baseNonce + BigInt(k) } : { stepIndex: k }),
    plan: c.plan,
  }));
  return {
    schema: SCHEMA,
    kind: "CASCADE_BATCH",
    mode,
    count: entries.length,
    totalGasUnits: entries.length === 0 ? 0n : gas,
    totalNetProfitWei,
    entries,
    skipped,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
  };
}

/**
 * Profit-share priority bid:
 *   bid = min(maxTxCostCapWei - baseGasCostWei, maxPriorityCapWei, floor(netProfitWei * bidShareBps / 10000),
 *             revertBudgetRemainingWei - baseGasCostWei, netProfitWei - minNetProfitWei)
 * `netProfitWei` is profit after base gas. `baseGasCostWei = gasUnits * (baseFeeWei + baseFeeHeadroomWei)`.
 * No fixed per-gas ceiling: the bid is limited only by the caps above.
 */
export function computeKeeperPriorityBid(input) {
  const i = obj(input, "priority bid input");
  const netProfitWei = (() => {
    if (typeof i.netProfitWei !== "bigint") fail("INVALID_BIGINT", "netProfitWei must be a BigInt");
    return i.netProfitWei;
  })();
  const gasUnits = big(i.gasUnits, "gasUnits", { min: 1n, max: 30_000_000n });
  const baseFeeWei = big(i.baseFeeWei, "baseFeeWei");
  const headroom = optBig(i.baseFeeHeadroomWei, "baseFeeHeadroomWei", baseFeeWei / 8n);
  const bidShareBps = big(i.bidShareBps, "bidShareBps", { max: BPS });
  const minNetProfitWei = big(i.minNetProfitWei, "minNetProfitWei", { min: 1n });
  const maxTxCostCapWei = optBig(i.maxTxCostCapWei, "maxTxCostCapWei", DEFAULT_MAX_TX_COST_CAP_WEI, { min: 1n, max: DEFAULT_MAX_TX_COST_CAP_WEI });
  const maxPriorityCapWei = optBig(i.maxPriorityCapWei, "maxPriorityCapWei", DEFAULT_MAX_TX_COST_CAP_WEI);
  const revertBudget = optBig(i.revertBudgetRemainingWei, "revertBudgetRemainingWei", maxTxCostCapWei);

  const maxFeePerGasBase = baseFeeWei + headroom;
  const baseGasCostWei = gasUnits * maxFeePerGasBase;
  const refuse = (reason) => ({
    schema: SCHEMA,
    kind: "PRIORITY_BID",
    shouldSend: false,
    reason,
    priorityBidWei: 0n,
    maxPriorityFeePerGasWei: 0n,
    maxFeePerGasWei: 0n,
    baseGasCostWei,
    netAfterBidWei: netProfitWei,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
  });
  if (netProfitWei < minNetProfitWei) return refuse("BELOW_MIN_NET_PROFIT");
  if (baseGasCostWei > maxTxCostCapWei) return refuse("BASE_GAS_EXCEEDS_TX_COST_CAP");
  if (baseGasCostWei > revertBudget) return refuse("REVERT_BUDGET_EXHAUSTED");

  const share = (netProfitWei * bidShareBps) / BPS;
  let bid = minBig(maxTxCostCapWei - baseGasCostWei, maxPriorityCapWei);
  bid = minBig(bid, share);
  bid = minBig(bid, revertBudget - baseGasCostWei);
  bid = minBig(bid, netProfitWei - minNetProfitWei);
  const tipPerGas = bid / gasUnits;
  const priorityBidWei = tipPerGas * gasUnits;
  const maxFeePerGasWei = maxFeePerGasBase + tipPerGas;
  const worstCase = gasUnits * maxFeePerGasWei;
  if (worstCase > maxTxCostCapWei) return refuse("TX_COST_CAP");
  const netAfterBidWei = netProfitWei - priorityBidWei;
  if (netAfterBidWei < minNetProfitWei) return refuse("BELOW_MIN_NET_PROFIT");
  return {
    schema: SCHEMA,
    kind: "PRIORITY_BID",
    shouldSend: true,
    reason: null,
    priorityBidWei,
    maxPriorityFeePerGasWei: tipPerGas,
    maxFeePerGasWei,
    baseGasCostWei,
    worstCaseTxCostWei: worstCase,
    shareCapWei: share,
    netAfterBidWei,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
  };
}
