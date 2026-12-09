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
    lastUpdateSlot: r.u64(16), priceStatus: r.u8(25), lendingMarket: r.pk(32), farmCollateral: r.pk(64), farmDebt: r.pk(96),
    mint: r.pk(128), supplyVault: r.pk(160), feeVault: r.pk(192), availableAmount: r.u64(224), borrowedAmountSf: r.u128(232),
    marketPriceSf: r.u128(248), marketPriceTs: r.u64(264), mintDecimals: r.u64(272), cumulativeBorrowRateBsf: r.u256(296),
    feesSf: r.u128(344) + r.u128(360) + r.u128(376), tokenProgram: r.pk(408),
    collateralMint: r.pk(2560), collateralSupply: r.u64(2592), collateralSupplyVault: r.pk(2600),
    emergencyMode: r.u8(c + 8), protocolLiquidationFeePct: r.u8(c + 15), liquidationThresholdPct: r.u8(c + 17),
    minLiquidationBonusBps: r.u16(c + 18), maxLiquidationBonusBps: r.u16(c + 20), flashLoanFeeSf: r.u64(c + 48),
    borrowFactorPct: r.u64(c + 152), maxAgePriceSeconds: r.u64(c + 240),
    oracles: { scope: r.pk(c + 256), switchboardPrice: r.pk(c + 304), switchboardTwap: r.pk(c + 336), pyth: r.pk(c + 368) },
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

/** Reserve price gate: the protocol's own cached oracle price, its status bits and its max age on the chain clock. */
export function checkReservePrice(res, clockUnixTs) {
  if (res.lendingMarket !== KAMINO_MAIN_MARKET) refuse("UNVERIFIED_KAMINO_MARKET", "reserve market");
  if (isBlockedProtocol(res.mint)) refuse("BLOCKED_PROTOCOL_DRIFT", "reserve mint");
  if (res.emergencyMode !== 0) refuse("RESERVE_EMERGENCY_MODE");
  if (res.marketPriceSf === 0n || (res.priceStatus & LIQUIDATION_PRICE_CHECKS) !== LIQUIDATION_PRICE_CHECKS) refuse("ORACLE_PRICE_INVALID", res.mint);
  const now = BigInt(clockUnixTs);
  if (res.marketPriceTs > now || now - res.marketPriceTs > res.maxAgePriceSeconds) refuse("ORACLE_PRICE_STALE", res.mint);
}

const mvSf = (amountSf, res) => (amountSf * res.marketPriceSf) / (10n ** res.mintDecimals * ONE);
const micros = (sf) => (sf * 1_000_000n) >> 60n;
const microsCeil = (sf) => (sf * 1_000_000n + ONE - 1n) >> 60n;
const bpOf = (num, den) => (num * 10_000n) / den;

/**
 * Pure health + liquidation sizing of one decoded obligation against decoded reserves / market and the chain clock.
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
    const total = (res.availableAmount << 60n) + res.borrowedAmountSf - res.feesSf;
    const liq = res.collateralSupply === 0n || total <= 0n ? d.depositedAmount << 60n : (d.depositedAmount * total) / res.collateralSupply;
    const v = mvSf(liq, res);
    const thr = BigInt(group ? group.liquidationThresholdPct : res.liquidationThresholdPct);
    deposited += v;
    unhealthy += (v * thr) / 100n;
    return { ...d, res, value: v, thr };
  });
  const bors = ob.borrows.map((x) => {
    const res = get(x.reserve);
    checkReservePrice(res, clockUnixTs);
    if (x.cumulativeBorrowRateBsf === 0n || res.cumulativeBorrowRateBsf < x.cumulativeBorrowRateBsf) refuse("NEGATIVE_INTEREST", x.reserve);
    const borrowedSf = (x.borrowedAmountSf * res.cumulativeBorrowRateBsf) / x.cumulativeBorrowRateBsf;
    const v = mvSf(borrowedSf, res);
    debt += v;
    bfDebt += group ? v : (v * (res.borrowFactorPct > 100n ? res.borrowFactorPct : 100n)) / 100n;
    return { ...x, res, value: v, borrowedSf };
  });
  const base = { deposited, unhealthy, debt, bfDebt };
  if (deposited === 0n || bfDebt < unhealthy || market.priceTriggeredLiquidationDisabled) return { liquidatable: false, reason: "OBLIGATION_HEALTHY", ...base };
  if (debt * 100n >= deposited * 99n) refuse("BAD_DEBT_UNSUPPORTED");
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
  // calculate_liquidation_bonus (lower bound: every division floors).
  const [cr, dr] = [withdraw.res, repay.res];
  let maxB = BigInt(Math.max(cr.maxLiquidationBonusBps, dr.maxLiquidationBonusBps));
  const g = group?.maxLiquidationBonusBps ?? 0;
  if (group && cr.elevationGroups.includes(ob.elevationGroup) && dr.elevationGroups.includes(ob.elevationGroup) && g !== 0 && g <= cr.maxLiquidationBonusBps && g <= dr.maxLiquidationBonusBps) maxB = BigInt(g);
  const minB = BigInt(Math.max(cr.minLiquidationBonusBps, dr.minLiquidationBonusBps));
  const uf = bpOf(bfDebt - unhealthy, deposited);
  let bonus = uf > minB ? uf : minB;
  if (bonus > maxB) bonus = maxB;
  const toBadDebt = bpOf(deposited - debt, deposited);
  if (bonus > toBadDebt) bonus = toBadDebt;
  if (bonus < 1n || bonus > 2_500n) refuse("LIQUIDATION_BONUS_OUT_OF_RANGE", String(bonus));
  // calculate_liquidation: a borrow valued below min_full_liquidation_value_threshold must be repaid in FULL (a smaller repay
  // reverts RepayTooSmallForFullLiquidation) and the close factor / at-once caps do not apply; if its bonus-inclusive value
  // exceeds the chosen deposit, klend still settles the full debt for only that deposit (a loss), so that is refused here.
  if (typeof market.minFullLiquidationUsd !== "bigint") refuse("MARKET_FIELD_MISSING", "minFullLiquidationUsd");
  const fullLiquidation = repay.value < market.minFullLiquidationUsd << 60n;
  let maxRepay;
  if (fullLiquidation) {
    if (withdraw.value * 10_000n < repay.value * (10_000n + bonus)) refuse("FULL_LIQUIDATION_COLLATERAL_SHORTFALL", `${micros(withdraw.value)} < ${microsCeil(repay.value)} x (1 + ${bonus} bp)`);
    if (repay.value > market.maxLiquidatableUsdAtOnce << 60n) refuse("FULL_LIQUIDATION_ABOVE_MAX_AT_ONCE");
    maxRepay = repay.value;
  } else {
    // max_liquidatable_borrowed_amount (LtvExceeded) and the seized-collateral cap of the chosen deposit.
    const cf = bfDebt * 100n > deposited * BigInt(market.insolvencyLtvPct) ? 100n : BigInt(market.closeFactorPct);
    maxRepay = (debt * cf) / 100n;
    for (const cap of [repay.value, market.maxLiquidatableUsdAtOnce << 60n, (withdraw.value * 10_000n) / (10_000n + bonus)]) if (cap < maxRepay) maxRepay = cap;
  }
  // Raw debt units (liquidation_operations.rs:22-72, 81-140): klend repays min(liquidity_amount, max liquidatable) of the
  // borrow, so the floored proportional amount never over-asks; a FULL liquidation must cover the whole (still accruing)
  // borrow, so it is ceiled plus 1 bp + 1 unit (klend clamps an over-ask to the borrowed amount, never takes more).
  const full = (repay.borrowedSf + ONE - 1n) >> 60n;
  const liquidityAmount = fullLiquidation ? full + full / 10_000n + 1n : (repay.borrowedSf * maxRepay) / (repay.value * ONE);
  if (liquidityAmount < 1n || liquidityAmount > U64_MAX) refuse("LIQUIDATION_TOO_SMALL", String(liquidityAmount));
  // Liquidator's redeemed collateral estimate in raw withdraw-liquidity units: value x (1 + bonus), capped at the deposit, minus
  // klend's protocol fee on the bonus share (calculate_protocol_liquidation_fee, liquidation_operations.rs:821, ceiled).
  // Off-chain only: the executor sets min_received below it and klend enforces it on chain (LiquidationRewardTooSmall).
  let seizedValue = (maxRepay * (10_000n + bonus)) / 10_000n;
  if (seizedValue > withdraw.value) seizedValue = withdraw.value;
  const seized = (seizedValue * 10n ** cr.mintDecimals) / cr.marketPriceSf;
  const fee = ((seized - (seized * 10_000n) / (10_000n + bonus)) * BigInt(cr.protocolLiquidationFeePct) + 99n) / 100n;
  const expectedWithdrawLiquidity = seized > fee ? seized - fee : 0n;
  let thrBp = (unhealthy * 10_000n + deposited - 1n) / deposited;
  if (thrBp < 1n) thrBp = 1n;
  return {
    liquidatable: true, ...base,
    obligationId: address, protocol: "klend", programId: KLEND_PROGRAM_ID, flashProvider: "klend", swapVenue,
    collateralAsset: cr.mint, collateralMint: cr.mint, debtAsset: dr.mint, debtMint: dr.mint,
    collateralValueUsdMicros: micros(deposited), debtValueUsdMicros: micros(bfDebt), liqThresholdBp: thrBp > 10_000n ? 10_000n : thrBp,
    closeFactorBp: 10_000n, liqBonusBp: bonus, protocolLiqFeeBp: BigInt(cr.protocolLiquidationFeePct) * 100n,
    // A full liquidation rounds UP (klend clamps an over-repay to the borrowed amount; an under-repay reverts).
    maxRepayUsdMicros: fullLiquidation ? microsCeil(maxRepay) : micros(maxRepay), fullLiquidation,
    kaminoReserve: { lendingMarket: KAMINO_MAIN_MARKET, flashLoanFeeSf: dr.flashLoanFeeSf, referralFeeBps: 0n },
    dataSlot: obligationSlot < reserveSlot ? obligationSlot : reserveSlot,
    source: { kind: "klend_live_rpc", obligationSlot, reserveSlot, clockUnixTs: BigInt(clockUnixTs) },
    kaminoLiquidation: { obligation: address, repayReserve: repay.reserve, withdrawReserve: withdraw.reserve, liquidityAmount, expectedWithdrawLiquidity, debtMintDecimals: dr.mintDecimals, collateralMintDecimals: cr.mintDecimals },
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
const opt = (k, w) => m(k && k !== ZERO_PK ? k : KLEND_PROGRAM_ID, Boolean(k && k !== ZERO_PK) && w);
const ix = (keys, data, label) => normalizeInstruction({ programId: KLEND_PROGRAM_ID, keys, data }, label);
const u64le = (v, what) => {
  if (typeof v !== "bigint" || v < 0n || v > U64_MAX) refuse("INVALID_AMOUNT", what);
  const b = Buffer.alloc(8);
  b.writeBigUInt64LE(v);
  return b;
};

export function klendRefreshReserveIx(address, res) {
  const o = res.oracles;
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

export function createKlendLiquidationFeed({ rpc, maxObligations = 500, indexRefreshMs = 300_000, maxSlotSpread = 10n, maxIndex = 250_000, nowFn = Date.now, swapVenue = "orca_whirlpool" }) {
  if (!rpc || typeof rpc.call !== "function") refuse("CONFIG_INVALID", "rpc.call required");
  const call = (method, params) => rpc.call(assertKlendFeedRpcMethod(method), params);
  // W69: a client with `providers` (createKlendFeedRpcClient) is read on every distinct provider in parallel; a bare
  // `{ call }` (fixtures) is one view. Returns each answering provider's projection (>= 2 required, a silence is not a vote).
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
  const sameAcc = (a, b) => (a === null || b === null ? a === b : a.owner === b.owner && a.data.equals(b.data));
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
   * W69 execution slice: one obligation re-read at build time with the same quorum rules as `scan` (every provider byte-equal,
   * reserves + market + Clock at or after the obligation read, within `maxSlotSpread`). Any refusal throws (fail closed).
   */
  async function readObligation(address, { headSlot = null } = {}) {
    const ob = await multiple([address]);
    const obligation = decodeKlendObligation(ob.accounts[0] ?? {});
    const keys = [...new Set([...obligation.deposits, ...obligation.borrows].map((x) => x.reserve))];
    const got = await multiple([KAMINO_MAIN_MARKET, SYSVAR_CLOCK_ADDRESS, ...keys], ob.slot);
    if (got.slot < ob.slot || got.slot - ob.slot > maxSlotSpread) refuse("STALE_SLOT", "reserve read vs obligation read");
    const market = decodeKlendLendingMarket(got.accounts[0] ?? {});
    if (market.emergencyMode !== 0) refuse("MARKET_EMERGENCY_MODE");
    const clock = decodeClock(got.accounts[1]);
    if (clock.slot > got.slot || got.slot - clock.slot > maxSlotSpread) refuse("STALE_SLOT", "clock sysvar vs reserve read");
    if (headSlot !== null && BigInt(headSlot) - got.slot > maxSlotSpread) refuse("STALE_SLOT", "reserve read behind head");
    const reserves = new Map(keys.map((k, i) => [k, decodeKlendReserve(got.accounts[i + 2] ?? {})]));
    return { slot: got.slot, obligationSlot: ob.slot, obligation, market, clock, reserves };
  }
  // W69: any accounts (the liquidation's lookup tables) read on >= 2 providers, byte-equal, as `{ slot, accounts }`.
  return Object.freeze({ scan, readObligation, readAccounts: (keys) => multiple(keys) });
}
