/**
 * APEX — Meme Shield instant bitmask with optional Rust N-API acceleration (Pure Lane A, `meme_jito_bot/`).
 *
 * `evalMemeShieldBitmask` is the exact JS twin of `eval_meme_shield_bitmask` (rust/apex-core/src/speed_stack.rs, and its
 * Python twin `apex/core_bridge.py::fast_meme_shield_eval`): ten hard checks folded into one integer mask, every failing
 * check listed, `passed` exactly when the mask is 0. Fails closed and never throws: a flag that is not a boolean or an
 * amount that is not an exact integer of its range returns `FAIL_INVALID_INPUT` alone; a share above 100 % sets it
 * alongside the ordinary bits.
 *
 * Optional native path: `rust/apex-napi/index.mjs` exporting `eval_meme_shield_bitmask(...)` and `speed_stack_contract()`.
 * Native is used only when its contract text equals the one built here; a native throw or malformed answer falls back to
 * the twin, and `crossCheck` serves the twin on any disagreement. `APEX_RUST_CORE=0` forces the twin. This file holds no
 * dependency on `sol_jito_bot/` so the meme bot stays self-contained.
 */

import fs from "node:fs";
import { fileURLToPath } from "node:url";

import { assertDisarmed } from "./meme_rpc_jito.mjs";

export const NATIVE_SHIELD_SCHEMA = "apex.meme_jito.native_shield_kernel.v1";
export const NATIVE_SHIELD_KERNEL = "eval_meme_shield_bitmask";
export const NATIVE_ADDON_SPECIFIERS = Object.freeze(["../rust/apex-napi/index.mjs"]);
export const NATIVE_DISABLE_SWITCH = "APEX_NAPI_DISABLE";
export const RUST_CORE_SWITCH = "APEX_RUST_CORE";

export const MAX_TOP10_BPS = 3_000n;
export const MAX_DEV_HOLD_BPS = 2_000n;
export const MAX_BUNDLER_BPS = 1_000n;
export const MIN_LIQUIDITY_USD_CENTS = 100_000n;
export const MAX_TAX_BPS = 500n;
export const BPS_DENOM = 10_000n;
const U32_MAX = (1n << 32n) - 1n;
const U64_MAX = (1n << 64n) - 1n;
const I128_MIN = -(1n << 127n);

export const FAIL = Object.freeze({
  MINT_AUTHORITY_LIVE: 1n << 0n,
  FREEZE_AUTHORITY_LIVE: 1n << 1n,
  LP_UNSECURED: 1n << 2n,
  TOP10_CONCENTRATION: 1n << 3n,
  DEV_HOLD: 1n << 4n,
  BUNDLER_SHARE: 1n << 5n,
  LIQUIDITY_LOW: 1n << 6n,
  TAX_HIGH: 1n << 7n,
  HONEYPOT: 1n << 8n,
  WASH: 1n << 9n,
  INVALID_INPUT: 1n << 31n,
});

/** speed_stack.rs `contract()` text (identical to `sol_jito_bot/native_speed_kernels.mjs::speedStackContract`). */
export function speedStackContract() {
  const fields = [
    ["MAX_TOP10_BPS", MAX_TOP10_BPS],
    ["MAX_DEV_HOLD_BPS", MAX_DEV_HOLD_BPS],
    ["MAX_BUNDLER_BPS", MAX_BUNDLER_BPS],
    ["MIN_LIQUIDITY_USD_CENTS", MIN_LIQUIDITY_USD_CENTS],
    ["MAX_TAX_BPS", MAX_TAX_BPS],
    ["BPS_DENOM", BPS_DENOM],
    ["FAIL_MINT_AUTHORITY_LIVE", FAIL.MINT_AUTHORITY_LIVE],
    ["FAIL_FREEZE_AUTHORITY_LIVE", FAIL.FREEZE_AUTHORITY_LIVE],
    ["FAIL_LP_UNSECURED", FAIL.LP_UNSECURED],
    ["FAIL_TOP10_CONCENTRATION", FAIL.TOP10_CONCENTRATION],
    ["FAIL_DEV_HOLD", FAIL.DEV_HOLD],
    ["FAIL_BUNDLER_SHARE", FAIL.BUNDLER_SHARE],
    ["FAIL_LIQUIDITY_LOW", FAIL.LIQUIDITY_LOW],
    ["FAIL_TAX_HIGH", FAIL.TAX_HIGH],
    ["FAIL_HONEYPOT", FAIL.HONEYPOT],
    ["FAIL_WASH", FAIL.WASH],
    ["FAIL_INVALID_INPUT", FAIL.INVALID_INPUT],
    ["JITO_EV_INVALID", I128_MIN],
    ["MAX_SIG_FIGS", 36n],
    ["MAX_PRICE_DECIMALS", 8n],
  ];
  return `speed_stack/2${fields.map(([k, v]) => `;${k}=${v}`).join("")}`;
}

/** Names of the bits set in `mask`, lowest bit first. */
export function shieldFailFlags(mask) {
  const m = BigInt(mask);
  return Object.entries(FAIL)
    .filter(([, bit]) => (m & bit) !== 0n)
    .map(([name]) => name);
}

const asInt = (value, hi) => {
  let v;
  if (typeof value === "bigint") v = value;
  else if (typeof value === "number" && Number.isSafeInteger(value)) v = BigInt(value);
  else return null;
  return v >= 0n && v <= hi ? v : null;
};

function twin(mint, freeze, lp, top10, dev, bundler, liquidity, tax, honeypot, wash) {
  const maxShare = [top10, dev, bundler, tax].reduce((a, b) => (a > b ? a : b), 0n);
  const mask =
    (mint ? 0n : FAIL.MINT_AUTHORITY_LIVE) |
    (freeze ? 0n : FAIL.FREEZE_AUTHORITY_LIVE) |
    (lp ? 0n : FAIL.LP_UNSECURED) |
    (top10 > MAX_TOP10_BPS ? FAIL.TOP10_CONCENTRATION : 0n) |
    (dev > MAX_DEV_HOLD_BPS ? FAIL.DEV_HOLD : 0n) |
    (bundler > MAX_BUNDLER_BPS ? FAIL.BUNDLER_SHARE : 0n) |
    (liquidity < MIN_LIQUIDITY_USD_CENTS ? FAIL.LIQUIDITY_LOW : 0n) |
    (tax > MAX_TAX_BPS ? FAIL.TAX_HIGH : 0n) |
    (honeypot ? FAIL.HONEYPOT : 0n) |
    (wash ? FAIL.WASH : 0n) |
    (maxShare > BPS_DENOM ? FAIL.INVALID_INPUT : 0n);
  return mask;
}

const registry = {
  loaded: false,
  crossCheck: false,
  fn: null,
  addon: null,
  reason: "native addon not loaded (exact JS twin decides)",
  stats: { nativeCalls: 0, jsCalls: 0, nativeErrors: 0, parityChecks: 0, parityMismatches: 0 },
};

export function resetNativeShieldKernel() {
  registry.loaded = false;
  registry.crossCheck = false;
  registry.fn = null;
  registry.addon = null;
  registry.reason = "native addon not loaded (exact JS twin decides)";
  registry.stats = { nativeCalls: 0, jsCalls: 0, nativeErrors: 0, parityChecks: 0, parityMismatches: 0 };
}

/** Tries the optional native addon once; never throws for a missing / broken / stale build (the twin keeps deciding). */
export async function loadNativeShieldKernel({
  env = process.env,
  importFn = null,
  specifiers = NATIVE_ADDON_SPECIFIERS,
  baseUrl = import.meta.url,
  crossCheck = false,
  force = false,
} = {}) {
  assertDisarmed(env);
  if (registry.loaded && !force) return nativeShieldStatus();
  resetNativeShieldKernel();
  registry.loaded = true;
  registry.crossCheck = crossCheck === true;
  if (env?.[NATIVE_DISABLE_SWITCH] === "1") {
    registry.reason = `disabled (${NATIVE_DISABLE_SWITCH}=1): exact JS twin decides`;
    return nativeShieldStatus();
  }
  if (env?.[RUST_CORE_SWITCH] === "0") {
    registry.reason = `switched off (${RUST_CORE_SWITCH}=0): exact JS twin decides`;
    return nativeShieldStatus();
  }
  const load = typeof importFn === "function" ? importFn : (href) => import(href);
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
        registry.reason = "native addon not built (rust/apex-napi absent): exact JS twin decides";
        continue;
      }
    }
    let mod;
    try {
      mod = await load(url.href);
    } catch {
      registry.reason = "native addon failed to load: exact JS twin decides";
      continue;
    }
    registry.addon = spec;
    if (typeof importFn !== "function" ? mod?.nativeLoaded !== true : "nativeLoaded" in (mod ?? {}) && mod.nativeLoaded !== true) {
      registry.reason = `native addon not built (${String(mod?.loadReason ?? "unloaded")}): exact JS twin decides`;
      break;
    }
    let contract = null;
    try {
      contract = typeof mod?.speed_stack_contract === "function" ? String(mod.speed_stack_contract()) : null;
    } catch {
      contract = null;
    }
    if (contract === speedStackContract() && typeof mod[NATIVE_SHIELD_KERNEL] === "function") {
      registry.fn = mod[NATIVE_SHIELD_KERNEL];
      registry.reason = "native addon contract verified";
    } else {
      registry.reason = "native addon contract mismatch (stale build): exact JS twin decides";
    }
    break;
  }
  return nativeShieldStatus();
}

export function nativeShieldStatus() {
  return {
    schema: NATIVE_SHIELD_SCHEMA,
    kernel: NATIVE_SHIELD_KERNEL,
    impl: registry.fn ? "native" : "js",
    nativeLoaded: registry.fn !== null,
    loaded: registry.loaded,
    addon: registry.addon,
    reason: registry.reason,
    crossCheck: registry.crossCheck,
    contract: speedStackContract(),
    stats: { ...registry.stats },
  };
}

function result(mask, impl, extra = {}) {
  return {
    passed: mask === 0n,
    mask: Number(mask),
    maskBig: mask,
    flags: shieldFailFlags(mask),
    impl,
    ...extra,
  };
}

/**
 * The instant Meme Shield gate. `liquidityUsdCents` is whole US cents of real liquidity; shares and tax are basis points of
 * supply. Every field is required: a missing value is a wrong type, which fails closed with `FAIL_INVALID_INPUT` alone.
 */
export function evalMemeShieldBitmask({
  mintAuthRevoked,
  freezeAuthRevoked,
  lpBurnedOrLocked,
  top10Bps,
  devHoldBps,
  bundlerBps,
  liquidityUsdCents,
  taxBps,
  honeypot,
  wash,
} = {}) {
  const flags = [mintAuthRevoked, freezeAuthRevoked, lpBurnedOrLocked, honeypot, wash];
  const amounts = [
    asInt(top10Bps, U32_MAX),
    asInt(devHoldBps, U32_MAX),
    asInt(bundlerBps, U32_MAX),
    asInt(liquidityUsdCents, U64_MAX),
    asInt(taxBps, U32_MAX),
  ];
  if (flags.some((f) => typeof f !== "boolean") || amounts.some((a) => a === null)) {
    registry.stats.jsCalls += 1;
    return result(FAIL.INVALID_INPUT, "js", { invalidInput: true });
  }
  const [top10, dev, bundler, liquidity, tax] = amounts;
  const args = [mintAuthRevoked, freezeAuthRevoked, lpBurnedOrLocked, top10, dev, bundler, liquidity, tax, honeypot, wash];
  if (registry.fn) {
    let nativeMask = null;
    try {
      const out = registry.fn(...args);
      let passed;
      let rawMask;
      if (Array.isArray(out) && out.length === 2) {
        [passed, rawMask] = out;
      } else if (out !== null && typeof out === "object" && "passed" in out && "fail_bitmask" in out) {
        passed = out.passed;
        rawMask = out.fail_bitmask;
      } else {
        throw new TypeError("malformed");
      }
      if (typeof passed !== "boolean") throw new TypeError("malformed");
      const m = typeof rawMask === "bigint" ? rawMask : Number.isSafeInteger(rawMask) ? BigInt(rawMask) : null;
      if (m === null || m < 0n || m > U32_MAX || passed !== (m === 0n)) throw new TypeError("malformed");
      nativeMask = m;
      registry.stats.nativeCalls += 1;
    } catch {
      registry.stats.nativeErrors += 1;
      nativeMask = null;
    }
    if (nativeMask !== null) {
      if (!registry.crossCheck) return result(nativeMask, "native");
      registry.stats.parityChecks += 1;
      const jsMask = twin(...args);
      if (jsMask !== nativeMask) {
        registry.stats.parityMismatches += 1;
        return result(jsMask, "js", { parityMismatch: true });
      }
      return result(nativeMask, "native", { parityChecked: true });
    }
  }
  registry.stats.jsCalls += 1;
  return result(twin(...args), "js");
}

// Best-effort fail-closed auto-load of `rust/apex-napi/index.mjs` at module init.
// Only attempts when disarmed (`MEME_JITO_LIVE_ARMED` unset or "0") so CLI armed checks exit cleanly.
if (!process.env.MEME_JITO_LIVE_ARMED || process.env.MEME_JITO_LIVE_ARMED === "0") {
  try {
    await loadNativeShieldKernel({ env: process.env });
  } catch {
    resetNativeShieldKernel();
  }
}
