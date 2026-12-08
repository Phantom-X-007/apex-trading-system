/**
 * APEX Wave 19-A — Sanctum Infinity / LST Instant-Unstake & CLMM Atomic Flash-Arb Evaluator.
 *
 * Supported LSTs ONLY:
 *   - JitoSOL, mSOL, bSOL, INF (dSOL is catalogued but refused: it is Drift's, Hard Line 5)
 *
 * Verified Spot / CLMM / DLMM / CLOB Venues ONLY:
 *   - Orca Whirlpool (`orca_whirlpool`)
 *   - Raydium CLMM (`raydium_clmm`)
 *   - Meteora DLMM (`meteora_dlmm`)
 *   - Phoenix (`phoenix`)
 *   - Sanctum Infinity (`sanctum_infinity`)
 *
 * NON-NEGOTIABLE PROTOCOL BLOCKLIST:
 *   - Drift (`drift` / `drift_v2` / program ID) is strictly blocked fail-closed.
 *
 * Exact BigInt Lamport Math (RATE_SCALE = 10^9 = 1 SOL in lamports per 10^9 raw LST units):
 *   - Direction 1 (`CLMM_BUY_LST_SANCTUM_UNSTAKE`):
 *       Flash-borrow SOL -> Buy discounted LST on CLMM/DLMM/Phoenix -> Instant-unstake via Sanctum -> Flash-repay + Jito tip.
 *   - Direction 2 (`SANCTUM_MINT_LST_CLMM_SELL`):
 *       Flash-borrow SOL -> Mint LST via Sanctum -> Sell premium LST on CLMM/DLMM/Phoenix -> Flash-repay + Jito tip.
 *
 * W67 (SOLJITO-1): the default slippage buffer is the deep-pool `DEFAULT_LST_SLIPPAGE_BUFFER_BP` (8 bp, overridable through
 * `jitoConfig.lstSlippageBufferBp` / `SOL_JITO_LST_SLIPPAGE_BPS`), the same figure the live opportunity producer sizes with and
 * the armed runner hands the live Jupiter legs, so scanner, producer and live path price one worst case. An optional absolute
 * per-bundle tip ceiling (`jitoConfig.maxTipLamports`, SOLJITO-6) lowers an over-share tip; it never raises one.
 */

import {
  BPS,
  DEFAULT_MAX_SLOT_LAG,
  LAMPORTS_PER_SOL,
  RATE_SCALE,
  SOL_MAX_TX_COMPUTE_UNITS,
  checkSlotFreshness,
  errText,
  formatLamportsAsSol,
  formatUsdMicros,
  DRIFT_DSOL_MINT,
  findBlockedProtocolPath,
  isBlockedProtocol,
  isDriftStakedSol,
  maxBigInt,
  mulDivDown,
  mulDivUp,
  toStrictBigInt,
} from "./sol_rpc_safety.mjs";
import {
  DEFAULT_SOL_PRICE_USD_MICROS,
  TIP_FLOOR_SOURCES,
  URGENCY_TIERS,
  applyAbsoluteTipCap,
  calibrateJitoBundleBid,
  verifyBundleEv,
} from "./jito_tip_engine.mjs";
// The absolute tip cap moved to jito_tip_engine.mjs (W68 PR #748) so every scanner applies the same one; re-exported here.
export { applyAbsoluteTipCap };
import {
  KAMINO_ASSUMED_FLASH_FEE_BP,
  KAMINO_MAIN_MARKET,
  KAMINO_U64_MAX,
  VERIFIED_FLASH_PROVIDERS,
  VERIFIED_LENDING_PROTOCOLS,
  computeKaminoFlashFee,
} from "./lending_liq_scanner.mjs";

export const SANCTUM_INFINITY_PROGRAM_ID = "5ocnV1qiCgaQR8Jb8xWnVbApfaygJ8tNoZfgPwsgx9kx";

/**
 * W68 #766: the owner's "arm small" 50 SOL borrow cap for live-producer candidates (equal to the producer's
 * DEFAULT_PRODUCER_MAX_BORROW_LAMPORTS and the executor's RESIZE_MAX_BORROW_LAMPORTS; kept here because the producer imports
 * this module; parity is tested).
 */
export const LIVE_PRODUCER_BORROW_CAP_LAMPORTS = 50n * LAMPORTS_PER_SOL;

export const SUPPORTED_LSTS = Object.freeze({
  JitoSOL: Object.freeze({
    symbol: "JitoSOL",
    mint: "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn",
    decimals: 9,
  }),
  mSOL: Object.freeze({
    symbol: "mSOL",
    mint: "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So",
    decimals: 9,
  }),
  bSOL: Object.freeze({
    symbol: "bSOL",
    mint: "bSo13r4TkiE4KumL71LsHTPpL2euBYLFx6h9HP3piy1",
    decimals: 9,
  }),
  INF: Object.freeze({
    symbol: "INF",
    mint: "5oVNBeEEQvYi1cX3ir8Dx5n1P7pdxydbGF2X4TxVusJm",
    decimals: 9,
  }),
  dSOL: Object.freeze({
    symbol: "dSOL",
    mint: DRIFT_DSOL_MINT,
    decimals: 9,
  }),
});

/**
 * Hard Line 5: Drift's staked SOL (dSOL) is a Drift product even though a Sanctum SPL pool issues it. Its metadata stays in
 * `SUPPORTED_LSTS` so the read-only catalog can recognise the mint, but it is never tradable. The rule itself lives in
 * `sol_rpc_safety.mjs` (`isBlockedProtocol`, `isDriftStakedSol`, `findBlockedProtocolPath`) so the signer, the executor and
 * every scanner share one copy; `evaluateLstClmmArb` walks the whole candidate with it, the `execution` block included.
 */
export { DRIFT_DSOL_MINT, isDriftStakedSol };

export const VERIFIED_CLMM_VENUES = Object.freeze({
  orca_whirlpool: Object.freeze({
    id: "orca_whirlpool",
    name: "Orca Whirlpool CLMM",
    programId: "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",
    defaultCu: 380_000n,
  }),
  raydium_clmm: Object.freeze({
    id: "raydium_clmm",
    name: "Raydium CLMM",
    programId: "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK",
    defaultCu: 410_000n,
  }),
  meteora_dlmm: Object.freeze({
    id: "meteora_dlmm",
    name: "Meteora DLMM",
    programId: "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo",
    defaultCu: 430_000n,
  }),
  phoenix: Object.freeze({
    id: "phoenix",
    name: "Phoenix CLOB",
    programId: "PhoeNiXZ8ByJGLkxNfZRnkUfjvmuYqLR89jjFHGqdXY",
    defaultCu: 340_000n,
  }),
});

export const ARB_DIRECTIONS = Object.freeze({
  DISCOUNT_UNSTAKE: "CLMM_BUY_LST_SANCTUM_UNSTAKE",
  PREMIUM_MINT_SELL: "SANCTUM_MINT_LST_CLMM_SELL",
});

/** Deep LST/SOL pools: 8 bp per leg is a realistic worst case (30 bp kills the 10-60 bp arbitrage this book exists for). */
export const DEFAULT_LST_SLIPPAGE_BUFFER_BP = 8n;

/**
 * Evaluates a single Sanctum LST / CLMM atomic flash-arb candidate using exact BigInt lamport math.
 *
 * Rates are expressed in exact lamports of SOL per 1.0 LST (`RATE_SCALE = 10^9`):
 *   - `sanctumNavSolPerLst`: Sanctum Infinity / reserve SOL value per 1e9 LST units (e.g. `1_150_000_000n` = 1.15 SOL/JitoSOL)
 *   - `dexSpotSolPerLst`:    CLMM / DLMM / Phoenix spot SOL price per 1e9 LST units
 */
export function evaluateLstClmmArb(opportunity, jitoConfig = {}) {
  const opportunityId = String(opportunity?.opportunityId ?? "unknown-lst-arb");
  const lstSymbol = String(opportunity?.lstSymbol ?? "").trim();
  const dexVenue = String(opportunity?.dexVenue ?? "").trim().toLowerCase();
  const flashProvider = String(opportunity?.flashProvider ?? "klend").trim().toLowerCase();
  const sanctumVenue = String(opportunity?.sanctumVenue ?? "sanctum_infinity").trim().toLowerCase();

  const reject = (reason, detail = "", extra = {}) => ({
    kind: "SOL_LST_CLMM_ARB",
    opportunityId,
    lstSymbol: lstSymbol || "<missing>",
    dexVenue: dexVenue || "<missing>",
    flashProvider,
    sanctumVenue,
    direction: null,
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

  // 1. NON-NEGOTIABLE DRIFT BLOCKLIST CHECK
  const blockCandidates = [
    ["dexVenue", opportunity?.dexVenue],
    ["flashProvider", opportunity?.flashProvider],
    ["sanctumVenue", opportunity?.sanctumVenue],
    ["protocol", opportunity?.protocol],
    ["programId", opportunity?.programId],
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

  // 1b. Hard Line 5: Drift and Drift's dSOL are refused wherever the candidate names them: any field (symbol, mint as
  //     text or raw bytes), and anywhere inside a supplied `execution` block (program ids, accounts, lookup tables,
  //     instruction data). A candidate labelled JitoSOL whose instructions swap dSOL is a dSOL candidate.
  const namedField = ["lstSymbol", "lstMint", "mint", "inputMint", "outputMint"].find((f) => isBlockedProtocol(opportunity?.[f]));
  const blockedPath = namedField ?? findBlockedProtocolPath(opportunity);
  if (blockedPath != null) {
    return reject("BLOCKED_PROTOCOL_DRIFT", `Rejected fail-closed: Drift / Drift's dSOL (Hard Line 5) found in ${blockedPath}`, {
      blocked: true,
      blockedField: blockedPath,
    });
  }

  // 2. Strict allowlist verification for LST, CLMM venue, flash provider, and Sanctum venue
  const lstMeta = Object.hasOwn(SUPPORTED_LSTS, lstSymbol) ? SUPPORTED_LSTS[lstSymbol] : null;
  if (!lstMeta || isDriftStakedSol(lstMeta.symbol) || isDriftStakedSol(lstMeta.mint)) {
    return reject(
      "UNSUPPORTED_LST",
      `LST '${lstSymbol}' is not in verified allowlist (JitoSOL, mSOL, bSOL, INF)`,
    );
  }
  // Own keys only: `VERIFIED_CLMM_VENUES["constructor"]` is truthy on a plain object lookup and would pass as a verified venue.
  const dexMeta = Object.hasOwn(VERIFIED_CLMM_VENUES, dexVenue) ? VERIFIED_CLMM_VENUES[dexVenue] : null;
  if (!dexMeta) {
    return reject(
      "UNVERIFIED_CLMM_VENUE",
      `Venue '${dexVenue}' is not in verified allowlist (orca_whirlpool, raydium_clmm, meteora_dlmm, phoenix)`,
    );
  }
  if (!VERIFIED_FLASH_PROVIDERS.has(flashProvider)) {
    return reject(
      "UNVERIFIED_FLASH_PROVIDER",
      `Flash provider '${flashProvider}' is not in verified allowlist (klend, marginfi, save)`,
    );
  }
  if (sanctumVenue !== "sanctum_infinity" && sanctumVenue !== "sanctum_reserve") {
    return reject(
      "UNVERIFIED_SANCTUM_VENUE",
      `Sanctum venue '${sanctumVenue}' is not recognized (expected sanctum_infinity or sanctum_reserve)`,
    );
  }

  // 3. Slot freshness checks on BOTH Sanctum state slot AND DEX pool slot (fail-closed)
  const currentSlot = opportunity?.currentSlot ?? jitoConfig.currentSlot;
  const maxSlotLag = opportunity?.maxSlotLag ?? jitoConfig.maxSlotLag ?? DEFAULT_MAX_SLOT_LAG;

  const sanctumSlotCheck = checkSlotFreshness({
    dataSlot: opportunity?.sanctumSlot ?? opportunity?.dataSlot,
    currentSlot,
    maxSlotLag,
    label: "sanctumSlot",
  });
  if (!sanctumSlotCheck.ok) {
    return reject(sanctumSlotCheck.reason, sanctumSlotCheck.detail, {
      slotLag: sanctumSlotCheck.slotLag,
    });
  }

  const dexSlotCheck = checkSlotFreshness({
    dataSlot: opportunity?.dexSlot ?? opportunity?.dataSlot,
    currentSlot,
    maxSlotLag,
    label: "dexSlot",
  });
  if (!dexSlotCheck.ok) {
    return reject(dexSlotCheck.reason, dexSlotCheck.detail, {
      slotLag: dexSlotCheck.slotLag,
    });
  }
  const worstSlotLag = maxBigInt(sanctumSlotCheck.slotLag, dexSlotCheck.slotLag);

  // 4. Exact BigInt input parsing & sanity validation
  let borrowSolLamports;
  let sanctumNavSolPerLst;
  let dexSpotSolPerLst;
  let sanctumFeeBp;
  let dexFeeBp;
  let priceImpactBp;
  let slippageBufferBp;
  let flashFeeBp;
  let kaminoReserve = null;
  let poolDepthSolLamports;
  let sanctumReserveSolLamports;
  let computeUnits;
  let solPriceUsdMicros;
  try {
    borrowSolLamports = toStrictBigInt(opportunity?.borrowSolLamports, "borrowSolLamports", {
      min: 1n,
    });
    sanctumNavSolPerLst = toStrictBigInt(
      opportunity?.sanctumNavSolPerLst,
      "sanctumNavSolPerLst",
      { min: 1n },
    );
    dexSpotSolPerLst = toStrictBigInt(opportunity?.dexSpotSolPerLst, "dexSpotSolPerLst", {
      min: 1n,
    });
    sanctumFeeBp = toStrictBigInt(opportunity?.sanctumFeeBp ?? 5n, "sanctumFeeBp", {
      min: 0n,
      max: 500n,
    });
    dexFeeBp = toStrictBigInt(opportunity?.dexFeeBp ?? 4n, "dexFeeBp", { min: 0n, max: 500n });
    priceImpactBp = toStrictBigInt(opportunity?.priceImpactBp ?? 8n, "priceImpactBp", {
      min: 0n,
      max: 2_000n,
    });
    slippageBufferBp = toStrictBigInt(
      opportunity?.slippageBufferBp ?? jitoConfig.lstSlippageBufferBp ?? DEFAULT_LST_SLIPPAGE_BUFFER_BP,
      "slippageBufferBp",
      { min: 0n, max: 500n },
    );
    flashFeeBp = toStrictBigInt(
      opportunity?.flashFeeBp ?? VERIFIED_LENDING_PROTOCOLS[flashProvider].defaultFlashFeeBp,
      "flashFeeBp",
      { min: 0n, max: 500n },
    );
    // Wave 27 PR 11: 0 bp is reserved STRICTLY for verified MarginFi V2. A Kamino (klend) flash loan pays the
    // reserve's own flashLoanFeeSf (decoded by the caller); without it the fee is a conservative, never-zero bp.
    if (flashProvider === "klend" && opportunity?.kaminoReserve != null) {
      const kr = opportunity.kaminoReserve;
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
    poolDepthSolLamports =
      opportunity?.poolDepthSolLamports != null
        ? toStrictBigInt(opportunity.poolDepthSolLamports, "poolDepthSolLamports", { min: 1n })
        : null;
    sanctumReserveSolLamports =
      opportunity?.sanctumReserveSolLamports != null
        ? toStrictBigInt(opportunity.sanctumReserveSolLamports, "sanctumReserveSolLamports", {
            min: 1n,
          })
        : null;
    computeUnits = toStrictBigInt(
      opportunity?.computeUnits ?? dexMeta.defaultCu,
      "computeUnits",
      { min: 1n },
    );
    solPriceUsdMicros = toStrictBigInt(
      opportunity?.solPriceUsdMicros ?? jitoConfig.solPriceUsdMicros ?? DEFAULT_SOL_PRICE_USD_MICROS,
      "solPriceUsdMicros",
      { min: 1n },
    );
  } catch (err) {
    return reject("INVALID_LST_ARB_INPUT", errText(err, 180));
  }

  if (computeUnits > SOL_MAX_TX_COMPUTE_UNITS) {
    return reject(
      "CU_LIMIT_EXCEEDED",
      `LST arb tx CU (${computeUnits}) exceeds Solana 1,400,000 CU hard cap`,
      { computeUnits },
    );
  }

  // W68 #766 P1-1: the borrow cap applies here too. `jitoConfig.maxBorrowLamports` bounds every candidate; a live-producer
  // candidate (it carries `producer`) is also held to the 50 SOL "arm small" cap, and its `borrowRange` is validated and
  // clamped to the same bounds before it is forwarded (never forwarded verbatim).
  let producerOut = null;
  try {
    let cap = null;
    if (jitoConfig.maxBorrowLamports !== undefined && jitoConfig.maxBorrowLamports !== null) {
      cap = toStrictBigInt(jitoConfig.maxBorrowLamports, "maxBorrowLamports", { min: 1n });
    }
    const p = opportunity?.producer;
    if (p && typeof p === "object") {
      // Same rule as the executor: the 50 SOL cap holds while execution-time re-sizing is on (the default).
      if (jitoConfig.resizeBorrow !== false) cap = cap === null || cap > LIVE_PRODUCER_BORROW_CAP_LAMPORTS ? LIVE_PRODUCER_BORROW_CAP_LAMPORTS : cap;
      if (p.borrowRange !== undefined && p.borrowRange !== null) {
        const r = p.borrowRange;
        if (typeof r !== "object") throw new RangeError("producer.borrowRange must be an object");
        const min = toStrictBigInt(r.min, "borrowRange.min", { min: 1n });
        const step = toStrictBigInt(r.step, "borrowRange.step", { min: 1n });
        const rawMax = toStrictBigInt(r.max, "borrowRange.max", { min: 1n });
        const max = cap !== null && rawMax > cap ? cap : rawMax;
        if (max < min) throw new RangeError(`borrowRange [${min}, ${rawMax}] is empty under the cap ${String(cap)}`);
        producerOut = { ...p, borrowRange: { min, max, step } };
      } else {
        producerOut = { ...p };
      }
    }
    if (cap !== null && borrowSolLamports > cap) {
      return reject("BORROW_EXCEEDS_CAP", `borrowSolLamports (${borrowSolLamports}) exceeds the borrow cap (${cap})`, { borrowSolLamports });
    }
  } catch (err) {
    return reject("INVALID_LST_ARB_INPUT", errText(err, 180));
  }

  if (poolDepthSolLamports !== null && borrowSolLamports > poolDepthSolLamports) {
    return reject(
      "EXCEEDS_DEX_POOL_DEPTH",
      `borrowSolLamports (${borrowSolLamports}) exceeds DEX pool depth (${poolDepthSolLamports})`,
      { borrowSolLamports, poolDepthSolLamports, slotLag: worstSlotLag },
    );
  }

  const totalDexFrictionBp = dexFeeBp + priceImpactBp + slippageBufferBp;
  if (totalDexFrictionBp >= BPS || sanctumFeeBp >= BPS) {
    return reject("EXCESSIVE_FRICTION", "DEX or Sanctum fee/slippage >= 10,000 bp");
  }

  // 5. Determine arb direction & exact BigInt round-trip SOL output (conservative floor outputs, ceiling fees)
  let direction;
  let lstIntermediateRaw;
  let returnedSolLamports;
  let rawSpreadBp;

  if (dexSpotSolPerLst < sanctumNavSolPerLst) {
    // LST trades at a discount on DEX -> buy LST on DEX, instant-unstake via Sanctum
    direction = ARB_DIRECTIONS.DISCOUNT_UNSTAKE;
    rawSpreadBp = mulDivDown(sanctumNavSolPerLst - dexSpotSolPerLst, BPS, sanctumNavSolPerLst);

    // Step A: SOL -> LST on DEX (after DEX fee + impact + slippage)
    const effectiveSolIntoDex = mulDivDown(borrowSolLamports, BPS - totalDexFrictionBp, BPS);
    lstIntermediateRaw = mulDivDown(effectiveSolIntoDex, RATE_SCALE, dexSpotSolPerLst);

    // Step B: LST -> SOL instant-unstake via Sanctum (after Sanctum unstake fee)
    const preFeeSolOut = mulDivDown(lstIntermediateRaw, sanctumNavSolPerLst, RATE_SCALE);
    returnedSolLamports = mulDivDown(preFeeSolOut, BPS - sanctumFeeBp, BPS);

    if (sanctumReserveSolLamports !== null && returnedSolLamports > sanctumReserveSolLamports) {
      return reject(
        "INSUFFICIENT_SANCTUM_RESERVE_SOL",
        `Required unstake SOL (${returnedSolLamports}) exceeds Sanctum reserve (${sanctumReserveSolLamports})`,
        { direction, returnedSolLamports, sanctumReserveSolLamports, slotLag: worstSlotLag },
      );
    }
  } else if (dexSpotSolPerLst > sanctumNavSolPerLst) {
    // LST trades at a premium on DEX -> mint LST via Sanctum, sell LST on DEX
    direction = ARB_DIRECTIONS.PREMIUM_MINT_SELL;
    rawSpreadBp = mulDivDown(dexSpotSolPerLst - sanctumNavSolPerLst, BPS, sanctumNavSolPerLst);

    // Step A: SOL -> LST mint via Sanctum (after Sanctum mint fee)
    const effectiveSolIntoSanctum = mulDivDown(borrowSolLamports, BPS - sanctumFeeBp, BPS);
    lstIntermediateRaw = mulDivDown(effectiveSolIntoSanctum, RATE_SCALE, sanctumNavSolPerLst);

    // Step B: LST -> SOL sell on DEX (after DEX fee + impact + slippage)
    const preFeeSolOut = mulDivDown(lstIntermediateRaw, dexSpotSolPerLst, RATE_SCALE);
    returnedSolLamports = mulDivDown(preFeeSolOut, BPS - totalDexFrictionBp, BPS);
  } else {
    return reject("ZERO_LST_SPREAD", "DEX spot rate equals Sanctum NAV (zero arbitrage spread)", {
      sanctumNavSolPerLst,
      dexSpotSolPerLst,
      slotLag: worstSlotLag,
    });
  }

  // 6. Flash-loan repay + gross profit in exact lamports (every fee division is a CEILING)
  let flashFeeLamports;
  let kaminoFlash = null;
  if (flashProvider === "klend") {
    if (kaminoReserve === null && flashFeeBp === 0n) {
      return reject(
        "KAMINO_ZERO_FLASH_FEE_UNVERIFIED",
        "Kamino flash loans are never assumed 0 bp; supply the decoded reserve flashLoanFeeSf (0 bp is reserved for MarginFi V2)",
        { slotLag: worstSlotLag },
      );
    }
    kaminoFlash = computeKaminoFlashFee({
      amount: borrowSolLamports,
      flashLoanFeeSf: kaminoReserve?.flashLoanFeeSf ?? null,
      referralFeeBps: kaminoReserve?.referralFeeBps ?? 0n,
      assumedFeeBp: flashFeeBp > 0n ? flashFeeBp : KAMINO_ASSUMED_FLASH_FEE_BP,
    });
    if (!kaminoFlash.ok) {
      return reject(kaminoFlash.reason, kaminoFlash.detail, { slotLag: worstSlotLag });
    }
    if (!kaminoFlash.withinFeeCeiling) return reject("KAMINO_FLASH_FEE_EXCEEDS_1BP_CEILING", "Reserve fee exceeds one basis point");
    flashFeeLamports = kaminoFlash.totalFee;
  } else {
    flashFeeLamports = mulDivUp(borrowSolLamports, flashFeeBp, BPS);
  }
  const flashRepayTotalLamports = borrowSolLamports + flashFeeLamports;
  const surplusBeforeFlashLamports = returnedSolLamports - borrowSolLamports;
  const surplusAfterFlashLamports = surplusBeforeFlashLamports - flashFeeLamports;
  const grossProfitLamports = surplusAfterFlashLamports;

  if (grossProfitLamports <= 0n) {
    return reject(
      "NEGATIVE_GROSS_ARB_SPREAD",
      `Round-trip SOL (${returnedSolLamports}) <= flash repay (${flashRepayTotalLamports}); spread ${rawSpreadBp} bp eaten by fees/impact`,
      {
        direction,
        rawSpreadBp,
        borrowSolLamports,
        lstIntermediateRaw,
        returnedSolLamports,
        flashFeeLamports,
        grossProfitLamports,
        slotLag: worstSlotLag,
      },
    );
  }

  // 7. Calibrate Jito tip-floor auction, priority fee, CU cap & minProfitLamports
  const calibrated = calibrateJitoBundleBid({
    grossProfitLamports,
    computeUnits,
    microLamportsPerCu: opportunity?.microLamportsPerCu ?? jitoConfig.microLamportsPerCu ?? 20_000n,
    signatureCount: opportunity?.signatureCount ?? 1n,
    tipFloorP50Lamports: jitoConfig.tipFloorP50Lamports ?? 10_000n,
    tipFloorP75Lamports: jitoConfig.tipFloorP75Lamports ?? 50_000n,
    tipFloorP95Lamports: jitoConfig.tipFloorP95Lamports ?? 250_000n,
    urgencyTier: opportunity?.urgencyTier ?? jitoConfig.urgencyTier ?? URGENCY_TIERS.COMPETITIVE,
    targetTipShareBp: jitoConfig.targetTipShareBp ?? 5_000n,
    maxTipShareBp: jitoConfig.maxTipShareBp ?? 7_500n,
    minProfitLamports: jitoConfig.minProfitLamports ?? 50_000n,
    solPriceUsdMicros,
    dataSlot: sanctumSlotCheck.dataSlot < dexSlotCheck.dataSlot ? sanctumSlotCheck.dataSlot : dexSlotCheck.dataSlot,
    currentSlot: sanctumSlotCheck.currentSlot,
    maxSlotLag: sanctumSlotCheck.maxSlotLag,
    tipAccountSeed: sanctumSlotCheck.currentSlot + BigInt(lstSymbol.length),
    tipFloorSource: jitoConfig.tipFloorSource ?? TIP_FLOOR_SOURCES.FIXED,
    liveTipFloorLowered: jitoConfig.liveTipFloorLowered ?? null,
  });

  if (!calibrated.executable) {
    return reject(calibrated.reason, calibrated.detail, {
      direction,
      rawSpreadBp,
      borrowSolLamports,
      grossProfitLamports,
      jito: calibrated,
      slotLag: worstSlotLag,
    });
  }
  // Optional absolute per-bundle tip ceiling (SOLJITO-6): unset keeps the share-of-profit tip exactly as calibrated.
  const tipCap = applyAbsoluteTipCap(calibrated, jitoConfig.maxTipLamports ?? null, solPriceUsdMicros);
  if (!tipCap.ok) {
    return reject(tipCap.reason, tipCap.detail, { direction, rawSpreadBp, borrowSolLamports, grossProfitLamports, jito: calibrated, slotLag: worstSlotLag });
  }
  const jito = tipCap.jito;

  const atomicV0Plan = {
    txVersion: "v0",
    usesAddressLookupTable: true,
    computeUnits,
    zeroRevertBurnVerified: false,
    revertTipBurnLamports: 0n,
    instructions: [
      { step: 1, program: "ComputeBudget111111111111111111111111111111", op: "setComputeUnitLimit", computeUnits },
      { step: 2, program: "ComputeBudget111111111111111111111111111111", op: "setComputeUnitPrice", microLamportsPerCu: jito.microLamportsPerCu },
      { step: 3, program: VERIFIED_LENDING_PROTOCOLS[flashProvider].programId, op: "flashBorrowSol", venue: flashProvider, borrowSolLamports },
      direction === ARB_DIRECTIONS.DISCOUNT_UNSTAKE
        ? { step: 4, program: dexMeta.programId, op: "buyLstOnClmm", venue: dexVenue, lstSymbol, lstMint: lstMeta.mint }
        : { step: 4, program: SANCTUM_INFINITY_PROGRAM_ID, op: "mintLstSanctum", venue: sanctumVenue, lstSymbol, lstMint: lstMeta.mint },
      direction === ARB_DIRECTIONS.DISCOUNT_UNSTAKE
        ? { step: 5, program: SANCTUM_INFINITY_PROGRAM_ID, op: "instantUnstakeLstSanctum", venue: sanctumVenue, lstSymbol, lstMint: lstMeta.mint }
        : { step: 5, program: dexMeta.programId, op: "sellLstOnClmm", venue: dexVenue, lstSymbol, lstMint: lstMeta.mint },
      { step: 6, program: VERIFIED_LENDING_PROTOCOLS[flashProvider].programId, op: "flashRepaySol", venue: flashProvider, flashRepayTotalLamports },
      { step: 7, program: "11111111111111111111111111111111", op: "jitoTipTransferAtomic", tipAccount: jito.jitoTipAccount, tipLamports: jito.optimalTipLamports },
    ],
  };

  const result = {
    kind: "SOL_LST_CLMM_ARB",
    opportunityId,
    lstSymbol: lstMeta.symbol,
    lstMint: lstMeta.mint,
    dexVenue: dexMeta.id,
    dexVenueName: dexMeta.name,
    flashProvider,
    sanctumVenue,
    direction,
    executable: true,
    blocked: false,
    reason: "OK",
    detail: "Sanctum LST / CLMM atomic flash-arb + Jito bundle EV verified",
    rawSpreadBp,
    sanctumNavSolPerLst,
    dexSpotSolPerLst,
    borrowSolLamports,
    borrowSol: formatLamportsAsSol(borrowSolLamports),
    lstIntermediateRaw,
    returnedSolLamports,
    flashFeeLamports,
    surplusBeforeFlashLamports,
    surplusAfterFlashLamports,
    flashFeeSource: kaminoFlash ? kaminoFlash.source : "PROVIDER_BP_PARAM",
    kaminoFlash,
    grossProfitLamports,
    grossProfitSol: formatLamportsAsSol(grossProfitLamports),
    netProfitLamports: jito.netProfitLamports,
    netProfitSol: jito.netProfitSol,
    netProfitUsdMicros: jito.netProfitUsdMicros,
    netProfitUsd: jito.netProfitUsd,
    revertTipBurnLamports: 0n,
    slotLag: worstSlotLag,
    jito,
    atomicV0Plan,
    // Provenance of a live-producer candidate (exact sizing evidence). The live path reads only `producer.borrowRange`, to
    // bound its execution-time re-size (W68); it is validated and clamped to the borrow cap above, and the size the live path
    // borrows is bounded and floor-checked again at build time.
    ...(producerOut ? { producer: producerOut } : {}),
  };

  const evCheck = verifyBundleEv(result, { maxTipShareBp: jitoConfig.maxTipShareBp ?? 7_500n });
  if (!evCheck.ok) {
    return reject(evCheck.reason, evCheck.detail || "Bundle EV double-check failed", { jito });
  }

  return result;
}

/**
 * Scans an array of Sanctum LST + CLMM flash-arb opportunities.
 */
export function scanLstClmmOpportunities(opportunities = [], jitoConfig = {}) {
  const list = Array.isArray(opportunities) ? opportunities : [];
  const results = list.map((op) => evaluateLstClmmArb(op, jitoConfig));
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

export const SAMPLE_LST_CLMM_OPPORTUNITIES = Object.freeze([
  Object.freeze({
    opportunityId: "jitosol-orca-discount-001",
    lstSymbol: "JitoSOL",
    dexVenue: "orca_whirlpool",
    flashProvider: "klend",
    sanctumVenue: "sanctum_infinity",
    borrowSolLamports: 200n * LAMPORTS_PER_SOL, // 200 SOL atomic flash borrow
    sanctumNavSolPerLst: 1_162_000_000n, // 1.1620 SOL/JitoSOL
    dexSpotSolPerLst: 1_157_800_000n, // 1.1578 SOL/JitoSOL (~36 bp discount)
    sanctumFeeBp: 4n,
    dexFeeBp: 4n,
    priceImpactBp: 6n,
    slippageBufferBp: 3n,
    flashFeeBp: 1n,
    poolDepthSolLamports: 5_000n * LAMPORTS_PER_SOL,
    sanctumReserveSolLamports: 2_500n * LAMPORTS_PER_SOL,
    computeUnits: 380_000n,
    sanctumSlot: 310_000_100n,
    dexSlot: 310_000_101n,
    currentSlot: 310_000_102n,
  }),
  Object.freeze({
    opportunityId: "msol-raydium-premium-002",
    lstSymbol: "mSOL",
    dexVenue: "raydium_clmm",
    flashProvider: "marginfi",
    sanctumVenue: "sanctum_infinity",
    borrowSolLamports: 150n * LAMPORTS_PER_SOL,
    sanctumNavSolPerLst: 1_230_000_000n, // 1.2300 SOL/mSOL
    dexSpotSolPerLst: 1_234_200_000n, // 1.2342 SOL/mSOL (~34 bp premium)
    sanctumFeeBp: 4n,
    dexFeeBp: 5n,
    priceImpactBp: 6n,
    slippageBufferBp: 3n,
    flashFeeBp: 0n,
    poolDepthSolLamports: 4_000n * LAMPORTS_PER_SOL,
    computeUnits: 410_000n,
    sanctumSlot: 310_000_101n,
    dexSlot: 310_000_101n,
    currentSlot: 310_000_102n,
  }),
  Object.freeze({
    opportunityId: "inf-meteora-discount-003",
    lstSymbol: "INF",
    dexVenue: "meteora_dlmm",
    flashProvider: "save",
    sanctumVenue: "sanctum_infinity",
    borrowSolLamports: 100n * LAMPORTS_PER_SOL,
    sanctumNavSolPerLst: 1_285_000_000n,
    dexSpotSolPerLst: 1_280_500_000n, // ~35 bp discount
    sanctumFeeBp: 5n,
    dexFeeBp: 4n,
    priceImpactBp: 5n,
    slippageBufferBp: 3n,
    flashFeeBp: 3n,
    poolDepthSolLamports: 3_000n * LAMPORTS_PER_SOL,
    sanctumReserveSolLamports: 1_500n * LAMPORTS_PER_SOL,
    computeUnits: 430_000n,
    sanctumSlot: 310_000_100n,
    dexSlot: 310_000_102n,
    currentSlot: 310_000_102n,
  }),
  Object.freeze({
    opportunityId: "bsol-phoenix-tight-004",
    lstSymbol: "bSOL",
    dexVenue: "phoenix",
    flashProvider: "marginfi",
    sanctumVenue: "sanctum_infinity",
    borrowSolLamports: 50n * LAMPORTS_PER_SOL,
    sanctumNavSolPerLst: 1_190_000_000n,
    dexSpotSolPerLst: 1_189_500_000n, // only ~4 bp spread -> rejected negative EV
    sanctumFeeBp: 5n,
    dexFeeBp: 4n,
    priceImpactBp: 5n,
    slippageBufferBp: 3n,
    flashFeeBp: 0n,
    computeUnits: 340_000n,
    sanctumSlot: 310_000_101n,
    dexSlot: 310_000_101n,
    currentSlot: 310_000_102n,
  }),
  Object.freeze({
    opportunityId: "dsol-orca-discount-005",
    lstSymbol: "dSOL",
    dexVenue: "orca_whirlpool",
    flashProvider: "klend",
    sanctumVenue: "sanctum_infinity",
    borrowSolLamports: 80n * LAMPORTS_PER_SOL,
    sanctumNavSolPerLst: 1_080_000_000n,
    dexSpotSolPerLst: 1_076_200_000n, // ~35 bp discount
    sanctumFeeBp: 4n,
    dexFeeBp: 4n,
    priceImpactBp: 6n,
    slippageBufferBp: 3n,
    flashFeeBp: 1n,
    poolDepthSolLamports: 2_000n * LAMPORTS_PER_SOL,
    sanctumReserveSolLamports: 1_000n * LAMPORTS_PER_SOL,
    computeUnits: 380_000n,
    sanctumSlot: 310_000_101n,
    dexSlot: 310_000_101n,
    currentSlot: 310_000_102n,
  }),
]);
