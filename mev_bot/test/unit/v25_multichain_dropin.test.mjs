import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import { ethers } from "ethers";

const profiles = [
  ["avalanche", 43114, "AVAX", "0.50", ["A", "C", "D"]],
  ["xlayer", 196, "OKB", "0.10", ["A", "C", "D", "E"]],
  ["flare", 14, "FLR", "250", ["A", "D", "E"]],
  ["hyperevm", 999, "HYPE", "0.50", ["A", "C", "D", "E"]],
  ["plasma", 9745, "XPL", "1.0", ["C"]],
  ["robinhood", 4663, "ETH", "0.02", ["A", "E"]],
  ["arc", 5042, "USDC", "25", ["A", "E"]],
];
const chains = () => import("../../chains.mjs");
const keeper = () => import("../../multichain_evm_keeper.mjs");

for (const [name, chainId, nativeToken, floor, paths] of profiles) {
  test(`${name} has the specified immutable chain profile`, async () => {
    const { getChainProfile } = await chains();
    const p = getChainProfile(name);
    assert.equal(p.chainId, chainId);
    assert.equal(p.nativeToken, nativeToken);
    assert.equal(p.gasFloorWei, ethers.parseEther(floor));
    assert.deepEqual(p.paths, paths);
    assert.equal(p.mode, name === "plasma" ? "PASSIVE_CRASH_WATCHDOG" : "ACTIVE_SCAN");
    assert.ok(Object.isFrozen(p) && Object.isFrozen(p.paths));
  });

  test(`${name} gas floor cannot be lowered by environment`, async () => {
    const { loadMultiChainConfig } = await chains();
    const field = `APEX_CHAIN_${name.toUpperCase()}_GAS_FLOOR_WEI`;
    assert.equal(loadMultiChainConfig({ [field]: "1" }).chains[name].gasFloorWei, ethers.parseEther(floor));
    const higher = ethers.parseEther(floor) + 1n;
    assert.equal(loadMultiChainConfig({ [field]: String(higher) }).chains[name].gasFloorWei, higher);
  });
}

test("default and malformed arm settings stay disarmed", async () => {
  const { loadMultiChainConfig } = await chains();
  for (const value of [undefined, "0", "true", " 1", "01", 1]) {
    const config = loadMultiChainConfig({ APEX_MULTICHAIN_LIVE_ARMED: value });
    assert.equal(config.liveArmed, false);
    assert.ok(Object.values(config.chains).every((chain) => !chain.enabled));
  }
  assert.equal(loadMultiChainConfig({ APEX_MULTICHAIN_LIVE_ARMED: "1" }).liveArmed, true);
});

test("bad per-chain configuration leaves siblings usable", async () => {
  const { loadMultiChainConfig } = await chains();
  const { chains: cfg } = loadMultiChainConfig({
    APEX_CHAIN_PLASMA_ENABLED: "1",
    APEX_CHAIN_PLASMA_EXECUTOR: "invalid-address",
    APEX_CHAIN_ARC_ENABLED: "1",
    APEX_CHAIN_ARC_RPC_URLS: "https://arc.example, https://arc.example",
  });
  assert.equal(cfg.plasma.error, "CHAIN_CONFIG_INVALID");
  assert.equal(cfg.arc.error, undefined);
  assert.equal(cfg.arc.enabled, true);
  assert.deepEqual(cfg.arc.rpcUrls, ["https://arc.example"]);
});

test("RPC probe checks all endpoints and keeps only those on the requested chain", async () => {
  const { verifyRpcEndpoints } = await keeper();
  const seen = [];
  const urls = ["http://good", "http://wrong", "http://offline", "http://malformed"];
  const verified = await verifyRpcEndpoints(urls, 9745, (url) => ({
    async call(method) {
      assert.equal(method, "eth_chainId");
      seen.push(url);
      if (url.endsWith("offline")) throw new Error("offline");
      return { "http://good": "0x2611", "http://wrong": "0x1", "http://malformed": 9745 }[url];
    },
  }));
  assert.deepEqual(seen, urls);
  assert.deepEqual(verified, [urls[0]]);
});

const A = (value) => ethers.getAddress(ethers.toBeHex(value, 20));
const NOW = 1_800_000_000_000;
const UNIT = 10n ** 18n;
const ABI = ethers.AbiCoder.defaultAbiCoder();
const ERRORS = new ethers.Interface([
  "error InsufficientProfit(uint256 actualProfit,uint256 minProfit)",
  "error Error(string)",
  "error Panic(uint256)",
]);
const OPERATOR = A(1);
const TREASURY = A(2);
const EXECUTOR = A(3);
const TOKEN = A(4);
const FEED = A(5);
const BORROWER = A(6);
const CODE = "0x60016001";
const artifact = { deployedBytecodeKeccak: ethers.keccak256(CODE) };
const sig = (name) => ethers.id(name).slice(0, 10);
const roleMethods = {
  [sig("operator()")]: ["address", OPERATOR],
  [sig("treasury()")]: ["address", TREASURY],
  [sig("paused()")]: ["bool", false],
};
const cRoute = { path: "C", borrower: BORROWER, collateralAsset: TOKEN, debtAsset: TOKEN,
  debtToCover: "1000000", profitUsdFeed: FEED, steps: [] };

async function fixture(t, options = {}) {
  const mod = await keeper();
  const { loadMultiChainConfig } = await chains();
  const { chains: { plasma: config } } = loadMultiChainConfig({
    APEX_MULTICHAIN_LIVE_ARMED: options.dry ? "0" : "1",
    APEX_CHAIN_PLASMA_EXECUTOR: EXECUTOR,
    APEX_CHAIN_PLASMA_TREASURY: TREASURY,
    APEX_CHAIN_PLASMA_OPERATOR: OPERATOR,
    APEX_CHAIN_PLASMA_NATIVE_USD_FEED: FEED,
    APEX_CHAIN_PLASMA_MAX_DAILY_GAS_WEI: String(UNIT),
  });
  const stateRoot = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w17e-"));
  t.after(() => fs.rmSync(stateRoot, { recursive: true, force: true }));
  const dir = path.join(stateRoot, "chains", "plasma");
  fs.mkdirSync(dir, { recursive: true });
  const pendingFile = path.join(dir, "pending_tx.json");
  const breakerFile = path.join(dir, "breaker_state.json");
  const localHalt = path.join(dir, "HALT");
  const globalHalt = path.join(stateRoot, "HALT");
  const fleetHalt = path.join(stateRoot, "GLOBAL_HALT");              // state/paper/GLOBAL_HALT in production
  const calls = [];
  let signed = 0;
  const raw = "0x010203";
  const hash = ethers.keccak256(raw);
  const minedReceipt = { transactionHash: hash, blockNumber: "0x4", gasUsed: "0x5208", status: "0x1", effectiveGasPrice: "0x1" };
  let receipt = options.receipt ?? null;
  const block = { number: "0x3", gasLimit: "0x1c9c380", baseFeePerGas: "0x1",
    timestamp: ethers.toQuantity(BigInt(NOW / 1000) + (options.headOffset ?? 0n)) };
  const executor = { address: EXECUTOR, from: OPERATOR };
  const route = mod.buildRoute(config.profile, cRoute);
  const rpc = { async call(method, params) {
    calls.push([method, params]);
    if (method === "eth_chainId") return options.chainId ?? "0x2611";
    if (method === "eth_getCode") return options.code ?? CODE;
    if (method === "eth_getBlockByNumber") return block;
    if (method === "eth_getBalance") return ethers.toQuantity(options.balance ?? 2n * UNIT);
    if (method === "eth_getTransactionCount") return params[1] === "pending" ? options.pendingNonce ?? options.latestNonce ?? "0x1" : options.latestNonce ?? "0x1";
    if (method === "eth_estimateGas") return "0x5208";
    if (method === "eth_getTransactionReceipt") return receipt;
    if (method === "eth_getTransactionByHash") return options.pendingTx ?? null;
    if (method === "eth_sendRawTransaction") {
      assert.equal(JSON.parse(fs.readFileSync(pendingFile, "utf8")).hash, hash);
      assert.equal(params[0], raw);
      if (options.sendError) throw options.sendError;
      return options.sendResult ?? hash;
    }
    assert.equal(method, "eth_call");
    const { data } = params[0];
    const selector = data.slice(0, 10);
    const role = options[selector] ?? roleMethods[selector];
    if (role) return ABI.encode([role[0]], [role[1]]);
    if (selector === sig("getUserAccountData(address)")) {
      assert.equal(params[0].to, config.profile.aavePool);
      return ABI.encode(Array(6).fill("uint256"), [1n, options.debt ?? 1n, 0n, 0n, 0n, options.hf ?? UNIT - 1n]);
    }
    if (selector === sig("decimals()")) return ABI.encode(["uint8"], [params[0].to === TOKEN ? 6 : 8]);
    if (selector === sig("latestRoundData()")) {
      const updated = BigInt(NOW / 1000) + (options.priceOffset ?? 0n);
      return ABI.encode(["uint80", "int256", "uint256", "uint256", "uint80"],
        [2, 100_000_000, updated, updated, 2]);
    }
    if (data === route.call(ethers.MaxUint256)) {
      throw { data: ERRORS.encodeErrorResult("InsufficientProfit", [options.gross ?? 2_000_000n, ethers.MaxUint256]) };
    }
    return "0x";
  } };
  const signer = { async signTransaction(tx) {
    signed++;
    assert.equal(tx.chainId, config.profile.chainId);
    assert.equal(tx.to, EXECUTOR);
    if (options.haltAfterSign) fs.writeFileSync({ global: globalHalt, fleet: fleetHalt }[options.haltAfterSign] ?? localHalt, "Bearer fixture-private");
    if (options.corruptAfterSign) fs.writeFileSync(breakerFile, "{bad");
    return raw;
  } };
  const worker = mod.createKeeper({ config, rpc, executor, artifact, routes: [route], signer, stateRoot, globalHaltFile: fleetHalt, now: () => NOW });
  return { ...mod, worker, config, route, block, executor, rpc, calls, pendingFile, breakerFile, stateRoot, dir, localHalt, globalHalt, fleetHalt,
    hash, minedReceipt, setReceipt: (value) => { receipt = value; }, signed: () => signed };
}

test("Path C selects Morpho at the block being priced only when it covers the loan", async (t) => {
  const f = await fixture(t, { dry: true });
  const lender = A(20);
  const route = f.buildRoute(f.config.profile, cRoute, lender);
  for (const [balance, useMorpho] of [[1_000_000n, true], [999_999n, false]]) {
    const calls = [];
    const rpc = { async call(method, params) {
      if (method === "eth_call" && params[0].data.startsWith(sig("balanceOf(address)"))) {
        assert.equal(params[1], f.block.number);
        assert.equal(ABI.decode(["address"], "0x" + params[0].data.slice(10))[0], lender);
        return ABI.encode(["uint256"], [balance]);
      }
      if (method === "eth_call" && params[0].to === EXECUTOR) {
        calls.push(params[0].data);
        if (calls.length === 1) throw { data: ERRORS.encodeErrorResult("InsufficientProfit", [2_000_000n, ethers.MaxUint256]) };
      }
      return f.rpc.call(method, params);
    } };
    const result = await f.priceRoute({ rpc, config: f.config, route, executor: f.executor, block: f.block, fees: { maxFeePerGas: 2n } });
    assert.equal(result.status, "PROFITABLE_SIMULATION");
    const [, kind, flashLender] = ABI.decode(["uint256", "uint8", "address"], "0x" + calls[0].slice(10));
    assert.equal(kind, useMorpho ? 1n : 2n);
    assert.equal(flashLender, useMorpho ? lender : f.config.profile.aavePool);
  }
});

test("Path C re-prices once on the Aave flash when the Morpho flash reverts for another reason", async (t) => {
  const f = await fixture(t, { dry: true });
  const lender = A(20);
  const route = f.buildRoute(f.config.profile, cRoute, lender);
  const profit = { data: ERRORS.encodeErrorResult("InsufficientProfit", [2_000_000n, ethers.MaxUint256]) };
  const broken = { data: ERRORS.encodeErrorResult("Error", ["morpho flash unavailable"]) };
  const kindOf = (data) => ABI.decode(["uint256", "uint8", "address"], "0x" + data.slice(10));
  for (const [name, morpho, aave, expected] of [
    ["Morpho broken: Aave prices it", broken, profit, "PROFITABLE_SIMULATION"],
    ["Morpho prices no profit: no fallback", { data: ERRORS.encodeErrorResult("InsufficientProfit", [0n, ethers.MaxUint256]) }, profit, "NO_SIMULATED_PROFIT"],
    ["both broken: the Aave error surfaces", broken, broken, "REVERT_ERROR_STRING"],
  ]) {
    const kinds = [];
    const rpc = { async call(method, params) {
      if (method === "eth_call" && params[0].data.startsWith(sig("balanceOf(address)"))) return ABI.encode(["uint256"], [1_000_000n]);
      if (method === "eth_call" && params[0].to === EXECUTOR) {
        const [, kind] = kindOf(params[0].data);
        kinds.push(kind);
        if (kind === 1n) throw morpho;
        if (kinds.filter((k) => k === 2n).length === 1) throw aave;   // the MaxUint256 probe; the final simulation passes
      }
      return f.rpc.call(method, params);
    } };
    let result;
    try {
      result = await f.priceRoute({ rpc, config: f.config, route, executor: f.executor, block: f.block, fees: { maxFeePerGas: 2n } });
    } catch (err) {
      result = { status: f.errorCode(err) };
    }
    assert.equal(result.status, expected, name);
    assert.equal(kinds.filter((k) => k === 1n).length, 1, `${name}: Morpho is simulated once`);
    if (expected === "PROFITABLE_SIMULATION") {
      const [, kind, flashLender] = kindOf(result.transaction.data);
      assert.deepEqual([kind, flashLender], [2n, f.config.profile.aavePool], `${name}: the send uses the Aave flash`);
    }
    if (name.includes("no fallback")) assert.ok(!kinds.includes(2n), name);
  }
});

test("MORPHO=none disables a chain's Morpho lender without invalidating the chain", async () => {
  const { loadMultiChainConfig, getChainProfile } = await chains();
  const { buildRoute } = await keeper();
  const { chains: cfg } = loadMultiChainConfig({
    APEX_CHAIN_HYPEREVM_MORPHO: "none", APEX_CHAIN_XLAYER_MORPHO: " NONE ", APEX_CHAIN_FLARE_MORPHO: "not-an-address",
  });
  assert.equal(cfg.hyperevm.error, undefined);
  assert.equal(cfg.hyperevm.morpho, null);
  assert.equal(cfg.xlayer.morpho, null);
  assert.equal(cfg.flare.error, "CHAIN_CONFIG_INVALID");
  assert.equal(loadMultiChainConfig({}).chains.hyperevm.morpho, getChainProfile("hyperevm").morpho, "unset keeps the profile's lender");
  assert.equal(loadMultiChainConfig({ APEX_CHAIN_HYPEREVM_MORPHO: A(20).toLowerCase() }).chains.hyperevm.morpho, A(20));
  const route = buildRoute(cfg.hyperevm.profile, cRoute, cfg.hyperevm.morpho);
  assert.equal(route.morpho, null);
  assert.deepEqual(route.targets, [cfg.hyperevm.profile.aavePool], "Path C targets only the Aave pool");
  assert.throws(() => buildRoute(cfg.hyperevm.profile, { path: "A", loanToken: TOKEN, amountIn: "1", profitUsdFeed: FEED, steps: [] }, null));
});

test("a dead process's claim is removed so its PID can never lock the keeper out; a live claim blocks", async (t) => {
  const f = await fixture(t, { dry: true });
  const dead = path.join(f.dir, "keeper.lock.2147483647.0f0e0d0c-0b0a-4908-8706-050403020100");
  fs.writeFileSync(dead, "");
  assert.equal((await f.worker.tick()).status, "PROFITABLE_SIMULATION");
  assert.ok(!fs.existsSync(dead), "the dead claim is gone");
  const live = path.join(f.dir, `keeper.lock.${process.pid}.0f0e0d0c-0b0a-4908-8706-050403020101`);
  fs.writeFileSync(live, "");
  assert.equal((await f.worker.tick()).status, "KEEPER_LOCK_PRESENT");
  assert.ok(fs.existsSync(live), "a live claim is never removed");
  assert.deepEqual(fs.readdirSync(f.dir).filter((n) => n.startsWith("keeper.lock")), [path.basename(live)], "this tick's own claim was released");
});

test("a stale keeper PID is reclaimed while a live PID blocks the tick", async (t) => {
  const f = await fixture(t, { dry: true });
  const lock = path.join(f.dir, "keeper.lock");
  fs.writeFileSync(lock, String(process.pid));
  assert.equal((await f.worker.tick()).status, "KEEPER_LOCK_PRESENT");
  fs.writeFileSync(lock, "2147483647");
  assert.equal((await f.worker.tick()).status, "PROFITABLE_SIMULATION");
  assert.ok(!fs.existsSync(lock));
});

test("a dropped transaction is cleared after the grace period only when its nonce is free", async (t) => {
  const options = {};
  const f = await fixture(t, options);
  assert.equal((await f.worker.tick()).status, "PENDING_TX_UNRECONCILED");
  const record = JSON.parse(fs.readFileSync(f.pendingFile, "utf8"));
  record.signedAtMs = NOW - 61_000;
  fs.writeFileSync(f.pendingFile, JSON.stringify(record));
  options.pendingNonce = "0x2";
  assert.equal((await f.worker.tick()).status, "PENDING_TX_UNRECONCILED");
  options.pendingNonce = "0x1";
  assert.equal((await f.worker.tick()).status, "PENDING_TX_DROPPED");
  assert.ok(!fs.existsSync(f.pendingFile));
  assert.equal(f.signed(), 1);
  assert.equal(f.calls.filter(([method]) => method === "eth_sendRawTransaction").length, 1);
});

test("an advanced nonce without a receipt charges the worst case once before clearing", async (t) => {
  const options = {};
  const f = await fixture(t, options);
  await f.worker.tick();
  const record = JSON.parse(fs.readFileSync(f.pendingFile, "utf8"));
  record.signedAtMs = NOW - 61_000;
  fs.writeFileSync(f.pendingFile, JSON.stringify(record));
  options.latestNonce = "0x2";
  assert.equal((await f.worker.tick()).status, "RECONCILED_NONCE_ADVANCED");
  const charges = JSON.parse(fs.readFileSync(f.breakerFile, "utf8"));
  assert.equal(BigInt(charges.dailyGasWei), BigInt(record.gasLimit) * BigInt(record.maxFeePerGas));
  assert.deepEqual(charges.chargedTx, [f.hash]);
  assert.ok(!fs.existsSync(f.pendingFile));
});

test("a nonce past a transaction the node still knows waits for its receipt, so a lagging revert is charged as a revert", async (t) => {
  const options = {};
  const f = await fixture(t, options);
  assert.equal((await f.worker.tick()).status, "PENDING_TX_UNRECONCILED");
  const record = JSON.parse(fs.readFileSync(f.pendingFile, "utf8"));
  record.signedAtMs = NOW - 61_000;
  fs.writeFileSync(f.pendingFile, JSON.stringify(record));
  options.latestNonce = "0x2";
  options.pendingTx = { hash: f.hash, blockNumber: "0x4" };          // mined; its receipt is not indexed yet
  assert.equal((await f.worker.tick()).status, "PENDING_TX_UNRECONCILED");
  assert.ok(fs.existsSync(f.pendingFile), "never RECONCILED_NONCE_ADVANCED while the node knows the transaction");
  assert.deepEqual(JSON.parse(fs.readFileSync(f.breakerFile, "utf8")).chargedTx, []);
  f.setReceipt({ ...f.minedReceipt, status: "0x0" });
  assert.equal((await f.worker.tick()).status, "TX_REVERTED_ONCHAIN");
  const breaker = JSON.parse(fs.readFileSync(f.breakerFile, "utf8"));
  assert.equal(breaker.consecutiveReverts, 1, "the revert reaches the breaker");
  assert.equal(breaker.revertWindow.length, 1);
  assert.deepEqual(breaker.chargedTx, [f.hash]);
  assert.ok(!fs.existsSync(f.pendingFile));
});

test("multichain reloads a route file each tick and accepts a discovery hook", async (t) => {
  const f = await fixture(t, { dry: true });
  const routesFile = path.join(f.dir, "routes.json");
  const args = { rpc: f.rpc, executor: f.executor, artifact, stateRoot: f.stateRoot, now: () => NOW };
  const worker = f.createKeeper({ ...args, config: { ...f.config, routesFile } });
  fs.writeFileSync(routesFile, "[]");
  assert.equal((await worker.tick()).status, "NO_ROUTES_CONFIGURED");
  fs.writeFileSync(routesFile, JSON.stringify([cRoute]));
  assert.equal((await worker.tick()).status, "PROFITABLE_SIMULATION");
  let reads = 0;
  const hook = f.createKeeper({ ...args, config: f.config, routeProviderFn: async ({ block }) => {
    assert.equal(block.number, f.block.number);
    return ++reads === 1 ? [] : [cRoute];
  } });
  assert.equal((await hook.tick()).status, "NO_ROUTES_CONFIGURED");
  assert.equal((await hook.tick()).status, "PROFITABLE_SIMULATION");
  assert.equal(f.signed(), 0);
});

test("startup verifies the pinned runtime hash, operator and treasury", async (t) => {
  const f = await fixture(t);
  assert.deepEqual(await f.verifyExecutor(f.rpc, f.config, artifact), f.executor);
});

for (const [name, options, code] of [
  ["drifted executor runtime", { code: "0x6002" }, "EXECUTOR_CODE_MISMATCH"],
  ["missing executor runtime", { code: "0x" }, "EXECUTOR_CODE_MISMATCH"],
  ["wrong treasury", { [sig("treasury()")]: ["address", A(90)] }, "TREASURY_MISMATCH"],
  ["paused executor", { [sig("paused()")]: ["bool", true] }, "EXECUTOR_PAUSED"],
  ["wrong operator", { [sig("operator()")]: ["address", A(90)] }, "OPERATOR_MISMATCH"],
]) {
  test(`startup rejects ${name}`, async (t) => {
    const f = await fixture(t, options);
    await assert.rejects(f.verifyExecutor(f.rpc, f.config, artifact), { message: code });
  });
}

test("Plasma rejects DEX arbitrage routes before making a scan request", async (t) => {
  const f = await fixture(t);
  assert.equal(f.routeAllowed(f.config.profile, "D"), false);
  assert.throws(() => f.buildRoute(f.config.profile, { path: "D" }), { message: "PATH_NOT_ALLOWED" });
  await assert.rejects(f.priceRoute({ rpc: f.rpc, config: f.config, route: { path: "D" }, block: f.block }),
    { message: "PATH_NOT_ALLOWED" });
  assert.deepEqual(f.calls, []);
});

test("Flare Path D encodes the sealed selector and Algebra step", async () => {
  const { getChainProfile } = await chains();
  const { buildRoute } = await keeper();
  const route = buildRoute(getChainProfile("flare"), {
    path: "D", pool: A(10), zeroForOne: true, borrowToken: A(11), repayToken: A(12), amountOut: "1000",
    profitUsdFeed: FEED, steps: [{ kind: 2, target: A(13), tokenIn: A(11), tokenOut: A(12), zeroForOne: true }],
  });
  const plan = "(uint256,(uint8,address,address,address,bool,uint160,bytes)[])";
  const args = ["address", "bool", "uint256", "address", "address", plan];
  const data = route.call(5n);
  assert.equal(data.slice(0, 10), sig(`executeV3FlashArb(${args.join(",")})`));
  const decoded = ABI.decode(args, "0x" + data.slice(10));
  assert.equal(decoded[5][1][0][0], 2n);
  assert.deepEqual(route.targets, [A(10), A(13)]);
});

for (const name of ["xlayer", "flare", "robinhood", "arc"]) {
  test(`${name} Path E encodes a Morpho liquidation sized by repaid shares`, async () => {
    const { getChainProfile } = await chains();
    const { buildRoute } = await keeper();
    const route = buildRoute(getChainProfile(name), {
      path: "E", morpho: A(10), loanToken: A(11), collateralToken: A(12), oracle: A(13), irm: A(14),
      lltv: "800000000000000000", borrower: BORROWER, repaidShares: "100", profitUsdFeed: FEED,
      steps: [{ kind: 1, target: A(15), tokenIn: A(12), tokenOut: A(11), zeroForOne: true }],
    });
    const args = ["address", "(address,address,address,address,uint256)", "address", "uint256", "uint256",
      "(uint256,(uint8,address,address,address,bool,uint160,bytes)[])"];
    const data = route.call(7n);
    assert.equal(data.slice(0, 10), sig(`executeMorphoLiquidation(${args.join(",")})`));
    const decoded = ABI.decode(args, "0x" + data.slice(10));
    assert.equal(decoded[3], 0n);
    assert.equal(decoded[4], 100n);
    assert.equal(decoded[5][0], 7n);
  });
}

for (const [name, options, code] of [
  ["health factor exactly 1", { hf: UNIT }, "BORROWER_NOT_LIQUIDATABLE"],
  ["no outstanding debt", { debt: 0n }, "BORROWER_NOT_LIQUIDATABLE"],
  ["unprofitable after gas", { gross: 1_000_000n }, "NET_PROFIT_BELOW_THRESHOLD"],
  ["below the floor after reserving gas", { balance: UNIT }, "NATIVE_GAS_FLOOR"],
  ["stale oracle rounds", { priceOffset: -3601n }, "PRICE_UNVERIFIED"],
  ["future oracle rounds", { priceOffset: 1n }, "PRICE_UNVERIFIED"],
  ["stale head", { headOffset: -31n }, "HEAD_STALE"],
  ["unexpected pending nonce", { pendingNonce: "0x2" }, "PENDING_NONCE"],
  ["RPC changes chains after startup", { chainId: "0x1" }, "RPC_CHAIN_CHANGED"],
]) {
  test(`Plasma refuses to sign with ${name}`, async (t) => {
    const f = await fixture(t, options);
    assert.equal((await f.worker.tick()).status, code);
    assert.equal(f.signed(), 0);
    assert.ok(!f.calls.some(([method]) => method === "eth_sendRawTransaction"));
  });
}

test("dry run flags an underwater and profitable borrower without signing or broadcasting", async (t) => {
  const f = await fixture(t, { dry: true });
  const result = await f.worker.tick();
  assert.equal(result.status, "PROFITABLE_SIMULATION");
  assert.equal(result.mode, "DRY_RUN_MULTICHAIN");
  assert.equal(result.routeIndex, 0);
  assert.equal(result.path, "C");
  assert.equal(f.signed(), 0);
  assert.ok(!f.calls.some(([method]) => method === "eth_sendRawTransaction"));
  assert.ok(!fs.existsSync(f.breakerFile));
});

test("virtual pricing supplies state overrides for the executor probe and gas estimate only", async (t) => {
  const f = await fixture(t, { dry: true });
  const overrides = { [EXECUTOR]: { code: CODE } };
  const result = await f.priceRoute({ rpc: f.rpc, config: f.config, route: f.route, block: f.block,
    executor: { ...f.executor, overrides }, fees: { maxFeePerGas: 2n } });
  assert.equal(result.status, "PROFITABLE_SIMULATION");
  const estimates = f.calls.filter(([method]) => method === "eth_estimateGas");
  assert.equal(estimates.length, 1);
  assert.equal(estimates[0][1][2], overrides);
  const calls = f.calls.filter(([method, params]) => method === "eth_call" && params[0].to === EXECUTOR);
  assert.equal(calls.length, 2);
  assert.ok(calls.every(([, params]) => params[2] === overrides));
});

for (const scope of ["fleet", "global", "local"]) {
  test(`${scope} HALT blocks before scan and does not leak its contents`, async (t) => {
    const f = await fixture(t);
    fs.writeFileSync({ fleet: f.fleetHalt, global: f.globalHalt }[scope] ?? f.localHalt, "Bearer fixture-private");
    assert.equal((await f.worker.tick()).status, "HALT_FILE_PRESENT");
    assert.deepEqual(f.calls, []);
    assert.doesNotMatch(fs.readFileSync(path.join(f.dir, "events.jsonl"), "utf8"), /fixture-private/);
  });

  test(`${scope} HALT set during signing prevents broadcast`, async (t) => {
    const f = await fixture(t, { haltAfterSign: scope });
    assert.equal((await f.worker.tick()).status, "POST_SIGN_GATE_CLOSED");
    assert.equal(f.signed(), 1);
    assert.ok(!f.calls.some(([method]) => method === "eth_sendRawTransaction"));
    assert.ok(!fs.existsSync(f.pendingFile));
  });
}

test("breaker corruption after signing blocks broadcast and preserves evidence", async (t) => {
  const f = await fixture(t, { corruptAfterSign: true });
  assert.equal((await f.worker.tick()).status, "POST_SIGN_GATE_CLOSED");
  assert.equal(fs.readFileSync(f.breakerFile, "utf8"), "{bad");
  assert.ok(!f.calls.some(([method]) => method === "eth_sendRawTransaction"));
});

test("pending journal is on disk before broadcast and recovery accounts once by transaction hash", async (t) => {
  const f = await fixture(t);
  assert.equal((await f.worker.tick()).status, "PENDING_TX_UNRECONCILED");
  const journal = fs.readFileSync(f.pendingFile, "utf8");
  assert.equal(JSON.parse(journal).hash, f.hash);
  assert.equal((await f.worker.tick()).status, "PENDING_TX_UNRECONCILED");
  assert.equal(f.signed(), 1);
  fs.writeFileSync(f.globalHalt, "");
  fs.writeFileSync(f.fleetHalt, "");                                  // receipt recovery still runs while halted
  f.setReceipt(f.minedReceipt);
  assert.equal((await f.worker.tick()).status, "TX_MINED_SUCCESS");
  assert.ok(!fs.existsSync(f.pendingFile));
  const charge = JSON.parse(fs.readFileSync(f.breakerFile, "utf8"));
  assert.equal(charge.dailyGasWei, "21000");
  assert.deepEqual(charge.chargedTx, [f.hash]);
  fs.writeFileSync(f.pendingFile, journal); // crash after charging, before clearing the journal
  assert.equal((await f.worker.tick()).status, "TX_MINED_SUCCESS");
  assert.deepEqual(JSON.parse(fs.readFileSync(f.breakerFile, "utf8")), charge);
  assert.ok(!fs.existsSync(f.pendingFile));
});

test("ambiguous broadcast retains the journal and never resubmits the signed bytes", async (t) => {
  const f = await fixture(t, { sendError: new Error('{"authorization":"Bearer fixture-private"}') });
  assert.equal((await f.worker.tick()).status, "SEND_RESULT_UNKNOWN");
  assert.equal((await f.worker.tick()).status, "PENDING_TX_UNRECONCILED");
  assert.equal(f.calls.filter(([method]) => method === "eth_sendRawTransaction").length, 1);
  assert.doesNotMatch(fs.readFileSync(path.join(f.dir, "events.jsonl"), "utf8"), /fixture-private/);
});

for (const [name, data] of [
  ["different hash", { transactionHash: ethers.id("another transaction") }],
  ["zero block", { blockNumber: "0x0" }],
  ["zero gas used", { gasUsed: "0x0" }],
  ["invalid status", { status: "0x2" }],
  ["gas used above signed limit", { gasUsed: "0x10000" }],
  ["effective gas price above signed cap", { effectiveGasPrice: "0x3" }],
]) {
  test(`receipt with ${name} leaves the pending record uncharged`, async (t) => {
    const f = await fixture(t);
    f.setReceipt({ ...f.minedReceipt, ...data });
    assert.equal((await f.worker.tick()).status, "RECEIPT_INVALID");
    assert.ok(fs.existsSync(f.pendingFile));
    assert.deepEqual(JSON.parse(fs.readFileSync(f.breakerFile, "utf8")).chargedTx, []);
  });
}

test("reverted mined receipt charges the breaker before clearing the journal", async (t) => {
  const f = await fixture(t);
  f.setReceipt({ ...f.minedReceipt, status: "0x0" });
  assert.equal((await f.worker.tick()).status, "TX_REVERTED_ONCHAIN");
  assert.ok(!fs.existsSync(f.pendingFile));
  const breaker = JSON.parse(fs.readFileSync(f.breakerFile, "utf8"));
  assert.equal(breaker.consecutiveReverts, 1);
  assert.ok(breaker.revertWindow[0].usd > 0 && breaker.revertWindow[0].usd < 0.01);
});

test("a receipt cannot clear a journal when the breaker charge cannot be persisted", async (t) => {
  const f = await fixture(t);
  assert.equal((await f.worker.tick()).status, "PENDING_TX_UNRECONCILED");
  fs.mkdirSync(f.breakerFile + ".tmp");
  f.setReceipt(f.minedReceipt);
  assert.equal((await f.worker.tick()).status, "CHARGE_NOT_PERSISTED");
  assert.ok(fs.existsSync(f.pendingFile));
});

test("state writes rotate events and replace status with parseable JSON", async (t) => {
  const f = await fixture(t, { dry: true });
  const eventFile = path.join(f.dir, "events.jsonl");
  fs.writeFileSync(eventFile, "x".repeat(1_000_000));
  await f.worker.tick();
  assert.equal(fs.statSync(eventFile + ".1").size, 1_000_000);
  assert.deepEqual(JSON.parse(fs.readFileSync(eventFile, "utf8")),
    JSON.parse(fs.readFileSync(path.join(f.dir, "keeper_status.json"), "utf8")));
});

test("error codes never carry message text, arbitrary selectors or Panic arguments", async () => {
  const { errorCode } = await keeper();
  const leak = '{"key":"some-private-value","authorization":"Bearer short-secret"}';
  assert.equal(errorCode({ data: ERRORS.encodeErrorResult("Error", [leak]) }), "REVERT_ERROR_STRING");
  assert.equal(errorCode({ data: ethers.id(leak) }), "REVERT_UNKNOWN");
  assert.equal(errorCode({ message: leak }), "RPC_ERROR");
  assert.equal(errorCode({ message: ERRORS.encodeErrorResult("Panic", [0x11]) }), "RPC_ERROR");
  assert.equal(errorCode({ data: ERRORS.encodeErrorResult("Panic", [ethers.MaxUint256]) }), "REVERT_PANIC_UNKNOWN");
  for (const code of [0x00, 0x01, 0x11, 0x12, 0x21, 0x22, 0x31, 0x32, 0x41, 0x51]) {
    assert.equal(errorCode({ data: ERRORS.encodeErrorResult("Panic", [code]) }),
      `REVERT_PANIC_0x${code.toString(16).padStart(2, "0")}`);
  }
});

test("preflight reports all seven chains with the CLI default disarmed", () => {
  const cli = fileURLToPath(new URL("../../multichain_evm_keeper.mjs", import.meta.url));
  const env = { ...process.env, APEX_MULTICHAIN_LIVE_ARMED: "0" };
  for (const [name] of profiles) env[`APEX_CHAIN_${name.toUpperCase()}_RPC_URLS`] = " ";
  const result = spawnSync(process.execPath, [cli, "--preflight"], { env, encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
  const rows = result.stdout.trim().split(/\r?\n/).map((line) => JSON.parse(line));
  assert.deepEqual(rows.map((row) => row.chain), profiles.map(([name]) => name));
  assert.ok(rows.every((row) => row.mode === "DRY_RUN_MULTICHAIN" && row.verifiedRpcCount === 0));
});

test("all 28 files are sealed against the unchanged creation bytecode", async () => {
  const { SEALED_BYTECODE_SHA256 } = await chains();
  const { SEALED_FILES, verifyLaunchLock, buildLockManifest } = await import("../../verify_launch_lock.mjs");
  const { executorArtifact } = await import("../helpers.mjs");
  const compiled = executorArtifact();
  assert.equal(compiled.bytecodeSha256, SEALED_BYTECODE_SHA256);
  const lock = buildLockManifest();
  assert.equal(lock.expectedBytecodeSha256, "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642");
  assert.equal(SEALED_FILES.length, 28);
  for (const module of ["chains", "multichain_evm_keeper"]) assert.ok(SEALED_FILES.includes(`mev_bot/${module}.mjs`));
  const checked = verifyLaunchLock({ requireArtifact: true });
  assert.equal(checked.ok, true, checked.errors.join("; "));
  assert.equal(checked.checkedFiles, 28);
});
