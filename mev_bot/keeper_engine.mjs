/**
 * APEX MEV kit v2.1 — keeper engine (HyperEVM chain 999). Pure planning + an injectable I/O shell, so the same code
 * runs in unit tests, on a hardhat fork of the real chain, against the real node with state overrides, and on the VPS.
 *
 * Every opportunity is priced by the executor itself: an eth_call with minProfit = MaxUint256 always reverts
 * InsufficientProfit(actualProfit, ...), which returns the exact profit at that size and state for free. Before the
 * contract is deployed the keeper does the same against a VIRTUAL executor (the sealed runtime bytecode injected via
 * eth_call state overrides), so dry-run telemetry shows what the real contract would capture.
 *
 * Scanning (v2.2): pool prices and HyperLend account health are read through Multicall3 (one eth_call per 200 reads);
 * the arbitrage, HyperLend and Morpho stages run concurrently; every candidate of a stage is priced concurrently and
 * only the most profitable are gas-estimated. A stage keeps evaluating its remaining candidates (2-hop spreads, then
 * 3-hop triangles; every liquidatable borrower in turn) until one is EXECUTABLE (gas estimated, fits, floor <=
 * simulation, a bid, net after gas >= APEX_MIN_PROFIT_USD): an unprofitable best-priced row never ends a stage early.
 * HyperLend borrowers below APEX_LIQ_AT_RISK_HF are re-read every scan, the full list every APEX_LIQ_FULL_EVERY_MS,
 * and the Borrow-log index runs in the background so it never delays a scan.
 *
 * Startup checks (fail closed): HyperLend's AddressesProvider.getPool() == the pool in the address book; with an
 * executor, its runtime bytecode == the sealed artifact and treasury() == APEX_TREASURY_ADDRESS (when set); armed, the
 * key is the on-chain operator, the executor is unpaused, and eth_usingBigBlocks(operator) is false (when the RPC
 * supports it).
 *
 * Broadcast safety (each a hard gate, checked before every send):
 *   - armed (APEX_MEV_LIVE_ARMED=1) with a verified executor (runtime bytecode keccak == sealed artifact), operator key
 *     == on-chain operator, executor not paused, launch lock intact
 *   - no HALT file; breaker state file readable (a corrupt one fails closed); circuit breaker not tripped. HARD halts
 *     (a HALT file the owner deletes to resume): a stuck or ambiguous transaction, a pending nonce, the operator's HYPE
 *     below APEX_MIN_OPERATOR_HYPE, the rolling revert-gas budget (APEX_MAX_ROLLING_REVERT_GAS_USD over
 *     APEX_REVERT_WINDOW_S); the daily gas budget blocks every send until UTC midnight. APEX_MAX_CONSECUTIVE_REVERTS
 *     reverts in a row only pause sending for APEX_REVERT_COOLDOWN_S (0 = a HALT instead), so cheap competitive reverts
 *     never self-halt the keeper. All of it persists across restarts.
 *   - fresh head: the latest block is at most APEX_MAX_BLOCK_AGE_S old and at most APEX_MAX_BLOCK_LAG blocks past the
 *     block the candidate was priced at; the candidate is re-simulated at "latest" immediately before signing and is
 *     dropped if its profit no longer clears the on-chain floor and APEX_MIN_PROFIT_USD after worst-case gas
 *   - base fee <= APEX_MAX_GAS_GWEI; maxFeePerGas = min(2 x base fee, APEX_MAX_GAS_GWEI) + the priority fee
 *   - priority fee (burned; HyperEVM orders blocks by it) = the bid rule in priorityBid(): up to APEX_PRIORITY_BID_SHARE
 *     (default 0.30, hard max 0.50) of the simulated net profit, at least APEX_PRIORITY_GWEI, at most
 *     APEX_MAX_PRIORITY_GWEI per gas and APEX_MAX_PRIORITY_SPEND_USD per transaction, and never so much that the net
 *     after the bid falls to APEX_MIN_PROFIT_USD
 *   - the transaction's worst case (gas limit x maxFeePerGas) fits what is left of the daily gas budget, and its
 *     worst-case bid fits what is left of APEX_MAX_DAILY_PRIORITY_SPEND_USD; reverts are charged to both
 *   - gas limit <= APEX_MAX_TX_GAS and <= 90 % of the SMALL-block gas limit (min of the latest block and 3,000,000:
 *     a big block in "latest" never raises the cap), so a transaction can never get stuck behind a block it cannot fit
 *   - simulated profit after gas >= APEX_MIN_PROFIT_USD, and the on-chain minProfit floor (>= 1.2 x gas cost) is
 *     never above the simulated profit (otherwise the transaction would be a guaranteed revert)
 *   - one transaction in flight; no pending nonce before sending; the transaction is signed locally first so its hash
 *     is known: a send error with the transaction visible on chain is waited on, a transaction not mined within
 *     APEX_TX_TIMEOUT_MS trips the breaker (no guessing, no automatic replacement)
 */

import fs from "node:fs";
import path from "node:path";
import { ethers } from "ethers";
import {
  TOKENS, HYPERLEND, POOLS, ROOT, SMALL_BLOCK_GAS_FALLBACK, MORPHO_BLUE, ORACLE_ANCHOR_BAND,
  inspectPool, priceRequests, decodeSqrtPrice, ethCall, decodeResult, sleep, revertDataOf, IFACE, priceToken0InToken1,
  redactUrl, errText, readManyMulticall, mapConcurrent,
} from "./hyperevm_common.mjs";
import { createMorphoScanner, MORPHO_MARKETS, MORPHO_START_BLOCK } from "./morpho_scanner.mjs";

export const STEP_V3 = 1;
export const STEP_ALGEBRA = 2;
export const FLASH_MORPHO = 1;
export const FLASH_AAVE = 2;
const MAX = ethers.MaxUint256;
const ERROR_STRING = new ethers.Interface(["error Error(string)"]);
const VIRTUAL_EXECUTOR = "0x00000000000000000000000000000000a9e7c0de";
const VIRTUAL_OPERATOR = "0x00000000000000000000000000000000a9e70001";
const VIRTUAL_TREASURY = "0x00000000000000000000000000000000a9e70002";
const BORROW_TOPIC = "0xb3d084820fb1a9decffb176436bd02558d15fac9b0ddfed8c465bc7359d7dce0";
const SMALL_BLOCK_MAX_TX_GAS = 2_900_000;
const GAS_ESTIMATE_TOP_N = 3;                 // only the most profitable priced candidates are gas-estimated

const AAVE = {
  provider: new ethers.Interface([
    "function getPoolDataProvider() view returns (address)", "function getPriceOracle() view returns (address)", "function getPool() view returns (address)",
  ]),
  pool: new ethers.Interface([
    "function getReservesList() view returns (address[])",
    "function getUserAccountData(address user) view returns (uint256 totalCollateralBase,uint256 totalDebtBase,uint256 availableBorrowsBase,uint256 currentLiquidationThreshold,uint256 ltv,uint256 healthFactor)",
  ]),
  data: new ethers.Interface([
    "function getUserReserveData(address asset,address user) view returns (uint256 currentATokenBalance,uint256 currentStableDebt,uint256 currentVariableDebt,uint256 principalStableDebt,uint256 scaledVariableDebt,uint256 stableBorrowRate,uint256 liquidityRate,uint40 stableRateLastUpdated,bool usageAsCollateralEnabled)",
  ]),
  oracle: new ethers.Interface(["function getAssetPrice(address) view returns (uint256)"]),
  erc20: new ethers.Interface(["function decimals() view returns (uint8)", "function balanceOf(address) view returns (uint256)"]),
};

// -------------------------------------------------------------------------------------------------------------
// Config
// -------------------------------------------------------------------------------------------------------------
export function loadConfig(env = process.env) {
  const num = (k, d, { min = -Infinity, max = Infinity } = {}) => {
    const raw = env[k];
    const v = raw === undefined || raw === "" ? d : Number(raw);
    if (!Number.isFinite(v) || v < min || v > max) throw new Error(`config ${k}=${raw} is not a number in [${min}, ${max}]`);
    return v;
  };
  const addr = (k, dflt = "") => {
    const s = String(env[k] ?? "").trim();
    if (!s) return dflt;
    if (s.toLowerCase() === "none") return "";
    if (!ethers.isAddress(s)) throw new Error(`config ${k} is not an address`);
    return ethers.getAddress(s);
  };
  const list = (k, d) => String(env[k] || d).split(",").map((x) => Number(x.trim())).filter((x) => Number.isFinite(x) && x > 0).sort((a, b) => a - b);
  const sizes = list("APEX_ARB_SIZES_USD", "100,300,1000,3000,10000");
  if (sizes.length === 0) throw new Error("config APEX_ARB_SIZES_USD has no valid sizes");
  const fracs = list("APEX_LIQ_FRACTIONS", "1,0.5,0.2,0.1,0.05,0.02").filter((x) => x <= 1).sort((a, b) => b - a);
  if (fracs.length === 0) throw new Error("config APEX_LIQ_FRACTIONS has no valid fractions in (0, 1]");
  const priorityGwei = num("APEX_PRIORITY_GWEI", 0.01, { min: 0, max: 100 });
  const mfracs = list("APEX_MORPHO_FRACTIONS", "1,0.5,0.2,0.05").filter((x) => x <= 1).sort((a, b) => b - a);
  if (mfracs.length === 0) throw new Error("config APEX_MORPHO_FRACTIONS has no valid fractions in (0, 1]");
  const maxPriorityGwei = num("APEX_MAX_PRIORITY_GWEI", 50_000, { min: 0, max: 1_000_000 });
  if (priorityGwei > maxPriorityGwei) throw new Error("config APEX_PRIORITY_GWEI (the bid floor) is above APEX_MAX_PRIORITY_GWEI");
  return {
    liveArmed: env.APEX_MEV_LIVE_ARMED === "1",
    executor: addr("APEX_EXECUTOR_ADDRESS"),
    treasury: addr("APEX_TREASURY_ADDRESS"),                              // when set, the executor's treasury() must equal it
    morpho: addr("APEX_MORPHO_ADDRESS", ethers.getAddress(MORPHO_BLUE)),   // verified default; "none" disables
    minEdgeBp: num("APEX_MIN_EDGE_BP", 3, { min: 0, max: 1000 }),
    maxGasGwei: num("APEX_MAX_GAS_GWEI", 2, { min: 0.000001, max: 1000 }),
    priorityGwei,                                                         // the bid floor, per gas
    // Priority-fee bid (owner decision 2026-11-26): see priorityBid()
    priorityBidShare: num("APEX_PRIORITY_BID_SHARE", 0.3, { min: 0, max: 0.5 }),
    maxPriorityGwei,
    maxPrioritySpendUsd: num("APEX_MAX_PRIORITY_SPEND_USD", 250, { min: 0 }),
    maxDailyPrioritySpendUsd: num("APEX_MAX_DAILY_PRIORITY_SPEND_USD", 250, { min: 0 }),
    minProfitUsd: num("APEX_MIN_PROFIT_USD", 0.5, { min: 0.01 }),
    maxTxGas: num("APEX_MAX_TX_GAS", 2_500_000, { min: 100_000, max: SMALL_BLOCK_MAX_TX_GAS }),
    maxConsecutiveReverts: num("APEX_MAX_CONSECUTIVE_REVERTS", 3, { min: 1, max: 100 }),
    // v2.2 breaker: a rolling budget for the gas burned by reverted transactions (a HALT when reached), and a pause
    // (not a halt) after APEX_MAX_CONSECUTIVE_REVERTS reverts in a row; APEX_REVERT_COOLDOWN_S=0 makes that a HALT
    maxRollingRevertGasUsd: num("APEX_MAX_ROLLING_REVERT_GAS_USD", 5, { min: 0, max: 100_000 }),
    revertWindowS: num("APEX_REVERT_WINDOW_S", 3600, { min: 60, max: 7 * 86_400 }),
    revertCooldownS: num("APEX_REVERT_COOLDOWN_S", 60, { min: 0, max: 86_400 }),
    maxDailyGasHype: num("APEX_MAX_DAILY_GAS_HYPE", 0.5, { min: 0 }),   // 0 = no gas may be spent (blocks sending)
    minOperatorHype: num("APEX_MIN_OPERATOR_HYPE", 0.15, { min: 0, max: 1_000_000 }),
    maxBlockAgeS: num("APEX_MAX_BLOCK_AGE_S", 8, { min: 1, max: 600 }),
    maxBlockLag: num("APEX_MAX_BLOCK_LAG", 2, { min: 0, max: 100 }),
    txTimeoutMs: num("APEX_TX_TIMEOUT_MS", 30_000, { min: 2_000, max: 600_000 }),
    profitSlack: num("APEX_PROFIT_SLACK", 0.3, { min: 0, max: 0.95 }),
    minLiqDebtUsd: num("APEX_MIN_LIQ_DEBT_USD", 50, { min: 0 }),
    liqEveryN: num("APEX_LIQ_EVERY_N", 1, { min: 1, max: 1000 }),
    liqAtRiskHf: num("APEX_LIQ_AT_RISK_HF", 1.15, { min: 1, max: 3 }),
    liqFullEveryMs: num("APEX_LIQ_FULL_EVERY_MS", 60_000, { min: 1_000, max: 3_600_000 }),
    liqMaxBorrowers: num("APEX_LIQ_MAX_BORROWERS", 5, { min: 1, max: 50 }),
    simConcurrency: num("APEX_SIM_CONCURRENCY", 8, { min: 1, max: 64 }),
    multicallChunk: num("APEX_MULTICALL_CHUNK", 200, { min: 10, max: 1000 }),
    indexEveryMs: num("APEX_INDEX_EVERY_MS", 60_000, { min: 5_000 }),
    indexBackfillBlocks: num("APEX_INDEX_BACKFILL_BLOCKS", 300_000, { min: 1_000 }),
    logChunkBlocks: num("APEX_LOG_CHUNK_BLOCKS", 500, { min: 10, max: 100_000 }),
    logMaxBytes: num("APEX_LOG_MAX_BYTES", 50 * 1024 * 1024, { min: 1024 }),
    arbSizesUsd: sizes,
    liqFractions: fracs,
    // Morpho Blue liquidation scanner (morpho_scanner.mjs); needs APEX_MORPHO_ADDRESS (the verified default) and
    // APEX_MORPHO_SCAN != 0. Its log index is best served by APEX_HYPEREVM_INDEX_RPC_URL (wide eth_getLogs ranges).
    morphoScan: env.APEX_MORPHO_SCAN !== "0",
    morphoEveryN: num("APEX_MORPHO_EVERY_N", 1, { min: 1, max: 1000 }),
    morphoAtRiskHf: num("APEX_MORPHO_AT_RISK_HF", 1.05, { min: 1, max: 2 }),
    morphoReconcileMs: num("APEX_MORPHO_RECONCILE_MS", 600_000, { min: 10_000 }),
    morphoStartBlock: num("APEX_MORPHO_START_BLOCK", MORPHO_START_BLOCK, { min: 0 }),
    morphoLogChunkBlocks: num("APEX_MORPHO_LOG_CHUNK_BLOCKS", 200_000, { min: 500, max: 1_000_000 }),
    morphoIndexReqsPerScan: num("APEX_MORPHO_INDEX_REQS_PER_SCAN", 4, { min: 1, max: 200 }),
    morphoFractions: mfracs,
    morphoBisectSteps: num("APEX_MORPHO_BISECT_STEPS", 3, { min: 0, max: 12 }),
    morphoMaxRoutes: num("APEX_MORPHO_MAX_ROUTES", 3, { min: 1, max: 12 }),
  };
}

const gweiToWei = (g) => ethers.parseUnits(Number(g).toFixed(9), "gwei");
const hypeToWei = (h) => ethers.parseEther(Number(h).toFixed(18));

// -------------------------------------------------------------------------------------------------------------
// Pure policy
// -------------------------------------------------------------------------------------------------------------
/**
 * maxFeePerGas = min(2 x base fee, maxGasWei) + priorityWei. maxGasWei (APEX_MAX_GAS_GWEI) is the cap on the base-fee
 * part: nothing is sent while the base fee is above it, and the allowance for a rising base fee never exceeds it. The
 * priority fee (the bid) sits on top and is bounded by priorityBid()'s own caps. The allowance is >= the base fee, so
 * the whole priority fee is always payable (effective priority = min(maxPriority, maxFee - base) = maxPriority).
 */
export function feePlan({ baseFeeWei, priorityWei, maxGasWei }) {
  if (baseFeeWei > maxGasWei) return { ok: false, reason: `base fee ${baseFeeWei} wei above cap ${maxGasWei}` };
  if (priorityWei < 0n) return { ok: false, reason: "negative priority fee" };
  const twice = baseFeeWei * 2n;
  const baseAllowanceWei = twice < maxGasWei ? twice : maxGasWei;
  return { ok: true, maxFeePerGas: baseAllowanceWei + priorityWei, maxPriorityFeePerGas: priorityWei, baseAllowanceWei };
}

/**
 * Priority-fee bid (owner rule, 2026-11-26). HyperEVM orders each block by priority fee and burns it, so a contested
 * opportunity goes to the highest bidder, and a reverted transaction still burns gasUsed x its bid.
 *   perGas    = clamp(bidShare x netProfitWei / gasLimit, floorWei, capPerGas)
 *   capPerGas = min(maxPerGasWei, maxSpendWei / gasLimit, budgetWei / gasLimit)
 * netProfitWei: the simulated profit minus the transaction's base-fee gas cost, in HYPE wei. budgetWei: what today's
 * budgets leave for this transaction's bid (null = no daily limit). If the bid would leave a net at or below
 * minProfitWei it is lowered to keep the net above it; ok=false (no bid, nothing sent) when there is no net profit,
 * when the caps leave less than the floor, or when even the floor leaves a net at or below minProfitWei.
 */
export function priorityBid({ netProfitWei, gasLimit, bidShare, floorWei, maxPerGasWei, maxSpendWei, budgetWei = null, minProfitWei = 0n }) {
  const g = BigInt(gasLimit);
  if (g <= 0n) return { ok: false, reason: "NO_GAS_LIMIT" };
  if (netProfitWei <= minProfitWei) return { ok: false, reason: "NET_AT_OR_BELOW_MIN_PROFIT_BEFORE_BID", netAfterWei: netProfitWei };
  const share = Math.min(Math.max(Number(bidShare) || 0, 0), 0.5);                // the 0.50 hard maximum holds here too
  const shareBp = BigInt(Math.floor(share * 10_000 + 1e-9));                         // rounded down: never above the share
  let cap = maxPerGasWei;
  let capBy = "perGasCap";
  if (maxSpendWei / g < cap) [cap, capBy] = [maxSpendWei / g, "perTxCap"];
  if (budgetWei != null) {
    const byDay = (budgetWei > 0n ? budgetWei : 0n) / g;
    if (byDay < cap) [cap, capBy] = [byDay, "dailyBudget"];
  }
  if (cap < floorWei) return { ok: false, reason: `PRIORITY_CAP_BELOW_FLOOR (${capBy})`, limitedBy: capBy };
  let perGas = (netProfitWei * shareBp) / 10_000n / g;
  let limitedBy = "share";
  if (perGas < floorWei) [perGas, limitedBy] = [floorWei, "floor"];
  if (perGas > cap) [perGas, limitedBy] = [cap, capBy];
  if (netProfitWei - perGas * g <= minProfitWei) {
    const keep = (netProfitWei - minProfitWei - 1n) / g;                            // the largest bid that keeps the net above the floor
    if (keep < floorWei) {
      return { ok: false, reason: "NET_AFTER_BID_AT_OR_BELOW_MIN_PROFIT", perGasWei: floorWei, spendWei: floorWei * g, netAfterWei: netProfitWei - floorWei * g };
    }
    [perGas, limitedBy] = [keep, "minProfit"];
  }
  return { ok: true, perGasWei: perGas, spendWei: perGas * g, netAfterWei: netProfitWei - perGas * g, limitedBy, shareBp: Number(shareBp) };
}

/** On-chain minProfit: never below 1.2x the gas cost (in profit-token units), and within `slack` of the simulation. */
export function minProfitFloor({ simulatedProfitRaw, gasCostRaw, slack }) {
  const bySlack = (simulatedProfitRaw * BigInt(Math.round((1 - slack) * 10_000))) / 10_000n;
  const byGas = (gasCostRaw * 12n) / 10n + 1n;
  return bySlack > byGas ? bySlack : byGas;
}

/** The small-block gas limit: the latest block's if it is a small one, never more than SMALL_BLOCK_GAS_FALLBACK. */
export function smallBlockLimit(blockGasLimit) {
  const b = BigInt(blockGasLimit || 0);
  return b > 0n && b < SMALL_BLOCK_GAS_FALLBACK ? b : SMALL_BLOCK_GAS_FALLBACK;
}

export function tokenMeta(address) {
  const a = String(address || "").toLowerCase();
  return Object.entries(TOKENS).map(([sym, t]) => ({ sym, ...t })).find((t) => t.address.toLowerCase() === a) || null;
}

export function tokenUsd(address, mids, decimalsHint = null) {
  const t = tokenMeta(address);
  if (!t) return null;
  if (t.usdPeg) return { usd: t.usdPeg, decimals: decimalsHint ?? t.decimals, sym: t.sym };
  const px = mids?.[t.hlCoin];
  return Number.isFinite(px) && px > 0 ? { usd: px, decimals: decimalsHint ?? t.decimals, sym: t.sym } : null;
}

export function rawToUsd(raw, decimals, usd) {
  return (Number(raw) / 10 ** decimals) * usd;
}

export function usdToRaw(usdAmount, decimals, usd) {
  const units = usdAmount / usd;
  return BigInt(Math.floor(units * 10 ** Math.min(decimals, 12))) * 10n ** BigInt(Math.max(0, decimals - 12));
}

/** Like usdToRaw but rounds up (costs must never be under-counted). */
export function usdToRawCeil(usdAmount, decimals, usd) {
  const units = usdAmount / usd;
  return BigInt(Math.ceil(units * 10 ** Math.min(decimals, 12))) * 10n ** BigInt(Math.max(0, decimals - 12));
}

/** Pairs with 2+ pools whose price gap beats both fees plus the edge. lo = token0 cheaper (lower sqrtP). Pools with an
 * unknown fee are left out (fail closed). */
export function findSpreads(pools, sqrtByAddr, minEdgeBp) {
  const byPair = new Map();
  for (const p of pools) {
    const s = sqrtByAddr.get(p.address.toLowerCase());
    if (!s || s <= 0n || p.feePpm == null) continue;
    const k = `${p.token0}|${p.token1}`;
    if (!byPair.has(k)) byPair.set(k, []);
    byPair.get(k).push({ ...p, sqrtP: s });
  }
  const out = [];
  const all = [];
  for (const [k, list] of byPair) {
    if (list.length < 2) continue;
    list.sort((a, b) => (a.sqrtP < b.sqrtP ? -1 : a.sqrtP > b.sqrtP ? 1 : 0));
    for (let i = 0; i < list.length; i++) {
      for (let j = i + 1; j < list.length; j++) {
        const lo = list[i];
        const hi = list[j];
        const ratio = (Number(hi.sqrtP) / Number(lo.sqrtP)) ** 2;
        const spreadBp = (ratio - 1) * 10_000;
        const feeBp = (lo.feePpm + hi.feePpm) / 100;
        const row = { pair: k, lo, hi, spreadBp: +spreadBp.toFixed(2), feeBp: +feeBp.toFixed(2), executableNow: spreadBp > feeBp + minEdgeBp };
        all.push(row);
        if (row.executableNow) out.push(row);
      }
    }
  }
  out.sort((a, b) => b.spreadBp - b.feeBp - (a.spreadBp - a.feeBp));
  return { candidates: out, all };
}

/**
 * Three-pool cycles start -> a -> b -> start whose mid-price product, after each pool's fee, beats 1 + minEdgeBp.
 * Mid prices ignore price impact: this is only a prefilter; the executor's own simulation decides.
 */
export function findCycles(pools, sqrtByAddr, startToken, minEdgeBp) {
  const edges = [];
  for (const p of pools) {
    const s = sqrtByAddr.get(p.address.toLowerCase());
    if (!s || s <= 0n || p.feePpm == null || p.decimals0 == null || p.decimals1 == null) continue;
    const px = priceToken0InToken1(s, p.decimals0, p.decimals1);
    if (!Number.isFinite(px) || px <= 0) continue;
    const f = 1 - p.feePpm / 1e6;
    edges.push({ pool: p, from: p.token0, to: p.token1, rate: px * f });
    edges.push({ pool: p, from: p.token1, to: p.token0, rate: (1 / px) * f });
  }
  const start = startToken.toLowerCase();
  const out = [];
  for (const e1 of edges.filter((e) => e.from === start)) {
    for (const e2 of edges.filter((e) => e.from === e1.to && e.to !== start && e.pool !== e1.pool)) {
      for (const e3 of edges.filter((e) => e.from === e2.to && e.to === start && e.pool !== e1.pool && e.pool !== e2.pool)) {
        const edgeBp = (e1.rate * e2.rate * e3.rate - 1) * 10_000;
        if (edgeBp > minEdgeBp) out.push({ legs: [e1, e2, e3], edgeBp: +edgeBp.toFixed(2) });
      }
    }
  }
  return out.sort((a, b) => b.edgeBp - a.edgeBp);
}

export function poolStep(pool, tokenIn, tokenOut) {
  const zeroForOne = tokenIn.toLowerCase() === pool.token0.toLowerCase();
  return { kind: pool.isAlgebra ? STEP_ALGEBRA : STEP_V3, target: pool.address, tokenIn, tokenOut, zeroForOne, sqrtPriceLimitX96: 0n, callData: "0x" };
}

/** Borrow token0 from lo (pay token1), sell it on hi for token1, repay lo. Profit in token1. */
export function v3ArbCall(cand, amountOutRaw, minProfit) {
  const { lo, hi } = cand;
  return {
    fn: "executeV3FlashArb",
    args: [lo.address, false, amountOutRaw, lo.token0, lo.token1, { minProfit, steps: [poolStep(hi, lo.token0, lo.token1)] }],
    profitToken: lo.token1,
    borrowToken: lo.token0,
  };
}

/** Route collateral -> debt over known pools: direct pairs, else two hops through WHYPE. */
export function findRoute(pools, from, to) {
  const f = from.toLowerCase();
  const t = to.toLowerCase();
  if (f === t) return [];
  const has = (p, a, b) => (p.token0 === a && p.token1 === b) || (p.token0 === b && p.token1 === a);
  const direct = pools.filter((p) => has(p, f, t));
  if (direct.length) return direct.map((p) => [poolStep(p, from, to)]);
  const w = TOKENS.WHYPE.address.toLowerCase();
  const leg1 = pools.filter((p) => has(p, f, w));
  const leg2 = pools.filter((p) => has(p, w, t));
  const routes = [];
  for (const a of leg1) for (const b of leg2) routes.push([poolStep(a, from, TOKENS.WHYPE.address), poolStep(b, TOKENS.WHYPE.address, to)]);
  return routes;
}

export function decodeAccountData(hex) {
  try {
    const r = AAVE.pool.decodeFunctionResult("getUserAccountData", hex);
    return { collateralBase: r[0], debtBase: r[1], healthFactor: r[5] };
  } catch {
    return null;
  }
}

/** eth_call state overrides that put the sealed runtime bytecode at a virtual address with operator/treasury/whitelist. */
export function virtualExecutorOverrides(artifact, whitelist) {
  const slots = artifact.storageSlots || {};
  const need = ["owner", "operator", "treasury", "_lockStatus", "whitelistedTarget"];
  for (const k of need) if (!slots[k]) throw new Error(`artifact storageSlots missing ${k}; recompile with compile_contract.mjs v2`);
  if (slots.paused?.slot === slots.treasury.slot && slots.treasury.offset !== 0) throw new Error("unexpected treasury packing");
  const word = (n) => ethers.toBeHex(n, 32);
  const addrWord = (a) => ethers.zeroPadValue(a, 32);
  const stateDiff = {
    [word(slots.owner.slot)]: addrWord(VIRTUAL_OPERATOR),
    [word(slots.operator.slot)]: addrWord(VIRTUAL_OPERATOR),
    [word(slots.treasury.slot)]: addrWord(VIRTUAL_TREASURY),      // paused (packed at offset 20) stays false
    [word(slots._lockStatus.slot)]: word(1),
  };
  for (const a of whitelist) {
    const key = ethers.keccak256(ethers.AbiCoder.defaultAbiCoder().encode(["address", "uint256"], [a, slots.whitelistedTarget.slot]));
    stateDiff[key] = word(1);
  }
  return { address: VIRTUAL_EXECUTOR, from: VIRTUAL_OPERATOR, overrides: { [VIRTUAL_EXECUTOR]: { code: artifact.deployedBytecode, stateDiff } } };
}

// -------------------------------------------------------------------------------------------------------------
// Circuit breaker. A trip writes a HALT file (deleting it is the owner's resume action). The day's gas, the day's
// priority (bid) spend, the revert streak and its cooldown, the rolling revert-gas window and an active trip are
// persisted, so a restart neither forgets them nor resets a budget. Every mined transaction is charged, reverted ones
// included: a revert burns gasUsed x (base fee + bid).
//
// State transitions (v2.2):
//   OK --revert--> OK (streak + 1, its gas into the rolling window)
//   OK --APEX_MAX_CONSECUTIVE_REVERTS in a row--> COOLDOWN (APEX_REVERT_COOLDOWN_S; 0 = TRIPPED) --time--> OK, streak 0
//   any --rolling revert gas >= budget | timeout | ambiguous send | pending nonce | operator HYPE floor--> TRIPPED
//   TRIPPED --owner deletes HALT--> OK (streak, cooldown and rolling window cleared: the owner's explicit decision).
//            Only a HALT this breaker actually WROTE can be "deleted by the owner": if writing it failed (disk full,
//            read-only, permissions) the trip stays in force and the write is retried on every check.
//   any --breaker_state.json cannot be written--> BLOCKED until a save succeeds again (never resumes on stale state)
//   any --day's gas >= APEX_MAX_DAILY_GAS_HYPE--> BLOCKED until UTC midnight
//   load: state file unreadable / not JSON / invalid field --> CORRUPT (HALT written, the file is never overwritten);
//         sends stay refused until the file parses again or is removed (and HALT is deleted)
// -------------------------------------------------------------------------------------------------------------
const BREAKER_SCHEMA = "APEX_MEV_BREAKER_V2";
const MAX_DATE_MS = 8.64e15;                    // the largest valid JS Date
const WEI_RE = /^\d{1,60}$/;

/** Validate a persisted breaker state; { error } on anything malformed (fail closed: nothing is silently reset). */
export function parseBreakerState(s) {
  if (!s || typeof s !== "object" || Array.isArray(s)) return { error: "is not a JSON object" };
  if (typeof s.day !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(s.day)) return { error: "has no valid day" };
  const wei = (k, required) => {
    const v = s[k];
    if (v === undefined && !required) return 0n;
    if (typeof v !== "string" || !WEI_RE.test(v)) throw new Error(`${k} is not a wei integer string`);
    return BigInt(v);
  };
  const finite = (k, dflt, { min = 0, max = Number.MAX_VALUE, nullable = false } = {}) => {
    const v = s[k];
    if (v === undefined) return dflt;
    if (v === null && nullable) return null;
    if (typeof v !== "number" || !Number.isFinite(v) || v < min || v > max) throw new Error(`${k} is not a finite number in [${min}, ${max}]`);
    return v;
  };
  try {
    const out = {
      day: s.day,
      dailyGasWei: wei("dailyGasWei", true),
      dailyPriorityWei: wei("dailyPriorityWei", false),
      consecutiveReverts: finite("consecutiveReverts", 0),
      cooldownUntil: finite("cooldownUntil", 0, { max: MAX_DATE_MS }),   // a valid Date: toISOString() cannot throw
      lastHypeUsd: finite("lastHypeUsd", null, { nullable: true, min: 0 }),
      tripped: null,
      haltWritten: false,
      revertWindow: [],
    };
    if (s.haltWritten !== undefined) {
      if (typeof s.haltWritten !== "boolean") throw new Error("haltWritten is not a boolean");
      out.haltWritten = s.haltWritten;
    }
    if (!Number.isInteger(out.consecutiveReverts)) throw new Error("consecutiveReverts is not an integer");
    if (s.tripped !== undefined && s.tripped !== null) {
      if (typeof s.tripped !== "string") throw new Error("tripped is not a string");
      out.tripped = s.tripped.slice(0, 400);
    }
    if (s.revertWindow !== undefined) {
      if (!Array.isArray(s.revertWindow) || s.revertWindow.length > 100_000) throw new Error("revertWindow is not a list");
      for (const r of s.revertWindow) {
        const ok = r && typeof r === "object" && Number.isFinite(r.t) && r.t >= 0 && r.t <= MAX_DATE_MS && (r.usd === null || (Number.isFinite(r.usd) && r.usd >= 0));
        if (!ok) throw new Error("revertWindow has an invalid entry");
        out.revertWindow.push({ t: r.t, usd: r.usd });
      }
    }
    return out;
  } catch (err) {
    return { error: String(err?.message || err) };
  }
}

export class Breaker {
  constructor({
    maxConsecutiveReverts, maxDailyGasWei, haltFile, stateFile = null, now = () => Date.now(),
    maxRollingRevertGasUsd = Infinity, revertWindowS = 3600, revertCooldownS = 0,
  }) {
    this.max = maxConsecutiveReverts;
    this.maxDailyGasWei = maxDailyGasWei;
    this.haltFile = haltFile;
    this.stateFile = stateFile;
    this.now = now;
    this.maxRollingRevertGasUsd = maxRollingRevertGasUsd;        // Infinity = no rolling budget (class default)
    this.revertWindowMs = Math.max(1, Number(revertWindowS) || 3600) * 1000;
    this.cooldownMs = Math.max(0, Number(revertCooldownS) || 0) * 1000;   // 0 = the streak trips the HALT file
    this.consecutiveReverts = 0;
    this.day = this._day();
    this.dailyGasWei = 0n;
    this.dailyPriorityWei = 0n;
    this.revertWindow = [];        // [{ t: ms, usd: number | null (unknown price: counted as unbounded) }]
    this.cooldownUntil = 0;
    this.lastHypeUsd = null;
    this.tripped = null;
    this.haltWritten = false;      // true only once THIS breaker wrote the HALT file for the current trip
    this.persistError = null;      // set while breaker_state.json cannot be written: sends stay blocked
    this.corrupt = null;
    this._load();
  }

  _day() {
    return new Date(this.now()).toISOString().slice(0, 10);
  }

  _load() {
    if (!this.stateFile) return;
    let raw;
    try {
      raw = fs.readFileSync(this.stateFile, "utf-8");
    } catch (err) {
      if (err?.code === "ENOENT") {
        this.corrupt = null;                       // first run (or the owner removed a corrupt file)
        return;
      }
      this._markCorrupt(`is unreadable (${err?.code || "error"})`);
      return;
    }
    let parsed;
    try {
      parsed = JSON.parse(raw);
    } catch {
      this._markCorrupt("is not valid JSON");
      return;
    }
    const s = parseBreakerState(parsed);
    if (s.error) {
      this._markCorrupt(s.error);
      return;
    }
    this.corrupt = null;
    if (s.day === this.day) {
      this.dailyGasWei = s.dailyGasWei;
      this.dailyPriorityWei = s.dailyPriorityWei;
    }
    this.consecutiveReverts = s.consecutiveReverts;
    this.cooldownUntil = s.cooldownUntil;
    this.lastHypeUsd = s.lastHypeUsd;
    this.revertWindow = s.revertWindow;
    if (s.tripped) {
      this.tripped = s.tripped;
      // a trip whose HALT was never written cannot have been resumed by the owner: it is re-written and stays in force
      this.haltWritten = s.haltWritten === true;
    }
  }

  _markCorrupt(why) {
    const reason = `BREAKER_STATE_CORRUPT: ${path.basename(this.stateFile)} ${why}; fix or remove it, then delete HALT, to resume`;
    const first = !this.corrupt;
    this.corrupt = reason;
    if (first) {
      // also a trip: once the file is fixed or removed, sending still waits for the owner to delete the HALT
      if (!this.tripped) this.tripped = reason;
      this.haltWritten = this._writeHalt(reason);
    }
  }

  /** Persist the state; false (and persistError latched, which blocks sending) when it cannot be written. */
  _save() {
    if (!this.stateFile) return true;
    if (this.corrupt) return false;                // a corrupt file is evidence: it is never overwritten
    try {
      fs.mkdirSync(path.dirname(this.stateFile), { recursive: true });
      const tmp = `${this.stateFile}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify({
        schema: BREAKER_SCHEMA, day: this.day, dailyGasWei: this.dailyGasWei.toString(), dailyPriorityWei: this.dailyPriorityWei.toString(),
        consecutiveReverts: this.consecutiveReverts, cooldownUntil: this.cooldownUntil, lastHypeUsd: this.lastHypeUsd,
        tripped: this.tripped, haltWritten: this.haltWritten, revertWindow: this.revertWindow,
      }) + "\n");
      fs.renameSync(tmp, this.stateFile);
      this.persistError = null;
      return true;
    } catch (err) {
      this.persistError = `BREAKER_STATE_UNWRITABLE: ${path.basename(this.stateFile)} could not be saved (${err?.code || "error"}); sending stays blocked until it can`;
      return false;
    }
  }

  /** Write the HALT file; true only when it is on disk (a failed write never counts as written). */
  _writeHalt(reason) {
    if (!this.haltFile) return false;
    try {
      fs.mkdirSync(path.dirname(this.haltFile), { recursive: true });
      fs.writeFileSync(this.haltFile, `${new Date(this.now()).toISOString()} ${reason}\nDelete this file to resume broadcasting (the running keeper picks it up).\n`, "utf-8");
      return fs.existsSync(this.haltFile);
    } catch {
      return false;                                // the in-memory trip still blocks this process
    }
  }

  /** USD burned by reverted transactions inside the rolling window (Infinity if one had no known HYPE price). */
  rollingRevertUsd() {
    const cutoff = this.now() - this.revertWindowMs;
    if (this.revertWindow.some((r) => r.t < cutoff)) this.revertWindow = this.revertWindow.filter((r) => r.t >= cutoff);
    return this.revertWindow.reduce((s, r) => s + (r.usd == null ? Infinity : r.usd), 0);
  }

  _rollingBreached() {
    if (!Number.isFinite(this.maxRollingRevertGasUsd)) return null;
    const used = this.rollingRevertUsd();
    return used > 0 && used >= this.maxRollingRevertGasUsd ? used : null;
  }

  /** Telemetry view (no secrets, JSON-safe). */
  snapshot() {
    const rolling = Number.isFinite(this.maxRollingRevertGasUsd) ? this.rollingRevertUsd() : null;
    return {
      consecutiveReverts: this.consecutiveReverts,
      cooldownUntilUtc: this.cooldownUntil > this.now() ? new Date(this.cooldownUntil).toISOString() : null,
      rollingRevertGasUsd: rolling == null ? null : Number.isFinite(rolling) ? +rolling.toFixed(6) : "UNBOUNDED (revert without a HYPE price)",
      maxRollingRevertGasUsd: Number.isFinite(this.maxRollingRevertGasUsd) ? this.maxRollingRevertGasUsd : null,
      revertWindowS: this.revertWindowMs / 1000,
      tripped: this.tripped,
      haltWritten: this.haltWritten,
      corrupt: this.corrupt,
      persistError: this.persistError,
    };
  }

  _rollDay() {
    const d = this._day();
    if (d !== this.day) {
      this.day = d;
      this.dailyGasWei = 0n;
      this.dailyPriorityWei = 0n;
      this._save();
    }
  }

  /** What today's budgets leave: gas (base fee + bid) and, given today's priority cap in wei, the bid alone. */
  left(maxDailyPriorityWei = null) {
    this._rollDay();
    return {
      gasWei: this.maxDailyGasWei - this.dailyGasWei,
      priorityWei: maxDailyPriorityWei == null ? null : maxDailyPriorityWei - this.dailyPriorityWei,
    };
  }

  /** Whether one more transaction whose worst case is gasWei (priorityWei of it the bid) stays within today's budgets. */
  room({ gasWei, priorityWei = 0n, maxDailyPriorityWei = null }) {
    const l = this.left(maxDailyPriorityWei);
    if (gasWei > l.gasWei) return { ok: false, reason: `DAILY_GAS_BUDGET: worst case ${gasWei} wei > ${l.gasWei} left today` };
    if (l.priorityWei != null && priorityWei > l.priorityWei) return { ok: false, reason: `DAILY_PRIORITY_BUDGET: worst-case bid ${priorityWei} wei > ${l.priorityWei} left today` };
    return { ok: true };
  }

  canBroadcast() {
    this._rollDay();
    if (this.corrupt) {
      this._load();                                // the owner may have fixed or removed the file
      if (this.corrupt) return { ok: false, reason: this.corrupt };
    }
    if (this.persistError && !this._save()) return { ok: false, reason: this.persistError };
    const haltPresent = this.haltFile && fs.existsSync(this.haltFile);
    if (haltPresent) {
      let why = "HALT file present";
      try {
        why = `HALT file: ${fs.readFileSync(this.haltFile, "utf-8").slice(0, 200).trim()}`;
      } catch {
        // keep generic reason
      }
      return { ok: false, reason: why };
    }
    if (this.tripped) {
      if (!this.haltFile) return { ok: false, reason: this.tripped };
      if (!this.haltWritten) {
        // The HALT was never written: no owner can have deleted it. Retry the write and stay halted either way; the
        // owner deleting the HALT once it exists is the decision to resume.
        this.haltWritten = this._writeHalt(this.tripped);
        this._save();
        return { ok: false, reason: this.haltWritten ? this.tripped : `${this.tripped} (HALT file could not be written; still halted)` };
      }
      // The trip wrote the HALT file and it is gone: the owner's explicit decision to resume.
      const before = { tripped: this.tripped, consecutiveReverts: this.consecutiveReverts, cooldownUntil: this.cooldownUntil, revertWindow: this.revertWindow };
      this.tripped = null;
      this.haltWritten = false;
      this.consecutiveReverts = 0;
      this.cooldownUntil = 0;
      this.revertWindow = [];
      if (!this._save()) {
        Object.assign(this, before, { haltWritten: true });   // the resume is not durable yet: keep the trip until it is
        return { ok: false, reason: this.persistError };
      }
    }
    if (this.cooldownUntil) {
      if (this.now() < this.cooldownUntil) {
        return { ok: false, reason: `REVERT_COOLDOWN: ${this.consecutiveReverts} reverts in a row; sending resumes at ${new Date(this.cooldownUntil).toISOString()}` };
      }
      this.cooldownUntil = 0;
      this.consecutiveReverts = 0;
      if (!this._save()) return { ok: false, reason: this.persistError };
    }
    const rolling = this._rollingBreached();
    if (rolling != null) return { ok: false, reason: `ROLLING_REVERT_GAS_BUDGET: $${Number.isFinite(rolling) ? rolling.toFixed(4) : "unbounded"} of revert gas in the last ${this.revertWindowMs / 1000} s` };
    if (this.maxDailyGasWei <= 0n) return { ok: false, reason: "DAILY_GAS_BUDGET_ZERO (APEX_MAX_DAILY_GAS_HYPE=0)" };
    if (this.dailyGasWei >= this.maxDailyGasWei) return { ok: false, reason: "DAILY_GAS_BUDGET_SPENT" };
    return { ok: true };
  }

  trip(reason) {
    this.tripped = String(reason).slice(0, 400);
    this.haltWritten = this._writeHalt(this.tripped);
    this._save();
  }

  /**
   * Charge one send's outcome. hypeUsd (the HYPE price the send was planned at) values a revert's gas for the rolling
   * budget; without it the last known price is used, and with no price at all the revert counts as unbounded (a trip).
   */
  record({ status, gasWei = 0n, priorityWei = 0n, hypeUsd = null }) {
    this._rollDay();
    if (Number.isFinite(hypeUsd) && hypeUsd > 0) this.lastHypeUsd = hypeUsd;
    this.dailyGasWei += gasWei;
    this.dailyPriorityWei += priorityWei;
    if (status === "EXECUTED_PROFIT_CAPTURED") this.consecutiveReverts = 0;
    else if (status === "TX_REVERTED_ONCHAIN" || status === "BROADCAST_ERROR") {
      if (status === "TX_REVERTED_ONCHAIN" && gasWei > 0n && Number.isFinite(this.maxRollingRevertGasUsd)) {
        const price = Number.isFinite(hypeUsd) && hypeUsd > 0 ? hypeUsd : this.lastHypeUsd;
        this.revertWindow.push({ t: this.now(), usd: price ? (Number(gasWei) / 1e18) * price : null });
        const used = this._rollingBreached();
        if (used != null) {
          this.trip(`BREAKER: $${Number.isFinite(used) ? used.toFixed(4) : "unbounded"} of revert gas in the last ${this.revertWindowMs / 1000} s reached APEX_MAX_ROLLING_REVERT_GAS_USD=${this.maxRollingRevertGasUsd}; check the strategy before resuming`);
        }
      }
      this.consecutiveReverts += 1;
      if (this.consecutiveReverts >= this.max && !this.tripped) {
        if (this.cooldownMs > 0) this.cooldownUntil = this.now() + this.cooldownMs;
        else this.trip(`BREAKER: ${this.consecutiveReverts} consecutive failed sends/reverts`);
      }
    } else if (status === "TX_TIMEOUT") this.trip("BREAKER: transaction not mined in time (possible stuck nonce); check the wallet before resuming");
    else if (status === "AMBIGUOUS_SEND") this.trip("BREAKER: send result unknown (transaction may be pending); check the wallet before resuming");
    this._save();
  }
}

// -------------------------------------------------------------------------------------------------------------
// Keeper
// -------------------------------------------------------------------------------------------------------------
export function createKeeper({
  rpc, config, artifact, signer = null, provider = null, mids, stateDir = path.join(ROOT, "state", "paper", "mev_bot"),
  borrowerCachePath = path.join(ROOT, "state", "paper", "hyperlend_keeper", "borrowers_cache.json"),
  now = () => Date.now(), log = console.log, poolsList = POOLS, extraOverrides = null,
  indexRpc = null, morphoMarkets = MORPHO_MARKETS,
  morphoCachePath = path.join(ROOT, "state", "paper", "morpho_keeper", "positions_cache.json"),
}) {
  const iface = new ethers.Interface(artifact.abi);
  const state = {
    pools: [],
    rejectedPools: [],
    exec: null,                 // { address, from, overrides|null, virtual }
    armed: false,
    breaker: new Breaker({
      maxConsecutiveReverts: config.maxConsecutiveReverts,
      maxDailyGasWei: hypeToWei(config.maxDailyGasHype),
      haltFile: path.join(stateDir, "HALT"),
      stateFile: path.join(stateDir, "breaker_state.json"),
      now,
      maxRollingRevertGasUsd: config.maxRollingRevertGasUsd ?? 5,
      revertWindowS: config.revertWindowS ?? 3600,
      revertCooldownS: config.revertCooldownS ?? 60,
    }),
    txInFlight: false,
    scans: 0,
    lastIndexAt: 0,
    borrowers: [],
    borrowerHealth: new Map(),  // borrower -> { user, collateralBase, debtBase, healthFactor, readAt } (last read)
    lastFullLiqReadAt: 0,
    borrowerIndexing: null,     // the running background Borrow-log index (a promise), if any
    lastBorrowerIndex: null,
    hyperlend: { ok: null, reason: "not verified yet", checkedAt: 0 },
    bigBlocks: null,
    lastBlockIndexed: 0,
    reserves: null,
    dataProvider: null,
    oracle: null,
    decimals: new Map(),
    oraclePx: new Map(),        // reserve -> { usd, decimals } from HyperLend's oracle (refreshed per liquidation plan)
    tokenOraclePx: new Map(),   // TOKENS priced by an oracle (kHYPE) -> { usd, decimals, sym }, only while inside the anchor band
    tokenOracleAt: 0,
    hlOracle: null,
    totals: { executed: 0, reverted: 0, simulatedOpportunities: 0, wouldCaptureUsd: 0, capturedNetRaw: {} },
    morphoInit: null,           // what the Morpho scanner's init reported (or its error)
    lastTx: null,
  };
  const morpho = config.morpho && config.morphoScan
    ? createMorphoScanner({ rpc, indexRpc, morpho: config.morpho, config, markets: morphoMarkets, cachePath: morphoCachePath, now, getPools: () => state.pools })
    : null;
  const eventsLog = path.join(stateDir, "ws_events.jsonl");
  const statusPath = path.join(stateDir, "keeper_status.json");

  /** HyperLend's AddressesProvider.getPool() must be the pool in the address book. A mismatch throws (the address book
   * is wrong: fail closed); an unreadable provider disables HyperLend liquidations until a later check reads it. */
  async function verifyHyperlendPool() {
    state.hyperlend.checkedAt = now();
    let r = null;
    try {
      [r] = await rpc.batch([ethCall(HYPERLEND.addressesProvider, AAVE.provider, "getPool")]);
    } catch {
      r = null;
    }
    const onchain = decodeResult(AAVE.provider, "getPool", r)?.[0] || null;
    if (!onchain || onchain === ethers.ZeroAddress) {
      state.hyperlend = { ok: false, reason: "ADDRESSES_PROVIDER_UNREADABLE (HyperLend liquidations off until it reads)", checkedAt: now() };
      return state.hyperlend;
    }
    if (onchain.toLowerCase() !== HYPERLEND.pool.toLowerCase()) {
      state.hyperlend = { ok: false, reason: `POOL_MISMATCH: AddressesProvider.getPool() is ${onchain}, address book has ${HYPERLEND.pool}`, mismatch: true, checkedAt: now() };
      throw new Error(`HyperLend ${state.hyperlend.reason}: refusing to run with a wrong address book`);
    }
    state.hyperlend = { ok: true, pool: onchain, checkedAt: now() };
    return state.hyperlend;
  }

  /** eth_usingBigBlocks(operator) must be false: a big-block operator's transactions wait for a ~1-minute big block.
   * An RPC without the method (JSON-RPC -32601) is reported and tolerated; any other failure or answer fails closed. */
  async function checkBigBlocks(address) {
    let r;
    try {
      r = await rpc.call("eth_usingBigBlocks", [address]);
    } catch (err) {
      const unsupported = err?.code === -32601 || /method not found|not supported|unsupported method|does not exist|not available/i.test(String(err?.message || ""));
      if (unsupported && !err?.transport) return { checked: false, reason: "eth_usingBigBlocks is not supported by this RPC" };
      throw new Error(`eth_usingBigBlocks(${address}) failed (${errText(err, 120)}): refusing to arm without knowing the operator's block size`);
    }
    if (r === false) return { checked: true, usingBigBlocks: false };
    if (r === true) throw new Error(`operator ${address} is on BIG blocks (eth_usingBigBlocks = true): switch it off first with APEX_DEPLOY_ARMED=1 node mev_bot/hl_big_blocks.mjs --off --broadcast (npm run big-blocks:off is a dry run)`);
    throw new Error(`eth_usingBigBlocks(${address}) returned ${errText(JSON.stringify(r), 60)}: refusing to arm`);
  }

  async function init() {
    const inspected = await mapConcurrent(poolsList, 6, (p) => inspectPool(rpc, p));
    await verifyHyperlendPool();
    state.pools = inspected.filter((p) => p.ok);
    state.rejectedPools = inspected.filter((p) => !p.ok).map((p) => ({ label: p.label, reasons: p.reasons }));
    for (const p of state.pools) {
      state.decimals.set(p.token0, p.decimals0);
      state.decimals.set(p.token1, p.decimals1);
    }
    const whitelist = [HYPERLEND.pool, ...state.pools.map((p) => p.address), ...(config.morpho ? [config.morpho] : [])];

    if (config.executor) {
      const code = await rpc.call("eth_getCode", [config.executor, "latest"]);
      if (!code || code === "0x") throw new Error(`no contract at APEX_EXECUTOR_ADDRESS ${config.executor}`);
      if (ethers.keccak256(code) !== artifact.deployedBytecodeKeccak) {
        throw new Error("executor runtime bytecode does not match the sealed artifact: refusing to use it");
      }
      const read = async (fn) => iface.decodeFunctionResult(fn, await rpc.call("eth_call", [{ to: config.executor, data: iface.encodeFunctionData(fn) }, "latest"]))[0];
      const [operator, paused, treasury] = await Promise.all([read("operator"), read("paused"), read("treasury")]);
      state.exec = { address: config.executor, from: operator, overrides: extraOverrides, virtual: false, onchain: { operator, paused, treasury } };
      if (config.treasury && String(treasury).toLowerCase() !== config.treasury.toLowerCase()) {
        throw new Error(`executor treasury ${treasury} is not APEX_TREASURY_ADDRESS ${config.treasury}: refusing to use it`);
      }
      if (config.liveArmed) {
        if (!signer) throw new Error("LIVE_ARMED=1 requires an operator key");
        const me = await signer.getAddress();
        if (me.toLowerCase() !== operator.toLowerCase()) throw new Error(`key ${me} is not the executor's operator ${operator}`);
        if (paused) throw new Error("executor is paused on-chain");
        if (!treasury || treasury === ethers.ZeroAddress) throw new Error("executor has no treasury");
        state.bigBlocks = await checkBigBlocks(me);                  // throws unless the operator is on small blocks
        state.exec.from = me;
        state.armed = true;
      }
    } else {
      if (config.liveArmed) throw new Error("LIVE_ARMED=1 requires APEX_EXECUTOR_ADDRESS");
      const v = virtualExecutorOverrides(artifact, whitelist);
      state.exec = { ...v, overrides: { ...v.overrides, ...(extraOverrides || {}) }, virtual: true };
    }
    loadBorrowerCache();
    if (morpho) {
      try {
        state.morphoInit = await morpho.init();
      } catch (err) {
        state.morphoInit = { error: errText(err, 160) };   // arbitrage and HyperLend keep running
      }
    }
    return {
      pools: state.pools.length, rejected: state.rejectedPools, executor: state.exec.address, virtual: state.exec.virtual, armed: state.armed,
      morpho: config.morpho || null, morphoScanner: state.morphoInit, hyperlend: state.hyperlend, bigBlocks: state.bigBlocks,
      treasuryChecked: Boolean(config.executor && config.treasury),
    };
  }

  // ---- simulation / execution -------------------------------------------------------------------------------
  /** Price a call on the (virtual) executor at "latest". `via` (default: the scan rpc) is the endpoint asked. */
  async function simulate(fn, args, via = rpc) {
    const data = iface.encodeFunctionData(fn, args);
    const params = [{ from: state.exec.from, to: state.exec.address, data, gas: ethers.toQuantity(config.maxTxGas * 4) }, "latest"];
    if (state.exec.overrides) params.push(state.exec.overrides);
    try {
      await via.call("eth_call", params);
      return { ok: false, reason: "DID_NOT_REVERT" };
    } catch (err) {
      const d = revertDataOf(err);
      if (d) {
        try {
          const p = iface.parseError(d);
          if (p?.name === "InsufficientProfit") return { ok: true, profit: BigInt(p.args[0]) };
          if (!p && d.startsWith("0x08c379a0")) return { ok: false, reason: `REVERT: ${ERROR_STRING.parseError(d).args[0]}`.slice(0, 120) };
          return { ok: false, reason: p ? p.name : d.slice(0, 10) };
        } catch {
          return { ok: false, reason: d.slice(0, 10) };
        }
      }
      return { ok: false, reason: `NO_REVERT_DATA ${errText(err?.message || "", 60)}` };
    }
  }

  async function estimateGas(fn, args) {
    const data = iface.encodeFunctionData(fn, args);
    const params = [{ from: state.exec.from, to: state.exec.address, data }];
    if (state.exec.overrides) params.push("latest", state.exec.overrides);
    try {
      return { ok: true, gas: BigInt(await rpc.call("eth_estimateGas", params)) };
    } catch (err) {
      return { ok: false, reason: errText(err?.message || err, 120) };
    }
  }

  async function gasContext(via = rpc) {
    const blk = await via.call("eth_getBlockByNumber", ["latest", false]);
    const baseFeeWei = blk?.baseFeePerGas ? BigInt(blk.baseFeePerGas) : BigInt(await via.call("eth_gasPrice", []));
    const blockGasLimit = smallBlockLimit(blk?.gasLimit ? BigInt(blk.gasLimit) : 0n);
    const headTimestamp = blk?.timestamp ? Number(BigInt(blk.timestamp)) : null;     // null: unknown (stale for sends)
    return {
      blockNumber: blk?.number ? Number(BigInt(blk.number)) : 0,
      timestamp: headTimestamp ?? Math.floor(now() / 1000),
      headTimestamp,
      baseFeeWei,
      blockGasLimit,
      fees: feePlan({ baseFeeWei, priorityWei: gweiToWei(config.priorityGwei), maxGasWei: gweiToWei(config.maxGasGwei) }),
    };
  }

  function withMinProfit(c, minProfit) {
    if (c.fn === "executeAaveLiquidation") return [{ ...c.args[0], minProfit }];
    const a = [...c.args];
    a[a.length - 1] = { ...a[a.length - 1], minProfit };
    return a;
  }

  /** The bid for one candidate (priorityBid), given today's budgets: the daily priority cap and what the daily gas budget
   * leaves once this transaction's worst-case base-fee cost is paid. */
  function planBid(profitUsd, gasLimit, baseAllowanceWei, hype) {
    if (!hype) return { ok: false, reason: "NO_HYPE_PRICE" };
    const left = state.breaker.left(usdToRaw(config.maxDailyPrioritySpendUsd, 18, hype.usd));
    const gasLeftForBid = left.gasWei - gasLimit * baseAllowanceWei;
    return priorityBid({
      netProfitWei: usdToRaw(profitUsd, 18, hype.usd) - gasLimit * baseAllowanceWei,
      gasLimit,
      bidShare: config.priorityBidShare,
      floorWei: gweiToWei(config.priorityGwei),
      maxPerGasWei: gweiToWei(config.maxPriorityGwei),
      maxSpendWei: usdToRaw(config.maxPrioritySpendUsd, 18, hype.usd),
      budgetWei: left.priorityWei < gasLeftForBid ? left.priorityWei : gasLeftForBid,
      minProfitWei: usdToRawCeil(config.minProfitUsd, 18, hype.usd),
    });
  }

  /** Why a costed candidate cannot be sent (null = executable). The same gates maybeExecute enforces before a send. */
  function notExecutableReason(r) {
    if (!r) return "NO_CANDIDATE";
    if (!r.gasEstimated) return "NO_GAS_ESTIMATE";
    if (!r.fits) return "GAS_TOO_HIGH";
    if (!r.floorOk) return "MIN_PROFIT_EXCEEDS_SIM";
    if (!r.bid?.ok) return `NO_BID: ${r.bid?.reason || "no bid plan"}`;
    if (!(r.hypeUsd > 0)) return "NO_HYPE_PRICE";
    if (r.netUsd == null || !(r.netUsd >= config.minProfitUsd)) return "BELOW_MIN_PROFIT";
    return null;
  }

  /**
   * Price every candidate for free (concurrently, at most APEX_SIM_CONCURRENCY in flight), then gas-estimate and cost
   * only the GAS_ESTIMATE_TOP_N most profitable. Returns:
   *   bestExecutable  the highest-net candidate that passes every gate (notExecutableReason() === null), or null
   *   bestPriced      the highest-net costed candidate, executable or not (telemetry only: never sent on its own)
   *   best            bestExecutable ?? bestPriced (the v2.1 field, kept for callers and telemetry)
   * A call may carry `sim` (an executor simulation already made, e.g. by a sizing search) to skip pricing it again.
   */
  async function chooseBest(calls, gctx, px) {
    const sims = await mapConcurrent(calls, config.simConcurrency ?? 8, (c) => (c.sim ? c.sim : simulate(c.fn, withMinProfit(c, MAX))));
    const priced = [];
    const tried = [];
    calls.forEach((c, i) => {
      const s = sims[i];
      tried.push({ label: c.label, ok: s.ok, profit: s.ok ? s.profit.toString() : null, reason: s.ok ? null : s.reason });
      if (!s.ok || s.profit <= 0n) return;
      const usd = px(c.profitToken);
      if (!usd) return;
      priced.push({ ...c, profitRaw: s.profit, profitUsd: rawToUsd(s.profit, usd.decimals, usd.usd), usd });
    });
    priced.sort((a, b) => b.profitUsd - a.profitUsd);
    const hype = px(TOKENS.WHYPE.address);
    // base-fee part of maxFeePerGas (min(2 x base, APEX_MAX_GAS_GWEI)); each candidate's bid goes on top of it
    const baseAllowanceWei = gctx.fees.ok ? gctx.fees.baseAllowanceWei : gctx.baseFeeWei;
    const floorWei = gweiToWei(config.priorityGwei);
    const cap = (smallBlockLimit(gctx.blockGasLimit) * 9n) / 10n;
    const rows = await mapConcurrent(priced.slice(0, GAS_ESTIMATE_TOP_N), GAS_ESTIMATE_TOP_N, async (c) => {
      const est = await estimateGas(c.fn, withMinProfit(c, c.profitRaw / 2n > 0n ? c.profitRaw / 2n : 1n));
      const gasUnits = est.ok ? est.gas : 900_000n;
      const gasLimit = (gasUnits * 12n) / 10n;
      const bid = planBid(c.profitUsd, gasLimit, baseAllowanceWei, hype);
      const priorityWei = bid.ok ? bid.perGasWei : floorWei;
      const feeWei = baseAllowanceWei + priorityWei;                        // worst-case price per gas, bid included
      const gasCostWei = gasLimit * feeWei;
      const gasCostUsd = hype ? (Number(gasCostWei) / 1e18) * hype.usd : null;
      const gasCostRaw = gasCostUsd != null ? usdToRawCeil(gasCostUsd, c.usd.decimals, c.usd.usd) : c.profitRaw;
      const minProfit = minProfitFloor({ simulatedProfitRaw: c.profitRaw, gasCostRaw, slack: config.profitSlack });
      const row = {
        ...c, gasUnits, gasLimit, gasEstimated: est.ok, gasCostWei, gasCostUsd, gasCostRaw, minProfit, bid, priorityWei,
        hypeUsd: hype?.usd ?? null,
        prioritySpendUsd: hype && bid.ok ? (Number(bid.spendWei) / 1e18) * hype.usd : null,
        netUsd: gasCostUsd != null ? c.profitUsd - gasCostUsd : null,
        fits: gasLimit <= BigInt(config.maxTxGas) && gasLimit <= cap,
        floorOk: minProfit <= c.profitRaw,
        pricedAtBlock: gctx.blockNumber > 0 ? gctx.blockNumber : null,
      };
      row.notExecutable = notExecutableReason(row);
      row.executable = row.notExecutable === null;
      return row;
    });
    const byNet = (a, b) => (b.netUsd ?? -Infinity) - (a.netUsd ?? -Infinity) || b.profitUsd - a.profitUsd;
    const bestExecutable = rows.filter((r) => r.executable).sort(byNet)[0] || null;
    const bestPriced = [...rows].sort(byNet)[0] || null;
    return { best: bestExecutable || bestPriced, bestExecutable, bestPriced, tried };
  }

  /** Telemetry view of a candidate's bid. */
  function bidView(best) {
    const b = best?.bid;
    if (!b) return null;
    return {
      ok: b.ok, reason: b.ok ? null : b.reason, limitedBy: b.limitedBy ?? null,
      priorityGwei: b.perGasWei != null ? +(Number(b.perGasWei) / 1e9).toFixed(4) : null,
      spendUsd: best.prioritySpendUsd == null ? null : +best.prioritySpendUsd.toFixed(4),
      share: config.priorityBidShare,
    };
  }

  /** The fee plan and worst case of a send at a given base fee: { ok, fees, worstGasWei, reason?, status? }. */
  function sendCost(best, baseFeeWei) {
    // The bid planned at pricing time, on top of the CURRENT base-fee allowance; the worst case must fit today's budgets.
    const fees = feePlan({ baseFeeWei, priorityWei: best.bid.perGasWei, maxGasWei: gweiToWei(config.maxGasGwei) });
    if (!fees.ok) return { ok: false, status: "SKIP_GAS_CAP", reason: fees.reason };
    const worstGasWei = best.gasLimit * fees.maxFeePerGas;
    const room = state.breaker.room({
      gasWei: worstGasWei,
      priorityWei: best.gasLimit * fees.maxPriorityFeePerGas,
      maxDailyPriorityWei: usdToRaw(config.maxDailyPrioritySpendUsd, 18, best.hypeUsd),
    });
    if (!room.ok) return { ok: false, status: "SKIP_DAILY_BUDGET", reason: room.reason };
    const worstGasUsd = (Number(worstGasWei) / 1e18) * best.hypeUsd;
    const worstNetUsd = best.profitUsd - worstGasUsd;
    if (worstNetUsd < config.minProfitUsd) return { ok: false, status: "SKIP_BELOW_MIN_PROFIT", netUsd: worstNetUsd };
    return { ok: true, fees, worstGasWei, worstGasUsd };
  }

  /**
   * The single send path. Order: claim the one in-flight slot (synchronously, before any await: concurrent scanner
   * stages can never both send), pure gates on the candidate, then ONE round trip for the fresh head, the operator's
   * nonces and HYPE balance and a re-simulation at "latest", then the hard halts (pending nonce, HYPE floor), the
   * staleness gates, the fees at the fresh base fee, the re-simulated profit, and only then sign and broadcast.
   */
  async function maybeExecute(best, gctxIn) {
    if (!state.armed) return { status: "DRY_RUN_NOT_ARMED" };
    const gate = state.breaker.canBroadcast();
    if (!gate.ok) return { status: "BREAKER_BLOCKED", reason: gate.reason };
    if (state.txInFlight) return { status: "SKIP_TX_IN_FLIGHT" };
    state.txInFlight = true;
    const t0 = now();
    let hash = null;
    let signing = false;
    try {
      const gctx = gctxIn || (await gasContext());
      if (!gctx.fees.ok) return { status: "SKIP_GAS_CAP", reason: gctx.fees.reason };
      if (!best.gasEstimated) return { status: "SKIP_NO_GAS_ESTIMATE" };
      if (!best.fits) return { status: "SKIP_GAS_TOO_HIGH", gas: best.gasLimit.toString() };
      if (!best.floorOk) return { status: "SKIP_MIN_PROFIT_EXCEEDS_SIM", minProfit: best.minProfit.toString(), simulated: best.profitRaw.toString() };
      if (best.netUsd == null || best.netUsd < config.minProfitUsd) return { status: "SKIP_BELOW_MIN_PROFIT", netUsd: best.netUsd };
      if (!best.bid?.ok) return { status: "SKIP_NO_BID", reason: best.bid?.reason || "no bid plan" };
      if (!(best.hypeUsd > 0)) return { status: "SKIP_NO_HYPE_PRICE" };
      const planned = sendCost(best, gctx.baseFeeWei);
      if (!planned.ok) return { status: planned.status, reason: planned.reason, netUsd: planned.netUsd };

      const prov = provider || signer.provider;
      const me = await signer.getAddress();
      // The fresh head and the re-simulation come from the SAME endpoint that will broadcast (the provider), so the
      // state checked before signing is the state the transaction is sent into (no split brain across failover RPCs).
      const presend = typeof prov?.send === "function" ? { call: (m, p) => prov.send(m, p) } : rpc;
      let fresh, pending, latest, balance, resim;
      try {
        [fresh, pending, latest, balance, resim] = await Promise.all([
          gasContext(presend),
          prov.getTransactionCount(me, "pending"),
          prov.getTransactionCount(me, "latest"),
          prov.getBalance(me),
          simulate(best.fn, withMinProfit(best, MAX), presend),   // re-priced at "latest", immediately before signing
        ]);
      } catch (err) {
        return { status: "SKIP_PRESEND_READ_ERROR", reason: errText(err, 160) };   // nothing sent, nothing charged
      }
      if (pending !== latest) {
        state.breaker.trip(`BREAKER: operator has a pending transaction (nonce ${latest}..${pending - 1}); check the wallet before resuming`);
        return { status: "SKIP_PENDING_NONCE", pending, latest };
      }
      const floorWei = hypeToWei(config.minOperatorHype ?? 0.15);
      const balanceWei = BigInt(balance ?? 0n);
      if (balanceWei < floorWei) {
        state.breaker.trip(`BREAKER: operator HYPE ${ethers.formatEther(balanceWei)} is below APEX_MIN_OPERATOR_HYPE=${config.minOperatorHype ?? 0.15}; top up the hot wallet before resuming`);
        return { status: "HALT_OPERATOR_HYPE_FLOOR", balanceHype: ethers.formatEther(balanceWei) };
      }
      const ageS = fresh.headTimestamp == null ? null : Math.floor(now() / 1000) - fresh.headTimestamp;
      if (ageS == null || ageS > (config.maxBlockAgeS ?? 8)) return { status: "SKIP_STALE_BLOCK", blockNumber: fresh.blockNumber, ageS };
      // a head BEHIND the pricing block (a lagging or different node) is as stale as one too far ahead
      if (best.pricedAtBlock != null && (fresh.blockNumber < best.pricedAtBlock || fresh.blockNumber - best.pricedAtBlock > (config.maxBlockLag ?? 2))) {
        return { status: "SKIP_BLOCK_MOVED", pricedAt: best.pricedAtBlock, head: fresh.blockNumber };
      }
      const cost = sendCost(best, fresh.baseFeeWei);
      if (!cost.ok) return { status: cost.status, reason: cost.reason, netUsd: cost.netUsd };
      if (balanceWei - cost.worstGasWei < floorWei) {
        return { status: "SKIP_OPERATOR_HYPE_LOW", balanceHype: ethers.formatEther(balanceWei), worstGasHype: ethers.formatEther(cost.worstGasWei) };
      }
      if (!resim.ok) return { status: "SKIP_RESIM_FAILED", reason: resim.reason };
      // the profit at "latest", in USD at the planning price (scaled, so no token metadata is needed)
      const resimUsd = best.profitRaw > 0n ? (best.profitUsd * Number((resim.profit * 1_000_000n) / best.profitRaw)) / 1e6 : 0;
      if (resim.profit < best.minProfit || resimUsd - cost.worstGasUsd < config.minProfitUsd) {
        return { status: "SKIP_RESIM_PROFIT_VANISHED", simulated: best.profitRaw.toString(), latest: resim.profit.toString(), minProfit: best.minProfit.toString() };
      }
      // a HALT created (or a trip) while the pre-send reads were in flight still wins: re-checked right before signing
      const gateNow = state.breaker.canBroadcast();
      if (!gateNow.ok) return { status: "BREAKER_BLOCKED", reason: gateNow.reason };
      const fees = cost.fees;
      const contract = new ethers.Contract(state.exec.address, artifact.abi, signer);
      const args = withMinProfit(best, best.minProfit);
      const overrides = { gasLimit: best.gasLimit, maxFeePerGas: fees.maxFeePerGas, maxPriorityFeePerGas: fees.maxPriorityFeePerGas, type: 2 };
      signing = true;
      if (signer instanceof ethers.Wallet) {
        // Sign locally so the hash is known before the network sees it.
        const req = await contract[best.fn].populateTransaction(...args, { ...overrides, nonce: latest, chainId: 999 });
        const signed = await signer.signTransaction(req);
        hash = ethers.Transaction.from(signed).hash;
        try {
          await prov.broadcastTransaction(signed);
        } catch (err) {
          // "lookup first, never blindly resend": only a lookup that ANSWERS "not known" makes this a plain failed
          // send; a lookup that fails leaves the transaction's fate unknown, which is a hard halt
          let seen;
          try {
            seen = await prov.getTransaction(hash);
          } catch (lookupErr) {
            state.breaker.record({ status: "AMBIGUOUS_SEND", hypeUsd: best.hypeUsd });
            return { status: "AMBIGUOUS_SEND", txHash: hash, reason: `broadcast failed (${errText(err, 80)}) and the lookup failed (${errText(lookupErr, 60)})` };
          }
          if (!seen) {
            state.breaker.record({ status: "BROADCAST_ERROR", hypeUsd: best.hypeUsd });
            return { status: "BROADCAST_ERROR", reason: errText(err, 160) };
          }
        }
      } else {
        hash = (await contract[best.fn](...args, overrides)).hash;
      }
      state.lastTx = { hash, sentAt: new Date(t0).toISOString(), label: best.label };
      const rc = await prov.waitForTransaction(hash, 1, config.txTimeoutMs).catch(() => null);
      if (!rc) {
        state.breaker.record({ status: "TX_TIMEOUT", hypeUsd: best.hypeUsd });
        return { status: "TX_TIMEOUT", txHash: hash };
      }
      // Charged whether the transaction succeeded or reverted (a revert burns gasUsed x the bid too). Without an
      // effective price in the receipt, the worst case is charged; the bid charged is min(bid, effective price).
      const effPrice = BigInt(rc.gasPrice ?? rc.effectiveGasPrice ?? fees.maxFeePerGas);
      const gasWei = BigInt(rc.gasUsed) * effPrice;
      const priorityWei = BigInt(rc.gasUsed) * (fees.maxPriorityFeePerGas < effPrice ? fees.maxPriorityFeePerGas : effPrice);
      const status = rc.status === 1 ? "EXECUTED_PROFIT_CAPTURED" : "TX_REVERTED_ONCHAIN";
      state.breaker.record({ status, gasWei, priorityWei, hypeUsd: best.hypeUsd });
      let netProfit = null;
      if (rc.status === 1) {
        for (const lg of rc.logs || []) {
          if (String(lg.address).toLowerCase() !== state.exec.address.toLowerCase()) continue;
          try {
            const ev = iface.parseLog(lg);
            if (ev?.name === "AtomicProfitCaptured") netProfit = ev.args.netProfit.toString();
          } catch {
            // not one of ours
          }
        }
        state.totals.executed += 1;
        const k = String(best.profitToken).toLowerCase();
        state.totals.capturedNetRaw[k] = (BigInt(state.totals.capturedNetRaw[k] || "0") + BigInt(netProfit || "0")).toString();
      } else state.totals.reverted += 1;
      return { status, txHash: hash, gasUsed: rc.gasUsed.toString(), gasWei: gasWei.toString(), priorityWei: priorityWei.toString(), netProfit, latencyMs: now() - t0 };
    } catch (err) {
      if (hash) {
        state.breaker.record({ status: "AMBIGUOUS_SEND", hypeUsd: best.hypeUsd });
        return { status: "AMBIGUOUS_SEND", txHash: hash, reason: errText(err, 160) };
      }
      if (!signing) return { status: "SKIP_PRESEND_READ_ERROR", reason: errText(err, 160) };   // nothing was signed
      state.breaker.record({ status: "BROADCAST_ERROR", hypeUsd: best.hypeUsd });
      return { status: "BROADCAST_ERROR", reason: errText(err, 160) };
    } finally {
      state.txInFlight = false;
    }
  }

  // ---- prices -------------------------------------------------------------------------------------------------
  function pricer(m) {
    return (address) => {
      const a = String(address).toLowerCase();
      const t = tokenUsd(a, m);
      if (t) {
        const d = state.decimals.get(a);
        return d == null ? t : { ...t, decimals: d };
      }
      if (tokenMeta(a)?.oracle) return state.tokenOraclePx.get(a) || null;   // banded oracle price, or none (fail closed)
      return state.oraclePx.get(a) || null;                      // HyperLend oracle price for any other reserve
    };
  }

  /** Oracle-priced TOKENS (kHYPE): HyperLend's oracle price, kept only while it sits within ORACLE_ANCHOR_BAND of the
   * anchor's HyperCore mid. A failed read, a missing mid or an out-of-band price removes the price (nothing in that
   * token is then priced or traded). Refreshed at most every 15 s. */
  async function refreshTokenOracles(m) {
    const toks = Object.entries(TOKENS).filter(([, t]) => t.oracle === "hyperlend");
    if (!toks.length || now() - state.tokenOracleAt < 15_000) return;
    state.tokenOracleAt = now();
    try {
      if (!state.hlOracle) {
        const [r] = await rpc.batch([ethCall(HYPERLEND.addressesProvider, AAVE.provider, "getPriceOracle")]);
        state.hlOracle = decodeResult(AAVE.provider, "getPriceOracle", r)?.[0] || null;
      }
      const res = state.hlOracle ? await rpc.batch(toks.map(([, t]) => ethCall(state.hlOracle, AAVE.oracle, "getAssetPrice", [t.address]))) : [];
      toks.forEach(([sym, t], i) => {
        const a = t.address.toLowerCase();
        const raw = decodeResult(AAVE.oracle, "getAssetPrice", res[i])?.[0];
        const usd = raw == null ? NaN : Number(raw) / 1e8;
        const anchor = m?.[t.anchorCoin];
        const ratio = Number.isFinite(anchor) && anchor > 0 ? usd / anchor : NaN;
        if (Number.isFinite(usd) && usd > 0 && ratio >= ORACLE_ANCHOR_BAND.min && ratio <= ORACLE_ANCHOR_BAND.max) {
          state.tokenOraclePx.set(a, { usd, decimals: t.decimals, sym, source: "hyperlend_oracle", anchorRatio: +ratio.toFixed(6) });
        } else {
          state.tokenOraclePx.delete(a);
        }
      });
    } catch {
      for (const [, t] of toks) state.tokenOraclePx.delete(t.address.toLowerCase());
    }
  }

  /** What a stage reports when none of its candidates is executable: no send is attempted (dry run: as before). */
  function notExecutedView(row) {
    return state.armed ? { status: "SKIP_NOT_EXECUTABLE", reason: row?.notExecutable || "NO_CANDIDATE" } : { status: "DRY_RUN_NOT_ARMED" };
  }

  /** Count a reported opportunity in the totals (would-capture only when it is executable). */
  function countOpportunity(row) {
    state.totals.simulatedOpportunities += 1;
    if (row?.executable && row.netUsd > 0) state.totals.wouldCaptureUsd += row.netUsd;
  }

  const byNetDesc = (a, b) => (b.row.netUsd ?? -Infinity) - (a.row.netUsd ?? -Infinity);

  // ---- arbitrage ----------------------------------------------------------------------------------------------
  /**
   * 2-hop spreads first (the top 3, priced concurrently), then 3-hop WHYPE triangles (the top 2, concurrently). The
   * best EXECUTABLE candidate of a stage is sent; an unprofitable best-priced row never stops the search. With nothing
   * executable, the best-priced row across both stages is reported (telemetry) and nothing is sent.
   */
  async function scanArb(gctx, px) {
    const results = await readManyMulticall(rpc, priceRequests(state.pools), { chunkSize: config.multicallChunk ?? 200 });
    const sqrtBy = new Map();
    state.pools.forEach((p, i) => {
      sqrtBy.set(p.address.toLowerCase(), decodeSqrtPrice(p, results[i]));
      if (p.isAlgebra) {
        const g = decodeResult(IFACE.pool, "globalState", results[i]);
        if (g) p.feePpm = Number(g[2]);                           // Algebra fees are dynamic: read lastFee each scan
      }
    });
    const { candidates, all } = findSpreads(state.pools, sqrtBy, config.minEdgeBp);
    const label = (r) => `${tokenMeta(r.lo.token0)?.sym || "?"}/${tokenMeta(r.lo.token1)?.sym || "?"}`;
    const pairSpreads = all.map((r) => ({ pair: label(r), buy: r.lo.label, sell: r.hi.label, spreadBp: r.spreadBp, feeBp: r.feeBp, executableNow: r.executableNow }));
    const considered = [];
    const seen = [];

    const view = (e) => {
      const b = e.row;
      const base = e.kind === "V3_FLASH_ARB"
        ? { kind: e.kind, pair: e.pair, buy: e.buy, sell: e.sell }
        : { kind: e.kind, route: e.route, midEdgeBp: e.midEdgeBp };
      return {
        ...base, size: b.label, profitUsd: +b.profitUsd.toFixed(4), gasCostUsd: b.gasCostUsd == null ? null : +b.gasCostUsd.toFixed(5),
        netUsd: b.netUsd == null ? null : +b.netUsd.toFixed(4), gas: b.gasUnits.toString(), gasEstimated: b.gasEstimated,
        fits: b.fits, floorOk: b.floorOk, bid: bidView(b), executable: b.executable, notExecutable: b.notExecutable, tried: e.tried,
        considered: considered.slice(0, 8),
      };
    };
    const settle = async (evals) => {
      for (const e of evals) {
        if (!e?.row) continue;
        seen.push(e);
        considered.push({ kind: e.kind, what: e.pair || e.route, netUsd: e.row.netUsd == null ? null : +e.row.netUsd.toFixed(4), executable: e.row.executable, why: e.row.notExecutable });
      }
      const win = evals.filter((e) => e?.exec).sort((a, b) => (b.exec.netUsd ?? -Infinity) - (a.exec.netUsd ?? -Infinity))[0];
      if (!win) return null;
      win.row = win.exec;
      countOpportunity(win.row);
      return { pairSpreads, opportunity: view(win), execution: await maybeExecute(win.row, gctx) };
    };

    // stage 1: 2-hop spreads
    const twoHop = await Promise.all(candidates.slice(0, 3).map(async (cand) => {
      const usd0 = px(cand.lo.token0);
      if (!usd0) return null;
      const calls = config.arbSizesUsd.map((sz) => ({ label: `$${sz}`, ...v3ArbCall(cand, usdToRaw(sz, usd0.decimals, usd0.usd), 1n) }));
      const { bestExecutable, bestPriced, tried } = await chooseBest(calls, gctx, px);
      return { kind: "V3_FLASH_ARB", pair: label(cand), buy: cand.lo.label, sell: cand.hi.label, row: bestPriced, exec: bestExecutable, tried };
    }));
    const won2 = await settle(twoHop);
    if (won2) return won2;

    // stage 2: triangular cycles through WHYPE, funded by a Morpho flash loan (0 fee): one atomic multi-step plan
    const W = TOKENS.WHYPE.address;
    const usdW = px(W);
    if (config.morpho && usdW) {
      const tri = await Promise.all(findCycles(state.pools, sqrtBy, W, config.minEdgeBp).slice(0, 2).map(async (cyc) => {
        const steps = cyc.legs.map((l) => poolStep(l.pool, l.from, l.to));
        const calls = config.arbSizesUsd.map((sz) => ({
          label: `$${sz}`, fn: "executeMorphoFlashArb", args: [config.morpho, W, usdToRaw(sz, usdW.decimals, usdW.usd), { minProfit: 1n, steps }], profitToken: W,
        }));
        const { bestExecutable, bestPriced, tried } = await chooseBest(calls, gctx, px);
        return { kind: "TRIANGLE_MORPHO_FLASH", route: cyc.legs.map((l) => l.pool.label).join(">"), midEdgeBp: cyc.edgeBp, row: bestPriced, exec: bestExecutable, tried };
      }));
      const won3 = await settle(tri);
      if (won3) return won3;
    }

    // nothing executable: report the best-priced row (telemetry), send nothing
    const top = [...seen].sort(byNetDesc)[0];
    if (!top) return { pairSpreads, opportunity: null, execution: null };
    countOpportunity(top.row);
    return { pairSpreads, opportunity: view(top), execution: notExecutedView(top.row) };
  }

  // ---- liquidations -------------------------------------------------------------------------------------------
  function loadBorrowerCache() {
    try {
      const raw = JSON.parse(fs.readFileSync(borrowerCachePath, "utf-8"));
      state.borrowers = Array.isArray(raw.borrowers) ? [...new Set(raw.borrowers.map((b) => String(b).toLowerCase()))] : [];
      state.lastBlockIndexed = Number(raw.last_block || 0);
    } catch {
      state.borrowers = [];
    }
  }

  function saveBorrowerCache() {
    try {
      fs.mkdirSync(path.dirname(borrowerCachePath), { recursive: true });
      const tmp = `${borrowerCachePath}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify({ borrowers: state.borrowers, last_block: state.lastBlockIndexed, updated_utc: new Date(now()).toISOString() }) + "\n");
      fs.renameSync(tmp, borrowerCachePath);
    } catch {
      // cache is an optimisation
    }
  }

  async function refreshBorrowers(headBlock) {
    if (now() - state.lastIndexAt < config.indexEveryMs || !headBlock) return { indexed: false };
    state.lastIndexAt = now();
    let from = state.lastBlockIndexed ? state.lastBlockIndexed + 1 : Math.max(0, headBlock - config.indexBackfillBlocks);
    const found = new Set();
    let chunks = 0;
    while (from <= headBlock && chunks < 20) {
      const to = Math.min(headBlock, from + config.logChunkBlocks - 1);
      try {
        const logs = await rpc.call("eth_getLogs", [{ address: HYPERLEND.pool, fromBlock: ethers.toQuantity(from), toBlock: ethers.toQuantity(to), topics: [BORROW_TOPIC] }]);
        for (const lg of logs || []) if (lg.topics?.[2]) found.add(("0x" + lg.topics[2].slice(26)).toLowerCase());
        state.lastBlockIndexed = to;
        from = to + 1;
        chunks += 1;
      } catch {
        break;                                         // rate limited or range too wide: resume next round
      }
    }
    // merged into the live list (never a stale copy written back): scans prune repaid borrowers while this runs, and a
    // pruned borrower that borrowed again is in `found`
    if (found.size) {
      const known = new Set(state.borrowers);
      const added = [...found].filter((b) => !known.has(b));
      if (added.length) state.borrowers = [...state.borrowers, ...added];
    }
    saveBorrowerCache();
    return { indexed: true, borrowers: state.borrowers.length, lastBlock: state.lastBlockIndexed };
  }

  /** Start the Borrow-log index in the background when it is due; a scan never waits for it. */
  function kickBorrowerIndex(headBlock) {
    if (state.borrowerIndexing || !headBlock || now() - state.lastIndexAt < config.indexEveryMs) return false;
    state.borrowerIndexing = refreshBorrowers(headBlock)
      .then((r) => (state.lastBorrowerIndex = r))
      .catch((err) => (state.lastBorrowerIndex = { indexed: false, error: errText(err, 120) }))
      .finally(() => { state.borrowerIndexing = null; });
    return true;
  }

  async function ensureAaveMeta() {
    if (state.reserves?.length && state.dataProvider && state.oracle) return true;
    const [dp, or, rl] = await rpc.batch([
      ethCall(HYPERLEND.addressesProvider, AAVE.provider, "getPoolDataProvider"),
      ethCall(HYPERLEND.addressesProvider, AAVE.provider, "getPriceOracle"),
      ethCall(HYPERLEND.pool, AAVE.pool, "getReservesList"),
    ]);
    const dataProvider = decodeResult(AAVE.provider, "getPoolDataProvider", dp)?.[0] || null;
    const oracle = decodeResult(AAVE.provider, "getPriceOracle", or)?.[0] || null;
    const reserves = [...(decodeResult(AAVE.pool, "getReservesList", rl)?.[0] || [])];
    if (!dataProvider || !oracle || reserves.length === 0) return false;     // not cached: retried next scan
    const decs = await rpc.batch(reserves.map((r) => ethCall(r, AAVE.erc20, "decimals")));
    reserves.forEach((r, i) => {
      const d = decodeResult(AAVE.erc20, "decimals", decs[i])?.[0];
      if (d != null) state.decimals.set(r.toLowerCase(), Number(d));
    });
    state.dataProvider = dataProvider;
    state.oracle = oracle;
    state.reserves = reserves;
    return true;
  }

  /**
   * HyperLend liquidations. Tiered health reads through Multicall3: borrowers last seen below APEX_LIQ_AT_RISK_HF (and
   * never-read ones) every scan, the whole list every APEX_LIQ_FULL_EVERY_MS. Every liquidatable borrower (largest debt
   * first, up to APEX_LIQ_MAX_BORROWERS) is planned and priced in turn until one is EXECUTABLE; an unprofitable one
   * never ends the scan. Off while HyperLend's pool is not verified against its AddressesProvider.
   */
  async function scanLiquidations(gctx, px) {
    const out = { activeBorrowers: 0, liquidatable: [], closest: null, opportunity: null, execution: null, tier: null };
    if (state.hyperlend?.ok !== true) {
      if (!state.hyperlend?.mismatch && now() - (state.hyperlend?.checkedAt || 0) >= 60_000) await verifyHyperlendPool().catch(() => null);
      if (state.hyperlend?.ok !== true) {
        out.status = `HYPERLEND_OFF: ${state.hyperlend?.reason || "not verified"}`;    // not an opportunity: telemetry only
        return out;
      }
    }
    const users = state.borrowers;
    if (users.length === 0) return out;
    const atRiskWad = BigInt(Math.round(config.liqAtRiskHf * 1e6)) * 10n ** 12n;
    const full = now() - state.lastFullLiqReadAt >= config.liqFullEveryMs;
    const toRead = full ? users : users.filter((u) => {
      const h = state.borrowerHealth.get(u);
      return !h || h.healthFactor < atRiskWad;
    });
    if (full) state.lastFullLiqReadAt = now();
    out.tier = { full, read: toRead.length, tracked: users.length, atRiskHf: config.liqAtRiskHf };
    const res = toRead.length
      ? await readManyMulticall(rpc, toRead.map((u) => ethCall(HYPERLEND.pool, AAVE.pool, "getUserAccountData", [u])), { chunkSize: config.multicallChunk ?? 200 })
      : [];
    const fresh = [];
    const zeroDebt = new Set();
    res.forEach((r, j) => {
      const a = r?.ok ? decodeAccountData(r.result) : null;
      if (a && a.debtBase > 0n) {
        const row = { user: toRead[j], ...a, readAt: now() };
        state.borrowerHealth.set(toRead[j], row);
        fresh.push(row);
      } else if (a) {
        zeroDebt.add(toRead[j]);
        state.borrowerHealth.delete(toRead[j]);
      }
    });
    if (zeroDebt.size) {
      state.borrowers = state.borrowers.filter((b) => !zeroDebt.has(b));        // repaid: re-added by Borrow logs if they borrow again
      saveBorrowerCache();
    }
    if (full) {
      const live = new Set(state.borrowers);
      for (const k of state.borrowerHealth.keys()) if (!live.has(k)) state.borrowerHealth.delete(k);
    }
    const minDebtBase = BigInt(Math.round(config.minLiqDebtUsd * 1e8));
    const active = [...state.borrowerHealth.values()].filter((a) => a.debtBase >= minDebtBase).sort((a, b) => (a.healthFactor < b.healthFactor ? -1 : 1));
    out.activeBorrowers = active.length;
    if (active[0]) out.closest = { borrower: active[0].user, hf: Number(active[0].healthFactor) / 1e18, debtUsd: Number(active[0].debtBase) / 1e8 };
    // only health read in THIS scan can make a borrower a target
    const liq = fresh.filter((a) => a.debtBase >= minDebtBase && a.healthFactor < 10n ** 18n).sort((a, b) => (a.debtBase > b.debtBase ? -1 : 1));
    out.liquidatable = liq.map((a) => ({ borrower: a.user, hf: Number(a.healthFactor) / 1e18, debtUsd: Number(a.debtBase) / 1e8 }));
    if (liq.length === 0) return out;
    if (!(await ensureAaveMeta())) {
      out.opportunity = { kind: "AAVE_LIQUIDATION", status: "NO_AAVE_METADATA (retrying next scan)" };
      return out;
    }
    const considered = [];
    let bestSeen = null;
    const view = (target, b) => ({
      kind: "AAVE_LIQUIDATION", borrower: target.user, choice: b.label, profitUsd: +b.profitUsd.toFixed(4),
      netUsd: b.netUsd == null ? null : +b.netUsd.toFixed(4), gas: b.gasUnits.toString(), fits: b.fits, floorOk: b.floorOk, bid: bidView(b),
      executable: b.executable, notExecutable: b.notExecutable, considered: considered.slice(0, 8),
    });
    for (const target of liq.slice(0, config.liqMaxBorrowers)) {
      const plan = await planLiquidation(target);
      if (!plan.calls.length) {
        considered.push({ borrower: target.user, status: plan.reason });
        continue;
      }
      const { bestExecutable, bestPriced, tried } = await chooseBest(plan.calls, gctx, px);
      if (bestExecutable) {
        countOpportunity(bestExecutable);
        out.opportunity = view(target, bestExecutable);
        out.execution = await maybeExecute(bestExecutable, null);      // fresh gas context: borrower scans take time
        return out;
      }
      if (!bestPriced) {
        considered.push({ borrower: target.user, status: "UNPROFITABLE", tried: tried.slice(0, 6) });
        continue;
      }
      considered.push({ borrower: target.user, status: "NOT_EXECUTABLE", why: bestPriced.notExecutable, netUsd: bestPriced.netUsd == null ? null : +bestPriced.netUsd.toFixed(4) });
      if (!bestSeen || (bestPriced.netUsd ?? -Infinity) > (bestSeen.row.netUsd ?? -Infinity)) bestSeen = { target, row: bestPriced };
    }
    if (bestSeen) {
      countOpportunity(bestSeen.row);
      out.opportunity = { ...view(bestSeen.target, bestSeen.row), status: "NONE_EXECUTABLE" };
      out.execution = notExecutedView(bestSeen.row);
      return out;
    }
    out.opportunity = { kind: "AAVE_LIQUIDATION", status: "NONE_PROFITABLE", considered };
    return out;
  }

  async function planLiquidation(target) {
    if (!state.dataProvider || !state.reserves?.length) return { calls: [], reason: "NO_AAVE_METADATA" };
    const n = state.reserves.length;
    const both = await readManyMulticall(rpc, [
      ...state.reserves.map((r) => ethCall(state.dataProvider, AAVE.data, "getUserReserveData", [r, target.user])),
      ...state.reserves.map((r) => ethCall(state.oracle, AAVE.oracle, "getAssetPrice", [r])),
    ], { chunkSize: config.multicallChunk ?? 200 });
    const res = both.slice(0, n);
    const prices = both.slice(n);
    const rows = state.reserves.map((r, i) => {
      const d = decodeResult(AAVE.data, "getUserReserveData", res[i]);
      const p = decodeResult(AAVE.oracle, "getAssetPrice", prices[i])?.[0];
      const dec = state.decimals.get(r.toLowerCase());
      if (!d || p == null || dec == null) return null;
      state.oraclePx.set(r.toLowerCase(), { usd: Number(p) / 1e8, decimals: dec, sym: "oracle" });
      const debt = BigInt(d[1]) + BigInt(d[2]);
      const col = BigInt(d[0]);
      const toUsd = (raw) => (Number(raw) / 10 ** dec) * (Number(p) / 1e8);
      return { asset: r, debt, col, collateralOn: Boolean(d[8]), debtUsd: toUsd(debt), colUsd: d[8] ? toUsd(col) : 0 };
    }).filter(Boolean);
    const debts = rows.filter((r) => r.debt > 0n).sort((a, b) => b.debtUsd - a.debtUsd).slice(0, 2);
    const cols = rows.filter((r) => r.collateralOn && r.col > 0n).sort((a, b) => b.colUsd - a.colUsd).slice(0, 2);
    if (!debts.length || !cols.length) return { calls: [], reason: "NO_DEBT_OR_COLLATERAL" };
    const maxFrac = target.healthFactor < 95n * 10n ** 16n ? 1 : 0.5;       // Aave close factor
    const calls = [];
    const morphoBal = new Map();
    if (config.morpho) {
      const bals = await rpc.batch(debts.map((d) => ethCall(d.asset, AAVE.erc20, "balanceOf", [config.morpho])));
      debts.forEach((d, i) => morphoBal.set(d.asset.toLowerCase(), decodeResult(AAVE.erc20, "balanceOf", bals[i])?.[0] ?? 0n));
    }
    const reasons = [];
    for (const debtRow of debts) {
      for (const colRow of cols) {
        const same = colRow.asset.toLowerCase() === debtRow.asset.toLowerCase();
        const routes = same ? [[]] : findRoute(state.pools, colRow.asset, debtRow.asset);
        if (!routes.length) {
          reasons.push(`NO_ROUTE ${colRow.asset}->${debtRow.asset}`);
          continue;
        }
        for (const f of config.liqFractions) {
          const cover = (debtRow.debt * BigInt(Math.round(f * maxFrac * 1e6)) * 999n) / 1_000_000_000n;
          if (cover <= 0n) continue;
          const sources = [];
          if (config.morpho && (morphoBal.get(debtRow.asset.toLowerCase()) ?? 0n) >= cover) sources.push({ kind: FLASH_MORPHO, lender: config.morpho, tag: "morpho" });
          sources.push({ kind: FLASH_AAVE, lender: HYPERLEND.pool, tag: "hyperlend" });
          for (const src of sources) {
            for (const [ri, steps] of routes.entries()) {
              calls.push({
                label: `${(f * maxFrac * 100).toFixed(1)}%@${src.tag}/r${ri}`,
                fn: "executeAaveLiquidation",
                args: [{ flashKind: src.kind, flashLender: src.lender, aavePool: HYPERLEND.pool, collateralAsset: colRow.asset, debtAsset: debtRow.asset, borrower: target.user, debtToCover: cover, minProfit: 1n, swapBackSteps: steps }],
                profitToken: debtRow.asset,
              });
            }
          }
        }
      }
    }
    return { calls: calls.slice(0, 36), reason: calls.length ? null : reasons.join("; ") || "NO_CANDIDATES" };
  }

  // ---- Morpho Blue liquidations (path E) ------------------------------------------------------------------
  async function scanMorpho(gctx, px) {
    if (!state.morphoInit || state.morphoInit.error) {
      // init failed (or never ran): retry at most once a minute; the rest of the scan is unaffected
      if (now() - (state.morphoInitAt || 0) < 60_000) return { enabled: true, error: `not initialised: ${state.morphoInit?.error || "init pending"}`, opportunity: null, execution: null };
      state.morphoInitAt = now();
      try {
        state.morphoInit = await morpho.init();
      } catch (err) {
        state.morphoInit = { error: errText(err, 160) };
        return { enabled: true, error: state.morphoInit.error, opportunity: null, execution: null };
      }
    }
    const sum = await morpho.refresh({ head: gctx.blockNumber, timestamp: gctx.timestamp, px });
    const out = { enabled: true, ...sum, targets: undefined, opportunity: null, execution: null };
    if (!sum.targets.length) return out;
    const considered = [];
    let bestSeen = null;
    const view = (who, target, plan, best) => ({
      kind: "MORPHO_LIQUIDATION", ...who, marketId: target.market.id, oracle: target.market.oracle, lif: Number(target.market.lif) / 1e18,
      choice: best.label, route: best.route, fraction: best.fraction,
      seizedCollateral: Number(best.seizedAssets) / 10 ** target.market.dec.col, repaidLoan: Number(best.repaidAssets) / 10 ** target.market.dec.loan,
      profitUsd: +best.profitUsd.toFixed(4), gasCostUsd: best.gasCostUsd == null ? null : +best.gasCostUsd.toFixed(5),
      netUsd: best.netUsd == null ? null : +best.netUsd.toFixed(4), gas: best.gasUnits.toString(), gasEstimated: best.gasEstimated,
      fits: best.fits, floorOk: best.floorOk, bid: bidView(best), executable: best.executable, notExecutable: best.notExecutable,
      sizing: plan.sizing, considered: considered.slice(0, 8),
    });
    // Every target in turn until one is EXECUTABLE: an unprofitable best-priced row never ends the scan.
    for (const target of sum.targets.slice(0, config.liqMaxBorrowers)) {
      const who = { market: target.market.label, borrower: target.pos.user, hf: +target.hf.toFixed(6), debtUsd: +target.debtUsd.toFixed(2) };
      const plan = await morpho.plan(target, { simulate, poolStep });
      if (!plan.calls.length) {
        considered.push({ ...who, status: plan.reason, sizing: plan.sizing });
        continue;
      }
      const { bestExecutable, bestPriced, tried } = await chooseBest(plan.calls, gctx, px);
      if (bestExecutable) {
        countOpportunity(bestExecutable);
        out.opportunity = view(who, target, plan, bestExecutable);
        out.execution = await maybeExecute(bestExecutable, null);   // fresh gas context: sizing takes time
        return out;
      }
      if (!bestPriced) {
        considered.push({ ...who, status: "UNPROFITABLE", tried: tried.slice(0, 6), sizing: plan.sizing });
        continue;
      }
      considered.push({ ...who, status: "NOT_EXECUTABLE", why: bestPriced.notExecutable, netUsd: bestPriced.netUsd == null ? null : +bestPriced.netUsd.toFixed(4) });
      if (!bestSeen || (bestPriced.netUsd ?? -Infinity) > (bestSeen.best.netUsd ?? -Infinity)) bestSeen = { who, target, plan, best: bestPriced };
    }
    if (bestSeen) {
      countOpportunity(bestSeen.best);
      out.opportunity = { ...view(bestSeen.who, bestSeen.target, bestSeen.plan, bestSeen.best), status: "NONE_EXECUTABLE" };
      out.execution = notExecutedView(bestSeen.best);
      return out;
    }
    out.opportunity = { kind: "MORPHO_LIQUIDATION", status: "NONE_PROFITABLE", considered };
    return out;
  }

  // ---- one scan -----------------------------------------------------------------------------------------------
  async function scanOnce() {
    const t0 = now();
    state.scans += 1;
    let m = {};
    try {
      m = await mids();
    } catch {
      m = {};
    }
    const [, gctx] = await Promise.all([refreshTokenOracles(m), gasContext()]);
    const px = pricer(m);
    kickBorrowerIndex(gctx.blockNumber);                // background: the Borrow-log index never delays a scan
    // The three stages read independent state and run concurrently. Only one transaction can be in flight
    // (maybeExecute claims the slot before its first await), so concurrent stages can never both send.
    const emptyLiq = { activeBorrowers: 0, liquidatable: [], closest: null, opportunity: null, execution: null };
    const stage = async (name, fn, fallback) => {
      try {
        return await fn();
      } catch (err) {
        return { ...fallback, error: errText(err, 160), stageError: name };
      }
    };
    const [arb, liq, mo] = await Promise.all([
      stage("arb", () => scanArb(gctx, px), { pairSpreads: [], opportunity: null, execution: null }),
      state.scans % config.liqEveryN === 0 ? stage("liq", () => scanLiquidations(gctx, px), emptyLiq) : emptyLiq,
      morpho && state.scans % config.morphoEveryN === 0
        ? stage("morpho", () => scanMorpho(gctx, px), { enabled: true, opportunity: null, execution: null })
        : { enabled: false, opportunity: null, execution: null },
    ]);
    const execution = [arb.execution, liq.execution, mo.execution].find((x) => x?.txHash) || arb.execution || liq.execution || mo.execution;
    const gate = state.breaker.canBroadcast();
    const event = {
      asOfUtc: new Date(now()).toISOString(),
      mode: state.armed ? "LIVE_ARMED_ATOMIC" : state.exec?.virtual ? "DRY_RUN_VIRTUAL_EXECUTOR" : "DRY_RUN_WS_KEEPER",
      kitVersion: 2.2,
      liveBroadcast: Boolean(execution?.txHash),
      broadcastAttempted: Boolean(execution?.txHash),
      executionResult: execution || null,
      breaker: gate.ok ? "OK" : gate.reason,
      chainId: 999,
      blockNumber: gctx.blockNumber,
      gasGwei: +(Number(gctx.baseFeeWei) / 1e9).toFixed(6),
      latencyMs: now() - t0,
      pairSpreads: arb.pairSpreads,
      arbOpportunity: arb.opportunity,
      activeBorrowers: liq.activeBorrowers,
      liquidatableNow: liq.liquidatable.length,
      closestBorrower: liq.closest,
      liquidationOpportunity: liq.opportunity,
      liquidationTier: liq.tier ?? null,
      liquidationStatus: liq.status ?? null,
      stageErrors: [arb, liq, mo].filter((x) => x?.stageError).map((x) => ({ stage: x.stageError, error: x.error })),
      breakerDetail: state.breaker.snapshot(),
      usdPricesOk: Boolean(m.HYPE),
      morphoScan: mo.enabled ? {
        positions: mo.positions, known: mo.known, atRisk: mo.atRisk, liquidatableNow: mo.liquidatableNow, unrouted: mo.liquidatableUnrouted,
        index: mo.index, triggers: mo.triggers, latencyMs: mo.latencyMs, error: mo.error || null,
      } : null,
      morphoLiquidatableNow: mo.liquidatableNow ?? 0,
      morphoClosest: mo.closest ?? null,
      morphoOpportunity: mo.opportunity ?? null,
    };
    appendEvent(event);
    writeStatus(event);
    return event;
  }

  function appendEvent(ev) {
    try {
      fs.mkdirSync(stateDir, { recursive: true });
      try {
        if (fs.statSync(eventsLog).size > config.logMaxBytes) fs.renameSync(eventsLog, `${eventsLog}.1`);
      } catch {
        // no log yet
      }
      // every reason / error string is redacted at its source; this pass catches anything else (e.g. scanner errors)
      fs.appendFileSync(eventsLog, redactUrl(JSON.stringify(ev, (k, v) => (typeof v === "bigint" ? v.toString() : v))) + "\n", "utf-8");
    } catch (err) {
      log(`[keeper] event log write failed: ${errText(err, 160)}`);
    }
  }

  function writeStatus(ev) {
    const st = {
      asOfUtc: ev.asOfUtc, mode: ev.mode, kitVersion: 2.2, executor: state.exec?.address, virtualExecutor: Boolean(state.exec?.virtual),
      armed: state.armed, breaker: ev.breaker, lastBlock: ev.blockNumber, latencyMs: ev.latencyMs, scans: state.scans,
      pools: state.pools.map((p) => ({ label: p.label, callback: p.callback, feePpm: p.feePpm })), rejectedPools: state.rejectedPools,
      morpho: config.morpho || null, borrowersTracked: state.borrowers.length, totals: state.totals, lastTx: state.lastTx,
      dailyGasHype: Number(state.breaker.dailyGasWei) / 1e18,
      morphoScanner: morpho ? { init: state.morphoInit, ...morpho.status() } : null,
      dailyPriorityHype: Number(state.breaker.dailyPriorityWei) / 1e18,
      bidPolicy: {
        share: config.priorityBidShare, floorGwei: config.priorityGwei, maxPriorityGwei: config.maxPriorityGwei,
        maxPerTxUsd: config.maxPrioritySpendUsd, maxPerDayUsd: config.maxDailyPrioritySpendUsd, maxDailyGasHype: config.maxDailyGasHype,
      },
      oraclePrices: Object.fromEntries([...state.tokenOraclePx.entries()].map(([k, v]) => [v.sym, { usd: v.usd, anchorRatio: v.anchorRatio }])),
      breakerDetail: state.breaker.snapshot(),
      breakerPolicy: {
        maxRollingRevertGasUsd: config.maxRollingRevertGasUsd, revertWindowS: config.revertWindowS, revertCooldownS: config.revertCooldownS,
        maxConsecutiveReverts: config.maxConsecutiveReverts, minOperatorHype: config.minOperatorHype, maxBlockAgeS: config.maxBlockAgeS, maxBlockLag: config.maxBlockLag,
      },
      hyperlend: state.hyperlend, bigBlocks: state.bigBlocks,
      borrowerIndex: { running: Boolean(state.borrowerIndexing), last: state.lastBorrowerIndex, lastBlock: state.lastBlockIndexed },
    };
    try {
      fs.mkdirSync(stateDir, { recursive: true });
      const tmp = `${statusPath}.tmp`;
      fs.writeFileSync(tmp, redactUrl(JSON.stringify(st, (k, v) => (typeof v === "bigint" ? v.toString() : v), 2)) + "\n", "utf-8");
      fs.renameSync(tmp, statusPath);
    } catch {
      // status is advisory
    }
  }

  return {
    init, scanOnce, state, simulate, refreshBorrowers, kickBorrowerIndex, scanLiquidations, planLiquidation, chooseBest, maybeExecute,
    refreshTokenOracles, pricer, scanMorpho, scanArb, morpho, verifyHyperlendPool, checkBigBlocks, notExecutableReason,
  };
}

export { sleep };
