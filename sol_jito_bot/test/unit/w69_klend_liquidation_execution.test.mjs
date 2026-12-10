/**
 * W69 (Lane B) — Kamino liquidation execution slice: KLend WSOL flash borrow -> verified encoder (refresh x N,
 * refresh_obligation, liquidate v2) -> Jupiter collateral -> WSOL route floored on chain -> flash repay -> Jito tip.
 * Real mainnet fixture bytes (the fixture's $1 debt reserve relabelled as the WSOL flash reserve), fake Jupiter / RPC,
 * throwaway key; nothing is signed with a real key or sent.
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
import { simulateKlendLiquidationLeg } from "../../klend_liquidation_shadow.mjs";
import { encodeVerifiedKlendLiquidation } from "../../klend_liquidation_encoder.mjs";
import * as Q from "../../sol_rpc_safety.mjs";
import { createLiveSolanaRpcClient } from "../../jito_bundle_broadcaster.mjs";
import { createRunnerKlendLiquidationFeed, loadRunnerConfig, runScanOnce } from "../../sol_jito_runner.mjs";
import { base58Encode } from "../../live_pool_snapshot_writer.mjs";
import { FAKE_FALLBACK_RPC_URL, FAKE_JUPITER_BASE, FAKE_RPC_URL, createFakeSolanaNetwork, pubkeyFor } from "../helpers/fake_solana_network.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const FIX = JSON.parse(fs.readFileSync(path.join(HERE, "../fixtures/klend_mainnet_obligation_snapshot.json"), "utf8"));
const SIM_FLASH = JSON.parse(fs.readFileSync(path.join(HERE, "../fixtures/klend_liquidation_mainnet_sim_flash.v1.json"), "utf8"));
// W69 lookup tables: Kamino's published Main Market table (real mainnet bytes), served by the fake providers.
const LUT = JSON.parse(fs.readFileSync(path.join(HERE, "../fixtures/kamino_main_market_lut.v1.json"), "utf8"));
const SIM_V0 = JSON.parse(fs.readFileSync(path.join(HERE, "../fixtures/klend_liquidation_mainnet_sim_full_v0.v1.json"), "utf8"));
// v0 compile golden of the fixture plan (Kamino table + one fake Jupiter route table); any change to composition or compilation moves it.
// #844 round 3 (klend U68F60 sizing) moved only amounts: flash borrow / repay +1 (ceil of klend's max), min_received 980,132 -> 980,171
// and the swap legs that follow it; every account and length is unchanged (was 24273f2c...).
const GOLDEN_V0 = { bytes: 989, sha256: "004e55044570c8ab55eb94d75479b725757d753079b1048cfd72e4b8fb967caa", static: 16, lookups: [[7, 6], [1, 1]] };
const MARKET = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF";
const CLOCK = "SysvarC1ock11111111111111111111111111111111";
const COLL = "febGYTnFX4GbSGoFHFeJXUHgNaK53fB23uDins9Jp1E";
const DEBT = "ESCkPWKHmgNE7Msf77n9yzqJd5kQVWWGy3o5Mgxhvavp";
const OBL = FIX.obligation.address;
const SLOT = BigInt(FIX.slot);
const SIGNER = S.solanaSignerFromSeed(crypto.createHash("sha256").update("w69-klend-liq-exec-throwaway").digest());
const PAYER = SIGNER.publicKey;
const WSOL_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: S.WSOL_MINT });
const COLL_MINT = "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs";
const TIP = 20_000n;
// #850 round 3: pure functions only (the runner's codec); the executor reads every plan / table byte itself.
const CODEC = Object.freeze({ evaluate: K.evaluateKlendObligation, encode: encodeVerifiedKlendLiquidation, planKeys: K.klendPlanKeys, decodePlan: K.decodeKlendPlanRead });
const ENV = {
  SOL_JITO_KLEND_LENDING_MARKET_AUTHORITY: "9DrvZvyWh1HuAoZxvYWMvkf2XCzryCpGgHqrMjyDWpmo",
  SOL_JITO_KLEND_WSOL_RESERVE: DEBT,
  SOL_JITO_KLEND_WSOL_LIQUIDITY_SUPPLY: pubkeyFor("w69-wsol-supply"),
  SOL_JITO_KLEND_WSOL_FEE_RECEIVER: pubkeyFor("w69-wsol-fee"),
};
// The captured collateral reserve carries klend's `stale` flag (LastUpdate byte 24); the evaluator refuses it (RESERVE_STALE,
// w69_klend_round2_fixes). These tests model the same bytes right after a refresh_reserve.
const refreshed = (a) => {
  if (a.data.length === 8624) a.data[24] = 0;
  return a;
};
const acc = (a) => refreshed({ owner: a.owner, data: Buffer.from(a.data, "base64") });
const raw = new Map(FIX.accounts.map((a) => [a.address, acc(a)]));
const setU128 = (b, o, v) => {
  b.writeBigUInt64LE(v & ((1n << 64n) - 1n), o);
  b.writeBigUInt64LE(v >> 64n, o + 8);
};
function obligationBytes(num = 130n, den = 100n) {
  const a = acc(FIX.obligation);
  const o = 1208 + 88;
  setU128(a.data, o, ((a.data.readBigUInt64LE(o) | (a.data.readBigUInt64LE(o + 8) << 64n)) * num) / den);
  return a;
}
/**
 * The plan's account BYTES at `at` (#850 round 3: the executor reads them itself, so the fixtures are bytes, never decoded
 * state): the obligation's debt scaled by `scale`, the $1 debt reserve playing the WSOL flash reserve (mint + token program
 * written into its bytes), the Clock at `at` (~1 s per slot past the fixture) shifted by `clockShift` seconds.
 */
function planAccounts({ scale = [130n, 100n], clockShift = 0n, debtMint = S.WSOL_MINT, at = SLOT } = {}) {
  const m = new Map(raw);
  m.set(OBL, obligationBytes(...scale));
  const debt = Buffer.from(raw.get(DEBT).data);
  debt.set(S.decodePubkey(debtMint), 128);
  debt.set(S.decodePubkey(S.SPL_TOKEN_PROGRAM_ID), 408);
  m.set(DEBT, { owner: raw.get(DEBT).owner, data: debt });
  const clock = Buffer.from(raw.get(CLOCK).data);
  const base = clock.readBigUInt64LE(0);
  clock.writeBigUInt64LE(at, 0);
  clock.writeBigInt64LE(clock.readBigInt64LE(32) + (at > base ? at - base : 0n) + clockShift, 32);
  m.set(CLOCK, { owner: raw.get(CLOCK).owner, data: clock });
  return m;
}
/** The plan state those bytes decode to (`decodeKlendPlanRead`, exactly what the executor builds from). */
function state(opts = {}) {
  const m = planAccounts(opts);
  const keys = [OBL, ...K.klendPlanKeys(m.get(OBL))];
  return K.decodeKlendPlanRead({ slot: opts.at ?? SLOT, keys, accounts: keys.map((k) => m.get(k)) });
}
const row = (st = state()) => K.evaluateKlendObligation({ address: OBL, ...st, clockUnixTs: st.clock.unixTimestamp, obligationSlot: SLOT, reserveSlot: SLOT });
const candidate = (r = row(), extra = {}) => ({
  kind: "SOL_LENDING_LIQUIDATION", obligationId: OBL, executable: true, protocol: "klend", flashProvider: "klend", swapVenue: "orca_whirlpool",
  netProfitLamports: 1n, jito: { optimalTipLamports: TIP }, kaminoReserve: r.kaminoReserve, kaminoLiquidation: r.kaminoLiquidation, ...extra,
});

/** Fake Jupiter collateral -> WSOL paying `outOf(amountIn)` lamports; `route` entrypoint paying the payer's WSOL ATA. */
function fakeJupiter(outOf, alts = []) {
  const ro = (pubkey) => ({ pubkey, isSigner: false, isWritable: false });
  return {
    quote(q) {
      const out = outOf(BigInt(q.amount));
      return { inputMint: q.inputMint, outputMint: q.outputMint, inAmount: String(q.amount), outAmount: String(out), swapMode: "ExactIn", platformFee: null, contextSlot: Number(SLOT),
        otherAmountThreshold: String((out * (10_000n - BigInt(q.slippageBps))) / 10_000n), slippageBps: Number(q.slippageBps),
        routePlan: [{ swapInfo: { ammKey: pubkeyFor("w69-pool"), label: "Whirlpool", inputMint: q.inputMint, outputMint: q.outputMint }, percent: 100 }] };
    },
    swapInstructions({ quoteResponse: q }) {
      const tail = Buffer.alloc(19);
      tail.writeBigUInt64LE(BigInt(q.inAmount), 0);
      tail.writeBigUInt64LE(BigInt(q.outAmount), 8);
      tail.writeUInt16LE(q.slippageBps, 16);
      const ata = (mint) => S.getAssociatedTokenAddress({ owner: PAYER, mint });
      const accounts = [ro(S.SPL_TOKEN_PROGRAM_ID), { pubkey: PAYER, isSigner: true, isWritable: false }, { pubkey: ata(q.inputMint), isSigner: false, isWritable: true },
        { pubkey: ata(q.outputMint), isSigner: false, isWritable: true }, ro(S.JUPITER_V6_PROGRAM_ID), ro(q.outputMint), ro(S.JUPITER_V6_PROGRAM_ID),
        ro(pubkeyFor("w69-jup-event-authority")), ro(S.JUPITER_V6_PROGRAM_ID), { pubkey: pubkeyFor("w69-pool"), isSigner: false, isWritable: true }];
      const data = Buffer.concat([S.anchorDiscriminator("route"), Buffer.from([1, 0, 0, 0, 17, 1, 100, 0, 1]), tail]).toString("base64");
      return { swapInstruction: { programId: S.JUPITER_V6_PROGRAM_ID, accounts, data }, setupInstructions: [], addressLookupTableAddresses: alts };
    },
  };
}
const generous = (r) => () => r.kaminoLiquidation.liquidityAmount * 2n + 10_000_000n;

// ------------------------------------------------------------------------------------------ #850 round 3: transport-level fakes

/**
 * A fake RPC provider behind one https URL: `getMultipleAccounts` over `accounts` (plan bytes) and `tables` (key -> account,
 * or (providerIndex) -> account), answered at `slot` (or max(slot, minContextSlot) with `honorPin`). `mutate(key, data)`
 * edits one provider's bytes; `log` records every request's { keys, pin }.
 */
function chainProvider(url, { accounts = planAccounts(), tables = new Map([[X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, null]]), slot = SLOT, honorPin = false, mutate = null, index = 0, log = [] } = {}) {
  const lut = (k) => {
    const t = tables.get(k);
    if (k === X.KAMINO_MAIN_MARKET_LOOKUP_TABLE && t === null) return kaminoAlt();
    return typeof t === "function" ? t(index) : t;
  };
  return {
    url,
    log,
    async call(method, params) {
      assert.equal(method, "getMultipleAccounts");
      const pin = params[1]?.minContextSlot;
      log.push({ keys: params[0], pin: pin ?? null });
      const at = honorPin && pin !== undefined && BigInt(pin) > slot ? BigInt(pin) : slot;
      const m = at === SLOT ? accounts : planAccounts({ at });
      return { context: { slot: Number(at) }, value: params[0].map((k) => {
        const a = tables.has(k) ? lut(k) : m.get(k);
        if (!a) return null;
        const data = mutate ? mutate(k, Buffer.from(a.data)) : a.data;
        return { owner: a.owner, data: [data.toString("base64"), "base64"] };
      }) };
    },
  };
}
/** The executor's OWN live RPC client (`createLiveSolanaRpcClient`) over fake providers; only `fetch` is faked. */
function liveRpc(...providers) {
  const byHref = new Map(providers.map((p) => [new URL(p.url.trim()).href, p]));
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    try {
      const result = await byHref.get(new URL(url).href).call(body.method, body.params);
      return { ok: true, status: 200, headers: { get: () => null }, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }) };
    } catch {
      return { ok: false, status: 503, headers: { get: () => null }, text: async () => "" };
    }
  };
  return createLiveSolanaRpcClient({ rpcUrls: providers.map((p) => p.url), fetchImpl });
}
/** Two distinct providers serving the same plan bytes (`plan`: planAccounts options) and tables. */
const quorumRpc = ({ plan = {}, tables, log = [], ...opts } = {}) =>
  liveRpc(chainProvider("https://rpc.alpha-provider.com/", { accounts: planAccounts(plan), tables, log, index: 0, ...opts }), chainProvider("https://rpc.beta-provider.net/", { accounts: planAccounts(plan), tables, log, index: 1, ...opts }));

function resolve({ cand = candidate(), rpc = quorumRpc(), outOf = generous(row()), cfg = {}, withJupiter = true, alts = [] } = {}) {
  const net = createFakeSolanaNetwork({ jupiter: fakeJupiter(outOf, alts) });
  const jupiter = withJupiter ? X.createJupiterSwapClient({ baseUrl: FAKE_JUPITER_BASE, fetchImpl: net.fetch }) : null;
  return X.resolveSolExecution(cand, {
    rpc, jupiter, klendWsol: X.readKlendWsolReserveConfig(ENV),
    cfg: { minProfitLamports: 50_000n, flashFeeBps: "0", slippageBps: 30n, microLamportsPerCu: 0n, klendFlashFeeReader: async () => ({ flashLoanFeeSf: 0n }), klendLiquidationCodec: CODEC, currentSlot: SLOT, ...cfg },
  });
}
const build = (plan) => plan.build({ payer: PAYER, tipAccount: S.JITO_TIP_ACCOUNTS[0] });
const kinds = (ixs) => ixs.map((ix) => (ix.programId === S.KLEND_PROGRAM_ID ? Buffer.from(ix.data).subarray(0, 8).toString("hex") : ix.programId.slice(0, 6)));

// ------------------------------------------------------------------------------------------ happy path

test("build: [CU, CU price, ATAs, flash borrow, refresh x2, refresh_obligation, liquidate, Jupiter route, flash repay, tip]", async () => {
  const r = row();
  const plan = resolve({ cand: candidate(r), outOf: generous(r) });
  assert.equal(plan.ok, true, plan.reason);
  assert.equal(plan.source, "klend_verified_liquidation");
  const built = await build(plan);
  const ixs = built.instructions;
  const D = (n) => S.anchorDiscriminator(n).toString("hex");
  assert.deepEqual(kinds(ixs).slice(-8), [D("flash_borrow_reserve_liquidity"), D("refresh_reserve"), D("refresh_reserve"), D("refresh_obligation"),
    D("liquidate_obligation_and_redeem_reserve_collateral_v2"), "JUP6Lk", D("flash_repay_reserve_liquidity"), "111111"]);
  const a = S.validateAtomicLayout(ixs, { payer: PAYER, kind: "flash_arb", expectedTip: { account: S.JITO_TIP_ACCOUNTS[0], lamports: TIP } });
  assert.equal(a.flashProvider, "klend");
  assert.equal(a.flashReserve, DEBT);
  assert.equal(a.computeUnitLimit, X.DEFAULT_LIQUIDATION_COMPUTE_UNIT_LIMIT);
  const liq = Buffer.from(ixs.at(-4).data);
  const L = r.kaminoLiquidation;
  assert.equal(a.borrowLamports, L.liquidityAmount, "flash borrow = repay amount");
  assert.equal(liq.readBigUInt64LE(8), L.liquidityAmount);
  const minReceived = (L.expectedWithdrawLiquidity * (10_000n - X.DEFAULT_LIQ_MIN_RECEIVED_HAIRCUT_BPS)) / 10_000n;
  assert.equal(liq.readBigUInt64LE(16), minReceived);
  assert.equal(liq.readBigUInt64LE(24), 0n);
  assert.equal(ixs.at(-4).keys[13].pubkey, WSOL_ATA, "repays from the flash-borrowed WSOL");
  assert.equal(ixs.at(-4).keys[15].pubkey, S.getAssociatedTokenAddress({ owner: PAYER, mint: COLL_MINT }), "collateral lands where the swap spends it");
  const floor = S.assertFlashArbProfitFloor(ixs, { payer: PAYER, requiredOutLamports: built.liquidation.requiredOutLamports, flashFeeBps: "0" });
  assert.ok(floor.minOutLamports >= built.liquidation.requiredOutLamports);
  // required = borrow + tip + tx fee + min profit + 3 ATA rents (flash fee 0)
  const fee = X.BASE_SIGNATURE_FEE_LAMPORTS;
  assert.equal(built.liquidation.requiredOutLamports, L.liquidityAmount + TIP + fee + 50_000n + 3n * X.TOKEN_ACCOUNT_RENT_EXEMPT_LAMPORTS);
  assert.equal(built.minContextSlot, SLOT);
  // Packed size: over 1,232 bytes with no table; fits with Kamino's published Main Market table (resolved by the build).
  const size = (tables) => S.serializeV0Message(S.compileV0Message({ payer: PAYER, instructions: ixs, recentBlockhash: "11111111111111111111111111111111", addressLookupTables: tables })).length + 65;
  assert.ok(size([]) > S.SOLANA_MAX_TX_BYTES, `without a lookup table the plan is ${size([])} bytes`);
  assert.deepEqual(built.addressLookupTables.map((t) => t.key), [X.KAMINO_MAIN_MARKET_LOOKUP_TABLE]);
  assert.equal(built.liquidation.txBytes, size(built.addressLookupTables));
  assert.ok(built.liquidation.txBytes <= S.SOLANA_MAX_TX_BYTES, `${built.liquidation.txBytes} bytes with Kamino's table`);
});

// ------------------------------------------------------------------------------------------ fail closed

test("plan-time refusals: not the executor's own live RPC client, an injected reader, no Jupiter, non-WSOL flash reserve, not klend", () => {
  assert.equal(resolve({ rpc: null }).reason, "EXECUTION_UNRESOLVED: KLEND_QUORUM_RPC_NOT_CONFIGURED");
  // a hand-built client that LOOKS like a quorum (two named providers) is not the executor's own client
  const handBuilt = { providers: [{ provider: "a.com", call: async () => null }, { provider: "b.com", call: async () => null }], getMultipleAccounts: async () => null };
  assert.equal(resolve({ rpc: handBuilt }).reason, "EXECUTION_UNRESOLVED: KLEND_QUORUM_RPC_NOT_CONFIGURED");
  assert.equal(resolve({ cfg: { klendLiquidationReader: async () => state() } }).reason, "KLEND_READER_INJECTION_REFUSED");
  assert.equal(resolve({ cfg: { klendLookupTableReader: async () => ({}) } }).reason, "KLEND_READER_INJECTION_REFUSED");
  assert.equal(resolve({ withJupiter: false }).reason, "EXECUTION_UNRESOLVED: SWAP_PROVIDER_NOT_CONFIGURED");
  const r = row();
  assert.equal(resolve({ cand: candidate(r, { kaminoLiquidation: { ...r.kaminoLiquidation, repayReserve: COLL } }) }).reason, "LIQ_DEBT_NOT_WSOL_FLASH_RESERVE");
  assert.equal(resolve({ cand: candidate(r, { protocol: "marginfi" }) }).reason, "EXECUTION_UNRESOLVED: NO_VERIFIED_ENCODER");
  assert.match(resolve({ cfg: { liqMinReceivedHaircutBps: 9_000n } }).reason, /^INVALID_LIQ_CONFIG/);
});

test("build-time refusals: healthy now, provider disagreement, stale oracle, non-WSOL debt, reserves changed, floor, tip > profit", async () => {
  const code = async (opts) => {
    const plan = resolve(opts);
    assert.equal(plan.ok, true, plan.reason);
    return build(plan).then(() => "BUILT", (err) => err.code);
  };
  assert.equal(await code({ rpc: quorumRpc({ plan: { scale: [100n, 100n] } }) }), "OBLIGATION_HEALTHY_AT_BUILD");
  const flip = (k, d) => (k === OBL ? ((d[200] ^= 1), d) : d);
  assert.equal(await code({ rpc: liveRpc(chainProvider("https://rpc.alpha-provider.com/"), chainProvider("https://rpc.beta-provider.net/", { mutate: flip })) }), "PROVIDER_DISAGREEMENT");
  assert.equal(await code({ cfg: { currentSlot: SLOT + 100n } }), "STALE_SLOT");
  assert.equal(await code({ rpc: quorumRpc({ plan: { clockShift: 10_000n } }) }), "ORACLE_PRICE_STALE");
  assert.equal(await code({ rpc: quorumRpc({ plan: { debtMint: pubkeyFor("not-wsol") } }) }), "LIQ_DEBT_NOT_WSOL");
  const r = row();
  assert.equal(await code({ cand: candidate(r, { kaminoLiquidation: { ...r.kaminoLiquidation, withdrawReserve: pubkeyFor("x") } }) }), "LIQ_RESERVES_CHANGED");
  // swap proceeds below repay + fees + tip + rent + min profit
  assert.equal(await code({ outOf: () => r.kaminoLiquidation.liquidityAmount }), "PROFIT_FLOOR_UNREACHABLE");
  // tip larger than the surplus share cap (tip > profit)
  assert.equal(await code({ cand: candidate(r, { jito: { optimalTipLamports: 5_000_000n } }), outOf: () => r.kaminoLiquidation.liquidityAmount + 5_000_000n + 3n * X.TOKEN_ACCOUNT_RENT_EXEMPT_LAMPORTS + 60_000n }), "TIP_SHARE_EXCEEDS_CAP");
});

// ------------------------------------------------------------------------------------------ signer floor

test("signer: the liquidation leg is credited only min_received; overspend, LTV override, foreign liquidator and misplacement refuse", async () => {
  const r = row();
  const built = await build(resolve({ cand: candidate(r), outOf: generous(r) }));
  const ixs = built.instructions;
  const li = ixs.length - 4;
  const floor = (list) => S.assertFlashArbProfitFloor(list, { payer: PAYER, requiredOutLamports: 1n, flashFeeBps: "0" });
  assert.ok(floor(ixs));
  const withData = (i, fn) => ixs.map((ix, j) => (j === i ? { ...ix, data: fn(Buffer.from(ix.data)) } : ix));
  // min_received one unit below the swap's input -> the swap spends collateral nobody guaranteed
  assert.throws(() => floor(withData(li, (d) => { d.writeBigUInt64LE(d.readBigUInt64LE(16) - 1n, 16); return d; })), { code: "PROFIT_FLOOR_UNVERIFIABLE" });
  assert.throws(() => floor(withData(li, (d) => { d.writeBigUInt64LE(1n, 24); return d; })), { code: "PROFIT_FLOOR_UNVERIFIABLE" });
  assert.throws(() => floor(withData(li, (d) => { d.writeBigUInt64LE(d.readBigUInt64LE(8) + 1n, 8); return d; })), { code: "PROFIT_FLOOR_UNVERIFIABLE" });
  const foreign = ixs.map((ix, j) => (j === li ? { ...ix, keys: ix.keys.map((k, n) => (n === 0 ? { ...k, pubkey: pubkeyFor("someone") } : k)) } : ix));
  assert.throws(() => floor(foreign), { code: "PROFIT_FLOOR_UNVERIFIABLE" });
  assert.throws(() => S.validateAtomicLayout(foreign, { payer: PAYER, kind: "flash_arb" }), { code: "FOREIGN_SIGNER_REQUIRED" });
  // a refresh before the flash borrow, or any klend lending instruction in a swap transaction, is refused
  const early = S.composeFlashArbInstructions({ payer: PAYER, computeUnitLimit: 1_000_000n, flashProvider: "klend", borrowLamports: 1_000n,
    klend: { ...X.readKlendWsolReserveConfig(ENV).accounts, userLiquidity: WSOL_ATA }, setupInstructions: [ixs[li - 1]], middleInstructions: [ixs[li + 1]], tip: { account: S.JITO_TIP_ACCOUNTS[0], lamports: TIP } });
  assert.throws(() => S.validateAtomicLayout(early, { payer: PAYER, kind: "flash_arb" }), { code: "FLASH_SEQUENCE_INVALID" });
  const swapTx = [ixs[0], ixs[1], ixs[li], ixs[li + 1], ixs.at(-1)];
  assert.throws(() => S.validateAtomicLayout(swapTx, { payer: PAYER, kind: "swap" }), { code: "LENDING_IN_SWAP" });
});

// ------------------------------------------------------------------------------------------ feed re-read

test("feed.readObligation: byte-equal quorum on 2 providers; disagreement / stale slot refuse", async () => {
  const accounts = new Map([...raw].map(([k, v]) => [k, v]));
  accounts.set(OBL, obligationBytes());
  const provider = (name, { mutate = null, slot = SLOT } = {}) => ({
    provider: name,
    async call(method, params) {
      assert.equal(method, "getMultipleAccounts");
      return { context: { slot: Number(slot) }, value: params[0].map((k) => {
        const a = accounts.get(k);
        const data = mutate && k === OBL ? mutate(Buffer.from(a.data)) : a.data;
        return { owner: a.owner, data: [data.toString("base64"), "base64"] };
      }) };
    },
  });
  const ok = K.createKlendLiquidationFeed({ rpc: { call: async () => null, providers: [provider("a"), provider("b")] } });
  const st = await ok.readObligation(OBL);
  assert.equal(st.slot, SLOT);
  assert.deepEqual([...st.reserves.keys()].sort(), [COLL, DEBT].sort());
  assert.equal(st.market.permissioningAuthority, "11111111111111111111111111111111");
  const bad = K.createKlendLiquidationFeed({ rpc: { call: async () => null, providers: [provider("a"), provider("b", { mutate: (d) => { d[200] ^= 1; return d; } })] } });
  await assert.rejects(bad.readObligation(OBL), { code: "PROVIDER_DISAGREEMENT" });
  const stale = K.createKlendLiquidationFeed({ rpc: { call: async () => null, providers: [provider("a"), provider("b")] }, maxSlotSpread: 10n });
  await assert.rejects(stale.readObligation(OBL, { headSlot: SLOT + 100n }), { code: "STALE_SLOT" });
});

// ------------------------------------------------------------------------------------------ runner

const headClient = (simulate = null) => ({
  redactedUrls: ["https://rpc.example.invalid/"],
  fetchChainHead: async () => ({ slot: SLOT, blockHeight: 1n, blockhash: "11111111111111111111111111111111", lastValidBlockHeight: 2n, recentFeeSamples: 1, p50MicroLamportsPerCu: 1_000n, p75MicroLamportsPerCu: 1_000n }),
  ...(simulate ? { simulateTransaction: simulate } : {}),
});
function tmp(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-klend-exec-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}
/** A feed of one live row whose debt reserve is DEBT, with a readObligation over the same state. */
const feedRow = () => {
  const r = row();
  return { r, feed: { scan: async () => ({ ok: true, observedSlot: SLOT, obligations: [r], stats: { liquidatable: 1 } }), readObligation: async () => state() } };
};

test("runner: a Kamino row reaches the live walk only when the runtime can execute its debt reserve", async (t) => {
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp(t) });
  const walk = (reserve) => {
    const calls = [];
    return { calls, klendLiquidationReserve: reserve, async runCycle({ candidates }) { calls.push(candidates.map((c) => [c.obligationId, Boolean(c.kaminoLiquidation)])); return { candidates: 0, submitted: 0, results: [], reconciled: { checked: 0 } }; }, statusFields() { return {}; } };
  };
  const { feed } = feedRow();
  const ready = walk(DEBT);
  await runScanOnce({ env: { SOL_JITO_LIVE_ARMED: "0" }, config: cfg, rpcClient: headClient(), liquidationFeed: feed, obligations: [], lstOpportunities: [], live: ready });
  assert.deepEqual(ready.calls, [[[OBL, true]]]);
  const other = walk(COLL);
  const res = await runScanOnce({ env: { SOL_JITO_LIVE_ARMED: "0" }, config: cfg, rpcClient: headClient(), liquidationFeed: feed, obligations: [], lstOpportunities: [], live: other });
  assert.deepEqual(other.calls.flat(), []);
  assert.equal(res.status.engines.lendingLiquidations.liveExcludedNoEncoderCount, 1);
  assert.equal(res.status.engines.lendingLiquidations.kaminoShadowSimulation, undefined, "no shadow simulation when live");
});

test("runner (disarmed): the verified leg is shadow-simulated read-only (sigVerify false) and recorded in status", async (t) => {
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp(t) });
  const sims = [];
  const simulate = async (tx, opts) => {
    sims.push({ tx, opts });
    return { context: { slot: Number(SLOT) }, value: { err: { InstructionError: [6, { Custom: 6016 }] }, unitsConsumed: 145_000, logs: [] } };
  };
  const { feed } = feedRow();
  const res = await runScanOnce({ env: { SOL_JITO_LIVE_ARMED: "0" }, config: cfg, rpcClient: headClient(simulate), liquidationFeed: feed, obligations: [], lstOpportunities: [] });
  const sim = res.status.engines.lendingLiquidations.kaminoShadowSimulation;
  assert.equal(sim.verdict, "HEALTHY_AT_SIM");
  assert.equal(sim.code, 6016);
  assert.equal(sims.length, 1);
  assert.equal(sims[0].opts.sigVerify, false);
  assert.equal(sims[0].opts.replaceRecentBlockhash, true);
  assert.ok(Buffer.from(sims[0].tx, "base64").subarray(1, 65).equals(Buffer.alloc(64)), "unsigned: zero signature");
  // verdict mapping: passed the health check (token error inside liquidate) / any other klend error
  const leg = (value) => simulateKlendLiquidationLeg({ feed, rpc: { simulateTransaction: async () => ({ value }) }, row: row() });
  assert.equal((await leg({ err: { InstructionError: [6, { Custom: 1 }] } })).verdict, "PASSED_HEALTH_CHECK");
  assert.equal((await leg({ err: { InstructionError: [6, { Custom: 6009 }] } })).verdict, "KLEND_ReserveStale");
  assert.equal((await simulateKlendLiquidationLeg({ feed: { readObligation: async () => { throw new K.KlendFeedRefusal("PROVIDER_DISAGREEMENT"); } }, rpc: { simulateTransaction: async () => ({}) }, row: row() })).reason, "PROVIDER_DISAGREEMENT");
});

// ------------------------------------------------------------------------------------------ mainnet evidence

test("mainnet: flash borrow from the SOL reserve -> refresh -> liquidate passes every staleness check on 2 providers", () => {
  assert.equal(SIM_FLASH.pass, true);
  assert.equal(SIM_FLASH.tx.withFlash, true);
  assert.ok(SIM_FLASH.providers.length >= 2);
  for (const r of SIM_FLASH.results) {
    assert.deepEqual(r.err, { InstructionError: [SIM_FLASH.tx.liquidateIndex, { Custom: 6016 }] }, r.provider);
    assert.match(r.healthLog, /Obligation is healthy/);
  }
  assert.equal(SIM_FLASH.read.repayReserve, "d4A2prbA2whesmvHaL88BH6Ewn5N4bTSU2Ze8P6Bc4Q");
  assert.equal(base58Encode(S.decodePubkey(SIM_FLASH.read.repayReserve)), SIM_FLASH.read.repayReserve);
});

// ------------------------------------------------------------------------------------------ W69 lookup tables (v0 fit)

const JUP_ALT = pubkeyFor("w69-jupiter-route-alt");
/** ALT account bytes: the real Kamino table, or one built from `addresses`; `deactivate` sets a deactivation slot. */
function altBytes({ addresses = null, deactivate = null } = {}) {
  const real = Buffer.from(LUT.data, "base64");
  const b = addresses ? Buffer.concat([real.subarray(0, 56), ...addresses.map((a) => S.decodePubkey(a))]) : Buffer.from(real);
  if (deactivate !== null) b.writeBigUInt64LE(deactivate, 4);
  return b;
}
/** The executor's live client over `n` fake providers serving `tables` (key -> account, or (providerIndex) -> account). */
const tableRpc = (tables, n = 2) => liveRpc(...Array.from({ length: n }, (_, i) => chainProvider(`https://rpc.provider-${i}.com/`, { tables, index: i })));
const kaminoAlt = (over = {}) => ({ owner: LUT.owner, data: altBytes(over) });
const jupAlt = { owner: LUT.owner, data: altBytes({ addresses: [pubkeyFor("w69-pool"), pubkeyFor("w69-jup-event-authority")] }) };

test("lookup tables: Kamino's pinned Main Market table is the real published one (owner, active, 254 entries, provenance)", () => {
  assert.equal(X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, "FGMSBiyVE8TvZcdQnZETAAKw28tkQJ2ccZy6pyp95URb");
  assert.equal(LUT.address, X.KAMINO_MAIN_MARKET_LOOKUP_TABLE);
  assert.equal(LUT.owner, "AddressLookupTab1e1111111111111111111111111");
  assert.equal(crypto.createHash("sha256").update(Buffer.from(LUT.data, "base64")).digest("hex"), LUT.dataSha256);
  assert.ok(LUT.providers.length >= 2);
  const real = Buffer.from(LUT.data, "base64");
  assert.equal(real.readBigUInt64LE(4), (1n << 64n) - 1n, "active (deactivation slot u64::MAX)");
  assert.equal((real.length - 56) / 32, 254);
  // it holds the accounts this plan needs: the market, its authority's reserves (SOL + the fixture's collateral) and their vaults
  const entries = new Set(Array.from({ length: 254 }, (_, i) => base58Encode(real.subarray(56 + 32 * i, 88 + 32 * i))));
  const st = state();
  for (const k of [MARKET, "d4A2prbA2whesmvHaL88BH6Ewn5N4bTSU2Ze8P6Bc4Q", COLL, st.reserves.get(COLL).supplyVault, st.reserves.get(COLL).collateralMint]) assert.ok(entries.has(k), k);
});

test("lookup tables: quorum validation refuses wrong owner, deactivated, missing, provider disagreement and a lone provider", async () => {
  const read = (tables, n) => X.fetchLookupTables(tableRpc(tables, n), [X.KAMINO_MAIN_MARKET_LOOKUP_TABLE], { quorum: {} });
  const ok = await read(new Map([[X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, kaminoAlt()]]));
  assert.equal(ok[0].addresses.length, 254);
  const code = (tables, n) => read(tables, n).then(() => "OK", (e) => e.code);
  assert.equal(await code(new Map([[X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, { ...kaminoAlt(), owner: S.SYSTEM_PROGRAM_ID }]])), "ALT_OWNER_MISMATCH");
  assert.equal(await code(new Map([[X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, kaminoAlt({ deactivate: SLOT })]])), "ALT_DEACTIVATED");
  assert.equal(await code(new Map()), "ALT_MISSING");
  const torn = (i) => (i === 0 ? kaminoAlt() : kaminoAlt({ addresses: [pubkeyFor("other")] }));
  assert.equal(await code(new Map([[X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, torn]])), "PROVIDER_DISAGREEMENT");
  assert.equal(await code(new Map([[X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, kaminoAlt()]]), 1), "RPC_QUORUM_UNMET");
});

test("build: Kamino + Jupiter tables through the executor's quorum read; v0 compile golden resolves back to every account", async () => {
  const built = await build(resolve({ alts: [JUP_ALT], rpc: quorumRpc({ tables: new Map([[X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, kaminoAlt()], [JUP_ALT, jupAlt]]) }) }));
  assert.deepEqual(built.addressLookupTables.map((t) => t.key), [X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, JUP_ALT]);
  const msg = S.compileV0Message({ payer: PAYER, instructions: built.instructions, recentBlockhash: "11111111111111111111111111111111", addressLookupTables: built.addressLookupTables });
  const bytes = S.serializeV0Message(msg);
  assert.equal(built.liquidation.txBytes, bytes.length + 65);
  assert.ok(built.liquidation.txBytes <= S.SOLANA_MAX_TX_BYTES);
  // golden: exact wire bytes for the fixture plan (mainnet obligation + Kamino's real table + fake Jupiter route)
  assert.deepEqual({ bytes: built.liquidation.txBytes, sha256: crypto.createHash("sha256").update(bytes).digest("hex"), static: msg.staticAccountKeys.length,
    lookups: msg.addressTableLookups.map((l) => [l.writableIndexes.length, l.readonlyIndexes.length]) }, GOLDEN_V0);
  // resolution: decode, expand each table lookup like the runtime does, and recover every instruction's exact accounts
  const d = S.decodeV0Message(bytes);
  const tables = new Map(built.addressLookupTables.map((t) => [t.key, t.addresses]));
  const keys = [...d.staticAccountKeys, ...d.addressTableLookups.flatMap((l) => l.writableIndexes.map((i) => tables.get(l.accountKey)[i])),
    ...d.addressTableLookups.flatMap((l) => l.readonlyIndexes.map((i) => tables.get(l.accountKey)[i]))];
  d.compiledInstructions.forEach((c, i) => {
    assert.equal(keys[c.programIdIndex], built.instructions[i].programId);
    assert.deepEqual(c.accountKeyIndexes.map((j) => keys[j]), built.instructions[i].keys.map((k) => k.pubkey), `instruction #${i}`);
  });
  assert.ok(msg.staticAccountKeys.includes(S.JITO_TIP_ACCOUNTS[0]), "the Jito tip account stays static");
});

test("build refuses: deactivated / disagreeing / missing table, and a plan that still exceeds 1,232 bytes", async () => {
  const code = (tables, alts = []) => build(resolve({ alts, rpc: quorumRpc({ tables }) })).then(() => "BUILT", (e) => e.code);
  assert.equal(await code(new Map([[X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, kaminoAlt({ deactivate: SLOT })]])), "ALT_DEACTIVATED");
  assert.equal(await code(new Map([[X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, kaminoAlt()], [JUP_ALT, (i) => (i ? jupAlt : kaminoAlt())]]), [JUP_ALT]), "PROVIDER_DISAGREEMENT");
  assert.equal(await code(new Map([[X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, kaminoAlt()]]), [JUP_ALT]), "ALT_MISSING");
  // a published table lacking this obligation's reserve accounts: still over the packet limit, refused before signing
  assert.equal(await code(new Map([[X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, kaminoAlt({ addresses: [MARKET] })]])), "KLEND_LIQ_TX_TOO_LARGE");
  const ixs = (await build(resolve())).instructions;
  assert.throws(() => X.assertKlendLiquidationTxFits({ payer: PAYER, instructions: ixs, addressLookupTables: [] }), (e) => e.code === "KLEND_LIQ_TX_TOO_LARGE" && /bytes \(> 1232, \d+ over\)/.test(e.message));
});

test("mainnet: the FULL v0 transaction (Kamino + Jupiter tables, real route) fits and fails only at the health check on 2 providers", () => {
  assert.equal(SIM_V0.pass, true);
  assert.equal(SIM_V0.tx.fullV0, true);
  assert.ok(SIM_V0.providers.length >= 2);
  assert.ok(SIM_V0.tx.bytes <= S.SOLANA_MAX_TX_BYTES && SIM_V0.tx.v0.withoutTablesBytes > S.SOLANA_MAX_TX_BYTES);
  assert.equal(SIM_V0.tx.lookupTables[0].key, X.KAMINO_MAIN_MARKET_LOOKUP_TABLE);
  for (const r of SIM_V0.results) {
    assert.deepEqual(r.err, { InstructionError: [SIM_V0.tx.liquidateIndex, { Custom: 6016 }] }, r.provider);
    assert.match(r.healthLog, /Obligation is healthy/);
  }
});

// ------------------------------------------------------------------------------------------ #845 round 2 (Codex at c43e883c)

/** `getMultipleAccounts` provider at `slot`; `honorPin` answers at max(slot, minContextSlot) like a real RPC; Clock encodes the answer slot. */
function slotProvider(name, { slot = SLOT, honorPin = true, clockTweak = null } = {}) {
  const accounts = new Map(raw);
  accounts.set(OBL, obligationBytes());
  const calls = [];
  return {
    calls,
    provider: name,
    async call(method, params) {
      assert.equal(method, "getMultipleAccounts");
      const pin = params[1]?.minContextSlot;
      calls.push(pin ?? null);
      const at = honorPin && pin !== undefined && BigInt(pin) > slot ? BigInt(pin) : slot;
      return { context: { slot: Number(at) }, value: params[0].map((k) => {
        let data = accounts.get(k).data;
        if (k === CLOCK) {
          data = Buffer.from(data);
          const base = data.readBigUInt64LE(0);
          data.writeBigUInt64LE(at, 0);
          data.writeBigInt64LE(data.readBigInt64LE(32) + (at > base ? at - base : 0n), 32); // ~1 s per slot, the same on every provider
          if (clockTweak) clockTweak(data);
        }
        return { owner: accounts.get(k).owner, data: [data.toString("base64"), "base64"] };
      }) };
    },
  };
}
const feedOf = (...providers) => K.createKlendLiquidationFeed({ rpc: { call: async () => null, providers }, sameSlotRetryMs: 0 });
const buildCode = async (opts) => {
  const plan = resolve(opts);
  if (!plan.ok) return plan.reason;
  return build(plan).then((b) => ({ built: b }), (err) => err.code);
};

test("R2 #1 (Codex fixture): both providers agree 100 slots behind the cycle head -> STALE_SLOT, never a plan (fails on c43e883c)", async () => {
  const head = SLOT + 100n;
  // matching, consistent data at SLOT with the cycle head at SLOT + 100: the executor checks the returned slot itself
  // #850 round 3: the executor reads the plan itself, pinned to >= head - maxSlotLag, and refuses before any decode
  assert.equal(await buildCode({ cfg: { currentSlot: head } }), "STALE_SLOT");
  // within maxSlotLag (10) of the head, and a build that reads newer than the head, both build; the bound is the read's pin
  const log = [];
  const ok = await buildCode({ rpc: quorumRpc({ log }), cfg: { currentSlot: SLOT + 10n } });
  assert.equal(ok.built.minContextSlot, SLOT);
  assert.deepEqual(log.slice(0, 2).map((l) => l.pin), [Number(SLOT), Number(SLOT)], "obligation read pinned to head - lag on both providers");
  assert.ok((await buildCode({ cfg: { currentSlot: SLOT - 3n } })).built);
  assert.equal(await buildCode({ cfg: { currentSlot: SLOT + 11n } }), "STALE_SLOT");
  assert.equal(await buildCode({ cfg: { currentSlot: SLOT + 11n, maxSlotLag: 11n } }).then((r) => Boolean(r.built)), true);
  // no cycle head at all: refused at plan time
  assert.equal(await buildCode({ cfg: { currentSlot: null } }), "HEAD_SLOT_UNAVAILABLE");
  // the feed pins its reads to >= head - maxSlotLag (minContextSlot); a provider that honours it is read there
  const a = slotProvider("a");
  const b = slotProvider("b");
  const st = await feedOf(a, b).readObligation(OBL, { headSlot: head, maxSlotLag: 10n });
  assert.equal(st.slot, head - 10n);
  assert.equal(a.calls[0], Number(head - 10n));
});

test("R2 #2 (Codex fixture): providers at adjacent slots with different Clock bytes -> never a plan; one slot, every account byte-equal (fails on c43e883c)", async () => {
  // Codex's fixture: provider B one slot ahead (its Clock one slot on), neither moves -> the reads never meet at one slot
  const fixed = feedOf(slotProvider("a", { honorPin: false }), slotProvider("b", { slot: SLOT + 1n, honorPin: false }));
  await assert.rejects(fixed.readObligation(OBL), { code: "PROVIDER_SLOT_MISMATCH" });
  assert.equal(await buildCode({ rpc: liveRpc(chainProvider("https://rpc.alpha-provider.com/"), chainProvider("https://rpc.beta-provider.net/", { slot: SLOT + 1n })) }), "PROVIDER_SLOT_MISMATCH");
  // a provider that honours minContextSlot is re-read at the higher slot: both answer there and the Clock bytes are compared
  const a = slotProvider("a");
  const b = slotProvider("b", { slot: SLOT + 1n });
  const st = await feedOf(a, b).readObligation(OBL);
  assert.equal(st.slot, SLOT + 1n);
  assert.equal(st.obligationSlot, st.slot, "obligation, market, Clock and reserves: one slot");
  assert.equal(st.clock.slot, SLOT + 1n);
  assert.ok(a.calls.includes(Number(SLOT + 1n)), "A was re-read pinned to B's slot");
  // same slot, Clock bytes differ (unix time +1 s on B) -> PROVIDER_DISAGREEMENT
  const drift = feedOf(slotProvider("a"), slotProvider("b", { clockTweak: (d) => d.writeBigInt64LE(d.readBigInt64LE(32) + 1n, 32) }));
  await assert.rejects(drift.readObligation(OBL), { code: "PROVIDER_DISAGREEMENT" });
  // defence in depth: a decoded plan whose obligation and reserves name different slots is refused
  assert.equal(await buildCode({ cfg: { klendLiquidationCodec: { ...CODEC, decodePlan: (got) => ({ ...K.decodeKlendPlanRead(got), obligationSlot: got.slot - 1n }) } } }), "PLAN_READ_SLOTS_DIFFER");
});

test("R2 sweep: the flash fee the floor charges is the plan-slot WSOL reserve's; a snapshot fee from another slot that differs refuses (fails on c43e883c)", async () => {
  assert.equal(await buildCode({ cfg: { klendFlashFeeReader: async () => ({ flashLoanFeeSf: 5n }), flashFeeBps: "10" } }), "KLEND_FLASH_FEE_MISMATCH");
  assert.ok((await buildCode({ cfg: { klendFlashFeeReader: async () => ({ flashLoanFeeSf: "0" }) } })).built);
  assert.ok((await buildCode({ cfg: { klendFlashFeeReader: null } })).built, "no snapshot: the plan-slot fee alone");
});

test("R2 sweep: the disarmed shadow re-read carries the cycle head; the codec is required (no static import from the executor)", async (t) => {
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp(t) });
  const seen = [];
  const r = row();
  const feed = { scan: async () => ({ ok: true, observedSlot: SLOT, obligations: [r], stats: { liquidatable: 1 } }), readObligation: async (_a, o) => (seen.push(o), state()) };
  const simulate = async () => ({ context: { slot: Number(SLOT) }, value: { err: { InstructionError: [6, { Custom: 6016 }] }, unitsConsumed: 1, logs: [] } });
  await runScanOnce({ env: { SOL_JITO_LIVE_ARMED: "0" }, config: cfg, rpcClient: headClient(simulate), liquidationFeed: feed, obligations: [], lstOpportunities: [] });
  assert.deepEqual(seen, [{ headSlot: SLOT }]);
  assert.equal(resolve({ cfg: { klendLiquidationCodec: null } }).reason, "EXECUTION_UNRESOLVED: KLEND_LIQ_CODEC_NOT_CONFIGURED");
  assert.doesNotMatch(fs.readFileSync(path.join(HERE, "../../sol_live_executor.mjs"), "utf8"), /from "\.\/(kamino_liquidation_feed|klend_liquidation_encoder)\.mjs"/);
});

// ------------------------------------------------------------------------------------------ #845 round 3 (Codex at 24395920)

/** Obligation bytes that differ per slot (debt scale 130 + slot % 7 over 100: every one liquidatable), or `healthyAt` slots at 100 / 100. */
const oblAt = (slot, healthyAt = null) => (healthyAt?.has(slot) ? obligationBytes(100n, 100n) : obligationBytes(130n + (slot % 7n), 100n));
/** Every account as it stands at `at` (the Clock encodes `at`, ~1 s per slot past the fixture slot); `lie` flips an obligation byte. */
function accountsAt(keys, at, { healthyAt = null, lie = false } = {}) {
  return keys.map((k) => {
    let a = k === OBL ? oblAt(at, healthyAt) : raw.get(k);
    let data = a.data;
    if (k === CLOCK) {
      data = Buffer.from(data);
      const base = data.readBigUInt64LE(0);
      data.writeBigUInt64LE(at, 0);
      data.writeBigInt64LE(data.readBigInt64LE(32) + (at > base ? at - base : 0n), 32);
    }
    if (lie && k === OBL) (data = Buffer.from(data))[200] ^= 1;
    return { owner: a.owner, data: [data.toString("base64"), "base64"] };
  });
}
/** Seeded mulberry32: rnd(n) is a uniform integer in [0, n). */
function prng(seed) {
  let a = seed >>> 0;
  return (n) => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return (((t ^ (t >>> 14)) >>> 0) % n);
  };
}
/** A provider whose answer slot is `slotOf(callIndex, pin)` (a number = its slot; an Error = it fails). */
/** `scripted` providers behind the executor's own live client (`https://rpc.<name>-scripted.com/`: one registrable domain each). */
const liveOf = (...ps) => liveRpc(...ps.map((p) => ({ url: `https://rpc.${p.provider}-scripted.com/`, call: p.call })));
function scripted(name, slotOf, opts = {}) {
  const log = [];
  return {
    log,
    provider: name,
    async call(method, params) {
      assert.equal(method, "getMultipleAccounts");
      const pin = params[1]?.minContextSlot === undefined ? null : BigInt(params[1].minContextSlot);
      const at = slotOf(log.length, pin);
      log.push({ pin, at: at instanceof Error ? null : at, keys: params[0].length });
      if (at instanceof Error) throw Object.assign(at, { code: "RPC_FAILED" });
      return { context: { slot: Number(at) }, value: accountsAt(params[0], at, opts) };
    },
  };
}

test("R3 (Codex fixture): a re-read pinned to the higher slot answered below it by every provider -> REPLY_BELOW_MIN_SLOT, never a plan (fails on 24395920)", async () => {
  const healthyAt = new Set([SLOT + 1n]); // the newer state is healthy; the older one liquidatable
  // A: obligation read at SLOT, plan read at SLOT + 1, then (ignoring the pin) the older SLOT again; B: SLOT, ignoring every pin
  const a = scripted("a", (i) => (i <= 0 ? SLOT : i === 1 ? SLOT + 1n : SLOT), { healthyAt });
  const b = scripted("b", () => SLOT, { healthyAt });
  assert.equal(await buildCode({ rpc: liveOf(a, b), cfg: { currentSlot: SLOT } }), "REPLY_BELOW_MIN_SLOT");
  // the plan read was retried pinned to SLOT + 1, and every answer below that pin was discarded (no fallback to SLOT)
  assert.deepEqual(a.log.map((l) => l.pin), [SLOT - 10n, SLOT, SLOT + 1n, SLOT + 1n, SLOT + 1n]);
  await assert.rejects(feedOf(scripted("a", (i) => (i === 1 ? SLOT + 1n : SLOT)), scripted("b", () => SLOT)).readObligation(OBL, { headSlot: SLOT }), (err) => {
    assert.equal(err.code, "REPLY_BELOW_MIN_SLOT");
    assert.match(err.message, /below the requested minContextSlot/);
    return true;
  });
  // matched control: both providers honour the pin -> both read at SLOT + 1 -> the healthy state refuses at build
  const honour = (name) => scripted(name, (i, pin) => (i === 1 && name === "a" ? SLOT + 1n : pin !== null && pin > SLOT ? pin : SLOT), { healthyAt });
  assert.equal(await buildCode({ rpc: liveOf(honour("a"), honour("b")), cfg: { currentSlot: SLOT } }), "OBLIGATION_HEALTHY_AT_BUILD");
  // three providers, two honour the pin: the re-read meets at SLOT + 1 on those two; B's older answer is discarded, never used
  const up = (pin) => (pin !== null && pin > SLOT ? pin : SLOT);
  const three = feedOf(scripted("a", (i, pin) => (i === 1 ? SLOT + 1n : up(pin))), scripted("b", () => SLOT), scripted("c", (_i, pin) => up(pin)));
  const st = await three.readObligation(OBL, { headSlot: SLOT });
  assert.equal(st.slot, SLOT + 1n);
  assert.deepEqual(st.obligation, K.decodeKlendObligation(oblAt(SLOT + 1n)));
  // only two providers, one of them below the pin on every re-read: no quorum at one slot -> PROVIDER_SLOT_MISMATCH
  await assert.rejects(feedOf(scripted("a", (i, pin) => (i === 1 ? SLOT + 1n : up(pin))), scripted("b", () => SLOT)).readObligation(OBL, { headSlot: SLOT }), { code: "PROVIDER_SLOT_MISMATCH" });
});

test("R3 validator: a reply is used only at >= minContextSlot and >= the head bound, by >= quorum providers at ONE slot, byte-equal (property, 3000 cases)", () => {
  const rnd = prng(0x845_0003);
  const acct = (tag) => ({ owner: "o", data: Buffer.from([tag]) });
  const seen = new Set();
  for (let t = 0; t < 3000; t++) {
    const n = 1 + rnd(4);
    const quorum = 1 + rnd(2);
    const floor = rnd(3) === 0 ? null : 99n + BigInt(rnd(3));
    const min = rnd(3) === 0 ? null : 99n + BigInt(rnd(5));
    // #850 round 3: a reply's provider is its `providerIdentity`; an alias of an earlier one is the same witness, none is none
    const NAMES = ["rpc.a.com", " RPC.A.COM ", "https://b.com/x", "B.com", "c.com", undefined, ""];
    const replies = Array.from({ length: n }, () => {
      const k = rnd(6);
      const provider = NAMES[rnd(NAMES.length)];
      if (k === 0) return { provider, err: Object.assign(new Error("down"), { code: rnd(2) ? "RPC_FAILED" : "RPC_MALFORMED" }) };
      return { provider, slot: 98n + BigInt(rnd(6)), accounts: [acct(k === 1 ? 9 : 1), null] }; // k === 1: a liar's bytes
    });
    const v = K.validateKlendAccountReplies(replies, { minContextSlot: min, headFloor: floor, quorum });
    const usable = replies.filter((r) => r.slot !== undefined && Q.providerIdentity(r.provider) && (floor === null || r.slot >= floor) && (min === null || r.slot >= min));
    const oneSlot = usable.length > 0 && usable.every((r) => r.slot === usable[0].slot);
    const sameBytes = usable.every((r) => r.accounts[0].data.equals(usable[0].accounts[0].data));
    // #850 round 2: a caller asking for quorum 1 still gets 2 (no path trusts a single reply); round 3: 2 IDENTITIES
    const need = Math.max(2, quorum);
    const expectOk = new Set(usable.map((r) => Q.providerIdentity(r.provider))).size >= need && oneSlot && sameBytes;
    assert.equal(v.ok, expectOk, JSON.stringify({ t, floor: String(floor), min: String(min), quorum, v: v.code, slots: replies.map((r) => String(r.slot ?? r.err.code)) }));
    if (v.ok) {
      for (const i of v.used) {
        const r = replies[i];
        assert.ok(r.slot === v.slot && (floor === null || r.slot >= floor) && (min === null || r.slot >= min));
        assert.ok(r.accounts[0].data.equals(v.accounts[0].data));
      }
      assert.ok(v.used.length >= need && v.providers.length >= need && new Set(v.providers).size === v.providers.length);
      assert.deepEqual(v.providers, [...new Set(v.used.map((i) => Q.providerIdentity(replies[i].provider)))]);
      assert.ok(v.discarded.every((d) => !v.used.includes(d.i)));
    } else {
      assert.match(v.code, /^(STALE_SLOT|REPLY_BELOW_MIN_SLOT|PROVIDER_SLOT_MISMATCH|PROVIDER_DISAGREEMENT|RPC_QUORUM_UNMET|RPC_MALFORMED)$/);
      if (v.retrySlot !== null) assert.ok(usable.some((r) => r.slot === v.retrySlot), "a re-read is pinned only to a slot a usable reply reached");
    }
    seen.add(v.ok ? "OK" : v.code);
  }
  for (const c of ["OK", "STALE_SLOT", "REPLY_BELOW_MIN_SLOT", "PROVIDER_SLOT_MISMATCH", "PROVIDER_DISAGREEMENT", "RPC_QUORUM_UNMET", "RPC_MALFORMED"]) assert.ok(seen.has(c), `case ${c} reached`);
});

test("R3 property: random providers (honour / ignore / lag / lead / lie / regress / stuck / error) -> a plan only from >= 2 replies at one slot >= every pin and the head bound, else a named refusal (800 trials)", async () => {
  const rnd = prng(0x24395920);
  const HEAD = SLOT + 50n;
  const LAG = 10n;
  const FLOOR = HEAD - LAG;
  // regress: a load-balanced provider whose plan read lands one slot ahead and every later read back on the older node,
  // ignoring the pin; stuck: never moves, ignores the pin. regress + stuck is Codex's round-2 fixture.
  const KINDS = ["honour", "ignore", "lag", "lead", "lie", "regress", "stuck", "error"];
  const outcomes = {};
  const kindsSeen = new Set();
  for (let t = 0; t < 800; t++) {
    const n = 2 + rnd(2);
    const provs = Array.from({ length: n }, (_, p) => {
      const kind = KINDS[rnd(KINDS.length)];
      kindsSeen.add(kind);
      let s = kind === "lag" ? HEAD - LAG - 1n - BigInt(rnd(20)) : kind === "lead" ? HEAD + 1n + BigInt(rnd(3)) : kind === "regress" || kind === "stuck" ? HEAD - 2n : HEAD - BigInt(rnd(5));
      const honours = kind === "honour" || kind === "lead";
      const pr = scripted(`p${p}`, (i, pin) => {
        if (kind === "error") return new Error("down");
        if (kind === "regress") return i === 1 ? s + 1n : s;
        if (kind === "stuck") return s;
        s += BigInt(rnd(2)); // the chain moves on between reads
        if (honours && pin !== null && pin > s) {
          if (rnd(2)) s = pin; // caught up
          else return new Error("min context slot not reached");
        }
        return s;
      }, { lie: kind === "lie" });
      return pr;
    });
    const feed = K.createKlendLiquidationFeed({ rpc: { call: async () => null, providers: provs }, sameSlotRetryMs: 0 });
    let st = null;
    let code = null;
    try {
      st = await feed.readObligation(OBL, { headSlot: HEAD, maxSlotLag: LAG });
    } catch (err) {
      code = err.code;
    }
    if (st) {
      // the final read of every provider is the plan read; >= 2 of them answered at st.slot, at or above every pin it sent
      const last = provs.map((p) => p.log.at(-1));
      const at = last.filter((l) => l.at === st.slot);
      assert.ok(at.length >= 2, `trial ${t}: quorum at ${st.slot}`);
      for (const l of last) assert.ok(l.pin === null || st.slot >= l.pin, `trial ${t}: plan slot ${st.slot} below the pin ${l.pin}`);
      assert.ok(st.slot >= FLOOR, `trial ${t}: plan slot ${st.slot} below the head bound ${FLOOR}`);
      assert.equal(st.obligationSlot, st.slot);
      assert.equal(st.clock.slot, st.slot);
      // the plan's bytes are the honest bytes AT that slot (never a liar's, never another slot's)
      assert.deepEqual(st.obligation, K.decodeKlendObligation(oblAt(st.slot)));
      outcomes.OK = (outcomes.OK ?? 0) + 1;
    } else {
      assert.match(code, /^(STALE_SLOT|REPLY_BELOW_MIN_SLOT|PROVIDER_SLOT_MISMATCH|PROVIDER_DISAGREEMENT|RPC_QUORUM_UNMET)$/, `trial ${t}: ${code}`);
      outcomes[code] = (outcomes[code] ?? 0) + 1;
    }
  }
  assert.deepEqual([...kindsSeen].sort(), [...KINDS].sort());
  for (const c of ["OK", "STALE_SLOT", "REPLY_BELOW_MIN_SLOT", "PROVIDER_SLOT_MISMATCH", "PROVIDER_DISAGREEMENT", "RPC_QUORUM_UNMET"]) assert.ok(outcomes[c] > 0, `outcome ${c} reached: ${JSON.stringify(outcomes)}`);
});

test("R3 restack (#850): lookup-table reads pass the same reply validator: one slot, >= the plan slot, >= head - maxSlotLag (fails on 33102f01)", async () => {
  const T = X.KAMINO_MAIN_MARKET_LOOKUP_TABLE;
  /** providers answering the table at `slotOf(i, pin)` (same bytes at every slot: only the slot rule can refuse). */
  const lutFeed = (...slotOf) => K.createKlendLiquidationFeed({ sameSlotRetryMs: 0, rpc: { call: async () => null, providers: slotOf.map((f, i) => ({
    provider: `p${i}`,
    async call(method, params) {
      assert.equal(method, "getMultipleAccounts");
      const pin = params[1]?.minContextSlot === undefined ? null : BigInt(params[1].minContextSlot);
      return { context: { slot: Number(f(pin)) }, value: params[0].map(() => ({ owner: LUT.owner, data: [altBytes().toString("base64"), "base64"] })) };
    },
  })) } });
  const at = (s) => () => s;
  const honour = (s) => (pin) => (pin !== null && pin > s ? pin : s);
  const code = (p) => p.then((r) => `OK@${r.slot}`, (e) => e.code);
  // identical bytes 100 slots behind the cycle head: refused, never compared as current
  assert.equal(await code(lutFeed(at(SLOT), at(SLOT)).readAccounts([T], { headSlot: SLOT + 100n, maxSlotLag: 10n })), "STALE_SLOT");
  // below the plan read's slot (a provider ignoring the pin): discarded
  assert.equal(await code(lutFeed(at(SLOT), at(SLOT)).readAccounts([T], { headSlot: SLOT + 1n, minSlot: SLOT + 1n })), "REPLY_BELOW_MIN_SLOT");
  // bytes at two different slots are never compared as one view: re-read at the higher slot, or refused
  assert.equal(await code(lutFeed(at(SLOT), at(SLOT + 1n)).readAccounts([T])), "PROVIDER_SLOT_MISMATCH");
  assert.equal(await code(lutFeed(honour(SLOT), at(SLOT + 1n)).readAccounts([T], { headSlot: SLOT + 1n, minSlot: SLOT })), `OK@${SLOT + 1n}`);
  // the executor's own table read is pinned to max(head - maxSlotLag, the plan read's slot) on every provider
  const log = [];
  const built = await build(resolve({ rpc: quorumRpc({ log }) }));
  assert.equal(built.addressLookupTables[0].key, T);
  assert.deepEqual(log.filter((l) => l.keys.includes(T)).map((l) => l.pin), [Number(SLOT), Number(SLOT)]);
});

// ------------------------------------------------------------------------------------------ #850 round 2 (Codex at 7aaa5d52)

test("#850 R2 (Codex fixture): an injected client with no provider list never builds a transaction from one account read (fails on 7aaa5d52)", async () => {
  const log = [];
  const single = chainProvider("https://rpc.single-provider.com/", { log });
  // the feed (scan / disarmed shadow) declines a bare `{ call }` client before any account read
  const feed = createRunnerKlendLiquidationFeed({ env: { SOL_JITO_KLEND_LIQ_SCAN: "1" }, rpc: { call: (m, p) => single.call(m, p) } });
  await assert.rejects(feed.readAccounts([X.KAMINO_MAIN_MARKET_LOOKUP_TABLE]), { code: "RPC_QUORUM_UNMET" });
  await assert.rejects(feed.readObligation(OBL), { code: "RPC_QUORUM_UNMET" });
  // the executor never takes such a client (nor its reads) at all: it reads through its own live client only
  assert.equal(await buildCode({ rpc: { call: (m, p) => single.call(m, p), getMultipleAccounts: (k, o) => single.call("getMultipleAccounts", [k, o]) } }), "EXECUTION_UNRESOLVED: KLEND_QUORUM_RPC_NOT_CONFIGURED");
  assert.equal(await buildCode({ cfg: { klendLookupTableReader: (keys, o) => feed.readAccounts(keys, o) } }), "KLEND_READER_INJECTION_REFUSED");
  assert.deepEqual(log, [], "declined before any account read");
});

// ------------------------------------------------------------------------------------------ #850 round 3 (Codex at 85bd3002)

test("#850 R3 (Codex fixture): a custom plan / table reader whose labels alias one provider never builds (fails on 85bd3002)", async () => {
  // Codex's three alias shapes plus two more; each reader returns ONE response relabelled as two providers
  const ALIASES = { case: ["Alpha", "alpha"], whitespace: ["alpha", " alpha "], blank: ["alpha", " "], path: ["https://a.x.com/1", "https://a.x.com/2"], subdomain: ["https://a.helius-rpc.com", "https://b.helius-rpc.com"] };
  const lutOnce = async (keys) => ({ accounts: keys.map((k) => (k === LUT.address ? { owner: LUT.owner, data: Buffer.from(LUT.data, "base64") } : null)) });
  const got = {};
  for (const [name, providers] of Object.entries(ALIASES)) {
    const plan = await buildCode({ cfg: { klendLiquidationReader: async () => ({ ...state(), providers }) } });
    const lut = await buildCode({ cfg: { klendLookupTableReader: async (keys) => ({ ...(await lutOnce(keys)), providers }) } });
    got[name] = [plan?.built ? "BUILT" : plan, lut?.built ? "BUILT" : lut];
  }
  assert.deepEqual(got, Object.fromEntries(Object.keys(ALIASES).map((n) => [n, ["KLEND_READER_INJECTION_REFUSED", "KLEND_READER_INJECTION_REFUSED"]])));
  // the same aliases as CONFIGURED URLs: one provider identity -> declined before any account request
  for (const [name, [a, b]] of Object.entries({ case: ["https://RPC.Alpha-Provider.com/", "https://rpc.alpha-provider.com/"], path: ["https://a.x.com/1", "https://a.x.com/2"], subdomain: ["https://a.helius-rpc.com/", "https://b.helius-rpc.com/"] })) {
    const log = [];
    assert.equal(await buildCode({ rpc: liveRpc(chainProvider(a, { log }), chainProvider(b, { log })) }), "RPC_QUORUM_UNMET", name);
    assert.deepEqual(log, [], `${name}: no account request`);
  }
});

test("#850 R3: label variants of ONE provider count as one everywhere: providerIdentity, armed preflight, endpoint grouping, feed, validator, executor", async () => {
  const ONE = {
    "case": ["https://RPC.Alpha-Provider.COM/", "https://rpc.alpha-provider.com/"],
    "whitespace": ["  https://rpc.alpha-provider.com/ ", "https://rpc.alpha-provider.com/"],
    "trailing slash": ["https://rpc.alpha-provider.com", "https://rpc.alpha-provider.com/"],
    "same host, different path": ["https://rpc.alpha-provider.com/key-a", "https://rpc.alpha-provider.com/key-b"],
    "same host, different port": ["https://rpc.alpha-provider.com:8443/", "https://rpc.alpha-provider.com/"],
    "same registrable domain": ["https://mainnet.alpha-provider.com/", "https://eu.rpc.alpha-provider.com/"],
    "same registrable domain (multi-label suffix)": ["https://a.provider.co.uk/", "https://b.provider.co.uk/"],
    "bare label vs URL": [" RPC.ALPHA-PROVIDER.COM ", "https://rpc.alpha-provider.com/x"],
  };
  const TWO = { "two registrable domains": ["https://rpc.alpha-provider.com/", "https://rpc.beta-provider.net/"], "same label, different suffix": ["https://alpha.com/", "https://alpha.net/"] };
  const acct = { owner: "o", data: Buffer.from([1]) };
  const rows = {};
  for (const [name, [a, b]] of Object.entries({ ...ONE, ...TWO })) {
    const fake = { call: async () => null };
    let feed;
    try {
      K.klendQuorumProviders({ providers: [{ provider: a, ...fake }, { provider: b, ...fake }] });
      feed = 2;
    } catch (e) {
      assert.equal(e.code, "RPC_QUORUM_UNMET");
      feed = 1;
    }
    const v = K.validateKlendAccountReplies([{ provider: a, slot: SLOT, accounts: [acct] }, { provider: b, slot: SLOT, accounts: [acct] }]);
    const log = [];
    const urls = [a, b].map((u) => (/^\s*https:/.test(u) ? u : `https://${u.trim()}/`));
    const built = await buildCode({ rpc: liveRpc(chainProvider(urls[0], { log, index: 0 }), chainProvider(urls[1], { log, index: 1 })) });
    rows[name] = {
      identity: Q.providerIdentity(a) === Q.providerIdentity(b) ? 1 : 2,
      preflight: Q.distinctSolRpcHosts(urls).size,
      grouping: Q.groupSolRpcProviders(urls).length,
      feed,
      validator: v.ok ? v.providers.length : 1,
      executor: built?.built ? 2 : (assert.equal(built, "RPC_QUORUM_UNMET", name), assert.deepEqual(log, [], name), 1),
    };
  }
  const want = (n) => ({ identity: n, preflight: n, grouping: n, feed: n, validator: n, executor: n });
  assert.deepEqual(rows, Object.fromEntries([...Object.keys(ONE).map((k) => [k, want(1)]), ...Object.keys(TWO).map((k) => [k, want(2)])]));
  // nothing that names no host is a provider
  for (const x of [undefined, null, 7, "", "   ", "https://", "#0"]) assert.equal(Q.providerIdentity(x), null, String(x));
  // idempotent: an identity is its own identity (the feed client's labels are identities already)
  for (const [a] of Object.values({ ...ONE, ...TWO })) assert.equal(Q.providerIdentity(Q.providerIdentity(a)), Q.providerIdentity(a));
});

test("#850 R3 follow-up: the reply validator counts identities, never indices or spellings", () => {
  const acct = { owner: "o", data: Buffer.from([1]) };
  const at = (provider) => ({ provider, slot: SLOT, accounts: [acct] });
  const code = (replies) => {
    const v = K.validateKlendAccountReplies(replies);
    return v.ok ? `OK:${v.providers.join(",")}` : v.code;
  };
  assert.equal(code([at(undefined), at(undefined)]), "RPC_QUORUM_UNMET", "anonymous replies are no witnesses");
  assert.equal(code([at("a.com"), at(undefined)]), "RPC_QUORUM_UNMET");
  assert.equal(code([at("a.com"), at(" A.COM ")]), "RPC_QUORUM_UNMET", "a spelling alias is the same witness");
  assert.equal(code([at("a.com"), at("https://x.a.com/rpc")]), "RPC_QUORUM_UNMET");
  assert.equal(code([at("a.com"), at("b.com")]), "OK:a.com,b.com");
  assert.equal(code([at("a.com"), at("A.com"), at("b.com")]), "OK:a.com,b.com", "aliases still compared byte for byte, counted once");
  assert.equal(code([at("a.com"), { ...at("A.com"), accounts: [{ owner: "o", data: Buffer.from([2]) }] }, at("b.com")]), "PROVIDER_DISAGREEMENT");
  assert.equal(K.validateKlendAccountReplies([at(""), at("b.com")]).discarded[0].code, "PROVIDER_UNIDENTIFIED");
});

test("#850 R3: no reader can be injected into the build path; with the arming flags on, constructing the runtime with one refuses before the key is read", async (t) => {
  const dir = () => tmp(t);
  const armed = { SOL_JITO_LIVE_ARMED: "1", APEX_SOL_PRIVATE_KEY: "never-read", SOL_RPC_PRIMARY_URL: FAKE_RPC_URL, SOL_RPC_FALLBACK_URL: FAKE_FALLBACK_RPC_URL, SOL_JITO_BLOCK_ENGINE_REGIONS: "frankfurt", ...ENV };
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: dir() });
  const READERS = {
    klendLiquidationReader: async () => state(),
    klendLookupTableReader: async (keys) => ({ accounts: keys.map(() => null), providers: ["a.com", "b.com"] }),
  };
  for (const [name, reader] of Object.entries(READERS)) {
    for (const env of [armed, { ...armed, SOL_JITO_LIVE_ARMED: "0" }]) {
      let keyReads = 0;
      const err = await X.createSolLiveRuntime({ env, cfg, signerLockDir: dir(), haltPaths: [], klendLiquidationCodec: CODEC, keyLoader: () => (keyReads++, null), fetchImpl: async () => assert.fail("no network"), [name]: reader }).then(() => null, (e) => e);
      assert.equal(err?.code, "ARMED_PREFLIGHT_REFUSED", `${name} armed=${env.SOL_JITO_LIVE_ARMED}`);
      assert.ok(err.problems.some((p) => p.startsWith("KLEND_READER_INJECTION_REFUSED")), err.problems.join(" | "));
      assert.equal(keyReads, 0, "refused before the key loader");
    }
    // and resolveSolExecution (the per-candidate plan) refuses a cfg that still carries one
    assert.equal(resolve({ cfg: { [name]: reader } }).reason, "KLEND_READER_INJECTION_REFUSED");
  }
  // a codec that is not the four pure functions refuses construction too
  const bad = await X.createSolLiveRuntime({ env: armed, cfg, signerLockDir: dir(), haltPaths: [], klendLiquidationCodec: { evaluate: CODEC.evaluate, encode: CODEC.encode }, keyLoader: () => null, fetchImpl: async () => assert.fail("no network") }).then(() => null, (e) => e);
  assert.ok(bad.problems.some((p) => p.startsWith("KLEND_LIQ_CODEC_INVALID")), bad.problems.join(" | "));
  // matched control: the armed runtime over the fake network, codec only -> the liquidation slice is enabled on its own client
  const SEED = crypto.createHash("sha256").update("w69-klend-liq-exec-throwaway").digest();
  const net = createFakeSolanaNetwork({ jupiter: fakeJupiter(generous(row())) });
  net.setAccount(PAYER, { lamports: 5_000_000_000n });
  const rt = await X.createSolLiveRuntime({ env: { ...armed, APEX_SOL_PRIVATE_KEY: JSON.stringify([...SEED, ...SIGNER.publicKeyBytes]), SOL_JITO_JUPITER_API_URL: FAKE_JUPITER_BASE }, cfg, fetchImpl: net.fetch, signerLockDir: dir(), haltPaths: [], klendLiquidationCodec: CODEC });
  t.after(() => rt.release());
  assert.equal(rt.klendLiquidationReserve, DEBT);
  assert.ok(X.klendQuorumProvidersOf(rt.rpc, "control").length >= 2);
  // the runtime's own client cannot be widened after the fact: its provider list is frozen and read from the brand
  assert.throws(() => rt.rpc.providers.push({ provider: "evil.com", call: async () => null }), TypeError);
});

// ------------------------------------------------------------------------------------------ #850 round 4 (Codex at fdc8103e)

const U64_MAX = (1n << 64n) - 1n;
/** ALT bytes from the real Kamino header with an explicit `lastExtendedSlot` / `startIndex` / deactivation slot. */
function altAt({ addresses = null, lastExtendedSlot = null, startIndex = null, deactivate = null } = {}) {
  const b = altBytes({ addresses, deactivate });
  if (lastExtendedSlot !== null) b.writeBigUInt64LE(lastExtendedSlot, 12);
  if (startIndex !== null) b.writeUInt8(startIndex, 20);
  return { owner: LUT.owner, data: b };
}
/**
 * Independent reference (Agave `AddressLookupTable::get_active_addresses_len` at `current_slot`): an active or still
 * deactivating table (deactivation slot == current, or within the 512 recent slot hashes) resolves `len` entries once
 * `current_slot > last_extended_slot`, else only `last_extended_slot_start_index`; a deactivated table resolves none (null).
 */
function agaveActiveLen(bytes, slot) {
  const deact = bytes.readBigUInt64LE(4);
  const last = bytes.readBigUInt64LE(12);
  const start = bytes.readUInt8(20);
  const len = (bytes.length - 56) / 32;
  const active = deact === U64_MAX || deact === slot || (deact < slot && slot - deact <= 512n);
  if (!active) return null;
  const n = slot > last ? len : start;
  return n > len ? null : n; // Agave slices addresses[0..n] with a bounds check: a start index past the end is InvalidAccountData, nothing resolves
}
const rawEntry = (bytes, i) => base58Encode(bytes.subarray(56 + 32 * i, 88 + 32 * i));
/**
 * Decodes the wire message the builder's tables compile to and expands it through the REFERENCE rule at `slot`; returns each
 * instruction as program, ordered `pubkey:signer writable` (message-level privileges) and data. Throws on any index the
 * reference does not resolve at `slot`.
 */
function referenceExpand(wire, tableBytes, slot) {
  const d = S.decodeV0Message(wire);
  const at = (l, i) => {
    const bytes = tableBytes.get(l.accountKey);
    const n = bytes ? agaveActiveLen(bytes, slot) : null;
    if (n === null || i >= n) throw new Error(`index ${i} of ${l.accountKey.slice(0, 8)} does not resolve at slot ${slot} (active ${n})`);
    return rawEntry(bytes, i);
  };
  const w = d.addressTableLookups.flatMap((l) => l.writableIndexes.map((i) => at(l, i)));
  const r = d.addressTableLookups.flatMap((l) => l.readonlyIndexes.map((i) => at(l, i)));
  const keys = [...d.staticAccountKeys, ...w, ...r];
  const nS = d.staticAccountKeys.length;
  const { numRequiredSignatures: sig, numReadonlySignedAccounts: roS, numReadonlyUnsignedAccounts: roU } = d.header;
  const writable = (j) => (j < sig ? j < sig - roS : j < nS ? j < nS - roU : j < nS + w.length);
  return d.compiledInstructions.map((c) => ({ program: keys[c.programIdIndex], accounts: c.accountKeyIndexes.map((j) => `${keys[j]}:${j < sig ? 1 : 0}${writable(j) ? 1 : 0}`), data: Buffer.from(c.data).toString("hex") }));
}
/** The legacy plan as the runtime sees it: every instruction's accounts with the union of their metas (payer: signer + writable). */
function legacyExpand(ixs) {
  const priv = new Map([[PAYER, { s: true, w: true }]]);
  for (const ix of ixs) for (const k of ix.keys) {
    const p = priv.get(k.pubkey) ?? { s: false, w: false };
    priv.set(k.pubkey, { s: p.s || k.isSigner, w: p.w || k.isWritable });
  }
  return ixs.map((ix) => ({ program: ix.programId, accounts: ix.keys.map((k) => `${k.pubkey}:${priv.get(k.pubkey).s ? 1 : 0}${priv.get(k.pubkey).w ? 1 : 0}`), data: Buffer.from(ix.data).toString("hex") }));
}
/** Two distinct providers answering every read at `slot` (plan bytes at that slot) with `tables`. */
const rpcAtSlot = (slot, tables) => liveRpc(
  chainProvider("https://rpc.alpha-provider.com/", { accounts: planAccounts({ at: slot }), tables, slot, index: 0 }),
  chainProvider("https://rpc.beta-provider.net/", { accounts: planAccounts({ at: slot }), tables, slot, index: 1 }));
const buildAt = (slot, tables, alts) => build(resolve({ alts, rpc: rpcAtSlot(slot, tables) }));
const JUP_ROUTE = [pubkeyFor("w69-pool"), pubkeyFor("w69-jup-event-authority")];

test("#850 R4 (Codex fixture): a Jupiter table extended IN the agreed slot (start index 0) refuses KLEND_ALT_WARMING_UP; the next slot builds (fails on fdc8103e)", async () => {
  const tables = new Map([[X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, kaminoAlt()], [JUP_ALT, altAt({ addresses: JUP_ROUTE, lastExtendedSlot: SLOT, startIndex: 0 })]]);
  // the reference resolves none of the Jupiter entries at SLOT and both one slot later
  assert.equal(agaveActiveLen(tables.get(JUP_ALT).data, SLOT), 0);
  assert.equal(agaveActiveLen(tables.get(JUP_ALT).data, SLOT + 1n), 2);
  await assert.rejects(buildAt(SLOT, tables, [JUP_ALT]), (e) => e.code === "KLEND_ALT_WARMING_UP" && /retry on a later slot/.test(e.message));
  // the executor's table read carries the agreed slot and exposes only the active prefix
  const read = await X.fetchLookupTables(rpcAtSlot(SLOT, tables), [X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, JUP_ALT], { quorum: {} });
  assert.deepEqual(read.map((t) => [t.key, t.slot, t.addresses.length, t.warmingUp.length]), [[X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, SLOT, 254, 0], [JUP_ALT, SLOT, 0, 2]]);
  // the same table bytes agreed one slot later: every entry is active, the build is the round-3 golden and resolves at that slot
  const built = await buildAt(SLOT + 1n, tables, [JUP_ALT]);
  assert.ok(built.minContextSlot >= SLOT + 1n, "never simulated below the slot the entries were judged at");
  const wire = S.serializeV0Message(S.compileV0Message({ payer: PAYER, instructions: built.instructions, recentBlockhash: "11111111111111111111111111111111", addressLookupTables: built.addressLookupTables }));
  assert.equal(built.liquidation.txBytes, wire.length + 65);
  const bytes = new Map([...tables].map(([k, v]) => [k, v.data]));
  assert.deepEqual(referenceExpand(wire, bytes, SLOT + 1n), legacyExpand(built.instructions));
  assert.throws(() => referenceExpand(wire, bytes, SLOT), /does not resolve at slot/, "the same message would NOT resolve at the extension slot");
  // a partially warmed table: the entries the message needs are below the start index -> builds at the extension slot itself
  const partial = new Map([...tables, [JUP_ALT, altAt({ addresses: [...JUP_ROUTE, pubkeyFor("w69-late-entry")], lastExtendedSlot: SLOT, startIndex: 2 })]]);
  const early = await buildAt(SLOT, partial, [JUP_ALT]);
  assert.deepEqual(early.addressLookupTables.find((t) => t.key === JUP_ALT).addresses, JUP_ROUTE, "only the active prefix is handed to the signer");
  // and a Kamino table whose newest entries are still warming refuses while the message needs them
  const kWarm = new Map([[X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, altAt({ lastExtendedSlot: SLOT, startIndex: 0 })], [JUP_ALT, jupAlt]]);
  await assert.rejects(buildAt(SLOT, kWarm, [JUP_ALT]), (e) => e.code === "KLEND_ALT_WARMING_UP");
  // a table claiming an extension after the read slot serves nothing at that slot
  const ahead = new Map([...tables, [JUP_ALT, altAt({ addresses: JUP_ROUTE, lastExtendedSlot: SLOT + 5n, startIndex: 0 })]]);
  await assert.rejects(buildAt(SLOT, ahead, [JUP_ALT]), (e) => e.code === "KLEND_ALT_WARMING_UP");
});

test("#850 R4: ONE slot rule — altTableAddressesAtSlot (the executor's and toAltTables') serves a prefix the reference resolves (property, 4000 cases)", async () => {
  const { altTableAddressesAtSlot, createAltLookupResolver, decodeAddressLookupTableAccount } = await import("../../alt_shredstream_adapter.mjs");
  assert.equal(typeof altTableAddressesAtSlot, "function");
  // the cached resolver's zero-RTT read applies the same rule: extension slot -> the start-index prefix, the next slot -> all
  const warm = altAt({ addresses: JUP_ROUTE, lastExtendedSlot: SLOT, startIndex: 1 });
  const resolver = createAltLookupResolver({ rpc: { getMultipleAccounts: async () => ({ context: { slot: Number(SLOT) }, value: [{ owner: LUT.owner, data: [warm.data.toString("base64"), "base64"] }] }) }, env: { SOL_JITO_LIVE_ARMED: "0" } });
  await resolver.resolve([JUP_ALT], { headSlot: SLOT });
  assert.deepEqual(resolver.toAltTables([JUP_ALT], { headSlot: SLOT, targetSlot: SLOT })[JUP_ALT], JUP_ROUTE.slice(0, 1));
  assert.deepEqual(resolver.toAltTables([JUP_ALT], { headSlot: SLOT + 1n, targetSlot: SLOT + 1n })[JUP_ALT], JUP_ROUTE);
  const rnd = prng(0x850_0004);
  const pool = Array.from({ length: 40 }, (_, i) => pubkeyFor(`w69-r4-pool-${i}`));
  for (let n = 0; n < 4000; n++) {
    const len = rnd(41);
    const addresses = Array.from({ length: len }, () => pool[rnd(pool.length)]);
    const slot = SLOT + BigInt(rnd(4000)) - 2000n;
    const last = slot + BigInt(rnd(7)) - 4n;
    const start = rnd(len + 3);
    const deactivate = rnd(5) === 0 ? slot - BigInt(rnd(1200)) + 4n : null;
    const t = altAt({ addresses, lastExtendedSlot: last, startIndex: start, deactivate });
    const at = altTableAddressesAtSlot(decodeAddressLookupTableAccount(t.data, { owner: t.owner }), slot);
    const ref = agaveActiveLen(t.data, slot);
    assert.deepEqual(at.addresses, addresses.slice(0, at.addresses.length), "always a prefix: index into the prefix == index into the table");
    assert.equal(at.warmingUp, len - at.addresses.length);
    const malformed = last === slot && start > len; // in the extension slot, a start index past the end of the table (round 5)
    if (at.usable) {
      assert.ok(deactivate === null && last <= slot && !malformed, `case ${n}`);
      assert.ok(ref !== null && at.addresses.length <= ref, `case ${n}: served ${at.addresses.length} > reference ${ref}`);
    } else {
      assert.equal(at.addresses.length, 0);
      assert.equal(at.reason, deactivate !== null ? "ALT_DEACTIVATED" : last > slot ? "ALT_EXTENDED_AFTER_SLOT" : "ALT_DATA_INVALID", `case ${n}`);
      if (at.reason === "ALT_DATA_INVALID") assert.ok(malformed && ref === null, `case ${n}: refused as malformed exactly where the reference resolves nothing`);
    }
    // never more conservative than needed on a settled, active table
    if (deactivate === null && last < slot) assert.equal(at.addresses.length, len);
  }
});

test("#850 R5 (Codex fixture): a table whose start index is past its own end is malformed: nothing is served and no transaction is built (fails on 47396576)", async () => {
  const { altTableAddressesAtSlot, decodeAddressLookupTableAccount } = await import("../../alt_shredstream_adapter.mjs");
  // 2 addresses, start index 3, extended in the agreed slot: Agave refuses the table (InvalidAccountData); round 4 clamped it
  const bad = altAt({ addresses: JUP_ROUTE, lastExtendedSlot: SLOT, startIndex: 3 });
  assert.equal(agaveActiveLen(bad.data, SLOT), null, "the reference resolves nothing in the extension slot");
  const at = altTableAddressesAtSlot(decodeAddressLookupTableAccount(bad.data, { owner: bad.owner }), SLOT);
  assert.deepEqual([at.usable, at.reason, at.addresses.length], [false, "ALT_DATA_INVALID", 0], "refused, never clamped to the 2 addresses it has");
  const tables = new Map([[X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, kaminoAlt()], [JUP_ALT, bad]]);
  let built = null;
  let err = null;
  try { built = await buildAt(SLOT, tables, [JUP_ALT]); } catch (e) { err = e; }
  assert.equal(built, null, "no transaction from a malformed table");
  assert.ok(typeof err?.code === "string" && err.code.length > 0, `a coded refusal (${err?.code}: ${err?.message})`);
  // the boundary is still served: start index == length (every address predates the extension)
  const edge = altAt({ addresses: JUP_ROUTE, lastExtendedSlot: SLOT, startIndex: 2 });
  assert.equal(altTableAddressesAtSlot(decodeAddressLookupTableAccount(edge.data, { owner: edge.owner }), SLOT).addresses.length, 2);
  // once the extension slot has passed, Agave no longer reads the start index: the same bytes resolve all entries, and the
  // message built then expands through the reference to the legacy accounts
  assert.equal(agaveActiveLen(bad.data, SLOT + 1n), 2);
  const later = await buildAt(SLOT + 1n, tables, [JUP_ALT]);
  const wire = S.serializeV0Message(S.compileV0Message({ payer: PAYER, instructions: later.instructions, recentBlockhash: "11111111111111111111111111111111", addressLookupTables: later.addressLookupTables }));
  assert.deepEqual(referenceExpand(wire, new Map([...tables].map(([k, v]) => [k, v.data])), SLOT + 1n), legacyExpand(later.instructions));
});

test("#850 R4 property: random tables x random agreed slots -> every emitted index resolves under the reference at that slot and expands to the legacy accounts and privileges (fails on fdc8103e)", async () => {
  const rnd = prng(0x850_4444);
  const ixs = (await build(resolve())).instructions;
  const needed = [...new Set(ixs.flatMap((ix) => ix.keys.map((k) => k.pubkey)))];
  const filler = Array.from({ length: 24 }, (_, i) => pubkeyFor(`w69-r4-filler-${i}`));
  const tallies = { built: 0, warming: 0, tooLarge: 0, deactivated: 0 };
  for (let n = 0; n < 120; n++) {
    const slot = SLOT + BigInt(rnd(2)); // the fixture's oracle is fresh one slot past the capture, not two
    const near = () => slot + BigInt(rnd(5)) - 3n; // slot - 3 .. slot + 1
    const kamino = rnd(10) === 0
      ? altAt({ addresses: [MARKET], lastExtendedSlot: slot - 10n }) // a published table lacking the reserves: over the limit
      : rnd(3) === 0
      ? altAt({ lastExtendedSlot: near(), startIndex: rnd(255), deactivate: rnd(10) === 0 ? slot - BigInt(rnd(600)) : null })
      : kaminoAlt();
    const tables = new Map([[X.KAMINO_MAIN_MARKET_LOOKUP_TABLE, kamino]]);
    const alts = [];
    for (let j = 0; j < rnd(3); j++) {
      const key = pubkeyFor(`w69-r4-jup-${n}-${j}`);
      const len = rnd(14);
      const addresses = Array.from({ length: len }, () => (rnd(3) === 0 ? filler[rnd(filler.length)] : rnd(2) ? JUP_ROUTE[rnd(2)] : needed[rnd(needed.length)]));
      tables.set(key, altAt({ addresses, lastExtendedSlot: near(), startIndex: rnd(len + 2), deactivate: rnd(12) === 0 ? slot - BigInt(rnd(600)) : null }));
      alts.push(key);
    }
    const bytes = new Map([...tables].map(([k, v]) => [k, v.data]));
    let built;
    try {
      built = await buildAt(slot, tables, alts);
    } catch (e) {
      assert.ok(["KLEND_ALT_WARMING_UP", "KLEND_LIQ_TX_TOO_LARGE", "ALT_DEACTIVATED", "ALT_DATA_INVALID"].includes(e.code), `case ${n}: ${e.code} ${e.message}`);
      if (e.code === "ALT_DATA_INVALID") {
        // round 5: only a table extended IN the agreed slot whose start index is past its own end (the reference resolves nothing)
        assert.ok([...bytes.values()].some((b) => b.readBigUInt64LE(12) === slot && b.readUInt8(20) > (b.length - 56) / 32), `case ${n}: malformed refusal without a malformed table`);
        tallies.malformed = (tallies.malformed ?? 0) + 1;
      } else if (e.code === "ALT_DEACTIVATED") {
        assert.ok([...bytes.values()].some((b) => b.readBigUInt64LE(4) !== U64_MAX), `case ${n}`);
        tallies.deactivated++;
      } else if (e.code === "KLEND_ALT_WARMING_UP") {
        assert.ok([...bytes.values()].some((b) => b.readBigUInt64LE(12) >= slot), `case ${n}: warming refusal with every table settled`);
        tallies.warming++;
      } else tallies.tooLarge++;
      continue;
    }
    tallies.built++;
    const wire = S.serializeV0Message(S.compileV0Message({ payer: PAYER, instructions: built.instructions, recentBlockhash: "11111111111111111111111111111111", addressLookupTables: built.addressLookupTables }));
    assert.ok(wire.length + 65 <= S.SOLANA_MAX_TX_BYTES, `case ${n}`);
    assert.equal(built.liquidation.txBytes, wire.length + 65, `case ${n}`);
    // every lookup index resolves under the reference at the agreed slot, and the expansion IS the legacy plan
    assert.deepEqual(referenceExpand(wire, bytes, slot), legacyExpand(built.instructions), `case ${n}`);
    // the message never changes between this slot and any later one: the entries it uses are settled for good
    assert.deepEqual(referenceExpand(wire, bytes, slot + 600n), legacyExpand(built.instructions), `case ${n}`);
  }
  assert.ok(tallies.built >= 20 && tallies.warming >= 10 && tallies.tooLarge >= 1 && tallies.deactivated >= 1, JSON.stringify(tallies));
});

test("#850 R4: the non-quorum table read carries its context slot too (missing -> ALT_FETCH_SLOT_MISSING)", async () => {
  const at = (slot, table) => ({ getMultipleAccounts: async () => ({ ...(slot === null ? {} : { context: { slot } }), value: [{ owner: LUT.owner, data: [table.data.toString("base64"), "base64"] }] }) });
  const t = altAt({ addresses: JUP_ROUTE, lastExtendedSlot: SLOT, startIndex: 1 });
  await assert.rejects(X.fetchLookupTables(at(null, t), [JUP_ALT]), (e) => e.code === "ALT_FETCH_SLOT_MISSING");
  assert.deepEqual((await X.fetchLookupTables(at(Number(SLOT), t), [JUP_ALT]))[0].addresses, JUP_ROUTE.slice(0, 1));
  assert.deepEqual((await X.fetchLookupTables(at(Number(SLOT) + 1, t), [JUP_ALT]))[0].addresses, JUP_ROUTE);
});

test("#850 R4 (Codex finding 2): a reply's extra id / i / slot never overrides the computed provider identity (fails on fdc8103e)", () => {
  const acct = { owner: "o", data: Buffer.from([1]) };
  const at = (provider, extra = {}) => ({ provider, slot: SLOT, accounts: [acct], ...extra });
  const v = (replies) => Q.validateQuorumAccountReplies(replies);
  assert.equal(v([at("alpha.com"), at("ALPHA.COM", { id: "beta.net" })]).code, "RPC_QUORUM_UNMET");
  assert.equal(v([at("alpha.com", { id: "x.org" }), at("ALPHA.COM", { id: "beta.net", i: 7 })]).code, "RPC_QUORUM_UNMET");
  assert.equal(K.validateKlendAccountReplies([at("alpha.com"), at(" Alpha.Com ", { id: "beta.net" })]).code, "RPC_QUORUM_UNMET");
  const ok = v([at("alpha.com", { id: "evil.io", i: 9 }), at("beta.net")]);
  assert.deepEqual([ok.ok, ok.providers, ok.used], [true, ["alpha.com", "beta.net"], [0, 1]]);
});
