// Wave 58 PR-B9 — Solana live signer, Jito bundle broadcaster and armed sol_jito_bot runtime.
// Every network call goes to test/helpers/fake_solana_network.mjs (unknown URLs throw), so nothing here can broadcast.

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import util from "node:util";
import { fileURLToPath } from "node:url";

import * as S from "../../sol_live_tx_signer.mjs";
import * as B from "../../jito_bundle_broadcaster.mjs";
import * as X from "../../sol_live_executor.mjs";
import * as V from "../../unsigned_tx_verifier.mjs";
import { LiveArmViolationError } from "../../sol_rpc_safety.mjs";
import { SAMPLE_LST_CLMM_OPPORTUNITIES } from "../../lst_clmm_scanner.mjs";
import { loadRunnerConfig, main as solMain, runScanOnce } from "../../sol_jito_runner.mjs";
import {
  FAKE_BLOCK_ENGINE_URL,
  FAKE_FALLBACK_RPC_URL,
  FAKE_RPC_URL,
  createFakeSolanaNetwork,
  lookupTableData,
  pubkeyFor,
  seedFor,
} from "../helpers/fake_solana_network.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const RUNNER = path.resolve(__dirname, "..", "..", "sol_jito_runner.mjs");
const DRIFT = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH";
const ALT_PROGRAM = "AddressLookupTab1e1111111111111111111111111";

function tmp(t, prefix = "w58-sol-") {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

const SIGNER = S.solanaSignerFromSeed(seedFor("sol-operator"));
const PAYER = SIGNER.publicKey;
const WSOL_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: S.WSOL_MINT });
const BLOCKHASH = S.base58Encode(crypto.createHash("sha256").update("w58-recent-blockhash").digest());
const TIP = S.JITO_TIP_ACCOUNTS[3];

/** Spy signer: counts sign() calls so the tests can prove a refusal happened BEFORE signing. */
function spySigner(inner = SIGNER) {
  const spy = {
    calls: 0,
    publicKey: inner.publicKey,
    sign(m) {
      spy.calls += 1;
      return inner.sign(m);
    },
    verify: (m, s) => inner.verify(m, s),
  };
  return spy;
}

function klendAccounts(extra = {}) {
  return {
    lendingMarket: X.KAMINO_MAIN_MARKET,
    lendingMarketAuthority: pubkeyFor("klend-lma"),
    reserve: pubkeyFor("klend-wsol-reserve"),
    reserveLiquidityMint: S.WSOL_MINT,
    reserveLiquiditySupply: pubkeyFor("klend-wsol-supply"),
    userLiquidity: WSOL_ATA,
    reserveLiquidityFeeReceiver: pubkeyFor("klend-wsol-fee"),
    ...extra,
  };
}

function orcaSwapIx(payer = PAYER) {
  return {
    programId: S.ORCA_WHIRLPOOL_PROGRAM_ID,
    accounts: [
      { pubkey: S.SPL_TOKEN_PROGRAM_ID, isSigner: false, isWritable: false },
      { pubkey: payer, isSigner: true, isWritable: false },
      { pubkey: pubkeyFor("whirlpool"), isSigner: false, isWritable: true },
      { pubkey: WSOL_ATA, isSigner: false, isWritable: true },
      { pubkey: pubkeyFor("vault-a"), isSigner: false, isWritable: true },
      { pubkey: pubkeyFor("lst-ata"), isSigner: false, isWritable: true },
      { pubkey: pubkeyFor("vault-b"), isSigner: false, isWritable: true },
      { pubkey: pubkeyFor("tick-0"), isSigner: false, isWritable: true },
      { pubkey: pubkeyFor("oracle"), isSigner: false, isWritable: false },
    ],
    data: Buffer.concat([S.anchorDiscriminator("swap"), Buffer.alloc(34, 7)]).toString("base64"),
  };
}

function flashArbInstructions({ payer = PAYER, middle = [orcaSwapIx(payer)], tipLamports = 25_000n, tipAccount = TIP, setup = [] } = {}) {
  return S.composeFlashArbInstructions({
    payer,
    computeUnitLimit: 600_000n,
    computeUnitPriceMicroLamports: 25_000n,
    flashProvider: "klend",
    borrowLamports: 200_000_000_000n,
    klend: klendAccounts(),
    setupInstructions: setup,
    middleInstructions: middle,
    tip: { account: tipAccount, lamports: tipLamports },
  });
}

const ALT_KEY = pubkeyFor("alt-1");
const ALT_TABLE = { key: ALT_KEY, addresses: [pubkeyFor("whirlpool"), pubkeyFor("vault-a"), pubkeyFor("vault-b"), pubkeyFor("tick-0"), pubkeyFor("oracle"), pubkeyFor("unused-entry")] };

// =============================================================================
// 1. Codecs
// =============================================================================

test("base58: Solana vectors, leading zeros, independent cross-check and strict alphabet", () => {
  assert.equal(S.base58Encode(Buffer.alloc(32)), S.SYSTEM_PROGRAM_ID);
  assert.deepEqual(S.base58Decode(S.SYSTEM_PROGRAM_ID), Buffer.alloc(32));
  assert.equal(S.decodePubkey(S.WSOL_MINT).length, 32);
  for (let n = 0; n < 600; n++) {
    const len = 1 + (n % 80);
    const bytes = crypto.randomBytes(len);
    if (n % 4 === 0) bytes.fill(0, 0, Math.min(3, len));
    const enc = S.base58Encode(bytes);
    assert.equal(enc, V.base58Encode(bytes), "matches the independent BigInt codec in unsigned_tx_verifier.mjs");
    assert.deepEqual(S.base58Decode(enc), bytes);
  }
  for (const bad of ["0", "O", "I", "l", "abc+", ""]) assert.throws(() => S.base58Decode(bad), (e) => e.code === "INVALID_BASE58");
  assert.throws(() => S.decodePubkey("1111"), (e) => e.code === "INVALID_PUBKEY");
});

test("shortvec: exact encodings, full u16 round trip, canonical-only decoding", () => {
  const vectors = [[0, [0]], [127, [0x7f]], [128, [0x80, 0x01]], [16_383, [0xff, 0x7f]], [16_384, [0x80, 0x80, 0x01]], [65_535, [0xff, 0xff, 0x03]]];
  for (const [n, bytes] of vectors) {
    assert.deepEqual([...S.encodeShortVec(n)], bytes);
    assert.deepEqual(S.decodeShortVec(Buffer.from(bytes), 0), { value: n, next: bytes.length });
  }
  for (let n = 0; n <= 0xffff; n += 7) assert.equal(S.decodeShortVec(S.encodeShortVec(n)).value, n);
  assert.throws(() => S.encodeShortVec(65_536), (e) => e.code === "INVALID_SHORTVEC");
  assert.throws(() => S.decodeShortVec(Buffer.from([0x80, 0x00])), (e) => e.code === "INVALID_SHORTVEC");
  assert.throws(() => S.decodeShortVec(Buffer.from([0x80, 0x80, 0x80, 0x01])), (e) => e.code === "INVALID_SHORTVEC");
  assert.throws(() => S.decodeShortVec(Buffer.from([0x80])), (e) => e.code === "TRUNCATED");
});

test("PDA derivation reproduces all 8 public Jito tip accounts (seeds TIP_ACCOUNT_0..7) and ATAs are off-curve", () => {
  const tipPayment = "T1pyyaTNZsKv2WcRAB8oVnk93mLJw2XzjtVYqCsaHqt";
  const derived = Array.from({ length: 8 }, (_, i) => S.findProgramAddress([Buffer.from(`TIP_ACCOUNT_${i}`)], tipPayment).address);
  assert.deepEqual(derived, [...S.JITO_TIP_ACCOUNTS]);
  const ata = S.getAssociatedTokenAddress({ owner: PAYER, mint: S.WSOL_MINT });
  assert.equal(ata, S.getAssociatedTokenAddress({ owner: PAYER, mint: S.WSOL_MINT }));
  assert.equal(S.isOnEd25519Curve(S.decodePubkey(ata)), false);
  assert.notEqual(ata, S.getAssociatedTokenAddress({ owner: PAYER, mint: S.WSOL_MINT, tokenProgram: S.SPL_TOKEN_2022_PROGRAM_ID }));
  for (let i = 0; i < 25; i++) {
    const { publicKey } = crypto.generateKeyPairSync("ed25519");
    assert.equal(S.isOnEd25519Curve(publicKey.export({ format: "der", type: "spki" }).subarray(12)), true);
  }
});

// =============================================================================
// 2. Ed25519 keys
// =============================================================================

test("Ed25519 signer matches RFC 8032 test 1 and round-trips crypto.verify", () => {
  const signer = S.solanaSignerFromSeed(Buffer.from("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60", "hex"));
  assert.equal(signer.publicKeyBytes.toString("hex"), "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a");
  const sig = signer.sign(Buffer.alloc(0));
  assert.equal(
    sig.toString("hex"),
    "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
  );
  const msg = Buffer.from("apex wave 58");
  assert.equal(signer.verify(msg, signer.sign(msg)), true);
  assert.equal(signer.verify(Buffer.from("tampered"), signer.sign(msg)), false);
});

test("keypair loader: JSON-64, base58-64, 32-byte seeds; pubkey mismatch, ambiguity and missing keys fail closed without echoing", () => {
  const seed = seedFor("loader");
  const signer = S.solanaSignerFromSeed(seed);
  const full = Buffer.concat([seed, signer.publicKeyBytes]);
  const forms = [JSON.stringify([...full]), S.base58Encode(full), JSON.stringify([...seed]), S.base58Encode(seed)];
  for (const value of forms) {
    assert.equal(S.loadSolanaKeypair({ env: { APEX_SOL_PRIVATE_KEY: value } }).publicKey, signer.publicKey);
  }
  const wrongPub = Buffer.concat([seed, S.solanaSignerFromSeed(seedFor("other")).publicKeyBytes]);
  const secrets = [JSON.stringify([...wrongPub]), "not-a-key", JSON.stringify([1, 2, 3]), "[300," + "1,".repeat(62) + "1]"];
  const codes = ["KEYPAIR_PUBKEY_MISMATCH", "KEYPAIR_INVALID", "KEYPAIR_INVALID", "KEYPAIR_INVALID"];
  secrets.forEach((value, i) => {
    assert.throws(
      () => S.loadSolanaKeypair({ env: { APEX_SOL_PRIVATE_KEY: value } }),
      (e) => e instanceof S.SolanaKeypairError && e.code === codes[i] && !e.message.includes(value.slice(1, 20)) && !e.message.includes(S.base58Encode(seed)),
    );
  });
  assert.throws(() => S.loadSolanaKeypair({ env: {} }), (e) => e.code === "KEY_MISSING");
  assert.throws(() => S.loadSolanaKeypair({ env: { APEX_SOL_PRIVATE_KEY: forms[0], APEX_SOL_KEYPAIR_FILE: "x.json" } }), (e) => e.code === "KEY_SOURCE_AMBIGUOUS");
  // The signer only ever exposes / prints / serializes its public key.
  const text = `${JSON.stringify(signer)} ${util.inspect(signer)} ${String(signer)} ${Object.keys(signer).join(",")}`;
  assert.ok(text.includes(signer.publicKey));
  assert.ok(!text.includes(seed.toString("hex")) && !text.includes(S.base58Encode(seed)) && !text.includes(S.base58Encode(full)));
});

test("keypair file: regular file only, chmod-600 enforced on POSIX, contents never echoed", (t) => {
  const dir = tmp(t);
  const seed = seedFor("file-key");
  const signer = S.solanaSignerFromSeed(seed);
  const file = path.join(dir, "id.json");
  fs.writeFileSync(file, JSON.stringify([...seed, ...signer.publicKeyBytes]), { mode: 0o600 });
  assert.equal(S.loadSolanaKeypair({ env: { APEX_SOL_KEYPAIR_FILE: file }, platform: "win32" }).publicKey, signer.publicKey);
  const openFs = {
    lstatSync: () => ({ isFile: () => true, isSymbolicLink: () => false, size: 200, mode: 0o100644, uid: 1000 }),
    openSync: () => { throw new Error("must not open"); },
    readFileSync: () => { throw new Error("must not read"); },
  };
  assert.throws(() => S.loadSolanaKeypair({ env: { APEX_SOL_KEYPAIR_FILE: file }, fsImpl: openFs, platform: "linux", uid: 1000 }), (e) => e.code === "KEY_FILE_PERMISSIONS_TOO_OPEN");
  assert.throws(() => S.loadSolanaKeypair({ env: { APEX_SOL_KEYPAIR_FILE: path.join(dir, "missing.json") } }), (e) => e.code === "KEY_FILE_UNREADABLE");
  assert.throws(() => S.loadSolanaKeypair({ env: { APEX_SOL_KEYPAIR_FILE: dir }, platform: "win32" }), (e) => e.code === "KEY_FILE_INVALID");
});

// =============================================================================
// 3. Instruction layouts & Anchor discriminators
// =============================================================================

test("Kamino KLend / MarginFi Anchor discriminators are sha256('global:<name>')[0..8] and match the unsigned verifier", () => {
  const expected = {
    klendFlashBorrowReserveLiquidity: "87e734a70734d4c1",
    klendFlashRepayReserveLiquidity: "b97500cb60f5b4ba",
    marginfiLendingAccountStartFlashloan: "0e8321dc51bab46b",
    marginfiLendingAccountEndFlashloan: "697cc96a9902089c",
    marginfiLendingAccountBorrow: "047e74353005d41f",
    marginfiLendingAccountRepay: "4fd1acb1de33ad97",
  };
  for (const [k, hex] of Object.entries(expected)) assert.equal(S.ANCHOR_DISCRIMINATORS[k].toString("hex"), hex, k);
  assert.ok(S.ANCHOR_DISCRIMINATORS.klendFlashBorrowReserveLiquidity.equals(V.DISCRIMINATORS.klendFlashBorrow));
  assert.ok(S.ANCHOR_DISCRIMINATORS.klendFlashRepayReserveLiquidity.equals(V.DISCRIMINATORS.klendFlashRepay));
  assert.ok(S.ANCHOR_DISCRIMINATORS.marginfiLendingAccountStartFlashloan.equals(V.DISCRIMINATORS.marginfiStartFlashloan));
  assert.ok(S.ANCHOR_DISCRIMINATORS.marginfiLendingAccountEndFlashloan.equals(V.DISCRIMINATORS.marginfiEndFlashloan));
});

test("ComputeBudget, System transfer, in-transaction Jito tip and KLend flash instruction byte layouts", () => {
  assert.equal(S.setComputeUnitLimitIx(600_000n).data.toString("hex"), "02c0270900");
  assert.equal(S.setComputeUnitPriceIx(25_000n).data.toString("hex"), "03a861000000000000");
  assert.throws(() => S.setComputeUnitLimitIx(1_400_001n), (e) => e.code === "INVALID_AMOUNT");
  const tip = S.jitoTipIx({ payer: PAYER, tipAccount: TIP, lamports: 25_000n });
  assert.equal(tip.programId, S.SYSTEM_PROGRAM_ID);
  assert.equal(tip.data.toString("hex"), "02000000a861000000000000");
  assert.deepEqual(tip.keys.map((k) => [k.pubkey, k.isSigner, k.isWritable]), [[PAYER, true, true], [TIP, false, true]]);
  assert.throws(() => S.jitoTipIx({ payer: PAYER, tipAccount: pubkeyFor("not-jito"), lamports: 25_000n }), (e) => e.code === "TIP_ACCOUNT_NOT_VERIFIED");
  assert.throws(() => S.jitoTipIx({ payer: PAYER, tipAccount: TIP, lamports: 999n }), (e) => e.code === "INVALID_AMOUNT");
  const borrow = S.kaminoFlashBorrowIx({ ...klendAccounts(), userTransferAuthority: PAYER, liquidityAmount: 5n });
  assert.equal(borrow.data.length, 16);
  assert.equal(borrow.keys.length, 12);
  assert.deepEqual([borrow.keys[8].pubkey, borrow.keys[9].pubkey, borrow.keys[10].pubkey], [S.KLEND_PROGRAM_ID, S.KLEND_PROGRAM_ID, S.SYSVAR_INSTRUCTIONS_ID]);
  const repay = S.kaminoFlashRepayIx({ ...klendAccounts(), userTransferAuthority: PAYER, liquidityAmount: 5n, borrowInstructionIndex: 2 });
  assert.equal(repay.data.length, 17);
  assert.equal(repay.data[16], 2);
});

// =============================================================================
// 4. v0 VersionedTransaction serialization, signing and parsing
// =============================================================================

test("atomic KLend flash arb: exact v0 header, canonical key order, ALT compression, deterministic txSignature", () => {
  const signed = S.buildSignedV0Transaction({
    signer: SIGNER,
    instructions: flashArbInstructions(),
    recentBlockhash: BLOCKHASH,
    addressLookupTables: [ALT_TABLE],
    layout: "flash_arb",
    expectedTip: { account: TIP, lamports: 25_000n },
  });
  const wire = Buffer.from(signed.base64, "base64");
  // Full wire, including the signature, as captured at bb6db26d.
  assert.equal(crypto.createHash("sha256").update(wire).digest("hex"), "de37d3dc7ecc12ce3a0bb432bbac2d0ac2687568eb4b1851d439ff185814d4d2");
  assert.equal(wire[0], 1, "compact_u16(1) signature count");
  assert.equal(wire.length, signed.serializedBytes);
  assert.ok(wire.length <= 1232);
  assert.equal(S.base58Encode(wire), signed.base58);
  const sig = wire.subarray(1, 65);
  const messageBytes = wire.subarray(65);
  assert.equal(messageBytes[0], 0x80, "v0 prefix");
  assert.equal(signed.txSignature, S.base58Encode(sig));
  const pub = crypto.createPublicKey({ key: Buffer.concat([Buffer.from("302a300506032b6570032100", "hex"), SIGNER.publicKeyBytes]), format: "der", type: "spki" });
  assert.equal(crypto.verify(null, messageBytes, pub, sig), true);

  for (const decoded of [S.decodeV0Transaction(wire), V.decodeV0Transaction(wire)]) {
    const m = decoded.message;
    assert.deepEqual(m.header, { numRequiredSignatures: 1, numReadonlySignedAccounts: 0, numReadonlyUnsignedAccounts: signed.header.numReadonlyUnsignedAccounts });
    assert.equal(m.staticAccountKeys[0], PAYER);
    assert.equal(m.recentBlockhash, BLOCKHASH);
    assert.equal(m.addressTableLookups.length, 1);
    assert.equal(m.addressTableLookups[0].accountKey, ALT_KEY);
    assert.deepEqual(m.addressTableLookups[0].writableIndexes, [0, 1, 2, 3]);
    assert.deepEqual(m.addressTableLookups[0].readonlyIndexes, [4]);
    assert.equal(m.compiledInstructions.length, 6);
    for (const ix of m.compiledInstructions) assert.ok(ix.programIdIndex < m.staticAccountKeys.length, "program ids are static");
    // Canonical order: [writable signers][readonly signers][writable non-signers][readonly non-signers].
    const ro = m.header.numReadonlyUnsignedAccounts;
    const writableStatic = m.staticAccountKeys.slice(1, m.staticAccountKeys.length - ro);
    assert.ok(writableStatic.includes(TIP) && writableStatic.includes(WSOL_ATA));
    assert.ok(m.staticAccountKeys.slice(-ro).includes(S.KLEND_PROGRAM_ID));
    assert.ok(!m.staticAccountKeys.includes(pubkeyFor("whirlpool")), "ALT-loaded accounts are not static");
    const tipIx = m.compiledInstructions[5];
    assert.equal(m.staticAccountKeys[tipIx.programIdIndex], S.SYSTEM_PROGRAM_ID);
    assert.equal(m.staticAccountKeys[tipIx.accountKeyIndexes[1]], TIP, "the Jito tip account stays a static key");
    assert.equal(tipIx.data.readBigUInt64LE(4), 25_000n);
    const repay = m.compiledInstructions[4];
    assert.equal(repay.data[16], 2, "repay borrow_instruction_index points at instruction #2");
  }
  const verified = S.verifySignedV0Transaction(signed.base64);
  assert.equal(verified.ok, true);
  assert.equal(verified.txSignature, signed.txSignature);
  // Ed25519 is deterministic: the same message gives the same pre-send txSignature.
  const again = S.buildSignedV0Transaction({ signer: SIGNER, instructions: flashArbInstructions(), recentBlockhash: BLOCKHASH, addressLookupTables: [ALT_TABLE], layout: "flash_arb" });
  assert.equal(again.txSignature, signed.txSignature);
  assert.equal(signed.analysis.flashProvider, "klend");
  assert.equal(signed.analysis.tipIndex, 5);
});

test("signed wire base58 is enumerable and encodes only once, on first access", (t) => {
  // The base58 codec uses Math.floor for sizing and digit conversion. Start counting
  // after signature verification to isolate wire and signature encoding from compilation.
  const floor = Math.floor;
  let floorCalls = 0;
  Math.floor = (value) => {
    floorCalls += 1;
    return floor(value);
  };
  t.after(() => { Math.floor = floor; });
  const signer = {
    publicKey: PAYER,
    sign: (message) => SIGNER.sign(message),
    verify(message, signature) {
      const ok = SIGNER.verify(message, signature);
      floorCalls = 0;
      return ok;
    },
  };
  const signed = S.buildSignedV0Transaction({ signer, instructions: flashArbInstructions(), recentBlockhash: BLOCKHASH });
  const eagerCalls = floorCalls;
  const wire = Buffer.from(signed.base64, "base64");
  floorCalls = 0;
  assert.equal(signed.txSignature, S.base58Encode(wire.subarray(1, 65)));
  assert.equal(eagerCalls, floorCalls, "only the signature is encoded eagerly");

  const expected = S.base58Encode(wire);
  floorCalls = 0;
  assert.equal(Object.isFrozen(signed), true);
  assert.ok(Object.keys(signed).includes("base58"));
  assert.equal(floorCalls, 0);
  const { base58 } = { ...signed };
  assert.equal(base58, expected);
  assert.ok(floorCalls > 0);
  floorCalls = 0;
  assert.equal(signed.base58, expected);
  assert.equal(floorCalls, 0);
});

test("cross-check: the same KLend envelope passes the independent Lane A unsigned verifier's pre-sim invariants", () => {
  const instructions = flashArbInstructions();
  const message = S.compileV0Message({ payer: PAYER, instructions, recentBlockhash: BLOCKHASH, addressLookupTables: [ALT_TABLE] });
  const unsigned = Buffer.concat([S.encodeShortVec(1), Buffer.alloc(64), S.serializeV0Message(message)]);
  const res = V.verifyPreSimInvariants({
    plan: {
      computeUnits: 600_000n,
      microLamportsPerCu: 25_000n,
      borrowLamports: 200_000_000_000n,
      flashFeeLamports: 0n,
      tipLamports: 25_000n,
      minProfitLamports: 50_000n,
      flashProvider: "klend",
      payer: PAYER,
      tipAccount: TIP,
      wsolAccounts: [WSOL_ATA],
    },
    unsignedTx: { bytes: unsigned },
    lookupTables: [ALT_TABLE],
  });
  assert.equal(res.ok, true, JSON.stringify(res.violations));
});

test("MarginFi start(end_index) / borrow / repay / end envelope builds, and a wrong end_index is refused", () => {
  const mfiAccount = pubkeyFor("mfi-account");
  const borrowAccounts = [
    { pubkey: pubkeyFor("mfi-group"), isSigner: false, isWritable: false },
    { pubkey: mfiAccount, isSigner: false, isWritable: true },
    { pubkey: PAYER, isSigner: true, isWritable: false },
    { pubkey: pubkeyFor("mfi-bank"), isSigner: false, isWritable: true },
    { pubkey: WSOL_ATA, isSigner: false, isWritable: true },
    { pubkey: pubkeyFor("mfi-vault-auth"), isSigner: false, isWritable: true },
    { pubkey: pubkeyFor("mfi-vault"), isSigner: false, isWritable: true },
    { pubkey: S.SPL_TOKEN_PROGRAM_ID, isSigner: false, isWritable: false },
  ];
  const instructions = S.composeFlashArbInstructions({
    payer: PAYER,
    computeUnitLimit: 700_000n,
    flashProvider: "marginfi",
    borrowLamports: 10_000_000_000n,
    marginfi: { marginfiAccount: mfiAccount, borrowAccounts, repayAccounts: borrowAccounts.filter((_, i) => i !== 5), endRemainingAccounts: [{ pubkey: pubkeyFor("mfi-bank") }, { pubkey: pubkeyFor("mfi-oracle") }] },
    middleInstructions: [orcaSwapIx()],
    tip: { account: TIP, lamports: 10_000n },
  });
  const signed = S.buildSignedV0Transaction({ signer: SIGNER, instructions, recentBlockhash: BLOCKHASH, layout: "flash_arb" });
  assert.equal(signed.analysis.flashProvider, "marginfi");
  const start = instructions[2];
  assert.equal(start.data.readBigUInt64LE(8), 6n, "end_index = position of lending_account_end_flashloan");
  const bad = [...instructions];
  bad[2] = S.marginfiStartFlashloanIx({ marginfiAccount: mfiAccount, authority: PAYER, endIndex: 5 });
  assert.throws(() => S.buildSignedV0Transaction({ signer: SIGNER, instructions: bad, recentBlockhash: BLOCKHASH, layout: "flash_arb" }), (e) => e.code === "FLASH_BORROW_INDEX_MISMATCH");
});

// =============================================================================
// 5. Hard Line 5: Drift permanently blocked BEFORE signing
// =============================================================================

test("Hard Line 5: Drift in a program id, account, ALT key, unreferenced ALT entry, data or label refuses BEFORE signing", () => {
  const driftSwap = { ...orcaSwapIx(), programId: DRIFT };
  const driftAccount = orcaSwapIx();
  driftAccount.accounts = [...driftAccount.accounts, { pubkey: DRIFT, isSigner: false, isWritable: false }];
  const driftData = orcaSwapIx();
  driftData.data = Buffer.concat([S.anchorDiscriminator("swap"), S.decodePubkey(DRIFT)]).toString("base64");
  const cases = [
    () => ({ instructions: flashArbInstructions({ middle: [driftSwap] }) }),
    () => ({ instructions: flashArbInstructions({ middle: [driftAccount] }) }),
    () => ({ instructions: flashArbInstructions({ middle: [driftData] }) }),
    () => ({ instructions: flashArbInstructions(), addressLookupTables: [{ key: DRIFT, addresses: [pubkeyFor("whirlpool")] }] }),
    () => ({ instructions: flashArbInstructions(), addressLookupTables: [{ key: ALT_KEY, addresses: [pubkeyFor("whirlpool"), DRIFT] }] }),
    () => ({ instructions: flashArbInstructions(), labels: ["drift_v2"] }),
  ];
  for (const make of cases) {
    const spy = spySigner();
    assert.throws(
      () => S.buildSignedV0Transaction({ signer: spy, recentBlockhash: BLOCKHASH, layout: "flash_arb", ...make() }),
      (e) => e.code === "BLOCKED_PROTOCOL_DRIFT",
    );
    assert.equal(spy.calls, 0, "nothing was signed");
  }
  assert.throws(() => S.normalizeInstruction(driftSwap), S.DriftBlockedError);
  assert.throws(() => S.assertNoDrift({ labels: ["Drift Protocol"] }), S.DriftBlockedError);
});

test("atomic envelope refusals: tip placement, double tips, budget prefix, foreign signers, programs, flash pairing, drains, size", () => {
  const base = flashArbInstructions();
  const build = (instructions, extra = {}) => S.buildSignedV0Transaction({ signer: SIGNER, instructions, recentBlockhash: BLOCKHASH, layout: "flash_arb", ...extra });
  const tipIx = base[base.length - 1];
  const swap = S.normalizeInstruction(orcaSwapIx());
  const expect = (instructions, code, extra) => assert.throws(() => build(instructions, extra), (e) => e.code === code, code);
  expect([...base.slice(0, -2), tipIx, base[base.length - 2]], "TIP_NOT_LAST");
  expect([...base.slice(0, 3), tipIx, ...base.slice(3)], "MULTIPLE_TIPS");
  expect([base[0], base[2], base[1], ...base.slice(3)], "COMPUTE_BUDGET_NOT_LEADING");
  const foreign = orcaSwapIx();
  foreign.accounts[2] = { pubkey: pubkeyFor("someone-else"), isSigner: true, isWritable: true };
  expect(flashArbInstructions({ middle: [foreign] }), "FOREIGN_SIGNER_REQUIRED");
  expect(flashArbInstructions({ middle: [{ ...orcaSwapIx(), programId: pubkeyFor("unknown-program") }] }), "UNALLOWLISTED_PROGRAM");
  const wrongIndex = [...base];
  wrongIndex[4] = S.kaminoFlashRepayIx({ ...klendAccounts(), userTransferAuthority: PAYER, liquidityAmount: 200_000_000_000n, borrowInstructionIndex: 1 });
  expect(wrongIndex, "FLASH_BORROW_INDEX_MISMATCH");
  const shortRepay = [...base];
  shortRepay[4] = S.kaminoFlashRepayIx({ ...klendAccounts(), userTransferAuthority: PAYER, liquidityAmount: 1n, borrowInstructionIndex: 2 });
  expect(shortRepay, "FLASH_AMOUNT_MISMATCH");
  expect([base[0], base[1], swap, base[base.length - 1]], "FLASH_SEQUENCE_INVALID");
  const drain = S.systemTransferIx({ from: PAYER, to: pubkeyFor("attacker"), lamports: 1n });
  expect(flashArbInstructions({ setup: [drain] }), "SYSTEM_TRANSFER_FORBIDDEN");
  expect(flashArbInstructions({ tipLamports: 25_000n }), "TIP_AMOUNT_MISMATCH", { expectedTip: { lamports: 30_000n } });
  expect(base, "PRIORITY_FEE_ABOVE_CAP", { maxPriorityFeeLamports: 1_000n });
  const fat = Array.from({ length: 12 }, () => ({ ...orcaSwapIx(), data: Buffer.alloc(200, 1).toString("base64") }));
  expect(flashArbInstructions({ middle: fat }), "TX_TOO_LARGE");
  assert.throws(() => S.composeSwapInstructions({ payer: PAYER, computeUnitLimit: 1n, swapInstructions: [], tip: { account: TIP, lamports: 1_000n } }), (e) => e.code === "NO_SWAP_INSTRUCTIONS");
});

// =============================================================================
// 6. Arming, environments, endpoints
// =============================================================================

test("arming: unset / '0' disarmed (default), '1' armed, anything else refuses; scanners get a keyless, disarmed env", () => {
  assert.equal(B.readLiveArmFlag({}, "SOL_JITO_LIVE_ARMED"), false);
  assert.equal(B.readLiveArmFlag({ SOL_JITO_LIVE_ARMED: "0" }, "SOL_JITO_LIVE_ARMED"), false);
  assert.equal(B.readLiveArmFlag({ SOL_JITO_LIVE_ARMED: "1" }, "SOL_JITO_LIVE_ARMED"), true);
  for (const bad of ["true", "yes", "", " 1", "1 ", "2"]) {
    assert.throws(() => B.readLiveArmFlag({ SOL_JITO_LIVE_ARMED: bad }, "SOL_JITO_LIVE_ARMED"), LiveArmViolationError);
  }
  const scanner = B.deriveScannerEnv({
    SOL_JITO_LIVE_ARMED: "1",
    MEME_JITO_LIVE_ARMED: "1",
    APEX_SOL_PRIVATE_KEY: "[1,2,3]",
    APEX_SOL_KEYPAIR_FILE: "/secure/id.json",
    SOL_JITO_AUTH_UUID: "uuid-value",
    OTHER_MNEMONIC: "words",
    SOL_RPC_PRIMARY_URL: "https://rpc.example",
  });
  assert.deepEqual(scanner, { SOL_JITO_LIVE_ARMED: "0", MEME_JITO_LIVE_ARMED: "0", SOL_RPC_PRIMARY_URL: "https://rpc.example" });
  assert.ok(Object.isFrozen(scanner));
});

test("live endpoints: https only, no embedded credentials, Jito regions resolve to /api/v1/bundles", () => {
  assert.deepEqual(B.parseHttpsEndpoints("https://a.example/rpc, https://a.example/rpc"), ["https://a.example/rpc"]);
  for (const bad of ["http://rpc.example", "https://user:pass@rpc.example", "https://rpc.example/#frag", "ftp://rpc.example"]) {
    assert.throws(() => B.parseHttpsEndpoints([bad]), (e) => e instanceof RangeError && !e.message.includes("pass@"));
  }
  assert.deepEqual(B.resolveBlockEngineUrls({ regions: "frankfurt,ny" }), [
    "https://frankfurt.mainnet.block-engine.jito.wtf/api/v1/bundles",
    "https://ny.mainnet.block-engine.jito.wtf/api/v1/bundles",
  ]);
  assert.deepEqual(Object.keys(B.JITO_BLOCK_ENGINE_REGIONS).sort(), ["amsterdam", "frankfurt", "mainnet", "ny", "slc", "tokyo"]);
  assert.throws(() => B.resolveBlockEngineUrls({ regions: "mars" }), RangeError);
  assert.ok(!B.LIVE_RPC_METHODS.has("sendTransaction"), "live RPC can never sendTransaction: bundles only");
});

test("Block Engine client: sendBundle wire format + x-jito-auth, 429 failover, ambiguous timeout is UNKNOWN (no resend), RPC error is REJECTED", async () => {
  const seen = [];
  const mk = (handler) => async (url, init) => {
    const body = JSON.parse(init.body);
    seen.push({ url, body, headers: init.headers });
    return handler(url, body);
  };
  const ok = (id, result) => new Response(JSON.stringify({ jsonrpc: "2.0", id, result }), { status: 200 });
  // W65: a real signed tx paid by our signer (the client now refuses unreadable bytes and bundles with no leg of ours)
  const txMsg = Buffer.concat([Buffer.from([1, 0, 0, 1]), S.base58Decode(PAYER), Buffer.alloc(32, 9), Buffer.from([0])]);
  const tx = Buffer.concat([Buffer.from([1]), Buffer.from(SIGNER.sign(txMsg)), txMsg]).toString("base64");
  let client = B.createJitoBlockEngineClient({
    ourSigner: PAYER,
    urls: ["https://frankfurt.mainnet.block-engine.jito.wtf", "https://ny.mainnet.block-engine.jito.wtf"],
    authUuid: "0f2b5c1e-1111-4222-8333-944455556666",
    fetchImpl: mk((url, body) => (url.includes("frankfurt") ? new Response("{}", { status: 429, headers: { "retry-after": "2" } }) : ok(body.id, "ab".repeat(32)))),
  });
  const sent = await client.sendBundle([tx]);
  assert.equal(sent.status, "SENT");
  assert.equal(sent.bundleId, "ab".repeat(32));
  assert.equal(seen.length, 2);
  assert.equal(seen[1].url, "https://ny.mainnet.block-engine.jito.wtf/api/v1/bundles");
  assert.deepEqual(seen[1].body.params, [[tx], { encoding: "base64" }]);
  assert.equal(seen[1].body.method, "sendBundle");
  assert.equal(seen[1].headers["x-jito-auth"], "0f2b5c1e-1111-4222-8333-944455556666");
  assert.ok(!JSON.stringify(client.redactedUrls).includes("0f2b5c1e"));

  seen.length = 0;
  client = B.createJitoBlockEngineClient({
    ourSigner: PAYER,
    urls: ["https://frankfurt.mainnet.block-engine.jito.wtf", "https://ny.mainnet.block-engine.jito.wtf"],
    fetchImpl: mk(() => {
      throw Object.assign(new Error("The operation was aborted"), { name: "AbortError" });
    }),
  });
  assert.equal((await client.sendBundle([tx])).status, "UNKNOWN");
  assert.equal(seen.length, 1, "an ambiguous failure is never re-sent to another region");

  client = B.createJitoBlockEngineClient({
    ourSigner: PAYER,
    urls: ["https://frankfurt.mainnet.block-engine.jito.wtf"],
    fetchImpl: mk((url, body) => new Response(JSON.stringify({ jsonrpc: "2.0", id: body.id, error: { code: -32602, message: "bundle rejected" } }), { status: 200 })),
  });
  assert.equal((await client.sendBundle([tx])).status, "REJECTED");
  await assert.rejects(() => client.sendBundle(Array(6).fill(tx)), RangeError);
});

// =============================================================================
// 7. Signer lock, halts, gas telemetry, journal
// =============================================================================

test("exclusive signer lock state/paper/.signer_lock_sol_<pubkey>.lock: held refuses, dead holder reaped via .reap, corrupt refuses", (t) => {
  const dir = tmp(t);
  const file = B.signerLockPath(PAYER, dir);
  assert.equal(path.basename(file), `.signer_lock_sol_${PAYER}.lock`);
  assert.equal(path.dirname(B.DEFAULT_SIGNER_LOCK_DIR).endsWith(path.join("state")), true);
  const a = B.acquireSolSignerLock({ pubkey: PAYER, dir });
  assert.equal(a.ok, true);
  const b = B.acquireSolSignerLock({ pubkey: PAYER, dir, pid: process.pid + 99_999, isAlive: () => true });
  assert.equal(b.ok, false);
  assert.match(b.reason, /SIGNER_LOCK_HELD/);
  assert.equal(a.release(), true);
  assert.equal(fs.existsSync(file), false);
  fs.writeFileSync(file, JSON.stringify({ pid: 4_000_001 }));
  const c = B.acquireSolSignerLock({ pubkey: PAYER, dir, isAlive: (pid) => pid !== 4_000_001 });
  assert.equal(c.ok, true, c.reason);
  assert.equal(fs.existsSync(`${file}.reap`), false, "the .reap guard is cleaned up");
  c.release();
  fs.writeFileSync(file, "{not json");
  assert.match(B.acquireSolSignerLock({ pubkey: PAYER, dir }).reason, /SIGNER_LOCK_CORRUPT/);
});

test("halts are fail-closed: GLOBAL_HALT or HALT present, or any stat error other than ENOENT, means halted", (t) => {
  const dir = tmp(t);
  const paths = B.defaultHaltPaths({ stateDir: path.join(dir, "sol_jito_bot"), globalHaltFile: path.join(dir, "GLOBAL_HALT") });
  assert.deepEqual(B.readHaltState(paths), { halted: false, reasons: [] });
  fs.writeFileSync(path.join(dir, "GLOBAL_HALT"), "");
  assert.equal(B.readHaltState(paths).halted, true);
  const eacces = { statSync: () => { throw Object.assign(new Error("denied"), { code: "EACCES" }); } };
  assert.deepEqual(B.readHaltState(["/x/HALT"], { fsImpl: eacces }), { halted: true, reasons: ["HALT_UNREADABLE_EACCES"] });
});

test("gas telemetry: exact lamports string + gasObservedAtMs only while fresh (<= 30 s); unread or stale omits both", async () => {
  let now = 1_800_000_000_000;
  let reads = 0;
  const gas = B.createSolGasTelemetry({ rpc: { getBalance: async () => { reads += 1; return { lamports: 9_007_199_254_740_993n }; } }, pubkey: PAYER, nowFn: () => now });
  let f = gas.fields();
  assert.equal(f.gasFresh, false);
  assert.ok(!("gas_balance_base_units" in f) && !("gasObservedAtMs" in f));
  await gas.refresh();
  f = gas.fields();
  assert.equal(f.gas_balance_base_units, "9007199254740993", "exact beyond 2^53");
  assert.equal(f.gasObservedAtMs, now);
  assert.equal(f.gasFloorBreached, false);
  now += 30_001;
  f = gas.fields();
  assert.ok(!("gas_balance_base_units" in f) && !("gasObservedAtMs" in f) && f.gasFresh === false);
  assert.equal(reads, 1);
});

test("pre-send journal: durable file per signature, never re-recorded, corrupt journal refuses to load, I3 intent status", (t) => {
  const dir = tmp(t);
  const j = B.createPreSendJournal({ dir });
  const sig = S.base58Encode(crypto.randomBytes(64));
  j.recordSigned({ txSignature: sig, intentKey: "intent-a", txBase64: "AQ==", recentBlockhash: BLOCKHASH, lastValidBlockHeight: 100n, layout: "flash_arb" });
  assert.equal(JSON.parse(fs.readFileSync(path.join(dir, `${sig}.json`), "utf8")).state, "SIGNED_PRE_SEND");
  assert.throws(() => j.recordSigned({ txSignature: sig, intentKey: "intent-a", txBase64: "AQ==", recentBlockhash: BLOCKHASH, lastValidBlockHeight: 100n }), (e) => e.code === "ALREADY_JOURNALED");
  assert.deepEqual(j.intentStatus("intent-a", 90n), { landed: false, possiblyLandable: true, attempts: 1 });
  assert.equal(j.intentStatus("intent-a", 100n + B.EXPIRY_SAFETY_BLOCKS).possiblyLandable, true);
  // Lookup-first invariant (I3): passing lastValidBlockHeight + 32 does NOT make an unreconciled entry retryable;
  // it stays possiblyLandable until reconcile() finalizes it (LANDED / FAILED_ONCHAIN / EXPIRED).
  assert.equal(j.intentStatus("intent-a", 101n + B.EXPIRY_SAFETY_BLOCKS).possiblyLandable, true);
  j.markSent(sig, { bundleId: "ab".repeat(32), endpoint: "https://x/***" });
  j.markLanded(sig, { slot: "5" });
  assert.deepEqual(j.intentStatus("intent-a", 0n), { landed: true, possiblyLandable: false, attempts: 1 });
  const sigExp = S.base58Encode(crypto.randomBytes(64));
  j.recordSigned({ txSignature: sigExp, intentKey: "intent-exp", txBase64: "AQ==", recentBlockhash: BLOCKHASH, lastValidBlockHeight: 100n, layout: "flash_arb" });
  assert.equal(j.intentStatus("intent-exp").possiblyLandable, true);
  j.markExpired(sigExp, { finalizedBlockHeight: "101" });
  assert.deepEqual(j.intentStatus("intent-exp"), { landed: false, possiblyLandable: false, attempts: 1 });
  const reopened = B.createPreSendJournal({ dir });
  assert.equal(reopened.get(sig).state, "LANDED");
  fs.writeFileSync(path.join(dir, "stray.tmp"), "partial");
  fs.writeFileSync(path.join(dir, `${S.base58Encode(crypto.randomBytes(64))}.json`), "{torn");
  assert.throws(() => B.createPreSendJournal({ dir }), (e) => e.code === "JOURNAL_CORRUPT");
  assert.equal(fs.existsSync(path.join(dir, "stray.tmp")), false);
});

// =============================================================================
// 8. The live pipeline against a fake mainnet
// =============================================================================

function fakeMainnet({ simulateOverride = null, ...rest } = {}) {
  const net = createFakeSolanaNetwork({
    simulate: (ctx) => {
      if (simulateOverride) return simulateOverride(ctx);
      const post = new Map(ctx.pre);
      const payer = ctx.pre.get(PAYER);
      const tipIx = ctx.tx.message.compiledInstructions.at(-1);
      const tip = tipIx.data.readBigUInt64LE(4);
      post.set(PAYER, { ...payer, lamports: payer.lamports - tip - 20_000n });
      post.set(WSOL_ATA, { lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: tokenData(tip + 1_000_000n) });
      return { post, unitsConsumed: 310_000 };
    },
    ...rest,
  });
  net.setAccount(PAYER, { lamports: 5_000_000_000n });
  net.setAccount(ALT_KEY, { lamports: 1n, owner: ALT_PROGRAM, data: lookupTableData(ALT_TABLE.addresses) });
  return net;
}

function tokenData(amount) {
  const buf = Buffer.alloc(165);
  S.decodePubkey(S.WSOL_MINT).copy(buf, 0);
  S.decodePubkey(PAYER).copy(buf, 32);
  buf.writeBigUInt64LE(amount, 64);
  buf[108] = 1;
  return buf;
}

async function makeExecutor(t, net, { signer = SIGNER, haltDir = null, journalDir = null, margin = 20n } = {}) {
  const dir = journalDir ?? tmp(t);
  const lockDir = tmp(t);
  const rpc = B.createLiveSolanaRpcClient({ rpcUrls: [FAKE_RPC_URL, FAKE_FALLBACK_RPC_URL], fetchImpl: net.fetch });
  const blockEngine = B.createJitoBlockEngineClient({ urls: [FAKE_BLOCK_ENGINE_URL], fetchImpl: net.fetch });
  const gas = B.createSolGasTelemetry({ rpc, pubkey: signer.publicKey });
  const cache = (await import("../../blockhash_leader_cache.mjs")).createBlockhashLeaderCache({ rpc, env: { SOL_JITO_LIVE_ARMED: "0" }, commitment: "confirmed" });
  const lock = B.acquireSolSignerLock({ pubkey: signer.publicKey, dir: lockDir });
  t.after(() => lock.release());
  const journal = B.createPreSendJournal({ dir });
  const haltPaths = haltDir ? [path.join(haltDir, "GLOBAL_HALT"), path.join(haltDir, "HALT")] : [];
  const executor = B.createLiveBundleExecutor({ armed: true, signer, signerLock: lock, rpc, blockEngine, journal, haltPaths, gas, blockhashSource: cache, minBlockHeightMargin: margin, pickTipAccount: () => TIP });
  return { executor, journal, dir, rpc, cache };
}

function arbSubmission({ intentKey = "intent-arb-1", minProfit = 50_000n } = {}) {
  return {
    intentKey,
    layout: "flash_arb",
    simAddresses: X.writableAccountsOf(flashArbInstructions()),
    requiredLamports: 30_000n,
    guard: X.flashArbNetBalanceGuard({ payer: PAYER, wsolAta: WSOL_ATA, minProfitLamports: minProfit }),
    buildInstructions: async ({ payer, tipAccount }) => ({
      instructions: flashArbInstructions({ payer, tipAccount }),
      addressLookupTables: [ALT_TABLE],
      expectedTip: { account: tipAccount, lamports: 25_000n },
    }),
  };
}

test("pipeline: fresh blockhash -> sign -> simulate(sigVerify) -> net guard -> durable journal BEFORE sendBundle -> one bundle -> LANDED", async (t) => {
  let journalAtSend = null;
  let journalDir = null;
  const net = fakeMainnet({
    onSendBundle: (rec) => {
      journalAtSend = JSON.parse(fs.readFileSync(path.join(journalDir, `${rec.sigs[0]}.json`), "utf8"));
    },
  });
  const ex = await makeExecutor(t, net);
  journalDir = ex.dir;
  const res = await ex.executor.submit(arbSubmission());
  assert.equal(res.ok, true, JSON.stringify(res));
  assert.equal(res.status, "SENT");
  assert.equal(journalAtSend?.state, "SIGNED_PRE_SEND", "the pre-send journal was fsynced and renamed before the bundle left");
  assert.equal(journalAtSend.txSignature, res.txSignature);
  assert.equal(net.calls.sentBundles.length, 1);
  assert.deepEqual(net.calls.sentBundles[0].opts, { encoding: "base64" });
  const sim = net.calls.rpc.find((c) => c.method === "simulateTransaction");
  assert.equal(sim.params[1].sigVerify, true);
  assert.equal(sim.params[1].replaceRecentBlockhash, false);
  const methods = net.rpcMethods();
  assert.ok(methods.indexOf("simulateTransaction") < methods.length, "simulated");
  assert.equal(S.verifySignedV0Transaction(net.calls.sentBundles[0].txs[0]).txSignature, res.txSignature);
  assert.equal(ex.journal.get(res.txSignature).state, "SENT");
  assert.deepEqual(res.guard, { lamportsDelta: "-45000", wsolDelta: "1025000", feeLamports: "20000", netLamports: "980000" });
  net.land(res.txSignature);
  const rec = await ex.executor.reconcile();
  assert.equal(rec.landed, 1);
  assert.equal(ex.journal.get(res.txSignature).state, "LANDED");
});

test("restart: lookup first, never blindly resend (in-flight and landed intents), expiry needs finalized height", async (t) => {
  const net = fakeMainnet();
  const first = await makeExecutor(t, net);
  const sent = await first.executor.submit(arbSubmission({ intentKey: "intent-restart" }));
  assert.equal(sent.status, "SENT");
  // A fresh process over the same journal (signer lock released by the old one in this test).
  const second = await makeExecutor(t, net, { journalDir: first.dir });
  const again = await second.executor.submit(arbSubmission({ intentKey: "intent-restart" }));
  assert.equal(again.ok, false);
  assert.equal(again.reason, "INTENT_IN_FLIGHT");
  assert.equal(net.calls.sentBundles.length, 1, "no second bundle");
  // Not found + finalized height past lastValidBlockHeight -> EXPIRED -> a new attempt is allowed.
  net.state.finalizedBlockHeight = net.state.lastValidBlockHeight + 1n;
  net.state.blockHeight = net.state.lastValidBlockHeight + 40n;
  const rec = await second.executor.reconcile();
  assert.equal(rec.expired, 1);
  assert.equal(second.journal.get(sent.txSignature).state, "EXPIRED");
  net.state.lastValidBlockHeight += 300n;
  net.state.blockhash = S.base58Encode(crypto.createHash("sha256").update("w58-next-blockhash").digest());
  await second.cache.refreshBlockhash();
  const retry = await second.executor.submit(arbSubmission({ intentKey: "intent-restart" }));
  assert.equal(retry.status, "SENT");
  assert.notEqual(retry.txSignature, sent.txSignature);
  net.land(retry.txSignature);
  await second.executor.reconcile();
  const after = await second.executor.submit(arbSubmission({ intentKey: "intent-restart" }));
  assert.equal(after.reason, "INTENT_ALREADY_LANDED");
  assert.equal(net.calls.sentBundles.length, 2);
});

test("fail closed before signing: GLOBAL_HALT, stale / expiring blockhash, gas below floor; fail closed before sending: sim error, guard", async (t) => {
  // GLOBAL_HALT
  const haltDir = tmp(t);
  fs.writeFileSync(path.join(haltDir, "GLOBAL_HALT"), "");
  let net = fakeMainnet();
  const spy = spySigner();
  let ex = await makeExecutor(t, net, { signer: spy, haltDir });
  let r = await ex.executor.submit(arbSubmission());
  assert.equal(r.reason, "HALTED");
  assert.equal(spy.calls, 0);
  // Reductions are never blocked by a halt (reduce-only passes the halt gate and the floor).
  const reduce = await ex.executor.submit({ ...arbSubmission({ intentKey: "reduce" }), reduceOnly: true });
  assert.equal(reduce.ok, true, JSON.stringify(reduce));
  // lastValidBlockHeight too close
  net = fakeMainnet();
  net.state.lastValidBlockHeight = net.state.blockHeight + 5n;
  const spy2 = spySigner();
  ex = await makeExecutor(t, net, { signer: spy2 });
  r = await ex.executor.submit(arbSubmission());
  assert.equal(r.reason, "BLOCKHASH_EXPIRY_MARGIN");
  assert.equal(spy2.calls, 0);
  // expired blockhash
  net.state.blockHeight = net.state.lastValidBlockHeight + 1n;
  await ex.cache.refreshBlockhash();
  r = await ex.executor.submit(arbSubmission());
  assert.equal(r.reason, "BLOCKHASH_EXPIRED");
  // gas below floor (0.5 SOL)
  net = fakeMainnet();
  net.setAccount(PAYER, { lamports: 400_000_000n });
  const spy3 = spySigner();
  ex = await makeExecutor(t, net, { signer: spy3 });
  r = await ex.executor.submit(arbSubmission());
  assert.equal(r.reason, "GAS_BELOW_FLOOR");
  assert.equal(spy3.calls, 0);
  // simulation error: signed, never journaled, never sent
  net = fakeMainnet({ simulateOverride: () => ({ err: { InstructionError: [4, { Custom: 6017 }] } }) });
  ex = await makeExecutor(t, net);
  r = await ex.executor.submit(arbSubmission());
  assert.equal(r.reason, "SIM_ERR");
  assert.equal(net.calls.sentBundles.length, 0);
  assert.equal(ex.journal.list().length, 0);
  // compute above the declared limit
  net = fakeMainnet({ simulateOverride: (ctx) => ({ post: ctx.pre, unitsConsumed: 600_001 }) });
  ex = await makeExecutor(t, net);
  assert.equal((await ex.executor.submit(arbSubmission())).reason, "SIM_UNITS_ABOVE_LIMIT");
  // net-balance guard (profit below the floor)
  net = fakeMainnet();
  ex = await makeExecutor(t, net);
  r = await ex.executor.submit(arbSubmission({ minProfit: 10_000_000n }));
  assert.match(r.reason, /NET_BELOW_MIN_PROFIT/);
  assert.equal(net.calls.sentBundles.length, 0);
});

test("lookup-first: unreconciled entry past lastValidBlockHeight + 32 is never resent before reconcile(); runCycle reconciles first", async (t) => {
  const net = fakeMainnet();
  const first = await makeExecutor(t, net);
  const sent = await first.executor.submit(arbSubmission({ intentKey: "intent-lookup-first" }));
  assert.equal(sent.status, "SENT");
  assert.equal(net.calls.sentBundles.length, 1);

  // Advance chain far past lastValidBlockHeight + EXPIRY_SAFETY_BLOCKS (without calling reconcile yet) and refresh blockhash.
  const oldLastValid = net.state.lastValidBlockHeight;
  net.state.blockHeight = oldLastValid + B.EXPIRY_SAFETY_BLOCKS + 50n;
  net.state.finalizedBlockHeight = oldLastValid + B.EXPIRY_SAFETY_BLOCKS + 50n;
  net.state.lastValidBlockHeight = net.state.blockHeight + 200n;
  net.state.blockhash = S.base58Encode(crypto.createHash("sha256").update("w58-lookup-first-bh2").digest());

  // Restart over the same journal: even though block height is way past expiry, an unreconciled entry MUST NOT be resent
  // until reconcile() calls getSignatureStatuses(..., { searchTransactionHistory: true }).
  const second = await makeExecutor(t, net, { journalDir: first.dir });
  const beforeReconcile = await second.executor.submit(arbSubmission({ intentKey: "intent-lookup-first" }));
  assert.equal(beforeReconcile.ok, false);
  assert.equal(beforeReconcile.reason, "INTENT_IN_FLIGHT");
  assert.equal(net.calls.sentBundles.length, 1, "unreconciled entry is never resent past lastValidBlockHeight + 32");

  // Suppose the earlier tx HAD actually landed before crash: reconcile() discovers LANDED via getSignatureStatuses.
  net.land(sent.txSignature, { confirmationStatus: "finalized" });
  const rec = await second.executor.reconcile();
  assert.equal(rec.landed, 1);
  assert.equal(second.journal.get(sent.txSignature).state, "LANDED");
  const statusCall = net.calls.rpc.find((c) => c.method === "getSignatureStatuses");
  assert.equal(statusCall.params[1].searchTransactionHistory, true);
  const afterLanded = await second.executor.submit(arbSubmission({ intentKey: "intent-lookup-first" }));
  assert.equal(afterLanded.reason, "INTENT_ALREADY_LANDED");
  assert.equal(net.calls.sentBundles.length, 1);

  // Also verify sol_live_executor.runCycle() reconciles pending journal entries BEFORE submitting candidates.
  const dir = tmp(t);
  const net2 = fakeMainnet();
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: dir });
  const rt1 = await X.createSolLiveRuntime({ env: armedEnv(), cfg, fetchImpl: net2.fetch, signerLockDir: tmp(t), haltPaths: [] });
  const cand = { ...lstWithExecution(), executable: true, netProfitLamports: 1_000_000n, jito: { optimalTipLamports: 25_000n } };
  const c1 = await rt1.runCycle({ candidates: [cand], jitoConfig: { minProfitLamports: 50_000n } });
  assert.equal(c1.results[0].status, "SENT");
  const priorSig = c1.results[0].txSignature;
  rt1.release();

  // Chain moves past old lastValidBlockHeight and prior tx actually landed; new runtime's runCycle must reconcile FIRST
  // and refuse to double-submit.
  net2.state.blockHeight = net2.state.lastValidBlockHeight + 60n;
  net2.state.finalizedBlockHeight = net2.state.blockHeight;
  net2.state.lastValidBlockHeight = net2.state.blockHeight + 200n;
  net2.state.blockhash = S.base58Encode(crypto.createHash("sha256").update("w58-runcycle-bh2").digest());
  net2.land(priorSig, { confirmationStatus: "confirmed" });

  const rt2 = await X.createSolLiveRuntime({ env: armedEnv(), cfg, fetchImpl: net2.fetch, signerLockDir: tmp(t), haltPaths: [] });
  t.after(() => rt2.release());
  const rpcBefore = net2.calls.rpc.length;
  const c2 = await rt2.runCycle({ candidates: [cand], jitoConfig: { minProfitLamports: 50_000n } });
  const cycleRpc = net2.calls.rpc.slice(rpcBefore).map((c) => c.method);
  assert.ok(cycleRpc.includes("getSignatureStatuses"), "runCycle queried getSignatureStatuses before submission");
  assert.equal(rt2.journal.get(priorSig).state, "LANDED");
  assert.equal(c2.results[0].reason, "INTENT_ALREADY_LANDED");
  assert.equal(net2.calls.sentBundles.length, 1, "runCycle never double-broadcasts a landed prior entry");
});

test("concurrency: overlapping submit() calls for the same intentKey serialize and broadcast strictly one bundle", async (t) => {
  const net = fakeMainnet();
  const dir = tmp(t);
  const lockDir = tmp(t);
  const rpc = B.createLiveSolanaRpcClient({ rpcUrls: [FAKE_RPC_URL, FAKE_FALLBACK_RPC_URL], fetchImpl: net.fetch });
  const blockEngine = B.createJitoBlockEngineClient({ urls: [FAKE_BLOCK_ENGINE_URL], fetchImpl: net.fetch });
  const gas = B.createSolGasTelemetry({ rpc, pubkey: SIGNER.publicKey });
  const cache = (await import("../../blockhash_leader_cache.mjs")).createBlockhashLeaderCache({ rpc, env: { SOL_JITO_LIVE_ARMED: "0" }, commitment: "confirmed" });
  const lock = B.acquireSolSignerLock({ pubkey: SIGNER.publicKey, dir: lockDir });
  t.after(() => lock.release());
  const journal = B.createPreSendJournal({ dir });
  let tipIdx = 0;
  // Different tip account per call ensures distinct wire bytes / txSignatures if two calls ever raced.
  const executor = B.createLiveBundleExecutor({
    armed: true,
    signer: SIGNER,
    signerLock: lock,
    rpc,
    blockEngine,
    journal,
    haltPaths: [],
    gas,
    blockhashSource: cache,
    pickTipAccount: (tips) => tips[tipIdx++ % tips.length],
  });
  const slowSub = () => ({
    ...arbSubmission({ intentKey: "intent-race-1" }),
    buildInstructions: async ({ payer, tipAccount }) => {
      await new Promise((resolve) => setTimeout(resolve, 25));
      return {
        instructions: flashArbInstructions({ payer, tipAccount }),
        addressLookupTables: [ALT_TABLE],
        expectedTip: { account: tipAccount, lamports: 25_000n },
      };
    },
  });
  const [r1, r2] = await Promise.all([executor.submit(slowSub()), executor.submit(slowSub())]);
  const outcomes = [r1, r2];
  assert.equal(outcomes.filter((r) => r.ok && r.status === "SENT").length, 1, JSON.stringify(outcomes));
  assert.equal(outcomes.filter((r) => !r.ok && r.reason === "INTENT_IN_FLIGHT").length, 1, JSON.stringify(outcomes));
  assert.equal(journal.list().length, 1, "strictly one journal entry");
  assert.equal(net.calls.sentBundles.length, 1, "strictly one bundle sent");
});

test("reconcile: processed status stays pending (never finalizes), confirmed/finalized finalize, malformed getSignatureStatuses stays pending", async (t) => {
  const net = fakeMainnet();
  let overrideStatuses = undefined;
  const wrappedFetch = async (url, init) => {
    if (overrideStatuses !== undefined && typeof init?.body === "string") {
      const body = JSON.parse(init.body);
      if (body.method === "getSignatureStatuses") {
        return new Response(JSON.stringify({ jsonrpc: "2.0", id: body.id, result: { context: { slot: 310000102 }, value: overrideStatuses } }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
    }
    return net.fetch(url, init);
  };
  const ex = await makeExecutor(t, { ...net, fetch: wrappedFetch });
  const sent = await ex.executor.submit(arbSubmission({ intentKey: "intent-proc-1" }));
  assert.equal(sent.status, "SENT");

  // Advance finalized height past lastValidBlockHeight to prove neither "processed" nor malformed responses falsely mark EXPIRED.
  net.state.finalizedBlockHeight = net.state.lastValidBlockHeight + 5n;

  // 1. "processed" (ok) must stay pending — ~3-5% Solana fork/orphan risk.
  net.land(sent.txSignature, { confirmationStatus: "processed" });
  let rec = await ex.executor.reconcile();
  assert.equal(rec.landed, 0);
  assert.equal(rec.expired, 0);
  assert.equal(rec.stillPending, 1);
  assert.equal(ex.journal.get(sent.txSignature).state, "SENT");

  // 2. "processed" (err) must also stay pending — never trip FAILED_ONCHAIN from an unconfirmed slot.
  net.land(sent.txSignature, { err: { InstructionError: [0, "Custom"] }, confirmationStatus: "processed" });
  rec = await ex.executor.reconcile();
  assert.equal(rec.failedOnchain, 0);
  assert.equal(rec.stillPending, 1);
  assert.equal(ex.journal.get(sent.txSignature).state, "SENT");

  // 3. Truncated or non-array getSignatureStatuses res.value must stay pending (NEVER falsely EXPIRED!).
  for (const bad of [[], null, "not-an-array"]) {
    overrideStatuses = bad;
    rec = await ex.executor.reconcile();
    assert.equal(rec.expired, 0);
    assert.equal(rec.stillPending, 1);
    assert.ok(rec.error, "malformed response surfaces an error");
    assert.equal(ex.journal.get(sent.txSignature).state, "SENT");
  }
  overrideStatuses = undefined;

  // 4. "confirmed" finalizes cleanly to LANDED.
  net.land(sent.txSignature, { confirmationStatus: "confirmed" });
  rec = await ex.executor.reconcile();
  assert.equal(rec.landed, 1);
  assert.equal(ex.journal.get(sent.txSignature).state, "LANDED");

  // 5. "finalized" finalizes cleanly to LANDED as well.
  net.state.blockHeight = net.state.lastValidBlockHeight + 10n;
  net.state.lastValidBlockHeight = net.state.blockHeight + 200n;
  net.state.blockhash = S.base58Encode(crypto.createHash("sha256").update("w58-finalized-bh").digest());
  await ex.cache.refreshBlockhash();
  const sent2 = await ex.executor.submit(arbSubmission({ intentKey: "intent-final-2" }));
  assert.equal(sent2.status, "SENT");
  net.land(sent2.txSignature, { confirmationStatus: "finalized" });
  rec = await ex.executor.reconcile();
  assert.equal(rec.landed, 1);
  assert.equal(ex.journal.get(sent2.txSignature).state, "LANDED");
});

// =============================================================================
// 9. Armed runtime + runner
// =============================================================================

function armedEnv(extra = {}) {
  const seed = seedFor("sol-operator");
  return {
    SOL_JITO_LIVE_ARMED: "1",
    APEX_SOL_PRIVATE_KEY: JSON.stringify([...seed, ...SIGNER.publicKeyBytes]),
    SOL_RPC_PRIMARY_URL: FAKE_RPC_URL,
    SOL_RPC_FALLBACK_URL: FAKE_FALLBACK_RPC_URL,
    SOL_JITO_BLOCK_ENGINE_REGIONS: "frankfurt",
    SOL_JITO_KLEND_FLASH_FEE_BPS: "0",
    ...extra,
  };
}

function orcaExactInData(inAmount, minOut, aToB = 1) {
  const args = Buffer.alloc(34);
  args.writeBigUInt64LE(inAmount, 0);
  args.writeBigUInt64LE(minOut, 8);
  args[32] = 1;
  args[33] = aToB;
  return Buffer.concat([S.anchorDiscriminator("swap"), args]).toString("base64");
}

function lstWithExecution() {
  const sample = SAMPLE_LST_CLMM_OPPORTUNITIES[0];
  const borrow = BigInt(sample.borrowSolLamports);
  const baseIx = orcaSwapIx();
  // Funded by the flash borrow in WSOL_ATA (index 3) and settling back into WSOL_ATA (index 5) so the single-swap fixture
  // satisfies per-account flash funding while keeping the 6-instruction program sequence unchanged.
  const accounts = baseIx.accounts.map((a, i) => (i === 5 ? { ...a, pubkey: WSOL_ATA } : a));
  return {
    ...sample,
    execution: {
      flashProvider: "klend",
      borrowLamports: String(sample.borrowSolLamports),
      klend: klendAccounts({ userLiquidity: undefined }),
      // R-219: exact-in swap funded by the flash borrow with an on-chain minimum-out above the profit floor.
      middleInstructions: [{ ...baseIx, accounts, data: orcaExactInData(borrow, borrow + 1_000_000_000n, 1) }],
      addressLookupTableAddresses: [ALT_KEY],
    },
  };
}

test("armed preflight refuses cleanly: missing key, http RPC, missing Block Engine, GLOBAL_HALT, wrong genesis, low balance, unverified tips", async (t) => {
  const cfgFor = (dir) => loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: dir });
  const run = async (env, netOptions = {}, extra = {}) => {
    const dir = tmp(t);
    const lockDir = tmp(t);
    const net = fakeMainnet(netOptions);
    if (extra.balance !== undefined) net.setAccount(PAYER, { lamports: extra.balance });
    try {
      await X.createSolLiveRuntime({ env, cfg: cfgFor(dir), fetchImpl: net.fetch, signerLockDir: lockDir, haltPaths: extra.haltPaths ?? [] });
      return { ok: true };
    } catch (err) {
      assert.equal(fs.readdirSync(lockDir).filter((f) => f.endsWith(".lock")).length, 0, "the signer lock is always released on refusal");
      return { ok: false, problems: err.problems ?? [err.message], net };
    }
  };
  const { APEX_SOL_PRIVATE_KEY: _drop, ...noKey } = armedEnv();
  assert.match((await run(noKey)).problems.join(), /KEYPAIR_REFUSED \(KEY_MISSING\)/);
  assert.match((await run(armedEnv({ SOL_RPC_PRIMARY_URL: "http://rpc.fake-solana.test/" }))).problems.join(), /SOL_RPC_URL_INVALID/);
  assert.match((await run(armedEnv({ SOL_JITO_BLOCK_ENGINE_REGIONS: "" }))).problems.join(), /JITO_BLOCK_ENGINE_URL_REQUIRED/);
  const haltDir = tmp(t);
  fs.writeFileSync(path.join(haltDir, "GLOBAL_HALT"), "");
  assert.match((await run(armedEnv(), {}, { haltPaths: [path.join(haltDir, "GLOBAL_HALT")] })).problems.join(), /HALTED/);
  assert.match((await run(armedEnv(), { genesisHash: "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG" })).problems.join(), /GENESIS_NOT_MAINNET/);
  assert.match((await run(armedEnv(), {}, { balance: 100n })).problems.join(), /GAS_BELOW_FLOOR/);
  assert.match((await run(armedEnv(), { tipAccounts: [pubkeyFor("rogue-tip")] })).problems.join(), /TIP_ACCOUNTS_UNVERIFIED/);
  const key = armedEnv().APEX_SOL_PRIVATE_KEY;
  for (const res of [await run(noKey), await run(armedEnv({ SOL_RPC_PRIMARY_URL: "http://x" }))]) {
    assert.ok(!res.problems.join().includes(key.slice(1, 30)), "key material never appears in a refusal");
  }
});

test("armed runScanOnce: executable LST candidate -> atomic KLend flash v0 tx -> Jito sendBundle; status carries mode + gas telemetry", async (t) => {
  const dir = tmp(t);
  const net = fakeMainnet();
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: dir });
  const runtime = await X.createSolLiveRuntime({ env: armedEnv(), cfg, fetchImpl: net.fetch, signerLockDir: tmp(t), haltPaths: [] });
  t.after(() => runtime.release());
  const scannerEnv = B.deriveScannerEnv(armedEnv());
  const readOnly = (await import("../../sol_rpc_safety.mjs")).createSolanaReadOnlyRpcClient({
    rpcUrls: [FAKE_RPC_URL, FAKE_FALLBACK_RPC_URL],
    env: scannerEnv,
    fetchImpl: net.fetch,
  });
  const res = await runScanOnce({ env: scannerEnv, config: cfg, rpcClient: readOnly, live: runtime, obligations: [], lstOpportunities: [lstWithExecution(), SAMPLE_LST_CLMM_OPPORTUNITIES[1]] });
  assert.equal(res.status.mode, "LIVE_ARMED_ATOMIC");
  assert.equal(res.status.liveArmed, true);
  assert.equal(res.status.liveBroadcastCapable, true);
  assert.equal(res.status.broadcastsAttempted, 1);
  assert.equal(net.calls.sentBundles.length, 1);
  assert.equal(res.liveCycle.submitted, 1);
  assert.equal(res.liveCycle.results[0].status, "SENT");
  assert.equal(res.status.gas_balance_base_units, "5000000000");
  assert.ok(Number.isSafeInteger(res.status.gasObservedAtMs));
  assert.equal(res.status.live.signerLock, "HELD");
  const onDisk = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
  assert.equal(onDisk.gas_balance_base_units, "5000000000");
  assert.equal(onDisk.mode, "LIVE_ARMED_ATOMIC");
  assert.ok(!JSON.stringify(onDisk).includes(armedEnv().APEX_SOL_PRIVATE_KEY.slice(1, 40)));
  const tx = S.decodeV0Transaction(net.calls.sentBundles[0].txs[0]);
  const programs = tx.message.compiledInstructions.map((ix) => tx.message.staticAccountKeys[ix.programIdIndex]);
  assert.deepEqual(programs, [S.COMPUTE_BUDGET_PROGRAM_ID, S.COMPUTE_BUDGET_PROGRAM_ID, S.KLEND_PROGRAM_ID, S.ORCA_WHIRLPOOL_PROGRAM_ID, S.KLEND_PROGRAM_ID, S.SYSTEM_PROGRAM_ID]);
  assert.ok(!programs.includes(DRIFT));
});

test("armed main(): ambiguous flag and offline modes exit 2 before I/O; full --once cycle runs with process.env armed", async (t) => {
  const dir = tmp(t);
  const errs = [];
  for (const env of [{ SOL_JITO_LIVE_ARMED: "true" }, { SOL_JITO_LIVE_ARMED: "1" }]) {
    const r = await solMain(["--sample", "--state-dir", dir], env, { stderr: (s) => errs.push(s) });
    assert.equal(r.exitCode, 2);
  }
  assert.equal(fs.readdirSync(dir).length, 0, "nothing written");
  process.exitCode = 0;
  // Full armed --once cycle in-process with process.env itself armed: any scanner reading process.env would throw.
  const prev = process.env.SOL_JITO_LIVE_ARMED;
  process.env.SOL_JITO_LIVE_ARMED = "1";
  t.after(() => {
    if (prev === undefined) delete process.env.SOL_JITO_LIVE_ARMED;
    else process.env.SOL_JITO_LIVE_ARMED = prev;
  });
  const net = fakeMainnet();
  const out = [];
  const lockDir = tmp(t);
  const res = await solMain(["--once", "--state-dir", dir], armedEnv(), {
    fetchImpl: net.fetch,
    signerLockDir: lockDir,
    haltPaths: [],
    lstOpportunities: [lstWithExecution()],
    stdout: (s) => out.push(s),
    stderr: (s) => out.push(s),
  });
  assert.equal(res.ok, true, out.join(""));
  assert.equal(res.status.mode, "LIVE_ARMED_ATOMIC");
  assert.equal(net.calls.sentBundles.length, 1);
  assert.equal(fs.readdirSync(lockDir).filter((f) => f.endsWith(".lock")).length, 0, "lock released after --once");
  process.exitCode = 0;
});

test("CLI (spawned): armed without a key exits 2 with no key material and no state; disarmed default never loads a key", (t) => {
  const dir = tmp(t);
  const secret = JSON.stringify([...seedFor("cli-secret"), ...S.solanaSignerFromSeed(seedFor("cli-secret")).publicKeyBytes]);
  const armed = spawnSync(process.execPath, [RUNNER, "--once", "--state-dir", dir], {
    env: { ...process.env, SOL_JITO_LIVE_ARMED: "1", SOL_RPC_PRIMARY_URL: "http://127.0.0.1:9/", APEX_SOL_PRIVATE_KEY: secret },
    encoding: "utf8",
    timeout: 60_000,
  });
  assert.equal(armed.status, 2);
  assert.match(armed.stderr, /ARMED PREFLIGHT REFUSED \(SOL_JITO_LIVE_ARMED=1\)/);
  assert.ok(!armed.stderr.includes(secret.slice(1, 30)) && !armed.stdout.includes(secret.slice(1, 30)));
  assert.equal(fs.existsSync(path.join(dir, "keeper_status.json")), false);
  // Disarmed (default): a present key is never read, signing modules are never constructed, nothing broadcast.
  const sample = spawnSync(process.execPath, [RUNNER, "--sample", "--state-dir", dir], {
    env: { ...process.env, SOL_JITO_LIVE_ARMED: "0", APEX_SOL_PRIVATE_KEY: "this-is-not-a-key" },
    encoding: "utf8",
    timeout: 60_000,
  });
  assert.equal(sample.status, 0, sample.stderr);
  const st = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
  assert.equal(st.mode, "DISARMED_DRY_RUN_ONLY");
  assert.equal(st.liveArmed, false);
  assert.equal(st.broadcastsAttempted, 0);
  assert.ok(!("gas_balance_base_units" in st));
});

test("env.example ships every live flag disarmed and documents the armed knobs", () => {
  const text = fs.readFileSync(path.resolve(__dirname, "..", "..", "env.example"), "utf8");
  assert.match(text, /^SOL_JITO_LIVE_ARMED=0$/m);
  assert.ok(!/^\s*(?:export\s+)?[A-Z0-9_]*_ARMED\s*=\s*['"]?(?:1|true)/im.test(text));
  for (const k of ["APEX_SOL_KEYPAIR_FILE", "SOL_JITO_BLOCK_ENGINE_REGIONS", "SOL_JITO_OPPORTUNITY_FILE", "SOL_JITO_MIN_SOL_BALANCE_LAMPORTS"]) assert.ok(text.includes(k), k);
});
