// W68 PR #729 fix round 3 (Lane B): regression tests for the second cross-vendor review of the live 3-hop path.
// Hermetic: in-memory fake Solana mainnet + fake Jupiter v6 + fake Jito Block Engine + throwaway seeds (zero network).
//   F1 (P0)  the simulation guard accounts for every payer token account the transaction may create or write: only the
//            plan's declared ATAs may be created / funded, each one checked before and after (classic SPL program,
//            mint, owner, never frozen, no delegate / close authority, rent within its budget).
//   F2 (P1)  an ATA create is emitted only for an account proven absent at `confirmed`, its rent is then charged in
//            the floor, and an existing ATA with a delegate, a close authority, frozen state or a foreign program refuses.
//   F3 (P2)  every Jupiter routePlan step and every setup instruction stays inside the cycle's allow-listed mints and
//            the classic token program; a pool is used once per leg.

import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import * as P from "../../live_opportunity_producer.mjs";
import * as S from "../../sol_live_tx_signer.mjs";
import * as X from "../../sol_live_executor.mjs";
import { createLiveSolanaRpcClient } from "../../jito_bundle_broadcaster.mjs";
import { loadRunnerConfig } from "../../sol_jito_runner.mjs";
import {
  FAKE_FALLBACK_RPC_URL,
  FAKE_JUPITER_BASE,
  FAKE_RPC_URL,
  createFakeSolanaNetwork,
  lookupTableData,
  pubkeyFor,
  seedFor,
  tokenAccountData,
} from "../helpers/fake_solana_network.mjs";

const SOL = 1_000_000_000n;
const RENT = 2_039_280n; // rent-exempt minimum of a 165-byte token account: (128 + 165) * 3480 * 2
const HEAD = 440_000_200n;
const ONE_BP_SF = S.KLEND_FRACTION_ONE / 10_000n;
const MIN_PROFIT = 50_000n;
const GAS_FLOOR = 500_000_000n;
const BASE_FEE = 5_000n;
const ALT_PROGRAM = "AddressLookupTab1e1111111111111111111111111";

const JITOSOL = P.TRIANGULAR_TOKEN_MINTS.JitoSOL;
const MSOL = P.TRIANGULAR_TOKEN_MINTS.mSOL;
const BSOL = P.TRIANGULAR_TOKEN_MINTS.bSOL;
const WSOL = S.WSOL_MINT;

const SEED = seedFor("w68-3hop-round3-operator");
const SIGNER = S.solanaSignerFromSeed(SEED);
const PAYER = SIGNER.publicKey;
const ataOf = (mint, tokenProgram = S.SPL_TOKEN_PROGRAM_ID) => S.getAssociatedTokenAddress({ owner: PAYER, mint, tokenProgram });
const WSOL_ATA = ataOf(WSOL);
const JITO_ATA = ataOf(JITOSOL);
const MSOL_ATA = ataOf(MSOL);
const BSOL_ATA = ataOf(BSOL);

const ROGUE_MINT = pubkeyFor("r3-rogue-t22-mint");
const ROGUE_T22_ATA = ataOf(ROGUE_MINT, S.SPL_TOKEN_2022_PROGRAM_ID);
const JITO_T22_ATA = ataOf(JITOSOL, S.SPL_TOKEN_2022_PROGRAM_ID);
const EXTRA_1 = pubkeyFor("r3-extra-frozen-1");
const EXTRA_2 = pubkeyFor("r3-extra-frozen-2");
const ATTACKER = pubkeyFor("r3-attacker");

const K = {
  lma: pubkeyFor("r3-lma"),
  reserve: pubkeyFor("r3-reserve"),
  supply: pubkeyFor("r3-supply"),
  fee: pubkeyFor("r3-fee"),
  eventAuth: pubkeyFor("r3-event-auth"),
  alt: pubkeyFor("r3-alt"),
  pool1: pubkeyFor("r3-pool1"),
  pool2: pubkeyFor("r3-pool2"),
  pool3: pubkeyFor("r3-pool3"),
  poolX: pubkeyFor("r3-pool-x"),
  poolY: pubkeyFor("r3-pool-y"),
  vA: pubkeyFor("r3-va"),
  vB: pubkeyFor("r3-vb"),
};

const ALT_LIST = [
  S.SPL_TOKEN_PROGRAM_ID, S.SPL_TOKEN_2022_PROGRAM_ID, S.SYSVAR_INSTRUCTIONS_ID,
  WSOL, JITOSOL, MSOL, BSOL, ROGUE_MINT,
  WSOL_ATA, JITO_ATA, MSOL_ATA, BSOL_ATA, ROGUE_T22_ATA, JITO_T22_ATA, EXTRA_1, EXTRA_2,
  X.KAMINO_MAIN_MARKET, K.lma, K.reserve, K.supply, K.fee, K.eventAuth,
  K.pool1, K.pool2, K.pool3, K.poolX, K.poolY, K.vA, K.vB,
];

// ---------------------------------------------------------------------------- fixtures (chain-accurate byte layouts)

const mintAcct = (owner = S.SPL_TOKEN_PROGRAM_ID) => {
  const data = Buffer.alloc(82);
  data[44] = 9;
  data[45] = 1;
  return { lamports: 1_461_600n, owner, data };
};

/** SPL token account: delegate COption at 72, state at 108 (1 Initialized, 2 Frozen), close authority COption at 129. */
function tokenAcct(mint, amount, { owner = PAYER, program = S.SPL_TOKEN_PROGRAM_ID, state = 1, delegate = null, closeAuthority = null, lamports = null } = {}) {
  const data = tokenAccountData({ mint, owner, amount });
  data[108] = state;
  if (delegate) {
    data.writeUInt32LE(1, 72);
    Buffer.from(S.decodePubkey(delegate)).copy(data, 76);
  }
  if (closeAuthority) {
    data.writeUInt32LE(1, 129);
    Buffer.from(S.decodePubkey(closeAuthority)).copy(data, 133);
  }
  return { lamports: lamports ?? (mint === WSOL ? RENT + BigInt(amount) : RENT), owner: program, data };
}
const systemAcct = (lamports) => ({ lamports: BigInt(lamports), owner: S.SYSTEM_PROGRAM_ID, data: Buffer.alloc(0) });

function tmp(t, prefix) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function baseEnv() {
  return {
    SOL_JITO_LIVE_ARMED: "1",
    SOL_JITO_LIVE_TRIANGULAR: "1",
    APEX_SOL_PRIVATE_KEY: JSON.stringify([...SEED, ...SIGNER.publicKeyBytes]),
    SOL_RPC_PRIMARY_URL: FAKE_RPC_URL,
    SOL_RPC_FALLBACK_URL: FAKE_FALLBACK_RPC_URL,
    SOL_JITO_BLOCK_ENGINE_REGIONS: "frankfurt",
    SOL_JITO_JUPITER_API_URL: FAKE_JUPITER_BASE,
    SOL_JITO_KLEND_LENDING_MARKET: X.KAMINO_MAIN_MARKET,
    SOL_JITO_KLEND_LENDING_MARKET_AUTHORITY: K.lma,
    SOL_JITO_KLEND_WSOL_RESERVE: K.reserve,
    SOL_JITO_KLEND_WSOL_LIQUIDITY_SUPPLY: K.supply,
    SOL_JITO_KLEND_WSOL_FEE_RECEIVER: K.fee,
    SOL_JITO_KLEND_FLASH_FEE_BPS: "1",
    SOL_JITO_LIVE_SLIPPAGE_BPS: "8",
    SOL_JITO_MIN_SOL_BALANCE_LAMPORTS: GAS_FLOOR.toString(),
  };
}

const SYMBOL = { [JITOSOL]: "JitoSOL", [MSOL]: "mSOL", [BSOL]: "bSOL" };

/** A 3-hop candidate WSOL -> mintA -> mintB -> WSOL over pool1 / pool2 / pool3. */
function tri(id, { mintA = JITOSOL, mintB = MSOL, borrow = 20n * SOL, edge = 50_000_000n } = {}) {
  const a = SYMBOL[mintA];
  const b = SYMBOL[mintB];
  return {
    kind: P.TRIANGULAR_KIND,
    opportunityId: id,
    tokens: ["WSOL", a, b, "WSOL"],
    borrowLamports: borrow,
    borrowSolLamports: borrow,
    grossProfitBeforeTipLamports: edge - BASE_FEE,
    netProfitLamports: edge / 2n,
    currentSlot: HEAD,
    producer: { snapshotSlot: HEAD - 1n, exact: { borrowLamports: borrow } },
    route: [
      { hop: 1, tokenIn: "WSOL", tokenOut: a, inputMint: WSOL, outputMint: mintA, venue: "orca_whirlpool", pool: K.pool1, slot: HEAD - 1n },
      { hop: 2, tokenIn: a, tokenOut: b, inputMint: mintA, outputMint: mintB, venue: "orca_whirlpool", pool: K.pool2, slot: HEAD - 1n },
      { hop: 3, tokenIn: b, tokenOut: "WSOL", inputMint: mintB, outputMint: WSOL, venue: "raydium_clmm", pool: K.pool3, slot: HEAD - 1n },
    ],
  };
}

/**
 * Fake Jupiter v6 for one cycle: 1:1 intermediate legs, the WSOL leg returns borrow + flash fee + edge. Hooks:
 * `routePlan(q)` overrides a leg's steps, `extraAccounts(q)` appends swap accounts, `setup(q)` returns setup ixs.
 */
function makeJupiter({ borrow, edge, routePlan = null, extraAccounts = null, setup = null }) {
  const flashFee = (borrow + 9_999n) / 10_000n;
  return {
    quote(q) {
      const amt = BigInt(q.amount);
      const slip = BigInt(q.slippageBps);
      const isLast = q.outputMint === WSOL;
      const out = isLast ? borrow + flashFee + edge : amt;
      const ammKey = q.inputMint === WSOL ? K.pool1 : isLast ? K.pool3 : K.pool2;
      const steps = routePlan?.(q) ?? [{ swapInfo: { ammKey, label: "Whirlpool", inputMint: q.inputMint, outputMint: q.outputMint }, percent: 100 }];
      return {
        inputMint: q.inputMint,
        outputMint: q.outputMint,
        inAmount: String(amt),
        outAmount: String(out),
        swapMode: "ExactIn",
        platformFee: null,
        otherAmountThreshold: String((out * (10_000n - slip)) / 10_000n),
        slippageBps: Number(slip),
        routePlan: steps,
      };
    },
    swapInstructions(body) {
      const q = body.quoteResponse;
      const tail = Buffer.alloc(19);
      tail.writeBigUInt64LE(BigInt(q.inAmount), 0);
      tail.writeBigUInt64LE(BigInt(q.outAmount), 8);
      tail.writeUInt16LE(q.slippageBps, 16);
      const hdr = Buffer.alloc(4);
      hdr.writeUInt32LE(q.routePlan.length, 0);
      const steps = [];
      for (let i = 0; i < q.routePlan.length; i += 1) steps.push(17, 1, 100, i, i + 1);
      const data = Buffer.concat([S.anchorDiscriminator("route"), hdr, Buffer.from(steps), tail]).toString("base64");
      return {
        setupInstructions: setup?.(q) ?? [],
        swapInstruction: {
          programId: S.JUPITER_V6_PROGRAM_ID,
          accounts: [
            { pubkey: S.SPL_TOKEN_PROGRAM_ID, isSigner: false, isWritable: false },
            { pubkey: PAYER, isSigner: true, isWritable: false },
            { pubkey: ataOf(q.inputMint), isSigner: false, isWritable: true },
            { pubkey: ataOf(q.outputMint), isSigner: false, isWritable: true },
            { pubkey: S.JUPITER_V6_PROGRAM_ID, isSigner: false, isWritable: false },
            { pubkey: q.outputMint, isSigner: false, isWritable: false },
            { pubkey: S.JUPITER_V6_PROGRAM_ID, isSigner: false, isWritable: false },
            { pubkey: K.eventAuth, isSigner: false, isWritable: false },
            { pubkey: S.JUPITER_V6_PROGRAM_ID, isSigner: false, isWritable: false },
            ...q.routePlan.map((s) => ({ pubkey: s.swapInfo.ammKey, isSigner: false, isWritable: true })),
            { pubkey: K.vA, isSigner: false, isWritable: true },
            { pubkey: K.vB, isSigner: false, isWritable: true },
            ...(extraAccounts?.(q) ?? []).map((pubkey) => ({ pubkey, isSigner: false, isWritable: true })),
          ],
          data,
        },
        addressLookupTableAddresses: [K.alt],
      };
    },
  };
}

/** Reads the signed wire: ATA creates, tip, tx fee, the on-chain minimum out of the last swap. */
function decodeSent(wireBase64) {
  const tx = S.decodeV0Transaction(wireBase64);
  const ixs = tx.message.compiledInstructions;
  const keys = tx.message.staticAccountKeys;
  const cuLimit = BigInt(ixs[0].data.readUInt32LE(1));
  const cuPrice = ixs[1].data.readBigUInt64LE(1);
  const txFee = BASE_FEE + (cuLimit * cuPrice + 999_999n) / 1_000_000n;
  const last = ixs.filter((c) => keys[c.programIdIndex] === S.JUPITER_V6_PROGRAM_ID).at(-1).data;
  const quotedOut = last.readBigUInt64LE(last.length - 11);
  const slipBps = BigInt(last.readUInt16LE(last.length - 3));
  return {
    ataCreates: ixs.filter((c) => keys[c.programIdIndex] === S.ASSOCIATED_TOKEN_PROGRAM_ID).length,
    tip: ixs.at(-1).data.readBigUInt64LE(4),
    txFee,
    onchainMinOut: (quotedOut * (10_000n - slipBps)) / 10_000n,
  };
}

/**
 * Fake mainnet whose simulation settles the cycle: WSOL gains (last quoted out - borrow - flash fee), each of the
 * cycle's ATAs missing at the simulated slot is created (rent from the payer), payer pays tip + fee + that rent.
 * `mutate(post, ctx)` lets a test add what a hostile route does on top (returns extra lamports taken from the payer).
 */
function makeNet({ jupiter, borrow, cycleMints, mutate = null, tipAccounts }) {
  const flashFee = (borrow + 9_999n) / 10_000n;
  const net = createFakeSolanaNetwork({
    slot: HEAD,
    jupiter,
    tipAccounts,
    simulate: (ctx) => {
      const ixs = ctx.tx.message.compiledInstructions;
      const keys = ctx.tx.message.staticAccountKeys;
      const last = ixs.filter((c) => keys[c.programIdIndex] === S.JUPITER_V6_PROGRAM_ID).at(-1).data;
      const qOut = last.readBigUInt64LE(last.length - 11);
      const tip = ixs.at(-1).data.readBigUInt64LE(4);
      const post = new Map(ctx.pre);
      let rentPaid = 0n;
      for (const mint of [WSOL, ...cycleMints]) {
        const ata = ataOf(mint);
        if (!ctx.pre.has(ata)) continue;
        const pre = ctx.pre.get(ata);
        const preAmt = pre && pre.owner === S.SPL_TOKEN_PROGRAM_ID ? pre.data.readBigUInt64LE(64) : 0n;
        if (!pre || pre.owner === S.SYSTEM_PROGRAM_ID) rentPaid += RENT - (pre?.lamports ?? 0n);
        post.set(ata, tokenAcct(mint, mint === WSOL ? preAmt + qOut - borrow - flashFee : preAmt));
      }
      const extra = mutate ? mutate(post, ctx) ?? 0n : 0n;
      const p = ctx.pre.get(PAYER);
      post.set(PAYER, { ...p, lamports: p.lamports - tip - BASE_FEE - rentPaid - extra });
      return { post, unitsConsumed: 640_000 };
    },
  });
  net.setAccount(PAYER, { lamports: 10n * SOL });
  for (const m of [JITOSOL, MSOL, BSOL]) net.setAccount(m, mintAcct());
  net.setAccount(ROGUE_MINT, mintAcct(S.SPL_TOKEN_2022_PROGRAM_ID));
  net.setAccount(K.alt, { lamports: 1n, owner: ALT_PROGRAM, data: lookupTableData(ALT_LIST) });
  return net;
}

async function liveRuntime(t, net) {
  const rt = await X.createSolLiveRuntime({
    env: baseEnv(),
    cfg: loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp(t, "w68-r3-state-") }),
    fetchImpl: net.fetch,
    signerLockDir: tmp(t, "w68-r3-lock-"),
    haltPaths: [],
    klendFlashFeeReader: async () => ({ flashLoanFeeSf: ONE_BP_SF }),
  });
  t.after(() => rt.release());
  return rt;
}

const JITO_CFG = { currentSlot: HEAD, maxSlotLag: 10n, minProfitLamports: MIN_PROFIT, microLamportsPerCu: 0n };

/** One armed cycle of one candidate over a fresh runtime. */
async function runOne(t, { cand, jupiter, borrow = cand.borrowLamports, cycleMints = [JITOSOL, MSOL], atas = {}, confirmed = {}, mutate = null, payerLamports = null, tipAccounts }) {
  const net = makeNet({ jupiter, borrow, cycleMints, mutate, tipAccounts });
  for (const [k, v] of Object.entries(atas)) if (v) net.setAccount(k, v);
  for (const [k, v] of Object.entries(confirmed)) net.setConfirmedAccount(k, v);
  if (payerLamports !== null) net.setAccount(PAYER, { lamports: payerLamports });
  const rt = await liveRuntime(t, net);
  const cycle = await rt.runCycle({ candidates: [cand], jitoConfig: JITO_CFG });
  return { net, rt, row: cycle.results[0] };
}

const allExist = (mints = [JITOSOL, MSOL]) => Object.fromEntries([WSOL, ...mints].map((m) => [ataOf(m), tokenAcct(m, 0n)]));

function assertNothingSent(net, rt, label) {
  assert.equal(net.calls.sentBundles.length, 0, `${label}: nothing sent`);
  assert.equal(rt.journal.list().length, 0, `${label}: nothing journaled`);
}

// ---------------------------------------------------------------------------- direct guard harness

const DECLARED_EXISTING = [
  { address: WSOL_ATA, mint: WSOL, create: false, rentPayableLamports: 0n },
  { address: JITO_ATA, mint: JITOSOL, create: false, rentPayableLamports: 0n },
  { address: MSOL_ATA, mint: MSOL, create: false, rentPayableLamports: 0n },
];

function guardRun({ addresses, pre, post, payerTokenAccounts = DECLARED_EXISTING, tip = 10_000n, drop = 15_000n }) {
  const guard = X.flashArbNetBalanceGuard({ payer: PAYER, wsolAta: WSOL_ATA, minProfitLamports: MIN_PROFIT, enforcePayerSolDrop: true });
  return guard({
    addresses: [PAYER, ...addresses],
    pre: [systemAcct(10n * SOL), ...pre],
    post: [systemAcct(10n * SOL - drop), ...post],
    signed: { analysis: { priorityFeeLamports: 0n, tipLamports: tip } },
    plan: { instructions: [], ...(payerTokenAccounts ? { payerTokenAccounts } : {}) },
  });
}

const GAIN = 20_000_000n;
const healthyPre = () => [tokenAcct(WSOL, 0n), tokenAcct(JITOSOL, 0n), tokenAcct(MSOL, 0n)];
const healthyPost = () => [tokenAcct(WSOL, GAIN), tokenAcct(JITOSOL, 0n), tokenAcct(MSOL, 0n)];

// =============================================================================
// F1 (P0): the guard accounts for every payer token account the transaction can create or write
// =============================================================================

test("round3 F1 (guard, reviewer case): extra frozen Token-2022 accounts the route creates refuse; a 3-hop guard without a declared set refuses", () => {
  // Reviewer's direct call: all three ATAs exist, two extra frozen Token-2022 accounts are created with the payer's rent.
  const frozenT22 = () => tokenAcct(ROGUE_MINT, 0n, { program: S.SPL_TOKEN_2022_PROGRAM_ID, state: 2 });
  const reviewer = {
    addresses: [WSOL_ATA, JITO_ATA, MSOL_ATA, EXTRA_1, EXTRA_2],
    pre: [...healthyPre(), null, null],
    post: [...healthyPost(), frozenT22(), frozenT22()],
    drop: 15_000n + 2n * RENT,
  };
  const noDecl = guardRun({ ...reviewer, payerTokenAccounts: null });
  assert.equal(noDecl.ok, false);
  assert.equal(noDecl.reason, "PAYER_TOKEN_ACCOUNTS_UNDECLARED");
  const withDecl = guardRun(reviewer);
  assert.equal(withDecl.ok, false);
  assert.match(withDecl.reason, /^UNDECLARED_ACCOUNT_CREATED \(/);
  // Same extra accounts, not payer-owned: still refused (created by this transaction, not declared).
  const foreign = guardRun({ ...reviewer, post: [...healthyPost(), tokenAcct(ROGUE_MINT, 0n, { owner: ATTACKER }), tokenAcct(ROGUE_MINT, 0n, { owner: ATTACKER })] });
  assert.match(foreign.reason, /^UNDECLARED_ACCOUNT_CREATED \(/);

  // Control: the same transaction without the extra accounts passes.
  const control = guardRun({ addresses: [WSOL_ATA, JITO_ATA, MSOL_ATA], pre: healthyPre(), post: healthyPost() });
  assert.equal(control.ok, true, control.reason);
});

test("round3 F1 (guard): a declared account frozen, Token-2022, closed, delegated, closable, funded, missing or over its rent budget refuses; an undeclared payer token account gaining lamports refuses", () => {
  const addresses = [WSOL_ATA, JITO_ATA, MSOL_ATA];
  const withJitoPost = (snap) => guardRun({ addresses, pre: healthyPre(), post: [tokenAcct(WSOL, GAIN), snap, tokenAcct(MSOL, 0n)] });
  assert.match(withJitoPost(tokenAcct(JITOSOL, 0n, { state: 2 })).reason, /^DECLARED_TOKEN_ACCOUNT_FROZEN \(/);
  assert.match(withJitoPost(tokenAcct(JITOSOL, 0n, { program: S.SPL_TOKEN_2022_PROGRAM_ID })).reason, /^DECLARED_TOKEN_ACCOUNT_TOKEN_PROGRAM_UNEXPECTED \(/);
  assert.match(withJitoPost(null).reason, /^DECLARED_TOKEN_ACCOUNT_CLOSED \(/);
  assert.match(withJitoPost(tokenAcct(JITOSOL, 0n, { delegate: ATTACKER })).reason, /^DECLARED_TOKEN_ACCOUNT_DELEGATE_SET \(/);
  assert.match(withJitoPost(tokenAcct(JITOSOL, 0n, { closeAuthority: ATTACKER })).reason, /^DECLARED_TOKEN_ACCOUNT_CLOSE_AUTHORITY_SET \(/);
  assert.match(withJitoPost(tokenAcct(JITOSOL, 0n, { lamports: RENT + 1n })).reason, /^DECLARED_TOKEN_ACCOUNT_FUNDED \(/);
  assert.match(withJitoPost(tokenAcct(MSOL, 0n)).reason, /^DECLARED_TOKEN_ACCOUNT_MINT_MISMATCH \(/);
  assert.match(withJitoPost(tokenAcct(JITOSOL, 0n, { owner: ATTACKER })).reason, /^DECLARED_TOKEN_ACCOUNT_OWNER_MISMATCH \(/);
  // Frozen BEFORE the transaction refuses too.
  const frozenBefore = guardRun({ addresses, pre: [tokenAcct(WSOL, 0n), tokenAcct(JITOSOL, 0n, { state: 2 }), tokenAcct(MSOL, 0n)], post: healthyPost() });
  assert.match(frozenBefore.reason, /^DECLARED_TOKEN_ACCOUNT_FROZEN \(/);
  // Declared as existing (no create, no rent), but missing at the simulated slot.
  const missing = guardRun({ addresses, pre: [tokenAcct(WSOL, 0n), null, tokenAcct(MSOL, 0n)], post: healthyPost(), drop: 15_000n + RENT });
  assert.match(missing.reason, /^DECLARED_TOKEN_ACCOUNT_MISSING \(/);
  // Declared create with a rent budget below what the simulation debits.
  const tight = [DECLARED_EXISTING[0], { address: JITO_ATA, mint: JITOSOL, create: true, rentPayableLamports: RENT - 1n }, DECLARED_EXISTING[2]];
  const overBudget = guardRun({ addresses, pre: [tokenAcct(WSOL, 0n), null, tokenAcct(MSOL, 0n)], post: healthyPost(), payerTokenAccounts: tight, drop: 15_000n + RENT });
  assert.match(overBudget.reason, /^DECLARED_TOKEN_RENT_ABOVE_PLAN \(/);
  const budgeted = [DECLARED_EXISTING[0], { address: JITO_ATA, mint: JITOSOL, create: true, rentPayableLamports: RENT }, DECLARED_EXISTING[2]];
  const ok = guardRun({ addresses, pre: [tokenAcct(WSOL, 0n), null, tokenAcct(MSOL, 0n)], post: healthyPost(), payerTokenAccounts: budgeted, drop: 15_000n + RENT });
  assert.equal(ok.ok, true, ok.reason);
  // An existing, undeclared payer token account that gains lamports (rent parked in it) refuses.
  const parked = guardRun({
    addresses: [...addresses, BSOL_ATA],
    pre: [...healthyPre(), tokenAcct(BSOL, 0n)],
    post: [...healthyPost(), tokenAcct(BSOL, 0n, { lamports: RENT + RENT })],
    drop: 15_000n + RENT,
  });
  assert.match(parked.reason, /^UNDECLARED_PAYER_TOKEN_ACCOUNT_FUNDED \(/);
  // A declared set that is not the payer's classic ATAs is itself refused.
  assert.match(
    guardRun({ addresses, pre: healthyPre(), post: healthyPost(), payerTokenAccounts: [{ address: EXTRA_1, mint: WSOL, create: false }] }).reason,
    /^PAYER_TOKEN_ACCOUNTS_INVALID/,
  );
});

test("round3 F1 (armed, offline, reviewer case): a route that closes a declared ATA and parks rent in an undeclared frozen Token-2022 account is refused at the guard, every cycle", async (t) => {
  const borrow = 20n * SOL;
  for (const [i, extra] of [EXTRA_1, EXTRA_2].entries()) {
    const jupiter = makeJupiter({ borrow, edge: 50_000_000n, extraAccounts: (q) => (q.outputMint === WSOL ? [extra] : []) });
    const { net, rt, row } = await runOne(t, {
      cand: tri(`r3-f1-cycle-${i}`),
      jupiter,
      atas: { [WSOL_ATA]: tokenAcct(WSOL, 0n), [MSOL_ATA]: tokenAcct(MSOL, 0n) }, // JitoSOL ATA missing: created, then closed
      mutate: (post) => {
        post.set(JITO_ATA, null);
        post.set(extra, tokenAcct(ROGUE_MINT, 0n, { program: S.SPL_TOKEN_2022_PROGRAM_ID, state: 2 }));
        return 0n;
      },
    });
    assert.equal(row.status, "REFUSED", `cycle ${i}`);
    assert.equal(row.stage, "guard", `cycle ${i}`);
    assert.match(row.reason, /^(DECLARED_TOKEN_ACCOUNT_CLOSED|UNDECLARED_ACCOUNT_CREATED) \(/, `cycle ${i}`);
    assertNothingSent(net, rt, `cycle ${i}`);
    // The JitoSOL ATA stays closed in a variant where only the extra frozen account is created: refused as well.
    const only = await runOne(t, {
      cand: tri(`r3-f1-only-extra-${i}`),
      jupiter,
      atas: allExist(),
      mutate: (post) => {
        post.set(extra, tokenAcct(ROGUE_MINT, 0n, { program: S.SPL_TOKEN_2022_PROGRAM_ID, state: 2 }));
        return RENT;
      },
    });
    assert.equal(only.row.status, "REFUSED");
    assert.match(only.row.reason, /^UNDECLARED_ACCOUNT_CREATED \(/);
    assertNothingSent(only.net, only.rt, `only-extra ${i}`);
  }
});

// =============================================================================
// F2 (P1): creates only for accounts proven absent at `confirmed`, rent charged, existing ATAs fully checked
// =============================================================================

const planWith = (processedAtas, confirmedAtas = processedAtas) =>
  X.planTriangularPayerTokenAccounts({
    payer: PAYER,
    mintA: JITOSOL,
    mintB: MSOL,
    snapshots: [...processedAtas, mintAcct(), mintAcct()],
    confirmedSnapshots: confirmedAtas,
    contextSlot: HEAD,
  });

test("a warm payer ATA address is re-read and refuses when its token owner changes", async () => {
  const net = makeNet({ borrow: SOL, cycleMints: [JITOSOL, MSOL] });
  for (const [address, account] of Object.entries(allExist())) net.setAccount(address, account);
  net.setConfirmedAccount(JITO_ATA, tokenAcct(JITOSOL, 0n));
  const rpc = createLiveSolanaRpcClient({ rpcUrls: [FAKE_RPC_URL, FAKE_FALLBACK_RPC_URL], fetchImpl: net.fetch });
  const read = () => X.readTriangularPayerTokenState({ rpc, payer: PAYER, mintA: JITOSOL, mintB: MSOL, minContextSlot: HEAD });
  assert.equal((await read()).accounts[1].address, JITO_ATA);

  net.setAccount(JITO_ATA, tokenAcct(JITOSOL, 0n, { owner: ATTACKER }));
  await assert.rejects(read, { code: "PAYER_TOKEN_ACCOUNT_UNEXPECTED", message: /processed: OWNER_MISMATCH/ });
  assert.equal(net.calls.rpc.filter((call) => call.method === "getMultipleAccounts").length, 4);
});

test("round3 F2 (planner): an existing ATA with a close authority, a delegate, frozen state, Token-2022, a foreign owner or the wrong mint refuses", () => {
  for (const [label, bad] of [
    ["close authority", tokenAcct(JITOSOL, 0n, { closeAuthority: ATTACKER })],
    ["delegate", tokenAcct(JITOSOL, 0n, { delegate: ATTACKER })],
    ["frozen", tokenAcct(JITOSOL, 0n, { state: 2 })],
    ["Token-2022 program", tokenAcct(JITOSOL, 0n, { program: S.SPL_TOKEN_2022_PROGRAM_ID })],
    ["foreign owner", tokenAcct(JITOSOL, 0n, { owner: ATTACKER })],
    ["wrong mint", tokenAcct(MSOL, 0n)],
  ]) {
    const atas = [tokenAcct(WSOL, 0n), bad, tokenAcct(MSOL, 0n)];
    assert.throws(() => planWith(atas), (e) => e.code === "PAYER_TOKEN_ACCOUNT_UNEXPECTED", `${label} at both commitments`);
    // Bad only at processed (the account the bundle would reuse): still refused.
    assert.throws(() => planWith(atas, [tokenAcct(WSOL, 0n), tokenAcct(JITOSOL, 0n), tokenAcct(MSOL, 0n)]), (e) => e.code === "PAYER_TOKEN_ACCOUNT_UNEXPECTED", `${label} at processed`);
    // Bad at processed while absent at confirmed (would be reused on that fork): still refused.
    assert.throws(() => planWith(atas, [tokenAcct(WSOL, 0n), null, tokenAcct(MSOL, 0n)]), (e) => e.code === "PAYER_TOKEN_ACCOUNT_UNEXPECTED", `${label} processed-only`);
  }
  const ok = planWith([tokenAcct(WSOL, 0n), tokenAcct(JITOSOL, 0n), tokenAcct(MSOL, 0n)]);
  assert.equal(ok.rentPayableLamports, 0n);
  assert.deepEqual(ok.accounts.map((a) => a.create), [false, false, false]);
  // Present at confirmed, gone at processed: refused (no guessing).
  assert.throws(
    () => planWith([tokenAcct(WSOL, 0n), null, tokenAcct(MSOL, 0n)], [tokenAcct(WSOL, 0n), tokenAcct(JITOSOL, 0n), tokenAcct(MSOL, 0n)]),
    (e) => e.code === "PAYER_TOKEN_STATE_INCONSISTENT",
  );
  // The confirmed read is required.
  assert.throws(
    () => X.planTriangularPayerTokenAccounts({ payer: PAYER, mintA: JITOSOL, mintB: MSOL, snapshots: [null, null, null, mintAcct(), mintAcct()], contextSlot: HEAD }),
    (e) => e.code === "PAYER_TOKEN_STATE_INVALID",
  );
});

test("round3 F2 (planner, reviewer case): accounts present only at processed are created and charged; absent-at-confirmed is the only path to a create", () => {
  // WSOL and JitoSOL exist only on an unconfirmed processed fork; bSOL... (here mSOL) is missing everywhere.
  const plan = planWith([tokenAcct(WSOL, 0n), tokenAcct(JITOSOL, 0n), null], [null, null, null]);
  assert.deepEqual(plan.accounts.map((a) => [a.exists, a.create, a.rentPayableLamports]), [
    [false, true, RENT],
    [false, true, RENT],
    [false, true, RENT],
  ]);
  assert.equal(plan.rentPayableLamports, 3n * RENT);
  // Dust at confirmed lowers the charge by exactly that dust; the lower of the two reads is used.
  const dust = planWith([systemAcct(10n), tokenAcct(JITOSOL, 0n), tokenAcct(MSOL, 0n)], [systemAcct(7n), tokenAcct(JITOSOL, 0n), tokenAcct(MSOL, 0n)]);
  assert.deepEqual(dust.accounts.map((a) => a.rentPayableLamports), [RENT - 7n, 0n, 0n]);
});

test("round3 F2 (armed, offline): the signed transaction creates exactly the accounts absent at confirmed, and the floor carries each create's rent", async (t) => {
  const borrow = 20n * SOL;
  const cases = [
    ["all exist", allExist(), {}, 0],
    ["mSOL ATA missing", { [WSOL_ATA]: tokenAcct(WSOL, 0n), [JITO_ATA]: tokenAcct(JITOSOL, 0n) }, {}, 1],
    ["none exist", {}, {}, 3],
    // Reviewer's race: WSOL and JitoSOL exist only at processed (an unconfirmed fork), mSOL is missing.
    ["processed-only WSOL + JitoSOL", { [WSOL_ATA]: tokenAcct(WSOL, 0n), [JITO_ATA]: tokenAcct(JITOSOL, 0n) }, { [WSOL_ATA]: null, [JITO_ATA]: null }, 3],
  ];
  for (const [name, atas, confirmed, creates] of cases) {
    const { net, row } = await runOne(t, { cand: tri(`r3-f2-${creates}-${name.length}`), jupiter: makeJupiter({ borrow, edge: 50_000_000n }), atas, confirmed });
    assert.equal(row.status, "SENT", `${name}: ${row.reason}`);
    assert.equal(net.calls.sentBundles.length, 1, name);
    const sent = decodeSent(net.calls.sentBundles[0].txs[0]);
    assert.equal(sent.ataCreates, creates, `${name}: ATA creates signed`);
    const flashFee = (borrow + 9_999n) / 10_000n;
    const mustCover = borrow + flashFee + sent.tip + sent.txFee + BigInt(creates) * RENT + MIN_PROFIT;
    assert.ok(sent.onchainMinOut >= mustCover, `${name}: on-chain floor ${sent.onchainMinOut} covers rent of ${creates} creates (${mustCover})`);
    // Existence was read at `confirmed` (the creates) and the pinned `processed` read stayed.
    const reads = net.calls.rpc.filter((c) => c.method === "getMultipleAccounts" && c.params[0].includes(ataOf(MSOL)) && c.params[0].length <= 5);
    assert.ok(reads.some((c) => c.params[1].commitment === "confirmed" && c.params[1].minContextSlot === undefined), `${name}: confirmed existence read`);
    assert.ok(reads.some((c) => c.params[1].commitment === "processed" && c.params[1].minContextSlot === Number(HEAD - 1n)), `${name}: pinned processed read`);
  }
});

test("round3 F2 (armed, offline, reviewer case): a thin edge that cannot pay the rent of accounts absent at confirmed refuses before signing", async (t) => {
  const borrow = 10n * SOL;
  const thinEdge = 2_200_000n; // pays one create's rent + floor, not three
  const { net, rt, row } = await runOne(t, {
    cand: tri("r3-f2-thin", { mintA: JITOSOL, mintB: BSOL, borrow, edge: thinEdge }),
    jupiter: makeJupiter({ borrow, edge: thinEdge }),
    cycleMints: [JITOSOL, BSOL],
    atas: { [WSOL_ATA]: tokenAcct(WSOL, 0n), [JITO_ATA]: tokenAcct(JITOSOL, 0n) },
    confirmed: { [WSOL_ATA]: null, [JITO_ATA]: null },
    payerLamports: 503_500_000n,
  });
  assert.equal(row.status, "REFUSED", row.reason);
  assert.match(row.reason, /PROFIT_FLOOR_UNREACHABLE|GAS_BELOW_FLOOR/);
  assertNothingSent(net, rt, "thin edge");
  assert.equal(net.calls.rpc.filter((c) => c.method === "simulateTransaction").length, 0, "never signed or simulated");
});

// =============================================================================
// F3 (P2): mint allowlist on every routePlan step and every setup instruction; no intra-leg pool reuse
// =============================================================================

test("round3 F3 (armed, offline, reviewer case): a multi-step leg through a mint outside the allowlist, or an allowlisted mint outside the cycle, refuses before signing", async (t) => {
  const borrow = 20n * SOL;
  const viaRogue = (q) =>
    q.inputMint === WSOL
      ? [
          { swapInfo: { ammKey: K.poolX, label: "Whirlpool", inputMint: WSOL, outputMint: ROGUE_MINT }, percent: 100 },
          { swapInfo: { ammKey: K.poolY, label: "Whirlpool", inputMint: ROGUE_MINT, outputMint: q.outputMint }, percent: 100 },
        ]
      : null;
  const viaBsol = (q) =>
    q.inputMint === JITOSOL
      ? [
          { swapInfo: { ammKey: K.poolX, label: "Whirlpool", inputMint: JITOSOL, outputMint: BSOL }, percent: 100 },
          { swapInfo: { ammKey: K.poolY, label: "Whirlpool", inputMint: BSOL, outputMint: MSOL }, percent: 100 },
        ]
      : null;
  for (const [label, routePlan] of [["rogue Token-2022 mint", viaRogue], ["bSOL outside a JitoSOL/mSOL cycle", viaBsol]]) {
    const { net, rt, row } = await runOne(t, { cand: tri(`r3-f3-${label.length}`), jupiter: makeJupiter({ borrow, edge: 50_000_000n, routePlan }), atas: allExist() });
    assert.equal(row.status, "REFUSED", label);
    assert.match(row.reason, /TRIANGULAR_MINT_NOT_ALLOWLISTED/, label);
    assertNothingSent(net, rt, label);
  }
});

test("round3 F3 (armed, offline): a leg that reuses one pool inside its own routePlan refuses (SAME_POOL_SELF_LOOP)", async (t) => {
  const borrow = 20n * SOL;
  const selfLoop = (q) =>
    q.inputMint === WSOL
      ? [
          { swapInfo: { ammKey: K.poolX, label: "Whirlpool", inputMint: WSOL, outputMint: JITOSOL }, percent: 100 },
          { swapInfo: { ammKey: K.poolX, label: "Whirlpool", inputMint: JITOSOL, outputMint: WSOL }, percent: 100 },
          { swapInfo: { ammKey: K.poolY, label: "Whirlpool", inputMint: WSOL, outputMint: JITOSOL }, percent: 100 },
        ]
      : null;
  const { net, rt, row } = await runOne(t, { cand: tri("r3-f3-selfloop"), jupiter: makeJupiter({ borrow, edge: 50_000_000n, routePlan: selfLoop }), atas: allExist() });
  assert.equal(row.status, "REFUSED");
  assert.match(row.reason, /SAME_POOL_SELF_LOOP/, "poolX is used twice inside leg 1 and by no other leg: only the intra-leg rule can refuse");
  assertNothingSent(net, rt, "self loop");
});

test("round3 F3 (armed, offline): a setup instruction for a Token-2022 ATA or a rogue mint refuses; the payer's classic ATA create for a cycle mint is accepted and never doubles a create", async (t) => {
  const borrow = 20n * SOL;
  const json = (ix) => S.instructionToJson(ix);
  for (const [label, setup, code] of [
    ["Token-2022 ATA of a cycle mint", (q) => (q.inputMint === WSOL ? [json(X.createAtaIdempotentIx({ payer: PAYER, mint: JITOSOL, tokenProgram: S.SPL_TOKEN_2022_PROGRAM_ID }))] : []), /TOKEN_PROGRAM_UNEXPECTED/],
    ["rogue Token-2022 mint", (q) => (q.inputMint === WSOL ? [json(X.createAtaIdempotentIx({ payer: PAYER, mint: ROGUE_MINT, tokenProgram: S.SPL_TOKEN_2022_PROGRAM_ID }))] : []), /TRIANGULAR_MINT_NOT_ALLOWLISTED/],
    ["classic ATA of an allowlisted mint outside the cycle", (q) => (q.inputMint === WSOL ? [json(X.createAtaIdempotentIx({ payer: PAYER, mint: BSOL }))] : []), /TRIANGULAR_MINT_NOT_ALLOWLISTED/],
  ]) {
    const { net, rt, row } = await runOne(t, { cand: tri(`r3-f3-setup-${label.length}`), jupiter: makeJupiter({ borrow, edge: 50_000_000n, setup }), atas: allExist() });
    assert.equal(row.status, "REFUSED", label);
    assert.match(row.reason, code, label);
    assertNothingSent(net, rt, label);
  }
  // Jupiter asks to create the JitoSOL ATA (classic, payer-owned): accepted. It exists at confirmed, so nothing is created.
  const jitoCreate = (q) => (q.outputMint === JITOSOL ? [json(X.createAtaIdempotentIx({ payer: PAYER, mint: JITOSOL }))] : []);
  const exists = await runOne(t, { cand: tri("r3-f3-setup-ok-exists"), jupiter: makeJupiter({ borrow, edge: 50_000_000n, setup: jitoCreate }), atas: allExist() });
  assert.equal(exists.row.status, "SENT", exists.row.reason);
  assert.equal(decodeSent(exists.net.calls.sentBundles[0].txs[0]).ataCreates, 0);
  // Missing JitoSOL ATA: exactly one create (the plan's own), never two.
  const missing = await runOne(t, {
    cand: tri("r3-f3-setup-ok-missing"),
    jupiter: makeJupiter({ borrow, edge: 50_000_000n, setup: jitoCreate }),
    atas: { [WSOL_ATA]: tokenAcct(WSOL, 0n), [MSOL_ATA]: tokenAcct(MSOL, 0n) },
  });
  assert.equal(missing.row.status, "SENT", missing.row.reason);
  assert.equal(decodeSent(missing.net.calls.sentBundles[0].txs[0]).ataCreates, 1);
});

// =============================================================================
// Positive: a healthy 3-hop prepares, signs with the test key and submits exactly once
// =============================================================================

test("round3 healthy: a clean 3-hop prepares (confirmed + pinned processed reads), signs with the test key and submits exactly once", async (t) => {
  const borrow = 20n * SOL;
  const { net, rt, row } = await runOne(t, {
    cand: tri("r3-healthy"),
    jupiter: makeJupiter({ borrow, edge: 50_000_000n }),
    atas: allExist(),
    tipAccounts: [S.JITO_TIP_ACCOUNTS[0]],
  });
  assert.equal(row.status, "SENT", row.reason);
  assert.equal(net.calls.sentBundles.length, 1, "exactly one bundle");
  assert.equal(net.calls.sentBundles[0].txs.length, 1);
  const wire = net.calls.sentBundles[0].txs[0];
  assert.equal(crypto.createHash("sha256").update(Buffer.from(wire, "base64")).digest("hex"), "8065381564881a4f7b7e6278028453b4633bd9c13db357a20ff89621c0345cef");
  const verified = S.verifySignedV0Transaction(wire);
  assert.equal(verified.ok, true, verified.reason);
  assert.equal(verified.payer, PAYER, "signed by the throwaway test key");
  assert.equal(verified.txSignature, row.txSignature);
  const journal = rt.journal.list();
  assert.equal(journal.length, 1);
  assert.equal(journal[0].meta.guard.netLamports !== undefined, true);
  assert.equal(net.calls.rpc.filter((c) => c.method === "simulateTransaction").length, 1, "simulated once");
});
