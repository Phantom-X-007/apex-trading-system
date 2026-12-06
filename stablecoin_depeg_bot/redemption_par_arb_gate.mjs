#!/usr/bin/env node
/**
 * APEX Wave 44-A — I2 / H15 / P15 Depeg-With-Redemption Par-Arbitrage Parity Gate
 * (Pure Lane A, `stablecoin_depeg_bot/`).
 *
 * Implements the exact I2/H15/P15 par-arbitrage parity equation in exact `BigInt` basis points:
 *   `netEdgeBps = parDiscountBps - gasBps - swapFeeBps - redemptionFeeBps - timeValueBps - counterpartyHaircutBps`
 *   Accepted ONLY when `netEdgeBps > minNetEdgeBps` AND a verified active solvent redemption rail exists!
 *
 * Verified active redemption rails:
 *   - `SKY_PSM` (DAI / USDS collateralized PSM)
 *   - `CIRCLE_USDC` (USDC fiat reserve mint/redeem)
 *   - `ETHENA_MINT_REDEEM` (USDe delta-neutral verified mint/redeem)
 *
 * Hard Fail-Closed Solvency & Anti-Knife-Catching Guarantees:
 *   - HARD-REFUSES algorithmic, unbacked, seigniorage, or fractional-algo stablecoins
 *     (ZERO UST / USTC / IRON / unbacked knife-catching!).
 *   - HARD-REFUSES paused, frozen, unverified, or undercollateralized (`backingRatioBps < 10_000n`) rails.
 *   - Accepts optional strictly read-only `state/stable_depeg_kimchi_live.json` context with
 *     canonical SHA-256 verification and freshness validation.
 *   - 100% DISARMED (`STABLE_DEPEG_LIVE_ARMED=0`), `LIVE_BROADCAST_CAPABLE = false`,
 *     zero private-key signing, zero live RPC broadcast, zero external npm packages.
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
  assertDisarmed,
  mulDivFloor,
  redactUrl,
  reqBig,
  reqBool,
  reqInt,
} from "./rpc_safety.mjs";

export const SCHEMA = "apex.stablecoin_depeg_bot.redemption_par_arb_gate.v1";
export const LIVE_BROADCAST_CAPABLE = BROADCAST_CAPABLE; // strictly false
export const ENV_LIVE_ARMED_KEY = "STABLE_DEPEG_LIVE_ARMED";

export const DEFAULT_DEPEG_LIVE_STATE_REL_PATH = path.join("state", "stable_depeg_kimchi_live.json");
export const DEPEG_LIVE_STATE_SCHEMA = "apex.stable_depeg_kimchi_live.v1";

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
export const REPO_ROOT = path.resolve(MODULE_DIR, "..");

export const ACTIVE_REDEMPTION_RAILS = Object.freeze({
  SKY_PSM: Object.freeze({
    id: "SKY_PSM",
    supportedAssets: Object.freeze(["DAI", "USDS"]),
    backingModel: "OVERCOLLATERALIZED_PSM",
    maxSettlementDays: 1,
    defaultRedemptionFeeBps: 0n,
    defaultCounterpartyHaircutBps: 5n,
  }),
  CIRCLE_USDC: Object.freeze({
    id: "CIRCLE_USDC",
    supportedAssets: Object.freeze(["USDC"]),
    backingModel: "FIAT_RESERVE_1TO1",
    maxSettlementDays: 3,
    defaultRedemptionFeeBps: 0n,
    defaultCounterpartyHaircutBps: 10n,
  }),
  ETHENA_MINT_REDEEM: Object.freeze({
    id: "ETHENA_MINT_REDEEM",
    supportedAssets: Object.freeze(["USDE"]),
    backingModel: "DELTA_NEUTRAL_BACKED",
    maxSettlementDays: 7,
    defaultRedemptionFeeBps: 10n,
    defaultCounterpartyHaircutBps: 25n,
  }),
});

export const VERIFIED_REDEMPTION_RAIL_IDS = Object.freeze(Object.keys(ACTIVE_REDEMPTION_RAILS));

export const FORBIDDEN_BACKING_MODELS = Object.freeze(
  new Set([
    "ALGORITHMIC",
    "UNBACKED",
    "SEIGNIORAGE",
    "FRACTIONAL_ALGO",
    "REBASING_UNBACKED",
    "ENDOGENOUS_COLLATERAL",
    "NONE",
    "UNKNOWN",
  ]),
);

export const FORBIDDEN_ALGO_ASSETS = Object.freeze(
  new Set(["UST", "USTC", "IRON", "TITAN", "USN", "USDN", "AMPL", "ESD", "BAC"]),
);

/**
 * Wrapper / bridge / version tags that real tickers glue onto a base name WITHOUT a separator ("wUST", "aUST",
 * "axlUST", "anyUST", "USTpo", "USTv2", "WAMPL", "sUSDN"), and stack ("wsUST", "axlwUST", "USTv2po", "wUSTwhv2").
 * Any run of prefix tags and any run of suffix tags around a forbidden base name is still that asset. "USTB"
 * (Superstate T-bill) and "TRUST" are not: "B" and "TR" are not tags.
 */
const WRAPPER_PREFIXES = Object.freeze(new Set([
  "W", "A", "S", "C", "V", "B", "P", "ST", "AM", "AV", "YV", "CE", "LZ", "WH", "AXL", "ANY", "MULTI", "BRIDGED", "WRAPPED", "STAKED", "WORMHOLE",
  "TERRA", "PORTAL", "SHUTTLE", "CLASSIC",
]));
const WRAPPER_SUFFIX_RE = /^(?:V?\d{1,3}|W|E|ET|SO|PO|BS|AV|WH|POS|AXL|BRIDGED|WRAPPED|WORMHOLE|TERRA|PORTAL|SHUTTLE|CLASSIC)$/;
const MAX_TAG_LENGTH = 8; // "WORMHOLE"

/** True when `s` is empty or splits completely into tags (`isTag`), e.g. "AXLW" = AXL + W, "WHV2" = WH + V2. */
function isTagRun(s, isTag) {
  const ok = [true];
  for (let end = 1; end <= s.length; end++) {
    ok[end] = false;
    for (let start = Math.max(0, end - MAX_TAG_LENGTH); start < end && !ok[end]; start++) {
      ok[end] = ok[start] && isTag(s.slice(start, end));
    }
  }
  return ok[s.length];
}
const isPrefixTag = (t) => WRAPPER_PREFIXES.has(t);
const isSuffixTag = (t) => WRAPPER_SUFFIX_RE.test(t);

/**
 * Canonical ticker for matching: Unicode NFKC (full-width U+FF35 U+FF33 U+FF34 -> "UST"), format / zero-width
 * characters removed (U+200B, U+200C, U+FEFF ...), trimmed, upper-cased. Returns "" for an empty / non-string input and
 * null when the result is not printable ASCII (Cyrillic or other look-alikes): the caller refuses those.
 */
export function normalizeStableSymbol(symbol) {
  if (typeof symbol !== "string") return "";
  const s = symbol.normalize("NFKC").replace(/\p{Cf}/gu, "").trim();
  if (s === "") return "";
  return /^[!-~]+(?: [!-~]+)*$/.test(s) ? s.toUpperCase() : null;
}

function partNamesForbiddenAsset(part) {
  for (const base of FORBIDDEN_ALGO_ASSETS) {
    for (let at = part.indexOf(base); at !== -1; at = part.indexOf(base, at + 1)) {
      const pre = part.slice(0, at);
      const suf = part.slice(at + base.length);
      if (isTagRun(pre, isPrefixTag) && isTagRun(suf, isSuffixTag)) return true;
    }
  }
  return false;
}

/**
 * The THIRD layer, behind the mandatory token allowlist and the forbidden-address set of depeg_live_plans.mjs (a
 * symbol is free text; addresses are the control). A symbol names a forbidden algorithmic asset when, after
 * normalizeStableSymbol, the whole symbol or any separator-delimited part of it is a forbidden base name, bare or
 * inside any run of wrapper prefixes / suffixes: "UST.e", "UST-WORMHOLE", "axl_UST", "USTC:1", "wUST", "aUST",
 * "axlUSTC", "USTpo", "USTv2", "WAMPL", "sUSDN", "wsUST", "axlwUST", "USTv2po", "wUSTwhv2", "TERRAUST", "USTclassic".
 * A symbol that is not plain ASCII after normalization is refused too (fail closed). The match is by ticker only, so
 * it also refuses unrelated tokens that reuse a forbidden ticker (Noble / SmarDex "USDN", Noon "USN").
 */
export function isForbiddenAlgoSymbol(symbol) {
  const sym = normalizeStableSymbol(symbol);
  if (sym === null) return true;
  // only invisible characters: not a ticker
  if (sym === "") return typeof symbol === "string" && symbol.trim() !== "";
  return sym.split(/[^A-Z0-9]+/).some((part) => part !== "" && partNamesForbiddenAsset(part));
}

/**
 * Forbidden token ADDRESSES per chain (canonical lower case): the second layer behind the mandatory token allowlist,
 * enforced on every bound route by buildDepegLivePlans whatever the pools file calls the token (and on the allowlist
 * itself: a forbidden address cannot be allowlisted). Every entry was read from a published source:
 *   [W] Wormhole token list  github.com/wormhole-foundation/wormhole-token-list  content/by_source.csv ("UST (Portal)",
 *       "AnchorUST (Portal)")
 *   [T] Terra asset list     github.com/terra-money/assets  shuttle/eth.json, shuttle/bsc.json ("uusd"; AnchorUST is
 *       terra1hzh9vpxhsk8253se0vv5jj6etdvxu3nv8z07zu)
 *   [X] Axelar asset config  axelar-mainnet.s3.us-east-2.amazonaws.com/mainnet-asset-config.json ("uusd")
 *   [A] Ampleforth           github.com/ampleforth/ampleforth-contracts README (ERC-20 Token, WAMPL)
 *   [G] CoinGecko token list tokens.coingecko.com/{ethereum,polygon-pos}/all.json (2026-12-05 snapshot)
 * A blocklist is never complete (Base, Arbitrum, HyperEVM, X Layer and Plasma have no entries at all), which is why
 * STABLE_DEPEG_TOKEN_ALLOWLIST_JSON (depeg_live_plans.mjs) is required to arm.
 */
export const FORBIDDEN_TOKEN_ADDRESSES_BY_CHAIN = Object.freeze({
  1: Object.freeze(new Set([
    "0xa693b19d2931d498c5b318df961919bb4aee87a5", // UST (Wormhole) [W][G]
    "0xa47c8bf37f92abed4a126bda807a7b7498661acd", // UST / USTC (Terra Shuttle) [T][G]
    "0xa8de3e3c934e2a1bb08b010104ccabbd4d6293ab", // aUST (Terra Shuttle AnchorUST) [T]
    "0x085416975fe14c2a731a97ec38b9bf8135231f62", // UST (Axelar) [X]
    "0xd46ba6d942050d489dbd938a2c909a5d5039a161", // AMPL [A][W][G]
    "0xedb171c18ce90b633db442f2a6f72874093b49ef", // WAMPL [A][G]
    "0x674c6ad92fd080e4004b2312b45f796a192d27a0", // Neutrino USDN, now "XTN Neutrino Index Token" [G]
    "0x3449fc1cd036255ba1eb19d65ff4ba2b8903a69a", // BAC (Basis Cash) [G]
  ])),
  56: Object.freeze(new Set([
    "0x3d4350cd54aef9f9b2c29435e0fa809957b3f30a", // UST (Wormhole) [W]
    "0x23396cf899ca06c4472205fc903bdb4de249d6fc", // UST (Terra Shuttle) [T]
    "0x8b04e56a8cd5f4d465b784ccf564899f30aaf88c", // aUST (Wormhole) [W]
  ])),
  137: Object.freeze(new Set([
    "0xe6469ba6d2fd6130788e0ea9c0a0515900563b59", // UST (Wormhole) [W][G]
    "0xeddc6ede8f3af9b4971e1fa9639314905458be87", // UST (Axelar) [X]
    "0x692597b009d13c4049a947cab2239b7d6517875f", // Wrapped USTC [G]
    "0xaaa5b9e6c589642f98a1cda99b9d024b8407285a", // TITAN (IRON Titanium) [G]
  ])),
  250: Object.freeze(new Set([
    "0x846e4d51d7e2043c1a87e0ab7490b93fb940357b", // UST (Wormhole) [W]
    "0x2b9d3f168905067d88d93f094c938bacee02b0cb", // UST (Axelar) [X]
  ])),
  1284: Object.freeze(new Set([
    "0x085416975fe14c2a731a97ec38b9bf8135231f62", // UST (Axelar) [X]
  ])),
  43114: Object.freeze(new Set([
    "0xb599c3590f42f8f995ecfa0f85d2980b76862fc1", // UST (Wormhole) [W][G]
    "0x260bbf5698121eb85e7a74f2e45e16ce762ebe11", // UST (Axelar) [X]
  ])),
});

/** True when `address` is a forbidden token on `chainId`. Fails closed: a malformed chain id or address is forbidden. */
export function isForbiddenTokenAddress(chainId, address) {
  if (!Number.isSafeInteger(chainId) || chainId <= 0) return true;
  if (typeof address !== "string" || !/^0x[0-9a-fA-F]{40}$/.test(address)) return true;
  return Object.hasOwn(FORBIDDEN_TOKEN_ADDRESSES_BY_CHAIN, chainId) && FORBIDDEN_TOKEN_ADDRESSES_BY_CHAIN[chainId].has(address.toLowerCase());
}

const ADDRESS_RE = /^0x[0-9a-fA-F]{40}$/;
const ZERO_ADDRESS = "0x0000000000000000000000000000000000000000";

export class RedemptionParArbValidationError extends SafetyError {
  constructor(code, message) {
    super(code, message);
    this.name = "RedemptionParArbValidationError";
  }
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

function parseDecimalToWad(value) {
  if (typeof value === "bigint") return value * WAD;
  let text;
  if (typeof value === "number") {
    if (!Number.isFinite(value) || value <= 0) {
      throw new RedemptionParArbValidationError("INVALID_PRICE", "price must be finite positive");
    }
    text = String(value);
  } else if (typeof value === "string") {
    text = value.trim();
  } else {
    throw new RedemptionParArbValidationError("INVALID_PRICE", "unsupported price type");
  }
  const m = /^(\d{1,20})(?:\.(\d{1,18}))?$/.exec(text);
  if (!m) throw new RedemptionParArbValidationError("INVALID_PRICE", `malformed price ${redactUrl(text).slice(0, 32)}`);
  const frac = (m[2] || "").padEnd(18, "0");
  return BigInt(m[1] + frac);
}

function parseSignedBp(value) {
  if (typeof value === "bigint") return value;
  const text = typeof value === "number" && Number.isFinite(value) ? String(value) : typeof value === "string" ? value.trim() : "";
  const m = /^([+-])?(\d{1,12})(?:\.\d{1,18})?$/.exec(text);
  if (!m) throw new RedemptionParArbValidationError("INVALID_BP", "malformed basis points");
  const mag = BigInt(m[2]);
  return m[1] === "-" && mag !== 0n ? -mag : mag;
}

// -----------------------------------------------------------------------------
// 1. Optional Read-Only Verified `state/stable_depeg_kimchi_live.json` Loader
// -----------------------------------------------------------------------------

export function loadVerifiedDepegLiveState(
  stateFilePath = path.join(REPO_ROOT, DEFAULT_DEPEG_LIVE_STATE_REL_PATH),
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
      reason: err && err.code === "ENOENT" ? "DEPEG_STATE_FILE_MISSING" : "DEPEG_STATE_UNREADABLE",
      stablecoins: [],
    };
  }

  let doc;
  try {
    doc = JSON.parse(rawText);
  } catch {
    return { ok: false, available: true, verified: false, reason: "DEPEG_STATE_CORRUPT_JSON", stablecoins: [] };
  }
  if (!doc || typeof doc !== "object" || Array.isArray(doc)) {
    return { ok: false, available: true, verified: false, reason: "DEPEG_STATE_INVALID_SHAPE", stablecoins: [] };
  }
  if (doc.schema !== undefined && doc.schema !== DEPEG_LIVE_STATE_SCHEMA) {
    return { ok: false, available: true, verified: false, reason: "DEPEG_STATE_SCHEMA_MISMATCH", stablecoins: [] };
  }
  if (doc.live_order_capable === true || doc.paper_shadow_only === false) {
    return { ok: false, available: true, verified: false, reason: "DEPEG_STATE_UNSAFE_FLAGS", stablecoins: [] };
  }

  if (verifySha && typeof doc.snapshot_sha256 === "string") {
    const body = Object.fromEntries(Object.entries(doc).filter(([k]) => k !== "snapshot_sha256"));
    const expected = canonicalSha256(body);
    if (!/^[a-f0-9]{64}$/.test(doc.snapshot_sha256) || doc.snapshot_sha256 !== expected) {
      return { ok: false, available: true, verified: false, reason: "DEPEG_STATE_SHA256_MISMATCH", stablecoins: [] };
    }
  } else if (verifySha) {
    return { ok: false, available: true, verified: false, reason: "DEPEG_STATE_SHA256_MISSING", stablecoins: [] };
  }

  const stampMs = doc.observed_at_ms ?? doc.receipt_ts_ms ?? doc.generated_at_ms ?? null;
  if (nowMs !== null && Number.isSafeInteger(nowMs)) {
    if (!Number.isSafeInteger(stampMs) || stampMs <= 0) {
      return { ok: false, available: true, verified: false, reason: "DEPEG_STATE_MISSING_TIMESTAMP", stablecoins: [] };
    }
    if (stampMs > nowMs) {
      return { ok: false, available: true, verified: false, reason: "DEPEG_STATE_FUTURE_TIMESTAMP", stablecoins: [] };
    }
    if (nowMs - stampMs > maxStateAgeMs) {
      return { ok: false, available: true, verified: false, reason: "DEPEG_STATE_STALE", stablecoins: [] };
    }
  }

  const rows = Array.isArray(doc.stablecoins) ? doc.stablecoins : [];
  const stablecoins = [];
  for (const row of rows) {
    if (!row || typeof row !== "object" || typeof row.asset !== "string") continue;
    try {
      const priceWad = parseDecimalToWad(row.price_usd);
      const pegDeviationBps =
        row.peg_deviation_bps !== undefined && row.peg_deviation_bps !== null
          ? parseSignedBp(row.peg_deviation_bps)
          : priceWad < WAD
            ? -mulDivFloor(WAD - priceWad, BPS, WAD)
            : mulDivFloor(priceWad - WAD, BPS, WAD);
      stablecoins.push({
        asset: row.asset.trim().toUpperCase(),
        priceWad,
        pegDeviationBps,
        depegEpisode: row.depeg_episode === true,
      });
    } catch {
      // skip malformed entries fail-closed
    }
  }

  return {
    ok: true,
    available: true,
    verified: true,
    reason: null,
    observedAtMs: stampMs,
    stablecoins,
    depegAssets: Array.isArray(doc.depeg_assets) ? doc.depeg_assets.map((s) => String(s).toUpperCase()) : [],
  };
}

// -----------------------------------------------------------------------------
// 2. I2 / H15 / P15 Depeg-With-Redemption Par-Arbitrage Parity Gate
// -----------------------------------------------------------------------------

/**
 * Exact BigInt I2 / H15 / P15 Depeg-With-Redemption Par-Arbitrage Parity Gate:
 *   `netEdgeBps = parDiscountBps - gasBps - swapFeeBps - redemptionFeeBps - timeValueBps - counterpartyHaircutBps`
 *   Passes ONLY when `netEdgeBps > minNetEdgeBps` AND a verified active solvent redemption rail
 *   (`SKY_PSM`, `CIRCLE_USDC`, `ETHENA_MINT_REDEEM`) passes every solvency & anti-knife-catching guard!
 */
export function evaluateRedemptionParArbGate({
  asset,
  redemptionRail,
  backingModel = null,
  // Wave 58: every safety flag must be supplied explicitly from a verified source (null = unverified -> refused).
  // There are no default-safe values.
  isBacked = null,
  isAlgorithmic = null,
  railActive = null,
  redemptionPaused = null,
  railFrozen = null,
  redemptionContractVerified = null,
  redemptionContractAddress = null,
  backingRatioBps = null, // >= 10_000n (100.00%) required
  settlementDays = 1,
  maxSettlementDays = 14,
  redemptionCapacityUsdMicro = null,
  notionalUsdMicro = 50_000n * USD_MICRO,
  marketPriceWad = null,
  parValueWad = WAD,
  parDiscountBps = null,
  gasBps = 2n,
  swapFeeBps = 5n,
  redemptionFeeBps = null,
  timeValueBps = 5n,
  counterpartyHaircutBps = null,
  minNetEdgeBps = 15n,
  observedMs = null,
  nowMs = null,
  maxTelemetryAgeMs = 60_000,
  depegLiveState = null,
  depegStatePath = null,
  env = process.env,
} = {}) {
  assertDisarmed(env);

  const sym = typeof asset === "string" && asset.trim().length > 0 ? asset.trim().toUpperCase() : "UNKNOWN";
  const railKey = typeof redemptionRail === "string" ? redemptionRail.trim().toUpperCase() : "";
  const railMeta = Object.hasOwn(ACTIVE_REDEMPTION_RAILS, railKey) ? ACTIVE_REDEMPTION_RAILS[railKey] : null;
  const modelKey =
    typeof backingModel === "string" && backingModel.trim().length > 0
      ? backingModel.trim().toUpperCase()
      : railMeta
        ? railMeta.backingModel
        : "UNKNOWN";

  const unverifiedFlags = [];
  const flagOr = (name, v, unsafeFallback) => {
    if (v === null || v === undefined) {
      unverifiedFlags.push(name);
      return unsafeFallback;
    }
    return reqBool(name, v);
  };
  // An unverified flag never passes: it is recorded and the gate refuses with SAFETY_FLAGS_UNVERIFIED (the neutral
  // placeholder below only keeps the remaining diagnostics computable; it can never make the gate accept).
  const backedFlag = flagOr("isBacked", isBacked, true);
  const algoFlag = flagOr("isAlgorithmic", isAlgorithmic, false);
  const activeFlag = flagOr("railActive", railActive, true);
  const pausedFlag = flagOr("redemptionPaused", redemptionPaused, false);
  const frozenFlag = flagOr("railFrozen", railFrozen, false);
  const contractVerifiedFlag = flagOr("redemptionContractVerified", redemptionContractVerified, true);

  if (backingRatioBps === null || backingRatioBps === undefined) unverifiedFlags.push("backingRatioBps");
  if (redemptionCapacityUsdMicro === null || redemptionCapacityUsdMicro === undefined) unverifiedFlags.push("redemptionCapacityUsdMicro");
  const backRatio = reqBig("backingRatioBps", backingRatioBps ?? BPS, { min: 0n, max: 100_000n });
  const settleDays = reqInt("settlementDays", settlementDays, { min: 0, max: 365 });
  const maxDays = reqInt("maxSettlementDays", maxSettlementDays, { min: 1, max: 365 });
  const capUsd = reqBig("redemptionCapacityUsdMicro", redemptionCapacityUsdMicro ?? notionalUsdMicro, { min: 0n });
  const notionalUsd = reqBig("notionalUsdMicro", notionalUsdMicro, { min: 1n });
  const parWad = reqBig("parValueWad", parValueWad, { min: 1n });

  const gasBp = reqBig("gasBps", gasBps, { min: 0n, max: BPS });
  const swapBp = reqBig("swapFeeBps", swapFeeBps, { min: 0n, max: BPS });
  const redeemBp = reqBig(
    "redemptionFeeBps",
    redemptionFeeBps !== null && redemptionFeeBps !== undefined
      ? redemptionFeeBps
      : railMeta
        ? railMeta.defaultRedemptionFeeBps
        : 0n,
    { min: 0n, max: BPS },
  );
  const timeBp = reqBig("timeValueBps", timeValueBps, { min: 0n, max: BPS });
  const cpHaircutBp = reqBig(
    "counterpartyHaircutBps",
    counterpartyHaircutBps !== null && counterpartyHaircutBps !== undefined
      ? counterpartyHaircutBps
      : railMeta
        ? railMeta.defaultCounterpartyHaircutBps
        : 100n,
    { min: 0n, max: BPS },
  );
  const minNetBp = reqBig("minNetEdgeBps", minNetEdgeBps, { min: 0n, max: BPS });

  const liveState =
    depegLiveState !== null && depegLiveState !== undefined
      ? depegLiveState
      : depegStatePath
        ? loadVerifiedDepegLiveState(depegStatePath, { nowMs })
        : null;

  const reasons = [];
  let hardKnifeCatchBlocked = false;
  if (unverifiedFlags.length > 0) {
    reasons.push("SAFETY_FLAGS_UNVERIFIED");
  }

  // 1. Hard anti-knife-catching solvency & backing model checks
  if (isForbiddenAlgoSymbol(sym) || FORBIDDEN_BACKING_MODELS.has(modelKey) || algoFlag || !backedFlag) {
    reasons.push("ALGORITHMIC_OR_UNBACKED_STABLECOIN_HARD_REFUSED");
    hardKnifeCatchBlocked = true;
  }

  // 2. Verified active redemption rail check (SKY_PSM / CIRCLE_USDC / ETHENA_MINT_REDEEM)
  if (!railMeta) {
    reasons.push("UNVERIFIED_OR_UNSUPPORTED_REDEMPTION_RAIL");
    hardKnifeCatchBlocked = true;
  } else if (!railMeta.supportedAssets.includes(sym)) {
    reasons.push("ASSET_NOT_SUPPORTED_BY_REDEMPTION_RAIL");
    hardKnifeCatchBlocked = true;
  }

  if (pausedFlag || !activeFlag || frozenFlag) {
    reasons.push("REDEMPTION_RAIL_PAUSED_OR_INACTIVE");
    hardKnifeCatchBlocked = true;
  }
  if (backRatio < BPS) {
    reasons.push("UNDERCOLLATERALIZED_BACKING_HARD_REFUSED");
    hardKnifeCatchBlocked = true;
  }
  if (!contractVerifiedFlag) {
    reasons.push("REDEMPTION_CONTRACT_UNVERIFIED");
  }
  if (redemptionContractAddress !== null && redemptionContractAddress !== undefined) {
    const cleanAddr = String(redemptionContractAddress).trim().toLowerCase();
    if (!ADDRESS_RE.test(cleanAddr) || cleanAddr === ZERO_ADDRESS) {
      reasons.push("INVALID_REDEMPTION_CONTRACT_ADDRESS");
    }
  }

  // 3. Capacity, settlement window, live-state integrity, & telemetry freshness checks
  if (capUsd < notionalUsd) {
    reasons.push("INSUFFICIENT_REDEMPTION_CAPACITY");
  }
  const effectiveMaxDays = railMeta ? Math.min(maxDays, railMeta.maxSettlementDays) : maxDays;
  if (settleDays > effectiveMaxDays) {
    reasons.push("REDEMPTION_SETTLEMENT_WINDOW_EXCEEDED");
  }
  if (liveState && liveState.available === true && liveState.verified !== true) {
    reasons.push(liveState.reason || "DEPEG_LIVE_STATE_UNVERIFIED");
  }
  if (observedMs !== null && nowMs !== null) {
    const obs = reqInt("observedMs", observedMs, { min: 1 });
    const clk = reqInt("nowMs", nowMs, { min: 1 });
    const maxAge = reqInt("maxTelemetryAgeMs", maxTelemetryAgeMs, { min: 0, max: 86_400_000 });
    if (obs > clk) reasons.push("FUTURE_DEPEG_TELEMETRY");
    else if (clk - obs > maxAge) reasons.push("STALE_DEPEG_TELEMETRY");
  }

  // 4. Resolve parDiscountBps (explicit BigInt, marketPriceWad, or verified live state row)
  let resolvedPriceWad = marketPriceWad !== null && marketPriceWad !== undefined ? reqBig("marketPriceWad", marketPriceWad, { min: 1n }) : null;
  let liveContextApplied = false;
  if (resolvedPriceWad === null && parDiscountBps === null && liveState?.verified === true) {
    const match = liveState.stablecoins.find((r) => r.asset === sym);
    if (match) {
      resolvedPriceWad = match.priceWad;
      liveContextApplied = true;
    }
  }

  let discountBp;
  if (parDiscountBps !== null && parDiscountBps !== undefined) {
    discountBp = reqBig("parDiscountBps", parDiscountBps, { min: 0n, max: BPS });
  } else if (resolvedPriceWad !== null) {
    discountBp = resolvedPriceWad < parWad ? mulDivFloor(parWad - resolvedPriceWad, BPS, parWad) : 0n;
  } else {
    discountBp = 0n;
    reasons.push("MISSING_PAR_DISCOUNT_OR_MARKET_PRICE");
  }

  if (discountBp <= 0n) {
    reasons.push("NO_PAR_DISCOUNT_AVAILABLE");
  }

  // 5. Exact I2 / H15 / P15 Par-Arbitrage Parity Equation (exact BigInt bps):
  //    netEdgeBps = parDiscountBps - gasBps - swapFeeBps - redemptionFeeBps - timeValueBps - counterpartyHaircutBps
  const totalCostBps = gasBp + swapBp + redeemBp + timeBp + cpHaircutBp;
  const netEdgeBps = discountBp - totalCostBps;
  if (netEdgeBps <= minNetBp) {
    reasons.push("NET_EDGE_BPS_AT_OR_BELOW_MIN");
  }

  const estimatedNetProfitUsdMicro = netEdgeBps > 0n ? mulDivFloor(notionalUsd, netEdgeBps, BPS) : 0n;
  const uniqueReasons = [...new Set(reasons)];
  const accepted = uniqueReasons.length === 0;

  return {
    schema: SCHEMA,
    accepted,
    failClosed: !accepted,
    hardKnifeCatchBlocked,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    asset: sym,
    redemptionRail: railMeta ? railMeta.id : railKey || "NONE",
    backingModel: modelKey,
    backingRatioBps: backRatio,
    settlementDays: settleDays,
    maxSettlementDays: effectiveMaxDays,
    parDiscountBps: discountBp,
    gasBps: gasBp,
    swapFeeBps: swapBp,
    redemptionFeeBps: redeemBp,
    timeValueBps: timeBp,
    counterpartyHaircutBps: cpHaircutBp,
    totalCostBps,
    netEdgeBps,
    minNetEdgeBps: minNetBp,
    notionalUsdMicro: notionalUsd,
    estimatedNetProfitUsdMicro: accepted ? estimatedNetProfitUsdMicro : 0n,
    liveContextApplied,
    liveStateVerified: liveState?.verified === true,
    unverifiedSafetyFlags: unverifiedFlags,
    reasons: uniqueReasons,
    status: accepted ? `PAR_ARB_ACCEPTED_${railMeta.id}` : `REFUSED_${uniqueReasons[0]}`,
  };
}

/**
 * R-118 / KEEPERS-B-2: gate for a plan bound to an owner ATOMIC V3 route (one executeFlashSteps / executeBatchSteps
 * transaction; the executor enforces minProfit > 0 and no balance decrease, so it ends flat plus profit). Such a route
 * holds no inventory across time, so the redemption-solvency terms (rail, backing ratio, contract identity, capacity,
 * settlement, time value, haircut) protect nothing and blocked 100% of sends. Kept, fail closed: the hard broken-peg
 * breaker on the scanner's on-chain depeg and on the verified live-state row of EVERY leg (a knife-catch block), the
 * forbidden algorithmic asset list on EVERY leg (`asset` plus `legs`: the plan's stable, borrow / reserve token,
 * intermediate token and both pair symbols), and the scanner's own exact net hurdle (net > 0, margin >=
 * minNetMarginBps). Routes that are not atomic keep evaluateRedemptionParArbGate in full.
 */
export function evaluateAtomicDepegRouteGate({
  asset,
  legs = [],
  regime = null,
  depegBp = null,
  netProfitUsdMicro = null,
  netMarginBps = null,
  minNetMarginBps = 0n,
  hardDepegCircuitBreakerBp = 1_000n,
  depegLiveState = null,
  env = process.env,
} = {}) {
  assertDisarmed(env);
  const norm = (v) => (typeof v === "string" ? v.trim().toUpperCase() : "");
  const syms = [...new Set([asset, ...(Array.isArray(legs) ? legs : [])].map(norm).filter(Boolean))];
  const sym = syms[0] ?? "UNKNOWN";
  const breakerBp = reqBig("hardDepegCircuitBreakerBp", hardDepegCircuitBreakerBp, { min: 1n, max: BPS });
  const minNetBp = reqBig("minNetMarginBps", minNetMarginBps, { min: 0n, max: BPS });
  const absBp = (v) => (typeof v === "bigint" ? (v < 0n ? -v : v) : null);
  const dep = absBp(depegBp);
  const rows = depegLiveState?.verified === true && Array.isArray(depegLiveState.stablecoins) ? depegLiveState.stablecoins : [];
  const liveBroken = rows.some((r) => syms.includes(r?.asset) && (absBp(r.pegDeviationBps) ?? 0n) > breakerBp);
  const reasons = [];
  let hardKnifeCatchBlocked = false;
  if (syms.length === 0) {
    reasons.push("PLAN_LEGS_UNKNOWN");
    hardKnifeCatchBlocked = true;
  }
  if (regime === "BROKEN_PEG_BLOCKED" || dep === null || dep > breakerBp || liveBroken) {
    reasons.push("BROKEN_PEG_CIRCUIT_BREAKER");
    hardKnifeCatchBlocked = true;
  }
  if (syms.some(isForbiddenAlgoSymbol)) {
    reasons.push("ALGORITHMIC_OR_UNBACKED_STABLECOIN_HARD_REFUSED");
    hardKnifeCatchBlocked = true;
  }
  if (typeof netProfitUsdMicro !== "bigint" || netProfitUsdMicro <= 0n) reasons.push("NON_POSITIVE_NET_PROFIT");
  else if (typeof netMarginBps !== "bigint" || netMarginBps < minNetBp) reasons.push("NET_MARGIN_BELOW_MIN");
  const accepted = reasons.length === 0;
  return {
    schema: SCHEMA,
    gate: "ATOMIC_V3_ROUTE",
    accepted,
    failClosed: !accepted,
    hardKnifeCatchBlocked,
    asset: sym,
    legs: syms,
    redemptionRail: "ATOMIC_NO_INVENTORY",
    parDiscountBps: dep ?? 0n,
    netEdgeBps: typeof netMarginBps === "bigint" ? netMarginBps : 0n,
    reasons,
    status: accepted ? "ATOMIC_ROUTE_ACCEPTED" : `REFUSED_${reasons[0]}`,
  };
}

// -----------------------------------------------------------------------------
// Deterministic Self-Check Suite (called by deploy/soak_all_bots.mjs)
// -----------------------------------------------------------------------------

export function runSelfCheck(env = { STABLE_DEPEG_LIVE_ARMED: "0" }) {
  const checks = [];
  const add = (id, ok, detail) => checks.push({ id, ok: ok === true, detail });
  const nowMs = 1_795_996_800_000;
  // Explicit, verified safety flags (Wave 58: the gate has no default-safe values)
  const VERIFIED = {
    isBacked: true,
    isAlgorithmic: false,
    railActive: true,
    redemptionPaused: false,
    railFrozen: false,
    redemptionContractVerified: true,
    backingRatioBps: BPS,
    redemptionCapacityUsdMicro: 1_000_000n * USD_MICRO,
  };

  // 1. All 3 active redemption rails (SKY_PSM, CIRCLE_USDC, ETHENA_MINT_REDEEM) pass exact I2/H15/P15 math
  const skyOk = evaluateRedemptionParArbGate({
    asset: "DAI",
    redemptionRail: "SKY_PSM",
    ...VERIFIED,
    parDiscountBps: 80n,
    gasBps: 3n,
    swapFeeBps: 5n,
    redemptionFeeBps: 0n,
    timeValueBps: 2n,
    counterpartyHaircutBps: 5n, // 80 - 15 = 65bp > 15bp
    minNetEdgeBps: 15n,
    observedMs: nowMs - 1_000,
    nowMs,
    env,
  });
  const circleOk = evaluateRedemptionParArbGate({
    asset: "USDC",
    redemptionRail: "CIRCLE_USDC",
    ...VERIFIED,
    marketPriceWad: 985_000_000_000_000_000n, // $0.985 -> 150bp discount
    gasBps: 4n,
    swapFeeBps: 5n,
    redemptionFeeBps: 0n,
    timeValueBps: 6n,
    counterpartyHaircutBps: 10n, // 150 - 25 = 125bp > 15bp
    settlementDays: 2,
    observedMs: nowMs - 1_000,
    nowMs,
    env,
  });
  const ethenaOk = evaluateRedemptionParArbGate({
    asset: "USDe",
    redemptionRail: "ETHENA_MINT_REDEEM",
    ...VERIFIED,
    parDiscountBps: 120n,
    gasBps: 5n,
    swapFeeBps: 10n,
    redemptionFeeBps: 10n,
    timeValueBps: 10n,
    counterpartyHaircutBps: 25n, // 120 - 60 = 60bp > 15bp
    settlementDays: 3,
    observedMs: nowMs - 1_000,
    nowMs,
    env,
  });
  add(
    "active_redemption_rails_exact_par_arb_math",
    skyOk.accepted &&
      skyOk.netEdgeBps === 65n &&
      circleOk.accepted &&
      circleOk.parDiscountBps === 150n &&
      circleOk.netEdgeBps === 125n &&
      ethenaOk.accepted &&
      ethenaOk.netEdgeBps === 60n,
    `sky=${skyOk.netEdgeBps}bp circle=${circleOk.netEdgeBps}bp ethena=${ethenaOk.netEdgeBps}bp`,
  );

  // 2. Algorithmic / unbacked UST knife-catching HARD-REFUSED
  const ustRefused = evaluateRedemptionParArbGate({
    asset: "UST",
    redemptionRail: "ALGO_BURN_MINT",
    backingModel: "ALGORITHMIC",
    isBacked: false,
    isAlgorithmic: true,
    parDiscountBps: 3_500n, // juicy 35% discount on UST -> MUST HARD REFUSE!
    env,
  });
  add(
    "algorithmic_unbacked_knife_catch_hard_refused",
    !ustRefused.accepted &&
      ustRefused.hardKnifeCatchBlocked === true &&
      ustRefused.reasons.includes("ALGORITHMIC_OR_UNBACKED_STABLECOIN_HARD_REFUSED") &&
      ustRefused.reasons.includes("UNVERIFIED_OR_UNSUPPORTED_REDEMPTION_RAIL"),
    `reasons=${ustRefused.reasons.join(",")}`,
  );

  // 3. Paused redemption rail & undercollateralized backing HARD-REFUSED
  const pausedRail = evaluateRedemptionParArbGate({
    asset: "USDC",
    redemptionRail: "CIRCLE_USDC",
    ...VERIFIED,
    redemptionPaused: true,
    parDiscountBps: 300n,
    env,
  });
  const underBacked = evaluateRedemptionParArbGate({
    asset: "DAI",
    redemptionRail: "SKY_PSM",
    ...VERIFIED,
    backingRatioBps: 9_400n, // 94% < 100% -> HARD REFUSED!
    parDiscountBps: 400n,
    env,
  });
  add(
    "paused_and_undercollateralized_rails_hard_refused",
    !pausedRail.accepted &&
      pausedRail.hardKnifeCatchBlocked === true &&
      pausedRail.reasons.includes("REDEMPTION_RAIL_PAUSED_OR_INACTIVE") &&
      !underBacked.accepted &&
      underBacked.hardKnifeCatchBlocked === true &&
      underBacked.reasons.includes("UNDERCOLLATERALIZED_BACKING_HARD_REFUSED"),
    `paused=${pausedRail.reasons[0]} underBacked=${underBacked.reasons[0]}`,
  );

  // 4. Net edge <= minNetEdgeBps refused & tampered live state refused
  const thinEdge = evaluateRedemptionParArbGate({
    asset: "DAI",
    redemptionRail: "SKY_PSM",
    ...VERIFIED,
    parDiscountBps: 30n,
    gasBps: 5n,
    swapFeeBps: 5n,
    redemptionFeeBps: 0n,
    timeValueBps: 2n,
    counterpartyHaircutBps: 3n, // 30 - 15 = 15bp == minNetEdgeBps -> strict > refuses!
    minNetEdgeBps: 15n,
    env,
  });
  const tamperedLive = evaluateRedemptionParArbGate({
    asset: "USDC",
    redemptionRail: "CIRCLE_USDC",
    ...VERIFIED,
    parDiscountBps: 100n,
    depegLiveState: { ok: false, available: true, verified: false, reason: "DEPEG_STATE_SHA256_MISMATCH" },
    env,
  });
  add(
    "strict_min_edge_and_live_state_integrity",
    !thinEdge.accepted &&
      thinEdge.reasons.includes("NET_EDGE_BPS_AT_OR_BELOW_MIN") &&
      !tamperedLive.accepted &&
      tamperedLive.reasons.includes("DEPEG_STATE_SHA256_MISMATCH"),
    `thin=${thinEdge.reasons[0]} tampered=${tamperedLive.reasons[0]}`,
  );

  // 4b. Wave 58: a gate call without explicit verified safety flags is refused (no default-safe values)
  const unverified = evaluateRedemptionParArbGate({
    asset: "DAI",
    redemptionRail: "SKY_PSM",
    parDiscountBps: 200n,
    gasBps: 1n,
    swapFeeBps: 1n,
    redemptionFeeBps: 0n,
    timeValueBps: 0n,
    counterpartyHaircutBps: 0n,
    env,
  });
  add(
    "unverified_safety_flags_refused",
    !unverified.accepted && unverified.reasons.includes("SAFETY_FLAGS_UNVERIFIED") && unverified.unverifiedSafetyFlags.length === 8,
    `unverified=${unverified.unverifiedSafetyFlags.join(",")}`,
  );

  // 5. Disarmed guard strictly rejects STABLE_DEPEG_LIVE_ARMED=1
  let armedRefused = false;
  try {
    evaluateRedemptionParArbGate({
      asset: "DAI",
      redemptionRail: "SKY_PSM",
    ...VERIFIED,
      parDiscountBps: 100n,
      env: { STABLE_DEPEG_LIVE_ARMED: "1" },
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
    verified_redemption_rails: [...VERIFIED_REDEMPTION_RAIL_IDS],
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
