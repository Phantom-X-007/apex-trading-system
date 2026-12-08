/**
 * W69 (Lane B): live inputs for the standalone multi-hop flash-arb planner (planKeeperBackrunMultihopOverdrive).
 *
 * Before: main() handed runKeeperCycle `backrunMultihop: null`, so the planner never ran outside tests. This module
 * builds its `src` from the cycle's own Ethereum scan: ONE Multicall3 batch pinned to (and attested against) the scan
 * block, over the owner's registry of Uniswap V3 pools (KEEPER_BACKRUN_MULTIHOP_POOLS_FILE).
 *
 * State per cycle:  scan OPEN(block n, hash h, baseFee b)  -> batch READ at h (attested) -> src PRICED(n, h)
 *                   scan FAILED / head refused (staleReason) / not attesting / no baseFee / batch failed or not
 *                   attested -> the source throws (a refused head costs 0 pool reads): the runner records
 *                   backrun_multihop_error and forwards nothing from this planner (fail closed).
 * Invariants:
 *   - every pool, lender balance and the base fee come from the scan block; src.pricedAtBlock / pricedAtBlockHash are
 *     that block's number and hash (#774 scan price trust: the armed boundary proves the pair canonical);
 *   - a V3 pool is modelled as ONE segment: the tick-spacing-aligned interval holding the current tick, at the pool's
 *     active liquidity(). No initialized tick lies strictly inside it, so the model is exact inside and the engine fails
 *     closed (exhausted) beyond it: capacity can be understated, never price;
 *   - the executor step for a pool is uniV3ExactInputSingle(router, tokenIn, tokenOut, fee): the router picks the pool
 *     by (token0, token1, fee), so the pool read on chain must state exactly the registry's tokens and fee, else it is
 *     dropped (POOL_TOKEN_MISMATCH / POOL_FEE_MISMATCH). V2, Curve and Fluid pools are refused (no matching live read
 *     or step here);
 *   - the only anchor is the chain's wrapped native token (1 token = 1e18 wei, exact): no USD price is assumed;
 *   - whale backrun targets are never supplied (no mempool feed exists; the signer could not submit the bundle anyway).
 * Failure modes: one malformed / paused / mismatched pool or lender is dropped on its own with a reason
 * (src.liveInputs.rejected); a whole-batch failure, a failed scan or a missing base fee throws.
 */
import fs from "node:fs";

import { tickToSqrtPriceX96 } from "../univ4_fluid_bot/flashloan_optimal_sizer.mjs";
import { WAD, decodeAddressAt, decodeUint256At, encodeCall, errText, padAddress } from "./evm_rpc.mjs";
import { LiveSignerError, isValidAddress as isChecksummedAddress } from "./evm_live_signer.mjs";
import { NATIVE, WRAPPED_NATIVE_BY_CHAIN, ownDispatch } from "./executor_v3_encoder.mjs";

export const MULTIHOP_POOLS_FILE_ENV = "KEEPER_BACKRUN_MULTIHOP_POOLS_FILE";
export const MULTIHOP_POOLS_FILE_MAX_BYTES = 256 * 1024;
export const MULTIHOP_MAX_POOLS = 48;
export const MULTIHOP_MAX_LENDERS = 8;
/** Uniswap V3 pool + ERC-20 view selectors read in the one batch (each checked against keccak256 in the tests). */
export const MULTIHOP_SELECTORS = Object.freeze({
  slot0: "0x3850c7bd", liquidity: "0x1a686502", tickSpacing: "0xd0c93a7c", token0: "0x0dfe1681", token1: "0xd21220a7", fee: "0xddca3f43",
  balanceOf: "0x70a08231",
});
const POOL_READS = ["slot0", "liquidity", "tickSpacing", "token0", "token1", "fee"];
const V3_MIN_TICK = -887_272n;
const V3_MAX_TICK = 887_272n;
const LENDER_FLASH_KINDS = new Set(["BALANCER", "MORPHO", "AAVE"]);

const bad = (msg) => {
  throw new LiveSignerError("CONFIG_INVALID", `${MULTIHOP_POOLS_FILE_ENV}: ${msg}`);
};
const lc = (a) => String(a).toLowerCase();
const addr = (v, what) => (isChecksummedAddress(v) ? lc(v) : bad(`${what} must be a non-zero address (all one case or EIP-55)`));
const intIn = (v, what, min, max) => (Number.isSafeInteger(v) && v >= min && v <= max ? v : bad(`${what} must be an integer in [${min}, ${max}]`));
const sym = (v, what) => (typeof v === "string" && /^[A-Za-z][A-Za-z0-9._-]{0,31}$/.test(v) ? v : bad(`${what} must be a token symbol`));
/** Round 2 (#776-class): every object of the registry is a plain JSON object holding only its listed keys. */
const ROOT_KEYS = Object.freeze(["chainId", "anchor", "tokens", "pools", "lenders", "maxHops"]);
const TOKEN_KEYS = Object.freeze(["address", "decimals"]);
const POOL_KEYS = Object.freeze(["id", "kind", "token0", "token1", "feePpm", "router", "routerVersion"]);
const LENDER_KEYS = Object.freeze(["name", "flashKind", "provider", "feeBps", "liquidityHolder"]);
/** "01": SwapRouter (0xE592…1564, exactInputSingle with a deadline, amountIn at byte 164); "02": SwapRouter02 (byte 132). */
const ROUTER_VERSIONS = new Set(["01", "02"]);
const isPlainObject = (v) => v !== null && typeof v === "object" && !Array.isArray(v) && Object.getPrototypeOf(v) === Object.prototype;
function plain(v, what, allowed = null) {
  if (!isPlainObject(v)) bad(`${what} must be a plain JSON object`);
  const extra = allowed ? Object.keys(v).filter((k) => !allowed.includes(k)) : [];
  if (extra.length) bad(`${what}: unsupported key(s) ${extra.slice(0, 3).map((k) => JSON.stringify(String(k).slice(0, 40))).join(", ")} (allowed: ${allowed.join(", ")})`);
  return v;
}

/**
 * Validate the owner's registry (parsed JSON). Pure; throws CONFIG_INVALID. Shape (no other key anywhere):
 *   { chainId: 1, anchor: "WETH", tokens: { SYM: { address, decimals } }, maxHops?: 2..4,
 *     pools: [{ id: <pool address>, kind: "v3", token0: SYM, token1: SYM, feePpm, router, routerVersion?: "01" | "02" }],
 *     lenders: [{ name (unique), flashKind: BALANCER|MORPHO|AAVE, provider, feeBps, liquidityHolder? }] }
 * Round 2 P1-2: the anchor is exactly the chain's canonical wrapped native token (WRAPPED_NATIVE_BY_CHAIN), never the
 * NATIVE sentinel (the executor refuses loanToken == NATIVE); lender names are unique (the live plan builder binds the
 * engine's chosen lender BY NAME: a duplicate sized against one lender would encode another's flash kind and provider);
 * a pool's routerVersion is carried into its step (a SwapRouter v1 encoded as SwapRouter02 is a wrong selector and
 * amountIn offset).
 */
export function parseMultihopPoolRegistry(raw) {
  plain(raw, "the registry", ROOT_KEYS);
  const chainId = intIn(raw.chainId, "chainId", 1, 1); // the keeper's only L1 scan is Ethereum (rollups stay shadow-only)
  plain(raw.tokens, "tokens");
  const tokens = {};
  const bySymbol = new Map();
  for (const [s, t] of Object.entries(raw.tokens)) {
    sym(s, "tokens key");
    plain(t, `tokens.${s}`, TOKEN_KEYS);
    const entry = { address: addr(t.address, `tokens.${s}.address`), decimals: intIn(t.decimals, `tokens.${s}.decimals`, 0, 36) };
    if (entry.address === NATIVE) bad(`tokens.${s}.address is the NATIVE sentinel, not an ERC-20`);
    if ([...bySymbol.values()].some((x) => x.address === entry.address)) bad(`tokens.${s}: address listed twice`);
    bySymbol.set(s, entry);
    tokens[s] = entry;
  }
  const anchor = sym(raw.anchor, "anchor");
  const anchorToken = bySymbol.get(anchor) ?? bad(`anchor ${anchor} is not in tokens`);
  const wrapped = ownDispatch(WRAPPED_NATIVE_BY_CHAIN, chainId);
  if (typeof wrapped !== "string" || anchorToken.address !== lc(wrapped) || anchorToken.decimals !== 18) {
    bad("anchor must be the chain's canonical wrapped native token (18 decimals, never NATIVE): no USD price is assumed");
  }
  if (!Array.isArray(raw.pools) || raw.pools.length === 0 || raw.pools.length > MULTIHOP_MAX_POOLS) bad(`pools must be a non-empty array of at most ${MULTIHOP_MAX_POOLS}`);
  const seen = new Set();
  const pools = raw.pools.map((p, i) => {
    plain(p, `pools[${i}]`, POOL_KEYS);
    if (p.kind !== "v3") bad(`pools[${i}].kind must be "v3" (V2 / Curve / Fluid have no live read + matching step here)`);
    const id = addr(p.id, `pools[${i}].id`);
    if (seen.has(id)) bad(`pools[${i}]: pool listed twice`);
    seen.add(id);
    const [t0, t1] = [sym(p.token0, `pools[${i}].token0`), sym(p.token1, `pools[${i}].token1`)];
    if (!bySymbol.has(t0) || !bySymbol.has(t1) || t0 === t1) bad(`pools[${i}]: token0 / token1 must be two different registry tokens`);
    if (BigInt(bySymbol.get(t0).address) >= BigInt(bySymbol.get(t1).address)) bad(`pools[${i}]: token0 must sort below token1 (Uniswap order)`);
    if (p.routerVersion !== undefined && !ROUTER_VERSIONS.has(p.routerVersion)) bad(`pools[${i}].routerVersion must be "01" (SwapRouter) or "02" (SwapRouter02)`);
    return {
      id, token0: t0, token1: t1, feePpm: intIn(p.feePpm, `pools[${i}].feePpm`, 1, 999_999), router: addr(p.router, `pools[${i}].router`),
      ...(p.routerVersion === undefined ? {} : { routerVersion: p.routerVersion }),
    };
  });
  if (!Array.isArray(raw.lenders) || raw.lenders.length === 0 || raw.lenders.length > MULTIHOP_MAX_LENDERS) bad(`lenders must be a non-empty array of at most ${MULTIHOP_MAX_LENDERS}`);
  const names = new Set();
  const lenders = raw.lenders.map((l, i) => {
    plain(l, `lenders[${i}]`, LENDER_KEYS);
    const name = sym(l.name, `lenders[${i}].name`);
    if (names.has(name)) bad(`lenders[${i}].name ${name} is listed twice (the live plan binds its lender by name)`);
    names.add(name);
    const flashKind = LENDER_FLASH_KINDS.has(l.flashKind) ? l.flashKind : bad(`lenders[${i}].flashKind must be BALANCER, MORPHO or AAVE`);
    const provider = addr(l.provider, `lenders[${i}].provider`);
    return {
      name, flashKind, provider, feeBps: intIn(l.feeBps, `lenders[${i}].feeBps`, 0, 100),
      liquidityHolder: l.liquidityHolder === undefined ? provider : addr(l.liquidityHolder, `lenders[${i}].liquidityHolder`),
    };
  });
  const maxHops = raw.maxHops === undefined ? 3 : intIn(raw.maxHops, "maxHops", 2, 4);
  return Object.freeze({ chainId, anchor, tokens, pools, lenders, maxHops });
}

/** Read and validate the registry file named by KEEPER_BACKRUN_MULTIHOP_POOLS_FILE (regular file, no symlink, bounded). */
export function readMultihopPoolRegistryFile(file, fsImpl = fs) {
  let raw;
  try {
    const st = fsImpl.lstatSync(file);
    if (st.isSymbolicLink()) bad("must not be a symlink");
    if (!st.isFile()) bad("must be a regular file");
    if (st.size > MULTIHOP_POOLS_FILE_MAX_BYTES) bad(`is over ${MULTIHOP_POOLS_FILE_MAX_BYTES} bytes`);
    raw = JSON.parse(fsImpl.readFileSync(file, "utf8"));
  } catch (err) {
    if (err instanceof LiveSignerError) throw err;
    bad(`is unreadable or not JSON: ${errText(err, 80)}`);
  }
  return parseMultihopPoolRegistry(raw);
}

const int24Of = (hex, word) => {
  const v = decodeUint256At(hex, word);
  return v >= 1n << 255n ? v - (1n << 256n) : v;
};

/** One pool's six reads -> the engine's single-segment v3 record, or a reason it is dropped. */
function v3PoolFromReads(p, r, tokens) {
  if (r.some((x) => !x?.success)) return { reason: "POOL_READ_FAILED" };
  if (lc(decodeAddressAt(r[3].returnData, 0)) !== tokens[p.token0].address || lc(decodeAddressAt(r[4].returnData, 0)) !== tokens[p.token1].address) {
    return { reason: "POOL_TOKEN_MISMATCH" };
  }
  if (decodeUint256At(r[5].returnData, 0) !== BigInt(p.feePpm)) return { reason: "POOL_FEE_MISMATCH" };
  const sqrtPriceX96 = decodeUint256At(r[0].returnData, 0);
  const tick = int24Of(r[0].returnData, 1);
  const liquidity = decodeUint256At(r[1].returnData, 0);
  const spacing = int24Of(r[2].returnData, 0);
  if (spacing <= 0n || tick < V3_MIN_TICK || tick > V3_MAX_TICK || sqrtPriceX96 === 0n) return { reason: "POOL_STATE_INVALID" };
  if (liquidity === 0n) return { reason: "POOL_NO_ACTIVE_LIQUIDITY" };
  const lowerTick = tick - (((tick % spacing) + spacing) % spacing);
  const lo = lowerTick < V3_MIN_TICK ? V3_MIN_TICK : lowerTick;
  const hi = lowerTick + spacing > V3_MAX_TICK ? V3_MAX_TICK : lowerTick + spacing;
  const sqrtLowerX96 = tickToSqrtPriceX96(lo);
  const sqrtUpperX96 = tickToSqrtPriceX96(hi);
  if (sqrtPriceX96 < sqrtLowerX96 || sqrtPriceX96 > sqrtUpperX96) return { reason: "POOL_PRICE_OUTSIDE_TICK" };
  return {
    pool: { id: p.id, kind: "v3", token0: p.token0, token1: p.token1, feePpm: BigInt(p.feePpm), sqrtPriceX96, segments: [{ sqrtLowerX96, sqrtUpperX96, liquidity }] },
  };
}

/**
 * The runner's backrunMultihop source: `async ({ scans }) => src`, reading one attested batch through the cycle's
 * Ethereum scan (scans.get(1), a promise). The runner starts it as soon as the scans are opened, so the batch runs
 * alongside the ETH/USD read and the keeper scans (0 sequential round trips on the scan path).
 */
export function createMultihopLiveSource({ registry, executor }) {
  const reg = registry;
  const exec = isChecksummedAddress(executor) ? lc(executor) : bad(`APEX_EXECUTOR_V3_ADDRESS_${reg.chainId} must be set to the V3 executor`);
  const anchor = reg.tokens[reg.anchor];
  const calls = [
    ...reg.pools.flatMap((p) => POOL_READS.map((k) => ({ target: p.id, allowFailure: true, callData: MULTIHOP_SELECTORS[k] }))),
    ...reg.lenders.map((l) => ({ target: anchor.address, allowFailure: true, callData: encodeCall(MULTIHOP_SELECTORS.balanceOf, padAddress(l.liquidityHolder)) })),
  ];
  const poolSteps = Object.fromEntries(reg.pools.map((p) => [p.id, { kind: "uniV3ExactInputSingle", router: p.router, fee: p.feePpm, ...(p.routerVersion ? { routerVersion: p.routerVersion } : {}) }]));
  const stepTargetAllowlist = [...new Set(reg.pools.map((p) => p.router))];
  return async function multihopLiveSource({ scans } = {}) {
    const scanP = scans instanceof Map ? scans.get(reg.chainId) : null;
    if (!scanP) throw new LiveSignerError("MULTIHOP_SCAN_UNAVAILABLE", `no chain ${reg.chainId} scan this cycle`);
    const scan = await scanP; // a failed scan rejects here: nothing is planned on it
    // Round 2 P1-1: openScan RESOLVES a scan whose head it refused (staleReason: STALE_HEAD, HEAD_REGRESSED, FUTURE_*,
    // STALE_BLOCK_TELEMETRY...); like every other scanner, nothing is read or planned on it. Like the ETH/USD read
    // (readChainlinkEthUsd), only an attesting scan whose batch did attest prices a plan. Both come before the batch.
    if (!scan || typeof scan !== "object") throw new LiveSignerError("MULTIHOP_SCAN_UNAVAILABLE", "the scan resolved to nothing");
    if (scan.staleReason) throw new LiveSignerError("MULTIHOP_SCAN_STALE", `chain ${reg.chainId} scan head refused: ${String(scan.staleReason).slice(0, 48)}`);
    if (scan.attests !== true) throw new LiveSignerError("MULTIHOP_SCAN_UNATTESTED", `chain ${reg.chainId} scan does not attest its batches`);
    const { number, hash, baseFeePerGas } = scan.block ?? {};
    if (typeof number !== "bigint" || typeof hash !== "string") throw new LiveSignerError("MULTIHOP_SCAN_UNAVAILABLE", "the scan has no block");
    if (typeof baseFeePerGas !== "bigint") throw new LiveSignerError("MULTIHOP_BASE_FEE_MISSING", `scan block ${number} has no baseFeePerGas`);
    const res = await scan.multicall3(calls);
    if (scan.attested !== true) throw new LiveSignerError("MULTIHOP_SCAN_UNATTESTED", `chain ${reg.chainId} batch at block ${number} was not attested`);
    if (!Array.isArray(res) || res.length !== calls.length) throw new LiveSignerError("MULTIHOP_BATCH_SHAPE", "multicall result count");
    const rejected = [];
    const pools = [];
    reg.pools.forEach((p, i) => {
      let out;
      try {
        out = v3PoolFromReads(p, res.slice(i * POOL_READS.length, (i + 1) * POOL_READS.length), reg.tokens);
      } catch (err) {
        out = { reason: `POOL_DECODE_FAILED: ${errText(err, 60)}` };
      }
      if (out.pool) pools.push(out.pool);
      else rejected.push({ id: p.id, reason: out.reason });
    });
    const base = reg.pools.length * POOL_READS.length;
    const lenders = [];
    reg.lenders.forEach((l, i) => {
      const r = res[base + i];
      const bal = r?.success && r.returnData?.length >= 66 ? decodeUint256At(r.returnData, 0) : null;
      if (bal === null || bal === 0n) return void rejected.push({ id: `lender:${l.name}`, reason: bal === null ? "LENDER_BALANCE_UNREADABLE" : "LENDER_NO_LIQUIDITY" });
      lenders.push({ name: l.name, flashKind: l.flashKind, provider: l.provider, feeBps: BigInt(l.feeBps), liquidity: { [reg.anchor]: bal } });
    });
    return {
      chainId: reg.chainId,
      executor: exec,
      tokens: reg.tokens,
      poolSteps,
      stepTargetAllowlist,
      pools,
      poolAllowlist: pools.map((p) => p.id),
      // every readable pool is re-scored each cycle (a persisting edge is never skipped because it did not move)
      dirtyPoolIds: pools.map((p) => p.id),
      anchors: [{ token: reg.anchor, decimals: 18, weiPerTokenWad: WAD }],
      lenders,
      maxHops: BigInt(reg.maxHops),
      backrunTargets: [],
      auctionContext: { chainId: reg.chainId, baseFeeWei: baseFeePerGas, l1DataFeeWei: 0n },
      pricedAtBlock: number,
      pricedAtBlockHash: hash,
      pricedAtBaseFeeWei: baseFeePerGas,
      liveInputs: { pricedAtBlock: number, pools: pools.length, lenders: lenders.length, rejected },
    };
  };
}

/**
 * The live sources main() wires (W69). The multi-hop source exists only when KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS=1 AND
 * the registry file is set: with the flag at 0 nothing is read and the cycle is exactly as before. The cascade has no
 * live source (no borrower / auction-callee feed exists: see keepers_evm/README_KEEPERS.md, "W69 live overdrive inputs").
 */
export function keeperLiveOverdriveSources(env = {}, config = {}, fsImpl = fs) {
  const file = String(env[MULTIHOP_POOLS_FILE_ENV] ?? "").trim();
  if (config.backrunMultihop?.liveForwarding !== true || !file) return { cascade: null, backrunMultihop: null };
  const registry = readMultihopPoolRegistryFile(file, fsImpl);
  return { cascade: null, backrunMultihop: createMultihopLiveSource({ registry, executor: env[`APEX_EXECUTOR_V3_ADDRESS_${registry.chainId}`] }) };
}
