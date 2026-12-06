/**
 * APEX Wave 49 S2-A — Optional Release Rust N-API (`fleet_kernels/1`) & Exact BigInt Twin
 * for `evm_hidden_edges_bot` (`mc_pga_nash_tip_wei`: Firepit / Morpho PreLiq / Euler EVC
 * optimal Tullock-Nash gas tip & EV gate).
 *
 * Zero external npm dependencies; pure integer math that never signs or broadcasts (`LIVE_BROADCAST_CAPABLE = false`).
 *
 * Fail-closed auto-loader:
 *   - Auto-loads `../rust/apex-napi/index.mjs` at startup when `APEX_NAPI_DISABLE !== "1"` and
 *     `APEX_RUST_CORE !== "0"`, verifying `mc_pga_nash_tip_wei`, `fleet_kernels_contract`,
 *     `nativeLoaded === true`, `FLEET_KERNELS_CONTRACT`, and startup self-parity vectors.
 *   - Falls back cleanly and bit-exactly to the pure-ESM BigInt twin with explicit reason codes:
 *     `NAPI_DISABLED` | `NAPI_ABSENT` | `NAPI_LOAD_FAILED` | `NAPI_API_MISSING` |
 *     `NAPI_NATIVE_UNLOADED` | `NAPI_PARITY_MISMATCH` | `NAPI_RUNTIME_DEMOTED`.
 *
 * W67 SPEED-8 — armed bots keep the verified native kernel:
 *   - The loader no longer refuses `HIDDEN_EDGES_LIVE_ARMED=1` and the import-time auto-load runs armed or disarmed, so an
 *     armed bot is no longer pushed onto the slower JS twin. The kernel is pure integer math: it signs nothing and sends
 *     nothing (`LIVE_BROADCAST_CAPABLE` stays false); arming itself is still decided by the runner's live preflight.
 *   - The armed flag is parsed strictly ("0" / "1" / unset); any other value is refused (`FLAG_MALFORMED`).
 *   - Native is used only after the contract string and the startup vector check (5 golden vectors plus the
 *     RangeError / TypeError refusal probes) match the twin bit for bit; otherwise the twin decides.
 *   - At run time a native result that disagrees with the twin under crossCheck, or 3 non-validation native errors,
 *     demote the process to the twin for good (`NAPI_RUNTIME_DEMOTED`).
 *   - `activeEngine` ("rust_napi" | "js_twin"), `armed` and the startup check timing are reported in the status.
 */

import fs from "node:fs";
import { fileURLToPath } from "node:url";

import { BROADCAST_CAPABLE, assertDryRunOnly, parseArmedFlag } from "./rpc_and_safety.mjs";

export const NATIVE_PGA_SCHEMA = "apex.evm_hidden_edges_bot.native_pga_kernel.v1";
export const NATIVE_KERNEL_NAME = "mc_pga_nash_tip_wei";
export const NATIVE_ADDON_SPECIFIERS = Object.freeze(["../rust/apex-napi/index.mjs"]);
export const NATIVE_DISABLE_SWITCH = "APEX_NAPI_DISABLE";
export const RUST_CORE_SWITCH = "APEX_RUST_CORE";
export const ENV_LIVE_ARMED_KEY = "HIDDEN_EDGES_LIVE_ARMED";
export const LIVE_BROADCAST_CAPABLE = BROADCAST_CAPABLE; // strictly false
export const ARMED_NATIVE_ALLOWED = true; // W67 SPEED-8
export const NATIVE_ERROR_DEMOTE_THRESHOLD = 3;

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

const SUPPORTED_PROTOCOLS = Object.freeze(new Set(["firepit", "morpho_preliq", "morpho", "euler_evc", "euler"]));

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
  { label: "hidden_edge_firepit_k4", args: [E18, E18 / 100n, 3n, 10_000n, 9_000n] },
  { label: "hidden_edge_morpho_no_rivals", args: [1_000_000n, 100_000n, 0n, 5_000n, 5_000n] },
  { label: "hidden_edge_euler_capped", args: [1_000_000_000n, 0n, 1n, 10_000n, 100n] },
  { label: "hidden_edge_neg_ev", args: [100n, 1_001n, 5n, 5_000n, 9_000n] },
  { label: "hidden_edge_string_args", args: ["1000000000000000000", "0", "1", "7500", "5000"] },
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
  let threwType = false;
  try {
    nativeFn(1e18, 0n, 1n, 10_000n, 5_000n);
  } catch (err) {
    threwType = err instanceof TypeError;
  }
  return threwRange && threwType;
}

const freshStats = () => ({ nativeCalls: 0, jsCalls: 0, nativeErrors: 0, parityChecks: 0, parityMismatches: 0, lastEngine: null });
const freshStartupCheck = () => ({ ran: false, vectors: PARITY_VECTORS.length, refusalProbes: 2, passed: false, durationNs: null });

const registry = {
  loaded: false,
  armed: false,
  crossCheck: false,
  fn: null,
  addon: null,
  reason: "NAPI_NATIVE_UNLOADED",
  detail: "native addon not probed yet",
  contractMatched: false,
  startupParityVerified: false,
  demoted: false,
  startupCheck: freshStartupCheck(),
  stats: freshStats(),
};

export function resetNativePgaKernel() {
  registry.loaded = false;
  registry.armed = false;
  registry.crossCheck = false;
  registry.fn = null;
  registry.addon = null;
  registry.reason = "NAPI_NATIVE_UNLOADED";
  registry.detail = "native addon not loaded (exact JS twin decides)";
  registry.contractMatched = false;
  registry.startupParityVerified = false;
  registry.demoted = false;
  registry.startupCheck = freshStartupCheck();
  registry.stats = freshStats();
}

function demoteToTwin(detail) {
  registry.fn = null;
  registry.demoted = true;
  registry.reason = "NAPI_RUNTIME_DEMOTED";
  registry.detail = `${detail}: exact JS twin decides for the rest of this process`;
}

export async function loadNativePgaKernel({
  env = process.env,
  importFn = null,
  specifiers = NATIVE_ADDON_SPECIFIERS,
  baseUrl = import.meta.url,
  crossCheck = false,
  force = false,
} = {}) {
  // SPEED-8: armed or disarmed both load the verified kernel; only a malformed flag is refused (FLAG_MALFORMED).
  const armed = parseArmedFlag(env?.[ENV_LIVE_ARMED_KEY]);
  if (registry.loaded && !force) return nativePgaKernelStatus();
  resetNativePgaKernel();
  registry.loaded = true;
  registry.armed = armed;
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
    const t0 = process.hrtime.bigint();
    try {
      parityOk = verifyNativePgaParity(fns[NATIVE_KERNEL_NAME]);
    } catch {
      parityOk = false;
    }
    registry.startupCheck = { ...registry.startupCheck, ran: true, passed: parityOk, durationNs: process.hrtime.bigint() - t0 };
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
  return {
    schema: NATIVE_PGA_SCHEMA,
    kernel: NATIVE_KERNEL_NAME,
    impl: registry.fn ? "native" : "js",
    engine: registry.fn ? "rust_napi" : "js_twin",
    activeEngine: registry.fn ? "rust_napi" : "js_twin",
    nativeLoaded: registry.fn !== null,
    loaded: registry.loaded,
    armed: registry.armed,
    armedNativeAllowed: ARMED_NATIVE_ALLOWED,
    addon: registry.addon,
    reason: registry.reason,
    loadReason: registry.reason ?? "loaded",
    detail: registry.detail,
    contract: FLEET_KERNELS_CONTRACT,
    contractMatched: registry.contractMatched,
    startupParityVerified: registry.startupParityVerified,
    startupCheck: { ...registry.startupCheck },
    demoted: registry.demoted,
    crossCheck: registry.crossCheck,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    stats: { ...registry.stats },
  };
}

export function solveHiddenEdgePgaTipWei(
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
      if (registry.stats.nativeErrors >= NATIVE_ERROR_DEMOTE_THRESHOLD) demoteToTwin(`${registry.stats.nativeErrors} native kernel errors`);
    }
    if (nativeOut !== null) {
      if (!registry.crossCheck) {
        registry.stats.lastEngine = "rust_napi";
        return { ...nativeOut, engine: "rust_napi" };
      }
      registry.stats.parityChecks += 1;
      const twinOut = mcPgaNashTipWeiTwin(...args);
      if (!samePga(nativeOut, twinOut)) {
        registry.stats.parityMismatches += 1;
        demoteToTwin("native result differed from the exact twin at run time");
        registry.stats.lastEngine = "js_twin";
        return { ...twinOut, engine: "js_twin", parityMismatch: true };
      }
      registry.stats.lastEngine = "rust_napi";
      return { ...nativeOut, engine: "rust_napi", parityChecked: true };
    }
  }
  registry.stats.jsCalls += 1;
  registry.stats.lastEngine = "js_twin";
  return { ...mcPgaNashTipWeiTwin(...args), engine: "js_twin" };
}

/**
 * Optimal gas tip & EV gate for Firepit / Morpho PreLiq / Euler EVC hidden-edge opportunities.
 * Enforces `HIDDEN_EDGES_LIVE_ARMED=0` and fails closed if net EV <= minNetEvWei or `!should_bid`.
 */
export function evaluateHiddenEdgePgaGate({
  protocol = "morpho_preliq",
  grossEvWei,
  baseGasCostWei,
  competitorCount = 3n,
  inclusionProbBps = 10_000n,
  maxTipShareBps = 5_000n,
  minNetEvWei = 1n,
  env = process.env,
} = {}) {
  assertDryRunOnly(env);
  const proto = String(protocol || "").trim().toLowerCase();
  if (!SUPPORTED_PROTOCOLS.has(proto)) {
    throw new RangeError(`unsupported hidden-edge protocol: ${proto}`);
  }
  const minNet = decodeUnsigned(minNetEvWei, "minNetEvWei", 128);
  const quote = solveHiddenEdgePgaTipWei(
    grossEvWei,
    baseGasCostWei,
    competitorCount,
    inclusionProbBps,
    maxTipShareBps,
  );
  const accepted = quote.should_bid === true && quote.net_ev_wei >= minNet;
  return {
    schema: NATIVE_PGA_SCHEMA,
    protocol: proto,
    accepted,
    failClosed: !accepted,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    recommendedTipWei: accepted ? quote.tip_wei : 0n,
    quote,
  };
}

// Best-effort fail-closed auto-load at module init, armed or disarmed (SPEED-8). A malformed armed flag leaves the twin.
try {
  await loadNativePgaKernel({ env: process.env });
} catch {
  resetNativePgaKernel();
}
