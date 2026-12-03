import { createHash, randomUUID } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import dotenv from "dotenv";
import { ethers } from "ethers";
import {
  ROOT, KIT_DIR, makeRpc, makeFailoverRpc, loadArtifact, redactUrl, sanitizeLogText,
  createCoalescedRunner, sleep, revertDataOf,
} from "./hyperevm_common.mjs";
import { Breaker, feePlan, virtualExecutorOverrides } from "./keeper_engine.mjs";
import { felixErrorCode, isValidMinedReceipt, STANDARD_PANIC_CODES } from "./felix_cdp_keeper.mjs";
import { assertLaunchLockIntact } from "./verify_launch_lock.mjs";
import {
  CHAIN_PROFILES, getChainProfile, loadMultiChainConfig, PASSIVE_CRASH_WATCHDOG,
  SEALED_BYTECODE_SHA256, address, uint,
} from "./chains.mjs";

export const DRY_RUN_MULTICHAIN = "DRY_RUN_MULTICHAIN";
const STATE_ROOT = path.join(ROOT, "state", "paper", "mev_bot");
const GLOBAL_HALT_FILE = path.join(ROOT, "state", "paper", "GLOBAL_HALT");   // the fleet kill switch
const SEALED_RUNTIME_KECCAK = "0c6a4be33d243efd3272974b39e2ec89901527153537d27e2029365728ea27f0";
const UNIT = 10n ** 18n;
const MAX_HEAD_AGE_S = 30n;
const PENDING_SCHEMA = "APEX_MULTICHAIN_PENDING_V1";
const PENDING_DROP_GRACE_MS = 60_000;
const FLASH_MORPHO = 1;
const FLASH_AAVE = 2;
const HASH = /^0x[0-9a-f]{64}$/i;
const RPC_OPTIONS = { timeoutMs: 4000, retries: 0, userAgent: "APEX-MEV/2.5" };
const STEP = "(uint8 kind,address target,address tokenIn,address tokenOut,bool zeroForOne,uint160 sqrtPriceLimitX96,bytes callData)";
const PLAN = `(uint256 minProfit,${STEP}[] steps)`;
const EXECUTOR = new ethers.Interface([
  "function operator() view returns (address)",
  "function paused() view returns (bool)",
  "function treasury() view returns (address)",
  `function executeMorphoFlashArb(address morpho,address asset,uint256 amount,${PLAN})`,
  `function executeAaveLiquidation((uint8 flashKind,address flashLender,address aavePool,address collateralAsset,address debtAsset,address borrower,uint256 debtToCover,uint256 minProfit,${STEP}[] swapBackSteps))`,
  `function executeV3FlashArb(address pool,bool zeroForOne,uint256 amountOut,address borrowToken,address repayToken,${PLAN})`,
  `function executeMorphoLiquidation(address morpho,(address loanToken,address collateralToken,address oracle,address irm,uint256 lltv),address borrower,uint256 seizedAssets,uint256 repaidShares,${PLAN})`,
  "error InsufficientProfit(uint256 actualProfit,uint256 minProfit)",
  "error TargetNotWhitelisted(address target)",
  "error IsPaused()",
  "error Unauthorized()",
  "error InvalidCallback(address caller)",
  "error BadStepChain(uint256 stepIndex)",
  "error SwapStepFailed(uint256 stepIndex)",
  "error NothingSeized()",
]);
const READ = new ethers.Interface([
  "function getUserAccountData(address) view returns (uint256,uint256,uint256,uint256,uint256,uint256)",
  "function decimals() view returns (uint8)",
  "function balanceOf(address) view returns (uint256)",
  "function latestRoundData() view returns (uint80,int256,uint256,uint256,uint80)",
]);

class KeeperError extends Error {}
function requireThat(condition, code) {
  if (!condition) throw new KeeperError(code);
}

function quantity(value) {
  requireThat(typeof value === "string" && /^0x(?:0|[1-9a-f][0-9a-f]{0,63})$/i.test(value), "RPC_BAD_QUANTITY");
  return BigInt(value);
}

function structuredRevert(err) {
  // Keep the existing extractor's structured shapes but never interpret hex embedded in message text.
  let source = err;
  for (let depth = 0; source && depth < 6; depth++) {
    for (const data of [source.data, source.data?.data, source.info?.error?.data, source.error?.data]) {
      if (typeof data === "string" && data.length <= 8192 && /^0x(?:[0-9a-f]{2}){4,}$/i.test(data)) {
        return revertDataOf({ data });
      }
    }
    source = source.error || source.info?.error || source.cause;
  }
  return null;
}

export function errorCode(err) {
  if (err instanceof KeeperError) return err.message;
  const data = structuredRevert(err);
  if (!data) return felixErrorCode(err);
  try {
    const parsed = EXECUTOR.parseError(data);
    if (parsed?.name === "Error") return "REVERT_ERROR_STRING";
    if (parsed?.name === "Panic") {
      const code = Number(parsed.args[0]);
      return STANDARD_PANIC_CODES.includes(code) ? `REVERT_PANIC_0x${code.toString(16).padStart(2, "0")}` : "REVERT_PANIC_UNKNOWN";
    }
    if (parsed) return `REVERT_${parsed.name}`;
  } catch {
    // ABI decoding failures carry only a fixed code.
  }
  return "REVERT_UNKNOWN";
}

export async function verifyRpcEndpoints(urls, chainId, factory = makeRpc) {
  const checks = await Promise.all(urls.map(async (url) => {
    try {
      return quantity(await factory(url, RPC_OPTIONS).call("eth_chainId", [])) === BigInt(chainId);
    } catch {
      return false;
    }
  }));
  return urls.filter((_url, index) => checks[index]);
}

function checkedArtifact() {
  const artifact = loadArtifact();
  requireThat(artifact, "ARTIFACT_MISSING");
  const creationHash = createHash("sha256").update(artifact.bytecode).digest("hex");
  const runtimeHash = ethers.keccak256(artifact.deployedBytecode);
  requireThat(creationHash === SEALED_BYTECODE_SHA256 &&
    runtimeHash === artifact.deployedBytecodeKeccak && runtimeHash.slice(2) === SEALED_RUNTIME_KECCAK, "ARTIFACT_MISMATCH");
  return artifact;
}

async function read(rpc, to, iface, fn, args = [], tag = "latest") {
  const raw = await rpc.call("eth_call", [{ to, data: iface.encodeFunctionData(fn, args) }, tag]);
  return iface.decodeFunctionResult(fn, raw);
}

export async function verifyExecutor(rpc, config, artifact, tag = "latest") {
  const { executor, treasury, operator } = config;
  requireThat(treasury, "TREASURY_REQUIRED");
  const code = await rpc.call("eth_getCode", [executor, tag]);
  requireThat(typeof code === "string" && /^0x(?:[0-9a-f]{2})+$/i.test(code) &&
    ethers.keccak256(code) === artifact.deployedBytecodeKeccak, "EXECUTOR_CODE_MISMATCH");
  const [[currentOperator], [paused], [currentTreasury]] = await Promise.all(
    ["operator", "paused", "treasury"].map((fn) => read(rpc, executor, EXECUTOR, fn, [], tag)),
  );
  requireThat(currentOperator !== ethers.ZeroAddress && (!operator || currentOperator === operator), "OPERATOR_MISMATCH");
  requireThat(!paused, "EXECUTOR_PAUSED");
  requireThat(currentTreasury === treasury, "TREASURY_MISMATCH");
  return { address: executor, from: currentOperator };
}

function positiveUint(value) {
  const amount = uint(value);
  requireThat(amount > 0n, "ROUTE_CONFIG_INVALID");
  return amount;
}

function poolStep(raw) {
  if (raw?.kind === 3) {
    requireThat(typeof raw.callData === "string" && /^0x[0-9a-f]{8}(?:[0-9a-f]{2}){0,16384}$/i.test(raw.callData), "ROUTE_CONFIG_INVALID");
    return [3, address(raw.target), address(raw.tokenIn), address(raw.tokenOut), false, 0n, raw.callData];
  }
  requireThat(raw && [1, 2].includes(raw.kind) && typeof raw.zeroForOne === "boolean", "ROUTE_CONFIG_INVALID");
  return [raw.kind, address(raw.target), address(raw.tokenIn), address(raw.tokenOut), raw.zeroForOne, 0n, "0x"];
}

export function routeAllowed(profile, routePath) {
  return profile.paths.includes(routePath) && (profile.mode !== PASSIVE_CRASH_WATCHDOG || routePath === "C");
}

export function buildRoute(profile, raw, morpho = profile.morpho ?? null) {
  requireThat(raw && routeAllowed(profile, raw.path), "PATH_NOT_ALLOWED");
  requireThat(Array.isArray(raw.steps) && raw.steps.length <= 4, "ROUTE_CONFIG_INVALID");
  const steps = raw.steps.map(poolStep);
  const targets = steps.map((step) => step[1]);
  const profitUsdFeed = address(raw.profitUsdFeed);
  if (raw.path === "A") {
    const lender = address(raw.morpho ?? morpho);
    const profitToken = address(raw.loanToken);
    const amount = positiveUint(raw.amountIn);
    return { path: "A", targets: [lender, ...targets], profitToken, profitUsdFeed,
      call: (minProfit) => EXECUTOR.encodeFunctionData("executeMorphoFlashArb", [lender, profitToken, amount, [minProfit, steps]]) };
  }
  if (raw.path === "C") {
    const pool = profile.aavePool;
    const collateral = address(raw.collateralAsset);
    const profitToken = address(raw.debtAsset);
    const borrower = address(raw.borrower);
    const debt = positiveUint(raw.debtToCover);
    return { path: "C", targets: [pool, ...(morpho ? [morpho] : []), ...targets], profitToken, profitUsdFeed, borrower, debt, morpho,
      call: (minProfit, useMorpho = false) => EXECUTOR.encodeFunctionData("executeAaveLiquidation",
        [[useMorpho ? FLASH_MORPHO : FLASH_AAVE, useMorpho ? morpho : pool, pool, collateral, profitToken, borrower, debt, minProfit, steps]]) };
  }
  if (raw.path === "D") {
    const pool = address(raw.pool);
    const borrowToken = address(raw.borrowToken);
    const profitToken = address(raw.repayToken);
    const amountOut = positiveUint(raw.amountOut);
    requireThat(typeof raw.zeroForOne === "boolean", "ROUTE_CONFIG_INVALID");
    return { path: "D", targets: [pool, ...targets], profitToken, profitUsdFeed,
      call: (minProfit) => EXECUTOR.encodeFunctionData("executeV3FlashArb",
        [pool, raw.zeroForOne, amountOut, borrowToken, profitToken, [minProfit, steps]]) };
  }
  const lender = address(raw.morpho);
  const profitToken = address(raw.loanToken);
  const market = [profitToken, address(raw.collateralToken), address(raw.oracle), address(raw.irm), positiveUint(raw.lltv)];
  const borrower = address(raw.borrower);
  const shares = positiveUint(raw.repaidShares);
  return { path: "E", targets: [lender, ...targets], profitToken, profitUsdFeed,
    call: (minProfit) => EXECUTOR.encodeFunctionData("executeMorphoLiquidation",
      [lender, market, borrower, 0n, shares, [minProfit, steps]]) };
}

async function usdPrice(rpc, feed, tag, timestamp) {
  const [[round, answer, , updatedAt, answeredInRound], [decimals]] = await Promise.all([
    read(rpc, feed, READ, "latestRoundData", [], tag),
    read(rpc, feed, READ, "decimals", [], tag),
  ]);
  requireThat(decimals <= 18n && round > 0n && answer > 0n && updatedAt > 0n && updatedAt <= timestamp &&
    timestamp - updatedAt <= 3600n && answeredInRound >= round, "PRICE_UNVERIFIED");
  const price = answer * 10n ** (18n - decimals);
  requireThat(price <= ethers.MaxUint256, "PRICE_UNVERIFIED");
  return price;
}

export async function priceRoute({ rpc, config, route, executor, block, fees }) {
  const tag = block.number;
  const timestamp = quantity(block.timestamp);
  requireThat(routeAllowed(config.profile, route.path), "PATH_NOT_ALLOWED");
  let useMorpho = false;
  if (route.path === "C") {
    const [, debt, , , , hf] = await read(rpc, config.profile.aavePool, READ, "getUserAccountData", [route.borrower], tag);
    if (debt === 0n || hf >= UNIT) return { status: "BORROWER_NOT_LIQUIDATABLE" };
    if (route.morpho) {
      const [balance] = await read(rpc, route.profitToken, READ, "balanceOf", [route.morpho], tag);
      useMorpho = balance >= route.debt;
    }
  }
  const tx = (minimum) => ({ from: executor.from, to: executor.address, data: route.call(minimum, useMorpho) });
  const args = (transaction, blockTag) => [transaction, blockTag, ...(executor.overrides ? [executor.overrides] : [])];
  // The gross profit: the executor's InsufficientProfit(actual, MaxUint256) revert at the priced block.
  const probeGross = async () => {
    try {
      await rpc.call("eth_call", args(tx(ethers.MaxUint256), tag));
      return { gross: undefined };
    } catch (err) {
      const data = structuredRevert(err);
      const parsed = data?.startsWith(EXECUTOR.getError("InsufficientProfit").selector) && data.length === 138
        ? EXECUTOR.parseError(data) : null;
      if (parsed?.name !== "InsufficientProfit" || parsed.args.minProfit !== ethers.MaxUint256) return { err };
      return { gross: parsed.args.actualProfit };
    }
  };
  let probe = await probeGross();
  if (probe.err && useMorpho) {
    // The fee-free Morpho flash failed for another reason: price (and send) the Aave flash instead, once.
    useMorpho = false;
    probe = await probeGross();
  }
  if (probe.err) throw probe.err;
  const gross = probe.gross;
  if (!gross) return { status: "NO_SIMULATED_PROFIT" };
  const [estimated, [decimals], nativeUsd, profitUsd] = await Promise.all([
    rpc.call("eth_estimateGas", args(tx(1n), tag)).then(quantity),
    read(rpc, route.profitToken, READ, "decimals", [], tag),
    usdPrice(rpc, config.nativeUsdFeed, tag, timestamp),
    usdPrice(rpc, route.profitUsdFeed, tag, timestamp),
  ]);
  const gasLimit = (estimated * 12n + 9n) / 10n;
  requireThat(decimals <= 36n && estimated >= 21_000n && gasLimit <= quantity(block.gasLimit), "GAS_ESTIMATE_INVALID");
  const gasWei = gasLimit * fees.maxFeePerGas + config.rollupFeeWei;
  requireThat(gasWei > 0n && gasWei <= ethers.MaxUint256, "GAS_ESTIMATE_INVALID");
  const gasUsd = (gasWei * nativeUsd + UNIT - 1n) / UNIT;
  const minimum = ((config.minNetUsdE18 + gasUsd) * 10n ** decimals + profitUsd - 1n) / profitUsd;
  if (gross < minimum) return { status: "NET_PROFIT_BELOW_THRESHOLD" };
  const transaction = tx(minimum);
  requireThat(await rpc.call("eth_call", args(transaction, tag)) === "0x", "FINAL_SIMULATION_INVALID");
  return { status: "PROFITABLE_SIMULATION", transaction, gasLimit, gasWei, gross, minimum, nativeUsd };
}

function present(file) {
  try {
    fs.lstatSync(file);
    return true;
  } catch (err) {
    if (err.code === "ENOENT") return false;
    throw new KeeperError("STATE_PATH_UNREADABLE");
  }
}

function syncDirectory(dir) {
  // Node cannot open directories for fsync on Windows; file contents are flushed before publication.
  if (process.platform !== "win32") {
    const fd = fs.openSync(dir, "r");
    try { fs.fsyncSync(fd); } finally { fs.closeSync(fd); }
  }
}

function atomicJson(file, value, exclusive = false) {
  const temp = `${file}.${randomUUID()}.tmp`;
  try {
    const fd = fs.openSync(temp, "wx", 0o600);
    try {
      fs.writeFileSync(fd, JSON.stringify(value) + "\n");
      fs.fsyncSync(fd);
    } finally {
      fs.closeSync(fd);
    }
    if (exclusive) fs.linkSync(temp, file);
    else fs.renameSync(temp, file);
    syncDirectory(path.dirname(file));
  } finally {
    if (present(temp)) fs.unlinkSync(temp);
  }
}

function flushFile(file) {
  const fd = fs.openSync(file, "r+");
  try { fs.fsyncSync(fd); } finally { fs.closeSync(fd); }
  syncDirectory(path.dirname(file));
}

function pidActive(pid) {
  if (!/^\d{1,10}$/.test(pid) || Number(pid) <= 0 || Number(pid) > 0x7fffffff) return true;
  try { process.kill(Number(pid), 0); } catch (err) { return err.code !== "ESRCH"; }
  return true;
}

function configuredRoutes(config) {
  return config.routesFile ? JSON.parse(fs.readFileSync(config.routesFile, "utf8")) : config.routes;
}

function buildRoutes(config, raw) {
  requireThat(Array.isArray(raw) && raw.length <= 64, "ROUTE_CONFIG_INVALID");
  if (raw.length) {
    requireThat(config.nativeUsdFeed && config.minNetUsdE18 > 0n, "PRICE_CONFIG_REQUIRED");
    requireThat(!config.profile.rollup || config.rollupFeeWei > 0n, "ROLLUP_FEE_BUDGET_REQUIRED");
  }
  return raw.map((value) => buildRoute(config.profile, value, config.morpho));
}

export function createKeeper({ config, rpc, executor, artifact, routes = [], routeProviderFn = null,
  signer = null, stateRoot = STATE_ROOT, globalHaltFile = GLOBAL_HALT_FILE, now = Date.now }) {
  const dir = path.join(stateRoot, "chains", config.name);
  const haltFile = path.join(dir, "HALT");
  const pendingFile = path.join(dir, "pending_tx.json");
  const breakerFile = path.join(dir, "breaker_state.json");
  // the fleet GLOBAL_HALT, the mev_bot HALT and this chain's HALT each stop sending (present or unreadable = halted)
  const halted = () => present(globalHaltFile) || present(path.join(stateRoot, "HALT")) || present(haltFile);
  const mode = config.liveArmed ? "LIVE_ARMED_MULTICHAIN" : DRY_RUN_MULTICHAIN;

  function status(code, opportunity = {}) {
    fs.mkdirSync(dir, { recursive: true });
    const row = { chain: config.name, chainId: config.profile.chainId, mode, strategy: config.profile.mode,
      status: code, ...opportunity, updatedAtUtc: new Date(now()).toISOString() };
    atomicJson(path.join(dir, "keeper_status.json"), row);
    const events = path.join(dir, "events.jsonl");
    if (present(events) && fs.statSync(events).size >= 1_000_000) fs.renameSync(events, `${events}.1`);
    fs.appendFileSync(events, JSON.stringify(row) + "\n", { mode: 0o600 });
    return row;
  }

  async function reconcile(breaker) {
    let record;
    try { record = JSON.parse(fs.readFileSync(pendingFile, "utf8")); } catch {
      throw new KeeperError("PENDING_TX_UNREADABLE");
    }
    requireThat(record.schema === PENDING_SCHEMA && record.chainId === config.profile.chainId &&
      record.operator === executor.from && record.executor === executor.address &&
      typeof record.hash === "string" && HASH.test(record.hash), "PENDING_TX_CONTEXT_INVALID");
    const gasLimit = positiveUint(record.gasLimit);
    const maxFee = positiveUint(record.maxFeePerGas);
    const rollupFee = uint(record.rollupFeeWei);
    const nativeUsd = positiveUint(record.nativeUsdE18);
    const receipt = await rpc.call("eth_getTransactionReceipt", [record.hash]);
    let outcome;
    let gasWei = gasLimit * maxFee + rollupFee;
    if (receipt === null) {
      const recordedAt = record.signedAtMs ?? fs.statSync(pendingFile).mtimeMs;
      if (!Number.isFinite(recordedAt) || now() - recordedAt < PENDING_DROP_GRACE_MS) return "PENDING_TX_UNRECONCILED";
      const nonce = uint(record.nonce);
      const [tx, latest, pending] = await Promise.all([
        rpc.call("eth_getTransactionByHash", [record.hash]),
        rpc.call("eth_getTransactionCount", [executor.from, "latest"]).then(quantity),
        rpc.call("eth_getTransactionCount", [executor.from, "pending"]).then(quantity),
      ]);
      if (await rpc.call("eth_getTransactionReceipt", [record.hash]) !== null) return "PENDING_TX_UNRECONCILED";
      if (tx === null && latest === nonce && pending === nonce) {
        fs.unlinkSync(pendingFile);
        syncDirectory(dir);
        return "PENDING_TX_DROPPED";
      }
      // A node that still knows the transaction may have mined it without indexing the receipt yet (a revert must be
      // charged as one): only a nonce consumed by ANOTHER transaction reconciles without a receipt.
      if (tx !== null || latest <= nonce || pending < latest) return "PENDING_TX_UNRECONCILED";
      outcome = "RECONCILED_NONCE_ADVANCED";
    } else {
      requireThat(isValidMinedReceipt(receipt, record.hash), "RECEIPT_INVALID");
      const gasUsed = quantity(receipt.gasUsed);
      const gasPrice = receipt.effectiveGasPrice == null ? maxFee : quantity(receipt.effectiveGasPrice);
      requireThat(gasUsed <= gasLimit && gasPrice <= maxFee, "RECEIPT_INVALID");
      gasWei = gasUsed * (gasPrice || maxFee) + rollupFee;
      outcome = receipt.status === "0x1" ? "TX_MINED_SUCCESS" : "TX_REVERTED_ONCHAIN";
    }
    requireThat(breaker.verifyPersisted().ok, "BREAKER_STATE_UNVERIFIED");
    // Breaker calls its rolling USD price input hypeUsd for historical reasons.
    const charged = breaker.record({ status: outcome === "TX_MINED_SUCCESS" ? "EXECUTED_PROFIT_CAPTURED" : outcome,
      gasWei, txHash: record.hash, hypeUsd: Number(ethers.formatEther(nativeUsd)) });
    requireThat(charged.ok, "CHARGE_NOT_PERSISTED");
    flushFile(breakerFile);
    fs.unlinkSync(pendingFile);
    syncDirectory(dir);
    return outcome;
  }

  async function tick() {
    let lock;
    const claimName = `keeper.lock.${process.pid}.${randomUUID()}`;
    const claimPath = path.join(dir, claimName);
    let claimed = false;
    const lockFile = path.join(dir, "keeper.lock");
    try {
      fs.mkdirSync(dir, { recursive: true });
      fs.closeSync(fs.openSync(claimPath, "wx", 0o600));
      claimed = true;
      // Publish a PID-specific claim before inspecting the legacy lock. Concurrent reclaimers cannot both proceed.
      for (const name of fs.readdirSync(dir)) {
        const contender = /^keeper\.lock\.(\d+)\.[0-9a-f-]+$/.exec(name);
        if (!contender || name === claimName) continue;
        if (pidActive(contender[1])) return { status: "KEEPER_LOCK_PRESENT" };
        // A dead process's claim is removed, so a later reuse of its PID can never lock this keeper out for good.
        try {
          fs.unlinkSync(path.join(dir, name));
        } catch (err) {
          if (err.code !== "ENOENT") throw new KeeperError("STALE_LOCK_UNREMOVABLE");
        }
      }
      if (present(lockFile) && !pidActive(fs.readFileSync(lockFile, "utf8").trim())) fs.unlinkSync(lockFile);
      try {
        lock = fs.openSync(lockFile, "wx", 0o600);
      } catch (err) {
        if (err.code === "EEXIST") return { status: "KEEPER_LOCK_PRESENT" };
        throw err;
      }
      fs.writeFileSync(lock, String(process.pid) + "\n");
      const result = await runTick();
      return typeof result === "string" ? status(result) : status(result.status, result.opportunity);
    } catch (err) {
      const code = errorCode(err);
      try { return status(code); } catch { return { status: "STATE_UNWRITABLE", error: code }; }
    } finally {
      if (lock !== undefined) {
        fs.closeSync(lock);
        fs.unlinkSync(lockFile);
      }
      if (claimed) fs.unlinkSync(claimPath);
    }
  }

  async function runTick() {
    const breaker = config.liveArmed ? new Breaker({ stateFile: breakerFile, haltFile, now,
      maxDailyGasWei: config.maxDailyGasWei, maxConsecutiveReverts: 3, maxRollingRevertGasUsd: 10 }) : null;
    // Receipt lookups are allowed while halted. Dry run never mutates a live journal or breaker.
    if (present(pendingFile)) return breaker ? reconcile(breaker) : "PENDING_TX_UNRECONCILED";
    if (halted()) return "HALT_FILE_PRESENT";
    const dynamic = routeProviderFn || config.routesFile;
    if (!dynamic && !routes.length) return "NO_ROUTES_CONFIGURED";
    const block = await rpc.call("eth_getBlockByNumber", ["latest", false]);
    requireThat(block && quantity(block.number) > 0n, "HEAD_INVALID");
    const timestamp = quantity(block.timestamp);
    const wall = BigInt(Math.floor(now() / 1000));
    requireThat(timestamp <= wall + 2n && wall - timestamp <= MAX_HEAD_AGE_S, "HEAD_STALE");
    const fees = feePlan({ baseFeeWei: quantity(block.baseFeePerGas), maxGasWei: config.maxBaseFeeWei, priorityWei: config.priorityWei });
    if (!fees.ok || fees.maxFeePerGas === 0n) return "GAS_PRICE_OUT_OF_BOUNDS";
    const activeRoutes = dynamic
      ? buildRoutes(config, routeProviderFn ? await routeProviderFn({ config, rpc, block }) : configuredRoutes(config))
      : routes;
    if (!activeRoutes.length) return "NO_ROUTES_CONFIGURED";
    const scanExecutor = dynamic && executor.overrides
      ? virtualExecutorOverrides(artifact, [...new Set(activeRoutes.flatMap((route) => route.targets))]) : executor;
    let last = "NO_PROFITABLE_ROUTE";
    for (const [routeIndex, route] of activeRoutes.entries()) {
      if (halted()) return "HALT_FILE_PRESENT";
      let priced;
      try { priced = await priceRoute({ rpc, config, route, executor: scanExecutor, block, fees }); } catch (err) {
        last = errorCode(err);
        continue;
      }
      last = priced.status;
      if (last !== "PROFITABLE_SIMULATION") continue;
      const opportunity = { routeIndex, path: route.path, simulatedProfitRaw: String(priced.gross),
        minProfitRaw: String(priced.minimum), maxGasCostWei: String(priced.gasWei) };
      return { status: config.liveArmed ? await send(priced, fees, breaker, timestamp) : last, opportunity };
    }
    return last;
  }

  async function send(priced, fees, breaker, timestamp) {
    requireThat(signer && !executor.overrides, "SIGNER_REQUIRED");
    requireThat(quantity(await rpc.call("eth_chainId", [])) === BigInt(config.profile.chainId), "RPC_CHAIN_CHANGED");
    const [role, balance, latest, pending] = await Promise.all([
      verifyExecutor(rpc, config, artifact),
      rpc.call("eth_getBalance", [executor.from, "pending"]).then(quantity),
      rpc.call("eth_getTransactionCount", [executor.from, "latest"]).then(quantity),
      rpc.call("eth_getTransactionCount", [executor.from, "pending"]).then(quantity),
    ]);
    requireThat(role.from === executor.from, "OPERATOR_MISMATCH");
    requireThat(balance >= config.gasFloorWei + priced.gasWei, "NATIVE_GAS_FLOOR");
    requireThat(pending === latest && pending <= BigInt(Number.MAX_SAFE_INTEGER), "PENDING_NONCE");
    requireThat(await rpc.call("eth_call", [priced.transaction, "pending"]) === "0x", "FINAL_SIMULATION_INVALID");
    requireThat(BigInt(Math.floor(now() / 1000)) - timestamp <= MAX_HEAD_AGE_S, "HEAD_STALE");
    requireThat(breaker.verifyPersisted().ok && breaker.canBroadcast().ok &&
      breaker.room({ gasWei: priced.gasWei }).ok, "BREAKER_BLOCKED");
    requireThat(!present(pendingFile) && !halted(), "SEND_GATE_CLOSED");
    const { to, data } = priced.transaction;
    const raw = await signer.signTransaction({ to, data, chainId: config.profile.chainId, type: 2, nonce: Number(latest),
      gasLimit: priced.gasLimit, maxFeePerGas: fees.maxFeePerGas, maxPriorityFeePerGas: fees.maxPriorityFeePerGas });
    requireThat(!halted() && breaker.canBroadcast().ok &&
      breaker.room({ gasWei: priced.gasWei }).ok, "POST_SIGN_GATE_CLOSED");
    const hash = ethers.keccak256(raw);
    try {
      atomicJson(pendingFile, { schema: PENDING_SCHEMA, chainId: config.profile.chainId,
        operator: executor.from, executor: executor.address, hash, nonce: latest.toString(), signedAtMs: now(),
        gasLimit: priced.gasLimit.toString(), maxFeePerGas: fees.maxFeePerGas.toString(),
        rollupFeeWei: config.rollupFeeWei.toString(), nativeUsdE18: priced.nativeUsd.toString() }, true);
    } catch {
      throw new KeeperError("PENDING_TX_UNWRITABLE");
    }
    requireThat(breaker.verifyPersisted().ok && !halted(), "POST_JOURNAL_GATE_CLOSED");
    let result;
    try { result = await rpc.call("eth_sendRawTransaction", [raw]); } catch { return "SEND_RESULT_UNKNOWN"; }
    if (typeof result !== "string" || result.toLowerCase() !== hash) return "SEND_RESULT_UNKNOWN";
    return reconcile(breaker);
  }

  return { tick };
}

async function prepare(config, env, preflight) {
  const { profile, name } = config;
  const report = { chain: name, chainId: profile.chainId, strategy: profile.mode, enabled: config.enabled,
    mode: config.liveArmed && !preflight ? "LIVE_ARMED_MULTICHAIN" : DRY_RUN_MULTICHAIN,
    gasFloorWei: (config.gasFloorWei ?? profile.gasFloorWei).toString(), verifiedRpcCount: 0 };
  try {
    requireThat(!config.error, "CHAIN_CONFIG_INVALID");
    if (!preflight && !config.enabled) return { ...report, status: "DISABLED" };
    if (!config.rpcUrls.length) return { ...report, status: config.enabled ? "RPC_NOT_CONFIGURED" : "DISABLED" };
    const urls = await verifyRpcEndpoints(config.rpcUrls, profile.chainId);
    report.verifiedRpcCount = urls.length;
    requireThat(urls.length > 0, "NO_VERIFIED_RPC");
    const rpc = config.liveArmed
      ? makeRpc(urls[0], RPC_OPTIONS)
      : makeFailoverRpc(urls, { ...RPC_OPTIONS, onSwitch: ({ to }) => {
        // Only a fixed notification reaches stdout, regardless of the endpoint or its response.
        if (redactUrl(to)) console.log(`[multichain] ${name} RPC_FAILOVER`);
      } });
    if (config.liveArmed) {
      try { assertLaunchLockIntact({ requireArtifact: true }); } catch { throw new KeeperError("LAUNCH_LOCK_UNVERIFIED"); }
      requireThat(config.executor && config.operator, "LIVE_EXECUTOR_AND_OPERATOR_REQUIRED");
      requireThat(config.maxDailyGasWei > 0n, "DAILY_GAS_BUDGET_REQUIRED");
    }
    const artifact = checkedArtifact();
    const routes = buildRoutes(config, configuredRoutes(config));
    const executor = config.executor
      ? await verifyExecutor(rpc, config, artifact)
      : virtualExecutorOverrides(artifact, [...new Set(routes.flatMap((route) => route.targets))]);
    report.executor = config.executor ? "VERIFIED" : "VIRTUAL";
    report.routes = routes.length;
    if (preflight) {
      report.deploymentConfigured = Boolean(config.executor && config.operator && config.maxDailyGasWei > 0n && routes.length);
      return { ...report, status: routes.length ? "READY_FOR_SIMULATION" : "NO_ROUTES_CONFIGURED" };
    }
    let signer = null;
    if (config.liveArmed) {
      const key = env[`APEX_CHAIN_${name.toUpperCase()}_OPERATOR_KEY`];
      requireThat(typeof key === "string" && /^(?:0x)?[0-9a-f]{64}$/i.test(key), "OPERATOR_KEY_REQUIRED");
      signer = new ethers.Wallet(key);
      requireThat(signer.address === executor.from, "OPERATOR_MISMATCH");
      if (profile.chainId === 999) requireThat(await rpc.call("eth_usingBigBlocks", [executor.from]) === false, "SMALL_BLOCKS_UNVERIFIED");
    }
    return { ...report, status: "READY_FOR_SIMULATION", keeper: createKeeper({ config, rpc, executor, artifact, routes, signer }) };
  } catch (err) {
    return { ...report, status: errorCode(err) };
  }
}

export function parseCli(args) {
  const result = { chain: "all", pollMs: 2000, once: false, preflight: false };
  for (let i = 0; i < args.length; i++) {
    if (args[i] === "--once") result.once = true;
    else if (args[i] === "--preflight") result.preflight = true;
    else if (args[i] === "--chain") {
      result.chain = args[++i];
      requireThat(result.chain === "all" || getChainProfile(result.chain), "CLI_INVALID_CHAIN");
    } else if (args[i] === "--poll-ms") {
      const value = args[++i];
      requireThat(/^\d{1,8}$/.test(value ?? "") && Number(value) >= 250, "CLI_INVALID_POLL_MS");
      result.pollMs = Number(value);
    } else throw new KeeperError("CLI_INVALID_ARGUMENT");
  }
  return result;
}

async function main() {
  dotenv.config({ path: path.join(KIT_DIR, ".env"), quiet: true });
  const options = parseCli(process.argv.slice(2));
  const config = loadMultiChainConfig();
  const names = options.preflight || options.chain === "all" ? Object.keys(CHAIN_PROFILES) : [options.chain];
  const say = (row) => console.log(sanitizeLogText(JSON.stringify(row)));
  let stopping = false;
  for (const signal of ["SIGTERM", "SIGINT"]) process.once(signal, () => { stopping = true; });
  await Promise.all(names.map(async (name) => {
    const { keeper, ...report } = await prepare(config.chains[name], process.env, options.preflight);
    say(report);
    if (!keeper) return;
    const runner = createCoalescedRunner(async () => say(await keeper.tick()), { onError: (err) => say({ chain: name, status: errorCode(err) }) });
    const delay = Math.max(options.pollMs, config.chains[name].profile.minimumPollMs ?? 0);
    do {
      await runner.trigger();
      if (!options.once && !stopping) await sleep(delay);
    } while (!options.once && !stopping);
  }));
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch((err) => {
    console.error(errorCode(err));
    process.exitCode = 1;
  });
}
