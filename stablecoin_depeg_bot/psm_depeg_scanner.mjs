/**
 * Multi-Chain Protocol PSM & 1bp CLMM / Curve StableSwap-NG Depeg Arb Scanner (Wave 19-B, Pure Lane A).
 *
 * Scans stablecoin venues across 7 chains:
 *   - Ethereum  (chainId 1):     USDC, USDT, USDS, DAI, crvUSD, USDe, GHO, BOLD
 *   - HyperEVM  (chainId 999):   USDC, USDT0, feUSD, USDH
 *   - Avalanche (chainId 43114): USDC, USDt, AUSD
 *   - X Layer   (chainId 196):   USDC, USDT
 *   - Base      (chainId 8453):  USDC, USDbC, crvUSD
 *   - Plasma    (chainId 9745):  USDT0, USDe
 *   - Arbitrum  (chainId 42161): USDC, USDT0, crvUSD
 *
 * Evaluates 3 zero-capital (0bp flash loan via Morpho / UniV4 / Balancer / V3 flash-swap) components:
 *   1. Curve StableSwap-NG <-> UniV3/V4 1bp CLMM Pool Arb (`CURVE_CLMM_ARB`):
 *      Captures quiet-day 1.5-8 bp micro-depegs at $50k-$2M optimal concave flash size.
 *   2. Protocol PSM <-> DEX Depeg Arb (`PSM_DEX_ARB`):
 *      Sky LitePSM, Aave GHO GSM, Bucket/Felix PSM with strict `tin`/`tout` fee + liquidity/mint cap enforcement.
 *   3. Depeg Stress Classifier & Hard Circuit Breaker:
 *      Tags "QUIET_MICRO_ARB" | "MODERATE_DISLOCATION" | "DEPEG_PANIC_ALERT" | "BROKEN_PEG_BLOCKED".
 *      Fails closed when depeg exceeds `hardDepegCircuitBreakerBp` (default > 1000 bp / > 10%) where collateral
 *      backing may be impaired.
 *
 * ZERO floating-point money math: 100% exact BigInt throughout.
 */
import fs from "node:fs";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import {
  A_PRECISION,
  BPS,
  FEE_DENOMINATOR,
  FN_BALANCE_OF,
  FN_CURVE_A_PRECISE,
  FN_CURVE_FEE,
  FN_CURVE_GET_BALANCES,
  FN_CURVE_OFFPEG_FEE_MULT,
  FN_CURVE_STORED_RATES,
  FN_FEE,
  FN_GSM_AVAILABLE_UNDERLYING,
  FN_GSM_EXPOSURE_CAP,
  FN_GSM_IS_FROZEN,
  FN_GSM_IS_SEIZED,
  FN_LIQUIDITY,
  FN_PSM_TIN,
  FN_PSM_TOUT,
  FN_SLOT0,
  FN_DECIMALS,
  defineFn,
  Q192,
  Q96,
  SafetyError,
  USD_MICRO,
  WAD,
  absBig,
  callMany,
  ceilDiv,
  computeEip1559GasCostUsdMicro,
  errText,
  formatScaled,
  freshnessSkip,
  getEip1559FeeWei,
  hasQuorumProviders,
  pinQuorumScan,
  isqrt,
  maxBig,
  minBig,
  parseDecimalToScaled,
  quantityToBig,
  reqAddress,
  reqBig,
  reqBool,
  reqBps,
  reqId,
  reqInt,
  reqPos,
  reqSignedBig,
  scaleTokenAmount,
  toQuantity,
  MULTICALL3_ADDRESS,
} from "./rpc_safety.mjs";
import {
  ampFromA,
  computeD,
  findOptimalFlashSize,
  getDyDetailed,
  getSpotPriceWad,
} from "./stableswap_math.mjs";
// Read-only import of the exact multi-tick UniV3/V4 Q64.96 quoter (TickMath + SwapMath, Rust-parity tested there).
import { makeUniV4MultiTickQuote, tickToSqrtPriceX96 } from "../univ4_fluid_bot/flashloan_optimal_sizer.mjs";

export const CLMM_FEE_DENOMINATOR = 1_000_000n; // UniV3/V4 fee pips (100n = 1 bp)
const WAD_TO_USD_MICRO = 10n ** 12n; // 1e18 / 1e6
const MAX_U128 = (1n << 128n) - 1n;
// R-234 / SPEED-6: the Rust kernel works in U256 / U512 intermediates and the Python twin checks the same bounds; the JS
// twin refuses at exactly those points with the same text instead of answering in unbounded BigInt.
const MAX_U256 = (1n << 256n) - 1n;
const MAX_U512 = (1n << 512n) - 1n;
const curveOverflow = () => new SafetyError("STABLESWAP_MATH_ERROR", "overflow: a value does not fit its integer type");
export const DEFAULT_HYDRATION_CONCURRENCY = 6;
export const MAX_HYDRATION_CONCURRENCY = 32;

export const NATIVE_ADDON_SPECIFIERS = Object.freeze(["../rust/apex-napi/index.mjs"]);
export const NATIVE_DISABLE_SWITCH = "APEX_NAPI_DISABLE";
export const RUST_CORE_SWITCH = "APEX_RUST_CORE";
export const MULTICHAIN_AMM_CONTRACT_VERSION = 2;
export const MULTICHAIN_AMM_CONTRACT = [
  `multichain_amm/${MULTICHAIN_AMM_CONTRACT_VERSION}`,
  "MC_Q64_SHIFT=64",
  "MC_Q96_SHIFT=96",
  "MC_MIN_SQRT_PRICE_X96=4295128739",
  "MC_MAX_SQRT_PRICE_X96=170141183460469231731687303715884105727",
  "MC_FEE_PPM_DENOM=1000000",
  "MC_MIN_COINS=2",
  "MC_MAX_COINS=4",
  "MC_CURVE_A_PRECISION=100",
  "MC_CURVE_MAX_A_PRECISE=100000000",
  "MC_CURVE_MAX_ITERATIONS=255",
  "MC_CURVE_MAX_OFFPEG_MULTIPLIER_PPM=100000000",
  "MC_WOOFI_SCALE=1000000000000000000",
  "MC_WOOFI_FEE_RATE_DENOM=100000",
  "MC_MAX_TICKS=1024",
  "MC_MAX_LEVELS=1024",
  "MC_MIN_HOPS=2",
  "MC_MAX_HOPS=4",
  "MC_GOLDEN_NUM=618033988749",
  "MC_GOLDEN_DEN=1000000000000",
  "MC_SEARCH_BRUTE_WIDTH=4",
].join(";");

const MC_FEE_PPM_DENOM = 1_000_000n;
const MC_MIN_COINS = 2;
const MC_MAX_COINS = 4;
const MC_CURVE_A_PRECISION = 100n;
const MC_CURVE_MAX_A_PRECISE = 100_000_000n;
const MC_CURVE_MAX_ITERATIONS = 255;
const MC_CURVE_MAX_OFFPEG_MULTIPLIER_PPM = 100_000_000n;

function toNonNegBigIntOrNull(v) {
  if (typeof v === "bigint" && v >= 0n) return v;
  if (typeof v === "number" && Number.isSafeInteger(v) && v >= 0) return BigInt(v);
  if (typeof v === "string" && /^(0|[1-9][0-9]{0,77})$/.test(v)) return BigInt(v);
  return null;
}

// -----------------------------------------------------------------------------
// Bit-for-Bit JS BigInt Twin of `rust/apex-core/src/multichain_amm.rs::curve_stableswap_quote`
// -----------------------------------------------------------------------------

function curveTwinGetD(xp, aPrecise, maxIterations) {
  const n = BigInt(xp.length);
  const nPowN = xp.length === 2 ? 4n : xp.length === 3 ? 27n : 256n;
  const ann = aPrecise * n;
  let s = 0n;
  for (const x of xp) {
    s += x;
    if (s > MAX_U128) throw curveOverflow();
  }
  let d = s;
  const annSDiv = (ann * s) / MC_CURVE_A_PRECISION;
  const annMinusAp = ann - MC_CURVE_A_PRECISION;
  for (let iter = 1; iter <= maxIterations; iter += 1) {
    let dP = d;
    for (const x of xp) {
      dP = (dP * d) / x;
      if (dP > MAX_U256) throw curveOverflow();
    }
    dP = dP / nPowN;
    const dPrev = d;
    const nDp = dP * n;
    const numLeft = annSDiv + nDp;
    const t1Mul = d * annMinusAp;
    const t2 = dP * (n + 1n);
    if (nDp > MAX_U256 || numLeft > MAX_U256 || t1Mul > MAX_U256 || t2 > MAX_U256) throw curveOverflow();
    const den = t1Mul / MC_CURVE_A_PRECISION + t2;
    if (den > MAX_U256) throw curveOverflow();
    if (den <= 0n) throw new SafetyError("STABLESWAP_MATH_ERROR", "curve_get_d denominator non-positive");
    d = (numLeft * d) / den;
    if (d > MAX_U256) throw curveOverflow();
    if (absBig(d - dPrev) <= 1n) {
      if (d > MAX_U128) throw curveOverflow();
      return { d, iterationsD: iter };
    }
  }
  throw new SafetyError("STABLESWAP_NO_CONVERGENCE", "newton solver failed to converge within max_iterations");
}

function curveTwinGetY(i, j, xNew, xp, aPrecise, d, maxIterations) {
  const n = BigInt(xp.length);
  const ann = aPrecise * n;
  let sPrime = 0n;
  let c = d;
  for (let k = 0; k < xp.length; k += 1) {
    if (k === j) continue;
    const xk = k === i ? xNew : xp[k];
    sPrime += xk;
    if (sPrime > MAX_U256) throw curveOverflow();
    c = ceilDiv(c * d, xk * n);
    if (c > MAX_U256) throw curveOverflow();
  }
  c = ceilDiv(c * d * MC_CURVE_A_PRECISION, ann * n);
  if (c > MAX_U256) throw curveOverflow();
  const b = sPrime + (d * MC_CURVE_A_PRECISION) / ann;
  if (b > MAX_U256) throw curveOverflow();
  let y = d;
  for (let iter = 1; iter <= maxIterations; iter += 1) {
    const yPrev = y;
    const num = y * y + c;
    const twoYB = 2n * y + b;
    if (num > MAX_U512 || twoYB > MAX_U256) throw curveOverflow();
    const den = twoYB - d;
    if (den <= 0n) throw new SafetyError("STABLESWAP_NO_CONVERGENCE", "curve_get_y denominator non-positive");
    y = num / den;
    if (y > MAX_U256) throw curveOverflow();
    if (absBig(y - yPrev) <= 1n) {
      if (y > MAX_U128) throw curveOverflow();
      return { y, iterationsY: iter };
    }
  }
  throw new SafetyError("STABLESWAP_NO_CONVERGENCE", "newton solver failed to converge within max_iterations");
}

function curveTwinDynamicFeePpm(xpi, xpj, baseFeePpm, offpegMultPpm) {
  if (offpegMultPpm <= MC_FEE_PPM_DENOM || baseFeePpm === 0n) return baseFeePpm;
  const sum = xpi + xpj;
  if (sum === 0n) return baseFeePpm;
  if (sum > MAX_U256) throw curveOverflow();
  const xps2 = sum * sum;
  const term = (xpi * xpj * 4n * (offpegMultPpm - MC_FEE_PPM_DENOM)) / xps2;
  const denom = term + MC_FEE_PPM_DENOM;
  const dynFee = ceilDiv(offpegMultPpm * baseFeePpm, denom);
  if (dynFee >= MC_FEE_PPM_DENOM) {
    throw new SafetyError("INVALID_INPUT", "effective dynamic fee reaches or exceeds 100 %");
  }
  return dynFee;
}

/**
 * Exact bit-for-bit JS BigInt twin of `rust/apex-napi::mc_curve_stableswap_quote`
 * (`rust/apex-core/src/multichain_amm.rs::curve_stableswap_quote`).
 */
export function quoteCurveStableswapExactTwin(amountIn, pool) {
  const amt = toNonNegBigIntOrNull(amountIn);
  if (amt === null || amt > MAX_U128) throw new SafetyError("INVALID_INPUT", "amount_in must be u128");
  if (!pool || typeof pool !== "object") throw new SafetyError("INVALID_INPUT", "Curve StableSwap pool must be an object");
  const rawBalances = pool.balances;
  if (!Array.isArray(rawBalances) || rawBalances.length < MC_MIN_COINS || rawBalances.length > MC_MAX_COINS) {
    throw new SafetyError("INVALID_INPUT", "Curve StableSwap-NG requires 2 to 4 coins");
  }
  const n = rawBalances.length;
  const balances = rawBalances.map((b, k) => {
    const v = toNonNegBigIntOrNull(b);
    if (v === null || v === 0n || v > MAX_U128) throw new SafetyError("INVALID_INPUT", `balances[${k}] must be positive u128`);
    return v;
  });
  const rawMults = pool.precision_multipliers ?? balances.map(() => 1n);
  if (!Array.isArray(rawMults) || rawMults.length !== n) {
    throw new SafetyError("INVALID_INPUT", "precision_multipliers length must match balances length");
  }
  const mults = rawMults.map((m, k) => {
    const v = toNonNegBigIntOrNull(m);
    if (v === null || v === 0n || v > MAX_U128) throw new SafetyError("INVALID_INPUT", `precision_multipliers[${k}] must be positive u128`);
    return v;
  });
  const coinIn = Number(toNonNegBigIntOrNull(pool.coin_in) ?? -1n);
  const coinOut = Number(toNonNegBigIntOrNull(pool.coin_out) ?? -1n);
  if (!Number.isInteger(coinIn) || !Number.isInteger(coinOut) || coinIn < 0 || coinIn >= n || coinOut < 0 || coinOut >= n || coinIn === coinOut) {
    throw new SafetyError("INVALID_INPUT", "coin_in and coin_out must be distinct valid coin indices");
  }
  const aPrecise = toNonNegBigIntOrNull(pool.a_precise);
  if (aPrecise === null || aPrecise === 0n || aPrecise > MC_CURVE_MAX_A_PRECISE || aPrecise * BigInt(n) < MC_CURVE_A_PRECISION) {
    throw new SafetyError("INVALID_INPUT", "a_precise out of range");
  }
  const feePpm = toNonNegBigIntOrNull(pool.fee_ppm);
  if (feePpm === null || feePpm >= MC_FEE_PPM_DENOM) throw new SafetyError("INVALID_INPUT", "fee_ppm must be below 1,000,000");
  const offpegMultPpm = toNonNegBigIntOrNull(pool.offpeg_fee_multiplier_ppm ?? 0n);
  if (offpegMultPpm === null || offpegMultPpm > MC_CURVE_MAX_OFFPEG_MULTIPLIER_PPM) {
    throw new SafetyError("INVALID_INPUT", "offpeg_fee_multiplier_ppm exceeds maximum");
  }
  const maxIterations = Number(toNonNegBigIntOrNull(pool.max_iterations ?? MC_CURVE_MAX_ITERATIONS) ?? 0n);
  if (!Number.isInteger(maxIterations) || maxIterations < 1 || maxIterations > MC_CURVE_MAX_ITERATIONS) {
    throw new SafetyError("INVALID_INPUT", "max_iterations must be between 1 and 255");
  }

  const xp = balances.map((b, k) => {
    const scaled = b * mults[k];
    if (scaled > MAX_U128) throw curveOverflow();
    return scaled;
  });

  const { d, iterationsD } = curveTwinGetD(xp, aPrecise, maxIterations);
  if (amt === 0n) {
    const effFee = curveTwinDynamicFeePpm(xp[coinIn], xp[coinOut], feePpm, offpegMultPpm);
    return {
      amount_out: 0n,
      fee: 0n,
      effective_fee_ppm: effFee,
      d_invariant: d,
      iterations_d: BigInt(iterationsD),
      iterations_y: 0n,
    };
  }
  const dxScaled = amt * mults[coinIn];
  const xNew = xp[coinIn] + dxScaled;
  if (dxScaled > MAX_U128 || xNew > MAX_U128) throw curveOverflow();
  const { y, iterationsY } = curveTwinGetY(coinIn, coinOut, xNew, xp, aPrecise, d, maxIterations);
  const dyScaled = xp[coinOut] > y + 1n ? xp[coinOut] - y - 1n : 0n;
  const xpi = xp[coinIn] + dxScaled / 2n;
  const xpj = minBig(xp[coinOut], y) + absBig(xp[coinOut] - y) / 2n;
  const effFee = curveTwinDynamicFeePpm(xpi, xpj, feePpm, offpegMultPpm);
  const dyGrossNative = dyScaled / mults[coinOut];
  const fee = ceilDiv(dyGrossNative * effFee, MC_FEE_PPM_DENOM);
  if (fee > MAX_U128) throw curveOverflow();
  const amountOut = dyGrossNative > fee ? dyGrossNative - fee : 0n;
  return {
    amount_out: amountOut,
    fee,
    effective_fee_ppm: effFee,
    d_invariant: d,
    iterations_d: BigInt(iterationsD),
    iterations_y: BigInt(iterationsY),
  };
}

// -----------------------------------------------------------------------------
// Auto-Loaded `rust/apex-napi/index.mjs` Fail-Closed Bridge Cache
// -----------------------------------------------------------------------------

let autoApexNapiBridge = null;
let autoApexNapiReason = "native addon not probed";

function verifyCurveAddonContract(mod, { requireNativeLoaded = false } = {}) {
  if (!mod || typeof mod !== "object") return { ok: false, reason: "addon must be an object" };
  if (requireNativeLoaded ? mod.nativeLoaded !== true : "nativeLoaded" in mod && mod.nativeLoaded !== true) {
    return { ok: false, reason: `native binary not loaded (${String(mod.loadReason ?? "unavailable")})` };
  }
  if (typeof mod.mc_curve_stableswap_quote !== "function") {
    return { ok: false, reason: "missing mc_curve_stableswap_quote export" };
  }
  if (typeof mod.multichain_amm_contract === "function") {
    let actual = null;
    try {
      actual = String(mod.multichain_amm_contract());
    } catch {
      actual = null;
    }
    if (actual !== MULTICHAIN_AMM_CONTRACT) {
      return { ok: false, reason: "multichain_amm_contract mismatch (stale native binary)" };
    }
  } else if (requireNativeLoaded) {
    return { ok: false, reason: "missing multichain_amm_contract export" };
  }
  return { ok: true, reason: "native addon contract verified" };
}

try {
  const napiUrl = new URL(NATIVE_ADDON_SPECIFIERS[0], import.meta.url);
  if (fs.existsSync(fileURLToPath(napiUrl))) {
    const mod = await import(napiUrl.href);
    const check = verifyCurveAddonContract(mod, { requireNativeLoaded: true });
    if (check.ok) {
      autoApexNapiBridge = mod;
      autoApexNapiReason = check.reason;
    } else {
      autoApexNapiBridge = null;
      autoApexNapiReason = check.reason;
    }
  } else {
    autoApexNapiReason = "native addon not built (rust/apex-napi absent)";
  }
} catch (err) {
  autoApexNapiBridge = null;
  autoApexNapiReason = errText(err, 120);
}

/**
 * Optional Rust N-API `mc_curve_stableswap_quote` hook with automatic `../rust/apex-napi/index.mjs`
 * discovery and fail-closed bit-exact JS BigInt fallback.
 *
 * Honors `APEX_NAPI_DISABLE=1` and `APEX_RUST_CORE=0`, verifies `nativeLoaded === true` and
 * `MULTICHAIN_AMM_CONTRACT` parity verbatim, and falls back transparently to `quoteCurveStableswapExactTwin`
 * (or `getDyDetailed` outside the 2..4-coin u128 ppm domain) with zero external npm dependencies.
 */
export function createCurveStableswapQuoteHook({ nativeAddon = null, addonPath = null, env = process.env } = {}) {
  const disabledByEnv = env?.[NATIVE_DISABLE_SWITCH] === "1" || env?.[RUST_CORE_SWITCH] === "0";
  let addon = null;
  let loadError = null;
  let loadReason = "exact JS twin decides";
  const resolvedPath = addonPath || String(env?.STABLE_DEPEG_RUST_NAPI_PATH || "").trim() || null;

  if (nativeAddon) {
    const check = verifyCurveAddonContract(nativeAddon, { requireNativeLoaded: false });
    if (check.ok) {
      addon = nativeAddon;
      loadReason = check.reason;
    } else {
      loadError = check.reason;
      loadReason = check.reason;
    }
  } else if (disabledByEnv) {
    loadReason =
      env?.[NATIVE_DISABLE_SWITCH] === "1"
        ? `disabled (${NATIVE_DISABLE_SWITCH}=1): exact JS twin decides`
        : `switched off (${RUST_CORE_SWITCH}=0): exact JS twin decides`;
  } else if (resolvedPath) {
    try {
      const req = createRequire(import.meta.url);
      const loaded = req(resolvedPath);
      const check = verifyCurveAddonContract(loaded, { requireNativeLoaded: false });
      if (check.ok) {
        addon = loaded;
        loadReason = check.reason;
      } else {
        loadError = check.reason;
        loadReason = check.reason;
      }
    } catch (err) {
      loadError = errText(err, 120);
      loadReason = loadError;
      addon = null;
    }
  } else if (autoApexNapiBridge) {
    addon = autoApexNapiBridge;
    loadReason = autoApexNapiReason;
  } else {
    loadReason = autoApexNapiReason;
  }

  const hasRust = typeof addon?.mc_curve_stableswap_quote === "function";
  let rustHits = 0;
  let jsFallbacks = 0;
  let rustErrors = 0;

  function parseNativeCurveResult(raw, fallbackFeePpm, fallbackD) {
    let amountOut = null;
    let fee = null;
    let effFeePpm = null;
    let dInv = null;
    let iterationsD = null;
    let iterationsY = null;
    if (Array.isArray(raw) && raw.length >= 4) {
      amountOut = toNonNegBigIntOrNull(raw[0]);
      fee = toNonNegBigIntOrNull(raw[1]);
      effFeePpm = toNonNegBigIntOrNull(raw[2]);
      dInv = toNonNegBigIntOrNull(raw[3]);
      iterationsD = raw.length >= 5 ? toNonNegBigIntOrNull(raw[4]) : 0n;
      iterationsY = raw.length >= 6 ? toNonNegBigIntOrNull(raw[5]) : 0n;
    } else if (raw && typeof raw === "object") {
      amountOut = toNonNegBigIntOrNull(raw.amount_out ?? raw.amountOut ?? raw.dy);
      fee = toNonNegBigIntOrNull(raw.fee ?? 0n);
      effFeePpm = toNonNegBigIntOrNull(raw.effective_fee_ppm ?? raw.effectiveFeePpm ?? fallbackFeePpm);
      dInv = toNonNegBigIntOrNull(raw.d_invariant ?? raw.dInvariant ?? fallbackD ?? 0n);
      iterationsD = toNonNegBigIntOrNull(raw.iterations_d ?? raw.iterationsD ?? 0n);
      iterationsY = toNonNegBigIntOrNull(raw.iterations_y ?? raw.iterationsY ?? 0n);
    }
    if (amountOut !== null && fee !== null && effFeePpm !== null && dInv !== null && effFeePpm < MC_FEE_PPM_DENOM) {
      return {
        dy: amountOut,
        fee,
        feeAmount: fee,
        dynamicFee1e10: effFeePpm * 10_000n,
        effectiveFeePpm: effFeePpm,
        D: dInv,
        iterationsD: iterationsD ?? 0n,
        iterationsY: iterationsY ?? 0n,
        engine: "rust_napi",
      };
    }
    return null;
  }

  /**
   * Direct `mc_curve_stableswap_quote(amountIn, pool)` wrapper accepting exact snake_case pool objects
   * (including heterogeneous `precision_multipliers`), dispatching to compiled Rust N-API when loaded
   * and falling back bit-for-bit to `quoteCurveStableswapExactTwin`.
   */
  function quoteRaw(amountIn, pool) {
    const dx = toNonNegBigIntOrNull(amountIn);
    if (dx === null || dx > MAX_U128) {
      throw new SafetyError("INVALID_INPUT", "amountIn must be u128");
    }
    const normalizedPool = {
      balances: pool.balances.map((b) => BigInt(b)),
      precision_multipliers: (pool.precision_multipliers ?? pool.balances.map(() => 1n)).map((m) => BigInt(m)),
      coin_in: BigInt(pool.coin_in),
      coin_out: BigInt(pool.coin_out),
      a_precise: BigInt(pool.a_precise),
      fee_ppm: BigInt(pool.fee_ppm),
      offpeg_fee_multiplier_ppm: BigInt(pool.offpeg_fee_multiplier_ppm ?? 0n),
      max_iterations: BigInt(pool.max_iterations ?? MC_CURVE_MAX_ITERATIONS),
    };
    if (hasRust) {
      try {
        const raw = addon.mc_curve_stableswap_quote(dx, normalizedPool);
        const parsed = parseNativeCurveResult(raw, normalizedPool.fee_ppm, 0n);
        if (parsed !== null) {
          rustHits += 1;
          return parsed;
        }
        rustErrors += 1;
      } catch {
        rustErrors += 1;
      }
    }
    jsFallbacks += 1;
    const twin = quoteCurveStableswapExactTwin(dx, normalizedPool);
    return {
      dy: twin.amount_out,
      fee: twin.fee,
      feeAmount: twin.fee,
      dynamicFee1e10: twin.effective_fee_ppm * 10_000n,
      effectiveFeePpm: twin.effective_fee_ppm,
      D: twin.d_invariant,
      iterationsD: twin.iterations_d,
      iterationsY: twin.iterations_y,
      engine: "bigint_js_fallback",
    };
  }

  function quote({ idxIn, idxOut, dx, xp, amp, fee1e10 = 0n, offpegFeeMultiplier = 0n, D = null, rates = null }) {
    const feePpm = fee1e10 / 10_000n;
    const offpegPpm = offpegFeeMultiplier / 10_000n;
    const inRustKernelDomain =
      rates === null &&
      Array.isArray(xp) &&
      xp.length >= MC_MIN_COINS &&
      xp.length <= MC_MAX_COINS &&
      dx >= 0n &&
      dx <= MAX_U128 &&
      amp >= 1n &&
      amp <= MC_CURVE_MAX_A_PRECISE &&
      amp * BigInt(xp.length) >= MC_CURVE_A_PRECISION &&
      fee1e10 % 10_000n === 0n &&
      feePpm < MC_FEE_PPM_DENOM &&
      offpegFeeMultiplier % 10_000n === 0n &&
      offpegPpm <= MC_CURVE_MAX_OFFPEG_MULTIPLIER_PPM &&
      xp.every((b) => b > 0n && b <= MAX_U128);

    if (inRustKernelDomain) {
      const pool = {
        balances: xp,
        precision_multipliers: xp.map(() => 1n),
        coin_in: BigInt(idxIn),
        coin_out: BigInt(idxOut),
        a_precise: amp,
        fee_ppm: feePpm,
        offpeg_fee_multiplier_ppm: offpegPpm,
        max_iterations: BigInt(MC_CURVE_MAX_ITERATIONS),
      };
      if (hasRust) {
        try {
          const raw = addon.mc_curve_stableswap_quote(dx, pool);
          const parsed = parseNativeCurveResult(raw, feePpm, D);
          if (parsed !== null) {
            rustHits += 1;
            return parsed;
          }
          rustErrors += 1;
        } catch {
          rustErrors += 1;
        }
      }
      jsFallbacks += 1;
      const twin = quoteCurveStableswapExactTwin(dx, pool);
      return {
        dy: twin.amount_out,
        fee: twin.fee,
        feeAmount: twin.fee,
        dynamicFee1e10: twin.effective_fee_ppm * 10_000n,
        effectiveFeePpm: twin.effective_fee_ppm,
        D: twin.d_invariant,
        iterationsD: twin.iterations_d,
        iterationsY: twin.iterations_y,
        engine: "bigint_js_fallback",
      };
    }

    jsFallbacks += 1;
    const detail = getDyDetailed(idxIn, idxOut, dx, xp, amp, fee1e10, offpegFeeMultiplier, { D, rates });
    return { ...detail, engine: "bigint_js_fallback" };
  }

  return Object.freeze({
    rustAvailable: hasRust,
    nativeLoaded: hasRust,
    loadError,
    loadReason,
    contract: MULTICHAIN_AMM_CONTRACT,
    quote,
    quoteRaw,
    stats: () => ({
      rustAvailable: hasRust,
      nativeLoaded: hasRust,
      loadError,
      loadReason,
      rustHits,
      jsFallbacks,
      rustErrors,
    }),
  });
}

/** Bounded concurrent mapper using Promise.all over at most `concurrency` workers; preserves input index order. */
export async function mapWithConcurrency(items, concurrency, worker) {
  if (!Array.isArray(items) || items.length === 0) return [];
  const limit = Math.max(1, Math.min(MAX_HYDRATION_CONCURRENCY, Math.floor(concurrency || DEFAULT_HYDRATION_CONCURRENCY), items.length));
  const out = new Array(items.length);
  let cursor = 0;
  const runWorker = async () => {
    while (true) {
      const idx = cursor++;
      if (idx >= items.length) return;
      out[idx] = await worker(items[idx], idx);
    }
  };
  await Promise.all(Array.from({ length: limit }, () => runWorker()));
  return out;
}

export const FLASH_LOAN_SOURCES = Object.freeze([
  "MORPHO_BLUE_0BP",
  "UNIV4_SINGLETON_0BP",
  "BALANCER_VAULT_0BP",
  "UNIV3_FLASH_SWAP",
]);

export const DEPEG_REGIMES = Object.freeze({
  QUIET_MICRO_ARB: "QUIET_MICRO_ARB",
  MODERATE_DISLOCATION: "MODERATE_DISLOCATION",
  DEPEG_PANIC_ALERT: "DEPEG_PANIC_ALERT",
  BROKEN_PEG_BLOCKED: "BROKEN_PEG_BLOCKED",
});

export const DEFAULT_STRESS_THRESHOLDS = Object.freeze({
  moderateDislocationBp: 15n,       // >= 15 bp -> MODERATE_DISLOCATION
  depegPanicBp: 100n,               // >= 100 bp (1%) -> DEPEG_PANIC_ALERT
  hardDepegCircuitBreakerBp: 1000n, // > 1000 bp (10%) -> BROKEN_PEG_BLOCKED (fail-closed!)
});

export const SUPPORTED_CHAINS = Object.freeze({
  ethereum: Object.freeze({
    chainId: 1,
    chainName: "ethereum",
    nativeSymbol: "ETH",
    stablecoins: Object.freeze(["USDC", "USDT", "USDS", "DAI", "crvUSD", "USDe", "GHO", "BOLD"]),
    flashLoanSource: "MORPHO_BLUE_0BP",
    defaultGasUnits: 320_000n,
    defaultBaseFeeWei: 15_000_000_000n, // 15 gwei
    defaultPriorityFeeWei: 1_000_000_000n, // 1 gwei
    defaultNativeUsdMicro: 3_200n * USD_MICRO,
  }),
  hyperevm: Object.freeze({
    chainId: 999,
    chainName: "hyperevm",
    nativeSymbol: "HYPE",
    stablecoins: Object.freeze(["USDC", "USDT0", "feUSD", "USDH"]),
    flashLoanSource: "UNIV4_SINGLETON_0BP",
    defaultGasUnits: 350_000n,
    defaultBaseFeeWei: 200_000_000n, // 0.2 gwei
    defaultPriorityFeeWei: 50_000_000n,
    defaultNativeUsdMicro: 28n * USD_MICRO,
  }),
  avalanche: Object.freeze({
    chainId: 43114,
    chainName: "avalanche",
    nativeSymbol: "AVAX",
    stablecoins: Object.freeze(["USDC", "USDt", "AUSD"]),
    flashLoanSource: "BALANCER_VAULT_0BP",
    defaultGasUnits: 340_000n,
    defaultBaseFeeWei: 25_000_000_000n, // 25 nAVAX
    defaultPriorityFeeWei: 1_000_000_000n,
    defaultNativeUsdMicro: 36n * USD_MICRO,
  }),
  xlayer: Object.freeze({
    chainId: 196,
    chainName: "xlayer",
    nativeSymbol: "OKB",
    stablecoins: Object.freeze(["USDC", "USDT"]),
    flashLoanSource: "UNIV3_FLASH_SWAP",
    defaultGasUnits: 300_000n,
    defaultBaseFeeWei: 1_500_000_000n, // 1.5 gwei
    defaultPriorityFeeWei: 100_000_000n,
    defaultNativeUsdMicro: 52n * USD_MICRO,
  }),
  base: Object.freeze({
    chainId: 8453,
    chainName: "base",
    nativeSymbol: "ETH",
    stablecoins: Object.freeze(["USDC", "USDbC", "crvUSD"]),
    flashLoanSource: "MORPHO_BLUE_0BP",
    defaultGasUnits: 330_000n,
    defaultBaseFeeWei: 40_000_000n, // 0.04 gwei
    defaultPriorityFeeWei: 10_000_000n,
    defaultNativeUsdMicro: 3_200n * USD_MICRO,
  }),
  plasma: Object.freeze({
    chainId: 9745,
    chainName: "plasma",
    nativeSymbol: "XPL",
    stablecoins: Object.freeze(["USDT0", "USDe"]),
    flashLoanSource: "UNIV4_SINGLETON_0BP",
    defaultGasUnits: 300_000n,
    defaultBaseFeeWei: 100_000_000n,
    defaultPriorityFeeWei: 20_000_000n,
    defaultNativeUsdMicro: 2n * USD_MICRO,
  }),
  // Arbitrum One: the signer's IN_GAS model (the parent-chain data fee is bought as L2 gas, so eth_estimateGas and the
  // gas units carry it; no separate L1 fee). Static-spec defaults only: an onChain pool uses the live head's base fee.
  // 1.2M gas units leaves room for the L1 poster component; 0.02 gwei is twice the 0.01 gwei ArbOS minimum base fee.
  arbitrum: Object.freeze({
    chainId: 42161,
    chainName: "arbitrum",
    nativeSymbol: "ETH",
    stablecoins: Object.freeze(["USDC", "USDT0", "crvUSD"]),
    flashLoanSource: "MORPHO_BLUE_0BP",
    defaultGasUnits: 1_200_000n,
    defaultBaseFeeWei: 20_000_000n, // 0.02 gwei
    defaultPriorityFeeWei: 0n, // Arbitrum ignores the priority fee
    defaultNativeUsdMicro: 3_200n * USD_MICRO,
  }),
});

// ---------------------------------------------------------------------------------------------------------------
// 1. Exact BigInt CLMM 1bp Swap Math, PSM Fee Math & Depeg Stress Classifier
// ---------------------------------------------------------------------------------------------------------------

/**
 * Exact BigInt UniV3/V4 spot price (token0 priced in token1, scaled to 1e18 WAD) from sqrtPriceX96.
 * price0In1Wad = (sqrtPriceX96^2 * 10^(18 + dec0 - dec1)) / 2^192
 */
/** Token decimals that feed a price or a capacity: a missing value is refused, never defaulted. */
function reqDecimals(name, value) {
  if (value === undefined || value === null) throw new SafetyError("INVALID_INPUT", `${name} is required (token decimals are never assumed)`);
  return reqInt(name, typeof value === "bigint" ? Number(value) : value, { min: 0, max: 36 });
}

export function clmmSpotPriceFromSqrtX96(sqrtPriceX96, decimals0 = 6, decimals1 = 6) {
  reqPos("sqrtPriceX96", sqrtPriceX96, (1n << 160n) - 1n);
  reqInt("decimals0", decimals0, { min: 0, max: 36 });
  reqInt("decimals1", decimals1, { min: 0, max: 36 });
  const sq = sqrtPriceX96 * sqrtPriceX96;
  const shift = 18 + decimals0 - decimals1;
  if (shift >= 0) {
    return (sq * 10n ** BigInt(shift)) / Q192;
  }
  return sq / (Q192 * 10n ** BigInt(-shift));
}

/**
 * Exact BigInt single-active-band UniV3/V4 CLMM swap output (normalized 1e18 WAD units).
 *
 * Uses exact virtual reserves derived from active in-range liquidity L and spot price P = price0In1Wad:
 *   sqrtP = isqrt(P * WAD)      (1e18 WAD)
 *   x_v   = (L * WAD) / sqrtP   (virtual token0 reserve)
 *   y_v   = (L * sqrtP) / WAD   (virtual token1 reserve)
 *   For token0 -> token1 (zeroForOne=true):  dy = (y_v * dx_eff) / (x_v + dx_eff)
 *   For token1 -> token0 (zeroForOne=false): dx = (x_v * dy_eff) / (y_v + dy_eff)
 * where dx_eff = dx * (1_000_000 - feePips) / 1_000_000 (feePips = 100n for 1bp CLMM pools).
 */
export function clmmSwapOutWad({
  amountInWad,
  price0In1Wad,
  activeLiquidityWad,
  feePips = 100n,
  zeroForOne = true,
}) {
  reqBig("amountInWad", amountInWad);
  reqPos("price0In1Wad", price0In1Wad);
  reqPos("activeLiquidityWad", activeLiquidityWad);
  reqBig("feePips", feePips, { min: 0n, max: CLMM_FEE_DENOMINATOR - 1n });
  reqBool("zeroForOne", zeroForOne);

  if (amountInWad === 0n) return 0n;
  const effIn = (amountInWad * (CLMM_FEE_DENOMINATOR - feePips)) / CLMM_FEE_DENOMINATOR;
  if (effIn === 0n) return 0n;

  const sqrtPWad = isqrt(price0In1Wad * WAD);
  if (sqrtPWad <= 0n) throw new SafetyError("INVALID_INPUT", "sqrtPrice derived as zero");

  const xVirtual = (activeLiquidityWad * WAD) / sqrtPWad;
  const yVirtual = (activeLiquidityWad * sqrtPWad) / WAD;
  if (xVirtual <= 0n || yVirtual <= 0n) throw new SafetyError("INVALID_INPUT", "CLMM virtual reserve underflow");

  if (zeroForOne) {
    return (yVirtual * effIn) / (xVirtual + effIn);
  }
  return (xVirtual * effIn) / (yVirtual + effIn);
}

/** Spaced ticks read on each side of the current tick (64 x 1 bp = +-0.64 %); one Multicall3 chunk up to 74. */
export const CLMM_TICK_WINDOW_DEFAULT = 64;
export const CLMM_TICK_WINDOW_MAX = 512;
const V3_MIN_TICK = -887_272n;
const V3_MAX_TICK = 887_272n;

/**
 * One CLMM swap leg in WAD units. With a verified tick window (`clmm.multiTick`: raw sqrtPriceX96 + liquidity, current
 * tick, every initialized tick's liquidityNet between lowTick and highTick) the exact multi-tick quoter crosses ticks
 * and returns null past the verified window (fail closed). Without one: the single-band virtual-reserve model.
 *
 * W69 round 3 (P1-2): a V3 / V4 pool can sit exactly on an initialized tick T with `tick == T - 1` (a zeroForOne swap
 * that stopped on T has already crossed it). A oneForZero swap from there first re-crosses T at zero cost, so that
 * crossing is applied up front (liquidity += liquidityNet) and T is dropped from the list; a crossing that drives the
 * liquidity below 0 or above u128 refuses the pool. Any multi-tick input the exact quoter rejects refuses the pool with
 * a typed reason (CLMM_MULTI_TICK_INVALID) instead of an untyped RangeError, and a quote that throws returns null.
 */
export function makeClmmLegQuoteWad({ multiTick = null, price0In1Wad, activeLiquidityWad, feePips, zeroForOne, decimalsIn, decimalsOut }) {
  if (!multiTick) return (amountInWad) => clmmSwapOutWad({ amountInWad, price0In1Wad, activeLiquidityWad, feePips, zeroForOne });
  const cur = reqSignedBig("clmm.multiTick.tick", multiTick.tick, { min: V3_MIN_TICK, max: V3_MAX_TICK });
  const inScale = 10n ** BigInt(reqInt("clmm.decimalsIn", decimalsIn, { min: 0, max: 36 }));
  const outScale = 10n ** BigInt(reqInt("clmm.decimalsOut", decimalsOut, { min: 0, max: 36 }));
  let quote;
  try {
    const edge = zeroForOne ? multiTick.lowTick : multiTick.highTick;
    let ticks = (multiTick.ticks ?? [])
      .filter((t) => (zeroForOne ? t.tick <= cur && t.tick >= edge : t.tick > cur && t.tick <= edge))
      .sort((a, b) => (zeroForOne ? (a.tick > b.tick ? -1 : 1) : a.tick < b.tick ? -1 : 1))
      .map((t) => ({ tick: t.tick, liquidityNet: t.liquidityNet }));
    let liquidity = multiTick.liquidity;
    if (typeof liquidity !== "bigint" || liquidity < 0n || liquidity > MAX_U128) throw new RangeError("liquidity must be a u128 bigint");
    if (!zeroForOne && ticks.length > 0 && tickToSqrtPriceX96(ticks[0].tick) === BigInt(multiTick.sqrtPriceX96)) {
      liquidity += BigInt(ticks[0].liquidityNet);
      if (liquidity < 0n || liquidity > MAX_U128) throw new RangeError(`crossing boundary tick ${ticks[0].tick} drives liquidity out of u128 range`);
      ticks = ticks.slice(1);
    }
    quote = makeUniV4MultiTickQuote({
      sqrtPriceX96: multiTick.sqrtPriceX96, liquidity, zeroForOne, feePpm: feePips, ticks, sqrtPriceLimitX96: tickToSqrtPriceX96(edge),
    });
  } catch (e) {
    throw new SafetyError("CLMM_MULTI_TICK_INVALID", `CLMM multi-tick window refused (${zeroForOne ? "zeroForOne" : "oneForZero"}): ${errText(e, 120)}`);
  }
  return (amountInWad) => {
    try {
      const raw = (amountInWad * inScale) / WAD;
      if (raw === 0n) return 0n;
      const out = quote(raw);
      return out === null ? null : (out * WAD) / outScale;
    } catch {
      return null;
    }
  };
}

/** Compute exact BigInt deviation from $1.000000 peg in basis points (1e4 = 100%). */
export function computeDepegBp(priceWad) {
  reqPos("priceWad", priceWad);
  return (absBig(priceWad - WAD) * BPS) / WAD;
}

/**
 * Exact BigInt Depeg Stress Classifier with fail-closed hard circuit breaker.
 *
 * Regimes:
 *   - "QUIET_MICRO_ARB":      depegBp < moderateDislocationBp (default < 15 bp)
 *   - "MODERATE_DISLOCATION": moderateDislocationBp <= depegBp < depegPanicBp (default 15..99 bp)
 *   - "DEPEG_PANIC_ALERT":    depegPanicBp <= depegBp <= hardDepegCircuitBreakerBp (default 100..1000 bp)
 *   - "BROKEN_PEG_BLOCKED":   depegBp > hardDepegCircuitBreakerBp (default > 1000 bp / > 10% -> FAIL CLOSED!)
 */
export function classifyDepegStress(depegBp, thresholds = {}) {
  reqBig("depegBp", depegBp);
  const moderateDislocationBp = thresholds.moderateDislocationBp ?? DEFAULT_STRESS_THRESHOLDS.moderateDislocationBp;
  const depegPanicBp = thresholds.depegPanicBp ?? DEFAULT_STRESS_THRESHOLDS.depegPanicBp;
  const hardDepegCircuitBreakerBp = thresholds.hardDepegCircuitBreakerBp ?? DEFAULT_STRESS_THRESHOLDS.hardDepegCircuitBreakerBp;

  reqBig("moderateDislocationBp", moderateDislocationBp, { min: 1n, max: BPS });
  reqBig("depegPanicBp", depegPanicBp, { min: moderateDislocationBp, max: BPS });
  reqBig("hardDepegCircuitBreakerBp", hardDepegCircuitBreakerBp, { min: depegPanicBp, max: BPS });

  if (depegBp > hardDepegCircuitBreakerBp) {
    return {
      regime: DEPEG_REGIMES.BROKEN_PEG_BLOCKED,
      depegBp,
      blocked: true,
      severity: "CRITICAL",
      reason: `depeg ${depegBp}bp exceeds hard circuit breaker ${hardDepegCircuitBreakerBp}bp (possible insolvent/unbacked collateral)`,
    };
  }
  if (depegBp >= depegPanicBp) {
    return {
      regime: DEPEG_REGIMES.DEPEG_PANIC_ALERT,
      depegBp,
      blocked: false,
      severity: "HIGH",
      reason: `depeg ${depegBp}bp in panic alert band [${depegPanicBp}bp, ${hardDepegCircuitBreakerBp}bp]`,
    };
  }
  if (depegBp >= moderateDislocationBp) {
    return {
      regime: DEPEG_REGIMES.MODERATE_DISLOCATION,
      depegBp,
      blocked: false,
      severity: "MEDIUM",
      reason: `depeg ${depegBp}bp in moderate dislocation band [${moderateDislocationBp}bp, ${depegPanicBp}bp)`,
    };
  }
  return {
    regime: DEPEG_REGIMES.QUIET_MICRO_ARB,
    depegBp,
    blocked: false,
    severity: "LOW",
    reason: `quiet-day micro-depeg ${depegBp}bp (< ${moderateDislocationBp}bp)`,
  };
}

/**
 * Exact BigInt Protocol PSM swap calculation (1:1 par minus tin or tout fee in bps).
 *   - direction === "MINT_STABLE" (sell reserve gem -> mint protocol stablecoin): fee = tinBps
 *   - direction === "REDEEM_GEM"  (sell protocol stablecoin -> redeem reserve gem): fee = toutBps
 */
export function computePsmOutWad({ amountInWad, feeBps }) {
  reqBig("amountInWad", amountInWad);
  reqBps("feeBps", feeBps);
  const feeWad = ceilDiv(amountInWad * feeBps, BPS);
  const amountOutWad = amountInWad > feeWad ? amountInWad - feeWad : 0n;
  return { amountOutWad, feeWad };
}

function toBigField(name, v, def = undefined) {
  if (v === undefined || v === null) {
    if (def !== undefined) return def;
    throw new SafetyError("INVALID_INPUT", `${name} is required`);
  }
  if (typeof v === "bigint") return v;
  if (typeof v === "string" && /^-?\d+$/.test(v.trim())) return BigInt(v.trim());
  throw new SafetyError("INVALID_INPUT", `${name} must be a BigInt or integer string`);
}

function resolveGasUsdMicro(opp) {
  if (opp.gasCostUsdMicro !== undefined && opp.gasCostUsdMicro !== null) {
    return reqBig("gasCostUsdMicro", toBigField("gasCostUsdMicro", opp.gasCostUsdMicro));
  }
  const chainMeta = SUPPORTED_CHAINS[opp.chainName] ?? SUPPORTED_CHAINS.ethereum;
  return computeEip1559GasCostUsdMicro({
    gasUnits: toBigField("gasUnits", opp.gasUnits, chainMeta.defaultGasUnits),
    baseFeeWei: toBigField("baseFeeWei", opp.baseFeeWei, chainMeta.defaultBaseFeeWei),
    priorityFeeWei: toBigField("priorityFeeWei", opp.priorityFeeWei, chainMeta.defaultPriorityFeeWei),
    nativeTokenUsdMicro: toBigField("nativeTokenUsdMicro", opp.nativeTokenUsdMicro, chainMeta.defaultNativeUsdMicro),
    l1DataFeeUsdMicro: toBigField("l1DataFeeUsdMicro", opp.l1DataFeeUsdMicro, 0n),
  });
}

function flashFeeWad(sizeWad, flashLoanFeeBps) {
  if (flashLoanFeeBps === 0n) return 0n;
  return ceilDiv(sizeWad * flashLoanFeeBps, BPS);
}

/**
 * The live state an actionable plan was evaluated on, for the runner's multi-lender flash sizer: the chosen direction's
 * exact round trip `roundTripWad(sizeWad) -> outWad | null` (gross of any flash fee), the scanner's search bounds (the
 * owner's maxFlashUsdMicro and the venue depth caps; the sizer never searches above them), the gas inputs and the scan
 * block. Held off the plan object so status / events JSON never carries it.
 */
/** The plan's scan-block fields: { scanBlockNumber, scanBlockHash } of a hydrated row (null when not read on chain). */
const scanBlockFields = (opp) => ({
  scanBlockNumber: typeof opp?.scanBlockNumber === "bigint" ? opp.scanBlockNumber : null,
  scanBlockHash: typeof opp?.scanBlockHash === "string" ? opp.scanBlockHash : null,
});
const PLAN_SIZING_MODEL = new WeakMap();
export function getPlanSizingModel(plan) {
  return plan && typeof plan === "object" ? PLAN_SIZING_MODEL.get(plan) ?? null : null;
}
function recordSizingModel(plan, opp, roundTripWad, minSearchWad, maxSearchWad) {
  const chainMeta = SUPPORTED_CHAINS[opp.chainName] ?? SUPPORTED_CHAINS.ethereum;
  PLAN_SIZING_MODEL.set(plan, {
    roundTripWad,
    minSearchWad,
    maxSearchWad,
    gasUnits: toBigField("gasUnits", opp.gasUnits, chainMeta.defaultGasUnits),
    baseFeeWei: toBigField("baseFeeWei", opp.baseFeeWei, chainMeta.defaultBaseFeeWei),
    blockNumber: typeof opp.scanBlockNumber === "bigint" ? opp.scanBlockNumber : null,
    // W69: the scan block's hash (pinned on >= 2 providers when the client has them): lender reads and the armed
    // boundary's canonical-block proof (signerHeadGate) bind to it
    blockHash: typeof opp.scanBlockHash === "string" ? opp.scanBlockHash : null,
  });
}

// ---------------------------------------------------------------------------------------------------------------
// 2. Route A Evaluator: Curve StableSwap-NG <-> UniV3/V4 1bp CLMM Cross-Venue Arb
// ---------------------------------------------------------------------------------------------------------------
/**
 * Evaluate a zero-capital Curve StableSwap-NG <-> 1bp CLMM arbitrage opportunity in exact BigInt.
 * Automatically evaluates both swap directions (CURVE_TO_CLMM and CLMM_TO_CURVE) and finds the global
 * concave optimal flash-loan size via exact BigInt golden-section/ternary search.
 */
export function evaluateCurveClmmArb(opp, cfg = {}, nowMs = null) {
  const opportunityId = reqId("opportunityId", opp.opportunityId);
  const chainName = reqId("chainName", opp.chainName);
  const chainId = reqInt("chainId", opp.chainId, { min: 1 });
  const pairLabel = reqId("pair", opp.pair);
  const tokenA = reqId("tokenA", opp.tokenA);
  const tokenB = reqId("tokenB", opp.tokenB);

  const maxAgeMs = cfg.maxTelemetryAgeMs ?? 30_000;
  const stale = freshnessSkip(opp.timestampMs, nowMs, maxAgeMs);
  if (stale) {
    return {
      opportunityId,
      routeKind: "CURVE_CLMM_ARB",
      chainName,
      chainId,
      pair: pairLabel,
      status: "SKIPPED",
      actionable: false,
      regime: null,
      depegBp: null,
      skipReason: stale,
      plan: null,
    };
  }

  // Validate Curve StableSwap-NG inputs
  const curve = opp.curve;
  if (!curve || !Array.isArray(curve.xp)) {
    throw new SafetyError("INVALID_INPUT", `${opportunityId}: curve.xp is required`);
  }
  const xp = curve.xp.map((v, k) => reqPos(`curve.xp[${k}]`, toBigField(`curve.xp[${k}]`, v)));
  const amp = toBigField("curve.amp", curve.amp);
  const fee1e10 = toBigField("curve.fee1e10", curve.fee1e10, 1_000_000n);
  const offpegFeeMultiplier = toBigField("curve.offpegFeeMultiplier", curve.offpegFeeMultiplier, 0n);
  const idxA = reqInt("curve.idxA", curve.idxA ?? 0, { min: 0, max: xp.length - 1 });
  const idxB = reqInt("curve.idxB", curve.idxB ?? 1, { min: 0, max: xp.length - 1 });

  // Validate CLMM 1bp inputs
  const clmm = opp.clmm;
  if (!clmm) throw new SafetyError("INVALID_INPUT", `${opportunityId}: clmm params required`);
  const clmmPriceAInBWad = clmm.sqrtPriceX96 != null
    ? clmmSpotPriceFromSqrtX96(
        toBigField("clmm.sqrtPriceX96", clmm.sqrtPriceX96),
        reqDecimals("clmm.decimalsA", clmm.decimalsA ?? clmm.decimals0),
        reqDecimals("clmm.decimalsB", clmm.decimalsB ?? clmm.decimals1),
      )
    : reqPos("clmm.priceAInBWad", toBigField("clmm.priceAInBWad", clmm.priceAInBWad));
  const activeLiquidityWad = reqPos("clmm.activeLiquidityWad", toBigField("clmm.activeLiquidityWad", clmm.activeLiquidityWad));
  const clmmFeePips = reqBig("clmm.feePips", toBigField("clmm.feePips", clmm.feePips, 100n), {
    min: 0n,
    max: CLMM_FEE_DENOMINATOR - 1n,
  });
  // token A is the CLMM pool's token0 (priceAInB = price0In1): B -> A is oneForZero, A -> B is zeroForOne
  const clmmLeg = (zeroForOne) => makeClmmLegQuoteWad({
    multiTick: clmm.multiTick ?? null, price0In1Wad: clmmPriceAInBWad, activeLiquidityWad, feePips: clmmFeePips, zeroForOne,
    decimalsIn: zeroForOne ? clmm.decimalsA ?? clmm.decimals0 : clmm.decimalsB ?? clmm.decimals1,
    decimalsOut: zeroForOne ? clmm.decimalsB ?? clmm.decimals1 : clmm.decimalsA ?? clmm.decimals0,
  });
  const clmmBToA = clmmLeg(false);
  const clmmAToB = clmmLeg(true);

  // Compute exact StableSwap-NG invariant D and spot price
  const D = computeD(xp, amp);
  const curveSpotAInBWad = getSpotPriceWad(idxA, idxB, xp, amp, { D });

  // Worst depeg across venue quotes & optional external oracle reference peg prices (fail-closed)
  const depegCandidates = [
    computeDepegBp(curveSpotAInBWad),
    computeDepegBp(clmmPriceAInBWad),
  ];
  if (opp.tokenAPegPriceWad != null) depegCandidates.push(computeDepegBp(toBigField("tokenAPegPriceWad", opp.tokenAPegPriceWad)));
  if (opp.tokenBPegPriceWad != null) depegCandidates.push(computeDepegBp(toBigField("tokenBPegPriceWad", opp.tokenBPegPriceWad)));
  const worstDepegBp = maxBig(...depegCandidates);

  const stress = classifyDepegStress(worstDepegBp, cfg.stressThresholds);
  if (stress.blocked) {
    return {
      opportunityId,
      routeKind: "CURVE_CLMM_ARB",
      chainName,
      chainId,
      pair: pairLabel,
      status: "BLOCKED",
      actionable: false,
      regime: stress.regime,
      depegBp: worstDepegBp,
      skipReason: "BROKEN_PEG_CIRCUIT_BREAKER",
      stressReason: stress.reason,
      diagnostics: { curveSpotAInBWad, clmmPriceAInBWad, invariantD: D },
      plan: null,
    };
  }

  const minFlashUsdMicro = reqPos("minFlashUsdMicro", toBigField("minFlashUsdMicro", opp.minFlashUsdMicro, 10_000n * USD_MICRO));
  const maxFlashUsdMicro = reqPos("maxFlashUsdMicro", toBigField("maxFlashUsdMicro", opp.maxFlashUsdMicro, 2_000_000n * USD_MICRO));
  const flashLoanFeeBps = reqBps("flashLoanFeeBps", toBigField("flashLoanFeeBps", opp.flashLoanFeeBps, 0n));
  const flashLoanSource = opp.flashLoanSource ?? (SUPPORTED_CHAINS[chainName]?.flashLoanSource ?? "MORPHO_BLUE_0BP");

  // Cap search size so we never ask Curve for > 60% of its token reserve or > 50% of CLMM virtual depth
  const curveReserveCapWad = (minBig(xp[idxA], xp[idxB]) * 60n) / 100n;
  const clmmDepthCapWad = activeLiquidityWad / 2n;
  const maxSearchWad = minBig(maxFlashUsdMicro * WAD_TO_USD_MICRO, curveReserveCapWad, clmmDepthCapWad);
  const minSearchWad = minBig(minFlashUsdMicro * WAD_TO_USD_MICRO, maxSearchWad);
  const stepWad = maxBig(100n * WAD, (maxSearchWad - minSearchWad) / 10_000n);

  const curveDy = (idxIn, idxOut, dx) =>
    cfg.curveQuoteHook && typeof cfg.curveQuoteHook.quote === "function"
      ? cfg.curveQuoteHook.quote({ idxIn, idxOut, dx, xp, amp, fee1e10, offpegFeeMultiplier, D })
      : getDyDetailed(idxIn, idxOut, dx, xp, amp, fee1e10, offpegFeeMultiplier, { D });

  // Round trips in tokenA (null: a leg cannot fill the size, e.g. past the verified CLMM tick window)
  // Direction 1: Flash-borrow tokenA -> Curve (A->B) -> CLMM (B->A) -> repay tokenA
  const outCurveToClmm = (sizeWad) => {
    const leg1 = curveDy(idxA, idxB, sizeWad);
    return leg1.dy <= 0n ? null : clmmBToA(leg1.dy);
  };
  // Direction 2: Flash-borrow tokenA -> CLMM (A->B) -> Curve (B->A) -> repay tokenA
  const outClmmToCurve = (sizeWad) => {
    const leg1Out = clmmAToB(sizeWad);
    return leg1Out === null || leg1Out <= 0n ? null : curveDy(idxB, idxA, leg1Out).dy;
  };
  const profitOf = (outFn) => (sizeWad) => {
    const out = outFn(sizeWad);
    return out === null ? -sizeWad : out - sizeWad - flashFeeWad(sizeWad, flashLoanFeeBps);
  };
  const evalCurveToClmm = profitOf(outCurveToClmm);
  const evalClmmToCurve = profitOf(outClmmToCurve);

  const opt1 = findOptimalFlashSize(evalCurveToClmm, {
    minSize: minSearchWad,
    maxSize: maxSearchWad,
    stepSize: stepWad,
  });
  const opt2 = findOptimalFlashSize(evalClmmToCurve, {
    minSize: minSearchWad,
    maxSize: maxSearchWad,
    stepSize: stepWad,
  });

  const bestDir = opt1.maxProfit >= opt2.maxProfit ? "CURVE_TO_CLMM" : "CLMM_TO_CURVE";
  const best = opt1.maxProfit >= opt2.maxProfit ? opt1 : opt2;

  const grossProfitUsdMicro = best.maxProfit > 0n ? best.maxProfit / WAD_TO_USD_MICRO : 0n;
  const optimalFlashUsdMicro = best.optimalSize / WAD_TO_USD_MICRO;
  const gasCostUsdMicro = resolveGasUsdMicro(opp);
  const netProfitUsdMicro = grossProfitUsdMicro - gasCostUsdMicro;

  // Dynamic Curve fee diagnostic at optimal flash size
  let dynamicCurveFee1e10 = fee1e10;
  if (bestDir === "CURVE_TO_CLMM") {
    dynamicCurveFee1e10 = curveDy(idxA, idxB, best.optimalSize).dynamicFee1e10;
  } else {
    const leg1Out = clmmAToB(best.optimalSize);
    if (leg1Out !== null && leg1Out > 0n) dynamicCurveFee1e10 = curveDy(idxB, idxA, leg1Out).dynamicFee1e10;
  }

  const venueSpreadBp = (absBig(curveSpotAInBWad - clmmPriceAInBWad) * BPS) / WAD;
  const netMarginBps = optimalFlashUsdMicro > 0n && netProfitUsdMicro > 0n
    ? (netProfitUsdMicro * BPS) / optimalFlashUsdMicro
    : 0n;

  const minNetProfitUsdMicro = cfg.minNetProfitUsdMicro ?? 2n * USD_MICRO;
  const minNetMarginBps = cfg.minNetMarginBps ?? 0n;

  let skipReason = null;
  if (best.maxProfit <= 0n) skipReason = "NO_POSITIVE_SPREAD";
  else if (netProfitUsdMicro < minNetProfitUsdMicro) skipReason = "NET_PROFIT_BELOW_MIN";
  else if (netMarginBps < minNetMarginBps) skipReason = "NET_MARGIN_BELOW_MIN";

  const actionable = skipReason === null;
  const plan = actionable
    ? {
        kind: "ATOMIC_FLASH_ARB_PLAN",
        // W69: the scan block the plan was priced at (number + hash; null on offline rows): the armed boundary proves it
        // canonical on >= 2 signer providers (signerHeadGate) before anything is signed
        ...scanBlockFields(opp),
        routeKind: "CURVE_CLMM_ARB",
        dryRunOnly: true,
        opportunityId,
        chainName,
        chainId,
        pair: pairLabel,
        direction: bestDir,
        borrowToken: tokenA,
        intermediateToken: tokenB,
        flashLoanSource,
        flashLoanFeeBps,
        regime: stress.regime,
        severity: stress.severity,
        depegBp: worstDepegBp,
        venueSpreadBp,
        optimalFlashUsdMicro,
        optimalFlashUsd: formatScaled(optimalFlashUsdMicro, 6),
        grossProfitUsdMicro,
        gasCostUsdMicro,
        netProfitUsdMicro,
        netProfitUsd: formatScaled(netProfitUsdMicro, 6),
        netMarginBps,
        dynamicCurveFee1e10,
        curveSpotAInBWad,
        clmmPriceAInBWad,
        clmmQuoteModel: clmm.multiTick ? "MULTI_TICK" : "SINGLE_BAND",
      }
    : null;
  if (plan) recordSizingModel(plan, opp, bestDir === "CURVE_TO_CLMM" ? outCurveToClmm : outClmmToCurve, minSearchWad, maxSearchWad);

  return {
    opportunityId,
    routeKind: "CURVE_CLMM_ARB",
    chainName,
    chainId,
    pair: pairLabel,
    status: actionable ? "ACTIONABLE" : "SKIPPED",
    actionable,
    regime: stress.regime,
    depegBp: worstDepegBp,
    venueSpreadBp,
    skipReason,
    diagnostics: {
      bestDirection: bestDir,
      invariantD: D,
      curveSpotAInBWad,
      clmmPriceAInBWad,
      dynamicCurveFee1e10,
      optimalFlashUsdMicro,
      grossProfitUsdMicro,
      gasCostUsdMicro,
      netProfitUsdMicro,
      optimizerEvaluations: opt1.evaluations + opt2.evaluations,
    },
    plan,
  };
}

// ---------------------------------------------------------------------------------------------------------------
// 3. Route B Evaluator: Protocol PSM <-> DEX Depeg Arb (Sky LitePSM, GHO GSM, Bucket/Felix PSM)
// ---------------------------------------------------------------------------------------------------------------
/**
 * Evaluate a zero-capital Protocol PSM <-> DEX arbitrage opportunity in exact BigInt.
 *
 * Strictly enforces:
 *   - Broken-peg circuit breaker (> hardDepegCircuitBreakerBp, default 1000 bp) -> BLOCKED fail-closed
 *   - PSM frozen / seized state -> SKIPPED fail-closed (`PSM_PAUSED_OR_FROZEN`)
 *   - Direction-specific PSM cap:
 *       * REDEEM_VIA_PSM (buy discounted stable on DEX, redeem 1:1 - tout at PSM):
 *         hard-capped by min(psm.reserveAvailableUsdMicro, psm.redeemCapRemainingUsdMicro)
 *       * MINT_VIA_PSM (mint stable at PSM at 1:1 - tin, sell premium stable on DEX):
 *         hard-capped by psm.mintCapRemainingUsdMicro
 *   - Supports both Curve StableSwap-NG (`dex.kind === "curve_stableswap_ng"`) and UniV3/V4 CLMM (`dex.kind === "clmm_1bp"`) DEX legs!
 */
export function evaluatePsmDexArb(opp, cfg = {}, nowMs = null) {
  const opportunityId = reqId("opportunityId", opp.opportunityId);
  const chainName = reqId("chainName", opp.chainName);
  const chainId = reqInt("chainId", opp.chainId, { min: 1 });
  const pairLabel = reqId("pair", opp.pair);
  const protocolStable = reqId("protocolStable", opp.protocolStable);
  const reserveGem = reqId("reserveGem", opp.reserveGem);

  const maxAgeMs = cfg.maxTelemetryAgeMs ?? 30_000;
  const stale = freshnessSkip(opp.timestampMs, nowMs, maxAgeMs);
  if (stale) {
    return {
      opportunityId,
      routeKind: "PSM_DEX_ARB",
      chainName,
      chainId,
      pair: pairLabel,
      status: "SKIPPED",
      actionable: false,
      regime: null,
      depegBp: null,
      skipReason: stale,
      plan: null,
    };
  }

  const psm = opp.psm;
  const dex = opp.dex;
  if (!psm || !dex) throw new SafetyError("INVALID_INPUT", `${opportunityId}: both psm and dex configs are required`);

  const psmProtocol = reqId("psm.protocol", psm.protocol);
  const tinBps = reqBps("psm.tinBps", toBigField("psm.tinBps", psm.tinBps, 0n));
  const toutBps = reqBps("psm.toutBps", toBigField("psm.toutBps", psm.toutBps, 0n));
  const reserveAvailableUsdMicro = reqBig(
    "psm.reserveAvailableUsdMicro",
    toBigField("psm.reserveAvailableUsdMicro", psm.reserveAvailableUsdMicro),
  );
  const redeemCapRemainingUsdMicro = reqBig(
    "psm.redeemCapRemainingUsdMicro",
    toBigField("psm.redeemCapRemainingUsdMicro", psm.redeemCapRemainingUsdMicro, reserveAvailableUsdMicro),
  );
  const mintCapRemainingUsdMicro = reqBig(
    "psm.mintCapRemainingUsdMicro",
    toBigField("psm.mintCapRemainingUsdMicro", psm.mintCapRemainingUsdMicro, 0n),
  );
  const psmFrozen = Boolean(psm.frozen || psm.seized);

  // Build exact BigInt DEX quote closures:
  //   gemToStable(gemInWad) -> protocolStableOutWad
  //   stableToGem(stableInWad) -> reserveGemOutWad
  let dexStablePriceInGemWad;
  let dexLiquidityCapWad;
  let dexGemToStable;
  let dexStableToGem;
  let dexInvariantD = null;

  if (dex.kind === "curve_stableswap_ng") {
    const xp = dex.xp.map((v, k) => reqPos(`dex.xp[${k}]`, toBigField(`dex.xp[${k}]`, v)));
    const amp = toBigField("dex.amp", dex.amp);
    const fee1e10 = toBigField("dex.fee1e10", dex.fee1e10, 1_000_000n);
    const offpegFeeMultiplier = toBigField("dex.offpegFeeMultiplier", dex.offpegFeeMultiplier, 0n);
    const idxStable = reqInt("dex.idxStable", dex.idxStable ?? 0, { min: 0, max: xp.length - 1 });
    const idxGem = reqInt("dex.idxGem", dex.idxGem ?? 1, { min: 0, max: xp.length - 1 });
    dexInvariantD = computeD(xp, amp);
    dexStablePriceInGemWad = getSpotPriceWad(idxStable, idxGem, xp, amp, { D: dexInvariantD });
    dexLiquidityCapWad = (minBig(xp[idxStable], xp[idxGem]) * 60n) / 100n;
    const curveDy = (idxIn, idxOut, dx) =>
      cfg.curveQuoteHook && typeof cfg.curveQuoteHook.quote === "function"
        ? cfg.curveQuoteHook.quote({ idxIn, idxOut, dx, xp, amp, fee1e10, offpegFeeMultiplier, D: dexInvariantD }).dy
        : getDyDetailed(idxIn, idxOut, dx, xp, amp, fee1e10, offpegFeeMultiplier, { D: dexInvariantD }).dy;
    dexGemToStable = (gemInWad) => curveDy(idxGem, idxStable, gemInWad);
    dexStableToGem = (stableInWad) => curveDy(idxStable, idxGem, stableInWad);
  } else if (dex.kind === "clmm_1bp") {
    // priceStableInGemWad = price of 1 protocolStable in reserveGem (e.g. 0.995e18 when stable trades at 50bp discount)
    if (dex.sqrtPriceX96 != null) {
      // sqrtPriceX96 prices token0 in token1. When the stable is token1 (stableIsToken0 === false: USDS / crvUSD against
      // USDC on Ethereum) the pool price is gem-in-stable and is inverted; the single-band swap math below is symmetric
      // under that relabeling. Passing swapped decimals instead read a 38 bp discount as a 1e42 price (false broken peg).
      // P2-3: decimals come from decimalsStable / decimalsGem or, as the on-chain hydration maps them, from decimals0 /
      // decimals1 by stableIsToken0. Neither form supplied is refused: an assumed 18 / 6 misprices every other pair.
      const stableIsToken0 = dex.stableIsToken0 !== false;
      const decStable = reqDecimals("dex.decimalsStable", dex.decimalsStable ?? (stableIsToken0 ? dex.decimals0 : dex.decimals1));
      const decGem = reqDecimals("dex.decimalsGem", dex.decimalsGem ?? (stableIsToken0 ? dex.decimals1 : dex.decimals0));
      const price0In1Wad = clmmSpotPriceFromSqrtX96(toBigField("dex.sqrtPriceX96", dex.sqrtPriceX96), stableIsToken0 ? decStable : decGem, stableIsToken0 ? decGem : decStable);
      dexStablePriceInGemWad = stableIsToken0 ? price0In1Wad : (WAD * WAD) / reqPos("dex.price0In1Wad", price0In1Wad);
    } else {
      dexStablePriceInGemWad = reqPos("dex.priceStableInGemWad", toBigField("dex.priceStableInGemWad", dex.priceStableInGemWad));
    }
    const activeLiquidityWad = reqPos("dex.activeLiquidityWad", toBigField("dex.activeLiquidityWad", dex.activeLiquidityWad));
    const feePips = reqBig("dex.feePips", toBigField("dex.feePips", dex.feePips, 100n), {
      min: 0n,
      max: CLMM_FEE_DENOMINATOR - 1n,
    });
    dexLiquidityCapWad = activeLiquidityWad / 2n;
    // Single band: relabelled token0 = protocolStable, so gemToStable is zeroForOne=false and stableToGem is true. Multi
    // tick runs on the real pool orientation: with the stable as token1, gem -> stable is zeroForOne. A leg past the
    // verified tick window quotes 0 (an unprofitable size).
    const stableIsToken0 = dex.stableIsToken0 !== false;
    // W69 round 3 (P2-3): the multi-tick leg takes the same resolved decimals as the price above (decimalsStable /
    // decimalsGem, else decimals0 / decimals1 by stableIsToken0), never only the first form.
    const legDecStable = dex.decimalsStable ?? (stableIsToken0 ? dex.decimals0 : dex.decimals1);
    const legDecGem = dex.decimalsGem ?? (stableIsToken0 ? dex.decimals1 : dex.decimals0);
    const leg = (stableIn) => {
      const q = makeClmmLegQuoteWad({
        multiTick: dex.multiTick ?? null, price0In1Wad: dexStablePriceInGemWad, activeLiquidityWad, feePips,
        zeroForOne: dex.multiTick ? stableIn === stableIsToken0 : stableIn,
        decimalsIn: stableIn ? legDecStable : legDecGem, decimalsOut: stableIn ? legDecGem : legDecStable,
      });
      return (amountInWad) => q(amountInWad) ?? 0n;
    };
    dexGemToStable = leg(false);
    dexStableToGem = leg(true);
  } else {
    throw new SafetyError("INVALID_INPUT", `${opportunityId}: unsupported dex.kind '${String(dex.kind)}'`);
  }

  // Depeg classification & hard broken-peg circuit breaker (fail-closed BEFORE any sizing!)
  const depegCandidates = [computeDepegBp(dexStablePriceInGemWad)];
  if (opp.oracleStablePriceWad != null) {
    depegCandidates.push(computeDepegBp(toBigField("oracleStablePriceWad", opp.oracleStablePriceWad)));
  }
  const worstDepegBp = maxBig(...depegCandidates);
  const stress = classifyDepegStress(worstDepegBp, cfg.stressThresholds);

  if (stress.blocked) {
    return {
      opportunityId,
      routeKind: "PSM_DEX_ARB",
      chainName,
      chainId,
      pair: pairLabel,
      psmProtocol,
      status: "BLOCKED",
      actionable: false,
      regime: stress.regime,
      depegBp: worstDepegBp,
      skipReason: "BROKEN_PEG_CIRCUIT_BREAKER",
      stressReason: stress.reason,
      diagnostics: { dexStablePriceInGemWad, psmFrozen },
      plan: null,
    };
  }

  if (psmFrozen) {
    return {
      opportunityId,
      routeKind: "PSM_DEX_ARB",
      chainName,
      chainId,
      pair: pairLabel,
      psmProtocol,
      status: "SKIPPED",
      actionable: false,
      regime: stress.regime,
      depegBp: worstDepegBp,
      skipReason: "PSM_PAUSED_OR_FROZEN",
      diagnostics: { dexStablePriceInGemWad, psmFrozen },
      plan: null,
    };
  }

  const minFlashUsdMicro = reqPos("minFlashUsdMicro", toBigField("minFlashUsdMicro", opp.minFlashUsdMicro, 5_000n * USD_MICRO));
  const maxFlashUsdMicro = reqPos("maxFlashUsdMicro", toBigField("maxFlashUsdMicro", opp.maxFlashUsdMicro, 2_000_000n * USD_MICRO));
  const flashLoanFeeBps = reqBps("flashLoanFeeBps", toBigField("flashLoanFeeBps", opp.flashLoanFeeBps, 0n));
  const flashLoanSource = opp.flashLoanSource ?? (SUPPORTED_CHAINS[chainName]?.flashLoanSource ?? "MORPHO_BLUE_0BP");

  // Determine direction from DEX spot price vs $1.00 par:
  //   - dexStablePriceInGemWad < WAD: protocolStable trades at DISCOUNT -> REDEEM_VIA_PSM
  //     (Flash-borrow reserveGem -> buy cheap protocolStable on DEX -> redeem at PSM for reserveGem minus tout -> repay)
  //   - dexStablePriceInGemWad > WAD: protocolStable trades at PREMIUM -> MINT_VIA_PSM
  //     (Flash-borrow reserveGem -> mint protocolStable at PSM minus tin -> sell expensive protocolStable on DEX -> repay)
  const isDiscount = dexStablePriceInGemWad < WAD;
  const direction = isDiscount ? "REDEEM_VIA_PSM" : "MINT_VIA_PSM";

  // LitePSM HALTED sentinel (tin/tout == 2^256-1): that direction is switched off on chain.
  if ((isDiscount && psm.redeemHalted === true) || (!isDiscount && psm.mintHalted === true)) {
    return {
      opportunityId,
      routeKind: "PSM_DEX_ARB",
      chainName,
      chainId,
      pair: pairLabel,
      psmProtocol,
      status: "SKIPPED",
      actionable: false,
      regime: stress.regime,
      depegBp: worstDepegBp,
      skipReason: isDiscount ? "PSM_REDEEM_HALTED" : "PSM_MINT_HALTED",
      diagnostics: { direction, dexStablePriceInGemWad },
      plan: null,
    };
  }

  // Hard PSM cap enforcement!
  const effectivePsmCapUsdMicro = isDiscount
    ? minBig(reserveAvailableUsdMicro, redeemCapRemainingUsdMicro)
    : mintCapRemainingUsdMicro;

  if (effectivePsmCapUsdMicro === 0n) {
    return {
      opportunityId,
      routeKind: "PSM_DEX_ARB",
      chainName,
      chainId,
      pair: pairLabel,
      psmProtocol,
      status: "SKIPPED",
      actionable: false,
      regime: stress.regime,
      depegBp: worstDepegBp,
      skipReason: isDiscount ? "PSM_RESERVE_EXHAUSTED" : "PSM_MINT_CAP_EXHAUSTED",
      diagnostics: {
        direction,
        dexStablePriceInGemWad,
        effectivePsmCapUsdMicro,
      },
      plan: null,
    };
  }

  // Note: for REDEEM_VIA_PSM, the PSM pays out `gemOut <= effectivePsmCap`. Since stable trades near $1 (within 10%),
  // we also enforce the exact output cap INSIDE the profit closure so output NEVER exceeds effectivePsmCapWad!
  const effectivePsmCapWad = effectivePsmCapUsdMicro * WAD_TO_USD_MICRO;
  const maxSearchWad = minBig(maxFlashUsdMicro * WAD_TO_USD_MICRO, effectivePsmCapWad, dexLiquidityCapWad);
  const minSearchWad = minBig(minFlashUsdMicro * WAD_TO_USD_MICRO, maxSearchWad);
  const stepWad = maxBig(100n * WAD, (maxSearchWad - minSearchWad) / 10_000n);

  const evalPsmArb = (sizeWad) => {
    if (isDiscount) {
      // Flash-borrow `sizeWad` of reserveGem -> buy discounted protocolStable on DEX -> redeem at PSM for reserveGem
      const stableBoughtWad = dexGemToStable(sizeWad);
      if (stableBoughtWad <= 0n) return -sizeWad;
      const { amountOutWad: uncappedGemOutWad } = computePsmOutWad({ amountInWad: stableBoughtWad, feeBps: toutBps });
      // Hard PSM liquidity cap: if redeeming this much stable exceeds PSM pocket liquidity, penalize/cap strictly!
      if (uncappedGemOutWad > effectivePsmCapWad) {
        // Return a strictly decreasing penalty above the cap so concave search backs off to exact cap boundary!
        const excess = uncappedGemOutWad - effectivePsmCapWad;
        return effectivePsmCapWad - sizeWad - flashFeeWad(sizeWad, flashLoanFeeBps) - excess * 2n;
      }
      return uncappedGemOutWad - sizeWad - flashFeeWad(sizeWad, flashLoanFeeBps);
    }
    // MINT_VIA_PSM: Flash-borrow `sizeWad` of reserveGem (<= mintCap) -> mint stable via PSM -> sell on DEX
    if (sizeWad > effectivePsmCapWad) {
      return -sizeWad;
    }
    const { amountOutWad: mintedStableWad } = computePsmOutWad({ amountInWad: sizeWad, feeBps: tinBps });
    if (mintedStableWad <= 0n) return -sizeWad;
    const gemSoldWad = dexStableToGem(mintedStableWad);
    return gemSoldWad - sizeWad - flashFeeWad(sizeWad, flashLoanFeeBps);
  };
  // Round trip in reserveGem for the flash sizer (null above the PSM cap or when a leg cannot fill)
  const outPsmArb = (sizeWad) => {
    if (isDiscount) {
      const stableBoughtWad = dexGemToStable(sizeWad);
      if (stableBoughtWad <= 0n) return null;
      const { amountOutWad } = computePsmOutWad({ amountInWad: stableBoughtWad, feeBps: toutBps });
      return amountOutWad > effectivePsmCapWad ? null : amountOutWad;
    }
    if (sizeWad > effectivePsmCapWad) return null;
    const { amountOutWad: mintedStableWad } = computePsmOutWad({ amountInWad: sizeWad, feeBps: tinBps });
    const out = mintedStableWad > 0n ? dexStableToGem(mintedStableWad) : 0n;
    return out > 0n ? out : null;
  };

  // Seed cap-aware boundary probes (especially for REDEEM_VIA_PSM where gemOut = stableBought * (1-tout) <= cap)
  const capBoundaryInputWad = isDiscount
    ? (effectivePsmCapWad * dexStablePriceInGemWad) / WAD
    : effectivePsmCapWad;
  const opt = findOptimalFlashSize(evalPsmArb, {
    minSize: minSearchWad,
    maxSize: maxSearchWad,
    stepSize: stepWad,
    probePoints: [capBoundaryInputWad, (capBoundaryInputWad * 99n) / 100n, effectivePsmCapWad],
  });

  // Verify final optimal size strictly respects PSM cap with zero overflow
  let optimalFlashWad = opt.optimalSize;
  let grossProfitWad = opt.maxProfit;
  let psmVolumeUsedWad = optimalFlashWad;
  if (isDiscount) {
    const stableBought = dexGemToStable(optimalFlashWad);
    const { amountOutWad } = computePsmOutWad({ amountInWad: stableBought, feeBps: toutBps });
    psmVolumeUsedWad = amountOutWad;
    if (amountOutWad > effectivePsmCapWad) {
      // Scale back strictly below cap
      optimalFlashWad = (optimalFlashWad * effectivePsmCapWad) / amountOutWad;
      if (optimalFlashWad > 0n) {
        const sb2 = dexGemToStable(optimalFlashWad);
        const { amountOutWad: out2 } = computePsmOutWad({ amountInWad: sb2, feeBps: toutBps });
        psmVolumeUsedWad = out2;
        grossProfitWad = out2 - optimalFlashWad - flashFeeWad(optimalFlashWad, flashLoanFeeBps);
      } else {
        grossProfitWad = 0n;
        psmVolumeUsedWad = 0n;
      }
    }
  }

  const optimalFlashUsdMicro = optimalFlashWad / WAD_TO_USD_MICRO;
  const psmVolumeUsedUsdMicro = psmVolumeUsedWad / WAD_TO_USD_MICRO;
  const psmCapClamped = psmVolumeUsedUsdMicro >= (effectivePsmCapUsdMicro * 98n) / 100n;
  const grossProfitUsdMicro = grossProfitWad > 0n ? grossProfitWad / WAD_TO_USD_MICRO : 0n;
  const gasCostUsdMicro = resolveGasUsdMicro(opp);
  const netProfitUsdMicro = grossProfitUsdMicro - gasCostUsdMicro;

  const netMarginBps = optimalFlashUsdMicro > 0n && netProfitUsdMicro > 0n
    ? (netProfitUsdMicro * BPS) / optimalFlashUsdMicro
    : 0n;

  const minNetProfitUsdMicro = cfg.minNetProfitUsdMicro ?? 2n * USD_MICRO;
  const minNetMarginBps = cfg.minNetMarginBps ?? 0n;

  let skipReason = null;
  if (grossProfitWad <= 0n) skipReason = "NO_POSITIVE_SPREAD";
  else if (netProfitUsdMicro < minNetProfitUsdMicro) skipReason = "NET_PROFIT_BELOW_MIN";
  else if (netMarginBps < minNetMarginBps) skipReason = "NET_MARGIN_BELOW_MIN";

  const actionable = skipReason === null;
  const plan = actionable
    ? {
        kind: "ATOMIC_FLASH_PSM_PLAN",
        // W69: the scan block the plan was priced at (number + hash; null on offline rows): the armed boundary proves it
        // canonical on >= 2 signer providers (signerHeadGate) before anything is signed
        ...scanBlockFields(opp),
        routeKind: "PSM_DEX_ARB",
        dryRunOnly: true,
        opportunityId,
        chainName,
        chainId,
        pair: pairLabel,
        psmProtocol,
        direction,
        borrowToken: reserveGem,
        protocolStable,
        dexKind: dex.kind,
        flashLoanSource,
        flashLoanFeeBps,
        psmFeeBps: isDiscount ? toutBps : tinBps,
        psmCapUsdMicro: effectivePsmCapUsdMicro,
        psmVolumeUsedUsdMicro,
        psmCapClamped,
        regime: stress.regime,
        severity: stress.severity,
        depegBp: worstDepegBp,
        dexStablePriceInGemWad,
        optimalFlashUsdMicro,
        optimalFlashUsd: formatScaled(optimalFlashUsdMicro, 6),
        grossProfitUsdMicro,
        gasCostUsdMicro,
        netProfitUsdMicro,
        netProfitUsd: formatScaled(netProfitUsdMicro, 6),
        netMarginBps,
        ...(dex.kind === "clmm_1bp" ? { clmmQuoteModel: dex.multiTick ? "MULTI_TICK" : "SINGLE_BAND" } : {}),
      }
    : null;
  if (plan) recordSizingModel(plan, opp, outPsmArb, minSearchWad, maxSearchWad);

  return {
    opportunityId,
    routeKind: "PSM_DEX_ARB",
    chainName,
    chainId,
    pair: pairLabel,
    psmProtocol,
    status: actionable ? "ACTIONABLE" : "SKIPPED",
    actionable,
    regime: stress.regime,
    depegBp: worstDepegBp,
    skipReason,
    diagnostics: {
      direction,
      dexKind: dex.kind,
      dexStablePriceInGemWad,
      dexInvariantD,
      psmFeeBps: isDiscount ? toutBps : tinBps,
      effectivePsmCapUsdMicro,
      psmVolumeUsedUsdMicro,
      psmCapClamped,
      optimalFlashUsdMicro,
      grossProfitUsdMicro,
      gasCostUsdMicro,
      netProfitUsdMicro,
      optimizerEvaluations: opt.evaluations,
    },
    plan,
  };
}

/** Dispatch evaluator by `routeKind` ("CURVE_CLMM_ARB" | "PSM_DEX_ARB"). */
export function evaluateOpportunity(opp, cfg = {}, nowMs = null) {
  if (!opp || typeof opp !== "object") throw new SafetyError("INVALID_INPUT", "opportunity must be an object");
  if (opp.routeKind === "CURVE_CLMM_ARB") return evaluateCurveClmmArb(opp, cfg, nowMs);
  if (opp.routeKind === "PSM_DEX_ARB") return evaluatePsmDexArb(opp, cfg, nowMs);
  throw new SafetyError("INVALID_INPUT", `unknown routeKind '${String(opp.routeKind)}'`);
}

// ---------------------------------------------------------------------------------------------------------------
// 4. Read-only On-Chain Multicall3 Fetchers (Curve StableSwap-NG, UniV3/V4 CLMM, Protocol PSM)
// ---------------------------------------------------------------------------------------------------------------
export async function fetchCurvePoolOnChain(rpc, poolCfg) {
  const addr = reqAddress("curve.poolAddress", poolCfg.poolAddress);
  const res = await callMany(rpc, [
    { target: addr, fn: FN_CURVE_A_PRECISE },
    { target: addr, fn: FN_CURVE_FEE },
    { target: addr, fn: FN_CURVE_OFFPEG_FEE_MULT },
    { target: addr, fn: FN_CURVE_GET_BALANCES },
    { target: addr, fn: FN_CURVE_STORED_RATES },
  ]);
  if (!res[0].ok || !res[1].ok || !res[3].ok) {
    throw new SafetyError("RPC_POOL_READ_FAILED", `Curve StableSwap-NG read failed for ${addr}`);
  }
  const amp = res[0].value[0];
  const fee1e10 = res[1].value[0];
  // A failed offpeg_fee_multiplier() read is not 0 (that understates the off-peg fee of an NG pool): a pre-NG pool
  // without the method must say so in config (offpegFeeMultiplier: 0).
  if (!res[2].ok && (poolCfg.offpegFeeMultiplier === undefined || poolCfg.offpegFeeMultiplier === null)) {
    throw new SafetyError("RPC_POOL_READ_FAILED", `Curve offpeg_fee_multiplier() unreadable for ${addr} and offpegFeeMultiplier is not configured (fail closed; a pre-NG pool without the method sets offpegFeeMultiplier: 0)`);
  }
  const cfgOffpeg = poolCfg.offpegFeeMultiplier;
  const offpegFeeMultiplier = res[2].ok
    ? res[2].value[0]
    : reqBig("curve.offpegFeeMultiplier", typeof cfgOffpeg === "number" ? BigInt(reqInt("curve.offpegFeeMultiplier", cfgOffpeg)) : toBigField("curve.offpegFeeMultiplier", cfgOffpeg), { min: 0n });
  const rawBalances = res[3].value[0];
  const storedRates = res[4].ok ? res[4].value[0] : null;
  const xp = rawBalances.map((b, k) => {
    if (storedRates && storedRates[k] > 0n) return (b * storedRates[k]) / WAD;
    // No stored rate (pre-NG pool or a zero rate): the coin's decimals must be configured. Never assume 18: a 6-decimal
    // USDC / USDT balance read as 18 is 10^12 too small and shows up as a false broken peg.
    const dec = Array.isArray(poolCfg.decimals) ? poolCfg.decimals[k] : undefined;
    if (!Number.isSafeInteger(dec)) {
      throw new SafetyError("RPC_POOL_READ_FAILED", `Curve stored_rates() unreadable for ${addr} and decimals[${k}] is not configured (fail closed)`);
    }
    return scaleTokenAmount(b, dec, 18);
  });
  return { xp, amp, fee1e10, offpegFeeMultiplier };
}

/** Sky LitePSM `HALTED = type(uint256).max` sentinel for `tin` / `tout` (that direction is switched off). */
export const LITE_PSM_HALTED = 2n ** 256n - 1n;
const FN_POOL_TOKEN0 = defineFn("token0()", [], ["address"]);
const FN_POOL_TOKEN1 = defineFn("token1()", [], ["address"]);
const FN_TICK_SPACING = defineFn("tickSpacing()", [], ["int24"]);
const FN_TICKS = defineFn("ticks(int24)", ["int24"], ["uint128", "int128"]); // (liquidityGross, liquidityNet, ...)
/** Scan-block readers for pinning a CLMM tick window: Multicall3 block.number, or ArbSys (Arbitrum's block.number is L1). */
const FN_MC3_BLOCK_NUMBER = defineFn("getBlockNumber()", [], ["uint256"]);
const FN_ARB_BLOCK_NUMBER = defineFn("arbBlockNumber()", [], ["uint256"]);
export const ARBSYS_ADDRESS = "0x0000000000000000000000000000000000000064";
const ARBITRUM_CHAIN_IDS = new Set([42161, 42170]);
const CLMM_DECIMALS_CACHE = new WeakMap(); // rpc client -> Map(pool address -> [decimals0, decimals1])

/**
 * Convert an on-chain PSM fee WAD (`tin` / `tout`) to bps, fail closed:
 *   - unreadable read -> throws `RPC_PSM_FEE_READ_FAILED` (never defaults to a 0 bp fee);
 *   - `HALTED` sentinel (`2^256 - 1`) -> `{ halted: true }` (direction disabled);
 *   - any other value above 100 % -> throws `PSM_FEE_OUT_OF_RANGE`.
 * Non-halted fees are rounded UP to whole bps (conservative).
 */
export function psmFeeWadToBps(row, label) {
  if (!row?.ok || typeof row.value?.[0] !== "bigint") {
    throw new SafetyError("RPC_PSM_FEE_READ_FAILED", `PSM ${label} read failed (fail closed; never assumed 0)`);
  }
  const wad = row.value[0];
  if (wad === LITE_PSM_HALTED) return { halted: true, bps: BPS - 1n, wad };
  if (wad > WAD) throw new SafetyError("PSM_FEE_OUT_OF_RANGE", `PSM ${label}=${wad} exceeds 100%`);
  const bps = ceilDiv(wad * BPS, WAD);
  return { halted: false, bps: bps >= BPS ? BPS - 1n : bps, wad };
}

/**
 * W69 round 3 (P2-4): with the multi-tick model on, round trip 1 also reads the block it executed in (Multicall3
 * getBlockNumber(), or ArbSys.arbBlockNumber() on Arbitrum, whose EVM block.number is the L1 number) and every ticks()
 * chunk is read AT that block, so slot0 / liquidity and the tick window are one block's state. An unreadable block
 * number, or a failed pinned read, refuses the pool (never falls back to "latest").
 */
export async function fetchClmmPoolOnChain(rpc, poolCfg, { chainId = null } = {}) {
  const addr = reqAddress("clmm.poolAddress", poolCfg.poolAddress);
  const multiTickOn = poolCfg.multiTick !== false;
  const cid = Number.isSafeInteger(chainId) ? chainId : Number.isSafeInteger(rpc?.chainId) ? rpc.chainId : null;
  const blockRead = ARBITRUM_CHAIN_IDS.has(cid) ? { target: ARBSYS_ADDRESS, fn: FN_ARB_BLOCK_NUMBER } : { target: MULTICALL3_ADDRESS, fn: FN_MC3_BLOCK_NUMBER };
  const res = await callMany(rpc, [
    { target: addr, fn: FN_SLOT0 },
    { target: addr, fn: FN_LIQUIDITY },
    { target: addr, fn: FN_FEE },
    ...(multiTickOn ? [{ target: addr, fn: FN_TICK_SPACING }, blockRead] : []),
  ]);
  if (!res[0].ok || !res[1].ok) {
    throw new SafetyError("RPC_POOL_READ_FAILED", `CLMM pool read failed for ${addr}`);
  }
  // Multi-tick: every spaced tick within +-tickWindow of the current one (one more round trip). A pool without the V3
  // tickSpacing() getter keeps the single-band model; a failed tick read refuses the pool (never a guessed liquidity).
  let multiTick = null;
  if (multiTickOn && res[3]?.ok && res[3].value[0] > 0n) {
    const pinned = res[4]?.ok ? res[4].value[0] : null;
    if (typeof pinned !== "bigint" || pinned <= 0n) {
      throw new SafetyError("RPC_POOL_READ_FAILED", `CLMM scan block unreadable for ${addr}: the tick window cannot be pinned to slot0's block`);
    }
    const spacing = res[3].value[0];
    const tick = res[0].value[1];
    const window = BigInt(reqInt("clmm.tickWindow", poolCfg.tickWindow ?? CLMM_TICK_WINDOW_DEFAULT, { min: 1, max: CLMM_TICK_WINDOW_MAX }));
    const lower = tick - (((tick % spacing) + spacing) % spacing);
    const ticks = [];
    for (let k = -window; k <= window; k++) {
      const t = lower + k * spacing;
      if (t >= V3_MIN_TICK && t <= V3_MAX_TICK) ticks.push(t);
    }
    let rows;
    try {
      rows = await callMany(rpc, ticks.map((t) => ({ target: addr, fn: FN_TICKS, args: [t] })), { blockTag: toQuantity(pinned) });
    } catch (e) {
      throw new SafetyError("RPC_POOL_READ_FAILED", `CLMM ticks() read at block ${pinned} failed for ${addr}: ${errText(e, 80)}`);
    }
    if (rows.some((r) => !r.ok)) throw new SafetyError("RPC_POOL_READ_FAILED", `CLMM ticks() read failed for ${addr}`);
    multiTick = {
      sqrtPriceX96: res[0].value[0], liquidity: res[1].value[0], tick, spacing, lowTick: ticks[0], highTick: ticks[ticks.length - 1], blockNumber: pinned,
      ticks: ticks.map((t, i) => ({ tick: t, liquidityGross: rows[i].value[0], liquidityNet: rows[i].value[1] })).filter((t) => t.liquidityGross > 0n),
    };
  }
  const sqrtPriceX96 = res[0].value[0];
  const rawLiquidity = res[1].value[0];
  // A failed fee() read is not 1 bp: only an explicitly configured feePips stands in for it.
  if (!res[2].ok && (poolCfg.feePips === undefined || poolCfg.feePips === null)) {
    throw new SafetyError("RPC_POOL_READ_FAILED", `CLMM fee() unreadable for ${addr} and feePips is not configured (fail closed)`);
  }
  // The configured stand-in is parsed strictly: BigInt("") and BigInt("   ") are 0n (a free swap), and -100 is a
  // negative fee. An empty, whitespace, non-integer, negative or >= 100 % feePips refuses the pool (INVALID_INPUT).
  const cfgFee = poolCfg.feePips;
  const feePips = res[2].ok
    ? res[2].value[0]
    : reqBig("clmm.feePips", typeof cfgFee === "number" ? BigInt(reqInt("clmm.feePips", cfgFee)) : toBigField("clmm.feePips", cfgFee), { min: 0n, max: CLMM_FEE_DENOMINATOR - 1n });
  // Wave 58: never assume 6/6 decimals (USDS / DAI / GHO / USDe are 18-decimal stables). Use explicit config or
  // read token0()/token1().decimals() on chain; unreadable decimals fail closed.
  let dec0 = poolCfg.decimals0 ?? null;
  let dec1 = poolCfg.decimals1 ?? null;
  if (dec0 === null || dec1 === null) {
    // A pool's token0 / token1 and their decimals never change: read once per RPC client and pool (2 round trips), then
    // reuse, so every later cycle hydrates this pool in a single round trip. Failed reads are never cached.
    // (a pinned quorum view is new every cycle: the cache is keyed on its underlying client)
    const cacheKey = rpc?.cacheKey ?? rpc;
    let perRpc = CLMM_DECIMALS_CACHE.get(cacheKey);
    if (!perRpc) CLMM_DECIMALS_CACHE.set(cacheKey, (perRpc = new Map()));
    let onChain = perRpc.get(addr);
    if (!onChain) {
      const toks = await callMany(rpc, [{ target: addr, fn: FN_POOL_TOKEN0 }, { target: addr, fn: FN_POOL_TOKEN1 }]);
      if (!toks[0]?.ok || !toks[1]?.ok) throw new SafetyError("RPC_POOL_READ_FAILED", `CLMM token read failed for ${addr}`);
      const decs = await callMany(rpc, [{ target: toks[0].value[0], fn: FN_DECIMALS }, { target: toks[1].value[0], fn: FN_DECIMALS }]);
      if (!decs[0]?.ok || !decs[1]?.ok) throw new SafetyError("RPC_POOL_READ_FAILED", `CLMM token decimals read failed for ${addr}`);
      onChain = [0, 1].map((k) => reqInt(`clmm.decimals${k}`, Number(decs[k].value[0]), { min: 0, max: 36 }));
      perRpc.set(addr, onChain);
    }
    dec0 = dec0 ?? onChain[0];
    dec1 = dec1 ?? onChain[1];
  }
  dec0 = reqInt("clmm.decimals0", Number(dec0), { min: 0, max: 36 });
  dec1 = reqInt("clmm.decimals1", Number(dec1), { min: 0, max: 36 });
  // Normalize active liquidity L into 1e18 WAD: L_wad = L * 10^(18 - (dec0 + dec1)/2)
  const avgDec = Math.floor((dec0 + dec1) / 2);
  const activeLiquidityWad = scaleTokenAmount(rawLiquidity, avgDec, 18);
  // PSM legs: token0 = protocolStable unless configured otherwise (stableIsToken0 === false)
  const stableIsToken0 = poolCfg.stableIsToken0 !== false;
  return {
    sqrtPriceX96,
    activeLiquidityWad,
    feePips,
    multiTick,
    decimalsA: dec0,
    decimalsB: dec1,
    decimalsStable: stableIsToken0 ? dec0 : dec1,
    decimalsGem: stableIsToken0 ? dec1 : dec0,
  };
}

export async function fetchPsmOnChain(rpc, psmCfg) {
  const addr = reqAddress("psm.address", psmCfg.address);
  if (psmCfg.psmType === "gho_gsm") {
    const res = await callMany(rpc, [
      { target: addr, fn: FN_GSM_EXPOSURE_CAP },
      { target: addr, fn: FN_GSM_AVAILABLE_UNDERLYING },
      { target: addr, fn: FN_GSM_IS_FROZEN },
      { target: addr, fn: FN_GSM_IS_SEIZED },
    ]);
    if (!res[0].ok || !res[1].ok) throw new SafetyError("RPC_PSM_READ_FAILED", `GHO GSM read failed for ${addr}`);
    const dec = reqDecimals("psm.gemDecimals", psmCfg.gemDecimals);
    const cap = scaleTokenAmount(res[0].value[0], dec, 6);
    const availMint = scaleTokenAmount(res[1].value[0], dec, 6);
    const usedExposure = cap > availMint ? cap - availMint : 0n;
    // GSM buy/sell fees live in its FeeStrategy; they must be configured explicitly (never a silent default).
    if (psmCfg.tinBps === undefined || psmCfg.tinBps === null || psmCfg.toutBps === undefined || psmCfg.toutBps === null) {
      throw new SafetyError("PSM_FEE_UNCONFIGURED", `GHO GSM ${addr} requires explicit tinBps/toutBps (fail closed)`);
    }
    if (!res[2]?.ok || !res[3]?.ok) throw new SafetyError("RPC_PSM_READ_FAILED", `GHO GSM frozen/seized read failed for ${addr}`);
    return {
      protocol: psmCfg.protocol ?? "AAVE_GHO_GSM",
      tinBps: BigInt(psmCfg.tinBps),
      toutBps: BigInt(psmCfg.toutBps),
      reserveAvailableUsdMicro: usedExposure,
      redeemCapRemainingUsdMicro: usedExposure,
      mintCapRemainingUsdMicro: availMint,
      frozen: Boolean(res[2].value[0]),
      seized: Boolean(res[3].value[0]),
      mintHalted: false,
      redeemHalted: false,
    };
  }
  // Sky LitePSM / Maker / Bucket / Felix PSM layout
  const items = [
    { target: addr, fn: FN_PSM_TIN },
    { target: addr, fn: FN_PSM_TOUT },
  ];
  if (psmCfg.gemAddress && psmCfg.pocketAddress) {
    items.push({ target: reqAddress("psm.gemAddress", psmCfg.gemAddress), fn: FN_BALANCE_OF, args: [reqAddress("psm.pocketAddress", psmCfg.pocketAddress)] });
  }
  const res = await callMany(rpc, items);
  // Wave 58: fail CLOSED on unreadable tin/tout (never 0 bp) and honour the LitePSM HALTED sentinel.
  const tin = psmFeeWadToBps(res[0], "tin");
  const tout = psmFeeWadToBps(res[1], "tout");
  // The pocket balance is the redeem capacity. When it is read on chain a failed read refuses the pool (never the
  // static configured reserve, never 0) and the gem decimals must be configured (never an assumed 6).
  const readsPocket = items.length === 3;
  if (readsPocket && !res[2]?.ok) throw new SafetyError("RPC_PSM_READ_FAILED", `PSM pocket balanceOf read failed for ${addr}`);
  const reserveUsdMicro = readsPocket
    ? scaleTokenAmount(res[2].value[0], reqDecimals("psm.gemDecimals", psmCfg.gemDecimals), 6)
    : toBigField("psm.reserveAvailableUsdMicro", psmCfg.reserveAvailableUsdMicro, 0n);
  return {
    protocol: psmCfg.protocol ?? "SKY_LITE_PSM",
    tinBps: tin.bps,
    toutBps: tout.bps,
    mintHalted: tin.halted,
    redeemHalted: tout.halted,
    reserveAvailableUsdMicro: reserveUsdMicro,
    redeemCapRemainingUsdMicro: reserveUsdMicro,
    mintCapRemainingUsdMicro: toBigField("psm.mintCapRemainingUsdMicro", psmCfg.mintCapRemainingUsdMicro, 0n),
    frozen: Boolean(psmCfg.frozen),
    seized: Boolean(psmCfg.seized),
  };
}

// ---------------------------------------------------------------------------------------------------------------
// 5. Offline Multi-Chain Deterministic Sample Fixtures (6 chains, 3 routes, all 4 stress regimes)
// ---------------------------------------------------------------------------------------------------------------
export function buildSampleScenarios(nowMs = Date.now()) {
  const ts = Number(nowMs);
  return [
    // 1. Ethereum: USDC/USDT Curve StableSwap-NG <-> UniV4 1bp CLMM (Quiet-day 5bp micro-arb, ~$500k-$1.5M flash)
    {
      opportunityId: "eth-usdc-usdt-curve-univ4-1bp",
      routeKind: "CURVE_CLMM_ARB",
      chainName: "ethereum",
      chainId: 1,
      pair: "USDC/USDT",
      tokenA: "USDC",
      tokenB: "USDT",
      timestampMs: ts - 1200,
      flashLoanSource: "UNIV4_SINGLETON_0BP",
      flashLoanFeeBps: 0n,
      minFlashUsdMicro: 50_000n * USD_MICRO,
      maxFlashUsdMicro: 2_000_000n * USD_MICRO,
      curve: {
        xp: [95_000_000n * WAD, 95_000_000n * WAD],
        amp: ampFromA(2000n),
        fee1e10: 1_000_000n, // 1 bp
        offpegFeeMultiplier: 20_000_000_000n, // 2x off-peg scaling
        idxA: 0,
        idxB: 1,
      },
      clmm: {
        // 1 USDC buys 0.99950 USDT on UniV4 -> 1 USDT buys ~1.00050 USDC (+5bp micro-depeg!)
        // Concentrated 1bp stablecoin CLMM virtual L = $6B (~$30M TVL in +/-25bp active tick band)
        priceAInBWad: 999_500_000_000_000_000n,
        activeLiquidityWad: 6_000_000_000n * WAD,
        feePips: 100n, // 1 bp
      },
    },
    // 2. Ethereum: USDS/USDC Sky LitePSM (0bp tin/tout) <-> Curve StableSwap-NG (Moderate 38bp dislocation)
    {
      opportunityId: "eth-usds-usdc-sky-litepsm",
      routeKind: "PSM_DEX_ARB",
      chainName: "ethereum",
      chainId: 1,
      pair: "USDS/USDC",
      protocolStable: "USDS",
      reserveGem: "USDC",
      timestampMs: ts - 1500,
      flashLoanSource: "MORPHO_BLUE_0BP",
      flashLoanFeeBps: 0n,
      minFlashUsdMicro: 25_000n * USD_MICRO,
      maxFlashUsdMicro: 2_000_000n * USD_MICRO,
      psm: {
        protocol: "SKY_LITE_PSM",
        tinBps: 0n,
        toutBps: 0n,
        reserveAvailableUsdMicro: 1_500_000n * USD_MICRO,
        redeemCapRemainingUsdMicro: 1_500_000n * USD_MICRO,
        mintCapRemainingUsdMicro: 5_000_000n * USD_MICRO,
        frozen: false,
      },
      dex: {
        kind: "clmm_1bp",
        // USDS trades at $0.9962 (38 bp discount) on DEX
        priceStableInGemWad: 996_200_000_000_000_000n,
        activeLiquidityWad: 120_000_000n * WAD,
        feePips: 100n,
      },
    },
    // 3. Ethereum: GHO/USDC Aave GSM (10bp fee, strict cap) <-> UniV3 1bp CLMM (Moderate 48bp dislocation)
    {
      opportunityId: "eth-gho-usdc-aave-gsm",
      routeKind: "PSM_DEX_ARB",
      chainName: "ethereum",
      chainId: 1,
      pair: "GHO/USDC",
      protocolStable: "GHO",
      reserveGem: "USDC",
      timestampMs: ts - 1600,
      flashLoanSource: "MORPHO_BLUE_0BP",
      flashLoanFeeBps: 0n,
      minFlashUsdMicro: 20_000n * USD_MICRO,
      maxFlashUsdMicro: 1_000_000n * USD_MICRO,
      psm: {
        protocol: "AAVE_GHO_GSM",
        tinBps: 10n,
        toutBps: 10n,
        reserveAvailableUsdMicro: 420_000n * USD_MICRO, // Hard PSM liquidity cap!
        redeemCapRemainingUsdMicro: 420_000n * USD_MICRO,
        mintCapRemainingUsdMicro: 800_000n * USD_MICRO,
        frozen: false,
      },
      dex: {
        kind: "clmm_1bp",
        // GHO trades at $0.9952 (48 bp discount)
        priceStableInGemWad: 995_200_000_000_000_000n,
        activeLiquidityWad: 85_000_000n * WAD,
        feePips: 100n,
      },
    },
    // 4. Ethereum: BOLD/USDC Curve StableSwap-NG <-> PSM (Stress event 180bp depeg -> DEPEG_PANIC_ALERT!)
    {
      opportunityId: "eth-bold-usdc-stress-psm",
      routeKind: "PSM_DEX_ARB",
      chainName: "ethereum",
      chainId: 1,
      pair: "BOLD/USDC",
      protocolStable: "BOLD",
      reserveGem: "USDC",
      timestampMs: ts - 900,
      flashLoanSource: "BALANCER_VAULT_0BP",
      flashLoanFeeBps: 0n,
      minFlashUsdMicro: 25_000n * USD_MICRO,
      maxFlashUsdMicro: 1_500_000n * USD_MICRO,
      psm: {
        protocol: "LIQUITY_BOLD_PSM",
        tinBps: 15n,
        toutBps: 15n,
        reserveAvailableUsdMicro: 650_000n * USD_MICRO,
        redeemCapRemainingUsdMicro: 650_000n * USD_MICRO,
        mintCapRemainingUsdMicro: 1_000_000n * USD_MICRO,
        frozen: false,
      },
      dex: {
        kind: "clmm_1bp",
        // BOLD drops to $0.9820 (180 bp stress dislocation, well inside 1000 bp hard breaker)
        priceStableInGemWad: 982_000_000_000_000_000n,
        activeLiquidityWad: 45_000_000n * WAD,
        feePips: 100n,
      },
    },
    // 5. Ethereum: DAI/crvUSD/USDe Curve StableSwap-NG 3-pool <-> 1bp CLMM (Quiet 6bp micro-arb)
    {
      opportunityId: "eth-crvusd-usde-curve-ng",
      routeKind: "CURVE_CLMM_ARB",
      chainName: "ethereum",
      chainId: 1,
      pair: "crvUSD/USDe",
      tokenA: "crvUSD",
      tokenB: "USDe",
      timestampMs: ts - 1800,
      flashLoanSource: "MORPHO_BLUE_0BP",
      flashLoanFeeBps: 0n,
      minFlashUsdMicro: 50_000n * USD_MICRO,
      maxFlashUsdMicro: 1_200_000n * USD_MICRO,
      curve: {
        xp: [48_000_000n * WAD, 46_000_000n * WAD, 44_000_000n * WAD], // [crvUSD, USDe, DAI]
        amp: ampFromA(1500n),
        fee1e10: 1_000_000n,
        offpegFeeMultiplier: 30_000_000_000n, // 3x off-peg scaling
        idxA: 0,
        idxB: 1,
      },
      clmm: {
        priceAInBWad: 999_400_000_000_000_000n, // 6 bp dislocation
        activeLiquidityWad: 3_500_000_000n * WAD, // Concentrated 1bp CLMM virtual L
        feePips: 100n,
      },
    },
    // 6. HyperEVM: feUSD/USDC Felix PSM <-> HyperEVM 1bp CLMM (Moderate 55bp dislocation)
    {
      opportunityId: "hyperevm-feusd-usdc-felix-psm",
      routeKind: "PSM_DEX_ARB",
      chainName: "hyperevm",
      chainId: 999,
      pair: "feUSD/USDC",
      protocolStable: "feUSD",
      reserveGem: "USDC",
      timestampMs: ts - 1100,
      flashLoanSource: "UNIV4_SINGLETON_0BP",
      flashLoanFeeBps: 0n,
      minFlashUsdMicro: 10_000n * USD_MICRO,
      maxFlashUsdMicro: 800_000n * USD_MICRO,
      psm: {
        protocol: "FELIX_PSM",
        tinBps: 10n,
        toutBps: 12n,
        reserveAvailableUsdMicro: 350_000n * USD_MICRO,
        redeemCapRemainingUsdMicro: 350_000n * USD_MICRO,
        mintCapRemainingUsdMicro: 500_000n * USD_MICRO,
        frozen: false,
      },
      dex: {
        kind: "clmm_1bp",
        priceStableInGemWad: 994_500_000_000_000_000n, // 55 bp discount
        activeLiquidityWad: 25_000_000n * WAD,
        feePips: 100n,
      },
    },
    // 7. HyperEVM: USDH/USDT0 Curve StableSwap-NG <-> 1bp CLMM (Quiet 7bp micro-arb)
    {
      opportunityId: "hyperevm-usdh-usdt0-curve-clmm",
      routeKind: "CURVE_CLMM_ARB",
      chainName: "hyperevm",
      chainId: 999,
      pair: "USDH/USDT0",
      tokenA: "USDH",
      tokenB: "USDT0",
      timestampMs: ts - 1300,
      flashLoanSource: "UNIV4_SINGLETON_0BP",
      flashLoanFeeBps: 0n,
      minFlashUsdMicro: 15_000n * USD_MICRO,
      maxFlashUsdMicro: 600_000n * USD_MICRO,
      curve: {
        xp: [24_000_000n * WAD, 24_000_000n * WAD],
        amp: ampFromA(1000n),
        fee1e10: 1_000_000n,
        offpegFeeMultiplier: 20_000_000_000n,
        idxA: 0,
        idxB: 1,
      },
      clmm: {
        priceAInBWad: 1_000_700_000_000_000_000n, // 7 bp micro-premium on CLMM
        activeLiquidityWad: 1_800_000_000n * WAD,
        feePips: 100n,
      },
    },
    // 8. Avalanche: AUSD/USDC/USDt Curve StableSwap-NG <-> 1bp CLMM (Quiet 5.5bp micro-arb)
    {
      opportunityId: "avax-ausd-usdc-curve-clmm",
      routeKind: "CURVE_CLMM_ARB",
      chainName: "avalanche",
      chainId: 43114,
      pair: "AUSD/USDC",
      tokenA: "AUSD",
      tokenB: "USDC",
      timestampMs: ts - 1400,
      flashLoanSource: "BALANCER_VAULT_0BP",
      flashLoanFeeBps: 0n,
      minFlashUsdMicro: 20_000n * USD_MICRO,
      maxFlashUsdMicro: 900_000n * USD_MICRO,
      curve: {
        xp: [30_000_000n * WAD, 30_000_000n * WAD, 28_000_000n * WAD], // [AUSD, USDC, USDt]
        amp: ampFromA(1200n),
        fee1e10: 1_000_000n,
        offpegFeeMultiplier: 20_000_000_000n,
        idxA: 0,
        idxB: 1,
      },
      clmm: {
        priceAInBWad: 999_450_000_000_000_000n, // 5.5 bp micro-depeg
        activeLiquidityWad: 2_500_000_000n * WAD,
        feePips: 100n,
      },
    },
    // 9. X Layer: USDC/USDT Curve StableSwap-NG <-> 1bp CLMM (Quiet 6.5bp micro-arb)
    {
      opportunityId: "xlayer-usdc-usdt-curve-clmm",
      routeKind: "CURVE_CLMM_ARB",
      chainName: "xlayer",
      chainId: 196,
      pair: "USDC/USDT",
      tokenA: "USDC",
      tokenB: "USDT",
      timestampMs: ts - 1700,
      flashLoanSource: "UNIV3_FLASH_SWAP",
      flashLoanFeeBps: 0n,
      minFlashUsdMicro: 15_000n * USD_MICRO,
      maxFlashUsdMicro: 500_000n * USD_MICRO,
      curve: {
        xp: [18_000_000n * WAD, 18_000_000n * WAD],
        amp: ampFromA(1500n),
        fee1e10: 1_000_000n,
        offpegFeeMultiplier: 20_000_000_000n,
        idxA: 0,
        idxB: 1,
      },
      clmm: {
        priceAInBWad: 999_350_000_000_000_000n, // 6.5 bp micro-depeg
        activeLiquidityWad: 1_600_000_000n * WAD,
        feePips: 100n,
      },
    },
    // 10. Base: crvUSD/USDC/USDbC Curve StableSwap-NG <-> UniV4 1bp CLMM (Moderate 24bp dislocation)
    {
      opportunityId: "base-crvusd-usdc-curve-univ4",
      routeKind: "CURVE_CLMM_ARB",
      chainName: "base",
      chainId: 8453,
      pair: "crvUSD/USDC",
      tokenA: "crvUSD",
      tokenB: "USDC",
      timestampMs: ts - 1000,
      flashLoanSource: "MORPHO_BLUE_0BP",
      flashLoanFeeBps: 0n,
      minFlashUsdMicro: 25_000n * USD_MICRO,
      maxFlashUsdMicro: 1_200_000n * USD_MICRO,
      l1DataFeeUsdMicro: 80_000n, // $0.08 L1 blob fee
      curve: {
        xp: [35_000_000n * WAD, 35_000_000n * WAD, 12_000_000n * WAD], // [crvUSD, USDC, USDbC]
        amp: ampFromA(1500n),
        fee1e10: 1_000_000n,
        offpegFeeMultiplier: 25_000_000_000n,
        idxA: 0,
        idxB: 1,
      },
      clmm: {
        priceAInBWad: 997_600_000_000_000_000n, // 24 bp dislocation
        activeLiquidityWad: 90_000_000n * WAD,
        feePips: 100n,
      },
    },
    // 11. Plasma: USDT0/USDe Curve StableSwap-NG <-> 1bp CLMM (Stress 135bp dislocation -> DEPEG_PANIC_ALERT)
    {
      opportunityId: "plasma-usdt0-usde-stress-arb",
      routeKind: "CURVE_CLMM_ARB",
      chainName: "plasma",
      chainId: 9745,
      pair: "USDT0/USDe",
      tokenA: "USDT0",
      tokenB: "USDe",
      timestampMs: ts - 1250,
      flashLoanSource: "UNIV4_SINGLETON_0BP",
      flashLoanFeeBps: 0n,
      minFlashUsdMicro: 20_000n * USD_MICRO,
      maxFlashUsdMicro: 800_000n * USD_MICRO,
      curve: {
        xp: [22_000_000n * WAD, 22_000_000n * WAD],
        amp: ampFromA(1000n),
        fee1e10: 1_000_000n,
        offpegFeeMultiplier: 30_000_000_000n,
        idxA: 0,
        idxB: 1,
      },
      clmm: {
        priceAInBWad: 1_013_500_000_000_000_000n, // 135 bp USDe discount / USDT0 premium
        activeLiquidityWad: 32_000_000n * WAD,
        feePips: 100n,
      },
    },
    // 12. Broken-Peg Fail-Closed Guardrail Scenario: Unbacked stable drops 1600bp ($0.84) > 1000bp -> BROKEN_PEG_BLOCKED!
    {
      opportunityId: "eth-unbacked-usdx-broken-peg-blocked",
      routeKind: "PSM_DEX_ARB",
      chainName: "ethereum",
      chainId: 1,
      pair: "USDX/USDC",
      protocolStable: "USDX",
      reserveGem: "USDC",
      timestampMs: ts - 800,
      flashLoanSource: "MORPHO_BLUE_0BP",
      flashLoanFeeBps: 0n,
      minFlashUsdMicro: 10_000n * USD_MICRO,
      maxFlashUsdMicro: 1_000_000n * USD_MICRO,
      psm: {
        protocol: "BUCKET_PSM",
        tinBps: 10n,
        toutBps: 10n,
        reserveAvailableUsdMicro: 500_000n * USD_MICRO,
        redeemCapRemainingUsdMicro: 500_000n * USD_MICRO,
        mintCapRemainingUsdMicro: 500_000n * USD_MICRO,
        frozen: false,
      },
      dex: {
        kind: "clmm_1bp",
        // $0.8400 -> 1600 bp depeg > 1000 bp hard circuit breaker -> MUST FAIL CLOSED!
        priceStableInGemWad: 840_000_000_000_000_000n,
        activeLiquidityWad: 40_000_000n * WAD,
        feePips: 100n,
      },
    },
  ];
}

// ---------------------------------------------------------------------------------------------------------------
// 6. Multi-Chain Orchestrated Scanner Entry Point
// ---------------------------------------------------------------------------------------------------------------
async function hydrateOnChainOpportunity(rawOpp, scanRpc, nowMs, { feePromise = null, pinPromise = null } = {}) {
  // The pool reads do not depend on the fee read: all start together, so a cycle costs one round trip on its critical
  // path instead of three (head -> tip -> pools). Promise.all owns every promise, so a failure rejects once, handled.
  // W69 attack matrix: a client with >= 2 distinct providers first pins the scan block on them (pinQuorumScan), then
  // every pool read runs at that block hash on every provider and is compared (one more round trip, never one witness).
  const pinned = pinPromise ? await pinPromise : null;
  const rpc = pinned ? pinned.view : scanRpc;
  if (pinned) feePromise = pinned.feeData;
  const kind = rawOpp.routeKind;
  const reads = kind === "CURVE_CLMM_ARB"
    ? [fetchCurvePoolOnChain(rpc, rawOpp.curve), fetchClmmPoolOnChain(rpc, rawOpp.clmm, { chainId: rawOpp.chainId })]
    : kind === "PSM_DEX_ARB"
      ? [
          fetchPsmOnChain(rpc, rawOpp.psm),
          rawOpp.dex?.kind === "curve_stableswap_ng" ? fetchCurvePoolOnChain(rpc, rawOpp.dex) : fetchClmmPoolOnChain(rpc, rawOpp.dex, { chainId: rawOpp.chainId }),
        ]
      : [];
  const [feeData, first, second] = await Promise.all([feePromise ?? getEip1559FeeWei(scanRpc), ...reads]);
  const blockTimestampMs = Number(feeData.blockTimestampS) * 1000;
  const hydrated = {
    ...rawOpp,
    timestampMs: blockTimestampMs > 0 ? blockTimestampMs : nowMs,
    scanBlockNumber: typeof feeData.blockNumber === "bigint" ? feeData.blockNumber : null,
    scanBlockHash: typeof feeData.blockHash === "string" ? feeData.blockHash : null,
    baseFeeWei: feeData.baseFeeWei,
    priorityFeeWei: feeData.priorityFeeWei,
  };
  if (kind === "CURVE_CLMM_ARB") {
    hydrated.curve = { ...rawOpp.curve, ...first };
    hydrated.clmm = { ...rawOpp.clmm, ...second };
  } else if (kind === "PSM_DEX_ARB") {
    hydrated.psm = { ...rawOpp.psm, ...first };
    hydrated.dex = { ...rawOpp.dex, ...second };
  }
  return hydrated;
}

export async function scanStableDepegs({
  cfg = {},
  rpcByChain = new Map(),
  opportunities = null,
  nowMs = Date.now(),
  sample = false,
  curveQuoteHook = null,
} = {}) {
  const scanner = "stablecoin_depeg_psm";
  try {
    const sourceList = sample
      ? buildSampleScenarios(nowMs)
      : Array.isArray(opportunities)
        ? opportunities
        : [];

    if (!sample && !sourceList.length) {
      return {
        scanner,
        status: "IDLE_NO_CONFIG",
        error: null,
        results: [],
        plans: [],
        byChain: {},
        byRegime: {},
        summary: {
          evaluated: 0,
          actionable: 0,
          blocked: 0,
          skipped: 0,
          totalNetProfitUsdMicro: 0n,
          detail: "No STABLE_DEPEG_POOLS_FILE configured; run with --sample for offline multi-chain verification",
        },
      };
    }

    const activeHook = curveQuoteHook ?? cfg.curveQuoteHook ?? createCurveStableswapQuoteHook({ env: cfg.env ?? process.env });
    const hydrationConcurrency = reqInt(
      "hydrationConcurrency",
      cfg.hydrationConcurrency ?? DEFAULT_HYDRATION_CONCURRENCY,
      { min: 1, max: MAX_HYDRATION_CONCURRENCY },
    );

    const evalCfg = {
      minNetProfitUsdMicro: cfg.minNetProfitUsdMicro ?? 2n * USD_MICRO,
      minNetMarginBps: cfg.minNetMarginBps ?? 0n,
      maxTelemetryAgeMs: cfg.maxTelemetryAgeMs ?? 30_000,
      stressThresholds: cfg.stressThresholds ?? DEFAULT_STRESS_THRESHOLDS,
      curveQuoteHook: activeHook,
    };

    // W69 attack matrix: one pinned quorum head per chain per scan (null: the client has one provider, legacy path)
    const pinPromiseByChain = new Map();
    const getChainPinPromise = (chainName, rpc) => {
      if (!hasQuorumProviders(rpc)) return null;
      if (!pinPromiseByChain.has(chainName)) {
        // the scan tip is the chain's constant, never a provider's quote (see pinQuorumScan); an unknown chain refuses
        const meta = Object.hasOwn(SUPPORTED_CHAINS, String(chainName)) ? SUPPORTED_CHAINS[chainName] : null;
        const p = pinQuorumScan(rpc, { priorityFeeWei: meta?.defaultPriorityFeeWei });
        p.catch(() => {}); // each pool awaits it and reports the refusal as its own skipReason
        pinPromiseByChain.set(chainName, p);
      }
      return pinPromiseByChain.get(chainName);
    };
    const feePromiseByChain = new Map();
    const getChainFeePromise = (chainName, rpc) => {
      if (!feePromiseByChain.has(chainName)) {
        feePromiseByChain.set(chainName, getEip1559FeeWei(rpc));
      }
      return feePromiseByChain.get(chainName);
    };
    // POOL_CHAIN_MISMATCH: an onChain pool is hydrated only from an RPC on its own chain. A failover RPC states the chain
    // every endpoint is verified against before its first read (`chainId`); any other client is asked eth_chainId once.
    const rpcChainPromiseByChain = new Map();
    const getRpcChainId = (chainName, rpc) => {
      if (!rpcChainPromiseByChain.has(chainName)) {
        const pinned = Number.isSafeInteger(rpc.chainId) && rpc.chainId > 0 ? rpc.chainId : null;
        rpcChainPromiseByChain.set(
          chainName,
          pinned !== null
            ? Promise.resolve(pinned)
            : Promise.resolve()
              .then(() => rpc.call("eth_chainId", []))
              .then((hex) => Number(quantityToBig(hex, "eth_chainId"))),
        );
      }
      return rpcChainPromiseByChain.get(chainName);
    };

    // Bounded concurrent on-chain hydration + evaluation via Promise.all worker pool (preserves input ordering)
    const results = await mapWithConcurrency(sourceList, hydrationConcurrency, async (raw) => {
      try {
        let item = raw;
        if (!sample && raw.onChain) {
          const meta = Object.hasOwn(SUPPORTED_CHAINS, String(raw.chainName)) ? SUPPORTED_CHAINS[raw.chainName] : null;
          if (meta && raw.chainId !== meta.chainId) {
            throw new SafetyError("POOL_CHAIN_MISMATCH", `pool chainId ${raw.chainId} is not ${raw.chainName} (${meta.chainId})`);
          }
          const rpc = rpcByChain.get(raw.chainName);
          if (!rpc) {
            return {
              opportunityId: raw.opportunityId ?? "unknown",
              routeKind: raw.routeKind ?? "UNKNOWN",
              chainName: raw.chainName ?? "unknown",
              chainId: raw.chainId ?? 0,
              pair: raw.pair ?? "unknown",
              status: "SKIPPED",
              actionable: false,
              regime: null,
              depegBp: null,
              skipReason: "NO_RPC_FOR_CHAIN",
              plan: null,
            };
          }
          // the chain check runs beside the (read-only) pool reads, so it adds no round trip; a mismatch refuses the pool
          // before it is evaluated
          const [rpcChainId, hydrated] = await Promise.all([
            getRpcChainId(raw.chainName, rpc),
            hydrateOnChainOpportunity(raw, rpc, nowMs, hasQuorumProviders(rpc) ? { pinPromise: getChainPinPromise(raw.chainName, rpc) } : { feePromise: getChainFeePromise(raw.chainName, rpc) }),
          ]);
          if (rpcChainId !== raw.chainId) {
            throw new SafetyError("POOL_CHAIN_MISMATCH", `pool chainId ${raw.chainId} but the ${raw.chainName} RPC is chain ${rpcChainId}`);
          }
          item = hydrated;
        }
        return evaluateOpportunity(item, evalCfg, nowMs);
      } catch (e) {
        return {
          opportunityId: raw?.opportunityId ?? "unknown",
          routeKind: raw?.routeKind ?? "UNKNOWN",
          chainName: raw?.chainName ?? "unknown",
          chainId: raw?.chainId ?? 0,
          pair: raw?.pair ?? "unknown",
          status: "ERROR",
          actionable: false,
          regime: null,
          depegBp: null,
          skipReason: e instanceof SafetyError ? e.code : "EVAL_ERROR",
          error: errText(e, 160),
          plan: null,
        };
      }
    });

    const plans = [];
    const byChain = {};
    const byRegime = {
      [DEPEG_REGIMES.QUIET_MICRO_ARB]: 0,
      [DEPEG_REGIMES.MODERATE_DISLOCATION]: 0,
      [DEPEG_REGIMES.DEPEG_PANIC_ALERT]: 0,
      [DEPEG_REGIMES.BROKEN_PEG_BLOCKED]: 0,
    };

    for (const ev of results) {
      if (ev.status === "ERROR" || ev.skipReason === "NO_RPC_FOR_CHAIN") continue;
      if (ev.regime && ev.regime in byRegime) byRegime[ev.regime]++;
      if (!byChain[ev.chainName]) {
        byChain[ev.chainName] = { evaluated: 0, actionable: 0, blocked: 0, skipped: 0, netProfitUsdMicro: 0n };
      }
      const cb = byChain[ev.chainName];
      cb.evaluated++;
      if (ev.status === "ACTIONABLE" && ev.plan) {
        cb.actionable++;
        cb.netProfitUsdMicro += ev.plan.netProfitUsdMicro;
        plans.push(ev.plan);
      } else if (ev.status === "BLOCKED") {
        cb.blocked++;
      } else {
        cb.skipped++;
      }
    }

    plans.sort((a, b) => (a.netProfitUsdMicro > b.netProfitUsdMicro ? -1 : a.netProfitUsdMicro < b.netProfitUsdMicro ? 1 : 0));

    const blockedCount = results.filter((r) => r.status === "BLOCKED").length;
    const skippedCount = results.filter((r) => r.status === "SKIPPED").length;
    const errorCount = results.filter((r) => r.status === "ERROR").length;
    const totalNetProfitUsdMicro = plans.reduce((s, p) => s + p.netProfitUsdMicro, 0n);

    return {
      scanner,
      status: errorCount > 0 && plans.length === 0 ? "ERROR" : "OK",
      error: errorCount > 0 ? `${errorCount} evaluation error(s)` : null,
      results,
      plans,
      byChain,
      byRegime,
      summary: {
        evaluated: results.length,
        actionable: plans.length,
        blocked: blockedCount,
        skipped: skippedCount,
        errors: errorCount,
        chainsCovered: Object.keys(byChain).sort(),
        hydrationConcurrency,
        totalNetProfitUsdMicro,
        totalNetProfitUsd: formatScaled(totalNetProfitUsdMicro, 6),
        topOpportunityId: plans[0]?.opportunityId ?? null,
        topNetProfitUsdMicro: plans[0]?.netProfitUsdMicro ?? 0n,
        ...(activeHook && typeof activeHook.stats === "function" ? { curveQuoteEngine: activeHook.stats() } : {}),
      },
    };
  } catch (e) {
    return {
      scanner,
      status: "ERROR",
      error: e instanceof SafetyError ? e.code : "SCAN_ERROR",
      results: [],
      plans: [],
      byChain: {},
      byRegime: {},
      summary: { detail: errText(e, 180) },
    };
  }
}

export function parseDecimalUsdMicro(name, val) {
  return parseDecimalToScaled(name, val, 6);
}
