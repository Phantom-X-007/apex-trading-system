/**
 * APEX W67 (Lane B, SOLJITO-1) — deterministic, read-only live Kamino KLend flash-loan opportunity producer for `sol_jito_bot`.
 *
 * Before this module the armed bot had no candidate source: nothing in the repo wrote `SOL_JITO_OPPORTUNITY_FILE`, so every
 * armed cycle scanned zero candidates. This producer turns one consistent pool / reserve snapshot into typed `lstOpportunities`
 * entries (typed fields only, never raw instructions: SOLJITO-5):
 *   1. Source (injectable, read-only): `readSnapshot({ headSlot, nowMs })` returns an `apex.sol_jito_bot.live_pool_snapshot.v1`
 *      document, written by the LaserStream relay subscriber / account decoder (`createPoolSnapshotFileSource`) or handed over in
 *      memory (`createStaticPoolSnapshotSource`). Unit tests use the latter: zero network.
 *   2. For every allow-listed LST x verified CLMM / DLMM venue x direction it prices the full round trip with the exact kernels
 *      (native N-API when its contract and startup self-test verified, exact BigInt twins otherwise). Leg 1's on-chain minimum
 *      (slippage buffer) is what leg 2 sells, exactly as the live Jupiter legs do, so the WSOL out is their worst case.
 *   3. Optimal zero-collateral borrow on the grid b = k * step over [minBorrow, min(maxBorrow, KLend available liquidity)]:
 *      bisection finds the largest fillable borrow (quotes refuse / exhaust past depth: monotone), integer ternary search
 *      maximises surplus(b) = out(b) - b - flashFee(b) (concave), then a brute-force window and both ends. Ties keep the smaller
 *      borrow. Base and priority fees are fixed and the tip is min(max(minTip, preTip * tipShareBps / 10,000), maxTip), so net is
 *      non-decreasing in surplus: the surplus optimum is the net optimum.
 *   4. Emits only net >= minProfitLamports. The DEX price goes out as the exact effective execution price (fee and impact folded
 *      in, rounded against us) with `dexFeeBp = priceImpactBp = 0` and the slippage buffer kept, so the scanner's linear re-check
 *      can only be more conservative than the exact quote. The scanner stays the executable gate; the live path re-quotes, floors
 *      leg 2 on chain (R-219), simulates and guards every bundle.
 * W68 additions (both opt-in, so an unchanged snapshot / env produces byte-identical `lstOpportunities`):
 *   5. Dynamic multi-tier Jito tip: when P50 / P75 / P95 tip-floor telemetry (`jitoConfig.jitoTipFloorP50Lamports` / `P75` / `P95`,
 *      or `SOL_JITO_PRODUCER_DYNAMIC_TIP=1` mapping the runner's `tipFloorP*Lamports`) AND an injected `tipCalibrator`
 *      (`sol_live_executor.calibrateFlashArbTipLamports`) are present, the flat share tip is replaced by the calibrated auction bid.
 *      Every tip is re-checked here: preTip - tip >= minProfit >= 1, JITO_MIN_TIP <= tip <= SOL_JITO_MAX_TIP_LAMPORTS.
 *   6. 3-hop triangular KLend cycles WSOL -> A -> B -> WSOL over the optional `crossPools` graph (plus the `lsts[].pools` and
 *      Sanctum mint / unstake edges): distinct pool accounts per hop, exact BigInt kernels, slippage floored at EVERY hop, the
 *      exact 2^60 KLend fee, Drift / dSOL refused. They are emitted separately as `triangularOpportunities` (shadow, typed
 *      fields, `executable: false`): the live executor has no 3-hop route builder yet, so they never reach the scanner.
 * No key, no signing, no network of its own; the disarmed env is enforced (an armed runner passes its keyless scanner env).
 */

import fs from "node:fs";

import {
  BPS,
  DEFAULT_MAX_SLOT_LAG,
  LAMPORTS_PER_SOL,
  RATE_SCALE,
  SOL_BASE_SIGNATURE_FEE_LAMPORTS,
  SOL_MAX_TX_COMPUTE_UNITS,
  checkSlotFreshness,
  enforceDisarmedMode,
  errText,
  isBlockedProtocol,
  mulDivDown,
  mulDivUp,
  toStrictBigInt,
} from "./sol_rpc_safety.mjs";
import {
  DEFAULT_MAX_TIP_SHARE_BP,
  DEFAULT_MIN_PROFIT_LAMPORTS,
  DEFAULT_TARGET_TIP_SHARE_BP,
  JITO_MIN_TIP_LAMPORTS,
} from "./jito_tip_engine.mjs";
import { KAMINO_MAIN_MARKET, KAMINO_U64_MAX, computeKaminoFlashFee } from "./lending_liq_scanner.mjs";
import { ARB_DIRECTIONS, DEFAULT_LST_SLIPPAGE_BUFFER_BP, SUPPORTED_LSTS, VERIFIED_CLMM_VENUES } from "./lst_clmm_scanner.mjs";
import { SpeedKernelRefusal, solanaClmmQuote, solanaDlmmQuote } from "./native_speed_kernels.mjs";
import { DRIFT_DSOL_MINT, isDriftLst } from "./live_pool_snapshot_writer.mjs";

export const LIVE_PRODUCER_SCHEMA = "apex.sol_jito_bot.live_opportunity_producer.v1";
export const POOL_SNAPSHOT_SCHEMA = "apex.sol_jito_bot.live_pool_snapshot.v1";
export const PRODUCER_SOURCE = "live_opportunity_producer";
export const PRICING_MODEL = "EXACT_EFFECTIVE_PRICE";

export const DEFAULT_PRODUCER_MIN_BORROW_LAMPORTS = 1n * LAMPORTS_PER_SOL;
/** Audit section 7 "arm small" borrow cap; `SOL_JITO_PRODUCER_MAX_BORROW_LAMPORTS` raises it, KLend liquidity always bounds it. */
export const DEFAULT_PRODUCER_MAX_BORROW_LAMPORTS = 50n * LAMPORTS_PER_SOL;
export const DEFAULT_PRODUCER_BORROW_STEP_LAMPORTS = 10_000_000n; // 0.01 SOL grid
export const DEFAULT_POOL_SNAPSHOT_MAX_AGE_MS = 2_000;
export const MAX_SEARCH_EVALUATIONS = 512;
export const SEARCH_BRUTE_WINDOW = 4n;
export const MAX_PRODUCED_PER_CYCLE = 32;

const MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024;
const MAX_LSTS = 16;
const MAX_POOLS_PER_LST = 16;
const MAX_GRID_POINTS = 10_000_000n;
const MAX_REJECTION_SAMPLES = 12;
const DIGITS_RE = /^-?\d{1,40}$/;
const PUBKEY_RE = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;
/** The live executor keys intents on the first 96 characters of a candidate id: longer ids are refused, never truncated. */
export const MAX_OPPORTUNITY_ID_CHARS = 96;

/** Exact-kernel venues only: Phoenix is a CLOB with no exact kernel here, so it is never produced. */
export const PRODUCIBLE_VENUE_KINDS = Object.freeze({
  orca_whirlpool: "clmm",
  raydium_clmm: "clmm",
  meteora_dlmm: "dlmm",
});
const KERNELS = Object.freeze({ clmm: solanaClmmQuote, dlmm: solanaDlmmQuote });

/** W68: 3-hop triangular discovery bounds (each cycle runs one bounded borrow search). */
export const DEFAULT_MAX_TRIANGULAR_CYCLES = 48;
export const MAX_TRIANGULAR_CYCLES_CEILING = 256;
export const MAX_CROSS_POOLS = 64;
/** Conservative compute budget charged for one Sanctum Infinity / reserve hop inside a 3-hop cycle. */
export const SANCTUM_HOP_COMPUTE_UNITS = 150_000n;
/** Solana's hard per-transaction compute ceiling: a 3-hop cycle whose summed hops exceed it can never land. */
export { SOL_MAX_TX_COMPUTE_UNITS };
export const TRIANGULAR_KIND = "sol_triangular_flash_arb";
export const TRIANGULAR_EXECUTION_STATUS = "SHADOW_NO_3HOP_ROUTE_BUILDER";
export const TIP_MODEL_FLAT = "FLAT_SHARE";
export const TIP_MODEL_DYNAMIC = "DYNAMIC_P50_P75_P95";
const WSOL = "WSOL";
const USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v";
const WSOL_MINT = "So11111111111111111111111111111111111111112";
/** Tokens a triangular cycle may route through (decimal-agnostic: kernels work in raw units). dSOL is never one (Hard Line 5). */
export const TRIANGULAR_TOKEN_MINTS = Object.freeze({
  WSOL: WSOL_MINT,
  USDC: USDC_MINT,
  ...Object.fromEntries(Object.entries(SUPPORTED_LSTS).filter(([sym, m]) => !isDriftLst(sym) && !isDriftLst(m.mint)).map(([sym, m]) => [sym, m.mint])),
});
const VENUE_SHORT = Object.freeze({ orca_whirlpool: "orca", raydium_clmm: "ray", meteora_dlmm: "dlmm", sanctum_infinity: "inf", sanctum_reserve: "res" });

// -----------------------------------------------------------------------------
// Configuration
// -----------------------------------------------------------------------------

function envBig(env, key, fallback, bounds) {
  const raw = env?.[key];
  if (raw === undefined || String(raw).trim() === "") return fallback;
  return toStrictBigInt(String(raw).trim(), key, bounds);
}

/**
 * #766 round 4: strict SOL_JITO_MAX_BORROW_LAMPORTS (the operator's borrow cap: integer lamports in [1, u64 max]; unset or
 * blank = null, no operator cap). "12.5", "1e10", "-1", "0", "12 SOL" throw. One parser for the runner config, the live
 * runtime preflight (re-exported by sol_live_executor.mjs) and this producer.
 */
export function parseMaxBorrowLamportsEnv(env) {
  const raw = env?.SOL_JITO_MAX_BORROW_LAMPORTS;
  if (raw === undefined || raw === null || String(raw).trim() === "") return null;
  const s = String(raw).trim();
  if (!/^\d{1,20}$/.test(s)) throw new RangeError("SOL_JITO_MAX_BORROW_LAMPORTS must be an integer number of lamports");
  return toStrictBigInt(s, "SOL_JITO_MAX_BORROW_LAMPORTS", { min: 1n, max: KAMINO_U64_MAX });
}

/** Producer knobs from env (all optional). Slippage, tip share, tip cap and profit floor come from the runner's jitoConfig. */
export function loadProducerConfig(env = process.env) {
  const minBorrowLamports = envBig(env, "SOL_JITO_PRODUCER_MIN_BORROW_LAMPORTS", DEFAULT_PRODUCER_MIN_BORROW_LAMPORTS, {
    min: 1n,
    max: KAMINO_U64_MAX,
  });
  const maxBorrowLamports = envBig(env, "SOL_JITO_PRODUCER_MAX_BORROW_LAMPORTS", DEFAULT_PRODUCER_MAX_BORROW_LAMPORTS, {
    min: 1n,
    max: KAMINO_U64_MAX,
  });
  if (minBorrowLamports > maxBorrowLamports) {
    throw new RangeError("SOL_JITO_PRODUCER_MIN_BORROW_LAMPORTS must be <= SOL_JITO_PRODUCER_MAX_BORROW_LAMPORTS");
  }
  const borrowStepLamports = envBig(env, "SOL_JITO_PRODUCER_BORROW_STEP_LAMPORTS", DEFAULT_PRODUCER_BORROW_STEP_LAMPORTS, {
    min: 1n,
    max: KAMINO_U64_MAX,
  });
  if ((maxBorrowLamports - minBorrowLamports) / borrowStepLamports > MAX_GRID_POINTS) {
    throw new RangeError("SOL_JITO_PRODUCER_BORROW_STEP_LAMPORTS is too fine for the borrow range (> 10,000,000 grid points)");
  }
  const rawAge = env?.SOL_JITO_POOL_SNAPSHOT_MAX_AGE_MS;
  let snapshotMaxAgeMs = DEFAULT_POOL_SNAPSHOT_MAX_AGE_MS;
  if (rawAge !== undefined && String(rawAge).trim() !== "") {
    snapshotMaxAgeMs = Number.parseInt(String(rawAge).trim(), 10);
    if (!Number.isSafeInteger(snapshotMaxAgeMs) || snapshotMaxAgeMs < 100 || snapshotMaxAgeMs > 60_000) {
      throw new RangeError("SOL_JITO_POOL_SNAPSHOT_MAX_AGE_MS must be an integer in [100, 60000]");
    }
  }
  const file = env?.SOL_JITO_POOL_SNAPSHOT_FILE ? String(env.SOL_JITO_POOL_SNAPSHOT_FILE).trim() : "";
  const maxTriangularCycles = Number(
    envBig(env, "SOL_JITO_PRODUCER_MAX_TRIANGULAR_CYCLES", BigInt(DEFAULT_MAX_TRIANGULAR_CYCLES), {
      min: 1n,
      max: BigInt(MAX_TRIANGULAR_CYCLES_CEILING),
    }),
  );
  // #766 round 4 P1-2: the operator cap bounds the search (a legal cap below minBorrowLamports does not fail startup; each
  // pair / cycle then refuses BORROW_CAP_BELOW_MIN_BORROW).
  const operatorMaxBorrowLamports = parseMaxBorrowLamportsEnv(env);
  return Object.freeze({
    enabled: env?.SOL_JITO_PRODUCER !== "0",
    snapshotFile: file || null,
    snapshotMaxAgeMs,
    minBorrowLamports,
    maxBorrowLamports,
    operatorMaxBorrowLamports,
    borrowStepLamports,
    // W68: strict 0 / 1 switches (anything else refuses the config: fail closed).
    dynamicTip: envFlag(env, "SOL_JITO_PRODUCER_DYNAMIC_TIP", false),
    triangular: envFlag(env, "SOL_JITO_PRODUCER_TRIANGULAR", true),
    maxTriangularCycles,
  });
}

/**
 * #766 round 4 P1-2: the borrow ceiling the producer may search = min(producer max, operator cap from env, the runner's
 * jitoConfig.maxBorrowLamports, live KLend liquidity), so every emitted size is one the scanner / executor accept. A cap
 * below minBorrowLamports refuses this pair / cycle (BORROW_CAP_BELOW_MIN_BORROW); a malformed cap is INVALID_PRODUCER_CONFIG.
 */
export function producerSearchMaxBorrow({ config, jitoConfig = {}, reserve }) {
  let cap = config.maxBorrowLamports;
  try {
    if (config.operatorMaxBorrowLamports !== undefined && config.operatorMaxBorrowLamports !== null) {
      const op = toStrictBigInt(config.operatorMaxBorrowLamports, "operatorMaxBorrowLamports", { min: 1n, max: KAMINO_U64_MAX });
      if (op < cap) cap = op;
    }
    if (jitoConfig?.maxBorrowLamports !== undefined && jitoConfig?.maxBorrowLamports !== null) {
      const jc = toStrictBigInt(jitoConfig.maxBorrowLamports, "jitoConfig.maxBorrowLamports", { min: 1n, max: KAMINO_U64_MAX });
      if (jc < cap) cap = jc;
    }
  } catch (err) {
    return { ok: false, reason: "INVALID_PRODUCER_CONFIG", detail: errText(err, 100) };
  }
  if (cap < config.minBorrowLamports) {
    return { ok: false, reason: "BORROW_CAP_BELOW_MIN_BORROW", detail: `borrow cap ${cap} < minBorrowLamports ${config.minBorrowLamports}` };
  }
  const maxBorrow = cap < reserve.availableLiquidityLamports ? cap : reserve.availableLiquidityLamports;
  if (maxBorrow < config.minBorrowLamports) {
    return { ok: false, reason: "KLEND_LIQUIDITY_BELOW_MIN_BORROW", detail: `available ${reserve.availableLiquidityLamports}` };
  }
  return { ok: true, maxBorrow };
}

function envFlag(env, key, fallback) {
  const raw = env?.[key];
  if (raw === undefined || String(raw).trim() === "") return fallback;
  const v = String(raw).trim();
  if (v === "1") return true;
  if (v === "0") return false;
  throw new RangeError(`${key} must be 0 or 1`);
}

// -----------------------------------------------------------------------------
// Snapshot sources (read-only, injectable)
// -----------------------------------------------------------------------------

/** In-memory source (relay bridges and tests). The document is validated by the producer, not here. */
export function createStaticPoolSnapshotSource(doc) {
  return Object.freeze({
    kind: "static",
    async readSnapshot() {
      return { ok: true, reason: "OK", doc };
    },
  });
}

/**
 * File source for the snapshot the relay subscriber / decoder writes atomically. Missing, oversized, malformed, future-dated or
 * stale (`nowMs - asOfMs > maxAgeMs`) files yield `{ ok: false }` (no candidates). Slot freshness is checked by the producer.
 */
export function createPoolSnapshotFileSource({ file, maxAgeMs = DEFAULT_POOL_SNAPSHOT_MAX_AGE_MS, fsImpl = fs } = {}) {
  if (typeof file !== "string" || !file.trim()) throw new RangeError("a pool snapshot file path is required");
  return Object.freeze({
    kind: "file",
    async readSnapshot({ nowMs = Date.now() } = {}) {
      let doc;
      try {
        const st = fsImpl.statSync(file);
        if (!st.isFile() || st.size > MAX_SNAPSHOT_BYTES) return { ok: false, reason: "POOL_SNAPSHOT_FILE_INVALID" };
        doc = JSON.parse(fsImpl.readFileSync(file, "utf8"));
      } catch (err) {
        return { ok: false, reason: err?.code === "ENOENT" ? "POOL_SNAPSHOT_FILE_MISSING" : "POOL_SNAPSHOT_FILE_UNREADABLE" };
      }
      if (!doc || typeof doc !== "object" || !Number.isSafeInteger(doc.asOfMs)) return { ok: false, reason: "POOL_SNAPSHOT_FILE_INVALID" };
      if (doc.asOfMs > nowMs + 1_000) return { ok: false, reason: "POOL_SNAPSHOT_FUTURE_DATED" };
      if (nowMs - doc.asOfMs > maxAgeMs) return { ok: false, reason: "POOL_SNAPSHOT_STALE" };
      return { ok: true, reason: "OK", doc };
    },
  });
}

// -----------------------------------------------------------------------------
// Snapshot normalisation (fail closed; per-entry problems skip the entry, document problems refuse the snapshot)
// -----------------------------------------------------------------------------

/** Decimal-string / safe-integer leaves to BigInt (kernel pool views); booleans kept; anything else left for the kernel to refuse. */
function decodeKernelInts(value, depth = 0) {
  if (depth > 6) throw new RangeError("pool view nests too deeply");
  if (typeof value === "string" && DIGITS_RE.test(value.trim())) return BigInt(value.trim());
  if (typeof value === "number" && Number.isSafeInteger(value)) return BigInt(value);
  if (Array.isArray(value)) {
    if (value.length > 1_100) throw new RangeError("pool view array too long");
    return value.map((v) => decodeKernelInts(v, depth + 1));
  }
  if (value && typeof value === "object") {
    const out = {};
    for (const [k, v] of Object.entries(value)) {
      if (k === "__proto__" || k === "constructor" || k === "prototype") continue;
      out[k] = decodeKernelInts(v, depth + 1);
    }
    return out;
  }
  return value;
}

function blockedIn(...values) {
  return values.some((v) => isBlockedProtocol(v));
}

/**
 * Validates an `apex.sol_jito_bot.live_pool_snapshot.v1` document:
 *   { schema, asOfMs, slot, kaminoWsolReserve: { lendingMarket, availableLiquidityLamports, flashLoanFeeSf, referralFeeBps, slot },
 *     lsts: [{ lstSymbol, sanctum: { venue, navSolPerLst, unstakeFeeBp, mintFeeBp, reserveSolLamports?, slot },
 *              pools: [{ dexVenue, kind, slot, computeUnits?, buy?, sell? }] }] }
 * Integers are decimal strings or safe integers. `buy` is the venue's exact-input SOL -> LST kernel view, `sell` LST -> SOL
 * (CLMM: `solanaClmmQuote` fields; DLMM: `solanaDlmmQuote` fields incl. `baseFeePowerFactor` and the slot's `clockUnixTs`).
 */
export function normalizePoolSnapshot(doc) {
  if (!doc || typeof doc !== "object" || doc.schema !== POOL_SNAPSHOT_SCHEMA) throw new RangeError("pool snapshot schema mismatch");
  const slot = toStrictBigInt(doc.slot, "slot", { min: 1n });
  const kr = doc.kaminoWsolReserve;
  if (!kr || typeof kr !== "object") throw new RangeError("kaminoWsolReserve is required");
  if (String(kr.lendingMarket ?? "") !== KAMINO_MAIN_MARKET) {
    throw new RangeError("kaminoWsolReserve is not on the verified Kamino Main Market");
  }
  const reserve = Object.freeze({
    lendingMarket: KAMINO_MAIN_MARKET,
    availableLiquidityLamports: toStrictBigInt(kr.availableLiquidityLamports, "kaminoWsolReserve.availableLiquidityLamports", {
      min: 0n,
      max: KAMINO_U64_MAX,
    }),
    flashLoanFeeSf: toStrictBigInt(kr.flashLoanFeeSf, "kaminoWsolReserve.flashLoanFeeSf", { min: 0n, max: KAMINO_U64_MAX }),
    referralFeeBps: toStrictBigInt(kr.referralFeeBps ?? 0n, "kaminoWsolReserve.referralFeeBps", { min: 0n, max: BPS }),
    slot: toStrictBigInt(kr.slot, "kaminoWsolReserve.slot", { min: 1n }),
  });
  if (!Array.isArray(doc.lsts)) throw new RangeError("lsts must be an array");
  const rejections = [];
  const lsts = [];
  for (const [i, entry] of doc.lsts.slice(0, MAX_LSTS).entries()) {
    const symbol = String(entry?.lstSymbol ?? "");
    // Hard Line 5: Drift's dSOL is refused by symbol and mint here too (file / static / live sources alike).
    if (blockedIn(symbol, entry?.sanctum?.venue, entry?.programId) || isDriftLst(symbol) || isDriftLst(entry?.lstMint)) {
      rejections.push({ reason: "BLOCKED_PROTOCOL_DRIFT", where: `lsts[${i}]` });
      continue;
    }
    if (!Object.hasOwn(SUPPORTED_LSTS, symbol)) {
      rejections.push({ reason: "UNSUPPORTED_LST", where: `lsts[${i}]` });
      continue;
    }
    let sanctum;
    try {
      const s = entry.sanctum;
      if (!s || typeof s !== "object") throw new RangeError("sanctum is required");
      const venue = String(s.venue ?? "sanctum_infinity").trim().toLowerCase();
      if (venue !== "sanctum_infinity" && venue !== "sanctum_reserve") throw new RangeError("unverified Sanctum venue");
      sanctum = Object.freeze({
        venue,
        navSolPerLst: toStrictBigInt(s.navSolPerLst, "sanctum.navSolPerLst", { min: 1n, max: KAMINO_U64_MAX }),
        unstakeFeeBp: toStrictBigInt(s.unstakeFeeBp, "sanctum.unstakeFeeBp", { min: 0n, max: 500n }),
        mintFeeBp: toStrictBigInt(s.mintFeeBp, "sanctum.mintFeeBp", { min: 0n, max: 500n }),
        reserveSolLamports:
          s.reserveSolLamports === undefined || s.reserveSolLamports === null
            ? null
            : toStrictBigInt(s.reserveSolLamports, "sanctum.reserveSolLamports", { min: 1n, max: KAMINO_U64_MAX }),
        slot: toStrictBigInt(s.slot, "sanctum.slot", { min: 1n }),
      });
    } catch (err) {
      rejections.push({ reason: "INVALID_SANCTUM_STATE", where: `lsts[${i}]`, detail: errText(err, 100) });
      continue;
    }
    const pools = [];
    const poolKeys = new Set();
    for (const [j, p] of (Array.isArray(entry.pools) ? entry.pools : []).slice(0, MAX_POOLS_PER_LST).entries()) {
      const where = `lsts[${i}].pools[${j}]`;
      const venue = String(p?.dexVenue ?? "").trim().toLowerCase();
      if (blockedIn(venue, p?.programId, p?.address, p?.kind)) {
        rejections.push({ reason: "BLOCKED_PROTOCOL_DRIFT", where });
        continue;
      }
      // Pool identity for ids / intent keys: the pool account when given (order-independent), else its index in this list.
      // Two pools of one (LST, venue) therefore never share an opportunity id; a repeated pool account is refused.
      if (p?.address !== undefined && p?.address !== null && !PUBKEY_RE.test(String(p.address))) {
        rejections.push({ reason: "INVALID_POOL_ADDRESS", where });
        continue;
      }
      const poolTag = p?.address ? String(p.address) : `p${j}`;
      if (poolKeys.has(`${venue}/${poolTag}`)) {
        rejections.push({ reason: "DUPLICATE_POOL", where });
        continue;
      }
      poolKeys.add(`${venue}/${poolTag}`);
      const kind = Object.hasOwn(PRODUCIBLE_VENUE_KINDS, venue) ? PRODUCIBLE_VENUE_KINDS[venue] : null;
      if (!kind || !Object.hasOwn(VERIFIED_CLMM_VENUES, venue)) {
        rejections.push({ reason: "UNPRODUCIBLE_VENUE", where });
        continue;
      }
      if (String(p.kind ?? "") !== kind) {
        rejections.push({ reason: "POOL_KIND_MISMATCH", where });
        continue;
      }
      try {
        pools.push(
          Object.freeze({
            dexVenue: venue,
            kind,
            poolTag,
            slot: toStrictBigInt(p.slot, "pool.slot", { min: 1n }),
            computeUnits:
              p.computeUnits === undefined || p.computeUnits === null
                ? VERIFIED_CLMM_VENUES[venue].defaultCu
                : toStrictBigInt(p.computeUnits, "pool.computeUnits", { min: 1n, max: 1_400_000n }),
            buy: p.buy && typeof p.buy === "object" ? decodeKernelInts(p.buy) : null,
            sell: p.sell && typeof p.sell === "object" ? decodeKernelInts(p.sell) : null,
          }),
        );
      } catch (err) {
        rejections.push({ reason: "INVALID_POOL_STATE", where, detail: errText(err, 100) });
      }
    }
    lsts.push(Object.freeze({ lstSymbol: symbol, sanctum, pools }));
  }
  lsts.sort((a, b) => (a.lstSymbol < b.lstSymbol ? -1 : a.lstSymbol > b.lstSymbol ? 1 : 0));
  return { slot, reserve, lsts, rejections };
}

// -----------------------------------------------------------------------------
// Exact sizing
// -----------------------------------------------------------------------------

class SearchBudgetError extends RangeError {}
const UNFILLABLE = -(1n << 200n);

/**
 * Deterministic discrete optimiser over borrow = k * step, k in [ceil(min / step), floor(max / step)]. `evaluate(borrow)` returns
 * `{ value: bigint, ... }` or null (not fillable). Feasibility must be a prefix (bisection); `value` concave over it (ternary).
 * Returns the best point (ties: smaller borrow) with the evaluation count; never more than `maxEvaluations` quotes.
 */
export function searchOptimalBorrow({ evaluate, minBorrow, maxBorrow, step, bruteWindow = SEARCH_BRUTE_WINDOW, maxEvaluations = MAX_SEARCH_EVALUATIONS }) {
  if (typeof evaluate !== "function") throw new TypeError("evaluate is required");
  // A window below 2 cannot shrink [lo, lo + 2] (third === 0): refuse instead of looping forever.
  const windowWidth = toStrictBigInt(bruteWindow, "bruteWindow", { min: 2n, max: 1_024n });
  const s = toStrictBigInt(step, "step", { min: 1n });
  const kLo = (toStrictBigInt(minBorrow, "minBorrow", { min: 1n }) + s - 1n) / s;
  const kHi = toStrictBigInt(maxBorrow, "maxBorrow", { min: 1n }) / s;
  if (kLo < 1n || kLo > kHi) return { ok: false, reason: "BORROW_RANGE_EMPTY", evaluations: 0 };
  const memo = new Map();
  let evaluations = 0;
  const f = (k) => {
    const key = k.toString();
    if (memo.has(key)) return memo.get(key);
    if (evaluations >= maxEvaluations) throw new SearchBudgetError("borrow search evaluation budget exhausted");
    evaluations += 1;
    const r = evaluate(k * s);
    const v = r && typeof r.value === "bigint" ? r : null;
    memo.set(key, v);
    return v;
  };
  try {
    if (!f(kLo)) return { ok: false, reason: "NOT_FILLABLE_AT_MIN_BORROW", evaluations };
    let feasibleHi = kHi;
    if (!f(kHi)) {
      let lo = kLo;
      let hi = kHi;
      while (hi - lo > 1n) {
        const mid = lo + (hi - lo) / 2n;
        if (f(mid)) lo = mid;
        else hi = mid;
      }
      feasibleHi = lo;
    }
    // A point that cannot be filled ranks below every fillable one (keeps the search total if feasibility is not a prefix).
    const val = (k) => f(k)?.value ?? UNFILLABLE;
    let lo = kLo;
    let hi = feasibleHi;
    while (hi - lo > windowWidth) {
      const third = (hi - lo) / 3n;
      const m1 = lo + third;
      const m2 = hi - third;
      if (val(m1) < val(m2)) lo = m1 + 1n;
      else hi = m2;
    }
    let bestK = null;
    let best = null;
    const consider = (k) => {
      const r = f(k);
      if (r && (best === null || r.value > best.value || (r.value === best.value && k < bestK))) {
        best = r;
        bestK = k;
      }
    };
    for (let k = lo; k <= hi; k += 1n) consider(k);
    consider(kLo);
    consider(feasibleHi);
    return { ok: true, reason: "OK", borrow: bestK * s, best, evaluations, feasibleMaxBorrow: feasibleHi * s };
  } catch (err) {
    if (err instanceof SearchBudgetError) return { ok: false, reason: "SEARCH_BUDGET_EXHAUSTED", detail: errText(err, 100), evaluations };
    throw err;
  }
}

/**
 * Competitive tip: max(minTip, preTip * min(tipShareBps, maxTipShareBps) / 10,000), then at most `maxTipLamports` when set
 * (never a flat low cap). Share bounds mirror `jito_tip_engine.calibrateJitoBundleBid`: target <= 10,000 bp, max share <= 9,500.
 */
export function competitiveTipLamports({
  preTipLamports,
  tipShareBps = DEFAULT_TARGET_TIP_SHARE_BP,
  maxTipShareBps = DEFAULT_MAX_TIP_SHARE_BP,
  maxTipLamports = null,
  minTipLamports = JITO_MIN_TIP_LAMPORTS,
}) {
  const target = toStrictBigInt(tipShareBps, "tipShareBps", { min: 0n, max: BPS });
  const maxShare = toStrictBigInt(maxTipShareBps, "maxTipShareBps", { min: 1n, max: 9_500n });
  const share = target < maxShare ? target : maxShare;
  const minTip = toStrictBigInt(minTipLamports, "minTipLamports", { min: JITO_MIN_TIP_LAMPORTS });
  const byShare = preTipLamports > 0n ? mulDivDown(preTipLamports, share, BPS) : 0n;
  let tip = byShare > minTip ? byShare : minTip;
  if (maxTipLamports !== null && maxTipLamports !== undefined) {
    const cap = toStrictBigInt(maxTipLamports, "maxTipLamports", { min: JITO_MIN_TIP_LAMPORTS });
    if (tip > cap) tip = cap;
  }
  return tip;
}

/**
 * W68 tip policy: DYNAMIC (multi-tier P50 / P75 / P95 auction via the injected calibrator) when all three tip-floor percentiles
 * are supplied in `jitoConfig.jitoTipFloorP50Lamports` / `P75` / `P95` and a calibrator is given; FLAT_SHARE otherwise (the
 * pre-W68 behaviour, unchanged). Throws RangeError on a malformed percentile (the caller refuses the config).
 */
export function resolveProducerTipPolicy(jitoConfig = {}, tipCalibrator = null) {
  const raw = [jitoConfig.jitoTipFloorP50Lamports, jitoConfig.jitoTipFloorP75Lamports, jitoConfig.jitoTipFloorP95Lamports];
  if (raw.every((v) => v === undefined || v === null)) return Object.freeze({ model: TIP_MODEL_FLAT });
  if (raw.some((v) => v === undefined || v === null)) throw new RangeError("jitoTipFloorP50/P75/P95Lamports must be supplied together");
  const [p50, p75, p95] = raw.map((v, i) => toStrictBigInt(v, `jitoTipFloorP${[50, 75, 95][i]}Lamports`, { min: 0n, max: KAMINO_U64_MAX }));
  if (p50 > p75 || p75 > p95) throw new RangeError("jitoTipFloor percentiles must be non-decreasing (P50 <= P75 <= P95)");
  if (typeof tipCalibrator !== "function") return Object.freeze({ model: TIP_MODEL_FLAT, dynamicUnavailable: "TIP_CALIBRATOR_NOT_WIRED" });
  return Object.freeze({ model: TIP_MODEL_DYNAMIC, p50, p75, p95 });
}

/**
 * One tip for one candidate under the resolved policy. Returns `{ ok: true, tip, model, tier? }` or `{ ok: false, reason }`.
 * The dynamic bid is independently re-checked here (defense in depth): JITO_MIN_TIP <= tip, tip <= maxTipLamports when set,
 * and preTip - tip >= minProfit (>= 1).
 */
export function producerTipLamports({ preTipLamports, minProfitLamports, tipShareBps, maxTipShareBps, maxTipLamports = null, policy, tipCalibrator = null }) {
  if (!policy || policy.model !== TIP_MODEL_DYNAMIC) {
    return { ok: true, model: TIP_MODEL_FLAT, tip: competitiveTipLamports({ preTipLamports, tipShareBps, maxTipShareBps, maxTipLamports }) };
  }
  const share = tipShareBps < maxTipShareBps ? tipShareBps : maxTipShareBps;
  const r = tipCalibrator({
    grossProfitBeforeTipLamports: preTipLamports,
    minNetProfitLamports: minProfitLamports,
    tipFloorP50Lamports: policy.p50,
    tipFloorP75Lamports: policy.p75,
    tipFloorP95Lamports: policy.p95,
    targetShareBps: share,
    maxTipShareBps,
    ...(maxTipLamports !== null && maxTipLamports !== undefined ? { maxTipLamports } : {}),
  });
  if (!r || r.ok !== true || typeof r.tipLamports !== "bigint") return { ok: false, reason: String(r?.reason ?? "TIP_CALIBRATION_REFUSED").slice(0, 64) };
  const tip = r.tipLamports;
  if (tip < JITO_MIN_TIP_LAMPORTS) return { ok: false, reason: "TIP_BELOW_JITO_MIN" };
  if (maxTipLamports !== null && maxTipLamports !== undefined && tip > maxTipLamports) return { ok: false, reason: "TIP_ABOVE_MAX_TIP_LAMPORTS" };
  if (preTipLamports - tip < minProfitLamports || minProfitLamports < 1n) return { ok: false, reason: "TIP_BREACHES_MIN_NET_PROFIT" };
  return { ok: true, model: TIP_MODEL_DYNAMIC, tip, tier: r.tier };
}

function kernelOut(kind, amount, view) {
  if (amount <= 0n) return null;
  try {
    if (!Object.hasOwn(KERNELS, kind)) return null;
    const q = KERNELS[kind](amount, view);
    if (q.exhausted || q.amountOutNet <= 0n) return null;
    return q.amountOutNet;
  } catch (err) {
    if (err instanceof SpeedKernelRefusal) return null;
    throw err;
  }
}

/**
 * Exact worst-case round trip for one borrow (null = not fillable):
 *   DISCOUNT (buy LST on the DEX, instant-unstake on Sanctum): lstOut = dex(b); lstMin = lstOut * (1 - slip); out = unstake(lstMin).
 *   PREMIUM  (mint LST on Sanctum, sell on the DEX):          lst = mint(b);   lstMin = lst * (1 - slip);    out = dex(lstMin).
 * Floors on every amount received; the Sanctum reserve bounds an unstake.
 */
export function lstRoundTripOut({ direction, kind, view, sanctum, slippageBp, borrowLamports }) {
  const b = borrowLamports;
  if (direction === ARB_DIRECTIONS.DISCOUNT_UNSTAKE) {
    const lstOut = kernelOut(kind, b, view);
    if (lstOut === null) return null;
    const lstMin = mulDivDown(lstOut, BPS - slippageBp, BPS);
    const solOut = mulDivDown(mulDivDown(lstMin, sanctum.navSolPerLst, RATE_SCALE), BPS - sanctum.unstakeFeeBp, BPS);
    if (sanctum.reserveSolLamports !== null && solOut > sanctum.reserveSolLamports) return null;
    return { solOut, lstOut, lstMin, lstIn: null };
  }
  const lstIn = mulDivDown(mulDivDown(b, BPS - sanctum.mintFeeBp, BPS), RATE_SCALE, sanctum.navSolPerLst);
  const lstMin = mulDivDown(lstIn, BPS - slippageBp, BPS);
  const solOut = kernelOut(kind, lstMin, view);
  if (solOut === null) return null;
  return { solOut, lstOut: null, lstMin, lstIn };
}

const DIRECTION_TAG = Object.freeze({
  [ARB_DIRECTIONS.DISCOUNT_UNSTAKE]: "discount",
  [ARB_DIRECTIONS.PREMIUM_MINT_SELL]: "premium",
});

/** Evaluates one (LST, pool, direction): optimal borrow, exact economics, and the typed scanner entry (or a refusal). */
export function evaluateLstFlashPair({ lst, pool, direction, reserve, snapshotSlot, headSlot, config, jitoConfig = {}, tipCalibrator = null }) {
  // Own keys only: an unknown direction (or a prototype name such as "constructor") is refused, never tagged or priced.
  const tag = Object.hasOwn(DIRECTION_TAG, direction) ? DIRECTION_TAG[direction] : null;
  const opportunityId = `live-${lst.lstSymbol}-${pool.dexVenue}-${pool.poolTag ?? "p0"}-${tag ?? "unknown"}-${snapshotSlot}`;
  const refuse = (reason, detail = "") => ({ ok: false, opportunityId, reason, detail });
  if (tag === null) return refuse("UNSUPPORTED_DIRECTION");
  if (opportunityId.length > MAX_OPPORTUNITY_ID_CHARS) return refuse("OPPORTUNITY_ID_TOO_LONG");
  const view = direction === ARB_DIRECTIONS.DISCOUNT_UNSTAKE ? pool.buy : pool.sell;
  if (!view) return refuse("POOL_VIEW_MISSING");

  let slippageBp;
  let minProfit;
  let microLamportsPerCu;
  let tipShareBps;
  let maxTipShareBps;
  let maxTipLamports;
  let tipPolicy;
  try {
    slippageBp = toStrictBigInt(jitoConfig.lstSlippageBufferBp ?? DEFAULT_LST_SLIPPAGE_BUFFER_BP, "lstSlippageBufferBp", { min: 0n, max: 500n });
    minProfit = toStrictBigInt(jitoConfig.minProfitLamports ?? DEFAULT_MIN_PROFIT_LAMPORTS, "minProfitLamports", { min: 1n });
    microLamportsPerCu = toStrictBigInt(jitoConfig.microLamportsPerCu ?? 0n, "microLamportsPerCu", { min: 0n });
    // Same bounds as loadRunnerConfig / jito_tip_engine: target <= 10,000 bp, clamped by the max share (<= 9,500 bp).
    tipShareBps = toStrictBigInt(jitoConfig.targetTipShareBp ?? DEFAULT_TARGET_TIP_SHARE_BP, "targetTipShareBp", { min: 0n, max: BPS });
    maxTipShareBps = toStrictBigInt(jitoConfig.maxTipShareBp ?? DEFAULT_MAX_TIP_SHARE_BP, "maxTipShareBp", { min: 1n, max: 9_500n });
    maxTipLamports =
      jitoConfig.maxTipLamports === null || jitoConfig.maxTipLamports === undefined
        ? null
        : toStrictBigInt(jitoConfig.maxTipLamports, "maxTipLamports", { min: JITO_MIN_TIP_LAMPORTS });
    tipPolicy = resolveProducerTipPolicy(jitoConfig, tipCalibrator);
  } catch (err) {
    return refuse("INVALID_PRODUCER_CONFIG", errText(err, 100));
  }

  const ceiling = producerSearchMaxBorrow({ config, jitoConfig, reserve });
  if (!ceiling.ok) return refuse(ceiling.reason, ceiling.detail);
  const maxBorrow = ceiling.maxBorrow;

  const flashAt = (amount) =>
    computeKaminoFlashFee({ amount, flashLoanFeeSf: reserve.flashLoanFeeSf, referralFeeBps: reserve.referralFeeBps });
  const probe = flashAt(config.minBorrowLamports);
  if (!probe.ok) return refuse(probe.reason, probe.detail ?? "");
  if (!probe.withinFeeCeiling) return refuse("KAMINO_FLASH_FEE_EXCEEDS_1BP_CEILING");

  const evaluate = (borrowLamports) => {
    const trip = lstRoundTripOut({ direction, kind: pool.kind, view, sanctum: lst.sanctum, slippageBp, borrowLamports });
    if (trip === null) return null;
    const flash = flashAt(borrowLamports);
    if (!flash.ok) return null;
    return { value: trip.solOut - borrowLamports - flash.totalFee, flashFeeLamports: flash.totalFee, ...trip };
  };
  const search = searchOptimalBorrow({ evaluate, minBorrow: config.minBorrowLamports, maxBorrow, step: config.borrowStepLamports });
  if (!search.ok) return { ...refuse(search.reason, search.detail ?? ""), evaluations: search.evaluations };

  const borrow = search.borrow;
  const best = search.best;
  const surplus = best.value;
  const baseFee = SOL_BASE_SIGNATURE_FEE_LAMPORTS;
  const priorityFee = mulDivUp(pool.computeUnits, microLamportsPerCu, 1_000_000n);
  const preTip = surplus - baseFee - priorityFee;
  const tipped = producerTipLamports({ preTipLamports: preTip, minProfitLamports: minProfit, tipShareBps, maxTipShareBps, maxTipLamports, policy: tipPolicy, tipCalibrator });
  if (!tipped.ok) return { ...refuse("NET_BELOW_MIN_PROFIT", `${tipped.reason} at borrow ${borrow}`), evaluations: search.evaluations };
  const tip = tipped.tip;
  const net = preTip - tip;
  const exact = {
    borrowLamports: borrow,
    solOutLamports: best.solOut,
    flashFeeLamports: best.flashFeeLamports,
    surplusLamports: surplus,
    baseFeeLamports: baseFee,
    priorityFeeLamports: priorityFee,
    tipLamports: tip,
    netProfitLamports: net,
    lstOut: best.lstOut,
    lstIn: best.lstIn,
    lstMin: best.lstMin,
    // W68: only present under the dynamic auction, so FLAT_SHARE output stays byte-identical to the pre-W68 producer.
    ...(tipped.model === TIP_MODEL_DYNAMIC ? { tipModel: tipped.model, tipTier: tipped.tier } : {}),
  };
  if (net < minProfit) {
    return { ...refuse("NET_BELOW_MIN_PROFIT", `net ${net} < ${minProfit} at borrow ${borrow}`), evaluations: search.evaluations, exact };
  }

  // Effective execution price, rounded against us, so the scanner's linear model can only price below the exact quote.
  let dexSpotSolPerLst;
  if (direction === ARB_DIRECTIONS.DISCOUNT_UNSTAKE) {
    dexSpotSolPerLst = mulDivUp(borrow, RATE_SCALE, best.lstOut);
    if (!(dexSpotSolPerLst < lst.sanctum.navSolPerLst)) return refuse("DIRECTION_AMBIGUOUS");
  } else {
    dexSpotSolPerLst = mulDivDown(best.solOut * RATE_SCALE, BPS, best.lstIn * (BPS - slippageBp));
    if (!(dexSpotSolPerLst > lst.sanctum.navSolPerLst)) return refuse("DIRECTION_AMBIGUOUS");
  }

  const opportunity = {
    opportunityId,
    source: PRODUCER_SOURCE,
    pricingModel: PRICING_MODEL,
    lstSymbol: lst.lstSymbol,
    dexVenue: pool.dexVenue,
    flashProvider: "klend",
    sanctumVenue: lst.sanctum.venue,
    borrowSolLamports: borrow,
    sanctumNavSolPerLst: lst.sanctum.navSolPerLst,
    dexSpotSolPerLst,
    sanctumFeeBp: direction === ARB_DIRECTIONS.DISCOUNT_UNSTAKE ? lst.sanctum.unstakeFeeBp : lst.sanctum.mintFeeBp,
    dexFeeBp: 0n,
    priceImpactBp: 0n,
    slippageBufferBp: slippageBp,
    kaminoReserve: {
      lendingMarket: reserve.lendingMarket,
      flashLoanFeeSf: reserve.flashLoanFeeSf,
      referralFeeBps: reserve.referralFeeBps,
    },
    ...(direction === ARB_DIRECTIONS.DISCOUNT_UNSTAKE && lst.sanctum.reserveSolLamports !== null
      ? { sanctumReserveSolLamports: lst.sanctum.reserveSolLamports }
      : {}),
    computeUnits: pool.computeUnits,
    sanctumSlot: lst.sanctum.slot,
    dexSlot: pool.slot,
    currentSlot: headSlot,
    producer: {
      schema: LIVE_PRODUCER_SCHEMA,
      direction,
      snapshotSlot,
      evaluations: search.evaluations,
      feasibleMaxBorrowLamports: search.feasibleMaxBorrow,
      borrowRange: { min: config.minBorrowLamports, max: maxBorrow, step: config.borrowStepLamports },
      exact,
    },
  };
  return { ok: true, opportunityId, reason: "OK", opportunity, netProfitLamports: net, evaluations: search.evaluations };
}

// -----------------------------------------------------------------------------
// W68: 3-hop triangular KLend flash cycles WSOL -> A -> B -> WSOL
// -----------------------------------------------------------------------------

function triToken(value) {
  const sym = String(value ?? "").trim();
  if (isDriftLst(sym) || isBlockedProtocol(sym)) return { blocked: true };
  return Object.hasOwn(TRIANGULAR_TOKEN_MINTS, sym) ? { symbol: sym } : { unsupported: true };
}

/**
 * Validates the optional `crossPools` array of an `apex.sol_jito_bot.live_pool_snapshot.v1` document (absent = no cross edges):
 *   crossPools: [{ address, dexVenue, kind, slot, computeUnits?, tokenA, tokenB, aToB?, bToA?, programId? }]
 * `tokenA` / `tokenB` are symbols from `TRIANGULAR_TOKEN_MINTS`; `aToB` is the venue's exact-input tokenA -> tokenB kernel view,
 * `bToA` the reverse. Every entry needs its own pool account (the distinct-pool rule keys on it). Drift / dSOL anywhere refuses.
 */
export function normalizeCrossPools(raw) {
  const rejections = [];
  const pools = [];
  if (raw === undefined || raw === null) return { pools, rejections };
  if (!Array.isArray(raw)) throw new RangeError("crossPools must be an array");
  const seen = new Set();
  for (const [i, p] of raw.slice(0, MAX_CROSS_POOLS).entries()) {
    const where = `crossPools[${i}]`;
    const venue = String(p?.dexVenue ?? "").trim().toLowerCase();
    const a = triToken(p?.tokenA);
    const b = triToken(p?.tokenB);
    if (a.blocked || b.blocked || blockedIn(venue, p?.programId, p?.address, p?.kind) || isDriftLst(p?.address) || p?.address === DRIFT_DSOL_MINT) {
      rejections.push({ reason: "BLOCKED_PROTOCOL_DRIFT", where });
      continue;
    }
    if (a.unsupported || b.unsupported || a.symbol === b.symbol) {
      rejections.push({ reason: "UNSUPPORTED_CROSS_TOKEN", where });
      continue;
    }
    if (!PUBKEY_RE.test(String(p?.address ?? ""))) {
      rejections.push({ reason: "INVALID_POOL_ADDRESS", where });
      continue;
    }
    const address = String(p.address);
    if (seen.has(address)) {
      rejections.push({ reason: "DUPLICATE_POOL", where });
      continue;
    }
    seen.add(address);
    const kind = Object.hasOwn(PRODUCIBLE_VENUE_KINDS, venue) ? PRODUCIBLE_VENUE_KINDS[venue] : null;
    if (!kind || !Object.hasOwn(VERIFIED_CLMM_VENUES, venue)) {
      rejections.push({ reason: "UNPRODUCIBLE_VENUE", where });
      continue;
    }
    if (String(p.kind ?? "") !== kind) {
      rejections.push({ reason: "POOL_KIND_MISMATCH", where });
      continue;
    }
    try {
      pools.push(
        Object.freeze({
          address,
          dexVenue: venue,
          kind,
          tokenA: a.symbol,
          tokenB: b.symbol,
          slot: toStrictBigInt(p.slot, "crossPool.slot", { min: 1n }),
          computeUnits:
            p.computeUnits === undefined || p.computeUnits === null
              ? VERIFIED_CLMM_VENUES[venue].defaultCu
              : toStrictBigInt(p.computeUnits, "crossPool.computeUnits", { min: 1n, max: 1_400_000n }),
          aToB: p.aToB && typeof p.aToB === "object" ? decodeKernelInts(p.aToB) : null,
          bToA: p.bToA && typeof p.bToA === "object" ? decodeKernelInts(p.bToA) : null,
        }),
      );
    } catch (err) {
      rejections.push({ reason: "INVALID_POOL_STATE", where, detail: errText(err, 100) });
    }
  }
  return { pools, rejections };
}

function poolShortTag(venue, key) {
  const short = Object.hasOwn(VENUE_SHORT, venue) ? VENUE_SHORT[venue] : "pool";
  return key.startsWith("sanctum:") ? short : `${short}:${key.split("/").pop().slice(0, 8)}`;
}

/**
 * Directed exact edges of the token graph: `lsts[].pools` (WSOL <-> LST, the DEX views), Sanctum mint (WSOL -> LST) and unstake
 * (LST -> WSOL), and every `crossPools` direction. `poolKey` is the pool ACCOUNT (or the Sanctum venue, one program-wide pool;
 * an address-less LST pool gets a per-LST synthetic key), so the distinct-pool rule also forbids reusing Sanctum twice.
 */
export function buildTriangularEdges(snap, crossPools) {
  const edges = [];
  for (const lst of snap.lsts) {
    if (isDriftLst(lst.lstSymbol) || !Object.hasOwn(TRIANGULAR_TOKEN_MINTS, lst.lstSymbol)) continue;
    const s = lst.sanctum;
    const skey = `sanctum:${s.venue}`;
    edges.push({ from: WSOL, to: lst.lstSymbol, type: "sanctum_mint", venue: s.venue, poolKey: skey, slot: s.slot, computeUnits: SANCTUM_HOP_COMPUTE_UNITS, sanctum: s });
    edges.push({ from: lst.lstSymbol, to: WSOL, type: "sanctum_unstake", venue: s.venue, poolKey: skey, slot: s.slot, computeUnits: SANCTUM_HOP_COMPUTE_UNITS, sanctum: s });
    for (const pool of lst.pools) {
      const key = PUBKEY_RE.test(pool.poolTag) ? pool.poolTag : `${lst.lstSymbol}/${pool.dexVenue}/${pool.poolTag}`;
      const base = { type: "dex", venue: pool.dexVenue, kind: pool.kind, poolKey: key, slot: pool.slot, computeUnits: pool.computeUnits };
      if (pool.buy) edges.push({ ...base, from: WSOL, to: lst.lstSymbol, view: pool.buy });
      if (pool.sell) edges.push({ ...base, from: lst.lstSymbol, to: WSOL, view: pool.sell });
    }
  }
  for (const p of crossPools) {
    const base = { type: "dex", venue: p.dexVenue, kind: p.kind, poolKey: p.address, slot: p.slot, computeUnits: p.computeUnits };
    if (p.aToB) edges.push({ ...base, from: p.tokenA, to: p.tokenB, view: p.aToB });
    if (p.bToA) edges.push({ ...base, from: p.tokenB, to: p.tokenA, view: p.bToA });
  }
  return edges.map((e) => Object.freeze({ ...e, tag: poolShortTag(e.venue, e.poolKey) }));
}

/** Exact output of one hop (null = not fillable). Floors on every amount received; the Sanctum reserve bounds an unstake. */
export function triangularHopOut(edge, amount) {
  if (amount <= 0n) return null;
  if (edge.type === "dex") return kernelOut(edge.kind, amount, edge.view);
  const s = edge.sanctum;
  if (edge.type === "sanctum_mint") {
    const out = mulDivDown(mulDivDown(amount, BPS - s.mintFeeBp, BPS), RATE_SCALE, s.navSolPerLst);
    return out > 0n ? out : null;
  }
  if (edge.type === "sanctum_unstake") {
    const out = mulDivDown(mulDivDown(amount, s.navSolPerLst, RATE_SCALE), BPS - s.unstakeFeeBp, BPS);
    if (s.reserveSolLamports !== null && out > s.reserveSolLamports) return null;
    return out > 0n ? out : null;
  }
  return null;
}

/**
 * Exact worst case of one cycle for one borrow: every hop's on-chain minimum (`out * (1 - slip)`, floored) is what the next hop
 * sells, and the final WSOL is floored the same way, so `solOut` can only under-state what the chain returns.
 */
export function triangularCycleOut({ hops, slippageBp, borrowLamports }) {
  let amount = borrowLamports;
  const outs = [];
  const mins = [];
  for (const edge of hops) {
    const out = triangularHopOut(edge, amount);
    if (out === null) return null;
    const min = mulDivDown(out, BPS - slippageBp, BPS);
    if (min <= 0n) return null;
    outs.push(out);
    mins.push(min);
    amount = min;
  }
  return { solOut: amount, hopOuts: outs, hopMins: mins };
}

/** Enumerates distinct-pool WSOL -> A -> B -> WSOL cycles (A, B distinct non-WSOL tokens), sorted by id, deterministic. */
export function enumerateTriangularCycles(edges, snapshotSlot) {
  const from = new Map();
  for (const e of edges) {
    if (!from.has(e.from)) from.set(e.from, []);
    from.get(e.from).push(e);
  }
  const cycles = [];
  for (const e1 of from.get(WSOL) ?? []) {
    const a = e1.to;
    for (const e2 of from.get(a) ?? []) {
      const b = e2.to;
      if (b === WSOL || b === a) continue;
      for (const e3 of from.get(b) ?? []) {
        if (e3.to !== WSOL) continue;
        const keys = new Set([e1.poolKey, e2.poolKey, e3.poolKey]);
        if (keys.size !== 3) continue; // zero same-pool self-loop: three distinct pool accounts
        const id = `tri-${a}-${b}-${e1.tag}-${e2.tag}-${e3.tag}-${snapshotSlot}`;
        cycles.push({ id, tokens: [WSOL, a, b, WSOL], hops: [e1, e2, e3] });
      }
    }
  }
  cycles.sort((x, y) => (x.id < y.id ? -1 : x.id > y.id ? 1 : 0));
  return cycles;
}

/** Evaluates one triangular cycle: optimal borrow, exact economics after the KLend fee and the (flat or dynamic) Jito tip. */
export function evaluateTriangularCycle({ cycle, reserve, snapshotSlot, headSlot, config, jitoConfig = {}, tipCalibrator = null }) {
  const opportunityId = cycle.id;
  const refuse = (reason, detail = "") => ({ ok: false, opportunityId, reason, detail });
  if (opportunityId.length > MAX_OPPORTUNITY_ID_CHARS) return refuse("OPPORTUNITY_ID_TOO_LONG");
  if (new Set(cycle.hops.map((h) => h.poolKey)).size !== cycle.hops.length) return refuse("SAME_POOL_SELF_LOOP");
  for (const h of cycle.hops) if (blockedIn(h.venue, h.poolKey, h.from, h.to) || isDriftLst(h.from) || isDriftLst(h.to)) return refuse("BLOCKED_PROTOCOL_DRIFT");
  let slippageBp;
  let minProfit;
  let microLamportsPerCu;
  let tipShareBps;
  let maxTipShareBps;
  let maxTipLamports;
  let tipPolicy;
  try {
    slippageBp = toStrictBigInt(jitoConfig.lstSlippageBufferBp ?? DEFAULT_LST_SLIPPAGE_BUFFER_BP, "lstSlippageBufferBp", { min: 0n, max: 500n });
    minProfit = toStrictBigInt(jitoConfig.minProfitLamports ?? DEFAULT_MIN_PROFIT_LAMPORTS, "minProfitLamports", { min: 1n });
    microLamportsPerCu = toStrictBigInt(jitoConfig.microLamportsPerCu ?? 0n, "microLamportsPerCu", { min: 0n });
    tipShareBps = toStrictBigInt(jitoConfig.targetTipShareBp ?? DEFAULT_TARGET_TIP_SHARE_BP, "targetTipShareBp", { min: 0n, max: BPS });
    maxTipShareBps = toStrictBigInt(jitoConfig.maxTipShareBp ?? DEFAULT_MAX_TIP_SHARE_BP, "maxTipShareBp", { min: 1n, max: 9_500n });
    maxTipLamports =
      jitoConfig.maxTipLamports === null || jitoConfig.maxTipLamports === undefined
        ? null
        : toStrictBigInt(jitoConfig.maxTipLamports, "maxTipLamports", { min: JITO_MIN_TIP_LAMPORTS });
    tipPolicy = resolveProducerTipPolicy(jitoConfig, tipCalibrator);
  } catch (err) {
    return refuse("INVALID_PRODUCER_CONFIG", errText(err, 100));
  }
  const ceiling = producerSearchMaxBorrow({ config, jitoConfig, reserve });
  if (!ceiling.ok) return refuse(ceiling.reason, ceiling.detail);
  const maxBorrow = ceiling.maxBorrow;
  const flashAt = (amount) => computeKaminoFlashFee({ amount, flashLoanFeeSf: reserve.flashLoanFeeSf, referralFeeBps: reserve.referralFeeBps });
  const probe = flashAt(config.minBorrowLamports);
  if (!probe.ok) return refuse(probe.reason, probe.detail ?? "");
  if (!probe.withinFeeCeiling) return refuse("KAMINO_FLASH_FEE_EXCEEDS_1BP_CEILING");

  const evaluate = (borrowLamports) => {
    const trip = triangularCycleOut({ hops: cycle.hops, slippageBp, borrowLamports });
    if (trip === null) return null;
    const flash = flashAt(borrowLamports);
    if (!flash.ok) return null;
    return { value: trip.solOut - borrowLamports - flash.totalFee, flashFeeLamports: flash.totalFee, ...trip };
  };
  const search = searchOptimalBorrow({ evaluate, minBorrow: config.minBorrowLamports, maxBorrow, step: config.borrowStepLamports });
  if (!search.ok) return { ...refuse(search.reason, search.detail ?? ""), evaluations: search.evaluations };
  const borrow = search.borrow;
  const best = search.best;
  const surplus = best.value;
  const computeUnits = cycle.hops.reduce((acc, h) => acc + h.computeUnits, 0n);
  if (computeUnits > SOL_MAX_TX_COMPUTE_UNITS) {
    return { ...refuse("CU_LIMIT_EXCEEDED", `3-hop compute ${computeUnits} > ${SOL_MAX_TX_COMPUTE_UNITS}`), evaluations: search.evaluations };
  }
  const baseFee = SOL_BASE_SIGNATURE_FEE_LAMPORTS;
  const priorityFee = mulDivUp(computeUnits, microLamportsPerCu, 1_000_000n);
  const preTip = surplus - baseFee - priorityFee;
  const tipped = producerTipLamports({ preTipLamports: preTip, minProfitLamports: minProfit, tipShareBps, maxTipShareBps, maxTipLamports, policy: tipPolicy, tipCalibrator });
  if (!tipped.ok) return { ...refuse("NET_BELOW_MIN_PROFIT", `${tipped.reason} at borrow ${borrow}`), evaluations: search.evaluations };
  const tip = tipped.tip;
  const net = preTip - tip;
  const exact = {
    borrowLamports: borrow,
    solOutLamports: best.solOut,
    flashFeeLamports: best.flashFeeLamports,
    surplusLamports: surplus,
    baseFeeLamports: baseFee,
    priorityFeeLamports: priorityFee,
    tipLamports: tip,
    tipModel: tipped.model,
    ...(tipped.tier ? { tipTier: tipped.tier } : {}),
    netProfitLamports: net,
  };
  if (net < minProfit || net < 1n) {
    return { ...refuse("NET_BELOW_MIN_PROFIT", `net ${net} < ${minProfit} at borrow ${borrow}`), evaluations: search.evaluations, exact };
  }
  let amountIn = borrow;
  const route = cycle.hops.map((h, i) => {
    const leg = {
      hop: i + 1,
      tokenIn: h.from,
      tokenOut: h.to,
      venue: h.venue,
      edgeType: h.type,
      pool: h.poolKey.startsWith("sanctum:") ? h.venue : h.poolKey,
      slot: h.slot,
      computeUnits: h.computeUnits,
      amountIn,
      amountOut: best.hopOuts[i],
      minAmountOut: best.hopMins[i],
    };
    amountIn = best.hopMins[i];
    return leg;
  });
  const opportunity = {
    opportunityId,
    kind: TRIANGULAR_KIND,
    source: PRODUCER_SOURCE,
    pricingModel: PRICING_MODEL,
    executable: false,
    executionStatus: TRIANGULAR_EXECUTION_STATUS,
    flashProvider: "klend",
    tokens: [...cycle.tokens],
    route,
    borrowSolLamports: borrow,
    slippageBufferBp: slippageBp,
    kaminoReserve: { lendingMarket: reserve.lendingMarket, flashLoanFeeSf: reserve.flashLoanFeeSf, referralFeeBps: reserve.referralFeeBps },
    computeUnits,
    currentSlot: headSlot,
    netProfitLamports: net,
    producer: {
      schema: LIVE_PRODUCER_SCHEMA,
      hops: 3,
      snapshotSlot,
      evaluations: search.evaluations,
      feasibleMaxBorrowLamports: search.feasibleMaxBorrow,
      borrowRange: { min: config.minBorrowLamports, max: maxBorrow, step: config.borrowStepLamports },
      exact,
    },
  };
  return { ok: true, opportunityId, reason: "OK", opportunity, netProfitLamports: net, evaluations: search.evaluations };
}

/**
 * Pure, deterministic producer step over one snapshot document: same document + head slot + config => same entries, same order
 * (net profit descending, then id). Refuses the whole snapshot when it is malformed or any shared component (reserve, snapshot
 * slot) is stale against `headSlot`; a stale LST or pool only skips that entry.
 */
export function produceFromSnapshot({ doc, headSlot, config, jitoConfig = {}, tipCalibrator = null }) {
  const counts = {};
  const samples = [];
  const reject = (reason, where, detail = "") => {
    counts[reason] = (counts[reason] ?? 0) + 1;
    if (samples.length < MAX_REJECTION_SAMPLES) samples.push({ reason, where, ...(detail ? { detail: String(detail).slice(0, 120) } : {}) });
  };
  const empty = (reason, detail = "") => ({
    schema: LIVE_PRODUCER_SCHEMA,
    ok: false,
    reason,
    detail,
    headSlot: headSlot ?? null,
    snapshotSlot: null,
    lstOpportunities: [],
    triangularOpportunities: [],
    evaluatedPairs: 0,
    evaluatedTriangularCycles: 0,
    producedCount: 0,
    triangularProducedCount: 0,
    quoteEvaluations: 0,
    rejections: { counts, samples },
  });
  let head;
  let maxSlotLag;
  try {
    head = toStrictBigInt(headSlot, "headSlot", { min: 1n });
    maxSlotLag = toStrictBigInt(jitoConfig.maxSlotLag ?? DEFAULT_MAX_SLOT_LAG, "maxSlotLag", { min: 0n });
  } catch (err) {
    return empty("HEAD_SLOT_UNAVAILABLE", errText(err, 100));
  }
  let snap;
  try {
    snap = normalizePoolSnapshot(doc);
  } catch (err) {
    return empty("POOL_SNAPSHOT_INVALID", errText(err, 160));
  }
  for (const r of snap.rejections) reject(r.reason, r.where, r.detail);
  for (const [label, dataSlot] of [["snapshotSlot", snap.slot], ["kaminoReserveSlot", snap.reserve.slot]]) {
    const fresh = checkSlotFreshness({ dataSlot, currentSlot: head, maxSlotLag, label });
    if (!fresh.ok) return { ...empty(fresh.reason, fresh.detail), snapshotSlot: snap.slot };
  }

  const produced = [];
  let evaluatedPairs = 0;
  let quoteEvaluations = 0;
  for (const lst of snap.lsts) {
    const sanctumFresh = checkSlotFreshness({ dataSlot: lst.sanctum.slot, currentSlot: head, maxSlotLag, label: "sanctumSlot" });
    if (!sanctumFresh.ok) {
      reject(sanctumFresh.reason, lst.lstSymbol, sanctumFresh.detail);
      continue;
    }
    for (const pool of lst.pools) {
      const poolFresh = checkSlotFreshness({ dataSlot: pool.slot, currentSlot: head, maxSlotLag, label: "dexSlot" });
      if (!poolFresh.ok) {
        reject(poolFresh.reason, `${lst.lstSymbol}/${pool.dexVenue}`, poolFresh.detail);
        continue;
      }
      for (const direction of [ARB_DIRECTIONS.DISCOUNT_UNSTAKE, ARB_DIRECTIONS.PREMIUM_MINT_SELL]) {
        if (!(direction === ARB_DIRECTIONS.DISCOUNT_UNSTAKE ? pool.buy : pool.sell)) continue;
        evaluatedPairs += 1;
        let res;
        try {
          res = evaluateLstFlashPair({
            lst,
            pool,
            direction,
            reserve: snap.reserve,
            snapshotSlot: snap.slot,
            headSlot: head,
            config,
            jitoConfig,
            tipCalibrator,
          });
        } catch (err) {
          // One pool's unexpected error never takes down the others (it produces nothing).
          res = { ok: false, opportunityId: `${lst.lstSymbol}/${pool.dexVenue}`, reason: "PAIR_EVALUATION_ERROR", detail: errText(err, 100) };
        }
        quoteEvaluations += res.evaluations ?? 0;
        if (res.ok) produced.push(res);
        else reject(res.reason, res.opportunityId, res.detail);
      }
    }
  }
  produced.sort((a, b) =>
    a.netProfitLamports !== b.netProfitLamports
      ? a.netProfitLamports > b.netProfitLamports
        ? -1
        : 1
      : a.opportunityId < b.opportunityId
        ? -1
        : a.opportunityId > b.opportunityId
          ? 1
          : 0,
  );
  // Defense in depth: one entry per opportunity id (the best, since `produced` is sorted by net first).
  const seenIds = new Set();
  const unique = produced.filter((r) => {
    if (seenIds.has(r.opportunityId)) {
      reject("DUPLICATE_OPPORTUNITY_ID", r.opportunityId);
      return false;
    }
    seenIds.add(r.opportunityId);
    return true;
  });
  const lstOpportunities = unique.slice(0, MAX_PRODUCED_PER_CYCLE).map((r) => r.opportunity);

  // W68: 3-hop triangular cycles, only when the snapshot carries the optional `crossPools` graph (absent = pre-W68 output).
  const triangular = [];
  let evaluatedTriangularCycles = 0;
  if (config?.triangular !== false && doc.crossPools !== undefined && doc.crossPools !== null) {
    let cross = null;
    try {
      cross = normalizeCrossPools(doc.crossPools);
    } catch (err) {
      reject("INVALID_CROSS_POOLS", "crossPools", errText(err, 100));
    }
    if (cross) {
      for (const r of cross.rejections) reject(r.reason, r.where, r.detail);
      const fresh = buildTriangularEdges(snap, cross.pools).filter((e) => {
        const f = checkSlotFreshness({ dataSlot: e.slot, currentSlot: head, maxSlotLag, label: "hopSlot" });
        if (!f.ok) reject(f.reason, `${e.from}->${e.to}/${e.tag}`, f.detail);
        return f.ok;
      });
      const cycles = enumerateTriangularCycles(fresh, snap.slot);
      const cap = Number.isSafeInteger(config?.maxTriangularCycles) ? config.maxTriangularCycles : DEFAULT_MAX_TRIANGULAR_CYCLES;
      if (cycles.length > cap) reject("TRIANGULAR_CYCLE_CAP", "crossPools", `${cycles.length} cycles > ${cap}`);
      for (const cycle of cycles.slice(0, cap)) {
        evaluatedTriangularCycles += 1;
        let res;
        try {
          res = evaluateTriangularCycle({ cycle, reserve: snap.reserve, snapshotSlot: snap.slot, headSlot: head, config, jitoConfig, tipCalibrator });
        } catch (err) {
          res = { ok: false, opportunityId: cycle.id, reason: "CYCLE_EVALUATION_ERROR", detail: errText(err, 100) };
        }
        quoteEvaluations += res.evaluations ?? 0;
        if (res.ok) triangular.push(res);
        else reject(res.reason, res.opportunityId, res.detail);
      }
      triangular.sort((a, b) =>
        a.netProfitLamports !== b.netProfitLamports
          ? a.netProfitLamports > b.netProfitLamports
            ? -1
            : 1
          : a.opportunityId < b.opportunityId
            ? -1
            : a.opportunityId > b.opportunityId
              ? 1
              : 0,
      );
    }
  }
  const triSeen = new Set();
  const triUnique = triangular.filter((r) => {
    if (triSeen.has(r.opportunityId) || seenIds.has(r.opportunityId)) {
      reject("DUPLICATE_OPPORTUNITY_ID", r.opportunityId);
      return false;
    }
    triSeen.add(r.opportunityId);
    return true;
  });
  const triangularOpportunities = triUnique.slice(0, MAX_PRODUCED_PER_CYCLE).map((r) => r.opportunity);
  let tipModel = TIP_MODEL_FLAT;
  try {
    tipModel = resolveProducerTipPolicy(jitoConfig, tipCalibrator).model;
  } catch {
    tipModel = "INVALID";
  }
  return {
    schema: LIVE_PRODUCER_SCHEMA,
    ok: true,
    reason: "OK",
    headSlot: head,
    snapshotSlot: snap.slot,
    lstOpportunities,
    triangularOpportunities,
    evaluatedPairs,
    evaluatedTriangularCycles,
    producedCount: lstOpportunities.length,
    triangularProducedCount: triangularOpportunities.length,
    bestNetProfitLamports: unique[0]?.netProfitLamports ?? 0n,
    bestTriangularNetProfitLamports: triUnique[0]?.netProfitLamports ?? 0n,
    tipModel,
    quoteEvaluations,
    rejections: { counts, samples },
  };
}

/**
 * The runner-facing producer: `produce({ headSlot, nowMs, jitoConfig })` reads one snapshot from `source` and returns
 * `produceFromSnapshot`'s result (`lstOpportunities` feed `runScanOnce`). Read-only; never throws for a source failure.
 */
export function createLiveOpportunityProducer({ source, config = loadProducerConfig({}), env = process.env, tipCalibrator = null } = {}) {
  enforceDisarmedMode(env);
  if (!source || typeof source.readSnapshot !== "function") throw new TypeError("a pool snapshot source with readSnapshot() is required");
  if (config?.dynamicTip === true && typeof tipCalibrator !== "function") {
    throw new RangeError("SOL_JITO_PRODUCER_DYNAMIC_TIP=1 needs the calibrateFlashArbTipLamports tip calibrator wired");
  }
  // SOL_JITO_PRODUCER_DYNAMIC_TIP=1: the runner's P50 / P75 / P95 tip floors become the producer's dynamic auction telemetry
  // (an explicit jitoTipFloorP* in jitoConfig always wins).
  const unset = (v) => v === undefined || v === null;
  // Maps only when ALL THREE are unset: a partial explicit set is passed through untouched and refused by the policy.
  const withTipTelemetry = (jitoConfig) =>
    config?.dynamicTip === true &&
    unset(jitoConfig.jitoTipFloorP50Lamports) &&
    unset(jitoConfig.jitoTipFloorP75Lamports) &&
    unset(jitoConfig.jitoTipFloorP95Lamports)
      ? {
          ...jitoConfig,
          jitoTipFloorP50Lamports: jitoConfig.tipFloorP50Lamports,
          jitoTipFloorP75Lamports: jitoConfig.tipFloorP75Lamports,
          jitoTipFloorP95Lamports: jitoConfig.tipFloorP95Lamports,
        }
      : jitoConfig;
  let last = null;
  let lastDoc = null;
  return Object.freeze({
    schema: LIVE_PRODUCER_SCHEMA,
    config,
    sourceKind: source.kind ?? "custom",
    async produce({ headSlot, nowMs = Date.now(), jitoConfig = {} } = {}) {
      enforceDisarmedMode(env);
      let read;
      try {
        read = await source.readSnapshot({ headSlot, nowMs });
      } catch (err) {
        read = { ok: false, reason: "POOL_SNAPSHOT_READ_FAILED", detail: errText(err, 120) };
      }
      const unavailable = (reason, detail = "") => ({
        schema: LIVE_PRODUCER_SCHEMA,
        ok: false,
        reason: String(reason).slice(0, 64),
        detail,
        headSlot: headSlot ?? null,
        snapshotSlot: null,
        lstOpportunities: [],
        triangularOpportunities: [],
        evaluatedPairs: 0,
        evaluatedTriangularCycles: 0,
        producedCount: 0,
        triangularProducedCount: 0,
        quoteEvaluations: 0,
        rejections: { counts: {}, samples: [] },
      });
      if (!read?.ok) {
        last = unavailable(read?.reason ?? "POOL_SNAPSHOT_UNAVAILABLE", read?.detail ?? "");
        lastDoc = null;
        return last;
      }
      // P1-1: a document is only ever exposed (to the SOLJITO-8 fee reader) after it priced cleanly; cleared first, so a
      // throw, a slot-stale / future / malformed snapshot leaves nothing behind.
      lastDoc = null;
      // P1-2: a live source that verified its own head (`getSlot`, after the accounts) reports it; the cycle prices against the
      // newer of the two heads, so a +1 slot tick during the fetch is not a FUTURE_SLOT_SKEW. Bounded by maxSlotLag.
      let effectiveHead = headSlot;
      if (read.headSlot !== undefined && read.headSlot !== null) {
        let rpcHead;
        let snapHead;
        let lag;
        try {
          rpcHead = toStrictBigInt(headSlot, "headSlot", { min: 1n });
          snapHead = toStrictBigInt(read.headSlot, "snapshot headSlot", { min: 1n });
          lag = toStrictBigInt(jitoConfig.maxSlotLag ?? DEFAULT_MAX_SLOT_LAG, "maxSlotLag", { min: 0n });
        } catch (err) {
          last = { ...unavailable("HEAD_SLOT_UNAVAILABLE", errText(err, 120)) };
          return last;
        }
        if (snapHead > rpcHead + lag) {
          last = unavailable("FUTURE_SLOT_SKEW", `snapshot head ${snapHead} ahead of scan head ${rpcHead} by more than ${lag}`);
          return last;
        }
        if (snapHead > rpcHead) effectiveHead = snapHead;
      }
      last = produceFromSnapshot({ doc: read.doc, headSlot: effectiveHead, config, jitoConfig: withTipTelemetry(jitoConfig), tipCalibrator });
      lastDoc = last.ok ? read.doc : null;
      return last;
    },
    /** W68: the head slot the last successful cycle priced against (null otherwise). */
    latestHeadSlot() {
      return last?.ok && lastDoc ? last.headSlot : null;
    },
    /**
     * W68: the snapshot document the last cycle priced (null after a failed read), for the snapshot-backed SOLJITO-8 KLend fee
     * reader. Read-only view; the caller re-checks age and reserve identity.
     */
    latestSnapshot() {
      return last?.ok ? lastDoc : null;
    },
    /** Viewer-safe summary of the last cycle (counts and slots only; no paths, URLs or keys). */
    statusSummary() {
      if (!last) return { schema: LIVE_PRODUCER_SCHEMA, enabled: true, sourceKind: source.kind ?? "custom", lastCycle: null };
      return {
        schema: LIVE_PRODUCER_SCHEMA,
        enabled: true,
        sourceKind: source.kind ?? "custom",
        ok: last.ok,
        reason: last.reason,
        headSlot: last.headSlot === null ? null : String(last.headSlot),
        snapshotSlot: last.snapshotSlot === null ? null : String(last.snapshotSlot),
        evaluatedPairs: last.evaluatedPairs,
        producedCount: last.producedCount,
        bestNetProfitLamports: String(last.bestNetProfitLamports ?? 0n),
        evaluatedTriangularCycles: last.evaluatedTriangularCycles ?? 0,
        triangularProducedCount: last.triangularProducedCount ?? 0,
        bestTriangularNetProfitLamports: String(last.bestTriangularNetProfitLamports ?? 0n),
        tipModel: last.tipModel ?? TIP_MODEL_FLAT,
        quoteEvaluations: last.quoteEvaluations,
        rejectionCounts: { ...last.rejections.counts },
        ...(typeof source.statusSummary === "function" ? { snapshotSource: source.statusSummary() } : {}),
      };
    },
  });
}
