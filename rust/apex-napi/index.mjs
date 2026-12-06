/**
 * Zero-dependency ESM loader for `rust/apex-napi` (Node-API v8 native addon).
 *
 * Exposes all 17 `apex-core` Rust hot-path kernels (13 AMM/speed-stack + 3 fleet kernels + the Stage 1 Atom OEV bid / Felix
 * batch kernel) to Node.js with exact BigInt/string inputs & outputs (JS `number` floats are unconditionally refused at the
 * native boundary).
 *
 * Fail-closed guarantee:
 *   - If the compiled native binary is absent, disabled (`APEX_NAPI_DISABLE=1`), fails to
 *     load, misses any of the 16 core kernel exports, or fails any of the 4 core contract checks
 *     (`EXPECTED_CONTRACTS`), `nativeLoaded` is `false` (never crashes on import, safe for CI
 *     without prebuilt binaries).
 *   - When `nativeLoaded === false`:
 *       * `eval_meme_shield_bitmask` returns `{ passed: false, fail_bitmask: FAIL_INVALID_INPUT }`.
 *       * `eval_jito_ev_lamports` returns `{ passed: false, net_lamports: JITO_EV_INVALID }`.
 *       * All 14 core quote/pricing/borrow/fleet kernels throw `ApexNapiUnavailableError`.
 *   - The Stage 1 group (`STAGE_KERNELS`, contract `EXPECTED_STAGE_CONTRACTS`, Wave 60 PR-B6) is verified on its own:
 *     `stageLoaded` is `true` only when the core group loaded AND the binary exports the stage kernel with a matching
 *     `stage_kernels_contract()`. Otherwise the stage kernel throws `ApexNapiUnavailableError` and the 16 core kernels are
 *     unaffected (an older binary keeps serving them). `KERNELS` / `EXPECTED_CONTRACTS` stay the 16 core kernels / 4 core
 *     contracts; `ALL_KERNELS` lists all 17.
 *   - Exact JS BigInt twins of the 3 fleet kernels and the stage kernel live in `./fleet_twins.mjs` (pure, no native
 *     code) for callers that want a bit-identical fallback instead of the fail-closed throw.
 *
 *   - The Wave 67-Max group (`W67MAX_KERNELS`, contract `EXPECTED_W67MAX_CONTRACTS`, Wave 68 Track 5) is verified on its
 *     own exactly like the Stage group: `w67maxLoaded` is `true` only when the core group loaded AND the binary exports the
 *     3 kernels with a matching `w67max_kernels_contract()`. Those kernels use a JSON ABI: the wrapper takes a plain object
 *     (BigInt / safe-integer / decimal-string integers), sends one JSON string with every BigInt as a base-10 string, and
 *     returns the parsed reply with every integer string turned back into a BigInt. `KERNELS` / `ALL_KERNELS` are unchanged.
 *
 * Build locally:
 *   cargo build --release --manifest-path rust/apex-napi/Cargo.toml
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  FLEET_KERNELS,
  FLEET_KERNELS_CONSTS,
  FLEET_KERNELS_CONTRACT_VERSION,
  STAGE_KERNELS_CONSTS,
  STAGE_KERNELS_CONTRACT_VERSION,
  STAGE_NAPI_KERNELS,
} from "./fleet_twins.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));

export const FAIL_MINT_AUTHORITY_LIVE = 1n << 0n;
export const FAIL_FREEZE_AUTHORITY_LIVE = 1n << 1n;
export const FAIL_LP_UNSECURED = 1n << 2n;
export const FAIL_TOP10_CONCENTRATION = 1n << 3n;
export const FAIL_DEV_HOLD = 1n << 4n;
export const FAIL_BUNDLER_SHARE = 1n << 5n;
export const FAIL_LIQUIDITY_LOW = 1n << 6n;
export const FAIL_TAX_HIGH = 1n << 7n;
export const FAIL_HONEYPOT = 1n << 8n;
export const FAIL_WASH = 1n << 9n;
export const FAIL_INVALID_INPUT = 1n << 31n;
export const JITO_EV_INVALID = -(1n << 127n);

const SPEED_STACK_CONSTS = [
  ["MAX_TOP10_BPS", 3_000n],
  ["MAX_DEV_HOLD_BPS", 2_000n],
  ["MAX_BUNDLER_BPS", 1_000n],
  ["MIN_LIQUIDITY_USD_CENTS", 100_000n],
  ["MAX_TAX_BPS", 500n],
  ["BPS_DENOM", 10_000n],
  ["FAIL_MINT_AUTHORITY_LIVE", FAIL_MINT_AUTHORITY_LIVE],
  ["FAIL_FREEZE_AUTHORITY_LIVE", FAIL_FREEZE_AUTHORITY_LIVE],
  ["FAIL_LP_UNSECURED", FAIL_LP_UNSECURED],
  ["FAIL_TOP10_CONCENTRATION", FAIL_TOP10_CONCENTRATION],
  ["FAIL_DEV_HOLD", FAIL_DEV_HOLD],
  ["FAIL_BUNDLER_SHARE", FAIL_BUNDLER_SHARE],
  ["FAIL_LIQUIDITY_LOW", FAIL_LIQUIDITY_LOW],
  ["FAIL_TAX_HIGH", FAIL_TAX_HIGH],
  ["FAIL_HONEYPOT", FAIL_HONEYPOT],
  ["FAIL_WASH", FAIL_WASH],
  ["FAIL_INVALID_INPUT", FAIL_INVALID_INPUT],
  ["JITO_EV_INVALID", JITO_EV_INVALID],
  ["MAX_SIG_FIGS", 36n],
  ["MAX_PRICE_DECIMALS", 8n],
];

const SOLANA_AMM_CONSTS = [
  ["Q64_SHIFT", 64n],
  ["MIN_SQRT_PRICE_X64", 4_295_048_016n],
  ["MAX_SQRT_PRICE_X64", 79_226_673_521_066_979_257_578_248_091n],
  ["CLMM_FEE_DENOM", 1_000_000n],
  ["DLMM_FEE_PRECISION", 1_000_000_000n],
  ["DLMM_MAX_FEE_RATE", 100_000_000n],
  ["DLMM_BASIS_POINT_MAX", 10_000n],
  ["DLMM_VARIABLE_FEE_SCALE", 100_000_000_000n],
  ["TRANSFER_FEE_BPS_DENOM", 10_000n],
  ["FLASH_REFERRAL_BPS_DENOM", 10_000n],
  ["MAX_TICKS", 1_024n],
  ["MAX_BINS", 1_024n],
  ["MIN_HOPS", 2n],
  ["MAX_HOPS", 4n],
  ["GOLDEN_NUM", 618_033_988_749n],
  ["GOLDEN_DEN", 1_000_000_000_000n],
  ["SEARCH_BRUTE_WIDTH", 4n],
  ["CLOSED_FORM_Q", 32n],
];

const MULTICHAIN_AMM_CONSTS = [
  ["MC_Q64_SHIFT", 64n],
  ["MC_Q96_SHIFT", 96n],
  ["MC_MIN_SQRT_PRICE_X96", 4_295_128_739n],
  ["MC_MAX_SQRT_PRICE_X96", 170_141_183_460_469_231_731_687_303_715_884_105_727n],
  ["MC_FEE_PPM_DENOM", 1_000_000n],
  ["MC_MIN_COINS", 2n],
  ["MC_MAX_COINS", 4n],
  ["MC_CURVE_A_PRECISION", 100n],
  ["MC_CURVE_MAX_A_PRECISE", 100_000_000n],
  ["MC_CURVE_MAX_ITERATIONS", 255n],
  ["MC_CURVE_MAX_OFFPEG_MULTIPLIER_PPM", 100_000_000n],
  ["MC_WOOFI_SCALE", 1_000_000_000_000_000_000n],
  ["MC_WOOFI_FEE_RATE_DENOM", 100_000n],
  ["MC_MAX_TICKS", 1_024n],
  ["MC_MAX_LEVELS", 1_024n],
  ["MC_MIN_HOPS", 2n],
  ["MC_MAX_HOPS", 4n],
  ["MC_GOLDEN_NUM", 618_033_988_749n],
  ["MC_GOLDEN_DEN", 1_000_000_000_000n],
  ["MC_SEARCH_BRUTE_WIDTH", 4n],
];

function buildContract(prefix, entries) {
  return prefix + entries.map(([k, v]) => `;${k}=${v.toString()}`).join("");
}

export const EXPECTED_CONTRACTS = Object.freeze({
  speed_stack: buildContract("speed_stack/2", SPEED_STACK_CONSTS),
  solana_amm: buildContract("solana_amm/1", SOLANA_AMM_CONSTS),
  multichain_amm: buildContract("multichain_amm/2", MULTICHAIN_AMM_CONSTS),
  fleet_kernels: buildContract(`fleet_kernels/${FLEET_KERNELS_CONTRACT_VERSION}`, FLEET_KERNELS_CONSTS),
});

/** The Stage 1 group's own contract, checked separately so a stale binary never disables the 16 core kernels. */
export const EXPECTED_STAGE_CONTRACTS = Object.freeze({
  stage_kernels: buildContract(`stage_kernels/${STAGE_KERNELS_CONTRACT_VERSION}`, STAGE_KERNELS_CONSTS),
});

export { FLEET_KERNELS };
export const STAGE_KERNELS = STAGE_NAPI_KERNELS;

export const KERNELS = Object.freeze([
  "eval_meme_shield_bitmask",
  "eval_jito_ev_lamports",
  "hl_alo_maker_price_str",
  "solana_clmm_quote",
  "solana_dlmm_quote",
  "solana_cpmm_quote",
  "solana_cycle_prescreen",
  "solana_optimal_cycle_borrow",
  "mc_evm_v3_v4_quote",
  "mc_curve_stableswap_quote",
  "mc_woofi_pmm_quote",
  "mc_sui_deepbook_clob_quote",
  "mc_optimal_multichain_cycle_borrow",
  ...FLEET_KERNELS,
]);

/** Wave 67-Max group (Wave 68 Track 5): JSON string in / JSON string out, verified on its own contract. */
export const W67MAX_KERNELS = Object.freeze([
  "curve_stableswap_ng_quote",
  "split_swap_waterfill_quote",
  "multihop_cycle_eval_and_size",
]);

const W67MAX_CONSTS = [
  ["W67_A_PRECISION", 100n],
  ["W67_FEE_DENOMINATOR", 10_000_000_000n],
  ["W67_MAX_ITERATIONS", 255n],
  ["W67_MIN_COINS", 2n],
  ["W67_MAX_COINS", 4n],
  ["W67_MAX_AMP_PRECISE", 100_000_000n],
  ["W67_MAX_FEE_1E10", 5_000_000_000n],
  ["W67_MAX_OFFPEG_1E10", 10_000_000_000_000n],
  ["W67_MAX_SANE_POW10", 60n],
  ["W67_MAX_SPLIT_VENUES", 16n],
  ["W67_GOLDEN_NUM", 618_033_988_749n],
  ["W67_GOLDEN_DEN", 1_000_000_000_000n],
  ["W67_DEFAULT_GRID_POINTS", 12n],
  ["W67_DEFAULT_MAX_STEPS", 28n],
  ["W67_SCAN_WIDTH", 8n],
  ["W67_SEARCH_BUDGET", 2_048n],
  ["W67_EPS_BPS", 1n],
  ["W67_STALL_SPLITS", 128n],
  ["W67_MIN_HOPS", 2n],
  ["W67_MAX_HOPS", 4n],
  ["W67_MAX_CYCLES", 256n],
  ["W67_MAX_LENDERS", 16n],
  ["W67_MAX_BORROW_BITS", 120n],
  ["W67_JSON_ABI", 1n],
];

export const EXPECTED_W67MAX_CONTRACTS = Object.freeze({
  w67max_kernels: buildContract("w67max_kernels/3", W67MAX_CONSTS),
});

/** All 17 kernels: the 16 core kernels, then the Stage 1 group. */
export const ALL_KERNELS = Object.freeze([...KERNELS, ...STAGE_KERNELS]);

const REQUIRED_EXPORTS = Object.freeze([
  "version",
  "speed_stack_contract",
  "solana_amm_contract",
  "solana_dlmm_fee_power_max",
  "multichain_amm_contract",
  "fleet_kernels_contract",
  ...KERNELS,
]);

export class ApexNapiUnavailableError extends Error {
  constructor(kernel, reason) {
    super(`apex-napi kernel '${kernel}' unavailable (fail-closed): ${reason}`);
    this.name = "ApexNapiUnavailableError";
    this.code = "APEX_NAPI_UNAVAILABLE";
    this.kernel = kernel;
  }
}

function cargoCdylibFilename() {
  if (process.platform === "win32") return "apex_napi.dll";
  if (process.platform === "darwin") return "libapex_napi.dylib";
  return "libapex_napi.so";
}

export function candidateBinaryPaths() {
  const lib = cargoCdylibFilename();
  return [
    path.join(__dirname, `apex_napi.${process.platform}-${process.arch}.node`),
    path.join(__dirname, "apex_napi.node"),
    path.join(__dirname, "target", "release", "apex_napi.node"),
    path.join(__dirname, "target", "release", lib),
  ];
}

/** The Stage 1 group: every export present and the contract verbatim, else unavailable (the core group is unaffected). */
function verifyStageGroup(raw) {
  try {
    for (const name of ["stage_kernels_contract", ...STAGE_KERNELS]) {
      if (typeof raw[name] !== "function") return { ok: false, reason: `missing stage export '${name}' (older native binary)` };
    }
    if (raw.stage_kernels_contract() !== EXPECTED_STAGE_CONTRACTS.stage_kernels) {
      return { ok: false, reason: "contract mismatch for stage_kernels (stale native binary)" };
    }
    return { ok: true, reason: "loaded" };
  } catch (err) {
    return { ok: false, reason: `stage group check failed (${err instanceof Error ? err.message : String(err)})` };
  }
}

/** The Wave 67-Max group: every export present and the contract verbatim, else unavailable (other groups unaffected). */
function verifyW67MaxGroup(raw) {
  try {
    for (const name of ["w67max_kernels_contract", ...W67MAX_KERNELS]) {
      if (typeof raw[name] !== "function") return { ok: false, reason: `missing w67max export '${name}' (older native binary)` };
    }
    if (raw.w67max_kernels_contract() !== EXPECTED_W67MAX_CONTRACTS.w67max_kernels) {
      return { ok: false, reason: "contract mismatch for w67max_kernels (stale native binary)" };
    }
    return { ok: true, reason: "loaded" };
  } catch (err) {
    return { ok: false, reason: `w67max group check failed (${err instanceof Error ? err.message : String(err)})` };
  }
}

/** JSON ABI encoder: BigInt -> base-10 string; refuses non-integer JS numbers (no float ever reaches the native side). */
function encodeW67Input(input) {
  return JSON.stringify(input, (_key, value) => {
    if (typeof value === "bigint") return value.toString();
    if (typeof value === "number" && !Number.isSafeInteger(value)) {
      throw new RangeError(`w67max input must not contain non-integer numbers (got ${value})`);
    }
    return value;
  });
}

const INT_STR_RE = /^-?[0-9]+$/;

/** JSON ABI decoder: every base-10 integer string in the native reply becomes an exact BigInt. */
function decodeW67Output(text) {
  return JSON.parse(text, (_key, value) => (typeof value === "string" && INT_STR_RE.test(value) ? BigInt(value) : value));
}

function tryLoadNative(options = {}) {
  if (options.disabled || process.env.APEX_NAPI_DISABLE === "1") {
    return {
      nativeLoaded: false,
      binaryPath: null,
      version: null,
      reason: "disabled (APEX_NAPI_DISABLE=1)",
      stageLoaded: false,
      stageReason: "disabled (APEX_NAPI_DISABLE=1)",
      w67maxLoaded: false,
      w67maxReason: "disabled (APEX_NAPI_DISABLE=1)",
      raw: null,
    };
  }

  const candidates =
    typeof options.binaryPath === "string"
      ? [path.resolve(options.binaryPath)]
      : candidateBinaryPaths();

  const existing = candidates.filter((p) => {
    try {
      return fs.existsSync(p) && fs.statSync(p).isFile();
    } catch {
      return false;
    }
  });

  if (existing.length === 0) {
    return {
      nativeLoaded: false,
      binaryPath: null,
      version: null,
      reason:
        "native addon binary not found; build with `cargo build --release --manifest-path rust/apex-napi/Cargo.toml`",
      stageLoaded: false,
      stageReason: "native addon binary not found",
      w67maxLoaded: false,
      w67maxReason: "native addon binary not found",
      raw: null,
    };
  }

  let lastErr = "unknown load error";
  for (const candidate of existing) {
    try {
      const mod = { exports: {} };
      process.dlopen(mod, candidate);
      const raw = mod.exports;

      for (const name of REQUIRED_EXPORTS) {
        if (typeof raw[name] !== "function") {
          throw new Error(`missing required export '${name}'`);
        }
      }

      const actualContracts = {
        speed_stack: raw.speed_stack_contract(),
        solana_amm: raw.solana_amm_contract(),
        multichain_amm: raw.multichain_amm_contract(),
        fleet_kernels: raw.fleet_kernels_contract(),
      };
      for (const [group, expected] of Object.entries(EXPECTED_CONTRACTS)) {
        if (actualContracts[group] !== expected) {
          throw new Error(`contract mismatch for ${group} (stale native binary)`);
        }
      }
      // Keep the legacy Solana contract for callers that omit the optional fee power.
      if (raw.solana_dlmm_fee_power_max() !== 9n) {
        throw new Error("unsupported native DLMM fee power range");
      }

      const stage = verifyStageGroup(raw);
      const w67 = verifyW67MaxGroup(raw);
      return {
        nativeLoaded: true,
        binaryPath: candidate,
        version: raw.version(),
        reason: "loaded",
        stageLoaded: stage.ok,
        stageReason: stage.reason,
        w67maxLoaded: w67.ok,
        w67maxReason: w67.reason,
        raw,
      };
    } catch (err) {
      lastErr = `${path.basename(candidate)}: ${err instanceof Error ? err.message : String(err)}`;
    }
  }

  return {
    nativeLoaded: false,
    binaryPath: null,
    version: null,
    reason: `failed to load native addon (${lastErr})`,
    stageLoaded: false,
    stageReason: "native addon did not load",
    w67maxLoaded: false,
    w67maxReason: "native addon did not load",
    raw: null,
  };
}

/** The addon returns lists as array-like objects ({"0": .., length: n}); the JS twin returns Arrays. */
function fromArrayLike(obj) {
  const n = Number(obj.length);
  const out = new Array(n);
  for (let i = 0; i < n; i += 1) out[i] = obj[String(i)];
  return out;
}

function normalizeStageOutput(res) {
  if (res.felix !== null && typeof res.felix === "object") {
    res.felix.troves = fromArrayLike(res.felix.troves);
    res.felix.profitable_indices = fromArrayLike(res.felix.profitable_indices);
  }
  return res;
}

/**
 * Construct an isolated bridge instance (default export uses auto-discovery).
 * Pass `{ binaryPath: "/nonexistent/apex_napi.node" }` or `{ disabled: true }` to exercise
 * fail-closed missing-binary behavior deterministically.
 */
export function createBridge(options = {}) {
  const loaded = tryLoadNative(options);
  const raw = loaded.raw;

  const unavailableThrow = (kernel, reason = loaded.reason) => () => {
    throw new ApexNapiUnavailableError(kernel, reason);
  };
  const stageLoaded = loaded.nativeLoaded && loaded.stageLoaded === true;
  const w67maxLoaded = loaded.nativeLoaded && loaded.w67maxLoaded === true;
  const w67Kernel = (name) =>
    w67maxLoaded
      ? (input) => decodeW67Output(raw[name](encodeW67Input(input)))
      : unavailableThrow(name, loaded.nativeLoaded ? loaded.w67maxReason : loaded.reason);

  const api = {
    nativeLoaded: loaded.nativeLoaded,
    binaryPath: loaded.binaryPath,
    loadReason: loaded.reason,
    stageLoaded,
    stageLoadReason: loaded.stageReason,
    w67maxLoaded,
    w67maxLoadReason: loaded.w67maxReason,
    W67MAX_KERNELS,
    EXPECTED_W67MAX_CONTRACTS,
    KERNELS,
    STAGE_KERNELS,
    ALL_KERNELS,
    EXPECTED_CONTRACTS,
    EXPECTED_STAGE_CONTRACTS,
    FAIL_INVALID_INPUT,
    JITO_EV_INVALID,

    status() {
      return {
        nativeLoaded: loaded.nativeLoaded,
        binaryPath: loaded.binaryPath,
        version: loaded.version,
        reason: loaded.reason,
        contracts: loaded.nativeLoaded
          ? {
              speed_stack: raw.speed_stack_contract(),
              solana_amm: raw.solana_amm_contract(),
              multichain_amm: raw.multichain_amm_contract(),
              fleet_kernels: raw.fleet_kernels_contract(),
            }
          : null,
        stageLoaded,
        stageReason: loaded.stageReason,
        stageContracts: stageLoaded ? { stage_kernels: raw.stage_kernels_contract() } : null,
        kernels: [...KERNELS],
        stageKernels: [...STAGE_KERNELS],
        w67maxLoaded,
        w67maxReason: loaded.w67maxReason,
        w67maxContracts: w67maxLoaded ? { w67max_kernels: raw.w67max_kernels_contract() } : null,
        w67maxKernels: [...W67MAX_KERNELS],
      };
    },

    version: loaded.nativeLoaded ? raw.version : () => null,
    speed_stack_contract: loaded.nativeLoaded ? raw.speed_stack_contract : () => null,
    solana_amm_contract: loaded.nativeLoaded ? raw.solana_amm_contract : () => null,
    multichain_amm_contract: loaded.nativeLoaded ? raw.multichain_amm_contract : () => null,
    fleet_kernels_contract: loaded.nativeLoaded ? raw.fleet_kernels_contract : () => null,
    stage_kernels_contract: stageLoaded ? raw.stage_kernels_contract : () => null,
    w67max_kernels_contract: w67maxLoaded ? raw.w67max_kernels_contract : () => null,

    // Group 1: speed_stack (fail closed cleanly with refusal values when unloaded)
    eval_meme_shield_bitmask: loaded.nativeLoaded
      ? raw.eval_meme_shield_bitmask
      : () => ({ passed: false, fail_bitmask: FAIL_INVALID_INPUT }),
    eval_jito_ev_lamports: loaded.nativeLoaded
      ? raw.eval_jito_ev_lamports
      : () => ({ passed: false, net_lamports: JITO_EV_INVALID }),
    hl_alo_maker_price_str: loaded.nativeLoaded
      ? raw.hl_alo_maker_price_str
      : unavailableThrow("hl_alo_maker_price_str"),

    // Group 2: solana_amm
    solana_clmm_quote: loaded.nativeLoaded
      ? raw.solana_clmm_quote
      : unavailableThrow("solana_clmm_quote"),
    solana_dlmm_quote: loaded.nativeLoaded
      ? raw.solana_dlmm_quote
      : unavailableThrow("solana_dlmm_quote"),
    solana_cpmm_quote: loaded.nativeLoaded
      ? raw.solana_cpmm_quote
      : unavailableThrow("solana_cpmm_quote"),
    solana_cycle_prescreen: loaded.nativeLoaded
      ? raw.solana_cycle_prescreen
      : unavailableThrow("solana_cycle_prescreen"),
    solana_optimal_cycle_borrow: loaded.nativeLoaded
      ? raw.solana_optimal_cycle_borrow
      : unavailableThrow("solana_optimal_cycle_borrow"),

    // Group 3: multichain_amm
    mc_evm_v3_v4_quote: loaded.nativeLoaded
      ? raw.mc_evm_v3_v4_quote
      : unavailableThrow("mc_evm_v3_v4_quote"),
    mc_curve_stableswap_quote: loaded.nativeLoaded
      ? raw.mc_curve_stableswap_quote
      : unavailableThrow("mc_curve_stableswap_quote"),
    mc_woofi_pmm_quote: loaded.nativeLoaded
      ? raw.mc_woofi_pmm_quote
      : unavailableThrow("mc_woofi_pmm_quote"),
    mc_sui_deepbook_clob_quote: loaded.nativeLoaded
      ? raw.mc_sui_deepbook_clob_quote
      : unavailableThrow("mc_sui_deepbook_clob_quote"),
    mc_optimal_multichain_cycle_borrow: loaded.nativeLoaded
      ? raw.mc_optimal_multichain_cycle_borrow
      : unavailableThrow("mc_optimal_multichain_cycle_borrow"),

    // Group 4: fleet_kernels (fail closed: throw when unloaded; exact JS twins live in ./fleet_twins.mjs)
    mc_erc4626_pendle_quote: loaded.nativeLoaded
      ? raw.mc_erc4626_pendle_quote
      : unavailableThrow("mc_erc4626_pendle_quote"),
    mc_pga_nash_tip_wei: loaded.nativeLoaded
      ? raw.mc_pga_nash_tip_wei
      : unavailableThrow("mc_pga_nash_tip_wei"),
    mc_hypercore_evm_arb_quote: loaded.nativeLoaded
      ? raw.mc_hypercore_evm_arb_quote
      : unavailableThrow("mc_hypercore_evm_arb_quote"),

    // Group 5: stage_kernels (Stage 1 Atom OEV bid + Felix batch, verified on its own; exact JS twin in ./fleet_twins.mjs)
    atom_oev_nash_bid_and_felix_batch: stageLoaded
      ? (...args) => normalizeStageOutput(raw.atom_oev_nash_bid_and_felix_batch(...args))
      : unavailableThrow("atom_oev_nash_bid_and_felix_batch", loaded.nativeLoaded ? loaded.stageReason : loaded.reason),

    // Group 6: w67max_kernels (Wave 68 Track 5, JSON ABI, verified on its own; JS twins: stableswap_math.mjs and
    // flashloan_optimal_sizer.mjs, cross-checked bit for bit by test_napi_parity.mjs)
    curve_stableswap_ng_quote: w67Kernel("curve_stableswap_ng_quote"),
    split_swap_waterfill_quote: w67Kernel("split_swap_waterfill_quote"),
    multihop_cycle_eval_and_size: w67Kernel("multihop_cycle_eval_and_size"),
  };

  return Object.freeze(api);
}

const defaultBridge = createBridge();

export const {
  nativeLoaded,
  binaryPath,
  loadReason,
  stageLoaded,
  stageLoadReason,
  w67maxLoaded,
  w67maxLoadReason,
  status,
  version,
  speed_stack_contract,
  solana_amm_contract,
  multichain_amm_contract,
  fleet_kernels_contract,
  stage_kernels_contract,
  w67max_kernels_contract,
  eval_meme_shield_bitmask,
  eval_jito_ev_lamports,
  hl_alo_maker_price_str,
  solana_clmm_quote,
  solana_dlmm_quote,
  solana_cpmm_quote,
  solana_cycle_prescreen,
  solana_optimal_cycle_borrow,
  mc_evm_v3_v4_quote,
  mc_curve_stableswap_quote,
  mc_woofi_pmm_quote,
  mc_sui_deepbook_clob_quote,
  mc_optimal_multichain_cycle_borrow,
  mc_erc4626_pendle_quote,
  mc_pga_nash_tip_wei,
  mc_hypercore_evm_arb_quote,
  atom_oev_nash_bid_and_felix_batch,
  curve_stableswap_ng_quote,
  split_swap_waterfill_quote,
  multihop_cycle_eval_and_size,
} = defaultBridge;

export default defaultBridge;
