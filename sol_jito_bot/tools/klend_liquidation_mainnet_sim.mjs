#!/usr/bin/env node
/**
 * APEX W69 (Lane B) — opt-in, READ-ONLY mainnet proof for the verified Kamino liquidation encoder. Never signs or sends:
 * methods are getGenesisHash / getAccountInfo / getMultipleAccounts / getProgramAccounts (index only) / simulateTransaction.
 *
 *   node sol_jito_bot/tools/klend_liquidation_mainnet_sim.mjs [--rpc URL1,URL2] [--obligation ADDR] [--out FILE]
 *
 * 1. Both providers report mainnet genesis and the same executable upgradeable KLend program account.
 * 2. A real Main Market obligation (SOL debt, 1 deposit, no referrer) is read with its reserves, market and Clock on both
 *    providers at a common context; every byte must agree (Clock excepted).
 * 3. `[3 x ATA create-idempotent for the simulated liquidator, ...verified encoder]` is simulated on both providers
 *    (sigVerify false, replaceRecentBlockhash true). Pass = both fail AT the liquidate instruction with Custom(6016)
 *    ObligationHealthy: every account constraint, both refresh_reserve oracles, refresh_obligation and the staleness checks
 *    passed. The simulated fee payer / liquidator is the obligation's own owner wallet (a funded System account; a
 *    self-liquidation reaches the same health check); with sigVerify false nothing is signed. The evidence file stores
 *    neither address (obligation as a sha256 only).
 * 4. `--with-flash` (execution slice): the same leg inside a KLend WSOL flash loan from the SOL reserve being repaid,
 *    `[ATAs, flash_borrow, ...encoder, flash_repay]` (the executor's order): Custom(6016) at the liquidate ix proves the flash
 *    borrow (which marks the reserve stale) followed by refresh_reserve passes klend's staleness checks.
 * 5. `--full-v0` (W69 lookup tables): the WHOLE executor transaction (`composeKlendLiquidationInstructions`: CU, ATAs, flash
 *    borrow, encoder, a real Jupiter route collateral -> WSOL for the simulated payer [`--jupiter URL`], flash repay, Jito tip),
 *    compiled v0 with Kamino's published Main Market table + the route's Jupiter tables, all read byte-equal on both providers
 *    (the feed quorum), size-checked by `assertKlendLiquidationTxFits`. Pass = fits 1,232 bytes and still 6016 at liquidate.
 * 6. NULL-sentinel proof (Codex round 2): klend treats both the zero key and NULL_PUBKEY ("nu11111...") as a DISABLED oracle
 *    slot (state/token_info.rs:234-236,271-277,309-311) and requires `None` there (:145-182). No Main Market reserve uses
 *    the sentinel, so up to 25 KLend reserves (any market) whose slots hold it are tried: `[refresh_reserve]` from the
 *    encoder (program-id placeholder) must succeed (err null) on both providers, and the control that passes the sentinel
 *    itself as the account must fail with 6054 / 6055 / 6056 on both.
 *
 * The liquidate plan is encoded with `simulationOnlyAllowUnverifiedFarms` (read-only simulation; the executor never passes it).
 */
import crypto from "node:crypto";
import fs from "node:fs";

import { KLEND_NULL_PUBKEY, decodeKlendLendingMarket, decodeKlendObligation, decodeKlendReserve, evaluateKlendObligation, klendRefreshReserveIx } from "../kamino_liquidation_feed.mjs";
import { KLEND_LIQUIDATION_ENCODER_PROVENANCE, encodeVerifiedKlendLiquidation, klendSimulationVerdict, verifyKlendProgramAccount } from "../klend_liquidation_encoder.mjs";
import { KAMINO_MAIN_MARKET } from "../lending_liq_scanner.mjs";
import { SYSVAR_CLOCK_ADDRESS, decodeClock } from "../live_pool_snapshot_writer.mjs";
import { READ_ONLY_SOL_RPC_METHODS } from "../sol_rpc_safety.mjs";
import { createLiveSolanaRpcClient } from "../jito_bundle_broadcaster.mjs";
import { DEFAULT_LIQUIDATION_COMPUTE_UNIT_LIMIT, KAMINO_MAIN_MARKET_LOOKUP_TABLE, assertKlendLiquidationTxFits, composeKlendLiquidationInstructions, createAtaIdempotentIx, createJupiterSwapClient, fetchLookupTables } from "../sol_live_executor.mjs";
import { ANCHOR_DISCRIMINATORS, JITO_TIP_ACCOUNTS, KLEND_PROGRAM_ID, SPL_TOKEN_PROGRAM_ID, WSOL_MINT, base58Encode, decodePubkey, findProgramAddress, getAssociatedTokenAddress, kaminoFlashBorrowIx, kaminoFlashRepayIx, compileV0Message, encodeShortVec, serializeV0Message } from "../sol_live_tx_signer.mjs";

const MAINNET_GENESIS = "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d";
const SOL_RESERVE = "d4A2prbA2whesmvHaL88BH6Ewn5N4bTSU2Ze8P6Bc4Q";
const ZERO_PK = "11111111111111111111111111111111";
const ALLOWED = new Set([...READ_ONLY_SOL_RPC_METHODS, "getProgramAccounts"]);
const arg = (k, d) => {
  const i = process.argv.indexOf(k);
  return i > 0 ? process.argv[i + 1] : d;
};
const urls = String(arg("--rpc", "https://api.mainnet-beta.solana.com,https://solana-rpc.publicnode.com")).split(",").map((s) => s.trim()).filter(Boolean);
if (urls.length < 2 || urls.some((u) => !u.startsWith("https://"))) throw new Error("need >= 2 https RPC URLs");
const host = (u) => new URL(u).host;

async function rpc(url, method, params) {
  if (!ALLOWED.has(method)) throw new Error(`method ${method} not allow-listed`);
  const res = await fetch(url, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }), signal: AbortSignal.timeout(60_000) });
  const j = await res.json();
  if (j.error) throw new Error(`${host(url)} ${method}: ${j.error.code} ${String(j.error.message).slice(0, 120)}`);
  return j.result;
}
const acc = (v) => (v ? { owner: v.owner, executable: v.executable, data: Buffer.from(v.data[0], "base64") } : null);
const all = (method, params) => Promise.all(urls.map((u) => rpc(u, method, params)));

const genesis = await all("getGenesisHash", []);
if (genesis.some((g) => g !== MAINNET_GENESIS)) throw new Error(`not mainnet: ${genesis}`);
const progs = await all("getAccountInfo", [KLEND_PROGRAM_ID, { encoding: "base64", commitment: "confirmed" }]);
const program = progs.map((p) => verifyKlendProgramAccount(acc(p.value)));
if (new Set(program.map((p) => p.programDataAddress)).size !== 1) throw new Error("providers disagree on the program account");
const pd = await all("getAccountInfo", [program[0].programDataAddress, { encoding: "base64", commitment: "confirmed", dataSlice: { offset: 0, length: 45 } }]);
const pdHead = pd.map((p) => acc(p.value).data);
if (pdHead.some((b) => !b.equals(pdHead[0])) || pdHead[0].readUInt32LE(0) !== 3) throw new Error("programdata header mismatch");

let candidates = arg("--obligation", null) ? [arg("--obligation")] : null;
if (!candidates) {
  const idx = await rpc(urls[0], "getProgramAccounts", [KLEND_PROGRAM_ID, { encoding: "base64", commitment: "confirmed", dataSlice: { offset: 0, length: 0 },
    filters: [{ dataSize: 3344 }, { memcmp: { offset: 32, bytes: KAMINO_MAIN_MARKET } }, { memcmp: { offset: 1208, bytes: SOL_RESERVE } }] }]);
  candidates = idx.map((v) => v.pubkey).sort().slice(0, 100);
}
const suitable = [];
for (let i = 0; i < candidates.length; i += 100) {
  const got = await rpc(urls[0], "getMultipleAccounts", [candidates.slice(i, i + 100), { encoding: "base64", commitment: "confirmed" }]);
  got.value.forEach((v, j) => {
    if (!v) return;
    const ob = decodeKlendObligation(acc(v));
    if (ob.referrer === ZERO_PK && ob.elevationGroup === 0 && ob.deposits.length === 1 && ob.borrows.length === 1 && ob.borrows[0].reserve === SOL_RESERVE && ob.deposits[0].reserve !== SOL_RESERVE) suitable.push({ address: candidates[i + j], owner: ob.owner });
  });
}
const owners = suitable.length ? (await rpc(urls[0], "getMultipleAccounts", [suitable.slice(0, 50).map((s) => s.owner), { encoding: "base64", commitment: "confirmed" }])).value : [];
const pick = suitable.slice(0, 50).find((s, i) => owners[i]?.owner === ZERO_PK && owners[i].lamports >= 20_000_000 && owners[i].data[0] === "");
if (!pick) throw new Error("no suitable obligation with a funded System-owned owner");
const chosen = pick.address;

const ob0 = decodeKlendObligation(acc((await rpc(urls[0], "getMultipleAccounts", [[chosen], { encoding: "base64", commitment: "confirmed" }])).value[0]));
const reserveKeys = [ob0.deposits[0].reserve, SOL_RESERVE];
const keys = [chosen, KAMINO_MAIN_MARKET, SYSVAR_CLOCK_ADDRESS, ...reserveKeys];
const reads = await all("getMultipleAccounts", [keys, { encoding: "base64", commitment: "confirmed" }]);
const views = reads.map((r) => ({ slot: r.context.slot, accounts: r.value.map(acc) }));
for (const v of views.slice(1)) v.accounts.forEach((a, i) => { if (i !== 2 && !a.data.equals(views[0].accounts[i].data)) throw new Error(`PROVIDER_DISAGREEMENT on ${i === 0 ? "obligation" : keys[i]} (slots ${views[0].slot}/${v.slot}); rerun`); });
const [obAcc, mkAcc, clkAcc, ...resAccs] = views[0].accounts;
const obligation = decodeKlendObligation(obAcc);
const market = decodeKlendLendingMarket(mkAcc);
const clock = decodeClock(clkAcc);
const reserves = new Map(reserveKeys.map((k, i) => [k, decodeKlendReserve(resAccs[i])]));
const slot = BigInt(views[0].slot);
// Informational: the off-chain evaluator fails closed on a cached price whose status bits / age are not liquidation-grade
// (the simulated transaction refreshes every reserve on chain first, so the simulation still runs).
let health;
try {
  health = evaluateKlendObligation({ address: chosen, obligation, reserves, market, clockUnixTs: clock.unixTimestamp, obligationSlot: slot, reserveSlot: slot });
} catch (err) {
  health = { liquidatable: null, reason: `OFFCHAIN_REFUSED:${err.code ?? "ERROR"}`, unhealthy: 0n, bfDebt: 0n };
}

const liquidator = obligation.owner;
const [debt, coll] = [reserves.get(SOL_RESERVE), reserves.get(ob0.deposits[0].reserve)];
const enc = encodeVerifiedKlendLiquidation({ market, simulationOnlyAllowUnverifiedFarms: true, liquidator, obligationAddress: chosen, obligation, reserves, repayReserve: SOL_RESERVE, withdrawReserve: ob0.deposits[0].reserve, liquidityAmount: 1_000n, minReceivedLiquidityAmount: 0n });
const setup = [createAtaIdempotentIx({ payer: liquidator, mint: debt.mint, tokenProgram: debt.tokenProgram }), createAtaIdempotentIx({ payer: liquidator, mint: coll.collateralMint, tokenProgram: SPL_TOKEN_PROGRAM_ID }), createAtaIdempotentIx({ payer: liquidator, mint: coll.mint, tokenProgram: coll.tokenProgram })];
const fullV0 = process.argv.includes("--full-v0");
const withFlash = fullV0 || process.argv.includes("--with-flash");
const flash = { lendingMarketAuthority: findProgramAddress(["lma", decodePubkey(KAMINO_MAIN_MARKET)], KLEND_PROGRAM_ID).address, lendingMarket: KAMINO_MAIN_MARKET, reserve: SOL_RESERVE,
  reserveLiquidityMint: WSOL_MINT, reserveLiquiditySupply: debt.supplyVault, reserveLiquidityFeeReceiver: debt.feeVault, userLiquidity: getAssociatedTokenAddress({ owner: liquidator, mint: WSOL_MINT }),
  userTransferAuthority: liquidator, liquidityAmount: 1_000n };
let instructions = withFlash
  ? [...setup, kaminoFlashBorrowIx(flash), ...enc.instructions, kaminoFlashRepayIx({ ...flash, borrowInstructionIndex: setup.length })]
  : [...setup, ...enc.instructions];
let liquidateIndex = setup.length + (withFlash ? 1 : 0) + enc.liquidateIndex;
let tables = [];
let v0 = null;
if (fullV0) {
  const jup = createJupiterSwapClient({ baseUrl: arg("--jupiter", "https://lite-api.jup.ag/swap/v1"), timeoutMs: 20_000 });
  const quote = await jup.quote({ inputMint: coll.mint, outputMint: WSOL_MINT, amount: 10n ** coll.mintDecimals, slippageBps: 30n, maxAccounts: 20 });
  const swap = await jup.swapInstructions({ quote, userPublicKey: liquidator, wrapAndUnwrapSol: false, useSharedAccounts: false });
  instructions = composeKlendLiquidationInstructions({ payer: liquidator, computeUnitLimit: DEFAULT_LIQUIDATION_COMPUTE_UNIT_LIMIT, computeUnitPriceMicroLamports: 0n, klend: flash,
    borrowLamports: 1_000n, collateral: coll, liquidationInstructions: enc.instructions, swap, tip: { account: JITO_TIP_ACCOUNTS[0], lamports: 1_000n } });
  liquidateIndex = instructions.findIndex((ix) => ix.programId === KLEND_PROGRAM_ID && Buffer.from(ix.data).subarray(0, 8).equals(ANCHOR_DISCRIMINATORS.klendLiquidateV2));
  // #850 round 3: the executor's own quorum table read over a live client built from these URLs (read-only methods only)
  const live = createLiveSolanaRpcClient({ rpcUrls: urls, timeoutMs: 30_000 });
  tables = await fetchLookupTables(live, [KAMINO_MAIN_MARKET_LOOKUP_TABLE, ...swap.addressLookupTableAddresses], { quorum: {} });
  v0 = { route: quote.quoteResponse.routePlan.map((l) => l.swapInfo.label), withoutTablesBytes: 65 + serializeV0Message(compileV0Message({ payer: liquidator, instructions, recentBlockhash: ZERO_PK })).length,
    ...assertKlendLiquidationTxFits({ payer: liquidator, instructions, addressLookupTables: tables }), maxTxBytes: 1232 };
}
const compiled = compileV0Message({ payer: liquidator, instructions, recentBlockhash: ZERO_PK, addressLookupTables: tables });
const message = serializeV0Message(compiled);
const tx = Buffer.concat([encodeShortVec(1), Buffer.alloc(64), message]);
const sims = await all("simulateTransaction", [tx.toString("base64"), { encoding: "base64", sigVerify: false, replaceRecentBlockhash: true, commitment: "confirmed" }]);
const results = sims.map((s, i) => ({ provider: host(urls[i]), contextSlot: s.context.slot, err: s.value.err, unitsConsumed: s.value.unitsConsumed ?? null,
  verdict: klendSimulationVerdict(s.value, liquidateIndex), healthLog: (s.value.logs ?? []).find((l) => l.includes("Obligation is healthy")) ?? null }));
const healthyPass = results.every((r) => r.verdict.atLiquidate === true && r.verdict.code === 6016 && r.healthLog) && (!v0 || tx.length <= 1232);

// 6. NULL-sentinel oracle slot proof.
const simulate = async (ixs) => {
  const msg = serializeV0Message(compileV0Message({ payer: liquidator, instructions: ixs, recentBlockhash: ZERO_PK }));
  const raw = Buffer.concat([encodeShortVec(1), Buffer.alloc(64), msg]).toString("base64");
  return all("simulateTransaction", [raw, { encoding: "base64", sigVerify: false, replaceRecentBlockhash: true, commitment: "confirmed" }]);
};
const SLOT_OFF = { scope: 0, switchboardPrice: 48, switchboardTwap: 80, pyth: 112 };
const idxNull = await rpc(urls[0], "getProgramAccounts", [KLEND_PROGRAM_ID, { encoding: "base64", commitment: "confirmed", dataSlice: { offset: 5112, length: 144 }, filters: [{ dataSize: 8624 }] }]);
const nullCands = idxNull.filter((v) => { const b = Buffer.from(v.account.data[0], "base64"); return Object.values(SLOT_OFF).some((o) => base58Encode(b.subarray(o, o + 32)) === KLEND_NULL_PUBKEY); }).map((v) => v.pubkey).sort();
let nullProof = { pass: false, candidatesWithSentinel: nullCands.length, tried: 0 };
for (const addr of nullCands.slice(0, 25)) {
  nullProof.tried++;
  const accs = await all("getMultipleAccounts", [[addr], { encoding: "base64", commitment: "confirmed" }]);
  const decodedR = accs.map((a) => decodeKlendReserve(acc(a.value[0])));
  const r = decodedR[0];
  const nullSlots = Object.entries(r.oracles).filter(([, v]) => v === KLEND_NULL_PUBKEY).map(([k]) => k);
  let fixedIx;
  try {
    fixedIx = klendRefreshReserveIx(addr, r);
  } catch {
    continue; // not refreshable by klend's own rules (e.g. no enabled oracle) -> the encoder refuses it; try the next
  }
  const fixedSims = await simulate([fixedIx]);
  if (!fixedSims.every((x) => x.value.err === null)) continue; // e.g. the reserve's own oracle price is too old right now
  // control: the c2930e66 encoder passed the sentinel itself as the account
  const ctrlIx = { ...fixedIx, keys: fixedIx.keys.map((k, i) => (i >= 2 && i <= 5 ? { ...k, pubkey: [r.oracles.pyth, r.oracles.switchboardPrice, r.oracles.switchboardTwap, r.oracles.scope][i - 2] === KLEND_NULL_PUBKEY ? KLEND_NULL_PUBKEY : k.pubkey } : k)) };
  const ctrlSims = await simulate([ctrlIx]);
  const ctrl = ctrlSims.map((x) => klendSimulationVerdict(x.value, null));
  nullProof = {
    pass: ctrl.every((v) => [6054, 6055, 6056].includes(v.code)),
    candidatesWithSentinel: nullCands.length, tried: nullProof.tried, reserve: addr, lendingMarket: r.lendingMarket, nullSlots,
    enabledSlots: Object.entries(r.oracles).filter(([, v]) => v !== KLEND_NULL_PUBKEY && v !== ZERO_PK).map(([k]) => k),
    encodedOracleMetas: fixedIx.keys.slice(2, 6).map((k) => (k.pubkey === KLEND_PROGRAM_ID ? "KLEND_PROGRAM_ID(None)" : k.pubkey)),
    fixed: fixedSims.map((x, i) => ({ provider: host(urls[i]), contextSlot: x.context.slot, err: x.value.err, unitsConsumed: x.value.unitsConsumed ?? null })),
    control: ctrlSims.map((x, i) => ({ provider: host(urls[i]), contextSlot: x.context.slot, err: x.value.err, verdict: ctrl[i] })),
  };
  break;
}
const pass = healthyPass && nullProof.pass;

const evidence = {
  schema: "apex.sol_jito.klend_liquidation_mainnet_sim.v1",
  capturedAt: new Date().toISOString(),
  pass,
  healthyPass,
  encoder: { klendCommit: KLEND_LIQUIDATION_ENCODER_PROVENANCE.klendCommit, idlSha256: KLEND_LIQUIDATION_ENCODER_PROVENANCE.idl.sha256 },
  providers: urls.map(host),
  program: { programId: KLEND_PROGRAM_ID, executable: true, programDataAddress: program[0].programDataAddress, programDataLastDeploySlot: pdHead[0].readBigUInt64LE(4).toString() },
  read: { slots: views.map((v) => v.slot), clockUnixTs: clock.unixTimestamp.toString(), obligationAddressSha256: crypto.createHash("sha256").update(chosen).digest("hex"),
    repayReserve: SOL_RESERVE, withdrawReserve: ob0.deposits[0].reserve, collateralFarm: coll.farmCollateral !== ZERO_PK, debtFarm: debt.farmDebt !== ZERO_PK,
    oracles: Object.fromEntries([...reserves].map(([k, r]) => [k, Object.entries(r.oracles).filter(([, v]) => v !== ZERO_PK).map(([n]) => n)])), liquidatable: health.liquidatable, reason: health.reason ?? null,
    bfDebtToUnhealthyBp: health.unhealthy > 0n ? ((health.bfDebt * 10_000n) / health.unhealthy).toString() : null },
  tx: { withFlash, fullV0, ...(v0 ? { v0, lookupTables: compiled.addressTableLookups.map((l) => ({ key: l.accountKey, writable: l.writableIndexes.length, readonly: l.readonlyIndexes.length })) } : {}), instructions: instructions.length, liquidateIndex, bytes: tx.length, messageSha256: crypto.createHash("sha256").update(message).digest("hex"), liquidator: "obligation owner (sigVerify false, address not recorded)" },
  results,
  farmPath: { verified: false, reason: "the V2 handler returns 6016 from process_impl before refresh_farms (handler_liquidate_obligation_and_redeem_reserve_collateral.rs:54-75); farm metas checked offline only; the executor refuses farmed reserves (FARM_PATH_UNVERIFIED)" },
  nullSentinelProof: nullProof,
};
const out = arg("--out", null);
if (out) fs.writeFileSync(out, `${JSON.stringify(evidence, null, 1)}\n`);
console.log(JSON.stringify(evidence, null, 1));
process.exitCode = pass ? 0 : 1;
