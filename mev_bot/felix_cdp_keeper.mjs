/**
 * APEX MEV kit v2.4 — Felix CDP (feUSD, a Liquity V2 fork on HyperEVM chain 999) direct-EOA liquidation and zombie-trove
 * keeper. No flash loan, no trading collateral, no contract: the keeper's own EOA calls the branch TroveManager's
 * batchLiquidateTroves(uint256[]) and receives, per liquidated trove, the gas compensation (the Liquity V2
 * ETH_GAS_COMPENSATION analog, 0.0375 of the wrapped gas token by default: APEX_FELIX_GAS_COMP_WEI) plus the collateral
 * gas compensation (0.5 % of the trove's collateral, capped: APEX_FELIX_COLL_COMP_BP / APEX_FELIX_COLL_COMP_CAP). The
 * sealed executor is not used and its bytecode is unchanged.
 *
 * Zombie troves: a redemption that leaves a trove's debt below MIN_DEBT turns it into a zombie (status 4). Zombies drop
 * out of SortedTroves, so frontends that walk the sorted list never show them, but they stay in the TroveManager's
 * trove-id array and remain liquidatable once ICR < MCR. This keeper enumerates that array
 * (getTroveIdsCount / getTroveFromTroveIdsArray), so zombies are read like every other trove.
 *
 * Per scan (Multicall3 aggregate3 through readManyMulticall, one eth_call per APEX_FELIX_MULTICALL_CHUNK reads):
 *   round A  every verified branch: PriceFeed.fetchPrice() (the price a liquidation would use; lastGoodPrice() when it
 *            does not decode) and TroveManager.getTroveIdsCount(); the id list is re-enumerated when the count
 *            changes and every APEX_FELIX_IDS_EVERY_MS
 *   round B  getCurrentICR(id, price) + getTroveEntireDebt(id) + getTroveEntireColl(id) + getTroveStatus(id): every
 *            trove every APEX_FELIX_FULL_EVERY_MS, the at-risk ones (ICR < MCR + APEX_FELIX_AT_RISK_MARGIN_BP, or never
 *            read) every scan
 *   plan     evaluateTroveCandidate (exact BigInt; strict ICR < MCR; status ACTIVE or ZOMBIE) and
 *            buildBatchLiquidationPlan (highest reward first; planned gas within the 2,500,000 small-block cap and
 *            APEX_FELIX_MAX_BATCH; every trove pays its own marginal gas; gasComp + collBonus - gasCost >= minProfit)
 *   simulate eth_call + eth_estimateGas of batchLiquidateTroves(ids) from the liquidator; an estimate above the cap
 *            shrinks the batch; the profit is re-checked at gas limit = estimate x APEX_FELIX_GAS_BUFFER_BP x the
 *            worst-case maxFeePerGas
 *   send     only when ARMED (below); otherwise the result is DRY_RUN_NOT_ARMED and nothing is signed
 *
 * Safety (each a hard gate; the defaults ship DISARMED):
 *   - APEX_FELIX_LIVE_ARMED=1 is required to sign anything (default 0: mode DRY_RUN_FELIX_KEEPER; the key is not even
 *     read). Armed, the launch lock must be intact, the key's address must be on SMALL blocks (eth_usingBigBlocks =
 *     false; an RPC without the method is reported and tolerated), and every send re-checks the gates below
 *   - kill switch: state/paper/mev_bot/HALT (shared with the arbitrage keeper) blocks every send; a trip of this keeper's
 *     breaker (state/paper/mev_bot/felix_breaker_state.json, the kit's Breaker) writes it. HARD halts: a pending nonce,
 *     a transaction not mined within APEX_FELIX_TX_TIMEOUT_MS, an ambiguous send, the liquidator's HYPE below
 *     APEX_FELIX_MIN_OPERATOR_HYPE (0.15), the gas burned by reverted transactions reaching
 *     APEX_FELIX_MAX_ROLLING_REVERT_GAS_USD within APEX_FELIX_REVERT_WINDOW_S; APEX_FELIX_MAX_CONSECUTIVE_REVERTS in a
 *     row pause sending for APEX_FELIX_REVERT_COOLDOWN_S; APEX_FELIX_MAX_DAILY_GAS_HYPE caps a UTC day's gas
 *   - fresh head (at most APEX_FELIX_MAX_BLOCK_AGE_S old), base fee <= APEX_FELIX_MAX_GAS_GWEI, the batch re-simulated
 *     and re-estimated at "latest" through the broadcasting endpoint right before signing, signed locally (the hash is
 *     known before the network sees it: "lookup first, never blindly resend"), one transaction in flight
 *   - every log line, event and status file passes through redactUrl() (RPC URLs keep only scheme://host)
 *
 * Telemetry: state/paper/mev_bot/felix_keeper_status.json (atomic temp + rename) and state/paper/mev_bot/felix_events.jsonl
 * (rotated to .1 above APEX_FELIX_LOG_MAX_BYTES).
 *
 * Branches: APEX_FELIX_TROVE_MANAGERS, a JSON array of { branch, troveManager, priceFeed, collDecimals, mcrBp } or a
 * comma-separated list of branch:troveManager:priceFeed:decimals:mcrBp. Default: the HYPE, UBTC and kHYPE descriptors
 * with NO addresses (each is skipped, fail closed, until the owner sets verified addresses). A set branch must answer:
 * code at both addresses, getTroveIdsCount() and a positive price, or it stays off (re-checked every minute).
 *
 * Usage:
 *   node mev_bot/felix_cdp_keeper.mjs --once
 *   node mev_bot/felix_cdp_keeper.mjs --poll-ms 1000
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { ethers } from "ethers";
import {
  CHAIN_ID, ROOT, TOKENS, makeRpc, makeFailoverRpc, rpcUrlsFromEnv, redactUrl, errText, createCoalescedRunner, sleep,
  fetchHlMids, readManyMulticall, ethCall, decodeResult, revertDataOf,
} from "./hyperevm_common.mjs";
import { Breaker, feePlan, smallBlockLimit } from "./keeper_engine.mjs";
import { assertLaunchLockIntact } from "./verify_launch_lock.mjs";

export const FELIX_KIT_VERSION = 2.4;
export const FELIX_SMALL_BLOCK_GAS_CAP = 2_500_000;         // a liquidation's gas limit never exceeds this (small block: 3M)
export const FELIX_MODE_DRY_RUN = "DRY_RUN_FELIX_KEEPER";
export const FELIX_MODE_ARMED = "LIVE_ARMED_FELIX_DIRECT_EOA";
export const TROVE_READS_PER_TROVE = 4;
// Liquity V2 TroveManager.Status
export const TROVE_STATUS = Object.freeze({ NON_EXISTENT: 0, ACTIVE: 1, CLOSED_BY_OWNER: 2, CLOSED_BY_LIQUIDATION: 3, ZOMBIE: 4 });
// The dry-run liquidator (no key, no balance): eth_call / eth_estimateGas only
export const VIRTUAL_LIQUIDATOR = "0x00000000000000000000000000000000a9e7fe11";
const E18 = 10n ** 18n;
const BP = 10_000n;
const MAX_TROVES_PER_BRANCH = 20_000;
const BRANCH_RECHECK_MS = 60_000;
const SHRINK_ATTEMPTS = 3;

export const FELIX_IFACE = Object.freeze({
  troveManager: new ethers.Interface([
    "function getTroveIdsCount() view returns (uint256)",
    "function getTroveFromTroveIdsArray(uint256 _index) view returns (uint256)",
    "function getCurrentICR(uint256 _troveId, uint256 _price) view returns (uint256)",
    "function getTroveEntireDebt(uint256 _troveId) view returns (uint256)",
    "function getTroveEntireColl(uint256 _troveId) view returns (uint256)",
    "function getTroveStatus(uint256 _troveId) view returns (uint8)",
    "function batchLiquidateTroves(uint256[] _troveArray)",
    "error NothingToLiquidate()",
    "error EmptyData()",
  ]),
  priceFeed: new ethers.Interface([
    "function fetchPrice() returns (uint256 price, bool newOracleFailureDetected)",
    "function lastGoodPrice() view returns (uint256)",
  ]),
});
const ERROR_STRING = new ethers.Interface(["error Error(string)", "error Panic(uint256)"]);

// Felix HyperEVM branches (research: apex/felix_cdp_liquidation_watcher.py). Addresses are left UNSET on purpose: a
// branch is scanned only once the owner sets addresses verified on chain (APEX_FELIX_TROVE_MANAGERS).
export const DEFAULT_FELIX_BRANCHES = Object.freeze([
  Object.freeze({ branch: "HYPE", troveManager: "", priceFeed: "", collDecimals: 18, mcrBp: 12_000, collToken: TOKENS.WHYPE.address }),
  Object.freeze({ branch: "UBTC", troveManager: "", priceFeed: "", collDecimals: 8, mcrBp: 11_000, collToken: TOKENS.UBTC.address }),
  Object.freeze({ branch: "kHYPE", troveManager: "", priceFeed: "", collDecimals: 18, mcrBp: 12_000, collToken: TOKENS.kHYPE.address }),
]);
const COLL_TOKEN_BY_BRANCH = { HYPE: TOKENS.WHYPE.address, WHYPE: TOKENS.WHYPE.address, UBTC: TOKENS.UBTC.address, KHYPE: TOKENS.kHYPE.address, UETH: TOKENS.UETH.address };

// -------------------------------------------------------------------------------------------------------------
// Config
// -------------------------------------------------------------------------------------------------------------
function branchAddress(value, what, branch) {
  const s = String(value ?? "").trim();
  if (!s || s.toLowerCase() === "none") return "";
  if (!ethers.isAddress(s)) throw new Error(`config APEX_FELIX_TROVE_MANAGERS: ${what} of branch ${branch} is not an address`);
  return ethers.getAddress(s);
}

function validateBranch(row, i) {
  const branch = String(row?.branch ?? "").trim();
  if (!/^[A-Za-z0-9_]{1,16}$/.test(branch)) throw new Error(`config APEX_FELIX_TROVE_MANAGERS entry ${i + 1}: branch name must be 1-16 letters, digits or _`);
  const collDecimals = Number(row?.collDecimals);
  if (!Number.isInteger(collDecimals) || collDecimals < 0 || collDecimals > 36) throw new Error(`config APEX_FELIX_TROVE_MANAGERS: decimals of branch ${branch} must be an integer in [0, 36]`);
  const mcrBp = Number(row?.mcrBp);
  // MCR is a ratio above 100 %: 10,001 bp at least (an MCR at or below 100 % would liquidate solvent troves)
  if (!Number.isInteger(mcrBp) || mcrBp <= 10_000 || mcrBp > 50_000) throw new Error(`config APEX_FELIX_TROVE_MANAGERS: mcrBp of branch ${branch} must be an integer in (10000, 50000]`);
  const troveManager = branchAddress(row?.troveManager, "troveManager", branch);
  const priceFeed = branchAddress(row?.priceFeed, "priceFeed", branch);
  return { branch, troveManager, priceFeed, collDecimals, mcrBp, collToken: COLL_TOKEN_BY_BRANCH[branch.toUpperCase()] || null };
}

/**
 * APEX_FELIX_TROVE_MANAGERS: a JSON array of { branch, troveManager, priceFeed, collDecimals (or decimals), mcrBp },
 * or comma-separated branch:troveManager:priceFeed:decimals:mcrBp descriptors. Empty: DEFAULT_FELIX_BRANCHES (no
 * addresses: every branch skipped). A malformed value throws (the keeper refuses to start on a bad address book).
 */
export function parseFelixBranches(raw) {
  const s = String(raw ?? "").trim();
  if (!s) return DEFAULT_FELIX_BRANCHES.map((b) => ({ ...b }));
  let rows;
  if (s.startsWith("[")) {
    let j;
    try {
      j = JSON.parse(s);
    } catch {
      throw new Error("config APEX_FELIX_TROVE_MANAGERS is not valid JSON");
    }
    if (!Array.isArray(j)) throw new Error("config APEX_FELIX_TROVE_MANAGERS JSON must be an array");
    rows = j.map((o) => ({ branch: o?.branch, troveManager: o?.troveManager, priceFeed: o?.priceFeed, collDecimals: o?.collDecimals ?? o?.decimals, mcrBp: o?.mcrBp }));
  } else {
    rows = s.split(",").map((x) => x.trim()).filter(Boolean).map((d, i) => {
      const parts = d.split(":").map((x) => x.trim());
      if (parts.length !== 5) throw new Error(`config APEX_FELIX_TROVE_MANAGERS entry ${i + 1} is not branch:troveManager:priceFeed:decimals:mcrBp`);
      const [branch, troveManager, priceFeed, collDecimals, mcrBp] = parts;
      return { branch, troveManager, priceFeed, collDecimals: collDecimals === "" ? NaN : Number(collDecimals), mcrBp: mcrBp === "" ? NaN : Number(mcrBp) };
    });
  }
  if (!rows.length) throw new Error("config APEX_FELIX_TROVE_MANAGERS lists no branch");
  const out = rows.map(validateBranch);
  const names = new Set();
  for (const b of out) {
    const k = b.branch.toLowerCase();
    if (names.has(k)) throw new Error(`config APEX_FELIX_TROVE_MANAGERS lists branch ${b.branch} twice`);
    names.add(k);
  }
  return out;
}

export function loadFelixConfig(env = process.env) {
  const num = (k, d, { min = -Infinity, max = Infinity, integer = false } = {}) => {
    const raw = env[k];
    const v = raw === undefined || raw === "" ? d : Number(raw);
    if (!Number.isFinite(v) || v < min || v > max || (integer && !Number.isInteger(v))) {
      throw new Error(`config ${k}=${redactUrl(String(raw))} is not a${integer ? "n integer" : " number"} in [${min}, ${max}]`);
    }
    return v;
  };
  const wei = (k, d) => {
    const s = String(env[k] ?? "").trim() || d;
    if (!/^\d{1,40}$/.test(s)) throw new Error(`config ${k} must be a wei integer`);
    return BigInt(s);
  };
  const addr = (k) => {
    const s = String(env[k] ?? "").trim();
    if (!s) return "";
    if (!ethers.isAddress(s)) throw new Error(`config ${k} is not an address`);
    return ethers.getAddress(s);
  };
  return {
    liveArmed: env.APEX_FELIX_LIVE_ARMED === "1",
    branches: parseFelixBranches(env.APEX_FELIX_TROVE_MANAGERS),
    liquidator: addr("APEX_FELIX_LIQUIDATOR_ADDRESS"),                     // the dry-run `from` (armed: the key's address)
    minProfitUsd: num("APEX_FELIX_MIN_PROFIT_USD", 0.5, { min: 0.01, max: 1_000_000 }),
    minDebtFeusd: num("APEX_FELIX_MIN_DEBT_FEUSD", 2000, { min: 0, max: 1e12 }),    // a zombie: 0 < debt < this (or status 4)
    gasCompWei: wei("APEX_FELIX_GAS_COMP_WEI", "37500000000000000"),        // per trove, wrapped gas token (WHYPE), 0.0375
    collCompBp: num("APEX_FELIX_COLL_COMP_BP", 50, { min: 0, max: 1000, integer: true }),   // 0.5 % of the collateral
    collCompCapUnits: num("APEX_FELIX_COLL_COMP_CAP", 2, { min: 0.000001, max: 1e12 }),    // whole collateral units
    maxTxGas: num("APEX_FELIX_MAX_TX_GAS", FELIX_SMALL_BLOCK_GAS_CAP, { min: 200_000, max: FELIX_SMALL_BLOCK_GAS_CAP, integer: true }),
    batchBaseGas: num("APEX_FELIX_BATCH_BASE_GAS", 150_000, { min: 21_000, max: 2_000_000, integer: true }),
    perTroveGas: num("APEX_FELIX_PER_TROVE_GAS", 320_000, { min: 10_000, max: 2_000_000, integer: true }),
    maxBatch: num("APEX_FELIX_MAX_BATCH", 7, { min: 1, max: 50, integer: true }),
    gasBufferBp: num("APEX_FELIX_GAS_BUFFER_BP", 12_000, { min: 10_000, max: 20_000, integer: true }),
    priorityGwei: num("APEX_FELIX_PRIORITY_GWEI", 0.01, { min: 0, max: 100_000 }),
    maxGasGwei: num("APEX_FELIX_MAX_GAS_GWEI", 2, { min: 0.000001, max: 1000 }),
    maxConsecutiveReverts: num("APEX_FELIX_MAX_CONSECUTIVE_REVERTS", 3, { min: 1, max: 100, integer: true }),
    maxRollingRevertGasUsd: num("APEX_FELIX_MAX_ROLLING_REVERT_GAS_USD", 5, { min: 0, max: 100_000 }),
    revertWindowS: num("APEX_FELIX_REVERT_WINDOW_S", 3600, { min: 60, max: 7 * 86_400 }),
    revertCooldownS: num("APEX_FELIX_REVERT_COOLDOWN_S", 60, { min: 0, max: 86_400 }),
    maxDailyGasHype: num("APEX_FELIX_MAX_DAILY_GAS_HYPE", 0.5, { min: 0, max: 1_000_000 }),
    minOperatorHype: num("APEX_FELIX_MIN_OPERATOR_HYPE", 0.15, { min: 0, max: 1_000_000 }),
    maxBlockAgeS: num("APEX_FELIX_MAX_BLOCK_AGE_S", 8, { min: 1, max: 600 }),
    txTimeoutMs: num("APEX_FELIX_TX_TIMEOUT_MS", 30_000, { min: 2_000, max: 600_000 }),
    atRiskMarginBp: num("APEX_FELIX_AT_RISK_MARGIN_BP", 1000, { min: 0, max: 50_000, integer: true }),
    fullEveryMs: num("APEX_FELIX_FULL_EVERY_MS", 60_000, { min: 1_000, max: 3_600_000 }),
    idsEveryMs: num("APEX_FELIX_IDS_EVERY_MS", 300_000, { min: 5_000, max: 86_400_000 }),
    multicallChunk: num("APEX_FELIX_MULTICALL_CHUNK", 200, { min: 4, max: 1000, integer: true }),
    logMaxBytes: num("APEX_FELIX_LOG_MAX_BYTES", 50 * 1024 * 1024, { min: 1024 }),
  };
}

const gweiToWei = (g) => ethers.parseUnits(Number(g).toFixed(9), "gwei");
const hypeToWei = (h) => ethers.parseEther(Number(h).toFixed(18));
const ceilDiv = (a, b) => (a + b - 1n) / b;

/** A positive finite USD price as an 18-decimal BigInt, else null (fail closed). */
export function usdToE18(x) {
  if (typeof x !== "number" || !Number.isFinite(x) || x <= 0) return null;
  return ethers.parseUnits(x.toFixed(12), 18);
}

/** USD (18 decimals) for telemetry only: never used for a decision. */
export function e18ToUsd(x, dp = 6) {
  return x == null ? null : +(Number(x) / 1e18).toFixed(dp);
}

// -------------------------------------------------------------------------------------------------------------
// Pure planning
// -------------------------------------------------------------------------------------------------------------
/** The four reads of every trove, in order: getCurrentICR(id, price), getTroveEntireDebt(id), getTroveEntireColl(id),
 * getTroveStatus(id) (ethCall requests for readManyMulticall). */
export function encodeTroveReadCalls(troveManager, troveIds, priceE18) {
  const tm = FELIX_IFACE.troveManager;
  const out = [];
  for (const id of troveIds) {
    out.push(ethCall(troveManager, tm, "getCurrentICR", [id, priceE18]));
    out.push(ethCall(troveManager, tm, "getTroveEntireDebt", [id]));
    out.push(ethCall(troveManager, tm, "getTroveEntireColl", [id]));
    out.push(ethCall(troveManager, tm, "getTroveStatus", [id]));
  }
  return out;
}

/** Rows aligned with troveIds. A trove any of whose four reads failed or did not decode is { troveId, error }: it is
 * never liquidated on a partial answer (fail closed). */
export function decodeTroveReads(troveIds, results) {
  const tm = FELIX_IFACE.troveManager;
  return troveIds.map((id, i) => {
    const r = (results || []).slice(i * TROVE_READS_PER_TROVE, (i + 1) * TROVE_READS_PER_TROVE);
    const icr = decodeResult(tm, "getCurrentICR", r[0])?.[0];
    const debt = decodeResult(tm, "getTroveEntireDebt", r[1])?.[0];
    const coll = decodeResult(tm, "getTroveEntireColl", r[2])?.[0];
    const status = decodeResult(tm, "getTroveStatus", r[3])?.[0];
    if (icr == null || debt == null || coll == null || status == null) return { troveId: BigInt(id), error: "TROVE_UNREADABLE" };
    return { troveId: BigInt(id), icr: BigInt(icr), debt: BigInt(debt), coll: BigInt(coll), status: Number(status) };
  });
}

/** The collateral gas-compensation cap in raw collateral units. */
export function collCompCapRaw(capUnits, collDecimals) {
  const d = Math.max(0, Math.min(36, Number(collDecimals) || 0));
  return ethers.parseUnits(Number(capUnits).toFixed(Math.min(d, 6)), d);
}

/**
 * One trove against its branch (exact BigInt). ctx: { priceE18, hypeUsdE18, minDebtWei, gasCompWei, collCompBp,
 * collCompCapRaw }.
 *   - liquidatable: status ACTIVE or ZOMBIE, debt > 0, on-chain ICR (getCurrentICR at the branch price) STRICTLY below
 *     MCR (ICR == MCR is healthy), and that ICR equal to coll x price / debt within 1 bp (else ICR_MISMATCH: skipped)
 *   - zombie: status ZOMBIE, or ACTIVE with 0 < debt < MIN_DEBT (left by a partial redemption)
 *   - reward: gasCompWei of the wrapped gas token at the HYPE price + min(coll x collCompBp / 10000, cap) at the branch
 *     price, rounded down (a reward is never over-counted). grossUsdE18 = null without a HYPE price (fail closed).
 */
export function evaluateTroveCandidate(row, branch, ctx) {
  const out = { troveId: row?.troveId ?? null, branch: branch.branch, liquidatable: false, zombie: false, reason: null };
  if (!row || row.error) return { ...out, reason: row?.error || "TROVE_UNREADABLE" };
  const { icr, debt, coll, status } = row;
  const priceE18 = BigInt(ctx.priceE18 ?? 0n);
  const minDebtWei = BigInt(ctx.minDebtWei ?? 0n);
  const mcrE18 = BigInt(branch.mcrBp) * 10n ** 14n;
  const statusOk = status === TROVE_STATUS.ACTIVE || status === TROVE_STATUS.ZOMBIE;
  const zombie = status === TROVE_STATUS.ZOMBIE || (status === TROVE_STATUS.ACTIVE && debt > 0n && debt < minDebtWei);
  const icrBp = Number((icr * BP) / E18);
  const base = { ...out, zombie, status, icr, icrBp, mcrBp: branch.mcrBp, debt, coll };
  if (!statusOk) return { ...base, reason: `STATUS_${status}` };
  if (debt <= 0n) return { ...base, reason: "NO_DEBT" };
  if (priceE18 <= 0n) return { ...base, reason: "NO_BRANCH_PRICE" };
  const localIcr = (coll * priceE18) / debt;
  const diff = localIcr > icr ? localIcr - icr : icr - localIcr;
  if (diff * BP > icr) return { ...base, reason: "ICR_MISMATCH", localIcr };
  const atRisk = icr * BP < mcrE18 * (BP + BigInt(ctx.atRiskMarginBp ?? 0));
  if (!(icr < mcrE18)) return { ...base, atRisk, reason: "HEALTHY" };
  let bonusQty = (coll * BigInt(ctx.collCompBp ?? 0)) / BP;
  const cap = BigInt(ctx.collCompCapRaw ?? 0n);
  if (cap > 0n && bonusQty > cap) bonusQty = cap;
  const collBonusUsdE18 = (bonusQty * priceE18) / E18;
  const hype = ctx.hypeUsdE18 == null ? null : BigInt(ctx.hypeUsdE18);
  const gasCompUsdE18 = hype != null && hype > 0n ? (BigInt(ctx.gasCompWei ?? 0n) * hype) / E18 : null;
  return {
    ...base, atRisk: true, liquidatable: true, reason: zombie ? "ZOMBIE_BELOW_MCR" : "ICR_BELOW_MCR",
    collBonusQty: bonusQty, collBonusUsdE18, gasCompUsdE18, grossUsdE18: gasCompUsdE18 == null ? null : gasCompUsdE18 + collBonusUsdE18,
  };
}

/**
 * gasComp + collBonus - gasCost >= minProfit AND gasUnits <= smallBlockCap, exact BigInt (the gas cost rounds UP).
 * gasPriceWei is the price to charge (the worst-case maxFeePerGas at the final gate).
 */
export function felixProfitCheck({ grossUsdE18, gasUnits, gasPriceWei, hypeUsdE18, minProfitUsdE18, smallBlockCap = FELIX_SMALL_BLOCK_GAS_CAP }) {
  const g = BigInt(gasUnits);
  if (hypeUsdE18 == null || BigInt(hypeUsdE18) <= 0n) return { ok: false, reason: "NO_HYPE_PRICE", gasUnits: g };
  if (grossUsdE18 == null) return { ok: false, reason: "NO_REWARD_PRICE", gasUnits: g };
  const gasCostWei = g * BigInt(gasPriceWei);
  const gasCostUsdE18 = ceilDiv(gasCostWei * BigInt(hypeUsdE18), E18);
  const netUsdE18 = BigInt(grossUsdE18) - gasCostUsdE18;
  const row = { gasUnits: g, gasCostWei, gasCostUsdE18, grossUsdE18: BigInt(grossUsdE18), netUsdE18 };
  if (g > BigInt(smallBlockCap)) return { ok: false, reason: "GAS_ABOVE_SMALL_BLOCK_CAP", ...row };
  if (netUsdE18 < BigInt(minProfitUsdE18)) return { ok: false, reason: "BELOW_MIN_PROFIT", ...row };
  return { ok: true, reason: null, ...row };
}

/**
 * One batchLiquidateTroves(uint256[]) for a branch: the liquidatable candidates by reward (highest first, then lowest
 * ICR), at most min(maxBatch, (cap - batchBaseGas) / perTroveGas) of them with cap = min(maxTxGas, smallBlockCap), and
 * only troves whose reward beats their own marginal gas (perTroveGas x gasPrice). Planned gas = batchBaseGas + k x
 * perTroveGas; the plan is ok iff felixProfitCheck passes at it. The estimate (simulation) decides the final gas.
 */
export function buildBatchLiquidationPlan(candidates, {
  branch = null, troveManager = null, gasPriceWei, hypeUsdE18, minProfitUsdE18, batchBaseGas = 150_000, perTroveGas = 320_000,
  maxBatch = 7, maxTxGas = FELIX_SMALL_BLOCK_GAS_CAP, smallBlockCap = FELIX_SMALL_BLOCK_GAS_CAP,
} = {}) {
  const cap = BigInt(Math.min(Number(maxTxGas), Number(smallBlockCap)));
  const live = (candidates || []).filter((c) => c?.liquidatable && c.grossUsdE18 != null)
    .sort((a, b) => (a.grossUsdE18 === b.grossUsdE18 ? (a.icr < b.icr ? -1 : a.icr > b.icr ? 1 : 0) : a.grossUsdE18 > b.grossUsdE18 ? -1 : 1));
  const plan = { ok: false, reason: null, branch, troveManager, troveIds: [], zombies: 0, liquidatable: live.length, skipped: 0, gasUnits: 0n, grossUsdE18: 0n, gasCostUsdE18: 0n, netUsdE18: 0n };
  if (!live.length) return { ...plan, reason: (candidates || []).some((c) => c?.liquidatable) ? "NO_HYPE_PRICE" : "NOTHING_LIQUIDATABLE" };
  const base = BigInt(batchBaseGas);
  const per = BigInt(perTroveGas);
  const byGas = cap > base ? Number((cap - base) / per) : 0;
  const k = Math.min(Math.max(0, Math.floor(maxBatch)), byGas);
  if (k < 1) return { ...plan, reason: "GAS_ABOVE_SMALL_BLOCK_CAP" };
  const hype = BigInt(hypeUsdE18 ?? 0n);
  const marginalUsdE18 = hype > 0n ? ceilDiv(per * BigInt(gasPriceWei) * hype, E18) : null;
  const pick = [];
  for (const c of live) {
    if (pick.length >= k) break;
    if (marginalUsdE18 != null && c.grossUsdE18 > marginalUsdE18) pick.push(c);
  }
  if (!pick.length) return { ...plan, reason: marginalUsdE18 == null ? "NO_HYPE_PRICE" : "BELOW_MIN_PROFIT", skipped: live.length };
  const gasUnits = base + BigInt(pick.length) * per;
  const grossUsdE18 = pick.reduce((s, c) => s + c.grossUsdE18, 0n);
  const check = felixProfitCheck({ grossUsdE18, gasUnits, gasPriceWei, hypeUsdE18: hype, minProfitUsdE18, smallBlockCap: cap });
  return {
    ...plan, ok: check.ok, reason: check.reason, troveIds: pick.map((c) => BigInt(c.troveId)), zombies: pick.filter((c) => c.zombie).length,
    skipped: live.length - pick.length, gasUnits, grossUsdE18, gasCostUsdE18: check.gasCostUsdE18 ?? 0n, netUsdE18: check.netUsdE18 ?? 0n, picked: pick,
  };
}

/** The decoded reason of a reverted eth_call / eth_estimateGas (redacted, then cut). */
export function felixRevertReason(err) {
  const d = revertDataOf(err);
  if (d) {
    try {
      const p = FELIX_IFACE.troveManager.parseError(d) || ERROR_STRING.parseError(d);
      if (p?.name === "Error") return redactUrl(`REVERT: ${p.args[0]}`).slice(0, 120);
      if (p?.name === "Panic") return `PANIC: 0x${BigInt(p.args[0]).toString(16)}`;
      if (p) return p.name;
    } catch {
      // undecodable: the selector below
    }
    return d.slice(0, 10);
  }
  return `NO_REVERT_DATA ${errText(err, 80)}`;
}

const jsonSafe = (v) => JSON.stringify(v, (k, x) => (typeof x === "bigint" ? x.toString() : x));

function planView(p) {
  if (!p) return null;
  return {
    ok: p.ok, reason: p.reason, branch: p.branch, troveManager: p.troveManager, troveIds: (p.troveIds || []).map(String), zombies: p.zombies,
    liquidatable: p.liquidatable, skipped: p.skipped, gasUnits: String(p.gasUnits), grossUsd: e18ToUsd(p.grossUsdE18), gasCostUsd: e18ToUsd(p.gasCostUsdE18, 8),
    netUsd: e18ToUsd(p.netUsdE18),
  };
}

// -------------------------------------------------------------------------------------------------------------
// Keeper (injectable I/O)
// -------------------------------------------------------------------------------------------------------------
export function createFelixKeeper({
  rpc, config, signer = null, provider = null, mids = async () => ({}), stateDir = path.join(ROOT, "state", "paper", "mev_bot"),
  now = () => Date.now(), log = console.log,
}) {
  const say = (m) => {
    try {
      log(redactUrl(String(m)));
    } catch {
      // logging only
    }
  };
  const state = {
    branches: config.branches.map((b) => ({
      ...b, ok: false, reason: b.troveManager && b.priceFeed ? "not verified yet" : "UNSET: set APEX_FELIX_TROVE_MANAGERS (verified on chain)",
      unset: !(b.troveManager && b.priceFeed), checkedAt: 0, troveIds: [], idsAt: 0, count: null, troves: new Map(), lastFullAt: 0,
      priceE18: null, priceSource: null, lastScan: null,
    })),
    armed: false,
    from: config.liquidator || VIRTUAL_LIQUIDATOR,
    bigBlocks: null,
    breaker: new Breaker({
      maxConsecutiveReverts: config.maxConsecutiveReverts,
      maxDailyGasWei: hypeToWei(config.maxDailyGasHype),
      haltFile: path.join(stateDir, "HALT"),
      stateFile: path.join(stateDir, "felix_breaker_state.json"),
      now,
      maxRollingRevertGasUsd: config.maxRollingRevertGasUsd,
      revertWindowS: config.revertWindowS,
      revertCooldownS: config.revertCooldownS,
    }),
    txInFlight: false,
    scans: 0,
    totals: { executed: 0, reverted: 0, simulatedOpportunities: 0, wouldCaptureUsd: 0, liquidatedTroves: 0, zombiesSeen: 0 },
    lastTx: null,
    lastPlan: null,
  };
  const eventsLog = path.join(stateDir, "felix_events.jsonl");
  const statusPath = path.join(stateDir, "felix_keeper_status.json");
  const minProfitUsdE18 = usdToE18(config.minProfitUsd);
  const minDebtWei = ethers.parseUnits(Number(config.minDebtFeusd).toFixed(6), 18);

  /** eth_usingBigBlocks(address) must be false when armed; an RPC without the method is reported and tolerated. */
  async function checkSmallBlocks(address) {
    let r;
    try {
      r = await rpc.call("eth_usingBigBlocks", [address]);
    } catch (err) {
      const unsupported = err?.code === -32601 || /method not found|not supported|unsupported method|does not exist|not available/i.test(String(err?.message || ""));
      if (unsupported && !err?.transport) return { checked: false, reason: "eth_usingBigBlocks is not supported by this RPC" };
      throw new Error(`eth_usingBigBlocks(${address}) failed (${errText(err, 120)}): refusing to arm without knowing the liquidator's block size`);
    }
    if (r === false) return { checked: true, usingBigBlocks: false };
    if (r === true) throw new Error(`liquidator ${address} is on BIG blocks (eth_usingBigBlocks = true): switch it off first (node mev_bot/hl_big_blocks.mjs --off)`);
    throw new Error(`eth_usingBigBlocks(${address}) returned ${errText(JSON.stringify(r), 60)}: refusing to arm`);
  }

  /** A set branch must answer: code at the TroveManager and the PriceFeed, getTroveIdsCount() and a positive price. */
  async function verifyBranch(b) {
    b.checkedAt = now();
    if (b.unset) return b;
    try {
      const [tmCode, pfCode] = await Promise.all([rpc.call("eth_getCode", [b.troveManager, "latest"]), rpc.call("eth_getCode", [b.priceFeed, "latest"])]);
      if (!tmCode || tmCode === "0x") throw new Error(`no code at troveManager ${b.troveManager}`);
      if (!pfCode || pfCode === "0x") throw new Error(`no code at priceFeed ${b.priceFeed}`);
      const res = await readManyMulticall(rpc, [
        ethCall(b.troveManager, FELIX_IFACE.troveManager, "getTroveIdsCount"),
        ethCall(b.priceFeed, FELIX_IFACE.priceFeed, "fetchPrice"),
        ethCall(b.priceFeed, FELIX_IFACE.priceFeed, "lastGoodPrice"),
      ], { chunkSize: config.multicallChunk });
      const count = decodeResult(FELIX_IFACE.troveManager, "getTroveIdsCount", res[0])?.[0];
      if (count == null) throw new Error("getTroveIdsCount() did not decode (not a Liquity V2 TroveManager?)");
      const px = pickPrice(res[1], res[2]);
      if (!px) throw new Error("the price feed returned no usable price");
      Object.assign(b, { ok: true, reason: null });
    } catch (err) {
      Object.assign(b, { ok: false, reason: `UNVERIFIED: ${errText(err, 140)}` });
    }
    return b;
  }

  /** fetchPrice() (the price a liquidation uses) unless it flags an oracle failure or does not decode; else
   * lastGoodPrice(); null when neither gives a positive price (the branch is skipped this scan). */
  function pickPrice(fetchRes, lastRes) {
    const f = decodeResult(FELIX_IFACE.priceFeed, "fetchPrice", fetchRes);
    if (f && !f[1] && BigInt(f[0]) > 0n) return { priceE18: BigInt(f[0]), source: "fetchPrice" };
    if (f && f[1]) return null;                                    // an oracle failure: never liquidate on a failing feed
    const l = decodeResult(FELIX_IFACE.priceFeed, "lastGoodPrice", lastRes)?.[0];
    return l != null && BigInt(l) > 0n ? { priceE18: BigInt(l), source: "lastGoodPrice" } : null;
  }

  async function init() {
    if (config.liveArmed) {
      if (!signer || typeof signer.signTransaction !== "function" || typeof signer.getAddress !== "function") {
        throw new Error("APEX_FELIX_LIVE_ARMED=1 requires a local signing key (APEX_FELIX_KEEPER_KEY)");
      }
      if (!provider) throw new Error("APEX_FELIX_LIVE_ARMED=1 requires the broadcasting provider");
      const me = ethers.getAddress(await signer.getAddress());
      state.bigBlocks = await checkSmallBlocks(me);              // throws unless the liquidator is on small blocks
      state.from = me;
      state.armed = true;
    }
    await Promise.all(state.branches.map((b) => verifyBranch(b)));
    return {
      armed: state.armed, mode: state.armed ? FELIX_MODE_ARMED : FELIX_MODE_DRY_RUN, liquidator: state.from, bigBlocks: state.bigBlocks,
      branches: state.branches.map((b) => ({ branch: b.branch, ok: b.ok, reason: b.reason })),
    };
  }

  async function gasContext(via = rpc) {
    const blk = await via.call("eth_getBlockByNumber", ["latest", false]);
    const baseFeeWei = blk?.baseFeePerGas ? BigInt(blk.baseFeePerGas) : BigInt(await via.call("eth_gasPrice", []));
    const blockGasLimit = smallBlockLimit(blk?.gasLimit ? BigInt(blk.gasLimit) : 0n);
    const gasCap = Math.min(config.maxTxGas, FELIX_SMALL_BLOCK_GAS_CAP, Number((blockGasLimit * 9n) / 10n));
    return {
      blockNumber: blk?.number ? Number(BigInt(blk.number)) : 0,
      headTimestamp: blk?.timestamp ? Number(BigInt(blk.timestamp)) : null,
      baseFeeWei,
      blockGasLimit,
      gasCap,
      fees: feePlan({ baseFeeWei, priorityWei: gweiToWei(config.priorityGwei), maxGasWei: gweiToWei(config.maxGasGwei) }),
    };
  }

  /** eth_call then eth_estimateGas of batchLiquidateTroves(ids) from the liquidator, at "latest". */
  async function simulatePlan(plan, via = rpc) {
    const data = FELIX_IFACE.troveManager.encodeFunctionData("batchLiquidateTroves", [plan.troveIds]);
    const tx = { from: state.from, to: plan.troveManager, data };
    try {
      await via.call("eth_call", [tx, "latest"]);
    } catch (err) {
      return { ok: false, reason: `SIM_REVERT: ${felixRevertReason(err)}` };
    }
    try {
      return { ok: true, estGas: BigInt(await via.call("eth_estimateGas", [tx])), data };
    } catch (err) {
      return { ok: false, reason: `ESTIMATE_FAILED: ${felixRevertReason(err)}` };
    }
  }

  /**
   * Simulate a plan; an estimate above the gas cap shrinks the batch (proportionally, at least one trove fewer) and
   * re-simulates, up to SHRINK_ATTEMPTS times. Then the final profit gate at gas limit = estimate x buffer (capped) and
   * the worst-case maxFeePerGas. Returns { ok, plan, sim, final, reason }.
   */
  async function simulateAndCost(plan, candidates, gctx, hypeUsdE18) {
    let p = plan;
    for (let attempt = 0; attempt <= SHRINK_ATTEMPTS; attempt++) {
      const sim = await simulatePlan(p);
      if (!sim.ok) return { ok: false, plan: p, sim, reason: sim.reason };
      if (sim.estGas > BigInt(gctx.gasCap)) {
        const n = p.troveIds.length;
        if (n <= 1 || attempt === SHRINK_ATTEMPTS) return { ok: false, plan: p, sim, reason: `GAS_ABOVE_SMALL_BLOCK_CAP: estimate ${sim.estGas} > ${gctx.gasCap}` };
        const next = Math.max(1, Math.min(n - 1, Math.floor((n * gctx.gasCap) / Number(sim.estGas))));
        p = buildBatchLiquidationPlan(candidates, { ...planOpts(p.branch, p.troveManager, gctx, hypeUsdE18), maxBatch: next });
        if (!p.ok) return { ok: false, plan: p, sim, reason: p.reason };
        continue;
      }
      if (!gctx.fees.ok) return { ok: false, plan: p, sim, reason: `GAS_CAP: ${gctx.fees.reason}` };
      const buffered = (sim.estGas * BigInt(config.gasBufferBp) + BP - 1n) / BP;
      const gasLimit = buffered < BigInt(gctx.gasCap) ? buffered : BigInt(gctx.gasCap);
      const final = felixProfitCheck({
        grossUsdE18: p.grossUsdE18, gasUnits: gasLimit, gasPriceWei: gctx.fees.maxFeePerGas, hypeUsdE18, minProfitUsdE18, smallBlockCap: gctx.gasCap,
      });
      return { ok: final.ok, plan: p, sim, final, gasLimit, reason: final.ok ? null : `${final.reason}_AFTER_ESTIMATE` };
    }
    return { ok: false, plan: p, reason: "SHRINK_EXHAUSTED" };
  }

  function planOpts(branch, troveManager, gctx, hypeUsdE18) {
    return {
      branch, troveManager, gasPriceWei: gctx.fees.ok ? gctx.fees.maxFeePerGas : gctx.baseFeeWei, hypeUsdE18, minProfitUsdE18,
      batchBaseGas: config.batchBaseGas, perTroveGas: config.perTroveGas, maxBatch: config.maxBatch, maxTxGas: config.maxTxGas, smallBlockCap: gctx.gasCap,
    };
  }

  // ---- send (armed only) --------------------------------------------------------------------------------------
  async function maybeSend(best, hypeUsd, hypeUsdE18) {
    if (!state.armed) return { status: "DRY_RUN_NOT_ARMED" };
    const gate = state.breaker.canBroadcast();
    if (!gate.ok) return { status: "BREAKER_BLOCKED", reason: gate.reason };
    if (state.txInFlight) return { status: "SKIP_TX_IN_FLIGHT" };
    state.txInFlight = true;
    const t0 = now();
    let hash = null;
    let signing = false;
    try {
      const prov = provider;
      const me = state.from;
      // the fresh head, the nonces, the balance and the re-simulation all come from the broadcasting endpoint
      const presend = typeof prov?.send === "function" ? { call: (m, p) => prov.send(m, p) } : rpc;
      let fresh, pending, latest, balance, resim;
      try {
        [fresh, pending, latest, balance, resim] = await Promise.all([
          gasContext(presend), prov.getTransactionCount(me, "pending"), prov.getTransactionCount(me, "latest"), prov.getBalance(me),
          simulatePlan(best.plan, presend),
        ]);
      } catch (err) {
        return { status: "SKIP_PRESEND_READ_ERROR", reason: errText(err, 160) };      // nothing sent, nothing charged
      }
      if (pending !== latest) {
        state.breaker.trip(`BREAKER: Felix liquidator has a pending transaction (nonce ${latest}..${pending - 1}); check the wallet before resuming`);
        return { status: "SKIP_PENDING_NONCE", pending, latest };
      }
      const floorWei = hypeToWei(config.minOperatorHype);
      const balanceWei = BigInt(balance ?? 0n);
      if (balanceWei < floorWei) {
        state.breaker.trip(`BREAKER: Felix liquidator HYPE ${ethers.formatEther(balanceWei)} is below APEX_FELIX_MIN_OPERATOR_HYPE=${config.minOperatorHype}; top up before resuming`);
        return { status: "HALT_OPERATOR_HYPE_FLOOR", balanceHype: ethers.formatEther(balanceWei) };
      }
      const ageS = fresh.headTimestamp == null ? null : Math.floor(now() / 1000) - fresh.headTimestamp;
      if (ageS == null || ageS > config.maxBlockAgeS) return { status: "SKIP_STALE_BLOCK", blockNumber: fresh.blockNumber, ageS };
      if (!fresh.fees.ok) return { status: "SKIP_GAS_CAP", reason: fresh.fees.reason };
      if (!resim.ok) return { status: "SKIP_RESIM_FAILED", reason: resim.reason };
      if (resim.estGas > BigInt(fresh.gasCap)) return { status: "SKIP_GAS_ABOVE_SMALL_BLOCK_CAP", estGas: resim.estGas.toString(), cap: fresh.gasCap };
      const buffered = (resim.estGas * BigInt(config.gasBufferBp) + BP - 1n) / BP;
      const gasLimit = buffered < BigInt(fresh.gasCap) ? buffered : BigInt(fresh.gasCap);
      const fees = fresh.fees;
      const worstGasWei = gasLimit * fees.maxFeePerGas;
      if (balanceWei - worstGasWei < floorWei) {
        return { status: "SKIP_OPERATOR_HYPE_LOW", balanceHype: ethers.formatEther(balanceWei), worstGasHype: ethers.formatEther(worstGasWei) };
      }
      const final = felixProfitCheck({ grossUsdE18: best.plan.grossUsdE18, gasUnits: gasLimit, gasPriceWei: fees.maxFeePerGas, hypeUsdE18, minProfitUsdE18, smallBlockCap: fresh.gasCap });
      if (!final.ok) return { status: `SKIP_${final.reason}`, netUsd: e18ToUsd(final.netUsdE18) };
      const room = state.breaker.room({ gasWei: worstGasWei, priorityWei: gasLimit * fees.maxPriorityFeePerGas });
      if (!room.ok) return { status: "SKIP_DAILY_BUDGET", reason: room.reason };
      // a HALT created (or a trip) while the pre-send reads were in flight still wins
      const gateNow = state.breaker.canBroadcast();
      if (!gateNow.ok) return { status: "BREAKER_BLOCKED", reason: gateNow.reason };
      signing = true;
      const req = {
        type: 2, chainId: CHAIN_ID, to: best.plan.troveManager, data: resim.data, value: 0n, nonce: latest, gasLimit,
        maxFeePerGas: fees.maxFeePerGas, maxPriorityFeePerGas: fees.maxPriorityFeePerGas,
      };
      const signed = await signer.signTransaction(req);               // signed locally: the hash is known first
      hash = ethers.Transaction.from(signed).hash;
      try {
        await prov.broadcastTransaction(signed);
      } catch (err) {
        // "lookup first, never blindly resend": only a lookup that ANSWERS "not known" makes this a plain failed send
        let seen;
        try {
          seen = await prov.getTransaction(hash);
        } catch (lookupErr) {
          state.breaker.record({ status: "AMBIGUOUS_SEND", hypeUsd });
          return { status: "AMBIGUOUS_SEND", txHash: hash, reason: `broadcast failed (${errText(err, 80)}) and the lookup failed (${errText(lookupErr, 60)})` };
        }
        if (!seen) {
          state.breaker.record({ status: "BROADCAST_ERROR", hypeUsd });
          return { status: "BROADCAST_ERROR", reason: errText(err, 160) };
        }
      }
      state.lastTx = { hash, sentAt: new Date(t0).toISOString(), branch: best.plan.branch, troves: best.plan.troveIds.length };
      const rc = await prov.waitForTransaction(hash, 1, config.txTimeoutMs).catch(() => null);
      if (!rc) {
        state.breaker.record({ status: "TX_TIMEOUT", hypeUsd });
        return { status: "TX_TIMEOUT", txHash: hash };
      }
      const effPrice = BigInt(rc.gasPrice ?? rc.effectiveGasPrice ?? fees.maxFeePerGas);
      const gasWei = BigInt(rc.gasUsed) * effPrice;
      const priorityWei = BigInt(rc.gasUsed) * (fees.maxPriorityFeePerGas < effPrice ? fees.maxPriorityFeePerGas : effPrice);
      const status = rc.status === 1 ? "EXECUTED_PROFIT_CAPTURED" : "TX_REVERTED_ONCHAIN";
      state.breaker.record({ status, gasWei, priorityWei, hypeUsd });
      if (rc.status === 1) {
        state.totals.executed += 1;
        state.totals.liquidatedTroves += best.plan.troveIds.length;
      } else state.totals.reverted += 1;
      return { status, txHash: hash, gasUsed: String(rc.gasUsed), gasWei: gasWei.toString(), priorityWei: priorityWei.toString(), latencyMs: now() - t0 };
    } catch (err) {
      if (hash) {
        state.breaker.record({ status: "AMBIGUOUS_SEND", hypeUsd });
        return { status: "AMBIGUOUS_SEND", txHash: hash, reason: errText(err, 160) };
      }
      if (!signing) return { status: "SKIP_PRESEND_READ_ERROR", reason: errText(err, 160) };
      state.breaker.record({ status: "BROADCAST_ERROR", hypeUsd });
      return { status: "BROADCAST_ERROR", reason: errText(err, 160) };
    } finally {
      state.txInFlight = false;
    }
  }

  // ---- one scan -----------------------------------------------------------------------------------------------
  async function refreshTroveIds(b, count) {
    const n = Math.min(Number(count), MAX_TROVES_PER_BRANCH);
    const calls = Array.from({ length: n }, (_, i) => ethCall(b.troveManager, FELIX_IFACE.troveManager, "getTroveFromTroveIdsArray", [i]));
    const res = n ? await readManyMulticall(rpc, calls, { chunkSize: config.multicallChunk }) : [];
    const ids = [];
    let failed = 0;
    for (const r of res) {
      const id = decodeResult(FELIX_IFACE.troveManager, "getTroveFromTroveIdsArray", r)?.[0];
      if (id == null) failed += 1;
      else ids.push(BigInt(id));
    }
    if (failed) {
      // a partial answer never shrinks the known list (the union is kept) and is not a fresh enumeration: the count and
      // the timestamp stay as they were, so the next scan enumerates again
      const known = new Set(b.troveIds.map(String));
      for (const id of ids) {
        if (!known.has(String(id))) {
          b.troveIds.push(id);
          known.add(String(id));
        }
      }
    } else {
      b.troveIds = [...new Map(ids.map((id) => [String(id), id])).values()];
      b.count = Number(count);
      b.idsAt = now();
    }
    const live = new Set(b.troveIds.map(String));
    for (const k of b.troves.keys()) if (!live.has(k)) b.troves.delete(k);
    return { ids: b.troveIds.length, failed, truncated: Number(count) > n };
  }

  async function scanOnce() {
    const t0 = now();
    state.scans += 1;
    let m = {};
    try {
      m = (await mids()) || {};
    } catch {
      m = {};
    }
    const hypeUsd = Number.isFinite(m.HYPE) && m.HYPE > 0 ? m.HYPE : null;
    const hypeUsdE18 = usdToE18(hypeUsd);
    const stageErrors = [];
    // unverified (set) branches are re-checked at most once a minute; unset ones never
    await Promise.all(state.branches.filter((b) => !b.ok && !b.unset && now() - b.checkedAt >= BRANCH_RECHECK_MS).map((b) => verifyBranch(b)));
    const gctx = await gasContext();
    const live = state.branches.filter((b) => b.ok);

    // round A: price + trove count of every verified branch, one Multicall3 pass
    const headReqs = live.flatMap((b) => [
      ethCall(b.priceFeed, FELIX_IFACE.priceFeed, "fetchPrice"),
      ethCall(b.priceFeed, FELIX_IFACE.priceFeed, "lastGoodPrice"),
      ethCall(b.troveManager, FELIX_IFACE.troveManager, "getTroveIdsCount"),
    ]);
    const head = headReqs.length ? await readManyMulticall(rpc, headReqs, { chunkSize: config.multicallChunk }) : [];
    const ready = [];
    for (const [i, b] of live.entries()) {
      const px = pickPrice(head[3 * i], head[3 * i + 1]);
      const count = decodeResult(FELIX_IFACE.troveManager, "getTroveIdsCount", head[3 * i + 2])?.[0];
      b.priceE18 = px?.priceE18 ?? null;
      b.priceSource = px?.source ?? null;
      if (!px || count == null) {
        b.lastScan = { skipped: !px ? "PRICE_UNAVAILABLE" : "TROVE_COUNT_UNREADABLE" };
        continue;
      }
      if (b.count !== Number(count) || now() - b.idsAt >= config.idsEveryMs) {
        try {
          b.lastIds = await refreshTroveIds(b, count);
        } catch (err) {
          stageErrors.push({ stage: `ids:${b.branch}`, error: errText(err, 140) });
        }
      }
      ready.push(b);
    }

    // round B: the four reads of every trove due this scan, every branch in one Multicall3 pass
    const due = ready.map((b) => {
      const full = now() - b.lastFullAt >= config.fullEveryMs;
      const ids = full ? b.troveIds : b.troveIds.filter((id) => {
        const last = b.troves.get(String(id));
        return !last || last.atRisk || last.liquidatable || last.reason === "TROVE_UNREADABLE" || last.reason === "ICR_MISMATCH";
      });
      return { b, full, ids };
    });
    const reads = due.flatMap(({ b, ids }) => encodeTroveReadCalls(b.troveManager, ids, b.priceE18));
    let res = [];
    try {
      res = reads.length ? await readManyMulticall(rpc, reads, { chunkSize: config.multicallChunk }) : [];
    } catch (err) {
      stageErrors.push({ stage: "troves", error: errText(err, 140) });
      res = reads.map(() => ({ ok: false, error: { message: "read failed" } }));
    }
    let offset = 0;
    const plans = [];
    const branchViews = [];
    for (const { b, full, ids } of due) {
      const rows = decodeTroveReads(ids, res.slice(offset, offset + ids.length * TROVE_READS_PER_TROVE));
      offset += ids.length * TROVE_READS_PER_TROVE;
      const ctx = {
        priceE18: b.priceE18, hypeUsdE18, minDebtWei, gasCompWei: config.gasCompWei, collCompBp: config.collCompBp,
        collCompCapRaw: collCompCapRaw(config.collCompCapUnits, b.collDecimals), atRiskMarginBp: config.atRiskMarginBp,
      };
      const evals = rows.map((r) => evaluateTroveCandidate(r, b, ctx));
      for (const e of evals) b.troves.set(String(e.troveId), { atRisk: Boolean(e.atRisk), liquidatable: e.liquidatable, reason: e.reason, icrBp: e.icrBp ?? null, zombie: e.zombie });
      if (full) b.lastFullAt = now();
      const zombies = evals.filter((e) => e.zombie);
      state.totals.zombiesSeen = Math.max(state.totals.zombiesSeen, zombies.length);
      const plan = buildBatchLiquidationPlan(evals, planOpts(b.branch, b.troveManager, gctx, hypeUsdE18));
      plans.push({ plan, evals });
      const healthy = evals.filter((e) => e.icrBp != null && !e.liquidatable && e.reason === "HEALTHY").sort((x, y) => x.icrBp - y.icrBp)[0];
      b.lastScan = { full, read: ids.length, unreadable: evals.filter((e) => e.reason === "TROVE_UNREADABLE").length };
      branchViews.push({
        branch: b.branch, troves: b.troveIds.length, read: ids.length, full, priceUsd: e18ToUsd(b.priceE18), priceSource: b.priceSource,
        liquidatable: evals.filter((e) => e.liquidatable).length, zombies: zombies.length, zombiesLiquidatable: zombies.filter((e) => e.liquidatable).length,
        unreadable: b.lastScan.unreadable, mismatched: evals.filter((e) => e.reason === "ICR_MISMATCH").length,
        closest: healthy ? { troveId: String(healthy.troveId), icrBp: healthy.icrBp, mcrBp: b.mcrBp } : null,
        plan: planView(plan),
      });
    }

    // simulate the best plans (highest planned net first) until one passes; send it only when armed
    const ordered = plans.filter((x) => x.plan.ok).sort((x, y) => (x.plan.netUsdE18 > y.plan.netUsdE18 ? -1 : x.plan.netUsdE18 < y.plan.netUsdE18 ? 1 : 0));
    let chosen = null;
    const tried = [];
    for (const x of ordered.slice(0, 3)) {
      let r;
      try {
        r = await simulateAndCost(x.plan, x.evals, gctx, hypeUsdE18);
      } catch (err) {
        r = { ok: false, plan: x.plan, reason: `SIM_ERROR: ${errText(err, 120)}` };
      }
      tried.push({ branch: x.plan.branch, ok: r.ok, reason: r.reason, estGas: r.sim?.estGas != null ? String(r.sim.estGas) : null, netUsd: e18ToUsd(r.final?.netUsdE18) });
      if (r.ok) {
        chosen = r;
        break;
      }
    }
    let execution = null;
    if (chosen) {
      state.totals.simulatedOpportunities += 1;
      if (!state.armed) state.totals.wouldCaptureUsd = +(state.totals.wouldCaptureUsd + e18ToUsd(chosen.final.netUsdE18)).toFixed(6);
      execution = await maybeSend(chosen, hypeUsd, hypeUsdE18);
    }
    state.lastPlan = chosen ? planView(chosen.plan) : null;
    const gate = state.breaker.canBroadcast();
    const event = {
      asOfUtc: new Date(now()).toISOString(),
      mode: state.armed ? FELIX_MODE_ARMED : FELIX_MODE_DRY_RUN,
      kitVersion: FELIX_KIT_VERSION,
      liveBroadcast: Boolean(execution?.txHash),
      chainId: CHAIN_ID,
      blockNumber: gctx.blockNumber,
      gasGwei: +(Number(gctx.baseFeeWei) / 1e9).toFixed(6),
      gasCap: gctx.gasCap,
      latencyMs: now() - t0,
      usdPricesOk: hypeUsd != null,
      branches: branchViews,
      skippedBranches: state.branches.filter((b) => !b.ok || b.lastScan?.skipped).map((b) => ({ branch: b.branch, reason: b.ok ? b.lastScan.skipped : b.reason })),
      opportunity: chosen ? { ...planView(chosen.plan), estGas: String(chosen.sim.estGas), gasLimit: String(chosen.gasLimit), netUsdAfterEstimate: e18ToUsd(chosen.final.netUsdE18) } : null,
      tried,
      executionResult: execution,
      breaker: gate.ok ? "OK" : gate.reason,
      breakerDetail: state.breaker.snapshot(),
      stageErrors,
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
      fs.appendFileSync(eventsLog, redactUrl(jsonSafe(ev)) + "\n", "utf-8");
    } catch (err) {
      say(`[felix] event log write failed: ${errText(err, 160)}`);
    }
  }

  function writeStatus(ev) {
    const st = {
      asOfUtc: ev.asOfUtc, mode: ev.mode, kitVersion: FELIX_KIT_VERSION, armed: state.armed, liquidator: state.from, liveBroadcast: ev.liveBroadcast,
      lastBlock: ev.blockNumber, latencyMs: ev.latencyMs, scans: state.scans, breaker: ev.breaker, breakerDetail: state.breaker.snapshot(),
      branches: state.branches.map((b) => ({
        branch: b.branch, troveManager: b.troveManager || null, priceFeed: b.priceFeed || null, mcrBp: b.mcrBp, collDecimals: b.collDecimals,
        ok: b.ok, reason: b.reason, troves: b.troveIds.length, priceUsd: e18ToUsd(b.priceE18), priceSource: b.priceSource, lastScan: b.lastScan,
      })),
      lastPlan: state.lastPlan, lastTx: state.lastTx, totals: state.totals, bigBlocks: state.bigBlocks,
      dailyGasHype: Number(state.breaker.dailyGasWei) / 1e18,
      policy: {
        minProfitUsd: config.minProfitUsd, minDebtFeusd: config.minDebtFeusd, gasCompWei: config.gasCompWei.toString(), collCompBp: config.collCompBp,
        collCompCapUnits: config.collCompCapUnits, maxTxGas: config.maxTxGas, smallBlockCap: FELIX_SMALL_BLOCK_GAS_CAP, maxBatch: config.maxBatch,
        priorityGwei: config.priorityGwei, maxGasGwei: config.maxGasGwei, minOperatorHype: config.minOperatorHype,
        maxRollingRevertGasUsd: config.maxRollingRevertGasUsd, revertWindowS: config.revertWindowS, maxConsecutiveReverts: config.maxConsecutiveReverts,
        revertCooldownS: config.revertCooldownS, maxDailyGasHype: config.maxDailyGasHype, maxBlockAgeS: config.maxBlockAgeS,
      },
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

  return { init, scanOnce, state, simulatePlan, simulateAndCost, maybeSend, gasContext, verifyBranch, checkSmallBlocks, refreshTroveIds, say };
}

// -------------------------------------------------------------------------------------------------------------
// CLI
// -------------------------------------------------------------------------------------------------------------
async function verifiedEndpoints(urls, say) {
  const ok = [];
  for (const u of urls) {
    try {
      const id = Number(BigInt(await makeRpc(u, { retries: 1, timeoutMs: 6000 }).call("eth_chainId", [])));
      if (id === CHAIN_ID) ok.push(u);
      else say(`[felix v2.4] RPC ${u} is chain ${id}, not ${CHAIN_ID}: not used`);
    } catch (err) {
      say(`[felix v2.4] RPC ${u} did not answer eth_chainId (${errText(err, 120)}): not used`);
    }
  }
  return ok;
}

function felixKey(env) {
  const raw = String(env.APEX_FELIX_KEEPER_KEY || "").trim();
  const k = raw.startsWith("0x") ? raw : `0x${raw}`;
  return /^0x[0-9a-fA-F]{64}$/.test(k) ? k : null;
}

async function main() {
  const say = (msg) => console.log(redactUrl(String(msg)));
  const warn = (msg) => console.error(redactUrl(String(msg)));
  process.on("unhandledRejection", (err) => {
    warn(`[FATAL unhandled rejection] ${errText(err, 300)}`);
    process.exit(1);
  });
  try {
    const envFile = path.join(path.dirname(fileURLToPath(import.meta.url)), ".env");
    if (fs.existsSync(envFile)) (await import("dotenv")).config({ path: envFile, quiet: true });
  } catch {
    // the dry run works without dotenv
  }
  const args = process.argv.slice(2);
  const runOnce = args.includes("--once");
  const pollIdx = args.indexOf("--poll-ms");
  const pollMs = pollIdx >= 0 ? Math.max(250, parseInt(args[pollIdx + 1] || "1000", 10) || 1000) : 1000;

  const config = loadFelixConfig(process.env);
  if (config.liveArmed) assertLaunchLockIntact({ requireArtifact: false });
  const rpcUrls = rpcUrlsFromEnv(process.env);
  const urls = await verifiedEndpoints(rpcUrls, say);
  if (!urls.length) throw new Error(`no RPC endpoint answered chain ${CHAIN_ID} (${rpcUrls.map(redactUrl).join(", ")})`);
  const rpc = urls.length > 1
    ? makeFailoverRpc(urls, { retries: 1, timeoutMs: 4000, onSwitch: (s) => say(`[felix v2.4] RPC failover ${s.from} -> ${s.to} (${s.reason})`) })
    : makeRpc(urls[0]);

  let signer = null;
  let provider = null;
  if (config.liveArmed) {
    const key = felixKey(process.env);
    if (!key) throw new Error("APEX_FELIX_LIVE_ARMED=1 requires APEX_FELIX_KEEPER_KEY (a fresh gas-only hot wallet)");
    provider = new ethers.JsonRpcProvider(urls[0], CHAIN_ID, { staticNetwork: true, cacheTimeout: -1 });
    signer = new ethers.Wallet(key, provider);
    say(`[felix v2.4] transactions go through ${urls[0]} only`);
  }
  let midsCache = { at: 0, value: {} };
  const mids = async () => {
    if (Date.now() - midsCache.at < 15_000) return midsCache.value;
    midsCache = { at: Date.now(), value: await fetchHlMids() };
    return midsCache.value;
  };
  const keeper = createFelixKeeper({ rpc, config, signer, provider, mids, log: say });
  const info = await keeper.init();
  say(`[felix v2.4] ${info.mode} liquidator=${info.liquidator}${info.bigBlocks ? ` | big blocks: ${info.bigBlocks.checked ? "small blocks" : info.bigBlocks.reason}` : ""}`);
  for (const b of info.branches) say(`[felix v2.4] branch ${b.branch}: ${b.ok ? "verified" : b.reason}`);
  const report = (ev) => say(
    `[#${ev.blockNumber} ${ev.gasGwei} gwei ${ev.latencyMs}ms ${ev.mode}] ` +
      (ev.branches.map((b) => `${b.branch}:${b.troves}tr/${b.liquidatable}liq/${b.zombies}zmb`).join(" ") || "no verified branch") +
      (ev.opportunity ? ` plan=${ev.opportunity.branch} x${ev.opportunity.troveIds.length} net=$${ev.opportunity.netUsdAfterEstimate}` : "") +
      (ev.executionResult ? ` exec=${ev.executionResult.status}` : "") +
      (ev.breaker !== "OK" ? ` BREAKER=${ev.breaker}` : ""),
  );
  if (runOnce) {
    report(await keeper.scanOnce());
    return;
  }
  const runner = createCoalescedRunner(async () => report(await keeper.scanOnce()), { onError: (err) => warn(`[felix scan err] ${errText(err, 200)}`) });
  say(`[felix v2.4] HTTP poll every ${pollMs} ms`);
  for (;;) {
    await runner.trigger();
    await sleep(pollMs);
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch((err) => {
    console.error(redactUrl(`[FATAL] ${errText(err, 300)}`));
    process.exit(1);
  });
}
