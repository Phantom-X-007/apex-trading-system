/**
 * Exact zero-dependency JS BigInt twins of the 3 `rust/apex-core/src/fleet_kernels.rs` kernels exported by
 * `rust/apex-napi` (Wave 49 S2-B):
 *
 *   mc_erc4626_pendle_quote(input)          OpenZeppelin ERC-4626 previews (+ optional Pendle PT implied APR and
 *                                           Pyth/Chainlink oracle-lag edge sections)
 *   mc_pga_nash_tip_wei(gross, gas, n, p, s) Priority Gas Auction Tullock-Nash tip
 *   mc_hypercore_evm_arb_quote(input)       HyperCore vs HyperEVM two-leg basis net EV (USD e6)
 *
 * Same signatures, same output shapes, same refusals (RangeError with the Rust error text) and the same boundary
 * decoding as the native addon: every integer is a JS BigInt or an exact base-10 integer string (JS `number` floats,
 * NaN and Infinity are refused with TypeError), out-of-range values raise RangeError. Pure functions: no I/O, no clock,
 * no native code. Fleet bots (S2-A) use these when `nativeLoaded === false`; tests prove 0 bit mismatches against
 * the native build and the Python twin in `apex/core_bridge.py`.
 */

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

export const FLEET_KERNELS = Object.freeze([
  "mc_erc4626_pendle_quote",
  "mc_pga_nash_tip_wei",
  "mc_hypercore_evm_arb_quote",
]);

const C = Object.fromEntries(FLEET_KERNELS_CONSTS);
const BPS = C.FK_BPS_DENOM;
const PPM = C.FK_PPM_DENOM;
const E18 = C.FK_E18;
const NOTIONAL = C.FK_NOTIONAL_DIVISOR;
const YEAR = C.FK_SECONDS_PER_YEAR;

const U128_MAX = (1n << 128n) - 1n;
const I128_MAX = (1n << 127n) - 1n;
const I128_MIN = -(1n << 127n);
const I128_MIN_MAG = 1n << 127n;
const MAX_INT_STRING_BYTES = 64;
const UTF8 = new TextEncoder();

// ------------------------------------------------------------------------------------------------ boundary decoding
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
const optI = (obj, key, bits, dflt) => (obj[key] === undefined ? dflt : decodeSigned(obj[key], key, bits));

function optSection(obj, key) {
  const v = obj[key];
  return v === undefined || v === null ? null : v;
}

// ------------------------------------------------------------------------------------------------ exact arithmetic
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

function signedBpsFloor(num, den) {
  return num >= 0n ? posI128(floorMd(num, BPS, den)) : negI128(ceilMd(-num, BPS, den));
}

function age(ts, now, maxAge, future, staleWhat) {
  if (ts > now) throw invalid(future);
  const a = now - ts;
  if (a > maxAge) throw stale(staleWhat);
  return a;
}

// ------------------------------------------------------------------------------------------------ 14. ERC-4626 + Pendle + oracle lag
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

/** Kernel 14 JS twin: OpenZeppelin ERC-4626 previews + optional Pendle PT and oracle-lag sections. */
export function mc_erc4626_pendle_quote(...args) {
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

// ------------------------------------------------------------------------------------------------ 15. PGA Tullock-Nash tip
/** Kernel 15 JS twin: Priority Gas Auction tip (should_bid false and tip 0 on zero or negative EV). */
export function mc_pga_nash_tip_wei(...args) {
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

// ------------------------------------------------------------------------------------------------ 16. HyperCore vs HyperEVM arb
/** Kernel 16 JS twin: HyperCore perp/spot vs HyperEVM pool two-leg basis net EV (USD e6). */
export function mc_hypercore_evm_arb_quote(...args) {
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
  age(a.core_quote_ms, a.now_ms, a.max_quote_age_ms, "core_quote_ms is after now_ms (clock skew)",
    "HyperCore quote is older than max_quote_age_ms");
  age(a.evm_quote_ms, a.now_ms, a.max_quote_age_ms, "evm_quote_ms is after now_ms (clock skew)",
    "HyperEVM quote is older than max_quote_age_ms");
  age(a.hype_px_ms, a.now_ms, a.max_quote_age_ms, "hype_px_ms is after now_ms (clock skew)",
    "HYPE price is older than max_quote_age_ms");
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
  const basis = sellRaw >= buyRaw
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

/** Pure contract line (identical to the native `fleet_kernels_contract()` and Python `fleet_kernels_contract()`). */
export function fleet_kernels_contract() {
  return FLEET_KERNELS_CONTRACT;
}

export default Object.freeze({
  FLEET_KERNELS,
  FLEET_KERNELS_CONSTS,
  FLEET_KERNELS_CONTRACT,
  fleet_kernels_contract,
  mc_erc4626_pendle_quote,
  mc_pga_nash_tip_wei,
  mc_hypercore_evm_arb_quote,
});
