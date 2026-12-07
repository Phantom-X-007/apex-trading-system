/**
 * APEX Wave 58 PR-B8 (Lane B) — univ4_fluid_bot live plans: every live path goes through
 * ApexAtomicFlashExecutorV3 (atomic, minProfit > 0, revert-on-loss):
 *   Uniswap V4 flash accounting  -> executeUniV4Unlock(poolManager, abi.encode(Step[]), profitToken, minProfit)
 *   Fluid DEX / Fluid vault legs -> executeFlashSteps(kind, provider, loanToken, amount, Step[], ...) or executeBatchSteps
 * The scanners size and rank opportunities; the exact on-chain route is an owner-verified template carried by the
 * opportunity itself (`execution`) or keyed by opportunityId in UNIV4_FLUID_EXECUTION_ROUTES_JSON. A candidate whose
 * hook-safety gate failed (dynamic hook fee > 50 bp, unsafe hook flags) never reaches the signer. RedStone Atom OEV
 * bids stay with the mev_bot/v3 solver (no live path here).
 *
 * W68 hook rule (positive, fail closed). A plan is forwarded only when all of these hold:
 *   1. every V4 hop of the candidate states its hook in exactly one way (hopHookAddress) and that hook is the zero
 *      address or on the allow-list of the chain the plan executes on (UNIV4_FLUID_HOOK_ALLOWLIST_<chainId>);
 *   2. every built step that can reach a V4 pool decodes to a PoolKey (routeV4PoolKeys), and each key's hook passes
 *      the same per-chain check;
 *   3. the pools the route touches are exactly the pools the gates evaluated: the same set of PoolIds, and every gate
 *      entry matches the routed key of its id on hook and fee (duplicates cannot overwrite each other).
 * Hook fee cap: beforeSwap + afterSwap fees per hop, summed over the V4 hops of a leg (hopCapFeePpm); a hookless static
 * pool's own LP fee is its price, not a hook fee.
 */

import {
  STEP_TUPLE, V3_SELECTORS, abiDecode, bindV3Route, buildStepsFromTemplate, parseRouteTable, usdMicroToWei,
} from "../keepers_evm/executor_v3_encoder.mjs";
import { KEEPER_DYNAMIC_PRIORITY_CEILING_GWEI, functionSelector, keccak256Hex, parseUrlList } from "../keepers_evm/evm_live_signer.mjs";

const lc = (s) => String(s ?? "").toLowerCase();
export const UNIV4_FLUID_LIVE_PATHS = Object.freeze(new Set(["UNIV4_UNLOCK", "FLASH_STEPS", "BATCH_STEPS"]));

const ZERO_HOOK = `0x${"0".repeat(40)}`;
const ADDRESS_RE = /^0x[0-9a-fA-F]{40}$/;
const CHAIN_ID_RE = /^[1-9]\d{0,15}$/;
const fail = (code, message) => Object.assign(new Error(message), { code });

/**
 * Chains this bot may execute on while armed: no separate L1 data fee is charged on top of execution gas there
 * (Ethereum, Sepolia, HyperEVM, Avalanche C-Chain: the "L1" rows of the shared signer's fee-model table in PR #742).
 * Every other chain is refused with L2_L1_DATA_FEE_UNACCOUNTED until the shared signer prices that fee itself.
 */
export const NO_L1_DATA_FEE_CHAIN_IDS = Object.freeze(new Set([1, 999, 43114, 11155111]));

/** A chain id as a positive safe integer, or null: a number or canonical decimal string only (never true, [1], "0x1"). */
export function strictChainId(raw) {
  const n = typeof raw === "number" ? raw : typeof raw === "string" && CHAIN_ID_RE.test(raw) ? Number(raw) : NaN;
  return Number.isSafeInteger(n) && n > 0 ? n : null;
}

/** Why a plan on `chainId` may not be forwarded while armed (a reason code), or null when it may. */
export function executionChainProblem(chainId) {
  if (typeof chainId !== "number" || strictChainId(chainId) === null) return "CHAIN_ID_INVALID";
  return NO_L1_DATA_FEE_CHAIN_IDS.has(chainId) ? null : "L2_L1_DATA_FEE_UNACCOUNTED";
}

function parseAddressList(raw, what, { allowZero = false } = {}) {
  const out = new Set();
  for (const part of String(raw ?? "").split(",")) {
    const addr = part.trim().toLowerCase();
    if (!addr) continue;
    if (!ADDRESS_RE.test(addr) || (!allowZero && addr === ZERO_HOOK)) throw new RangeError(`${what} has an invalid address`);
    out.add(addr);
  }
  return out;
}

/** One chain's allow-list: comma-separated V4 hook contracts the owner has reviewed on that chain (lower-cased Set). */
export const parseHookAllowlist = (raw) => parseAddressList(raw, "UNIV4_FLUID_HOOK_ALLOWLIST_<chainId>");

/**
 * `<prefix>_<chainId>` address lists as Map(chainId -> Set). There is no chain-agnostic list and no fallback from one
 * chain to another: the same address can hold different code on each chain.
 */
export function parseChainAddressLists(env = {}, prefix = "UNIV4_FLUID_HOOK_ALLOWLIST") {
  const out = new Map();
  for (const [name, raw] of Object.entries(env ?? {})) {
    if (!name.startsWith(`${prefix}_`)) continue;
    const chainId = strictChainId(name.slice(prefix.length + 1));
    if (chainId === null) throw new RangeError(`${prefix}_<chainId> has an invalid chain id`);
    out.set(chainId, parseAddressList(raw, `${prefix}_${chainId}`));
  }
  return out;
}

const hookAllowed = (hook, allowlist) => hook === ZERO_HOOK || Boolean(allowlist?.has(hook));

// ---------------------------------------------------------------------------------------------------------------
// V4 PoolKey / PoolId (v4-core types/PoolKey.sol, types/PoolId.sol: PoolId = keccak256(abi.encode(poolKey)))
// ---------------------------------------------------------------------------------------------------------------
const DYNAMIC_FEE_FLAG = 0x800000n; // LPFeeLibrary.DYNAMIC_FEE_FLAG: the only fee above MAX_LP_FEE a PoolKey may carry
const MAX_LP_FEE = 1_000_000n; // LPFeeLibrary.MAX_LP_FEE
const word = (n) => BigInt.asUintN(256, n).toString(16).padStart(64, "0");

function strictInt(v, what) {
  if (typeof v === "bigint") return v;
  if (typeof v === "number" && Number.isSafeInteger(v)) return BigInt(v);
  if (typeof v === "string" && /^-?\d{1,9}$/.test(v)) return BigInt(v);
  throw fail("POOL_KEY_INVALID", `${what} is not an integer`);
}

/** A canonical PoolKey with its PoolId; refuses anything PoolManager.initialize would not accept. */
export function v4PoolKey({ currency0, currency1, fee, tickSpacing, hooks } = {}) {
  const c0 = lc(currency0);
  const c1 = lc(currency1);
  const h = lc(hooks);
  if (![currency0, currency1, hooks].every((a) => typeof a === "string" && ADDRESS_RE.test(a)) || BigInt(c0) >= BigInt(c1)) {
    throw fail("POOL_KEY_INVALID", "PoolKey needs ordered currency0 < currency1 and a hooks address");
  }
  const f = strictInt(fee, "PoolKey.fee");
  const ts = strictInt(tickSpacing, "PoolKey.tickSpacing");
  if (f < 0n || (f > MAX_LP_FEE && f !== DYNAMIC_FEE_FLAG) || ts < 1n || ts > 32_767n) throw fail("POOL_KEY_INVALID", "PoolKey fee or tickSpacing out of range");
  const id = keccak256Hex(Buffer.from(c0.slice(2).padStart(64, "0") + c1.slice(2).padStart(64, "0") + word(f) + word(ts) + h.slice(2).padStart(64, "0"), "hex"));
  return { currency0: c0, currency1: c1, fee: f, tickSpacing: ts, hooks: h, id };
}

/**
 * The one place a hop's hook is read. Every supported location is looked at; undefined, null and "" say nothing, the
 * zero address says "no hook". Locations that disagree, a value that is not an address, and a hop that says nothing
 * at all are refused: silence never proves a hookless pool.
 */
export function hopHookAddress(hop) {
  const stated = new Set();
  for (const v of [hop?.hookAddress, hop?.hooks, hop?.poolKey?.hooks, hop?.poolKey?.hookAddress]) {
    if (v === undefined || v === null || v === "") continue;
    if (typeof v !== "string" || !ADDRESS_RE.test(v)) throw fail("HOOK_FIELD_INVALID", "hop names its hook in a form that is not an address");
    stated.add(v.toLowerCase());
  }
  if (stated.size === 0) throw fail("HOOK_UNPROVEN", "V4 hop does not state its hook (the zero address states a hookless pool)");
  if (stated.size > 1) throw fail("HOOK_FIELD_CONFLICT", "hop names different hooks in different fields");
  return [...stated][0];
}

/** What the gates know about one V4 hop: { hook, id, fee }. `id` is null when the hop cannot be tied to one pool. */
export function hopV4Pool(hop) {
  const hook = hopHookAddress(hop);
  const pk = hop?.poolKey ?? {};
  const full = ["currency0", "currency1", "fee", "tickSpacing"].every((k) => pk[k] !== undefined && pk[k] !== null);
  const key = full ? v4PoolKey({ ...pk, hooks: hook }) : null;
  const rawId = hop?.onChainPoolId ?? hop?.poolId;
  const statedId = typeof rawId === "string" && /^0x[0-9a-fA-F]{64}$/.test(rawId) ? rawId.toLowerCase() : null;
  if (key && statedId && key.id !== statedId) throw fail("POOL_KEY_ID_MISMATCH", "hop PoolKey does not hash to the hop's pool id");
  const fees = [pk.fee, hop?.poolKeyFee].filter((f) => f !== undefined && f !== null).map((f) => strictInt(f, "PoolKey.fee"));
  if (fees.length === 2 && fees[0] !== fees[1]) throw fail("POOL_KEY_FEE_CONFLICT", "hop states two different PoolKey fees");
  return { hook, id: key?.id ?? statedId, fee: key?.fee ?? fees[0] ?? null };
}

const LP_FEE_OVERRIDE_REMOVED = 0xbfffffn; // LPFeeLibrary.REMOVE_OVERRIDE_MASK (strips OVERRIDE_FEE_FLAG 0x400000)
const MAX_UINT24 = 0xffffffn;
const BPS_100PCT = 10_000n;
// the neighbour fee the Fluid scanner prices when a spread row states none (fluid_dex_scanner: neighborFeePpm ?? 500n)
export const FLUID_SCANNER_DEFAULT_NEIGHBOR_FEE_PPM = 500n;
const feeFail = (message) => Object.assign(new RangeError(message), { code: "HOOK_FEE_INVALID_OR_POOL_PAUSED" });

/** A fee field as an integer: bigint, safe-integer number or decimal string only (never "0x..", 1.5, true, [1]). */
export function strictFeeInt(v) {
  if (typeof v === "bigint") return v;
  if (typeof v === "number" && Number.isSafeInteger(v)) return BigInt(v);
  if (typeof v === "string" && /^-?\d{1,15}$/.test(v.trim())) return BigInt(v.trim());
  throw feeFail("hop fee field is not an integer");
}
const stated = (values) => values.filter((v) => v !== undefined && v !== null);
const maxOf = (xs) => (xs.length === 0 ? null : xs.reduce((a, b) => (a > b ? a : b)));
// a raw uint24 beforeSwap return value (ppm, as read from chain): range first, then the override flag is stripped
function chainLpFeePpm(v) {
  const raw = strictFeeInt(v);
  if (raw < 0n || raw > MAX_UINT24) throw feeFail("hop hook fee is outside uint24");
  const fee = raw & LP_FEE_OVERRIDE_REMOVED;
  if (fee >= MAX_LP_FEE) throw feeFail("hop hook fee is malformed or 100% (paused pool)");
  return fee;
}
// a fee in basis points: below 100%, converted to ppm; never masked (the mask is for raw uint24 chain values only)
function bpsFeePpm(v) {
  const bps = strictFeeInt(v);
  if (bps < 0n || bps >= BPS_100PCT) throw feeFail("hop hook fee in bps is negative or 100% or more");
  return bps * 100n;
}
// a plain ppm fee below 100% (an afterSwap hook fee or a priced neighbour fee): no flag bits, never masked
function plainFeePpm(v) {
  const ppm = strictFeeInt(v);
  if (ppm < 0n || ppm >= MAX_LP_FEE) throw feeFail("hop fee in ppm is negative or 100% or more");
  return ppm;
}

/**
 * The beforeSwap (LP fee override) fee a hop declares, in ppm, or null. Every location is read (the hop, its PoolKey,
 * a Fluid spread's neighbour fields) and the highest wins. A ppm value is a raw uint24 read the way LPFeeLibrary reads
 * a beforeSwap return value (range checked, then the override flag stripped); a bps value is range checked and never
 * masked. Anything that is not an integer, or is 100% or more, throws HOOK_FEE_INVALID_OR_POOL_PAUSED.
 */
export function hopBeforeSwapFeePpm(hop) {
  return maxOf([
    ...stated([hop?.beforeSwapFeePpm, hop?.poolKey?.beforeSwapFeePpm, hop?.neighborBeforeSwapFeePpm]).map(chainLpFeePpm),
    ...stated([hop?.beforeSwapFeeBps, hop?.poolKey?.beforeSwapFeeBps, hop?.neighborBeforeSwapFeeBps]).map(bpsFeePpm),
  ]);
}

/** The afterSwap hook fee a hop declares (charged on top of the LP fee, as the scanner prices it), in ppm, or null. */
export function hopAfterSwapFeePpm(hop) {
  return maxOf([
    ...stated([hop?.afterSwapFeePpm, hop?.poolKey?.afterSwapFeePpm, hop?.neighborAfterSwapFeePpm]).map(plainFeePpm),
    ...stated([hop?.afterSwapFeeBps, hop?.poolKey?.afterSwapFeeBps, hop?.neighborAfterSwapFeeBps]).map(bpsFeePpm),
  ]);
}

/**
 * The hook swap fee a hop declares, in ppm, or null when it declares none: its beforeSwap fee plus its afterSwap fee
 * (the scanner charges both, univ4_scanner detectDynamicFeeHookRegime). A total of 100% or more throws.
 */
export function hopHookFeePpm(hop) {
  const before = hopBeforeSwapFeePpm(hop);
  const after = hopAfterSwapFeePpm(hop);
  if (before === null && after === null) return null;
  const total = (before ?? 0n) + (after ?? 0n);
  if (total >= MAX_LP_FEE) throw feeFail("hop hook fees add up to 100% or more");
  return total;
}

/**
 * The fee one V4 hop is held to under the hook fee cap, in ppm, from the pool the gate tied the hop to (`pool` from
 * hopV4Pool). Fail closed:
 *   - every fee field must be an integer below 100% (HOOK_FEE_INVALID_OR_POOL_PAUSED);
 *   - the pool's PoolKey fee must be known (a whole PoolKey, or a bytes32 id plus `poolKeyFee`; the route check later
 *     proves it, because the PoolId hashes the fee): null / unknown is refused (V4_POOL_FEE_UNKNOWN);
 *   - a dynamic-fee pool (PoolKey.fee == 0x800000) must state the LP fee it charges (beforeSwapFeePpm / Bps, or the
 *     neighbour fee the scanner priced, neighborFeePpm): otherwise DYNAMIC_FEE_UNRESOLVED. Its whole LP fee is set by
 *     the hook, so all of it is held to the cap;
 *   - on a static pool the neighbour fee the scanner priced may not be below the pool's own LP fee
 *     (NEIGHBOR_FEE_BELOW_POOL_FEE); a hookless static pool's LP fee is its price, not a hook fee, and is not held to
 *     the cap; on a hooked static pool only the part the scanner priced above the LP fee is.
 * The result is the larger of the stated hook fees (beforeSwap + afterSwap) and the hook part of the priced fee.
 */
export function hopCapFeePpm(hop, pool) {
  const hookFee = hopHookFeePpm(hop); // a malformed or 100% fee is reported first: it is the more specific problem
  if (typeof pool?.fee !== "bigint") throw fail("V4_POOL_FEE_UNKNOWN", "V4 hop does not carry a known PoolKey fee");
  const dynamic = pool.fee === DYNAMIC_FEE_FLAG;
  const rawNeighbor = hop?.neighborFeePpm ?? (hop?.spreadNeighbor === true && !dynamic ? FLUID_SCANNER_DEFAULT_NEIGHBOR_FEE_PPM : null);
  const n = rawNeighbor === null ? null : plainFeePpm(rawNeighbor);
  let pricedHookPart = 0n;
  if (dynamic) {
    if (hopBeforeSwapFeePpm(hop) === null && n === null) throw fail("DYNAMIC_FEE_UNRESOLVED", "dynamic-fee V4 pool states no fee it charges");
    pricedHookPart = n ?? 0n;
  } else if (n !== null) {
    if (n < pool.fee) throw fail("NEIGHBOR_FEE_BELOW_POOL_FEE", "the scanner priced the neighbour below the pool's own LP fee");
    if (pool.hook !== ZERO_HOOK) pricedHookPart = n - pool.fee;
  }
  const own = hookFee ?? 0n;
  return own > pricedHookPart ? own : pricedHookPart;
}

/**
 * The V4 hops a feed row touches: its `univ4` hops, and a Fluid spread's V4 neighbour pool (`neighborPoolKey`). The
 * neighbour carries every fee field the row states for it (the fee the scanner priced, `neighborFeePpm`, and any
 * beforeSwap / afterSwap hook fee on the row or on the key), so the gate's fee cap judges the same numbers the scanner
 * used.
 */
export function candidateV4Hops(row) {
  const hops = (Array.isArray(row?.hops) ? row.hops : []).filter((h) => lc(h?.venue || "univ4").trim() === "univ4");
  const fluidSpread = row?.fluidPoolId !== undefined || row?.neighborVenue !== undefined || row?.neighborPriceWad !== undefined;
  if (fluidSpread && lc(row.neighborVenue || "univ4").trim() === "univ4") {
    hops.push({
      poolKey: row.neighborPoolKey,
      poolKeyFee: row.neighborPoolKeyFee,
      onChainPoolId: row.neighborPoolId,
      hookAddress: row.neighborHookAddress,
      neighborFeePpm: row.neighborFeePpm,
      beforeSwapFeePpm: row.beforeSwapFeePpm,
      beforeSwapFeeBps: row.beforeSwapFeeBps,
      neighborBeforeSwapFeePpm: row.neighborBeforeSwapFeePpm,
      neighborBeforeSwapFeeBps: row.neighborBeforeSwapFeeBps,
      afterSwapFeePpm: row.afterSwapFeePpm,
      afterSwapFeeBps: row.afterSwapFeeBps,
      neighborAfterSwapFeePpm: row.neighborAfterSwapFeePpm,
      neighborAfterSwapFeeBps: row.neighborAfterSwapFeeBps,
      spreadNeighbor: true, // a row with no neighborFeePpm is priced at the scanner's default (hopCapFeePpm)
    });
  }
  return hops;
}

// ---------------------------------------------------------------------------------------------------------------
// Route layer: decode the PoolKey of every built step that can reach a V4 pool
// ---------------------------------------------------------------------------------------------------------------
const KEY = "(address,address,uint24,int24,address)";
// Every IPoolManager function that takes a PoolKey (v4-core src/interfaces/IPoolManager.sol + IProtocolFees.sol).
// The PoolKey is static and always the first argument, so it is the first five words after the selector.
export const POOL_MANAGER_KEY_FUNCTIONS = Object.freeze([
  `initialize(${KEY},uint160)`,
  `modifyLiquidity(${KEY},(int24,int24,int256,bytes32),bytes)`,
  `swap(${KEY},(bool,int256,uint160),bytes)`,
  `donate(${KEY},uint256,uint256,bytes)`,
  `updateDynamicLPFee(${KEY},uint24)`,
  `setProtocolFee(${KEY},uint24)`,
]);
// IPoolManager accounting calls that name no pool; every other PoolManager selector is refused as undecodable.
export const POOL_MANAGER_KEYLESS_FUNCTIONS = Object.freeze([
  "sync(address)", "take(address,address,uint256)", "settle()", "settleFor(address)", "clear(address,uint256)",
  "mint(address,uint256,uint256)", "burn(address,uint256,uint256)",
]);
// Entry points of Uniswap's V4-capable routers (universal-router IUniversalRouter / UniversalRouter, v4-periphery
// IPositionManager) and PoolManager.unlock: their payload is a command stream this bot does not decode. Also refused:
// v4-periphery Multicall_v4.multicall(bytes[]) (0xac9650d8, wraps any PositionManager call, modifyLiquidities
// included), PoolInitializer_v4.initializePool(PoolKey,uint160) (0xf7020405, creates a pool with any hook) and the
// 4-argument signed-execution forms executeSigned(bytes,bytes[],bytes,uint256) (0x57be37b3) and
// executeSigned(bytes,bytes[],uint256,bytes) (0x419003c3) next to the 8-argument UniversalRouter one, and every
// Multicall3 entry point (aggregate, aggregate3, aggregate3Value, tryAggregate, tryBlockAndAggregate,
// blockAndAggregate): a `raw` route step can call Multicall3, which would forward any wrapped router call unread.
// Refused wherever they are sent, at the route lint and on the bound plan.
export const V4_ROUTER_ENTRY_FUNCTIONS = Object.freeze([
  "execute(bytes,bytes[],uint256)", "execute(bytes,bytes[])",
  "executeSigned(bytes,bytes[],bytes32,bytes32,bool,bytes32,bytes,uint256)", "executeSigned(bytes,bytes[],bytes,uint256)",
  "executeSigned(bytes,bytes[],uint256,bytes)",
  "modifyLiquidities(bytes,uint256)", "modifyLiquiditiesWithoutUnlock(bytes,bytes[])", "unlock(bytes)",
  "multicall(bytes[])", `initializePool(${KEY},uint160)`,
  "aggregate((address,bytes)[])", "aggregate3((address,bool,bytes)[])", "aggregate3Value((address,bool,uint256,bytes)[])",
  "tryAggregate(bool,(address,bytes)[])", "tryBlockAndAggregate(bool,(address,bytes)[])", "blockAndAggregate((address,bytes)[])",
]);
const KEY_SELECTORS = new Set(POOL_MANAGER_KEY_FUNCTIONS.map(functionSelector));
const KEYLESS_SELECTORS = new Set(POOL_MANAGER_KEYLESS_FUNCTIONS.map(functionSelector));
const ROUTER_SELECTORS = new Set(V4_ROUTER_ENTRY_FUNCTIONS.map(functionSelector));

const V3_ENTRY = Object.freeze({
  [V3_SELECTORS.executeUniV4Unlock]: (args) => abiDecode([`${STEP_TUPLE}[]`], abiDecode(["address", "bytes", "address", "uint256"], args)[1])[0],
  [V3_SELECTORS.executeFlashSteps]: (args) => abiDecode(["uint8", "address", "address", "uint256", `${STEP_TUPLE}[]`, "address", "uint256"], args)[4],
  [V3_SELECTORS.executeBatchSteps]: (args) => abiDecode([`${STEP_TUPLE}[]`, "address", "uint256"], args)[0],
});

/**
 * Binder check on the exact calldata a plan will send (after binding, before the signer): decode the executor entry
 * point and every step, and refuse any step whose call is a refused router / PositionManager entry point. Throws
 * PLAN_CALL_UNDECODABLE when the calldata is not one of this bot's three V3 entry points.
 */
export function assertBoundPlanCalls(plan) {
  const data = typeof plan?.data === "string" ? plan.data.toLowerCase() : "";
  const decode = /^0x[0-9a-f]{8}/.test(data) ? V3_ENTRY[data.slice(0, 10)] : undefined;
  if (typeof decode !== "function") throw fail("PLAN_CALL_UNDECODABLE", "plan calldata is not a V3 executor entry point this bot sends");
  let steps;
  try {
    steps = decode(`0x${data.slice(10)}`);
  } catch {
    throw fail("PLAN_CALL_UNDECODABLE", "plan calldata does not decode as V3 steps");
  }
  for (const step of steps) {
    const callData = lc(step?.[6]);
    if (ROUTER_SELECTORS.has(callData.slice(0, 10))) throw fail("V4_CALL_REFUSED", "bound plan calls a refused V4 router / PositionManager entry point");
  }
  return steps.length;
}

/**
 * PoolKeys of every step of `route` that can reach a V4 pool, read from the built steps (the exact calldata the
 * executor runs, so a `v4Swap` template and a `raw` step are judged the same way). A step whose target is a V4
 * contract (a PoolManager the route names, or an owner-declared V4 contract in `v4Contracts`) must decode; so must
 * any step using a PoolManager PoolKey selector, wherever it is sent. Router entry points are refused. A step to any
 * other target with any other selector is not a V4 call and is left alone.
 */
export function routeV4PoolKeys(route, { executor, v4Contracts = new Set() } = {}) {
  const templates = Array.isArray(route?.steps) ? route.steps : [];
  const managers = new Set([route?.poolManager, ...templates.map((t) => (String(t?.kind).startsWith("v4") ? t?.poolManager : null))]
    .filter((a) => typeof a === "string").map(lc));
  const keys = [];
  for (const step of buildStepsFromTemplate(templates, { executor })) {
    const sel = step.callData.slice(0, 10);
    const v4Target = managers.has(step.target) || v4Contracts.has(step.target);
    if (KEY_SELECTORS.has(sel)) {
      const w = step.callData.slice(10, 10 + 64 * 5).match(/.{64}/g) ?? [];
      const clean = w.length === 5 && [0, 1, 4].every((i) => /^0{24}/.test(w[i])) && /^0{58}/.test(w[2]);
      // the executor writes the live amount into the calldata at patchOffset: it must not land on the PoolKey words
      const keyPatched = step.patchOffset !== 0n && step.patchOffset < 4n + 32n * 5n;
      if (!clean || keyPatched) throw fail("V4_CALL_UNDECODABLE", "PoolManager call does not carry a well-formed, fixed PoolKey");
      keys.push(v4PoolKey({
        currency0: `0x${w[0].slice(24)}`, currency1: `0x${w[1].slice(24)}`, fee: BigInt(`0x${w[2]}`),
        tickSpacing: BigInt.asIntN(256, BigInt(`0x${w[3]}`)), hooks: `0x${w[4].slice(24)}`,
      }));
    } else if (ROUTER_SELECTORS.has(sel) || (v4Target && !KEYLESS_SELECTORS.has(sel))) {
      throw fail("V4_CALL_UNDECODABLE", "route calls a V4 router or PoolManager function whose pools cannot be decoded");
    }
  }
  return keys;
}

/**
 * Hook check plus pool binding for one route. `gatePools` is what the gates evaluated ([{ id, hook, fee }], one entry
 * per V4 hop, so a pool used twice appears twice); the route's decoded pools must be exactly that set, so the gates
 * cannot have judged pool A while the calldata uses B. The routed keys are indexed by PoolId (the id hashes the hook
 * and fee, so one id is one key) and EVERY gate entry must match the routed key of its id on hook and fee: two hops on
 * the same pool that disagree cannot hide one claim behind the other.
 */
export function assertRouteV4Pools(route, { executor, hookAllowlist = new Set(), gatePools, v4Contracts } = {}) {
  const keys = routeV4PoolKeys(route, { executor, v4Contracts });
  for (const key of keys) {
    if (!hookAllowed(key.hooks, hookAllowlist)) throw fail("HOOK_NOT_ALLOWLISTED", "route reaches a V4 hook that is not on this chain's UNIV4_FLUID_HOOK_ALLOWLIST_<chainId>");
  }
  if (!Array.isArray(gatePools) || gatePools.some((p) => !p?.id)) throw fail("V4_POOL_UNBOUND", "a V4 hop of the candidate cannot be tied to one pool (it needs a PoolKey or a bytes32 pool id)");
  // Every gated pool carries the PoolKey fee the gate judged; it must be the fee in the routed key (whose PoolId
  // hashes that fee), so a hop identified by its id alone cannot hide which fee tier or dynamic flag it uses.
  if (gatePools.some((p) => typeof p.fee !== "bigint")) throw fail("V4_POOL_FEE_UNKNOWN", "a V4 hop of the candidate does not carry a known PoolKey fee");
  const routedById = new Map(keys.map((k) => [k.id, k]));
  const gatedIds = new Set(gatePools.map((p) => p.id));
  const sameIds = gatedIds.size === routedById.size && [...routedById.keys()].every((id) => gatedIds.has(id));
  const everyEntryMatches = gatePools.every((p) => {
    const k = routedById.get(p.id);
    return Boolean(k) && p.hook === k.hooks && p.fee === k.fee;
  });
  if (!sameIds || !everyEntryMatches) throw fail("ROUTE_POOL_MISMATCH", "the V4 pools in the route are not the pools the gates evaluated");
  return keys;
}

/**
 * W68 dynamic bid: the per-chain fee-cap rows this bot ships on top of the shared signer defaults. maxFeeGwei caps the
 * BASE-FEE part of maxFeePerGas only (maxFeeCapsBaseOnly below); the tip rides on top. maxPriorityGwei is keepers_evm's
 * Ethereum dynamic ceiling (KEEPER_DYNAMIC_PRIORITY_CEILING_GWEI[1], 500 gwei), a ceiling and never the bid. The signer
 * defaults (2 gwei max fee, 0.5 gwei tip off Ethereum) refused every HyperEVM plan BASE_FEE_ABOVE_CAP at the measured
 * 4.17 gwei base fee.
 *   999   HyperEVM: 20 gwei base-fee cap (about 4.8x the measured 4.17 gwei; 2x headroom is 8.34 gwei)
 *   43114 Avalanche C-Chain: 25 gwei base-fee cap (the pre-Etna MINIMUM base fee; Etna lowered the minimum, so this is
 *         headroom over today's base fee, not a bound every base fee fits under: above it a plan is refused
 *         BASE_FEE_ABOVE_CAP, discovery included)
 * maxGasLimit and maxTxCostEth are NOT raised (signer defaults: 8,000,000 gas and 0.01 native per transaction), so the
 * per-transaction cost cap, the minimum net profit, the rolling revert budget and the breaker still bound every spend.
 * UNIV4_FLUID_MAX_FEE_GWEI_<id> / UNIV4_FLUID_MAX_PRIORITY_GWEI_<id> still override any row.
 */
export const UNIV4_FLUID_FEE_CAP_ROWS = Object.freeze({
  999: Object.freeze({ maxFeeGwei: "20", maxPriorityGwei: KEEPER_DYNAMIC_PRIORITY_CEILING_GWEI[1] }),
  43114: Object.freeze({ maxFeeGwei: "25", maxPriorityGwei: KEEPER_DYNAMIC_PRIORITY_CEILING_GWEI[1] }),
});
export const UNIV4_FLUID_GAS_ASSETS = Object.freeze({ 999: "HYPE", 43114: "AVAX" });

/**
 * The live spec. W68 dynamic bid: the same bid spec keepers_evm ships (keeper_runner.mjs keeperDynamicBidSpec):
 * base-fee-only fee caps, keepers' dynamic priority ceiling (500 gwei on Ethereum, 50 on Base) unless the owner sets
 * UNIV4_FLUID_MAX_PRIORITY_GWEI_<id>, and the bid as UNIV4_FLUID_PRIORITY_BID_BPS of the simulated net, sized by the
 * signer's computePriorityBid. keeperDynamicBidSpec itself wraps keepers' own KEEPER_* spec (its caps read
 * KEEPER_ETH_* variables), so it cannot take this bot's spec; its two-line capDefaults rule is restated here against
 * the same exported ceiling table, not copied from the runner.
 */
export function univ4FluidLiveSpec(env = {}) {
  return {
    botId: "univ4_fluid_bot",
    prefix: "UNIV4_FLUID",
    armedKey: "UNIV4_FLUID_LIVE_ARMED",
    defaultChainIds: [1],
    fallbackRpcUrls: () => parseUrlList(env.UNIV4_FLUID_RPC_URLS || env.UNIV4_FLUID_RPC_URL),
    requiresV3: () => true,
    // the native gas asset each fee-cap row is paid in (status reporting only; every cap is in that chain's native wei)
    gasAsset: (cid) => UNIV4_FLUID_GAS_ASSETS[cid] ?? "ETH",
    maxFeeCapsBaseOnly: true,
    capDefaults: (cid) => {
      const row = Object.hasOwn(UNIV4_FLUID_FEE_CAP_ROWS, cid) ? UNIV4_FLUID_FEE_CAP_ROWS[cid] : null;
      if (row) return { ...row };
      const ceiling = Object.hasOwn(KEEPER_DYNAMIC_PRIORITY_CEILING_GWEI, cid) ? KEEPER_DYNAMIC_PRIORITY_CEILING_GWEI[cid] : null;
      return ceiling ? { maxPriorityGwei: ceiling } : {};
    },
  };
}

export function loadUniv4FluidRoutes(env) {
  return parseRouteTable(env.UNIV4_FLUID_EXECUTION_ROUTES_JSON, "UNIV4_FLUID_EXECUTION_ROUTES_JSON");
}

const resolveNativeUsd = (nativeUsdMicro, chainId) => (typeof nativeUsdMicro === "function" ? nativeUsdMicro(chainId) : nativeUsdMicro);

/**
 * V3 plans for this cycle's executable UniV4 / Fluid candidates. `feedById` maps opportunityId -> the input
 * opportunity (for its `execution` block); `gateById` maps opportunityId -> the hook / OEV gate evaluation (required:
 * a candidate no gate evaluated is refused); `hookAllowlists` / `v4Contracts` are Map(chainId -> Set);
 * `floorUsdMicrosOf(candidate)` is the candidate's own engine floor, carried on the plan as `floorUsdMicros`.
 */
export function buildUniv4FluidLivePlans({
  candidates = [], feedById = new Map(), routes = new Map(), executorByChain, gateById = new Map(), nativeUsdMicro = null,
  hookAllowlists = new Map(), v4Contracts = new Map(), floorUsdMicrosOf = () => null,
}) {
  const plans = [];
  const skipped = [];
  for (const cand of candidates) {
    const oppId = cand?.opportunityId;
    if (!oppId) continue; // OEV auctions (auctionId only) are not executed here
    const id = `univ4_fluid:${oppId}`;
    const gate = gateById.get(oppId);
    if (gate?.hookSafetyPassed !== true) {
      skipped.push({ id, reason: gate ? "HOOK_SAFETY_FAILED" : "HOOK_GATE_MISSING" });
      continue;
    }
    const feedRow = feedById.get(oppId);
    const route = feedRow?.execution ?? routes.get(lc(oppId));
    if (!route) {
      skipped.push({ id, reason: "NO_EXECUTION_ROUTE" });
      continue;
    }
    try {
      if (!UNIV4_FLUID_LIVE_PATHS.has(String(route.path))) throw new Error(`path ${String(route.path).slice(0, 24)} is not UNIV4_UNLOCK, FLASH_STEPS or BATCH_STEPS`);
      const routeChainId = strictChainId(route.chainId);
      const refused = executionChainProblem(routeChainId);
      if (refused) throw fail(refused, "armed execution is limited to chains with no separate L1 data fee");
      const executor = executorByChain.get(routeChainId);
      if (!executor) throw new Error(`no V3 executor on chain ${routeChainId}`);
      assertRouteV4Pools(route, { executor, hookAllowlist: hookAllowlists.get(routeChainId), gatePools: gate.v4Pools, v4Contracts: v4Contracts.get(routeChainId) });
      const chainNativeUsd = resolveNativeUsd(nativeUsdMicro, routeChainId);
      const { chainId, binding, expectedProfitWei } = bindV3Route({ ...route, chainId: routeChainId }, { executor, nativeUsdMicro: chainNativeUsd });
      assertBoundPlanCalls(binding);
      const scannerUsd = typeof cand.grossProfitUsdMicros === "bigint"
        ? cand.grossProfitUsdMicros
        : typeof cand.rawNetProfitUsdMicros === "bigint" ? cand.rawNetProfitUsdMicros : null;
      plans.push({
        id, source: cand.venue ?? (route.path === "UNIV4_UNLOCK" ? "univ4" : "fluid"), chainId, kind: "V3", to: executor, data: binding.data, value: 0n, v3: binding,
        expectedProfitWei: expectedProfitWei ?? (scannerUsd !== null ? usdMicroToWei(scannerUsd, chainNativeUsd) : null),
        floorUsdMicros: floorUsdMicrosOf(cand),
        // W69: a row priced at a block (the live feed's attested pin) is never simulated or signed below it: a signer
        // endpoint whose head lags is HEAD_BEHIND_PLAN and the signer fails over (as keepers #774)
        ...(typeof feedRow?.blockNumber === "bigint" && feedRow.blockNumber > 0n ? { minBlockNumber: feedRow.blockNumber } : {}),
      });
    } catch (err) {
      skipped.push({ id, reason: `${err?.code || "ROUTE_INVALID"}: ${String(err?.message ?? "").slice(0, 120)}` });
    }
  }
  return { plans, skipped };
}
