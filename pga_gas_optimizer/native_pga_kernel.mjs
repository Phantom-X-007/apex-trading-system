/**
 * APEX Wave 49 S2-A — Optional Release Rust N-API (`fleet_kernels/1`) & Exact BigInt Twin
 * for `pga_gas_optimizer` (`mc_pga_nash_tip_wei`: deterministic all-pay Tullock lottery
 * Nash tip solver matching PR #438's exact integer formula).
 *
 * Pure Lane A, zero external npm dependencies, strictly DISARMED (`PGA_LIVE_ARMED=0`).
 *
 * Math (bit-identical to `rust/apex-core/src/fleet_kernels.rs::pga_nash_tip_wei`):
 *   - k = competitor_count + 1
 *   - tip_cap = floor(gross_ev_wei * max_tip_share_bps / 10000)
 *   - if gross_ev_wei <= base_gas_cost_wei:
 *       tip_wei = 0, should_bid = false, net_ev_wei = -ceil((gas - gross) * p / 10000)
 *   - else:
 *       prize = floor((gross - gas) * p / 10000)
 *       nash = floor(prize * (k - 1) / k^2)
 *       tip = min(nash, tip_cap)
 *       den = tip + (k - 1) * nash
 *       win_value = (den == 0) ? floor(prize / k) : floor(prize * tip / den)
 *       win_prob_bps = (den == 0) ? floor(10000 / k) : floor(10000 * tip / den)
 *       net_ev_wei = win_value - tip
 *       should_bid = net_ev_wei > 0
 *       tip_wei = should_bid ? tip : 0
 *
 * Fail-closed auto-loader:
 *   - Auto-loads `../rust/apex-napi/index.mjs` at startup when `APEX_NAPI_DISABLE !== "1"` and
 *     `APEX_RUST_CORE !== "0"`, verifying `mc_pga_nash_tip_wei`, `fleet_kernels_contract`,
 *     `nativeLoaded === true`, `FLEET_KERNELS_CONTRACT`, and startup self-parity vectors.
 *   - Falls back cleanly and bit-exactly to the pure-ESM BigInt twin with explicit reason codes:
 *     `NAPI_DISABLED` | `NAPI_ABSENT` | `NAPI_LOAD_FAILED` | `NAPI_API_MISSING` |
 *     `NAPI_NATIVE_UNLOADED` | `NAPI_PARITY_MISMATCH`.
 */

import fs from "node:fs";
import { fileURLToPath } from "node:url";

import { PGA_LIVE_CAPABLE, assertDisarmed } from "./rpc_race_monitor.mjs";

export const NATIVE_PGA_SCHEMA = "apex.pga_gas_optimizer.native_pga_kernel.v1";
export const NATIVE_KERNEL_NAME = "mc_pga_nash_tip_wei";
export const NATIVE_ADDON_SPECIFIERS = Object.freeze(["../rust/apex-napi/index.mjs"]);
export const NATIVE_DISABLE_SWITCH = "APEX_NAPI_DISABLE";
export const RUST_CORE_SWITCH = "APEX_RUST_CORE";
export const ENV_LIVE_ARMED_KEY = "PGA_LIVE_ARMED";
export const LIVE_BROADCAST_CAPABLE = PGA_LIVE_CAPABLE; // strictly false
export const ACTIVE_ENGINE_NATIVE = "native_rust_napi";
export const ACTIVE_ENGINE_JS_TWIN = "js_twin";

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

const U128_MAX = (1n << 128n) - 1n;
const I128_MAX = (1n << 127n) - 1n;
const I128_MIN_MAG = 1n << 127n;
const MAX_INT_STRING_BYTES = 64;
const UTF8 = new TextEncoder();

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

function expectArgc(args, n, name) {
  if (args.length !== n) throw new TypeError(`${name} expects ${n} argument(s), got ${args.length}`);
}

const overflow = () => new RangeError("overflow: a value does not fit its integer type");
const invalid = (what) => new RangeError(what);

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

/** Pure-ESM BigInt twin of PR #438 `rust/apex-napi::mc_pga_nash_tip_wei`. */
export function mcPgaNashTipWeiTwin(...args) {
  expectArgc(args, 5, "mc_pga_nash_tip_wei");
  const gross = decodeUnsigned(args[0], "gross_ev_wei", 128);
  const gas = decodeUnsigned(args[1], "base_gas_cost_wei", 128);
  const n = decodeUnsigned(args[2], "competitor_count", 32);
  const p = decodeUnsigned(args[3], "inclusion_prob_bps", 32);
  const share = decodeUnsigned(args[4], "max_tip_share_bps", 32);
  if (gross > I128_MAX) throw invalid("gross_ev_wei must be at most 2^127 - 1");
  if (gas > I128_MAX) throw invalid("base_gas_cost_wei must be at most 2^127 - 1");
  if (n > C.FK_PGA_MAX_COMPETITORS) throw invalid("competitor_count must be at most 10000");
  if (p > BPS) throw invalid("inclusion_prob_bps must be at most 10000");
  if (share > BPS) throw invalid("max_tip_share_bps must be at most 10000");
  const tipCap = floorMd(gross, share, BPS);
  if (gross <= gas) {
    return {
      tip_wei: 0n,
      net_ev_wei: negI128(ceilMd(gas - gross, p, BPS)),
      should_bid: false,
      prize_wei: 0n,
      nash_tip_wei: 0n,
      tip_cap_wei: tipCap,
      win_prob_bps: 0n,
      capped: false,
    };
  }
  const prize = floorMd(gross - gas, p, BPS);
  const k = n + 1n;
  const nash = floorMd(prize, k - 1n, k * k);
  const tip = nash < tipCap ? nash : tipCap;
  const rivals = (k - 1n) * nash;
  if (rivals > U128_MAX) throw overflow();
  const den = tip + rivals;
  if (den > U128_MAX) throw overflow();
  let winValue;
  let winBps;
  if (den === 0n) {
    winValue = prize / k;
    winBps = BPS / k;
  } else {
    winValue = floorMd(prize, tip, den);
    winBps = floorMd(BPS, tip, den);
  }
  const net = posI128(winValue) - posI128(tip);
  const shouldBid = net > 0n;
  return {
    tip_wei: shouldBid ? tip : 0n,
    net_ev_wei: net,
    should_bid: shouldBid,
    prize_wei: prize,
    nash_tip_wei: nash,
    tip_cap_wei: tipCap,
    win_prob_bps: winBps,
    capped: tip < nash,
  };
}

export const PARITY_VECTORS = Object.freeze([
  { label: "pga_golden_k4", args: [E18, E18 / 100n, 3n, 10_000n, 9_000n] },
  { label: "pga_no_rivals_zero_tip", args: [1_000_000n, 100_000n, 0n, 5_000n, 5_000n] },
  { label: "pga_cap_binds", args: [1_000_000_000n, 0n, 1n, 10_000n, 100n] },
  { label: "pga_negative_ev_fail_closed", args: [100n, 1_001n, 5n, 5_000n, 9_000n] },
  { label: "pga_i128_max_10000_rivals", args: [I128_MAX, 0n, 10_000n, 10_000n, 10_000n] },
  { label: "pga_string_args", args: ["1000000000000000000", "0", "1", "7500", "5000"] },
]);

function isValidPgaShape(r) {
  return (
    Boolean(r && typeof r === "object") &&
    typeof r.tip_wei === "bigint" &&
    typeof r.net_ev_wei === "bigint" &&
    typeof r.should_bid === "boolean" &&
    typeof r.prize_wei === "bigint" &&
    typeof r.nash_tip_wei === "bigint" &&
    typeof r.tip_cap_wei === "bigint" &&
    typeof r.win_prob_bps === "bigint" &&
    typeof r.capped === "boolean"
  );
}

function samePga(a, b) {
  if (!isValidPgaShape(a) || !isValidPgaShape(b)) return false;
  return (
    a.tip_wei === b.tip_wei &&
    a.net_ev_wei === b.net_ev_wei &&
    a.should_bid === b.should_bid &&
    a.prize_wei === b.prize_wei &&
    a.nash_tip_wei === b.nash_tip_wei &&
    a.tip_cap_wei === b.tip_cap_wei &&
    a.win_prob_bps === b.win_prob_bps &&
    a.capped === b.capped
  );
}

export function verifyNativePgaParity(nativeFn) {
  for (const vec of PARITY_VECTORS) {
    if (!samePga(nativeFn(...vec.args), mcPgaNashTipWeiTwin(...vec.args))) return false;
  }
  let threwRange = false;
  try {
    nativeFn(E18, 0n, 1n, 10_001n, 5_000n);
  } catch (err) {
    threwRange = err instanceof RangeError;
  }
  let threwOverflow = false;
  try {
    nativeFn(I128_MAX + 1n, 0n, 1n, 10_000n, 5_000n);
  } catch (err) {
    threwOverflow = err instanceof RangeError;
  }
  let threwFloat = false;
  try {
    nativeFn(1e18, 0n, 1n, 10_000n, 5_000n);
  } catch (err) {
    threwFloat = err instanceof TypeError;
  }
  return threwRange && threwOverflow && threwFloat;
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

export function resetNativePgaKernel() {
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

export async function loadNativePgaKernel({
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
  if (registry.loaded && !force) return nativePgaKernelStatus();
  resetNativePgaKernel();
  registry.loaded = true;
  registry.crossCheck = crossCheck === true;

  if (env?.[NATIVE_DISABLE_SWITCH] === "1") {
    registry.reason = "NAPI_DISABLED";
    registry.detail = `disabled (${NATIVE_DISABLE_SWITCH}=1): exact JS twin decides`;
    return nativePgaKernelStatus();
  }
  if (env?.[RUST_CORE_SWITCH] === "0") {
    registry.reason = "NAPI_DISABLED";
    registry.detail = `switched off (${RUST_CORE_SWITCH}=0): exact JS twin decides`;
    return nativePgaKernelStatus();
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
      parityOk = verifyNativePgaParity(fns[NATIVE_KERNEL_NAME]);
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
  return nativePgaKernelStatus();
}

export function nativePgaKernelStatus() {
  const activeEngine = registry.fn ? ACTIVE_ENGINE_NATIVE : ACTIVE_ENGINE_JS_TWIN;
  return {
    schema: NATIVE_PGA_SCHEMA,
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
 * Deterministic all-pay Tullock lottery Nash tip solver matching PR #438's exact integer formula.
 * Uses Release Rust N-API when verified & loaded; falls back bit-exactly to `mcPgaNashTipWeiTwin`.
 */
export function solvePgaNashTipWei(
  grossEvWei,
  baseGasCostWei,
  competitorCount,
  inclusionProbBps,
  maxTipShareBps,
) {
  const args = [grossEvWei, baseGasCostWei, competitorCount, inclusionProbBps, maxTipShareBps];
  if (registry.fn) {
    let nativeOut = null;
    try {
      const raw = registry.fn(...args);
      if (!isValidPgaShape(raw)) throw new Error("malformed native PGA quote");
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
      const twinOut = mcPgaNashTipWeiTwin(...args);
      if (!samePga(nativeOut, twinOut)) {
        registry.stats.parityMismatches += 1;
        return { ...twinOut, engine: "js_twin", parityMismatch: true };
      }
      return { ...nativeOut, engine: "rust_napi", parityChecked: true };
    }
  }
  registry.stats.jsCalls += 1;
  return { ...mcPgaNashTipWeiTwin(...args), engine: "js_twin" };
}

// SPEED-8: best-effort fail-closed auto-load at module init regardless of unrelated/armed env flags.
// This module performs pure read-only BigInt/Rust math only (zero RPC, zero signing, deterministic
// contract & startup parity self-check enforced). The runner enforces PGA_LIVE_ARMED=0.
try {
  await loadNativePgaKernel({ env: process.env, allowArmedEnv: true });
} catch {
  resetNativePgaKernel();
}
