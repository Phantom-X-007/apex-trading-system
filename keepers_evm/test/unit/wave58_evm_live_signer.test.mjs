/**
 * Wave 58 PR-B8 (Lane B): zero-dependency EVM live signer + ApexAtomicFlashExecutorV3 encoder + keepers_evm armed
 * wiring. Offline: every RPC / relay is the in-memory mock in ./live_harness.mjs. Reference vectors were produced with
 * ethers v6.17 and are pinned here; when mev_bot/node_modules/ethers exists (CI runs `npm ci` there) the suite also
 * cross-checks live against ethers.
 */
import test from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { inspect } from "node:util";
import { fileURLToPath, pathToFileURL } from "node:url";

import * as S from "../../evm_live_signer.mjs";
import * as E from "../../executor_v3_encoder.mjs";
import { buildKeeperLivePlans, keeperLiveSpec, parseSkyTakes, resolveKeeperBeneficiary } from "../../keeper_live_plans.mjs";
import { attestingFetch, signerSeesScan } from "./attested_multicall_fixture.mjs";
import { CHAINLINK_ETH_USD_MAINNET, LIVE_BROADCAST_CAPABLE, loadRunnerConfig, main as runKeeperMain, openKeeperLive, runKeeperCycle } from "../../keeper_runner.mjs";
import { MULTICALL3_ADDRESS, createKeeperBreaker, encodeDynamicBytes, makeEvmRpc, padBool, padUint256 } from "../../evm_rpc.mjs";
import { GWEI, RELAY_URL, RELAY2_URL, RPC_URL, RPC_URL_B, SEQUENCER_URL, armedEnv, createMockEvm, headHashOf, tempDir, testKey, word, writeKeyFile } from "./live_harness.mjs";
import { pegKeeperRow } from "./pegkeeper_membership_fixture.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, "..", "..", "..");
const WAD = 10n ** 18n;
const MAXU = (1n << 256n) - 1n;

async function loadEthers() {
  const candidates = [process.env.APEX_ETHERS_MODULE, path.join(ROOT, "mev_bot", "node_modules", "ethers", "lib.esm", "index.js")].filter(Boolean);
  for (const c of candidates) {
    try {
      if (fs.existsSync(c)) return (await import(pathToFileURL(c).href)).ethers;
    } catch {
      // fall through: the pinned vectors still verify
    }
  }
  return null;
}
const ethers = await loadEthers();

// ---------------------------------------------------------------------------------------------------------------
// Keccak-256
// ---------------------------------------------------------------------------------------------------------------
test("Keccak-256 is Ethereum Keccak (0x01 pad), not NIST SHA3-256 (0x06): official vectors + block boundaries", () => {
  assert.equal(S.keccak256Hex(new Uint8Array()), "0xc5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470");
  assert.equal(S.keccak256Hex(S.utf8Bytes("abc")), "0x4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45");
  assert.equal(S.keccak256Hex(S.utf8Bytes("The quick brown fox jumps over the lazy dog")), "0x4d741b6f1eb29cb2a9b9911c82f56fa8d73b04959d3d9d222895df6c0b28aa15");
  // NIST SHA3-256("") differs: the domain byte matters
  const nist = `0x${crypto.createHash("sha3-256").update("").digest("hex")}`;
  assert.equal(nist, "0xa7ffc6f8bf1ed76651c14756a061d662f580ff4de43b49fa82d80a4b80f8434a");
  assert.notEqual(S.keccak256Hex(new Uint8Array()), nist);
  // rate = 136 bytes: 135 (one pad byte 0x81), 136 (full extra pad block), 137, multi-block
  const pinned = {
    1: "0x3ac225168df54212a25c1c01fd35bebfea408fdac2e31ddd6f80a4bbf9a5f1cb",
    135: "0x34367dc248bbd832f4e3e69dfaac2f92638bd0bbd18f2912ba4ef454919cf446",
    136: "0xa6c4d403279fe3e0af03729caada8374b5ca54d8065329a3ebcaeb4b60aa386e",
    137: "0xd869f639c7046b4929fc92a4d988a8b22c55fbadb802c0c66ebcd484f1915f39",
    272: "0xcf7fcd4f705ee749930d19ca84561a9bf62516bd90a471545fa2f49fdc7e63c8",
    300: "0x5b7e0e47a96f32a88b4f14ca177982790807c40e1a105742ba0fc1babe1ef826",
  };
  for (const [n, h] of Object.entries(pinned)) assert.equal(S.keccak256Hex(new Uint8Array(Number(n)).fill(0x61)), h, `len ${n}`);
  assert.equal(S.functionSelector("transfer(address,uint256)"), "0xa9059cbb");
  assert.equal(S.functionSelector("approve(address,uint256)"), "0x095ea7b3");
});

test("Keccak-256 cross-check against ethers v6 on random inputs (when mev_bot/node_modules/ethers is installed)", { skip: !ethers && "ethers not installed (pinned vectors above still verify)" }, () => {
  for (let len = 0; len < 420; len += 7) {
    const b = crypto.randomBytes(len);
    assert.equal(S.keccak256Hex(new Uint8Array(b)), ethers.keccak256(b));
  }
});

// ---------------------------------------------------------------------------------------------------------------
// secp256k1 / EIP-1559 / EIP-191
// ---------------------------------------------------------------------------------------------------------------
test("secp256k1 address derivation: well-known keys 1, 2, 3 and EIP-55 checksums", () => {
  const k = (n) => `0x${n.toString(16).padStart(64, "0")}`;
  assert.equal(S.createSigner(k(1)).address, "0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf");
  assert.equal(S.createSigner(k(2)).address, "0x2B5AD5c4795c026514f8317c7a215E218DcCD6cF");
  assert.equal(S.createSigner(k(3)).address, "0x6813Eb9362372EEF6200f3b1dbC3f819671cBA69");
  assert.equal(S.toChecksumAddress("0x5aaeb6053f3e94c9b9a09f33669435e7ef1beaed"), "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed");
  assert.equal(S.isValidAddress("0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed"), true);
  assert.equal(S.isValidAddress("0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAeD"), false, "bad mixed-case checksum is refused");
  assert.equal(S.isValidAddress(S.ZERO_ADDRESS), false);
  assert.throws(() => S.createSigner(k(0)), /KEY_OUT_OF_RANGE/);
  assert.throws(() => S.createSigner(`0x${S.SECP256K1.N.toString(16)}`), /KEY_OUT_OF_RANGE/);
  assert.throws(() => S.createSigner("0x1234"), /KEY_MALFORMED/);
});

test("RFC 6979 deterministic, low-s (s <= n/2), yParity in {0,1}, recoverable signatures over 150 random digests", () => {
  for (let i = 0; i < 150; i++) {
    const signer = S.createSigner(`0x${crypto.randomBytes(32).toString("hex")}`);
    const digest = new Uint8Array(crypto.randomBytes(32));
    const a = signer.signDigest(digest);
    const b = signer.signDigest(digest);
    assert.deepEqual(a, b, "RFC 6979 is deterministic");
    assert.ok(a.s > 0n && a.s <= S.SECP256K1.HALF_N, "low-s");
    assert.ok(a.yParity === 0 || a.yParity === 1);
    assert.equal(S.recoverAddress(digest, a), signer.address);
    assert.notEqual(S.recoverAddress(digest, { ...a, yParity: 1 - a.yParity }), signer.address);
  }
});

test("EIP-1559 type-2 signing reproduces ethers v6 byte-for-byte (pinned vectors) and the pre-send hash", () => {
  const signer = S.createSigner(testKey("vector"));
  assert.equal(signer.address, "0x86da81F336892212eCd78609E2c5903b50D3fE7f");
  const tx = {
    chainId: 1n, nonce: 7, maxPriorityFeePerGas: 1_500_000_000n, maxFeePerGas: 42_000_000_000n, gasLimit: 321_000n,
    to: "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed", value: 123_456_789n, data: `0xed998908${"00".repeat(96)}`, accessList: [],
  };
  const s1 = signer.signEip1559(tx);
  assert.equal(s1.rawTx, "0x02f8d501078459682f008509c76524008304e5e8945aaeb6053f3e94c9b9a09f33669435e7ef1beaed84075bcd15b864ed998908000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000c001a0f7bb2a6c700dd14efa7182d7d08321e7fd42773d8f0cf8e28f669289a0be8334a011f5121f65fa84e563c465b9f5878a265c441d1b9a301e0fd2767ec690e9662d");
  assert.equal(s1.txHash, "0xece273589726291949e73e98d7000dd6c74e231a8c9459be54ce3d998374b0ff");
  assert.equal(S.keccak256Hex(s1.rawTx), s1.txHash, "txHash = keccak256(raw) is known before any send");
  const s2 = signer.signEip1559({ ...tx, chainId: 8453n, nonce: 0, accessList: [{ address: "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed", storageKeys: [`0x${"01".padStart(64, "0")}`] }] });
  assert.equal(s2.txHash, "0x6f0e01dc71ba51cc358634a4815700fe9f8f7b72af64456700860ad5950a4a17");
  const parsed = S.parseSignedEip1559(s1.rawTx);
  assert.equal(parsed.from, signer.address);
  assert.equal(parsed.tx.nonce, 7n);
  assert.equal(parsed.tx.to, "0x5aaeb6053f3e94c9b9a09f33669435e7ef1beaed");
  assert.equal(parsed.hash, s1.txHash);
  assert.throws(() => signer.signEip1559({ ...tx, maxPriorityFeePerGas: 50n * GWEI }), /maxPriorityFeePerGas exceeds/);
  assert.throws(() => signer.signEip1559({ ...tx, to: S.ZERO_ADDRESS }), /BAD_ADDRESS/);
  assert.equal(signer.signPersonalMessage(`0x${"ab".repeat(32)}`), "0xa7d0eff9152f2f6cd25cc065d613f60f91800660b7044f876a9ee6be647810e331f4068d6af200d08d42813fc4223565817d183a81b04ea6b8a0c4bf3db4ac1f1b");
});

test("EIP-1559 signing cross-checked live against ethers.Wallet / ethers.Transaction.from (when installed)", { skip: !ethers && "ethers not installed" }, async () => {
  for (let i = 0; i < 12; i++) {
    const key = `0x${crypto.randomBytes(32).toString("hex")}`;
    const ours = S.createSigner(key);
    const theirs = new ethers.Wallet(key);
    assert.equal(ours.address, theirs.address);
    assert.equal(ours.address, theirs.signingKey.publicKey && ethers.computeAddress(theirs.signingKey.publicKey));
    const tx = { type: 2, chainId: BigInt(1 + i * 1000), nonce: i, maxPriorityFeePerGas: BigInt(i) * GWEI, maxFeePerGas: 90n * GWEI, gasLimit: 60_000n + BigInt(i), to: `0x${crypto.randomBytes(20).toString("hex")}`, value: BigInt(i), data: `0x${crypto.randomBytes(i * 9).toString("hex")}`, accessList: [] };
    const mine = ours.signEip1559(tx);
    assert.equal(mine.rawTx, await theirs.signTransaction(tx));
    const back = ethers.Transaction.from(mine.rawTx);
    assert.equal(back.from, theirs.address);
    assert.equal(back.hash, mine.txHash);
  }
});

test("X-Flashbots-Signature = <address>:<EIP-191 sig of keccak256(body)>; verification rejects a tampered body", () => {
  const signer = S.createSigner(testKey("vector"));
  const body = '{"jsonrpc":"2.0","id":1,"method":"eth_sendBundle","params":[{"txs":["0x02"],"blockNumber":"0x1"}]}';
  const header = S.flashbotsSignatureHeader(signer, body);
  assert.equal(header, "0x86da81F336892212eCd78609E2c5903b50D3fE7f:0x902a3bafd5d2ea0fc1f8f143f330448306975f5991ff201a8fa8993f7f0fa238357795f626d3ad32b10754957dce7c2ca6b732690e527a8080c1a82b0711af1a1b");
  assert.equal(S.verifyFlashbotsSignatureHeader(header, body), signer.address);
  assert.equal(S.verifyFlashbotsSignatureHeader(header, body.replace("0x1", "0x2")), null);
  assert.equal(S.verifyFlashbotsSignatureHeader("garbage", body), null);
  if (ethers) {
    const [addr, sig] = header.split(":");
    assert.equal(ethers.verifyMessage(ethers.id(body), sig), addr);
  }
});

test("the key never leaks: JSON.stringify / util.inspect / Object.keys / loader errors show no key material", () => {
  const key = testKey("leak-check");
  const signer = S.createSigner(key);
  const hexBody = key.slice(2);
  assert.ok(!JSON.stringify(signer).includes(hexBody));
  assert.ok(!inspect(signer, { showHidden: true, depth: 5 }).includes(hexBody));
  assert.deepEqual(Object.keys(signer).sort(), ["address", "signDigest", "signEip1559", "signPersonalMessage", "toJSON"].sort());
  const dir = tempDir();
  try {
    const bad = path.join(dir, "bad.key");
    fs.writeFileSync(bad, `${hexBody.slice(0, 60)}zz\n`);
    let msg = "";
    try {
      S.loadSignerFromSource({ KEEPER_PRIVATE_KEY_FILE: bad }, { name: "KEEPER_PRIVATE_KEY_FILE", kind: "file" });
    } catch (err) {
      msg = String(err.message);
    }
    assert.match(msg, /KEEPER_PRIVATE_KEY_FILE/);
    assert.ok(!msg.includes(hexBody.slice(0, 16)));
    const good = writeKeyFile(dir, key);
    assert.equal(S.loadSignerFromSource({ X_PRIVATE_KEY_FILE: good }, { name: "X_PRIVATE_KEY_FILE", kind: "file" }).address, signer.address);
    assert.equal(S.loadSignerFromSource({ KEEPER_PRIVATE_KEY: key }, { name: "KEEPER_PRIVATE_KEY", kind: "env" }).address, signer.address);
    assert.deepEqual(S.describeKeySource({ KEEPER_PRIVATE_KEY_FILE: good, APEX_EVM_OPERATOR_PRIVATE_KEY: key }, S.keySourceCandidates("KEEPER")), { name: "KEEPER_PRIVATE_KEY_FILE", kind: "file" });
    assert.equal(S.describeKeySource({ APEX_EVM_OPERATOR_PRIVATE_KEY: key }, S.keySourceCandidates("KEEPER")), null, "W62 B2: the shared key is never a source");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("RLP: canonical encode / strict decode round-trip", () => {
  const item = [S.bigintToBytes(0n), S.bigintToBytes(127n), S.bigintToBytes(128n), new Uint8Array(56).fill(1), [new Uint8Array(0), [S.utf8Bytes("dog")]]];
  const enc = S.rlpEncode(item);
  const dec = S.rlpDecode(enc);
  assert.equal(S.bytesToHex(S.rlpEncode(dec)), S.bytesToHex(enc));
  assert.equal(S.bytesToHex(S.rlpEncode(S.utf8Bytes("dog"))), "0x83646f67");
  assert.equal(S.bytesToHex(S.rlpEncode([])), "0xc0");
  assert.throws(() => S.rlpDecode("0x8100"), /non-canonical/);
  assert.throws(() => S.rlpDecode("0x83646f6700"), /trailing/);
});

// ---------------------------------------------------------------------------------------------------------------
// ApexAtomicFlashExecutorV3 encoder vs the real contract
// ---------------------------------------------------------------------------------------------------------------
const SOL = fs.readFileSync(path.join(ROOT, "contracts", "ApexAtomicFlashExecutorV3.sol"), "utf8");

function solCanonical(name) {
  const m = new RegExp(`function ${name}\\s*\\(([\\s\\S]*?)\\)\\s*external`).exec(SOL);
  assert.ok(m, `${name} not found in the contract`);
  const types = m[1].split(",").map((p) => p.trim().split(/\s+/)[0]).filter(Boolean).map((t) => t.replace(/^Step\[\]$/, `${E.STEP_TUPLE}[]`));
  return `${name}(${types.join(",")})`;
}

test("V3 ABI: signatures, Step struct, enum constants, NATIVE, forbidden selectors and errors match ApexAtomicFlashExecutorV3.sol", () => {
  const struct = /struct Step \{([\s\S]*?)\}/.exec(SOL)[1].split("\n").map((l) => l.trim()).filter((l) => l && !l.startsWith("//")).map((l) => l.split(/\s+/)[0]);
  assert.equal(`(${struct.join(",")})`, E.STEP_TUPLE);
  for (const name of ["executeUniV4Unlock", "executeFlashSteps", "executeMorphoPreLiq", "executeBatchSteps"]) {
    assert.equal(E.V3_SIGNATURES[name], solCanonical(name), name);
    assert.equal(E.V3_SELECTORS[name], S.functionSelector(solCanonical(name)), name);
  }
  for (const [k, v] of Object.entries({ FLASH_MORPHO: 0, FLASH_BALANCER: 1, FLASH_AAVE: 2, FLASH_EULER: 3, MODE_CALL: 0, MODE_PAY: 1 })) {
    assert.match(SOL, new RegExp(`uint8 public constant ${k} = ${v};`), k);
  }
  assert.deepEqual(E.FLASH_KIND, { MORPHO: 0, BALANCER: 1, AAVE: 2, EULER: 3 });
  assert.equal(E.NATIVE, /address public constant NATIVE = (0x[0-9a-fA-F]{40});/.exec(SOL)[1].toLowerCase());
  const body = /function _isForbiddenSelector[\s\S]*?\n {4}\}/.exec(SOL)[0];
  const solSelectors = [...body.matchAll(/sel == (0x[0-9a-f]{8})/g)].map((m) => m[1]);
  assert.equal(solSelectors.length, 10);
  assert.deepEqual(E.FORBIDDEN_SELECTORS, solSelectors, "the 10 forbidden selectors are computed from their signatures and equal the contract's");
  const solErrors = [...SOL.matchAll(/^\s*error (\w+)\(([^)]*)\);/gm)].map((m) => `${m[1]}(${m[2].split(",").map((p) => p.trim().split(/\s+/)[0]).filter(Boolean).join(",")})`);
  assert.deepEqual(solErrors, E.V3_ERROR_SIGNATURES.filter((s) => !s.startsWith("Error(") && !s.startsWith("Panic(")));
});

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const sampleSteps = () => [
  E.STEP_BUILDERS.psmSellGem({ psm: A(0x51), gem: A(0x52), outToken: A(0x53), usr: A(0x99), amountIn: 1_000_000n }),
  E.STEP_BUILDERS.curveExchange({ pool: A(0x61), i: 0, j: 1, tokenIn: A(0x53), tokenOut: A(0x52) }),
];

test("V3 calldata round-trips through abiDecode for all 4 entrypoints and rejects unsafe plans client-side", () => {
  const steps = sampleSteps();
  const batch = E.encodeExecuteBatchSteps({ steps, profitToken: A(0x52), minProfit: 5n });
  assert.equal(batch.slice(0, 10), E.V3_SELECTORS.executeBatchSteps);
  const [decSteps, pt, mp] = E.abiDecode([`${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${batch.slice(10)}`);
  assert.equal(decSteps.length, 2);
  assert.equal(decSteps[0][0], A(0x51));
  assert.equal(decSteps[0][5], 36n, "LitePSM sellGem live gemAmt at byte 36");
  assert.equal(decSteps[1][5], 68n, "Curve exchange live dx at byte 68");
  assert.equal(pt, A(0x52));
  assert.equal(mp, 5n);
  const flash = E.encodeExecuteFlashSteps({ flashKind: E.FLASH_KIND.MORPHO, provider: A(0x71), loanToken: A(0x52), amount: 10n ** 12n, steps: sampleSteps().map((s, i) => (i === 0 ? { ...s, amountIn: 0n } : s)), profitToken: A(0x52), minProfit: 1n });
  const fd = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${flash.slice(10)}`);
  assert.equal(fd[0], 0n);
  assert.equal(fd[3], 10n ** 12n);
  const unlock = E.encodeExecuteUniV4Unlock({ poolManager: A(0x44), steps, profitToken: A(0x52), minProfit: 9n });
  const [pm, unlockData] = E.abiDecode(["address", "bytes", "address", "uint256"], `0x${unlock.slice(10)}`);
  assert.equal(pm, A(0x44));
  assert.equal(unlockData, E.encodeSteps(steps), "unlockData = abi.encode(Step[])");
  const pre = E.encodeExecuteMorphoPreLiq({ preLiquidation: A(0x81), borrower: A(0x82), seizedAssets: 777n, unwindSteps: [E.STEP_BUILDERS.curveExchange({ pool: A(0x61), i: 1, j: 0, tokenIn: A(0x52), tokenOut: A(0x53) })], loanToken: A(0x53), minProfit: 2n });
  const [preLiq, preData] = E.abiDecode(["address", "bytes", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${pre.slice(10)}`);
  assert.equal(preLiq, A(0x81));
  assert.deepEqual(E.abiDecode(["address", "uint256", "uint256"], preData), [A(0x82), 777n, 0n]);

  // refusals mirror on-chain reverts
  assert.throws(() => E.encodeExecuteBatchSteps({ steps, profitToken: A(0x52), minProfit: 0n }), /ZeroMinProfit/);
  assert.throws(() => E.encodeExecuteBatchSteps({ steps, profitToken: "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAeD", minProfit: 1n }), /valid checksum/);
  assert.throws(() => E.encodeExecuteBatchSteps({ steps: [{ ...steps[0], patchOffset: 2n }], profitToken: A(0x52), minProfit: 1n }), /BadPatch/);
  assert.throws(() => E.encodeExecuteBatchSteps({ steps: [{ ...steps[0], mode: 2 }], profitToken: A(0x52), minProfit: 1n }), /mode/);
  assert.throws(() => E.encodeExecuteBatchSteps({ steps: [{ ...steps[0], amountIn: 0n }], profitToken: A(0x52), minProfit: 1n }), /before any step produced one/);
  assert.throws(() => E.encodeExecuteFlashSteps({ flashKind: 4, provider: A(1), loanToken: A(2), amount: 1n, steps, profitToken: A(2), minProfit: 1n }), /flashKind/);
  assert.throws(() => E.encodeExecuteFlashSteps({ flashKind: 0, provider: A(1), loanToken: E.NATIVE, amount: 1n, steps, profitToken: A(2), minProfit: 1n }), /NATIVE/);
  assert.throws(() => E.encodeExecuteMorphoPreLiq({ preLiquidation: A(1), borrower: A(2), seizedAssets: 1n, repaidShares: 1n, unwindSteps: steps, loanToken: A(3), minProfit: 1n }), /exactly one/);
  for (const sig of E.FORBIDDEN_SELECTOR_SIGNATURES) {
    const bad = { target: A(0x91), tokenIn: S.ZERO_ADDRESS, tokenOut: S.ZERO_ADDRESS, mode: 0, amountIn: 1n, patchOffset: 0n, callData: `${S.functionSelector(sig)}${"00".repeat(64)}` };
    assert.throws(() => E.encodeExecuteBatchSteps({ steps: [bad], profitToken: A(0x52), minProfit: 1n }), /V3_FORBIDDEN_SELECTOR/, sig);
  }
  const d = E.decodeV3Revert(E.encodeV3Error("InsufficientProfit(uint256,uint256)", [123n, MAXU]));
  assert.deepEqual(d, { name: "InsufficientProfit", args: [123n, MAXU] });
  assert.equal(E.decodeV3Revert(E.encodeV3Error("TargetNotAllowed(address)", [A(5)])).args[0], A(5));
  assert.equal(E.decodeV3Revert("0xdeadbeef"), null);
});

test("V3 + EOA encoders cross-checked against ethers.Interface (when installed)", { skip: !ethers && "ethers not installed" }, () => {
  const STEP = "tuple(address target,address tokenIn,address tokenOut,uint8 mode,uint256 amountIn,uint256 patchOffset,bytes callData)";
  const iface = new ethers.Interface([
    `function executeBatchSteps(${STEP}[] steps, address profitToken, uint256 minProfit)`,
    `function executeFlashSteps(uint8 flashKind, address provider, address loanToken, uint256 amount, ${STEP}[] steps, address profitToken, uint256 minProfit)`,
    "function batch(tuple(address targetContract,address onBehalfOfAccount,uint256 value,bytes data)[] items)",
    "function bark(bytes32 ilk, address urn, address kpr)",
    "function update(address _beneficiary)",
  ]);
  const steps = sampleSteps();
  const tup = steps.map((s) => [s.target, s.tokenIn, s.tokenOut, s.mode, s.amountIn, s.patchOffset, s.callData]);
  assert.equal(E.encodeExecuteBatchSteps({ steps, profitToken: A(0x52), minProfit: 5n }), iface.encodeFunctionData("executeBatchSteps", [tup, A(0x52), 5n]));
  assert.equal(E.encodeExecuteFlashSteps({ flashKind: 3, provider: A(7), loanToken: A(0x53), amount: 99n, steps, profitToken: A(0x52), minProfit: 1n }), iface.encodeFunctionData("executeFlashSteps", [3, A(7), A(0x53), 99n, tup, A(0x52), 1n]));
  const items = [{ targetContract: A(0xe0), onBehalfOfAccount: S.ZERO_ADDRESS, value: 0n, data: E.encodeEvcEnableController({ account: A(0xaa), vault: A(0xbb) }) }];
  assert.equal(E.encodeEvcBatch(items), iface.encodeFunctionData("batch", [items.map((x) => [x.targetContract, x.onBehalfOfAccount, x.value, x.data])]));
  assert.equal(E.encodeDogBark({ ilk: "ETH-A", urn: A(1), kpr: A(2) }), iface.encodeFunctionData("bark", [ethers.encodeBytes32String("ETH-A"), A(1), A(2)]));
  assert.equal(E.encodePegKeeperUpdate({ beneficiary: A(3) }), iface.encodeFunctionData("update", [A(3)]));
});

test("EOA encoders: exact selectors (bark 0xed998908, redo 0xd843416d, PegKeeperV2 update(address) 0x1c1b8772) and EVC guards", () => {
  assert.equal(E.EOA_SELECTORS.dogBark, "0xed998908");
  assert.equal(E.EOA_SELECTORS.clipperRedo, "0xd843416d");
  assert.equal(E.EOA_SELECTORS.pegKeeperUpdate, "0x1c1b8772");
  assert.equal(E.EOA_SELECTORS.clipperTake, S.functionSelector("take(uint256,uint256,uint256,address,bytes)"));
  assert.equal(E.EOA_SELECTORS.evcBatch, S.functionSelector("batch((address,address,uint256,bytes)[])"));
  assert.equal(E.ilkToBytes32("ETH-A"), `0x4554482d41${"00".repeat(27)}`);
  const bark = E.encodeDogBark({ ilk: "ETH-A", urn: A(0x10), kpr: A(0x20) });
  assert.deepEqual(E.abiDecode(["bytes32", "address", "address"], `0x${bark.slice(10)}`), [`0x4554482d41${"00".repeat(27)}`, A(0x10), A(0x20)]);
  assert.throws(() => E.encodeEvcBatch([{ targetContract: A(1), data: `${S.functionSelector("setAccountOperator(address,address,bool)")}${"00".repeat(96)}` }]), /EOA_FORBIDDEN_SELECTOR/);
  // EthereumVaultConnector.sol allows onBehalfOfAccount == ZERO_ADDRESS ONLY on EVC self-calls
  const evcAddr = A(0xec0);
  assert.ok(E.encodeEvcBatch([{ targetContract: evcAddr, onBehalfOfAccount: S.ZERO_ADDRESS, data: E.encodeEvcEnableController({ account: A(1), vault: A(2) }) }], { evcAddress: evcAddr }).startsWith(E.EOA_SELECTORS.evcBatch));
  assert.throws(() => E.encodeEvcBatch([{ targetContract: A(0x5f), onBehalfOfAccount: S.ZERO_ADDRESS, data: "0x12345678" }], { evcAddress: evcAddr }), /EVC_NotAuthorized/);
  assert.throws(() => E.encodeClipperRedo({ id: 0n, kpr: A(1) }), /out of range/);
});

// ---------------------------------------------------------------------------------------------------------------
// OMS: journal, signer lock, HALT, telemetry, config
// ---------------------------------------------------------------------------------------------------------------
test("durable journal: fsync'd record survives a restart, blocks sends, corrupt file fails closed, settle clears", () => {
  const dir = tempDir();
  try {
    const file = S.pendingJournalPath(dir, 1, A(0xabc));
    const j = S.createPendingJournal(file);
    j.load();
    assert.equal(j.blockReason(), null);
    const hash = `0x${"ab".repeat(32)}`;
    assert.equal(j.write({ chainId: 1, hash, nonce: 3, from: A(0xabc), state: "SIGNED" }), true);
    assert.match(j.blockReason(), /PENDING_TX_UNRECONCILED/);
    const restarted = S.createPendingJournal(file);
    restarted.load();
    assert.equal(restarted.record().hash, hash, "the record survives a restart");
    assert.equal(restarted.record().schema, S.PENDING_TX_SCHEMA);
    assert.equal(restarted.update({ state: "BROADCAST" }), true);
    assert.equal(S.createPendingJournal(file).load().record.state, "BROADCAST");
    assert.equal(restarted.settle(hash), true);
    assert.equal(fs.existsSync(file), false);
    fs.writeFileSync(file, "{not json");
    const corrupt = S.createPendingJournal(file);
    corrupt.load();
    assert.match(corrupt.blockReason(), /PENDING_TX_RECORD_CORRUPT/);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("exclusive signer lock per (chainId, address): live holder refuses, dead holder reaped, .reap leftovers cleaned", () => {
  const dir = tempDir();
  try {
    const addr = A(0xfeed);
    assert.equal(path.basename(S.signerLockPath(1, addr, dir)), `.signer_lock_1_${addr}.lock`);
    const a = S.acquireSignerLock({ chainId: 1, address: addr, dir, pid: 1111, isAlive: () => true });
    assert.equal(a.ok, true);
    const b = S.acquireSignerLock({ chainId: 1, address: addr, dir, pid: 2222, isAlive: (p) => p === 1111 });
    assert.equal(b.ok, false);
    assert.match(b.reason, /SIGNER_LOCK_HELD: pid 1111/);
    assert.equal(S.acquireSignerLock({ chainId: 8453, address: addr, dir, pid: 2222, isAlive: () => true }).ok, true, "another chain is another lock");
    // holder 1111 died: 2222 reaps it under .reap and takes the lock
    const c = S.acquireSignerLock({ chainId: 1, address: addr, dir, pid: 2222, isAlive: () => false });
    assert.equal(c.ok, true);
    assert.equal(JSON.parse(fs.readFileSync(c.file, "utf8")).pid, 2222);
    assert.equal(fs.existsSync(`${c.file}.reap`), false);
    c.release();
    assert.equal(fs.existsSync(c.file), false);
    // a dead reaper's leftover .reap is cleaned before reaping
    S.acquireSignerLock({ chainId: 1, address: addr, dir, pid: 3333, isAlive: () => true });
    fs.writeFileSync(`${c.file}.reap`, JSON.stringify({ pid: 4444 }));
    const d = S.acquireSignerLock({ chainId: 1, address: addr, dir, pid: 5555, isAlive: (p) => p === 5555 });
    assert.equal(d.ok, true);
    // corrupt lock refuses
    d.release();
    fs.writeFileSync(c.file, "garbage");
    assert.match(S.acquireSignerLock({ chainId: 1, address: addr, dir, pid: 6666 }).reason, /SIGNER_LOCK_CORRUPT/);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("HALT probes fail closed: present file halts, ENOENT passes, any other stat error (EACCES / ENOTDIR) halts", () => {
  const dir = tempDir();
  try {
    const stateDir = path.join(dir, "paper", "keepers_evm");
    const files = S.defaultHaltFiles({ stateDir, repoRoot: dir });
    assert.ok(files.includes(path.join(dir, "state", "paper", "GLOBAL_HALT")));
    assert.ok(files.includes(path.join(dir, "paper", "GLOBAL_HALT")), "the supervisor's state root GLOBAL_HALT is obeyed too");
    assert.ok(files.includes(path.join(dir, "state", "paper", "mev_bot", "HALT")));
    assert.ok(files.includes(path.join(stateDir, "HALT")));
    assert.equal(S.probeHalt(files).halted, false);
    fs.mkdirSync(path.join(dir, "paper"), { recursive: true });
    fs.writeFileSync(path.join(dir, "paper", "GLOBAL_HALT"), "stop\n");
    assert.match(S.probeHalt(files).reason, /HALT_FILE_PRESENT:paper\/GLOBAL_HALT/);
    fs.rmSync(path.join(dir, "paper", "GLOBAL_HALT"));
    const eacces = { statSync: () => { const e = new Error("denied"); e.code = "EACCES"; throw e; } };
    const r = S.probeHalt([path.join(dir, "unreadable", "GLOBAL_HALT")], { fsImpl: eacces });
    assert.equal(r.halted, true);
    assert.match(r.reason, /HALT_PROBE_ERROR:EACCES/);
    if (process.platform !== "win32") {
      fs.writeFileSync(path.join(dir, "blocker"), "a file, not a directory");
      assert.match(S.probeHalt([path.join(dir, "blocker", "HALT")]).reason, /HALT_PROBE_ERROR:ENOTDIR/);
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("gas telemetry: exact wei string + gasObservedAtMs only while fresh (<= 30 s); unread / stale / malformed omit both", async () => {
  let clock = 1_000_000;
  let balance = "0x29a2241af62c0000"; // 3 ETH
  let reads = 0;
  const rpc = { call: async () => { reads += 1; return balance; } };
  const t = S.createGasTelemetry({ rpc, address: A(1), floorWei: WAD, now: () => clock });
  assert.equal("gas_balance_base_units" in t.fields(), false, "unread -> omitted");
  await Promise.all([t.refresh(), t.refresh()]);
  assert.equal(reads, 1, "single flight");
  assert.equal(t.fields().gas_balance_base_units, "3000000000000000000");
  assert.equal(t.fields().gasObservedAtMs, 1_000_000);
  assert.equal(t.fields().gasFloorBreached, false);
  clock += 30_001;
  assert.equal("gas_balance_base_units" in t.fields(), false, "stale > 30 s -> omitted (supervisor: MISSING_TELEMETRY_FAIL_CLOSED)");
  assert.equal("gasObservedAtMs" in t.fields(), false);
  balance = "not-a-quantity";
  await t.refresh();
  assert.equal("gas_balance_base_units" in t.fields(), false);
  assert.equal(t.fields().gasError, "BALANCE_MALFORMED");
  assert.ok(!JSON.stringify(t.fields()).includes("null,\"gas_balance_base_units\""));
});

test("live config preflight (no I/O): key, https-only endpoints without userinfo, private relays, public-mempool opt-in, V3 executor", () => {
  const spec = keeperLiveSpec({});
  assert.deepEqual(S.loadEvmLiveConfig({ KEEPER_LIVE_ARMED: "0" }, spec).armed, false);
  const missing = S.loadEvmLiveConfig({ KEEPER_LIVE_ARMED: "1" }, spec);
  assert.equal(missing.ok, false);
  assert.ok(missing.problems.some((p) => /no operator key/.test(p)));
  assert.ok(missing.problems.some((p) => /no RPC/.test(p)));
  assert.ok(missing.problems.some((p) => /no private relay/.test(p)));
  const leaky = S.loadEvmLiveConfig({
    KEEPER_LIVE_ARMED: "1", KEEPER_PRIVATE_KEY_FILE: "/k", KEEPER_LIVE_RPC_URLS_1: "http://node.example.invalid/SECRET123",
    KEEPER_RELAYS_1: "fb=https://user:pw@relay.example.invalid",
  }, spec);
  assert.ok(leaky.problems.some((p) => /PLAINTEXT_NON_LOOPBACK/.test(p)));
  assert.ok(leaky.problems.some((p) => /USERINFO_NOT_ALLOWED/.test(p)));
  assert.ok(!JSON.stringify(leaky.problems).includes("SECRET123") && !JSON.stringify(leaky.problems).includes("pw@"), "URLs are redacted in problems");
  const pub = S.loadEvmLiveConfig({ KEEPER_LIVE_ARMED: "1", KEEPER_PRIVATE_KEY_FILE: "/k", KEEPER_LIVE_RPC_URLS_1: RPC_URL, KEEPER_SUBMIT_MODE_1: "public" }, spec);
  assert.ok(pub.problems.some((p) => /explicit opt-in KEEPER_ALLOW_PUBLIC_MEMPOOL_1=1/.test(p)));
  const ok = S.loadEvmLiveConfig(armedEnv("KEEPER", { keyFile: "/k" }), spec);
  assert.equal(ok.ok, true, ok.problems.join("; "));
  assert.equal(ok.config.chains.get(1).maxPriorityFeeWei, 2n * GWEI, "keepers default to KEEPER_ETH_MAX_PRIORITY_GWEI (2)");
  const v3spec = { ...spec, requiresV3: () => true };
  assert.ok(S.loadEvmLiveConfig(armedEnv("KEEPER", { keyFile: "/k" }), v3spec).problems.some((p) => /APEX_EXECUTOR_V3_ADDRESS_1/.test(p)));
  assert.throws(() => S.resolveLiveArming({ KEEPER_LIVE_ARMED: "1" }, spec), /LIVE_ARMED_REFUSED/);
  assert.throws(() => S.resolveLiveArming(armedEnv("KEEPER", { keyFile: "/k" }), spec, { sampleMode: true }), /never runs on offline sample/);
  assert.deepEqual(S.resolveLiveArming({ KEEPER_LIVE_ARMED: "0" }, spec), { armed: false, config: null });
  assert.deepEqual(S.resolveLiveArming({ KEEPER_LIVE_ARMED: "true" }, spec), { armed: false, config: null }, "malformed values stay with the bot's own disarmed guard");
  assert.equal(S.scanPlaneEnv({ KEEPER_LIVE_ARMED: "1", X: "y" }, "KEEPER_LIVE_ARMED").KEEPER_LIVE_ARMED, "0");
  assert.equal(S.computePriorityBid({ expectedProfitWei: 10n ** 16n, gasLimit: 300_000n, baseFeeWei: 10n * GWEI, minPriorityWei: 0n, maxPriorityWei: 5n * GWEI, bidBps: 5_000 }), 5n * GWEI, "bids are capped");
  assert.equal(S.computePriorityBid({ expectedProfitWei: null, gasLimit: 300_000n, baseFeeWei: GWEI, minPriorityWei: GWEI / 100n, maxPriorityWei: GWEI, bidBps: 5_000 }), GWEI / 100n);
});

// ---------------------------------------------------------------------------------------------------------------
// Live session end to end (mock chain + private relays)
// ---------------------------------------------------------------------------------------------------------------
async function openSession({ dir, mock, prefix = "KEEPER", spec = keeperLiveSpec({}), executor = null, extraEnv = {}, haltFiles = [], breaker, clock } = {}) {
  const keyFile = writeKeyFile(dir);
  // W65: the call policy only admits configured callees; the test pools 0x9001..0x9004 are configured PegKeeper pools
  const pools = JSON.stringify([0x9001, 0x9002, 0x9003, 0x9004].map((n) => pegKeeperRow(A(n))));
  const env = armedEnv(prefix, { keyFile, executor, extra: { KEEPER_PEGKEEPER_POOLS_JSON: pools, ...extraEnv } });
  const arming = S.resolveLiveArming(env, executor ? { ...spec, requiresV3: () => true } : spec);
  const events = [];
  const session = await S.openEvmLiveSession({
    config: arming.config, env, stateDir: path.join(dir, "state"),
    deps: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles, breaker, onEvent: (e) => events.push(e), now: clock },
  });
  return { session, env, events };
}

test("EOA plan end to end: re-simulated, capped, signed, journaled BEFORE send, bundled to every relay with a valid X-Flashbots-Signature", async () => {
  const dir = tempDir();
  const pool = A(0x9001);
  const mock = createMockEvm({ onCall: ({ to }) => (to === pool ? { result: `0x${word(50n * WAD)}` } : null) });
  const { session } = await openSession({ dir, mock });
  try {
    assert.equal(session.signerAddress, mock.signer.address);
    const res = await session.executePlans([{ id: "pk", source: "curve_pegkeeper_v2", chainId: 1, kind: "EOA", to: pool, data: E.encodePegKeeperUpdate({ beneficiary: mock.signer.address }), value: 0n, expectedProfitWei: 10n ** 16n }]);
    assert.equal(res.broadcast, 1, JSON.stringify(res.results));
    const r = res.results[0];
    assert.equal(r.outcome, "BROADCAST");
    assert.equal(r.nonce, 0);
    assert.equal(mock.state.relayLog.length, 4, "2 relays x 2 target blocks");
    for (const e of mock.state.relayLog) {
      assert.equal(e.method, "eth_sendBundle");
      assert.equal(e.signedBy, S.createSigner(testKey("relay-auth")).address, "every relay request carries a verifying X-Flashbots-Signature");
      assert.notEqual(e.signedBy, mock.signer.address, "W62 B4: signed by the dedicated relay auth key, never the funds key");
      assert.deepEqual(e.params[0].revertingTxHashes, []);
    }
    assert.deepEqual([...new Set(mock.state.relayLog.map((e) => e.params[0].blockNumber))].sort(), [S.toQuantity(20_000_001n), S.toQuantity(20_000_002n)]);
    const sent = S.parseSignedEip1559(mock.bundleTxs()[0]);
    assert.equal(sent.from, mock.signer.address);
    assert.equal(sent.hash, r.txHash);
    assert.equal(sent.tx.to, pool);
    assert.equal(sent.tx.maxPriorityFeePerGas, 2n * GWEI, "priority bid capped at KEEPER_ETH_MAX_PRIORITY_GWEI");
    assert.equal(sent.tx.maxFeePerGas, 22n * GWEI);
    assert.equal(sent.tx.gasLimit, 300_000n, "+20% on eth_estimateGas");
    assert.equal(mock.state.sequencerLog.length, 0, "chain 1 never touches eth_sendRawTransaction");
    const rec = session.journal(1).record();
    assert.equal(rec.hash, r.txHash);
    assert.equal(rec.state, "BROADCAST");
    // second cycle: one in flight -> blocked, never resent
    const again = await session.executePlans([{ id: "pk2", chainId: 1, kind: "EOA", to: pool, data: E.encodePegKeeperUpdate({ beneficiary: mock.signer.address }), expectedProfitWei: 10n ** 16n }]);
    assert.equal(again.results[0].outcome, "BLOCKED_PENDING");
    assert.equal(mock.state.relayLog.length, 4);
  } finally {
    session.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("restart reconciliation: lookup first, never a blind resend (pending -> expired -> fresh nonce; mined -> breaker charged)", async () => {
  const dir = tempDir();
  const pool = A(0x9002);
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }) });
  const breakerLog = [];
  const breaker = { check: () => ({ ok: true }), recordRevert: (x) => breakerLog.push(["revert", x.gasCostWei]), recordSuccess: () => breakerLog.push(["success"]) };
  const plan = (id) => ({ id, chainId: 1, kind: "EOA", to: pool, data: E.encodePegKeeperUpdate({ beneficiary: mock.signer.address }), expectedProfitWei: 10n ** 16n });
  let s1 = await openSession({ dir, mock, breaker });
  const first = (await s1.session.executePlans([plan("a")])).results[0];
  assert.equal(first.outcome, "BROADCAST");
  s1.session.close();
  const sentBefore = mock.state.relayLog.length;

  // restart while the bundle window is still open: the record blocks; nothing is resent
  let s2 = await openSession({ dir, mock, breaker });
  assert.equal(s2.session.journal(1).record().hash, first.txHash);
  assert.equal((await s2.session.executePlans([plan("b")])).results[0].outcome, "BLOCKED_PENDING");
  assert.equal(mock.state.relayLog.length, sentBefore);
  s2.session.close();

  // the target blocks passed unmined and the nonce is unused: the record expires, the next plan reuses nonce 0
  mock.state.headNumber += 5n;
  mock.state.baseFeeWei = 12n * GWEI;
  s2 = await openSession({ dir, mock, breaker });
  assert.equal(s2.session.journal(1).record(), null, "expired on startup reconciliation");
  const second = (await s2.session.executePlans([plan("c")])).results[0];
  assert.equal(second.outcome, "BROADCAST");
  assert.equal(second.nonce, 0);
  assert.notEqual(second.txHash, first.txHash);
  assert.ok(!mock.bundleTxs().slice(sentBefore).some((raw) => S.keccak256Hex(raw) === first.txHash), "the old transaction is never resent");
  // mined with status 0 -> charged to the breaker, record settled, next nonce
  mock.mine(second.txHash, 0, 200_000n, 11n * GWEI);
  const third = (await s2.session.executePlans([plan("d")])).results[0];
  assert.deepEqual(breakerLog, [["revert", 200_000n * 11n * GWEI]]);
  assert.equal(third.outcome, "BROADCAST");
  assert.equal(third.nonce, 1);
  mock.mine(third.txHash, 1);
  await s2.session.reconcileAll();
  assert.deepEqual(breakerLog.at(-1), ["success"]);
  s2.session.close();
  fs.rmSync(dir, { recursive: true, force: true });
});

test("GLOBAL_HALT / bot HALT / unknown pending nonce / gas caps / unprofitable / failed simulation never sign", async () => {
  const dir = tempDir();
  const pool = A(0x9003);
  let revert = false;
  const mock = createMockEvm({ onCall: () => (revert ? { revert: E.encodeV3Error("Error(string)", ["nope"]) } : { result: `0x${word(1n)}` }) });
  const globalHalt = path.join(dir, "paper", "GLOBAL_HALT");
  const { session } = await openSession({ dir, mock, haltFiles: [globalHalt] });
  const plan = (extra = {}) => ({ id: "x", chainId: 1, kind: "EOA", to: pool, data: E.encodePegKeeperUpdate({ beneficiary: mock.signer.address }), expectedProfitWei: 10n ** 16n, ...extra });
  try {
    fs.mkdirSync(path.dirname(globalHalt), { recursive: true });
    fs.writeFileSync(globalHalt, "fleet halt\n");
    assert.equal((await session.executeOne(plan())).outcome, "HALTED");
    fs.rmSync(globalHalt);
    mock.state.pendingNonce = 1n;
    assert.match((await session.executeOne(plan())).reason, /UNKNOWN_PENDING_TX/);
    mock.state.pendingNonce = null;
    mock.state.baseFeeWei = 70n * GWEI;
    assert.match((await session.executeOne(plan())).reason, /BASE_FEE_ABOVE_CAP/);
    mock.state.baseFeeWei = 10n * GWEI;
    assert.equal((await session.executeOne(plan({ expectedProfitWei: 10n ** 12n }))).outcome, "UNPROFITABLE");
    assert.equal((await session.executeOne(plan({ expectedProfitWei: undefined }))).outcome, "PLAN_INVALID", "EOA plans need an expected profit");
    revert = true;
    assert.equal((await session.executeOne(plan())).outcome, "SIMULATION_FAILED");
    revert = false;
    mock.state.estimateGas = 5_000_000n;
    assert.match((await session.executeOne(plan())).reason, /GAS_LIMIT_ABOVE_CAP/);
    mock.state.estimateGas = 250_000n;
    assert.equal(mock.state.relayLog.length, 0, "nothing was ever signed or sent");
    assert.equal(session.journal(1).record(), null);
  } finally {
    session.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("a HALT that appears after signing but before broadcast: nothing leaves the process and the record is cleared", async () => {
  const dir = tempDir();
  const pool = A(0x9004);
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }) });
  const halt = path.join(dir, "late", "HALT");
  let probes = 0;
  const fsImpl = { ...fs, statSync: (f, ...rest) => {
    if (f === halt) {
      probes += 1;
      if (probes >= 3) return { isFile: () => true };
      const e = new Error("ENOENT");
      e.code = "ENOENT";
      throw e;
    }
    return fs.statSync(f, ...rest);
  } };
  const keyFile = writeKeyFile(dir);
  const env = armedEnv("KEEPER", { keyFile, extra: { KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([pegKeeperRow(pool)]) } });
  const arming = S.resolveLiveArming(env, keeperLiveSpec({}));
  const session = await S.openEvmLiveSession({ config: arming.config, env, stateDir: path.join(dir, "state"), deps: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [halt], fsImpl } });
  try {
    const r = await session.executeOne({ id: "late", chainId: 1, kind: "EOA", to: pool, data: "0x1c1b8772" + "00".repeat(32), expectedProfitWei: 10n ** 16n });
    assert.equal(r.outcome, "HALTED");
    assert.ok(r.txHash, "it was signed and journaled first");
    assert.equal(mock.state.relayLog.length, 0, "but never broadcast");
    assert.equal(session.journal(1).record(), null, "the never-sent record is settled");
  } finally {
    session.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("V3 plan: profit probe (minProfit = max -> InsufficientProfit(actual)) then signs with minProfit just under the probed profit", async () => {
  const dir = tempDir();
  const executor = A(0xe3e3);
  const ACTUAL = 50_000_000n; // $50 USDC -> minProfit $45 = 0.015 ETH @ $3000/ETH (> ~0.0044 ETH gas)
  const minProfitOf = (data) => E.abiDecode([`${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[2];
  const mock = createMockEvm({
    executor,
    onCall: ({ to, data }) => {
      if (to !== executor) return null;
      const mp = minProfitOf(data);
      return mp > ACTUAL ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [ACTUAL, mp]) } : { result: "0x" };
    },
  });
  const { session } = await openSession({ dir, mock, executor });
  try {
    const { binding } = E.bindV3Route({ chainId: 1, path: "BATCH_STEPS", profitToken: A(0x52), profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000000", steps: [
      { kind: "psmSellGem", psm: A(0x51), gem: A(0x52), outToken: A(0x53), usr: "$EXECUTOR", amountIn: "2000000" },
      { kind: "curveExchange", pool: A(0x61), i: 0, j: 1, tokenIn: A(0x53), tokenOut: A(0x52) },
    ] }, { executor, nativeUsdMicro: 3_000_000_000n });
    const res = await session.executePlans([{ id: "v3", chainId: 1, kind: "V3", to: executor, data: binding.data, v3: binding, expectedProfitWei: null }]);
    const r = res.results[0];
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.equal(r.probe.actualProfit, "50000000");
    assert.equal(r.probe.minProfit, "45000000", "10% tolerance under the probed profit");
    assert.equal(r.probe.minProfitWei, "15000000000000000");
    const sent = S.parseSignedEip1559(mock.bundleTxs()[0]);
    assert.equal(sent.tx.data.slice(0, 10), E.V3_SELECTORS.executeBatchSteps);
    assert.equal(minProfitOf(sent.tx.data), 45_000_000n);
    // floor above the probed profit -> never signed
    const { binding: high } = E.bindV3Route({ chainId: 1, path: "BATCH_STEPS", profitToken: A(0x52), profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "60000000", steps: [{ kind: "psmSellGem", psm: A(0x51), gem: A(0x52), outToken: A(0x53), usr: "$EXECUTOR", amountIn: "2000000" }] }, { executor, nativeUsdMicro: 3_000_000_000n });
    assert.equal((await session.executeOne({ id: "hi", chainId: 1, kind: "V3", to: executor, data: high.data, v3: high })).outcome, "BLOCKED_PENDING");
  } finally {
    session.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("V3 live net-of-gas regressions: unset NATIVE_USD refuses PROFIT_WEI_UNKNOWN, negative net-after-gas refuses, dropped probe scales down priority bid", async () => {
  const dir = tempDir();
  const executor = A(0xe3e9);
  const minProfitOf = (data) => E.abiDecode([`${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[2];
  let probedActual = 50_000_000n;
  const mock = createMockEvm({
    executor,
    onCall: ({ to, data }) => {
      if (to !== executor) return null;
      const mp = minProfitOf(data);
      return mp > probedActual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [probedActual, mp]) } : { result: "0x" };
    },
  });
  const { session } = await openSession({ dir, mock, executor });
  const baseSteps = [
    { kind: "psmSellGem", psm: A(0x51), gem: A(0x52), outToken: A(0x53), usr: "$EXECUTOR", amountIn: "2000000" },
    { kind: "curveExchange", pool: A(0x61), i: 0, j: 1, tokenIn: A(0x53), tokenOut: A(0x52) },
  ];
  try {
    // (a) Unset NATIVE_USD on non-native USDC profitToken -> refuses PROFIT_WEI_UNKNOWN (never bypasses gas check)
    const { binding: unpriced } = E.bindV3Route({ chainId: 1, path: "BATCH_STEPS", profitToken: A(0x52), profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000000", steps: baseSteps }, { executor, nativeUsdMicro: null });
    const rUnpriced = await session.executeOne({ id: "v3-unpriced", chainId: 1, kind: "V3", to: executor, data: unpriced.data, v3: unpriced, expectedProfitWei: null });
    assert.equal(rUnpriced.outcome, "PLAN_INVALID");
    assert.match(rUnpriced.reason, /^PROFIT_WEI_UNKNOWN/);
    assert.equal(mock.state.relayLog.length, 0);

    // (b) Negative net-after-gas V3 trade ($6 USDC -> $5.40 minProfit = 0.0018 ETH vs ~0.0038 ETH base gas) refuses even if scanner thought $150!
    probedActual = 6_000_000n;
    const { binding: priced } = E.bindV3Route({ chainId: 1, path: "BATCH_STEPS", profitToken: A(0x52), profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000000", steps: baseSteps }, { executor, nativeUsdMicro: 3_000_000_000n });
    const rNeg = await session.executeOne({ id: "v3-neg", chainId: 1, kind: "V3", to: executor, data: priced.data, v3: priced, expectedProfitWei: 50_000_000_000_000_000n });
    assert.equal(rNeg.outcome, "UNPROFITABLE");
    assert.match(rNeg.reason, /^NET_BELOW_MIN/);
    assert.equal(mock.state.relayLog.length, 0);

    // (c) Dropped live V3 probe ($15 actual -> $13.50 minProfit = 0.0045 ETH, headroom ~0.000703 ETH above 0.003797 ETH base gas):
    //     even though stale scanner expectedProfitWei was $150 (0.05 ETH -> would hit 2 gwei cap), bid scales DOWN to ~1.17 gwei!
    probedActual = 15_000_000n;
    const rScaled = await session.executeOne({ id: "v3-scaled", chainId: 1, kind: "V3", to: executor, data: priced.data, v3: priced, expectedProfitWei: 50_000_000_000_000_000n });
    assert.equal(rScaled.outcome, "BROADCAST", JSON.stringify(rScaled));
    assert.equal(rScaled.probe.effectiveProfitWei, "4500000000000000");
    const sentScaled = S.parseSignedEip1559(mock.bundleTxs()[0]);
    assert.ok(sentScaled.tx.maxPriorityFeePerGas > 0n && sentScaled.tx.maxPriorityFeePerGas < 1_500_000_000n, `expected scaled priority bid < 1.5 gwei, got ${sentScaled.tx.maxPriorityFeePerGas}`);
    assert.ok(sentScaled.tx.maxPriorityFeePerGas < 2n * GWEI, "must NOT hit the 2 gwei cap from stale $150 scanner estimate");

    // (d) Canonical wrapped native (WETH) converts 1:1 even when nativeUsdMicro is null
    mock.mine(rScaled.txHash, 1);
    await session.reconcileAll();
    probedActual = 15_000_000_000_000_000n; // 0.015 WETH
    const { binding: wethBind } = E.bindV3Route({ chainId: 1, path: "BATCH_STEPS", profitToken: E.WRAPPED_NATIVE_BY_CHAIN[1], minProfit: "1000000000000000", steps: baseSteps }, { executor, nativeUsdMicro: null });
    const rWeth = await session.executeOne({ id: "v3-weth", chainId: 1, kind: "V3", to: executor, data: wethBind.data, v3: wethBind, expectedProfitWei: null });
    assert.equal(rWeth.outcome, "BROADCAST", JSON.stringify(rWeth));
    assert.equal(rWeth.probe.minProfitWei, "13500000000000000");
  } finally {
    session.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("V3 executor preflight refuses a wrong chain, a foreign operator, a paused executor, a hot treasury and a held signer lock", async () => {
  const dir = tempDir();
  const executor = A(0xe4e4);
  try {
    const keyFile = writeKeyFile(dir);
    const spec = { ...keeperLiveSpec({}), requiresV3: () => true };
    const env = armedEnv("KEEPER", { keyFile, executor });
    const cfg = S.resolveLiveArming(env, spec).config;
    const open = (mock, extra = {}) => S.openEvmLiveSession({ config: cfg, env, stateDir: path.join(dir, "state"), deps: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [], ...extra } });
    await assert.rejects(open(createMockEvm({ chainId: 8453, executor })), /WRONG_CHAIN/);
    const foreign = createMockEvm({ executor });
    foreign.state.signer = S.createSigner(testKey("someone-else"));
    await assert.rejects(open(foreign), /EXECUTOR_OPERATOR_MISMATCH/);
    await assert.rejects(open(createMockEvm({ executor, paused: true })), /EXECUTOR_PAUSED/);
    const hot = createMockEvm({ executor });
    hot.state.treasury = hot.signer.address;
    await assert.rejects(open(hot), /EXECUTOR_TREASURY_HOT/);
    const owner = createMockEvm({ executor });
    owner.state.owner = owner.signer.address;
    await assert.rejects(open(owner), /EXECUTOR_OWNER_IS_HOT/);
    // another live process holding the (chain, key) lock refuses the session; a dead holder is reaped
    const good = createMockEvm({ executor });
    const lockFile = S.signerLockPath(1, good.signer.address, path.join(dir, "locks"));
    fs.mkdirSync(path.dirname(lockFile), { recursive: true });
    fs.writeFileSync(lockFile, JSON.stringify({ pid: 999_999, chainId: 1 }));
    await assert.rejects(open(good, { isAlive: (p) => p === 999_999 }), /SIGNER_LOCK_HELD: pid 999999/);
    assert.equal(JSON.parse(fs.readFileSync(lockFile, "utf8")).pid, 999_999, "a refused open never touches another holder's lock");
    const s2 = await open(good, { isAlive: () => false });
    assert.equal(JSON.parse(fs.readFileSync(lockFile, "utf8")).pid, process.pid);
    s2.close();
    assert.equal(fs.existsSync(S.signerLockPath(1, good.signer.address, path.join(dir, "locks"))), false, "close releases the lock");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("sequencer mode (L2): eth_sendRawTransaction only to the configured sequencer, hash checked, journal reconciled by lookup", async () => {
  const dir = tempDir();
  const target = A(0x9005);
  const mock = createMockEvm({ chainId: 8453, baseFeeWei: GWEI / 100n, onCall: () => ({ result: `0x${word(1n)}` }) });
  try {
    const keyFile = writeKeyFile(dir);
    const env = {
      KEEPER_LIVE_ARMED: "1", KEEPER_PRIVATE_KEY_FILE: keyFile, KEEPER_LIVE_CHAIN_IDS: "8453", KEEPER_LIVE_RPC_URLS_8453: RPC_URL,
      // W69 r2: PegKeeper rows grant update() on chain 1 only, so this Base call is an explicit owner row
      KEEPER_SEQUENCER_URLS_8453: SEQUENCER_URL, KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ chainId: 8453, to: target, selector: "0x1c1b8772", maxValueWei: "0" }]),
    };
    const cfg = S.resolveLiveArming(env, keeperLiveSpec({})).config;
    assert.equal(cfg.chains.get(8453).submitMode, "sequencer", "Base defaults to sequencer submission");
    const session = await S.openEvmLiveSession({ config: cfg, env, stateDir: path.join(dir, "state"), deps: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } });
    const r = await session.executeOne({ id: "l2", chainId: 8453, kind: "EOA", to: target, data: "0x1c1b8772" + "00".repeat(32), expectedProfitWei: 10n ** 15n });
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.equal(mock.state.sequencerLog.length, 1);
    assert.equal(mock.state.relayLog.length, 0);
    assert.equal(mock.state.sequencerLog[0].hash, r.txHash);
    assert.equal((await session.reconcile(8453)).state, "PENDING_KNOWN", "the sequencer still knows it: wait, never resend");
    mock.mine(r.txHash, 1);
    assert.equal((await session.reconcile(8453)).state, "MINED_SUCCESS");
    session.close();
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// ---------------------------------------------------------------------------------------------------------------
// keepers_evm armed wiring
// ---------------------------------------------------------------------------------------------------------------
function encodeAggregate3Output(results) {
  const tuples = results.map(({ success, returnData }) => padBool(success) + padUint256(64n) + encodeDynamicBytes(returnData));
  const heads = [];
  let rel = BigInt(tuples.length) * 32n;
  for (const t of tuples) {
    heads.push(padUint256(rel));
    rel += BigInt(t.length / 2);
  }
  return `0x${padUint256(32n)}${padUint256(BigInt(tuples.length))}${heads.join("")}${tuples.join("")}`;
}

function pegKeeperScanRpc(blockTs) {
  const url = "https://eth.example.invalid/v2/SCAN_SECRET_TOKEN";
  // W69 keepers trust: `fixture` is this scan node, for signerSeesScan (the signer hosts are on ITS chain)
  const fetchImpl = attestingFetch(async (_url, init) => {
    const body = JSON.parse(init.body);
    const ok = (result) => ({ status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }) });
    if (body.method === "eth_chainId") return ok("0x1");
    if (body.method === "eth_getBlockByNumber") return ok({ number: "0x1400100", hash: `0x${"ab".repeat(32)}`, timestamp: `0x${blockTs.toString(16)}`, baseFeePerGas: `0x${(8n * GWEI).toString(16)}`, gasLimit: "0x1c9c380" });
    if (body.method === "eth_estimateGas") return ok(`0x${(200_000n).toString(16)}`);
    if (body.method === "eth_call") {
      const tx = body.params[0];
      const to = String(tx.to).toLowerCase();
      if (to === CHAINLINK_ETH_USD_MAINNET) {
        if (tx.data === "0x313ce567") return ok(`0x${padUint256(8n)}`);
        return ok(`0x${padUint256(77n)}${padUint256(3_000_00000000n)}${padUint256(blockTs - 60n)}${padUint256(blockTs - 60n)}${padUint256(77n)}`);
      }
      if (to === MULTICALL3_ADDRESS.toLowerCase()) {
        return ok(encodeAggregate3Output([
          { success: true, returnData: `0x${padUint256(50n * WAD)}` },
          { success: true, returnData: `0x${padUint256(blockTs - 1200n)}` },
          { success: true, returnData: `0x${padUint256(900n)}` },
          { success: true, returnData: `0x${padUint256(100_000n * WAD)}` },
        ]));
      }
      return ok(`0x${padUint256(50n * WAD)}`);
    }
    throw new Error(`unexpected ${body.method}`);
  });
  return Object.assign(makeEvmRpc(url, { expectedChainId: 1, fetchImpl }), { fixture: { fetchImpl, url } }); // chain 1, as keeper_runner builds its clients
}

test("keepers_evm main(): KEEPER_LIVE_ARMED=1 without a complete preflight exits 2 (LIVE_ARMED_REFUSED) before any I/O", async () => {
  const dir = tempDir();
  try {
    const errs = [];
    let fetched = 0;
    const code = await runKeeperMain(["--once", "--state-dir", path.join(dir, "s")], { KEEPER_LIVE_ARMED: "1", KEEPER_LIVE_RPC_URLS_1: RPC_URL }, {
      stderr: { write: (s) => errs.push(s) }, live: { fetchImpl: async () => { fetched += 1; throw new Error("no I/O"); } },
    });
    assert.equal(code, 2);
    assert.match(errs.join(""), /LIVE_ARMED_REFUSED: armed preflight failed: no operator key/);
    assert.equal(fetched, 0);
    assert.equal(fs.existsSync(path.join(dir, "s")), false);
    assert.equal(LIVE_BROADCAST_CAPABLE, false, "the dry-run scan plane constant is unchanged");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("keepers_evm main() armed end to end: PegKeeperV2.update(beneficiary) SIMULATED_READY -> signed private bundle; status has gas telemetry; restart never resends", async () => {
  const dir = tempDir();
  const blockTs = 1_700_050_000n;
  const pool = "0x9999999999999999999999999999999999999991";
  // review r6 P1-1: the signer's head is the scan's (0x1400100): a plan priced past signer head + 1 is refused
  // W68 round 8: the signer head is stamped on main()'s clock
  const mock = createMockEvm({ headNumber: 0x1400100n, baseFeeWei: 8n * GWEI, onCall: ({ to }) => (to === pool ? { result: `0x${word(50n * WAD)}` } : null), now: () => Number(blockTs) * 1000 });
  mock.state.headHash = `0x${"ab".repeat(32)}`; // W68 scan price trust: the signer hosts and the scan are on ONE chain (same base fee, same state)
  const stateDir = path.join(dir, "state", "keepers_evm");
  const keyFile = writeKeyFile(dir);
  // review r5: an armed chain reads its signer head from two providers on distinct hosts (main()'s preflight)
  const env = armedEnv("KEEPER", { keyFile, extra: { KEEPER_STATE_DIR: stateDir, KEEPER_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}`, KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([pegKeeperRow(pool, { id: "crvusd-usdc" })]), KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0" } });
  const deps = () => {
    const ethRpc = pegKeeperScanRpc(blockTs);
    return {
      ethRpc, now: () => Number(blockTs) * 1000, stdout: { write: () => {} }, stderr: { write: () => {} },
      live: { fetchImpl: signerSeesScan(mock.fetchImpl, ethRpc.fixture), lockDir: path.join(dir, "locks"), haltFiles: [path.join(dir, "GLOBAL_HALT")] },
    };
  };
  try {
    assert.equal(await runKeeperMain(["--once"], env, deps()), 0);
    const status = JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8"));
    assert.equal(status.mode, "LIVE_ARMED_EOA_SIGNER");
    assert.equal(status.liveBroadcastCapable, true);
    assert.equal(status.liveExecution.broadcast, 1, JSON.stringify(status.liveExecution));
    assert.equal(status.gas_balance_base_units, "3000000000000000000");
    assert.equal(status.gasObservedAtMs, Number(blockTs) * 1000);
    assert.equal(status.liveSigner.signer, S.maskAddress(mock.signer.address));
    const text = fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8") + fs.readFileSync(path.join(stateDir, "events.jsonl"), "utf8");
    for (const secret of ["SECRET_TOKEN_SHOULD_NEVER_LEAK", "SCAN_SECRET_TOKEN", testKey().slice(2)]) assert.ok(!text.includes(secret), secret);
    const sent = S.parseSignedEip1559(mock.bundleTxs()[0]);
    assert.equal(sent.from, mock.signer.address);
    assert.equal(sent.tx.to, pool);
    assert.equal(sent.tx.data, E.encodePegKeeperUpdate({ beneficiary: mock.signer.address }), "PegKeeperV2.update(beneficiary) with the live beneficiary");
    assert.equal(fs.existsSync(S.signerLockPath(1, mock.signer.address, path.join(dir, "locks"))), false, "--once released the signer lock");
    const n = mock.state.relayLog.length;
    // restart: the unreconciled record blocks a second send of the same opportunity
    assert.equal(await runKeeperMain(["--once"], env, deps()), 0);
    const status2 = JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8"));
    assert.equal(status2.liveExecution.results[0].outcome, "BLOCKED_PENDING");
    assert.equal(mock.state.relayLog.length, n);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

/** The cycle's scan block as runKeeperCycle hands it to execute (W69 round 2: the gate proves its base fee too). */
const scanBlocksOf = (mock) => new Map([[1, { number: mock.state.headNumber, hash: headHashOf(mock.state.headNumber), baseFeePerGas: mock.state.baseFeeWei }]]);

test("keepers live plans: Sky Dog.bark / Clipper.redo re-encoded with the live beneficiary, owner takes validated, profit in wei", async () => {
  const beneficiary = A(0xbeef);
  const keepers = {
    curve_pegkeeper_v2: { opportunities: [{ keeper: "curve_pegkeeper_v2", poolId: "p", poolAddress: A(0x501), action: "SKIP", executable: false }] },
    sky_bark_redo: {
      opportunities: [
        { keeper: "sky_dog_bark", ilk: "ETH-A", ilkBytes32: E.ilkToBytes32("ETH-A"), urn: A(0x601), action: "SIMULATED_READY", executable: true, grossRewardUsdWad: 300n * WAD, tx: { to: A(0x700), data: "0x" } },
        { keeper: "sky_clipper_redo", clipperAddress: A(0x800), auctionId: "42", action: "SIMULATED_READY", executable: true, grossRewardUsdWad: 30n * WAD, tx: { to: A(0x800), data: "0x" } },
        { keeper: "sky_clipper_redo", clipperAddress: A(0x801), auctionId: "43", action: "SKIP", executable: false },
      ],
    },
  };
  const takes = parseSkyTakes(JSON.stringify([{ clipper: A(0x800), auctionId: "42", amt: "1000000000000000000", max: "3000000000000000000000000000000", who: A(0x900), data: "0x1234", minProfitDaiWad: "25000000000000000000" }]), { callees: A(0x900) });
  const { plans, skipped } = buildKeeperLivePlans({ keepers, ethPriceUsdWad: 3_000n * WAD, beneficiary, takes });
  assert.deepEqual(skipped, []);
  assert.deepEqual(plans.map((p) => p.source), ["sky_dog_bark", "sky_clipper_redo", "sky_clipper_take"]);
  assert.equal(plans[0].to, A(0x700));
  assert.equal(plans[0].data, E.encodeDogBark({ ilk: "ETH-A", urn: A(0x601), kpr: beneficiary }));
  assert.equal(plans[0].expectedProfitWei, 10n ** 17n, "$300 at $3000/ETH");
  assert.equal(plans[1].data, E.encodeClipperRedo({ id: 42n, kpr: beneficiary }));
  assert.equal(plans[2].data.slice(0, 10), E.EOA_SELECTORS.clipperTake);
  assert.deepEqual(buildKeeperLivePlans({ keepers, ethPriceUsdWad: null, beneficiary }).skipped, [{ reason: "NO_LIVE_ETH_USD_PRICE" }]);
  assert.throws(() => parseSkyTakes(JSON.stringify([{ clipper: A(1), auctionId: "1", amt: "1", max: "1", who: A(2), minProfitDaiWad: "0" }]), { callees: A(2) }), /minProfitDaiWad must be > 0/);
  assert.equal(resolveKeeperBeneficiary({ KEEPER_BENEFICIARY_ADDRESS: S.ZERO_ADDRESS }, A(0xabc)), A(0xabc), "a zero beneficiary falls back to the signer");
  assert.equal(resolveKeeperBeneficiary({ KEEPER_BENEFICIARY_ADDRESS: A(0xdef) }, A(0xabc)), A(0xdef));

  // the same plans through a live session: bark + redo each verified against the mock simulation
  const dir = tempDir();
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(7n)}` }) });
  try {
    const keyFile = writeKeyFile(dir);
    const env = armedEnv("KEEPER", { keyFile, extra: { KEEPER_STATE_DIR: path.join(dir, "state"), KEEPER_SKY_DOG_ADDRESS: A(0x700), KEEPER_SKY_AUCTIONS_JSON: JSON.stringify([{ ilk: "ETH-A", clipper: A(0x800), auctionId: 42 }]), KEEPER_SKY_TAKE_CALLEES: A(0x900), KEEPER_SKY_TAKES_JSON: JSON.stringify([{ clipper: A(0x800), auctionId: "42", amt: "1000000000000000000", max: "3000000000000000000000000000000", who: A(0x900), data: "0x1234", minProfitDaiWad: "25000000000000000000" }]), KEEPER_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}` } });
    const config = loadRunnerConfig({ ...env, KEEPER_LIVE_ARMED: "0" });
    const breaker = createKeeperBreaker({ statePath: config.breakerStatePath, haltPath: config.haltPath });
    const live = await openKeeperLive({ env, config, armedConfig: S.resolveLiveArming(env, keeperLiveSpec(env)).config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } } });
    const out = await live.execute({ scanHeads: new Map([[1, mock.state.headNumber]]), keepers, ethPriceUsdWad: 3_000n * WAD, ethPriceAt: { number: mock.state.headNumber, hash: headHashOf(mock.state.headNumber) }, scanBlocks: scanBlocksOf(mock) });
    assert.equal(out.broadcast, 1, "one in flight per chain");
    assert.equal(out.results[0].source, "sky_dog_bark", "highest expected profit first");
    assert.deepEqual(out.results.slice(1).map((r) => r.outcome), ["DEFERRED", "DEFERRED"]);
    const sent = S.parseSignedEip1559(mock.bundleTxs()[0]);
    assert.equal(sent.tx.data.slice(0, 10), "0xed998908");
    assert.equal(config.keeperAddress, mock.signer.address.toLowerCase(), "scanners encode with the live beneficiary");
    live.close();
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("disarmed keepers stay byte-for-byte dry-run: no session, no key read, status mode unchanged", async () => {
  const dir = tempDir();
  try {
    const cfg = loadRunnerConfig({ KEEPER_STATE_DIR: dir, KEEPER_LIVE_ARMED: "0" });
    const out = await runKeeperCycle({ config: cfg, now: () => 1_700_000_000_000 });
    assert.equal(out.mode, "DRY_RUN_SIMULATION_ONLY");
    assert.equal(out.liveBroadcastCapable, false);
    assert.equal("gas_balance_base_units" in out, false);
    assert.equal("liveSigner" in out, false);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("shared signer + encoder modules import only node: built-ins (zero npm, zero child processes)", () => {
  for (const f of ["evm_live_signer.mjs", "executor_v3_encoder.mjs", "keeper_live_plans.mjs"]) {
    const src = fs.readFileSync(path.join(ROOT, "keepers_evm", f), "utf8");
    const specs = [...src.matchAll(/^\s*import\b[^;]*?from\s+["']([^"']+)["']/gm)].map((m) => m[1]);
    for (const s of specs) assert.ok(s.startsWith("node:") || s.startsWith("./"), `${f} imports ${s}`);
    assert.doesNotMatch(src, /child_process|require\s*\(|import\s*\(/, f);
  }
  const pkg = JSON.parse(fs.readFileSync(path.join(ROOT, "keepers_evm", "package.json"), "utf8"));
  assert.equal(pkg.dependencies, undefined);
  assert.match(fs.readFileSync(path.join(ROOT, "keepers_evm", "env.example"), "utf8"), /^KEEPER_LIVE_ARMED=0$/m);
  void RELAY_URL;
  void RELAY2_URL;
});

test("a builder's private eth_sendRawTransaction pool has no block expiry: the record waits for lookup + drop timer, not the bundle window", async () => {
  const dir = tempDir();
  let clock = 1_800_000_000_000;
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }), now: () => clock }); // W68 round 8: head on the test clock
  try {
    const keyFile = writeKeyFile(dir);
    const env = { ...armedEnv("KEEPER", { keyFile }), KEEPER_RELAYS_1: `buildernet=${RELAY_URL}|eth_sendRawTransaction`, KEEPER_DROP_AFTER_MS: "60000", KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([pegKeeperRow(A(0x9006))]) };
    const cfg = S.resolveLiveArming(env, keeperLiveSpec({})).config;
    const session = await S.openEvmLiveSession({ config: cfg, env, stateDir: path.join(dir, "state"), deps: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [], now: () => clock } });
    const r = await session.executeOne({ id: "raw", chainId: 1, kind: "EOA", to: A(0x9006), data: `0x1c1b8772${"00".repeat(32)}`, expectedProfitWei: 10n ** 16n });
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.equal(mock.state.relayLog[0].method, "eth_sendRawTransaction");
    assert.equal(mock.state.relayLog[0].signedBy, S.createSigner(testKey("relay-auth")).address, "W62 B4: the relay auth key, not the funds key");
    assert.equal(session.journal(1).record().expiring, false);
    mock.state.headNumber += 50n;
    assert.equal((await session.reconcile(1)).state, "PENDING_UNSEEN", "past the bundle window but not provably dead: keep blocking");
    clock += 61_000;
    assert.equal((await session.reconcile(1)).state, "DROPPED_UNKNOWN");
    session.close();
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("startup refuses when any answering RPC endpoint reports another chain id", async () => {
  const dir = tempDir();
  const good = createMockEvm({ chainId: 1 });
  const wrong = createMockEvm({ chainId: 10 });
  try {
    const keyFile = writeKeyFile(dir);
    const env = { ...armedEnv("KEEPER", { keyFile }), KEEPER_LIVE_RPC_URLS_1: `${RPC_URL},https://rpc2.live.invalid` };
    const cfg = S.resolveLiveArming(env, keeperLiveSpec({})).config;
    const fetchImpl = (url, init) => (new URL(url).host === "rpc2.live.invalid" ? wrong.fetchImpl(url.replace("rpc2.live.invalid", "rpc.live.invalid"), init) : good.fetchImpl(url, init));
    await assert.rejects(S.openEvmLiveSession({ config: cfg, env, stateDir: path.join(dir, "state"), deps: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }), /WRONG_CHAIN/);
    assert.equal(fs.existsSync(S.signerLockPath(1, good.signer.address, path.join(dir, "locks"))), false, "a refused start releases its lock");
    const silent = (url, init) => (new URL(url).host === "rpc2.live.invalid" ? Promise.reject(new Error("down")) : good.fetchImpl(url, init));
    const s = await S.openEvmLiveSession({ config: cfg, env, stateDir: path.join(dir, "state"), deps: { fetchImpl: silent, lockDir: path.join(dir, "locks"), haltFiles: [] } });
    s.close();
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("PegKeeperV2.update live return regression: 1 wei or sub-gas eth_call return refuses before signing; dropped positive return scales down bid", async () => {
  const dir = tempDir();
  const pool = A(0x9099);
  let liveReturnRaw = 1n;
  const mock = createMockEvm({ onCall: ({ to }) => (to === pool ? { result: `0x${word(liveReturnRaw)}` } : null) });
  try {
    const keyFile = writeKeyFile(dir);
    const env = armedEnv("KEEPER", { keyFile, extra: { KEEPER_STATE_DIR: path.join(dir, "state"), KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([pegKeeperRow(pool)]), KEEPER_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}` } });
    const config = loadRunnerConfig({ ...env, KEEPER_LIVE_ARMED: "0" });
    const breaker = createKeeperBreaker({ statePath: config.breakerStatePath, haltPath: config.haltPath });
    const live = await openKeeperLive({ env, config, armedConfig: S.resolveLiveArming(env, keeperLiveSpec(env)).config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } } });
    const keepers = {
      curve_pegkeeper_v2: {
        opportunities: [{
          keeper: "curve_pegkeeper_v2", poolId: "crvusd-usdc", poolAddress: pool, action: "SIMULATED_READY", executable: true,
          rewardDecimals: 18, rewardTokenPriceUsdWad: WAD, estimatedCallerProfitRaw: (50n * WAD).toString(), grossRewardUsdWad: 50n * WAD,
        }],
      },
    };
    try {
      // 1 wei live return -> converts to 0 ETH wei -> refused BEFORE signing despite stale $50 scan estimate!
      liveReturnRaw = 1n;
      const r1 = await live.execute({ scanHeads: new Map([[1, mock.state.headNumber]]), keepers, ethPriceUsdWad: 3_000n * WAD, ethPriceAt: { number: mock.state.headNumber, hash: headHashOf(mock.state.headNumber) }, scanBlocks: scanBlocksOf(mock) });
      assert.equal(r1.broadcast, 0);
      assert.equal(r1.results[0].outcome, "UNPROFITABLE");
      assert.equal(r1.results[0].reason, "LIVE_RETURN_PROFIT_ZERO");
      assert.equal(mock.state.relayLog.length, 0);

      // Sub-gas $2 live return (0.000667 ETH < ~0.0038 ETH base gas) -> refused BEFORE signing!
      liveReturnRaw = 2n * WAD;
      const r2 = await live.execute({ scanHeads: new Map([[1, mock.state.headNumber]]), keepers, ethPriceUsdWad: 3_000n * WAD, ethPriceAt: { number: mock.state.headNumber, hash: headHashOf(mock.state.headNumber) }, scanBlocks: scanBlocksOf(mock) });
      assert.equal(r2.broadcast, 0);
      assert.equal(r2.results[0].outcome, "UNPROFITABLE");
      assert.match(r2.results[0].reason, /^NET_BELOW_MIN/);
      assert.equal(mock.state.relayLog.length, 0);

      // Dropped-but-profitable $13.50 live return (0.0045 ETH) -> signs with scaled-down priority bid (< 2 gwei cap)
      liveReturnRaw = (135n * WAD) / 10n;
      const r3 = await live.execute({ scanHeads: new Map([[1, mock.state.headNumber]]), keepers, ethPriceUsdWad: 3_000n * WAD, ethPriceAt: { number: mock.state.headNumber, hash: headHashOf(mock.state.headNumber) }, scanBlocks: scanBlocksOf(mock) });
      assert.equal(r3.broadcast, 1, JSON.stringify(r3.results));
      const sent = S.parseSignedEip1559(mock.bundleTxs()[0]);
      assert.ok(sent.tx.maxPriorityFeePerGas > 0n && sent.tx.maxPriorityFeePerGas < 1_500_000_000n, `expected scaled bid < 1.5 gwei, got ${sent.tx.maxPriorityFeePerGas}`);
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("custom KEEPER_HALT_FILE outside stateDir is enforced fail-closed at h1/h2 via statSync (present + EACCES)", async () => {
  const dir = tempDir();
  const pool = A(0x909a);
  const customHalt = path.join(dir, "external_ops", "CUSTOM_KEEPER_HALT");
  const mock = createMockEvm({ onCall: ({ to }) => (to === pool ? { result: `0x${word(50n * WAD)}` } : null) });
  try {
    const keyFile = writeKeyFile(dir);
    const stateDir = path.join(dir, "state");
    // W69 keepers trust: two signer hosts, as main()'s armed preflight requires (the signer head is a 2-provider quorum)
    const env = armedEnv("KEEPER", { keyFile, extra: { KEEPER_STATE_DIR: stateDir, KEEPER_HALT_FILE: customHalt, KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([pegKeeperRow(pool)]), KEEPER_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}` } });
    const config = loadRunnerConfig({ ...env, KEEPER_LIVE_ARMED: "0" });
    const breaker = createKeeperBreaker({ statePath: config.breakerStatePath, haltPath: config.haltPath });
    // Note: do NOT pass deps.live.haltFiles — exercise openKeeperLive's real haltFiles assembly (with repoRoot isolated to dir)
    let statCalls = 0;
    let mode = "present_at_h2";
    const fsImpl = {
      ...fs,
      statSync: (f, ...rest) => {
        if (path.resolve(f) === path.resolve(customHalt)) {
          if (mode === "eacces") {
            const e = new Error("denied");
            e.code = "EACCES";
            throw e;
          }
          if (mode === "present_at_h2") {
            statCalls += 1;
            // h0 (1) and h1 (2) return ENOENT; h2 (3, after sign before broadcast) reports present!
            if (statCalls >= 3) return { isFile: () => true };
            const e = new Error("ENOENT");
            e.code = "ENOENT";
            throw e;
          }
        }
        return fs.statSync(f, ...rest);
      },
    };
    const live = await openKeeperLive({
      env, config, armedConfig: S.resolveLiveArming(env, keeperLiveSpec(env)).config, breaker,
      deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), repoRoot: dir, fsImpl } },
    });
    const plan = { id: "pk-custom-halt", chainId: 1, kind: "EOA", to: pool, data: E.encodePegKeeperUpdate({ beneficiary: mock.signer.address }), expectedProfitWei: 10n ** 16n };
    try {
      const rH2 = await live.session.executeOne(plan);
      assert.equal(rH2.outcome, "HALTED");
      assert.match(rH2.reason, /HALT_FILE_PRESENT:external_ops\/CUSTOM_KEEPER_HALT/);
      assert.ok(rH2.txHash, "caught at h2 after signing and settled before broadcast");
      assert.equal(mock.state.relayLog.length, 0);
      assert.equal(live.session.journal(1).record(), null);

      mode = "eacces";
      const rEacces = await live.session.executeOne(plan);
      assert.equal(rEacces.outcome, "HALTED");
      assert.match(rEacces.reason, /HALT_PROBE_ERROR:EACCES/);
      assert.equal(mock.state.relayLog.length, 0);
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
