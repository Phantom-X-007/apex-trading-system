// ApexOevSolver (contracts/ApexOevSolver.sol): build gate + unit + adversarial tests on an in-process EVM (hardhat EDR),
// compiled with the pinned solc (compile_contract.mjs: 0.8.39, paris, 200 runs). The solver fronts a dedicated deployment
// of the UNCHANGED ApexAtomicFlashExecutorV3 (V3 operator = V3 treasury = solver). Atlas is modelled by OevAtlasModel
// (solver phase of Atlas v1.6.4); the real Base Atlas round trip lives in test/fork/base_atlas_oev_solver.fork.test.mjs.
// Nothing here is deployed or signed for a real chain. Run: cd mev_bot && npm test
import { describe, test, before, beforeEach } from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { ethers } from "ethers";
import { compileSources } from "../../compile_contract.mjs";
import { SEALED_FILES } from "../../verify_launch_lock.mjs";
import { hre, KIT_DIR, deploy, expectCustomError, expectRevert } from "../helpers.mjs";

const ROOT = path.resolve(KIT_DIR, "..");
const SOLVER_SRC = path.join(ROOT, "contracts", "ApexOevSolver.sol");
const V3_SRC = path.join(ROOT, "contracts", "ApexAtomicFlashExecutorV3.sol");
const E18 = 10n ** 18n;
const Z = ethers.ZeroAddress;
const FLASH_MORPHO = 0;
const X = 10n * E18 + 777n;                  // flash size (odd, so a static amount could never match it)
const BONUS = 1080000000000000000n;          // liquidation: 1 debt -> 1.08 collateral
const SELL = 990000000000000000n;            // router: 1 collateral -> 0.99 debt
const q = (a, r) => (a * r) / E18;
const PROFIT = q(q(X, BONUS), SELL) - X;     // ~0.692 per 10 units of debt
const GAS_LIAB = 12345678901234n;
const FORBIDDEN = { 0x5f: "PUSH0", 0x5e: "MCOPY", 0x5c: "TLOAD", 0x5d: "TSTORE", 0xf4: "DELEGATECALL", 0xf2: "CALLCODE", 0xff: "SELFDESTRUCT" };
const abi = ethers.AbiCoder.defaultAbiCoder();

let H, provider, owner, operator, treasury, attacker, lp, hot;
let M, O, solverArt, W, C, A, R, morpho, pool, atlas, ee, fwd, ex, sv, snap;

const compile = (file, src) => compileSources({ [file]: fs.readFileSync(src, "utf-8") }).contracts[file];
const step = (target, tokenIn, tokenOut, callData, patchOffset = 0n) => ({ target, tokenIn, tokenOut, mode: 0, amountIn: 0n, patchOffset, callData });

function runtimeOpcodes(hex) {
  const code = Buffer.from(hex.slice(2), "hex");
  const end = code.length - 2 - code.readUInt16BE(code.length - 2);
  const seen = new Set();
  for (let i = 0; i < end; i++) {
    seen.add(code[i]);
    if (code[i] >= 0x60 && code[i] <= 0x7f) i += code[i] - 0x5f;
  }
  return seen;
}

/** Flash `debt` from Morpho -> liquidationCall (repay debt, seize collateral at +8 %) -> sell collateral -> repay. */
function liqPlan(debt, { extra = [], minProfitV3 = 1n } = {}) {
  const steps = [
    step(pool.target, debt.target, C.target, pool.interface.encodeFunctionData("liquidationCall", [C.target, debt.target, lp.address, 1n, false]), 100n),
    step(R.target, C.target, debt.target, R.interface.encodeFunctionData("swap", [C.target, debt.target, 1n, 0n]), 68n),
    ...extra,
  ];
  return ex.interface.encodeFunctionData("executeFlashSteps", [FLASH_MORPHO, morpho.target, debt.target, X, steps, debt.target, minProfitV3]);
}

// solverOpData = abi.encode(execData, minNet, maxBid, validUntil, SolverAuth signature by solverOpFrom) (contract header A2)
const opData = (execData, minNet) => ({ execData, minNet });
const AUTH_TYPES = { SolverAuth: [
  { name: "executionEnvironment", type: "address" }, { name: "bidToken", type: "address" }, { name: "maxBid", type: "uint256" },
  { name: "execData", type: "bytes" }, { name: "minNetProfit", type: "uint256" }, { name: "validUntil", type: "uint256" },
] };
let authSeq = 0n;
const authDomain = async (target = sv.target) => ({ name: "ApexOevSolver", version: "1", chainId: (await provider.getNetwork()).chainId, verifyingContract: target });
/** Signs a SolverAuth with `by` (default the allowlisted hot key) and returns the encoded solverOpData + its parts. */
async function signedData(plan, { bidToken = Z, maxBid, ee: eeAddr = ee.target, by = hot, validUntil = 4_000_000_000n + authSeq++, target } = {}) {
  const msg = { executionEnvironment: eeAddr, bidToken, maxBid, execData: plan.execData, minNetProfit: plan.minNet, validUntil };
  const sig = await by.signTypedData(await authDomain(target), AUTH_TYPES, msg);
  return { msg, sig, data: encAuth(plan.execData, plan.minNet, maxBid, validUntil, sig) };
}
const encAuth = (execData, minNet, maxBid, validUntil, sig) =>
  abi.encode(["bytes", "uint256", "uint256", "uint256", "bytes"], [execData, minNet, maxBid, validUntil, sig]);
/** plan = opData(...) is signed by `auth.by` (hot) for this exact call; a hex string is sent as raw solverOpData. */
const solve = async (bidToken, bid, plan, { from = hot.address, to = ee.target, signer = lp, value = 0n, auth = {} } = {}) => {
  const data = typeof plan === "string" ? plan : (await signedData(plan, { bidToken, maxBid: bid, ee: to, ...auth })).data;
  return atlas.connect(signer).solve(sv.target, from, to, bidToken, bid, data, GAS_LIAB, { value });
};
const coinbase = (execData, bid, minNet, deadline, signer = operator) =>
  sv.connect(signer).executeWithCoinbase(execData, bid, minNet, deadline, { maxPriorityFeePerGas: 0n });
const blockNo = () => provider.getBlockNumber();
const nativeBal = (a) => provider.getBalance(typeof a === "string" ? a : a.target);
const errName = (data) => sv.interface.parseError(data)?.name;

async function assertNothingRests() {
  assert.equal(await nativeBal(sv), 0n, "solver holds no native");
  for (const t of [W, A, C]) {
    assert.equal(await t.balanceOf(sv.target), 0n, "solver holds no token");
    assert.equal(await t.balanceOf(ex.target), 0n, "executor holds no token");
    for (const sp of [pool, R, morpho, atlas, ee]) {
      assert.equal(await t.allowance(sv.target, sp.target), 0n, "solver granted an approval");
      assert.equal(await t.allowance(ex.target, sp.target), 0n, "executor left an approval");
    }
  }
}

before(async () => {
  H = hre();
  provider = new ethers.BrowserProvider(H.network.provider, undefined, { cacheTimeout: -1 });
  [owner, operator, treasury, attacker, lp, hot] = await Promise.all([0, 1, 2, 3, 4, 5].map((i) => provider.getSigner(i)));
  M = compile("ApexV3Mocks.sol", path.join(KIT_DIR, "test", "contracts", "ApexV3Mocks.sol"));
  O = compile("ApexOevSolverMocks.sol", path.join(KIT_DIR, "test", "contracts", "ApexOevSolverMocks.sol"));
  solverArt = compile("ApexOevSolver.sol", SOLVER_SRC).ApexOevSolver;
  const v3Art = compile("ApexAtomicFlashExecutorV3.sol", V3_SRC).ApexAtomicFlashExecutorV3;
  const dm = (art, args = []) => deploy(lp, art, args);

  [W, C, A, R, morpho, fwd, ee] = [await dm(M.V3Weth), await dm(M.V3Token), await dm(M.V3Token), await dm(M.V3Router), await dm(M.V3Morpho), await dm(M.V3Forwarder), await dm(M.V3Forwarder)];
  [pool, atlas] = [await dm(O.OevLendingPool), await dm(O.OevAtlasModel)];
  await (await W.connect(lp).deposit({ value: 300n * E18 })).wait();          // real native backing for unwraps
  await (await W.connect(lp).transfer(morpho.target, 100n * E18)).wait();
  await (await W.connect(lp).transfer(R.target, 100n * E18)).wait();
  await (await A.mint(morpho.target, 10n ** 24n)).wait();
  await (await A.mint(R.target, 10n ** 24n)).wait();
  await (await C.mint(pool.target, 10n ** 24n)).wait();
  await (await pool.setColPerDebt(BONUS)).wait();
  for (const t of [W, A]) await (await R.setRate(C.target, t.target, SELL)).wait();

  // dedicated V3: deployed with the cold treasury, then handed to the solver (operator = treasury = solver)
  ex = await deploy(owner, v3Art, [owner.address, Z, treasury.address]);
  sv = await deploy(owner, solverArt, [atlas.target, W.target, ex.target, owner.address, operator.address, treasury.address]);
  await (await ex.setOperator(sv.target)).wait();
  await (await ex.setTreasury(sv.target)).wait();
  await (await ex.setAllowlist([morpho.target], true, true)).wait();
  await (await ex.setAllowlist([pool.target, R.target, fwd.target], false, true)).wait();
  await (await sv.setSolverFrom(hot.address, true)).wait();
  await (await sv.setBidCap(Z, E18, 3n * E18 / 2n, E18 / 100n)).wait();      // native: 1 per tx, 1.5 per day, net >= 0.01
  await (await sv.setBidCap(A.target, E18, 3n * E18 / 2n, E18 / 100n)).wait();
  snap = await H.network.provider.request({ method: "evm_snapshot", params: [] });
});

beforeEach(async () => {
  await H.network.provider.request({ method: "evm_revert", params: [snap] });
  snap = await H.network.provider.request({ method: "evm_snapshot", params: [] });
});

describe("build gate", () => {
  test("pinned solc, no warnings, EIP-170, paris-safe opcodes, no delegatecall / selfdestruct", () => {
    const { warnings } = compileSources({ "ApexOevSolver.sol": fs.readFileSync(SOLVER_SRC, "utf-8") });
    assert.equal(warnings.length, 0, warnings.map((w) => w.formattedMessage).join("\n"));
    assert.ok((solverArt.deployedBytecode.length - 2) / 2 < 24576);
    const ops = runtimeOpcodes(solverArt.deployedBytecode);
    for (const [op, name] of Object.entries(FORBIDDEN)) assert.ok(!ops.has(Number(op)), `runtime uses ${name}`);
  });

  test("executor selector allowlist equals the four V3 execute* entry points", async () => {
    for (const [c, fn] of [["SEL_FLASH", "executeFlashSteps"], ["SEL_PRELIQ", "executeMorphoPreLiq"], ["SEL_BATCH", "executeBatchSteps"], ["SEL_V4", "executeUniV4Unlock"]]) {
      assert.equal(await sv[c](), ex.interface.getFunction(fn).selector, fn);
    }
  });

  test("atlasSolverCall matches ISolverContract at Atlas 083dccd0 (selector), and no other external mutators exist", () => {
    const pinned = new ethers.Interface(["function atlasSolverCall(address,address,address,uint256,bytes,bytes) payable"]);
    assert.equal(sv.interface.getFunction("atlasSolverCall").selector, pinned.getFunction("atlasSolverCall").selector);
    const mutators = solverArt.abi.filter((f) => f.type === "function" && !["view", "pure"].includes(f.stateMutability)).map((f) => f.name).sort();
    assert.deepEqual(mutators, ["acceptOwnership", "atlasSolverCall", "emergencyWithdraw", "executeWithCoinbase", "setBidCap",
      "setOperator", "setPaused", "setSolverFrom", "setTreasury", "transferOwnership"]);
  });

  test("the sealed v2 lock still matches and no sealed / V3 file is touched", () => {
    const sha = (rel) => crypto.createHash("sha256").update(fs.readFileSync(path.join(ROOT, rel), "utf-8").replace(/\r\n/g, "\n")).digest("hex");
    const lock = JSON.parse(fs.readFileSync(path.join(KIT_DIR, "launch_lock.json"), "utf-8"));
    assert.equal(SEALED_FILES.length, 18);
    assert.deepEqual(Object.fromEntries(SEALED_FILES.map((f) => [f, sha(f)])), lock.files);
    assert.ok(!SEALED_FILES.includes("contracts/ApexOevSolver.sol"));
  });

  test("constructor refuses zero owner / treasury and code-less executor, WETH or Atlas", async () => {
    const f = (args) => deploy(owner, solverArt, args);
    const a = [atlas.target, W.target, ex.target, owner.address, operator.address, treasury.address];
    const I = sv.interface;
    await expectCustomError(f([a[0], a[1], a[2], Z, a[4], a[5]]), I, "ZeroAddress");
    await expectCustomError(f([a[0], a[1], a[2], a[3], a[4], Z]), I, "ZeroAddress");
    await expectCustomError(f([a[0], a[1], lp.address, a[3], a[4], a[5]]), I, "NotContract");
    await expectCustomError(f([a[0], lp.address, a[2], a[3], a[4], a[5]]), I, "NotContract");
    await expectCustomError(f([lp.address, a[1], a[2], a[3], a[4], a[5]]), I, "NotContract");
    const noAtlas = await f([Z, a[1], a[2], a[3], a[4], a[5]]);          // Ethereum coinbase-only deployment
    const d = (await signedData(opData(liqPlan(W), E18 / 100n), { maxBid: 1n, target: noAtlas.target })).data;
    await expectCustomError(atlas.solve(noAtlas.target, hot.address, ee.target, Z, 1n, d, 0n), I, "Unauthorized");
  });
});

describe("Atlas entry (solver phase of Atlas v1.6.4)", () => {
  test("honest round trip, native bid: EE gets exactly the bid, reconcile approves the gas liability, rest to treasury", async () => {
    const bid = E18 / 2n;
    const [t0, e0] = [await nativeBal(treasury.address), await nativeBal(ee)];
    const rc = await (await solve(Z, bid, opData(liqPlan(W), E18 / 100n))).wait();
    assert.equal((await nativeBal(ee)) - e0, bid, "bid paid exactly");
    assert.equal(await atlas.lastBidReceived(), bid);
    assert.equal(await atlas.lastApprovedGasSpend(), GAS_LIAB, "reconcile(gasLiability) from the bond");
    assert.equal((await nativeBal(treasury.address)) - t0, PROFIT - bid, "profit minus bid swept to treasury");
    assert.equal(await pool.liquidations(), 1n);
    const ev = rc.logs.map((l) => { try { return sv.interface.parseLog(l); } catch { return null; } }).find((e) => e?.name === "Solved");
    assert.deepEqual([ev.args.bidAsset, ev.args.bidRecipient, ev.args.bid, ev.args.profit, ev.args.atlas], [Z, ee.target, bid, PROFIT, true]);
    assert.equal((await sv.bidCap(Z)).spent, bid);
    await assertNothingRests();
  });

  test("ERC-20 bid token: EE gets exactly the bid in that token", async () => {
    const bid = 3n * E18 / 10n;
    const t0 = await A.balanceOf(treasury.address);
    await (await solve(A.target, bid, opData(liqPlan(A), E18 / 100n))).wait();
    assert.equal(await A.balanceOf(ee.target), bid);
    assert.equal((await A.balanceOf(treasury.address)) - t0, PROFIT - bid);
    await assertNothingRests();
  });

  test("revert when profit < bid + minNet (bid is never paid from anything but realised profit)", async () => {
    const minNet = E18 / 100n;
    const bid = PROFIT - minNet + 1n;
    const args = await expectCustomError(solve(Z, bid, opData(liqPlan(W), minNet)), sv.interface, "InsufficientProfit");
    assert.deepEqual([args[0], args[1]], [PROFIT, bid + minNet]);
    await (await solve(Z, bid - 1n, opData(liqPlan(W), minNet))).wait();       // the exact boundary passes
    assert.equal(await nativeBal(sv), 0n);
  });

  test("a plan that loses money reverts inside V3 (minProfit > 0) and nothing is paid", async () => {
    await (await pool.setColPerDebt(E18)).wait();                                  // no bonus: 1 -> 1 -> 0.99
    const e0 = await nativeBal(ee);
    await expectRevert(solve(Z, 1n, opData(liqPlan(W), E18 / 100n)));
    assert.equal(await nativeBal(ee), e0);
  });

  test("unauthorized callers: EOA, fake Atlas, unlisted solverOpFrom, the owner as signer", async () => {
    const data = opData(liqPlan(W), E18 / 100n);
    const I = sv.interface;
    const raw = (await signedData(data, { maxBid: 1n })).data;
    await expectCustomError(sv.connect(attacker).atlasSolverCall(hot.address, ee.target, Z, 1n, raw, "0x"), I, "Unauthorized");
    await expectCustomError(sv.connect(hot).atlasSolverCall(hot.address, ee.target, Z, 1n, raw, "0x"), I, "Unauthorized");
    const fake = await deploy(attacker, O.OevAtlasModel);
    await expectCustomError(fake.solve(sv.target, hot.address, attacker.address, Z, 1n, raw, 0n), I, "Unauthorized");
    await expectCustomError(solve(Z, 1n, data, { from: attacker.address }), I, "Unauthorized");
    await expectCustomError(solve(Z, 1n, data, { from: owner.address }), I, "Unauthorized");
    await expectCustomError(sv.setSolverFrom(owner.address, true), I, "Unauthorized");
    await expectRevert(solve(Z, 1n, data, { value: 1n }));                         // non-payable: never borrows
  });

  test("caps: per-tx, daily (resets next UTC day), asset not allowed, net floor, selector allowlist", async () => {
    const I = sv.interface;
    const data = opData(liqPlan(W), E18 / 100n);
    await expectCustomError(solve(Z, E18 + 1n, data), I, "BidOverCap");
    await (await solve(Z, E18 / 2n, data)).wait();
    await (await solve(Z, E18 / 2n, data)).wait();
    const over = await expectCustomError(solve(Z, E18 / 2n + 1n, data), I, "BidOverCap");
    assert.equal(over[1], 3n * E18 / 2n);
    await H.network.provider.request({ method: "evm_increaseTime", params: [86400] });
    await (await solve(Z, E18 / 2n + 1n, data)).wait();
    await expectCustomError(solve(C.target, 1n, data), I, "AssetNotAllowed");
    await expectCustomError(solve(Z, 1n, opData(liqPlan(W), E18 / 100n - 1n)), I, "MinNetBelowFloor");
    for (const bad of [ex.interface.encodeFunctionData("emergencyWithdraw", [W.target, 0n]), ex.interface.encodeFunctionData("setOperator", [attacker.address]), "0x", "0x1234"]) {
      await expectCustomError(solve(Z, 1n, opData(bad, E18 / 100n)), I, "SelectorNotAllowed");
    }
    await (await sv.setBidCap(Z, 0n, 0n, 0n)).wait();                              // owner kill: caps 0 = no bids
    await expectCustomError(solve(Z, 0n, data), I, "AssetNotAllowed");
  });

  test("reentrancy: a V3 step and the bid recipient both try to re-enter and are refused", async () => {
    const data = opData(liqPlan(W), E18 / 100n);
    const inner = (await signedData(data, { maxBid: 1n, ee: fwd.target })).data;
    const reenterAtlas = sv.interface.encodeFunctionData("atlasSolverCall", [hot.address, fwd.target, Z, 1n, inner, "0x"]);
    const viaStep = step(fwd.target, Z, Z, fwd.interface.encodeFunctionData("tryForward", [sv.target, reenterAtlas]));
    await (await solve(Z, 1n, opData(liqPlan(W, { extra: [viaStep] }), E18 / 100n))).wait();
    assert.equal(errName(await fwd.lastRevert()), "Reentrancy");
    const reenterCb = sv.interface.encodeFunctionData("executeWithCoinbase", [liqPlan(W), 0n, E18 / 100n, 10n ** 9n]);
    await (await fwd.setReenter(sv.target, reenterCb)).wait();
    await (await fwd.tryForward(Z, "0x")).wait();                                  // clear lastRevert
    await (await solve(Z, 1n, data, { to: fwd.target })).wait();
    assert.equal(errName(await fwd.lastRevert()), "Reentrancy");
    await assertNothingRests();
  });

  test("pause blocks the entry; the operator may pause but not unpause", async () => {
    const data = opData(liqPlan(W), E18 / 100n);
    await (await sv.connect(operator).setPaused(true)).wait();
    await expectCustomError(solve(Z, 1n, data), sv.interface, "IsPaused");
    await expectCustomError(sv.connect(operator).setPaused(false), sv.interface, "Unauthorized");
    await expectCustomError(sv.connect(attacker).setPaused(true), sv.interface, "Unauthorized");
    await (await sv.setPaused(false)).wait();
    await (await solve(Z, 1n, data)).wait();
  });
});

// Codex REQUEST_CHANGES at 894a74cb: Atlas v1.6.4 skips the solverOp signature when the bundler is solverOp.from
// (AtlasVerification.sol L237), so an allowlisted contract (or EIP-7702 delegate) could self-bundle unsigned ops.
describe("solver authorization: EOA-only signers + in-contract ECDSA (Codex round 2)", () => {
  const delegation = (to) => "0xef0100" + to.slice(2).toLowerCase();         // EIP-7702 delegation designator
  const setCode = (a, code) => H.network.provider.request({ method: "hardhat_setCode", params: [a, code] });

  test("reviewer repro: the owner cannot register a contract or an EIP-7702 delegated EOA; removal is never blocked", async () => {
    const I = sv.interface;
    assert.notEqual(await provider.getCode(fwd.target), "0x", "forwarder has deployed code");
    assert.equal((await expectCustomError(sv.setSolverFrom.staticCall(fwd.target, true), I, "NotEoa"))[0], fwd.target);
    await expectCustomError(sv.setSolverFrom(atlas.target, true), I, "NotEoa");
    const delegated = ethers.Wallet.createRandom().address;
    await setCode(delegated, delegation(fwd.target));
    assert.equal(await provider.getCode(delegated), delegation(fwd.target));
    await expectCustomError(sv.setSolverFrom(delegated, true), I, "NotEoa");
    await (await sv.setSolverFrom(fwd.target, false)).wait();                       // de-listing never refused
    assert.equal(await sv.allowedSolverFrom(fwd.target), false);
  });

  test("call time: code that appears after registration (CREATE2 deploy, 7702 delegation) is refused", async () => {
    const I = sv.interface;
    const k = ethers.Wallet.createRandom();
    await (await sv.setSolverFrom(k.address, true)).wait();                        // code-less at registration
    const plan = opData(liqPlan(W), E18 / 100n);
    for (const code of [delegation(fwd.target), "0x00"]) {
      await setCode(k.address, code);
      const args = await expectCustomError(solve(Z, 1n, plan, { from: k.address, auth: { by: k } }), I, "NotEoa");
      assert.equal(args[0], k.address);
    }
    await setCode(k.address, "0x");                                                // the code alone was the reason
    await (await solve(Z, 1n, plan, { from: k.address, auth: { by: k } })).wait();
    await assertNothingRests();
  });

  test("self-bundle from a constructor (counterfactual address registered by mistake) has no key: refused", async () => {
    const I = sv.interface;
    const ctorAddr = ethers.getCreateAddress({ from: lp.address, nonce: await provider.getTransactionCount(lp.address) });
    await (await sv.setSolverFrom(ctorAddr, true)).wait();                        // A1 alone cannot see this coming
    assert.equal(await provider.getCode(ctorAddr), "0x");
    const plan = opData(liqPlan(W), E18 / 100n);
    const hotSigned = (await signedData(plan, { maxBid: 1n })).data;               // a real key's auth, wrong signer
    const unsigned = encAuth(plan.execData, plan.minNet, 1n, 4_000_000_000n, "0x");
    for (const data of [hotSigned, unsigned]) {
      const nonce = await provider.getTransactionCount(lp.address);
      await expectCustomError(deploy(lp, O.OevCtorSelfBundler, [atlas.target, sv.target, ee.target, 1n, data]), I, "BadSolverAuth");
      if (data === hotSigned) assert.equal(ethers.getCreateAddress({ from: lp.address, nonce }), ctorAddr, "the bundler was the registered address");
    }
    assert.equal(await pool.liquidations(), 0n);
  });

  test("signature rules: wrong key, any tampered field, malleated / malformed sig, expiry, bid > maxBid, replay", async () => {
    const I = sv.interface;
    const plan = opData(liqPlan(W), E18 / 100n);
    const bid = E18 / 4n;
    const send = (data, o = {}) => atlas.connect(lp).solve(sv.target, o.from ?? hot.address, o.ee ?? ee.target, o.token ?? Z, o.bid ?? bid, data, GAS_LIAB);
    await expectCustomError(solve(Z, bid, plan, { auth: { by: attacker } }), I, "BadSolverAuth");   // signed by another key
    const { msg, sig, data } = await signedData(plan, { maxBid: bid });
    const re = (m) => encAuth(m.execData, m.minNetProfit, m.maxBid, m.validUntil, sig);
    await expectCustomError(send(data, { ee: fwd.target }), I, "BadSolverAuth");                   // other EE
    await expectCustomError(send(data, { token: A.target }), I, "BadSolverAuth");                  // other bid token
    await expectCustomError(send(re({ ...msg, minNetProfit: msg.minNetProfit + 1n })), I, "BadSolverAuth");
    await expectCustomError(send(re({ ...msg, maxBid: bid * 2n }), { bid: bid * 2n }), I, "BadSolverAuth");
    await expectCustomError(send(re({ ...msg, validUntil: msg.validUntil + 1n })), I, "BadSolverAuth");
    await expectCustomError(send(re({ ...msg, execData: liqPlan(W, { minProfitV3: 2n }) })), I, "BadSolverAuth");
    const S = ethers.Signature.from(sig);
    const N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141n;
    const high = ethers.concat([S.r, ethers.toBeHex(N - BigInt(S.s), 32), ethers.toBeHex(S.v === 27 ? 28 : 27, 1)]);
    for (const bad of [high, ethers.concat([S.r, S.s, "0x1d"]), ethers.dataSlice(sig, 0, 64), "0x", ethers.concat([sig, "0x00"])]) {
      await expectCustomError(send(encAuth(msg.execData, msg.minNetProfit, msg.maxBid, msg.validUntil, bad)), I, "BadSolverAuth");
    }
    await expectRevert(send(abi.encode(["bytes", "uint256"], [plan.execData, plan.minNet])));     // round-1 format refused
    await expectCustomError(send(data, { bid: bid + 1n }), I, "BidOverCap");                       // bid above signed maxBid
    const now = BigInt((await provider.getBlock("latest")).timestamp);
    const late = await signedData(plan, { maxBid: bid, validUntil: now });
    assert.deepEqual([...await expectCustomError(send(late.data), I, "Expired")], [now]);
    const e0 = await nativeBal(ee);
    await (await send(data, { bid: bid / 2n })).wait();                              // any bid <= maxBid (exPostBids)
    assert.equal((await nativeBal(ee)) - e0, bid / 2n, "bid paid exactly");
    assert.equal(await sv.usedAuth(ethers.TypedDataEncoder.hash(await authDomain(), AUTH_TYPES, msg)), true);
    await expectCustomError(send(data, { bid: bid / 2n }), I, "AuthUsed");          // one-shot
    await assertNothingRests();
  });
});

describe("coinbase entry (Ethereum builder bid)", () => {
  test("pays block.coinbase exactly the bid, only from realised profit, rest to treasury", async () => {
    const cb = ethers.Wallet.createRandom().address;
    await H.network.provider.request({ method: "hardhat_setCoinbase", params: [cb] });
    const bid = E18 / 4n;
    const t0 = await nativeBal(treasury.address);
    await (await coinbase(liqPlan(W), bid, E18 / 100n, BigInt(await blockNo()) + 2n)).wait();
    assert.equal(await nativeBal(cb), bid, "coinbase received exactly the bid (priority fee 0)");
    assert.equal((await nativeBal(treasury.address)) - t0, PROFIT - bid);
    await assertNothingRests();
  });

  test("bounded: bid over per-tx / daily cap, profit < bid + minNet, expired deadline, non-operator caller", async () => {
    const I = sv.interface;
    const dl = BigInt(await blockNo()) + 50n;
    await expectCustomError(coinbase(liqPlan(W), E18 + 1n, E18 / 100n, dl), I, "BidOverCap");
    await expectCustomError(coinbase(liqPlan(W), PROFIT, E18 / 100n, dl), I, "InsufficientProfit");
    await expectCustomError(coinbase(liqPlan(W), 1n, E18 / 100n, BigInt(await blockNo())), I, "Expired");
    for (const s of [attacker, owner, hot]) await expectCustomError(coinbase(liqPlan(W), 1n, E18 / 100n, dl, s), I, "Unauthorized");
    await (await coinbase(liqPlan(W), E18 / 2n, E18 / 100n, dl)).wait();
    await (await coinbase(liqPlan(W), E18 / 2n, E18 / 100n, dl)).wait();
    await expectCustomError(coinbase(liqPlan(W), E18 / 2n + 1n, E18 / 100n, dl), I, "BidOverCap");   // daily 1.5, shared with Atlas
    await (await coinbase(liqPlan(W), E18 / 2n, E18 / 100n, dl)).wait();             // exactly the daily cap
    await expectCustomError(coinbase(liqPlan(W), 1n, E18 / 100n, dl), I, "BidOverCap");
  });

  test("a re-entrant coinbase is refused", async () => {
    await (await fwd.setReenter(sv.target, sv.interface.encodeFunctionData("executeWithCoinbase", [liqPlan(W), 0n, E18 / 100n, 10n ** 9n]))).wait();
    await H.network.provider.request({ method: "hardhat_setCoinbase", params: [fwd.target] });
    await (await coinbase(liqPlan(W), 1000n, E18 / 100n, BigInt(await blockNo()) + 2n)).wait();
    assert.equal(errName(await fwd.lastRevert()), "Reentrancy");
  });
});

describe("governance and custody", () => {
  test("owner-only config; receive only from executor / WETH; emergencyWithdraw to treasury even while paused", async () => {
    const I = sv.interface;
    for (const call of [
      () => sv.connect(operator).setOperator(attacker.address), () => sv.connect(operator).setTreasury(attacker.address),
      () => sv.connect(operator).setSolverFrom(attacker.address, true), () => sv.connect(operator).setBidCap(Z, 1n, 1n, 1n),
      () => sv.connect(operator).emergencyWithdraw(Z, 0n), () => sv.connect(attacker).transferOwnership(attacker.address),
    ]) await expectCustomError(call(), I, "Unauthorized");
    await expectCustomError(sv.setTreasury(Z), I, "ZeroAddress");
    await expectCustomError(sv.setBidCap(Z, 1n, 1n, 0n), I, "MinNetBelowFloor");
    await expectCustomError(sv.setBidCap(lp.address, 1n, 1n, 1n), I, "NotContract");
    await expectCustomError(attacker.sendTransaction({ to: sv.target, value: 1n }), I, "Unauthorized");

    await (await W.connect(lp).transfer(sv.target, 5n)).wait();                    // stray token
    await (await sv.connect(operator).setPaused(true)).wait();
    const t0 = await W.balanceOf(treasury.address);
    await (await sv.emergencyWithdraw(W.target, 5n)).wait();
    assert.equal((await W.balanceOf(treasury.address)) - t0, 5n);
  });

  test("two-step ownership; a hot Atlas signer can never become owner", async () => {
    await (await sv.transferOwnership(hot.address)).wait();
    await expectCustomError(sv.connect(hot).acceptOwnership(), sv.interface, "Unauthorized");
    await (await sv.transferOwnership(attacker.address)).wait();
    await expectCustomError(sv.connect(lp).acceptOwnership(), sv.interface, "Unauthorized");
    await (await sv.connect(attacker).acceptOwnership()).wait();
    assert.equal(await sv.owner(), attacker.address);
    await expectCustomError(sv.setOperator(lp.address), sv.interface, "Unauthorized");
  });
});
