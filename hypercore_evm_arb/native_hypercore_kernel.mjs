/**
 * APEX Wave 49 S2-A — Optional Release Rust N-API (`fleet_kernels/1`) & Exact BigInt Twin
 * for `hypercore_evm_arb` (`mc_hypercore_evm_arb_quote`).
 *
 * Pure Lane A, zero external npm dependencies, strictly DISARMED (`HYPERCORE_ARB_LIVE_ARMED=0`).
 *
 * Covers:
 *   - Two-leg HyperCore perp/spot vs HyperEVM pool basis net EV in USD e6 (`NOTIONAL_DIVISOR = 10^30`).
 *   - Exact ppm fees (so HyperCore's fractional-bps tiers are exact: 4.5 bp = 450 ppm, 7.0 bp = 700 ppm).
 *   - Slippage-adjusted buy (ceil) and sell (floor) leg prices, rounded-up ppm fees, HyperEVM gas wei
 *     converted at HYPE USD price (`ceil(gas_cost_wei * hype_px_e18 / 10^30)`), gross/net EV, raw basis
 *     in bps, floored edge in bps, and `profitable` against `min_profit_usd_e6`.
 *   - Fail-closed refusal on zero size/prices, fees >= 1,000,000 ppm, slippage >= 10,000 bps, stale or
 *     future-dated quotes (`core_quote_ms`, `evm_quote_ms`, `hype_px_ms` vs `now_ms`), overflow, or floats.
 *
 * Fail-closed auto-loader:
 *   - Auto-loads `../rust/apex-napi/index.mjs` at startup when `APEX_NAPI_DISABLE !== "1"` and
 *     `APEX_RUST_CORE !== "0"`, verifying `mc_hypercore_evm_arb_quote`, `fleet_kernels_contract`,
 *     `nativeLoaded === true`, `FLEET_KERNELS_CONTRACT`, and startup self-parity vectors.
 *   - Falls back cleanly and bit-exactly to the pure-ESM BigInt twin with explicit reason codes:
 *     `NAPI_DISABLED` | `NAPI_ABSENT` | `NAPI_LOAD_FAILED` | `NAPI_API_MISSING` |
 *     `NAPI_NATIVE_UNLOADED` | `NAPI_PARITY_MISMATCH`.
 */

import fs from "node:fs";
import { fileURLToPath } from "node:url";

import { BROADCAST_CAPABLE, assertDisarmed } from "./rpc_safety.mjs";

export const NATIVE_HYPERCORE_SCHEMA = "apex.hypercore_evm_arb.native_hypercore_kernel.v1";
export const NATIVE_KERNEL_NAME = "mc_hypercore_evm_arb_quote";
export const NATIVE_ADDON_SPECIFIERS = Object.freeze(["../rust/apex-napi/index.mjs"]);
export const NATIVE_DISABLE_SWITCH = "APEX_NAPI_DISABLE";
export const RUST_CORE_SWITCH = "APEX_RUST_CORE";
export const ENV_LIVE_ARMED_KEY = "HYPERCORE_ARB_LIVE_ARMED";
export const LIVE_BROADCAST_CAPABLE = BROADCAST_CAPABLE; // strictly false
export const ACTIVE_ENGINE_NATIVE = "native_rust_napi";
export const ACTIVE_ENGINE_JS_TWIN = "js_twin";

export const DEFAULT_HYPERCORE_PERP_FEE_PPM = 450n; // exact 4.5 bp HyperCore base perp taker
export const DEFAULT_HYPERCORE_SPOT_FEE_PPM = 700n; // exact 7.0 bp HyperCore base spot taker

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
const PPM = C.FK_PPM_DENOM;
const E18 = C.FK_E18;
const NOTIONAL = C.FK_NOTIONAL_DIVISOR;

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

function decodeBool(v, what) {
  if (typeof v !== "boolean") throw new TypeError(`${what} must be a boolean`);
  return v;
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

function checkedI128(v) {
  if (v > I128_MAX || v < I128_MIN) throw overflow();
  return v;
}

function signedBpsFloor(num, den) {
  return num >= 0n ? posI128(floorMd(num, BPS, den)) : negI128(ceilMd(-num, BPS, den));
}

function age(ts, now, maxAge, future, staleWhat) {
  if (ts > now) throw invalid(future);
  const a = now - ts;
  if (a > maxAge) throw stale(staleWhat);
  return a;
}

/** Pure-ESM BigInt twin of PR #438 `rust/apex-napi::mc_hypercore_evm_arb_quote`. */
export function mcHypercoreEvmArbQuoteTwin(...args) {
  expectArgc(args, 1, "mc_hypercore_evm_arb_quote");
  const obj = expectObject(args[0], "HyperCore/HyperEVM arb input");
  const a = {
    size_e18: reqU(obj, "size_e18", 128),
    core_px_e18: reqU(obj, "core_px_e18", 128),
    evm_px_e18: reqU(obj, "evm_px_e18", 128),
    buy_on_evm: decodeBool(req(obj, "buy_on_evm"), "buy_on_evm"),
    core_fee_ppm: reqU(obj, "core_fee_ppm", 32),
    evm_fee_ppm: optU(obj, "evm_fee_ppm", 32, 0n),
    slippage_bps: reqU(obj, "slippage_bps", 32),
    gas_cost_wei: reqU(obj, "gas_cost_wei", 128),
    hype_px_e18: reqU(obj, "hype_px_e18", 128),
    min_profit_usd_e6: optU(obj, "min_profit_usd_e6", 128, 0n),
    now_ms: reqI(obj, "now_ms", 64),
    core_quote_ms: reqI(obj, "core_quote_ms", 64),
    evm_quote_ms: reqI(obj, "evm_quote_ms", 64),
    hype_px_ms: reqI(obj, "hype_px_ms", 64),
    max_quote_age_ms: reqU(obj, "max_quote_age_ms", 64),
  };
  if (a.size_e18 === 0n) throw invalid("size_e18 must be positive");
  if (a.core_px_e18 === 0n) throw invalid("core_px_e18 must be positive");
  if (a.evm_px_e18 === 0n) throw invalid("evm_px_e18 must be positive");
  if (a.hype_px_e18 === 0n) throw invalid("hype_px_e18 must be positive");
  if (a.core_fee_ppm >= PPM || a.evm_fee_ppm >= PPM) throw invalid("fees must be below 1000000 ppm");
  if (a.slippage_bps >= BPS) throw invalid("slippage_bps must be below 10000");
  if (a.min_profit_usd_e6 > I128_MAX) throw invalid("min_profit_usd_e6 must be at most 2^127 - 1");
  age(
    a.core_quote_ms,
    a.now_ms,
    a.max_quote_age_ms,
    "core_quote_ms is after now_ms (clock skew)",
    "HyperCore quote is older than max_quote_age_ms",
  );
  age(
    a.evm_quote_ms,
    a.now_ms,
    a.max_quote_age_ms,
    "evm_quote_ms is after now_ms (clock skew)",
    "HyperEVM quote is older than max_quote_age_ms",
  );
  age(
    a.hype_px_ms,
    a.now_ms,
    a.max_quote_age_ms,
    "hype_px_ms is after now_ms (clock skew)",
    "HYPE price is older than max_quote_age_ms",
  );
  const [buyRaw, sellRaw, buyFeePpm, sellFeePpm] = a.buy_on_evm
    ? [a.evm_px_e18, a.core_px_e18, a.evm_fee_ppm, a.core_fee_ppm]
    : [a.core_px_e18, a.evm_px_e18, a.core_fee_ppm, a.evm_fee_ppm];
  const buyPx = ceilMd(buyRaw, BPS + a.slippage_bps, BPS);
  const sellPx = floorMd(sellRaw, BPS - a.slippage_bps, BPS);
  const buyNotional = ceilMd(a.size_e18, buyPx, NOTIONAL);
  const sellNotional = floorMd(a.size_e18, sellPx, NOTIONAL);
  const buyFee = ceilMd(buyNotional, buyFeePpm, PPM);
  const sellFee = ceilMd(sellNotional, sellFeePpm, PPM);
  const fees = buyFee + sellFee;
  if (fees > U128_MAX) throw overflow();
  const gas = ceilMd(a.gas_cost_wei, a.hype_px_e18, NOTIONAL);
  const gross = posI128(sellNotional) - posI128(buyNotional);
  const costsU = fees + gas;
  if (costsU > U128_MAX) throw overflow();
  const net = checkedI128(gross - posI128(costsU));
  const basis =
    sellRaw >= buyRaw
      ? posI128(floorMd(sellRaw - buyRaw, BPS, buyRaw))
      : negI128(ceilMd(buyRaw - sellRaw, BPS, buyRaw));
  return {
    buy_px_e18: buyPx,
    sell_px_e18: sellPx,
    buy_notional_usd_e6: buyNotional,
    sell_notional_usd_e6: sellNotional,
    fees_usd_e6: fees,
    gas_usd_e6: gas,
    gross_pnl_usd_e6: gross,
    net_ev_usd_e6: net,
    basis_bps: basis,
    edge_bps: signedBpsFloor(net, buyNotional),
    profitable: net > 0n && net >= a.min_profit_usd_e6,
  };
}

function makeSampleArb(over = {}) {
  return {
    size_e18: 1_000n * E18,
    core_px_e18: 25n * E18 + E18 / 10n,
    evm_px_e18: 25n * E18,
    buy_on_evm: true,
    core_fee_ppm: DEFAULT_HYPERCORE_PERP_FEE_PPM, // 450 ppm = 4.5 bp
    slippage_bps: 5n,
    gas_cost_wei: 600_000_000_000_000n,
    hype_px_e18: 25n * E18,
    min_profit_usd_e6: 5_000_000n,
    now_ms: 1_700_000_000_500n,
    core_quote_ms: 1_700_000_000_400n,
    evm_quote_ms: 1_700_000_000_300n,
    hype_px_ms: 1_700_000_000_000n,
    max_quote_age_ms: 1_000n,
    ...over,
  };
}

export const PARITY_VECTORS = Object.freeze([
  { label: "golden_buy_evm_sell_core_450ppm", input: makeSampleArb() },
  { label: "reverse_buy_core_unprofitable", input: makeSampleArb({ buy_on_evm: false }) },
  {
    label: "hl_fee_tiers_strings",
    input: makeSampleArb({
      size_e18: "123456789000000000000",
      core_px_e18: "38912345678901234567",
      evm_px_e18: "39012345678901234567",
      buy_on_evm: false,
      core_fee_ppm: "405",
      evm_fee_ppm: "3000",
      slippage_bps: "3",
      gas_cost_wei: "12345678901234567",
      min_profit_usd_e6: "0",
    }),
  },
]);

export const REFUSAL_PARITY_VECTORS = Object.freeze([
  { label: "stale_hype_refusal", input: makeSampleArb({ hype_px_ms: 1_700_000_000_500n - 1_001n }), errorType: RangeError },
  { label: "clock_skew_refusal", input: makeSampleArb({ evm_quote_ms: 1_700_000_000_501n }), errorType: RangeError },
  { label: "zero_size_refusal", input: makeSampleArb({ size_e18: 0n }), errorType: RangeError },
  { label: "float_price_refusal", input: makeSampleArb({ core_px_e18: 25.1 }), errorType: TypeError },
]);

function isValidArbShape(q) {
  return (
    Boolean(q && typeof q === "object") &&
    typeof q.buy_px_e18 === "bigint" &&
    typeof q.sell_px_e18 === "bigint" &&
    typeof q.buy_notional_usd_e6 === "bigint" &&
    typeof q.sell_notional_usd_e6 === "bigint" &&
    typeof q.fees_usd_e6 === "bigint" &&
    typeof q.gas_usd_e6 === "bigint" &&
    typeof q.gross_pnl_usd_e6 === "bigint" &&
    typeof q.net_ev_usd_e6 === "bigint" &&
    typeof q.basis_bps === "bigint" &&
    typeof q.edge_bps === "bigint" &&
    typeof q.profitable === "boolean"
  );
}

function sameArb(a, b) {
  if (!isValidArbShape(a) || !isValidArbShape(b)) return false;
  return (
    a.buy_px_e18 === b.buy_px_e18 &&
    a.sell_px_e18 === b.sell_px_e18 &&
    a.buy_notional_usd_e6 === b.buy_notional_usd_e6 &&
    a.sell_notional_usd_e6 === b.sell_notional_usd_e6 &&
    a.fees_usd_e6 === b.fees_usd_e6 &&
    a.gas_usd_e6 === b.gas_usd_e6 &&
    a.gross_pnl_usd_e6 === b.gross_pnl_usd_e6 &&
    a.net_ev_usd_e6 === b.net_ev_usd_e6 &&
    a.basis_bps === b.basis_bps &&
    a.edge_bps === b.edge_bps &&
    a.profitable === b.profitable
  );
}

export function verifyNativeHypercoreParity(nativeFn) {
  for (const vec of PARITY_VECTORS) {
    if (!sameArb(nativeFn(vec.input), mcHypercoreEvmArbQuoteTwin(vec.input))) return false;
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

export function resetNativeHypercoreKernel() {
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

export async function loadNativeHypercoreKernel({
  env = process.env,
  importFn = null,
  specifiers = NATIVE_ADDON_SPECIFIERS,
  baseUrl = import.meta.url,
  crossCheck = false,
  force = false,
  allowArmedEnv = false,
} = {}) {
  // Pure read-only integer math only (no RPC, no signer, liveBroadcastCapable === false).
  // Unrelated armed env flags never block loading; caller-level ENV_LIVE_ARMED_KEY refusal
  // stays enforced unless allowArmedEnv is explicitly set (e.g. module-init math auto-load).
  if (!allowArmedEnv) assertDisarmed(env);
  if (registry.loaded && !force) return nativeHypercoreKernelStatus();
  resetNativeHypercoreKernel();
  registry.loaded = true;
  registry.crossCheck = crossCheck === true;

  if (env?.[NATIVE_DISABLE_SWITCH] === "1") {
    registry.reason = "NAPI_DISABLED";
    registry.detail = `disabled (${NATIVE_DISABLE_SWITCH}=1): exact JS twin decides`;
    return nativeHypercoreKernelStatus();
  }
  if (env?.[RUST_CORE_SWITCH] === "0") {
    registry.reason = "NAPI_DISABLED";
    registry.detail = `switched off (${RUST_CORE_SWITCH}=0): exact JS twin decides`;
    return nativeHypercoreKernelStatus();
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
      parityOk = verifyNativeHypercoreParity(fns[NATIVE_KERNEL_NAME]);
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
  return nativeHypercoreKernelStatus();
}

export function nativeHypercoreKernelStatus() {
  const activeEngine = registry.fn ? ACTIVE_ENGINE_NATIVE : ACTIVE_ENGINE_JS_TWIN;
  return {
    schema: NATIVE_HYPERCORE_SCHEMA,
    kernel: NATIVE_KERNEL_NAME,
    impl: registry.fn ? "native" : "js",
    engine: registry.fn ? "rust_napi" : "js_twin",
    activeEngine,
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
 * Quotes HyperCore vs HyperEVM two-leg basis net EV in USD e6 via Release Rust N-API when verified
 * & loaded, falling back bit-exactly to `mcHypercoreEvmArbQuoteTwin(input)`.
 */
export function quoteHypercoreEvmArb(input) {
  if (registry.fn) {
    let nativeOut = null;
    try {
      const raw = registry.fn(input);
      if (!isValidArbShape(raw)) throw new Error("malformed native HyperCore arb quote");
      nativeOut = raw;
      registry.stats.nativeCalls += 1;
    } catch (err) {
      if (err instanceof TypeError || err instanceof RangeError) throw err;
      registry.stats.nativeErrors += 1;
      nativeOut = null;
    }
    if (nativeOut !== null) {
      if (!registry.crossCheck) return { ...nativeOut, engine: "rust_napi" };
      registry.stats.parityChecks += 1;
      const twinOut = mcHypercoreEvmArbQuoteTwin(input);
      if (!sameArb(nativeOut, twinOut)) {
        registry.stats.parityMismatches += 1;
        return { ...twinOut, engine: "js_twin", parityMismatch: true };
      }
      return { ...nativeOut, engine: "rust_napi", parityChecked: true };
    }
  }
  registry.stats.jsCalls += 1;
  return { ...mcHypercoreEvmArbQuoteTwin(input), engine: "js_twin" };
}

// SPEED-8: best-effort fail-closed auto-load at module init regardless of unrelated/armed env flags.
// This module performs pure read-only BigInt/Rust math only (zero RPC, zero signing, deterministic
// contract & startup parity self-check enforced). The runner enforces HYPERCORE_ARB_LIVE_ARMED=0.
try {
  await loadNativeHypercoreKernel({ env: process.env, allowArmedEnv: true });
} catch {
  resetNativeHypercoreKernel();
}
