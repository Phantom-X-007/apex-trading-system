/**
 * APEX W69 (Lane B) — live READ-ONLY Kamino KLend liquidation feed + liquidate-v2 encoder for `sol_jito_bot`.
 *
 * Layouts: klend IDL 1.25.0 + `libs/klend-interface` (Kamino-Finance/klend, master): Obligation 3344 B, Reserve 8624 B,
 * LendingMarket 4664 B, Anchor discriminators sha256("account:<Name>")[0..8]. Health follows klend `refresh_obligation` and
 * `check_liquidate_obligation`: deposits = cTokens x total_supply / cToken supply x market_price; debt = borrowed_sf x
 * reserve / obligation cumulative borrow rate x market_price x borrow factor (1 in an elevation group); liquidatable iff
 * borrow-factor-adjusted debt >= unhealthy borrow value. Prices are each reserve's own `market_price_sf` (written by klend's
 * refresh_reserve from its Scope / Pyth / Switchboard config), accepted only with the LIQUIDATION_CHECKS price-status bits and
 * an age <= the reserve's `max_age_price_seconds` on the CHAIN clock (Clock sysvar, same read). Exact BigInt throughout; every
 * row carries its RPC context slots. Fails closed (row or cycle) on a wrong owner / size / discriminator / reserve version /
 * market, stale or invalid price, slot spread, RPC error, bad debt, a referrer, or Drift / dSOL. Never signs or sends.
 */
import crypto from "node:crypto";

import { errText, groupSolRpcProviders, isBlockedProtocol } from "./sol_rpc_safety.mjs";
import { KAMINO_MAIN_MARKET } from "./lending_liq_scanner.mjs";
import { base58Encode, SYSVAR_CLOCK_ADDRESS, decodeClock } from "./live_pool_snapshot_writer.mjs";
import {
  KLEND_PROGRAM_ID,
  SPL_TOKEN_PROGRAM_ID,
  SYSVAR_INSTRUCTIONS_ID,
  anchorDiscriminator,
  decodePubkey,
  findProgramAddress,
  getAssociatedTokenAddress,
  normalizeInstruction,
} from "./sol_live_tx_signer.mjs";

export const LIVE_ORDER_CAPABLE = false;
export const FARMS_PROGRAM_ID = "FarmsPZpWu9i7Kky8tPN37rs2TpmMrAZrC7S7vJa91Hr";
export const KLEND_LEN = Object.freeze({ obligation: 3344, reserve: 8624, market: 4664 });
export const KLEND_RESERVE_VERSION = 1n;
const accDisc = (n) => crypto.createHash("sha256").update(`account:${n}`).digest().subarray(0, 8);
export const KLEND_DISC = Object.freeze({ obligation: accDisc("Obligation"), reserve: accDisc("Reserve"), market: accDisc("LendingMarket") });
export const LIQUIDATION_PRICE_CHECKS = 0b10_0011; // PRICE_LOADED | PRICE_AGE_CHECKED | PRICE_USAGE_ALLOWED (last_update.rs)
export const KLEND_FEED_RPC_METHODS = Object.freeze(new Set(["getProgramAccounts", "getMultipleAccounts"]));
const ZERO_PK = "11111111111111111111111111111111";
/** klend `utils/consts.rs:95-99` NULL_PUBKEY ("nu11111..."): a DISABLED oracle slot, exactly like the all-zero key. */
export const KLEND_NULL_PUBKEY = base58Encode(Buffer.from([11, 193, 238, 216, 208, 116, 241, 195, 55, 212, 76, 22, 75, 202, 40, 216, 76, 206, 27, 169, 138, 64, 177, 28, 19, 90, 156, 0, 0, 0, 0, 0]));
const ONE = 1n << 60n;
const U64_MAX = (1n << 64n) - 1n;

export class KlendFeedRefusal extends Error {
  constructor(code, detail = "") {
    super(`${code}${detail ? `: ${errText(detail, 160)}` : ""}`);
    this.name = "KlendFeedRefusal";
    this.code = code;
  }
}
const refuse = (code, detail) => {
  throw new KlendFeedRefusal(code, detail);
};

function klendBytes(acc, kind) {
  const owner = String(acc?.owner ?? "");
  if (isBlockedProtocol(owner)) refuse("BLOCKED_PROTOCOL_DRIFT", `${kind} owner`);
  if (owner !== KLEND_PROGRAM_ID) refuse("WRONG_OWNER", kind);
  const b = acc.data;
  if (!Buffer.isBuffer(b) || b.length !== KLEND_LEN[kind]) refuse("ACCOUNT_LENGTH_MISMATCH", kind);
  if (!b.subarray(0, 8).equals(KLEND_DISC[kind])) refuse("WRONG_DISCRIMINATOR", kind);
  const u64 = (o) => b.readBigUInt64LE(o);
  const u128 = (o) => u64(o) | (u64(o + 8) << 64n);
  return { b, u8: (o) => b[o], u16: (o) => b.readUInt16LE(o), u64, u128, u256: (o) => u128(o) | (u128(o + 16) << 128n), pk: (o) => base58Encode(b.subarray(o, o + 32)) };
}

export function decodeKlendObligation(acc) {
  const r = klendBytes(acc, "obligation");
  const deposits = [];
  const borrows = [];
  for (let i = 0; i < 8; i++) {
    const o = 96 + i * 136;
    if (r.pk(o) !== ZERO_PK) deposits.push({ reserve: r.pk(o), depositedAmount: r.u64(o + 32) });
  }
  for (let i = 0; i < 5; i++) {
    const o = 1208 + i * 200;
    if (r.pk(o) !== ZERO_PK) borrows.push({ reserve: r.pk(o), cumulativeBorrowRateBsf: r.u256(o + 32), borrowedAmountSf: r.u128(o + 88) });
  }
  return { lastUpdateSlot: r.u64(16), lendingMarket: r.pk(32), owner: r.pk(64), deposits, borrows, elevationGroup: r.u8(2285), hasDebt: r.u8(2287), referrer: r.pk(2288) };
}

export function decodeKlendReserve(acc) {
  const r = klendBytes(acc, "reserve");
  if (r.u64(8) !== KLEND_RESERVE_VERSION) refuse("UNKNOWN_ACCOUNT_VERSION", `reserve version ${r.u64(8)}`);
  const c = 4856; // ReserveConfig
  const eg = [...r.b.subarray(5480, 5500)].filter((x) => x !== 0);
  return {
    // LastUpdate { slot u64 @16, stale u8 @24, price_status u8 @25 } (state/last_update.rs:55-69)
    lastUpdateSlot: r.u64(16), stale: r.u8(24), priceStatus: r.u8(25), lendingMarket: r.pk(32), farmCollateral: r.pk(64), farmDebt: r.pk(96),
    mint: r.pk(128), supplyVault: r.pk(160), feeVault: r.pk(192), availableAmount: r.u64(224), borrowedAmountSf: r.u128(232),
    marketPriceSf: r.u128(248), marketPriceTs: r.u64(264), mintDecimals: r.u64(272), cumulativeBorrowRateBsf: r.u256(296),
    feesSf: r.u128(344) + r.u128(360) + r.u128(376), tokenProgram: r.pk(408),
    collateralMint: r.pk(2560), collateralSupply: r.u64(2592), collateralSupplyVault: r.pk(2600),
    emergencyMode: r.u8(c + 8), protocolLiquidationFeePct: r.u8(c + 15), liquidationThresholdPct: r.u8(c + 17),
    minLiquidationBonusBps: r.u16(c + 18), maxLiquidationBonusBps: r.u16(c + 20), flashLoanFeeSf: r.u64(c + 48),
    // TokenInfo @ c+176 (state/token_info.rs:22-57): max_twap_divergence_bps +56, max_age_price +64, max_age_twap +72,
    // scope { price_feed +80, price_chain [u16;4] +112, twap_chain [u16;4] +120 }, switchboard { price +128, twap +160 }, pyth +192.
    borrowFactorPct: r.u64(c + 152), maxTwapDivergenceBps: r.u64(c + 232), maxAgePriceSeconds: r.u64(c + 240), maxAgeTwapSeconds: r.u64(c + 248),
    oracles: { scope: r.pk(c + 256), switchboardPrice: r.pk(c + 304), switchboardTwap: r.pk(c + 336), pyth: r.pk(c + 368) },
    scopePriceChain: [0, 1, 2, 3].map((i) => r.u16(c + 288 + 2 * i)), scopeTwapChain: [0, 1, 2, 3].map((i) => r.u16(c + 296 + 2 * i)),
    elevationGroups: eg,
  };
}

export function decodeKlendLendingMarket(acc) {
  const r = klendBytes(acc, "market");
  const groups = new Map();
  for (let i = 0; i < 32; i++) {
    const o = 200 + i * 72;
    if (r.u8(o + 2) !== 0) groups.set(r.u8(o + 2), { maxLiquidationBonusBps: r.u16(o), liquidationThresholdPct: r.u8(o + 4), debtReserve: r.pk(o + 8) });
  }
  return {
    emergencyMode: r.u8(122), closeFactorPct: r.u8(126), insolvencyLtvPct: r.u8(127),
    // min_full_liquidation_value_threshold (whole USD): a borrow worth less must be repaid in FULL (liquidation_operations.rs).
    minFullLiquidationUsd: r.u64(128), maxLiquidatableUsdAtOnce: r.u64(136), groups, priceTriggeredLiquidationDisabled: r.u8(3307),
    // W69 verified encoder (offsets from klend-interface offset_of!, golden fixture): liquidation priority skip thresholds
    // (whole USD; u64::MAX on Main Market = rule off) and the permissioning authority (non-default = permissioned market).
    minValueSkipLtvChecksUsd: r.u64(3240), minValueSkipBfChecksUsd: r.u64(3280), permissioningAuthority: r.pk(3400),
  };
}

const enabledKey = (k) => (typeof k === "string" && k !== ZERO_PK && k !== KLEND_NULL_PUBKEY ? k : null);
const isChain = (c, v) => Array.isArray(c) && c.length === 4 && c.every((x) => x === v);
const validChain = (c) => Array.isArray(c) && c.length === 4 && !isChain(c, 0xffff) && !isChain(c, 0);

/**
 * The oracle accounts klend's `refresh_reserve` accepts for this reserve, or a refusal. klend c3258aaa:
 * - a slot is enabled iff its key is neither `Pubkey::default()` nor NULL_PUBKEY (state/token_info.rs:234-236 scope,
 *   271-277 switchboard price / twap, 309-311 pyth); a DISABLED slot must be passed as `None`
 *   (`check_*_acc_matches`, token_info.rs:145-182), i.e. the KLend program id (Anchor Option<Account>,
 *   libs/klend-interface/src/util.rs:4-23); the switchboard TWAP account is `None` whenever switchboard is disabled;
 * - at least one of scope / switchboard / pyth must be enabled and an enabled scope needs a price chain
 *   (`is_valid`, token_info.rs:103-109, 238-241) -> RESERVE_NO_ORACLE / RESERVE_ORACLE_CONFIG_INVALID;
 * - with the TWAP check on (max_twap_divergence_bps > 0) max_age_twap must be > 0 and every enabled source needs a TWAP
 *   (`is_twap_config_valid`, token_info.rs:118-143) -> RESERVE_ORACLE_CONFIG_INVALID.
 * Any of these makes `validate_token_info_config` (handler_refresh_reserve.rs:23-31) revert, so the plan is refused here.
 */
export function klendReserveOracleAccounts(res) {
  const o = res?.oracles ?? refuse("RESERVE_FIELD_MISSING", "oracles");
  for (const k of ["maxTwapDivergenceBps", "maxAgeTwapSeconds"]) if (typeof res[k] !== "bigint") refuse("RESERVE_FIELD_MISSING", k);
  const scope = enabledKey(o.scope);
  const pyth = enabledKey(o.pyth);
  const switchboardPrice = enabledKey(o.switchboardPrice);
  const switchboardTwap = switchboardPrice ? enabledKey(o.switchboardTwap) : null;
  if (!scope && !pyth && !switchboardPrice) refuse("RESERVE_NO_ORACLE", String(res.mint));
  if (scope && !validChain(res.scopePriceChain)) refuse("RESERVE_ORACLE_CONFIG_INVALID", "scope price chain");
  if (res.maxTwapDivergenceBps > 0n) {
    if (res.maxAgeTwapSeconds === 0n) refuse("RESERVE_ORACLE_CONFIG_INVALID", "twap max age 0");
    if (scope && !validChain(res.scopeTwapChain)) refuse("RESERVE_ORACLE_CONFIG_INVALID", "scope twap chain");
    if (switchboardPrice && !switchboardTwap) refuse("RESERVE_ORACLE_CONFIG_INVALID", "switchboard twap");
  }
  return { pyth, switchboardPrice, switchboardTwap, scope };
}

/**
 * Reserve gate: Main Market, not Drift, not emergency, klend's own staleness flag clear, a refreshable oracle config, and
 * the protocol's cached oracle price with its status bits and max age on the chain clock. `LastUpdate::is_stale`
 * (state/last_update.rs:120-126) treats `stale != 0` as stale whatever the cached price bits (`mark_stale`, :115-117, keeps
 * them, e.g. after `update_reserve_config` or a flash borrow, lending_operations.rs:2732,3389), so the cached state is not
 * used -> RESERVE_STALE.
 */
export function checkReservePrice(res, clockUnixTs) {
  if (res.lendingMarket !== KAMINO_MAIN_MARKET) refuse("UNVERIFIED_KAMINO_MARKET", "reserve market");
  if (isBlockedProtocol(res.mint)) refuse("BLOCKED_PROTOCOL_DRIFT", "reserve mint");
  if (res.emergencyMode !== 0) refuse("RESERVE_EMERGENCY_MODE");
  if (res.stale !== 0) refuse("RESERVE_STALE", String(res.mint));
  klendReserveOracleAccounts(res);
  if (res.marketPriceSf === 0n || (res.priceStatus & LIQUIDATION_PRICE_CHECKS) !== LIQUIDATION_PRICE_CHECKS) refuse("ORACLE_PRICE_INVALID", res.mint);
  const now = BigInt(clockUnixTs);
  if (res.marketPriceTs > now || now - res.marketPriceTs > res.maxAgePriceSeconds) refuse("ORACLE_PRICE_STALE", res.mint);
}

const micros = (sf) => (sf * 1_000_000n) >> 60n;
const microsCeil = (sf) => (sf * 1_000_000n + ONE - 1n) >> 60n;

// -----------------------------------------------------------------------------
// klend `Fraction` = fixed::types::U68F60 (utils/fraction.rs:2; `fixed` 1.23.1 per klend Cargo.lock), restated bit-for-bit on
// BigInt bits. `fixed` truncates every Mul / Div (wide product >> 60, (a << 60) / b); integer divisors truncate the bits;
// floor / ceil are exact. Any result outside u128 (klend would panic) refuses FIXED_POINT_OVERFLOW (fail closed). Round 3:
// rounds 1-2 floored the bonus to whole bp and used `v x pct / 100`, assuming every floor is a lower bound; the protocol fee
// `W - W / (1 + b)` RISES with b, so a floored bonus under-charged the fee and over-stated the redeemed liquidity (Codex 220
// vs klend 218). Every step below is klend's own expression, in klend's order.
// -----------------------------------------------------------------------------
const U128_MAX = (1n << 128n) - 1n;
const fx = (v, what) => (v < 0n || v > U128_MAX ? refuse("FIXED_POINT_OVERFLOW", what) : v);
const fmin = (a, b) => (a < b ? a : b);
const fmax = (a, b) => (a > b ? a : b);
export const KlendFraction = Object.freeze({
  ONE,
  mul: (a, b) => fx((a * b) >> 60n, "mul"),
  div: (a, b) => (b === 0n ? refuse("FIXED_POINT_OVERFLOW", "division by zero") : fx((a << 60n) / b, "div")),
  sub: (a, b) => fx(a - b, "sub"),
  fromNum: (n) => fx(BigInt(n) << 60n, "from_num"),
  /** FractionExtra::from_percent / from_bps (utils/fraction.rs:120-129): Fraction::from_num(x) / 100 | 10_000 (truncating). */
  fromPercent: (p) => (BigInt(p) << 60n) / 100n,
  fromBps: (b) => (BigInt(b) << 60n) / 10_000n,
  floor: (a) => a >> 60n,
  ceil: (a) => (a + ONE - 1n) >> 60n,
  /** FractionExtra::full_mul_int_ratio (utils/fraction.rs:147-156): U256(bits) x n / d. */
  fullMulIntRatio: (a, n, d) => fx((a * n) / d, "full_mul_int_ratio"),
});
const F = KlendFraction;
/** `fraction!(0.99)` (liquidation_operations.rs:385) as U68F60 bits, printed by fixed-macro 1.2.0 in the Rust reference. */
export const KLEND_FRACTION_0_99 = 1141392289560778506n;

/** liquidity_amount_to_market_value (reserve.rs:1370-1373): amount.full_mul_int_ratio(market_price_sf, 10^decimals x ONE). */
const mvSf = (amountSf, res) => F.fullMulIntRatio(amountSf, res.marketPriceSf, 10n ** res.mintDecimals * ONE);

/** `CollateralExchangeRate` (reserve.rs:670-673, 1559-1568): total_supply (reserve.rs:1277-1282) / cToken supply, else ONE. */
function klendExchangeRate(res) {
  const liqSf = F.sub((res.availableAmount << 60n) + res.borrowedAmountSf, res.feesSf);
  return res.collateralSupply === 0n || liqSf === 0n ? { supply: 1n, liqSf: ONE } : { supply: res.collateralSupply, liqSf };
}
/** fraction_collateral_to_liquidity (reserve.rs:1629-1657): BigFraction (c x liquidity >> 60) / supply. */
const fracCollToLiq = (x, cSf) => fx(((cSf * x.liqSf) >> 60n) / x.supply, "collateral_to_liquidity");
/** collateral_to_liquidity (reserve.rs:1598-1601): floor of the above. */
const collToLiq = (x, c) => F.floor(fracCollToLiq(x, F.fromNum(c)));
/** liquidity_to_collateral (reserve.rs:1704-1730): floor(BigFraction::from_num(supply x l) / liquidity). */
const liqToColl = (x, l) => F.floor(fx(((x.supply * l) << 120n) / x.liqSf, "liquidity_to_collateral"));
/** liquidity_to_collateral_ceil (reserve.rs:1694-1701, 1733-1736): ceil((from_num(l) x supply).div_ceil(liquidity)). */
const liqToCollCeil = (x, l) => F.ceil(fx(((((l << 60n) * x.supply) << 60n) + x.liqSf - 1n) / x.liqSf, "liquidity_to_collateral_ceil"));
/** total_redeemable_collateral_amount (reserve.rs:396-405): ceil(avail -> shares) unless that over-redeems, else floor. */
function klendTotalRedeemableCollateral(res) {
  const x = klendExchangeRate(res);
  const ceiled = liqToCollCeil(x, res.availableAmount);
  return collToLiq(x, ceiled) <= res.availableAmount ? ceiled : liqToColl(x, res.availableAmount);
}
/**
 * ReserveLiquidity::repay (reserve.rs:1299-1320): total_available_amount += repay_amount (checked u64 add);
 * borrowed_amount_sf -= min(settle_amount, borrowed_amount_sf). liquidate_obligation applies it to the REPAY reserve in
 * repay_and_withdraw_from_obligation_post_liquidation (lending_operations.rs:2309-2317 -> 3575-3593) BEFORE it refreshes the
 * withdraw reserve and reads total_redeemable_collateral_amount (:2323-2334), and before post_liquidate_redeem reads the
 * exchange rate and redeems (:2626, 2643-2650). When both are the same reserve, the redemption sees the post-repay state.
 */
function klendReserveAfterRepay(res, repayAmount, settleSf) {
  const availableAmount = res.availableAmount + repayAmount;
  if (availableAmount > U64_MAX) refuse("FIXED_POINT_OVERFLOW", "total_available_amount + repay_amount");
  return { ...res, availableAmount, borrowedAmountSf: res.borrowedAmountSf - fmin(settleSf, res.borrowedAmountSf) };
}

/**
 * The liquidator's outcome exactly as klend c3258aaa computes it for a settled debt of `debtLiquidationSf` (Fraction bits:
 * klend's min(max_liquidatable, from_num(liquidity_amount), borrowed_amount), liquidation_operations.rs:115-138) at the
 * Fraction bonus `bonusRateSf` (calculate_liquidation_bonus, :375-437):
 * - ratio = debt / borrowed; TLV = borrowed_value x ratio x (bonus + 1) (:109, 140-143);
 * - calculate_liquidation_amounts (:322-373): TLV > value -> the whole deposit, settle = debt x (value / TLV) (full
 *   liquidation: the whole debt); TLV = value -> the whole deposit; else floor(from_num(deposited) x (TLV / value)), 1 share
 *   for a dust full liquidation; repay = ceil(settle);
 * - protocol fee in SHARES = ceil((W - W / (1 + bonus)) x from_percent(pct)), capped at W (:821-845;
 *   post_liquidate_redeem, lending_market/lending_operations.rs:2630-2638);
 * - redeemed shares = min(liquidator shares, min(W, total_redeemable_collateral_amount)) (lending_operations.rs:2330-2333, 2643);
 * - redeemed liquidity = collateral_to_liquidity(shares) (redeem_collateral, reserve.rs:565-585); kept shares count toward
 *   the on-chain minimum as their liquidity equivalent (lending_operations.rs:2680-2685).
 * - `sameReserve` (repay reserve == withdraw reserve, which klend permits: the handler nets the vault check,
 *   handler_liquidate_obligation_and_redeem_reserve_collateral.rs:236-251): the redeemable cap and the exchange rate are
 *   read AFTER ReserveLiquidity::repay(repay_amount, settle) (klendReserveAfterRepay); TLV and seized shares are not (they
 *   come from calculate_liquidation, before the repay).
 * Legacy inputs `bonusBps` / `debtLiquidationAmount` are converted with from_bps / from_num (exact for whole-bp bonuses).
 * Interest the in-tx refresh accrues after the cached slot is not modelled (it only raises the exchange rate).
 */
export function klendLiquidationRedeemOutcome({ withdrawRes, depositedShares, depositValueSf, repayValueSf, borrowedSf, debtLiquidationSf, debtLiquidationAmount, bonusRateSf, bonusBps, fullLiquidation, sameReserve = false }) {
  const bonusRate = bonusRateSf ?? F.fromBps(bonusBps);
  const debtLiq = fmin(debtLiquidationSf ?? F.fromNum(debtLiquidationAmount), borrowedSf);
  const mult = bonusRate + ONE;
  const tlv = F.mul(F.mul(repayValueSf, F.div(debtLiq, borrowedSf)), mult);
  let withdrawShares;
  let settleSf = debtLiq;
  if (tlv > depositValueSf) {
    withdrawShares = depositedShares;
    if (!fullLiquidation) settleSf = F.mul(debtLiq, F.div(depositValueSf, tlv));
  } else if (tlv === depositValueSf) withdrawShares = depositedShares;
  else {
    const f = F.mul(F.fromNum(depositedShares), F.div(tlv, depositValueSf));
    withdrawShares = fullLiquidation && f < ONE ? 1n : F.floor(f);
  }
  const w = F.fromNum(withdrawShares);
  const feeRaw = F.ceil(F.mul(F.sub(w, F.div(w, mult)), F.fromPercent(withdrawRes.protocolLiquidationFeePct)));
  const protocolFeeShares = fmin(feeRaw, withdrawShares);
  const liquidatorShares = withdrawShares - protocolFeeShares;
  const repayAmount = F.ceil(settleSf);
  const postRes = sameReserve ? klendReserveAfterRepay(withdrawRes, repayAmount, settleSf) : withdrawRes;
  const redeemable = klendTotalRedeemableCollateral(postRes);
  const redeemedShares = fmin(liquidatorShares, fmin(withdrawShares, redeemable));
  const x = klendExchangeRate(postRes);
  const redeemedLiquidity = redeemedShares === 0n ? 0n : collToLiq(x, redeemedShares);
  const keptShares = liquidatorShares - redeemedShares;
  return { tlvSf: tlv, settleSf, repayAmount, withdrawShares, protocolFeeShares, liquidatorShares, redeemableShares: redeemable, redeemedShares,
    redeemedLiquidity, keptShares, liquidityEquivalent: redeemedLiquidity + collToLiq(x, keptShares) };
}

/**
 * Pure health + liquidation sizing of one decoded obligation against decoded reserves / market and the chain clock, in klend's
 * own Fraction arithmetic (refresh_obligation, lending_operations.rs:1681-1701, 1837-1854; obligation.rs:249-267).
 * Returns `{ liquidatable: false, ... }`, or a scanner input row (`lending_liq_scanner.evaluateLendingLiquidation` shape).
 */
export function evaluateKlendObligation({ address, obligation: ob, reserves, market, clockUnixTs, obligationSlot, reserveSlot, swapVenue = "orca_whirlpool" }) {
  if (ob.lendingMarket !== KAMINO_MAIN_MARKET) refuse("UNVERIFIED_KAMINO_MARKET", "obligation market");
  if (!ob.borrows.length) return { liquidatable: false, reason: "NO_DEBT" };
  const group = ob.elevationGroup === 0 ? null : market.groups.get(ob.elevationGroup) ?? refuse("ELEVATION_GROUP_UNKNOWN", String(ob.elevationGroup));
  const get = (k) => reserves.get(k) ?? refuse("RESERVE_MISSING", k);
  let deposited = 0n, unhealthy = 0n, debt = 0n, bfDebt = 0n;
  const deps = ob.deposits.map((d) => {
    const res = get(d.reserve);
    checkReservePrice(res, clockUnixTs);
    // calculate_obligation_collateral_market_value (lending_operations.rs:3616-3628)
    const v = mvSf(fracCollToLiq(klendExchangeRate(res), F.fromNum(d.depositedAmount)), res);
    const thr = BigInt(group ? group.liquidationThresholdPct : res.liquidationThresholdPct);
    deposited = fx(deposited + v, "deposited_value");
    unhealthy = fx(unhealthy + F.mul(v, F.fromPercent(thr)), "unhealthy_borrow_value");
    return { ...d, res, value: v, thr };
  });
  const bors = ob.borrows.map((x) => {
    const res = get(x.reserve);
    checkReservePrice(res, clockUnixTs);
    // ObligationLiquidity::accrue_interest (obligation.rs:904-925, 956-970): U256 amount x new / former.
    if (x.cumulativeBorrowRateBsf === 0n || res.cumulativeBorrowRateBsf < x.cumulativeBorrowRateBsf) refuse("NEGATIVE_INTEREST", x.reserve);
    const borrowedSf = fx((x.borrowedAmountSf * res.cumulativeBorrowRateBsf) / x.cumulativeBorrowRateBsf, "borrowed_amount_sf");
    const v = mvSf(borrowedSf, res);
    debt = fx(debt + v, "borrowed_assets_market_value");
    // borrow_factor_f (reserve.rs:267-275, 1919-1924): ONE in an elevation group, else max(ONE, from_percent(bf)).
    bfDebt = fx(bfDebt + F.mul(v, group ? ONE : fmax(ONE, F.fromPercent(res.borrowFactorPct))), "borrow_factor_adjusted_debt_value");
    return { ...x, res, value: v, borrowedSf };
  });
  const base = { deposited, unhealthy, debt, bfDebt };
  if (deposited === 0n || market.priceTriggeredLiquidationDisabled) return { liquidatable: false, reason: "OBLIGATION_HEALTHY", ...base };
  // check_liquidate_obligation (liquidation_operations.rs:241-249): user_ltv < unhealthy_loan_to_value -> healthy.
  const userLtv = F.div(bfDebt, deposited);
  const maxLtv = F.div(unhealthy, deposited);
  const noBfLtv = F.div(debt, deposited);
  if (userLtv < maxLtv) return { liquidatable: false, reason: "OBLIGATION_HEALTHY", ...base };
  // calculate_liquidation_bonus bad-debt branch (:385-404) is not modelled -> refused.
  if (noBfLtv >= KLEND_FRACTION_0_99) refuse("BAD_DEBT_UNSUPPORTED");
  // check_permissions_and_strip (utils/permissioning.rs:100): a permissioned market needs its authority's signature.
  if (market.permissioningAuthority !== ZERO_PK) refuse("PERMISSIONED_MARKET", String(market.permissioningAuthority));
  // get_liquidation_params (liquidation_operations.rs:205-220) on LtvExceeded: the repay reserve's raw borrow_factor_pct >=
  // the obligation's highest borrow factor (over borrows worth > min_value_skip_liquidation_bf_checks, 1.0 in a group;
  // lending_operations.rs:1745/1846), and the withdraw reserve's threshold <= the lowest deposit threshold (over deposits
  // worth > min_value_skip_liquidation_ltv_checks with a threshold > 0; lending_operations.rs:1689). u64::MAX = rule off.
  for (const k of ["minValueSkipLtvChecksUsd", "minValueSkipBfChecksUsd"]) if (typeof market[k] !== "bigint") refuse("MARKET_FIELD_MISSING", k);
  const bfPct = (res) => (group ? 100n : res.borrowFactorPct > 100n ? res.borrowFactorPct : 100n);
  const highestBf = bors.filter((b) => b.value > market.minValueSkipBfChecksUsd << 60n).reduce((m, b) => (bfPct(b.res) > m ? bfPct(b.res) : m), 100n);
  const lowestThr = deps.filter((d) => d.thr > 0n && d.value > market.minValueSkipLtvChecksUsd << 60n).reduce((m, d) => (d.thr < m ? d.thr : m), 255n);
  const repay = bors.filter((b) => b.res.borrowFactorPct >= highestBf).reduce((a, b) => (a === null || b.value > a.value ? b : a), null) ?? refuse("NO_PRIORITY_DEBT_RESERVE");
  const withdraw = deps.filter((d) => d.thr > 0n && d.thr <= lowestThr).reduce((a, b) => (a === null || b.value > a.value ? b : a), null) ?? refuse("NO_LIQUIDATABLE_COLLATERAL");
  // calculate_liquidation_bonus (:375-437) + get_emode_max_liquidation_bonus (:286-319), as a Fraction.
  const [cr, dr] = [withdraw.res, repay.res];
  let maxB = BigInt(Math.max(cr.maxLiquidationBonusBps, dr.maxLiquidationBonusBps));
  const g = group?.maxLiquidationBonusBps ?? 0;
  if (group && cr.elevationGroups.includes(ob.elevationGroup) && dr.elevationGroups.includes(ob.elevationGroup) && g !== 0 && g <= cr.maxLiquidationBonusBps && g <= dr.maxLiquidationBonusBps && BigInt(g) < maxB) maxB = BigInt(g);
  const minBonus = fmax(F.fromBps(Math.max(cr.minLiquidationBonusBps, dr.minLiquidationBonusBps)), userLtv - maxLtv);
  const bonusRate = fmin(fmin(minBonus, F.fromBps(maxB)), F.sub(ONE, noBfLtv));
  const mult = bonusRate + ONE;
  // Whole bp, floored after adding one ulp: from_bps(b) truncates b x 2^60 / 10_000 by < 1 ulp, so a configured whole-bp
  // bonus reads back as b (not b - 1); any other rate floors (a lower bound for the scanner's profit estimate). Reporting /
  // scanner input only: every amount below uses the exact `bonusRate` (`liqBonusRateSf` on the row).
  const bonus = ((bonusRate + 1n) * 10_000n) >> 60n;
  if (bonus < 1n || bonusRate > F.fromBps(2_500)) refuse("LIQUIDATION_BONUS_OUT_OF_RANGE", String(bonus));
  // calculate_liquidation: a borrow valued below min_full_liquidation_value_threshold must be repaid in FULL (a smaller repay
  // reverts RepayTooSmallForFullLiquidation) and the close factor / at-once caps do not apply; if its bonus-inclusive value
  // exceeds the chosen deposit, klend still settles the full debt for only that deposit (a loss), so that is refused here.
  if (typeof market.minFullLiquidationUsd !== "bigint") refuse("MARKET_FIELD_MISSING", "minFullLiquidationUsd");
  const fullLiquidation = repay.value < market.minFullLiquidationUsd << 60n;
  let maxRepay;
  let klendMaxLiquidatableSf = repay.borrowedSf;
  let klendCapBinds = false;
  if (fullLiquidation) {
    if (F.mul(F.mul(repay.value, ONE), mult) > withdraw.value) refuse("FULL_LIQUIDATION_COLLATERAL_SHORTFALL", `${micros(withdraw.value)} < ${microsCeil(repay.value)} x (1 + ${bonus} bp)`);
    if (repay.value > market.maxLiquidatableUsdAtOnce << 60n) refuse("FULL_LIQUIDATION_ABOVE_MAX_AT_ONCE");
    maxRepay = repay.value;
  } else {
    // max_liquidatable_borrowed_amount LtvExceeded (:52-74; lending_market.rs:510-520), then the evaluator's own cap: never
    // more debt than the chosen deposit covers with its bonus (TLV <= deposit value).
    const cf = userLtv > F.fromPercent(market.insolvencyLtvPct) ? ONE : F.fromPercent(market.closeFactorPct);
    const maxMv = fmin(fmin(F.mul(debt, cf), repay.value), F.fromNum(market.maxLiquidatableUsdAtOnce));
    klendMaxLiquidatableSf = F.mul(repay.borrowedSf, F.div(maxMv, repay.value));
    const seizeCap = F.div(withdraw.value, mult);
    klendCapBinds = maxMv <= seizeCap;
    maxRepay = fmin(maxMv, seizeCap);
  }
  // Raw debt units. When klend's own max binds, ask ceil(max): klend settles min(max, from_num(ask)) = max exactly (an
  // over-ask is clamped, never taken) and repays ceil(max) = the ask. When the evaluator's collateral cap binds, floor it
  // (never ask past the cap). A FULL liquidation must cover the whole (still accruing) borrow: ceiled + 1 bp + 1 unit.
  const full = F.ceil(repay.borrowedSf);
  const liquidityAmount = fullLiquidation ? full + full / 10_000n + 1n
    : klendCapBinds ? F.ceil(klendMaxLiquidatableSf) : F.floor(F.mul(repay.borrowedSf, F.div(maxRepay, repay.value)));
  if (liquidityAmount < 1n || liquidityAmount > U64_MAX) refuse("LIQUIDATION_TOO_SMALL", String(liquidityAmount));
  // klend settles min(max_liquidatable, from_num(liquidity_amount)) (full: the whole borrow), :115-138.
  const debtLiquidationSf = fullLiquidation ? repay.borrowedSf : fmin(klendMaxLiquidatableSf, fmin(F.fromNum(liquidityAmount), repay.borrowedSf));
  // Liquidator's withdraw-side outcome in klend's own units. Off-chain only: the executor sets min_received below
  // `expectedWithdrawLiquidity` and klend enforces it on chain (LiquidationRewardTooSmall). Shares klend could not redeem stay
  // cTokens the flash execution cannot swap -> WITHDRAW_RESERVE_ILLIQUID (fail closed rather than size a swap off them).
  const out = klendLiquidationRedeemOutcome({ withdrawRes: cr, depositedShares: withdraw.depositedAmount, depositValueSf: withdraw.value, repayValueSf: repay.value,
    borrowedSf: repay.borrowedSf, debtLiquidationSf, bonusRateSf: bonusRate, fullLiquidation, sameReserve: repay.reserve === withdraw.reserve });
  // klend reverts LiquidationTooSmall on a zero collateral withdrawal (lending_operations.rs:3588-3590).
  if (out.withdrawShares === 0n || out.liquidatorShares === 0n) refuse("LIQUIDATION_TOO_SMALL", `${out.withdrawShares} collateral shares`);
  if (out.keptShares > 0n || out.redeemedLiquidity === 0n) refuse("WITHDRAW_RESERVE_ILLIQUID", `${out.redeemedShares} of ${out.liquidatorShares} shares redeemable`);
  const expectedWithdrawLiquidity = out.redeemedLiquidity;
  let thrBp = (unhealthy * 10_000n + deposited - 1n) / deposited;
  if (thrBp < 1n) thrBp = 1n;
  return {
    liquidatable: true, ...base,
    obligationId: address, protocol: "klend", programId: KLEND_PROGRAM_ID, flashProvider: "klend", swapVenue,
    collateralAsset: cr.mint, collateralMint: cr.mint, debtAsset: dr.mint, debtMint: dr.mint,
    collateralValueUsdMicros: micros(deposited), debtValueUsdMicros: micros(bfDebt), liqThresholdBp: thrBp > 10_000n ? 10_000n : thrBp,
    closeFactorBp: 10_000n, liqBonusBp: bonus, liqBonusRateSf: bonusRate, protocolLiqFeeBp: BigInt(cr.protocolLiquidationFeePct) * 100n,
    // A full liquidation rounds UP (klend clamps an over-repay to the borrowed amount; an under-repay reverts).
    maxRepayUsdMicros: fullLiquidation ? microsCeil(maxRepay) : micros(maxRepay), fullLiquidation,
    kaminoReserve: { lendingMarket: KAMINO_MAIN_MARKET, flashLoanFeeSf: dr.flashLoanFeeSf, referralFeeBps: 0n },
    dataSlot: obligationSlot < reserveSlot ? obligationSlot : reserveSlot,
    source: { kind: "klend_live_rpc", obligationSlot, reserveSlot, clockUnixTs: BigInt(clockUnixTs) },
    kaminoLiquidation: { obligation: address, repayReserve: repay.reserve, withdrawReserve: withdraw.reserve, liquidityAmount, expectedWithdrawLiquidity,
      expectedWithdrawCollateral: out.withdrawShares, protocolFeeCollateral: out.protocolFeeShares, debtMintDecimals: dr.mintDecimals, collateralMintDecimals: cr.mintDecimals },
  };
}

// -----------------------------------------------------------------------------
// Encoder: [refresh other reserves..., refresh repay, refresh withdraw, refresh_obligation, liquidate_..._v2]
// (klend-interface helpers/liquidate.rs + instructions/{refresh,liquidate}.rs).
// -----------------------------------------------------------------------------

export const KLEND_IX_DISC = Object.freeze({
  refreshReserve: anchorDiscriminator("refresh_reserve"),
  refreshObligation: anchorDiscriminator("refresh_obligation"),
  liquidateV2: anchorDiscriminator("liquidate_obligation_and_redeem_reserve_collateral_v2"),
});
const m = (pubkey, isWritable = false, isSigner = false) => ({ pubkey, isSigner, isWritable });
const opt = (k, w) => m(enabledKey(k) ?? KLEND_PROGRAM_ID, Boolean(enabledKey(k)) && w);
const ix = (keys, data, label) => normalizeInstruction({ programId: KLEND_PROGRAM_ID, keys, data }, label);
const u64le = (v, what) => {
  if (typeof v !== "bigint" || v < 0n || v > U64_MAX) refuse("INVALID_AMOUNT", what);
  const b = Buffer.alloc(8);
  b.writeBigUInt64LE(v);
  return b;
};

export function klendRefreshReserveIx(address, res) {
  const o = klendReserveOracleAccounts(res);
  return ix([m(address, true), m(res.lendingMarket), opt(o.pyth), opt(o.switchboardPrice), opt(o.switchboardTwap), opt(o.scope)], KLEND_IX_DISC.refreshReserve, "refreshReserve");
}

export function buildKlendLiquidationInstructions({ liquidator, obligationAddress, obligation: ob, reserves, repayReserve, withdrawReserve, liquidityAmount, minReceivedLiquidityAmount, maxAllowedLtvOverridePercent = 0n }) {
  if (ob.referrer !== ZERO_PK) refuse("REFERRER_UNSUPPORTED", "referrer token-state accounts are not encoded");
  if (ob.lendingMarket !== KAMINO_MAIN_MARKET) refuse("UNVERIFIED_KAMINO_MARKET");
  if (typeof liquidityAmount !== "bigint" || liquidityAmount < 1n) refuse("INVALID_AMOUNT", "liquidityAmount");
  const get = (k) => reserves.get(k) ?? refuse("RESERVE_MISSING", k);
  const rp = get(repayReserve);
  const wd = get(withdrawReserve);
  if (!ob.borrows.some((b) => b.reserve === repayReserve) || !ob.deposits.some((d) => d.reserve === withdrawReserve)) refuse("RESERVE_NOT_IN_OBLIGATION");
  const order = [...ob.deposits.map((d) => d.reserve), ...ob.borrows.map((b) => b.reserve)];
  const remaining = order.map((k) => m(k, true));
  const others = [...new Set(order)].filter((k) => k !== repayReserve && k !== withdrawReserve);
  const farm = (state) => (state === ZERO_PK ? [opt(null), opt(null)] : [m(findProgramAddress(["user", decodePubkey(state), decodePubkey(obligationAddress)], FARMS_PROGRAM_ID).address, true), m(state, true)]);
  const keys = [
    m(liquidator, false, true), m(obligationAddress, true), m(KAMINO_MAIN_MARKET), m(findProgramAddress(["lma", decodePubkey(KAMINO_MAIN_MARKET)], KLEND_PROGRAM_ID).address),
    m(repayReserve, true), m(rp.mint), m(rp.supplyVault, true),
    m(withdrawReserve, true), m(wd.mint), m(wd.collateralMint, true), m(wd.collateralSupplyVault, true), m(wd.supplyVault, true), m(wd.feeVault, true),
    m(getAssociatedTokenAddress({ owner: liquidator, mint: rp.mint, tokenProgram: rp.tokenProgram }), true),
    m(getAssociatedTokenAddress({ owner: liquidator, mint: wd.collateralMint, tokenProgram: SPL_TOKEN_PROGRAM_ID }), true),
    m(getAssociatedTokenAddress({ owner: liquidator, mint: wd.mint, tokenProgram: wd.tokenProgram }), true),
    m(SPL_TOKEN_PROGRAM_ID), m(rp.tokenProgram), m(wd.tokenProgram), m(SYSVAR_INSTRUCTIONS_ID),
    ...farm(wd.farmCollateral), ...farm(rp.farmDebt), m(FARMS_PROGRAM_ID), ...remaining,
  ];
  const data = Buffer.concat([KLEND_IX_DISC.liquidateV2, u64le(liquidityAmount, "liquidityAmount"), u64le(minReceivedLiquidityAmount, "minReceivedLiquidityAmount"), u64le(maxAllowedLtvOverridePercent, "maxAllowedLtvOverridePercent")]);
  return [
    ...others.map((k) => klendRefreshReserveIx(k, get(k))),
    klendRefreshReserveIx(repayReserve, rp),
    klendRefreshReserveIx(withdrawReserve, wd),
    ix([m(KAMINO_MAIN_MARKET), m(obligationAddress, true), ...remaining], KLEND_IX_DISC.refreshObligation, "refreshObligation"),
    ix(keys, data, "liquidateV2"),
  ];
}

// -----------------------------------------------------------------------------
// Reader: getProgramAccounts address index (no data) + round-robin getMultipleAccounts windows.
// -----------------------------------------------------------------------------

export function assertKlendFeedRpcMethod(method) {
  if (typeof method !== "string" || !KLEND_FEED_RPC_METHODS.has(method)) refuse("READ_ONLY_RPC_VIOLATION", String(method).slice(0, 40));
  return method;
}

/**
 * Minimal JSON-RPC transport over https (http only on localhost) with this module's 2-method read-only allowlist. `call`
 * tries every URL in order; `providers` (W69) has one `{ provider, call }` per distinct provider, failing over only inside it.
 */
export function createKlendFeedRpcClient({ rpcUrls, fetchImpl = globalThis.fetch, timeoutMs = 8_000 }) {
  const urls = (Array.isArray(rpcUrls) ? rpcUrls : String(rpcUrls ?? "").split(",")).map((s) => String(s).trim()).filter(Boolean);
  for (const u of urls) if (!/^https:\/\//.test(u) && !/^http:\/\/(127\.0\.0\.1|localhost)(:\d+)?\//.test(`${u}/`)) refuse("CONFIG_INVALID", "RPC URLs must be https");
  if (!urls.length || typeof fetchImpl !== "function") refuse("CONFIG_INVALID", "rpc urls / fetch required");
  let id = 0;
  async function callUrls(list, method, params = []) {
    assertKlendFeedRpcMethod(method);
    const errs = [];
    for (const url of list) {
      const ctl = new AbortController();
      const t = setTimeout(() => ctl.abort(), timeoutMs);
      try {
        const res = await fetchImpl(url, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ jsonrpc: "2.0", id: ++id, method, params }), signal: ctl.signal });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const j = await res.json();
        if (!j || j.error) throw new Error(`RPC error ${j?.error?.code ?? "malformed"}`);
        return j.result;
      } catch (err) {
        errs.push(errText(err, 80));
      } finally {
        clearTimeout(t);
      }
    }
    return refuse("RPC_FAILED", `${method}: ${errs.join(" | ")}`);
  }
  const providers = groupSolRpcProviders(urls).map((g) =>
    Object.freeze({ provider: g.provider, call: (method, params) => callUrls(g.indices.map((i) => urls[i]), method, params) }),
  );
  return Object.freeze({ providers: Object.freeze(providers), call: (method, params) => callUrls(urls, method, params) });
}

/** First index i with sorted[i] >= key (sorted.length when none). */
function lowerBound(sorted, key) {
  let lo = 0;
  let hi = sorted.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (sorted[mid] < key) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

const toAccount = (v) => (v && Array.isArray(v.data) && v.data[1] === "base64" ? { owner: String(v.owner ?? ""), data: Buffer.from(String(v.data[0]), "base64") } : null);
/**
 * W69: the Clock sysvar of each provider's read (`[{ slot: context slot, clock: account }]`). Every Clock decodes, is no
 * newer than its own read and within `maxSlotSpread` of it; reads at the same context slot carry identical Clock bytes;
 * against the lowest read, the Clock slot, epoch and unix time never go back, and time advances <= 1 s per slot (+1 s).
 */
export function checkProviderClocks(reads, maxSlotSpread) {
  const decoded = reads.map(({ slot, clock }) => {
    let c;
    try {
      c = decodeClock(clock);
    } catch (err) {
      refuse("PROVIDER_DISAGREEMENT", `clock sysvar unreadable at slot ${slot}: ${errText(err, 80)}`);
    }
    if (c.slot > slot || slot - c.slot > maxSlotSpread) refuse("STALE_SLOT", `clock sysvar slot ${c.slot} vs read slot ${slot}`);
    return { slot, clock, c };
  });
  // W69 #822 round 3: reads at the same context slot carry identical Clock bytes in EVERY same-slot group, not only the lowest
  const bySlot = new Map();
  for (const v of decoded) {
    const first = bySlot.get(v.slot);
    if (!first) bySlot.set(v.slot, v);
    else if (!v.clock.data.equals(first.clock.data)) refuse("PROVIDER_DISAGREEMENT", `different clock sysvars at slot ${v.slot}`);
  }
  const base = decoded.reduce((m, v) => (v.slot < m.slot ? v : m));
  for (const v of decoded) {
    if (v.slot === base.slot) continue; // same slot: byte-identical above
    const dSlot = v.c.slot - base.c.slot;
    const dTime = v.c.unixTimestamp - base.c.unixTimestamp;
    if (dSlot < 0n || v.c.epoch < base.c.epoch || dTime < 0n || dTime > dSlot + 1n) {
      refuse("PROVIDER_DISAGREEMENT", `clock not monotonic between slots ${base.slot} / ${v.slot} (slot +${dSlot}, time +${dTime} s)`);
    }
  }
}
const ctxSlot = (res) => (Number.isSafeInteger(res?.context?.slot) && res.context.slot > 0 ? BigInt(res.context.slot) : refuse("RPC_MALFORMED", "context.slot"));

/** Same owner and bytes (null only equals null). */
const sameAcc = (a, b) => (a === null || b === null ? a === b : a.owner === b.owner && a.data.equals(b.data));
/** Discard codes a re-read may cure (a provider still catching up to the pin); every other code refuses at once. */
const KLEND_REREAD_CURABLE = new Set(["RPC_QUORUM_UNMET", "REPLY_BELOW_MIN_SLOT"]);
/** #850 round 2: the floor of every plan-feeding read: answers from at least this many DISTINCT providers. */
export const KLEND_MIN_PROVIDERS = 2;

/**
 * #850 round 2: the providers a plan-feeding read is asked on, taken from the client at READ time. No list, an empty list,
 * one provider, an unnamed entry or the same provider twice is RPC_QUORUM_UNMET (PROVIDERS_INSUFFICIENT) before any request:
 * a client's wiring can never turn the quorum into "trust the single reply".
 */
export function klendQuorumProviders(rpc, label = "read") {
  const given = rpc?.providers; // read once: the list this read is asked on is the one it is judged by
  const list = Array.isArray(given) ? [...given] : [];
  const names = list.map((p) => (typeof p?.provider === "string" ? p.provider.trim().toLowerCase() : ""));
  const bad = list.some((p) => typeof p?.call !== "function") || names.some((n) => !n);
  if (bad || new Set(names).size !== list.length || list.length < KLEND_MIN_PROVIDERS) {
    refuse("RPC_QUORUM_UNMET", `${label}: PROVIDERS_INSUFFICIENT (${new Set(names.filter(Boolean)).size} distinct of ${list.length} provider entr${list.length === 1 ? "y" : "ies"}; ${KLEND_MIN_PROVIDERS} distinct required)`);
  }
  return list.map((p, i) => ({ provider: names[i], call: p.call }));
}

/**
 * W69 #845 round 3: THE validator for every account-read reply a plan may rest on (the obligation read, the plan read,
 * every retry of either, every provider). Same rule as meme_jito_bot's R5 slot-gated reader (a missing / lagging / failing
 * answer is skipped, never trusted), applied to an all-provider quorum instead of a first-qualifying failover. A reply is
 * USED only if it carries a context slot >= `headFloor` (the cycle head - maxSlotLag) and >= `minContextSlot` (the pin this
 * read sent). Any other reply is a named no-answer, never compared, never returned: STALE_SLOT (below the head bound),
 * REPLY_BELOW_MIN_SLOT (a provider that ignored the pin or answered from an older state), or the provider's own error code.
 * The used replies must come from >= `quorum` DISTINCT providers (#850 round 2: never fewer than 2, whatever the caller
 * asks; a reply's `provider` name is its identity, its index when unnamed), sit at ONE context slot and be byte-equal.
 *   replies: [{ provider?, slot: bigint, accounts: [{ owner, data } | null] } | { provider?, err }]
 *   -> { ok: true, slot, accounts, used, providers (the distinct names of the used replies), discarded }
 *    | { ok: false, code, detail, retrySlot (a higher slot to pin a re-read to, else null), discarded }
 * Pure: no I/O, no clock.
 */
export function validateKlendAccountReplies(replies, { minContextSlot = null, headFloor = null, quorum = 2 } = {}) {
  const need = Math.max(KLEND_MIN_PROVIDERS, Number(quorum) || 0);
  const min = minContextSlot === null || minContextSlot === undefined ? null : BigInt(minContextSlot);
  const floor = headFloor === null || headFloor === undefined ? null : BigInt(headFloor);
  const used = [];
  const discarded = [];
  for (const [i, r] of (Array.isArray(replies) ? replies : []).entries()) {
    const slot = typeof r?.slot === "bigint" && r.slot > 0n && Array.isArray(r.accounts) ? r.slot : null;
    if (slot === null) discarded.push({ i, code: typeof r?.err?.code === "string" ? r.err.code : "RPC_FAILED", slot: null, detail: errText(r?.err ?? "no context slot", 80) });
    else if (floor !== null && slot < floor) discarded.push({ i, code: "STALE_SLOT", slot, detail: `slot ${slot} is below the head bound ${floor}` });
    else if (min !== null && slot < min) discarded.push({ i, code: "REPLY_BELOW_MIN_SLOT", slot, detail: `slot ${slot} is below the requested minContextSlot ${min}` });
    else used.push({ i, ...r });
  }
  const no = (code, detail, retrySlot = null) => ({ ok: false, code, detail, retrySlot, discarded });
  const hi = used.reduce((m, v) => (m === null || v.slot > m ? v.slot : m), null);
  const answeredSlots = new Set([...used, ...discarded].filter((v) => v.slot !== null).map((v) => v.slot));
  const nameOf = (v) => (typeof v.provider === "string" && v.provider ? v.provider : `#${v.i}`);
  const distinct = new Set(used.map(nameOf)).size;
  if (distinct < need) {
    const stale = discarded.find((d) => d.code === "STALE_SLOT");
    if (stale) return no("STALE_SLOT", stale.detail);
    // a used reply plus a lower no-answer: the providers stand at different slots (re-read pinned to the used one)
    if (hi !== null && answeredSlots.size > 1) return no("PROVIDER_SLOT_MISMATCH", `slots ${[...answeredSlots].sort((a, b) => (a < b ? -1 : 1)).join(" / ")}`, hi);
    const named = discarded.find((d) => d.code !== "RPC_FAILED");
    return named ? no(named.code, named.detail) : no("RPC_QUORUM_UNMET", `${distinct} distinct of ${discarded.length + used.length} provider(s) gave a usable answer (${need} required)`);
  }
  if (used.some((v) => v.slot !== hi)) return no("PROVIDER_SLOT_MISMATCH", `slots ${[...new Set(used.map((v) => v.slot))].join(" / ")}`, hi);
  for (const v of used) {
    if (v.accounts.length !== used[0].accounts.length || v.accounts.some((a, k) => !sameAcc(a, used[0].accounts[k]))) return no("PROVIDER_DISAGREEMENT", `different bytes at slot ${hi}`);
  }
  return { ok: true, slot: hi, accounts: used[0].accounts, used: used.map((v) => v.i), providers: [...new Set(used.map(nameOf))], discarded };
}

export function createKlendLiquidationFeed({ rpc, maxObligations = 500, indexRefreshMs = 300_000, maxSlotSpread = 10n, sameSlotAttempts = 4, sameSlotRetryMs = 150, maxIndex = 250_000, nowFn = Date.now, swapVenue = "orca_whirlpool" }) {
  if (!rpc || typeof rpc.call !== "function") refuse("CONFIG_INVALID", "rpc.call required");
  const call = (method, params) => rpc.call(assertKlendFeedRpcMethod(method), params);
  // W69: a client with `providers` (createKlendFeedRpcClient) is read on every distinct provider in parallel; a bare
  // `{ call }` (fixtures) is one view FOR THE SCAN ONLY (candidate discovery; every plan-feeding read below goes through
  // `klendQuorumProviders` + `validateKlendAccountReplies` and re-reads the candidate at build time). Returns each answering provider's projection (>= 2 required, a silence is not a vote).
  const providers = Array.isArray(rpc.providers) ? rpc.providers : null;
  const views = async (method, params, project) => {
    if (!providers) return [project(await call(method, params))];
    if (providers.length < 2) refuse("RPC_QUORUM_UNMET", `${providers.length} distinct provider(s) configured`);
    const settled = await Promise.allSettled(providers.map(async (p) => project(await p.call(assertKlendFeedRpcMethod(method), params))));
    const ok = settled.filter((r) => r.status === "fulfilled").map((r) => r.value);
    if (ok.length >= 2) return ok;
    const named = settled.find((r) => r.status === "rejected" && r.reason?.code !== "RPC_FAILED");
    if (named) throw named.reason;
    return refuse("RPC_QUORUM_UNMET", `${ok.length} of ${providers.length} provider(s) answered ${method}`);
  };
  /**
   * #845 round 3: every provider's getMultipleAccounts outcome, a failure kept as `{ err }` (judged by the validator, never
   * thrown). #850 round 2: only on >= 2 distinct providers (`klendQuorumProviders`); there is no single-view branch.
   */
  const accountReplies = async (keys, pin, label) => {
    const quorum = klendQuorumProviders(rpc, label);
    const params = [keys, { encoding: "base64", commitment: "confirmed", ...(pin ? { minContextSlot: Number(pin) } : {}) }];
    const project = (res) => {
      if (!Array.isArray(res?.value) || res.value.length !== keys.length) refuse("RPC_MALFORMED", "getMultipleAccounts");
      return { slot: ctxSlot(res), accounts: res.value.map(toAccount) };
    };
    const settled = await Promise.allSettled(quorum.map(async (p) => project(await p.call(assertKlendFeedRpcMethod("getMultipleAccounts"), params))));
    return settled.map((r, i) => ({ provider: quorum[i].provider, ...(r.status === "fulfilled" ? r.value : { err: r.reason }) }));
  };
  let index = [];
  let indexAtMs = -Infinity;
  let cursor = 0;
  // F3: the next unread pubkey survives an index refresh, so a full pass resumes instead of restarting at the head.
  let resumeKey = null;
  const multiple = async (keys, minContextSlot) => {
    const got = await views("getMultipleAccounts", [keys, { encoding: "base64", commitment: "confirmed", ...(minContextSlot ? { minContextSlot: Number(minContextSlot) } : {}) }], (res) => {
      if (!Array.isArray(res?.value) || res.value.length !== keys.length) refuse("RPC_MALFORMED", "getMultipleAccounts");
      return { slot: ctxSlot(res), accounts: res.value.map(toAccount) };
    });
    // the lowest slot's view, confirmed byte for byte (decoded, never the encoding) by every other provider. The Clock sysvar
    // is the exception (it changes every slot): it must be identical at the same context slot and otherwise consistent.
    const base = got.reduce((m, v) => (v.slot < m.slot ? v : m));
    const ci = keys.indexOf(SYSVAR_CLOCK_ADDRESS);
    for (const v of got) if (v.accounts.some((a, i) => i !== ci && !sameAcc(a, base.accounts[i]))) refuse("PROVIDER_DISAGREEMENT", `getMultipleAccounts slots ${base.slot} / ${v.slot}`);
    if (ci >= 0 && got.length > 1) checkProviderClocks(got.map((v) => ({ slot: v.slot, clock: v.accounts[ci] })), maxSlotSpread);
    return base;
  };
  async function scan({ headSlot }) {
    const t0 = process.hrtime.bigint();
    const refused = {};
    const bump = (code) => (refused[code] = (refused[code] ?? 0) + 1);
    if (nowFn() - indexAtMs >= indexRefreshMs) {
      const lists = await views("getProgramAccounts", [KLEND_PROGRAM_ID, { encoding: "base64", commitment: "confirmed", withContext: true, dataSlice: { offset: 0, length: 0 },
        filters: [{ dataSize: KLEND_LEN.obligation }, { memcmp: { offset: 0, bytes: base58Encode(KLEND_DISC.obligation) } }, { memcmp: { offset: 32, bytes: KAMINO_MAIN_MARKET } }, { memcmp: { offset: 2287, bytes: "2" } }] }], (res) => {
        if (!Array.isArray(res?.value) || res.value.length > maxIndex) refuse("RPC_MALFORMED", "getProgramAccounts index");
        ctxSlot(res);
        // Sorted (a total order independent of the RPC's own ordering) and de-duplicated, so the round robin is stable.
        return [...new Set(res.value.map((v) => String(v?.pubkey ?? "")).filter((k) => /^[1-9A-HJ-NP-Za-km-z]{32,44}$/.test(k)))].sort();
      });
      // W69: a list that differs between providers is INCOMPLETE (the cycle refuses and keeps the previous index), never a
      // reason to treat the obligations one provider omits as absent.
      if (lists.some((l) => l.length !== lists[0].length || l.some((k, i) => k !== lists[0][i]))) refuse("INDEX_INCOMPLETE", "providers list different obligation sets");
      index = lists[0];
      indexAtMs = nowFn();
      cursor = resumeKey === null ? 0 : lowerBound(index, resumeKey) % (index.length || 1);
    }
    const window = [];
    for (let i = 0; i < Math.min(maxObligations, index.length); i++) window.push(index[(cursor + i) % index.length]);
    cursor = index.length ? (cursor + window.length) % index.length : 0;
    resumeKey = index.length ? index[cursor] : null;
    const decoded = [];
    let maxObligationSlot = null;
    for (let i = 0; i < window.length; i += 100) {
      const keys = window.slice(i, i + 100);
      const got = await multiple(keys);
      if (maxObligationSlot === null || got.slot > maxObligationSlot) maxObligationSlot = got.slot;
      got.accounts.forEach((acc, j) => {
        try {
          decoded.push({ address: keys[j], slot: got.slot, obligation: decodeKlendObligation(acc ?? {}) });
        } catch (err) {
          bump(err.code ?? "DECODE_ERROR");
        }
      });
    }
    const t1 = process.hrtime.bigint();
    const reserveKeys = [...new Set(decoded.flatMap((d) => [...d.obligation.deposits, ...d.obligation.borrows].map((x) => x.reserve)))];
    const obligations = [];
    let observedSlot = null;
    if (decoded.length) {
      // F2: the reserves + Clock read must be at or after EVERY obligation batch (minContextSlot = the newest batch) and its
      // own Clock sysvar no newer than the read and within the spread; an RPC that ignores minContextSlot is refused here.
      const got = await multiple([KAMINO_MAIN_MARKET, SYSVAR_CLOCK_ADDRESS, ...reserveKeys], maxObligationSlot);
      if (got.slot < maxObligationSlot) refuse("STALE_SLOT", "reserve read older than an obligation read");
      observedSlot = got.slot;
      const market = decodeKlendLendingMarket(got.accounts[0] ?? {});
      if (market.emergencyMode !== 0) refuse("MARKET_EMERGENCY_MODE");
      const clock = decodeClock(got.accounts[1]);
      if (clock.slot > got.slot || got.slot - clock.slot > maxSlotSpread) refuse("STALE_SLOT", "clock sysvar vs reserve read");
      if (headSlot !== undefined && headSlot !== null && BigInt(headSlot) - got.slot > maxSlotSpread) refuse("STALE_SLOT", "reserve read behind head");
      const reserves = new Map();
      reserveKeys.forEach((k, i) => {
        try {
          reserves.set(k, decodeKlendReserve(got.accounts[i + 2] ?? {}));
        } catch (err) {
          bump(err.code ?? "DECODE_ERROR");
        }
      });
      for (const d of decoded) {
        try {
          if (got.slot < d.slot || got.slot - d.slot > maxSlotSpread) refuse("STALE_SLOT", "obligation vs reserve read");
          const row = evaluateKlendObligation({ address: d.address, obligation: d.obligation, reserves, market, clockUnixTs: clock.unixTimestamp, obligationSlot: d.slot, reserveSlot: got.slot, swapVenue });
          if (row.liquidatable) obligations.push(row);
        } catch (err) {
          bump(err.code ?? "EVAL_ERROR");
        }
      }
    }
    const t2 = process.hrtime.bigint();
    return { ok: true, observedSlot, obligations, stats: { indexed: index.length, fetched: window.length, decoded: decoded.length, liquidatable: obligations.length, refused, fetchDecodeMs: Number(t1 - t0) / 1e6, evaluateMs: Number(t2 - t1) / 1e6 } };
  }
  /**
   * W69 #845 round 2/3: one getMultipleAccounts answered by EVERY used provider at ONE context slot, byte for byte on every
   * account (the Clock sysvar included: at one slot it has one value). Every read is pinned with `minContextSlot` (first
   * max(headFloor, minSlot), then the highest used slot) and every reply of every read is judged by
   * `validateKlendAccountReplies` against THAT read's pin and the head bound: a reply below either is a named no-answer, never
   * compared, never returned. Providers at different slots are asked again at the highest one; a re-read the providers have
   * not caught up to is asked again; at most `sameSlotAttempts` reads, then the last read's named refusal.
   */
  const multipleAtOneSlot = async (keys, { headFloor = null, minSlot = null, label }) => {
    let pin = headFloor !== null && (minSlot === null || headFloor > minSlot) ? headFloor : minSlot;
    let last = null;
    for (let attempt = 0; attempt < sameSlotAttempts; attempt++) {
      if (attempt > 0 && sameSlotRetryMs > 0) await new Promise((r) => setTimeout(r, sameSlotRetryMs));
      const v = validateKlendAccountReplies(await accountReplies(keys, pin, label), { minContextSlot: pin, headFloor, quorum: KLEND_MIN_PROVIDERS });
      if (v.ok) return v;
      last = v;
      if (v.retrySlot !== null) {
        if (pin === null || v.retrySlot > pin) pin = v.retrySlot;
        continue;
      }
      // the first read has no higher pin of ours to wait for; a re-read may still be waiting for a provider to catch up
      if (attempt === 0 || !KLEND_REREAD_CURABLE.has(v.code)) refuse(v.code, `${label}: ${v.detail}`);
    }
    return refuse(last.code, `${label}: no usable answer at one slot in ${sameSlotAttempts} reads (${last.detail})`);
  };
  /**
   * W69 execution slice: the obligation re-read at build time, then EVERY account the plan depends on (obligation, market,
   * Clock, reserves) read together at ONE slot >= that read, byte-equal on every provider (`multipleAtOneSlot`). With
   * `headSlot` (the cycle head), every read is pinned to >= headSlot - maxSlotLag and refused STALE_SLOT below it; the plan
   * read is pinned to >= the obligation read, and every reply is judged by `validateKlendAccountReplies` (#845 round 3). The plan
   * uses Clock (unix time: oracle age, interest accrual), so Clock is compared at the same slot, never excluded.
   */
  /** The head bound of a read: `headSlot - maxSlotLag` (maxSlotSpread when no lag is given), at least slot 1; null without a head. */
  const headFloorOf = (headSlot, maxSlotLag) => {
    if (headSlot === null || headSlot === undefined) return null;
    const lag = maxSlotLag === null || maxSlotLag === undefined ? maxSlotSpread : BigInt(maxSlotLag);
    return BigInt(headSlot) - lag > 0n ? BigInt(headSlot) - lag : 1n;
  };
  async function readObligation(address, { headSlot = null, maxSlotLag = null } = {}) {
    const floor = headFloorOf(headSlot, maxSlotLag);
    const reserveKeys = (ob) => [...new Set([...ob.deposits, ...ob.borrows].map((x) => x.reserve))];
    const ob = await multipleAtOneSlot([address], { headFloor: floor, label: "obligation read" });
    const keys = reserveKeys(decodeKlendObligation(ob.accounts[0] ?? {}));
    const got = await multipleAtOneSlot([address, KAMINO_MAIN_MARKET, SYSVAR_CLOCK_ADDRESS, ...keys], { headFloor: floor, minSlot: ob.slot, label: "plan read" });
    const obligation = decodeKlendObligation(got.accounts[0] ?? {});
    const now = reserveKeys(obligation);
    if (now.length !== keys.length || now.some((k, i) => k !== keys[i])) refuse("OBLIGATION_CHANGED", "reserves changed between the two reads");
    const market = decodeKlendLendingMarket(got.accounts[1] ?? {});
    if (market.emergencyMode !== 0) refuse("MARKET_EMERGENCY_MODE");
    const clock = decodeClock(got.accounts[2]);
    if (clock.slot > got.slot || got.slot - clock.slot > maxSlotSpread) refuse("STALE_SLOT", "clock sysvar vs plan read");
    const reserves = new Map(keys.map((k, i) => [k, decodeKlendReserve(got.accounts[i + 3] ?? {})]));
    // #850 round 2: the providers whose byte-equal answers the plan rests on (the executor refuses fewer than 2 distinct)
    return { slot: got.slot, obligationSlot: got.slot, obligation, market, clock, reserves, providers: got.providers };
  }
  /**
   * W69: any accounts (the liquidation's lookup tables) as `{ slot, accounts }`. #845 round 3: through the same validator
   * as the plan (`multipleAtOneSlot`): every used provider at ONE slot, byte-equal, >= `minSlot` (the plan read's slot) and
   * >= headSlot - maxSlotLag; never the scan's lowest-slot view compared across slots.
   */
  const readAccounts = (keys, { headSlot = null, maxSlotLag = null, minSlot = null } = {}) =>
    multipleAtOneSlot(keys, { headFloor: headFloorOf(headSlot, maxSlotLag), minSlot: minSlot === null || minSlot === undefined ? null : BigInt(minSlot), label: "lookup table read" });
  return Object.freeze({ scan, readObligation, readAccounts });
}
