/**
 * APEX Wave 49 S2-A — Optional Release Rust N-API (`fleet_kernels/1`) & Exact BigInt Twins
 * for `keepers_evm` (`mc_erc4626_pendle_quote` + `mc_pga_nash_tip_wei`).
 *
 * Pure Lane A, zero external npm dependencies, strictly DISARMED (`KEEPER_LIVE_ARMED=0`).
 *
 * Covers:
 *   1. `mc_erc4626_pendle_quote`: OpenZeppelin ERC-4626 vault previews (virtual offset, floor/ceil
 *      rounding, `assets_per_share_e18`) + optional Pendle PT & Pyth/Chainlink oracle-lag checks.
 *   2. `mc_pga_nash_tip_wei`: symmetric Tullock lottery-contest Nash equilibrium keeper PGA bid sizing
 *      with share cap, win probability, net EV, and fail-closed `should_bid: false` on non-positive EV.
 *
 * Fail-closed auto-loader:
 *   - Auto-loads `../rust/apex-napi/index.mjs` at startup when `APEX_NAPI_DISABLE !== "1"` and
 *     `APEX_RUST_CORE !== "0"`, verifying presence of BOTH `fleet_kernels/1` exports,
 *     `nativeLoaded === true`, `FLEET_KERNELS_CONTRACT`, and startup self-parity on both kernels.
 *   - Falls back cleanly and bit-exactly to the pure-ESM BigInt twins with explicit reason codes:
 *     `NAPI_DISABLED` | `NAPI_ABSENT` | `NAPI_LOAD_FAILED` | `NAPI_API_MISSING` |
 *     `NAPI_NATIVE_UNLOADED` | `NAPI_PARITY_MISMATCH`.
 *
 * SPEED-8 (W67-MAX, Lane B): armed native loading.
 *   - With `KEEPER_LIVE_ARMED=1` the loader still refuses (`LIVE_ARMED_REFUSED`) unless the caller passes
 *     `armedNativeLoad: true`. In that path the flag must be exactly "0" or "1" (anything else is refused with
 *     `ARMED_FLAG_MALFORMED`), and the native addon is used only after the contract string, the twin-vs-native
 *     self-parity vectors and the pinned golden vectors all pass. Any startup failure leaves the exact JS twins.
 *   - At runtime a native/twin mismatch (sampled cross-check, always on when armed), a refusal the twin does not
 *     share, or `NATIVE_ERROR_DEMOTE_LIMIT` (3) native errors demotes to the JS twins. In armed mode the demotion
 *     is latched for the process: a forced reload does not re-promote native.
 *   - Status exposes `activeEngine: "native_rust_napi" | "js_twin"`.
 */

import fs from "node:fs";
import { fileURLToPath } from "node:url";

import { assertKeeperDisarmed } from "./flashblocks_timeboost_router.mjs";

export const NATIVE_KEEPER_SCHEMA = "apex.keepers_evm.native_fleet_kernels.v1";
export const NATIVE_KERNELS = Object.freeze(["mc_erc4626_pendle_quote", "mc_pga_nash_tip_wei"]);
export const NATIVE_ADDON_SPECIFIERS = Object.freeze(["../rust/apex-napi/index.mjs"]);
export const NATIVE_DISABLE_SWITCH = "APEX_NAPI_DISABLE";
export const RUST_CORE_SWITCH = "APEX_RUST_CORE";
export const ENV_LIVE_ARMED_KEY = "KEEPER_LIVE_ARMED";
export const LIVE_BROADCAST_CAPABLE = false;
export const NATIVE_ERROR_DEMOTE_LIMIT = 3;
export const ARMED_DEFAULT_CROSS_CHECK_EVERY = 4;

export class KeeperNativeArmError extends Error {
  constructor(code, message) {
    super(`[${code}] ${message}`);
    this.name = "KeeperNativeArmError";
    this.code = code;
  }
}

/** Strict armed-flag parse for the armed native path: "0" / unset / "" -> false, "1" -> true, else refuse. */
export function parseKeeperArmedFlag(env = process.env) {
  const raw = env?.[ENV_LIVE_ARMED_KEY];
  if (raw === undefined || raw === null || raw === "" || raw === "0") return false;
  if (raw === "1") return true;
  throw new KeeperNativeArmError("ARMED_FLAG_MALFORMED", `${ENV_LIVE_ARMED_KEY} must be "0" or "1"`);
}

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

// -----------------------------------------------------------------------------
// Kernel 14 Twin: `mc_erc4626_pendle_quote`
// -----------------------------------------------------------------------------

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
// Kernel 15 Twin: `mc_pga_nash_tip_wei`
// -----------------------------------------------------------------------------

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

// -----------------------------------------------------------------------------
// Startup Self-Parity Vectors & Shape Guards
// -----------------------------------------------------------------------------

export const ERC4626_PARITY_VECTORS = Object.freeze([
  {
    label: "keeper_vault_oz_offset3",
    input: {
      total_assets: 1_000_000n,
      total_supply: 999_000n,
      decimals_offset: 3n,
      assets_in: 12_345n,
      shares_in: 12_345n,
    },
  },
  {
    label: "keeper_empty_vault",
    input: { total_assets: 0n, total_supply: 0n, assets_in: E18, shares_in: E18 },
  },
]);

export const PGA_PARITY_VECTORS = Object.freeze([
  { label: "pga_golden_k4", args: [E18, E18 / 100n, 3n, 10_000n, 9_000n] },
  { label: "pga_no_rivals", args: [1_000_000n, 100_000n, 0n, 5_000n, 5_000n] },
  { label: "pga_cap_binds", args: [1_000_000_000n, 0n, 1n, 10_000n, 100n] },
  { label: "pga_negative_ev", args: [100n, 1_001n, 5n, 5_000n, 9_000n] },
]);

function isValidErc4626Shape(q) {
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
  if (q.pendle !== null && typeof q.pendle !== "object") return false;
  if (q.oracle !== null && typeof q.oracle !== "object") return false;
  return true;
}

function sameErc4626(a, b) {
  if (!isValidErc4626Shape(a) || !isValidErc4626Shape(b)) return false;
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
    for (const k of [
      "pt_to_asset_e18",
      "seconds_to_expiry",
      "discount_to_par_e18",
      "discount_to_par_bps",
      "implied_apr_bps",
      "yield_spread_bps",
    ]) {
      if (a.pendle[k] !== b.pendle[k]) return false;
    }
  }
  if ((a.oracle === null) !== (b.oracle === null)) return false;
  if (a.oracle !== null) {
    for (const k of [
      "gap_bps",
      "conf_adjusted_gap_bps",
      "edge_bps",
      "direction",
      "fast_age_secs",
      "slow_age_secs",
      "edge_ok",
    ]) {
      if (a.oracle[k] !== b.oracle[k]) return false;
    }
  }
  return true;
}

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

/** Pinned golden outputs (also cross-checked by the Python reference oracle in tests/). */
export const KEEPER_GOLDEN_VECTORS = Object.freeze({
  erc4626: Object.freeze([
    {
      input: { total_assets: 1_000_000n, total_supply: 999_000n, decimals_offset: 3n, assets_in: 12_345n, shares_in: 12_345n },
      expect: {
        preview_deposit: 12_344n,
        preview_mint: 12_346n,
        preview_withdraw: 12_345n,
        preview_redeem: 12_345n,
        assets_per_share_e18: 1_000_001_000_000_000_000n,
        pendle: null,
        oracle: null,
      },
    },
    {
      input: {
        total_assets: 5_000_000n * E18,
        total_supply: 4_800_000n * E18,
        assets_in: 1_000n * E18,
        shares_in: 1_000n * E18,
        pendle: {
          pt_to_sy_rate_e18: 950_000_000_000_000_000n,
          sy_exchange_rate_e18: 1_020_000_000_000_000_000n,
          expiry_ts: 1_800_000_000n,
          now_ts: 1_790_000_000n,
          reference_apr_bps: 400n,
        },
        oracle: {
          fast_price_e18: 3_010n * E18,
          fast_conf_e18: E18,
          fast_publish_ts: 1_790_000_000n,
          slow_price_e18: 3_000n * E18,
          slow_updated_ts: 1_789_999_500n,
          now_ts: 1_790_000_002n,
          max_fast_age_secs: 15n,
          max_slow_age_secs: 3_600n,
          cost_bps: 5n,
          min_edge_bps: 10n,
        },
      },
      expect: {
        preview_deposit: 960_000_000_000_000_000_000n,
        preview_mint: 1_041_666_666_666_666_666_667n,
        preview_withdraw: 960_000_000_000_000_000_001n,
        preview_redeem: 1_041_666_666_666_666_666_666n,
        assets_per_share_e18: 1_041_666_666_666_666_666n,
        pendle: {
          pt_to_asset_e18: 969_000_000_000_000_000n,
          seconds_to_expiry: 10_000_000n,
          discount_to_par_e18: 31_000_000_000_000_000n,
          discount_to_par_bps: 310n,
          implied_apr_bps: 1_008n,
          yield_spread_bps: 608n,
        },
        oracle: {
          gap_bps: 33n,
          conf_adjusted_gap_bps: 30n,
          edge_bps: 25n,
          direction: 1n,
          fast_age_secs: 2n,
          slow_age_secs: 502n,
          edge_ok: true,
        },
      },
    },
  ]),
  pga: Object.freeze([
    {
      args: [E18, E18 / 100n, 3n, 10_000n, 9_000n],
      expect: {
        tip_wei: 185_625_000_000_000_000n,
        net_ev_wei: 61_875_000_000_000_000n,
        should_bid: true,
        prize_wei: 990_000_000_000_000_000n,
        nash_tip_wei: 185_625_000_000_000_000n,
        tip_cap_wei: 900_000_000_000_000_000n,
        win_prob_bps: 2_500n,
        capped: false,
      },
    },
    {
      args: [100n, 1_001n, 5n, 5_000n, 9_000n],
      expect: {
        tip_wei: 0n,
        net_ev_wei: -451n,
        should_bid: false,
        prize_wei: 0n,
        nash_tip_wei: 0n,
        tip_cap_wei: 90n,
        win_prob_bps: 0n,
        capped: false,
      },
    },
    {
      args: [1_000_000_000n, 0n, 1n, 10_000n, 100n],
      expect: {
        tip_wei: 10_000_000n,
        net_ev_wei: 28_461_538n,
        should_bid: true,
        prize_wei: 1_000_000_000n,
        nash_tip_wei: 250_000_000n,
        tip_cap_wei: 10_000_000n,
        win_prob_bps: 384n,
        capped: true,
      },
    },
    {
      args: [7n * E18, (3n * E18) / 1_000n, 12n, 8_500n, 6_000n],
      expect: {
        tip_wei: 422_304_142_011_834_319n,
        net_ev_wei: 35_192_011_834_319_527n,
        should_bid: true,
        prize_wei: 5_947_450_000_000_000_000n,
        nash_tip_wei: 422_304_142_011_834_319n,
        tip_cap_wei: 4_200_000_000_000_000_000n,
        win_prob_bps: 769n,
        capped: false,
      },
    },
  ]),
});

/** Golden-vector self-test: both the JS twins and the candidate native functions must match the pinned outputs. */
export function verifyKeeperGoldenVectors(ercFn, pgaFn) {
  for (const vec of KEEPER_GOLDEN_VECTORS.erc4626) {
    if (!sameErc4626(mcErc4626PendleQuoteTwin(vec.input), vec.expect)) return false;
    if (!sameErc4626(ercFn(vec.input), vec.expect)) return false;
  }
  for (const vec of KEEPER_GOLDEN_VECTORS.pga) {
    if (!samePga(mcPgaNashTipWeiTwin(...vec.args), vec.expect)) return false;
    if (!samePga(pgaFn(...vec.args), vec.expect)) return false;
  }
  return true;
}

export function verifyKeeperNativeParity(ercFn, pgaFn) {
  for (const vec of ERC4626_PARITY_VECTORS) {
    if (!sameErc4626(ercFn(vec.input), mcErc4626PendleQuoteTwin(vec.input))) return false;
  }
  for (const vec of PGA_PARITY_VECTORS) {
    if (!samePga(pgaFn(...vec.args), mcPgaNashTipWeiTwin(...vec.args))) return false;
  }
  // Refusal parity checks
  let threwErc = false;
  try {
    ercFn({ total_assets: 10n, total_supply: 10n, decimals_offset: 19n });
  } catch (err) {
    threwErc = err instanceof RangeError;
  }
  let threwPga = false;
  try {
    pgaFn(E18, 0n, 1n, 10_001n, 5_000n);
  } catch (err) {
    threwPga = err instanceof RangeError;
  }
  return threwErc && threwPga;
}

// -----------------------------------------------------------------------------
// Fail-Closed Auto-Loader Registry & Dispatch
// -----------------------------------------------------------------------------

const registry = {
  loaded: false,
  crossCheck: false,
  ercFn: null,
  pgaFn: null,
  addon: null,
  reason: "NAPI_NATIVE_UNLOADED",
  detail: "native addon not probed yet",
  contractMatched: false,
  startupParityVerified: false,
  goldenVerified: false,
  armedMode: false,
  crossCheckEvery: 1,
  callCounter: 0,
  demoted: false,
  demotionReason: null,
  stats: { nativeCalls: 0, jsCalls: 0, nativeErrors: 0, parityChecks: 0, parityMismatches: 0 },
};

// Armed-mode demotion latch: survives forced reloads for the life of the process.
let armedDemotionLatch = null;

/** Test hook only: clears the armed demotion latch. */
export function clearKeeperArmedDemotionLatch() {
  armedDemotionLatch = null;
}

function demoteToJsTwin(reason) {
  registry.ercFn = null;
  registry.pgaFn = null;
  registry.demoted = true;
  registry.demotionReason = reason;
  registry.reason = reason;
  registry.detail = `native demoted to exact JS twins (${reason})`;
  if (registry.armedMode) armedDemotionLatch = reason;
}

export function resetNativeKeeperKernels() {
  registry.loaded = false;
  registry.crossCheck = false;
  registry.ercFn = null;
  registry.pgaFn = null;
  registry.addon = null;
  registry.reason = "NAPI_NATIVE_UNLOADED";
  registry.detail = "native addon not loaded (exact JS twins decide)";
  registry.contractMatched = false;
  registry.startupParityVerified = false;
  registry.goldenVerified = false;
  registry.armedMode = false;
  registry.crossCheckEvery = 1;
  registry.callCounter = 0;
  registry.demoted = false;
  registry.demotionReason = null;
  registry.stats = { nativeCalls: 0, jsCalls: 0, nativeErrors: 0, parityChecks: 0, parityMismatches: 0 };
}

export async function loadNativeKeeperKernels({
  env = process.env,
  importFn = null,
  specifiers = NATIVE_ADDON_SPECIFIERS,
  baseUrl = import.meta.url,
  crossCheck = false,
  crossCheckEvery = null,
  armedNativeLoad = false,
  force = false,
} = {}) {
  let armed = false;
  if (armedNativeLoad === true) {
    armed = parseKeeperArmedFlag(env);
  } else {
    assertKeeperDisarmed(env);
  }
  if (crossCheckEvery !== null && (!Number.isSafeInteger(crossCheckEvery) || crossCheckEvery < 1 || crossCheckEvery > 1_000_000)) {
    throw new RangeError("crossCheckEvery must be a safe integer in [1, 1000000]");
  }
  // Never reuse a cached load across an armed/disarmed transition or past an armed demotion latch.
  const mustReload = armed !== registry.armedMode || (armed && armedDemotionLatch !== null);
  if (registry.loaded && !force && !mustReload) return nativeKeeperKernelsStatus();
  resetNativeKeeperKernels();
  registry.loaded = true;
  registry.armedMode = armed;
  // Armed: runtime cross-check is always on (sampled); disarmed keeps the caller's choice.
  registry.crossCheck = armed ? true : crossCheck === true;
  registry.crossCheckEvery = crossCheckEvery ?? (armed ? ARMED_DEFAULT_CROSS_CHECK_EVERY : 1);

  if (armed && armedDemotionLatch !== null) {
    registry.reason = "NAPI_DEMOTED_LATCHED";
    registry.detail = `armed native demoted earlier in this process (${armedDemotionLatch}): exact JS twins decide`;
    registry.demoted = true;
    registry.demotionReason = armedDemotionLatch;
    return nativeKeeperKernelsStatus();
  }

  if (env?.[NATIVE_DISABLE_SWITCH] === "1") {
    registry.reason = "NAPI_DISABLED";
    registry.detail = `disabled (${NATIVE_DISABLE_SWITCH}=1): exact JS twins decide`;
    return nativeKeeperKernelsStatus();
  }
  if (env?.[RUST_CORE_SWITCH] === "0") {
    registry.reason = "NAPI_DISABLED";
    registry.detail = `switched off (${RUST_CORE_SWITCH}=0): exact JS twins decide`;
    return nativeKeeperKernelsStatus();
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
        registry.detail = "rust/apex-napi/index.mjs absent: exact JS twins decide";
        continue;
      }
    }
    sawAnyFile = true;

    let mod;
    try {
      mod = await load(url.href);
    } catch {
      registry.reason = "NAPI_LOAD_FAILED";
      registry.detail = "native addon failed to import: exact JS twins decide";
      continue;
    }

    const fns = mod?.default && typeof mod.default === "object" ? mod.default : mod;
    registry.addon = spec;

    if (
      typeof fns?.mc_erc4626_pendle_quote !== "function" ||
      typeof fns?.mc_pga_nash_tip_wei !== "function" ||
      typeof fns?.fleet_kernels_contract !== "function"
    ) {
      registry.reason = "NAPI_API_MISSING";
      registry.detail = "fleet_kernels/1 exports not present on rust/apex-napi (pre-PR-#438): exact JS twins decide";
      break;
    }

    if (fns.nativeLoaded !== true) {
      registry.reason = "NAPI_NATIVE_UNLOADED";
      registry.detail = `native binary not loaded (${String(fns.loadReason ?? "unloaded")}): exact JS twins decide`;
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
      registry.detail = "fleet_kernels/1 contract mismatch (stale native binary): exact JS twins decide";
      break;
    }
    registry.contractMatched = true;

    let parityOk = false;
    try {
      parityOk =
        verifyKeeperNativeParity(fns.mc_erc4626_pendle_quote, fns.mc_pga_nash_tip_wei) &&
        verifyKeeperGoldenVectors(fns.mc_erc4626_pendle_quote, fns.mc_pga_nash_tip_wei);
    } catch {
      parityOk = false;
    }
    if (!parityOk) {
      registry.reason = "NAPI_PARITY_MISMATCH";
      registry.detail = "startup self-parity check failed: exact JS twins decide";
      break;
    }

    registry.ercFn = fns.mc_erc4626_pendle_quote;
    registry.pgaFn = fns.mc_pga_nash_tip_wei;
    registry.startupParityVerified = true;
    registry.goldenVerified = true;
    registry.reason = null;
    registry.detail = "native fleet_kernels/1 contract & self-parity verified";
    break;
  }

  if (!sawAnyFile && registry.ercFn === null) {
    registry.reason = "NAPI_ABSENT";
  }
  return nativeKeeperKernelsStatus();
}

export function nativeKeeperKernelsStatus() {
  const nativeLoaded = registry.ercFn !== null && registry.pgaFn !== null;
  return {
    schema: NATIVE_KEEPER_SCHEMA,
    kernels: [...NATIVE_KERNELS],
    impl: nativeLoaded ? "native" : "js",
    engine: nativeLoaded ? "rust_napi" : "js_twin",
    activeEngine: nativeLoaded ? "native_rust_napi" : "js_twin",
    nativeLoaded,
    armedMode: registry.armedMode,
    goldenVerified: registry.goldenVerified,
    demoted: registry.demoted,
    demotionReason: registry.demotionReason,
    nativeErrorLimit: NATIVE_ERROR_DEMOTE_LIMIT,
    crossCheckEvery: registry.crossCheckEvery,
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

function runTwin(twinFn, args) {
  try {
    return { ok: true, value: twinFn(...args) };
  } catch (err) {
    return { ok: false, err };
  }
}

/**
 * Native dispatch with runtime demotion. A native refusal (TypeError / RangeError) is honoured only when the twin
 * refuses too; otherwise it counts as a mismatch. Non-refusal native errors count toward the demotion limit.
 */
function dispatch(nativeKey, twinFn, isValid, same, args) {
  const nativeFn = registry[nativeKey];
  if (nativeFn) {
    let nativeOut = null;
    let nativeRefusal = null;
    try {
      const raw = nativeFn(...args);
      if (!isValid(raw)) throw new Error("malformed native output");
      nativeOut = raw;
      registry.stats.nativeCalls += 1;
    } catch (err) {
      if (err instanceof TypeError || err instanceof RangeError) {
        nativeRefusal = err;
      } else {
        registry.stats.nativeErrors += 1;
        if (registry.stats.nativeErrors >= NATIVE_ERROR_DEMOTE_LIMIT) demoteToJsTwin("NAPI_NATIVE_ERRORS");
      }
    }
    if (nativeRefusal !== null) {
      const twin = runTwin(twinFn, args);
      if (!twin.ok) throw twin.err;
      registry.stats.parityMismatches += 1;
      demoteToJsTwin("NAPI_RUNTIME_MISMATCH");
      registry.stats.jsCalls += 1;
      return { ...twin.value, engine: "js_twin", parityMismatch: true };
    }
    if (nativeOut !== null) {
      registry.callCounter += 1;
      const sample = registry.crossCheck && (registry.callCounter - 1) % registry.crossCheckEvery === 0;
      if (!sample) return { ...nativeOut, engine: "rust_napi" };
      registry.stats.parityChecks += 1;
      const twin = runTwin(twinFn, args);
      if (!twin.ok || !same(nativeOut, twin.value)) {
        registry.stats.parityMismatches += 1;
        demoteToJsTwin("NAPI_RUNTIME_MISMATCH");
        if (!twin.ok) throw twin.err;
        registry.stats.jsCalls += 1;
        return { ...twin.value, engine: "js_twin", parityMismatch: true };
      }
      return { ...nativeOut, engine: "rust_napi", parityChecked: true };
    }
  }
  registry.stats.jsCalls += 1;
  return { ...twinFn(...args), engine: "js_twin" };
}

export function quoteKeeperVaultErc4626(input) {
  return dispatch("ercFn", mcErc4626PendleQuoteTwin, isValidErc4626Shape, sameErc4626, [input]);
}

export function solveKeeperPgaNashTipWei(grossEvWei, baseGasCostWei, competitorCount, inclusionProbBps, maxTipShareBps) {
  return dispatch("pgaFn", mcPgaNashTipWeiTwin, isValidPgaShape, samePga, [
    grossEvWei,
    baseGasCostWei,
    competitorCount,
    inclusionProbBps,
    maxTipShareBps,
  ]);
}

// Best-effort fail-closed auto-load at module init when disarmed.
if (!process.env[ENV_LIVE_ARMED_KEY] || process.env[ENV_LIVE_ARMED_KEY] === "0") {
  try {
    await loadNativeKeeperKernels({ env: process.env });
  } catch {
    resetNativeKeeperKernels();
  }
}
