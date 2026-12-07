/**
 * APEX W67-MAX (Lane B) — Deterministic Oracle-Lag Evidence Producer, KEEPERS-B-7 Atomic V3 Route Linter,
 * KEEPERS-B-11 Exact L2 L1-Data-Fee Accounting & Multi-Lender Flashloan Optimizer (`oracle_rebase_bot/`).
 *
 * Pure exact-BigInt verification, linting, and sizing module. Zero network I/O, zero keys, zero signing, zero JS floats.
 * Ships 100% DISARMED (`ORACLE_REBASE_LIVE_ARMED=0`, `LIVE_BROADCAST_CAPABLE = false`).
 *
 * Capabilities:
 *   1. `buildOracleLagEvidence`: Given read-only Chainlink `latestRoundData` (`answer`, `updatedAt`, `roundId`),
 *      Pyth Hermes / DEX spot price (`price`, `publishTime`, `conf`), staleness bounds, and heartbeat / deviation
 *      thresholds, emits a strictly verified, fail-closed `oracleEvidence` record directly compatible with
 *      `oracle_rebase_runner.mjs::latencyGateInputsForPlan`.
 *   2. `lintOracleRebaseV3Route` / `bindLintedOracleRebaseV3Route` (`KEEPERS-B-7`): Strictly validates V3
 *      `FLASH_STEPS` / `BATCH_STEPS` routes before binding/signing (`minProfit > 0`, non-empty steps, approved
 *      selectors only, exact borrow binding `FROM_PLAN` / `FROM_BORROW`, flat settlement token parity, zero
 *      arbitrary-call smuggling, non-zero executor), refusing unsafe routes with coded reasons.
 *   3. `KEEPERS-B-11` exact L2 L1-data-fee accounting (`computeOracleRebaseGasAccounting`,
 *      `applyL2DataFeeToOracleRebasePlan`) for Pendle parity, matured-PT atomic redeem, and LST rebase plans on
 *      Arbitrum / Base / Optimism + global multi-lender flashloan optimal sizer (`sizeOracleRebaseFlashloan`).
 */

import {
  BPS,
  SafetyError,
  USD_MICRO,
  WAD,
  absBig,
  ceilDiv,
  maxBig,
  minBig,
  mulDivCeil,
  scaleToWad,
} from "./rpc_safety.mjs";
import {
  FLASH_KIND,
  FORBIDDEN_SELECTORS,
  MAX_STEPS,
  MODE_PAY,
  NATIVE,
  STEP_BUILDERS,
  VENUE_SIGNATURES,
  bindV3Route,
  buildStepsFromTemplate,
  isForbiddenSelector,
  selectorOf,
} from "../keepers_evm/executor_v3_encoder.mjs";
import {
  MAX_UINT256,
  ZERO_ADDRESS,
  functionSelector,
  isValidAddress,
} from "../keepers_evm/evm_live_signer.mjs";

export const SCHEMA = "apex.oracle_rebase_bot.oracle_lag_evidence.v1";
export const LIVE_BROADCAST_CAPABLE = false;
export const DISARMED_BY_DEFAULT = true;

export { BPS, USD_MICRO, WAD };
export const GWEI = 1_000_000_000n;
export const MAX_U256 = MAX_UINT256;
export const DEFAULT_MAX_TX_COST_WEI = 50_000_000_000_000_000n;
export const DEFAULT_LOTS = 512n;
export const MAX_LOTS = 4_096n;
export const MAX_LENDERS = 16;

const lc = (s) => String(s ?? "").toLowerCase();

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

/** Supported oracle_rebase flashloan lenders and default fee schedule (bps). */
export const ORACLE_REBASE_FLASHLOAN_LENDER_FEES_BPS = Object.freeze({
  BALANCER: 0n,
  MORPHO: 0n,
  UNIV4: 0n,
  EULER: 0n,
  SKY_FLASH: 0n,
  AAVE_V3: 5n,
});

export const ORACLE_REBASE_FLASHLOAN_LENDER_ORDER = Object.freeze(
  Object.keys(ORACLE_REBASE_FLASHLOAN_LENDER_FEES_BPS),
);

/** Allowed V3 route paths for oracle_rebase_bot. */
export const ALLOWED_V3_PATHS = Object.freeze(new Set(["FLASH_STEPS", "BATCH_STEPS"]));

/** Allowed dynamic flash-borrow binding tokens for V3 FLASH_STEPS routes. */
export const ALLOWED_BORROW_BINDINGS = Object.freeze(new Set(["FROM_PLAN", "FROM_BORROW"]));

/** Extra Pendle / LST wrap signatures allowed on audited oracle_rebase routes (computed via Keccak-256). */
export const EXTRA_APPROVED_SIGNATURES = Object.freeze({
  pendleMintPyFromSy: "mintPyFromSy(address,address,uint256,uint256)",
  pendleRedeemPyToSy: "redeemPyToSy(address,address,uint256,uint256)",
  pendleSwapExactTokenForPt:
    "swapExactTokenForPt(address,address,uint256,(uint256,uint256,uint256,uint256,uint256),(address,uint256,address,address,(uint8,address,bytes,bool)),(address,uint256,bytes,bytes))",
  pendleSwapExactPtForToken:
    "swapExactPtForToken(address,address,uint256,(address,uint256,address,address,(uint8,address,bytes,bool)),(address,uint256,bytes,bytes))",
  wstEthWrap: "wrap(uint256)",
  wstEthUnwrap: "unwrap(uint256)",
  wethDeposit: "deposit()",
  wethWithdraw: "withdraw(uint256)",
});

/** Canonical approved 4-byte selectors for KEEPERS-B-7 atomic V3 oracle_rebase routes. */
export const APPROVED_ORACLE_REBASE_SELECTORS = Object.freeze(new Set([
  ...Object.values(VENUE_SIGNATURES).map(functionSelector),
  ...Object.values(EXTRA_APPROVED_SIGNATURES).map(functionSelector),
]));

/** Explicit smuggling / proxy / transfer selectors always refused by KEEPERS-B-7 even under custom allowlists. */
export const SMUGGLING_SELECTOR_SIGNATURES = Object.freeze([
  "multicall(bytes[])",
  "multicall(uint256,bytes[])",
  "multicall(bytes32,bytes[])",
  "aggregate((address,bytes)[])",
  "aggregate3((address,bool,bytes)[])",
  "aggregate3Value((address,bool,uint256,bytes)[])",
  "tryAggregate(bool,(address,bytes)[])",
  "execute(bytes,bytes[],uint256)",
  "execute(address,bytes)",
  "transfer(address,uint256)",
  "transferFrom(address,address,uint256)",
  "safeTransferFrom(address,address,uint256)",
  "safeTransferFrom(address,address,uint256,bytes)",
]);

export const SMUGGLING_SELECTORS = Object.freeze(new Set(SMUGGLING_SELECTOR_SIGNATURES.map(functionSelector)));
const FORBIDDEN_SELECTOR_SET = new Set(FORBIDDEN_SELECTORS);

export class OracleEvidenceError extends SafetyError {
  constructor(code, message) {
    super(code, message);
    this.name = "OracleEvidenceError";
  }
}

function fail(code, message) {
  throw new OracleEvidenceError(code, message);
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

function parseStrictPositiveUint(raw) {
  if (typeof raw === "bigint") return raw > 0n && raw <= MAX_U256 ? raw : null;
  if (typeof raw === "string" && /^(?:0x[0-9a-fA-F]+|\d+)$/.test(raw.trim())) {
    const v = BigInt(raw.trim());
    return v > 0n && v <= MAX_U256 ? v : null;
  }
  if (typeof raw === "number" && Number.isSafeInteger(raw) && raw > 0) {
    return BigInt(raw);
  }
  return null;
}

function toBigIntStrictOrNull(raw) {
  if (typeof raw === "bigint") return raw;
  return null;
}

// ---------------------------------------------------------------------------------------------------------------
// 1. Deterministic Fail-Closed Oracle-Lag Evidence Builder (`buildOracleLagEvidence`)
// ---------------------------------------------------------------------------------------------------------------

/**
 * Deterministic, fail-closed oracle-lag evidence producer for `ORACLE_LAG_PRESTAGE_PLAN`.
 *
 * Validates read-only Chainlink `latestRoundData` (`answer`, `updatedAt`, `roundId`, optional `answeredInRound`)
 * against Pyth Hermes (`price`, `publishTime`, `conf`, `expo`) or DEX spot reference price (`priceWad`, `publishTime`),
 * enforces strict staleness, non-future timestamp, and confidence-ratio bounds, and computes exact BigInt
 * divergence in bps.
 *
 * Returns a record with `{ oracleLagDetected, divergenceBps, chainlinkAgeS, pythAgeS, confidenceRatioBps,
 * stale, reason, reasons, verified, pyth, chainlink, ... }` that also feeds directly into
 * `oracle_rebase_runner.mjs::latencyGateInputsForPlan`.
 */
export function buildOracleLagEvidence({
  chainlink = null,
  pyth = null,
  dexSpot = null,
  nowS = null,
  nowMs = undefined,
  deviationBps = 50n,
  heartbeatS = 3_600n,
  preStageLeadS = 0n,
  maxChainlinkAgeS = null,
  maxStaleGraceS = 60n,
  maxPythAgeS = 5n,
  maxConfidenceRatioBps = 25n,
  maxSanityDivergenceBps = 5_000n,
  maxFutureSkewS = 0n,
  requireConfidenceAdjusted = false,
} = {}) {
  // The clock is BLOCK time (`nowS`: the timestamp of the block the feeds were read at) and nothing else. A PC wall
  // clock (`nowMs`) is refused, not converted: under host skew it turned a 3 s Chainlink age into 63 s or -57 s.
  if (nowMs !== undefined && nowMs !== null) fail("WALL_CLOCK_REFUSED", "nowMs (PC clock) is not accepted; pass nowS = block timestamp in seconds");
  const resolvedNowS = nowS !== null && nowS !== undefined
    ? reqBigInt(nowS, "nowS", { min: 1n })
    : fail("MISSING_CLOCK", "nowS (BigInt block-time seconds) is required");

  const devThresh = reqBigInt(deviationBps, "deviationBps", { min: 1n, max: BPS });
  const hbS = reqBigInt(heartbeatS, "heartbeatS", { min: 1n, max: 86_400n * 30n });
  const leadS = reqBigInt(preStageLeadS, "preStageLeadS", { min: 0n, max: hbS });
  const graceS = reqBigInt(maxStaleGraceS, "maxStaleGraceS", { min: 0n, max: 86_400n });
  const clMaxAgeS = maxChainlinkAgeS !== null && maxChainlinkAgeS !== undefined
    ? reqBigInt(maxChainlinkAgeS, "maxChainlinkAgeS", { min: 0n, max: 86_400n * 30n })
    : hbS + graceS;
  const pythMaxAgeS = reqBigInt(maxPythAgeS, "maxPythAgeS", { min: 0n, max: 86_400n });
  const maxConfBps = reqBigInt(maxConfidenceRatioBps, "maxConfidenceRatioBps", { min: 0n, max: BPS });
  const maxSanityDivBps = reqBigInt(maxSanityDivergenceBps, "maxSanityDivergenceBps", { min: devThresh, max: BPS * 10n });
  const futureSkewS = reqBigInt(maxFutureSkewS, "maxFutureSkewS", { min: 0n, max: 60n });

  const reasons = [];
  let stale = false;

  // --- 1a. Validate Chainlink latestRoundData ---
  let chainlinkPriceWad = null;
  let chainlinkAgeS = null;
  let heartbeatRemainingS = null;
  let normalizedChainlink = null;

  if (!chainlink || typeof chainlink !== "object" || Array.isArray(chainlink)) {
    reasons.push("CHAINLINK_MISSING");
    stale = true;
  } else {
    const answer = toBigIntStrictOrNull(chainlink.answer);
    const updatedAt = toBigIntStrictOrNull(chainlink.updatedAt ?? chainlink.updatedAtS);
    const roundId = toBigIntStrictOrNull(chainlink.roundId);
    const answeredInRound = chainlink.answeredInRound !== undefined
      ? toBigIntStrictOrNull(chainlink.answeredInRound)
      : roundId;
    const decimals = chainlink.decimals;

    if (answer === null || updatedAt === null || roundId === null || !Number.isSafeInteger(decimals) || decimals < 0 || decimals > 18) {
      reasons.push("CHAINLINK_MALFORMED");
      stale = true;
    } else {
      if (answer <= 0n) reasons.push("CHAINLINK_NON_POSITIVE_ANSWER");
      if (roundId <= 0n) reasons.push("CHAINLINK_INVALID_ROUND");
      if (answeredInRound === null || answeredInRound < roundId) {
        reasons.push("CHAINLINK_INCOMPLETE_ROUND");
      }
      if (updatedAt <= 0n) {
        reasons.push("CHAINLINK_ZERO_TIMESTAMP");
        stale = true;
      } else if (updatedAt > resolvedNowS + futureSkewS) {
        chainlinkAgeS = resolvedNowS - updatedAt; // negative signals future timestamp
        reasons.push("CHAINLINK_FUTURE_TIMESTAMP");
        stale = true;
      } else {
        chainlinkAgeS = updatedAt > resolvedNowS ? 0n : resolvedNowS - updatedAt;
        heartbeatRemainingS = hbS - chainlinkAgeS;
        if (chainlinkAgeS > clMaxAgeS) {
          reasons.push("CHAINLINK_STALE");
          stale = true;
        }
      }
      if (answer > 0n) {
        chainlinkPriceWad = scaleToWad(answer, decimals);
        if (chainlinkPriceWad <= 0n) reasons.push("CHAINLINK_PRICE_UNDERFLOW");
      }
      if (updatedAt > 0n && answer > 0n && roundId > 0n && answeredInRound !== null) {
        normalizedChainlink = {
          answer,
          decimals,
          roundId,
          answeredInRound,
          updatedAtS: updatedAt,
          updatedAtMs: Number(updatedAt * 1_000n),
        };
      }
    }
  }

  // --- 1b. Validate Pyth Hermes or DEX Spot Reference Price ---
  let pythPriceWad = null;
  let dexSpotPriceWad = null;
  let refPriceWad = null;
  let pythAgeS = null;
  let confidenceRatioBps = null;
  let normalizedPyth = null;
  let normalizedDexSpot = null;
  let refSource = "pyth_hermes";

  if (pyth !== null && pyth !== undefined) {
    if (typeof pyth !== "object" || Array.isArray(pyth)) {
      reasons.push("PYTH_MALFORMED");
      stale = true;
    } else {
      const price = toBigIntStrictOrNull(pyth.price);
      const conf = toBigIntStrictOrNull(pyth.conf);
      const publishTime = toBigIntStrictOrNull(pyth.publishTime ?? pyth.publishTimeS);
      const expo = pyth.expo;

      if (
        price === null ||
        conf === null ||
        publishTime === null ||
        !Number.isSafeInteger(expo) ||
        expo < -18 ||
        expo > 18
      ) {
        reasons.push("PYTH_MALFORMED");
        stale = true;
      } else {
        if (price <= 0n) reasons.push("PYTH_NON_POSITIVE_PRICE");
        if (conf < 0n) reasons.push("PYTH_NEGATIVE_CONFIDENCE");
        if (publishTime <= 0n) {
          reasons.push("PYTH_ZERO_TIMESTAMP");
          stale = true;
        } else if (publishTime > resolvedNowS + futureSkewS) {
          pythAgeS = resolvedNowS - publishTime; // negative signals future timestamp
          reasons.push("PYTH_FUTURE_TIMESTAMP");
          stale = true;
        } else {
          pythAgeS = publishTime > resolvedNowS ? 0n : resolvedNowS - publishTime;
          if (pythAgeS > pythMaxAgeS) {
            reasons.push("PYTH_STALE");
            stale = true;
          }
        }
        if (price > 0n && conf >= 0n) {
          confidenceRatioBps = mulDivCeil(conf, BPS, price);
          if (confidenceRatioBps > maxConfBps) {
            reasons.push("PYTH_WIDE_CONFIDENCE");
          }
          const shift = 18 + expo;
          pythPriceWad = shift >= 0 ? price * (10n ** BigInt(shift)) : price / (10n ** BigInt(-shift));
          if (pythPriceWad <= 0n) {
            reasons.push("PYTH_PRICE_UNDERFLOW");
            pythPriceWad = null;
          } else {
            refPriceWad = pythPriceWad;
          }
        }
        if (price > 0n && conf >= 0n && publishTime > 0n && pythPriceWad !== null) {
          normalizedPyth = {
            price,
            conf,
            expo,
            publishTimeS: publishTime,
            publishTimeMs: Number(publishTime * 1_000n),
          };
        }
      }
    }
  } else if (dexSpot !== null && dexSpot !== undefined) {
    refSource = "dex_spot";
    if (typeof dexSpot !== "object" || Array.isArray(dexSpot)) {
      reasons.push("DEX_SPOT_MALFORMED");
      stale = true;
    } else {
      const publishTime = toBigIntStrictOrNull(dexSpot.publishTime ?? dexSpot.updatedAt ?? dexSpot.updatedAtS);
      const conf = dexSpot.conf !== undefined ? toBigIntStrictOrNull(dexSpot.conf) : 0n;
      let spotWad = null;
      let spotUnderflow = false;
      if (dexSpot.priceWad !== undefined && dexSpot.priceWad !== null) {
        spotWad = toBigIntStrictOrNull(dexSpot.priceWad);
      } else if (dexSpot.price !== undefined && dexSpot.price !== null) {
        const rawPx = toBigIntStrictOrNull(dexSpot.price);
        const dec = dexSpot.decimals;
        if (rawPx !== null && Number.isSafeInteger(dec) && dec >= 0 && dec <= 36) {
          if (rawPx > 0n) {
            spotWad = scaleToWad(rawPx, dec);
            if (spotWad <= 0n) spotUnderflow = true;
          } else {
            spotWad = rawPx;
          }
        }
      }
      if (spotWad === null || conf === null || publishTime === null) {
        reasons.push("DEX_SPOT_MALFORMED");
        stale = true;
      } else {
        if (spotUnderflow) reasons.push("DEX_SPOT_PRICE_UNDERFLOW");
        else if (spotWad <= 0n) reasons.push("DEX_SPOT_NON_POSITIVE_PRICE");
        if (conf < 0n) reasons.push("DEX_SPOT_NEGATIVE_CONFIDENCE");
        if (publishTime <= 0n) {
          reasons.push("DEX_SPOT_ZERO_TIMESTAMP");
          stale = true;
        } else if (publishTime > resolvedNowS + futureSkewS) {
          pythAgeS = resolvedNowS - publishTime;
          reasons.push("PYTH_FUTURE_TIMESTAMP");
          stale = true;
        } else {
          pythAgeS = publishTime > resolvedNowS ? 0n : resolvedNowS - publishTime;
          if (pythAgeS > pythMaxAgeS) {
            reasons.push("PYTH_STALE");
            stale = true;
          }
        }
        if (spotWad > 0n && conf >= 0n) {
          dexSpotPriceWad = spotWad;
          refPriceWad = spotWad;
          confidenceRatioBps = mulDivCeil(conf, BPS, spotWad);
          if (confidenceRatioBps > maxConfBps) {
            reasons.push("PYTH_WIDE_CONFIDENCE");
          }
          // Never spoof a DEX spot price into `ev.pyth` (same-block-manipulable, no Hermes attestation).
          if (publishTime > 0n) {
            normalizedDexSpot = {
              priceWad: spotWad,
              confWad: conf,
              publishTimeS: publishTime,
              publishTimeMs: Number(publishTime * 1_000n),
            };
          }
        }
      }
    }
  } else {
    reasons.push("PYTH_MISSING");
    stale = true;
  }

  // --- 1c. Exact BigInt Divergence & Lag Detection ---
  let divergenceBps = 0n;
  let signedDivergenceBps = 0n;
  let confidenceAdjustedDivergenceBps = 0n;
  let direction = "FLAT";
  let deviationTriggered = false;
  let heartbeatTriggered = false;

  if (chainlinkPriceWad !== null && chainlinkPriceWad > 0n && refPriceWad !== null && refPriceWad > 0n) {
    const diffWad = refPriceWad - chainlinkPriceWad;
    signedDivergenceBps = (diffWad * BPS) / chainlinkPriceWad;
    divergenceBps = (absBig(diffWad) * BPS) / chainlinkPriceWad; // conservative floor
    direction = diffWad > 0n ? "UP" : diffWad < 0n ? "DOWN" : "FLAT";
    const confBps = confidenceRatioBps ?? 0n;
    confidenceAdjustedDivergenceBps = divergenceBps > confBps ? divergenceBps - confBps : 0n;

    if (divergenceBps > maxSanityDivBps) {
      reasons.push("EXCESSIVE_CROSS_FEED_DIVERGENCE");
    }
    const effectiveDiv = requireConfidenceAdjusted ? confidenceAdjustedDivergenceBps : divergenceBps;
    deviationTriggered = effectiveDiv >= devThresh;
    if (chainlinkAgeS !== null && chainlinkAgeS >= 0n) {
      heartbeatTriggered = leadS > 0n
        ? chainlinkAgeS >= hbS - leadS
        : chainlinkAgeS >= hbS;
    }
  }

  // The reference must be the NEWER observation. One published at or before the on-chain oracle's own update is not:
  // the oracle has already caught up with it, so the divergence is our stale reference, never a pending push. EQUAL
  // seconds refuses too: both stamps have 1 s resolution, so equal cannot prove the reference came second.
  const refPublishS = normalizedPyth?.publishTimeS ?? normalizedDexSpot?.publishTimeS ?? null;
  if (refPublishS !== null && normalizedChainlink !== null && refPublishS <= normalizedChainlink.updatedAtS) {
    reasons.push("REFERENCE_OLDER_THAN_ORACLE");
    stale = true;
  }

  const verified = reasons.length === 0;
  let oracleLagDetected = false;
  let primaryReason;

  if (!verified) {
    primaryReason = reasons[0];
  } else if (divergenceBps === 0n) {
    reasons.push("ZERO_DIVERGENCE");
    primaryReason = "ZERO_DIVERGENCE";
  } else if (requireConfidenceAdjusted && confidenceAdjustedDivergenceBps === 0n) {
    reasons.push("DIVERGENCE_WITHIN_CONFIDENCE_BAND");
    primaryReason = "DIVERGENCE_WITHIN_CONFIDENCE_BAND";
  } else if (deviationTriggered && heartbeatTriggered) {
    oracleLagDetected = true;
    primaryReason = "ORACLE_LAG_DEVIATION_AND_HEARTBEAT";
  } else if (deviationTriggered) {
    oracleLagDetected = true;
    primaryReason = "ORACLE_LAG_DEVIATION";
  } else if (heartbeatTriggered) {
    oracleLagDetected = true;
    primaryReason = "ORACLE_LAG_HEARTBEAT_IMMINENT";
  } else {
    reasons.push("SUB_THRESHOLD_DIVERGENCE");
    primaryReason = "SUB_THRESHOLD_DIVERGENCE";
  }

  return {
    schema: SCHEMA,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    nowS: resolvedNowS, // the block time every age in this record was computed against
    refSource,
    verified,
    qualified: oracleLagDetected,
    oracleLagDetected,
    direction,
    divergenceBps,
    signedDivergenceBps,
    confidenceAdjustedDivergenceBps,
    deviationBps: devThresh,
    chainlinkPriceWad,
    pythPriceWad,
    dexSpotPriceWad,
    refPriceWad,
    chainlinkAgeS,
    pythAgeS,
    heartbeatS: hbS,
    heartbeatRemainingS,
    confidenceRatioBps,
    // the bounds this record was verified under (the latency gate re-checks under the same ones, never its legacy defaults)
    maxChainlinkAgeS: clMaxAgeS,
    maxPythAgeS: pythMaxAgeS,
    maxConfidenceRatioBps: maxConfBps,
    maxSanityDivergenceBps: maxSanityDivBps,
    deviationTriggered,
    heartbeatTriggered,
    stale,
    reason: primaryReason,
    reasons: [...new Set(reasons)],
    // Clear raw feed payloads whenever verification fails so callers cannot consume unverified quotes.
    pyth: verified ? normalizedPyth : null,
    dexSpot: verified ? normalizedDexSpot : null,
    chainlink: verified ? normalizedChainlink : null,
  };
}

/**
 * Fail-closed helper attaching verified `oracleEvidence` to an `ORACLE_LAG_PRESTAGE_PLAN` so it can
 * safely pass through `oracle_rebase_runner.mjs::latencyGateInputsForPlan` without fabricating fixtures.
 */
export function attachVerifiedOracleLagEvidence(plan, evidence) {
  if (!plan || typeof plan !== "object" || plan.kind !== "ORACLE_LAG_PRESTAGE_PLAN") {
    return { qualified: false, plan: null, reason: "NOT_ORACLE_LAG_PRESTAGE_PLAN" };
  }
  if (!evidence || evidence.verified !== true || evidence.oracleLagDetected !== true || evidence.stale === true) {
    return {
      qualified: false,
      plan: null,
      reason: evidence?.reason || "ORACLE_EVIDENCE_UNVERIFIED",
    };
  }
  if (!evidence.pyth || !evidence.chainlink) {
    return { qualified: false, plan: null, reason: "ORACLE_EVIDENCE_INCOMPLETE" };
  }
  return {
    qualified: true,
    reason: evidence.reason,
    plan: {
      ...plan,
      oracleEvidence: evidence,
    },
  };
}

// ---------------------------------------------------------------------------------------------------------------
// 2. KEEPERS-B-7 Atomic V3 Route Linter (`lintOracleRebaseV3Route`) & Safe Binder
// ---------------------------------------------------------------------------------------------------------------

function resolveFlashKind(k) {
  if (typeof k === "number" && Number.isSafeInteger(k) && Object.values(FLASH_KIND).includes(k)) return k;
  if (typeof k === "string" && /^\d$/.test(k) && Object.values(FLASH_KIND).includes(Number(k))) return Number(k);
  const key = String(k ?? "").toUpperCase();
  return Object.hasOwn(FLASH_KIND, key) ? FLASH_KIND[key] : null;
}

function checkTemplateRecipients(tpl, executorLc) {
  const fields = ["recipient", "receiver", "owner", "usr", "to"];
  for (const f of fields) {
    if (tpl[f] === undefined || tpl[f] === null) continue;
    const raw = String(tpl[f]);
    if (raw === "$EXECUTOR") continue;
    if (lc(raw) !== executorLc) {
      return `step recipient field "${f}" points outside executor`;
    }
  }
  return null;
}

/**
 * KEEPERS-B-7 Atomic V3 Route Lint for `oracle_rebase_bot` (`FLASH_STEPS` / `BATCH_STEPS`).
 *
 * Strictly validates before binding/signing:
 *   - non-zero, valid-checksum `executor`
 *   - `path` in `{FLASH_STEPS, BATCH_STEPS}`
 *   - `minProfit > 0` (exact uint256, backed on-chain by `ApexAtomicFlashExecutorV3` `ZeroMinProfit` / `InsufficientProfit`)
 *   - non-empty steps (`1..MAX_STEPS`)
 *   - approved selectors only & zero arbitrary-call smuggling (`allowRawSteps` is `false` by default; forbidden
 *     approval/permit/multicall/transfer selectors are always refused; step targets cannot be `executor` or
 *     `ZERO_ADDRESS`; step recipients must stay `$EXECUTOR`)
 *   - target-address allowlisting requires passing `allowedTargets` (refuses any step whose `target`/router is outside
 *     `allowedTargets` with `UNAPPROVED_TARGET`, matching on-chain `TargetNotAllowed` backed by `minProfit > 0`)
 *   - exact borrow binding (`FROM_PLAN` with positive `flashUsdMicroToRaw`, or `FROM_BORROW`) on `FLASH_STEPS`,
 *     plus verifying step 0 actually consumes the dynamic borrowed amount
 *   - flat settlement token parity (`loanToken === profitToken` on `FLASH_STEPS`, final `tokenOut === profitToken`,
 *     first `tokenIn === loanToken` / `profitToken`, and unbroken step-to-step `tokenOut -> tokenIn` flow)
 *
 * Never throws on bad routes: always returns `{ ok, reasons, reason, ... }` fail-closed.
 */
export function lintOracleRebaseV3Route(
  route,
  {
    executor = null,
    allowedSelectors = APPROVED_ORACLE_REBASE_SELECTORS,
    allowedTargets = null,
    allowRawSteps = false,
    requireBorrowBinding = true,
  } = {},
) {
  const reasons = [];
  const add = (code) => {
    if (!reasons.includes(code)) reasons.push(code);
  };

  if (!route || typeof route !== "object" || Array.isArray(route)) {
    return {
      ok: false,
      schema: SCHEMA,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      path: null,
      chainId: null,
      executor: null,
      borrowBinding: null,
      profitToken: null,
      loanToken: null,
      minProfit: null,
      stepCount: 0,
      stepSelectors: [],
      reasons: ["ROUTE_NOT_OBJECT"],
      reason: "ROUTE_NOT_OBJECT",
    };
  }

  const chainId = Number(route.chainId);
  if (!Number.isSafeInteger(chainId) || chainId <= 0) {
    add("INVALID_CHAIN_ID");
  }

  const routePath = String(route.path ?? "");
  if (!ALLOWED_V3_PATHS.has(routePath)) {
    add("UNSUPPORTED_ROUTE_PATH");
  }

  const rawExecutor = executor ?? route.executor ?? null;
  let normExecutor = null;
  if (
    typeof rawExecutor !== "string" ||
    !isValidAddress(rawExecutor, { allowZero: false }) ||
    lc(rawExecutor) === ZERO_ADDRESS ||
    lc(rawExecutor) === NATIVE
  ) {
    add("ZERO_OR_INVALID_EXECUTOR");
  } else {
    normExecutor = lc(rawExecutor);
  }

  const minProfit = parseStrictPositiveUint(route.minProfit);
  if (minProfit === null) {
    add("NON_POSITIVE_MIN_PROFIT");
  }

  let profitToken = null;
  if (typeof route.profitToken !== "string" || !isValidAddress(route.profitToken, { allowZero: false })) {
    add("INVALID_PROFIT_TOKEN");
  } else {
    profitToken = lc(route.profitToken);
  }

  // Borrow binding & flash configuration checks
  let borrowBinding = null;
  let loanToken = null;

  if (routePath === "FLASH_STEPS") {
    const f = route.flash;
    if (!f || typeof f !== "object" || Array.isArray(f)) {
      add("MISSING_FLASH_CONFIG");
    } else {
      if (resolveFlashKind(f.kind) === null) add("INVALID_FLASH_KIND");
      if (typeof f.provider !== "string" || !isValidAddress(f.provider, { allowZero: false })) {
        add("INVALID_FLASH_PROVIDER");
      }
      if (
        typeof f.loanToken !== "string" ||
        !isValidAddress(f.loanToken, { allowZero: false }) ||
        lc(f.loanToken) === NATIVE
      ) {
        add("INVALID_LOAN_TOKEN");
      } else {
        loanToken = lc(f.loanToken);
      }

      const amtToken = typeof f.amount === "string" ? f.amount.trim() : f.amount;
      if (typeof amtToken === "string" && ALLOWED_BORROW_BINDINGS.has(amtToken)) {
        borrowBinding = amtToken;
        if (amtToken === "FROM_PLAN") {
          const scale = parseStrictPositiveUint(route.flashUsdMicroToRaw);
          if (scale === null) add("MISSING_FLASH_SCALE");
        }
      } else if (requireBorrowBinding) {
        add("MISSING_OR_UNBOUND_BORROW_AMOUNT");
      } else {
        const fixedAmt = parseStrictPositiveUint(amtToken);
        if (fixedAmt === null) add("MISSING_OR_UNBOUND_BORROW_AMOUNT");
        else borrowBinding = "FIXED_EXPLICIT";
      }

      if (loanToken !== null && profitToken !== null && loanToken !== profitToken) {
        add("SETTLEMENT_LOAN_TOKEN_MISMATCH");
      }
    }
  } else if (routePath === "BATCH_STEPS") {
    borrowBinding = "BATCH_EXPLICIT";
    if (route.flash !== undefined && route.flash !== null) {
      add("BATCH_HAS_UNEXPECTED_FLASH");
    }
  }

  // Steps validation, anti-smuggling, selector allowlist & token flow parity
  const rawSteps = route.steps;
  const stepSelectors = [];
  let encodedSteps = null;

  if (!Array.isArray(rawSteps) || rawSteps.length === 0) {
    add("EMPTY_STEPS");
  } else if (rawSteps.length > MAX_STEPS) {
    add("TOO_MANY_STEPS");
  } else {
    const allowedSet = allowedSelectors instanceof Set
      ? new Set([...allowedSelectors].map(lc))
      : new Set(Array.from(allowedSelectors ?? [], lc));
    let allowedTargetSet = null;
    if (allowedTargets !== null && allowedTargets !== undefined) {
      if (!(allowedTargets instanceof Set) && !Array.isArray(allowedTargets)) {
        add("INVALID_ALLOWED_TARGETS");
      } else {
        allowedTargetSet = new Set();
        for (const t of allowedTargets) {
          if (typeof t !== "string" || !isValidAddress(t, { allowZero: false })) {
            add("INVALID_ALLOWED_TARGETS");
          } else {
            allowedTargetSet.add(lc(t));
          }
        }
      }
    }

    // Pre-check templates for raw smuggling, unknown kinds, and unsafe recipients
    for (let i = 0; i < rawSteps.length; i++) {
      const tpl = rawSteps[i];
      if (!tpl || typeof tpl !== "object" || Array.isArray(tpl)) {
        add("STEP_ENCODE_FAILED");
        continue;
      }
      const kind = String(tpl.kind ?? "");
      if (!Object.hasOwn(STEP_BUILDERS, kind)) {
        add("ARBITRARY_CALL_SMUGGLING");
        continue;
      }
      if (kind === "raw" && !allowRawSteps) {
        add("ARBITRARY_RAW_STEP_FORBIDDEN");
      }
      if (normExecutor !== null) {
        const recipErr = checkTemplateRecipients(tpl, normExecutor);
        if (recipErr !== null) add("UNSAFE_STEP_RECIPIENT");
      }
    }

    // Compile each step individually so every forbidden/malformed step reports its exact reason
    const compileExec = normExecutor ?? "0x000000000000000000000000000000000000dead";
    encodedSteps = [];
    let anyStepEncodeFailed = false;
    for (let i = 0; i < rawSteps.length; i++) {
      try {
        const [compiled] = buildStepsFromTemplate([rawSteps[i]], { executor: compileExec });
        encodedSteps.push(compiled);
      } catch (err) {
        anyStepEncodeFailed = true;
        const code = err?.code;
        if (code === "V3_FORBIDDEN_SELECTOR") add("FORBIDDEN_SELECTOR");
        else if (String(err?.message ?? "").includes("BadPatch")) add("BAD_PATCH_OFFSET");
        else add("STEP_ENCODE_FAILED");
      }
    }

    let liveAmount = routePath === "FLASH_STEPS" ? 1n : 0n;
    for (let i = 0; i < encodedSteps.length; i++) {
      const s = encodedSteps[i];
      if (s.target === ZERO_ADDRESS || (normExecutor !== null && s.target === normExecutor)) {
        add("SELF_CALL_OR_ZERO_TARGET");
      }
      if (allowedTargetSet !== null && !allowedTargetSet.has(s.target)) {
        add("UNAPPROVED_TARGET");
      }

      const sel = selectorOf(s.callData);
      stepSelectors.push(sel);
      if (sel === null) {
        add("ARBITRARY_CALL_SMUGGLING");
      } else {
        if (isForbiddenSelector(s.callData) || FORBIDDEN_SELECTOR_SET.has(sel)) {
          add("FORBIDDEN_SELECTOR");
        }
        if (SMUGGLING_SELECTORS.has(sel)) {
          add("ARBITRARY_CALL_SMUGGLING");
        }
        if (!allowedSet.has(sel)) {
          add("UNAPPROVED_SELECTOR");
        }
      }

      if (!anyStepEncodeFailed) {
        // Exact live-amount & patchOffset parity with ApexAtomicFlashExecutorV3._runSteps
        const effectiveIn = s.amountIn !== 0n ? s.amountIn : liveAmount;
        if (s.patchOffset !== 0n && effectiveIn === 0n) {
          add(i === 0 && routePath === "BATCH_STEPS" ? "BATCH_STEP0_ZERO_LIVE_AMOUNT" : "BAD_PATCH_OFFSET");
        }
        if (s.tokenOut !== ZERO_ADDRESS) {
          liveAmount = 1n;
        }
      }
    }

    if (!anyStepEncodeFailed && encodedSteps.length > 0) {
      // FLASH_STEPS step 0 must consume the dynamic borrowed amount (via live patch or MODE_PAY with amountIn=0)
      if (routePath === "FLASH_STEPS") {
        const s0 = encodedSteps[0];
        const bindsLiveBorrow =
          (s0.amountIn === 0n && s0.patchOffset >= 4n) ||
          (s0.mode === MODE_PAY && s0.amountIn === 0n);
        if (!bindsLiveBorrow) {
          add("FIRST_STEP_UNBOUND_TO_BORROW");
        }
      }

      // Flat settlement token parity & step-to-step token continuity
      const firstTokenStep = encodedSteps.find((s) => s.tokenIn !== ZERO_ADDRESS) ?? null;
      const lastTokenStep = [...encodedSteps].reverse().find((s) => s.tokenOut !== ZERO_ADDRESS) ?? null;

      if (routePath === "FLASH_STEPS" && loanToken !== null) {
        if (!firstTokenStep || firstTokenStep.tokenIn !== loanToken) {
          add("STEP_INPUT_LOAN_TOKEN_MISMATCH");
        }
      } else if (routePath === "BATCH_STEPS" && profitToken !== null) {
        if (!firstTokenStep || firstTokenStep.tokenIn !== profitToken) {
          add("BATCH_START_END_TOKEN_MISMATCH");
        }
      }

      if (profitToken !== null) {
        if (!lastTokenStep || lastTokenStep.tokenOut !== profitToken) {
          add("SETTLEMENT_FINAL_TOKEN_MISMATCH");
        }
      }

      // Check step-to-step token continuity across consecutive token-moving steps
      let prevOut = null;
      for (const s of encodedSteps) {
        if (prevOut !== null && s.tokenIn !== ZERO_ADDRESS && s.tokenIn !== prevOut) {
          add("STEP_TOKEN_CHAIN_BROKEN");
          break;
        }
        if (s.tokenOut !== ZERO_ADDRESS) {
          prevOut = s.tokenOut;
        }
      }
    }
  }

  return {
    ok: reasons.length === 0,
    schema: SCHEMA,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    path: routePath || null,
    chainId: Number.isSafeInteger(chainId) && chainId > 0 ? chainId : null,
    executor: normExecutor,
    borrowBinding,
    profitToken,
    loanToken,
    minProfit,
    stepCount: Array.isArray(rawSteps) ? rawSteps.length : 0,
    stepSelectors,
    reasons,
    reason: reasons.length === 0 ? "OK" : reasons[0],
  };
}

/**
 * Lint a V3 route with `lintOracleRebaseV3Route` BEFORE binding it via `bindV3Route`.
 * Supports both `FROM_PLAN` (`flashUsdMicro * route.flashUsdMicroToRaw`) and `FROM_BORROW` (`borrowAmount`).
 * Throws `OracleEvidenceError` with the coded lint reason on any unsafe or malformed route.
 */
export function bindLintedOracleRebaseV3Route(
  route,
  {
    executor,
    borrowAmount = null,
    flashUsdMicro = null,
    nativeUsdMicro = null,
    allowedSelectors = APPROVED_ORACLE_REBASE_SELECTORS,
    allowedTargets = null,
    allowRawSteps = false,
    requireBorrowBinding = true,
  } = {},
) {
  const lint = lintOracleRebaseV3Route(route, {
    executor,
    allowedSelectors,
    allowedTargets,
    allowRawSteps,
    requireBorrowBinding,
  });
  if (!lint.ok) {
    fail(lint.reason, `KEEPERS-B-7 route lint refused: ${lint.reasons.join(",")}`);
  }

  let resolvedBorrowAmount = null;
  let routeForBind = route;
  if (lint.path === "FLASH_STEPS") {
    if (lint.borrowBinding === "FROM_BORROW") {
      resolvedBorrowAmount = reqBigInt(borrowAmount, "borrowAmount", { min: 1n });
      // Adapt FROM_BORROW to bindV3Route's override slot cleanly without mutating caller's route
      routeForBind = { ...route, flash: { ...route.flash, amount: "FROM_PLAN" } };
    } else if (lint.borrowBinding === "FROM_PLAN") {
      if (borrowAmount !== null && borrowAmount !== undefined) {
        resolvedBorrowAmount = reqBigInt(borrowAmount, "borrowAmount", { min: 1n });
      } else {
        const usd = reqBigInt(flashUsdMicro, "flashUsdMicro", { min: 1n });
        const scale = parseStrictPositiveUint(route.flashUsdMicroToRaw);
        resolvedBorrowAmount = usd * scale;
      }
    }
  }

  const bound = bindV3Route(routeForBind, {
    executor: lint.executor,
    overrides: resolvedBorrowAmount !== null ? { amount: resolvedBorrowAmount } : {},
    nativeUsdMicro,
  });
  return {
    lint,
    borrowAmount: resolvedBorrowAmount,
    ...bound,
  };
}

// ---------------------------------------------------------------------------------------------------------------
// 3. KEEPERS-B-11 Exact L2 L1-Data-Fee Accounting & Multi-Lender Flashloan Sizer (`sizeOracleRebaseFlashloan`)
// ---------------------------------------------------------------------------------------------------------------

export function isKnownL1Chain(chainId) {
  return Number.isSafeInteger(chainId) && KNOWN_L1_CHAIN_IDS.has(chainId);
}

/** Fail-closed rollup classification: any valid chain outside `KNOWN_L1_CHAIN_IDS` requires L1 data-fee accounting. */
export function isL2RollupChain(chainId) {
  return Number.isSafeInteger(chainId) && chainId >= 1 && !KNOWN_L1_CHAIN_IDS.has(chainId);
}

/**
 * KEEPERS-B-11 exact gas accounting for `oracle_rebase_bot`:
 *   `baseGasWei      = gasUnits * baseFeePerGasWei`
 *   `fixedGasCostWei = baseGasWei + l1DataFeeWei`
 *   `totalTxCostWei  = baseGasWei + priorityBidWei + l1DataFeeWei`
 * Fails closed on EVERY chain outside `KNOWN_L1_CHAIN_IDS` when `requireL1FeeOnL2` is true and
 * `l1DataFeeWei` is omitted or `0n`.
 */
export function computeOracleRebaseGasAccounting({
  chainId = 1,
  gasUnits,
  baseFeePerGasWei,
  l1DataFeeWei = null,
  priorityBidWei = 0n,
  nativeUsdMicro = null,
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

  let baseGasUsdMicro = null;
  let l1DataFeeUsdMicro = null;
  let fixedGasCostUsdMicro = null;
  let totalTxCostUsdMicro = null;
  if (nativeUsdMicro !== null && nativeUsdMicro !== undefined) {
    const natUsd = reqBigInt(nativeUsdMicro, "nativeUsdMicro", { min: 1n });
    baseGasUsdMicro = ceilDiv(baseGasWei * natUsd, WAD);
    l1DataFeeUsdMicro = ceilDiv(l1Fee * natUsd, WAD);
    fixedGasCostUsdMicro = ceilDiv(fixedGasCostWei * natUsd, WAD);
    totalTxCostUsdMicro = ceilDiv(totalTxCostWei * natUsd, WAD);
  }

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
    baseGasUsdMicro,
    l1DataFeeUsdMicro,
    fixedGasCostUsdMicro,
    totalTxCostUsdMicro,
  };
}

/**
 * Apply exact KEEPERS-B-11 L2 execution + L1 data-fee accounting to an `oracle_rebase_bot` plan
 * (Pendle parity, matured-PT atomic redeem, LST rebase arb, or oracle-lag pre-stage on Arbitrum/Base/Optimism).
 * Rejects plans whose net profit after L1 data fee drops below `minNetProfitUsdMicro` (> 0).
 */
export function applyL2DataFeeToOracleRebasePlan(
  plan,
  {
    chainId,
    gasUnits,
    baseFeePerGasWei,
    l1DataFeeWei = null,
    priorityBidWei = 0n,
    nativeUsdMicro,
    minNetProfitUsdMicro = 1n,
    requireL1FeeOnL2 = true,
  } = {},
) {
  const p = reqPlainObj(plan, "plan");
  const minNetUsd = reqBigInt(minNetProfitUsdMicro, "minNetProfitUsdMicro", { min: 1n });
  const gas = computeOracleRebaseGasAccounting({
    chainId,
    gasUnits,
    baseFeePerGasWei,
    l1DataFeeWei,
    priorityBidWei,
    nativeUsdMicro: reqBigInt(nativeUsdMicro, "nativeUsdMicro", { min: 1n }),
    requireL1FeeOnL2,
  });

  const grossUsd = reqBigInt(p.grossProfitUsdMicro, "plan.grossProfitUsdMicro", { min: 0n });
  const priorNonGasCostsUsd =
    optBigInt(p.flashFeeUsdMicro, "plan.flashFeeUsdMicro", 0n) +
    optBigInt(p.dexCostUsdMicro, "plan.dexCostUsdMicro", 0n) +
    optBigInt(p.swapFeeUsdMicro, "plan.swapFeeUsdMicro", 0n) +
    optBigInt(p.vaultFeeUsdMicro, "plan.vaultFeeUsdMicro", 0n) +
    optBigInt(p.slippageCostUsdMicro, "plan.slippageCostUsdMicro", 0n);

  const execOnlyUsdMicro = ceilDiv((gas.baseGasWei + gas.priorityBidWei) * nativeUsdMicro, WAD);
  const netBeforeL1UsdMicro = grossUsd - priorNonGasCostsUsd - execOnlyUsdMicro;
  const netProfitUsdMicro = grossUsd - priorNonGasCostsUsd - gas.totalTxCostUsdMicro;

  let accepted = true;
  let reason = "OK";
  if (netProfitUsdMicro < minNetUsd) {
    accepted = false;
    reason = gas.l1DataFeeWei > 0n && netBeforeL1UsdMicro >= minNetUsd
      ? "L1_DATA_FEE_UNPROFITABLE"
      : "NET_PROFIT_BELOW_MIN";
  }

  return {
    schema: SCHEMA,
    accepted,
    reason,
    opportunityId: p.opportunityId ?? null,
    planKind: p.kind ?? null,
    chainId: gas.chainId,
    isL2Rollup: gas.isL2Rollup,
    grossProfitUsdMicro: grossUsd,
    nonGasCostsUsdMicro: priorNonGasCostsUsd,
    l2ExecBaseGasUsdMicro: gas.baseGasUsdMicro,
    l1DataFeeWei: gas.l1DataFeeWei,
    l1DataFeeUsdMicro: gas.l1DataFeeUsdMicro,
    totalGasCostWei: gas.totalTxCostWei,
    totalGasCostUsdMicro: gas.totalTxCostUsdMicro,
    netBeforeL1UsdMicro,
    netProfitUsdMicro,
    minNetProfitUsdMicro: minNetUsd,
  };
}

/**
 * Dynamic profit-share priority bid guaranteeing `netProfitWei - priorityBidWei >= minNetProfitWei > 0n`.
 */
export function computeOracleRebasePriorityBidWei({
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
  return {
    feasible: true,
    reason: "OK",
    priorityBidWei,
    priorityFeePerGasWei: priorityBidWei / units,
    totalTxCostWei: fixedGasCostWei + priorityBidWei,
    netProfitAfterBidWei: netProfitWei - priorityBidWei,
  };
}

export function computeFlashloanFee(amount, lenderId, feeBps) {
  reqBigInt(amount, "amount");
  reqBigInt(feeBps, "feeBps", { min: 0n, max: BPS });
  if (amount === 0n || feeBps === 0n) return 0n;
  if (lenderId === "AAVE_V3") {
    return (amount * feeBps + BPS / 2n) / BPS;
  }
  return ceilDiv(amount * feeBps, BPS);
}

function tokenProfitToWei(profitTokens, weiNumerator, weiDenominator) {
  if (typeof profitTokens !== "bigint") fail("INVALID_BIGINT", "profitTokens must be a BigInt");
  if (profitTokens >= 0n) return (profitTokens * weiNumerator) / weiDenominator;
  return -ceilDiv(-profitTokens * weiNumerator, weiDenominator);
}

function parseLenders(lenders) {
  if (!Array.isArray(lenders) || lenders.length === 0 || lenders.length > MAX_LENDERS) {
    fail("INVALID_LENDERS", `lenders must be an array of 1..${MAX_LENDERS} entries`);
  }
  const seen = new Set();
  return lenders.map((raw, order) => {
    const l = reqPlainObj(raw, `lenders[${order}]`);
    const id = reqNonEmptyStr(l.id ?? l.kind, `lenders[${order}].id`).toUpperCase();
    if (!Object.hasOwn(ORACLE_REBASE_FLASHLOAN_LENDER_FEES_BPS, id)) {
      fail("UNKNOWN_LENDER", `unsupported flashloan lender "${id}"`);
    }
    const providerKey = l.provider ? `${id}:${String(l.provider).toLowerCase()}` : id;
    if (seen.has(providerKey)) fail("DUPLICATE_LENDER", `duplicate flashloan lender "${providerKey}"`);
    seen.add(providerKey);
    const feeBps = optBigInt(l.feeBps, `${id}.feeBps`, ORACLE_REBASE_FLASHLOAN_LENDER_FEES_BPS[id], { min: 0n, max: BPS });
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

function isBetterCandidate(cand, incumbent) {
  if (!incumbent) return true;
  if (cand.netProfitWei !== incumbent.netProfitWei) return cand.netProfitWei > incumbent.netProfitWei;
  if (cand.lender.feeBps !== incumbent.lender.feeBps) return cand.lender.feeBps < incumbent.lender.feeBps;
  if (cand.lender.order !== incumbent.lender.order) return cand.lender.order < incumbent.lender.order;
  return cand.borrowAmount < incumbent.borrowAmount;
}

/**
 * Exact-BigInt concave quote builder for LST rebase / Pendle parity / matured-PT redeem arbs:
 *   damped = floor(floor(x * (10_000 + grossEdgeBps) / 10_000) * impactDepthRaw / (impactDepthRaw + x))
 *   out    = damped - ceil(damped * venueFeeBps / 10_000)
 * Strictly non-decreasing and concave across `[0, maxInput]`; returns `null` above `maxInput`.
 */
export function makeOracleRebaseArbQuote({
  grossEdgeBps,
  venueFeeBps = 0n,
  impactDepthRaw,
  maxInput = MAX_U256,
} = {}) {
  const edge = reqBigInt(grossEdgeBps, "grossEdgeBps", { min: 0n, max: BPS });
  const fee = reqBigInt(venueFeeBps, "venueFeeBps", { min: 0n, max: BPS });
  const depth = reqBigInt(impactDepthRaw, "impactDepthRaw", { min: 1n });
  const cap = reqBigInt(maxInput, "maxInput", { min: 1n });

  return (amount) => {
    reqBigInt(amount, "amount");
    if (amount === 0n) return 0n;
    if (amount > cap) return null;
    // Constant-product-style concave return: effectiveOut = amount * (BPS + edge - fee) / BPS, damped by depth / (depth + amount)
    const grossMult = BPS + edge;
    const afterEdge = (amount * grossMult) / BPS;
    const damped = (afterEdge * depth) / (depth + amount);
    const feeAmt = fee === 0n ? 0n : ceilDiv(damped * fee, BPS);
    return damped > feeAmt ? damped - feeAmt : 0n;
  };
}

/**
 * Global exact-BigInt multi-lender flashloan optimal sizer for `oracle_rebase_bot`
 * (Pendle parity, matured-PT atomic redeem, LST rebase arbs, and verified oracle-lag backruns).
 *
 * Evaluates ALL available lenders (`BALANCER`, `MORPHO`, `UNIV4`, `EULER`, `SKY_FLASH`, `AAVE_V3`)
 * across their exact capacities, subtracts flashloan fee + L2 execution gas + KEEPERS-B-11 `l1DataFeeWei`,
 * picks the strictly highest net-profit `(lender, borrowAmount)` (ties: lowest fee -> source order -> smallest borrow),
 * and computes the dynamic profit-share priority bid guaranteeing `netProfitWei - priorityBidWei >= minNetProfitWei > 0n`.
 */
export function sizeOracleRebaseFlashloan({
  lenders,
  quote,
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
  tokenUsdMicro = null,
  nativeUsdMicro = null,
  maxPriorityCapWei = DEFAULT_MAX_TX_COST_WEI,
  maxTxCostWei = DEFAULT_MAX_TX_COST_WEI,
  rollingBudgetWei = MAX_U256,
  bidShareBps = 5_000n,
  minNetProfitWei = 1n,
  workLimit = 4_096,
} = {}) {
  if (typeof quote !== "function") fail("MISSING_QUOTE", "quote(borrowAmount) function is required");
  const parsedLenders = parseLenders(lenders);
  const minB = reqBigInt(minBorrow, "minBorrow", { min: 1n });
  const maxB = reqBigInt(maxBorrow, "maxBorrow", { min: minB });
  const lotCount = reqBigInt(lots, "lots", { min: 4n, max: MAX_LOTS });
  const minNet = reqBigInt(minNetProfitWei, "minNetProfitWei", { min: 1n });
  const txCap = reqBigInt(maxTxCostWei, "maxTxCostWei");
  const budgetCap = reqBigInt(rollingBudgetWei, "rollingBudgetWei");
  const maxWork = reqSafeInt(workLimit, "workLimit", { min: 64, max: 100_000 });

  const gasBase = computeOracleRebaseGasAccounting({
    chainId,
    gasUnits,
    baseFeePerGasWei,
    l1DataFeeWei,
    priorityBidWei: 0n,
    nativeUsdMicro,
    requireL1FeeOnL2,
  });

  if (gasBase.fixedGasCostWei > minBig(txCap, budgetCap)) {
    return null;
  }

  let weiNum;
  let weiDen;
  if (weiNumerator !== null && weiDenominator !== null) {
    weiNum = reqBigInt(weiNumerator, "weiNumerator", { min: 1n });
    weiDen = reqBigInt(weiDenominator, "weiDenominator", { min: 1n });
  } else if (tokenDecimals !== null && tokenUsdMicro !== null && nativeUsdMicro !== null) {
    const dec = reqSafeInt(tokenDecimals, "tokenDecimals", { min: 0, max: 36 });
    weiNum = reqBigInt(tokenUsdMicro, "tokenUsdMicro", { min: 1n }) * WAD;
    weiDen = (10n ** BigInt(dec)) * reqBigInt(nativeUsdMicro, "nativeUsdMicro", { min: 1n });
  } else {
    fail(
      "MISSING_WEI_CONVERSION",
      "provide explicit (weiNumerator, weiDenominator) or (tokenDecimals, tokenUsdMicro, nativeUsdMicro)",
    );
  }

  const quoteCache = new Map();
  const receive = (amount) => {
    if (!quoteCache.has(amount)) {
      const raw = quote(amount);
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
      if (bestNetWei === null || netWei > bestNetWei || (netWei === bestNetWei && amount < bestAmount)) {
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

    probeIdx(0n);
    probeIdx(lastIdx);
    for (const kp of kinkPoints) {
      if (typeof kp === "bigint" && kp >= minB && kp <= cap) evalAmount(kp);
    }

    // Dyadic geometric probes down to minB + 1n so huge maxBorrow (e.g. 1e30) never misses small optima
    if ((lotSize === null || lotSize === undefined) && span > 0n) {
      const geoSet = new Set([minB, cap]);
      for (let delta = span; delta > 0n; delta >>= 1n) {
        geoSet.add(minB + delta);
      }
      geoSet.add(minB + 1n);
      for (const kp of kinkPoints) {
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

      const intervals = [[0n, lastIdx]];
      let budget = maxWork;
      while (intervals.length > 0 && budget-- > 0) {
        const [left, right] = intervals.pop();
        const rightOut = receive(amountAt(right));
        if (rightOut === null) continue;
        const upperNetWei = tokenProfitToWei(rightOut - repayment(amountAt(left)), weiNum, weiDen) - gasBase.fixedGasCostWei;
        if (upperNetWei < minNet) continue;
        if (bestNetWei !== null && (upperNetWei < bestNetWei || (upperNetWei === bestNetWei && amountAt(left) >= bestAmount))) {
          continue;
        }
        const mid = (left + right) / 2n;
        probeIdx(mid);
        if (mid < right) intervals.push([mid + 1n, right]);
        if (left < mid) intervals.push([left, mid - 1n]);
      }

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

    const bid = computeOracleRebasePriorityBidWei({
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

    if (isBetterCandidate(candidate, winner)) {
      winner = candidate;
    }
  }

  if (!winner) return null;
  return { ...winner, evaluatedLenders };
}
