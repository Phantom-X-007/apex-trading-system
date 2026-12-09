/**
 * W69 (Lane B) — live Kamino KLend liquidation feed + liquidate-v2 encoder.
 *
 * Real layouts: `test/fixtures/klend_mainnet_obligation_snapshot.json` holds verbatim mainnet-beta bytes of the Kamino Main
 * Market LendingMarket, the Clock sysvar and two Reserves, plus one Obligation (owner bytes / address anonymised), all from one
 * confirmed read. Health is checked against the values klend itself wrote into that obligation. No network, no key, no send.
 */

import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import * as K from "../../kamino_liquidation_feed.mjs";
import * as S from "../../sol_live_tx_signer.mjs";
import * as X from "../../sol_live_executor.mjs";
import { evaluateLendingLiquidation } from "../../lending_liq_scanner.mjs";
import { DRIFT_DSOL_MINT, DRIFT_PROGRAM_ID, LiveArmViolationError } from "../../sol_rpc_safety.mjs";
import { createRunnerKlendLiquidationFeed, loadRunnerConfig, runScanOnce } from "../../sol_jito_runner.mjs";
import { base58Encode, decodeClock } from "../../live_pool_snapshot_writer.mjs";

const FIX = JSON.parse(fs.readFileSync(path.join(path.dirname(fileURLToPath(import.meta.url)), "../fixtures/klend_mainnet_obligation_snapshot.json"), "utf8"));
const MARKET = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF";
const CLOCK = "SysvarC1ock11111111111111111111111111111111";
const COLL = "febGYTnFX4GbSGoFHFeJXUHgNaK53fB23uDins9Jp1E"; // deposit reserve (8-decimal mint, SPL Token)
const DEBT = "ESCkPWKHmgNE7Msf77n9yzqJd5kQVWWGy3o5Mgxhvavp"; // borrow reserve (6-decimal mint, Token-2022)
const OBL = FIX.obligation.address;
const SLOT = BigInt(FIX.slot);
const LIQUIDATOR = base58Encode(crypto.createHash("sha256").update("w69-klend-liquidator").digest());
// The captured collateral reserve carries klend's `stale` flag (LastUpdate byte 24, set by mark_stale after its last user op);
// the evaluator refuses that (RESERVE_STALE, own test). These fixtures model the same bytes right after a refresh_reserve.
const refreshed = (a) => {
  if (a.data.length === 8624) a.data[24] = 0;
  return a;
};
const acc = (a) => refreshed({ owner: a.owner, data: Buffer.from(a.data, "base64") });
const raw = new Map(FIX.accounts.map((a) => [a.address, acc(a)]));
const obligationAcc = () => acc(FIX.obligation);
const u128At = (b, o) => b.readBigUInt64LE(o) | (b.readBigUInt64LE(o + 8) << 64n);
const setU128 = (b, o, v) => {
  b.writeBigUInt64LE(v & ((1n << 64n) - 1n), o);
  b.writeBigUInt64LE(v >> 64n, o + 8);
};
/** The real obligation with its only borrow scaled by num/den (130/100 makes it liquidatable at the captured prices). */
function scaledObligation(num, den) {
  const a = obligationAcc();
  setU128(a.data, 1208 + 88, (u128At(a.data, 1208 + 88) * num) / den);
  return a;
}
function world({ obligation = obligationAcc(), mutate = () => {} } = {}) {
  const accounts = new Map([...raw].map(([k, v]) => [k, { owner: v.owner, data: Buffer.from(v.data) }]));
  accounts.set(OBL, obligation);
  mutate(accounts);
  return accounts;
}
function decodeAll(accounts) {
  return {
    obligation: K.decodeKlendObligation(accounts.get(OBL)),
    market: K.decodeKlendLendingMarket(accounts.get(MARKET)),
    clock: decodeClock(accounts.get(CLOCK)),
    reserves: new Map([COLL, DEBT].map((k) => [k, K.decodeKlendReserve(accounts.get(k))])),
  };
}
const evalOf = (d, extra = {}) =>
  K.evaluateKlendObligation({ address: OBL, ...d, clockUnixTs: d.clock.unixTimestamp, obligationSlot: SLOT, reserveSlot: SLOT, ...extra });
/** Mock JSON-RPC over the world: getProgramAccounts index + getMultipleAccounts, recording every method. */
function mockRpc(accounts, { slot = SLOT, fail = null } = {}) {
  const methods = [];
  return {
    methods,
    async call(method, params) {
      methods.push(method);
      if (fail === method) throw new K.KlendFeedRefusal("RPC_FAILED", `${method}: HTTP 503`);
      const ctx = { slot: Number(slot) };
      const enc = (a) => (a ? { owner: a.owner, data: [a.data.toString("base64"), "base64"], lamports: 1, executable: false } : null);
      if (method === "getProgramAccounts") return { context: ctx, value: [{ pubkey: OBL, account: { owner: S.KLEND_PROGRAM_ID, data: ["", "base64"] } }] };
      if (method === "getMultipleAccounts") return { context: ctx, value: params[0].map((k) => enc(accounts.get(k))) };
      throw new Error(`unexpected ${method}`);
    },
  };
}
const headClient = (slot = SLOT) => ({
  redactedUrls: ["https://rpc.example.invalid/"],
  fetchChainHead: async () => ({ slot, blockHeight: 1n, blockhash: "11111111111111111111111111111111", lastValidBlockHeight: 2n, recentFeeSamples: 1, p50MicroLamportsPerCu: 1_000n, p75MicroLamportsPerCu: 1_000n }),
});
function tmp(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-klend-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

// ----------------------------------------------------------------------------------------------- layouts

test("discriminators and sizes are the klend IDL 1.25.0 values; the real accounts carry them", () => {
  assert.equal(K.KLEND_DISC.obligation.toString("hex"), "a8ce8d6a584caca7");
  assert.equal(K.KLEND_DISC.reserve.toString("hex"), "2bf2ccca1af73b7f");
  assert.deepEqual({ ...K.KLEND_LEN }, { obligation: 3344, reserve: 8624, market: 4664 });
  assert.ok(obligationAcc().data.subarray(0, 8).equals(K.KLEND_DISC.obligation));
  assert.ok(raw.get(MARKET).data.subarray(0, 8).equals(K.KLEND_DISC.market));
  for (const k of [COLL, DEBT]) assert.ok(raw.get(k).data.subarray(0, 8).equals(K.KLEND_DISC.reserve));
  assert.equal(K.KLEND_IX_DISC.liquidateV2.toString("hex"), "a2a1238f1ebbb967");
  assert.equal(K.KLEND_IX_DISC.refreshReserve.toString("hex"), "02da8aeb4fc91966");
  assert.equal(K.KLEND_IX_DISC.refreshObligation.toString("hex"), "218493e497c04859");
});

test("decoders read the real mainnet obligation, reserves and market", () => {
  const d = decodeAll(world());
  assert.equal(d.obligation.lendingMarket, MARKET);
  assert.deepEqual(d.obligation.deposits, [{ reserve: COLL, depositedAmount: 10_170_855n }]);
  assert.equal(d.obligation.borrows.length, 1);
  assert.equal(d.obligation.borrows[0].reserve, DEBT);
  assert.equal(d.obligation.elevationGroup, 0);
  assert.equal(d.obligation.referrer, "11111111111111111111111111111111");
  const c = d.reserves.get(COLL);
  const b = d.reserves.get(DEBT);
  assert.equal(c.mint, "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs");
  assert.equal(c.mintDecimals, 8n);
  assert.equal(c.tokenProgram, S.SPL_TOKEN_PROGRAM_ID);
  assert.equal(c.liquidationThresholdPct, 80);
  assert.equal(c.maxAgePriceSeconds, 120n);
  assert.equal(b.mint, "2u1tszSeqZ3qBWF3uNGPFc8TzMk2tdiwknnRMWGWjGWH");
  assert.equal(b.mintDecimals, 6n);
  assert.equal(b.tokenProgram, S.SPL_TOKEN_2022_PROGRAM_ID);
  assert.equal(b.marketPriceSf, 1n << 60n); // a $1.00 stable, exactly
  assert.equal(b.priceStatus, 63);
  assert.equal(b.flashLoanFeeSf, 0n);
  assert.equal(b.oracles.scope, "3t4JZcueEzTbVP6kLxXrL3VpWx45jDer4eqysweBchNH");
  assert.equal(d.market.closeFactorPct, 10);
  assert.equal(d.market.insolvencyLtvPct, 95);
  assert.equal(d.market.maxLiquidatableUsdAtOnce, 2_500_000n);
  // LendingMarket.bump_seed (u64 @16) is the bump of the "lma" authority PDA the encoder derives.
  const lma = S.findProgramAddress(["lma", S.decodePubkey(MARKET)], S.KLEND_PROGRAM_ID);
  assert.equal(lma.address, "9DrvZvyWh1HuAoZxvYWMvkf2XCzryCpGgHqrMjyDWpmo");
  assert.equal(BigInt(lma.bump), raw.get(MARKET).data.readBigUInt64LE(16));
});

test("health recomputed from reserve prices matches what klend wrote into the obligation (<= 1e-6 relative)", () => {
  const d = decodeAll(world());
  const e = evalOf(d);
  assert.equal(e.liquidatable, false);
  assert.equal(e.reason, "OBLIGATION_HEALTHY");
  const b = obligationAcc().data;
  for (const [name, off] of [["deposited", 1192], ["bfDebt", 2208], ["debt", 2224], ["unhealthy", 2256]]) {
    const stored = u128At(b, off);
    const diff = e[name] > stored ? e[name] - stored : stored - e[name];
    assert.ok(diff * 1_000_000n <= stored, `${name}: ${e[name]} vs klend ${stored}`);
  }
});

// ----------------------------------------------------------------------------------------------- liquidation rows

test("an unhealthy obligation becomes a scanner row that lending_liq_scanner accepts", () => {
  const d = decodeAll(world({ obligation: scaledObligation(130n, 100n) }));
  const row = evalOf(d);
  assert.equal(row.liquidatable, true);
  assert.equal(row.protocol, "klend");
  assert.equal(row.flashProvider, "klend");
  // klend calculate_liquidation_bonus: unhealthy factor ~1054 bp (> min 500, < max 2000), capped by the distance to bad debt
  const toBadDebt = ((row.deposited - row.debt) * 10_000n) / row.deposited;
  assert.equal(toBadDebt, 945n);
  assert.equal(row.liqBonusBp, 945n);
  assert.equal(row.protocolLiqFeeBp, 5_000n);
  assert.equal(row.dataSlot, SLOT);
  const { liquidityAmount: _a, expectedWithdrawLiquidity: _w, expectedWithdrawCollateral: _wc, protocolFeeCollateral: _pf, debtMintDecimals: _dd, collateralMintDecimals: _cd, ...ids } = row.kaminoLiquidation;
  assert.deepEqual(ids, { obligation: OBL, repayReserve: DEBT, withdrawReserve: COLL });
  assert.ok(row.debtValueUsdMicros * 10_000n >= row.collateralValueUsdMicros * row.liqThresholdBp);
  // close factor 10% of the debt market value caps the repay
  assert.ok(row.maxRepayUsdMicros <= (row.debtValueUsdMicros * 10n) / 100n + 1n);
  const plan = evaluateLendingLiquidation(row, { currentSlot: SLOT });
  assert.equal(plan.reason, "OK", plan.detail);
  assert.equal(plan.executable, true);
  assert.equal(plan.atomicV0Plan.instructions[3].op, "liquidateObligation");
});

test("fail closed: owner, size, discriminator, version, market, prices, interest, bad debt, emergency", () => {
  const base = world({ obligation: scaledObligation(130n, 100n) });
  const withRes = (k, fn) => world({ obligation: scaledObligation(130n, 100n), mutate: (m) => fn(m.get(k).data, m.get(k)) });
  assert.throws(() => K.decodeKlendObligation({ ...base.get(OBL), owner: S.SPL_TOKEN_PROGRAM_ID }), { code: "WRONG_OWNER" });
  assert.throws(() => K.decodeKlendObligation({ ...base.get(OBL), owner: DRIFT_PROGRAM_ID }), { code: "BLOCKED_PROTOCOL_DRIFT" });
  assert.throws(() => K.decodeKlendObligation({ owner: S.KLEND_PROGRAM_ID, data: base.get(OBL).data.subarray(0, 3343) }), { code: "ACCOUNT_LENGTH_MISMATCH" });
  assert.throws(() => K.decodeKlendReserve(base.get(OBL)), { code: "ACCOUNT_LENGTH_MISMATCH" });
  assert.throws(() => K.decodeKlendObligation({ owner: S.KLEND_PROGRAM_ID, data: Buffer.concat([K.KLEND_DISC.reserve, base.get(OBL).data.subarray(8)]) }), { code: "WRONG_DISCRIMINATOR" });
  assert.throws(() => decodeAll(withRes(COLL, (b) => b.writeBigUInt64LE(2n, 8))), { code: "UNKNOWN_ACCOUNT_VERSION" });
  // stale price: the chain clock 200 s later is past max_age_price_seconds (120 / 180)
  assert.throws(() => evalOf(decodeAll(base), { clockUnixTs: decodeAll(base).clock.unixTimestamp + 200n }), { code: "ORACLE_PRICE_STALE" });
  assert.throws(() => evalOf(decodeAll(base), { clockUnixTs: 1n }), { code: "ORACLE_PRICE_STALE" }); // price from the future
  assert.throws(() => evalOf(decodeAll(withRes(DEBT, (b) => (b[25] = 0b11)))), { code: "ORACLE_PRICE_INVALID" }); // no PRICE_USAGE_ALLOWED
  assert.throws(() => evalOf(decodeAll(withRes(DEBT, (b) => setU128(b, 248, 0n)))), { code: "ORACLE_PRICE_INVALID" });
  assert.throws(() => evalOf(decodeAll(withRes(DEBT, (b) => (b[4856 + 8] = 1)))), { code: "RESERVE_EMERGENCY_MODE" });
  assert.throws(() => evalOf(decodeAll(withRes(COLL, (b) => b.fill(9, 32, 64)))), { code: "UNVERIFIED_KAMINO_MARKET" });
  assert.throws(() => evalOf(decodeAll(withRes(DEBT, (b) => b.fill(0, 296, 328)))), { code: "NEGATIVE_INTEREST" });
  assert.throws(() => evalOf(decodeAll(withRes(COLL, (b) => S.decodePubkey(DRIFT_DSOL_MINT).copy(b, 128)))), { code: "BLOCKED_PROTOCOL_DRIFT" });
  assert.throws(() => evalOf(decodeAll(world({ obligation: scaledObligation(150n, 100n) }))), { code: "BAD_DEBT_UNSUPPORTED" });
  const missing = decodeAll(base);
  missing.reserves.delete(DEBT);
  assert.throws(() => evalOf(missing), { code: "RESERVE_MISSING" });
});

// ----------------------------------------------------------------------------------------------- encoder

test("encoder: refresh x2 + refresh_obligation + liquidate v2 in klend-interface account order and exact bytes", () => {
  const d = decodeAll(world());
  const ixs = K.buildKlendLiquidationInstructions({ liquidator: LIQUIDATOR, obligationAddress: OBL, obligation: d.obligation, reserves: d.reserves,
    repayReserve: DEBT, withdrawReserve: COLL, liquidityAmount: 1_234_567n, minReceivedLiquidityAmount: 1_000n });
  assert.equal(ixs.length, 4);
  const K_ = S.KLEND_PROGRAM_ID;
  const metas = (ix) => ix.keys.map((k) => `${k.pubkey}:${k.isSigner ? "s" : ""}${k.isWritable ? "w" : "r"}`);
  assert.deepEqual(metas(ixs[0]), [`${DEBT}:w`, `${MARKET}:r`, `${K_}:r`, `${K_}:r`, `${K_}:r`, "3t4JZcueEzTbVP6kLxXrL3VpWx45jDer4eqysweBchNH:r"]);
  assert.equal(ixs[0].data.toString("hex"), "02da8aeb4fc91966");
  assert.deepEqual(metas(ixs[1]), [`${COLL}:w`, `${MARKET}:r`, `${K_}:r`, `${K_}:r`, `${K_}:r`, "3NJYftD5sjVfxSnUdZ1wVML8f3aC6mp1CXCL6L7TnU8C:r"]);
  assert.deepEqual(metas(ixs[2]), [`${MARKET}:r`, `${OBL}:w`, `${COLL}:w`, `${DEBT}:w`]);
  assert.equal(ixs[2].data.toString("hex"), "218493e497c04859");
  const ata = (mint, tp) => S.getAssociatedTokenAddress({ owner: LIQUIDATOR, mint, tokenProgram: tp });
  const T = S.SPL_TOKEN_PROGRAM_ID;
  const T22 = S.SPL_TOKEN_2022_PROGRAM_ID;
  assert.deepEqual(metas(ixs[3]), [
    `${LIQUIDATOR}:sr`, `${OBL}:w`, `${MARKET}:r`, "9DrvZvyWh1HuAoZxvYWMvkf2XCzryCpGgHqrMjyDWpmo:r",
    `${DEBT}:w`, "2u1tszSeqZ3qBWF3uNGPFc8TzMk2tdiwknnRMWGWjGWH:r", "DGBo8HmL7pBWBZLGePjHQ73JKRE37HVZ7ZbjA2FYUZHZ:w",
    `${COLL}:w`, "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs:r", "BE5LqGwfAPYHEGjqR48C8CUu1nCP9BbJwrDUhB141rnL:w",
    "4hGzrrHWyddMwPedf8vdTW1vCPfWQrT3mu6r67kqEMjx:w", "GRGmgWor2PX3sNkoA5wZuNBBYoCnZPoiAufAVvG3WDEi:w", "7rGJZoL3FEFmH8YCyE329EN9Uq7a2q4gYHoEhVswofzg:w",
    `${ata("2u1tszSeqZ3qBWF3uNGPFc8TzMk2tdiwknnRMWGWjGWH", T22)}:w`, `${ata("BE5LqGwfAPYHEGjqR48C8CUu1nCP9BbJwrDUhB141rnL", T)}:w`,
    `${ata("7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs", T)}:w`,
    `${T}:r`, `${T22}:r`, `${T}:r`, `${S.SYSVAR_INSTRUCTIONS_ID}:r`,
    `${K_}:r`, `${K_}:r`, `${K_}:r`, `${K_}:r`, `${K.FARMS_PROGRAM_ID}:r`,
    `${COLL}:w`, `${DEBT}:w`,
  ]);
  assert.equal(ixs[3].data.toString("hex"), "a2a1238f1ebbb967" + "87d6120000000000" + "e803000000000000" + "0000000000000000");
  // A collateral farm: the obligation's farm user state PDA ["user", farm, obligation] on Farms (seeds checked on mainnet).
  const farm = "3W4tNzMoRXCBhirSSoHf5413Cx9P8kqXk4QpZtkjiLCG";
  const reserves = new Map(d.reserves);
  reserves.set(COLL, { ...reserves.get(COLL), farmCollateral: farm });
  const withFarm = K.buildKlendLiquidationInstructions({ liquidator: LIQUIDATOR, obligationAddress: OBL, obligation: d.obligation, reserves,
    repayReserve: DEBT, withdrawReserve: COLL, liquidityAmount: 1n, minReceivedLiquidityAmount: 0n }).at(-1);
  const user = S.findProgramAddress(["user", S.decodePubkey(farm), S.decodePubkey(OBL)], K.FARMS_PROGRAM_ID).address;
  assert.deepEqual(metas(withFarm).slice(20, 22), [`${user}:w`, `${farm}:w`]);
});

test("encoder refuses a referrer, a foreign reserve, a zero amount and Drift", () => {
  const d = decodeAll(world());
  const args = { liquidator: LIQUIDATOR, obligationAddress: OBL, obligation: d.obligation, reserves: d.reserves, repayReserve: DEBT, withdrawReserve: COLL, liquidityAmount: 10n, minReceivedLiquidityAmount: 1n };
  assert.throws(() => K.buildKlendLiquidationInstructions({ ...args, obligation: { ...d.obligation, referrer: LIQUIDATOR } }), { code: "REFERRER_UNSUPPORTED" });
  assert.throws(() => K.buildKlendLiquidationInstructions({ ...args, repayReserve: COLL }), { code: "RESERVE_NOT_IN_OBLIGATION" });
  assert.throws(() => K.buildKlendLiquidationInstructions({ ...args, liquidityAmount: 0n }), { code: "INVALID_AMOUNT" });
  assert.throws(() => K.buildKlendLiquidationInstructions({ ...args, liquidator: DRIFT_PROGRAM_ID }), /DRIFT|Drift/);
});

// ----------------------------------------------------------------------------------------------- reader + runner

test("reader: 2-method read-only allowlist, index + window + reserves, slot-stamped rows; RPC errors refuse", async () => {
  assert.throws(() => K.assertKlendFeedRpcMethod("sendTransaction"), { code: "READ_ONLY_RPC_VIOLATION" });
  assert.throws(() => K.assertKlendFeedRpcMethod("simulateTransaction"), { code: "READ_ONLY_RPC_VIOLATION" });
  let fetches = 0;
  const client = K.createKlendFeedRpcClient({ rpcUrls: ["https://rpc.example.invalid/?api-key=secret"], fetchImpl: async () => (fetches++, { ok: false, status: 503 }) });
  await assert.rejects(client.call("sendBundle", []), { code: "READ_ONLY_RPC_VIOLATION" });
  assert.equal(fetches, 0);
  await assert.rejects(client.call("getMultipleAccounts", [[]]), (e) => e.code === "RPC_FAILED" && !e.message.includes("secret"));
  assert.throws(() => K.createKlendFeedRpcClient({ rpcUrls: ["http://rpc.example.invalid"] }), { code: "CONFIG_INVALID" });

  const rpc = mockRpc(world({ obligation: scaledObligation(130n, 100n) }));
  const feed = K.createKlendLiquidationFeed({ rpc });
  const out = await feed.scan({ headSlot: SLOT });
  assert.equal(out.ok, true);
  assert.equal(out.observedSlot, SLOT);
  assert.equal(out.obligations.length, 1);
  assert.deepEqual(out.obligations[0].source, { kind: "klend_live_rpc", obligationSlot: SLOT, reserveSlot: SLOT, clockUnixTs: decodeAll(world()).clock.unixTimestamp });
  assert.deepEqual(rpc.methods, ["getProgramAccounts", "getMultipleAccounts", "getMultipleAccounts"]);
  await feed.scan({ headSlot: SLOT }); // the index is reused inside indexRefreshMs
  assert.equal(rpc.methods.filter((m) => m === "getProgramAccounts").length, 1);
  await assert.rejects(K.createKlendLiquidationFeed({ rpc: mockRpc(world(), { fail: "getMultipleAccounts" }) }).scan({ headSlot: SLOT }), { code: "RPC_FAILED" });
  await assert.rejects(K.createKlendLiquidationFeed({ rpc: mockRpc(world()) }).scan({ headSlot: SLOT + 11n }), { code: "STALE_SLOT" });
});

test("runner: live feed rows reach the lending scanner as a plan; untrusted input yields no candidate", async (t) => {
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp(t) });
  const run = (accounts, opts) =>
    runScanOnce({ env: { SOL_JITO_LIVE_ARMED: "0" }, config: cfg, rpcClient: headClient(), liquidationFeed: K.createKlendLiquidationFeed({ rpc: mockRpc(accounts, opts) }) });
  const good = await run(world({ obligation: scaledObligation(130n, 100n) }));
  assert.equal(good.lendingSummary.executableCount, 1);
  assert.equal(good.lendingSummary.best.obligationId, OBL);
  assert.equal(good.lendingSummary.best.protocol, "klend");
  assert.equal(good.status.engines.lendingLiquidations.kaminoLiveFeed.ok, true);
  assert.equal(good.status.broadcastsAttempted, 0);
  // untrusted: stale oracle price status, a Drift-owned obligation, an RPC failure
  const stalePrice = await run(world({ obligation: scaledObligation(130n, 100n), mutate: (m) => (m.get(DEBT).data[25] = 0) }));
  assert.equal(stalePrice.lendingSummary.executableCount, 0);
  assert.deepEqual(stalePrice.status.engines.lendingLiquidations.kaminoLiveFeed.stats.refused, { ORACLE_PRICE_INVALID: 1 });
  const drift = await run(world({ obligation: { ...scaledObligation(130n, 100n), owner: DRIFT_PROGRAM_ID } }));
  assert.equal(drift.lendingSummary.executableCount, 0);
  assert.deepEqual(drift.status.engines.lendingLiquidations.kaminoLiveFeed.stats.refused, { BLOCKED_PROTOCOL_DRIFT: 1 });
  const down = await run(world(), { fail: "getProgramAccounts" });
  assert.equal(down.lendingSummary.scannedCount, 0);
  assert.equal(down.status.engines.lendingLiquidations.kaminoLiveFeed.reason, "RPC_FAILED");
  assert.ok(down.status.blockedProtocols.includes("dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"));
  // --sample never runs the feed
  const sampleCfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp(t), useSample: true });
  const rpc = mockRpc(world());
  await runScanOnce({ env: { SOL_JITO_LIVE_ARMED: "0" }, config: sampleCfg, liquidationFeed: K.createKlendLiquidationFeed({ rpc }) });
  assert.deepEqual(rpc.methods, []);
});

test("runner factory: SOL_JITO_KLEND_LIQ_SCAN gate, bounds, keyless env only", () => {
  const rpc = mockRpc(world());
  assert.equal(createRunnerKlendLiquidationFeed({ env: {}, rpc }), null);
  assert.equal(createRunnerKlendLiquidationFeed({ env: { SOL_JITO_KLEND_LIQ_SCAN: "0" }, rpc }), null);
  assert.equal(typeof createRunnerKlendLiquidationFeed({ env: { SOL_JITO_KLEND_LIQ_SCAN: "1" }, rpc }).scan, "function");
  assert.throws(() => createRunnerKlendLiquidationFeed({ env: { SOL_JITO_KLEND_LIQ_SCAN: "yes" }, rpc }), RangeError);
  assert.throws(() => createRunnerKlendLiquidationFeed({ env: { SOL_JITO_KLEND_LIQ_SCAN: "1", SOL_JITO_KLEND_LIQ_MAX_OBLIGATIONS: "0" }, rpc }), RangeError);
  assert.throws(() => createRunnerKlendLiquidationFeed({ env: { SOL_JITO_KLEND_LIQ_SCAN: "1", SOL_JITO_KLEND_LIQ_MAX_OBLIGATIONS: "5001" }, rpc }), RangeError);
  assert.throws(() => createRunnerKlendLiquidationFeed({ env: { SOL_JITO_KLEND_LIQ_SCAN: "1", APEX_SOL_PRIVATE_KEY: "x" }, rpc }), LiveArmViolationError);
  assert.equal(K.LIVE_ORDER_CAPABLE, false);
});

test("MarginFi stays refused and a feed plan is not executable until the liquidation execution slice lands", async () => {
  const mfi = X.resolveSolExecution({ kind: "LIQ", obligationId: "o1", jito: { optimalTipLamports: 25_000n }, execution: { flashProvider: "marginfi" } },
    { cfg: { minProfitLamports: 50_000n, flashFeeBps: "0" } });
  assert.equal(mfi.ok, false);
  assert.match(mfi.reason, /^PROFIT_FLOOR_UNCOMPUTABLE: marginfi/);
  const row = evalOf(decodeAll(world({ obligation: scaledObligation(130n, 100n) })));
  assert.notEqual(row.protocol, "marginfi");
  const plan = evaluateLendingLiquidation(row, { currentSlot: SLOT });
  const exec = X.resolveSolExecution(plan, { cfg: { minProfitLamports: 50_000n, flashFeeBps: "0" } });
  assert.equal(exec.ok, false);
  assert.equal(exec.reason, "EXECUTION_UNRESOLVED: NO_VERIFIED_ENCODER");
});

// ----------------------------------------------------------------------------------------------- W69 provider quorum

/** A `providers`-shaped client (as createKlendFeedRpcClient builds) over per-provider mocks. */
const quorumOf = (...mocks) => ({ providers: mocks.map((m, i) => ({ provider: `p${i}.invalid`, call: (method, params) => m.call(method, params) })), call: () => assert.fail("quorum reads never use the failover call") });
/** A mock whose answers are rewritten by `edit(method, result)`. */
const rewrite = (mock, edit) => ({ ...mock, call: async (m, p) => edit(m, await mock.call(m, p)) ?? (await mock.call(m, p)) });

test("W69 KLend quorum 1. list reads: an obligation list that differs between providers is INDEX_INCOMPLETE (never 'absent'), in either position", async () => {
  const acc = world({ obligation: scaledObligation(130n, 100n) });
  const omit = rewrite(mockRpc(acc), (m, r) => (m === "getProgramAccounts" ? { ...r, value: [] } : undefined));
  const extra = rewrite(mockRpc(acc), (m, r) => (m === "getProgramAccounts" ? { ...r, value: [...r.value, { pubkey: "11111111111111111111111111111112", account: r.value[0].account }] } : undefined));
  for (const hostile of [omit, extra]) {
    await assert.rejects(K.createKlendLiquidationFeed({ rpc: quorumOf(hostile, mockRpc(acc)) }).scan({ headSlot: SLOT }), { code: "INDEX_INCOMPLETE" });
    await assert.rejects(K.createKlendLiquidationFeed({ rpc: quorumOf(mockRpc(acc), hostile) }).scan({ headSlot: SLOT }), { code: "INDEX_INCOMPLETE" });
  }
  // the same list, listed in another order, agrees (the list is a set)
  const reordered = rewrite(mockRpc(acc), (m, r) => (m === "getProgramAccounts" ? { ...r, value: [...r.value].reverse() } : undefined));
  const out = await K.createKlendLiquidationFeed({ rpc: quorumOf(reordered, mockRpc(acc)) }).scan({ headSlot: SLOT });
  assert.equal(out.obligations.length, 1);
});

test("W69 KLend quorum 2. A vs B: a forged obligation or reserve is PROVIDER_DISAGREEMENT whichever provider serves it", async () => {
  const honest = world({ obligation: scaledObligation(130n, 100n) });
  const forgedObl = world({ obligation: scaledObligation(200n, 100n) });
  const forgedReserve = world({ obligation: scaledObligation(130n, 100n), mutate: (m) => { const r = m.get(COLL); const d = Buffer.from(r.data); d[200] ^= 1; m.set(COLL, { ...r, data: d }); } });
  for (const forged of [forgedObl, forgedReserve]) {
    await assert.rejects(K.createKlendLiquidationFeed({ rpc: quorumOf(mockRpc(forged), mockRpc(honest)) }).scan({ headSlot: SLOT }), { code: "PROVIDER_DISAGREEMENT" });
    await assert.rejects(K.createKlendLiquidationFeed({ rpc: quorumOf(mockRpc(honest), mockRpc(forged)) }).scan({ headSlot: SLOT }), { code: "PROVIDER_DISAGREEMENT" });
  }
});

test("W69 KLend quorum 3. honest providers one slot apart agree at the lower slot; equivalent encodings agree", async () => {
  const acc = world({ obligation: scaledObligation(130n, 100n) });
  const out = await K.createKlendLiquidationFeed({ rpc: quorumOf(mockRpc(acc, { slot: SLOT + 1n }), mockRpc(acc)) }).scan({ headSlot: SLOT + 1n });
  assert.equal(out.observedSlot, SLOT, "the lower common slot");
  assert.equal(out.obligations.length, 1);
  // same bytes, other encoding: non-canonical base64 tail bits and different lamports metadata
  const B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  let flipped = 0;
  const reenc = rewrite(mockRpc(acc), (m, r) => {
    if (m !== "getMultipleAccounts") return undefined;
    return { ...r, value: r.value.map((a) => {
      if (!a) return a;
      let s = a.data[0];
      const pad = s.endsWith("==") ? 2 : s.endsWith("=") ? 1 : 0;
      if (pad) {
        const i = B64.indexOf(s.at(-1 - pad));
        s = `${s.slice(0, -1 - pad)}${B64[i ^ (pad === 2 ? 15 : 3)]}${"=".repeat(pad)}`;
        flipped += 1;
      }
      return { ...a, data: [s, "base64"], lamports: 999 };
    }) };
  });
  const same = await K.createKlendLiquidationFeed({ rpc: quorumOf(reenc, mockRpc(acc)) }).scan({ headSlot: SLOT });
  assert.ok(flipped > 0);
  assert.deepEqual(same.obligations, (await K.createKlendLiquidationFeed({ rpc: quorumOf(mockRpc(acc), mockRpc(acc)) }).scan({ headSlot: SLOT })).obligations);
});

test("W69 KLend quorum 4. a provider down once is asked again next scan; a missing answer or account is never agreement", async () => {
  const acc = world({ obligation: scaledObligation(130n, 100n) });
  let down = true;
  const flaky = { call: async (m, p) => { if (down) throw new K.KlendFeedRefusal("RPC_FAILED", "HTTP 503"); return mockRpc(acc).call(m, p); } };
  const feed = K.createKlendLiquidationFeed({ rpc: quorumOf(flaky, mockRpc(acc)) });
  await assert.rejects(feed.scan({ headSlot: SLOT }), { code: "RPC_QUORUM_UNMET" });
  down = false;
  assert.equal((await feed.scan({ headSlot: SLOT })).obligations.length, 1);
  // an account one provider answers null for is a disagreement, not "absent"
  const hides = rewrite(mockRpc(acc), (m, r) => (m === "getMultipleAccounts" ? { ...r, value: r.value.map((a, i) => (i === 0 ? null : a)) } : undefined));
  await assert.rejects(K.createKlendLiquidationFeed({ rpc: quorumOf(mockRpc(acc), hides) }).scan({ headSlot: SLOT }), { code: "PROVIDER_DISAGREEMENT" });
  // one distinct provider (two URLs on one host) is no quorum: refused before any fetch
  let fetches = 0;
  const oneHost = K.createKlendFeedRpcClient({ rpcUrls: ["https://a.one-host.io/1", "https://b.one-host.io/2"], fetchImpl: async () => { fetches += 1; throw new Error("no"); } });
  await assert.rejects(K.createKlendLiquidationFeed({ rpc: oneHost }).scan({ headSlot: SLOT }), { code: "RPC_QUORUM_UNMET" });
  assert.equal(fetches, 0);
});

/** The world as a provider `dSlot` slots ahead sees it: its own Clock sysvar (slot + dSlot, unix time + dSec). */
const clockAhead = (accounts, dSlot, dSec = 0n, { epoch = 0n } = {}) => {
  const out = new Map(accounts);
  const c = Buffer.from(accounts.get(CLOCK).data);
  c.writeBigUInt64LE(c.readBigUInt64LE(0) + dSlot, 0);
  c.writeBigUInt64LE(c.readBigUInt64LE(16) + epoch, 16);
  c.writeBigInt64LE(c.readBigInt64LE(32) + dSec, 32);
  out.set(CLOCK, { ...accounts.get(CLOCK), data: c });
  return out;
};

test("W69 KLend quorum 5. honest providers one slot apart, each with its OWN Clock sysvar: 0 refusals (review fix)", async () => {
  const acc = world({ obligation: scaledObligation(130n, 100n) });
  for (const dSec of [0n, 1n]) {
    const ahead = mockRpc(clockAhead(acc, 1n, dSec), { slot: SLOT + 1n });
    for (const rpc of [quorumOf(ahead, mockRpc(acc)), quorumOf(mockRpc(acc), ahead)]) {
      const out = await K.createKlendLiquidationFeed({ rpc }).scan({ headSlot: SLOT + 1n });
      assert.equal(out.observedSlot, SLOT, "the lower common slot");
      assert.equal(out.obligations.length, 1);
      assert.deepEqual(out.stats.refused, {}, `0 refusals (clock +1 slot, +${dSec} s)`);
      assert.equal(out.obligations[0].source.clockUnixTs, decodeAll(acc).clock.unixTimestamp, "the lower read's own clock");
    }
  }
});

test("W69 KLend quorum 6. one slot apart with honest Clocks, a forged obligation or reserve is still PROVIDER_DISAGREEMENT", async () => {
  const honest = world({ obligation: scaledObligation(130n, 100n) });
  const forgedObl = clockAhead(world({ obligation: scaledObligation(200n, 100n) }), 1n, 1n);
  const forgedReserve = clockAhead(world({ obligation: scaledObligation(130n, 100n), mutate: (m) => { const r = m.get(COLL); const d = Buffer.from(r.data); d[200] ^= 1; m.set(COLL, { ...r, data: d }); } }), 1n, 1n);
  for (const forged of [forgedObl, forgedReserve]) {
    const f = mockRpc(forged, { slot: SLOT + 1n });
    await assert.rejects(K.createKlendLiquidationFeed({ rpc: quorumOf(f, mockRpc(honest)) }).scan({ headSlot: SLOT + 1n }), { code: "PROVIDER_DISAGREEMENT" });
    await assert.rejects(K.createKlendLiquidationFeed({ rpc: quorumOf(mockRpc(honest), mockRpc(forged, { slot: SLOT + 1n })) }).scan({ headSlot: SLOT + 1n }), { code: "PROVIDER_DISAGREEMENT" });
  }
});

test("W69 KLend quorum 7. the Clock is checked for consistency, not ignored: same-slot forgery, time / slot / epoch going back, a time jump", async () => {
  const acc = world({ obligation: scaledObligation(130n, 100n) });
  const cases = [
    { name: "same context slot, other clock time", other: mockRpc(clockAhead(acc, 0n, 1n)), head: SLOT, code: "PROVIDER_DISAGREEMENT" },
    { name: "ahead, time goes back", other: mockRpc(clockAhead(acc, 1n, -1n), { slot: SLOT + 1n }), head: SLOT + 1n, code: "PROVIDER_DISAGREEMENT" },
    { name: "ahead, clock slot goes back", other: mockRpc(clockAhead(acc, -1n), { slot: SLOT + 1n }), head: SLOT + 1n, code: "PROVIDER_DISAGREEMENT" },
    { name: "ahead, epoch goes back", other: mockRpc(clockAhead(acc, 1n, 0n, { epoch: -1n }), { slot: SLOT + 1n }), head: SLOT + 1n, code: "PROVIDER_DISAGREEMENT" },
    { name: "ahead, +1 slot but +60 s", other: mockRpc(clockAhead(acc, 1n, 60n), { slot: SLOT + 1n }), head: SLOT + 1n, code: "PROVIDER_DISAGREEMENT" },
    { name: "ahead, clock newer than its read", other: mockRpc(clockAhead(acc, 2n), { slot: SLOT + 1n }), head: SLOT + 1n, code: "STALE_SLOT" },
  ];
  for (const { name, other, head, code } of cases) {
    await assert.rejects(K.createKlendLiquidationFeed({ rpc: quorumOf(other, mockRpc(acc)) }).scan({ headSlot: head }), { code }, name);
    await assert.rejects(K.createKlendLiquidationFeed({ rpc: quorumOf(mockRpc(acc), other) }).scan({ headSlot: head }), { code }, `${name} (swapped)`);
  }
  assert.throws(() => K.checkProviderClocks([{ slot: SLOT, clock: acc.get(CLOCK) }, { slot: SLOT + 1n, clock: null }], 10n), { code: "PROVIDER_DISAGREEMENT" });
});

test("W69 KLend quorum 8 (#822 round 3). two different Clocks at the same slot ABOVE the lowest read are refused (third provider one slot behind)", async () => {
  const acc = world({ obligation: scaledObligation(130n, 100n) });
  const behind = () => mockRpc(acc);
  const ahead = (dSec) => mockRpc(clockAhead(acc, 1n, dSec), { slot: SLOT + 1n });
  // each ahead Clock alone is a valid +1 slot step from the lowest read; together they disagree at SLOT + 1
  for (const order of [[0, 1, 2], [1, 0, 2], [2, 1, 0], [1, 2, 0]]) {
    const mocks = [behind(), ahead(0n), ahead(1n)];
    const rpc = quorumOf(...order.map((i) => mocks[i]));
    await assert.rejects(K.createKlendLiquidationFeed({ rpc }).scan({ headSlot: SLOT + 1n }), { code: "PROVIDER_DISAGREEMENT" }, `order ${order}`);
  }
  assert.throws(
    () => K.checkProviderClocks([{ slot: SLOT, clock: acc.get(CLOCK) }, { slot: SLOT + 1n, clock: clockAhead(acc, 1n, 0n).get(CLOCK) }, { slot: SLOT + 1n, clock: clockAhead(acc, 1n, 1n).get(CLOCK) }], 10n),
    { code: "PROVIDER_DISAGREEMENT" },
  );
  // honest baseline: the same three-provider layout with ONE Clock at SLOT + 1 serves the obligation, 0 refusals
  const out = await K.createKlendLiquidationFeed({ rpc: quorumOf(behind(), ahead(1n), ahead(1n)) }).scan({ headSlot: SLOT + 1n });
  assert.equal(out.observedSlot, SLOT);
  assert.equal(out.obligations.length, 1);
  assert.deepEqual(out.stats.refused, {});
});
