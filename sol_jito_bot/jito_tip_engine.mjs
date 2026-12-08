/**
 * APEX Wave 19-A — Solana Jito Tip-Floor & Compute-Unit Auction Calibrator.
 *
 * Zero-Revert-Burn Jito Atomic Bundle Model:
 *   On Solana via the Jito Block Engine, the Jito tip `SystemProgram.transfer` instruction
 *   lives INSIDE the atomic v0 transaction / bundle. If simulation fails OR on-chain
 *   execution reverts (slippage / profit guard failure), the entire bundle drops cleanly
 *   and `revertTipBurnLamports = 0n` — ZERO lamports burned on revert!
 *
 * Exact BigInt Lamport Math (1 SOL = 10^9 lamports):
 *   - Base signature fee: `signatureCount * 5_000n` lamports
 *   - CU priority fee:    `ceil(computeUnits * microLamportsPerCu / 1_000_000n)` lamports
 *   - Solana tx CU cap:   `computeUnits <= 1_400_000n` (strict hard rejection above limit)
 *   - Optimal Jito tip:   calibrated against `tipFloorP50`/`P75`/`P95`, strictly capped by
 *                         `maxTipShareBp` (e.g. <= 7500 bp) AND `netProfitLamports >= minProfitLamports`.
 */

import {
  BPS,
  DEFAULT_MAX_SLOT_LAG,
  LAMPORTS_PER_SOL,
  MICRO_LAMPORTS_PER_LAMPORT,
  SOL_BASE_SIGNATURE_FEE_LAMPORTS,
  SOL_MAX_TX_COMPUTE_UNITS,
  checkSlotFreshness,
  errText,
  formatLamportsAsSol,
  formatUsdMicros,
  isBlockedProtocol,
  lamportsToUsdMicrosDown,
  maxBigInt,
  minBigInt,
  mulDivDown,
  mulDivUp,
  toStrictBigInt,
} from "./sol_rpc_safety.mjs";

// Canonical public mainnet Jito Block Engine tip accounts (read-only planning metadata only).
export const JITO_MAINNET_TIP_ACCOUNTS = Object.freeze([
  "96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5",
  "HFqU5x63VTqvQss8hp11i4wVV8bD44PvwucfZ2bU7gRe",
  "Cw8CFyM9FkoMi7K7Crf6HNQqf4uEMzpKw6QNghXLvLkY",
  "ADaUMid9yfUytqMBgopwjb2DTLSokTSzL1zt6iGPaS49",
  "DfXygSm4jCyNCybVYYK6DwvWqjKee8pbDmJGcLWNDXjh",
  "ADuUkR4vqLUMWXxW9gh6D6L8pMSawimctcNZ5pGwDcEt",
  "DttWaMuVvTiduZRnguLF7jNxTgiMBZ1hyAumKUiL2KRL",
  "3AVi9Tg9Uo68tJfuvoKvqKNWKkC5wPdSSdeBnizKZ6jT",
]);

export const JITO_MIN_TIP_LAMPORTS = 1_000n;
export const DEFAULT_MAX_TIP_SHARE_BP = 7_500n;
export const DEFAULT_TARGET_TIP_SHARE_BP = 5_000n;
export const DEFAULT_MIN_PROFIT_LAMPORTS = 50_000n;
export const DEFAULT_SOL_PRICE_USD_MICROS = 150_000_000n; // $150.00 default fallback for offline display

export const URGENCY_TIERS = Object.freeze({
  STANDARD: "standard",
  COMPETITIVE: "competitive",
  URGENT: "urgent",
});

/** Where the P50 / P75 / P95 tip floors came from: operator env floors ("fixed") or Jito's published percentiles ("live"). */
const TIER_ANCHOR_KEYS = new Map([
  [URGENCY_TIERS.STANDARD, "p50"],
  [URGENCY_TIERS.COMPETITIVE, "p75"],
  [URGENCY_TIERS.URGENT, "p95"],
]);

export const TIP_FLOOR_SOURCES = Object.freeze({
  FIXED: "fixed",
  LIVE: "live",
});

/** Deterministically pick a public Jito tip account for read-only bundle plans. */
export function selectJitoTipAccount(seed = 0n) {
  const n = toStrictBigInt(seed, "tipAccountSeed", { min: 0n });
  const idx = Number(n % BigInt(JITO_MAINNET_TIP_ACCOUNTS.length));
  return JITO_MAINNET_TIP_ACCOUNTS[idx];
}

/**
 * Exact BigInt Solana compute-unit priority fee in lamports:
 *   `ceil(computeUnits * microLamportsPerCu / 1_000_000)`
 * Fails closed on `computeUnits <= 0n`, `computeUnits > 1_400_000n`, or negative prices.
 */
export function computePriorityFeeLamports(computeUnits, microLamportsPerCu) {
  const cu = toStrictBigInt(computeUnits, "computeUnits", { min: 1n });
  if (cu > SOL_MAX_TX_COMPUTE_UNITS) {
    throw new RangeError(
      `computeUnits (${cu}) exceeds Solana tx CU limit (${SOL_MAX_TX_COMPUTE_UNITS})`,
    );
  }
  const price = toStrictBigInt(microLamportsPerCu, "microLamportsPerCu", { min: 0n });
  return mulDivUp(cu, price, MICRO_LAMPORTS_PER_LAMPORT);
}

/**
 * Exact BigInt Solana transaction base signature fee + CU priority fee.
 */
export function computeSolanaTxFeeLamports({
  signatureCount = 1n,
  computeUnits,
  microLamportsPerCu = 0n,
}) {
  const sigs = toStrictBigInt(signatureCount, "signatureCount", { min: 1n, max: 16n });
  const cu = toStrictBigInt(computeUnits, "computeUnits", { min: 1n });
  if (cu > SOL_MAX_TX_COMPUTE_UNITS) {
    return {
      ok: false,
      reason: "CU_LIMIT_EXCEEDED",
      computeUnits: cu,
      maxTxComputeUnits: SOL_MAX_TX_COMPUTE_UNITS,
      baseSignatureFeeLamports: sigs * SOL_BASE_SIGNATURE_FEE_LAMPORTS,
      priorityFeeLamports: 0n,
      totalTxFeeLamports: 0n,
    };
  }
  const price = toStrictBigInt(microLamportsPerCu, "microLamportsPerCu", { min: 0n });
  const baseSignatureFeeLamports = sigs * SOL_BASE_SIGNATURE_FEE_LAMPORTS;
  const priorityFeeLamports = mulDivUp(cu, price, MICRO_LAMPORTS_PER_LAMPORT);
  const totalTxFeeLamports = baseSignatureFeeLamports + priorityFeeLamports;
  return {
    ok: true,
    reason: "OK",
    signatureCount: sigs,
    computeUnits: cu,
    maxTxComputeUnits: SOL_MAX_TX_COMPUTE_UNITS,
    microLamportsPerCu: price,
    baseSignatureFeeLamports,
    priorityFeeLamports,
    totalTxFeeLamports,
  };
}

/**
 * Validate monotonic Jito tip-floor percentile curve (`0 <= P50 <= P75 <= P95`).
 */
export function normalizeTipFloorCurve({
  tipFloorP50Lamports,
  tipFloorP75Lamports,
  tipFloorP95Lamports,
}) {
  const p50 = toStrictBigInt(tipFloorP50Lamports, "tipFloorP50Lamports", { min: 0n });
  const p75 = toStrictBigInt(tipFloorP75Lamports, "tipFloorP75Lamports", { min: 0n });
  const p95 = toStrictBigInt(tipFloorP95Lamports, "tipFloorP95Lamports", { min: 0n });
  if (p50 > p75 || p75 > p95) {
    throw new RangeError(
      `Jito tip floor percentiles must be monotonic (p50=${p50}, p75=${p75}, p95=${p95})`,
    );
  }
  return { p50, p75, p95 };
}

/**
 * Calibrates a Jito atomic bundle bid using exact BigInt lamport arithmetic.
 *
 * Enforces ALL hard invariants:
 *   1. `1n <= computeUnits <= 1_400_000n` (Solana tx CU hard cap)
 *   2. Optional slot-age check (`currentSlot - dataSlot <= maxSlotLag`)
 *   3. Exact tx fee = `signatureCount * 5_000n + ceil(cu * microLamportsPerCu / 1_000_000n)`
 *   4. Monotonic tip floor (`0n <= P50 <= P75 <= P95`)
 *   5. Optimal tip >= `max(minTipLamports, floorAnchor)` AND <= `floor(preTipSurplus * maxTipShareBp / 10_000n)`
 *   6. `netProfitLamports = preTipSurplusLamports - optimalTipLamports >= minProfitLamports` (and `> 0n`)
 *   7. Zero-revert-burn atomic guarantee (`revertTipBurnLamports === 0n`)
 *
 * W68 PR #748 P1-2: `tipFloorSource` is "fixed" (operator env floors, default) or "live" (Jito's published landed-tip
 * percentiles). A FIXED floor above the share / profit ceiling still refuses (the operator chose that floor). A LIVE floor
 * may only move the bid within [minTip, min(maxTipShareBp x surplus, surplus - minProfit)]: when it sits above that ceiling
 * the bid is the ceiling and `belowFloor` is true. A bundle that does not land costs nothing (zero revert burn), so a capped
 * underbid is always better than a refusal; the live floor can never by itself refuse a bundle the fixed floors would send.
 * W69 #822 r5: below-floor bidding applies only when `liveTipFloorLowered[p50|p75|p95]` is `true` for the tier's anchor,
 * i.e. the live feed STRICTLY lowered that percentile under the fixed floor. Any other anchor (live equal to / capped at the
 * fixed floor, or no flags) keeps the fixed floor's refusals, so a live read can never turn a fixed refusal into a bid.
 */
export function calibrateJitoBundleBid({
  grossProfitLamports,
  computeUnits,
  microLamportsPerCu = 0n,
  signatureCount = 1n,
  tipFloorP50Lamports = 10_000n,
  tipFloorP75Lamports = 50_000n,
  tipFloorP95Lamports = 250_000n,
  urgencyTier = URGENCY_TIERS.COMPETITIVE,
  targetTipShareBp = DEFAULT_TARGET_TIP_SHARE_BP,
  maxTipShareBp = DEFAULT_MAX_TIP_SHARE_BP,
  minTipLamports = JITO_MIN_TIP_LAMPORTS,
  minProfitLamports = DEFAULT_MIN_PROFIT_LAMPORTS,
  solPriceUsdMicros = DEFAULT_SOL_PRICE_USD_MICROS,
  dataSlot = null,
  currentSlot = null,
  maxSlotLag = DEFAULT_MAX_SLOT_LAG,
  tipAccountSeed = 0n,
  tipFloorSource = TIP_FLOOR_SOURCES.FIXED,
  liveTipFloorLowered = null,
} = {}) {
  const reject = (reason, detail = "", extra = {}) => ({
    executable: false,
    reason,
    detail,
    zeroRevertBurnVerified: false,
    revertTipBurnLamports: 0n,
    maxTxComputeUnits: SOL_MAX_TX_COMPUTE_UNITS,
    baseSignatureFeeLamports: 0n,
    priorityFeeLamports: 0n,
    totalTxFeeLamports: 0n,
    preTipSurplusLamports: 0n,
    optimalTipLamports: 0n,
    effectiveTipShareBp: 0n,
    netProfitLamports: 0n,
    netProfitSol: "0",
    netProfitUsdMicros: 0n,
    netProfitUsd: "0",
    jitoTipAccount: null,
    ...extra,
  });

  // 1. Optional slot freshness gate (fail closed if either slot is supplied)
  let slotCheck = null;
  if (dataSlot !== null || currentSlot !== null) {
    slotCheck = checkSlotFreshness({ dataSlot, currentSlot, maxSlotLag, label: "bundleSlot" });
    if (!slotCheck.ok) {
      return reject(slotCheck.reason, slotCheck.detail, { slotLag: slotCheck.slotLag });
    }
  }

  // 2. Strict BigInt input validation (fail closed on NaN/negative/float/overflow)
  let gross;
  let cu;
  let prioPrice;
  let sigs;
  let curve;
  let targetShareBp;
  let maxShareBp;
  let minTip;
  let minProfit;
  let solPx;
  try {
    gross = toStrictBigInt(grossProfitLamports, "grossProfitLamports");
    cu = toStrictBigInt(computeUnits, "computeUnits", { min: 1n });
    prioPrice = toStrictBigInt(microLamportsPerCu, "microLamportsPerCu", { min: 0n });
    sigs = toStrictBigInt(signatureCount, "signatureCount", { min: 1n, max: 16n });
    curve = normalizeTipFloorCurve({
      tipFloorP50Lamports,
      tipFloorP75Lamports,
      tipFloorP95Lamports,
    });
    maxShareBp = toStrictBigInt(maxTipShareBp, "maxTipShareBp", { min: 1n, max: 9_500n });
    targetShareBp = toStrictBigInt(targetTipShareBp, "targetTipShareBp", { min: 0n, max: BPS });
    minTip = toStrictBigInt(minTipLamports, "minTipLamports", { min: JITO_MIN_TIP_LAMPORTS });
    minProfit = toStrictBigInt(minProfitLamports, "minProfitLamports", { min: 1n });
    solPx = toStrictBigInt(solPriceUsdMicros, "solPriceUsdMicros", { min: 1n });
  } catch (err) {
    return reject("INVALID_NUMERIC_INPUT", errText(err, 180));
  }

  // 3. Enforce Solana 1,400,000 CU hard cap
  if (cu > SOL_MAX_TX_COMPUTE_UNITS) {
    return reject(
      "CU_LIMIT_EXCEEDED",
      `computeUnits ${cu} exceeds Solana transaction limit ${SOL_MAX_TX_COMPUTE_UNITS}`,
      { computeUnits: cu },
    );
  }

  const floorSource = String(tipFloorSource ?? TIP_FLOOR_SOURCES.FIXED).toLowerCase();
  if (floorSource !== TIP_FLOOR_SOURCES.FIXED && floorSource !== TIP_FLOOR_SOURCES.LIVE) {
    return reject("INVALID_TIP_FLOOR_SOURCE", `Unsupported tipFloorSource: ${floorSource.slice(0, 32)}`);
  }

  // 4. Validate urgency tier -> tip floor anchor
  const tier = String(urgencyTier || URGENCY_TIERS.COMPETITIVE).toLowerCase();
  const anchorKey = TIER_ANCHOR_KEYS.get(tier);
  if (anchorKey === undefined) {
    return reject("INVALID_URGENCY_TIER", `Unsupported urgencyTier: ${tier}`);
  }
  const floorAnchorLamports = curve[anchorKey];
  // #822 r5: the anchor is "live" only if the live feed strictly lowered this percentile (else: fixed refusal semantics)
  const anchorSource =
    floorSource === TIP_FLOOR_SOURCES.LIVE && liveTipFloorLowered?.[anchorKey] === true ? TIP_FLOOR_SOURCES.LIVE : TIP_FLOOR_SOURCES.FIXED;

  // 5. Exact base signature fee + CU priority fee
  const feeBreakdown = computeSolanaTxFeeLamports({
    signatureCount: sigs,
    computeUnits: cu,
    microLamportsPerCu: prioPrice,
  });
  if (!feeBreakdown.ok) {
    return reject(feeBreakdown.reason, "Solana transaction fee computation failed", {
      computeUnits: cu,
    });
  }

  const feeFields = {
    signatureCount: feeBreakdown.signatureCount,
    computeUnits: feeBreakdown.computeUnits,
    microLamportsPerCu: feeBreakdown.microLamportsPerCu,
    baseSignatureFeeLamports: feeBreakdown.baseSignatureFeeLamports,
    priorityFeeLamports: feeBreakdown.priorityFeeLamports,
    totalTxFeeLamports: feeBreakdown.totalTxFeeLamports,
  };

  if (gross <= 0n) {
    return reject("NON_POSITIVE_GROSS_PROFIT", `grossProfitLamports (${gross}) <= 0`, {
      grossProfitLamports: gross,
      ...feeFields,
    });
  }

  const preTipSurplusLamports = gross - feeBreakdown.totalTxFeeLamports;
  if (preTipSurplusLamports <= 0n) {
    return reject(
      "NEGATIVE_EV_AFTER_TX_FEES",
      `Gross profit (${gross}) does not cover base+priority fees (${feeBreakdown.totalTxFeeLamports})`,
      {
        grossProfitLamports: gross,
        preTipSurplusLamports,
        ...feeFields,
      },
    );
  }

  // 6. Tip caps from maxTipShareBp and minProfitLamports
  const tipFloorAnchorLamports = maxBigInt(minTip, floorAnchorLamports);
  const maxTipByShareLamports = mulDivDown(preTipSurplusLamports, maxShareBp, BPS);
  const maxTipByProfitLamports = preTipSurplusLamports - minProfit;
  // Live floor above the ceiling: bid the ceiling (never below minTip; if the ceiling is below minTip the fixed floors
  // refuse too, so the checks below still refuse it).
  const liveCeilingLamports = minBigInt(maxTipByShareLamports, maxTipByProfitLamports);
  const belowFloor = anchorSource === TIP_FLOOR_SOURCES.LIVE && tipFloorAnchorLamports > liveCeilingLamports && liveCeilingLamports >= minTip;
  const requiredTipFloorLamports = belowFloor ? liveCeilingLamports : tipFloorAnchorLamports;

  if (maxTipByProfitLamports < minTip) {
    return reject(
      "BELOW_MIN_PROFIT_BEFORE_TIP_FLOOR",
      `Pre-tip surplus (${preTipSurplusLamports}) cannot satisfy minProfit (${minProfit}) + minTip (${minTip})`,
      {
        grossProfitLamports: gross,
        preTipSurplusLamports,
        requiredTipFloorLamports,
        ...feeFields,
      },
    );
  }

  if (requiredTipFloorLamports > maxTipByShareLamports) {
    return reject(
      "TIP_FLOOR_EXCEEDS_MAX_SHARE_CAP",
      `Required tip floor (${requiredTipFloorLamports}) exceeds maxTipShareBp (${maxShareBp} bp -> ${maxTipByShareLamports} lamports)`,
      {
        grossProfitLamports: gross,
        preTipSurplusLamports,
        requiredTipFloorLamports,
        maxTipByShareLamports,
        ...feeFields,
      },
    );
  }

  if (requiredTipFloorLamports > maxTipByProfitLamports) {
    return reject(
      "TIP_FLOOR_BREACHES_MIN_PROFIT",
      `Required tip floor (${requiredTipFloorLamports}) leaves less than minProfitLamports (${minProfit})`,
      {
        grossProfitLamports: gross,
        preTipSurplusLamports,
        requiredTipFloorLamports,
        maxTipByProfitLamports,
        ...feeFields,
      },
    );
  }

  const hardTipCeilingLamports = minBigInt(maxTipByShareLamports, maxTipByProfitLamports);
  const desiredTipByTargetLamports = mulDivDown(preTipSurplusLamports, targetShareBp, BPS);
  const optimalTipLamports = minBigInt(
    hardTipCeilingLamports,
    maxBigInt(requiredTipFloorLamports, desiredTipByTargetLamports),
  );

  const netProfitLamports = preTipSurplusLamports - optimalTipLamports;
  const effectiveTipShareBp = mulDivUp(optimalTipLamports, BPS, preTipSurplusLamports);

  // Final defensive invariant checks
  if (netProfitLamports < minProfit || netProfitLamports <= 0n) {
    return reject(
      "NET_PROFIT_BELOW_MINIMUM",
      `netProfitLamports (${netProfitLamports}) < minProfitLamports (${minProfit})`,
      {
        grossProfitLamports: gross,
        preTipSurplusLamports,
        optimalTipLamports,
        netProfitLamports,
        effectiveTipShareBp,
        ...feeFields,
      },
    );
  }
  if (effectiveTipShareBp > maxShareBp) {
    return reject(
      "TIP_SHARE_EXCEEDS_CAP",
      `effectiveTipShareBp (${effectiveTipShareBp}) > maxTipShareBp (${maxShareBp})`,
      {
        grossProfitLamports: gross,
        preTipSurplusLamports,
        optimalTipLamports,
        effectiveTipShareBp,
        ...feeFields,
      },
    );
  }

  const netProfitUsdMicros = lamportsToUsdMicrosDown(netProfitLamports, solPx);
  const grossProfitUsdMicros = lamportsToUsdMicrosDown(gross, solPx);
  const totalCostLamports = feeBreakdown.totalTxFeeLamports + optimalTipLamports;
  const jitoTipAccount = selectJitoTipAccount(tipAccountSeed);

  return {
    executable: true,
    reason: "OK",
    detail: "Jito atomic bundle EV with modeled zero revert burn",
    zeroRevertBurnVerified: false,
    revertTipBurnLamports: 0n,
    atomicTipPlacement: "IN_BUNDLE_ATOMIC_V0_TX",
    urgencyTier: tier,
    tipFloorCurveLamports: curve,
    tipFloorSource: floorSource,
    tipFloorAnchorSource: anchorSource,
    tipFloorAnchorLamports,
    requiredTipFloorLamports,
    belowFloor,
    computeUnits: cu,
    maxTxComputeUnits: SOL_MAX_TX_COMPUTE_UNITS,
    signatureCount: sigs,
    microLamportsPerCu: prioPrice,
    baseSignatureFeeLamports: feeBreakdown.baseSignatureFeeLamports,
    priorityFeeLamports: feeBreakdown.priorityFeeLamports,
    totalTxFeeLamports: feeBreakdown.totalTxFeeLamports,
    grossProfitLamports: gross,
    grossProfitSol: formatLamportsAsSol(gross),
    grossProfitUsdMicros,
    grossProfitUsd: formatUsdMicros(grossProfitUsdMicros),
    preTipSurplusLamports,
    optimalTipLamports,
    optimalTipSol: formatLamportsAsSol(optimalTipLamports),
    maxTipShareBp: maxShareBp,
    effectiveTipShareBp,
    totalCostLamports,
    netProfitLamports,
    netProfitSol: formatLamportsAsSol(netProfitLamports),
    netProfitUsdMicros,
    netProfitUsd: formatUsdMicros(netProfitUsdMicros),
    minProfitLamports: minProfit,
    jitoTipAccount,
    slotLag: slotCheck ? slotCheck.slotLag : null,
  };
}

/**
 * Independent verifier for any evaluated bundle plan (checks zero-revert-burn, CU cap,
 * tip share cap, Drift blocklist, and strictly positive net EV).
 */
export function verifyBundleEv(plan, { maxTipShareBp = DEFAULT_MAX_TIP_SHARE_BP } = {}) {
  if (!plan || typeof plan !== "object") {
    return { ok: false, reason: "MISSING_BUNDLE_PLAN" };
  }
  const venueFields = [plan.protocol, plan.dexVenue, plan.flashProvider, plan.swapVenue];
  for (const v of venueFields) {
    if (isBlockedProtocol(v)) {
      return { ok: false, reason: "BLOCKED_PROTOCOL_DRIFT" };
    }
  }
  const jito = plan.jito ?? plan;
  if (!jito.executable) {
    return { ok: false, reason: jito.reason || "BUNDLE_NOT_EXECUTABLE" };
  }
  try {
    const cu = toStrictBigInt(jito.computeUnits, "computeUnits", { min: 1n });
    const burn = toStrictBigInt(jito.revertTipBurnLamports, "revertTipBurnLamports", { min: 0n });
    const net = toStrictBigInt(jito.netProfitLamports, "netProfitLamports");
    const minP = toStrictBigInt(jito.minProfitLamports ?? 1n, "minProfitLamports", { min: 1n });
    const shareBp = toStrictBigInt(jito.effectiveTipShareBp, "effectiveTipShareBp", { min: 0n });
    const capBp = toStrictBigInt(maxTipShareBp, "maxTipShareBp", { min: 1n, max: 9_500n });

    if (cu > SOL_MAX_TX_COMPUTE_UNITS) return { ok: false, reason: "CU_LIMIT_EXCEEDED" };
    if (burn !== 0n || jito.atomicTipPlacement !== "IN_BUNDLE_ATOMIC_V0_TX") {
      return { ok: false, reason: "ZERO_REVERT_BURN_MODEL_INVALID" };
    }
    if (net <= 0n || net < minP) return { ok: false, reason: "NET_PROFIT_BELOW_MINIMUM" };
    if (shareBp > capBp) return { ok: false, reason: "TIP_SHARE_EXCEEDS_CAP" };
    return { ok: true, reason: "OK" };
  } catch (err) {
    return { ok: false, reason: "INVALID_BUNDLE_PLAN_FIELDS", detail: errText(err, 160) };
  }
}

/**
 * Applies the absolute per-bundle tip ceiling (`SOL_JITO_MAX_TIP_LAMPORTS`, SOLJITO-6) to a calibrated (executable) bid:
 * the tip only goes down, so net profit only goes up and the share only shrinks. Every scanner that produces a tip calls it.
 * A ceiling below the tip floor the bid was anchored to:
 *   - fixed floor (operator env): refuses `TIP_CAP_BELOW_TIP_FLOOR` (unchanged; the operator set both numbers);
 *   - live floor (Jito's published percentiles, W68 PR #748 P1-2): bids the ceiling and marks `belowFloor` (a bundle
 *     that does not land costs nothing, so a capped underbid beats a refusal).
 */
export function applyAbsoluteTipCap(jito, maxTipLamports, solPriceUsdMicros = DEFAULT_SOL_PRICE_USD_MICROS) {
  if (maxTipLamports === null || maxTipLamports === undefined) return { ok: true, jito, capped: false };
  let cap;
  try {
    cap = toStrictBigInt(maxTipLamports, "maxTipLamports", { min: JITO_MIN_TIP_LAMPORTS });
  } catch (err) {
    return { ok: false, reason: "INVALID_TIP_CAP", detail: errText(err, 120) };
  }
  if (jito.optimalTipLamports <= cap) return { ok: true, jito, capped: false };
  const floor = jito.requiredTipFloorLamports ?? JITO_MIN_TIP_LAMPORTS;
  // #822 r5: only an anchor the live feed strictly lowered may bid under it (absent = fixed: refuse)
  const live = jito.tipFloorAnchorSource === TIP_FLOOR_SOURCES.LIVE;
  if (cap < floor && !live) {
    return { ok: false, reason: "TIP_CAP_BELOW_TIP_FLOOR", detail: `maxTipLamports (${cap}) < tip floor (${floor})` };
  }
  const net = jito.preTipSurplusLamports - cap;
  const netUsdMicros = mulDivDown(net, solPriceUsdMicros, LAMPORTS_PER_SOL);
  const anchor = jito.tipFloorAnchorLamports ?? floor;
  return {
    ok: true,
    capped: true,
    jito: {
      ...jito,
      optimalTipLamports: cap,
      optimalTipSol: formatLamportsAsSol(cap),
      totalCostLamports: jito.totalTxFeeLamports + cap,
      netProfitLamports: net,
      netProfitSol: formatLamportsAsSol(net),
      netProfitUsdMicros: netUsdMicros,
      netProfitUsd: formatUsdMicros(netUsdMicros),
      effectiveTipShareBp: mulDivUp(cap, BPS, jito.preTipSurplusLamports),
      tipCappedFromLamports: jito.optimalTipLamports,
      belowFloor: jito.belowFloor === true || cap < anchor,
    },
  };
}
