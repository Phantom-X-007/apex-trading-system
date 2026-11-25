// ApexAtomicFlashExecutor v2: unit + adversarial tests on an in-process EVM (hardhat EDR), using the exact
// bytecode compile_contract.mjs produces with the pinned solc. Run: cd mev_bot && npm test
import { describe, test, before, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { ethers } from "ethers";
import {
  hre, executorArtifact, deploy, deployMock, expectCustomError, expectRevert, poolStep, routerStep,
  STEP_ALGEBRA, FLASH_MORPHO, FLASH_AAVE, MAX,
} from "../helpers.mjs";

const E18 = 10n ** 18n;
const P_CHEAP = 40000n;   // pool1: raw B per raw A x1e18 (A is cheap here)
const P_DEAR = 40400n;    // pool2: A is 1 % dearer here
const FLASH = 1000n * E18;

let H, provider, owner, operator, treasury, attacker, lp;
let A, B, U, morpho, aave, pool1, pool2, algebraDear, evil, ex, I;
let snap;

async function bal(token, who) {
  return token.balanceOf(typeof who === "string" ? who : await who.getAddress());
}

function arbPlan(minProfit, steps) {
  return { minProfit, steps };
}

// The canonical profitable cycle: A -> B where A is dear (pool2), B -> A where A is cheap (pool1).
function cycleSteps() {
  return [
    poolStep(pool2.target, A.target, B.target, true),
    poolStep(pool1.target, B.target, A.target, false),
  ];
}

before(async () => {
  H = hre();
  provider = new ethers.BrowserProvider(H.network.provider, undefined, { cacheTimeout: -1 });
  [owner, operator, treasury, attacker, lp] = await Promise.all([0, 1, 2, 3, 4].map((i) => provider.getSigner(i)));

  A = await deployMock(lp, "MockERC20", ["Wrapped HYPE (test)", "WHYPE", 18]);
  B = await deployMock(lp, "MockERC20", ["Unit BTC (test)", "UBTC", 8]);
  U = await deployMock(lp, "MockNoReturnERC20");
  morpho = await deployMock(lp, "MockMorpho");
  aave = await deployMock(lp, "MockAavePool");
  pool1 = await deployMock(lp, "MockV3Pool", [A.target, B.target, P_CHEAP, 3000, 0]);
  pool2 = await deployMock(lp, "MockV3Pool", [A.target, B.target, P_DEAR, 3000, 0]);
  algebraDear = await deployMock(lp, "MockV3Pool", [A.target, B.target, P_DEAR, 3000, 1]);
  evil = await deployMock(lp, "EvilRouter");

  for (const c of [morpho, aave, pool1, pool2, algebraDear]) {
    await (await A.mint(c.target, 10n ** 24n)).wait();
    await (await B.mint(c.target, 10n ** 14n)).wait();
  }
  await (await B.mint(evil.target, 10n ** 14n)).wait();
  await (await A.mint(evil.target, 10n ** 24n)).wait();

  const art = executorArtifact();
  ex = await deploy(owner, art, [
    await owner.getAddress(),
    await operator.getAddress(),
    await treasury.getAddress(),
    [morpho.target, aave.target, pool1.target, pool2.target, algebraDear.target, evil.target],
  ]);
  I = ex.interface;
  snap = await H.network.provider.request({ method: "evm_snapshot", params: [] });
});

beforeEach(async () => {
  await H.network.provider.request({ method: "evm_revert", params: [snap] });
  snap = await H.network.provider.request({ method: "evm_snapshot", params: [] });
});

describe("deployment and roles", () => {
  test("constructor sets roles and whitelist; zero owner or treasury is refused", async () => {
    assert.equal(await ex.owner(), await owner.getAddress());
    assert.equal(await ex.operator(), await operator.getAddress());
    assert.equal(await ex.treasury(), await treasury.getAddress());
    assert.equal(await ex.whitelistedTarget(pool1.target), true);
    const art = executorArtifact();
    const f = new ethers.ContractFactory(art.abi, art.bytecode, owner);
    await expectCustomError(f.deploy(ethers.ZeroAddress, ethers.ZeroAddress, await treasury.getAddress(), []), I, "ZeroAddress");
    await expectCustomError(f.deploy(await owner.getAddress(), ethers.ZeroAddress, ethers.ZeroAddress, []), I, "ZeroAddress");
  });

  test("only the operator or owner can execute; only the owner governs", async () => {
    const plan = arbPlan(1n, cycleSteps());
    await expectCustomError(ex.connect(attacker).executeMorphoFlashArb(morpho.target, A.target, FLASH, plan), I, "Unauthorized");
    await expectCustomError(ex.connect(operator).setWhitelisted(attacker.getAddress(), true), I, "Unauthorized");
    await expectCustomError(ex.connect(operator).setOperator(attacker.getAddress()), I, "Unauthorized");
    await expectCustomError(ex.connect(operator).setTreasury(attacker.getAddress()), I, "Unauthorized");
    await expectCustomError(ex.connect(operator).rescueToken(A.target, 0), I, "Unauthorized");
    await expectCustomError(ex.connect(operator).rescueNative(0), I, "Unauthorized");
    await expectCustomError(ex.connect(operator).transferOwnership(attacker.getAddress()), I, "Unauthorized");
    await expectCustomError(ex.connect(attacker).pause(), I, "Unauthorized");
  });

  test("operator can pause but not unpause; paused blocks execution; owner unpauses", async () => {
    await (await ex.connect(operator).pause()).wait();
    assert.equal(await ex.paused(), true);
    await expectCustomError(ex.connect(operator).unpause(), I, "Unauthorized");
    await expectCustomError(ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, cycleSteps())), I, "IsPaused");
    await (await ex.connect(owner).unpause()).wait();
    assert.equal(await ex.paused(), false);
  });

  test("two-step ownership: only the pending owner accepts; zero cancels", async () => {
    await (await ex.connect(owner).transferOwnership(await attacker.getAddress())).wait();
    await expectCustomError(ex.connect(operator).acceptOwnership(), I, "Unauthorized");
    await (await ex.connect(owner).transferOwnership(ethers.ZeroAddress)).wait();
    await expectCustomError(ex.connect(attacker).acceptOwnership(), I, "Unauthorized");
    await (await ex.connect(owner).transferOwnership(await lp.getAddress())).wait();
    await (await ex.connect(lp).acceptOwnership()).wait();
    assert.equal(await ex.owner(), await lp.getAddress());
  });

  test("rescues always go to the treasury, including while paused", async () => {
    await (await A.mint(ex.target, 5n * E18)).wait();
    await (await ex.connect(operator).pause()).wait();
    const t0 = await bal(A, treasury);
    await (await ex.connect(owner).rescueToken(A.target, 0)).wait();
    assert.equal((await bal(A, treasury)) - t0, 5n * E18);
    await (await owner.sendTransaction({ to: ex.target, value: 10n ** 15n })).wait();
    const n0 = await provider.getBalance(await treasury.getAddress());
    await (await ex.connect(owner).rescueNative(0)).wait();
    assert.equal((await provider.getBalance(await treasury.getAddress())) - n0, 10n ** 15n);
  });

  test("setOperator(0) disables the hot key; the owner can still execute", async () => {
    await (await ex.connect(owner).setOperator(ethers.ZeroAddress)).wait();
    await expectCustomError(ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, cycleSteps())), I, "Unauthorized");
    await (await ex.connect(owner).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, cycleSteps()))).wait();
  });
});

describe("path A: Morpho flash loan arbitrage", () => {
  test("profitable cycle: profit swept to the treasury, contract left empty, event emitted", async () => {
    const t0 = await bal(A, treasury);
    const rc = await (await ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, cycleSteps()))).wait();
    const profit = (await bal(A, treasury)) - t0;
    assert.ok(profit > 3n * E18, `profit ${profit}`);
    assert.equal(await bal(A, ex.target), 0n);
    assert.equal(await bal(B, ex.target), 0n);
    const ev = rc.logs.map((l) => { try { return I.parseLog(l); } catch { return null; } }).find((x) => x?.name === "AtomicProfitCaptured");
    assert.equal(ev.args.netProfit, profit);
    assert.equal(ev.args.sweptToTreasury, true);
  });

  test("simulation: minProfit = MaxUint256 reverts with the exact profit and changes nothing", async () => {
    const args = await expectCustomError(
      ex.connect(operator).executeMorphoFlashArb.staticCall(morpho.target, A.target, FLASH, arbPlan(MAX, cycleSteps())), I, "InsufficientProfit");
    const t0 = await bal(A, treasury);
    await (await ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, cycleSteps()))).wait();
    assert.equal(args[0], (await bal(A, treasury)) - t0, "simulated profit equals realised profit");
    assert.equal(args[1], MAX);
  });

  test("minProfit above the real profit reverts InsufficientProfit; unprofitable cycle reverts", async () => {
    await expectCustomError(ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(100n * E18, cycleSteps())), I, "InsufficientProfit");
    await (await pool2.setPrice(P_CHEAP)).wait();      // no spread left: the fees make it a loss
    await expectRevert(ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, cycleSteps())));
    assert.equal(await bal(A, ex.target), 0n);
  });

  test("minProfit = 0 is refused", async () => {
    await expectCustomError(ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(0n, cycleSteps())), I, "ZeroMinProfit");
  });

  test("step chain must start and end at the asset and link token to token", async () => {
    const s = cycleSteps();
    await expectCustomError(ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, [])), I, "BadStepChain");
    await expectCustomError(ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, [s[1], s[0]])), I, "BadStepChain");
    await expectCustomError(ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, [s[0]])), I, "BadStepChain");
    const broken = [s[0], { ...s[1], tokenIn: A.target }];
    await expectCustomError(ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, broken)), I, "BadStepChain");
  });

  test("lender and step targets must be whitelisted", async () => {
    const rogue = await deployMock(lp, "MockV3Pool", [A.target, B.target, P_DEAR, 3000, 0]);
    await expectCustomError(ex.connect(operator).executeMorphoFlashArb(rogue.target, A.target, FLASH, arbPlan(1n, cycleSteps())), I, "TargetNotWhitelisted");
    const s = cycleSteps();
    s[0] = poolStep(rogue.target, A.target, B.target, true);
    await expectCustomError(ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, s)), I, "TargetNotWhitelisted");
  });

  test("tampered callback data from the lender is refused (keccak binding)", async () => {
    await (await morpho.setTamper(true)).wait();
    await expectCustomError(ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, cycleSteps())), I, "InvalidCallback");
  });

  test("HyperSwap and PancakeSwap callback names are accepted from the active pool", async () => {
    for (const mode of [2, 3]) {
      const dear = await deployMock(lp, "MockV3Pool", [A.target, B.target, P_DEAR, 3000, mode]);
      await (await A.mint(dear.target, 10n ** 24n)).wait();
      await (await B.mint(dear.target, 10n ** 14n)).wait();
      await (await ex.connect(owner).setWhitelisted(dear.target, true)).wait();
      const s = [poolStep(dear.target, A.target, B.target, true), poolStep(pool1.target, B.target, A.target, false)];
      const t0 = await bal(A, treasury);
      await (await ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, s))).wait();
      assert.ok((await bal(A, treasury)) - t0 > 3n * E18, `callback mode ${mode}`);
    }
    await expectCustomError(ex.connect(attacker).hyperswapV3SwapCallback(1, 0, "0x"), I, "InvalidCallback");
  });

  test("an Algebra pool leg works through algebraSwapCallback", async () => {
    const s = [poolStep(algebraDear.target, A.target, B.target, true, STEP_ALGEBRA), poolStep(pool1.target, B.target, A.target, false)];
    const t0 = await bal(A, treasury);
    await (await ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, s))).wait();
    assert.ok((await bal(A, treasury)) - t0 > 3n * E18);
  });
});

describe("path B: Aave / HyperLend flash loan arbitrage", () => {
  test("profit is net of the 4 bp premium", async () => {
    const tM = await bal(A, treasury);
    const morphoArgs = await expectCustomError(
      ex.connect(operator).executeMorphoFlashArb.staticCall(morpho.target, A.target, FLASH, arbPlan(MAX, cycleSteps())), I, "InsufficientProfit");
    await (await ex.connect(operator).executeAaveFlashArb(aave.target, A.target, FLASH, arbPlan(1n, cycleSteps()))).wait();
    const aaveProfit = (await bal(A, treasury)) - tM;
    assert.equal(morphoArgs[0] - aaveProfit, FLASH * 4n / 10000n, "difference is exactly the premium");
  });

  test("executeOperation with a forged initiator or outside an execution is refused", async () => {
    await expectCustomError(ex.connect(attacker).executeOperation(A.target, FLASH, 0, ex.target, "0x"), I, "InvalidCallback");
    await expectCustomError(ex.connect(attacker).executeOperation(A.target, FLASH, 0, await attacker.getAddress(), "0x"), I, "InvalidCallback");
  });
});

describe("path C: zero-capital Aave liquidation", () => {
  // Debt A, collateral B. The pool pays 1000 A of collateral value plus a 5 % bonus in B.
  const CPD = 42000n;
  function liqPlan(flashKind, flashLender, overrides = {}) {
    return {
      flashKind, flashLender, aavePool: aave.target, collateralAsset: B.target, debtAsset: A.target,
      borrower: ethers.ZeroAddress.replace(/0$/, "1"), debtToCover: FLASH, minProfit: 1n,
      swapBackSteps: [poolStep(pool1.target, B.target, A.target, false)], ...overrides,
    };
  }

  test("Aave-funded: seize, swap back, repay amount + premium, sweep profit", async () => {
    await (await aave.setLiq(CPD, MAX)).wait();
    const t0 = await bal(A, treasury);
    await (await ex.connect(operator).executeAaveLiquidation(liqPlan(FLASH_AAVE, aave.target))).wait();
    const profit = (await bal(A, treasury)) - t0;
    assert.ok(profit > 40n * E18, `profit ${profit}`);
    assert.equal(await bal(B, ex.target), 0n);
    assert.equal(await A.allowance(ex.target, aave.target), 0n, "no approval left behind");
  });

  test("Morpho-funded (0 fee) beats Aave-funded by exactly the premium", async () => {
    await (await aave.setLiq(CPD, MAX)).wait();
    const viaAave = await expectCustomError(ex.connect(operator).executeAaveLiquidation.staticCall(liqPlan(FLASH_AAVE, aave.target, { minProfit: MAX })), I, "InsufficientProfit");
    const viaMorpho = await expectCustomError(ex.connect(operator).executeAaveLiquidation.staticCall(liqPlan(FLASH_MORPHO, morpho.target, { minProfit: MAX })), I, "InsufficientProfit");
    assert.equal(viaMorpho[0] - viaAave[0], FLASH * 4n / 10000n);
  });

  test("close factor: the pool covers less than asked; leftover is repaid, approval reset", async () => {
    await (await aave.setLiq(CPD, FLASH / 2n)).wait();
    const t0 = await bal(A, treasury);
    await (await ex.connect(operator).executeAaveLiquidation(liqPlan(FLASH_MORPHO, morpho.target))).wait();
    assert.ok((await bal(A, treasury)) - t0 > 20n * E18);
    assert.equal(await A.allowance(ex.target, aave.target), 0n);
  });

  test("same-asset liquidation needs no swap; steps are then refused", async () => {
    const same = await deployMock(lp, "MockAavePool");
    await (await A.mint(same.target, 10n ** 24n)).wait();
    await (await same.setLiq(1050000000000000000n, MAX)).wait();          // 5 % bonus paid in A itself
    await (await ex.connect(owner).setWhitelisted(same.target, true)).wait();
    const t0 = await bal(A, treasury);
    await (await ex.connect(operator).executeAaveLiquidation(liqPlan(FLASH_MORPHO, morpho.target, { aavePool: same.target, collateralAsset: A.target, swapBackSteps: [] }))).wait();
    assert.equal((await bal(A, treasury)) - t0, 50n * E18);
    await expectCustomError(ex.connect(operator).executeAaveLiquidation(liqPlan(FLASH_MORPHO, morpho.target, { aavePool: same.target, collateralAsset: A.target })), I, "BadStepChain");
  });

  test("unknown flash kind and nothing seized are refused", async () => {
    await expectCustomError(ex.connect(operator).executeAaveLiquidation(liqPlan(9, morpho.target)), I, "UnknownFlashKind");
    await (await aave.setLiq(0n, MAX)).wait();
    await expectCustomError(ex.connect(operator).executeAaveLiquidation(liqPlan(FLASH_MORPHO, morpho.target)), I, "NothingSeized");
  });
});

describe("path D: V3 exact-output flash swap", () => {
  test("borrow A where it is cheap, sell where dear, repay the pool in B, profit in B", async () => {
    const t0 = await bal(B, treasury);
    const steps = [poolStep(pool2.target, A.target, B.target, true)];
    await (await ex.connect(operator).executeV3FlashArb(pool1.target, false, FLASH, A.target, B.target, arbPlan(1n, steps))).wait();
    const profit = (await bal(B, treasury)) - t0;
    assert.ok(profit > 150000n, `profit ${profit}`);
    assert.equal(await bal(A, ex.target), 0n);
  });

  test("a flash pool that rewrites callback data or asks twice is refused", async () => {
    const steps = [poolStep(pool2.target, A.target, B.target, true)];
    await (await pool1.setAttack(0, false, true, "0x1234")).wait();
    await expectCustomError(ex.connect(operator).executeV3FlashArb(pool1.target, false, FLASH, A.target, B.target, arbPlan(1n, steps)), I, "InvalidCallback");
    await (await pool1.setAttack(0, true, false, "0x")).wait();
    await expectCustomError(ex.connect(operator).executeV3FlashArb(pool1.target, false, FLASH, A.target, B.target, arbPlan(1n, steps)), I, "InvalidCallback");
  });
});

describe("path E: Morpho liquidation with onMorphoLiquidate", () => {
  const mp = () => ({ loanToken: A.target, collateralToken: B.target, oracle: ethers.ZeroAddress, irm: ethers.ZeroAddress, lltv: 0n });

  test("collateral arrives first, is swapped, Morpho pulls the repayment, profit swept", async () => {
    await (await morpho.setLiq(FLASH)).wait();
    const t0 = await bal(A, treasury);
    const steps = [poolStep(pool1.target, B.target, A.target, false)];
    await (await ex.connect(operator).executeMorphoLiquidation(morpho.target, mp(), ethers.ZeroAddress, 42_000_000n, 0n, arbPlan(1n, steps))).wait();
    assert.ok((await bal(A, treasury)) - t0 > 40n * E18);
    assert.equal(await bal(B, ex.target), 0n);
  });

  test("tampered liquidation callback data is refused", async () => {
    await (await morpho.setLiq(FLASH)).wait();
    await (await morpho.setTamper(true)).wait();
    const steps = [poolStep(pool1.target, B.target, A.target, false)];
    await expectCustomError(ex.connect(operator).executeMorphoLiquidation(morpho.target, mp(), ethers.ZeroAddress, 42_000_000n, 0n, arbPlan(1n, steps)), I, "InvalidCallback");
  });
});

describe("adversarial: callbacks, pools and routers", () => {
  test("every callback called directly by an outsider is refused", async () => {
    await expectCustomError(ex.connect(attacker).uniswapV3SwapCallback(1, 0, "0x"), I, "InvalidCallback");
    await expectCustomError(ex.connect(attacker).algebraSwapCallback(0, 1, "0x"), I, "InvalidCallback");
    await expectCustomError(ex.connect(attacker).pancakeV3SwapCallback(5, -5, "0x"), I, "InvalidCallback");
    await expectCustomError(ex.connect(attacker).uniswapV3SwapCallback(0, 0, "0x"), I, "InvalidCallback");
    await expectCustomError(ex.connect(attacker).onMorphoFlashLoan(FLASH, "0x"), I, "InvalidCallback");
    await expectCustomError(ex.connect(attacker).onMorphoLiquidate(FLASH, "0x"), I, "InvalidCallback");
  });

  test("a whitelisted pool asking for more than the step amount is refused (OverPayRequested)", async () => {
    await (await pool2.setAttack(1n, false, false, "0x")).wait();
    await expectCustomError(ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, cycleSteps())), I, "OverPayRequested");
  });

  test("a whitelisted pool calling back twice in one step is refused", async () => {
    await (await pool2.setAttack(0n, true, false, "0x")).wait();
    await expectCustomError(ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, cycleSteps())), I, "InvalidCallback");
  });

  test("a router re-entering a callback or execute mid-flash is refused, and the trade still settles", async () => {
    const reentries = [
      I.encodeFunctionData("onMorphoFlashLoan", [FLASH, "0x"]),
      I.encodeFunctionData("uniswapV3SwapCallback", [1, 0, "0x"]),
      I.encodeFunctionData("executeMorphoFlashArb", [morpho.target, A.target, FLASH, arbPlan(1n, cycleSteps())]),
    ];
    const expected = ["InvalidCallback", "InvalidCallback", "Unauthorized"];
    for (let i = 0; i < reentries.length; i++) {
      await H.network.provider.request({ method: "evm_revert", params: [snap] });
      snap = await H.network.provider.request({ method: "evm_snapshot", params: [] });
      const call = evil.interface.encodeFunctionData("swap", [ex.target, A.target, FLASH, B.target, 40_278_800n, ex.target, reentries[i], ethers.ZeroAddress, 0n]);
      const steps = [routerStep(evil.target, A.target, B.target, call), poolStep(pool1.target, B.target, A.target, false)];
      await (await ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, steps))).wait();
      assert.equal(await evil.lastReentryOk(), false, `re-entry ${i} must fail`);
      assert.equal(I.parseError(await evil.lastReentryRevert()).name, expected[i]);
      assert.equal(await A.allowance(ex.target, evil.target), 0n, "router approval reset to zero");
    }
  });

  test("a router that keeps the funds makes the whole transaction revert (nothing lost)", async () => {
    const steal = evil.interface.encodeFunctionData("swap", [ex.target, A.target, FLASH, B.target, 40_278_800n, await attacker.getAddress(), "0x", ethers.ZeroAddress, 0n]);
    await expectCustomError(ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, [routerStep(evil.target, A.target, B.target, steal), poolStep(pool1.target, B.target, A.target, false)])), I, "SwapStepFailed");
    const dust = evil.interface.encodeFunctionData("swap", [ex.target, A.target, FLASH, B.target, 1n, ex.target, "0x", ethers.ZeroAddress, 0n]);
    await expectRevert(ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, [routerStep(evil.target, A.target, B.target, dust), poolStep(pool1.target, B.target, A.target, false)])));
    assert.equal(await bal(B, attacker), 0n);
  });

  test("I2: a plan that profits in A while idle B is burned reverts BalanceDecreased", async () => {
    await (await B.mint(ex.target, 100_000_000n)).wait();                 // idle B held by the executor
    await (await B.connect(lp).setBurner(evil.target)).wait();
    // Step 1 sells A for B on pool2 (40,278,800 B). Step 2 is a router that takes exactly that B, pays back a
    // generous 1,100 A (so the A leg shows a big profit) and burns 60 M of the executor's idle B on the way.
    const call = evil.interface.encodeFunctionData("swap", [ex.target, B.target, 40_278_800n, A.target, 1100n * E18, ex.target, "0x", B.target, 60_000_000n]);
    const steps = [poolStep(pool2.target, A.target, B.target, true), routerStep(evil.target, B.target, A.target, call)];
    await expectCustomError(ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, steps)), I, "BalanceDecreased");
  });

  test("idle profit-token balance cannot be spent to fake a profit", async () => {
    await (await A.mint(ex.target, 50n * E18)).wait();                    // idle A
    await (await pool2.setPrice(P_CHEAP)).wait();                         // cycle now loses money
    await expectRevert(ex.connect(operator).executeAaveFlashArb(aave.target, A.target, FLASH, arbPlan(1n, cycleSteps())));
    assert.equal(await bal(A, ex.target), 50n * E18, "idle A untouched");
  });
});

describe("review C1/M1 regressions", () => {
  test("a rogue lender naming another token, or another amount, in executeOperation is refused", async () => {
    const C = await deployMock(lp, "MockERC20", ["Idle", "IDL", 6]);
    await (await C.mint(ex.target, 1_000_000_000n)).wait();
    for (const mode of [1, 2]) {
      const rogue = await deployMock(lp, "RogueAavePool", [C.target, mode]);
      await (await A.mint(rogue.target, 10n ** 24n)).wait();
      await (await ex.connect(owner).setWhitelisted(rogue.target, true)).wait();
      await expectCustomError(ex.connect(operator).executeAaveFlashArb(rogue.target, A.target, FLASH, arbPlan(1n, cycleSteps())), I, "InvalidCallback");
      assert.equal(await C.allowance(ex.target, rogue.target), 0n);
    }
    assert.equal(await C.balanceOf(ex.target), 1_000_000_000n, "idle token untouched");
  });

  test("a rogue Morpho asking to approve more than it lent is refused", async () => {
    const rogue = await deployMock(lp, "RogueMorpho");
    await (await A.mint(rogue.target, 10n ** 24n)).wait();
    await (await ex.connect(owner).setWhitelisted(rogue.target, true)).wait();
    await expectCustomError(ex.connect(operator).executeMorphoFlashArb(rogue.target, A.target, FLASH, arbPlan(1n, cycleSteps())), I, "InvalidCallback");
  });

  test("no approval to any lender survives a trade (paths A, B, C)", async () => {
    await (await ex.connect(operator).executeMorphoFlashArb(morpho.target, A.target, FLASH, arbPlan(1n, cycleSteps()))).wait();
    await (await ex.connect(operator).executeAaveFlashArb(aave.target, A.target, FLASH, arbPlan(1n, cycleSteps()))).wait();
    await (await aave.setLiq(42000n, MAX)).wait();
    await (await ex.connect(operator).executeAaveLiquidation({
      flashKind: FLASH_MORPHO, flashLender: morpho.target, aavePool: aave.target, collateralAsset: B.target, debtAsset: A.target,
      borrower: "0x0000000000000000000000000000000000000001", debtToCover: FLASH, minProfit: 1n,
      swapBackSteps: [poolStep(pool1.target, B.target, A.target, false)],
    })).wait();
    for (const spender of [morpho.target, aave.target]) assert.equal(await A.allowance(ex.target, spender), 0n);
  });

  test("flash-swap amounts outside (0, int256 max] are refused", async () => {
    const steps = [poolStep(pool2.target, A.target, B.target, true)];
    await expectCustomError(ex.connect(operator).executeV3FlashArb(pool1.target, false, 0n, A.target, B.target, arbPlan(1n, steps)), I, "BadAmount");
    await expectCustomError(ex.connect(operator).executeV3FlashArb(pool1.target, false, 2n ** 255n, A.target, B.target, arbPlan(1n, steps)), I, "BadAmount");
  });
});

describe("tokens", () => {
  test("USDT-style token (no return value, approve-from-zero) works as the flash asset", async () => {
    const pU1 = await deployMock(lp, "MockV3Pool", [U.target, B.target, 1_000_000_000_000_000_000n, 3000, 0]);
    const pU2 = await deployMock(lp, "MockV3Pool", [U.target, B.target, 1_020_000_000_000_000_000n, 3000, 0]);
    for (const p of [pU1, pU2]) {
      await (await U.mint(p.target, 10n ** 15n)).wait();
      await (await B.mint(p.target, 10n ** 15n)).wait();
    }
    await (await U.mint(morpho.target, 10n ** 15n)).wait();
    await (await ex.connect(owner).setWhitelistedBatch([pU1.target, pU2.target], true)).wait();
    const steps = [poolStep(pU2.target, U.target, B.target, true), poolStep(pU1.target, B.target, U.target, false)];
    const t0 = await U.balanceOf(await treasury.getAddress());
    await (await ex.connect(operator).executeMorphoFlashArb(morpho.target, U.target, 1_000_000_000n, arbPlan(1n, steps))).wait();
    assert.ok((await U.balanceOf(await treasury.getAddress())) - t0 > 0n);
  });
});
