// OEV P7: Atlas v1.6.4 SolverOperation builder + EIP-712 digest + gated signing (keepers_evm/atlas_solver_op.mjs). Offline.
// solverOp.data carries ApexOevSolver's own EIP-712 SolverAuth (merged #843 round 2), signed by the same dedicated Atlas key.
// Golden vectors (test/fixtures/atlas_solver_op_golden_2026-12-10.json): the op #843's Base fork test signs and real Atlas
// executes on the fork (digest == the real AtlasVerification.getSolverPayload, usedAuth set) and ops built from #838's
// captured auctions (cross-checked with ethers 6 and live read-only getSolverPayload). Keys are throwaway: keccak256 of a
// public test string. Run: node --test keepers_evm/test/unit/oev_p7_atlas_solver_op.test.mjs
import { test } from "node:test";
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
const TEST_SIGNER = createSigner(keyOf(G.capture838.signerKeySeed));
const base = (over = {}) => buildSolverOperation({ auction: auctionAt(1), plan: PLAN, bid: BID, from: TEST_SIGNER.address, solver: F843.solver,
  executionEnvironment: EE, maxBid: BID.bidAmount, nowSec: NOW, validUntilIssuer: createValidUntilIssuer(), ...over });
const sign = (b, over = {}) => signSolverOperation(b, { signer: TEST_SIGNER, chainId: 8453, nowSec: NOW, env: ARMED, ...over });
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
  const forkSigner = createSigner(keyOf(F.signerKeySeed));
  assert.equal(forkSigner.address, op.from);
  const now = auth.validUntil - 600n;                // the fork test signs validUntil = latest block time + 600
  const b = buildSolverOperation({ auction, plan: PLAN, bid: { bidToken: ZERO, bidAmount: op.bidAmount }, from: op.from, solver: op.solver,
    executionEnvironment: EE, maxBid: op.bidAmount, nowSec: auth.validUntil - 60n, validUntilIssuer: fixed(auth.validUntil) });
  assert.equal(b.ok, true, b.code);
  assert.deepEqual([b.authSigned, b.authDigest, b.op.data], [false, F.authDigest, encodeSolverOpData(auth)], "built unsigned: empty auth signature");
  assert.notEqual(b.digest, F.digest, "the unsigned op is not the one that gets signed");
  const s = signSolverOperation(b, { signer: forkSigner, chainId: 8453, nowSec: now, env: ARMED });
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
      const sig = hexToBytes(sigHex);
      const rs = { r: BigInt(`0x${sigHex.slice(2, 66)}`), s: BigInt(`0x${sigHex.slice(66, 130)}`), yParity: sig[64] - 27 };
      assert.equal(recoverAddress(hexToBytes(digest), rs), TEST_SIGNER.address);
      assert.ok(rs.s <= 0x7FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF5D576E7357A4501DDFE92F46681B20A0n && [27, 28].includes(sig[64]), "low-s, v 27/28");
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
  assert.equal(sign(b, { signer: funded }).code, R.FROM_NOT_SIGNER);
  assert.equal(sign(b, { signer: { ...spy, address: funded.address } }).code, R.FROM_NOT_SIGNER);
  const s = sign(b, { signer: ok.signer });
  assert.equal(s.ok, true);
  for (const [digest, sigHex] of [[s.digest, s.op.signature], [s.authDigest, s.authSignature]]) {
    const rs = { r: BigInt(`0x${sigHex.slice(2, 66)}`), s: BigInt(`0x${sigHex.slice(66, 130)}`), yParity: hexToBytes(sigHex)[64] - 27 };
    assert.equal(recoverAddress(hexToBytes(digest), rs), ok.signer.address, "the SAME dedicated key signs the auth and the op");
  }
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
  const tamper = (over) => sign({ ...b, ...over }).code;
  assert.equal(tamper({ op: { ...b.op, bidAmount: b.op.bidAmount + 1n } }), R.DIGEST_MISMATCH);
  assert.equal(tamper({ op: { ...b.op, data: `${b.op.data}00` } }), R.DIGEST_MISMATCH);
  for (const k of ["executionEnvironment", "maxBid", "execData", "minNetProfit", "validUntil"]) {
    const v = b.auth[k];
    const changed = typeof v === "bigint" ? v + 1n : k === "execData" ? `${v}00` : "0x2222222222222222222222222222222222222222";
    assert.equal(tamper({ auth: { ...b.auth, [k]: changed } }), R.DIGEST_MISMATCH, k);
  }
  // auth and digest re-made consistently but the signed op no longer matches the auth (bid above its maxBid / other token)
  const lowMax = { ...b.auth, maxBid: b.op.bidAmount - 1n };
  assert.equal(tamper({ auth: lowMax, authDigest: solverAuthDigest(lowMax, { chainId: 8453, solver: b.op.solver }),
    op: { ...b.op, data: encodeSolverOpData(lowMax) }, digest: solverOpDigest({ ...b.op, data: encodeSolverOpData(lowMax) }, { chainId: 8453 }).digest }), R.DIGEST_MISMATCH);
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
