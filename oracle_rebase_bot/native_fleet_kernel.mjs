/**
 * APEX Wave 49 S2-A — Optional Release Rust N-API (`fleet_kernels/1`) & Exact BigInt Twin
 * for `oracle_rebase_bot` (`mc_erc4626_pendle_quote`).
 *
 * Pure Lane A, zero external npm dependencies, strictly DISARMED (`ORACLE_REBASE_LIVE_ARMED=0`).
 *
 * Covers:
 *   - OpenZeppelin ERC-4626 `previewDeposit` / `previewRedeem` (floor) and `previewMint` / `previewWithdraw`
 *     (ceil) with OZ virtual offset (`supply + 10^decimals_offset`, `assets + 1`) + `assets_per_share_e18`.
 *   - Optional Pendle PT/SY yield & discount section (`pt_to_asset_e18`, `seconds_to_expiry`,
 *     `discount_to_par_e18`, `discount_to_par_bps`, simple non-compounded `implied_apr_bps`, `yield_spread_bps`).
 *   - Optional Pyth vs Chainlink oracle-lag check (`gap_bps`, `conf_adjusted_gap_bps`, `edge_bps`,
 *     `direction`, `fast_age_secs`, `slow_age_secs`, `edge_ok`).
 *
 * Fail-closed auto-loader:
 *   - Auto-loads `../rust/apex-napi/index.mjs` at startup when `APEX_NAPI_DISABLE !== "1"` and
 *     `APEX_RUST_CORE !== "0"`, verifying:
 *       1. Presence of `fleet_kernels/1` exports (`mc_erc4626_pendle_quote`, `fleet_kernels_contract`),
 *       2. `nativeLoaded === true`,
 *       3. Exact `FLEET_KERNELS_CONTRACT` equality, and
 *       4. Bit-exact startup self-parity across all `PARITY_VECTORS` (value + refusal parity).
 *   - Falls back cleanly and bit-exactly to the pure-ESM BigInt twin with an explicit reason code:
 *     `NAPI_DISABLED` | `NAPI_ABSENT` | `NAPI_LOAD_FAILED` | `NAPI_API_MISSING` |
 *     `NAPI_NATIVE_UNLOADED` | `NAPI_PARITY_MISMATCH`.
 */

import fs from "node:fs";
import { fileURLToPath } from "node:url";

import { BROADCAST_CAPABLE, assertDisarmed } from "./rpc_safety.mjs";

export const NATIVE_FLEET_SCHEMA = "apex.oracle_rebase_bot.native_fleet_kernel.v1";
export const NATIVE_KERNEL_NAME = "mc_erc4626_pendle_quote";
export const NATIVE_ADDON_SPECIFIERS = Object.freeze(["../rust/apex-napi/index.mjs"]);
export const NATIVE_DISABLE_SWITCH = "APEX_NAPI_DISABLE";
export const RUST_CORE_SWITCH = "APEX_RUST_CORE";
export const ENV_LIVE_ARMED_KEY = "ORACLE_REBASE_LIVE_ARMED";
export const LIVE_BROADCAST_CAPABLE = BROADCAST_CAPABLE; // strictly false

export const FLEET_KERNELS_CONTRACT_VERSION = 1;
export const FLEET_KERNELS_CONSTS = Object.freeze([
  ["FK_BPS_DENOM", 10_000n],
  ["FK_PPM_DENOM", 1_000_000n],
  ["FK_E18", 1_000_000_000_000_000_000n],
  ["FK_USD_E6", 1_000_000n],
  ["FK_NOTIONAL_DIVISOR", 1_000_000_000_000_000_000_000_000_000_000n],
  ["FK_SECONDS_PER_YEAR", 31_536_000n],
  ["FK_ERC4626_MAX_DECIMALS_OFFSET", 18n],
  ["FK_PGA_MAX_COMPETITORS", 10_000n],
  ["FK_PGA_MODEL_TULLOCK", 1n],
]);

export const FLEET_KERNELS_CONTRACT =
  `fleet_kernels/${FLEET_KERNELS_CONTRACT_VERSION}` +
  FLEET_KERNELS_CONSTS.map(([k, v]) => `;${k}=${v.toString()}`).join("");

export function fleetKernelsContract() {
  return FLEET_KERNELS_CONTRACT;
}

const C = Object.fromEntries(FLEET_KERNELS_CONSTS);
const BPS = C.FK_BPS_DENOM;
const E18 = C.FK_E18;
const YEAR = C.FK_SECONDS_PER_YEAR;

const U128_MAX = (1n << 128n) - 1n;
const I128_MAX = (1n << 127n) - 1n;
const I128_MIN = -(1n << 127n);
const I128_MIN_MAG = 1n << 127n;
const MAX_INT_STRING_BYTES = 64;
const UTF8 = new TextEncoder();

// -----------------------------------------------------------------------------
// Exact Boundary Decoding (bit-identical to PR #438 rust/apex-napi/fleet_twins.mjs)
// -----------------------------------------------------------------------------

function decodeUnsigned(v, what, bits) {
  let n;
  if (typeof v === "bigint") {
    if (v < 0n) throw new RangeError(`${what} must be non-negative`);
    if (v > U128_MAX) throw new RangeError(`${what} out of u128 range`);
    n = v;
  } else if (typeof v === "string") {
    const len = UTF8.encode(v).length;
    if (len === 0 || len > MAX_INT_STRING_BYTES) {
      throw new RangeError(`${what} must be a non-empty exact decimal integer string`);
    }
    if (!/^[0-9]+$/.test(v)) throw new TypeError(`${what} must be an exact non-negative base-10 integer string`);
    n = BigInt(v);
    if (n > U128_MAX) throw new RangeError(`${what} out of u128 range`);
  } else {
    throw new TypeError(`${what} must be a BigInt or exact integer string (JS number floats are refused)`);
  }
  if (bits < 128 && n > (1n << BigInt(bits)) - 1n) throw new RangeError(`${what} out of u${bits} range`);
  return n;
}

function decodeSigned(v, what, bits) {
  let n;
  if (typeof v === "bigint") {
    if (v > I128_MAX) throw new RangeError(`${what} exceeds i128::MAX`);
    if (v < I128_MIN) throw new RangeError(`${what} below i128::MIN`);
    n = v;
  } else if (typeof v === "string") {
    const len = UTF8.encode(v).length;
    if (len === 0 || len > MAX_INT_STRING_BYTES) {
      throw new RangeError(`${what} must be a non-empty exact decimal integer string`);
    }
    if (!/^-?[0-9]+$/.test(v)) throw new TypeError(`${what} must be an exact signed base-10 integer string`);
    n = BigInt(v);
    if (n > I128_MAX || n < I128_MIN) throw new RangeError(`${what} out of i128 range`);
  } else {
    throw new TypeError(`${what} must be a BigInt or exact integer string (JS number floats are refused)`);
  }
  if (bits < 128) {
    const hi = (1n << BigInt(bits - 1)) - 1n;
    if (n > hi || n < -hi - 1n) throw new RangeError(`${what} out of i${bits} range`);
  }
  return n;
}

function expectObject(v, what) {
  if (typeof v !== "object" || v === null || Array.isArray(v)) throw new TypeError(`${what} must be a plain object`);
  return v;
}

function expectArgc(args, n, name) {
  if (args.length !== n) throw new TypeError(`${name} expects ${n} argument(s), got ${args.length}`);
}

function req(obj, key) {
  const v = obj[key];
  if (v === undefined) throw new TypeError(`missing required field ${key}`);
  return v;
}

const reqU = (obj, key, bits) => decodeUnsigned(req(obj, key), key, bits);
const reqI = (obj, key, bits) => decodeSigned(req(obj, key), key, bits);
const optU = (obj, key, bits, dflt) => (obj[key] === undefined ? dflt : decodeUnsigned(obj[key], key, bits));
const optI = (obj, key, bits, dflt) => (obj[key] === undefined ? dflt : decodeSigned(obj[key], key, bits));

function optSection(obj, key) {
  const v = obj[key];
  return v === undefined || v === null ? null : v;
}

// -----------------------------------------------------------------------------
// Exact BigInt Arithmetic (bit-identical to rust/apex-core/src/fleet_kernels.rs)
// -----------------------------------------------------------------------------

const overflow = () => new RangeError("overflow: a value does not fit its integer type");
const invalid = (what) => new RangeError(what);
const stale = (what) => new RangeError(`stale: ${what}`);

function floorMd(a, b, d) {
  const q = (a * b) / d;
  if (q > U128_MAX) throw overflow();
  return q;
}

function ceilMd(a, b, d) {
  const p = a * b;
  const q = p / d + (p % d === 0n ? 0n : 1n);
  if (q > U128_MAX) throw overflow();
  return q;
}

function posI128(mag) {
  if (mag > I128_MAX) throw overflow();
  return mag;
}

function negI128(mag) {
  if (mag > I128_MIN_MAG) throw overflow();
  return -mag;
}

const signed = (negative, mag) => (negative ? negI128(mag) : posI128(mag));

function checkedI128(v) {
  if (v > I128_MAX || v < I128_MIN) throw overflow();
  return v;
}

function age(ts, now, maxAge, future, staleWhat) {
  if (ts > now) throw invalid(future);
  const a = now - ts;
  if (a > maxAge) throw stale(staleWhat);
  return a;
}

function erc4626Preview(v, assetsIn, sharesIn) {
  if (v.decimals_offset > C.FK_ERC4626_MAX_DECIMALS_OFFSET) throw invalid("decimals_offset must be at most 18");
  const va = v.total_assets + 1n;
  if (va > U128_MAX) throw overflow();
  const vs = v.total_supply + 10n ** v.decimals_offset;
  if (vs > U128_MAX) throw overflow();
  return {
    preview_deposit: floorMd(assetsIn, vs, va),
    preview_mint: ceilMd(sharesIn, va, vs),
    preview_withdraw: ceilMd(assetsIn, vs, va),
    preview_redeem: floorMd(sharesIn, va, vs),
    assets_per_share_e18: floorMd(E18, va, vs),
  };
}

function pendlePtQuote(p) {
  if (p.pt_to_sy_rate_e18 === 0n) throw invalid("pt_to_sy_rate_e18 must be positive");
  if (p.sy_exchange_rate_e18 === 0n) throw invalid("sy_exchange_rate_e18 must be positive");
  if (p.now_ts >= p.expiry_ts) throw new RangeError("expired: the Pendle market is at or past expiry");
  const tte = p.expiry_ts - p.now_ts;
  const x = floorMd(p.pt_to_sy_rate_e18, p.sy_exchange_rate_e18, E18);
  if (x === 0n) throw invalid("pt_to_asset rate floors to zero");
  if (x > I128_MAX) throw overflow();
  const negative = x > E18;
  const mag = negative ? x - E18 : E18 - x;
  const implied = signed(negative, floorMd(mag, BPS * YEAR, x) / tte);
  return {
    pt_to_asset_e18: x,
    seconds_to_expiry: tte,
    discount_to_par_e18: signed(negative, mag),
    discount_to_par_bps: signed(negative, mag / (E18 / BPS)),
    implied_apr_bps: implied,
    yield_spread_bps: checkedI128(implied - p.reference_apr_bps),
  };
}

function oracleLagEdge(o) {
  if (o.fast_price_e18 === 0n || o.slow_price_e18 === 0n) throw invalid("oracle prices must be positive");
  if (o.fast_conf_e18 >= o.fast_price_e18) throw invalid("fast_conf_e18 must be below fast_price_e18");
  if (o.cost_bps > BPS) throw invalid("cost_bps must be at most 10000");
  if (o.min_edge_bps > BPS) throw invalid("min_edge_bps must be at most 10000");
  const fastAge = age(
    o.fast_publish_ts,
    o.now_ts,
    o.max_fast_age_secs,
    "fast_publish_ts is after now_ts (clock skew)",
    "fast oracle (Pyth) is older than max_fast_age_secs",
  );
  const slowAge = age(
    o.slow_updated_ts,
    o.now_ts,
    o.max_slow_age_secs,
    "slow_updated_ts is after now_ts (clock skew)",
    "slow oracle (Chainlink) is older than max_slow_age_secs",
  );
  let direction = 0n;
  let gap = 0n;
  if (o.fast_price_e18 > o.slow_price_e18) {
    direction = 1n;
    gap = o.fast_price_e18 - o.slow_price_e18;
  } else if (o.fast_price_e18 < o.slow_price_e18) {
    direction = -1n;
    gap = o.slow_price_e18 - o.fast_price_e18;
  }
  const gapBps = floorMd(gap, BPS, o.slow_price_e18);
  const net = gap > o.fast_conf_e18 ? gap - o.fast_conf_e18 : 0n;
  const confAdj = floorMd(net, BPS, o.slow_price_e18);
  const edge = posI128(confAdj) - o.cost_bps;
  return {
    gap_bps: gapBps,
    conf_adjusted_gap_bps: confAdj,
    edge_bps: edge,
    direction,
    fast_age_secs: fastAge,
    slow_age_secs: slowAge,
    edge_ok: direction !== 0n && edge > 0n && edge >= o.min_edge_bps,
  };
}

function parsePendle(v) {
  const o = expectObject(v, "Pendle PT section");
  return {
    pt_to_sy_rate_e18: reqU(o, "pt_to_sy_rate_e18", 128),
    sy_exchange_rate_e18: reqU(o, "sy_exchange_rate_e18", 128),
    expiry_ts: reqI(o, "expiry_ts", 64),
    now_ts: reqI(o, "now_ts", 64),
    reference_apr_bps: optI(o, "reference_apr_bps", 64, 0n),
  };
}

function parseOracle(v) {
  const o = expectObject(v, "oracle-lag section");
  return {
    fast_price_e18: reqU(o, "fast_price_e18", 128),
    fast_conf_e18: optU(o, "fast_conf_e18", 128, 0n),
    fast_publish_ts: reqI(o, "fast_publish_ts", 64),
    slow_price_e18: reqU(o, "slow_price_e18", 128),
    slow_updated_ts: reqI(o, "slow_updated_ts", 64),
    now_ts: reqI(o, "now_ts", 64),
    max_fast_age_secs: reqU(o, "max_fast_age_secs", 64),
    max_slow_age_secs: reqU(o, "max_slow_age_secs", 64),
    cost_bps: optU(o, "cost_bps", 32, 0n),
    min_edge_bps: reqU(o, "min_edge_bps", 32),
  };
}

/**
 * Pure-ESM BigInt twin of `rust/apex-napi::mc_erc4626_pendle_quote`.
 * Exact same signature, output shape, boundary decoding, and refusal errors as PR #438.
 */
export function mcErc4626PendleQuoteTwin(...args) {
  expectArgc(args, 1, "mc_erc4626_pendle_quote");
  const obj = expectObject(args[0], "ERC-4626 input");
  const vault = {
    total_assets: reqU(obj, "total_assets", 128),
    total_supply: reqU(obj, "total_supply", 128),
    decimals_offset: optU(obj, "decimals_offset", 32, 0n),
  };
  const assetsIn = optU(obj, "assets_in", 128, 0n);
  const sharesIn = optU(obj, "shares_in", 128, 0n);
  const pendleIn = optSection(obj, "pendle");
  const pendle = pendleIn === null ? null : parsePendle(pendleIn);
  const oracleIn = optSection(obj, "oracle");
  const oracle = oracleIn === null ? null : parseOracle(oracleIn);
  const out = erc4626Preview(vault, assetsIn, sharesIn);
  out.pendle = pendle === null ? null : pendlePtQuote(pendle);
  out.oracle = oracle === null ? null : oracleLagEdge(oracle);
  return out;
}

// -----------------------------------------------------------------------------
// Startup Self-Parity Vectors & Exact Deep Equality Gate
// -----------------------------------------------------------------------------

export const PARITY_VECTORS = Object.freeze([
  {
    label: "oz_offset3_pendle_oracle_golden",
    input: {
      total_assets: 1_000_000n,
      total_supply: 999_000n,
      decimals_offset: 3n,
      assets_in: 12_345n,
      shares_in: 12_345n,
      pendle: {
        pt_to_sy_rate_e18: (95n * E18) / 100n,
        sy_exchange_rate_e18: E18,
        expiry_ts: 15_768_000n,
        now_ts: 0n,
        reference_apr_bps: 800n,
      },
      oracle: {
        fast_price_e18: 2_010n * E18,
        fast_publish_ts: 1_700_000_000n,
        slow_price_e18: 2_000n * E18,
        slow_updated_ts: 1_699_999_000n,
        now_ts: 1_700_000_005n,
        max_fast_age_secs: 10n,
        max_slow_age_secs: 3_600n,
        cost_bps: 10n,
        min_edge_bps: 20n,
      },
    },
  },
  {
    label: "empty_vault_only",
    input: {
      total_assets: 0n,
      total_supply: 0n,
      assets_in: E18,
      shares_in: E18,
      pendle: null,
    },
  },
  {
    label: "pendle_above_par_conf_oracle_strings",
    input: {
      total_assets: "123456789012345678901234",
      total_supply: "120000000000000000000000000",
      decimals_offset: "6",
      assets_in: "999999999999999999",
      shares_in: "1000000000000000000000",
      pendle: {
        pt_to_sy_rate_e18: "920000000000000000",
        sy_exchange_rate_e18: "1100000000000000000",
        expiry_ts: "1800000000",
        now_ts: "1700000000",
        reference_apr_bps: "-50",
      },
      oracle: {
        fast_price_e18: "1990000000000000000000",
        fast_conf_e18: "4000000000000000000",
        fast_publish_ts: "1700000000",
        slow_price_e18: "2000000000000000000000",
        slow_updated_ts: "1699996400",
        now_ts: "1700000000",
        max_fast_age_secs: "5",
        max_slow_age_secs: "3600",
        min_edge_bps: "25",
      },
    },
  },
]);

export const REFUSAL_PARITY_VECTORS = Object.freeze([
  {
    label: "expired_pendle_refusal",
    input: {
      total_assets: 10n,
      total_supply: 10n,
      pendle: { pt_to_sy_rate_e18: E18, sy_exchange_rate_e18: E18, expiry_ts: 100n, now_ts: 100n },
    },
    errorType: RangeError,
  },
  {
    label: "stale_chainlink_refusal",
    input: {
      total_assets: 10n,
      total_supply: 10n,
      oracle: {
        fast_price_e18: E18,
        fast_publish_ts: 1_000n,
        slow_price_e18: E18,
        slow_updated_ts: 0n,
        now_ts: 1_000n,
        max_fast_age_secs: 5n,
        max_slow_age_secs: 999n,
        min_edge_bps: 1n,
      },
    },
    errorType: RangeError,
  },
  {
    label: "offset19_refusal",
    input: { total_assets: 10n, total_supply: 10n, decimals_offset: 19n },
    errorType: RangeError,
  },
]);

function sameErc4626Result(a, b) {
  if (!a || !b || typeof a !== "object" || typeof b !== "object") return false;
  if (
    a.preview_deposit !== b.preview_deposit ||
    a.preview_mint !== b.preview_mint ||
    a.preview_withdraw !== b.preview_withdraw ||
    a.preview_redeem !== b.preview_redeem ||
    a.assets_per_share_e18 !== b.assets_per_share_e18
  ) {
    return false;
  }
  if ((a.pendle === null) !== (b.pendle === null)) return false;
  if (a.pendle !== null) {
    if (
      typeof a.pendle !== "object" ||
      typeof b.pendle !== "object" ||
      a.pendle.pt_to_asset_e18 !== b.pendle.pt_to_asset_e18 ||
      a.pendle.seconds_to_expiry !== b.pendle.seconds_to_expiry ||
      a.pendle.discount_to_par_e18 !== b.pendle.discount_to_par_e18 ||
      a.pendle.discount_to_par_bps !== b.pendle.discount_to_par_bps ||
      a.pendle.implied_apr_bps !== b.pendle.implied_apr_bps ||
      a.pendle.yield_spread_bps !== b.pendle.yield_spread_bps
    ) {
      return false;
    }
  }
  if ((a.oracle === null) !== (b.oracle === null)) return false;
  if (a.oracle !== null) {
    if (
      typeof a.oracle !== "object" ||
      typeof b.oracle !== "object" ||
      a.oracle.gap_bps !== b.oracle.gap_bps ||
      a.oracle.conf_adjusted_gap_bps !== b.oracle.conf_adjusted_gap_bps ||
      a.oracle.edge_bps !== b.oracle.edge_bps ||
      a.oracle.direction !== b.oracle.direction ||
      a.oracle.fast_age_secs !== b.oracle.fast_age_secs ||
      a.oracle.slow_age_secs !== b.oracle.slow_age_secs ||
      a.oracle.edge_ok !== b.oracle.edge_ok
    ) {
      return false;
    }
  }
  return true;
}

function isValidQuoteShape(q) {
  if (!q || typeof q !== "object") return false;
  if (
    typeof q.preview_deposit !== "bigint" ||
    typeof q.preview_mint !== "bigint" ||
    typeof q.preview_withdraw !== "bigint" ||
    typeof q.preview_redeem !== "bigint" ||
    typeof q.assets_per_share_e18 !== "bigint"
  ) {
    return false;
  }
  if (q.pendle !== null) {
    if (
      !q.pendle ||
      typeof q.pendle !== "object" ||
      typeof q.pendle.pt_to_asset_e18 !== "bigint" ||
      typeof q.pendle.seconds_to_expiry !== "bigint" ||
      typeof q.pendle.discount_to_par_e18 !== "bigint" ||
      typeof q.pendle.discount_to_par_bps !== "bigint" ||
      typeof q.pendle.implied_apr_bps !== "bigint" ||
      typeof q.pendle.yield_spread_bps !== "bigint"
    ) {
      return false;
    }
  }
  if (q.oracle !== null) {
    if (
      !q.oracle ||
      typeof q.oracle !== "object" ||
      typeof q.oracle.gap_bps !== "bigint" ||
      typeof q.oracle.conf_adjusted_gap_bps !== "bigint" ||
      typeof q.oracle.edge_bps !== "bigint" ||
      typeof q.oracle.direction !== "bigint" ||
      typeof q.oracle.fast_age_secs !== "bigint" ||
      typeof q.oracle.slow_age_secs !== "bigint" ||
      typeof q.oracle.edge_ok !== "boolean"
    ) {
      return false;
    }
  }
  return true;
}

/** Verifies native `mc_erc4626_pendle_quote` matches the pure-ESM BigInt twin bit-for-bit on all parity vectors. */
export function verifyNativeParity(nativeFn) {
  for (const vec of PARITY_VECTORS) {
    const expected = mcErc4626PendleQuoteTwin(vec.input);
    const actual = nativeFn(vec.input);
    if (!isValidQuoteShape(actual) || !sameErc4626Result(actual, expected)) {
      return false;
    }
  }
  for (const vec of REFUSAL_PARITY_VECTORS) {
    let threw = false;
    try {
      nativeFn(vec.input);
    } catch (err) {
      threw = err instanceof vec.errorType;
    }
    if (!threw) return false;
  }
  return true;
}

// -----------------------------------------------------------------------------
// Fail-Closed Auto-Loader Registry & Dispatch
// -----------------------------------------------------------------------------

const registry = {
  loaded: false,
  crossCheck: false,
  fn: null,
  addon: null,
  reason: "NAPI_NATIVE_UNLOADED",
  detail: "native addon not probed yet",
  contractMatched: false,
  startupParityVerified: false,
  stats: { nativeCalls: 0, jsCalls: 0, nativeErrors: 0, parityChecks: 0, parityMismatches: 0 },
};

export function resetNativeFleetKernel() {
  registry.loaded = false;
  registry.crossCheck = false;
  registry.fn = null;
  registry.addon = null;
  registry.reason = "NAPI_NATIVE_UNLOADED";
  registry.detail = "native addon not loaded (exact JS twin decides)";
  registry.contractMatched = false;
  registry.startupParityVerified = false;
  registry.stats = { nativeCalls: 0, jsCalls: 0, nativeErrors: 0, parityChecks: 0, parityMismatches: 0 };
}

/**
 * Attempts fail-closed load of `../rust/apex-napi/index.mjs` (`fleet_kernels/1`), checking
 * `nativeLoaded === true`, `mc_erc4626_pendle_quote` export, `FLEET_KERNELS_CONTRACT`, and
 * startup self-parity. Never throws on missing/disabled/unloaded/stale addon; falls back cleanly
 * to the exact JS BigInt twin.
 */
export async function loadNativeFleetKernel({
  env = process.env,
  importFn = null,
  specifiers = NATIVE_ADDON_SPECIFIERS,
  baseUrl = import.meta.url,
  crossCheck = false,
  force = false,
} = {}) {
  assertDisarmed(env);
  if (registry.loaded && !force) return nativeFleetStatus();
  resetNativeFleetKernel();
  registry.loaded = true;
  registry.crossCheck = crossCheck === true;

  if (env?.[NATIVE_DISABLE_SWITCH] === "1") {
    registry.reason = "NAPI_DISABLED";
    registry.detail = `disabled (${NATIVE_DISABLE_SWITCH}=1): exact JS twin decides`;
    return nativeFleetStatus();
  }
  if (env?.[RUST_CORE_SWITCH] === "0") {
    registry.reason = "NAPI_DISABLED";
    registry.detail = `switched off (${RUST_CORE_SWITCH}=0): exact JS twin decides`;
    return nativeFleetStatus();
  }

  const load = typeof importFn === "function" ? importFn : (href) => import(href);
  let sawAnyFile = false;

  for (const spec of specifiers) {
    let url;
    try {
      url = new URL(spec, baseUrl);
    } catch {
      continue;
    }
    if (typeof importFn !== "function" && url.protocol === "file:") {
      let present = false;
      try {
        present = fs.statSync(fileURLToPath(url)).isFile();
      } catch {
        present = false;
      }
      if (!present) {
        registry.reason = "NAPI_ABSENT";
        registry.detail = "rust/apex-napi/index.mjs absent: exact JS twin decides";
        continue;
      }
    }
    sawAnyFile = true;

    let mod;
    try {
      mod = await load(url.href);
    } catch {
      registry.reason = "NAPI_LOAD_FAILED";
      registry.detail = "native addon failed to import: exact JS twin decides";
      continue;
    }

    const fns = mod?.default && typeof mod.default === "object" ? mod.default : mod;
    registry.addon = spec;

    if (typeof fns?.[NATIVE_KERNEL_NAME] !== "function" || typeof fns?.fleet_kernels_contract !== "function") {
      registry.reason = "NAPI_API_MISSING";
      registry.detail = "fleet_kernels/1 exports not present on rust/apex-napi (pre-PR-#438): exact JS twin decides";
      break;
    }

    if (fns.nativeLoaded !== true) {
      registry.reason = "NAPI_NATIVE_UNLOADED";
      registry.detail = `native binary not loaded (${String(fns.loadReason ?? "unloaded")}): exact JS twin decides`;
      break;
    }

    let actualContract = null;
    try {
      actualContract = String(fns.fleet_kernels_contract());
    } catch {
      actualContract = null;
    }
    if (actualContract !== FLEET_KERNELS_CONTRACT) {
      registry.reason = "NAPI_PARITY_MISMATCH";
      registry.detail = "fleet_kernels/1 contract mismatch (stale native binary): exact JS twin decides";
      break;
    }
    registry.contractMatched = true;

    let parityOk = false;
    try {
      parityOk = verifyNativeParity(fns[NATIVE_KERNEL_NAME]);
    } catch {
      parityOk = false;
    }
    if (!parityOk) {
      registry.reason = "NAPI_PARITY_MISMATCH";
      registry.detail = "startup self-parity check failed: exact JS twin decides";
      break;
    }

    registry.fn = fns[NATIVE_KERNEL_NAME];
    registry.startupParityVerified = true;
    registry.reason = null;
    registry.detail = "native fleet_kernels/1 contract & self-parity verified";
    break;
  }

  if (!sawAnyFile && registry.fn === null) {
    registry.reason = "NAPI_ABSENT";
  }
  return nativeFleetStatus();
}

export function nativeFleetStatus() {
  return {
    schema: NATIVE_FLEET_SCHEMA,
    kernel: NATIVE_KERNEL_NAME,
    impl: registry.fn ? "native" : "js",
    engine: registry.fn ? "rust_napi" : "js_twin",
    nativeLoaded: registry.fn !== null,
    loaded: registry.loaded,
    addon: registry.addon,
    reason: registry.reason,
    loadReason: registry.reason ?? "loaded",
    detail: registry.detail,
    contract: FLEET_KERNELS_CONTRACT,
    contractMatched: registry.contractMatched,
    startupParityVerified: registry.startupParityVerified,
    crossCheck: registry.crossCheck,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    stats: { ...registry.stats },
  };
}

/**
 * Evaluates `mc_erc4626_pendle_quote(input)` via compiled Release Rust N-API when loaded and
 * parity-verified, falling back bit-exactly to `mcErc4626PendleQuoteTwin(input)`.
 * Returns the exact PR #438 quote object plus `engine: "rust_napi" | "js_twin"` metadata.
 */
export function quoteErc4626Pendle(input) {
  if (registry.fn) {
    let nativeOut = null;
    try {
      const raw = registry.fn(input);
      if (!isValidQuoteShape(raw)) {
        throw new Error("malformed native quote shape");
      }
      nativeOut = raw;
      registry.stats.nativeCalls += 1;
    } catch (err) {
      if (err instanceof TypeError || err instanceof RangeError) {
        // Real contract boundary / domain refusal (e.g. float, expired Pendle, stale oracle)
        throw err;
      }
      registry.stats.nativeErrors += 1;
      nativeOut = null;
    }

    if (nativeOut !== null) {
      if (!registry.crossCheck) {
        return { ...nativeOut, engine: "rust_napi" };
      }
      registry.stats.parityChecks += 1;
      const twinOut = mcErc4626PendleQuoteTwin(input);
      if (!sameErc4626Result(nativeOut, twinOut)) {
        registry.stats.parityMismatches += 1;
        return { ...twinOut, engine: "js_twin", parityMismatch: true };
      }
      return { ...nativeOut, engine: "rust_napi", parityChecked: true };
    }
  }

  registry.stats.jsCalls += 1;
  return { ...mcErc4626PendleQuoteTwin(input), engine: "js_twin" };
}

// Best-effort fail-closed auto-load at module init.
// Only attempts when disarmed (`ORACLE_REBASE_LIVE_ARMED` unset or "0") so armed CLI refusals exit cleanly with code 2.
if (!process.env[ENV_LIVE_ARMED_KEY] || process.env[ENV_LIVE_ARMED_KEY] === "0") {
  try {
    await loadNativeFleetKernel({ env: process.env });
  } catch {
    resetNativeFleetKernel();
  }
}
