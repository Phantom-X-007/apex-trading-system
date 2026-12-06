/**
 * APEX MEV kit v2.4 — Felix CDP (feUSD, a Liquity V2 fork on HyperEVM chain 999) direct-EOA liquidation and zombie-trove
 * keeper. No flash loan, no trading collateral, no contract: the keeper's own EOA calls the branch TroveManager's
 * batchLiquidateTroves(uint256[]) and receives, per liquidated trove, the collateral gas compensation (0.5 % of the
 * trove's collateral, capped: APEX_FELIX_COLL_COMP_BP / APEX_FELIX_COLL_COMP_CAP). Felix sets ETH_GAS_COMPENSATION = 0
 * (felix-contracts Constants.sol), so APEX_FELIX_GAS_COMP_WEI defaults to 0: no phantom gas compensation is ever
 * counted. The sealed executor is not used and its bytecode is unchanged.
 *
 * Zombie troves: a redemption that leaves a trove's debt below MIN_DEBT turns it into a zombie (status 4). Zombies drop
 * out of SortedTroves, so frontends that walk the sorted list never show them, but they stay in the TroveManager's
 * trove-id array and remain liquidatable once ICR < MCR. This keeper enumerates that array
 * (getTroveIdsCount / getTroveFromTroveIdsArray), so zombies are read like every other trove.
 *
 * Per scan (Multicall3 aggregate3 through readManyMulticall):
 *   round A  every verified branch, in one pass: PriceFeed.fetchPrice(), then POSITIVE proofs that the branch and its
 *            oracle are live: TroveManager.shutdownTime() == 0, BorrowerOperations.isTemporaryShutdown() == false
 *            (an oracle failure sets it while shutdownTime stays 0), and, where the feed exposes it, the feed's own
 *            state (an LST feed's priceSource() == 0 = primary; a checked legacy feed's priceFeedDisabled() == false;
 *            see "Feed kinds" below), plus getTroveIdsCount(). A
 *            disabled Felix feed answers fetchPrice() with (lastGoodPrice, false), so the failure flag alone proves
 *            nothing: any failed proof or unreadable answer skips the branch (BRANCH_SHUTDOWN /
 *            BRANCH_TEMPORARY_SHUTDOWN / PRICE_FEED_DISABLED / PRICE_UNAVAILABLE); there is no lastGoodPrice fallback.
 *            The same four reads run at verification and on the broadcast endpoint right before signing. The id list
 *            is re-enumerated when the count changes and every APEX_FELIX_IDS_EVERY_MS
 *   round B  getCurrentICR(id, price) + getLatestTroveData(id) (the deployed Felix ABI: entireDebt / entireColl from the
 *            LatestTroveData tuple) + getTroveStatus(id): every trove every APEX_FELIX_FULL_EVERY_MS, the at-risk ones
 *            (ICR < MCR + APEX_FELIX_AT_RISK_MARGIN_BP, or never read) every scan
 *   plan     evaluateTroveCandidate (exact BigInt; strict ICR < MCR; status ACTIVE or ZOMBIE) and
 *            buildBatchLiquidationPlan (highest reward first; planned gas within the 2,500,000 small-block cap)
 *   simulate eth_call + eth_estimateGas of batchLiquidateTroves(ids) from the liquidator (an estimate above the cap
 *            shrinks the batch), then the PROCEEDS PROBE: one Multicall3 eth_call that reads the collateral / WHYPE /
 *            native balances, liquidates, and reads them again, so only proceeds the chain actually pays (Felix can
 *            skip troves inside a batch) are counted: verified gross = min(planned, simulated); the profit gate is
 *            verified gross - gasLimit x worst-case maxFeePerGas >= APEX_FELIX_MIN_PROFIT_USD
 *   send     only when ARMED (below); otherwise DRY_RUN_NOT_ARMED and nothing is signed
 *
 * Safety (each a hard gate; the defaults ship DISARMED):
 *   - APEX_FELIX_LIVE_ARMED=1 is required to sign anything (default 0: mode DRY_RUN_FELIX_KEEPER; the key is not read).
 *     Armed, the launch lock must be intact and eth_usingBigBlocks(liquidator) must answer exactly `false` on the
 *     BROADCAST endpoint at startup AND before every send (an error, `true`, an unsupported method or any other answer
 *     refuses: fail closed)
 *   - every send re-reads, through the broadcast endpoint at "latest": the head (APEX_FELIX_MAX_BLOCK_AGE_S), both
 *     nonces, the balance, a fresh healthy fetchPrice(), every batch trove's state (still liquidatable at that price),
 *     the eth_call + estimate, and the proceeds probe; the profit gate runs on those numbers
 *   - liquidator HYPE floor: max(APEX_FELIX_MIN_OPERATOR_HYPE, 0.15 HYPE) in exact wei: no setting lowers it below 0.15
 *   - kill switches: the kit's Breaker (felix_breaker_state.json: rolling revert gas, consecutive reverts, daily gas)
 *     writes its OWN trips to state/paper/mev_bot/felix_HALT (delete it to resume), so a Felix revert never stops the
 *     arbitrage keeper; state/paper/mev_bot/HALT (the arbitrage keeper's, the owner's mev_bot kill switch) and the
 *     fleet's state/paper/GLOBAL_HALT stop it too and are only ever read. The halt files AND the persisted breaker
 *     state (re-read and validated from disk) are checked again AFTER signing, right before the broadcast
 *   - the all-in fee (base fee + bid) never exceeds APEX_FELIX_MAX_GAS_GWEI (default 500, the arbitrage keeper's
 *     crash-day cap): the bid gets only the headroom under it
 *   - every mined (or reconciled) transaction is charged to the breaker exactly once by its hash, and its pending
 *     record is removed only once that charge is on disk (otherwise: HALT, record kept, charged on recovery)
 *   - durable pending lock: the signed transaction's hash, nonce, branch and troves are written atomically to
 *     felix_pending_tx.json BEFORE eth_sendRawTransaction. A send error whose lookup does not find the transaction, a
 *     failed lookup, or no receipt in time is AMBIGUOUS_SEND / TX_TIMEOUT: the breaker writes the HALT and the record
 *     stays; every further send is refused until the record reconciles on chain (a receipt for its hash, or a mined
 *     nonce strictly above its nonce). A record that cannot be written means nothing is sent; a corrupt one blocks
 *   - logs, events and status: untrusted RPC / revert text is reduced to a structured code plus a sanitized detail
 *     (sanitizeLogText: URLs, bearer / API tokens, key=value credentials and 64-hex literals scrubbed); no env value is
 *     echoed
 *
 * Telemetry: state/paper/mev_bot/felix_keeper_status.json (atomic temp + rename) and state/paper/mev_bot/felix_events.jsonl
 * (rotated to .1 above APEX_FELIX_LOG_MAX_BYTES).
 *
 * Branches: APEX_FELIX_TROVE_MANAGERS, a JSON array of { branch, addressesRegistry, collDecimals, mcrBp, troveManager?,
 * priceFeed?, collToken? } or a comma-separated list of branch:addressesRegistry:decimals:mcrBp[:troveManager:priceFeed:
 * collToken] (the last three optional, each may be empty). Default: WHYPE, UBTC, kHYPE and UETH descriptors with no
 * addresses (each is skipped, fail closed, until the owner sets the branch's verified AddressesRegistry). Every branch
 * is verified FROM its AddressesRegistry: troveManager(), borrowerOperations(), activePool(), priceFeed() and
 * collToken() must each be non-zero with code; a configured troveManager / priceFeed / collToken must equal them
 * exactly; ActivePool.collToken() must equal the registry's collToken() (the PAYOUT token: Felix's UBTC branch pays
 * the 18-decimal feUBTC wrapper, not 8-decimal UBTC) and its decimals() must be an integer in [1, 18] equal to the
 * configured decimals. Anything else keeps the branch off (*_UNVERIFIED / *_MISMATCH / COLL_DECIMALS_MISMATCH).
 *
 * Feed kinds: priceSource() answers -> "lst" (must read 0 = primary); else priceFeedDisabled() answers ->
 * "legacy_checked" (must read false); else -> "legacy_unverified_enabled". WHYPE, UBTC and UETH can send only when
 * fetchPrice() matches HyperCore's oraclePx within the configured band and the exact batch succeeds in eth_call.
 * Other unverifiable legacy feeds remain dry-run only.
 *
 * Untrusted text is never persisted: RPC failures and reverts are recorded as allowlisted codes only (RPC_*,
 * REVERT_ERROR_STRING, REVERT_PANIC_0x.., REVERT_SELECTOR_0x........, REVERT_<an error of this ABI>), and a HALT file's
 * text is reported as HALT_FILE_PRESENT.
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
  CHAIN_ID, ROOT, TOKENS, MULTICALL3, makeRpc, makeFailoverRpc, rpcUrlsFromEnv, redactUrl, sanitizeLogText, createCoalescedRunner,
  sleep, fetchHlMids, readManyMulticall, hasMulticall3, ethCall, decodeResult, readOperatorGas,
} from "./hyperevm_common.mjs";
import { Breaker, feePlan, priorityBid, smallBlockLimit } from "./keeper_engine.mjs";
import { assertLaunchLockIntact } from "./verify_launch_lock.mjs";

export const FELIX_KIT_VERSION = 2.4;
export const FELIX_SMALL_BLOCK_GAS_CAP = 2_500_000;         // a liquidation's gas limit never exceeds this (small block: 3M)
export const FELIX_MIN_OPERATOR_FLOOR_WEI = 150_000_000_000_000_000n;   // 0.15 HYPE: the liquidator floor no setting lowers
export const FELIX_MODE_DRY_RUN = "DRY_RUN_FELIX_KEEPER";
export const FELIX_MODE_ARMED = "LIVE_ARMED_FELIX_DIRECT_EOA";
export const TROVE_READS_PER_TROVE = 3;
export const PENDING_TX_SCHEMA = "APEX_FELIX_PENDING_TX_V1";
// Liquity V2 TroveManager.Status
export const TROVE_STATUS = Object.freeze({ NON_EXISTENT: 0, ACTIVE: 1, CLOSED_BY_OWNER: 2, CLOSED_BY_LIQUIDATION: 3, ZOMBIE: 4 });
// The dry-run liquidator (no key, no balance): eth_call / eth_estimateGas only
export const VIRTUAL_LIQUIDATOR = "0x00000000000000000000000000000000a9e7fe11";
const E18 = 10n ** 18n;
const BP = 10_000n;
const MAX_TROVES_PER_BRANCH = 20_000;
const BRANCH_RECHECK_MS = 60_000;
const SHRINK_ATTEMPTS = 3;
const PROBE_GAS = 12_000_000;                                 // the proceeds probe's eth_call gas (a 2.5M batch + 6 reads)

export const FELIX_IFACE = Object.freeze({
  // The deployed Felix (Liquity V2) TroveManager: getLatestTroveData(uint256) returns the LatestTroveData struct
  // (getTroveEntireDebt / getTroveEntireColl do not exist on it and revert)
  troveManager: new ethers.Interface([
    "function getTroveIdsCount() view returns (uint256)",
    "function getTroveFromTroveIdsArray(uint256 _index) view returns (uint256)",
    "function getCurrentICR(uint256 _troveId, uint256 _price) view returns (uint256)",
    "function getLatestTroveData(uint256 _troveId) view returns ((uint256 entireDebt,uint256 entireColl,uint256 redistDebtGain,uint256 redistCollGain,uint256 accruedInterest,uint256 recordedDebt,uint256 annualInterestRate,uint256 weightedRecordedDebt,uint256 accruedBatchManagementFee,uint256 lastInterestRateAdjTime) trove)",
    "function getTroveStatus(uint256 _troveId) view returns (uint8)",
    "function shutdownTime() view returns (uint256)",
    "function batchLiquidateTroves(uint256[] _troveArray)",
    "error NothingToLiquidate()",
    "error EmptyData()",
  ]),
  priceFeed: new ethers.Interface([
    "function fetchPrice() returns (uint256 price, bool newOracleFailureDetected)",
    "function priceSource() view returns (uint8)",              // LST feeds (RedStonePriceFeedBaseLst): 0 = primary
    "function priceFeedDisabled() view returns (bool)",         // legacy feeds (MainnetPriceFeedBase)
  ]),
  // ActivePool and AddressesRegistry: the branch's collateral (payout) token
  collSource: new ethers.Interface(["function collToken() view returns (address)"]),
  // The branch AddressesRegistry: the source of truth every branch is verified from
  addressesRegistry: new ethers.Interface([
    "function troveManager() view returns (address)",
    "function borrowerOperations() view returns (address)",
    "function activePool() view returns (address)",
    "function priceFeed() view returns (address)",
    "function collToken() view returns (address)",
  ]),
  borrowerOperations: new ethers.Interface(["function isTemporaryShutdown() view returns (bool)"]),
  multicall3: new ethers.Interface([
    "function aggregate3((address target,bool allowFailure,bytes callData)[] calls) payable returns ((bool success,bytes returnData)[] returnData)",
    "function getEthBalance(address addr) view returns (uint256 balance)",
  ]),
  erc20: new ethers.Interface(["function balanceOf(address owner) view returns (uint256)", "function decimals() view returns (uint8)"]),
});
// Felix feed kinds, told apart at verification: an LST feed (RedStonePriceFeedBaseLst) answers priceSource()
// (0 = primary, 1 = canonical fallback, 2 = lastGoodPrice: only 0 is usable); a legacy feed (MainnetPriceFeedBase)
// reverts priceSource() and answers priceFeedDisabled() (only false is usable). A disabled feed's fetchPrice() answers
// (lastGoodPrice, false), so the failure flag alone never proves a healthy price.
export const FEED_KIND = Object.freeze({ LST: "lst", LEGACY_CHECKED: "legacy_checked", LEGACY_UNVERIFIED_ENABLED: "legacy_unverified_enabled" });
// These feeds prove their enabled state directly. The named HyperCore branches also have an independent price gate.
export const SEND_ELIGIBLE_FEED_KINDS = Object.freeze([FEED_KIND.LST, FEED_KIND.LEGACY_CHECKED]);
export const LEGACY_FEED_BLOCK_REASON = "LEGACY_FEED_ENABLED_UNVERIFIABLE";
export const PRICE_SOURCE_PRIMARY = 0n;
// The standard Solidity Panic(uint256) codes; any other argument is reported as REVERT_PANIC_UNKNOWN (never echoed)
export const STANDARD_PANIC_CODES = Object.freeze([0x00, 0x01, 0x11, 0x12, 0x21, 0x22, 0x31, 0x32, 0x41, 0x51]);
const STANDARD_PANICS = new Set(STANDARD_PANIC_CODES.map((c) => BigInt(c)));
const ERROR_STRING = new ethers.Interface(["error Error(string)", "error Panic(uint256)"]);

// Felix HyperEVM branches (research: apex/felix_cdp_liquidation_watcher.py). Addresses are left UNSET on purpose: a
// branch is scanned only once the owner sets addresses verified on chain (APEX_FELIX_TROVE_MANAGERS). Every branch's
// payout token is resolved on chain (collToken null here): Liquity V2 collateral is 18-decimal, so the UBTC branch pays
// the 18-decimal feUBTC wrapper. The registry and ActivePool must agree on the actual payout token.
export const DEFAULT_FELIX_BRANCHES = Object.freeze([
  Object.freeze({ branch: "WHYPE", addressesRegistry: "", troveManager: "", priceFeed: "", collDecimals: 18, mcrBp: 12_000, collToken: null, collCompCap: 200 }),
  Object.freeze({ branch: "UBTC", addressesRegistry: "", troveManager: "", priceFeed: "", collDecimals: 18, mcrBp: 11_000, collToken: null, collCompCap: 2 }),
  Object.freeze({ branch: "kHYPE", addressesRegistry: "", troveManager: "", priceFeed: "", collDecimals: 18, mcrBp: 12_000, collToken: null, collCompCap: 200 }),
  Object.freeze({ branch: "UETH", addressesRegistry: "", troveManager: "", priceFeed: "", collDecimals: 18, mcrBp: 11_000, collToken: null, collCompCap: 2 }),
]);

const CORE_ORACLE = "0x0000000000000000000000000000000000000807";
// HyperCore perp asset index and szDecimals. oraclePx uses 6 - szDecimals decimal places.
const CORE_ASSETS = new Map([["WHYPE", [159, 2]], ["HYPE", [159, 2]], ["UBTC", [0, 5]], ["UETH", [1, 4]]]);

export async function checkCoreOracle(rpc, branch, priceE18, bandBp) {
  const asset = CORE_ASSETS.get(branch.toUpperCase());
  if (!asset || !(priceE18 > 0n)) return false;
  const [id, szDecimals] = asset;
  try {
    const data = await rpc.call("eth_call", [{ to: CORE_ORACLE, data: ethers.toBeHex(id, 32) }, "latest"]);
    if (typeof data !== "string" || !/^0x0{48}[0-9a-f]{16}$/i.test(data)) return false;
    const oracle = BigInt(data) * 10n ** BigInt(12 + szDecimals);
    const deviation = maxBig(oracle, priceE18) - minBig(oracle, priceE18);
    return oracle > 0n && deviation * BP <= oracle * BigInt(bandBp);
  } catch {
    return false;
  }
}

// -------------------------------------------------------------------------------------------------------------
// Untrusted text: allowlisted codes only
// -------------------------------------------------------------------------------------------------------------
/** A short, scrubbed form of untrusted text for diagnostics that are NOT persisted (sanitizeLogText, then every run of
 * 20+ token characters masked, then cut). The keeper's logs, events and status never carry untrusted text at all. */
export function safeDetail(text, max = 60) {
  const s = sanitizeLogText(typeof text === "string" ? text : (text?.shortMessage || text?.message || String(text ?? "")));
  return s.replace(/[A-Za-z0-9+/=_-]{20,}/g, "***").replace(/\s+/g, " ").trim().slice(0, max);
}

// Every code an untrusted RPC failure can become (nothing else from an RPC message is ever recorded)
export const RPC_ERROR_CODES = Object.freeze([
  "RPC_TRANSPORT_ERROR", "RPC_BAD_RESPONSE", "RPC_METHOD_NOT_FOUND", "RPC_RATE_LIMITED", "RPC_CALL_REVERTED", "RPC_TIMEOUT", "RPC_ERROR",
]);

/** An allowlisted code for an RPC / transport failure: the message is only classified, never copied. */
export function felixErrorCode(err) {
  const msg = String(err?.shortMessage || err?.message || err || "");
  if (err?.transport) return err.network ? "RPC_TRANSPORT_ERROR" : "RPC_BAD_RESPONSE";
  if (err?.code === -32601 || /method not found|not supported|unsupported method|does not exist/i.test(msg)) return "RPC_METHOD_NOT_FOUND";
  if (err?.code === -32005 || err?.code === 429 || /rate limit/i.test(msg)) return "RPC_RATE_LIMITED";
  if (err?.code === 3 || /revert/i.test(msg)) return "RPC_CALL_REVERTED";
  if (/timeout|timed out|abort/i.test(msg)) return "RPC_TIMEOUT";
  if (/ECONNREFUSED|ENOTFOUND|ECONNRESET|EAI_AGAIN|socket|network|fetch failed/i.test(msg)) return "RPC_TRANSPORT_ERROR";
  return "RPC_ERROR";
}

/** The only form an untrusted error takes in this keeper's logs, events and status: its allowlisted code. */
export function felixErr(err) {
  return felixErrorCode(err);
}

const OWN_ERRORS = new Set(FELIX_IFACE.troveManager.fragments.filter((f) => f.type === "error").map((f) => f.name));

/** Revert data from the error's structured fields only (never hex scraped out of a message string). */
function structuredRevertData(err) {
  let e = err;
  for (let i = 0; i < 6 && e; i++) {
    for (const d of [e.data, e?.data?.data, e?.info?.error?.data, e?.error?.data]) {
      if (typeof d === "string" && /^0x[0-9a-fA-F]{8,}$/.test(d)) return d;
    }
    e = e.error || e.info?.error || e.cause;
  }
  return null;
}

/**
 * The reason of a reverted eth_call / eth_estimateGas, as an allowlisted code only: REVERT_<name> for an error of this
 * ABI, REVERT_PANIC_0x<one of the 10 standard codes> (else REVERT_PANIC_UNKNOWN), REVERT_ERROR_STRING (the string itself is untrusted and dropped), REVERT_SELECTOR_0x<4
 * bytes> for anything else, RPC_CALL_REVERTED / an RPC code without revert data.
 */
export function felixRevertReason(err) {
  const d = structuredRevertData(err);
  if (d) {
    let p = null;
    try {
      p = FELIX_IFACE.troveManager.parseError(d) || ERROR_STRING.parseError(d);
    } catch {
      p = null;
    }
    if (p?.name === "Error") return "REVERT_ERROR_STRING";
    if (p?.name === "Panic") {
      let code = null;
      try {
        code = BigInt(p.args[0]);
      } catch {
        code = null;
      }
      // only the 10 standard codes are named: any other 32-byte argument could carry data, so it is never echoed
      return code != null && STANDARD_PANICS.has(code) ? `REVERT_PANIC_0x${code.toString(16).padStart(2, "0")}` : "REVERT_PANIC_UNKNOWN";
    }
    if (p && OWN_ERRORS.has(p.name)) return `REVERT_${p.name}`;
    return `REVERT_SELECTOR_${d.slice(0, 10).toLowerCase()}`;
  }
  const code = felixErrorCode(err);
  return code === "RPC_ERROR" && err?.code === 3 ? "RPC_CALL_REVERTED" : code;
}

/** A breaker gate reason for the record: the breaker's own messages as they are, a HALT file's text (written by
 * anyone) as HALT_FILE_PRESENT. */
function gateReason(reason) {
  return /^HALT file/.test(String(reason || "")) ? "HALT_FILE_PRESENT" : String(reason || "").slice(0, 300);
}

/** An Error whose message this keeper wrote itself (config, arming): safe to print as is. */
function ownError(message) {
  return Object.assign(new Error(message), { felixOwn: true });
}

// -------------------------------------------------------------------------------------------------------------
// Config
// -------------------------------------------------------------------------------------------------------------
/** A strict integer: a JS integer, or a string of digits only; anything else (blank, "", null, 1.5, "8x") is NaN. */
function strictInt(v) {
  if (typeof v === "number") return Number.isInteger(v) ? v : NaN;
  if (typeof v === "string" && /^\d{1,9}$/.test(v.trim())) return Number(v.trim());
  return NaN;
}

function branchAddress(value, what, branch) {
  const s = String(value ?? "").trim();
  if (!s || s.toLowerCase() === "none") return "";
  if (!ethers.isAddress(s)) throw ownError(`config APEX_FELIX_TROVE_MANAGERS: ${what} of branch ${branch} is not an address`);
  return ethers.getAddress(s);
}

function validateBranch(row, i) {
  const branch = String(row?.branch ?? "").trim();
  if (!/^[A-Za-z0-9_]{1,16}$/.test(branch)) throw ownError(`config APEX_FELIX_TROVE_MANAGERS entry ${i + 1}: branch name must be 1-16 letters, digits or _`);
  const collDecimals = strictInt(row?.collDecimals);
  // a missing / blank / non-integer value never becomes 0: collateral decimals must be an integer in [1, 18]
  if (!Number.isInteger(collDecimals) || collDecimals < 1 || collDecimals > 18) throw ownError(`config APEX_FELIX_TROVE_MANAGERS: decimals of branch ${branch} must be an integer in [1, 18]`);
  const mcrBp = strictInt(row?.mcrBp);
  // MCR is a ratio above 100 %: 10,001 bp at least (an MCR at or below 100 % would liquidate solvent troves)
  if (!Number.isInteger(mcrBp) || mcrBp <= 10_000 || mcrBp > 50_000) throw ownError(`config APEX_FELIX_TROVE_MANAGERS: mcrBp of branch ${branch} must be an integer in (10000, 50000]`);
  const addressesRegistry = branchAddress(row?.addressesRegistry, "addressesRegistry", branch);
  // troveManager / priceFeed / collToken are EXPECTED values only: the live ones are read from the AddressesRegistry
  const troveManager = branchAddress(row?.troveManager, "troveManager", branch);
  const priceFeed = branchAddress(row?.priceFeed, "priceFeed", branch);
  // an EXPECTED payout token only when configured: the payout token itself is always resolved on chain (verifyBranch)
  const collToken = branchAddress(row?.collToken, "collToken", branch) || null;
  const rawCap = row?.collCompCap;
  const collCompCap = rawCap === undefined ? undefined : Number(rawCap);
  if (rawCap !== undefined && !(Number.isFinite(collCompCap) && collCompCap > 0 && collCompCap <= 1e12)) {
    throw ownError(`config APEX_FELIX_TROVE_MANAGERS: invalid collCompCap for branch ${branch}`);
  }
  return { branch, addressesRegistry, troveManager, priceFeed, collDecimals, mcrBp, collToken, ...(collCompCap === undefined ? {} : { collCompCap }) };
}

/**
 * APEX_FELIX_TROVE_MANAGERS: a JSON array of { branch, addressesRegistry, collDecimals (or decimals), mcrBp,
 * troveManager?, priceFeed?, collToken? }, or comma-separated branch:addressesRegistry:decimals:mcrBp[:troveManager:
 * priceFeed:collToken] descriptors (4 or 7 fields; the expected addresses may be empty). Empty:
 * DEFAULT_FELIX_BRANCHES (no addresses: every branch skipped). A malformed value throws (the keeper refuses to start on
 * a bad address book) without echoing it.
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
      throw ownError("config APEX_FELIX_TROVE_MANAGERS is not valid JSON");
    }
    if (!Array.isArray(j)) throw ownError("config APEX_FELIX_TROVE_MANAGERS JSON must be an array");
    rows = j.map((o) => ({
      branch: o?.branch, addressesRegistry: o?.addressesRegistry, troveManager: o?.troveManager, priceFeed: o?.priceFeed,
      collDecimals: o?.collDecimals ?? o?.decimals, mcrBp: o?.mcrBp, collToken: o?.collToken, collCompCap: o?.collCompCap,
    }));
  } else {
    rows = s.split(",").map((x) => x.trim()).filter(Boolean).map((d, i) => {
      const parts = d.split(":").map((x) => x.trim());
      if (parts.length !== 4 && parts.length !== 7) throw ownError(`config APEX_FELIX_TROVE_MANAGERS entry ${i + 1} is not branch:addressesRegistry:decimals:mcrBp[:troveManager:priceFeed:collToken]`);
      const [branch, addressesRegistry, collDecimals, mcrBp, troveManager = "", priceFeed = "", collToken = ""] = parts;
      return { branch, addressesRegistry, troveManager, priceFeed, collDecimals, mcrBp, collToken };
    });
  }
  if (!rows.length) throw ownError("config APEX_FELIX_TROVE_MANAGERS lists no branch");
  const out = rows.map(validateBranch);
  const names = new Set();
  for (const b of out) {
    const k = b.branch.toLowerCase();
    if (names.has(k)) throw ownError(`config APEX_FELIX_TROVE_MANAGERS lists branch ${b.branch} twice`);
    names.add(k);
  }
  return out;
}

const gweiToWei = (g) => ethers.parseUnits(Number(g).toFixed(9), "gwei");
const hypeToWei = (h) => ethers.parseEther(Number(h).toFixed(18));
const ceilDiv = (a, b) => (a + b - 1n) / b;
const maxBig = (a, b) => (a > b ? a : b);
const minBig = (a, b) => (a < b ? a : b);

export function loadFelixConfig(env = process.env) {
  const num = (k, d, { min = -Infinity, max = Infinity, integer = false } = {}) => {
    const raw = env[k];
    const v = raw === undefined || raw === "" ? d : Number(raw);
    // the value itself is never echoed (a mistyped secret must not land in a log)
    if (!Number.isFinite(v) || v < min || v > max || (integer && !Number.isInteger(v))) throw ownError(`config ${k} is not a${integer ? "n integer" : " number"} in [${min}, ${max}]`);
    return v;
  };
  const wei = (k, d) => {
    const s = String(env[k] ?? "").trim() || d;
    if (!/^\d{1,40}$/.test(s)) throw ownError(`config ${k} must be a wei integer`);
    return BigInt(s);
  };
  const addr = (k) => {
    const s = String(env[k] ?? "").trim();
    if (!s) return "";
    if (!ethers.isAddress(s)) throw ownError(`config ${k} is not an address`);
    return ethers.getAddress(s);
  };
  const minOperatorHype = num("APEX_FELIX_MIN_OPERATOR_HYPE", 0.15, { min: 0, max: 1_000_000 });
  return {
    liveArmed: env.APEX_FELIX_LIVE_ARMED === "1",
    branches: parseFelixBranches(env.APEX_FELIX_TROVE_MANAGERS),
    liquidator: addr("APEX_FELIX_LIQUIDATOR_ADDRESS"),                     // the dry-run `from` (armed: the key's address)
    minProfitUsd: num("APEX_FELIX_MIN_PROFIT_USD", 0.5, { min: 0.01, max: 1_000_000 }),
    minDebtFeusd: num("APEX_FELIX_MIN_DEBT_FEUSD", 2000, { min: 0, max: 1e12 }),    // a zombie: 0 < debt < this (or status 4)
    // Felix ETH_GAS_COMPENSATION = 0 (felix-contracts Constants.sol): no gas compensation is counted unless set
    gasCompWei: wei("APEX_FELIX_GAS_COMP_WEI", "0"),
    collCompBp: num("APEX_FELIX_COLL_COMP_BP", 50, { min: 0, max: 1000, integer: true }),   // 0.5 % of the collateral
    collCompCapUnits: env.APEX_FELIX_COLL_COMP_CAP ? num("APEX_FELIX_COLL_COMP_CAP", 2, { min: 0.000001, max: 1e12 }) : null,
    coreOracleBandBp: num("APEX_FELIX_CORE_ORACLE_BAND_BP", 500, { min: 0, max: 2500, integer: true }),
    maxTxGas: num("APEX_FELIX_MAX_TX_GAS", FELIX_SMALL_BLOCK_GAS_CAP, { min: 200_000, max: FELIX_SMALL_BLOCK_GAS_CAP, integer: true }),
    batchBaseGas: num("APEX_FELIX_BATCH_BASE_GAS", 150_000, { min: 21_000, max: 2_000_000, integer: true }),
    perTroveGas: num("APEX_FELIX_PER_TROVE_GAS", 320_000, { min: 10_000, max: 2_000_000, integer: true }),
    maxBatch: num("APEX_FELIX_MAX_BATCH", 7, { min: 1, max: 50, integer: true }),
    gasBufferBp: num("APEX_FELIX_GAS_BUFFER_BP", 12_000, { min: 10_000, max: 20_000, integer: true }),
    priorityGwei: num("APEX_FELIX_PRIORITY_GWEI", 0.01, { min: 0, max: 100_000 }),
    maxPriorityGwei: num("APEX_FELIX_MAX_PRIORITY_GWEI", 500, { min: 0, max: 100_000 }),
    // the all-in cap (base fee + bid), aligned with keeper_engine's crash-day APEX_MAX_GAS_GWEI
    maxGasGwei: num("APEX_FELIX_MAX_GAS_GWEI", 500, { min: 0.000001, max: 1000 }),
    maxConsecutiveReverts: num("APEX_FELIX_MAX_CONSECUTIVE_REVERTS", 3, { min: 1, max: 100, integer: true }),
    maxRollingRevertGasUsd: num("APEX_FELIX_MAX_ROLLING_REVERT_GAS_USD", 25, { min: 0, max: 100_000 }),
    revertWindowS: num("APEX_FELIX_REVERT_WINDOW_S", 3600, { min: 60, max: 7 * 86_400 }),
    revertCooldownS: num("APEX_FELIX_REVERT_COOLDOWN_S", 60, { min: 0, max: 86_400 }),
    maxDailyGasHype: num("APEX_FELIX_MAX_DAILY_GAS_HYPE", 0.5, { min: 0, max: 1_000_000 }),
    minOperatorHype,
    // the effective floor: never below 0.15 HYPE, whatever APEX_FELIX_MIN_OPERATOR_HYPE says (exact wei)
    operatorFloorWei: maxBig(hypeToWei(minOperatorHype), FELIX_MIN_OPERATOR_FLOOR_WEI),
    maxBlockAgeS: num("APEX_FELIX_MAX_BLOCK_AGE_S", 8, { min: 1, max: 600 }),
    txTimeoutMs: num("APEX_FELIX_TX_TIMEOUT_MS", 30_000, { min: 2_000, max: 600_000 }),
    atRiskMarginBp: num("APEX_FELIX_AT_RISK_MARGIN_BP", 1000, { min: 0, max: 50_000, integer: true }),
    fullEveryMs: num("APEX_FELIX_FULL_EVERY_MS", 60_000, { min: 1_000, max: 3_600_000 }),
    idsEveryMs: num("APEX_FELIX_IDS_EVERY_MS", 300_000, { min: 5_000, max: 86_400_000 }),
    multicallChunk: num("APEX_FELIX_MULTICALL_CHUNK", 200, { min: 3, max: 1000, integer: true }),
    logMaxBytes: num("APEX_FELIX_LOG_MAX_BYTES", 50 * 1024 * 1024, { min: 1024 }),
    // kit v2.6 reward sweep (audit CEIL-8 / REPORT section 3): disarmed by default; the cold treasury and the USD
    // threshold are the owner's own settings (never derived, no default threshold)
    sweepArmed: env.APEX_FELIX_SWEEP_ARMED === "1",
    sweepTreasury: addr("APEX_FELIX_SWEEP_TREASURY_ADDRESS"),
    sweepMinUsd: String(env.APEX_FELIX_SWEEP_MIN_USD ?? "").trim() === "" ? null : num("APEX_FELIX_SWEEP_MIN_USD", 0, { min: 0.01, max: 1e12 }),
    sweepMinIntervalS: num("APEX_FELIX_SWEEP_MIN_INTERVAL_S", 3600, { min: 300, max: 7 * 86_400, integer: true }),
  };
}

// ---- reward sweep (kit v2.6) -------------------------------------------------------------------------------------
export const SWEEP_STATE_SCHEMA = "APEX_FELIX_SWEEP_STATE_V1";
export const SWEEP_GAS_CAP = 150_000n;                      // an ERC-20 transfer; a token that needs more is not swept
const SWEEP_ERC20 = new ethers.Interface(["function balanceOf(address) view returns (uint256)", "function transfer(address,uint256) returns (bool)"]);

/**
 * Why the reward sweep may not send (null = it may): armed, a configured cold treasury that is neither zero nor the hot
 * key nor a payout token, and an owner-set USD threshold. The treasury is only ever the configured address.
 */
export function sweepConfigProblem(config, hotAddress, payoutTokens = []) {
  if (!config.sweepArmed) return "SWEEP_DISARMED";
  const t = String(config.sweepTreasury || "").toLowerCase();
  if (!t) return "SWEEP_TREASURY_UNSET";
  if (t === ethers.ZeroAddress) return "SWEEP_TREASURY_ZERO";
  if (!hotAddress || t === String(hotAddress).toLowerCase()) return "SWEEP_TREASURY_IS_HOT_KEY";
  if (payoutTokens.some((x) => String(x).toLowerCase() === t)) return "SWEEP_TREASURY_IS_TOKEN";
  if (config.sweepMinUsd == null) return "SWEEP_MIN_USD_UNSET";
  return null;
}

/**
 * The one reward to sweep: among { token, decimals, raw, priceE18 } rows, the balance worth the most USD that is at or
 * above minUsdE18 (exact BigInt; an unread balance or price is skipped). The whole balance moves: the liquidator needs
 * no collateral token (gas is native HYPE, which is never swept). null = nothing to sweep.
 */
export function pickRewardSweep(rows, minUsdE18) {
  if (minUsdE18 == null || minUsdE18 <= 0n) return null;
  let best = null;
  for (const r of rows) {
    if (typeof r.raw !== "bigint" || r.raw <= 0n || r.priceE18 == null || BigInt(r.priceE18) <= 0n) continue;
    const usdE18 = (r.raw * BigInt(r.priceE18)) / 10n ** BigInt(r.decimals);
    if (usdE18 >= minUsdE18 && (!best || usdE18 > best.usdE18)) best = { ...r, usdE18 };
  }
  return best;
}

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
/** fetchPrice()'s answer as { priceE18 } only when it is positive and flags no oracle failure; else null. There is no
 * lastGoodPrice fallback: a stale price could liquidate (or price) on a number the chain no longer uses. */
export function pickPrice(fetchRes) {
  const f = decodeResult(FELIX_IFACE.priceFeed, "fetchPrice", fetchRes);
  if (!f) return null;
  const price = BigInt(f[0]);
  if (f[1] !== false || price <= 0n) return null;
  return { priceE18: price, source: "fetchPrice" };
}

/**
 * The branch-head reads, in this order inside ONE Multicall3 pass: fetchPrice() first (it may itself shut the branch
 * down), then TroveManager.shutdownTime(), BorrowerOperations.isTemporaryShutdown() and, where the feed exposes it, the
 * feed's own state (priceSource() for "lst", priceFeedDisabled() for "legacy_checked"; nothing for
 * "legacy_unverified_enabled"). Needs a VERIFIED branch (addresses and feed kind resolved by verifyBranch).
 */
export function branchHeadCalls(b) {
  const pf = FELIX_IFACE.priceFeed;
  const known = Object.values(FEED_KIND).includes(b?.feedKind);
  if (!known || !b?.borrowerOperations || !b?.troveManager || !b?.priceFeed) {
    throw Object.assign(new Error("PRICE_FEED_UNVERIFIED"), { felixCode: "PRICE_FEED_UNVERIFIED" });
  }
  const calls = [
    ethCall(b.priceFeed, pf, "fetchPrice"),
    ethCall(b.troveManager, FELIX_IFACE.troveManager, "shutdownTime"),
    ethCall(b.borrowerOperations, FELIX_IFACE.borrowerOperations, "isTemporaryShutdown"),
  ];
  if (b.feedKind === FEED_KIND.LST) calls.push(ethCall(b.priceFeed, pf, "priceSource"));
  if (b.feedKind === FEED_KIND.LEGACY_CHECKED) calls.push(ethCall(b.priceFeed, pf, "priceFeedDisabled"));
  return calls;
}

/** How many branchHeadCalls() a feed kind makes. */
export function branchHeadReads(feedKind) {
  return feedKind === FEED_KIND.LEGACY_UNVERIFIED_ENABLED ? 3 : 4;
}

/**
 * The branch state a scan may use, from the branchHeadCalls() answers: ALL of
 *   - TroveManager.shutdownTime() reads exactly 0 (unreadable or non-zero: BRANCH_SHUTDOWN)
 *   - BorrowerOperations.isTemporaryShutdown() reads exactly false (an oracle failure sets it while shutdownTime stays
 *     0 and fetchPrice() answers (lastGoodPrice, false); unreadable or true: BRANCH_TEMPORARY_SHUTDOWN)
 *   - "lst": priceSource() reads exactly 0 (primary); "legacy_checked": priceFeedDisabled() reads exactly false
 *     (anything else, or unreadable: PRICE_FEED_DISABLED); "legacy_unverified_enabled": no feed proof exists, so the
 *     result is marked sendEligible: false; an unknown kind: PRICE_FEED_UNVERIFIED
 *   - fetchPrice() fresh, positive and healthy (PRICE_UNAVAILABLE)
 * { ok, priceE18, sendEligible } or { ok: false, reason }.
 */
export function pickBranchHead(feedKind, rows = []) {
  const [fetchRes, shutdownRes, tempRes, kindRes] = rows || [];
  if (!Object.values(FEED_KIND).includes(feedKind)) return { ok: false, reason: "PRICE_FEED_UNVERIFIED" };
  const sd = decodeResult(FELIX_IFACE.troveManager, "shutdownTime", shutdownRes);
  if (!sd || BigInt(sd[0]) !== 0n) return { ok: false, reason: "BRANCH_SHUTDOWN" };
  const ts = decodeResult(FELIX_IFACE.borrowerOperations, "isTemporaryShutdown", tempRes);
  if (!ts || ts[0] !== false) return { ok: false, reason: "BRANCH_TEMPORARY_SHUTDOWN" };
  if (feedKind === FEED_KIND.LST) {
    const v = decodeResult(FELIX_IFACE.priceFeed, "priceSource", kindRes);
    if (!v || BigInt(v[0]) !== PRICE_SOURCE_PRIMARY) return { ok: false, reason: "PRICE_FEED_DISABLED" };
  } else if (feedKind === FEED_KIND.LEGACY_CHECKED) {
    const v = decodeResult(FELIX_IFACE.priceFeed, "priceFeedDisabled", kindRes);
    if (!v || v[0] !== false) return { ok: false, reason: "PRICE_FEED_DISABLED" };
  }
  const px = pickPrice(fetchRes);
  if (!px) return { ok: false, reason: "PRICE_UNAVAILABLE" };
  return { ok: true, ...px, sendEligible: SEND_ELIGIBLE_FEED_KINDS.includes(feedKind) };
}

const HEX_QTY = /^0x[0-9a-fA-F]{1,64}$/;

/**
 * A mined receipt for exactly this transaction, as eth_getTransactionReceipt returns it: an object whose
 * transactionHash is expectedHash, whose blockNumber and gasUsed are positive hex quantities, and whose status is
 * "0x1" or "0x0". Anything else ({}, null, another hash, a partial or malformed object) is NOT a receipt: the send
 * stays unresolved (its pending record is kept and no gas is charged on it).
 */
export function isValidMinedReceipt(receipt, expectedHash) {
  if (!receipt || typeof receipt !== "object" || Array.isArray(receipt)) return false;
  if (typeof expectedHash !== "string" || typeof receipt.transactionHash !== "string") return false;
  if (receipt.transactionHash.toLowerCase() !== expectedHash.toLowerCase()) return false;
  if (typeof receipt.blockNumber !== "string" || !HEX_QTY.test(receipt.blockNumber) || BigInt(receipt.blockNumber) <= 0n) return false;
  if (typeof receipt.gasUsed !== "string" || !HEX_QTY.test(receipt.gasUsed) || BigInt(receipt.gasUsed) <= 0n) return false;
  return receipt.status === "0x1" || receipt.status === "0x0";
}

/** The receipt's effective gas price when it is a clean hex quantity, else `fallback` (the worst case). */
function receiptGasPrice(rc, fallback) {
  for (const v of [rc?.effectiveGasPrice, rc?.gasPrice]) if (typeof v === "string" && HEX_QTY.test(v)) return BigInt(v);
  return BigInt(fallback ?? 0);
}

/** The three reads of every trove, in order: getCurrentICR(id, price), getLatestTroveData(id), getTroveStatus(id)
 * (ethCall requests for readManyMulticall). */
export function encodeTroveReadCalls(troveManager, troveIds, priceE18) {
  const tm = FELIX_IFACE.troveManager;
  const out = [];
  for (const id of troveIds) {
    out.push(ethCall(troveManager, tm, "getCurrentICR", [id, priceE18]));
    out.push(ethCall(troveManager, tm, "getLatestTroveData", [id]));
    out.push(ethCall(troveManager, tm, "getTroveStatus", [id]));
  }
  return out;
}

/** Rows aligned with troveIds: entireDebt / entireColl from the LatestTroveData tuple. A trove any of whose three reads
 * failed or did not decode is { troveId, error }: it is never liquidated on a partial answer (fail closed). */
export function decodeTroveReads(troveIds, results) {
  const tm = FELIX_IFACE.troveManager;
  return troveIds.map((id, i) => {
    const r = (results || []).slice(i * TROVE_READS_PER_TROVE, (i + 1) * TROVE_READS_PER_TROVE);
    const icr = decodeResult(tm, "getCurrentICR", r[0])?.[0];
    const data = decodeResult(tm, "getLatestTroveData", r[1])?.[0];
    const status = decodeResult(tm, "getTroveStatus", r[2])?.[0];
    if (icr == null || data == null || status == null) return { troveId: BigInt(id), error: "TROVE_UNREADABLE" };
    return { troveId: BigInt(id), icr: BigInt(icr), debt: BigInt(data[0]), coll: BigInt(data[1]), status: Number(status) };
  });
}

/** The collateral gas-compensation cap in raw collateral units. */
export function collCompCapRaw(capUnits, collDecimals) {
  const d = Math.max(0, Math.min(36, Number(collDecimals) || 0));
  return ethers.parseUnits(Number(capUnits).toFixed(Math.min(d, 6)), d);
}

/**
 * One trove against its branch (exact BigInt). ctx: { priceE18, hypeUsdE18, minDebtWei, gasCompWei, collCompBp,
 * collCompCapRaw, atRiskMarginBp }.
 *   - liquidatable: status ACTIVE or ZOMBIE, debt > 0, on-chain ICR (getCurrentICR at the branch price) STRICTLY below
 *     MCR (ICR == MCR is healthy), and that ICR equal to coll x price / debt within 1 bp (else ICR_MISMATCH: skipped)
 *   - zombie: status ZOMBIE, or ACTIVE with 0 < debt < MIN_DEBT (left by a partial redemption)
 *   - reward (PLANNED; the proceeds probe decides): gasCompWei at the HYPE price (0 on Felix) + min(coll x collCompBp /
 *     10000, cap) at the branch price, rounded down. grossUsdE18 = null without a HYPE price (fail closed).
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
 * gross - gasCost >= minProfit AND gasUnits <= smallBlockCap, exact BigInt (the gas cost rounds UP). gasPriceWei is the
 * price to charge (the worst-case maxFeePerGas at the final gate); gross must be the VERIFIED proceeds there.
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
 * perTroveGas; the plan is ok iff felixProfitCheck passes at it. Simulation (gas and proceeds) decides afterwards.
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

/**
 * The proceeds probe: ONE Multicall3 aggregate3 eth_call that reads Multicall3's collateral-token, WHYPE (the wrapped
 * gas token) and native balances, calls batchLiquidateTroves(troveIds) (Multicall3 is the liquidator: the TroveManager
 * pays msg.sender), and reads the balances again. The deltas are what the chain pays the liquidator at that state.
 */
export function buildProceedsProbe({ troveManager, troveIds, collToken, gasToken = TOKENS.WHYPE.address }) {
  const tokens = [...new Set([collToken, gasToken].filter(Boolean).map((t) => ethers.getAddress(t)))];
  const mc = FELIX_IFACE.multicall3;
  const reads = [
    ...tokens.map((t) => [t, true, FELIX_IFACE.erc20.encodeFunctionData("balanceOf", [MULTICALL3])]),
    [MULTICALL3, true, mc.encodeFunctionData("getEthBalance", [MULTICALL3])],
  ];
  const liquidate = [troveManager, true, FELIX_IFACE.troveManager.encodeFunctionData("batchLiquidateTroves", [troveIds])];
  return { tokens, data: mc.encodeFunctionData("aggregate3", [[...reads, liquidate, ...reads]]), reads: reads.length };
}

/** Decode a proceeds probe: every read and the liquidation must have succeeded and no balance may fall. The collateral
 * delta is valued at the branch price, WHYPE (when it is not the collateral) and native HYPE at the HYPE price. */
export function decodeProceedsProbe(probe, resultHex, { collToken, priceE18, hypeUsdE18 }) {
  let rows;
  try {
    [rows] = FELIX_IFACE.multicall3.decodeFunctionResult("aggregate3", resultHex);
  } catch {
    return { ok: false, reason: "PROCEEDS_PROBE_UNDECODABLE" };
  }
  const n = probe.reads;
  if (rows.length !== 2 * n + 1) return { ok: false, reason: "PROCEEDS_PROBE_SHAPE" };
  if (!rows[n].success) return { ok: false, reason: "PROCEEDS_PROBE_LIQUIDATION_REVERTED" };
  const word = (r) => {
    if (!r.success) throw new Error("read failed");
    return BigInt(ethers.AbiCoder.defaultAbiCoder().decode(["uint256"], r.returnData)[0]);
  };
  try {
    const deltas = [];
    for (let i = 0; i < n; i++) {
      const before = word(rows[i]);
      const after = word(rows[n + 1 + i]);
      if (after < before) return { ok: false, reason: "PROCEEDS_PROBE_BALANCE_FELL" };
      deltas.push(after - before);
    }
    const coll = collToken ? ethers.getAddress(collToken) : null;
    const hype = hypeUsdE18 == null ? 0n : BigInt(hypeUsdE18);
    let proceedsUsdE18 = 0n;
    const byToken = {};
    probe.tokens.forEach((t, i) => {
      byToken[t] = deltas[i];
      proceedsUsdE18 += t === coll ? (deltas[i] * BigInt(priceE18)) / E18 : (deltas[i] * hype) / E18;
    });
    const nativeDelta = deltas[n - 1];
    proceedsUsdE18 += (nativeDelta * hype) / E18;
    return { ok: true, collDelta: coll ? byToken[coll] ?? 0n : 0n, byToken, nativeDelta, proceedsUsdE18 };
  } catch {
    return { ok: false, reason: "PROCEEDS_PROBE_READ_FAILED" };
  }
}

const jsonSafe = (v, space) => JSON.stringify(v, (k, x) => (typeof x === "bigint" ? x.toString() : x), space);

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
  // this keeper's own trip file; the shared stateDir/HALT and the fleet GLOBAL_HALT are read-only inputs
  haltFile = path.join(stateDir, "felix_HALT"), globalHaltFile = path.join(ROOT, "state", "paper", "GLOBAL_HALT"),
  now = () => Date.now(), log = console.log, sleepFn = sleep, receiptPollMs = 500,
}) {
  const say = (m) => {
    try {
      log(sanitizeLogText(String(m)));
    } catch {
      // logging only
    }
  };
  const state = {
    branches: config.branches.map((b) => ({
      ...b, ok: false, reason: b.addressesRegistry ? "not verified yet" : "UNSET: set APEX_FELIX_TROVE_MANAGERS (the branch AddressesRegistry, verified on chain)",
      unset: !b.addressesRegistry, checkedAt: 0, troveIds: [], idsAt: 0, count: null, troves: new Map(), lastFullAt: 0,
      // what the owner configured (EXPECTED values); the live addresses come from the AddressesRegistry
      cfg: { troveManager: b.troveManager || null, priceFeed: b.priceFeed || null, collToken: b.collToken || null, collCompCap: b.unset ? undefined : b.collCompCap },
      troveManager: "", priceFeed: "", borrowerOperations: null, activePool: null, feedKind: null, sendEligible: false,
      priceE18: null, priceSource: null, lastScan: null,
    })),
    armed: false,
    from: config.liquidator || VIRTUAL_LIQUIDATOR,
    bigBlocks: null,
    breaker: new Breaker({
      maxConsecutiveReverts: config.maxConsecutiveReverts,
      maxDailyGasWei: hypeToWei(config.maxDailyGasHype),
      haltFile,
      globalHaltFile,
      readOnlyHaltFiles: [path.join(stateDir, "HALT")],
      stateFile: path.join(stateDir, "felix_breaker_state.json"),
      now,
      maxRollingRevertGasUsd: config.maxRollingRevertGasUsd,
      revertWindowS: config.revertWindowS,
      revertCooldownS: config.revertCooldownS,
    }),
    txInFlight: false,
    scans: 0,
    totals: { executed: 0, reverted: 0, simulatedOpportunities: 0, wouldCaptureUsd: 0, liquidatedTroves: 0, zombiesSeen: 0, reconciled: 0 },
    lastTx: null,
    lastPlan: null,
    pending: null,                 // the durable pending-tx record (or { corrupt }) while one exists
    pendingCheck: null,            // the last reconciliation result
  };
  const eventsLog = path.join(stateDir, "felix_events.jsonl");
  const statusPath = path.join(stateDir, "felix_keeper_status.json");
  const pendingPath = path.join(stateDir, "felix_pending_tx.json");
  const minProfitUsdE18 = usdToE18(config.minProfitUsd);
  const minDebtWei = ethers.parseUnits(Number(config.minDebtFeusd).toFixed(6), 18);
  const floorWei = maxBig(BigInt(config.operatorFloorWei ?? FELIX_MIN_OPERATOR_FLOOR_WEI), FELIX_MIN_OPERATOR_FLOOR_WEI);
  // The broadcasting endpoint as an rpc: every armed pre-send read, the broadcast and the receipt go through it
  const bcast = provider && typeof provider.send === "function"
    ? {
        call: (m, p = []) => provider.send(m, p),
        async batch(reqs) {
          const out = [];
          for (const [m, p] of reqs) {
            try {
              out.push({ ok: true, result: await provider.send(m, p) });
            } catch (err) {
              out.push({ ok: false, error: { message: felixErr(err), data: structuredRevertData(err) } });
            }
          }
          return out;
        },
      }
    : null;

  // ---- the durable pending-transaction lock ---------------------------------------------------------------------
  function readPending() {
    let raw;
    try {
      raw = fs.readFileSync(pendingPath, "utf-8");
    } catch (err) {
      return err?.code === "ENOENT" ? { none: true } : { corrupt: `unreadable (${err?.code || "error"})` };
    }
    try {
      const r = JSON.parse(raw);
      const ok = r && r.schema === PENDING_TX_SCHEMA && /^0x[0-9a-fA-F]{64}$/.test(String(r.hash)) && Number.isInteger(r.nonce) && r.nonce >= 0
        && ethers.isAddress(String(r.from));
      return ok ? { record: r } : { corrupt: "invalid record" };
    } catch {
      return { corrupt: "not valid JSON" };
    }
  }

  function writePending(rec) {
    try {
      fs.mkdirSync(stateDir, { recursive: true });
      const tmp = `${pendingPath}.tmp`;
      fs.writeFileSync(tmp, jsonSafe({ schema: PENDING_TX_SCHEMA, ...rec }) + "\n", "utf-8");
      fs.renameSync(tmp, pendingPath);
      return readPending().record?.hash === rec.hash;         // durable only once it reads back
    } catch {
      return false;
    }
  }

  function clearPending() {
    try {
      fs.rmSync(pendingPath, { force: true });
      return true;
    } catch {
      return false;
    }
  }

  /**
   * Charge a transaction to the breaker exactly once (Breaker.record with its txHash: a retry after a crash or a failed
   * save never charges it twice). { ok } only when breaker_state.json holds the charge on disk: otherwise the breaker
   * is tripped (the HALT written) and the caller must keep the pending record, so a restarted keeper still charges it.
   */
  function chargeOnce(rec, { status, gasWei, priorityWei = 0n }) {
    const r = state.breaker.record({ status, gasWei, priorityWei, hypeUsd: rec.hypeUsd ?? null, txHash: rec.hash });
    if (!r.ok) state.breaker.trip(`BREAKER: the gas of ${rec.hash} could not be recorded durably (breaker_state.json); its pending record is kept`);
    return r;
  }

  /**
   * Reconcile the pending record on chain: a VALID mined receipt for its hash (isValidMinedReceipt), or a mined nonce
   * strictly above its nonce, clears it (the receipt's gas is charged to the breaker, at the worst-case maxFeePerGas
   * when the receipt has no clean gas price). null, {}, another hash or a malformed receipt is unresolved: the record is
   * kept, nothing is charged, every send stays refused.
   */
  async function reconcilePending(via) {
    const p = readPending();
    if (p.none) {
      state.pending = null;
      return { ok: true, pending: false };
    }
    if (p.corrupt) {
      state.pending = { corrupt: p.corrupt };
      return { ok: false, pending: true, reason: `PENDING_TX_RECORD_CORRUPT: felix_pending_tx.json is ${p.corrupt}; check the wallet, then remove it` };
    }
    const rec = p.record;
    state.pending = rec;
    let rc = null;
    let mined = null;
    try {
      rc = await via.call("eth_getTransactionReceipt", [rec.hash]);
      if (rc != null && !isValidMinedReceipt(rc, rec.hash)) {
        return { ok: false, pending: true, hash: rec.hash, nonce: rec.nonce, reason: "PENDING_TX_UNRECONCILED: RECEIPT_MALFORMED (not a mined receipt for this hash); every send stays refused" };
      }
      if (rc == null) {
        const n = await via.call("eth_getTransactionCount", [rec.from, "latest"]);
        if (typeof n !== "string" || !HEX_QTY.test(n)) {
          return { ok: false, pending: true, hash: rec.hash, nonce: rec.nonce, reason: "PENDING_TX_UNRECONCILED: NONCE_MALFORMED; every send stays refused" };
        }
        mined = Number(BigInt(n));
      }
    } catch (err) {
      return { ok: false, pending: true, hash: rec.hash, nonce: rec.nonce, reason: `PENDING_TX_UNRECONCILED: lookup failed (${felixErr(err)})` };
    }
    if (rc) {
      const gasWei = BigInt(rc.gasUsed) * receiptGasPrice(rc, rec.maxFeePerGas);
      const success = rc.status === "0x1";
      const charged = chargeOnce(rec, { status: success ? "RECONCILED_SUCCESS" : "TX_REVERTED_ONCHAIN", gasWei });
      if (!charged.ok) return { ok: false, pending: true, hash: rec.hash, nonce: rec.nonce, reason: "PENDING_TX_UNRECONCILED: CHARGE_NOT_PERSISTED (breaker_state.json could not be saved); the record is kept" };
      if (!clearPending()) return { ok: false, pending: true, hash: rec.hash, nonce: rec.nonce, reason: "PENDING_TX_UNRECONCILED: the record could not be removed (charged once; the next reconciliation will not charge again)" };
      state.pending = null;
      state.totals.reconciled += 1;
      return { ok: true, pending: false, resolved: "RECEIPT", hash: rec.hash, success, duplicate: charged.duplicate };
    }
    if (mined > rec.nonce) {
      // the nonce was consumed (by this transaction or a replacement) but no receipt shows it: charged at its worst case
      const worst = BigInt(rec.gasLimit ?? 0) * BigInt(rec.maxFeePerGas ?? 0);
      const charged = chargeOnce(rec, { status: "RECONCILED_NONCE_ADVANCED", gasWei: worst });
      if (!charged.ok) return { ok: false, pending: true, hash: rec.hash, nonce: rec.nonce, reason: "PENDING_TX_UNRECONCILED: CHARGE_NOT_PERSISTED (breaker_state.json could not be saved); the record is kept" };
      if (!clearPending()) return { ok: false, pending: true, hash: rec.hash, nonce: rec.nonce, reason: "PENDING_TX_UNRECONCILED: the record could not be removed" };
      state.pending = null;
      state.totals.reconciled += 1;
      return { ok: true, pending: false, resolved: "NONCE_ADVANCED", hash: rec.hash, minedNonce: mined };
    }
    return { ok: false, pending: true, hash: rec.hash, nonce: rec.nonce, reason: `PENDING_TX_UNRECONCILED: nonce ${rec.nonce} not mined (latest ${mined}); every send stays refused` };
  }

  /** eth_usingBigBlocks(address) must answer exactly `false`. An error, `true`, an unsupported method or any other
   * answer is a refusal (fail closed). */
  async function checkSmallBlocks(address, via) {
    let r;
    try {
      r = await via.call("eth_usingBigBlocks", [address]);
    } catch (err) {
      return { ok: false, reason: `BIG_BLOCKS_UNVERIFIED: eth_usingBigBlocks failed (${felixErr(err)})` };
    }
    if (r === false) return { ok: true, usingBigBlocks: false };
    if (r === true) return { ok: false, bigBlocks: true, reason: "BIG_BLOCKS: the liquidator is on big blocks (switch it off with hl_big_blocks.mjs --off)" };
    return { ok: false, reason: "BIG_BLOCKS_UNVERIFIED: eth_usingBigBlocks did not answer a boolean false" };
  }

  /**
   * A set branch is verified FROM its AddressesRegistry, or it stays off (re-checked every minute):
   *   - code at the registry; its troveManager(), borrowerOperations(), activePool(), priceFeed() and collToken() each
   *     non-zero with code (else <NAME>_UNVERIFIED), and equal to the configured troveManager / priceFeed / collToken
   *     where one is configured (else <NAME>_MISMATCH)
   *   - TroveManager.getTroveIdsCount(); ActivePool.collToken() equal to the registry's collToken() (the payout token);
   *     its decimals() an integer in [1, 18] equal to the configured decimals
   *   - the feed kind: priceSource() answers -> "lst", else priceFeedDisabled() answers -> "legacy_checked", else
   *     "legacy_unverified_enabled" (a supported branch needs the independent HyperCore check before sending)
   *   - a usable branch head (pickBranchHead: not shut down, not temporarily shut down, feed enabled where provable,
   *     healthy price)
   */
  async function verifyBranch(b) {
    b.checkedAt = now();
    if (b.unset) return b;
    const fail = (code) => Object.assign(new Error(code), { felixCode: code });
    const R = FELIX_IFACE.addressesRegistry;
    const pf = FELIX_IFACE.priceFeed;
    const addrOf = (iface, fn, r) => {
      const a = decodeResult(iface, fn, r)?.[0];
      return a && a !== ethers.ZeroAddress ? ethers.getAddress(a) : null;
    };
    const hasCode = async (a) => {
      const c = await rpc.call("eth_getCode", [a, "latest"]);
      return typeof c === "string" && c.length > 2;
    };
    const GETTERS = [["troveManager", "TROVE_MANAGER"], ["borrowerOperations", "BORROWER_OPERATIONS"], ["activePool", "ACTIVE_POOL"],
      ["priceFeed", "PRICE_FEED"], ["collToken", "COLL_TOKEN"]];
    try {
      if (!(await hasCode(b.addressesRegistry))) throw fail("NO_CODE_AT_ADDRESSES_REGISTRY");
      const r1 = await readManyMulticall(rpc, GETTERS.map(([fn]) => ethCall(b.addressesRegistry, R, fn)), { chunkSize: config.multicallChunk });
      const got = {};
      GETTERS.forEach(([fn, code], i) => {
        got[fn] = addrOf(R, fn, r1[i]);
        if (!got[fn]) throw fail(`${code}_UNVERIFIED`);
      });
      const codes = await Promise.all(GETTERS.map(([fn]) => hasCode(got[fn])));
      GETTERS.forEach(([, code], i) => {
        if (!codes[i]) throw fail(`${code}_UNVERIFIED`);
      });
      if (b.cfg.troveManager && b.cfg.troveManager !== got.troveManager) throw fail("TROVE_MANAGER_MISMATCH");
      if (b.cfg.priceFeed && b.cfg.priceFeed !== got.priceFeed) throw fail("PRICE_FEED_MISMATCH");
      if (b.cfg.collToken && b.cfg.collToken !== got.collToken) throw fail("COLL_TOKEN_MISMATCH");
      const r2 = await readManyMulticall(rpc, [
        ethCall(got.troveManager, FELIX_IFACE.troveManager, "getTroveIdsCount"),
        ethCall(got.activePool, FELIX_IFACE.collSource, "collToken"),
        ethCall(got.collToken, FELIX_IFACE.erc20, "decimals"),
        ethCall(got.priceFeed, pf, "priceSource"),
        ethCall(got.priceFeed, pf, "priceFeedDisabled"),
      ], { chunkSize: config.multicallChunk });
      if (decodeResult(FELIX_IFACE.troveManager, "getTroveIdsCount", r2[0])?.[0] == null) throw fail("TROVE_MANAGER_ABI_MISMATCH");
      const poolColl = addrOf(FELIX_IFACE.collSource, "collToken", r2[1]);
      if (!poolColl) throw fail("COLL_TOKEN_UNVERIFIED");
      if (poolColl !== got.collToken) throw fail("COLL_TOKEN_MISMATCH");            // ActivePool vs AddressesRegistry
      const dec = decodeResult(FELIX_IFACE.erc20, "decimals", r2[2])?.[0];
      const payoutDecimals = dec == null ? NaN : Number(dec);
      if (!Number.isInteger(payoutDecimals) || payoutDecimals < 1 || payoutDecimals > 18) throw fail("COLL_TOKEN_UNVERIFIED");
      if (payoutDecimals !== b.collDecimals) throw fail("COLL_DECIMALS_MISMATCH");
      const feedKind = decodeResult(pf, "priceSource", r2[3]) ? FEED_KIND.LST
        : decodeResult(pf, "priceFeedDisabled", r2[4]) ? FEED_KIND.LEGACY_CHECKED : FEED_KIND.LEGACY_UNVERIFIED_ENABLED;
      const resolved = { troveManager: got.troveManager, priceFeed: got.priceFeed, borrowerOperations: got.borrowerOperations, feedKind };
      const r3 = await readManyMulticall(rpc, branchHeadCalls({ ...b, ...resolved }), { chunkSize: config.multicallChunk });
      const head = pickBranchHead(feedKind, r3);
      if (!head.ok) throw fail(head.reason);
      Object.assign(b, {
        ok: true, reason: null, ...resolved, activePool: got.activePool, payoutToken: got.collToken, payoutDecimals,
        sendEligible: SEND_ELIGIBLE_FEED_KINDS.includes(feedKind) || CORE_ASSETS.has(b.branch.toUpperCase()),
      });
    } catch (err) {
      Object.assign(b, {
        ok: false, reason: `UNVERIFIED: ${err?.felixCode || felixErr(err)}`, payoutToken: null, payoutDecimals: null, feedKind: null,
        borrowerOperations: null, activePool: null, sendEligible: false,
      });
    }
    return b;
  }

  async function init() {
    if (config.liveArmed) {
      if (!signer || typeof signer.signTransaction !== "function" || typeof signer.getAddress !== "function") {
        throw ownError("APEX_FELIX_LIVE_ARMED=1 requires a local signing key (APEX_FELIX_KEEPER_KEY)");
      }
      if (!bcast) throw ownError("APEX_FELIX_LIVE_ARMED=1 requires the broadcasting provider (send)");
      const me = ethers.getAddress(await signer.getAddress());
      const sb = await checkSmallBlocks(me, bcast);
      if (!sb.ok) throw ownError(`refusing to arm: ${sb.reason}`);
      state.bigBlocks = sb;
      state.from = me;
      state.armed = true;
    }
    await Promise.all(state.branches.map((b) => verifyBranch(b)));
    state.pendingCheck = await reconcilePending(bcast || rpc);
    let sweep = null;
    if (config.sweepArmed) {
      // armed with a sweep that cannot be right (no treasury, the hot key itself, a token, no threshold): refuse to start
      const problem = sweepConfigProblem(config, state.armed ? state.from : null, state.branches.map((b) => b.payoutToken).filter(Boolean));
      if (problem && state.armed) throw ownError(`refusing to arm the reward sweep: ${problem}`);
      sweep = { armed: state.armed && !problem, problem: state.armed ? problem : "SWEEP_NOT_LIVE_ARMED", treasury: config.sweepTreasury || null,
        minUsd: config.sweepMinUsd, minIntervalS: config.sweepMinIntervalS };
    }
    return {
      armed: state.armed, mode: state.armed ? FELIX_MODE_ARMED : FELIX_MODE_DRY_RUN, liquidator: state.from, bigBlocks: state.bigBlocks,
      branches: state.branches.map((b) => ({ branch: b.branch, ok: b.ok, reason: b.reason })), pending: state.pendingCheck, sweep,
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
      if (await via.call("eth_call", [tx, "latest"]) !== "0x") return { ok: false, reason: "SIM_RESULT_INVALID" };
    } catch (err) {
      return { ok: false, reason: `SIM_REVERT: ${felixRevertReason(err)}` };
    }
    try {
      return { ok: true, estGas: BigInt(await via.call("eth_estimateGas", [tx])), data };
    } catch (err) {
      return { ok: false, reason: `ESTIMATE_FAILED: ${felixRevertReason(err)}` };
    }
  }

  /** The proceeds probe (buildProceedsProbe) through `via` at "latest". */
  async function simulateProceeds(plan, branch, via, priceE18, hypeUsdE18) {
    if (!branch?.payoutToken) return { ok: false, reason: "NO_COLL_TOKEN: the payout token is not verified" };
    if (!(await hasMulticall3(via))) return { ok: false, reason: "NO_MULTICALL3: the proceeds cannot be probed" };
    const probe = buildProceedsProbe({ troveManager: plan.troveManager, troveIds: plan.troveIds, collToken: branch.payoutToken });
    let res;
    try {
      res = await via.call("eth_call", [{ to: MULTICALL3, data: probe.data, gas: ethers.toQuantity(PROBE_GAS) }, "latest"]);
    } catch (err) {
      return { ok: false, reason: `PROCEEDS_PROBE_FAILED: ${felixRevertReason(err)}` };
    }
    return decodeProceedsProbe(probe, res, { collToken: branch.payoutToken, priceE18, hypeUsdE18 });
  }

  // the keeper-side collateral cap: the branch's own JSON collCompCap, else APEX_FELIX_COLL_COMP_CAP, else the default
  const branchCap = (b) => collCompCapRaw(b.cfg?.collCompCap ?? config.collCompCapUnits ??
    DEFAULT_FELIX_BRANCHES.find(({ branch }) => branch.toUpperCase() === b.branch.toUpperCase())?.collCompCap ??
    (b.branch.toUpperCase() === "HYPE" ? 200 : 2), b.payoutDecimals);

  /** The bid on a verified gross and its fee plan, or null (no viable bid). Base fee + bid never exceed
   * APEX_FELIX_MAX_GAS_GWEI: the bid gets only the headroom under the cap, and none below the APEX_FELIX_PRIORITY_GWEI floor. */
  function rewardFees(gctx, grossUsdE18, hypeUsdE18, gasLimit) {
    if (!hypeUsdE18 || !gctx.fees.ok) return null;
    const capWei = gweiToWei(config.maxGasGwei);
    const floorWei = gweiToWei(config.priorityGwei);
    if (gctx.baseFeeWei > capWei || capWei - gctx.baseFeeWei < floorWei) return null;
    const headroomWei = capWei - gctx.baseFeeWei;
    const priorityCapWei = gweiToWei(config.maxPriorityGwei ?? 500);
    const base = gctx.fees.baseAllowanceWei;
    const bid = priorityBid({
      netProfitWei: grossUsdE18 * E18 / hypeUsdE18 - gasLimit * base, gasLimit,
      bidShare: grossUsdE18 >= 50n * E18 ? 0.7 : 0.3,
      floorWei, maxPerGasWei: headroomWei < priorityCapWei ? headroomWei : priorityCapWei,
      maxSpendWei: state.breaker.left().gasWei - gasLimit * base, minProfitWei: ceilDiv(minProfitUsdE18 * E18, hypeUsdE18),
    });
    if (!bid.ok) return null;
    const fees = feePlan({ baseFeeWei: gctx.baseFeeWei, maxGasWei: capWei, priorityWei: bid.perGasWei });
    if (!fees.ok) return null;
    if (fees.maxFeePerGas > capWei) fees.maxFeePerGas = capWei;
    return fees;
  }

  /**
   * Simulate a plan; an estimate above the gas cap shrinks the batch (proportionally, at least one trove fewer) and
   * re-simulates, up to SHRINK_ATTEMPTS times. Then the proceeds probe and the final profit gate at gas limit =
   * estimate x buffer (capped) and the worst-case maxFeePerGas, on gross = min(planned, probed).
   */
  async function simulateAndCost(plan, candidates, gctx, hypeUsdE18, branch) {
    if (state.armed && CORE_ASSETS.has(branch.branch.toUpperCase()) &&
        !await checkCoreOracle(rpc, branch.branch, branch.priceE18, config.coreOracleBandBp)) {
      return { ok: false, plan, reason: "CORE_ORACLE_UNVERIFIED" };
    }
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
      if (!gctx.fees.ok) return { ok: false, plan: p, sim, reason: "GAS_CAP: base fee above APEX_FELIX_MAX_GAS_GWEI" };
      const proceeds = await simulateProceeds(p, branch, rpc, branch.priceE18, hypeUsdE18);
      if (!proceeds.ok) return { ok: false, plan: p, sim, proceeds, reason: `PROCEEDS_UNVERIFIED: ${proceeds.reason}` };
      const verifiedGross = minBig(p.grossUsdE18, proceeds.proceedsUsdE18);
      const buffered = (sim.estGas * BigInt(config.gasBufferBp) + BP - 1n) / BP;
      const gasLimit = buffered < BigInt(gctx.gasCap) ? buffered : BigInt(gctx.gasCap);
      const fees = rewardFees(gctx, verifiedGross, hypeUsdE18, gasLimit);
      const final = felixProfitCheck({
        grossUsdE18: verifiedGross, gasUnits: gasLimit, gasPriceWei: (fees ?? gctx.fees).maxFeePerGas, hypeUsdE18, minProfitUsdE18, smallBlockCap: gctx.gasCap,
      });
      if (!fees && final.ok) return { ok: false, plan: p, sim, proceeds, reason: "NO_VIABLE_PRIORITY_BID" };
      return { ok: final.ok, plan: p, sim, proceeds, final, gasLimit, branch, reason: final.ok ? null : `${final.reason}_AFTER_PROBE` };
    }
    return { ok: false, plan: p, reason: "SHRINK_EXHAUSTED" };
  }

  function planOpts(branch, troveManager, gctx, hypeUsdE18) {
    return {
      branch, troveManager, gasPriceWei: gctx.fees.ok ? gctx.fees.maxFeePerGas : gctx.baseFeeWei, hypeUsdE18, minProfitUsdE18,
      batchBaseGas: config.batchBaseGas, perTroveGas: config.perTroveGas, maxBatch: config.maxBatch, maxTxGas: config.maxTxGas, smallBlockCap: gctx.gasCap,
    };
  }

  /** Poll the broadcast endpoint for a VALID mined receipt of `hash` (isValidMinedReceipt) until APEX_FELIX_TX_TIMEOUT_MS;
   * null, {}, another hash or a malformed receipt never counts. null = no receipt in time (TX_TIMEOUT). */
  async function waitReceipt(hash) {
    const deadline = now() + config.txTimeoutMs;
    for (;;) {
      let rc = null;
      try {
        rc = await bcast.call("eth_getTransactionReceipt", [hash]);
      } catch {
        rc = null;
      }
      if (isValidMinedReceipt(rc, hash)) return rc;
      if (now() >= deadline) return null;
      await sleepFn(receiptPollMs);
    }
  }

  // ---- send (armed only) --------------------------------------------------------------------------------------
  async function maybeSend(best, hypeUsd, hypeUsdE18) {
    if (!state.armed) return { status: "DRY_RUN_NOT_ARMED" };
    if (!best?.branch?.sendEligible) {
      return { status: `SKIP_${LEGACY_FEED_BLOCK_REASON}`, reason: LEGACY_FEED_BLOCK_REASON, branch: best?.plan?.branch ?? null };
    }
    if (!bcast) return { status: "SKIP_NO_BROADCAST_ENDPOINT" };
    const gate = state.breaker.canBroadcast();
    if (!gate.ok) return { status: "BREAKER_BLOCKED", reason: gateReason(gate.reason) };
    if (state.txInFlight) return { status: "SKIP_TX_IN_FLIGHT" };
    const pend = readPending();
    if (!pend.none) return { status: "SKIP_PENDING_TX_UNRECONCILED", reason: pend.corrupt ? `felix_pending_tx.json is ${pend.corrupt}` : `pending ${pend.record.hash} nonce ${pend.record.nonce}` };
    state.txInFlight = true;
    const t0 = now();
    let hash = null;
    let signing = false;
    const plan = best.plan;
    const branch = best.branch;
    try {
      const me = state.from;
      // every pre-send read comes from the broadcasting endpoint, at "latest"
      let fresh, pendingNonce, latestNonce, balance, small, head;
      try {
        [fresh, pendingNonce, latestNonce, balance, small, head] = await Promise.all([
          gasContext(bcast),
          bcast.call("eth_getTransactionCount", [me, "pending"]),
          bcast.call("eth_getTransactionCount", [me, "latest"]),
          bcast.call("eth_getBalance", [me, "latest"]),
          checkSmallBlocks(me, bcast),
          readManyMulticall(bcast, branchHeadCalls(branch), { chunkSize: config.multicallChunk }),
        ]);
      } catch (err) {
        return { status: "SKIP_PRESEND_READ_ERROR", reason: felixErr(err) };     // nothing sent, nothing charged
      }
      const pendingN = Number(BigInt(pendingNonce));
      const latestN = Number(BigInt(latestNonce));
      if (pendingN !== latestN) {
        state.breaker.trip(`BREAKER: Felix liquidator has a pending transaction (nonce ${latestN}..${pendingN - 1}); check the wallet before resuming`);
        return { status: "SKIP_PENDING_NONCE", pending: pendingN, latest: latestN };
      }
      const balanceWei = BigInt(balance ?? 0);
      if (balanceWei < floorWei) {
        state.breaker.trip(`BREAKER: Felix liquidator HYPE ${ethers.formatEther(balanceWei)} is below the floor ${ethers.formatEther(floorWei)}; top up before resuming`);
        return { status: "HALT_OPERATOR_HYPE_FLOOR", balanceHype: ethers.formatEther(balanceWei), floorHype: ethers.formatEther(floorWei) };
      }
      if (!small.ok) {
        if (small.bigBlocks) state.breaker.trip(`BREAKER: ${small.reason}`);
        return { status: small.bigBlocks ? "HALT_BIG_BLOCKS" : "SKIP_BIG_BLOCKS_UNVERIFIED", reason: small.reason };
      }
      const ageS = fresh.headTimestamp == null ? null : Math.floor(now() / 1000) - fresh.headTimestamp;
      if (ageS == null || ageS > config.maxBlockAgeS) return { status: "SKIP_STALE_BLOCK", blockNumber: fresh.blockNumber, ageS };
      if (!fresh.fees.ok) return { status: "SKIP_GAS_CAP" };
      const px = pickBranchHead(branch.feedKind, head);
      if (!px.ok) return { status: `SKIP_${px.reason}`, reason: `${px.reason} on the broadcast endpoint` };
      if (CORE_ASSETS.has(branch.branch.toUpperCase())) {
        if (!await checkCoreOracle(bcast, branch.branch, px.priceE18, config.coreOracleBandBp)) return { status: "SKIP_CORE_ORACLE_UNVERIFIED" };
      } else if (!px.sendEligible) return { status: `SKIP_${LEGACY_FEED_BLOCK_REASON}`, reason: LEGACY_FEED_BLOCK_REASON };
      // every batch trove must still be liquidatable at the fresh price, read on the broadcast endpoint
      const reads = await readManyMulticall(bcast, encodeTroveReadCalls(plan.troveManager, plan.troveIds, px.priceE18), { chunkSize: config.multicallChunk });
      const ctx = {
        priceE18: px.priceE18, hypeUsdE18, minDebtWei, gasCompWei: config.gasCompWei, collCompBp: config.collCompBp,
        collCompCapRaw: branchCap(branch), atRiskMarginBp: config.atRiskMarginBp,
      };
      const now0 = decodeTroveReads(plan.troveIds, reads).map((r) => evaluateTroveCandidate(r, branch, ctx));
      const gone = now0.filter((e) => !e.liquidatable);
      if (gone.length) return { status: "SKIP_TROVE_STATE_CHANGED", troves: gone.map((e) => ({ troveId: String(e.troveId), reason: e.reason })) };
      const plannedFresh = now0.reduce((s, e) => s + (e.grossUsdE18 ?? 0n), 0n);
      const resim = await simulatePlan(plan, bcast);
      if (!resim.ok) return { status: "SKIP_RESIM_FAILED", reason: resim.reason };
      if (resim.estGas > BigInt(fresh.gasCap)) return { status: "SKIP_GAS_ABOVE_SMALL_BLOCK_CAP", estGas: resim.estGas.toString(), cap: fresh.gasCap };
      const proceeds = await simulateProceeds(plan, branch, bcast, px.priceE18, hypeUsdE18);
      if (!proceeds.ok) return { status: "SKIP_PROCEEDS_UNVERIFIED", reason: proceeds.reason };
      const verifiedGross = minBig(plannedFresh, proceeds.proceedsUsdE18);
      const buffered = (resim.estGas * BigInt(config.gasBufferBp) + BP - 1n) / BP;
      const gasLimit = buffered < BigInt(fresh.gasCap) ? buffered : BigInt(fresh.gasCap);
      const fees = rewardFees(fresh, verifiedGross, hypeUsdE18, gasLimit);
      const final = felixProfitCheck({ grossUsdE18: verifiedGross, gasUnits: gasLimit,
        gasPriceWei: (fees ?? fresh.fees).maxFeePerGas, hypeUsdE18, minProfitUsdE18, smallBlockCap: fresh.gasCap });
      if (!final.ok) return { status: `SKIP_${final.reason}`, netUsd: e18ToUsd(final.netUsdE18), probedUsd: e18ToUsd(proceeds.proceedsUsdE18) };
      if (!fees) return { status: "SKIP_NO_VIABLE_PRIORITY_BID" };
      const worstGasWei = gasLimit * fees.maxFeePerGas;
      if (balanceWei - worstGasWei < floorWei) {
        return { status: "SKIP_OPERATOR_HYPE_LOW", balanceHype: ethers.formatEther(balanceWei), worstGasHype: ethers.formatEther(worstGasWei) };
      }
      const room = state.breaker.room({ gasWei: worstGasWei, priorityWei: gasLimit * fees.maxPriorityFeePerGas });
      if (!room.ok) return { status: "SKIP_DAILY_BUDGET", reason: room.reason };
      const gateNow = state.breaker.canBroadcast();
      if (!gateNow.ok) return { status: "BREAKER_BLOCKED", reason: gateReason(gateNow.reason) };
      signing = true;
      const req = {
        type: 2, chainId: CHAIN_ID, to: plan.troveManager, data: resim.data, value: 0n, nonce: latestN, gasLimit,
        maxFeePerGas: fees.maxFeePerGas, maxPriorityFeePerGas: fees.maxPriorityFeePerGas,
      };
      const signed = await signer.signTransaction(req);               // signed locally: the hash is known first
      const signedHash = ethers.Transaction.from(signed).hash;
      // AFTER signing, BEFORE the broadcast: the HALT file and the persisted breaker state (re-read from disk) again,
      // and no other pending record; then the durable record of this one. No await sits between these and the send.
      const gateSigned = state.breaker.canBroadcast();
      if (!gateSigned.ok) return { status: "BREAKER_BLOCKED_AFTER_SIGN", reason: gateReason(gateSigned.reason) };
      if (!readPending().none) return { status: "SKIP_PENDING_TX_UNRECONCILED", reason: "a pending record appeared while signing" };
      const record = {
        hash: signedHash, nonce: latestN, from: me, branch: plan.branch, troveManager: plan.troveManager, troveIds: plan.troveIds.map(String),
        signedAtUtc: new Date(now()).toISOString(), hypeUsd, maxFeePerGas: fees.maxFeePerGas.toString(), gasLimit: gasLimit.toString(),
      };
      if (!writePending(record)) return { status: "SKIP_PENDING_RECORD_UNWRITABLE", reason: "felix_pending_tx.json could not be written durably: nothing was sent" };
      hash = signedHash;
      state.pending = record;
      try {
        await bcast.call("eth_sendRawTransaction", [signed]);
      } catch (err) {
        // "lookup first, never blindly resend": only a transaction the endpoint SHOWS is waited on; a missing one or a
        // failed lookup is AMBIGUOUS (it may still be in a mempool): HALT, and the pending record stays until reconciled
        let seen = null;
        try {
          seen = await bcast.call("eth_getTransactionByHash", [hash]);
        } catch {
          seen = null;
        }
        if (!seen) {
          state.breaker.record({ status: "AMBIGUOUS_SEND", hypeUsd });
          return { status: "AMBIGUOUS_SEND", txHash: hash, reason: `broadcast failed (${felixErr(err)}) and the transaction is not visible; pending record kept` };
        }
      }
      state.lastTx = { hash, sentAt: new Date(t0).toISOString(), branch: plan.branch, troves: plan.troveIds.length };
      const rc = await waitReceipt(hash);
      if (!rc) {
        state.breaker.record({ status: "TX_TIMEOUT", hypeUsd });
        return { status: "TX_TIMEOUT", txHash: hash, reason: "no receipt in time; pending record kept" };
      }
      const effPrice = receiptGasPrice(rc, fees.maxFeePerGas);         // no clean gas price: the worst case is charged
      const gasUsed = BigInt(rc.gasUsed);                               // a positive hex quantity (isValidMinedReceipt)
      const gasWei = gasUsed * effPrice;
      const priorityWei = gasUsed * (fees.maxPriorityFeePerGas < effPrice ? fees.maxPriorityFeePerGas : effPrice);
      const ok = rc.status === "0x1";
      const status = ok ? "EXECUTED_PROFIT_CAPTURED" : "TX_REVERTED_ONCHAIN";
      // durable and idempotent BEFORE the pending record is removed: an unsaved charge keeps the record (and the HALT)
      const charged = chargeOnce(record, { status, gasWei, priorityWei });
      if (!charged.ok) {
        return { status: "CHARGE_NOT_PERSISTED", txHash: hash, outcome: status, reason: "breaker_state.json could not be saved: HALT written, pending record kept" };
      }
      if (clearPending()) state.pending = null;                          // a leftover record reconciles without re-charging
      if (ok) {
        state.totals.executed += 1;
        state.totals.liquidatedTroves += plan.troveIds.length;
      } else state.totals.reverted += 1;
      return { status, txHash: hash, gasUsed: gasUsed.toString(), gasWei: gasWei.toString(), priorityWei: priorityWei.toString(), probedUsd: e18ToUsd(proceeds.proceedsUsdE18), latencyMs: now() - t0 };
    } catch (err) {
      if (hash) {
        state.breaker.record({ status: "AMBIGUOUS_SEND", hypeUsd });
        return { status: "AMBIGUOUS_SEND", txHash: hash, reason: `${felixErr(err)}; pending record kept` };
      }
      return { status: signing ? "SIGN_OR_RECORD_ERROR" : "SKIP_PRESEND_READ_ERROR", reason: felixErr(err) };   // nothing was sent
    } finally {
      state.txInFlight = false;
    }
  }

  // ---- reward sweep (kit v2.6, armed + APEX_FELIX_SWEEP_ARMED=1 only) -------------------------------------------
  const sweepStatePath = path.join(stateDir, "felix_sweep_state.json");
  function readSweepState() {
    let raw;
    try {
      raw = fs.readFileSync(sweepStatePath, "utf-8");
    } catch (err) {
      return err?.code === "ENOENT" ? { atMs: null } : { corrupt: `unreadable (${err?.code || "error"})` };
    }
    try {
      const s = JSON.parse(raw);
      return s?.schema === SWEEP_STATE_SCHEMA && Number.isSafeInteger(s.atMs) && s.atMs >= 0 ? s : { corrupt: "invalid record" };
    } catch {
      return { corrupt: "not valid JSON" };
    }
  }
  function writeSweepState(s) {
    try {
      fs.mkdirSync(stateDir, { recursive: true });
      const tmp = `${sweepStatePath}.tmp`;
      fs.writeFileSync(tmp, jsonSafe({ schema: SWEEP_STATE_SCHEMA, ...s }) + "\n", "utf-8");
      fs.renameSync(tmp, sweepStatePath);
      return readSweepState().atMs === s.atMs;
    } catch {
      return false;
    }
  }

  /**
   * Sweep the liquidation rewards (the branches' payout tokens) from the hot key to the owner's cold treasury: at most
   * one ERC-20 transfer per APEX_FELIX_SWEEP_MIN_INTERVAL_S (the slot is spent BEFORE signing, so a crash loop never
   * sweeps twice inside it), only for a balance worth >= APEX_FELIX_SWEEP_MIN_USD, through the same in-flight slot,
   * breaker, HYPE floor, daily budget and durable pending record as a liquidation. Never moves native HYPE.
   */
  async function maybeSweep(hypeUsd) {
    if (!config.sweepArmed) return null;
    if (!state.armed) return { status: "SWEEP_NOT_LIVE_ARMED" };
    const priced = state.branches.filter((b) => b.ok && b.payoutToken && b.priceE18 != null);
    const problem = sweepConfigProblem(config, state.from, state.branches.map((b) => b.payoutToken).filter(Boolean));
    if (problem) return { status: `SWEEP_REFUSED_${problem}` };
    if (!bcast) return { status: "SWEEP_NO_BROADCAST_ENDPOINT" };
    const last = readSweepState();
    if (last.corrupt) return { status: "SWEEP_STATE_CORRUPT", reason: `felix_sweep_state.json is ${last.corrupt}; check it, then remove it` };
    const nextAt = last.atMs == null ? 0 : last.atMs + config.sweepMinIntervalS * 1000;
    if (now() < nextAt) return { status: "SWEEP_RATE_LIMITED", nextAtUtc: new Date(nextAt).toISOString() };
    const gate = state.breaker.canBroadcast();
    if (!gate.ok) return { status: "SWEEP_BREAKER_BLOCKED", reason: gateReason(gate.reason) };
    if (state.txInFlight) return { status: "SKIP_TX_IN_FLIGHT" };
    if (!readPending().none) return { status: "SKIP_PENDING_TX_UNRECONCILED" };
    if (!priced.length) return { status: "SWEEP_NO_PRICED_TOKEN" };
    state.txInFlight = true;
    let hash = null;
    try {
      const me = state.from;
      const tokens = [...new Map(priced.map((b) => [b.payoutToken.toLowerCase(), { branch: b.branch, token: b.payoutToken, decimals: b.payoutDecimals ?? b.collDecimals, priceE18: b.priceE18 }])).values()];
      let bals, fresh, pendingNonce, latestNonce, balance;
      try {
        [bals, fresh, pendingNonce, latestNonce, balance] = await Promise.all([
          Promise.all(tokens.map((t) => bcast.call("eth_call", [{ to: t.token, data: SWEEP_ERC20.encodeFunctionData("balanceOf", [me]) }, "latest"]))),
          gasContext(bcast),
          bcast.call("eth_getTransactionCount", [me, "pending"]),
          bcast.call("eth_getTransactionCount", [me, "latest"]),
          bcast.call("eth_getBalance", [me, "latest"]),
        ]);
      } catch (err) {
        return { status: "SWEEP_PRESEND_READ_ERROR", reason: felixErr(err) };
      }
      const rows = tokens.map((t, i) => {
        try {
          return { ...t, raw: SWEEP_ERC20.decodeFunctionResult("balanceOf", bals[i])[0] };
        } catch {
          return { ...t, raw: null };
        }
      });
      const pick = pickRewardSweep(rows, usdToE18(config.sweepMinUsd));
      if (!pick) return { status: "SWEEP_BELOW_THRESHOLD" };
      const latestN = Number(BigInt(latestNonce));
      if (Number(BigInt(pendingNonce)) !== latestN) return { status: "SWEEP_SKIP_PENDING_NONCE" };
      if (!fresh.fees.ok) return { status: "SWEEP_SKIP_GAS_CAP" };
      const data = SWEEP_ERC20.encodeFunctionData("transfer", [config.sweepTreasury, pick.raw]);
      const est = BigInt(await bcast.call("eth_estimateGas", [{ from: me, to: pick.token, data }, "latest"]));
      const gasLimit = (est * 12n + 9n) / 10n;
      if (gasLimit > SWEEP_GAS_CAP) return { status: "SWEEP_SKIP_GAS_ABOVE_CAP", estGas: est.toString() };
      const { maxFeePerGas, maxPriorityFeePerGas } = fresh.fees;
      const worstGasWei = gasLimit * maxFeePerGas;
      if (BigInt(balance ?? 0) - worstGasWei < floorWei) return { status: "SWEEP_SKIP_OPERATOR_HYPE_LOW" };
      const room = state.breaker.room({ gasWei: worstGasWei, priorityWei: gasLimit * maxPriorityFeePerGas });
      if (!room.ok) return { status: "SWEEP_SKIP_DAILY_BUDGET", reason: room.reason };
      if (!writeSweepState({ atMs: now(), token: pick.token, amountRaw: pick.raw.toString() })) return { status: "SWEEP_STATE_UNWRITABLE" };
      const signed = await signer.signTransaction({ type: 2, chainId: CHAIN_ID, to: pick.token, data, value: 0n, nonce: latestN, gasLimit, maxFeePerGas, maxPriorityFeePerGas });
      const signedHash = ethers.Transaction.from(signed).hash;
      const gateSigned = state.breaker.canBroadcast();
      if (!gateSigned.ok) return { status: "SWEEP_BREAKER_BLOCKED_AFTER_SIGN", reason: gateReason(gateSigned.reason) };
      if (!readPending().none) return { status: "SKIP_PENDING_TX_UNRECONCILED" };
      const record = {
        hash: signedHash, nonce: latestN, from: me, kind: "REWARD_SWEEP", token: pick.token, amountRaw: pick.raw.toString(), treasury: config.sweepTreasury,
        signedAtUtc: new Date(now()).toISOString(), hypeUsd, maxFeePerGas: maxFeePerGas.toString(), gasLimit: gasLimit.toString(),
      };
      if (!writePending(record)) return { status: "SKIP_PENDING_RECORD_UNWRITABLE" };
      hash = signedHash;
      state.pending = record;
      try {
        await bcast.call("eth_sendRawTransaction", [signed]);
      } catch (err) {
        let seen = null;
        try {
          seen = await bcast.call("eth_getTransactionByHash", [hash]);
        } catch {
          seen = null;
        }
        if (!seen) {
          state.breaker.record({ status: "AMBIGUOUS_SEND", hypeUsd });
          return { status: "AMBIGUOUS_SEND", txHash: hash, reason: `sweep broadcast failed (${felixErr(err)}); pending record kept` };
        }
      }
      const rc = await waitReceipt(hash);
      if (!rc) {
        state.breaker.record({ status: "TX_TIMEOUT", hypeUsd });
        return { status: "TX_TIMEOUT", txHash: hash, reason: "sweep: no receipt in time; pending record kept" };
      }
      const gasWei = BigInt(rc.gasUsed) * receiptGasPrice(rc, maxFeePerGas);
      const ok = rc.status === "0x1";
      const charged = chargeOnce(record, { status: ok ? "SWEEP_CONFIRMED" : "TX_REVERTED_ONCHAIN", gasWei });
      if (!charged.ok) return { status: "CHARGE_NOT_PERSISTED", txHash: hash };
      if (clearPending()) state.pending = null;
      return { status: ok ? "SWEEP_CONFIRMED" : "SWEEP_REVERTED", txHash: hash, branch: pick.branch, token: pick.token, amountRaw: pick.raw.toString(), usd: e18ToUsd(pick.usdE18), gasWei: gasWei.toString() };
    } catch (err) {
      if (hash) {
        state.breaker.record({ status: "AMBIGUOUS_SEND", hypeUsd });
        return { status: "AMBIGUOUS_SEND", txHash: hash, reason: `${felixErr(err)}; pending record kept` };
      }
      return { status: "SWEEP_ERROR", reason: felixErr(err) };                 // nothing was sent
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
    // a pending record (an earlier ambiguous / timed-out send) is reconciled first, through the broadcast endpoint
    if (state.pending || !readPending().none) {
      try {
        state.pendingCheck = await reconcilePending(bcast || rpc);
      } catch (err) {
        state.pendingCheck = { ok: false, pending: true, reason: `PENDING_TX_UNRECONCILED: ${felixErr(err)}` };
      }
    }
    // unverified (set) branches are re-checked at most once a minute; unset ones never
    await Promise.all(state.branches.filter((b) => !b.ok && !b.unset && now() - b.checkedAt >= BRANCH_RECHECK_MS).map((b) => verifyBranch(b)));
    const [gctx, balance] = await Promise.all([
      gasContext(), readOperatorGas(bcast || rpc, state.from === VIRTUAL_LIQUIDATOR ? null : state.from, now),
    ]);
    state.operatorGas = balance;
    const live = state.branches.filter((b) => b.ok);

    // round A: price + trove count of every verified branch, one Multicall3 pass
    const headReqs = [];
    const segs = live.map((b) => {
      const calls = [...branchHeadCalls(b), ethCall(b.troveManager, FELIX_IFACE.troveManager, "getTroveIdsCount")];
      const at = headReqs.length;
      headReqs.push(...calls);
      return { b, at, n: calls.length };
    });
    const head = headReqs.length ? await readManyMulticall(rpc, headReqs, { chunkSize: config.multicallChunk }) : [];
    const ready = [];
    for (const { b, at, n } of segs) {
      const px = pickBranchHead(b.feedKind, head.slice(at, at + n - 1));
      const count = decodeResult(FELIX_IFACE.troveManager, "getTroveIdsCount", head[at + n - 1])?.[0];
      b.priceE18 = px.ok ? px.priceE18 : null;
      b.priceSource = px.ok ? px.source : null;
      if (!px.ok || count == null) {
        b.lastScan = { skipped: !px.ok ? px.reason : "TROVE_COUNT_UNREADABLE" };
        continue;
      }
      if (b.count !== Number(count) || now() - b.idsAt >= config.idsEveryMs) {
        try {
          b.lastIds = await refreshTroveIds(b, count);
        } catch (err) {
          stageErrors.push({ stage: `ids:${b.branch}`, error: felixErr(err) });
        }
      }
      ready.push(b);
    }

    // round B: the three reads of every trove due this scan, every branch in one Multicall3 pass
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
      stageErrors.push({ stage: "troves", error: felixErr(err) });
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
        collCompCapRaw: branchCap(b), atRiskMarginBp: config.atRiskMarginBp,
      };
      const evals = rows.map((r) => evaluateTroveCandidate(r, b, ctx));
      for (const e of evals) b.troves.set(String(e.troveId), { atRisk: Boolean(e.atRisk), liquidatable: e.liquidatable, reason: e.reason, icrBp: e.icrBp ?? null, zombie: e.zombie });
      if (full) b.lastFullAt = now();
      const zombies = evals.filter((e) => e.zombie);
      state.totals.zombiesSeen = Math.max(state.totals.zombiesSeen, zombies.length);
      const plan = buildBatchLiquidationPlan(evals, planOpts(b.branch, b.troveManager, gctx, hypeUsdE18));
      plans.push({ plan, evals, b });
      const healthy = evals.filter((e) => e.icrBp != null && !e.liquidatable && e.reason === "HEALTHY").sort((x, y) => x.icrBp - y.icrBp)[0];
      b.lastScan = { full, read: ids.length, unreadable: evals.filter((e) => e.reason === "TROVE_UNREADABLE").length };
      branchViews.push({
        branch: b.branch, feedKind: b.feedKind, sendEligible: b.sendEligible, troves: b.troveIds.length, read: ids.length, full,
        priceUsd: e18ToUsd(b.priceE18), priceSource: b.priceSource,
        liquidatable: evals.filter((e) => e.liquidatable).length, zombies: zombies.length, zombiesLiquidatable: zombies.filter((e) => e.liquidatable).length,
        unreadable: b.lastScan.unreadable, mismatched: evals.filter((e) => e.reason === "ICR_MISMATCH").length,
        closest: healthy ? { troveId: String(healthy.troveId), icrBp: healthy.icrBp, mcrBp: b.mcrBp } : null,
        plan: planView(plan),
      });
    }

    // simulate the best plans (highest planned net first) until one passes; send it only when armed
    const ordered = plans.filter((x) => x.plan.ok).sort((x, y) => (x.plan.netUsdE18 > y.plan.netUsdE18 ? -1 : x.plan.netUsdE18 < y.plan.netUsdE18 ? 1 : 0));
    let chosen = null;
    let blocked = null;                                                 // the best plan on a dry-run-only branch (armed)
    const tried = [];
    for (const x of ordered.slice(0, 3)) {
      let r;
      try {
        r = await simulateAndCost(x.plan, x.evals, gctx, hypeUsdE18, x.b);
      } catch (err) {
        r = { ok: false, plan: x.plan, reason: `SIM_ERROR: ${felixErr(err)}` };
      }
      tried.push({
        branch: x.plan.branch, ok: r.ok, reason: r.reason, estGas: r.sim?.estGas != null ? String(r.sim.estGas) : null,
        probedUsd: e18ToUsd(r.proceeds?.proceedsUsdE18), netUsd: e18ToUsd(r.final?.netUsdE18),
      });
      if (r.ok && state.armed && !x.b.sendEligible) {
        // Try the next plan when this feed has neither an enabled-state proof nor a supported independent anchor.
        if (!blocked) blocked = r;
        tried[tried.length - 1].sendBlocked = LEGACY_FEED_BLOCK_REASON;
        continue;
      }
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
    } else if (blocked) {
      state.totals.simulatedOpportunities += 1;
      chosen = blocked;
      execution = { status: `SKIP_${LEGACY_FEED_BLOCK_REASON}`, reason: LEGACY_FEED_BLOCK_REASON, branch: blocked.plan.branch };
    }
    state.lastPlan = chosen ? planView(chosen.plan) : null;
    // the reward sweep never competes with a liquidation: only on a scan that broadcast nothing
    const sweep = execution?.txHash ? null : await maybeSweep(hypeUsd);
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
      opportunity: chosen ? {
        ...planView(chosen.plan), estGas: String(chosen.sim.estGas), gasLimit: String(chosen.gasLimit), probedUsd: e18ToUsd(chosen.proceeds.proceedsUsdE18),
        netUsdAfterProbe: e18ToUsd(chosen.final.netUsdE18),
      } : null,
      tried,
      executionResult: execution,
      rewardSweep: sweep,
      pendingTx: state.pendingCheck?.pending ? state.pendingCheck : null,
      breaker: gate.ok ? "OK" : gateReason(gate.reason),
      breakerDetail: state.breaker.snapshot(),
      stageErrors,
    };
    appendEvent(event);
    writeStatus(event);
    return event;
  }

  // a final pass over everything written: URLs and token shapes (64-hex kept: our own tx hashes are public telemetry;
  // untrusted text was already reduced to codes + sanitized detail at its source)
  const scrub = (text) => sanitizeLogText(text, { hex64: false });

  function appendEvent(ev) {
    try {
      fs.mkdirSync(stateDir, { recursive: true });
      try {
        if (fs.statSync(eventsLog).size > config.logMaxBytes) fs.renameSync(eventsLog, `${eventsLog}.1`);
      } catch {
        // no log yet
      }
      fs.appendFileSync(eventsLog, scrub(jsonSafe(ev)) + "\n", "utf-8");
    } catch (err) {
      say(`[felix] event log write failed: ${felixErr(err)}`);
    }
  }

  function writeStatus(ev) {
    const st = {
      asOfUtc: ev.asOfUtc, mode: ev.mode, kitVersion: FELIX_KIT_VERSION, armed: state.armed, liquidator: state.from, liveBroadcast: ev.liveBroadcast,
      ...state.operatorGas, gasAsset: "HYPE", gasFloorWei: floorWei.toString(),
      lastBlock: ev.blockNumber, latencyMs: ev.latencyMs, scans: state.scans, breaker: ev.breaker, breakerDetail: state.breaker.snapshot(),
      branches: state.branches.map((b) => ({
        branch: b.branch, addressesRegistry: b.addressesRegistry || null, troveManager: b.troveManager || null, priceFeed: b.priceFeed || null,
        borrowerOperations: b.borrowerOperations || null, activePool: b.activePool || null, collToken: b.cfg?.collToken || null,
        payoutToken: b.payoutToken || null, payoutDecimals: b.payoutDecimals ?? null, feedKind: b.feedKind, sendEligible: b.sendEligible, mcrBp: b.mcrBp,
        collDecimals: b.collDecimals, ok: b.ok, reason: b.reason, troves: b.troveIds.length, priceUsd: e18ToUsd(b.priceE18), priceSource: b.priceSource,
        lastScan: b.lastScan,
      })),
      lastPlan: state.lastPlan, lastTx: state.lastTx, totals: state.totals, bigBlocks: state.bigBlocks, pendingTx: state.pendingCheck,
      dailyGasHype: Number(state.breaker.dailyGasWei) / 1e18,
      policy: {
        minProfitUsd: config.minProfitUsd, minDebtFeusd: config.minDebtFeusd, gasCompWei: config.gasCompWei.toString(), collCompBp: config.collCompBp,
        collCompCapUnits: config.collCompCapUnits, maxTxGas: config.maxTxGas, smallBlockCap: FELIX_SMALL_BLOCK_GAS_CAP, maxBatch: config.maxBatch,
        priorityGwei: config.priorityGwei, maxGasGwei: config.maxGasGwei, operatorFloorHype: ethers.formatEther(floorWei),
        maxRollingRevertGasUsd: config.maxRollingRevertGasUsd, revertWindowS: config.revertWindowS, maxConsecutiveReverts: config.maxConsecutiveReverts,
        revertCooldownS: config.revertCooldownS, maxDailyGasHype: config.maxDailyGasHype, maxBlockAgeS: config.maxBlockAgeS,
        priceSource: "fetchPrice only", proceeds: "Multicall3 probe, gross = min(planned, probed)",
      },
    };
    try {
      fs.mkdirSync(stateDir, { recursive: true });
      const tmp = `${statusPath}.tmp`;
      fs.writeFileSync(tmp, scrub(jsonSafe(st, 2)) + "\n", "utf-8");
      fs.renameSync(tmp, statusPath);
    } catch {
      // status is advisory
    }
  }

  return {
    init, scanOnce, state, simulatePlan, simulateProceeds, simulateAndCost, maybeSend, maybeSweep, gasContext, verifyBranch, checkSmallBlocks, refreshTroveIds,
    reconcilePending, readPending, say, floorWei,
  };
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
      else say(`[felix v2.4] RPC ${redactUrl(u)} is chain ${id}, not ${CHAIN_ID}: not used`);
    } catch (err) {
      say(`[felix v2.4] RPC ${redactUrl(u)} did not answer eth_chainId (${felixErr(err)}): not used`);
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
  const say = (msg) => console.log(sanitizeLogText(String(msg)));
  const warn = (msg) => console.error(sanitizeLogText(String(msg)));
  process.on("unhandledRejection", (err) => {
    warn(`[FATAL unhandled rejection] ${felixErr(err)}`);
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
  if (!urls.length) throw ownError(`no RPC endpoint answered chain ${CHAIN_ID} (${rpcUrls.map(redactUrl).join(", ")})`);
  const rpc = urls.length > 1
    ? makeFailoverRpc(urls, { retries: 1, timeoutMs: 4000, onSwitch: (s) => say(`[felix v2.4] RPC failover ${s.from} -> ${s.to}`) })
    : makeRpc(urls[0]);

  let signer = null;
  let provider = null;
  if (config.liveArmed) {
    const key = felixKey(process.env);
    if (!key) throw ownError("APEX_FELIX_LIVE_ARMED=1 requires APEX_FELIX_KEEPER_KEY (a fresh gas-only hot wallet)");
    // batchMaxCount 1: every request (the broadcast above all) goes out at once, never parked in a 10 ms batch window
    // after the post-signing HALT / breaker re-check
    provider = new ethers.JsonRpcProvider(urls[0], CHAIN_ID, { staticNetwork: true, cacheTimeout: -1, batchMaxCount: 1 });
    signer = new ethers.Wallet(key, provider);
    say(`[felix v2.4] every armed read, the broadcast and the receipt go through ${redactUrl(urls[0])} only`);
  }
  let midsCache = { at: 0, value: {} };
  const mids = async () => {
    if (Date.now() - midsCache.at < 15_000) return midsCache.value;
    midsCache = { at: Date.now(), value: await fetchHlMids() };
    return midsCache.value;
  };
  const keeper = createFelixKeeper({ rpc, config, signer, provider, mids, log: say });
  const info = await keeper.init();
  say(`[felix v2.4] ${info.mode} liquidator=${info.liquidator}${info.bigBlocks ? " | small blocks verified" : ""}`);
  for (const b of info.branches) say(`[felix v2.4] branch ${b.branch}: ${b.ok ? "verified" : b.reason}`);
  if (info.pending?.pending) say(`[felix v2.4] ${info.pending.reason}`);
  if (info.sweep) say(`[felix v2.6] reward sweep: ${info.sweep.armed ? `ON -> ${info.sweep.treasury} at >= $${info.sweep.minUsd}, at most every ${info.sweep.minIntervalS} s` : `off (${info.sweep.problem})`}`);
  const report = (ev) => say(
    `[#${ev.blockNumber} ${ev.gasGwei} gwei ${ev.latencyMs}ms ${ev.mode}] ` +
      (ev.branches.map((b) => `${b.branch}:${b.troves}tr/${b.liquidatable}liq/${b.zombies}zmb`).join(" ") || "no verified branch") +
      (ev.opportunity ? ` plan=${ev.opportunity.branch} x${ev.opportunity.troveIds.length} net=$${ev.opportunity.netUsdAfterProbe}` : "") +
      (ev.executionResult ? ` exec=${ev.executionResult.status}` : "") +
      (ev.rewardSweep ? ` sweep=${ev.rewardSweep.status}` : "") +
      (ev.pendingTx ? " PENDING_TX" : "") +
      (ev.breaker !== "OK" ? ` BREAKER=${ev.breaker}` : ""),
  );
  if (runOnce) {
    report(await keeper.scanOnce());
    return;
  }
  const runner = createCoalescedRunner(async () => report(await keeper.scanOnce()), { onError: (err) => warn(`[felix scan err] ${felixErr(err)}`) });
  say(`[felix v2.4] HTTP poll every ${pollMs} ms`);
  for (;;) {
    await runner.trigger();
    await sleep(pollMs);
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch((err) => {
    // only this keeper's own messages are printed as they are; anything else is its allowlisted code
    console.error(sanitizeLogText(`[FATAL] ${err?.felixOwn ? err.message : felixErr(err)}`));
    process.exit(1);
  });
}
