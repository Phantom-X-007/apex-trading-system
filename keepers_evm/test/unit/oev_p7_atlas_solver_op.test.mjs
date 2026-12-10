// OEV P7: Atlas v1.6.4 SolverOperation builder + EIP-712 digest + gated signing (keepers_evm/atlas_solver_op.mjs). Offline.
// solverOp.data carries ApexOevSolver's own EIP-712 SolverAuth (merged #843 round 2), signed by the same dedicated Atlas key.
// Golden vectors (test/fixtures/atlas_solver_op_golden_2026-12-10.json): the op #843's Base fork test signs and real Atlas
// executes on the fork (digest == the real AtlasVerification.getSolverPayload, usedAuth set) and ops built from #838's
// captured auctions (cross-checked with ethers 6 and live read-only getSolverPayload). Keys are throwaway: keccak256 of a
// public test string. Run: node --test keepers_evm/test/unit/oev_p7_atlas_solver_op.test.mjs
import { after, test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  ATLAS_SIGN_ENV, AUTH_TTL_MAX_SEC, AUTH_TTL_SEC, SOLVER_AUTH_TYPE, SOLVER_AUTH_TYPEHASH, SOLVER_OP_FIELDS, SOLVER_OP_REFUSAL as R,
  SOLVER_OP_TYPE, SOLVER_TYPEHASH, V3_PLAN_SELECTORS, atlasDomain, atlasSigningGate, buildAtlasResultQuery, buildSolverOperation,
  createValidUntilIssuer, encodeSolverOpData, loadAtlasSolverSigner, signSolverOperation, solverAuthDigest, solverAuthDomain, solverOpDigest,
} from "../../atlas_solver_op.mjs";
import { REFUSAL as P6, buildResultQuery, parseAtlasFrame, queryAtlasResult } from "../../atlas_svr_client.mjs";
import { createSigner, hexToBytes, keccak256Hex, recoverAddress, toChecksumAddress, utf8Bytes } from "../../evm_live_signer.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const MODULE_PATH = path.join(HERE, "..", "..", "atlas_solver_op.mjs");
const G = JSON.parse(fs.readFileSync(path.join(HERE, "..", "fixtures", "atlas_solver_op_golden_2026-12-10.json"), "utf8"));
const CAPTURE = fs.readFileSync(path.join(HERE, "..", "fixtures", "atlas_svr_capture_2026-12-09.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l));
const SUB = parseAtlasFrame(CAPTURE[0].raw).subscriptionId;
const auctionAt = (line) => parseAtlasFrame(CAPTURE[line].raw, { subscriptionId: SUB });
const keyOf = (seed) => keccak256Hex(utf8Bytes(seed));
const ARMED = Object.freeze({ KEEPER_ATLAS_SIGN_ARMED: "1", KEEPER_LIVE_ARMED: "1" });
const ZERO = "0x0000000000000000000000000000000000000000";
const big = (o) => ({ ...o, value: BigInt(o.value), gas: BigInt(o.gas), maxFeePerGas: BigInt(o.maxFeePerGas), deadline: BigInt(o.deadline), bidAmount: BigInt(o.bidAmount) });
const fixed = (v) => () => v;                         // a stub validUntil issuer (golden replays)

// #843's round-trip op: the plan, the SolverAuth fields and the final solverOpData it carried
const F = G.fork843;
const F843 = big(F.op);
const EE = F.auth.executionEnvironment;
const PLAN = Object.freeze({ executorCalldata: F.plan.execData, minNetProfit: BigInt(F.plan.minNetProfit), gas: 1_500_000n });
const BID = Object.freeze({ bidToken: ZERO, bidAmount: 10n ** 15n });
const NOW = BigInt(G.capture838.nowSec);
// Signing takes only a handle from the dedicated-key loader, so the throwaway test keys live in 0600 files of a temp dir
const KEY_DIR = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-p7-keys-"));
after(() => fs.rmSync(KEY_DIR, { recursive: true, force: true }));
const putKey = (dir, name, seed) => { const f = path.join(dir, name); fs.writeFileSync(f, `${keyOf(seed)}\n`, { mode: 0o600 }); return f; };
/** { env, signer } for the dedicated Atlas key `seed`, loaded through loadAtlasSolverSigner. */
const loadAtlas = (seed, extraEnv = {}) => {
  const env = { ...ARMED, KEEPER_ATLAS_SOLVER_PRIVATE_KEY_FILE: putKey(KEY_DIR, `${keccak256Hex(utf8Bytes(seed)).slice(2, 14)}.key`, seed), ...extraEnv };
  const r = loadAtlasSolverSigner(env);
  assert.equal(r.ok, true, r.code);
  return { env, signer: r.signer };
};
const TEST = loadAtlas(G.capture838.signerKeySeed);
const TEST_SIGNER = TEST.signer;                      // a loader handle: { address } only
const base = (over = {}) => buildSolverOperation({ auction: auctionAt(1), plan: PLAN, bid: BID, from: TEST_SIGNER.address, solver: F843.solver,
  executionEnvironment: EE, maxBid: BID.bidAmount, nowSec: NOW, validUntilIssuer: createValidUntilIssuer(), ...over });
const sign = (b, over = {}) => signSolverOperation(b, { signer: TEST_SIGNER, chainId: 8453, nowSec: NOW, env: TEST.env, maxBid: b?.op?.bidAmount, ...over });
/** A `built` re-made with consistent data and digests from the exported hash functions: what a caller could hand the signer. */
const forge = (b, opOver = {}, authOver = {}) => {
  const auth = { ...b.auth, ...authOver };
  const op = { ...b.op, data: encodeSolverOpData(auth), ...opOver };
  return { ...b, auth, op, authDigest: solverAuthDigest(auth, { chainId: b.chainId, solver: op.solver }), digest: solverOpDigest(op, { chainId: b.chainId }).digest };
};
const rsOf = (sigHex) => ({ r: BigInt(`0x${sigHex.slice(2, 66)}`), s: BigInt(`0x${sigHex.slice(66, 130)}`), yParity: hexToBytes(sigHex)[64] - 27 });
/** Flip the case of the first letter in an EIP-55 address: same bytes, wrong checksum. */
const badChecksum = (a) => { const i = [...a].findIndex((c, k) => k > 1 && /[a-fA-F]/.test(c)); return a.slice(0, i) + (a[i] === a[i].toUpperCase() ? a[i].toLowerCase() : a[i].toUpperCase()) + a.slice(i + 1); };

test("typehashes, field order and domains are exactly Atlas v1.6.4 and ApexOevSolver.sol", () => {
  assert.equal(SOLVER_TYPEHASH, "0x57d8655e41f8b345d65e4e5aad590481b56d0ebc5b7a589653f3f46f30ba3076");
  const struct = "from:address to:address value:uint256 gas:uint256 maxFeePerGas:uint256 deadline:uint256 solver:address "
    + "control:address userOpHash:bytes32 bidToken:address bidAmount:uint256 data:bytes"; // `bytes signature` is not hashed
  assert.equal(SOLVER_OP_FIELDS.map(([n, t]) => `${n}:${t}`).join(" "), struct);
  assert.equal(SOLVER_OP_TYPE, `SolverOperation(${SOLVER_OP_FIELDS.map(([n, t]) => `${t} ${n}`).join(",")})`);
  assert.deepEqual(atlasDomain(8453), { name: "AtlasVerification", version: "1.6.4", chainId: 8453, verifyingContract: "0x6e1886aEca75160BAa5610B7c1D3a895198C61cf" });
  assert.deepEqual(atlasDomain(42161), { name: "AtlasVerification", version: "1.6.4", chainId: 42161, verifyingContract: "0xAC116AbB948E26B023c9C4815ab001845Fbf54fF" });
  assert.equal(atlasDomain(56), null);
  // contracts/ApexOevSolver.sol SOLVER_AUTH_TYPEHASH string and domainSeparator() ("ApexOevSolver", "1", chainid, this)
  const sol = fs.readFileSync(path.join(HERE, "..", "..", "..", "contracts", "ApexOevSolver.sol"), "utf8");
  assert.ok(sol.includes(`"${SOLVER_AUTH_TYPE}"`), "SOLVER_AUTH_TYPEHASH type string");
  assert.ok(sol.includes('keccak256("ApexOevSolver"), keccak256("1"), block.chainid, address(this)'), "domain");
  assert.equal(SOLVER_AUTH_TYPEHASH, keccak256Hex(utf8Bytes(SOLVER_AUTH_TYPE)));
  assert.deepEqual(solverAuthDomain(8453, F843.solver.toLowerCase()), { name: "ApexOevSolver", version: "1", chainId: 8453, verifyingContract: F843.solver });
  assert.equal(V3_PLAN_SELECTORS.length, 4);
  assert.ok(V3_PLAN_SELECTORS.includes(PLAN.executorCalldata.slice(0, 10)), "the fork plan is executeFlashSteps");
});

test("golden #843 (Base fork, executed by real Atlas): SolverAuth digest + signature, data bytes, Atlas digest + signature", () => {
  assert.deepEqual([F.executed, F.success, F.usedAuthAfter], [true, true, true], "the fork run executed this op and consumed its auth");
  const auth = { executionEnvironment: EE, bidToken: ZERO, maxBid: BigInt(F.auth.maxBid), execData: PLAN.executorCalldata, minNetProfit: PLAN.minNetProfit,
    validUntil: BigInt(F.auth.validUntil) };
  assert.equal(solverAuthDigest(auth, { chainId: 8453, solver: F843.solver }), F.authDigest);
  assert.equal(encodeSolverOpData(auth, F.authSignature), F843.data, "abi.encode(bytes, uint256, uint256, uint256, bytes)");
  const { signature, ...op } = F843;
  assert.equal(solverOpDigest(op, { chainId: 8453 }).digest, F.digest, "== AtlasVerification.getSolverPayload on the fork");
  // the builder + signer reproduce the same bytes from an auction carrying the recorded user op's fields
  const auction = { ...auctionAt(1), userOpHash: op.userOpHash, maxFeePerGas: op.maxFeePerGas, deadline: op.deadline };
  const fork = loadAtlas(F.signerKeySeed);
  assert.equal(fork.signer.address, op.from);
  // The fork test's golden validUntil is (fork block time + 600); our bound is now < validUntil <= now + 120, so both the
  // build and the signing clock sit 60 s before it. The signed bytes do not depend on the clock: same golden bytes.
  const now = auth.validUntil - 60n;
  const b = buildSolverOperation({ auction, plan: PLAN, bid: { bidToken: ZERO, bidAmount: op.bidAmount }, from: op.from, solver: op.solver,
    executionEnvironment: EE, maxBid: op.bidAmount, nowSec: now, validUntilIssuer: fixed(auth.validUntil) });
  assert.equal(b.ok, true, b.code);
  assert.deepEqual([b.authSigned, b.authDigest, b.op.data], [false, F.authDigest, encodeSolverOpData(auth)], "built unsigned: empty auth signature");
  assert.notEqual(b.digest, F.digest, "the unsigned op is not the one that gets signed");
  const signAt = (nowSec) => signSolverOperation(b, { signer: fork.signer, chainId: 8453, nowSec, maxBid: op.bidAmount, env: fork.env, auction });
  assert.equal(signAt(auth.validUntil - 600n).code, R.AUTH_TTL_TOO_LONG, "the fork harness's own clock is outside the 120 s bound");
  const s = signAt(now);
  assert.equal(s.ok, true, s.code);
  assert.equal(s.authSignature, F.authSignature, "same RFC 6979 auth signature ethers produced in the fork test");
  assert.equal(s.authDigest, F.authDigest);
  assert.deepEqual(s.op, { ...op, signature }, "same op, data and Atlas signature");
  assert.equal(s.digest, F.digest);
});

test("golden #838 capture: Base and Arbitrum ops match ethers / live getSolverPayload digests and signatures", () => {
  assert.equal(TEST_SIGNER.address, G.capture838.signer);
  for (const v of G.capture838.vectors) {
    const a = auctionAt(v.line);
    assert.equal(a.ok, true);
    assert.deepEqual([a.chainId, a.auctionId], [v.chainId, v.auctionId]);
    const b = base({ auction: a, bid: { bidToken: ZERO, bidAmount: BigInt(G.capture838.bidAmount) }, validUntilIssuer: fixed(BigInt(G.capture838.validUntil)) });
    assert.equal(b.ok, true, b.code);
    assert.deepEqual([b.chainId, b.auctionId, b.authDigest], [v.chainId, v.auctionId, v.authDigest]);
    assert.deepEqual([b.op.to.toLowerCase(), b.op.control.toLowerCase(), b.op.userOpHash, b.op.maxFeePerGas, b.op.deadline, b.op.value],
      [a.atlas, a.control, a.userOpHash, a.maxFeePerGas, a.deadline, 0n]);
    const s = sign(b, { chainId: v.chainId });
    assert.equal(s.ok, true, s.code);
    assert.deepEqual([s.authSignature, keccak256Hex(hexToBytes(s.op.data)), s.digest, s.op.signature], [v.authSignature, v.dataKeccak, v.digest, v.signature]);
    const { data, ...rest } = s.op;
    assert.deepEqual(big(v.op), big(rest));
    for (const [digest, sigHex] of [[s.digest, s.op.signature], [s.authDigest, s.authSignature]]) {
      const rs = rsOf(sigHex);
      assert.equal(recoverAddress(hexToBytes(digest), rs), TEST_SIGNER.address);
      assert.ok(rs.s <= 0x7FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF5D576E7357A4501DDFE92F46681B20A0n && [27, 28].includes(hexToBytes(sigHex)[64]), "low-s, v 27/28");
    }
  }
});

test("flags at 0: builds and hashes the op and its SolverAuth, but never signs and never reads a key", () => {
  const b = base();
  assert.equal(b.ok, true);
  assert.match(b.digest, /^0x[0-9a-f]{64}$/);
  assert.match(b.authDigest, /^0x[0-9a-f]{64}$/);
  assert.equal(b.authSigned, false);
  assert.equal(b.op.data, encodeSolverOpData(b.auth, "0x"), "the auth signature slot is empty");
  const untouchable = new Proxy({}, { get() { throw new Error("key I/O while disarmed"); } });
  const spy = { address: TEST_SIGNER.address, signDigest() { throw new Error("signed while disarmed"); } };
  for (const env of [{}, { KEEPER_ATLAS_SIGN_ARMED: "0", KEEPER_LIVE_ARMED: "0" }, { KEEPER_ATLAS_SIGN_ARMED: "1" }, { KEEPER_LIVE_ARMED: "1" },
    { KEEPER_ATLAS_SIGN_ARMED: "1", KEEPER_LIVE_ARMED: "0", KEEPER_ATLAS_SOLVER_PRIVATE_KEY_FILE: "/nonexistent" }]) {
    const s = sign(b, { signer: spy, env });
    assert.deepEqual([s.ok, s.code, s.op, s.authSignature], [false, R.NOT_ARMED, undefined, undefined]);
    assert.equal(loadAtlasSolverSigner(env, { fsImpl: untouchable }).code, R.NOT_ARMED);
  }
  for (const v of ["yes", "true", " 1", "2"]) assert.equal(atlasSigningGate({ ...ARMED, KEEPER_ATLAS_SIGN_ARMED: v }).code, R.BAD_FLAG);
  assert.equal(atlasSigningGate({ ...ARMED, KEEPER_LIVE_ARMED: "on" }).code, R.BAD_FLAG);
  assert.deepEqual(ATLAS_SIGN_ENV, { signArmed: "KEEPER_ATLAS_SIGN_ARMED", liveArmed: "KEEPER_LIVE_ARMED", keyFile: "KEEPER_ATLAS_SOLVER_PRIVATE_KEY_FILE" });
});

test("key separation: the Atlas solver key is never the funds key, the reputation key or a shared key", (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-p7-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const put = (name, seed) => { const f = path.join(dir, name); fs.writeFileSync(f, `${keyOf(seed)}\n`, { mode: 0o600 }); return f; };
  const atlas = put("atlas.key", "p7-atlas");
  const funds = put("funds.key", "p7-funds");
  const rep = put("rep.key", "p7-reputation");
  const fundsCopy = put("funds-copy.key", "p7-funds");
  const atlasAsFundsCopy = put("atlas-copy.key", "p7-atlas");
  const env = { ...ARMED, KEEPER_ATLAS_SOLVER_PRIVATE_KEY_FILE: atlas, KEEPER_PRIVATE_KEY_FILE: funds, KEEPER_RELAY_AUTH_KEY_FILE: rep };
  const ok = loadAtlasSolverSigner(env);
  assert.equal(ok.ok, true, ok.code);
  assert.equal(ok.signer.address, createSigner(keyOf("p7-atlas")).address);
  assert.doesNotMatch(JSON.stringify(ok), /[0-9a-f]{64}/i, "no key material in the result");
  assert.deepEqual(Object.keys(ok.signer), ["address"], "an opaque handle: no signDigest to borrow or swap");
  assert.ok(Object.isFrozen(ok.signer));
  const reused = (e) => loadAtlasSolverSigner({ ...env, ...e });
  assert.equal(reused({ KEEPER_ATLAS_SOLVER_PRIVATE_KEY_FILE: funds }).code, R.ATLAS_KEY_REUSED, "same path as the funds key");
  assert.equal(reused({ KEEPER_ATLAS_SOLVER_PRIVATE_KEY_FILE: fundsCopy }).code, R.ATLAS_KEY_REUSED, "funds key in another file");
  assert.equal(reused({ KEEPER_RELAY_AUTH_KEY_FILE: atlasAsFundsCopy }).code, R.ATLAS_KEY_REUSED, "reputation key == Atlas key");
  assert.equal(reused({ KEEPER_PRIVATE_KEY_FILE: "", KEEPER_PRIVATE_KEY: keyOf("p7-atlas") }).code, R.ATLAS_KEY_REUSED, "inline funds key");
  assert.equal(reused({ APEX_EVM_OPERATOR_PRIVATE_KEY: keyOf("p7-atlas") }).code, R.ATLAS_KEY_REUSED, "shared operator key");
  assert.equal(reused({ APEX_EVM_RELAY_AUTH_KEY_FILE: atlasAsFundsCopy }).code, R.ATLAS_KEY_REUSED, "shared reputation key");
  const link = path.join(dir, "atlas-link.key");
  fs.linkSync(atlas, link);
  assert.equal(reused({ KEEPER_PRIVATE_KEY_FILE: link }).code, R.ATLAS_KEY_REUSED, "hard link to the Atlas key file");
  assert.equal(reused({ KEEPER_PRIVATE_KEY_FILE: path.join(dir, "missing.key") }).code, R.KEY_SEPARATION_UNPROVEN);
  assert.equal(loadAtlasSolverSigner(env, { forbiddenAddresses: [ok.signer.address.toLowerCase()] }).code, R.ATLAS_KEY_REUSED);
  assert.equal(reused({ KEEPER_ATLAS_SOLVER_PRIVATE_KEY_FILE: "" }).code, R.NO_ATLAS_KEY);
  assert.equal(reused({ KEEPER_ATLAS_SOLVER_PRIVATE_KEY_FILE: path.join(dir, "missing.key") }).code, R.ATLAS_KEY_REFUSED);
  // a signer for a different key signs neither the SolverAuth nor the op whose `from` is the Atlas key
  const b = base({ from: ok.signer.address });
  const funded = createSigner(keyOf("p7-funds"));
  const spy = { address: ok.signer.address, signDigest() { throw new Error("must not sign"); } };
  assert.equal(sign(b, { signer: funded, env }).code, R.ATLAS_KEY_REUSED, "the configured funds key");
  assert.equal(sign(b, { signer: createSigner(keyOf("p7-other")), env }).code, R.ATLAS_SIGNER_UNVERIFIED);
  assert.equal(sign(b, { signer: spy, env }).code, R.ATLAS_SIGNER_UNVERIFIED, "the right address is not enough");
  assert.equal(sign(b, { signer: TEST_SIGNER, env: TEST.env }).code, R.FROM_NOT_SIGNER, "a verified handle for another key");
  const s = sign(b, { signer: ok.signer, env });
  assert.equal(s.ok, true, s.code);
  for (const [digest, sigHex] of [[s.digest, s.op.signature], [s.authDigest, s.authSignature]]) {
    assert.equal(recoverAddress(hexToBytes(digest), rsOf(sigHex)), ok.signer.address, "the SAME dedicated key signs the auth and the op");
  }
});

test("round 2 #2 (Codex): signing takes only a loader handle; a funds / reputation key signer never signs, even with no Atlas key", (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-p7-sep-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const funds = putKey(dir, "funds.key", "p7r2-funds");
  const rep = putKey(dir, "rep.key", "p7r2-reputation");
  const spyOf = (seed) => { const real = createSigner(keyOf(seed)); return { address: real.address, signDigest() { throw new Error("must not sign"); } }; };
  // Codex's reproduction: the dedicated Atlas key file is unset; op.from is the sibling key's address
  for (const [label, env, seed] of [
    ["funds key file", { ...ARMED, KEEPER_PRIVATE_KEY_FILE: funds }, "p7r2-funds"],
    ["reputation key file", { ...ARMED, KEEPER_RELAY_AUTH_KEY_FILE: rep }, "p7r2-reputation"],
    ["inline funds key", { ...ARMED, KEEPER_PRIVATE_KEY: keyOf("p7r2-funds") }, "p7r2-funds"],
    ["shared operator key", { ...ARMED, APEX_EVM_OPERATOR_PRIVATE_KEY_FILE: funds }, "p7r2-funds"],
    ["shared reputation key", { ...ARMED, APEX_EVM_RELAY_AUTH_KEY_FILE: rep }, "p7r2-reputation"],
  ]) {
    const real = createSigner(keyOf(seed));
    const b = base({ from: real.address });
    assert.equal(b.ok, true, b.code);
    for (const signer of [real, spyOf(seed)]) {
      const r = sign(b, { signer, env });
      assert.deepEqual([r.ok, r.code, r.op, r.authSignature], [false, R.ATLAS_KEY_REUSED, undefined, undefined], label);
    }
  }
  // not a sibling key, but not from the loader either: unverified, never signs
  const stranger = createSigner(keyOf("p7r2-stranger"));
  const sb = base({ from: stranger.address });
  assert.equal(sign(sb, { signer: stranger, env: ARMED }).code, R.ATLAS_SIGNER_UNVERIFIED);
  assert.equal(sign(sb, { signer: { address: stranger.address }, env: ARMED }).code, R.ATLAS_SIGNER_UNVERIFIED);
  for (const junk of [undefined, null, 5, "0xabc", {}, Object.freeze({ address: TEST_SIGNER.address })]) {
    assert.equal(sign(base(), { signer: junk }).code, R.ATLAS_SIGNER_UNVERIFIED, "a copied handle is not the handle");
  }
  // a real handle: separation is re-proven against the signing env, not just at load
  const atlas = loadAtlas("p7r2-atlas");
  const ab = base({ from: atlas.signer.address });
  assert.equal(sign(ab, { signer: atlas.signer, env: atlas.env }).ok, true);
  const atlasCopy = putKey(dir, "atlas-copy.key", "p7r2-atlas");
  assert.equal(sign(ab, { signer: atlas.signer, env: { ...atlas.env, KEEPER_PRIVATE_KEY_FILE: atlasCopy } }).code, R.ATLAS_KEY_REUSED,
    "funds key configured after load == the Atlas key");
  assert.equal(sign(ab, { signer: atlas.signer, env: { ...atlas.env, KEEPER_RELAY_AUTH_KEY: keyOf("p7r2-atlas") } }).code, R.ATLAS_KEY_REUSED);
  assert.equal(sign(ab, { signer: atlas.signer, env: { ...atlas.env, KEEPER_PRIVATE_KEY_FILE: atlas.env.KEEPER_ATLAS_SOLVER_PRIVATE_KEY_FILE } }).code,
    R.ATLAS_KEY_REUSED, "same path");
  assert.equal(sign(ab, { signer: atlas.signer, env: { ...atlas.env, KEEPER_PRIVATE_KEY_FILE: path.join(dir, "missing.key") } }).code,
    R.KEY_SEPARATION_UNPROVEN);
  assert.equal(sign(ab, { signer: atlas.signer, env: { ...atlas.env, KEEPER_ATLAS_SOLVER_PRIVATE_KEY_FILE: "" } }).code, R.NO_ATLAS_KEY);
  assert.equal(sign(ab, { signer: atlas.signer, env: { ...atlas.env, KEEPER_ATLAS_SOLVER_PRIVATE_KEY_FILE: atlasCopy } }).code,
    R.ATLAS_SIGNER_UNVERIFIED, "key file changed since load");
  const forbidden = loadAtlasSolverSigner(atlas.env, { forbiddenAddresses: [] });
  assert.equal(forbidden.ok, true);
  assert.notEqual(forbidden.signer, atlas.signer, "each load mints its own handle");
});

test("round 3 (Codex): a loaded handle stops signing once its key file is rewritten, replaced or removed", (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-p7-life-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const keyFile = putKey(dir, "atlas.key", "p7r3-a");
  const env = { ...ARMED, KEEPER_ATLAS_SOLVER_PRIVATE_KEY_FILE: keyFile };
  const fresh = () => { const r = loadAtlasSolverSigner(env); assert.equal(r.ok, true, r.code); return r.signer; };
  const unsigned = (r, code, label) => assert.deepEqual([r.ok, r.code, r.op, r.authSignature], [false, code, undefined, undefined], label);
  const a = fresh();
  const ba = base({ from: a.address });
  assert.equal(sign(ba, { signer: a, env }).ok, true, "unchanged key file: signs");
  // 1. the same file (same inode) now holds another key: the loaded key must not outlive it
  fs.writeFileSync(keyFile, `${keyOf("p7r3-b")}\n`);
  unsigned(sign(ba, { signer: a, env }), R.ATLAS_SIGNER_UNVERIFIED, "rewritten in place");
  const b = fresh();
  assert.notEqual(b.address, a.address, "a fresh load reads the new key");
  const bb = base({ from: b.address });
  assert.equal(sign(bb, { signer: b, env }).ok, true);
  unsigned(sign(ba, { signer: a, env }), R.ATLAS_SIGNER_UNVERIFIED, "the old handle stays refused after a reload");
  // 2. another file moved onto the same path, holding the SAME key: not the file that was loaded
  fs.renameSync(putKey(dir, "twin.key", "p7r3-b"), keyFile);
  unsigned(sign(bb, { signer: b, env }), R.ATLAS_SIGNER_UNVERIFIED, "replaced by another file");
  // 3. the key file is removed (the owner pulling the key): nothing signs
  const c = fresh();
  const bc = base({ from: c.address });
  assert.equal(sign(bc, { signer: c, env }).ok, true);
  fs.rmSync(keyFile);
  unsigned(sign(bc, { signer: c, env }), R.ATLAS_KEY_REFUSED, "removed");
  // 4. a filesystem that reports no identity for the descriptor the key is read from: unproven, nothing signs
  fs.writeFileSync(keyFile, `${keyOf("p7r3-b")}\n`, { mode: 0o600 });
  const hideIno = (s) => new Proxy(s, { get: (o, k) => (k === "ino" ? undefined : Reflect.get(o, k)) });
  const noId = { ...fs, lstatSync: (...args) => hideIno(fs.lstatSync(...args)), fstatSync: (...args) => hideIno(fs.fstatSync(...args)) };
  const blind = loadAtlasSolverSigner(env, { fsImpl: noId });
  assert.equal(blind.ok, true, blind.code);
  unsigned(sign(base({ from: blind.signer.address }), { signer: blind.signer, env }), R.ATLAS_SIGNER_UNVERIFIED, "no file identity: no signature");
});

test("round 4 (Codex): the key and its file identity come from one descriptor, so a same-key file swapped in mid-check never signs", (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-p7-swap-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const keyFile = putKey(dir, "atlas.key", "p7r4");
  const env = { ...ARMED, KEEPER_ATLAS_SOLVER_PRIVATE_KEY_FILE: keyFile };
  let twins = 0;
  /** Move another file holding the SAME key onto the key path: same bytes, another inode. */
  const swapTwin = () => { twins += 1; fs.renameSync(putKey(dir, `twin-${twins}.key`, "p7r4"), keyFile); };
  /** A real fs that runs `hook(method, "before" | "after")` around the calls the key-file read makes. */
  const hooked = (hook) => Object.create(fs, Object.fromEntries(["lstatSync", "openSync", "fstatSync", "readFileSync", "closeSync"].map((m) => [m, {
    value: (...args) => { hook(m, "before"); const out = fs[m](...args); hook(m, "after"); return out; },
  }])));
  const unsigned = (r, code, label) => assert.deepEqual([r.ok, r.code, r.op, r.authSignature], [false, code, undefined, undefined], label);
  const inoOf = () => fs.statSync(keyFile).ino;

  // Codex case 1: during LOAD the twin becomes current right after the key was read (before anything else can look at the path).
  // The handle is bound to the descriptor that yielded the key, not to whatever sits at the path afterwards: it must not sign.
  let armed = true;
  const before1 = inoOf();
  const l1 = loadAtlasSolverSigner(env, { fsImpl: hooked((m, when) => { if (armed && m === "closeSync" && when === "after") { armed = false; swapTwin(); } }) });
  assert.equal(l1.ok, true, l1.code);
  assert.notEqual(inoOf(), before1, "the fixture really put another file at the path");
  const b1 = base({ from: l1.signer.address });
  unsigned(sign(b1, { signer: l1.signer, env }), R.ATLAS_SIGNER_UNVERIFIED, "swapped during load, after the read");

  // Codex case 2: during SIGNING the twin becomes current at the start of the fresh read. There is no separate identity check
  // for it to slip behind: the one descriptor that is read is the twin, and its identity is not the loaded one.
  let fire = null;
  const fsImpl2 = hooked((m, when) => { if (fire !== null && m === fire[0] && when === fire[1]) { fire = null; swapTwin(); } });
  const reload = () => { const r = loadAtlasSolverSigner(env, { fsImpl: fsImpl2 }); assert.equal(r.ok, true, r.code); return r.signer; };
  let h = reload();
  let b = base({ from: h.address });
  assert.equal(sign(b, { signer: h, env }).ok, true, "untouched file: the same handle signs");
  fire = ["lstatSync", "before"];
  unsigned(sign(b, { signer: h, env }), R.ATLAS_SIGNER_UNVERIFIED, "swapped before the fresh read");
  unsigned(sign(b, { signer: h, env }), R.ATLAS_SIGNER_UNVERIFIED, "and it stays refused");
  // swapped between the path check and the open: the signer's own key-file rule refuses the read (KEY_FILE_CHANGED)
  h = reload();
  b = base({ from: h.address });
  fire = ["lstatSync", "after"];
  unsigned(sign(b, { signer: h, env }), R.ATLAS_KEY_REFUSED, "swapped between lstat and open");
  unsigned(sign(b, { signer: h, env }), R.ATLAS_SIGNER_UNVERIFIED, "the next signature sees another file");
  // a fresh load of the file that is there now signs again
  h = reload();
  assert.equal(sign(base({ from: h.address }), { signer: h, env }).ok, true);
});

test("round 4 (Codex, follow-up): the probe never throws on an out-of-range clock", () => {
  const max = 2n ** 256n - 1n;
  assert.equal(base({ nowSec: max }).code, R.AUTH_EXPIRED, "the issued validUntil is not a uint256: refused, not thrown");
  assert.equal(base({ nowSec: max, validUntilIssuer: fixed(max) }).code, R.AUTH_EXPIRED);
});

test("round 3 (Codex, follow-up): a build refused for a zero deadline never consumes a validUntil", () => {
  const issuer = createValidUntilIssuer();
  for (let i = 0; i < 200; i += 1) assert.equal(base({ validUntilIssuer: issuer, deadline: 0n }).code, R.BAD_FIELD);
  assert.equal(base({ validUntilIssuer: issuer }).auth.validUntil, NOW + AUTH_TTL_SEC, "the first valid build still gets now + ttl");
  const never = () => { throw new Error("the issuer was consumed by a refused build"); };
  assert.equal(base({ validUntilIssuer: never, deadline: 0n }).code, R.BAD_FIELD);
});

test("SolverAuth: bid within the caller's max, short bounded validUntil, fresh per build, expiry refused at signing", () => {
  const b = base({ maxBid: BID.bidAmount * 3n });
  assert.equal(b.auth.maxBid, BID.bidAmount, "the auth signs maxBid = the bid (least privilege), not the caller's cap");
  assert.equal(base({ maxBid: BID.bidAmount - 1n }).code, R.BID_OVER_MAX);
  assert.equal(base({ maxBid: undefined }).code, R.BID_OVER_MAX);
  assert.equal(base({ maxBid: 10 ** 15 }).code, R.BID_OVER_MAX, "BigInt only");
  assert.equal(b.auth.validUntil, NOW + AUTH_TTL_SEC);
  assert.deepEqual([AUTH_TTL_SEC, AUTH_TTL_MAX_SEC], [30n, 120n]);
  assert.equal(base({ authTtlSec: AUTH_TTL_MAX_SEC }).auth.validUntil, NOW + AUTH_TTL_MAX_SEC);
  for (const ttl of [0n, AUTH_TTL_MAX_SEC + 1n, 30]) assert.equal(base({ authTtlSec: ttl }).code, R.AUTH_TTL_TOO_LONG, String(ttl));
  assert.equal(base({ validUntilIssuer: fixed(NOW + AUTH_TTL_MAX_SEC + 1n) }).code, R.AUTH_TTL_TOO_LONG);
  assert.equal(base({ validUntilIssuer: fixed(NOW) }).code, R.AUTH_EXPIRED, "validUntil must be in the future");
  assert.equal(base({ validUntilIssuer: fixed(NOW - 1n) }).code, R.AUTH_EXPIRED);
  assert.equal(base({ validUntilIssuer: fixed(Number(NOW + 5n)) }).code, R.AUTH_EXPIRED, "BigInt only");
  assert.equal(base({ nowSec: undefined }).code, R.BAD_FIELD);
  assert.equal(base({ nowSec: 1_796_785_000 }).code, R.BAD_FIELD, "BigInt only");
  // fresh per build: an identical plan gets a new validUntil, so a new one-shot digest, even in the same second
  const issuer = createValidUntilIssuer();
  const runs = [0, 1, 2].map(() => base({ validUntilIssuer: issuer }));
  assert.deepEqual(runs.map((r) => r.auth.validUntil), [NOW + 30n, NOW + 31n, NOW + 32n]);
  assert.equal(new Set(runs.map((r) => r.authDigest)).size, 3);
  assert.equal(base({ validUntilIssuer: issuer, nowSec: NOW + 10n }).auth.validUntil, NOW + 40n, "time moving on: now + ttl again");
  assert.equal(base({ validUntilIssuer: issuer, nowSec: NOW - 100n }).code, R.AUTH_TTL_TOO_LONG, "a clock that went back cannot reuse a value");
  // the module's default issuer is shared: two builds without one are distinct too
  const far = NOW + 10n ** 9n;
  const [d1, d2] = [0, 1].map(() => buildSolverOperation({ auction: auctionAt(1), plan: PLAN, bid: BID, from: TEST_SIGNER.address, solver: F843.solver,
    executionEnvironment: EE, maxBid: BID.bidAmount, nowSec: far }));
  assert.deepEqual([d1.auth.validUntil, d2.auth.validUntil], [far + 30n, far + 31n]);
  // signing re-checks expiry against the caller's clock
  assert.equal(sign(b, { nowSec: b.auth.validUntil }).code, R.AUTH_EXPIRED);
  assert.equal(sign(b, { nowSec: b.auth.validUntil + 1n }).code, R.AUTH_EXPIRED);
  assert.equal(sign(b, { nowSec: undefined }).code, R.BAD_FIELD);
  assert.equal(sign(b, { nowSec: b.auth.validUntil - 1n }).ok, true);
  // the execution environment is bound and must be a plausible, distinct address
  for (const ee of [ZERO, auctionAt(1).atlas, "0x6e1886aeca75160baa5610b7c1d3a895198c61cf", F843.solver, TEST_SIGNER.address]) {
    assert.equal(base({ executionEnvironment: ee }).code, R.BAD_FIELD, ee);
  }
  assert.equal(base({ executionEnvironment: undefined }).code, R.BAD_FIELD);
  const other = base({ executionEnvironment: "0x2222222222222222222222222222222222222222", validUntilIssuer: fixed(b.auth.validUntil) });
  assert.notEqual(other.authDigest, b.authDigest, "another execution environment: another auth digest");
});

test("round 2 #1 (Codex): signing refuses a SolverAuth more than 120 s ahead of the SIGNING clock, before either signature", () => {
  const b = base();                                   // default TTL: validUntil = NOW + 30
  assert.equal(b.ok, true, b.code);
  const v = b.auth.validUntil;
  for (const nowSec of [v - AUTH_TTL_MAX_SEC - 1n, v - 600n, 0n]) {
    const r = sign(b, { nowSec });
    assert.deepEqual([r.ok, r.code, r.op, r.authSignature], [false, R.AUTH_TTL_TOO_LONG, undefined, undefined], String(nowSec));
  }
  assert.equal(sign(b, { nowSec: v - AUTH_TTL_MAX_SEC }).ok, true, "exactly now + 120 s");
  assert.equal(sign(b, { nowSec: v - 1n }).ok, true);
  assert.equal(sign(b, { nowSec: v }).code, R.AUTH_EXPIRED);
  // a built object re-made with a far validUntil and consistent digests is refused too
  const far = forge(b, {}, { validUntil: NOW + 10n ** 6n });
  assert.equal(sign(far).code, R.AUTH_TTL_TOO_LONG);
  assert.equal(sign(far, { nowSec: NOW + 10n ** 6n - 1n }).ok, true, "the same op inside the window signs");
});

test("round 2 #3 (Codex): a refused build does not advance the validUntil issuer", () => {
  const issuer = createValidUntilIssuer();
  const vals = [];
  for (let i = 0; i < 91; i++) { const r = base({ validUntilIssuer: issuer }); assert.equal(r.ok, true, r.code); vals.push(r.auth.validUntil); }
  assert.deepEqual([vals[0], vals[90]], [NOW + 30n, NOW + AUTH_TTL_MAX_SEC], "91 distinct values in one second");
  for (let i = 0; i < 5; i++) assert.equal(base({ validUntilIssuer: issuer }).code, R.AUTH_TTL_TOO_LONG, "the burst is refused ...");
  const next = base({ validUntilIssuer: issuer, nowSec: NOW + 1n });
  assert.equal(next.ok, true, `... but the refusals did not push the window: ${next.code}`);
  assert.equal(next.auth.validUntil, NOW + 1n + AUTH_TTL_MAX_SEC);
  // a build refused before the issuer (domain, bad clock) never consumes a value either
  const fresh = createValidUntilIssuer();
  assert.equal(base({ validUntilIssuer: fresh, domain: { ...atlasDomain(8453), version: "1.6.3" } }).code, R.DOMAIN_MISMATCH);
  assert.equal(base({ validUntilIssuer: fresh, authTtlSec: AUTH_TTL_MAX_SEC + 1n }).code, R.AUTH_TTL_TOO_LONG);
  assert.equal(base({ validUntilIssuer: fresh }).auth.validUntil, NOW + 30n);
  // the issuer itself: out-of-bound values are returned (the builder refuses them) but never recorded
  const raw = createValidUntilIssuer();
  assert.equal(raw(NOW, AUTH_TTL_MAX_SEC + 5n), NOW + AUTH_TTL_MAX_SEC + 5n);
  assert.equal(raw(NOW, 30n), NOW + 30n);
  assert.equal(createValidUntilIssuer({ maxTtlSec: 10n })(NOW, 30n), NOW + 30n);
});

test("round 2 sweep: signing re-validates every bound it signs (a consistent forged build is refused by name)", () => {
  const b = base();
  const a = auctionAt(1);
  const arb = atlasDomain(42161);
  const arbPin = { atlas: "0xc05ddbe9745ce9db45c32f5e4c1da7a3c4fda220", control: "0xe15bba987c002ecc3586e81244517877d294d291" };
  const usdc = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913";
  const cases = [
    [{ gas: 6_000_001n }, {}, R.GAS_OVER_SOLVER_LIMIT],
    [{ gas: 0n }, {}, R.GAS_OVER_SOLVER_LIMIT],
    [{ value: 1n }, {}, R.VALUE_NOT_ZERO],
    [{ to: arbPin.atlas }, {}, R.ATLAS_MISMATCH],
    [{ to: arb.verifyingContract }, {}, R.ATLAS_MISMATCH],
    [{ control: arbPin.control }, {}, R.CONTROL_MISMATCH],
    [{ bidAmount: 10n ** 20n }, { maxBid: 10n ** 20n }, R.BID_OVER_MAX],          // the caller's cap (BID.bidAmount) binds
    [{}, { maxBid: b.auth.maxBid * 2n }, R.BID_OVER_MAX],                         // auth wider than the bid
    [{ bidAmount: 0n }, { maxBid: 0n }, R.BAD_BID],
    [{}, { bidToken: usdc }, R.BID_TOKEN_MISMATCH],
    [{}, { execData: `0xdeadbeef${b.auth.execData.slice(10)}` }, R.PLAN_SELECTOR_NOT_ALLOWED],
    [{}, { minNetProfit: 0n }, R.BAD_MIN_NET],
    [{ solver: badChecksum(b.op.solver) }, {}, R.BAD_CHECKSUM],
    [{ from: badChecksum(b.op.from) }, {}, R.BAD_CHECKSUM],
    [{}, { executionEnvironment: badChecksum(EE) }, R.BAD_CHECKSUM],
    [{ solver: a.atlas }, {}, R.BAD_SOLVER],
    [{}, { executionEnvironment: b.op.from }, R.BAD_FIELD],
    [{}, { executionEnvironment: b.op.solver }, R.BAD_FIELD],
    [{ userOpHash: "0x1234" }, {}, R.BAD_FIELD],
    [{ deadline: 0n }, {}, R.BAD_FIELD],
  ];
  for (const [opOver, authOver, code] of cases) {
    const r = sign(forge(b, opOver, authOver), { maxBid: BID.bidAmount });
    assert.deepEqual([r.ok, r.code, r.op], [false, code, undefined], JSON.stringify({ opOver, authOver }, (_, v) => (typeof v === "bigint" ? `${v}` : v)));
  }
  assert.equal(sign(forge(b, {}, {})).ok, true, "the forge helper itself is faithful");
  // bid cap: required at signing, BigInt only
  for (const maxBid of [undefined, null, Number(BID.bidAmount), BID.bidAmount - 1n]) assert.equal(sign(b, { maxBid }).code, R.BID_OVER_MAX, String(maxBid));
  // outside inputs, re-checked when the caller passes them
  assert.equal(sign(b, { solverGasLimit: b.op.gas - 1n }).code, R.GAS_OVER_SOLVER_LIMIT, "a lower on-chain solver gas limit");
  assert.equal(sign(b, { solverGasLimit: b.op.gas }).ok, true);
  assert.equal(sign(b, { headBlock: b.op.deadline }).code, R.STALE_DEADLINE);
  assert.equal(sign(b, { headBlock: b.op.deadline - 1n }).ok, true);
  assert.equal(sign(b, { auction: a }).ok, true);
  assert.equal(sign(b, { auction: { ...a, maxFeePerGas: a.maxFeePerGas + 1n } }).code, R.MAX_FEE_MISMATCH);
  assert.equal(sign(b, { auction: { ...a, deadline: b.op.deadline - 1n } }).code, R.DEADLINE_AFTER_AUCTION);
  assert.equal(sign(b, { auction: { ...a, userOpHash: `0x${"11".repeat(32)}` } }).code, R.BAD_AUCTION);
  assert.equal(sign(b, { auction: { ...a, chainId: 42161 } }).code, R.BAD_AUCTION);
  assert.equal(sign(b, { auction: { ...a, ok: false } }).code, R.BAD_AUCTION);
});

test("EIP-55: mixed-case addresses must carry a valid checksum (builder and result query); one-case is accepted", async () => {
  const good = TEST_SIGNER.address;
  assert.equal(good, toChecksumAddress(good));
  const bad = badChecksum(good);
  assert.notEqual(bad, good);
  assert.equal(base({ from: good.toLowerCase() }).ok, true);
  assert.equal(base({ from: `0x${good.slice(2).toUpperCase()}` }).ok, true);
  assert.equal(base({ from: bad }).code, R.BAD_CHECKSUM);
  assert.equal(base({ solver: badChecksum(F843.solver) }).code, R.BAD_CHECKSUM);
  assert.equal(base({ executionEnvironment: badChecksum(EE) }).code, R.BAD_CHECKSUM);
  const usdc = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913";
  assert.equal(base({ bid: { ...BID, bidToken: badChecksum(usdc) } }).code, R.BAD_CHECKSUM);
  assert.equal(base({ bidFormat: badChecksum(usdc) }).code, R.BAD_CHECKSUM);
  assert.equal(base({ from: "0x123" }).code, R.BAD_FIELD);
  // result query: the P6 shape gate alone would pass a mixed-case address with a wrong checksum; the real check refuses it
  const q = { auctionId: "89599d40-decb-4f1c-97bb-c3e101d790af", userOperationHash: `0x${"ab".repeat(32)}`, solverOperationFrom: good, signature: `0x${"cd".repeat(65)}` };
  assert.equal(buildAtlasResultQuery(q).ok, true);
  assert.equal(buildAtlasResultQuery({ ...q, solverOperationFrom: bad }).code, P6.NOT_CHECKSUMMED);
  assert.equal(buildAtlasResultQuery({ ...q, solverOperationFrom: good.toLowerCase() }).code, P6.NOT_CHECKSUMMED);
  assert.equal(buildResultQuery({ ...q, solverOperationFrom: bad }, { toChecksumAddress: () => { throw new Error("x"); } }).code, P6.NOT_CHECKSUMMED);
  assert.equal(buildResultQuery({ ...q, solverOperationFrom: bad }, { toChecksumAddress: 5 }).code, P6.NOT_CHECKSUMMED);
  let fetched = 0;
  const fetchImpl = async () => { fetched++; return { json: async () => ({}) }; };
  assert.equal((await queryAtlasResult({ ...q, solverOperationFrom: bad }, { fetchImpl, toChecksumAddress })).code, P6.NOT_CHECKSUMMED);
  assert.equal(fetched, 0, "refused before any request");
});

test("gas, fee, deadline and plan rules refuse by name", () => {
  const a = auctionAt(1);
  assert.equal(base({ plan: { ...PLAN, gas: 6_000_000n } }).ok, true, "exactly the DAppControl solver gas limit");
  assert.equal(base({ plan: { ...PLAN, gas: 6_000_001n } }).code, R.GAS_OVER_SOLVER_LIMIT);
  assert.equal(base({ plan: { ...PLAN, gas: 0n } }).code, R.GAS_OVER_SOLVER_LIMIT);
  assert.equal(base({ solverGasLimit: 1_000_000n }).code, R.GAS_OVER_SOLVER_LIMIT, "a lower on-chain limit binds");
  assert.equal(base({ solverGasLimit: 9_000_000n, plan: { ...PLAN, gas: 6_000_001n } }).code, R.GAS_OVER_SOLVER_LIMIT, "a higher one never widens the pin");
  assert.equal(base({ maxFeePerGas: a.maxFeePerGas + 1n }).code, R.MAX_FEE_MISMATCH);
  assert.equal(base({ maxFeePerGas: a.maxFeePerGas - 1n }).code, R.MAX_FEE_MISMATCH);
  assert.equal(base({ deadline: a.deadline + 1n }).code, R.DEADLINE_AFTER_AUCTION);
  assert.equal(base({ deadline: a.deadline - 5n }).op.deadline, a.deadline - 5n);
  assert.equal(base({ headBlock: a.deadline }).code, R.STALE_DEADLINE);
  assert.equal(base({ headBlock: a.deadline - 1n }).ok, true);
  assert.equal(base({ value: 1n }).code, R.VALUE_NOT_ZERO);
  assert.equal(base({ plan: { ...PLAN, executorCalldata: `0xdeadbeef${PLAN.executorCalldata.slice(10)}` } }).code, R.PLAN_SELECTOR_NOT_ALLOWED);
  assert.equal(base({ plan: { ...PLAN, executorCalldata: "0x" } }).code, R.PLAN_SELECTOR_NOT_ALLOWED);
  assert.equal(base({ plan: { ...PLAN, minNetProfit: 0n } }).code, R.BAD_MIN_NET);
  assert.equal(base({ bid: { ...BID, bidAmount: 0n } }).code, R.BAD_BID);
  assert.equal(base({ bid: { ...BID, bidAmount: 1 } }).code, R.BAD_BID, "numbers are BigInt only");
  assert.equal(base({ bidFormat: "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913" }).code, R.BID_TOKEN_MISMATCH);
  assert.equal(base({ bidFormat: ZERO }).ok, true);
  for (const solver of [ZERO, a.atlas, "0x6e1886aeca75160baa5610b7c1d3a895198c61cf"]) assert.equal(base({ solver }).code, R.BAD_SOLVER);
  assert.equal(base({ from: ZERO }).code, R.BAD_FIELD);
});

test("chain and domain mismatches refuse; a tampered op or SolverAuth never signs", () => {
  const b = base();
  const d = atlasDomain(8453);
  for (const bad of [{ ...d, name: "Atlas" }, { ...d, version: "1.6.3" }, { ...d, chainId: 42161 }, { ...d, verifyingContract: atlasDomain(42161).verifyingContract }]) {
    assert.equal(solverOpDigest(b.op, { chainId: 8453, domain: bad }).code, R.DOMAIN_MISMATCH);
    assert.equal(base({ domain: bad }).code, R.DOMAIN_MISMATCH);
    assert.equal(sign(b, { domain: bad }).code, R.DOMAIN_MISMATCH);
  }
  assert.equal(solverOpDigest(b.op, { chainId: 8453, domain: d }).digest, b.digest);
  assert.equal(sign(b, { chainId: 42161 }).code, R.CHAIN_MISMATCH);
  assert.equal(solverOpDigest(b.op, { chainId: 56 }).code, R.CHAIN_NOT_PINNED);
  assert.notEqual(solverOpDigest(b.op, { chainId: 42161 }).digest, b.digest, "same op, other chain: other digest");
  assert.notEqual(solverAuthDigest(b.auth, { chainId: 42161, solver: b.op.solver }), b.authDigest, "same auth, other chain: other digest");
  assert.notEqual(solverAuthDigest(b.auth, { chainId: 8453, solver: EE }), b.authDigest, "same auth, other solver: other digest");
  const a = auctionAt(1);
  assert.equal(base({ auction: { ...a, chainId: 56 } }).code, R.CHAIN_NOT_PINNED);
  assert.equal(base({ auction: { ...a, atlas: "0xc05ddbe9745ce9db45c32f5e4c1da7a3c4fda220" } }).code, R.ATLAS_MISMATCH);
  assert.equal(base({ auction: { ...a, control: "0xe15bba987c002ecc3586e81244517877d294d291" } }).code, R.CONTROL_MISMATCH, "Arbitrum control on a Base auction");
  assert.equal(base({ auction: { ...a, ok: false } }).code, R.BAD_AUCTION);
  const tamper = (over) => sign({ ...b, ...over }, { maxBid: b.op.bidAmount * 2n }).code;
  assert.equal(tamper({ op: { ...b.op, bidAmount: b.op.bidAmount + 1n } }), R.BID_OVER_MAX, "bid != the auth's maxBid");
  assert.equal(tamper({ op: { ...b.op, data: `${b.op.data}00` } }), R.DIGEST_MISMATCH);
  assert.equal(tamper({ op: { ...b.op, deadline: b.op.deadline - 1n } }), R.DIGEST_MISMATCH, "digest no longer matches the op");
  for (const k of ["executionEnvironment", "maxBid", "execData", "minNetProfit", "validUntil"]) {
    const v = b.auth[k];
    const changed = typeof v === "bigint" ? v + 1n : k === "execData" ? `${v}00` : "0x2222222222222222222222222222222222222222";
    assert.equal(tamper({ auth: { ...b.auth, [k]: changed } }), k === "maxBid" ? R.BID_OVER_MAX : R.DIGEST_MISMATCH, k);
  }
  // auth and digests re-made consistently but the auth's maxBid is below the op's bid
  assert.equal(sign(forge(b, {}, { maxBid: b.op.bidAmount - 1n })).code, R.BID_OVER_MAX);
  assert.equal(tamper({ authSigned: true }), R.BAD_AUCTION, "an already signed build");
  assert.equal(tamper({ auth: undefined }), R.BAD_AUCTION);
  assert.ok(Object.isFrozen(b) && Object.isFrozen(b.op) && Object.isFrozen(b.auth));
});

test("structural: the module has no network, transport or submission path (P9 wires submission)", () => {
  const src = fs.readFileSync(MODULE_PATH, "utf8");
  for (const bad of ["fetch(", "WebSocket", "solver_submitSolverOperation", "eth_send", "node:http", "node:net", "keeper_runner", "process.exit", "queryAtlasResult"]) {
    assert.equal(src.includes(bad), false, `forbidden: ${bad}`);
  }
  const imports = [...src.matchAll(/^(?:import|\}) .*?from "([^"]+)";$/gm)].map((m) => m[1]);
  assert.deepEqual(imports.sort(), ["./atlas_svr_client.mjs", "./evm_live_signer.mjs", "node:fs", "node:path"]);
});
