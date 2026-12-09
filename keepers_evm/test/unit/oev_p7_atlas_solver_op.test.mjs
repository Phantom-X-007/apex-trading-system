// OEV P7: Atlas v1.6.4 SolverOperation builder + EIP-712 digest + gated signing (keepers_evm/atlas_solver_op.mjs). Offline.
// Golden vectors (test/fixtures/atlas_solver_op_golden_2026-12-09.json): #843's Base fork op (digest == the real Base
// AtlasVerification.getSolverPayload on an anvil fork) and ops built from #838's captured auctions (digest == live read-only
// eth_call getSolverPayload on Base and Arbitrum, two providers each). Keys are throwaway: keccak256 of a public test string.
// Run: node --test keepers_evm/test/unit/oev_p7_atlas_solver_op.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  ATLAS_SIGN_ENV, SOLVER_OP_FIELDS, SOLVER_OP_REFUSAL as R, SOLVER_OP_TYPE, SOLVER_TYPEHASH, V3_PLAN_SELECTORS, atlasDomain,
  atlasSigningGate, buildSolverOperation, encodeSolverOpData, loadAtlasSolverSigner, signSolverOperation, solverOpDigest,
} from "../../atlas_solver_op.mjs";
import { parseAtlasFrame } from "../../atlas_svr_client.mjs";
import { createSigner, hexToBytes, keccak256Hex, recoverAddress, utf8Bytes } from "../../evm_live_signer.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const MODULE_PATH = path.join(HERE, "..", "..", "atlas_solver_op.mjs");
const G = JSON.parse(fs.readFileSync(path.join(HERE, "..", "fixtures", "atlas_solver_op_golden_2026-12-09.json"), "utf8"));
const CAPTURE = fs.readFileSync(path.join(HERE, "..", "fixtures", "atlas_svr_capture_2026-12-09.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l));
const SUB = parseAtlasFrame(CAPTURE[0].raw).subscriptionId;
const auctionAt = (line) => parseAtlasFrame(CAPTURE[line].raw, { subscriptionId: SUB });
const keyOf = (seed) => keccak256Hex(utf8Bytes(seed));
const ARMED = Object.freeze({ KEEPER_ATLAS_SIGN_ARMED: "1", KEEPER_LIVE_ARMED: "1" });
const ZERO = "0x0000000000000000000000000000000000000000";
const big = (o) => ({ ...o, value: BigInt(o.value), gas: BigInt(o.gas), maxFeePerGas: BigInt(o.maxFeePerGas), deadline: BigInt(o.deadline), bidAmount: BigInt(o.bidAmount) });

// #843's golden op, its solverOpData = abi.encode(bytes executorCalldata, uint256 minNetProfit), split back into the plan
const F843 = big(G.fork843.op);
const MIN_NET = BigInt(`0x${F843.data.slice(66, 130)}`);
const EXEC_LEN = Number(BigInt(`0x${F843.data.slice(130, 194)}`));
const EXEC = `0x${F843.data.slice(194, 194 + EXEC_LEN * 2)}`;
const PLAN = Object.freeze({ executorCalldata: EXEC, minNetProfit: MIN_NET, gas: 1_500_000n });
const BID = Object.freeze({ bidToken: ZERO, bidAmount: 10n ** 15n });
const TEST_SIGNER = createSigner(keyOf(G.capture838.signerKeySeed));
const base = (over = {}) => buildSolverOperation({ auction: auctionAt(1), plan: PLAN, bid: BID, from: TEST_SIGNER.address, solver: F843.solver, ...over });

test("typehash and field order are exactly Atlas v1.6.4 SolverOperation.sol:4-6 / :11-26", () => {
  assert.equal(SOLVER_TYPEHASH, "0x57d8655e41f8b345d65e4e5aad590481b56d0ebc5b7a589653f3f46f30ba3076");
  const struct = "from:address to:address value:uint256 gas:uint256 maxFeePerGas:uint256 deadline:uint256 solver:address "
    + "control:address userOpHash:bytes32 bidToken:address bidAmount:uint256 data:bytes"; // `bytes signature` is not hashed
  assert.equal(SOLVER_OP_FIELDS.map(([n, t]) => `${n}:${t}`).join(" "), struct);
  assert.equal(SOLVER_OP_TYPE, `SolverOperation(${SOLVER_OP_FIELDS.map(([n, t]) => `${t} ${n}`).join(",")})`);
  assert.deepEqual(atlasDomain(8453), { name: "AtlasVerification", version: "1.6.4", chainId: 8453, verifyingContract: "0x6e1886aEca75160BAa5610B7c1D3a895198C61cf" });
  assert.deepEqual(atlasDomain(42161), { name: "AtlasVerification", version: "1.6.4", chainId: 42161, verifyingContract: "0xAC116AbB948E26B023c9C4815ab001845Fbf54fF" });
  assert.equal(atlasDomain(56), null);
  // the four ApexOevSolver (#843) SEL_* constants
  assert.deepEqual(V3_PLAN_SELECTORS.length, 4);
  assert.ok(V3_PLAN_SELECTORS.includes(EXEC.slice(0, 10)), "the fork plan is executeFlashSteps");
});

test("golden #843: the Base fork op hashes to the digest the real AtlasVerification returned, and signs byte-identically", () => {
  const { signature, ...op } = F843;
  const h = solverOpDigest(op, { chainId: 8453 });
  assert.equal(h.ok, true);
  assert.equal(h.digest, G.fork843.digest);
  assert.equal(encodeSolverOpData(EXEC, MIN_NET), F843.data, "solverOpData = abi.encode(bytes, uint256)");
  // the builder reproduces the same op from an auction carrying the recorded user op's fields
  const auction = { ...auctionAt(1), userOpHash: op.userOpHash, maxFeePerGas: op.maxFeePerGas, deadline: op.deadline };
  const forkSigner = createSigner(keyOf(G.fork843.signerKeySeed));
  assert.equal(forkSigner.address, op.from);
  const b = buildSolverOperation({ auction, plan: PLAN, bid: { bidToken: ZERO, bidAmount: op.bidAmount }, from: op.from, solver: op.solver });
  assert.equal(b.ok, true, b.code);
  assert.deepEqual(b.op, op);
  assert.equal(b.digest, G.fork843.digest);
  const s = signSolverOperation(b, { signer: forkSigner, chainId: 8453, env: ARMED });
  assert.equal(s.ok, true, s.code);
  assert.equal(s.op.signature, signature, "same RFC 6979 signature ethers produced in the fork test");
});

test("golden #838 capture: Base and Arbitrum ops match live getSolverPayload digests and ethers signatures", () => {
  assert.equal(TEST_SIGNER.address, G.capture838.signer);
  for (const v of G.capture838.vectors) {
    const a = auctionAt(v.line);
    assert.equal(a.ok, true);
    assert.deepEqual([a.chainId, a.auctionId], [v.chainId, v.auctionId]);
    const b = buildSolverOperation({ auction: a, plan: PLAN, bid: { bidToken: ZERO, bidAmount: BigInt(G.capture838.bidAmount) }, from: TEST_SIGNER.address, solver: F843.solver });
    assert.equal(b.ok, true, b.code);
    assert.deepEqual([b.chainId, b.auctionId, b.digest], [v.chainId, v.auctionId, v.digest]);
    assert.deepEqual([b.op.to.toLowerCase(), b.op.control.toLowerCase(), b.op.userOpHash, b.op.maxFeePerGas, b.op.deadline, b.op.value],
      [a.atlas, a.control, a.userOpHash, a.maxFeePerGas, a.deadline, 0n]);
    const s = signSolverOperation(b, { signer: TEST_SIGNER, chainId: v.chainId, env: ARMED });
    assert.equal(s.op.signature, v.signature);
    const sig = hexToBytes(s.op.signature);
    const rs = { r: BigInt(`0x${s.op.signature.slice(2, 66)}`), s: BigInt(`0x${s.op.signature.slice(66, 130)}`), yParity: sig[64] - 27 };
    assert.equal(recoverAddress(hexToBytes(s.digest), rs), TEST_SIGNER.address);
  }
});

test("flags at 0: builds and hashes, but never signs and never reads a key", () => {
  const b = base();
  assert.equal(b.ok, true);
  assert.match(b.digest, /^0x[0-9a-f]{64}$/);
  const untouchable = new Proxy({}, { get() { throw new Error("key I/O while disarmed"); } });
  for (const env of [{}, { KEEPER_ATLAS_SIGN_ARMED: "0", KEEPER_LIVE_ARMED: "0" }, { KEEPER_ATLAS_SIGN_ARMED: "1" }, { KEEPER_LIVE_ARMED: "1" },
    { KEEPER_ATLAS_SIGN_ARMED: "1", KEEPER_LIVE_ARMED: "0", KEEPER_ATLAS_SOLVER_PRIVATE_KEY_FILE: "/nonexistent" }]) {
    const s = signSolverOperation(b, { signer: TEST_SIGNER, chainId: 8453, env });
    assert.deepEqual([s.ok, s.code, s.op], [false, R.NOT_ARMED, undefined]);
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
  // a signer for a different key cannot sign an op whose `from` is the Atlas key
  const b = base({ from: ok.signer.address });
  assert.equal(signSolverOperation(b, { signer: createSigner(keyOf("p7-funds")), chainId: 8453, env: ARMED }).code, R.FROM_NOT_SIGNER);
  assert.equal(signSolverOperation(b, { signer: ok.signer, chainId: 8453, env: ARMED }).ok, true);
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
  assert.equal(base({ plan: { ...PLAN, executorCalldata: `0xdeadbeef${EXEC.slice(10)}` } }).code, R.PLAN_SELECTOR_NOT_ALLOWED);
  assert.equal(base({ plan: { ...PLAN, executorCalldata: "0x" } }).code, R.PLAN_SELECTOR_NOT_ALLOWED);
  assert.equal(base({ plan: { ...PLAN, minNetProfit: 0n } }).code, R.BAD_MIN_NET);
  assert.equal(base({ bid: { ...BID, bidAmount: 0n } }).code, R.BAD_BID);
  assert.equal(base({ bid: { ...BID, bidAmount: 1 } }).code, R.BAD_BID, "numbers are BigInt only");
  assert.equal(base({ bidFormat: "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913" }).code, R.BID_TOKEN_MISMATCH);
  assert.equal(base({ bidFormat: ZERO }).ok, true);
  for (const solver of [ZERO, a.atlas, "0x6e1886aeca75160baa5610b7c1d3a895198c61cf"]) assert.equal(base({ solver }).code, R.BAD_SOLVER);
  assert.equal(base({ from: ZERO }).code, R.BAD_FIELD);
  assert.equal(base({ from: "0x123" }).code, R.BAD_FIELD);
});

test("chain and domain mismatches refuse; a tampered op never signs", () => {
  const b = base();
  const d = atlasDomain(8453);
  for (const bad of [{ ...d, name: "Atlas" }, { ...d, version: "1.6.3" }, { ...d, chainId: 42161 }, { ...d, verifyingContract: atlasDomain(42161).verifyingContract }]) {
    assert.equal(solverOpDigest(b.op, { chainId: 8453, domain: bad }).code, R.DOMAIN_MISMATCH);
    assert.equal(base({ domain: bad }).code, R.DOMAIN_MISMATCH);
    assert.equal(signSolverOperation(b, { signer: TEST_SIGNER, chainId: 8453, env: ARMED, domain: bad }).code, R.DOMAIN_MISMATCH);
  }
  assert.equal(solverOpDigest(b.op, { chainId: 8453, domain: d }).digest, b.digest);
  assert.equal(signSolverOperation(b, { signer: TEST_SIGNER, chainId: 42161, env: ARMED }).code, R.CHAIN_MISMATCH);
  assert.equal(solverOpDigest(b.op, { chainId: 56 }).code, R.CHAIN_NOT_PINNED);
  assert.notEqual(solverOpDigest(b.op, { chainId: 42161 }).digest, b.digest, "same op, other chain: other digest");
  const a = auctionAt(1);
  assert.equal(buildSolverOperation({ auction: { ...a, chainId: 56 }, plan: PLAN, bid: BID, from: TEST_SIGNER.address, solver: F843.solver }).code, R.CHAIN_NOT_PINNED);
  assert.equal(base({ auction: { ...a, atlas: "0xc05ddbe9745ce9db45c32f5e4c1da7a3c4fda220" } }).code, R.ATLAS_MISMATCH);
  assert.equal(base({ auction: { ...a, control: "0xe15bba987c002ecc3586e81244517877d294d291" } }).code, R.CONTROL_MISMATCH, "Arbitrum control on a Base auction");
  assert.equal(base({ auction: { ...a, ok: false } }).code, R.BAD_AUCTION);
  const tampered = { ...b, op: { ...b.op, bidAmount: b.op.bidAmount + 1n } };
  assert.equal(signSolverOperation(tampered, { signer: TEST_SIGNER, chainId: 8453, env: ARMED }).code, R.DIGEST_MISMATCH);
  assert.equal(signSolverOperation({ ...b, op: { ...b.op, data: `${b.op.data}00` } }, { signer: TEST_SIGNER, chainId: 8453, env: ARMED }).code, R.DIGEST_MISMATCH);
  assert.ok(Object.isFrozen(b) && Object.isFrozen(b.op));
});

test("structural: the module has no network, transport or submission path (P9 wires submission)", () => {
  const src = fs.readFileSync(MODULE_PATH, "utf8");
  for (const bad of ["fetch(", "WebSocket", "solver_submitSolverOperation", "eth_send", "node:http", "node:net", "keeper_runner", "process.exit"]) {
    assert.equal(src.includes(bad), false, `forbidden: ${bad}`);
  }
  const imports = [...src.matchAll(/^(?:import|\}) .*?from "([^"]+)";$/gm)].map((m) => m[1]);
  assert.deepEqual(imports.sort(), ["./atlas_svr_client.mjs", "./evm_live_signer.mjs", "node:fs", "node:path"]);
});
