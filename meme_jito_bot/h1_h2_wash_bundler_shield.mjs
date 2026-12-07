#!/usr/bin/env node
/**
 * APEX Wave 41-C — Ultra-Fast Synchronous H1 Wash-Volume Radar & H2 Bundler-Overhang Exit Shield
 * (Pure Lane A, `meme_jito_bot/`).
 *
 * Sub-millisecond (`< 1 ms` synchronous hot path, exact fixed-point BigInt math, zero floats on scores)
 * Node.js mirror of Wave 40-A (`apex/detective_file_h1_h16_engine.py` `_h1` and `_h2`) wired to gate
 * Solana meme-launch snipes:
 *   - H1 Wash-Volume Radar: 5 wash signals (`volume_per_trader`, `circular_flows`, `shared_funding`,
 *     `volume_vs_holders`, `round_repeats`) + causal busted-MM enforcement trigger.
 *   - H2 Bundler-Overhang Exit Detector: bundler cluster overhang %, largest-wallet concentration,
 *     and supply unload velocity (`%/hour`) + exit imminence score.
 *   - Unified snipe gate returns strictly `"VETO_LONG"`, `"SHORT_PERP_CANDIDATE"`, or `"CLEAN"`.
 *   - Fail-closed on NaN, Infinity, null, undefined, boolean, stale/future timestamps, or missing
 *     required inputs (NEVER returns `"CLEAN"` on malformed input — forces `"VETO_LONG"`!).
 *   - Strictly disarmed (`MEME_JITO_LIVE_ARMED=0`), `LIVE_BROADCAST_CAPABLE = false`, shadow only.
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { DAY_MS, assertDisarmed } from "./meme_rpc_jito.mjs";

export const SCHEMA = "apex.meme_jito_bot.h1_h2_wash_bundler_shield.v1";
export const LIVE_BROADCAST_CAPABLE = false;
export const ENV_LIVE_ARMED_KEY = "MEME_JITO_LIVE_ARMED";

export const HOUR_MS = 3_600_000;
export const SCALE = 1_000_000n; // 1e6 fixed-point scale (1.0 = 1_000_000n, 100.0 = 100_000_000n)
const ZERO = 0n;
const ONE = SCALE;
const HUNDRED = 100n * SCALE;

export const DECISIONS = Object.freeze({
  VETO_LONG: "VETO_LONG",
  SHORT_PERP_CANDIDATE: "SHORT_PERP_CANDIDATE",
  CLEAN: "CLEAN",
});

const DECIMAL_STR_RE = /^([+-])?(\d{1,30})(?:\.(\d{1,18}))?$/;

// -----------------------------------------------------------------------------
// Strict Fail-Closed Fixed-Point BigInt Parsing (Rejects NaN/Inf/Missing/Bool)
// -----------------------------------------------------------------------------

export class H1H2InputError extends Error {
  constructor(code, message) {
    super(`[${code}] ${message}`);
    this.name = "H1H2InputError";
    this.code = code;
  }
}

/**
 * Parses a finite number, BigInt, or decimal string into fixed-point BigInt scaled by `1e6`.
 * Strictly rejects NaN, Infinity, -Infinity, null, undefined, booleans, empty/malformed strings.
 */
export function parseFixed6(value, name, { min = null, max = null, strictlyPositive = false } = {}) {
  if (value === undefined || value === null) {
    throw new H1H2InputError("MISSING_REQUIRED_FIELD", `${name} is missing`);
  }
  if (typeof value === "boolean") {
    throw new H1H2InputError("INVALID_BOOLEAN_NUMERIC", `${name} cannot be boolean`);
  }
  let scaled;
  if (typeof value === "bigint") {
    scaled = value * SCALE;
  } else if (typeof value === "number") {
    if (!Number.isFinite(value)) {
      throw new H1H2InputError("NON_FINITE_NUMBER", `${name} must be finite (got ${String(value)})`);
    }
    // Convert finite number without scientific notation via fixed 6 decimals
    const str = value.toFixed(6);
    const m = DECIMAL_STR_RE.exec(str);
    if (!m) throw new H1H2InputError("INVALID_NUMBER", `${name} failed decimal conversion`);
    const neg = m[1] === "-";
    const mag = BigInt(m[2] + (m[3] || "").padEnd(6, "0").slice(0, 6));
    scaled = neg && mag !== 0n ? -mag : mag;
  } else if (typeof value === "string") {
    const trimmed = value.trim();
    if (!trimmed) throw new H1H2InputError("MISSING_REQUIRED_FIELD", `${name} cannot be empty`);
    const m = DECIMAL_STR_RE.exec(trimmed);
    if (!m) throw new H1H2InputError("MALFORMED_DECIMAL", `${name} is not a valid decimal`);
    const neg = m[1] === "-";
    const frac = m[3] || "";
    const padded = frac.length >= 6 ? frac.slice(0, 6) : frac.padEnd(6, "0");
    const mag = BigInt(m[2] + padded);
    scaled = neg && mag !== 0n ? -mag : mag;
  } else {
    throw new H1H2InputError("INVALID_TYPE", `${name} unsupported type ${typeof value}`);
  }

  if (strictlyPositive && scaled <= ZERO) {
    throw new H1H2InputError("NON_POSITIVE_VALUE", `${name} must be > 0`);
  }
  if (min !== null && scaled < min) {
    throw new H1H2InputError("VALUE_BELOW_MIN", `${name} below minimum`);
  }
  if (max !== null && scaled > max) {
    throw new H1H2InputError("VALUE_ABOVE_MAX", `${name} above maximum`);
  }
  return scaled;
}

function parseStrictInt(value, name, { min = 0, max = Number.MAX_SAFE_INTEGER } = {}) {
  if (value === undefined || value === null) {
    throw new H1H2InputError("MISSING_REQUIRED_FIELD", `${name} is missing`);
  }
  if (typeof value === "boolean") {
    throw new H1H2InputError("INVALID_BOOLEAN_INT", `${name} cannot be boolean`);
  }
  let n;
  if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) {
      throw new H1H2InputError("INVALID_SAFE_INT", `${name} must be a finite safe integer`);
    }
    n = value;
  } else if (typeof value === "bigint") {
    if (value < BigInt(min) || value > BigInt(max)) {
      throw new H1H2InputError("INT_OUT_OF_RANGE", `${name} out of range`);
    }
    n = Number(value);
  } else {
    throw new H1H2InputError("INVALID_INT_TYPE", `${name} must be an integer`);
  }
  if (n < min || n > max) {
    throw new H1H2InputError("INT_OUT_OF_RANGE", `${name}=${n} not in [${min}, ${max}]`);
  }
  return n;
}

function parseStrictBool(value, name) {
  if (value === undefined || value === null) {
    throw new H1H2InputError("MISSING_REQUIRED_FIELD", `${name} is missing`);
  }
  if (typeof value !== "boolean") {
    throw new H1H2InputError("INVALID_BOOL", `${name} must be boolean`);
  }
  return value;
}

function clip01(v) {
  if (v <= ZERO) return ZERO;
  if (v >= ONE) return ONE;
  return v;
}

function formatFixed(scaled, decimals = 6) {
  const neg = scaled < 0n;
  const mag = neg ? -scaled : scaled;
  const s = mag.toString().padStart(decimals + 1, "0");
  const whole = s.slice(0, s.length - decimals);
  const frac = s.slice(s.length - decimals).replace(/0+$/, "");
  return `${neg ? "-" : ""}${whole}${frac ? `.${frac}` : ""}`;
}

function failClosedResult(moduleTag, err) {
  const code = err instanceof H1H2InputError ? err.code : "INVALID_INPUT";
  const detail = err instanceof Error ? err.message : "malformed observation";
  return {
    schema: SCHEMA,
    ok: false,
    failClosed: true,
    module: moduleTag,
    decision: DECISIONS.VETO_LONG,
    snipeAllowed: false,
    shortPerpCandidate: false,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    reasons: [code],
    errorDetail: detail.slice(0, 160),
  };
}

// -----------------------------------------------------------------------------
// 1. H1 Wash-Volume Radar (5 Wash Signals + Busted-MM Enforcement Trigger)
// -----------------------------------------------------------------------------

/**
 * Synchronous H1 wash-volume scorer mirroring Wave 40-A `apex/detective_file_h1_h16_engine.py::_h1`.
 * Fails closed (`decision: "VETO_LONG"`, `snipeAllowed: false`) on any NaN, Infinity, missing, or stale input.
 */
export function scoreH1WashVolume(input, { env = process.env } = {}) {
  assertDisarmed(env);
  try {
    if (!input || typeof input !== "object" || Array.isArray(input)) {
      throw new H1H2InputError("MISSING_REQUIRED_FIELD", "H1 input object is required");
    }
    const nowMs = parseStrictInt(input.nowMs ?? input.now_ms, "nowMs", { min: 1 });
    const observedMs = parseStrictInt(input.observedMs ?? input.observed_ms, "observedMs", { min: 1 });
    const maxAgeMs = Math.min(HOUR_MS, parseStrictInt(input.maxAgeMs ?? input.max_age_ms ?? HOUR_MS, "maxAgeMs", { min: 0, max: DAY_MS })); // tighten only

    if (observedMs > nowMs) throw new H1H2InputError("FUTURE_OBSERVATION", "observedMs exceeds nowMs");
    if (nowMs - observedMs > maxAgeMs) throw new H1H2InputError("STALE_OBSERVATION", "H1 observation exceeds freshness window");

    const uniqueTraders = BigInt(parseStrictInt(input.uniqueTraders ?? input.unique_traders, "uniqueTraders", { min: 1 }));
    const volumeUsd = parseFixed6(input.volumeUsd ?? input.volume_usd, "volumeUsd", { min: ZERO });
    const baselinePerTrader = parseFixed6(
      input.baselineVolumePerTraderUsd ?? input.baseline_volume_per_trader_usd,
      "baselineVolumePerTraderUsd",
      { strictlyPositive: true },
    );
    const circularRatio = parseFixed6(input.circularFlowRatio ?? input.circular_flow_ratio, "circularFlowRatio", { min: ZERO, max: ONE });
    const sharedFunderRatio = parseFixed6(input.sharedFunderRatio ?? input.shared_funder_ratio, "sharedFunderRatio", { min: ZERO, max: ONE });
    const volumeMultiple = parseFixed6(input.volumeMultiple ?? input.volume_multiple, "volumeMultiple", { min: ZERO });
    const holderGrowthRatio = parseFixed6(input.holderGrowthRatio ?? input.holder_growth_ratio, "holderGrowthRatio", { min: -ONE });
    const roundRepeatRatio = parseFixed6(input.roundRepeatRatio ?? input.round_repeat_ratio, "roundRepeatRatio", { min: ZERO, max: ONE });
    const perpListed = parseStrictBool(input.perpListed ?? input.perp_listed, "perpListed");

    const rawBusted = input.bustedMarketMaker ?? input.busted_market_maker ?? false;
    const bustedMm = parseStrictBool(rawBusted, "bustedMarketMaker");
    const rawEnfMs = input.enforcementPublishedMs ?? input.enforcement_published_ms ?? null;
    const enforcementMs = rawEnfMs === null ? null : parseStrictInt(rawEnfMs, "enforcementPublishedMs", { min: 1 });
    const enforcementTrigger = bustedMm || (enforcementMs !== null && enforcementMs <= nowMs);

    // 5 Wash-Volume Signals (exact fixed-point BigInt math, scale 1e6)
    // multiple = (volumeUsd / uniqueTraders) / baselinePerTrader
    const multiple = (volumeUsd * SCALE) / (uniqueTraders * baselinePerTrader);
    const cVolumePerTrader = clip01((multiple - ONE) / 3n);
    const cCircularFlows = clip01((circularRatio * SCALE) / 400_000n); // / 0.4
    const cSharedFunding = clip01((sharedFunderRatio * SCALE) / 600_000n); // / 0.6
    const cVolumeVsHolders = holderGrowthRatio <= 10_000n ? clip01((volumeMultiple - ONE) / 3n) : ZERO; // growth <= 0.01
    const cRoundRepeats = clip01((roundRepeatRatio * SCALE) / 600_000n); // / 0.6

    const rawScore = (cVolumePerTrader + cCircularFlows + cSharedFunding + cVolumeVsHolders + cRoundRepeats) * 20n;
    const enforcementFloor = enforcementTrigger ? 80n * SCALE : ZERO;
    const washScore = rawScore > enforcementFloor ? rawScore : enforcementFloor;

    const veto = washScore >= 60n * SCALE;
    const shortCandidate = perpListed && washScore >= 75n * SCALE;
    const decision = shortCandidate ? DECISIONS.SHORT_PERP_CANDIDATE : veto ? DECISIONS.VETO_LONG : DECISIONS.CLEAN;
    const targetShortMult = shortCandidate ? (washScore - 60n * SCALE) / 40n : ZERO;

    const triggeredSignals = [];
    if (cVolumePerTrader >= 500_000n) triggeredSignals.push("volume_per_trader");
    if (cCircularFlows >= 500_000n) triggeredSignals.push("circular_flows");
    if (cSharedFunding >= 500_000n) triggeredSignals.push("shared_funding");
    if (cVolumeVsHolders >= 500_000n) triggeredSignals.push("volume_vs_holders");
    if (cRoundRepeats >= 500_000n) triggeredSignals.push("round_repeats");
    if (enforcementTrigger) triggeredSignals.push("busted_market_maker");

    return {
      schema: SCHEMA,
      ok: true,
      failClosed: false,
      module: "H1_WASH_VOLUME_RADAR",
      liveArmed: false,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      decision,
      snipeAllowed: decision === DECISIONS.CLEAN,
      shortPerpCandidate: decision === DECISIONS.SHORT_PERP_CANDIDATE,
      memeShieldVeto: veto,
      enforcementTrigger,
      washScore0To100: formatFixed(washScore),
      washScoreScaled6: washScore,
      targetShortSizeMultiplier: formatFixed(targetShortMult),
      triggeredSignals,
      components0To1: {
        volume_per_trader: formatFixed(cVolumePerTrader),
        circular_flows: formatFixed(cCircularFlows),
        shared_funding: formatFixed(cSharedFunding),
        volume_vs_holders: formatFixed(cVolumeVsHolders),
        round_repeats: formatFixed(cRoundRepeats),
      },
      reasons: decision === DECISIONS.CLEAN ? [] : triggeredSignals.length > 0 ? triggeredSignals : ["H1_WASH_SCORE_BREACH"],
    };
  } catch (err) {
    return failClosedResult("H1_WASH_VOLUME_RADAR", err);
  }
}

// -----------------------------------------------------------------------------
// 2. H2 Bundler-Overhang Exit Detector
// -----------------------------------------------------------------------------

/**
 * Synchronous H2 bundler-overhang exit scorer mirroring Wave 40-A `apex/detective_file_h1_h16_engine.py::_h2`.
 * Fails closed (`decision: "VETO_LONG"`, `snipeAllowed: false`) on any NaN, Infinity, missing, or stale input.
 */
export function scoreH2BundlerOverhang(input, { env = process.env } = {}) {
  assertDisarmed(env);
  try {
    if (!input || typeof input !== "object" || Array.isArray(input)) {
      throw new H1H2InputError("MISSING_REQUIRED_FIELD", "H2 input object is required");
    }
    const nowMs = parseStrictInt(input.nowMs ?? input.now_ms, "nowMs", { min: 1 });
    const observedMs = parseStrictInt(input.observedMs ?? input.observed_ms, "observedMs", { min: 1 });
    const previousMs = parseStrictInt(input.previousMs ?? input.previous_ms, "previousMs", { min: 1 });
    const maxAgeMs = Math.min(HOUR_MS, parseStrictInt(input.maxAgeMs ?? input.max_age_ms ?? HOUR_MS, "maxAgeMs", { min: 0, max: DAY_MS })); // tighten only

    if (observedMs > nowMs) throw new H1H2InputError("FUTURE_OBSERVATION", "observedMs exceeds nowMs");
    if (nowMs - observedMs > maxAgeMs) throw new H1H2InputError("STALE_OBSERVATION", "H2 observation exceeds freshness window");
    const elapsedMs = observedMs - previousMs;
    if (elapsedMs <= 0 || elapsedMs > DAY_MS) {
      throw new H1H2InputError("INVALID_OBSERVATION_INTERVAL", "elapsed interval must be in (0, 24h]");
    }

    const totalSupply = parseFixed6(input.totalSupply ?? input.total_supply, "totalSupply", { strictlyPositive: true });
    const clusterBalance = parseFixed6(input.clusterBalance ?? input.cluster_balance, "clusterBalance", { min: ZERO, max: totalSupply });
    const prevClusterBalance = parseFixed6(input.prevClusterBalance ?? input.prev_cluster_balance, "prevClusterBalance", { min: ZERO, max: totalSupply });
    const largestWalletBalance = parseFixed6(input.largestWalletBalance ?? input.largest_wallet_balance, "largestWalletBalance", { min: ZERO, max: clusterBalance });
    const perpListed = parseStrictBool(input.perpListed ?? input.perp_listed, "perpListed");
    const shortOpen = parseStrictBool(input.shortOpen ?? input.short_open ?? false, "shortOpen");

    // overhang_pct = 100 * clusterBalance / totalSupply (scaled 1e6 -> 15% = 15_000_000n)
    const overhangPct = (100n * clusterBalance * SCALE) / totalSupply;
    const largestWalletShare = clusterBalance > ZERO ? (largestWalletBalance * SCALE) / clusterBalance : ZERO;
    const unloaded = prevClusterBalance > clusterBalance ? prevClusterBalance - clusterBalance : ZERO;
    // velocity (%/h) = unloaded * 100 * HOUR_MS / (totalSupply * elapsedMs)
    const unloadVelocityPctPerHour = (unloaded * 100n * BigInt(HOUR_MS) * SCALE) / (totalSupply * BigInt(elapsedMs));

    // exit_imminence_score = 100 * (clip(overhang/40)*0.40 + concentration*0.25 + clip(velocity/4)*0.35)
    const overhangTerm = clip01((overhangPct * SCALE) / (40n * SCALE));
    const velocityTerm = clip01((unloadVelocityPctPerHour * SCALE) / (4n * SCALE));
    const exitImminenceScore =
      (overhangTerm * 40n + largestWalletShare * 25n + velocityTerm * 35n);

    const coverIntoDump = shortOpen && (overhangPct <= 5n * SCALE || unloadVelocityPctPerHour >= 8n * SCALE);
    const shortAheadOfUnload =
      !shortOpen &&
      perpListed &&
      overhangPct >= 15n * SCALE &&
      unloadVelocityPctPerHour > ZERO &&
      exitImminenceScore >= 60n * SCALE;

    let h2Signal = "FLAT";
    if (coverIntoDump) h2Signal = "COVER_INTO_DUMP";
    else if (shortAheadOfUnload) h2Signal = "SHORT_AHEAD_OF_UNLOAD";

    const vetoLong = overhangPct >= 15n * SCALE || exitImminenceScore >= 60n * SCALE;
    let decision = DECISIONS.CLEAN;
    if (shortAheadOfUnload) decision = DECISIONS.SHORT_PERP_CANDIDATE;
    else if (vetoLong) decision = DECISIONS.VETO_LONG;

    const reasons = [];
    if (overhangPct >= 15n * SCALE) reasons.push("BUNDLER_OVERHANG_GE_15PCT");
    if (unloadVelocityPctPerHour > ZERO && overhangPct >= 15n * SCALE) reasons.push("BUNDLER_ACTIVE_UNLOAD");
    if (exitImminenceScore >= 60n * SCALE) reasons.push("BUNDLER_EXIT_IMMINENCE_HIGH");

    return {
      schema: SCHEMA,
      ok: true,
      failClosed: false,
      module: "H2_BUNDLER_OVERHANG_SHIELD",
      liveArmed: false,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      decision,
      h2Signal,
      snipeAllowed: decision === DECISIONS.CLEAN,
      shortPerpCandidate: decision === DECISIONS.SHORT_PERP_CANDIDATE,
      bundlerOverhangPct: formatFixed(overhangPct),
      bundlerOverhangPctScaled6: overhangPct,
      largestWalletShare: formatFixed(largestWalletShare),
      unloadSupplyPctPerHour: formatFixed(unloadVelocityPctPerHour),
      exitImminenceScore: formatFixed(exitImminenceScore),
      exitImminenceScoreScaled6: exitImminenceScore,
      reasons,
    };
  } catch (err) {
    return failClosedResult("H2_BUNDLER_OVERHANG_SHIELD", err);
  }
}

// -----------------------------------------------------------------------------
// 3. Combined Ultra-Fast Meme Snipe Gate (H1 + H2)
// -----------------------------------------------------------------------------

/**
 * Synchronous combined H1 + H2 meme snipe gate (`< 1 ms`).
 * Returns strictly `"VETO_LONG"`, `"SHORT_PERP_CANDIDATE"`, or `"CLEAN"`.
 * Fail-closed: if EITHER H1 or H2 fails validation, forces `"VETO_LONG"` and `snipeAllowed = false`.
 */
export function evaluateH1H2MemeSnipeGate({ h1, h2, authority, requireAuthority = false, env = process.env } = {}) {
  assertDisarmed(env);
  const r1 = scoreH1WashVolume(h1, { env });
  const r2 = scoreH2BundlerOverhang(h2, { env });
  // Authority verification is opt-in (callers that pass `authority`, even null, or `requireAuthority`); when on it fails
  // closed on a missing, errored, stale or malformed read exactly like H1/H2 do.
  const auth = authority !== undefined || requireAuthority === true ? checkAuthorityObservation(authority, h1?.nowMs) : null;

  if (!r1.ok || !r2.ok || (auth && !auth.ok)) {
    const reasons = [
      ...(!r1.ok ? r1.reasons.map((r) => `H1:${r}`) : []),
      ...(!r2.ok ? r2.reasons.map((r) => `H2:${r}`) : []),
      ...(auth && !auth.ok ? auth.reasons.map((r) => `AUTHORITY:${r}`) : []),
    ];
    return {
      schema: SCHEMA,
      ok: false,
      failClosed: true,
      liveArmed: false,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      decision: DECISIONS.VETO_LONG,
      snipeAllowed: false,
      shortPerpCandidate: false,
      reasons,
      h1: r1,
      h2: r2,
      ...(auth ? { authority: auth } : {}),
    };
  }

  let decision = DECISIONS.CLEAN;
  if (r1.decision === DECISIONS.SHORT_PERP_CANDIDATE || r2.decision === DECISIONS.SHORT_PERP_CANDIDATE) {
    decision = DECISIONS.SHORT_PERP_CANDIDATE;
  } else if (r1.decision === DECISIONS.VETO_LONG || r2.decision === DECISIONS.VETO_LONG) {
    decision = DECISIONS.VETO_LONG;
  }
  if (auth && auth.live && decision === DECISIONS.CLEAN) decision = DECISIONS.VETO_LONG;

  const reasons = [
    ...r1.reasons.map((r) => `H1:${r}`),
    ...r2.reasons.map((r) => `H2:${r}`),
    ...(auth ? auth.reasons.map((r) => `AUTHORITY:${r}`) : []),
  ];
  return {
    schema: SCHEMA,
    ok: true,
    failClosed: false,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    decision,
    snipeAllowed: decision === DECISIONS.CLEAN,
    shortPerpCandidate: decision === DECISIONS.SHORT_PERP_CANDIDATE,
    reasons,
    h1: r1,
    h2: r2,
    ...(auth ? { authority: auth } : {}),
  };
}

export const MAX_AUTHORITY_AGE_MS = 60_000;
const AUTHORITY_FAILURE_STATUSES = new Set(["error", "rpc_error", "timeout", "unavailable", "failed", "stale"]);

/**
 * Zero-trust mint / freeze / LP authority read check. Accepts either `{ mintAuthorityRevoked, freezeAuthorityRevoked,
 * lpLocked }` or the feed's `{ mintLive, freezeLive, lpLocked }`. Fails closed (`ok: false`) on a missing read, an RPC error /
 * failure status, a non-boolean field, or (when `observedMs` and `nowMs` are given) a read older than 60 s or from the future.
 * A clean read with a live authority or an unlocked LP is `ok: true, live: true` (a veto, not a malformed input).
 */
export function checkAuthorityObservation(authority, nowMs = undefined, { maxAgeMs = MAX_AUTHORITY_AGE_MS } = {}) {
  const fail = (code) => ({ ok: false, failClosed: true, live: null, reasons: [code] });
  if (authority === undefined || authority === null) return fail("AUTHORITY_CHECK_MISSING");
  if (typeof authority !== "object" || Array.isArray(authority)) return fail("AUTHORITY_CHECK_MALFORMED");
  if (
    authority.checkFailed === true ||
    (authority.rpcError !== undefined && authority.rpcError !== null && authority.rpcError !== false) ||
    (typeof authority.status === "string" && AUTHORITY_FAILURE_STATUSES.has(authority.status.toLowerCase()))
  ) {
    return fail("AUTHORITY_CHECK_FAILED");
  }
  const mintRevoked = authority.mintAuthorityRevoked ?? (typeof authority.mintLive === "boolean" ? !authority.mintLive : undefined);
  const freezeRevoked =
    authority.freezeAuthorityRevoked ?? (typeof authority.freezeLive === "boolean" ? !authority.freezeLive : undefined);
  const lpLocked = authority.lpLocked;
  if ([mintRevoked, freezeRevoked, lpLocked].some((v) => typeof v !== "boolean")) return fail("AUTHORITY_CHECK_MALFORMED");
  if (authority.observedMs !== undefined && nowMs !== undefined) {
    let observed;
    let now;
    try {
      observed = parseStrictInt(authority.observedMs, "authority.observedMs", { min: 0 });
      now = parseStrictInt(nowMs, "nowMs", { min: 0 });
    } catch {
      return fail("AUTHORITY_CHECK_MALFORMED");
    }
    if (observed > now) return fail("AUTHORITY_CHECK_FUTURE_TIMESTAMP");
    if (now - observed > maxAgeMs) return fail("AUTHORITY_CHECK_STALE");
  }
  const reasons = [];
  if (!mintRevoked) reasons.push("MINT_AUTHORITY_LIVE");
  if (!freezeRevoked) reasons.push("FREEZE_AUTHORITY_LIVE");
  if (!lpLocked) reasons.push("LP_UNLOCKED");
  return {
    ok: true,
    failClosed: false,
    live: reasons.length > 0,
    mintAuthorityRevoked: mintRevoked,
    freezeAuthorityRevoked: freezeRevoked,
    lpLocked,
    reasons,
  };
}

/** Measures synchronous evaluation latency using monotonic process.hrtime.bigint() (for tests/benchmarks). */
export function benchmarkH1H2Latency({ h1, h2, iterations = 200, env = { MEME_JITO_LIVE_ARMED: "0" } } = {}) {
  const n = parseStrictInt(iterations, "iterations", { min: 1, max: 50_000 });
  const samplesUs = [];
  for (let i = 0; i < n; i++) {
    const t0 = process.hrtime.bigint();
    evaluateH1H2MemeSnipeGate({ h1, h2, env });
    const t1 = process.hrtime.bigint();
    samplesUs.push(Number(t1 - t0) / 1000);
  }
  samplesUs.sort((a, b) => a - b);
  const p50Us = samplesUs[Math.floor(samplesUs.length * 0.5)];
  const p99Us = samplesUs[Math.min(samplesUs.length - 1, Math.floor(samplesUs.length * 0.99))];
  const maxUs = samplesUs[samplesUs.length - 1];
  return { iterations: n, p50Us, p99Us, maxUs, under1MsP99: p99Us < 1000 };
}

// -----------------------------------------------------------------------------
// Deterministic Self-Check Suite (called by deploy/soak_all_bots.mjs)
// -----------------------------------------------------------------------------

export function runSelfCheck(env = { MEME_JITO_LIVE_ARMED: "0" }) {
  const checks = [];
  const add = (id, ok, detail) => checks.push({ id, ok: ok === true, detail });
  const nowMs = 1_795_996_800_000;

  const cleanH1 = {
    nowMs,
    observedMs: nowMs - 5_000,
    volumeUsd: "120000",
    uniqueTraders: 400,
    baselineVolumePerTraderUsd: "350",
    circularFlowRatio: "0.02",
    sharedFunderRatio: "0.05",
    volumeMultiple: "1.1",
    holderGrowthRatio: "0.18",
    roundRepeatRatio: "0.04",
    perpListed: false,
  };
  const cleanH2 = {
    nowMs,
    observedMs: nowMs - 5_000,
    previousMs: nowMs - 605_000,
    totalSupply: "1000000000",
    prevClusterBalance: "40000000",
    clusterBalance: "40000000", // 4% overhang, 0 unload
    largestWalletBalance: "10000000",
    perpListed: false,
    shortOpen: false,
  };

  // 1. Clean token passes gate
  const cleanGate = evaluateH1H2MemeSnipeGate({ h1: cleanH1, h2: cleanH2, env });
  add("clean_snipe_allowed", cleanGate.ok && cleanGate.decision === DECISIONS.CLEAN && cleanGate.snipeAllowed, `decision=${cleanGate.decision}`);

  // 2. H1 high wash score without perp listing -> VETO_LONG
  const washVetoH1 = {
    ...cleanH1,
    volumeUsd: "900000",
    uniqueTraders: 300,
    baselineVolumePerTraderUsd: "500",
    circularFlowRatio: "0.38",
    sharedFunderRatio: "0.55",
    volumeMultiple: "4.2",
    holderGrowthRatio: "0.00",
    roundRepeatRatio: "0.58",
    perpListed: false,
  };
  const washVetoGate = evaluateH1H2MemeSnipeGate({ h1: washVetoH1, h2: cleanH2, env });
  add("h1_wash_veto_long", washVetoGate.ok && washVetoGate.decision === DECISIONS.VETO_LONG && !washVetoGate.snipeAllowed, `score=${washVetoGate.h1.washScore0To100}`);

  // 3. H1 busted-MM + perpListed -> SHORT_PERP_CANDIDATE
  const bustedMmGate = evaluateH1H2MemeSnipeGate({
    h1: { ...cleanH1, perpListed: true, enforcementPublishedMs: nowMs - 60_000 },
    h2: cleanH2,
    env,
  });
  add(
    "h1_busted_mm_short_perp_candidate",
    bustedMmGate.ok && bustedMmGate.decision === DECISIONS.SHORT_PERP_CANDIDATE && bustedMmGate.h1.enforcementTrigger,
    `decision=${bustedMmGate.decision} score=${bustedMmGate.h1.washScore0To100}`,
  );

  // 4. H2 bundler overhang + unload velocity -> SHORT_PERP_CANDIDATE (perp listed) / VETO_LONG (spot only)
  const dumpH2 = {
    nowMs,
    observedMs: nowMs - 5_000,
    previousMs: nowMs - 1_805_000, // 30m ago
    totalSupply: "1000000000",
    prevClusterBalance: "340000000", // 34%
    clusterBalance: "300000000", // 30% -> 8%/h unload velocity
    largestWalletBalance: "180000000",
    perpListed: true,
    shortOpen: false,
  };
  const bundlerShortGate = evaluateH1H2MemeSnipeGate({ h1: cleanH1, h2: dumpH2, env });
  const bundlerSpotVeto = evaluateH1H2MemeSnipeGate({ h1: cleanH1, h2: { ...dumpH2, perpListed: false }, env });
  add(
    "h2_bundler_overhang_short_and_veto",
    bundlerShortGate.ok &&
      bundlerShortGate.decision === DECISIONS.SHORT_PERP_CANDIDATE &&
      bundlerShortGate.h2.h2Signal === "SHORT_AHEAD_OF_UNLOAD" &&
      bundlerSpotVeto.decision === DECISIONS.VETO_LONG,
    `perp=${bundlerShortGate.decision} spot=${bundlerSpotVeto.decision} overhang=${bundlerShortGate.h2.bundlerOverhangPct}%`,
  );

  // 5. Fail-closed on NaN / missing inputs
  const nanGate = evaluateH1H2MemeSnipeGate({ h1: { ...cleanH1, circularFlowRatio: Number.NaN }, h2: cleanH2, env });
  const missingGate = evaluateH1H2MemeSnipeGate({ h1: cleanH1, h2: { nowMs }, env });
  add(
    "fail_closed_nan_and_missing",
    !nanGate.ok && nanGate.failClosed && nanGate.decision === DECISIONS.VETO_LONG && !nanGate.snipeAllowed &&
      !missingGate.ok && missingGate.failClosed && missingGate.decision === DECISIONS.VETO_LONG && !missingGate.snipeAllowed,
    `nan=${nanGate.reasons[0]} missing=${missingGate.reasons[0]}`,
  );

  // 6. Authority read fails closed on RPC error / missing read; a clean read with a live mint authority vetoes
  const authRpcError = evaluateH1H2MemeSnipeGate({ h1: cleanH1, h2: cleanH2, authority: { rpcError: "timeout" }, env });
  const authMissing = evaluateH1H2MemeSnipeGate({ h1: cleanH1, h2: cleanH2, requireAuthority: true, env });
  const authLive = evaluateH1H2MemeSnipeGate({
    h1: cleanH1,
    h2: cleanH2,
    authority: { mintAuthorityRevoked: false, freezeAuthorityRevoked: true, lpLocked: true, observedMs: nowMs - 1_000 },
    env,
  });
  const authClean = evaluateH1H2MemeSnipeGate({
    h1: cleanH1,
    h2: cleanH2,
    authority: { mintAuthorityRevoked: true, freezeAuthorityRevoked: true, lpLocked: true, observedMs: nowMs - 1_000 },
    env,
  });
  add(
    "authority_fail_closed_and_live_veto",
    !authRpcError.ok && authRpcError.failClosed && authRpcError.decision === DECISIONS.VETO_LONG && !authRpcError.snipeAllowed &&
      !authMissing.ok && authMissing.reasons.includes("AUTHORITY:AUTHORITY_CHECK_MISSING") &&
      authLive.ok && authLive.decision === DECISIONS.VETO_LONG && !authLive.snipeAllowed &&
      authClean.ok && authClean.decision === DECISIONS.CLEAN && authClean.snipeAllowed,
    `rpcError=${authRpcError.reasons[0]} live=${authLive.decision} clean=${authClean.decision}`,
  );

  // 7. Disarmed guard enforced
  let armedRejected = false;
  try {
    evaluateH1H2MemeSnipeGate({ h1: cleanH1, h2: cleanH2, env: { MEME_JITO_LIVE_ARMED: "1" } });
  } catch {
    armedRejected = true;
  }
  add("disarmed_guard_enforced", armedRejected, armedRejected ? "refused MEME_JITO_LIVE_ARMED=1" : "did not refuse");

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
