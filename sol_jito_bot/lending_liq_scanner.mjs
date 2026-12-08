/**
 * APEX Wave 19-A — Solana Lending Liquidation Scanner (Kamino Lend / MarginFi / Save).
 *
 * Strictly Verified Healthy Venues ONLY:
 *   - Kamino Lend (`klend`)
 *   - MarginFi V2 (`marginfi`)
 *   - Save / ex-Solend (`save`)
 *
 * NON-NEGOTIABLE PROTOCOL BLOCKLIST:
 *   - Drift (`drift`, `drift_v2`, program `dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH`)
 *     is explicitly blocked fail-closed ($285M exploit exclusion) in lending, flash-loan,
 *     and collateral-unwind DEX legs.
 *
 * Atomic Single v0 Transaction + ALT Blueprint:
 *   1. ComputeBudget (limit <= 1,400,000 CU, priority fee)
 *   2. Flash-borrow debt asset (Kamino / MarginFi / Save)
 *   3. Liquidate unhealthy obligation (`debt * 10_000 >= collateral * liqThresholdBp`)
 *   4. Swap seized collateral -> debt asset on verified DEX (Orca / Raydium / Meteora / Phoenix)
 *   5. Flash-repay principal + flash fee
 *   6. Profit assertion + Jito tip transfer (0 lamports burned on revert)
 */

import {
  BPS,
  DEFAULT_MAX_SLOT_LAG,
  SOL_MAX_TX_COMPUTE_UNITS,
  checkSlotFreshness,
  errText,
  formatUsdMicros,
  findBlockedProtocolPath,
  isBlockedProtocol,
  minBigInt,
  mulDivDown,
  mulDivUp,
  toStrictBigInt,
  usdMicrosToLamportsDown,
} from "./sol_rpc_safety.mjs";
import {
  DEFAULT_SOL_PRICE_USD_MICROS,
  TIP_FLOOR_SOURCES,
  URGENCY_TIERS,
  applyAbsoluteTipCap,
  calibrateJitoBundleBid,
  verifyBundleEv,
} from "./jito_tip_engine.mjs";

export const VERIFIED_LENDING_PROTOCOLS = Object.freeze({
  klend: Object.freeze({
    id: "klend",
    name: "Kamino Lend",
    programId: "KLend2g3cP87fffoy8q1mQqGKjrxjC8boSyAYavgmjD",
    defaultCloseFactorBp: 2_000n, // 20% standard Kamino liquidation close factor
    defaultLiqBonusBp: 500n, // 5% standard bonus
    defaultProtocolFeeBp: 0n,
    defaultFlashFeeBp: 1n, // 0.01% flash borrow fee
    estimatedCu: 420_000n,
  }),
  marginfi: Object.freeze({
    id: "marginfi",
    name: "MarginFi V2",
    programId: "MFv2hWf31Z9kbCa1snEPYctwafyhdvnV7FZnsebVacA",
    defaultCloseFactorBp: 5_000n,
    defaultLiqBonusBp: 500n, // 5% total penalty (2.5% liquidator + 2.5% insurance fund -> 5000 bp share)
    defaultProtocolFeeBp: 5_000n, // 50% of the liquidation bonus goes to MarginFi insurance fund
    defaultFlashFeeBp: 0n, // 0 bps native MarginFi flash loan
    estimatedCu: 480_000n,
  }),
  save: Object.freeze({
    id: "save",
    name: "Save (ex-Solend)",
    programId: "So1endDq2YkqhipRh3WViPa8hdiSpxWy6z3Z6tMCpAo",
    defaultCloseFactorBp: 2_000n,
    defaultLiqBonusBp: 500n,
    defaultProtocolFeeBp: 1_000n, // 10% host/protocol cut of liquidation bonus
    defaultFlashFeeBp: 3n, // 0.03% Save flash loan fee
    estimatedCu: 390_000n,
  }),
});

export const VERIFIED_UNWIND_DEX_VENUES = Object.freeze(
  new Set([
    "orca_whirlpool",
    "raydium_clmm",
    "meteora_dlmm",
    "phoenix",
    "sanctum_infinity",
  ]),
);

export const VERIFIED_FLASH_PROVIDERS = Object.freeze(new Set(["klend", "marginfi", "save"]));

// -----------------------------------------------------------------------------
// Kamino Lend (klend) reserve flash-loan fee accounting (Wave 27 PR 1)
//
// 0 bp is reserved STRICTLY for verified MarginFi V2 native flash loans. A Kamino flash loan always
// pays the reserve's own `flashLoanFeeSf` (a u64 fixed-point fraction with 60 fractional bits, i.e.
// fee_rate = flashLoanFeeSf / 2^60) plus, where a referrer applies, a `referralFeeBps` share of that
// fee. Every division here is a CEILING (`mulDivUp`) so cost is never under-estimated.
//
// Conservative modelling choices (documented, deliberate):
//   - referral fee is ADDED on top of the protocol fee (an upper bound; klend carves the referral
//     share out of the borrow fee, so real cost <= this model, never above);
//   - a non-zero fee is charged at least 1 raw unit (the klend minimum), 2 with a referral;
//   - `flashLoanFeeSf === u64::MAX` is klend's "flash loans disabled" sentinel -> fail closed;
//   - when the reserve fee has NOT been decoded, the assumed fee is KAMINO_ASSUMED_FLASH_FEE_BP and
//     is NEVER 0. A decoded `flashLoanFeeSf` of exactly 0 is accepted as verified on-chain fact.
// Decoding the raw reserve account bytes is the caller's job; this module takes the decoded values.
// -----------------------------------------------------------------------------

export const KAMINO_MAIN_MARKET = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF";
export const KAMINO_FRACTION_BITS = 60n;
export const KAMINO_FRACTION_ONE = 1n << KAMINO_FRACTION_BITS;
export const KAMINO_U64_MAX = (1n << 64n) - 1n;
export const KAMINO_FLASH_LOANS_DISABLED_SF = KAMINO_U64_MAX;
/** Conservative stand-in used only when the reserve's flashLoanFeeSf has not been decoded. */
export const KAMINO_ASSUMED_FLASH_FEE_BP = 1n;

/** Converts a decoded `flashLoanFeeSf` to its exact basis-point CEILING (diagnostics only). */
export function kaminoFlashFeeSfToBpCeil(flashLoanFeeSf) {
  const sf = toStrictBigInt(flashLoanFeeSf, "flashLoanFeeSf", { min: 0n, max: KAMINO_U64_MAX });
  return mulDivUp(sf, BPS, KAMINO_FRACTION_ONE);
}

/** Smallest `flashLoanFeeSf` whose rate is >= `bp` basis points (test / fixture helper). */
export function kaminoFlashFeeSfFromBp(bp) {
  const b = toStrictBigInt(bp, "bp", { min: 0n, max: BPS });
  return mulDivUp(b, KAMINO_FRACTION_ONE, BPS);
}

/**
 * Exact BigInt Kamino flash-loan fee in raw units of the borrowed asset.
 *
 * @param {object} p
 * @param {bigint|number|string} p.amount           borrowed raw units (> 0)
 * @param {bigint|number|string|null} [p.flashLoanFeeSf] decoded reserve fee (u64, 2^60 scale); null = not decoded
 * @param {bigint|number|string} [p.referralFeeBps]     decoded referral share of the fee in bp (0..10000)
 * @param {bigint|number|string} [p.assumedFeeBp]       fallback bp (1..500) used ONLY when flashLoanFeeSf is null
 * @returns {{ok:true, protocolFee:bigint, referralFee:bigint, totalFee:bigint, effectiveFeeBpCeil:bigint,
 *            source:string, flashLoanFeeSf:(bigint|null), referralFeeBps:bigint}
 *          | {ok:false, reason:string, detail:string}}
 */
export function computeKaminoFlashFee({
  amount,
  flashLoanFeeSf = null,
  referralFeeBps = 0n,
  assumedFeeBp = KAMINO_ASSUMED_FLASH_FEE_BP,
} = {}) {
  let amt;
  let referral;
  let assumedBp;
  let sf = null;
  try {
    amt = toStrictBigInt(amount, "amount", { min: 1n });
    // The undecoded fallback can never be 0 bp: Kamino is not a 0 bp venue.
    assumedBp = toStrictBigInt(assumedFeeBp, "assumedFeeBp", { min: 1n, max: 500n });
    referral = toStrictBigInt(referralFeeBps ?? 0n, "referralFeeBps", { min: 0n, max: BPS });
    if (flashLoanFeeSf !== null && flashLoanFeeSf !== undefined) {
      sf = toStrictBigInt(flashLoanFeeSf, "flashLoanFeeSf", { min: 0n, max: KAMINO_U64_MAX });
    }
  } catch (err) {
    return { ok: false, reason: "INVALID_KAMINO_FEE_INPUT", detail: errText(err, 160) };
  }

  let protocolFee;
  let source;
  if (sf === null) {
    protocolFee = maxOne(mulDivUp(amt, assumedBp, BPS));
    source = "ASSUMED_CONSERVATIVE_BP";
  } else if (sf === KAMINO_FLASH_LOANS_DISABLED_SF) {
    return {
      ok: false,
      reason: "KAMINO_FLASH_LOANS_DISABLED",
      detail: "reserve flashLoanFeeSf is the u64::MAX disabled sentinel",
    };
  } else if (sf === 0n) {
    protocolFee = 0n;
    source = "DECODED_RESERVE_ZERO";
  } else {
    protocolFee = maxOne(mulDivUp(amt, sf, KAMINO_FRACTION_ONE));
    source = "DECODED_RESERVE";
  }
  const referralFee = protocolFee === 0n || referral === 0n ? 0n : maxOne(mulDivUp(protocolFee, referral, BPS));
  const totalFee = protocolFee + referralFee;
  // Compare the modeled rate before token-unit rounding. Accept the canonical SF encoding of 1 bp.
  const feeScale = KAMINO_FRACTION_ONE * BPS;
  const rate = (sf ?? kaminoFlashFeeSfFromBp(assumedBp)) * (BPS + referral);
  const maxRate = kaminoFlashFeeSfFromBp(1n) * BPS;
  const uncappedFeeRatePpm = mulDivUp(rate, 1_000_000n, feeScale);
  const withinFeeCeiling = rate <= maxRate;
  return {
    ok: true,
    protocolFee,
    referralFee,
    totalFee,
    effectiveFeeBpCeil: mulDivUp(totalFee, BPS, amt),
    uncappedFeeRatePpm,
    withinFeeCeiling,
    source,
    flashLoanFeeSf: sf,
    referralFeeBps: referral,
  };
}

function maxOne(v) {
  return v < 1n ? 1n : v;
}

/**
 * Evaluates a single Solana lending liquidation candidate using exact BigInt arithmetic.
 * Fails closed on Drift venues, unverified protocols, stale slots, healthy obligations,
 * CU overflow (> 1,400,000), or negative/insufficient Jito net EV.
 */
export function evaluateLendingLiquidation(obligation, jitoConfig = {}) {
  const obligationId = String(obligation?.obligationId ?? "unknown-obligation");
  const rawProtocol = String(obligation?.protocol ?? "").trim();
  const protocolKey = rawProtocol.toLowerCase();
  const flashProvider = String(obligation?.flashProvider ?? protocolKey).trim().toLowerCase();
  const swapVenue = String(obligation?.swapVenue ?? "orca_whirlpool").trim().toLowerCase();

  const reject = (reason, detail = "", extra = {}) => ({
    kind: "SOL_LENDING_LIQUIDATION",
    obligationId,
    protocol: rawProtocol || "<missing>",
    flashProvider,
    swapVenue,
    executable: false,
    blocked: false,
    reason,
    detail,
    revertTipBurnLamports: 0n,
    netProfitLamports: 0n,
    netProfitSol: "0",
    netProfitUsdMicros: 0n,
    netProfitUsd: "0",
    ...extra,
  });

  // 1. NON-NEGOTIABLE DRIFT BLOCKLIST CHECK (across protocol, programId, flashProvider, swapVenue)
  const blockCandidates = [
    ["protocol", rawProtocol],
    ["programId", obligation?.programId],
    ["flashProvider", obligation?.flashProvider],
    ["swapVenue", obligation?.swapVenue],
  ];
  for (const [field, val] of blockCandidates) {
    if (isBlockedProtocol(val)) {
      return reject(
        "BLOCKED_PROTOCOL_DRIFT",
        `Rejected fail-closed: Drift ($285M exploit blocklist) detected in ${field} (${String(val)})`,
        { blocked: true, blockedField: field },
      );
    }
  }

  // 1b. Hard Line 5: the same refusal for Drift's staked SOL (dSOL) and for Drift named anywhere else in the obligation:
  //     collateral / debt symbols and mints (text or raw bytes), reserve and lookup-table addresses, and every program id,
  //     account and instruction-data payload of a supplied `execution` block.
  const namedField = ["collateralSymbol", "collateralMint", "collateralAsset", "debtSymbol", "debtMint", "debtAsset"].find((f) =>
    isBlockedProtocol(obligation?.[f]),
  );
  const blockedPath = namedField ?? findBlockedProtocolPath(obligation);
  if (blockedPath != null) {
    return reject("BLOCKED_PROTOCOL_DRIFT", `Rejected fail-closed: Drift / Drift's dSOL (Hard Line 5) found in ${blockedPath}`, {
      blocked: true,
      blockedField: blockedPath,
    });
  }

  // 2. Strict allowlist verification for lending protocol, flash provider, and unwind DEX
  // Own keys only: a prototype name ("constructor", "__proto__") must never pass as a verified lending protocol.
  const protoMeta = Object.hasOwn(VERIFIED_LENDING_PROTOCOLS, protocolKey) ? VERIFIED_LENDING_PROTOCOLS[protocolKey] : null;
  if (!protoMeta) {
    return reject(
      "UNVERIFIED_LENDING_PROTOCOL",
      `Protocol '${rawProtocol}' is not in verified allowlist (klend, marginfi, save)`,
    );
  }
  if (!VERIFIED_FLASH_PROVIDERS.has(flashProvider)) {
    return reject(
      "UNVERIFIED_FLASH_PROVIDER",
      `Flash provider '${flashProvider}' is not in verified allowlist (klend, marginfi, save)`,
    );
  }
  if (!VERIFIED_UNWIND_DEX_VENUES.has(swapVenue)) {
    return reject(
      "UNVERIFIED_SWAP_VENUE",
      `Collateral unwind venue '${swapVenue}' is not in verified DEX allowlist`,
    );
  }

  // 3. Slot freshness gate (fail-closed)
  const slotCheck = checkSlotFreshness({
    dataSlot: obligation?.dataSlot,
    currentSlot: obligation?.currentSlot ?? jitoConfig.currentSlot,
    maxSlotLag: obligation?.maxSlotLag ?? jitoConfig.maxSlotLag ?? DEFAULT_MAX_SLOT_LAG,
    label: "obligation.dataSlot",
  });
  if (!slotCheck.ok) {
    return reject(slotCheck.reason, slotCheck.detail, { slotLag: slotCheck.slotLag });
  }

  // 4. Exact BigInt validation of obligation & execution parameters
  let collateralUsdMicros;
  let debtUsdMicros;
  let liqThresholdBp;
  let closeFactorBp;
  let liqBonusBp;
  let protocolFeeBp;
  let flashFeeBp;
  let kaminoReserve = null;
  let swapFeeBp;
  let priceImpactBp;
  let slippageBufferBp;
  let maxRepayUsdMicros;
  let solPriceUsdMicros;
  let computeUnits;
  try {
    collateralUsdMicros = toStrictBigInt(
      obligation?.collateralValueUsdMicros,
      "collateralValueUsdMicros",
      { min: 1n },
    );
    debtUsdMicros = toStrictBigInt(obligation?.debtValueUsdMicros, "debtValueUsdMicros", {
      min: 1n,
    });
    liqThresholdBp = toStrictBigInt(obligation?.liqThresholdBp, "liqThresholdBp", {
      min: 1n,
      max: BPS,
    });
    closeFactorBp = toStrictBigInt(
      obligation?.closeFactorBp ?? protoMeta.defaultCloseFactorBp,
      "closeFactorBp",
      { min: 1n, max: BPS },
    );
    liqBonusBp = toStrictBigInt(
      obligation?.liqBonusBp ?? protoMeta.defaultLiqBonusBp,
      "liqBonusBp",
      { min: 1n, max: 2_500n },
    );
    protocolFeeBp = toStrictBigInt(
      obligation?.protocolLiqFeeBp ?? protoMeta.defaultProtocolFeeBp,
      "protocolLiqFeeBp",
      { min: 0n, max: BPS },
    );
    // The default flash fee belongs to the FLASH provider, not to the protocol being liquidated
    // (a MarginFi liquidation funded by a Kamino flash loan must not inherit MarginFi's 0 bp).
    flashFeeBp = toStrictBigInt(
      obligation?.flashFeeBp ?? VERIFIED_LENDING_PROTOCOLS[flashProvider].defaultFlashFeeBp,
      "flashFeeBp",
      { min: 0n, max: 500n },
    );
    if (flashProvider === "klend" && obligation?.kaminoReserve != null) {
      const kr = obligation.kaminoReserve;
      if (kr.lendingMarket != null && String(kr.lendingMarket) !== KAMINO_MAIN_MARKET) {
        return reject(
          "UNVERIFIED_KAMINO_MARKET",
          `Kamino reserve market '${String(kr.lendingMarket).slice(0, 48)}' is not the verified Main Market`,
        );
      }
      kaminoReserve = {
        flashLoanFeeSf: toStrictBigInt(kr.flashLoanFeeSf, "kaminoReserve.flashLoanFeeSf", {
          min: 0n,
          max: KAMINO_U64_MAX,
        }),
        referralFeeBps: toStrictBigInt(kr.referralFeeBps ?? 0n, "kaminoReserve.referralFeeBps", {
          min: 0n,
          max: BPS,
        }),
      };
    }
    swapFeeBp = toStrictBigInt(obligation?.swapFeeBp ?? 25n, "swapFeeBp", { min: 0n, max: 500n });
    priceImpactBp = toStrictBigInt(obligation?.priceImpactBp ?? 20n, "priceImpactBp", {
      min: 0n,
      max: 2_500n,
    });
    slippageBufferBp = toStrictBigInt(obligation?.slippageBufferBp ?? 15n, "slippageBufferBp", {
      min: 0n,
      max: 1_000n,
    });
    maxRepayUsdMicros =
      obligation?.maxRepayUsdMicros != null
        ? toStrictBigInt(obligation.maxRepayUsdMicros, "maxRepayUsdMicros", { min: 1n })
        : null;
    solPriceUsdMicros = toStrictBigInt(
      obligation?.solPriceUsdMicros ?? jitoConfig.solPriceUsdMicros ?? DEFAULT_SOL_PRICE_USD_MICROS,
      "solPriceUsdMicros",
      { min: 1n },
    );
    computeUnits = toStrictBigInt(
      obligation?.computeUnits ?? protoMeta.estimatedCu,
      "computeUnits",
      { min: 1n },
    );
  } catch (err) {
    return reject("INVALID_OBLIGATION_INPUT", errText(err, 180));
  }

  if (computeUnits > SOL_MAX_TX_COMPUTE_UNITS) {
    return reject(
      "CU_LIMIT_EXCEEDED",
      `Liquidation tx CU (${computeUnits}) exceeds Solana 1,400,000 CU hard cap`,
      { computeUnits },
    );
  }

  // 5. Exact cross-multiplied LTV / health check (ZERO rounding ambiguity):
  //    Liquidatable iff debt / collateral >= liqThresholdBp / 10_000
  const ltvBp = mulDivDown(debtUsdMicros, BPS, collateralUsdMicros);
  const healthFactorBp = mulDivDown(collateralUsdMicros * liqThresholdBp, 1n, debtUsdMicros);
  const isUnhealthy = debtUsdMicros * BPS >= collateralUsdMicros * liqThresholdBp;
  if (!isUnhealthy) {
    return reject(
      "OBLIGATION_HEALTHY",
      `LTV ${ltvBp} bp is below liquidation threshold ${liqThresholdBp} bp (HF=${healthFactorBp} bp)`,
      {
        ltvBp,
        liqThresholdBp,
        healthFactorBp,
        slotLag: slotCheck.slotLag,
      },
    );
  }

  // 6. Compute bounded liquidation repay size, seized collateral, protocol bonus cut, DEX unwind & flash fee
  const closeCappedRepay = mulDivDown(debtUsdMicros, closeFactorBp, BPS);
  const collateralCappedRepay = mulDivDown(collateralUsdMicros, BPS, BPS + liqBonusBp);
  let repayUsdMicros = minBigInt(closeCappedRepay, collateralCappedRepay);
  if (maxRepayUsdMicros !== null) {
    repayUsdMicros = minBigInt(repayUsdMicros, maxRepayUsdMicros);
  }
  if (repayUsdMicros <= 0n) {
    return reject("ZERO_REPAY_SIZE", "Bounded repay size is zero");
  }

  const grossBonusUsdMicros = mulDivDown(repayUsdMicros, liqBonusBp, BPS);
  const seizedCollateralUsdMicros = repayUsdMicros + grossBonusUsdMicros;
  const protocolCutUsdMicros = mulDivUp(grossBonusUsdMicros, protocolFeeBp, BPS);
  const swapInputUsdMicros = seizedCollateralUsdMicros - protocolCutUsdMicros;

  const totalSwapFrictionBp = swapFeeBp + priceImpactBp + slippageBufferBp;
  if (totalSwapFrictionBp >= BPS) {
    return reject(
      "EXCESSIVE_SWAP_FRICTION",
      `Swap friction (${totalSwapFrictionBp} bp) >= 10,000 bp`,
    );
  }

  const swapOutputUsdMicros = mulDivDown(swapInputUsdMicros, BPS - totalSwapFrictionBp, BPS);
  let flashFeeUsdMicros;
  let kaminoFlash = null;
  if (flashProvider === "klend") {
    if (kaminoReserve === null && flashFeeBp === 0n) {
      return reject(
        "KAMINO_ZERO_FLASH_FEE_UNVERIFIED",
        "Kamino flash loans are never assumed 0 bp; supply the decoded reserve flashLoanFeeSf (0 bp is reserved for MarginFi V2)",
      );
    }
    kaminoFlash = computeKaminoFlashFee({
      amount: repayUsdMicros,
      flashLoanFeeSf: kaminoReserve?.flashLoanFeeSf ?? null,
      referralFeeBps: kaminoReserve?.referralFeeBps ?? 0n,
      assumedFeeBp: flashFeeBp > 0n ? flashFeeBp : KAMINO_ASSUMED_FLASH_FEE_BP,
    });
    if (!kaminoFlash.ok) {
      return reject(kaminoFlash.reason, kaminoFlash.detail, { slotLag: slotCheck.slotLag });
    }
    if (!kaminoFlash.withinFeeCeiling) return reject("KAMINO_FLASH_FEE_EXCEEDS_1BP_CEILING", "Reserve fee exceeds one basis point");
    flashFeeUsdMicros = kaminoFlash.totalFee;
  } else {
    flashFeeUsdMicros = mulDivUp(repayUsdMicros, flashFeeBp, BPS);
  }
  const flashRepayTotalUsdMicros = repayUsdMicros + flashFeeUsdMicros;
  const grossProfitUsdMicros = swapOutputUsdMicros - flashRepayTotalUsdMicros;

  if (grossProfitUsdMicros <= 0n) {
    return reject(
      "NEGATIVE_GROSS_UNWIND_SPREAD",
      `Unwind output ($${formatUsdMicros(swapOutputUsdMicros)}) <= flash repay ($${formatUsdMicros(flashRepayTotalUsdMicros)})`,
      {
        ltvBp,
        liqThresholdBp,
        healthFactorBp,
        repayUsdMicros,
        seizedCollateralUsdMicros,
        protocolCutUsdMicros,
        flashFeeUsdMicros,
        grossProfitUsdMicros,
        slotLag: slotCheck.slotLag,
      },
    );
  }

  const grossProfitLamports = usdMicrosToLamportsDown(grossProfitUsdMicros, solPriceUsdMicros);

  // 7. Calibrate Jito tip-floor auction, priority fee, CU cap & minimum profit gate
  const calibrated = calibrateJitoBundleBid({
    grossProfitLamports,
    computeUnits,
    microLamportsPerCu: obligation?.microLamportsPerCu ?? jitoConfig.microLamportsPerCu ?? 25_000n,
    signatureCount: obligation?.signatureCount ?? 1n,
    tipFloorP50Lamports: jitoConfig.tipFloorP50Lamports ?? 10_000n,
    tipFloorP75Lamports: jitoConfig.tipFloorP75Lamports ?? 50_000n,
    tipFloorP95Lamports: jitoConfig.tipFloorP95Lamports ?? 250_000n,
    urgencyTier: obligation?.urgencyTier ?? jitoConfig.urgencyTier ?? URGENCY_TIERS.COMPETITIVE,
    targetTipShareBp: jitoConfig.targetTipShareBp ?? 5_000n,
    maxTipShareBp: jitoConfig.maxTipShareBp ?? 7_500n,
    minProfitLamports: jitoConfig.minProfitLamports ?? 50_000n,
    solPriceUsdMicros,
    dataSlot: slotCheck.dataSlot,
    currentSlot: slotCheck.currentSlot,
    maxSlotLag: slotCheck.maxSlotLag,
    tipAccountSeed: slotCheck.currentSlot,
    tipFloorSource: jitoConfig.tipFloorSource ?? TIP_FLOOR_SOURCES.FIXED,
    liveTipFloorLowered: jitoConfig.liveTipFloorLowered ?? null,
  });

  if (!calibrated.executable) {
    return reject(calibrated.reason, calibrated.detail, {
      ltvBp,
      liqThresholdBp,
      healthFactorBp,
      repayUsdMicros,
      grossProfitUsdMicros,
      grossProfitLamports,
      jito: calibrated,
      slotLag: slotCheck.slotLag,
    });
  }
  // W68 PR #748 P1-1: the absolute per-bundle tip ceiling (SOL_JITO_MAX_TIP_LAMPORTS) applies to liquidations too.
  const tipCap = applyAbsoluteTipCap(calibrated, jitoConfig.maxTipLamports ?? null, solPriceUsdMicros);
  if (!tipCap.ok) {
    return reject(tipCap.reason, tipCap.detail, {
      ltvBp,
      liqThresholdBp,
      healthFactorBp,
      repayUsdMicros,
      grossProfitUsdMicros,
      grossProfitLamports,
      jito: calibrated,
      slotLag: slotCheck.slotLag,
    });
  }
  const jito = tipCap.jito;

  const atomicV0Plan = {
    txVersion: "v0",
    usesAddressLookupTable: true,
    altCount: Array.isArray(obligation?.altAddresses) ? obligation.altAddresses.length : 1,
    computeUnits,
    zeroRevertBurnVerified: false,
    revertTipBurnLamports: 0n,
    instructions: [
      { step: 1, program: "ComputeBudget111111111111111111111111111111", op: "setComputeUnitLimit", computeUnits },
      { step: 2, program: "ComputeBudget111111111111111111111111111111", op: "setComputeUnitPrice", microLamportsPerCu: jito.microLamportsPerCu },
      { step: 3, program: VERIFIED_LENDING_PROTOCOLS[flashProvider].programId, op: "flashBorrow", venue: flashProvider, debtAsset: obligation?.debtAsset || "USDC", repayUsdMicros },
      { step: 4, program: protoMeta.programId, op: "liquidateObligation", venue: protocolKey, obligationId, collateralAsset: obligation?.collateralAsset || "SOL" },
      { step: 5, program: swapVenue, op: "swapExactIn", collateralAsset: obligation?.collateralAsset || "SOL", debtAsset: obligation?.debtAsset || "USDC" },
      { step: 6, program: VERIFIED_LENDING_PROTOCOLS[flashProvider].programId, op: "flashRepay", venue: flashProvider, flashFeeUsdMicros },
      { step: 7, program: "11111111111111111111111111111111", op: "jitoTipTransferAtomic", tipAccount: jito.jitoTipAccount, tipLamports: jito.optimalTipLamports },
    ],
  };

  const result = {
    kind: "SOL_LENDING_LIQUIDATION",
    obligationId,
    protocol: protocolKey,
    protocolName: protoMeta.name,
    programId: protoMeta.programId,
    flashProvider,
    swapVenue,
    collateralAsset: String(obligation?.collateralAsset ?? "SOL"),
    debtAsset: String(obligation?.debtAsset ?? "USDC"),
    executable: true,
    blocked: false,
    reason: "OK",
    detail: "Atomic flash-liquidation + Jito bundle EV verified",
    ltvBp,
    liqThresholdBp,
    healthFactorBp,
    repayUsdMicros,
    repayUsd: formatUsdMicros(repayUsdMicros),
    seizedCollateralUsdMicros,
    protocolCutUsdMicros,
    flashFeeUsdMicros,
    flashFeeLamports: usdMicrosToLamportsDown(flashFeeUsdMicros, solPriceUsdMicros),
    flashFeeSource: kaminoFlash ? kaminoFlash.source : "PROVIDER_BP_PARAM",
    kaminoFlash,
    swapOutputUsdMicros,
    grossProfitUsdMicros,
    grossProfitUsd: formatUsdMicros(grossProfitUsdMicros),
    grossProfitLamports,
    netProfitLamports: jito.netProfitLamports,
    netProfitSol: jito.netProfitSol,
    netProfitUsdMicros: jito.netProfitUsdMicros,
    netProfitUsd: jito.netProfitUsd,
    revertTipBurnLamports: 0n,
    slotLag: slotCheck.slotLag,
    jito,
    atomicV0Plan,
  };

  const evCheck = verifyBundleEv(result, { maxTipShareBp: jitoConfig.maxTipShareBp ?? 7_500n });
  if (!evCheck.ok) {
    return reject(evCheck.reason, evCheck.detail || "Bundle EV double-check failed", { jito });
  }

  return result;
}

/**
 * Scans an array of lending obligations across Kamino / MarginFi / Save (blocking Drift).
 */
export function scanLendingLiquidations(obligations = [], jitoConfig = {}) {
  const list = Array.isArray(obligations) ? obligations : [];
  const results = list.map((ob) => evaluateLendingLiquidation(ob, jitoConfig));
  const executable = results
    .filter((r) => r.executable)
    .sort((a, b) => (a.netProfitLamports > b.netProfitLamports ? -1 : a.netProfitLamports < b.netProfitLamports ? 1 : 0));
  const blockedDrift = results.filter((r) => r.reason === "BLOCKED_PROTOCOL_DRIFT");
  return {
    scannedCount: results.length,
    executableCount: executable.length,
    blockedDriftCount: blockedDrift.length,
    skippedCount: results.length - executable.length,
    best: executable[0] || null,
    results,
  };
}

export const SAMPLE_LENDING_OBLIGATIONS = Object.freeze([
  Object.freeze({
    obligationId: "klend-sol-usdc-001",
    protocol: "klend",
    flashProvider: "klend",
    swapVenue: "orca_whirlpool",
    collateralAsset: "SOL",
    debtAsset: "USDC",
    collateralValueUsdMicros: 120_000_000_000n, // $120,000
    debtValueUsdMicros: 103_200_000_000n, // $103,200 (LTV 86.0% >= 85.0%)
    liqThresholdBp: 8_500n,
    closeFactorBp: 2_000n,
    liqBonusBp: 500n,
    protocolLiqFeeBp: 0n,
    flashFeeBp: 1n,
    swapFeeBp: 20n,
    priceImpactBp: 15n,
    slippageBufferBp: 10n,
    computeUnits: 420_000n,
    dataSlot: 310_000_100n,
    currentSlot: 310_000_102n,
  }),
  Object.freeze({
    obligationId: "marginfi-jitosol-usdc-002",
    protocol: "marginfi",
    flashProvider: "marginfi",
    swapVenue: "raydium_clmm",
    collateralAsset: "JitoSOL",
    debtAsset: "USDC",
    collateralValueUsdMicros: 80_000_000_000n, // $80,000
    debtValueUsdMicros: 69_600_000_000n, // $69,600 (LTV 87.0% >= 85.0%)
    liqThresholdBp: 8_500n,
    closeFactorBp: 2_500n,
    liqBonusBp: 500n,
    protocolLiqFeeBp: 5_000n, // MarginFi 50% insurance cut of bonus -> 2.5% net liquidator bonus
    flashFeeBp: 0n,
    swapFeeBp: 15n,
    priceImpactBp: 20n,
    slippageBufferBp: 10n,
    computeUnits: 480_000n,
    dataSlot: 310_000_101n,
    currentSlot: 310_000_102n,
  }),
  Object.freeze({
    obligationId: "save-msol-usdc-003",
    protocol: "save",
    flashProvider: "save",
    swapVenue: "meteora_dlmm",
    collateralAsset: "mSOL",
    debtAsset: "USDC",
    collateralValueUsdMicros: 50_000_000_000n, // $50,000
    debtValueUsdMicros: 43_000_000_000n, // $43,000 (LTV 86.0% >= 85.0%)
    liqThresholdBp: 8_500n,
    closeFactorBp: 2_000n,
    liqBonusBp: 500n,
    protocolLiqFeeBp: 1_000n,
    flashFeeBp: 3n,
    swapFeeBp: 20n,
    priceImpactBp: 18n,
    slippageBufferBp: 10n,
    computeUnits: 390_000n,
    dataSlot: 310_000_100n,
    currentSlot: 310_000_102n,
  }),
  Object.freeze({
    obligationId: "klend-healthy-004",
    protocol: "klend",
    flashProvider: "klend",
    swapVenue: "phoenix",
    collateralAsset: "SOL",
    debtAsset: "USDC",
    collateralValueUsdMicros: 100_000_000_000n,
    debtValueUsdMicros: 60_000_000_000n, // Healthy 60% LTV < 85%
    liqThresholdBp: 8_500n,
    computeUnits: 420_000n,
    dataSlot: 310_000_102n,
    currentSlot: 310_000_102n,
  }),
  // Deliberate Drift fixture to demonstrate fail-closed exclusion in sample scans
  Object.freeze({
    obligationId: "drift-v2-blocked-005",
    protocol: "drift_v2",
    flashProvider: "klend",
    swapVenue: "orca_whirlpool",
    collateralAsset: "SOL",
    debtAsset: "USDC",
    collateralValueUsdMicros: 500_000_000_000n,
    debtValueUsdMicros: 490_000_000_000n,
    liqThresholdBp: 8_500n,
    computeUnits: 400_000n,
    dataSlot: 310_000_102n,
    currentSlot: 310_000_102n,
  }),
]);
