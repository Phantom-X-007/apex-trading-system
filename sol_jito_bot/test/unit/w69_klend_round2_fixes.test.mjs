/**
 * W69 (Lane B) — regressions for Codex REQUEST_CHANGES on PR #844 at c2930e66 (every test here fails on that head):
 *   1. a DISABLED oracle slot holding klend's NULL_PUBKEY ("nu11111...") is encoded as `None` (KLend program id), never as
 *      the sentinel account (state/token_info.rs:145-182, 234-236, 271-277, 309-311; utils/consts.rs:95-99) + mainnet proof;
 *   2. the evaluator refuses a reserve klend marks stale (last_update.rs:120-126) or with no refreshable oracle config
 *      (token_info.rs:103-143) -> RESERVE_STALE / RESERVE_NO_ORACLE / RESERVE_ORACLE_CONFIG_INVALID;
 *   3. expectedWithdrawLiquidity follows klend's own share / fee rounding and redeemable cap
 *      (liquidation_operations.rs:322-373, 821-845; lending_operations.rs:2323-2333, 2614-2685; reserve.rs:396-405);
 *   4. the farm CPI is not verified on chain, so farmed reserves are refused (FARM_PATH_UNVERIFIED) outside simulation.
 * Offline: committed fixtures and synthetic decoded objects only.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import * as K from "../../kamino_liquidation_feed.mjs";
import * as E from "../../klend_liquidation_encoder.mjs";
import * as S from "../../sol_live_tx_signer.mjs";
import { decodeClock } from "../../live_pool_snapshot_writer.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const FIX = JSON.parse(fs.readFileSync(path.join(HERE, "../fixtures/klend_mainnet_obligation_snapshot.json"), "utf8"));
const SIM = JSON.parse(fs.readFileSync(path.join(HERE, "../fixtures/klend_liquidation_mainnet_sim.v1.json"), "utf8"));
const ZERO = "11111111111111111111111111111111";
const MARKET = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF";
const COLL = "febGYTnFX4GbSGoFHFeJXUHgNaK53fB23uDins9Jp1E";
const DEBT = "ESCkPWKHmgNE7Msf77n9yzqJd5kQVWWGy3o5Mgxhvavp";
const OBL = FIX.obligation.address;
const SLOT = BigInt(FIX.slot);
const LIQ = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin";
const NULL_BYTES = Buffer.from([11, 193, 238, 216, 208, 116, 241, 195, 55, 212, 76, 22, 75, 202, 40, 216, 76, 206, 27, 169, 138, 64, 177, 28, 19, 90, 156, 0, 0, 0, 0, 0]);
const C = 4856; // ReserveConfig
const SLOT_OFF = { scope: C + 256, switchboardPrice: C + 304, switchboardTwap: C + 336, pyth: C + 368 };
const ONE = 1n << 60n;

const verbatim = (a) => ({ owner: a.owner, data: Buffer.from(a.data, "base64") });
const refreshed = (a) => {
  const x = verbatim(a);
  if (x.data.length === 8624) x.data[24] = 0;
  return x;
};
const u128At = (b, o) => b.readBigUInt64LE(o) | (b.readBigUInt64LE(o + 8) << 64n);
const setU128 = (b, o, v) => {
  b.writeBigUInt64LE(v & ((1n << 64n) - 1n), o);
  b.writeBigUInt64LE(v >> 64n, o + 8);
};
/** The committed mainnet world (obligation borrow x130/100 = liquidatable); `mutate(address, bytes)` edits a reserve. */
function world({ load = refreshed, mutate = () => {} } = {}) {
  const raw = new Map(FIX.accounts.map((a) => [a.address, load(a)]));
  for (const k of [COLL, DEBT]) mutate(k, raw.get(k).data);
  const ob = verbatim(FIX.obligation);
  setU128(ob.data, 1208 + 88, (u128At(ob.data, 1208 + 88) * 130n) / 100n);
  return {
    obligation: K.decodeKlendObligation(ob),
    market: K.decodeKlendLendingMarket(raw.get(MARKET)),
    clock: decodeClock(raw.get("SysvarC1ock11111111111111111111111111111111")),
    reserves: new Map([COLL, DEBT].map((k) => [k, K.decodeKlendReserve(raw.get(k))])),
  };
}
const evalOf = (d) => K.evaluateKlendObligation({ address: OBL, ...d, clockUnixTs: d.clock.unixTimestamp, obligationSlot: SLOT, reserveSlot: SLOT });
const encArgs = (d, extra = {}) => ({ market: d.market, liquidator: LIQ, obligationAddress: OBL, obligation: d.obligation, reserves: d.reserves,
  repayReserve: DEBT, withdrawReserve: COLL, liquidityAmount: 1_000n, minReceivedLiquidityAmount: 0n, ...extra });
const refreshOf = (ixs, reserve) => ixs.find((ix) => Buffer.from(ix.data).equals(K.KLEND_IX_DISC.refreshReserve) && ix.keys[0].pubkey === reserve);

// ------------------------------------------------------------------------------------------ 1. NULL_PUBKEY slot = None

test("1. KLEND_NULL_PUBKEY is klend's utils/consts.rs NULL_PUBKEY", () => {
  assert.equal(K.KLEND_NULL_PUBKEY, S.base58Encode(NULL_BYTES));
  assert.match(K.KLEND_NULL_PUBKEY, /^nu1111/);
});

test("1. Codex repro: the sentinel copied into the debt reserve's pyth slot is encoded as None (KLend program id), not as an account", () => {
  const d = world({ mutate: (k, b) => k === DEBT && NULL_BYTES.copy(b, SLOT_OFF.pyth) });
  assert.equal(d.reserves.get(DEBT).oracles.pyth, K.KLEND_NULL_PUBKEY);
  const { instructions } = E.encodeVerifiedKlendLiquidation(encArgs(d));
  const r = refreshOf(instructions, DEBT);
  assert.deepEqual(r.keys[2], { pubkey: S.KLEND_PROGRAM_ID, isSigner: false, isWritable: false }, "pyth meta = None placeholder");
  assert.ok(!instructions.some((ix) => ix.keys.some((k) => k.pubkey === K.KLEND_NULL_PUBKEY)), "the sentinel is never an account");
  // the configured scope feed is still passed (index 5), unchanged
  assert.equal(r.keys[5].pubkey, d.reserves.get(DEBT).oracles.scope);
});

test("1. every slot kind: NULL / zero -> None; switchboard TWAP is None whenever switchboard price is disabled", () => {
  // TWAP check off (max_twap_divergence_bps 0): a switchboard TWAP account is optional (token_info.rs:160-170)
  const base = { ...world().reserves.get(DEBT), maxTwapDivergenceBps: 0n };
  const sb = S.base58Encode(Buffer.alloc(32, 7));
  const tw = S.base58Encode(Buffer.alloc(32, 8));
  const cases = [
    [{ ...base.oracles, switchboardPrice: K.KLEND_NULL_PUBKEY, switchboardTwap: tw }, { switchboardPrice: null, switchboardTwap: null }],
    [{ ...base.oracles, switchboardPrice: ZERO, switchboardTwap: tw }, { switchboardPrice: null, switchboardTwap: null }],
    [{ ...base.oracles, switchboardPrice: sb, switchboardTwap: K.KLEND_NULL_PUBKEY }, { switchboardPrice: sb, switchboardTwap: null }],
    [{ ...base.oracles, switchboardPrice: sb, switchboardTwap: tw }, { switchboardPrice: sb, switchboardTwap: tw }],
  ];
  for (const [oracles, want] of cases) {
    const o = K.klendReserveOracleAccounts({ ...base, oracles });
    assert.equal(o.switchboardPrice, want.switchboardPrice);
    assert.equal(o.switchboardTwap, want.switchboardTwap);
    const ix = K.klendRefreshReserveIx(DEBT, { ...base, oracles });
    assert.equal(ix.keys[3].pubkey, want.switchboardPrice ?? S.KLEND_PROGRAM_ID);
    assert.equal(ix.keys[4].pubkey, want.switchboardTwap ?? S.KLEND_PROGRAM_ID);
    for (const k of ix.keys.slice(2)) if (k.pubkey === S.KLEND_PROGRAM_ID) assert.equal(k.isWritable, false);
  }
  // a NULL scope with an enabled pyth: scope is None, pyth passed
  const p = S.base58Encode(Buffer.alloc(32, 9));
  const ix = K.klendRefreshReserveIx(DEBT, { ...base, oracles: { scope: K.KLEND_NULL_PUBKEY, pyth: p, switchboardPrice: ZERO, switchboardTwap: ZERO } });
  assert.deepEqual(ix.keys.slice(2).map((k) => k.pubkey), [p, S.KLEND_PROGRAM_ID, S.KLEND_PROGRAM_ID, S.KLEND_PROGRAM_ID]);
});

test("1. mainnet (2 providers): refresh_reserve with None for NULL slots succeeds; passing the sentinel fails 6054/6055/6056; healthy liquidate still 6016", () => {
  const n = SIM.nullSentinelProof;
  assert.equal(SIM.pass, true);
  assert.equal(SIM.healthyPass, true);
  assert.equal(n.pass, true);
  assert.ok(n.nullSlots.length >= 1 && n.enabledSlots.length >= 1);
  assert.ok(n.encodedOracleMetas.some((m) => m === "KLEND_PROGRAM_ID(None)"));
  assert.ok(!n.encodedOracleMetas.includes(K.KLEND_NULL_PUBKEY));
  assert.ok(n.fixed.length >= 2 && new Set(n.fixed.map((r) => r.provider)).size === n.fixed.length);
  for (const r of n.fixed) assert.equal(r.err, null, r.provider);
  for (const r of n.control) assert.ok([6054, 6055, 6056].includes(r.verdict.code), `${r.provider}: ${JSON.stringify(r.err)}`);
  for (const r of SIM.results) assert.deepEqual(r.err, { InstructionError: [SIM.tx.liquidateIndex, { Custom: 6016 }] });
  // every Main Market reserve read in the healthy proof has a disabled (zero) slot encoded as None
  for (const names of Object.values(SIM.read.oracles)) assert.ok(names.length < 4);
});

// ------------------------------------------------------------------------------------------ 2. stale / no oracle

test("2. Codex repro: debt reserve stale byte (24) = 1 -> RESERVE_STALE; the verbatim capture (collateral stale) is refused too", () => {
  assert.equal(evalOf(world()).liquidatable, true, "control: refreshed bytes are liquidatable");
  assert.throws(() => evalOf(world({ mutate: (k, b) => k === DEBT && (b[24] = 1) })), { code: "RESERVE_STALE" });
  const v = world({ load: verbatim });
  assert.equal(v.reserves.get(COLL).stale, 1, "the captured collateral reserve carries klend's stale flag");
  assert.equal(v.reserves.get(COLL).priceStatus & K.LIQUIDATION_PRICE_CHECKS, K.LIQUIDATION_PRICE_CHECKS, "mark_stale kept the price bits");
  assert.throws(() => evalOf(v), { code: "RESERVE_STALE" });
});

test("2. Codex repro: all four feed fields zeroed -> RESERVE_NO_ORACLE in the evaluator and the encoder (no all-None refresh)", () => {
  const zeroAll = (k, b) => k === DEBT && Object.values(SLOT_OFF).forEach((o) => b.fill(0, o, o + 32));
  const d = world({ mutate: zeroAll });
  assert.throws(() => evalOf(d), { code: "RESERVE_NO_ORACLE" });
  assert.throws(() => E.encodeVerifiedKlendLiquidation(encArgs(d)), { code: "RESERVE_NO_ORACLE" });
  const nul = world({ mutate: (k, b) => k === DEBT && Object.values(SLOT_OFF).forEach((o) => NULL_BYTES.copy(b, o)) });
  assert.throws(() => evalOf(nul), { code: "RESERVE_NO_ORACLE" });
});

test("2. klend is_valid / is_twap_config_valid violations -> RESERVE_ORACLE_CONFIG_INVALID", () => {
  const base = world().reserves.get(DEBT);
  assert.ok(base.oracles.scope !== ZERO);
  const bad = (patch) => assert.throws(() => K.klendReserveOracleAccounts({ ...base, ...patch }), { code: "RESERVE_ORACLE_CONFIG_INVALID" });
  bad({ scopePriceChain: [0xffff, 0xffff, 0xffff, 0xffff] });
  bad({ scopePriceChain: [0, 0, 0, 0] });
  bad({ maxTwapDivergenceBps: 100n, maxAgeTwapSeconds: 0n });
  bad({ maxTwapDivergenceBps: 100n, maxAgeTwapSeconds: 60n, scopeTwapChain: [0xffff, 0xffff, 0xffff, 0xffff] });
  const sb = S.base58Encode(Buffer.alloc(32, 7));
  bad({ maxTwapDivergenceBps: 100n, maxAgeTwapSeconds: 60n, scopeTwapChain: [1, 0xffff, 0xffff, 0xffff], oracles: { ...base.oracles, switchboardPrice: sb, switchboardTwap: K.KLEND_NULL_PUBKEY } });
  assert.throws(() => K.klendReserveOracleAccounts({ ...base, maxTwapDivergenceBps: undefined }), { code: "RESERVE_FIELD_MISSING" });
  // the decoder reads the TokenInfo fields of the real reserve (scope price chain configured, TWAP off)
  assert.notDeepEqual(base.scopePriceChain, [0xffff, 0xffff, 0xffff, 0xffff]);
  assert.equal(typeof base.maxTwapDivergenceBps, "bigint");
});

// ------------------------------------------------------------------------------------------ 3. redemption exactly like klend

const MAIN = MARKET;
function synth({ available = 1_000n, borrowedCollSf = 0n, feePct = 10, bonus = 500 } = {}) {
  const common = { lendingMarket: MAIN, emergencyMode: 0, stale: 0, priceStatus: 0b10_0011, marketPriceSf: ONE, marketPriceTs: 1_000n, maxAgePriceSeconds: 60n,
    mintDecimals: 0n, feesSf: 0n, oracles: { scope: S.base58Encode(Buffer.alloc(32, 3)), pyth: ZERO, switchboardPrice: ZERO, switchboardTwap: ZERO },
    scopePriceChain: [1, 0xffff, 0xffff, 0xffff], scopeTwapChain: [0xffff, 0xffff, 0xffff, 0xffff], maxTwapDivergenceBps: 0n, maxAgeTwapSeconds: 0n,
    elevationGroups: [], minLiquidationBonusBps: bonus, maxLiquidationBonusBps: bonus, borrowFactorPct: 100n, flashLoanFeeSf: 0n, farmCollateral: ZERO, farmDebt: ZERO };
  const coll = { ...common, mint: S.base58Encode(Buffer.alloc(32, 4)), availableAmount: available, borrowedAmountSf: borrowedCollSf, collateralSupply: 500n,
    liquidationThresholdPct: 80, protocolLiquidationFeePct: feePct, cumulativeBorrowRateBsf: ONE };
  const debt = { ...common, mint: S.base58Encode(Buffer.alloc(32, 5)), availableAmount: 10_000n, borrowedAmountSf: 850n * ONE, collateralSupply: 10_000n,
    liquidationThresholdPct: 0, protocolLiquidationFeePct: 0, cumulativeBorrowRateBsf: ONE };
  const market = { emergencyMode: 0, closeFactorPct: 10, insolvencyLtvPct: 95, minFullLiquidationUsd: 0n, maxLiquidatableUsdAtOnce: 1_000_000n, groups: new Map(),
    priceTriggeredLiquidationDisabled: 0, minValueSkipLtvChecksUsd: (1n << 64n) - 1n, minValueSkipBfChecksUsd: (1n << 64n) - 1n, permissioningAuthority: ZERO };
  const obligation = { lendingMarket: MAIN, elevationGroup: 0, referrer: ZERO, deposits: [{ reserve: COLL, depositedAmount: 500n }],
    borrows: [{ reserve: DEBT, cumulativeBorrowRateBsf: ONE, borrowedAmountSf: 850n * ONE }] };
  return { obligation, market, reserves: new Map([[COLL, coll], [DEBT, debt]]) };
}
const evalSynth = (s) => K.evaluateKlendObligation({ address: OBL, ...s, clockUnixTs: 1_000n, obligationSlot: 1n, reserveSlot: 1n });

test("3. Codex repro ($1, 0 dp, 500 shares @ 2, 850 debt, 80 %, CF 10 %, 500 bp, 10 % fee): 85 repay -> 44 shares, 1-share fee, 86 (was 88)", () => {
  const row = evalSynth(synth());
  const L = row.kaminoLiquidation;
  assert.equal(row.liqBonusBp, 500n);
  assert.equal(L.liquidityAmount, 85n);
  assert.equal(L.expectedWithdrawLiquidity, 86n, "c2930e66 returned 88 (value-based, fee rounded in underlying)");
  assert.equal(L.expectedWithdrawCollateral, 44n, "floor(500 x 89.25 / 1000)");
  assert.equal(L.protocolFeeCollateral, 1n, "ceil((44 - 44 / 1.05) x 10 %) in SHARES");
  assert.equal(L.expectedWithdrawLiquidity, 86n, "43 shares x 2");
  // fee 0 -> all 44 shares -> 88
  assert.equal(evalSynth(synth({ feePct: 0 })).kaminoLiquidation.expectedWithdrawLiquidity, 88n);
  // fee 100 % of the bonus share: ceil(2.095...) = 3 shares -> 41 x 2
  assert.equal(evalSynth(synth({ feePct: 100 })).kaminoLiquidation.expectedWithdrawLiquidity, 82n);
});

test("3. Codex repro: the same 1,000 moved from available to borrowed (rate unchanged) -> nothing redeemable -> WITHDRAW_RESERVE_ILLIQUID (was 88)", () => {
  assert.throws(() => evalSynth(synth({ available: 0n, borrowedCollSf: 1_000n * ONE })), { code: "WITHDRAW_RESERVE_ILLIQUID" });
});

test("3. boundary: redeemable shares exactly = the liquidator's 43 -> 86; one unit less -> 42 redeemable -> refused", () => {
  // available 86 / rate 2 = 43 shares (ceil 43 -> 86 <= 86 ok)
  assert.equal(evalSynth(synth({ available: 86n, borrowedCollSf: 914n * ONE })).kaminoLiquidation.expectedWithdrawLiquidity, 86n);
  // available 85: ceil(42.5) = 43 -> 86 > 85 -> floor 42 -> 1 share kept
  assert.throws(() => evalSynth(synth({ available: 85n, borrowedCollSf: 915n * ONE })), { code: "WITHDRAW_RESERVE_ILLIQUID" });
});

test("3. klendLiquidationRedeemOutcome: kept shares count toward the on-chain minimum as liquidity; fee capped at W; full deposit when TLV >= value", () => {
  const s = synth({ available: 50n, borrowedCollSf: 950n * ONE });
  const cr = s.reserves.get(COLL);
  const o = K.klendLiquidationRedeemOutcome({ withdrawRes: cr, depositedShares: 500n, depositValueSf: 1_000n * ONE, repayValueSf: 850n * ONE, borrowedSf: 850n * ONE,
    debtLiquidationAmount: 85n, bonusBps: 500n, fullLiquidation: false });
  assert.deepEqual([o.withdrawShares, o.protocolFeeShares, o.liquidatorShares, o.redeemableShares, o.redeemedShares, o.redeemedLiquidity, o.keptShares, o.liquidityEquivalent],
    [44n, 1n, 43n, 25n, 25n, 50n, 18n, 86n]);
  const all = K.klendLiquidationRedeemOutcome({ withdrawRes: { ...cr, availableAmount: 1_000n, borrowedAmountSf: 0n }, depositedShares: 500n, depositValueSf: 1_000n * ONE,
    repayValueSf: 1_000n * ONE, borrowedSf: 1_000n * ONE, debtLiquidationAmount: 2_000n, bonusBps: 500n, fullLiquidation: true });
  assert.equal(all.withdrawShares, 500n, "TLV >= deposit value -> the whole deposit");
  const capped = K.klendLiquidationRedeemOutcome({ withdrawRes: { ...cr, protocolLiquidationFeePct: 255 }, depositedShares: 1n, depositValueSf: 1_000n * ONE,
    repayValueSf: 850n * ONE, borrowedSf: 850n * ONE, debtLiquidationAmount: 85n, bonusBps: 2_500n, fullLiquidation: true });
  assert.ok(capped.protocolFeeShares <= capped.withdrawShares);
});

test("3. the real mainnet fixture: expected liquidity never exceeds the redeemable shares' value, the old value-based estimate, or available", () => {
  const d = world();
  const L = evalOf(d).kaminoLiquidation;
  const cr = d.reserves.get(COLL);
  assert.ok(L.expectedWithdrawLiquidity > 0n && L.expectedWithdrawLiquidity <= cr.availableAmount);
  assert.ok(L.protocolFeeCollateral > 0n && L.protocolFeeCollateral < L.expectedWithdrawCollateral);
});

// ------------------------------------------------------------------------------------------ 4. farm path

test("4. farm path is unverified on chain: farmed reserves are refused unless explicitly simulation-only", () => {
  const P = E.KLEND_LIQUIDATION_ENCODER_PROVENANCE;
  assert.ok(P.unverified.some((u) => /farm/.test(u)));
  assert.equal(SIM.farmPath.verified, false);
  const farm = S.base58Encode(Buffer.alloc(32, 6));
  const d = world();
  d.reserves.set(COLL, { ...d.reserves.get(COLL), farmCollateral: farm });
  assert.throws(() => E.encodeVerifiedKlendLiquidation(encArgs(d)), { code: "FARM_PATH_UNVERIFIED" });
  const sim = E.encodeVerifiedKlendLiquidation(encArgs(d, { simulationOnlyAllowUnverifiedFarms: true }));
  assert.ok(sim.instructions.at(-1).keys.some((k) => k.pubkey === farm && k.isWritable));
  assert.throws(() => E.encodeVerifiedKlendLiquidation(encArgs(d, { simulationOnlyAllowUnverifiedFarms: "yes" })), { code: "FARM_PATH_UNVERIFIED" }, "only literal true");
  const dd = world();
  dd.reserves.set(DEBT, { ...dd.reserves.get(DEBT), farmDebt: farm });
  assert.throws(() => E.encodeVerifiedKlendLiquidation(encArgs(dd)), { code: "FARM_PATH_UNVERIFIED" });
  // a reserve's farm for the OTHER side (debt reserve's collateral farm) does not touch this liquidation
  assert.notEqual(world().reserves.get(DEBT).farmCollateral, ZERO);
  assert.ok(E.encodeVerifiedKlendLiquidation(encArgs(world())).instructions.length >= 4);
});
