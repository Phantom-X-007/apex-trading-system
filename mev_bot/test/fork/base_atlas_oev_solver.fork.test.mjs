// ApexOevSolver against the REAL Base Atlas v1.6.4 (Chainlink SVR) on a local anvil fork at a pinned block. Nothing is
// signed for or sent to the real chain: the fork only reads state from the RPC, and the solver key is a throwaway test
// key derived from a fixed string. Run: cd mev_bot && npm run test:fork  (or node --test test/fork/<this file>)
//   APEX_BASE_FORK_RPC  upstream Base RPC that still serves state at the pinned block (default https://mainnet.base.org)
//   APEX_ANVIL_BIN      Foundry anvil binary (default `anvil` on PATH; the suite is skipped when none is found)
// Why anvil, not the kit's hardhat: Atlas uses transient storage (cancun), and hardhat 2.28 / EDR cannot fork a block
// under cancun rules ("Storage overrides are not supported for forked blocks yet", EDR issue 911).
//
// What it does: take a real SVR metacall that landed on Base (block METACALL_BLOCK), fork one block before it, and
// replay it with our SolverOperation added at a higher bid. Playing the DON's role, the only fork-side privilege used:
// the SVR DAppControl's governance adds the recorded DON bundler as a DApp signatory, and the bundler re-issues the
// DApp operation as its own (Atlas skips the signature when msg.sender == dAppOp.from, AtlasVerification._verifyDApp),
// so the call-chain hash can include our op. The bundler must stay the recorded one: ChainlinkOevDAppControl._preOpsCall
// requires it to be an authorized sender of the oracle forwarder. The user operation and its signature, the DAppControl,
// the other solver's op and Atlas (verification, escrow, execution environment, bond, gas accounting) are real; so are
// Morpho Blue (flash loan), WETH and the V3 executor bytecode. The liquidation leg itself is mocked (collateral token,
// lending pool and router deployed on the fork). Round 2 (Codex at 894a74cb) adds the reviewer's reproduction: contract /
// EIP-7702 signers refused, and a self-bundled unsigned op that real Atlas accepts is refused by the solver itself.
import { describe, test, before, after, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import { ethers } from "ethers";
import { compileSources } from "../../compile_contract.mjs";
import { KIT_DIR, deploy, expectCustomError } from "../helpers.mjs";

const UPSTREAM = process.env.APEX_BASE_FORK_RPC || "https://mainnet.base.org";
const ANVIL = process.env.APEX_ANVIL_BIN || "anvil";
const ANVIL_OK = spawnSync(ANVIL, ["--version"], { encoding: "utf-8" }).status === 0;
const CHAIN_ID = 8453;
const METACALL_BLOCK = 67973707;                 // SVR metacall to Base Atlas, 2026-12-09 (see the OEV solver spec)
const ATLAS = "0x583dcFef0D240DC80753F0F0B26513feE27D9B77";
const ATLAS_VERIFICATION = "0x6e1886aEca75160BAa5610B7c1D3a895198C61cf";
const SVR_DAPP_CONTROL = "0xa5E1a36938769cbd5a26f5e19D8FCB379f597c83";
const WETH = "0x4200000000000000000000000000000000000006";
const MORPHO_BLUE = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb";
const E18 = 10n ** 18n;
const Z = ethers.ZeroAddress;
const FLASH = E18;                               // 1 WETH flash
const BONUS = 1080000000000000000n, SELL = 990000000000000000n;
const q = (a, r) => (a * r) / E18;
const PROFIT = q(q(FLASH, BONUS), SELL) - FLASH;  // 0.0692 WETH
const BID = E18 / 1000n;                         // 0.001 ETH, far above the recorded winning bid
const MIN_NET = E18 / 10000n;
const BOND = E18;

const U = "(address from,address to,uint256 value,uint256 gas,uint256 maxFeePerGas,uint256 nonce,uint256 deadline,address dapp,address control,uint32 callConfig,uint32 dappGasLimit,uint32 solverGasLimit,uint24 bundlerSurchargeRate,address sessionKey,bytes data,bytes signature)";
const S = "(address from,address to,uint256 value,uint256 gas,uint256 maxFeePerGas,uint256 deadline,address solver,address control,bytes32 userOpHash,address bidToken,uint256 bidAmount,bytes data,bytes signature)";
const D = "(address from,address to,uint256 nonce,uint256 deadline,address control,address bundler,bytes32 userOpHash,bytes32 callChainHash,bytes signature)";
const ATLAS_ABI = new ethers.Interface([
  `function metacall(${U} userOp, ${S}[] solverOps, ${D} dAppOp, address gasRefundBeneficiary) payable returns (bool)`,
  "function depositAndBond(uint256 amountToBond) payable",
  "function balanceOfBonded(address) view returns (uint256)",
  "function ESCROW_DURATION() view returns (uint256)",
  "function getExecutionEnvironment(address user, address control) view returns (address, uint32, bool)",
  "event SolverTxResult(address indexed solverTo, address indexed solverFrom, address indexed dAppControl, address bidToken, uint256 bidAmount, bool executed, bool success, uint256 result)",
  "event MetacallResult(address indexed bundler, address indexed user, bool solverSuccessful, uint256 ethPaidToBundler, uint256 netGasSurcharge)",
]);
const VERIF_ABI = new ethers.Interface([
  `function getSolverPayload(${S} solverOp) view returns (bytes32)`,
  `function getUserOperationHash(${U} userOp) view returns (bytes32)`,
  "function isDAppSignatory(address control, address signatory) view returns (bool)",
  "function addSignatory(address control, address signatory)",
  `function verifySolverOp(${S} solverOp, bytes32 userOpHash, uint256 userMaxFeePerGas, address bundler, bool allowsTrustedOpHash) view returns (uint256)`,
]);
const CONTROL_ABI = new ethers.Interface([
  "function getDAppSignatory() view returns (address)",
  "function getSolverGasLimit() view returns (uint32)",
  `function getBidFormat(${U} userOp) view returns (address)`,
]);
// EIP-712, Atlas v1.6.4 src/contracts/types/SolverOperation.sol SOLVER_TYPEHASH and AtlasVerification's domain
const DOMAIN = { name: "AtlasVerification", version: "1.6.4", chainId: CHAIN_ID, verifyingContract: ATLAS_VERIFICATION };
const SOLVER_TYPES = { SolverOperation: [
  { name: "from", type: "address" }, { name: "to", type: "address" }, { name: "value", type: "uint256" },
  { name: "gas", type: "uint256" }, { name: "maxFeePerGas", type: "uint256" }, { name: "deadline", type: "uint256" },
  { name: "solver", type: "address" }, { name: "control", type: "address" }, { name: "userOpHash", type: "bytes32" },
  { name: "bidToken", type: "address" }, { name: "bidAmount", type: "uint256" }, { name: "data", type: "bytes" },
] };
// ApexOevSolver's own EIP-712 SolverAuth (contracts/ApexOevSolver.sol header A2), carried inside solverOp.data
const AUTH_TYPES = { SolverAuth: [
  { name: "executionEnvironment", type: "address" }, { name: "bidToken", type: "address" }, { name: "maxBid", type: "uint256" },
  { name: "execData", type: "bytes" }, { name: "minNetProfit", type: "uint256" }, { name: "validUntil", type: "uint256" },
] };
const INVALID_SIGNATURE_BIT = 1n;               // 1 << SolverOutcome.InvalidSignature (= 0, Atlas v1.6.4 types/EscrowTypes.sol L34)
const abi = ethers.AbiCoder.defaultAbiCoder();

// Local proxy that retries the public RPC's rate-limit answers, so the fork's burst of state reads does not fail.
function startRetryProxy(upstream) {
  const server = http.createServer(async (req, res) => {
    const chunks = [];
    for await (const c of req) chunks.push(c);
    const body = Buffer.concat(chunks).toString("utf-8");
    let out = null;
    for (let attempt = 0; attempt < 12 && !out; attempt++) {
      try {
        const r = await fetch(upstream, { method: "POST", headers: { "Content-Type": "application/json" }, body, signal: AbortSignal.timeout(20000) });
        const text = await r.text();
        if (r.status === 429 || text.includes("-32005") || text.includes("rate limit")) throw new Error("rate limited");
        out = text;
      } catch {
        await new Promise((s) => setTimeout(s, 200 * (attempt + 1)));
      }
    }
    res.writeHead(out ? 200 : 502, { "Content-Type": "application/json" });
    res.end(out || JSON.stringify({ jsonrpc: "2.0", id: null, error: { code: -32000, message: "upstream unavailable" } }));
  });
  return new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve({ server, url: `http://127.0.0.1:${server.address().port}` })));
}

let anvil, proxy, provider, owner, treasury, lp, hot, recorded, sv, ex, snap, M, O, eeAddr;
const rpc = (method, params) => provider.send(method, params);
const atlas = () => new ethers.Contract(ATLAS, ATLAS_ABI, provider);
const verif = () => new ethers.Contract(ATLAS_VERIFICATION, VERIF_ABI, provider);
const callChainHash = (userOp, solverOps) => ethers.keccak256(ethers.concat([abi.encode([U], [userOp]), abi.encode([`${S}[]`], [solverOps])]));
const plain = (r) => Object.fromEntries(Object.keys(r.toObject()).map((k) => [k, r[k]]));
const compile = (file, src) => compileSources({ [file]: fs.readFileSync(src, "utf-8") }).contracts[file];

/** The recorded SVR metacall (found by block, not by hash) and its decoded arguments. */
async function loadRecordedMetacall() {
  const up = new ethers.JsonRpcProvider(proxy.url, CHAIN_ID, { staticNetwork: true });
  const block = await up.getBlock(METACALL_BLOCK, true);
  const sel = ATLAS_ABI.getFunction("metacall").selector;
  const tx = block.prefetchedTransactions.find((t) => t.to?.toLowerCase() === ATLAS.toLowerCase() && t.data.startsWith(sel));
  assert.ok(tx, `no metacall to Base Atlas in block ${METACALL_BLOCK}`);
  const [userOp, solverOps, dAppOp] = ATLAS_ABI.decodeFunctionData("metacall", tx.data);
  return { tx, userOp: plain(userOp), solverOps: solverOps.map(plain), dAppOp: plain(dAppOp) };
}

function liqPlan(pool, C, R) {
  const step = (target, tokenIn, tokenOut, callData, patchOffset) => ({ target, tokenIn, tokenOut, mode: 0, amountIn: 0n, patchOffset, callData });
  const steps = [
    step(pool.target, WETH, C.target, pool.interface.encodeFunctionData("liquidationCall", [C.target, WETH, lp.address, 1n, false]), 100n),
    step(R.target, C.target, WETH, R.interface.encodeFunctionData("swap", [C.target, WETH, 1n, 0n]), 68n),
  ];
  return ex.interface.encodeFunctionData("executeFlashSteps", [0, MORPHO_BLUE, WETH, FLASH, steps, WETH, 1n]);
}

/** solverOp.data for ApexOevSolver: the liquidation plan + `by`'s SolverAuth signature (empty `sig` = unsigned). */
async function solverData(maxBid, { by = hot, sig } = {}) {
  const validUntil = BigInt((await provider.getBlock("latest")).timestamp) + 600n;
  const msg = { executionEnvironment: eeAddr, bidToken: Z, maxBid, execData: recorded.plan, minNetProfit: MIN_NET, validUntil };
  const s = sig ?? await by.signTypedData({ name: "ApexOevSolver", version: "1", chainId: CHAIN_ID, verifyingContract: sv.target }, AUTH_TYPES, msg);
  return abi.encode(["bytes", "uint256", "uint256", "uint256", "bytes"], [recorded.plan, MIN_NET, maxBid, validUntil, s]);
}

function solverOp(from, bid, data) {
  return {
    from, to: ATLAS, value: 0n, gas: 1_500_000n, maxFeePerGas: recorded.userOp.maxFeePerGas,
    deadline: recorded.userOp.deadline, solver: sv.target, control: recorded.userOp.control,
    userOpHash: recorded.dAppOp.userOpHash, bidToken: Z, bidAmount: bid, data,
  };
}

async function signedSolverOp(bid, data) {
  const op = solverOp(hot.address, bid, data);
  return { ...op, signature: await hot.signTypedData(DOMAIN, SOLVER_TYPES, op) };
}

/** Asserts the exact custom error our solver raises for these Atlas callback args (eth_call as Atlas, pre-settlement). */
const expectAsAtlas = (from, data, name, bid = BID) => expectCustomError(
  provider.call({ from: ATLAS, to: sv.target, data: sv.interface.encodeFunctionData("atlasSolverCall", [from, eeAddr, Z, bid, data, "0x"]) }),
  sv.interface, name);

/**
 * Replays the recorded metacall from the recorded DON bundler with `ours` first. The DApp operation is re-issued with
 * from = bundler = the DON bundler (made a DApp signatory on the fork in before()), so Atlas skips the DApp signature
 * that covered the old call-chain hash. Everything else (userOp + signature, DAppControl, other solverOps) is real.
 */
async function replay(ours) {
  const { tx: rec, userOp, solverOps, dAppOp } = recorded;
  const ops = [ours, ...solverOps];
  const dapp = { ...dAppOp, from: rec.from, bundler: rec.from, callChainHash: callChainHash(userOp, ops) };
  await rpc("anvil_setNextBlockBaseFeePerGas", [ethers.toQuantity(10_000_000n)]);
  const bundler = await provider.getSigner(rec.from);
  const tx = await bundler.sendTransaction({
    to: ATLAS, data: ATLAS_ABI.encodeFunctionData("metacall", [userOp, ops, dapp, Z]),
    gasLimit: 9_000_000n, maxFeePerGas: 20_000_000n, maxPriorityFeePerGas: 0n,
  });
  const rc = await tx.wait();
  const logs = rc.logs.filter((l) => l.address.toLowerCase() === ATLAS.toLowerCase()).map((l) => { try { return ATLAS_ABI.parseLog(l); } catch { return null; } }).filter(Boolean);
  return { rc, results: logs.filter((e) => e.name === "SolverTxResult"), meta: logs.find((e) => e.name === "MetacallResult") };
}

/** Starts anvil forking the upstream (through the retry proxy) one block before the recorded metacall. */
async function startAnvil(forkUrl) {
  const port = await new Promise((resolve) => { const s = http.createServer().listen(0, "127.0.0.1", () => { const p = s.address().port; s.close(() => resolve(p)); }); });
  const child = spawn(ANVIL, ["--fork-url", forkUrl, "--fork-block-number", String(METACALL_BLOCK - 1), "--chain-id", String(CHAIN_ID),
    "--port", String(port), "--host", "127.0.0.1", "--silent", "--no-storage-caching"], { stdio: "ignore" });
  const url = `http://127.0.0.1:${port}`;
  for (let i = 0; i < 120; i++) {
    try {
      const p = new ethers.JsonRpcProvider(url, CHAIN_ID, { staticNetwork: true, cacheTimeout: -1 });
      await p.getBlockNumber();
      return { child, provider: p };
    } catch {
      await new Promise((s) => setTimeout(s, 500));
    }
  }
  child.kill();
  throw new Error("anvil did not start");
}

before(async () => {
  if (!ANVIL_OK) return;
  proxy = await startRetryProxy(UPSTREAM);
  recorded = await loadRecordedMetacall();
  ({ child: anvil, provider } = await startAnvil(proxy.url));
  [owner, lp] = await Promise.all([0, 2].map((i) => provider.getSigner(i)));
  // The well-known anvil accounts carry EIP-7702 sweeper delegations on Base mainnet, so they cannot hold the swept
  // profit. The cold treasury is a fresh, code-less address.
  treasury = { address: ethers.getAddress(ethers.dataSlice(ethers.id("apex-oev-solver-fork-cold-treasury"), 12)) };
  assert.equal(await provider.getCode(treasury.address), "0x");
  hot = new ethers.Wallet(ethers.id("apex-oev-solver-fork-test-only"), provider);   // throwaway, fork-only
  const forked = await provider.getBlock("latest");
  // anvil stamps new blocks from this PC's clock, hours after the forked block; the SVR DAppControl's preOps then
  // sees a stale report. Keep the fork's clock at chain time: one second per mined block.
  await rpc("evm_setNextBlockTimestamp", [forked.timestamp + 1]);
  await rpc("anvil_setBlockTimestampInterval", [1]);
  console.log(`# anvil forked Base at block ${forked.number} (recorded metacall in ${METACALL_BLOCK})`);

  const ROOT = path.resolve(KIT_DIR, "..");
  M = compile("ApexV3Mocks.sol", path.join(KIT_DIR, "test", "contracts", "ApexV3Mocks.sol"));
  O = compile("ApexOevSolverMocks.sol", path.join(KIT_DIR, "test", "contracts", "ApexOevSolverMocks.sol"));
  const v3Art = compile("ApexAtomicFlashExecutorV3.sol", path.join(ROOT, "contracts", "ApexAtomicFlashExecutorV3.sol")).ApexAtomicFlashExecutorV3;
  const svArt = compile("ApexOevSolver.sol", path.join(ROOT, "contracts", "ApexOevSolver.sol")).ApexOevSolver;

  // mocked liquidation leg: collateral token, pool paying +8 %, router selling collateral for real WETH at 0.99
  const C = await deploy(lp, M.V3Token);
  const R = await deploy(lp, M.V3Router);
  const pool = await deploy(lp, O.OevLendingPool);
  await (await C.mint(pool.target, 10n ** 24n)).wait();
  await (await pool.setColPerDebt(BONUS)).wait();
  await (await R.setRate(C.target, WETH, SELL)).wait();
  const weth = new ethers.Contract(WETH, ["function deposit() payable", "function transfer(address,uint256) returns (bool)"], lp);
  await (await weth.deposit({ value: 5n * E18 })).wait();
  await (await weth.transfer(R.target, 5n * E18)).wait();

  ex = await deploy(owner, v3Art, [owner.address, Z, treasury.address]);
  sv = await deploy(owner, svArt, [ATLAS, WETH, ex.target, owner.address, Z, treasury.address]);
  await (await ex.setOperator(sv.target)).wait();
  await (await ex.setTreasury(sv.target)).wait();
  await (await ex.setAllowlist([MORPHO_BLUE], true, true)).wait();
  await (await ex.setAllowlist([pool.target, R.target], false, true)).wait();
  await (await sv.setSolverFrom(hot.address, true)).wait();
  await (await sv.setBidCap(Z, E18 / 20n, E18 / 10n, MIN_NET)).wait();
  recorded.plan = liqPlan(pool, C, R);
  [eeAddr] = await atlas().getExecutionEnvironment(recorded.userOp.from, recorded.userOp.control);

  await rpc("anvil_setBalance", [hot.address, ethers.toQuantity(2n * BOND)]);
  await (await atlas().connect(hot).depositAndBond(BOND, { value: BOND })).wait();

  // fork-only: the DAppControl governance makes the recorded DON bundler a DApp signatory (see the header)
  const don = recorded.tx.from;
  const gov = await new ethers.Contract(SVR_DAPP_CONTROL, CONTROL_ABI, provider).getDAppSignatory();
  for (const a of [gov, don]) {
    await rpc("anvil_impersonateAccount", [a]);
    await rpc("anvil_setBalance", [a, ethers.toQuantity(10n * E18)]);
  }
  if (!(await verif().isDAppSignatory(SVR_DAPP_CONTROL, don))) {
    await (await verif().connect(await provider.getSigner(gov)).addSignatory(SVR_DAPP_CONTROL, don)).wait();
  }
  snap = await rpc("evm_snapshot", []);
});

beforeEach(async () => {
  if (!ANVIL_OK) return;
  await rpc("evm_revert", [snap]);
  snap = await rpc("evm_snapshot", []);
});

after(() => {
  anvil?.kill();
  proxy?.server.close();
});

describe("Base Atlas v1.6.4 (anvil fork, read-only upstream)", { skip: ANVIL_OK ? false : `no anvil binary (${ANVIL}); set APEX_ANVIL_BIN` }, () => {
  test("golden: pinned addresses, escrow, solver gas limit, bid token, userOp hash, call-chain hash, EIP-712 payload", async () => {
    const { userOp, solverOps, dAppOp } = recorded;
    assert.equal(userOp.control, SVR_DAPP_CONTROL);
    assert.equal(await atlas().ESCROW_DURATION(), 64n);
    const control = new ethers.Contract(SVR_DAPP_CONTROL, CONTROL_ABI, provider);
    assert.equal(await control.getSolverGasLimit(), 6_000_000n);
    assert.equal(await control.getBidFormat(userOp), Z, "SVR on Base bids in native ETH");
    assert.equal(await verif().getUserOperationHash(userOp), dAppOp.userOpHash);
    assert.equal(callChainHash(userOp, solverOps), dAppOp.callChainHash, "our call-chain hash encoding matches the recorded one");
    const op = await signedSolverOp(BID, await solverData(BID));
    const { signature, ...unsigned } = op;
    assert.equal(ethers.TypedDataEncoder.hash(DOMAIN, SOLVER_TYPES, unsigned), await verif().getSolverPayload(op), "EIP-712 domain + typehash");
    assert.equal(ethers.verifyTypedData(DOMAIN, SOLVER_TYPES, unsigned, signature), hot.address);
  });

  test("honest solverOp round trip: ours wins at a higher bid, EE paid exactly the bid, gas from the bond, rest to treasury", async () => {
    const [ee] = await atlas().getExecutionEnvironment(recorded.userOp.from, recorded.userOp.control);
    const t0 = await provider.getBalance(treasury.address);
    const b0 = await atlas().balanceOfBonded(hot.address);
    const ours = await signedSolverOp(BID, await solverData(BID));
    const { rc, results, meta } = await replay(ours);
    const mine = results.find((e) => e.args.solverTo.toLowerCase() === sv.target.toLowerCase());
    assert.ok(mine, "Atlas tried our solverOp");
    assert.deepEqual([mine.args.executed, mine.args.success, mine.args.bidAmount, mine.args.solverFrom], [true, true, BID, hot.address]);
    assert.equal(results.length, 1, "the winner was ours, so no other solver ran");
    assert.equal(meta.args.solverSuccessful, true);
    const solved = rc.logs.filter((l) => l.address === sv.target).map((l) => sv.interface.parseLog(l)).find((e) => e.name === "Solved");
    assert.deepEqual([solved.args.bidRecipient, solved.args.bid, solved.args.profit, solved.args.atlas], [ee, BID, PROFIT, true]);
    assert.equal((await provider.getBalance(treasury.address)) - t0, PROFIT - BID, "treasury got profit minus the bid");
    assert.equal(await provider.getBalance(sv.target), 0n, "nothing rests in the solver");
    const gasPaid = b0 - (await atlas().balanceOfBonded(hot.address));
    assert.ok(gasPaid > 0n && gasPaid < E18 / 100n, `gas charged to the bond: ${gasPaid}`);
    console.log(`# metacall gas ${rc.gasUsed}, bond charged ${gasPaid} wei`);
  });

  test("bid above realised profit: our op fails inside Atlas, nothing is paid from the solver, the next solver runs", async () => {
    const t0 = await provider.getBalance(treasury.address);
    const ours = await signedSolverOp(PROFIT, await solverData(PROFIT));
    await (await sv.setBidCap(Z, E18 / 10n, E18 / 10n, MIN_NET)).wait();
    const b0 = await atlas().balanceOfBonded(hot.address);
    const { results, meta } = await replay(ours);
    const mine = results.find((e) => e.args.solverTo.toLowerCase() === sv.target.toLowerCase());
    assert.deepEqual([mine.args.executed, mine.args.success], [true, false], "InsufficientProfit reverted our solver call");
    const next = results.find((e) => e.args.solverTo.toLowerCase() === recorded.solverOps[0].solver.toLowerCase());
    assert.equal(next?.args.success, true, "Atlas fell through to the recorded solver");
    assert.equal(meta.args.solverSuccessful, true);
    assert.equal(await provider.getBalance(treasury.address), t0);
    assert.equal(await provider.getBalance(sv.target), 0n);
    assert.ok((await atlas().balanceOfBonded(hot.address)) < b0, "our failed op's gas is charged to our bond");
  });

  test("a direct call (not from Atlas) is refused on the fork too", async () => {
    await expectCustomError(sv.connect(lp).atlasSolverCall(hot.address, lp.address, Z, 1n, "0x", "0x"), sv.interface, "Unauthorized");
  });

  // Codex REQUEST_CHANGES at 894a74cb, reproduced on real Base Atlas: Atlas skips the solverOp signature when the bundler
  // is solverOp.from (AtlasVerification.sol L237), so the contract must refuse contracts and check its own ECDSA auth.
  test("reviewer repro: contract signers and EIP-7702 delegated EOAs cannot be registered", async () => {
    for (const c of [ATLAS, ex.target, sv.target]) {
      assert.notEqual(await provider.getCode(c), "0x");
      await expectCustomError(sv.setSolverFrom.staticCall(c, true), sv.interface, "NotEoa");
    }
    const code = await provider.getCode(lp.address);                                // real Base state at the fork block
    assert.ok(code.startsWith("0xef0100") && code.length === 2 + 46, `anvil account carries a 7702 delegation: ${code}`);
    await expectCustomError(sv.setSolverFrom(lp.address, true), sv.interface, "NotEoa");
    assert.equal(await provider.getCode(hot.address), "0x", "the approved hot key is a plain EOA");
  });

  test("self-bundled unsigned op (bundler == solverOp.from): Atlas accepts it, our solver refuses it", async () => {
    const don = recorded.tx.from;                                                   // the bundler the SVR control requires
    assert.equal(await provider.getCode(don), "0x");
    const unsigned = { ...solverOp(don, BID, await solverData(BID, { sig: "0x" })), signature: "0x" };
    const v = (bundler) => verif().verifySolverOp(unsigned, recorded.dAppOp.userOpHash, recorded.userOp.maxFeePerGas, bundler, false);
    assert.equal(await v(don), 0n, "Atlas: self-bundled op needs no solver signature");
    assert.equal(await v(hot.address), INVALID_SIGNATURE_BIT, "Atlas: the same op relayed by anyone else is InvalidSignature");
    const donSigner = await provider.getSigner(don);
    await (await atlas().connect(donSigner).depositAndBond(BOND, { value: BOND })).wait();  // so Atlas does execute it
    const t0 = await provider.getBalance(treasury.address);
    const attempt = async (label) => {
      const { results, meta } = await replay(unsigned);
      const mine = results.find((e) => e.args.solverTo.toLowerCase() === sv.target.toLowerCase());
      assert.deepEqual([mine.args.solverFrom, mine.args.executed, mine.args.success], [don, true, false], `${label}: Atlas called us, we reverted`);
      assert.equal(meta.args.solverSuccessful, true, `${label}: the recorded solver won instead`);
      assert.equal(await provider.getBalance(treasury.address), t0);
      assert.equal(await provider.getBalance(sv.target), 0n);
    };
    // (1) unapproved sender
    await expectAsAtlas(don, unsigned.data, "Unauthorized");
    let snapX = await rpc("evm_snapshot", []);
    await attempt("unapproved");
    await rpc("evm_revert", [snapX]);
    // (2) approved code-less address, no SolverAuth signature (A2 is checked by the contract, not left to Atlas)
    await (await sv.setSolverFrom(don, true)).wait();
    await expectAsAtlas(don, unsigned.data, "BadSolverAuth");
    await expectAsAtlas(don, await solverData(BID), "BadSolverAuth");              // the hot key's auth is not the DON's
    snapX = await rpc("evm_snapshot", []);
    await attempt("approved, unsigned");
    await rpc("evm_revert", [snapX]);
    // (3) approved, then code appears at the address (CREATE2 deploy / 7702 delegation after registration)
    // delegate to a code-less target so the bundler can still take Atlas's ETH refund (the metacall must not revert)
    await rpc("anvil_setCode", [don, "0xef0100" + treasury.address.slice(2).toLowerCase()]);
    await expectAsAtlas(don, unsigned.data, "NotEoa");
    await attempt("approved, now has code");
    await expectCustomError(sv.setSolverFrom.staticCall(don, true), sv.interface, "NotEoa");
  });
});
