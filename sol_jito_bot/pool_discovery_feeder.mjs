/**
 * APEX Wave 27 PR 1 — Live Read-Only Pool Discovery & Account Hydration Feeder.
 *
 * Pure Lane A, strictly disarmed, read-only:
 *   - ZERO external npm dependencies: Node 22 built-ins + an injectable `fetch` only.
 *   - HTTP is GET-only against an https host allowlist (no redirects, size-capped, timeout-capped).
 *   - On-chain reads go ONLY through `createSolanaReadOnlyRpcClient` (`getMultipleAccounts`, batched by
 *     100; the 7-method read-only allowlist is untouched). Nothing is signed or broadcast.
 *   - Drift (`drift`, `drift_v2`, program dRiftyHA39...) is blocked fail-closed everywhere: catalog
 *     rows (every short string leaf), program ids, mints and on-chain owners.
 *
 * Pipeline:
 *   1. Catalog: Orca Whirlpool, Raydium CLMM, Meteora DLMM pools + Sanctum Infinity LST entries
 *      (JitoSOL/mSOL/bSOL/INF/dSOL), TVL >= $1,000 (exact BigInt micro-USD, never float compare).
 *   2. Hydration: pool-account OWNER must equal the venue's verified program id; mint accounts must be
 *      initialised SPL-Token / Token-2022 mints. Token-2022 mints are accepted only with benign
 *      extensions + `TransferFeeConfig` (epoch-aware). Transfer hooks and unknown extensions are rejected.
 *   3. Freshness is SLOT-LAG based (`checkSlotFreshness` against the stream/RPC head slot). There is NO
 *      wall-clock TTL: a static mint/config or a quiet pool never "expires" just because time passed.
 *      Static accounts are re-verified only after `staticMaxSlotLag` slots (default one epoch) or when
 *      a transfer-fee mint crosses an epoch boundary (a scheduled fee change can only take effect then).
 *
 * Catalog prices are a COARSE pre-screen input only (the API may lag the chain). Real quoting must use
 * on-chain pool state; this module never claims an opportunity is executable.
 */

import {
  DEFAULT_MAX_SLOT_LAG,
  LAMPORTS_PER_SOL,
  checkSlotFreshness,
  enforceDisarmedMode,
  errText,
  isBlockedProtocol,
  redactUrl,
  toStrictBigInt,
} from "./sol_rpc_safety.mjs";
import { DEFAULT_SOL_PRICE_USD_MICROS } from "./jito_tip_engine.mjs";
import {
  SANCTUM_INFINITY_PROGRAM_ID,
  SUPPORTED_LSTS,
  VERIFIED_CLMM_VENUES,
} from "./lst_clmm_scanner.mjs";

export const SPL_TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA";
export const TOKEN_2022_PROGRAM_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb";
export const WSOL_MINT = "So11111111111111111111111111111111111111112";
export const USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v";

/** $1,000 expressed in micro-USD. */
export const MIN_POOL_TVL_USD_MICROS = 1_000_000_000n;
export const GET_MULTIPLE_ACCOUNTS_BATCH = 100;
/** Solana mainnet-beta epoch length (no warmup). Epoch = floor(slot / 432_000). */
export const SOLANA_SLOTS_PER_EPOCH = 432_000n;
/** Static accounts (mints, owners) are re-verified after this many slots (one epoch). */
export const DEFAULT_STATIC_MAX_SLOT_LAG = SOLANA_SLOTS_PER_EPOCH;
/** Tolerated (read context slot - head slot) when the head was sampled a moment before the read. */
export const DEFAULT_FUTURE_SKEW_TOLERANCE_SLOTS = 8n;
/** Catalog (HTTP) refresh cadence, in slots (~10 min). Slot-based, not a TTL on any account. */
export const DEFAULT_CATALOG_REFRESH_SLOTS = 1_500n;

export const CATALOG_HOST_ALLOWLIST = Object.freeze(
  new Set(["api.orca.so", "api-v3.raydium.io", "dlmm.datapi.meteora.ag", "extra-api.sanctum.so"]),
);

export const DISCOVERY_REJECTION = Object.freeze({
  BLOCKED_PROTOCOL_DRIFT: "BLOCKED_PROTOCOL_DRIFT",
  INVALID_CATALOG_ROW: "INVALID_CATALOG_ROW",
  CATALOG_POOL_TYPE: "CATALOG_POOL_TYPE",
  CATALOG_PROGRAM_MISMATCH: "CATALOG_PROGRAM_MISMATCH",
  CATALOG_WARNING: "CATALOG_WARNING",
  DYNAMIC_FEE_UNSUPPORTED: "DYNAMIC_FEE_UNSUPPORTED",
  TVL_BELOW_MIN: "TVL_BELOW_MIN",
  POOL_ACCOUNT_MISSING: "POOL_ACCOUNT_MISSING",
  POOL_OWNER_MISMATCH: "POOL_OWNER_MISMATCH",
  MINT_ACCOUNT_MISSING: "MINT_ACCOUNT_MISSING",
  MINT_OWNER_UNSUPPORTED: "MINT_OWNER_UNSUPPORTED",
  MINT_NOT_INITIALIZED: "MINT_NOT_INITIALIZED",
  MINT_BAD_LAYOUT: "MINT_BAD_LAYOUT",
  MINT_DECIMALS_MISMATCH: "MINT_DECIMALS_MISMATCH",
  MINT_TOKEN2022_TRANSFER_HOOK: "MINT_TOKEN2022_TRANSFER_HOOK",
  MINT_TOKEN2022_UNSUPPORTED_EXTENSION: "MINT_TOKEN2022_UNSUPPORTED_EXTENSION",
  RPC_READ_ERROR: "RPC_READ_ERROR",
  STALE_SLOT: "STALE_SLOT",
  FUTURE_SLOT_SKEW: "FUTURE_SLOT_SKEW",
  INVALID_SLOT_INPUT: "INVALID_SLOT_INPUT",
  NO_PRICE: "NO_PRICE",
});

// -----------------------------------------------------------------------------
// Small exact-decimal helpers (no float arithmetic anywhere on money/fee/price paths)
// -----------------------------------------------------------------------------

const BASE58_RE = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;
const DECIMAL_RE = /^(\d+)(?:\.(\d+))?(?:[eE]([+-]?\d+))?$/;
const MAX_EXP10 = 400;

export function isBase58Address(value) {
  return typeof value === "string" && BASE58_RE.test(value);
}

/** Parses a non-negative decimal (string or finite number, exponent allowed) to `{digits, exp10}`. */
export function parseDecimalParts(value) {
  let s;
  if (typeof value === "number") {
    if (!Number.isFinite(value) || value < 0) return null;
    s = String(value);
  } else if (typeof value === "string") {
    s = value.trim();
  } else {
    return null;
  }
  const m = DECIMAL_RE.exec(s);
  if (!m) return null;
  const intPart = m[1];
  const fracPart = m[2] ?? "";
  const exp = m[3] === undefined ? 0 : Number.parseInt(m[3], 10);
  if (!Number.isSafeInteger(exp) || Math.abs(exp) > MAX_EXP10) return null;
  return { digits: BigInt(intPart + fracPart), exp10: exp - fracPart.length };
}

/** value * 10^scaleDigits as a BigInt, rounded `down` or `up`; null on invalid / out-of-range input. */
export function decimalToScaled(value, scaleDigits, mode = "down") {
  const parts = parseDecimalParts(value);
  if (!parts) return null;
  const e = parts.exp10 + scaleDigits;
  if (Math.abs(e) > MAX_EXP10) return null;
  if (e >= 0) return parts.digits * 10n ** BigInt(e);
  const div = 10n ** BigInt(-e);
  const q = parts.digits / div;
  return mode === "up" && parts.digits % div !== 0n ? q + 1n : q;
}

/** USD value -> micro-USD (rounded down: TVL is never over-stated). */
export function usdToMicros(value) {
  return decimalToScaled(value, 6, "down");
}

/** Human price (B per A) + on-chain decimals -> exact raw rate `{num, den}` (raw B per raw A). */
export function humanPriceToRawRate(price, decimalsA, decimalsB) {
  const parts = parseDecimalParts(price);
  if (!parts || parts.digits === 0n) return null;
  const e = parts.exp10 + (decimalsB - decimalsA);
  if (Math.abs(e) > MAX_EXP10) return null;
  return e >= 0 ? { num: parts.digits * 10n ** BigInt(e), den: 1n } : { num: parts.digits, den: 10n ** BigInt(-e) };
}

/** Whether any short string leaf of a catalog row touches Drift (fail closed, bounded depth/width). */
export function rowTouchesDrift(value, depth = 0) {
  if (value == null || depth > 5) return false;
  if (typeof value === "string") return value.length <= 256 && isBlockedProtocol(value);
  if (Array.isArray(value)) return value.slice(0, 64).some((v) => rowTouchesDrift(v, depth + 1));
  if (typeof value === "object") {
    return Object.values(value)
      .slice(0, 128)
      .some((v) => rowTouchesDrift(v, depth + 1));
  }
  return false;
}

export function epochOfSlot(slot, slotsPerEpoch = SOLANA_SLOTS_PER_EPOCH) {
  const s = toStrictBigInt(slot, "slot", { min: 0n });
  return s / slotsPerEpoch;
}

// -----------------------------------------------------------------------------
// Token / Token-2022 mint decoding
// -----------------------------------------------------------------------------

const MINT_BASE_LEN = 82;
const TOKEN2022_ACCOUNT_TYPE_OFFSET = 165;
const TOKEN2022_TLV_START = 166;
const U64_MAX = (1n << 64n) - 1n;

export const TOKEN2022_EXTENSION = Object.freeze({
  UNINITIALIZED: 0,
  TRANSFER_FEE_CONFIG: 1,
  MINT_CLOSE_AUTHORITY: 3,
  CONFIDENTIAL_TRANSFER_MINT: 4,
  DEFAULT_ACCOUNT_STATE: 6,
  NON_TRANSFERABLE: 9,
  INTEREST_BEARING_CONFIG: 10,
  PERMANENT_DELEGATE: 12,
  TRANSFER_HOOK: 14,
  CONFIDENTIAL_TRANSFER_FEE_CONFIG: 16,
  METADATA_POINTER: 18,
  TOKEN_METADATA: 19,
  GROUP_POINTER: 20,
  TOKEN_GROUP: 21,
  GROUP_MEMBER_POINTER: 22,
  TOKEN_GROUP_MEMBER: 23,
  CONFIDENTIAL_MINT_BURN: 24,
  SCALED_UI_AMOUNT_CONFIG: 25,
  PAUSABLE_CONFIG: 26,
});

/** Extensions that do not change transfer semantics on a DEX leg (metadata / grouping / close auth). */
const BENIGN_MINT_EXTENSIONS = Object.freeze(new Set([3, 18, 19, 20, 21, 22, 23]));

const EXTENSION_NAMES = Object.freeze(
  Object.fromEntries(Object.entries(TOKEN2022_EXTENSION).map(([name, id]) => [id, name])),
);

function readU64LE(buf, off) {
  return buf.readBigUInt64LE(off);
}

function parseTransferFeeConfig(value) {
  if (value.length !== 108) return null;
  const epochFee = (o) => ({
    epoch: readU64LE(value, o),
    maximumFee: readU64LE(value, o + 8),
    bps: BigInt(value.readUInt16LE(o + 16)),
  });
  const older = epochFee(72);
  const newer = epochFee(90);
  if (older.bps > 10_000n || newer.bps > 10_000n) return null;
  return { older, newer };
}

/** Epoch-aware effective transfer fee (spl-token-2022: newer fee applies once epoch >= newer.epoch). */
export function effectiveTransferFee(config, epoch) {
  const e = toStrictBigInt(epoch, "epoch", { min: 0n });
  const eff = e >= config.newer.epoch ? config.newer : config.older;
  const upperBoundBps = config.older.bps > config.newer.bps ? config.older.bps : config.newer.bps;
  return { epoch: eff.epoch, maximumFee: eff.maximumFee, bps: eff.bps, upperBoundBps };
}

/** spl-token-2022 `calculate_fee`: ceil(amount * bps / 10_000), capped at maximumFee. */
export function computeTransferFee(amount, fee) {
  const a = toStrictBigInt(amount, "amount", { min: 0n });
  if (a === 0n || fee.bps === 0n) return 0n;
  const raw = (a * fee.bps + 9_999n) / 10_000n;
  return raw < fee.maximumFee ? raw : fee.maximumFee;
}

/**
 * Decodes and policy-checks one mint account. Never throws.
 * @param {{owner:string, data:Buffer}} account
 * @param {{epoch:(bigint|number)}} ctx  current epoch (derived from the head slot)
 * @returns {{ok:true, mint:object} | {ok:false, reason:string, detail:string}}
 */
export function parseMintAccount(account, { epoch } = {}) {
  const fail = (reason, detail) => ({ ok: false, reason, detail });
  if (!account || !Buffer.isBuffer(account.data)) return fail("MINT_BAD_LAYOUT", "no account data");
  const { owner, data } = account;
  const isToken2022 = owner === TOKEN_2022_PROGRAM_ID;
  if (owner !== SPL_TOKEN_PROGRAM_ID && !isToken2022) {
    return fail("MINT_OWNER_UNSUPPORTED", `mint owner ${String(owner).slice(0, 44)} is not SPL Token / Token-2022`);
  }
  if (data.length < MINT_BASE_LEN || (!isToken2022 && data.length !== MINT_BASE_LEN)) {
    return fail("MINT_BAD_LAYOUT", `unexpected mint length ${data.length}`);
  }
  const mintAuthorityOption = data.readUInt32LE(0);
  const freezeAuthorityOption = data.readUInt32LE(46);
  if (mintAuthorityOption > 1 || freezeAuthorityOption > 1) {
    return fail("MINT_BAD_LAYOUT", "invalid COption tag");
  }
  if (data[45] !== 1) return fail("MINT_NOT_INITIALIZED", "mint isInitialized !== 1");

  const mint = {
    owner,
    tokenProgram: isToken2022 ? "token-2022" : "spl-token",
    decimals: data[44],
    supply: readU64LE(data, 36),
    hasMintAuthority: mintAuthorityOption === 1,
    hasFreezeAuthority: freezeAuthorityOption === 1,
    extensions: [],
    transferFee: null,
  };
  if (!isToken2022 || data.length === MINT_BASE_LEN) return { ok: true, mint };

  if (data.length < TOKEN2022_TLV_START || data[TOKEN2022_ACCOUNT_TYPE_OFFSET] !== 1) {
    return fail("MINT_BAD_LAYOUT", "Token-2022 account type is not Mint");
  }
  let off = TOKEN2022_TLV_START;
  while (off + 4 <= data.length) {
    const type = data.readUInt16LE(off);
    const len = data.readUInt16LE(off + 2);
    if (type === TOKEN2022_EXTENSION.UNINITIALIZED) break;
    const start = off + 4;
    if (start + len > data.length) return fail("MINT_BAD_LAYOUT", "TLV overruns account data");
    const name = EXTENSION_NAMES[type] ?? `unknown(${type})`;
    mint.extensions.push(name);
    if (type === TOKEN2022_EXTENSION.TRANSFER_HOOK) {
      return fail("MINT_TOKEN2022_TRANSFER_HOOK", "Token-2022 TransferHook extension present");
    }
    if (type === TOKEN2022_EXTENSION.TRANSFER_FEE_CONFIG) {
      const cfg = parseTransferFeeConfig(data.subarray(start, start + len));
      if (!cfg) return fail("MINT_BAD_LAYOUT", "malformed TransferFeeConfig");
      if (epoch === undefined || epoch === null) {
        return fail("MINT_BAD_LAYOUT", "epoch required to evaluate TransferFeeConfig");
      }
      mint.transferFee = { config: cfg, effective: effectiveTransferFee(cfg, epoch) };
    } else if (!BENIGN_MINT_EXTENSIONS.has(type)) {
      return fail("MINT_TOKEN2022_UNSUPPORTED_EXTENSION", `unsupported Token-2022 extension ${name}`);
    }
    off = start + len;
  }
  return { ok: true, mint };
}

// -----------------------------------------------------------------------------
// Slot-lag freshness for hydrated snapshots (NO wall-clock TTL)
// -----------------------------------------------------------------------------

/**
 * Reconciles a head slot sampled slightly before/after a read. A read context slot AHEAD of the head by
 * <= `tolerance` slots is treated as lag 0 (the head was sampled first); further ahead -> FUTURE_SLOT_SKEW.
 */
export function reconcileHeadSlot(headSlot, dataSlot, tolerance = DEFAULT_FUTURE_SKEW_TOLERANCE_SLOTS) {
  const head = toStrictBigInt(headSlot, "headSlot", { min: 1n });
  const data = toStrictBigInt(dataSlot, "dataSlot", { min: 1n });
  if (data > head && data - head <= tolerance) return data;
  return head;
}

/**
 * Freshness of one cached static snapshot against the head slot.
 *  - slot lag must be <= `staticMaxSlotLag` (default one epoch);
 *  - a Token-2022 TransferFeeConfig mint additionally expires on an epoch rollover.
 */
export function checkSnapshotFreshness(
  entry,
  headSlot,
  { staticMaxSlotLag = DEFAULT_STATIC_MAX_SLOT_LAG, tolerance = DEFAULT_FUTURE_SKEW_TOLERANCE_SLOTS } = {},
) {
  if (!entry) return { ok: false, reason: "INVALID_SLOT_INPUT", detail: "no snapshot" };
  let current;
  try {
    current = reconcileHeadSlot(headSlot, entry.dataSlot, tolerance);
  } catch (err) {
    return { ok: false, reason: "INVALID_SLOT_INPUT", detail: errText(err, 120) };
  }
  const slot = checkSlotFreshness({
    dataSlot: entry.dataSlot,
    currentSlot: current,
    maxSlotLag: staticMaxSlotLag,
    label: `snapshot(${String(entry.address).slice(0, 8)}).dataSlot`,
  });
  if (!slot.ok) return slot;
  if (entry.parsed?.transferFee && epochOfSlot(current) > epochOfSlot(entry.dataSlot)) {
    return {
      ok: false,
      reason: "STALE_SLOT",
      detail: "Token-2022 transfer-fee mint crossed an epoch boundary since it was read",
      slotLag: slot.slotLag,
    };
  }
  return slot;
}

/** Address -> verified static snapshot, keyed by slot (never by time). */
export class AccountSnapshotCache {
  #entries = new Map();

  get size() {
    return this.#entries.size;
  }

  get(address) {
    return this.#entries.get(address) ?? null;
  }

  set(address, entry) {
    this.#entries.set(address, entry);
  }

  delete(address) {
    return this.#entries.delete(address);
  }

  clear() {
    this.#entries.clear();
  }
}

// -----------------------------------------------------------------------------
// Read-only HTTP GET (host-allowlisted, no redirects, size/time capped)
// -----------------------------------------------------------------------------

export function assertCatalogUrl(url, allowedHosts = CATALOG_HOST_ALLOWLIST) {
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    throw new RangeError(`Invalid catalog URL: ${redactUrl(String(url)).slice(0, 80)}`);
  }
  if (parsed.protocol !== "https:") throw new RangeError("Catalog URL must be https");
  if (parsed.username || parsed.password) throw new RangeError("Catalog URL must not carry credentials");
  if (!allowedHosts.has(parsed.hostname)) {
    throw new RangeError(`Catalog host not allowlisted: ${parsed.hostname.slice(0, 64)}`);
  }
  return parsed.toString();
}

export async function fetchJsonGet(
  fetchImpl,
  url,
  { timeoutMs = 8_000, maxBytes = 8 * 1024 * 1024, allowedHosts = CATALOG_HOST_ALLOWLIST } = {},
) {
  if (typeof fetchImpl !== "function") throw new TypeError("fetch implementation is required");
  const safeUrl = assertCatalogUrl(url, allowedHosts);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetchImpl(safeUrl, {
      method: "GET",
      headers: { accept: "application/json" },
      redirect: "error",
      signal: controller.signal,
    });
    if (!res || !res.ok) throw new Error(`HTTP ${res?.status ?? "?"} from ${redactUrl(safeUrl)}`);
    const declared = Number(res.headers?.get?.("content-length"));
    if (Number.isFinite(declared) && declared > maxBytes) throw new Error("catalog response too large");
    const text = await res.text();
    if (text.length > maxBytes) throw new Error("catalog response too large");
    return JSON.parse(text);
  } finally {
    clearTimeout(timer);
  }
}

// -----------------------------------------------------------------------------
// Catalog row normalisers (pure; every row is untrusted data)
// -----------------------------------------------------------------------------

function rejectRow(reason, poolId = null) {
  return { ok: false, reason, poolId };
}

function addr(value) {
  return isBase58Address(value) ? value : null;
}

function decimalsOf(value) {
  return Number.isInteger(value) && value >= 0 && value <= 18 ? value : null;
}

function ppmFromFraction(value) {
  return decimalToScaled(value, 6, "up");
}

function baseCatalogPool(venue, fields) {
  return {
    ok: true,
    pool: {
      venue,
      expectedProgramId: VERIFIED_CLMM_VENUES[venue].programId,
      expectsPoolAccount: true,
      poolAccount: fields.poolId,
      ...fields,
    },
  };
}

/** Orca Whirlpool: https://api.orca.so/v2/solana/pools */
export function normalizeOrcaRow(row) {
  if (!row || typeof row !== "object") return rejectRow("INVALID_CATALOG_ROW");
  const poolId = addr(row.address);
  if (rowTouchesDrift(row)) return rejectRow("BLOCKED_PROTOCOL_DRIFT", poolId);
  const mintA = addr(row.tokenMintA);
  const mintB = addr(row.tokenMintB);
  if (!poolId || !mintA || !mintB || mintA === mintB) return rejectRow("INVALID_CATALOG_ROW", poolId);
  if (row.poolType !== undefined && row.poolType !== "whirlpool") return rejectRow("CATALOG_POOL_TYPE", poolId);
  if (row.hasWarning === true) return rejectRow("CATALOG_WARNING", poolId);
  if (row.adaptiveFeeEnabled === true) return rejectRow("DYNAMIC_FEE_UNSUPPORTED", poolId);
  const tvlUsdMicros = usdToMicros(row.tvlUsdc);
  if (tvlUsdMicros === null) return rejectRow("INVALID_CATALOG_ROW", poolId);
  let feeRatePpm;
  try {
    feeRatePpm = toStrictBigInt(row.feeRate, "feeRate", { min: 0n, max: 999_999n });
  } catch {
    return rejectRow("INVALID_CATALOG_ROW", poolId);
  }
  return baseCatalogPool("orca_whirlpool", {
    poolId,
    mintA,
    mintB,
    tvlUsdMicros,
    feeRatePpm,
    feeSource: "orca_api_feeRate_ppm",
    priceHuman: row.price ?? null,
    priceSource: "orca_api_price",
    catalogDecimalsA: decimalsOf(row.tokenA?.decimals),
    catalogDecimalsB: decimalsOf(row.tokenB?.decimals),
    tvlBasis: "POOL_TVL_USD",
    catalogSlot: row.updatedSlot ?? null,
  });
}

/** Raydium CLMM: https://api-v3.raydium.io/pools/info/list */
export function normalizeRaydiumRow(row) {
  if (!row || typeof row !== "object") return rejectRow("INVALID_CATALOG_ROW");
  const poolId = addr(row.id);
  if (rowTouchesDrift(row)) return rejectRow("BLOCKED_PROTOCOL_DRIFT", poolId);
  const mintA = addr(row.mintA?.address);
  const mintB = addr(row.mintB?.address);
  if (!poolId || !mintA || !mintB || mintA === mintB) return rejectRow("INVALID_CATALOG_ROW", poolId);
  if (row.type !== undefined && row.type !== "Concentrated") return rejectRow("CATALOG_POOL_TYPE", poolId);
  if (row.programId !== VERIFIED_CLMM_VENUES.raydium_clmm.programId) {
    return rejectRow("CATALOG_PROGRAM_MISMATCH", poolId);
  }
  if (row.hasDynamicFee === true) return rejectRow("DYNAMIC_FEE_UNSUPPORTED", poolId);
  const tvlUsdMicros = usdToMicros(row.tvl);
  const feeRatePpm = ppmFromFraction(row.feeRate);
  if (tvlUsdMicros === null || feeRatePpm === null || feeRatePpm > 999_999n) {
    return rejectRow("INVALID_CATALOG_ROW", poolId);
  }
  return baseCatalogPool("raydium_clmm", {
    poolId,
    mintA,
    mintB,
    tvlUsdMicros,
    feeRatePpm,
    feeSource: "raydium_api_feeRate_fraction",
    priceHuman: row.price ?? null,
    priceSource: "raydium_api_price",
    catalogDecimalsA: decimalsOf(row.mintA?.decimals),
    catalogDecimalsB: decimalsOf(row.mintB?.decimals),
    tvlBasis: "POOL_TVL_USD",
    catalogSlot: null,
  });
}

/** Meteora DLMM: https://dlmm.datapi.meteora.ag/pools */
export function normalizeMeteoraRow(row) {
  if (!row || typeof row !== "object") return rejectRow("INVALID_CATALOG_ROW");
  const poolId = addr(row.address);
  if (rowTouchesDrift(row)) return rejectRow("BLOCKED_PROTOCOL_DRIFT", poolId);
  const mintA = addr(row.token_x?.address);
  const mintB = addr(row.token_y?.address);
  if (!poolId || !mintA || !mintB || mintA === mintB) return rejectRow("INVALID_CATALOG_ROW", poolId);
  if (row.is_blacklisted === true) return rejectRow("CATALOG_WARNING", poolId);
  const tvlUsdMicros = usdToMicros(row.tvl);
  // Total fee = base + currently-dynamic component, both percent -> ppm (x 10_000), rounded UP.
  const basePpm = decimalToScaled(row.pool_config?.base_fee_pct, 4, "up");
  const dynPpm = decimalToScaled(row.dynamic_fee_pct ?? 0, 4, "up");
  if (tvlUsdMicros === null || basePpm === null || dynPpm === null) return rejectRow("INVALID_CATALOG_ROW", poolId);
  const feeRatePpm = basePpm + dynPpm;
  if (feeRatePpm > 999_999n) return rejectRow("INVALID_CATALOG_ROW", poolId);
  return baseCatalogPool("meteora_dlmm", {
    poolId,
    mintA,
    mintB,
    tvlUsdMicros,
    feeRatePpm,
    feeSource: "meteora_api_base_plus_dynamic_pct",
    priceHuman: row.current_price ?? null,
    priceSource: "meteora_api_current_price",
    catalogDecimalsA: decimalsOf(row.token_x?.decimals),
    catalogDecimalsB: decimalsOf(row.token_y?.decimals),
    tvlBasis: "POOL_TVL_USD",
    catalogSlot: null,
  });
}

/** Default Sanctum swap fee when the live fee is not catalogued (matches the LST scanner default, 5 bp). */
export const SANCTUM_ASSUMED_FEE_PPM = 500n;

/**
 * Sanctum LST entries from `extra-api.sanctum.so` (`solValues` = lamports per 1e9 raw LST, `tvls` =
 * total LST SOL-value in lamports). The TVL is the LST's TOTAL supply value, NOT Infinity pool
 * reserves, and is labelled as such; there is no Infinity pool account to ownership-check here.
 *
 * The NAV is deliberately NOT used as a price. The endpoint returns no slot or timestamp, so its
 * freshness cannot be checked, and a live read-only probe (2026-11-29) found it ~3% below the DEX
 * consensus for every LST (jitoSOL: 3 DEXes + Jupiter = 1.3133 SOL, endpoint = 1.2759 SOL). Feeding it
 * into the cycle pre-screen would manufacture fake edges, so these entries stay UNPRICED
 * (`rateAtoB === null`) and carry the NAV only as `navHintRateAtoB` until it can be read on-chain.
 */
export function buildSanctumCatalog(solValues, tvls, solPriceUsdMicros) {
  const pools = [];
  const rejected = [];
  const solPx = toStrictBigInt(solPriceUsdMicros, "solPriceUsdMicros", { min: 1n });
  for (const lst of Object.values(SUPPORTED_LSTS)) {
    const poolId = `sanctum_infinity:${lst.symbol}`;
    // Hard Line 5: Drift's dSOL stays in the catalog metadata but never becomes a pool, a graph edge or a route.
    if (isBlockedProtocol(lst.symbol) || isBlockedProtocol(lst.mint)) {
      rejected.push({ poolId, reason: "BLOCKED_PROTOCOL_DRIFT" });
      continue;
    }
    let navLamports;
    let tvlLamports;
    try {
      navLamports = toStrictBigInt(solValues?.[lst.mint], "solValue", { min: 1n });
      tvlLamports = toStrictBigInt(tvls?.[lst.mint], "tvl", { min: 0n });
    } catch {
      rejected.push({ poolId, reason: "INVALID_CATALOG_ROW" });
      continue;
    }
    pools.push({
      ok: true,
      pool: {
        venue: "sanctum_infinity",
        expectedProgramId: SANCTUM_INFINITY_PROGRAM_ID,
        expectsPoolAccount: false,
        poolAccount: null,
        poolId,
        mintA: lst.mint,
        mintB: WSOL_MINT,
        tvlUsdMicros: (tvlLamports * solPx) / LAMPORTS_PER_SOL,
        feeRatePpm: SANCTUM_ASSUMED_FEE_PPM,
        feeSource: "ASSUMED_DEFAULT_5BP",
        priceHuman: null,
        priceSource: "sanctum_sol_value_UNVERIFIED_NO_TIMESTAMP",
        presetRateAtoB: null,
        allowUnpriced: true,
        navHintRateAtoB: { num: navLamports, den: LAMPORTS_PER_SOL },
        catalogDecimalsA: lst.decimals,
        catalogDecimalsB: 9,
        tvlBasis: "LST_TOTAL_SUPPLY_SOL_VALUE_NOT_INFINITY_RESERVE",
        catalogSlot: null,
      },
    });
  }
  return { pools, rejected };
}

// -----------------------------------------------------------------------------
// Catalog sources
// -----------------------------------------------------------------------------

function qs(params) {
  return Object.entries(params)
    .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(String(v))}`)
    .join("&");
}

function lastTvlBelowMin(rows, tvlOf, minMicros) {
  if (!rows.length) return true;
  const last = usdToMicros(tvlOf(rows[rows.length - 1]));
  return last !== null && last < minMicros;
}

const PAGED_SOURCES = Object.freeze({
  orca_whirlpool: {
    host: "api.orca.so",
    normalize: normalizeOrcaRow,
    url: ({ pageSize, cursor }) =>
      `https://api.orca.so/v2/solana/pools?${qs({
        sortBy: "tvl",
        sortDirection: "desc",
        size: pageSize,
        ...(cursor ? { next: cursor } : {}),
      })}`,
    rowsOf: (json) => (Array.isArray(json?.data) ? json.data : null),
    nextOf: (json, _page) => json?.meta?.cursor?.next ?? null,
    exhausted: (_json, rows, minMicros) => lastTvlBelowMin(rows, (r) => r?.tvlUsdc, minMicros),
  },
  raydium_clmm: {
    host: "api-v3.raydium.io",
    normalize: normalizeRaydiumRow,
    url: ({ pageSize, page }) =>
      `https://api-v3.raydium.io/pools/info/list?${qs({
        poolType: "concentrated",
        poolSortField: "liquidity",
        sortType: "desc",
        pageSize,
        page,
      })}`,
    rowsOf: (json) => (json?.success === true && Array.isArray(json?.data?.data) ? json.data.data : null),
    nextOf: (json, page) => (json?.data?.hasNextPage === true ? page + 1 : null),
    exhausted: () => false, // sorted by liquidity, not TVL: do not early-stop on TVL
  },
  meteora_dlmm: {
    host: "dlmm.datapi.meteora.ag",
    normalize: normalizeMeteoraRow,
    url: ({ pageSize, page }) =>
      `https://dlmm.datapi.meteora.ag/pools?${qs({ page, page_size: pageSize, "sort_by": "tvl:desc" })}`,
    rowsOf: (json) => (Array.isArray(json?.data) ? json.data : null),
    nextOf: (json, page) => (Number(json?.current_page) < Number(json?.pages) ? page + 1 : null),
    exhausted: (_json, rows, minMicros) => lastTvlBelowMin(rows, (r) => r?.tvl, minMicros),
  },
});

export const CATALOG_SOURCE_IDS = Object.freeze([...Object.keys(PAGED_SOURCES), "sanctum_infinity"]);

async function fetchPagedSource(id, fetchImpl, { pageSize, maxPages, minTvlUsdMicros, timeoutMs }) {
  const src = PAGED_SOURCES[id];
  const out = { source: id, pages: 0, rows: [], rejected: [], truncated: false, error: null };
  let cursor = null;
  let page = 1;
  try {
    for (let i = 0; i < maxPages; i++) {
      const json = await fetchJsonGet(fetchImpl, src.url({ pageSize, cursor, page }), { timeoutMs });
      const rows = src.rowsOf(json);
      if (!rows) throw new Error(`${id}: unexpected catalog response shape`);
      out.pages += 1;
      for (const row of rows) {
        const res = src.normalize(row);
        if (res.ok) out.rows.push(res.pool);
        else out.rejected.push({ poolId: res.poolId, reason: res.reason });
      }
      const next = src.nextOf(json, page);
      if (next === null || next === undefined || rows.length === 0 || src.exhausted(json, rows, minTvlUsdMicros)) {
        return out;
      }
      if (typeof next === "number") page = next;
      else cursor = String(next);
    }
    out.truncated = true;
  } catch (err) {
    out.error = errText(err, 200);
  }
  return out;
}

async function fetchSanctumSource(fetchImpl, { timeoutMs, solPriceUsdMicros }) {
  const out = { source: "sanctum_infinity", pages: 0, rows: [], rejected: [], truncated: false, error: null };
  try {
    const query = Object.values(SUPPORTED_LSTS)
      .filter((l) => !isBlockedProtocol(l.symbol) && !isBlockedProtocol(l.mint)) // dSOL is not even asked about
      .map((l) => `lst=${encodeURIComponent(l.mint)}`)
      .join("&");
    const [sol, tvl] = await Promise.all([
      fetchJsonGet(fetchImpl, `https://extra-api.sanctum.so/v1/sol-value/current?${query}`, { timeoutMs }),
      fetchJsonGet(fetchImpl, `https://extra-api.sanctum.so/v1/tvl/current?${query}`, { timeoutMs }),
    ]);
    out.pages = 2;
    if (rowTouchesDrift(sol) || rowTouchesDrift(tvl)) {
      out.rejected.push({ poolId: "sanctum_infinity:*", reason: "BLOCKED_PROTOCOL_DRIFT" });
      return out;
    }
    const built = buildSanctumCatalog(sol?.solValues, tvl?.tvls, solPriceUsdMicros);
    out.rows = built.pools.map((p) => p.pool);
    out.rejected = built.rejected;
  } catch (err) {
    out.error = errText(err, 200);
  }
  return out;
}

// -----------------------------------------------------------------------------
// On-chain hydration (getMultipleAccounts, batched by 100)
// -----------------------------------------------------------------------------

/**
 * Fetches accounts through the read-only RPC client in batches of <= 100.
 * `dataSlice` is passed through (use `{offset:0,length:0}` when only the owner is needed).
 * Returns `{accounts: Map<address,{owner,lamports,data:Buffer|null}|null>, contextSlots: Map<address,bigint>, calls}`.
 * Throws (fail closed) on any malformed batch response unless `tolerateErrors` is set, in which case a
 * failed batch is recorded in `errors` and its addresses are simply ABSENT from `accounts` (never guessed),
 * so batches that succeeded are not thrown away by one rate-limited call.
 */
export async function hydrateAccounts(
  rpc,
  addresses,
  { dataSlice = null, batchSize = GET_MULTIPLE_ACCOUNTS_BATCH, tolerateErrors = false } = {},
) {
  if (!rpc || typeof rpc.getMultipleAccounts !== "function") {
    throw new TypeError("hydrateAccounts requires a read-only RPC client with getMultipleAccounts");
  }
  const size = Math.min(Math.max(1, Math.trunc(batchSize)), GET_MULTIPLE_ACCOUNTS_BATCH);
  const unique = [...new Set(addresses)];
  const accounts = new Map();
  const contextSlots = new Map();
  const errors = [];
  let calls = 0;
  for (let i = 0; i < unique.length; i += size) {
    const batch = unique.slice(i, i + size);
    const opts = { encoding: "base64", commitment: "confirmed", ...(dataSlice ? { dataSlice } : {}) };
    try {
      const res = await rpc.getMultipleAccounts(batch, opts);
      calls += 1;
      const value = res?.value;
      if (!Array.isArray(value) || value.length !== batch.length) {
        throw new Error("getMultipleAccounts: malformed response (value length mismatch)");
      }
      const ctx = toStrictBigInt(res?.context?.slot, "context.slot", { min: 1n });
      const decoded = batch.map((address, idx) => {
        const acc = value[idx];
        if (acc == null) return [address, null];
        const b64 = Array.isArray(acc.data) ? acc.data[0] : null;
        if (typeof acc.owner !== "string" || typeof b64 !== "string") {
          throw new Error("getMultipleAccounts: malformed account entry");
        }
        return [address, { owner: acc.owner, lamports: acc.lamports ?? null, data: Buffer.from(b64, "base64") }];
      });
      for (const [address, account] of decoded) {
        contextSlots.set(address, ctx);
        accounts.set(address, account);
      }
    } catch (err) {
      if (!tolerateErrors) throw err;
      errors.push({ addresses: batch, error: errText(err, 160) });
    }
  }
  return { accounts, contextSlots, calls, errors };
}

// -----------------------------------------------------------------------------
// Verification of catalog pools against on-chain state
// -----------------------------------------------------------------------------

function addRejection(rejections, poolId, reason, detail = "") {
  rejections.counts[reason] = (rejections.counts[reason] ?? 0) + 1;
  if (rejections.samples.length < 50) rejections.samples.push({ poolId, reason, detail: detail.slice(0, 120) });
}

/**
 * Verifies catalog pools on-chain and returns graph-ready verified pools.
 *
 * @param {object} rpc            read-only client (`getMultipleAccounts`, optionally `getSlot`)
 * @param {object[]} catalogPools normalised catalog pools (see normalize*Row / buildSanctumCatalog)
 * @param {object} opts
 *   headSlot (required, stream/RPC head), getHeadSlot (optional async, sampled AFTER the reads),
 *   cache (AccountSnapshotCache), minTvlUsdMicros, staticMaxSlotLag, readMaxSlotLag, tolerance
 */
export async function verifyCatalogPools(rpc, catalogPools, opts = {}) {
  const {
    headSlot,
    getHeadSlot = null,
    cache = new AccountSnapshotCache(),
    minTvlUsdMicros = MIN_POOL_TVL_USD_MICROS,
    staticMaxSlotLag = DEFAULT_STATIC_MAX_SLOT_LAG,
    readMaxSlotLag = DEFAULT_MAX_SLOT_LAG,
    tolerance = DEFAULT_FUTURE_SKEW_TOLERANCE_SLOTS,
  } = opts;
  const rejections = { counts: {}, samples: [] };
  const hydration = {
    rpcCalls: 0,
    accountsRequested: 0,
    cacheHits: 0,
    batchErrors: 0,
    minContextSlot: null,
    maxContextSlot: null,
  };
  const preHead = toStrictBigInt(headSlot, "headSlot", { min: 1n });
  const freshOpts = { staticMaxSlotLag, tolerance };

  // 1. Cheap, I/O-free screens first: Drift, TVL floor.
  const candidates = [];
  const seen = new Set();
  for (const pool of catalogPools) {
    const ids = [pool.poolId, pool.venue, pool.expectedProgramId, pool.mintA, pool.mintB];
    if (ids.some((v) => isBlockedProtocol(v))) {
      addRejection(rejections, pool.poolId, "BLOCKED_PROTOCOL_DRIFT");
      continue;
    }
    if (pool.tvlUsdMicros < minTvlUsdMicros) {
      addRejection(rejections, pool.poolId, "TVL_BELOW_MIN");
      continue;
    }
    if (seen.has(pool.poolId)) continue;
    seen.add(pool.poolId);
    candidates.push(pool);
  }

  // 2. Work out which addresses need a (re-)read. Fresh static snapshots are reused: NO refetch.
  const needOwner = new Set();
  const needMint = new Set();
  const considered = new Set();
  const consider = (address, kind) => {
    const refKey = `${kind}:${address}`;
    if (considered.has(refKey)) return;
    considered.add(refKey);
    hydration.accountsRequested += 1;
    const entry = cache.get(`${kind}:${address}`);
    if (entry && checkSnapshotFreshness(entry, preHead, freshOpts).ok) {
      hydration.cacheHits += 1;
      return;
    }
    (kind === "owner" ? needOwner : needMint).add(address);
  };
  for (const pool of candidates) {
    if (pool.expectsPoolAccount) consider(pool.poolAccount, "owner");
    consider(pool.mintA, "mint");
    consider(pool.mintB, "mint");
  }

  // 3. Hydrate in batches of 100 (owner-only reads use a zero-length dataSlice).
  const staleBatches = new Map(); // address -> reason (slot-stale read batch)
  const record = (res, kind) => {
    hydration.rpcCalls += res.calls;
    hydration.batchErrors += res.errors.length;
    for (const failure of res.errors) {
      for (const address of failure.addresses) {
        staleBatches.set(`${kind}:${address}`, { reason: "RPC_READ_ERROR", detail: failure.error });
        cache.delete(`${kind}:${address}`);
      }
    }
    for (const [address, ctx] of res.contextSlots) {
      if (hydration.minContextSlot === null || ctx < hydration.minContextSlot) hydration.minContextSlot = ctx;
      if (hydration.maxContextSlot === null || ctx > hydration.maxContextSlot) hydration.maxContextSlot = ctx;
    }
    return res;
  };
  const ownerRes = needOwner.size
    ? record(await hydrateAccounts(rpc, [...needOwner], { dataSlice: { offset: 0, length: 0 }, tolerateErrors: true }), "owner")
    : null;
  const mintRes = needMint.size ? record(await hydrateAccounts(rpc, [...needMint], { tolerateErrors: true }), "mint") : null;

  // 4. Sample the head AFTER the reads, then slot-lag-check every read batch against it.
  let postHead = preHead;
  if (typeof getHeadSlot === "function" && (ownerRes || mintRes)) {
    postHead = toStrictBigInt(await getHeadSlot(), "postHeadSlot", { min: 1n });
  }
  const epoch = epochOfSlot(postHead > preHead ? postHead : preHead);
  hydration.headSlot = postHead;

  const store = (res, kind) => {
    if (!res) return;
    for (const [address, account] of res.accounts) {
      const dataSlot = res.contextSlots.get(address);
      const current = reconcileHeadSlot(postHead, dataSlot, tolerance);
      const fresh = checkSlotFreshness({
        dataSlot,
        currentSlot: current,
        maxSlotLag: readMaxSlotLag,
        label: `${kind}(${address.slice(0, 8)}).contextSlot`,
      });
      if (!fresh.ok) {
        staleBatches.set(`${kind}:${address}`, fresh);
        cache.delete(`${kind}:${address}`);
        continue;
      }
      let parsed = null;
      let parseError = null;
      if (kind === "mint" && account) {
        const p = parseMintAccount(account, { epoch });
        if (p.ok) parsed = p.mint;
        else parseError = p;
      }
      cache.set(`${kind}:${address}`, {
        address,
        kind,
        exists: account !== null,
        owner: account?.owner ?? null,
        parsed,
        parseError,
        dataSlot,
      });
    }
  };
  store(ownerRes, "owner");
  store(mintRes, "mint");

  // 5. Per-pool decisions.
  const verified = [];
  const mintTransferFeePpm = new Map();
  const mintInfo = new Map();
  const lookup = (kind, address) => {
    const stale = staleBatches.get(`${kind}:${address}`);
    if (stale) return { error: stale.reason, detail: stale.detail };
    const entry = cache.get(`${kind}:${address}`);
    if (!entry) return { error: "INVALID_SLOT_INPUT", detail: "no snapshot" };
    return { entry };
  };
  for (const pool of candidates) {
    let poolOwner = null;
    let dataSlot = null;
    if (pool.expectsPoolAccount) {
      const o = lookup("owner", pool.poolAccount);
      if (o.error) {
        addRejection(rejections, pool.poolId, o.error, o.detail);
        continue;
      }
      if (!o.entry.exists) {
        addRejection(rejections, pool.poolId, "POOL_ACCOUNT_MISSING");
        continue;
      }
      if (isBlockedProtocol(o.entry.owner)) {
        addRejection(rejections, pool.poolId, "BLOCKED_PROTOCOL_DRIFT", "pool account owner is Drift");
        continue;
      }
      if (o.entry.owner !== pool.expectedProgramId) {
        addRejection(rejections, pool.poolId, "POOL_OWNER_MISMATCH", `owner ${String(o.entry.owner).slice(0, 44)}`);
        continue;
      }
      poolOwner = o.entry.owner;
      dataSlot = o.entry.dataSlot;
    }
    const mints = [];
    let bad = null;
    for (const mintAddr of [pool.mintA, pool.mintB]) {
      const m = lookup("mint", mintAddr);
      if (m.error) {
        bad = { reason: m.error, detail: m.detail };
        break;
      }
      if (!m.entry.exists) {
        bad = { reason: "MINT_ACCOUNT_MISSING", detail: mintAddr.slice(0, 8) };
        break;
      }
      if (m.entry.parseError) {
        bad = { reason: m.entry.parseError.reason, detail: m.entry.parseError.detail };
        break;
      }
      mints.push(m.entry);
    }
    if (bad) {
      addRejection(rejections, pool.poolId, bad.reason, bad.detail);
      continue;
    }
    const [mA, mB] = mints;
    if (
      (pool.catalogDecimalsA !== null && pool.catalogDecimalsA !== mA.parsed.decimals) ||
      (pool.catalogDecimalsB !== null && pool.catalogDecimalsB !== mB.parsed.decimals)
    ) {
      addRejection(rejections, pool.poolId, "MINT_DECIMALS_MISMATCH");
      continue;
    }
    const rateAtoB =
      pool.presetRateAtoB ?? humanPriceToRawRate(pool.priceHuman, mA.parsed.decimals, mB.parsed.decimals);
    if (!rateAtoB && !pool.allowUnpriced) {
      addRejection(rejections, pool.poolId, "NO_PRICE");
      continue;
    }
    const tfPpm = (m) => (m.parsed.transferFee ? m.parsed.transferFee.effective.bps * 100n : 0n);
    for (const [mintAddr, m] of [
      [pool.mintA, mA],
      [pool.mintB, mB],
    ]) {
      mintInfo.set(mintAddr, {
        tokenProgram: m.parsed.tokenProgram,
        decimals: m.parsed.decimals,
        extensions: m.parsed.extensions,
        hasFreezeAuthority: m.parsed.hasFreezeAuthority,
        transferFeeBps: m.parsed.transferFee ? m.parsed.transferFee.effective.bps : 0n,
        transferFeeUpperBoundBps: m.parsed.transferFee ? m.parsed.transferFee.effective.upperBoundBps : 0n,
      });
      if (m.parsed.transferFee && tfPpm(m) > 0n) mintTransferFeePpm.set(mintAddr, tfPpm(m));
    }
    verified.push({
      poolId: pool.poolId,
      venue: pool.venue,
      programId: poolOwner ?? pool.expectedProgramId,
      poolAccountVerified: pool.expectsPoolAccount,
      mintA: pool.mintA,
      mintB: pool.mintB,
      decimalsA: mA.parsed.decimals,
      decimalsB: mB.parsed.decimals,
      tvlUsdMicros: pool.tvlUsdMicros,
      tvlBasis: pool.tvlBasis,
      feeRatePpm: pool.feeRatePpm,
      feeSource: pool.feeSource,
      rateAtoB: rateAtoB ?? null,
      priced: Boolean(rateAtoB),
      navHintRateAtoB: pool.navHintRateAtoB ?? null,
      priceSource: pool.priceSource,
      dataSlot: dataSlot ?? (mA.dataSlot < mB.dataSlot ? mA.dataSlot : mB.dataSlot),
    });
  }

  return { pools: verified, mintTransferFeePpm, mintInfo, rejections, hydration };
}

// -----------------------------------------------------------------------------
// Feeder (catalog fetch + verification, slot-driven refresh cadence)
// -----------------------------------------------------------------------------

/**
 * Creates the read-only feeder. `refresh({headSlot, getHeadSlot, force})`:
 *   - re-fetches the HTTP catalogs only when `headSlot - lastCatalogSlot >= catalogRefreshSlots`
 *     (slot cadence, not a TTL on any account), otherwise re-verifies the cached catalog rows;
 *   - re-reads static accounts only when their snapshot is slot-stale (see `checkSnapshotFreshness`).
 */
export function createPoolDiscoveryFeeder({
  rpc,
  fetchImpl = globalThis.fetch,
  env = process.env,
  sources = CATALOG_SOURCE_IDS,
  pageSize = 100,
  maxPages = 5,
  timeoutMs = 8_000,
  minTvlUsdMicros = MIN_POOL_TVL_USD_MICROS,
  solPriceUsdMicros = DEFAULT_SOL_PRICE_USD_MICROS,
  catalogRefreshSlots = DEFAULT_CATALOG_REFRESH_SLOTS,
  staticMaxSlotLag = DEFAULT_STATIC_MAX_SLOT_LAG,
  cache = new AccountSnapshotCache(),
} = {}) {
  enforceDisarmedMode(env);
  if (!rpc || typeof rpc.getMultipleAccounts !== "function") {
    throw new TypeError("createPoolDiscoveryFeeder requires createSolanaReadOnlyRpcClient()");
  }
  const wanted = sources.filter((id) => CATALOG_SOURCE_IDS.includes(id));
  if (!wanted.length) throw new RangeError("createPoolDiscoveryFeeder: no valid catalog sources");
  const size = Math.min(Math.max(1, Math.trunc(pageSize)), 300);
  const pages = Math.min(Math.max(1, Math.trunc(maxPages)), 20);
  const refreshEvery = toStrictBigInt(catalogRefreshSlots, "catalogRefreshSlots", { min: 1n });

  let catalog = null; // { slot, bySource }
  let last = null;

  async function loadCatalog(headSlot) {
    const settled = await Promise.all(
      wanted.map((id) =>
        id === "sanctum_infinity"
          ? fetchSanctumSource(fetchImpl, { timeoutMs, solPriceUsdMicros })
          : fetchPagedSource(id, fetchImpl, { pageSize: size, maxPages: pages, minTvlUsdMicros, timeoutMs }),
      ),
    );
    return { slot: headSlot, bySource: settled };
  }

  return {
    cache,
    lastResult: () => last,
    async refresh({ headSlot, getHeadSlot = null, force = false } = {}) {
      enforceDisarmedMode(env);
      const head = toStrictBigInt(headSlot, "headSlot", { min: 1n });
      let refetched = false;
      if (force || !catalog || head - catalog.slot >= refreshEvery) {
        catalog = await loadCatalog(head);
        refetched = true;
      }
      const sourceStats = {};
      const pooled = [];
      const preRejections = { counts: {}, samples: [] };
      for (const s of catalog.bySource) {
        sourceStats[s.source] = {
          pages: s.pages,
          rows: s.rows.length,
          rejected: s.rejected.length,
          truncated: s.truncated,
          error: s.error,
        };
        pooled.push(...s.rows);
        for (const r of s.rejected) addRejection(preRejections, r.poolId, r.reason);
      }
      const allFailed = catalog.bySource.every((s) => s.error !== null);
      const verified = await verifyCatalogPools(rpc, pooled, {
        headSlot: head,
        getHeadSlot,
        cache,
        minTvlUsdMicros,
        staticMaxSlotLag,
      });
      for (const [reason, count] of Object.entries(preRejections.counts)) {
        verified.rejections.counts[reason] = (verified.rejections.counts[reason] ?? 0) + count;
      }
      verified.rejections.samples.push(
        ...preRejections.samples.slice(0, Math.max(0, 50 - verified.rejections.samples.length)),
      );
      const hydrationFailed = verified.hydration.batchErrors > 0 && verified.pools.length === 0;
      last = {
        ok: !allFailed && !hydrationFailed,
        error: allFailed ? "ALL_CATALOG_SOURCES_FAILED" : hydrationFailed ? "HYDRATION_FAILED" : null,
        headSlot: head,
        catalogSlot: catalog.slot,
        catalogRefetched: refetched,
        sources: sourceStats,
        pools: verified.pools,
        mintTransferFeePpm: verified.mintTransferFeePpm,
        mintInfo: verified.mintInfo,
        rejections: verified.rejections,
        hydration: verified.hydration,
        readOnly: true,
        wallClockTtlUsed: false,
      };
      return last;
    },
  };
}
