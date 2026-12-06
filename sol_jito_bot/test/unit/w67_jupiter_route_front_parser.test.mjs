// W67 follow-up to R-219 (#676 review P2-1 / P2-2): the Jupiter v6 `route` args are parsed from the FRONT (Anchor's
// order) and must end exactly at the data's end, and every swap in the flash window must be a decodable exact-in swap
// whose total WSOL input stays within the flash borrow. Offline only: no network, no keys beyond a throwaway seed.

import assert from "node:assert/strict";
import crypto from "node:crypto";
import test from "node:test";

import * as S from "../../sol_live_tx_signer.mjs";
import * as Q from "../../quote_parity_and_canary.mjs";
import { pubkeyFor } from "../helpers/fake_solana_network.mjs";

const SIGNER = S.solanaSignerFromSeed(crypto.createHash("sha256").update("w67-jupiter-front-parser-throwaway-seed").digest());
const PAYER = SIGNER.publicKey;
const WSOL_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: S.WSOL_MINT });
const JITOSOL = "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn";
const LST_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: JITOSOL });
const POOL = pubkeyFor("w67-jup-front-pool");
const SOL = 1_000_000_000n;
const BORROW = 200n * SOL;
const TIP = 25_000n;
const NEED = BORROW + TIP + 5_000n + 50_000n;
const KLEND = {
  lendingMarket: "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF",
  lendingMarketAuthority: pubkeyFor("klend-lma"),
  reserve: pubkeyFor("klend-wsol-reserve"),
  reserveLiquidityMint: S.WSOL_MINT,
  reserveLiquiditySupply: pubkeyFor("klend-wsol-supply"),
  reserveLiquidityFeeReceiver: pubkeyFor("klend-wsol-fee"),
  userLiquidity: WSOL_ATA,
};

const u32 = (n) => {
  const b = Buffer.alloc(4);
  b.writeUInt32LE(n);
  return b;
};
const tail = ({ inAmount, quotedOut, slip = 0, fee = 0 }) => {
  const t = Buffer.alloc(19);
  t.writeBigUInt64LE(inAmount, 0);
  t.writeBigUInt64LE(quotedOut, 8);
  t.writeUInt16LE(slip, 16);
  t[18] = fee;
  return t;
};
/** One RoutePlanStep: swap tag + its payload, then percent | input_index | output_index. */
const step = (tagAndPayload) => Buffer.from([...tagAndPayload, 100, 0, 1]);
const plan = (steps) => Buffer.concat([u32(steps.length), ...steps.map(step)]);
const ro = (pubkey) => ({ pubkey, isSigner: false, isWritable: false });
const rw = (pubkey) => ({ pubkey, isSigner: false, isWritable: true });

function jupRoute({ steps = [[17, 1]], inAmount = 210n * SOL, quotedOut = NEED, slip = 0, fee = 0, after = Buffer.alloc(0), source = LST_ATA, dest = WSOL_ATA, destMint = S.WSOL_MINT } = {}) {
  const data = Buffer.concat([S.anchorDiscriminator("route"), plan(steps), tail({ inAmount, quotedOut, slip, fee }), after]);
  const keys = [ro(S.SPL_TOKEN_PROGRAM_ID), { pubkey: PAYER, isSigner: true, isWritable: false }, rw(source), rw(dest), ro(S.JUPITER_V6_PROGRAM_ID), ro(destMint),
    ro(S.JUPITER_V6_PROGRAM_ID), ro(pubkeyFor("w67-jup-event-authority")), ro(S.JUPITER_V6_PROGRAM_ID), rw(POOL)];
  return { programId: S.JUPITER_V6_PROGRAM_ID, keys, data };
}

function jupShared({ steps = [[17, 0]], inAmount = BORROW, quotedOut = 211n * SOL, slip = 30, source = WSOL_ATA, sourceMint = S.WSOL_MINT, dest = LST_ATA } = {}) {
  const data = Buffer.concat([S.anchorDiscriminator("shared_accounts_route"), Buffer.from([3]), plan(steps), tail({ inAmount, quotedOut, slip })]);
  const keys = [ro(S.SPL_TOKEN_PROGRAM_ID), ro(pubkeyFor("w67-jup-program-authority")), { pubkey: PAYER, isSigner: true, isWritable: false }, rw(source),
    rw(pubkeyFor("w67-jup-prog-src")), rw(pubkeyFor("w67-jup-prog-dst")), rw(dest), ro(sourceMint), ro(JITOSOL), ro(S.JUPITER_V6_PROGRAM_ID),
    ro(S.JUPITER_V6_PROGRAM_ID), ro(pubkeyFor("w67-jup-event-authority")), ro(S.JUPITER_V6_PROGRAM_ID), rw(POOL)];
  return { programId: S.JUPITER_V6_PROGRAM_ID, keys, data };
}

/** Orca Whirlpool `swap`: amount | other_amount_threshold | sqrt_price_limit | amount_specified_is_input | a_to_b. */
function orca({ amount, threshold, exactIn = 1, aToB = 1, a = WSOL_ATA, b = LST_ATA }) {
  const args = Buffer.alloc(34);
  args.writeBigUInt64LE(amount, 0);
  args.writeBigUInt64LE(threshold, 8);
  args[32] = exactIn;
  args[33] = aToB;
  const k = [S.SPL_TOKEN_PROGRAM_ID, PAYER, POOL, a, pubkeyFor("va"), b, pubkeyFor("vb")];
  return { programId: S.ORCA_WHIRLPOOL_PROGRAM_ID, keys: k.map((pubkey, i) => ({ pubkey, isSigner: i === 1, isWritable: i >= 2 })), data: Buffer.concat([S.anchorDiscriminator("swap"), args]) };
}

const arb = (middle) => S.composeFlashArbInstructions({ payer: PAYER, computeUnitLimit: 600_000n, flashProvider: "klend", borrowLamports: BORROW, klend: KLEND,
  middleInstructions: middle, tip: { account: S.JITO_TIP_ACCOUNTS[0], lamports: TIP } });
const floor = (middle) => {
  try {
    return S.assertFlashArbProfitFloor(arb(middle), { payer: PAYER, requiredOutLamports: NEED });
  } catch (err) {
    return { refused: err.code, message: err.message };
  }
};
const leg1 = () => orca({ amount: BORROW, threshold: 210n * SOL }); // WSOL (a) -> LST (b), exact in = borrow, minOut funds leg 2

test("P2-1: a fake tail appended after the real `route` tail is refused (Anchor reads the first, real tail)", () => {
  // Real tail: quoted_out 1, slippage 10,000 (on-chain minimum 0). Fake tail after it claims the full floor.
  const spoof = jupRoute({ quotedOut: 1n, slip: 10_000, after: tail({ inAmount: 210n * SOL, quotedOut: NEED }) });
  const v = floor([leg1(), spoof]);
  assert.equal(v.refused, "PROFIT_FLOOR_UNVERIFIABLE", JSON.stringify(v, (_, x) => (typeof x === "bigint" ? x.toString() : x)));
  assert.match(v.message, /TRAILING/);
  // A single stray byte after a genuine tail is refused too.
  assert.equal(floor([leg1(), jupRoute({ after: Buffer.from([0]) })]).refused, "PROFIT_FLOOR_UNVERIFIABLE");
});

test("P2-1: a genuine `route` still passes with the same minimum-out (floor(quoted * (10,000 - slip) / 10,000))", () => {
  const ok = floor([leg1(), jupRoute({ quotedOut: NEED })]);
  assert.equal(ok.minOutLamports, NEED);
  assert.equal(ok.index, 4, "the final swap is the instruction after leg 1");
  const quotedOut = (NEED * 10_000n) / 9_970n + 1n;
  const slipped = floor([leg1(), jupRoute({ quotedOut, slip: 30 })]);
  assert.equal(slipped.minOutLamports, (quotedOut * 9_970n) / 10_000n);
  assert.ok(slipped.minOutLamports >= NEED);
  assert.equal(floor([leg1(), jupRoute({ quotedOut: NEED - 1n })]).refused, "PROFIT_FLOOR_NOT_MET");
  // Multi-step plans over the allow-listed variants parse from the front as well.
  const multi = floor([leg1(), jupRoute({ steps: [[17, 0], [26], [38], [47, 1, 0], [7], [46], [40], [28, 1]] })]);
  assert.equal(multi.minOutLamports, NEED);
});

test("P2-1: unknown swap variants, invalid bool / option bytes and truncated plans refuse (never sized by guess)", () => {
  for (const steps of [[[9]], [[17, 2]], [[47, 1, 1]], [[28, 2]], [[255]]]) {
    assert.equal(floor([leg1(), jupRoute({ steps })]).refused, "PROFIT_FLOOR_UNVERIFIABLE", JSON.stringify(steps));
  }
  const truncated = jupRoute();
  truncated.data = truncated.data.subarray(0, truncated.data.length - 1);
  assert.equal(floor([leg1(), truncated]).refused, "PROFIT_FLOOR_UNVERIFIABLE");
  const noSteps = jupRoute({ steps: [] });
  assert.equal(floor([leg1(), noSteps]).refused, "PROFIT_FLOOR_UNVERIFIABLE");
  assert.equal(floor([leg1(), jupRoute({ fee: 1 })]).refused, "PROFIT_FLOOR_UNVERIFIABLE", "platform fee");
});

test("P2-2: an earlier exact-OUT leg in the flash window is refused (it may spend retained WSOL on chain)", () => {
  const exactOut = orca({ amount: 210n * SOL, threshold: BORROW + 1_000n * SOL, exactIn: 0 });
  const v = floor([exactOut, jupRoute()]);
  assert.equal(v.refused, "PROFIT_FLOOR_UNVERIFIABLE", JSON.stringify(v, (_, x) => (typeof x === "bigint" ? x.toString() : x)));
  // Undecodable earlier legs (another venue's raw instruction, a lending call) refuse too.
  const raydium = { programId: S.RAYDIUM_CLMM_PROGRAM_ID, keys: [rw(POOL), { pubkey: PAYER, isSigner: true, isWritable: false }], data: Buffer.alloc(41, 1) };
  assert.equal(floor([raydium, jupRoute()]).refused, "PROFIT_FLOOR_UNVERIFIABLE");
  const lending = { programId: S.SAVE_PROGRAM_ID, keys: [rw(POOL)], data: Buffer.from([1]) };
  assert.equal(floor([leg1(), lending, jupRoute()]).refused, "PROFIT_FLOOR_UNVERIFIABLE");
});

test("P2-2: the window's exact-in WSOL input may not exceed the borrow", () => {
  assert.equal(floor([orca({ amount: BORROW + 1n, threshold: 1n }), jupRoute()]).refused, "PROFIT_FLOOR_UNVERIFIABLE");
  assert.equal(floor([orca({ amount: BORROW / 2n, threshold: 1n }), orca({ amount: BORROW / 2n + 1n, threshold: 1n }), jupRoute()]).refused, "PROFIT_FLOOR_UNVERIFIABLE");
  assert.equal(floor([orca({ amount: BORROW / 2n, threshold: 105n * SOL }), orca({ amount: BORROW / 2n, threshold: 105n * SOL }), jupRoute()]).minOutLamports, NEED);
  // b -> a direction: the input is token account b.
  assert.equal(floor([orca({ amount: BORROW + 1n, threshold: 1n, aToB: 0, a: LST_ATA, b: WSOL_ATA }), jupRoute()]).refused, "PROFIT_FLOOR_UNVERIFIABLE");
  // Jupiter legs count their source too: `route` (account 2) and `shared_accounts_route` (account 3 / source mint 7).
  assert.equal(floor([jupRoute({ inAmount: BORROW + 1n, source: WSOL_ATA, dest: LST_ATA, destMint: JITOSOL, quotedOut: 1n }), jupRoute()]).refused, "PROFIT_FLOOR_UNVERIFIABLE");
  assert.equal(floor([jupShared({ quotedOut: 211n * SOL, slip: 30 }), jupRoute()]).minOutLamports, NEED);
  assert.equal(floor([jupShared({ inAmount: BORROW + 1n }), jupRoute()]).refused, "PROFIT_FLOOR_UNVERIFIABLE");
  assert.equal(floor([jupShared({ inAmount: BORROW + 1n, source: pubkeyFor("w67-other-wsol") }), jupRoute()]).refused, "PROFIT_FLOOR_UNVERIFIABLE", "WSOL source mint");
  // The final swap's own WSOL input counts (a circular WSOL -> WSOL route spending more than the borrow).
  assert.equal(floor([leg1(), jupRoute({ source: WSOL_ATA, inAmount: 1n })]).refused, "PROFIT_FLOOR_UNVERIFIABLE");
  assert.equal(floor([jupRoute({ source: WSOL_ATA, inAmount: BORROW })]).minOutLamports, NEED);
});

test("quote guard: `route` payloads are parsed from the front; a trailing fake tail is rejected", () => {
  const AMM = POOL;
  const quote = { inAmount: "1000", outAmount: "2000", routePlan: [{ swapInfo: { ammKey: AMM, label: "Whirlpool" } }] };
  const ix = (data) => ({ programId: Q.JUPITER_V6_PROGRAM_ID, accounts: [{ pubkey: PAYER }, { pubkey: AMM }], data: data.toString("base64") });
  const real = Buffer.concat([Q.JUPITER_ROUTE_DISCRIMINATORS.route, plan([[17, 1]]), tail({ inAmount: 1_000n, quotedOut: 2_000n, slip: 50 })]);
  assert.equal(Q.validateJupiterV6SwapInstruction(ix(real), quote, 50n).payloadGuard, "BYTE_EXACT");
  const spoof = Buffer.concat([Q.JUPITER_ROUTE_DISCRIMINATORS.route, plan([[17, 1]]), tail({ inAmount: 1_000n, quotedOut: 1n, slip: 10_000 }),
    tail({ inAmount: 1_000n, quotedOut: 2_000n, slip: 50 })]);
  assert.equal(Q.checkJupiterV6SwapInstruction(ix(spoof), quote, 50n).reason, "ROUTE_TRAILING_BYTES");
  assert.equal(Q.checkJupiterV6SwapInstruction(ix(Buffer.concat([real.subarray(0, 12), Buffer.from([9, 100, 0, 1]), real.subarray(-19)])), quote, 50n).reason, "ROUTE_VARIANT_UNSUPPORTED");
  const args = Q.decodeJupiterRouteArgs(real);
  assert.deepEqual([args.entrypoint, args.routePlanLength, args.inAmount, args.quotedOutAmount, args.slippageBps, args.platformFeeBps], ["route", 1, 1_000n, 2_000n, 50n, 0n]);
  assert.deepEqual(args.routePlan, [{ swap: "Whirlpool", percent: 100, inputIndex: 0, outputIndex: 1 }]);
  const shared = Q.decodeJupiterRouteArgs(jupShared().data);
  assert.equal(shared.entrypoint, "shared_accounts_route");
  assert.equal(shared.id, 3);
  assert.throws(() => Q.decodeJupiterRouteArgs(Buffer.concat([Q.JUPITER_ROUTE_DISCRIMINATORS.route_v2, real.subarray(8)])), (e) => e.reason === "ROUTE_ENTRYPOINT_UNSUPPORTED");
  assert.ok(Object.isFrozen(Q.JUPITER_SWAP_VARIANTS));
});

test("review P1-1 & P2: PumpSwapBuyV4 (193), PumpSwapSellV4 (194) and SanctumSV2 (135) decode strictly and refuse bad bytes", () => {
  const AMM = POOL;
  const quote = { inAmount: "1000", outAmount: "2000", routePlan: [{ swapInfo: { ammKey: AMM, label: "PumpSwap" } }] };
  const mkIx = (steps, extra = Buffer.alloc(0)) => ({
    programId: Q.JUPITER_V6_PROGRAM_ID,
    accounts: [{ pubkey: PAYER }, { pubkey: AMM }],
    data: Buffer.concat([Q.JUPITER_ROUTE_DISCRIMINATORS.route, plan(steps), tail({ inAmount: 1_000n, quotedOut: 2_000n, slip: 50 }), extra]).toString("base64"),
  });
  // Real PumpSwapBuyV4 (tag 193, 1 bool) and PumpSwapSellV4 (tag 194, 1 bool) pass BYTE_EXACT for meme entries & exits.
  assert.equal(Q.validateJupiterV6SwapInstruction(mkIx([[193, 0]]), quote, 50n).payloadGuard, "BYTE_EXACT");
  assert.equal(Q.validateJupiterV6SwapInstruction(mkIx([[194, 1]]), quote, 50n).payloadGuard, "BYTE_EXACT");
  // Real SanctumSV2 (tag 135, u8 + u8 + u32 + u32 = 10 fixed bytes) passes BYTE_EXACT for JitoSOL <-> WSOL unwinds.
  const sanctumPayload = [135, 2, 1, 5, 0, 0, 0, 0, 0, 0, 0];
  assert.equal(Q.validateJupiterV6SwapInstruction(mkIx([sanctumPayload]), quote, 50n).payloadGuard, "BYTE_EXACT");
  assert.equal(floor([leg1(), jupRoute({ steps: [sanctumPayload] })]).minOutLamports, NEED);

  // Invalid bool bytes (>1), truncated SanctumSV2, and trailing bytes are all refused fail-closed.
  assert.equal(Q.checkJupiterV6SwapInstruction(mkIx([[193, 2]]), quote, 50n).reason, "ROUTE_PLAN_UNVERIFIABLE");
  assert.equal(Q.checkJupiterV6SwapInstruction(mkIx([[194, 2]]), quote, 50n).reason, "ROUTE_PLAN_UNVERIFIABLE");
  assert.equal(Q.checkJupiterV6SwapInstruction(mkIx([[193, 0]], Buffer.from([0])), quote, 50n).reason, "ROUTE_TRAILING_BYTES");
  assert.equal(Q.checkJupiterV6SwapInstruction(mkIx([[135, 2, 1, 5, 0, 0, 0]]), quote, 50n).reason, "PAYLOAD_TOO_SHORT");
});

test("review P1-2: flash floor bounds EVERY leg source account by guaranteed earlier proceeds (blocks retained inventory & non-ATA WSOL)", () => {
  // GPT P1-2 probe: leg 1 guarantees only 1 raw unit of LST, while leg 2 tries to spend 210 SOL of LST from retained inventory -> REFUSED.
  const underfunded = floor([orca({ amount: BORROW, threshold: 1n }), jupRoute({ inAmount: 210n * SOL })]);
  assert.equal(underfunded.refused, "PROFIT_FLOOR_UNVERIFIABLE");
  assert.match(underfunded.message, /guaranteed available/);

  // Off-by-one underfunding (leg 1 guarantees 210 SOL - 1, leg 2 requests 210 SOL) -> REFUSED.
  assert.equal(floor([orca({ amount: BORROW, threshold: 210n * SOL - 1n }), jupRoute({ inAmount: 210n * SOL })]).refused, "PROFIT_FLOOR_UNVERIFIABLE");

  // Non-ATA WSOL source on plain Jupiter route or direct Whirlpool swap -> REFUSED (not funded by flash borrow).
  const otherWsol = pubkeyFor("w67-non-ata-wsol");
  assert.equal(floor([jupRoute({ source: otherWsol, inAmount: BORROW })]).refused, "PROFIT_FLOOR_UNVERIFIABLE");
  assert.equal(floor([orca({ amount: BORROW, threshold: 210n * SOL, a: otherWsol }), jupRoute()]).refused, "PROFIT_FLOOR_UNVERIFIABLE");

  // Shared leg whose slippage brings minOut below leg 2's inAmount -> REFUSED.
  assert.equal(floor([jupShared({ quotedOut: 210n * SOL, slip: 30 }), jupRoute({ inAmount: 210n * SOL })]).refused, "PROFIT_FLOOR_UNVERIFIABLE");
});
