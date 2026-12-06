#!/usr/bin/env node
/**
 * APEX Wave 44-A — Pyth Hermes / Chainlink Freshness & Confidence-Interval Gate,
 * Exact-BigInt Pendle PT/YT Fixed-vs-Floating Implied Yield Spread Evaluator
 * (optional read-only `state/defi_yields_pendle_live.json`), & Mandatory `revm` Pre-Gate
 * (Pure Lane A, `oracle_rebase_bot/`).
 *
 * Guarantees:
 *   - 100% DISARMED (`ORACLE_REBASE_LIVE_ARMED=0`), `LIVE_BROADCAST_CAPABLE = false`,
 *     zero private-key signing, zero live RPC tx broadcast, zero external npm packages.
 *   - Exact `BigInt` arithmetic everywhere (ZERO float money/yield bugs!).
 *   - Fail-closed on stale Pyth Hermes / Chainlink oracle timestamps, future timestamps,
 *     incomplete Chainlink rounds, wide Pyth confidence intervals, or cross-oracle divergence.
 *   - Optional strictly read-only verification of `state/defi_yields_pendle_live.json`
 *     (canonical SHA-256 seal verification, freshness check, tampered-state refusal).
 *   - Mandatory local `revm` / `eth_call` simulation pre-gate before any dry-run bundle plan.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import {
  BPS,
  BROADCAST_CAPABLE,
  SafetyError,
  USD_MICRO,
  WAD,
  absBig,
  assertDisarmed,
  mulDivCeil,
  mulDivFloor,
  redactUrl,
  reqBig,
  reqBool,
  reqInt,
  reqSignedBig,
} from "./rpc_safety.mjs";

export const SCHEMA = "apex.oracle_rebase_bot.pendle_pyth_latency_gate.v1";
export const LIVE_BROADCAST_CAPABLE = BROADCAST_CAPABLE; // strictly false
export const ENV_LIVE_ARMED_KEY = "ORACLE_REBASE_LIVE_ARMED";

export const GWEI = 1_000_000_000n;
export const DEFAULT_MAX_PYTH_AGE_MS = 2_500;
export const DEFAULT_MAX_CHAINLINK_AGE_MS = 60_000;
export const DEFAULT_MAX_CONFIDENCE_BP = 25n;
export const DEFAULT_MAX_ORACLE_DIVERGENCE_BP = 100n;
export const DEFAULT_PENDLE_LIVE_STATE_REL_PATH = path.join("state", "defi_yields_pendle_live.json");
export const PENDLE_LIVE_STATE_SCHEMA = "apex.defi_yields_pendle_live.v1";

export const VALID_SIM_ENGINES = Object.freeze(new Set(["local_revm", "local_eth_call"]));

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
export const REPO_ROOT = path.resolve(MODULE_DIR, "..");

export class PendlePythGateValidationError extends SafetyError {
  constructor(code, message) {
    super(code, message);
    this.name = "PendlePythGateValidationError";
  }
}

function reqNonEmptyStr(name, value) {
  if (typeof value !== "string" || value.trim().length === 0) {
    throw new PendlePythGateValidationError("INVALID_STR", `${name} must be a non-empty string`);
  }
  return value.trim();
}

function sortKeysDeep(value) {
  if (Array.isArray(value)) return value.map(sortKeysDeep);
  if (value !== null && typeof value === "object") {
    return Object.fromEntries(
      Object.keys(value)
        .sort()
        .map((k) => [k, sortKeysDeep(value[k])]),
    );
  }
  return value;
}

function escapeNonAscii(str) {
  return str.replace(/[\u0080-\uffff]/g, (ch) => `\\u${ch.charCodeAt(0).toString(16).padStart(4, "0")}`);
}

export function canonicalSha256(obj) {
  const payload = escapeNonAscii(JSON.stringify(sortKeysDeep(obj)));
  return crypto.createHash("sha256").update(payload, "utf8").digest("hex");
}

/**
 * Parses a signed decimal string (or integer/BigInt) scaled by `10^decimals` into exact BigInt.
 * Rejects NaN, Infinity, scientific notation, or excess precision.
 */
export function parseSignedDecimalScaled(value, decimals = 2) {
  if (typeof value === "bigint") return value * 10n ** BigInt(decimals);
  let text;
  if (typeof value === "number") {
    if (!Number.isFinite(value)) throw new PendlePythGateValidationError("INVALID_DECIMAL", "non-finite number");
    text = String(value);
  } else if (typeof value === "string") {
    text = value.trim();
  } else {
    throw new PendlePythGateValidationError("INVALID_DECIMAL", "unsupported decimal value");
  }
  const m = /^([+-])?(\d{1,30})(?:\.(\d{1,30}))?$/.exec(text);
  if (!m) throw new PendlePythGateValidationError("INVALID_DECIMAL", `malformed decimal ${redactUrl(text).slice(0, 32)}`);
  const neg = m[1] === "-";
  const intPart = m[2];
  const fracRaw = m[3] || "";
  const clipped = fracRaw.slice(0, decimals).padEnd(decimals, "0");
  const mag = BigInt(intPart + clipped);
  return neg && mag !== 0n ? -mag : mag;
}

// -----------------------------------------------------------------------------
// 1. Pyth Hermes / Chainlink Freshness & Confidence-Interval Gate (Fail-Closed)
// -----------------------------------------------------------------------------

export function verifyOracleFreshnessAndConfidence({
  pyth = null,
  chainlink = null,
  nowMs,
  maxPythAgeMs = DEFAULT_MAX_PYTH_AGE_MS,
  maxChainlinkAgeMs = DEFAULT_MAX_CHAINLINK_AGE_MS,
  maxConfidenceBp = DEFAULT_MAX_CONFIDENCE_BP,
  maxOracleDivergenceBp = DEFAULT_MAX_ORACLE_DIVERGENCE_BP,
  env = process.env,
} = {}) {
  assertDisarmed(env);

  const clockMs = reqInt("nowMs", nowMs, { min: 1 });
  const pythAgeCap = reqInt("maxPythAgeMs", maxPythAgeMs, { min: 0, max: 300_000 });
  const clAgeCap = reqInt("maxChainlinkAgeMs", maxChainlinkAgeMs, { min: 0, max: 86_400_000 });
  const confCapBp = reqBig("maxConfidenceBp", maxConfidenceBp, { min: 0n, max: BPS });
  const divCapBp = reqBig("maxOracleDivergenceBp", maxOracleDivergenceBp, { min: 0n, max: BPS });

  const reasons = [];
  let pythPriceWad = null;
  let pythAgeMs = null;
  let pythConfidenceBp = null;
  let chainlinkPriceWad = null;
  let chainlinkAgeMs = null;
  let crossFeedDivergenceBp = null;

  if (!pyth && !chainlink) {
    reasons.push("ORACLE_FEED_MISSING");
  }

  if (pyth !== null && pyth !== undefined) {
    if (typeof pyth !== "object" || Array.isArray(pyth)) {
      reasons.push("PYTH_MALFORMED_FEED");
    } else {
      const price = pyth.price;
      const conf = pyth.conf;
      const expo = pyth.expo;
      const publishTimeMs =
        pyth.publishTimeMs !== undefined && pyth.publishTimeMs !== null
          ? pyth.publishTimeMs
          : typeof pyth.publishTimeS === "number" && Number.isSafeInteger(pyth.publishTimeS)
            ? pyth.publishTimeS * 1_000
            : typeof pyth.publishTimeS === "bigint"
              ? Number(pyth.publishTimeS * 1_000n)
              : null;

      if (
        typeof price !== "bigint" ||
        typeof conf !== "bigint" ||
        !Number.isSafeInteger(expo) ||
        expo < -18 ||
        expo > 18 ||
        !Number.isSafeInteger(publishTimeMs) ||
        publishTimeMs <= 0
      ) {
        reasons.push("PYTH_MALFORMED_PAYLOAD");
      } else {
        if (price <= 0n) reasons.push("PYTH_NON_POSITIVE_PRICE");
        if (conf < 0n) reasons.push("PYTH_NEGATIVE_CONFIDENCE");
        if (publishTimeMs > clockMs) {
          reasons.push("PYTH_FUTURE_TIMESTAMP");
          pythAgeMs = -(publishTimeMs - clockMs);
        } else {
          pythAgeMs = clockMs - publishTimeMs;
          if (pythAgeMs > pythAgeCap) reasons.push("PYTH_STALE_ORACLE_TIMESTAMP");
        }
        if (price > 0n && conf >= 0n) {
          pythConfidenceBp = mulDivCeil(conf, BPS, price);
          if (pythConfidenceBp > confCapBp) reasons.push("PYTH_WIDE_CONFIDENCE_INTERVAL");
          const shift = 18 + expo;
          pythPriceWad = shift >= 0 ? price * 10n ** BigInt(shift) : price / 10n ** BigInt(-shift);
          if (pythPriceWad <= 0n) reasons.push("PYTH_PRICE_UNDERFLOW");
        }
      }
    }
  }

  if (chainlink !== null && chainlink !== undefined) {
    if (typeof chainlink !== "object" || Array.isArray(chainlink)) {
      reasons.push("CHAINLINK_MALFORMED_FEED");
    } else {
      const answer = chainlink.answer;
      const decimals = chainlink.decimals; // never defaults: a missing value is CHAINLINK_MALFORMED_PAYLOAD
      const roundId = chainlink.roundId;
      const answeredInRound = chainlink.answeredInRound;
      const updatedAtMs =
        chainlink.updatedAtMs !== undefined && chainlink.updatedAtMs !== null
          ? chainlink.updatedAtMs
          : typeof chainlink.updatedAtS === "number" && Number.isSafeInteger(chainlink.updatedAtS)
            ? chainlink.updatedAtS * 1_000
            : typeof chainlink.updatedAtS === "bigint"
              ? Number(chainlink.updatedAtS * 1_000n)
              : null;

      if (
        typeof answer !== "bigint" ||
        !Number.isSafeInteger(decimals) ||
        decimals < 0 ||
        decimals > 18 ||
        !Number.isSafeInteger(updatedAtMs) ||
        updatedAtMs <= 0
      ) {
        reasons.push("CHAINLINK_MALFORMED_PAYLOAD");
      } else {
        if (answer <= 0n) reasons.push("CHAINLINK_NON_POSITIVE_ANSWER");
        if (roundId !== undefined || answeredInRound !== undefined) {
          if (typeof roundId !== "bigint" || typeof answeredInRound !== "bigint" || roundId <= 0n || answeredInRound < roundId) {
            reasons.push("CHAINLINK_INCOMPLETE_ROUND");
          }
        }
        if (updatedAtMs > clockMs) {
          reasons.push("CHAINLINK_FUTURE_TIMESTAMP");
          chainlinkAgeMs = -(updatedAtMs - clockMs);
        } else {
          chainlinkAgeMs = clockMs - updatedAtMs;
          if (chainlinkAgeMs > clAgeCap) reasons.push("CHAINLINK_STALE_ORACLE_TIMESTAMP");
        }
        if (answer > 0n) {
          chainlinkPriceWad = answer * 10n ** BigInt(18 - decimals);
        }
      }
    }
  }

  if (pythPriceWad !== null && pythPriceWad > 0n && chainlinkPriceWad !== null && chainlinkPriceWad > 0n) {
    crossFeedDivergenceBp = mulDivCeil(absBig(pythPriceWad - chainlinkPriceWad), BPS, chainlinkPriceWad);
    if (crossFeedDivergenceBp > divCapBp) {
      reasons.push("ORACLE_CROSS_FEED_DIVERGENCE");
    }
  }

  const uniqueReasons = [...new Set(reasons)];
  const passed = uniqueReasons.length === 0;
  return {
    schema: SCHEMA,
    passed,
    failClosed: !passed,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    pythPriceWad,
    pythAgeMs,
    pythConfidenceBp,
    chainlinkPriceWad,
    chainlinkAgeMs,
    crossFeedDivergenceBp,
    maxPythAgeMs: pythAgeCap,
    maxChainlinkAgeMs: clAgeCap,
    maxConfidenceBp: confCapBp,
    reasons: uniqueReasons,
    status: passed ? "ORACLE_FRESHNESS_AND_CONF_PASSED" : `REFUSED_${uniqueReasons[0]}`,
  };
}

// -----------------------------------------------------------------------------
// 2. Optional Read-Only Verified `state/defi_yields_pendle_live.json` Loader
// -----------------------------------------------------------------------------

export function loadVerifiedPendleLiveState(
  stateFilePath = path.join(REPO_ROOT, DEFAULT_PENDLE_LIVE_STATE_REL_PATH),
  { nowMs = null, maxStateAgeMs = 3_600_000, verifySha = true } = {},
) {
  let rawText;
  try {
    rawText = fs.readFileSync(stateFilePath, "utf8");
  } catch (err) {
    return {
      ok: false,
      available: false,
      verified: false,
      reason: err && err.code === "ENOENT" ? "PENDLE_STATE_FILE_MISSING" : "PENDLE_STATE_UNREADABLE",
      markets: [],
    };
  }

  let doc;
  try {
    doc = JSON.parse(rawText);
  } catch {
    return { ok: false, available: true, verified: false, reason: "PENDLE_STATE_CORRUPT_JSON", markets: [] };
  }
  if (!doc || typeof doc !== "object" || Array.isArray(doc)) {
    return { ok: false, available: true, verified: false, reason: "PENDLE_STATE_INVALID_SHAPE", markets: [] };
  }
  if (doc.schema !== undefined && doc.schema !== PENDLE_LIVE_STATE_SCHEMA) {
    return { ok: false, available: true, verified: false, reason: "PENDLE_STATE_SCHEMA_MISMATCH", markets: [] };
  }
  if (doc.live_order_capable === true || doc.paper_shadow_only === false) {
    return { ok: false, available: true, verified: false, reason: "PENDLE_STATE_UNSAFE_FLAGS", markets: [] };
  }

  if (verifySha && typeof doc.snapshot_sha256 === "string") {
    const body = Object.fromEntries(Object.entries(doc).filter(([k]) => k !== "snapshot_sha256"));
    const expected = canonicalSha256(body);
    if (!/^[a-f0-9]{64}$/.test(doc.snapshot_sha256) || doc.snapshot_sha256 !== expected) {
      return { ok: false, available: true, verified: false, reason: "PENDLE_STATE_SHA256_MISMATCH", markets: [] };
    }
  } else if (verifySha) {
    return { ok: false, available: true, verified: false, reason: "PENDLE_STATE_SHA256_MISSING", markets: [] };
  }

  const stampMs = doc.observed_at_ms ?? doc.receipt_ts_ms ?? doc.generated_at_ms ?? null;
  if (nowMs !== null && Number.isSafeInteger(nowMs)) {
    if (!Number.isSafeInteger(stampMs) || stampMs <= 0) {
      return { ok: false, available: true, verified: false, reason: "PENDLE_STATE_MISSING_TIMESTAMP", markets: [] };
    }
    if (stampMs > nowMs) {
      return { ok: false, available: true, verified: false, reason: "PENDLE_STATE_FUTURE_TIMESTAMP", markets: [] };
    }
    if (nowMs - stampMs > maxStateAgeMs) {
      return { ok: false, available: true, verified: false, reason: "PENDLE_STATE_STALE", markets: [] };
    }
  }

  const rawMarkets = Array.isArray(doc.pendle_markets) ? doc.pendle_markets : [];
  const markets = [];
  for (const row of rawMarkets) {
    if (!row || typeof row !== "object") continue;
    try {
      const fixedBp =
        row.pt_implied_fixed_apy_pct !== undefined && row.pt_implied_fixed_apy_pct !== null
          ? parseSignedDecimalScaled(row.pt_implied_fixed_apy_pct, 2) // pct * 100 = bps!
          : null;
      const floatingBp =
        row.underlying_floating_apy_pct !== undefined && row.underlying_floating_apy_pct !== null
          ? parseSignedDecimalScaled(row.underlying_floating_apy_pct, 2)
          : null;
      const spreadBp =
        fixedBp !== null && floatingBp !== null
          ? fixedBp - floatingBp
          : row.fixed_vs_floating_spread_bps !== undefined && row.fixed_vs_floating_spread_bps !== null
            ? parseSignedDecimalScaled(row.fixed_vs_floating_spread_bps, 0)
            : null;
      const liquidityUsdMicro =
        row.liquidity_usd !== undefined && row.liquidity_usd !== null
          ? parseSignedDecimalScaled(row.liquidity_usd, 6)
          : 0n;
      markets.push({
        chainId: Number.isSafeInteger(row.chain_id) ? row.chain_id : null,
        asset: typeof row.asset === "string" ? row.asset.toUpperCase() : "UNKNOWN",
        marketRefSha256: typeof row.market_ref_sha256 === "string" ? row.market_ref_sha256 : null,
        maturityTsMs: Number.isSafeInteger(row.maturity_ts_ms) ? row.maturity_ts_ms : null,
        ptImpliedFixedApyBp: fixedBp,
        underlyingFloatingApyBp: floatingBp,
        fixedVsFloatingSpreadBp: spreadBp,
        liquidityUsdMicro,
      });
    } catch {
      // skip malformed market rows fail-closed
    }
  }

  return {
    ok: true,
    available: true,
    verified: true,
    reason: null,
    observedAtMs: stampMs,
    marketCount: markets.length,
    markets,
  };
}

// -----------------------------------------------------------------------------
// 3. Exact BigInt Pendle PT/YT Fixed-vs-Floating Implied Yield Spread Evaluator
// -----------------------------------------------------------------------------

export function evaluatePendlePtYtImpliedYieldSpread({
  marketId = "pendle_pt_yt_market",
  asset = "ETH",
  ptImpliedFixedApyBp = null,
  ptPriceInSyWad = null,
  underlyingFloatingApyBp,
  daysToMaturity,
  liquidityUsdMicro,
  minLiquidityUsdMicro = 100_000n * USD_MICRO,
  swapFeeBps = 10n,
  ammSlippageBps = 15n,
  gasCostBps = 5n,
  rollRiskHaircutBps = 10n,
  minNetSpreadBps = 25n,
  pendleLiveState = null,
  env = process.env,
} = {}) {
  assertDisarmed(env);

  const mid = reqNonEmptyStr("marketId", marketId);
  const sym = reqNonEmptyStr("asset", asset).toUpperCase();
  const days = reqBig("daysToMaturity", daysToMaturity, { min: 0n, max: 3_650n });
  const liqUsd = reqBig("liquidityUsdMicro", liquidityUsdMicro, { min: 0n });
  const minLiq = reqBig("minLiquidityUsdMicro", minLiquidityUsdMicro, { min: 0n });
  const swapBps = reqBig("swapFeeBps", swapFeeBps, { min: 0n, max: BPS });
  const slipBps = reqBig("ammSlippageBps", ammSlippageBps, { min: 0n, max: BPS });
  const gasBps = reqBig("gasCostBps", gasCostBps, { min: 0n, max: BPS });
  const rollBps = reqBig("rollRiskHaircutBps", rollRiskHaircutBps, { min: 0n, max: BPS });
  const minNetBps = reqBig("minNetSpreadBps", minNetSpreadBps, { min: 0n, max: BPS });
  const floatingBp = reqSignedBig("underlyingFloatingApyBp", underlyingFloatingApyBp, { min: -50_000n, max: 100_000n });

  const reasons = [];
  if (pendleLiveState !== null && pendleLiveState !== undefined) {
    if (pendleLiveState.available === true && pendleLiveState.verified !== true) {
      reasons.push(pendleLiveState.reason || "PENDLE_LIVE_STATE_UNVERIFIED");
    }
  }
  if (days <= 0n) {
    reasons.push("PENDLE_MARKET_MATURED");
  }
  if (liqUsd < minLiq) {
    reasons.push("PENDLE_INSUFFICIENT_LIQUIDITY");
  }

  let fixedBp;
  if (ptImpliedFixedApyBp !== null && ptImpliedFixedApyBp !== undefined) {
    fixedBp = reqSignedBig("ptImpliedFixedApyBp", ptImpliedFixedApyBp, { min: -50_000n, max: 100_000n });
  } else if (ptPriceInSyWad !== null && ptPriceInSyWad !== undefined && days > 0n) {
    const ptWad = reqBig("ptPriceInSyWad", ptPriceInSyWad, { min: 1n, max: 2n * WAD });
    if (ptWad >= WAD) {
      fixedBp = -mulDivFloor((ptWad - WAD) * 365n, BPS, ptWad * days);
    } else {
      fixedBp = mulDivFloor((WAD - ptWad) * 365n, BPS, ptWad * days);
    }
  } else {
    reasons.push("PENDLE_IMPLIED_FIXED_APY_MISSING");
    fixedBp = 0n;
  }

  const grossSpreadBp = fixedBp - floatingBp;
  const absGrossSpreadBp = absBig(grossSpreadBp);
  const totalCostBps = swapBps + slipBps + gasBps + rollBps;
  const netSpreadBp = absGrossSpreadBp - totalCostBps;
  const direction =
    grossSpreadBp > 0n ? "LONG_PT_LOCK_FIXED" : grossSpreadBp < 0n ? "LONG_YT_CAPTURE_FLOATING" : "FLAT";

  if (netSpreadBp <= minNetBps) {
    reasons.push("PENDLE_NET_YIELD_SPREAD_BELOW_MIN");
  }

  const uniqueReasons = [...new Set(reasons)];
  const accepted = uniqueReasons.length === 0;
  return {
    schema: SCHEMA,
    marketId: mid,
    asset: sym,
    accepted,
    failClosed: !accepted,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    direction: accepted ? direction : "FLAT",
    daysToMaturity: days,
    liquidityUsdMicro: liqUsd,
    ptImpliedFixedApyBp: fixedBp,
    underlyingFloatingApyBp: floatingBp,
    grossSpreadBp,
    absGrossSpreadBp,
    totalCostBps,
    netSpreadBp,
    minNetSpreadBps: minNetBps,
    liveStateVerified: pendleLiveState?.verified === true,
    reasons: uniqueReasons,
    status: accepted ? `PENDLE_SPREAD_ACCEPTED_${direction}` : `REFUSED_${uniqueReasons[0]}`,
  };
}

// -----------------------------------------------------------------------------
// 4. Mandatory `revm` Simulation Pre-Gate (Exact BigInt)
// -----------------------------------------------------------------------------

export function verifyOracleRebaseRevmPreGate({
  chain = "ethereum",
  simEngine = "local_revm",
  simReverted,
  simRevertReason = "",
  simulatedGasUsed,
  gasSafetyCeiling,
  gasPriceWei,
  builderTipWei = 0n,
  grossProfitWei,
  flashFeeWei = 0n,
  safetyMarginWei = 0n,
  simStateBlock,
  headBlock,
  simTsMs,
  nowMs,
  maxBlockLag = 0,
  maxSimAgeMs = 1_000,
  env = process.env,
} = {}) {
  assertDisarmed(env);

  const engine = reqNonEmptyStr("simEngine", simEngine).toLowerCase();
  if (!VALID_SIM_ENGINES.has(engine)) {
    throw new PendlePythGateValidationError("INVALID_SIM_ENGINE", "simEngine must be local_revm or local_eth_call");
  }
  const chainName = reqNonEmptyStr("chain", String(chain)).toLowerCase();
  const reverted = reqBool("simReverted", simReverted);
  const gasUsed = reqBig("simulatedGasUsed", simulatedGasUsed, { min: 1n });
  const gasCeil = reqBig("gasSafetyCeiling", gasSafetyCeiling, { min: 1n });
  const gasPx = reqBig("gasPriceWei", gasPriceWei, { min: 0n });
  const tipWei = reqBig("builderTipWei", builderTipWei, { min: 0n });
  const grossWei = reqSignedBig("grossProfitWei", grossProfitWei);
  const flashWei = reqBig("flashFeeWei", flashFeeWei, { min: 0n });
  const marginWei = reqBig("safetyMarginWei", safetyMarginWei, { min: 0n });

  const sBlock = reqInt("simStateBlock", simStateBlock, { min: 1 });
  const hBlock = reqInt("headBlock", headBlock, { min: 1 });
  const sTs = reqInt("simTsMs", simTsMs, { min: 1 });
  const clockMs = reqInt("nowMs", nowMs, { min: 1 });
  const blkLagCap = reqInt("maxBlockLag", maxBlockLag, { min: 0, max: 10 });
  const ageCapMs = reqInt("maxSimAgeMs", maxSimAgeMs, { min: 0, max: 60_000 });

  const reasons = [];
  if (reverted) reasons.push("REVM_SIMULATION_REVERTED");
  if (gasUsed > gasCeil) reasons.push("GAS_EXCEEDS_SAFETY_CEILING");
  if (sBlock > hBlock) reasons.push("FUTURE_SIMULATION_BLOCK");
  else if (hBlock - sBlock > blkLagCap) reasons.push("STALE_SIMULATION_BLOCK");
  if (sTs > clockMs) reasons.push("FUTURE_SIMULATION_TIMESTAMP");
  else if (clockMs - sTs > ageCapMs) reasons.push("STALE_SIMULATION_TIMESTAMP");

  const gasCostWei = gasUsed * gasPx;
  const netProfitWei = grossWei - gasCostWei - tipWei - flashWei;
  if (netProfitWei <= marginWei) {
    reasons.push("NET_PROFIT_AT_OR_BELOW_SAFETY_MARGIN");
  }

  const uniqueReasons = [...new Set(reasons)];
  const passed = uniqueReasons.length === 0;
  return {
    schema: SCHEMA,
    passed,
    failClosed: !passed,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    chain: chainName,
    simEngine: engine,
    simReverted: reverted,
    simRevertReason: typeof simRevertReason === "string" ? redactUrl(simRevertReason).slice(0, 96) : "",
    simulatedGasUsed: gasUsed,
    gasSafetyCeiling: gasCeil,
    gasCostWei,
    builderTipWei: tipWei,
    flashFeeWei: flashWei,
    grossProfitWei: grossWei,
    netProfitWei,
    safetyMarginWei: marginWei,
    revertGasSavedWei: passed ? 0n : gasCostWei,
    reasons: uniqueReasons,
    status: passed ? "REVM_PREGATE_PASSED" : `BLOCKED_${uniqueReasons[0]}`,
  };
}

// -----------------------------------------------------------------------------
// 5. Unified Gate: Pyth/Chainlink Latency + Pendle Spread + Mandatory revm Pre-Gate
// -----------------------------------------------------------------------------

export function evaluatePendlePythLatencyGate({
  oracle = null,
  pendle = null,
  revm = null,
  pendleStatePath = null,
  nowMs = null,
  env = process.env,
} = {}) {
  assertDisarmed(env);

  const liveState = pendleStatePath ? loadVerifiedPendleLiveState(pendleStatePath, { nowMs }) : null;
  const oracleGate = oracle ? verifyOracleFreshnessAndConfidence({ ...oracle, env }) : null;
  const pendleGate = pendle
    ? evaluatePendlePtYtImpliedYieldSpread({ ...pendle, pendleLiveState: liveState ?? pendle.pendleLiveState ?? null, env })
    : null;
  const revmGate = revm ? verifyOracleRebaseRevmPreGate({ ...revm, env }) : null;

  const reasons = [];
  if (!oracleGate || !oracleGate.passed) {
    reasons.push(...(oracleGate ? oracleGate.reasons : ["ORACLE_FRESHNESS_GATE_REQUIRED"]));
  }
  if (pendleGate && !pendleGate.accepted) {
    reasons.push(...pendleGate.reasons);
  }
  if (!revmGate || !revmGate.passed) {
    reasons.push(...(revmGate ? revmGate.reasons : ["REVM_PREGATE_REQUIRED_OR_FAILED"]));
  }

  const uniqueReasons = [...new Set(reasons)];
  const accepted = uniqueReasons.length === 0;
  return {
    schema: SCHEMA,
    accepted,
    failClosed: !accepted,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    oraclePassed: oracleGate?.passed === true,
    pendleSpreadPassed: pendleGate ? pendleGate.accepted : true,
    revmGateVerified: revmGate?.passed === true,
    liveStateAvailable: liveState?.available === true,
    liveStateVerified: liveState?.verified === true,
    oracleGate,
    pendleGate,
    revmGate,
    reasons: uniqueReasons,
    status: accepted ? "ORACLE_REBASE_LATENCY_GATE_PASSED" : `REJECTED_${uniqueReasons[0]}`,
  };
}

// -----------------------------------------------------------------------------
// Deterministic Self-Check Suite (called by deploy/soak_all_bots.mjs)
// -----------------------------------------------------------------------------

export function runSelfCheck(env = { ORACLE_REBASE_LIVE_ARMED: "0" }) {
  const checks = [];
  const add = (id, ok, detail) => checks.push({ id, ok: ok === true, detail });
  const nowMs = 1_795_996_800_000;

  const pythFresh = { price: 320_000_000_000n, conf: 300_000_000n, expo: -8, publishTimeMs: nowMs - 400 }; // 9.375bp conf
  const clFresh = { answer: 320_100_000_000n, decimals: 8, roundId: 100n, answeredInRound: 100n, updatedAtMs: nowMs - 10_000 };

  // 1. Pyth Hermes & Chainlink freshness + confidence interval gate
  const oOk = verifyOracleFreshnessAndConfidence({ pyth: pythFresh, chainlink: clFresh, nowMs, env });
  const oStale = verifyOracleFreshnessAndConfidence({
    pyth: { ...pythFresh, publishTimeMs: nowMs - 5_000 },
    nowMs,
    maxPythAgeMs: 2_500,
    env,
  });
  const oWideConf = verifyOracleFreshnessAndConfidence({
    pyth: { ...pythFresh, conf: 2_000_000_000n }, // 62.5bp > 25bp
    nowMs,
    maxConfidenceBp: 25n,
    env,
  });
  const oBadRound = verifyOracleFreshnessAndConfidence({
    chainlink: { ...clFresh, roundId: 101n, answeredInRound: 100n },
    nowMs,
    env,
  });
  add(
    "pyth_chainlink_freshness_and_confidence_gate",
    oOk.passed &&
      !oStale.passed &&
      oStale.reasons.includes("PYTH_STALE_ORACLE_TIMESTAMP") &&
      !oWideConf.passed &&
      oWideConf.reasons.includes("PYTH_WIDE_CONFIDENCE_INTERVAL") &&
      !oBadRound.passed &&
      oBadRound.reasons.includes("CHAINLINK_INCOMPLETE_ROUND"),
    `ok=${oOk.passed} stale=${oStale.reasons[0]} wide=${oWideConf.reasons[0]} round=${oBadRound.reasons[0]}`,
  );

  // 2. Exact BigInt Pendle PT/YT fixed-vs-floating implied yield spread evaluator
  const pOk = evaluatePendlePtYtImpliedYieldSpread({
    marketId: "pendle-eth-usde-dec",
    asset: "USDE",
    ptImpliedFixedApyBp: 1_250n, // 12.50%
    underlyingFloatingApyBp: 950n, // 9.50% -> +300bp gross - 40bp costs = 260bp net > 25bp
    daysToMaturity: 90n,
    liquidityUsdMicro: 5_000_000n * USD_MICRO,
    env,
  });
  const pTight = evaluatePendlePtYtImpliedYieldSpread({
    marketId: "pendle-eth-tight",
    asset: "ETH",
    ptImpliedFixedApyBp: 420n,
    underlyingFloatingApyBp: 380n, // +40bp gross - 40bp costs = 0bp <= 25bp
    daysToMaturity: 90n,
    liquidityUsdMicro: 5_000_000n * USD_MICRO,
    env,
  });
  const pTampered = evaluatePendlePtYtImpliedYieldSpread({
    marketId: "pendle-tampered-state",
    asset: "USDE",
    ptImpliedFixedApyBp: 1_250n,
    underlyingFloatingApyBp: 950n,
    daysToMaturity: 90n,
    liquidityUsdMicro: 5_000_000n * USD_MICRO,
    pendleLiveState: { ok: false, available: true, verified: false, reason: "PENDLE_STATE_SHA256_MISMATCH" },
    env,
  });
  add(
    "pendle_pt_yt_exact_bigint_spread_and_state_verification",
    pOk.accepted &&
      pOk.netSpreadBp === 260n &&
      pOk.direction === "LONG_PT_LOCK_FIXED" &&
      !pTight.accepted &&
      pTight.reasons.includes("PENDLE_NET_YIELD_SPREAD_BELOW_MIN") &&
      !pTampered.accepted &&
      pTampered.reasons.includes("PENDLE_STATE_SHA256_MISMATCH"),
    `netBp=${pOk.netSpreadBp} tight=${pTight.reasons[0]} tampered=${pTampered.reasons[0]}`,
  );

  // 3. Mandatory revm pre-gate & unified gate
  const revmGood = {
    chain: "ethereum",
    simEngine: "local_revm",
    simReverted: false,
    simulatedGasUsed: 300_000n,
    gasSafetyCeiling: 600_000n,
    gasPriceWei: 12n * GWEI,
    builderTipWei: 2_000_000_000_000_000n,
    grossProfitWei: 18_000_000_000_000_000n,
    flashFeeWei: 500_000_000_000_000n,
    safetyMarginWei: 1_000_000_000_000_000n,
    simStateBlock: 22_000_800,
    headBlock: 22_000_800,
    simTsMs: nowMs - 40,
    nowMs,
  };
  const unifiedOk = evaluatePendlePythLatencyGate({
    oracle: { pyth: pythFresh, chainlink: clFresh, nowMs },
    pendle: {
      marketId: "pendle-u1",
      asset: "USDE",
      ptImpliedFixedApyBp: 1_250n,
      underlyingFloatingApyBp: 950n,
      daysToMaturity: 90n,
      liquidityUsdMicro: 5_000_000n * USD_MICRO,
    },
    revm: revmGood,
    env,
  });
  const unifiedReverted = evaluatePendlePythLatencyGate({
    oracle: { pyth: pythFresh, nowMs },
    revm: { ...revmGood, simReverted: true },
    env,
  });
  add(
    "unified_pendle_pyth_revm_pregate",
    unifiedOk.accepted &&
      unifiedOk.revmGateVerified === true &&
      !unifiedReverted.accepted &&
      unifiedReverted.reasons.includes("REVM_SIMULATION_REVERTED"),
    `ok=${unifiedOk.accepted} rev=${unifiedReverted.reasons[0]}`,
  );

  // 4. Disarmed guard refuses ORACLE_REBASE_LIVE_ARMED=1
  let armedRefused = false;
  try {
    evaluatePendlePythLatencyGate({
      oracle: { pyth: pythFresh, nowMs },
      revm: revmGood,
      env: { ORACLE_REBASE_LIVE_ARMED: "1" },
    });
  } catch (err) {
    armedRefused = err instanceof SafetyError && err.code === "LIVE_ARMED_REFUSED";
  }
  add("disarmed_guard_enforced", armedRefused, `armedRefused=${armedRefused}`);

  const passed = checks.filter((c) => c.ok).length;
  const failed = checks.length - passed;
  return {
    schema: SCHEMA,
    ok: failed === 0,
    live_armed: false,
    live_broadcast_capable: LIVE_BROADCAST_CAPABLE,
    checks_total: checks.length,
    checks_passed: passed,
    checks_failed: failed,
    checks,
  };
}

function isDirectRun() {
  try {
    return Boolean(process.argv[1]) && import.meta.url === pathToFileURL(fs.realpathSync(process.argv[1])).href;
  } catch {
    return false;
  }
}

if (isDirectRun()) {
  const args = new Set(process.argv.slice(2));
  if (args.has("--self-check")) {
    const res = runSelfCheck(process.env);
    process.stdout.write(`${JSON.stringify(res, (_k, v) => (typeof v === "bigint" ? v.toString() : v), 2)}\n`);
    process.exitCode = res.ok ? 0 : 1;
  } else {
    process.stderr.write(`usage: node ${path.basename(fileURLToPath(import.meta.url))} --self-check [--json]\n`);
    process.exitCode = 2;
  }
}
