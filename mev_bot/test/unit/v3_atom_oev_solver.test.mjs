// Wave 58 PR-B3: ApexRedStoneAtomAdapter (Option A, REDSTONE_OEV_COMPETITOR_SPEC section 4.5) + atom_oev_solver.mjs.
// The adapter runs on an in-process EVM (hardhat EDR) in front of a SECOND deployment of the unchanged sealed
// ApexAtomicFlashExecutor bytecode (operator = treasury = adapter). Run: cd mev_bot && npm test
import { describe, test, before, beforeEach } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { ethers } from "ethers";
import { compileSources } from "../../compile_contract.mjs";
import { hre, executorArtifact, deploy, deployMock, expectCustomError, poolStep, FLASH_MORPHO, MAX } from "../helpers.mjs";
import {
  loadAtomConfig, validateArmedRpcUrl, evalAtomBid, bidGate, parseOpportunity, bidDigest, createAtomSolver, httpsBidSubmitter,
  subscribeAuctionFeed, ATOM_LIQ_TUPLE, adapterDigest, haltPresent, executorProfitToken, GLOBAL_HALT_FILE, MEV_HALT_FILE, SEL_MORPHO_LIQ, SEL_AAVE_LIQ,
} from "../../v3/atom_oev_solver.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const KIT = path.resolve(__dirname, "..", "..");
const ADAPTER_SRC = fs.readFileSync(path.join(KIT, "..", "contracts", "ApexRedStoneAtomAdapter.sol"), "utf-8");
const MOCK_SRC = fs.readFileSync(path.join(__dirname, "..", "contracts", "ApexRedStoneAtomMock.sol"), "utf-8");
const E18 = 10n ** 18n;
const FLASH = 1000n * E18;
const SEIZED = 42_000_000n;        // raw B (8 decimals)
const P_GOOD = 40000n;             // after the Atom price push: the seized B swaps to ~1046.85 A for 1000 A repaid
const P_BAD = 44000n;              // stale price: the same B is worth ~951.7 A, so the liquidation cannot repay
const BID = 2n * E18;
const PER_TX_CAP = 5n * E18;
const DAILY_CAP = 10n * E18;
const ABI = ethers.AbiCoder.defaultAbiCoder();

const FLOOR_A = 5n * E18;           // owner floor: >= 5 A of minNetProfit per 1 HYPE of bid
const FIX_TOKEN = "0x00000000000000000000000000000000000000aa";
const SECP_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141n;
let H, provider, owner, operator, treasury, attacker, lp, chainId;
let A, B, morpho, aave, pool1, ex2, adapter, relay, relay2, adapterArt, AI, EI, snap;
let bidSeq = 0;

const nextBidId = () => ethers.id(`atom-bid-${++bidSeq}`);
const mp = () => ({ loanToken: A.target, collateralToken: B.target, oracle: ethers.ZeroAddress, irm: ethers.ZeroAddress, lltv: 0n });
const swapBack = () => [poolStep(pool1.target, B.target, A.target, false)];
const morphoCall = (minProfit = 1n) =>
  EI.encodeFunctionData("executeMorphoLiquidation", [morpho.target, mp(), ethers.ZeroAddress, SEIZED, 0n, { minProfit, steps: swapBack() }]);
const hyperLendCall = (minProfit = 1n) => EI.encodeFunctionData("executeAaveLiquidation", [{
  flashKind: FLASH_MORPHO, flashLender: morpho.target, aavePool: aave.target, collateralAsset: B.target, debtAsset: A.target,
  borrower: "0x0000000000000000000000000000000000000001", debtToCover: FLASH, minProfit, swapBackSteps: swapBack(),
}]);
const pricePush = (p = P_GOOD) => pool1.interface.encodeFunctionData("setPrice", [p]);
const payAndPush = (p = P_GOOD) => relay.interface.encodeFunctionData("updatePriceAndPayBid", [pool1.target, pricePush(p)]);

function params(o = {}) {
  return {
    atomRelay: relay.target, atomUpdateCalldata: payAndPush(), bidWei: BID, executorCalldata: morphoCall(), profitToken: A.target,
    minNetProfit: 40n * E18, deadlineBlock: 10n ** 12n, bidId: nextBidId(), ...o,
  };
}

const addr = (s) => s.getAddress();
const nat = (who) => provider.getBalance(typeof who === "string" ? who : who.target);
const run = async (p, signer = operator) => (await adapter.connect(signer).executeAtomLiquidation(p)).wait();
const encodeOp = (p, sig) => ABI.encode([ATOM_LIQ_TUPLE, "bytes"], [p, sig]);
const signOp = async (p, { signer = operator, chain = chainId, at = adapter.target } = {}) =>
  signer.signMessage(ethers.getBytes(adapterDigest(p, { chainId: chain, adapter: at })));
const signedOp = async (p, o) => encodeOp(p, await signOp(p, o));
const payBidParams = (o = {}) => params({ atomUpdateCalldata: relay.interface.encodeFunctionData("payBid", [o.bidWei ?? BID]), ...o });

/** Opcodes of a bytecode, skipping PUSH data and the trailing CBOR metadata. */
function opcodes(hex) {
  const code = ethers.getBytes(hex);
  const end = code.length - ((code[code.length - 2] << 8) | code[code.length - 1]) - 2;
  const ops = new Set();
  for (let i = 0; i < end; i++) {
    ops.add(code[i]);
    if (code[i] >= 0x60 && code[i] <= 0x7f) i += code[i] - 0x5f;
  }
  return ops;
}

before(async () => {
  H = hre();
  provider = new ethers.BrowserProvider(H.network.provider, undefined, { cacheTimeout: -1 });
  [owner, operator, treasury, attacker, lp] = await Promise.all([0, 1, 2, 3, 4].map((i) => provider.getSigner(i)));
  chainId = (await provider.getNetwork()).chainId;
  adapterArt = compileSources({ "ApexRedStoneAtomAdapter.sol": ADAPTER_SRC }).contracts["ApexRedStoneAtomAdapter.sol"].ApexRedStoneAtomAdapter;
  const relayArt = compileSources({ "ApexRedStoneAtomMock.sol": MOCK_SRC }).contracts["ApexRedStoneAtomMock.sol"].MockAtomRelay;

  A = await deployMock(lp, "MockERC20", ["Wrapped HYPE-quoted loan (test)", "LOAN", 18]);
  B = await deployMock(lp, "MockERC20", ["Collateral (test)", "COL", 8]);
  morpho = await deployMock(lp, "MockMorpho");
  aave = await deployMock(lp, "MockAavePool");
  pool1 = await deployMock(lp, "MockV3Pool", [A.target, B.target, P_BAD, 3000, 0]);
  for (const c of [morpho, aave, pool1]) {
    await (await A.mint(c.target, 10n ** 24n)).wait();
    await (await B.mint(c.target, 10n ** 14n)).wait();
  }
  await (await morpho.setLiq(FLASH)).wait();
  await (await aave.setLiq(42000n, MAX)).wait();

  adapter = await deploy(owner, adapterArt, [await addr(owner), await addr(operator), await addr(treasury), PER_TX_CAP, DAILY_CAP]);
  AI = adapter.interface;
  // the SECOND executor: exact sealed bytecode, operator = treasury = adapter
  ex2 = await deploy(owner, executorArtifact(), [await addr(owner), adapter.target, adapter.target, [morpho.target, aave.target, pool1.target]]);
  EI = ex2.interface;
  relay = await deploy(lp, relayArt);
  relay2 = await deploy(lp, relayArt);
  await (await adapter.configure(await addr(operator), await addr(treasury), ex2.target, PER_TX_CAP, DAILY_CAP)).wait();
  await (await adapter.setAllowedRelay(relay.target, true)).wait();
  await (await adapter.setProfitTokenFloor(A.target, FLOOR_A)).wait();
  await (await adapter.fundBidFloat({ value: DAILY_CAP })).wait();
  snap = await H.network.provider.request({ method: "evm_snapshot", params: [] });
});

beforeEach(async () => {
  await H.network.provider.request({ method: "evm_revert", params: [snap] });
  snap = await H.network.provider.request({ method: "evm_snapshot", params: [] });
});

describe("adapter bytecode: pinned solc, paris target, sealed executor untouched", () => {
  test("no PUSH0 / MCOPY / TLOAD / TSTORE opcodes in creation or runtime code", () => {
    for (const hex of [adapterArt.bytecode, adapterArt.deployedBytecode]) {
      const ops = opcodes(hex);
      for (const [name, op] of [["PUSH0", 0x5f], ["MCOPY", 0x5e], ["TLOAD", 0x5c], ["TSTORE", 0x5d]]) assert.equal(ops.has(op), false, name);
    }
  });

  test("allowed selectors equal the sealed executor's liquidation entry points", async () => {
    assert.equal(await adapter.SEL_MORPHO_LIQ(), EI.getFunction("executeMorphoLiquidation").selector);
    assert.equal(await adapter.SEL_AAVE_LIQ(), EI.getFunction("executeAaveLiquidation").selector);
  });

  test("the second executor runs the exact sealed runtime bytecode", async () => {
    assert.equal(await provider.getCode(ex2.target), executorArtifact().deployedBytecode);
    assert.equal(await ex2.operator(), adapter.target);
    assert.equal(await ex2.treasury(), adapter.target);
  });
});

describe("(a) profitable Atom price push + liquidation + bid + treasury sweep", () => {
  test("Morpho Path E (operator path): price pushed, bid paid, net profit swept to treasury, nothing left behind", async () => {
    const t0 = await A.balanceOf(await addr(treasury));
    const p = params();
    const rc = await run(p);
    const profit = (await A.balanceOf(await addr(treasury))) - t0;
    assert.equal(profit, 46_850_000_000_000_000_000n, "exact profit-token delta at the pushed price");
    assert.equal(await pool1.priceX18(), P_GOOD, "price update applied");
    assert.equal(await relay.bidsCollected(), BID);
    assert.equal(await nat(adapter), DAILY_CAP - BID);
    for (const who of [adapter.target, ex2.target]) assert.equal(await A.balanceOf(who), 0n);
    assert.equal(await B.balanceOf(ex2.target), 0n);
    assert.equal(await A.allowance(ex2.target, morpho.target), 0n);
    assert.equal(await A.allowance(adapter.target, ex2.target), 0n);
    assert.equal(await adapter.usedBidId(p.bidId), true);
    assert.equal(await adapter.spentToday(), BID);
    const ev = rc.logs.map((l) => { try { return AI.parseLog(l); } catch { return null; } }).find((x) => x?.name === "AtomLiquidation");
    assert.equal(ev.args.profit, profit);
    assert.equal(ev.args.callback, false);
  });

  test("HyperLend Path C (Aave-style, Morpho-flash funded) runs through the same adapter", async () => {
    const t0 = await A.balanceOf(await addr(treasury));
    await run(params({ executorCalldata: hyperLendCall() }));
    assert.equal((await A.balanceOf(await addr(treasury))) - t0, 46_850_000_000_000_000_000n);
    assert.equal(await A.allowance(ex2.target, aave.target), 0n);
    assert.equal(await relay.bidsCollected(), BID);
  });

  test("callback path: the Atom executor pushes the price, calls onAtomOperation, receives payBid", async () => {
    const p = params({ atomUpdateCalldata: relay.interface.encodeFunctionData("payBid", [BID]) });
    const data = await signedOp(p);
    const t0 = await A.balanceOf(await addr(treasury));
    await (await relay.connect(lp).execute(adapter.target, data, pool1.target, pricePush(), BID)).wait();
    assert.equal((await A.balanceOf(await addr(treasury))) - t0, 46_850_000_000_000_000_000n);
    assert.equal(await relay.bidsCollected(), BID);
    assert.equal(await nat(adapter), DAILY_CAP - BID);
  });

  test("a relay refund of part of the bid is swept to the treasury, not kept as float", async () => {
    await (await relay.setRefund(E18 / 2n)).wait();
    const n0 = await nat(await addr(treasury));
    await run(params());
    assert.equal(await nat(adapter), DAILY_CAP - BID);
    assert.equal((await nat(await addr(treasury))) - n0, E18 / 2n);
  });
});

describe("(b) atomic revert: bid never paid without the profit", () => {
  async function assertNothingMoved(p) {
    assert.equal(await relay.bidsCollected(), 0n, "bid not paid");
    assert.equal(await nat(adapter), DAILY_CAP, "zero float loss");
    assert.equal(await pool1.priceX18(), P_BAD, "price push rolled back");
    assert.equal(await adapter.usedBidId(p.bidId), false);
    assert.equal(await adapter.spentToday(), 0n);
    assert.equal(await A.balanceOf(adapter.target), 0n);
  }

  test("profit below minNetProfit reverts the whole bundle", async () => {
    const p = params({ minNetProfit: 47n * E18 });
    const args = await expectCustomError(adapter.connect(operator).executeAtomLiquidation(p), AI, "InsufficientNetProfit");
    assert.equal(args[0], 46_850_000_000_000_000_000n);
    await assertNothingMoved(p);
  });

  test("stale price (no Atom update) cannot repay: the executor reverts and the bid stays unpaid", async () => {
    const p = params({ atomUpdateCalldata: relay.interface.encodeFunctionData("updatePriceAndPayBid", [ethers.ZeroAddress, "0x"]) });
    await assert.rejects(adapter.connect(operator).executeAtomLiquidation(p));
    await assertNothingMoved(p);
  });

  test("callback path: profit short of minNetProfit reverts the Atom transaction, payBid never sent", async () => {
    const p = params({ atomUpdateCalldata: relay.interface.encodeFunctionData("payBid", [BID]), minNetProfit: 47n * E18 });
    const data = await signedOp(p);
    await expectCustomError(relay.connect(lp).execute(adapter.target, data, pool1.target, pricePush(), BID), AI, "InsufficientNetProfit");
    await assertNothingMoved(p);
  });

  test("minNetProfit = 0 and executor minProfit = 0 are both refused on chain", async () => {
    await expectCustomError(adapter.connect(operator).executeAtomLiquidation(params({ minNetProfit: 0n })), AI, "ZeroMinProfit");
    await expectCustomError(adapter.connect(operator).executeAtomLiquidation(params({ executorCalldata: morphoCall(0n) })), EI, "ZeroMinProfit");
  });
});

describe("(c) authorization, allowlist, caps, pause", () => {
  test("only the operator may execute; only allowlisted relays may call back", async () => {
    for (const s of [attacker, owner, treasury]) await expectCustomError(adapter.connect(s).executeAtomLiquidation(params()), AI, "Unauthorized");
    const data = await signedOp(params());
    await expectCustomError(adapter.connect(attacker).onAtomOperation(data), AI, "Unauthorized");
    await expectCustomError(relay2.connect(lp).execute(adapter.target, data, ethers.ZeroAddress, "0x", BID), AI, "Unauthorized");
    await expectCustomError(ex2.connect(attacker).executeMorphoLiquidation(morpho.target, mp(), ethers.ZeroAddress, SEIZED, 0n, { minProfit: 1n, steps: swapBack() }), EI, "Unauthorized");
  });

  test("non-allowlisted relay, EOA relay, other executor selectors, expired and reused bids are refused", async () => {
    await expectCustomError(adapter.connect(operator).executeAtomLiquidation(params({ atomRelay: relay2.target })), AI, "RelayNotAllowed");
    await expectCustomError(adapter.setAllowedRelay(await addr(attacker), true), AI, "NotContract");
    await expectCustomError(adapter.connect(attacker).setAllowedRelay(relay2.target, true), AI, "Unauthorized");
    const rescue = EI.encodeFunctionData("rescueToken", [A.target, 1n]);
    await expectCustomError(adapter.connect(operator).executeAtomLiquidation(params({ executorCalldata: rescue })), AI, "SelectorNotAllowed");
    await expectCustomError(adapter.connect(operator).executeAtomLiquidation(params({ executorCalldata: "0x01" })), AI, "SelectorNotAllowed");
    await expectCustomError(adapter.connect(operator).executeAtomLiquidation(params({ deadlineBlock: 1n })), AI, "Expired");
    const p = params();
    await run(p);
    await (await pool1.setPrice(P_BAD)).wait();
    await expectCustomError(adapter.connect(operator).executeAtomLiquidation({ ...p }), AI, "BidIdUsed");
  });

  test("per-tx and daily bid caps bind; the daily counter rolls over at the UTC day; float is capped", async () => {
    await expectCustomError(adapter.connect(operator).executeAtomLiquidation(params({ bidWei: PER_TX_CAP + 1n })), AI, "BidOverCap");
    await run(params({ bidWei: PER_TX_CAP }));
    await (await pool1.setPrice(P_BAD)).wait();
    await run(params({ bidWei: PER_TX_CAP }));
    await (await pool1.setPrice(P_BAD)).wait();
    await expectCustomError(adapter.connect(operator).executeAtomLiquidation(params({ bidWei: 1n })), AI, "BidOverCap");
    await expectCustomError(adapter.fundBidFloat({ value: DAILY_CAP + 1n }), AI, "FloatOverCap");
    await (await adapter.fundBidFloat({ value: DAILY_CAP })).wait();
    await H.network.provider.request({ method: "evm_increaseTime", params: [86_400] });
    await run(params({ bidWei: 1n }));
    assert.equal(await adapter.spentToday(), 1n);
    await expectCustomError(adapter.connect(attacker).fundBidFloat({ value: 1n }), AI, "Unauthorized");
  });

  test("a bid larger than the float is refused before any call", async () => {
    await (await adapter.emergencyWithdraw(ethers.ZeroAddress, DAILY_CAP - 1n)).wait();
    await expectCustomError(adapter.connect(operator).executeAtomLiquidation(params()), AI, "FloatTooSmall");
  });

  test("pause blocks both paths; operator may pause but not unpause; emergencyWithdraw still works and goes to treasury", async () => {
    await (await adapter.connect(operator).setPaused(true)).wait();
    await expectCustomError(adapter.connect(operator).executeAtomLiquidation(params()), AI, "IsPaused");
    const data = await signedOp(payBidParams());
    await expectCustomError(relay.connect(lp).execute(adapter.target, data, ethers.ZeroAddress, "0x", BID), AI, "IsPaused");
    await expectCustomError(adapter.connect(operator).setPaused(false), AI, "Unauthorized");
    await expectCustomError(adapter.connect(attacker).setPaused(true), AI, "Unauthorized");
    await (await A.mint(adapter.target, 5n)).wait();
    const n0 = await nat(await addr(treasury));
    await (await adapter.emergencyWithdraw(ethers.ZeroAddress, DAILY_CAP)).wait();
    await (await adapter.emergencyWithdraw(A.target, 5n)).wait();
    assert.equal((await nat(await addr(treasury))) - n0, DAILY_CAP);
    assert.equal(await A.balanceOf(await addr(treasury)), 5n);
    await expectCustomError(adapter.connect(operator).emergencyWithdraw(A.target, 0n), AI, "Unauthorized");
    await (await adapter.setPaused(false)).wait();
    assert.equal(await adapter.paused(), false);
  });

  test("re-entry from the relay is blocked; stray native transfers are refused; ownership is two-step", async () => {
    const inner = AI.encodeFunctionData("executeAtomLiquidation", [params()]);
    await (await relay.setReenter(adapter.target, inner)).wait();
    await run(params());
    assert.equal(await relay.reentryAttempted(), true);
    assert.equal(await relay.reentrySucceeded(), false);
    assert.equal(AI.parseError(await relay.reentryRevertData()).name, "Reentrancy");
    await assert.rejects(attacker.sendTransaction({ to: adapter.target, value: 1n }));
    await (await adapter.transferOwnership(await addr(attacker))).wait();
    assert.equal(await adapter.owner(), await addr(owner));
    await expectCustomError(adapter.connect(lp).acceptOwnership(), AI, "Unauthorized");
    await (await adapter.connect(attacker).acceptOwnership()).wait();
    assert.equal(await adapter.owner(), await addr(attacker));
  });

  test("roles: zero treasury and non-contract executor are refused", async () => {
    await expectCustomError(adapter.configure(await addr(operator), ethers.ZeroAddress, ex2.target, 1n, 1n), AI, "ZeroAddress");
    await expectCustomError(adapter.configure(await addr(operator), await addr(treasury), await addr(attacker), 1n, 1n), AI, "NotContract");
    await expectCustomError(adapter.connect(operator).configure(await addr(operator), await addr(operator), ex2.target, 1n, 1n), AI, "Unauthorized");
    await expectCustomError(deploy(owner, adapterArt, [ethers.ZeroAddress, await addr(operator), await addr(treasury), 1n, 1n]), AI, "ZeroAddress");
  });
});

// ------------------------------------------------------------------------------------------------- off-chain solver
const ARMED_ENV = {
  APEX_ATOM_OEV_LIVE_ARMED: "1", APEX_MEV_V3_LIVE_ARMED: "1", APEX_HYPEREVM_RPC_URL: "https://rpc.example.invalid/evm",
  APEX_ATOM_AUCTION_WS_URL: "wss://atom.example.invalid/ws", APEX_ATOM_BID_URL: "https://atom.example.invalid/bid",
  APEX_ATOM_ADAPTER_ADDRESS: "0x00000000000000000000000000000000000a7011",
  APEX_ATOM_PER_TX_BID_CAP_WEI: String(PER_TX_CAP), APEX_ATOM_DAILY_BID_CAP_WEI: String(DAILY_CAP),
};
const tmpDir = () => fs.mkdtempSync(path.join(os.tmpdir(), "apex-atom-"));
const opp = (o = {}) => ({ auctionId: "a-1", bidId: ethers.id(`opp-${++bidSeq}`), grossBonusWei: String(3n * E18), deadlineBlock: "999999999", atomRelay: "0x00000000000000000000000000000000000bee11", publishedAtMs: 1_000_000, ...o });

const fixCall = (loanToken = FIX_TOKEN) =>
  EI.encodeFunctionData("executeMorphoLiquidation", [morpho.target, { ...mp(), loanToken }, ethers.ZeroAddress, SEIZED, 0n, { minProfit: 1n, steps: [] }]);
const fixPlan = (o = {}) => ({ executorCalldata: fixCall(), profitToken: FIX_TOKEN, tokenRawPerHype: 40n * E18, costWei: 0n, ...o });

function solverFixture(envOver = {}, opts = {}) {
  const cfg = loadAtomConfig({ ...ARMED_ENV, ...envOver });
  const dir = opts.dir ?? tmpDir();
  const submitted = [];
  const wallet = opts.wallet ?? ethers.Wallet.createRandom();
  let t = 1_000_100;
  const fx = { cfg, dir, submitted, wallet, setNow: (v) => { t = v; } };
  fx.s = createAtomSolver({
    cfg, wallet, stateDir: dir, now: () => t, haltFiles: opts.haltFiles ?? [path.join(dir, "GLOBAL_HALT"), path.join(dir, "HALT")], chainId: opts.chainId,
    planner: opts.planner ?? (async () => fixPlan()),
    submitBid: async (pl) => { submitted.push(pl); },
    readBalances: opts.readBalances ?? (async () => ({ operatorWei: E18, bondWei: E18 })),
  });
  return fx;
}

describe("(d) solver: bid curve, arming, halts, floors, idempotency, status", () => {
  test("bid share stays within the 78-86% band for 2-12 solvers and any value; exact BigInt; net >= minNet", () => {
    const cfg = loadAtomConfig({ APEX_ATOM_PER_TX_BID_CAP_WEI: String(10n ** 30n), APEX_ATOM_DAILY_BID_CAP_WEI: String(10n ** 30n) });
    let x = 0x9e3779b97f4a7c15n;
    for (let n = 2n; n <= 12n; n++) {
      for (let i = 0; i < 40; i++) {
        x = (x * 6364136223846793005n + 1442695040888963407n) % (1n << 64n);
        const value = E18 + (x % (10n ** 22n));
        const r = evalAtomBid({ tokenRawPerHype: E18, grossBonusWei: value }, { ...cfg, solvers: n });
        assert.equal(r.bid, true);
        assert.ok(r.bidWei >= (value * 7800n) / 10000n && r.bidWei <= (value * 8600n) / 10000n, `n=${n} share ${r.shareBps}`);
        assert.equal(r.netWei + r.bidWei, value);
        assert.ok(r.netWei >= cfg.minNetWei && r.lostRevertBurnWei === 0n);
      }
    }
    const r6 = evalAtomBid({ tokenRawPerHype: E18, grossBonusWei: 12n * E18 }, { ...cfg, solvers: 6n });
    assert.equal(r6.bidWei, (12n * E18 * 8333n) / 10000n, "Bayes-Nash (N-1)/N = 83.33% for N=6");
    assert.equal(evalAtomBid({ tokenRawPerHype: E18, grossBonusWei: 12n * E18 }, { ...cfg, solvers: 20n }).shareBps, 8600n, "ceiling");
    assert.equal(evalAtomBid({ tokenRawPerHype: E18, grossBonusWei: 12n * E18 }, { ...cfg, solvers: 3n }).shareBps, 7800n, "floor");
  });

  test("caps, minNet and costs: below-floor bids are dropped, never shaded under the band", () => {
    const cfg = loadAtomConfig({ APEX_ATOM_PER_TX_BID_CAP_WEI: String(E18), APEX_ATOM_DAILY_BID_CAP_WEI: String(3n * E18) });
    assert.equal(evalAtomBid({ tokenRawPerHype: E18, grossBonusWei: E18 }, cfg).bid, true);
    assert.equal(evalAtomBid({ tokenRawPerHype: E18, grossBonusWei: 10n * E18 }, cfg).reason, "CAP_BELOW_FLOOR");
    assert.equal(evalAtomBid({ tokenRawPerHype: E18, grossBonusWei: E18, spentTodayWei: 3n * E18 }, cfg).reason, "CAP_BELOW_FLOOR");
    assert.equal(evalAtomBid({ tokenRawPerHype: E18, grossBonusWei: E18, costWei: E18 }, cfg).reason, "NO_VALUE");
    assert.equal(evalAtomBid({ tokenRawPerHype: E18, grossBonusWei: 2n * 10n ** 16n }, cfg).reason, "NET_BELOW_FLOOR", "value too thin to leave minNet at 78%");
    assert.equal(evalAtomBid({ tokenRawPerHype: E18, grossBonusWei: E18 }, loadAtomConfig({})).reason, "CAP_BELOW_FLOOR", "default caps are 0: owner decision");
    const r = evalAtomBid({ tokenRawPerHype: E18, grossBonusWei: E18, tokenRawPerHype: 40n * E18 }, cfg);
    assert.equal(r.minNetProfit, ((r.bidWei + cfg.minNetWei) * 40n * E18 + E18 - 1n) / E18);
    assert.throws(() => loadAtomConfig({ APEX_ATOM_MIN_NET_WEI: "0" }), /must be > 0/);
    assert.throws(() => loadAtomConfig({ APEX_ATOM_BID_SHARE_FLOOR_BPS: "9000" }), /band/);
    assert.throws(() => loadAtomConfig({ APEX_ATOM_PER_TX_BID_CAP_WEI: "-1" }), /non-negative integer/);
  });

  test("disarmed by default: both flags required, armed endpoints must be https/wss", async () => {
    assert.equal(loadAtomConfig({}).armed, false);
    assert.equal(loadAtomConfig({ ...ARMED_ENV, APEX_MEV_V3_LIVE_ARMED: "0" }).armed, false);
    assert.equal(loadAtomConfig({ ...ARMED_ENV, APEX_ATOM_OEV_LIVE_ARMED: "true" }).armed, false, "only the exact string 1 arms");
    assert.throws(() => loadAtomConfig({ ...ARMED_ENV, APEX_HYPEREVM_RPC_URL: "http://rpc.example.com" }), /PLAINTEXT_NON_LOOPBACK/);
    assert.throws(() => loadAtomConfig({ ...ARMED_ENV, APEX_ATOM_AUCTION_WS_URL: "https://atom.example.com" }), /SCHEME_NOT_ALLOWED/);
    assert.throws(() => validateArmedRpcUrl("https://user:secret@rpc.example.com"), (e) => /USERINFO/.test(e.message) && !/secret/.test(e.message));
    assert.throws(() => loadAtomConfig({ ...ARMED_ENV, APEX_ATOM_ADAPTER_ADDRESS: "nope" }), /ADAPTER/);
    const { s, submitted } = solverFixture({ APEX_ATOM_OEV_LIVE_ARMED: "0" });
    await s.refreshBalances();
    assert.equal((await s.onOpportunity(opp(), 1_000_100)).reason, "DISARMED");
    assert.equal(submitted.length, 0);
  });

  test("GLOBAL_HALT and local HALT refuse; stale balances, bond floor and gas floor refuse (fail closed)", async () => {
    const f = solverFixture();
    await f.s.refreshBalances();
    fs.writeFileSync(path.join(f.dir, "GLOBAL_HALT"), "stop");
    assert.match((await f.s.onOpportunity(opp(), 1_000_100)).reason, /^HALT_FILE_PRESENT/);
    fs.rmSync(path.join(f.dir, "GLOBAL_HALT"));
    fs.writeFileSync(path.join(f.dir, "HALT"), "stop");
    assert.match((await f.s.onOpportunity(opp(), 1_000_100)).reason, /^HALT_FILE_PRESENT/);
    assert.equal(f.submitted.length, 0);
    const cfg = f.cfg;
    const fresh = { gasObservedAtMs: 1_000, operatorBalanceWei: E18, bondBalanceWei: E18 };
    const gate = (st, now = 1_000) => bidGate(cfg, { ...fresh, ...st }, { now, haltFiles: [] }).reason;
    assert.equal(gate({}), "OK");
    assert.equal(gate({}, 1_000 + cfg.maxBalanceAgeMs + 1), "BALANCES_STALE");
    assert.equal(gate({ bondBalanceWei: cfg.minBondWei - 1n }), "BOND_BELOW_FLOOR");
    assert.equal(gate({ bondBalanceWei: null }), "BOND_BELOW_FLOOR");
    assert.equal(gate({ operatorBalanceWei: cfg.minGasWei - 1n }), "GAS_BELOW_FLOOR");
    const broken = solverFixture({}, { readBalances: async () => { throw new Error("rpc down"); } });
    await broken.s.refreshBalances();
    assert.equal((await broken.s.onOpportunity(opp(), 1_000_100)).reason, "BALANCES_STALE");
  });

  test("status file carries exact balances, gas asset and observation time for the supervisor watchdog", async () => {
    const f = solverFixture({}, { readBalances: async () => ({ operatorWei: 123456789012345678901n, bondWei: 10n ** 17n }) });
    await f.s.refreshBalances();
    const doc = JSON.parse(fs.readFileSync(f.s.statusFile, "utf-8"));
    assert.equal(doc.operatorBalanceWei, "123456789012345678901");
    assert.equal(doc.gas_balance_base_units, "123456789012345678901", "fleet_supervisor GAS_BALANCE_KEYS contract");
    assert.equal(doc.bondBalanceWei, "100000000000000000");
    assert.equal(doc.gasAsset, "HYPE");
    assert.equal(doc.gasObservedAtMs, 1_000_100);
    assert.equal(doc.mode, "LIVE_ARMED_ATOM_OEV");
  });

  test("signed bid: journaled before submit, signature recovers to the solver key, bidId never resent (even after restart)", async () => {
    const f = solverFixture();
    await f.s.refreshBalances();
    const o = opp();
    const r = await f.s.onOpportunity(o, 1_000_100);
    assert.equal(r.submitted, true);
    assert.equal(f.submitted.length, 1);
    const sent = f.submitted[0];
    assert.equal(sent.operationCallback, f.cfg.adapter);
    const digest = bidDigest({ auctionId: o.auctionId, bidId: o.bidId, bidWei: BigInt(sent.bidAmount), adapter: f.cfg.adapter, operationData: sent.operationData });
    assert.equal(ethers.verifyMessage(ethers.getBytes(digest), sent.signature), f.wallet.address);
    const [decoded, opSig] = ABI.decode([ATOM_LIQ_TUPLE, "bytes"], sent.operationData);
    assert.equal(ethers.verifyMessage(ethers.getBytes(adapterDigest(decoded, { adapter: f.cfg.adapter })), opSig), f.wallet.address, "operator sig over atomDigest");
    assert.equal(decoded.bidWei, BigInt(sent.bidAmount));
    assert.ok(decoded.minNetProfit > 0n);
    assert.equal((await f.s.onOpportunity(o, 1_000_100)).reason, "DUPLICATE_BID_ID");
    const again = solverFixture({}, { dir: f.dir });
    await again.s.refreshBalances();
    assert.equal((await again.s.onOpportunity(o, 1_000_100)).reason, "DUPLICATE_BID_ID");
    assert.equal(BigInt(again.s.journal().spentWei), BigInt(sent.bidAmount), "spend persisted across restart");
    assert.equal(again.submitted.length, 0);
    const o2 = opp();
    const both = await Promise.all([again.s.onOpportunity(o2, 1_000_100), again.s.onOpportunity(o2, 1_000_100)]);
    assert.deepEqual(both.map((x) => x.reason), ["SUBMITTED", "DUPLICATE_BID_ID"], "concurrent frames are serialized");
    assert.equal(again.submitted.length, 1);
  });

  test("stale or future quotes, malformed frames, planner failure and submit failure fail closed", async () => {
    const f = solverFixture();
    await f.s.refreshBalances();
    assert.equal((await f.s.onOpportunity(opp({ publishedAtMs: 1_000_100 - 401 }), 1_000_100)).reason, "STALE_QUOTE");
    assert.equal((await f.s.onOpportunity(opp({ publishedAtMs: 1_000_100 + 5_000 }), 1_000_100)).reason, "STALE_QUOTE");
    assert.equal((await f.s.onOpportunity("{not json", 1_000_100)).reason, "MALFORMED");
    assert.equal((await f.s.onOpportunity(opp({ bidId: "0x12" }), 1_000_100)).reason, "MALFORMED");
    assert.throws(() => parseOpportunity({ ...opp(), grossBonusWei: "-5" }));
    const bad = solverFixture({}, { planner: async () => { throw new Error("no route"); } });
    await bad.s.refreshBalances();
    assert.equal((await bad.s.onOpportunity(opp(), 1_000_100)).reason, "NO_PLAN");
    const failing = createAtomSolver({
      cfg: f.cfg, wallet: f.wallet, stateDir: tmpDir(), now: () => 1_000_100, haltFiles: [],
      planner: async () => fixPlan(),
      submitBid: async () => { throw new Error("503"); }, readBalances: async () => ({ operatorWei: E18, bondWei: E18 }),
    });
    await failing.refreshBalances();
    const o = opp();
    assert.equal((await failing.onOpportunity(o, 1_000_100)).reason, "SUBMIT_FAILED_JOURNALED");
    assert.equal((await failing.onOpportunity(o, 1_000_100)).reason, "DUPLICATE_BID_ID");
  });

  test("end to end: solver-built operationData settles through the adapter callback path on the EVM", async () => {
    let planned;
    const wallet = ethers.Wallet.createRandom();
    await (await adapter.configure(wallet.address, await addr(treasury), ex2.target, PER_TX_CAP, DAILY_CAP)).wait();   // solver key = operator
    const f = solverFixture({ APEX_ATOM_ADAPTER_ADDRESS: adapter.target }, {
      wallet, chainId,
      planner: async () => (planned = { executorCalldata: morphoCall(), profitToken: A.target, tokenRawPerHype: 40n * E18, costWei: 10n ** 16n }),
    });
    await f.s.refreshBalances();
    const r = await f.s.onOpportunity(opp({ atomRelay: relay.target, grossBonusWei: String(1_170_000_000_000_000_000n) }), 1_000_100);
    assert.equal(r.submitted, true);
    assert.ok(r.shareBps >= 7800n && r.shareBps <= 8600n);
    const t0 = await A.balanceOf(await addr(treasury));
    await (await relay.connect(lp).execute(adapter.target, f.submitted[0].operationData, pool1.target, pricePush(), r.bidWei)).wait();
    assert.equal(await relay.bidsCollected(), r.bidWei);
    assert.ok((await A.balanceOf(await addr(treasury))) - t0 >= r.minNetProfit);
    assert.ok(planned);
  });

  test("transport: https submitter posts JSON with bearer auth and rejects non-2xx; wss feed subscribes and reconnects", async () => {
    const calls = [];
    const ok = httpsBidSubmitter("https://bid.example.invalid", { apiKey: "k", fetchImpl: async (u, init) => (calls.push([u, init]), { ok: true, status: 200 }) });
    await ok({ a: 1 });
    assert.equal(calls[0][1].headers.authorization, "Bearer k");
    assert.deepEqual(JSON.parse(calls[0][1].body), { a: 1 });
    const no = httpsBidSubmitter("https://bid.example.invalid", { fetchImpl: async () => ({ ok: false, status: 429 }) });
    await assert.rejects(no({}), /HTTP 429/);
    const sockets = [];
    class FakeWs { constructor(u) { this.u = u; this.sent = []; sockets.push(this); } send(m) { this.sent.push(m); } close() { this.onclose?.(); } }
    const got = [];
    const sub = subscribeAuctionFeed("wss://feed.example.invalid", (m, at) => got.push([m, at]), { WebSocketImpl: FakeWs, now: () => 7 });
    sockets[0].onopen();
    assert.equal(JSON.parse(sockets[0].sent[0]).type, "subscribe");
    sockets[0].onmessage({ data: "frame" });
    await new Promise((r) => setImmediate(r));
    assert.deepEqual(got, [["frame", 7]]);
    sub.stop();
    await new Promise((r) => setTimeout(r, 1_100));
    assert.equal(sockets.length, 1, "no reconnect after stop()");
  });
});

// ------------------------------------------------------------------------------------- review fixes (PR #490, Carbon)
describe("(R1 CRITICAL) onAtomOperation needs the operator's signature: a rival solver cannot spend the bid float", () => {
  const callback = (data) => relay.connect(lp).execute(adapter.target, data, pool1.target, pricePush(), BID);

  test("the JS digest equals the contract's atomDigest; a valid operator signature settles", async () => {
    const p = payBidParams();
    assert.equal(adapterDigest(p, { chainId, adapter: adapter.target }), await adapter.atomDigest(p));
    await (await callback(await signedOp(p))).wait();
    assert.equal(await relay.bidsCollected(), BID);
  });

  test("unsigned, wrong-signer, short and zero-operator signatures revert; the float is untouched", async () => {
    const p = payBidParams();
    await expectCustomError(callback(encodeOp(p, "0x")), AI, "BadSignature");
    await expectCustomError(callback(await signedOp(p, { signer: attacker })), AI, "BadSignature");
    await expectCustomError(callback(encodeOp(p, ethers.dataSlice(await signOp(p), 0, 64))), AI, "BadSignature");
    await (await adapter.configure(ethers.ZeroAddress, await addr(treasury), ex2.target, PER_TX_CAP, DAILY_CAP)).wait();
    await expectCustomError(callback(await signedOp(p)), AI, "BadSignature");
    assert.equal(await nat(adapter), DAILY_CAP);
    assert.equal(await relay.bidsCollected(), 0n);
  });

  test("tampered bidWei / minNetProfit / profitToken / bidId after signing revert", async () => {
    const p = payBidParams();
    const sig = await signOp(p);
    for (const t of [{ bidWei: BID + 1n }, { minNetProfit: 1n }, { profitToken: B.target }, { bidId: nextBidId() }, { deadlineBlock: 10n ** 12n + 1n }]) {
      await expectCustomError(callback(encodeOp({ ...p, ...t }, sig)), AI, "BadSignature");
    }
  });

  test("a signature for another chain id or another adapter address reverts", async () => {
    const p = payBidParams();
    await expectCustomError(callback(await signedOp(p, { chain: 999n })), AI, "BadSignature");
    await expectCustomError(callback(await signedOp(p, { at: relay.target })), AI, "BadSignature");
  });

  test("a high-s (malleable) twin of a valid signature reverts; bad v reverts", async () => {
    const p = payBidParams();
    const sig = ethers.Signature.from(await signOp(p));
    const highS = ethers.concat([sig.r, ethers.toBeHex(SECP_N - BigInt(sig.s), 32), ethers.toBeHex(sig.v === 27 ? 28 : 27, 1)]);
    const hash = ethers.hashMessage(ethers.getBytes(adapterDigest(p, { chainId, adapter: adapter.target })));
    const raw = await provider.call({ to: "0x0000000000000000000000000000000000000001",           // the ecrecover precompile
      data: ethers.concat([hash, ethers.toBeHex(sig.v === 27 ? 28 : 27, 32), sig.r, ethers.toBeHex(SECP_N - BigInt(sig.s), 32)]) });
    assert.equal(ethers.getAddress(ethers.dataSlice(raw, 12)), await addr(operator), "the twin is a real recovering signature");
    await expectCustomError(callback(encodeOp(p, highS)), AI, "BadSignature");
    await expectCustomError(callback(encodeOp(p, ethers.concat([sig.r, sig.s, "0x01"]))), AI, "BadSignature");
  });
});

describe("(R2 HIGH) executor code, profit-token floor, profit-token binding, EOA token", () => {
  test("an adapter with no executor configured refuses (NotContract), never silently succeeds", async () => {
    const bare = await deploy(owner, adapterArt, [await addr(owner), await addr(operator), await addr(treasury), PER_TX_CAP, DAILY_CAP]);
    await (await bare.setAllowedRelay(relay.target, true)).wait();
    await (await bare.setProfitTokenFloor(A.target, FLOOR_A)).wait();
    await (await bare.fundBidFloat({ value: BID })).wait();
    const args = await expectCustomError(bare.connect(operator).executeAtomLiquidation(params()), AI, "NotContract");
    assert.equal(args[0], ethers.ZeroAddress);
  });

  test("a profit token without an owner floor is refused; floors need a contract and only the owner sets them", async () => {
    await expectCustomError(adapter.connect(operator).executeAtomLiquidation(params({ profitToken: B.target })), AI, "ProfitTokenNotAllowed");
    await expectCustomError(adapter.setProfitTokenFloor(await addr(attacker), 1n), AI, "NotContract");
    await expectCustomError(adapter.connect(operator).setProfitTokenFloor(B.target, 1n), AI, "Unauthorized");
    await (await adapter.setProfitTokenFloor(A.target, 0n)).wait();
    await expectCustomError(adapter.connect(operator).executeAtomLiquidation(params()), AI, "ProfitTokenNotAllowed");
  });

  test("6-decimal USDC: a 5 HYPE bid covered by 0.000001 USDC is refused by the floor (planner decimals bug / stolen hot key)", async () => {
    const USDC = await deployMock(lp, "MockERC20", ["USD Coin (test)", "USDC", 6]);
    await (await adapter.setProfitTokenFloor(USDC.target, 20_000_000n)).wait();          // >= 20 USDC per HYPE of bid
    const args = await expectCustomError(adapter.connect(operator).executeAtomLiquidation(params({ profitToken: USDC.target, bidWei: 5n * E18, minNetProfit: 1n })), AI, "BidNotCovered");
    assert.deepEqual([args[0], args[1]], [1n, 100_000_000n]);
    const cover = await expectCustomError(adapter.connect(operator).executeAtomLiquidation(params({ bidWei: 5n * E18, minNetProfit: 25n * E18 - 1n })), AI, "BidNotCovered");
    assert.equal(cover[1], 25n * E18, "ceil(bid * floor / 1e18) in A");
  });

  test("profitToken must be the asset the executor sweeps (Morpho loanToken, Aave debtAsset); truncated calldata refused", async () => {
    const fake = await deployMock(lp, "MockERC20", ["Fake (test)", "FAKE", 18]);
    await (await adapter.setProfitTokenFloor(fake.target, 1n)).wait();
    await (await fake.mint(adapter.target, 10n ** 24n)).wait();                         // a token whose balance "looks" like profit
    for (const executorCalldata of [morphoCall(), hyperLendCall()]) {
      const args = await expectCustomError(adapter.connect(operator).executeAtomLiquidation(params({ profitToken: fake.target, executorCalldata })), AI, "ProfitTokenMismatch");
      assert.deepEqual([args[0], args[1]], [A.target, fake.target]);
    }
    await expectCustomError(adapter.connect(operator).executeAtomLiquidation(params({ executorCalldata: ethers.dataSlice(morphoCall(), 0, 40) })), AI, "BadCalldata");
    const aaveHuge = ethers.concat([SEL_AAVE_LIQ, ethers.toBeHex(2n ** 255n, 32)]);
    await expectCustomError(adapter.connect(operator).executeAtomLiquidation(params({ executorCalldata: aaveHuge })), AI, "BadCalldata");
    assert.equal(executorProfitToken(morphoCall()), A.target);
    assert.equal(executorProfitToken(hyperLendCall()), A.target);
    assert.equal(executorProfitToken("0xdeadbeef"), null);
    assert.equal(SEL_MORPHO_LIQ, EI.getFunction("executeMorphoLiquidation").selector);
    assert.equal(SEL_AAVE_LIQ, EI.getFunction("executeAaveLiquidation").selector);
  });

  test("emergencyWithdraw of an EOA 'token' reverts instead of reporting success", async () => {
    const args = await expectCustomError(adapter.emergencyWithdraw(await addr(attacker), 1n), AI, "NotContract");
    assert.equal(args[0], await addr(attacker));
  });
});

describe("(R3-R5) solver telemetry, halt files, strict bid and frame validation", () => {
  test("R3: gas_balance_base_units is null until read, exact after, null again after a failed read", async () => {
    let fail = false;
    const f = solverFixture({}, { readBalances: async () => { if (fail) throw new Error("rpc"); return { operatorWei: 7n * E18 + 3n, bondWei: E18 }; } });
    const doc = () => JSON.parse(fs.readFileSync(f.s.statusFile, "utf-8"));
    assert.equal(doc().gas_balance_base_units, null);
    await f.s.refreshBalances();
    assert.equal(doc().gas_balance_base_units, String(7n * E18 + 3n));
    assert.equal(doc().gasAsset, "HYPE");
    fail = true;
    await f.s.refreshBalances();
    assert.equal(doc().gas_balance_base_units, null);
    assert.equal(doc().gasObservedAtMs, null);
  });

  test("R4: default halt files are state/paper/GLOBAL_HALT, the MEV HALT and the local HALT", () => {
    assert.match(GLOBAL_HALT_FILE.replace(/\\/g, "/"), /\/state\/paper\/GLOBAL_HALT$/);
    assert.match(MEV_HALT_FILE.replace(/\\/g, "/"), /\/state\/paper\/mev_bot\/HALT$/);
    const dir = tmpDir();
    const s = createAtomSolver({ cfg: loadAtomConfig({}), wallet: null, stateDir: dir, readBalances: async () => ({ operatorWei: 0n, bondWei: 0n }), submitBid: async () => {} });
    assert.deepEqual(s.haltFiles, [GLOBAL_HALT_FILE, MEV_HALT_FILE, path.join(dir, "HALT")]);
  });

  test("R4: a halt-file stat error other than ENOENT fails closed", () => {
    const err = (code) => () => { throw Object.assign(new Error(code), { code }); };
    assert.equal(haltPresent("x", err("ENOENT")), false);
    for (const code of ["EACCES", "EPERM", "EBUSY", "EIO", undefined]) assert.equal(haltPresent("x", err(code)), true, String(code));
    const cfg = loadAtomConfig(ARMED_ENV);
    const st = { gasObservedAtMs: 1_000, operatorBalanceWei: E18, bondBalanceWei: E18 };
    assert.match(bidGate(cfg, st, { now: 1_000, haltFiles: ["bad\0path"] }).reason, /^HALT_FILE_PRESENT/);
  });

  test("R5: no token price / zero minNetProfit means no bid; the floor share is a ceiling-rounded hard minimum", () => {
    const cfg = loadAtomConfig({ APEX_ATOM_PER_TX_BID_CAP_WEI: String(10n ** 30n), APEX_ATOM_DAILY_BID_CAP_WEI: String(10n ** 30n) });
    for (const tokenRawPerHype of [null, 0n, "0", "-1", "abc"]) assert.equal(evalAtomBid({ grossBonusWei: E18, tokenRawPerHype }, cfg).reason, "NO_TOKEN_PRICE");
    const v = E18 + 1n;
    const r = evalAtomBid({ grossBonusWei: v, tokenRawPerHype: E18 }, { ...cfg, solvers: 2n });
    assert.equal(r.bidWei, (v * 7800n + 9999n) / 10000n, "ceil(78% of 1e18+1)");
    assert.ok(r.bidWei * 10000n >= v * 7800n && r.bidWei * 10000n <= v * 8600n);
    const capped = loadAtomConfig({ APEX_ATOM_PER_TX_BID_CAP_WEI: String((v * 7800n) / 10000n), APEX_ATOM_DAILY_BID_CAP_WEI: String(10n ** 30n) });
    assert.equal(evalAtomBid({ grossBonusWei: v, tokenRawPerHype: E18 }, capped).reason, "CAP_BELOW_FLOOR", "a 7799.99 bps bid is refused");
    assert.equal(evalAtomBid({ grossBonusWei: 1n, tokenRawPerHype: E18 }, cfg).bid, false, "never a 0 wei bid");
    assert.equal(evalAtomBid({ grossBonusWei: 3n, tokenRawPerHype: E18 }, { ...cfg, minNetWei: 1n }).bid, false, "empty band at tiny values");
  });

  test("R5: frames need deadlineBlock in [1, 2^64-1], a non-empty auctionId and an integer publishedAtMs", () => {
    for (const bad of [{ deadlineBlock: "0" }, { deadlineBlock: undefined }, { deadlineBlock: String(1n << 64n) }, { deadlineBlock: "-1" },
      { auctionId: "" }, { auctionId: undefined }, { auctionId: "a b" }, { publishedAtMs: "1000" }, { publishedAtMs: 1.5 }]) {
      assert.throws(() => parseOpportunity(opp(bad)), /malformed/, JSON.stringify(bad));
    }
    assert.equal(parseOpportunity(opp({ deadlineBlock: String((1n << 64n) - 1n) })).deadlineBlock, (1n << 64n) - 1n);
  });

  test("R5: bad plans (wrong selector, zero or mismatched profit token) are refused before journaling or signing", async () => {
    for (const plan of [fixPlan({ executorCalldata: "0x12345678" }), fixPlan({ profitToken: ethers.ZeroAddress }), fixPlan({ profitToken: A.target }),
      fixPlan({ executorCalldata: EI.encodeFunctionData("rescueToken", [FIX_TOKEN, 1n]) }), fixPlan({ tokenRawPerHype: 0n })]) {
      const f = solverFixture({}, { planner: async () => plan });
      await f.s.refreshBalances();
      const r = await f.s.onOpportunity(opp(), 1_000_100);
      assert.ok(["BAD_PLAN", "NO_TOKEN_PRICE"].includes(r.reason), r.reason);
      assert.equal(f.submitted.length, 0);
      assert.equal(f.s.journal().bidIds.length, 0, "nothing journaled");
    }
  });

  test("R5: a slow planner (quote now stale) or a HALT created during planning stops the bid before signing", async () => {
    let fx;
    fx = solverFixture({}, { planner: async () => { fx.setNow(1_000_000 + 401); return fixPlan(); } });
    await fx.s.refreshBalances();
    assert.equal((await fx.s.onOpportunity(opp(), 1_000_100)).reason, "STALE_AFTER_PLAN");
    assert.equal(fx.submitted.length, 0);
    let hx;
    hx = solverFixture({}, { planner: async () => { fs.writeFileSync(path.join(hx.dir, "HALT"), "stop"); return fixPlan(); } });
    await hx.s.refreshBalances();
    assert.match((await hx.s.onOpportunity(opp(), 1_000_100)).reason, /^HALT_FILE_PRESENT/);
    assert.equal(hx.submitted.length, 0);
    assert.equal(hx.s.journal().bidIds.length, 0);
  });
});
