// ApexAtomicFlashExecutorV3: build gate + unit + adversarial tests on an in-process EVM (hardhat EDR), using the
// exact bytecode the pinned solc (compile_contract.mjs: 0.8.39, paris, 200 runs) produces. Run: cd mev_bot && npm test
// The sealed v2 executor and launch_lock.json are not touched; this suite also proves the lock manifest still matches.
import { describe, test, before, beforeEach } from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { ethers } from "ethers";
import { compileSources, PINNED_SOLC, COMPILER_SETTINGS } from "../../compile_contract.mjs";
import { SEALED_FILES } from "../../verify_launch_lock.mjs";
import { hre, KIT_DIR, deploy, expectCustomError, expectRevert } from "../helpers.mjs";

const SRC_PATH = path.resolve(KIT_DIR, "..", "contracts", "ApexAtomicFlashExecutorV3.sol");
const MOCK_PATH = path.join(KIT_DIR, "test", "contracts", "ApexV3Mocks.sol");
const E18 = 10n ** 18n;
const MAX = ethers.MaxUint256;
const Z = ethers.ZeroAddress;
const NATIVE = "0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE";
const FLASH_MORPHO = 0, FLASH_BALANCER = 1, FLASH_AAVE = 2, FLASH_EULER = 3, MODE_PAY = 1;
const RAB = 1020000000000000000n; // router: 1 A -> 1.02 B
const RBA = 990000000000000000n; //  router: 1 B -> 0.99 A  (cycle A -> B -> A nets ~ +0.98 %)
const X = 1000n * E18 + 12345n; // odd flash size: a static callData amount could never match it
const STEP_T = "tuple(address target,address tokenIn,address tokenOut,uint8 mode,uint256 amountIn,uint256 patchOffset,bytes callData)[]";
const FORBIDDEN = { 0x5f: "PUSH0", 0x5e: "MCOPY", 0x5c: "TLOAD", 0x5d: "TSTORE", 0xf4: "DELEGATECALL", 0xf2: "CALLCODE", 0xff: "SELFDESTRUCT" };

const q = (amt, rate) => (amt * rate) / E18;
const cycleProfit = (x) => q(q(x, RAB), RBA) - x;

let build, M, H, provider, owner, operator, treasury, attacker, lp;
let A, B, U, W, R, morpho, balancer, aave, euler, pm, preliq, vault, fwd, ex, I, snap;
let rI, pmI, vI, wI, aI;

function compileV3() {
  const { contracts, warnings } = compileSources({ "ApexAtomicFlashExecutorV3.sol": fs.readFileSync(SRC_PATH, "utf-8") });
  return { art: contracts["ApexAtomicFlashExecutorV3.sol"].ApexAtomicFlashExecutorV3, warnings };
}

/** Opcodes actually executed-as-code in runtime bytecode (PUSH data skipped, CBOR metadata trailer stripped). */
function runtimeOpcodes(hex) {
  const code = Buffer.from(hex.slice(2), "hex");
  const end = code.length - 2 - code.readUInt16BE(code.length - 2);
  const seen = new Set();
  for (let i = 0; i < end; i++) {
    const op = code[i];
    seen.add(op);
    if (op >= 0x60 && op <= 0x7f) i += op - 0x5f;
  }
  return seen;
}

const step = (target, tokenIn, tokenOut, callData, { mode = 0, amountIn = 0n, patchOffset = 0n } = {}) =>
  ({ target, tokenIn, tokenOut, mode, amountIn, patchOffset, callData });
// Router hop with a deliberately wrong static amount (1); patchOffset 68 makes it consume the live amount.
const swap = (tin, tout) => step(R.target, tin.target, tout.target, rI.encodeFunctionData("swap", [tin.target, tout.target, 1n, 0n]), { patchOffset: 68n });
const cycle = (tok = A) => [swap(tok, B), swap(B, tok)];
const LENDERS = () => [[FLASH_MORPHO, morpho], [FLASH_BALANCER, balancer], [FLASH_AAVE, aave], [FLASH_EULER, euler]];
// Every approval-granting selector the executor must refuse, keyed by the exact signature it comes from.
const FORBIDDEN_SIGS = [
  "approve(address,uint256)", "increaseAllowance(address,uint256)", "increaseApproval(address,uint256)",
  "setApprovalForAll(address,bool)", "approve(address,uint256,uint256)", "setOperator(address,bool)",
  "approve(address,address,uint160,uint48)", "setAccountOperator(address,address,bool)",
  "permit(address,address,uint256,uint256,uint8,bytes32,bytes32)", "permit(address,address,uint256,uint256,bool,uint8,bytes32,bytes32)",
];
const encSteps = (steps) => ethers.AbiCoder.defaultAbiCoder().encode([STEP_T], [steps]);

function v4Steps(amount = X) {
  return [
    step(pm.target, Z, A.target, pmI.encodeFunctionData("take", [A.target, ex.target, amount])),
    ...cycle(),
    step(pm.target, Z, Z, pmI.encodeFunctionData("sync", [A.target])),
    step(pm.target, A.target, Z, pmI.encodeFunctionData("settle", []), { mode: MODE_PAY, amountIn: amount }),
  ];
}

function batchSteps(extra = []) {
  return [
    step(vault.target, Z, A.target, vI.encodeFunctionData("borrow", [X])),
    ...extra,
    ...cycle(),
    step(vault.target, A.target, Z, vI.encodeFunctionData("repay", [X]), { amountIn: X }),
    step(vault.target, Z, Z, vI.encodeFunctionData("checkAccountStatus", [])),
  ];
}

const addr = async (s) => (typeof s === "string" ? s : s.target ?? (await s.getAddress()));
const bal = async (tok, who) => tok.balanceOf(await addr(who));

async function assertNoAllowances() {
  for (const tok of [A, B, U, W]) {
    for (const sp of [R, morpho, balancer, aave, euler, pm, preliq, vault, fwd]) {
      assert.equal(await tok.allowance(ex.target, sp.target), 0n, "leftover approval");
    }
  }
}

async function assertSwept(token, beforeTreasury, profit) {
  assert.equal((await bal(token, treasury)) - beforeTreasury, profit, "profit swept to treasury");
  assert.equal(await bal(token, ex), 0n, "executor holds nothing after the trade");
  await assertNoAllowances();
}

before(async () => {
  build = compileV3();
  M = compileSources({ "ApexV3Mocks.sol": fs.readFileSync(MOCK_PATH, "utf-8") }).contracts["ApexV3Mocks.sol"];
  H = hre();
  provider = new ethers.BrowserProvider(H.network.provider, undefined, { cacheTimeout: -1 });
  [owner, operator, treasury, attacker, lp] = await Promise.all([0, 1, 2, 3, 4].map((i) => provider.getSigner(i)));
  const dm = (name, args = []) => deploy(lp, M[name], args);

  [A, B, U, W, R, fwd] = [await dm("V3Token"), await dm("V3Token"), await dm("V3Usdt"), await dm("V3Weth"), await dm("V3Router"), await dm("V3Forwarder")];
  [morpho, balancer, aave, pm] = [await dm("V3Morpho"), await dm("V3Balancer"), await dm("V3Aave"), await dm("V3PoolManager")];
  preliq = await dm("V3PreLiquidation", [B.target, A.target]);
  euler = await dm("V3EulerVault", [A.target]);
  vault = await dm("V3DeferredVault", [A.target]);
  [rI, pmI, vI, wI, aI] = [R.interface, pm.interface, vault.interface, W.interface, A.interface];

  for (const tok of [A, B, U, W]) await (await tok.mint(R.target, 10n ** 30n)).wait();
  for (const [tin, tout] of [[A, B], [U, B], [W, B]]) {
    await (await R.setRate(tin.target, tout.target, RAB)).wait();
    await (await R.setRate(tout.target, tin.target, RBA)).wait();
  }
  for (const c of [morpho, balancer, aave, euler, pm, vault]) await (await A.mint(c.target, 10n ** 24n)).wait();
  for (const c of [morpho, balancer]) await (await U.mint(c.target, 10n ** 24n)).wait();
  await (await B.mint(preliq.target, 10n ** 24n)).wait();
  await (await W.connect(lp).deposit({ value: 5n * E18 })).wait(); // real native backing for withdraw()
  await (await W.connect(lp).transfer(morpho.target, 5n * E18)).wait();

  ex = await deploy(owner, build.art, [await owner.getAddress(), await operator.getAddress(), await treasury.getAddress()]);
  I = ex.interface;
  await (await ex.setAllowlist([morpho.target, balancer.target, aave.target, euler.target, pm.target, preliq.target], true, true)).wait();
  await (await ex.setAllowlist([R.target, pm.target, vault.target, W.target], false, true)).wait();
  snap = await H.network.provider.request({ method: "evm_snapshot", params: [] });
});

beforeEach(async () => {
  await H.network.provider.request({ method: "evm_revert", params: [snap] });
  snap = await H.network.provider.request({ method: "evm_snapshot", params: [] });
});

describe("build gate", () => {
  test("compiles with the pinned solc for paris, zero warnings, under EIP-170", () => {
    assert.equal(PINNED_SOLC, "0.8.39");
    assert.equal(COMPILER_SETTINGS.evmVersion, "paris");
    assert.deepEqual(build.warnings.map((w) => w.message), []);
    const bytes = (build.art.deployedBytecode.length - 2) / 2;
    assert.ok(bytes > 1000 && bytes <= 24576, `runtime ${bytes} bytes`);
  });

  test("runtime bytecode has no PUSH0 / MCOPY / TLOAD / TSTORE / DELEGATECALL / CALLCODE / SELFDESTRUCT", () => {
    const ops = runtimeOpcodes(build.art.deployedBytecode);
    assert.ok(ops.has(0xf1), "sanity: CALL is present");
    const bad = Object.entries(FORBIDDEN).filter(([op]) => ops.has(Number(op))).map(([, n]) => n);
    assert.deepEqual(bad, []);
    const src = fs.readFileSync(SRC_PATH, "utf-8");
    assert.doesNotMatch(src, /\.delegatecall\s*\(|selfdestruct\s*\(|tx\.origin/);
    assert.equal((src.match(/\bassembly\b/g) || []).length, 1, "only the memory-safe patch mstore");
  });

  test("the sealed launch lock matches every sealed file, the V3 sources included (Wave 67 D3), never the V3 test mocks", () => {
    const lock = JSON.parse(fs.readFileSync(path.join(KIT_DIR, "launch_lock.json"), "utf-8"));
    const sha = (rel) => crypto.createHash("sha256").update(fs.readFileSync(path.resolve(KIT_DIR, "..", rel), "utf-8").replace(/\r\n/g, "\n")).digest("hex");
    assert.equal(SEALED_FILES.length, 28);
    assert.deepEqual(Object.fromEntries(SEALED_FILES.map((f) => [f, sha(f)])), lock.files);
    assert.ok(Object.keys(lock.files).includes("contracts/ApexAtomicFlashExecutorV3.sol"));
    assert.ok(!Object.keys(lock.files).some((f) => /ApexV3Mocks|executor_v3/.test(f)));
  });
});

describe("roles and governance", () => {
  test("constructor refuses zero owner or treasury; roles set", async () => {
    assert.equal(await ex.owner(), await owner.getAddress());
    assert.equal(await ex.operator(), await operator.getAddress());
    assert.equal(await ex.treasury(), await treasury.getAddress());
    const f = new ethers.ContractFactory(build.art.abi, build.art.bytecode, owner);
    await expectCustomError(f.deploy(Z, Z, await treasury.getAddress()), I, "ZeroAddress");
    await expectCustomError(f.deploy(await owner.getAddress(), Z, Z), I, "ZeroAddress");
  });

  test("only the owner edits allowlists, operator, treasury, unpause, ownership, emergencyWithdraw", async () => {
    const op = ex.connect(operator);
    await expectCustomError(op.setAllowlist([await attacker.getAddress()], false, true), I, "Unauthorized");
    await expectCustomError(op.setAllowlist([await attacker.getAddress()], true, true), I, "Unauthorized");
    await expectCustomError(op.setOperator(await attacker.getAddress()), I, "Unauthorized");
    await expectCustomError(op.setTreasury(await attacker.getAddress()), I, "Unauthorized");
    await expectCustomError(op.unpause(), I, "Unauthorized");
    await expectCustomError(op.transferOwnership(await attacker.getAddress()), I, "Unauthorized");
    await expectCustomError(op.emergencyWithdraw(A.target, 0), I, "Unauthorized");
    await expectCustomError(ex.connect(attacker).pause(), I, "Unauthorized");
    await expectCustomError(ex.connect(attacker).executeBatchSteps(batchSteps(), A.target, 1n), I, "Unauthorized");
    await expectCustomError(ex.setAllowlist([Z], false, true), I, "ZeroAddress");
    await expectCustomError(ex.setAllowlist([ex.target], false, true), I, "ZeroAddress");
    await expectCustomError(ex.setTreasury(Z), I, "ZeroAddress");
    await (await ex.transferOwnership(await lp.getAddress())).wait();
    await expectCustomError(ex.connect(attacker).acceptOwnership(), I, "Unauthorized");
    await (await ex.connect(lp).acceptOwnership()).wait();
    assert.equal(await ex.owner(), await lp.getAddress());
  });

  test("emergencyWithdraw always pays the cold treasury (ERC-20 and native)", async () => {
    await (await A.mint(ex.target, 7n * E18)).wait();
    await (await lp.sendTransaction({ to: ex.target, value: E18 })).wait();
    const [t0, n0] = [await bal(A, treasury), await provider.getBalance(await treasury.getAddress())];
    await (await ex.emergencyWithdraw(A.target, 0)).wait();
    await (await ex.emergencyWithdraw(NATIVE, 0)).wait();
    assert.equal((await bal(A, treasury)) - t0, 7n * E18);
    assert.equal((await provider.getBalance(await treasury.getAddress())) - n0, E18);
  });

  test("paused refuses all 4 paths; operator pauses, only owner unpauses", async () => {
    await (await ex.connect(operator).pause()).wait();
    const op = ex.connect(operator);
    await expectCustomError(op.executeUniV4Unlock(pm.target, encSteps(v4Steps()), A.target, 1n), I, "IsPaused");
    await expectCustomError(op.executeFlashSteps(FLASH_MORPHO, morpho.target, A.target, X, cycle(), A.target, 1n), I, "IsPaused");
    await expectCustomError(op.executeMorphoPreLiq(preliq.target, "0x", cycle(B).slice(1), A.target, 1n), I, "IsPaused");
    await expectCustomError(op.executeBatchSteps(batchSteps(), A.target, 1n), I, "IsPaused");
    await (await ex.unpause()).wait();
    await (await op.executeBatchSteps(batchSteps(), A.target, 1n)).wait();
  });
});

describe("path 1: Uniswap V4 unlock", () => {
  test("take -> 2 patched hops -> sync -> pay+settle; deltas net to zero; profit swept to treasury", async () => {
    const t0 = await bal(A, treasury);
    await (await ex.connect(operator).executeUniV4Unlock(pm.target, encSteps(v4Steps()), A.target, 1n)).wait();
    await assertSwept(A, t0, cycleProfit(X));
    assert.equal(await R.lastAmountIn(), q(X, RAB), "hop 2 consumed hop 1's exact live output");
    assert.equal(await pm.delta(A.target), 0n);
    assert.equal(await pm.unlocked(), false);
  });

  test("a pool manager that never calls back cannot leave the trade half-done (CallbackMissing)", async () => {
    await (await pm.setAttack(3, "0x", Z)).wait();
    await expectCustomError(ex.connect(operator).executeUniV4Unlock(pm.target, encSteps(v4Steps()), A.target, 1n), I, "CallbackMissing");
  });

  test("double unlockCallback and replaced unlock data are refused", async () => {
    await (await pm.setAttack(1, "0x", Z)).wait();
    await expectCustomError(ex.connect(operator).executeUniV4Unlock(pm.target, encSteps(v4Steps()), A.target, 1n), I, "InvalidCallback");
    await (await pm.setAttack(2, encSteps(v4Steps(X - 1n)), Z)).wait();
    await expectCustomError(ex.connect(operator).executeUniV4Unlock(pm.target, encSteps(v4Steps()), A.target, 1n), I, "InvalidCallback");
  });
});

describe("path 2: flash loan + steps", () => {
  test("Morpho (0 bp): 2-hop patched cycle, exact profit to treasury, zero approvals left", async () => {
    const [t0, m0] = [await bal(A, treasury), await bal(A, morpho)];
    await (await ex.connect(operator).executeFlashSteps(FLASH_MORPHO, morpho.target, A.target, X, cycle(), A.target, 1n)).wait();
    await assertSwept(A, t0, cycleProfit(X));
    assert.equal(await bal(A, morpho), m0, "lender repaid exactly");
    assert.equal(await R.lastAmountIn(), q(X, RAB));
  });

  test("Balancer vault (0 bp, repaid by transfer)", async () => {
    const t0 = await bal(A, treasury);
    await (await ex.connect(operator).executeFlashSteps(FLASH_BALANCER, balancer.target, A.target, X, cycle(), A.target, 1n)).wait();
    await assertSwept(A, t0, cycleProfit(X));
  });

  test("Aave V3 (5 bp premium is paid out of the gain)", async () => {
    const t0 = await bal(A, treasury);
    await (await ex.connect(operator).executeFlashSteps(FLASH_AAVE, aave.target, A.target, X, cycle(), A.target, 1n)).wait();
    await assertSwept(A, t0, cycleProfit(X) - (X * 5n) / 10000n);
  });

  test("native wrap/unwrap: WETH.withdraw (patched) -> deposit{value} -> 2 hops, profit in WETH", async () => {
    const x = 3n * E18 + 7n;
    const steps = [
      step(W.target, Z, NATIVE, wI.encodeFunctionData("withdraw", [1n]), { patchOffset: 4n }),
      step(W.target, NATIVE, W.target, wI.encodeFunctionData("deposit", [])),
      ...cycle(W),
    ];
    const t0 = await bal(W, treasury);
    await (await ex.connect(operator).executeFlashSteps(FLASH_MORPHO, morpho.target, W.target, x, steps, W.target, 1n)).wait();
    await assertSwept(W, t0, cycleProfit(x));
    assert.equal(await provider.getBalance(ex.target), 0n);
  });

  test("USDT-style loan token (no bool returns, approve-from-zero): works and leaves every approval at 0", async () => {
    const t0 = await bal(U, treasury);
    const c0 = await U.approveCalls();
    await (await ex.connect(operator).executeFlashSteps(FLASH_MORPHO, morpho.target, U.target, X, cycle(U), U.target, 1n)).wait();
    await assertSwept(U, t0, cycleProfit(X));
    // router hop: 0, amount, 0; lender: 0, amount, then the post-flash reset to 0
    assert.equal((await U.approveCalls()) - c0, 6n);
  });

  test("Euler V2 EVK vault (0 bp, onFlashLoan, push-repaid): exact profit, vault balance restored", async () => {
    const [t0, v0] = [await bal(A, treasury), await bal(A, euler)];
    await (await ex.connect(operator).executeFlashSteps(FLASH_EULER, euler.target, A.target, X, cycle(), A.target, 1n)).wait();
    await assertSwept(A, t0, cycleProfit(X));
    assert.equal(await bal(A, euler), v0);
  });

  test("push-repaid lenders (Balancer) get no approval at all: USDT approve calls are the router hop's 3 only", async () => {
    const t0 = await bal(U, treasury);
    const c0 = await U.approveCalls();
    await (await ex.connect(operator).executeFlashSteps(FLASH_BALANCER, balancer.target, U.target, X, cycle(U), U.target, 1n)).wait();
    await assertSwept(U, t0, cycleProfit(X));
    assert.equal((await U.approveCalls()) - c0, 3n);
  });

  test("profit < minProfit reverts atomically (zero loss); simulation reports the exact profit", async () => {
    const p = cycleProfit(X);
    const op = ex.connect(operator);
    const args = [FLASH_MORPHO, morpho.target, A.target, X, cycle()];
    const sim = await expectCustomError(op.executeFlashSteps.staticCall(...args, A.target, MAX), I, "InsufficientProfit");
    assert.deepEqual([sim[0], sim[1]], [p, MAX]);
    const [t0, m0] = [await bal(A, treasury), await bal(A, morpho)];
    await expectCustomError(op.executeFlashSteps(...args, A.target, p + 1n), I, "InsufficientProfit");
    assert.equal(await bal(A, treasury), t0);
    assert.equal(await bal(A, morpho), m0);
    await expectCustomError(op.executeFlashSteps(...args, A.target, 0n), I, "ZeroMinProfit");
    await (await op.executeFlashSteps(...args, A.target, p)).wait(); // exactly minProfit passes
  });

  test("a losing cycle reverts whole (the lender's pull fails first) and every lender keeps every unit", async () => {
    await (await R.setRate(B.target, A.target, 970000000000000000n)).wait();
    for (const [kind, lender] of LENDERS()) {
      const [l0, t0] = [await bal(A, lender), await bal(A, treasury)];
      await expectRevert(ex.connect(operator).executeFlashSteps(kind, lender.target, A.target, X, cycle(), A.target, 1n));
      assert.deepEqual([await bal(A, lender), await bal(A, treasury), await bal(A, ex)], [l0, t0, 0n]);
    }
  });

  test("forged callback senders are refused: direct EOA calls and a relay with the right data", async () => {
    const at = ex.connect(attacker);
    await expectCustomError(at.onMorphoFlashLoan(1n, "0x"), I, "InvalidCallback");
    await expectCustomError(at.receiveFlashLoan([A.target], [1n], [0n], "0x"), I, "InvalidCallback");
    await expectCustomError(at.executeOperation(A.target, 1n, 0n, ex.target, "0x"), I, "InvalidCallback");
    await expectCustomError(at.unlockCallback("0x"), I, "InvalidCallback");
    await expectCustomError(at.onPreLiquidate(1n, "0x"), I, "InvalidCallback");
    await expectCustomError(at.onFlashLoan("0x"), I, "InvalidCallback");
    await (await morpho.setAttack(4, "0x", fwd.target)).wait();
    const err = await expectCustomError(ex.connect(operator).executeFlashSteps(FLASH_MORPHO, morpho.target, A.target, X, cycle(), A.target, 1n), I, "InvalidCallback");
    assert.equal(err[0], fwd.target);
  });

  test("double callback and swapped callback data are refused for every lender", async () => {
    const op = ex.connect(operator);
    for (const [kind, lender] of LENDERS()) {
      await (await lender.setAttack(1, "0x", Z)).wait();
      await expectCustomError(op.executeFlashSteps(kind, lender.target, A.target, X, cycle(), A.target, 1n), I, "InvalidCallback");
      const forged = ethers.AbiCoder.defaultAbiCoder().encode(["address", "uint256", STEP_T], [A.target, X, cycle().slice(0, 1)]);
      await (await lender.setAttack(2, forged, Z)).wait();
      await expectCustomError(op.executeFlashSteps(kind, lender.target, A.target, X, cycle(), A.target, 1n), I, "InvalidCallback");
    }
  });

  test("non-allowlisted provider, non-allowlisted target, unknown kind, bad patch, raw approve are refused", async () => {
    const op = ex.connect(operator);
    await expectCustomError(op.executeFlashSteps(FLASH_MORPHO, fwd.target, A.target, X, cycle(), A.target, 1n), I, "ProviderNotAllowed");
    const rogue = [step(fwd.target, A.target, B.target, "0x12345678"), swap(B, A)];
    const t = await expectCustomError(op.executeFlashSteps(FLASH_MORPHO, morpho.target, A.target, X, rogue, A.target, 1n), I, "TargetNotAllowed");
    assert.equal(t[0], fwd.target);
    await expectCustomError(op.executeFlashSteps(7, morpho.target, A.target, X, cycle(), A.target, 1n), I, "UnknownFlashKind");
    const badPatch = [{ ...swap(A, B), patchOffset: 200n }, swap(B, A)];
    await expectCustomError(op.executeFlashSteps(FLASH_MORPHO, morpho.target, A.target, X, badPatch, A.target, 1n), I, "BadPatch");
    await (await ex.setAllowlist([A.target], false, true)).wait(); // even an allowlisted token cannot get a raw approve
    const approveStep = [step(A.target, Z, Z, aI.encodeFunctionData("approve", [await attacker.getAddress(), MAX])), ...cycle()];
    await expectCustomError(op.executeFlashSteps(FLASH_MORPHO, morpho.target, A.target, X, approveStep, A.target, 1n), I, "ForbiddenSelector");
    await (await ex.setAllowlist([R.target], false, false)).wait(); // owner revokes the router: plan dies
    await expectCustomError(op.executeFlashSteps(FLASH_MORPHO, morpho.target, A.target, X, cycle(), A.target, 1n), I, "TargetNotAllowed");
  });
});

describe("path 3: Morpho PreLiquidation", () => {
  const S = 1000n * E18, REPAY = 950n * E18;
  const preArgs = async () => ethers.AbiCoder.defaultAbiCoder().encode(["address", "uint256", "uint256"], [await lp.getAddress(), S, REPAY]);

  test("seize -> onPreLiquidate -> patched unwind -> exact repay; profit swept, no collateral left", async () => {
    const t0 = await bal(A, treasury);
    await (await ex.connect(operator).executeMorphoPreLiq(preliq.target, await preArgs(), [swap(B, A)], A.target, 1n)).wait();
    await assertSwept(A, t0, q(S, RBA) - REPAY);
    assert.equal(await bal(B, ex), 0n);
    assert.equal(await R.lastAmountIn(), S, "unwind consumed exactly the seized collateral");
  });

  test("double / relayed / data-swapped onPreLiquidate is refused; unprofitable unwind reverts", async () => {
    const op = ex.connect(operator);
    const call = async (min = 1n) => op.executeMorphoPreLiq(preliq.target, await preArgs(), [swap(B, A)], A.target, min);
    await (await preliq.setAttack(1, "0x", Z)).wait();
    await expectCustomError(call(), I, "InvalidCallback");
    await (await preliq.setAttack(4, "0x", fwd.target)).wait();
    await expectCustomError(call(), I, "InvalidCallback");
    await (await preliq.setAttack(2, "0x1234", Z)).wait();
    await expectCustomError(call(), I, "InvalidCallback");
    await (await preliq.setAttack(0, "0x", Z)).wait();
    await expectCustomError(call(q(S, RBA) - REPAY + 1n), I, "InsufficientProfit");
  });
});

describe("path 4: atomic batch (EVC-style deferred liquidity)", () => {
  test("borrow -> 2 patched hops -> repay -> account check; profit swept, debt closed", async () => {
    const t0 = await bal(A, treasury);
    await (await ex.connect(operator).executeBatchSteps(batchSteps(), A.target, 1n)).wait();
    await assertSwept(A, t0, cycleProfit(X));
    assert.equal(await vault.debt(ex.target), 0n);
  });

  test("no callback is accepted during a batch, and re-entry into execute* is refused (Reentrancy)", async () => {
    await (await ex.setOperator(fwd.target)).wait(); // worst case: the hot role is a contract a step can reach
    await (await ex.setAllowlist([fwd.target], false, true)).wait();
    const fI = fwd.interface;
    const reenter = step(fwd.target, Z, Z, fI.encodeFunctionData("tryForward", [ex.target, I.encodeFunctionData("executeBatchSteps", [[], A.target, 1n])]));
    await (await ex.executeBatchSteps(batchSteps([reenter]), A.target, 1n)).wait();
    assert.equal(I.parseError(await fwd.lastRevert()).name, "Reentrancy");
    const cb = step(fwd.target, Z, Z, fI.encodeFunctionData("tryForward", [ex.target, I.encodeFunctionData("unlockCallback", [encSteps([])])]));
    await (await ex.executeBatchSteps(batchSteps([cb]), A.target, 1n)).wait();
    assert.equal(I.parseError(await fwd.lastRevert()).name, "InvalidCallback");
  });

  test("an unrepaid deferred borrow fails the whole batch; minProfit above the gain reverts", async () => {
    const op = ex.connect(operator);
    const noRepay = batchSteps().filter((s, i) => i !== 3);
    await expectCustomError(op.executeBatchSteps(noRepay, A.target, 1n), I, "StepFailed");
    await expectCustomError(op.executeBatchSteps(batchSteps(), A.target, cycleProfit(X) + 1n), I, "InsufficientProfit");
    assert.equal(await vault.debt(ex.target), 0n);
  });
});

describe("review hardening (Carbon CHANGES_REQUESTED on PR #486)", () => {
  const S = 1000n * E18, REPAY = 950n * E18, STASH_B = 5n * E18, STASH_N = E18;
  const preArgs = async (who = lp) => ethers.AbiCoder.defaultAbiCoder().encode(["address", "uint256", "uint256"], [await addr(who), S, REPAY]);
  // Each path, with `extra` steps appended at the very end (after the plan has already made its profit).
  const PATHS = {
    v4: async (extra, min = 1n) => ex.connect(operator).executeUniV4Unlock(pm.target, encSteps([...v4Steps(), ...extra]), A.target, min),
    flash: async (extra, min = 1n) => ex.connect(operator).executeFlashSteps(FLASH_MORPHO, morpho.target, A.target, X, [...cycle(), ...extra], A.target, min),
    preliq: async (extra, min = 1n) => ex.connect(operator).executeMorphoPreLiq(preliq.target, await preArgs(), [swap(B, A), ...extra], A.target, min),
    batch: async (extra, min = 1n) => ex.connect(operator).executeBatchSteps([...batchSteps(), ...extra], A.target, min),
  };

  test("#1 a pinned amountIn cannot drain a pre-existing ERC-20 balance on any path (BalanceDecreased)", async () => {
    await (await B.mint(ex.target, STASH_B)).wait();
    const drain = { ...swap(B, A), amountIn: STASH_B }; // sells the stash for more "profit" in A
    for (const [name, run] of Object.entries(PATHS)) {
      const err = await expectCustomError(run([drain]), I, "BalanceDecreased");
      assert.deepEqual([err[0], err[1], err[2]], [B.target, STASH_B, 0n], name);
    }
    assert.equal(await bal(B, ex), STASH_B);
  });

  test("#1 a pinned NATIVE amountIn cannot drain pre-existing native coin on any path (BalanceDecreased)", async () => {
    await (await lp.sendTransaction({ to: ex.target, value: STASH_N })).wait();
    const drain = step(W.target, NATIVE, W.target, wI.encodeFunctionData("deposit", []), { amountIn: STASH_N });
    for (const [name, run] of Object.entries(PATHS)) {
      const err = await expectCustomError(run([drain]), I, "BalanceDecreased");
      assert.deepEqual([err[0], err[1], err[2]], [ethers.getAddress(NATIVE), STASH_N, 0n], name);
    }
    assert.equal(await provider.getBalance(ex.target), STASH_N);
    for (const run of Object.values(PATHS)) await (await run([])).wait(); // untouched stash: every path still runs
  });

  test("#2 all 10 approval-granting selectors are refused, including Uniswap V4 ERC-6909 on the PoolManager", async () => {
    assert.deepEqual(FORBIDDEN_SIGS.map((s) => ethers.id(s).slice(0, 10)), [
      "0x095ea7b3", "0x39509351", "0xd73dd623", "0xa22cb465", "0x426a8493",
      "0x558a7297", "0x87517c45", "0x9f5c462a", "0xd505accf", "0x8fcbaf0c",
    ]);
    await (await ex.setAllowlist([A.target], false, true)).wait();
    for (const sig of FORBIDDEN_SIGS) {
      const frag = ethers.FunctionFragment.from(`function ${sig}`);
      const cd = new ethers.Interface([frag]).encodeFunctionData(frag, frag.inputs.map((p) => (p.type === "address" ? lp.address ?? Z : p.type === "bool" ? true : p.type === "bytes32" ? ethers.ZeroHash : 1n)));
      for (const target of [A.target, pm.target]) {
        const err = await expectCustomError(PATHS.batch([step(target, Z, Z, cd)]), I, "ForbiddenSelector");
        assert.equal(err[0], 5n, sig); // the appended step sits after the 5 batch steps
      }
    }
  });

  test("#2 / #7 BadPatch for patchOffset 1, 3, beyond the calldata, and MaxUint256 (no Panic 0x11)", async () => {
    for (const off of [1n, 3n, 101n, 2n ** 255n, MAX]) { // 132-byte swap calldata: 100 is the last valid offset
      const bad = [{ ...swap(A, B), patchOffset: off }, swap(B, A)];
      const err = await expectCustomError(ex.connect(operator).executeFlashSteps(FLASH_MORPHO, morpho.target, A.target, X, bad, A.target, 1n), I, "BadPatch");
      assert.equal(err[0], 0n);
    }
    const short = step(R.target, Z, Z, "0x12345678", { patchOffset: 4n }); // calldata shorter than 36 bytes
    await expectCustomError(PATHS.batch([short]), I, "BadPatch");
  });

  test("#3 Euler EVK flash: double / relayed / data-swapped onFlashLoan refused; a skipped callback reverts whole", async () => {
    const op = ex.connect(operator);
    const run = () => op.executeFlashSteps(FLASH_EULER, euler.target, A.target, X, cycle(), A.target, 1n);
    await (await euler.setAttack(1, "0x", Z)).wait();
    await expectCustomError(run(), I, "InvalidCallback");
    await (await euler.setAttack(4, "0x", fwd.target)).wait();
    assert.equal((await expectCustomError(run(), I, "InvalidCallback"))[0], fwd.target);
    await (await euler.setAttack(2, "0x1234", Z)).wait();
    await expectCustomError(run(), I, "InvalidCallback");
    await (await euler.setAttack(3, "0x", Z)).wait(); // the vault's own repayment check fires before CallbackMissing
    assert.match(await expectRevert(run()), /E_FlashLoanNotRepaid/);
  });

  test("#4 emergencyWithdraw locks the phase: a re-entrant treasury cannot start a trade or a callback", async () => {
    await (await ex.setOperator(fwd.target)).wait();
    await (await ex.setTreasury(fwd.target)).wait();
    await (await lp.sendTransaction({ to: ex.target, value: STASH_N })).wait();
    await (await fwd.setReenter(ex.target, I.encodeFunctionData("executeBatchSteps", [batchSteps(), A.target, 1n]))).wait();
    await (await ex.emergencyWithdraw(NATIVE, 0)).wait();
    assert.equal(I.parseError(await fwd.lastRevert()).name, "Reentrancy");
    await (await lp.sendTransaction({ to: ex.target, value: STASH_N })).wait();
    await (await fwd.setReenter(ex.target, I.encodeFunctionData("unlockCallback", [encSteps([])]))).wait();
    await (await ex.emergencyWithdraw(NATIVE, 0)).wait();
    assert.equal(I.parseError(await fwd.lastRevert()).name, "InvalidCallback");
    assert.equal(await provider.getBalance(fwd.target), 2n * STASH_N);
  });

  test("#5 provider = address(0) is refused (ProviderNotAllowed) on paths 1-3", async () => {
    const op = ex.connect(operator);
    await expectCustomError(op.executeUniV4Unlock(Z, encSteps(v4Steps()), A.target, 1n), I, "ProviderNotAllowed");
    await expectCustomError(op.executeFlashSteps(FLASH_MORPHO, Z, A.target, X, cycle(), A.target, 1n), I, "ProviderNotAllowed");
    await expectCustomError(op.executeMorphoPreLiq(Z, await preArgs(), [swap(B, A)], A.target, 1n), I, "ProviderNotAllowed");
  });

  test("#6 code-less accounts cannot be allowlisted, and a target whose code vanished is refused", async () => {
    const eoa = await attacker.getAddress();
    assert.equal((await expectCustomError(ex.setAllowlist([eoa], false, true), I, "NoCode"))[0], eoa);
    await expectCustomError(ex.setAllowlist([eoa], true, true), I, "NoCode");
    await (await ex.setAllowlist([eoa], false, false)).wait(); // revoking needs no code
    await H.network.provider.request({ method: "hardhat_setCode", params: [R.target, "0x"] });
    assert.equal((await expectCustomError(PATHS.batch([]), I, "TargetNotAllowed"))[0], R.target);
  });

  test("#7 push-repaid kinds (Balancer, Euler) never approve the lender; pull-repaid kinds reset to 0", async () => {
    for (const [kind, lender] of LENDERS()) {
      await (await ex.connect(operator).executeFlashSteps(kind, lender.target, A.target, X, cycle(), A.target, 1n)).wait();
    }
    await assertNoAllowances();
  });
});
