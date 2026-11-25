/**
 * APEX MEV kit v2 — keeper engine (HyperEVM chain 999). Pure planning + an injectable I/O shell, so the same code
 * runs in unit tests, on a hardhat fork of the real chain, and on the Tokyo VPS.
 *
 * Every opportunity is priced by the executor itself: an eth_call with minProfit = MaxUint256 always reverts
 * InsufficientProfit(actualProfit, ...), which returns the exact profit at that size and state for free. Before the
 * contract is deployed the keeper does the same against a VIRTUAL executor (the sealed runtime bytecode injected via
 * eth_call state overrides), so dry-run telemetry shows what the real contract would capture.
 *
 * Broadcast safety (each a hard gate, checked before every send):
 *   - armed (APEX_MEV_LIVE_ARMED=1) with a verified executor (runtime bytecode keccak == sealed artifact), operator key
 *     == on-chain operator, executor not paused, launch lock intact
 *   - no HALT file; circuit breaker not tripped (consecutive on-chain reverts, a stuck transaction, daily gas budget)
 *   - base fee <= APEX_MAX_GAS_GWEI and maxFeePerGas capped at it
 *   - gas estimate <= APEX_MAX_TX_GAS (below the small-block gas limit, so the transaction can never get stuck behind
 *     a block it does not fit)
 *   - simulated net profit (after gas) >= APEX_MIN_PROFIT_USD, and the on-chain minProfit floor >= gas cost
 *   - one transaction in flight; a transaction not mined within APEX_TX_TIMEOUT_MS trips the breaker (no guessing,
 *     no automatic replacement)
 */

import fs from "node:fs";
import path from "node:path";
import { ethers } from "ethers";
import {
  TOKENS, HYPERLEND, POOLS, ROOT, SMALL_BLOCK_GAS_FALLBACK,
  inspectPool, priceRequests, decodeSqrtPrice, priceToken0InToken1, ethCall, decodeResult, sleep,
} from "./hyperevm_common.mjs";

export const STEP_V3 = 1;
export const STEP_ALGEBRA = 2;
export const FLASH_MORPHO = 1;
export const FLASH_AAVE = 2;
const MAX = ethers.MaxUint256;
const VIRTUAL_EXECUTOR = "0x00000000000000000000000000000000a9e7c0de";
const VIRTUAL_OPERATOR = "0x00000000000000000000000000000000a9e70001";
const VIRTUAL_TREASURY = "0x00000000000000000000000000000000a9e70002";
const BORROW_TOPIC = "0xb3d084820fb1a9decffb176436bd02558d15fac9b0ddfed8c465bc7359d7dce0";

const AAVE = {
  provider: new ethers.Interface(["function getPoolDataProvider() view returns (address)", "function getPriceOracle() view returns (address)"]),
  pool: new ethers.Interface([
    "function getReservesList() view returns (address[])",
    "function getUserAccountData(address user) view returns (uint256 totalCollateralBase,uint256 totalDebtBase,uint256 availableBorrowsBase,uint256 currentLiquidationThreshold,uint256 ltv,uint256 healthFactor)",
  ]),
  data: new ethers.Interface([
    "function getUserReserveData(address asset,address user) view returns (uint256 currentATokenBalance,uint256 currentStableDebt,uint256 currentVariableDebt,uint256 principalStableDebt,uint256 scaledVariableDebt,uint256 stableBorrowRate,uint256 liquidityRate,uint40 stableRateLastUpdated,bool usageAsCollateralEnabled)",
  ]),
  oracle: new ethers.Interface(["function getAssetPrice(address) view returns (uint256)"]),
  erc20: new ethers.Interface(["function decimals() view returns (uint8)", "function balanceOf(address) view returns (uint256)"]),
};

// -------------------------------------------------------------------------------------------------------------
// Config
// -------------------------------------------------------------------------------------------------------------
export function loadConfig(env = process.env) {
  const num = (k, d, { min = -Infinity, max = Infinity } = {}) => {
    const raw = env[k];
    const v = raw === undefined || raw === "" ? d : Number(raw);
    if (!Number.isFinite(v) || v < min || v > max) throw new Error(`config ${k}=${raw} is not a number in [${min}, ${max}]`);
    return v;
  };
  const addr = (k) => {
    const s = String(env[k] || "").trim();
    if (!s) return "";
    if (!ethers.isAddress(s)) throw new Error(`config ${k} is not an address`);
    return ethers.getAddress(s);
  };
  const sizes = String(env.APEX_ARB_SIZES_USD || "100,300,1000,3000,10000")
    .split(",").map((x) => Number(x.trim())).filter((x) => Number.isFinite(x) && x > 0).sort((a, b) => a - b);
  if (sizes.length === 0) throw new Error("config APEX_ARB_SIZES_USD has no valid sizes");
  return {
    liveArmed: env.APEX_MEV_LIVE_ARMED === "1",
    executor: addr("APEX_EXECUTOR_ADDRESS"),
    morpho: addr("APEX_MORPHO_ADDRESS"),
    minEdgeBp: num("APEX_MIN_EDGE_BP", 3, { min: 0, max: 1000 }),
    maxGasGwei: num("APEX_MAX_GAS_GWEI", 2, { min: 0.000001, max: 1000 }),
    priorityGwei: num("APEX_PRIORITY_GWEI", 0.01, { min: 0, max: 100 }),
    minProfitUsd: num("APEX_MIN_PROFIT_USD", 0.5, { min: 0.01 }),
    maxTxGas: num("APEX_MAX_TX_GAS", 2_500_000, { min: 100_000, max: 30_000_000 }),
    maxConsecutiveReverts: num("APEX_MAX_CONSECUTIVE_REVERTS", 3, { min: 1, max: 100 }),
    maxDailyGasHype: num("APEX_MAX_DAILY_GAS_HYPE", 0.5, { min: 0 }),
    txTimeoutMs: num("APEX_TX_TIMEOUT_MS", 30_000, { min: 2_000, max: 600_000 }),
    profitSlack: num("APEX_PROFIT_SLACK", 0.3, { min: 0, max: 0.95 }),
    minLiqDebtUsd: num("APEX_MIN_LIQ_DEBT_USD", 50, { min: 0 }),
    liqEveryN: num("APEX_LIQ_EVERY_N", 2, { min: 1, max: 1000 }),
    indexEveryMs: num("APEX_INDEX_EVERY_MS", 60_000, { min: 5_000 }),
    logChunkBlocks: num("APEX_LOG_CHUNK_BLOCKS", 500, { min: 10, max: 100_000 }),
    logMaxBytes: num("APEX_LOG_MAX_BYTES", 50 * 1024 * 1024, { min: 1024 }),
    arbSizesUsd: sizes,
  };
}

// -------------------------------------------------------------------------------------------------------------
// Pure policy
// -------------------------------------------------------------------------------------------------------------
export function feePlan({ baseFeeWei, priorityWei, maxGasWei }) {
  if (baseFeeWei > maxGasWei) return { ok: false, reason: `base fee ${baseFeeWei} wei above cap ${maxGasWei}` };
  const want = baseFeeWei * 2n + priorityWei;
  const maxFeePerGas = want < maxGasWei ? want : maxGasWei;
  const maxPriorityFeePerGas = priorityWei < maxFeePerGas ? priorityWei : maxFeePerGas;
  return { ok: true, maxFeePerGas, maxPriorityFeePerGas };
}

/** On-chain minProfit: never below 1.2x the gas cost (in profit-token units), and within `slack` of the simulation. */
export function minProfitFloor({ simulatedProfitRaw, gasCostRaw, slack }) {
  const bySlack = (simulatedProfitRaw * BigInt(Math.round((1 - slack) * 10_000))) / 10_000n;
  const byGas = (gasCostRaw * 12n) / 10n + 1n;
  return bySlack > byGas ? bySlack : byGas;
}

export function tokenMeta(address) {
  const a = String(address || "").toLowerCase();
  return Object.entries(TOKENS).map(([sym, t]) => ({ sym, ...t })).find((t) => t.address.toLowerCase() === a) || null;
}

export function tokenUsd(address, mids, decimalsHint = null) {
  const t = tokenMeta(address);
  if (!t) return null;
  const px = mids?.[t.hlCoin];
  return Number.isFinite(px) && px > 0 ? { usd: px, decimals: decimalsHint ?? t.decimals, sym: t.sym } : null;
}

export function rawToUsd(raw, decimals, usd) {
  return (Number(raw) / 10 ** decimals) * usd;
}

export function usdToRaw(usdAmount, decimals, usd) {
  const units = usdAmount / usd;
  return BigInt(Math.floor(units * 10 ** Math.min(decimals, 12))) * 10n ** BigInt(Math.max(0, decimals - 12));
}

/** Pairs with 2+ pools whose price gap beats both fees plus the edge. lo = token0 cheaper (lower sqrtP). */
export function findSpreads(pools, sqrtByAddr, minEdgeBp) {
  const byPair = new Map();
  for (const p of pools) {
    const s = sqrtByAddr.get(p.address.toLowerCase());
    if (!s || s <= 0n) continue;
    const k = `${p.token0}|${p.token1}`;
    if (!byPair.has(k)) byPair.set(k, []);
    byPair.get(k).push({ ...p, sqrtP: s });
  }
  const out = [];
  const all = [];
  for (const [k, list] of byPair) {
    if (list.length < 2) continue;
    list.sort((a, b) => (a.sqrtP < b.sqrtP ? -1 : a.sqrtP > b.sqrtP ? 1 : 0));
    for (let i = 0; i < list.length; i++) {
      for (let j = i + 1; j < list.length; j++) {
        const lo = list[i];
        const hi = list[j];
        const ratio = (Number(hi.sqrtP) / Number(lo.sqrtP)) ** 2;
        const spreadBp = (ratio - 1) * 10_000;
        const feeBp = ((lo.feePpm || 0) + (hi.feePpm || 0)) / 100;
        const row = { pair: k, lo, hi, spreadBp: +spreadBp.toFixed(2), feeBp: +feeBp.toFixed(2), executableNow: spreadBp > feeBp + minEdgeBp };
        all.push(row);
        if (row.executableNow) out.push(row);
      }
    }
  }
  out.sort((a, b) => b.spreadBp - b.feeBp - (a.spreadBp - a.feeBp));
  return { candidates: out, all };
}

export function poolStep(pool, tokenIn, tokenOut) {
  const zeroForOne = tokenIn.toLowerCase() === pool.token0.toLowerCase();
  return { kind: pool.isAlgebra ? STEP_ALGEBRA : STEP_V3, target: pool.address, tokenIn, tokenOut, zeroForOne, sqrtPriceLimitX96: 0n, callData: "0x" };
}

/** Borrow token0 from lo (pay token1), sell it on hi for token1, repay lo. Profit in token1. */
export function v3ArbCall(cand, amountOutRaw, minProfit) {
  const { lo, hi } = cand;
  return {
    fn: "executeV3FlashArb",
    args: [lo.address, false, amountOutRaw, lo.token0, lo.token1, { minProfit, steps: [poolStep(hi, lo.token0, lo.token1)] }],
    profitToken: lo.token1,
    borrowToken: lo.token0,
  };
}

/** Route collateral -> debt over known pools: direct pair, else two hops through WHYPE. */
export function findRoute(pools, from, to) {
  const f = from.toLowerCase();
  const t = to.toLowerCase();
  if (f === t) return [];
  const has = (p, a, b) => (p.token0 === a && p.token1 === b) || (p.token0 === b && p.token1 === a);
  const direct = pools.filter((p) => has(p, f, t));
  if (direct.length) return direct.map((p) => [poolStep(p, from, to)]);
  const w = TOKENS.WHYPE.address.toLowerCase();
  const leg1 = pools.filter((p) => has(p, f, w));
  const leg2 = pools.filter((p) => has(p, w, t));
  const routes = [];
  for (const a of leg1) for (const b of leg2) routes.push([poolStep(a, from, TOKENS.WHYPE.address), poolStep(b, TOKENS.WHYPE.address, to)]);
  return routes;
}

export function decodeAccountData(hex) {
  try {
    const r = AAVE.pool.decodeFunctionResult("getUserAccountData", hex);
    return { collateralBase: r[0], debtBase: r[1], healthFactor: r[5] };
  } catch {
    return null;
  }
}

/** eth_call state overrides that put the sealed runtime bytecode at a virtual address with operator/treasury/whitelist. */
export function virtualExecutorOverrides(artifact, whitelist) {
  const slots = artifact.storageSlots || {};
  const need = ["owner", "operator", "treasury", "_lockStatus", "whitelistedTarget"];
  for (const k of need) if (!slots[k]) throw new Error(`artifact storageSlots missing ${k}; recompile with compile_contract.mjs v2`);
  if (slots.paused?.slot === slots.treasury.slot && slots.treasury.offset !== 0) throw new Error("unexpected treasury packing");
  const word = (n) => ethers.toBeHex(n, 32);
  const addrWord = (a) => ethers.zeroPadValue(a, 32);
  const stateDiff = {
    [word(slots.owner.slot)]: addrWord(VIRTUAL_OPERATOR),
    [word(slots.operator.slot)]: addrWord(VIRTUAL_OPERATOR),
    [word(slots.treasury.slot)]: addrWord(VIRTUAL_TREASURY),      // paused (packed at offset 20) stays false
    [word(slots._lockStatus.slot)]: word(1),
  };
  for (const a of whitelist) {
    const key = ethers.keccak256(ethers.AbiCoder.defaultAbiCoder().encode(["address", "uint256"], [a, slots.whitelistedTarget.slot]));
    stateDiff[key] = word(1);
  }
  return { address: VIRTUAL_EXECUTOR, from: VIRTUAL_OPERATOR, overrides: { [VIRTUAL_EXECUTOR]: { code: artifact.deployedBytecode, stateDiff } } };
}

// -------------------------------------------------------------------------------------------------------------
// Circuit breaker (persists its trip as a HALT file so a restart does not silently resume)
// -------------------------------------------------------------------------------------------------------------
export class Breaker {
  constructor({ maxConsecutiveReverts, maxDailyGasWei, haltFile, now = () => Date.now() }) {
    this.max = maxConsecutiveReverts;
    this.maxDailyGasWei = maxDailyGasWei;
    this.haltFile = haltFile;
    this.now = now;
    this.consecutiveReverts = 0;
    this.day = this._day();
    this.dailyGasWei = 0n;
    this.tripped = null;
  }

  _day() {
    return new Date(this.now()).toISOString().slice(0, 10);
  }

  _rollDay() {
    const d = this._day();
    if (d !== this.day) {
      this.day = d;
      this.dailyGasWei = 0n;
    }
  }

  canBroadcast() {
    this._rollDay();
    if (this.haltFile && fs.existsSync(this.haltFile)) {
      let why = "HALT file present";
      try {
        why = `HALT file: ${fs.readFileSync(this.haltFile, "utf-8").slice(0, 200).trim()}`;
      } catch {
        // keep generic reason
      }
      return { ok: false, reason: why };
    }
    if (this.tripped) return { ok: false, reason: this.tripped };
    if (this.maxDailyGasWei > 0n && this.dailyGasWei >= this.maxDailyGasWei) return { ok: false, reason: "DAILY_GAS_BUDGET_SPENT" };
    return { ok: true };
  }

  trip(reason) {
    this.tripped = reason;
    if (this.haltFile) {
      try {
        fs.mkdirSync(path.dirname(this.haltFile), { recursive: true });
        fs.writeFileSync(this.haltFile, `${new Date(this.now()).toISOString()} ${reason}\nDelete this file to resume broadcasting.\n`, "utf-8");
      } catch {
        // the in-memory trip still blocks this process
      }
    }
  }

  record({ status, gasWei = 0n }) {
    this._rollDay();
    this.dailyGasWei += gasWei;
    if (status === "EXECUTED_PROFIT_CAPTURED") this.consecutiveReverts = 0;
    else if (status === "TX_REVERTED_ONCHAIN") {
      this.consecutiveReverts += 1;
      if (this.consecutiveReverts >= this.max) this.trip(`BREAKER: ${this.consecutiveReverts} consecutive on-chain reverts`);
    } else if (status === "TX_TIMEOUT") this.trip("BREAKER: transaction not mined in time (possible stuck nonce); check the wallet before resuming");
    else if (status === "BROADCAST_ERROR") {
      this.consecutiveReverts += 1;
      if (this.consecutiveReverts >= this.max) this.trip(`BREAKER: ${this.consecutiveReverts} consecutive send failures`);
    }
  }
}

// -------------------------------------------------------------------------------------------------------------
// Keeper
// -------------------------------------------------------------------------------------------------------------
export function createKeeper({
  rpc, config, artifact, signer = null, provider = null, mids, stateDir = path.join(ROOT, "state", "paper", "mev_bot"),
  borrowerCachePath = path.join(ROOT, "state", "paper", "hyperlend_keeper", "borrowers_cache.json"),
  now = () => Date.now(), log = console.log, poolsList = POOLS,
}) {
  const iface = new ethers.Interface(artifact.abi);
  const state = {
    pools: [],
    rejectedPools: [],
    exec: null,                 // { address, from, overrides|null, virtual }
    armed: false,
    breaker: new Breaker({
      maxConsecutiveReverts: config.maxConsecutiveReverts,
      maxDailyGasWei: ethers.parseEther(String(config.maxDailyGasHype)),
      haltFile: path.join(stateDir, "HALT"),
      now,
    }),
    txInFlight: false,
    scans: 0,
    lastIndexAt: 0,
    borrowers: [],
    lastBlockIndexed: 0,
    reserves: null,
    dataProvider: null,
    oracle: null,
    decimals: new Map(),
    totals: { executed: 0, reverted: 0, simulatedOpportunities: 0, wouldCaptureUsd: 0, capturedUsd: 0 },
    lastTx: null,
  };
  const eventsLog = path.join(stateDir, "ws_events.jsonl");
  const statusPath = path.join(stateDir, "keeper_status.json");

  async function init() {
    const inspected = [];
    for (const p of poolsList) inspected.push(await inspectPool(rpc, p));
    state.pools = inspected.filter((p) => p.ok);
    state.rejectedPools = inspected.filter((p) => !p.ok).map((p) => ({ label: p.label, reasons: p.reasons }));
    const whitelist = [HYPERLEND.pool, ...state.pools.map((p) => p.address), ...(config.morpho ? [config.morpho] : [])];

    if (config.executor) {
      const code = await rpc.call("eth_getCode", [config.executor, "latest"]);
      if (!code || code === "0x") throw new Error(`no contract at APEX_EXECUTOR_ADDRESS ${config.executor}`);
      if (ethers.keccak256(code) !== artifact.deployedBytecodeKeccak) {
        throw new Error("executor runtime bytecode does not match the sealed artifact: refusing to use it");
      }
      const read = async (fn) => iface.decodeFunctionResult(fn, await rpc.call("eth_call", [{ to: config.executor, data: iface.encodeFunctionData(fn) }, "latest"]))[0];
      const [operator, paused, treasury] = [await read("operator"), await read("paused"), await read("treasury")];
      state.exec = { address: config.executor, from: operator, overrides: null, virtual: false, onchain: { operator, paused, treasury } };
      if (config.liveArmed) {
        if (!signer) throw new Error("LIVE_ARMED=1 requires an operator key");
        const me = await signer.getAddress();
        if (me.toLowerCase() !== operator.toLowerCase()) throw new Error(`key ${me} is not the executor's operator ${operator}`);
        if (paused) throw new Error("executor is paused on-chain");
        if (!treasury || treasury === ethers.ZeroAddress) throw new Error("executor has no treasury");
        state.exec.from = me;
        state.armed = true;
      }
    } else {
      if (config.liveArmed) throw new Error("LIVE_ARMED=1 requires APEX_EXECUTOR_ADDRESS");
      state.exec = { ...virtualExecutorOverrides(artifact, whitelist), virtual: true };
    }
    loadBorrowerCache();
    return { pools: state.pools.length, rejected: state.rejectedPools, executor: state.exec.address, virtual: state.exec.virtual, armed: state.armed };
  }

  // ---- simulation / execution -------------------------------------------------------------------------------
  async function simulate(fn, args) {
    const data = iface.encodeFunctionData(fn, args);
    const params = [{ from: state.exec.from, to: state.exec.address, data, gas: ethers.toQuantity(config.maxTxGas * 4) }, "latest"];
    if (state.exec.overrides) params.push(state.exec.overrides);
    try {
      await rpc.call("eth_call", params);
      return { ok: false, reason: "DID_NOT_REVERT" };
    } catch (err) {
      const d = typeof err?.data === "string" ? err.data : err?.data?.data;
      if (typeof d === "string" && d.length >= 10) {
        try {
          const p = iface.parseError(d);
          if (p?.name === "InsufficientProfit") return { ok: true, profit: BigInt(p.args[0]) };
          return { ok: false, reason: p ? p.name : d.slice(0, 10) };
        } catch {
          return { ok: false, reason: d.slice(0, 10) };
        }
      }
      return { ok: false, reason: `NO_REVERT_DATA ${String(err?.message || "").slice(0, 60)}` };
    }
  }

  async function estimateGas(fn, args) {
    const data = iface.encodeFunctionData(fn, args);
    const params = [{ from: state.exec.from, to: state.exec.address, data }];
    if (state.exec.overrides) params.push("latest", state.exec.overrides);
    try {
      return { ok: true, gas: BigInt(await rpc.call("eth_estimateGas", params)) };
    } catch (err) {
      return { ok: false, reason: String(err?.message || err).slice(0, 120) };
    }
  }

  async function gasContext() {
    const blk = await rpc.call("eth_getBlockByNumber", ["latest", false]);
    const baseFeeWei = blk?.baseFeePerGas ? BigInt(blk.baseFeePerGas) : BigInt(await rpc.call("eth_gasPrice", []));
    const blockGasLimit = blk?.gasLimit ? BigInt(blk.gasLimit) : SMALL_BLOCK_GAS_FALLBACK;
    return {
      blockNumber: blk?.number ? Number(BigInt(blk.number)) : 0,
      baseFeeWei,
      blockGasLimit,
      fees: feePlan({
        baseFeeWei,
        priorityWei: ethers.parseUnits(String(config.priorityGwei), "gwei"),
        maxGasWei: ethers.parseUnits(String(config.maxGasGwei), "gwei"),
      }),
    };
  }

  /** Price a candidate call list; returns the best with its gas and net USD, or null. */
  async function chooseBest(calls, gctx, px) {
    let best = null;
    const tried = [];
    for (const c of calls) {
      const s = await simulate(c.fn, withMinProfit(c, MAX));
      tried.push({ label: c.label, ok: s.ok, profit: s.ok ? s.profit.toString() : null, reason: s.ok ? null : s.reason });
      if (!s.ok || s.profit <= 0n) continue;
      const usd = px(c.profitToken);
      if (!usd) continue;
      const profitUsd = rawToUsd(s.profit, usd.decimals, usd.usd);
      if (!best || profitUsd > best.profitUsd) best = { ...c, profitRaw: s.profit, profitUsd };
    }
    if (!best) return { best: null, tried };
    // Gas for the chosen size with a real floor (estimateGas cannot run the MaxUint256 simulation path).
    const hype = px(TOKENS.WHYPE.address);
    const tmpFloor = best.profitRaw / 2n > 0n ? best.profitRaw / 2n : 1n;
    const args = withMinProfit(best, tmpFloor);
    const est = await estimateGas(best.fn, args);
    const gasUnits = est.ok ? est.gas : 900_000n;
    const feeWei = gctx.fees.ok ? gctx.fees.maxFeePerGas : gctx.baseFeeWei;
    const gasCostWei = gasUnits * feeWei;
    const gasCostUsd = hype ? (Number(gasCostWei) / 1e18) * hype.usd : null;
    const usd = px(best.profitToken);
    const gasCostRaw = gasCostUsd != null ? usdToRaw(gasCostUsd, usd.decimals, usd.usd) : best.profitRaw;
    const netUsd = gasCostUsd != null ? best.profitUsd - gasCostUsd : null;
    return {
      best: { ...best, gasUnits, gasEstimated: est.ok, gasCostWei, gasCostUsd, gasCostRaw, netUsd, minProfit: minProfitFloor({ simulatedProfitRaw: best.profitRaw, gasCostRaw, slack: config.profitSlack }) },
      tried,
    };
  }

  function withMinProfit(c, minProfit) {
    if (c.fn === "executeAaveLiquidation") return [{ ...c.args[0], minProfit }];
    const a = [...c.args];
    a[a.length - 1] = { ...a[a.length - 1], minProfit };
    return a;
  }

  async function maybeExecute(best, gctx) {
    if (!state.armed) return { status: "DRY_RUN_NOT_ARMED" };
    const gate = state.breaker.canBroadcast();
    if (!gate.ok) return { status: "BREAKER_BLOCKED", reason: gate.reason };
    if (state.txInFlight) return { status: "SKIP_TX_IN_FLIGHT" };
    if (!gctx.fees.ok) return { status: "SKIP_GAS_CAP", reason: gctx.fees.reason };
    if (!best.gasEstimated) return { status: "SKIP_NO_GAS_ESTIMATE" };
    const limit = (best.gasUnits * 12n) / 10n;
    const smallBlockCap = (gctx.blockGasLimit * 9n) / 10n;
    if (limit > BigInt(config.maxTxGas) || limit > smallBlockCap) return { status: "SKIP_GAS_TOO_HIGH", gas: limit.toString() };
    if (best.netUsd == null || best.netUsd < config.minProfitUsd) return { status: "SKIP_BELOW_MIN_PROFIT", netUsd: best.netUsd };

    state.txInFlight = true;
    const t0 = now();
    try {
      const contract = new ethers.Contract(state.exec.address, artifact.abi, signer);
      const tx = await contract[best.fn](...withMinProfit(best, best.minProfit), {
        gasLimit: limit,
        maxFeePerGas: gctx.fees.maxFeePerGas,
        maxPriorityFeePerGas: gctx.fees.maxPriorityFeePerGas,
        type: 2,
      });
      state.lastTx = { hash: tx.hash, sentAt: new Date(t0).toISOString(), label: best.label };
      const rc = await (provider || signer.provider).waitForTransaction(tx.hash, 1, config.txTimeoutMs).catch(() => null);
      if (!rc) {
        state.breaker.record({ status: "TX_TIMEOUT" });
        return { status: "TX_TIMEOUT", txHash: tx.hash };
      }
      const gasWei = BigInt(rc.gasUsed) * BigInt(rc.gasPrice ?? rc.effectiveGasPrice ?? 0n);
      const status = rc.status === 1 ? "EXECUTED_PROFIT_CAPTURED" : "TX_REVERTED_ONCHAIN";
      state.breaker.record({ status, gasWei });
      let netProfit = null;
      if (rc.status === 1) {
        for (const lg of rc.logs || []) {
          try {
            const ev = iface.parseLog(lg);
            if (ev?.name === "AtomicProfitCaptured") netProfit = ev.args.netProfit.toString();
          } catch {
            // other contracts' logs
          }
        }
        state.totals.executed += 1;
        state.totals.capturedUsd += best.profitUsd;
      } else state.totals.reverted += 1;
      return { status, txHash: tx.hash, gasUsed: rc.gasUsed.toString(), netProfit, latencyMs: now() - t0 };
    } catch (err) {
      state.breaker.record({ status: "BROADCAST_ERROR" });
      return { status: "BROADCAST_ERROR", reason: String(err?.shortMessage || err?.message || err).slice(0, 160) };
    } finally {
      state.txInFlight = false;
    }
  }

  // ---- prices -------------------------------------------------------------------------------------------------
  function pricer(m) {
    return (address) => {
      const t = tokenUsd(address, m);
      if (!t) return null;
      const d = state.decimals.get(String(address).toLowerCase());
      return d == null ? t : { ...t, decimals: d };
    };
  }

  // ---- arbitrage ----------------------------------------------------------------------------------------------
  async function scanArb(gctx, px) {
    const results = await rpc.batch(priceRequests(state.pools));
    const sqrtBy = new Map(state.pools.map((p, i) => [p.address.toLowerCase(), decodeSqrtPrice(p, results[i])]));
    const { candidates, all } = findSpreads(state.pools, sqrtBy, config.minEdgeBp);
    const pairSpreads = all.map((r) => ({ pair: `${tokenMeta(r.lo.token0)?.sym || "?"}/${tokenMeta(r.lo.token1)?.sym || "?"}`, buy: r.lo.label, sell: r.hi.label, spreadBp: r.spreadBp, feeBp: r.feeBp, executableNow: r.executableNow }));
    if (candidates.length === 0) return { pairSpreads, opportunity: null, execution: null };
    const cand = candidates[0];
    const usd0 = px(cand.lo.token0);
    if (!usd0) return { pairSpreads, opportunity: { status: "SKIP_NO_USD_PRICE" }, execution: null };
    const calls = config.arbSizesUsd.map((sz) => ({ label: `$${sz}`, ...v3ArbCall(cand, usdToRaw(sz, usd0.decimals, usd0.usd), 1n) }));
    const { best, tried } = await chooseBest(calls, gctx, px);
    if (!best) return { pairSpreads, opportunity: { kind: "V3_FLASH_ARB", pair: pairSpreads[0]?.pair, tried }, execution: null };
    state.totals.simulatedOpportunities += 1;
    if (best.netUsd > 0) state.totals.wouldCaptureUsd += best.netUsd;
    const opportunity = { kind: "V3_FLASH_ARB", buy: cand.lo.label, sell: cand.hi.label, size: best.label, profitUsd: +best.profitUsd.toFixed(4), gasCostUsd: best.gasCostUsd == null ? null : +best.gasCostUsd.toFixed(5), netUsd: best.netUsd == null ? null : +best.netUsd.toFixed(4), gas: best.gasUnits.toString(), gasEstimated: best.gasEstimated, tried };
    return { pairSpreads, opportunity, execution: await maybeExecute(best, gctx) };
  }

  // ---- liquidations -------------------------------------------------------------------------------------------
  function loadBorrowerCache() {
    try {
      const raw = JSON.parse(fs.readFileSync(borrowerCachePath, "utf-8"));
      state.borrowers = Array.isArray(raw.borrowers) ? [...new Set(raw.borrowers.map((b) => String(b).toLowerCase()))] : [];
      state.lastBlockIndexed = Number(raw.last_block || 0);
    } catch {
      state.borrowers = [];
    }
  }

  async function refreshBorrowers(headBlock) {
    if (now() - state.lastIndexAt < config.indexEveryMs || !headBlock) return { indexed: false };
    state.lastIndexAt = now();
    let from = state.lastBlockIndexed ? state.lastBlockIndexed + 1 : headBlock - config.logChunkBlocks * 20;
    const set = new Set(state.borrowers);
    let chunks = 0;
    while (from <= headBlock && chunks < 20) {
      const to = Math.min(headBlock, from + config.logChunkBlocks - 1);
      try {
        const logs = await rpc.call("eth_getLogs", [{ address: HYPERLEND.pool, fromBlock: ethers.toQuantity(from), toBlock: ethers.toQuantity(to), topics: [BORROW_TOPIC] }]);
        for (const lg of logs || []) if (lg.topics?.[2]) set.add(("0x" + lg.topics[2].slice(26)).toLowerCase());
        state.lastBlockIndexed = to;
        from = to + 1;
        chunks += 1;
      } catch {
        break;                                         // rate limited or range too wide: resume next round
      }
    }
    state.borrowers = [...set];
    try {
      fs.mkdirSync(path.dirname(borrowerCachePath), { recursive: true });
      const tmp = `${borrowerCachePath}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify({ borrowers: state.borrowers, last_block: state.lastBlockIndexed, updated_utc: new Date(now()).toISOString() }) + "\n");
      fs.renameSync(tmp, borrowerCachePath);
    } catch {
      // cache is an optimisation
    }
    return { indexed: true, borrowers: state.borrowers.length, lastBlock: state.lastBlockIndexed };
  }

  async function ensureAaveMeta() {
    if (state.reserves) return;
    const [dp, or, rl] = await rpc.batch([
      ethCall(HYPERLEND.addressesProvider, AAVE.provider, "getPoolDataProvider"),
      ethCall(HYPERLEND.addressesProvider, AAVE.provider, "getPriceOracle"),
      ethCall(HYPERLEND.pool, AAVE.pool, "getReservesList"),
    ]);
    state.dataProvider = decodeResult(AAVE.provider, "getPoolDataProvider", dp)?.[0] || null;
    state.oracle = decodeResult(AAVE.provider, "getPriceOracle", or)?.[0] || null;
    state.reserves = [...(decodeResult(AAVE.pool, "getReservesList", rl)?.[0] || [])];
    const decs = await rpc.batch(state.reserves.map((r) => ethCall(r, AAVE.erc20, "decimals")));
    state.reserves.forEach((r, i) => {
      const d = decodeResult(AAVE.erc20, "decimals", decs[i])?.[0];
      if (d != null) state.decimals.set(r.toLowerCase(), Number(d));
    });
  }

  async function scanLiquidations(gctx, px) {
    const users = state.borrowers;
    const out = { activeBorrowers: 0, liquidatable: [], closest: null, opportunity: null, execution: null };
    if (users.length === 0) return out;
    const accts = [];
    for (let i = 0; i < users.length; i += 40) {
      const chunk = users.slice(i, i + 40);
      const res = await rpc.batch(chunk.map((u) => ethCall(HYPERLEND.pool, AAVE.pool, "getUserAccountData", [u])));
      res.forEach((r, j) => {
        const a = r?.ok ? decodeAccountData(r.result) : null;
        if (a && a.debtBase > 0n) accts.push({ user: chunk[j], ...a });
      });
    }
    const minDebtBase = BigInt(Math.round(config.minLiqDebtUsd * 1e8));
    const active = accts.filter((a) => a.debtBase >= minDebtBase).sort((a, b) => (a.healthFactor < b.healthFactor ? -1 : 1));
    out.activeBorrowers = active.length;
    if (active[0]) out.closest = { borrower: active[0].user, hf: Number(active[0].healthFactor) / 1e18, debtUsd: Number(active[0].debtBase) / 1e8 };
    const liq = active.filter((a) => a.healthFactor < 10n ** 18n);
    out.liquidatable = liq.map((a) => ({ borrower: a.user, hf: Number(a.healthFactor) / 1e18, debtUsd: Number(a.debtBase) / 1e8 }));
    if (liq.length === 0) return out;
    await ensureAaveMeta();
    const target = liq[0];
    const plan = await planLiquidation(target, px);
    if (!plan.calls.length) {
      out.opportunity = { kind: "AAVE_LIQUIDATION", borrower: target.user, status: plan.reason };
      return out;
    }
    const { best, tried } = await chooseBest(plan.calls, gctx, px);
    if (!best) {
      out.opportunity = { kind: "AAVE_LIQUIDATION", borrower: target.user, tried };
      return out;
    }
    state.totals.simulatedOpportunities += 1;
    if (best.netUsd > 0) state.totals.wouldCaptureUsd += best.netUsd;
    out.opportunity = { kind: "AAVE_LIQUIDATION", borrower: target.user, choice: best.label, profitUsd: +best.profitUsd.toFixed(4), netUsd: best.netUsd == null ? null : +best.netUsd.toFixed(4), gas: best.gasUnits.toString(), tried };
    out.execution = await maybeExecute(best, gctx);
    return out;
  }

  async function planLiquidation(target, px) {
    if (!state.dataProvider || !state.reserves?.length) return { calls: [], reason: "NO_AAVE_METADATA" };
    const res = await rpc.batch(state.reserves.map((r) => ethCall(state.dataProvider, AAVE.data, "getUserReserveData", [r, target.user])));
    const prices = await rpc.batch(state.reserves.map((r) => ethCall(state.oracle, AAVE.oracle, "getAssetPrice", [r])));
    const rows = state.reserves.map((r, i) => {
      const d = decodeResult(AAVE.data, "getUserReserveData", res[i]);
      const p = decodeResult(AAVE.oracle, "getAssetPrice", prices[i])?.[0];
      const dec = state.decimals.get(r.toLowerCase());
      if (!d || p == null || dec == null) return null;
      const debt = BigInt(d[1]) + BigInt(d[2]);
      const col = BigInt(d[0]);
      const toUsd = (raw) => (Number(raw) / 10 ** dec) * (Number(p) / 1e8);
      return { asset: r, debt, col, collateralOn: Boolean(d[8]), debtUsd: toUsd(debt), colUsd: d[8] ? toUsd(col) : 0 };
    }).filter(Boolean);
    const debtRow = rows.filter((r) => r.debt > 0n).sort((a, b) => b.debtUsd - a.debtUsd)[0];
    const colRow = rows.filter((r) => r.collateralOn && r.col > 0n).sort((a, b) => b.colUsd - a.colUsd)[0];
    if (!debtRow || !colRow) return { calls: [], reason: "NO_DEBT_OR_COLLATERAL" };
    const routes = findRoute(state.pools, colRow.asset, debtRow.asset);
    if (colRow.asset.toLowerCase() !== debtRow.asset.toLowerCase() && routes.length === 0) return { calls: [], reason: `NO_ROUTE ${colRow.asset}->${debtRow.asset}` };
    const maxFrac = target.healthFactor < 95n * 10n ** 16n ? 1000n : 500n;          // close factor (per mille)
    const fracs = [maxFrac, maxFrac / 2n, maxFrac / 5n];
    const flash = config.morpho ? { kind: FLASH_MORPHO, lender: config.morpho } : { kind: FLASH_AAVE, lender: HYPERLEND.pool };
    const calls = [];
    for (const f of fracs) {
      const cover = (debtRow.debt * f * 999n) / 1_000_000n;
      if (cover <= 0n) continue;
      for (const [ri, steps] of (routes.length ? routes : [[]]).entries()) {
        calls.push({
          label: `${Number(f) / 10}%@r${ri}`,
          fn: "executeAaveLiquidation",
          args: [{ flashKind: flash.kind, flashLender: flash.lender, aavePool: HYPERLEND.pool, collateralAsset: colRow.asset, debtAsset: debtRow.asset, borrower: target.user, debtToCover: cover, minProfit: 1n, swapBackSteps: steps }],
          profitToken: debtRow.asset,
        });
      }
    }
    return { calls, reason: null };
  }

  // ---- one scan -----------------------------------------------------------------------------------------------
  async function scanOnce() {
    const t0 = now();
    state.scans += 1;
    let m = {};
    try {
      m = await mids();
    } catch {
      m = {};
    }
    const px = pricer(m);
    const gctx = await gasContext();
    const arb = await scanArb(gctx, px);
    let liq = { activeBorrowers: 0, liquidatable: [], closest: null, opportunity: null, execution: null };
    if (state.scans % config.liqEveryN === 0) {
      await refreshBorrowers(gctx.blockNumber);
      liq = await scanLiquidations(gctx, px);
    }
    const execution = arb.execution?.txHash ? arb.execution : liq.execution?.txHash ? liq.execution : arb.execution || liq.execution;
    const gate = state.breaker.canBroadcast();
    const event = {
      asOfUtc: new Date(now()).toISOString(),
      mode: state.armed ? "LIVE_ARMED_ATOMIC" : state.exec?.virtual ? "DRY_RUN_VIRTUAL_EXECUTOR" : "DRY_RUN_WS_KEEPER",
      kitVersion: 2,
      liveBroadcast: Boolean(execution?.txHash),
      broadcastAttempted: Boolean(execution?.txHash),
      executionResult: execution || null,
      breaker: gate.ok ? "OK" : gate.reason,
      chainId: 999,
      blockNumber: gctx.blockNumber,
      gasGwei: +(Number(gctx.baseFeeWei) / 1e9).toFixed(6),
      latencyMs: now() - t0,
      pairSpreads: arb.pairSpreads,
      arbOpportunity: arb.opportunity,
      activeBorrowers: liq.activeBorrowers,
      liquidatableNow: liq.liquidatable.length,
      closestBorrower: liq.closest,
      liquidationOpportunity: liq.opportunity,
      usdPricesOk: Boolean(m.HYPE),
    };
    appendEvent(event);
    writeStatus(event);
    return event;
  }

  function appendEvent(ev) {
    try {
      fs.mkdirSync(stateDir, { recursive: true });
      try {
        if (fs.statSync(eventsLog).size > config.logMaxBytes) fs.renameSync(eventsLog, `${eventsLog}.1`);
      } catch {
        // no log yet
      }
      fs.appendFileSync(eventsLog, JSON.stringify(ev, (k, v) => (typeof v === "bigint" ? v.toString() : v)) + "\n", "utf-8");
    } catch (err) {
      log(`[keeper] event log write failed: ${err?.message}`);
    }
  }

  function writeStatus(ev) {
    const st = {
      asOfUtc: ev.asOfUtc, mode: ev.mode, kitVersion: 2, executor: state.exec?.address, virtualExecutor: Boolean(state.exec?.virtual),
      armed: state.armed, breaker: ev.breaker, lastBlock: ev.blockNumber, latencyMs: ev.latencyMs, scans: state.scans,
      pools: state.pools.map((p) => ({ label: p.label, callback: p.callback })), rejectedPools: state.rejectedPools,
      borrowersTracked: state.borrowers.length, totals: state.totals, lastTx: state.lastTx,
      dailyGasHype: Number(state.breaker.dailyGasWei) / 1e18,
    };
    try {
      const tmp = `${statusPath}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify(st, null, 2) + "\n", "utf-8");
      fs.renameSync(tmp, statusPath);
    } catch {
      // status is advisory
    }
  }

  return { init, scanOnce, state, simulate, refreshBorrowers, scanLiquidations, planLiquidation };
}

export { sleep };
