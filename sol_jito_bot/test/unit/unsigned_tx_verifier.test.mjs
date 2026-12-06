import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  DRIFT_DSOL_MINT,
  DRIFT_PROGRAM_ID,
  LiveArmViolationError,
  SOL_MAX_TX_COMPUTE_UNITS,
} from "../../sol_rpc_safety.mjs";
import { JITO_MAINNET_TIP_ACCOUNTS } from "../../jito_tip_engine.mjs";
import { VERIFIED_LENDING_PROTOCOLS } from "../../lending_liq_scanner.mjs";
import { SUPPORTED_LSTS, VERIFIED_CLMM_VENUES } from "../../lst_clmm_scanner.mjs";
import {
  ALLOWED_SWAP_PROGRAM_IDS,
  COMPUTE_BUDGET_PROGRAM_ID,
  DISCRIMINATORS,
  JUPITER_V6_PROGRAM_ID,
  KAMINO_MAIN_MARKET,
  PUMPSWAP_PROGRAM_ID,
  SOLANA_MAX_BASE64_TX_CHARS,
  SOLANA_MAX_TX_BYTES,
  SPL_TOKEN_PROGRAM_ID,
  SYSTEM_PROGRAM_ID,
  SYSVAR_INSTRUCTIONS_ID,
  UNSIGNED_VERIFIER_SCHEMA,
  WSOL_MINT,
  base58Decode,
  base58Encode,
  buildBalanceMeta,
  computeKaminoFlashFeeLamports,
  computeNetBalanceDelta,
  decodeV0Message,
  decodeV0Transaction,
  encodeShortVec,
  serializeUnsignedV0Transaction,
  serializeV0Message,
  verifyPreSimInvariants,
  verifyUnsignedAtomicBundle,
} from "../../unsigned_tx_verifier.mjs";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const MODULE_PATH = path.resolve(__dirname, "..", "..", "unsigned_tx_verifier.mjs");

// =============================================================================
// Deterministic fixtures
// =============================================================================

const K = (label) =>
  base58Encode(crypto.createHash("sha256").update(`apex-w27-pr4-fixture:${label}`).digest());

const KLEND = VERIFIED_LENDING_PROTOCOLS.klend.programId;
const MARGINFI = VERIFIED_LENDING_PROTOCOLS.marginfi.programId;
const ORCA = VERIFIED_CLMM_VENUES.orca_whirlpool.programId;
const RAYDIUM = VERIFIED_CLMM_VENUES.raydium_clmm.programId;
const JITOSOL_MINT = SUPPORTED_LSTS.JitoSOL.mint;

const PAYER = K("payer");
const WSOL_ATA = K("wsol-ata");
const LST_ATA = K("lst-ata");
const RESERVE = K("reserve");
const RESERVE_SRC = K("reserve-src");
const FEE_RCV = K("fee-rcv");
const POOL_A = K("pool-a");
const POOL_B = K("pool-b");
const MKT_AUTH = K("mkt-auth");
const ALT_KEY = K("alt");
const ALT_ADDRS = [0, 1, 2, 3, 4, 5].map((i) => K(`alt-${i}`));
const BLOCKHASH = K("blockhash");
const TIP_SEED = 3n;
const TIP = JITO_MAINNET_TIP_ACCOUNTS[Number(TIP_SEED)];

const BORROW = 5_000_000_000n;
const FLASH_FEE = computeKaminoFlashFeeLamports({
  amountLamports: BORROW,
  flashLoanFeeSf: (1n << 60n) / 10_000n, // 1 bp
});
const PRICE = 25_000n;
const CU = 400_000n;
const TIP_LAMPORTS = 25_000n;
const MIN_PROFIT = 100_000n;
const TX_FEE = 5_000n + (CU * PRICE + 999_999n) / 1_000_000n; // exact: 5_000 + 10_000

const u32 = (n) => {
  const b = Buffer.alloc(4);
  b.writeUInt32LE(Number(n));
  return b;
};
const u64 = (n) => {
  const b = Buffer.alloc(8);
  b.writeBigUInt64LE(BigInt(n));
  return b;
};

function buildMessage({
  provider = "klend",
  computeUnits = CU,
  price = PRICE,
  borrow = BORROW,
  tipLamports = TIP_LAMPORTS,
  tipAccount = TIP,
  swapDataLen = 130,
} = {}) {
  const lenderProgram = provider === "klend" ? KLEND : MARGINFI;
  const staticKeys = [
    PAYER, WSOL_ATA, LST_ATA, RESERVE, RESERVE_SRC, FEE_RCV, POOL_A, POOL_B, tipAccount, // writable
    COMPUTE_BUDGET_PROGRAM_ID, lenderProgram, MKT_AUTH, KAMINO_MAIN_MARKET, WSOL_MINT, // readonly
    SYSVAR_INSTRUCTIONS_ID, SPL_TOKEN_PROGRAM_ID, ORCA, RAYDIUM, SYSTEM_PROGRAM_ID,
  ];
  const lookup = { accountKey: ALT_KEY, writableIndexes: [0, 1, 2, 3], readonlyIndexes: [4, 5] };
  const all = [...staticKeys, ...lookup.writableIndexes.map((i) => ALT_ADDRS[i]), ...lookup.readonlyIndexes.map((i) => ALT_ADDRS[i])];
  const ix = (k) => {
    const i = all.indexOf(k);
    assert.ok(i >= 0, `fixture key missing: ${k}`);
    return i;
  };
  const ixn = (programKey, accountKeys, data) => ({
    programIdIndex: ix(programKey),
    accountKeyIndexes: accountKeys.map(ix),
    data: Buffer.from(data),
  });

  const swapA = ixn(ORCA, [SPL_TOKEN_PROGRAM_ID, PAYER, POOL_A, WSOL_ATA, LST_ATA, ALT_ADDRS[0], ALT_ADDRS[1], ALT_ADDRS[2], ALT_ADDRS[4]], Buffer.alloc(swapDataLen, 0x11));
  const swapB = ixn(RAYDIUM, [PAYER, POOL_B, LST_ATA, WSOL_ATA, ALT_ADDRS[2], ALT_ADDRS[3], ALT_ADDRS[5]], Buffer.alloc(swapDataLen, 0x22));
  const limit = ixn(COMPUTE_BUDGET_PROGRAM_ID, [], Buffer.concat([Buffer.from([2]), u32(computeUnits)]));
  const priceIx = ixn(COMPUTE_BUDGET_PROGRAM_ID, [], Buffer.concat([Buffer.from([3]), u64(price)]));
  const tip = ixn(SYSTEM_PROGRAM_ID, [PAYER, tipAccount], Buffer.concat([u32(2), u64(tipLamports)]));

  let instructions;
  if (provider === "klend") {
    const klendAccounts = [PAYER, MKT_AUTH, KAMINO_MAIN_MARKET, RESERVE, WSOL_MINT, RESERVE_SRC, WSOL_ATA, FEE_RCV, KLEND, KLEND, SYSVAR_INSTRUCTIONS_ID, SPL_TOKEN_PROGRAM_ID];
    const borrowIx = ixn(KLEND, klendAccounts, Buffer.concat([DISCRIMINATORS.klendFlashBorrow, u64(borrow)]));
    const repayIx = ixn(KLEND, klendAccounts, Buffer.concat([DISCRIMINATORS.klendFlashRepay, u64(borrow), Buffer.from([2])]));
    instructions = [limit, priceIx, borrowIx, swapA, swapB, repayIx, tip];
  } else {
    // end_flashloan is instruction #7 of [limit, price, start, borrow, swapA, swapB, repay, end, tip]
    const start = ixn(MARGINFI, [WSOL_ATA, PAYER, SYSVAR_INSTRUCTIONS_ID], Buffer.concat([DISCRIMINATORS.marginfiStartFlashloan, u64(7)]));
    const borrowIx = ixn(MARGINFI, [PAYER, RESERVE, RESERVE_SRC, WSOL_ATA], Buffer.concat([DISCRIMINATORS.marginfiBorrow, u64(borrow)]));
    const repayIx = ixn(MARGINFI, [PAYER, RESERVE, RESERVE_SRC, WSOL_ATA], Buffer.concat([DISCRIMINATORS.marginfiRepay, u64(borrow)]));
    const end = ixn(MARGINFI, [WSOL_ATA, PAYER], DISCRIMINATORS.marginfiEndFlashloan);
    instructions = [limit, priceIx, start, borrowIx, swapA, swapB, repayIx, end, tip];
  }
  return {
    version: 0,
    header: { numRequiredSignatures: 1, numReadonlySignedAccounts: 0, numReadonlyUnsignedAccounts: 10 },
    staticAccountKeys: staticKeys,
    recentBlockhash: BLOCKHASH,
    compiledInstructions: instructions,
    addressTableLookups: [lookup],
  };
}

function fixture(opts = {}) {
  const provider = opts.provider ?? "klend";
  const message = buildMessage(opts);
  const plan = {
    planId: "w27-pr4-fixture",
    flashProvider: provider,
    payer: PAYER,
    tipAccount: opts.tipAccount ?? TIP,
    tipAccountSeed: TIP_SEED,
    wsolAccounts: [WSOL_ATA],
    intermediateTokenAccounts: [LST_ATA],
    computeUnits: opts.computeUnits ?? CU,
    microLamportsPerCu: opts.price ?? PRICE,
    borrowLamports: opts.borrow ?? BORROW,
    flashFeeLamports: provider === "klend" ? FLASH_FEE : 0n,
    tipLamports: opts.tipLamports ?? TIP_LAMPORTS,
    minProfitLamports: MIN_PROFIT,
    hops: [
      { venue: "orca_whirlpool", programId: ORCA },
      { venue: "raydium_clmm", programId: RAYDIUM },
    ],
  };
  const lookupTables = [{ key: ALT_KEY, addresses: [...ALT_ADDRS] }];
  return { message, plan, lookupTables };
}

const swapDataIx = (message) => message.compiledInstructions[message.compiledInstructions.length === 7 ? 4 : 5];

function padToSize(message, targetBytes) {
  const swap = swapDataIx(message);
  for (let guard = 0; guard < 400; guard++) {
    const size = serializeUnsignedV0Transaction(message).length;
    if (size === targetBytes) return size;
    assert.ok(size < targetBytes, `fixture is already ${size} bytes, above target ${targetBytes}`);
    swap.data = Buffer.concat([swap.data, Buffer.from([0x33])]);
  }
  throw new Error("padToSize did not converge");
}

// ---- simulated state ---------------------------------------------------------------------------

const PAYER_PRE = 3_000_000_000n;
const WSOL_PRE = 1_500_000_000n;
const LST_PRE = 1_000n;
const TIP_PRE = 900_000_000n;
const TOKEN_RENT = 2_039_280n;

function tokenData(mint, owner, amount) {
  const d = Buffer.alloc(165);
  base58Decode(mint).copy(d, 0);
  base58Decode(owner).copy(d, 32);
  d.writeBigUInt64LE(BigInt(amount), 64);
  d[108] = 1;
  return d;
}

function acct(lamports, owner, data = Buffer.alloc(0)) {
  return { lamports: Number(lamports), owner, data: [data.toString("base64"), "base64"], executable: false, rentEpoch: 0, space: data.length };
}

function preAccounts({ wsolOwner = PAYER, wsolMint = WSOL_MINT } = {}) {
  return [
    acct(PAYER_PRE, SYSTEM_PROGRAM_ID),
    acct(TOKEN_RENT + WSOL_PRE, SPL_TOKEN_PROGRAM_ID, tokenData(wsolMint, wsolOwner, WSOL_PRE)),
    acct(TOKEN_RENT, SPL_TOKEN_PROGRAM_ID, tokenData(JITOSOL_MINT, PAYER, LST_PRE)),
    acct(TIP_PRE, SYSTEM_PROGRAM_ID),
  ];
}

/** Simulated post-state. `net` is the exact Δ(SOL)+Δ(WSOL) of the payer (fee, tip and flash fee already inside). */
function simResponse({
  net = 250_000n,
  wsolDelta = null,
  lstDelta = 0n,
  tipDelta = TIP_LAMPORTS,
  err = null,
  units = 310_000,
  logs = ["Program log: ok"],
  slot = 300_000_101,
  dropAccounts = false,
  omitErr = false,
} = {}) {
  const wsolD = wsolDelta ?? net;
  const solD = net - wsolD;
  const value = {
    err,
    logs,
    unitsConsumed: units,
    returnData: null,
    accounts: dropAccounts
      ? undefined
      : [
          acct(PAYER_PRE + solD, SYSTEM_PROGRAM_ID),
          acct(TOKEN_RENT + WSOL_PRE + wsolD, SPL_TOKEN_PROGRAM_ID, tokenData(WSOL_MINT, PAYER, WSOL_PRE + wsolD)),
          acct(TOKEN_RENT, SPL_TOKEN_PROGRAM_ID, tokenData(JITOSOL_MINT, PAYER, LST_PRE + lstDelta)),
          acct(TIP_PRE + tipDelta, SYSTEM_PROGRAM_ID),
        ],
  };
  if (omitErr) delete value.err;
  return { context: { slot }, value };
}

const ALLOWED_RPC_PROPS = new Set(["getMultipleAccounts", "simulateTransaction"]);

/** Spy client: every property read is recorded; send paths exist only so any use is detectable. */
function makeRpc({ pre = preAccounts(), sim = simResponse(), preSlot = 300_000_100, preThrows = null, simThrows = null } = {}) {
  const log = { accessed: new Set(), getMultipleAccounts: [], simulateTransaction: [], forbiddenCalls: 0 };
  const impl = {
    async getMultipleAccounts(addresses, opts) {
      log.getMultipleAccounts.push({ addresses, opts });
      if (preThrows) throw preThrows;
      return { context: { slot: preSlot }, value: pre };
    },
    async simulateTransaction(tx, opts) {
      log.simulateTransaction.push({ tx, opts });
      if (simThrows) throw simThrows;
      return sim;
    },
    async sendTransaction() { log.forbiddenCalls += 1; throw new Error("sendTransaction must never be called"); },
    async sendBundle() { log.forbiddenCalls += 1; throw new Error("sendBundle must never be called"); },
    async call() { log.forbiddenCalls += 1; throw new Error("raw call must never be used"); },
  };
  const client = new Proxy(impl, {
    get(target, prop) {
      log.accessed.add(String(prop));
      return target[prop];
    },
  });
  return { client, log };
}

async function run(f, rpcOpts = {}, extra = {}) {
  const rpc = makeRpc(rpcOpts);
  const result = await verifyUnsignedAtomicBundle({
    plan: f.plan,
    unsignedTx: { message: f.message },
    lookupTables: f.lookupTables,
    rpcClient: rpc.client,
    env: { SOL_JITO_LIVE_ARMED: "0" },
    ...extra,
  });
  return { result, rpc };
}

function assertRejectedPreSim(res, reason) {
  assert.equal(res.ok, false);
  assert.equal(res.stage, "PRE_SIM_INVARIANTS");
  assert.equal(res.reason, reason, `expected ${reason}, got ${res.reason} (${res.detail}); all: ${res.violations.map((v) => v.code).join(",")}`);
  assert.ok(res.violations.some((v) => v.code === reason));
}

function assertNoRpc(rpc) {
  assert.equal(rpc.log.getMultipleAccounts.length, 0);
  assert.equal(rpc.log.simulateTransaction.length, 0);
  assert.equal(rpc.log.forbiddenCalls, 0);
}

// =============================================================================
// 1. Encoding primitives and constants
// =============================================================================

test("all pinned program ids, mints, market and tip accounts decode to exactly 32 bytes", () => {
  const keys = [
    SYSTEM_PROGRAM_ID, COMPUTE_BUDGET_PROGRAM_ID, SPL_TOKEN_PROGRAM_ID, SYSVAR_INSTRUCTIONS_ID, WSOL_MINT,
    KAMINO_MAIN_MARKET, JUPITER_V6_PROGRAM_ID, PUMPSWAP_PROGRAM_ID, DRIFT_PROGRAM_ID, KLEND, MARGINFI,
    ...ALLOWED_SWAP_PROGRAM_IDS, ...JITO_MAINNET_TIP_ACCOUNTS,
  ];
  for (const k of keys) assert.equal(base58Decode(k).length, 32, k);
  assert.deepEqual([...base58Decode(SYSTEM_PROGRAM_ID)], new Array(32).fill(0));
  assert.equal(base58Encode(base58Decode(DRIFT_PROGRAM_ID)), DRIFT_PROGRAM_ID);
  assert.throws(() => base58Decode("0OIl"), /invalid character/);
  assert.equal(SOLANA_MAX_TX_BYTES, 1232);
  assert.equal(SOLANA_MAX_BASE64_TX_CHARS, Math.ceil(1232 / 3) * 4);
});

test("anchor discriminators match the klend SDK codegen bytes (independent constants)", () => {
  assert.deepEqual([...DISCRIMINATORS.klendFlashBorrow], [135, 231, 52, 167, 7, 52, 212, 193]);
  assert.deepEqual([...DISCRIMINATORS.klendFlashRepay], [185, 117, 0, 203, 96, 245, 180, 186]);
});

test("compact-u16 codec is canonical and bounded", () => {
  const body = serializeV0Message(buildMessage());
  for (const n of [0, 1, 127, 128, 300]) {
    // the signature-count prefix exercises the 1-byte and 2-byte forms through the real decoder
    const wire = Buffer.concat([encodeShortVec(n), Buffer.alloc(n * 64), body]);
    assert.equal(decodeV0Transaction(wire).signatures.length, n);
  }
  for (const n of [0, 1, 127, 128, 255, 16383, 16384, 65535]) {
    const enc = encodeShortVec(n);
    assert.ok(enc.length >= 1 && enc.length <= 3);
    assert.equal(enc.length, n < 128 ? 1 : n < 16384 ? 2 : 3);
  }
  assert.deepEqual([...encodeShortVec(127)], [0x7f]);
  assert.deepEqual([...encodeShortVec(128)], [0x80, 0x01]);
  assert.deepEqual([...encodeShortVec(65535)], [0xff, 0xff, 0x03]);
  assert.throws(() => encodeShortVec(65536), /out of range/);
  const base = serializeUnsignedV0Transaction(buildMessage());
  // alias: signature count encoded as [0x81, 0x00] (non-minimal 1) must be rejected
  const aliased = Buffer.concat([Buffer.from([0x81, 0x00]), base.subarray(1)]);
  assert.throws(() => decodeV0Transaction(aliased), /alias/);
  // 4-byte compact-u16
  assert.throws(() => decodeV0Transaction(Buffer.from([0x81, 0x81, 0x81, 0x01])), /longer than 3 bytes|exceeds u16/);
});

test("v0 message codec round-trips exactly and rejects legacy, trailing and truncated input", () => {
  const msg = buildMessage();
  const body = serializeV0Message(msg);
  assert.deepEqual(decodeV0Message(body), msg);
  const tx = serializeUnsignedV0Transaction(msg);
  const decoded = decodeV0Transaction(tx);
  assert.equal(decoded.signatures.length, 1);
  assert.ok(decoded.signatures[0].every((b) => b === 0));
  assert.deepEqual(decoded.message, msg);
  assert.throws(() => decodeV0Message(body.subarray(1)), /legacy/);
  assert.throws(() => decodeV0Message(Buffer.concat([body, Buffer.from([0])])), /trailing/);
  assert.throws(() => decodeV0Message(body.subarray(0, body.length - 1)), /truncated|runs past/);
  assert.throws(() => decodeV0Message(Buffer.concat([Buffer.from([0x81]), body.subarray(1)])), /unsupported message version/);
});

test("Kamino flash fee is exact ceil(amount * feeSf / 2^60) and fails closed when disabled", () => {
  assert.equal(FLASH_FEE, 500_000n);
  assert.equal(computeKaminoFlashFeeLamports({ amountLamports: 0n, flashLoanFeeSf: 5n }), 0n);
  assert.equal(computeKaminoFlashFeeLamports({ amountLamports: 1n, flashLoanFeeSf: 1n }), 1n); // ceil, never rounds to zero
  assert.throws(() => computeKaminoFlashFeeLamports({ amountLamports: 1n, flashLoanFeeSf: (1n << 64n) - 1n }), /disabled/);
  assert.throws(() => computeKaminoFlashFeeLamports({ amountLamports: 1, flashLoanFeeSf: 1n }), TypeError);
});

// =============================================================================
// 2. Happy path (Kamino and MarginFi) — exact accounting, read-only simulation parameters
// =============================================================================

test("happy path: klend bundle verifies, simulates unsigned with read-only RPC, exact BigInt accounting", async () => {
  const f = fixture();
  const { result, rpc } = await run(f);
  assert.equal(result.ok, true, `${result.reason}: ${result.detail}`);
  assert.equal(result.stage, "VERIFIED");
  assert.equal(result.reason, "OK");
  assert.equal(result.schema, UNSIGNED_VERIFIER_SCHEMA);
  assert.equal(result.netProfitLamports, 250_000n);
  assert.equal(result.observedDeltaLamports, 250_000n);
  assert.equal(result.txFeeLamports, TX_FEE);
  assert.equal(result.grossProfitLamports, 250_000n + TIP_LAMPORTS + FLASH_FEE + TX_FEE);
  assert.equal(result.unitsConsumed, 310_000n);
  assert.equal(result.minProfitLamports, MIN_PROFIT);
  assert.equal(result.effectiveTipShareBp, 910n); // ceil(25_000 * 10_000 / 275_000)
  assert.deepEqual(result.rpcCalls, { getMultipleAccounts: 1, simulateTransaction: 1 });

  // Exactly the read-only unsigned simulation parameters.
  const sim = rpc.log.simulateTransaction[0];
  assert.equal(sim.opts.sigVerify, false);
  assert.equal(sim.opts.replaceRecentBlockhash, true);
  assert.equal(sim.opts.encoding, "base64");
  assert.equal(sim.opts.minContextSlot, 300_000_100);
  assert.deepEqual(sim.opts.accounts.addresses, [PAYER, WSOL_ATA, LST_ATA, TIP]);
  assert.deepEqual(rpc.log.getMultipleAccounts[0].addresses, [PAYER, WSOL_ATA, LST_ATA, TIP]);

  // The simulated bytes are exactly the unsigned wire transaction (zero signature).
  const wire = Buffer.from(sim.tx, "base64");
  assert.equal(wire.length, serializeUnsignedV0Transaction(f.message).length);
  assert.ok(wire.length <= SOLANA_MAX_TX_BYTES);
  assert.ok(decodeV0Transaction(wire).signatures.every((s) => s.every((b) => b === 0)));
  assert.equal(result.analysis.borrowIndex, 2);
  assert.equal(result.analysis.repayIndex, 5);
  assert.equal(result.analysis.tipIndex, 6);
});

test("happy path: base64 and raw-byte inputs verify identically to struct input", async () => {
  const f = fixture();
  const wire = serializeUnsignedV0Transaction(f.message);
  for (const unsignedTx of [{ base64: wire.toString("base64") }, { bytes: new Uint8Array(wire) }]) {
    const rpc = makeRpc();
    const res = await verifyUnsignedAtomicBundle({ plan: f.plan, unsignedTx, lookupTables: f.lookupTables, rpcClient: rpc.client, env: {} });
    assert.equal(res.ok, true, res.reason);
  }
});

test("happy path: marginfi bundle (start/borrow/swaps/repay/end/tip) verifies", async () => {
  const f = fixture({ provider: "marginfi" });
  const { result } = await run(f);
  assert.equal(result.ok, true, `${result.reason}: ${result.detail}`);
  assert.equal(result.analysis.borrowIndex, 2);
  assert.equal(result.analysis.repayIndex, 7);
});

test("every rotated Jito tip account is accepted and the seed rotation is enforced", () => {
  JITO_MAINNET_TIP_ACCOUNTS.forEach((acctKey, i) => {
    const f = fixture({ tipAccount: acctKey });
    f.plan.tipAccountSeed = BigInt(i);
    const pre = verifyPreSimInvariants({ plan: f.plan, unsignedTx: { message: f.message }, lookupTables: f.lookupTables });
    assert.equal(pre.ok, true, `${i}: ${pre.reason}`);
  });
  const f = fixture();
  f.plan.tipAccountSeed = 4n; // seed 4 rotates to a different (allow-listed) account than the one on wire
  assertRejectedPreSim(verifyPreSimInvariants({ plan: f.plan, unsignedTx: { message: f.message }, lookupTables: f.lookupTables }), "TIP_ROTATION_MISMATCH");
});

test("end-to-end through the real sol_rpc_safety read-only client: only the two read methods hit the wire", async () => {
  const f = fixture();
  const pre = preAccounts();
  const sim = simResponse();
  const calls = [];
  const fetchImpl = async (_url, init) => {
    const body = JSON.parse(init.body);
    calls.push(body);
    const result = body.method === "getMultipleAccounts" ? { context: { slot: 300_000_100 }, value: pre } : sim;
    return { ok: true, status: 200, json: async () => ({ jsonrpc: "2.0", id: body.id, result }) };
  };
  const res = await verifyUnsignedAtomicBundle({
    plan: f.plan,
    unsignedTx: { message: f.message },
    lookupTables: f.lookupTables,
    rpcUrls: ["https://rpc.example.invalid/?api-key=SECRET_TOKEN_123"],
    fetchImpl,
    env: { SOL_JITO_LIVE_ARMED: "0" },
  });
  assert.equal(res.ok, true, `${res.reason}: ${res.detail}`);
  assert.deepEqual(calls.map((c) => c.method), ["getMultipleAccounts", "simulateTransaction"]);
  const simCall = calls[1];
  assert.equal(simCall.params[1].sigVerify, false);
  assert.equal(simCall.params[1].replaceRecentBlockhash, true);
  assert.ok(!JSON.stringify(res, (_k, v) => (typeof v === "bigint" ? v.toString() : v)).includes("SECRET_TOKEN_123"));
});

// =============================================================================
// 3. Hard pre-sim invariants (fail closed with ZERO RPC calls)
// =============================================================================

test("transaction size: 1232 bytes passes the size gate, 1233 bytes is rejected before any RPC", async () => {
  const ok = fixture();
  assert.equal(padToSize(ok.message, 1232), 1232);
  const preOk = verifyPreSimInvariants({ plan: ok.plan, unsignedTx: { message: ok.message }, lookupTables: ok.lookupTables });
  assert.equal(preOk.ok, true, `${preOk.reason}: ${preOk.detail}`);
  assert.equal(preOk.serializedBytes, 1232);

  const big = fixture();
  assert.equal(padToSize(big.message, 1233), 1233);
  const { result, rpc } = await run(big);
  assertRejectedPreSim(result, "TX_TOO_LARGE");
  assert.match(result.detail, /1233 bytes/);
  assertNoRpc(rpc);
  assert.deepEqual(result.rpcCalls, { getMultipleAccounts: 0, simulateTransaction: 0 });

  // base64 longer than 1644 chars is refused even before decoding
  const huge = verifyPreSimInvariants({ plan: ok.plan, unsignedTx: { base64: "A".repeat(1648) }, lookupTables: ok.lookupTables });
  assertRejectedPreSim(huge, "TX_TOO_LARGE");
});

test("compute units: 1_400_001n, zero, negative, non-BigInt and boolean are rejected; 1_400_000n is accepted", async () => {
  const over = fixture({ computeUnits: 1_400_001n });
  const { result, rpc } = await run(over);
  assertRejectedPreSim(result, "COMPUTE_UNITS_EXCEED_LIMIT");
  assertNoRpc(rpc);

  for (const bad of [0n, -1n, 400_000, "400000", true, false, null, undefined, 4e5, NaN]) {
    const f = fixture();
    f.plan.computeUnits = bad;
    const res = verifyPreSimInvariants({ plan: f.plan, unsignedTx: { message: f.message }, lookupTables: f.lookupTables });
    assertRejectedPreSim(res, "INVALID_COMPUTE_UNITS");
  }

  const edge = fixture({ computeUnits: SOL_MAX_TX_COMPUTE_UNITS });
  const edgeRes = verifyPreSimInvariants({ plan: edge.plan, unsignedTx: { message: edge.message }, lookupTables: edge.lookupTables });
  assert.equal(edgeRes.ok, true, `${edgeRes.reason}: ${edgeRes.detail}`);
});

test("compute units on wire must match the declaration (no hidden limit, no hidden price)", () => {
  const mismatchedLimit = fixture();
  mismatchedLimit.message.compiledInstructions[0].data = Buffer.concat([Buffer.from([2]), u32(1_400_001)]);
  assert.ok(verifyPreSimInvariants({ plan: mismatchedLimit.plan, unsignedTx: { message: mismatchedLimit.message }, lookupTables: mismatchedLimit.lookupTables }).violations.some((v) => v.code === "COMPUTE_UNITS_EXCEED_LIMIT"));

  const wrongLimit = fixture();
  wrongLimit.message.compiledInstructions[0].data = Buffer.concat([Buffer.from([2]), u32(300_000)]);
  assertRejectedPreSim(verifyPreSimInvariants({ plan: wrongLimit.plan, unsignedTx: { message: wrongLimit.message }, lookupTables: wrongLimit.lookupTables }), "COMPUTE_UNITS_MISMATCH");

  const wrongPrice = fixture();
  wrongPrice.message.compiledInstructions[1].data = Buffer.concat([Buffer.from([3]), u64(PRICE * 10n)]);
  assertRejectedPreSim(verifyPreSimInvariants({ plan: wrongPrice.plan, unsignedTx: { message: wrongPrice.message }, lookupTables: wrongPrice.lookupTables }), "COMPUTE_UNIT_PRICE_MISMATCH");

  const noLimit = fixture();
  noLimit.message.compiledInstructions.splice(0, 1);
  const res = verifyPreSimInvariants({ plan: noLimit.plan, unsignedTx: { message: noLimit.message }, lookupTables: noLimit.lookupTables });
  assert.ok(res.violations.some((v) => v.code === "COMPUTE_UNIT_LIMIT_MISSING"));
});

test("numRequiredSignatures must be exactly 1 (0 and 2 are rejected before any RPC)", async () => {
  for (const n of [0, 2, 3]) {
    // small swap payloads keep the extra 64-byte signature slots under the 1232-byte MTU, so the
    // signer-topology invariant (not the size gate) is what rejects the plan
    const f = fixture({ swapDataLen: 40 });
    f.message.header.numRequiredSignatures = n;
    const { result, rpc } = await run(f);
    assertRejectedPreSim(result, "NUM_REQUIRED_SIGNATURES_NOT_ONE");
    assertNoRpc(rpc);
  }
});

test("strictly unsigned: any non-zero signature byte or signature-slot mismatch is rejected", () => {
  const f = fixture();
  const wire = Buffer.from(serializeUnsignedV0Transaction(f.message));
  wire[1 + 10] = 0x7f; // inside the single signature slot
  const signed = verifyPreSimInvariants({ plan: f.plan, unsignedTx: { bytes: wire }, lookupTables: f.lookupTables });
  assertRejectedPreSim(signed, "SIGNATURE_PRESENT");

  const body = serializeV0Message(f.message);
  const extraSlot = Buffer.concat([encodeShortVec(2), Buffer.alloc(128), body]);
  const mismatch = verifyPreSimInvariants({ plan: f.plan, unsignedTx: { bytes: extraSlot }, lookupTables: f.lookupTables });
  assertRejectedPreSim(mismatch, "SIGNATURE_COUNT_MISMATCH");

  const legacy = Buffer.concat([encodeShortVec(1), Buffer.alloc(64), body.subarray(1)]);
  assertRejectedPreSim(verifyPreSimInvariants({ plan: f.plan, unsignedTx: { bytes: legacy }, lookupTables: f.lookupTables }), "NOT_V0_MESSAGE");
});

test("fee payer must be static key #0 and match the plan", () => {
  const f = fixture();
  f.plan.payer = K("someone-else");
  const res = verifyPreSimInvariants({ plan: f.plan, unsignedTx: { message: f.message }, lookupTables: f.lookupTables });
  assert.ok(res.violations.some((v) => v.code === "PAYER_MISMATCH"));
});

// =============================================================================
// 4. Drift hard blocklist: absent from every instruction, account key and ALT entry
// =============================================================================

test("Drift: program id as an instruction program, static account key, and raw instruction bytes", async () => {
  // (a) Drift replaces the Raydium program key -> Drift is the program of swap #2
  const asProgram = fixture();
  asProgram.message.staticAccountKeys[asProgram.message.staticAccountKeys.indexOf(RAYDIUM)] = DRIFT_PROGRAM_ID;
  const res = verifyPreSimInvariants({ plan: asProgram.plan, unsignedTx: { message: asProgram.message }, lookupTables: asProgram.lookupTables });
  assert.equal(res.reason, "BLOCKED_PROTOCOL_DRIFT");
  assert.ok(res.violations.some((v) => v.code === "UNALLOWLISTED_PROGRAM"));

  // (b) Drift as a plain (non-program) static account key used by an instruction
  const asKey = fixture();
  asKey.message.staticAccountKeys[asKey.message.staticAccountKeys.indexOf(POOL_B)] = DRIFT_PROGRAM_ID;
  const { result, rpc } = await run(asKey);
  assertRejectedPreSim(result, "BLOCKED_PROTOCOL_DRIFT");
  assertNoRpc(rpc);

  // (c) Drift program id bytes smuggled into instruction data
  const inData = fixture();
  swapDataIx(inData.message).data = Buffer.concat([swapDataIx(inData.message).data, base58Decode(DRIFT_PROGRAM_ID)]);
  const dataRes = verifyPreSimInvariants({ plan: inData.plan, unsignedTx: { message: inData.message }, lookupTables: inData.lookupTables });
  assertRejectedPreSim(dataRes, "BLOCKED_PROTOCOL_DRIFT");
  assert.ok(dataRes.violations.some((v) => /raw message/.test(v.detail)));
});

test("Drift hidden inside an Address Lookup Table entry is rejected (referenced and unreferenced entries)", async () => {
  // referenced: a loaded writable entry resolves to Drift and is used by a swap instruction
  const referenced = fixture();
  referenced.lookupTables = [{ key: ALT_KEY, addresses: [ALT_ADDRS[0], DRIFT_PROGRAM_ID, ...ALT_ADDRS.slice(2)] }];
  const { result, rpc } = await run(referenced);
  assertRejectedPreSim(result, "BLOCKED_PROTOCOL_DRIFT");
  assert.match(result.violations.find((v) => v.code === "BLOCKED_PROTOCOL_DRIFT").detail, /resolved index|lookup table/);
  assertNoRpc(rpc);

  // unreferenced: the table merely CONTAINS Drift at an index the message never loads
  const unreferenced = fixture();
  unreferenced.lookupTables = [{ key: ALT_KEY, addresses: [...ALT_ADDRS, K("pad"), DRIFT_PROGRAM_ID] }];
  const res = verifyPreSimInvariants({ plan: unreferenced.plan, unsignedTx: { message: unreferenced.message }, lookupTables: unreferenced.lookupTables });
  assertRejectedPreSim(res, "BLOCKED_PROTOCOL_DRIFT");
  assert.match(res.detail, /lookup table .* entry #7/);

  // an extra, unrelated supplied table with a Drift entry is also fatal
  const extraTable = fixture();
  extraTable.lookupTables.push({ key: K("other-alt"), addresses: [K("x"), DRIFT_PROGRAM_ID] });
  assertRejectedPreSim(verifyPreSimInvariants({ plan: extraTable.plan, unsignedTx: { message: extraTable.message }, lookupTables: extraTable.lookupTables }), "BLOCKED_PROTOCOL_DRIFT");
});

test("the dSOL mint in a lookup table is rejected when the message loads it, not when a shared table merely lists it", async () => {
  const verify = (f) => verifyPreSimInvariants({ plan: f.plan, unsignedTx: { message: f.message }, lookupTables: f.lookupTables });
  const control = verify(fixture());
  assert.equal(control.ok, true, `control: ${control.reason} (${control.detail})`);

  // unreferenced: a shared table lists the dSOL mint at an index the message never loads (PR #735 re-review, P2)
  const unreferenced = fixture();
  unreferenced.lookupTables = [{ key: ALT_KEY, addresses: [...ALT_ADDRS, K("pad"), DRIFT_DSOL_MINT] }];
  const res = verify(unreferenced);
  assert.equal(res.ok, true, `${res.reason} (${res.detail})`);
  assert.deepEqual(res.violations, control.violations);
  const extraTable = fixture();
  extraTable.lookupTables.push({ key: K("other-alt"), addresses: [K("x"), DRIFT_DSOL_MINT] });
  assert.equal(verify(extraTable).ok, true, "an extra supplied table that lists the mint");

  // referenced: a loaded entry resolves to the dSOL mint
  const referenced = fixture();
  referenced.lookupTables = [{ key: ALT_KEY, addresses: [ALT_ADDRS[0], DRIFT_DSOL_MINT, ...ALT_ADDRS.slice(2)] }];
  const { result, rpc } = await run(referenced);
  assertRejectedPreSim(result, "BLOCKED_PROTOCOL_DRIFT");
  assert.match(result.violations.find((v) => v.code === "BLOCKED_PROTOCOL_DRIFT").detail, /Drift account key at resolved index \d+/);
  assertNoRpc(rpc);

  // the dSOL mint as a table KEY stays refused
  const asKey = fixture();
  asKey.lookupTables.push({ key: DRIFT_DSOL_MINT, addresses: [K("x")] });
  assertRejectedPreSim(verify(asKey), "BLOCKED_PROTOCOL_DRIFT");
});

test("Drift tags in the plan are rejected in every venue/protocol field", () => {
  for (const patch of [
    { swapVenue: "drift" },
    { dexVenue: "drift_v2" },
    { protocol: "Drift-Perp" },
    { protocolTags: ["orca_whirlpool", "driftLend"] },
    { hops: [{ venue: "drift_spot", programId: ORCA }] },
    { flashProvider: "drift" },
    { notes: { nested: [{ venue: DRIFT_PROGRAM_ID }] } },
  ]) {
    const f = fixture();
    Object.assign(f.plan, patch);
    const res = verifyPreSimInvariants({ plan: f.plan, unsignedTx: { message: f.message }, lookupTables: f.lookupTables });
    assert.equal(res.ok, false, JSON.stringify(patch));
    assert.equal(res.reason, "BLOCKED_PROTOCOL_DRIFT", JSON.stringify(patch));
  }
});

test("Drift invoked through a CPI is caught from the simulation logs (post-sim, fail closed)", async () => {
  const f = fixture();
  const { result } = await run(f, { sim: simResponse({ logs: [`Program ${DRIFT_PROGRAM_ID} invoke [3]`] }) });
  assert.equal(result.ok, false);
  assert.equal(result.stage, "POST_SIM_VERIFY");
  assert.equal(result.reason, "BLOCKED_PROTOCOL_DRIFT_IN_SIMULATION");
});

// =============================================================================
// 5. Jito tip: strict allow-list, shape, placement
// =============================================================================

test("tip recipient must be in JITO_MAINNET_TIP_ACCOUNTS (plan field and on-wire transfer)", async () => {
  const rogue = K("rogue-tip");
  const planRogue = fixture();
  planRogue.plan.tipAccount = rogue;
  delete planRogue.plan.tipAccountSeed;
  const { result, rpc } = await run(planRogue);
  assertRejectedPreSim(result, "TIP_RECIPIENT_NOT_ALLOWLISTED");
  assertNoRpc(rpc);

  const wireRogue = fixture({ tipAccount: rogue });
  wireRogue.plan.tipAccount = TIP; // plan claims an allow-listed account, wire pays someone else
  const res = verifyPreSimInvariants({ plan: wireRogue.plan, unsignedTx: { message: wireRogue.message }, lookupTables: wireRogue.lookupTables });
  assert.equal(res.ok, false);
  assert.ok(res.violations.some((v) => v.code === "TIP_RECIPIENT_NOT_ALLOWLISTED"));

  const bothRogue = fixture({ tipAccount: rogue });
  bothRogue.plan.tipAccount = rogue;
  delete bothRogue.plan.tipAccountSeed;
  assertRejectedPreSim(verifyPreSimInvariants({ plan: bothRogue.plan, unsignedTx: { message: bothRogue.message }, lookupTables: bothRogue.lookupTables }), "TIP_RECIPIENT_NOT_ALLOWLISTED");
});

test("tip shape: amount, position, multiplicity and static-key requirements", () => {
  const wrongAmount = fixture();
  wrongAmount.message.compiledInstructions.at(-1).data = Buffer.concat([u32(2), u64(TIP_LAMPORTS + 1n)]);
  assertRejectedPreSim(verifyPreSimInvariants({ plan: wrongAmount.plan, unsignedTx: { message: wrongAmount.message }, lookupTables: wrongAmount.lookupTables }), "TIP_AMOUNT_MISMATCH");

  const tooSmall = fixture({ tipLamports: 999n });
  assertRejectedPreSim(verifyPreSimInvariants({ plan: tooSmall.plan, unsignedTx: { message: tooSmall.message }, lookupTables: tooSmall.lookupTables }), "INVALID_PLAN_FIELD");

  const notLast = fixture();
  const ixs = notLast.message.compiledInstructions;
  [ixs[5], ixs[6]] = [ixs[6], ixs[5]]; // tip before flash repay
  assert.ok(verifyPreSimInvariants({ plan: notLast.plan, unsignedTx: { message: notLast.message }, lookupTables: notLast.lookupTables }).violations.some((v) => v.code === "TIP_NOT_LAST"));

  const twice = fixture();
  twice.message.compiledInstructions.push({ ...twice.message.compiledInstructions.at(-1) });
  assert.ok(verifyPreSimInvariants({ plan: twice.plan, unsignedTx: { message: twice.message }, lookupTables: twice.lookupTables }).violations.some((v) => v.code === "MULTIPLE_TIP_TRANSFERS"));

  const otherSystem = fixture();
  otherSystem.message.compiledInstructions.splice(4, 0, {
    programIdIndex: otherSystem.message.staticAccountKeys.indexOf(SYSTEM_PROGRAM_ID),
    accountKeyIndexes: [0, 1],
    data: Buffer.concat([u32(0), u64(1)]), // CreateAccount-style discriminator
  });
  assert.ok(verifyPreSimInvariants({ plan: otherSystem.plan, unsignedTx: { message: otherSystem.message }, lookupTables: otherSystem.lookupTables }).violations.some((v) => v.code === "UNEXPECTED_SYSTEM_PROGRAM_INSTRUCTION"));

  // tip account served from the ALT instead of static keys
  const altTip = fixture();
  altTip.lookupTables = [{ key: ALT_KEY, addresses: [ALT_ADDRS[0], ALT_ADDRS[1], ALT_ADDRS[2], ALT_ADDRS[3], ALT_ADDRS[4], TIP] }];
  const tipIx = altTip.message.compiledInstructions.at(-1);
  tipIx.accountKeyIndexes = [0, altTip.message.staticAccountKeys.length + 4]; // ALT readonly slot 0 -> TIP
  const altRes = verifyPreSimInvariants({ plan: altTip.plan, unsignedTx: { message: altTip.message }, lookupTables: altTip.lookupTables });
  assert.ok(altRes.violations.some((v) => v.code === "TIP_ACCOUNT_IN_ALT"), altRes.violations.map((v) => v.code).join());
});

// =============================================================================
// 6. Flash-loan sequence, program allow-list, ALT resolution
// =============================================================================

test("klend sequence: borrow index, amounts, markets, referrers and ordering are enforced", () => {
  const pre = (f) => verifyPreSimInvariants({ plan: f.plan, unsignedTx: { message: f.message }, lookupTables: f.lookupTables });
  const codes = (f) => pre(f).violations.map((v) => v.code);

  const badIndex = fixture();
  badIndex.message.compiledInstructions[5].data[16] = 3;
  assert.ok(codes(badIndex).includes("FLASH_BORROW_INDEX_MISMATCH"));

  const repayAmount = fixture();
  repayAmount.message.compiledInstructions[5].data = Buffer.concat([DISCRIMINATORS.klendFlashRepay, u64(BORROW - 1n), Buffer.from([2])]);
  assert.ok(codes(repayAmount).includes("FLASH_AMOUNT_MISMATCH"));

  const planBorrow = fixture();
  planBorrow.plan.borrowLamports = BORROW + 1n;
  assert.ok(codes(planBorrow).includes("FLASH_AMOUNT_MISMATCH"));

  const noRepay = fixture();
  noRepay.message.compiledInstructions.splice(5, 1);
  assert.ok(codes(noRepay).includes("FLASH_REPAY_NOT_BEFORE_TIP"));

  const noSwap = fixture();
  noSwap.message.compiledInstructions.splice(3, 2);
  noSwap.plan.hops = undefined;
  assert.ok(codes(noSwap).includes("FLASH_SEQUENCE_INVALID") || codes(noSwap).includes("NO_SWAP_INSTRUCTIONS"));

  const unknownProgram = fixture();
  unknownProgram.message.staticAccountKeys[unknownProgram.message.staticAccountKeys.indexOf(RAYDIUM)] = K("random-program");
  assert.ok(codes(unknownProgram).includes("UNALLOWLISTED_PROGRAM"));

  const wrongMarket = fixture();
  wrongMarket.message.staticAccountKeys[wrongMarket.message.staticAccountKeys.indexOf(KAMINO_MAIN_MARKET)] = K("other-market");
  assert.ok(codes(wrongMarket).includes("LENDING_MARKET_NOT_ALLOWLISTED"));

  const referrer = fixture();
  referrer.message.compiledInstructions[2].accountKeyIndexes[8] = referrer.message.staticAccountKeys.indexOf(POOL_A);
  assert.ok(codes(referrer).includes("FLASH_REFERRER_FORBIDDEN"));

  const nonWsol = fixture();
  nonWsol.message.compiledInstructions[2].accountKeyIndexes[4] = nonWsol.message.staticAccountKeys.indexOf(SPL_TOKEN_PROGRAM_ID);
  assert.ok(codes(nonWsol).includes("FLASH_ASSET_NOT_WSOL"));

  const hops = fixture();
  hops.plan.hops = [{ venue: "raydium_clmm", programId: RAYDIUM }, { venue: "orca_whirlpool", programId: ORCA }];
  assert.ok(codes(hops).includes("HOP_PROGRAM_MISMATCH"));

  const budgetLate = fixture();
  const [lim] = budgetLate.message.compiledInstructions.splice(0, 1);
  budgetLate.message.compiledInstructions.splice(3, 0, lim); // the compute-unit limit now sits behind the flash borrow
  assert.ok(codes(budgetLate).includes("COMPUTE_BUDGET_NOT_LEADING"));
});

test("marginfi sequence: start_flashloan end_index must point at the real end instruction", () => {
  const f = fixture({ provider: "marginfi" });
  f.message.compiledInstructions[2].data = Buffer.concat([DISCRIMINATORS.marginfiStartFlashloan, u64(8)]); // points at the tip, not the end
  const res = verifyPreSimInvariants({ plan: f.plan, unsignedTx: { message: f.message }, lookupTables: f.lookupTables });
  assertRejectedPreSim(res, "FLASH_BORROW_INDEX_MISMATCH");

  const g = fixture({ provider: "marginfi" });
  g.plan.flashProvider = "save"; // not an allowed provider for this verifier
  assertRejectedPreSim(verifyPreSimInvariants({ plan: g.plan, unsignedTx: { message: g.message }, lookupTables: g.lookupTables }), "UNVERIFIED_FLASH_PROVIDER");
});

test("Address Lookup Table resolution fails closed (missing table, bad index, ALT program id, duplicate key)", () => {
  const missing = fixture();
  missing.lookupTables = [];
  assertRejectedPreSim(verifyPreSimInvariants({ plan: missing.plan, unsignedTx: { message: missing.message }, lookupTables: missing.lookupTables }), "ALT_UNRESOLVED");

  const badIndex = fixture();
  badIndex.message.addressTableLookups[0].readonlyIndexes = [5, 9];
  assertRejectedPreSim(verifyPreSimInvariants({ plan: badIndex.plan, unsignedTx: { message: badIndex.message }, lookupTables: badIndex.lookupTables }), "ALT_INDEX_OUT_OF_RANGE");

  const altProgram = fixture();
  altProgram.message.compiledInstructions[3].programIdIndex = altProgram.message.staticAccountKeys.length; // first ALT-loaded key
  assert.ok(verifyPreSimInvariants({ plan: altProgram.plan, unsignedTx: { message: altProgram.message }, lookupTables: altProgram.lookupTables }).violations.some((v) => v.code === "PROGRAM_ID_FROM_ALT"));

  const dup = fixture();
  dup.lookupTables = [{ key: ALT_KEY, addresses: [PAYER, ...ALT_ADDRS.slice(1)] }]; // payer also loaded from the ALT
  assert.ok(verifyPreSimInvariants({ plan: dup.plan, unsignedTx: { message: dup.message }, lookupTables: dup.lookupTables }).violations.some((v) => v.code === "DUPLICATE_ACCOUNT_KEY"));
});

// =============================================================================
// 7. Post-simulation verification
// =============================================================================

test("simulation error, missing err and RPC failures fail closed", async () => {
  const f = fixture();
  const failed = await run(f, { sim: simResponse({ err: { InstructionError: [3, { Custom: 6001 }] } }) });
  assert.equal(failed.result.ok, false);
  assert.equal(failed.result.reason, "SIMULATION_ERROR");
  assert.match(failed.result.detail, /InstructionError/);
  assert.equal(failed.result.stage, "POST_SIM_VERIFY");

  const missing = await run(f, { sim: simResponse({ omitErr: true }) });
  assert.equal(missing.result.reason, "MALFORMED_SIMULATION_RESPONSE");

  // `sim.err === null` is strict: falsy-but-not-null values are errors, never successes
  for (const falsy of [0, false, ""]) {
    const res = await run(f, { sim: simResponse({ err: falsy }) });
    assert.equal(res.result.ok, false, `err=${JSON.stringify(falsy)} must not verify`);
    assert.equal(res.result.reason, "SIMULATION_ERROR");
  }

  const preFail = await run(f, { preThrows: new Error("HTTP 429 https://rpc.example.invalid/?api-key=TOPSECRET") });
  assert.equal(preFail.result.reason, "PRE_STATE_RPC_FAILED");
  assert.doesNotMatch(JSON.stringify(preFail.result, (_k, v) => (typeof v === "bigint" ? v.toString() : v)), /TOPSECRET/);
  assert.equal(preFail.rpc.log.simulateTransaction.length, 0, "no simulation after a failed pre-state read");

  const simFail = await run(f, { simThrows: new Error("socket hang up") });
  assert.equal(simFail.result.reason, "SIMULATION_RPC_FAILED");
});

test("units consumed: above the Solana cap, above the declared limit, or missing is rejected", async () => {
  const f = fixture();
  const over = await run(f, { sim: simResponse({ units: 1_400_001 }) });
  assert.equal(over.result.reason, "UNITS_CONSUMED_EXCEED_LIMIT");
  assert.ok(over.result.violations.some((v) => v.code === "UNITS_CONSUMED_EXCEED_DECLARED"));

  const aboveDeclared = await run(f, { sim: simResponse({ units: Number(CU) + 1 }) });
  assert.equal(aboveDeclared.result.reason, "UNITS_CONSUMED_EXCEED_DECLARED");

  const atDeclared = await run(f, { sim: simResponse({ units: Number(CU) }) });
  assert.equal(atDeclared.result.ok, true);

  const missing = simResponse();
  delete missing.value.unitsConsumed;
  assert.equal((await run(f, { sim: missing })).result.reason, "MISSING_UNITS_CONSUMED");
});

test("net profit: exact boundary netProfitLamports === minProfitLamports passes, one lamport less fails", async () => {
  const f = fixture();
  const exact = await run(f, { sim: simResponse({ net: MIN_PROFIT }) });
  assert.equal(exact.result.ok, true, `${exact.result.reason}: ${exact.result.detail}`);
  assert.equal(exact.result.netProfitLamports, MIN_PROFIT);

  const below = await run(f, { sim: simResponse({ net: MIN_PROFIT - 1n }) });
  assert.equal(below.result.ok, false);
  assert.equal(below.result.reason, "NET_PROFIT_BELOW_MINIMUM");
  assert.equal(below.result.netProfitLamports, MIN_PROFIT - 1n);
});

test("negative WSOL delta (and negative total) is rejected even when SOL moves the other way", async () => {
  const f = fixture();
  const lossy = await run(f, { sim: simResponse({ net: -150_000n, wsolDelta: -200_000n }) });
  assert.equal(lossy.result.ok, false);
  assert.equal(lossy.result.reason, "NET_PROFIT_BELOW_MINIMUM");
  assert.equal(lossy.result.wsolDeltaRaw, -200_000n);
  assert.equal(lossy.result.solDeltaLamports, 50_000n);
  assert.equal(lossy.result.netProfitLamports, -150_000n);

  const zero = await run(f, { sim: simResponse({ net: 0n }) });
  assert.equal(zero.result.reason, "NET_PROFIT_BELOW_MINIMUM");
});

test("SOL + WSOL are summed exactly (profit split across both legs)", async () => {
  const f = fixture();
  const split = await run(f, { sim: simResponse({ net: 300_000n, wsolDelta: 120_000n }) });
  assert.equal(split.result.ok, true);
  assert.equal(split.result.solDeltaLamports, 180_000n);
  assert.equal(split.result.wsolDeltaRaw, 120_000n);
  assert.equal(split.result.netProfitLamports, 300_000n);
});

test("fee accounting: postStateIncludesTxFee=false subtracts the exact local fee from the observed delta", async () => {
  const f = fixture();
  f.plan.postStateIncludesTxFee = false;
  const res = await run(f, { sim: simResponse({ net: MIN_PROFIT + TX_FEE }) });
  assert.equal(res.result.ok, true, `${res.result.reason}: ${res.result.detail}`);
  assert.equal(res.result.netProfitLamports, MIN_PROFIT);
  const short = await run(f, { sim: simResponse({ net: MIN_PROFIT + TX_FEE - 1n }) });
  assert.equal(short.result.reason, "NET_PROFIT_BELOW_MINIMUM");
});

test("tip delta must equal the declared tip and tip share is capped", async () => {
  const f = fixture();
  const noTip = await run(f, { sim: simResponse({ tipDelta: 0n }) });
  assert.equal(noTip.result.reason, "TIP_DELTA_MISMATCH");

  const greedy = fixture();
  const share = await run(greedy, { sim: simResponse({ net: 8_000n + MIN_PROFIT }) }); // 25_000 / 133_000 -> fine
  assert.equal(share.result.ok, true);
  const capped = fixture();
  capped.plan.maxTipShareBp = 1_000n; // 10 %
  const tooMuch = await run(capped, { sim: simResponse({ net: 100_000n }) }); // 25_000 / 125_000 = 20 %
  assert.equal(tooMuch.result.reason, "TIP_SHARE_EXCEEDS_CAP");
});

test("EVM I2 mirror: another payer token the plan touches must not end below its start", async () => {
  const f = fixture();
  const res = await run(f, { sim: simResponse({ lstDelta: -1n }) });
  assert.equal(res.result.ok, false);
  assert.equal(res.result.reason, "TOKEN_BALANCE_DECREASED");
  const up = await run(f, { sim: simResponse({ lstDelta: 5n }) });
  assert.equal(up.result.ok, true);
});

test("snapshot integrity: wrong WSOL owner/mint, dropped accounts and stale pre-state fail closed", async () => {
  const f = fixture();
  const wrongOwner = await run(f, { pre: preAccounts({ wsolOwner: K("not-payer") }) });
  assert.equal(wrongOwner.result.reason, "TOKEN_ACCOUNT_REASSIGNED");
  const wrongMint = await run(f, { pre: preAccounts({ wsolMint: JITOSOL_MINT }) });
  assert.equal(wrongMint.result.ok, false);
  const dropped = await run(f, { sim: simResponse({ dropAccounts: true }) });
  assert.equal(dropped.result.reason, "SNAPSHOT_LENGTH_MISMATCH");
  const stale = await run(f, { preSlot: 300_000_101 - 11 });
  assert.equal(stale.result.reason, "PRE_STATE_STALE_SLOT");
  const nullPre = preAccounts();
  nullPre[1] = null;
  assert.equal((await run(f, { pre: nullPre })).result.reason, "SNAPSHOT_ACCOUNT_MISSING");
});

test("computeNetBalanceDelta / buildBalanceMeta: RPC-meta shaped inputs, exact BigInt", () => {
  const keys = [PAYER, WSOL_ATA];
  const meta = buildBalanceMeta({
    accountKeys: keys,
    preAccounts: preAccounts().slice(0, 2),
    postAccounts: simResponse({ net: 777n, wsolDelta: 700n }).value.accounts.slice(0, 2),
  });
  assert.equal(meta.preBalances[0], PAYER_PRE);
  assert.equal(meta.preTokenBalances[0].amount, WSOL_PRE);
  const d = computeNetBalanceDelta({ ...meta, payer: PAYER, wsolAccounts: [WSOL_ATA] });
  assert.equal(d.solDeltaLamports, 77n);
  assert.equal(d.wsolDeltaRaw, 700n);
  assert.equal(d.netDeltaLamports, 777n);

  // getTransaction-style `uiTokenAmount.amount` strings are accepted
  const rpcShaped = computeNetBalanceDelta({
    accountKeys: [PAYER, WSOL_ATA],
    preBalances: [10n, 5n],
    postBalances: [15n, 5n],
    preTokenBalances: [{ accountIndex: 1, mint: WSOL_MINT, owner: PAYER, uiTokenAmount: { amount: "100" } }],
    postTokenBalances: [{ accountIndex: 1, mint: WSOL_MINT, owner: PAYER, uiTokenAmount: { amount: "93" } }],
    payer: PAYER,
  });
  assert.equal(rpcShaped.netDeltaLamports, 5n - 7n);
  assert.throws(() => computeNetBalanceDelta({ accountKeys: [PAYER], preBalances: [], postBalances: [], payer: PAYER }), /match accountKeys/);
});

// =============================================================================
// 8. Zero keys, zero signatures, zero broadcast
// =============================================================================

test("zero keys / zero broadcast: only the two read-only methods are ever touched; flags are fixed", async () => {
  const f = fixture();
  const { result, rpc } = await run(f);
  assert.equal(result.ok, true);
  assert.deepEqual([...rpc.log.accessed].filter((p) => !ALLOWED_RPC_PROPS.has(p)), []);
  assert.equal(rpc.log.forbiddenCalls, 0);
  assert.equal(rpc.log.getMultipleAccounts.length, 1);
  assert.equal(rpc.log.simulateTransaction.length, 1);
  assert.equal(result.broadcastsAttempted, 0);
  assert.equal(result.signaturesCreated, 0);
  assert.equal(result.privateKeysLoaded, 0);
  assert.equal(result.liveBroadcastCapable, false);

  // rejected runs carry the same flags
  const bad = fixture({ computeUnits: 1_400_001n });
  const rejected = await run(bad);
  assert.equal(rejected.result.broadcastsAttempted, 0);
  assert.equal(rejected.result.signaturesCreated, 0);
  assert.equal(rejected.result.privateKeysLoaded, 0);
  assert.equal(rejected.result.rpcCalls.simulateTransaction, 0);
  assert.equal(rejected.rpc.log.accessed.size, 0, "a pre-sim rejection must not even read the RPC client");
});

test("armed environments throw LiveArmViolationError before any verification or RPC access", async () => {
  const f = fixture();
  const rpc = makeRpc();
  for (const bad of ["1", "true", ""]) {
    await assert.rejects(
      verifyUnsignedAtomicBundle({ plan: f.plan, unsignedTx: { message: f.message }, lookupTables: f.lookupTables, rpcClient: rpc.client, env: { SOL_JITO_LIVE_ARMED: bad } }),
      LiveArmViolationError,
    );
  }
  assert.equal(rpc.log.accessed.size, 0);
});

test("a client that lacks the read-only methods is refused (no fallback to raw calls)", async () => {
  const f = fixture();
  const res = await verifyUnsignedAtomicBundle({
    plan: f.plan,
    unsignedTx: { message: f.message },
    lookupTables: f.lookupTables,
    rpcClient: { async call() { throw new Error("must not be used"); }, async sendTransaction() { throw new Error("must not be used"); } },
    env: {},
  });
  assert.equal(res.ok, false);
  assert.equal(res.reason, "RPC_CLIENT_INVALID");
  assert.equal(res.broadcastsAttempted, 0);
});

test("source audit: no key loading, signing, broadcasting, file or env-secret access, zero npm deps", () => {
  const src = fs.readFileSync(MODULE_PATH, "utf8");
  const code = src.replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|[^:])\/\/[^\n]*/g, "$1");

  const imports = [...code.matchAll(/^\s*(?:import|export)[^;]*?from\s+["']([^"']+)["']/gm)].map((m) => m[1]);
  assert.deepEqual(
    imports.sort(),
    ["./jito_tip_engine.mjs", "./lending_liq_scanner.mjs", "./lst_clmm_scanner.mjs", "./sol_rpc_safety.mjs", "node:crypto"].sort(),
  );
  assert.ok(!/\brequire\s*\(/.test(code) && !/\bimport\s*\(/.test(code), "no dynamic imports");

  const forbidden = [
    /\.(sendTransaction|sendRawTransaction|sendBundle|sendEncodedTransaction|requestAirdrop)\s*\(/,
    /\b(Keypair|secretKey|privateKey|PRIVATE_KEY|mnemonic|seedPhrase)\b/i,
    /\bcrypto\.(sign|createSign|createPrivateKey|generateKeyPair|generateKeyPairSync|createSecretKey|createHmac)\b/,
    /\b(readFile|readFileSync|writeFile|writeFileSync|appendFile|createReadStream|openSync)\b/,
    /\bprocess\.env\.[A-Z_]*(KEY|SECRET|TOKEN|SEED|WALLET)/i,
    /\bchild_process\b/,
    /\bfetch\s*\(/,
  ];
  for (const re of forbidden) assert.ok(!re.test(code), `forbidden pattern in verifier source: ${re}`);
  // the only network entry points are the two injected read-only client methods
  const rpcMethods = [...code.matchAll(/client\.(\w+)\(/g)].map((m) => m[1]);
  assert.deepEqual([...new Set(rpcMethods)].sort(), ["getMultipleAccounts", "simulateTransaction"]);
});
