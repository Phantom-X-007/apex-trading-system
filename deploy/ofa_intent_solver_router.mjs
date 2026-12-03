/**
 * APEX Wave 31-D (Pure Lane A) — Clean EVM / HyperEVM Order-Flow Auction (OFA) &
 * Intent Solver Router (`CoW Protocol` / `UniswapX` / `MEV-Share` / `HyperEVM CoreWriter`).
 *
 * Hard Lines, Security & Mathematical Invariants:
 *   - ZERO external npm dependencies (Node 22 `node:crypto` built-in ONLY).
 *   - ZERO network I/O, ZERO disk writes, ZERO signing, ZERO transaction broadcasting
 *     (`LIVE_BROADCAST_CAPABLE === false`; fails closed if ANY `*_LIVE_ARMED` env var !== "0").
 *   - HARD LINE 1 COMPLIANCE (`enforceCleanBackrunOnly`): structurally refuses ANY sandwich,
 *     frontrun, pre-swap, JIT sandwich, or toxic bundle. ONLY clean backruns, peer-to-peer CoW
 *     matches, Dutch auction fills, atomic arbitrage, and delayed CoreWriter arbitrage are allowed.
 *   - DRIFT HARD-BLOCKLIST: `dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH` and any `drift*` identifier
 *     are blocked fail-closed across every solver vertical.
 *   - EXACT `BigInt` ARITHMETIC: wei, token atoms, bps, and sqrt/cbrt scaling with zero floats.
 *   - ZERO-TRUST TELEMETRY: `buildTelemetrySnapshot()` returns deterministic, JSON-safe, secret-free
 *     telemetry snapshots for Control Center v21.12.0.
 */

import crypto from "node:crypto";

// -----------------------------------------------------------------------------
// Constants & Verified Canonical Addresses
// -----------------------------------------------------------------------------

export const LIVE_BROADCAST_CAPABLE = false;
export const TELEMETRY_SCHEMA = "apex.ofa_intent_solver_router.v1";
export const CONTROL_CENTER_TARGET_VERSION = "21.12.0";

export const BPS = 10_000n;
export const TENTHS_BPS = 100_000n;
export const PROB_PPM = 1_000_000n;
export const WAD = 10n ** 18n;
export const SQRT_DELAY_SCALE = 1_000_000n;
export const NS_PER_MS = 1_000_000n;

export const MIN_MEV_SHARE_REBATE_BPS = 5_000n; // Mandatory >= 50% user rebate
export const MAX_MEV_SHARE_REBATE_BPS = 9_999n;
export const DEFAULT_MAX_COW_SOLVER_SURPLUS_SHARE_BPS = 5_000n;

// HyperEVM (chain 999) verified system contract addresses (40-hex EVM addresses)
export const HYPEREVM_CHAIN_ID = 999n;
export const HYPEREVM_READ_PRECOMPILE_BASE = "0x0000000000000000000000000000000000000800";
export const HYPEREVM_CORE_WRITER_ADDRESS = "0x3333333333333333333333333333333333333333";
// HyperCore read-precompile roles (Wave 58: corrected off-by-one; 0x806 is markPx, 0x809 is the L1 block number)
export const HYPEREVM_PRICE_PRECOMPILES = Object.freeze({
  markPx: "0x0000000000000000000000000000000000000806",
  oraclePx: "0x0000000000000000000000000000000000000807",
  spotPx: "0x0000000000000000000000000000000000000808",
  bbo: "0x000000000000000000000000000000000000080e",
});
export const HYPEREVM_L1_BLOCK_NUMBER_PRECOMPILE = "0x0000000000000000000000000000000000000809";

export const HYPEREVM_VERIFIED_READ_PRECOMPILES = Object.freeze(
  new Set([
    HYPEREVM_READ_PRECOMPILE_BASE, // position
    "0x0000000000000000000000000000000000000801", // spotBalance
    "0x0000000000000000000000000000000000000802", // vaultEquity
    "0x0000000000000000000000000000000000000803", // withdrawable
    "0x0000000000000000000000000000000000000804", // delegations
    "0x0000000000000000000000000000000000000805", // delegatorSummary
    "0x0000000000000000000000000000000000000806", // markPx (Wave 58: was mislabelled; 0x807 is oraclePx)
    "0x0000000000000000000000000000000000000807", // oraclePx
    "0x0000000000000000000000000000000000000808", // spotPx
    "0x0000000000000000000000000000000000000809", // l1BlockNumber (sanity check, not a price)
    "0x000000000000000000000000000000000000080e", // bbo
  ]),
);

// Ground-truth HyperCore fee defaults (docs/GROUND_TRUTH.md §1.1) in tenths of a bp
export const DEFAULT_HYPERCORE_PERP_TAKER_TENTHS_BPS = 45n; // 4.5 bps
export const DEFAULT_HYPEREVM_AMM_FEE_TENTHS_BPS = 50n; // 5.0 bps
export const DEFAULT_MAX_PRECOMPILE_QUOTE_AGE_MS = 2_000n;

// Drift $285M exploit hard blocklist
export const DRIFT_PROGRAM_ID = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH";
const BLOCKED_PROTOCOL_IDS = Object.freeze(
  new Set([
    "drift",
    "drift_v2",
    "driftv2",
    "drift-v2",
    "drift_protocol",
    "drift-protocol",
    "drift_lend",
    "drift_perp",
    "drift_spot",
    DRIFT_PROGRAM_ID.toLowerCase(),
  ]),
);

// Hard Line 1 clean-only allowlist & toxic strategy denylist
export const CLEAN_OFA_STRATEGIES = Object.freeze(
  new Set([
    "clean_backrun",
    "cow_p2p_match",
    "dutch_auction_fill",
    "atomic_arbitrage",
    "corewriter_delayed_arb",
  ]),
);

const TOXIC_STRATEGY_RE =
  /(?:sandwich|front[\s_-]?run|pre[\s_-]?swap|victim[\s_-]?squeeze|toxic|uncle[\s_-]?bandit|time[\s_-]?bandit|jit[\s_-]?sandwich|slippage[\s_-]?extract|back[\s_-]?and[\s_-]?front)/i;

const SIGNED_INT_STR_RE = /^[+-]?\d{1,78}$/;
const EVM_ADDR_RE = /^0x[0-9a-fA-F]{40}$/;

// Secret & URL scrubbing patterns (lookbehind avoids underscore `_` word-boundary bypasses)
const URL_TOKEN_RE = /(?<![a-zA-Z0-9])[a-z][a-z0-9+.-]{1,15}:\/\/[^\s"'`<>\\]+/gi;
const BEARER_RE = /(?<![a-zA-Z0-9])(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}/gi;
const SK_TOKEN_RE = /(?<![a-zA-Z0-9])sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9-]{12,}/g;
const GH_TOKEN_RE = /(?<![a-zA-Z0-9])gh[pousr]_[A-Za-z0-9]{12,}/g;
const AWS_KEY_RE = /(?<![a-zA-Z0-9])AKIA[0-9A-Z]{16}/g;
const HEX64_RE = /(?<![a-zA-Z0-9])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])/g;
const KV_SECRET_RE =
  /((?:^|[^a-zA-Z0-9])(?:api[-_]?key|apikey|x[-_]api[-_]key|(?:access[-_]?)?token|auth(?:orization)?|secret(?:[-_]?key)?|password|private[-_]?key|mnemonic|seed[-_]?phrase)\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s&#,;]+)/gi;
const KEYPAIR_ARRAY_RE = /\[\s*(?:\d{1,3}\s*,\s*){31,63}\d{1,3}\s*\]/g;

// -----------------------------------------------------------------------------
// Typed Errors
// -----------------------------------------------------------------------------

export class LiveArmViolationError extends Error {
  constructor(message) {
    super(message);
    this.name = "LiveArmViolationError";
    this.code = "LIVE_ARM_FORBIDDEN";
  }
}

export class BlockedProtocolError extends Error {
  constructor(protocol, context = "venue") {
    super(
      `Protocol explicitly blocked by APEX safety policy (Drift exclusion) in ${context}: ${scrubTelemetryText(protocol).slice(0, 64)}`,
    );
    this.name = "BlockedProtocolError";
    this.code = "BLOCKED_PROTOCOL_DRIFT";
    this.protocol = scrubTelemetryText(protocol);
    this.context = String(context);
  }
}

export class HardLine1ComplianceError extends Error {
  constructor(code, message) {
    super(message);
    this.name = "HardLine1ComplianceError";
    this.code = code;
  }
}

export class MonotonicClockError extends Error {
  constructor(message) {
    super(message);
    this.name = "MonotonicClockError";
    this.code = "NON_MONOTONIC_HRTIME";
  }
}

// -----------------------------------------------------------------------------
// Zero-Trust Safety Helpers & Exact BigInt Math
// -----------------------------------------------------------------------------

/** Scrubs URLs, tokens, API keys, hex64 secrets, and keypair arrays. Never throws. */
export function scrubTelemetryText(input) {
  try {
    if (input == null) return "";
    const s = typeof input === "string" ? input : String(input);
    return s
      .replace(URL_TOKEN_RE, "[REDACTED_URL]")
      .replace(BEARER_RE, "[REDACTED_AUTH]")
      .replace(SK_TOKEN_RE, "[REDACTED_KEY]")
      .replace(GH_TOKEN_RE, "[REDACTED_TOKEN]")
      .replace(AWS_KEY_RE, "[REDACTED_AWS]")
      .replace(HEX64_RE, "[REDACTED_HEX64]")
      .replace(KV_SECRET_RE, "$1[REDACTED]")
      .replace(KEYPAIR_ARRAY_RE, "[REDACTED_KEYPAIR]");
  } catch {
    return "[unprintable]";
  }
}

/** Fail-closed disarmed guard: refuses ANY `*_LIVE_ARMED` env variable !== "0". */
export function enforceOfaDisarmed(env = process.env, { requireExplicitZero = false } = {}) {
  if (env == null || typeof env !== "object") {
    throw new LiveArmViolationError("Environment object missing; cannot verify *_LIVE_ARMED=0");
  }
  if (LIVE_BROADCAST_CAPABLE !== false) {
    throw new LiveArmViolationError("LIVE_BROADCAST_CAPABLE must remain strictly false");
  }
  if (requireExplicitZero && env.OFA_SOLVER_LIVE_ARMED !== "0") {
    throw new LiveArmViolationError('OFA_SOLVER_LIVE_ARMED must be explicitly set to "0"');
  }
  for (const [key, val] of Object.entries(env)) {
    if (/_LIVE_ARMED$/i.test(key) && val !== undefined && val !== "0") {
      throw new LiveArmViolationError(
        `${key} must be "0" in Pure Lane A disarmed mode (fail-closed before solver routing)`,
      );
    }
  }
  return Object.freeze({
    armed: false,
    mode: "DISARMED_SOLVER_DRY_RUN_ONLY",
    liveBroadcastCapable: false,
  });
}

/** Returns true if identifier matches Drift program ID or any `drift*` variant. */
export function isBlockedProtocol(value) {
  if (value == null) return false;
  const raw = String(value).trim();
  if (!raw) return false;
  const lower = raw.toLowerCase();
  if (BLOCKED_PROTOCOL_IDS.has(lower)) return true;
  if (lower.includes(DRIFT_PROGRAM_ID.toLowerCase())) return true;
  if (/(?:^|[^a-z0-9])drift(?:[^a-z0-9]|v\d|lend|perp|spot|amm|vault|protocol|$)/i.test(lower)) {
    return true;
  }
  if (lower.startsWith("drift")) return true;
  return false;
}

export function assertProtocolAllowed(value, context = "venue") {
  if (Array.isArray(value)) {
    for (const item of value) assertProtocolAllowed(item, context);
    return value;
  }
  if (isBlockedProtocol(value)) {
    throw new BlockedProtocolError(value, context);
  }
  return value;
}

export function toStrictBigInt(value, label = "value", { min = null, max = null } = {}) {
  let out;
  if (typeof value === "bigint") {
    out = value;
  } else if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) {
      throw new RangeError(`${label} must be a safe integer, got ${value}`);
    }
    out = BigInt(value);
  } else if (typeof value === "string") {
    const s = value.trim();
    if (!s || !SIGNED_INT_STR_RE.test(s)) {
      throw new RangeError(`${label} is not a valid base-10 integer string`);
    }
    out = BigInt(s);
  } else {
    throw new TypeError(`${label} must be BigInt, safe integer, or base-10 integer string`);
  }
  if (min !== null && out < min) {
    throw new RangeError(`${label} (${out}) must be >= ${min}`);
  }
  if (max !== null && out > max) {
    throw new RangeError(`${label} (${out}) must be <= ${max}`);
  }
  return out;
}

export function mulDivDown(a, b, d) {
  if (typeof a !== "bigint" || typeof b !== "bigint" || typeof d !== "bigint") {
    throw new TypeError("mulDivDown requires BigInt arguments");
  }
  if (a < 0n || b < 0n || d <= 0n) {
    throw new RangeError("mulDivDown requires a >= 0, b >= 0, d > 0");
  }
  return (a * b) / d;
}

export function mulDivUp(a, b, d) {
  if (typeof a !== "bigint" || typeof b !== "bigint" || typeof d !== "bigint") {
    throw new TypeError("mulDivUp requires BigInt arguments");
  }
  if (a < 0n || b < 0n || d <= 0n) {
    throw new RangeError("mulDivUp requires a >= 0, b >= 0, d > 0");
  }
  const prod = a * b;
  if (prod === 0n) return 0n;
  return (prod + d - 1n) / d;
}

export function divFloor(num, den) {
  if (typeof num !== "bigint" || typeof den !== "bigint") {
    throw new TypeError("divFloor requires BigInt arguments");
  }
  if (den <= 0n) {
    throw new RangeError("divFloor requires den > 0n");
  }
  if (num >= 0n) return num / den;
  return -((-num + den - 1n) / den);
}

export function minBigInt(...values) {
  if (!values.length) throw new RangeError("minBigInt requires at least one argument");
  let best = values[0];
  for (let i = 1; i < values.length; i++) {
    if (values[i] < best) best = values[i];
  }
  return best;
}

export function maxBigInt(...values) {
  if (!values.length) throw new RangeError("maxBigInt requires at least one argument");
  let best = values[0];
  for (let i = 1; i < values.length; i++) {
    if (values[i] > best) best = values[i];
  }
  return best;
}

/** Exact integer square root rounded DOWN: floor(sqrt(n)). */
export function isqrt(n) {
  if (typeof n !== "bigint" || n < 0n) throw new RangeError("isqrt requires non-negative BigInt");
  if (n < 2n) return n;
  let x0 = n;
  let x1 = (x0 + 1n) >> 1n;
  while (x1 < x0) {
    x0 = x1;
    x1 = (x0 + n / x0) >> 1n;
  }
  return x0;
}

/** Exact integer square root rounded UP: ceil(sqrt(n)) for conservative risk buffers. */
export function isqrtUp(n) {
  const root = isqrt(n);
  return root * root < n ? root + 1n : root;
}

/** Exact integer cube root rounded DOWN: floor(cbrt(n)). */
export function icbrt(n) {
  if (typeof n !== "bigint" || n < 0n) throw new RangeError("icbrt requires non-negative BigInt");
  if (n < 2n) return n;
  const bitLen = n.toString(2).length;
  let x = 1n << BigInt(Math.ceil(bitLen / 3));
  while (true) {
    const xNext = (2n * x + n / (x * x)) / 3n;
    if (xNext >= x) break;
    x = xNext;
  }
  while ((x + 1n) * (x + 1n) * (x + 1n) <= n) x += 1n;
  while (x * x * x > n) x -= 1n;
  return x;
}

function normalizeEvmAddress(addr, label = "address") {
  if (typeof addr !== "string" || !EVM_ADDR_RE.test(addr.trim())) {
    throw new TypeError(`${label} must be a valid 20-byte 0x EVM address`);
  }
  return addr.trim().toLowerCase();
}

// -----------------------------------------------------------------------------
// 1. Hard Line 1 Compliance Guard: enforceCleanBackrunOnly
// -----------------------------------------------------------------------------

/**
 * Structurally enforces APEX Hard Line 1:
 *   - Refuses ANY sandwich, frontrun, pre-swap, JIT sandwich, or toxic bundle.
 *   - Permits ONLY `clean_backrun`, `cow_p2p_match`, `dutch_auction_fill`,
 *     `atomic_arbitrage`, and `corewriter_delayed_arb`.
 *   - Enforces strict post-target ordering (`txIndex > targetTxIndex`, zero searcher txs
 *     before or equal to `targetTxIndex`).
 *   - Enforces Drift hard-blocklist on protocol / venue / tokens / accounts.
 */
export function enforceCleanBackrunOnly(spec = {}, { throwOnViolation = true } = {}) {
  const fail = (code, reason) => {
    if (throwOnViolation) {
      throw new HardLine1ComplianceError(code, reason);
    }
    return Object.freeze({
      ok: false,
      allowed: false,
      compliant: false,
      code,
      reason: scrubTelemetryText(reason),
    });
  };

  if (!spec || typeof spec !== "object") {
    return fail("INVALID_BUNDLE_SPEC", "Bundle specification must be an object");
  }

  // Drift check across metadata fields
  const driftFields = [
    spec.protocol,
    spec.venue,
    spec.router,
    spec.pool,
    ...(Array.isArray(spec.tokens) ? spec.tokens : []),
    ...(Array.isArray(spec.accounts) ? spec.accounts : []),
  ];
  for (const field of driftFields) {
    if (isBlockedProtocol(field)) {
      return fail("BLOCKED_PROTOCOL_DRIFT", "Drift protocol/account is permanently blocked");
    }
  }

  // Explicit toxic boolean flags
  if (spec.isSandwich === true) {
    return fail("SANDWICH_FORBIDDEN", "Hard Line 1: sandwich bundles are strictly forbidden");
  }
  if (spec.isFrontrun === true) {
    return fail("FRONTRUN_FORBIDDEN", "Hard Line 1: frontrunning is strictly forbidden");
  }
  if (spec.extractsUserSlippage === true) {
    return fail(
      "TOXIC_SLIPPAGE_EXTRACTION_FORBIDDEN",
      "Hard Line 1: user slippage extraction is strictly forbidden",
    );
  }
  if (spec.frontrunTxCount != null) {
    try {
      const frCount = toStrictBigInt(spec.frontrunTxCount, "frontrunTxCount", { min: 0n });
      if (frCount > 0n) {
        return fail("FRONTRUN_FORBIDDEN", "Hard Line 1: non-zero frontrunTxCount is forbidden");
      }
    } catch {
      return fail("INVALID_FRONTRUN_TX_COUNT", "frontrunTxCount must be a non-negative integer");
    }
  }

  // Inspect strategy / bundleType / action / role labels against toxic denylist AND clean allowlist
  const textLabels = [spec.strategy, spec.bundleType, spec.action, spec.role, spec.position];
  for (const lbl of textLabels) {
    if (lbl == null) continue;
    const s = String(lbl).trim();
    if (TOXIC_STRATEGY_RE.test(s)) {
      const isSand = /sandwich|back[\s_-]?and[\s_-]?front/i.test(s);
      const isFront = /front[\s_-]?run|pre[\s_-]?swap/i.test(s);
      const code = isSand
        ? "SANDWICH_FORBIDDEN"
        : isFront
          ? "FRONTRUN_FORBIDDEN"
          : "TOXIC_STRATEGY_FORBIDDEN";
      return fail(code, `Hard Line 1 rejected toxic label: ${scrubTelemetryText(s)}`);
    }
  }

  const strategy = String(spec.strategy ?? "clean_backrun").trim().toLowerCase();
  if (!CLEAN_OFA_STRATEGIES.has(strategy)) {
    return fail(
      "UNAPPROVED_STRATEGY_CLASS",
      `Strategy "${scrubTelemetryText(strategy)}" is not in the Hard Line 1 clean allowlist`,
    );
  }

  // Strict single-tx index ordering check (`txIndex > targetTxIndex`)
  if (spec.targetTxIndex != null && spec.txIndex != null) {
    let targetIdx;
    let backrunIdx;
    try {
      targetIdx = toStrictBigInt(spec.targetTxIndex, "targetTxIndex", { min: 0n });
      backrunIdx = toStrictBigInt(spec.txIndex, "txIndex", { min: 0n });
    } catch {
      return fail("INVALID_TX_INDEX", "targetTxIndex and txIndex must be non-negative integers");
    }
    if (backrunIdx < targetIdx) {
      return fail(
        "FRONTRUN_FORBIDDEN",
        `Hard Line 1: txIndex (${backrunIdx}) precedes targetTxIndex (${targetIdx})`,
      );
    }
    if (backrunIdx === targetIdx) {
      return fail(
        "INVALID_BACKRUN_POSITION",
        `Backrun txIndex (${backrunIdx}) must be strictly greater than targetTxIndex (${targetIdx})`,
      );
    }
  }

  // Multi-tx bundle ordering check (`txs` array)
  if (Array.isArray(spec.txs) && spec.txs.length > 0) {
    let targetIdx = null;
    if (spec.targetTxIndex != null) {
      try {
        targetIdx = toStrictBigInt(spec.targetTxIndex, "targetTxIndex", { min: 0n });
      } catch {
        return fail("INVALID_TX_INDEX", "targetTxIndex must be a non-negative integer");
      }
    }

    let targetPosInArray = -1;
    for (let i = 0; i < spec.txs.length; i++) {
      const tx = spec.txs[i];
      if (!tx || typeof tx !== "object") {
        return fail("INVALID_BUNDLE_TX", "Every bundle tx entry must be an object");
      }
      if (tx.role != null && TOXIC_STRATEGY_RE.test(String(tx.role))) {
        const isSand = /sandwich/i.test(String(tx.role));
        return fail(
          isSand ? "SANDWICH_FORBIDDEN" : "FRONTRUN_FORBIDDEN",
          `Hard Line 1 rejected toxic tx role: ${scrubTelemetryText(tx.role)}`,
        );
      }
      if (tx.isTarget === true) {
        targetPosInArray = i;
        if (targetIdx === null && tx.index != null) {
          targetIdx = toStrictBigInt(tx.index, "tx.index", { min: 0n });
        }
      }
    }

    let searcherBeforeTarget = 0;
    let searcherAfterTarget = 0;
    for (let i = 0; i < spec.txs.length; i++) {
      const tx = spec.txs[i];
      if (tx.isTarget === true) continue;
      const isSearcher = tx.isSearcher !== false;
      if (!isSearcher) continue;

      if (targetIdx !== null && tx.index != null) {
        let idx;
        try {
          idx = toStrictBigInt(tx.index, "tx.index", { min: 0n });
        } catch {
          return fail("INVALID_TX_INDEX", "tx.index must be a non-negative integer");
        }
        if (idx < targetIdx) searcherBeforeTarget += 1;
        else if (idx > targetIdx) searcherAfterTarget += 1;
        else {
          return fail(
            "INVALID_BACKRUN_POSITION",
            `Searcher tx collides with targetTxIndex (${targetIdx})`,
          );
        }
      } else if (targetPosInArray >= 0) {
        if (i < targetPosInArray) searcherBeforeTarget += 1;
        else if (i > targetPosInArray) searcherAfterTarget += 1;
      }
    }

    if (searcherBeforeTarget > 0 && searcherAfterTarget > 0) {
      return fail(
        "SANDWICH_FORBIDDEN",
        "Hard Line 1: searcher transactions flank user target transaction (sandwich pattern)",
      );
    }
    if (searcherBeforeTarget > 0) {
      return fail(
        "FRONTRUN_FORBIDDEN",
        "Hard Line 1: searcher transaction placed before user target transaction (frontrun pattern)",
      );
    }
    if (strategy === "clean_backrun" && (targetIdx !== null || targetPosInArray >= 0) && searcherAfterTarget === 0) {
      return fail("MISSING_BACKRUN_TX", "clean_backrun bundle contains no post-target searcher tx");
    }
  }

  return Object.freeze({
    ok: true,
    allowed: true,
    compliant: true,
    code: "OK",
    strategy,
    positionVerified: true,
  });
}

// -----------------------------------------------------------------------------
// 2. CoW Protocol Batch Ring / Coincidence-of-Wants Matcher (2-Way & 3-Way)
// -----------------------------------------------------------------------------

function computeSurplusAndFee(grossBuy, sellFilled, origSell, origMinBuy, solverSurplusShareBps) {
  const requiredMinBuy = mulDivUp(sellFilled, origMinBuy, origSell);
  if (grossBuy < requiredMinBuy) {
    return null;
  }
  const grossSurplus = grossBuy - requiredMinBuy;
  const solverFee =
    solverSurplusShareBps > 0n
      ? mulDivDown(grossSurplus, solverSurplusShareBps, BPS)
      : 0n;
  const userBuyReceived = grossBuy - solverFee;
  const userSurplus = userBuyReceived - requiredMinBuy;
  return {
    requiredMinBuy,
    grossSurplus,
    solverFee,
    userBuyReceived,
    userSurplus,
  };
}

function tryBuildTwoWayCowMatch(o1, o2, solverSurplusShareBps) {
  // o1: A -> B (S1, B1), o2: B -> A (S2, B2)
  const S1 = o1.remSell;
  const B1 = o1.remMinBuy;
  const S2 = o2.remSell;
  const B2 = o2.remMinBuy;
  if (S1 <= 0n || B1 <= 0n || S2 <= 0n || B2 <= 0n) return null;

  // Exact BigInt crossability: B1 / S1 <= S2 / B2  <=>  B1 * B2 <= S1 * S2
  if (B1 * B2 > S1 * S2) return null;

  // Fair uniform midpoint clearing price ratio B/A = (B1*B2 + S1*S2) / (2*S1*B2)
  const pNum = B1 * B2 + S1 * S2;
  const pDen = 2n * S1 * B2;

  const aMaxFromO2 = (S2 * pDen) / pNum;
  let a = minBigInt(S1, aMaxFromO2);
  if (a <= 0n) return null;

  let b = (a * pNum) / pDen;
  const minBForO1 = mulDivUp(a, o1.origMinBuy, o1.origSell);
  if (b < minBForO1) b = minBForO1;

  // When o2 is the bottleneck (a === aMaxFromO2 < S1), snap b up to S2 if both exact limits
  // still hold, eliminating 1-wei rounding dust fragmentation on o2.
  if (
    a === aMaxFromO2 &&
    a < S1 &&
    b < S2 &&
    S2 * o1.origSell >= a * o1.origMinBuy &&
    a * o2.origSell >= S2 * o2.origMinBuy
  ) {
    b = S2;
  }

  // Ensure b <= S2 and exact limit checks for both orders against ORIGINAL limit ratios
  if (b > S2) {
    b = S2;
    a = minBigInt(S1, (b * pDen) / pNum);
    const minAForO2 = mulDivUp(b, o2.origMinBuy, o2.origSell);
    if (a < minAForO2) a = minAForO2;
  }

  if (a <= 0n || a > S1 || b <= 0n || b > S2) return null;
  if (b * o1.origSell < a * o1.origMinBuy) return null;
  if (a * o2.origSell < b * o2.origMinBuy) return null;

  // Fill-or-kill enforcement (also check exact full-fill clearing when FOK is requested)
  if ((!o1.partiallyFillable && a !== o1.origSell) || (!o2.partiallyFillable && b !== o2.origSell)) {
    if (
      o1.remSell === o1.origSell &&
      o2.remSell === o2.origSell &&
      S2 * o1.origSell >= S1 * o1.origMinBuy &&
      S1 * o2.origSell >= S2 * o2.origMinBuy
    ) {
      a = S1;
      b = S2;
    } else {
      return null;
    }
  }

  const leg1 = computeSurplusAndFee(b, a, o1.origSell, o1.origMinBuy, solverSurplusShareBps);
  const leg2 = computeSurplusAndFee(a, b, o2.origSell, o2.origMinBuy, solverSurplusShareBps);
  if (!leg1 || !leg2) return null;

  // Exact uniform clearing price (B per A in WAD, and token price vector anchored at A = WAD)
  const clearingPriceBPerAWad = mulDivDown(b, WAD, a);
  const clearingPriceAPerBWad = mulDivDown(a, WAD, b);

  // Surplus ratio score (exact BigInt in bps) for greedy prioritization
  const totalOverlapScore = a * b;

  return {
    type: "2-way",
    tokens: [o1.sellToken, o1.buyToken],
    ammFeePaid: 0n,
    uniformClearingPricesWad: {
      [o1.sellToken]: WAD,
      [o1.buyToken]: clearingPriceAPerBWad,
    },
    pairClearingPriceWad: clearingPriceBPerAWad,
    totalOverlapScore,
    legs: [
      {
        intentId: o1.id,
        sellToken: o1.sellToken,
        buyToken: o1.buyToken,
        sellFilled: a,
        grossBuyAmount: b,
        buyReceived: leg1.userBuyReceived,
        requiredMinBuy: leg1.requiredMinBuy,
        userSurplus: leg1.userSurplus,
        solverFee: leg1.solverFee,
      },
      {
        intentId: o2.id,
        sellToken: o2.sellToken,
        buyToken: o2.buyToken,
        sellFilled: b,
        grossBuyAmount: a,
        buyReceived: leg2.userBuyReceived,
        requiredMinBuy: leg2.requiredMinBuy,
        userSurplus: leg2.userSurplus,
        solverFee: leg2.solverFee,
      },
    ],
    indices: [o1.idx, o2.idx],
    fills: [a, b],
  };
}

function tryBuildThreeWayCowRing(o1, o2, o3, solverSurplusShareBps) {
  // o1: A -> B, o2: B -> C, o3: C -> A
  const S1 = o1.remSell;
  const B1 = o1.remMinBuy;
  const S2 = o2.remSell;
  const B2 = o2.remMinBuy;
  const S3 = o3.remSell;
  const B3 = o3.remMinBuy;
  if (S1 <= 0n || B1 <= 0n || S2 <= 0n || B2 <= 0n || S3 <= 0n || B3 <= 0n) return null;

  // Exact BigInt 3-way ring feasibility: B1 * B2 * B3 <= S1 * S2 * S3
  const rhs = S1 * S2 * S3;
  const lhs = B1 * B2 * B3;
  if (lhs > rhs) return null;

  // Fair cube-root surplus multiplier m >= WAD across the 3 legs:
  // m = floor(cbrt((S1*S2*S3 * WAD^3) / (B1*B2*B3)))
  const wadCubed = WAD * WAD * WAD;
  const m = maxBigInt(WAD, icbrt((rhs * wadCubed) / lhs));

  const num1 = B1 * m;
  const den1 = S1 * WAD;
  const num2 = B2 * m;
  const den2 = S2 * WAD;

  const aMax1 = S1;
  const aMax2 = (S2 * den1) / num1;
  const aMax3 = (S3 * den1 * den2) / (num1 * num2);
  let a = minBigInt(aMax1, aMax2, aMax3);
  if (a <= 0n) return null;

  const resolveForA = (candA, roundNearest = true) => {
    if (candA <= 0n || candA > S1) return null;
    let b = roundNearest
      ? minBigInt(S2, (candA * num1 + den1 / 2n) / den1)
      : (candA * num1) / den1;
    const minB = mulDivUp(candA, o1.origMinBuy, o1.origSell);
    if (b < minB) b = minB;
    if (b <= 0n || b > S2) return null;

    let c = roundNearest
      ? minBigInt(S3, (b * num2 + den2 / 2n) / den2)
      : (b * num2) / den2;
    const minC = mulDivUp(b, o2.origMinBuy, o2.origSell);
    if (c < minC) c = minC;
    if (c <= 0n || c > S3) return null;

    // Exact original limit checks for all 3 legs
    if (b * o1.origSell < candA * o1.origMinBuy) return null;
    if (c * o2.origSell < b * o2.origMinBuy) return null;
    if (candA * o3.origSell < c * o3.origMinBuy) return null;
    return { a: candA, b, c };
  };

  let solved = resolveForA(a, true) ?? resolveForA(a, false);
  if (!solved && a > 1n) {
    solved = resolveForA(a - 1n, true) ?? resolveForA(a - 1n, false);
  }
  if (!solved) return null;

  a = solved.a;
  let { b, c } = solved;

  // Fill-or-kill enforcement (also check exact full-fill ring clearing when FOK is requested)
  if (
    (!o1.partiallyFillable && a !== o1.origSell) ||
    (!o2.partiallyFillable && b !== o2.origSell) ||
    (!o3.partiallyFillable && c !== o3.origSell)
  ) {
    if (
      o1.remSell === o1.origSell &&
      o2.remSell === o2.origSell &&
      o3.remSell === o3.origSell &&
      S2 * o1.origSell >= S1 * o1.origMinBuy &&
      S3 * o2.origSell >= S2 * o2.origMinBuy &&
      S1 * o3.origSell >= S3 * o3.origMinBuy
    ) {
      a = S1;
      b = S2;
      c = S3;
    } else {
      return null;
    }
  }

  const leg1 = computeSurplusAndFee(b, a, o1.origSell, o1.origMinBuy, solverSurplusShareBps);
  const leg2 = computeSurplusAndFee(c, b, o2.origSell, o2.origMinBuy, solverSurplusShareBps);
  const leg3 = computeSurplusAndFee(a, c, o3.origSell, o3.origMinBuy, solverSurplusShareBps);
  if (!leg1 || !leg2 || !leg3) return null;

  // Exact uniform clearing price vector anchored at token A = WAD (a*P_A = b*P_B = c*P_C)
  const priceA = WAD;
  const priceB = mulDivDown(WAD, a, b);
  const priceC = mulDivDown(WAD, a, c);

  return {
    type: "3-way",
    tokens: [o1.sellToken, o2.sellToken, o3.sellToken],
    ammFeePaid: 0n,
    uniformClearingPricesWad: {
      [o1.sellToken]: priceA,
      [o2.sellToken]: priceB,
      [o3.sellToken]: priceC,
    },
    totalOverlapScore: a * b * c,
    legs: [
      {
        intentId: o1.id,
        sellToken: o1.sellToken,
        buyToken: o1.buyToken,
        sellFilled: a,
        grossBuyAmount: b,
        buyReceived: leg1.userBuyReceived,
        requiredMinBuy: leg1.requiredMinBuy,
        userSurplus: leg1.userSurplus,
        solverFee: leg1.solverFee,
      },
      {
        intentId: o2.id,
        sellToken: o2.sellToken,
        buyToken: o2.buyToken,
        sellFilled: b,
        grossBuyAmount: c,
        buyReceived: leg2.userBuyReceived,
        requiredMinBuy: leg2.requiredMinBuy,
        userSurplus: leg2.userSurplus,
        solverFee: leg2.solverFee,
      },
      {
        intentId: o3.id,
        sellToken: o3.sellToken,
        buyToken: o3.buyToken,
        sellFilled: c,
        grossBuyAmount: a,
        buyReceived: leg3.userBuyReceived,
        requiredMinBuy: leg3.requiredMinBuy,
        userSurplus: leg3.userSurplus,
        solverFee: leg3.solverFee,
      },
    ],
    indices: [o1.idx, o2.idx, o3.idx],
    fills: [a, b, c],
  };
}

/**
 * CoW Protocol Batch Ring / Coincidence-of-Wants Matcher.
 *
 * Finds exact `BigInt` 2-way and 3-way peer-to-peer intent overlaps inside an auction batch:
 *   - ZERO AMM swap fee (`ammFeePaid === 0n`)
 *   - Exact uniform clearing prices per matched pair / ring
 *   - Exact token conservation across every token (`totalSold === totalBoughtByUsers + totalSolverFee`)
 *   - Strict limit-price & surplus-split enforcement (`solverSurplusShareBps` applies to surplus ONLY)
 */
export function matchCowIntentBatch(
  intents,
  {
    solverSurplusShareBps = 0n,
    maxSolverSurplusShareBps = DEFAULT_MAX_COW_SOLVER_SURPLUS_SHARE_BPS,
    allowThreeWayRings = true,
  } = {},
) {
  if (!Array.isArray(intents)) {
    throw new TypeError("intents must be an array");
  }
  const maxSurplusShare = toStrictBigInt(maxSolverSurplusShareBps, "maxSolverSurplusShareBps", {
    min: 0n,
    max: BPS,
  });
  const surplusShare = toStrictBigInt(solverSurplusShareBps, "solverSurplusShareBps", {
    min: 0n,
    max: BPS,
  });
  if (surplusShare > maxSurplusShare) {
    return {
      ok: false,
      reason: "SOLVER_SURPLUS_SHARE_EXCEEDS_CAP",
      matches: [],
      twoWayCount: 0,
      threeWayCount: 0,
      unmatchedIntents: [],
      ammFeePaid: 0n,
      conservationVerified: true,
      tokenConservation: {},
    };
  }

  // Validate and normalize intents
  const seenIds = new Set();
  const state = [];
  for (let idx = 0; idx < intents.length; idx++) {
    const raw = intents[idx];
    if (!raw || typeof raw !== "object") {
      return {
        ok: false,
        reason: "INVALID_INTENT_OBJECT",
        matches: [],
        twoWayCount: 0,
        threeWayCount: 0,
        unmatchedIntents: [],
        ammFeePaid: 0n,
        conservationVerified: true,
        tokenConservation: {},
      };
    }
    const id = String(raw.id ?? "").trim();
    if (!id || seenIds.has(id)) {
      return {
        ok: false,
        reason: !id ? "MISSING_INTENT_ID" : "DUPLICATE_INTENT_ID",
        matches: [],
        twoWayCount: 0,
        threeWayCount: 0,
        unmatchedIntents: [],
        ammFeePaid: 0n,
        conservationVerified: true,
        tokenConservation: {},
      };
    }
    seenIds.add(id);

    const sellToken = String(raw.sellToken ?? "").trim();
    const buyToken = String(raw.buyToken ?? "").trim();
    if (!sellToken || !buyToken) {
      return {
        ok: false,
        reason: "MISSING_TOKEN_IDENTIFIER",
        matches: [],
        twoWayCount: 0,
        threeWayCount: 0,
        unmatchedIntents: [],
        ammFeePaid: 0n,
        conservationVerified: true,
        tokenConservation: {},
      };
    }
    if (sellToken === buyToken) {
      return {
        ok: false,
        reason: "SELF_SWAP_FORBIDDEN",
        matches: [],
        twoWayCount: 0,
        threeWayCount: 0,
        unmatchedIntents: [],
        ammFeePaid: 0n,
        conservationVerified: true,
        tokenConservation: {},
      };
    }
    if (isBlockedProtocol(sellToken) || isBlockedProtocol(buyToken) || isBlockedProtocol(raw.venue)) {
      return {
        ok: false,
        reason: "BLOCKED_PROTOCOL_DRIFT",
        matches: [],
        twoWayCount: 0,
        threeWayCount: 0,
        unmatchedIntents: [],
        ammFeePaid: 0n,
        conservationVerified: true,
        tokenConservation: {},
      };
    }

    let sellAmount;
    let minBuyAmount;
    try {
      sellAmount = toStrictBigInt(raw.sellAmount, `intent[${id}].sellAmount`, { min: 1n });
      minBuyAmount = toStrictBigInt(raw.minBuyAmount, `intent[${id}].minBuyAmount`, { min: 1n });
    } catch {
      return {
        ok: false,
        reason: "INVALID_INTENT_AMOUNTS",
        matches: [],
        twoWayCount: 0,
        threeWayCount: 0,
        unmatchedIntents: [],
        ammFeePaid: 0n,
        conservationVerified: true,
        tokenConservation: {},
      };
    }

    state.push({
      idx,
      id,
      sellToken,
      buyToken,
      origSell: sellAmount,
      origMinBuy: minBuyAmount,
      remSell: sellAmount,
      remMinBuy: minBuyAmount,
      partiallyFillable: raw.partiallyFillable !== false,
    });
  }

  const applyMatch = (match) => {
    for (let k = 0; k < match.indices.length; k++) {
      const o = state[match.indices[k]];
      o.remSell -= match.fills[k];
      o.remMinBuy = o.remSell > 0n ? mulDivUp(o.remSell, o.origMinBuy, o.origSell) : 0n;
    }
  };

  const matches = [];
  let twoWayCount = 0;
  let threeWayCount = 0;

  // Phase 1: Iteratively clear highest-overlap 2-way P2P CoW pairs
  while (true) {
    let best2 = null;
    for (let i = 0; i < state.length; i++) {
      if (state[i].remSell <= 0n) continue;
      for (let j = i + 1; j < state.length; j++) {
        if (state[j].remSell <= 0n) continue;
        if (state[i].sellToken !== state[j].buyToken || state[i].buyToken !== state[j].sellToken) {
          continue;
        }
        const cand = tryBuildTwoWayCowMatch(state[i], state[j], surplusShare);
        if (!cand) continue;
        if (best2 === null || cand.totalOverlapScore > best2.totalOverlapScore) {
          best2 = cand;
        }
      }
    }
    if (!best2) break;
    applyMatch(best2);
    twoWayCount += 1;
    matches.push({
      matchId: `cow2-${twoWayCount}`,
      type: best2.type,
      tokens: best2.tokens,
      ammFeePaid: 0n,
      uniformClearingPricesWad: best2.uniformClearingPricesWad,
      pairClearingPriceWad: best2.pairClearingPriceWad,
      legs: best2.legs,
    });
  }

  // Phase 2: Iteratively clear 3-way directed CoW rings (A -> B -> C -> A)
  if (allowThreeWayRings) {
    while (true) {
      let best3 = null;
      for (let i = 0; i < state.length; i++) {
        const oi = state[i];
        if (oi.remSell <= 0n) continue;
        for (let j = 0; j < state.length; j++) {
          if (j <= i) continue; // Canonical lowest index i breaks 3-cycle symmetry
          const oj = state[j];
          if (oj.remSell <= 0n || oj.sellToken !== oi.buyToken || oj.buyToken === oi.sellToken) {
            continue;
          }
          for (let k = 0; k < state.length; k++) {
            if (k <= i || k === j) continue;
            const ok = state[k];
            if (ok.remSell <= 0n) continue;
            if (ok.sellToken !== oj.buyToken || ok.buyToken !== oi.sellToken) continue;
            const cand = tryBuildThreeWayCowRing(oi, oj, ok, surplusShare);
            if (!cand) continue;
            if (best3 === null || cand.totalOverlapScore > best3.totalOverlapScore) {
              best3 = cand;
            }
          }
        }
      }
      if (!best3) break;
      applyMatch(best3);
      threeWayCount += 1;
      matches.push({
        matchId: `cow3-${threeWayCount}`,
        type: best3.type,
        tokens: best3.tokens,
        ammFeePaid: 0n,
        uniformClearingPricesWad: best3.uniformClearingPricesWad,
        legs: best3.legs,
      });
    }
  }

  // Exact global conservation audit across every token in the batch
  const tokenFlows = Object.create(null);
  const ensureToken = (t) => {
    if (!tokenFlows[t]) {
      tokenFlows[t] = {
        totalSold: 0n,
        totalBoughtByUsers: 0n,
        totalSolverFee: 0n,
        totalUserSurplus: 0n,
        residual: 0n,
      };
    }
    return tokenFlows[t];
  };

  for (const m of matches) {
    for (const leg of m.legs) {
      const sellRec = ensureToken(leg.sellToken);
      sellRec.totalSold += leg.sellFilled;

      const buyRec = ensureToken(leg.buyToken);
      buyRec.totalBoughtByUsers += leg.buyReceived;
      buyRec.totalSolverFee += leg.solverFee;
      buyRec.totalUserSurplus += leg.userSurplus;
    }
  }

  let conservationVerified = true;
  const tokenConservation = {};
  for (const tok of Object.keys(tokenFlows).sort()) {
    const rec = tokenFlows[tok];
    rec.residual = rec.totalSold - (rec.totalBoughtByUsers + rec.totalSolverFee);
    if (rec.residual !== 0n) {
      conservationVerified = false;
    }
    tokenConservation[tok] = { ...rec };
  }

  const unmatchedIntents = state
    .filter((o) => o.remSell > 0n)
    .map((o) => ({
      id: o.id,
      sellToken: o.sellToken,
      buyToken: o.buyToken,
      remainingSellAmount: o.remSell,
      remainingMinBuyAmount: o.remMinBuy,
      partiallyFilled: o.remSell < o.origSell,
    }));

  const digestInput = JSON.stringify(
    matches.map((m) => [m.matchId, m.type, m.legs.map((l) => [l.intentId, l.sellFilled.toString(), l.buyReceived.toString()])]),
  );
  const batchDigest = crypto.createHash("sha256").update(digestInput).digest("hex").slice(0, 16);

  return {
    ok: conservationVerified,
    reason: conservationVerified ? "OK" : "CONSERVATION_VIOLATION",
    strategy: "cow_p2p_match",
    ammFeePaid: 0n,
    solverSurplusShareBps: surplusShare,
    matchCount: matches.length,
    twoWayCount,
    threeWayCount,
    matches,
    unmatchedIntents,
    conservationVerified,
    tokenConservation,
    batchDigest,
  };
}

// -----------------------------------------------------------------------------
// 3. UniswapX Dutch-Auction Optimal Fill-Block Solver
// -----------------------------------------------------------------------------

/**
 * Exact BigInt linear Dutch-auction price at block `blockNumber` in `[startBlock, endBlock]`.
 * Conservatively rounded against the solver in both directions:
 *   - `user_sell` (decaying output `startPrice >= endPrice`): rounded UP (solver pays >= true line)
 *   - `user_buy` (rising quote `startPrice <= endPrice`): rounded DOWN (solver receives <= true line)
 */
export function computeDutchAuctionPriceAtBlock({
  startPrice,
  endPrice,
  startBlock,
  endBlock,
  blockNumber,
}) {
  const sp = toStrictBigInt(startPrice, "startPrice", { min: 1n });
  const ep = toStrictBigInt(endPrice, "endPrice", { min: 1n });
  const sb = toStrictBigInt(startBlock, "startBlock", { min: 0n });
  const eb = toStrictBigInt(endBlock, "endBlock", { min: sb });
  const blk = toStrictBigInt(blockNumber, "blockNumber", { min: 0n });

  if (blk <= sb) return sp;
  if (blk >= eb || eb === sb) return ep;

  const elapsed = blk - sb;
  const span = eb - sb;
  if (sp >= ep) {
    // Decaying output: startPrice - floor((startPrice - endPrice) * elapsed / span) >= exact
    return sp - mulDivDown(sp - ep, elapsed, span);
  }
  // Rising quote: startPrice + floor((endPrice - startPrice) * elapsed / span) <= exact
  return sp + mulDivDown(ep - sp, elapsed, span);
}

/**
 * Solves exact optimal trigger block `t*` in `[max(startBlock, currentBlock), endBlock]`
 * maximizing exact `BigInt` expected net surplus above `minProfitFloor`.
 *
 * Supports both auction directions:
 *   - `user_buy` (`startPrice <= endPrice`): solver receives `P(t)` and pays `hedgeCost + gasCost`
 *       `netSurplus(t) = value(P(t)) - hedgeCost - gasCost`
 *   - `user_sell` (`startPrice >= endPrice`): solver pays `P(t)` to user and realizes `fairValue`
 *     (or `hedgeProceeds`) minus `hedgeCost + gasCost`
 *       `netSurplus(t) = fairValue - value(P(t)) - hedgeCost - gasCost`
 *
 * When `competitorHazardBpsPerBlock === 0n` (uncontested), waiting to `endBlock` maximizes surplus.
 * When `competitorHazardBpsPerBlock > 0n`, survival decays multiplicatively in exact `BigInt` PPM
 * (`1_000_000n`) once surplus turns positive, producing the exact optimal stopping trigger block `t*`.
 */
export function solveDutchAuctionFillTiming({
  startPrice,
  endPrice,
  startBlock,
  endBlock,
  currentBlock = null,
  side = null,
  amount = null,
  priceScale = null,
  fairValue = null,
  hedgeProceeds = null,
  hedgeCost = 0n,
  gasCost = 0n,
  minProfitFloor = 1n,
  competitorHazardBpsPerBlock = 0n,
  competitorEdgeSensitivityBps = 0n,
  rivalMinProfitThreshold = 0n,
  maxIterativeSteps = 4_096n,
} = {}) {
  const reject = (reason, detail = "", extra = {}) => ({
    executable: false,
    reason,
    detail: scrubTelemetryText(detail),
    strategy: "dutch_auction_fill",
    optimalTriggerBlock: null,
    firstFeasibleBlock: null,
    priceAtTrigger: 0n,
    netSurplusAtTrigger: 0n,
    expectedSurplusAtTrigger: 0n,
    survivalProbPpm: 0n,
    survivalProbBps: 0n,
    ...extra,
  });

  let sp;
  let ep;
  let sb;
  let eb;
  let curBlk;
  let hCost;
  let gCost;
  let minFloor;
  let baseHazardBps;
  let edgeSensBps;
  let rivalThresh;
  let amt;
  let pScale;
  let fv;
  try {
    sp = toStrictBigInt(startPrice, "startPrice", { min: 1n });
    ep = toStrictBigInt(endPrice, "endPrice", { min: 1n });
    sb = toStrictBigInt(startBlock, "startBlock", { min: 0n });
    eb = toStrictBigInt(endBlock, "endBlock", { min: 0n });
    curBlk = currentBlock === null ? sb : toStrictBigInt(currentBlock, "currentBlock", { min: 0n });
    hCost = toStrictBigInt(hedgeCost, "hedgeCost", { min: 0n });
    gCost = toStrictBigInt(gasCost, "gasCost", { min: 0n });
    minFloor = toStrictBigInt(minProfitFloor, "minProfitFloor", { min: 1n });
    baseHazardBps = toStrictBigInt(competitorHazardBpsPerBlock, "competitorHazardBpsPerBlock", {
      min: 0n,
      max: 9_999n,
    });
    edgeSensBps = toStrictBigInt(competitorEdgeSensitivityBps, "competitorEdgeSensitivityBps", {
      min: 0n,
      max: BPS,
    });
    rivalThresh = toStrictBigInt(rivalMinProfitThreshold, "rivalMinProfitThreshold", { min: 0n });
    amt = amount === null ? null : toStrictBigInt(amount, "amount", { min: 1n });
    pScale =
      priceScale !== null
        ? toStrictBigInt(priceScale, "priceScale", { min: 1n })
        : amt !== null
          ? WAD
          : 1n;
    const rawFair = fairValue !== null ? fairValue : hedgeProceeds;
    fv = rawFair === null ? null : toStrictBigInt(rawFair, "fairValue", { min: 1n });
  } catch (err) {
    return reject("INVALID_AUCTION_INPUT", err?.message ?? "Invalid Dutch auction input");
  }

  if (eb < sb) {
    return reject("INVALID_BLOCK_RANGE", `endBlock (${eb}) < startBlock (${sb})`);
  }
  if (curBlk > eb) {
    return reject("AUCTION_EXPIRED", `currentBlock (${curBlk}) > endBlock (${eb})`);
  }

  // Determine direction & validate price monotonicity
  let resolvedSide = side ? String(side).trim().toLowerCase() : null;
  if (!resolvedSide) {
    if (sp > ep) resolvedSide = "user_sell";
    else if (sp < ep) resolvedSide = "user_buy";
    else resolvedSide = fv !== null ? "user_sell" : "user_buy";
  }

  if (resolvedSide === "user_sell") {
    if (sp < ep) {
      return reject(
        "INVALID_DECAY_DIRECTION",
        `user_sell Dutch auction requires startPrice (${sp}) >= endPrice (${ep})`,
      );
    }
    if (fv === null) {
      return reject(
        "MISSING_FAIR_VALUE_FOR_DECAYING_AUCTION",
        "user_sell decaying Dutch auction requires fairValue or hedgeProceeds",
      );
    }
  } else if (resolvedSide === "user_buy") {
    if (sp > ep) {
      return reject(
        "INVALID_DECAY_DIRECTION",
        `user_buy Dutch auction requires startPrice (${sp}) <= endPrice (${ep})`,
      );
    }
  } else {
    return reject("INVALID_AUCTION_SIDE", `Unsupported side: ${resolvedSide}`);
  }

  const priceToValue = (price) => {
    if (amt === null) return price;
    return resolvedSide === "user_sell"
      ? mulDivUp(amt, price, pScale)   // solver pays user: round UP conservatively
      : mulDivDown(amt, price, pScale); // solver receives from user: round DOWN conservatively
  };

  const evalSurplusAt = (blk) => {
    const px = computeDutchAuctionPriceAtBlock({
      startPrice: sp,
      endPrice: ep,
      startBlock: sb,
      endBlock: eb,
      blockNumber: blk,
    });
    const val = priceToValue(px);
    const netSurplus =
      resolvedSide === "user_sell" ? fv - val - hCost - gCost : val - hCost - gCost;
    return { block: blk, price: px, netSurplus };
  };

  const t0 = maxBigInt(sb, curBlk);
  const atStart = evalSurplusAt(t0);
  const atEnd = evalSurplusAt(eb);

  if (atEnd.netSurplus < minFloor) {
    return reject(
      "BELOW_MIN_PROFIT_FLOOR",
      `Even at endBlock (${eb}), netSurplus (${atEnd.netSurplus}) < minProfitFloor (${minFloor})`,
      {
        side: resolvedSide,
        netSurplusAtStart: atStart.netSurplus,
        netSurplusAtEnd: atEnd.netSurplus,
        minProfitFloor: minFloor,
      },
    );
  }

  // Exact O(log span) binary search for first block in [t0, eb] with netSurplus >= minFloor
  // (and first block where rivals start competing: netSurplus > rivalThresh)
  const findFirstBlock = (predicate) => {
    if (predicate(t0)) return t0;
    let lo = t0;
    let hi = eb;
    while (lo + 1n < hi) {
      const mid = (lo + hi) >> 1n;
      if (predicate(mid)) hi = mid;
      else lo = mid;
    }
    return hi;
  };

  const firstFeasibleBlock = findFirstBlock((b) => evalSurplusAt(b).netSurplus >= minFloor);

  // Zero-competition fast path: waiting to endBlock strictly maximizes exact net surplus
  if (baseHazardBps === 0n && edgeSensBps === 0n) {
    return {
      executable: true,
      reason: "OK",
      detail: "Uncontested Dutch auction optimal trigger at endBlock",
      strategy: "dutch_auction_fill",
      side: resolvedSide,
      startBlock: sb,
      endBlock: eb,
      currentBlock: curBlk,
      firstFeasibleBlock,
      optimalTriggerBlock: eb,
      priceAtTrigger: atEnd.price,
      netSurplusAtTrigger: atEnd.netSurplus,
      expectedSurplusAtTrigger: atEnd.netSurplus,
      survivalProbPpm: PROB_PPM,
      survivalProbBps: BPS,
      netSurplusAtStart: atStart.netSurplus,
      netSurplusAtEnd: atEnd.netSurplus,
      minProfitFloor: minFloor,
      hedgeCost: hCost,
      gasCost: gCost,
      blocksWaitedFromStart: eb - sb,
      blocksRemainingToEnd: 0n,
    };
  }

  // With competing fillers: rivals only begin sniping once netSurplus > rivalThresh
  const firstRivalBlock =
    evalSurplusAt(eb).netSurplus > rivalThresh
      ? findFirstBlock((b) => evalSurplusAt(b).netSurplus > rivalThresh)
      : eb + 1n;

  const scaleNotional = maxBigInt(1n, fv ?? hCost, priceToValue(sp));
  const hazardAtSurplusBps = (surplus) => {
    if (surplus <= rivalThresh) return 0n;
    const excessEdgeBps = mulDivDown(surplus - rivalThresh, BPS, scaleNotional);
    const dynamicPart = edgeSensBps > 0n ? mulDivDown(edgeSensBps, excessEdgeBps, BPS) : 0n;
    return minBigInt(9_999n, baseHazardBps + dynamicPart);
  };

  const scanStart = minBigInt(firstFeasibleBlock, firstRivalBlock);
  let survivalPpm = PROB_PPM;
  let best = null;
  let seenPeak = false;
  let prevExpected = -1n;

  const maxSteps = toStrictBigInt(maxIterativeSteps, "maxIterativeSteps", { min: 16n });
  let steps = 0n;

  for (let blk = scanStart; blk <= eb && steps <= maxSteps; blk += 1n, steps += 1n) {
    const pt = evalSurplusAt(blk);
    if (pt.netSurplus >= minFloor) {
      const expectedSurplus = mulDivDown(survivalPpm, pt.netSurplus, PROB_PPM);
      const cand = {
        block: blk,
        price: pt.price,
        netSurplus: pt.netSurplus,
        expectedSurplus,
        survivalPpm,
      };
      if (
        best === null ||
        cand.expectedSurplus > best.expectedSurplus ||
        (cand.expectedSurplus === best.expectedSurplus && cand.block < best.block)
      ) {
        best = cand;
        seenPeak = false;
      } else if (prevExpected >= 0n && expectedSurplus < prevExpected) {
        // Objective is strictly unimodal in block number once past peak -> safe early exit
        seenPeak = true;
      }
      prevExpected = expectedSurplus;
      if (seenPeak && best !== null && blk - best.block >= 4n) {
        break;
      }
    }

    const hBps = hazardAtSurplusBps(pt.netSurplus);
    if (hBps > 0n) {
      survivalPpm = mulDivDown(survivalPpm, BPS - hBps, BPS);
      if (survivalPpm === 0n) break;
    }
  }

  if (!best || best.expectedSurplus <= 0n) {
    return reject("NO_POSITIVE_EV_TRIGGER_BLOCK", "Competing hazard eliminates positive EV", {
      side: resolvedSide,
      firstFeasibleBlock,
      netSurplusAtStart: atStart.netSurplus,
      netSurplusAtEnd: atEnd.netSurplus,
    });
  }

  return {
    executable: true,
    reason: "OK",
    detail: "Exact BigInt optimal Dutch-auction trigger block solved",
    strategy: "dutch_auction_fill",
    side: resolvedSide,
    startBlock: sb,
    endBlock: eb,
    currentBlock: curBlk,
    firstFeasibleBlock,
    optimalTriggerBlock: best.block,
    priceAtTrigger: best.price,
    netSurplusAtTrigger: best.netSurplus,
    expectedSurplusAtTrigger: best.expectedSurplus,
    survivalProbPpm: best.survivalPpm,
    survivalProbBps: mulDivDown(best.survivalPpm, BPS, PROB_PPM),
    netSurplusAtStart: atStart.netSurplus,
    netSurplusAtEnd: atEnd.netSurplus,
    minProfitFloor: minFloor,
    hedgeCost: hCost,
    gasCost: gCost,
    blocksWaitedFromStart: best.block - sb,
    blocksRemainingToEnd: eb - best.block,
  };
}

// -----------------------------------------------------------------------------
// 4. MEV-Share Clean Backrun Rebate Pricer
// -----------------------------------------------------------------------------

/**
 * Prices a MEV-Share clean backrun bundle with strict Hard Line 1 compliance:
 *   1. Enforces `enforceCleanBackrunOnly` (`txIndex > targetTxIndex`, ZERO frontruns/sandwiches).
 *   2. Enforces mandatory user rebate share `>= 5_000 bps` (50% minimum returned to user).
 *   3. Exact BigInt L1 data fee + L2 execution gas accounting.
 *   4. Requires strictly positive searcher net profit (`>= minSearcherProfitWei`) AND positive
 *      expected value after any failed-landing cost.
 */
export function priceMevShareCleanBackrun({
  strategy = "clean_backrun",
  bundleType = null,
  action = null,
  role = null,
  isSandwich = false,
  isFrontrun = false,
  frontrunTxCount = 0n,
  extractsUserSlippage = false,
  targetTxIndex,
  txIndex,
  txs = null,
  protocol = null,
  venue = null,
  grossBackrunProfitWei,
  rebateShareBps,
  l2GasUnits = 0n,
  l2GasPriceWei = 0n,
  l2GasCostWei = null,
  l1DataGasUnits = 0n,
  l1BlobOrBaseFeeWei = 0n,
  l1DataFeeWei = null,
  builderTipShareBps = 0n,
  landingProbBps = BPS,
  failedRevertGasCostWei = 0n,
  minSearcherProfitWei = 1n,
} = {}) {
  const reject = (reason, detail, extra = {}) => ({
    executable: false,
    compliant: extra.compliant !== undefined ? extra.compliant : true,
    reason,
    detail: scrubTelemetryText(detail),
    strategy: "clean_backrun",
    l2GasCostWei: 0n,
    l1DataFeeWei: 0n,
    totalGasCostWei: 0n,
    preRebateSurplusWei: 0n,
    userRebateWei: 0n,
    effectiveRebateBps: 0n,
    builderTipWei: 0n,
    searcherNetProfitWei: 0n,
    searcherExpectedEvWei: 0n,
    ...extra,
  });

  // 1. Hard Line 1 structural clean-backrun-only enforcement
  const guard = enforceCleanBackrunOnly(
    {
      strategy,
      bundleType,
      action,
      role,
      isSandwich,
      isFrontrun,
      frontrunTxCount,
      extractsUserSlippage,
      targetTxIndex,
      txIndex,
      txs,
      protocol,
      venue,
    },
    { throwOnViolation: false },
  );
  if (!guard.allowed) {
    return reject(guard.code, guard.reason, { compliant: false });
  }

  // Require explicit target & backrun position proof (either txIndex > targetTxIndex or verified txs)
  if ((targetTxIndex == null || txIndex == null) && (!Array.isArray(txs) || txs.length === 0)) {
    return reject(
      "MISSING_BACKRUN_POSITION_PROOF",
      "MEV-Share backrun requires explicit (targetTxIndex, txIndex) or bundle txs proof",
      { compliant: false },
    );
  }

  // 2. Strict BigInt validation
  let gross;
  let rebateBps;
  let l2Cost;
  let l1Cost;
  let builderBps;
  let pLandBps;
  let failCost;
  let minSearcher;
  try {
    gross = toStrictBigInt(grossBackrunProfitWei, "grossBackrunProfitWei");
    rebateBps = toStrictBigInt(rebateShareBps, "rebateShareBps", { min: 0n, max: BPS });
    l2Cost =
      l2GasCostWei !== null
        ? toStrictBigInt(l2GasCostWei, "l2GasCostWei", { min: 0n })
        : toStrictBigInt(l2GasUnits, "l2GasUnits", { min: 0n }) *
          toStrictBigInt(l2GasPriceWei, "l2GasPriceWei", { min: 0n });
    l1Cost =
      l1DataFeeWei !== null
        ? toStrictBigInt(l1DataFeeWei, "l1DataFeeWei", { min: 0n })
        : toStrictBigInt(l1DataGasUnits, "l1DataGasUnits", { min: 0n }) *
          toStrictBigInt(l1BlobOrBaseFeeWei, "l1BlobOrBaseFeeWei", { min: 0n });
    builderBps = toStrictBigInt(builderTipShareBps, "builderTipShareBps", { min: 0n, max: 9_999n });
    pLandBps = toStrictBigInt(landingProbBps, "landingProbBps", { min: 1n, max: BPS });
    failCost = toStrictBigInt(failedRevertGasCostWei, "failedRevertGasCostWei", { min: 0n });
    minSearcher = toStrictBigInt(minSearcherProfitWei, "minSearcherProfitWei", { min: 1n });
  } catch (err) {
    return reject("INVALID_NUMERIC_INPUT", err?.message ?? "Invalid MEV-Share numeric input");
  }

  // 3. Mandatory user rebate floor >= 5000 bps (50%)
  if (rebateBps < MIN_MEV_SHARE_REBATE_BPS) {
    return reject(
      "REBATE_BELOW_MINIMUM_5000_BPS",
      `MEV-Share user rebate (${rebateBps} bps) is below mandatory 5000 bps (50%) floor`,
      { compliant: false, requestedRebateBps: rebateBps, minRebateBps: MIN_MEV_SHARE_REBATE_BPS },
    );
  }
  if (rebateBps > MAX_MEV_SHARE_REBATE_BPS) {
    return reject(
      "REBATE_LEAVES_ZERO_SEARCHER_EV",
      `rebateShareBps (${rebateBps}) exceeds max (${MAX_MEV_SHARE_REBATE_BPS})`,
    );
  }

  // 4. Exact L1/L2 gas deduction and rebate split (rounded UP in user's favor)
  const totalGasCostWei = l2Cost + l1Cost;
  const preRebateSurplusWei = gross - totalGasCostWei;
  if (preRebateSurplusWei <= 0n) {
    return reject(
      "NEGATIVE_PRE_REBATE_SURPLUS",
      `grossBackrunProfitWei (${gross}) does not cover L1+L2 gas (${totalGasCostWei})`,
      { l2GasCostWei: l2Cost, l1DataFeeWei: l1Cost, totalGasCostWei, preRebateSurplusWei },
    );
  }

  const userRebateWei = mulDivUp(preRebateSurplusWei, rebateBps, BPS);
  const postRebateRemaining = preRebateSurplusWei - userRebateWei;
  const builderTipWei =
    builderBps > 0n && postRebateRemaining > 0n
      ? mulDivUp(postRebateRemaining, builderBps, BPS)
      : 0n;
  const searcherNetProfitWei = postRebateRemaining - builderTipWei;
  const effectiveRebateBps = mulDivDown(userRebateWei, BPS, preRebateSurplusWei);

  if (effectiveRebateBps < MIN_MEV_SHARE_REBATE_BPS) {
    return reject("REBATE_BELOW_MINIMUM_5000_BPS", "Effective user rebate fell below 5000 bps", {
      compliant: false,
      effectiveRebateBps,
    });
  }

  if (searcherNetProfitWei < minSearcher || searcherNetProfitWei <= 0n) {
    return reject(
      "SEARCHER_PROFIT_BELOW_FLOOR",
      `searcherNetProfitWei (${searcherNetProfitWei}) < minSearcherProfitWei (${minSearcher})`,
      {
        l2GasCostWei: l2Cost,
        l1DataFeeWei: l1Cost,
        totalGasCostWei,
        preRebateSurplusWei,
        userRebateWei,
        effectiveRebateBps,
        builderTipWei,
        searcherNetProfitWei,
      },
    );
  }

  const searcherExpectedEvWei = divFloor(
    pLandBps * searcherNetProfitWei - (BPS - pLandBps) * failCost,
    BPS,
  );
  if (searcherExpectedEvWei <= 0n) {
    return reject(
      "NON_POSITIVE_SEARCHER_EV",
      `searcherExpectedEvWei (${searcherExpectedEvWei}) <= 0 after failed-landing gas risk`,
      {
        l2GasCostWei: l2Cost,
        l1DataFeeWei: l1Cost,
        totalGasCostWei,
        preRebateSurplusWei,
        userRebateWei,
        effectiveRebateBps,
        builderTipWei,
        searcherNetProfitWei,
        searcherExpectedEvWei,
      },
    );
  }

  return {
    executable: true,
    compliant: true,
    reason: "OK",
    detail: "MEV-Share clean backrun verified (Hard Line 1 compliant, >= 50% user rebate, EV > 0)",
    strategy: "clean_backrun",
    targetTxIndex: targetTxIndex != null ? toStrictBigInt(targetTxIndex, "targetTxIndex", { min: 0n }) : null,
    txIndex: txIndex != null ? toStrictBigInt(txIndex, "txIndex", { min: 0n }) : null,
    grossBackrunProfitWei: gross,
    l2GasCostWei: l2Cost,
    l1DataFeeWei: l1Cost,
    totalGasCostWei,
    preRebateSurplusWei,
    requestedRebateBps: rebateBps,
    userRebateWei,
    effectiveRebateBps,
    builderTipWei,
    searcherNetProfitWei,
    landingProbBps: pLandBps,
    failedRevertGasCostWei: failCost,
    searcherExpectedEvWei,
    minSearcherProfitWei: minSearcher,
  };
}

// -----------------------------------------------------------------------------
// 5. HyperEVM Read-Precompile + CoreWriter Delayed-Execution Arb Pricer
// -----------------------------------------------------------------------------

/**
 * Prices a HyperEVM <-> HyperCore arbitrage queued via:
 *   - HyperEVM Read Precompile (`0x0000000000000000000000000000000000000800`; markPx `0806`, oraclePx `0807`,
 *     spotPx `0808`, l1BlockNumber `0809`, bbo `080e`)
 *   - HyperEVM `CoreWriter` (`0x3333333333333333333333333333333333333333`)
 *
 * Explicitly prices the CoreWriter on-chain asynchronous settlement delay (`delaySeconds`,
 * `sigmaBpsPerSqrtSec`, `safetyZ`) as a conservative exact `BigInt` adverse-selection volatility
 * buffer:
 *   `delayBufferBps = ceil(safetyZ * sigmaBpsPerSqrtSec * ceil(sqrt(delaySeconds) * 1e6) / (safetyZScale * sigmaScale * 1e6))`
 *   `delayRiskBufferQuote = ceil(notionalQuote * safetyZ * sigmaBpsPerSqrtSec * sqrtDelayMicro / (10_000 * safetyZScale * sigmaScale * 1e6))`
 *
 * Thin dislocations that clear swap fees + gas but fail to clear the CoreWriter delay-option
 * buffer are rejected fail-closed with `THIN_ARB_ABSORBED_BY_COREWRITER_DELAY`.
 */
export function priceCoreWriterDelayedArb({
  chainId = HYPEREVM_CHAIN_ID,
  readPrecompileAddress = HYPEREVM_READ_PRECOMPILE_BASE,
  coreWriterAddress = HYPEREVM_CORE_WRITER_ADDRESS,
  protocol = null,
  venue = null,
  asset = "HYPE",
  side = null,
  notionalQuote,
  evmPriceWad = null,
  corePriceWad = null,
  grossSpreadBps = null,
  evmFeeBps = null,
  evmFeeTenthsBps = DEFAULT_HYPEREVM_AMM_FEE_TENTHS_BPS,
  coreFeeBps = null,
  coreFeeTenthsBps = DEFAULT_HYPERCORE_PERP_TAKER_TENTHS_BPS,
  flashFeeTenthsBps = 0n,
  gasCostQuote = 0n,
  delaySeconds = 3n,
  delayMs = null,
  sigmaBpsPerSqrtSec = 2n,
  sigmaScale = 1n,
  safetyZ = 2n,
  safetyZScale = 1n,
  quoteAgeMs = 0n,
  maxQuoteAgeMs = DEFAULT_MAX_PRECOMPILE_QUOTE_AGE_MS,
  minNetProfitQuote = 1n,
} = {}) {
  const reject = (reason, detail, extra = {}) => ({
    executable: false,
    reason,
    detail: scrubTelemetryText(detail),
    strategy: "corewriter_delayed_arb",
    chainId: HYPEREVM_CHAIN_ID,
    readPrecompileAddress: HYPEREVM_READ_PRECOMPILE_BASE,
    coreWriterAddress: HYPEREVM_CORE_WRITER_ADDRESS,
    grossProfitQuote: 0n,
    grossSpreadBps: 0n,
    evmFeeQuote: 0n,
    coreFeeQuote: 0n,
    flashFeeQuote: 0n,
    gasCostQuote: 0n,
    delayBufferBps: 0n,
    delayRiskBufferQuote: 0n,
    totalFrictionQuote: 0n,
    preDelayNetProfitQuote: 0n,
    netExpectedProfitQuote: 0n,
    netEdgeBps: 0n,
    ...extra,
  });

  // 1. Drift & Clean-only check
  if (isBlockedProtocol(protocol) || isBlockedProtocol(venue) || isBlockedProtocol(asset)) {
    return reject("BLOCKED_PROTOCOL_DRIFT", "Drift protocol/asset is permanently blocked");
  }

  // 2. Verify HyperEVM chainId & canonical system contracts
  let cid;
  let normRead;
  let normWriter;
  try {
    cid = toStrictBigInt(chainId, "chainId", { min: 1n });
    normRead = normalizeEvmAddress(readPrecompileAddress, "readPrecompileAddress");
    normWriter = normalizeEvmAddress(coreWriterAddress, "coreWriterAddress");
  } catch (err) {
    return reject("UNVERIFIED_HYPEREVM_CONTRACT", err?.message ?? "Invalid HyperEVM contract");
  }
  if (cid !== HYPEREVM_CHAIN_ID) {
    return reject(
      "UNEXPECTED_CHAIN_ID",
      `Expected HyperEVM chainId ${HYPEREVM_CHAIN_ID}, got ${cid}`,
    );
  }
  if (!HYPEREVM_VERIFIED_READ_PRECOMPILES.has(normRead)) {
    return reject(
      "UNVERIFIED_HYPEREVM_CONTRACT",
      `Read precompile ${normRead} is not in verified HyperEVM precompile allowlist (0x...0800..080e)`,
    );
  }
  if (normRead === HYPEREVM_L1_BLOCK_NUMBER_PRECOMPILE) {
    return reject(
      "UNVERIFIED_HYPEREVM_CONTRACT",
      `Read precompile ${normRead} is l1BlockNumber (a block-height sanity read), not a price source`,
    );
  }
  if (normWriter !== HYPEREVM_CORE_WRITER_ADDRESS) {
    return reject(
      "UNVERIFIED_HYPEREVM_CONTRACT",
      `CoreWriter address ${normWriter} must match canonical ${HYPEREVM_CORE_WRITER_ADDRESS}`,
    );
  }

  // 3. Validate numeric inputs strictly in BigInt
  let notional;
  let evmFeeT;
  let coreFeeT;
  let flashFeeT;
  let gasCost;
  let resolvedDelayMs;
  let sigma;
  let sScale;
  let zVal;
  let zScale;
  let ageMs;
  let maxAgeMs;
  let minNet;
  try {
    notional = toStrictBigInt(notionalQuote, "notionalQuote", { min: 1n });
    evmFeeT =
      evmFeeBps !== null
        ? toStrictBigInt(evmFeeBps, "evmFeeBps", { min: 0n, max: 5_000n }) * 10n
        : toStrictBigInt(evmFeeTenthsBps, "evmFeeTenthsBps", { min: 0n, max: 50_000n });
    coreFeeT =
      coreFeeBps !== null
        ? toStrictBigInt(coreFeeBps, "coreFeeBps", { min: 0n, max: 5_000n }) * 10n
        : toStrictBigInt(coreFeeTenthsBps, "coreFeeTenthsBps", { min: 0n, max: 50_000n });
    flashFeeT = toStrictBigInt(flashFeeTenthsBps, "flashFeeTenthsBps", { min: 0n, max: 50_000n });
    gasCost = toStrictBigInt(gasCostQuote, "gasCostQuote", { min: 0n });
    if (delayMs !== null) {
      resolvedDelayMs = toStrictBigInt(delayMs, "delayMs", { min: 0n });
    } else {
      resolvedDelayMs = toStrictBigInt(delaySeconds, "delaySeconds", { min: 0n }) * 1_000n;
    }
    sigma = toStrictBigInt(sigmaBpsPerSqrtSec, "sigmaBpsPerSqrtSec", { min: 1n });
    sScale = toStrictBigInt(sigmaScale, "sigmaScale", { min: 1n });
    zVal = toStrictBigInt(safetyZ, "safetyZ", { min: 1n });
    zScale = toStrictBigInt(safetyZScale, "safetyZScale", { min: 1n });
    ageMs = toStrictBigInt(quoteAgeMs, "quoteAgeMs", { min: 0n });
    maxAgeMs = toStrictBigInt(maxQuoteAgeMs, "maxQuoteAgeMs", { min: 0n });
    minNet = toStrictBigInt(minNetProfitQuote, "minNetProfitQuote", { min: 1n });
  } catch (err) {
    return reject("INVALID_NUMERIC_INPUT", err?.message ?? "Invalid CoreWriter arb numeric input");
  }

  // Fail closed on zero delay (CoreWriter is strictly asynchronous) or stale read-precompile quote
  if (resolvedDelayMs < 100n) {
    return reject(
      "INVALID_COREWRITER_DELAY",
      `CoreWriter execution delay (${resolvedDelayMs}ms) must be >= 100ms (strictly async)`,
    );
  }
  if (ageMs > maxAgeMs) {
    return reject(
      "STALE_PRECOMPILE_QUOTE",
      `Read-precompile quote age (${ageMs}ms) exceeds maxQuoteAgeMs (${maxAgeMs}ms)`,
    );
  }

  // 4. Compute exact gross spread and gross profit
  let resolvedSide = side ? String(side).trim().toLowerCase() : null;
  let grossProfitQuote;
  let resolvedSpreadBps;

  if (evmPriceWad !== null && corePriceWad !== null) {
    let evmPx;
    let corePx;
    try {
      evmPx = toStrictBigInt(evmPriceWad, "evmPriceWad", { min: 1n });
      corePx = toStrictBigInt(corePriceWad, "corePriceWad", { min: 1n });
    } catch (err) {
      return reject("INVALID_PRICE_INPUT", err?.message ?? "Invalid WAD prices");
    }
    if (!resolvedSide) {
      resolvedSide = corePx >= evmPx ? "buy_evm_sell_core" : "sell_evm_buy_core";
    }
    if (resolvedSide === "buy_evm_sell_core") {
      if (corePx <= evmPx) {
        return reject("NO_POSITIVE_DISLOCATION", "corePriceWad <= evmPriceWad for buy_evm_sell_core");
      }
      const diff = corePx - evmPx;
      grossProfitQuote = mulDivDown(notional, diff, evmPx);
      resolvedSpreadBps = mulDivDown(diff, BPS, evmPx);
    } else if (resolvedSide === "sell_evm_buy_core") {
      if (evmPx <= corePx) {
        return reject("NO_POSITIVE_DISLOCATION", "evmPriceWad <= corePriceWad for sell_evm_buy_core");
      }
      const diff = evmPx - corePx;
      grossProfitQuote = mulDivDown(notional, diff, corePx);
      resolvedSpreadBps = mulDivDown(diff, BPS, corePx);
    } else {
      return reject("INVALID_ARB_SIDE", `Unsupported side: ${resolvedSide}`);
    }
  } else if (grossSpreadBps !== null) {
    try {
      resolvedSpreadBps = toStrictBigInt(grossSpreadBps, "grossSpreadBps");
    } catch (err) {
      return reject("INVALID_NUMERIC_INPUT", err?.message ?? "Invalid grossSpreadBps");
    }
    if (resolvedSpreadBps <= 0n) {
      return reject("NO_POSITIVE_DISLOCATION", `grossSpreadBps (${resolvedSpreadBps}) <= 0`);
    }
    grossProfitQuote = mulDivDown(notional, resolvedSpreadBps, BPS);
    resolvedSide = resolvedSide || "buy_evm_sell_core";
  } else {
    return reject(
      "MISSING_PRICE_OR_SPREAD",
      "Provide either (evmPriceWad, corePriceWad) or grossSpreadBps",
    );
  }

  // 5. Exact fees (rounded UP conservatively)
  const evmFeeQuote = mulDivUp(notional, evmFeeT, TENTHS_BPS);
  const coreFeeQuote = mulDivUp(notional, coreFeeT, TENTHS_BPS);
  const flashFeeQuote = mulDivUp(notional, flashFeeT, TENTHS_BPS);
  const directFrictionQuote = evmFeeQuote + coreFeeQuote + flashFeeQuote + gasCost;
  const preDelayNetProfitQuote = grossProfitQuote - directFrictionQuote;

  // 6. Exact CoreWriter delay-option adverse-selection volatility buffer:
  //    sqrt(delaySeconds) * 1e6 = sqrt(delayMs / 1000) * 1e6 = sqrt(delayMs * 1e9)
  const sqrtDelayMicro = isqrtUp(resolvedDelayMs * 1_000_000_000n);
  const volFactorNum = zVal * sigma * sqrtDelayMicro;
  const volFactorDen = zScale * sScale * SQRT_DELAY_SCALE;

  const delayBufferBps = mulDivUp(volFactorNum, 1n, volFactorDen);
  const delayRiskBufferQuote = mulDivUp(notional, volFactorNum, BPS * volFactorDen);

  const totalFrictionQuote = directFrictionQuote + delayRiskBufferQuote;
  const netExpectedProfitQuote = grossProfitQuote - totalFrictionQuote;
  const netEdgeBps =
    netExpectedProfitQuote > 0n ? mulDivDown(netExpectedProfitQuote, BPS, notional) : 0n;

  const commonDetails = {
    readPrecompileAddress: normRead,
    coreWriterAddress: normWriter,
    asset: scrubTelemetryText(asset),
    side: resolvedSide,
    notionalQuote: notional,
    delayMs: resolvedDelayMs,
    sqrtDelayMicro,
    grossSpreadBps: resolvedSpreadBps,
    grossProfitQuote,
    evmFeeQuote,
    coreFeeQuote,
    flashFeeQuote,
    gasCostQuote: gasCost,
    delayBufferBps,
    delayRiskBufferQuote,
    totalFrictionQuote,
    preDelayNetProfitQuote,
    netExpectedProfitQuote,
    netEdgeBps,
    minNetProfitQuote: minNet,
  };

  if (preDelayNetProfitQuote <= 0n) {
    return reject(
      "SPREAD_BELOW_FEES_AND_GAS",
      `Gross spread (${grossProfitQuote}) does not cover EVM+Core+flash fees and gas (${directFrictionQuote})`,
      commonDetails,
    );
  }

  if (netExpectedProfitQuote < minNet || netExpectedProfitQuote <= 0n) {
    return reject(
      "THIN_ARB_ABSORBED_BY_COREWRITER_DELAY",
      `Dislocation clears fees+gas (${preDelayNetProfitQuote}) but fails CoreWriter delay volatility buffer (${delayRiskBufferQuote}, ${delayBufferBps} bps)`,
      commonDetails,
    );
  }

  return {
    executable: true,
    reason: "OK",
    detail: "HyperEVM<->HyperCore dislocation clears fees, gas, and CoreWriter delay-option risk",
    strategy: "corewriter_delayed_arb",
    chainId: cid,
    ...commonDetails,
  };
}

// -----------------------------------------------------------------------------
// 6. Unified OfaIntentSolverRouter & Control Center v21.12.0 Telemetry
// -----------------------------------------------------------------------------

export class OfaIntentSolverRouter {
  #env;
  #hrtimeFn;
  #startNs;
  #lastMonotonicNs;
  #counters = {
    totalEvaluated: 0,
    approved: 0,
    rejected: 0,
    complianceBlocked: 0,
    driftBlocked: 0,
    cowBatchesMatched: 0,
    cowTwoWayMatches: 0,
    cowThreeWayMatches: 0,
    dutchAuctionsSolved: 0,
    mevShareBackrunsPriced: 0,
    coreWriterArbsPriced: 0,
    rejectionsByReason: Object.create(null),
  };
  #lastEvalSummary = null;

  constructor({
    env = process.env,
    hrtimeFn = () => process.hrtime.bigint(),
  } = {}) {
    enforceOfaDisarmed(env);
    if (typeof hrtimeFn !== "function") {
      throw new TypeError("hrtimeFn must be a function returning BigInt nanoseconds");
    }
    this.#env = env;
    this.#hrtimeFn = hrtimeFn;
    const t0 = this.#readHrtimeInitial();
    this.#startNs = t0;
    this.#lastMonotonicNs = t0;
  }

  #readHrtimeInitial() {
    const ns = this.#hrtimeFn();
    if (typeof ns !== "bigint" || ns < 0n) {
      throw new MonotonicClockError("hrtimeFn must return a non-negative BigInt");
    }
    return ns;
  }

  readMonotonicNs() {
    const ns = this.#hrtimeFn();
    if (typeof ns !== "bigint" || ns < 0n) {
      throw new MonotonicClockError("hrtimeFn must return a non-negative BigInt");
    }
    if (ns < this.#lastMonotonicNs) {
      throw new MonotonicClockError(
        `Local monotonic clock regressed (${ns} < ${this.#lastMonotonicNs})`,
      );
    }
    this.#lastMonotonicNs = ns;
    return ns;
  }

  #recordOutcome(kind, ok, reason, evalStartNs, extra = {}) {
    const latencyUs = (this.readMonotonicNs() - evalStartNs) / 1_000n;
    this.#counters.totalEvaluated += 1;
    if (ok) {
      this.#counters.approved += 1;
    } else {
      this.#counters.rejected += 1;
      const r = scrubTelemetryText(reason || "REJECTED");
      this.#counters.rejectionsByReason[r] = (this.#counters.rejectionsByReason[r] || 0) + 1;
      if (r === "BLOCKED_PROTOCOL_DRIFT") this.#counters.driftBlocked += 1;
      if (
        r === "SANDWICH_FORBIDDEN" ||
        r === "FRONTRUN_FORBIDDEN" ||
        r === "TOXIC_STRATEGY_FORBIDDEN" ||
        r === "TOXIC_SLIPPAGE_EXTRACTION_FORBIDDEN" ||
        r === "INVALID_BACKRUN_POSITION" ||
        r === "REBATE_BELOW_MINIMUM_5000_BPS"
      ) {
        this.#counters.complianceBlocked += 1;
      }
    }
    this.#lastEvalSummary = {
      kind: scrubTelemetryText(kind),
      ok: Boolean(ok),
      reason: scrubTelemetryText(reason || (ok ? "OK" : "REJECTED")),
      evalLatencyUs: latencyUs.toString(),
      ...extra,
    };
    return latencyUs;
  }

  enforceCleanBackrunOnly(spec, options) {
    enforceOfaDisarmed(this.#env);
    return enforceCleanBackrunOnly(spec, options);
  }

  matchCowIntentBatch(intents, options = {}) {
    enforceOfaDisarmed(this.#env);
    const t0 = this.readMonotonicNs();
    const res = matchCowIntentBatch(intents, options);
    if (res.ok && res.matchCount > 0) {
      this.#counters.cowBatchesMatched += 1;
      this.#counters.cowTwoWayMatches += res.twoWayCount;
      this.#counters.cowThreeWayMatches += res.threeWayCount;
    }
    const matched = res.ok && res.matchCount > 0;
    const outcomeReason = matched ? "OK" : res.ok ? "NO_COW_OVERLAP" : res.reason;
    const evalLatencyUs = this.#recordOutcome("cow_batch", matched, outcomeReason, t0, {
      matchCount: res.matchCount,
      twoWayCount: res.twoWayCount,
      threeWayCount: res.threeWayCount,
      conservationVerified: res.conservationVerified,
    });
    return { ...res, armed: false, liveBroadcastCapable: false, evalLatencyUs };
  }

  solveDutchAuctionFillTiming(auction, options = {}) {
    enforceOfaDisarmed(this.#env);
    const t0 = this.readMonotonicNs();
    const res = solveDutchAuctionFillTiming({ ...auction, ...options });
    if (res.executable) this.#counters.dutchAuctionsSolved += 1;
    const evalLatencyUs = this.#recordOutcome("dutch_auction", res.executable, res.reason, t0, {
      optimalTriggerBlock:
        res.optimalTriggerBlock != null ? res.optimalTriggerBlock.toString() : null,
      expectedSurplusAtTrigger: res.expectedSurplusAtTrigger.toString(),
    });
    return { ...res, armed: false, liveBroadcastCapable: false, evalLatencyUs };
  }

  priceMevShareCleanBackrun(bundle) {
    enforceOfaDisarmed(this.#env);
    const t0 = this.readMonotonicNs();
    const res = priceMevShareCleanBackrun(bundle);
    if (res.executable) this.#counters.mevShareBackrunsPriced += 1;
    const evalLatencyUs = this.#recordOutcome("mev_share_backrun", res.executable, res.reason, t0, {
      effectiveRebateBps: res.effectiveRebateBps.toString(),
      searcherExpectedEvWei: res.searcherExpectedEvWei.toString(),
    });
    return { ...res, armed: false, liveBroadcastCapable: false, evalLatencyUs };
  }

  priceCoreWriterDelayedArb(opportunity) {
    enforceOfaDisarmed(this.#env);
    const t0 = this.readMonotonicNs();
    const res = priceCoreWriterDelayedArb(opportunity);
    if (res.executable) this.#counters.coreWriterArbsPriced += 1;
    const evalLatencyUs = this.#recordOutcome("corewriter_arb", res.executable, res.reason, t0, {
      delayBufferBps: res.delayBufferBps.toString(),
      netExpectedProfitQuote: res.netExpectedProfitQuote.toString(),
    });
    return { ...res, armed: false, liveBroadcastCapable: false, evalLatencyUs };
  }

  /** Unified router dispatch across all 4 clean OFA / HyperEVM solver verticals. */
  routeOpportunity(request) {
    enforceOfaDisarmed(this.#env);
    if (!request || typeof request !== "object") {
      const t0 = this.readMonotonicNs();
      this.#recordOutcome("unknown", false, "INVALID_REQUEST", t0);
      return { executable: false, ok: false, reason: "INVALID_REQUEST", armed: false, liveBroadcastCapable: false };
    }
    const kind = String(request.kind ?? "").trim().toLowerCase();
    // Run Hard Line 1 guard up front whenever strategy/bundle hints are provided
    if (
      request.strategy != null ||
      request.bundleType != null ||
      request.isSandwich === true ||
      request.isFrontrun === true ||
      request.extractsUserSlippage === true ||
      request.frontrunTxCount != null
    ) {
      const t0 = this.readMonotonicNs();
      const guard = enforceCleanBackrunOnly(request, { throwOnViolation: false });
      if (!guard.allowed) {
        const evalLatencyUs = this.#recordOutcome(kind || "guarded", false, guard.code, t0);
        return {
          executable: false,
          ok: false,
          compliant: false,
          reason: guard.code,
          detail: guard.reason,
          armed: false,
          liveBroadcastCapable: false,
          evalLatencyUs,
        };
      }
    }

    if (kind === "cow_batch") {
      return this.matchCowIntentBatch(request.intents, request.options);
    }
    if (kind === "dutch_auction") {
      return this.solveDutchAuctionFillTiming(request.auction ?? request);
    }
    if (kind === "mev_share_backrun") {
      return this.priceMevShareCleanBackrun(request.bundle ?? request);
    }
    if (kind === "corewriter_arb") {
      return this.priceCoreWriterDelayedArb(request.opportunity ?? request);
    }

    const t0 = this.readMonotonicNs();
    const evalLatencyUs = this.#recordOutcome(kind || "unknown", false, "UNKNOWN_OFA_KIND", t0);
    return {
      executable: false,
      ok: false,
      reason: "UNKNOWN_OFA_KIND",
      detail: `Unsupported OFA route kind: ${scrubTelemetryText(kind)}`,
      armed: false,
      liveBroadcastCapable: false,
      evalLatencyUs,
    };
  }

  /**
   * Builds a deterministic, JSON-safe, secret-free telemetry snapshot for Control Center v21.12.0.
   */
  buildTelemetrySnapshot() {
    enforceOfaDisarmed(this.#env);
    const nowNs = this.readMonotonicNs();
    const uptimeMs = (nowNs - this.#startNs) / NS_PER_MS;

    const rejectionsSorted = {};
    for (const k of Object.keys(this.#counters.rejectionsByReason).sort()) {
      rejectionsSorted[scrubTelemetryText(k)] = this.#counters.rejectionsByReason[k];
    }

    return {
      schema: TELEMETRY_SCHEMA,
      controlCenterVersion: CONTROL_CENTER_TARGET_VERSION,
      armed: false,
      liveBroadcastCapable: false,
      hardLine1CleanOnlyEnforced: true,
      sandwichAndFrontrunHardBanned: true,
      driftBlocked: true,
      clockSource: "process.hrtime.bigint",
      minMevShareRebateBps: MIN_MEV_SHARE_REBATE_BPS.toString(),
      hyperevmChainId: HYPEREVM_CHAIN_ID.toString(),
      hyperevmReadPrecompile: HYPEREVM_READ_PRECOMPILE_BASE,
      hyperevmCoreWriter: HYPEREVM_CORE_WRITER_ADDRESS,
      monotonicUptimeMs: uptimeMs.toString(),
      counters: {
        totalEvaluated: this.#counters.totalEvaluated,
        approved: this.#counters.approved,
        rejected: this.#counters.rejected,
        complianceBlocked: this.#counters.complianceBlocked,
        driftBlocked: this.#counters.driftBlocked,
        cowBatchesMatched: this.#counters.cowBatchesMatched,
        cowTwoWayMatches: this.#counters.cowTwoWayMatches,
        cowThreeWayMatches: this.#counters.cowThreeWayMatches,
        dutchAuctionsSolved: this.#counters.dutchAuctionsSolved,
        mevShareBackrunsPriced: this.#counters.mevShareBackrunsPriced,
        coreWriterArbsPriced: this.#counters.coreWriterArbsPriced,
        rejectionsByReason: rejectionsSorted,
      },
      lastEval: this.#lastEvalSummary ? { ...this.#lastEvalSummary } : null,
    };
  }
}
